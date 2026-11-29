"""Durable SQLite WAL execution ledger (Option C · Tier 2).

Manages transactional goal lifecycles, execution attempts, two-stage cross-process fencing
leases (`seat:<room>:<seat>` and `session:<provider>:<profile>:<external_thread_id>`),
atomic pre-send request deduplication (`request_dedup`), and single-resolution
`pending_interactions` (used for P0-B recovery confirmation and P1 approvals/prompts).

Pure Python 3.9+ stdlib backed by `EventLog`'s `BEGIN IMMEDIATE` WAL connection pool.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import time
import uuid
from typing import Any, Callable, Dict, FrozenSet, List, Optional, Tuple

from concile.event_log import EventLog
from concile.redaction import (
    normalize_seat_handle,
    redact_nested,
    redact_text,
    truncate_text,
    validate_id,
    validate_lease_key,
    validate_request_id,
)

VALID_GOAL_STATUSES = frozenset({
    "created",
    "active",
    "pause_requested",
    "clear_requested",
    "paused",
    "waiting_approval",
    "waiting_input",
    "blocked",
    "interrupted",
    "usage_limited",
    "budget_limited",
    "needs_reconcile",
    "verifying",
    "completed",
    "cancelled",
    "failed",
})

TERMINAL_GOAL_STATUSES = frozenset({"completed", "cancelled", "failed"})

OPEN_GOAL_STATUSES = frozenset({
    "created",
    "active",
    "pause_requested",
    "clear_requested",
    "paused",
    "waiting_approval",
    "waiting_input",
    "blocked",
    "interrupted",
    "usage_limited",
    "budget_limited",
    "needs_reconcile",
    "verifying",
})

# These states can still own provider work or require observation before shutdown.
DRAIN_BLOCKING_GOAL_STATUSES = OPEN_GOAL_STATUSES - {"paused", "blocked", "usage_limited", "budget_limited"}

VALID_ATTEMPT_STATUSES = frozenset({
    "reserved",
    "running",
    "completed",
    "failed",
    "interrupted",
    "cancelled",
    "outcome_unknown",
})

VALID_DEDUP_STATUSES = frozenset({
    "reserved",
    "in_flight",
    "completed",
    "failed",
    "outcome_unknown",
})

VALID_INTERACTION_KINDS = frozenset({
    "approval",
    "user_input",
    "rewind_confirm",
    "reconcile_confirm",
    "handover_confirm",
})

VALID_INTERACTION_STATUSES = frozenset({"pending", "resolved", "expired", "cancelled"})

Fence = Tuple[str, str, int]  # (lease_key, owner_id, generation)


class LeaseError(RuntimeError):
    """Base error for fencing-lease ownership, conflict, expiry, or stale-generation violations."""


class LeaseConflictError(LeaseError):
    """Raised when an active, unexpired lease is held by another owner."""


class LeaseExpiredNeedsRecoveryError(LeaseError):
    """Raised when an expired lease exists and must go through recovery before new dispatch."""


class StaleLeaseOwnerError(LeaseError):
    """Raised when a stale owner/generation tries to heartbeat or perform a fenced DB write."""


class DedupConflictError(ValueError):
    """Raised when a client_request_id is reused with a different action or payload."""


class DedupScopeError(PermissionError):
    """Raised when a client_request_id is accessed or reserved across room boundaries."""


class InteractionExpiredError(RuntimeError):
    """Raised when attempting to resolve an expired pending interaction (fail-closed)."""


class StaleInteractionError(ValueError):
    """Raised when a recovery/approval decision does not match current revision/attempt/evidence."""


def seat_lease_key(room_id: str, seat_handle: str) -> str:
    rid = validate_id(room_id, "room_id")
    if not rid:
        raise ValueError("`room_id` is required.")
    handle = normalize_seat_handle(seat_handle)
    return validate_lease_key(f"seat:{rid}:{handle}")


def session_lease_key(provider: str, profile_or_instance: str, external_thread_id: str) -> str:
    prov = str(provider or "").strip().lower()
    if not prov:
        raise ValueError("`provider` is required.")
    prof = str(profile_or_instance or "default").strip().lower() or "default"
    tid = str(external_thread_id or "").strip()
    if not tid:
        raise ValueError("`external_thread_id` is required.")
    return validate_lease_key(f"session:{prov}:{prof}:{tid}")


# This scope cannot be the ID of an actual room.
GLOBAL_REQUEST_SCOPE = "@app"


def _request_scope(value: str) -> Optional[str]:
    return GLOBAL_REQUEST_SCOPE if value == GLOBAL_REQUEST_SCOPE else validate_id(value, "scope_room_id")


def compute_payload_sha256(payload: Any) -> str:
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def goal_objective_matches(goal: Dict[str, Any], objective: Any) -> bool:
    if not isinstance(objective, str):
        return False
    digest = goal.get("objective_sha256")
    if digest:
        return hashlib.sha256(objective.encode("utf-8")).hexdigest() == digest
    return objective == goal["objective"]


def _safe_json_loads(raw: Any, default: Any) -> Any:
    try:
        parsed = json.loads(raw) if isinstance(raw, str) and raw else default
        return parsed if isinstance(parsed, type(default)) else default
    except (TypeError, ValueError):
        return default


class ExecutionLedger:
    """Transactional Tier-2 ledger over `EventLog`'s shared SQLite WAL database."""

    def __init__(self, event_log: EventLog) -> None:
        self.log = event_log

    # ------------------------------------------------------------------ row mappers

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

    @staticmethod
    def _row_to_lease(row: sqlite3.Row) -> Dict[str, Any]:
        return {
            "lease_key": row["lease_key"],
            "room_id": row["room_id"],
            "seat_handle": row["seat_handle"],
            "external_thread_id": row["external_thread_id"],
            "owner_id": row["owner_id"],
            "owner_pid": int(row["owner_pid"]),
            "generation": int(row["generation"]),
            "run_id": row["run_id"],
            "attempt_id": row["attempt_id"],
            "acquired_at": row["acquired_at"],
            "heartbeat_at": row["heartbeat_at"],
            "expires_at": row["expires_at"],
        }

    @staticmethod
    def _row_to_dedup(row: sqlite3.Row) -> Dict[str, Any]:
        return {
            "client_request_id": row["client_request_id"],
            "scope_room_id": row["scope_room_id"],
            "action": row["action"],
            "payload_sha256": row["payload_sha256"],
            "status": row["status"],
            "attempt_id": row["attempt_id"],
            "run_id": row["run_id"],
            "result": _safe_json_loads(row["result_json"], {}),
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    @staticmethod
    def _row_to_interaction(row: sqlite3.Row) -> Dict[str, Any]:
        return {
            "interaction_id": row["interaction_id"],
            "room_id": row["room_id"],
            "run_id": row["run_id"],
            "goal_id": row["goal_id"],
            "seat_handle": row["seat_handle"],
            "external_turn_id": row["external_turn_id"],
            "kind": row["kind"],
            "provider_request_id": row["provider_request_id"],
            "payload": _safe_json_loads(row["payload_json"], {}),
            "scope": _safe_json_loads(row["scope_json"], {}),
            "status": row["status"],
            "response": _safe_json_loads(row["response_json"], {}),
            "created_at": row["created_at"],
            "resolved_at": row["resolved_at"],
            "expires_at": row["expires_at"],
        }

    # ------------------------------------------------------------------ fencing leases (R1)

    @staticmethod
    def _assert_fence_locked(conn: sqlite3.Connection, fence: Optional[Fence]) -> None:
        if fence is None:
            return
        lease_key, owner_id, generation = fence
        row = conn.execute(
            "SELECT owner_id, generation FROM seat_leases WHERE lease_key = ? AND expires_at > ?",
            (lease_key, time.time()),
        ).fetchone()
        if row is None or str(row["owner_id"]) != str(owner_id) or int(row["generation"]) != int(generation):
            raise StaleLeaseOwnerError(
                f"Fenced write rejected for lease {lease_key!r}: owner={owner_id!r}, generation={generation}."
            )

    def _acquire_lease_key(
        self,
        *,
        lease_key: str,
        room_id: str,
        seat_handle: str,
        external_thread_id: str,
        owner_id: str,
        owner_pid: int,
        ttl_seconds: float,
        run_id: str = "",
        attempt_id: str = "",
        reclaim_expired: bool = False,
        control_goal_id: str = "",
    ) -> Dict[str, Any]:
        key = validate_lease_key(lease_key)
        rid = validate_id(room_id, "room_id")
        if not rid:
            raise ValueError("`room_id` is required.")
        handle = normalize_seat_handle(seat_handle)
        clean_owner = validate_request_id(owner_id, "owner_id")
        if not clean_owner:
            raise ValueError("`owner_id` is required.")
        ttl = max(0.05, float(ttl_seconds))
        with self.log._write() as conn:
            now = time.time()
            expires = now + ttl
            candidates = conn.execute(
                """SELECT goal_id, status, checkpoint_json FROM goals
                   WHERE status IN ('needs_reconcile','clear_requested','pause_requested','created','active')
                     AND ((room_id = ? AND seat_handle = ?) OR
                          (? != '' AND external_thread_id = ? AND provider = ?))""",
                (rid, handle, external_thread_id, external_thread_id,
                 key.split(":", 2)[1] if key.startswith("session:") else ""),
            )
            for previous in candidates:
                if previous["status"] in ("created", "active"):
                    checkpoint = _safe_json_loads(previous["checkpoint_json"], {})
                    if not checkpoint.get("resume_request_id"):
                        continue
                    if (attempt_id and attempt_id != checkpoint.get("attempt_id") and conn.execute(
                        "SELECT 1 FROM goal_attempts WHERE goal_id=? AND attempt_id=? AND run_id=? "
                        "AND status IN ('reserved','running')", (previous["goal_id"], attempt_id, run_id)
                    ).fetchone()):
                        continue
                if previous["goal_id"] == control_goal_id and previous["status"] != "needs_reconcile":
                    continue
                raise LeaseExpiredNeedsRecoveryError(
                    f"Goal {previous['goal_id']} requires recovery before acquiring lease {key!r}."
                )
            cur = conn.execute("SELECT * FROM seat_leases WHERE lease_key = ?", (key,)).fetchone()
            if cur is not None:
                cur_owner = str(cur["owner_id"])
                cur_gen = int(cur["generation"])
                cur_exp = float(cur["expires_at"])
                is_expired = cur_exp <= now
                if not is_expired:
                    req_run = str(run_id or "")
                    req_att = str(attempt_id or "")
                    cur_run = str(cur["run_id"] or "")
                    cur_att = str(cur["attempt_id"] or "")
                    same_scope = (
                        cur_owner == clean_owner
                        and str(cur["room_id"]) == rid
                        and str(cur["seat_handle"]) == handle
                        and cur_run == req_run
                        and cur_att == req_att
                    )
                    if same_scope:
                        # Same owner & same room/seat/run/attempt renewing its own active lease
                        conn.execute(
                            """
                            UPDATE seat_leases
                            SET owner_pid = ?, external_thread_id = ?, run_id = ?, attempt_id = ?,
                                heartbeat_at = ?, expires_at = ?
                            WHERE lease_key = ?
                            """,
                            (
                                int(owner_pid),
                                str(external_thread_id or cur["external_thread_id"] or ""),
                                req_run or cur_run,
                                req_att or cur_att,
                                now,
                                expires,
                                key,
                            ),
                        )
                        row = conn.execute("SELECT * FROM seat_leases WHERE lease_key = ?", (key,)).fetchone()
                        return self._row_to_lease(row)
                    raise LeaseConflictError(
                        f"Lease {key!r} is currently held by owner {cur_owner!r} "
                        f"(room={cur['room_id']}, run={cur_run}, pid={cur['owner_pid']}, gen={cur_gen})."
                    )
                if cur_owner and not reclaim_expired:
                    raise LeaseExpiredNeedsRecoveryError(
                        f"Lease {key!r} held by {cur_owner!r} (gen={cur_gen}) expired and requires recovery before new dispatch."
                    )
                # I6: Even with `reclaim_expired=True`, never reclaim while prior attempt is still open!
                cur_att_id = str(cur["attempt_id"] or "")
                if cur_att_id:
                    att_row = conn.execute(
                        "SELECT status FROM goal_attempts WHERE attempt_id = ?",
                        (cur_att_id,),
                    ).fetchone()
                    if att_row is not None and str(att_row["status"]) in ("reserved", "running", "outcome_unknown"):
                        raise LeaseExpiredNeedsRecoveryError(
                            f"Lease {key!r} expired while attempt {cur_att_id!r} is still {att_row['status']!r}; recovery required."
                        )
                next_gen = cur_gen + 1
                conn.execute(
                    """
                    UPDATE seat_leases
                    SET room_id = ?, seat_handle = ?, external_thread_id = ?, owner_id = ?,
                        owner_pid = ?, generation = ?, run_id = ?, attempt_id = ?,
                        acquired_at = ?, heartbeat_at = ?, expires_at = ?
                    WHERE lease_key = ?
                    """,
                    (
                        rid,
                        handle,
                        str(external_thread_id or ""),
                        clean_owner,
                        int(owner_pid),
                        next_gen,
                        str(run_id or ""),
                        str(attempt_id or ""),
                        now,
                        now,
                        expires,
                        key,
                    ),
                )
            else:
                conn.execute(
                    """
                    INSERT INTO seat_leases (
                        lease_key, room_id, seat_handle, external_thread_id, owner_id,
                        owner_pid, generation, run_id, attempt_id, acquired_at, heartbeat_at, expires_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?, ?)
                    """,
                    (
                        key,
                        rid,
                        handle,
                        str(external_thread_id or ""),
                        clean_owner,
                        int(owner_pid),
                        str(run_id or ""),
                        str(attempt_id or ""),
                        now,
                        now,
                        expires,
                    ),
                )
            row = conn.execute("SELECT * FROM seat_leases WHERE lease_key = ?", (key,)).fetchone()
        return self._row_to_lease(row)

    def acquire_workspace_lease(self, key: str, **scope: Any) -> Dict[str, Any]:
        return self._acquire_lease_key(lease_key=key, external_thread_id="", ttl_seconds=45.0, **scope)

    def acquire_seat_lease(
        self,
        *,
        room_id: str,
        seat_handle: str,
        owner_id: str,
        owner_pid: int,
        ttl_seconds: float = 30.0,
        run_id: str = "",
        attempt_id: str = "",
        external_thread_id: str = "",
        reclaim_expired: bool = False,
        control_goal_id: str = "",
    ) -> Dict[str, Any]:
        return self._acquire_lease_key(
            lease_key=seat_lease_key(room_id, seat_handle),
            room_id=room_id,
            seat_handle=seat_handle,
            external_thread_id=external_thread_id,
            owner_id=owner_id,
            owner_pid=owner_pid,
            ttl_seconds=ttl_seconds,
            run_id=run_id,
            attempt_id=attempt_id,
            reclaim_expired=reclaim_expired,
            control_goal_id=control_goal_id,
        )

    def bind_session_lease(
        self,
        *,
        room_id: str,
        seat_handle: str,
        provider: str,
        profile_or_instance: str,
        external_thread_id: str,
        owner_id: str,
        owner_pid: int,
        ttl_seconds: float = 30.0,
        run_id: str = "",
        attempt_id: str = "",
        reclaim_expired: bool = False,
        control_goal_id: str = "",
    ) -> Dict[str, Any]:
        return self._acquire_lease_key(
            lease_key=session_lease_key(provider, profile_or_instance, external_thread_id),
            room_id=room_id,
            seat_handle=seat_handle,
            external_thread_id=external_thread_id,
            owner_id=owner_id,
            owner_pid=owner_pid,
            ttl_seconds=ttl_seconds,
            run_id=run_id,
            attempt_id=attempt_id,
            reclaim_expired=reclaim_expired,
            control_goal_id=control_goal_id,
        )

    def get_lease(self, lease_key: str) -> Optional[Dict[str, Any]]:
        key = validate_lease_key(lease_key)
        with self.log._read() as conn:
            row = conn.execute("SELECT * FROM seat_leases WHERE lease_key = ? AND owner_id != ''", (key,)).fetchone()
        return self._row_to_lease(row) if row else None

    def list_leases(self, *, room_id: Optional[str] = None) -> List[Dict[str, Any]]:
        with self.log._read() as conn:
            if room_id:
                rid = validate_id(room_id, "room_id")
                rows = conn.execute(
                    "SELECT * FROM seat_leases WHERE room_id = ? AND owner_id != '' ORDER BY acquired_at DESC",
                    (rid,),
                ).fetchall()
            else:
                rows = conn.execute("SELECT * FROM seat_leases WHERE owner_id != '' ORDER BY acquired_at DESC").fetchall()
        return [self._row_to_lease(r) for r in rows]

    def heartbeat_lease(
        self,
        lease_key: str,
        owner_id: str,
        generation: int,
        *,
        ttl_seconds: float = 30.0,
    ) -> Dict[str, Any]:
        key = validate_lease_key(lease_key)
        with self.log._write_quiet() as conn:
            self._assert_fence_locked(conn, (key, owner_id, int(generation)))
            now = time.time()
            expires = now + max(0.05, float(ttl_seconds))
            conn.execute(
                "UPDATE seat_leases SET heartbeat_at = ?, expires_at = ? WHERE lease_key = ? AND owner_id = ? AND generation = ?",
                (now, expires, key, owner_id, int(generation)),
            )
            row = conn.execute("SELECT * FROM seat_leases WHERE lease_key = ?", (key,)).fetchone()
        return self._row_to_lease(row)

    def heartbeat_leases(
        self,
        fences: Sequence[Optional[Fence]],
        *,
        ttl_seconds: float = 30.0,
    ) -> None:
        """Renew multiple active leases in a single write transaction without waking UI long-polls."""
        active = [(validate_lease_key(f[0]), f[1], int(f[2])) for f in fences if f is not None]
        if not active:
            return
        with self.log._write_quiet() as conn:
            now = time.time()
            expires = now + max(0.05, float(ttl_seconds))
            for key, owner_id, gen in active:
                self._assert_fence_locked(conn, (key, owner_id, gen))
                conn.execute(
                    "UPDATE seat_leases SET heartbeat_at = ?, expires_at = ? WHERE lease_key = ? AND owner_id = ? AND generation = ?",
                    (now, expires, key, owner_id, gen),
                )

    def assert_fence(self, fence: Optional[Fence]) -> None:
        """Verify that `fence` still holds the live `(lease_key, owner_id, generation)` in SQLite."""
        if fence is None:
            return
        with self.log._read() as conn:
            self._assert_fence_locked(conn, fence)

    def assert_fences(self, fences: Sequence[Optional[Fence]]) -> None:
        """Verify multiple fencing tokens in a single pooled SQLite read checkout."""
        active = [f for f in fences if f is not None]
        if not active:
            return
        with self.log._read() as conn:
            for f in active:
                self._assert_fence_locked(conn, f)

    # Retain the generation counter after release so even the same process cannot
    # reuse a former fencing token for a subsequent run (ABA).
    _RELEASE_LEASE = ("UPDATE seat_leases SET owner_id = '', owner_pid = 0, run_id = '', "
                      "attempt_id = '', expires_at = 0 ")

    def claim_daemon_observation(self, goal, attempt, daemon_identity, owner_id):
        """Transfer the complete fenced run of a dead worker, preserving the original IDs."""
        rid, gid = goal["room_id"], goal["goal_id"]
        handle, tid = goal["seat_handle"], goal["external_thread_id"]
        aid, run_id = attempt["attempt_id"], attempt["run_id"]
        with self.log._write() as conn:
            row = conn.execute(
                "SELECT a.*, g.status AS goal_status, g.revision, g.external_thread_id AS goal_thread, "
                "r.owner_pid, r.status AS run_status, r.seat_states_json, r.room_id "
                "FROM goal_attempts a JOIN goals g ON g.goal_id=a.goal_id "
                "JOIN runs r ON r.run_id=a.run_id AND r.attempt_id=a.attempt_id AND r.goal_id=g.goal_id "
                "WHERE a.goal_id=? ORDER BY a.started_at DESC, a.rowid DESC LIMIT 1", (gid,),
            ).fetchone()
            if (not row or row["attempt_id"] != aid or row["run_id"] != run_id or row["room_id"] != rid
                    or row["seat_handle"] != handle or row["revision"] != goal["revision"]
                    or row["goal_status"] not in ("active", "waiting_input", "waiting_approval") or row["status"] != "running"
                    or not tid or tid != row["external_thread_id"] or tid != row["goal_thread"]
                    or not row["external_turn_id"] or row["external_turn_id"] != attempt["external_turn_id"]
                    or row["owner_pid"] <= 0 or self.log._pid_alive(row["owner_pid"]) or row["run_status"] != "error"):
                return []
            if conn.execute("SELECT 1 FROM pending_interactions WHERE run_id=? AND goal_id=? AND status='pending' "
                            "AND kind IN ('approval','user_input') LIMIT 1", (run_id, gid)).fetchone():
                return []
            effects = json.loads(row["external_effects_json"])
            expected = set(effects.get("daemon_lease_keys") or [])
            required = {seat_lease_key(rid, handle), session_lease_key("codex", "default", tid)}
            session = conn.execute("SELECT external_thread_id FROM seat_sessions WHERE room_id=? AND seat_handle=?",
                                   (rid, handle)).fetchone()
            leases = conn.execute("SELECT * FROM seat_leases WHERE attempt_id=? OR run_id=?", (aid, run_id)).fetchall()
            if (not daemon_identity or effects.get("codex_daemon") != daemon_identity or not effects.get("mutating_sent")
                    or not required.issubset(expected) or not session or session[0] != tid
                    or {v["lease_key"] for v in leases} != expected or len({v["owner_id"] for v in leases}) != 1
                    or any(not v["owner_id"] or v["owner_pid"] != row["owner_pid"] or v["attempt_id"] != aid
                           or v["run_id"] != run_id or v["room_id"] != rid or v["seat_handle"] != handle for v in leases)):
                return []
            states = json.loads(row["seat_states_json"])
            if set(states) != {handle} or states[handle].get("status") != "interrupted":
                return []
            now = time.time()
            states[handle].update(status="running", error="", thread_id=tid, turn_id=row["external_turn_id"])
            conn.execute("UPDATE seat_leases SET owner_id=?,owner_pid=?,generation=generation+1,acquired_at=?,"
                         "heartbeat_at=?,expires_at=? WHERE attempt_id=?", (owner_id, os.getpid(), now, now, now + 45, aid))
            conn.execute("UPDATE runs SET owner_pid=?,status='running',seat_states_json=?,completed_at=NULL WHERE run_id=?",
                         (os.getpid(), json.dumps(states), run_id))
            conn.execute("UPDATE goals SET status='active',revision=revision+1,last_reconcile_json=?,updated_at=? WHERE goal_id=?",
                         (json.dumps({"stage": 2, "reason": "reattached", "observer_id": owner_id, "reconciled_at": now}), now, gid))
            return [(v["lease_key"], owner_id, v["generation"] + 1) for v in leases]

    def settle_daemon_observation(self, goal, attempt, fences, *, goal_status, response, reason, tokens, anchor):
        """Commit the observed provider outcome, run, receipt, and lease disposition together."""
        rid, gid, handle = goal["room_id"], goal["goal_id"], goal["seat_handle"]
        aid, run_id = attempt["attempt_id"], attempt["run_id"]
        with self.log._write() as conn:
            row = conn.execute(
                "SELECT r.round_id,r.seat_states_json,g.status AS goal_status,g.used_tokens,g.last_reconcile_json,r.owner_pid,a.started_at "
                "FROM runs r JOIN goal_attempts a ON a.attempt_id=r.attempt_id "
                "JOIN goals g ON g.goal_id=a.goal_id WHERE r.run_id=? AND a.attempt_id=? AND g.goal_id=? "
                "AND r.status='running' AND a.status='running'", (run_id, aid, gid),
            ).fetchone()
            if (not row or row["owner_pid"] != os.getpid()
                    or json.loads(row["last_reconcile_json"]).get("observer_id") != fences[0][1]):
                raise LeaseError("Another worker owns the observed goal attempt.")
            try:
                for fence in fences:
                    self._assert_fence_locked(conn, fence)
            except StaleLeaseOwnerError:
                # Ownership of this run is still proven. Losing any resource fence
                # closes observation as unknown and never releases a successor's lease.
                goal_status, response, tokens = None, "", None
                reason = "Codex daemon observation lost its resource lease."
            # An explicit concurrent control takes precedence over an earlier goal snapshot.
            sealed = row["goal_status"] in TERMINAL_GOAL_STATUSES
            pending_control = row["goal_status"] in ("clear_requested", "pause_requested", "paused")
            control_confirmed = (
                (row["goal_status"] == "pause_requested" and goal_status == "paused")
                or (row["goal_status"] == "clear_requested" and goal_status == "cancelled")
            )
            if pending_control and row["goal_status"] != goal_status and not control_confirmed:
                goal_status, reason = None, "A concurrent goal control requires reconciliation."
            unknown = goal_status is None
            conflict = sealed and not unknown and row["goal_status"] != goal_status
            if conflict:
                reason = "The recorded terminal goal superseded the observed provider outcome."
            run_status = "error" if unknown or conflict else "completed"
            final_status = row["goal_status"] if sealed or (unknown and pending_control) else (goal_status or "needs_reconcile")
            now = time.time()
            elapsed = max(0, now - row["started_at"])
            states = json.loads(row["seat_states_json"])
            info = {"run_id": run_id, "goal_id": gid, "attempt_id": aid, "reattached": True}
            if response and run_status == "completed":
                event_id = "evt_" + uuid.uuid4().hex[:10]
                content = truncate_text(redact_text(response), 120_000)
                written = conn.execute("INSERT INTO events(event_id,room_id,round_id,author_seat,kind,target_seats_json,"
                                       "content,metadata_json,created_at) VALUES(?,?,?,?,'proposal','[]',?,?,?)",
                                       (event_id, rid, row["round_id"], handle, content, json.dumps(info), now))
                self.log.acknowledge_delivered_events(rid, handle, [written.lastrowid], connection=conn)
                states[handle].update(event_id=event_id, partial_text=content)
            states[handle].update(status=run_status, error=reason, activity="", updated_at=now)
            observed_tokens = max(0, int(tokens or 0))
            additional_tokens = max(0, observed_tokens - row["used_tokens"])
            conn.execute("UPDATE goal_attempts SET status=?,interrupt_reason=?,workspace_anchor_after_json=?,"
                         "tokens_delta=?,duration_ms=?,ended_at=? WHERE attempt_id=?",
                         ("outcome_unknown" if unknown else ("interrupted" if conflict else "completed"), reason, json.dumps(anchor), additional_tokens,
                          round(elapsed * 1000), now, aid))
            if not sealed:
                conn.execute("UPDATE goals SET status=?,used_tokens=used_tokens+?,used_seconds=used_seconds+?,"
                             "revision=revision+1,last_reconcile_json=?,updated_at=?,completed_at=? WHERE goal_id=?",
                             (final_status, additional_tokens, round(elapsed), json.dumps({"stage": 4 if unknown else 2,
                              "reason": reason or "observed_goal_end", "reconciled_at": now}), now,
                              now if final_status in TERMINAL_GOAL_STATUSES else None, gid))
            conn.execute("UPDATE runs SET status=?,seat_states_json=?,completed_at=? WHERE run_id=?",
                         (run_status, json.dumps(states), now, run_id))
            conn.execute("UPDATE rooms SET updated_at=? WHERE room_id=?", (now, rid))
            receipt = {**info, "room_id": rid, "round_id": row["round_id"], "status": run_status}
            conn.execute("UPDATE request_dedup SET status=?,result_json=?,updated_at=? WHERE run_id=? AND attempt_id=? "
                         "AND status NOT IN ('completed','failed')",
                         ("outcome_unknown" if unknown else ("failed" if conflict else "completed"), json.dumps(receipt), now, run_id, aid))
            if not unknown:
                conn.execute(self._RELEASE_LEASE + "WHERE run_id=? AND attempt_id=?", (run_id, aid))
            return final_status

    def record_orphan_observation(self, goal, attempt, *, status, report, anchor=None):
        """Commit a read-only recovery probe only while its goal and orphan are still current."""
        gid = goal["goal_id"]
        aid = (attempt or {}).get("attempt_id")
        with self.log._write() as conn:
            current = conn.execute("SELECT revision,status FROM goals WHERE goal_id=?", (gid,)).fetchone()
            latest = conn.execute(
                "SELECT a.attempt_id,a.run_id,a.status,r.status AS run_status FROM goal_attempts a "
                "LEFT JOIN runs r ON r.run_id=a.run_id WHERE a.goal_id=? ORDER BY a.started_at DESC,a.rowid DESC LIMIT 1",
                (gid,),
            ).fetchone()
            if (not current or current["revision"] != goal["revision"] or current["status"] != goal["status"]
                    or current["status"] in TERMINAL_GOAL_STATUSES or (latest["attempt_id"] if latest else None) != aid
                    or (latest and (latest["run_status"] == "running" or latest["status"] != attempt["status"]))):
                return None
            now = time.time()
            unknown = status == "needs_reconcile"
            if latest:
                if unknown or latest["status"] in ("running", "reserved"):
                    conn.execute(
                        "UPDATE goal_attempts SET status=?,interrupt_reason=?,workspace_anchor_after_json="
                        "COALESCE(?,workspace_anchor_after_json),ended_at=? WHERE attempt_id=?",
                        ("outcome_unknown" if unknown else "interrupted",
                         redact_text(report.get("reason") or report.get("control") or "clean_pre_mutation_reconcile")[:800],
                         json.dumps(redact_nested(anchor)) if anchor is not None else None, now, aid),
                    )
                if not unknown:
                    conn.execute(self._RELEASE_LEASE + "WHERE attempt_id=? AND run_id=?", (aid, latest["run_id"]))
            conn.execute("UPDATE goals SET status=?,revision=revision+1,last_reconcile_json=?,updated_at=?,completed_at=? "
                         "WHERE goal_id=?", (status, json.dumps(redact_nested(report)), now,
                                              now if status in TERMINAL_GOAL_STATUSES else None, gid))
            if status == "cancelled":
                conn.execute("UPDATE pending_interactions SET status='cancelled',resolved_at=? WHERE goal_id=? AND status='pending'",
                             (now, gid))
            return self._row_to_goal(conn.execute("SELECT * FROM goals WHERE goal_id=?", (gid,)).fetchone())

    def release_lease(self, lease_key: str, owner_id: str, generation: int) -> bool:
        key = validate_lease_key(lease_key)
        with self.log._write() as conn:
            cur = conn.execute(
                self._RELEASE_LEASE + "WHERE lease_key = ? AND owner_id = ? AND generation = ?",
                (key, str(owner_id), int(generation)),
            )
            return cur.rowcount > 0

    def release_owner_leases(self, owner_id: str) -> int:
        with self.log._write() as conn:
            cur = conn.execute(self._RELEASE_LEASE + "WHERE owner_id = ? AND attempt_id = ''", (str(owner_id),))
            return int(cur.rowcount or 0)

    def apply_recovery_decision(self, conn, *, goal, attempt_id, decision, anchor_hash, resume_request_id=""):
        """Consume the bound recovery barrier in the interaction CAS transaction."""
        gid = goal["goal_id"]
        latest = conn.execute(
            "SELECT attempt_id, run_id FROM goal_attempts WHERE goal_id=? "
            "ORDER BY started_at DESC, rowid DESC LIMIT 1", (gid,),
        ).fetchone()
        if (latest["attempt_id"] if latest else "") != attempt_id:
            raise StaleInteractionError("A newer attempt superseded the recovery preview.")
        if latest and conn.execute(
            "SELECT 1 FROM runs WHERE run_id=? AND status='running'", (latest["run_id"],)
        ).fetchone():
            raise LeaseConflictError("Previous run is still active.")
        now = time.time()
        checkpoint = {"decision": decision, "attempt_id": attempt_id,
                      "workspace_anchor_hash": anchor_hash, "confirmed_at": now}
        next_status = "paused" if decision == "resume_from_checkpoint" else "clear_requested"
        if resume_request_id:
            checkpoint["resume_request_id"] = resume_request_id
            next_status = "created"
        updated = conn.execute(
            "UPDATE goals SET status=?, revision=revision+1, checkpoint_json=?, updated_at=? "
            "WHERE goal_id=? AND revision=? AND status='needs_reconcile'",
            (next_status, json.dumps(checkpoint), now, gid, goal["revision"]),
        )
        if updated.rowcount != 1:
            raise StaleInteractionError("Goal changed since its recovery preview.")
        if attempt_id:
            conn.execute(self._RELEASE_LEASE + "WHERE attempt_id=? AND run_id=?",
                         (attempt_id, latest["run_id"]))

    # ------------------------------------------------------------------ goals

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
                raise LeaseConflictError(f"An open goal already exists for @{handle}.")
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
            if reconciled_attempt_id:
                latest = conn.execute(
                    "SELECT attempt_id, run_id FROM goal_attempts WHERE goal_id=? "
                    "ORDER BY started_at DESC, rowid DESC LIMIT 1", (gid,),
                ).fetchone()
                if latest is None or latest["attempt_id"] != reconciled_attempt_id:
                    raise StaleInteractionError("Recovery attempt was superseded.")
                if conn.execute("SELECT 1 FROM runs WHERE run_id=? AND status='running'",
                                (latest["run_id"],)).fetchone():
                    raise LeaseConflictError("Previous run is still active.")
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

    # ------------------------------------------------------------------ goal attempts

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
        now = time.time()
        with self.log._write() as conn:
            attempt = conn.execute(
                "SELECT goal_id FROM goal_attempts WHERE attempt_id=? AND run_id=? AND status='reserved'",
                (attempt_id, run_id),
            ).fetchone()
            if attempt is None:
                return
            conn.execute("UPDATE goal_attempts SET status=?, ended_at=? WHERE attempt_id=?",
                         ("cancelled" if cancelled else "failed", now, attempt_id))
            status = "paused" if resume else ("cancelled" if cancelled else "failed")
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
            new_status = status if status is not None else str(cur["status"])
            ended_at = now if (ended or new_status in ("completed", "failed", "interrupted", "cancelled", "outcome_unknown")) else cur["ended_at"]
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

    # ------------------------------------------------------------------ request_dedup (R2)

    def reserve_request(
        self,
        client_request_id: str,
        *,
        scope_room_id: str,
        action: str,
        payload: Any,
        run_id: str = "",
        attempt_id: str = "",
    ) -> Dict[str, Any]:
        req_id = validate_request_id(client_request_id, "client_request_id")
        if not req_id:
            raise ValueError("`client_request_id` is required.")
        rid = _request_scope(scope_room_id)
        if not rid:
            raise ValueError("`scope_room_id` is required.")
        clean_action = str(action or "").strip().lower()
        if not clean_action:
            raise ValueError("`action` is required.")
        digest = compute_payload_sha256(payload)
        now = time.time()

        with self.log._write() as conn:
            cur = conn.execute(
                "SELECT * FROM request_dedup WHERE client_request_id = ?",
                (req_id,),
            ).fetchone()
            if cur is not None:
                if str(cur["scope_room_id"]) != rid:
                    raise DedupScopeError(
                        f"Request ID {req_id!r} does not belong to room {rid!r}."
                    )
                if str(cur["action"]) != clean_action or str(cur["payload_sha256"]) != digest:
                    raise DedupConflictError(
                        f"Request ID {req_id!r} was already used with a different action or payload."
                    )
                return {"created": False, "record": self._row_to_dedup(cur)}

            conn.execute(
                """
                INSERT INTO request_dedup (
                    client_request_id, scope_room_id, action, payload_sha256,
                    status, attempt_id, run_id, result_json, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, 'reserved', ?, ?, '{}', ?, ?)
                """,
                (req_id, rid, clean_action, digest, str(attempt_id or ""), str(run_id or ""), now, now),
            )
            row = conn.execute(
                "SELECT * FROM request_dedup WHERE client_request_id = ?",
                (req_id,),
            ).fetchone()
        return {"created": True, "record": self._row_to_dedup(row)}

    def get_request(self, client_request_id: str, *, scope_room_id: str) -> Optional[Dict[str, Any]]:
        req_id = validate_request_id(client_request_id, "client_request_id")
        rid = _request_scope(scope_room_id)
        if not req_id or not rid:
            return None
        with self.log._read() as conn:
            row = conn.execute(
                "SELECT * FROM request_dedup WHERE client_request_id = ?",
                (req_id,),
            ).fetchone()
        if row is None:
            return None
        if str(row["scope_room_id"]) != rid:
            raise DedupScopeError(f"Request ID {req_id!r} does not belong to room {rid!r}.")
        return self._row_to_dedup(row)

    def update_request(
        self,
        client_request_id: str,
        *,
        scope_room_id: str,
        status: str,
        run_id: Optional[str] = None,
        attempt_id: Optional[str] = None,
        result: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        req_id = validate_request_id(client_request_id, "client_request_id")
        rid = _request_scope(scope_room_id)
        if not req_id or not rid:
            raise ValueError("`client_request_id` and `scope_room_id` are required.")
        if status not in VALID_DEDUP_STATUSES:
            raise ValueError(f"Invalid request_dedup status: {status!r}")
        now = time.time()
        with self.log._write() as conn:
            cur = conn.execute(
                "SELECT * FROM request_dedup WHERE client_request_id = ?",
                (req_id,),
            ).fetchone()
            if cur is None:
                raise ValueError(f"Unknown client_request_id: {req_id}")
            if str(cur["scope_room_id"]) != rid:
                raise DedupScopeError(f"Request ID {req_id!r} does not belong to room {rid!r}.")
            if (cur["status"] in ("completed", "failed")
                    or (cur["status"] == "outcome_unknown" and status in ("reserved", "in_flight"))
                    or (cur["status"] == "in_flight" and status == "reserved")):
                return self._row_to_dedup(cur)
            conn.execute(
                """
                UPDATE request_dedup
                SET status = ?,
                    run_id = ?,
                    attempt_id = ?,
                    result_json = ?,
                    updated_at = ?
                WHERE client_request_id = ?
                """,
                (
                    status,
                    str(run_id) if run_id is not None else str(cur["run_id"]),
                    str(attempt_id) if attempt_id is not None else str(cur["attempt_id"]),
                    json.dumps(redact_nested(result), ensure_ascii=False)
                    if result is not None
                    else cur["result_json"],
                    now,
                    req_id,
                ),
            )
            row = conn.execute(
                "SELECT * FROM request_dedup WHERE client_request_id = ?",
                (req_id,),
            ).fetchone()
        return self._row_to_dedup(row)

    def cleanup_expired_dedup(self, *, max_age_seconds: float = 86_400.0) -> int:
        """Delete ONLY terminal (`completed`/`failed`) dedup entries older than the retry window.

        NEVER deletes `reserved`, `in_flight`, or `outcome_unknown` records (R2).
        """
        cutoff = time.time() - max(1.0, float(max_age_seconds))
        with self.log._write() as conn:
            cur = conn.execute(
                """
                DELETE FROM request_dedup
                WHERE status IN ('completed', 'failed') AND updated_at < ?
                """,
                (cutoff,),
            )
            return int(cur.rowcount or 0)

    # ------------------------------------------------------------------ pending_interactions

    def create_interaction(
        self,
        *,
        room_id: str,
        seat_handle: str,
        kind: str,
        payload: Dict[str, Any],
        scope: Dict[str, Any],
        run_id: str = "",
        goal_id: str = "",
        external_turn_id: str = "",
        provider_request_id: str = "",
        ttl_seconds: Optional[float] = 3600.0,
        interaction_id: Optional[str] = None,
        apply_in_transaction: Optional[Callable[[sqlite3.Connection, str], None]] = None,
    ) -> Dict[str, Any]:
        rid = validate_id(room_id, "room_id")
        if not rid:
            raise ValueError("`room_id` is required.")
        handle = normalize_seat_handle(seat_handle)
        clean_kind = str(kind or "").strip().lower()
        if clean_kind not in VALID_INTERACTION_KINDS:
            raise ValueError(f"Invalid interaction kind: {kind!r}")
        iid = validate_id(interaction_id, "interaction_id") if interaction_id else f"int_{uuid.uuid4().hex[:10]}"
        assert iid is not None
        now = time.time()
        expires_at = (now + max(0.01, float(ttl_seconds))) if ttl_seconds is not None else None
        with self.log._write() as conn:
            conn.execute(
                """
                INSERT INTO pending_interactions (
                    interaction_id, room_id, run_id, goal_id, seat_handle,
                    external_turn_id, kind, provider_request_id,
                    payload_json, scope_json, status, response_json,
                    created_at, resolved_at, expires_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', '{}', ?, NULL, ?)
                """,
                (
                    iid,
                    rid,
                    str(run_id or ""),
                    str(goal_id or ""),
                    handle,
                    str(external_turn_id or ""),
                    clean_kind,
                    str(provider_request_id or ""),
                    json.dumps(redact_nested(payload), ensure_ascii=False),
                    json.dumps(redact_nested(scope), ensure_ascii=False),
                    now,
                    expires_at,
                ),
            )
            if apply_in_transaction is not None:
                apply_in_transaction(conn, iid)
            row = conn.execute(
                "SELECT * FROM pending_interactions WHERE interaction_id = ?",
                (iid,),
            ).fetchone()
        return self._row_to_interaction(row)

    def get_interaction(self, interaction_id: str) -> Optional[Dict[str, Any]]:
        iid = validate_id(interaction_id, "interaction_id")
        if not iid:
            return None
        with self.log._read() as conn:
            row = conn.execute(
                "SELECT * FROM pending_interactions WHERE interaction_id = ?",
                (iid,),
            ).fetchone()
        return self._row_to_interaction(row) if row else None

    def list_pending_interactions(
        self,
        room_id: str,
        *,
        include_terminal: bool = False,
        goal_id: Optional[str] = None,
        limit: int = 50,
    ) -> List[Dict[str, Any]]:
        rid = validate_id(room_id, "room_id")
        if not rid:
            return []
        self.expire_pending_interactions()
        clauses = ["room_id = ?"]
        params: List[Any] = [rid]
        if not include_terminal:
            clauses.append("status = 'pending'")
        if goal_id:
            clauses.append("goal_id = ?")
            params.append(validate_id(goal_id, "goal_id"))
        params.append(max(1, min(int(limit), 200)))
        with self.log._read() as conn:
            rows = conn.execute(
                f"SELECT * FROM pending_interactions WHERE {' AND '.join(clauses)} ORDER BY created_at DESC LIMIT ?",
                params,
            ).fetchall()
        return [self._row_to_interaction(r) for r in rows]

    def expire_pending_interactions(self, *, now: Optional[float] = None) -> int:
        ts = time.time() if now is None else float(now)
        # Fast read-only check so read polls never bump EventLog's write/change_token version when idle.
        with self.log._read() as conn:
            has_expired = conn.execute(
                """
                SELECT 1 FROM pending_interactions
                WHERE status = 'pending' AND expires_at IS NOT NULL AND expires_at <= ?
                LIMIT 1
                """,
                (ts,),
            ).fetchone()
        if has_expired is None:
            return 0
        with self.log._write() as conn:
            cur = conn.execute(
                """
                UPDATE pending_interactions
                SET status = 'expired', resolved_at = ?
                WHERE status = 'pending' AND expires_at IS NOT NULL AND expires_at <= ?
                """,
                (ts, ts),
            )
            return int(cur.rowcount or 0)

    def cancel_pending_interactions(
        self,
        *,
        room_id: str = "",
        goal_id: str = "",
        run_id: str = "",
        interaction_id: str = "",
    ) -> int:
        clauses = ["status = 'pending'"]
        params: List[Any] = []
        if interaction_id:
            clauses.append("interaction_id = ?")
            params.append(validate_id(interaction_id, "interaction_id"))
        if room_id:
            clauses.append("room_id = ?")
            params.append(validate_id(room_id, "room_id"))
        if goal_id:
            clauses.append("goal_id = ?")
            params.append(validate_id(goal_id, "goal_id"))
        if run_id:
            clauses.append("run_id = ?")
            params.append(validate_id(run_id, "run_id"))
        if len(clauses) == 1:
            raise ValueError("At least one filter (`room_id`, `goal_id`, or `run_id`) is required.")
        now = time.time()
        with self.log._write() as conn:
            cur = conn.execute(
                f"UPDATE pending_interactions SET status = 'cancelled', resolved_at = ? WHERE {' AND '.join(clauses)}",
                [now, *params],
            )
            return int(cur.rowcount or 0)

    def cancel_interactive_interactions(
        self,
        *,
        room_id: str = "",
        kinds: tuple[str, ...] = ("approval", "user_input"),
    ) -> List[str]:
        """Fail-closed cancel all open interactive interactions (e.g. on C.1 rollback or drain)."""
        clean_kinds = [k for k in kinds if k in VALID_INTERACTION_KINDS]
        if not clean_kinds:
            return []
        placeholders = ",".join("?" for _ in clean_kinds)
        clauses = ["status = 'pending'", f"kind IN ({placeholders})"]
        params: List[Any] = list(clean_kinds)
        if room_id:
            clauses.append("room_id = ?")
            params.append(validate_id(room_id, "room_id"))
        now = time.time()
        with self.log._write() as conn:
            rows = conn.execute(
                f"SELECT interaction_id FROM pending_interactions WHERE {' AND '.join(clauses)}",
                params,
            ).fetchall()
            ids = [str(r["interaction_id"]) for r in rows]
            if ids:
                conn.execute(
                    f"UPDATE pending_interactions SET status = 'cancelled', resolved_at = ? WHERE {' AND '.join(clauses)}",
                    [now, *params],
                )
        return ids

    def expire_interaction(self, interaction_id: str) -> bool:
        """Atomically transition a single pending interaction to `expired` (fail-closed timeout)."""
        iid = validate_id(interaction_id, "interaction_id")
        if not iid:
            return False
        now = time.time()
        with self.log._write() as conn:
            cur = conn.execute(
                """
                UPDATE pending_interactions
                SET status = 'expired', resolved_at = ?
                WHERE interaction_id = ? AND status = 'pending'
                """,
                (now, iid),
            )
            return cur.rowcount == 1

    def resolve_interaction(
        self,
        interaction_id: str,
        *,
        room_id: str,
        response: Dict[str, Any],
        expected_goal_revision: Optional[int] = None,
        expected_attempt_id: Optional[str] = None,
        expected_workspace_anchor_hash: Optional[str] = None,
        expected_seat_handle: Optional[str] = None,
        expected_policy_hash: Optional[str] = None,
        expected_provider_request_id: Optional[str] = None,
        apply_in_transaction: Optional[Callable[[sqlite3.Connection], None]] = None,
    ) -> Dict[str, Any]:
        iid = validate_id(interaction_id, "interaction_id")
        rid = validate_id(room_id, "room_id")
        if not iid or not rid:
            raise ValueError("`interaction_id` and `room_id` are required.")
        now = time.time()
        expired_hit = False
        with self.log._write() as conn:
            row = conn.execute(
                "SELECT * FROM pending_interactions WHERE interaction_id = ?",
                (iid,),
            ).fetchone()
            if row is None:
                raise ValueError(f"Unknown interaction_id: {iid}")
            if str(row["room_id"]) != rid:
                raise PermissionError(f"Interaction {iid!r} does not belong to room {rid!r}.")
            if expected_seat_handle is not None and str(row["seat_handle"]) != normalize_seat_handle(expected_seat_handle):
                raise PermissionError(
                    f"Interaction {iid!r} belongs to seat @{row['seat_handle']}, not @{expected_seat_handle}."
                )
            if str(row["status"]) != "pending":
                raise ValueError(f"Interaction {iid!r} is already {row['status']!r} (not pending).")
            exp = row["expires_at"]
            if exp is not None and float(exp) <= now:
                conn.execute(
                    "UPDATE pending_interactions SET status = 'expired', resolved_at = ? WHERE interaction_id = ? AND status = 'pending'",
                    (now, iid),
                )
                expired_hit = True
            else:
                scope = _safe_json_loads(row["scope_json"], {})
                if expected_goal_revision is not None and "goal_revision" in scope:
                    if int(scope["goal_revision"]) != int(expected_goal_revision):
                        raise StaleInteractionError(
                            f"Stale goal_revision: interaction bound to {scope['goal_revision']}, caller sent {expected_goal_revision}."
                        )
                if expected_attempt_id is not None and (scope.get("attempt_id") or expected_attempt_id):
                    if str(scope.get("attempt_id") or "") != str(expected_attempt_id):
                        raise StaleInteractionError(
                            f"Stale attempt_id: interaction bound to {scope.get('attempt_id')!r}, caller sent {expected_attempt_id!r}."
                        )
                if expected_workspace_anchor_hash is not None and (scope.get("workspace_anchor_hash") or expected_workspace_anchor_hash):
                    if str(scope.get("workspace_anchor_hash") or "") != str(expected_workspace_anchor_hash):
                        raise StaleInteractionError(
                            "Workspace evidence changed since preview; refresh preview before resolving."
                        )
                if expected_policy_hash is not None and (scope.get("policy_hash") or expected_policy_hash):
                    if str(scope.get("policy_hash") or "") != str(expected_policy_hash):
                        raise StaleInteractionError(
                            "Seat access policy drifted since interaction was issued; re-evaluation required."
                        )
                if expected_provider_request_id is not None and (row["provider_request_id"] or expected_provider_request_id):
                    if str(row["provider_request_id"] or "") != str(expected_provider_request_id):
                        raise StaleInteractionError(
                            f"Provider request mismatch: expected {row['provider_request_id']!r}, got {expected_provider_request_id!r}."
                        )
                allowed = scope.get("allowed_decisions")
                decision_val = str((response or {}).get("decision") or "").strip().lower()
                if isinstance(allowed, list) and allowed and decision_val not in {str(x).strip().lower() for x in allowed}:
                    raise ValueError(
                        f"Decision {decision_val!r} is outside the requested interaction scope ({', '.join(str(x) for x in allowed)})."
                    )

                cur = conn.execute(
                    """
                    UPDATE pending_interactions
                    SET status = 'resolved', response_json = ?, resolved_at = ?
                    WHERE interaction_id = ? AND status = 'pending'
                    """,
                    (json.dumps(redact_nested(response), ensure_ascii=False), now, iid),
                )
                if cur.rowcount != 1:
                    raise ValueError(f"Interaction {iid!r} was already resolved concurrently.")
                if apply_in_transaction is not None:
                    apply_in_transaction(conn)
                updated = conn.execute(
                    "SELECT * FROM pending_interactions WHERE interaction_id = ?",
                    (iid,),
                ).fetchone()
        if expired_hit:
            raise InteractionExpiredError(f"Interaction {iid!r} has expired (fail-closed).")
        return self._row_to_interaction(updated)
