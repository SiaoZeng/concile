"""Waves: one run of a round, executed and settled without a waiting thread (plan task 4C, part b).

A wave is one run: the seats a round (or one Autopilot step) targets, their results, the run record and its
request journal entry. `TurnService.open_wave` (`concile/services/turns.py`) plans the round (`turns/plan.plan_round`) and opens
the run; `WaveRunner` executes it in one of four shapes (`WaveKind`):

* `PARALLEL`: every seat is its own seat-pool job; the job of the last seat to return settles the wave.
* `SERIAL`: serial writers, one seat admitted after its predecessor finishes (queued notes, Stop of a queued
  seat, no second writer after an uncertain outcome).
* `STREAMING`: a rolling Autopilot wave; every seat is booked to its `AutopilotCoordinator` on its own and the
  coordinator finalizes the run once all of them were booked.
* `WORKFLOW`: a workflow driver (`WorkflowEngine.drive`, defined in `concile/workflow/runner.py`) runs the seats; blocking, in the dispatch job.

Settling a batch wave (every kind but `STREAMING`) finalizes the run (`finalize`: run status, dissent,
request journal, in-flight registration) and then calls `on_settled`. No thread waits for a wave: whoever
finishes the last seat settles it. `InflightRun` is the process-local state of a running run
(`RunRegistry.inflight_runs[run_id]`): Stop, queued notes and shutdown read and write it under `serial_lock` /
the run registry's `lock`. `AutopilotSession` is the registry entry of a running Autopilot session
(`AutopilotService`): Stop, supersession, shutdown and provider continuations reach the session
(and its `AutopilotCoordinator`, `turns/coordinator.py`) through it.
"""

from __future__ import annotations

import concurrent.futures
import enum
import functools
import itertools
import threading
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple

from concile.i18n import error_text, t, use_locale
from concile.log import get_logger
from concile.orchestrator_common import detect_dissent
from concile.redaction import redact_text

from concile.turns.plan import CommandRoute, SendCommand
from concile.turns.live_signals import LiveSignal, LiveSignalScanner
from concile.turns.seat_turn import Fence, SeatTurn, SeatTurnRequest

logger = get_logger(__name__)

# Creation order of this process's waves: queued turns of one seat start in this order (`FifoSeatLock`).
_WAVE_ORDER = itertools.count(1)


class WaveKind(enum.Enum):
    PARALLEL = "parallel"
    SERIAL = "serial"
    STREAMING = "streaming"
    WORKFLOW = "workflow"


class WaveSubmitError(RuntimeError):
    """Submitting the seats of a wave failed after `submitted` of them; the others ended `error`."""

    def __init__(self, submitted: int, cause: BaseException) -> None:
        super().__init__(str(cause))
        self.submitted = submitted
        self.cause = cause


@dataclass(eq=False)
class InflightRun:
    """Process-local state of a running run (`_inflight_runs[run_id]`); identity semantics."""

    room_id: str
    cancel_ev: threading.Event
    seat_cancel_evs: Dict[str, threading.Event]
    locale: str
    serial_lock: threading.Lock = field(default_factory=threading.Lock)
    pending_serial_seats: Set[str] = field(default_factory=set)  # waiting for a serial predecessor or the room queue
    unstarted_seats: Set[str] = field(default_factory=set)  # every seat before its projection (not workflows)
    serial_cancelled_seats: Set[str] = field(default_factory=set)  # queued serial seats a Stop cancelled
    pending_guidance: Dict[str, List[Dict[str, Any]]] = field(default_factory=dict)  # queued notes per seat
    native_slash_handles: Set[str] = field(default_factory=set)  # seats whose CLI expands the slash command
    serial_current_seat: str = ""  # the serial writer the queued seats wait for
    cancelled_seats: Set[str] = field(default_factory=set)  # seats a seat-targeted Stop cancelled
    waiting: Dict[str, Callable[[], None]] = field(default_factory=dict)  # FIFO withdrawals under serial_lock
    withdraw_group: Optional[Callable[[], None]] = None

    def cancel_waiters(self) -> None:
        """Called outside the registry lock after setting the run or seat cancellation flags."""
        with self.serial_lock:
            callbacks = [cb for h, cb in self.waiting.items()
                         if self.cancel_ev.is_set() or self.seat_cancel_evs[h].is_set()]
            if self.withdraw_group and (self.cancel_ev.is_set() or all(e.is_set() for e in self.seat_cancel_evs.values())):
                callbacks.append(self.withdraw_group)
        for cb in callbacks:
            cb()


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
    group_inputs: Tuple[int, ...] = ()
    addressed: Dict[str, Tuple[int, ...]] = field(default_factory=dict)


@dataclass(eq=False)
class AutopilotSession:
    """A running Autopilot session (listed by `AutopilotService` per room); identity semantics.

    `run_id` is the session's newest live run, `run_ids` every live run (its waves); a run leaves the set
    when it is finalized. Mutable fields are read and written under the run registry's `lock`.
    """

    cancel_ev: threading.Event  # Stop / shutdown: the session ends after its waves drained
    superseded_ev: threading.Event  # a newer session of the room took over: no further wave
    participants: List[str]
    run_id: str = ""
    run_ids: Set[str] = field(default_factory=set)
    wakeup_cb: Optional[Callable[[], None]] = None  # re-enters the coordinator (stop, supersession, close)
    group_question_seq: int = 0  # Keep later queued questions out of every turn of this conversation.
    rolling_multi_writer: bool = False  # parallel writers of a rolling session share the workspace
    late_continuations: Dict[str, List[str]] = field(default_factory=dict)  # receiving seat -> late sources


@dataclass(eq=False)
class WaveSpec:
    """A wave to open: the resolved command before its run exists (`TurnService.open_wave`).

    `send_message` fills it from the user's message (slash command, attachments, goals); the Autopilot
    coordinator from its decision (`continues_autopilot`: prompt override, in-flight and late peers).
    """

    room: Dict[str, Any]
    room_id: str
    locale: str
    cmd: SendCommand
    route: CommandRoute
    targets: List[Dict[str, Any]]
    request: Tuple[str, str]  # (request id, scope) of the request journal entry; empty id: none
    dedup_req_id: str = ""
    raw_prompt: Any = ""
    attachment_ids: Optional[Sequence[str]] = None
    attachment_inputs: List[Any] = field(default_factory=list)
    command_entry: Optional[Dict[str, Any]] = None
    skill_text: str = ""
    seat_goals: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    active_goal: Optional[Dict[str, Any]] = None
    durable_goal_run: bool = False
    scheduled_limits: Optional[Dict[str, float]] = None
    work_check_id: str = ""
    confirmed_resume_revision: Optional[int] = None
    workflow_verify_only: bool = False
    # Autopilot continuation (set by the coordinator)
    group_inputs: Tuple[int, ...] = ()
    addressed: Dict[str, Tuple[int, ...]] = field(default_factory=dict)
    ap_session: Optional[AutopilotSession] = None
    round_id: str = ""
    prompt_override: str = ""
    in_flight: Tuple[str, ...] = ()
    late_results: Tuple[str, ...] = ()
    stream: bool = False  # rolling: book every seat to the coordinator on its own

    @property
    def parsed_slash(self) -> Any:
        return self.route.slash


@dataclass(eq=False)
class WaveContext:
    """Everything a seat turn of this wave reads: the run, its plan, goals, slash command and Autopilot round."""

    room: Dict[str, Any]
    room_id: str
    run_id: str
    round_id: str
    mode: str
    prompt: Any  # the raw `send_message` prompt (a `/btw` sidecar falls back to it)
    targets: List[Dict[str, Any]]
    run_locale: str
    inflight: InflightRun
    done_ev: threading.Event
    admission_effect_id: Optional[str]
    # slash command, goals, workflow, request journal
    parsed_slash: Any
    slash_payload: Optional[Dict[str, Any]]
    command_entry: Optional[Dict[str, Any]]
    skill_text: str
    attachment_inputs: List[Any]
    seat_goals: Dict[str, Dict[str, Any]]
    seat_attempts: Dict[str, Dict[str, Any]]
    seat_before_anchors: Dict[str, Dict[str, Any]]
    active_goal_id: str
    workflow_id: str
    active_workflow_id: str
    workflow_verifier: str
    workflow_verify_only: bool
    confirmed_resume_revision: Optional[int]
    scheduled_limits: Optional[Dict[str, float]]
    question_ev: Optional[Dict[str, Any]]
    run_request: str
    request_scope: str
    # seat facts and the round plan
    seat_scopes: Dict[str, Tuple[str, str]]
    target_policies: Dict[str, Dict[str, Any]]
    dispatch_policy_hashes: Dict[str, Any]
    writers: List[str]
    strict_serial: bool
    serial_chat: bool
    parallel_shared_writers: bool
    is_btw_slash: bool
    is_goal_slash: bool
    is_workflow_run: bool
    effective_parallel: int
    timeout_clamped: int
    idle_clamped: int
    turn_auto_max_timeout: Optional[int]
    # Autopilot round of this wave
    autopilot_active: bool
    effective_auto_mode: str
    ap_round: int
    ap_max_rounds: int
    ap_session: Optional[AutopilotSession]
    all_enabled_handles: List[str]
    work_check_id: str = ""
    guard_quiet_prompt: bool = False
    ap_in_flight: Tuple[str, ...] = ()
    ap_late_results: Tuple[str, ...] = ()
    ap_prompt_override: str = ""
    group_inputs: Tuple[int, ...] = ()
    addressed: Dict[str, Tuple[int, ...]] = field(default_factory=dict)
    deadline_timer: Optional[threading.Timer] = None
    live_signal: Optional[Callable[[str, LiveSignal, LiveSignalScanner], None]] = None
    live_receipts: Dict[str, Callable[[str, str, Sequence[int]], None]] = field(default_factory=dict)
    queue_order: int = field(default_factory=lambda: next(_WAVE_ORDER))  # FIFO position of this run's seat turns
    results: List[Dict[str, Any]] = field(default_factory=list)
    res_lock: threading.Lock = field(default_factory=threading.Lock)
    group_writer_lock: threading.Lock = field(default_factory=threading.Lock)
    group_writer_fences: Dict[str, Fence] = field(default_factory=dict)  # participating handle -> live fence

    @property
    def group_chat(self) -> bool:
        return self.autopilot_active and self.effective_auto_mode == "group"

    def group_sources(self) -> Tuple[int, ...]:
        if not self.group_chat:
            return ()
        if not self.serial_chat:
            return self.group_inputs  # Parallel peers have no same-round predecessors.
        with self.res_lock:
            peers = tuple(r["event"]["seq"] for r in self.results if r.get("ok") and r.get("event")
                          and not r.get("coalesced_into") and not r.get("undelivered"))
        return self.group_inputs + peers

    @property
    def cancel_ev(self) -> threading.Event:
        return self.inflight.cancel_ev

    @property
    def seat_cancel_evs(self) -> Dict[str, threading.Event]:
        return self.inflight.seat_cancel_evs

    @property
    def serial_lock(self) -> threading.Lock:
        return self.inflight.serial_lock

    @property
    def pending_guidance(self) -> Dict[str, List[Dict[str, Any]]]:
        return self.inflight.pending_guidance

    @property
    def unstarted_seats(self) -> Set[str]:
        return self.inflight.unstarted_seats

    @property
    def ap_cancel_ev(self) -> Optional[threading.Event]:
        return self.ap_session.cancel_ev if self.ap_session is not None else None

    def seat_request(self, queued_notes: Sequence[Dict[str, Any]] = ()) -> SeatTurnRequest:
        """The slash command and timeout every regular seat turn of the wave runs with."""
        return SeatTurnRequest(parsed_slash=self.parsed_slash, slash_payload=self.slash_payload,
                               timeout_clamped=self.timeout_clamped, queued_notes=queued_notes)

    def seat_cancelled(self, handle: str) -> bool:
        """Stop of the run, of the seat, or of the run's Autopilot session."""
        seat_ev = self.seat_cancel_evs.get(handle) or self.cancel_ev
        ap_ev = self.ap_cancel_ev
        return self.cancel_ev.is_set() or seat_ev.is_set() or (ap_ev is not None and ap_ev.is_set())

    def seat_result(self, handle: str) -> Optional[Dict[str, Any]]:
        with self.res_lock:
            return next((r for r in reversed(self.results) if r.get("handle") == handle), None)

    def replace_result(self, handle: str, result: Dict[str, Any]) -> None:
        with self.res_lock:
            self.results[:] = [r for r in self.results if r.get("handle") != handle]
            self.results.append(result)


# `on_seat_done(wave, handle, result)`: a STREAMING seat finished (ran, crashed or was dropped by `close()`).
# `on_settled(wave)`: a batch wave finished and its run was finalized.
SeatDone = Callable[["WaveRunner", str, Dict[str, Any]], None]
Settled = Callable[["WaveRunner"], None]


class WaveRunner:
    """Executes one wave (one run) and settles it; see the module docstring for the four shapes.

    `host` is the `TurnService` (`execute_workflow_turn`, `log`, `ledger`, `workflows`, the seat pool
    `executors.seat`, the run registry `runs`); every seat runs as a `turns/seat_turn.SeatTurn` on it.
    """

    def __init__(self, host: Any, ctx: WaveContext, kind: WaveKind, *, session_root: bool = False) -> None:
        self.host = host
        self.ctx = ctx
        self.kind = kind
        self.session_root = session_root  # the session's first run: its `done_ev` is set when the session ends
        self.remaining = len(ctx.targets)  # STREAMING: seats not booked yet (under the coordinator's lock)
        self.finalized = False
        self.booked: Set[str] = set()
        self.on_seat_done: Optional[SeatDone] = None
        self.on_settled: Optional[Settled] = None
        self._pending = len(ctx.targets)  # batch kinds: seats still running
        self._count_lock = threading.Lock()

    @property
    def run_id(self) -> str:
        return self.ctx.run_id

    @property
    def round_num(self) -> int:
        return self.ctx.ap_round

    @property
    def handles(self) -> List[str]:
        return [c["handle"] for c in self.ctx.targets]

    # ------------------------------------------------------------------ start

    def start(self) -> None:
        """Submit the wave's seats (WORKFLOW: drive it to the end). Raises `WaveSubmitError` on a pool failure."""
        if self.kind is WaveKind.WORKFLOW:
            self._run_workflow()
            return
        submitted = 0
        try:
            if self.kind is WaveKind.SERIAL:
                self._run_serial(0, "")
                return
            done = self._streaming_future_done if self.kind is WaveKind.STREAMING else self._parallel_future_done
            for cfg in self.ctx.targets:
                if self.ctx.group_chat and cfg["handle"] in self.ctx.inflight.serial_cancelled_seats:
                    self._record_withdrawal(cfg["handle"])
                    submitted += 1
                    self._count_down(1)
                    continue
                turn = SeatTurn(self.host, self.ctx, cfg, self.ctx.seat_request())
                turn.submit(functools.partial(done, cfg))
                submitted += 1
        except Exception as exc:
            unsubmitted = self.ctx.targets[submitted:]
            self._record_unsubmitted(unsubmitted, exc)
            if submitted == 0:
                self.finalize()  # nothing runs: finish the run now, without a settle callback
            elif self.kind is WaveKind.PARALLEL:
                self._count_down(len(unsubmitted))
            raise WaveSubmitError(submitted, exc) from exc

    # ------------------------------------------------------------------ PARALLEL

    def _parallel_future_done(self, cfg: Dict[str, Any], fut: "concurrent.futures.Future[Any]") -> None:
        exc = concurrent.futures.CancelledError() if fut.cancelled() else fut.exception()
        if exc is not None:
            # A seat that fails outside its provider handler surfaces as `error` + `outcome_unknown`; it never
            # vanishes and lets the run be summarized as `completed`.
            logger.warning("seat @%s failed outside provider handler", cfg["handle"], exc_info=exc)
            self._record_seat_crash(cfg["handle"], exc)
        self._count_down(1)

    def _count_down(self, n: int) -> None:
        with self._count_lock:
            self._pending -= n
            last = self._pending == 0
        if last:
            self._settle()

    # ------------------------------------------------------------------ SERIAL

    def _serial_future_done(self, idx: int, uncertain_writer: str, fut: "concurrent.futures.Future[Any]") -> None:
        ctx = self.ctx
        handle = ctx.targets[idx]["handle"]
        if fut.cancelled():  # dropped from the seat pool by close()
            for cfg in ctx.targets[idx:]:
                self._record_dropped(cfg)
            self._settle()
            return
        exc = fut.exception()
        if exc is not None:
            logger.warning("serial seat failed outside its provider handler", exc_info=exc)
            self._record_seat_crash(handle, exc)
        if handle in ctx.writers and (ctx.seat_result(handle) or {}).get("outcome_unknown"):
            uncertain_writer = handle
        try:
            self._run_serial(idx + 1, uncertain_writer)
        except Exception as exc:
            logger.warning("serial wave %s could not start its next seat", ctx.run_id, exc_info=True)
            self._record_unsubmitted(ctx.targets[idx + 1:], exc)
            self._settle()

    def _finish_unstarted(self, handle: str, *, cancelled: bool) -> None:
        """A seat skipped by the scheduler never reaches SeatTurn's cleanup."""
        ctx = self.ctx
        attempt = ctx.seat_attempts.get(handle)
        if attempt:
            self.host.ledger.finish_unstarted_attempt(
                attempt["attempt_id"], run_id=ctx.run_id, cancelled=cancelled,
                resume=bool(ctx.parsed_slash and ctx.parsed_slash.action == "resume"),
            )

    def _record_withdrawal(self, handle: str) -> None:
        ctx = self.ctx
        log, run_id, run_locale = self.host.log, ctx.run_id, ctx.run_locale
        self._finish_unstarted(handle, cancelled=True)
        err_text = t("error.cancelled_queued", run_locale)
        log.coalescer.update_seat(
            run_id, handle, {"status": "cancelled", "error": err_text, "activity": "", "queued_note_mode": "",
                             "duration_ms": 0, **({"withdrawn_in_queue": True} if ctx.group_chat else {})})
        with ctx.res_lock:
            ctx.results.append({"handle": handle, "ok": False, "status": "cancelled", "error": err_text,
                                "text": ""})

    def _run_serial(self, start: int, uncertain_writer: str) -> None:
        """Submit at most one writer. Its completion resumes here without holding a pool slot while queued."""
        ctx, log = self.ctx, self.host.log
        inflight, run_id, run_locale = ctx.inflight, ctx.run_id, ctx.run_locale
        for idx in range(start, len(ctx.targets)):
            cfg = ctx.targets[idx]
            handle = cfg["handle"]
            with inflight.serial_lock:
                pre_cancelled = handle in inflight.serial_cancelled_seats
                inflight.pending_serial_seats.discard(handle)
                if pre_cancelled:
                    inflight.unstarted_seats.discard(handle)
                seat_queued_notes = list(inflight.pending_guidance.pop(handle, ()))
                if not pre_cancelled:
                    inflight.serial_current_seat = handle
            if pre_cancelled:
                self._record_withdrawal(handle)
                continue
            if uncertain_writer and handle in ctx.writers:
                with inflight.serial_lock:
                    inflight.unstarted_seats.discard(handle)
                    inflight.pending_guidance.pop(handle, None)
                self._finish_unstarted(handle, cancelled=False)
                message = t("worktree.writer_unconfirmed", run_locale, seat="@" + uncertain_writer)
                log.coalescer.update_seat(run_id, handle, {"status": "error", "error": message, "activity": "",
                                                           "queued_note_mode": ""})
                with ctx.res_lock:
                    ctx.results.append({"handle": handle, "ok": False, "status": "error", "error": message,
                                        "text": ""})
                continue
            if idx + 1 < len(ctx.targets):
                self.mark_serial_peers_waiting(ctx.targets[idx + 1:], handle)
            turn = SeatTurn(self.host, ctx, cfg, ctx.seat_request(seat_queued_notes))
            turn.submit(functools.partial(self._serial_future_done, idx, uncertain_writer))
            return
        self._settle()

    def mark_serial_peers_waiting(self, waiting: Sequence[Dict[str, Any]], handle: str) -> None:
        ctx, inflight = self.ctx, self.ctx.inflight
        wait_msg = t("status.queued_serial_peer", ctx.run_locale, seat="@" + handle)
        peer_updates: List[Tuple[str, str]] = []
        with inflight.serial_lock:
            for waiting_cfg in waiting:
                w_handle = waiting_cfg["handle"]
                if w_handle in inflight.pending_serial_seats:
                    w_notes = len(inflight.pending_guidance.get(w_handle) or ())
                    peer_msg = (
                        t("status.queued_serial_peer_noted", ctx.run_locale, seat="@" + handle, count=w_notes)
                        if w_notes > 0
                        else wait_msg
                    )
                    peer_updates.append((w_handle, peer_msg))
        for w_handle, peer_msg in peer_updates:
            self.host.log.coalescer.update_seat(
                ctx.run_id, w_handle, {"activity": peer_msg, "queued_note_mode": "both"}, only_if_status="queued")

    # ------------------------------------------------------------------ STREAMING

    def _streaming_future_done(self, cfg: Dict[str, Any], fut: "concurrent.futures.Future[Any]") -> None:
        handle = cfg["handle"]
        if fut.cancelled():
            self._book(handle, self._record_dropped(cfg))
            return
        exc = fut.exception()
        if exc is not None:
            logger.warning("rolling-wave seat crashed outside its provider handler", exc_info=exc)
            seat_res = self._record_seat_crash(handle, exc)
        else:
            seat_res = self.ctx.seat_result(handle)
        if seat_res is None:
            seat_res = {"handle": handle, "ok": False, "status": "error",
                        "error": t("error.seat_no_result", self.ctx.run_locale), "text": "", "outcome_unknown": True}
            with self.ctx.res_lock:
                self.ctx.results.append(seat_res)
        self._book(handle, seat_res)

    def _book(self, handle: str, result: Dict[str, Any]) -> None:
        if self.on_seat_done is None:
            logger.warning("streaming wave %s has no coordinator; seat @%s not booked", self.ctx.run_id, handle)
            return
        self.on_seat_done(self, handle, result)

    # ------------------------------------------------------------------ WORKFLOW

    def _run_workflow(self) -> None:
        ctx, host = self.ctx, self.host
        workflow_status = ""
        workflow_error: Optional[str] = None
        try:
            with use_locale(ctx.run_locale):  # step errors (`i18n.error_text`) in the run's language
                wf = host.workflows.drive(ctx.active_workflow_id, ctx.run_id,
                                          functools.partial(host.execute_workflow_turn, ctx),
                                          verifier_seat=ctx.workflow_verifier, verify_only=ctx.workflow_verify_only)
            workflow_status = wf["status"]
        except Exception as exc:
            logger.debug("workflow drive failed", exc_info=True)
            persisted = host.workflows.get_workflow(ctx.active_workflow_id)
            workflow_status = persisted["status"] if persisted else "failed"
            workflow_error = redact_text(error_text(exc, ctx.run_locale))[:600]
            if workflow_error and workflow_status != "cancelled":
                try:
                    host.log.append_event(
                        ctx.room_id,
                        author_seat="user",
                        kind="system_note",
                        content=f"[Workflow `{(persisted or {}).get('kind', 'workflow')}` · {workflow_status}] {workflow_error}",
                        round_id=ctx.round_id,
                        metadata={"workflow_id": ctx.active_workflow_id, "workflow_status": workflow_status,
                                  "error": workflow_error},
                    )
                except Exception:
                    logger.debug("could not record the workflow error note", exc_info=True)
        self._settle(workflow_status=workflow_status, workflow_error=workflow_error)

    # ------------------------------------------------------------------ seat bookkeeping

    def _record_seat_crash(self, handle: str, exc: BaseException) -> Dict[str, Any]:
        """Record a seat that failed outside its provider handler as `error` + `outcome_unknown` (caller logs)."""
        message = redact_text(error_text(exc, self.ctx.run_locale))
        try:
            self.host.log.coalescer.update_seat(
                self.ctx.run_id, handle, {"status": "error", "error": message, "activity": "", "outcome_unknown": True})
        except Exception:
            logger.warning("could not persist the failure of seat @%s", handle, exc_info=True)
        result = {"handle": handle, "ok": False, "status": "error", "error": message, "text": "",
                  "outcome_unknown": True}
        self.ctx.replace_result(handle, result)
        return result

    def _record_dropped(self, cfg: Dict[str, Any]) -> Dict[str, Any]:
        """Complete a seat whose job was dropped from the seat pool before it started.

        Only `close()` drops queued pool work (`shutdown(cancel_futures=True)`), so the seat never reached its
        provider: it ends `interrupted`, like a seat reaped after a restart, and its wave still settles.
        """
        ctx = self.ctx
        seat_h = cfg["handle"]
        err_text = t("error.interrupted_shutdown", ctx.run_locale)
        seat_res = {"handle": seat_h, "ok": False, "status": "interrupted", "error": err_text, "text": ""}
        try:
            with ctx.serial_lock:
                ctx.unstarted_seats.discard(seat_h)
                ctx.pending_guidance.pop(seat_h, None)
            self._finish_unstarted(seat_h, cancelled=False)
            self.host.log.coalescer.update_seat(ctx.run_id, seat_h, {
                "status": "interrupted", "error": err_text, "activity": "", "queued_note_mode": "", "duration_ms": 0})
        except Exception:
            logger.warning("could not persist dropped seat @%s of run %s", seat_h, ctx.run_id, exc_info=True)
        finally:
            with ctx.res_lock:
                ctx.results.append(seat_res)
        return seat_res

    def _record_unsubmitted(self, cfgs: Sequence[Dict[str, Any]], exc: BaseException) -> None:
        err_msg = redact_text(error_text(exc, self.ctx.run_locale))
        for cfg in cfgs:
            handle = cfg["handle"]
            try:
                self.host.log.coalescer.update_seat(
                    self.ctx.run_id, handle, {"status": "error", "error": err_msg, "activity": "", "outcome_unknown": True})
            except Exception:
                logger.warning("could not persist the error of seat @%s that was never submitted", handle, exc_info=True)
            with self.ctx.res_lock:
                self.ctx.results.append({"handle": handle, "ok": False, "status": "error", "error": err_msg, "text": "",
                                         "outcome_unknown": True})

    # ------------------------------------------------------------------ settle / finalize

    def _settle(self, *, workflow_status: str = "", workflow_error: Optional[str] = None) -> None:
        try:
            self.finalize(workflow_status=workflow_status, workflow_error=workflow_error)
        except Exception:
            logger.warning("finalizing run %s failed", self.ctx.run_id, exc_info=True)
        if self.on_settled is not None:
            self.on_settled(self)

    def finalize(self, *, workflow_status: str = "", workflow_error: Optional[str] = None) -> Dict[str, Any]:
        """Finish the run record (status, dissent, request journal) and unregister the run."""
        ctx, host = self.ctx, self.host
        self.finalized = True
        local_dissent: Dict[str, Any] = {"detected": False, "notes": []}
        try:
            with ctx.res_lock:
                snap_results = list(ctx.results)
            local_dissent = detect_dissent(snap_results, locale=ctx.run_locale)
            run_status = host.log._summarize_seat_states_status(snap_results)
            if workflow_status == "cancelled":
                run_status = "cancelled"
            elif (
                workflow_error is not None
                or workflow_status in ("rejected", "failed", "paused")
                or (workflow_status and any(not r.get("ok") for r in snap_results))
            ):
                run_status = "error"
            host.log.finish_run(ctx.run_id, status=run_status, dissent=local_dissent)
            if ctx.run_request:
                self._record_request_outcome(snap_results, run_status, workflow_error)
        finally:
            if ctx.deadline_timer is not None:
                ctx.deadline_timer.cancel()
            self.unregister()
            if not self.session_root:
                ctx.done_ev.set()
        return local_dissent

    def _record_request_outcome(self, snap_results: List[Dict[str, Any]], run_status: str,
                                workflow_error: Optional[str]) -> None:
        ctx = self.ctx
        any_unknown = any(r.get("outcome_unknown") for r in snap_results)
        req_stat = "outcome_unknown" if any_unknown else ("completed" if run_status == "completed" else "failed")
        try:
            self.host.ledger.update_request(
                ctx.run_request,
                scope_room_id=ctx.request_scope,
                status=req_stat,
                run_id=ctx.run_id,
                result={
                    "room_id": ctx.room_id,
                    "run_id": ctx.run_id,
                    "round_id": ctx.round_id,
                    "goal_id": ctx.active_goal_id,
                    "status": run_status,
                    **({"error": workflow_error} if workflow_error else {}),
                },
            )
        except Exception:
            logger.debug("could not record the final request status of the run", exc_info=True)

    def unregister(self) -> None:
        """Remove the run from the run registry and its session (finalize; an abandoned, never started wave)."""
        ctx, host = self.ctx, self.host
        runs = host.runs
        with runs.lock:
            evs = runs.room_cancel_events.get(ctx.room_id)
            if evs and ctx.cancel_ev in evs:
                evs.remove(ctx.cancel_ev)
            if evs is not None and not evs:
                runs.room_cancel_events.pop(ctx.room_id, None)
            runs.inflight_runs.pop(ctx.run_id, None)
            runs.run_events.pop(ctx.run_id, None)
            runs.cancelled_runs.discard(ctx.run_id)
            session = ctx.ap_session
            if session is not None:
                session.run_ids.discard(ctx.run_id)
                if session.run_id == ctx.run_id:
                    session.run_id = next(iter(session.run_ids), "")
