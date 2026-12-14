"""Bounded, decision-first work pages and human reconciliation of two observations."""
from __future__ import annotations

import time
from typing import Any, Dict, List

from concile.i18n import keyed_error
from concile.work_drafts import annotate_drafts
from concile.work_resume import resume_offer, review_offer
from concile.work_references import annotate_matches
from concile.ledger_work import TERMINAL_WORK_STATES, WorkItemError, _as_item, _get, _ROOM, _SELECT, blocker_counts

_PAGE_SIZE = 100


def read_panel(log: Any, rid: str, page: int, candidates: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Read counts, rows and draft identities from the same SQLite snapshot."""
    if type(page) is not int or not 0 <= page < 2**53:
        raise keyed_error(WorkItemError, "ledger.work.invalid")
    with log._read() as conn:
        # A single read establishes the empty snapshot and avoids loading any job metadata.
        if not conn.execute("SELECT 1 FROM work_items WHERE room_id=? LIMIT 1", (rid,)).fetchone():
            return {"work_total": 0, "work_open": 0, "work_blockers": {},
                    "work_items": [], "work_drafts": candidates}
        conn.execute("BEGIN")
        try:
            total, opened, stamp = conn.execute(
                """SELECT COUNT(*), COUNT(CASE WHEN state NOT IN ('completed','failed','cancelled') THEN 1 END), MAX(updated_at)
                   FROM work_items WHERE room_id=?""", (rid,)
            ).fetchone()
            if not total:
                return {"work_total": 0, "work_stamp": 0, "work_blockers": {}, "work_open": 0, "work_page": page,
                        "work_items": [], "work_drafts": candidates}
            counts = blocker_counts(conn, rid)
            offer = team = None
            if counts["job"]:
                review, running, waiting = conn.execute(
                    """SELECT COUNT(CASE WHEN w.state='review' AND (w.depends_on IS NULL OR parent.state='completed')
                                         THEN 1 END),
                              COUNT(CASE WHEN w.state='running' THEN 1 END),
                              COUNT(CASE WHEN w.state='waiting' THEN 1 END)
                       FROM work_items w LEFT JOIN work_items parent
                         ON parent.item_id=w.depends_on AND parent.room_id=w.room_id
                       WHERE w.room_id=? AND w.kind='job'""", (rid,)
                ).fetchone()
                if review:
                    counts["review"] = review
                if running or waiting:
                    counts.update(observing=running + waiting, running=running, waiting=waiting)
            # A receipt may be on any page. Resolve identities once for this snapshot,
            # without fetching the bodies of unrelated work items.
            recorded = [dict(row, allowed_next=[]) for row in conn.execute(
                """SELECT item_id, source, target, state, origin, origin_seq FROM work_items
                   WHERE room_id=? AND state='draft' AND origin_seq IS NOT NULL""", (rid,)
            )]
            annotate_drafts(conn, rid, recorded)
            seen = {d["item_id"]: d["draft_seen_seq"] for d in recorded if "draft_seen_seq" in d}
            opened -= len(seen)
            rows = conn.execute(_SELECT + """WHERE w.room_id=?
                ORDER BY w.state IN ('completed','failed','cancelled'), w.state='draft',
                         w.kind!='decision', w.kind!='job', w.state!='review', w.created_at DESC, w.rowid DESC
                LIMIT ? OFFSET ?""", (rid, _PAGE_SIZE, _PAGE_SIZE * page)).fetchall()
            items = [_as_item(row) for row in rows]
            for item in items:
                if item["item_id"] in seen:
                    item.update(draft_seen_seq=seen[item["item_id"]], allowed_next=[])
            if not page and counts.get("observing"):
                candidate = review_offer(conn, log, rid)
                if candidate and set(candidate["items"]).issubset(i["item_id"] for i in items):
                    offer = candidate
                    continuation = review_offer(conn, log, rid, team=True)
                    if continuation and set(continuation["items"]).issubset(i["item_id"] for i in items):
                        team = continuation
            if counts["job"] > 1:
                annotate_matches(conn, rid, items)
            elif counts.get("review") and not counts["decision"] and not counts["request"]:
                for item in items:
                    if item["kind"] == "job" and item["state"] == "review":
                        item.update(resume_offer(conn, log, rid, item))
                        break
            drafts = [d for d in candidates if not conn.execute(
                "SELECT 1 FROM work_items WHERE room_id=? AND origin=?", (rid, d["draft_id"])
            ).fetchone()]
        finally:
            conn.rollback()
    return {"work_team": team, "work_review": offer, "work_blockers": counts, "work_total": total, "work_stamp": stamp, "work_open": opened,
            "work_items": items, "work_drafts": drafts}


def reconcile_job(log: Any, rid: str, duplicate: str, revision: int, canonical: str, other_revision: int) -> None:
    """A human has identified the same external attempt. Never decide this from a PID or summary."""
    with log._write() as conn:
        if duplicate == canonical or not conn.execute(_ROOM, (rid,)).fetchone():
            raise keyed_error(WorkItemError, "ledger.work.invalid")
        for iid, rev in ((duplicate, revision), (canonical, other_revision)):
            row = _get(conn, rid, iid)
            if (row is None or row["kind"] != "job" or row["state"] in TERMINAL_WORK_STATES
                    or row["revision"] != rev or type(rev) is not int):
                raise keyed_error(WorkItemError, "ledger.work.stale")
        # Keep reservations and dependent work intact. A canonical observation cannot become a chain.
        if conn.execute("""SELECT 1 FROM work_items WHERE room_id=? AND
                (depends_on=? OR duplicate_of=? OR (item_id=? AND (resource<>'' OR depends_on IS NOT NULL)))""",
                (rid, duplicate, duplicate, duplicate)).fetchone():
            raise keyed_error(WorkItemError, "ledger.work.dependency")
        if conn.execute("""SELECT 1 FROM schedules WHERE room_id=? AND instr(schedule_id, 'sch_check_' || ? || '_')=1
                           AND status IN ('claimed','dispatching','needs_reconcile')""", (rid, duplicate)).fetchone():
            raise keyed_error(WorkItemError, "ledger.work.stale")
        now = time.time()
        conn.execute("""UPDATE work_items SET state='cancelled', duplicate_of=?, revision=revision+1, updated_at=?
                        WHERE room_id=? AND item_id=?""", (canonical, now, rid, duplicate))
        conn.execute("UPDATE rooms SET updated_at=? WHERE room_id=?", (now, rid))
