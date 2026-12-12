"""Turn deadlines shared by every provider harness, and the timeout capability (plan T-10).

`ProgressDeadline` and `TurnTimeoutError` moved here from `concile.redaction` (a layering violation:
redaction is about secrets, not about turn deadlines). `concile.redaction` re-exports both names, so
existing imports keep working and `isinstance` checks see one class.

Stdlib only and free of `concile` imports: `concile.redaction` (and through it `concile.log`) imports
this module.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any, Dict, Optional, Tuple

__all__ = ["ProgressDeadline", "TimeoutPolicy", "TurnTimeoutError"]


@dataclass(frozen=True)
class TimeoutPolicy:
    """Which deadline parameters a driver honours (`Capabilities.timeout_policy`).

    ``idle_timeout``       the turn accepts ``idle_timeout`` (``0`` disables the idle freeze guard).
    ``progress_deadline``  the turn accepts ``max_timeout`` and runs a `ProgressDeadline` (soft deadline
                           extended while the provider makes progress, ``max_timeout == 0`` = unlimited).
                           Declared per driver (``DriverSpec.capabilities``); adapters carry no flag for it.
    """

    idle_timeout: bool = True
    progress_deadline: bool = False


class TurnTimeoutError(TimeoutError):
    """TimeoutError carrying any partial output and thread identity observed before expiry."""

    pause_autopilot: bool = False  # do not launch a follow-up wave until a human resumes

    def __init__(
        self,
        message: str,
        *,
        partial_text: str = "",
        partial_thinking: str = "",
        thread_id: str = "",
        turn_id: str = "",
        terminal_status: str = "interrupted",
        outcome_unknown: bool = False,
        usage: Optional[Dict[str, Any]] = None,
    ) -> None:
        super().__init__(message)
        self.partial_text = partial_text
        self.partial_thinking = partial_thinking
        self.thread_id = thread_id
        self.turn_id = turn_id
        self.terminal_status = terminal_status
        self.outcome_unknown = bool(outcome_unknown)
        self.usage: Dict[str, Any] = dict(usage) if isinstance(usage, dict) else {}


class ProgressDeadline:
    """Progress-aware soft/hard deadline tracker shared across all provider harnesses.

    Starts with `timeout` as the initial soft deadline and extends in bounded steps while
    within the idle budget:
    - `max_timeout is None`: no auto-extension (strict `timeout` cap).
    - `max_timeout == 0`: unlimited total duration (`hard_deadline = inf`).
    - `max_timeout > 0`: extends up to `max(timeout, max_timeout)`.
    - `idle_timeout is None`: defaults to `timeout`.
    - `idle_timeout == 0`: idle freeze-guard disabled (`active_idle_limit = inf`) for multi-day silent jobs.
    - `idle_timeout > 0`: enforces idle timeout (boosted 2x up to `1800 s` when `active_work=True`).
    """

    def __init__(
        self,
        timeout: int,
        idle_timeout: Optional[int] = None,
        max_timeout: Optional[int] = None,
        *,
        now: Optional[float] = None,
    ) -> None:
        self.eff_timeout = max(1, int(timeout))
        self.idle_unlimited = idle_timeout is not None and int(idle_timeout) <= 0
        if self.idle_unlimited:
            self.eff_idle = 0
        else:
            raw_idle = self.eff_timeout if idle_timeout is None else int(idle_timeout)
            self.eff_idle = max(1, min(raw_idle, self.eff_timeout))
        self.unlimited = max_timeout is not None and int(max_timeout) == 0
        if self.unlimited:
            self.eff_max_timeout = 0
        elif max_timeout is not None:
            self.eff_max_timeout = max(self.eff_timeout, int(max_timeout))
        else:
            self.eff_max_timeout = self.eff_timeout
        ts = time.monotonic() if now is None else float(now)
        self.start_ts = ts
        self.soft_deadline = ts + float(self.eff_timeout)
        self.hard_deadline = float("inf") if self.unlimited else ts + float(self.eff_max_timeout)

    def active_idle_limit(self, *, active_work: bool = False) -> float:
        if self.idle_unlimited:
            return float("inf")
        if (self.unlimited or self.eff_max_timeout > self.eff_timeout) and active_work:
            return min(1800.0, float(self.eff_idle) * 2.0)
        return float(self.eff_idle)

    def maybe_extend(
        self,
        now: float,
        last_activity: float,
        *,
        active_work: bool = False,
    ) -> Optional[Tuple[int, int]]:
        if now <= self.soft_deadline or (not self.unlimited and self.soft_deadline >= self.hard_deadline):
            return None
        idle_lim = self.active_idle_limit(active_work=active_work)
        if (now - last_activity) <= idle_lim:
            step_ext = min(1800.0, max(float(self.eff_timeout) * 0.5, 1.0))
            self.soft_deadline = (now + step_ext) if self.unlimited else min(self.hard_deadline, now + step_ext)
            elapsed_m = max(1, int(round((now - self.start_ts) / 60.0)))
            max_m = 0 if self.unlimited else max(1, int(round(self.eff_max_timeout / 60.0)))
            return elapsed_m, max_m
        return None

    @staticmethod
    def format_extension(label: str, ext_info: Tuple[int, int]) -> str:
        elapsed_m, max_m = ext_info
        cap = "unlimited" if max_m <= 0 else f"max {max_m}m"
        return f"{label}: active · timeout extended ({elapsed_m}m / {cap})"

    def check(
        self,
        now: float,
        last_activity: float,
        *,
        active_work: bool = False,
    ) -> Tuple[str, int, Optional[Tuple[int, int]]]:
        """Return `(kind, limit_s, ext_info)` where `kind` is `""`, `"total"`, or `"idle"`."""
        idle_lim = self.active_idle_limit(active_work=active_work)
        ext = self.maybe_extend(now, last_activity, active_work=active_work)
        if (now - last_activity) > idle_lim and (self.unlimited or now <= self.hard_deadline):
            return "idle", int(round(idle_lim)), ext
        if now > self.soft_deadline:
            return "total", int(round(max(self.eff_timeout, now - self.start_ts))), ext
        if (now - last_activity) > idle_lim:
            return "idle", int(round(idle_lim)), ext
        return "", 0, ext

    def remaining(self, now: float, last_activity: float, *, active_work: bool = False) -> float:
        idle_lim = self.active_idle_limit(active_work=active_work)
        return max(0.0, min(self.soft_deadline - now, idle_lim - (now - last_activity)))
