"""Migration 009: explicit requests, jobs and decisions, anchored to their originating history.

There is no backfill. Old prose is not evidence that an action is still wanted. Removing a room or
rewinding past an item's origin removes its dependents too. Progress on a retained item is not
rewound: rolling back a chat cannot roll back external work or make a prior send safe to repeat.
"""

from __future__ import annotations

import sqlite3


WORK_ITEMS_DDL = """CREATE TABLE work_items (
    item_id TEXT PRIMARY KEY NOT NULL,
    room_id TEXT NOT NULL REFERENCES rooms(room_id) ON DELETE CASCADE,
    kind TEXT NOT NULL CHECK(kind IN ('request', 'job', 'decision')),
    source TEXT NOT NULL,
    target TEXT NOT NULL,
    summary TEXT NOT NULL,
    origin TEXT NOT NULL,
    origin_seq INTEGER REFERENCES events(seq) ON DELETE CASCADE,
    reference TEXT NOT NULL DEFAULT '',
    due_at REAL CHECK(due_at > 0),
    state TEXT NOT NULL CHECK(state IN ('draft', 'pending', 'forwarded', 'acknowledged', 'running', 'waiting',
                                       'review', 'blocked', 'completed', 'cancelled', 'failed')),
    detail TEXT NOT NULL DEFAULT '',
    revision INTEGER NOT NULL DEFAULT 1 CHECK(revision > 0),
    forward_claimed INTEGER NOT NULL DEFAULT 0 CHECK(forward_claimed IN (0, 1)),
    depends_on TEXT REFERENCES work_items(item_id) ON DELETE CASCADE,
    resource TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    UNIQUE(room_id, origin, target, kind),
    CHECK(kind = 'request' OR (forward_claimed = 0 AND state NOT IN ('draft', 'forwarded', 'acknowledged'))),
    CHECK(kind != 'decision' OR (target = 'user' AND reference <> '' AND state IN ('pending', 'completed', 'failed', 'cancelled')))
)"""

# Use a database-wide reservation. Two rooms can use the same workstation or licence.
_INDEXES = {
    "idx_work_room": "CREATE INDEX idx_work_room ON work_items(room_id, created_at DESC)",
    "idx_work_obligations": "CREATE INDEX idx_work_obligations ON work_items(room_id) "
                            "WHERE kind IN ('job','decision') AND state NOT IN ('completed','cancelled','failed')",
    "idx_work_origin": "CREATE INDEX idx_work_origin ON work_items(origin_seq)",
    "idx_work_dependency": "CREATE INDEX idx_work_dependency ON work_items(depends_on)",
    "idx_work_due": "CREATE INDEX idx_work_due ON work_items(due_at) "
                    "WHERE kind = 'job' AND state IN ('pending', 'waiting') AND due_at IS NOT NULL",
    "idx_work_resource": "CREATE UNIQUE INDEX idx_work_resource ON work_items(resource) "
                         "WHERE resource <> '' AND state IN ('running', 'waiting')",
}


# Cancel outdated observations in the same commit. The scheduler owns claimed and
# dispatching rows: they recheck the binding before admission and before provider I/O.
WORK_CHECK_TRIGGERS = {
    "cancel_work_check": """CREATE TRIGGER cancel_work_check AFTER UPDATE OF revision ON work_items
    WHEN OLD.kind = 'job' AND OLD.revision <> NEW.revision BEGIN
        UPDATE schedules SET status='cancelled', next_run_at=NULL
        WHERE room_id=OLD.room_id AND schedule_id='sch_check_' || OLD.item_id || '_' || OLD.revision
          AND status IN ('active','paused','policy_blocked','budget_limited');
    END""",
    "remove_work_checks": """CREATE TRIGGER remove_work_checks AFTER DELETE ON work_items
    WHEN OLD.kind = 'job' BEGIN
        DELETE FROM schedules WHERE room_id=OLD.room_id AND instr(schedule_id,'sch_check_' || OLD.item_id || '_')=1
          AND status NOT IN ('claimed','dispatching');
    END""",
}


def migrate_009_work_items(conn: sqlite3.Connection) -> None:
    """Reject a foreign table or weaker constraints, including a conflicting resource index."""
    for name, ddl in (("work_items", WORK_ITEMS_DDL), *_INDEXES.items(), *WORK_CHECK_TRIGGERS.items()):
        existing = conn.execute("SELECT sql FROM sqlite_master WHERE name = ?", (name,)).fetchone()
        if existing is None:
            conn.execute(ddl)
        elif existing[0] != ddl:
            raise RuntimeError(f"Incompatible schema for {name}. Refusing to migrate.")
