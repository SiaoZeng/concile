"""Status enums, ALLOWED_TRANSITIONS and their guards on the write paths; migration 002 CHECK constraints (2B)."""

from __future__ import annotations

import ast
import itertools
import json
import logging
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
from concile import autopilot, cron_expr, db_schema, ledger_common
from concile.workflow import store as workflows
from concile.event_log import EventLog
from concile.execution_ledger import ExecutionLedger
from concile.ledger_common import (
    ALLOWED_TRANSITIONS,
    STATUS_ENUMS,
    TERMINAL_STATUSES,
    AutopilotReasonCode,
    AutopilotSignal,
    AutopilotStopReason,
    InvalidTransition,
    StatusEntity,
    is_allowed_transition,
    transition,
)
from concile.migrations_002_status_checks import (
    REPORT_META_KEY,
    STATUS_TABLES,
    legacy_status_target,
    status_check_clause,
    with_status_check,
)

ENTITIES = list(StatusEntity)


def _values(entity):
    return sorted(m.value for m in STATUS_ENUMS[entity])


def _pairs(entity):
    return list(itertools.product(_values(entity), repeat=2))


@pytest.fixture
def concile_logs(caplog):
    root = logging.getLogger("concile")  # the `concile` tree does not propagate to the root logger
    root.addHandler(caplog.handler)
    try:
        yield caplog
    finally:
        root.removeHandler(caplog.handler)


# --------------------------------------------------------------------------- value sets (single source)


def test_value_sets_are_the_enums_and_have_one_source():
    assert ledger_common.VALID_RUN_STATUSES == {
        "running", "completed", "partial_error", "error", "cancelled", "interrupted"}
    assert ledger_common.VALID_SEAT_STATUSES == {
        "queued", "running", "streaming", "completed", "error", "interrupted", "cancelled"}
    assert ledger_common.VALID_INTERACTION_STATUSES == {"pending", "resolved", "expired", "cancelled"}
    assert ledger_common.VALID_SCHEDULE_STATUSES == cron_expr.VALID_SCHEDULE_STATUSES
    assert ledger_common.TERMINAL_SCHEDULE_STATUSES == (
        cron_expr.VALID_SCHEDULE_STATUSES - cron_expr.NON_TERMINAL_SCHEDULE_STATUSES)
    # Re-exported, not redefined.
    assert workflows.VALID_WORKFLOW_STATUSES is ledger_common.VALID_WORKFLOW_STATUSES
    assert workflows.TERMINAL_WORKFLOW_STATUSES is ledger_common.TERMINAL_WORKFLOW_STATUSES
    assert autopilot.VALID_AUTO_MODES is db_schema.VALID_AUTO_MODES
    assert ledger_common.TERMINAL_WORKFLOW_STATUSES == {"completed", "cancelled"}
    assert ledger_common.UNSUCCESSFUL_WORKFLOW_STATUSES == {"failed", "rejected", "cancelled"}
    for entity in ENTITIES:
        assert ledger_common.RunStatus("error") == "error"  # str-enum: compares equal to the stored value
        assert TERMINAL_STATUSES[entity] <= set(_values(entity))


def test_migration_value_sets_match_the_enums():
    by_table = {table: values for table, _, values in STATUS_TABLES}
    assert by_table == {
        "runs": ledger_common.VALID_RUN_STATUSES,
        "goals": ledger_common.VALID_GOAL_STATUSES,
        "goal_attempts": ledger_common.VALID_ATTEMPT_STATUSES,
        "pending_interactions": ledger_common.VALID_INTERACTION_STATUSES,
        "workflows": ledger_common.VALID_WORKFLOW_STATUSES,
        "schedules": ledger_common.VALID_SCHEDULE_STATUSES,
    }


def _source_literals(path: Path, pattern: str):
    import re

    return set(re.findall(pattern, path.read_text(encoding="utf-8")))


def test_autopilot_vocabulary_enums_match_the_code():
    signals = set(autopilot._STATUS_ALIASES.values()) | {"cancelled", "timeout", "usage_limit", "error"}
    assert signals == {s.value for s in AutopilotSignal}
    source = REPO / "concile" / "autopilot.py"
    codes = (_source_literals(source, r'"reason_code":\s*"([a-z_]+)"')
             | _source_literals(source, r'\breason_code\s*=\s*"([a-z_]+)"'))
    assert codes == {c.value for c in AutopilotReasonCode}
    stop_literals = _source_literals(REPO / "concile" / "turns" / "coordinator.py", r'_finish\("([a-z_]+)"\)')
    assert stop_literals == {"superseded", "no_targets"}
    stops = {s.value for s in AutopilotStopReason}
    assert stop_literals | {"auto_off"} <= stops
    assert stops - {"superseded", "no_targets"} <= codes


def test_schedule_run_statuses_cover_every_scheduler_literal():
    import re

    source = (REPO / "concile" / "scheduler.py").read_text(encoding="utf-8")
    calls = re.findall(r"_record_run\((.*?)\)\n", source, re.S)
    literals = {m for call in calls for m in re.findall(r'\bstatus="([a-z_]+)"', call)}
    literals |= set(re.findall(r'history_status(?:=|\s*=\s*)"([a-z_]+)"', source))
    literals |= set(re.findall(r'new_status="([a-z_]+)"', source))  # gate failures record `history or new`
    literals |= {"claimed", "dispatching", "needs_reconcile"}  # computed in `_settle_one_dispatch` / migration 003
    assert literals and literals <= ledger_common.VALID_SCHEDULE_RUN_STATUSES, literals
    # A settled dispatch records the run's terminal status.
    assert ledger_common.TERMINAL_RUN_STATUSES <= ledger_common.VALID_SCHEDULE_RUN_STATUSES


# --------------------------------------------------------------------------- ALLOWED_TRANSITIONS


@pytest.mark.parametrize("entity", ENTITIES)
def test_transition_table_is_closed_over_the_value_set(entity):
    values = set(_values(entity))
    table = ALLOWED_TRANSITIONS[entity]
    assert set(table) <= values
    for old, targets in table.items():
        assert targets <= values and old not in targets, (entity, old)
    terminal = TERMINAL_STATUSES[entity]
    if entity == StatusEntity.SEAT:
        # A terminal seat never becomes active again; only its outcome can be settled again.
        assert all(table[status] == terminal - {status} for status in terminal)
        assert set(table) == values
        return
    # Terminal statuses are final; every open status has an exit.
    assert not set(table) & terminal
    assert set(table) == values - terminal


@pytest.mark.parametrize("entity", ENTITIES)
def test_every_disallowed_transition_raises_and_every_allowed_one_passes(entity, concile_logs):
    table = ALLOWED_TRANSITIONS[entity]
    for old, new in _pairs(entity):
        if old == new or new in table.get(old, frozenset()):
            assert transition(entity, old, new) == new and is_allowed_transition(entity, old, new)
            continue
        concile_logs.clear()
        with pytest.raises(InvalidTransition) as info:
            transition(entity, old, new, subject="x1")
        assert isinstance(info.value, ValueError)
        assert (info.value.entity, info.value.old, info.value.new) == (entity, old, new)
        assert not is_allowed_transition(entity, old, new)
        assert any(r.levelno == logging.WARNING and f"{old!r} -> {new!r}" in r.getMessage()
                   for r in concile_logs.records), (entity, old, new)


@pytest.mark.parametrize("entity", ENTITIES)
def test_unknown_values_are_rejected(entity):
    some = _values(entity)[0]
    for old, new in ((some, "bogus"), ("bogus", some), (None, some), (some, ""), ("bogus", "bogus")):
        with pytest.raises(InvalidTransition):
            transition(entity, old, new)


def test_documented_state_machine_decisions():
    def ok(entity, old, new):
        return is_allowed_transition(entity, old, new)

    run, seat, goal, att, wf = (StatusEntity.RUN, StatusEntity.SEAT, StatusEntity.GOAL, StatusEntity.ATTEMPT,
                                StatusEntity.WORKFLOW)
    assert ok(run, "running", "partial_error") and not ok(run, "completed", "error")
    # Seat runs move forward only and a terminal seat is final.
    assert ok(seat, "queued", "streaming") and not ok(seat, "streaming", "running")
    assert not ok(seat, "completed", "running") and not ok(seat, "completed", "streaming")
    # ...but a later workflow step (same seat, same run) or the provider's real outcome after a Stop settles it.
    assert ok(seat, "completed", "cancelled") and ok(seat, "cancelled", "completed")
    # Goals: no writer enters `verifying`; only a confirmed recovery resume re-enters `created`.
    assert ok(goal, "needs_reconcile", "created") and not ok(goal, "active", "created")
    assert not ok(goal, "active", "verifying") and ok(goal, "verifying", "active")
    assert not ok(goal, "completed", "active")
    assert ok(att, "reserved", "cancelled") and not ok(att, "completed", "running")
    # Workflows: only the verifier completes/rejects; failed/rejected reopen, completed/cancelled are final.
    assert ok(wf, "verifying", "completed") and not ok(wf, "running", "completed")
    assert ok(wf, "rejected", "running") and ok(wf, "failed", "verifying")
    assert not ok(wf, "cancelled", "running") and not ok(wf, "running", "created")


# --------------------------------------------------------------------------- guards on the write paths


@pytest.fixture
def ledger(tmp_path):
    log = EventLog(db_path=tmp_path / "concile.db")
    led = ExecutionLedger(log)
    try:
        room = log.ensure_room(title="Status Room", workspace_path=str(tmp_path))
        yield log, led, room["room_id"]
    finally:
        log.close()


def _seats():
    return [{"handle": "codex", "provider": "codex"}, {"handle": "claude", "provider": "claude"}]


def test_finish_run_rejects_a_non_terminal_or_unknown_status(ledger):
    log, _, rid = ledger
    run = log.create_run(room_id=rid, round_id="r1", mode="chat", prompt_preview="p", seat_configs=_seats())
    for bad in ("running", "failed", "done"):
        with pytest.raises(InvalidTransition):
            log.finish_run(run["run_id"], status=bad)
    assert log.get_run(run["run_id"])["status"] == "running"
    assert log.finish_run(run["run_id"], status="partial_error")["status"] == "partial_error"
    # A finished run is final; finishing it again is a no-op (compare-and-set on `running`).
    assert log.finish_run(run["run_id"], status="cancelled")["status"] == "partial_error"


def test_seat_guard_is_the_table(ledger):
    log, _, rid = ledger
    run = log.create_run(room_id=rid, round_id="r1", mode="chat", prompt_preview="p", seat_configs=_seats())
    rid_run = run["run_id"]
    log.coalescer.update_seat(rid_run, "codex", {"status": "running"})
    log.coalescer.update_seat(rid_run, "codex", {"status": "streaming", "partial_text": "a"})
    log.coalescer.update_seat(rid_run, "codex", {"status": "completed", "partial_text": "done"})
    # Late streaming data and a regression to an active state never touch a terminal seat.
    for patch in ({"partial_text": "late"}, {"activity": "late"}, {"status": "running"},
                  {"status": "streaming", "partial_text": "late"}, {"status": "queued"}):
        log.coalescer.update_seat(rid_run, "codex", patch)
        seat = log.get_run(rid_run)["seat_states"]["codex"]
        assert (seat["status"], seat["partial_text"], seat["activity"]) == ("completed", "done", ""), patch
    # A non-status field still lands on a terminal seat (e.g. the persisted event id).
    log.coalescer.update_seat(rid_run, "codex", {"event_id": "evt_1"})
    assert log.get_run(rid_run)["seat_states"]["codex"]["event_id"] == "evt_1"
    # The `only_if_status` compare-and-set precondition must name a real seat status.
    log.coalescer.update_seat(rid_run, "claude", {"activity": "waiting"}, only_if_status="queued")
    assert log.get_run(rid_run)["seat_states"]["claude"]["activity"] == "waiting"
    log.coalescer.update_seat(rid_run, "codex", {"event_id": "evt_2"}, only_if_status="queued")
    assert log.get_run(rid_run)["seat_states"]["codex"]["event_id"] == "evt_1"
    # A settled outcome may be replaced by another terminal outcome (e.g. the next workflow step's).
    log.coalescer.update_seat(rid_run, "codex", {"status": "cancelled", "error": "stopped"})
    assert log.get_run(rid_run)["seat_states"]["codex"]["status"] == "cancelled"
    with pytest.raises(InvalidTransition):
        log.coalescer.update_seat(rid_run, "claude", {"activity": "x"}, only_if_status="waiting")
    with pytest.raises(InvalidTransition):
        log.coalescer.update_seat(rid_run, "claude", {"status": "done"})
    assert log.get_run(rid_run)["seat_states"]["claude"]["status"] == "queued"


def test_goal_and_attempt_guards(ledger):
    _, led, rid = ledger
    goal = led.create_goal(room_id=rid, seat_handle="codex", provider="codex", objective="o")
    active = led.transition_goal(goal["goal_id"], status="active")
    for bad in ("created", "verifying"):
        with pytest.raises(InvalidTransition):
            led.transition_goal(goal["goal_id"], status=bad)
    assert led.get_goal(goal["goal_id"])["revision"] == active["revision"]
    assert led.transition_goal(goal["goal_id"], status="needs_reconcile")["status"] == "needs_reconcile"
    assert led.transition_goal(goal["goal_id"], status="created")["status"] == "created"

    attempt = led.create_attempt(goal_id=goal["goal_id"], run_id="run_x", seat_handle="codex")
    assert led.update_attempt(attempt["attempt_id"], status="running")["status"] == "running"
    assert led.update_attempt(attempt["attempt_id"], status="completed")["status"] == "completed"
    with pytest.raises(InvalidTransition):
        led.update_attempt(attempt["attempt_id"], status="running")
    with pytest.raises(InvalidTransition):
        led.update_attempt(attempt["attempt_id"], status="failed")
    # Field-only updates of an ended attempt stay possible.
    assert led.update_attempt(attempt["attempt_id"], partial_event_id="evt_9")["partial_event_id"] == "evt_9"


def test_interaction_guard_keeps_the_not_pending_error(ledger):
    _, led, rid = ledger
    inter = led.create_interaction(room_id=rid, seat_handle="codex", kind="approval", payload={}, scope={})
    led.resolve_interaction(inter["interaction_id"], room_id=rid, response={"decision": "approve"})
    with pytest.raises(InvalidTransition, match="not pending"):
        led.resolve_interaction(inter["interaction_id"], room_id=rid, response={"decision": "approve"})


# --------------------------------------------------------------------------- migration 002


def test_fresh_database_rejects_unknown_status_values(tmp_path):
    with closing(EventLog(tmp_path / "concile.db")) as log:
        rid = log.ensure_room(title="R", workspace_path=str(tmp_path))["room_id"]
    with closing(sqlite3.connect(tmp_path / "concile.db")) as conn:
        for table, _, values in STATUS_TABLES:
            sql = conn.execute("SELECT sql FROM sqlite_master WHERE name = ?", (table,)).fetchone()[0]
            assert status_check_clause(values) in sql, table
        inserts = {
            "runs": ("INSERT INTO runs (run_id, room_id, mode, status, created_at) VALUES ('r', ?, 'chat', ?, 1)",),
            "goals": ("INSERT INTO goals (goal_id, room_id, seat_handle, provider, objective, status, created_at, "
                      "updated_at) VALUES ('g', ?, 'codex', 'codex', 'o', ?, 1, 1)",),
            "pending_interactions": (
                "INSERT INTO pending_interactions (interaction_id, room_id, seat_handle, kind, payload_json, "
                "scope_json, status, created_at) VALUES ('i', ?, 'codex', 'approval', '{}', '{}', ?, 1)",),
            "workflows": ("INSERT INTO workflows (workflow_id, room_id, kind, objective, status, created_at, "
                          "updated_at) VALUES ('w', ?, 'review', 'o', ?, 1, 1)",),
            "schedules": ("INSERT INTO schedules (schedule_id, room_id, seat_handle, kind, expr, prompt, status, "
                          "created_at) VALUES ('s', ?, 'codex', 'once', '1', 'p', ?, 1)",),
        }
        for table, (sql,) in inserts.items():
            with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
                conn.execute(sql, (rid, "bogus"))
            valid = sorted(next(v for t, _, v in STATUS_TABLES if t == table))[0]
            conn.execute(sql, (rid, valid))
        conn.execute("INSERT INTO goal_attempts (attempt_id, goal_id, run_id, seat_handle, status, started_at) "
                     "VALUES ('a', 'g', 'r', 'codex', 'reserved', 1)")
        with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
            conn.execute("UPDATE goal_attempts SET status = 'failed ' WHERE attempt_id = 'a'")
        with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
            conn.execute("UPDATE runs SET status = 'failed' WHERE run_id = 'r'")


def test_legacy_targets_are_the_nearest_terminal_values():
    assert legacy_status_target("runs", "failed") == "error"
    assert legacy_status_target("runs", " Canceled ") == "cancelled"
    assert legacy_status_target("runs", "starting") == "error"
    assert legacy_status_target("goals", "error") == "failed"
    assert legacy_status_target("goals", "done") == "completed"
    assert legacy_status_target("goal_attempts", "lost") == "outcome_unknown"
    assert legacy_status_target("pending_interactions", "open") == "expired"
    assert legacy_status_target("workflows", "error") == "failed"
    assert legacy_status_target("schedules", "running") == "needs_reconcile"
    assert legacy_status_target("schedules", "Paused") == "paused"


def test_with_status_check_is_idempotent_and_keeps_every_other_byte():
    sql = ('CREATE TABLE "runs"(run_id TEXT PRIMARY KEY, "status" TEXT NOT NULL CHECK (status <> \'\'), '
           "note TEXT NOT NULL DEFAULT 'a,(b)', FOREIGN KEY(run_id) REFERENCES x(y))")
    values = frozenset({"a", "b"})
    once = with_status_check("runs", sql, values)
    assert once == ("CREATE TABLE runs (run_id TEXT PRIMARY KEY, \"status\" TEXT NOT NULL CHECK(status IN ('a', 'b')), "
                    "note TEXT NOT NULL DEFAULT 'a,(b)', FOREIGN KEY(run_id) REFERENCES x(y))")
    assert with_status_check("runs", once, values) == once
    with pytest.raises(ValueError):
        with_status_check("runs", "CREATE TABLE runs (run_id TEXT)", values)


def test_report_meta_key_is_absent_without_legacy_values(tmp_path):
    with closing(EventLog(tmp_path / "concile.db")):
        pass
    with closing(sqlite3.connect(tmp_path / "concile.db")) as conn:
        assert conn.execute("SELECT 1 FROM meta WHERE key = ?", (REPORT_META_KEY,)).fetchone() is None


def test_migration_002_report_is_json(tmp_path, concile_logs, monkeypatch):
    db = tmp_path / "concile.db"
    migrations = list(db_schema.MIGRATIONS)
    monkeypatch.setattr(db_schema, "MIGRATIONS", migrations[:1])  # a database that stopped at the baseline
    db_schema.migrate_database(db)
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("INSERT INTO rooms (room_id, title, created_at, updated_at) VALUES ('room_1', 't', 1, 1)")
        conn.execute("INSERT INTO runs (run_id, room_id, mode, status, created_at) "
                     "VALUES ('run_legacy', 'room_1', 'chat', 'failed', 1)")
    monkeypatch.setattr(db_schema, "MIGRATIONS", migrations)
    result = db_schema.migrate_database(db)
    assert result.applied == tuple(n for n, _, _ in migrations[1:])
    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute("SELECT status FROM runs WHERE run_id = 'run_legacy'").fetchone()[0] == "error"
        report = json.loads(conn.execute("SELECT value FROM meta WHERE key = ?", (REPORT_META_KEY,)).fetchone()[0])
    assert report["mapped"] == [{"table": "runs", "id": "run_legacy", "from": "failed", "to": "error"}]
    assert any("run_legacy" in r.getMessage() and "'failed'" in r.getMessage() for r in concile_logs.records)


def test_status_module_has_no_db_schema_import():
    # db_schema registers migration 002; importing db_schema from the migration would close a cycle.
    for name in ("migrations_002_status_checks", "ledger_common"):
        tree = ast.parse((REPO / "concile" / f"{name}.py").read_text(encoding="utf-8"))
        modules = {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
        assert "concile.db_schema" not in modules, name


def test_schedule_runs_writes_accept_only_known_statuses():
    import sqlite3

    from concile.scheduler import _record_run

    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE schedule_runs (schedule_run_id TEXT PRIMARY KEY, schedule_id TEXT, room_id TEXT, "
                 "slot REAL, missed INTEGER, owner_id TEXT, run_id TEXT, status TEXT, started_at REAL, "
                 "finished_at REAL, error TEXT)")
    common = dict(schedule_run_id="sr_1", schedule_id="sch_1", room_id="room_1", slot=1.0, missed=0, now=2.0)
    _record_run(conn, status="claimed", **common)
    with pytest.raises(ValueError, match="Unknown schedule_runs status"):
        _record_run(conn, status="bogus", **common)
    assert conn.execute("SELECT status FROM schedule_runs").fetchall() == [("claimed",)]
