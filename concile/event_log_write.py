"""The single writer of `events` rows: every stored event text and metadata passes `redact_text`/`redact_nested`.

Why one function: the full-text index (`events_fts`, migration 007) is filled by triggers from `events.content` as
stored, and copies of events (room forks) carry their source text on. A writer that skipped redaction would store
and index a raw secret; a copy path that wrote rows verbatim would re-index a legacy row written before a
redaction rule existed. `insert_event` is therefore the only place that issues `INSERT INTO events`
(`tests/test_concile_event_write.py` enforces this over the code base), and it redacts unconditionally, so a copy
of a legacy row is stored redacted while the source row stays untouched.

Stored history is rewritten in exactly one place, `reredact_event_rows`, and only by the explicit, user-triggered
maintenance command `concile_server.py --maintenance --reredact-events` (`db_maintenance.maintenance`): it applies
today's redaction to rows stored before a rule existed. No write path updates `events` in place as a side effect.

Self-contained on purpose: `db_schema` and migration 003 import this module, so it must not import `db_schema`.
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from concile.redaction import redact_nested, redact_text, truncate_text

MAX_EVENT_CHARS = 160_000
_REREDACT_BATCH = 500

_INSERT_EVENT = (
    "INSERT INTO events (event_id, room_id, round_id, author_seat, kind, target_seats_json, content, "
    "metadata_json, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)"
)


def clean_event_content(content: Any, kind: str = "") -> str:
    """Keep actual conversation sources intact. Bound generated notes and checkpoints."""
    clean = redact_text(str(content if content is not None else ""))
    return clean if kind in ("question", "proposal", "critique") else truncate_text(clean, MAX_EVENT_CHARS)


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
        clean_event_content(content, kind),
        json.dumps(redact_nested(dict(metadata or {})), ensure_ascii=False),
        created_at,
    ))
    return int(cur.lastrowid), eid


def reredact_event_rows(conn: sqlite3.Connection) -> Dict[str, int]:
    """Apply today's redaction to every stored event row inside the caller's write transaction; returns counts.

    The only in-place rewrite of `events`, reached only from the opt-in maintenance command (`--maintenance
    --reredact-events`): a row written before a redaction rule existed gets the storage form `insert_event` would
    write today. Content becomes `clean_event_content(content)` and is updated only where that differs (the
    `events_fts` update trigger then re-indexes it); metadata becomes `redact_nested` of the stored JSON, serialized
    like `insert_event` does, and is updated only where redaction changes the value (a merely different JSON
    spelling is kept). Idempotent. Row contents never leave this function, not even in errors or logs.
    Raises `sqlite3.DataError` for stored metadata that is not JSON (the caller's transaction then rolls back).
    """
    scanned = 0
    content_updates: List[Tuple[str, int]] = []
    metadata_updates: List[Tuple[str, int]] = []
    cursor = conn.execute("SELECT seq, content, metadata_json, kind FROM events ORDER BY seq")
    while True:
        batch = cursor.fetchmany(_REREDACT_BATCH)
        if not batch:
            break
        for seq, content, metadata_json, kind in batch:
            scanned += 1
            cleaned = clean_event_content(content, kind)
            if cleaned != content:
                content_updates.append((cleaned, int(seq)))
            try:
                metadata = json.loads(metadata_json or "{}")
            except ValueError as exc:
                raise sqlite3.DataError(f"events row seq {int(seq)}: metadata_json is not valid JSON") from exc
            redacted = redact_nested(metadata)
            # Compared as JSON text (NaN, 1 vs true), so a value redaction leaves alone is never rewritten.
            if json.dumps(redacted) != json.dumps(metadata):
                metadata_updates.append((json.dumps(redacted, ensure_ascii=False), int(seq)))  # as `insert_event`
    # Updates run after the scan, so the open cursor never sees rows it already changed.
    conn.executemany("UPDATE events SET content = ? WHERE seq = ?", content_updates)
    conn.executemany("UPDATE events SET metadata_json = ? WHERE seq = ?", metadata_updates)
    return {"rows_scanned": scanned, "content_changed": len(content_updates),
            "metadata_changed": len(metadata_updates)}
