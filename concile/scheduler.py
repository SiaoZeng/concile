"""Persistent SQLite-backed timer & cron scheduler for Concile (Spec v2 §3.1 #6, P1-C3, Plan C.4).

Pure Python 3.9+ standard library — zero external runtime dependencies.
Backed by `EventLog`'s `schedules` table using SQLite `BEGIN IMMEDIATE` atomic
compare-and-advance claiming so at most one worker/scheduler executes any slot.
"""

from __future__ import annotations

import calendar
from contextlib import contextmanager
import json
import math
import os
import re
import sqlite3
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, FrozenSet, List, Optional, Sequence, Tuple

from concile.event_log import EventLog
from concile.i18n import resolve_locale, t, use_locale
from concile.redaction import (
    normalize_seat_handle,
    redact_nested,
    redact_text,
    truncate_text,
    validate_id,
)

VALID_SCHEDULE_KINDS = frozenset({"once", "cron"})
VALID_MISSED_POLICIES = frozenset({"coalesce_one", "skip_missed"})
VALID_SCHEDULE_STATUSES = frozenset({
    "active",
    "paused",
    "completed",
    "cancelled",
    "expired",
    "budget_limited",
    "policy_blocked",
    "claimed",
    "dispatching",
    "needs_reconcile",
})
NON_TERMINAL_SCHEDULE_STATUSES = frozenset({
    "active",
    "paused",
    "budget_limited",
    "policy_blocked",
    "claimed",
    "dispatching",
    "needs_reconcile",
})

MAX_SCHEDULE_PROMPT_CHARS = 32_000
_MAX_CRON_SEARCH_YEARS = 8
_RELATIVE_DELAY_RE = re.compile(
    r"^(?:in\s+)?\+?(?P<num>\d+(?:\.\d+)?)\s*(?P<unit>s|sec|secs|second|seconds|m|min|mins|minute|minutes|h|hr|hrs|hour|hours|d|day|days)$",
    re.IGNORECASE,
)
_EPOCH_RE = re.compile(r"^\d+(?:\.\d+)?$")
_EXEC_OWNER_RE = re.compile(r"^[a-z0-9][a-z0-9._:-]{0,63}$")

_UNIT_SECONDS = {
    "s": 1.0,
    "sec": 1.0,
    "secs": 1.0,
    "second": 1.0,
    "seconds": 1.0,
    "m": 60.0,
    "min": 60.0,
    "mins": 60.0,
    "minute": 60.0,
    "minutes": 60.0,
    "h": 3600.0,
    "hr": 3600.0,
    "hrs": 3600.0,
    "hour": 3600.0,
    "hours": 3600.0,
    "d": 86400.0,
    "day": 86400.0,
    "days": 86400.0,
}


class ScheduleError(RuntimeError):
    """Base error for Concile persistent schedule operations."""


class ScheduleConflictError(ScheduleError):
    """Raised when a Concile schedule conflicts with a provider-owned schedule or duplicate owner."""


class ScheduleExpressionError(ValueError):
    """Raised when a `once` timestamp/delay or 5-field `cron` expression is invalid."""


def _safe_json_loads(raw: Any, default: Any) -> Any:
    try:
        parsed = json.loads(raw) if isinstance(raw, str) and raw else default
        return parsed if isinstance(parsed, type(default)) else default
    except (TypeError, ValueError):
        return default


def normalize_execution_owner(raw: Optional[str]) -> str:
    """Normalize an execution owner tag (`'concile'` or `'provider'`/`'provider:<name>'`)."""
    cleaned = str(raw or "concile").strip().lower()
    if not cleaned:
        return "concile"
    if not _EXEC_OWNER_RE.fullmatch(cleaned) or ".." in cleaned:
        raise ValueError(f"Invalid execution_owner: {raw!r}")
    return cleaned


def normalize_schedule_expr(expr: Any) -> str:
    """Collapse internal whitespace for canonical schedule expression comparison."""
    text = " ".join(str(expr if expr is not None else "").strip().split())
    if not text:
        raise ScheduleExpressionError("Schedule `expr` must be non-empty.")
    return text


def parse_once_timestamp(expr: Any, *, now: Optional[float] = None) -> float:
    """Parse a `kind='once'` expression into a UTC epoch timestamp (seconds).

    Accepts:
    - Numeric epoch seconds (`int`, `float`, or numeric string)
    - Relative delays (`30s`, `5m`, `2h`, `1d`, `+30s`, `in 5m`)
    - ISO-8601 timestamps (`2026-11-28T12:00:00Z`, `+00:00`, naive UTC)
    """
    base_now = time.time() if now is None else float(now)
    if isinstance(expr, bool):
        raise ScheduleExpressionError(f"Invalid `once` schedule expression: {expr!r}")
    if isinstance(expr, (int, float)):
        val = float(expr)
        if not math.isfinite(val) or val < 0:
            raise ScheduleExpressionError(f"Invalid epoch timestamp: {expr!r}")
        return val

    raw = str(expr or "").strip()
    if not raw:
        raise ScheduleExpressionError("`once` schedule expression must be non-empty.")

    m_rel = _RELATIVE_DELAY_RE.fullmatch(raw)
    if m_rel:
        amount = float(m_rel.group("num"))
        unit = m_rel.group("unit").lower()
        if amount < 0:
            raise ScheduleExpressionError(f"Relative delay must be non-negative: {raw!r}")
        return base_now + amount * _UNIT_SECONDS[unit]

    if _EPOCH_RE.fullmatch(raw):
        val = float(raw)
        if val < 0:
            raise ScheduleExpressionError(f"Negative epoch timestamp not allowed: {raw!r}")
        return val

    # ISO-8601 timestamp (normalize trailing Z for Python 3.9/3.10 compatibility)
    iso = raw
    if iso.endswith(("Z", "z")):
        iso = iso[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(iso)
    except ValueError as exc:
        raise ScheduleExpressionError(f"Invalid `once` schedule expression: {raw!r}") from exc
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return dt.timestamp()


def _parse_cron_field(
    raw_field: str,
    lo: int,
    hi: int,
    *,
    field_name: str,
    is_dow: bool = False,
) -> FrozenSet[int]:
    token = str(raw_field or "").strip()
    if not token:
        raise ScheduleExpressionError(f"Empty cron `{field_name}` field.")

    values: set[int] = set()
    wildcard_hi = 6 if is_dow else hi
    for part in token.split(","):
        if not part:
            raise ScheduleExpressionError(f"Empty list item in cron `{field_name}` field: {raw_field!r}")
        if "/" in part:
            pieces = part.split("/")
            if len(pieces) != 2 or not pieces[0] or not pieces[1]:
                raise ScheduleExpressionError(f"Invalid step syntax in cron `{field_name}`: {part!r}")
            base, step_str = pieces
            if not step_str.isdigit():
                raise ScheduleExpressionError(f"Invalid step value in cron `{field_name}`: {part!r}")
            step = int(step_str)
            if step <= 0:
                raise ScheduleExpressionError(f"Cron `{field_name}` step must be >= 1: {part!r}")
        else:
            base = part
            step = 1

        if base == "*":
            start, end = lo, wildcard_hi
        elif "-" in base:
            bounds = base.split("-")
            if len(bounds) != 2 or not bounds[0].isdigit() or not bounds[1].isdigit():
                raise ScheduleExpressionError(f"Invalid range in cron `{field_name}`: {part!r}")
            start, end = int(bounds[0]), int(bounds[1])
            if start < lo or end > hi or start > end:
                raise ScheduleExpressionError(
                    f"Out-of-range cron `{field_name}` range {start}-{end} (allowed {lo}-{hi})."
                )
        else:
            if not base.isdigit():
                raise ScheduleExpressionError(f"Invalid integer in cron `{field_name}`: {part!r}")
            start = int(base)
            if start < lo or start > hi:
                raise ScheduleExpressionError(
                    f"Out-of-range cron `{field_name}` value {start} (allowed {lo}-{hi})."
                )
            end = (wildcard_hi if is_dow and start <= wildcard_hi else hi) if "/" in part else start

        for v in range(start, end + 1, step):
            values.add(0 if (is_dow and v == 7) else v)

    if not values:
        raise ScheduleExpressionError(f"Cron `{field_name}` produced no valid values: {raw_field!r}")
    return frozenset(values)


class CronExpression:
    """Pure-Python 5-field UTC cron expression (`minute hour dom month dow`)."""

    __slots__ = (
        "expr",
        "minutes",
        "hours",
        "doms",
        "months",
        "dows",
        "dom_wildcard",
        "dow_wildcard",
        "_sorted_minutes",
        "_sorted_hours",
        "_sorted_months",
    )

    def __init__(
        self,
        expr: str,
        *,
        minutes: FrozenSet[int],
        hours: FrozenSet[int],
        doms: FrozenSet[int],
        months: FrozenSet[int],
        dows: FrozenSet[int],
        dom_wildcard: bool,
        dow_wildcard: bool,
    ) -> None:
        self.expr = expr
        self.minutes = minutes
        self.hours = hours
        self.doms = doms
        self.months = months
        self.dows = dows
        self.dom_wildcard = dom_wildcard
        self.dow_wildcard = dow_wildcard
        self._sorted_minutes = tuple(sorted(minutes))
        self._sorted_hours = tuple(sorted(hours))
        self._sorted_months = tuple(sorted(months))

    @classmethod
    def parse(cls, expr: str) -> "CronExpression":
        norm = normalize_schedule_expr(expr)
        fields = norm.split(" ")
        if len(fields) != 5:
            raise ScheduleExpressionError(
                f"Cron expression must have exactly 5 fields (min hour dom month dow), got {len(fields)}: {expr!r}"
            )
        f_min, f_hour, f_dom, f_month, f_dow = fields
        parsed = cls(
            norm,
            minutes=_parse_cron_field(f_min, 0, 59, field_name="minute"),
            hours=_parse_cron_field(f_hour, 0, 23, field_name="hour"),
            doms=_parse_cron_field(f_dom, 1, 31, field_name="dom"),
            months=_parse_cron_field(f_month, 1, 12, field_name="month"),
            dows=_parse_cron_field(f_dow, 0, 7, field_name="dow", is_dow=True),
            dom_wildcard=f_dom.startswith("*"),
            dow_wildcard=f_dow.startswith("*"),
        )
        # Fail fast on impossible calendar dates like `0 0 31 2 *`.
        parsed.next_after(0.0)
        return parsed

    def _matches_day(self, dt: datetime) -> bool:
        dom_match = dt.day in self.doms
        cron_dow = (dt.weekday() + 1) % 7  # 0=Sun .. 6=Sat
        dow_match = cron_dow in self.dows
        if self.dom_wildcard or self.dow_wildcard:
            return dom_match and dow_match
        # Standard Vixie cron: if both dom and dow are restricted, match either.
        return dom_match or dow_match

    def matches(self, ts: float) -> bool:
        dt = datetime.fromtimestamp(float(ts), tz=timezone.utc)
        return (
            dt.month in self.months
            and self._matches_day(dt)
            and dt.hour in self.hours
            and dt.minute in self.minutes
        )

    def next_after(self, after_ts: float) -> float:
        """Return the earliest UTC epoch timestamp strictly greater than `after_ts`."""
        base = datetime.fromtimestamp(float(after_ts), tz=timezone.utc)
        dt = base.replace(second=0, microsecond=0) + timedelta(minutes=1)
        max_year = dt.year + _MAX_CRON_SEARCH_YEARS

        while dt.year <= max_year:
            if dt.month not in self.months:
                next_months = [m for m in self._sorted_months if m > dt.month]
                if next_months:
                    dt = dt.replace(month=next_months[0], day=1, hour=0, minute=0)
                else:
                    dt = dt.replace(year=dt.year + 1, month=self._sorted_months[0], day=1, hour=0, minute=0)
                continue

            if not self._matches_day(dt):
                days_in_month = calendar.monthrange(dt.year, dt.month)[1]
                if dt.day < days_in_month:
                    dt = dt.replace(day=dt.day + 1, hour=0, minute=0)
                else:
                    if dt.month < 12:
                        dt = dt.replace(month=dt.month + 1, day=1, hour=0, minute=0)
                    else:
                        dt = dt.replace(year=dt.year + 1, month=1, day=1, hour=0, minute=0)
                continue

            if dt.hour not in self.hours:
                next_hours = [h for h in self._sorted_hours if h > dt.hour]
                if next_hours:
                    dt = dt.replace(hour=next_hours[0], minute=self._sorted_minutes[0])
                else:
                    dt = (dt.replace(hour=0, minute=0) + timedelta(days=1))
                continue

            if dt.minute not in self.minutes:
                next_mins = [m for m in self._sorted_minutes if m > dt.minute]
                if next_mins:
                    dt = dt.replace(minute=next_mins[0])
                else:
                    dt = dt.replace(minute=0) + timedelta(hours=1)
                continue

            return dt.timestamp()

        raise ScheduleExpressionError(f"Cron expression has no valid calendar match within {_MAX_CRON_SEARCH_YEARS} years: {self.expr!r}")

    def count_due_slots(self, first_due_at: float, now: float, *, max_count: int = 1000) -> int:
        """Count scheduled slots in `[first_due_at, now]` (capped at `max_count`)."""
        cur = float(first_due_at)
        end = float(now)
        if cur > end:
            return 0
        count = 1
        while count < max_count:
            nxt = self.next_after(cur)
            if nxt > end:
                break
            count += 1
            cur = nxt
        return count


def parse_cron_expression(expr: str) -> CronExpression:
    """Parse and validate a 5-field UTC cron expression."""
    return CronExpression.parse(expr)


def _evaluate_gate_result(raw: Any, *, default_reason: str) -> Tuple[bool, str]:
    """Interpret policy/budget callback outputs (`bool`, `(bool, reason)`, or `dict`)."""
    if isinstance(raw, bool):
        return (raw, "" if raw else default_reason)
    if isinstance(raw, tuple) and len(raw) >= 1:
        allowed = bool(raw[0])
        reason = str(raw[1]).strip() if len(raw) >= 2 and raw[1] is not None else ("" if allowed else default_reason)
        return (allowed, reason)
    if isinstance(raw, dict):
        if "exceeded" in raw and raw["exceeded"]:
            return (False, str(raw.get("reason") or default_reason).strip())
        if "blocked" in raw and raw["blocked"]:
            return (False, str(raw.get("reason") or default_reason).strip())
        if "allowed" in raw:
            allowed = bool(raw["allowed"])
            return (allowed, str(raw.get("reason") or ("" if allowed else default_reason)).strip())
        if "ok" in raw:
            allowed = bool(raw["ok"])
            return (allowed, str(raw.get("reason") or ("" if allowed else default_reason)).strip())
        mode = str(raw.get("effective_access_mode") or raw.get("status") or "").strip().lower()
        if mode in ("unavailable", "blocked", "denied", "disabled", "budget_limited"):
            return (False, str(raw.get("reason") or f"Status {mode}").strip())
        return (True, "")
    allowed = bool(raw)
    return (allowed, "" if allowed else default_reason)


def _check_builtin_budget(budget: Dict[str, Any]) -> Tuple[bool, str]:
    """Check explicit numeric usage caps stored in `budget_json` (if present)."""
    pairs = (
        ("used_runs", "max_runs"),
        ("used_tokens", "budget_tokens"),
        ("used_usd", "budget_usd"),
        ("used_seconds", "budget_seconds"),
    )
    for used_key, cap_key in pairs:
        cap = budget.get(cap_key)
        used = budget.get(used_key, 0)
        try:
            used_val = float(used)
            cap_val = float(cap) if cap is not None else None
        except (TypeError, ValueError, OverflowError):
            return False, t("scheduler.invalid", key_name=f"{cap_key}/{used_key}")
        if not math.isfinite(used_val) or used_val < 0 or (cap_val is not None and
                (not math.isfinite(cap_val) or cap_val < 0)):
            return False, t("scheduler.invalid", key_name=f"{cap_key}/{used_key}")
        if used_key in ("used_tokens", "used_runs") and not used_val.is_integer():
            return False, t("scheduler.invalid", key_name=used_key)
        if cap_val is not None and used_val >= cap_val:
            return (False, t("scheduler.exhausted", key_name=cap_key, used=f"{used_val:g}", cap=f"{cap_val:g}"))
    return (True, "")


def _check_provider_conflict_conn(
    conn: sqlite3.Connection,
    *,
    room_id: str,
    seat_handle: str,
    expr: str,
    execution_owner: str = "concile",
    kind: Optional[str] = None,
    slot_at: Optional[float] = None,
    provider_schedules: Optional[Sequence[Dict[str, Any]]] = None,
) -> Optional[Dict[str, Any]]:
    norm_expr = normalize_schedule_expr(expr)
    clean_owner = normalize_execution_owner(execution_owner)
    placeholders = ",".join("?" for _ in NON_TERMINAL_SCHEDULE_STATUSES)
    params: List[Any] = [room_id, seat_handle, *sorted(NON_TERMINAL_SCHEDULE_STATUSES)]
    rows = conn.execute(
        f"""
        SELECT schedule_id, room_id, seat_handle, kind, expr, budget_json, status
        FROM schedules
        WHERE room_id = ? AND seat_handle = ? AND status IN ({placeholders})
        """,
        params,
    ).fetchall()
    for row in rows:
        if kind is not None and str(row["kind"]) != kind:
            continue
        try:
            row_expr = normalize_schedule_expr(row["expr"])
        except ScheduleExpressionError:
            row_expr = str(row["expr"] or "").strip()
        if row_expr != norm_expr:
            continue
        row_budget = _safe_json_loads(row["budget_json"], {})
        row_owner = normalize_execution_owner(row_budget.get("execution_owner") or "concile")
        if row_owner != clean_owner or (row_owner != "concile" and clean_owner != "concile"):
            return {
                "source": "schedules_table",
                "schedule_id": str(row["schedule_id"]),
                "room_id": str(row["room_id"]),
                "seat_handle": str(row["seat_handle"]),
                "expr": row_expr,
                "existing_owner": row_owner,
                "requested_owner": clean_owner,
            }

    for item in provider_schedules or ():
        if not isinstance(item, dict):
            continue
        p_status = str(item.get("status") or "active").strip().lower()
        if p_status not in ("active", "paused", "enabled", ""):
            continue
        p_room = str(item.get("room_id") or "").strip()
        if p_room and p_room != room_id:
            continue
        raw_seat = item.get("seat_handle") or item.get("seat") or ""
        if raw_seat:
            try:
                if normalize_seat_handle(raw_seat) != seat_handle:
                    continue
            except ValueError:
                continue
        raw_expr = item.get("expr") or item.get("cron") or item.get("schedule") or ""
        if not raw_expr:
            continue
        try:
            p_expr = normalize_schedule_expr(raw_expr)
        except ScheduleExpressionError:
            continue
        due = item.get("next_run_at")
        if due is not None and not isinstance(due, (int, float)):
            due_str = str(due).strip()
            if not due_str:
                due = None
            else:
                try:
                    dt = datetime.fromisoformat(due_str.replace("Z", "+00:00"))
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=timezone.utc)
                    due = dt.timestamp()
                except ValueError:
                    due = None
        same_slot = slot_at is not None and due is not None and int(slot_at) == int(due)
        if p_expr == norm_expr or same_slot:
            return {
                "source": "provider_scheduler",
                "schedule_id": str(item.get("schedule_id") or item.get("id") or ""),
                "room_id": p_room or room_id,
                "seat_handle": seat_handle,
                "expr": p_expr,
                "existing_owner": str(item.get("execution_owner") or "provider"),
                "requested_owner": clean_owner,
            }
    return None


def provider_scheduler_conflict_check(
    event_log: EventLog,
    *,
    room_id: str,
    seat_handle: str,
    expr: Any,
    execution_owner: str = "concile",
    kind: Optional[str] = None,
    slot_at: Optional[float] = None,
    provider_schedules: Optional[Sequence[Dict[str, Any]]] = None,
    raise_on_conflict: bool = True,
) -> Optional[Dict[str, Any]]:
    """Guard ensuring Concile's persistent scheduler never double-fires a provider-owned schedule.

    Checks both stored rows in `schedules` (via `budget_json["execution_owner"]`) and any
    caller-supplied active provider-native schedules for `(room_id, seat_handle, expr)`.
    Raises `ScheduleConflictError` when `raise_on_conflict=True` and a conflict exists.
    """
    rid = validate_id(room_id, "room_id")
    if not rid:
        raise ValueError("`room_id` is required.")
    handle = normalize_seat_handle(seat_handle)
    norm_expr = normalize_schedule_expr(expr)
    clean_owner = normalize_execution_owner(execution_owner)

    with event_log._read() as conn:
        conflict = _check_provider_conflict_conn(
            conn,
            room_id=rid,
            seat_handle=handle,
            expr=norm_expr,
            execution_owner=clean_owner,
            kind=kind, slot_at=slot_at,
            provider_schedules=provider_schedules,
        )
    if conflict is not None and raise_on_conflict:
        raise ScheduleConflictError(
            f"Schedule conflict for room={rid} seat=@{handle} expr={norm_expr!r}: "
            f"already owned by {conflict['existing_owner']!r} ({conflict['source']}), "
            f"refusing duplicate owner {clean_owner!r}."
        )
    return conflict


class DispatchAdmission:
    """Allow concurrent submissions and close admission before reporting a drained worker."""

    def __init__(self) -> None:
        self._condition = threading.Condition()
        self._local = threading.local()
        self._draining = False
        self._closed = False
        self._submitting = 0

    @contextmanager
    def admit(self, *, while_draining: bool = False):
        with self._condition:
            prior_admission = getattr(self._local, "can_start_work", False)
            can_start_work = prior_admission or not self._draining
            allowed = not self._closed and (while_draining or can_start_work)
            if allowed:
                self._submitting += 1
                self._local.can_start_work = can_start_work
        try:
            yield allowed
        finally:
            if allowed:
                with self._condition:
                    self._local.can_start_work = prior_admission
                    self._submitting -= 1
                    self._condition.notify_all()

    def set_draining(self, enabled: bool) -> None:
        with self._condition:
            self._draining = enabled
            if enabled:
                self._condition.wait_for(lambda: self._submitting == 0)

    def is_draining(self) -> bool:
        with self._condition:
            return self._draining

    def finish_drain(self, ready: Callable[[], bool]) -> bool:
        """Seal admission only if all accepted controls finished and durable work is quiescent."""
        with self._condition:
            self._condition.wait_for(lambda: self._submitting == 0)
            if self._draining and ready():
                self._closed = True
            return self._closed


class ConcileScheduler:
    """Persistent single-owner timer & cron scheduler backed by `EventLog`'s `schedules` table."""

    def __init__(
        self,
        event_log: EventLog,
        dispatch_fn: Callable[[Dict[str, Any]], Any],
        *,
        owner_id: Optional[str] = None,
        check_policy_fn: Optional[Callable[[Dict[str, Any]], Any]] = None,
        check_budget_fn: Optional[Callable[[Dict[str, Any]], Any]] = None,
        provider_schedules_fn: Optional[Callable[[str, str], Sequence[Dict[str, Any]]]] = None,
        journaled_dispatch: bool = False,
        enabled: bool = True,
        poll_interval: float = 1.0,
        missed_grace_seconds: float = 60.0,
    ) -> None:
        self.log = event_log
        self.dispatch_fn = dispatch_fn
        self.journaled_dispatch = journaled_dispatch
        self.owner_id = (
            validate_id(owner_id, "owner_id")
            if owner_id
            else f"sched_{os.getpid()}_{uuid.uuid4().hex[:8]}"
        )
        assert self.owner_id is not None
        self.check_policy_fn = check_policy_fn
        self.check_budget_fn = check_budget_fn
        self.provider_schedules_fn = provider_schedules_fn
        self.poll_interval = max(0.05, float(poll_interval))
        self.missed_grace_seconds = max(0.0, float(missed_grace_seconds))

        self.admission = DispatchAdmission()
        self._state_lock = threading.Lock()
        self._enabled = bool(enabled)
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None

    # ------------------------------------------------------------------ rollback toggle

    @property
    def enabled(self) -> bool:
        with self._state_lock:
            return self._enabled

    def is_enabled(self) -> bool:
        with self._state_lock:
            return self._enabled

    def set_enabled(self, enabled: bool) -> bool:
        """Enable or disable schedule execution (rollback stops new triggers, preserves DB rows)."""
        with self._state_lock:
            self._enabled = bool(enabled)
            return self._enabled

    # ------------------------------------------------------------------ row mapping

    @staticmethod
    def _row_to_schedule(row: sqlite3.Row) -> Dict[str, Any]:
        budget = _safe_json_loads(row["budget_json"], {})
        execution_owner = normalize_execution_owner(budget.get("execution_owner") or "concile")
        return {
            "schedule_id": str(row["schedule_id"]),
            "room_id": str(row["room_id"]),
            "seat_handle": str(row["seat_handle"]),
            "kind": str(row["kind"]),
            "expr": str(row["expr"]),
            "prompt": str(row["prompt"]),
            "budget": budget,
            "execution_owner": execution_owner,
            "missed_policy": str(row["missed_policy"]),
            "status": str(row["status"]),
            "next_run_at": float(row["next_run_at"]) if row["next_run_at"] not in (None, "") else None,
            "last_run_id": str(row["last_run_id"] or ""),
            "created_at": float(row["created_at"]),
        }

    # ------------------------------------------------------------------ conflict helper

    def check_provider_conflict(
        self,
        *,
        room_id: str,
        seat_handle: str,
        expr: Any,
        execution_owner: str = "concile",
        kind: Optional[str] = None,
        slot_at: Optional[float] = None,
        provider_schedules: Optional[Sequence[Dict[str, Any]]] = None,
        raise_on_conflict: bool = True,
    ) -> Optional[Dict[str, Any]]:
        merged_provider = list(provider_schedules or [])
        if self.provider_schedules_fn is not None:
            merged_provider.extend(self.provider_schedules_fn(room_id, seat_handle))
        return provider_scheduler_conflict_check(
            self.log,
            room_id=room_id,
            seat_handle=seat_handle,
            expr=expr,
            execution_owner=execution_owner,
            kind=kind, slot_at=slot_at,
            provider_schedules=merged_provider,
            raise_on_conflict=raise_on_conflict,
        )

    # ------------------------------------------------------------------ CRUD

    def create_schedule(
        self,
        *,
        room_id: str,
        seat_handle: str,
        kind: str,
        expr: Any,
        prompt: str,
        budget: Optional[Dict[str, Any]] = None,
        missed_policy: str = "coalesce_one",
        execution_owner: str = "concile",
        status: str = "active",
        schedule_id: Optional[str] = None,
        now: Optional[float] = None,
        provider_schedules: Optional[Sequence[Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        rid = validate_id(room_id, "room_id")
        if not rid:
            raise ValueError("`room_id` is required.")
        handle = normalize_seat_handle(seat_handle)
        clean_kind = str(kind or "").strip().lower()
        if clean_kind not in VALID_SCHEDULE_KINDS:
            raise ValueError(f"Invalid schedule kind: {kind!r}. Valid: {sorted(VALID_SCHEDULE_KINDS)}")
        clean_policy = str(missed_policy or "coalesce_one").strip().lower()
        if clean_policy not in VALID_MISSED_POLICIES:
            raise ValueError(f"Invalid missed_policy: {missed_policy!r}. Valid: {sorted(VALID_MISSED_POLICIES)}")
        clean_status = str(status or "active").strip().lower()
        if clean_status not in ("active", "paused"):
            raise ValueError(f"Initial schedule status must be 'active' or 'paused', got {status!r}")
        clean_owner = normalize_execution_owner(execution_owner)
        clean_prompt = truncate_text(redact_text(str(prompt or "").strip()), MAX_SCHEDULE_PROMPT_CHARS)
        if not clean_prompt:
            raise ValueError("Schedule `prompt` must be non-empty.")

        now_ts = time.time() if now is None else float(now)
        if clean_kind == "once":
            next_run_at = parse_once_timestamp(expr, now=now_ts)
            clean_expr = normalize_schedule_expr(expr)
        else:
            cron = CronExpression.parse(str(expr or ""))
            clean_expr = cron.expr
            next_run_at = cron.next_after(now_ts)

        sid = validate_id(schedule_id, "schedule_id") if schedule_id else f"sch_{uuid.uuid4().hex[:10]}"
        assert sid is not None

        clean_budget: Dict[str, Any] = redact_nested(dict(budget or {}))
        clean_budget.pop("_claim", None)
        clean_budget["execution_owner"] = clean_owner

        merged_provider = list(provider_schedules or [])
        if self.provider_schedules_fn is not None:
            merged_provider.extend(self.provider_schedules_fn(rid, handle))

        with self.log._write() as conn:
            room_row = conn.execute("SELECT 1 FROM rooms WHERE room_id = ?", (rid,)).fetchone()
            if room_row is None:
                raise ValueError(f"Unknown room_id: {rid}")
            conflict = _check_provider_conflict_conn(
                conn,
                room_id=rid,
                seat_handle=handle,
                expr=clean_expr,
                execution_owner=clean_owner,
                kind=clean_kind, slot_at=next_run_at,
                provider_schedules=merged_provider,
            )
            if conflict is not None:
                raise ScheduleConflictError(
                    f"Schedule conflict for room={rid} seat=@{handle} expr={clean_expr!r}: "
                    f"already owned by {conflict['existing_owner']!r} ({conflict['source']}), "
                    f"refusing duplicate owner {clean_owner!r}."
                )
            conn.execute(
                """
                INSERT INTO schedules (
                    schedule_id, room_id, seat_handle, kind, expr, prompt,
                    budget_json, missed_policy, status, next_run_at, last_run_id, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '', ?)
                """,
                (
                    sid,
                    rid,
                    handle,
                    clean_kind,
                    clean_expr,
                    clean_prompt,
                    json.dumps(clean_budget, ensure_ascii=False),
                    clean_policy,
                    clean_status,
                    next_run_at,
                    now_ts,
                ),
            )
            row = conn.execute("SELECT * FROM schedules WHERE schedule_id = ?", (sid,)).fetchone()
        return self._row_to_schedule(row)

    def get_schedule(self, schedule_id: str) -> Optional[Dict[str, Any]]:
        sid = validate_id(schedule_id, "schedule_id")
        if not sid:
            return None
        with self.log._read() as conn:
            row = conn.execute("SELECT * FROM schedules WHERE schedule_id = ?", (sid,)).fetchone()
        return self._row_to_schedule(row) if row else None

    def list_schedules(
        self,
        room_id: Optional[str] = None,
        status: Optional[str] = None,
        *,
        seat_handle: Optional[str] = None,
        limit: Optional[int] = 200,
    ) -> List[Dict[str, Any]]:
        clauses: List[str] = []
        params: List[Any] = []
        if room_id is not None:
            rid = validate_id(room_id, "room_id")
            if not rid:
                return []
            clauses.append("room_id = ?")
            params.append(rid)
        if status is not None:
            clean_status = str(status).strip().lower()
            if clean_status not in VALID_SCHEDULE_STATUSES:
                raise ValueError(f"Invalid schedule status filter: {status!r}")
            clauses.append("status = ?")
            params.append(clean_status)
        if seat_handle is not None:
            clauses.append("seat_handle = ?")
            params.append(normalize_seat_handle(seat_handle))
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        query = f"SELECT * FROM schedules {where} ORDER BY created_at ASC, schedule_id"
        if limit is not None:
            query += " LIMIT ?"
            params.append(max(1, min(int(limit), 500)))
        with self.log._read() as conn:
            rows = conn.execute(query, params).fetchall()
        return [self._row_to_schedule(r) for r in rows]

    def pause_schedule(self, schedule_id: str, *, room_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
        sid = validate_id(schedule_id, "schedule_id")
        if not sid:
            return None
        with self.log._write() as conn:
            row = conn.execute("SELECT * FROM schedules WHERE schedule_id = ?", (sid,)).fetchone()
            if row is None or (room_id is not None and row["room_id"] != room_id):
                return None
            cur_status = str(row["status"])
            if cur_status in ("completed", "cancelled", "expired", "claimed", "dispatching"):
                raise ValueError(f"Cannot pause schedule {sid!r} in status {cur_status!r}.")
            if cur_status != "paused":
                conn.execute("UPDATE schedules SET status = 'paused' WHERE schedule_id = ?", (sid,))
            updated = conn.execute("SELECT * FROM schedules WHERE schedule_id = ?", (sid,)).fetchone()
        return self._row_to_schedule(updated) if updated else None

    def resume_schedule(self, schedule_id: str, *, room_id: Optional[str] = None, now: Optional[float] = None) -> Optional[Dict[str, Any]]:
        sid = validate_id(schedule_id, "schedule_id")
        if not sid:
            return None
        now_ts = time.time() if now is None else float(now)
        with self.log._write() as conn:
            row = conn.execute("SELECT * FROM schedules WHERE schedule_id = ?", (sid,)).fetchone()
            if row is None or (room_id is not None and row["room_id"] != room_id):
                return None
            cur_status = str(row["status"])
            if cur_status in ("completed", "cancelled", "expired", "claimed", "dispatching"):
                raise ValueError(f"Cannot resume schedule {sid!r} in status {cur_status!r}.")
            next_run_at = row["next_run_at"]
            if str(row["kind"]) == "cron":
                cron = CronExpression.parse(str(row["expr"]))
                if next_run_at is None or float(next_run_at) <= now_ts:
                    next_run_at = cron.next_after(now_ts)
            elif next_run_at is None:
                raise ValueError(f"Cannot resume `once` schedule {sid!r} with no pending `next_run_at`.")
            conn.execute(
                "UPDATE schedules SET status = 'active', next_run_at = ? WHERE schedule_id = ?",
                (next_run_at, sid),
            )
            updated = conn.execute("SELECT * FROM schedules WHERE schedule_id = ?", (sid,)).fetchone()
        return self._row_to_schedule(updated) if updated else None

    def delete_schedule(self, schedule_id: str, *, room_id: Optional[str] = None) -> bool:
        sid = validate_id(schedule_id, "schedule_id")
        if not sid:
            return False
        with self.log._write() as conn:
            cur = conn.execute(
                "DELETE FROM schedules WHERE schedule_id = ? AND (? IS NULL OR room_id = ?) "
                "AND status != 'dispatching'", (sid, room_id, room_id),
            )
            return int(cur.rowcount or 0) > 0

    # ------------------------------------------------------------------ atomic single-owner claiming

    def claim_due_schedules(
        self,
        owner_id: Optional[str] = None,
        now: Optional[float] = None,
    ) -> List[Dict[str, Any]]:
        """Atomically claim due Concile-owned schedules inside a `BEGIN IMMEDIATE` transaction.

        Uses compare-and-advance:
            UPDATE schedules SET next_run_at = ?, last_run_id = ?, status = ?
            WHERE schedule_id = ? AND status = 'active' AND next_run_at = ?
        so concurrent workers/schedulers sharing the same SQLite DB can never double-claim a slot.
        """
        if not self.is_enabled():
            return []
        claimer = validate_id(owner_id, "owner_id") if owner_id else self.owner_id
        assert claimer is not None
        now_ts = time.time() if now is None else float(now)

        # Fast read-only pre-check so idle 1 Hz ticks NEVER open an empty `BEGIN IMMEDIATE`
        # write transaction or bump `EventLog._local_version` / wake 20s long-pollers.
        with self.log._read() as rconn:
            has_due = rconn.execute(
                """
                SELECT 1 FROM schedules
                WHERE status = 'active' AND next_run_at IS NOT NULL AND next_run_at <= ?
                LIMIT 1
                """,
                (now_ts,),
            ).fetchone()
        if has_due is None:
            return []

        claimed: List[Dict[str, Any]] = []
        with self.log._write() as conn:
            rows = conn.execute(
                """
                SELECT * FROM schedules
                WHERE status = 'active' AND next_run_at IS NOT NULL AND next_run_at <= ?
                ORDER BY next_run_at ASC, created_at ASC
                """,
                (now_ts,),
            ).fetchall()

            for row in rows:
                budget = _safe_json_loads(row["budget_json"], {})
                exec_owner = normalize_execution_owner(budget.get("execution_owner") or "concile")
                # Never double-fire schedules owned by a provider-native scheduler.
                if exec_owner != "concile":
                    continue

                sid = str(row["schedule_id"])
                kind = str(row["kind"])
                due_at = float(row["next_run_at"])
                missed_policy = str(row["missed_policy"] or "coalesce_one")
                prev_last_run_id = str(row["last_run_id"] or "")

                missed_slots = 0
                is_missed = False
                if kind == "cron":
                    try:
                        cron = CronExpression.parse(str(row["expr"]))
                    except ScheduleExpressionError:
                        # Malformed persisted row: pause fail-closed instead of looping forever.
                        conn.execute(
                            "UPDATE schedules SET status = 'paused' WHERE schedule_id = ? AND status = 'active' AND next_run_at = ?",
                            (sid, due_at),
                        )
                        continue
                    next_after_due = cron.next_after(due_at)
                    due_count = cron.count_due_slots(due_at, now_ts)
                    missed_slots = max(0, due_count - 1)
                    is_missed = (now_ts >= next_after_due) or ((now_ts - due_at) > self.missed_grace_seconds)
                    new_next_run_at: Optional[float] = cron.next_after(now_ts)
                else:
                    # kind == "once"
                    is_missed = (now_ts - due_at) > self.missed_grace_seconds
                    missed_slots = 1 if is_missed else 0
                    new_next_run_at = None

                if missed_policy == "skip_missed" and is_missed:
                    skip_status = "expired" if kind == "once" else "active"
                    conn.execute(
                        """
                        UPDATE schedules
                        SET next_run_at = ?, last_run_id = ?, status = ?
                        WHERE schedule_id = ? AND status = 'active' AND next_run_at = ?
                        """,
                        (new_next_run_at, prev_last_run_id, skip_status, sid, due_at),
                    )
                    continue

                claim_run_id = f"srun_{uuid.uuid4().hex}"
                budget["_claim"] = {"slot": due_at, "missed": missed_slots}
                cur = conn.execute(
                    """
                    UPDATE schedules
                    SET next_run_at = ?, last_run_id = ?, status = 'claimed', budget_json = ?
                    WHERE schedule_id = ? AND status = 'active' AND next_run_at = ?
                    """,
                    (new_next_run_at, claim_run_id, json.dumps(budget), sid, due_at),
                )
                if cur.rowcount != 1:
                    continue

                updated = conn.execute("SELECT * FROM schedules WHERE schedule_id = ?", (sid,)).fetchone()
                sched = self._row_to_schedule(updated)
                sched["owner_id"] = claimer
                sched["claim_run_id"] = claim_run_id
                sched["claimed_slot_at"] = due_at
                sched["missed_intervals"] = missed_slots
                sched["coalesced"] = missed_slots > 0
                claimed.append(sched)

        return claimed

    # ------------------------------------------------------------------ state updates & audit logging

    def _update_after_gate_failure(
        self,
        schedule_id: str,
        *,
        new_status: str,
        claim_run_id: str,
        budget_patch: Dict[str, Any],
        restore_next_run_at: Optional[float] = None,
    ) -> None:
        with self.log._write() as conn:
            row = conn.execute(
                "SELECT kind, next_run_at, budget_json, last_run_id FROM schedules WHERE schedule_id = ?",
                (schedule_id,),
            ).fetchone()
            if row is None:
                return
            budget = _safe_json_loads(row["budget_json"], {})
            budget.update(redact_nested(budget_patch))
            next_run = row["next_run_at"]
            if str(row["kind"]) == "once" and next_run is None and restore_next_run_at is not None:
                next_run = float(restore_next_run_at)
            conn.execute(
                "UPDATE schedules SET status = ?, next_run_at = ?, budget_json = ? WHERE schedule_id = ? AND last_run_id = ?",
                (new_status, next_run, json.dumps(budget, ensure_ascii=False), schedule_id, claim_run_id),
            )

    def _begin_dispatch(self, sched: Dict[str, Any]) -> bool:
        budget = dict(sched["budget"])
        budget["_claim"] = {**budget["_claim"], "pid": os.getpid()}
        with self.log._write() as conn:
            cur = conn.execute(
                "UPDATE schedules SET status = 'dispatching', budget_json = ? "
                "WHERE schedule_id = ? AND last_run_id = ? AND status = 'claimed'",
                (json.dumps(budget), sched["schedule_id"], sched["last_run_id"]),
            )
            return cur.rowcount == 1

    def _finish_dispatch(self, sched: Dict[str, Any], run_id: str,
                         run: Optional[Dict[str, Any]] = None) -> None:
        budget = dict(sched["budget"])
        budget.pop("_claim", None)
        budget["used_runs"] = int(float(budget.get("used_runs", 0))) + 1
        status = "completed" if sched["kind"] == "once" else "active"
        if run is not None:
            if run["status"] != "completed":
                status = "needs_reconcile"
            budget["last_run_status"] = run["status"]
            duration = max(0.0, run["completed_at"] - run["created_at"])
            budget["used_seconds"] = float(budget.get("used_seconds", 0)) + duration
            seat_state = run["seat_states"].get(sched["seat_handle"]) or {}
            usage = seat_state.get("usage") or {}
            if "total_tokens" in usage:
                budget["used_tokens"] = int(float(budget.get("used_tokens", 0))) + usage["total_tokens"]
            if seat_state.get("cost_reported") and usage.get("cost_usd") is not None:
                budget["used_usd"] = float(budget.get("used_usd", 0)) + usage["cost_usd"]
            elif budget.get("budget_usd") is not None:
                status = "needs_reconcile"
                budget["last_error"] = t("scheduler.unknown_cost")
        with self.log._write() as conn:
            conn.execute(
                "UPDATE schedules SET status = ?, last_run_id = ?, budget_json = ? "
                "WHERE schedule_id = ? AND last_run_id = ? AND status = 'dispatching'",
                (status, run_id, json.dumps(budget), sched["schedule_id"], sched["last_run_id"]),
            )

    def _settle_dispatches(self) -> None:
        with self.log._read() as conn:
            rows = conn.execute("SELECT * FROM schedules WHERE status = 'dispatching'").fetchall()
        for row in rows:
            sched = self._row_to_schedule(row)
            slot_id = sched["last_run_id"]
            run = self.log.get_run(slot_id)
            if run and run["completed_at"] is not None:
                self._finish_dispatch(sched, slot_id, run)
            elif run is None and not self.log._pid_alive(int(sched["budget"]["_claim"]["pid"])):
                # Check the journal after observing owner death, inside the recovery transaction.
                with self.log._write() as conn:
                    observed = conn.execute(
                        "SELECT 1 FROM request_dedup WHERE client_request_id = ? "
                        "UNION ALL SELECT 1 FROM runs WHERE run_id = ? LIMIT 1", (slot_id, slot_id),
                    ).fetchone()
                    status = "claimed" if observed is None and self.journaled_dispatch else "needs_reconcile"
                    conn.execute(
                        "UPDATE schedules SET status = ? WHERE schedule_id = ? AND last_run_id = ? "
                        "AND status = 'dispatching' AND NOT EXISTS (SELECT 1 FROM runs WHERE run_id = ?)",
                        (status, sched["schedule_id"], slot_id, slot_id),
                    )

    def _log_system_note(
        self,
        *,
        room_id: str,
        seat_handle: str,
        content: str,
        metadata: Dict[str, Any],
    ) -> None:
        try:
            self.log.append_event(
                room_id,
                author_seat=seat_handle,
                kind="system_note",
                content=content,
                metadata=metadata,
            )
        except Exception:
            # Room may have been deleted concurrently; do not break scheduler tick.
            pass

    # ------------------------------------------------------------------ tick & background loop

    def tick(self, now: Optional[float] = None) -> List[Dict[str, Any]]:
        """Claim due schedules, re-verify policy & budget at trigger time, and dispatch."""
        if self.admission.is_draining():
            return []
        with use_locale(resolve_locale(stored=self.log.get_locale())):
            return self._tick(now)

    def _tick(self, now: Optional[float]) -> List[Dict[str, Any]]:
        if not self.is_enabled():
            return []
        now_ts = time.time() if now is None else float(now)
        self._settle_dispatches()
        self.claim_due_schedules(self.owner_id, now=now_ts)
        with self.log._read() as conn:
            claimed = [self._row_to_schedule(row) for row in
                       conn.execute("SELECT * FROM schedules WHERE status = 'claimed' ORDER BY created_at")]
        results: List[Dict[str, Any]] = []

        for sched in claimed:
            with self.admission.admit() as allowed:
                if not allowed:
                    break
                self._dispatch_claim(sched, now_ts, results)
        return results

    def _dispatch_claim(self, sched: Dict[str, Any], now_ts: float, results: List[Dict[str, Any]]) -> None:
        sid = sched["schedule_id"]
        rid = sched["room_id"]
        seat = sched["seat_handle"]
        if not self.is_enabled() or not self._begin_dispatch(sched):
            return
        claim_run_id = sched["last_run_id"]
        claim = sched["budget"]["_claim"]
        sched.update(claim_run_id=claim_run_id, owner_id=self.owner_id, claimed_slot_at=claim["slot"],
                     missed_intervals=claim["missed"], coalesced=bool(claim["missed"]))

        # 1. Runtime authorization / policy re-verification at trigger time.
        if self.check_policy_fn is not None:
            try:
                policy_ok, policy_reason = _evaluate_gate_result(
                    self.check_policy_fn(dict(sched)),
                    default_reason=t("scheduler.policy"),
                )
            except Exception:
                policy_ok = False
                policy_reason = t("scheduler.policy")
            if not policy_ok:
                clean_reason = redact_text(policy_reason)[:500]
                self._update_after_gate_failure(
                    sid,
                    new_status="policy_blocked",
                    claim_run_id=claim_run_id,
                    restore_next_run_at=sched.get("claimed_slot_at"),
                    budget_patch={
                        "policy_blocked": True,
                        "policy_blocked_at": now_ts,
                        "policy_block_reason": clean_reason,
                    },
                )
                self._log_system_note(
                    room_id=rid,
                    seat_handle=seat,
                    content=t("scheduler.task_blocked", task=sid, reason=clean_reason),
                    metadata={
                        "schedule_id": sid,
                        "claim_run_id": claim_run_id,
                        "policy_blocked": True,
                        "reason": clean_reason,
                    },
                )
                results.append(
                    {
                        "schedule_id": sid,
                        "room_id": rid,
                        "seat_handle": seat,
                        "claim_run_id": claim_run_id,
                        "run_id": "",
                        "dispatched": False,
                        "action": "policy_blocked",
                        "status": "policy_blocked",
                        "reason": clean_reason,
                        "missed_intervals": sched["missed_intervals"],
                        "coalesced": sched["coalesced"],
                    }
                )
                return

        # 2. Runtime budget re-verification (built-in caps + callback).
        budget_ok, budget_reason = _check_builtin_budget(sched.get("budget") or {})
        if budget_ok and self.check_budget_fn is not None:
            try:
                budget_ok, budget_reason = _evaluate_gate_result(
                    self.check_budget_fn(dict(sched)),
                    default_reason=t("scheduler.budget"),
                )
            except Exception:
                budget_ok = False
                budget_reason = t("scheduler.budget")
        if not budget_ok:
            clean_reason = redact_text(budget_reason)[:500]
            self._update_after_gate_failure(
                sid,
                new_status="budget_limited",
                claim_run_id=claim_run_id,
                restore_next_run_at=sched.get("claimed_slot_at"),
                budget_patch={
                    "budget_limited": True,
                    "budget_limited_at": now_ts,
                    "budget_limit_reason": clean_reason,
                },
            )
            self._log_system_note(
                room_id=rid,
                seat_handle=seat,
                content=t("scheduler.task_blocked", task=sid, reason=clean_reason),
                metadata={
                    "schedule_id": sid,
                    "claim_run_id": claim_run_id,
                    "budget_limited": True,
                    "reason": clean_reason,
                },
            )
            results.append(
                {
                    "schedule_id": sid,
                    "room_id": rid,
                    "seat_handle": seat,
                    "claim_run_id": claim_run_id,
                    "run_id": "",
                    "dispatched": False,
                    "action": "budget_limited",
                    "status": "budget_limited",
                    "reason": clean_reason,
                    "missed_intervals": sched["missed_intervals"],
                    "coalesced": sched["coalesced"],
                }
            )
            return

        # 3. Runtime provider-native scheduler conflict guard (if live provider list callback supplied).
        if self.provider_schedules_fn is not None:
            try:
                conflict = self.check_provider_conflict(
                    room_id=rid,
                    seat_handle=seat,
                    expr=sched["expr"],
                    execution_owner="concile",
                    kind=sched["kind"], slot_at=sched["claimed_slot_at"],
                    raise_on_conflict=False,
                )
            except Exception:
                conflict = {"error": True}
            if conflict is not None:
                reason = t("scheduler.inventory") if conflict.get("error") else t(
                    "scheduler.conflict", owner=conflict["existing_owner"], expr=sched["expr"],
                )
                self._update_after_gate_failure(
                    sid,
                    new_status="paused",
                    claim_run_id=claim_run_id,
                    restore_next_run_at=sched.get("claimed_slot_at"),
                    budget_patch={"provider_conflict": True, "provider_conflict_reason": reason},
                )
                self._log_system_note(
                    room_id=rid,
                    seat_handle=seat,
                    content=t("scheduler.task_blocked", task=sid, reason=reason),
                    metadata={"schedule_id": sid, "claim_run_id": claim_run_id, "provider_conflict": True},
                )
                results.append(
                    {
                        "schedule_id": sid,
                        "room_id": rid,
                        "seat_handle": seat,
                        "claim_run_id": claim_run_id,
                        "run_id": "",
                        "dispatched": False,
                        "action": "provider_conflict",
                        "status": "paused",
                        "reason": reason,
                        "missed_intervals": sched["missed_intervals"],
                        "coalesced": sched["coalesced"],
                    }
                )
                return

        # 4. Dispatch!
        try:
            dispatch_result = self.dispatch_fn(dict(sched))
        except Exception as exc:
            err_text = redact_text(str(exc))[:500]
            self._update_after_gate_failure(sid, new_status="needs_reconcile", claim_run_id=claim_run_id,
                                            budget_patch={"last_error": err_text})
            self._log_system_note(
                room_id=rid,
                seat_handle=seat,
                content=t("scheduler.task_error", task=sid, reason=err_text),
                metadata={"schedule_id": sid, "claim_run_id": claim_run_id, "dispatch_error": err_text},
            )
            results.append(
                {
                    "schedule_id": sid,
                    "room_id": rid,
                    "seat_handle": seat,
                    "claim_run_id": claim_run_id,
                    "run_id": claim_run_id,
                    "dispatched": False,
                    "action": "dispatch_error",
                    "status": "needs_reconcile",
                    "error": err_text,
                    "missed_intervals": sched["missed_intervals"],
                    "coalesced": sched["coalesced"],
                }
            )
            return

        returned_run_id: Optional[str] = None
        if isinstance(dispatch_result, str) and dispatch_result.strip():
            returned_run_id = dispatch_result.strip()[:96]
        elif isinstance(dispatch_result, dict) and dispatch_result.get("run_id"):
            returned_run_id = str(dispatch_result["run_id"]).strip()[:96]

        if not (isinstance(dispatch_result, dict) and dispatch_result.get("pending_run")):
            self._finish_dispatch(sched, returned_run_id or claim_run_id)
        else:
            self._settle_dispatches()

        results.append(
            {
                "schedule_id": sid,
                "room_id": rid,
                "seat_handle": seat,
                "claim_run_id": claim_run_id,
                "run_id": returned_run_id or claim_run_id,
                "dispatched": True,
                "action": "dispatched",
                "status": (self.get_schedule(sid) or {}).get("status"),
                "result": dispatch_result,
                "missed_intervals": sched["missed_intervals"],
                "coalesced": sched["coalesced"],
            }
        )


    def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                if self.is_enabled():
                    self.tick()
            except Exception:
                pass
            self._stop_event.wait(self.poll_interval)

    def start(self) -> None:
        """Start the background scheduler polling thread (idempotent)."""
        with self._state_lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop_event.clear()
            self._thread = threading.Thread(
                target=self._run_loop,
                daemon=True,
                name=f"concile-scheduler-{self.owner_id[-8:]}",
            )
            self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        """Stop the background scheduler thread cleanly."""
        with self._state_lock:
            thread = self._thread
            self._stop_event.set()
        if thread is not None and thread.is_alive():
            thread.join(timeout=max(0.1, float(timeout)))
        with self._state_lock:
            if self._thread is thread and (thread is None or not thread.is_alive()):
                self._thread = None

    def is_running(self) -> bool:
        with self._state_lock:
            return self._thread is not None and self._thread.is_alive()
