"""Explicit acceptance of the last job can admit one ordinary, journaled chat run.

The digest binds a displayed choice to one paused conversation. It conveys no access rights.
The write-side check, acceptance, question and run share the admission transaction.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from typing import Any, Dict, List, Optional, Tuple

from concile.dispatch_models import WorkUpdateRequest
from concile.event_log_write import insert_event
from concile.i18n import keyed_error, t
from concile.ledger_common import OPEN_GOAL_STATUSES
from concile.ledger_work import (
    _ROOM, WorkItemError, _as_item, _clean, _get, blocker_counts, complete_review_locked,
)


def _busy(conn: sqlite3.Connection, rid: str) -> bool:
    return bool(conn.execute(
        """SELECT 1 FROM runs WHERE room_id=? AND status='running'
           UNION ALL SELECT 1 FROM effects WHERE room_id=? AND kind='room.autopilot' AND status IN ('pending','running')
           UNION ALL SELECT 1 FROM workflows WHERE room_id=? AND status IN ('running','verifying')
           UNION ALL SELECT 1 FROM pending_interactions WHERE room_id=? AND status='pending'
           UNION ALL SELECT 1 FROM schedules WHERE room_id=? AND status IN ('claimed','dispatching','needs_reconcile')
           UNION ALL SELECT 1 FROM goals WHERE room_id=? AND status IN ("""
        + ",".join("?" for _ in OPEN_GOAL_STATUSES) + ") LIMIT 1",
        (rid, rid, rid, rid, rid, rid, *OPEN_GOAL_STATUSES),
    ).fetchone())


def _pause(conn: sqlite3.Connection, rid: str, item: dict, mode: str) -> Optional[Tuple[list, list]]:
    # A read-only observation of this job may follow the pause. Any intervening user action,
    # different stop or unrecognised event invalidates it. Bound even a corrupted history.
    history = []
    for event in conn.execute(
            """SELECT seq,kind,author_seat,metadata_json,created_at FROM events
               WHERE room_id=? ORDER BY seq DESC LIMIT 64""", (rid,)):
        history.append(event["seq"])
        meta = json.loads(event["metadata_json"])
        if not isinstance(meta, dict):
            return None
        if (str(meta.get("work_check_id", "")).startswith("sch_check_" + item["item_id"] + "_")
                and ((event["kind"] == "question" and event["author_seat"] == "user")
                     or (event["kind"] in ("proposal", "critique") and event["author_seat"] == item["target"]))):
            continue
        if (event["kind"] == "system_note" and event["author_seat"] == "user" and meta.get("autopilot") is True
                and meta.get("work_review") is True and meta.get("work_item_id") == item["item_id"]
                and meta.get("work_revision") == item["revision"] and meta.get("source_seat") == item["target"]):
            continue
        if (event["kind"] != "system_note" or event["author_seat"] != "user"
                or meta.get("autopilot") is not True or meta.get("autopilot_event") != "stop_andon"
                or meta.get("reason_code") != "work_pending" or meta.get("auto_mode") != mode
                or item["created_at"] > event["created_at"]):
            return None
        break
    else:
        return None
    anchor = meta.get("work_question_id")
    question = conn.execute(
        """SELECT seq,event_id,author_seat,target_seats_json,metadata_json FROM events
           WHERE room_id=? AND kind='question' AND seq<? ORDER BY seq DESC LIMIT 1""", (rid, history[-1])
    ).fetchone()
    if (not question or question["author_seat"] != "user"
            or (anchor is not None and question["event_id"] != anchor)):
        return None
    blockers = meta.get("work_blockers")
    if not isinstance(blockers, dict) or not blockers.get("job"):
        return None
    meta = json.loads(question["metadata_json"])
    if not isinstance(meta, dict):
        return None
    if meta.get("mode") != "chat" or any(
            k in meta for k in ("scheduled", "work_check_id", "slash", "goal_id", "workflow_id")):
        return None
    targets = json.loads(question["target_seats_json"])
    if (not isinstance(targets, list) or not targets or not all(isinstance(h, str) for h in targets)
            or len(set(targets)) != len(targets) or item["target"] not in [*targets, "user"]):
        return None
    return targets, [*history, question["seq"]]


def resume_offer(conn: sqlite3.Connection, log: Any, rid: str, item: dict) -> dict:
    """Project an opt-in action only when this review is the sole blocker."""
    if (item["kind"] != "job" or item["state"] != "review" or "completed" not in item["allowed_next"]
            or sum(blocker_counts(conn, rid).values()) != 1):
        return {}
    row = conn.execute(_ROOM, (rid,)).fetchone()
    if not row or row["archived"] or row["auto_mode"] == "off" or _busy(conn, rid):
        return {}
    pause = _pause(conn, rid, item, row["auto_mode"])
    if not pause:
        return {}
    targets, history = pause
    room = log._row_to_room(row)
    if room["auto_mode"] == "off" or not set(targets).issubset(room["active_seats"]):
        return {}
    scope = {k: row[k] for k in row.keys() if k not in ("title", "updated_at", "pinned", "unread", "layout")}
    material = [scope, history, targets, item["item_id"], item["revision"]]
    for cfg in room["seat_configs"]:
        if cfg["handle"] in targets:
            instance = conn.execute("SELECT * FROM provider_instances WHERE instance_id=?", (cfg["instance"],)).fetchone()
            if not instance or not instance["enabled"]:
                return {}
            binding = conn.execute("SELECT worktree_path FROM room_worktree_bindings WHERE room_id=? AND seat_handle=?",
                                   (rid, cfg["handle"])).fetchone()
            material.append([dict(instance), binding[0] if binding else ""])
    token = hashlib.sha256(json.dumps(material, sort_keys=True).encode()).hexdigest()
    return {"resume_digest": token, "resume_targets": targets}


def _verified(conn: sqlite3.Connection, log: Any, rid: str, request: WorkUpdateRequest) -> Tuple[dict, List[str]]:
    row = _get(conn, rid, request.work_item_id)
    if row and row["revision"] == request.work_revision and request.work_state == "completed":
        item = _as_item(row)
        offer = resume_offer(conn, log, rid, item)
        if offer and request.work_resume_digest == offer["resume_digest"]:
            return item, offer["resume_targets"]
    raise keyed_error(WorkItemError, "work.resume_denied")


def prepare_resume(log: Any, rid: str, request: WorkUpdateRequest) -> Tuple[str, List[str]]:
    with log._read() as conn:
        item, targets = _verified(conn, log, rid, request)
    detail = _clean(request.work_detail, 2000) or item["detail"]
    return t("work.resume_prompt", item_id=item["item_id"], revision=item["revision"] + 1,
             detail=json.dumps(detail, ensure_ascii=False)), targets


def accept_resume_locked(conn: sqlite3.Connection, log: Any, spec: Any, round_id: str, base: Optional[str]) -> Dict[str, Any]:
    rid, request = spec.room_id, spec.work_resume
    item, targets = _verified(conn, log, rid, request)
    if targets != [cfg["handle"] for cfg in spec.targets]:
        raise keyed_error(WorkItemError, "work.resume_denied")
    complete_review_locked(conn, rid, item["item_id"], item["revision"], request.work_detail)
    accepted = {"item_id": item["item_id"], "revision": item["revision"] + 1}
    seq, _ = insert_event(conn, room_id=rid, author_seat="user", kind="question", content=spec.route.prompt,
                          created_at=time.time(), round_id=round_id, target_seats=targets,
                          metadata={"mode": "chat", "work_accepted": accepted})
    if base:
        conn.execute("INSERT INTO rewind_bases VALUES (?, ?, ?)", (seq, spec.room["workspace_path"], base))
    return log._row_to_event(conn.execute("SELECT * FROM events WHERE seq=?", (seq,)).fetchone())
