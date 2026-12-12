"""Exercise the real coordinator's decision state across waves, without a provider or filesystem."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from concile.autopilot import parse_seat_signal
from concile.turns.coordinator import AutopilotCoordinator, Progress
from concile.turns.waves import WaveKind


def _coordinator(mode="complete", cap=0):
    host = SimpleNamespace(shutting_down=lambda: False, log=Mock())
    ctx = SimpleNamespace(
        ap_session=Mock(), room_id="room", run_id="run", room={}, run_locale="en", mode="chat",
        effective_auto_mode=mode, ap_max_rounds=cap, ap_round=1, autopilot_active=True,
        all_enabled_handles=["a", "b", "c"],
    )
    root = SimpleNamespace(ctx=ctx, kind=WaveKind.PARALLEL, handles=list(ctx.all_enabled_handles))
    return AutopilotCoordinator(host, root, timeout=None, explicit_auto_mode=False)


def _reply(h, status, reason="review"):
    text = f'[CONCILE_STATUS status={status} reason="{reason}"]'
    return {"handle": h, "ok": True, "text": text,
            "signal": parse_seat_signal(text, handle=h, enabled_handles=["a", "b", "c"], mode="chat")}


def _decide(co, results, *, inflight=(), stopped=False, progress=Progress()):
    dec = co._decide(results, {}, progress, stopped, list(inflight), [], set())
    if dec["action"].startswith("continue"):
        co.state.round += 1
        co.state.phase_mode = dec["next_mode"]
    return dec


@pytest.mark.parametrize("mode", ["complete", "consensus"])
@pytest.mark.parametrize("peer, expected", [("done", "usage_limit"), ("busy", "waiting_inflight")])
def test_parked_handoff_respects_other_peers(mode, peer, expected):
    co = _coordinator(mode)
    co.state.round = 2
    results = [_reply("a", "handoff to=@b"), {"handle": "b", "ok": False, "failure_class": "usage_limit"}]
    if peer == "done":
        results.append(_reply("c", "done"))
    dec = _decide(co, results, inflight=["c"] if peer == "busy" else [])
    assert dec["reason_code"] == expected
    assert dec["next_targets"] == []


def test_parked_handoff_does_not_block_work_or_override_stop():
    co = _coordinator()
    co.state.parked["b"] = None
    results = [_reply("a", "handoff to=@b"), _reply("c", "continue")]
    assert _decide(co, results)["next_targets"] == ["c"]
    assert _decide(co, [_reply("c", "done")], stopped=True)["reason_code"] == "user_stop"


def test_raw_and_preparsed_handoffs_have_the_same_parking_semantics():
    co = _coordinator()
    co.state.parked["b"] = None
    co.state.done_seats.add("c")
    raw = _reply("a", "handoff to=@b")
    del raw["signal"]
    assert _decide(co, [raw])["reason_code"] == "usage_limit"


def test_mixed_handoff_keeps_available_target_and_reactivates_reset_peer():
    co = _coordinator()
    co.state.parked["b"] = None
    co.state.done_seats.add("c")
    dec = _decide(co, [_reply("a", "handoff to=@b,@c")])
    assert dec["next_targets"] == ["c"]
    assert "@b" not in dec["reason_text"]
    co.state.parked["b"] = 1.0  # The reset has now passed.
    dec = _decide(co, [_reply("c", "done")], progress=Progress(ws_changed=True))
    assert dec["next_targets"] == ["b"]


def _alternating(i):
    return [_reply("a", "discuss" if i % 2 == 0 else "continue", f"review path stage_{i}")]


@pytest.mark.parametrize("mode", ["complete", "consensus"])
@pytest.mark.parametrize("period", [14, 64, 130])
def test_uncapped_detects_long_cycles_without_retaining_the_full_session(mode, period):
    co = _coordinator(mode)
    co.state.participants = ["a"]
    co.state.room_enabled = ["a"]
    for i in range(period * 4):
        dec = _decide(co, _alternating(i % period))
        if dec["action"] == "stop_andon":
            break
    assert dec["reason_code"] == "stagnation"
    assert period <= i < 4 * period


@pytest.mark.parametrize("mode", ["complete", "consensus"])
def test_uncapped_unique_rounds_do_not_hit_a_hidden_limit(mode):
    co = _coordinator(mode)
    for i in range(512):
        assert _decide(co, _alternating(i))["action"].startswith("continue")
    assert len(co.state.history.signatures()) <= 14


def test_workspace_changes_reset_long_cycle_evidence():
    co = _coordinator()
    for i in range(128):
        progress = Progress(ws_changed=i % 14 == 0)
        assert _decide(co, _alternating(i % 14), progress=progress)["action"].startswith("continue")
