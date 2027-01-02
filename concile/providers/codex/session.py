"""Native Codex seat session (plan v1.1 task 3D, Anhang A.3): one seat's turns on a Codex instance.

`CodexSeatSession` replaces the legacy wrapper for Codex. It drives the instance's `CodexAdapter` (which owns the
app-server connections, the active-turn registry for steering / Stop and the `codex exec` fallback) and turns the
adapter's callbacks into the typed event stream:

* `TurnStarted(turn_id, thread_id)` when Codex acknowledged or announced the turn; before it a Stop is only
  marked locally (rule A.3/5): no `turn/interrupt` is sent and no further mutating RPC (`turn/start`, ...) is
  sent either, the turn ends `cancelled` before it reaches the model.
* `TextSnapshot` (full text so far, paced by the client), `ToolActivity`, `SessionBound`, `ContextDelivered`,
  `RuntimeRequest` / `RuntimeRequestResolved` (approvals and user input, fail closed on TTL / Stop / end).
* `UsageReport` with the normalized `Usage` of Codex's `thread/tokenUsage` (`providers.usage`).
* Exactly one `TurnTerminal` per started turn (rule A.3/2). Failures are classified (`providers.failure`); a
  usage or rate limit Codex reports as `codexErrorInfo` becomes `usage_limit` with `reset_at` taken from the
  account's rate-limit windows (`account/rateLimits/updated`).

`emit` runs on the adapter's callback threads, i.e. on the dispatch lane of the seat's Codex thread, never on the
app-server reader (rule A.3/3): a slow consumer delays only its own seat.
"""

from __future__ import annotations

import dataclasses
import threading
import uuid
from typing import Any, Callable, Dict, FrozenSet, Mapping, Optional, Tuple

from concile.codex_adapter import CodexTurnError
from concile.log import get_logger
from concile.providers.base import (
    Capabilities,
    ContextDelivered,
    InstanceSpec,
    ProviderEvent,
    ProviderFailure,
    RuntimeRequest,
    RuntimeRequestResolved,
    SeatRef,
    SessionBound,
    SteerUnsupported,
    SteerUpdated,
    TextSnapshot,
    ToolActivity,
    TurnCallbacks,
    TurnInput,
    TurnStarted,
    TurnTerminal,
    UsageReport,
    resolve_negotiable,
    run_turn,
)
from concile.providers.codex.protocol import ERROR_INFOS, SPEND_LIMIT_ERROR_INFOS, USAGE_LIMIT_ERROR_INFOS
from concile.providers.context_policy import context_profile
from concile.providers.drivers import compaction_strategy
from concile.providers.failure import classify_failure, failure_message
from concile.providers.timeouts import TurnTimeoutError
from concile.providers.usage import normalize_usage
from concile.redaction import SessionResumeError, TurnCancelledError, TurnExecutionError

logger = get_logger(__name__)

# `TurnInput.extras` a Codex turn accepts (anything else is rejected before the turn starts).
TURN_EXTRAS: FrozenSet[str] = frozenset({"slash_command", "output_schema", "goal_mode", "budget_tokens",
                                         "on_goal_event", "on_mutating_send", "automatic_compact",
                                         "observe_continuation", "allow_error_recovery", "confirm_failed_turn"})


def turn_extras(facts: Mapping[str, Any]) -> Dict[str, Any]:
    """Codex `TurnInput.extras` from the turn engine's provider-neutral facts."""
    out: Dict[str, Any] = {"slash_command": facts.get("slash"), "goal_mode": bool(facts.get("goal_mode")),
                           "budget_tokens": facts.get("goal_token_budget") or facts.get("budget_tokens"),
                           "on_mutating_send": facts.get("on_mutating_send")}
    if facts.get("observe_continuation"):
        out["observe_continuation"] = True
    elif facts.get("allow_error_recovery") is True and callable(facts.get("confirm_failed_turn")):
        out["allow_error_recovery"] = True
        out["confirm_failed_turn"] = facts["confirm_failed_turn"]
    if facts.get("output_schema"):
        out["output_schema"] = facts["output_schema"]
    if facts.get("on_goal_event") is not None:
        out["on_goal_event"] = facts["on_goal_event"]
    return out


def _error_info_name(info: Any) -> str:
    """`codexErrorInfo` is a string or a single-key object (`{"httpConnectionFailed": {...}}`)."""
    if isinstance(info, str):
        return info
    if isinstance(info, Mapping) and len(info) == 1:
        return str(next(iter(info)))
    return ""


def usage_limit_reset_at(rate_limits: Mapping[str, Any]) -> Optional[float]:
    """When a Codex usage limit resets (epoch seconds): the latest `resetsAt` of the exhausted windows.

    A window is exhausted at `usedPercent >= 100`; when none is but Codex flags `rateLimitReachedType`, every
    window with a reset time counts. None when Codex reported no reset time.
    """
    windows = [w for w in (rate_limits.get("primary"), rate_limits.get("secondary")) if isinstance(w, Mapping)]
    exhausted = [w for w in windows if isinstance(w.get("usedPercent"), (int, float)) and w["usedPercent"] >= 100]
    candidates = exhausted or (windows if rate_limits.get("rateLimitReachedType") else [])
    resets = [float(w["resetsAt"]) for w in candidates
              if isinstance(w.get("resetsAt"), int) and not isinstance(w.get("resetsAt"), bool) and w["resetsAt"] > 0]
    return max(resets) if resets else None


def codex_failure(exc: BaseException) -> ProviderFailure:
    """Retain protocol evidence independently of retry and usage-limit decisions."""
    failure = _classify_codex_failure(exc)
    if not isinstance(exc, CodexTurnError):
        return failure
    info = _error_info_name(exc.error_info)
    code = info if info in ERROR_INFOS else ("unknown" if exc.error_info is not None else "unreported")
    return dataclasses.replace(failure, diagnostics={
        "stage": exc.stage, "provider_code": code, "turn_identified": bool(exc.turn_id),
        "recent_items": list(exc.recent_items),
    })


def _classify_codex_failure(exc: BaseException) -> ProviderFailure:
    """Classify structured Codex limits. Only an exhausted quota with a known reset allows a retry."""
    failure = classify_failure(exc)
    if not isinstance(exc, CodexTurnError) or failure.cls not in ("usage_limit", "provider_error"):
        return failure
    info = _error_info_name(exc.error_info)
    # Account rate-limit windows are unrelated to an API key, project or organization spend cap.
    if info in SPEND_LIMIT_ERROR_INFOS:
        return ProviderFailure("usage_limit", failure.message, code=info, retryable=False)
    if failure.cls != "usage_limit" and info not in USAGE_LIMIT_ERROR_INFOS:
        return failure
    reset_at = usage_limit_reset_at(exc.rate_limits)
    return ProviderFailure("usage_limit", failure.message, code=info or failure.code, retryable=reset_at is not None,
                           reset_at=reset_at)


class _PendingRequest:
    __slots__ = ("event", "response")

    def __init__(self) -> None:
        self.event = threading.Event()
        self.response: Optional[Dict[str, Any]] = None


class CodexSeatSession:
    """`SeatSession` of one seat on a Codex instance (one turn at a time)."""

    def __init__(self, inst: InstanceSpec, seat: SeatRef, adapter: Any, caps: Capabilities) -> None:
        self._inst = inst
        self._seat = seat
        self._adapter = adapter
        self.caps = caps
        self._lock = threading.Lock()
        self._closed = False
        self._active: Optional[TurnInput] = None
        self._emit: Optional[Callable[[ProviderEvent], None]] = None
        self._turn_id = ""
        self._started = False
        self._cancel_requested = False
        self._pending: Dict[str, _PendingRequest] = {}

    # ------------------------------------------------------------------ turn
    def start_turn(self, inp: TurnInput, emit: Callable[[ProviderEvent], None]) -> None:
        """Run one turn to completion; emits events and exactly one `TurnTerminal`. Raises only before start."""
        unknown = sorted(k for k in inp.extras if k not in TURN_EXTRAS)
        if unknown:
            raise ValueError(f"{self._inst.driver}: unsupported turn extras {unknown}")
        with self._lock:
            if self._closed:
                raise RuntimeError("seat session is closed")
            if self._active is not None:
                raise RuntimeError("a turn is already active on this seat session")
            self._active, self._emit = inp, emit
            self._turn_id, self._started, self._cancel_requested = "", False, False
        terminal: Optional[TurnTerminal] = None
        try:
            out = self._adapter.run_turn(inp.prompt, **self._turn_kwargs(inp))
            out = dict(out) if isinstance(out, Mapping) else {}
            self._report_usage(out.get("usage"))
            terminal = TurnTerminal("completed", None, "reusable", details=out)
        except TurnCancelledError as exc:
            self._report_usage(exc.usage)
            status = exc.terminal_status if exc.terminal_status in ("cancelled", "interrupted") else "cancelled"
            terminal = TurnTerminal(status, None, "broken" if exc.outcome_unknown else "reusable", error=exc)
        except TurnTimeoutError as exc:
            self._report_usage(exc.usage)
            terminal = TurnTerminal("interrupted", classify_failure(exc), "broken" if exc.outcome_unknown else "reusable",
                                    error=exc)
        except Exception as exc:
            logger.debug("codex seat turn failed", exc_info=True)
            self._report_usage(getattr(exc, "usage", None))
            broken = isinstance(exc, SessionResumeError) or (isinstance(exc, TurnExecutionError) and exc.outcome_unknown)
            terminal = TurnTerminal("failed", codex_failure(exc), "broken" if broken else "reusable", error=exc)
        except BaseException as exc:
            terminal = TurnTerminal("failed", classify_failure(failure_message(exc) or type(exc).__name__), "broken",
                                    error=exc)
            raise
        finally:
            self._resolve_all("cancel", "closed", {"decision": "cancel", "cancelled": True,
                                                  "reason": "Turn ended before the request was answered"})
            with self._lock:
                self._active, self._emit = None, None
            if terminal is not None:
                emit(terminal)

    def _turn_kwargs(self, inp: TurnInput) -> Dict[str, Any]:
        extras = dict(inp.extras)
        # Our cancellation wrapper alone cannot establish ownership of the resumed session.
        if (extras.get("allow_error_recovery") is not True or not callable(extras.get("on_mutating_send"))
                or not callable(extras.get("confirm_failed_turn"))):
            extras.pop("allow_error_recovery", None)
            extras.pop("confirm_failed_turn", None)
        kwargs: Dict[str, Any] = {
            "room_id": inp.room_id, "seat_handle": inp.seat, "run_id": inp.run_id, "run_key": inp.run_key,
            "thread_id": inp.native_session_id, "workspace_path": inp.workspace_path, "model": inp.model,
            "effort": inp.effort, "access_mode": inp.access_mode, "timeout": inp.timeout_s,
            "idle_timeout": inp.idle_timeout_s, "on_turn_started": self._on_turn_started,
            "cancellation_requested": self._is_cancel_requested, "on_server_request": self._request_bridge(inp),
            **self._callbacks(),
            **extras,
            "compaction_strategy": compaction_strategy(self._inst),
            "on_mutating_send": self._guard_mutating_send(extras.get("on_mutating_send")),
        }
        window = context_profile(self._inst.config, inp.model).window_tokens
        if window is not None:
            kwargs["model_context_window"] = window
        if inp.max_timeout_s is not None and self.caps.timeout_policy.progress_deadline:
            kwargs["max_timeout"] = inp.max_timeout_s
        if self.caps.mcp_profile and inp.mcp_profile == "full":
            kwargs["mcp_profile"] = "full"  # `lean` is the adapter's default
        if inp.attachments:
            kwargs["attachment_inputs"] = [dict(a) for a in inp.attachments]
        return kwargs

    def _guard_mutating_send(self, on_mutating_send: Optional[Callable[[str], None]]) -> Callable[[str], None]:
        def guard(method: str) -> None:
            with self._lock:
                stopped_early = self._cancel_requested and not self._started
            if stopped_early:  # rule A.3/5: a Stop before TurnStarted never reaches the provider
                raise TurnCancelledError("Turn cancelled before the provider started it.")
            if on_mutating_send is not None:
                on_mutating_send(method)
        return guard

    def _on_turn_started(self, thread_id: str, turn_id: str) -> None:
        with self._lock:
            self._turn_id, self._started = str(turn_id or ""), True
            emit = self._emit
        if emit is not None:
            emit(TurnStarted(str(turn_id or ""), str(thread_id or "")))

    def _report_usage(self, raw: Any) -> None:
        emit = self._emit
        if emit is not None and isinstance(raw, Mapping) and raw:
            emit(UsageReport(normalize_usage(raw)))

    def _sink(self, event: ProviderEvent) -> None:
        emit = self._emit
        if emit is not None:
            emit(event)

    def _callbacks(self) -> Dict[str, Any]:
        sink = self._sink
        return {
            "on_delta": lambda full_text, _chunk: sink(TextSnapshot("assistant", full_text)),
            "on_thinking": lambda full_text, _chunk: sink(TextSnapshot("reasoning", full_text, reasoning=True)),
            "on_status": lambda activity: sink(ToolActivity("activity", activity, "active")),
            "on_session_bound": lambda session_id, transport: sink(SessionBound(str(session_id or ""),
                                                                                str(transport or ""))),
            "on_context_delivered": lambda: sink(ContextDelivered()),
        }

    def _request_bridge(self, inp: TurnInput) -> Optional[Callable[[Dict[str, Any]], Dict[str, Any]]]:
        if not (inp.interactive_requests and self.caps.runtime_requests):
            return None

        def on_request(req_info: Dict[str, Any]) -> Dict[str, Any]:
            request_id = f"req_{uuid.uuid4().hex[:16]}"
            pending = _PendingRequest()
            with self._lock:
                if self._cancel_requested or self._closed:
                    return {"decision": "cancel", "cancelled": True, "reason": "Cancelled by Stop"}
                self._pending[request_id] = pending
                emit = self._emit
            kind = str(req_info.get("kind") or "approval").strip().lower()
            if emit is not None:
                emit(RuntimeRequest(request_id, kind if kind in ("approval", "user_input") else "approval", dict(req_info)))
            if not pending.event.wait(timeout=max(0.05, float(inp.interaction_ttl_s))):
                self._resolve(request_id, "deny", "expired",
                              {"decision": "deny", "expired": True, "reason": "Interaction timed out (fail-closed)"})
            return dict(pending.response or {"decision": "deny"})

        return on_request

    def compact(self, inp: TurnInput, callbacks: TurnCallbacks, *, before_send: Callable[[str], None],
                slash_payload: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
        """One native context compaction (`thread/compact/start`) in the seat's current thread (`/compact`)."""
        if not self.caps.native_compact:
            raise ValueError(f"`{self._inst.instance_id}` has no native context compaction")
        # A cold resume can replace a historical fallback window. Leave the actual usage
        # untouched until the normal turn reports its own window on this connection.
        if (inp.extras.get("recheck_window") and inp.native_session_id and inp.model
                and self._adapter.is_thread_unloaded(inp.native_session_id, inp.model, inp.mcp_profile) is True):
            return {"thread_id": inp.native_session_id, "compact_skipped": True, "prompt_delivered": False}
        extras = {"slash_command": dict(slash_payload or {}), "on_mutating_send": before_send,
                  "automatic_compact": True}
        return run_turn(self, dataclasses.replace(inp, prompt="/compact", attachments=(), extras=extras), callbacks)

    def reset_warm_session(self, run_key: str) -> None:
        """Nothing to reset: follow-up turns resume the app-server thread, no per-seat process stays warm."""

    # ------------------------------------------------------------------ control
    def _is_cancel_requested(self) -> bool:
        if self._cancel_requested:
            return True
        inp = self._active
        return bool(inp is not None and inp.cancellation_requested is not None and inp.cancellation_requested())

    def steer(self, provider_turn_id: str, message: str) -> Dict[str, Any]:
        """Native `turn/steer` of the active turn (resolved by the adapter's active-turn registry)."""
        if not resolve_negotiable(self.caps.mid_turn_steering, None, ""):
            raise SteerUnsupported(f"`{self._inst.instance_id}` does not support native mid-turn steering")
        with self._lock:
            inp, started, turn_id, emit = self._active, self._started, self._turn_id, self._emit
        if inp is None or not started:
            raise RuntimeError("no started turn to steer")
        if provider_turn_id and provider_turn_id != turn_id:
            raise RuntimeError("the turn to steer is no longer active")
        res = self._adapter.steer_turn(room_id=inp.room_id, text=message, seat_handle=inp.seat, run_id=inp.run_id,
                                       expected_turn_id=turn_id)
        if emit is not None:
            emit(SteerUpdated(f"steer_{uuid.uuid4().hex[:16]}", "completed"))
        return dict(res) if isinstance(res, Mapping) else {}

    def interrupt(self, provider_turn_id: str = "", timeout: float = 15.0) -> bool:
        """Stop the active turn (rule A.3/5: before `TurnStarted` only marked locally). Returns True if sent."""
        with self._lock:
            inp, started, turn_id = self._active, self._started, self._turn_id
            if inp is None or (provider_turn_id and started and provider_turn_id != turn_id):
                return False
            self._cancel_requested = True
        self._resolve_all("cancel", "cancelled", {"decision": "cancel", "cancelled": True, "reason": "Cancelled by Stop"})
        if not started:
            return False
        return bool(self._adapter.cancel(inp.run_key))

    def respond(self, request_id: str, decision: str, answers: Optional[Mapping[str, Any]] = None, *,
                response: Optional[Mapping[str, Any]] = None) -> bool:
        """Answer a `RuntimeRequest`. `response` is the complete adapter answer (it wins over `answers`)."""
        if response is not None:
            payload: Dict[str, Any] = dict(response)
        else:
            payload = {"decision": str(decision)}
            if answers is not None:
                payload["answers"] = dict(answers)
        return self._resolve(request_id, str(decision), "answered", payload)

    def _resolve(self, request_id: str, decision: str, reason: str, payload: Dict[str, Any]) -> bool:
        with self._lock:
            pending = self._pending.pop(request_id, None)
            emit = self._emit
        if pending is None:
            return False
        pending.response = payload
        pending.event.set()
        if emit is not None:
            emit(RuntimeRequestResolved(request_id, decision, reason))
        return True

    def _resolve_all(self, decision: str, reason: str, payload: Dict[str, Any]) -> None:
        with self._lock:
            ids: Tuple[str, ...] = tuple(self._pending)
        for request_id in ids:
            self._resolve(request_id, decision, reason, dict(payload))

    def close(self) -> None:
        """Stop an active turn and release the session; the adapter itself stays owned by its instance."""
        with self._lock:
            self._closed = True
            active = self._active is not None
        if active:
            self.interrupt()
