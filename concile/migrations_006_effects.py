"""Migration 006 (plan task 4B, Anhang C.1): the `effects` table, the persisted control plane of a room.

One row per effect: a seat turn (`seat.turn.start`), an Autopilot coordinator session (`room.autopilot`)
or a room-wide barrier (`room.delete`); `concile/turns/effects.py` owns the claim rule, the status machine
(`ledger_common.EffectStatus`) and recovery. A fresh table needs no data conversion: effects only exist
for work started after the upgrade (runs still `running` at upgrade belong to a gone owner and are
reaped by start-up recovery as before).

Deviations from C.1 (documented in the plan): `room_id` references `rooms` with `ON DELETE CASCADE` (a
room's effects, its barrier included, disappear in the same transaction as the room, like its runs);
`finished_at` records when an effect settled; `process_bound`/`attempt` carry range checks.

Self-contained on purpose: `db_schema` imports this module, so it must not import `db_schema`.
"""

from __future__ import annotations

import sqlite3
import time
from typing import Any, Tuple

from concile.log import get_logger

logger = get_logger(__name__)

EFFECTS_DDL = """CREATE TABLE effects (
    effect_id TEXT PRIMARY KEY,
    room_id TEXT NOT NULL REFERENCES rooms(room_id) ON DELETE CASCADE,
    seat_handle TEXT,
    kind TEXT NOT NULL,
    payload_json TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL CHECK(status IN ('pending', 'running', 'done', 'failed', 'cancelled')),
    process_bound INTEGER NOT NULL CHECK(process_bound IN (0, 1)),
    attempt INTEGER NOT NULL DEFAULT 0 CHECK(attempt >= 0),
    owner_id TEXT,
    created_at REAL NOT NULL,
    claimed_at REAL,
    finished_at REAL,
    error TEXT
)"""

EFFECTS_INDEXES: Tuple[str, ...] = (
    # Claim rule (C.2): open effects of a room / of one (room, lane), oldest first.
    "CREATE INDEX idx_effects_claim ON effects(status, room_id, seat_handle, created_at)",
    # Owner death, shutdown and start-up recovery: the open effects of one owner.
    "CREATE INDEX idx_effects_owner ON effects(owner_id, status)",
)


def _shape(conn: sqlite3.Connection) -> Tuple[Tuple[Any, ...], ...]:
    columns = tuple(tuple(row) for row in conn.execute('PRAGMA table_info("effects")'))
    keys = tuple(tuple(row) for row in conn.execute('PRAGMA foreign_key_list("effects")'))
    return columns + keys


def _reference_shape() -> Tuple[Tuple[Any, ...], ...]:
    ref = sqlite3.connect(":memory:")
    try:
        ref.execute("CREATE TABLE rooms (room_id TEXT PRIMARY KEY)")
        ref.execute(EFFECTS_DDL)
        return _shape(ref)
    finally:
        ref.close()


def migrate_006_effects(conn: sqlite3.Connection) -> None:
    """Create `effects` and its claim indexes (or accept an identical table)."""
    started = time.monotonic()
    exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'effects'"
    ).fetchone() is not None
    if not exists:
        conn.execute(EFFECTS_DDL)
    elif _shape(conn) != _reference_shape():
        raise RuntimeError("Table effects exists with a different shape (another code line?); refusing to migrate.")
    present = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'index' AND tbl_name = 'effects'")}
    created = 0
    for ddl in EFFECTS_INDEXES:
        name = ddl.split()[2]
        if name not in present:
            conn.execute(ddl)
            created += 1
    logger.info("Migration 006: effects %s, %d indexes created (%.0f ms).",
                "kept" if exists else "created", created, (time.monotonic() - started) * 1000.0)
