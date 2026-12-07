"""Schedule dispatch admission gates, budget checks, and provider conflict detection."""

from __future__ import annotations

import math
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from concile.cron_expr import (
    NON_TERMINAL_SCHEDULE_STATUSES,
    ScheduleConflictError,
    ScheduleExpressionError,
    _safe_json_loads,
    normalize_execution_owner,
    normalize_schedule_expr,
)
from concile.event_log import EventLog
from concile.i18n import t
from concile.redaction import normalize_seat_handle, validate_id
from concile.log import RateLimiter, get_logger

logger = get_logger(__name__)
_LOG_LIMITER = RateLimiter(30.0)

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
                if _LOG_LIMITER.allow("schedule row has an invalid seat handle; skipping it"):
                    logger.debug("schedule row has an invalid seat handle; skipping it", exc_info=True)
                continue
        raw_expr = item.get("expr") or item.get("cron") or item.get("schedule") or ""
        if not raw_expr:
            continue
        try:
            p_expr = normalize_schedule_expr(raw_expr)
        except ScheduleExpressionError:
            if _LOG_LIMITER.allow("schedule row has an invalid expression; skipping it"):
                logger.debug("schedule row has an invalid expression; skipping it", exc_info=True)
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
        self._drain_listeners: List[Callable[[], None]] = []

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

    def on_drain(self, listener: Callable[[], None]) -> None:
        """Call `listener` (outside the lock, must not block) each time draining is switched on."""
        with self._condition:
            self._drain_listeners.append(listener)

    def set_draining(self, enabled: bool) -> None:
        with self._condition:
            self._draining = enabled
            listeners = list(self._drain_listeners) if enabled else []
        for listener in listeners:
            try:
                listener()
            except Exception:
                logger.warning("drain listener failed", exc_info=True)
        if enabled:
            with self._condition:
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
