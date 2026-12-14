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
from typing import Any, Dict, List, Optional

from concile.i18n import keyed_error
from concile.redaction import normalize_seat_handle, redact_text, validate_id, validate_lease_key


class WorkItemError(ValueError):
    """Invalid, stale, conflicting or inaccessible room work."""


WORK_KINDS = frozenset({"request", "job", "decision"})
TERMINAL_WORK_STATES = frozenset({"completed", "cancelled", "failed"})
WORK_STATES = TERMINAL_WORK_STATES | {"draft", "pending", "forwarded", "acknowledged", "running", "waiting", "review", "blocked"}
_RESERVED = frozenset({"running", "waiting"})

# Public transitions are returned with each item. Forwarding has its own private admission.
_REQUEST = {
    "draft": {"pending"},
    "pending": {"acknowledged", "running", "review", "completed", "blocked"},
    "forwarded": {"acknowledged", "running", "review", "completed", "blocked"},
    "acknowledged": {"running", "review", "completed", "blocked"},
    "running": {"waiting", "review", "completed", "blocked"},
    "waiting": {"running", "review", "completed", "blocked"},
    "review": {"running", "completed", "blocked"},
    "blocked": {"pending", "running"},
}
_JOB = {
    "pending": {"running", "waiting", "review", "blocked"},
    "running": {"waiting", "review", "blocked"},
    "waiting": {"running", "review", "blocked"},
    "review": {"running", "completed", "blocked"},
    "blocked": {"pending", "running"},
}
_NEXT = {"request": _REQUEST, "job": _JOB, "decision": {"pending": {"completed"}}}

_SELECT = """
SELECT w.*, (w.depends_on IS NULL OR parent.state = 'completed') AS ready,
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
    state = row["state"]
    if state in TERMINAL_WORK_STATES:
        return []
    targets = _NEXT[row["kind"]][state] | {"cancelled", "failed"}
    if not row["ready"]:
        targets &= {"pending", "blocked", "cancelled", "failed"}
    if not row["available"]:
        targets -= _RESERVED
    return sorted(targets)


def _as_item(row: sqlite3.Row) -> Dict[str, Any]:
    item = dict(row)
    del item["ready"], item["available"]
    item["forward_claimed"] = bool(item["forward_claimed"])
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


class LedgerWorkMixin:
    """EventLog methods. Readiness checks and the corresponding write share BEGIN IMMEDIATE."""

    def put_work_item(
        self, room_id: str, *, kind: str, source: str, target: str, summary: str, origin: str,
        reference: str = "", due_at: Optional[float] = None, state: str = "pending",
        depends_on: str = "", resource: str = "", origin_seq: int = 0, require_new: bool = False,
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
                if ((source, summary, reference, parent, resource, due_at) !=
                        tuple(existing[k] for k in ("source", "summary", "reference", "depends_on", "resource", "due_at"))):
                    raise keyed_error(WorkItemError, "ledger.work.conflict")
                return _as_item(existing)
            active = set(self._row_to_room(room)["active_seats"]) | {"user"}
            if source not in active or target not in active:
                raise keyed_error(WorkItemError, "ledger.work.seat")
            anchor = _anchor(conn, rid, origin, origin_seq)
            if parent:
                pre = _get(conn, rid, parent)
                if pre is None or (state in _RESERVED and pre["state"] != "completed"):
                    raise keyed_error(WorkItemError, "ledger.work.dependency")
            if resource and state in _RESERVED and conn.execute(
                "SELECT 1 FROM work_items WHERE resource=? AND state IN ('running', 'waiting')", (resource,)
            ).fetchone():
                raise keyed_error(WorkItemError, "ledger.work.resource")
            now = time.time()
            iid = "wi_" + uuid.uuid4().hex[:16]
            conn.execute(
                """INSERT INTO work_items(item_id, room_id, kind, source, target, summary, origin, origin_seq,
                     reference, due_at, state, depends_on, resource, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (iid, rid, kind, source, target, summary, origin, anchor, reference, due_at, state, parent, resource, now, now),
            )
            return _written(conn, rid, iid, now)

    def list_work_items(self, room_id: str, *, limit: int = 100, include_closed: bool = True) -> List[Dict[str, Any]]:
        query = _SELECT + "WHERE w.room_id = ? "
        if not include_closed:
            query += "AND w.state NOT IN ('completed', 'cancelled', 'failed') "
        query += "ORDER BY w.state IN ('completed','cancelled','failed'), w.created_at DESC, w.rowid DESC LIMIT ?"
        with self._read() as conn:
            return [_as_item(r) for r in conn.execute(query, (room_id, max(1, min(500, int(limit)))))]

    def has_open_obligations(self, room_id: str) -> bool:
        """Never infer completion from a bounded UI or prompt window."""
        with self._read() as conn:
            return bool(conn.execute(
                """SELECT EXISTS (SELECT 1 FROM work_items WHERE room_id = ?
                   AND kind IN ('job','decision') AND state NOT IN ('completed','cancelled','failed'))""",
                (room_id,),
            ).fetchone()[0])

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
            return _as_item(row) if row is not None else None

    def claim_work_forward(self, room_id: str, item_id: str, *, revision: int) -> Dict[str, Any]:
        """Reserve exactly one steering attempt. A crash leaves the outcome unconfirmed."""
        return self._write_work(room_id, item_id, revision, None, "")

    def transition_work_item(
        self, room_id: str, item_id: str, *, revision: int, state: str, detail: str = "",
    ) -> Dict[str, Any]:
        if not isinstance(state, str) or state not in WORK_STATES:
            raise keyed_error(WorkItemError, "ledger.work.invalid")
        return self._write_work(room_id, item_id, revision, state, _clean(detail, 2000))

    def _write_work(
        self, room_id: str, item_id: str, revision: int, state: Optional[str], detail: str,
    ) -> Dict[str, Any]:
        if type(revision) is not int or revision < 1:
            raise keyed_error(WorkItemError, "ledger.work.invalid")
        with self._write() as conn:
            row = _get(conn, room_id, item_id)
            room = conn.execute(_ROOM, (room_id,)).fetchone()
            if row is None or room is None or row["revision"] != revision:
                raise keyed_error(WorkItemError, "ledger.work.stale")
            if state is None or state == "forwarded":
                if (row["kind"] != "request" or row["state"] != "pending" or not row["ready"]
                        or bool(row["forward_claimed"]) != (state == "forwarded")):
                    raise keyed_error(WorkItemError, "ledger.work.stale")
            elif state not in _allowed(row):
                if not row["ready"]:
                    raise keyed_error(WorkItemError, "ledger.work.dependency")
                if state in _RESERVED and not row["available"]:
                    raise keyed_error(WorkItemError, "ledger.work.resource")
                raise keyed_error(WorkItemError, "ledger.work.transition")
            if row["kind"] == "decision" and state in {"completed", "failed"} and not detail:
                raise keyed_error(WorkItemError, "ledger.work.reason")
            now = time.time()
            conn.execute(
                """UPDATE work_items SET revision = revision + 1, state = ?, detail = ?, forward_claimed = ?, updated_at = ?
                   WHERE room_id = ? AND item_id = ? AND revision = ?""",
                (state or row["state"], detail or row["detail"], int(state is None or row["forward_claimed"]), now,
                 room_id, item_id, revision),
            )
            return _written(conn, room_id, item_id, now)
