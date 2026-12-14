"""Effects (plan task 4B, Anhang C): the persisted control plane of a room (table `effects`, migration 006).

An effect is one unit of room work whose ownership has to outlive the in-memory state of a process:

* `seat.turn.start` (process-bound): one seat turn. Claimed when the seat starts (after the in-process seat
  lock) in the transaction that acquires its seat lease, settled when it ends in the transaction that
  releases the seat's leases (C.6), so a seat turn writes no transaction of its own. Its lane
  (`seat_handle`) is the seat handle; a `/btw` sidecar, which by design runs beside the seat's own turn
  in a forked read-only session, claims its own lane `<handle>+btw:<run_id>`.
* `room.autopilot` (process-bound): one Autopilot session, i.e. the coordinator that drives its waves
  (one run per wave, `turns/coordinator.py`). Claimed in the transaction that creates the session's first
  run, settled when the coordinator reaches DONE. Lane `#autopilot:<run_id>`: a new session may overlap the one it supersedes.
* `room.delete` (not process-bound, lane `NULL` = room-wide): the deletion barrier of a room.

Claim rule (C.2). A lane effect is claimable when the room has no open (`pending`/`running`) room-wide
effect and its lane has no open effect; it is inserted directly as `running` (nobody queues seat turns in
the table: the in-process seat lock orders turns of one seat, the lane rule orders them across
processes). A room-wide effect is inserted `pending` (the barrier: from then on no lane effect and no new
run of the room can be claimed or created) and claimed once no effect of the room is `running` and no
older one is `pending` (`UPDATE ... RETURNING`, SQLite >= 3.35).

Owner. `owner_id` is the orchestrator's owner id. It is alive while its process lease
(`owner:<owner_id>` in `seat_leases`) is current; every claim transaction renews it when due and the
shared lease heartbeat keeps it renewed while the owner has open effects (`keep_owner_lease`). An owner
whose lease expired (outside a detected host sleep, see `ledger_leases.WALL_CLOCK`), whose lease is gone,
or whose lease names a process that no longer exists is gone: its process-bound effects are `cancelled`
(`owner_gone`), its non-process-bound ones go back to `pending` without owner and are replayed by the
`EffectWorker`. This happens wherever open effects of a room are inspected (claims, the barrier wait) and
in start-up recovery (C.4, `recover`), which also interrupts the gone owner's runs and releases its
non-goal seat leases. Shutdown (C.5, `settle_owner_shutdown`) settles this owner's own open effects the
same way, deterministically, before the database closes.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
import uuid
from typing import Any, Callable, Dict, Iterable, List, Mapping, NamedTuple, Optional, Sequence, Tuple, TypeVar

from concile.i18n import keyed_error, t
from concile.ledger_common import EffectStatus, LeaseConflictError, StatusEntity, transition
from concile.ledger_leases import OWNER_LEASE_TTL_SECONDS, WALL_CLOCK, LedgerLeaseMixin, renew_owner_lease_locked
from concile.log import get_logger

logger = get_logger(__name__)
T = TypeVar("T")

SEAT_TURN = "seat.turn.start"
AUTOPILOT = "room.autopilot"
ROOM_DELETE = "room.delete"


class EffectKind(NamedTuple):
    process_bound: bool
    room_wide: bool


# C.1 kinds in use. `seat.turn.steer`/`seat.turn.interrupt` stay synchronous controls of a claimed seat turn
# and `room.cleanup`/`seat.session.release` steps of the `room.delete` plan (deviation, see the plan).
KINDS: Mapping[str, EffectKind] = {
    SEAT_TURN: EffectKind(process_bound=True, room_wide=False),
    AUTOPILOT: EffectKind(process_bound=True, room_wide=False),
    ROOM_DELETE: EffectKind(process_bound=False, room_wide=True),
}

# `error` codes of effects settled by the control plane itself.
OWNER_GONE = "owner_gone"
SHUTDOWN = "shutdown"
STALE_CLAIM = "stale_claim"
LIFTED = "lifted"
NO_RESULT = "no_result"

_OPEN = "status IN ('pending', 'running')"
_COLUMNS = "effect_id, room_id, seat_handle, kind, payload_json, status, process_bound, attempt, owner_id, created_at"
# Renew the own process lease in a claim once a third of its TTL has passed (as the scheduler does).
_RENEW_AFTER = OWNER_LEASE_TTL_SECONDS / 3.0
# Seat result status -> effect outcome.
_SEAT_OUTCOME = {"completed": EffectStatus.DONE.value, "error": EffectStatus.FAILED.value}
# Autopilot stop reason -> outcome of the session's `room.autopilot` effect (C.3). A stop or an abort of the
# session (the user's Stop, shutdown, a newer session superseding it) is `cancelled`; a session a seat failure
# ended (error, timeout, usage limit) is `failed` with the stop reason as `error`; every other end, including the
# Andon stops that are decisions of the session itself (`max_rounds`, `need_human`, `stagnation`, quorum,
# `auto_off`), is `done`.
_AUTOPILOT_CANCELLED = frozenset({"user_stop", "shutdown", "superseded"})
_AUTOPILOT_FAILED = frozenset({"invalid_target", "group_blocked", "seat_error", "seat_timeout", "usage_limit"})
# `error` of a `room.autopilot` effect whose coordinator failed (it ended after its running seats).
COORDINATOR_ERROR = "coordinator_error"
# A seat turn whose combined lease-release/settle transaction failed (C.6) settles its effect and releases its
# leases in separate transactions, each retried after these pauses (every attempt itself already waits up to
# the SQLite busy timeout). The happy path stays one transaction.
SETTLE_RETRY_DELAYS: Tuple[float, ...] = (0.05, 0.25)


class RoomDeletionRejected(RuntimeError):
    """Room work or a room deletion was refused before any state change: the room is under its barrier."""


class EffectBusy(LeaseConflictError):
    """A lane effect is held by a live owner (another process runs this seat right now)."""


def deleting_message(room_id: str, locale: Optional[str]) -> str:
    return t("dispatch.app.room_deleting", locale or None, room=room_id)


def seat_outcome(results: Sequence[Dict[str, Any]], handle: str) -> Tuple[str, Optional[str]]:
    """Effect outcome of a seat turn from its result entry (the last one of `handle`)."""
    for res in reversed(list(results)):
        if res.get("handle") == handle:
            status = str(res.get("status") or "")
            return _SEAT_OUTCOME.get(status, EffectStatus.CANCELLED.value), None
    return EffectStatus.FAILED.value, NO_RESULT


def autopilot_outcome(stop_reason: str, *, stopped: bool, aborted: bool) -> Tuple[str, Optional[str]]:
    """Effect outcome `(status, error)` of an Autopilot session from its stop reason.

    `stopped`: the session's Stop event is set (it wins over a decision taken while it arrived); `aborted`: the
    coordinator failed (its root wave did not start or a step raised).
    """
    if aborted:
        return EffectStatus.FAILED.value, COORDINATOR_ERROR
    if stopped or stop_reason in _AUTOPILOT_CANCELLED:
        return EffectStatus.CANCELLED.value, None
    if stop_reason in _AUTOPILOT_FAILED:
        return EffectStatus.FAILED.value, stop_reason
    return EffectStatus.DONE.value, None


def check_room_barrier_locked(conn: sqlite3.Connection, room_id: str, locale: Optional[str] = None) -> None:
    """Refuse new room work (a run) while the room has an open room-wide effect (its deletion barrier)."""
    if conn.execute(f"SELECT 1 FROM effects WHERE {_OPEN} AND room_id = ? AND seat_handle IS NULL LIMIT 1",
                    (room_id,)).fetchone() is not None:
        raise RoomDeletionRejected(deleting_message(room_id, locale))


def _payload_run_id(row: Mapping[str, Any]) -> str:
    try:
        payload = json.loads(row.get("payload_json") or "{}")
    except (TypeError, ValueError):
        logger.warning("Effect %s has an unreadable payload", row.get("effect_id"), exc_info=True)
        return ""
    return str(payload.get("run_id") or "") if isinstance(payload, dict) else ""


class EffectStore:
    """Table access, claims, settlement, owner death, recovery and shutdown of `effects` for one owner."""

    def __init__(self, log: Any, owner_id: str, *, on_claim: Optional[Callable[[], None]] = None,
                 on_orphans: Optional[Callable[[], None]] = None) -> None:
        self.log = log
        self.owner_id = owner_id
        self.on_claim = on_claim  # after a committed claim: keep the owner lease alive (heartbeat slot)
        self.on_orphans = on_orphans  # non-process-bound effects were released for replay: kick the worker
        self._lease_lock = threading.Lock()
        self._lease_renewed_at = float("-inf")

    # ------------------------------------------------------------------ owner lease

    def _renew_owner_locked(self, conn: sqlite3.Connection, now: float) -> None:
        """Renew the own process lease in the caller's claim transaction when it is missing, foreign or due."""
        with self._lease_lock:
            if now - self._lease_renewed_at < _RENEW_AFTER:
                row = conn.execute("SELECT owner_id, expires_at FROM seat_leases WHERE lease_key = ?",
                                   (f"owner:{self.owner_id}",)).fetchone()
                if row is not None and row["owner_id"] == self.owner_id and float(row["expires_at"]) > now:
                    return
            renew_owner_lease_locked(conn, self.owner_id)
            self._lease_renewed_at = now

    def keep_owner_lease(self) -> bool:
        """Heartbeat step: renew the process lease while this owner has open effects; False once it has none."""
        with self.log._read() as conn:
            busy = conn.execute(f"SELECT 1 FROM effects WHERE owner_id = ? AND {_OPEN} LIMIT 1",
                                (self.owner_id,)).fetchone() is not None
        if busy:
            now, _ = WALL_CLOCK.observe()
            with self.log._write_quiet() as conn:
                self._renew_owner_locked(conn, now)
        return busy

    def _alive_locked(self, conn: sqlite3.Connection, owners: Iterable[str], now: float) -> Dict[str, bool]:
        """Liveness of other owners by their process lease (see the module docstring)."""
        woke = bool(WALL_CLOCK.jumps_after(now - OWNER_LEASE_TTL_SECONDS))
        alive: Dict[str, bool] = {}
        for owner in set(owners):
            if not owner:
                alive[owner] = False
                continue
            row = conn.execute("SELECT owner_id, owner_pid, expires_at FROM seat_leases WHERE lease_key = ?",
                               (f"owner:{owner}",)).fetchone()
            if row is None or row["owner_id"] != owner:
                alive[owner] = False
            elif int(row["owner_pid"] or 0) > 0 and not self.log._pid_alive(int(row["owner_pid"])):
                alive[owner] = False
            else:
                # Right after a host sleep every lease looks expired until its owner renews it.
                alive[owner] = float(row["expires_at"]) > now or woke
        return alive

    # ------------------------------------------------------------------ open effects and owner death

    def _open_rows_locked(self, conn: sqlite3.Connection, now: float, room_id: Optional[str] = None,
                          ) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], bool]:
        """Open effects (of `room_id`, else of every room) after settling those of gone owners.

        Returns `(open_rows, cancelled_rows, orphans)`: a gone owner's process-bound effect is cancelled
        (`owner_gone`) and dropped from the open rows; a non-process-bound one stays open as an ownerless
        `pending` effect (`orphans` is True when any exists, the `EffectWorker` replays it).
        """
        where, params = (" AND room_id = ?", (room_id,)) if room_id is not None else ("", ())
        rows = [dict(r) for r in conn.execute(
            f"SELECT {_COLUMNS} FROM effects WHERE {_OPEN}{where} ORDER BY created_at, effect_id", params)]
        others = {str(r["owner_id"] or "") for r in rows if r["owner_id"] != self.owner_id}
        alive = self._alive_locked(conn, others, now) if others else {}
        kept: List[Dict[str, Any]] = []
        cancelled: List[Dict[str, Any]] = []
        orphans = False
        for row in rows:
            owner = str(row["owner_id"] or "")
            if owner == self.owner_id or alive.get(owner):
                kept.append(row)
            elif row["process_bound"]:
                conn.execute(
                    "UPDATE effects SET status = ?, finished_at = ?, error = ? WHERE effect_id = ? AND status = ?",
                    (transition(StatusEntity.EFFECT, row["status"], EffectStatus.CANCELLED, subject=row["effect_id"]),
                     time.time(), OWNER_GONE, row["effect_id"], row["status"]))
                cancelled.append(row)
            else:
                if owner or row["status"] != EffectStatus.PENDING.value:
                    conn.execute(
                        "UPDATE effects SET status = ?, owner_id = NULL, claimed_at = NULL, error = ? "
                        "WHERE effect_id = ? AND status = ?",
                        (transition(StatusEntity.EFFECT, row["status"], EffectStatus.PENDING, subject=row["effect_id"]),
                         OWNER_GONE, row["effect_id"], row["status"]))
                    logger.info("Effect %s (%s, room %s) of gone owner %s released for replay",
                                row["effect_id"], row["kind"], row["room_id"], owner or "<none>")
                kept.append({**row, "status": EffectStatus.PENDING.value, "owner_id": None})
                orphans = True
        for row in cancelled:
            logger.info("Effect %s (%s, room %s, lane %s) of gone owner %s cancelled",
                        row["effect_id"], row["kind"], row["room_id"], row["seat_handle"], row["owner_id"] or "<none>")
        return kept, cancelled, orphans

    def _after(self, *, claimed: bool, orphans: bool) -> None:
        """Post-commit hooks of a claim or owner-death pass (never inside the write transaction)."""
        for wanted, hook in ((claimed, self.on_claim), (orphans, self.on_orphans)):
            if wanted and hook is not None:
                try:
                    hook()
                except Exception:
                    logger.warning("effect post-commit hook failed", exc_info=True)

    # ------------------------------------------------------------------ lane effects (seat turns, coordinators)

    def _claim_lane_locked(self, conn: sqlite3.Connection, room_id: str, lane: str, kind: str,
                           payload: Dict[str, Any], locale: Optional[str]) -> Tuple[str, bool]:
        """Insert a `running` lane effect if the claim rule allows it; returns `(effect_id, orphans)`."""
        spec = KINDS[kind]
        if spec.room_wide:
            raise ValueError(f"{kind} is room-wide, not a lane effect")
        now, _ = WALL_CLOCK.observe()
        rows, _cancelled, orphans = self._open_rows_locked(conn, now, room_id)
        if any(row["seat_handle"] is None for row in rows):
            raise RoomDeletionRejected(deleting_message(room_id, locale))
        for row in rows:
            if row["seat_handle"] != lane:
                continue
            if row["owner_id"] == self.owner_id and row["status"] == EffectStatus.RUNNING.value:
                # The caller holds this lane's in-process lock, so an own `running` effect is a leftover
                # whose settlement failed earlier; settle it instead of wedging the seat forever.
                logger.warning("Effect %s (%s, room %s, lane %s) was still running when its lane was claimed again; "
                               "settled as failed", row["effect_id"], row["kind"], room_id, lane)
                self._settle_locked(conn, row["effect_id"], EffectStatus.FAILED.value, STALE_CLAIM)
                continue
            raise keyed_error(EffectBusy, "effect.seat_busy", seat=repr(lane), room=room_id,
                              effect=row["effect_id"], owner=row["owner_id"] or "<none>")
        effect_id = f"eff_{uuid.uuid4().hex[:16]}"
        stamp = time.time()
        conn.execute(
            "INSERT INTO effects (effect_id, room_id, seat_handle, kind, payload_json, status, process_bound, attempt, "
            "owner_id, created_at, claimed_at) VALUES (?, ?, ?, ?, ?, 'running', ?, 1, ?, ?, ?)",
            (effect_id, room_id, lane, kind, json.dumps(payload, sort_keys=True), int(spec.process_bound),
             self.owner_id, stamp, stamp))
        self._renew_owner_locked(conn, now)
        return effect_id, orphans

    def seat_turn(self, room_id: str, handle: str, run_id: str, *, sidecar: bool = False,
                  locale: Optional[str] = None) -> "SeatTurnClaim":
        return SeatTurnClaim(self, room_id, handle, run_id, sidecar=sidecar, locale=locale)

    def run_admission(self, room_id: str, *, coordinator: bool, locale: Optional[str] = None) -> "RunAdmission":
        return RunAdmission(self, room_id, coordinator=coordinator, locale=locale)

    def _settle_locked(self, conn: sqlite3.Connection, effect_id: str, status: str, error: Optional[str] = None) -> bool:
        target = transition(StatusEntity.EFFECT, EffectStatus.RUNNING, status, subject=effect_id)
        cur = conn.execute(
            "UPDATE effects SET status = ?, finished_at = ?, error = ? WHERE effect_id = ? AND status = 'running' "
            "AND owner_id = ?", (target, time.time(), error, effect_id, self.owner_id))
        return cur.rowcount == 1

    def settle(self, effect_id: Optional[str], status: str, error: Optional[str] = None) -> bool:
        """Settle an own `running` effect; False (logged) when shutdown or owner death settled it already."""
        if not effect_id:
            return False
        with self.log._write() as conn:
            done = self._settle_locked(conn, effect_id, status, error)
        if not done:
            logger.debug("effect %s was already settled (shutdown or owner death) before its %s", effect_id, status)
        return done

    # ------------------------------------------------------------------ room barrier (`room.delete`)

    def barrier(self, room_id: str) -> Optional[Dict[str, Any]]:
        """The room's open room-wide effect (its deletion barrier), if any."""
        with self.log._read() as conn:
            row = conn.execute(f"SELECT {_COLUMNS} FROM effects WHERE {_OPEN} AND room_id = ? AND seat_handle IS NULL "
                               "ORDER BY created_at LIMIT 1", (room_id,)).fetchone()
        return dict(row) if row is not None else None

    def open_barrier(self, room_id: str) -> Optional[str]:
        """Insert the room's `room.delete` barrier (`pending`, owned by this process); None if one is open."""
        effect_id = f"eff_{uuid.uuid4().hex[:16]}"
        with self.log._write() as conn:
            if conn.execute(f"SELECT 1 FROM effects WHERE {_OPEN} AND room_id = ? AND seat_handle IS NULL LIMIT 1",
                            (room_id,)).fetchone() is not None:
                return None
            if conn.execute("SELECT 1 FROM rooms WHERE room_id = ?", (room_id,)).fetchone() is None:
                return None
            conn.execute(
                "INSERT INTO effects (effect_id, room_id, seat_handle, kind, payload_json, status, process_bound, "
                "attempt, owner_id, created_at) VALUES (?, ?, NULL, ?, '{}', 'pending', 0, 0, ?, ?)",
                (effect_id, room_id, ROOM_DELETE, self.owner_id, time.time()))
            self._renew_owner_locked(conn, WALL_CLOCK.observe()[0])
        self._after(claimed=True, orphans=False)
        return effect_id

    def lift_barrier(self, room_id: str, effect_id: Optional[str] = None) -> bool:
        """Cancel this owner's open barrier of the room (a deletion gave up); the room accepts work again."""
        where, params = ("AND effect_id = ?", (effect_id,)) if effect_id else ("", ())
        with self.log._write() as conn:
            cur = conn.execute(
                f"UPDATE effects SET status = 'cancelled', finished_at = ?, error = ? WHERE room_id = ? "
                f"AND seat_handle IS NULL AND {_OPEN} AND owner_id = ? {where}",
                (time.time(), LIFTED, room_id, self.owner_id, *params))
        return cur.rowcount > 0

    def adopt_orphan(self, kinds: Iterable[str]) -> Optional[Dict[str, Any]]:
        """Take over the oldest ownerless `pending` non-process-bound effect of `kinds` (the worker's replay)."""
        wanted = [k for k in kinds if not KINDS[k].process_bound]
        if not wanted:
            return None
        now, _ = WALL_CLOCK.observe()
        with self.log._write() as conn:
            rows, _cancelled, _orphans = self._open_rows_locked(conn, now)
            for row in rows:
                if row["kind"] in wanted and row["owner_id"] is None and row["status"] == EffectStatus.PENDING.value:
                    conn.execute("UPDATE effects SET owner_id = ? WHERE effect_id = ? AND status = 'pending' "
                                 "AND owner_id IS NULL", (self.owner_id, row["effect_id"]))
                    self._renew_owner_locked(conn, now)
                    adopted = {**row, "owner_id": self.owner_id}
                    break
            else:
                adopted = None
        if adopted is not None:
            self._after(claimed=True, orphans=False)
        return adopted

    def claim_barrier(self, room_id: str, effect_id: str) -> bool:
        """C.2 room-wide claim: `pending -> running` once no effect of the room runs and none older is pending."""
        now, _ = WALL_CLOCK.observe()
        with self.log._write() as conn:
            self._open_rows_locked(conn, now, room_id)
            row = conn.execute(
                """
                UPDATE effects SET status = 'running', claimed_at = ?, attempt = attempt + 1
                WHERE effect_id = (
                    SELECT e.effect_id FROM effects e
                    WHERE e.effect_id = ? AND e.room_id = ? AND e.status = 'pending' AND e.owner_id = ?
                      AND NOT EXISTS (SELECT 1 FROM effects r WHERE r.room_id = e.room_id AND r.status = 'running')
                      AND NOT EXISTS (SELECT 1 FROM effects o WHERE o.room_id = e.room_id AND o.status = 'pending'
                                      AND (o.created_at < e.created_at
                                           OR (o.created_at = e.created_at AND o.effect_id < e.effect_id)))
                    LIMIT 1)
                RETURNING effect_id
                """,
                (time.time(), effect_id, room_id, self.owner_id)).fetchall()
            if not row:
                row = conn.execute("SELECT 1 FROM effects WHERE effect_id = ? AND status = 'running' AND owner_id = ?",
                                   (effect_id, self.owner_id)).fetchall()  # already claimed by this owner
        return bool(row)

    def room_blockers(self, room_id: str) -> Dict[str, int]:
        """Open lane effects of the room by kind (what its barrier waits for); settles those of gone owners."""
        with self.log._read() as conn:
            others = conn.execute(f"SELECT 1 FROM effects WHERE {_OPEN} AND room_id = ? "
                                  "AND (owner_id IS NULL OR owner_id != ?) LIMIT 1", (room_id, self.owner_id)).fetchone()
            if others is None:
                rows = [dict(r) for r in conn.execute(
                    f"SELECT kind, seat_handle FROM effects WHERE {_OPEN} AND room_id = ?", (room_id,))]
        orphans = False
        if others is not None:
            now, _ = WALL_CLOCK.observe()
            with self.log._write() as conn:
                rows, _cancelled, orphans = self._open_rows_locked(conn, now, room_id)
        self._after(claimed=False, orphans=orphans)
        counts: Dict[str, int] = {}
        for row in rows:
            if row["seat_handle"] is not None:
                counts[row["kind"]] = counts.get(row["kind"], 0) + 1
        return counts

    # ------------------------------------------------------------------ recovery (C.4) and shutdown (C.5)

    def recover(self) -> Dict[str, int]:
        """Start-up recovery: classify the open effects of gone owners, interrupt their runs, free their claims.

        Process-bound effects -> `cancelled` (`owner_gone`); their runs still `running` are interrupted like
        after a crash (`EventLog.reap_runs`: seats `interrupted`, partial answers checkpointed) and the gone
        owner's non-goal leases of those runs (seat, workspace, session) plus its process lease are released.
        Non-process-bound effects -> ownerless `pending` (replayed by the worker). Logged with counts.
        """
        now, _ = WALL_CLOCK.observe()
        with self.log._write() as conn:
            rows, cancelled, _orphans = self._open_rows_locked(conn, now)
        runs: Dict[str, str] = {}
        for row in cancelled:
            run_id = _payload_run_id(row)
            if run_id:
                runs[run_id] = str(row["owner_id"] or "")
        reaped = self.log.reap_runs(sorted(runs)) if runs else 0
        released = 0
        owners = {owner for owner in runs.values() if owner} | {str(r["owner_id"]) for r in cancelled if r["owner_id"]}
        if owners:
            with self.log._write() as conn:
                for run_id, owner in runs.items():
                    released += int(conn.execute(
                        LedgerLeaseMixin._RELEASE_LEASE + "WHERE owner_id = ? AND run_id = ? AND attempt_id = ''",
                        (owner, run_id)).rowcount or 0)
                for owner in owners:
                    released += int(conn.execute(LedgerLeaseMixin._RELEASE_LEASE + "WHERE lease_key = ? AND owner_id = ?",
                                                 (f"owner:{owner}", owner)).rowcount or 0)
        replay = sum(1 for row in rows if row["owner_id"] is None)
        counts = {"cancelled": len(cancelled), "replay": replay, "runs_interrupted": reaped, "leases_released": released}
        by_kind: Dict[str, int] = {}
        for row in cancelled:
            by_kind[row["kind"]] = by_kind.get(row["kind"], 0) + 1
        logger.info("Effect recovery: %d process-bound effects of gone owners cancelled %s, %d runs interrupted, "
                    "%d leases released, %d effects pending replay", len(cancelled), by_kind or "", reaped, released, replay)
        return counts  # the caller starts the replay worker after the rest of start-up recovery (C.4 step 4)

    def abandon(self, effect_id: str, error: str) -> bool:
        """Cancel an own open effect whose handler failed (logged by the caller)."""
        with self.log._write() as conn:
            cur = conn.execute(f"UPDATE effects SET status = 'cancelled', finished_at = ?, error = ? WHERE effect_id = ? "
                               f"AND owner_id = ? AND {_OPEN}", (time.time(), error[:200], effect_id, self.owner_id))
        return cur.rowcount == 1

    def settle_owner_shutdown(self) -> Dict[str, int]:
        """Shutdown: this owner's open process-bound effects -> `cancelled` (`shutdown`); its open
        non-process-bound effects stay open without owner, so a later owner replays them."""
        stamp = time.time()
        with self.log._write() as conn:
            cancelled = int(conn.execute(
                f"UPDATE effects SET status = 'cancelled', finished_at = ?, error = ? WHERE owner_id = ? AND {_OPEN} "
                "AND process_bound = 1", (stamp, SHUTDOWN, self.owner_id)).rowcount or 0)
            released = int(conn.execute(
                f"UPDATE effects SET status = 'pending', owner_id = NULL, claimed_at = NULL, error = ? "
                f"WHERE owner_id = ? AND {_OPEN} AND process_bound = 0", (SHUTDOWN, self.owner_id)).rowcount or 0)
        if cancelled or released:
            logger.info("Shutdown settled %d process-bound effects as cancelled and released %d for replay",
                        cancelled, released)
        return {"cancelled": cancelled, "released": released}


def _retry_write(what: str, op: Callable[[], Any]) -> bool:
    """Run the write `op` up to `1 + len(SETTLE_RETRY_DELAYS)` times; True once it returned. Logs every failure."""
    delays = (0.0, *SETTLE_RETRY_DELAYS)
    for attempt, delay in enumerate(delays, start=1):
        if delay > 0.0:
            time.sleep(delay)
        try:
            op()
            return True
        except Exception:
            logger.warning("%s failed (attempt %d of %d)", what, attempt, len(delays), exc_info=True)
    return False


class SeatTurnClaim:
    """The `seat.turn.start` effect of one seat turn: claimed at seat start, settled with the lease release."""

    def __init__(self, store: EffectStore, room_id: str, handle: str, run_id: str, *, sidecar: bool,
                 locale: Optional[str]) -> None:
        self.store = store
        self.room_id = room_id
        self.handle = handle
        self.run_id = run_id
        self.lane = f"{handle}+btw:{run_id}" if sidecar else handle
        self.locale = locale
        self.effect_id: Optional[str] = None
        self.outcome: Optional[str] = None

    def claim(self, acquire: Optional[Callable[[Callable[[sqlite3.Connection], None]], T]] = None) -> Optional[T]:
        """Claim the lane inside the write transaction `acquire(guard)` opens and return its result (C.2, C.6).

        A seat turn passes its seat-lease acquisition (`acquire_seat_lease(..., guard=guard)`), so claim and
        lease commit or roll back together; without `acquire` (a `/btw` sidecar takes no seat lease) the claim
        runs in a transaction of its own. Raises `RoomDeletionRejected` (the room is under its barrier: the
        seat ends `cancelled` without starting) and `EffectBusy` (the lane is held by a live peer); nothing
        is claimed when `acquire` raises.
        """
        staged: Dict[str, Any] = {}

        def _guard(conn: sqlite3.Connection) -> None:
            staged["effect_id"], staged["orphans"] = self.store._claim_lane_locked(
                conn, self.room_id, self.lane, SEAT_TURN, {"run_id": self.run_id}, self.locale)

        if acquire is None:
            with self.store.log._write(_guard):
                result: Optional[T] = None
        else:
            result = acquire(_guard)
        self.effect_id = staged["effect_id"]
        self.store._after(claimed=True, orphans=staged["orphans"])
        return result

    def settle(self, results: Sequence[Dict[str, Any]], release: Callable[[Optional[Callable[[sqlite3.Connection], None]]], Any]) -> None:
        """Release the seat's leases (`release(guard)`) and settle the effect in that one transaction (C.6).

        If that transaction fails (it rolled back as a whole: SQLITE_BUSY after the busy timeout, an I/O
        error), the effect is settled and the leases are released in transactions of their own
        (`_settle_apart`), so a live owner never keeps a `running` seat effect that blocks the room's
        deletion barrier and keeps its owner lease alive. `effect_id` stays set while the effect is open.
        """
        if self.effect_id is None:
            release(None)
            return
        status, error = seat_outcome(results, self.handle)
        effect_id = self.effect_id

        def _settle(conn: sqlite3.Connection) -> None:
            if not self.store._settle_locked(conn, effect_id, status, error):
                logger.debug("seat effect %s was already settled (shutdown or owner death)", effect_id)

        try:
            release(_settle)
        except Exception:
            logger.warning("seat @%s of room %s: releasing its leases and settling effect %s in one transaction "
                           "failed; settling and releasing them apart", self.handle, self.room_id, effect_id,
                           exc_info=True)
            self._settle_apart(effect_id, status, error, release)
            return
        self.effect_id, self.outcome = None, status

    def _settle_apart(self, effect_id: str, status: str, error: Optional[str],
                      release: Callable[[Optional[Callable[[sqlite3.Connection], None]]], Any]) -> None:
        """The split settlement after a failed combined transaction: the effect first (it gates the room's
        deletion), then the leases; each in its own bounded retry. Both are idempotent (compare-and-set)."""
        if _retry_write(f"settling seat effect {effect_id}", lambda: self.store.settle(effect_id, status, error)):
            # `settle` is False when shutdown or owner death settled it already: closed either way.
            self.effect_id, self.outcome = None, status
        else:
            logger.warning("seat effect %s stays running: its lane settles it at its next claim, shutdown or "
                           "start-up recovery", effect_id)
        _retry_write(f"releasing the leases of seat @{self.handle}", lambda: release(None))


class RunAdmission:
    """`EventLog.create_run` admission (in its transaction): refuses a run of a room under its barrier and,
    for the first run of an Autopilot session, claims the session's `room.autopilot` effect."""

    def __init__(self, store: EffectStore, room_id: str, *, coordinator: bool, locale: Optional[str]) -> None:
        self.store = store
        self.room_id = room_id
        self.coordinator = coordinator
        self.locale = locale
        self.effect_id: Optional[str] = None
        self._orphans = False

    def __call__(self, conn: sqlite3.Connection, run_id: str) -> None:
        if self.coordinator:
            self.effect_id, self._orphans = self.store._claim_lane_locked(
                conn, self.room_id, f"#autopilot:{run_id}", AUTOPILOT, {"run_id": run_id}, self.locale)
        else:
            check_room_barrier_locked(conn, self.room_id, self.locale)

    def committed(self) -> None:
        self.store._after(claimed=self.effect_id is not None, orphans=self._orphans)


class EffectWorker:
    """Replays ownerless non-process-bound effects (C.4 step 4) with one handler per kind.

    A thread runs only while there is something to replay (no idle wakeups): `kick()` starts it, it adopts
    one orphan at a time (`EffectStore.adopt_orphan`), runs its handler (which settles the effect) and exits
    when no orphan is left. `stop()` (C.5 step 4) ends it with a bounded join.
    """

    def __init__(self, store: EffectStore, handlers: Mapping[str, Callable[[Dict[str, Any]], None]]) -> None:
        for kind in handlers:
            if KINDS[kind].process_bound:
                raise ValueError(f"{kind} is process-bound; only non-process-bound effects are replayed")
        self.store = store
        self.handlers = dict(handlers)
        self._lock = threading.Lock()
        self._thread: Optional[threading.Thread] = None
        self._again = False
        self._stopped = threading.Event()

    def kick(self) -> None:
        with self._lock:
            if self._stopped.is_set():
                return
            self._again = True
            if self._thread is not None and self._thread.is_alive():
                return
            self._thread = threading.Thread(target=self._run, daemon=True, name="concile-effects")
            self._thread.start()

    def _run(self) -> None:
        while not self._stopped.is_set():
            with self._lock:
                self._again = False
            try:
                effect = self.store.adopt_orphan(self.handlers)
            except Exception:
                logger.warning("effect worker could not adopt an orphaned effect", exc_info=True)
                effect = None
            if effect is None:
                with self._lock:
                    if not self._again or self._stopped.is_set():
                        self._thread = None
                        return
                continue
            try:
                self.handlers[effect["kind"]](effect)
            except Exception as exc:
                logger.warning("effect worker: replay of %s (%s, room %s) failed; cancelled", effect["effect_id"],
                               effect["kind"], effect["room_id"], exc_info=True)
                try:
                    self.store.abandon(str(effect["effect_id"]), f"replay_failed: {type(exc).__name__}")
                except Exception:
                    logger.warning("effect worker could not cancel %s", effect["effect_id"], exc_info=True)

    def stop(self, timeout: float = 2.0) -> None:
        with self._lock:
            self._stopped.set()
            thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=max(0.0, float(timeout)))
            if thread.is_alive():
                logger.warning("effect worker still busy after %.1f s; its effect is released at shutdown", timeout)
