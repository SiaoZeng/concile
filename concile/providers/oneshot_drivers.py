"""Native drivers of the one-process-per-turn CLIs (plan v1.1 task 3G): Claude Code, Hermes and Antigravity.

Each kind is a `driver_base.DriverBase` subclass registered in `registry._NATIVE_DRIVERS` (the one native-driver
mechanism of 3D-3F): it locates its CLI (`binary`), resolves its fail-closed access policy when the bound adapter
has no resolver (`default_access_policy`), declares its bound capabilities, builds its turn extras and opens its
own seat session. Steering and fork are the `DriverBase` defaults (live steering through the adapter's
`steer_turn`; none of these drivers forks a session immediately).

`OneShotSeatSession` is the turn lifecycle the three sessions share:

* `TurnStarted(run_key)` precedes all output (these CLIs report no turn id before output, `emits_turn_started`
  is off); a Stop before it is only marked locally (rule A.3/5).
* Text and reasoning arrive as `TextSnapshot`s carrying the full text so far; `on_status` becomes
  `ToolActivity`, `on_session_bound` `SessionBound`, `on_context_delivered` `ContextDelivered`.
* Approvals (`on_permission_request`) become `RuntimeRequest`s; the adapter thread waits for `respond()`, the
  TTL (deny, fail closed), `interrupt()` or `close()` (cancel). Every resolution emits `RuntimeRequestResolved`.
* `UsageReport` only when the provider reported token counts or a cost: Hermes (and AGY results without `usage`)
  leave the usage unknown, never zero.
* Exactly one `TurnTerminal` ends every started turn: completed, cancelled/interrupted (Stop or timeout) or failed
  with a `classify_failure`d `ProviderFailure` (Claude refines it from the CLI's structured limit data,
  `claude_failure`); open requests are resolved first.
* `emit` runs on the adapter's callback thread and must not block (rule A.3/3); an exception raised by `emit`
  propagates into the adapter (it aborts the turn).

Capabilities are the driver's declaration, never duck-typed adapter flags. Antigravity is one driver with two
transports: native `agy acp` (default) and the stream-json fallback, whose one-shot turns run on
`providers.transport.oneshot.OneShotStreamRunner` with the prompt on stdin; the bound adapter chose its transport
at construction (`supports_acp_transport`).
"""

from __future__ import annotations

import dataclasses
import threading
import uuid
from typing import Any, Callable, Dict, FrozenSet, Mapping, Optional, Tuple, Type

from concile.agy_adapter import find_agy_bin, resolve_agy_access_policy
from concile.claude_adapter import ClaudeTurnError, find_claude_bin, resolve_claude_access_policy
from concile.hermes_adapter import find_hermes_bin, resolve_hermes_access_policy
from concile.i18n import t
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
from concile.providers.driver_base import DriverBase
from concile.providers.drivers import DriverSpec
from concile.providers.failure import classify_failure, failure_message
from concile.providers.timeouts import TurnTimeoutError
from concile.providers.usage import normalize_usage
from concile.redaction import SessionResumeError, TurnCancelledError, TurnExecutionError

logger = get_logger(__name__)

_STEER_KEY = "supports_mid_turn_steering"


class _PendingRequest:
    __slots__ = ("event", "response")

    def __init__(self) -> None:
        self.event = threading.Event()
        self.response: Optional[Dict[str, Any]] = None


class OneShotSeatSession:
    """`SeatSession` of one seat over the instance's bound adapter (one turn at a time).

    Subclasses declare the accepted `EXTRAS`, their capabilities (`bound_capabilities`), their turn extras and
    the turn call (`_invoke`).
    """

    EXTRAS: FrozenSet[str] = frozenset()

    def __init__(self, kind: str, inst: InstanceSpec, seat: SeatRef, adapter: Any, caps: Capabilities) -> None:
        self._kind = kind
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

    @classmethod
    def bound_capabilities(cls, spec: DriverSpec, inst: InstanceSpec, adapter: Any) -> Capabilities:
        return spec.capabilities(inst.config)

    @staticmethod
    def turn_extras(caps: Capabilities, facts: Mapping[str, Any]) -> Dict[str, Any]:
        return {}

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
            self._mark_started(inp.run_key)
            if self._cancel_requested:  # interrupted between start_turn() and TurnStarted
                raise TurnCancelledError("Turn cancelled before the provider was called.")
            out = self._invoke(inp)
            out = dict(out) if isinstance(out, Mapping) else {}
            cost = out.get("cost_usd")  # same source order as the turn engine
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
            logger.debug("%s seat turn failed", self._kind, exc_info=True)
            usage = getattr(exc, "usage", None)
            self._report_usage(usage if isinstance(usage, dict) else None)
            broken = isinstance(exc, SessionResumeError) or (isinstance(exc, TurnExecutionError) and exc.outcome_unknown)
            terminal = TurnTerminal("failed", self._classify(exc), "broken" if broken else "reusable", error=exc)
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

    def _classify(self, exc: BaseException) -> ProviderFailure:
        """The failure of a failed turn; a driver with structured error data refines `classify_failure`."""
        return classify_failure(exc)

    def _validate_extras(self, inp: TurnInput) -> None:
        unknown = sorted(k for k in inp.extras if k not in self.EXTRAS)
        if unknown:
            raise ValueError(f"{self._kind}: unsupported turn extras {unknown}")

    def _invoke(self, inp: TurnInput) -> Any:
        raise NotImplementedError(f"`{self._kind}` seat session has no turn call")

    def _mark_started(self, turn_id: str) -> None:
        with self._lock:
            self._turn_id, self._started = turn_id, True
            emit = self._emit
        if emit is not None:
            emit(TurnStarted(turn_id))

    def _report_usage(self, raw: Any, cost_usd: Any = None) -> None:
        """Report the turn's usage only when the provider reported token counts or a cost (unknown != zero)."""
        emit = self._emit
        if emit is None:
            return
        usage = normalize_usage(raw, cost_usd=cost_usd)
        if usage.cost_usd is None and not any((usage.input_tokens, usage.output_tokens, usage.total_tokens,
                                               usage.cache_read_tokens, usage.cache_write_tokens,
                                               usage.reasoning_tokens)):
            return
        emit(UsageReport(usage))

    def _callbacks(self) -> Dict[str, Any]:
        def _emit(event: ProviderEvent) -> None:
            sink = self._emit
            if sink is not None:
                sink(event)

        def on_session_bound(session_id: str, transport: str) -> None:
            self._session_id = str(session_id or "")
            _emit(SessionBound(str(session_id or ""), str(transport or "")))

        return {
            "on_delta": lambda full, _chunk: _emit(TextSnapshot("assistant", full)),
            "on_thinking": lambda full, _chunk: _emit(TextSnapshot("reasoning", full, reasoning=True)),
            "on_status": lambda activity: _emit(ToolActivity("activity", activity, "active")),
            "on_session_bound": on_session_bound,
            "on_context_delivered": lambda: _emit(ContextDelivered()),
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

    def compact(self, inp: TurnInput, callbacks: TurnCallbacks, *, before_send: Callable[[str], None],
                slash_payload: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
        """One native context compaction turn (`/compact`); only drivers with `native_compact` have one."""
        raise ValueError(f"`{self._inst.instance_id}` has no native context compaction")

    def reset_warm_session(self, run_key: str) -> None:
        """Drop a warm follow-up process (after a compaction the next turn must start fresh); none by default."""

    # ------------------------------------------------------------------ control

    def steer(self, provider_turn_id: str, message: str) -> Dict[str, Any]:
        """Native mid-turn steering of the active turn; raises `SteerUnsupported` when the instance cannot."""
        if not resolve_negotiable(self.caps.mid_turn_steering, self._advertised(), _STEER_KEY):
            raise SteerUnsupported(f"`{self._inst.instance_id}` does not support native mid-turn steering")
        with self._lock:
            inp, started, turn_id, emit = self._active, self._started, self._turn_id, self._emit
        if inp is None or not started:
            raise RuntimeError("no started turn to steer")
        if provider_turn_id and provider_turn_id != turn_id:
            raise RuntimeError("the turn to steer is no longer active")
        res = self._adapter.steer_turn(message, run_key=inp.run_key, session_id=self._session_id)
        if emit is not None:
            emit(SteerUpdated(f"steer_{uuid.uuid4().hex[:16]}", "completed"))
        return dict(res) if isinstance(res, Mapping) else {}

    def _advertised(self) -> Optional[Mapping[str, Any]]:
        """The adapter's runtime capability map (`capabilities()`), or None when it has none or it fails."""
        if self.caps.mid_turn_steering in ("always", "never"):
            return None  # nothing to negotiate
        fn = getattr(self._adapter, "capabilities", None)
        if not callable(fn):
            return None
        try:
            caps = fn()
        except Exception:
            logger.debug("adapter capabilities() failed; treating capabilities as unknown", exc_info=True)
            return None
        return caps if isinstance(caps, Mapping) else None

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


def claude_failure(exc: BaseException) -> ProviderFailure:
    """`classify_failure` plus Claude Code's structured limit data (`ClaudeTurnError.limit_code`): a typed
    `usage_limit_reached` / `rate_limit` refusal or a rejected `rate_limit_event` window on a failed turn becomes
    `usage_limit` with the window's `resetsAt`. An uncertain outcome stays `outcome_unknown` (5D)."""
    failure = classify_failure(exc)
    if not isinstance(exc, ClaudeTurnError) or failure.cls not in ("usage_limit", "provider_error"):
        return failure
    if not exc.limit_code and failure.cls != "usage_limit":
        return failure
    return ProviderFailure("usage_limit", failure.message, code=exc.limit_code or failure.code, retryable=True,
                           reset_at=exc.reset_at)


class ClaudeSeatSession(OneShotSeatSession):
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

    def _classify(self, exc: BaseException) -> ProviderFailure:
        return claude_failure(exc)


class HermesSeatSession(OneShotSeatSession):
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


class AntigravitySeatSession(OneShotSeatSession):
    """Antigravity: one driver, two transports (native `agy acp` by default, stream-json as the fallback).

    Extras: `sidecar` (stateless read-only `/btw` sidecar), `add_dirs` (authorized room roots), `fork_session` / `strict_resume` (ACP only),
    `agent` (a named agent runs on the stream-json path), `warm` (stream-json warm follow-up process),
    `allow_slash_commands` (authorized native slash command).
    """

    EXTRAS = frozenset({"add_dirs", "agent", "allow_slash_commands", "fork_session", "strict_resume", "warm", "sidecar"})
    _broken_run_key = ""  # run key of this session's last turn when it ended `broken` (under `_lock`)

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
        if facts.get("add_dirs") and not facts.get("sidecar") and not facts.get("btw_fork"):
            out["add_dirs"] = facts["add_dirs"]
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
            if inp.guard_quiet_prompt:
                kwargs["guard_quiet_prompt"] = True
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
        """`/compact` in the seat's ACP session (strict resume); only the ACP transport has native compaction.

        `before_send(method)` runs before the compaction is sent (it may raise to abort, e.g. on Stop or a lost
        lease). A resumed ACP session that comes back different raises `SessionResumeError`.
        """
        if not self.caps.native_compact:
            raise ValueError(f"`{self._inst.instance_id}` has no native context compaction")
        extras = {"strict_resume": True, "allow_slash_commands": True}
        if inp.extras.get("add_dirs"):
            extras["add_dirs"] = inp.extras["add_dirs"]
        turn = dataclasses.replace(inp, prompt="/compact", attachments=(), extras=extras)
        before_send("agy/compact")
        out = run_turn(self, turn, callbacks)
        new_sid = str(out.get("thread_id") or "").strip()
        if not new_sid or new_sid != (inp.native_session_id or ""):
            raise SessionResumeError(
                f"AGY auto-compact returned unexpected session {new_sid!r} != {inp.native_session_id!r}")
        if out.get("compact_confirmed") is not True or out.get("transport") != "agy_acp_stdio":
            raise TurnExecutionError(t("compact.native_unconfirmed", None), outcome_unknown=True, thread_id=new_sid)
        return out

    def start_turn(self, inp: TurnInput, emit: Callable[[ProviderEvent], None]) -> None:
        """`OneShotSeatSession.start_turn`, remembering whether the turn ended `broken` (`reset_warm_session`)."""
        def _observe(event: ProviderEvent) -> None:
            if isinstance(event, TurnTerminal):
                with self._lock:
                    self._broken_run_key = inp.run_key if event.disposition == "broken" else ""
            emit(event)
        super().start_turn(inp, _observe)

    def reset_warm_session(self, run_key: str) -> None:
        """Retire the seat's warm provider state so its next turn starts fresh.

        stream-json: the warm follow-up process, after a compaction or a `broken` turn. `agy acp`: the seat's
        pooled client, only after a `broken` turn of this session; a native `/compact` (which opens its own
        session object for the reset) keeps it, because the agent compacts inside its ACP session.
        """
        with self._lock:
            broken = bool(run_key) and self._broken_run_key == run_key
        if self.caps.transport != "stream-json" and not broken:
            return
        reset = getattr(self._adapter, "reset_warm_session", None)
        if callable(reset):
            reset(run_key)


class _OneShotProviderDriver(DriverBase):
    """Native driver over a `OneShotSeatSession` class and the instance's bound adapter."""

    session_class: Type[OneShotSeatSession] = OneShotSeatSession

    def bound_capabilities(self, inst: InstanceSpec, adapter: Any) -> Capabilities:
        return self.session_class.bound_capabilities(self.spec, inst, adapter)

    def turn_extras(self, caps: Capabilities, facts: Mapping[str, Any]) -> Dict[str, Any]:
        return self.session_class.turn_extras(caps, facts)

    def open_session(self, inst: Any, seat: SeatRef) -> OneShotSeatSession:
        """A seat session over the adapter bound to the built instance (`registry.build_instance(adapter=...)`).

        Capabilities are resolved per session: the bound adapter's transport is its own runtime state.
        """
        adapter = self.bound_adapter(inst)
        return self.session_class(self.kind, inst.spec, seat, adapter, self.bound_capabilities(inst.spec, adapter))


class ClaudeProviderDriver(_OneShotProviderDriver):
    session_class = ClaudeSeatSession

    def binary(self, inst: InstanceSpec) -> Optional[str]:
        return find_claude_bin()

    def default_access_policy(self, inst: InstanceSpec, access_mode: str, *,
                              approval_bridge_enabled: bool) -> Dict[str, Any]:
        return resolve_claude_access_policy(access_mode, approval_bridge_enabled=approval_bridge_enabled)


class HermesProviderDriver(_OneShotProviderDriver):
    session_class = HermesSeatSession

    def binary(self, inst: InstanceSpec) -> Optional[str]:
        return find_hermes_bin()

    def default_access_policy(self, inst: InstanceSpec, access_mode: str, *,
                              approval_bridge_enabled: bool) -> Dict[str, Any]:
        return resolve_hermes_access_policy(access_mode)


class AntigravityProviderDriver(_OneShotProviderDriver):
    session_class = AntigravitySeatSession

    def binary(self, inst: InstanceSpec) -> Optional[str]:
        return find_agy_bin()

    def default_access_policy(self, inst: InstanceSpec, access_mode: str, *,
                              approval_bridge_enabled: bool) -> Dict[str, Any]:
        return resolve_agy_access_policy(access_mode)
