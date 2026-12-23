"""Admission after a failed native turn, including races with other work on a shared client."""

import logging
import threading
from types import SimpleNamespace

import pytest

from concile.codex_adapter import CodexAppServerClient, CodexRpcRejectedError, CodexTurnError
from concile.providers.codex.coordination import failed_history, occupancy
from concile.redaction import TurnCancelledError, TurnExecutionError

FAILED = {"id": "previous", "status": "failed"}
OLDER = {"id": "older", "status": "completed"}


def snapshot(*turns, tid="test-thread", status="systemError"):
    return {"id": tid, "status": {"type": status}, "turns": list(turns)}


class Harness:
    def __init__(self):
        self.client = CodexAppServerClient(codex_bin="/bin/false")
        self.client._conn = SimpleNamespace(is_alive=lambda: True, request=self.rpc)
        self.client._transport_name = "fixture"
        self.first = snapshot(OLDER, FAILED)
        self.second = snapshot(OLDER, FAILED)
        self.actions = []
        self.sent = []
        self.delivered = []
        self.statuses = []
        self.goal = {"goal": None}
        self.hook = lambda method: None
        self.ack = {"turn": {"id": "current", "status": "inProgress"}}

    def run(self, tid="test-thread", **kwargs):
        opts = dict(thread_id=tid, sandbox="danger-full-access", allow_error_recovery=True,
                    confirm_failed_turn=lambda turn: turn == "previous",
                    compaction_strategy="hybrid", on_mutating_send=self.actions.append,
                    on_context_delivered=lambda: self.delivered.append(tid), on_status=self.statuses.append)
        return self.client.run_turn("private-input", **{**opts, **kwargs})

    def rpc(self, method, params, *, timeout, on_response, key=None):
        tid = params["threadId"]
        if method == "turn/start":
            self.sent.append(tid)
        self.hook(method)
        if method in ("thread/resume", "thread/read"):
            if tid == "other":
                return {"thread": snapshot(tid=tid, status="idle")}
            return {"thread": self.first if method == "thread/resume" else self.second}
        if method == "thread/goal/get":
            assert key == tid
            return self.goal
        assert method == "turn/start"
        on_response(self.ack, None)
        if self.ack.get("turn", {}).get("id") == "current":
            self.client._handle_notification("turn/completed", {
                "threadId": tid, "turn": {"id": "current", "status": "completed",
                                         "items": [{"type": "agentMessage", "text": "ok"}]}})
        return self.ack


def test_new_input_uses_same_thread_and_only_one_ack(caplog):
    h = Harness()
    with caplog.at_level(logging.INFO):
        result = h.run()
    assert result["thread_id"] == "test-thread" and result["turn_id"] == "current"
    assert h.actions == ["turn/start"] and h.sent == h.delivered == ["test-thread"]
    assert not h.client._admissions and not h.client._turns_by_thread
    assert "private-input" not in caplog.text and "test-thread" not in caplog.text
    assert any("previous turn" in s.lower() for s in h.statuses)
    assert occupancy(h.first, "test-thread") == "unknown"


@pytest.mark.parametrize("bad", [
    snapshot(), snapshot(OLDER), snapshot(FAILED, OLDER), snapshot(FAILED, FAILED),
    snapshot({"id": " ", "status": "failed"}), snapshot({"status": "failed"}),
    snapshot({"id": "another", "status": "inProgress"}, FAILED),
    snapshot({"id": "previous", "status": "cancelled"}), snapshot(FAILED, tid="foreign"),
    snapshot(FAILED, status="active"), snapshot(FAILED, status="notLoaded"),
    dict(snapshot(FAILED), status={"type": "systemError", "activeFlags": ["waitingOnApproval"]}),
    dict(snapshot(FAILED), turns=None), dict(snapshot(FAILED), historyMode="unknown"),
])
def test_ambiguous_history_cannot_authorize_a_send(bad):
    assert not failed_history(bad, "test-thread")


@pytest.mark.parametrize("changed", [
    snapshot(FAILED), snapshot(OLDER, dict(FAILED, id="changed")),
    snapshot(dict(OLDER, status="interrupted"), FAILED), snapshot(OLDER, FAILED, status="idle"),
    snapshot(OLDER, FAILED, status="active"), snapshot(OLDER, FAILED, tid="other"),
    snapshot(OLDER, FAILED, {"id": "new", "status": "inProgress"}),
])
def test_second_read_must_confirm_the_entire_same_terminal_history(changed):
    h = Harness()
    h.second = changed
    with pytest.raises(CodexTurnError) as e:
        h.run()
    assert e.value.stage == "thread_recovery_history_changed"
    assert not h.actions and not h.sent and not h.delivered


@pytest.mark.parametrize("opts", [
    {"goal_mode": True}, {"observe_continuation": True}, {"attachment_inputs": [{"type": "image"}]},
    {"output_schema": {"type": "object"}}, {"allow_error_recovery": False}, {"on_mutating_send": None},
    {"compaction_strategy": None}, {"slash_command": {"name": "review"}},
])
def test_only_an_explicit_managed_user_chat_can_recover(opts):
    h = Harness()
    with pytest.raises(CodexTurnError) as err:
        h.run(**opts)
    assert err.value.stage == "thread_recovery_not_new_chat"
    assert not h.sent and not h.actions


@pytest.mark.parametrize("strategy", ["hybrid", "concile_managed", "provider_managed"])
def test_sticky_error_never_enables_automatic_compaction(strategy):
    h = Harness()
    h.run(automatic_compact=True, slash_command={"name": "compact"}, compaction_strategy=strategy)
    assert not h.sent and not h.actions


@pytest.mark.parametrize("goal", [{}, {"goal": {}}, {"goal": {"status": "active"}}, {"goal": {"status": "paused"}},
                                  {"goal": None, "threadId": "foreign"}])
def test_missing_or_present_goal_is_not_a_confirmed_absence(goal):
    h = Harness()
    h.goal = goal
    with pytest.raises(CodexTurnError):
        h.run()
    assert not h.actions and not h.sent


@pytest.mark.parametrize("event", ["pending", "goal", "turn", "active", "conn", "stop", "read_failure", "goal_failure"])
def test_invalidate_reservation_before_send(event):
    h = Harness()
    stopped = threading.Event()

    def hook(method):
        if method == "thread/read" and event == "read_failure":
            raise TimeoutError()
        if method != "thread/goal/get":
            return
        client = h.client
        params = {"threadId": "test-thread"}
        if event == "pending":
            client._open_requests["q"] = SimpleNamespace(method="ask", params=params)
        if event == "goal":
            client._handle_notification("thread/goal/updated", {**params, "goal": {"status": "active"}})
        if event == "turn":
            client._handle_notification("turn/started", {**params, "turn": {"id": "unrelated"}})
        if event == "active":
            client._handle_notification("thread/status/changed", {**params, "status": {"type": "active"}})
        if event == "conn":
            client._conn = SimpleNamespace(is_alive=lambda: True, request=h.rpc)
        if event == "stop":
            stopped.set()
        if event == "goal_failure":
            raise TimeoutError()

    h.hook = hook
    with pytest.raises(TurnCancelledError if event == "stop" else CodexTurnError):
        h.run(cancellation_requested=stopped.is_set)
    assert not h.actions and not h.delivered and not h.sent
    assert not h.client._admissions and not h.client._turns_by_thread


def test_stop_while_journaling_prevents_send():
    h = Harness()
    stopped = threading.Event()
    with pytest.raises(TurnCancelledError):
        h.run(on_mutating_send=lambda _: stopped.set(), cancellation_requested=stopped.is_set)
    assert not h.sent


@pytest.mark.parametrize("ack", [{}, {"turn": {"id": "previous"}}, {"turn": {"id": ""}}, {"turn": {"id": 19}}])
def test_ambiguous_ack_never_advances_delivery(ack):
    h = Harness()
    h.ack = ack
    with pytest.raises(CodexTurnError) as e:
        h.run()
    assert e.value.outcome_unknown and not h.delivered
    assert len(h.sent) == 1


@pytest.mark.parametrize("lost", [True, False])
def test_never_replay_a_recovery_send(lost):
    h = Harness()

    def hook(method):
        if method == "turn/start":
            if lost:
                raise TimeoutError()
            raise CodexRpcRejectedError(method, -32600, "ActiveTurnNotSteerable { turn_kind: Compact }")

    h.hook = hook
    with pytest.raises(TurnExecutionError) as e:
        h.run()
    assert e.value.outcome_unknown is lost and len(h.sent) == 1 and not h.delivered


def test_claim_excludes_competitors_until_send_but_does_not_block_other_rooms():
    h = Harness()
    entered, release = threading.Event(), threading.Event()
    replies = []

    def barrier(_):
        entered.set()
        assert release.wait(5)

    worker = threading.Thread(target=lambda: replies.append(h.run(on_mutating_send=barrier)))
    worker.start()
    try:
        assert entered.wait(5)
        with pytest.raises(TurnExecutionError):
            h.run()
        with pytest.raises(TurnExecutionError):
            h.client.set_goal("test-thread", objective="new goal")
        assert h.run("other")["response"] == "ok"
    finally:
        release.set()
        worker.join(5)
    assert len(replies) == 1 and replies[0]["response"] == "ok"
    assert h.sent == ["other", "test-thread"]
    assert not h.client._admissions


@pytest.mark.parametrize("ack", [
    {"turn": {"id": "other-room-id"}},
    {"turn": {"id": "new"}, "turnId": "different"},
    {"turn": {"id": "new"}, "threadId": "other-room"},
])
def test_ambiguous_turn_identity_does_not_overwrite_other_room_or_mark_delivered(ack):
    h = Harness()
    existing = SimpleNamespace(thread_id="other-room")
    h.client._turns_by_id["other-room-id"] = existing
    h.ack = ack
    with pytest.raises(CodexTurnError) as caught:
        h.run()
    assert caught.value.stage == "thread_recovery_invalid_ack"
    assert h.client._turns_by_id == {"other-room-id": existing}
    assert not h.delivered


@pytest.mark.parametrize("confirm", [None, lambda _: False])
def test_previous_delivery_must_be_confirmed_before_new_send(confirm):
    h = Harness()
    with pytest.raises(CodexTurnError) as e:
        h.run(confirm_failed_turn=confirm)
    assert e.value.stage == "thread_recovery_delivery_unverified"
    assert not h.actions and not h.sent


def test_goal_control_still_works_during_ordinary_admission():
    h = Harness()
    calls = []
    h.client._request = lambda method, *a, **kw: calls.append(method)
    with h.client._admission("test-thread"):
        h.client.set_goal("test-thread", token_budget=25)
        h.client.clear_goal("test-thread")
    assert calls == ["thread/goal/set", "thread/goal/clear"]


@pytest.mark.parametrize("action", ["goal", "compact", "grill-me"])
def test_no_slash_side_effect_before_error_admission(action):
    h = Harness()
    h.client.supports_structured_interview = lambda: True
    with pytest.raises(TurnExecutionError):
        h.run(slash_command={"name": action, "arg": "value"}, on_server_request=lambda _: None)
    assert not h.actions and not h.sent
