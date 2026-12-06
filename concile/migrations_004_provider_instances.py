"""Migration 004 (plan task 3A, Anhang A.2 / B.1): the `provider_instances` table and the default instances.

Additive: one new table, no change to existing rows. Seats keep `provider`; their new `instance` field is
derived on read (`db_schema.sanitize_seat_configs`: missing -> provider), so the legacy provider ids map to
the default instances of the same id (`acp` becomes the ACP instance with flavor `agy`, decision E-5)
without rewriting `rooms.seat_configs_json`.

Self-contained on purpose: `db_schema` imports this module, so it must not import `db_schema`.
"""

from __future__ import annotations

import sqlite3
from typing import Any, Tuple

from concile.log import get_logger
from concile.providers.instances import insert_missing_defaults

logger = get_logger(__name__)

PROVIDER_INSTANCES_DDL = """CREATE TABLE provider_instances (
    instance_id TEXT PRIMARY KEY,
    driver TEXT NOT NULL,
    label TEXT NOT NULL,
    config_json TEXT NOT NULL DEFAULT '{}',
    env_json TEXT NOT NULL DEFAULT '[]',
    enabled INTEGER NOT NULL DEFAULT 1,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
)"""


def _shape(conn: sqlite3.Connection) -> Tuple[Tuple[Any, ...], ...]:
    return tuple(tuple(row) for row in conn.execute('PRAGMA table_info("provider_instances")'))


def _reference_shape() -> Tuple[Tuple[Any, ...], ...]:
    ref = sqlite3.connect(":memory:")
    try:
        ref.execute(PROVIDER_INSTANCES_DDL)
        return _shape(ref)
    finally:
        ref.close()


def migrate_004_provider_instances(conn: sqlite3.Connection) -> None:
    """Create `provider_instances` (or accept an identical one) and insert the missing default instances."""
    exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'provider_instances'"
    ).fetchone() is not None
    if not exists:
        conn.execute(PROVIDER_INSTANCES_DDL)
    elif _shape(conn) != _reference_shape():
        raise RuntimeError(
            "Table provider_instances exists with a different shape (another code line?); refusing to migrate."
        )
    inserted = insert_missing_defaults(conn)
    logger.info("Migration 004: provider_instances %s, %d default instances inserted.",
                "kept" if exists else "created", len(inserted))
