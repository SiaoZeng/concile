"""Read-only archive of records saved by earlier versions of Concile."""
from __future__ import annotations

import json
import sqlite3
from typing import Any, Dict

from concile.i18n import keyed_error
from concile.ledger_work import WorkItemError
from concile.redaction import redact_nested

# Leave space for the MCP envelope under the 1 MiB host limit. JSON fragments can
# double in size when their quotes and backslashes are escaped in the envelope.
_PAGE_BYTES = 900 * 1024
_CHUNK_SIZE = _PAGE_BYTES // 2


def _summary(conn: sqlite3.Connection, rid: str) -> Dict[str, Any]:
    total, updated = conn.execute(
        "SELECT COUNT(*), MAX(updated_at) FROM work_items WHERE room_id=?", (rid,)
    ).fetchone()
    return {"work_total": total, "work_stamp": updated or 0}


def archive_summary(log: Any, rid: str) -> Dict[str, Any]:
    """Normal chat polls need only know whether the room has an archive."""
    with log._read() as conn:
        return _summary(conn, rid)


def read_archive(log: Any, rid: str, offset: int, chunk: int) -> Dict[str, Any]:
    """Load complete records newest first. Advance the offset by the number of records received."""
    if any(type(n) is not int or not 0 <= n < 2**53 for n in (offset, chunk)):
        raise keyed_error(WorkItemError, "ledger.work.invalid")
    items = []
    size = 0
    with log._read() as conn:
        conn.execute("BEGIN")
        try:
            page = {"room_id": rid, "work_page": offset, "work_items": items, **_summary(conn, rid)}
            rows = conn.execute(
                """SELECT item_id,room_id,kind,source,target,summary,reference,due_at,state,detail,revision,
                          created_at,updated_at,origin_seq,duplicate_of,depends_on,resource
                   FROM work_items WHERE room_id=? ORDER BY created_at DESC,rowid DESC LIMIT 100 OFFSET ?""",
                (rid, offset),
            )
            for row in rows:
                item = redact_nested(dict(row))
                raw = json.dumps(item, ensure_ascii=True)
                if size + len(raw) + 2 > _PAGE_BYTES:
                    if items:
                        break
                    count = (len(raw) + _CHUNK_SIZE - 1) // _CHUNK_SIZE
                    if chunk >= count:
                        raise keyed_error(WorkItemError, "ledger.work.invalid")
                    start = chunk * _CHUNK_SIZE
                    return dict(page, work_chunk=chunk, work_chunk_count=count,
                                work_json_chunk=raw[start:start + _CHUNK_SIZE])
                items.append(item)
                size += len(raw) + 2
            if chunk:
                raise keyed_error(WorkItemError, "ledger.work.invalid")
            return page
        finally:
            conn.rollback()
