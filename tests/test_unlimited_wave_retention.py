"""Unlimited Autopilot keeps live waves and just enough state to interpret late failures."""

import threading
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from concile.turns.coordinator import AutopilotCoordinator, Phase, Progress, Transition
from concile.turns.waves import AutopilotSession, WaveKind, WaveRunner, WaveSubmitError


def _wave(kind, number, handles=("a",)):
    ctx = SimpleNamespace(
        room_id="room", mode="chat", room={}, run_locale="en", run_id=f"run_{number}", ap_round=number,
        effective_auto_mode="complete", autopilot_active=True, ap_max_rounds=0,
        targets=[{"handle": h, "enabled": True} for h in handles], all_enabled_handles=handles,
        ap_session=AutopilotSession(threading.Event(), threading.Event(), list(handles)),
        seat_scopes={h: ("",) for h in handles}, cancel_ev=threading.Event(), writers=[],
        res_lock=threading.Lock(), results=[], strict_serial=False, addressed={}, live_receipts={},
    )
    wave = WaveRunner(Mock(), ctx, kind)
    wave.finalize = Mock()
    return wave


def _coordinator(root):
    host = SimpleNamespace(
        log=Mock(), run_lock=threading.Lock(), resolve_rolling_grace_s=lambda: 0,
        seat_execution_scope=lambda *_: ("",), closed=False, shutting_down=lambda: False,
        end_autopilot_session=Mock(), transition_hook=None,
    )
    host.log.work_blockers.return_value = {"request": 0, "job": 0, "decision": 0}
    host.log.get_room.return_value = {"auto_mode": "complete", "seat_configs": root.ctx.targets}
    return AutopilotCoordinator(host, root, timeout=None, explicit_auto_mode=False)


@pytest.mark.parametrize("kind", [WaveKind.PARALLEL, WaveKind.STREAMING])
def test_unlimited_session_releases_finished_waves(kind, monkeypatch):
    root = _wave(kind, 1)
    coord = _coordinator(root)
    retained = []

    def observe(c, transition, info):
        if transition in (Transition.LAUNCH, Transition.DONE):
            retained.append((len(c._waves), len(c.state.wave_had_ok)))

    def complete(wave):
        status = "continue" if wave.round_num < 150 else "done"
        result = {"handle": "a", "ok": True, "text": f'[CONCILE_STATUS status={status} reason="stage complete"]'}
        wave.ctx.results.append(result)
        if wave.kind is WaveKind.STREAMING:
            wave.on_seat_done(wave, "a", result)
        else:
            wave._settle()

    def launch(c, spec):
        wave = _wave(kind, spec.round_num)
        c.start_wave(wave)
        return wave

    coord.host.transition_hook = observe
    coord.host.launch_autopilot_wave = launch
    monkeypatch.setattr(coord, "_measure", lambda *_: Progress(ws_changed=True))
    monkeypatch.setattr(WaveRunner, "start", complete)
    coord.start()
    assert coord.phase is Phase.DONE and coord.summary.stop_reason == "quorum_done"
    assert len(retained) == 150
    assert max(waves for waves, _ in retained) <= (1 if kind is WaveKind.STREAMING else 0)
    assert max(flags for _, flags in retained) == 0
    assert retained[-1] == (0, 0)


@pytest.mark.parametrize("early", [True, False])
def test_partial_submission_keeps_streaming_wave_until_last_completion(early):
    wave = _wave(WaveKind.STREAMING, 1, ("a", "b"))
    coord = _coordinator(wave)
    result = {"ok": True, "handle": "a"}

    def submit():
        if early:
            wave.on_seat_done(wave, "a", result)
        raise WaveSubmitError(1, RuntimeError("pool closed"))

    wave.start = submit
    with pytest.raises(WaveSubmitError):
        coord.start_wave(wave)
    if not early:
        coord._finalize_ready()
        assert len(coord._waves) == 1
        wave.finalize.assert_not_called()
        wave.on_seat_done(wave, "a", result)
    coord._finalize_ready()
    assert not coord._waves
    coord._end()
    wave.finalize.assert_called_once()


def test_late_failure_still_sees_prior_success_when_seat_finishes_during_evaluation(monkeypatch):
    wave = _wave(WaveKind.STREAMING, 1, ("a", "b"))
    coord = _coordinator(wave)
    wave.start = lambda: None
    coord.start_wave(wave)
    wave.on_seat_done(wave, "a", {"ok": True, "handle": "a", "text": "done"})
    batch, inflight = coord._take_batch()
    # The second seat arrives after the snapshot. Its evaluation still needs the first result.
    wave.on_seat_done(wave, "b", {"ok": False, "handle": "b", "error": "unavailable"})
    coord._finalize_ready()
    seen = []

    def decide(**kwargs):
        seen.append(kwargs["allow_partial_failure_retry"])
        return {"action": "wait_inflight", "no_progress_streak": 0, "done_seats": set(), "stance_key": ""}

    monkeypatch.setattr("concile.turns.coordinator.evaluate_autopilot_round", decide)
    monkeypatch.setattr(coord, "_measure", lambda *_: Progress())
    coord._evaluate(batch, inflight)
    assert coord.state.wave_had_ok == {wave.run_id: True}
    coord._evaluate(*coord._take_batch())
    assert seen == [True, True]
    assert not coord.state.wave_had_ok
    coord._end()
    wave.finalize.assert_called_once()


def test_shutdown_finalizes_only_pending_streaming_waves():
    root = _wave(WaveKind.STREAMING, 1)
    coord = _coordinator(root)
    root.start = lambda: None
    coord.start_wave(root)
    coord._end()
    root.finalize.assert_called_once()
    assert not coord._waves
