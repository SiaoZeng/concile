"""The existing adapters exposed through the provider contract (strangler phase, plan task 3A).

`LegacyDriver` completes a declarative `drivers.DriverSpec` with what needs the adapter modules: a passive
version probe, model listing and seat sessions. `LegacySeatSession` drives one *unchanged* adapter
(`concile/*_adapter.py`) per seat through `SeatSession`: `TurnInput` becomes the adapter's `run_turn`
keyword arguments and the adapter callbacks become typed events.

Since 3B the turn engine runs every seat turn as `instance.open_session(seat)` + `run_turn()` (a blocking
`start_turn` that maps the events back to its callbacks) and reaches the other adapter operations through
the module functions below (`create_adapter`, `legacy_access_policy`, `legacy_steer`, `legacy_fork_session`,
`legacy_turn_extras`, `LegacySeatSession.compact`); the adapters move behind native sessions in 3D-3G.
Native sessions so far (3G): `ClaudeSeatSession`, `HermesSeatSession` and `AntigravitySeatSession` (both AGY
transports) own their capabilities, turn extras and turn call; `LegacyDriver.open_session` picks them.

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

import dataclasses
import threading
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, FrozenSet, List, Mapping, Optional, Tuple, Type

from concile.acp_adapter import AcpAdapter, find_acp_command, resolve_acp_access_policy
from concile.agy_adapter import AgyAdapter, find_agy_bin, resolve_agy_access_policy
from concile.claude_adapter import ClaudeCodeAdapter, find_claude_bin, resolve_claude_access_policy
from concile.codex_adapter import CodexAdapter, find_codex_bin, resolve_codex_access_policy
from concile.hermes_adapter import HermesAdapter, find_hermes_bin, resolve_hermes_access_policy
from concile.log import get_logger
from concile.pi_adapter import PiAdapter, find_pi_bin, resolve_pi_access_policy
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
    "pi": frozenset(),
    "acp": frozenset({"required_command", "strict_resume"}),
}

_BINARY_FINDERS: Mapping[str, Callable[[], Optional[str]]] = {
    "codex": find_codex_bin,
    "claude": find_claude_bin,
    "antigravity": find_agy_bin,
    "pi": find_pi_bin,
    "hermes": find_hermes_bin,
}


def adapter_capabilities(spec: DriverSpec, inst: InstanceSpec, adapter: Any) -> Capabilities:
    """Instance capabilities as the bound adapter really runs them.

    Drivers with a native seat session declare them (`_NativeSeatSession.bound_capabilities`); for the
    others the legacy adapter flags still override the declaration (strangler phase).
    """
    config = dict(inst.config)
    if adapter is None:
        return spec.capabilities(config)
    native = _NATIVE_SESSIONS.get(spec.kind)
    if native is not None:
        return native.bound_capabilities(spec, inst, adapter)
    caps = spec.capabilities(config)
    # Strangler phase: the flags the legacy turn engine read from the adapter object stay authoritative for
    # the bound adapter (they equal the declared capabilities for the real adapters).
    changes: Dict[str, Any] = {}
    if caps.mcp_profile and not getattr(adapter, "supports_mcp_profile", False):
        changes["mcp_profile"] = False
    if caps.timeout_policy.progress_deadline and not getattr(adapter, "supports_progress_timeout", False):
        changes["timeout_policy"] = dataclasses.replace(caps.timeout_policy, progress_deadline=False)
    return dataclasses.replace(caps, **changes) if changes else caps


def _advertised_capabilities(adapter: Any) -> Optional[Mapping[str, Any]]:
    """The adapter's runtime capability map (`capabilities()`), or None when it has none or it fails."""
    fn = getattr(adapter, "capabilities", None)
    if not callable(fn):
        return None
    try:
        caps = fn()
    except Exception:
        logger.debug("adapter capabilities() failed; treating capabilities as unknown", exc_info=True)
        return None
    return caps if isinstance(caps, Mapping) else None


def native_steering(caps: Capabilities, adapter: Any) -> bool:
    """Whether the instance can steer a running turn natively right now (negotiated `mid_turn_steering`)."""
    if caps.mid_turn_steering in ("always", "never"):  # nothing to negotiate: no runtime capability lookup
        return caps.mid_turn_steering == "always"
    return resolve_negotiable(caps.mid_turn_steering, _advertised_capabilities(adapter), _STEER_KEY)


def structured_interview_available(caps: Capabilities, adapter: Any) -> bool:
    """Whether the negotiated structured-interview capability is available on the adapter right now."""
    if caps.structured_interview == "never":
        return False
    probe = getattr(adapter, _INTERVIEW_KEY, None)
    advertised = {_INTERVIEW_KEY: bool(probe())} if callable(probe) else None
    return resolve_negotiable(caps.structured_interview, advertised, _INTERVIEW_KEY)


# --------------------------------------------------------------------------- adapters per instance


def create_adapter(
    spec: DriverSpec,
    inst: InstanceSpec,
    *,
    data_dir: Path,
    approval_bridge_enabled: bool,
    on_change: Callable[[], None],
    overlay: Optional[Mapping[str, str]] = None,
) -> Any:
    """A new legacy adapter for `inst` (the orchestrator owns and closes it).

    `overlay` is the instance's resolved env overlay (`providers.env.resolve_overlay`); only drivers with
    `env_overlay` take one (validation rejects `env` entries elsewhere).
    """
    env = dict(overlay) if overlay else None
    if env and not spec.env_overlay:
        raise ValueError(f"driver `{spec.kind}` applies no per-instance env overlay")
    if spec.kind == "antigravity":
        return AgyAdapter(data_dir=data_dir)
    if spec.kind == "codex":
        return CodexAdapter(approval_bridge_enabled=approval_bridge_enabled)
    if spec.kind == "claude":
        return ClaudeCodeAdapter(approval_bridge_enabled=approval_bridge_enabled)
    if spec.kind == "hermes":
        return HermesAdapter()
    if spec.kind == "pi":
        return PiAdapter(session_dir=str(data_dir / "pi_sessions"), **({"env": env} if env else {}))
    if isinstance(spec, AcpDriver):
        command = [inst.config["command"], *inst.config.get("args", [])] if inst.config.get("command") else None
        return AcpAdapter(spec.adapter_id(inst.config, inst.instance_id),
                          **({"command": command} if command else {}), **({"env": env} if env else {}),
                          on_commands_updated=lambda _commands: on_change(),
                          on_models_updated=lambda _models: on_change(),
                          approval_bridge_enabled=approval_bridge_enabled)
    raise ValueError(f"no legacy adapter for driver `{spec.kind}`")


def legacy_access_policy(spec: DriverSpec, inst: InstanceSpec, adapter: Any, access_mode: str, *,
                         approval_bridge_enabled: bool) -> Dict[str, Any]:
    """The raw access policy of `access_mode` on the instance (the adapter's resolver, else the module's)."""
    resolver = getattr(adapter, "resolve_access_policy", None)
    if callable(resolver):
        return dict(resolver(access_mode))
    if spec.kind == "antigravity":
        return resolve_agy_access_policy(access_mode)
    if spec.kind == "codex":
        return resolve_codex_access_policy(access_mode)
    if spec.kind == "claude":
        return resolve_claude_access_policy(access_mode, approval_bridge_enabled=approval_bridge_enabled)
    if spec.kind == "hermes":
        return resolve_hermes_access_policy(access_mode)
    if spec.kind == "pi":
        return resolve_pi_access_policy(access_mode)
    return resolve_acp_access_policy(spec.adapter_id(inst.config, inst.instance_id), access_mode,
                                     approval_bridge_enabled=approval_bridge_enabled)


def legacy_steer(spec: DriverSpec, adapter: Any, text: str, *, room_id: str, seat: str, run_id: str, run_key: str,
                 session_id: str, expected_turn_id: str = "") -> Dict[str, Any]:
    """Native live steering through the adapter: room-steer drivers resolve the seat themselves."""
    if spec.kind == "codex":
        steer_fn = getattr(adapter, "steer_turn", None)
        if callable(steer_fn):
            return steer_fn(room_id=room_id, text=text, seat_handle=seat, run_id=run_id,
                            expected_turn_id=expected_turn_id)
        return adapter.steer_room(room_id, text)
    return adapter.steer_turn(text, run_key=run_key, session_id=session_id)


def legacy_fork_session(spec: DriverSpec, adapter: Any, thread_id: str) -> str:
    """Fork a native session right away (`room_fork == "immediate"`); returns the new session id."""
    if spec.kind != "codex":
        raise ValueError(f"driver `{spec.kind}` cannot fork a session immediately")
    result = adapter.fork_thread(thread_id)
    thread = result.get("thread") or result
    new_tid = str(thread.get("id") or result.get("thread_id") or "").strip()
    if not new_tid or new_tid == thread_id:
        raise ValueError("Provider did not return a new thread ID.")
    return new_tid


def can_fork_session(spec: DriverSpec, adapter: Any) -> bool:
    return spec.kind == "codex" and callable(getattr(adapter, "fork_thread", None))


def schedule_adapter_id(spec: DriverSpec, inst: InstanceSpec) -> str:
    """Default instance whose adapter lists the native schedules of `inst` ('' = the instance itself)."""
    return spec.schedule_instance(inst.config)


# --------------------------------------------------------------------------- turn extras


def legacy_turn_extras(kind: str, caps: Capabilities, facts: Mapping[str, Any]) -> Dict[str, Any]:
    """Driver-specific `TurnInput.extras` from the turn engine's provider-neutral facts.

    Facts (all optional): `slash` (structured slash payload), `output_schema`, `goal_mode`, `budget_tokens`,
    `on_goal_event`, `on_mutating_send`, `max_budget_usd`, `fork_pending` (first turn after a room fork),
    `add_dirs`, `seat` (the seat config), `session_command` (ACP command wire name), `sidecar`, `btw_fork`,
    `native_slash`, `agent`, `warm`.
    """
    native = _NATIVE_SESSIONS.get(kind)
    if native is not None:
        return native.turn_extras(caps, facts)
    if kind == "codex":
        out: Dict[str, Any] = {"slash_command": facts.get("slash"), "goal_mode": bool(facts.get("goal_mode")),
                               "budget_tokens": facts.get("budget_tokens"),
                               "on_mutating_send": facts.get("on_mutating_send")}
        if facts.get("output_schema"):
            out["output_schema"] = facts["output_schema"]
        if facts.get("on_goal_event") is not None:
            out["on_goal_event"] = facts["on_goal_event"]
        return out
    if kind == "acp":
        command = facts.get("session_command")
        return {"required_command": command, "strict_resume": True} if command else {}
    return {}


# --------------------------------------------------------------------------- blocking turns with callbacks


@dataclasses.dataclass
class TurnCallbacks:
    """Legacy-style callbacks the turn engine registers for one blocking turn (all optional)."""

    on_delta: Optional[Callable[[str, str], None]] = None
    on_thinking: Optional[Callable[[str, str], None]] = None
    on_status: Optional[Callable[[str], None]] = None
    on_session_bound: Optional[Callable[[str, str], None]] = None
    on_context_delivered: Optional[Callable[[], None]] = None
    on_turn_started: Optional[Callable[[str, str], None]] = None  # (native session id, provider turn id)
    on_request: Optional[Callable[[Dict[str, Any]], Dict[str, Any]]] = None  # approvals / user input


def run_turn(session: "LegacySeatSession", inp: TurnInput, callbacks: TurnCallbacks) -> Dict[str, Any]:
    """Run one turn on `session`, dispatching its events to `callbacks`; returns the adapter result.

    The original exception of a non-completed turn is re-raised (the turn engine keeps its exception-based
    bookkeeping until 3D-3G). An exception raised by a callback aborts the turn and is re-raised the same way.
    """
    terminal: List[TurnTerminal] = []
    cb = callbacks

    def emit(event: ProviderEvent) -> None:
        if isinstance(event, TextSnapshot):
            fn = cb.on_thinking if event.reasoning else cb.on_delta
            if fn is not None:
                fn(event.text, "")
        elif isinstance(event, ToolActivity):
            if cb.on_status is not None:
                cb.on_status(event.label)
        elif isinstance(event, SessionBound):
            if cb.on_session_bound is not None:
                cb.on_session_bound(event.native_session_id, event.transport)
        elif isinstance(event, ContextDelivered):
            if cb.on_context_delivered is not None:
                cb.on_context_delivered()
        elif isinstance(event, TurnStarted):
            if cb.on_turn_started is not None and session.caps.emits_turn_started:
                cb.on_turn_started(event.native_session_id, event.provider_turn_id)
        elif isinstance(event, RuntimeRequest):
            if cb.on_request is not None:
                response = cb.on_request(dict(event.payload))
                session.respond(event.request_id, str((response or {}).get("decision") or "deny"), response=response)
        elif isinstance(event, TurnTerminal):
            terminal.append(event)

    session.start_turn(inp, emit)
    if not terminal:
        raise RuntimeError("seat session ended without a terminal event")
    end = terminal[-1]
    if end.error is not None:
        raise end.error
    if end.status != "completed":
        raise RuntimeError(f"seat turn ended as {end.status} without an error")
    return dict(end.details)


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
        return _NATIVE_SESSIONS.get(self.kind, LegacySeatSession)(self.spec, inst.spec, seat, adapter)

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
        unknown = sorted(k for k in extras if k not in self._allowed_extras())
        if unknown:
            raise ValueError(f"{kind}: unsupported turn extras {unknown}")

    def _allowed_extras(self) -> FrozenSet[str]:
        return _EXTRAS[self._spec.kind]

    def _mark_started(self, turn_id: str, native_session_id: str = "") -> None:
        with self._lock:
            self._turn_id, self._started = turn_id, True
            emit = self._emit
        if emit is not None:
            emit(TurnStarted(turn_id, native_session_id))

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
                self._mark_started(str(turn_id or ""), str(thread_id or ""))

            if inp.attachments:
                kwargs["attachment_inputs"] = [dict(a) for a in inp.attachments]
            return adapter.run_turn(
                inp.prompt, room_id=inp.room_id, seat_handle=inp.seat, run_id=inp.run_id, thread_id=sid,
                effort=inp.effort, on_turn_started=on_turn_started, cancellation_requested=self._is_cancel_requested,
                on_server_request=bridge, **kwargs, **extras,
            )
        if kind == "pi":
            return adapter.run_turn(inp.prompt, session_id=sid, effort=inp.effort, **kwargs)
        if kind == "acp":
            return adapter.run_turn(inp.prompt, session_id=sid, on_permission_request=bridge, **kwargs, **extras)
        raise ValueError(f"no legacy turn call for driver `{kind}`")

    def compact(self, inp: TurnInput, callbacks: TurnCallbacks, *, before_send: Callable[[str], None],
                slash_payload: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
        """One native context compaction turn (`/compact`) in the seat's current session (`native_compact`).

        `before_send(method)` runs before the compaction is sent (it may raise to abort, e.g. on Stop or a lost
        lease). The compaction must stay in `inp.native_session_id`; a resumed ACP session that comes back
        different raises `SessionResumeError`.
        """
        if not self.caps.native_compact:
            raise ValueError(f"`{self._inst.instance_id}` has no native context compaction")
        turn = dataclasses.replace(inp, prompt="/compact", attachments=())
        if self._spec.kind == "codex":
            extras = {"slash_command": dict(slash_payload or {}), "on_mutating_send": before_send}
            return run_turn(self, dataclasses.replace(turn, extras=extras), callbacks)
        raise ValueError(f"driver `{self._spec.kind}` has no compaction turn")

    def reset_warm_session(self, run_key: str) -> None:
        """Drop a warm follow-up process (after a compaction the next turn must start fresh); none by default."""

    # ------------------------------------------------------------------ control

    def _is_cancel_requested(self) -> bool:
        if self._cancel_requested:
            return True
        inp = self._active
        return bool(inp is not None and inp.cancellation_requested is not None and inp.cancellation_requested())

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


# --------------------------------------------------------------------------- native one-shot sessions (3G)


class _NativeSeatSession(LegacySeatSession):
    """A driver's own seat session (task 3G): its capabilities, turn extras and turn call, no kind switches.

    The turn lifecycle (TurnStarted, request bridge, Stop, exactly one TurnTerminal with a classified
    `ProviderFailure`) is the shared one of `LegacySeatSession`. Capabilities are the driver's declaration,
    never duck-typed adapter flags. Usage is reported only when the provider reported token counts or a
    cost: a provider without usage data leaves it unknown (no `UsageReport`), never zero.
    """

    EXTRAS: FrozenSet[str] = frozenset()

    @classmethod
    def bound_capabilities(cls, spec: DriverSpec, inst: InstanceSpec, adapter: Any) -> Capabilities:
        return spec.capabilities(inst.config)

    @staticmethod
    def turn_extras(caps: Capabilities, facts: Mapping[str, Any]) -> Dict[str, Any]:
        return {}

    def _allowed_extras(self) -> FrozenSet[str]:
        return self.EXTRAS

    def _report_usage(self, raw: Any, cost_usd: Any = None) -> None:
        emit = self._emit
        if emit is None:
            return
        usage = normalize_usage(raw, cost_usd=cost_usd)
        if usage.cost_usd is None and not any((usage.input_tokens, usage.output_tokens, usage.total_tokens,
                                               usage.cache_read_tokens, usage.cache_write_tokens,
                                               usage.reasoning_tokens)):
            return
        emit(UsageReport(usage))


class ClaudeSeatSession(_NativeSeatSession):
    """Claude Code (`claude -p` stream-json, one process per turn; `--resume` / `--fork-session`)."""

    EXTRAS = frozenset({"json_schema", "fork_session", "max_budget_usd", "add_dirs"})

    @staticmethod
    def turn_extras(caps: Capabilities, facts: Mapping[str, Any]) -> Dict[str, Any]:
        out: Dict[str, Any] = {"max_budget_usd": facts.get("max_budget_usd"), "add_dirs": facts.get("add_dirs")}
        if facts.get("fork_pending"):
            out["fork_session"] = True
        if facts.get("output_schema"):
            out["json_schema"] = facts["output_schema"]
        return out

    def _invoke(self, inp: TurnInput) -> Any:
        return self._adapter.run_turn(inp.prompt, session_id=inp.native_session_id, effort=inp.effort,
                                      on_permission_request=self._request_bridge(inp), **self._common_kwargs(inp),
                                      **dict(inp.extras))


class HermesSeatSession(_NativeSeatSession):
    """Hermes Agent (`hermes chat` stream-json, one process per turn; profiles and provider per seat)."""

    EXTRAS = frozenset({"profile", "hermes_provider"})

    @staticmethod
    def turn_extras(caps: Capabilities, facts: Mapping[str, Any]) -> Dict[str, Any]:
        seat = facts.get("seat") or {}
        out: Dict[str, Any] = {"profile": seat.get("profile") or None}
        provider = str(seat.get("hermes_provider") or "").strip()
        if provider:
            out["hermes_provider"] = provider
        return out

    def _invoke(self, inp: TurnInput) -> Any:
        return self._adapter.run_turn(inp.prompt, session_id=inp.native_session_id, effort=inp.effort,
                                      **self._common_kwargs(inp), **dict(inp.extras))


class AntigravitySeatSession(_NativeSeatSession):
    """Antigravity: one driver, two transports (native `agy acp` by default, stream-json as the fallback).

    The bound adapter chose its transport at construction (`supports_acp_transport`); everything else is the
    driver's declaration for that transport. Extras: `sidecar` (stateless read-only `/btw` sidecar, ACP only),
    `fork_session` / `strict_resume` (ACP only), `agent` (a named agent runs on the stream-json path),
    `warm` (stream-json warm follow-up process), `allow_slash_commands` (authorized native slash command).
    """

    EXTRAS = frozenset({"agent", "allow_slash_commands", "fork_session", "strict_resume", "warm", "sidecar"})

    @classmethod
    def bound_capabilities(cls, spec: DriverSpec, inst: InstanceSpec, adapter: Any) -> Capabilities:
        transport = "acp" if bool(getattr(adapter, "supports_acp_transport", False)) else "stream-json"
        caps = spec.capabilities({**dict(inst.config), "transport": transport})
        if caps.warm_followup and not callable(getattr(adapter, "run_warm_turn", None)):
            # A bound adapter without the warm stream-json route runs every follow-up as a one-shot turn.
            caps = dataclasses.replace(caps, warm_followup=False)
        return caps

    @staticmethod
    def turn_extras(caps: Capabilities, facts: Mapping[str, Any]) -> Dict[str, Any]:
        if facts.get("sidecar") and caps.transport == "acp":
            return {"sidecar": True}
        out: Dict[str, Any] = {"allow_slash_commands": bool(facts.get("native_slash"))}
        if caps.transport == "acp":
            out["fork_session"] = bool(facts.get("btw_fork"))
        if facts.get("agent"):
            out["agent"] = facts["agent"]
        elif facts.get("warm") and caps.warm_followup and not facts.get("sidecar"):
            out["warm"] = True
        return out

    def _validate_extras(self, inp: TurnInput) -> None:
        super()._validate_extras(inp)
        extras = inp.extras
        acp_route = self.caps.transport == "acp" and not extras.get("agent")
        if extras.get("sidecar") and (self.caps.transport != "acp" or len(extras) > 1):
            raise ValueError("antigravity: the stateless sidecar needs the ACP transport and takes no other extras")
        if not acp_route and (extras.get("fork_session") or extras.get("strict_resume")):
            raise ValueError("antigravity: `fork_session` / `strict_resume` need the ACP transport without `agent`")

    def _invoke(self, inp: TurnInput) -> Any:
        adapter, sid, extras = self._adapter, inp.native_session_id, dict(inp.extras)
        kwargs = self._common_kwargs(inp)
        if extras.pop("sidecar", False):
            for key in ("access_mode", "mcp_profile", "on_session_bound", "on_context_delivered"):
                kwargs.pop(key, None)
            return adapter.run_acp_stateless_sidecar(inp.prompt, effort=inp.effort or "medium", **kwargs)
        agent = str(extras.pop("agent", "") or "")
        warm = bool(extras.pop("warm", False))
        if self.caps.transport == "acp" and not agent:
            # Same precedence as the turn engine: native ACP first, `warm` only applies to stream-json.
            return adapter.run_acp_turn(inp.prompt, conversation_id=sid, effort=inp.effort,
                                        on_permission_request=self._request_bridge(inp), **kwargs, **extras)
        extras.pop("fork_session", None)
        extras.pop("strict_resume", None)
        if warm:
            return adapter.run_warm_turn(inp.prompt, session_key=inp.run_key, conversation_id=sid,
                                         fresh_session=not sid, effort=inp.effort, **kwargs, **extras)
        return adapter.run_turn(inp.prompt, conversation_id=sid, effort=inp.effort,
                                **({"agent": agent} if agent else {}), **kwargs, **extras)

    def compact(self, inp: TurnInput, callbacks: TurnCallbacks, *, before_send: Callable[[str], None],
                slash_payload: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
        """`/compact` in the seat's session: strict ACP resume, or a fresh stream-json process around it."""
        if not self.caps.native_compact:
            raise ValueError(f"`{self._inst.instance_id}` has no native context compaction")
        turn = dataclasses.replace(inp, prompt="/compact", attachments=())
        before_send("agy/compact")
        if self.caps.transport == "acp":
            out = run_turn(self, dataclasses.replace(turn, extras={"strict_resume": True, "allow_slash_commands": True}),
                           callbacks)
            new_sid = str(out.get("thread_id") or "").strip()
            if new_sid and new_sid != (inp.native_session_id or ""):
                raise SessionResumeError(
                    f"AGY auto-compact returned unexpected session {new_sid!r} != {inp.native_session_id!r}")
            return out
        self.reset_warm_session(inp.run_key)
        out = run_turn(self, dataclasses.replace(turn, extras={"allow_slash_commands": True}), callbacks)
        self.reset_warm_session(inp.run_key)
        return out

    def reset_warm_session(self, run_key: str) -> None:
        """Drop the warm stream-json follow-up process (after a compaction the next turn must start fresh)."""
        if self.caps.transport != "stream-json":
            return
        reset = getattr(self._adapter, "reset_warm_session", None)
        if callable(reset):
            reset(run_key)


# Drivers whose seats run a native session; the others still go through `LegacySeatSession._invoke`.
_NATIVE_SESSIONS: Mapping[str, Type[_NativeSeatSession]] = {
    "claude": ClaudeSeatSession,
    "hermes": HermesSeatSession,
    "antigravity": AntigravitySeatSession,
}
