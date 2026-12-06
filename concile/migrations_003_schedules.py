"""Migration 003 (plan task 2C, Anhang B.1/B.2): schedule time zones, claim columns, counters, `schedule_runs`.

* `schedules.tz`: the IANA zone the cron fields are evaluated in. Existing schedules get the user's
  detected zone (user decision: always the user's zone). `next_run_at` stays epoch UTC and is **not**
  recomputed; every room with a cron schedule that was evaluated in UTC until now gets one notice.
* Claim columns (`claim_owner`, `claim_slot`, `claimed_at`, `claim_missed`) replace `budget_json._claim`;
  the owner id is checked against the owner's lease instead of probing a PID.
* Counter columns (`used_runs`, `used_tokens`, `used_usd`, `used_seconds`) replace the `used_*` keys of
  `budget_json`. They are incremented in SQL, so settling a run can no longer overwrite a newer
  `budget_json` with a stale snapshot (the latent lost update of `_finish_dispatch`).
* `schedule_runs`: one history row per claimed slot. Never pruned; it only disappears with its room.

Self-contained on purpose: `db_schema` imports this module, so it must not import `db_schema`.
"""

from __future__ import annotations

import json
import math
import sqlite3
import time
import uuid
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

from concile.cron_expr import (
    UTC_TZ,
    CronExpression,
    DetectedTimeZone,
    ScheduleExpressionError,
    detect_user_tz,
)
from concile.i18n import resolve_locale, t
from concile.log import get_logger

logger = get_logger(__name__)

# (name, declaration) in on-disk order; a fresh database gets them through the same ALTERs.
SCHEDULE_COLUMNS: Tuple[Tuple[str, str], ...] = (
    ("tz", "TEXT NOT NULL DEFAULT 'UTC'"),
    ("claim_owner", "TEXT NOT NULL DEFAULT ''"),
    ("claim_slot", "REAL"),
    ("claimed_at", "REAL"),
    ("claim_missed", "INTEGER NOT NULL DEFAULT 0"),
    ("used_runs", "INTEGER NOT NULL DEFAULT 0"),
    ("used_tokens", "INTEGER NOT NULL DEFAULT 0"),
    ("used_usd", "REAL NOT NULL DEFAULT 0.0"),
    ("used_seconds", "REAL NOT NULL DEFAULT 0.0"),
)

SCHEDULE_RUNS_DDL = """CREATE TABLE schedule_runs (
    schedule_run_id TEXT PRIMARY KEY,
    schedule_id TEXT NOT NULL,
    room_id TEXT NOT NULL,
    slot REAL NOT NULL,
    missed INTEGER NOT NULL DEFAULT 0,
    owner_id TEXT NOT NULL DEFAULT '',
    run_id TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL,
    started_at REAL NOT NULL,
    finished_at REAL,
    error TEXT NOT NULL DEFAULT '',
    FOREIGN KEY(room_id) REFERENCES rooms(room_id) ON DELETE CASCADE
)"""

SCHEDULE_RUNS_INDEXES: Tuple[Tuple[str, str], ...] = (
    ("idx_schedule_runs_schedule_slot",
     "CREATE INDEX idx_schedule_runs_schedule_slot ON schedule_runs(schedule_id, slot DESC)"),
    ("idx_schedule_runs_room", "CREATE INDEX idx_schedule_runs_room ON schedule_runs(room_id)"),
)

# Keys of `budget_json` that move into columns: key -> (column, type).
_COUNTER_KEYS: Tuple[Tuple[str, str, type], ...] = (
    ("used_runs", "used_runs", int),
    ("used_tokens", "used_tokens", int),
    ("used_usd", "used_usd", float),
    ("used_seconds", "used_seconds", float),
)
_CLAIM_STATUSES = ("claimed", "dispatching")
_TERMINAL_STATUSES = ("completed", "cancelled", "expired")
LEGACY_CLAIM_OWNER = "legacy"


def _columns(conn: sqlite3.Connection, table: str) -> List[str]:
    return [row[1] for row in conn.execute(f'PRAGMA table_info("{table}")')]


def _counter(raw: Any, kind: type) -> Optional[Any]:
    """A valid non-negative finite counter value, or None (left in `budget_json`, never dropped)."""
    if isinstance(raw, bool):
        return None
    try:
        value = float(raw)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(value) or value < 0 or (kind is int and not value.is_integer()):
        return None
    return int(value) if kind is int else value


def _legacy_claim(budget: Dict[str, Any]) -> Optional[Tuple[float, int, str]]:
    claim = budget.get("_claim")
    if not isinstance(claim, dict):
        return None
    try:
        slot = float(claim["slot"])
        missed = int(claim["missed"])
        pid = int(claim.get("pid") or 0)
    except (KeyError, TypeError, ValueError, OverflowError):
        logger.debug("legacy schedule claim is malformed; the scheduler will quarantine it", exc_info=True)
        return None
    # The worker that wrote a PID is gone (migrations run under the owner flock): no lease will ever exist.
    return slot, missed, (f"{LEGACY_CLAIM_OWNER}_pid_{pid}" if pid > 0 else LEGACY_CLAIM_OWNER)


def _move_budget_data(conn: sqlite3.Connection) -> Tuple[int, int, int]:
    """Move `_claim` and `used_*` out of `budget_json`; returns (rows changed, claims moved, invalid values kept).

    The claim of a `claimed`/`dispatching` row moves into the claim columns. A claim left on a settled row
    (gate failures never removed it) becomes that slot's `schedule_runs` row instead of being dropped.
    """
    changed = claims = invalid = 0
    rows = conn.execute(
        "SELECT schedule_id, room_id, status, budget_json, last_run_id, created_at FROM schedules").fetchall()
    for schedule_id, room_id, status, raw, last_run_id, created_at in rows:
        try:
            budget = json.loads(raw) if isinstance(raw, str) and raw else {}
        except ValueError:
            logger.warning("Schedule %s has unreadable budget_json; left unchanged.", schedule_id)
            continue
        if not isinstance(budget, dict):
            logger.warning("Schedule %s has a non-object budget_json; left unchanged.", schedule_id)
            continue
        dirty = False
        updates: Dict[str, Any] = {}
        for key, column, kind in _COUNTER_KEYS:
            if key not in budget:
                continue
            value = _counter(budget[key], kind)
            if value is None:
                invalid += 1
                logger.warning("Schedule %s: invalid %s=%r kept in budget_json.", schedule_id, key, budget[key])
                continue
            updates[column] = value
            del budget[key]
            dirty = True
        claim = _legacy_claim(budget)
        if claim is not None:
            # A malformed claim stays in budget_json, where the scheduler's quarantine reports it.
            del budget["_claim"]
            dirty = True
            claims += 1
            if status in _CLAIM_STATUSES:
                updates.update(claim_slot=claim[0], claim_missed=claim[1], claim_owner=claim[2])
            elif last_run_id:
                conn.execute(
                    "INSERT OR IGNORE INTO schedule_runs (schedule_run_id, schedule_id, room_id, slot, missed, "
                    "owner_id, run_id, status, started_at, finished_at, error) "
                    "VALUES (?, ?, ?, ?, ?, ?, '', ?, ?, NULL, '')",
                    (last_run_id, schedule_id, room_id, claim[0], claim[1], claim[2], status,
                     max(float(created_at), claim[0])),
                )
        if "last_run_status" in budget and last_run_id:
            # A cached copy of `runs.status` (allowed de-duplication); only dropped while the run still holds it.
            run = conn.execute("SELECT status FROM runs WHERE run_id = ?", (last_run_id,)).fetchone()
            if run is not None and run[0] == budget["last_run_status"]:
                del budget["last_run_status"]
                dirty = True
        if not dirty:
            continue
        assignments = "".join(f'"{column}" = ?, ' for column in updates)
        conn.execute(
            f"UPDATE schedules SET {assignments}budget_json = ? WHERE schedule_id = ?",
            (*updates.values(), json.dumps(budget, ensure_ascii=False), schedule_id),
        )
        changed += 1
    return changed, claims, invalid


def _format_local(ts: Optional[float], zone_name: str) -> str:
    if ts is None:
        return "—"
    return datetime.fromtimestamp(float(ts), tz=ZoneInfo(zone_name)).strftime("%Y-%m-%d %H:%M")


def _notify_rooms(conn: sqlite3.Connection, zone: DetectedTimeZone) -> int:
    """One `system_note` per room listing cron schedules whose fields were evaluated in UTC until now."""
    if zone.name == UTC_TZ:
        return 0  # evaluation is unchanged
    placeholders = ",".join("?" for _ in _TERMINAL_STATUSES)
    rows = conn.execute(
        f"SELECT schedule_id, room_id, seat_handle, expr, next_run_at FROM schedules "
        f"WHERE kind = 'cron' AND status NOT IN ({placeholders}) ORDER BY room_id, created_at, schedule_id",
        _TERMINAL_STATUSES,
    ).fetchall()
    if not rows:
        return 0
    stored = conn.execute("SELECT value FROM meta WHERE key = 'ui_locale'").fetchone()
    locale = resolve_locale(stored=stored[0] if stored else None)
    by_room: Dict[str, List[Tuple[Any, ...]]] = {}
    for row in rows:
        by_room.setdefault(row[1], []).append(row)
    now = time.time()
    for room_id, schedules in by_room.items():
        lines = []
        for schedule_id, _, seat, expr, next_run_at in schedules:
            try:
                following = CronExpression.parse(expr, zone.name).next_after(
                    float(next_run_at) if next_run_at is not None else now)
            except ScheduleExpressionError:
                logger.debug("schedule %s has an unparsable cron expression", schedule_id, exc_info=True)
                following = None
            lines.append(t("scheduler.tz_migrated_line", locale, sid=schedule_id, expr=expr, seat=seat,
                           next_run=_format_local(next_run_at, zone.name),
                           following=_format_local(following, zone.name)))
        content = t("scheduler.tz_migrated", locale, tz=zone.name) + "\n" + "\n".join(lines)
        metadata = {"schedule_tz_migration": True, "tz": zone.name,
                    "schedule_ids": [row[0] for row in schedules]}
        conn.execute(
            "INSERT INTO events (event_id, room_id, round_id, author_seat, kind, target_seats_json, content, "
            "metadata_json, created_at) VALUES (?, ?, '', 'user', 'system_note', '[]', ?, ?, ?)",
            (f"evt_{uuid.uuid4().hex[:10]}", room_id, content, json.dumps(metadata, ensure_ascii=False), now),
        )
    return len(by_room)


def migrate_003_schedules(conn: sqlite3.Connection) -> None:
    """Add the 2C columns and `schedule_runs`, move claim/counter data, set zones, notify rooms."""
    existing = _columns(conn, "schedules")
    for name, decl in SCHEDULE_COLUMNS:
        if name not in existing:
            conn.execute(f'ALTER TABLE schedules ADD COLUMN "{name}" {decl}')
    tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    if "schedule_runs" not in tables:
        conn.execute(SCHEDULE_RUNS_DDL)
    indexes = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'index'")}
    for name, ddl in SCHEDULE_RUNS_INDEXES:
        if name not in indexes:
            conn.execute(ddl)

    zone = detect_user_tz()
    if zone.is_fallback:
        logger.warning("Migration 003: user time zone not detected; existing schedules keep UTC.")
    changed, claims, invalid = _move_budget_data(conn)
    zoned = conn.execute("UPDATE schedules SET tz = ?", (zone.name,)).rowcount
    rooms = _notify_rooms(conn, zone)
    logger.info(
        "Migration 003: %d schedules set to %s (%s); %d budget_json rows split (%d claims, %d invalid "
        "values kept); %d rooms notified.", zoned, zone.name, zone.source, changed, claims, invalid, rooms,
    )
