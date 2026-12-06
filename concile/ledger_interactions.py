"""Request idempotency dedup and interactive approval/input ledger operations."""

from __future__ import annotations

import copy
import json
import sqlite3
import time
import uuid
from collections import OrderedDict
from typing import Any, Callable, Dict, List, Optional

from concile.ledger_common import (
    DedupConflictError,
    DedupScopeError,
    InteractionExpiredError,
    StaleInteractionError,
    VALID_DEDUP_STATUSES,
    VALID_INTERACTION_KINDS,
    InteractionStatus,
    StatusEntity,
    _request_scope,
    _safe_json_loads,
    compute_payload_sha256,
    rejected_transition,
)
from concile.redaction import normalize_seat_handle, redact_nested, validate_id, validate_request_id

class LedgerInteractionMixin:
    """Request idempotency dedup and interactive approval/input ledger operations."""

    # Host contract (set by `ExecutionLedger.__init__`); declared for readers and type checkers.
    log: Any
    _dedup_cache_lock: Any
    _dedup_cache: "OrderedDict[str, Dict[str, Any]]"
    _dedup_cache_dv: int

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

    _DEDUP_CACHE_MAX = 512

    def _current_dedup_dv(self) -> int:
        return self.log._data_version(max_age=0.0)

    def _dedup_cache_get(self, req_id: str) -> Optional[Dict[str, Any]]:
        lock = self._dedup_cache_lock
        cache = self._dedup_cache
        dv = self._current_dedup_dv()
        if dv < 0:
            return None
        with lock:
            if self._dedup_cache_dv != dv:
                cache.clear()
                self._dedup_cache_dv = dv
                return None
            rec = cache.get(req_id)
            if rec is not None:
                cache.move_to_end(req_id)
                return copy.deepcopy(rec)
        return None

    def _dedup_cache_put(self, record: Dict[str, Any], *, expected_dv: int) -> None:
        # Cache ONLY immutable terminal receipts (`completed`/`failed`) verified against a stable PRAGMA data_version.
        if expected_dv < 0 or record.get("status") not in ("completed", "failed"):
            return
        lock = self._dedup_cache_lock
        cache = self._dedup_cache
        req_id = str(record.get("client_request_id") or "")
        if not req_id:
            return
        if self._current_dedup_dv() != expected_dv:
            return
        stored = copy.deepcopy(record)
        with lock:
            if self._dedup_cache_dv != expected_dv:
                cache.clear()
                self._dedup_cache_dv = expected_dv
            cache[req_id] = stored
            cache.move_to_end(req_id)
            while len(cache) > self._DEDUP_CACHE_MAX:
                cache.popitem(last=False)

    def _dedup_cache_clear(self) -> None:
        with self._dedup_cache_lock:
            self._dedup_cache.clear()
            self._dedup_cache_dv = -1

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

        cached = self._dedup_cache_get(req_id)
        if cached is not None:
            if str(cached["scope_room_id"]) != rid:
                raise DedupScopeError(f"Request ID {req_id!r} does not belong to room {rid!r}.")
            if str(cached["action"]) != clean_action or str(cached["payload_sha256"]) != digest:
                raise DedupConflictError(f"Request ID {req_id!r} was already used with a different action or payload.")
            return {"created": False, "record": cached}

        now = time.time()
        clean_att = str(attempt_id or "")
        clean_run = str(run_id or "")
        dv_before = self._current_dedup_dv()
        existing_rec: Optional[Dict[str, Any]] = None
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
                existing_rec = self._row_to_dedup(cur)
            else:
                conn.execute(
                    """
                    INSERT INTO request_dedup (
                        client_request_id, scope_room_id, action, payload_sha256,
                        status, attempt_id, run_id, result_json, created_at, updated_at
                    )
                    VALUES (?, ?, ?, ?, 'reserved', ?, ?, '{}', ?, ?)
                    """,
                    (req_id, rid, clean_action, digest, clean_att, clean_run, now, now),
                )
        if existing_rec is not None:
            self._dedup_cache_put(existing_rec, expected_dv=dv_before)
            return {"created": False, "record": existing_rec}
        return {
            "created": True,
            "record": {
                "client_request_id": req_id,
                "scope_room_id": rid,
                "action": clean_action,
                "payload_sha256": digest,
                "status": "reserved",
                "attempt_id": clean_att,
                "run_id": clean_run,
                "result": {},
                "created_at": now,
                "updated_at": now,
            },
        }

    def get_request(self, client_request_id: str, *, scope_room_id: str) -> Optional[Dict[str, Any]]:
        req_id = validate_request_id(client_request_id, "client_request_id")
        rid = _request_scope(scope_room_id)
        if not req_id or not rid:
            return None
        cached = self._dedup_cache_get(req_id)
        if cached is not None:
            if str(cached["scope_room_id"]) != rid:
                raise DedupScopeError(f"Request ID {req_id!r} does not belong to room {rid!r}.")
            return cached
        dv_before = self._current_dedup_dv()
        with self.log._read() as conn:
            row = conn.execute(
                "SELECT * FROM request_dedup WHERE client_request_id = ?",
                (req_id,),
            ).fetchone()
        if row is None:
            return None
        if str(row["scope_room_id"]) != rid:
            raise DedupScopeError(f"Request ID {req_id!r} does not belong to room {rid!r}.")
        rec = self._row_to_dedup(row)
        self._dedup_cache_put(rec, expected_dv=dv_before)
        return rec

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
        cached = self._dedup_cache_get(req_id)
        if cached is not None:
            if str(cached["scope_room_id"]) != rid:
                raise DedupScopeError(f"Request ID {req_id!r} does not belong to room {rid!r}.")
            return cached
        now = time.time()
        dv_before = self._current_dedup_dv()
        noop_rec: Optional[Dict[str, Any]] = None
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
                noop_rec = self._row_to_dedup(cur)
            else:
                new_run = str(run_id) if run_id is not None else str(cur["run_id"])
                new_att = str(attempt_id) if attempt_id is not None else str(cur["attempt_id"])
                if result is not None:
                    redacted_res = redact_nested(result)
                    new_res_json = json.dumps(redacted_res, ensure_ascii=False)
                else:
                    new_res_json = str(cur["result_json"] or "{}")
                    redacted_res = _safe_json_loads(new_res_json, {})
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
                    (status, new_run, new_att, new_res_json, now, req_id),
                )
                rec = {
                    "client_request_id": req_id,
                    "scope_room_id": rid,
                    "action": str(cur["action"]),
                    "payload_sha256": str(cur["payload_sha256"]),
                    "status": status,
                    "attempt_id": new_att,
                    "run_id": new_run,
                    "result": redacted_res if isinstance(redacted_res, dict) else {},
                    "created_at": cur["created_at"],
                    "updated_at": now,
                }
        if noop_rec is not None:
            self._dedup_cache_put(noop_rec, expected_dv=dv_before)
            return noop_rec
        self._dedup_cache_clear()
        return rec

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
            deleted = int(cur.rowcount or 0)
        if deleted:
            self._dedup_cache_clear()
        return deleted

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

    def list_pending_recovery_interactions(
        self,
        *,
        exclude_room_id: str = "",
        limit: int = 50,
    ) -> List[Dict[str, Any]]:
        """List pending `reconcile_confirm` interactions outside `exclude_room_id` (fast path: 0 rows -> instant)."""
        self.expire_pending_interactions()
        clauses = ["status = 'pending'", "kind = 'reconcile_confirm'"]
        params: List[Any] = []
        excl = validate_id(exclude_room_id, "room_id") if exclude_room_id else ""
        if excl:
            clauses.append("room_id != ?")
            params.append(excl)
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
            if str(row["status"]) != InteractionStatus.PENDING:
                # Resolving is the `pending -> resolved` transition; a settled interaction is final.
                raise rejected_transition(
                    StatusEntity.INTERACTION, row["status"], InteractionStatus.RESOLVED, subject=iid,
                    message=f"Interaction {iid!r} is already {row['status']!r} (not pending).",
                )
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
