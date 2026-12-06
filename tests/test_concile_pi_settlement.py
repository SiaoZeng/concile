"""Pi turn settlement, prompt-based steering and client lifecycle (task 1E: P1-5, P1-7).

Replays NDJSON transcripts from `tests/replay/fixtures/pi/` through the REAL `PiAdapter`. Ordering is
expressed by the transcript itself (the fake process blocks on each expected outbound frame) and by
`threading.Event` gates; no test sleeps.
"""

from __future__ import annotations

import json
import logging
import signal
import sys
import threading
from pathlib import Path
from typing import Any, Dict, List

import pytest

ROOT = Path(__file__).resolve().parents[1]
for _p in (ROOT, ROOT / "tests"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from concile import pi_adapter
from concile.pi_adapter import PiAdapter, PiRpcError
from concile.providers.pi.protocol import pi_state_is_idle
from concile.redaction import TurnExecutionError, normalize_workspace_path

from replay.fake_popen import ReplayProcessFactory
from replay.gates import ReplayGates, join_thread
from replay.harness import CallbackRecorder, isolate_env, make_stub_bin
from replay.transcript import load_fixture


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    ws = tmp_path / "ws"
    ws.mkdir()
    return Path(normalize_workspace_path(str(ws)))


@pytest.fixture
def replay_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, workspace: Path):
    isolate_env(monkeypatch, tmp_path)
    factories: List[ReplayProcessFactory] = []

    def _make(*scenarios: str, gates: ReplayGates = None) -> ReplayProcessFactory:
        factory = ReplayProcessFactory(
            [load_fixture("pi", s) for s in scenarios],
            gates=gates,
            placeholders={"<workspace>": str(workspace)},
        )
        factory.install(monkeypatch, pi_adapter)
        factories.append(factory)
        return factory

    yield _make
    for factory in factories:
        factory.close()


class _ListHandler(logging.Handler):
    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self.records: List[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


@pytest.fixture
def pi_log() -> Any:
    """Attach a handler directly to the adapter logger (the `concile` tree does not propagate to root)."""
    logger = pi_adapter.logger
    handler = _ListHandler()
    logger.addHandler(handler)
    try:
        yield handler
    finally:
        logger.removeHandler(handler)


def _bin(tmp_path: Path) -> str:
    return make_stub_bin(tmp_path / "bin", "pi")


def _run_in_thread(fn: Any) -> Dict[str, Any]:
    box: Dict[str, Any] = {}

    def _target() -> None:
        try:
            box["result"] = fn()
        except BaseException as exc:  # noqa: BLE001 - surfaced to the test thread
            box["error"] = exc

    th = threading.Thread(target=_target, daemon=True, name="pi-settlement-turn")
    box["thread"] = th
    th.start()
    return box


# --------------------------------------------------------------------------- settlement


def test_pi_steer_during_compaction_uses_prompt_steer_and_waits_for_settlement(tmp_path, replay_env, workspace):
    factory = replay_env("steer_during_compaction")
    adapter = PiAdapter(pi_bin=_bin(tmp_path))
    rec = CallbackRecorder()
    try:
        box = _run_in_thread(lambda: adapter.run_turn(
            "Review the parser", run_key="room_settle:pi", workspace_path=str(workspace),
            access_mode="full-access", timeout=120, idle_timeout=120, on_delta=rec.on_delta,
        ))
        factory.gates.wait_passed("compaction_start")
        # agent_end of the first run and compaction_start were delivered; the turn must still be open.
        assert box["thread"].is_alive() and "result" not in box, box
        steer = adapter.steer_turn("Also cover the tests", run_key="room_settle:pi")
        join_thread(box["thread"], "pi turn after steer during compaction")
    finally:
        adapter.close()
    factory.assert_complete()
    assert "error" not in box, box.get("error")
    assert steer["ok"] is True and steer["data"]["disposition"] == "queued"
    assert steer["session_id"] == "ses_pi_compact"
    assert box["result"]["response"] == "Parser and tests reviewed."
    # Pi >= 1.6.0 is required, so no `pi --version` probe gates the steering transport.
    assert factory.run_calls == []


def test_pi_steer_during_auto_retry_reaches_the_retried_run(tmp_path, replay_env, workspace):
    factory = replay_env("steer_during_auto_retry")
    adapter = PiAdapter(pi_bin=_bin(tmp_path))
    rec = CallbackRecorder()
    try:
        box = _run_in_thread(lambda: adapter.run_turn(
            "Profile the parser", run_key="room_settle:pi", workspace_path=str(workspace),
            access_mode="full-access", timeout=120, idle_timeout=120, on_delta=rec.on_delta,
        ))
        factory.gates.wait_passed("auto_retry_start")
        # The failed attempt's agent_end (no willRetry flag) was delivered; the turn must still be open.
        assert box["thread"].is_alive() and "result" not in box and "error" not in box, box
        steer = adapter.steer_turn("Include the benchmarks", run_key="room_settle:pi")
        join_thread(box["thread"], "pi turn after steer during auto-retry")
    finally:
        adapter.close()
    factory.assert_complete()
    assert "error" not in box, box.get("error")
    assert steer["ok"] is True and steer["data"]["disposition"] == "queued"
    assert steer["session_id"] == "ses_pi_retry_steer"
    res = box["result"]
    # Neither the superseded attempt's partial text nor its 529 error leaks into the settled turn.
    assert res["response"] == "Retried with the benchmarks."
    assert res["usage"]["totalTokens"] == 48
    assert "529" not in json.dumps(res, default=str)
    assert rec.last("delta")[0] == "Retried with the benchmarks."


def test_pi_stale_generation_probe_is_ignored(tmp_path, replay_env, workspace):
    factory = replay_env("stale_settle_probe")
    adapter = PiAdapter(pi_bin=_bin(tmp_path))
    try:
        res = adapter.run_turn(
            "Explain the cache", run_key="room_settle:pi", workspace_path=str(workspace),
            access_mode="full-access", timeout=120, idle_timeout=120,
        )
        factory.gates.wait_passed("settle_probe")
    finally:
        adapter.close()
    factory.assert_complete()
    # The idle answer to the first probe (older generation) and the busy second probe did not end the turn.
    assert res["response"] == "Final pass."
    history = factory.gates.history
    assert history.index("passed:stale_probe") < history.index("passed:busy_probe") < history.index(
        "passed:settle_probe")


def test_pi_settle_probe_budget_exhausted_replaces_process(tmp_path, replay_env, workspace, pi_log):
    factory = replay_env("settle_probe_exhausted", "resume_after_replace")
    adapter = PiAdapter(pi_bin=_bin(tmp_path))
    try:
        with pytest.raises(TurnExecutionError) as excinfo:
            adapter.run_turn(
                "Run the audit", run_key="room_settle:pi", workspace_path=str(workspace),
                access_mode="full-access", timeout=120, idle_timeout=120,
            )
        err = excinfo.value
        assert "settlement not confirmed after 3 get_state probes" in str(err)
        assert err.outcome_unknown is True and err.terminal_status == "error"
        assert err.partial_text == "Audit text." and err.thread_id == "ses_pi_exhaust"
        assert any(
            r.levelno == logging.WARNING and "replacing the Pi RPC process" in r.getMessage() for r in pi_log.records
        )
        first = factory.processes[0]
        # Exited via the adapter's close() (stdin EOF or SIGTERM), before any teardown kill.
        assert first.returncode in (0, -signal.SIGTERM)
        assert adapter.health()["warm_sessions"] == 0

        # The next turn resumes the session in a fresh process.
        res = adapter.run_turn(
            "Continue the audit", run_key="room_settle:pi", workspace_path=str(workspace),
            session_id="ses_pi_exhaust", access_mode="full-access", timeout=120, idle_timeout=120,
        )
    finally:
        adapter.close()
    factory.assert_complete()
    assert res["response"] == "Audit finished."
    second = factory.processes[1]
    assert second.argv[second.argv.index("--session") + 1] == "ses_pi_exhaust"


def _tracker() -> "pi_adapter._PiTurnTracker":
    return pi_adapter._PiTurnTracker(on_delta=None, on_thinking=None, on_status=None)


_IDLE = {"isStreaming": False, "isCompacting": False, "pendingMessageCount": 0}


def test_steer_claimed_before_verdict_makes_the_probe_stale():
    tracker = _tracker()
    tracker.request_settle()
    generation = tracker.take_probe_request()
    assert generation is not None and tracker.begin_probe(generation) == 1
    # The steer lands while the probe is in flight: its idle answer describes the pre-steer state.
    assert tracker.claim_steer() is True
    assert tracker.probe_verdict(generation, dict(_IDLE)) == "stale"
    assert not tracker.idle_confirmed
    # Pi handled the steer without a new run: the re-armed probe of the new generation settles the turn.
    tracker.rearm_probe()
    regen = tracker.take_probe_request()
    assert regen == generation + 1 and tracker.begin_probe(regen) == 1
    assert tracker.probe_verdict(regen, dict(_IDLE)) == "idle"


def test_steer_after_confirmed_idle_is_refused():
    tracker = _tracker()
    tracker.request_settle()
    generation = tracker.take_probe_request()
    assert generation is not None and tracker.begin_probe(generation) == 1
    assert tracker.probe_verdict(generation, dict(_IDLE)) == "idle"
    # Confirmed idle, turn not yet finished: a steer must not start an orphan Pi run.
    assert tracker.claim_steer() is False
    tracker.finish()
    assert tracker.claim_steer() is False


def test_busy_probe_keeps_settlement_pending_until_compaction_ends():
    tracker = _tracker()
    tracker.request_settle()
    generation = tracker.take_probe_request()
    tracker.begin_probe(generation)
    assert tracker.probe_verdict(generation, dict(_IDLE, pendingMessageCount=1)) == "busy"
    # Compaction after agent_settled keeps the pending settlement but suppresses probes while it runs.
    tracker.compacting = True
    tracker.note_activity(clears_settle=False)
    tracker.rearm_probe()
    assert tracker.take_probe_request() is None
    tracker.compacting = False
    tracker.rearm_probe()
    regen = tracker.take_probe_request()
    assert regen == generation + 1 and tracker.begin_probe(regen) == 1
    assert tracker.probe_verdict(regen, dict(_IDLE)) == "idle"


def test_get_state_idle_predicate():
    idle = pi_state_is_idle
    assert idle(dict(_IDLE)) and idle({})
    assert not idle(dict(_IDLE, isStreaming=True))
    assert not idle(dict(_IDLE, isCompacting=True))
    assert not idle(dict(_IDLE, pendingMessageCount="2"))


# --------------------------------------------------------------------------- client lifecycle (P1-5)


def test_pi_unbound_client_is_closed_not_leaked(tmp_path, replay_env, workspace):
    factory = replay_env("unbound_client_closed")
    adapter = PiAdapter(pi_bin=_bin(tmp_path))
    try:
        with pytest.raises(PiRpcError, match="Failed to load session"):
            adapter.run_turn(
                "never bound", run_key="room_settle:pi", workspace_path=str(workspace),
                access_mode="full-access", timeout=60, idle_timeout=60,
            )
        proc = factory.wait_spawned()
        factory.assert_complete()
        # Exited via run_turn's `finally` close() (stdin EOF or SIGTERM), before adapter.close().
        assert proc.returncode in (0, -signal.SIGTERM)
        assert adapter.health()["active_turns"] == 0 and adapter.health()["warm_sessions"] == 0
    finally:
        adapter.close()
