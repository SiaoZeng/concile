"""Durable multi-provider schedule ledger & worker loop for Concile.

Cron fields are evaluated in each schedule's stored IANA zone (`schedules.tz`, the user's zone by
default); `next_run_at` and claim slots are epoch UTC. A slot moves `active -> claimed -> dispatching ->
settled`; `claim_owner` names the scheduler owning the claim and its process lease (`owner:<id>` in
`seat_leases`) proves the owner is alive. One `schedule_runs` row records each claimed slot.
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import threading
import time
import uuid
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from concile.event_log import EventLog
from concile.i18n import resolve_locale, t, use_locale
from concile.ledger_common import ScheduleRunStatus
from concile.work_checks import is_work_check
from concile.ledger_leases import (
    OWNER_LEASE_LIVE_SQL,
    OWNER_LEASE_TTL_SECONDS,
    WALL_CLOCK,
    WallClockJumpDetector,
    release_owner_lease_locked,
    renew_owner_lease_locked,
)
from concile.redaction import (
    normalize_seat_handle,
    redact_nested,
    redact_text,
    truncate_text,
    validate_id,
)
from concile.cron_expr import (  # noqa: F401 (re-exported)
    VALID_SCHEDULE_KINDS,
    VALID_MISSED_POLICIES,
    VALID_SCHEDULE_STATUSES,
    NON_TERMINAL_SCHEDULE_STATUSES,
    MAX_SCHEDULE_PROMPT_CHARS,
    _MAX_CRON_SEARCH_YEARS,
    _RELATIVE_DELAY_RE,
    _EPOCH_RE,
    _EXEC_OWNER_RE,
    _UNIT_SECONDS,
    DetectedTimeZone,
    ScheduleError,
    ScheduleConflictError,
    ScheduleExpressionError,
    _safe_json_loads,
    detect_user_tz,
    normalize_execution_owner,
    normalize_schedule_expr,
    normalize_tz_name,
    parse_once_timestamp,
    _parse_cron_field,
    CronExpression,
    parse_cron_expression,
)
from concile.scheduler_admission import (
    _evaluate_gate_result,
    _check_builtin_budget,
    _check_provider_conflict_conn,
    provider_scheduler_conflict_check,
    DispatchAdmission,
)
from concile.log import CRITICAL_SCHEDULER_TICK, RateLimiter, get_logger, warn_critical

logger = get_logger(__name__)
_LIMITER = RateLimiter(30.0)

# Counters live in columns (migration 003) and are only ever incremented in SQL; `budget_json` keeps the caps.
_COUNTER_COLUMNS: Tuple[Tuple[str, type], ...] = (
    ("used_runs", int), ("used_tokens", int), ("used_usd", float), ("used_seconds", float),
)
_CLEAR_CLAIM = "claim_owner = '', claim_slot = NULL, claimed_at = NULL, claim_missed = 0"
_OWNER_LIVE = OWNER_LEASE_LIVE_SQL.format(owner="schedules.claim_owner")
# Renew the own process lease once a third of its TTL has passed (wall clock, so a wake renews at once).
_OWNER_LEASE_RENEW_AFTER = OWNER_LEASE_TTL_SECONDS / 3.0


def scheduler_timezone_status() -> Dict[str, Any]:
    """The user's detected time zone for `worker/status` (`--status`), with a warning on the UTC fallback."""
    zone = detect_user_tz()
    return {
        "name": zone.name,
        "source": zone.source,
        "fallback": zone.is_fallback,
        "warning": t("scheduler.tz_fallback") if zone.is_fallback else "",
    }


def _initial_counter(budget: Dict[str, Any], key: str, kind: type) -> Any:
    raw = budget.pop(key, 0)
    try:
        value = float(raw)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"Invalid schedule budget value {key}={raw!r}") from exc
    if isinstance(raw, bool) or value != value or value < 0 or value == float("inf") or (
            kind is int and not value.is_integer()):
        raise ValueError(f"Invalid schedule budget value {key}={raw!r}")
    return int(value) if kind is int else value


def _record_run(
    conn: sqlite3.Connection,
    *,
    schedule_run_id: str,
    schedule_id: str,
    room_id: str,
    slot: float,
    missed: int,
    status: str,
    now: float,
    owner_id: str = "",
    run_id: str = "",
    finished: bool = False,
    error: str = "",
) -> None:
    """Insert or advance one `schedule_runs` history row (never deleted).

    `status` must be a `ScheduleRunStatus` value; the table has no DB CHECK (it is created by
    migration 003, after 002), so this is the single write-path guard.
    """
    if str(status) not in ScheduleRunStatus._value2member_map_:
        logger.warning("Rejected unknown schedule_runs status %r for schedule %s", status, schedule_id)
        raise ValueError(f"Unknown schedule_runs status {status!r}")
    status = str(status)
    conn.execute(
        """
        INSERT INTO schedule_runs (schedule_run_id, schedule_id, room_id, slot, missed, owner_id, run_id,
                                   status, started_at, finished_at, error)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(schedule_run_id) DO UPDATE SET
            status = excluded.status,
            owner_id = CASE WHEN excluded.owner_id != '' THEN excluded.owner_id ELSE schedule_runs.owner_id END,
            run_id = CASE WHEN excluded.run_id != '' THEN excluded.run_id ELSE schedule_runs.run_id END,
            finished_at = excluded.finished_at,
            error = excluded.error
        """,
        (schedule_run_id, schedule_id, room_id, float(slot), int(missed), owner_id, run_id, status, now,
         now if finished else None, redact_text(error)[:500] if error else ""),
    )


class ConcileScheduler:
    """Persistent timer & cron scheduler backed by `EventLog`'s `schedules` table.

    Several schedulers may share one database: a claim (`UPDATE ... RETURNING`) belongs to exactly one
    owner, and only that owner dispatches it while its process lease is live. Claims of an owner whose
    lease expired (crash) are taken over; a dispatch the crashed owner may already have started is
    re-dispatched only when the request journal proves it never reached the orchestrator.
    """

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
        clock: Optional[WallClockJumpDetector] = None,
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
        self.clock = clock or WALL_CLOCK

        self.admission = DispatchAdmission()
        self._state_lock = threading.Lock()
        self._enabled = bool(enabled)
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        # Sleep/wake: jumps detected after this wall time are not yet applied to the claim pass.
        self._wake_cursor, _ = self.clock.observe()
        self._lease_renewed_at = float("-inf")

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
        # Callers read caps and usage from one dict; the counter columns are the source of truth.
        for column, kind in _COUNTER_COLUMNS:
            budget[column] = kind(row[column])
        return {
            "schedule_id": str(row["schedule_id"]),
            "room_id": str(row["room_id"]),
            "seat_handle": str(row["seat_handle"]),
            "kind": str(row["kind"]),
            "expr": str(row["expr"]),
            "tz": str(row["tz"]),
            "prompt": str(row["prompt"]),
            "budget": budget,
            "execution_owner": execution_owner,
            "missed_policy": str(row["missed_policy"]),
            "status": str(row["status"]),
            "next_run_at": float(row["next_run_at"]) if row["next_run_at"] not in (None, "") else None,
            "last_run_id": str(row["last_run_id"] or ""),
            "created_at": float(row["created_at"]),
            "claim_owner": str(row["claim_owner"] or ""),
            "claim_slot": float(row["claim_slot"]) if row["claim_slot"] is not None else None,
            "claimed_at": float(row["claimed_at"]) if row["claimed_at"] is not None else None,
            "claim_missed": int(row["claim_missed"] or 0),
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
        tz: Optional[str] = None,
        guard: Optional[Callable[[sqlite3.Connection], None]] = None,
    ) -> Dict[str, Any]:
        """Create a schedule; `tz` defaults to the user's detected zone (cron fields and naive ISO times)."""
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
        clean_prompt = redact_text(str(prompt or "").strip())
        # A work check is bound to this exact prompt and revision at admission.
        if not (guard and (budget or {}).get("work_digest")):
            clean_prompt = truncate_text(clean_prompt, MAX_SCHEDULE_PROMPT_CHARS)
        if not clean_prompt:
            raise ValueError("Schedule `prompt` must be non-empty.")
        clean_tz = normalize_tz_name(tz) if tz else detect_user_tz().name

        now_ts = time.time() if now is None else float(now)
        if clean_kind == "once":
            next_run_at = parse_once_timestamp(expr, now=now_ts, tz=clean_tz)
            clean_expr = normalize_schedule_expr(expr)
        else:
            cron = CronExpression.parse(str(expr or ""), clean_tz)
            clean_expr = cron.expr
            next_run_at = cron.next_after(now_ts)

        sid = validate_id(schedule_id, "schedule_id") if schedule_id else f"sch_{uuid.uuid4().hex[:10]}"
        assert sid is not None

        clean_budget: Dict[str, Any] = redact_nested(dict(budget or {}))
        clean_budget.pop("_claim", None)
        clean_budget["execution_owner"] = clean_owner
        counters = [_initial_counter(clean_budget, column, kind) for column, kind in _COUNTER_COLUMNS]

        merged_provider = list(provider_schedules or [])
        if self.provider_schedules_fn is not None:
            merged_provider.extend(self.provider_schedules_fn(rid, handle))

        with self.log._write(guard=guard) as conn:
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
                    budget_json, missed_policy, status, next_run_at, last_run_id, created_at,
                    tz, used_runs, used_tokens, used_usd, used_seconds
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '', ?, ?, ?, ?, ?, ?)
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
                    clean_tz,
                    *counters,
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

    def list_schedule_runs(self, schedule_id: str, *, limit: int = 50) -> List[Dict[str, Any]]:
        """Firing history of one schedule, newest slot first."""
        sid = validate_id(schedule_id, "schedule_id")
        if not sid:
            return []
        with self.log._read() as conn:
            rows = conn.execute(
                "SELECT * FROM schedule_runs WHERE schedule_id = ? ORDER BY slot DESC, started_at DESC LIMIT ?",
                (sid, max(1, min(int(limit), 500))),
            ).fetchall()
        return [dict(row) for row in rows]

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
                cron = CronExpression.parse(str(row["expr"]), str(row["tz"]))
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
        """Delete a schedule; its `schedule_runs` history stays (unlimited retention)."""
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
        *,
        wake_window: Optional[Tuple[float, float]] = None,
    ) -> List[Dict[str, Any]]:
        """Atomically claim due Concile-owned schedules inside a `BEGIN IMMEDIATE` transaction.

        Each claim is one compare-and-advance `UPDATE ... RETURNING`:
            SET status = 'claimed', claim_owner = ?, claim_slot = ?, claimed_at = ?, next_run_at = ?
            WHERE schedule_id = ? AND status = 'active' AND next_run_at = ?
        so concurrent schedulers sharing the database can never double-claim a slot. The claimer's
        process lease is renewed in the same transaction and a `schedule_runs` row records the slot.

        `wake_window` is the `(before, after)` wall-clock interval the machine slept through: slots due
        inside it count as missed even within `missed_grace_seconds`, so `missed_policy` decides them.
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

            lease_renewed = False
            for row in rows:
                budget = _safe_json_loads(row["budget_json"], {})
                exec_owner = normalize_execution_owner(budget.get("execution_owner") or "concile")
                # Never double-fire schedules owned by a provider-native scheduler.
                if exec_owner != "concile":
                    continue

                sid = str(row["schedule_id"])
                rid = str(row["room_id"])
                kind = str(row["kind"])
                due_at = float(row["next_run_at"])
                missed_policy = str(row["missed_policy"] or "coalesce_one")
                prev_last_run_id = str(row["last_run_id"] or "")
                slept_through = wake_window is not None and wake_window[0] < due_at <= wake_window[1]

                missed_slots = 0
                is_missed = False
                if kind == "cron":
                    try:
                        cron = CronExpression.parse(str(row["expr"]), str(row["tz"]))
                    except ScheduleExpressionError:
                        # Malformed persisted row (expression or zone): pause fail-closed instead of looping forever.
                        logger.warning("scheduler: schedule %s has an invalid cron expression or zone; pausing it",
                                       sid, exc_info=True)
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
                if slept_through and not is_missed:
                    is_missed = True
                    missed_slots = max(missed_slots, 1)

                if missed_policy == "skip_missed" and is_missed:
                    skip_status = "expired" if kind == "once" else "active"
                    skipped = conn.execute(
                        """
                        UPDATE schedules
                        SET next_run_at = ?, last_run_id = ?, status = ?
                        WHERE schedule_id = ? AND status = 'active' AND next_run_at = ?
                        RETURNING schedule_id
                        """,
                        (new_next_run_at, prev_last_run_id, skip_status, sid, due_at),
                    ).fetchall()
                    if skipped:
                        _record_run(conn, schedule_run_id=f"srun_{uuid.uuid4().hex}", schedule_id=sid, room_id=rid,
                                    slot=due_at, missed=missed_slots, status="skipped", now=now_ts,
                                    owner_id=claimer, finished=True)
                    continue

                claim_run_id = f"srun_{uuid.uuid4().hex}"
                returned = conn.execute(
                    """
                    UPDATE schedules
                    SET next_run_at = ?, last_run_id = ?, status = 'claimed',
                        claim_owner = ?, claim_slot = ?, claimed_at = ?, claim_missed = ?
                    WHERE schedule_id = ? AND status = 'active' AND next_run_at = ?
                    RETURNING *
                    """,
                    (new_next_run_at, claim_run_id, claimer, due_at, now_ts, missed_slots, sid, due_at),
                ).fetchall()
                if len(returned) != 1:
                    continue
                if not lease_renewed:
                    renew_owner_lease_locked(conn, claimer)
                    lease_renewed = True
                _record_run(conn, schedule_run_id=claim_run_id, schedule_id=sid, room_id=rid, slot=due_at,
                            missed=missed_slots, status="claimed", now=now_ts, owner_id=claimer)

                sched = self._row_to_schedule(returned[0])
                sched["owner_id"] = claimer
                sched["claim_run_id"] = claim_run_id
                sched["claimed_slot_at"] = due_at
                sched["missed_intervals"] = missed_slots
                sched["coalesced"] = missed_slots > 0
                claimed.append(sched)

        if claimer == self.owner_id and claimed:
            self._lease_renewed_at = time.time()
        return claimed

    # ------------------------------------------------------------------ owner lease & sleep/wake

    def _observe_wake(self) -> Optional[Tuple[float, float]]:
        """The wall-clock interval slept through since the previous tick, if the clocks diverged.

        A host sleep stops `time.monotonic()` but not `time.time()`; `WallClockJumpDetector` reports the
        difference. The claim pass then treats slots due inside the interval as missed (`missed_policy`).
        """
        jumps = self.clock.jumps_after(self._wake_cursor)
        if not jumps:
            return None
        self._wake_cursor = jumps[-1].after_wall
        window = (min(j.before_wall for j in jumps), max(j.after_wall for j in jumps))
        logger.info("scheduler %s: host slept %.0fs; slots due while asleep follow their missed_policy",
                    self.owner_id, sum(j.seconds for j in jumps))
        return window

    def _recently_woke(self) -> bool:
        """True within one lease TTL after a detected sleep.

        Every process of the host slept, so every owner lease looks expired until its owner renews it
        (at most one renewal interval after wake). Declaring owners dead in that window would take
        over live dispatches; the verdict waits one TTL instead.
        """
        now_wall, _ = self.clock.observe()
        return bool(self.clock.jumps_after(now_wall - OWNER_LEASE_TTL_SECONDS))

    def _renew_owner_lease_if_due(self, own_inflight: bool) -> None:
        """Keep the process lease alive while this owner holds claims; no write on idle ticks."""
        if not own_inflight:
            return
        now_wall = time.time()
        if now_wall - self._lease_renewed_at < _OWNER_LEASE_RENEW_AFTER:
            return
        with self.log._write_quiet() as conn:
            renew_owner_lease_locked(conn, self.owner_id)
        self._lease_renewed_at = now_wall

    def release_owner_lease(self) -> bool:
        """Release this owner's process lease unless one of its dispatches may be in flight or it has open effects.

        Its remaining `claimed` slots (no side effect yet) become available to other schedulers at once;
        `dispatching` slots keep the lease so nobody re-dispatches them.
        """
        if self._lease_renewed_at == float("-inf"):
            return False  # this instance never held its lease: nothing to release, no write
        with self.log._write_quiet() as conn:
            # The same process lease proves the owner's open effects alive (`turns/effects.py`, plan Anhang C).
            busy = conn.execute(
                "SELECT 1 FROM schedules WHERE status = 'dispatching' AND claim_owner = ? "
                "UNION ALL SELECT 1 FROM effects WHERE owner_id = ? AND status IN ('pending', 'running') LIMIT 1",
                (self.owner_id, self.owner_id),
            ).fetchone()
            if busy is not None:
                return False
            released = release_owner_lease_locked(conn, self.owner_id) > 0
        self._lease_renewed_at = float("-inf")
        return released

    # ------------------------------------------------------------------ state updates & audit logging

    def _update_after_gate_failure(
        self,
        schedule_id: str,
        *,
        new_status: str,
        claim_run_id: str,
        budget_patch: Dict[str, Any],
        restore_next_run_at: Optional[float] = None,
        history_status: Optional[str] = None,
        error: str = "",
    ) -> None:
        now_ts = time.time()
        with self.log._write() as conn:
            row = conn.execute(
                "SELECT kind, room_id, next_run_at, budget_json, last_run_id, claim_slot, claim_missed "
                "FROM schedules WHERE schedule_id = ?",
                (schedule_id,),
            ).fetchone()
            if row is None:
                return
            budget = _safe_json_loads(row["budget_json"], {})
            budget.update(redact_nested(budget_patch))
            next_run = row["next_run_at"]
            if str(row["kind"]) == "once" and next_run is None and restore_next_run_at is not None:
                next_run = float(restore_next_run_at)
            cur = conn.execute(
                f"UPDATE schedules SET status = ?, next_run_at = ?, budget_json = ?, {_CLEAR_CLAIM} "
                "WHERE schedule_id = ? AND last_run_id = ?",
                (new_status, next_run, json.dumps(budget, ensure_ascii=False), schedule_id, claim_run_id),
            )
            if cur.rowcount == 1 and row["claim_slot"] is not None:
                _record_run(conn, schedule_run_id=claim_run_id, schedule_id=schedule_id, room_id=str(row["room_id"]),
                            slot=float(row["claim_slot"]), missed=int(row["claim_missed"] or 0),
                            status=history_status or new_status, now=now_ts, finished=True, error=error)

    def _begin_dispatch(self, sched: Dict[str, Any]) -> bool:
        """`claimed -> dispatching` for the own claim or one whose owner's lease expired (takeover)."""
        now_wall = time.time()
        with self.log._write() as conn:
            taken = conn.execute(
                f"""
                UPDATE schedules SET status = 'dispatching', claim_owner = ?
                WHERE schedule_id = ? AND last_run_id = ? AND status = 'claimed'
                  AND (claim_owner = ? OR NOT {_OWNER_LIVE})
                RETURNING claim_slot, claim_missed
                """,
                (self.owner_id, sched["schedule_id"], sched["last_run_id"], self.owner_id, now_wall),
            ).fetchall()
            if len(taken) != 1:
                return False
            renew_owner_lease_locked(conn, self.owner_id)
            _record_run(conn, schedule_run_id=sched["last_run_id"], schedule_id=sched["schedule_id"],
                        room_id=sched["room_id"], slot=float(taken[0]["claim_slot"]),
                        missed=int(taken[0]["claim_missed"] or 0), status="dispatching", now=time.time(),
                        owner_id=self.owner_id)
        self._lease_renewed_at = time.time()
        if sched["claim_owner"] != self.owner_id:
            logger.info("scheduler %s took over claim %s of %s (owner lease expired)",
                        self.owner_id, sched["last_run_id"], sched["claim_owner"] or "<none>")
        return True

    def _finish_dispatch(self, sched: Dict[str, Any], run_id: str,
                         run: Optional[Dict[str, Any]] = None) -> None:
        """Settle a dispatch: counters are incremented in SQL, never written back from a snapshot."""
        budget = sched["budget"]
        status = "completed" if sched["kind"] == "once" else "active"
        tokens, usd, seconds = 0, 0.0, 0.0
        history_status, error = "dispatched", ""
        if run is not None:
            history_status = str(run["status"])
            if run["status"] != "completed":
                status = "needs_reconcile"
            seconds = max(0.0, run["completed_at"] - run["created_at"])
            seat_state = run["seat_states"].get(sched["seat_handle"]) or {}
            usage = seat_state.get("usage") or {}
            if "total_tokens" in usage:
                tokens = int(float(usage["total_tokens"]))
            if seat_state.get("cost_reported") and usage.get("cost_usd") is not None:
                usd = float(usage["cost_usd"])
            elif budget.get("budget_usd") is not None:
                status = "needs_reconcile"
                error = t("scheduler.unknown_cost")
        now_ts = time.time()
        with self.log._write() as conn:
            cur = conn.execute(
                f"""
                UPDATE schedules
                SET status = ?, last_run_id = ?, used_runs = used_runs + 1, used_tokens = used_tokens + ?,
                    used_usd = used_usd + ?, used_seconds = used_seconds + ?, {_CLEAR_CLAIM}
                WHERE schedule_id = ? AND last_run_id = ? AND status = 'dispatching'
                RETURNING room_id, budget_json
                """,
                (status, run_id, tokens, usd, seconds, sched["schedule_id"], sched["last_run_id"]),
            ).fetchall()
            if len(cur) != 1:
                return
            if error:
                stored = _safe_json_loads(cur[0]["budget_json"], {})
                stored["last_error"] = error
                conn.execute("UPDATE schedules SET budget_json = ? WHERE schedule_id = ?",
                             (json.dumps(stored, ensure_ascii=False), sched["schedule_id"]))
            slot = sched["claim_slot"] if sched["claim_slot"] is not None else sched.get("claimed_slot_at")
            if slot is not None:
                _record_run(conn, schedule_run_id=sched["last_run_id"], schedule_id=sched["schedule_id"],
                            room_id=str(cur[0]["room_id"]), slot=float(slot), missed=sched["claim_missed"],
                            status=history_status, now=now_ts, run_id=run_id, finished=True, error=error)

    def _settle_dispatches(self) -> List[Dict[str, Any]]:
        """Settle `dispatching` rows; returns them (the tick derives the own in-flight state from them)."""
        with self.log._read() as conn:
            rows = conn.execute("SELECT * FROM schedules WHERE status = 'dispatching'").fetchall()
        schedules = self._rows_to_schedules(rows, "dispatching")
        defer_takeover = bool(schedules) and self._recently_woke()
        for sched in schedules:
            try:
                self._settle_one_dispatch(sched, defer_takeover=defer_takeover)
            except Exception:
                # One bad row must never stop settlement of the others (or kill the loop).
                if _LIMITER.allow(f"settle:{sched['schedule_id']}"):
                    logger.exception("scheduler: settling dispatch %s failed", sched["schedule_id"])
        return schedules

    def _settle_one_dispatch(self, sched: Dict[str, Any], *, defer_takeover: bool = False) -> None:
        slot_id = sched["last_run_id"]
        run = self.log.get_run(slot_id)
        if run and run["completed_at"] is not None:
            self._finish_dispatch(sched, slot_id, run)
            return
        if run is not None:
            return
        if self._valid_claim(sched, require_owner=True) is None:
            self._quarantine_malformed(sched, from_status="dispatching")
            return
        if sched["claim_owner"] == self.owner_id or defer_takeover:
            return  # our own dispatch is in progress, or every lease is still catching up after a sleep
        now_wall = time.time()
        # Owner death is decided by its lease inside the recovery transaction (a renewal cannot race it).
        with self.log._write() as conn:
            observed = conn.execute(
                "SELECT 1 FROM request_dedup WHERE client_request_id = ? "
                "UNION ALL SELECT 1 FROM runs WHERE run_id = ? LIMIT 1", (slot_id, slot_id),
            ).fetchone()
            status = "claimed" if observed is None and self.journaled_dispatch else "needs_reconcile"
            recovered = conn.execute(
                f"UPDATE schedules SET status = ? WHERE schedule_id = ? AND last_run_id = ? "
                f"AND status = 'dispatching' AND claim_owner = ? AND NOT EXISTS (SELECT 1 FROM runs WHERE run_id = ?) "
                f"AND NOT {_OWNER_LIVE} RETURNING claim_slot, claim_missed",
                (status, sched["schedule_id"], slot_id, sched["claim_owner"], slot_id, now_wall),
            ).fetchall()
            if len(recovered) == 1:
                logger.warning("scheduler: owner %s of dispatch %s is gone (lease expired); slot -> %s",
                               sched["claim_owner"], slot_id, status)
                _record_run(conn, schedule_run_id=slot_id, schedule_id=sched["schedule_id"], room_id=sched["room_id"],
                            slot=float(recovered[0]["claim_slot"]), missed=int(recovered[0]["claim_missed"] or 0),
                            status=status, now=time.time(), finished=status != "claimed",
                            error="" if status == "claimed" else "owner lease expired during dispatch")

    # ------------------------------------------------------------------ malformed-row containment

    @staticmethod
    def _valid_claim(sched: Dict[str, Any], *, require_owner: bool) -> Optional[Tuple[float, int]]:
        """Return `(slot, missed)` from the claim columns if they have the expected shape, else ``None``."""
        slot = sched.get("claim_slot")
        if slot is None or (require_owner and not sched.get("claim_owner")):
            logger.debug("scheduler claim of %s lacks its slot or owner", sched.get("schedule_id"))
            return None
        return float(slot), int(sched.get("claim_missed") or 0)

    def _rows_to_schedules(self, rows: Sequence[sqlite3.Row], status: str) -> List[Dict[str, Any]]:
        """Map rows, quarantining any row that cannot even be decoded."""
        out: List[Dict[str, Any]] = []
        for row in rows:
            try:
                out.append(self._row_to_schedule(row))
            except (KeyError, TypeError, ValueError, IndexError):
                sid = ""
                try:
                    sid = str(row["schedule_id"])
                except (KeyError, IndexError, TypeError):
                    logger.debug("schedule row without a usable schedule_id; skipping it", exc_info=True)
                logger.warning("scheduler: undecodable %s schedule row %r", status, sid, exc_info=True)
                if sid:
                    self._quarantine_malformed({"schedule_id": sid}, from_status=status)
        return out

    def _quarantine_malformed(self, sched: Dict[str, Any], *, from_status: str) -> None:
        """Move a malformed claimed/dispatching row to ``needs_reconcile`` in its own transaction."""
        sid = str(sched.get("schedule_id") or "")
        logger.warning("scheduler: malformed claim on schedule %r (status=%s); moving to needs_reconcile",
                     sid, from_status)
        reason = t("scheduler.malformed_claim")
        with self.log._write() as conn:
            row = conn.execute("SELECT budget_json, last_run_id FROM schedules WHERE schedule_id = ?", (sid,)).fetchone()
            if row is None:
                return
            budget = _safe_json_loads(row["budget_json"], {})
            budget.pop("_claim", None)
            budget["last_error"] = reason
            cur = conn.execute(
                f"UPDATE schedules SET status = 'needs_reconcile', budget_json = ?, {_CLEAR_CLAIM} "
                "WHERE schedule_id = ? AND status = ?",
                (json.dumps(budget, ensure_ascii=False), sid, from_status),
            )
            if cur.rowcount == 1:
                conn.execute(
                    "UPDATE schedule_runs SET status = 'needs_reconcile', finished_at = ?, error = ? "
                    "WHERE schedule_run_id = ?", (time.time(), reason, str(row["last_run_id"] or "")),
                )

    def _log_system_note(
        self,
        *,
        room_id: str,
        seat_handle: str,
        content: str,
        metadata: Dict[str, Any],
    ) -> None:
        def still_current(conn: sqlite3.Connection) -> None:
            # A rewind can remove the observation after a policy decision, right
            # before the scheduler appends its notice. Check inside that write.
            if not conn.execute(
                "SELECT 1 FROM schedules WHERE room_id=? AND schedule_id=? AND last_run_id=?",
                (room_id, metadata["schedule_id"], metadata["claim_run_id"]),
            ).fetchone():
                raise ValueError("Obsolete observation slot")

        try:
            self.log.append_event(
                room_id,
                guard=still_current if is_work_check(metadata) else None,
                author_seat=seat_handle,
                kind="system_note",
                content=content,
                metadata=metadata,
            )
        except Exception:
            # Room may have been deleted concurrently; do not break scheduler tick.
            logger.debug("scheduler: system note for room %s failed", room_id, exc_info=True)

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
        wake_window = self._observe_wake()
        dispatching = self._settle_dispatches()
        self.claim_due_schedules(self.owner_id, now=now_ts, wake_window=wake_window)
        now_wall = time.time()
        with self.log._read() as conn:
            # Own claims, plus claims whose owner's lease expired (crashed or shut down owner).
            claimed_rows = conn.execute(
                f"SELECT * FROM schedules WHERE status = 'claimed' AND (claim_owner = ? OR NOT {_OWNER_LIVE}) "
                "ORDER BY created_at",
                (self.owner_id, now_wall),
            ).fetchall()
        claimed = self._rows_to_schedules(claimed_rows, "claimed")
        self._renew_owner_lease_if_due(any(s["claim_owner"] == self.owner_id for s in dispatching))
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
        claim = self._valid_claim(sched, require_owner=False)
        if claim is None:
            self._quarantine_malformed(sched, from_status="claimed")
            return
        if not self.is_enabled() or not self._begin_dispatch(sched):
            return
        claim_run_id = sched["last_run_id"]
        slot, missed = claim
        sched.update(claim_run_id=claim_run_id, owner_id=self.owner_id, claim_owner=self.owner_id,
                     claimed_slot_at=slot, missed_intervals=missed, coalesced=bool(missed))

        # 1. Runtime authorization / policy re-verification at trigger time.
        if self.check_policy_fn is not None:
            try:
                policy_ok, policy_reason = _evaluate_gate_result(
                    self.check_policy_fn(dict(sched)),
                    default_reason=t("scheduler.policy"),
                )
            except Exception:
                logger.warning("scheduler policy gate raised; failing closed", exc_info=True)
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
                    error=clean_reason,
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
                logger.warning("scheduler budget gate raised; failing closed", exc_info=True)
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
                error=clean_reason,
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
                logger.warning("scheduler provider-conflict check raised; failing closed", exc_info=True)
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
                    history_status="provider_conflict",
                    error=reason,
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
            logger.debug("scheduled dispatch failed; recorded on the schedule", exc_info=True)
            err_text = redact_text(str(exc))[:500]
            self._update_after_gate_failure(sid, new_status="needs_reconcile", claim_run_id=claim_run_id,
                                            budget_patch={"last_error": err_text}, history_status="dispatch_error",
                                            error=err_text)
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
            except Exception:  # noqa: BLE001 - counted and logged with traceback by warn_critical
                # Never die silently: a persistent failure must be visible (rate-limited, always counted).
                warn_critical(logger, CRITICAL_SCHEDULER_TICK, "scheduler tick failed",
                              limiter=_LIMITER, key="run_loop", level=logging.ERROR)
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
        """Stop the background scheduler thread cleanly and hand over claims that have no side effect yet."""
        with self._state_lock:
            thread = self._thread
            self._stop_event.set()
        if thread is not None and thread.is_alive():
            thread.join(timeout=max(0.1, float(timeout)))
        with self._state_lock:
            if self._thread is thread and (thread is None or not thread.is_alive()):
                self._thread = None
        try:
            self.release_owner_lease()
        except Exception:
            # Not fatal: the lease expires on its own after OWNER_LEASE_TTL_SECONDS.
            logger.warning("scheduler %s could not release its owner lease", self.owner_id, exc_info=True)

    def is_running(self) -> bool:
        with self._state_lock:
            return self._thread is not None and self._thread.is_alive()
