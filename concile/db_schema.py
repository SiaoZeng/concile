"""SQLite schema, column migrations, indexes, and seat/projection defaults for Concile."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Dict, List, Sequence

from concile.redaction import normalize_seat_handle, redact_text

DEFAULT_PROJECTION_BUDGET = 120_000
MAX_EVENT_CHARS = 160_000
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
        share = max(1, rem // len(remaining_idx))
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
VALID_CHAT_MODES = frozenset({"chat", "discuss", "blind", "critique", "direct"})
VALID_MCP_PROFILES = frozenset({"lean", "full"})
VALID_AUTO_MODES = frozenset({"off", "consensus", "complete"})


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
        if provider not in VALID_PROVIDERS:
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


_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS rooms (
    room_id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    workspace_path TEXT NOT NULL DEFAULT '',
    conversation_id TEXT NOT NULL DEFAULT '',
    active_seats_json TEXT NOT NULL DEFAULT '["antigravity","codex","hermes"]',
    seat_configs_json TEXT NOT NULL DEFAULT '[]',
    layout TEXT NOT NULL DEFAULT 'stream',
    default_access_mode TEXT NOT NULL DEFAULT 'full-access',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS events (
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
);

CREATE TABLE IF NOT EXISTS rewind_bases (
    seq INTEGER PRIMARY KEY REFERENCES events(seq) ON DELETE CASCADE,
    workspace_path TEXT NOT NULL,
    base_head TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_events_room_seq
    ON events(room_id, seq);

CREATE TABLE IF NOT EXISTS room_worktree_bindings (
    room_id TEXT NOT NULL REFERENCES rooms(room_id) ON DELETE CASCADE,
    seat_handle TEXT NOT NULL,
    worktree_path TEXT NOT NULL,
    PRIMARY KEY (room_id, seat_handle)
);

CREATE TABLE IF NOT EXISTS seat_sessions (
    room_id TEXT NOT NULL,
    seat_handle TEXT NOT NULL,
    external_thread_id TEXT NOT NULL DEFAULT '',
    transport TEXT NOT NULL DEFAULT '',
    last_projected_seq INTEGER NOT NULL DEFAULT 0,
    updated_at REAL NOT NULL,
    PRIMARY KEY(room_id, seat_handle),
    FOREIGN KEY(room_id) REFERENCES rooms(room_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS runs (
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
    FOREIGN KEY(room_id) REFERENCES rooms(room_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_runs_room_created
    ON runs(room_id, created_at DESC);

CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS goals (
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
    FOREIGN KEY(room_id) REFERENCES rooms(room_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_goals_room_status
    ON goals(room_id, status, updated_at DESC);

CREATE TABLE IF NOT EXISTS goal_attempts (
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
);

CREATE INDEX IF NOT EXISTS idx_goal_attempts_goal_started
    ON goal_attempts(goal_id, started_at DESC);

CREATE TABLE IF NOT EXISTS seat_leases (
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
);

CREATE TABLE IF NOT EXISTS request_dedup (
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
);

CREATE INDEX IF NOT EXISTS idx_request_dedup_status_updated
    ON request_dedup(status, updated_at);

CREATE TABLE IF NOT EXISTS pending_interactions (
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
);

CREATE INDEX IF NOT EXISTS idx_pending_interactions_room_status
    ON pending_interactions(room_id, status, created_at DESC);

CREATE TABLE IF NOT EXISTS schedules (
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
);
"""

# Idempotent additive migrations (safe for concurrent startup of several host processes).
_ROOM_COLUMN_MIGRATIONS = (
    ("seat_configs_json", "TEXT NOT NULL DEFAULT '[]'"),
    ("layout", "TEXT NOT NULL DEFAULT 'stream'"),
    # Fail-closed: legacy rooms that predate the column get `read-only`; existing values are kept.
    ("default_access_mode", "TEXT NOT NULL DEFAULT 'read-only'"),
    ("pinned", "INTEGER NOT NULL DEFAULT 0"),
    ("unread", "INTEGER NOT NULL DEFAULT 0"),
    ("archived", "INTEGER NOT NULL DEFAULT 0"),
    ("parent_room_id", "TEXT NOT NULL DEFAULT ''"),
    ("parent_event_seq", "INTEGER NOT NULL DEFAULT 0"),
    ("worktree_enabled", "INTEGER NOT NULL DEFAULT 0"),
    ("primary_writer", "TEXT NOT NULL DEFAULT ''"),
    ("extra_dirs_json", "TEXT NOT NULL DEFAULT '[]'"),
    ("serial_writers", "INTEGER NOT NULL DEFAULT 0"),
    ("mcp_profile", "TEXT NOT NULL DEFAULT 'lean'"),
    ("auto_mode", "TEXT NOT NULL DEFAULT 'off'"),
    ("auto_max_rounds", "INTEGER NOT NULL DEFAULT 12"),
    ("auto_compact", "INTEGER NOT NULL DEFAULT 1"),
)
_SEAT_SESSION_COLUMN_MIGRATIONS = (
    ("parent_thread_id", "TEXT NOT NULL DEFAULT ''"),
    ("worktree_path", "TEXT NOT NULL DEFAULT ''"),
    ("last_usage_json", "TEXT NOT NULL DEFAULT '{}'"),
    ("delivered_seqs_json", "TEXT NOT NULL DEFAULT '[]'"),
)
_RUN_COLUMN_MIGRATIONS = (
    ("owner_pid", "INTEGER NOT NULL DEFAULT 0"),
    # Cross-process Stop: any host process may flag a run or specific seats; the owning process cancels them.
    ("cancel_requested", "INTEGER NOT NULL DEFAULT 0"),
    ("cancel_seats_json", "TEXT NOT NULL DEFAULT '[]'"),
    ("attempt_id", "TEXT NOT NULL DEFAULT ''"),
    ("goal_id", "TEXT NOT NULL DEFAULT ''"),
)
_POST_MIGRATION_INDEXES = (
    # Tiny partial index for the hot `status = 'running'` lookups in every snapshot/sidebar poll.
    "CREATE INDEX IF NOT EXISTS idx_runs_running ON runs(room_id) WHERE status = 'running'",
    # Composite tie-breaker indexes eliminating `USE TEMP B-TREE` on every `get_snapshot()` query.
    "CREATE INDEX IF NOT EXISTS idx_runs_room_created_id ON runs(room_id, created_at DESC, run_id)",
    # Scheduler hot-path indexes (polled every 1s + per-room snapshot listing).
    "CREATE INDEX IF NOT EXISTS idx_schedules_status_next ON schedules(status, next_run_at)",
    "CREATE INDEX IF NOT EXISTS idx_schedules_room_created_id ON schedules(room_id, created_at ASC, schedule_id)",
    # Sidebar room listing order without full-table filesort.
    "CREATE INDEX IF NOT EXISTS idx_rooms_list ON rooms(archived ASC, pinned DESC, updated_at DESC)",
    # Pending interaction expiry check (`expire_pending_interactions` runs on every snapshot).
    "CREATE INDEX IF NOT EXISTS idx_pending_interactions_pending_exp ON pending_interactions(expires_at) WHERE status = 'pending'",
    # Per-room goal timeline & lease/dedup cleanup lookups (non-partial `run_id` so SQLite planner always selects it).
    "CREATE INDEX IF NOT EXISTS idx_goals_room_updated_id ON goals(room_id, updated_at DESC, goal_id)",
    "CREATE INDEX IF NOT EXISTS idx_seat_leases_room ON seat_leases(room_id)",
    "DROP INDEX IF EXISTS idx_request_dedup_run",
    "CREATE INDEX IF NOT EXISTS idx_request_dedup_run_all ON request_dedup(run_id)",
)


