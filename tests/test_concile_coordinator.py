"""The Autopilot coordinator as an event-driven state machine (plan task 4C, part b).

* T-6: an Autopilot session never holds a coordinator-pool worker for its lifetime: 20 sessions progress
  concurrently through a one-worker coordinator pool.
* No recursion: `send_message` runs once per user message; the coordinator launches every further round
  itself, from the thread that finished the previous one.

The serial-drain path is pinned as a golden in `test_concile_characterization.py`.
"""

from __future__ import annotations

import concurrent.futures
import inspect
import sys
import threading
import traceback
from pathlib import Path
from typing import Any, Dict, Iterator, List, Tuple

import pytest

ROOT = Path(__file__).resolve().parents[1]
for _p in (ROOT, ROOT / "tests"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from concile.event_log import EventLog
from concile.orchestrator import ConcileOrchestrator
from concile.orchestrator_turns import OrchestratorTurnMixin
from concile.redaction import normalize_workspace_path
from concile.turns.coordinator import Transition

from replay.fake_provider import ScriptedProvider, scripted_providers
from replay.gates import ReplayGates, join_thread

_STATUS = '[CONCILE_STATUS status={} reason="{}"]'
SEND_WAIT = 60


def _seat(handle: str, provider: str) -> Dict[str, Any]:
    return {"handle": handle, "provider": provider, "label": handle.capitalize(), "model": f"{provider}-m1",
            "effort": "medium", "access_mode": "full-access", "enabled": True}


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Tuple[Path, ReplayGates]]:
    monkeypatch.setenv("CONCILE_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("CONCILE_LANG", "en")
    for var in ("CONCILE_TURN_TIMEOUT", "CONCILE_TURN_MAX_TIMEOUT", "CONCILE_IDLE_TIMEOUT", "CONCILE_GOAL_TIMEOUT"):
        monkeypatch.delenv(var, raising=False)
    gates = ReplayGates()
    yield tmp_path, gates
    gates.abort()


class _BarrierProvider(ScriptedProvider):
    """Every round of every room meets at one barrier: a round passes only when all sessions run it at once."""

    def __init__(self, name: str, gates: ReplayGates, barrier: threading.Barrier) -> None:
        super().__init__(name, gates)
        self._barrier = barrier
        self.rounds: Dict[str, int] = {}

    def run_turn(self, prompt: str, **kw: Any) -> Dict[str, Any]:
        key = str(kw.get("run_key") or "")
        with self._lock:
            rnd = self.rounds[key] = self.rounds.get(key, 0) + 1
        self._barrier.wait()  # BrokenBarrierError (a failed turn) if the sessions cannot run side by side
        # One provider thread per room (the scripted default is one shared thread, a session-lease conflict).
        out = super().run_turn(prompt, **{**kw, "thread_id": kw.get("thread_id") or f"codex_thread_{key}"})
        out["response"] = (f"Stage {rnd} built.\n" + _STATUS.format("continue", f"build stage {rnd + 1} next")
                           if rnd == 1 else "Done.\n" + _STATUS.format("done", "all stages built and verified"))
        return out


def test_twenty_autopilot_sessions_progress_through_one_coordinator_worker(env):
    """T-6: 20 single-seat Autopilot sessions, a one-worker coordinator pool. Both rounds of every session meet
    at a 20-party barrier, so each round runs in all sessions at once: no session blocks the coordinator
    worker between its rounds (before 4C-b the first session held it until its end and the barrier broke)."""
    tmp_path, gates = env
    n_rooms = 20
    barrier = threading.Barrier(n_rooms, timeout=20.0)
    providers: Dict[str, ScriptedProvider] = dict(scripted_providers(gates))
    providers["codex"] = codex = _BarrierProvider("codex", gates, barrier)
    log = EventLog(db_path=tmp_path / "concile.db")
    orch = ConcileOrchestrator(event_log=log, **providers)
    orch._coord_pool.shutdown(wait=True)
    orch._coord_pool = concurrent.futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix="concile-coord-t6")
    rooms: List[str] = []
    for i in range(n_rooms):
        ws = tmp_path / f"ws{i}"
        ws.mkdir()
        rooms.append(log.create_room(
            title=f"T6-{i}", workspace_path=normalize_workspace_path(str(ws)), seat_configs=[_seat("codex", "codex")],
            default_access_mode="full-access", auto_mode="complete", auto_max_rounds=4,
        )["room_id"])
    results: Dict[str, Dict[str, Any]] = {}
    errors: List[BaseException] = []

    def _send(room_id: str) -> None:
        try:
            results[room_id] = orch.send_message(room_id=room_id, prompt="@codex Build the compiler",
                                                 wait_seconds=SEND_WAIT)
        except BaseException as exc:  # noqa: BLE001 - re-raised in the test thread
            errors.append(exc)

    threads = [threading.Thread(target=_send, args=(rid,), daemon=True, name=f"t6-send-{i}")
               for i, rid in enumerate(rooms)]
    try:
        for th in threads:
            th.start()
        for th in threads:
            join_thread(th, "send_message")
        assert not errors, errors
        assert not barrier.broken
        assert sorted(codex.rounds.values()) == [2] * n_rooms
        for rid in rooms:
            summary = results[rid]["autopilot"]
            assert (summary["stop_reason"], summary["rounds"]) == ("quorum_done", 2), (rid, summary)
            assert log.list_active_runs(room_id=rid) == []
        assert not orch._autopilot_sessions
        assert orch._coord_pool._max_workers == 1
    finally:
        barrier.abort()
        orch.close()
        log.close()


def test_sync_session_launches_its_rounds_without_reentering_send_message(env):
    """Three synchronous rounds (one seat): `send_message` runs exactly once (the user's message), never nested.
    Rounds 2 and 3 are launched by the coordinator on the thread that finished the previous round; no
    `send_message` frame is below a launch and the launch stack depth stays constant (before 4C-b every
    round was a nested `send_message(_inline_execute=True)` inside the root run's executor)."""
    tmp_path, gates = env
    providers = scripted_providers(gates)
    codex = providers["codex"]
    for stage in ("tokenizer", "parser", "printer"):
        codex.script("reply", text=f"{stage.capitalize()}.\n" + _STATUS.format("continue", f"implement the {stage} stage"))
    ws = tmp_path / "ws"
    ws.mkdir()
    log = EventLog(db_path=tmp_path / "concile.db")
    orch = ConcileOrchestrator(event_log=log, **providers)
    room_id = log.create_room(
        title="Depth", workspace_path=normalize_workspace_path(str(ws)), seat_configs=[_seat("codex", "codex")],
        default_access_mode="full-access", auto_mode="complete", auto_max_rounds=3,
    )["room_id"]
    depth = threading.local()
    calls: List[int] = []
    launches: List[Dict[str, Any]] = []
    orig_send = orch.send_message

    def _send(**kwargs: Any) -> Dict[str, Any]:
        depth.n = getattr(depth, "n", 0) + 1
        calls.append(depth.n)
        try:
            return orig_send(**kwargs)
        finally:
            depth.n -= 1

    def _hook(_coord: Any, transition: Transition, info: Dict[str, Any]) -> None:
        if transition is Transition.LAUNCH:
            frames = traceback.extract_stack()
            launches.append({"depth": len(frames), "send_frames": sum(f.name == "send_message" for f in frames),
                             "thread": threading.current_thread().name, "kind": info["kind"]})

    orch.send_message = _send  # type: ignore[method-assign]
    orch._autopilot_transition_hook = _hook
    try:
        out = orch.send_message(room_id=room_id, prompt="@codex Build the compiler", wait_seconds=SEND_WAIT)
        assert out["autopilot"]["stop_reason"] == "max_rounds"
        assert len(codex.calls) == 3
        assert calls == [1]  # one call, depth 1: the coordinator never re-enters `send_message`
        assert [launch["send_frames"] for launch in launches] == [0, 0]
        assert launches[0]["depth"] == launches[1]["depth"]
        assert all(launch["thread"].startswith("concile-chat") for launch in launches)
        assert all(launch["kind"] == "parallel" for launch in launches)
        private = [p for p in inspect.signature(OrchestratorTurnMixin.send_message).parameters if p.startswith("_")]
        assert private == []  # no `_autopilot_*`, `_rolling_detach`, `_inline_execute`, `_results_sink`
    finally:
        orch.close()
        log.close()
