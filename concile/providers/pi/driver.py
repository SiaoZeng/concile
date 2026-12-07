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
* Exactly one `TurnTerminal` ends every started turn, failures classified by `classify_failure`. A `broken` one
  retires the seat's warm `pi --mode rpc` process (`reset_warm_session`, called by `base.run_turn`).
* Pi asks no runtime questions (`runtime_requests` is off): the adapter answers extension dialogs with
  `cancelled` (fail closed), so `respond` never finds an open request.
"""

from __future__ import annotations

import threading
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, Mapping, Optional

from concile.log import get_logger
from concile.pi_adapter import PiAdapter
from concile.providers.base import (
    Capabilities,
    ContextDelivered,
    InstanceSpec,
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
from concile.providers.driver_base import DriverBase
from concile.providers.drivers import DriverSpec
from concile.providers.failure import classify_failure, failure_message
from concile.providers.pi.protocol import DRIVER, find_pi_bin, resolve_pi_access_policy
from concile.providers.timeouts import TurnTimeoutError
from concile.providers.usage import normalize_usage
from concile.redaction import SessionResumeError, TurnCancelledError, TurnExecutionError

logger = get_logger(__name__)

SESSION_DIR_NAME = "pi_sessions"  # under the data dir: `pi --session-dir` of every instance


def create_adapter(inst: InstanceSpec, *, data_dir: Path, overlay: Optional[Mapping[str, str]] = None) -> PiAdapter:
    """The `PiAdapter` of one instance; `overlay` is its resolved env overlay (`providers.env.resolve_overlay`)."""
    if inst.driver != DRIVER:
        raise ValueError(f"not a `{DRIVER}` instance: {inst.instance_id!r}")
    return PiAdapter(session_dir=str(data_dir / SESSION_DIR_NAME), env=dict(overlay) if overlay else None)


class PiProviderDriver(DriverBase):
    """`ProviderDriver` of `pi` over its declarative spec and the instance's bound `PiAdapter`."""

    kind = DRIVER

    def __init__(self, spec: DriverSpec) -> None:
        if spec.kind != DRIVER:
            raise ValueError(f"PiProviderDriver needs the `{DRIVER}` spec, got `{spec.kind}`")
        super().__init__(spec)

    def binary(self, inst: InstanceSpec) -> Optional[str]:
        return find_pi_bin()

    def open_session(self, inst: Any, seat: SeatRef) -> "PiSeatSession":
        """A seat session over the `PiAdapter` bound to the built instance (`registry.Instance`)."""
        return PiSeatSession(inst.spec, seat, self.bound_adapter(inst), self.capabilities(inst.spec))

    def default_access_policy(self, inst: InstanceSpec, access_mode: str, *,
                              approval_bridge_enabled: bool) -> Dict[str, Any]:
        return resolve_pi_access_policy(access_mode)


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
        """Retire the warm `pi --mode rpc` process of the seat's Pi session (a `broken` turn, `base.run_turn`).

        Pi has no native compaction (it compacts inside its session), so nothing else calls this.
        """
        reset = getattr(self._adapter, "reset_warm_session", None)
        if self._session_id and callable(reset):
            reset(self._session_id)

    def close(self) -> None:
        """Stop an active turn and release the session; the adapter itself stays owned by its instance."""
        with self._lock:
            self._closed = True
            active = self._active is not None
        if active:
            self.interrupt()
