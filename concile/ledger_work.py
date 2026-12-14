"""Transactional, room-scoped coordination independent of provider turns and external processes.

These records never start or terminate a process. Stable origin keys deduplicate creation and
the claim before live forwarding survives a process crash. An unconfirmed send stays pending
for a later context read, never an automatic second interruption.
"""

from __future__ import annotations

import math
import sqlite3
import time
import uuid
from typing import Any, Callable, Dict, List, Optional

from concile.i18n import keyed_error
from concile.redaction import normalize_seat_handle, redact_text, validate_id, validate_lease_key
from concile.work_drafts import annotate_drafts
from concile.work_roles import (
    RESERVED as _RESERVED,
    TERMINAL_WORK_STATES as TERMINAL_WORK_STATES,
    WORK_KINDS,
    WORK_STATES,
    agent_actions,
    human_actions,
)


class WorkItemError(ValueError):
    """Invalid, stale, conflicting or inaccessible room work."""


_SELECT = """
SELECT w.*, CASE WHEN w.kind='job' AND w.state IN ('running','waiting') THEN EXISTS (
           SELECT 1 FROM schedules AS s WHERE s.room_id=w.room_id
           AND s.schedule_id='sch_check_' || w.item_id || '_' || w.revision
           AND s.status NOT IN ('cancelled','completed','expired')
       ) ELSE 0 END AS pending_check, (w.depends_on IS NULL OR parent.state = 'completed') AS ready,
       CASE WHEN w.depends_on IS NULL THEN ''
            WHEN parent.state IN ('failed','cancelled','completed') THEN parent.state
            ELSE COALESCE((
                WITH RECURSIVE chain(item_id, depends_on, state) AS (
                    SELECT parent.item_id, parent.depends_on, parent.state
                    UNION
                    SELECT a.item_id, a.depends_on, a.state FROM work_items a
                    JOIN chain ON a.item_id = chain.depends_on
                    WHERE a.room_id = w.room_id AND chain.state NOT IN ('failed','cancelled','completed')
                ) SELECT state FROM chain WHERE state IN ('failed','cancelled') LIMIT 1
            ), parent.state) END AS dependency_state,
       NOT EXISTS (SELECT 1 FROM work_items AS other
                   WHERE other.resource = w.resource AND other.resource <> ''
                     AND other.state IN ('running', 'waiting') AND other.item_id <> w.item_id) AS available
FROM work_items AS w
LEFT JOIN work_items AS parent ON parent.item_id = w.depends_on AND parent.room_id = w.room_id
"""
# A room deletion barrier must not accept new work while all existing lanes are being drained.
_ROOM = """
SELECT * FROM rooms AS r WHERE r.room_id = ?
 AND NOT EXISTS (SELECT 1 FROM effects WHERE room_id = r.room_id AND kind = 'room.delete'
                 AND status IN ('pending', 'running'))
"""


def _clean(value: str, limit: int, *, required: bool = False) -> str:
    if not isinstance(value, str) or len(value) > limit or "\x00" in value or (required and not value.strip()):
        raise keyed_error(WorkItemError, "ledger.work.invalid")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise keyed_error(WorkItemError, "ledger.work.invalid") from exc
    return redact_text(value.strip())


def _allowed(row: sqlite3.Row) -> List[str]:
    return human_actions(
        row["kind"], row["state"], ready=bool(row["ready"]), broken=row["dependency_state"] in ("failed", "cancelled"),
        available=bool(row["available"]), pending_check=bool(row["pending_check"]),
    )


def _as_item(row: sqlite3.Row) -> Dict[str, Any]:
    item = dict(row)
    del item["ready"], item["available"], item["pending_check"]
    item["forward_claimed"] = bool(item["forward_claimed"])
    item["delivery_only"] = bool(item["delivery_only"])
    item["depends_on"] = item["depends_on"] or ""
    item["allowed_next"] = _allowed(row)
    return item


def _get(conn: sqlite3.Connection, rid: str, iid: str) -> Optional[sqlite3.Row]:
    return conn.execute(_SELECT + "WHERE w.room_id = ? AND w.item_id = ?", (rid, iid)).fetchone()


def _anchor(conn: sqlite3.Connection, rid: str, origin: str, origin_seq: int) -> Optional[int]:
    if type(origin_seq) is not int or not 0 <= origin_seq < 2**63:
        raise keyed_error(WorkItemError, "ledger.work.invalid")
    if origin.startswith("evt_"):
        row = conn.execute("SELECT seq FROM events WHERE room_id = ? AND event_id = ?",
                           (rid, origin.partition(":")[0])).fetchone()
        if row is None or (origin_seq and origin_seq != row[0]):
            raise keyed_error(WorkItemError, "ledger.work.stale")
        return row[0]
    if origin_seq:
        if not conn.execute("SELECT 1 FROM events WHERE room_id = ? AND seq = ?", (rid, origin_seq)).fetchone():
            raise keyed_error(WorkItemError, "ledger.work.stale")
        return origin_seq
    return conn.execute("SELECT max(seq) FROM events WHERE room_id = ?", (rid,)).fetchone()[0]


def _time(value: float) -> float:
    if type(value) not in (int, float) or not 0 < value < 253402300800 or not math.isfinite(value):
        raise keyed_error(WorkItemError, "ledger.work.invalid")
    return float(value)


def _written(conn: sqlite3.Connection, rid: str, iid: str, now: float) -> Dict[str, Any]:
    conn.execute("UPDATE rooms SET updated_at = ? WHERE room_id = ?", (now, rid))
    row = _get(conn, rid, iid)
    assert row is not None
    return _as_item(row)


def _apply_status(conn: sqlite3.Connection, row: sqlite3.Row, state: Optional[str], detail: str) -> float:
    now = time.time()
    conn.execute(
        """UPDATE work_items SET revision = revision + 1, state = ?, detail = ?, forward_claimed = ?, updated_at = ?
           WHERE room_id = ? AND item_id = ? AND revision = ?""",
        (state or row["state"], detail or row["detail"], int(state is None or row["forward_claimed"]), now,
         row["room_id"], row["item_id"], row["revision"]),
    )
    return now


def complete_review_locked(conn: sqlite3.Connection, room_id: str, item_id: str, revision: int, detail: str) -> None:
    """Accept a job review inside the caller's transaction so failed run admission rolls back both."""
    if not conn.in_transaction or type(revision) is not int or revision < 1:
        raise keyed_error(WorkItemError, "ledger.work.invalid")
    room = conn.execute(_ROOM, (room_id,)).fetchone()
    row = _get(conn, room_id, item_id)
    if not room or room["archived"] or not row or row["revision"] != revision:
        raise keyed_error(WorkItemError, "ledger.work.stale")
    if row["kind"] != "job" or row["state"] != "review" or "completed" not in _allowed(row):
        raise keyed_error(WorkItemError, "ledger.work.transition")
    now = _apply_status(conn, row, "completed", _clean(detail, 2000))
    _written(conn, room_id, item_id, now)


def blocker_counts(conn: sqlite3.Connection, room_id: str) -> Dict[str, int]:
    """One definition of blocking work for the coordinator and the UI."""
    rows = conn.execute(
        """SELECT kind, COUNT(*) FROM work_items WHERE room_id = ?
           AND state NOT IN ('draft','completed','cancelled','failed')
           AND NOT (kind='request' AND state='forwarded' AND delivery_only=1)
           GROUP BY kind""",
        (room_id,),
    )
    return {"job": 0, "decision": 0, "request": 0, **dict(rows)}


class LedgerWorkMixin:
    """EventLog methods. Readiness checks and the corresponding write share BEGIN IMMEDIATE."""

    def put_work_item(
        self, room_id: str, *, kind: str, source: str, target: str, summary: str, origin: str,
        reference: str = "", due_at: Optional[float] = None, state: str = "pending",
        depends_on: str = "", resource: str = "", origin_seq: int = 0, require_new: bool = False,
        delivery_only: bool = False, guard: Optional[Callable[[sqlite3.Connection], None]] = None,
    ) -> Dict[str, Any]:
        if not isinstance(kind, str) or kind not in WORK_KINDS or not isinstance(state, str):
            raise keyed_error(WorkItemError, "ledger.work.invalid")
        if (state != "pending" and not (kind == "request" and state == "draft")
                and not (kind == "job" and state in ("waiting", "running", "blocked"))):
            raise keyed_error(WorkItemError, "ledger.work.invalid")
        summary = _clean(summary, 2000, required=True)
        reference = _clean(reference, 512)
        resource = _clean(resource, 128).casefold()
        if due_at is not None:
            due_at = _time(due_at)
        try:
            rid = validate_id(room_id, "room_id")
            origin = validate_lease_key(_clean(origin, 192, required=True), "origin")
            parent = validate_id(depends_on, "depends_on")
            source, target = normalize_seat_handle(source), normalize_seat_handle(target)
        except ValueError as exc:
            raise keyed_error(WorkItemError, "ledger.work.invalid") from exc
        if type(delivery_only) is not bool or (delivery_only and (kind != "request" or source == "user")):
            raise keyed_error(WorkItemError, "ledger.work.invalid")
        if not rid or (kind == "decision" and (target != "user" or not reference)):
            raise keyed_error(WorkItemError, "ledger.work.invalid")
        with self._write() as conn:
            room = conn.execute(_ROOM, (rid,)).fetchone()
            if room is None:
                raise keyed_error(WorkItemError, "ledger.work.stale")
            existing = conn.execute(_SELECT + "WHERE w.room_id=? AND w.origin=? AND w.kind=? AND w.target=?",
                                    (rid, origin, kind, target)).fetchone()
            if existing:
                if require_new:
                    raise keyed_error(WorkItemError, "ledger.work.stale")
                fields = ("source", "summary", "reference", "depends_on", "resource", "due_at", "delivery_only")
                if (source, summary, reference, parent, resource, due_at, delivery_only) != tuple(existing[k] for k in fields):
                    raise keyed_error(WorkItemError, "ledger.work.conflict")
                return _as_item(existing)
            active = set(self._row_to_room(room)["active_seats"]) | {"user"}
            if source not in active or target not in active:
                raise keyed_error(WorkItemError, "ledger.work.seat")
            anchor = _anchor(conn, rid, origin, origin_seq)
            if parent:
                pre = _get(conn, rid, parent)
                if (pre is None or pre["state"] in ("failed", "cancelled")
                        or pre["dependency_state"] in ("failed", "cancelled")
                        or (state in _RESERVED and pre["state"] != "completed")):
                    raise keyed_error(WorkItemError, "ledger.work.dependency")
            if resource and state in _RESERVED and conn.execute(
                "SELECT 1 FROM work_items WHERE resource=? AND state IN ('running', 'waiting')", (resource,)
            ).fetchone():
                raise keyed_error(WorkItemError, "ledger.work.resource")
            now = time.time()
            iid = "wi_" + uuid.uuid4().hex[:16]
            if guard is not None:
                guard(conn)
            conn.execute(
                """INSERT INTO work_items(item_id, room_id, kind, source, target, summary, origin, origin_seq,
                     reference, due_at, state, depends_on, resource, created_at, updated_at, delivery_only)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (iid, rid, kind, source, target, summary, origin, anchor, reference, due_at, state, parent, resource,
                 now, now, int(delivery_only)),
            )
            return _written(conn, rid, iid, now)

    def list_work_items(self, room_id: str, *, limit: int = 100, include_closed: bool = True) -> List[Dict[str, Any]]:
        query = _SELECT + "WHERE w.room_id = ? "
        if not include_closed:
            query += "AND w.state NOT IN ('completed', 'cancelled', 'failed') "
        query += "ORDER BY w.state IN ('completed','cancelled','failed'), w.created_at DESC, w.rowid DESC LIMIT ?"
        with self._read() as conn:
            items = [_as_item(r) for r in conn.execute(query, (room_id, max(1, min(500, int(limit)))))]
            annotate_drafts(conn, room_id, items)
            return items

    def work_blockers(self, room_id: str) -> Dict[str, int]:
        """Count binding work independently of the UI, context window and seat activity.

        An addressed status line asks for delivery. Once forwarded, only an explicit
        assignment or a seat accepting the work keeps it on the critical path.
        """
        with self._read() as conn:
            return blocker_counts(conn, room_id)

    def has_open_obligations(self, room_id: str) -> bool:
        return any(self.work_blockers(room_id).values())

    def list_due_work_items(self, *, now: float, limit: int = 100) -> List[Dict[str, Any]]:
        """Read-only candidates for observation. Recheck each revision and state at claim time."""
        query = _SELECT + """
            JOIN rooms r ON r.room_id = w.room_id
            WHERE r.archived = 0 AND w.kind = 'job' AND w.state IN ('pending', 'waiting') AND w.due_at <= ?
              AND ready AND available AND NOT EXISTS (
                  SELECT 1 FROM effects e WHERE e.room_id = w.room_id AND e.kind = 'room.delete'
                    AND e.status IN ('pending', 'running'))
            ORDER BY w.due_at, w.rowid LIMIT ?"""
        with self._read() as conn:
            return [_as_item(r) for r in conn.execute(query, (_time(now), max(1, min(500, int(limit)))))]

    def get_work_item(self, room_id: str, item_id: str) -> Optional[Dict[str, Any]]:
        with self._read() as conn:
            row = _get(conn, room_id, item_id)
            if row is None:
                return None
            item = _as_item(row)
            annotate_drafts(conn, room_id, [item])
            return item

    def claim_work_forward(self, room_id: str, item_id: str, *, revision: int) -> Dict[str, Any]:
        """Reserve exactly one steering attempt. A crash leaves the outcome unconfirmed."""
        return self._write_work(room_id, item_id, revision, None, "")

    def transition_work_item(
        self, room_id: str, item_id: str, *, revision: int, state: str, detail: str = "", actor_seat: Optional[str] = None,
    ) -> Dict[str, Any]:
        if not isinstance(state, str) or state not in WORK_STATES:
            raise keyed_error(WorkItemError, "ledger.work.invalid")
        return self._write_work(room_id, item_id, revision, state, _clean(detail, 2000), actor_seat)

    def _write_work(
        self, room_id: str, item_id: str, revision: int, state: Optional[str], detail: str,
        actor_seat: Optional[str] = None,
    ) -> Dict[str, Any]:
        if type(revision) is not int or revision < 1:
            raise keyed_error(WorkItemError, "ledger.work.invalid")
        with self._write() as conn:
            row = _get(conn, room_id, item_id)
            room = conn.execute(_ROOM, (room_id,)).fetchone()
            if row is None or room is None or row["revision"] != revision:
                raise keyed_error(WorkItemError, "ledger.work.stale")
            if row["state"] == "draft" and state == "pending":
                draft = _as_item(row)
                annotate_drafts(conn, room_id, [draft])
                if draft.get("draft_seen_seq"):
                    raise keyed_error(WorkItemError, "ledger.work.stale")
            if actor_seat is not None and actor_seat not in self._row_to_room(room)["active_seats"]:
                raise keyed_error(WorkItemError, "ledger.work.seat")
            if actor_seat is None and (state is None or state == "forwarded"):
                if (row["kind"] != "request" or row["state"] != "pending" or not row["ready"]
                        or bool(row["forward_claimed"]) != (state == "forwarded")):
                    raise keyed_error(WorkItemError, "ledger.work.stale")
            elif state not in (_allowed(row) if actor_seat is None else agent_actions(_as_item(row), actor_seat)):
                if not row["ready"]:
                    raise keyed_error(WorkItemError, "ledger.work.dependency")
                if state in _RESERVED and not row["available"]:
                    raise keyed_error(WorkItemError, "ledger.work.resource")
                raise keyed_error(WorkItemError, "ledger.work.transition")
            if (actor_seat is not None and not detail) or (state == row["state"] and (not detail or detail == row["detail"])):
                raise keyed_error(WorkItemError, "ledger.work.evidence")
            if row["kind"] == "decision" and state in {"completed", "failed"} and not detail:
                raise keyed_error(WorkItemError, "ledger.work.reason")
            now = _apply_status(conn, row, state, detail)
            if state in ("failed", "cancelled"):
                # Keep interrupted work visible and invalidate stale actions. Drafts
                # and decisions have no blocked state, so retain their original kind.
                conn.execute(
                    """WITH RECURSIVE descendants(item_id) AS (
                           SELECT item_id FROM work_items WHERE room_id=? AND depends_on=?
                           UNION
                           SELECT w.item_id FROM work_items w JOIN descendants d ON w.depends_on=d.item_id
                           WHERE w.room_id=? AND w.state NOT IN ('failed','cancelled','completed')
                       )
                       UPDATE work_items SET revision=revision+1, updated_at=?,
                           state=CASE WHEN kind='decision' OR state='draft' THEN state ELSE 'blocked' END
                       WHERE item_id IN descendants AND state NOT IN ('failed','cancelled','completed')""",
                    (room_id, item_id, room_id, now),
                )
            return _written(conn, room_id, item_id, now)

    def work_inbox(self, room_id: str, seat: str) -> List[Dict[str, Any]]:
        """Select actionable work before limiting results, independently of the catalog page.

        Rotate each queue by this seat's persisted replies, not by UI reads or new arrivals.
        Always interleave incoming work, decisions and follow-ups. A serializable read does
        not itself acknowledge any item or change the next projection.
        """
        # Empty rooms are common. Avoid preparing a window query and two recursive
        # joins on every seat turn when there has never been a work item.
        with self._read() as conn:
            if not conn.execute("SELECT 1 FROM work_items WHERE room_id=? LIMIT 1", (room_id,)).fetchone():
                return []
        query = """
            WITH eligible AS (
                SELECT w.item_id, w.rowid AS pos,
                    CASE WHEN w.kind = 'decision' THEN 1
                         WHEN w.target = :seat AND w.state = 'pending' THEN 0
                         WHEN w.target = :seat THEN 2 ELSE 3 END AS lane
                FROM work_items w LEFT JOIN work_items p ON p.item_id=w.depends_on AND p.room_id=w.room_id
                WHERE w.room_id=:room AND w.state NOT IN ('draft','completed','cancelled','failed')
                  AND (w.kind='decision' OR w.target=:seat OR w.source=:seat)
                  AND (w.depends_on IS NULL OR p.state='completed')
            ), queue AS (
                SELECT item_id, lane, row_number() OVER (PARTITION BY lane ORDER BY pos)-1 AS idx,
                       count(*) OVER (PARTITION BY lane) AS total FROM eligible
            ), rotating AS (
                SELECT item_id, lane, (idx+total-((SELECT count(*) FROM events WHERE room_id=:room
                    AND author_seat=:seat AND kind IN ('proposal','critique')) % total)) % total AS priority
                FROM queue
            )
        """ + _SELECT + """
            JOIN rotating q ON q.item_id=w.item_id
            WHERE q.priority < 12 ORDER BY q.priority, q.lane
        """
        with self._read() as conn:
            rows = [_as_item(r) for r in conn.execute(query, {"room": room_id, "seat": seat})]
            outcomes = conn.execute(
                _SELECT + """ WHERE w.room_id=? AND w.kind='decision' AND w.source=?
                               AND w.state IN ('completed','cancelled','failed')
                               ORDER BY w.updated_at DESC, w.rowid DESC LIMIT 2""", (room_id, seat))
            rows[2:2] = [_as_item(r) for r in outcomes]
        return rows
