"""The existing adapters exposed through the provider contract (strangler phase, plan task 3A).

`LegacyDriver` completes a declarative `drivers.DriverSpec` with what needs the adapter modules: a passive
version probe, model listing and seat sessions. `LegacySeatSession` drives one *unchanged* adapter
(`concile/*_adapter.py`) per seat through `SeatSession`: `TurnInput` becomes the adapter's `run_turn`
keyword arguments and the adapter callbacks become typed events.

The orchestrator does not use these wrappers yet (task 3B switches `_invoke_provider` to
`instance.open_session(seat).start_turn`); the adapters move behind native sessions in 3D-3G.

Event semantics of `LegacySeatSession.start_turn`:

* `TurnStarted` precedes all output. Codex reports its turn id (`on_turn_started`); the other adapters have
  no turn id before output, so `TurnStarted(run_key)` is emitted right before the adapter is called.
* Text and reasoning arrive as `TextSnapshot`s carrying the full text so far; `on_status` becomes
  `ToolActivity`, `on_session_bound` `SessionBound`, `on_context_delivered` `ContextDelivered`.
* Approvals / user input (`on_server_request` / `on_permission_request`) become `RuntimeRequest`; the adapter
  thread waits for `respond()`, the TTL (deny, fail closed), `interrupt()` or `close()` (cancel). Every
  resolution emits `RuntimeRequestResolved`.
* Exactly one `TurnTerminal` ends every started turn: completed, cancelled/interrupted (Stop or timeout) or
  failed with a classified `ProviderFailure`; open requests are resolved first.
* `emit` runs on the adapter's callback thread and must not block (rule A.3/3). An exception raised by
  `emit` propagates into the adapter like today's guard callbacks (it aborts the turn).
"""

from __future__ import annotations

import threading
import uuid
from typing import Any, Callable, Dict, FrozenSet, List, Mapping, Optional, Tuple

from concile.acp_adapter import find_acp_command
from concile.agy_adapter import find_agy_bin
from concile.claude_adapter import find_claude_bin
from concile.codex_adapter import find_codex_bin
from concile.hermes_adapter import find_hermes_bin
from concile.log import get_logger
from concile.pi_adapter import find_pi_bin
from concile.proc_utils import run_probe
from concile.providers.base import (
    Capabilities,
    ContextDelivered,
    InstanceSpec,
    ModelInfo,
    ProbeResult,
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
from concile.providers.compat import CompatTable, rate
from concile.providers.drivers import AcpDriver, DriverSpec
from concile.providers.failure import classify_failure, failure_message
from concile.providers.usage import normalize_usage
from concile.providers.timeouts import TurnTimeoutError
from concile.redaction import SessionResumeError, TurnCancelledError, TurnExecutionError, redact_text

logger = get_logger(__name__)

PROBE_TIMEOUT_S = 4.0
_STEER_KEY = "supports_mid_turn_steering"
_INTERVIEW_KEY = "supports_structured_interview"

# Driver-specific `TurnInput.extras` each adapter accepts (anything else is rejected before the turn starts).
_EXTRAS: Mapping[str, FrozenSet[str]] = {
    "codex": frozenset({"slash_command", "output_schema", "goal_mode", "budget_tokens", "on_goal_event",
                        "on_mutating_send"}),
    "claude": frozenset({"json_schema", "fork_session", "max_budget_usd", "add_dirs"}),
    "hermes": frozenset({"profile", "hermes_provider"}),
    "pi": frozenset(),
    "acp": frozenset({"required_command", "strict_resume"}),
    # `sidecar`: stateless read-only `/btw` sidecar; `warm`: stream-json warm follow-up process.
    "antigravity": frozenset({"agent", "allow_slash_commands", "fork_session", "strict_resume", "warm", "sidecar"}),
}

_BINARY_FINDERS: Mapping[str, Callable[[], Optional[str]]] = {
    "codex": find_codex_bin,
    "claude": find_claude_bin,
    "antigravity": find_agy_bin,
    "pi": find_pi_bin,
    "hermes": find_hermes_bin,
}


def adapter_capabilities(spec: DriverSpec, inst: InstanceSpec, adapter: Any) -> Capabilities:
    """Instance capabilities, with the antigravity transport taken from the bound adapter (its actual route)."""
    config = dict(inst.config)
    if spec.kind == "antigravity" and adapter is not None:
        config["transport"] = "acp" if bool(getattr(adapter, "supports_acp_transport", False)) else "stream-json"
    return spec.capabilities(config)


class LegacyDriver:
    """`ProviderDriver` over a `DriverSpec` and the existing adapter module of that driver."""

    def __init__(self, spec: DriverSpec) -> None:
        self.spec = spec
        self.kind = spec.kind
        self.label = spec.label
        self.multi_instance = spec.multi_instance
        self.credential_env = spec.credential_env

    def default_config(self) -> Dict[str, Any]:
        return self.spec.default_config()

    def validate_config(self, config: Mapping[str, Any]) -> Dict[str, Any]:
        return self.spec.validate_config(config)

    def capabilities(self, inst: InstanceSpec) -> Capabilities:
        return self.spec.capabilities(inst.config)

    def _binary(self, inst: InstanceSpec) -> Optional[str]:
        if isinstance(self.spec, AcpDriver):
            flavor = self.spec.flavor(inst.config)
            custom = [inst.config["command"], *inst.config.get("args", [])] if inst.config.get("command") else None
            argv = find_acp_command(flavor.adapter_id or inst.instance_id, command=custom)
            return argv[0] if argv else None
        return _BINARY_FINDERS[self.kind]()

    def probe(self, inst: InstanceSpec, *, compat_table: Optional[CompatTable] = None) -> ProbeResult:
        """Passive probe: locate the binary and rate `--version` (at most `PROBE_TIMEOUT_S`, never a session)."""
        binary = self._binary(inst)
        if not binary:
            return ProbeResult("unavailable", None, f"`{self.kind}` CLI not found")
        key = self.spec.compat_key(inst.config)
        if not key:
            return ProbeResult("ready", None)  # custom ACP agents are not rated and may not know `--version`
        proc = run_probe([binary, "--version"], driver=self.spec.credential_family(inst.config),
                         timeout=PROBE_TIMEOUT_S)
        if proc is None:
            return ProbeResult("unavailable", None, f"`{self.kind}` CLI did not answer `--version`")
        output = proc.stdout if (proc.stdout or "").strip() else proc.stderr
        rating = rate(key, output, compat_table)
        if not rating.startable:
            return ProbeResult("unsupported_version", rating.version, redact_text(rating.reason))
        return ProbeResult("ready", rating.version, redact_text(rating.reason))

    def open_session(self, inst: Any, seat: SeatRef) -> "LegacySeatSession":
        """A seat session over the adapter bound to the built instance (`registry.build_instance(adapter=...)`)."""
        adapter = getattr(inst, "adapter", None)
        if adapter is None:
            raise RuntimeError(f"instance `{inst.spec.instance_id}` has no bound adapter")
        return LegacySeatSession(self.spec, inst.spec, seat, adapter)

    def list_models(self, inst: Any, *, refresh: bool = False) -> List[ModelInfo]:
        adapter = getattr(inst, "adapter", None)
        if adapter is None:
            raise RuntimeError(f"instance `{inst.spec.instance_id}` has no bound adapter")
        out: List[ModelInfo] = []
        for entry in adapter.list_models(force_refresh=refresh) or []:
            if isinstance(entry, Mapping) and str(entry.get("id") or "").strip():
                mid = str(entry["id"]).strip()
                out.append(ModelInfo(mid, str(entry.get("label") or entry.get("name") or mid), dict(entry)))
        return out


class _PendingRequest:
    __slots__ = ("event", "response")

    def __init__(self) -> None:
        self.event = threading.Event()
        self.response: Optional[Dict[str, Any]] = None


class LegacySeatSession:
    """`SeatSession` driving one existing adapter for one seat (one turn at a time)."""

    def __init__(self, spec: DriverSpec, inst: InstanceSpec, seat: SeatRef, adapter: Any) -> None:
        self._spec = spec
        self._inst = inst
        self._seat = seat
        self._adapter = adapter
        self.caps = adapter_capabilities(spec, inst, adapter)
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
        self._validate_extras(inp)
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
            if not self.caps.emits_turn_started:
                self._mark_started(inp.run_key)
                if self._cancel_requested:  # interrupted between start_turn() and TurnStarted
                    raise TurnCancelledError("Turn cancelled before the provider was called.")
            out = self._invoke(inp)
            out = dict(out) if isinstance(out, Mapping) else {}
            cost = out.get("cost_usd")  # same source order as the turn engine (orchestrator_turns.py:2341-2343)
            if cost is None and isinstance(out.get("cost"), Mapping):
                cost = out["cost"].get("total")
            self._report_usage(out.get("usage"), cost)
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
            logger.debug("%s seat turn failed", self._spec.kind, exc_info=True)
            usage = getattr(exc, "usage", None)
            self._report_usage(usage if isinstance(usage, dict) else None)
            broken = isinstance(exc, SessionResumeError) or (isinstance(exc, TurnExecutionError) and exc.outcome_unknown)
            terminal = TurnTerminal("failed", classify_failure(exc), "broken" if broken else "reusable", error=exc)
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

    def _validate_extras(self, inp: TurnInput) -> None:
        kind, extras = self._spec.kind, inp.extras
        unknown = sorted(k for k in extras if k not in _EXTRAS[kind])
        if unknown:
            raise ValueError(f"{kind}: unsupported turn extras {unknown}")
        if kind != "antigravity":
            return
        acp_route = self.caps.transport == "acp" and not extras.get("agent")
        if extras.get("sidecar") and (self.caps.transport != "acp" or len(extras) > 1):
            raise ValueError("antigravity: the stateless sidecar needs the ACP transport and takes no other extras")
        if not acp_route and (extras.get("fork_session") or extras.get("strict_resume")):
            raise ValueError("antigravity: `fork_session` / `strict_resume` need the ACP transport without `agent`")

    def _mark_started(self, turn_id: str) -> None:
        with self._lock:
            self._turn_id, self._started = turn_id, True
            emit = self._emit
        if emit is not None:
            emit(TurnStarted(turn_id))

    def _report_usage(self, raw: Any, cost_usd: Any = None) -> None:
        emit = self._emit
        if emit is not None and (isinstance(raw, Mapping) and raw or cost_usd is not None):
            emit(UsageReport(normalize_usage(raw, cost_usd=cost_usd)))

    def _callbacks(self) -> Dict[str, Any]:
        def _emit(event: ProviderEvent) -> None:
            sink = self._emit
            if sink is not None:
                sink(event)

        def on_delta(full_text: str, _chunk: str) -> None:
            _emit(TextSnapshot("assistant", full_text))

        def on_thinking(full_text: str, _chunk: str) -> None:
            _emit(TextSnapshot("reasoning", full_text, reasoning=True))

        def on_status(activity: str) -> None:
            _emit(ToolActivity("activity", activity, "active"))

        def on_session_bound(session_id: str, transport: str) -> None:
            self._session_id = str(session_id or "")
            _emit(SessionBound(str(session_id or ""), str(transport or "")))

        def on_context_delivered() -> None:
            _emit(ContextDelivered())

        return {
            "on_delta": on_delta,
            "on_thinking": on_thinking,
            "on_status": on_status,
            "on_session_bound": on_session_bound,
            "on_context_delivered": on_context_delivered,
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

    def _common_kwargs(self, inp: TurnInput) -> Dict[str, Any]:
        kwargs: Dict[str, Any] = {
            "run_key": inp.run_key,
            "workspace_path": inp.workspace_path,
            "model": inp.model,
            "access_mode": inp.access_mode,
            "timeout": inp.timeout_s,
            "idle_timeout": inp.idle_timeout_s,
            **self._callbacks(),
        }
        if inp.max_timeout_s is not None and self.caps.timeout_policy.progress_deadline:
            kwargs["max_timeout"] = inp.max_timeout_s
        if self.caps.mcp_profile:
            kwargs["mcp_profile"] = inp.mcp_profile
        return kwargs

    def _invoke(self, inp: TurnInput) -> Any:
        adapter, kind, extras = self._adapter, self._spec.kind, dict(inp.extras)
        kwargs = self._common_kwargs(inp)
        bridge = self._request_bridge(inp)
        sid = inp.native_session_id
        if kind == "codex":
            def on_turn_started(thread_id: str, turn_id: str) -> None:
                self._session_id = str(thread_id or self._session_id)
                self._mark_started(str(turn_id or ""))

            if inp.attachments:
                kwargs["attachment_inputs"] = [dict(a) for a in inp.attachments]
            return adapter.run_turn(
                inp.prompt, room_id=inp.room_id, seat_handle=inp.seat, run_id=inp.run_id, thread_id=sid,
                effort=inp.effort, on_turn_started=on_turn_started, cancellation_requested=self._is_cancel_requested,
                on_server_request=bridge, **kwargs, **extras,
            )
        if kind == "claude":
            return adapter.run_turn(inp.prompt, session_id=sid, effort=inp.effort, on_permission_request=bridge,
                                    **kwargs, **extras)
        if kind == "hermes":
            return adapter.run_turn(inp.prompt, session_id=sid, effort=inp.effort, **kwargs, **extras)
        if kind == "pi":
            return adapter.run_turn(inp.prompt, session_id=sid, effort=inp.effort, **kwargs)
        if kind == "acp":
            return adapter.run_turn(inp.prompt, session_id=sid, on_permission_request=bridge, **kwargs, **extras)
        return self._invoke_antigravity(inp, kwargs, extras, bridge)

    def _invoke_antigravity(self, inp: TurnInput, kwargs: Dict[str, Any], extras: Dict[str, Any],
                            bridge: Optional[Callable[[Dict[str, Any]], Dict[str, Any]]]) -> Any:
        adapter, sid = self._adapter, inp.native_session_id
        if extras.pop("sidecar", False):
            for key in ("access_mode", "mcp_profile", "on_session_bound", "on_context_delivered"):
                kwargs.pop(key, None)
            return adapter.run_acp_stateless_sidecar(inp.prompt, effort=inp.effort or "medium", **kwargs)
        agent = str(extras.pop("agent", "") or "")
        warm = bool(extras.pop("warm", False))
        if self.caps.transport == "acp" and not agent:
            # Same precedence as the turn engine: native ACP first, `warm` only applies to stream-json.
            return adapter.run_acp_turn(inp.prompt, conversation_id=sid, effort=inp.effort,
                                        on_permission_request=bridge, **kwargs, **extras)
        extras.pop("fork_session", None)
        extras.pop("strict_resume", None)
        if warm:
            return adapter.run_warm_turn(inp.prompt, session_key=inp.run_key, conversation_id=sid,
                                         fresh_session=not sid, effort=inp.effort, **kwargs, **extras)
        return adapter.run_turn(inp.prompt, conversation_id=sid, effort=inp.effort,
                                **({"agent": agent} if agent else {}), **kwargs, **extras)

    # ------------------------------------------------------------------ control

    def _is_cancel_requested(self) -> bool:
        return self._cancel_requested

    def steer(self, provider_turn_id: str, message: str) -> Dict[str, Any]:
        """Native mid-turn steering of the active turn; raises `SteerUnsupported` when the instance cannot."""
        advertised = self._safe_capabilities()
        if not resolve_negotiable(self.caps.mid_turn_steering, advertised, _STEER_KEY):
            raise SteerUnsupported(f"`{self._inst.instance_id}` does not support native mid-turn steering")
        with self._lock:
            inp, started, turn_id, emit = self._active, self._started, self._turn_id, self._emit
        if inp is None or not started:
            raise RuntimeError("no started turn to steer")
        if provider_turn_id and provider_turn_id != turn_id:
            raise RuntimeError("the turn to steer is no longer active")
        if self._spec.kind == "codex":
            res = self._adapter.steer_turn(room_id=inp.room_id, text=message, seat_handle=inp.seat,
                                           run_id=inp.run_id, expected_turn_id=turn_id)
        else:
            res = self._adapter.steer_turn(message, run_key=inp.run_key, session_id=self._session_id)
        if emit is not None:
            emit(SteerUpdated(f"steer_{uuid.uuid4().hex[:16]}", "completed"))
        return dict(res) if isinstance(res, Mapping) else {}

    def _safe_capabilities(self) -> Optional[Mapping[str, Any]]:
        fn = getattr(self._adapter, "capabilities", None)
        if not callable(fn):
            return None
        try:
            caps = fn()
        except Exception:
            logger.debug("adapter capabilities() failed; treating capabilities as unknown", exc_info=True)
            return None
        return caps if isinstance(caps, Mapping) else None

    def structured_interview(self) -> bool:
        """Whether the negotiated structured-interview capability is available right now."""
        probe = getattr(self._adapter, _INTERVIEW_KEY, None)
        advertised = {_INTERVIEW_KEY: bool(probe())} if callable(probe) else None
        return resolve_negotiable(self.caps.structured_interview, advertised, _INTERVIEW_KEY)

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

    def respond(self, request_id: str, decision: str, answers: Optional[Mapping[str, Any]] = None) -> bool:
        payload: Dict[str, Any] = {"decision": str(decision)}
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
