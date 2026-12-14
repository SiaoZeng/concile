"""Effects (plan task 4B, Anhang C): migration 006, the claim rule, owner death, recovery and shutdown.

Store-level tests drive `turns.effects.EffectStore` against a real temp `EventLog`; orchestrator-level tests
use the gate-driven fake adapters from `tests/replay` (no sleeps; timing only from injected timeouts).
"""

from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
import sys
import time
from contextlib import closing
from pathlib import Path
from typing import Any, Dict, List

import pytest

ROOT = Path(__file__).resolve().parents[1]
for _p in (ROOT, ROOT / "tests"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from concile.dispatch_models import SendRequest
from concile import db_schema
from concile.db_schema import latest_schema_version, migrate_database, schema_signature
from concile.event_log import EventLog
from concile.execution_ledger import ExecutionLedger
from concile.i18n import t
from concile.ledger_common import (ALLOWED_TRANSITIONS, EffectStatus, InvalidTransition, LeaseConflictError,
                                   StatusEntity, transition)
from concile.ledger_leases import WALL_CLOCK
from concile.log import ROOT_LOGGER_NAME
from concile.migrations_006_effects import EFFECTS_DDL, migrate_006_effects
from concile.orchestrator import ConcileOrchestrator
from concile.redaction import normalize_workspace_path
from concile.turns import effects as fx
from concile.i18n import error_text
from concile.turns.effects import EffectBusy, EffectStore, EffectWorker, RoomDeletionRejected

from replay.fake_provider import scripted_providers
from replay.gates import ReplayGates, join_thread

DEAD_PID = 99999999  # above the PID range: `kill(pid, 0)` reports ESRCH
FIXTURES = ROOT / "tests" / "fixtures"


@pytest.fixture(autouse=True)
def _no_host_sleep(monkeypatch):
    """Owner death must not depend on whether this machine slept during the last lease TTL."""
    monkeypatch.setattr(WALL_CLOCK, "jumps_after", lambda _ts: [])


def _seat(handle: str, provider: str) -> Dict[str, Any]:
    return {"handle": handle, "provider": provider, "label": handle.capitalize(), "model": f"{provider}-m1",
            "effort": "medium", "access_mode": "read-only", "enabled": True}


def _room(log: EventLog, tmp_path: Path, seats: List[Dict[str, Any]]) -> str:
    ws = tmp_path / "ws"
    ws.mkdir(exist_ok=True)
    return log.create_room(title="Effects", workspace_path=normalize_workspace_path(str(ws)), seat_configs=seats,
                           default_access_mode="read-only", auto_mode="off")["room_id"]


def _effects(log: EventLog, room_id: str = "") -> List[Dict[str, Any]]:
    with log._read() as conn:
        sql = "SELECT * FROM effects" + (" WHERE room_id = ?" if room_id else "") + " ORDER BY created_at, effect_id"
        return [dict(r) for r in conn.execute(sql, (room_id,) if room_id else ())]


def _expire_owner(log: EventLog, owner: str, *, pid: int = 0) -> None:
    with log._write() as conn:
        conn.execute("UPDATE seat_leases SET expires_at = ?, owner_pid = CASE WHEN ? > 0 THEN ? ELSE owner_pid END "
                     "WHERE lease_key = ?", (time.time() - 1.0 if not pid else time.time() + 60.0, pid, pid,
                                             f"owner:{owner}"))


@pytest.fixture
def log(tmp_path):
    with closing(EventLog(db_path=tmp_path / "concile.db")) as event_log:
        yield event_log


# --------------------------------------------------------------------------- migration 006 and status machine


def test_fresh_database_has_the_effects_table_with_constraints(log, tmp_path):
    assert latest_schema_version() >= 6
    with log._read() as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == latest_schema_version()
        assert conn.execute("SELECT sql FROM sqlite_master WHERE name = 'effects'").fetchone()[0] == EFFECTS_DDL
        indexes = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'index' AND tbl_name = 'effects'")}
        assert {"idx_effects_claim", "idx_effects_owner"} <= indexes
        plan = " ".join(str(r[-1]) for r in conn.execute(
            "EXPLAIN QUERY PLAN SELECT 1 FROM effects WHERE status IN ('pending', 'running') AND room_id = ?", ("r",)))
        assert "idx_effects_claim" in plan
    rid = _room(log, tmp_path, [_seat("codex", "codex")])
    insert = ("INSERT INTO effects (effect_id, room_id, seat_handle, kind, status, process_bound, created_at) "
              "VALUES (?, ?, 'codex', 'seat.turn.start', ?, ?, 1)")
    with log._write() as conn:
        for bad in (("e1", rid, "queued", 1), ("e2", rid, "running", 2), ("e3", "room_missing", "running", 1)):
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(insert, bad)
        conn.execute(insert, ("e4", rid, "running", 1))
    assert log.delete_room(rid)
    assert _effects(log) == []  # a room's effects go with it


def test_effect_status_machine():
    table = ALLOWED_TRANSITIONS[StatusEntity.EFFECT]
    assert table == {"pending": {"running", "cancelled"}, "running": {"done", "failed", "cancelled", "pending"}}
    for terminal in ("done", "failed", "cancelled"):
        with pytest.raises(InvalidTransition):
            transition(StatusEntity.EFFECT, terminal, EffectStatus.RUNNING)
    with pytest.raises(InvalidTransition):
        transition(StatusEntity.EFFECT, "pending", "done")  # never settled without a claim


def _v005_database(tmp_path: Path, monkeypatch) -> Path:
    db = tmp_path / "v005" / "concile.db"
    db.parent.mkdir(parents=True)
    sql = (FIXTURES / "db_v1_2_0.sql").read_text(encoding="utf-8").replace(
        "CREATE TABLE IF NOT EXISTS sqlite_sequence(name,seq);\n", "")
    with closing(sqlite3.connect(db)) as conn:
        conn.executescript(sql)
    with monkeypatch.context() as patch:
        patch.setattr(db_schema, "MIGRATIONS", db_schema.MIGRATIONS[:5])
        assert migrate_database(db).applied == (1, 2, 3, 4, 5)
    return db


def test_migration_006_upgrades_a_v005_database_without_touching_data(tmp_path, monkeypatch):
    db = _v005_database(tmp_path, monkeypatch)
    with closing(sqlite3.connect(db)) as conn:
        before = {table: conn.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0]
                  for (table,) in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    monkeypatch.setattr(db_schema, "MIGRATIONS", db_schema.MIGRATIONS[:6])  # migration 007 is checked on its own
    result = migrate_database(db)
    assert (result.from_version, result.to_version, result.applied) == (5, 6, (6,))
    assert result.backup_path is not None and result.backup_path.exists()
    with closing(sqlite3.connect(db)) as conn:
        after = {table: conn.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0]
                 for (table,) in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        signature = schema_signature(conn)
    assert after == {**before, "effects": 0}
    fresh = tmp_path / "fresh" / "concile.db"
    with closing(EventLog(fresh)):
        pass
    with closing(sqlite3.connect(fresh)) as conn:
        assert signature == schema_signature(conn)


def test_migration_006_accepts_an_identical_table_and_refuses_a_foreign_one():
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE rooms (room_id TEXT PRIMARY KEY)")
    conn.execute(EFFECTS_DDL)
    migrate_006_effects(conn)
    assert {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'index'")} >= {
        "idx_effects_claim", "idx_effects_owner"}
    other = sqlite3.connect(":memory:")
    other.execute("CREATE TABLE rooms (room_id TEXT PRIMARY KEY)")
    other.execute("CREATE TABLE effects (effect_id TEXT PRIMARY KEY, room_id TEXT, state TEXT)")
    with pytest.raises(RuntimeError, match="different shape"):
        migrate_006_effects(other)


# --------------------------------------------------------------------------- claim rule (C.2)


def test_double_claim_of_a_seat_lane_is_refused_across_owners(log, tmp_path):
    rid = _room(log, tmp_path, [_seat("codex", "codex")])
    a, b = EffectStore(log, "proc_a_0001"), EffectStore(log, "proc_b_0002")
    first = a.seat_turn(rid, "codex", "run_1")
    first.claim()
    with pytest.raises(EffectBusy) as busy:
        b.seat_turn(rid, "codex", "run_2").claim()
    # English for logs; the seat error shows it in the run's language (`i18n.error_text`, plan 5C).
    assert str(busy.value).startswith("Seat 'codex' of room ") and "(owner proc_a_0001)" in str(busy.value)
    assert error_text(busy.value, "de").startswith("Seat 'codex' in Raum ")
    assert "席位 'codex'" in error_text(busy.value, "zh-TW")
    # Another lane of the same room, a `/btw` sidecar lane and an Autopilot coordinator lane are independent.
    b.seat_turn(rid, "pi", "run_2").claim()
    b.seat_turn(rid, "codex", "run_2", sidecar=True).claim()
    first.settle([{"handle": "codex", "status": "completed"}], lambda guard: _run_guard(log, guard))
    b.seat_turn(rid, "codex", "run_3").claim()
    rows = {(r["owner_id"], r["seat_handle"]): r for r in _effects(log, rid)}
    assert rows[("proc_a_0001", "codex")]["status"] == "done"
    assert rows[("proc_b_0002", "codex+btw:run_2")]["status"] == "running"
    assert all(json.loads(r["payload_json"])["run_id"] for r in rows.values())


def _run_guard(log: EventLog, guard: Any) -> None:
    with log._write(guard):
        pass


def test_seat_claim_shares_the_seat_lease_transaction(log, tmp_path):
    """Claim and seat lease commit together (C.6): a refused lease leaves no claim, a refused claim no lease."""
    rid = _room(log, tmp_path, [_seat("codex", "codex")])
    ledger = ExecutionLedger(log)
    peer, store = EffectStore(log, "proc_peer_0001"), EffectStore(log, "proc_a_0002")

    def _acquire(owner: str, run_id: str) -> Any:
        return lambda guard: ledger.acquire_seat_lease(room_id=rid, seat_handle="codex", owner_id=owner,
                                                      owner_pid=os.getpid(), ttl_seconds=45.0, run_id=run_id,
                                                      guard=guard)

    held = ledger.acquire_seat_lease(room_id=rid, seat_handle="codex", owner_id=peer.owner_id, owner_pid=os.getpid(),
                                     ttl_seconds=45.0, run_id="run_peer")  # a peer holds the lease, not the lane
    claim = store.seat_turn(rid, "codex", "run_1")
    with pytest.raises(LeaseConflictError):
        claim.claim(_acquire(store.owner_id, "run_1"))
    assert claim.effect_id is None and _effects(log, rid) == []  # rolled back with the lease
    assert ledger.release_lease(held["lease_key"], peer.owner_id, held["generation"])

    lease = claim.claim(_acquire(store.owner_id, "run_1"))
    assert lease["owner_id"] == store.owner_id and claim.effect_id
    with pytest.raises(EffectBusy):  # the lane is busy: the peer's lease attempt is rolled back as well
        peer.seat_turn(rid, "codex", "run_2").claim(_acquire(peer.owner_id, "run_2"))
    assert ledger.get_lease(f"seat:{rid}:codex")["owner_id"] == store.owner_id


def test_a_leftover_own_running_effect_is_settled_when_its_lane_is_claimed_again(log, tmp_path, caplog):
    rid = _room(log, tmp_path, [_seat("codex", "codex")])
    store = EffectStore(log, "proc_a_0001")
    leftover = store.seat_turn(rid, "codex", "run_1")
    leftover.claim()
    store.seat_turn(rid, "codex", "run_2").claim()
    by_run = {json.loads(r["payload_json"])["run_id"]: r for r in _effects(log, rid)}
    assert (by_run["run_1"]["status"], by_run["run_1"]["error"]) == ("failed", fx.STALE_CLAIM)
    assert by_run["run_2"]["status"] == "running"


def test_barrier_refuses_new_runs_and_claims_and_waits_for_running_effects(log, tmp_path):
    rid = _room(log, tmp_path, [_seat("codex", "codex")])
    store = EffectStore(log, "proc_a_0001")
    seat = store.seat_turn(rid, "codex", "run_1", locale="en")
    seat.claim()
    barrier = store.open_barrier(rid)
    assert barrier and store.open_barrier(rid) is None  # one deletion at a time
    with pytest.raises(RoomDeletionRejected, match=re.escape(t("dispatch.app.room_deleting", "en", room=rid))):
        store.seat_turn(rid, "pi", "run_2", locale="en").claim()
    with pytest.raises(RoomDeletionRejected):
        log.create_run(room_id=rid, round_id="", mode="chat", prompt_preview="late", seat_configs=[_seat("codex", "codex")])
    with pytest.raises(RoomDeletionRejected):
        log.create_run(room_id=rid, round_id="", mode="chat", prompt_preview="late", seat_configs=[_seat("codex", "codex")],
                       admission=store.run_admission(rid, coordinator=True))
    assert store.room_blockers(rid) == {fx.SEAT_TURN: 1}
    assert not store.claim_barrier(rid, barrier)  # a seat effect still runs
    _run_guard(log, lambda conn: store._settle_locked(conn, seat.effect_id, "done"))
    assert store.room_blockers(rid) == {}
    assert store.claim_barrier(rid, barrier) and store.claim_barrier(rid, barrier)  # idempotent for its owner
    assert store.barrier(rid)["status"] == "running"
    assert store.lift_barrier(rid, barrier)
    assert store.barrier(rid) is None
    store.seat_turn(rid, "codex", "run_3").claim()


@pytest.fixture
def concile_caplog(caplog: pytest.LogCaptureFixture):
    """`caplog` for the `concile` logger tree, which does not propagate to the root logger."""
    root = logging.getLogger(ROOT_LOGGER_NAME)
    root.addHandler(caplog.handler)
    try:
        with caplog.at_level(logging.WARNING, logger=ROOT_LOGGER_NAME):
            yield caplog
    finally:
        root.removeHandler(caplog.handler)


def _leased_claim(log: EventLog, ledger: ExecutionLedger, store: EffectStore, rid: str) -> Any:
    """A seat turn's claim inside its seat-lease transaction; returns `(claim, fences of the lease)`."""
    claim = store.seat_turn(rid, "codex", "run_1")
    lease = claim.claim(lambda guard: ledger.acquire_seat_lease(
        room_id=rid, seat_handle="codex", owner_id=store.owner_id, owner_pid=os.getpid(), ttl_seconds=45.0,
        run_id="run_1", guard=guard))
    return claim, [(lease["lease_key"], store.owner_id, lease["generation"])]


def _failing_combined_release(ledger: ExecutionLedger, fences: List[Any], calls: List[str]) -> Any:
    """`SeatTurn.release`'s callback whose combined lease-release/settle transaction fails (SQLITE_BUSY after
    the busy timeout, an I/O error): it rolls back as a whole. A separate lease release (no guard) works."""

    def _release(guard: Any) -> int:
        if guard is not None:
            calls.append("combined")
            with ledger.log._write(guard):
                raise sqlite3.OperationalError("database is locked")
        calls.append("leases")
        return ledger.release_leases(fences)

    return _release


def test_a_failed_combined_release_settles_the_effect_and_releases_the_leases_separately(log, tmp_path,
                                                                                        concile_caplog):
    """C.6: the seat effect settles in its lease-release transaction. When that transaction fails, the effect
    must not stay `running` for its live owner (the room's deletion barrier could never be claimed and the owner
    lease would be renewed for good): it is settled on its own, and the leases are released on their own."""
    rid = _room(log, tmp_path, [_seat("codex", "codex")])
    ledger = ExecutionLedger(log)
    store = EffectStore(log, "proc_a_0001")
    claim, fences = _leased_claim(log, ledger, store, rid)
    calls: List[str] = []
    claim.settle([{"handle": "codex", "status": "completed", "ok": True}],
                 _failing_combined_release(ledger, fences, calls))
    assert calls == ["combined", "leases"]
    assert (claim.effect_id, claim.outcome) == (None, "done")
    assert [r["status"] for r in _effects(log, rid)] == ["done"]
    assert ledger.get_lease(f"seat:{rid}:codex") is None
    assert store.room_blockers(rid) == {} and not store.keep_owner_lease()
    barrier = store.open_barrier(rid)
    assert barrier is not None and store.claim_barrier(rid, barrier)  # the room can be deleted
    assert [r.exc_info is not None for r in concile_caplog.records] == [True]


def test_a_seat_effect_whose_separate_settlement_keeps_failing_stays_on_its_claim(log, tmp_path, concile_caplog):
    """Bounded: the split settlement is retried a few times, each failure logged with its traceback; an effect
    that could not be settled stays on the claim (the leases are released anyway), and the seat's next claim
    of its lane settles it as a stale leftover."""
    rid = _room(log, tmp_path, [_seat("codex", "codex")])
    ledger = ExecutionLedger(log)
    store = EffectStore(log, "proc_a_0001")
    claim, fences = _leased_claim(log, ledger, store, rid)
    effect_id = claim.effect_id
    settles: List[str] = []

    def _locked(_effect_id: Any, status: str, _error: Any = None) -> bool:
        settles.append(status)
        raise sqlite3.OperationalError("database is locked")

    calls: List[str] = []
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(store, "settle", _locked)
        mp.setattr(fx, "SETTLE_RETRY_DELAYS", (0.0, 0.0))
        claim.settle([{"handle": "codex", "status": "completed", "ok": True}],
                     _failing_combined_release(ledger, fences, calls))
    assert settles == ["done"] * 3 and calls == ["combined", "leases"]
    assert (claim.effect_id, claim.outcome) == (effect_id, None)
    assert ledger.get_lease(f"seat:{rid}:codex") is None  # the leases do not wait for the effect
    # The combined failure, three settlement attempts and the final verdict, each with its traceback.
    assert len(concile_caplog.records) == 5 and all(r.exc_info for r in concile_caplog.records[:4])
    store.seat_turn(rid, "codex", "run_2").claim()
    by_run = {json.loads(r["payload_json"])["run_id"]: r for r in _effects(log, rid)}
    assert (by_run["run_1"]["status"], by_run["run_1"]["error"]) == ("failed", fx.STALE_CLAIM)


def test_barrier_claim_waits_for_older_pending_effects(log, tmp_path):
    rid = _room(log, tmp_path, [_seat("codex", "codex")])
    store = EffectStore(log, "proc_a_0001")
    with log._write() as conn:
        conn.execute("INSERT INTO effects (effect_id, room_id, seat_handle, kind, status, process_bound, owner_id, "
                     "created_at) VALUES ('eff_queued', ?, 'codex', 'seat.turn.start', 'pending', 1, ?, 1.0)",
                     (rid, store.owner_id))
    barrier = store.open_barrier(rid)
    assert not store.claim_barrier(rid, barrier)
    _run_guard(log, lambda conn: conn.execute("UPDATE effects SET status = 'cancelled' WHERE effect_id = 'eff_queued'"))
    assert store.claim_barrier(rid, barrier)


# --------------------------------------------------------------------------- owner death, recovery, shutdown


@pytest.mark.parametrize("death", ["lease_expired", "pid_gone", "lease_released"])
def test_owner_death_releases_process_bound_effects(log, tmp_path, death):
    rid = _room(log, tmp_path, [_seat("codex", "codex")])
    gone, live = EffectStore(log, "proc_gone_0001"), EffectStore(log, "proc_live_0002")
    gone.seat_turn(rid, "codex", "run_1").claim()
    admission = gone.run_admission(rid, coordinator=True)
    log.create_run(room_id=rid, round_id="", mode="chat", prompt_preview="ap", seat_configs=[_seat("codex", "codex")],
                   admission=admission)
    with pytest.raises(EffectBusy):
        live.seat_turn(rid, "codex", "run_2").claim()  # the owner is alive: its claim holds
    if death == "lease_expired":
        _expire_owner(log, gone.owner_id)
    elif death == "pid_gone":
        _expire_owner(log, gone.owner_id, pid=DEAD_PID)  # lease still current, but its process is gone
    else:
        with log._write() as conn:
            conn.execute("DELETE FROM seat_leases WHERE lease_key = ?", (f"owner:{gone.owner_id}",))
    live.seat_turn(rid, "codex", "run_2").claim()
    gone_rows = [r for r in _effects(log, rid) if r["owner_id"] == gone.owner_id]
    assert {(r["kind"], r["status"], r["error"]) for r in gone_rows} == {
        (fx.SEAT_TURN, "cancelled", fx.OWNER_GONE), (fx.AUTOPILOT, "cancelled", fx.OWNER_GONE)}


def test_a_gone_owners_barrier_is_replayed_by_the_worker(log, tmp_path):
    rid = _room(log, tmp_path, [_seat("codex", "codex")])
    gone, live = EffectStore(log, "proc_gone_0001"), EffectStore(log, "proc_live_0002")
    barrier = gone.open_barrier(rid)
    assert gone.claim_barrier(rid, barrier)
    _expire_owner(log, gone.owner_id)
    kicked: List[bool] = []
    live.on_orphans = lambda: kicked.append(True)
    # Still a barrier: the gone owner's deletion was requested, so the room takes no new work.
    with pytest.raises(RoomDeletionRejected, match=re.escape(t("dispatch.app.room_deleting", "en", room=rid))):
        live.seat_turn(rid, "codex", "run_1", locale="en").claim()
    assert live.room_blockers(rid) == {} and kicked
    row = live.barrier(rid)
    assert (row["status"], row["owner_id"]) == ("pending", None)
    replayed: List[str] = []
    worker = EffectWorker(live, {fx.ROOM_DELETE: lambda effect: (replayed.append(effect["effect_id"]),
                                                                  live.claim_barrier(rid, effect["effect_id"]),
                                                                  log.delete_room(rid))})
    worker.kick()
    join_thread(worker._thread, "effect worker") if worker._thread is not None else None
    worker.stop()
    assert replayed == [barrier] and log.get_room(rid) is None


def test_shutdown_settles_the_owners_open_effects_deterministically(log, tmp_path):
    rid = _room(log, tmp_path, [_seat("codex", "codex")])
    store = EffectStore(log, "proc_a_0001")
    store.seat_turn(rid, "codex", "run_1").claim()
    barrier = store.open_barrier(rid)
    assert store.settle_owner_shutdown() == {"cancelled": 1, "released": 1}
    rows = {r["kind"]: r for r in _effects(log, rid)}
    assert (rows[fx.SEAT_TURN]["status"], rows[fx.SEAT_TURN]["error"]) == ("cancelled", fx.SHUTDOWN)
    assert (rows[fx.ROOM_DELETE]["effect_id"], rows[fx.ROOM_DELETE]["status"], rows[fx.ROOM_DELETE]["owner_id"]) == (
        barrier, "pending", None)
    assert not store.settle(rows[fx.SEAT_TURN]["effect_id"], "done")  # a late settle does not resurrect it


def test_startup_recovery_classifies_a_gone_owners_effects_runs_and_leases(tmp_path, monkeypatch):
    monkeypatch.setenv("CONCILE_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("CONCILE_LANG", "en")
    log = EventLog(db_path=tmp_path / "concile.db")
    gates = ReplayGates([])
    providers = scripted_providers(gates)
    orch = ConcileOrchestrator(event_log=log, **providers)
    try:
        rid = _room(log, tmp_path, [_seat("codex", "codex")])
        gone = EffectStore(log, "proc_gone_0001")
        run = log.create_run(room_id=rid, round_id="", mode="chat", prompt_preview="crashed",
                             seat_configs=[_seat("codex", "codex")])
        gone.seat_turn(rid, "codex", run["run_id"]).claim()
        orch.ledger.acquire_seat_lease(room_id=rid, seat_handle="codex", owner_id=gone.owner_id, owner_pid=DEAD_PID,
                                       ttl_seconds=45.0, run_id=run["run_id"])
        with log._write() as conn:  # the crashed process: still `running`, but its pid is gone
            conn.execute("UPDATE runs SET owner_pid = ? WHERE run_id = ?", (DEAD_PID, run["run_id"]))
            conn.execute("UPDATE seat_leases SET owner_pid = ? WHERE lease_key = ?", (DEAD_PID, f"owner:{gone.owner_id}"))

        counts = orch.effects.recover()
        assert counts == {"cancelled": 1, "replay": 0, "runs_interrupted": 1, "leases_released": 2}
        (effect,) = [r for r in _effects(log, rid) if r["kind"] == fx.SEAT_TURN]
        assert (effect["status"], effect["error"]) == ("cancelled", fx.OWNER_GONE)
        recovered = log.get_run(run["run_id"])
        assert recovered["status"] == "error"
        assert recovered["seat_states"]["codex"]["status"] == "interrupted"
        assert (orch.ledger.get_lease(f"seat:{rid}:codex") or {}).get("owner_id", "") == ""
        # The room is usable at once: the next claim of the seat succeeds.
        orch.effects.seat_turn(rid, "codex", "run_next").claim()
    finally:
        gates.abort()
        for p in providers.values():
            p.close()
        orch.close()
        log.close()


@pytest.mark.parametrize("stop_reason,stopped,aborted,outcome", [
    ("quorum_done", False, False, ("done", None)),
    ("quorum_consensus", False, False, ("done", None)),
    ("max_rounds", False, False, ("done", None)),
    ("need_human", False, False, ("done", None)),
    ("stagnation", False, False, ("done", None)),
    ("auto_off", False, False, ("done", None)),
    ("no_targets", False, False, ("done", None)),
    ("", False, False, ("done", None)),
    ("user_stop", False, False, ("cancelled", None)),  # a per-seat Stop ends the session without its Stop event
    ("user_stop", True, False, ("cancelled", None)),
    ("shutdown", True, False, ("cancelled", None)),
    ("superseded", False, False, ("cancelled", None)),
    ("quorum_done", True, False, ("cancelled", None)),  # the Stop arrived while the last decision was taken
    ("seat_error", False, False, ("failed", "seat_error")),
    ("seat_timeout", False, False, ("failed", "seat_timeout")),
    ("usage_limit", False, False, ("failed", "usage_limit")),
    ("", False, True, ("failed", fx.COORDINATOR_ERROR)),
    ("user_stop", True, True, ("failed", fx.COORDINATOR_ERROR)),
])
def test_autopilot_effect_outcome_follows_the_stop_reason(stop_reason, stopped, aborted, outcome):
    """C.3: one mapping from how an Autopilot session ended to the outcome of its `room.autopilot` effect."""
    assert fx.autopilot_outcome(stop_reason, stopped=stopped, aborted=aborted) == outcome


def test_seat_turns_and_the_autopilot_coordinator_record_their_effects(tmp_path, monkeypatch):
    monkeypatch.setenv("CONCILE_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("CONCILE_LANG", "en")
    log = EventLog(db_path=tmp_path / "concile.db")
    gates = ReplayGates([])
    providers = scripted_providers(gates)
    orch = ConcileOrchestrator(event_log=log, **providers)
    try:
        rid = _room(log, tmp_path, [_seat("codex", "codex"), _seat("pi", "pi")])
        out = orch.send_message(SendRequest(room_id=rid, prompt="@codex @pi Review the plan", wait_seconds=60))
        assert out["run"]["status"] == "completed"
        rows = _effects(log, rid)
        assert sorted((r["kind"], r["seat_handle"], r["status"], r["process_bound"]) for r in rows) == [
            (fx.SEAT_TURN, "codex", "done", 1), (fx.SEAT_TURN, "pi", "done", 1)]
        assert {json.loads(r["payload_json"])["run_id"] for r in rows} == {out["run_id"]}
        assert all(r["owner_id"] == orch.owner_id and r["finished_at"] >= r["claimed_at"] for r in rows)
        # The owner's process lease exists while it claims (and is released on close).
        assert orch.ledger.get_lease(f"owner:{orch.owner_id}")["owner_id"] == orch.owner_id
    finally:
        gates.abort()
        for p in providers.values():
            p.close()
        orch.close()
    with log._read() as conn:
        assert conn.execute("SELECT COUNT(*) FROM effects WHERE status IN ('pending', 'running')").fetchone()[0] == 0
        lease = conn.execute("SELECT owner_id FROM seat_leases WHERE lease_key = ?", (f"owner:{orch.owner_id}",)).fetchone()
        assert lease is None or lease["owner_id"] == ""
    log.close()


def test_a_seat_turn_whose_release_transaction_fails_leaves_the_room_deletable(tmp_path, monkeypatch):
    """End to end (`SeatTurn.release`): the combined lease-release/settle transaction of a finished seat fails
    once; the seat effect still settles and the seat lease is released, so the room can be deleted."""
    monkeypatch.setenv("CONCILE_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("CONCILE_LANG", "en")
    log = EventLog(db_path=tmp_path / "concile.db")
    gates = ReplayGates([])
    providers = scripted_providers(gates)
    orch = ConcileOrchestrator(event_log=log, **providers)
    orig_release = orch.ledger.release_leases
    failed: List[bool] = []

    def _release_leases(fences: Any, guard: Any = None) -> int:
        if guard is not None and not failed:
            failed.append(True)
            with log._write(guard):
                raise sqlite3.OperationalError("database is locked")
        return orig_release(fences, guard=guard)

    monkeypatch.setattr(orch.ledger, "release_leases", _release_leases)
    try:
        rid = _room(log, tmp_path, [_seat("codex", "codex")])
        out = orch.send_message(SendRequest(room_id=rid, prompt="@codex Review the plan", wait_seconds=60))
        assert out["run"]["status"] == "completed" and failed == [True]
        assert [(r["kind"], r["status"]) for r in _effects(log, rid)] == [(fx.SEAT_TURN, "done")]
        assert orch.ledger.get_lease(f"seat:{rid}:codex") is None
        assert orch.effects.room_blockers(rid) == {}
        assert orch.rooms.delete_room(rid, timeout=5.0) == []
        assert log.get_room(rid) is None
    finally:
        gates.abort()
        for p in providers.values():
            p.close()
        orch.close()
        log.close()
