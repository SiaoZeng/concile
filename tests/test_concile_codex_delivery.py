"""Codex protocol boundaries, metering and paginated admission against offline frames."""

import json
import threading
import types
from pathlib import Path

import pytest

from concile import codex_adapter
from concile.codex_adapter import CodexAppServerClient, CodexTurnError, _TurnTracker
from concile.providers.codex import protocol
from concile.providers.codex.coordination import working_turn
from concile.providers.codex.session import codex_failure, turn_extras
from concile.redaction import TurnExecutionError


def client_with_tracker(*, budget=None):
    client = CodexAppServerClient(codex_bin="/bin/false")
    tracker = _TurnTracker("th", None, None, None, goal_mode=True, budget_tokens=budget)
    tracker.turn_id = "t"
    client._turns_by_thread["th"] = tracker
    return client, tracker


@pytest.mark.parametrize("info,expected", [
    ("cyberPolicy", "cyberPolicy"), ({"cyberPolicy": {"detail": "private"}}, "cyberPolicy"),
    ("private", "unknown"), ({"private": {}}, "unknown"), (None, "unreported"),
])
def test_failed_turn_keeps_only_correlated_protocol_evidence(info, expected):
    client = CodexAppServerClient(codex_bin="/bin/false")
    client.connect = lambda: "fake"
    client._request = lambda method, params, timeout: {"thread": {"id": "th"}} if method == "thread/start" else {
        "turn": {"id": "t"}}

    def finish(thread, turn):
        frame = {"threadId": thread, "turnId": turn}
        for _ in range(20):
            client._handle_notification("item/started", {**frame, "item": {"type": "agentMessage"}})
        client._handle_notification("item/completed", {**frame, "item": {
            "type": "commandExecution", "command": "private", "aggregatedOutput": "private"}})
        client._handle_notification("item/started", {**frame, "item": {"type": "private"}})
        client._handle_notification("item/started", {**frame, "turnId": "other", "item": {"type": "fileChange"}})
        client._handle_notification("error", {**frame, "error": {"message": "failed", "codexErrorInfo": info}})
        client._handle_notification("turn/completed", {**frame, "turn": {
            "id": turn, "status": "failed", "error": {"message": "failed"}}})

    with pytest.raises(CodexTurnError) as caught:
        client.run_turn("private", sandbox="danger-full-access", on_turn_started=finish, timeout=2)
    evidence = codex_failure(caught.value).diagnostics
    assert evidence["provider_code"] == expected
    assert evidence["stage"] == "turn_failed"
    assert len(evidence["recent_items"]) == 12
    assert evidence["recent_items"][-1]["event"] == "commandExecution/completed"
    assert evidence["recent_items"][-1]["elapsed_ms"] >= 0
    assert "private" not in json.dumps(evidence)


def test_diagnostics_do_not_mix_retries_or_native_goal_children():
    client, tracker = client_with_tracker()
    frame = {"threadId": "th", "turnId": "t"}
    client._handle_notification("error", {**frame, "willRetry": True,
                                         "error": {"message": "retry", "codexErrorInfo": "serverOverloaded"}})
    assert tracker.error_info is None
    client._handle_notification("item/started", {**frame, "item": {"type": "agentMessage"}})
    assert tracker.recent_items
    client._handle_notification("turn/completed", {"threadId": "th", "turn": {"id": "t", "status": "completed"}})
    client._handle_notification("turn/started", {"threadId": "th", "turn": {"id": "child"}})
    client._handle_notification("item/completed", {**frame, "item": {"type": "agentMessage"}})
    assert tracker.turn_id == "child" and not tracker.recent_items


def test_account_telemetry_cannot_keep_an_idle_turn_alive(monkeypatch):
    now = [1.0]
    monkeypatch.setattr(codex_adapter, "time", types.SimpleNamespace(monotonic=lambda: now[0]))
    client, tracker = client_with_tracker()
    for tick in range(2, 100):
        now[0] = float(tick)
        client._handle_notification("account/rateLimits/updated", {"rateLimits": {"credits": tick}})
        client._handle_notification("thread/status/changed", {"threadId": "th", "status": {"type": "active"}})
        client._handle_notification("unrelated", {"threadId": "th"})
    assert tracker.rate_limits["rateLimits"]["credits"] == 99
    assert tracker.last_activity == 1
    client._handle_notification("item/started", {"threadId": "th", "turnId": "t",
                                                "item": {"type": "commandExecution"}})
    assert tracker.last_activity == 99 and tracker.active_commands == 1
    now[0] = 108
    tracker.begin_user_input()
    assert tracker.last_activity == 108 and tracker.awaiting_user_input == 1


def test_thread_totals_never_count_against_goal_budget():
    client, tracker = client_with_tracker(budget=100)
    stopped = threading.Event()
    client.interrupt_turn = lambda *_: stopped.set()
    for used in [8, 8]:
        client._handle_notification("thread/goal/updated", {"threadId": "th", "turnId": "t",
            "goal": {"threadId": "th", "status": "active", "tokensUsed": used}})
        client._handle_notification("thread/tokenUsage/updated", {"threadId": "th", "turnId": "t",
            "tokenUsage": {"total": {"totalTokens": 120000}, "last": {"totalTokens": 9}}})
    assert not tracker.done.is_set() and not stopped.is_set()
    assert tracker.usage_snapshot()["goal_tokens"] == 8
    assert tracker.usage_snapshot()["token_scope"] == "thread"
    assert tracker.usage_snapshot()["total_tokens"] == 120000
    assert tracker.usage_snapshot()["last"] == {"totalTokens": 9}
    client._handle_notification("thread/goal/updated", {"threadId": "th", "turnId": "t",
        "goal": {"threadId": "th", "status": "active", "tokensUsed": 100}})
    assert stopped.wait(2) and tracker.budget_exceeded
    assert tracker.goal_state["status"] == "budgetLimited" and tracker.goal_state["tokensUsed"] == 100
    assert turn_extras({"budget_tokens": 92, "goal_token_budget": 100})["budget_tokens"] == 100


def test_codex_model_reroute_requires_a_matching_turn():
    client = CodexAppServerClient(codex_bin="/bin/false")
    client.connect = lambda: "fake"
    client._request = lambda method, params, timeout: {"thread": {"id": "th"}} if method == "thread/start" else {
        "turn": {"id": "t"}}

    def finish(thread, turn):
        for turn_id, model in [(turn, "effective"), ("old", "foreign"), ("", "unknown")]:
            client._handle_notification("model/rerouted", {"threadId": thread, "turnId": turn_id,
                "fromModel": "requested", "toModel": model, "reason": "policy"})
        client._handle_notification("turn/completed", {"threadId": thread, "turn": {"id": turn,
            "status": "completed", "items": [{"type": "agentMessage", "text": "done"}]}})

    out = client.run_turn("go", sandbox="danger-full-access", model="requested", on_turn_started=finish, timeout=2)
    assert out["model"] == "effective" and out["requested_model"] == "requested"
    assert out["model_reroute_reason"] == "policy"


@pytest.mark.parametrize("version", ["0.171.0", "0.177.3", "0.179.0"])
def test_codex_supported_protocol_fixtures(version):
    path = Path(__file__).parent / "fixtures" / f"codex-{version}.json"
    fixture = json.loads(path.read_text())
    assert fixture["version"] == "codex-cli " + version
    for method, required in fixture["required"].items():
        assert method in protocol.CLIENT_REQUESTS
        assert protocol.schema.CLIENT_REQUESTS_PARAMS[method][0] == tuple(required)
    for method, required in fixture.get("server_requests", {}).items():
        assert method in protocol.SERVER_REQUESTS
        assert protocol.schema.SERVER_REQUESTS_PARAMS[method][0] == tuple(required)
    for method, required in fixture.get("notifications", {}).items():
        assert method in protocol.SERVER_NOTIFICATIONS
        assert protocol.schema.SERVER_NOTIFICATIONS_PARAMS[method][0] == tuple(required)
    for info in fixture["limit_errors"]:
        for shape in [info, {info: {}}]:
            exc = CodexTurnError("request rejected", error_info=shape,
                                 rate_limits={"primary": {"usedPercent": 100, "resetsAt": 1999999999}})
            outcome = codex_failure(exc)
            assert outcome.cls == "usage_limit" and outcome.code == info
            no_reset = codex_failure(CodexTurnError("request rejected", error_info=shape))
            assert no_reset.cls == "usage_limit" and not no_reset.retryable and no_reset.reset_at is None
            if "SpendLimit" in info:
                assert not outcome.retryable and outcome.reset_at is None
            else:
                assert outcome.retryable and outcome.reset_at == 1999999999


@pytest.mark.parametrize("fault", ["", "duplicate", "cursor", "missing", "foreign_item", "repeat_item"])
def test_paged_active_turn_only_steered_after_full_evidence(fault):
    client = CodexAppServerClient(codex_bin="/bin/false")
    client.connect = lambda: "fake"
    calls = []

    def request(method, params, timeout):
        calls.append(method)
        if method in ("thread/read", "thread/resume"):
            assert not params.get("includeTurns")
            return {"thread": {"historyMode": "paginated", "id": "th", "turns": [], "status": {"type": "active"}}}
        if method == "thread/turns/list":
            if not params.get("cursor"):
                return {"data": [{"id": "live", "status": "inProgress", "items": [], "itemsView": "summary"}],
                        **({} if fault == "missing" else {"nextCursor": "older"})}
            assert params["cursor"] == "older"
            return {"data": [{"id": "live" if fault == "duplicate" else "old", "status": "completed",
                              "itemsView": "summary", "items": []}], "nextCursor": "older" if fault == "cursor" else None}
        if method == "thread/items/list":
            assert params["turnId"] == "live"
            if not params.get("cursor"):
                return {"data": [{"turnId": "live", "item": {"id": "q", "type": "userMessage"}}],
                        "nextCursor": "more"}
            assert params["cursor"] == "more"
            return {"data": [{"turnId": "old" if fault == "foreign_item" else "live",
                              "item": {"id": "q" if fault == "repeat_item" else "a", "type": "reasoning"}}],
                    "nextCursor": None}
        if method == "thread/goal/get":
            return {"goal": {"threadId": "th", "status": "active"}}
        assert method == "turn/steer" and params["expectedTurnId"] == "live"
        return {"turnId": "live"}

    def finish(thread, turn):
        client._handle_notification("thread/goal/updated", {"threadId": thread, "goal": {"status": "complete"}})
        client._handle_notification("turn/completed", {"threadId": thread,
            "turn": {"id": turn, "status": "completed", "items": [{"type": "agentMessage", "text": "done"}]}})

    client._request = request
    if fault:
        with pytest.raises(TurnExecutionError) as error:
            client.run_turn("go", thread_id="th", sandbox="danger-full-access", timeout=2)
        assert error.value.outcome_unknown
        assert "turn/start" not in calls and "turn/steer" not in calls
        return
    out = client.run_turn("go", thread_id="th", sandbox="danger-full-access", on_turn_started=finish, timeout=2)
    assert out["response"] == "done" and calls.count("turn/steer") == 1
    assert calls.count("thread/items/list") == 4
    assert working_turn({"turns": [{"id": "a", "status": "inProgress", "itemsView": "summary",
                                     "items": [{"type": "reasoning"}]}]}) == ""


def test_paged_compaction_requires_matching_receipt_on_older_page(monkeypatch):
    now = [0.0]
    monkeypatch.setattr(codex_adapter, "time", types.SimpleNamespace(monotonic=lambda: now[0]))
    client = CodexAppServerClient(codex_bin="/bin/false")
    client.connect = lambda: "fake"
    calls = []

    def request(method, params, timeout):
        calls.append(method)
        if method in ("thread/resume", "thread/read"):
            assert not params.get("includeTurns")
            return {"thread": {"id": "th", "historyMode": "paginated", "status": {"type": "idle"}, "turns": []}}
        if method == "thread/goal/get":
            return {"goal": None}
        if method == "thread/compact/start":
            client._handle_notification("turn/started", {"threadId": "th", "turn": {"id": "receipt"}})

            def wait(timeout):
                now[0] += timeout
                return client._compactions_by_thread["th"].done.is_set()

            client._compactions_by_thread["th"].done.wait = wait
            return {}
        if method == "thread/turns/list":
            old = {"id": "old", "status": "completed", "items": [], "itemsView": "notLoaded"}
            if "thread/compact/start" not in calls:
                return {"data": [old], "nextCursor": None}
            if not params.get("cursor"):
                return {"data": [dict(old, id="newer")], "nextCursor": "older"}
            assert params["cursor"] == "older"
            return {"data": [dict(old, id="receipt"), old], "nextCursor": None}
        assert method == "thread/items/list" and params["turnId"] == "receipt"
        if not params.get("cursor"):
            return {"data": [{"turnId": "receipt", "item": {"id": "i1", "type": "userMessage"}}],
                    "nextCursor": "items"}
        assert params["cursor"] == "items"
        return {"data": [{"turnId": "receipt", "item": {"id": "i2", "type": "contextCompaction"}}],
                "nextCursor": None}

    client._request = request
    out = client.run_turn("/compact", thread_id="th", sandbox="danger-full-access", slash_command={"name": "compact"},
                          automatic_compact=True)
    assert out["turn_id"] == "receipt" and calls.count("thread/compact/start") == 1
    assert calls.count("thread/items/list") == 2


def test_codex_goal_only_and_reset_retain_distinct_counter_evidence():
    client, tracker = client_with_tracker()
    client._handle_notification("thread/goal/updated", {"threadId": "th", "turnId": "t",
        "goal": {"threadId": "th", "status": "active", "tokensUsed": 123}})
    assert tracker.usage_snapshot() == {"goal_tokens": 123}
    for count in [8000, 0]:
        client._handle_notification("thread/tokenUsage/updated", {"threadId": "th", "turnId": "t",
            "tokenUsage": {"total": {"totalTokens": count}}})
        assert tracker.usage_snapshot()["total_tokens"] == count
        assert tracker.usage_snapshot()["goal_tokens"] == 123
