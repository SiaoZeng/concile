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
* **Opened later by such a runtime** (a database migrated on a capable SQLite, then opened by a Python whose SQLite
  lacks FTS5 or `contentless_delete`; `MIN_SQLITE_VERSION` allows 3.35): every events insert, update and delete
  runs an index trigger that runtime cannot execute ("no such module" / "unrecognized option"). On every open
  (`db_schema.migrate_database`) `disable_unloadable_search_index` therefore drops the three triggers in one
  transaction (logged; no data loss, the index is derived). The `events_fts` table itself stays: dropping a virtual
  table needs its module, and SQLite builds in defensive mode forbid editing the schema table. Without its triggers
  nothing reads or writes it, search answers "search unavailable", and the first search on a capable runtime finds
  the incomplete index (`search_index_state` = `partial`), drops it and rebuilds and backfills it.

Self-contained on purpose: `db_schema` imports this module, so it must not import `db_schema`.
"""

from __future__ import annotations

import functools
import sqlite3
import time
from typing import Callable, Iterable, Tuple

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

SEARCH_TRIGGER_NAMES: Tuple[str, ...] = tuple(name for name, _ in SEARCH_TRIGGERS)

_BACKFILL_BATCH = 500


@functools.lru_cache(maxsize=1)
def _probe_fts5() -> bool:
    probe = sqlite3.connect(":memory:")
    try:
        probe.execute(SEARCH_TABLE_DDL)
        return True
    except sqlite3.OperationalError:
        logger.debug("FTS5 probe failed (SQLite %s)", sqlite3.sqlite_version, exc_info=True)
        return False
    finally:
        probe.close()


def fts5_supported() -> bool:
    """Whether this SQLite build can hold the index (FTS5 with `contentless_delete` and the trigram tokenizer).

    Probed once per process (the linked SQLite cannot change), since every database open asks.
    """
    return _probe_fts5()


def search_index_exists(conn: sqlite3.Connection) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
                        (SEARCH_TABLE,)).fetchone() is not None


def _present_search_objects(conn: sqlite3.Connection) -> Tuple[str, ...]:
    names = (SEARCH_TABLE,) + SEARCH_TRIGGER_NAMES
    rows = conn.execute(f"SELECT name FROM sqlite_master WHERE name IN ({', '.join('?' for _ in names)})", names)
    present = {row[0] for row in rows}
    return tuple(name for name in names if name in present)


def search_index_state(conn: sqlite3.Connection) -> str:
    """`complete` (table and all three triggers), `absent` (none of them) or `partial` (anything else, e.g. the
    table left behind by a runtime that could not load it and dropped its triggers)."""
    present = _present_search_objects(conn)
    if not present:
        return "absent"
    return "complete" if len(present) == 1 + len(SEARCH_TRIGGER_NAMES) else "partial"


def drop_search_index(conn: sqlite3.Connection) -> None:
    """Drop the triggers and the index (caller holds a write transaction; needs a runtime that loads FTS5)."""
    for name in SEARCH_TRIGGER_NAMES:
        conn.execute(f"DROP TRIGGER IF EXISTS {name}")
    conn.execute(f"DROP TABLE IF EXISTS {SEARCH_TABLE}")


def disable_unloadable_search_index(connect: Callable[[], sqlite3.Connection]) -> Tuple[str, ...]:
    """On a runtime that cannot load the index, drop its triggers so event writes keep working; the dropped names.

    Does nothing (and opens no connection) on a capable runtime. `connect` returns an autocommit connection to the
    database; the triggers are dropped in one `BEGIN IMMEDIATE` transaction. The index table stays (see the module
    docstring); a capable runtime rebuilds the index on its first search (`search.ensure_search_index`).
    """
    if fts5_supported():
        return ()
    conn = connect()
    try:
        triggers = tuple(name for name in _present_search_objects(conn) if name in SEARCH_TRIGGER_NAMES)
        if not triggers:
            return ()
        conn.execute("BEGIN IMMEDIATE")
        try:
            triggers = tuple(name for name in _present_search_objects(conn) if name in SEARCH_TRIGGER_NAMES)
            for name in triggers:
                conn.execute(f"DROP TRIGGER IF EXISTS {name}")
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
    finally:
        conn.close()
    if triggers:
        logger.warning(
            "SQLite %s cannot load the full-text index %s (needs FTS5 with contentless_delete, SQLite >= 3.43): "
            "dropped its triggers %s so messages, rewinds and deletions keep working; search is unavailable until "
            "Concile runs on a SQLite build with it, which then rebuilds the index.",
            sqlite3.sqlite_version, SEARCH_TABLE, ", ".join(triggers))
    return triggers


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
