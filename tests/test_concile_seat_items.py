"""Plan 4A: migration 005 (`seat_items`), the seat coalescer and crash recovery of streamed partials."""

from __future__ import annotations

import contextlib
import json
import sqlite3
import sys
import threading
import time
from contextlib import closing
from pathlib import Path
from typing import Any, Dict, List

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
from concile import db_schema, migrations_003_schedules
from concile.cron_expr import DetectedTimeZone
from concile.db_schema import latest_schema_version, migrate_database, schema_signature
from concile.event_log import EventLog
from concile.migrations_005_seat_items import SEAT_ITEMS_DDL, migrate_005_seat_items
from concile.turns import coalescer as coalescer_mod
from concile.turns.seat_items import ITEM_STATE_KEYS, SettledSeatStates, load_run_seat_states

FIXTURES = REPO / "tests" / "fixtures"
DEAD_PID = 99999999
SEATS = [
    {"handle": "codex", "label": "Codex", "provider": "codex", "model": "gpt", "effort": "medium",
     "access_mode": "full-access", "enabled": True},
    {"handle": "claude", "label": "Claude", "provider": "claude", "model": "opus", "effort": "medium",
     "access_mode": "read-only", "enabled": True},
]


@pytest.fixture(autouse=True)
def _utc_user_zone(monkeypatch):
    monkeypatch.setattr(migrations_003_schedules, "detect_user_tz", lambda: DetectedTimeZone("UTC", "fallback"))


def _load_fixture(db_path: Path, name: str) -> Path:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    sql = (FIXTURES / name).read_text(encoding="utf-8").replace(
        "CREATE TABLE IF NOT EXISTS sqlite_sequence(name,seq);\n", "")
    with closing(sqlite3.connect(db_path)) as conn:
        conn.executescript(sql)
    return db_path


def _room_and_run(log: EventLog, tmp_path: Path, seats: List[Dict[str, Any]] = SEATS) -> Dict[str, Any]:
    room = log.create_room(title="Items", workspace_path=str(tmp_path), seat_configs=seats,
                           default_access_mode="full-access")
    return log.create_run(room_id=room["room_id"], round_id="rnd_items", mode="chat", prompt_preview="p",
                          seat_configs=seats)


def _items(db: Path, run_id: str) -> Dict[tuple, Dict[str, Any]]:
    with closing(sqlite3.connect(db)) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute("SELECT * FROM seat_items WHERE run_id = ?", (run_id,)).fetchall()
    return {(r["seat_handle"], r["kind"]): dict(r) for r in rows}


def _stored_status(db: Path, run_id: str) -> Dict[str, Any]:
    with closing(sqlite3.connect(db)) as conn:
        return json.loads(conn.execute("SELECT seat_states_json FROM runs WHERE run_id = ?", (run_id,)).fetchone()[0])


@contextlib.contextmanager
def _count_writes(log: EventLog):
    """Count write transactions issued through `EventLog._write_impl`."""
    counts = {"txns": 0}
    orig = log._write_impl

    def _counting(*args, **kwargs):
        counts["txns"] += 1
        return orig(*args, **kwargs)

    log._write_impl = _counting
    try:
        yield counts
    finally:
        del log._write_impl


# --------------------------------------------------------------------------- migration 005


def test_fresh_database_has_seat_items_with_constraints(tmp_path):
    db = tmp_path / "concile.db"
    with closing(EventLog(db)) as log:
        run = _room_and_run(log, tmp_path)
    assert latest_schema_version() >= 5  # 005 created the table; later migrations keep it
    with closing(sqlite3.connect(db)) as conn:
        conn.execute("PRAGMA foreign_keys = ON")
        assert conn.execute("PRAGMA user_version").fetchone()[0] == latest_schema_version()
        sql = conn.execute("SELECT sql FROM sqlite_master WHERE name = 'seat_items'").fetchone()[0]
        assert sql == SEAT_ITEMS_DDL
        assert [tuple(fk)[2:7] for fk in conn.execute("PRAGMA foreign_key_list(seat_items)")] == [
            ("runs", "run_id", "run_id", "NO ACTION", "CASCADE")]
        insert = ("INSERT INTO seat_items (run_id, seat_handle, kind, content, partial_event_id, checkpoint_seq, "
                  "snapshot_seq, created_at, updated_at) VALUES (?, 'codex', ?, 'x', ?, ?, 0, 1, 1)")
        for kind, peid, cseq in (("tool", "", 0), ("reasoning", "evt_x", 1), ("text", "", -1)):
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(insert, (run["run_id"], kind, peid, cseq))
        with pytest.raises(sqlite3.IntegrityError):  # an item needs its run
            conn.execute(insert, ("run_missing", "text", "", 0))
        conn.execute(insert, (run["run_id"], "text", "evt_x", 1))
    # New runs store only status parts; empty items have no row.
    stored = _stored_status(db, run["run_id"])
    assert set(stored) == {"codex", "claude"}
    assert not ITEM_STATE_KEYS & {key for st in stored.values() for key in st}


def _v004_database(tmp_path: Path, monkeypatch) -> Path:
    """A release fixture migrated to schema 004 (the last version before seat items)."""
    db = _load_fixture(tmp_path / "v004" / "concile.db", "db_v1_2_0.sql")
    with monkeypatch.context() as patch:
        patch.setattr(db_schema, "MIGRATIONS", db_schema.MIGRATIONS[:4])
        assert migrate_database(db).applied == (1, 2, 3, 4)
    return db


def _legacy_seat(status: str, **extra: Any) -> Dict[str, Any]:
    base = {"status": status, "provider": "codex", "label": "Codex", "model": "gpt", "effort": "medium",
            "access_mode": "full-access", "partial_text": "", "partial_thinking": "", "activity": "",
            "transport": "", "thread_id": "", "event_id": "", "error": "", "duration_ms": 0,
            "updated_at": 1796570768.5}
    base.update(extra)
    return base


def test_migration_005_moves_items_of_a_v004_database_and_recovery_reaps_its_running_run(tmp_path, monkeypatch):
    db = _v004_database(tmp_path, monkeypatch)
    big = "Teil 1 äöü 你好 " * 4000  # ~64 KB, non-ASCII
    finished = {
        "codex": _legacy_seat("completed", partial_text=big, partial_thinking="thought", event_id="evt_done"),
        "claude": _legacy_seat("error", partial_text="half", error="boom", partial_event_id="evt_cp",
                               checkpoint_seq=1, activity="Step #3"),
    }
    running = {
        "codex": _legacy_seat("streaming", partial_text="streamed before the crash", activity="Step #9"),
        "claude": _legacy_seat("queued"),
    }
    with closing(sqlite3.connect(db)) as conn:
        room_id = conn.execute("SELECT room_id FROM rooms ORDER BY room_id LIMIT 1").fetchone()[0]
        for run_id, status, states, pid in (("run_v4done", "partial_error", finished, 1),
                                            ("run_v4live", "running", running, DEAD_PID),
                                            ("run_v4list", "error", ["not", "an", "object"], 1)):
            conn.execute(
                "INSERT INTO runs (run_id, room_id, round_id, mode, status, prompt_preview, seat_states_json, "
                "dissent_json, created_at, completed_at, owner_pid) VALUES (?, ?, 'rnd_v4', 'chat', ?, 'p', ?, '{}', "
                "1796570768.0, NULL, ?)",
                (run_id, room_id, status, json.dumps(states, ensure_ascii=False), pid))
        conn.commit()
        run_count = conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0]

    with closing(EventLog(db)) as log:  # migration 005, then start-up recovery
        done = log.get_run("run_v4done")
        live = log.get_run("run_v4live")
        odd = log.get_run("run_v4list")
    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == latest_schema_version()
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        assert conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == run_count
        assert schema_signature(conn) == _fresh_signature(tmp_path)

    # A finished run composes back to exactly its former seat states.
    assert done["seat_states"] == finished
    items = _items(db, "run_v4done")
    assert set(items) == {("codex", "text"), ("codex", "reasoning"), ("claude", "text"), ("claude", "activity")}
    assert items[("codex", "text")]["content"] == big
    assert (items[("claude", "text")]["partial_event_id"], items[("claude", "text")]["checkpoint_seq"]) == ("evt_cp", 1)
    assert not ITEM_STATE_KEYS & {k for st in _stored_status(db, "run_v4done").values() for k in st}
    # The run that was running at upgrade is recovered like after a crash: its streamed text is checkpointed.
    assert live["status"] == "error"
    codex = live["seat_states"]["codex"]
    assert codex["status"] == "interrupted" and codex["activity"] == ""
    assert codex["partial_text"] == "streamed before the crash" and codex["checkpoint_seq"] == 1
    with closing(EventLog(db)) as log:
        notes = [e for e in log.list_events(done["room_id"], limit=200) if e["event_id"] == codex["partial_event_id"]]
    assert len(notes) == 1 and notes[0]["content"] == "streamed before the crash"
    assert notes[0]["metadata"]["partial_checkpoint"] is True and notes[0]["metadata"]["run_id"] == "run_v4live"
    assert live["seat_states"]["claude"]["status"] == "interrupted"
    # A seat-state value that is not an object is left as it was.
    assert odd["seat_states"] == ["not", "an", "object"] and _items(db, "run_v4list") == {}


def _fresh_signature(tmp_path: Path) -> Dict[str, Any]:
    db = tmp_path / "fresh" / "concile.db"
    with closing(EventLog(db)):
        pass
    with closing(sqlite3.connect(db)) as conn:
        return schema_signature(conn)


def test_migration_005_accepts_an_identical_table_and_refuses_a_foreign_one(tmp_path):
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE runs (run_id TEXT PRIMARY KEY, seat_states_json TEXT, created_at REAL)")
    conn.execute(SEAT_ITEMS_DDL)
    migrate_005_seat_items(conn)
    other = sqlite3.connect(":memory:")
    other.execute("CREATE TABLE runs (run_id TEXT PRIMARY KEY, seat_states_json TEXT, created_at REAL)")
    other.execute("CREATE TABLE seat_items (run_id TEXT, seat_handle TEXT, kind TEXT, item_id TEXT)")
    with pytest.raises(RuntimeError, match="different shape"):
        migrate_005_seat_items(other)


# --------------------------------------------------------------------------- coalescer


def test_streaming_writes_only_dirty_items_and_never_rewrites_the_status_json(tmp_path):
    db = tmp_path / "concile.db"
    with closing(EventLog(db)) as log:
        run = _room_and_run(log, tmp_path)
        rid = run["run_id"]
        log.coalescer.update_seat(rid, "codex", {"status": "running"})
        log.coalescer.update_seat(rid, "claude", {"status": "running"})
        text = "x" * 100_000
        log.coalescer.update_seat(rid, "codex", {"status": "streaming", "partial_text": text})
        log.coalescer.flush_all()
        status_after_first = _stored_status(db, rid)
        seq_codex = _items(db, rid)[("codex", "text")]["snapshot_seq"]
        # More deltas of one seat: only its text row changes, the status JSON stays as it was.
        log.coalescer.update_seat(rid, "claude", {"status": "streaming", "partial_thinking": "hmm"})
        log.coalescer.flush_all()
        assert _stored_status(db, rid)["codex"] == status_after_first["codex"]
        streaming_status = _stored_status(db, rid)
        log.coalescer.update_seat(rid, "claude", {"partial_thinking": "hmm, more"})
        log.coalescer.update_seat(rid, "codex", {"status": "streaming", "partial_text": text + "y"})
        log.coalescer.flush_all()
        assert _stored_status(db, rid) == streaming_status  # deltas never rewrite the status JSON
        assert _items(db, rid)[("claude", "reasoning")]["content"] == "hmm, more"
        seq_codex = _items(db, rid)[("codex", "text")]["snapshot_seq"]
        # A status transition of the other seat rewrites the small JSON but not codex's 100 KB text.
        with _count_writes(log) as writes:
            log.coalescer.update_seat(rid, "claude", {"status": "completed", "event_id": "evt_c"})
        assert writes["txns"] == 1
        assert _items(db, rid)[("codex", "text")]["snapshot_seq"] == seq_codex
        assert len(json.dumps(_stored_status(db, rid))) < 2000
        # A patch that changes nothing writes nothing.
        with _count_writes(log) as writes:
            log.coalescer.update_seat(rid, "claude", {"event_id": "evt_c"})
        assert writes["txns"] == 0


def test_error_checkpoint_commits_with_the_failed_state_before_peers_join(tmp_path):
    db = tmp_path / "concile.db"
    with closing(EventLog(db)) as log, closing(EventLog(db)) as peer:
        run = _room_and_run(log, tmp_path)
        rid = run["run_id"]
        log.coalescer.update_seat(rid, "codex", {"status": "running"})
        log.coalescer.update_seat(rid, "claude", {"status": "running"})
        log.coalescer.update_seat(rid, "codex", {"status": "streaming", "partial_text": "partial answer"})
        with _count_writes(log) as writes:
            log.coalescer.update_seat(rid, "codex", {"status": "error", "error": "provider crashed"}, checkpoint=True)
        assert writes["txns"] == 1  # state + checkpoint event in one transaction
        seen = peer.get_run(rid)  # another process, while @claude is still running
        assert seen["status"] == "running" and seen["seat_states"]["claude"]["status"] == "running"
        codex = seen["seat_states"]["codex"]
        assert (codex["status"], codex["partial_text"], codex["checkpoint_seq"]) == ("error", "partial answer", 1)
        note = next(e for e in peer.list_events(run["room_id"]) if e["event_id"] == codex["partial_event_id"])
        assert note["kind"] == "system_note" and note["content"] == "partial answer"
        # Finishing the run later neither duplicates the checkpoint nor loses it.
        log.coalescer.update_seat(rid, "claude", {"status": "completed", "event_id": "evt_ok", "partial_text": "ok"})
        final = log.finish_run(rid, status="partial_error")
        assert final["seat_states"]["codex"]["partial_event_id"] == codex["partial_event_id"]
        notes = [e for e in log.list_events(run["room_id"]) if e["kind"] == "system_note"]
        assert len(notes) == 1
        # A seat without partial text gets exactly one terminal notice, also immediately.
        run2 = log.create_run(room_id=run["room_id"], round_id="rnd2", mode="chat", prompt_preview="p",
                              seat_configs=SEATS)
        log.coalescer.update_seat(run2["run_id"], "codex", {"status": "interrupted", "error": "stopped"}, checkpoint=True)
        notice = peer.get_run(run2["run_id"])["seat_states"]["codex"]
        assert notice["partial_event_id"] and notice["partial_text"] == ""
        assert log.coalescer.checkpoint_seat(run2["run_id"], "codex") == notice["partial_event_id"]


def test_crash_mid_stream_recovery_restores_the_partial_text(tmp_path):
    db = tmp_path / "concile.db"
    crashed = EventLog(db)
    run = _room_and_run(crashed, tmp_path)
    rid = run["run_id"]
    crashed.coalescer.update_seat(rid, "codex", {"status": "running"})
    text = ""
    for i in range(50):
        text += f"tok{i} "
        crashed.coalescer.update_seat(rid, "codex", {"status": "streaming", "partial_text": text,
                                                     "partial_thinking": "plan"})
    # The flusher persists the latest snapshot on its own (no close, no explicit flush).
    deadline = time.monotonic() + 5.0
    while _items(db, rid).get(("codex", "text"), {}).get("content") != text:
        assert time.monotonic() < deadline, "flusher never persisted the streamed text"
        time.sleep(0.05)
    with sqlite3.connect(db) as conn:  # the owner process dies
        conn.execute("UPDATE runs SET owner_pid = ? WHERE run_id = ?", (DEAD_PID, rid))
    with closing(EventLog(db)) as recovered:  # start-up recovery of the next process
        run_after = recovered.get_run(rid)
        events = recovered.list_events(run["room_id"])
        assert recovered.reap_orphaned_runs() == 0  # idempotent
    codex = run_after["seat_states"]["codex"]
    assert run_after["status"] == "error" and codex["status"] == "interrupted"
    assert codex["partial_text"] == text and codex["partial_thinking"] == "plan" and codex["checkpoint_seq"] == 1
    (note,) = [e for e in events if e["kind"] == "system_note" and e["author_seat"] == "codex"]
    assert run_after["seat_states"]["claude"]["status"] == "interrupted"  # queued seat: one terminal notice
    assert note["event_id"] == codex["partial_event_id"] and note["content"] == text.strip()
    assert note["metadata"]["checkpoint_seq"] == 1 and note["metadata"]["seat_handle"] == "codex"
    assert _items(db, rid)[("codex", "text")]["partial_event_id"] == note["event_id"]
    crashed.coalescer.update_seat(rid, "codex", {"partial_text": text + "late"})
    crashed.close()  # the dead process' late flush never touches the settled run
    with closing(EventLog(db)) as again:
        assert again.get_run(rid)["seat_states"] == run_after["seat_states"]


def test_concurrent_seats_of_one_run_lose_no_update(tmp_path):
    db = tmp_path / "concile.db"
    seats = [dict(SEATS[0], handle=f"seat{i}", label=f"Seat {i}") for i in range(8)]
    with closing(EventLog(db)) as log, closing(EventLog(db)) as peer:
        run = _room_and_run(log, tmp_path, seats)
        rid = run["run_id"]
        start = threading.Barrier(len(seats))
        errors: List[BaseException] = []

        def _seat(handle: str) -> None:
            try:
                start.wait()
                log.coalescer.update_seat(rid, handle, {"status": "running"})
                text = ""
                for i in range(150):
                    text += f"{handle}:{i} "
                    log.coalescer.update_seat(rid, handle, {"status": "streaming", "partial_text": text})
                    if i % 25 == 0:
                        log.coalescer.update_seat(rid, handle, {"activity": f"step {i}"})
                        log.coalescer.update_seat(rid, handle, {"thread_id": f"t-{handle}-{i}"})
                log.coalescer.update_seat(rid, handle, {"status": "completed", "partial_text": text,
                                                        "activity": "", "event_id": f"evt_{handle}"})
            except BaseException as exc:  # noqa: BLE001 - surfaced by the assertion below
                errors.append(exc)

        threads = [threading.Thread(target=_seat, args=(s["handle"],)) for s in seats]
        for th in threads:
            th.start()
        for th in threads:
            th.join(30)
        assert not errors
        stored = peer.get_run(rid)["seat_states"]  # durable state, before finish_run
        for s in seats:
            h = s["handle"]
            assert stored[h]["status"] == "completed" and stored[h]["event_id"] == f"evt_{h}"
            assert stored[h]["partial_text"].endswith(f"{h}:149 ") and stored[h]["thread_id"] == f"t-{h}-125"
            assert stored[h]["activity"] == ""
        assert log.finish_run(rid, status="completed")["seat_states"] == stored


def test_flusher_batches_due_runs_with_at_most_64_upserts_per_transaction(tmp_path, monkeypatch):
    db = tmp_path / "concile.db"
    with closing(EventLog(db)) as log:
        room = log.create_room(title="Batch", workspace_path=str(tmp_path), seat_configs=SEATS,
                               default_access_mode="full-access")
        runs = [log.create_run(room_id=room["room_id"], round_id=f"r{i}", mode="chat", prompt_preview="p",
                               seat_configs=SEATS[:1]) for i in range(30)]
        monkeypatch.setattr(coalescer_mod, "STREAM_FLUSH_INTERVAL", 3600.0)  # keep the flusher out of the way
        for run in runs:
            log.coalescer.update_seat(run["run_id"], "codex", {"status": "streaming", "partial_text": "t",
                                                               "partial_thinking": "r", "activity": "a"})
        entries = [(r["run_id"], log.coalescer._runs[r["run_id"]]) for r in runs]
        upserts: List[int] = []
        orig = coalescer_mod.upsert_items

        def _recording(conn, run_id, items, **kw):
            upserts.append(orig(conn, run_id, items, **kw))
            return upserts[-1]

        monkeypatch.setattr(coalescer_mod, "upsert_items", _recording)
        with _count_writes(log) as writes:
            assert log.coalescer._flush_entries(entries) == 2  # 90 upserts: 21 runs (63) + 9 runs (27)
        assert writes["txns"] == 2 and sum(upserts) == 90
        assert all(log.get_run(r["run_id"])["seat_states"]["codex"]["activity"] == "a" for r in runs)
        assert all(len(_items(db, r["run_id"])) == 3 for r in runs)


def test_deleting_a_room_removes_its_seat_items_and_live_state(tmp_path):
    db = tmp_path / "concile.db"
    with closing(EventLog(db)) as log:
        run = _room_and_run(log, tmp_path)
        other = _room_and_run(log, tmp_path)
        for r in (run, other):
            log.coalescer.update_seat(r["run_id"], "codex", {"status": "streaming", "partial_text": "keep?"})
        log.coalescer.flush_all()
        assert _items(db, run["run_id"]) and log.coalescer.is_live(run["run_id"])
        assert log.delete_room(run["room_id"])
        assert _items(db, run["run_id"]) == {} and not log.coalescer.is_live(run["run_id"])
        assert _items(db, other["run_id"])  # other rooms keep theirs
        # A late delta of the deleted run is dropped, not resurrected.
        log.coalescer.update_seat(run["run_id"], "codex", {"partial_text": "late"})
        log.coalescer.flush_all()
        assert _items(db, run["run_id"]) == {}
    with closing(sqlite3.connect(db)) as conn:
        conn.execute("PRAGMA foreign_keys = ON")
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []


def test_reader_composes_stored_states_with_one_path(tmp_path):
    db = tmp_path / "concile.db"
    with closing(EventLog(db)) as log:
        run = _room_and_run(log, tmp_path)
        rid = run["run_id"]
        log.coalescer.update_seat(rid, "codex", {"status": "streaming", "partial_text": "a", "activity": "b"})
        log.coalescer.flush_all()
        with log._read() as conn:
            row = conn.execute("SELECT seat_states_json FROM runs WHERE run_id = ?", (rid,)).fetchone()
            composed = load_run_seat_states(conn, rid, row[0])
    with closing(EventLog(db)) as peer:  # no live state: the stored composition
        assert peer.get_run(rid)["seat_states"] == composed
    assert composed["codex"]["partial_text"] == "a" and composed["claude"]["partial_text"] == ""
    assert set(composed["claude"]) >= {"partial_text", "partial_thinking", "activity", "status", "updated_at"}


# --------------------------------------------------------------------------- read path: live and settled runs


def _count_item_loads(monkeypatch) -> Dict[str, int]:
    from concile import event_log_runs

    calls = {"n": 0}
    orig = event_log_runs.load_seat_items

    def _counting(conn, run_ids):
        calls["n"] += 1
        return orig(conn, run_ids)

    monkeypatch.setattr(event_log_runs, "load_seat_items", _counting)
    return calls


def test_created_run_is_owned_live_and_its_reads_skip_the_item_lookup(tmp_path, monkeypatch):
    db = tmp_path / "concile.db"
    with closing(EventLog(db)) as log:
        run = _room_and_run(log, tmp_path)
        rid = run["run_id"]
        assert log.coalescer.is_live(rid)  # adopted by create_run: the first update reloads nothing
        assert run["seat_states"]["codex"]["partial_text"] == "" and _items(db, rid) == {}
        loads = _count_item_loads(monkeypatch)
        log.coalescer.update_seat(rid, "codex", {"status": "streaming", "partial_text": "live"})
        assert log.get_run(rid)["seat_states"]["codex"]["partial_text"] == "live"
        assert [r["seat_states"]["codex"]["partial_text"] for r in log.list_runs(run["room_id"])] == ["live"]
        assert loads["n"] == 0


def test_settled_runs_are_composed_once_and_served_as_copies(tmp_path, monkeypatch):
    db = tmp_path / "concile.db"
    with closing(EventLog(db)) as log:
        run = _room_and_run(log, tmp_path)
        rid = run["run_id"]
        log.coalescer.update_seat(rid, "codex", {"status": "running"})
        log.coalescer.update_seat(rid, "codex", {"status": "completed", "partial_text": "done", "event_id": "evt_a"})
        log.coalescer.update_seat(rid, "claude", {"status": "error", "error": "boom"})
        finished = log.finish_run(rid, status="partial_error")
        loads = _count_item_loads(monkeypatch)
        first = log.get_run(rid)
        assert first["seat_states"] == finished["seat_states"] and loads["n"] == 0  # cached by finish_run
        first["seat_states"]["codex"]["partial_text"] = "mutated by a caller"
        assert log.list_runs(run["room_id"])[0]["seat_states"] == finished["seat_states"] and loads["n"] == 0
    with closing(EventLog(db)) as peer:  # another process composes the same states from the store
        loads = _count_item_loads(monkeypatch)
        assert peer.get_run(rid)["seat_states"] == finished["seat_states"] and loads["n"] == 1
        assert peer.get_run(rid)["seat_states"] == finished["seat_states"] and loads["n"] == 1
    assert finished["seat_states"]["codex"]["partial_text"] == "done"
    assert finished["seat_states"]["claude"]["partial_event_id"]  # the terminal notice of the failed seat


def test_settled_cache_is_bounded_and_keyed_by_stamp():
    cache = SettledSeatStates(max_runs=2, max_chars=10)
    states = {"codex": {"status": "completed", "partial_text": "abcd", "activity": ""}}
    cache.put("run_a", (1.0, 2.0), "room", states)
    assert cache.get("run_a", (1.0, 3.0)) is None  # a reused run id with another stamp misses
    assert cache.get("run_a", (1.0, 2.0)) == states
    cache.put("run_b", (1.0, 2.0), "room", states)
    cache.put("run_c", (1.0, 2.0), "other", states)  # 3 runs, 12 chars: the least recently used run goes
    assert cache.get("run_a", (1.0, 2.0)) is None
    assert cache.get("run_b", (1.0, 2.0)) == states and cache.get("run_c", (1.0, 2.0)) == states
    cache.put("run_big", (1.0, 2.0), "room", {"codex": {"partial_text": "x" * 11}})  # above the budget alone
    assert cache.get("run_big", (1.0, 2.0)) is None and cache.get("run_c", (1.0, 2.0)) == states
    cache.discard_room("other")
    assert cache.get("run_c", (1.0, 2.0)) is None and cache.get("run_b", (1.0, 2.0)) == states
