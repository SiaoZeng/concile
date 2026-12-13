"""Rolling peer delivery against real coordinator, registry, projection and seat lifetimes."""

import pytest

from concile.turns import coordinator
from test_concile_characterization import Harness

DONE = 'Verified.\n[CONCILE_STATUS status=done reason="checks passed"]'
NEXT = 'First step.\n[CONCILE_STATUS status=continue reason="verify implementation"]'
ASK = 'Review the isolation boundary.\n[CONCILE_STATUS status=discuss to=@codex reason="check isolation"]'


@pytest.fixture
def rolling(tmp_path, monkeypatch):
    made = []

    def start(*, text=ASK, cap=6, mode="complete", same_round=False, wait="30"):
        monkeypatch.setenv("CONCILE_AUTOPILOT_DISCUSS_WAIT_S", wait)
        h = Harness(tmp_path, monkeypatch, gates=["busy", "send"], auto_mode=mode, auto_max_rounds=cap)
        made.append(h)
        h.orch.autopilot.rolling_grace_s = 0
        fast, busy = h.providers["pi"], h.providers["codex"]
        fast.default_text = busy.default_text = DONE
        busy.script("reply", text=DONE, gate="busy")
        if not same_round:
            fast.script("reply", text=NEXT)
        fast.script("reply", text=text, gate="send")
        box = h.send_async("Check the boundary")
        h.gates.wait_reached("busy")
        h.gates.wait_reached("send")
        h.gates.release("send")
        h.gates.wait_passed("note:waiting_inflight")
        return h, box

    yield start
    for h in made:
        h.close()


def test_cross_wave_steering_has_exact_run_and_excludes_control_line(rolling):
    h, box = rolling()
    try:
        h.gates.wait_passed("note:peer_forwarded", timeout=2)
        sent, = h.providers["codex"].steers
        with h.orch.runs.lock:
            active = h.orch.runs.active_seats[h.room_id + ":codex"]
            assert sent["run_id"] == active["run_id"]
        assert "Review the isolation boundary." in sent["text"]
        assert "[CONCILE_STATUS" not in sent["text"]
    finally:
        h.gates.release("busy")
    assert h.finish(box)["autopilot"]["stop_reason"] == "quorum_done"


@pytest.mark.parametrize("text,same", [(ASK, True), ("I completed the review by @codex.", False),
                                       (ASK + "\nThis was just an example.", False)])
def test_no_same_round_or_implicit_interruption(rolling, text, same, monkeypatch):
    from concile.services.autopilot import AutopilotService
    attempts = []
    monkeypatch.setattr(AutopilotService, "submit_peer", lambda self, send: attempts.append(send))
    h, box = rolling(text=text, same_round=same)
    h.gates.release("busy")
    h.finish(box)
    assert not attempts


@pytest.mark.parametrize("cap,expected", [(2, 2), (3, 3), (0, 3)])
def test_deadline_respects_round_limit_and_done(rolling, cap, expected):
    h, box = rolling(cap=cap, wait="0.05")
    try:
        h.gates.wait_passed("note:peer_wait_expired", timeout=2)
        if expected == 3:
            h.gates.wait_passed("pi:returning#3", timeout=3)
            h.gates.wait_passed("note:waiting_inflight#2", timeout=3)
            assert "independent" in h.providers["pi"].calls[2]["prompt"]
        assert len(h.providers["pi"].calls) == expected
    finally:
        h.gates.release("busy")
    result = h.finish(box)["autopilot"]
    if cap:
        assert result["rounds"] <= cap
    else:
        assert result["stop_reason"] == "quorum_done"
    assert len(h.providers["codex"].steers) == 1


@pytest.mark.parametrize("mode,signal", [("complete", "handoff"), ("consensus", "discuss")])
def test_expiry_surfaces_a_blocked_peer_without_inventing_work(rolling, mode, signal):
    h, box = rolling(text=ASK.replace("discuss", signal), mode=mode, same_round=True, wait="0.05")
    try:
        h.gates.wait_passed("note:peer_wait_expired", timeout=2)
        assert len(h.providers["pi"].calls) == 1
        events = h.orch.log.list_events(h.room_id)
        pending, = [ev["metadata"] for ev in events if ev["metadata"].get("autopilot_event") == "peer_request"]
        assert pending["check_at"] and pending["signal"] == signal and pending["target_run_id"]
        assert pending["reason_code"] == "peer_deferred" and not h.providers["codex"].steers
    finally:
        h.gates.release("busy")
    h.finish(box)


@pytest.mark.parametrize("raw,expected", [("0", 0), ("0.25", .25), ("nan", 900), ("inf", 900),
                                          ("-1", 900), ("1e50", 900), ("oops", 900)])
def test_deadline_configuration(raw, expected, monkeypatch):
    from concile.services.autopilot import peer_wait_seconds
    monkeypatch.setenv("CONCILE_AUTOPILOT_DISCUSS_WAIT_S", raw)
    assert peer_wait_seconds() == expected


def test_stale_run_is_refused_before_provider(rolling):
    h, box = rolling(same_round=True)
    try:
        assert not h.orch.autopilot.steer_peer(h.room_id, "codex", "old", "Review", lambda: False)
        assert not h.providers["codex"].steers
    finally:
        h.gates.release("busy")
    h.finish(box)


@pytest.mark.parametrize("pause", ["need_human", "uncertain"])
def test_terminal_batch_precedes_peer_delivery(pause):
    from test_unlimited_wave_retention import _coordinator, _wave
    root = _wave(coordinator.WaveKind.STREAMING, 1, ("a", "b", "c"))
    co = _coordinator(root)
    co.peer_wait_s = 5
    co.host.submit_peer = lambda send: pytest.fail("steering after a stop decision")
    co._active["b"] = root.run_id
    reply = {"handle": "a", "ok": True, "event": {"event_id": "reply"}, "text": ASK.replace("@codex", "@b")}
    stop = ({"ok": True, "handle": "c", "text": "[CONCILE_STATUS status=need_human]"} if pause == "need_human"
            else {"ok": False, "handle": "c", "pause_autopilot": True, "error": "no acknowledgement"})
    batch = [coordinator.SeatCompletion(res["handle"], res, "later", 2) for res in (reply, stop)]
    co._evaluate(batch, dict(co._active))
    assert co.state.pending_terminal["reason_code"] == ("need_human" if pause == "need_human" else "seat_error")
    assert not co.state.peer_waits


def test_unavailable_steering_and_zero_deadline(rolling, monkeypatch):
    def refuse(*args, **kwargs):
        raise RuntimeError("turn ended")
    monkeypatch.setattr("concile.providers.registry.steer", refuse)
    h, box = rolling(wait="0")
    try:
        h.gates.wait_passed("note:peer_deferred", timeout=3)
        assert not h.gates.passed("note:peer_wait_expired")
    finally:
        h.gates.release("busy")
    h.finish(box)
    assert "Review the isolation boundary." in h.providers["codex"].calls[1]["prompt"]


def test_deferred_request_stays_visible_past_first_page(tmp_path):
    from concile.event_log import EventLog
    log = EventLog(tmp_path / "projection.db")
    try:
        room = log.ensure_room()["room_id"]
        log.upsert_seat_session(room, "codex", external_thread_id="bound")
        backlog = [log.append_event(room, kind="question", author_seat="user", content=str(i))["seq"]
                   for i in range(60)]
        request = log.append_event(room, kind="proposal", author_seat="pi", content=ASK, round_id="before",
                                   metadata={"autopilot": {"status": "discuss", "explicit": True, "to": ["codex"]}})
        question = log.append_event(room, kind="question", author_seat="user", content="Continue", round_id="new")
        current = log.build_projection(room, target_seat="codex", current_round_id="new")
        assert current["projected_seqs"] == backlog[:10] + [request["seq"], question["seq"]]
        log.acknowledge_delivered_events(room, "codex", current["projected_seqs"])
        assert log.build_projection(room, target_seat="codex")["projected_seqs"] == backlog[10:22]
    finally:
        log.close()


def test_expired_callback_cannot_revive_a_finished_session(rolling, monkeypatch):
    timers = []
    monkeypatch.setattr(coordinator.CLOCK, "call_at", lambda deadline, callback: timers.append(callback))
    h, box = rolling()
    h.gates.release("busy")
    h.finish(box)
    before = len(h.providers["pi"].calls)
    wake, = timers
    wake()
    assert len(h.providers["pi"].calls) == before
    assert not h.gates.passed("note:peer_wait_expired")


def test_running_antigravity_receives_only_the_cross_wave_handoff(tmp_path, monkeypatch):
    from replay.fake_provider import ScriptedProvider
    from test_concile_characterization import _seat
    monkeypatch.setattr(ScriptedProvider, "supports_acp_transport", True, raising=False)
    monkeypatch.setattr(ScriptedProvider, "run_acp_turn", ScriptedProvider.run_turn, raising=False)
    h = Harness(tmp_path, monkeypatch, gates=["busy", "send"], auto_mode="complete", seats=[
        _seat("codex", "codex", "gpt-6.2-sol"), _seat("neon", "antigravity", "gemini-4-neon", "turbo")])
    try:
        h.orch.autopilot.rolling_grace_s = 0
        busy, fast = h.providers["agy"], h.providers["codex"]
        fast.default_text = busy.default_text = DONE
        fast.script("reply", text=NEXT)
        fast.script("reply", text=ASK.replace("discuss", "handoff").replace("@codex", "@neon"), gate="send")
        busy.script("reply", text=DONE, gate="busy")
        box = h.send_async("Review the boundary")
        h.gates.wait_reached("busy", timeout=3)
        h.gates.wait_reached("send", timeout=3)
        h.gates.release("send")
        h.gates.wait_passed("note:peer_forwarded", timeout=3)
        sent, = busy.steers
        assert sent["run_key"] == h.room_id + ":neon"
        assert "handoff" in sent["text"] and "check isolation" in sent["text"]
        h.gates.release("busy")
        h.finish(box)
    finally:
        h.close()


def test_superseded_session_drops_queued_delivery(rolling, monkeypatch):
    from concile.services.autopilot import AutopilotService
    queued = []
    monkeypatch.setattr(AutopilotService, "submit_peer", lambda self, send: queued.append(send))
    h, box = rolling()
    session, _ = h.orch.autopilot.running_session(h.room_id)
    session.superseded_ev.set()
    send, = queued
    send()
    assert not h.providers["codex"].steers
    h.gates.release("busy")
    h.finish(box)


def test_room_only_steering_cannot_receive_directed_messages(rolling, monkeypatch):
    h, box = rolling(same_round=True)
    try:
        provider = h.providers["codex"]
        monkeypatch.setattr(provider, "steer_turn", None)
        monkeypatch.setattr(provider, "steer_room", lambda *_: pytest.fail("room broadcast"), raising=False)
        with h.orch.runs.lock:
            run = h.orch.runs.active_seats[h.room_id + ":codex"]["run_id"]
        assert not h.orch.autopilot.steer_peer(h.room_id, "codex", run, "Review", lambda: False)
    finally:
        h.gates.release("busy")
    h.finish(box)


def test_invalid_delays_cannot_break_other_deadlines(monkeypatch):
    import threading
    import time
    from types import SimpleNamespace
    from concile.services.autopilot import AutopilotService, DEFAULT_ROLLING_GRACE_S, peer_wait_seconds
    clock = coordinator.DeadlineClock()
    monkeypatch.setenv("CONCILE_AUTOPILOT_DISCUSS_WAIT_S", "inf")
    monkeypatch.setenv("CONCILE_AUTOPILOT_ROLLING_GRACE_S", "1e50")
    for override in (None, float("inf")):
        host = SimpleNamespace(rolling_grace_s=override)
        assert AutopilotService.resolve_rolling_grace_s(host) == DEFAULT_ROLLING_GRACE_S
    ready = threading.Event()
    # Keep the test clock local and release the long-lived callback immediately after the assertion.
    try:
        clock.call_at(time.monotonic() + peer_wait_seconds(), lambda: None)
        clock.call_at(time.monotonic(), ready.set)
        assert ready.wait(2)
    finally:
        with clock._cond:
            clock._heap.clear()
            clock._cond.notify()


def test_repeated_discussion_cannot_rearm_the_same_target(rolling, monkeypatch):
    timers = []
    monkeypatch.setattr(coordinator.CLOCK, "call_at", lambda deadline, callback: timers.append(callback))
    h, box = rolling(cap=0)
    try:
        session, _ = h.orch.autopilot.running_session(h.room_id)
        co = session.wakeup_cb.__self__
        h.providers["pi"].script("reply", text=ASK)
        wake, = timers
        co.state.peer_waits["codex"].deadline = 0
        wake()
        h.gates.wait_passed("note:waiting_inflight#2", timeout=3)
        assert timers == [wake]
        assert co.state.peer_waits["codex"].deadline is None
        assert len(h.providers["pi"].calls) == 3
    finally:
        h.gates.release("busy")
    h.finish(box)


def test_peer_excerpt_preserves_both_ends_and_refuses_partial_replies():
    from concile.turns.peer import requests_from
    content = "START" + ("x" * 5000) + "END\n" + ASK
    event = {"event_id": "id", "content": content}
    result = {"ok": True, "event": event, "handle": "pi"}
    request, = requests_from(result, {"codex": "run"}, ["pi", "codex"])
    assert "START" in request.text and "END" in request.text
    assert "x" * 4000 not in request.text
    event["content"] = ASK.replace("check isolation", "start " + "x" * 300 + " finish")
    request, = requests_from(result, {"codex": "run"}, ["pi", "codex"])
    assert "start " in request.text and " finish" in request.text and "x" * 240 not in request.text
    event["metadata"] = {"incomplete": True}
    assert not requests_from(result, {"codex": "run"}, ["pi", "codex"])
