"""Durable multi-provider schedule ledger & worker loop for Concile."""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import threading
import time
import uuid
from typing import Any, Callable, Dict, List, Optional, Sequence

from concile.event_log import EventLog
from concile.i18n import resolve_locale, t, use_locale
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
    ScheduleError,
    ScheduleConflictError,
    ScheduleExpressionError,
    _safe_json_loads,
    normalize_execution_owner,
    normalize_schedule_expr,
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
        for sched in self._rows_to_schedules(rows, "dispatching"):
            try:
                self._settle_one_dispatch(sched)
            except Exception:
                # One bad row must never stop settlement of the others (or kill the loop).
                if _LIMITER.allow(f"settle:{sched['schedule_id']}"):
                    logger.exception("scheduler: settling dispatch %s failed", sched["schedule_id"])

    def _settle_one_dispatch(self, sched: Dict[str, Any]) -> None:
        slot_id = sched["last_run_id"]
        run = self.log.get_run(slot_id)
        if run and run["completed_at"] is not None:
            self._finish_dispatch(sched, slot_id, run)
            return
        if run is not None:
            return
        claim = self._valid_claim(sched.get("budget"), require_pid=True)
        if claim is None:
            self._quarantine_malformed(sched, from_status="dispatching")
            return
        if not self.log._pid_alive(int(claim["pid"])):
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

    # ------------------------------------------------------------------ malformed-row containment

    @staticmethod
    def _valid_claim(budget: Any, *, require_pid: bool) -> Optional[Dict[str, Any]]:
        """Return the persisted ``_claim`` dict if it has the expected shape, else ``None``."""
        if not isinstance(budget, dict):
            return None
        claim = budget.get("_claim")
        if not isinstance(claim, dict):
            return None
        try:
            float(claim["slot"])
            int(claim["missed"])
            if require_pid:
                int(claim["pid"])
        except (KeyError, TypeError, ValueError, OverflowError):
            logger.debug("scheduler claim record is malformed; ignoring it", exc_info=True)
            return None
        return claim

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
            row = conn.execute("SELECT budget_json FROM schedules WHERE schedule_id = ?", (sid,)).fetchone()
            if row is None:
                return
            budget = _safe_json_loads(row["budget_json"], {})
            budget.pop("_claim", None)
            budget["last_error"] = reason
            conn.execute(
                "UPDATE schedules SET status = 'needs_reconcile', budget_json = ? "
                "WHERE schedule_id = ? AND status = ?",
                (json.dumps(budget, ensure_ascii=False), sid, from_status),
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
        self._settle_dispatches()
        self.claim_due_schedules(self.owner_id, now=now_ts)
        with self.log._read() as conn:
            claimed_rows = conn.execute("SELECT * FROM schedules WHERE status = 'claimed' ORDER BY created_at").fetchall()
        claimed = self._rows_to_schedules(claimed_rows, "claimed")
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
        claim = self._valid_claim(sched.get("budget"), require_pid=False)
        if claim is None:
            self._quarantine_malformed(sched, from_status="claimed")
            return
        if not self.is_enabled() or not self._begin_dispatch(sched):
            return
        claim_run_id = sched["last_run_id"]
        sched.update(claim_run_id=claim_run_id, owner_id=self.owner_id, claimed_slot_at=float(claim["slot"]),
                     missed_intervals=int(claim["missed"]), coalesced=bool(int(claim["missed"])))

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
