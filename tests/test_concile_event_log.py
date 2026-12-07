"""Unit tests for Concile SQLite WAL event log, seat configs, and @mention shared context."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from concile.event_log import EventLog
from concile.orchestrator import parse_mentions

_SYNTHETIC_SECRET = "sk" + "-conciletestsecret987654321"


def test_mentions_match_model_names_and_peers_stay_in_sync(tmp_path):
    log = EventLog(db_path=tmp_path / "concile.db")
    room = log.ensure_room(title="Projekt-Chat", workspace_path=str(tmp_path))
    seats = room["seat_configs"]

    # 1. `@Neon` resolves to the seat running `gemini-4-neon`, `@Sol` to `gpt-6.2-sol`.
    neon_targets = parse_mentions("@Neon prüfe bitte die API", seats)
    assert [t["handle"] for t in neon_targets] == ["antigravity"]

    sol_targets = parse_mentions("Hey @Sol was meinst du?", seats)
    assert [t["handle"] for t in sol_targets] == ["codex"]

    # No mention -> full group chat (all enabled seats).
    all_targets = parse_mentions("Lasst uns die Architektur besprechen", seats)
    assert [t["handle"] for t in all_targets] == ["antigravity", "codex", "hermes"]

    # 2. Simulate turn 1 (group chat -> Codex advances to seq 2)
    log.append_event(room["room_id"], author_seat="user", kind="question", round_id="r1", content="Start")
    ev_c1 = log.append_event(room["room_id"], author_seat="codex", kind="proposal", round_id="r1", content="Codex R1")
    log.upsert_seat_session(room["room_id"], "codex", external_thread_id="thr_c1", last_projected_seq=ev_c1["seq"])

    # 3. Turn 2: User specifically addresses `@Neon` (secret redacted too!). Codex does NOT run.
    log.append_event(
        room["room_id"],
        author_seat="user",
        kind="question",
        round_id="r2",
        target_seats=["antigravity"],
        content=f"@Neon ändere auth.ts bitte (token={_SYNTHETIC_SECRET})",
    )
    log.append_event(
        room["room_id"],
        author_seat="antigravity",
        kind="proposal",
        round_id="r2",
        content="Ich habe auth.ts auf JWT umgestellt.",
        metadata={"model": "gemini-4-neon-xhigh"},
    )

    # 4. Turn 3: Now Codex speaks -> Codex MUST receive both the `@Neon` question AND Neon's answer!
    log.append_event(room["room_id"], author_seat="user", kind="question", round_id="r3", content="Was sagst du dazu?")
    proj = log.build_projection(room["room_id"], target_seat="codex", mode="chat", current_round_id="r3")
    assert "@Neon ändere auth.ts bitte" in proj["text"]
    assert "User -> @antigravity" in proj["text"]
    assert "Ich habe auth.ts auf JWT umgestellt." in proj["text"]
    assert "gemini-4-neon-xhigh" in proj["text"]
    assert _SYNTHETIC_SECRET not in proj["text"]
    assert "<REDACTED>" in proj["text"]


def test_event_log_rejects_symlink_db(tmp_path):
    real_db = tmp_path / "real.db"
    real_db.write_text("", encoding="utf-8")
    link_db = tmp_path / "link.db"
    link_db.symlink_to(real_db)
    with pytest.raises(ValueError, match="symlink"):
        EventLog(db_path=link_db)


def test_projection_never_carries_a_same_round_peer_answer(tmp_path):
    """A parallel round's prompt is the same whether a peer's answer of that round landed before it or not.

    Regression (4S): the discuss/critique projection included a peer's answer to the round being answered
    whenever it was appended before the slower seat's prompt was built, so the prompt depended on scheduling.
    """
    log = EventLog(tmp_path / "events.db")
    try:
        room = log.ensure_room()["room_id"]
        log.append_event(room, author_seat="user", kind="question", round_id="r1", content="Which engine?")
        prior = [log.append_event(room, author_seat=seat, kind="proposal", round_id="r1", content=f"{seat}: A.")["seq"]
                 for seat in ("codex", "antigravity")]
        for mode in ("chat", "discuss", "critique"):
            before = log.build_projection(room, target_seat="codex", mode=mode, current_round_id="r2")
            assert before["projected_seqs"][-2:] == prior
            # The peer answers round r2 first (it is in flight in parallel with codex) ...
            peer = log.append_event(room, author_seat="antigravity", kind="critique", round_id="r2",
                                    content=f"Peer answer to r2 ({mode}).")
            after = log.build_projection(room, target_seat="codex", mode=mode, current_round_id="r2")
            # ... and codex's r2 prompt is unchanged: no same-round peer answer, nothing acknowledged for it.
            assert after["text"] == before["text"]
            assert after["projected_seqs"] == before["projected_seqs"]
            assert peer["seq"] not in after["projected_seqs"]
            # The answer is settled history for the next round.
            nxt = log.build_projection(room, target_seat="codex", mode=mode, current_round_id=f"r3-{mode}")
            assert peer["seq"] in nxt["projected_seqs"]
    finally:
        log.close()


def test_long_handover_and_peer_replies_are_not_truncated(tmp_path):
    log = EventLog(db_path=tmp_path / "concile.db")
    room = log.ensure_room(title="Long Handover", workspace_path=str(tmp_path))
    rid = room["room_id"]

    # Simulate a 23k-char pasted handover followed by an 8.5k peer answer and a short follow-up.
    long_paste = "START_HANDOVER " + ("x" * 23_000) + " END_HANDOVER_MARKER"
    peer_reply = "PEER_START " + ("y" * 8_500) + " PEER_END_MARKER"
    log.append_event(rid, author_seat="user", kind="question", round_id="r1", content=long_paste)
    log.append_event(rid, author_seat="antigravity", kind="proposal", round_id="r1", content=peer_reply)
    log.append_event(rid, author_seat="user", kind="question", round_id="r2", content="Wie fahren wir fort?")

    # Both normal chat (fresh seat) and discuss mode must transmit all three messages untruncated.
    for mode in ("chat", "discuss"):
        proj = log.build_projection(rid, target_seat="codex", mode=mode)
        assert "[truncated" not in proj["text"]
        assert "START_HANDOVER" in proj["text"]
        assert "END_HANDOVER_MARKER" in proj["text"]
        assert "PEER_END_MARKER" in proj["text"]
        assert "Wie fahren wir fort?" in proj["text"]

    # Even under a tight custom budget, short messages and the newest message stay intact.
    tight = log.build_projection(rid, target_seat="codex", mode="discuss", budget_chars=12_000)
    assert "Wie fahren wir fort?" in tight["text"]
    assert len(tight["text"]) <= 12_000


def test_reap_orphaned_runs_closes_dead_pid_and_keeps_live_pid(tmp_path):
    import sqlite3
    log = EventLog(db_path=tmp_path / "concile.db")
    room = log.ensure_room(title="Reap Test", workspace_path=str(tmp_path))
    r_live = log.create_run(
        room_id=room["room_id"], round_id="rnd1", mode="chat", prompt_preview="live", seat_configs=room["seat_configs"][:1]
    )
    r_dead = log.create_run(
        room_id=room["room_id"], round_id="rnd2", mode="chat", prompt_preview="dead", seat_configs=room["seat_configs"][:1]
    )
    # Mark r_dead as owned by a non-existent PID
    con = sqlite3.connect(str(tmp_path / "concile.db"))
    con.execute("UPDATE runs SET owner_pid = 99999999 WHERE run_id = ?", (r_dead["run_id"],))
    con.commit()
    con.close()

    assert log.reap_orphaned_runs() == 1
    assert log.get_run(r_live["run_id"])["status"] == "running"
    assert log.get_run(r_dead["run_id"])["status"] == "error"


def test_reap_and_finish_run_persist_deduplicated_partial_checkpoint_and_partial_error_status(tmp_path):
    import sqlite3

    log = EventLog(db_path=tmp_path / "concile.db")
    try:
        room = log.ensure_room(title="Checkpoint Test", workspace_path=str(tmp_path))
        rid = room["room_id"]
        seats = room["seat_configs"][:2]

        # 1. Mixed orphaned run: seat 0 completed, seat 1 was streaming partial text with secret -> partial_error + 1 deduplicated checkpoint
        r_orphan = log.create_run(room_id=rid, round_id="rnd_o", mode="chat", prompt_preview="orphan", seat_configs=seats)
        h0, h1 = seats[0]["handle"], seats[1]["handle"]
        log.coalescer.update_seat(r_orphan["run_id"], h0, {"status": "completed", "event_id": "evt_done_1", "partial_text": "Done"})
        log.coalescer.update_seat(
            r_orphan["run_id"],
            h1,
            {"status": "streaming", "partial_text": f"Halfway analysis token={_SYNTHETIC_SECRET}"},
        )
        log.coalescer.flush_all()
        con = sqlite3.connect(str(tmp_path / "concile.db"))
        con.execute("UPDATE runs SET owner_pid = 99999999 WHERE run_id = ?", (r_orphan["run_id"],))
        con.commit()
        con.close()

        assert log.reap_orphaned_runs() == 1
        # Calling reap again must be idempotent (0 new runs, 0 duplicate checkpoints)
        assert log.reap_orphaned_runs() == 0

        reaped = log.get_run(r_orphan["run_id"])
        assert reaped["status"] == "partial_error"
        assert reaped["seat_states"][h1]["status"] == "interrupted"
        cp_eid = reaped["seat_states"][h1].get("partial_event_id")
        assert cp_eid

        events = log.list_events(rid)
        cp_events = [e for e in events if e["kind"] == "system_note" and e["metadata"].get("partial_checkpoint") is True]
        assert len(cp_events) == 1
        cp = cp_events[0]
        assert cp["event_id"] == cp_eid
        assert cp["author_seat"] == h1
        assert cp["metadata"]["checkpoint_version"] == 1
        assert cp["metadata"]["run_id"] == r_orphan["run_id"]
        assert cp["metadata"]["seat_handle"] == h1
        assert cp["metadata"]["checkpoint_seq"] == 1
        assert "Halfway analysis" in cp["content"]
        assert _SYNTHETIC_SECRET not in cp["content"]
        assert "<REDACTED>" in cp["content"]

        # 2. finish_run on an errored seat with partial text commits deduplicated partial checkpoint atomically
        r_err = log.create_run(room_id=rid, round_id="rnd_e", mode="chat", prompt_preview="err", seat_configs=seats[:1])
        log.coalescer.update_seat(
            r_err["run_id"],
            h0,
            {"status": "error", "error": "boom", "partial_text": "Partial before boom", "partial_thinking": "secret chain"},
        )
        finished = log.finish_run(r_err["run_id"], status="error")
        assert finished["seat_states"][h0].get("partial_event_id")
        # Calling finish_run again must NOT create a duplicate checkpoint event
        log.finish_run(r_err["run_id"], status="error")
        cp_err = [
            e for e in log.list_events(rid)
            if e["kind"] == "system_note" and e["metadata"].get("partial_checkpoint") is True and e["metadata"].get("run_id") == r_err["run_id"]
        ]
        assert len(cp_err) == 1
        assert cp_err[0]["content"] == "Partial before boom"
        assert "secret chain" not in cp_err[0]["content"]
    finally:
        log.close()


def test_v041_legacy_db_migrates_additively_and_idempotently(tmp_path):
    """Create a real v0.4.1 SQLite DB without any P0-B tables/columns and migrate repeatedly."""
    import sqlite3

    db_path = tmp_path / "legacy_v041.db"
    con = sqlite3.connect(str(db_path))
    con.executescript(
        """
        CREATE TABLE rooms (
            room_id TEXT PRIMARY KEY,
            title TEXT NOT NULL,
            workspace_path TEXT NOT NULL DEFAULT '',
            conversation_id TEXT NOT NULL DEFAULT '',
            active_seats_json TEXT NOT NULL DEFAULT '["antigravity","codex","hermes"]',
            seat_configs_json TEXT NOT NULL DEFAULT '[]',
            layout TEXT NOT NULL DEFAULT 'stream',
            default_access_mode TEXT NOT NULL DEFAULT 'full-access',
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL
        );
        CREATE TABLE events (
            seq INTEGER PRIMARY KEY AUTOINCREMENT,
            event_id TEXT UNIQUE NOT NULL,
            room_id TEXT NOT NULL,
            round_id TEXT NOT NULL DEFAULT '',
            author_seat TEXT NOT NULL,
            kind TEXT NOT NULL,
            target_seats_json TEXT NOT NULL DEFAULT '[]',
            content TEXT NOT NULL,
            metadata_json TEXT NOT NULL DEFAULT '{}',
            created_at REAL NOT NULL
        );
        CREATE TABLE seat_sessions (
            room_id TEXT NOT NULL,
            seat_handle TEXT NOT NULL,
            external_thread_id TEXT NOT NULL DEFAULT '',
            transport TEXT NOT NULL DEFAULT '',
            last_projected_seq INTEGER NOT NULL DEFAULT 0,
            updated_at REAL NOT NULL,
            PRIMARY KEY(room_id, seat_handle)
        );
        CREATE TABLE runs (
            run_id TEXT PRIMARY KEY,
            room_id TEXT NOT NULL,
            round_id TEXT NOT NULL DEFAULT '',
            mode TEXT NOT NULL,
            status TEXT NOT NULL,
            prompt_preview TEXT NOT NULL DEFAULT '',
            seat_states_json TEXT NOT NULL DEFAULT '{}',
            dissent_json TEXT NOT NULL DEFAULT '{}',
            created_at REAL NOT NULL,
            completed_at REAL
        );
        CREATE TABLE meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL,
            updated_at REAL NOT NULL
        );
        INSERT INTO rooms (room_id, title, workspace_path, default_access_mode, created_at, updated_at)
        VALUES ('room_old', 'Legacy Room', '', 'full-access', 100.0, 100.0);
        INSERT INTO runs (run_id, room_id, round_id, mode, status, prompt_preview, created_at, completed_at)
        VALUES ('run_old', 'room_old', 'r1', 'chat', 'completed', 'old prompt', 100.0, 101.0);
        """
    )
    con.commit()
    con.close()

    # Run EventLog init twice to verify strict idempotency on legacy DB
    log1 = EventLog(db_path=db_path)
    log1.close()
    log2 = EventLog(db_path=db_path)
    try:
        room = log2.get_room("room_old")
        assert room is not None
        assert room["default_access_mode"] == "full-access"  # legacy preference preserved!
        old_run = log2.get_run("run_old")
        assert old_run is not None and old_run["status"] == "completed"

        con = sqlite3.connect(str(db_path))
        tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        for expected in ("goals", "goal_attempts", "seat_leases", "request_dedup", "pending_interactions", "schedules"):
            assert expected in tables, f"missing migrated table {expected}"
        room_cols = {r[1] for r in con.execute("PRAGMA table_info(rooms)").fetchall()}
        assert {"parent_room_id", "parent_event_seq", "worktree_enabled"}.issubset(room_cols)
        sess_cols = {r[1] for r in con.execute("PRAGMA table_info(seat_sessions)").fetchall()}
        assert {"parent_thread_id", "worktree_path", "last_usage_json"}.issubset(sess_cols)
        run_cols = {r[1] for r in con.execute("PRAGMA table_info(runs)").fetchall()}
        assert {"attempt_id", "goal_id", "cancel_seats_json"}.issubset(run_cols)
        # Existing non-goal run is NOT retroactively turned into a goal
        assert con.execute("SELECT COUNT(*) FROM goals").fetchone()[0] == 0
        con.close()
    finally:
        log2.close()


def test_explicit_recipients_require_one_enabled_match():
    seats = [
        {"handle": "reviewer", "provider": "codex", "enabled": True},
        {"handle": "builder", "provider": "codex", "enabled": True},
        {"handle": "paused", "provider": "hermes", "enabled": False},
    ]
    for message in ("@missing", "@codex", "@paused", "@builder @missing", "@all @missing"):
        with pytest.raises(ValueError):
            parse_mentions(message, seats)
    assert parse_mentions("@hermes", seats, include_disabled=True) == [seats[2]]
    assert parse_mentions("@reviewer.", seats) == [seats[0]]


def test_warm_projection_catches_up_in_order_and_includes_current_question(tmp_path):
    log = EventLog(tmp_path / "events.db")
    try:
        room = log.ensure_room()["room_id"]
        backlog = [log.append_event(room, author_seat="user", kind="question", content=f"Backlog {i}.")["seq"]
                   for i in range(20)]
        log.upsert_seat_session(room, "codex", external_thread_id="fixture")
        question = log.append_event(room, author_seat="user", kind="question", round_id="fresh", content="Current question.")
        first = log.build_projection(room, target_seat="codex", current_round_id="fresh")
        assert first["projected_seqs"] == backlog[:11] + [question["seq"]]
        assert "Current question." in first["text"]
        log.acknowledge_delivered_events(room, "codex", first["projected_seqs"])
        second = log.build_projection(room, target_seat="codex")
        assert second["projected_seqs"] == backlog[11:]
        notice = log.append_event(room, author_seat="codex", kind="system_note", content="Fixture terminal notice.",
                                  metadata={"terminal_notice": True, "partial_checkpoint": False})
        for mode in ("discuss", "critique"):
            assert notice["seq"] in log.build_projection(room, target_seat="codex", mode=mode)["projected_seqs"]
    finally:
        log.close()
