"""Bounded transcript evidence. Feedback never dispatches a seat or grants write authority."""

from __future__ import annotations

import json
from typing import Any, Mapping, Sequence

from concile.i18n import keyed_error, t
from concile.ledger_work import WorkItemError
from concile.log import get_logger

logger = get_logger(__name__)

# Never echo a submitted ID, state, note, exception text or arbitrary metadata into a prompt.
_REASONS = frozenset({
    "work.job_human_only", "work.wrong_actor", "ledger.work.evidence", "ledger.work.transition",
    "ledger.work.stale", "ledger.work.invalid", "ledger.work.dependency", "ledger.work.resource",
    "ledger.work.conflict", "ledger.work.seat",
})


def _explain(locale: str, seat: str, seq: int, reasons: Sequence[str]) -> str:
    return t("work.rejected", locale, seat=seat, seq=seq, reason=" ".join(t(key, locale) for key in reasons))


def _note(log: Any, rid: str, source: str, event: Mapping[str, Any], content: str, **fields: Any) -> None:
    def guard(conn: Any) -> None:
        # A rewind must not attach a receipt to a different room, author or source event.
        if not conn.execute(
            """SELECT 1 FROM events WHERE room_id=? AND seq=? AND event_id=?
               AND author_seat=? AND kind IN ('proposal','critique')""",
            (rid, event["seq"], event["event_id"], source),
        ).fetchone():
            raise keyed_error(WorkItemError, "ledger.work.stale")
        if fields.get("work_review") and not conn.execute(
            """SELECT 1 FROM work_items WHERE room_id=? AND item_id=? AND revision=?
               AND kind='job' AND state='review' AND target=?""",
            (rid, fields["work_item_id"], fields["work_revision"], source),
        ).fetchone():
            raise keyed_error(WorkItemError, "ledger.work.stale")

    try:
        log.append_event(rid, kind="system_note", author_seat="user", target_seats=[source],
                         round_id=event.get("round_id", ""), content=content, guard=guard,
                         metadata=dict(autopilot=True, source_seat=source, source_event_id=event["event_id"], **fields))
    except WorkItemError:
        logger.info("Work feedback source is no longer current", exc_info=True)


def record_review(log: Any, rid: str, source: str, event: Mapping[str, Any], item: Mapping[str, Any]) -> None:
    iid, revision = item["item_id"], item["revision"]
    text = t("work.review_recorded", log.get_locale(), seat=source, item_id=iid, revision=revision)
    _note(log, rid, source, event, text, work_review=True, work_item_id=iid, work_revision=revision)


def record_rejections(log: Any, rid: str, source: str, event: Mapping[str, Any], reasons: Sequence[str]) -> None:
    # One status note per rejected batch. Repeat a reason only once, even for a long report block.
    keys = list(dict.fromkeys(k if k in _REASONS else "ledger.work.invalid" for k in reasons))
    text = _explain(log.get_locale(), source, event["seq"], keys)
    _note(log, rid, source, event, text, work_rejections=keys)


def pending_feedback(log: Any, rid: str, seat: str) -> tuple[int, str]:
    """Look back to the last normal seat reply. Side conversations and checks never consume feedback."""
    with log._read() as conn:
        # Stop at the last ordinary reply. The (room_id, seq) index keeps the usual path local,
        # even when the room has accumulated a long history of old failures.
        rows = conn.execute(
            """SELECT seq, event_id, metadata_json FROM events WHERE room_id=? AND author_seat=?
               AND kind IN ('proposal','critique') ORDER BY seq DESC""", (rid, seat),
        )
        for anchor in rows:
            meta = json.loads(anchor["metadata_json"])
            if not any(meta.get(k) for k in ("work_feedback_pending", "slash", "workflow_id", "work_check_id",
                                             "btw_fork", "btw_sidecar", "incomplete")):
                break
        else:
            return 0, ""
        rows.close()
        note = conn.execute(
            """SELECT seq, metadata_json FROM events WHERE room_id=? AND seq>? AND kind='system_note'
               AND author_seat='user' AND target_seats_json=? AND instr(metadata_json, '"work_rejections"')>0
               ORDER BY seq DESC LIMIT 1""",
            (rid, anchor["seq"], json.dumps([seat])),
        ).fetchone()
    if not note:
        return 0, ""
    # Forks retain note text but assign fresh event IDs. Never carry feedback over to a new scope.
    meta = json.loads(note["metadata_json"])
    keys = meta.get("work_rejections")
    if (meta.get("source_event_id") != anchor["event_id"] or meta.get("source_seat") != seat
            or meta.get("autopilot") is not True or not isinstance(keys, list)
            or not 1 <= len(keys) <= len(_REASONS)
            or not all(isinstance(k, str) and k in _REASONS for k in keys)):
        return 0, ""
    return note["seq"], _explain(log.get_locale(), seat, anchor["seq"], keys)
