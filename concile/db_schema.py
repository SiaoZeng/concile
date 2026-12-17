"""SQLite schema owner (versioned migrations under `PRAGMA user_version`) and seat/projection defaults."""

from __future__ import annotations

import contextlib
import fcntl
import functools
import json
import os
import re
import sqlite3
import stat
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, NamedTuple, Optional, Sequence, Tuple, Union

from concile.event_log_write import MAX_EVENT_CHARS  # noqa: F401 (re-exported; owned by the event writer)
from concile.i18n import t
from concile.log import get_logger
from concile.migrations_002_status_checks import migrate_002_status_checks
from concile.migrations_003_schedules import migrate_003_schedules
from concile.migrations_004_provider_instances import migrate_004_provider_instances
from concile.migrations_005_seat_items import migrate_005_seat_items
from concile.migrations_006_effects import migrate_006_effects
from concile.migrations_007_search import disable_unloadable_search_index, migrate_007_search
from concile.migrations_010_work_lifecycle import WORK_CHECK_TRIGGERS, migrate_009_or_reset, migrate_010_work_lifecycle
from concile.providers.drivers import INSTANCE_ONLY_DRIVERS
from concile.providers.instances import seat_instance
from concile.redaction import normalize_seat_handle, redact_text

logger = get_logger(__name__)

DEFAULT_PROJECTION_BUDGET = 120_000
LATEST_EVENT_CAP = 80_000
MAX_ADAPTER_RESPONSE_CHARS = 120_000


def _allocate_event_caps(
    lengths: Sequence[int],
    avail_budget: int,
    *,
    latest_cap: int = LATEST_EVENT_CAP,
) -> List[int]:
    """Allocate per-event character caps without prematurely trimming messages that fit."""
    n = len(lengths)
    if n == 0:
        return []
    if sum(lengths) <= avail_budget:
        return list(lengths)
    caps = [0] * n
    # Protect the newest message first (e.g. a long pasted handover or fresh peer reply).
    latest_alloc = min(lengths[-1], latest_cap, avail_budget)
    caps[-1] = latest_alloc
    rem = max(0, avail_budget - latest_alloc)
    if n == 1:
        return caps
    # Water-filling over older events: short messages stay intact, only oversized ones trim evenly.
    remaining_idx = list(range(n - 1))
    while remaining_idx and rem > 0:
        share = rem // len(remaining_idx)
        next_idx: List[int] = []
        progressed = False
        for i in remaining_idx:
            if lengths[i] <= share:
                caps[i] = lengths[i]
                rem -= lengths[i]
                progressed = True
            else:
                next_idx.append(i)
        if not progressed:
            even = rem // len(next_idx)
            extra = rem % len(next_idx)
            for pos, i in enumerate(reversed(next_idx)):
                caps[i] = even + (1 if pos < extra else 0)
            rem = 0
            break
        remaining_idx = next_idx
    return caps

VALID_PROVIDERS = frozenset({"antigravity", "codex", "claude", "hermes", "opencode", "pi", "acp", "hermes_acp"})
VALID_ACCESS_MODES = frozenset({"read-only", "workspace-edit", "full-access", "turbo"})
VALID_LAYOUTS = frozenset({"stream", "split"})
ROOM_DESIGNS = ("matte", "metal")
VALID_CHAT_MODES = frozenset({"chat", "discuss", "blind", "critique", "direct"})
VALID_MCP_PROFILES = frozenset({"lean", "full"})
VALID_AUTO_MODES = frozenset({"off", "group", "consensus", "complete"})
# Autopilot round cap per session. 0 = no round cap: the stagnation, `need_human`, quorum and usage-limit stops
# still end the session; only the hard round cap is lifted.
DEFAULT_AUTO_MAX_ROUNDS = 12
UNLIMITED_AUTO_MAX_ROUNDS = 0
MIN_AUTO_MAX_ROUNDS = UNLIMITED_AUTO_MAX_ROUNDS
MAX_AUTO_MAX_ROUNDS = 120


def parse_auto_max_rounds(raw: Any) -> Optional[int]:
    """Only explicit zero removes the cap. Preserve the old finite minimum on negative input."""
    if isinstance(raw, str) and re.fullmatch(r"[+-]?[0-9]+", raw):
        try:
            raw = int(raw)
        except ValueError:  # over the interpreter's decimal digit limit
            return None
    if type(raw) is not int:
        return None
    if raw == UNLIMITED_AUTO_MAX_ROUNDS:
        return UNLIMITED_AUTO_MAX_ROUNDS
    return max(1, min(MAX_AUTO_MAX_ROUNDS, raw))


def clamp_auto_max_rounds(raw: Any, default: int = DEFAULT_AUTO_MAX_ROUNDS) -> int:
    """Use the finite default for absent or malformed caps."""
    value = parse_auto_max_rounds(raw)
    return default if value is None else value


def default_seat_configs() -> List[Dict[str, Any]]:
    """Default seats for brand-new rooms: ready-to-run Turbo / Full-Access by default.

    Users can switch individual seats or the entire room to verified `read-only` (e.g. Antigravity
    via `--sandbox --settings` deny rules, Claude via `--restricted`) or `workspace-edit` at any time.
    """
    return [
        {
            "handle": "antigravity",
            "label": "Antigravity",
            "provider": "antigravity",
            "model": "gemini-4-neon",
            "effort": "medium",
            "access_mode": "turbo",
            "profile": "",
            "enabled": True,
        },
        {
            "handle": "codex",
            "label": "ChatGPT / Codex",
            "provider": "codex",
            "model": "gpt-6.2-sol",
            "effort": "medium",
            "access_mode": "full-access",
            "profile": "",
            "enabled": True,
        },
        {
            "handle": "claude",
            "label": "Claude Code",
            "provider": "claude",
            "model": "opus",
            "effort": "medium",
            "access_mode": "full-access",
            "profile": "",
            "enabled": False,
        },
        {
            "handle": "hermes",
            "label": "Hermes",
            "provider": "hermes",
            "model": "",
            "effort": "medium",
            "access_mode": "full-access",
            "profile": "default",
            "enabled": True,
        },
    ]


def sanitize_seat_configs(raw_seats: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    cleaned: List[Dict[str, Any]] = []
    seen = set()
    for item in raw_seats:
        if not isinstance(item, dict):
            continue
        handle = normalize_seat_handle(item.get("handle") or item.get("provider") or "seat")
        if handle in seen:
            continue
        provider = str(item.get("provider") or "").strip().lower()
        config_error = ""
        requested_provider = ""
        if provider not in VALID_PROVIDERS and provider not in INSTANCE_ONLY_DRIVERS:
            # `provider` is a default instance id or a driver without one (its seats name a stored `instance`).
            # A missing provider is inferred from a provider-named handle (legacy configs), else the
            # historical `hermes` default. An *explicit but unknown* provider (e.g. the typo `claud`)
            # fails closed: the seat is kept so the room still loads, but it is disabled and
            # downgraded to read-only with a machine-readable `config_error`, instead of silently
            # switching its execution backend to `hermes` with the requested access mode.
            if provider:
                config_error = "unknown_provider"
                requested_provider = redact_text(provider)[:64]
            provider = handle if handle in ("codex", "antigravity", "claude") else "hermes"
        elif item.get("config_error") == "unknown_provider" and not bool(item.get("enabled", True)):
            # Re-sanitizing a previously quarantined seat keeps the diagnostic until it is re-enabled.
            config_error = "unknown_provider"
            requested_provider = redact_text(str(item.get("requested_provider") or ""))[:64]
        access = str(item.get("access_mode") or "read-only").strip().lower()
        if access not in VALID_ACCESS_MODES or config_error:
            access = "read-only"
        seen.add(handle)
        hermes_prov = (
            str(item.get("hermes_provider") or "").strip()[:64]
            if provider == "hermes"
            else ""
        )
        entry: Dict[str, Any] = {
            "handle": handle,
            "label": redact_text(str(item.get("label") or handle).strip())[:60],
            "provider": provider,
            # Provider instance of the seat (plan A.1/A.2): missing or invalid -> the provider's default instance.
            "instance": provider if config_error else seat_instance(item.get("instance"), provider),
            "model": str(item.get("model") or "").strip()[:204],
            "effort": str(item.get("effort") or "medium").strip().lower()[:24],
            "access_mode": access,
            "plan_mode": bool(item.get("plan_mode", False)),
            "profile": str(item.get("profile") or ("default" if provider == "hermes" else "")).strip()[:64],
            "enabled": bool(item.get("enabled", True)) and not config_error,
        }
        if config_error:
            entry["config_error"] = config_error
            entry["requested_provider"] = requested_provider
        if hermes_prov:
            entry["hermes_provider"] = hermes_prov
        if bool(item.get("custom_handle", False)):
            entry["custom_handle"] = True
        cleaned.append(entry)
    return cleaned or default_seat_configs()


def default_data_dir() -> Path:
    env = (os.environ.get("CONCILE_DATA_DIR") or "").strip()
    if env:
        return Path(env).expanduser().resolve()
    # Shared cross-host database so Antigravity, ChatGPT Desktop, Claude Desktop & Hermes stay in sync.
    return (Path.home() / ".concile").resolve()


# --------------------------------------------------------------------------- schema ownership
#
# This module is the single owner of the Concile SQLite schema. The schema version lives in
# `PRAGMA user_version`; `MIGRATIONS` lists every versioned step in strictly ascending order.
# `migrate_database()` is the only code path that changes the schema: it refuses databases newer
# than this code without writing, backs the database up before the first pending migration and
# applies each pending migration in its own `BEGIN IMMEDIATE` transaction together with its
# `PRAGMA user_version = n`. Concurrent processes serialize on the data directory's owner flock.

_BUSY_TIMEOUT_S = 15.0
_OWNER_LOCK_TIMEOUT_S = 120.0
_OWNER_LOCK_POLL_S = 0.05
_SQLITE_MAGIC = b"SQLite format 3\x00"

# Baseline schema of migration 001 (= Concile 1.2.0 plus the fail-closed `rooms` default).
# Column order is the order a v1.0.x / v1.1.0 / 1.2.0 database has on disk (CREATE columns, then the
# columns the old ad-hoc ALTERs appended), so released tables conform without a rebuild where possible.
_BASELINE_TABLES: Tuple[Tuple[str, str], ...] = (
    ("rooms", """CREATE TABLE rooms (
    room_id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    workspace_path TEXT NOT NULL DEFAULT '',
    conversation_id TEXT NOT NULL DEFAULT '',
    active_seats_json TEXT NOT NULL DEFAULT '["antigravity","codex","hermes"]',
    seat_configs_json TEXT NOT NULL DEFAULT '[]',
    layout TEXT NOT NULL DEFAULT 'stream',
    default_access_mode TEXT NOT NULL DEFAULT 'read-only',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    pinned INTEGER NOT NULL DEFAULT 0,
    unread INTEGER NOT NULL DEFAULT 0,
    archived INTEGER NOT NULL DEFAULT 0,
    parent_room_id TEXT NOT NULL DEFAULT '',
    parent_event_seq INTEGER NOT NULL DEFAULT 0,
    worktree_enabled INTEGER NOT NULL DEFAULT 0,
    primary_writer TEXT NOT NULL DEFAULT '',
    extra_dirs_json TEXT NOT NULL DEFAULT '[]',
    serial_writers INTEGER NOT NULL DEFAULT 0,
    mcp_profile TEXT NOT NULL DEFAULT 'lean',
    auto_mode TEXT NOT NULL DEFAULT 'off',
    auto_max_rounds INTEGER NOT NULL DEFAULT 12,
    auto_compact INTEGER NOT NULL DEFAULT 1
)"""),
    ("events", """CREATE TABLE events (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id TEXT UNIQUE NOT NULL,
    room_id TEXT NOT NULL,
    round_id TEXT NOT NULL DEFAULT '',
    author_seat TEXT NOT NULL,
    kind TEXT NOT NULL,
    target_seats_json TEXT NOT NULL DEFAULT '[]',
    content TEXT NOT NULL,
    metadata_json TEXT NOT NULL DEFAULT '{}',
    created_at REAL NOT NULL,
    FOREIGN KEY(room_id) REFERENCES rooms(room_id) ON DELETE CASCADE
)"""),
    ("rewind_bases", """CREATE TABLE rewind_bases (
    seq INTEGER PRIMARY KEY REFERENCES events(seq) ON DELETE CASCADE,
    workspace_path TEXT NOT NULL,
    base_head TEXT NOT NULL
)"""),
    ("room_worktree_bindings", """CREATE TABLE room_worktree_bindings (
    room_id TEXT NOT NULL REFERENCES rooms(room_id) ON DELETE CASCADE,
    seat_handle TEXT NOT NULL,
    worktree_path TEXT NOT NULL,
    PRIMARY KEY (room_id, seat_handle)
)"""),
    ("seat_sessions", """CREATE TABLE seat_sessions (
    room_id TEXT NOT NULL,
    seat_handle TEXT NOT NULL,
    external_thread_id TEXT NOT NULL DEFAULT '',
    transport TEXT NOT NULL DEFAULT '',
    last_projected_seq INTEGER NOT NULL DEFAULT 0,
    updated_at REAL NOT NULL,
    parent_thread_id TEXT NOT NULL DEFAULT '',
    worktree_path TEXT NOT NULL DEFAULT '',
    last_usage_json TEXT NOT NULL DEFAULT '{}',
    delivered_seqs_json TEXT NOT NULL DEFAULT '[]',
    PRIMARY KEY(room_id, seat_handle),
    FOREIGN KEY(room_id) REFERENCES rooms(room_id) ON DELETE CASCADE
)"""),
    ("runs", """CREATE TABLE runs (
    run_id TEXT PRIMARY KEY,
    room_id TEXT NOT NULL,
    round_id TEXT NOT NULL DEFAULT '',
    mode TEXT NOT NULL,
    status TEXT NOT NULL,
    prompt_preview TEXT NOT NULL DEFAULT '',
    seat_states_json TEXT NOT NULL DEFAULT '{}',
    dissent_json TEXT NOT NULL DEFAULT '{}',
    created_at REAL NOT NULL,
    completed_at REAL,
    owner_pid INTEGER NOT NULL DEFAULT 0,
    cancel_requested INTEGER NOT NULL DEFAULT 0,
    cancel_seats_json TEXT NOT NULL DEFAULT '[]',
    attempt_id TEXT NOT NULL DEFAULT '',
    goal_id TEXT NOT NULL DEFAULT '',
    FOREIGN KEY(room_id) REFERENCES rooms(room_id) ON DELETE CASCADE
)"""),
    ("meta", """CREATE TABLE meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at REAL NOT NULL
)"""),
    ("goals", """CREATE TABLE goals (
    goal_id TEXT PRIMARY KEY,
    room_id TEXT NOT NULL,
    seat_handle TEXT NOT NULL,
    provider TEXT NOT NULL,
    revision INTEGER NOT NULL DEFAULT 1,
    objective TEXT NOT NULL,
    acceptance_criteria TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL,
    provider_goal_id TEXT NOT NULL DEFAULT '',
    external_thread_id TEXT NOT NULL DEFAULT '',
    budget_tokens INTEGER,
    budget_usd REAL,
    budget_seconds INTEGER,
    used_tokens INTEGER NOT NULL DEFAULT 0,
    used_usd REAL NOT NULL DEFAULT 0.0,
    used_seconds INTEGER NOT NULL DEFAULT 0,
    checkpoint_json TEXT NOT NULL DEFAULT '{}',
    last_reconcile_json TEXT NOT NULL DEFAULT '{}',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    completed_at REAL,
    provider_goal_created_at INTEGER,
    objective_sha256 TEXT NOT NULL DEFAULT '',
    FOREIGN KEY(room_id) REFERENCES rooms(room_id) ON DELETE CASCADE
)"""),
    ("goal_attempts", """CREATE TABLE goal_attempts (
    attempt_id TEXT PRIMARY KEY,
    goal_id TEXT NOT NULL,
    run_id TEXT NOT NULL,
    seat_handle TEXT NOT NULL,
    external_thread_id TEXT NOT NULL DEFAULT '',
    external_turn_id TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL,
    interrupt_reason TEXT NOT NULL DEFAULT '',
    workspace_anchor_before_json TEXT NOT NULL DEFAULT '{}',
    workspace_anchor_after_json TEXT NOT NULL DEFAULT '{}',
    external_effects_json TEXT NOT NULL DEFAULT '{}',
    partial_event_id TEXT NOT NULL DEFAULT '',
    tokens_delta INTEGER NOT NULL DEFAULT 0,
    cost_usd_delta REAL NOT NULL DEFAULT 0.0,
    duration_ms INTEGER NOT NULL DEFAULT 0,
    started_at REAL NOT NULL,
    ended_at REAL,
    FOREIGN KEY(goal_id) REFERENCES goals(goal_id) ON DELETE CASCADE
)"""),
    ("seat_leases", """CREATE TABLE seat_leases (
    lease_key TEXT PRIMARY KEY,
    room_id TEXT NOT NULL,
    seat_handle TEXT NOT NULL,
    external_thread_id TEXT NOT NULL DEFAULT '',
    owner_id TEXT NOT NULL,
    owner_pid INTEGER NOT NULL,
    generation INTEGER NOT NULL,
    run_id TEXT NOT NULL DEFAULT '',
    attempt_id TEXT NOT NULL DEFAULT '',
    acquired_at REAL NOT NULL,
    heartbeat_at REAL NOT NULL,
    expires_at REAL NOT NULL
)"""),
    ("request_dedup", """CREATE TABLE request_dedup (
    client_request_id TEXT PRIMARY KEY,
    scope_room_id TEXT NOT NULL,
    action TEXT NOT NULL,
    payload_sha256 TEXT NOT NULL,
    status TEXT NOT NULL,
    attempt_id TEXT NOT NULL DEFAULT '',
    run_id TEXT NOT NULL DEFAULT '',
    result_json TEXT NOT NULL DEFAULT '{}',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
)"""),
    ("pending_interactions", """CREATE TABLE pending_interactions (
    interaction_id TEXT PRIMARY KEY,
    room_id TEXT NOT NULL,
    run_id TEXT NOT NULL DEFAULT '',
    goal_id TEXT NOT NULL DEFAULT '',
    seat_handle TEXT NOT NULL,
    external_turn_id TEXT NOT NULL DEFAULT '',
    kind TEXT NOT NULL,
    provider_request_id TEXT NOT NULL DEFAULT '',
    payload_json TEXT NOT NULL,
    scope_json TEXT NOT NULL,
    status TEXT NOT NULL,
    response_json TEXT NOT NULL DEFAULT '{}',
    created_at REAL NOT NULL,
    resolved_at REAL,
    expires_at REAL,
    FOREIGN KEY(room_id) REFERENCES rooms(room_id) ON DELETE CASCADE
)"""),
    ("schedules", """CREATE TABLE schedules (
    schedule_id TEXT PRIMARY KEY,
    room_id TEXT NOT NULL,
    seat_handle TEXT NOT NULL,
    kind TEXT NOT NULL,
    expr TEXT NOT NULL,
    prompt TEXT NOT NULL,
    budget_json TEXT NOT NULL DEFAULT '{}',
    missed_policy TEXT NOT NULL DEFAULT 'coalesce_one',
    status TEXT NOT NULL,
    next_run_at REAL,
    last_run_id TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    FOREIGN KEY(room_id) REFERENCES rooms(room_id) ON DELETE CASCADE
)"""),
    ("workflows", """CREATE TABLE workflows (
    workflow_id TEXT PRIMARY KEY,
    room_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    objective TEXT NOT NULL,
    acceptance_criteria TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL,
    current_step_index INTEGER NOT NULL DEFAULT 0,
    steps_json TEXT NOT NULL DEFAULT '[]',
    artifacts_json TEXT NOT NULL DEFAULT '{}',
    verifier_seat TEXT NOT NULL DEFAULT '',
    verifier_budget_json TEXT NOT NULL DEFAULT '{}',
    verifier_result_json TEXT NOT NULL DEFAULT '{}',
    builder_seat TEXT NOT NULL DEFAULT '',
    revision INTEGER NOT NULL DEFAULT 1,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    driver_run_id TEXT NOT NULL DEFAULT '',
    FOREIGN KEY(room_id) REFERENCES rooms(room_id) ON DELETE CASCADE
)"""),
    ("workflow_handovers", """CREATE TABLE workflow_handovers (
    interaction_id TEXT PRIMARY KEY REFERENCES pending_interactions(interaction_id) ON DELETE CASCADE,
    workspace_payload TEXT NOT NULL
)"""),
)

_BASELINE_INDEXES: Tuple[Tuple[str, str], ...] = (
    ("idx_events_room_seq", "CREATE INDEX idx_events_room_seq ON events(room_id, seq)"),
    ("idx_runs_room_created", "CREATE INDEX idx_runs_room_created ON runs(room_id, created_at DESC)"),
    ("idx_goals_room_status", "CREATE INDEX idx_goals_room_status ON goals(room_id, status, updated_at DESC)"),
    ("idx_goal_attempts_goal_started",
     "CREATE INDEX idx_goal_attempts_goal_started ON goal_attempts(goal_id, started_at DESC)"),
    ("idx_request_dedup_status_updated",
     "CREATE INDEX idx_request_dedup_status_updated ON request_dedup(status, updated_at)"),
    ("idx_pending_interactions_room_status",
     "CREATE INDEX idx_pending_interactions_room_status ON pending_interactions(room_id, status, created_at DESC)"),
    # Tiny partial index for the hot `status = 'running'` lookups in every snapshot/sidebar poll.
    ("idx_runs_running", "CREATE INDEX idx_runs_running ON runs(room_id) WHERE status = 'running'"),
    # Composite tie-breaker indexes eliminating `USE TEMP B-TREE` on every `get_snapshot()` query.
    ("idx_runs_room_created_id", "CREATE INDEX idx_runs_room_created_id ON runs(room_id, created_at DESC, run_id)"),
    # Scheduler hot-path indexes (polled every 1s + per-room snapshot listing).
    ("idx_schedules_status_next", "CREATE INDEX idx_schedules_status_next ON schedules(status, next_run_at)"),
    ("idx_schedules_room_created_id",
     "CREATE INDEX idx_schedules_room_created_id ON schedules(room_id, created_at ASC, schedule_id)"),
    # Sidebar room listing order without full-table filesort.
    ("idx_rooms_list", "CREATE INDEX idx_rooms_list ON rooms(archived ASC, pinned DESC, updated_at DESC)"),
    # Pending interaction expiry check (`expire_pending_interactions` runs on every snapshot).
    ("idx_pending_interactions_pending_exp",
     "CREATE INDEX idx_pending_interactions_pending_exp ON pending_interactions(expires_at) WHERE status = 'pending'"),
    # Per-room goal timeline & lease/dedup cleanup lookups (non-partial `run_id` so the planner always selects it).
    ("idx_goals_room_updated_id", "CREATE INDEX idx_goals_room_updated_id ON goals(room_id, updated_at DESC, goal_id)"),
    ("idx_seat_leases_room", "CREATE INDEX idx_seat_leases_room ON seat_leases(room_id)"),
    ("idx_request_dedup_run_all", "CREATE INDEX idx_request_dedup_run_all ON request_dedup(run_id)"),
    ("idx_workflows_room_status",
     "CREATE INDEX idx_workflows_room_status ON workflows(room_id, status, updated_at DESC)"),
    ("idx_workflows_room_updated",
     "CREATE INDEX idx_workflows_room_updated ON workflows(room_id, updated_at DESC, workflow_id)"),
)

# Indexes earlier versions created and later replaced. Dropping an index loses no data.
_OBSOLETE_INDEXES: Tuple[str, ...] = (
    "idx_request_dedup_run",
    # Pre-1.0 development builds (b367f85, 1e35e0b): superseded by the `*_id` variants of the baseline.
    "idx_goals_room_updated",
    "idx_schedules_room_created",
    # Pre-1.0: rooms are never looked up by conversation_id any more.
    "idx_rooms_conv",
)

# Replies the old writer guard journaled before any turn was submitted (EN / zh-TW / DE).
_LEGACY_WRITER_REJECTIONS: Tuple[str, ...] = (
    "Choose a primary writer or provision per-seat worktrees before dispatching multiple writers.",
    "請先指定主要寫入席位或建立各席位的 Git 工作樹，再派送多個寫入工作。",
    "Vor einem gemeinsamen Schreibauftrag einen Writer auswählen oder Worktrees je Seat anlegen.",
)


# `UPDATE ... RETURNING` (scheduler claims, migration 003) needs SQLite 3.35.
MIN_SQLITE_VERSION = (3, 35, 0)


class MigrationError(RuntimeError):
    """Raised when the database cannot be brought to the schema version of this code."""


class DatabaseNewerError(MigrationError):
    """The database was migrated by a newer Concile version; nothing was written."""

    i18n_key = "db.newer_than_app"

    def __init__(self, db_path: Path, db_version: int, supported_version: int) -> None:
        self.db_path = Path(db_path)
        self.db_version = int(db_version)
        self.supported_version = int(supported_version)
        super().__init__(
            "The database {db_path} has schema version {db_version}, but this Concile version supports "
            "at most version {supported_version}: the database is newer than this Concile version. "
            "Nothing was changed. Upgrade Concile, or restore a backup from {backup_dir}.".format(**self.i18n_params)
        )

    @property
    def i18n_params(self) -> Dict[str, Any]:
        return {
            "db_path": str(self.db_path),
            "db_version": self.db_version,
            "supported_version": self.supported_version,
            "backup_dir": str(self.db_path.parent / "backups"),
        }

    def localized(self, locale: Optional[str] = None) -> str:
        """The same message in `locale` (context locale, environment, then English)."""
        return t(self.i18n_key, locale, **self.i18n_params)


class MigrationResult(NamedTuple):
    from_version: int
    to_version: int
    applied: Tuple[int, ...]
    backup_path: Optional[Path]


def owner_lock_path(data_dir: Union[str, Path]) -> Path:
    """The data directory's single-owner flock file (the same file as `concile.worker.worker_lock_path`)."""
    return Path(data_dir) / "run" / "worker.lock"


def _quote(identifier: str) -> str:
    return '"' + identifier.replace('"', '""') + '"'


def _normalize_sql(sql: str) -> str:
    return re.sub(r"\s+", " ", sql or "").strip()


def _ensure_private_dir(path: Path) -> Path:
    """Create or verify a user-private `0700` directory, refusing symlinks and foreign owners."""
    if path.is_symlink():
        raise MigrationError(f"Refusing symlinked directory: {path}")
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    st = os.lstat(path)
    if not stat.S_ISDIR(st.st_mode):
        raise MigrationError(f"Expected a directory at {path}")
    if hasattr(os, "getuid") and st.st_uid != os.getuid():
        raise MigrationError(f"Refusing directory owned by another user: {path}")
    os.chmod(path, 0o700)
    return path


# --------------------------------------------------------------------------- structural schema signature


def _table_columns(conn: sqlite3.Connection, table: str) -> Tuple[Tuple[Any, ...], ...]:
    # (cid, name, type, notnull, dflt_value, pk)
    return tuple(tuple(row) for row in conn.execute(f"PRAGMA table_info({_quote(table)})"))


def _table_foreign_keys(conn: sqlite3.Connection, table: str) -> Tuple[Tuple[Any, ...], ...]:
    groups: Dict[int, List[Tuple[Any, ...]]] = {}
    for row in conn.execute(f"PRAGMA foreign_key_list({_quote(table)})"):
        fk_id, seq, parent, child_col, parent_col, on_update, on_delete, match = tuple(row)
        groups.setdefault(int(fk_id), []).append((int(seq), parent, child_col, parent_col, on_update, on_delete, match))
    keys = []
    for rows in groups.values():
        rows.sort()
        _, parent, _, _, on_update, on_delete, match = rows[0]
        keys.append((parent, tuple(r[2] for r in rows), tuple(r[3] for r in rows), on_update, on_delete, match))
    return tuple(sorted(keys, key=repr))


def _index_shape(conn: sqlite3.Connection, name: str, unique: Any, origin: Any, partial: Any) -> Tuple[Any, ...]:
    keys = tuple(
        (row[2], row[3], row[4])  # (column name, desc, collation) of each key column
        for row in conn.execute(f"PRAGMA index_xinfo({_quote(name)})")
        if row[5]
    )
    where = ""
    if partial:
        row = conn.execute("SELECT sql FROM sqlite_master WHERE type = 'index' AND name = ?", (name,)).fetchone()
        parts = re.split(r"\sWHERE\s", _normalize_sql(row[0] if row else ""), maxsplit=1, flags=re.IGNORECASE)
        where = parts[1] if len(parts) == 2 else ""
    return (int(unique), origin, int(partial), keys, where)


def _table_indexes(
    conn: sqlite3.Connection, table: str, *, constraints_only: bool = False
) -> Dict[str, Tuple[Any, ...]]:
    shapes: Dict[str, Tuple[Any, ...]] = {}
    for row in conn.execute(f"PRAGMA index_list({_quote(table)})"):
        _, name, unique, origin, partial = tuple(row)
        if constraints_only and origin == "c":
            continue
        shape = _index_shape(conn, name, unique, origin, partial)
        # Constraint indexes are auto-named; key them by what they enforce so a rebuilt table compares equal.
        shapes[name if origin == "c" else f"{origin}:{shape[3]!r}"] = shape
    return shapes


def _table_shape(conn: sqlite3.Connection, table: str) -> Dict[str, Any]:
    """Columns, foreign keys and constraint indexes (PRIMARY KEY / UNIQUE) of one table."""
    return {
        "columns": _table_columns(conn, table),
        "foreign_keys": _table_foreign_keys(conn, table),
        "constraints": _table_indexes(conn, table, constraints_only=True),
    }


def schema_signature(conn: sqlite3.Connection) -> Dict[str, Any]:
    """Structural description of a database schema for equality checks (independent of SQL text layout).

    Per table: `PRAGMA table_info`, `foreign_key_list`, `index_list` + `index_xinfo` (plus the WHERE clause of
    partial indexes); triggers and views by name, table and whitespace-normalized SQL.
    """
    tables: Dict[str, Any] = {}
    triggers: Dict[str, Tuple[str, str]] = {}
    views: Dict[str, str] = {}
    for kind, name, tbl_name, sql in conn.execute(
        "SELECT type, name, tbl_name, sql FROM sqlite_master ORDER BY type, name"
    ).fetchall():
        if kind == "table":
            tables[name] = {**_table_shape(conn, name), "indexes": _table_indexes(conn, name)}
        elif kind == "trigger":
            triggers[name] = (tbl_name, _normalize_sql(sql))
        elif kind == "view":
            views[name] = _normalize_sql(sql)
    return {"tables": tables, "triggers": triggers, "views": views}


_REFERENCE_LOCK = threading.Lock()
_REFERENCE: Optional[Dict[str, Any]] = None


def _baseline_reference() -> Dict[str, Any]:
    """Table shapes and index shapes of the baseline, measured on an in-memory database."""
    global _REFERENCE
    with _REFERENCE_LOCK:
        if _REFERENCE is None:
            ref = sqlite3.connect(":memory:")
            try:
                for _, ddl in _BASELINE_TABLES:
                    ref.execute(ddl)
                for _, ddl in _BASELINE_INDEXES:
                    ref.execute(ddl)
                _REFERENCE = {
                    "tables": {name: _table_shape(ref, name) for name, _ in _BASELINE_TABLES},
                    "indexes": {name: _index_signature(ref, name) for name, _ in _BASELINE_INDEXES},
                }
            finally:
                ref.close()
        return _REFERENCE


def _index_signature(conn: sqlite3.Connection, name: str) -> Optional[Tuple[Any, ...]]:
    row = conn.execute("SELECT tbl_name FROM sqlite_master WHERE type = 'index' AND name = ?", (name,)).fetchone()
    if row is None:
        return None
    for entry in conn.execute(f"PRAGMA index_list({_quote(row[0])})"):
        if entry[1] == name:
            return (row[0],) + _index_shape(conn, name, entry[2], entry[3], entry[4])
    return None


# --------------------------------------------------------------------------- migration 001 (baseline v1.2)


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    row = conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)).fetchone()
    return row is not None


def _column_decl(column: Tuple[Any, ...]) -> str:
    _, name, col_type, notnull, default, _ = column
    decl = f"{_quote(name)} {col_type}".rstrip()
    if notnull:
        decl += " NOT NULL"
    if default is not None:
        decl += f" DEFAULT {default}"
    return decl


def _rebuild_table(conn: sqlite3.Connection, table: str, ddl: str) -> None:
    """SQLite's 12-step table rebuild (https://sqlite.org/lang_altertable.html#otheralter) inside the
    caller's transaction: rows, AUTOINCREMENT high-water mark, indexes and triggers are preserved."""
    if conn.execute("PRAGMA foreign_keys").fetchone()[0]:
        raise MigrationError("Table rebuilds require PRAGMA foreign_keys = OFF on the migration connection.")
    prefix = f"CREATE TABLE {table} ("
    if not ddl.startswith(prefix):
        raise MigrationError(f"Unexpected baseline DDL for {table}")
    temp = f"_concile_rebuild_{table}"
    dependents = [row[0] for row in conn.execute(
        "SELECT sql FROM sqlite_master WHERE tbl_name = ? AND type IN ('index', 'trigger') AND sql IS NOT NULL "
        "ORDER BY type, name", (table,))]
    sequence = None
    if _table_exists(conn, "sqlite_sequence"):
        row = conn.execute("SELECT seq FROM sqlite_sequence WHERE name = ?", (table,)).fetchone()
        sequence = row[0] if row else None
    conn.execute(f"CREATE TABLE {_quote(temp)} (" + ddl[len(prefix):])
    old_columns = {column[1] for column in _table_columns(conn, table)}
    shared = ", ".join(_quote(c[1]) for c in _table_columns(conn, temp) if c[1] in old_columns)
    conn.execute(f"INSERT INTO {_quote(temp)} ({shared}) SELECT {shared} FROM {_quote(table)}")
    before = conn.execute(f"SELECT COUNT(*) FROM {_quote(table)}").fetchone()[0]
    after = conn.execute(f"SELECT COUNT(*) FROM {_quote(temp)}").fetchone()[0]
    if before != after:
        raise MigrationError(f"Rebuilding {table} copied {after} of {before} rows.")
    # A pre-versioned database can already contain work. Its triggers belong to
    # work_items but reference schedules, so SQLite would reject the temporary gap
    # during RENAME. Detach only our exact definitions in this same transaction.
    if table == "schedules":
        for name, expected in WORK_CHECK_TRIGGERS.items():
            row = conn.execute("SELECT sql FROM sqlite_master WHERE type='trigger' AND name=?", (name,)).fetchone()
            if row and row[0] == expected:
                conn.execute(f"DROP TRIGGER {_quote(name)}")
                dependents.append(expected)
    conn.execute(f"DROP TABLE {_quote(table)}")
    conn.execute(f"ALTER TABLE {_quote(temp)} RENAME TO {_quote(table)}")
    for sql in dependents:
        conn.execute(sql)
    if sequence is not None:
        updated = conn.execute("UPDATE sqlite_sequence SET seq = MAX(seq, ?) WHERE name = ?", (sequence, table))
        if updated.rowcount == 0:
            conn.execute("INSERT INTO sqlite_sequence (name, seq) VALUES (?, ?)", (table, sequence))


def _conform_table(conn: sqlite3.Connection, table: str, ddl: str, reference: Dict[str, Any]) -> str:
    """Bring one table to its baseline shape; returns the action taken."""
    if not _table_exists(conn, table):
        conn.execute(ddl)
        return "created"
    if _table_shape(conn, table) == reference:
        return "unchanged"
    ref_columns = reference["columns"]
    ref_names = [c[1] for c in ref_columns]
    current = [c[1] for c in _table_columns(conn, table)]
    unknown = [name for name in current if name not in ref_names]
    fk_columns = {col for fk in reference["foreign_keys"] for col in fk[1]}
    appendable = [c for c in ref_columns if c[1] not in current and not c[5] and c[1] not in fk_columns]
    if unknown:
        # Never drop user data: keep the table and its unknown columns, only add what is missing.
        logger.warning("Table %s has columns unknown to this Concile version (%s); keeping it as is.",
                       table, ", ".join(unknown))
        for column in appendable:
            conn.execute(f"ALTER TABLE {_quote(table)} ADD COLUMN {_column_decl(column)}")
        return "kept"
    if ref_names[:len(current)] == current and len(appendable) == len(ref_names) - len(current):
        # The old ad-hoc ALTERs: a released table missing trailing columns conforms without a rebuild.
        for column in appendable:
            conn.execute(f"ALTER TABLE {_quote(table)} ADD COLUMN {_column_decl(column)}")
        if _table_shape(conn, table) == reference:
            return "altered"
    _rebuild_table(conn, table, ddl)
    return "rebuilt"


def _conform_indexes(conn: sqlite3.Connection, reference: Dict[str, Optional[Tuple[Any, ...]]]) -> List[str]:
    changed = []
    for name in _OBSOLETE_INDEXES:
        if _index_signature(conn, name) is not None:
            conn.execute(f"DROP INDEX {_quote(name)}")
            changed.append(f"-{name}")
    for name, ddl in _BASELINE_INDEXES:
        current = _index_signature(conn, name)
        if current == reference[name]:
            continue
        if current is not None:
            conn.execute(f"DROP INDEX {_quote(name)}")
        conn.execute(ddl)
        changed.append(name)
    return changed


def _foreign_key_violations(conn: sqlite3.Connection) -> List[Tuple[Any, ...]]:
    return sorted((tuple(row) for row in conn.execute("PRAGMA foreign_key_check")), key=repr)


def _backfill_worktree_bindings(conn: sqlite3.Connection) -> int:
    """Seat worktrees recorded before `room_worktree_bindings` existed become bindings (was: every start)."""
    return conn.execute(
        "INSERT OR IGNORE INTO room_worktree_bindings (room_id, seat_handle, worktree_path) "
        "SELECT room_id, seat_handle, worktree_path FROM seat_sessions "
        "WHERE worktree_path <> '' AND room_id IN (SELECT room_id FROM rooms)"
    ).rowcount


def _fail_legacy_writer_rejections(conn: sqlite3.Connection) -> int:
    """Old writer-guard replies were journaled as `outcome_unknown` before any turn was submitted.
    Keep the request as a receipt marked `failed`; a new chat requires a new request ID (was: every start)."""
    changed = 0
    for message in _LEGACY_WRITER_REJECTIONS:
        changed += conn.execute(
            "UPDATE request_dedup SET status = 'failed', result_json = ?, updated_at = ? "
            "WHERE action IN ('send','discuss') AND status = 'outcome_unknown' "
            "AND run_id = '' AND attempt_id = '' AND result_json = ?",
            (json.dumps({"error": message, "reason": "legacy_writer_rejection"}, ensure_ascii=False),
             time.time(), json.dumps({"error": message}, ensure_ascii=False)),
        ).rowcount
    return changed


def _split_staged_handover_payloads(conn: sqlite3.Connection) -> int:
    """Staged handover payloads once lived inside `workflows.artifacts_json`; they belong in
    `workflow_handovers` so nothing leaks before confirmation (was: LIKE scan at every start)."""
    moved = 0
    rows = conn.execute(
        "SELECT workflow_id, artifacts_json FROM workflows WHERE artifacts_json LIKE '%_staged_workspace_payload%'"
    ).fetchall()
    for workflow_id, raw in rows:
        try:
            artifacts = json.loads(raw)
        except ValueError:
            logger.warning("Workflow %s has unreadable artifacts_json; staged payload left in place.", workflow_id)
            continue
        handovers = artifacts.get("handovers") if isinstance(artifacts, dict) else None
        if not isinstance(handovers, dict):
            continue
        changed = False
        for interaction_id, record in handovers.items():
            if isinstance(record, dict) and "_staged_workspace_payload" in record:
                payload = record.pop("_staged_workspace_payload")
                changed = True
                moved += conn.execute(
                    "INSERT OR IGNORE INTO workflow_handovers (interaction_id, workspace_payload) "
                    "SELECT interaction_id, ? FROM pending_interactions WHERE interaction_id = ?",
                    (json.dumps(payload, ensure_ascii=False), interaction_id),
                ).rowcount
        if changed:
            conn.execute("UPDATE workflows SET artifacts_json = ? WHERE workflow_id = ?",
                         (json.dumps(artifacts, ensure_ascii=False), workflow_id))
    return moved


def _migration_001_baseline(conn: sqlite3.Connection) -> None:
    """Baseline v1.2: create an empty database, or conform a v1.0.0 / v1.0.1 / v1.1.0 / 1.2.0 (or
    older) one, idempotently.

    Consolidates every former ad-hoc startup step exactly once: the `CREATE TABLE IF NOT EXISTS`
    schema, the `table_info`-driven `ALTER TABLE ADD COLUMN`s for rooms (incl. the Autopilot columns
    `auto_mode`, `auto_max_rounds`, `auto_compact`) / seat_sessions / runs / goals /
    workflows.driver_run_id, the index list (incl. dropping `idx_request_dedup_run`), the worktree
    binding backfill, the legacy writer-rejection receipts and the staged handover payload split.
    The `rooms.default_access_mode` column default becomes fail-closed `'read-only'` via a table
    rebuild; stored values are copied unchanged. Tables with columns unknown to this code (another
    code line) are kept as they are; only missing columns are added.
    """
    names = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'")}
    known = {name for name, _ in _BASELINE_TABLES}
    if names and not names & known:
        raise MigrationError("The database does not contain Concile tables; refusing to migrate it.")
    reference = _baseline_reference()
    violations_before = _foreign_key_violations(conn) if names else []
    actions = {table: _conform_table(conn, table, ddl, reference["tables"][table]) for table, ddl in _BASELINE_TABLES}
    indexes = _conform_indexes(conn, reference["indexes"])
    bindings = _backfill_worktree_bindings(conn)
    receipts = _fail_legacy_writer_rejections(conn)
    payloads = _split_staged_handover_payloads(conn)
    if _foreign_key_violations(conn) != violations_before:
        raise MigrationError("Migration 001 would introduce foreign key violations; rolled back.")
    if violations_before:
        logger.warning("Database has %d pre-existing foreign key violations; left unchanged.", len(violations_before))
    logger.info(
        "Migration 001: tables %s; indexes %s; %d worktree bindings, %d legacy receipts, %d staged payloads moved.",
        {k: v for k, v in actions.items() if v != "unchanged"} or "unchanged", indexes or "unchanged",
        bindings, receipts, payloads,
    )


def _migration_008_context_gaps(conn: sqlite3.Connection) -> None:
    """Keep old, whole-event receipts intact. Pre-upgrade excerpts cannot be reconstructed."""
    for _, name, kind, required, default, _ in _table_columns(conn, "seat_sessions"):
        if name == "context_gaps_json":
            if (kind.upper(), required, default) != ("TEXT", 1, "'[]'"):
                raise MigrationError("Incompatible seat_sessions.context_gaps_json declaration")
            return  # A database with a reset user_version can already carry the column and receipts.
    conn.execute("ALTER TABLE seat_sessions ADD COLUMN context_gaps_json TEXT NOT NULL DEFAULT '[]'")


MIGRATIONS: List[Tuple[int, str, Callable[[sqlite3.Connection], None]]] = [
    (1, "baseline v1.2", _migration_001_baseline),
    (2, "status CHECK constraints", functools.partial(migrate_002_status_checks, rebuild_table=_rebuild_table)),
    (3, "schedule time zones, claims and history", migrate_003_schedules),
    (4, "provider instances", migrate_004_provider_instances),
    (5, "seat items", migrate_005_seat_items),
    (6, "effects", migrate_006_effects),
    (7, "full-text search index", migrate_007_search),
    (8, "seat context coverage", _migration_008_context_gaps),
    (9, "room work items", migrate_009_or_reset),
    (10, "room work lifecycle", migrate_010_work_lifecycle),
]


# --------------------------------------------------------------------------- runner


def _validated(migrations: Sequence[Tuple[int, str, Callable[[sqlite3.Connection], None]]]) -> int:
    numbers = [number for number, _, _ in migrations]
    if not numbers or numbers[0] < 1 or any(b <= a for a, b in zip(numbers, numbers[1:])):
        raise MigrationError(f"MIGRATIONS must be non-empty and strictly ascending from >= 1: {numbers}")
    return numbers[-1]


def latest_schema_version() -> int:
    return _validated(MIGRATIONS)


def _peek_user_version(db_path: Path) -> int:
    """Read `PRAGMA user_version` without writing anything (no journal, WAL, shm or schema change)."""
    if not db_path.exists():
        return 0
    with open(db_path, "rb") as fh:
        header = fh.read(100)
    if len(header) < 100:
        return 0  # created but never written
    if not header.startswith(_SQLITE_MAGIC):
        raise MigrationError(f"Not a SQLite database: {db_path}")
    header_version = int.from_bytes(header[60:64], "big")  # bytes 60..63: user_version, big-endian
    wal = Path(f"{db_path}-wal")
    if header[18] == 2 and (not wal.exists() or wal.stat().st_size == 0):
        # A cleanly closed WAL database has everything checkpointed into the main file; opening it,
        # even read-only, would create `-wal`/`-shm` files.
        return header_version
    try:
        conn = sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=_BUSY_TIMEOUT_S)
        try:
            return int(conn.execute("PRAGMA user_version").fetchone()[0])
        finally:
            conn.close()
    except sqlite3.OperationalError:
        # E.g. pending WAL content without its `-shm` file. `_apply_pending` re-reads the version on a
        # normal connection under the owner lock before it writes anything.
        logger.warning("Read-only version check of %s failed; using the file header", db_path, exc_info=True)
        return header_version


@contextlib.contextmanager
def _owner_lock(data_dir: Path, timeout: float) -> Iterator[None]:
    """Hold the data directory's owner flock (shared with the worker), waiting up to `timeout` seconds."""
    lock_file = owner_lock_path(data_dir)
    _ensure_private_dir(lock_file.parent)
    fd = os.open(str(lock_file), os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        deadline = time.monotonic() + max(0.0, float(timeout))
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise MigrationError(
                        f"Timed out after {timeout:.0f}s waiting for {lock_file}: another Concile process owns "
                        "this data directory and its database needs a schema migration. Stop it and retry."
                    ) from None
                time.sleep(_OWNER_LOCK_POLL_S)
        try:
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def backup_database(conn: sqlite3.Connection, data_dir: Path, version: int) -> Path:
    """Copy the database with `Connection.backup` to `<data_dir>/backups/` (0700 / 0600, never auto-deleted).

    The copy is the snapshot of `conn`'s open read transaction, if it has one (online-safe while others write).
    """
    backup_dir = _ensure_private_dir(data_dir / "backups")
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    for attempt in range(1000):
        path = backup_dir / f"concile-{stamp}-v{version}{'' if attempt == 0 else f'-{attempt}'}.db"
        try:
            os.close(os.open(str(path), os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600))
            break
        except FileExistsError:
            continue
    else:
        raise MigrationError(f"Could not choose a free backup file name in {backup_dir}")
    try:
        target = sqlite3.connect(str(path), isolation_level=None)
        try:
            conn.backup(target)
            # A self-contained single file (no -wal/-shm) is what the restore instructions copy back.
            target.execute("PRAGMA journal_mode = DELETE")
            copied = int(target.execute("PRAGMA user_version").fetchone()[0])
        finally:
            target.close()
        # Leaving WAL mode keeps the (now unused) shared-memory file; the copy is complete without it.
        Path(f"{path}-shm").unlink(missing_ok=True)
        os.chmod(path, 0o600)
        if copied != version:
            raise MigrationError(f"Backup {path} has schema version {copied}, expected {version}.")
    except BaseException:
        # An incomplete copy is not a backup; leave no file that could be mistaken for one.
        logger.error("Database backup to %s failed", path, exc_info=True)
        try:
            path.unlink()
        except OSError:
            logger.warning("Could not remove the incomplete backup %s", path, exc_info=True)
        raise
    logger.info("Database at schema version %d backed up to %s", version, path)
    return path


def _apply_pending(db_path: Path, migrations: Sequence[Tuple[int, str, Callable[[sqlite3.Connection], None]]],
                   target: int) -> MigrationResult:
    if not db_path.exists():
        os.close(os.open(str(db_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600))
    conn = sqlite3.connect(str(db_path), timeout=_BUSY_TIMEOUT_S, isolation_level=None)
    try:
        conn.execute(f"PRAGMA busy_timeout = {int(_BUSY_TIMEOUT_S * 1000)}")
        # Table rebuilds (12-step procedure) require foreign keys OFF; it cannot change inside a transaction.
        conn.execute("PRAGMA foreign_keys = OFF")
        current = int(conn.execute("PRAGMA user_version").fetchone()[0])
        if current > target:
            raise DatabaseNewerError(db_path, current, target)
        if current == target:
            return MigrationResult(current, current, (), None)
        has_objects = conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone() is not None
        if not has_objects:
            # Only possible before the first table exists: new databases can return free pages
            # incrementally (`--maintenance`); existing ones switch with `--maintenance --vacuum`.
            conn.execute("PRAGMA auto_vacuum = INCREMENTAL")
        try:
            conn.execute("PRAGMA journal_mode = WAL")
        except sqlite3.OperationalError:
            logger.warning("Could not switch %s to WAL journal mode", db_path, exc_info=True)
        backup = backup_database(conn, db_path.parent, current) if has_objects else None
        applied: List[int] = []
        for number, name, migrate in migrations:
            if number <= current:
                continue
            conn.execute("BEGIN IMMEDIATE")
            try:
                migrate(conn)
                conn.execute(f"PRAGMA user_version = {int(number)}")
                conn.execute("COMMIT")
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                logger.error("Migration %03d (%s) failed and was rolled back; backup: %s",
                             number, name, backup or "none (empty database)", exc_info=True)
                raise
            applied.append(number)
            logger.info("Applied migration %03d (%s) to %s", number, name, db_path)
        return MigrationResult(current, target, tuple(applied), backup)
    finally:
        conn.close()


def migrate_database(
    db_path: Union[str, Path],
    *,
    owner_lock_held: bool = False,
    lock_timeout: float = _OWNER_LOCK_TIMEOUT_S,
) -> MigrationResult:
    """Bring the database at `db_path` to `latest_schema_version()`.

    Databases at the current version are only read. A newer database raises `DatabaseNewerError`
    before anything is written. Otherwise the owner flock of `db_path.parent` is taken (unless the
    caller already holds it), the version is re-read, a backup is written and each pending migration
    runs in its own transaction.

    On a SQLite build that cannot load the full-text index (no FTS5 `contentless_delete`), every open
    also drops the index triggers a capable build created, so event writes keep working
    (`migrations_007_search.disable_unloadable_search_index`; nothing happens on a capable build).
    """
    path = Path(db_path).expanduser()
    if path.is_symlink():
        raise ValueError(f"Refusing symlinked Concile database: {path}")
    if sqlite3.sqlite_version_info < MIN_SQLITE_VERSION:
        raise MigrationError(
            "Concile needs SQLite >= %s (UPDATE ... RETURNING for atomic claims); this Python links SQLite %s."
            % (".".join(map(str, MIN_SQLITE_VERSION)), sqlite3.sqlite_version)
        )
    migrations = list(MIGRATIONS)
    target = _validated(migrations)
    current = _peek_user_version(path)
    if current > target:
        raise DatabaseNewerError(path, current, target)
    if current == target:
        result = MigrationResult(current, current, (), None)
    else:
        lock = contextlib.nullcontext() if owner_lock_held else _owner_lock(path.parent, lock_timeout)
        with lock:
            result = _apply_pending(path, migrations, target)
    disable_unloadable_search_index(lambda: _autocommit_connection(path))
    return result


def _autocommit_connection(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path), timeout=_BUSY_TIMEOUT_S, isolation_level=None)
    conn.execute(f"PRAGMA busy_timeout = {int(_BUSY_TIMEOUT_S * 1000)}")
    return conn
