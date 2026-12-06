"""Migration 002: `CHECK(status IN (...))` constraints for the persisted status columns (plan Anhang B.3).

Tables: runs, goals, goal_attempts, pending_interactions, workflows, schedules. The value sets come from
`concile.ledger_common` (the enums documented there, derived from every status literal the code writes
and from the v1.0.0 ... 1.2.0 release fixtures).

Each table is rebuilt with SQLite's 12-step procedure (`db_schema._rebuild_table`, injected by the
registration in `db_schema.MIGRATIONS` so this module stays below `db_schema` in the import DAG). The new
DDL is the table's *current* `CREATE TABLE` text with the constraint added to its `status` column, so a
table that carries columns unknown to this code line (kept by migration 001) keeps them and their data.

Legacy values outside a set never abort the migration and no row is deleted: the value is mapped to the
nearest terminal value of its entity (a known synonym such as `canceled -> cancelled` or a run's
`failed -> error` first, else the entity's fail-closed fallback, see `_FALLBACK`); the original value and
the row id are logged and recorded in the `meta` row `migration_002_report`.
"""

from __future__ import annotations

import json
import re
import sqlite3
import time
from typing import Any, Callable, Dict, FrozenSet, List, Tuple

from concile.ledger_common import (
    VALID_ATTEMPT_STATUSES,
    VALID_GOAL_STATUSES,
    VALID_INTERACTION_STATUSES,
    VALID_RUN_STATUSES,
    VALID_SCHEDULE_STATUSES,
    VALID_WORKFLOW_STATUSES,
)
from concile.log import get_logger

logger = get_logger(__name__)

REPORT_META_KEY = "migration_002_report"

# (table, primary-key column, valid status values)
STATUS_TABLES: Tuple[Tuple[str, str, FrozenSet[str]], ...] = (
    ("runs", "run_id", VALID_RUN_STATUSES),
    ("goals", "goal_id", VALID_GOAL_STATUSES),
    ("goal_attempts", "attempt_id", VALID_ATTEMPT_STATUSES),
    ("pending_interactions", "interaction_id", VALID_INTERACTION_STATUSES),
    ("workflows", "workflow_id", VALID_WORKFLOW_STATUSES),
    ("schedules", "schedule_id", VALID_SCHEDULE_STATUSES),
)

# Fail-closed terminal value for an unknown legacy status: nothing resumes or dispatches on its own.
_FALLBACK: Dict[str, str] = {
    "runs": "error",
    "goals": "failed",
    # The attempt's outcome is unknown: the goal must be reconciled before its next dispatch or handover.
    "goal_attempts": "outcome_unknown",
    # An unanswered approval or input request is denied.
    "pending_interactions": "expired",
    # Settled without success but reopenable by the user (`completed`/`cancelled` would be final).
    "workflows": "failed",
    # The scheduler's quarantine (`scheduler._quarantine_malformed`): never dispatched, user can resume.
    "schedules": "needs_reconcile",
}

_COMMON_SYNONYMS: Dict[str, str] = {
    "canceled": "cancelled",
    "complete": "completed",
    "done": "completed",
}
_TABLE_SYNONYMS: Dict[str, Dict[str, str]] = {
    "runs": {"failed": "error"},
    "goals": {"error": "failed"},
    "goal_attempts": {"error": "failed"},
    "workflows": {"error": "failed"},
}

_CREATE_PREFIX = re.compile(r"\s*CREATE\s+TABLE\s+(?:\"(?:[^\"]|\"\")+\"|`[^`]+`|\[[^\]]+\]|[\w$]+)\s*\(",
                            re.IGNORECASE)
_STATUS_CHECK = re.compile(r"\bCHECK\s*\(", re.IGNORECASE)


def status_check_clause(values: FrozenSet[str]) -> str:
    """The column constraint for one value set, e.g. `CHECK(status IN ('a', 'b'))` (sorted, deterministic)."""
    return "CHECK(status IN (" + ", ".join("'" + v.replace("'", "''") + "'" for v in sorted(values)) + "))"


def legacy_status_target(table: str, raw: Any) -> str:
    """The value migration 002 stores for a status outside `table`'s set (identity for valid values)."""
    valid = next(values for name, _, values in STATUS_TABLES if name == table)
    norm = re.sub(r"[\s-]+", "_", str(raw if raw is not None else "").strip().lower())
    if norm in valid:
        return norm
    synonym = _TABLE_SYNONYMS.get(table, {}).get(norm) or _COMMON_SYNONYMS.get(norm, "")
    return synonym if synonym in valid else _FALLBACK[table]


def _split_top_level(body: str) -> List[str]:
    """Split a CREATE TABLE body at top-level commas, keeping every character (quotes and parentheses aware)."""
    parts: List[str] = []
    depth = 0
    quote = ""
    start = 0
    closing = {"'": "'", '"': '"', "`": "`", "[": "]"}
    for index, char in enumerate(body):
        if quote:
            if char == quote:
                quote = ""
        elif char in closing:
            quote = closing[char]
        elif char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
        elif char == "," and depth == 0:
            parts.append(body[start:index])
            start = index + 1
    parts.append(body[start:])
    return parts


def _strip_checks(definition: str) -> str:
    """Remove existing `CHECK (...)` column constraints from one column definition."""
    while True:
        match = _STATUS_CHECK.search(definition)
        if match is None:
            return definition
        depth = 0
        for end in range(match.end() - 1, len(definition)):
            if definition[end] == "(":
                depth += 1
            elif definition[end] == ")":
                depth -= 1
                if depth == 0:
                    break
        else:
            raise ValueError(f"Unbalanced CHECK constraint in column definition: {definition!r}")
        definition = (definition[:match.start()].rstrip() + definition[end + 1:]).rstrip()


def _column_name(definition: str) -> str:
    token = definition.strip().split(None, 1)[0] if definition.strip() else ""
    if len(token) >= 2 and token[0] in "\"`[" and token[-1] in "\"`]":
        token = token[1:-1]
    return token.lower()


def with_status_check(table: str, sql: str, values: FrozenSet[str]) -> str:
    """Rewrite a table's stored `CREATE TABLE` text into `CREATE TABLE <table> (...)` with the status CHECK."""
    match = _CREATE_PREFIX.match(sql or "")
    close = (sql or "").rfind(")")
    if match is None or close < match.end():
        raise ValueError(f"Unexpected CREATE TABLE statement for {table}: {sql!r}")
    parts = _split_top_level(sql[match.end():close])
    hits = [i for i, part in enumerate(parts) if _column_name(part) == "status"]
    if len(hits) != 1:
        raise ValueError(f"Table {table} has no single `status` column definition.")
    index = hits[0]
    definition = parts[index]
    trailing = definition[len(definition.rstrip()):]
    parts[index] = f"{_strip_checks(definition.rstrip())} {status_check_clause(values)}{trailing}"
    return f"CREATE TABLE {table} (" + ",".join(parts) + sql[close:]


def _table_sql(conn: sqlite3.Connection, table: str) -> str:
    row = conn.execute("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)).fetchone()
    if row is None or not row[0]:
        raise ValueError(f"Migration 002 requires table {table} (created by migration 001).")
    return str(row[0])


def _map_legacy_statuses(conn: sqlite3.Connection, table: str, key: str,
                         values: FrozenSet[str]) -> List[Dict[str, Any]]:
    placeholders = ", ".join("?" for _ in values)
    rows = conn.execute(
        f'SELECT "{key}", status FROM "{table}" WHERE status IS NULL OR status NOT IN ({placeholders}) '
        f'ORDER BY "{key}"', sorted(values),
    ).fetchall()
    mapped = []
    for row_id, original in rows:
        target = legacy_status_target(table, original)
        conn.execute(f'UPDATE "{table}" SET status = ? WHERE "{key}" = ?', (target, row_id))
        logger.warning("Migration 002: %s %s=%r had the unknown status %r; stored %r instead.",
                       table, key, row_id, original, target)
        mapped.append({"table": table, "id": row_id, "from": original, "to": target})
    return mapped


def migrate_002_status_checks(
    conn: sqlite3.Connection,
    *,
    rebuild_table: Callable[[sqlite3.Connection, str, str], None],
) -> None:
    """Add the status CHECK constraints (runs inside the runner's `BEGIN IMMEDIATE`, foreign keys OFF)."""
    violations_before = sorted(tuple(r) for r in conn.execute("PRAGMA foreign_key_check"))
    mapped: List[Dict[str, Any]] = []
    for table, key, values in STATUS_TABLES:
        ddl = with_status_check(table, _table_sql(conn, table), values)
        mapped.extend(_map_legacy_statuses(conn, table, key, values))
        rebuild_table(conn, table, ddl)
    if sorted(tuple(r) for r in conn.execute("PRAGMA foreign_key_check")) != violations_before:
        raise sqlite3.IntegrityError("Migration 002 would introduce foreign key violations; rolled back.")
    if mapped:
        now = time.time()
        report = {"migration": 2, "mapped": mapped, "created_at": now}
        conn.execute(
            "INSERT OR REPLACE INTO meta (key, value, updated_at) VALUES (?, ?, ?)",
            (REPORT_META_KEY, json.dumps(report, ensure_ascii=False, default=str), now),
        )
    logger.info("Migration 002: status CHECK constraints on %s; %d legacy value(s) mapped.",
                ", ".join(name for name, _, _ in STATUS_TABLES), len(mapped))
