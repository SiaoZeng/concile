"""Native drivers of the one-process-per-turn CLIs (plan v1.1 task 3G): Claude Code, Hermes and Antigravity.

Mechanism of task 3D: each kind registers a `LegacyDriver` subclass in `registry._NATIVE_DRIVERS` that owns
`bound_capabilities`, `open_session`, `turn_extras` and `access_policy` (steering / fork keep the generic driver
methods). The seat sessions reuse `LegacySeatSession`'s turn lifecycle (TurnStarted, request bridge, Stop, exactly
one `TurnTerminal` with a `classify_failure`d `ProviderFailure`) and add, per driver, the accepted extras, the turn
call and the capability declaration -- never duck-typed adapter flags. `Usage` is reported only when the provider
reported token counts or a cost; Hermes (and AGY results without `usage`) leave it unknown, never zero.

Antigravity is one driver with two transports: native `agy acp` (default) and the stream-json fallback, whose
one-shot turns run on `providers.transport.oneshot.OneShotStreamRunner` with the prompt on stdin.
"""

from __future__ import annotations

import dataclasses
from typing import Any, Callable, Dict, FrozenSet, Mapping, Optional, Type

from concile.agy_adapter import resolve_agy_access_policy
from concile.claude_adapter import resolve_claude_access_policy
from concile.hermes_adapter import resolve_hermes_access_policy
from concile.providers.base import Capabilities, InstanceSpec, SeatRef, TurnInput, UsageReport
from concile.providers.drivers import DriverSpec
from concile.providers.legacy_wrappers import LegacyDriver, LegacySeatSession, TurnCallbacks, run_turn
from concile.providers.usage import normalize_usage
from concile.redaction import SessionResumeError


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



class _OneShotProviderDriver(LegacyDriver):
    """Native driver over a `_NativeSeatSession` class (registered in `registry._NATIVE_DRIVERS`)."""

    kind = ""
    session_class: Type[_NativeSeatSession] = _NativeSeatSession

    def bound_capabilities(self, inst: InstanceSpec, adapter: Any) -> Capabilities:
        return self.session_class.bound_capabilities(self.spec, inst, adapter)

    def open_session(self, inst: Any, seat: SeatRef) -> _NativeSeatSession:
        adapter = getattr(inst, "adapter", None)
        if adapter is None:
            raise RuntimeError(f"instance `{inst.spec.instance_id}` has no bound adapter")
        # Resolved per session like the legacy wrapper did: the bound adapter's transport is its own runtime state.
        return self.session_class(self.spec, inst.spec, seat, adapter, caps=self.bound_capabilities(inst.spec, adapter))

    def turn_extras(self, caps: Capabilities, facts: Mapping[str, Any]) -> Dict[str, Any]:
        return self.session_class.turn_extras(caps, facts)

    def access_policy(self, inst: InstanceSpec, adapter: Any, access_mode: str, *,
                      approval_bridge_enabled: bool) -> Dict[str, Any]:
        resolver = getattr(adapter, "resolve_access_policy", None)
        if callable(resolver):
            return dict(resolver(access_mode))
        return self._default_access_policy(access_mode, approval_bridge_enabled=approval_bridge_enabled)

    def _default_access_policy(self, access_mode: str, *, approval_bridge_enabled: bool) -> Dict[str, Any]:
        raise NotImplementedError


class ClaudeProviderDriver(_OneShotProviderDriver):
    kind = "claude"
    session_class = ClaudeSeatSession

    def _default_access_policy(self, access_mode: str, *, approval_bridge_enabled: bool) -> Dict[str, Any]:
        return resolve_claude_access_policy(access_mode, approval_bridge_enabled=approval_bridge_enabled)


class HermesProviderDriver(_OneShotProviderDriver):
    kind = "hermes"
    session_class = HermesSeatSession

    def _default_access_policy(self, access_mode: str, *, approval_bridge_enabled: bool) -> Dict[str, Any]:
        return resolve_hermes_access_policy(access_mode)


class AntigravityProviderDriver(_OneShotProviderDriver):
    kind = "antigravity"
    session_class = AntigravitySeatSession

    def _default_access_policy(self, access_mode: str, *, approval_bridge_enabled: bool) -> Dict[str, Any]:
        return resolve_agy_access_policy(access_mode)


ONESHOT_DRIVERS = (ClaudeProviderDriver, HermesProviderDriver, AntigravityProviderDriver)
