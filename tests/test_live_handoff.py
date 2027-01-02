"""Live Antigravity → Codex handoffs with real wave scheduling and gated provider callbacks."""

import pytest

from concile.redaction import TurnExecutionError
from concile.turns import coordinator
from replay.fake_provider import ScriptedProvider
from test_concile_characterization import Harness, _seat


DONE = 'Checked.\n[CONCILE_STATUS status=done reason="verified"]'
TAG = '[CONCILE_STATUS status=handoff to=@astra reason="Review patch"]'


def _notes(h, status):
    return [ev for ev in h.log.list_events(h.room_id)
            if ev["kind"] == "system_note" and ev["metadata"].get("live_handoff") == status]


@pytest.fixture
def stream(tmp_path, monkeypatch):
    """Keep the source open until the test explicitly releases it, even after a complete marker."""
    made = []

    def start(*, busy=False, mode="complete", cap=0, line=TAG, final=DONE, reject=False, reply=DONE, grace=0):
        def run_acp_turn(adapter, prompt, **kwargs):
            if adapter.calls:
                return adapter.run_turn(prompt, **kwargs)
            delta = kwargs["on_delta"]

            def emit(text, chunk):
                h.gates.before("emit")
                snapshot = line + ("\n" if busy else "")
                delta(snapshot[:24], snapshot[:24])
                delta(snapshot, snapshot[24:])
                delta(snapshot, "")  # cumulative snapshot replay
                h.gates.before("finish_source")
                delta(text, chunk)

            kwargs["on_delta"] = emit
            return adapter.run_turn(prompt, **kwargs)

        monkeypatch.setattr(ScriptedProvider, "supports_acp_transport", True, raising=False)
        monkeypatch.setattr(ScriptedProvider, "run_acp_turn", run_acp_turn, raising=False)
        h = Harness(tmp_path, monkeypatch, auto_mode=mode, auto_max_rounds=cap,
                    gates=["emit", "finish_source", "busy", "accept", "finish_target"],
                    seats=[_seat("antigravity", "antigravity", "gemini-4-neon", "turbo"),
                           _seat("astra", "codex", "gpt-6.2-sol")])
        made.append(h)
        h.orch.autopilot.rolling_grace_s = grace
        if grace:
            h.orch.autopilot.transition_hook = lambda _, step, info: h.gates.mark("step:" + step.value)
        append = h.log.append_event

        def mark_note(*args, **kwargs):
            event = append(*args, **kwargs)
            status = event["metadata"].get("live_handoff")
            if status:
                h.gates.mark("live:" + status)
            return event

        monkeypatch.setattr(h.log, "append_event", mark_note)
        source, target = h.providers["agy"], h.providers["codex"]
        source.default_text = target.default_text = DONE
        source.script(text=final)
        target.script(text=DONE, gate="busy" if busy else None)
        target.script(text=reply, gate="finish_target")
        run = target.run_turn

        def receive(prompt, **kwargs):
            if target.calls:
                acknowledge = kwargs["on_context_delivered"]

                def accept():
                    h.gates.before("accept")
                    if reject:
                        raise TurnExecutionError("Test provider rejected the prompt")
                    acknowledge()

                kwargs["on_context_delivered"] = accept
            return run(prompt, **kwargs)

        monkeypatch.setattr(target, "run_turn", receive)
        box = h.send_async("Check the workspace")
        h.gates.wait_reached("emit", timeout=5)
        if busy:
            h.gates.wait_reached("busy", timeout=5)
        elif grace:
            h.gates.wait_passed("step:grace", timeout=5)
        elif mode == "complete" and cap != 1:
            h.gates.wait_passed("note:waiting_inflight", timeout=5)
        else:
            h.gates.wait_passed("codex:returning", timeout=5)
        return h, box

    yield start
    for h in made:
        h.close()


def test_idle_peer_wakes_before_grace_deadline(stream):
    h, box = stream(grace=30)
    h.gates.release("emit")
    h.gates.wait_reached("accept", timeout=5)
    assert not h.gates.passed("agy:returning")
    h.gates.release_all()
    h.finish(box)
    assert len(_notes(h, "delivered")) == 1


def test_superseded_stream_cannot_start_work_in_new_session(stream):
    h, box = stream()
    session, _ = h.orch.autopilot.running_session(h.room_id)
    other = h.send_async("New user task")
    h.gates.wait_reached("accept", timeout=5)
    assert session.superseded_ev.is_set()
    h.gates.release("emit")
    h.gates.wait_reached("finish_source", timeout=5)
    h.gates.release_all()
    h.finish(box)
    h.finish(other)
    assert not _notes(h, "pending")
    assert len(h.providers["codex"].calls) == 2


@pytest.mark.parametrize("busy, reply", [(False, DONE), (True, DONE), (False, TAG.replace("@astra", "@antigravity"))])
def test_handoff_reaches_codex_once_with_receipt_and_no_bounce(stream, busy, reply, monkeypatch):
    h, box = stream(busy=busy, final=TAG, reply=reply)
    target = h.providers["codex"]
    h.gates.release("emit")
    h.gates.wait_passed("live:pending", timeout=5)
    if busy:
        assert len(target.calls) == 1 and not target.steers
        h.gates.release("busy")
    h.gates.wait_reached("accept", timeout=5)
    assert "Review patch" in target.calls[1]["prompt"]
    assert not _notes(h, "delivered")
    if reply != DONE:
        # Make the reverse marker immediately eligible while both streams are open.
        monkeypatch.setattr(coordinator, "SETTLE_SECONDS", 0)
    h.gates.release("accept")
    h.gates.wait_reached("finish_target", timeout=5)
    h.gates.wait_passed("live:delivered", timeout=5)
    request, = _notes(h, "pending")
    receipt, = _notes(h, "delivered")
    assert receipt["metadata"]["source_seq"] == request["seq"]
    assert receipt["metadata"]["source_run_id"] == request["metadata"]["source_run_id"]
    with h.orch.runs.lock:
        assert receipt["metadata"]["target_run_id"] == h.orch.runs.active_seats[h.room_id + ":astra"]["run_id"]
    assert not h.gates.passed("agy:returning")
    if reply != DONE:
        session, _ = h.orch.autopilot.running_session(h.room_id)
        session.wakeup_cb.__self__.kick()
    h.gates.release("finish_target")
    h.gates.wait_passed("codex:returning#2", timeout=5)
    if reply != DONE:
        # Ensure the returned request was routed while its sender was still active.
        h.gates.wait_passed("note:waiting_inflight#2", timeout=5)
    h.gates.release("finish_source")
    h.finish(box)
    source = h.providers["agy"]
    assert len(source.calls) == 1 and not source.steers
    assert len(target.calls) == 2 and not target.steers
    assert _notes(h, "pending") == [request]
    assert _notes(h, "delivered") == [receipt]
    assert not _notes(h, "unconfirmed")
    # The orchestrator's owner lease remains until Harness.close().
    assert h.control_plane()["leases_held"] == ["owner"]


def test_unlimited_rounds_allow_and_coalesce_multiple_live_requests_to_a_busy_peer(stream):
    reasons = ["Review patch", "Check migration", "Scan logs"]
    lines = "\n".join([*(TAG.replace("Review patch", reason) for reason in reasons),
                       TAG.replace("Review patch", "REVIEW   patch")])
    h, box = stream(busy=True, line=lines)
    h.gates.release("emit")
    h.gates.wait_passed("event:antigravity:system_note#3", timeout=5)
    assert len(_notes(h, "pending")) == 3
    assert not _notes(h, "limited")
    assert not _notes(h, "delivered")
    h.gates.release("busy")
    h.gates.release("accept")
    h.gates.wait_reached("finish_target", timeout=5)
    target = h.providers["codex"]
    prompt = target.calls[1]["prompt"]
    assert all(reason in prompt for reason in reasons)
    h.gates.release_all()
    h.finish(box)
    assert len(target.calls) == 2
    assert not _notes(h, "limited")
    assert {ev["metadata"]["source_seq"] for ev in _notes(h, "delivered")} == {
        ev["seq"] for ev in _notes(h, "pending")}


def test_unacknowledged_handoff_has_no_delivery_receipt(stream):
    h, box = stream(cap=2, reject=True)
    h.gates.release("emit")
    h.gates.wait_reached("accept", timeout=5)
    assert "Review patch" in h.providers["codex"].calls[1]["prompt"]
    h.gates.release_all()
    h.finish(box)
    assert not _notes(h, "delivered")
    assert len(_notes(h, "unconfirmed")) == 1


@pytest.mark.parametrize("action", ["stop", "auto_off"])
def test_pending_handoff_cannot_restart_a_busy_peer_after_stop(stream, action):
    h, box = stream(busy=True)
    h.gates.release("emit")
    h.gates.wait_passed("live:pending", timeout=5)
    if action == "stop":
        h.orch.stop_room_run(h.room_id)
    else:
        h.log.ensure_room(room_id=h.room_id, auto_mode="off")
    h.gates.release_all()
    h.finish(box)
    assert len(h.providers["codex"].calls) == 1
    assert len(_notes(h, "unconfirmed")) == 1
    assert not _notes(h, "delivered")


@pytest.mark.parametrize("case", ["off", "cap", "quoted", "ordinary", "fenced", "unknown"])
def test_live_handoff_respects_session_limits_and_requires_an_explicit_control_line(stream, case, monkeypatch):
    line = {"quoted": "> " + TAG, "ordinary": "@astra Review patch", "fenced": "```\n" + TAG + "\n```",
            "unknown": TAG.replace("@astra", "@unknown")}.get(case, TAG)
    h, box = stream(mode="off" if case == "off" else "complete", cap=1 if case == "cap" else 0, line=line)
    # Hold the stream open to prove no activation was even scheduled. Returning immediately
    # would let finalization win the race and conceal an erroneously accepted marker.
    scheduled = []
    monkeypatch.setattr(coordinator.CLOCK, "call_at", lambda deadline, wake: scheduled.append(wake))
    h.gates.release("emit")
    h.gates.wait_reached("finish_source", timeout=5)
    assert not scheduled
    h.gates.release_all()
    h.finish(box)
    target = h.providers["codex"]
    assert len(target.calls) == 1 and not target.steers
    assert not _notes(h, "delivered")


def test_uncapped_default_dedup_receipt_binding_and_optional_limits():
    from types import SimpleNamespace
    from concile.turns.live_handoff import LiveHandoffs
    from concile.turns.live_signals import LiveSignal

    events = []

    def append(room_id, **kwargs):
        events.append(kwargs["metadata"])
        return {"seq": len(events)}

    # Default instance has no artificial pair or session cap, while keeping duplicate dedup and bounce suppression.
    live = LiveHandoffs(SimpleNamespace(append_event=append), "room", "en")
    first = LiveSignal("a", "b", "Review docs")
    assert live.admit(first, "r1") == 1
    assert live.admit(LiveSignal("a", "b", "REVIEW   docs"), "r1") == 0
    assert live.consumed("a", "r1", {"status": "done", "to": ["b"], "reason": "Review docs"})
    assert not live.consumed("a", "r1", {"status": "handoff", "to": ["b"], "reason": "New task"})
    wave = SimpleNamespace(run_id="r2", addressed={"b": (1,)}, live_receipts={})
    live.bind(wave)
    receive = wave.live_receipts["b"]
    receive("other", "b", [1])
    receive("r2", "other", [1])
    receive("r2", "b", [100])
    assert len(events) == 1
    receive("r2", "b", [1])
    receive("r2", "b", [1])
    assert len(events) == 2 and events[-1]["live_handoff"] == "delivered"
    assert live.admit(LiveSignal("b", "a", "Different task"), "r3")
    assert live.admit(LiveSignal("a", "b", "Third task"), "r4")
    assert live.admit(LiveSignal("a", "b", "Fourth task"), "r5")
    for index in range(8):
        assert live.admit(LiveSignal("a", f"peer{index}", "Review"), f"run{index}")
    assert not any(ev["live_handoff"] == "limited" for ev in events)
    live.settled()
    live.settled()
    assert sum(ev["live_handoff"] == "unconfirmed" for ev in events) == 11

    # Explicit positive bounds still work when configured.
    bounded_events = []
    bounded = LiveHandoffs(SimpleNamespace(append_event=lambda _r, **kw: (bounded_events.append(kw["metadata"])
                           or {"seq": len(bounded_events)})), "room", "en", max_requests=4, max_per_pair=2)
    assert bounded.admit(LiveSignal("a", "b", "First"), "r1")
    assert bounded.admit(LiveSignal("b", "a", "Second"), "r2")
    assert not bounded.admit(LiveSignal("a", "b", "Third"), "r3")
    assert bounded.consumed("a", "r3", {"status": "handoff", "to": ["b"], "reason": "Third"})
    assert bounded.admit(LiveSignal("a", "c", "One"), "r4")
    assert bounded.admit(LiveSignal("a", "d", "Two"), "r5")
    assert not bounded.admit(LiveSignal("a", "e", "Over session cap"), "r6")
    assert sum(ev["live_handoff"] == "limited" for ev in bounded_events) == 1


@pytest.mark.parametrize("settle_first", [True, False])
def test_finished_requests_are_released_without_losing_duplicate_and_return_checks(settle_first):
    from itertools import count
    from types import SimpleNamespace

    from concile.turns.live_handoff import LiveHandoffs
    from concile.turns.live_signals import LiveSignal

    events = count(1)
    live = LiveHandoffs(SimpleNamespace(append_event=lambda *a, **kw: {"seq": next(events)}), "room", "en")
    for index in range(500):
        request = LiveSignal("a", "b", f"Check result {index}")
        seq = live.admit(request, f"source_{index}")
        assert seq
        wave = SimpleNamespace(run_id=f"target_{index}", addressed={"b": [seq]}, live_receipts={})
        live.bind(wave)
        wave.live_receipts["b"](wave.run_id, "b", [seq])
        if settle_first:
            live.settled(wave.run_id)
        assert live.consumed("b", wave.run_id, {"status": "done", "to": ["a"]})
        if not settle_first:
            live.settled(wave.run_id)
        assert not live.requests
    assert not live.admit(LiveSignal("a", "b", "CHECK result 0"), "late")
    assert not live.consumed("b", "another", {"status": "handoff", "to": ["a"], "reason": "New task"})
    assert next(events) == 1001
