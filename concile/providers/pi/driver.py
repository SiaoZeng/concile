"""Native `pi` driver and seat session (plan v1.1 task 3E, Anhang A.3).

`PiProviderDriver` completes the declarative `drivers.PiDriver` spec (capabilities, config, credentials) with
the passive version probe, model listing, access policy and seat sessions of a built instance. Every
instance (multi-instance, own env overlay per instance) owns one `concile.pi_adapter.PiAdapter`; it keeps
the warm `pi --mode rpc` processes of its seats until task 3J moves warm pools into a `SessionPool`.

`PiSeatSession` maps `TurnInput` onto `PiAdapter.run_turn` and the adapter callbacks onto typed events:

* `TurnStarted(run_key)` precedes all output (Pi reports no turn id before output, `emits_turn_started`
  is off); a Stop before it is only marked locally (rule A.3/5).
* Text and reasoning arrive as `TextSnapshot`s with the full text so far, tool and deadline notes as
  `ToolActivity`, the bound session as `SessionBound`, the accepted prompt as `ContextDelivered`.
* `UsageReport` carries the turn's usage: the sum over every assistant message of the turn
  (`protocol.PiTurnUsage`), also for cancelled, timed-out and failed turns.
* Exactly one `TurnTerminal` ends every started turn, failures classified by `classify_failure`.
* Pi asks no runtime questions (`runtime_requests` is off): the adapter answers extension dialogs with
  `cancelled` (fail closed), so `respond` never finds an open request.
"""

from __future__ import annotations

import threading
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional

from concile.log import get_logger
from concile.pi_adapter import PiAdapter
from concile.proc_utils import run_probe
from concile.providers.base import (
    Capabilities,
    ContextDelivered,
    InstanceSpec,
    ModelInfo,
    ProbeResult,
    ProviderEvent,
    SeatRef,
    SessionBound,
    SteerUpdated,
    TextSnapshot,
    ToolActivity,
    TurnInput,
    TurnStarted,
    TurnTerminal,
    UsageReport,
)
from concile.providers.compat import CompatTable, rate
from concile.providers.drivers import DriverSpec
from concile.providers.failure import classify_failure, failure_message
from concile.providers.pi.protocol import DRIVER, find_pi_bin, resolve_pi_access_policy
from concile.providers.timeouts import TurnTimeoutError
from concile.providers.usage import normalize_usage
from concile.redaction import SessionResumeError, TurnCancelledError, TurnExecutionError, redact_text

logger = get_logger(__name__)

PROBE_TIMEOUT_S = 4.0
SESSION_DIR_NAME = "pi_sessions"  # under the data dir: `pi --session-dir` of every instance


def create_adapter(inst: InstanceSpec, *, data_dir: Path, overlay: Optional[Mapping[str, str]] = None) -> PiAdapter:
    """The `PiAdapter` of one instance; `overlay` is its resolved env overlay (`providers.env.resolve_overlay`)."""
    if inst.driver != DRIVER:
        raise ValueError(f"not a `{DRIVER}` instance: {inst.instance_id!r}")
    return PiAdapter(session_dir=str(data_dir / SESSION_DIR_NAME), env=dict(overlay) if overlay else None)


class PiProviderDriver:
    """`ProviderDriver` of `pi` over its declarative spec and the instance's bound `PiAdapter`."""

    kind = DRIVER

    def __init__(self, spec: DriverSpec) -> None:
        if spec.kind != DRIVER:
            raise ValueError(f"PiProviderDriver needs the `{DRIVER}` spec, got `{spec.kind}`")
        self.spec = spec
        self.label = spec.label
        self.multi_instance = spec.multi_instance
        self.credential_env = spec.credential_env

    def default_config(self) -> Dict[str, Any]:
        return self.spec.default_config()

    def validate_config(self, config: Mapping[str, Any]) -> Dict[str, Any]:
        return self.spec.validate_config(config)

    def capabilities(self, inst: InstanceSpec) -> Capabilities:
        return self.spec.capabilities(inst.config)

    def probe(self, inst: InstanceSpec, *, compat_table: Optional[CompatTable] = None) -> ProbeResult:
        """Passive probe: locate `pi` and rate `--version` (at most `PROBE_TIMEOUT_S`, never a session)."""
        binary = find_pi_bin()
        if not binary:
            return ProbeResult("unavailable", None, f"`{DRIVER}` CLI not found")
        proc = run_probe([binary, "--version"], driver=self.spec.credential_family(inst.config),
                         timeout=PROBE_TIMEOUT_S)
        if proc is None:
            return ProbeResult("unavailable", None, f"`{DRIVER}` CLI did not answer `--version`")
        output = proc.stdout if (proc.stdout or "").strip() else proc.stderr
        rating = rate(self.spec.compat_key(inst.config), output, compat_table)
        status = "ready" if rating.startable else "unsupported_version"
        return ProbeResult(status, rating.version, redact_text(rating.reason))

    def open_session(self, inst: Any, seat: SeatRef) -> "PiSeatSession":
        """A seat session over the `PiAdapter` bound to the built instance (`registry.Instance`)."""
        adapter = getattr(inst, "adapter", None)
        if adapter is None:
            raise RuntimeError(f"instance `{inst.spec.instance_id}` has no bound adapter")
        return PiSeatSession(inst.spec, seat, adapter, self.capabilities(inst.spec))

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

    def access_policy(self, inst: Any, access_mode: str, *, approval_bridge_enabled: bool) -> Dict[str, Any]:
        """Raw access policy of `access_mode`: the bound adapter enforces it, so its resolver answers first."""
        resolver = getattr(inst.adapter, "resolve_access_policy", None)
        return dict(resolver(access_mode)) if callable(resolver) else resolve_pi_access_policy(access_mode)

    def turn_extras(self, caps: Capabilities, facts: Mapping[str, Any]) -> Dict[str, Any]:
        """Pi takes no driver-specific turn extras (no slash payload, schema, budget or fork)."""
        return {}


class PiSeatSession:
    """`SeatSession` of one seat on a `pi` instance (one turn at a time)."""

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

    # ------------------------------------------------------------------ turn

    def start_turn(self, inp: TurnInput, emit: Callable[[ProviderEvent], None]) -> None:
        """Run one turn to completion; emits events and exactly one `TurnTerminal`. Raises only before start."""
        if inp.extras:
            raise ValueError(f"{DRIVER}: unsupported turn extras {sorted(inp.extras)}")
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
            out = self._adapter.run_turn(inp.prompt, **self._turn_kwargs(inp))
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
            logger.debug("%s seat turn failed", DRIVER, exc_info=True)
            self._report_usage(getattr(exc, "usage", None))
            broken = isinstance(exc, SessionResumeError) or (isinstance(exc, TurnExecutionError) and exc.outcome_unknown)
            terminal = TurnTerminal("failed", classify_failure(exc), "broken" if broken else "reusable", error=exc)
        except BaseException as exc:
            terminal = TurnTerminal("failed", classify_failure(failure_message(exc) or type(exc).__name__), "broken",
                                    error=exc)
            raise
        finally:
            with self._lock:
                self._active, self._emit = None, None
            if terminal is not None:
                emit(terminal)

    def _turn_kwargs(self, inp: TurnInput) -> Dict[str, Any]:
        def _emit(event: ProviderEvent) -> None:
            sink = self._emit
            if sink is not None:
                sink(event)

        def on_session_bound(session_id: str, transport: str) -> None:
            self._session_id = str(session_id or "")
            _emit(SessionBound(str(session_id or ""), str(transport or "")))

        kwargs: Dict[str, Any] = {
            "run_key": inp.run_key,
            "workspace_path": inp.workspace_path,
            "session_id": inp.native_session_id,
            "model": inp.model,
            "effort": inp.effort,
            "access_mode": inp.access_mode,
            "timeout": inp.timeout_s,
            "idle_timeout": inp.idle_timeout_s,
            "on_delta": lambda full, _chunk: _emit(TextSnapshot("assistant", full)),
            "on_thinking": lambda full, _chunk: _emit(TextSnapshot("reasoning", full, reasoning=True)),
            "on_status": lambda activity: _emit(ToolActivity("activity", activity, "active")),
            "on_session_bound": on_session_bound,
            "on_context_delivered": lambda: _emit(ContextDelivered()),
        }
        if inp.max_timeout_s is not None and self.caps.timeout_policy.progress_deadline:
            kwargs["max_timeout"] = inp.max_timeout_s
        return kwargs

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

    # ------------------------------------------------------------------ control

    def steer(self, provider_turn_id: str, message: str) -> Dict[str, Any]:
        """Steer the active turn (`prompt` with `streamingBehavior: "steer"`, `mid_turn_steering == "always"`)."""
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

    def interrupt(self, provider_turn_id: str = "", timeout: float = 15.0) -> bool:
        """Stop the active turn (rule A.3/5: before `TurnStarted` only marked locally). Returns True if sent."""
        with self._lock:
            inp, started, turn_id = self._active, self._started, self._turn_id
            if inp is None or (provider_turn_id and started and provider_turn_id != turn_id):
                return False
            self._cancel_requested = True
        if not started:
            return False
        return bool(self._adapter.cancel(inp.run_key))

    def respond(self, request_id: str, decision: str, answers: Optional[Mapping[str, Any]] = None, *,
                response: Optional[Mapping[str, Any]] = None) -> bool:
        """Pi bridges no runtime requests (`runtime_requests` is off): there is never an open request."""
        return False

    def reset_warm_session(self, run_key: str) -> None:
        """Nothing to reset after a manual `/compact`: Pi compacts inside its session, the warm process stays valid."""

    def close(self) -> None:
        """Stop an active turn and release the session; the adapter itself stays owned by its instance."""
        with self._lock:
            self._closed = True
            active = self._active is not None
        if active:
            self.interrupt()
