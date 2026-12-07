"""Regenerate the legacy database fixtures from the REAL code of an old Concile release.

The fixtures in this directory are produced by the schema code of the release itself, never
hand-written, so the migration tests exercise exactly the shapes users have on disk. Only small
SYNTHETIC data is inserted; the user's real database (`~/.concile`) is never read.

| Fixture          | Code                                                                        |
|------------------|-----------------------------------------------------------------------------|
| `db_v1_0_0.sql`  | tag `v1.0.0`                                                                |
| `db_v1_0_1.sql`  | tag `v1.0.1`                                                                |
| `db_v1_1_0.sql`  | tag `v1.1.0`                                                                |
| `db_v1_2_0.sql`  | `0b255ee` (1.2.0 release candidate, the last code before the migration runner) |

Usage (from the repository root; the temporary worktree lives in the system temp dir):

    tmp="$(mktemp -d)/concile-v100"
    git worktree add --detach "$tmp" v1.0.0
    /usr/bin/python3 tests/fixtures/make_db_fixtures.py "$tmp" tests/fixtures/db_v1_0_0.sql
    git worktree remove "$tmp"

The dump is taken with the `sqlite3` CLI `.dump`.
"""

from __future__ import annotations

import inspect
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path

# Rows that the one-time fixes of the old ad-hoc startup code would touch. The migration
# tests assert that migration 001 applies these fixes exactly once.
LEGACY_WRITER_MESSAGE = "Choose a primary writer or provision per-seat worktrees before dispatching multiple writers."
FIXTURE_WORKSPACE = "/tmp/concile-fixture/workspace"
FIXTURE_WORKTREE = "/tmp/concile-fixture/worktrees/codex"
RUN_STATUSES = ("completed", "partial_error", "error", "cancelled", "interrupted")


def _populate(repo: Path, data_dir: Path) -> Path:
    sys.path.insert(0, str(repo))
    os.environ["CONCILE_DATA_DIR"] = str(data_dir)
    from concile.event_log import EventLog
    from concile.execution_ledger import ExecutionLedger
    from concile.scheduler import ConcileScheduler
    from concile.workflow.engine import WorkflowEngine

    workspace = data_dir / "workspace"
    workspace.mkdir(parents=True)
    db_path = data_dir / "concile.db"
    log = EventLog(db_path=db_path)
    ledger = ExecutionLedger(log)
    engine = WorkflowEngine(log, ledger)
    scheduler = ConcileScheduler(log, lambda _job: None)
    log.set_locale("de")
    room_a = log.create_room(title="Fixture Room A", workspace_path=str(workspace), default_access_mode="full-access")
    room_b = log.create_room(title="Fixture Room B", workspace_path=str(workspace), default_access_mode="read-only")
    room_c = log.fork_room(room_a["room_id"], title="Fixture Fork")
    rid_a, rid_b = room_a["room_id"], room_b["room_id"]
    if "auto_mode" in inspect.signature(log.create_room).parameters:
        # Autopilot rooms exist since v1.1.0 (rooms.auto_mode / auto_max_rounds / auto_compact).
        log.create_room(title="Fixture Autopilot", workspace_path=str(workspace), default_access_mode="turbo",
                        auto_mode="consensus", auto_max_rounds=20, auto_compact=False)

    question = log.append_event(rid_a, author_seat="user", kind="question", content="Synthetic question?",
                                round_id="rnd_1")
    log.append_event(rid_a, author_seat="codex", kind="proposal", content="Synthetic answer.", round_id="rnd_1",
                     metadata={"provider": "codex", "usage": {"tokens": 12}})
    log.append_event(rid_b, author_seat="user", kind="question", content="Zweite Frage äöü 你好",
                     round_id="rnd_2")
    seats = room_a["seat_configs"][:2]
    run_ids = []
    for index in range(len(RUN_STATUSES)):
        run = log.create_run(room_id=rid_a, round_id=f"rnd_r{index}", mode="chat",
                             prompt_preview=f"synthetic prompt {index}", seat_configs=seats)
        run_ids.append(run["run_id"])
    goal = ledger.create_goal(room_id=rid_a, seat_handle="codex", provider="codex", objective="Synthetic goal",
                              acceptance_criteria="Tests pass", budget_tokens=1000)
    attempt = ledger.create_attempt(goal_id=goal["goal_id"], run_id=run_ids[0], seat_handle="codex",
                                    external_thread_id="thread_fixture")
    ledger.reserve_request("req_fixture_ok", scope_room_id=rid_a, action="send", payload={"prompt": "x"})
    ledger.update_request("req_fixture_ok", scope_room_id=rid_a, status="completed", run_id=run_ids[0],
                          result={"status": "completed"})
    ledger.create_interaction(room_id=rid_a, seat_handle="codex", kind="approval", run_id=run_ids[1],
                              payload={"command": "synthetic"}, scope={"cwd": FIXTURE_WORKSPACE},
                              interaction_id="int_fixture_api")
    workflow = engine.start_workflow(rid_a, "review", "Synthetic review objective", acceptance_criteria="No findings",
                                     builder_seat="codex", verifier_seat="claude")
    scheduler.create_schedule(room_id=room_c["room_id"], seat_handle="codex", kind="cron", expr="0 9 * * *",
                              prompt="Synthetic scheduled prompt", schedule_id="sch_fixture_cron")
    scheduler.create_schedule(room_id=room_c["room_id"], seat_handle="codex", kind="cron", expr="30 7 * * 1",
                              prompt="Synthetic paused prompt", status="paused", budget={"max_tokens": 500},
                              schedule_id="sch_fixture_paused")
    log.close()

    now = time.time()
    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA foreign_keys = ON")
    with conn:
        conn.execute("UPDATE rooms SET workspace_path = ?", (FIXTURE_WORKSPACE,))
        # A room inserted without an explicit access mode stores the old column default.
        conn.execute("INSERT INTO rooms (room_id, title, created_at, updated_at) VALUES ('room_dflt0001', "
                     "'Fixture Default Room', ?, ?)", (now, now))
        conn.execute("UPDATE events SET metadata_json = json_set(metadata_json, '$.fixture', 1) WHERE seq = ?",
                     (question["seq"],))
        conn.execute("INSERT INTO rewind_bases (seq, workspace_path, base_head) VALUES (?, ?, ?)",
                     (question["seq"], FIXTURE_WORKSPACE, "0" * 40))
        for run_id, status in zip(run_ids, RUN_STATUSES):
            conn.execute("UPDATE runs SET status = ?, completed_at = ? WHERE run_id = ?", (status, now, run_id))
        conn.execute("UPDATE goals SET status = 'active' WHERE goal_id = ?", (goal["goal_id"],))
        conn.execute("UPDATE goal_attempts SET status = 'completed', ended_at = ? WHERE attempt_id = ?",
                     (now, attempt["attempt_id"]))
        # Legacy seat session whose worktree predates `room_worktree_bindings` (backfill target).
        conn.execute("INSERT INTO seat_sessions (room_id, seat_handle, external_thread_id, transport, "
                     "last_projected_seq, updated_at, worktree_path) VALUES (?, 'codex', 'thread_fixture', "
                     "'app-server', 2, ?, ?)", (rid_a, now, FIXTURE_WORKTREE))
        conn.execute("INSERT INTO seat_sessions (room_id, seat_handle, updated_at) VALUES (?, 'claude', ?)",
                     (rid_b, now))
        conn.execute("INSERT INTO seat_leases VALUES ('seat:fixture', ?, 'codex', 'thread_fixture', 'owner_fixture', "
                     "4242, 3, ?, ?, ?, ?, ?)", (rid_a, run_ids[0], attempt["attempt_id"], now, now, now + 60))
        # Receipts: one legacy writer-guard rejection (one-time fix target) and one unrelated unknown outcome.
        for req_id, message in (("req_fixture_legacy", LEGACY_WRITER_MESSAGE), ("req_fixture_other", "Other error.")):
            conn.execute("INSERT INTO request_dedup VALUES (?, ?, 'send', ?, 'outcome_unknown', '', '', ?, ?, ?)",
                         (req_id, rid_a, "ab" * 32, json.dumps({"error": message}, ensure_ascii=False), now, now))
        for iid, kind in (("int_fixture_approval", "approval"), ("int_fixture_handover", "handover_confirm"),
                          ("int_fixture_current", "handover_confirm")):
            conn.execute("INSERT INTO pending_interactions (interaction_id, room_id, run_id, goal_id, seat_handle, "
                         "kind, payload_json, scope_json, status, created_at, expires_at) VALUES "
                         "(?, ?, ?, ?, 'codex', ?, '{}', '{}', 'pending', ?, ?)",
                         (iid, rid_a, run_ids[0], goal["goal_id"], kind, now, now + 3600))
        # Workflow artifacts still holding a staged handover payload inline (one-time fix target).
        artifacts = {"handovers": {"int_fixture_handover": {"target_seat": "claude",
                                                             "_staged_workspace_payload": {"diff": "synthetic"}}}}
        conn.execute("UPDATE workflows SET artifacts_json = ?, status = 'needs_handover', driver_run_id = ? "
                     "WHERE workflow_id = ?", (json.dumps(artifacts), run_ids[0], workflow["workflow_id"]))
        conn.execute("INSERT INTO workflow_handovers VALUES ('int_fixture_current', ?)",
                     (json.dumps({"diff": "already split"}),))
        if conn.execute("PRAGMA foreign_key_check").fetchall():
            raise RuntimeError("synthetic fixture violates foreign keys")
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    conn.close()
    return db_path


def main(argv: list) -> int:
    if len(argv) != 3:
        sys.stderr.write(__doc__ or "")
        return 2
    repo = Path(argv[1]).resolve()
    out = Path(argv[2]).resolve()
    with tempfile.TemporaryDirectory(prefix="concile-fixture-") as tmp:
        db_path = _populate(repo, Path(tmp) / "data")
        dump = subprocess.run(["sqlite3", str(db_path), ".dump"], check=True, capture_output=True, text=True).stdout
    if tmp in dump or str(Path.home()) in dump or str(repo) in dump:
        raise RuntimeError("fixture dump leaked a local path")
    out.write_text(dump, encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
