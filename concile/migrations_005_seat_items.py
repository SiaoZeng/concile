"""Migration 005 (plan task 4A, Anhang B.4): the `seat_items` table; seat items move out of `runs`.

Before, every seat update re-serialized the whole `runs.seat_states_json` (all seats including their
streamed `partial_text`, `partial_thinking` and `activity`). From 005 on that JSON keeps only each
seat's small status part, and the streamed items live in `seat_items` (one row per run, seat and kind;
`concile/turns/seat_items.py` describes the model).

The migration converts every existing run, so there is exactly one read path afterwards: each seat
state is split with `seat_items.split_seat_state`, the non-empty items (and the partial checkpoint
pointer `partial_event_id`/`checkpoint_seq`, stored on the `text` item) are inserted and the status part
is written back. Values are moved verbatim (they were redacted when first stored); nothing is deleted:
composing a migrated run gives back its former seat states. Runs still `running` at upgrade (their
owner is gone: the migration holds the data directory's owner lock) are converted like the others;
`EventLog` start-up recovery (`reap_orphaned_runs`) then interrupts them and persists their partial
checkpoints from `seat_items`, exactly like a crash recovery on the current schema. A `seat_states_json`
that is not a JSON object is left untouched (logged); such a run reads as before.

Self-contained on purpose: `db_schema` imports this module, so it must not import `db_schema`.
"""

from __future__ import annotations

import json
import sqlite3
import time
from typing import Any, Iterator, Tuple

from concile.log import get_logger
from concile.turns.seat_items import split_seat_states, upsert_items

logger = get_logger(__name__)

_PAGE = 200

SEAT_ITEMS_DDL = """CREATE TABLE seat_items (
    run_id TEXT NOT NULL REFERENCES runs(run_id) ON DELETE CASCADE,
    seat_handle TEXT NOT NULL,
    kind TEXT NOT NULL CHECK(kind IN ('text', 'reasoning', 'activity')),
    content TEXT NOT NULL DEFAULT '',
    partial_event_id TEXT NOT NULL DEFAULT '',
    checkpoint_seq INTEGER NOT NULL DEFAULT 0 CHECK(checkpoint_seq >= 0),
    snapshot_seq INTEGER NOT NULL DEFAULT 0 CHECK(snapshot_seq >= 0),
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    PRIMARY KEY (run_id, seat_handle, kind),
    CHECK(kind = 'text' OR (partial_event_id = '' AND checkpoint_seq = 0))
)"""


def _shape(conn: sqlite3.Connection) -> Tuple[Tuple[Any, ...], ...]:
    columns = tuple(tuple(row) for row in conn.execute('PRAGMA table_info("seat_items")'))
    keys = tuple(tuple(row) for row in conn.execute('PRAGMA foreign_key_list("seat_items")'))
    return columns + keys


def _reference_shape() -> Tuple[Tuple[Any, ...], ...]:
    ref = sqlite3.connect(":memory:")
    try:
        ref.execute("CREATE TABLE runs (run_id TEXT PRIMARY KEY)")
        ref.execute(SEAT_ITEMS_DDL)
        return _shape(ref)
    finally:
        ref.close()


def migrate_005_seat_items(conn: sqlite3.Connection) -> None:
    """Create `seat_items` (or accept an identical one) and move every run's seat items into it."""
    exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'seat_items'"
    ).fetchone() is not None
    if not exists:
        conn.execute(SEAT_ITEMS_DDL)
    elif _shape(conn) != _reference_shape():
        raise RuntimeError("Table seat_items exists with a different shape (another code line?); refusing to migrate.")
    started = time.monotonic()
    runs = moved = kept = 0
    for run_id, raw, created_at in _iter_runs(conn):
        runs += 1
        try:
            states = json.loads(raw or "{}")
        except (TypeError, ValueError):
            states = None
        if not isinstance(states, dict):
            kept += 1
            logger.warning("Migration 005: run %s has no seat-state object; left unchanged.", run_id)
            continue
        status, items = split_seat_states(states)
        stamp = float(created_at or 0.0)
        for handle, seat_items in items.items():
            moved += upsert_items(conn, run_id, ((handle, kind, item) for kind, item in seat_items.items()),
                                  snapshot_seq=0, now=_seat_stamp(states.get(handle), stamp))
        conn.execute("UPDATE runs SET seat_states_json = ? WHERE run_id = ?",
                     (json.dumps(status, ensure_ascii=False), run_id))
    logger.info("Migration 005: seat_items %s; %d runs converted, %d items moved, %d runs left unchanged (%.0f ms).",
                "kept" if exists else "created", runs - kept, moved, kept, (time.monotonic() - started) * 1000.0)


def _iter_runs(conn: sqlite3.Connection) -> Iterator[Tuple[str, str, float]]:
    """Every run in `run_id` order, fetched in bounded pages (seat states can be large)."""
    last = ""
    while True:
        page = conn.execute(
            "SELECT run_id, seat_states_json, created_at FROM runs WHERE run_id > ? ORDER BY run_id LIMIT ?",
            (last, _PAGE),
        ).fetchall()
        if not page:
            return
        for row in page:
            yield tuple(row)
        last = page[-1][0]


def _seat_stamp(state: Any, fallback: float) -> float:
    """The moved items' timestamp: the seat's own `updated_at` (else the run's `created_at`)."""
    value = state.get("updated_at") if isinstance(state, dict) else None
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else fallback
