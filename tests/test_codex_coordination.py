"""Replay the compact/goal boundary without a live CLI or wall-clock sleeps."""

import pytest

from concile import codex_adapter as adapter
from concile.codex_adapter import CodexAppServerClient, CodexRpcRejectedError
from concile.redaction import TurnExecutionError, TurnTimeoutError


def snapshot(turn=None, *, active=False):
    return {"thread": {"id": "th", "status": {"type": "active" if active else "idle"},
                       "turns": [turn] if turn else []}}


COMPACT = {"id": "c", "items": [{"type": "contextCompaction"}]}
GOAL = {"id": "g", "status": "inProgress", "items": [{"type": "agentMessage", "text": "working"}]}
KW = {"sandbox": "danger-full-access", "thread_id": "th"}
AUTO = {**KW, "slash_command": {"name": "compact"}, "automatic_compact": True}
ACTIVE = {"goal": {"threadId": "th", "status": "active"}}


@pytest.fixture
def client(monkeypatch):
    cl = CodexAppServerClient(codex_bin="/bin/false")
    monkeypatch.setattr(cl, "connect", lambda: "fake")
    return cl


@pytest.mark.parametrize("seconds", [133, 600])
def test_late_compact_receipt_restores_lost_notifications(client, monkeypatch, seconds):
    now = [0.]
    calls = []
    monkeypatch.setattr(adapter, "time", type("Clock", (), {"monotonic": lambda: now[0]}))

    def request(method, params, timeout):
        calls.append(method)
        if method == "thread/resume":
            return snapshot()
        if method == "thread/goal/get":
            return {"goal": None}
        if method == "thread/compact/start":
            client._handle_notification("turn/started", {"threadId": "th", "turn": {"id": "c"}})
            def wait(timeout):
                now[0] += timeout
                return client._compactions_by_thread["th"].done.is_set()
            client._compactions_by_thread["th"].done.wait = wait
            return {}
        assert method == "thread/read"
        busy = now[0] < seconds
        return snapshot(dict(COMPACT, status="inProgress" if busy else "completed"), active=busy)

    client._request = request
    result = client.run_turn("/compact", **AUTO)
    assert seconds <= now[0] <= seconds + 31
    assert result["turn_id"] == "c" and calls.count("thread/compact/start") == 1
    assert 1 <= calls.count("thread/read") <= 22


@pytest.mark.parametrize("observe", [True, False])
def test_resume_active_goal_observes_or_steers_once(client, observe):
    delivered, calls, statuses = [], [], []

    def request(method, params, timeout):
        calls.append(method)
        if method == "thread/resume":
            return snapshot(GOAL, active=True)
        if method == "thread/goal/get":
            return ACTIVE
        if method == "thread/read":
            return snapshot(GOAL, active=True)
        assert method == "turn/steer" and params["expectedTurnId"] == "g"
        return {"turnId": "g"}

    def finish(*args):
        client._handle_notification("thread/goal/updated", {"threadId": "th", "goal": {"status": "complete"}})
        client._handle_notification("turn/completed", {"threadId": "th", "turn": dict(GOAL, status="completed")})

    client._request = request
    out = client.run_turn("continue", **KW, observe_continuation=observe, on_turn_started=finish,
                          on_status=statuses.append, on_context_delivered=lambda: delivered.append(True))
    assert out["response"] == "working" and out["turn_id"] == "g"
    assert bool(delivered) == out["prompt_delivered"] == (not observe)
    assert calls.count("turn/steer") == int(not observe) and statuses


@pytest.mark.parametrize("rejected", [True, False])
def test_only_definite_compact_rejection_allows_another_send(client, rejected):
    calls = []
    def request(method, params, timeout):
        calls.append(method)
        if method in ("thread/resume", "thread/read"):
            return snapshot()
        if method == "thread/goal/get":
            return {"goal": None}
        assert method == "turn/start"
        if not rejected:
            raise TimeoutError("ACK lost")
        if calls.count(method) == 1:
            raise CodexRpcRejectedError(method, -32603, "ActiveTurnNotSteerable { turn_kind: Compact }")
        assert "thread/read" in calls
        turn = {"id": "ok", "status": "completed"}
        client._handle_notification("turn/completed", {"threadId": "th", "turn": turn})
        return {"turn": turn}
    client._request = request
    if rejected:
        client.run_turn("hi", **KW)
    else:
        with pytest.raises(TurnExecutionError) as err:
            client.run_turn("hi", **KW)
        assert err.value.outcome_unknown
    assert calls.count("turn/start") == 1 + int(rejected)


@pytest.mark.parametrize("wrong", ["thread", "turn", "item"])
def test_no_false_compact_success_on_incomplete_snapshot(client, monkeypatch, wrong):
    now = [0.]
    monkeypatch.setattr(adapter, "time", type("Clock", (), {"monotonic": lambda: now[0]}))
    calls = []

    def request(method, params, timeout):
        calls.append(method)
        if method == "thread/resume":
            return snapshot()
        if method == "thread/goal/get":
            return {"goal": None}
        if method == "thread/compact/start":
            client._handle_notification("turn/started", {"threadId": "th", "turn": {"id": "c"}})
            event = client._compactions_by_thread["th"].done
            def wait(timeout):
                now[0] += timeout
                return event.is_set()
            event.wait = wait
            return {}
        assert method == "thread/read"
        tr = dict(COMPACT, status="completed")
        if wrong == "turn":
            tr["id"] = "old"
        if wrong == "item":
            tr["items"] = []
        reply = snapshot(tr)
        if wrong == "thread":
            reply["thread"]["id"] = "foreign"
        return reply

    client._request = request
    with pytest.raises(TurnTimeoutError) as exc:
        client.run_turn("hi", timeout=125, **AUTO)
    assert exc.value.outcome_unknown and calls.count("thread/read") == 1
    assert "turn/start" not in calls


def test_goal_gap_and_clear_hold_tracker_through_child(client, monkeypatch):
    monkeypatch.setattr(adapter.time, "sleep", lambda _: None)
    calls = []

    def request(method, params, timeout):
        calls.append(method)
        if method == "thread/resume":
            return snapshot()
        if method == "thread/goal/get":
            return ACTIVE
        assert method == "thread/read"
        return snapshot(GOAL, active=True)

    def finish(*args):
        client._handle_notification("thread/goal/cleared", {"threadId": "th"})
        assert not client._turns_by_thread["th"].done.is_set()
        client._handle_notification("turn/completed", {"threadId": "th", "turn": dict(GOAL, status="completed")})

    client._request = request
    result = client.run_turn("continue", **KW, observe_continuation=True, on_turn_started=finish)
    assert result["goal_cleared"] and not result["prompt_delivered"]
    assert "turn/start" not in calls and "turn/steer" not in calls


def test_normal_turn_promoted_to_native_goal_keeps_tracking(client):
    def request(method, params, timeout):
        if method == "thread/resume":
            return snapshot()
        assert method == "turn/start"
        def emit(name, **payload):
            client._handle_notification(name, {"threadId": "th", **payload})
        emit("turn/started", turn={"id": "first"})
        emit("thread/goal/updated", **ACTIVE)
        emit("turn/completed", turn={"id": "first", "status": "completed"})
        assert not client._turns_by_thread["th"].done.is_set()
        emit("turn/started", turn={"id": "child"})
        emit("thread/goal/updated", goal={"threadId": "th", "status": "complete"})
        emit("turn/completed", turn={"id": "child", "status": "completed"})
        return {"turn": {"id": "first"}}
    client._request = request
    result = client.run_turn("work", **KW)
    assert result["turns_completed"] == 2 and result["turn_id"] == "child"


@pytest.mark.parametrize("state", [{"id": "th"}, {"id": "th", "status": {"type": "active"}, "turns": None},
                                  {"id": "other", "status": {"type": "idle"}, "turns": []}])
def test_managed_chat_never_sends_on_unknown_or_foreign_thread(client, monkeypatch, state):
    monkeypatch.setattr(adapter.time, "sleep", lambda _: None)
    calls = []
    def request(method, params, timeout):
        calls.append(method)
        return {"thread": state}
    client._request = request
    with pytest.raises(TurnExecutionError) as err:
        client.run_turn("hello", **KW, compaction_strategy="hybrid")
    assert err.value.outcome_unknown and set(calls) <= {"thread/resume", "thread/read"}


def test_busy_wait_cancellation_never_starts_another_turn(client, monkeypatch):
    calls = []
    cancelled = []
    monkeypatch.setattr(adapter.time, "sleep", lambda _: cancelled.append(True))
    def request(method, params, timeout):
        calls.append(method)
        return snapshot(dict(COMPACT, status="inProgress"), active=True)
    client._request = request
    with pytest.raises(adapter.TurnCancelledError):
        client.run_turn("hello", **KW, cancellation_requested=lambda: bool(cancelled))
    assert calls == ["thread/resume"]
