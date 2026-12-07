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

from concile.dispatch_models import SendRequest
from concile.event_log import EventLog
from concile.i18n import t
from concile.orchestrator import ConcileOrchestrator
from concile.services.turns import TurnService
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
    orch.executors.coord.shutdown(wait=True)
    orch.executors.coord = concurrent.futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix="concile-coord-t6")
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
            results[room_id] = orch.send_message(SendRequest(room_id=room_id, prompt="@codex Build the compiler",
                                                 wait_seconds=SEND_WAIT))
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
        assert not orch.autopilot._sessions
        assert orch.executors.coord._max_workers == 1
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

    def _send(request: SendRequest) -> Dict[str, Any]:
        depth.n = getattr(depth, "n", 0) + 1
        calls.append(depth.n)
        try:
            return orig_send(request)
        finally:
            depth.n -= 1

    def _hook(_coord: Any, transition: Transition, info: Dict[str, Any]) -> None:
        if transition is Transition.LAUNCH:
            frames = traceback.extract_stack()
            launches.append({"depth": len(frames), "send_frames": sum(f.name == "send_message" for f in frames),
                             "thread": threading.current_thread().name, "kind": info["kind"]})

    orch.send_message = _send  # type: ignore[method-assign]
    orch.autopilot.transition_hook = _hook
    try:
        out = orch.send_message(SendRequest(room_id=room_id, prompt="@codex Build the compiler", wait_seconds=SEND_WAIT))
        assert out["autopilot"]["stop_reason"] == "max_rounds"
        assert len(codex.calls) == 3
        assert calls == [1]  # one call, depth 1: the coordinator never re-enters `send_message`
        assert [launch["send_frames"] for launch in launches] == [0, 0]
        assert launches[0]["depth"] == launches[1]["depth"]
        assert all(launch["thread"].startswith("concile-chat") for launch in launches)
        assert all(launch["kind"] == "parallel" for launch in launches)
        private = [p for p in inspect.signature(TurnService.send_message).parameters if p.startswith("_")]
        assert private == []  # no `_autopilot_*`, `_rolling_detach`, `_inline_execute`, `_results_sink`
    finally:
        orch.close()
        log.close()


# --------------------------------------------------------------------------- one rule for both loops (4C-d)


def _session_room(tmp_path: Path, log: EventLog, handles: List[str]) -> str:
    ws = tmp_path / "ws"
    ws.mkdir(exist_ok=True)
    return log.create_room(
        title="Loops", workspace_path=normalize_workspace_path(str(ws)),
        seat_configs=[_seat(h, h) for h in handles], default_access_mode="full-access", auto_mode="complete",
        auto_max_rounds=4,
    )["room_id"]


@pytest.mark.parametrize("handles,kind", [(["codex"], "round"), (["codex", "pi"], "rolling")])
def test_a_stop_racing_a_supersession_ends_the_session_as_stopped_in_both_loops(env, handles, kind):
    """The coordinator's precedence is "an explicit Stop wins over a supersession" (top of a step and the
    evaluation). A Stop and a supersession that both arrive while a decision is taken used to end the
    synchronous loop as `superseded` (it checked supersession first) and the rolling loop as `user_stop`."""
    tmp_path, gates = env
    providers = scripted_providers(gates)
    for h in handles:
        providers[h].default_text = "Step.\n" + _STATUS.format("continue", f"{h} continues with the next step")
    log = EventLog(db_path=tmp_path / "concile.db")
    orch = ConcileOrchestrator(event_log=log, **providers)
    orch.autopilot.rolling_grace_s = 0.0
    room_id = _session_room(tmp_path, log, handles)
    policies: List[str] = []

    def _hook(coord: Any, transition: Transition, _info: Dict[str, Any]) -> None:
        if transition is Transition.EVALUATE and not policies:
            policies.append("rolling" if coord.policy.stream_seats else "round")
            decide = coord._decide

            def _decide_then_race(*args: Any, **kwargs: Any) -> Dict[str, Any]:
                decision = decide(*args, **kwargs)
                coord.session.superseded_ev.set()
                coord.session.cancel_ev.set()
                return decision

            coord._decide = _decide_then_race

    orch.autopilot.transition_hook = _hook
    try:
        prompt = " ".join(f"@{h}" for h in handles) + " Build the compiler"
        out = orch.send_message(SendRequest(room_id=room_id, prompt=prompt, wait_seconds=SEND_WAIT))
        assert policies == [kind]
        assert out["autopilot"]["stop_reason"] == "user_stop"
        with log._read() as conn:
            (status,) = conn.execute("SELECT status FROM effects WHERE room_id = ? AND kind = 'room.autopilot'",
                                     (room_id,)).fetchone()
        assert status == "cancelled"
    finally:
        orch.close()
        log.close()


@pytest.mark.parametrize("handles,kind", [(["codex"], "round"), (["codex", "pi"], "rolling")])
def test_a_failed_wave_launch_writes_the_same_terminal_note_in_both_loops(env, handles, kind, monkeypatch):
    """A launch failure ends the session through the one terminal path (`_terminal`): the same `seat_error`
    note (incl. `workspace_scan_capped`) in both loops, after the running seats drained."""
    tmp_path, gates = env
    providers = scripted_providers(gates)
    for h in handles:
        providers[h].default_text = "Step.\n" + _STATUS.format("continue", f"{h} continues with the next step")
    log = EventLog(db_path=tmp_path / "concile.db")
    orch = ConcileOrchestrator(event_log=log, **providers)
    orch.autopilot.rolling_grace_s = 0.0
    room_id = _session_room(tmp_path, log, handles)
    policies: List[str] = []

    def _hook(coord: Any, transition: Transition, _info: Dict[str, Any]) -> None:
        if not policies:
            policies.append("rolling" if coord.policy.stream_seats else "round")

    def _no_wave(_coord: Any, _launch: Any) -> Any:
        raise RuntimeError("no capacity for the next wave")

    orch.autopilot.transition_hook = _hook
    monkeypatch.setattr(orch.autopilot, "launch_autopilot_wave", _no_wave)
    try:
        prompt = " ".join(f"@{h}" for h in handles) + " Build the compiler"
        out = orch.send_message(SendRequest(room_id=room_id, prompt=prompt, wait_seconds=SEND_WAIT))
        assert policies == [kind]
        assert out["autopilot"]["stop_reason"] == "seat_error"
        notes = [e for e in log.list_events(room_id) if (e.get("metadata") or {}).get("reason_code") == "seat_error"]
        assert len(notes) == 1
        assert notes[0]["metadata"] == {"autopilot": True, "autopilot_event": "stop_andon", "reason_code": "seat_error",
                                        "auto_mode": "complete", "round": 1, "workspace_scan_capped": False,
                                        "resumable": True}
        assert "no capacity for the next wave" in notes[0]["content"]
    finally:
        orch.close()
        log.close()


@pytest.mark.parametrize("handles,kind", [(["codex"], "round"), (["codex", "pi"], "rolling")])
def test_a_wave_refused_by_the_rooms_deletion_barrier_ends_the_session_as_a_user_stop(env, handles, kind):
    """A deletion raises the room's barrier, then stops the room's sessions. A next wave launched in between is
    refused (`RoomDeletionRejected`): the session ends `user_stop` as on the deletion's Stop (and as before the
    coordinator refactoring, where the refused seats ended `cancelled`), not with a `seat_error` note."""
    tmp_path, gates = env
    providers = scripted_providers(gates)
    for h in handles:
        providers[h].default_text = "Step.\n" + _STATUS.format("continue", f"{h} continues with the next step")
    log = EventLog(db_path=tmp_path / "concile.db")
    orch = ConcileOrchestrator(event_log=log, **providers)
    orch.autopilot.rolling_grace_s = 0.0
    room_id = _session_room(tmp_path, log, handles)
    policies: List[str] = []

    def _hook(coord: Any, transition: Transition, _info: Dict[str, Any]) -> None:
        if transition is Transition.EVALUATE and not policies:
            policies.append("rolling" if coord.policy.stream_seats else "round")
            assert orch.room_work.begin_room_deletion(room_id)  # the barrier rises; its Stop has not come yet

    orch.autopilot.transition_hook = _hook
    try:
        prompt = " ".join(f"@{h}" for h in handles) + " Build the compiler"
        out = orch.send_message(SendRequest(room_id=room_id, prompt=prompt, wait_seconds=SEND_WAIT))
        assert policies == [kind]
        assert out["autopilot"]["stop_reason"] == "user_stop"
        terminal = [n for n in _autopilot_notes(log, room_id) if n["metadata"]["autopilot_event"] == "stop_andon"]
        assert [(n["metadata"]["reason_code"], n["content"]) for n in terminal] == [
            ("user_stop", t("autopilot.stop.user", "en"))]
        with log._read() as conn:
            (status,) = conn.execute("SELECT status FROM effects WHERE room_id = ? AND kind = 'room.autopilot'",
                                     (room_id,)).fetchone()
        assert status == "cancelled"
        assert all(len(providers[h].calls) == 1 for h in handles)
    finally:
        orch.room_work.end_room_deletion(room_id)
        orch.close()
        log.close()


def test_a_drain_ends_the_grace_window_of_a_rolling_session_at_once(env):
    """A drain stops every Autopilot session (`shutdown`). A rolling session waiting in its grace window used
    to notice it only at the window's end or the next seat completion; the drain now wakes the coordinator and
    the window honors it like a Stop: the finished seat is evaluated and the session drains its running seat."""
    tmp_path, gates = env
    gates.add_gate("pi:hold")
    providers = scripted_providers(gates)
    providers["codex"].default_text = "Step.\n" + _STATUS.format("continue", "codex continues with the next step")
    providers["pi"].script("reply", text="Docs.\n" + _STATUS.format("done", "documentation complete"), gate="pi:hold")
    log = EventLog(db_path=tmp_path / "concile.db")
    orch = ConcileOrchestrator(event_log=log, **providers)
    orch.autopilot.rolling_grace_s = 600.0
    room_id = _session_room(tmp_path, log, ["codex", "pi"])
    seen: Dict[Transition, threading.Event] = {tr: threading.Event() for tr in (Transition.GRACE, Transition.DRAIN)}

    def _hook(_coord: Any, transition: Transition, _info: Dict[str, Any]) -> None:
        if transition in seen:
            seen[transition].set()

    orch.autopilot.transition_hook = _hook
    admission = orch.scheduler.admission
    try:
        box = _send_async(orch, room_id, "@codex @pi Build the parser")
        assert seen[Transition.GRACE].wait(SEND_WAIT)  # @codex finished; @pi still runs: the window is open
        admission.set_draining(True)
        assert seen[Transition.DRAIN].wait(SEND_WAIT / 2), "the drain must end the grace window at once"
        gates.release("pi:hold")
        out = _finish(box)
        assert out["autopilot"]["stop_reason"] == "shutdown"
        assert len(providers["codex"].calls) == 1  # no further wave after the drain
    finally:
        admission.set_draining(False)
        gates.release_all()
        orch.close()
        log.close()


# --------------------------------------------------------------------------- stop report and auto off (E-6, E-7)


def _send_async(orch: ConcileOrchestrator, room_id: str, prompt: str) -> Dict[str, Any]:
    box: Dict[str, Any] = {}

    def _run() -> None:
        try:
            box["result"] = orch.send_message(SendRequest(room_id=room_id, prompt=prompt, wait_seconds=SEND_WAIT))
        except BaseException as exc:  # noqa: BLE001 - re-raised in the test thread
            box["error"] = exc

    box["thread"] = threading.Thread(target=_run, daemon=True, name="coordinator-send")
    box["thread"].start()
    return box


def _finish(box: Dict[str, Any]) -> Dict[str, Any]:
    join_thread(box["thread"], "send_message")
    if "error" in box:
        raise box["error"]
    return box["result"]


def _autopilot_notes(log: EventLog, room_id: str) -> List[Dict[str, Any]]:
    return [e for e in log.list_events(room_id)
            if e.get("kind") == "system_note" and (e.get("metadata") or {}).get("autopilot")]


@pytest.mark.parametrize("handles,kind", [(["codex"], "round"), (["codex", "pi"], "rolling")])
def test_a_seat_that_answers_despite_the_stop_is_reported_apart_from_the_stopped_seats(env, handles, kind):
    """E-6: a Stop reaches @codex, which still delivers its answer: the seat stays `completed`, its answer is
    kept, and the stop report separates it from the seats the Stop actually ended (@pi in the rolling loop),
    in the note's metadata, in the response's `autopilot` block and in the localized note text. Both loops
    used to report every seat the Stop reached as stopped ("Stopped by user.")."""
    tmp_path, gates = env
    gates.add_gate("codex:hold")
    providers = scripted_providers(gates)
    providers["codex"].script("reply", text="Parser drafted.\n" + _STATUS.format("continue", "write the parser tests next"),
                              gate="codex:hold")
    providers["pi"].script("stream_until_cancel")
    log = EventLog(db_path=tmp_path / "concile.db")
    orch = ConcileOrchestrator(event_log=log, **providers)
    orch.autopilot.rolling_grace_s = 0.0
    room_id = _session_room(tmp_path, log, handles)
    policies: List[str] = []

    def _hook(coord: Any, _transition: Transition, _info: Dict[str, Any]) -> None:
        if not policies:
            policies.append("rolling" if coord.policy.stream_seats else "round")

    orch.autopilot.transition_hook = _hook
    try:
        box = _send_async(orch, room_id, " ".join(f"@{h}" for h in handles) + " Build the parser")
        gates.wait_reached("codex:hold")
        if "pi" in handles:
            gates.wait_passed("pi:streaming")
        stopped = orch.stop_room_run(room_id)
        assert sorted(stopped["stopped"]) == sorted(handles)  # the Stop reached every running seat
        gates.release("codex:hold")
        out = _finish(box)
        assert policies == [kind]
        expected = {"stopped": [h for h in handles if h != "codex"], "finished": ["codex"]}
        assert out["autopilot"]["stop_reason"] == "user_stop"
        assert out["autopilot"]["stop_report"] == expected
        notes = _autopilot_notes(log, room_id)
        assert [n["metadata"]["reason_code"] for n in notes] == ["user_stop"]
        assert notes[0]["metadata"]["stop_report"] == expected
        if expected["stopped"]:
            text = t("autopilot.stop.user_split", "en", stopped="@pi", finished="@codex")
        else:
            text = t("autopilot.stop.user_finished", "en", finished="@codex")
        assert notes[0]["content"] == text
        assert "despite the stop" in text
        answers = [e["content"] for e in log.list_events(room_id) if e["author_seat"] == "codex" and e["kind"] == "proposal"]
        assert [a.split("\n")[0] for a in answers] == ["Parser drafted."]  # the answer is kept
        run = log.get_run(out["run_id"])
        assert run is not None and run["seat_states"]["codex"]["status"] == "completed"  # no new status value
    finally:
        gates.release_all()
        orch.close()
        log.close()


@pytest.mark.parametrize("handles,kind", [(["codex"], "round"), (["codex", "pi"], "rolling")])
def test_auto_off_mid_session_still_shows_the_terminal_note_of_the_running_round(env, handles, kind):
    """E-7: `auto_mode=off` is set while a round runs. Both loops evaluate that round and write its terminal
    note (here `need_human`) before the session ends; the rolling loop used to end silently as `auto_off`
    (`LoopPolicy.early_room_check`). A long grace window evaluates the rolling round as one batch."""
    tmp_path, gates = env
    for gate in ("codex:hold", "pi:hold"):
        gates.add_gate(gate)
    providers = scripted_providers(gates)
    providers["codex"].script("reply", text="Two options.\n" + _STATUS.format("need_human", "choose the parser library"),
                              gate="codex:hold")
    providers["pi"].script("reply", text="Docs.\n" + _STATUS.format("done", "documentation complete"), gate="pi:hold")
    log = EventLog(db_path=tmp_path / "concile.db")
    orch = ConcileOrchestrator(event_log=log, **providers)
    orch.autopilot.rolling_grace_s = 60.0
    room_id = _session_room(tmp_path, log, handles)
    policies: List[str] = []

    def _hook(coord: Any, _transition: Transition, _info: Dict[str, Any]) -> None:
        if not policies:
            policies.append("rolling" if coord.policy.stream_seats else "round")

    orch.autopilot.transition_hook = _hook
    try:
        box = _send_async(orch, room_id, " ".join(f"@{h}" for h in handles) + " Build the parser")
        for h in handles:
            gates.wait_reached(f"{h}:hold")
        log.ensure_room(room_id=room_id, auto_mode="off")
        gates.release_all()
        out = _finish(box)
        assert policies == [kind]
        assert out["autopilot"]["stop_reason"] == "need_human"
        notes = _autopilot_notes(log, room_id)
        assert [(n["metadata"]["autopilot_event"], n["metadata"]["reason_code"]) for n in notes] == [
            ("stop_andon", "need_human")]
        assert "choose the parser library" in notes[0]["content"]
        assert len(providers["codex"].calls) == 1  # no further round after the switch
    finally:
        gates.release_all()
        orch.close()
        log.close()


class _RoomGoneLog:
    """The event log as the coordinator sees it after its room was deleted."""

    def __init__(self, log: EventLog, room_id: str) -> None:
        self._log = log
        self._room_id = room_id

    def get_room(self, room_id: str) -> Any:
        return None if room_id == self._room_id else self._log.get_room(room_id)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._log, name)


class _RoomGoneHost:
    def __init__(self, host: Any, room_id: str) -> None:
        self._host = host
        self.log = _RoomGoneLog(host.log, room_id)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._host, name)


@pytest.mark.parametrize("handles,kind", [(["codex"], "round"), (["codex", "pi"], "rolling")])
def test_a_deleted_room_ends_the_session_at_once_in_both_loops(env, handles, kind):
    """E-7: a deleted room has nowhere to write a note: both loops end before the round is evaluated (no
    terminal note, no further wave). The synchronous loop used to evaluate the round and write its note."""
    tmp_path, gates = env
    providers = scripted_providers(gates)
    providers["codex"].default_text = "Two options.\n" + _STATUS.format("need_human", "choose the parser library")
    providers["pi"].default_text = "Docs.\n" + _STATUS.format("continue", "write the usage section next")
    log = EventLog(db_path=tmp_path / "concile.db")
    orch = ConcileOrchestrator(event_log=log, **providers)
    orch.autopilot.rolling_grace_s = 60.0
    room_id = _session_room(tmp_path, log, handles)
    policies: List[str] = []

    def _hook(coord: Any, transition: Transition, _info: Dict[str, Any]) -> None:
        if transition is Transition.EVALUATE and not policies:
            policies.append("rolling" if coord.policy.stream_seats else "round")
            coord.host = _RoomGoneHost(coord.host, coord.room_id)

    orch.autopilot.transition_hook = _hook
    try:
        out = orch.send_message(SendRequest(room_id=room_id, prompt=" ".join(f"@{h}" for h in handles) + " Build the parser",
                                wait_seconds=SEND_WAIT))
        assert policies == [kind]
        assert out["autopilot"]["stop_reason"] == "user_stop"
        assert _autopilot_notes(log, room_id) == []
        assert len(providers["codex"].calls) == 1
    finally:
        orch.close()
        log.close()
