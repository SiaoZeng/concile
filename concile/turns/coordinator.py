"""The Autopilot coordinator (plan task 4C, part b): one event-driven state machine per Autopilot session.

`AutopilotCoordinator` runs the session's rounds. It merges the former synchronous round loop (single-seat and
serial sessions) and the rolling-wave loop (multi-seat parallel sessions) into one state machine with one
stop/progress evaluation (`_evaluate`, which calls `evaluate_autopilot_round`). No thread waits for it: it is
re-entered (`kick`) by the events that can change its decision and steps until it has to wait again:

* a seat of a streaming wave finished (`_on_seat_done`, on the seat's thread),
* a batch wave settled (`_on_wave_settled`, on the thread that finished its last seat),
* Stop, supersession and `close()` (`wake`, through `AutopilotSession.wakeup_cb`),
* the end of a rolling grace window or a peer wait (`DeadlineClock`).

Phases (`Phase`): COLLECTING (waves run; completions are evaluated as they arrive) -> GRACE (rolling: the
completions wait up to the grace window for slower peers) -> COLLECTING ... -> DRAINING (a stop is decided,
or the session was stopped or superseded: the running seats finish) -> DONE. A wave is launched from
COLLECTING (`_launch_next`). DONE ends the session: its waves are finalized, the session leaves the registry,
its `room.autopilot` effect settles (`turns.effects.autopilot_outcome`: `cancelled` after a Stop or supersession,
`failed` after a seat failure or a coordinator error, else `done`), the root run's `done_ev` is set and the room
executor is released.

`LoopPolicy` keeps the one difference between a rolling session (streaming waves of a multi-seat parallel
session) and a synchronous one (single-seat and serial sessions, batch waves) that is part of their behavior
(`ROLLING`, `ROUND`); every other step is the same for both (plan task 4C-d unified the rest; decision E-7
removed the early room check, so `auto_mode=off` lets both evaluate the running round and show its note).

Stop report (decision E-6): a seat the Stop reached that still delivers its answer stays `completed` and its
answer is kept; the `user_stop` note and the summary then list it apart from the seats the Stop ended
(`stop_report`: `stopped`, `finished`).

Tests observe the transitions through `AutopilotService.transition_hook(coordinator, Transition, info)`.
"""

from __future__ import annotations

import enum
import heapq
import itertools
import threading
import time
import uuid
import weakref
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Callable, Deque, Dict, List, Literal, Mapping, NamedTuple, Optional, Sequence, Set, Tuple

from concile.autopilot import (
    RoundDecision,
    evaluate_autopilot_round,
    explicit_stop_decision,
    independent_step,
    normalize_auto_mode,
    parked_seat_note,
    result_signal,
    round_cap_label,
    round_cap_reached,
    strip_control_footer,
    usage_limit_stop_decision,
)
from concile.i18n import t
from concile.log import get_logger
from concile.orchestrator_common import detect_dissent
from concile.services.runtime import OrchestratorClosedError
from concile.redaction import redact_text
from concile.turns.done_relay import DoneRelay
from concile.turns.effects import RoomDeletionRejected
from concile.turns.peer import PeerRequest, PeerWait, requests_from, work_message
from concile.work_gate import WorkGate
from concile.ledger_work import TERMINAL_WORK_STATES, WorkItemError
from concile.turns.waves import AutopilotSession, WaveKind, WaveRunner, WaveSubmitError
from concile.workspace_evidence import (
    capture_artifact_fingerprint,
    capture_workspace_anchor,
    compare_anchors,
    detect_artifact_progress,
    detect_external_artifact_dirs,
)

logger = get_logger(__name__)
SteeringEvidence = Literal["queued", "transport_accepted"]


class Phase(enum.Enum):
    COLLECTING = "collecting"
    GRACE = "grace"
    DRAINING = "draining"
    DONE = "done"


class Transition(enum.Enum):
    """Transitions reported to the test hook `_autopilot_transition_hook(coordinator, transition, info)`."""

    GRACE = "grace"  # COLLECTING -> GRACE: completions wait for slower peers
    EVALUATE = "evaluate"  # a batch of completions is evaluated
    WAIT_INFLIGHT = "wait_inflight"  # the decision waits for in-flight seats
    REEVALUATE = "reevaluate"  # a seat finished during the evaluation: evaluate again
    SERIAL_DRAIN = "serial_drain"  # serial writers were switched on: drain the running seats first
    LAUNCH = "launch"  # the next wave started
    DRAIN = "drain"  # -> DRAINING: a stop waits for the running seats
    DONE = "done"  # -> DONE


@dataclass(frozen=True)
class LoopPolicy:
    """The difference between a rolling and a synchronous Autopilot session (see the module docstring)."""

    # The wave kind. Streaming waves book their seats one by one (a session advances while slower peers still
    # run), so a stop or supersession drains the running seats at the top of every step and a coalescing grace
    # window applies; batch waves settle as a whole before the coordinator evaluates them.
    stream_seats: bool


ROLLING = LoopPolicy(stream_seats=True)
ROUND = LoopPolicy(stream_seats=False)


@dataclass
class AutopilotSummary:
    """The `autopilot` block of the `send_message` response; updated when the session ends."""

    mode: str
    active: bool
    rounds: int
    max_rounds: int
    stop_reason: str = ""
    final_run_id: str = ""
    # `user_stop` only, when a seat finished its answer despite the Stop: {"stopped": [...], "finished": [...]}.
    stop_report: Optional[Dict[str, List[str]]] = None

    def to_dict(self) -> Dict[str, Any]:
        out: Dict[str, Any] = {"mode": self.mode, "active": self.active, "rounds": self.rounds,
                               "max_rounds": self.max_rounds, "stop_reason": self.stop_reason,
                               "final_run_id": self.final_run_id}
        if self.stop_report is not None:
            out["stop_report"] = {key: list(handles) for key, handles in self.stop_report.items()}
        return out


class Progress(NamedTuple):
    ws_changed: bool = False
    scan_capped: bool = False
    artifact_changed: bool = False
    work_changed: bool = False

    def merge(self, other: "Progress") -> "Progress":
        return Progress(self.ws_changed or other.ws_changed, self.scan_capped or other.scan_capped,
                        self.artifact_changed or other.artifact_changed, self.work_changed or other.work_changed)


class SeatCompletion(NamedTuple):
    handle: str
    result: Dict[str, Any]
    run_id: str
    round_num: int


@dataclass(frozen=True)
class WaveLaunch:
    """The next wave as the coordinator decided it (`AutopilotService.launch_autopilot_wave`)."""

    mode: str
    targets: Tuple[str, ...]
    round_num: int
    round_id: str
    prompt_override: str
    in_flight: Tuple[str, ...]
    late_results: Tuple[str, ...]
    serial_writers: Optional[bool]  # None: the room's setting
    stream: bool


@dataclass
class ProgressHistory:
    """Short recurrences plus a two-signature checkpoint for uncapped sessions.

    At powers of two we remember the last pair until the next checkpoint. For any
    exact period the interval eventually spans a full cycle, so two consecutive
    repeats feed the normal stagnation rule. No round count alone ends a session.
    """

    recent: Deque[str] = field(default_factory=lambda: deque(maxlen=12))
    checkpoint: Tuple[str, ...] = ()
    count: int = 0

    def signatures(self) -> Tuple[str, ...]:
        return (*self.recent, *self.checkpoint)

    def record(self, signature: str, *, reset: bool, uncapped: bool) -> None:
        if reset:
            self.recent.clear()
            self.checkpoint = ()
            self.count = 0
        if not signature:
            return
        self.recent.append(signature)
        if uncapped:
            self.count += 1
            if self.count >= 2 and self.count & (self.count - 1) == 0:
                self.checkpoint = (self.recent[-2], self.recent[-1])


@dataclass
class DeferredWake:
    """Causes coalesced behind one occupied seat. Never keep the replies themselves."""

    run_id: str
    request_ids: Set[str] = field(default_factory=set)
    result_seqs: Set[int] = field(default_factory=set)


@dataclass
class CoordinatorState:
    """The loop variables of the session's evaluation."""

    participants: List[str]
    room_enabled: List[str]
    final_run_id: str
    phase_mode: str  # mode (`chat` / `discuss`) of the current round
    round: int = 1
    done_seats: Set[str] = field(default_factory=set)
    no_progress_streak: int = 0
    stance_key: str = ""
    progress_sig: str = ""
    history: ProgressHistory = field(default_factory=ProgressHistory)
    hint_emitted: bool = False
    pending_wakes: List[str] = field(default_factory=list)
    deferred_wakes: Dict[str, DeferredWake] = field(default_factory=dict)
    pending_relays: Dict[str, DoneRelay] = field(default_factory=dict)
    active_relays: Dict[Tuple[str, str], DoneRelay] = field(default_factory=dict)
    parked: Dict[str, Optional[float]] = field(default_factory=dict)  # usage-limited seats -> reset time
    pending_discuss: bool = False
    pending_handoff_notes: Dict[str, List[str]] = field(default_factory=dict)
    rolled_past: Set[Tuple[str, str]] = field(default_factory=set)
    pending_sync_sources: Dict[str, List[str]] = field(default_factory=dict)
    wave_had_ok: Dict[str, bool] = field(default_factory=dict)
    pending_terminal: Optional[Mapping[str, Any]] = None
    pending_terminal_ws_cap: bool = False
    stopped_seats: List[str] = field(default_factory=list)  # the Stop ended their turn (E-6)
    finished_after_stop: List[str] = field(default_factory=list)  # the Stop reached them; they still answered
    deferred: Progress = Progress()
    last_wait_key: Tuple[str, ...] = ()
    peer_waits: Dict[str, PeerWait] = field(default_factory=dict)
    prev_anchors: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    artifact_fps: Dict[str, Any] = field(default_factory=dict)
    round_started_ns: int = field(default_factory=time.time_ns)


class DeadlineClock:
    """One shared daemon thread that runs callbacks at monotonic deadlines; it exits when it has none."""

    def __init__(self) -> None:
        self._cond = threading.Condition()
        self._heap: List[Tuple[float, int, Callable[[], None]]] = []
        self._seq = itertools.count()
        self._thread: Optional[threading.Thread] = None

    def call_at(self, deadline: float, fn: Callable[[], None]) -> None:
        with self._cond:
            heapq.heappush(self._heap, (deadline, next(self._seq), fn))
            if self._thread is None:
                self._thread = threading.Thread(target=self._run, name="concile-autopilot-clock", daemon=True)
                self._thread.start()
            self._cond.notify()

    def _run(self) -> None:
        while True:
            with self._cond:
                while True:
                    if not self._heap:
                        self._thread = None
                        return
                    wait = self._heap[0][0] - time.monotonic()
                    if wait <= 0:
                        fn = heapq.heappop(self._heap)[2]
                        break
                    self._cond.wait(wait)
            try:
                fn()
            except Exception:
                logger.warning("autopilot deadline callback failed", exc_info=True)


CLOCK = DeadlineClock()


def _wake_peer_wait(ref: weakref.ReferenceType[AutopilotCoordinator]) -> None:
    coordinator = ref()
    if coordinator is not None and coordinator.phase is not Phase.DONE:
        coordinator.wake()


class AutopilotCoordinator:
    """Drives one Autopilot session from its root wave to its end (see the module docstring).

    `host` is the `AutopilotService` (`concile/services/autopilot.py`). Every mutable field is changed by the one thread that steps the coordinator
    (`_stepping`); the mailbox (`_completed`, `_active`, `_to_finalize`, `_waves`) is shared under `_lock`.
    """

    def __init__(self, host: Any, root: WaveRunner, *, timeout: Optional[int], explicit_auto_mode: bool,
                 peer_wait_s: float = 0.0) -> None:
        ctx = root.ctx
        assert ctx.ap_session is not None
        self.host = host
        self.root = root
        self.session: AutopilotSession = ctx.ap_session
        self.room_id = ctx.room_id
        self.locale = ctx.run_locale
        self.workspace = ctx.room.get("workspace_path") or ""
        self.auto_mode = ctx.effective_auto_mode
        self.explicit_auto_mode = explicit_auto_mode  # `send_message(auto_mode=...)`: the room setting is ignored
        self.max_rounds = ctx.ap_max_rounds
        self.timeout = timeout
        self.peer_wait_s = peer_wait_s
        self.policy = ROLLING if root.kind is WaveKind.STREAMING else ROUND
        self.summary = AutopilotSummary(mode=ctx.effective_auto_mode, active=ctx.autopilot_active, rounds=ctx.ap_round,
                                        max_rounds=ctx.ap_max_rounds)
        self.state = CoordinatorState(participants=root.handles, room_enabled=list(ctx.all_enabled_handles),
                                      final_run_id=ctx.run_id, phase_mode=ctx.mode)
        self.phase = Phase.COLLECTING
        self.grace_s = host.resolve_rolling_grace_s() if self.policy.stream_seats else 0.0
        self._grace_deadline = 0.0
        self._aborting = False
        self._lock = threading.Lock()
        self._completed: List[SeatCompletion] = []
        self._active: Dict[str, str] = {}  # seat handle -> run id of the wave it runs in
        self._to_finalize: List[WaveRunner] = []
        # Only streaming waves need fallback finalization at shutdown. Keeping settled
        # waves here would retain every reply and Future for an unlimited session.
        self._waves: Dict[str, WaveRunner] = {}
        self._stepping = True  # `start` owns the coordinator until the root wave runs
        self._dirty = False

    @property
    def aborted(self) -> bool:
        """The coordinator failed (root wave not started, or a step raised); it ends after its running seats."""
        return self._aborting

    # ------------------------------------------------------------------ start / waves

    def start(self) -> None:
        """Start the session (the dispatch job): initial workspace anchors, then the root wave."""
        ctx = self.root.ctx
        if self.auto_mode == "complete":
            init_ws_paths = sorted({
                str(ctx.seat_scopes[c["handle"]][0] or self.workspace)
                for c in ctx.targets
                if str(ctx.seat_scopes[c["handle"]][0] or self.workspace)
            })
            for ws_p in init_ws_paths:
                try:
                    self.state.prev_anchors[ws_p] = capture_workspace_anchor(ws_p)
                except Exception:
                    logger.warning("autopilot: initial workspace anchor capture failed", exc_info=True)
        if self.policy.stream_seats:
            with self.host.run_lock:
                self.session.wakeup_cb = self.wake
                self.session.rolling_multi_writer = bool(len(ctx.writers) > 1 and not ctx.strict_serial)
        try:
            self.start_wave(self.root)
        except Exception:
            logger.warning("autopilot: starting the root wave of room %s failed", self.room_id, exc_info=True)
            self._aborting = True
            with self._lock:
                self._dirty = True
        self._run_stepper()  # events that arrived while the root wave started

    def start_wave(self, wave: WaveRunner) -> None:
        """Register `wave` with the session, then start it. Raises what `WaveRunner.start` raises."""
        if wave.kind is WaveKind.STREAMING:
            wave.on_seat_done = self._on_seat_done
        else:
            wave.on_settled = self._on_wave_settled
        # Ownership first: an ultra-fast seat or a partial submit failure must never race the registration.
        with self._lock:
            if wave.kind is WaveKind.STREAMING:
                self._waves[wave.run_id] = wave
            for handle in wave.handles:
                self._active[handle] = wave.run_id
        try:
            wave.start()
        except WaveSubmitError as exc:
            unsubmitted = wave.handles[exc.submitted:]
            with self._lock:
                for handle in unsubmitted:
                    if self._active.get(handle) == wave.run_id:
                        self._active.pop(handle, None)
                if wave.kind is WaveKind.STREAMING:
                    wave.remaining = max(0, wave.remaining - len(unsubmitted))
                    if exc.submitted and wave.remaining == 0 and not wave.finalized:
                        self._to_finalize.append(wave)
                    elif wave.finalized:  # No seat submitted, so WaveRunner.start already finalized it.
                        self._waves.pop(wave.run_id, None)
            raise

    def _on_seat_done(self, wave: WaveRunner, handle: str, result: Dict[str, Any]) -> None:
        """A seat of a streaming wave finished: book it exactly once, then step."""
        with self._lock:
            if handle in wave.booked:
                logger.warning("rolling wave %s: seat @%s completed twice; second result ignored", wave.run_id, handle)
                return
            wave.booked.add(handle)
            self._completed.append(SeatCompletion(handle, result, wave.run_id, wave.round_num))
            if self._active.get(handle) == wave.run_id:
                self._active.pop(handle, None)
            wave.remaining = max(0, wave.remaining - 1)
            if wave.remaining == 0 and not wave.finalized:
                self._to_finalize.append(wave)
        self.kick()

    def _on_wave_settled(self, wave: WaveRunner) -> None:
        """A batch wave finished (its run is finalized): book its results as one batch, then step."""
        with wave.ctx.res_lock:
            results = list(wave.ctx.results)
        with self._lock:
            if self.phase is Phase.DONE:
                logger.debug("autopilot: wave %s settled after its session ended", wave.run_id)
                return
            for res in results:
                self._completed.append(SeatCompletion(str(res.get("handle") or ""), res, wave.run_id, wave.round_num))
            for handle in wave.handles:
                if self._active.get(handle) == wave.run_id:
                    self._active.pop(handle, None)
        self.kick()

    # ------------------------------------------------------------------ stepping

    def wake(self) -> None:
        """Re-enter from a foreign thread (Stop, supersession, `close()`, the grace clock) without stepping on it."""
        try:
            self.host.coord_pool.submit(self.kick)
        except RuntimeError:
            logger.debug("autopilot: coordinator pool is shut down; stepping on the waking thread", exc_info=True)
            self.kick()

    def kick(self) -> None:
        """Step until the session has to wait for its next event. Re-entrant calls only mark it dirty."""
        with self._lock:
            self._dirty = True
            if self._stepping:
                return
            self._stepping = True
        self._run_stepper()

    def _run_stepper(self) -> None:
        """Step while events arrive; the caller owns `_stepping`, which this releases."""
        while True:
            with self._lock:
                if not self._dirty or self.phase is Phase.DONE:
                    self._stepping = False
                    return
                self._dirty = False
            try:
                while self.phase is not Phase.DONE and self._step():
                    pass
            except Exception:
                logger.warning("autopilot coordinator of room %s failed; the session ends after its running seats",
                               self.room_id, exc_info=True)
                self._aborting = True
                with self._lock:
                    self._dirty = True

    def _step(self) -> bool:
        """One pass of the state machine; True to step again at once, False to wait for the next event."""
        if self._aborting:
            self._finalize_ready()
            if not self._running():
                self._end()
            return False
        if self.phase is Phase.GRACE:
            if not self._grace_over():
                return False
            self.phase = Phase.COLLECTING
            batch, inflight_turns = self._take_batch()
        else:
            self._finalize_ready()
            taken = self._collect()
            if taken is None:
                if self.phase is Phase.COLLECTING and self._confirmed_work():
                    return True
                if self.phase is Phase.COLLECTING and self.state.peer_waits:
                    return self._expire_peer_wait()
                return self.phase is Phase.GRACE  # entered the grace window: check its end at once
            batch, inflight_turns = taken
        self._finalize_ready()
        self._hook(Transition.EVALUATE, seats=[c.handle for c in batch], in_flight=sorted(inflight_turns))
        return self._evaluate(batch, inflight_turns)

    def _collect(self) -> Optional[Tuple[List[SeatCompletion], Dict[str, str]]]:
        """Top of a step: drain on a stop, wait for completions, or open the grace window; else a batch."""
        st = self.state
        user_stopped = self._user_stopped()
        superseded = not user_stopped and self.session.superseded_ev.is_set()
        if self.policy.stream_seats and (st.pending_terminal is not None or user_stopped or superseded):
            self._drain(user_stopped, superseded)
            return None
        with self._lock:
            running = bool(self._active or self._to_finalize)
            in_flight = sorted(self._active)
            grace = bool(self._completed and self._active and self.grace_s > 0.0)
            if self._completed and not grace:
                batch = list(self._completed)
                self._completed.clear()
                return batch, dict(self._active)
        if grace:
            self.phase = Phase.GRACE
            self._grace_deadline = time.monotonic() + self.grace_s
            CLOCK.call_at(self._grace_deadline, self.wake)
            self._hook(Transition.GRACE, in_flight=in_flight)
        elif not running:
            self._finish("")
        return None

    def _grace_over(self) -> bool:
        """The window ends at its deadline, without running peers, or at once on an explicit stop (Stop, close,
        drain: `_user_stopped`) or a supersession; the stop then drains the session at the top of the step."""
        with self._lock:
            if not self._active:
                return True
        return bool(time.monotonic() >= self._grace_deadline or self._user_stopped()
                    or self.session.superseded_ev.is_set())

    def _take_batch(self) -> Tuple[List[SeatCompletion], Dict[str, str]]:
        with self._lock:
            batch = list(self._completed)
            self._completed.clear()
            return batch, dict(self._active)

    def _drain(self, user_stopped: bool, superseded: bool) -> None:
        """A stop is pending (or the session was stopped/superseded): end once no seat runs any more."""
        st = self.state
        with self._lock:
            running = bool(self._active or self._to_finalize)
            in_flight = sorted(self._active)
            drained = [] if running else list(self._completed)
            if not running:
                self._completed.clear()
        if running:
            if self.phase is not Phase.DRAINING:
                self.phase = Phase.DRAINING
                self._hook(Transition.DRAIN, in_flight=in_flight)
            return
        self._track_stop_outcomes(drained)
        if any(c.result.get("status") == "cancelled" or bool(c.result.get("user_stopped")) for c in drained):
            user_stopped, superseded = True, False
        self.summary.rounds = st.round
        self.summary.final_run_id = st.final_run_id
        if superseded:
            self._finish("superseded")
            return
        term: Mapping[str, Any]
        if user_stopped:
            term = explicit_stop_decision(shutting_down=self.host.shutting_down(), locale=self.locale)
            ws_cap = False
        else:
            assert st.pending_terminal is not None
            term, ws_cap = st.pending_terminal, st.pending_terminal_ws_cap
        self.summary.stop_reason = term["reason_code"]
        self._finalize_ready()
        self._emit_terminal_note(self._with_stop_report(term), ws_cap)
        self._end()

    # ------------------------------------------------------------------ evaluation

    def _evaluate(self, batch: List[SeatCompletion], inflight_turns: Dict[str, str]) -> bool:
        """The single stop/progress evaluation of a batch of finished seats (`evaluate_autopilot_round`)."""
        st = self.state
        self._track_stop_outcomes(batch)
        inflight_now = list(inflight_turns.keys())
        live_room = self.host.log.get_room(self.room_id)
        if live_room is None:
            # A deleted room has nowhere to take a note or another wave: end without evaluating the round.
            return self._terminal(self._flag_stop(False), False)
        # `auto_mode=off` is honored only where the session would continue (`_advance`): the running round is
        # still evaluated and its terminal note (need_human, quorum, seat_error, ...) shown (E-7).
        self._filter_participants(live_room)
        # Settle earlier causes before merging any new ones in this batch.
        for completion in batch:
            self._recheck_wake(completion)
        batch = [self._route_result(c) for c in batch]
        late_arrivals_now, batch_wave_rids = self._absorb(batch, inflight_turns)
        cur_results = [c.result for c in batch]
        cur_dissent = detect_dissent(cur_results, locale=self.locale)
        progress = self._measure(cur_results, live_room).merge(st.deferred)
        if any(res.get("reported_result") for res in cur_results):
            progress = progress._replace(work_changed=True)
        user_stopped = self._user_stopped()
        if not user_stopped and self.session.superseded_ev.is_set():
            if inflight_now:
                return True
            return self._finish("superseded")
        # Addressed work and the author's own progress are independent. Coalesce multiple
        # requests for a seat into one wake. The inbox retains each request separately.
        new_work = [item for r in cur_results for item in r.get("work_items", ())]
        self._add_wakes([i["target"] for i in new_work if i["kind"] == "request"
                         and not i.get("signal")
                         and i["target"] in st.participants and i["target"] not in st.parked])
        prev_streak, prev_stance = st.no_progress_streak, st.stance_key
        decision = self._decide(cur_results, cur_dissent, progress, user_stopped, inflight_now, late_arrivals_now,
                                batch_wave_rids)
        # A local prerequisite need not stop independent work. Explicit human stops
        # still take precedence in the planner. Never turn a wait into another prompt.
        if decision["action"] == "stop_done":
            counts = self.host.log.work_blockers(self.room_id)
            gate = WorkGate(request=bool(counts["request"]), job=bool(counts["job"]),
                            approval=bool(counts["decision"]), inflight=bool(inflight_now), quorum=True)
            if gate.choose() != "F":
                # A settled quorum with external jobs is idle. No scheduled check or
                # approval is implied, and the generic "continue" action cannot own this pause.
                jobs_only = counts["job"] and not (counts["request"] or counts["decision"])
                reason = "work.pause_jobs" if jobs_only else "work.pause_pending"
                decision.update(action="stop_andon", reason_code="work_pending", next_targets=[],
                                reason_text=t(reason, self.locale, **counts))
                decision["work_blockers"] = counts
        # Keep the successful-peer evidence until the last seat's decision. The snapshot
        # is atomic with the batch, even if another seat finished during evaluation.
        for run_id in batch_wave_rids.difference(inflight_turns.values()):
            st.wave_had_ok.pop(run_id, None)
        if decision["action"] in ("stop_done", "stop_andon"):
            return self._terminal(decision, progress.scan_capped)
        if self.policy.stream_seats and not any(self._stop_flags(live_room)):
            self._peer_requests(batch, inflight_turns)
        if decision["action"] == "wait_inflight":
            st.deferred = progress
            wait_key = tuple(sorted(inflight_now))
            if wait_key and wait_key != st.last_wait_key and decision.get("reason_text"):
                st.last_wait_key = wait_key
                self._note(decision["reason_text"], {
                    "autopilot": True, "autopilot_event": "wait_inflight", "reason_code": "waiting_inflight",
                    "in_flight": list(inflight_now), "auto_mode": self.auto_mode, "round": st.round,
                }, what="coordinator note")
            self._hook(Transition.WAIT_INFLIGHT, in_flight=sorted(inflight_now))
            return True
        return self._advance(decision, progress, prev_streak, prev_stance, inflight_turns)

    def _decide(self, cur_results: List[Dict[str, Any]], cur_dissent: Dict[str, Any], progress: Progress,
                user_stopped: bool, inflight_now: List[str], late_arrivals_now: List[str],
                batch_wave_rids: Set[str]) -> RoundDecision:
        st = self.state
        cur_results, newly_parked = self._park_usage_limited(cur_results)
        if st.parked and not user_stopped and all(h in st.parked for h in dict.fromkeys(st.participants + inflight_now)):
            # No seat that is not usage-limited is left: the session pauses (resumable once the limits reset).
            return self._usage_limit_stop(st.done_seats - set(inflight_now))
        active = [h for h in st.participants if h not in st.parked]
        kwargs: Dict[str, Any] = dict(
            auto_mode=self.auto_mode, round_num=st.round, max_rounds=self.max_rounds, results=cur_results,
            enabled_handles=active, room_enabled_handles=[h for h in st.room_enabled if h not in st.parked],
            done_seats=st.done_seats,
            dissent=cur_dissent, workspace_changed=progress.ws_changed, no_progress_streak=st.no_progress_streak,
            prev_stance_key=st.stance_key, phase=st.phase_mode, user_cancelled=user_stopped,
            shutting_down=self.host.shutting_down(), locale=self.locale, workspace_scan_capped=progress.scan_capped,
            artifact_changed=progress.artifact_changed, work_changed=progress.work_changed, prev_progress_sig=st.progress_sig,
            seen_progress_sigs=st.history.signatures(),
        )
        # In-flight seats, pending wakes, late results and sync peers exist only in rolling sessions; a synchronous
        # session passes them empty, which `evaluate_autopilot_round` treats exactly like their absence.
        sync_peers_now = [p for p in active if st.pending_sync_sources.get(p)]
        sync_sources_now: List[str] = list(late_arrivals_now)
        for p in sync_peers_now:
            for src in st.pending_sync_sources.get(p) or ():
                if src not in sync_sources_now:
                    sync_sources_now.append(src)
        kwargs.update(
            in_flight_handles=inflight_now, pending_wakes=[h for h in st.pending_wakes if h not in st.parked],
            late_result_handles=sync_sources_now,
            pending_sync_peers=sync_peers_now, pending_discuss=st.pending_discuss,
            allow_partial_failure_retry=any(st.wave_had_ok.get(wr, False) for wr in batch_wave_rids),
        )
        decision = evaluate_autopilot_round(**kwargs)
        if st.parked and decision["reason_code"] in ("quorum_done", "quorum_consensus"):
            # The other seats are done, but a parked seat never answered: pause instead of closing the session.
            decision = self._usage_limit_stop(decision["done_seats"])
        elif newly_parked and decision["action"] not in ("stop_done", "stop_andon"):
            note = parked_seat_note({h: st.parked[h] for h in newly_parked}, self.locale)
            self._note(note["reason_text"], {
                "autopilot": True, "autopilot_event": "seat_parked", "reason_code": "usage_limit",
                "parked": list(newly_parked), "auto_mode": self.auto_mode, "round": st.round,
                **({"reset_at": note["reset_at"]} if "reset_at" in note else {}),
            }, what="parked seat note")
        st.done_seats = decision["done_seats"]
        st.no_progress_streak = decision["no_progress_streak"]
        st.stance_key = decision["stance_key"]
        st.pending_wakes = list(decision.get("pending_wakes") or ())
        retained = set(st.pending_wakes).union(decision.get("next_targets", ()))
        st.pending_relays = {h: relay for h, relay in st.pending_relays.items() if h in retained}
        st.pending_discuss = bool(decision.get("pending_discuss", False))
        next_sig = str(decision.get("progress_sig") or "")
        # A phase switch alone must not erase evidence of a repeating cycle on uncapped runs.
        reset_history = st.no_progress_streak == 0
        if self.max_rounds == 0:
            reset_history = bool(progress.ws_changed or progress.artifact_changed or sync_sources_now)
        st.history.record(next_sig, reset=reset_history, uncapped=self.max_rounds == 0)
        if next_sig:
            st.progress_sig = next_sig
        return decision

    def _park_usage_limited(self, cur_results: List[Dict[str, Any]]) -> Tuple[List[Dict[str, Any]], List[str]]:
        """Park the seats of this batch whose provider usage limit is reached; return the other results and them.

        Only the limited seat pauses while another seat can go on: a parked seat gets no wave, wake or handoff and
        does not count for the quorum. It is woken once its reset time passed (an unknown or already past reset
        time keeps it parked for the session); a parked seat that delivers another result is no longer parked.
        """
        st = self.state
        kept: List[Dict[str, Any]] = []
        newly: List[str] = []
        now = time.time()
        for res in cur_results:
            h = str(res.get("handle") or "")
            # Parse once against the room, before availability changes. Re-parsing a raw
            # handoff with its recipient missing would turn it into a discussion request.
            signal = result_signal(res, mention_universe=st.room_enabled, phase=st.phase_mode)
            if signal["status"] == "usage_limit":
                reset_at = signal.get("reset_at", res.get("reset_at"))
                # A reset time already past (stale or misparsed) would wake the seat into the same limit every round.
                st.parked[h] = float(reset_at) if reset_at is not None and float(reset_at) > now else None
                newly.append(h)
            else:
                st.parked.pop(h, None)
                kept.append(res if signal is res.get("signal") else {**res, "signal": signal})
        for h, reset_at in list(st.parked.items()):
            if h not in newly and reset_at is not None and float(reset_at) <= now:
                del st.parked[h]
                self._add_wakes([h])
        return kept, newly

    def _usage_limit_stop(self, done_seats: Set[str]) -> RoundDecision:
        st = self.state
        return usage_limit_stop_decision(dict(st.parked), done_seats=done_seats,
                                         no_progress_streak=st.no_progress_streak, stance_key=st.stance_key,
                                         locale=self.locale)

    def _advance(self, decision: RoundDecision, progress: Progress, prev_streak: int, prev_stance: str,
                 inflight_turns: Dict[str, str]) -> bool:
        """The decision continues the session: re-check stops, then launch the next wave or wait."""
        st = self.state
        live_room = self.host.log.get_room(self.room_id)
        # An explicit stop wins over a supersession, as at the top of a step and in the evaluation.
        explicit, auto_off = self._stop_flags(live_room)
        if explicit or auto_off:
            return self._terminal(self._flag_stop(auto_off), False)
        if self.session.superseded_ev.is_set():
            return self._superseded_stop()
        assert live_room is not None
        # No stale partial wave: a seat that finished during this evaluation is evaluated first.
        with self._lock:
            live_inflight = dict(self._active)
            newly_arrived = bool(self._completed) or set(live_inflight) != set(inflight_turns)
        if newly_arrived:
            self._defer(prev_streak, prev_stance, progress)
            if decision["next_mode"] == "discuss":
                st.pending_discuss = True
            elif decision["reason_code"] in ("peer_handoff", "rolling_handoff", "confirmed_request"):
                self._add_wakes(decision["next_targets"])
            self._hook(Transition.REEVALUATE, in_flight=sorted(live_inflight))
            return True
        # `serial_writers` switched on mid-session: no more shared rolling writers; drain the running seats first.
        live_serial_now = bool(live_room.get("serial_writers", False))
        if live_serial_now:
            with self.host.run_lock:
                self.session.rolling_multi_writer = False
        if live_serial_now and live_inflight:
            self._defer(prev_streak, prev_stance, progress)
            if decision["next_mode"] == "discuss":
                st.pending_discuss = True
            else:
                self._add_wakes(decision["next_targets"])
            self._hook(Transition.SERIAL_DRAIN, in_flight=sorted(live_inflight), wakes=list(st.pending_wakes))
            return True
        live_enabled = [c["handle"] for c in live_room["seat_configs"] if c.get("enabled")]
        st.room_enabled = live_enabled or st.room_enabled
        next_targets = [h for h in decision["next_targets"]
                        if h in live_enabled and h not in live_inflight and h not in st.parked]
        if not next_targets:
            if live_inflight:
                self._defer(prev_streak, prev_stance, progress)
                return True
            return self._finish("no_targets")
        return self._launch_next(decision, next_targets, live_room, live_inflight, live_serial_now)

    def _launch_next(self, decision: RoundDecision, next_targets: List[str], live_room: Dict[str, Any],
                     live_inflight: Dict[str, str], live_serial_now: bool) -> bool:
        st, pol = self.state, self.policy
        st.participants = list(dict.fromkeys(st.participants + next_targets))
        self.session.participants = list(st.participants)
        if self.auto_mode == "complete":
            live_seat_map = {c["handle"]: c for c in live_room["seat_configs"]}
            for h in next_targets:
                cfg_h = live_seat_map.get(h)
                if cfg_h is not None:
                    try:
                        p_ws = str(self.host.seat_execution_scope(live_room, cfg_h)[0] or self.workspace)
                        if p_ws and p_ws not in st.prev_anchors:
                            st.prev_anchors[p_ws] = capture_workspace_anchor(p_ws)
                    except Exception:
                        logger.warning("autopilot: workspace anchor capture for the next wave failed", exc_info=True)
        # Track rolled-past long-runners only when independent work advances past them (never on a pure
        # `late_result_sync` wave: no sync ping-pong).
        if live_inflight and decision["reason_code"] != "late_result_sync":
            st.rolled_past.update(live_inflight.items())
        wave_late_sources: List[str] = []
        wave_handoff_hints: List[str] = []
        for h in next_targets:
            for src in st.pending_sync_sources.pop(h, ()):
                if src not in wave_late_sources:
                    wave_late_sources.append(src)
            for hn in st.pending_handoff_notes.pop(h, ()):
                if hn not in wave_handoff_hints:
                    wave_handoff_hints.append(hn)
        st.last_wait_key = ()
        next_round_id = f"rnd_{uuid.uuid4().hex[:8]}"
        if decision["reason_text"]:
            self._note(decision["reason_text"], {
                "autopilot": True, "autopilot_event": decision["action"], "reason_code": decision["reason_code"],
                "round": st.round + 1, "max_rounds": self.max_rounds,
                **({"in_flight": list(live_inflight.keys())} if live_inflight else {}),
                **({"late_sources": list(wave_late_sources)} if wave_late_sources else {}),
            }, what="wave note", round_id=next_round_id, target_seats=next_targets)
        st.round_started_ns = time.time_ns()
        st.deferred = Progress()
        serial_inline = bool(pol.stream_seats and live_serial_now and decision["next_mode"] == "chat"
                             and len(next_targets) > 1 and not live_inflight)
        relays = {h: st.pending_relays.pop(h) for h in next_targets if h in st.pending_relays}
        receipts = {h: relay for h, relay in relays.items() if relay.seen}
        launch = WaveLaunch(
            mode=decision["next_mode"], targets=tuple(next_targets), round_num=st.round + 1, round_id=next_round_id,
            prompt_override=self._prompt_override(decision, wave_handoff_hints, bool(receipts)),
            in_flight=tuple(live_inflight.keys()), late_results=tuple(wave_late_sources),
            serial_writers=live_serial_now,  # the setting this decision saw (stream / serial inline)
            stream=pol.stream_seats and not serial_inline,
        )
        try:
            wave = self.host.launch_autopilot_wave(self, launch)
        except Exception as exc:
            logger.warning("autopilot: launching the next wave failed", exc_info=True)
            return self._launch_failed(exc, next_targets)
        st.active_relays.update({(h, wave.run_id): relay for h, relay in receipts.items()})
        st.round += 1
        st.phase_mode = decision["next_mode"]
        st.final_run_id = wave.run_id
        self._hook(Transition.LAUNCH, run_id=wave.run_id, targets=list(next_targets), kind=wave.kind.value)
        return True

    def _prompt_override(self, decision: RoundDecision, handoff_hints: Sequence[str], receipts: bool) -> str:
        nxt = f"Autopilot Round {self.state.round + 1}/{round_cap_label(self.max_rounds)}"
        if decision["reason_code"] == "peer_wait_expired":
            text = (f"{nxt}: Your peer has not finished. The discussion is still pending. Take one independent "
                    "step only if safe. Otherwise report the blocker and end this turn.")
        elif decision["reason_code"] == "late_result_sync":
            text = f"{nxt}: New background results arrived above. Integrate and verify all team findings."
        elif decision["action"] == "continue_discuss":
            text = f"{nxt}: Resolve the open peer question, blocker, or disagreement above."
        else:
            text = f"{nxt}: Continue implementing, testing, and verifying the next concrete step."
        if receipts:
            text += (" Review the addressed result without repeating completed work. Use plain status=done "
                     "for acknowledgements. For a new assignment or finding requiring a response, use "
                     "status=handoff to=@peer or a structured request.")
        if handoff_hints:
            text += " Deferred peer handoff: " + "; ".join(handoff_hints[:3])
        return text

    def _cancelled_source(self, run_id: str, source: str) -> bool:
        return any(row["cancel_all"] or source in row["cancel_seats"]
                   for row in self.host.log.cancel_requested_runs([run_id]))

    def _confirmed_work(self) -> bool:
        """An explicit user action can release one peer while a provider still owns its source turn."""
        with self.host.run_lock:
            if not self.session.confirmed_work:
                return False
            work = dict(self.session.confirmed_work)
            self.session.confirmed_work.clear()
        with self._lock:
            active = dict(self._active)
        st = self.state
        targets = []
        for iid, source_run in work.items():
            item = self.host.log.get_work_item(self.room_id, iid)
            if (not item or item["state"] != "pending" or item["forward_claimed"]
                    or active.get(item["source"]) != source_run or self._cancelled_source(source_run, item["source"])):
                continue
            target = item["target"]
            if target in active:
                req = PeerRequest(item["source"], target, "request", iid, active[target], work_message(item), iid)
                self.host.submit_peer(lambda req=req, src=source_run: self._forward_peer(req, source_run=src))
            elif WorkGate(fresh=target not in targets, allowed=target in st.participants,
                          ready=target not in st.parked, stopped=self._user_stopped()).choose() == "D":
                targets.append(target)
        if (not targets or not self.policy.stream_seats or round_cap_reached(st.round, self.max_rounds)
                or st.no_progress_streak >= 2 or self.auto_mode != "complete"):
            return False
        decision: RoundDecision = {
            "action": "continue_discuss", "next_targets": targets, "next_mode": "chat",
            "reason_code": "confirmed_request", "reason_text": "", "done_seats": st.done_seats - set(targets),
            "no_progress_streak": st.no_progress_streak, "stance_key": st.stance_key, "pending_wakes": st.pending_wakes,
        }
        st.done_seats = decision["done_seats"]
        return self._advance(decision, st.deferred, st.no_progress_streak, st.stance_key, active)

    def _peer_requests(self, batch: Sequence[SeatCompletion], running: Dict[str, str]) -> None:
        """Completions are booked once per wave. Retain only outstanding target runs, never reply histories."""
        st = self.state
        for item in batch:
            st.peer_waits.pop(item.handle, None)
            for wait in st.peer_waits.values():
                if wait.requester == item.handle:
                    wait.requester = None
        if not running:
            return
        for item in batch:
            for request in requests_from(item.result, running, st.room_enabled):
                target = request.target
                if request.status in ("handoff", "discuss") and self.peer_wait_s and target not in st.peer_waits:
                    deadline = time.monotonic() + self.peer_wait_s
                    sender = item.handle if request.status == "discuss" else None
                    st.peer_waits[target] = PeerWait(request.run_id, deadline, sender)
                    # A stale wake merely rechecks the current deadline. Do not pin a finished coordinator.
                    ref = weakref.ref(self)
                    CLOCK.call_at(deadline, lambda ref=ref: _wake_peer_wait(ref))
                wait = st.peer_waits.get(target)
                check = time.time() + max(0, wait.deadline - time.monotonic()) if wait and wait.deadline else None
                if item.run_id != request.run_id or request.status in ("continue", "request"):
                    self.host.submit_peer(lambda req=request, at=check: self._forward_peer(req, at))
                elif check is not None:
                    self._peer_note(request, check, evidence=None)

    def _forward_peer(self, request: PeerRequest, check_at: Optional[float] = None, *, source_run: str = "") -> None:
        """A queued attempt may outlive the target or a Stop. Never redirect to a replacement turn."""
        def stopped() -> bool:
            return (self._user_stopped() or self.session.superseded_ev.is_set() or self._aborting
                    or self.phase is Phase.DONE or self.state.pending_terminal is not None
                    or (bool(source_run) and self._cancelled_source(source_run, request.source)))

        if stopped():
            return
        try:
            room = self.host.log.get_room(self.room_id)
            if any(self._stop_flags(room)) or not room:
                return
            enabled = {c["handle"] for c in room["seat_configs"] if c.get("enabled")}
            if request.target not in enabled or request.source not in enabled:
                return
            if request.item_id:
                item = self.host.log.get_work_item(self.room_id, request.item_id)
                if not item or item["forward_claimed"] or item["state"] != "pending":
                    return
                claim = self.host.log.claim_work_forward(self.room_id, request.item_id, revision=item["revision"])
            evidence = self.host.steer_peer(self.room_id, request.target, request.run_id, request.text, stopped)
            if evidence == "transport_accepted" and request.item_id:
                self.host.log.transition_work_item(self.room_id, request.item_id, revision=claim["revision"],
                                                   state="forwarded")
        except WorkItemError:
            logger.debug("Peer work changed before forwarding completed", exc_info=True)
            return
        except Exception:
            logger.warning("autopilot peer steering was not confirmed", exc_info=True)
            evidence = None
        if stopped():
            return
        self._peer_note(request, check_at, evidence=evidence)

    def _peer_note(self, request: PeerRequest, check_at: Optional[float], *, evidence: Optional[SteeringEvidence]) -> None:
        status = {None: "deferred", "queued": "queued", "transport_accepted": "forwarded"}[evidence]
        key = f"autopilot.peer.{status}"
        self._note(t(key, self.locale, source=request.source, target=request.target), {
            "autopilot": True, "autopilot_event": "peer_request",
            "reason_code": f"peer_{status}",
            **({"steering_evidence": evidence} if evidence else {}),
            **({"source_event_id": request.event_id} if request.event_id != request.item_id else {}),
            **({"work_item_id": request.item_id} if request.item_id else {}),
            "source_seat": request.source, "target_seat": request.target,
            "signal": request.status, "target_run_id": request.run_id, "check_at": check_at,
        }, what="peer request", target_seats=[request.target])

    def _expire_peer_wait(self) -> bool:
        """Run only after Stop/drain and all ready completions. Consume each target deadline exactly once."""
        st = self.state
        with self._lock:
            if self._completed or not self._active:
                return False
            active = dict(self._active)
        for handle, wait in st.peer_waits.items():
            if wait.deadline is None or time.monotonic() < wait.deadline or active.get(handle) != wait.run_id:
                continue
            wait.deadline = None
            if self._user_stopped() or self.session.superseded_ev.is_set() or st.pending_terminal:
                return False
            eligible = (st.last_wait_key and wait.requester in st.participants
                        and wait.requester not in active and wait.requester not in st.parked)
            decision = independent_step(
                mode=self.auto_mode, round_num=st.round, cap=self.max_rounds, streak=st.no_progress_streak,
                stance=st.stance_key, done=st.done_seats, requester=wait.requester if eligible else None,
                queued=st.pending_discuss, wakes=st.pending_wakes, locale=self.locale)
            if decision:
                return self._advance(decision, st.deferred, st.no_progress_streak, st.stance_key, active)
            self._note(t("autopilot.peer.overdue", self.locale, seat=handle), {
                "autopilot": True, "autopilot_event": "peer_wait", "reason_code": "peer_wait_expired",
                "target_seat": handle, "target_run_id": wait.run_id, "round": st.round,
            }, what="peer wait")
        return False

    def _launch_failed(self, exc: Exception, next_targets: Sequence[str]) -> bool:
        cause = exc.cause if isinstance(exc, WaveSubmitError) else exc
        if isinstance(cause, OrchestratorClosedError):
            # `close()` began between the stop check and this launch.
            decision = explicit_stop_decision(shutting_down=True, locale=self.locale)
        elif isinstance(cause, RoomDeletionRejected):
            # The room's deletion barrier rose between the stop check and this launch, before the deletion's Stop
            # reached the session: a deletion is the user's stop (`explicit_stop_decision`), not a seat failure.
            # The refused seats count as stopped ones in the stop report (E-6).
            stopped = self.state.stopped_seats
            stopped.extend(h for h in next_targets if h not in stopped)
            decision = explicit_stop_decision(shutting_down=self.host.shutting_down(), locale=self.locale)
        else:
            err_label = ", ".join(f"@{h}" for h in next_targets) + f" ({redact_text(str(cause))[:140]})"
            decision = {"action": "stop_andon", "reason_code": "seat_error",
                        "reason_text": t("autopilot.stop.error", self.locale, seats=err_label)}
        return self._terminal(decision, False)

    # ------------------------------------------------------------------ evaluation helpers

    def _remember_wakes(self, result: Mapping[str, Any], signal: Mapping[str, Any], running: Dict[str, str]) -> None:
        """Retain the exact request IDs or independent addressed result that led to an in-flight wake."""
        if not running:
            return
        st = self.state
        addressed = (signal["status"] == "handoff" or (signal["status"] == "done" and signal.get("explicit")))
        recipients = set(signal.get("to") or ()) if addressed else set()
        requests = [r for r in result.get("work_items", ()) if r["kind"] == "request"]
        targets = recipients | {r["target"] for r in requests if not r.get("signal")}
        for target in targets.intersection(running):
            if target in st.pending_wakes and target not in st.deferred_wakes:
                continue  # A previous unrelated wake cannot be retired by this reply.
            wake = st.deferred_wakes.setdefault(target, DeferredWake(running[target]))
            linked = [r for r in requests if r["target"] == target]
            wake.request_ids.update(r["item_id"] for r in linked)
            if target not in recipients:
                continue
            event = result.get("event") or {}
            # A bare routing footer on a request adds no second obligation. Preserve other
            # material, including a new result in the reason alone, until its full projection.
            body = strip_control_footer(result.get("text") or event.get("content") or "")
            lines = [line for line in body.splitlines() if line.strip()]
            reports = [r for r in linked if not r.get("signal") or r.get("structured")]
            requests_only = (linked and len(lines) == len(reports)
                             and all(line.startswith("CONCILE_WORK ") for line in lines))
            reason = signal.get("reason")
            new_reason = reason and signal["status"] == "done" and all(reason != r["summary"] for r in linked)
            if not requests_only or new_reason or (event.get("metadata") or {}).get("file_refs"):
                wake.result_seqs.add(event.get("seq") or 0)  # A missing sequence cannot prove delivery.

    def _recheck_wake(self, completion: SeatCompletion) -> None:
        """Retire only fully accounted-for causes, before the planner removes the target's done credit."""
        st = self.state
        target = completion.handle
        wake = st.deferred_wakes.pop(target, None)
        if (not wake or wake.run_id != completion.run_id or target not in st.pending_wakes
                or not completion.result.get("ok") or st.pending_discuss):
            return
        event = completion.result.get("event") or {}
        delivered = (event.get("metadata") or {}).get("delivered_seqs") or ()
        if not wake.result_seqs.issubset(delivered):
            return
        for iid in wake.request_ids:
            item = self.host.log.get_work_item(self.room_id, iid)
            if not item or item["state"] not in TERMINAL_WORK_STATES:
                return
        st.pending_wakes.remove(target)
        st.pending_handoff_notes.pop(target, None)
        st.pending_relays.pop(target, None)

    def _route_result(self, completion: SeatCompletion) -> SeatCompletion:
        """Filter only the routing copy. A seat's stored answer remains intact for the next projection."""
        st = self.state
        sender, result, run_id, _ = completion
        path = st.active_relays.pop((sender, run_id), DoneRelay())
        if not result.get("ok"):
            return completion
        signal = result_signal({**result, "handle": sender}, mention_universe=st.room_enabled, phase=st.phase_mode)
        items = result.get("work_items") or ()
        targets = signal.get("to") or ()
        for item in items:
            if item["kind"] == "request":
                st.pending_relays[item["target"]] = DoneRelay()
        if signal["status"] != "done" or not signal.get("explicit"):
            if signal["status"] in ("handoff", "continue", "discuss"):
                for target in targets:
                    st.pending_relays[target] = DoneRelay()
            return completion
        changed = bool(result.get("work_changed") or any(item["kind"] == "job" for item in items))
        announced = []
        for target in targets:
            relay = path.follow(sender, target, changed)
            if relay is None or target not in st.room_enabled:
                continue
            pending = st.pending_relays.get(target)
            st.pending_relays[target] = pending.merge(relay) if pending else relay
            announced.append(target)
        return completion._replace(result={**result, "signal": {**signal, "to": announced},
                                           "reported_result": changed and bool(announced)})

    def _absorb(self, batch: Sequence[SeatCompletion], inflight_turns: Dict[str, str]) -> Tuple[List[str], Set[str]]:
        """Record handoffs to running seats and late results of rolled-past seats; return (late seats, wave ids)."""
        st = self.state
        late_arrivals_now: List[str] = []
        batch_wave_rids: Set[str] = set()
        for completion in batch:
            seat_h, seat_res, w_rid, _round = completion
            batch_wave_rids.add(w_rid)
            if seat_res.get("ok"):
                st.wave_had_ok[w_rid] = True
                sig_b = result_signal({**seat_res, "handle": seat_h}, mention_universe=st.room_enabled,
                                      phase=st.phase_mode)
                self._remember_wakes(seat_res, sig_b, inflight_turns)
                if (sig_b.get("status") == "handoff" or (sig_b.get("status") == "done" and sig_b.get("explicit"))) \
                        and sig_b.get("reason"):
                    for tgt_h in sig_b.get("to") or ():
                        if tgt_h in inflight_turns:
                            hlst = st.pending_handoff_notes.setdefault(tgt_h, [])
                            note_s = f"@{seat_h}: {sig_b['reason']}"[:160]
                            if note_s not in hlst:
                                hlst.append(note_s)
            if (seat_h, w_rid) in st.rolled_past:
                st.rolled_past.discard((seat_h, w_rid))
                if seat_res.get("ok"):
                    if seat_h not in late_arrivals_now:
                        late_arrivals_now.append(seat_h)
                    for peer_h in st.participants:
                        if peer_h != seat_h:
                            lst = st.pending_sync_sources.setdefault(peer_h, [])
                            if seat_h not in lst:
                                lst.append(seat_h)
        return late_arrivals_now, batch_wave_rids

    def _measure(self, batch_results: Sequence[Dict[str, Any]], live_rm: Optional[Dict[str, Any]]) -> Progress:
        """Workspace and artifact progress of the round (`complete` mode only)."""
        st = self.state
        if self.auto_mode != "complete":
            return Progress()
        ws_ch = ws_cap = art_ch = False
        live_seat_map = {c["handle"]: c for c in ((live_rm or {}).get("seat_configs") or [])}
        active_ws_paths: Set[str] = set(st.prev_anchors.keys())
        for h in st.participants:
            cfg_h = live_seat_map.get(h)
            if cfg_h is not None and live_rm is not None:
                try:
                    p_ws = str(self.host.seat_execution_scope(live_rm, cfg_h)[0] or self.workspace)
                    if p_ws:
                        active_ws_paths.add(p_ws)
                except Exception:
                    logger.warning("autopilot: could not resolve a participant workspace for progress tracking",
                                   exc_info=True)
        if not active_ws_paths and self.workspace:
            active_ws_paths.add(self.workspace)
        for ws_p in sorted(active_ws_paths):
            try:
                prev_a = st.prev_anchors.get(ws_p)
                cur_a = capture_workspace_anchor(ws_p, prior_anchor=prev_a)
                if prev_a is not None:
                    cmp_res = compare_anchors(prev_a, cur_a)
                    ws_ch = ws_ch or bool(cmp_res.get("changed"))
                    ws_cap = ws_cap or bool(cmp_res.get("scan_cap_hit"))
                elif cur_a.get("scan_cap_hit"):
                    ws_cap = True
                st.prev_anchors[ws_p] = cur_a
            except Exception:
                logger.warning("autopilot: workspace progress measurement failed", exc_info=True)
        round_refs: List[str] = []
        for res_item in batch_results:
            ev_obj = res_item["event"] if isinstance(res_item.get("event"), dict) else {}
            ev_meta = ev_obj["metadata"] if isinstance(ev_obj.get("metadata"), dict) else {}
            frefs = ev_meta.get("file_refs")
            if isinstance(frefs, list):
                round_refs.extend(str(p) for p in frefs if p)
        if round_refs:
            try:
                extra_roots = [str(p) for p in ((live_rm or {}).get("extra_dirs") or ()) if p]
                allowed_roots = sorted(active_ws_paths | set(extra_roots))
                cur_art_fps = capture_artifact_fingerprint(round_refs, workspace_root=self.workspace,
                                                           allowed_roots=allowed_roots)
                if detect_artifact_progress(st.artifact_fps, cur_art_fps, round_started_ns=st.round_started_ns):
                    art_ch = True
                st.artifact_fps.update(cur_art_fps)
                if not ws_ch and not art_ch and not st.hint_emitted:
                    self._external_artifacts_hint(round_refs, allowed_roots)
            except Exception:
                logger.warning("autopilot: artifact progress measurement failed", exc_info=True)
        return Progress(ws_ch, ws_cap, art_ch)

    def _external_artifacts_hint(self, round_refs: Sequence[str], allowed_roots: Sequence[str]) -> None:
        ext_dirs = detect_external_artifact_dirs(round_refs, workspace_root=self.workspace, allowed_roots=allowed_roots)
        if not ext_dirs:
            return
        self.state.hint_emitted = True
        self._note(t("autopilot.hint.external_artifacts", self.locale, dirs=", ".join(ext_dirs), first=ext_dirs[0]), {
            "external_artifacts_hint": True, "external_dirs": ext_dirs, "auto_mode": self.auto_mode,
            "round": self.state.round,
        }, what="external-artifacts hint")

    def _filter_participants(self, live_room: Dict[str, Any]) -> None:
        live_enabled_now = [c["handle"] for c in live_room["seat_configs"] if c.get("enabled")]
        if live_enabled_now:
            self.state.room_enabled = live_enabled_now
            self.state.participants = [h for h in self.state.participants if h in live_enabled_now]

    def _defer(self, prev_streak: int, prev_stance: str, progress: Progress) -> None:
        """The decision is not acted on: keep its progress for the next evaluation, undo its streak/stance."""
        st = self.state
        st.no_progress_streak = min(prev_streak, st.no_progress_streak)
        st.stance_key = prev_stance
        st.deferred = progress

    def _add_wakes(self, handles: Sequence[str]) -> None:
        for h in handles:
            if h not in self.state.pending_wakes:
                self.state.pending_wakes.append(h)

    # ------------------------------------------------------------------ stops and the end

    def _user_stopped(self) -> bool:
        admission = getattr(getattr(self.host, "scheduler", None), "admission", None)
        return bool(
            self.root.ctx.cancel_ev.is_set()
            or self.session.cancel_ev.is_set()
            or self.host.closed
            or (admission is not None and admission.is_draining())
        )

    def _stop_flags(self, live_room: Optional[Dict[str, Any]]) -> Tuple[bool, bool]:
        """(explicit stop: room gone, Stop, close or drain; `auto_mode` switched off in the room)."""
        explicit = bool(live_room is None or self._user_stopped())
        auto_off = bool(not explicit and live_room is not None and not self.explicit_auto_mode
                        and normalize_auto_mode(live_room.get("auto_mode")) == "off")
        return explicit, auto_off

    def _flag_stop(self, auto_off: bool) -> Dict[str, Any]:
        code = "auto_off" if auto_off else explicit_stop_decision(shutting_down=self.host.shutting_down())["reason_code"]
        return {"action": "stop_done" if auto_off else "stop_andon", "reason_code": code, "reason_text": ""}

    def _running(self) -> bool:
        with self._lock:
            return bool(self._active or self._to_finalize)

    def _terminal(self, decision: Mapping[str, Any], ws_cap: bool) -> bool:
        """A stop decision: drain the running seats first (DRAINING), else end with its terminal note."""
        if self._running():
            self.state.pending_terminal = decision
            self.state.pending_terminal_ws_cap = ws_cap
            return True
        st = self.state
        self.summary.rounds = st.round
        self.summary.stop_reason = decision["reason_code"]
        self.summary.final_run_id = st.final_run_id
        self._emit_terminal_note(self._with_stop_report(decision), ws_cap)
        self._end()
        return False

    def _track_stop_outcomes(self, completions: Sequence[SeatCompletion]) -> None:
        """Book which seats the Stop ended and which still delivered their answer after it (E-6)."""
        st = self.state
        for completion in completions:
            res = completion.result
            if res.get("status") == "cancelled" or res.get("user_stopped"):
                booked = st.stopped_seats
            elif res.get("ok") and res.get("stop_requested"):
                booked = st.finished_after_stop
            else:
                continue
            if completion.handle not in booked:
                booked.append(completion.handle)

    def _with_stop_report(self, decision: Mapping[str, Any]) -> Mapping[str, Any]:
        """A `user_stop` note names the seats that finished their answer despite the Stop apart from the
        stopped ones; without such a seat "Stopped by user." is already exact and stays as it is."""
        st = self.state
        if decision.get("reason_code") != "user_stop" or not decision.get("reason_text") or not st.finished_after_stop:
            return decision
        report = {"stopped": list(st.stopped_seats), "finished": list(st.finished_after_stop)}
        finished = ", ".join(f"@{h}" for h in report["finished"])
        if report["stopped"]:
            text = t("autopilot.stop.user_split", self.locale,
                     stopped=", ".join(f"@{h}" for h in report["stopped"]), finished=finished)
        else:
            text = t("autopilot.stop.user_finished", self.locale, finished=finished)
        self.summary.stop_report = report
        return {**decision, "reason_text": text, "stop_report": report}

    def _superseded_stop(self) -> bool:
        if self._running():
            return True
        return self._finish("superseded")

    def _finish(self, stop_reason: str) -> bool:
        st = self.state
        self.summary.rounds = st.round
        if stop_reason:
            self.summary.stop_reason = stop_reason
        self.summary.final_run_id = st.final_run_id
        self._end()
        return False

    def _emit_terminal_note(self, decision: Mapping[str, Any], ws_cap: bool) -> None:
        if not decision.get("reason_text"):
            return
        self._note(decision["reason_text"], {
            "autopilot": True, "autopilot_event": decision["action"], "reason_code": decision["reason_code"],
            "auto_mode": self.auto_mode, "round": self.state.round, "workspace_scan_capped": ws_cap,
            "resumable": decision["action"] == "stop_andon" and decision["reason_code"] not in ("auto_off", "need_human", "work_pending"),
            **({"work_blockers": decision["work_blockers"],
                "work_question_id": (self.root.ctx.question_ev or {}).get("event_id", "")}
               if "work_blockers" in decision else {}),
            **({"stop_report": decision["stop_report"]} if decision.get("stop_report") else {}),
            # A usage-limit stop with a known reset time (`ProviderFailure.reset_at`, plan 5D).
            **({"reset_at": decision["reset_at"]} if decision.get("reset_at") is not None else {}),
        }, what="terminal note")

    def _note(self, content: str, metadata: Dict[str, Any], *, what: str, **kwargs: Any) -> None:
        try:
            self.host.log.append_event(self.room_id, author_seat="user", kind="system_note", content=content,
                                       metadata=metadata, **kwargs)
        except Exception:
            logger.debug("autopilot: could not record the %s", what, exc_info=True)

    def _finalize_ready(self) -> None:
        while True:
            with self._lock:
                if not self._to_finalize:
                    return
                wave = self._to_finalize.pop(0)
                self._waves.pop(wave.run_id, None)
                if wave.finalized:
                    continue
                wave.finalized = True
            try:
                wave.finalize()
            except Exception:
                logger.warning("rolling wave finalization failed", exc_info=True)

    def _end(self) -> None:
        """DONE: finalize the session's streaming waves, then release the session (`_end_autopilot_session`)."""
        self.phase = Phase.DONE
        try:
            self._finalize_ready()
            with self._lock:
                pending = list(self._waves.values())
                self._waves.clear()
            self.state.wave_had_ok.clear()
            for wave in pending:
                with self._lock:
                    if wave.finalized:
                        continue
                    wave.finalized = True
                try:
                    wave.finalize()
                except Exception:
                    logger.warning("rolling wave finalization failed at coordinator exit", exc_info=True)
        finally:
            self.host.end_autopilot_session(self)
            self._hook(Transition.DONE, stop_reason=self.summary.stop_reason, rounds=self.summary.rounds)

    def _hook(self, transition: Transition, **info: Any) -> None:
        hook = self.host.transition_hook
        if hook is not None:
            hook(self, transition, info)
