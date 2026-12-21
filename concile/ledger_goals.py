"""Durable goal and attempt lifecycle ledger operations."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import time
import uuid
from typing import Any, Dict, FrozenSet, List, Optional

from concile.i18n import keyed_error
from concile.ledger_common import (
    DRAIN_BLOCKING_GOAL_STATUSES,
    Fence,
    LeaseConflictError,
    OPEN_GOAL_STATUSES,
    StaleInteractionError,
    TERMINAL_ATTEMPT_STATUSES,
    TERMINAL_GOAL_STATUSES,
    VALID_ATTEMPT_STATUSES,
    VALID_GOAL_STATUSES,
    AttemptStatus,
    GoalStatus,
    StatusEntity,
    _safe_json_loads,
    transition,
)
from concile.redaction import (
    normalize_seat_handle,
    redact_nested,
    redact_text,
    truncate_text,
    validate_id,
)

class LedgerGoalMixin:
    """Durable goal and attempt lifecycle ledger operations."""

    @staticmethod
    def _row_to_goal(row: sqlite3.Row) -> Dict[str, Any]:
        return {
            "goal_id": row["goal_id"],
            "room_id": row["room_id"],
            "seat_handle": row["seat_handle"],
            "provider": row["provider"],
            "revision": int(row["revision"]),
            "objective": row["objective"],
            "objective_sha256": row["objective_sha256"],
            "acceptance_criteria": row["acceptance_criteria"],
            "status": row["status"],
            "provider_goal_id": row["provider_goal_id"],
            "provider_goal_created_at": row["provider_goal_created_at"],
            "external_thread_id": row["external_thread_id"],
            "budget_tokens": row["budget_tokens"],
            "budget_usd": row["budget_usd"],
            "budget_seconds": row["budget_seconds"],
            "used_tokens": int(row["used_tokens"] or 0),
            "used_usd": float(row["used_usd"] or 0.0),
            "used_seconds": int(row["used_seconds"] or 0),
            "checkpoint": _safe_json_loads(row["checkpoint_json"], {}),
            "last_reconcile": _safe_json_loads(row["last_reconcile_json"], {}),
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "completed_at": row["completed_at"],
        }

    @staticmethod
    def _row_to_attempt(row: sqlite3.Row) -> Dict[str, Any]:
        return {
            "attempt_id": row["attempt_id"],
            "goal_id": row["goal_id"],
            "run_id": row["run_id"],
            "seat_handle": row["seat_handle"],
            "external_thread_id": row["external_thread_id"],
            "external_turn_id": row["external_turn_id"],
            "status": row["status"],
            "interrupt_reason": row["interrupt_reason"],
            "workspace_anchor_before": _safe_json_loads(row["workspace_anchor_before_json"], {}),
            "workspace_anchor_after": _safe_json_loads(row["workspace_anchor_after_json"], {}),
            "external_effects": _safe_json_loads(row["external_effects_json"], {}),
            "partial_event_id": row["partial_event_id"],
            "tokens_delta": int(row["tokens_delta"] or 0),
            "cost_usd_delta": float(row["cost_usd_delta"] or 0.0),
            "duration_ms": int(row["duration_ms"] or 0),
            "started_at": row["started_at"],
            "ended_at": row["ended_at"],
        }

    def create_goal(
        self,
        *,
        room_id: str,
        seat_handle: str,
        provider: str,
        objective: str,
        acceptance_criteria: str = "",
        status: str = "created",
        provider_goal_id: str = "",
        external_thread_id: str = "",
        budget_tokens: Optional[int] = None,
        budget_usd: Optional[float] = None,
        budget_seconds: Optional[int] = None,
        goal_id: Optional[str] = None,
        fence: Optional[Fence] = None,
        require_free_owner: bool = False,
        expected_workspace: Optional[str] = None,
    ) -> Dict[str, Any]:
        rid = validate_id(room_id, "room_id")
        if not rid:
            raise ValueError("`room_id` is required.")
        handle = normalize_seat_handle(seat_handle)
        prov = str(provider or "").strip().lower()
        if not prov:
            raise ValueError("`provider` is required.")
        full_objective = redact_text(str(objective or "").strip())
        clean_obj = truncate_text(full_objective, 16_000)
        digest = hashlib.sha256(full_objective.encode("utf-8")).hexdigest() if clean_obj != full_objective else ""
        if not clean_obj:
            raise ValueError("`objective` must be non-empty.")
        clean_status = str(status or "created").strip().lower()
        if clean_status not in VALID_GOAL_STATUSES:
            raise ValueError(f"Invalid goal status: {status!r}")
        gid = validate_id(goal_id, "goal_id") if goal_id else f"goal_{uuid.uuid4().hex[:10]}"
        assert gid is not None
        now = time.time()
        with self.log._write() as conn:
            self._assert_fence_locked(conn, fence)
            self.log.assert_room_workspace(conn, rid, expected_workspace)
            if require_free_owner and conn.execute(
                "SELECT 1 FROM goals WHERE room_id=? AND seat_handle=? "
                "AND status NOT IN ('completed', 'cancelled', 'failed') LIMIT 1", (rid, handle)
            ).fetchone():
                raise keyed_error(LeaseConflictError, "goal.already_open", seat=handle)
            conn.execute(
                """
                INSERT INTO goals (
                    goal_id, room_id, seat_handle, provider, revision, objective, objective_sha256,
                    acceptance_criteria, status, provider_goal_id, external_thread_id,
                    budget_tokens, budget_usd, budget_seconds,
                    used_tokens, used_usd, used_seconds,
                    checkpoint_json, last_reconcile_json, created_at, updated_at, completed_at
                )
                VALUES (?, ?, ?, ?, 1, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 0.0, 0, '{}', '{}', ?, ?, ?)
                """,
                (
                    gid,
                    rid,
                    handle,
                    prov,
                    clean_obj,
                    digest,
                    truncate_text(redact_text(str(acceptance_criteria or "").strip()), 8_000),
                    clean_status,
                    str(provider_goal_id or ""),
                    str(external_thread_id or ""),
                    int(budget_tokens) if budget_tokens is not None else None,
                    float(budget_usd) if budget_usd is not None else None,
                    int(budget_seconds) if budget_seconds is not None else None,
                    now,
                    now,
                    now if clean_status in TERMINAL_GOAL_STATUSES else None,
                ),
            )
            row = conn.execute("SELECT * FROM goals WHERE goal_id = ?", (gid,)).fetchone()
        return self._row_to_goal(row)

    def get_goal(self, goal_id: str) -> Optional[Dict[str, Any]]:
        gid = validate_id(goal_id, "goal_id")
        if not gid:
            return None
        with self.log._read() as conn:
            row = conn.execute("SELECT * FROM goals WHERE goal_id = ?", (gid,)).fetchone()
        return self._row_to_goal(row) if row else None

    def list_goals(
        self,
        room_id: str,
        *,
        seat_handle: Optional[str] = None,
        open_only: bool = False,
        limit: int = 50,
        include_all_open: bool = False,
    ) -> List[Dict[str, Any]]:
        rid = validate_id(room_id, "room_id")
        if not rid:
            return []
        lim = max(1, min(int(limit), 200))
        clauses = ["room_id = ?"]
        params: List[Any] = [rid]
        if seat_handle:
            clauses.append("seat_handle = ?")
            params.append(normalize_seat_handle(seat_handle))
        if open_only:
            placeholders = ",".join("?" for _ in OPEN_GOAL_STATUSES)
            clauses.append(f"status IN ({placeholders})")
            params.extend(sorted(OPEN_GOAL_STATUSES))
        where = " AND ".join(clauses)
        recent = f"FROM goals WHERE {where} ORDER BY updated_at DESC, goal_id LIMIT ?"
        query = f"SELECT * {recent}"
        bindings = [*params, lim]
        if include_all_open:
            placeholders = ",".join("?" for _ in OPEN_GOAL_STATUSES)
            query = (f"SELECT * FROM goals WHERE goal_id IN (SELECT * FROM (SELECT goal_id {recent}) UNION ALL "
                     f"SELECT goal_id FROM goals WHERE {where} AND status IN ({placeholders})) "
                     "ORDER BY updated_at DESC, goal_id")
            bindings.extend(params + sorted(OPEN_GOAL_STATUSES))
        with self.log._read() as conn:
            rows = conn.execute(query, bindings).fetchall()
        return [self._row_to_goal(r) for r in rows]

    def list_open_goals(self, *, room_id: Optional[str] = None, limit: Optional[int] = None,
                        statuses: FrozenSet[str] = OPEN_GOAL_STATUSES) -> List[Dict[str, Any]]:
        """List all non-terminal goals across all rooms (or scoped to `room_id`)."""
        placeholders = ",".join("?" for _ in statuses)
        clauses = [f"status IN ({placeholders})"]
        params: List[Any] = sorted(statuses)
        if room_id:
            rid = validate_id(room_id, "room_id")
            if not rid:
                return []
            clauses.append("room_id = ?")
            params.append(rid)
        query = f"SELECT * FROM goals WHERE {' AND '.join(clauses)} ORDER BY updated_at DESC, goal_id"
        if limit is not None:
            query += " LIMIT ?"
            params.append(max(1, int(limit)))
        with self.log._read() as conn:
            rows = conn.execute(query, params).fetchall()
        return [self._row_to_goal(r) for r in rows]

    def worker_activity(self) -> Dict[str, Any]:
        """Read drain blockers from one SQLite snapshot without loading transcripts or goal evidence."""
        placeholders = ",".join("?" for _ in DRAIN_BLOCKING_GOAL_STATUSES)
        with self.log._read() as conn:
            conn.execute("BEGIN")
            try:
                activity = self.log.active_run_summary(connection=conn)
                rows = conn.execute(
                    f"SELECT goal_id, room_id, seat_handle, status, revision FROM goals WHERE status IN ({placeholders}) "
                    "ORDER BY updated_at DESC, goal_id", sorted(DRAIN_BLOCKING_GOAL_STATUSES),
                ).fetchall()
            finally:
                conn.rollback()
        return {**activity, "active_goals": [dict(row) for row in rows], "active_goal_count": len(rows)}

    def get_active_seat_goal(self, room_id: str, seat_handle: str) -> Optional[Dict[str, Any]]:
        goals = self.list_goals(room_id, seat_handle=seat_handle, open_only=True, limit=1)
        return goals[0] if goals else None

    def transition_goal(
        self,
        goal_id: str,
        *,
        status: Optional[str] = None,
        provider_goal_id: Optional[str] = None,
        provider_goal_created_at: Optional[int] = None,
        external_thread_id: Optional[str] = None,
        checkpoint: Optional[Dict[str, Any]] = None,
        last_reconcile: Optional[Dict[str, Any]] = None,
        budget_tokens: Optional[int] = None,
        budget_usd: Optional[float] = None,
        budget_seconds: Optional[int] = None,
        used_tokens_delta: int = 0,
        used_usd_delta: float = 0.0,
        used_seconds_delta: int = 0,
        expected_revision: Optional[int] = None,
        fence: Optional[Fence] = None,
        reconciled_attempt_id: str = "",
        status_probe: bool = False,
    ) -> Dict[str, Any]:
        gid = validate_id(goal_id, "goal_id")
        if not gid:
            raise ValueError("`goal_id` is required.")
        if status is not None and status not in VALID_GOAL_STATUSES:
            raise ValueError(f"Invalid goal status: {status!r}")
        now = time.time()
        with self.log._write() as conn:
            self._assert_fence_locked(conn, fence)
            cur = conn.execute("SELECT * FROM goals WHERE goal_id = ?", (gid,)).fetchone()
            if cur is None:
                raise ValueError(f"Unknown goal_id: {gid}")
            cur_rev = int(cur["revision"])
            if expected_revision is not None and cur_rev != int(expected_revision):
                raise StaleInteractionError(
                    f"Goal {gid} revision mismatch: expected {expected_revision}, current {cur_rev}."
                )
            if status_probe and conn.execute(
                "SELECT 1 FROM goal_attempts WHERE goal_id=? AND status IN ('reserved','running') LIMIT 1",
                (gid,),
            ).fetchone():
                # The owner commits the attempt's final status and usage. Charging an
                # interim cumulative snapshot here would charge those tokens twice.
                return self._row_to_goal(cur)
            if cur["status"] in TERMINAL_GOAL_STATUSES:
                if status not in (None, cur["status"]):
                    raise StaleInteractionError(f"Goal {gid} already ended with status {cur['status']}.")
                return self._row_to_goal(cur)
            if status is not None:
                transition(StatusEntity.GOAL, cur["status"], status, subject=gid)
            if reconciled_attempt_id:
                latest = conn.execute(
                    "SELECT attempt_id, run_id FROM goal_attempts WHERE goal_id=? "
                    "ORDER BY started_at DESC, rowid DESC LIMIT 1", (gid,),
                ).fetchone()
                if latest is None or latest["attempt_id"] != reconciled_attempt_id:
                    raise StaleInteractionError("Recovery attempt was superseded.")
                if conn.execute("SELECT 1 FROM runs WHERE run_id=? AND status='running'",
                                (latest["run_id"],)).fetchone():
                    raise keyed_error(LeaseConflictError, "lease.previous_run_active")
                conn.execute(self._RELEASE_LEASE + "WHERE attempt_id=? AND run_id=?",
                             (reconciled_attempt_id, latest["run_id"]))
            new_status = status if status is not None else str(cur["status"])
            new_pgid = str(provider_goal_id) if provider_goal_id is not None else str(cur["provider_goal_id"])
            new_generation = cur["provider_goal_created_at"] if provider_goal_created_at is None else provider_goal_created_at
            if ((cur["provider_goal_id"] and new_pgid != cur["provider_goal_id"])
                    or (cur["provider_goal_created_at"] is not None and new_generation != cur["provider_goal_created_at"])):
                raise StaleInteractionError("Provider goal identity changed.")
            new_tid = str(external_thread_id) if external_thread_id is not None else str(cur["external_thread_id"])
            new_bt = int(budget_tokens) if budget_tokens is not None else cur["budget_tokens"]
            new_bu = float(budget_usd) if budget_usd is not None else cur["budget_usd"]
            new_bs = int(budget_seconds) if budget_seconds is not None else cur["budget_seconds"]
            new_ut = max(0, int(cur["used_tokens"] or 0) + int(used_tokens_delta or 0))
            new_uu = max(0.0, float(cur["used_usd"] or 0.0) + float(used_usd_delta or 0.0))
            new_us = max(0, int(cur["used_seconds"] or 0) + int(used_seconds_delta or 0))
            new_cp = (
                json.dumps(redact_nested(checkpoint), ensure_ascii=False)
                if checkpoint is not None
                else cur["checkpoint_json"]
            )
            new_rec = (
                json.dumps(redact_nested(last_reconcile), ensure_ascii=False)
                if last_reconcile is not None
                else cur["last_reconcile_json"]
            )
            completed_at = now if new_status in TERMINAL_GOAL_STATUSES else None
            conn.execute(
                """
                UPDATE goals
                SET revision = revision + 1,
                    status = ?,
                    provider_goal_id = ?,
                    provider_goal_created_at = ?,
                    external_thread_id = ?,
                    budget_tokens = ?,
                    budget_usd = ?,
                    budget_seconds = ?,
                    used_tokens = ?,
                    used_usd = ?,
                    used_seconds = ?,
                    checkpoint_json = ?,
                    last_reconcile_json = ?,
                    updated_at = ?,
                    completed_at = ?
                WHERE goal_id = ?
                """,
                (
                    new_status,
                    new_pgid,
                    new_generation,
                    new_tid,
                    new_bt,
                    new_bu,
                    new_bs,
                    new_ut,
                    new_uu,
                    new_us,
                    new_cp,
                    new_rec,
                    now,
                    completed_at,
                    gid,
                ),
            )
            row = conn.execute("SELECT * FROM goals WHERE goal_id = ?", (gid,)).fetchone()
        return self._row_to_goal(row)

    def create_attempt(
        self,
        *,
        goal_id: str,
        run_id: str,
        seat_handle: str,
        external_thread_id: str = "",
        external_turn_id: str = "",
        status: str = "reserved",
        workspace_anchor_before: Optional[Dict[str, Any]] = None,
        external_effects: Optional[Dict[str, Any]] = None,
        attempt_id: Optional[str] = None,
        fence: Optional[Fence] = None,
    ) -> Dict[str, Any]:
        gid = validate_id(goal_id, "goal_id")
        if not gid:
            raise ValueError("`goal_id` is required.")
        rid = validate_id(run_id, "run_id") or ""
        handle = normalize_seat_handle(seat_handle)
        clean_status = str(status or "reserved").strip().lower()
        if clean_status not in VALID_ATTEMPT_STATUSES:
            raise ValueError(f"Invalid attempt status: {status!r}")
        aid = validate_id(attempt_id, "attempt_id") if attempt_id else f"att_{uuid.uuid4().hex[:10]}"
        assert aid is not None
        now = time.time()
        with self.log._write() as conn:
            self._assert_fence_locked(conn, fence)
            conn.execute(
                """
                INSERT INTO goal_attempts (
                    attempt_id, goal_id, run_id, seat_handle,
                    external_thread_id, external_turn_id, status, interrupt_reason,
                    workspace_anchor_before_json, workspace_anchor_after_json,
                    external_effects_json, partial_event_id,
                    tokens_delta, cost_usd_delta, duration_ms, started_at, ended_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, '', ?, '{}', ?, '', 0, 0.0, 0, ?, NULL)
                """,
                (
                    aid,
                    gid,
                    rid,
                    handle,
                    str(external_thread_id or ""),
                    str(external_turn_id or ""),
                    clean_status,
                    json.dumps(redact_nested(workspace_anchor_before or {}), ensure_ascii=False),
                    json.dumps(redact_nested(external_effects or {}), ensure_ascii=False),
                    now,
                ),
            )
            row = conn.execute("SELECT * FROM goal_attempts WHERE attempt_id = ?", (aid,)).fetchone()
        return self._row_to_attempt(row)

    def get_attempt(self, attempt_id: str) -> Optional[Dict[str, Any]]:
        aid = validate_id(attempt_id, "attempt_id")
        if not aid:
            return None
        with self.log._read() as conn:
            row = conn.execute("SELECT * FROM goal_attempts WHERE attempt_id = ?", (aid,)).fetchone()
        return self._row_to_attempt(row) if row else None

    def list_attempts(self, goal_id: str, *, limit: int = 50) -> List[Dict[str, Any]]:
        gid = validate_id(goal_id, "goal_id")
        if not gid:
            return []
        with self.log._read() as conn:
            rows = conn.execute(
                "SELECT * FROM goal_attempts WHERE goal_id = ? ORDER BY started_at DESC, rowid DESC LIMIT ?",
                (gid, max(1, min(int(limit), 200))),
            ).fetchall()
        return [self._row_to_attempt(r) for r in rows]

    def finish_unstarted_attempt(self, attempt_id, *, run_id, cancelled, resume):
        """Settle a reserved attempt without acquiring a lease or affecting another run."""
        with self.log._write() as conn:
            self._finish_unstarted_locked(conn, attempt_id, run_id, cancelled, resume)

    def reconcile_unstarted_attempt(self, goal: Dict[str, Any], attempt: Dict[str, Any]) -> bool:
        """Settle a first reservation withdrawn by Stop on older workers.

        SeatTurn must persist active/running before provider execution. A sibling writer may have
        changed the workspace, so use this seat's own dispatch evidence under the writer lock.
        """
        if goal["status"] != "created" or attempt["status"] != "reserved":
            return False
        with self.log._write() as conn:
            row = conn.execute(
                """SELECT a.external_effects_json, r.seat_states_json, g.seat_handle
                   FROM goals g JOIN goal_attempts a ON a.goal_id=g.goal_id AND a.seat_handle=g.seat_handle
                   JOIN runs r ON r.run_id=a.run_id AND r.room_id=g.room_id
                   WHERE g.goal_id=? AND g.revision=? AND g.status='created'
                     AND g.external_thread_id='' AND g.provider_goal_id=''
                     AND a.attempt_id=? AND a.run_id=? AND a.status='reserved'
                     AND a.external_thread_id='' AND a.external_turn_id='' AND a.partial_event_id=''
                     AND r.status='cancelled' AND r.completed_at IS NOT NULL
                     AND NOT EXISTS (SELECT 1 FROM goal_attempts WHERE goal_id=g.goal_id AND attempt_id!=a.attempt_id)
                     AND NOT EXISTS (SELECT 1 FROM seat_leases WHERE attempt_id=a.attempt_id)""",
                (goal["goal_id"], goal["revision"], attempt["attempt_id"], attempt["run_id"]),
            ).fetchone()
            if row is None or _safe_json_loads(row["external_effects_json"], {}).get("mutating_sent") is not False:
                return False
            seat = _safe_json_loads(row["seat_states_json"], {}).get(row["seat_handle"])
            if not isinstance(seat, dict) or seat.get("status") != "cancelled" or any(
                seat.get(key) for key in ("transport", "thread_id", "turn_id", "outcome_unknown")
            ):
                return False
            self._finish_unstarted_locked(conn, attempt["attempt_id"], attempt["run_id"], cancelled=True, resume=False)
            return True

    @staticmethod
    def _finish_unstarted_locked(conn, attempt_id, run_id, cancelled, resume):
        now = time.time()
        attempt = conn.execute(
            "SELECT goal_id FROM goal_attempts WHERE attempt_id=? AND run_id=? AND status='reserved'",
            (attempt_id, run_id),
        ).fetchone()
        if attempt is None:
            return
        attempt_status = transition(StatusEntity.ATTEMPT, AttemptStatus.RESERVED,
                                    AttemptStatus.CANCELLED if cancelled else AttemptStatus.FAILED, subject=attempt_id)
        conn.execute("UPDATE goal_attempts SET status=?, ended_at=? WHERE attempt_id=?",
                     (attempt_status, now, attempt_id))
        # Compare-and-set below: only a `created`/`active` goal whose latest attempt this is settles.
        status = (GoalStatus.PAUSED if resume else (GoalStatus.CANCELLED if cancelled else GoalStatus.FAILED)).value
        conn.execute(
            """UPDATE goals SET status=?, revision=revision+1, updated_at=?, completed_at=?
               WHERE goal_id=? AND status IN ('created','active') AND ? = (
                   SELECT attempt_id FROM goal_attempts WHERE goal_id=goals.goal_id
                   ORDER BY started_at DESC, rowid DESC LIMIT 1)""",
            (status, now, None if resume else now, attempt["goal_id"], attempt_id),
        )

    def latest_attempt(self, goal_id: str) -> Optional[Dict[str, Any]]:
        items = self.list_attempts(goal_id, limit=1)
        return items[0] if items else None

    def update_attempt(
        self,
        attempt_id: str,
        *,
        status: Optional[str] = None,
        external_thread_id: Optional[str] = None,
        external_turn_id: Optional[str] = None,
        interrupt_reason: Optional[str] = None,
        workspace_anchor_before: Optional[Dict[str, Any]] = None,
        workspace_anchor_after: Optional[Dict[str, Any]] = None,
        external_effects: Optional[Dict[str, Any]] = None,
        partial_event_id: Optional[str] = None,
        tokens_delta: Optional[int] = None,
        cost_usd_delta: Optional[float] = None,
        duration_ms: Optional[int] = None,
        ended: bool = False,
        fence: Optional[Fence] = None,
    ) -> Dict[str, Any]:
        aid = validate_id(attempt_id, "attempt_id")
        if not aid:
            raise ValueError("`attempt_id` is required.")
        if status is not None and status not in VALID_ATTEMPT_STATUSES:
            raise ValueError(f"Invalid attempt status: {status!r}")
        now = time.time()
        with self.log._write() as conn:
            self._assert_fence_locked(conn, fence)
            cur = conn.execute("SELECT * FROM goal_attempts WHERE attempt_id = ?", (aid,)).fetchone()
            if cur is None:
                raise ValueError(f"Unknown attempt_id: {aid}")
            if status is not None:
                transition(StatusEntity.ATTEMPT, cur["status"], status, subject=aid)
            new_status = status if status is not None else str(cur["status"])
            ended_at = now if (ended or new_status in TERMINAL_ATTEMPT_STATUSES) else cur["ended_at"]
            conn.execute(
                """
                UPDATE goal_attempts
                SET status = ?,
                    external_thread_id = ?,
                    external_turn_id = ?,
                    interrupt_reason = ?,
                    workspace_anchor_before_json = ?,
                    workspace_anchor_after_json = ?,
                    external_effects_json = ?,
                    partial_event_id = ?,
                    tokens_delta = ?,
                    cost_usd_delta = ?,
                    duration_ms = ?,
                    ended_at = ?
                WHERE attempt_id = ?
                """,
                (
                    new_status,
                    str(external_thread_id) if external_thread_id is not None else str(cur["external_thread_id"]),
                    str(external_turn_id) if external_turn_id is not None else str(cur["external_turn_id"]),
                    redact_text(str(interrupt_reason))[:800] if interrupt_reason is not None else str(cur["interrupt_reason"]),
                    json.dumps(redact_nested(workspace_anchor_before), ensure_ascii=False)
                    if workspace_anchor_before is not None
                    else cur["workspace_anchor_before_json"],
                    json.dumps(redact_nested(workspace_anchor_after), ensure_ascii=False)
                    if workspace_anchor_after is not None
                    else cur["workspace_anchor_after_json"],
                    json.dumps(redact_nested(external_effects), ensure_ascii=False)
                    if external_effects is not None
                    else cur["external_effects_json"],
                    str(partial_event_id) if partial_event_id is not None else str(cur["partial_event_id"]),
                    int(tokens_delta) if tokens_delta is not None else int(cur["tokens_delta"] or 0),
                    float(cost_usd_delta) if cost_usd_delta is not None else float(cur["cost_usd_delta"] or 0.0),
                    int(duration_ms) if duration_ms is not None else int(cur["duration_ms"] or 0),
                    ended_at,
                    aid,
                ),
            )
            row = conn.execute("SELECT * FROM goal_attempts WHERE attempt_id = ?", (aid,)).fetchone()
        return self._row_to_attempt(row)
