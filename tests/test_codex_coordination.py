"""Replay the compact/goal boundary without a live CLI or wall-clock sleeps."""

import pytest

from concile import codex_adapter as adapter
from concile.codex_adapter import CodexAdapter, CodexAppServerClient, CodexRpcRejectedError
from concile.providers.transport import RpcConnectionClosed, RpcRemoteError, RpcTimeout
from concile.redaction import SessionResumeError, TurnExecutionError, TurnTimeoutError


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
    assert err.value.stage == ("resume_mismatch" if state["id"] == "other" else "thread_state_unknown")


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


@pytest.mark.parametrize("options", [
    {"compaction_strategy": "hybrid"}, {"compaction_strategy": "provider_managed"},
    {"compaction_strategy": "concile_managed"}, {"observe_continuation": True},
])
@pytest.mark.parametrize("prefer_app_server", [True, False])
def test_exec_cannot_resume_an_unverified_thread_or_observe_a_goal(monkeypatch, options, prefer_app_server):
    driver = CodexAdapter(codex_bin="/bin/false", prefer_app_server=prefer_app_server)
    calls = []

    class Disconnected:
        def request(self, method, *args, **kwargs):
            calls.append(method)
            raise RpcConnectionClosed("fixture", "end of stream")

    monkeypatch.setattr(driver._client, "connect", lambda: "fixture")
    monkeypatch.setattr(driver._client, "_live_connection", Disconnected)
    monkeypatch.setattr(adapter, "run_codex_exec_fallback", lambda *a, **kw: pytest.fail("unverified exec"))
    with pytest.raises(TurnExecutionError) as err:
        driver.run_turn("continue", **KW, **options, on_mutating_send=calls.append,
                        on_session_bound=lambda *args: calls.append("bound"),
                        on_context_delivered=lambda: calls.append("delivered"))
    assert err.value.outcome_unknown and err.value.thread_id == "th"
    assert calls == (["thread/resume"] if prefer_app_server else [])


@pytest.mark.parametrize("failure, expected", [
    (RpcTimeout("fixture", "thread/resume", 25), TimeoutError),
    (RpcRemoteError("thread/resume", -32603, "resume refused"), CodexRpcRejectedError),
    (RpcRemoteError("thread/resume", -32603, "thread th not found"), SessionResumeError),
    # Historical stderr in a closed transport is not proof that the bound thread is gone.
    (RpcConnectionClosed("fixture", "end of stream", stderr_tail="thread th not found"), TurnExecutionError),
])
def test_managed_resume_preserves_specific_rpc_errors(monkeypatch, failure, expected):
    driver = CodexAdapter(codex_bin="/bin/false")

    class Refusing:
        def request(self, method, *args, **kwargs):
            assert method == "thread/resume"
            raise failure

    monkeypatch.setattr(driver._client, "connect", lambda: "fixture")
    monkeypatch.setattr(driver._client, "_live_connection", Refusing)
    monkeypatch.setattr(adapter, "run_codex_exec_fallback", lambda *a, **kw: pytest.fail("unexpected exec"))
    with pytest.raises(expected):
        driver.run_turn("next", **KW, compaction_strategy="hybrid")


def test_busy_thread_has_an_explicit_pre_send_recovery_boundary(client, monkeypatch):
    attempts = []

    def reject(method, params, timeout):
        attempts.append(method)
        raise CodexRpcRejectedError(method, -32600, 'thread th already has an active writer')

    monkeypatch.setattr(client, "_request", reject)
    with pytest.raises(RuntimeError) as exc:
        client.run_turn("next", **KW)
    assert attempts == ["thread/resume"]
    assert callable(getattr(exc.value, "fork_completed", None))


@pytest.mark.parametrize("case", ["same", "foreign", "busy", "goal", "unknown_goal", "cancelled", "wrong_child",
                                  "wrong_parent", "moved", "workspace"])
def test_writer_fork_only_copies_the_confirmed_head(client, tmp_path, monkeypatch, case):
    seen = []
    parent_read = 0

    def request(method, params, timeout):
        nonlocal parent_read
        thread = params.get("threadId")
        if method == "thread/read":
            return {"thread": {"id": thread, "cwd": str(tmp_path.parent if case == "workspace" else tmp_path),
                               "status": {"type": "notLoaded"}}}
        if method == "thread/goal/get":
            return {} if case == "unknown_goal" else ACTIVE if case == "goal" else {"goal": None}
        if method == "thread/turns/list":
            parent_read += int(thread == "th")
            drift = case == "foreign" or (case == "moved" and parent_read >= 2)
            return {"data": [{"id": "later" if drift else "verified",
                              "status": "inProgress" if case == "busy" else "completed"}]}
        assert method == "thread/fork"
        seen.append(params)
        return {"thread": {"id": "th" if case == "wrong_child" else "copy", "status": {"type": "idle"},
                           "forkedFromId": "other" if case == "wrong_parent" else "th"}}

    monkeypatch.setattr(client, "_request", request)
    config = {"cwd": str(tmp_path), "sandbox": "danger-full-access", "approvalPolicy": "on-request"}
    if case == "same":
        assert client.fork_completed("th", "verified", config) == "copy"
    else:
        with pytest.raises(RuntimeError):
            client.fork_completed("th", "verified", config, lambda: case == "cancelled")
    if case in ("same", "wrong_child", "wrong_parent", "moved"):
        assert seen == [{**config, "threadId": "th", "lastTurnId": "verified", "excludeTurns": True}]
    else:
        assert not seen


@pytest.mark.parametrize("method,code,message", [
    ("thread/resume", -32603, "thread th already has an active writer"),
    ("turn/start", -32600, "thread th already has an active writer"),
    ("thread/resume", -32600, "thread another already has an active writer"),
    ("thread/resume", -32600, "server log: thread th already has an active writer"),
])
def test_no_writer_recovery_on_ambiguous_or_unrelated_errors(client, monkeypatch, method, code, message):
    def reject(*args, **kwargs):
        raise CodexRpcRejectedError(method, code, message)

    monkeypatch.setattr(client, "_request", reject)
    with pytest.raises(CodexRpcRejectedError):
        client.run_turn("next", **KW)


def test_writer_conflict_never_escalates_to_exec(monkeypatch):
    from concile.providers.base import SessionWriterConflict

    driver = CodexAdapter(codex_bin="/bin/false")
    monkeypatch.setattr(driver._client, "connect", lambda: "fixture")

    def reject(method, params, timeout):
        assert method == "thread/resume"
        raise CodexRpcRejectedError(method, -32600, "thread th already has an active writer")

    monkeypatch.setattr(driver._client, "_request", reject)
    monkeypatch.setattr(adapter, "run_codex_exec_fallback", lambda *a, **kw: pytest.fail("unexpected exec"))
    with pytest.raises(SessionWriterConflict):
        driver.run_turn("next", **KW, compaction_strategy="hybrid")
