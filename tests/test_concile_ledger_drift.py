"""Rollback, provider generation and final receipt invariants from the live review."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
import sqlite3
import sys
import threading

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from concile.dispatch_models import SendRequest
from concile import db_schema
from concile.codex_adapter import CodexAdapter
from concile.event_log import EventLog
from concile.execution_ledger import ExecutionLedger, StaleInteractionError
from concile.orchestrator import ConcileOrchestrator


@pytest.mark.parametrize("legacy", [False, True])
def test_schema_error_rolls_back_all_ddl_and_retries(tmp_path, monkeypatch, legacy):
    db = tmp_path / "concile.db"
    schema = "SELECT type,name,sql FROM sqlite_master ORDER BY type,name"
    with closing(sqlite3.connect(db)) as conn:
        if legacy:
            conn.executescript("""
                CREATE TABLE rooms (
                    room_id TEXT PRIMARY KEY, title TEXT, workspace_path TEXT,
                    conversation_id TEXT, active_seats_json TEXT, created_at REAL, updated_at REAL);
                INSERT INTO rooms VALUES ('room_old','Preserved','','','[]',1,1);
            """)
        before = conn.execute(schema).fetchall()
    (number, name, baseline), *later = db_schema.MIGRATIONS

    def broken_baseline(conn):
        baseline(conn)  # every baseline DDL runs, then the migration fails inside its transaction
        conn.execute("CREATE INDEX broken ON missing(column)")

    with monkeypatch.context() as patch:
        patch.setattr(db_schema, "MIGRATIONS", [(number, name, broken_baseline), *later])
        with pytest.raises(sqlite3.OperationalError, match="missing"):
            EventLog(db)
    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute(schema).fetchall() == before
    for _ in range(2):
        with closing(EventLog(db)) as log:
            if legacy:
                assert log.get_room("room_old")["title"] == "Preserved"
            with log._read() as conn:
                assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
                assert not conn.execute("PRAGMA foreign_key_check").fetchall()
                assert "provider_goal_created_at" in {r["name"] for r in conn.execute("PRAGMA table_info(goals)")}


@pytest.mark.parametrize("terminal", ["completed", "failed"])
def test_terminal_receipt_and_unknown_outcome_are_monotonic(tmp_path, terminal):
    with closing(EventLog(tmp_path / "concile.db")) as log:
        ledger = ExecutionLedger(log)
        rid = log.create_room(title="R", workspace_path=str(tmp_path))["room_id"]
        ledger.reserve_request("req_1", scope_room_id=rid, action="send", payload={})

        def update(status):
            return ledger.update_request("req_1", scope_room_id=rid, status=status, result={"status": status})

        pending = update("outcome_unknown")
        assert update("in_flight") == pending
        receipt = update(terminal)
        for status in ("reserved", "in_flight", "outcome_unknown", "failed", "completed"):
            assert update(status) == receipt


@pytest.fixture
def goal_room(tmp_path):
    class Provider:
        def get_goal(self, tid):
            assert tid == "thread1"
            return {"goal": self.sample()}

    provider = Provider()
    with closing(ConcileOrchestrator(event_log=EventLog(tmp_path / "db"), codex=provider)) as orch:
        room = orch.log.create_room(title="Review", workspace_path=str(tmp_path), default_access_mode="full-access",
                                    seat_configs=[{"handle": "codex", "provider": "codex", "access_mode": "full-access"}])
        rid = room["room_id"]

        def create(**fields):
            return orch.ledger.create_goal(room_id=rid, seat_handle="codex", provider="codex", objective="Check",
                                           external_thread_id="thread1", **fields)

        def status():
            return orch.send_message(SendRequest(room_id=rid, prompt="@codex /goal status"))["goal"]

        yield orch, provider, create, status


def test_terminal_goal_rejects_foreign_status_and_keeps_completion_timestamp(goal_room):
    orch, provider, create, status = goal_room
    goal = create(status="completed", provider_goal_id="one")
    provider.sample = lambda: pytest.fail("A terminal history entry does not own today's native goal")
    assert status() == goal
    with pytest.raises(StaleInteractionError):
        orch.ledger.transition_goal(goal["goal_id"], status="paused")
    assert orch.ledger.transition_goal(goal["goal_id"], status="completed", used_tokens_delta=23) == goal


def test_codex_goal_sample_checks_thread_objective_and_generation(goal_room):
    orch, provider, create, status = goal_room
    goal = create(status="active")
    ref = {"objective": "Check", "threadId": "thread1", "createdAt": 5, "status": "paused", "tokensUsed": 23}
    provider.sample = lambda: ref
    assert status() == goal  # A legacy goal with no identity can be displayed safely.
    goal = orch.ledger.transition_goal(goal["goal_id"], provider_goal_created_at=5)
    for change in ({"createdAt": 6}, {"objective": "Other"}, {"threadId": "other"}, {"createdAt": True}):
        provider.sample = lambda: {**ref, **change}
        assert status() == goal
    provider.sample = lambda: ref
    result = status()
    assert (result["status"], result["used_tokens"]) == ("paused", 23)
    assert status() == result


def test_long_goal_compares_the_full_objective_even_with_identical_previews(goal_room):
    orch, provider, _, status = goal_room
    rid = orch.log.list_rooms()[0]["room_id"]
    prefix = "Check the result. " * 1_000
    expected = prefix + "blue"
    other = prefix + "gold"
    goal = orch.ledger.create_goal(room_id=rid, seat_handle="codex", provider="codex", objective=expected,
                                   status="active", external_thread_id="thread1")
    goal = orch.ledger.transition_goal(goal["goal_id"], provider_goal_created_at=5)
    assert len(goal["objective"]) < len(expected)
    sample = {"threadId": "thread1", "createdAt": 5, "status": "paused", "tokensUsed": 2}
    provider.sample = lambda: {**sample, "objective": other}
    assert status() == goal
    provider.sample = lambda: {**sample, "objective": expected}
    assert status()["used_tokens"] == 2


def test_overlapping_goal_status_reads_and_single_attempt_accounting(goal_room):
    orch, provider, create, status = goal_room
    started, release = threading.Event(), threading.Event()
    goal = create(status="active", provider_goal_id="one")
    remote = {"id": "one", "status": "complete", "tokensUsed": 23}
    provider.sample = lambda: {**remote, "id": "two"}
    assert status() == goal

    attempt = orch.ledger.create_attempt(goal_id=goal["goal_id"], run_id="run_review", seat_handle="codex")
    provider.sample = lambda: remote
    observed = status()
    assert observed["native_observation"] == {"status": "completed", "used_tokens": 23, "used_seconds": 0}
    assert orch.ledger.get_goal(goal["goal_id"]) == goal  # The owner still has to charge this attempt.
    orch.ledger.update_attempt(attempt["attempt_id"], status="completed", ended=True)

    def paused_before_completion():
        started.set()
        assert release.wait(timeout=5)
        return {**remote, "status": "paused", "tokensUsed": 13}

    provider.sample = paused_before_completion
    with ThreadPoolExecutor(max_workers=1) as executor:
        late = executor.submit(status)
        try:
            assert started.wait(timeout=5)
            provider.sample = lambda: remote
            result = status()
        finally:
            release.set()
        assert late.result(timeout=5) == result
    assert orch.ledger.get_goal(goal["goal_id"]) == result
    assert (result["status"], result["used_tokens"]) == ("completed", 23)


def test_codex_goal_ack_binds_generation_before_first_turn(tmp_path, monkeypatch):
    adapter = CodexAdapter(codex_bin="/bin/true")
    client = adapter._client
    monkeypatch.setattr(client, "connect", lambda: "codex_app_server_stdio")
    with closing(ConcileOrchestrator(event_log=EventLog(tmp_path / "db"), codex=adapter)) as orch:
        room = orch.log.create_room(title="Binding", workspace_path=str(tmp_path), default_access_mode="full-access",
                                    seat_configs=[{"handle": "codex", "provider": "codex", "access_mode": "full-access"}])
        rid = room["room_id"]
        seen = []

        def respond(method, params, timeout=30):
            if method == "thread/start":
                return {"thread": {"id": "thread1"}, "model": "sample"}
            if method == "thread/goal/set":
                return {"goal": {"threadId": "thread1", "objective": params["objective"], "createdAt": 987}}
            if method == "turn/start":
                seen.append(orch.ledger.get_active_seat_goal(rid, "codex")["provider_goal_created_at"])
                raise RuntimeError("End the test at first native turn")
            raise AssertionError(method)

        monkeypatch.setattr(client, "_request", respond)
        orch.send_message(SendRequest(room_id=rid, prompt="@codex /goal Check", wait_seconds=5))
        assert seen == [987]
