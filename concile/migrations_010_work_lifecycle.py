"""Migration 010: delivery obligations, linked attempts and observation lifetime.

A check outlives its job only as a slot in the scheduler audit history. Rewind
revokes any unstarted claim and conservatively quarantines ambiguous dispatches.
"""
from __future__ import annotations

import json
import re
import sqlite3
import time

from concile.migrations_009_work_items import (
    WORK_CHECK_TRIGGERS as PREVIOUS_TRIGGERS,
    WORK_ITEMS_DDL,
    _INDEXES,
    migrate_009_work_items,
)

_COLUMNS = (
    "duplicate_of TEXT REFERENCES work_items(item_id) ON DELETE SET NULL",
    "delivery_only INTEGER NOT NULL DEFAULT 0 CHECK(delivery_only IN (0,1) AND (delivery_only=0 OR kind='request'))",
)
# SQLite inserts ADD COLUMN definitions just before the table constraints.
_TABLE = WORK_ITEMS_DDL.replace("updated_at REAL NOT NULL,", "updated_at REAL NOT NULL, " + ", ".join(_COLUMNS) + ",")
_TRIGGER = """CREATE TRIGGER retire_work_claims AFTER DELETE ON work_items
    WHEN OLD.kind = 'job' BEGIN
        UPDATE schedule_runs SET
            status=CASE status WHEN 'claimed' THEN 'cancelled' WHEN 'dispatching' THEN 'needs_reconcile' ELSE status END,
            finished_at=COALESCE(finished_at,CAST(strftime('%s','now') AS REAL)), error=''
        WHERE room_id=OLD.room_id AND instr(schedule_id,'sch_check_' || OLD.item_id || '_')=1;
        DELETE FROM schedules WHERE room_id=OLD.room_id AND instr(schedule_id,'sch_check_' || OLD.item_id || '_')=1
          AND status IN ('claimed','dispatching');
    END"""
WORK_CHECK_TRIGGERS = {**PREVIOUS_TRIGGERS, "retire_work_claims": _TRIGGER}


def migrate_009_or_reset(conn: sqlite3.Connection) -> None:
    """A reset user_version may expose the exact v10 table to the v9 migration."""
    row = conn.execute("SELECT sql FROM sqlite_master WHERE name='work_items'").fetchone()
    if row is None or row[0] != _TABLE:
        migrate_009_work_items(conn)
        return
    for name, ddl in (*_INDEXES.items(), *PREVIOUS_TRIGGERS.items()):
        old = conn.execute("SELECT sql FROM sqlite_master WHERE name=?", (name,)).fetchone()
        if old is None:
            conn.execute(ddl)
        elif old[0] != ddl:
            raise RuntimeError(f"Incompatible schema for {name}. Refusing to migrate.")


def _retire_orphan_checks(conn: sqlite3.Connection) -> None:
    """Remove only obsolete, system-generated observations, retaining the slot audit."""
    rows = conn.execute(
        """SELECT schedule_id, room_id, budget_json FROM schedules s
           WHERE kind='once' AND schedule_id GLOB 'sch_check_wi_*'
             AND NOT EXISTS (SELECT 1 FROM work_items w WHERE w.room_id=s.room_id
                             AND w.item_id=substr(s.schedule_id,11,19))"""
    ).fetchall()
    for sid, rid, raw in rows:
        match = re.fullmatch(r"sch_check_(wi_[0-9a-f]{16})_[1-9][0-9]*", sid)
        if not match:
            continue
        try:
            budget = json.loads(raw)
        except (TypeError, ValueError):
            continue
        if not isinstance(budget, dict) or budget.get("work_item_id") != match[1] or not budget.get("work_digest"):
            continue
        conn.execute(
            """UPDATE schedule_runs SET
                 status=CASE status WHEN 'claimed' THEN 'cancelled' WHEN 'dispatching' THEN 'needs_reconcile' ELSE status END,
                 finished_at=COALESCE(finished_at,?), error=''
               WHERE schedule_id=? AND room_id=?""", (time.time(), sid, rid)
        )
        conn.execute("DELETE FROM schedules WHERE schedule_id=? AND room_id=?", (sid, rid))


def migrate_010_work_lifecycle(conn: sqlite3.Connection) -> None:
    old = conn.execute("SELECT sql FROM sqlite_master WHERE name='work_items'").fetchone()
    if old is None or old[0] not in (WORK_ITEMS_DDL, _TABLE):
        raise RuntimeError("Unexpected work_items schema. Refusing to migrate.")
    if old[0] == WORK_ITEMS_DDL:
        for column in _COLUMNS:
            conn.execute("ALTER TABLE work_items ADD COLUMN " + column)
        # Only the v9 digest format represents a status-only direction. Work
        # reports have event origins, human tasks have ui: origins.
        conn.execute(
            """UPDATE work_items SET delivery_only=1 WHERE kind='request' AND source<>'user'
               AND length(origin)=37 AND substr(origin,1,5)='work_' AND substr(origin,6) NOT GLOB '*[^0-9a-f]*'"""
        )
        conn.execute(
            """WITH RECURSIVE impossible(item_id) AS (
                   SELECT item_id FROM work_items WHERE state IN ('failed','cancelled')
                   UNION
                   SELECT w.item_id FROM work_items w JOIN impossible i ON w.depends_on=i.item_id
                   WHERE w.state NOT IN ('completed','failed','cancelled')
               )
               UPDATE work_items SET state='blocked', revision=revision+1, updated_at=?
               WHERE item_id IN impossible AND kind<>'decision' AND state IN ('pending','acknowledged','forwarded')""",
            (time.time(),),
        )
    existing = conn.execute("SELECT sql FROM sqlite_master WHERE name='retire_work_claims'").fetchone()
    if existing is None:
        conn.execute(_TRIGGER)
    elif existing[0] != _TRIGGER:
        raise RuntimeError("Incompatible trigger for retire_work_claims. Refusing to migrate.")
    _retire_orphan_checks(conn)
