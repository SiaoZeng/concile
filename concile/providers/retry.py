"""Generic retry/backoff of failed provider turns (plan task 5D).

One `RetryPolicy` per instance: the driver's default (`DriverSpec.retry_default`), overridden field by field by
the instance's optional `retry` config (`key=value` lines, `parse_retry_lines`). The decision is pure:
`policy.decide(failure, attempt, now, facts=..., rand=...)` returns `Retry(delay_s)` or `GiveUp(reason)` from the
driver's `ProviderFailure` (`cls`, `retryable`, `reset_at`) and what the failed attempt already did
(`AttemptFacts`); the turn engine applies it in exactly one place (`turns.seat_turn.SeatTurn._invoke`).

Never retried, whatever the policy says (the order of the checks below):

* a cancellation (Stop, shutdown);
* a failure the driver did not mark `retryable` or whose class is not in `RETRYABLE_CLASSES`: auth and config
  errors (`access_blocked`, HTTP 401/403, a missing model), an uncertain outcome (`outcome_unknown`) and a lost
  session (`session_lost`, which the seat handles itself with its one full-history retry);
* an attempt with side effects: a mutating provider send, tool activity or a runtime request (approval);
* an attempt whose prompt (or part of it) reached the provider: delivery confirmed, output streamed, or a new
  native session created.

A provider reset time (`reset_at`, e.g. HTTP `Retry-After`) is honoured exactly; one beyond `max_delay_s` is not
waited for (`GiveUp("reset_too_far")`: a usage limit that resets in hours ends the turn, and the Autopilot stops
with the reset time). Otherwise the delay is `base_delay_s * 2**(attempt-1)` capped at `max_delay_s`, spread by
`jitter` (`rand` in [0, 1] is an input, so the decision stays deterministic in tests).

`wait_for_retry` is the cancellable wait: it wakes at once when the seat's Stop event is set and polls the
caller's other cancellation sources, so no waiting thread outlives a Stop.
"""

from __future__ import annotations

import math
import threading
import time
from dataclasses import dataclass, field, replace
from typing import Any, Callable, Dict, FrozenSet, List, Tuple, Union

from concile.providers.base import ProviderFailure

RETRY_CONFIG_KEY = "retry"

# Failure classes a policy may name. Never `session_lost` (the seat's own full-history retry), `outcome_unknown`
# (the turn may have had effects) or `access_blocked` (auth / policy refusal).
RETRYABLE_CLASSES: FrozenSet[str] = frozenset({"usage_limit", "provider_error", "timeout"})

MAX_ATTEMPTS_LIMIT = 5
MAX_BASE_DELAY_S = 60.0
# Upper bound of any single wait: the seat keeps its leases while it waits (see `SeatTurn._invoke`).
MAX_DELAY_LIMIT_S = 300.0

GIVE_UP_REASONS: Tuple[str, ...] = ("cancelled", "not_retryable", "side_effects", "prompt_delivered",
                                    "class_not_retried", "attempts_exhausted", "reset_too_far")


@dataclass(frozen=True)
class AttemptFacts:
    """What the failed attempt already did (the non-idempotent situations that forbid a retry)."""

    prompt_delivered: bool = False  # delivery confirmed, output streamed, or a new native session created
    side_effects: bool = False  # a mutating send, tool activity or a runtime request (approval / user input)
    cancelled: bool = False  # Stop / shutdown


@dataclass(frozen=True)
class Retry:
    delay_s: float
    attempt: int  # the number of the attempt that runs after the wait
    reason: str  # the failure class that is retried


@dataclass(frozen=True)
class GiveUp:
    reason: str  # one of GIVE_UP_REASONS


Decision = Union[Retry, GiveUp]


@dataclass(frozen=True)
class RetryPolicy:
    """How often and how long a seat turn retries a failed provider attempt (`max_attempts` counts the first)."""

    max_attempts: int = 1
    base_delay_s: float = 2.0
    max_delay_s: float = 60.0
    jitter: float = 0.2  # +/- fraction of the exponential delay
    classes: FrozenSet[str] = field(default_factory=lambda: frozenset({"usage_limit", "provider_error"}))

    def __post_init__(self) -> None:
        if isinstance(self.max_attempts, bool) or not isinstance(self.max_attempts, int) \
                or not 1 <= self.max_attempts <= MAX_ATTEMPTS_LIMIT:
            raise ValueError(f"max_attempts must be an integer from 1 to {MAX_ATTEMPTS_LIMIT}")
        for name, upper in (("base_delay_s", MAX_BASE_DELAY_S), ("max_delay_s", MAX_DELAY_LIMIT_S), ("jitter", 1.0)):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) \
                    or not 0.0 <= value <= upper:
                raise ValueError(f"{name} must be a number from 0 to {upper:g}")
        if self.base_delay_s > self.max_delay_s:
            raise ValueError("base_delay_s must not exceed max_delay_s")
        if not isinstance(self.classes, frozenset) or not self.classes <= RETRYABLE_CLASSES:
            raise ValueError(f"classes must be a subset of {sorted(RETRYABLE_CLASSES)}")

    @property
    def enabled(self) -> bool:
        return self.max_attempts > 1 and bool(self.classes)

    def decide(self, failure: ProviderFailure, attempt: int, now: float, *, facts: AttemptFacts = AttemptFacts(),
               rand: float = 0.5) -> Decision:
        """Retry attempt `attempt` (1-based, the one that just failed) of a turn, or give up. Pure.

        `now`: epoch seconds (the clock `failure.reset_at` is on); `rand` in [0, 1] places the jitter.
        """
        if facts.cancelled:
            return GiveUp("cancelled")
        if failure.cls not in RETRYABLE_CLASSES or not failure.retryable:
            return GiveUp("not_retryable")
        if facts.side_effects:
            return GiveUp("side_effects")
        if facts.prompt_delivered:
            return GiveUp("prompt_delivered")
        if failure.cls not in self.classes:
            return GiveUp("class_not_retried")
        if attempt >= self.max_attempts:
            return GiveUp("attempts_exhausted")
        if failure.reset_at is not None:
            wait = max(0.0, failure.reset_at - now)
            if wait > self.max_delay_s:
                return GiveUp("reset_too_far")
            return Retry(wait, attempt + 1, failure.cls)
        backoff = min(self.max_delay_s, self.base_delay_s * (2 ** (max(1, attempt) - 1)))
        spread = backoff * self.jitter * (2.0 * min(1.0, max(0.0, rand)) - 1.0)
        return Retry(min(self.max_delay_s, max(0.0, backoff + spread)), attempt + 1, failure.cls)


# --------------------------------------------------------------------------- per-instance config

_INT_KEYS = ("max_attempts",)
_FLOAT_KEYS = ("base_delay_s", "max_delay_s", "jitter")
_KEY_ORDER = (*_INT_KEYS, *_FLOAT_KEYS, "classes")


def _parse_value(key: str, raw: str) -> Any:
    if key in _INT_KEYS:
        if not raw.isdigit():
            raise ValueError(f"{key} must be an integer")
        return int(raw)
    if key in _FLOAT_KEYS:
        try:
            value = float(raw)
        except ValueError:
            raise ValueError(f"{key} must be a number") from None
        if not math.isfinite(value):
            raise ValueError(f"{key} must be a finite number")
        return value
    names = [c.strip() for c in raw.split(",") if c.strip()]
    unknown = sorted(set(names) - RETRYABLE_CLASSES)
    if unknown:
        raise ValueError(f"classes may name only {sorted(RETRYABLE_CLASSES)}, not {unknown}")
    return frozenset(names)


def _overrides(lines: Any) -> Dict[str, Any]:
    if not isinstance(lines, (list, tuple)) or not all(isinstance(x, str) for x in lines):
        raise ValueError("must be a list of `key=value` lines")
    out: Dict[str, Any] = {}
    for line in lines:
        if not line.strip():
            continue
        key, sep, raw = line.partition("=")
        key, raw = key.strip(), raw.strip()
        if not sep or key not in _KEY_ORDER:
            raise ValueError(f"lines must be `key=value` with a key of {list(_KEY_ORDER)}")
        if key in out:
            raise ValueError(f"names `{key}` twice")
        out[key] = _parse_value(key, raw)
    return out


def parse_retry_lines(kind: str, lines: Any, default: RetryPolicy) -> RetryPolicy:
    """The instance's policy: `default` with the overrides of its `retry` lines. Raises ValueError (`<kind>: retry ...`)."""
    try:
        return replace(default, **_overrides(lines))
    except ValueError as exc:
        raise ValueError(f"{kind}: {RETRY_CONFIG_KEY} {exc}") from None


def _format(value: Any) -> str:
    if isinstance(value, frozenset):
        return ",".join(sorted(value))
    return str(value) if isinstance(value, int) else f"{value:g}"


def normalize_retry_lines(kind: str, lines: Any, default: RetryPolicy) -> List[str]:
    """Validated canonical form of an instance's `retry` lines (only the overridden keys, in key order)."""
    parse_retry_lines(kind, lines, default)  # the merged policy must be valid, not only each line
    overrides = _overrides(lines)
    return [f"{key}={_format(overrides[key])}" for key in _KEY_ORDER if key in overrides]


# --------------------------------------------------------------------------- the cancellable wait


def wait_for_retry(delay_s: float, stop: threading.Event, cancelled: Callable[[], bool], *,
                   clock: Callable[[], float] = time.monotonic, poll_s: float = 0.1) -> bool:
    """Wait `delay_s` seconds before a retry. True: the full delay passed; False: cancelled (at once when `stop`
    is set; other sources that `cancelled()` reads are polled every `poll_s`)."""
    deadline = clock() + max(0.0, float(delay_s))
    while not cancelled():
        remaining = deadline - clock()
        if remaining <= 0:
            return True
        if stop.wait(min(poll_s, remaining)):
            return False
    return False
