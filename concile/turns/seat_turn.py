"""One seat turn as an object with explicit phases (plan task 4C, part c).

`SeatTurn` runs one seat of a wave (`turns/waves.WaveRunner`) or one workflow step
(`TurnService.execute_workflow_turn`, `concile/services/turns.py`). Its shared per-turn state is a typed `SeatTurnState`
(leases and fences in `SeatLeases`), never closures or boxes. Phases, in order:

* **prepare** (`prepare_seat` outside the turn's `try`, `prepare_turn` inside it): access policy and the
  `/btw` variants (effort cap, read-only, stateless sidecar for a busy seat, session fork for an idle one),
  the per-seat lock or the queue wait, the active-seat registration, the `seat.turn.start` claim folded into
  the seat-lease transaction (`SeatTurnClaim.claim`), the workspace writer fence, the lease heartbeat, the
  prompt projection with the exact event seqs it carries (I7) plus queued guidance, the goal attempt start.
* **execute** (`execute`): session binding, the pre-turn auto-compaction of native-compaction seats, slash
  routing of the prompt and the provider stream (`providers.base.run_turn`); every callback emits through the
  seat coalescer. A provider-confirmed lost session is retried once with the full history. A failed provider
  attempt is retried under the instance's `RetryPolicy` (`providers.retry`, plan 5D) in exactly one place,
  `_invoke`: only a failure its driver classified and marked `retryable`, never after delivery, side effects or a
  Stop (`attempt_facts`); the wait is cancellable (a Stop ends it at once as a cancelled turn) and keeps the
  seat's leases (bounded by `max_delay_s` <= 300 s per wait; releasing them would let another turn take the seat
  in the middle of this one and split its single `seat.turn.start` effect).
* **finalize** (`finalize` on success, `fail` on error, `release` always): usage and cost, the reply event,
  the delivered-event acknowledgement (I7: `delivered_seqs` plus the reply, also recorded on the reply) with the compaction baseline written only
  for a native compaction (`native_compaction`), goal checkpoints, the error classification
  (`classify_seat_error`, failure class from `providers.failure.classify_failure`), and the lease release
  settling the effect in the same transaction (`SeatTurnClaim.settle`, Anhang C.6).

The module-level helpers are pure so the phases' decisions are unit-testable.
"""

from __future__ import annotations

import concurrent.futures
import functools
import hashlib
import json
import math
import os
import random
import threading
import time
import uuid
from contextlib import nullcontext
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from concile.autopilot import (
    build_autopilot_instruction,
    parse_seat_signal,
    preserve_compact_baseline,
    with_compact_baseline,
)
from concile.i18n import error_text, keyed_error, t, use_locale
from concile.ledger_common import (
    TERMINAL_GOAL_STATUSES,
    LeaseConflictError,
    LeaseError,
    LeaseExpiredNeedsRecoveryError,
    StaleInteractionError,
    check_goal_budget_exhausted,
    goal_objective_matches,
    map_codex_goal_status,
    seat_lease_key,
    session_lease_key,
)
from concile.log import get_logger
from concile.providers import registry
from concile.providers.base import ProviderFailure, QuietActivity, SeatRef, SessionWriterConflict, TurnCallbacks, TurnInput, run_turn
from concile.providers.drivers import DRIVER_SPECS, EXEC_RESUME_SEND_METHOD, ROOM_FORK_PENDING_TRANSPORT
from concile.providers.failure import classify_failure
from concile.providers.registry import Instance
from concile.providers.retry import AttemptFacts, GiveUp, Retry, RetryPolicy, wait_for_retry
from concile.providers.slash_modes import NATIVE_SKILL_SOURCE, SESSION_COMMAND_SOURCE
from concile.redaction import (
    SessionResumeError,
    TurnCancelledError,
    TurnExecutionError,
    redact_nested,
    redact_text,
)
from concile.slash_commands import (
    expands_natively,
    find_embedded_agy_slash,
    format_prompt_for_provider,
    seat_execution_kind,
)
from concile.turns.effects import RoomDeletionRejected, SeatTurnClaim
from concile.turns.plan import (
    btw_fork_allowed,
    btw_sidecar_allowed,
    coalescing_reply,
    plan_btw_access,
    queued_turn_coalescible,
)
from concile.turns.group import instruction as group_instruction
from concile.turns.live_signals import LiveSignalScanner
from concile.workspace_evidence import capture_workspace_anchor, compare_anchors, detect_git_root

logger = get_logger(__name__)

Fence = Tuple[str, str, int]  # (lease key, owner id, generation)

# Slash commands that never trigger the pre-turn auto-compaction.
_NO_AUTO_COMPACT_SLASH = ("compact", "clear", "rewind", "stop", "model", "usage")


# --------------------------------------------------------------------------- request and state


@dataclass(frozen=True)
class SeatTurnRequest:
    """What the wave asks of this seat turn (the regular seat defaults, or a workflow step's overrides)."""

    parsed_slash: Any
    slash_payload: Any
    timeout_clamped: int
    workflow_prompt: Optional[str] = None
    workflow_schema: Any = None
    verifier: bool = False
    workflow_usd: Optional[float] = None
    queued_notes: Sequence[Dict[str, Any]] = ()


@dataclass(eq=False)
class SeatLeases:
    """The fencing leases a seat turn holds; released (or held for recovery) by `SeatTurn.release`."""

    seat_lease: Optional[Dict[str, Any]] = None
    seat_fence: Optional[Fence] = None  # None for a `/btw` sidecar (no seat lease)
    writer_fence: Optional[Fence] = None
    session_lease: Optional[Dict[str, Any]] = None
    session_fence: Optional[Fence] = None
    heartbeat_stop: threading.Event = field(default_factory=threading.Event)
    hb_slot_id: str = ""
    hold_for_recovery: bool = False  # an uncertain outcome keeps every lease for the recovery path

    @staticmethod
    def fence_of(lease: Optional[Dict[str, Any]], owner_id: str) -> Optional[Fence]:
        return (lease["lease_key"], owner_id, lease["generation"]) if lease is not None else None

    def heartbeat_fences(self, owner_id: str) -> List[Any]:
        if self.heartbeat_stop.is_set():
            return []
        out: List[Any] = []
        if self.seat_lease is not None:
            out.append(self.fence_of(self.seat_lease, owner_id))
        if self.writer_fence:
            out.append(self.writer_fence)
        if self.session_lease is not None:
            out.append(self.fence_of(self.session_lease, owner_id))
        return out

    def to_release(self, owner_id: str) -> List[Optional[Fence]]:
        if self.hold_for_recovery:
            return []
        return [self.writer_fence, self.fence_of(self.session_lease, owner_id), self.fence_of(self.seat_lease, owner_id)]


@dataclass(eq=False)
class AttemptTrace:
    """What the current provider attempt did that the turn-level flags do not record (reset per attempt)."""

    native_session_id: str = ""  # the session the attempt was started on ('' = a new one)
    streamed: bool = False  # answer or thinking text arrived
    tool_activity: bool = False  # the provider reported activity (tool use)
    runtime_request: bool = False  # the provider asked for an approval / user input
    new_session: bool = False  # the provider bound a session other than `native_session_id`


@dataclass(eq=False)
class SeatTurnState:
    """Shared state of one seat turn across its phases."""

    handle: str
    provider: str
    model: Optional[str]
    effort: Optional[str]
    workspace: str
    access_mode: str
    policy: Dict[str, Any]
    effective_access_mode: str
    run_key: str
    goal: Optional[Dict[str, Any]]
    goal_id: str
    attempt_id: str  # cleared once an unstarted attempt is finished
    before_anchor: Optional[Dict[str, Any]]
    timeout_s: int
    idle_s: int
    max_timeout_s: Optional[int]
    progress_timeout: bool
    cancel_ev: threading.Event  # the seat's own Stop event (else the run's)
    # seat lock, lane and leases
    seat_lock: Any = None
    ticket: Optional[Tuple[float, int]] = None
    lock_acquired: bool = False
    sidecar: bool = False  # `/btw` to a busy seat: stateless, read-only, no seat lease
    observation: bool = False  # One leased, stateless read-only check. Never reuse or advance a session.
    btw_fork: bool = False  # `/btw` to an idle seat: an ephemeral fork of its session
    claim: Optional[SeatTurnClaim] = None
    control_lock: threading.Lock = field(default_factory=threading.Lock)
    started: float = 0.0
    leases: SeatLeases = field(default_factory=SeatLeases)
    # prompt projection (I7: `projected_seqs` are exactly the event seqs this turn's prompt carries)
    proj: Dict[str, Any] = field(default_factory=dict)
    projected_seqs: List[int] = field(default_factory=list)
    queued_notes: List[Dict[str, Any]] = field(default_factory=list)
    ap_instruction: str = ""
    caps: Any = None
    native_slash: bool = False  # the seat's CLI expands the slash command natively
    isolated_command: bool = False  # the prompt carries the command only, no room history
    guidance_block: str = ""
    session: Dict[str, Any] = field(default_factory=dict)
    thread_id: str = ""
    # provider stream
    finished: threading.Event = field(default_factory=threading.Event)
    instance: Any = None  # the instance the provider turn was bound to (`Instance` or `Unavailable`)
    context_delivered: bool = False
    mutating_sent: bool = False
    mutating_method: str = ""
    writer_conflict: bool = False
    status_ts: float = 0.0
    status_text: str = ""
    # the driver's classification of the error the provider turn raised (`TurnCallbacks.on_failure`)
    provider_failure: Optional[Tuple[BaseException, ProviderFailure]] = None
    trace: AttemptTrace = field(default_factory=AttemptTrace)
    provider_attempts: int = 0  # Includes retries and a replacement session after a writer conflict.
    # accounting and outcome
    total_tokens: int = 0
    cost_usd: float = 0.0
    result: Optional[Dict[str, Any]] = None

    @property
    def ephemeral(self) -> bool:
        return self.observation or self.sidecar or self.btw_fork


@dataclass
class TurnUsage:
    """Normalized usage of a completed turn; `telemetry` is the one dict persisted and emitted."""

    raw: Dict[str, Any]
    input_tokens: int
    total_tokens: int
    cost_raw: Any
    cost_usd: float
    telemetry: Dict[str, Any]

    @property
    def reported(self) -> bool:
        return bool(self.total_tokens or self.cost_raw is not None or self.raw)


@dataclass
class SeatError:
    """A failed seat turn, classified (`classify_seat_error`); the goal journal may harden it."""

    status: str  # cancelled | interrupted | error
    message: str  # redacted
    outcome_unknown: bool
    usage_limit: bool  # a clean provider usage/rate-limit end (`ProviderFailure.cls == "usage_limit"`)
    failure: Optional[ProviderFailure]  # None for a cancellation or interruption
    partial_text: str = ""
    partial_thinking: str = ""
    thread_id: str = ""
    usage: Any = None

    def mark_outcome_unknown(self) -> None:
        """Harden to an uncertain outcome: no clean usage-limit end, and the failure class says so (the Autopilot
        reads `failure_class` from the seat result, so an uncertain end must never read as a usage limit)."""
        self.outcome_unknown = True
        self.usage_limit = False
        if self.failure is not None and self.failure.cls != "outcome_unknown":
            self.failure = replace(self.failure, cls="outcome_unknown", retryable=False, reset_at=None)


# --------------------------------------------------------------------------- pure decisions


def classify_seat_error(exc: BaseException, *, confirmed_resume: bool, stop_requested: Callable[[], bool],
                        failure: Optional[ProviderFailure] = None, locale: Optional[str] = None) -> SeatError:
    """Classify a failed seat turn. `stop_requested` is consulted only for a confirmed cancellation.

    `failure`: the driver's classification of `exc` (its `TurnTerminal`), which may use structured provider data
    (e.g. Codex `codexErrorInfo`, a reset time); without it the failure is derived from `exc`. A usage limit is a
    clean end only for a provider's own error (`TurnExecutionError`) with a known outcome. `locale` renders a
    catalog error (`i18n.keyed_error`) in the run's language.
    """
    message = redact_text(error_text(exc, locale))
    raw_term = str(getattr(exc, "terminal_status", "") or "").strip().lower()
    unknown = bool(getattr(exc, "outcome_unknown", False) or (
        confirmed_resume and isinstance(exc, StaleInteractionError)))
    classified: Optional[ProviderFailure] = None  # None for a cancellation or interruption
    if isinstance(exc, TurnCancelledError) or raw_term in ("cancelled", "interrupted"):
        confirmed = not isinstance(exc, TimeoutError) and not unknown
        status = "cancelled" if confirmed and stop_requested() else "interrupted"
    else:
        status = "error"
        classified = failure if failure is not None else classify_failure(exc)
    return SeatError(
        status=status, message=message, outcome_unknown=unknown,
        usage_limit=bool(isinstance(exc, TurnExecutionError) and classified is not None and not unknown
                         and classified.cls == "usage_limit"),
        failure=classified,
        partial_text=str(getattr(exc, "partial_text", "") or "").strip(),
        partial_thinking=str(getattr(exc, "partial_thinking", "") or "").strip(),
        thread_id=str(getattr(exc, "thread_id", "") or "").strip(),
        usage=getattr(exc, "usage", None),
    )


def attempt_facts(exc: BaseException, *, context_delivered: bool, mutating_sent: bool, trace: AttemptTrace,
                  cancelled: bool) -> AttemptFacts:
    """The retry-relevant facts of a failed provider attempt (`providers.retry.AttemptFacts`).

    Delivered: the provider confirmed the prompt, streamed output (also as the error's partial text), or bound a
    new native session. Side effects: a journaled mutating send, tool activity, a runtime request, or an
    uncertain outcome. Cancelled: a Stop reached the seat or the attempt ended as a cancellation.
    """
    return AttemptFacts(
        prompt_delivered=bool(context_delivered or trace.streamed or trace.new_session
                              or getattr(exc, "partial_text", "") or getattr(exc, "partial_thinking", "")),
        side_effects=bool(mutating_sent or trace.tool_activity or trace.runtime_request
                          or getattr(exc, "outcome_unknown", False)),
        cancelled=bool(cancelled or isinstance(exc, TurnCancelledError)),
    )


def delivered_seqs(projected_seqs: Sequence[int], question_ev: Optional[Dict[str, Any]],
                   prompt_delivered: bool) -> List[int]:
    """I7: the room event seqs a completed turn delivered to its seat: its projected events, or, when the
    provider reports the prompt as not delivered, only the opening question."""
    if prompt_delivered:
        return [int(s) for s in projected_seqs]
    return [int(question_ev["seq"])] if question_ev else []


def native_compaction(parsed_slash: Any, provider: str, instance: Any) -> bool:
    """Only a native compaction rebases usage; a prompt-template `/compact` is a model turn."""
    return bool(parsed_slash and parsed_slash.name == "compact" and isinstance(instance, Instance)
                and seat_execution_kind("compact", provider, instance.capabilities) == "native")


def goal_outcome(out: Dict[str, Any], *, native: bool, has_reply: bool) -> Tuple[str, bool]:
    """Return ledger status and whether an ended contribution awaits a user's verdict."""
    if out.get("goal_cleared"):
        return "cancelled", False
    state = out.get("goal_state") if isinstance(out.get("goal_state"), dict) else {}
    status = map_codex_goal_status(str(state.get("status") or ""))
    if status and status != "active":
        return status, False
    if native or not has_reply or out.get("incomplete"):
        return "", False  # an unobserved native operation needs recovery
    return "blocked", True


def _thread_counts(sample: Dict[str, Any]) -> Optional[Dict[str, int]]:
    """Read a coherent cumulative breakdown. 'last' describes just the latest context."""
    total = sample.get("total")
    if sample.get("token_scope") != "thread" or not isinstance(total, dict):
        return None
    counts = {"input_tokens": total.get("inputTokens"), "output_tokens": total.get("outputTokens")}
    if "cachedInputTokens" in total:
        counts["cache_read_tokens"] = total["cachedInputTokens"]
    if any(type(n) is not int or n < 0 for n in counts.values()):
        return None
    # Cache hits are part of input, reasoning is already included in output.
    if counts.get("cache_read_tokens", 0) > counts["input_tokens"]:
        return None
    if counts["input_tokens"] + counts["output_tokens"] != sample["total_tokens"]:
        return None
    return counts


def normalize_counters(raw: Dict[str, Any], previous: Dict[str, Any], same_session: bool,
                       cost: Any) -> Tuple[Dict[str, Any], Optional[float]]:
    """Convert cumulative samples to deltas within one confirmed session only."""
    sample = dict(raw)
    try:
        amount = float(cost) if cost is not None else None
    except (TypeError, ValueError, OverflowError):
        amount = None
    if amount is not None and (not math.isfinite(amount) or amount < 0):
        amount = None
    if sample.get("cost_scope") == "session":
        prior = previous.get("session_cost_usd") if same_session else 0
        sample.pop("cost_usd", None)
        if amount is not None:
            sample["session_cost_usd"] = amount
        if amount is None or not isinstance(prior, (float, int)) or amount < prior:
            sample["cost_uncertain"] = True
            amount = None
        else:
            amount = round(amount - prior, 8)
    if sample.get("token_scope") == "thread":
        total = sample.get("total_tokens")
        prior = previous.get("total_tokens") if same_session else 0
        sample.pop("turn_usage", None)
        if type(total) is int and type(prior) is int and total >= prior >= 0:
            sample["turn_tokens"] = total - prior
            current = _thread_counts(sample)
            baseline = _thread_counts(previous) if same_session else dict.fromkeys(current or {}, 0)
            if current and baseline:
                delta = {k: n - baseline[k] for k, n in current.items() if k in baseline}
                if min(delta.values()) >= 0 and delta.get("cache_read_tokens", 0) <= delta["input_tokens"]:
                    sample["turn_usage"] = delta
        else:
            sample["turn_tokens"] = None
    return sample, amount


def usage_to_persist(prev_usage: Any, usage: TurnUsage, *, native_compact: bool, reply_seq: int,
                     active_context_compaction: bool) -> Optional[Dict[str, Any]]:
    """The seat session's `last_usage` after a completed turn (None: keep it). A native compaction writes the
    compaction baseline; otherwise the baseline is preserved. Adds `last_turn_input_tokens` to `telemetry`
    for active-compaction seats that report no context window."""
    if native_compact:
        return with_compact_baseline(prev_usage, usage.telemetry if usage.reported else None, seq=reply_seq)
    if not usage.reported:
        return None
    if active_context_compaction and not usage.telemetry.get("modelContextWindow") and usage.input_tokens > 0:
        prev_u = prev_usage if isinstance(prev_usage, dict) else {}
        prev_in = int(prev_u.get("input_tokens") or prev_u.get("inputTokens") or 0)
        delta_in = (usage.input_tokens - prev_in) if (prev_in > 0 and usage.input_tokens > prev_in) else usage.input_tokens
        if delta_in > 0:
            usage.telemetry["last_turn_input_tokens"] = delta_in
    return preserve_compact_baseline(prev_usage, usage.telemetry)


def dispatch_policy_current(host: Any, w: Any, handle: str) -> bool:
    """The seat's access policy (wave `w`: a `turns.waves.WaveContext`) still has its dispatch fingerprint."""
    if w.group_chat:
        live = host.log.get_room(w.room_id)
        if not live or (w.ap_round > 1 and w.ap_session is not None and (
                w.ap_session.cancel_ev.is_set() or w.ap_session.superseded_ev.is_set())):
            return False
        current_cfg = next((c for c in live["seat_configs"] if c["handle"] == handle), None)
        if current_cfg not in w.targets or live.get("mcp_profile") != w.room.get("mcp_profile"):
            return False
        current = host.scopes.compute_seat_policy_hash(w.room_id, handle, room=live)
    else:
        current = host.scopes.compute_seat_policy_hash(w.room_id, handle)
    return bool(current) and current == w.dispatch_policy_hashes.get(handle)


def seat_turn_facts(
    caps: Any,
    cfg: Dict[str, Any],
    room: Dict[str, Any],
    seat_goal: Optional[Dict[str, Any]],
    *,
    slash_payload: Any,
    command_entry: Optional[Dict[str, Any]],
    parsed_slash: Any,
    scheduled_limits: Optional[Dict[str, Any]],
    workflow_usd: Optional[float],
    workflow_schema: Any,
    workflow_prompt: Optional[str],
    access_mode: str,
    fork_pending: bool,
    btw_sidecar: bool,
    btw_fork: bool,
    native_slash: bool,
    on_mutating_send: Any,
    on_goal_event: Any,
) -> Dict[str, Any]:
    """Provider-neutral facts of one seat turn; the seat's driver derives its turn extras from them."""
    seat_goal_id = seat_goal["goal_id"] if seat_goal else ""
    eff_slash = None
    if caps.slash_payload:
        eff_slash = dict(slash_payload) if isinstance(slash_payload, dict) else None
        if command_entry and command_entry["origin"] == NATIVE_SKILL_SOURCE[0] and command_entry.get("path"):
            eff_slash.update(skill_name=command_entry["wire_name"], skill_path=command_entry["path"])
        if seat_goal_id and parsed_slash and parsed_slash.action == "resume" and seat_goal is not None:
            eff_slash = {"name": "goal", "action": "resume", "subcommand": "resume", "arg": seat_goal["objective"]}
    budget_tokens: Optional[int] = None
    if seat_goal is not None and seat_goal.get("budget_tokens") is not None:
        budget_tokens = max(1, int(seat_goal["budget_tokens"]) - int(seat_goal.get("used_tokens") or 0))
    rem_budget_usd: Optional[float] = None
    if seat_goal is not None and seat_goal.get("budget_usd") is not None:
        rem_budget_usd = max(0.01, float(seat_goal["budget_usd"]) - float(seat_goal.get("used_usd") or 0.0))
    if scheduled_limits and "usd" in scheduled_limits:
        # The CLI accepts four decimals. Round down to honor the requested cap.
        sched_usd = int(scheduled_limits["usd"] * 10000) / 10000
        rem_budget_usd = min(rem_budget_usd or sched_usd, sched_usd)
    is_session_command = bool(command_entry and command_entry["origin"] == SESSION_COMMAND_SOURCE[0])
    return {
        "slash": eff_slash,
        "output_schema": workflow_schema,
        "goal_mode": bool(seat_goal_id),
        "budget_tokens": budget_tokens,
        "goal_token_budget": seat_goal.get("budget_tokens") if seat_goal else None,
        "on_goal_event": on_goal_event,
        "on_mutating_send": on_mutating_send,
        "max_budget_usd": min(rem_budget_usd or workflow_usd, workflow_usd) if workflow_usd else rem_budget_usd,
        "fork_pending": fork_pending,
        "add_dirs": None if room.get("worktree_enabled") else list(room.get("extra_dirs") or []) or None,
        "seat": cfg,
        "session_command": command_entry["wire_name"] if is_session_command and command_entry else "",
        "sidecar": btw_sidecar,
        "btw_fork": btw_fork,
        "native_slash": native_slash,
        "agent": command_entry.get("agent") if command_entry and command_entry.get("agent") else "",
        # Warm follow-up processes only for plain chat turns with unrestricted access.
        "warm": bool(not parsed_slash and not seat_goal_id and workflow_prompt is None
                     and access_mode in ("turbo", "full-access", "danger-full-access")),
    }


# --------------------------------------------------------------------------- the seat turn


class SeatTurn:
    """One seat turn of wave `w` (a `turns.waves.WaveContext`, untyped here: `waves` imports this module) on seat
    `cfg`; `host` is the `TurnService` (log, ledger, effects, run registry and its service ports).

    `run()` executes every phase and returns the seat's result, which is also appended to `w.results`.
    """

    # Clocks and jitter source of the retry policy (plan 5D); tests replace them on the instance.
    wall_clock: Callable[[], float] = staticmethod(time.time)  # the clock of `ProviderFailure.reset_at`
    mono_clock: Callable[[], float] = staticmethod(time.monotonic)  # the clock of the backoff wait
    jitter_source: Callable[[], float] = staticmethod(random.random)

    def __init__(self, host: Any, w: Any, cfg: Dict[str, Any], request: SeatTurnRequest) -> None:
        self.host = host
        self.w = w
        self.cfg = cfg
        self.req = request
        self.st: SeatTurnState
        self._live_receipt = getattr(w, "live_receipts", {}).get(cfg["handle"])
        self._live_signal = None if self._live_receipt else getattr(w, "live_signal", None)
        self._live_scanner: Optional[LiveSignalScanner] = None
        self._resolved = False  # grant or withdrawal, guarded by the run serial lock

    def run(self) -> Optional[Dict[str, Any]]:
        """Synchronous workflow step. Only the workflow driver waits for its turn in-line."""
        if not self.prepare_seat():
            return self.st.result
        if self.st.sidecar or self.st.lock_acquired:
            return self._run_ready()
        lock = self.st.seat_lock
        ticket = self.st.ticket
        try:
            while not lock.wait_turn(ticket, 0.2):
                if self.cancelled():
                    self._cancel_waiter()
                    return self.st.result
        finally:
            lock.withdraw(ticket)
        self.st.lock_acquired = True
        return self._run_ready()

    def submit(self, done: Callable[[concurrent.futures.Future], None]) -> None:
        """Admit a wave seat before submitting work. A parked seat consumes no pool thread."""
        try:
            ready = self.prepare_seat()
        except Exception as exc:
            logger.debug("seat admission failed", exc_info=True)
            self._complete_inline(done, exc)
            return
        if not ready:
            self._complete_inline(done)
        elif self.st.sidecar or self.st.lock_acquired:
            if self.cancelled():
                self._unlock()
                self._cancel_waiter()
                self._complete_inline(done)
            else:
                self._submit_ready(done, queued=False)
        else:
            self._park(done)

    def _complete_inline(self, done: Callable[[concurrent.futures.Future], None],
                         error: Optional[BaseException] = None) -> None:
        future: concurrent.futures.Future = concurrent.futures.Future()
        if error is not None:
            future.set_exception(error)
        else:
            future.set_result(self.st.result)
        future.add_done_callback(done)

    def _park(self, done: Callable[[concurrent.futures.Future], None]) -> None:
        st, w = self.st, self.w
        lock = st.seat_lock
        ticket = st.ticket
        withdraw = functools.partial(lock.withdraw, ticket)
        # Publish both callbacks together. A Stop racing registration is observed by the recheck.
        lock.when_ready(ticket, functools.partial(self._resume, done))
        with w.serial_lock:
            if self._resolved:
                return
            w.inflight.waiting[st.handle] = withdraw
        if self.cancelled():
            withdraw()

    def _resume(self, done: Callable[[concurrent.futures.Future], None], granted: bool) -> None:
        with self.w.serial_lock:
            self._resolved = True
            self.w.inflight.waiting.pop(self.st.handle, None)
        self.st.lock_acquired = granted
        try:
            if granted and not self.cancelled():
                self._submit_ready(done, queued=True)
                return
            self._unlock()
            self._cancel_waiter()
        except Exception as exc:
            logger.debug("seat admission failed", exc_info=True)
            self._complete_inline(done, exc)
            return
        self._complete_inline(done)

    def _submit_ready(self, done: Callable[[concurrent.futures.Future], None], *, queued: bool) -> None:
        try:
            future = self.host.executors.seat.submit(self._run_ready, queued)
        except BaseException:
            self._unlock()
            raise
        future.add_done_callback(self._release_dropped)
        future.add_done_callback(done)

    def _release_dropped(self, future: concurrent.futures.Future) -> None:
        if future.cancelled():
            self._unlock()

    def _run_ready(self, queued: bool = False) -> Optional[Dict[str, Any]]:
        try:
            if queued and self._coalesce_queued():
                self._unlock()
                return self.st.result
            self._enter()
        except BaseException:
            self._unlock()
            raise
        try:
            if self.prepare_turn():
                self.finalize(self.execute())
        except (TimeoutError, TurnCancelledError, Exception) as exc:
            logger.debug("seat turn failed", exc_info=True)
            self.fail(exc)
        finally:
            self.release()
        return self.st.result

    # ------------------------------------------------------------------ shared helpers

    def cancelled(self) -> bool:
        return self.w.seat_cancelled(self.st.handle)

    def _stop_requested(self) -> bool:
        w, handle = self.w, self.st.handle
        return any(
            directive["room_id"] == w.room_id and (directive["cancel_all"] or handle in directive["cancel_seats"])
            for directive in self.host.log.cancel_requested_runs([w.run_id])
        )

    def _record(self, result: Dict[str, Any]) -> None:
        with self.w.res_lock:
            self.w.results.append(result)
        self.st.result = result

    def _finish_unstarted(self, cancelled: bool) -> None:
        st = self.st
        if st.attempt_id:
            self.host.ledger.finish_unstarted_attempt(
                st.attempt_id, run_id=self.w.run_id, cancelled=cancelled,
                resume=bool(self.req.parsed_slash and self.req.parsed_slash.action == "resume"),
            )
            st.attempt_id = ""

    def _end_unstarted(self, status: str, err_text: str, patch: Dict[str, Any]) -> None:
        self.host.log.coalescer.update_seat(self.w.run_id, self.st.handle, patch)
        self._record({"handle": self.st.handle, "ok": False, "status": status, "error": err_text, "text": ""})

    def _assert_fences(self, conn: Any = None) -> None:
        if self.st.sidecar:
            return
        lz = self.st.leases
        fences = (lz.seat_fence, lz.writer_fence, lz.session_fence)
        if conn is None:
            self.host.ledger.assert_fences(fences)
        else:
            for fence in fences:
                self.host.ledger._assert_fence_locked(conn, fence)

    def _policy_record(self) -> Dict[str, Any]:
        st, pol = self.st, self.st.policy
        return {
            "access_mode": st.effective_access_mode,
            "configured_access_mode": st.access_mode,
            "effective_access_mode": st.effective_access_mode,
            "policy_enforceable": bool(pol.get("enforceable")),
            "blocks_file_writes": bool(pol.get("blocks_file_writes")),
            "blocks_shell": bool(pol.get("blocks_shell")),
            "blocks_mcp_mutations": bool(pol.get("blocks_mcp_mutations")),
            "enforcement": str(pol.get("enforcement") or ""),
        }

    # ------------------------------------------------------------------ phase 1: prepare

    def prepare_seat(self) -> bool:
        """Access policy and `/btw` variants, then the seat lock (or the queue wait). False: the turn ended."""
        self.st = st = self._resolve()
        w = self.w
        if st.policy.get("blocked"):
            with w.serial_lock:
                w.unstarted_seats.discard(st.handle)
                w.pending_guidance.pop(st.handle, None)
            self._finish_unstarted(False)
            block_msg = t("policy.mode_blocked", w.run_locale, seat=f"@{st.handle}",
                          mode=st.policy.get("configured_access_mode") or st.access_mode,
                          reason=st.policy.get("reason") or st.effective_access_mode)
            self.host.log.coalescer.update_seat(w.run_id, st.handle, {
                "status": "error", "error": block_msg, "activity": "", "configured_access_mode": st.access_mode,
                "effective_access_mode": st.effective_access_mode, "duration_ms": 0})
            self._record({"handle": st.handle, "ok": False, "status": "error", "error": block_msg, "text": ""})
            return False
        st.seat_lock = self.host.seat_locks.get(w.room_id, st.handle)
        self._try_seat_lock()
        return True

    def _resolve(self) -> SeatTurnState:
        w, cfg, req, host = self.w, self.cfg, self.req, self.host
        handle = cfg["handle"]
        effort = cfg.get("effort") or None
        seat_ws, access_mode = w.seat_scopes[handle]
        policy = w.target_policies.get(handle) or host.instances.seat_access_policy(cfg, access_mode, locale=w.run_locale)
        effective = str(policy.get("effective_access_mode") or access_mode)
        if req.verifier:
            access_mode = "read-only"
            policy = host.instances.seat_access_policy(cfg, access_mode, locale=w.run_locale)
            effective = policy["effective_access_mode"]
        elif w.is_btw_slash:
            # Cap `/btw` thinking effort to `medium` (fast side answers without mutating room config)
            # and enforce read-only on every provider where read-only is supported.
            effort, wants_read_only = plan_btw_access(effort, access_mode)
            if wants_read_only:
                ro_pol = host.instances.seat_access_policy(cfg, "read-only", locale=w.run_locale)
                if not ro_pol.get("blocked"):
                    access_mode, policy = "read-only", ro_pol
                    effective = str(ro_pol.get("effective_access_mode") or "read-only")
        goal = w.seat_goals.get(handle)
        attempt = w.seat_attempts.get(handle)
        timeout_s, idle_s = req.timeout_clamped, w.idle_clamped
        max_timeout: Optional[int] = (
            None if (req.workflow_prompt is not None or req.verifier or w.scheduled_limits) else w.turn_auto_max_timeout)
        if goal is not None and goal.get("budget_seconds") is not None:
            rem_secs = max(1, int(goal["budget_seconds"]) - int(goal.get("used_seconds") or 0))
            timeout_s = min(timeout_s, rem_secs)
            idle_s = timeout_s if idle_s <= 0 else min(idle_s, timeout_s)
            max_timeout = None
        return SeatTurnState(
            handle=handle, provider=cfg["provider"], model=cfg.get("model") or None, effort=effort,
            workspace=seat_ws, access_mode=access_mode, policy=policy, effective_access_mode=effective,
            run_key=f"{w.room_id}:{handle}", goal=goal, goal_id=goal["goal_id"] if goal else "",
            attempt_id=attempt["attempt_id"] if attempt else "", before_anchor=w.seat_before_anchors.get(handle),
            timeout_s=timeout_s, idle_s=idle_s, max_timeout_s=max_timeout,
            progress_timeout=max_timeout is not None and (max_timeout == 0 or max_timeout > timeout_s),
            cancel_ev=w.seat_cancel_evs.get(handle) or w.cancel_ev, observation=bool(w.work_check_id),
        )

    def _try_seat_lock(self) -> None:
        # Serialize concurrent turns per seat so a running session is NEVER corrupted or raced by a second
        # `--resume` process. Exception: a `/btw` to a busy seat runs at once as a stateless read-only sidecar,
        # but only where the provider *enforces* read-only (fail closed); otherwise it queues like any writer.
        st, w = self.st, self.w
        can_bypass = btw_sidecar_allowed(
            lock_acquired=False, is_btw=w.is_btw_slash,
            read_only_enforced=bool(st.policy.get("blocks_file_writes")), has_goal=bool(st.goal_id),
            workflow_turn=self.req.workflow_prompt is not None)
        # Some read-only transports cannot fork a session at all. On those seats an idle /btw
        # must use the same independent process as a busy /btw, even before the first normal turn.
        if can_bypass and registry.requires_stateless_sidecar(self.host.instances.seat_instance(self.cfg)):
            st.sidecar = True
        else:
            st.lock_acquired, st.ticket = st.seat_lock.admit(w.queue_order, queue_if_busy=not can_bypass)
            st.sidecar = can_bypass and not st.lock_acquired
        if st.sidecar:
            st.run_key = f"{w.room_id}:{st.handle}:btw:{w.run_id}"
        elif not st.lock_acquired:
            try:
                self.host.log.coalescer.update_seat(w.run_id, st.handle, {
                    "status": "queued", "activity": t("status.queued_waiting", w.run_locale),
                    "queued_note_mode": "" if w.is_workflow_run else "inline"})
            except BaseException:
                st.seat_lock.withdraw(st.ticket)
                raise

    def _cancel_waiter(self) -> None:
        st, w = self.st, self.w
        with w.serial_lock:
            w.unstarted_seats.discard(st.handle)
            w.pending_guidance.pop(st.handle, None)
        stopped = self._stop_requested()
        status = "cancelled" if stopped else "interrupted"
        self._finish_unstarted(stopped)
        err_text = t("error.cancelled_queued", w.run_locale)
        self._end_unstarted(status, err_text, {
            "status": status, "error": err_text, "activity": "", "queued_note_mode": "", "duration_ms": 0})

    def _unlock(self) -> None:
        if self.st.lock_acquired:
            self.st.lock_acquired = False
            self.st.seat_lock.release()

    def _coalesce_queued(self) -> bool:
        """A queued plain chat turn whose input an earlier turn of the seat already delivered and answered ends
        `completed` without a provider turn, pointing to that answer (called once the seat lock is granted).

        Several messages queued behind a long turn are thereby answered by ONE provider turn (the oldest queued
        run, which projects every pending event); the others close here, and their runs and Autopilot sessions
        settle as usual. False: run the turn (also when anything is uncertain).
        """
        st, w, req = self.st, self.w, self.req
        if self.cancelled() or not queued_turn_coalescible(
                mode=w.mode, has_question=bool(w.question_ev), is_btw=w.is_btw_slash,
                workflow_turn=bool(w.is_workflow_run or req.workflow_prompt is not None), verifier=req.verifier,
                has_goal=bool(st.goal_id or st.attempt_id), slash=bool(req.parsed_slash or w.command_entry),
                attachments=bool(w.attachment_inputs), scheduled=bool(w.scheduled_limits),
                autopilot_continuation=bool(w.ap_round > 1 or w.ap_prompt_override)):
            return False
        with w.serial_lock:
            waiting_notes = list(w.pending_guidance.get(st.handle) or ())
        notes = list(req.queued_notes or ()) + waiting_notes
        required = [int(w.question_ev["seq"])]
        for item in notes:
            pub_ev = item.get("published")
            if pub_ev is not None:
                pub_ev.wait(timeout=2.0)
            if not item.get("failed"):
                required.append(int(item.get("seq") or 0))
        try:
            replies = self.host.log.seat_replies_after(w.room_id, st.handle, required[0])
        except Exception:
            logger.warning("could not read the replies of @%s; running its queued turn", st.handle, exc_info=True)
            return False
        answer = coalescing_reply(required, replies)
        if answer is None:
            return False
        with w.serial_lock:
            if len(w.pending_guidance.get(st.handle) or ()) != len(waiting_notes):
                return False  # a note arrived while this was decided: the turn delivers it
            w.unstarted_seats.discard(st.handle)
            w.pending_guidance.pop(st.handle, None)
        self._end_coalesced(dict(answer))
        return True

    def _end_coalesced(self, answer: Dict[str, Any]) -> None:
        st, w, host = self.st, self.w, self.host
        meta = answer.get("metadata") if isinstance(answer.get("metadata"), dict) else {}
        answer_run = str(meta.get("run_id") or "")
        incomplete = meta.get("incomplete") is True
        text = str(answer.get("content") or "")
        try:
            host.log.append_event(
                w.room_id, author_seat="user", kind="system_note", round_id=w.round_id, target_seats=[st.handle],
                content=t("seat.queued_incomplete" if incomplete else "seat.queued_coalesced", w.run_locale,
                          seat=f"@{st.handle}", run=answer_run or "-"),
                metadata={"coalesced_turn": True, "seat_handle": st.handle, "run_id": w.run_id,
                          **({"incomplete": True} if incomplete else {}),
                          "answered_by_run_id": answer_run, "answer_event_id": str(answer.get("event_id") or "")})
        except Exception:
            logger.warning("could not record the coalesced-turn note of @%s", st.handle, exc_info=True)
        host.log.coalescer.update_seat(w.run_id, st.handle, {
            "status": "completed", "activity": "", "queued_note_mode": "", "partial_text": "", "duration_ms": 0,
            "event_id": str(answer.get("event_id") or ""), "coalesced_into": answer_run})
        self._record({
            "handle": st.handle,
            "ok": True,
            "status": "completed",
            "text": text,
            "event": answer,
            "coalesced_into": answer_run,
            **({"signal": parse_seat_signal(text, handle=st.handle, enabled_handles=w.all_enabled_handles,
                                            mode=w.mode, ok=True)} if w.autopilot_active and not w.group_chat else {}),
        })

    def _enter(self) -> None:
        """Register the running seat and create its lane claim (before the turn's `try`)."""
        st, w, host = self.st, self.w, self.host
        st.started = time.monotonic()
        st.claim = host.effects.seat_turn(w.room_id, st.handle, w.run_id, sidecar=st.sidecar, locale=w.run_locale)
        with host.runs.lock:
            host.runs.active_seats[st.run_key] = {
                "provider": st.provider,
                "instance": host.instances.seat_instance_id(self.cfg),
                "run_id": w.run_id,
                "room_id": w.room_id,
                "seat_handle": st.handle,
                "control_lock": st.control_lock,
                "is_writer": bool(not st.policy.get("blocks_file_writes") and not w.is_btw_slash and not st.sidecar),
            }

    def prepare_turn(self) -> bool:
        """Claim and leases, writer fence, heartbeat, prompt projection, goal start. False: the turn ended."""
        if not self._claim_lease():
            return False
        if not self.st.sidecar:
            self._take_writer_fence()
        self.st.leases.hb_slot_id = f"{self.w.run_id}:{self.st.handle}:{uuid.uuid4().hex[:6]}"
        self.host.heartbeat.register(self.st.leases.hb_slot_id, self._heartbeat_fences)
        self._project_prompt()
        if self.cancelled():
            raise TurnCancelledError(t("error.cancelled_stop", self.w.run_locale))
        self._start_goal_attempt()
        self.host.log.coalescer.update_seat(self.w.run_id, self.st.handle, {
            "status": "running", "partial_text": "", "partial_thinking": "", "activity": "", "queued_note_mode": "",
            "event_id": ""})
        return True

    def _heartbeat_fences(self) -> List[Any]:
        return self.st.leases.heartbeat_fences(self.host.owner_id)

    def _claim_lease(self) -> bool:
        st, w, host = self.st, self.w, self.host
        refusal = ""
        if not self.cancelled():
            # The lane's `seat.turn.start` effect is claimed in the transaction that acquires the stage-1
            # cross-process fencing lease (`seat:<room>:<seat>`), so both commit or neither (Anhang C.2/C.6);
            # a `/btw` sidecar takes no seat lease and claims on its own.
            # I6: Never blindly reclaim an expired lease; require verified dead PID + no open attempt!
            s_key = seat_lease_key(w.room_id, st.handle)
            can_reclaim_seat = (
                (lambda _cur, k=s_key: host.goals.can_safely_reclaim_expired_lease(k)) if not st.goal_id else False)
            try:
                st.leases.seat_lease = st.claim.claim(None if st.sidecar else lambda guard: host.ledger.acquire_seat_lease(
                    room_id=w.room_id, seat_handle=st.handle, owner_id=host.owner_id, owner_pid=os.getpid(),
                    ttl_seconds=45.0, run_id=w.run_id, attempt_id=st.attempt_id,
                    reclaim_expired=can_reclaim_seat, guard=guard))
            except RoomDeletionRejected as refused:
                refusal = str(refused)
            except (LeaseConflictError, LeaseExpiredNeedsRecoveryError):  # incl. `EffectBusy`
                self._finish_unstarted(False)
                raise
        if refusal or self.cancelled():
            stopped = bool(refusal) or self._stop_requested()
            status = "cancelled" if stopped else "interrupted"
            self._finish_unstarted(stopped)
            err_text = refusal or t("error.cancelled_stop", w.run_locale)
            self._end_unstarted(status, err_text, {"status": status, "error": err_text, "activity": "",
                                                   "duration_ms": 0})
            return False
        if not st.sidecar:
            st.leases.seat_fence = SeatLeases.fence_of(st.leases.seat_lease, host.owner_id)
        return True

    def _take_writer_fence(self) -> None:
        # `/btw` on a seat whose read-only mode is NOT enforceable is a potential writer and therefore takes
        # the workspace writer fence like any other turn.
        st, w, host = self.st, self.w, self.host
        if st.policy.get("blocks_file_writes"):
            return
        cwd = st.workspace or os.getcwd()
        root = str(detect_git_root(cwd) or Path(cwd).resolve())
        writer_key = "workspace:" + hashlib.sha256(os.fsencode(root)).hexdigest()
        if w.group_chat and w.parallel_shared_writers:
            # Share only within this wave. Each active writer heartbeats and checks the same fence.
            with w.group_writer_lock:
                fence = next((f for f in w.group_writer_fences.values() if f[0] == writer_key), None)
                if fence is None:
                    fence = self._acquire_writer_fence(writer_key)
                else:
                    host.ledger.assert_fences([fence])
                st.leases.writer_fence = w.group_writer_fences[st.handle] = fence
            return
        with host.runs.lock:
            sibling_peer_active = any(
                info.get("room_id") == w.room_id and info.get("seat_handle") != st.handle and bool(info.get("is_writer"))
                for info in host.runs.active_seats.values()
            )
        rolling_multi_seat_ap = bool(w.ap_session is not None and w.ap_session.rolling_multi_writer)
        share_workspace_with_room_peers = w.parallel_shared_writers or (
            (sibling_peer_active or rolling_multi_seat_ap)
            and not w.serial_chat
            and not (w.strict_serial and w.mode == "chat")
            and not w.is_goal_slash
            and not w.workflow_id
            and w.mode in ("chat", "discuss")
            and not w.room.get("worktree_enabled")
            and host.ledger.get_lease(writer_key) is None
        )
        if share_workspace_with_room_peers:
            # Peers in the same parallel chat/discuss run share the workspace, but still respect an active
            # exclusive fence or an unrecovered expired fence.
            self._check_shared_workspace(writer_key, root)
            return
        st.leases.writer_fence = self._acquire_writer_fence(writer_key)

    def _acquire_writer_fence(self, writer_key: str) -> Fence:
        st, w, host = self.st, self.w, self.host
        try:
            writer_lease = host.ledger.acquire_workspace_lease(
                writer_key, room_id=w.room_id, seat_handle=st.handle, owner_id=host.owner_id,
                owner_pid=os.getpid(), run_id=w.run_id, attempt_id=st.attempt_id,
                reclaim_expired=(lambda _cur, k=writer_key: host.goals.can_safely_reclaim_expired_lease(k)),
            )
        except (LeaseConflictError, LeaseExpiredNeedsRecoveryError):
            self._finish_unstarted(False)
            raise
        return (writer_key, host.owner_id, writer_lease["generation"])

    def _check_shared_workspace(self, writer_key: str, root: str) -> None:
        host = self.host
        active_ws_lease = host.ledger.get_lease(writer_key)
        if active_ws_lease is None or str(active_ws_lease.get("run_id") or "") == self.w.run_id:
            return
        ws_att_id = str(active_ws_lease.get("attempt_id") or "")
        ws_att = host.ledger.get_attempt(ws_att_id) if ws_att_id else None
        if ws_att is not None and str(ws_att.get("status") or "") == "outcome_unknown":
            self._finish_unstarted(False)
            raise LeaseExpiredNeedsRecoveryError(host.ledger.describe_expired_lease_recovery(writer_key, active_ws_lease))
        if float(active_ws_lease.get("expires_at") or 0) > time.time():
            self._finish_unstarted(False)
            raise keyed_error(LeaseConflictError, "lease.workspace_locked", workspace=repr(root))
        if not host.goals.can_safely_reclaim_expired_lease(writer_key):
            self._finish_unstarted(False)
            raise LeaseExpiredNeedsRecoveryError(host.ledger.describe_expired_lease_recovery(writer_key, active_ws_lease))

    def _build_projection(self, *, force_full_history: bool = False) -> Dict[str, Any]:
        st, w = self.st, self.w
        # The room points at the main checkout. Show the provider the same directory it runs in,
        # including on a cold retry, without changing the snapshot shared by parallel seats.
        room = w.room
        if room.get("worktree_enabled") and not room.get("primary_writer"):
            room = {**room, "workspace_path": st.workspace}
        return self.host.log.build_projection(
            w.room_id, target_seat=st.handle, mode=w.mode, current_round_id=w.round_id,
            prompt_override=w.ap_prompt_override, extra_instruction=st.ap_instruction,
            group_question_seq=w.ap_session.group_question_seq if w.group_chat and w.ap_session else 0,
            group_inputs=w.group_sources() + w.addressed.get(st.handle, ()), parallel_writers=w.effective_parallel,
            force_full_history=force_full_history, room=room)

    def _project_prompt(self) -> None:
        # Build the projection AFTER acquiring the seat lock so it sees the latest external_thread_id,
        # last_projected_seq and peer replies.
        st, w, host, req = self.st, self.w, self.host, self.req
        with w.serial_lock:
            w.unstarted_seats.discard(st.handle)
            extra_queued_notes = list(w.pending_guidance.pop(st.handle, ()))
        if st.observation:
            # Keep the normal seat lease. Project only the signed-off question. No history or native session.
            st.proj = {"text": w.prompt}
            st.caps = host.instances.seat_caps(self.cfg)
            return
        for q_item in list(req.queued_notes or ()) + extra_queued_notes:
            pub_ev = q_item.get("published")
            if pub_ev is not None:
                pub_ev.wait(timeout=2.0)
            if not q_item.get("failed"):
                st.queued_notes.append(q_item)
        st.ap_instruction = self._autopilot_instruction()
        st.proj = self._build_projection()
        st.caps = host.instances.seat_caps(self.cfg)
        slash = req.parsed_slash
        st.native_slash = bool(slash is not None and expands_natively(slash.name, st.provider, st.caps)
                               and slash.action in ("run", "start") and not slash.escaped)
        # I7 & I8: Track ONLY the exact event seqs actually sent in this turn's prompt!
        st.isolated_command = bool(
            st.native_slash
            or (st.caps is not None and st.caps.native_goal == "slash_prompt" and slash and slash.name == "goal")
            or (w.command_entry and w.command_entry["origin"] == SESSION_COMMAND_SOURCE[0]))
        if st.isolated_command:
            st.projected_seqs = [int(w.question_ev["seq"])] if w.question_ev else []
        else:
            st.projected_seqs = list(st.proj.get("projected_seqs") or [])
        if req.workflow_prompt is not None:
            st.projected_seqs = []
        st.guidance_block = self._apply_queued_notes(st.proj, st.projected_seqs)
        st.session = {} if st.sidecar else (
            st.proj.get("session") if isinstance(st.proj.get("session"), dict)
            else (host.log.get_seat_session(w.room_id, st.handle) or {}))
        st.thread_id = "" if st.sidecar else str(
            (st.goal or {}).get("external_thread_id") or st.session.get("external_thread_id") or "")
        st.btw_fork = btw_fork_allowed(is_btw=w.is_btw_slash, sidecar=st.sidecar, session_id=st.thread_id,
                                       can_fork=st.caps is not None and st.caps.fork_session)
        if st.sidecar:
            st.proj["text"] = self._sidecar_prompt()
            st.projected_seqs = []
        if st.goal and st.goal["checkpoint"].get("handover_interaction_id") and not st.goal.get("external_thread_id"):
            st.thread_id = ""

    def _autopilot_instruction(self) -> str:
        w, handle = self.w, self.st.handle
        if not w.autopilot_active:
            return ""
        if w.group_chat:
            return group_instruction(handle, w.all_enabled_handles)
        instruction = build_autopilot_instruction(
            w.effective_auto_mode,
            round_num=w.ap_round,
            max_rounds=w.ap_max_rounds,
            phase=w.mode,
            peer_handles=[h for h in w.all_enabled_handles if h != handle],
            in_flight_handles=[h for h in w.ap_in_flight if h != handle],
            late_result_handles=[
                *(h for h in w.ap_late_results if h != handle),
                # Post-settle continuations of peers delivered during this session.
                *self.host.autopilot.take_late_continuations(w.ap_session, handle),
            ],
        )
        if self._live_signal:
            instruction = (
                'A standalone [CONCILE_STATUS status=handoff to=@name reason="self-contained task"] '
                'can start a paid peer turn immediately. Send it as its own short message, once per real assignment. '
                'Never echo requests or wait for a reply.\n' + instruction)
        if self._live_receipt:
            instruction = (
                'Handle the live peer request in the chat within the existing user instructions and permissions. '
                'Report the result with status=done and no return address.\n' + instruction)
        return instruction

    def _apply_queued_notes(self, target_proj: Dict[str, Any], target_seqs: List[int]) -> str:
        """Inject queued user guidance added while the seat waited; returns the block an isolated command
        appends to its prompt. Never on `workflow_prompt` turns (I7)."""
        st = self.st
        if not st.queued_notes or self.req.workflow_prompt is not None:
            return ""
        proj_seq_set = set(target_seqs)
        missing_notes: List[Tuple[int, str]] = []
        for q_item in st.queued_notes:
            q_seq = int(q_item.get("seq") or 0)
            q_txt = redact_text(str(q_item.get("text") or "").strip())
            if not q_txt:
                continue
            if st.isolated_command or q_seq <= 0 or q_seq not in proj_seq_set:
                missing_notes.append((q_seq, q_txt))
        if not missing_notes:
            return ""
        guidance_lines = "\n".join(f"- {txt}" for _, txt in missing_notes)
        if st.isolated_command and st.native_slash and find_embedded_agy_slash(guidance_lines):
            return ""
        for q_seq, _ in missing_notes:
            if q_seq > 0 and q_seq not in proj_seq_set:
                target_seqs.append(q_seq)
                proj_seq_set.add(q_seq)
        if st.isolated_command:
            return f"\n\n[Additional user guidance]:\n{guidance_lines}"
        target_proj["text"] = f"{target_proj['text']}\n\n## Queued User Guidance (added before your turn)\n{guidance_lines}"
        return ""

    def _sidecar_prompt(self) -> str:
        """A compact room digest plus a live snapshot of the busy seat, so `/btw` answers without touching
        the active seat's lock or session."""
        w, host, handle = self.w, self.host, self.st.handle
        q_ev_id = str((w.question_ev or {}).get("event_id") or "")
        digest_lines: List[str] = []
        for rev in host.log.list_events(w.room_id, limit=200)[-14:]:
            if q_ev_id and str(rev.get("event_id") or "") == q_ev_id:
                continue
            meta = rev.get("metadata") or {}
            if meta.get("work_rejections") or meta.get("work_review"):
                continue
            author = str(rev.get("author_seat") or "user")
            txt_snip = redact_text(str(rev.get("content") or "").strip())
            if len(txt_snip) > 500:
                txt_snip = txt_snip[:500] + "…"
            if txt_snip:
                digest_lines.append(f"- [{author}]: {txt_snip}")
        live_bits: List[str] = []
        for ar in host.log.list_runs(w.room_id, limit=6, include_all_running=True):
            if str(ar.get("run_id") or "") == w.run_id:
                continue
            seat_map = ar.get("seat_states") if isinstance(ar.get("seat_states"), dict) else (
                ar.get("seats") if isinstance(ar.get("seats"), dict) else {})
            s_info = seat_map.get(handle) if isinstance(seat_map.get(handle), dict) else None
            if s_info and str(s_info.get("status") or "") in ("running", "streaming", "queued"):
                act_s = redact_text(str(s_info.get("activity") or "").strip())
                part_s = redact_text(str(s_info.get("partial_text") or "").strip())
                if len(part_s) > 1200:
                    part_s = "…" + part_s[-1200:]
                if act_s:
                    live_bits.append(f"Current activity: {act_s}")
                if part_s:
                    live_bits.append(f"Live partial output tail:\n{part_s}")
                break
        slash = self.req.parsed_slash
        q_body = redact_text(str((slash.arg if slash else "") or w.prompt or "").strip())
        parts_sc = [
            f"SIDE QUESTION (`/btw`, READ-ONLY, LIVE SIDECAR) for @{handle}. "
            "Answer the user's side question concisely and immediately using the live room context below "
            "(and read-only workspace inspection only if needed). Do NOT modify files, run shell commands, "
            "or interrupt the active task.",
        ]
        if live_bits:
            parts_sc.append("## Busy Seat Live Status\n" + "\n".join(live_bits))
        if digest_lines:
            parts_sc.append("## Recent Room Context\n" + "\n".join(digest_lines[-12:]))
        parts_sc.append("## User `/btw` Question\n" + q_body)
        return "\n\n".join(parts_sc)

    def _start_goal_attempt(self) -> None:
        st, w, ledger = self.st, self.w, self.host.ledger
        if not (st.goal_id and st.attempt_id):
            return
        if w.serial_chat and w.confirmed_resume_revision is None:
            st.before_anchor = capture_workspace_anchor(st.workspace)
            ledger.update_attempt(st.attempt_id, workspace_anchor_before=st.before_anchor, fence=st.leases.seat_fence)
        ledger.transition_goal(st.goal_id, status="active", fence=st.leases.seat_fence)
        ledger.update_attempt(st.attempt_id, status="running", external_thread_id=st.thread_id,
                              fence=st.leases.seat_fence)

    # ------------------------------------------------------------------ phase 2: execute

    def execute(self) -> Dict[str, Any]:
        """Bind the session, auto-compact, then stream the provider turn; returns the provider's result."""
        st, w, req = self.st, self.w, self.req
        if st.thread_id and not st.sidecar:
            self._bind_run_session(st.thread_id)
        if w.confirmed_resume_revision is not None and st.goal is not None:
            fresh = capture_workspace_anchor(st.workspace, prior_anchor=st.before_anchor)
            if fresh["anchor_hash"] != st.goal["checkpoint"]["workspace_anchor_hash"]:
                raise StaleInteractionError(t("goal.resume_workspace_drift", w.run_locale))
        with use_locale(w.run_locale):
            if (st.thread_id and not st.ephemeral and not st.goal_id and req.workflow_prompt is None
                    and not (req.parsed_slash and req.parsed_slash.name in _NO_AUTO_COMPACT_SLASH)):
                self.host.maybe_auto_compact_seat(
                    room=w.room, cfg=self.cfg, sess=st.session, ext_tid=st.thread_id, run_id=w.run_id,
                    run_key=st.run_key, seat_ws=st.workspace, access_mode=st.access_mode, timeout_s=st.timeout_s,
                    run_locale=w.run_locale, guard=self._assert_fences, on_status=self._on_status,
                    cancellation_requested=self.cancelled,
                )
            try:
                return self._invoke(st.proj["text"], st.thread_id or None)
            except SessionWriterConflict as conflict:
                st.writer_conflict = True
                return self._resume_verified_fork(conflict)
            except SessionResumeError:
                if (st.mutating_sent or st.goal_id or st.isolated_command or st.ephemeral
                        or st.session.get("transport") == ROOM_FORK_PENDING_TRANSPORT):
                    raise
                return self._retry_with_full_history()

    def _resume_verified_fork(self, conflict: SessionWriterConflict) -> Dict[str, Any]:
        """Only ordinary, undelivered chat can continue from a confirmed native snapshot once."""
        st, w, host = self.st, self.w, self.host
        facts = attempt_facts(conflict, context_delivered=st.context_delivered, mutating_sent=st.mutating_sent,
                              trace=st.trace, cancelled=self.cancelled())
        if (facts.prompt_delivered or facts.side_effects or facts.cancelled or st.goal_id or st.ephemeral
                or st.isolated_command or self.req.parsed_slash or self.req.workflow_prompt is not None
                or w.scheduled_limits is not None or w.mode != "chat" or st.observation
                or not st.thread_id or conflict.session_id != st.thread_id or not st.leases.session_fence
                or not dispatch_policy_current(host, w, st.handle)):
            raise conflict
        parent = st.thread_id
        turn = host.log.last_completed_turn(w.room_id, st.handle, parent)
        if not turn:
            raise conflict
        self._on_mutating_send("thread/fork")
        child = conflict.fork_completed(turn)
        self._assert_fences()
        if self.cancelled() or not dispatch_policy_current(host, w, st.handle):
            raise conflict
        self._release_session()
        self._bind_run_session(child)
        host.log.adopt_verified_fork(w.room_id, st.handle, parent, child,
                                     guard=self._assert_fences, locale=w.run_locale)
        st.thread_id = child
        st.session = dict(st.session, external_thread_id=child, parent_thread_id=parent)
        return self._invoke_once(st.proj["text"], child)

    def _release_session(self) -> None:
        st, host = self.st, self.host
        if st.leases.session_lease is not None:
            old_sess_fence = st.leases.session_fence
            st.leases.session_lease = None
            st.leases.session_fence = None
            if old_sess_fence is not None:
                host.ledger.release_lease(*old_sess_fence)

    def _retry_with_full_history(self) -> Dict[str, Any]:
        """Retry once with room history when the provider confirms that the thread is gone."""
        st, w, host = self.st, self.w, self.host
        self._release_session()
        host.log.clear_seat_session(w.room_id, st.handle, guard=self._assert_fences)
        st.session = {}
        host.log.coalescer.update_seat(w.run_id, st.handle, {"activity": t("status.session_reloading", w.run_locale)})
        # The rebuilt projection replaces the first one: its cold-start floor is what the retried turn's
        # acknowledgements (context delivered, reply) must start the cleared session's watermark from.
        st.proj = self._build_projection(force_full_history=True)
        if not st.isolated_command and self.req.workflow_prompt is None:
            st.projected_seqs = list(st.proj.get("projected_seqs") or [])
            self._apply_queued_notes(st.proj, st.projected_seqs)
        st.thread_id = ""
        st.btw_fork = False
        return self._invoke(st.proj["text"], None)

    def _invoke(self, prompt_text: str, tid: Optional[str]) -> Dict[str, Any]:
        """The provider turn under the instance's retry policy: the single place a seat turn retries (plan 5D)."""
        attempt = 1
        while True:
            try:
                return self._invoke_once(prompt_text, tid)
            except SessionWriterConflict:
                raise  # Only the verified fork path may handle an ownership rejection.
            except Exception as exc:
                retry = self._retry_decision(exc, attempt)
                if retry is None:
                    raise
                logger.debug("seat @%s: provider attempt %d failed; retrying", self.st.handle, attempt, exc_info=True)
            self._wait_to_retry(retry)
            attempt = retry.attempt

    def _retry_policy(self) -> Optional[RetryPolicy]:
        if self.st.observation:
            return None
        inst = self.st.instance
        if not isinstance(inst, Instance) or inst.spec.driver not in DRIVER_SPECS:
            return None
        return DRIVER_SPECS[inst.spec.driver].retry_policy(inst.spec.config)

    def _retry_decision(self, exc: BaseException, attempt: int) -> Optional[Retry]:
        """Retry only a failure the driver classified (`TurnCallbacks.on_failure`) for this very error."""
        st = self.st
        classified = st.provider_failure
        policy = self._retry_policy()
        if classified is None or classified[0] is not exc or policy is None or not policy.enabled:
            return None
        facts = attempt_facts(exc, context_delivered=st.context_delivered, mutating_sent=st.mutating_sent,
                              trace=st.trace, cancelled=self.cancelled())
        decision = policy.decide(classified[1], attempt, self.wall_clock(), facts=facts, rand=self.jitter_source())
        if isinstance(decision, GiveUp):
            logger.debug("seat @%s: no retry of a %s failure (%s)", st.handle, classified[1].cls, decision.reason)
            return None
        return decision

    def _wait_to_retry(self, retry: Retry) -> None:
        """Show the wait, then wait it out unless a Stop ends it (as a cancelled turn, at once). The seat keeps
        its leases (heartbeat running) and its `seat.turn.start` effect while it waits."""
        st, w = self.st, self.w
        policy = self._retry_policy()
        note = t("retry.waiting", w.run_locale, seconds=int(math.ceil(retry.delay_s)),
                 reason=t(f"retry.reason.{retry.reason}", w.run_locale), attempt=retry.attempt,
                 max_attempts=policy.max_attempts if policy is not None else retry.attempt)
        logger.info("seat @%s: %s failure; attempt %d after %.1fs", st.handle, retry.reason, retry.attempt,
                    retry.delay_s)
        self.host.log.coalescer.update_seat(w.run_id, st.handle, {"activity": note})
        if not wait_for_retry(retry.delay_s, st.cancel_ev, self.cancelled, clock=self.mono_clock):
            raise TurnCancelledError(t("retry.cancelled", w.run_locale))

    def _allow_error_recovery(self, tid: Optional[str]) -> bool:
        """Only the first attempt to deliver this wave's explicit user question may recover a failed thread."""
        st, w, req = self.st, self.w, self.req
        lease, question = st.leases.session_lease, w.question_ev
        return bool(
            tid and tid == st.thread_id and lease and lease["external_thread_id"] == tid
            and st.leases.seat_fence and st.leases.session_fence and st.provider_attempts == 1
            and not (st.mutating_sent or st.context_delivered or st.ephemeral or st.isolated_command)
            and w.mode == "chat" and w.ap_round == 1 and not w.ap_prompt_override
            and question and question.get("author_seat") == "user" and question.get("kind") == "question"
            and question.get("seq") in st.projected_seqs and w.scheduled_limits is None
            and not (st.goal_id or st.attempt_id or w.is_workflow_run or req.verifier or w.is_btw_slash
                     or req.parsed_slash or w.command_entry or w.attachment_inputs)
            and req.workflow_prompt is None and req.workflow_schema is None)

    def _invoke_once(self, prompt_text: str, tid: Optional[str]) -> Dict[str, Any]:
        st, w, host, req = self.st, self.w, self.host, self.req
        if w.work_check_id:
            from concile.work_checks import verify_check

            with host.log._read() as conn:
                verify_check(conn, host.log, host.instances, w.work_check_id, w.room_id, w.run_id,
                             w.prompt, targets=w.targets, admitted=True)
        if w.scheduled_limits is not None and not dispatch_policy_current(host, w, st.handle):
            raise ValueError(t("scheduler.policy", w.run_locale))
        if not dispatch_policy_current(host, w, st.handle):
            raise ValueError(t("policy.dispatch_changed", w.run_locale, seat=st.handle))
        inst = st.instance = host.instances.seat_instance(self.cfg)
        if not isinstance(inst, Instance):
            raise ValueError(t("instance.unavailable", w.run_locale, instance=inst.instance_id,
                               reason=redact_text(inst.reason)[:300]))
        prompt = self._route_prompt(prompt_text, tid, inst.capabilities)
        fork_pending = st.session.get("transport") == ROOM_FORK_PENDING_TRANSPORT
        facts = seat_turn_facts(
            inst.capabilities, self.cfg, w.room, st.goal, slash_payload=req.slash_payload,
            command_entry=w.command_entry, parsed_slash=req.parsed_slash, scheduled_limits=w.scheduled_limits,
            workflow_usd=req.workflow_usd, workflow_schema=req.workflow_schema, workflow_prompt=req.workflow_prompt,
            access_mode=st.access_mode, fork_pending=fork_pending and not tid, btw_sidecar=st.sidecar or st.observation,
            btw_fork=st.btw_fork, native_slash=st.native_slash, on_mutating_send=self._on_mutating_send,
            on_goal_event=self._on_goal_event if st.goal_id or (
                w.room.get("worktree_enabled") and not w.room.get("primary_writer")) else None,
        )
        # A pure continuation adds no user/peer input. Observe an autonomous provider turn
        # without submitting the scheduler's continuation instruction a second time.
        if (w.autopilot_active and w.ap_round > 1 and not w.question_ev and not st.projected_seqs
                and not st.proj.get("projected_ranges") and not st.queued_notes and not req.parsed_slash and req.workflow_prompt is None):
            facts["observe_continuation"] = True
        st.provider_attempts += 1
        if self._allow_error_recovery(tid):
            facts["allow_error_recovery"] = True
            facts["confirm_failed_turn"] = lambda turn_id: host.log.confirm_failed_turn(
                w.room_id, st.handle, tid, turn_id, w.run_id)
        st.provider_failure = None
        st.trace = AttemptTrace(native_session_id=str(tid or ""))
        session = inst.open_session(SeatRef(w.room_id, st.handle))
        turn = TurnInput(
            room_id=w.room_id, seat=st.handle, run_id=w.run_id, run_key=st.run_key,
            prompt=prompt,
            workspace_path=st.workspace, access_mode=st.access_mode, model=st.model, effort=st.effort,
            native_session_id=tid or (st.session.get("parent_thread_id") if fork_pending else None),
            attachments=tuple(w.attachment_inputs), timeout_s=st.timeout_s, idle_timeout_s=st.idle_s,
            max_timeout_s=st.max_timeout_s if st.progress_timeout else None,
            mcp_profile=str(w.room.get("mcp_profile") or "lean"),
            interactive_requests=host.instances.approvals_enabled and not st.observation,
            interaction_ttl_s=host.interactions.ttl_seconds,
            extras=registry.turn_extras(inst, session.caps, facts),
            cancellation_requested=self.cancelled, guard_quiet_prompt=w.guard_quiet_prompt,
        )
        return run_turn(session, turn, TurnCallbacks(
            on_delta=self._on_delta, on_thinking=self._on_thinking, on_status=self._on_provider_activity,
            on_session_bound=self._on_session_bound, on_context_delivered=self._on_context_delivered,
            on_turn_started=self._on_turn_started, on_request=self._on_provider_interaction,
            on_failure=self._on_failure,
        ))

    def _route_prompt(self, prompt_text: str, tid: Optional[str], caps: Any) -> str:
        """Slash routing: the provider's slash framing, session commands, skill templates, `/goal resume`."""
        st, w, req = self.st, self.w, self.req
        slash, entry = req.parsed_slash, w.command_entry
        adapted = prompt_text if st.sidecar else format_prompt_for_provider(
            req.workflow_prompt if req.workflow_prompt is not None else prompt_text,
            provider=st.provider, slash=slash, caps=caps)
        if entry and entry["origin"] == SESSION_COMMAND_SOURCE[0]:
            if entry["seat_sessions"].get(st.handle) != tid:
                raise ValueError("ACP session changed after command selection.")
            adapted = f"/{entry['wire_name']} {slash.arg}".rstrip()
        elif entry and entry["family"] == "skill" and entry["execution_kind"] == "prompt_template":
            adapted = f"Use the {entry['wire_name']} skill"
            if w.skill_text:
                adapted += f".\n\n{w.skill_text}\n\n"
            adapted += f"\n{prompt_text}"
        if (caps.native_goal == "slash_prompt" and slash and slash.name == "goal" and slash.action == "resume"
                and st.goal is not None):
            adapted = "/goal " + st.goal["objective"]
        if st.guidance_block:
            adapted = adapted + st.guidance_block
        return adapted

    # provider callbacks (all emit through the seat coalescer)

    def _on_delta(self, full_text: str, _chunk: str) -> None:
        self.st.trace.streamed = True
        if self.st.finished.is_set():
            return
        self.host.log.coalescer.update_seat(self.w.run_id, self.st.handle, {"status": "streaming", "partial_text": full_text})
        notify = self._live_signal
        if notify:
            if self._live_scanner is None:
                self._live_scanner = LiveSignalScanner(self.st.handle, self.w.all_enabled_handles)
            for signal in self._live_scanner.feed(full_text):
                notify(self.w.run_id, signal, self._live_scanner)

    def _on_thinking(self, full_think: str, _chunk: str) -> None:
        self.st.trace.streamed = True
        if self.st.finished.is_set():
            return
        self.host.log.coalescer.update_seat(
            self.w.run_id, self.st.handle, {"status": "streaming", "partial_thinking": full_think})

    def _on_provider_activity(self, activity: str) -> None:
        if not isinstance(activity, QuietActivity):
            self.st.trace.tool_activity = True
        self._on_status(activity)

    def _on_status(self, activity: str) -> None:
        st = self.st
        if st.finished.is_set():
            return
        now_s = time.monotonic()
        if isinstance(activity, QuietActivity):
            # A quiet transition is local telemetry, not evidence of tool progress.
            # Both the warning and its reset bypass ordinary label throttling.
            st.status_text = str(activity)
            st.status_ts = now_s
            self.host.log.coalescer.update_seat(self.w.run_id, st.handle, {
                "activity": str(activity), "quiet_since": activity.since, "quiet_tool": activity.tool,
            })
            return
        if activity == st.status_text and (now_s - st.status_ts) < 1.0:
            return
        is_rich = activity.startswith("Step #") or activity in (
            t("status.compact_wait", self.w.run_locale), t("status.thread_check", self.w.run_locale),
            t("status.goal_observing", self.w.run_locale))
        if not is_rich and (now_s - st.status_ts) < 0.25 and activity and st.status_text:
            return
        st.status_text = activity
        st.status_ts = now_s
        self.host.log.coalescer.update_seat(self.w.run_id, st.handle, {"activity": activity})

    def _bind_run_session(self, clean_tid: str) -> None:
        st, w, host = self.st, self.w, self.host
        self._assert_fences()
        if st.leases.session_lease is not None and st.leases.session_lease["external_thread_id"] != clean_tid:
            raise keyed_error(LeaseConflictError, "lease.session_mismatch")
        sess_key = session_lease_key(st.provider, host.goals.session_instance(self.cfg), clean_tid)
        can_reclaim_sess = (
            (lambda _cur, k=sess_key: host.goals.can_safely_reclaim_expired_lease(k)) if not st.goal_id else False)
        st.leases.session_lease = host.ledger.bind_session_lease(
            room_id=w.room_id, seat_handle=st.handle, provider=st.provider,
            profile_or_instance=host.goals.session_instance(self.cfg), external_thread_id=clean_tid,
            owner_id=host.owner_id, owner_pid=os.getpid(), ttl_seconds=45.0, run_id=w.run_id,
            attempt_id=st.attempt_id, reclaim_expired=can_reclaim_sess,
        )
        st.leases.session_fence = SeatLeases.fence_of(st.leases.session_lease, host.owner_id)

    def _on_session_bound(self, bound_tid: str, bound_transport: str) -> None:
        st, w, host = self.st, self.w, self.host
        clean_tid = str(bound_tid or "").strip()
        if not clean_tid:
            raise ValueError("Provider returned an empty session identity.")
        if clean_tid != st.trace.native_session_id:
            st.trace.new_session = True
        if st.ephemeral:
            # A stateless observation, sidecar or ephemeral fork must not overwrite the canonical seat session.
            host.log.coalescer.update_seat(w.run_id, st.handle, {"transport": bound_transport})
            return
        if st.session.get("transport") == ROOM_FORK_PENDING_TRANSPORT and clean_tid == st.session.get("parent_thread_id"):
            raise ValueError("Claude fork returned the original session identity.")
        self._bind_run_session(clean_tid)
        # P0-B1: Persist external_thread_id immediately WITHOUT advancing last_projected_seq!
        host.log.upsert_seat_session(w.room_id, st.handle, external_thread_id=clean_tid, transport=bound_transport,
                                     guard=self._assert_fences)
        host.log.coalescer.update_seat(w.run_id, st.handle, {"thread_id": clean_tid, "transport": bound_transport})
        if st.goal_id:
            host.ledger.transition_goal(st.goal_id, external_thread_id=clean_tid, fence=st.leases.seat_fence)
        if st.attempt_id:
            host.ledger.update_attempt(st.attempt_id, external_thread_id=clean_tid, fence=st.leases.seat_fence)

    def _history_receipt(self, delivered: bool = True) -> Dict[str, Any]:
        st = self.st
        if (not delivered or st.isolated_command or st.ephemeral
                or self.req.workflow_prompt is not None):
            return {}
        ranges = st.proj.get("projected_ranges") or []
        return {"floor_seq": int(st.proj.get("cold_start_floor_seq") or 0),
                **({"projected_ranges": ranges} if ranges else {})}

    def _on_context_delivered(self) -> None:
        # I7: Acknowledge ONLY the exact events projected into this turn AFTER the provider confirms receipt.
        st = self.st
        if st.context_delivered:
            return
        if st.ephemeral:
            st.context_delivered = True
            return
        receipt = self._history_receipt()
        if st.projected_seqs or receipt.get("projected_ranges"):
            self.host.log.acknowledge_delivered_events(
                self.w.room_id, st.handle, st.projected_seqs, **receipt,
                guard=self._assert_fences)
        else:
            self._assert_fences()
        st.context_delivered = True

        if self._live_receipt:
            self._live_receipt(self.w.run_id, st.handle, st.projected_seqs)

    def _on_mutating_send(self, method: str) -> None:
        st, w, host = self.st, self.w, self.host
        if self.cancelled() and method != "thread/settings/update:restore":
            raise TurnCancelledError(t("error.cancelled_queued", w.run_locale))
        # I6: the pre-send fenced journal & lease check MUST NOT swallow errors: a lost lease or an SQLite
        # error aborts BEFORE the external provider RPC is sent.
        self._assert_fences()
        st.mutating_method = str(method or "")
        if method == EXEC_RESUME_SEND_METHOD:
            if st.leases.session_lease is None:
                raise LeaseError("Codex CLI resume requires an established session lease")
            host.log.record_provider_send(w.run_id, st.handle, method, st.leases.session_lease["external_thread_id"],
                                          self._assert_fences)
        if st.attempt_id:
            host.ledger.update_attempt(
                st.attempt_id,
                external_effects={**self._policy_record(), "mutating_sent": True, "mutating_method": str(method or "")},
                fence=st.leases.seat_fence,
            )
        st.mutating_sent = True

    def _on_turn_started(self, t_id: str, trn_id: str) -> None:
        self._assert_fences()
        self.host.log.coalescer.update_seat(self.w.run_id, self.st.handle, {"thread_id": t_id, "turn_id": trn_id})
        if self.st.attempt_id and trn_id:
            self.host.ledger.update_attempt(self.st.attempt_id, external_turn_id=trn_id, fence=self.st.leases.seat_fence)

    def _on_failure(self, error: BaseException, failure: ProviderFailure) -> None:
        self.st.provider_failure = (error, failure)

    def _on_provider_interaction(self, req_info: Dict[str, Any]) -> Dict[str, Any]:
        w, st = self.w, self.st
        st.trace.runtime_request = True
        return self.host.interactions.request_provider_interaction(
            room_id=w.room_id, run_id=w.run_id, goal_id=st.goal_id, seat_handle=st.handle, req_info=req_info,
            dispatch_policy_hash=w.dispatch_policy_hashes[st.handle], cancel_ev=w.cancel_ev,
            seat_cancel_ev=st.cancel_ev,
        )

    def _on_goal_event(self, name: str, details: Dict[str, Any]) -> None:
        st, w, host = self.st, self.w, self.host
        if name == "commandExecution/completed" and w.room.get("worktree_enabled") and not w.room.get("primary_writer"):
            host.worktrees.observe_test_command(w.room_id, st.handle, st.workspace, details)
        if name != "thread/goal/set" or not st.goal_id:
            return
        goal = host.ledger.get_goal(st.goal_id)
        if (not goal or details.get("threadId") != goal["external_thread_id"]
                or not goal_objective_matches(goal, details.get("objective"))):
            raise TurnExecutionError("Codex acknowledged a different goal.", outcome_unknown=True)
        native_id = details.get("id") or details.get("goalId")
        created_at = details.get("createdAt")
        if ((goal["provider_goal_id"] and native_id != goal["provider_goal_id"])
                or (goal["provider_goal_created_at"] is not None and goal["provider_goal_created_at"] != created_at)):
            raise TurnExecutionError("Codex changed the bound goal identity.", outcome_unknown=True)
        generation = created_at if type(created_at) is int and created_at > 0 else None
        if generation != goal["provider_goal_created_at"] or (native_id and not goal["provider_goal_id"]):
            host.ledger.transition_goal(
                st.goal_id, provider_goal_created_at=generation, provider_goal_id=native_id,
                expected_revision=goal["revision"], fence=st.leases.seat_fence,
            )

    # ------------------------------------------------------------------ phase 3: finalize

    def finalize(self, out: Dict[str, Any]) -> None:
        """A completed turn: usage, reply event, I7 acknowledgement, goal checkpoint, `completed` state."""
        st, w, host = self.st, self.w, self.host
        elapsed_ms = int((time.monotonic() - st.started) * 1000)
        if (native_compaction(self.req.parsed_slash, st.provider, st.instance)
                and not registry.compact_confirmed(st.instance, out)):
            raise keyed_error(TurnExecutionError, registry.COMPACT_UNCONFIRMED)
        new_tid = "" if st.sidecar or st.observation else (st.thread_id if st.btw_fork else str(out.get("thread_id") or st.thread_id))
        if (not st.ephemeral and new_tid
                and (st.leases.session_lease is None or st.leases.session_lease["external_thread_id"] != new_tid)):
            self._bind_run_session(new_tid)
        transport = str(out.get("transport") or st.provider)
        resp_model = str(out.get("model") or st.model or st.provider)
        resp_text = str(out.get("response") or "")
        thinking_text = str(out.get("thinking") or "")
        usage = self._measure_usage(out)
        seat_signal = (
            parse_seat_signal(resp_text, handle=st.handle, enabled_handles=w.all_enabled_handles, mode=w.mode)
            if w.autopilot_active and not w.group_chat else None)
        # I7: what this turn delivered to the seat's session (none for a sidecar or a fork), recorded on the reply
        # too, so a queued turn of the seat can see that its input was already answered (`_coalesce_queued`).
        delivered = None if st.ephemeral else delivered_seqs(
            st.projected_seqs, w.question_ev, bool(out.get("prompt_delivered", True)))
        ev = self._append_reply(out, usage, resp_text=resp_text, resp_model=resp_model, thinking_text=thinking_text,
                                transport=transport, elapsed_ms=elapsed_ms, seat_signal=seat_signal,
                                delivered=delivered)
        if delivered is not None:
            self._acknowledge(ev, usage, delivered, new_tid=new_tid, transport=transport,
                              receipt=self._history_receipt(bool(out.get("prompt_delivered", True))))
            if self._live_receipt and out.get("prompt_delivered") is True:
                self._live_receipt(w.run_id, st.handle, delivered)
        if st.goal_id and st.attempt_id:
            self._checkpoint_goal(out, usage, event_id=ev["event_id"], resp_text=resp_text, new_tid=new_tid, elapsed_ms=elapsed_ms)
        st.finished.set()
        host.log.coalescer.update_seat(w.run_id, st.handle, {
            "status": "completed",
            "partial_text": resp_text,
            "partial_thinking": thinking_text,
            "activity": "",
            "transport": transport,
            "model": resp_model,
            "thread_id": new_tid,
            "event_id": ev["event_id"],
            "duration_ms": elapsed_ms,
            **({"usage": usage.telemetry} if usage.reported else {}),
            "cost_reported": usage.cost_raw is not None,
            **({"cost_usd": round(usage.cost_usd, 6)} if usage.cost_raw is not None else {}),
        })
        self._record({
            "handle": st.handle,
            "ok": True,
            "status": "completed",
            "text": resp_text,
            "event": ev,
            **({"undelivered": True} if w.group_chat and not out.get("prompt_delivered", True) else {}),
            **({"signal": seat_signal} if seat_signal is not None else {}),
            # A Stop reached the seat, which still delivered its answer: the answer is kept, the state stays
            # `completed`, and the Autopilot stop report lists the seat apart from the stopped ones (E-6).
            **({"stop_requested": True} if self.cancelled() and self._stop_requested() else {}),
        })

    def _measure_usage(self, out: Dict[str, Any]) -> TurnUsage:
        """Normalize the provider's usage and cost; the turn's running totals feed the error path too."""
        st = self.st
        usage_raw = out.get("usage") if isinstance(out.get("usage"), dict) else {}
        cost_raw = out.get("cost_usd")
        if cost_raw is None and isinstance(out.get("cost"), dict):
            cost_raw = out["cost"].get("total")
        prior = st.session.get("last_usage") or {}
        same = bool(st.session.get("external_thread_id") and
                    st.session["external_thread_id"] == (out.get("thread_id") or st.thread_id)
                    and not st.ephemeral)
        usage_raw, cost_raw = normalize_counters(usage_raw, prior, same, cost_raw if cost_raw is not None
                                                 else usage_raw.get("cost_usd"))
        st.cost_usd = cost_raw or 0.0
        in_toks = int(usage_raw.get("input_tokens") or usage_raw.get("inputTokens") or 0)
        out_toks = int(usage_raw.get("output_tokens") or usage_raw.get("outputTokens") or 0)
        st.total_tokens = int(usage_raw.get("total_tokens") or usage_raw.get("totalTokens") or (in_toks + out_toks))
        telemetry = redact_nested({
            **usage_raw,
            "input_tokens": in_toks,
            "output_tokens": out_toks,
            "total_tokens": st.total_tokens,
            **({"cost_usd": round(st.cost_usd, 6)} if cost_raw is not None else {}),
        })
        if st.goal and (usage_raw.get("token_scope") == "thread" or "goal_tokens" in usage_raw):
            goal_total = usage_raw.get("goal_tokens")
            used = int(st.goal.get("used_tokens") or 0)
            st.total_tokens = max(0, goal_total - used) if type(goal_total) is int else 0
        return TurnUsage(raw=usage_raw, input_tokens=in_toks, total_tokens=telemetry["total_tokens"], cost_raw=cost_raw,
                         cost_usd=st.cost_usd, telemetry=telemetry)

    def _append_reply(self, out: Dict[str, Any], usage: TurnUsage, *, resp_text: str, resp_model: str,
                      thinking_text: str, transport: str, elapsed_ms: int,
                      seat_signal: Optional[Dict[str, Any]], delivered: Optional[List[int]]) -> Dict[str, Any]:
        st, w, slash = self.st, self.w, self.req.parsed_slash
        plan_payload = out.get("plan") if out.get("plan") else None
        diff_payload = out.get("diff") if out.get("diff") else None
        rate_limits_payload = out.get("rate_limits") if isinstance(out.get("rate_limits"), dict) else None
        ranges = self._history_receipt(bool(out.get("prompt_delivered", True))).get("projected_ranges")
        return self.host.log.append_event(
            w.room_id,
            author_seat=st.handle, guard=self._assert_fences,
            kind="critique" if w.mode == "discuss" else "proposal",
            content=resp_text or t("msg.empty_reply", w.run_locale),
            round_id=w.round_id,
            metadata={
                "run_id": w.run_id,
                "provider": st.provider,
                "instance": self.host.instances.seat_instance_id(self.cfg),
                "label": self.cfg.get("label", st.handle),
                "model": resp_model,
                "effort": out.get("confirmed_effort", st.effort or out.get("effort") or ""),
                **({"requested_effort": st.effort} if "confirmed_effort" in out and st.effort != "default" else {}),
                **{k: out[k] for k in ("requested_model", "reported_model", "model_reroute_reason",
                                        "forwarded_extra_dirs") if k in out},
                **({"delivered_ranges": ranges} if ranges else {}),
                "access_mode": st.effective_access_mode,
                "configured_access_mode": st.access_mode,
                "effective_access_mode": st.effective_access_mode,
                "transport": transport,
                "duration_ms": elapsed_ms,
                **({"delivered_seqs": delivered} if delivered is not None else {}),
                **({"slash": slash.name} if slash else {}),
                **({"work_check_id": w.work_check_id} if st.observation else {}),
                **({"btw_sidecar": True} if not st.observation and (st.sidecar or out.get("btw_sidecar")) else {}),
                **({"btw_fork": True} if st.btw_fork and not out.get("btw_sidecar") else {}),
                **({"goal_id": st.goal_id} if st.goal_id else {}),
                **({"workflow_id": w.active_workflow_id} if w.active_workflow_id else {}),
                **({"auto_mode": "group"} if w.group_chat else {}),
                **({"autopilot": {**seat_signal, "round": w.ap_round, "max_rounds": w.ap_max_rounds}}
                   if seat_signal is not None else {}),
                **({"answered_question_batches": out["answered_question_batches"]}
                   if st.caps is not None and st.caps.structured_interview != "never"
                   and "answered_question_batches" in out else {}),
                **({"usage": usage.telemetry} if usage.reported else {}),
                "cost_reported": usage.cost_raw is not None,
                **({"cost_usd": round(usage.cost_usd, 6)} if usage.cost_raw is not None else {}),
                **({"plan": plan_payload} if plan_payload else {}),
                **({"diff": diff_payload} if diff_payload else {}),
                **({"rate_limits": rate_limits_payload} if rate_limits_payload else {}),
                **({"thinking": thinking_text} if thinking_text else {}),
                **({"fallback_reason": out["fallback_reason"]} if out.get("fallback_reason") else {}),
                # The provider stopped at a limit (ACP `max_tokens` / `max_turn_requests`): the answer is cut off.
                **({"stop_reason": str(out.get("stop_reason") or ""), "incomplete": True}
                   if out.get("incomplete") else {}),
            },
        )

    def _acknowledge(self, ev: Dict[str, Any], usage: TurnUsage, delivered: List[int], *, new_tid: str,
                     transport: str, receipt: Dict[str, Any]) -> None:
        # I7: Acknowledge ONLY the exact events actually transmitted into this turn PLUS this seat's own reply
        # seq. Never jump `last_projected_seq` past parallel peer events or unprojected history (e.g. Codex
        # `review/start`, standalone `/compact`/`/goal clear`, or native AGY slash without history).
        st, w = self.st, self.w
        reply_seq = int(ev["seq"])
        ack_seqs = [*delivered, reply_seq]
        native_compact = native_compaction(self.req.parsed_slash, st.provider, st.instance)
        persisted = usage_to_persist(
            st.session.get("last_usage"), usage, native_compact=native_compact, reply_seq=reply_seq,
            active_context_compaction=bool(st.caps is not None and st.caps.active_context_compaction))
        if native_compact:  # a warm process must not outlive the compaction
            st.instance.open_session(SeatRef(w.room_id, st.handle)).reset_warm_session(st.run_key)
        self.host.log.acknowledge_delivered_events(
            w.room_id, st.handle, ack_seqs, guard=self._assert_fences, external_thread_id=new_tid,
            transport=transport, last_usage=persisted, **receipt)

    def _checkpoint_goal(self, out: Dict[str, Any], usage: TurnUsage, *, event_id: str, resp_text: str, new_tid: str,
                         elapsed_ms: int) -> None:
        st, w, host = self.st, self.w, self.host
        tok_delta = st.total_tokens
        final_g_status, review = goal_outcome(
            out, native=bool(st.caps and st.caps.native_goal == "thread_api"), has_reply=bool(resp_text.strip()))
        if not final_g_status:
            raise TurnExecutionError(t("goal.end_unobserved", w.run_locale), partial_text=resp_text,
                                     thread_id=new_tid, outcome_unknown=True)
        checkpoint = dict((st.goal or {}).get("checkpoint") or {})
        checkpoint.pop("review_event_id", None)
        if review:
            checkpoint["review_event_id"] = event_id
        if usage.telemetry.get("cost_uncertain") and (st.goal or {}).get("budget_usd") is not None:
            checkpoint["cost_uncertain"] = True
            if final_g_status not in TERMINAL_GOAL_STATUSES:
                final_g_status = "budget_limited"
        after_anchor = capture_workspace_anchor(st.workspace, prior_anchor=st.before_anchor)
        host.ledger.update_attempt(
            st.attempt_id, status="completed", external_thread_id=new_tid,
            external_turn_id=str(out.get("turn_id") or ""), workspace_anchor_after=after_anchor,
            tokens_delta=tok_delta, cost_usd_delta=st.cost_usd, duration_ms=elapsed_ms, ended=True,
            fence=st.leases.seat_fence,
        )
        updated_g = host.ledger.transition_goal(
            st.goal_id, status=final_g_status, external_thread_id=new_tid, used_tokens_delta=tok_delta,
            checkpoint=checkpoint,
            used_usd_delta=st.cost_usd, used_seconds_delta=max(0, int(round(elapsed_ms / 1000.0))),
            fence=st.leases.seat_fence,
        )
        exhausted, _ = check_goal_budget_exhausted(updated_g)
        if exhausted and updated_g["status"] not in TERMINAL_GOAL_STATUSES:
            host.ledger.transition_goal(st.goal_id, status="budget_limited", fence=st.leases.seat_fence)

    def _failure_diagnostics(self, failure: ProviderFailure, elapsed_ms: int) -> Dict[str, Any]:
        """Correlate the failed attempt with its room inputs without copying the prompt or native ids."""
        st, w = self.st, self.w
        details = {
            **(failure.diagnostics or {}),
            "failure_class": failure.cls,
            "duration_ms": elapsed_ms,
            "context_confirmed": st.context_delivered,
            "projected_seqs": st.projected_seqs,
            "projected_ranges": self._history_receipt().get("projected_ranges", []),
            "resuming": bool(st.trace.native_session_id),
            "autopilot_round": w.ap_round if w.autopilot_active else None,
        }
        logger.info("turn_failure %s", json.dumps({
            "room_id": w.room_id, "run_id": w.run_id, "seat": st.handle, **details,
        }, separators=(",", ":")))
        return details

    def fail(self, exc: BaseException) -> None:
        """A failed turn: classify, checkpoint the seat's partial state, journal the goal attempt, record."""
        st, w, host = self.st, self.w, self.host
        st.finished.set()
        elapsed_ms = int((time.monotonic() - st.started) * 1000)
        err = self._classify(exc)
        if isinstance(err.usage, dict) and err.usage:
            try:
                usage = self._measure_usage({"usage": err.usage, "thread_id": err.thread_id})
                if any(key in err.usage for key in ("cost_scope", "cost_usd", "token_scope")):
                    err.usage = usage.telemetry
                if "session_cost_usd" in err.usage and not st.ephemeral:
                    bound = host.log.get_seat_session(w.room_id, st.handle) or {}
                    if err.thread_id and bound.get("external_thread_id") == err.thread_id:
                        host.log.update_seat_session_meta(
                            w.room_id, st.handle, guard=self._assert_fences,
                            last_usage={**(bound.get("last_usage") or {}), "session_cost_usd": err.usage["session_cost_usd"]})
            except Exception:
                logger.warning("could not checkpoint failed turn usage", exc_info=True)
        # An error can carry an untrusted or stale thread ID. Only a successful fenced binding may replace the
        # canonical session.
        seat_patch: Dict[str, Any] = {"status": err.status, "error": err.message, "activity": "",
                                      "duration_ms": elapsed_ms}
        if err.failure and err.failure.diagnostics:
            seat_patch["failure_diagnostics"] = self._failure_diagnostics(err.failure, elapsed_ms)
        if err.outcome_unknown:
            # Checkpoint uncertainty together with the failed turn, even if the process stops before finish_run.
            seat_patch["outcome_unknown"] = True
            if not st.context_delivered and getattr(exc, "mutating_sent", st.mutating_sent):
                seat_patch["mutating_sent"] = True
        if err.partial_text:
            seat_patch["partial_text"] = err.partial_text
        if err.partial_thinking:
            seat_patch["partial_thinking"] = err.partial_thinking
        if err.thread_id:
            seat_patch["thread_id"] = err.thread_id
        if isinstance(err.usage, dict) and err.usage:
            seat_patch["usage"] = redact_nested(err.usage)
            if "cost_usd" in err.usage:
                seat_patch.update(cost_usd=st.cost_usd, cost_reported=True)
        try:
            # The failed/interrupted seat's state and its partial checkpoint commit together, now, instead of
            # waiting for slow sibling peers in `finish_run()` (which retries a failure).
            host.log.coalescer.update_seat(w.run_id, st.handle, seat_patch, checkpoint=True)
        except Exception:
            logger.warning("could not persist the state and checkpoint of a failed seat", exc_info=True)
        if st.goal_id and st.attempt_id and st.leases.seat_lease is not None:
            self._journal_goal_failure(err, elapsed_ms)
        if err.outcome_unknown:
            err.mark_outcome_unknown()
            host.log.coalescer.update_seat(w.run_id, st.handle, {"outcome_unknown": True})
        is_timeout_exc = isinstance(exc, TimeoutError)
        is_user_stop_exc = bool(self._stop_requested()) and not is_timeout_exc
        self._record({
            "handle": st.handle,
            "ok": False,
            "status": err.status,
            "error": err.message,
            "text": "",
            "outcome_unknown": err.outcome_unknown,
            **({"pause_autopilot": True} if st.writer_conflict or getattr(exc, "pause_autopilot", False) else {}),
            "timed_out": is_timeout_exc,
            "user_stopped": is_user_stop_exc,
            # The driver's failure class (the Autopilot's usage-limit stop reads it, plan 5D) and reset time.
            "failure_class": err.failure.cls if err.failure is not None else "",
            "reset_at": err.failure.reset_at if err.failure is not None else None,
        })

    def _classify(self, exc: BaseException) -> SeatError:
        """`classify_seat_error` with the driver's failure, if the driver classified this very error."""
        driver = self.st.provider_failure
        return classify_seat_error(exc, confirmed_resume=self.w.confirmed_resume_revision is not None,
                                   stop_requested=self._stop_requested,
                                   failure=driver[1] if driver is not None and driver[0] is exc else None,
                                   locale=self.w.run_locale)

    def _journal_goal_failure(self, err: SeatError, elapsed_ms: int) -> None:
        """Journal the failed goal attempt and move its goal on. An uncertain outcome (unknown, a changed workspace,
        a mutating send without a usage limit) holds the leases for recovery (`needs_reconcile`), also for a usage
        limit; otherwise a deterministic provider usage/rate-limit end (`err.usage_limit`) marks the goal
        `usage_limited` and releases the leases instead of trapping peers. Hardens `err` (outcome, message) in
        place; `fail` then reports an uncertain outcome as `outcome_unknown` (`SeatError.mark_outcome_unknown`)."""
        st, w, host = self.st, self.w, self.host
        seat_fence = SeatLeases.fence_of(st.leases.seat_lease, host.owner_id)
        try:
            cur_g = host.ledger.get_goal(st.goal_id)
            after_anchor = capture_workspace_anchor(st.workspace, prior_anchor=st.before_anchor)
            effects_rec = {**self._policy_record(), "mutating_sent": bool(st.mutating_sent),
                           **({"mutating_method": st.mutating_method} if st.mutating_method else {})}
            diff_info = compare_anchors(st.before_anchor, after_anchor, external_effects=effects_rec)
            # Uncertainty first: a usage limit is a clean end only while nothing shows an effect. A changed
            # workspace always makes the outcome uncertain; a mere mutating send does not for a provider-confirmed
            # usage limit (Codex marks every `turn/start` mutating, and its quota error follows it; N-4).
            if (err.outcome_unknown or (diff_info["changed"] and err.status != "completed")
                    or (st.mutating_sent and not err.usage_limit)):
                att_stat = "outcome_unknown"
            elif err.usage_limit:
                att_stat = "failed"
            else:
                att_stat = err.status if err.status in ("cancelled", "interrupted") else "failed"
            st.leases.hold_for_recovery = att_stat == "outcome_unknown"
            err.outcome_unknown = err.outcome_unknown or st.leases.hold_for_recovery
            updated_att = host.ledger.update_attempt(
                st.attempt_id, status=att_stat, external_thread_id=err.thread_id or None, interrupt_reason=err.message,
                workspace_anchor_after=after_anchor, external_effects=effects_rec, tokens_delta=st.total_tokens,
                cost_usd_delta=st.cost_usd, duration_ms=elapsed_ms, ended=True, fence=seat_fence,
            )
            if (cur_g and cur_g["status"] not in TERMINAL_GOAL_STATUSES
                    and (st.leases.hold_for_recovery
                         or cur_g["status"] not in ("pause_requested", "clear_requested", "paused"))):
                if att_stat == "outcome_unknown":
                    next_g_stat = "needs_reconcile"
                elif err.usage_limit:
                    next_g_stat = "usage_limited"
                else:
                    next_g_stat = "interrupted" if err.status in ("cancelled", "interrupted") else "failed"
                checkpoint = dict(cur_g["checkpoint"])
                checkpoint.pop("review_event_id", None)
                if (err.usage or {}).get("cost_uncertain") and cur_g.get("budget_usd") is not None:
                    checkpoint["cost_uncertain"] = True
                updated_g = host.ledger.transition_goal(
                    st.goal_id, status=next_g_stat, checkpoint=checkpoint, used_tokens_delta=st.total_tokens, used_usd_delta=st.cost_usd,
                    used_seconds_delta=max(0, int(round(elapsed_ms / 1000.0))),
                    last_reconcile={"stage": 4 if next_g_stat == "needs_reconcile" else 3, "reason": err.message,
                                    "workspace_diff": diff_info, "reconciled_at": time.time()},
                    fence=seat_fence,
                )
                if next_g_stat == "needs_reconcile":
                    host.goals.ensure_reconcile_interaction(room_id=w.room_id, goal=updated_g, attempt=updated_att,
                                                       diff=diff_info, reason=err.message)
        except Exception as recovery_error:
            logger.warning("recovery journal update failed for a failed seat; holding it for recovery", exc_info=True)
            st.leases.hold_for_recovery = True
            err.outcome_unknown = True
            err.message += " (Recovery journal: " + redact_text(str(recovery_error)) + ")"
            host.log.coalescer.update_seat(w.run_id, st.handle, {"error": err.message})

    def release(self) -> None:
        """Always: forget the queued state, stop the heartbeat, release the leases and settle the effect in one
        transaction (Anhang C.6; an uncertain outcome keeps the leases), unregister the seat, unlock it."""
        st, w, host = self.st, self.w, self.host
        with w.serial_lock:
            w.unstarted_seats.discard(st.handle)
            w.pending_guidance.pop(st.handle, None)
        try:
            with st.control_lock:
                try:
                    st.leases.heartbeat_stop.set()
                    if st.leases.hb_slot_id:
                        host.heartbeat.unregister(st.leases.hb_slot_id)
                    # Serialize the final release with a late writer joining the same group wave.
                    shared = w.group_chat and w.parallel_shared_writers and st.leases.writer_fence is not None
                    with w.group_writer_lock if shared else nullcontext():
                        if shared and not st.leases.hold_for_recovery:
                            fence = w.group_writer_fences.pop(st.handle)
                            if fence in w.group_writer_fences.values():
                                st.leases.writer_fence = None
                        to_release = st.leases.to_release(host.owner_id)
                        try:
                            st.claim.settle(w.results, lambda g: host.ledger.release_leases(to_release, guard=g))
                        except Exception:
                            logger.warning("could not release the leases / settle the effect of a seat", exc_info=True)
                finally:
                    # Still under the control lock: a Stop or steer that waited for it no longer finds this turn.
                    self._unregister_active_seat()
        finally:
            self._unlock()

    def _unregister_active_seat(self) -> None:
        with self.host.runs.lock:
            if self.host.runs.active_seats.get(self.st.run_key, {}).get("run_id") == self.w.run_id:
                self.host.runs.active_seats.pop(self.st.run_key, None)
