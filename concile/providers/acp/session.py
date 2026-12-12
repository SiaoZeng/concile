"""The ACP driver behind `Instance.open_session`: `AcpProviderDriver` and the native `AcpSeatSession`.

Every ACP instance (`opencode`, `acp` = flavor agy, `hermes_acp`, and custom agents configured with `command`,
`args`, `flavor=generic`) runs through this driver, with no adapter-flag overrides of the capabilities (they are
the flavor's declared ones).

`AcpSeatSession` drives the instance's bound `AcpAdapter` (which keeps one `AcpClient` per seat until the
SessionPool of task 3J) and maps its callbacks onto the provider events:

* `TurnStarted(run_key)` before the agent is called (ACP reports no turn id; rule A.3/5: Stop before that
  point is only marked locally), then `SessionBound`, `ContextDelivered`, `TextSnapshot`s with the full text
  so far, `ToolActivity` for tool / plan / deadline status lines.
* `session/request_permission` becomes a `RuntimeRequest(kind="approval")`, `elicitation/create` a
  `RuntimeRequest(kind="user_input")`; each is resolved by `respond()`, its TTL (deny, fail closed),
  `interrupt()` or the end of the turn (cancel), and emits `RuntimeRequestResolved`.
* `UsageReport` with the normalized `Usage` of the turn (prompt result usage + the last `usage_update`), and
  exactly one `TurnTerminal` (completed / cancelled / interrupted / failed with `classify_failure`).
"""

from __future__ import annotations

import threading
import uuid
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple

from concile.log import get_logger
from concile.providers.acp.adapter import AcpAdapter, find_acp_command
from concile.providers.acp.policy import resolve_acp_access_policy
from concile.providers.base import (
    Capabilities,
    ContextDelivered,
    InstanceSpec,
    ProviderEvent,
    RuntimeRequest,
    RuntimeRequestResolved,
    SeatRef,
    SessionBound,
    SteerUnsupported,
    SteerUpdated,
    TextSnapshot,
    ToolActivity,
    TurnInput,
    TurnStarted,
    TurnTerminal,
    UsageReport,
    resolve_negotiable,
)
from concile.providers.driver_base import DriverBase
from concile.providers.drivers import AcpDriver
from concile.providers.failure import classify_failure, failure_message
from concile.providers.timeouts import TurnTimeoutError
from concile.providers.usage import normalize_usage
from concile.redaction import SessionResumeError, TurnCancelledError, TurnExecutionError

logger = get_logger(__name__)

_STEER_KEY = "supports_mid_turn_steering"
# `TurnInput.extras` an ACP turn accepts: a session command (`/<agent command>`) runs only in the session that
# advertised it, hence the strict resume.
TURN_EXTRAS = frozenset({"required_command", "strict_resume"})
_REQUEST_KINDS = frozenset({"approval", "user_input"})


def acp_turn_extras(facts: Mapping[str, Any]) -> Dict[str, Any]:
    """`TurnInput.extras` of an ACP seat turn from the turn engine's provider-neutral facts."""
    command = facts.get("session_command")
    return {"required_command": command, "strict_resume": True} if command else {}


def _custom_command(inst: InstanceSpec) -> Optional[List[str]]:
    command = inst.config.get("command")
    return [str(command), *[str(a) for a in inst.config.get("args") or []]] if command else None


def create_acp_adapter(spec: AcpDriver, inst: InstanceSpec, *, approval_bridge_enabled: bool,
                       on_change: Callable[[], None], env: Optional[Mapping[str, str]] = None) -> AcpAdapter:
    """The adapter of an ACP instance: its flavor, its custom command and its resolved env overlay."""
    command = _custom_command(inst)
    return AcpAdapter(spec.adapter_id(inst.config, inst.instance_id), flavor=spec.flavor(inst.config).name,
                      **({"command": command} if command else {}), **({"env": dict(env)} if env else {}),
                      on_commands_updated=lambda _commands: on_change(), on_models_updated=lambda _models: on_change(),
                      approval_bridge_enabled=approval_bridge_enabled)


def _advertised(adapter: Any) -> Optional[Mapping[str, Any]]:
    """The adapter's runtime capability map (`capabilities()`), or None when unknown."""
    fn = getattr(adapter, "capabilities", None)
    if not callable(fn):
        return None
    try:
        caps = fn()
    except Exception:
        logger.debug("ACP adapter capabilities() failed; treating capabilities as unknown", exc_info=True)
        return None
    return caps if isinstance(caps, Mapping) else None


class AcpProviderDriver(DriverBase):
    """`ProviderDriver` of the generic ACP driver (spec: `drivers.AcpDriver`)."""

    spec: AcpDriver

    def binary(self, inst: InstanceSpec) -> Optional[str]:
        """The agent's CLI (flavor preset or the instance's custom `command`)."""
        argv = find_acp_command(self.spec.adapter_id(inst.config, inst.instance_id), command=_custom_command(inst),
                                flavor=self.spec.flavor(inst.config))
        return argv[0] if argv else None

    def open_session(self, inst: Any, seat: SeatRef) -> "AcpSeatSession":
        """A seat session over the adapter bound to the built instance (`registry.build_instance(adapter=...)`)."""
        return AcpSeatSession(inst.spec, seat, self.bound_adapter(inst), inst.capabilities)

    def default_access_policy(self, inst: InstanceSpec, access_mode: str, *,
                              approval_bridge_enabled: bool) -> Dict[str, Any]:
        """The flavor's fail-closed policy (keyed by the instance's adapter id)."""
        return resolve_acp_access_policy(self.spec.adapter_id(inst.config, inst.instance_id), access_mode,
                                         approval_bridge_enabled=approval_bridge_enabled)

    def turn_extras(self, caps: Capabilities, facts: Mapping[str, Any]) -> Dict[str, Any]:
        return acp_turn_extras(facts)


class _PendingRequest:
    __slots__ = ("event", "response")

    def __init__(self) -> None:
        self.event = threading.Event()
        self.response: Optional[Dict[str, Any]] = None


_CLOSED_ANSWER = {"decision": "cancel", "cancelled": True, "reason": "Turn ended before the request was answered"}
_STOP_ANSWER = {"decision": "cancel", "cancelled": True, "reason": "Cancelled by Stop"}


class AcpSeatSession:
    """`SeatSession` of one seat on an ACP instance (one turn at a time)."""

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
        self._session_id = ""
        self._pending: Dict[str, _PendingRequest] = {}

    # ------------------------------------------------------------------ turn

    def start_turn(self, inp: TurnInput, emit: Callable[[ProviderEvent], None]) -> None:
        """Run one turn to completion; emits events and exactly one `TurnTerminal`. Raises only before start."""
        unknown = sorted(k for k in inp.extras if k not in TURN_EXTRAS)
        if unknown:
            raise ValueError(f"acp: unsupported turn extras {unknown}")
        with self._lock:
            if self._closed:
                raise RuntimeError("seat session is closed")
            if self._active is not None:
                raise RuntimeError("a turn is already active on this seat session")
            self._active, self._emit = inp, emit
            self._turn_id, self._started, self._cancel_requested = "", False, False
            self._session_id = str(inp.native_session_id or "")
        terminal: Optional[TurnTerminal] = None
        try:
            terminal = self._run(inp)
        except BaseException as exc:
            terminal = TurnTerminal("failed", classify_failure(failure_message(exc) or type(exc).__name__), "broken",
                                    error=exc)
            raise
        finally:
            self._resolve_all("cancel", "closed", _CLOSED_ANSWER)
            with self._lock:
                self._active, self._emit = None, None
            if terminal is not None:
                emit(terminal)

    def _run(self, inp: TurnInput) -> TurnTerminal:
        """The turn; every `Exception` becomes the terminal event (rule A.3/2)."""
        try:
            self._mark_started(inp.run_key)
            if self._cancel_requested:  # interrupted between start_turn() and TurnStarted
                raise TurnCancelledError("Turn cancelled before the provider was called.")
            out = self._adapter.run_turn(inp.prompt, **self._turn_kwargs(inp))
            out = dict(out) if isinstance(out, Mapping) else {}
            self._report_usage(out.get("usage"))
            return TurnTerminal("completed", None, "reusable", details=out)
        except TurnCancelledError as exc:
            self._report_usage(exc.usage)
            status = exc.terminal_status if exc.terminal_status in ("cancelled", "interrupted") else "cancelled"
            return TurnTerminal(status, None, "broken" if exc.outcome_unknown else "reusable", error=exc)
        except TurnTimeoutError as exc:
            self._report_usage(exc.usage)
            return TurnTerminal("interrupted", classify_failure(exc), "broken" if exc.outcome_unknown else "reusable",
                                error=exc)
        except Exception as exc:
            logger.debug("ACP seat turn of %s failed", self._inst.instance_id, exc_info=True)
            usage = getattr(exc, "usage", None)
            self._report_usage(usage if isinstance(usage, dict) else None)
            broken = isinstance(exc, SessionResumeError) or (isinstance(exc, TurnExecutionError) and exc.outcome_unknown)
            return TurnTerminal("failed", classify_failure(exc), "broken" if broken else "reusable", error=exc)

    def _turn_kwargs(self, inp: TurnInput) -> Dict[str, Any]:
        kwargs: Dict[str, Any] = {
            "run_key": inp.run_key,
            "workspace_path": inp.workspace_path,
            "session_id": inp.native_session_id,
            "model": inp.model,
            "access_mode": inp.access_mode,
            "timeout": inp.timeout_s,
            "idle_timeout": inp.idle_timeout_s,
            "on_permission_request": self._request_bridge(inp),
            **self._callbacks(),
            **dict(inp.extras),
        }
        if inp.guard_quiet_prompt:
            kwargs["guard_quiet_prompt"] = True
        if inp.max_timeout_s is not None and self.caps.timeout_policy.progress_deadline:
            kwargs["max_timeout"] = inp.max_timeout_s
        return kwargs

    def _mark_started(self, turn_id: str) -> None:
        with self._lock:
            self._turn_id, self._started = turn_id, True
            emit = self._emit
        if emit is not None:
            emit(TurnStarted(turn_id))

    def _send(self, event: ProviderEvent) -> None:
        sink = self._emit
        if sink is not None:
            sink(event)

    def _report_usage(self, raw: Any) -> None:
        if isinstance(raw, Mapping) and raw:
            self._send(UsageReport(normalize_usage(raw)))

    def _callbacks(self) -> Dict[str, Any]:
        def on_session_bound(session_id: str, transport: str) -> None:
            self._session_id = str(session_id or "")
            self._send(SessionBound(self._session_id, str(transport or "")))

        return {
            "on_delta": lambda full_text, _chunk: self._send(TextSnapshot("assistant", full_text)),
            "on_thinking": lambda full_text, _chunk: self._send(TextSnapshot("reasoning", full_text, reasoning=True)),
            "on_status": lambda activity: self._send(ToolActivity("activity", activity, "active")),
            "on_session_bound": on_session_bound,
            "on_context_delivered": lambda: self._send(ContextDelivered()),
        }

    def _request_bridge(self, inp: TurnInput) -> Optional[Callable[[Dict[str, Any]], Dict[str, Any]]]:
        """Approvals (`session/request_permission`) and user input (`elicitation/create`) as `RuntimeRequest`s;
        None without `interactive_requests` (the client then denies / declines, fail closed)."""
        if not (inp.interactive_requests and self.caps.runtime_requests):
            return None

        def on_request(req_info: Dict[str, Any]) -> Dict[str, Any]:
            request_id = f"req_{uuid.uuid4().hex[:16]}"
            pending = _PendingRequest()
            with self._lock:
                if self._cancel_requested or self._closed:
                    return dict(_STOP_ANSWER)
                self._pending[request_id] = pending
            kind = str(req_info.get("kind") or "approval").strip().lower()
            self._send(RuntimeRequest(request_id, kind if kind in _REQUEST_KINDS else "approval", dict(req_info)))
            if not pending.event.wait(timeout=max(0.05, float(inp.interaction_ttl_s))):
                self._resolve(request_id, "deny", "expired",
                              {"decision": "deny", "expired": True, "reason": "Interaction timed out (fail-closed)"})
            return dict(pending.response or {"decision": "deny"})

        return on_request

    # ------------------------------------------------------------------ control

    def steer(self, provider_turn_id: str, message: str) -> Dict[str, Any]:
        """Native mid-turn steering of the active turn; raises `SteerUnsupported` when not negotiated."""
        if not resolve_negotiable(self.caps.mid_turn_steering, _advertised(self._adapter), _STEER_KEY):
            raise SteerUnsupported(f"`{self._inst.instance_id}` does not support native mid-turn steering")
        with self._lock:
            inp, started, turn_id = self._active, self._started, self._turn_id
        if inp is None or not started:
            raise RuntimeError("no started turn to steer")
        if provider_turn_id and provider_turn_id != turn_id:
            raise RuntimeError("the turn to steer is no longer active")
        res = self._adapter.steer_turn(message, run_key=inp.run_key, session_id=self._session_id)
        self._send(SteerUpdated(f"steer_{uuid.uuid4().hex[:16]}", "completed"))
        return dict(res) if isinstance(res, Mapping) else {}

    def interrupt(self, provider_turn_id: str = "", timeout: float = 15.0) -> bool:
        """Stop the active turn (rule A.3/5: before `TurnStarted` only marked locally). Returns True if sent."""
        with self._lock:
            inp, started, turn_id = self._active, self._started, self._turn_id
            if inp is None or (provider_turn_id and started and provider_turn_id != turn_id):
                return False
            self._cancel_requested = True
        self._resolve_all("cancel", "cancelled", _STOP_ANSWER)
        return bool(started and self._adapter.cancel(inp.run_key))

    def respond(self, request_id: str, decision: str, answers: Optional[Mapping[str, Any]] = None, *,
                response: Optional[Mapping[str, Any]] = None) -> bool:
        """Answer a `RuntimeRequest`. `response` is the complete bridge answer (it wins over `answers`)."""
        payload: Dict[str, Any] = dict(response) if response is not None else {"decision": str(decision)}
        if response is None and answers is not None:
            payload["answers"] = dict(answers)
        return self._resolve(request_id, str(decision), "answered", payload)

    def _resolve(self, request_id: str, decision: str, reason: str, payload: Mapping[str, Any]) -> bool:
        with self._lock:
            pending = self._pending.pop(request_id, None)
        if pending is None:
            return False
        pending.response = dict(payload)
        pending.event.set()
        self._send(RuntimeRequestResolved(request_id, decision, reason))
        return True

    def _resolve_all(self, decision: str, reason: str, payload: Mapping[str, Any]) -> None:
        with self._lock:
            ids: Tuple[str, ...] = tuple(self._pending)
        for request_id in ids:
            self._resolve(request_id, decision, reason, payload)

    def reset_warm_session(self, run_key: str) -> None:
        """Retire the seat's warm `AcpClient` (a `broken` turn: uncertain outcome, lost session, timeout mid-turn),
        so its next turn starts on a fresh agent process. ACP instances have no native compaction, so a manual
        `/compact` never calls this."""
        self._adapter.reset_warm_session(run_key)

    def close(self) -> None:
        """Stop an active turn and release the session; the adapter itself stays owned by its instance."""
        with self._lock:
            self._closed = True
            active = self._active is not None
        if active:
            self.interrupt()

