"""Seat/session/workspace lease fencing and daemon observation helpers."""

from __future__ import annotations

import json
import os
import sqlite3
import time
import uuid
from typing import Any, Dict, List, Optional, Sequence

from concile.ledger_common import (
    Fence,
    LeaseConflictError,
    LeaseError,
    LeaseExpiredNeedsRecoveryError,
    StaleInteractionError,
    StaleLeaseOwnerError,
    TERMINAL_GOAL_STATUSES,
    _safe_json_loads,
    seat_lease_key,
    session_lease_key,
)
from concile.redaction import (
    normalize_seat_handle,
    redact_nested,
    redact_text,
    truncate_text,
    validate_id,
    validate_lease_key,
    validate_request_id,
)

class LedgerLeaseMixin:
    """Seat/session/workspace lease fencing and daemon observation helpers."""

    _RELEASE_LEASE = (
        "UPDATE seat_leases SET owner_id = '', owner_pid = 0, run_id = '', "
        "attempt_id = '', expires_at = 0 "
    )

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
