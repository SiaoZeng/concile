"""The single writer of `events` rows: every stored event text and metadata passes `redact_text`/`redact_nested`.

Why one function: the full-text index (`events_fts`, migration 007) is filled by triggers from `events.content` as
stored, and copies of events (room forks) carry their source text on. A writer that skipped redaction would store
and index a raw secret; a copy path that wrote rows verbatim would re-index a legacy row written before a
redaction rule existed. `insert_event` is therefore the only place that issues `INSERT INTO events`
(`tests/test_concile_event_write.py` enforces this over the code base), and it redacts unconditionally, so a copy
of a legacy row is stored redacted while the source row stays untouched.

No path updates `events.content` in place; rewriting stored history is an explicit user decision, not a side
effect of a write.

Self-contained on purpose: `db_schema` and migration 003 import this module, so it must not import `db_schema`.
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from typing import Any, Mapping, Optional, Sequence, Tuple

from concile.redaction import redact_nested, redact_text, truncate_text

MAX_EVENT_CHARS = 160_000

_INSERT_EVENT = (
    "INSERT INTO events (event_id, room_id, round_id, author_seat, kind, target_seats_json, content, "
    "metadata_json, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)"
)


def clean_event_content(content: Any) -> str:
    """The stored form of an event text: redacted, then capped at `MAX_EVENT_CHARS` (idempotent)."""
    return truncate_text(redact_text(str(content if content is not None else "")), MAX_EVENT_CHARS)


def new_event_id() -> str:
    return f"evt_{uuid.uuid4().hex[:10]}"


def insert_event(
    conn: sqlite3.Connection,
    *,
    room_id: str,
    author_seat: str,
    kind: str,
    content: Any,
    created_at: float,
    round_id: str = "",
    target_seats: Sequence[str] = (),
    metadata: Optional[Mapping[str, Any]] = None,
    event_id: Optional[str] = None,
) -> Tuple[int, str]:
    """Insert one event row inside the caller's write transaction; returns `(seq, event_id)`.

    Content and metadata are redacted here whatever the caller already did, so no caller (new event, checkpoint,
    room fork, migration notice) can store or index unredacted text. Validation of room, kind and author is the
    caller's job; this function owns the storage form only.
    """
    eid = event_id or new_event_id()
    cur = conn.execute(_INSERT_EVENT, (
        eid,
        room_id,
        round_id or "",
        author_seat,
        kind,
        json.dumps(list(target_seats)),
        clean_event_content(content),
        json.dumps(redact_nested(dict(metadata or {})), ensure_ascii=False),
        created_at,
    ))
    return int(cur.lastrowid), eid
