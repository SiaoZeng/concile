"""Evidence boundaries for goals, session counters and context requests."""

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from concile.codex_adapter import CodexTurnError
from concile.dispatch_models import SendRequest
from concile.event_log import EventLog
from concile.orchestrator import ConcileOrchestrator
from concile.redaction import TurnExecutionError
from concile_server import ConcileServer
from test_concile_p1_integration import _StubProvider


@pytest.fixture
def room(tmp_path):
    log = EventLog(tmp_path / "evidence.db")
    provider = _StubProvider("claude", response="Blocked. Missing input.")
    orch = ConcileOrchestrator(event_log=log, claude=provider, codex=_StubProvider("codex"))
    rid = log.create_room(workspace_path=str(tmp_path), seat_configs=[
        {"handle": "alpha", "provider": "claude", "access_mode": "full-access"},
        {"handle": "beta", "provider": "codex", "access_mode": "full-access"}])["room_id"]
    try:
        yield orch, rid, provider
    finally:
        orch.close()
        log.close()


def dispatch(orch, rid, action, **fields):
    reply = ConcileServer(orch).handle_rpc({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
        "name": "concile_app_dispatch", "arguments": {"room_id": rid, "action": action, **fields}}})
    return reply["result"]


@pytest.mark.parametrize("both", [False, True])
def test_text_is_contribution_until_reviewed(room, both):
    orch, rid, provider = room
    orch.codex.extra_result = {"goal_state": {"status": "completed"}}
    result = orch.send_message(SendRequest(room_id=rid, prompt=("" if both else "@alpha ") + "/goal verify",
                                          wait_seconds=5))
    assert result["run"]["status"] == "completed"
    if both:
        assert orch.ledger.get_goal(result["goal_ids"]["beta"])["status"] == "completed"
    goal = orch.ledger.get_active_seat_goal(rid, "alpha")
    assert goal["status"] == "blocked" and goal["checkpoint"]["review_event_id"]
    assert len([ev for ev in orch.log.list_events(rid) if ev["content"] == provider.response]) == 1
    assert orch.ledger.latest_attempt(goal["goal_id"])["status"] == "completed"
    args = dict(goal_id=goal["goal_id"], expected_goal_revision=goal["revision"])
    assert dispatch(orch, rid, "confirm_goal", **dict(args, expected_goal_revision=goal["revision"]-1))["isError"]
    assert not dispatch(orch, rid, "confirm_goal", **args)["isError"]
    assert dispatch(orch, rid, "confirm_goal", **args)["isError"]
    assert orch.ledger.get_goal(goal["goal_id"])["status"] == "completed"
    assert len(provider.turn_calls) == 1


def test_session_costs_and_failed_attempt(room):
    orch, rid, provider = room
    for cost in [0.6, 0.8, 0.8, 0.2, 0.4]:
        provider.extra_result = {"cost_usd": cost, "usage": {"cost_usd": cost, "cost_scope": "session"}}
        orch.send_message(SendRequest(room_id=rid, prompt="@alpha measure", wait_seconds=5))
    events = [e["metadata"] for e in orch.log.list_events(rid) if e["kind"] == "proposal"]
    assert [m.get("cost_usd") for m in events] == [0.6, 0.2, 0.0, None, 0.2]
    assert events[3]["usage"]["cost_uncertain"]
    def fail(*args, **kw):
        raise TurnExecutionError("partial", partial_text="incomplete", thread_id=kw["session_id"],
                                 usage={"cost_usd": 0.5, "cost_scope": "session"})
    provider.run_turn = fail
    orch.send_message(SendRequest(room_id=rid, prompt="@alpha fail", wait_seconds=5))
    checkpoint = next(e for e in orch.log.list_events(rid) if e["metadata"].get("partial_checkpoint"))
    assert checkpoint["metadata"]["cost_usd"] == pytest.approx(0.1)
    assert orch.log.get_seat_session(rid, "alpha")["last_usage"]["session_cost_usd"] == 0.5


@pytest.mark.parametrize("confirmed", [False, True])
def test_failed_turn_evidence_distinguishes_projection_and_receipt(room, confirmed, monkeypatch):
    orch, rid, _ = room
    records = []
    monkeypatch.setattr("concile.turns.seat_turn.logger.info", lambda fmt, *args: records.append(fmt % args))

    def fail(*args, **kw):
        if confirmed:
            kw["on_context_delivered"]()
        raise CodexTurnError("declined", error_info={"cyberPolicy": {"detail": "private"}},
                             partial_text="private", turn_id="private" if confirmed else "")

    orch.codex.run_turn = fail
    result = orch.send_message(SendRequest(room_id=rid, prompt="@beta private", wait_seconds=5))
    run = orch.log.get_run(result["run"]["run_id"])
    diag = run["seat_states"]["beta"]["failure_diagnostics"]
    question = next(e for e in orch.log.list_events(rid) if e["kind"] == "question")
    assert diag["projected_seqs"] == [question["seq"]]
    assert diag["context_confirmed"] is confirmed
    assert diag["turn_identified"] is confirmed
    assert diag["provider_code"] == "cyberPolicy"
    record, = [r for r in records if r.startswith("turn_failure ")]
    assert "private" not in record and "private" not in json.dumps(diag)
    assert json.loads(record.split(" ", 1)[1])["run_id"] == run["run_id"]


def test_native_goal_counts_only_its_own_tokens(room):
    orch, rid, _ = room
    for command, tokens, status in [("verify", 71, "paused"), ("resume", 99, "completed")]:
        usage = {"goal_tokens": tokens}
        if command == "verify":
            usage.update(token_scope="thread", total_tokens=50000)
        orch.codex.extra_result = {"usage": usage,
                                   "goal_state": {"status": status}}
        result = orch.send_message(SendRequest(room_id=rid, prompt=f"@beta /goal {command}", wait_seconds=5))
        goal = orch.ledger.get_goal(result["goal_id"])
        assert goal["used_tokens"] == tokens
        assert goal["status"] == status


def test_explicit_budget_required_after_session_cost_reset(room):
    orch, rid, provider = room

    def send(command):
        return orch.send_message(SendRequest(room_id=rid, prompt=f"@alpha /goal {command}", wait_seconds=5))

    provider.extra_result = {"usage": {"cost_usd": 0.6, "cost_scope": "session"}}
    gid = send("measure")["goal_id"]
    send("budget usd=1.00")
    provider.extra_result = {"usage": {"cost_usd": 0.2, "cost_scope": "session"}}
    send("resume")
    goal = orch.ledger.get_goal(gid)
    assert goal["status"] == "budget_limited" and goal["checkpoint"]["cost_uncertain"]
    with pytest.raises(ValueError):
        send("resume")
    assert len(provider.turn_calls) == 2
    send("budget usd=1.50")
    assert not orch.ledger.get_goal(gid)["checkpoint"].get("cost_uncertain")


def test_independent_turn_costs_are_additive(room):
    orch, rid, provider = room
    for cost in [0.6, 0.8]:
        provider.extra_result = {"usage": {"cost_usd": cost, "cost_scope": "turn"}}
        orch.send_message(SendRequest(room_id=rid, prompt="@alpha measure", wait_seconds=5))
    assert sum(e["metadata"].get("cost_usd", 0) for e in orch.log.list_events(rid)) == pytest.approx(1.4)
