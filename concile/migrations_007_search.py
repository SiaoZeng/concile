"""Migration 007 (plan task 5A, Anhang B): the full-text index `events_fts` over `events`.

Design:

* **Contentless FTS5 table** (`content=''`, `contentless_delete=1`): the index stores tokens only, never a second
  copy of the event text. Search snippets are built from `events.content` at query time (`concile/search.py`).
* **Columns:** `content` (message text), `author_seat` (the author's seat handle) and `kind` (event kind);
  rowid = `events.seq`.
* **Tokenizer `trigram`** (case-insensitive substring matching): it finds words inside compounds ("Migration" in
  "Migrationen") and Chinese text, which the word tokenizer `unicode61` cannot split. Terms shorter than three
  characters cannot use a trigram index; `concile/search.py` matches them with a scan filter.
* **Redacted text only:** every event row is written by `event_log_write.insert_event`, which redacts it (room
  import redacts through `room_io`'s field kinds), and the triggers index exactly that column. The backfill
  indexes `redact_text(content)` of existing rows, so a secret in a row written before migration 007 is not
  findable by its raw value either. The guarantee covers text under the redaction rules in force when a row was
  stored or backfilled: a rule added later leaves older rows (and their index entries, and the scan filter
  `concile/search.py` uses for one- and two-character terms) unredacted until the operator runs
  `concile_server.py --maintenance --reredact-events`, whose `UPDATE` re-indexes every rewritten row through
  `events_fts_au`. Snippets are re-redacted with today's rules either way.
* **Triggers** keep the index O(event): one index insert per event insert, one index delete per event delete
  (room deletion cascades from `rooms` to `events`, rewind deletes the rewound events), delete + insert when an
  indexed column changes.
* **Without FTS5** (or with SQLite < 3.43, which lacks `contentless_delete`) the migration logs a warning, creates
  nothing and still completes; `concile/search.py` reports "search unavailable" and creates the index
  (`ensure_search_index`) the first time search runs on a SQLite build that has it.

Self-contained on purpose: `db_schema` imports this module, so it must not import `db_schema`.
"""

from __future__ import annotations

import sqlite3
import time
from typing import Iterable, Tuple

from concile.log import get_logger
from concile.redaction import redact_text

logger = get_logger(__name__)

SEARCH_TABLE = "events_fts"

SEARCH_TABLE_DDL = (
    "CREATE VIRTUAL TABLE events_fts USING fts5("
    "content, author_seat, kind, content='', contentless_delete=1, tokenize='trigram')"
)

SEARCH_TRIGGERS: Tuple[Tuple[str, str], ...] = (
    ("events_fts_ai", """CREATE TRIGGER events_fts_ai AFTER INSERT ON events BEGIN
    INSERT INTO events_fts(rowid, content, author_seat, kind) VALUES (new.seq, new.content, new.author_seat, new.kind);
END"""),
    ("events_fts_ad", """CREATE TRIGGER events_fts_ad AFTER DELETE ON events BEGIN
    DELETE FROM events_fts WHERE rowid = old.seq;
END"""),
    ("events_fts_au", """CREATE TRIGGER events_fts_au AFTER UPDATE OF seq, content, author_seat, kind ON events BEGIN
    DELETE FROM events_fts WHERE rowid = old.seq;
    INSERT INTO events_fts(rowid, content, author_seat, kind) VALUES (new.seq, new.content, new.author_seat, new.kind);
END"""),
)

_BACKFILL_BATCH = 500


def fts5_supported() -> bool:
    """Whether this SQLite build can hold the index (FTS5 with `contentless_delete` and the trigram tokenizer)."""
    probe = sqlite3.connect(":memory:")
    try:
        probe.execute(SEARCH_TABLE_DDL)
        return True
    except sqlite3.OperationalError:
        logger.debug("FTS5 probe failed (SQLite %s)", sqlite3.sqlite_version, exc_info=True)
        return False
    finally:
        probe.close()


def search_index_exists(conn: sqlite3.Connection) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
                        (SEARCH_TABLE,)).fetchone() is not None


def _backfill_rows(conn: sqlite3.Connection) -> Iterable[Tuple[int, str, str, str]]:
    # A separate cursor: the inserts into `events_fts` do not disturb this scan of `events`.
    cursor = conn.execute("SELECT seq, content, author_seat, kind FROM events ORDER BY seq")
    while True:
        batch = cursor.fetchmany(_BACKFILL_BATCH)
        if not batch:
            return
        for seq, content, author, kind in batch:
            yield int(seq), redact_text(str(content or "")), str(author or ""), str(kind or "")


def create_search_index(conn: sqlite3.Connection) -> int:
    """Create `events_fts` and its triggers and index every existing event (caller holds a write transaction).

    Returns the number of indexed events. Raises `sqlite3.OperationalError` without FTS5 support.
    """
    conn.execute(SEARCH_TABLE_DDL)
    for _name, ddl in SEARCH_TRIGGERS:
        conn.execute(ddl)
    before = conn.total_changes
    conn.executemany("INSERT INTO events_fts(rowid, content, author_seat, kind) VALUES (?, ?, ?, ?)",
                     _backfill_rows(conn))
    return conn.total_changes - before


def migrate_007_search(conn: sqlite3.Connection) -> None:
    """Create and backfill the search index, or skip it (logged) when this SQLite build has no FTS5."""
    started = time.monotonic()
    if search_index_exists(conn):
        logger.info("Migration 007: %s already exists; kept.", SEARCH_TABLE)
        return
    if not fts5_supported():
        logger.warning(
            "Migration 007: SQLite %s has no FTS5 with contentless_delete (needs >= 3.43); full-text search is "
            "unavailable until Concile runs on a SQLite build with it, which then creates the index.",
            sqlite3.sqlite_version)
        return
    indexed = create_search_index(conn)
    logger.info("Migration 007: %s created, %d events indexed (%.0f ms).", SEARCH_TABLE, indexed,
                (time.monotonic() - started) * 1000.0)
