"""Seat/session/workspace lease fencing and daemon observation helpers."""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from collections import deque
from typing import Any, Callable, Deque, Dict, List, NamedTuple, Optional, Sequence, Tuple

from concile.i18n import keyed_error
from concile.ledger_common import (
    Fence,
    LeaseConflictError,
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
    validate_id,
    validate_lease_key,
    validate_request_id,
)
from concile.log import RateLimiter, get_logger

logger = get_logger(__name__)
_LOG_LIMITER = RateLimiter(60.0)


# --------------------------------------------------------------------------- sleep/wake detection


class ClockJump(NamedTuple):
    """A forward wall-clock jump: the machine slept (or the clock was stepped) between two samples."""

    before_wall: float  # wall time of the last sample before the jump
    after_wall: float  # wall time of the sample that detected it
    seconds: float  # wall-clock advance the monotonic clock did not see


class WallClockJumpDetector:
    """Detect suspend/resume (laptop sleep) and forward wall-clock steps.

    `time.monotonic()` stops while the machine sleeps (macOS `mach_absolute_time`, Linux
    `CLOCK_MONOTONIC`); `time.time()` does not. While the machine is awake both advance equally, so
    between two samples `(wall delta) - (monotonic delta)` is exactly the slept (or stepped) time,
    however far apart the samples are. Differences up to `threshold` seconds are scheduling noise or
    NTP slewing and are ignored; backward steps are ignored as well (leases only live longer then).

    Lease writes and fence checks sample the detector *before* they read the wall clock, so a jump is
    always recorded before any heartbeat written after it: a jump with `after_wall > heartbeat_at`
    happened after that heartbeat.
    """

    def __init__(
        self,
        *,
        wall: Callable[[], float] = time.time,
        mono: Callable[[], float] = time.monotonic,
        threshold: float = 2.0,
        history: int = 64,
    ) -> None:
        self._wall = wall
        self._mono = mono
        self._threshold = max(0.0, float(threshold))
        self._lock = threading.Lock()
        self._last = (float(wall()), float(mono()))
        self._jumps: Deque[ClockJump] = deque(maxlen=max(1, int(history)))

    def observe(self) -> Tuple[float, Optional[ClockJump]]:
        """Sample both clocks; return the wall time and the jump detected by this sample, if any."""
        with self._lock:
            wall, mono = float(self._wall()), float(self._mono())
            last_wall, last_mono = self._last
            self._last = (wall, mono)
            gap = (wall - last_wall) - (mono - last_mono)
            if gap <= self._threshold:
                return wall, None
            jump = ClockJump(last_wall, wall, gap)
            self._jumps.append(jump)
        logger.info("Wall clock jumped %.1fs ahead of the monotonic clock (sleep/wake or clock step).", gap)
        return wall, jump

    def jumps_after(self, wall_ts: float) -> List[ClockJump]:
        """Jumps detected after the wall time `wall_ts` (samples the clocks first)."""
        self.observe()
        with self._lock:
            return [jump for jump in self._jumps if jump.after_wall > wall_ts]

    def slept_since(self, wall_ts: float) -> float:
        """Seconds of detected sleep (and forward clock steps) after the wall time `wall_ts`."""
        return sum(jump.seconds for jump in self.jumps_after(wall_ts))


# Process-wide: every lease of this process and the scheduler tick share one view of sleeps.
WALL_CLOCK = WallClockJumpDetector()


def lease_is_current(lease_key: str, heartbeat_at: Any, expires_at: Any) -> bool:
    """Whether the caller's own lease is still valid.

    A lease whose wall-clock expiry passed only because the machine slept is still current: no
    other process took it over (the caller checked owner and generation), the owner did not stop
    heartbeating, it was suspended together with every other process of the host. Without this,
    waking a laptop fenced every running goal although nothing went wrong. A lease that expired
    without a sleep (a stuck heartbeat) stays expired.
    """
    now, _ = WALL_CLOCK.observe()
    expiry = float(expires_at or 0.0)
    if expiry > now:
        return True
    slept = WALL_CLOCK.slept_since(float(heartbeat_at or 0.0))
    if slept > 0.0 and expiry + slept > now:
        if _LOG_LIMITER.allow(f"slept:{lease_key}"):
            logger.info("Lease %s expired only by %.0fs of detected sleep; still owned.", lease_key, slept)
        return True
    return False


# --------------------------------------------------------------------------- owner (process) leases

OWNER_LEASE_TTL_SECONDS = 45.0
# Live-owner predicate for SQL; `{owner}` is the column/expression holding the owner id, `?` the wall clock.
OWNER_LEASE_LIVE_SQL = (
    "EXISTS (SELECT 1 FROM seat_leases ol WHERE ol.lease_key = 'owner:' || {owner} "
    "AND ol.owner_id = {owner} AND ol.expires_at > ?)"
)


def owner_lease_key(owner_id: str) -> str:
    """Lease key of an owner's process lease (`owner:<owner_id>`; no room, no seat)."""
    clean = validate_request_id(owner_id, "owner_id")
    if not clean:
        raise ValueError("`owner_id` is required.")
    return validate_lease_key(f"owner:{clean}")


def renew_owner_lease_locked(
    conn: sqlite3.Connection, owner_id: str, *, ttl_seconds: float = OWNER_LEASE_TTL_SECONDS,
) -> float:
    """Create or extend the owner's process lease in the caller's write transaction; returns the expiry.

    Replaces PID probing for crash detection: a crashed owner stops renewing and its lease expires,
    while a reused PID can never make a dead owner look alive. `release_owner_leases()` on a clean
    shutdown releases it like every other lease of the owner.
    """
    key = owner_lease_key(owner_id)
    now, _ = WALL_CLOCK.observe()
    expires = now + max(0.05, float(ttl_seconds))
    conn.execute(
        """
        INSERT INTO seat_leases (
            lease_key, room_id, seat_handle, external_thread_id, owner_id,
            owner_pid, generation, run_id, attempt_id, acquired_at, heartbeat_at, expires_at
        )
        VALUES (?, '', '', '', ?, ?, 1, '', '', ?, ?, ?)
        ON CONFLICT(lease_key) DO UPDATE SET
            generation = seat_leases.generation + (seat_leases.owner_id != excluded.owner_id),
            acquired_at = CASE WHEN seat_leases.owner_id = excluded.owner_id
                               THEN seat_leases.acquired_at ELSE excluded.acquired_at END,
            owner_id = excluded.owner_id, owner_pid = excluded.owner_pid,
            heartbeat_at = excluded.heartbeat_at, expires_at = excluded.expires_at
        """,
        (key, owner_id, os.getpid(), now, now, expires),
    )
    return expires


def release_owner_lease_locked(conn: sqlite3.Connection, owner_id: str) -> int:
    """Release the owner's process lease in the caller's write transaction."""
    return int(conn.execute(
        LedgerLeaseMixin._RELEASE_LEASE + "WHERE lease_key = ? AND owner_id = ?",
        (owner_lease_key(owner_id), owner_id),
    ).rowcount or 0)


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
    def _format_expired_lease_recovery_locked(
        conn: sqlite3.Connection,
        key: str,
        cur: Any,
        *,
        attempt_status: str = "",
        held_for_recovery: bool = False,
    ) -> str:
        cur_owner = str(cur["owner_id"] or "")
        cur_gen = int(cur["generation"] or 0)
        cur_rid = str(cur["room_id"] or "")
        cur_seat = str(cur["seat_handle"] or "")
        cur_att_id = str(cur["attempt_id"] or "")
        room_title = ""
        if cur_rid:
            r_row = conn.execute("SELECT title FROM rooms WHERE room_id = ?", (cur_rid,)).fetchone()
            if r_row is not None:
                room_title = redact_text(str(r_row["title"] or "").strip())[:80]
        goal_id = ""
        att_stat = str(attempt_status or "")
        if cur_att_id:
            a_row = conn.execute(
                "SELECT goal_id, status FROM goal_attempts WHERE attempt_id = ?",
                (cur_att_id,),
            ).fetchone()
            if a_row is not None:
                goal_id = str(a_row["goal_id"] or "")
                att_stat = att_stat or str(a_row["status"] or "")
        if not goal_id and cur_rid:
            if cur_seat:
                g_row = conn.execute(
                    "SELECT goal_id FROM goals WHERE room_id = ? AND seat_handle = ? AND status = 'needs_reconcile' ORDER BY updated_at DESC LIMIT 1",
                    (cur_rid, cur_seat),
                ).fetchone()
            else:
                g_row = conn.execute(
                    "SELECT goal_id FROM goals WHERE room_id = ? AND status = 'needs_reconcile' ORDER BY updated_at DESC LIMIT 1",
                    (cur_rid,),
                ).fetchone()
            if g_row is not None:
                goal_id = str(g_row["goal_id"] or "")
        if held_for_recovery:
            base = (
                f"Lease {key!r} held by {cur_owner!r} (gen={cur_gen}) is awaiting "
                "recovery before new dispatch."
            )
        elif attempt_status and cur_att_id:
            base = (
                f"Lease {key!r} expired while attempt {cur_att_id!r} is still {attempt_status!r}; "
                "recovery required."
            )
        else:
            base = (
                f"Lease {key!r} held by {cur_owner!r} (gen={cur_gen}) expired and requires "
                "recovery before new dispatch."
            )
        details: List[str] = []
        if cur_rid:
            room_desc = f"{room_title!r} ({cur_rid})" if room_title else cur_rid
            details.append(f"blocking room {room_desc}")
        if cur_seat:
            details.append(f"seat @{cur_seat}")
        if goal_id:
            details.append(f"goal {goal_id}" + (f" ({att_stat})" if att_stat else ""))
        if details:
            if goal_id or att_stat == "outcome_unknown":
                return f"{base} [{', '.join(details)} — resolve the pending Recovery banner (Resume or Discard) to unlock.]"
            return f"{base} [{', '.join(details)}]"
        return base

    def describe_expired_lease_recovery(self, lease_key: str, cur: Optional[Dict[str, Any]] = None) -> str:
        """Build an actionable recovery error message for an expired or recovery-held lease."""
        key = validate_lease_key(lease_key)
        with self.log._read() as conn:
            row = cur
            if row is None:
                db_row = conn.execute("SELECT * FROM seat_leases WHERE lease_key = ?", (key,)).fetchone()
                if db_row is None:
                    return f"Lease {key!r} expired and requires recovery before new dispatch."
                row = self._row_to_lease(db_row)
            held = float(row.get("expires_at") or 0) > time.time()
            return self._format_expired_lease_recovery_locked(conn, key, row, held_for_recovery=held)

    @staticmethod
    def _assert_fence_locked(conn: sqlite3.Connection, fence: Optional[Fence]) -> None:
        if fence is None:
            return
        lease_key, owner_id, generation = fence
        row = conn.execute(
            "SELECT owner_id, generation, heartbeat_at, expires_at FROM seat_leases WHERE lease_key = ?",
            (lease_key,),
        ).fetchone()
        if (row is None or str(row["owner_id"]) != str(owner_id) or int(row["generation"]) != int(generation)
                or not lease_is_current(lease_key, row["heartbeat_at"], row["expires_at"])):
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
        reclaim_expired: Any = False,
        control_goal_id: str = "", guard: Optional[Callable[[sqlite3.Connection], None]] = None,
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
        with self.log._write(guard) as conn:  # `guard`: e.g. the seat's effect claim (Anhang C.6)
            now, _ = WALL_CLOCK.observe()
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
                raise keyed_error(LeaseExpiredNeedsRecoveryError, "lease.goal_recovery_required",
                                  goal=previous["goal_id"], lease=repr(key))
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
                    if cur_att:
                        att_row = conn.execute(
                            "SELECT status FROM goal_attempts WHERE attempt_id = ?",
                            (cur_att,),
                        ).fetchone()
                        if att_row is not None and str(att_row["status"]) == "outcome_unknown":
                            raise LeaseExpiredNeedsRecoveryError(
                                self._format_expired_lease_recovery_locked(
                                    conn, key, cur, attempt_status="outcome_unknown", held_for_recovery=True
                                )
                            )
                    raise keyed_error(LeaseConflictError, "lease.held", lease=repr(key), owner=repr(cur_owner),
                                      room=cur["room_id"], run=cur_run, pid=cur["owner_pid"], gen=cur_gen)
                if cur_owner:
                    allow_reclaim = reclaim_expired(self._row_to_lease(cur)) if callable(reclaim_expired) else bool(reclaim_expired)
                    if not allow_reclaim:
                        raise LeaseExpiredNeedsRecoveryError(
                            self._format_expired_lease_recovery_locked(conn, key, cur)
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
                            self._format_expired_lease_recovery_locked(
                                conn, key, cur, attempt_status=str(att_row["status"])
                            )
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
        reclaim_expired: Any = False,
        control_goal_id: str = "",
        guard: Optional[Callable[[sqlite3.Connection], None]] = None,
    ) -> Dict[str, Any]:
        """Acquire `seat:<room>:<seat>`; `guard(conn)` runs first in the same transaction (the effect claim)."""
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
            guard=guard,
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
        reclaim_expired: Any = False,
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

    def release_leases(self, fences: Sequence[Optional[Fence]],
                       guard: Optional[Callable[[sqlite3.Connection], None]] = None) -> int:
        """Release multiple active leases in a single write transaction without waking UI long-polls.

        `guard` runs in the same transaction (a seat turn settles its effect there, plan Anhang C.6); a
        guarded release notifies waiters, because a room deletion may wait for that effect.
        """
        active = [(validate_lease_key(f[0]), f[1], int(f[2])) for f in fences if f is not None]
        if not active and guard is None:
            return 0
        released = 0
        with (self.log._write(guard) if guard is not None else self.log._write_quiet()) as conn:
            for key, owner_id, gen in active:
                cur = conn.execute(
                    self._RELEASE_LEASE + "WHERE lease_key = ? AND owner_id = ? AND generation = ?",
                    (key, owner_id, gen),
                )
                released += int(cur.rowcount or 0)
        return released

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
            now, _ = WALL_CLOCK.observe()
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
            now, _ = WALL_CLOCK.observe()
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

    @staticmethod
    def _require_local_stop(conn, goal, attempt_id, transport):
        """Check Stop evidence in the transaction that releases the exact attempt's leases.

        A dead owner can leave a cancelled seat, too. Only a normally settled, process-bound
        effect of this attempt proves the local handler returned. External effects remain unknown.
        """
        rid, seat, tid = goal["room_id"], goal["seat_handle"], goal["external_thread_id"]
        row = conn.execute(
            """SELECT r.seat_states_json, r.cancel_requested, r.cancel_seats_json
               FROM goal_attempts a JOIN runs r ON r.run_id=a.run_id
               JOIN seat_sessions s ON s.room_id=r.room_id AND s.seat_handle=a.seat_handle
               JOIN effects e ON e.room_id=r.room_id AND e.seat_handle=a.seat_handle
               WHERE a.attempt_id=? AND a.goal_id=? AND r.room_id=? AND a.seat_handle=?
                 AND a.status='outcome_unknown' AND a.ended_at IS NOT NULL
                 AND a.external_thread_id=? AND s.external_thread_id=? AND s.transport=?
                 AND r.status='cancelled' AND r.completed_at IS NOT NULL
                 AND e.kind='seat.turn.start' AND e.process_bound=1 AND e.status='cancelled'
                 AND e.claimed_at IS NOT NULL AND e.finished_at IS NOT NULL AND e.error IS NULL
                 AND json_extract(e.payload_json,'$.run_id')=r.run_id
                 AND NOT EXISTS (SELECT 1 FROM effects live WHERE live.room_id=r.room_id
                     AND live.seat_handle=a.seat_handle AND live.status IN ('pending','running'))""",
            (attempt_id, goal["goal_id"], rid, seat, tid, tid, transport),
        ).fetchone()
        state = _safe_json_loads(row["seat_states_json"], {}).get(seat) if row else None
        if not (tid and isinstance(state, dict) and state.get("status") == "cancelled"
                and state.get("thread_id") == tid and state.get("transport") == transport
                and (row["cancel_requested"] or seat in _safe_json_loads(row["cancel_seats_json"], []))):
            raise keyed_error(LeaseConflictError, "goal.prior_turn_unconfirmed")

    def apply_recovery_decision(self, conn, *, goal, attempt_id, decision, anchor_hash, resume_request_id="",
                                local_transport=""):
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
            raise keyed_error(LeaseConflictError, "lease.previous_run_active")
        now = time.time()
        checkpoint = {"decision": decision, "attempt_id": attempt_id,
                      "workspace_anchor_hash": anchor_hash, "confirmed_at": now}
        next_status = "paused" if decision == "resume_from_checkpoint" else "clear_requested"
        if local_transport:
            self._require_local_stop(conn, goal, attempt_id, local_transport)
            checkpoint["stopped_transport"] = local_transport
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
