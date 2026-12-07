"""`SeatSession` of the OpenAI-compatible HTTP driver: one streamed completion per turn as contract events.

Event order of `start_turn`: `TurnStarted(run_key)` (the endpoint has no turn id), `TextSnapshot`s with the
full answer / thinking text so far, at most one `UsageReport`, then exactly one `TurnTerminal`:

* completed  -> `details` is the runtime's turn result (`response`, `thinking`, `usage`, `model`, ...)
* cancelled  -> Stop, `interrupt()`, `close()` or `cancellation_requested` closed the connection
* interrupted -> a turn deadline closed the connection (`ProviderFailure` class `timeout`)
* failed     -> HTTP / network / protocol failure: `_failure` (status 429 -> `usage_limit`, `Retry-After` -> `reset_at`),
                with the code (`auth`, `http_<status>`, `network`, `protocol`, `no_model`) and retryability

The disposition is always `reusable`: there is no provider session that a failure could break. No steering,
no runtime requests (no tools, so nothing to approve).
"""

from __future__ import annotations

import dataclasses
import threading
from typing import Any, Callable, Dict, Mapping, Optional

from concile.log import get_logger
from concile.providers.base import (
    Capabilities,
    InstanceSpec,
    ProviderEvent,
    ProviderFailure,
    SeatRef,
    SteerUnsupported,
    TextSnapshot,
    ToolActivity,
    TurnInput,
    TurnStarted,
    TurnTerminal,
    UsageReport,
)
from concile.providers.failure import classify_failure, failure_message
from concile.providers.openai_http.runtime import HttpTurnError, OpenAIHttpRuntime
from concile.providers.timeouts import TurnTimeoutError
from concile.providers.usage import normalize_usage
from concile.redaction import TurnCancelledError

logger = get_logger(__name__)


def _failure(exc: BaseException) -> ProviderFailure:
    """Classify from the HTTP status (429 is a usage limit whatever the localized message says), else generic."""
    failure = classify_failure(exc, reset_at=getattr(exc, "reset_at", None))
    if isinstance(exc, HttpTurnError):
        cls = "usage_limit" if exc.status == 429 else failure.cls
        return dataclasses.replace(failure, cls=cls, code=exc.code, retryable=exc.retryable or failure.retryable)
    return failure


class OpenAIHttpSeatSession:
    """One seat on an OpenAI-compatible HTTP instance (one turn at a time)."""

    def __init__(self, inst: InstanceSpec, seat: SeatRef, runtime: OpenAIHttpRuntime, caps: Capabilities) -> None:
        self._inst = inst
        self._seat = seat
        self._runtime = runtime
        self.caps = caps
        self._lock = threading.Lock()
        self._active: Optional[TurnInput] = None
        self._emit: Optional[Callable[[ProviderEvent], None]] = None
        self._cancel_requested = False
        self._closed = False

    def start_turn(self, inp: TurnInput, emit: Callable[[ProviderEvent], None]) -> None:
        """Run one turn to completion; emits exactly one `TurnTerminal`. Raises only before the turn starts."""
        if inp.extras:
            raise ValueError(f"{self._inst.driver}: unsupported turn extras {sorted(inp.extras)}")
        with self._lock:
            if self._closed:
                raise RuntimeError("seat session is closed")
            if self._active is not None:
                raise RuntimeError("a turn is already active on this seat session")
            self._active, self._emit, self._cancel_requested = inp, emit, False
        turn = dataclasses.replace(inp, cancellation_requested=self._cancellation_check(inp))
        terminal: Optional[TurnTerminal] = None
        try:
            emit(TurnStarted(inp.run_key))
            out = self._runtime.run_turn(
                turn,
                on_text=lambda text: emit(TextSnapshot("assistant", text)),
                on_thinking=lambda text: emit(TextSnapshot("reasoning", text, reasoning=True)),
                on_activity=lambda label: emit(ToolActivity("activity", label, "active")),
            )
            self._report_usage(emit, out.get("usage"))
            terminal = TurnTerminal("completed", None, "reusable", details=out)
        except TurnCancelledError as exc:
            self._report_usage(emit, exc.usage)
            terminal = TurnTerminal("cancelled", None, "reusable", error=exc)
        except TurnTimeoutError as exc:
            self._report_usage(emit, exc.usage)
            terminal = TurnTerminal("interrupted", classify_failure(exc), "reusable", error=exc)
        except Exception as exc:
            logger.debug("%s seat turn failed", self._inst.instance_id, exc_info=True)
            usage = getattr(exc, "usage", None)
            self._report_usage(emit, usage if isinstance(usage, Mapping) else None)
            terminal = TurnTerminal("failed", _failure(exc), "reusable", error=exc)
        except BaseException as exc:
            terminal = TurnTerminal("failed", classify_failure(failure_message(exc) or type(exc).__name__), "reusable",
                                    error=exc)
            raise
        finally:
            with self._lock:
                self._active, self._emit = None, None
            if terminal is not None:
                emit(terminal)

    def _cancellation_check(self, inp: TurnInput) -> Callable[[], bool]:
        outer = inp.cancellation_requested

        def _requested() -> bool:
            return self._cancel_requested or bool(outer is not None and outer())

        return _requested

    @staticmethod
    def _report_usage(emit: Callable[[ProviderEvent], None], raw: Any) -> None:
        if isinstance(raw, Mapping) and raw:
            emit(UsageReport(normalize_usage(raw)))

    def steer(self, provider_turn_id: str, message: str) -> Dict[str, Any]:
        raise SteerUnsupported(f"`{self._inst.instance_id}` does not support native mid-turn steering")

    def interrupt(self, provider_turn_id: str = "", timeout: float = 15.0) -> bool:
        """Close the active turn's connection. Returns True when a running request was aborted."""
        with self._lock:
            inp = self._active
            if inp is None or (provider_turn_id and provider_turn_id != inp.run_key):
                return False
            self._cancel_requested = True
        return self._runtime.cancel(inp.run_key)

    def respond(self, request_id: str, decision: str, answers: Optional[Mapping[str, Any]] = None, *,
                response: Optional[Mapping[str, Any]] = None) -> bool:
        """No runtime requests are ever emitted (no tools), so there is nothing to answer."""
        return False

    def reset_warm_session(self, run_key: str) -> None:
        """Nothing to reset: every turn is an independent HTTP request without a warm process."""

    def close(self) -> None:
        with self._lock:
            self._closed = True
            active = self._active is not None
        if active:
            self.interrupt()
