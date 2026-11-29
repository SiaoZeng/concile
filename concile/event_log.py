"""SQLite WAL append-only event log, per-seat provider/model/thinking configs, and group-chat projections."""

from __future__ import annotations

import contextlib
import json
import os
import sqlite3
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, Iterator, List, Optional, Sequence, Set

from concile.i18n import normalize_locale, t
from concile.workspace_evidence import capture_rewind_base
from concile.redaction import (
    VALID_EVENT_KINDS,
    extract_file_refs,
    normalize_seat_handle,
    normalize_workspace_path,
    redact_nested,
    redact_text,
    truncate_text,
    validate_id,
)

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


def default_seat_configs() -> List[Dict[str, Any]]:
    """Default seats for brand-new rooms (D3 & C.1: `workspace-edit` ONLY for seats with proven
    enforceable policy + approval bridge; otherwise verified `read-only` or honestly blocked).
    """
    return [
        {
            "handle": "antigravity",
            "label": "Antigravity",
            "provider": "antigravity",
            "model": "gemini-4-neon",
            "effort": "high",
            "access_mode": "read-only",
            "profile": "",
            "enabled": True,
        },
        {
            "handle": "codex",
            "label": "ChatGPT / Codex",
            "provider": "codex",
            "model": "gpt-6.2-sol",
            "effort": "high",
            "access_mode": "read-only",
            "profile": "",
            "enabled": True,
        },
        {
            "handle": "claude",
            "label": "Claude Code",
            "provider": "claude",
            "model": "opus",
            "effort": "high",
            "access_mode": "read-only",
            "profile": "",
            "enabled": False,
        },
        {
            "handle": "hermes",
            "label": "Hermes",
            "provider": "hermes",
            "model": "",
            "effort": "medium",
            "access_mode": "read-only",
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
        if provider not in VALID_PROVIDERS:
            if handle == "codex":
                provider = "codex"
            elif handle == "antigravity":
                provider = "antigravity"
            elif handle == "claude":
                provider = "claude"
            else:
                provider = "hermes"
        access = str(item.get("access_mode") or "read-only").strip().lower()
        if access not in VALID_ACCESS_MODES:
            access = "read-only"
        seen.add(handle)
        cleaned.append(
            {
                "handle": handle,
                "label": redact_text(str(item.get("label") or handle).strip())[:60],
                "provider": provider,
                "model": str(item.get("model") or "").strip()[:120],
                "effort": str(item.get("effort") or "high").strip().lower()[:24],
                "access_mode": access,
                "plan_mode": bool(item.get("plan_mode", False)),
                "profile": str(item.get("profile") or ("default" if provider == "hermes" else "")).strip()[:64],
                "enabled": bool(item.get("enabled", True)),
            }
        )
    return cleaned or default_seat_configs()


def default_data_dir() -> Path:
    env = (os.environ.get("CONCILE_DATA_DIR") or "").strip()
    if env:
        return Path(env).expanduser().resolve()
    # Shared cross-host database so Antigravity, ChatGPT Desktop, Claude Desktop & Hermes stay in sync.
    return (Path.home() / ".concile").resolve()


_BUSY_TIMEOUT_S = 15.0
_POOL_MAX_IDLE = 8
# Streaming partials are merged in memory and flushed to SQLite at most this often per run.
# Same-process snapshots read the in-memory overlay instantly; peer processes (other hosts on
# the shared DB) see updates within one flush interval.
STREAM_FLUSH_INTERVAL = 0.25
_LIVE_IDLE_EVICT_S = 45.0
_STREAMING_PATCH_KEYS = frozenset({"partial_text", "partial_thinking", "activity", "status", "updated_at"})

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
    ("default_access_mode", "TEXT NOT NULL DEFAULT 'full-access'"),
    ("pinned", "INTEGER NOT NULL DEFAULT 0"),
    ("unread", "INTEGER NOT NULL DEFAULT 0"),
    ("archived", "INTEGER NOT NULL DEFAULT 0"),
    ("parent_room_id", "TEXT NOT NULL DEFAULT ''"),
    ("parent_event_seq", "INTEGER NOT NULL DEFAULT 0"),
    ("worktree_enabled", "INTEGER NOT NULL DEFAULT 0"),
    ("primary_writer", "TEXT NOT NULL DEFAULT ''"),
    ("extra_dirs_json", "TEXT NOT NULL DEFAULT '[]'"),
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


def _is_streaming_patch(patch: Dict[str, Any]) -> bool:
    """True when a seat patch only carries high-frequency streaming data (safe to coalesce)."""
    if not patch:
        return True
    for key in patch:
        if key not in _STREAMING_PATCH_KEYS:
            return False
    status = patch.get("status")
    return status is None or status == "streaming"


class EventLog:
    """Thread-safe SQLite WAL store for Concile chat rooms, provider configs, events, and live runs.

    Performance model:
    - Pooled persistent connections (PRAGMAs applied once per connection) instead of
      `connect + PRAGMA + close` per query.
    - Reads never take the in-process write lock (WAL readers run concurrently with writers).
    - Writes use explicit `BEGIN IMMEDIATE` transactions, so read-modify-write sequences are
      atomic across all host processes sharing `~/.concile/concile.db`.
    - Streaming seat partials are merged in memory and flushed at most every
      `STREAM_FLUSH_INTERVAL` seconds per run; status transitions flush immediately.
    - `change_token()` (`PRAGMA data_version` + local counter) lets callers skip unchanged polls.
    """

    def __init__(self, db_path: Optional[Path] = None) -> None:
        if db_path is None:
            data_dir = default_data_dir()
            db_path = data_dir / "concile.db"
        self.db_path = Path(db_path).expanduser()
        # In-process writer serialization (cross-process handled by SQLite locking + busy_timeout).
        self._lock = threading.RLock()
        self._pool_lock = threading.Lock()
        self._idle: List[sqlite3.Connection] = []
        self._open_conns: Set[int] = set()
        self._closed = False
        self._change_cond = threading.Condition()
        self._local_version = 0
        self._last_stream_notify = 0.0
        self._watch_lock = threading.Lock()
        self._watch_conn: Optional[sqlite3.Connection] = None
        self._watch_dv = -1
        self._watch_ts = 0.0
        self._live_lock = threading.Lock()
        self._flush_cond = threading.Condition(self._live_lock)
        self._live_runs: Dict[str, Dict[str, Any]] = {}
        self._flusher: Optional[threading.Thread] = None
        self._closed_live = False
        self._prepare_storage()
        self._ensure_schema()

    # ------------------------------------------------------------------ connections

    def _prepare_storage(self) -> None:
        parent = self.db_path.parent
        parent.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(parent, 0o700)
        except OSError:
            pass
        if self.db_path.is_symlink():
            raise ValueError(f"Refusing symlinked Concile database: {self.db_path}")

    def _new_conn(self) -> sqlite3.Connection:
        if self.db_path.is_symlink():
            raise ValueError(f"Refusing symlinked Concile database: {self.db_path}")
        conn = sqlite3.connect(
            str(self.db_path),
            timeout=_BUSY_TIMEOUT_S,
            isolation_level=None,  # explicit transaction control (BEGIN IMMEDIATE for writes)
            check_same_thread=False,  # pooled across threads; never used concurrently
        )
        conn.row_factory = sqlite3.Row
        conn.execute(f"PRAGMA busy_timeout = {int(_BUSY_TIMEOUT_S * 1000)}")
        conn.execute("PRAGMA synchronous = NORMAL")
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA temp_store = MEMORY")
        conn.execute("PRAGMA cache_size = -8192")
        return conn

    def _connect(self) -> sqlite3.Connection:
        """Backwards-compatible helper returning a fresh, caller-owned connection."""
        return self._new_conn()

    def _acquire(self) -> sqlite3.Connection:
        with self._pool_lock:
            if self._closed:
                raise RuntimeError("Concile EventLog is closed.")
            if self._idle:
                return self._idle.pop()
        conn = self._new_conn()
        with self._pool_lock:
            self._open_conns.add(id(conn))
        return conn

    def _release(self, conn: sqlite3.Connection, *, broken: bool = False) -> None:
        if not broken and conn.in_transaction:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                broken = True
        with self._pool_lock:
            if not broken and not self._closed and len(self._idle) < _POOL_MAX_IDLE:
                self._idle.append(conn)
                return
            self._open_conns.discard(id(conn))
        try:
            conn.close()
        except sqlite3.Error:
            pass

    @contextlib.contextmanager
    def _read(self) -> Iterator[sqlite3.Connection]:
        conn = self._acquire()
        broken = False
        try:
            yield conn
        except sqlite3.Error:
            broken = True
            raise
        finally:
            self._release(conn, broken=broken)

    @contextlib.contextmanager
    def _write(self, guard: Optional[Callable[[sqlite3.Connection], None]] = None) -> Iterator[sqlite3.Connection]:
        with self._write_impl(guard=guard, notify=True) as conn:
            yield conn

    @contextlib.contextmanager
    def _write_quiet(self, guard: Optional[Callable[[sqlite3.Connection], None]] = None) -> Iterator[sqlite3.Connection]:
        """Write transaction that skips in-process `_notify_change()` (for background lease heartbeats)."""
        with self._write_impl(guard=guard, notify=False) as conn:
            yield conn

    @contextlib.contextmanager
    def _write_impl(
        self,
        *,
        guard: Optional[Callable[[sqlite3.Connection], None]] = None,
        notify: bool = True,
    ) -> Iterator[sqlite3.Connection]:
        did_mutate = False
        with self._lock:
            conn = self._acquire()
            broken = False
            try:
                conn.execute("BEGIN IMMEDIATE")
                before_changes = conn.total_changes
                if guard is not None:
                    guard(conn)
                yield conn
                did_mutate = conn.total_changes > before_changes
                conn.execute("COMMIT")
            except BaseException as exc:
                if isinstance(exc, sqlite3.Error):
                    broken = True
                try:
                    if conn.in_transaction:
                        conn.execute("ROLLBACK")
                except sqlite3.Error:
                    broken = True
                raise
            finally:
                self._release(conn, broken=broken)
        if did_mutate:
            # Invalidate cached PRAGMA data_version so the very next change_token() reflects this commit.
            with self._watch_lock:
                self._watch_ts = 0.0
            if notify:
                self._notify_change()

    # ------------------------------------------------------------------ change tracking

    def _notify_change(self, *, min_interval: float = 0.0) -> None:
        with self._change_cond:
            if min_interval > 0.0:
                now = time.monotonic()
                if (now - self._last_stream_notify) < min_interval:
                    return
                self._last_stream_notify = now
            self._local_version += 1
            self._change_cond.notify_all()

    def _data_version(self, *, max_age: float = 0.0) -> int:
        with self._watch_lock:
            now = time.monotonic()
            if max_age > 0.0 and self._watch_dv >= 0 and (now - self._watch_ts) < max_age:
                return self._watch_dv
            try:
                if self._watch_conn is None:
                    if self._closed:
                        return -1
                    self._watch_conn = self._new_conn()
                row = self._watch_conn.execute("PRAGMA data_version").fetchone()
                dv = int(row[0])
                self._watch_dv = dv
                self._watch_ts = now
                return dv
            except sqlite3.Error:
                try:
                    if self._watch_conn is not None:
                        self._watch_conn.close()
                except sqlite3.Error:
                    pass
                self._watch_conn = None
                self._watch_dv = -1
                return -1

    def change_token(self, *, max_dv_age: float = 0.0) -> str:
        """Cheap opaque token that changes whenever ANY process commits or local live state moves."""
        dv = self._data_version(max_age=max_dv_age)
        with self._change_cond:
            lv = self._local_version
        if dv < 0:
            return f"x{time.monotonic_ns()}.{lv}"
        return f"{dv}.{lv}"

    def wait_for_change(self, token: str, timeout: float, *, poll_interval: float = 0.15) -> str:
        """Block up to `timeout` seconds until `change_token()` differs from `token` (long-poll)."""
        deadline = time.monotonic() + max(0.0, float(timeout))
        try:
            token_lv = int(str(token).rsplit(".", 1)[-1])
        except ValueError:
            token_lv = -1
        # Share PRAGMA data_version across concurrent idle long-poll threads so N tabs do not multiply SQLite calls.
        dv_age = max(0.05, min(float(poll_interval) * 0.8, 0.25))
        while True:
            current = self.change_token(max_dv_age=dv_age)
            if current != token:
                return current
            remaining = deadline - time.monotonic()
            if remaining <= 0 or self._closed:
                return current
            with self._change_cond:
                if self._local_version == token_lv:
                    # Local writes wake us instantly; peer-process commits are caught by the shared poll.
                    self._change_cond.wait(min(poll_interval, remaining))

    def close(self) -> None:
        """Flush buffered streaming state and close every pooled connection."""
        try:
            self.flush_live_states()
        except Exception:
            pass
        with self._live_lock:
            self._closed_live = True
            self._flush_cond.notify_all()
        with self._pool_lock:
            self._closed = True
            idle = list(self._idle)
            self._idle.clear()
            self._open_conns.clear()
        for conn in idle:
            try:
                conn.close()
            except sqlite3.Error:
                pass
        with self._watch_lock:
            if self._watch_conn is not None:
                try:
                    self._watch_conn.close()
                except sqlite3.Error:
                    pass
                self._watch_conn = None
        with self._change_cond:
            self._change_cond.notify_all()

    # ------------------------------------------------------------------ schema

    def _ensure_schema(self) -> None:
        with self._lock:
            conn = self._new_conn()
            try:
                try:
                    conn.execute("PRAGMA journal_mode = WAL")
                except sqlite3.OperationalError:
                    pass
                # executescript implicitly commits an existing transaction under Python's
                # legacy sqlite3 transaction control. Begin inside the script instead.
                conn.executescript("BEGIN IMMEDIATE;\n" + _SCHEMA_SQL)
                for table, migrations in (
                    ("rooms", _ROOM_COLUMN_MIGRATIONS),
                    ("seat_sessions", _SEAT_SESSION_COLUMN_MIGRATIONS),
                    ("runs", _RUN_COLUMN_MIGRATIONS),
                    ("goals", (("provider_goal_created_at", "INTEGER"),
                               ("objective_sha256", "TEXT NOT NULL DEFAULT ''"))),
                ):
                    existing = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
                    for col, decl in migrations:
                        if col in existing:
                            continue
                        conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {decl}")
                conn.execute("INSERT OR IGNORE INTO room_worktree_bindings "
                             "SELECT room_id, seat_handle, worktree_path FROM seat_sessions WHERE worktree_path<>''")
                for ddl in _POST_MIGRATION_INDEXES:
                    conn.execute(ddl)
                # These legacy replies came from the writer guard before any turn was submitted.
                # Keep the old request as a receipt; a new chat requires a new request ID.
                for message in (
                    "Choose a primary writer or provision per-seat worktrees before dispatching multiple writers.",
                    "請先指定主要寫入席位或建立各席位的 Git 工作樹，再派送多個寫入工作。",
                    "Vor einem gemeinsamen Schreibauftrag einen Writer auswählen oder Worktrees je Seat anlegen.",
                ):
                    conn.execute(
                        "UPDATE request_dedup SET status='failed', result_json=?, updated_at=? "
                        "WHERE action IN ('send','discuss') AND status='outcome_unknown' "
                        "AND run_id='' AND attempt_id='' AND result_json=?",
                        (json.dumps({"error": message, "reason": "legacy_writer_rejection"}, ensure_ascii=False),
                         time.time(), json.dumps({"error": message}, ensure_ascii=False)),
                    )
                conn.execute("COMMIT")
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()
        try:
            if self.db_path.exists():
                os.chmod(self.db_path, 0o600)
        except OSError:
            pass
        self.reap_orphaned_runs()

    @staticmethod
    def _pid_alive(pid: int) -> bool:
        if pid <= 0:
            return False
        try:
            os.kill(pid, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        except OSError:
            return False

    @staticmethod
    def _summarize_seat_states_status(states: Iterable[Dict[str, Any]]) -> str:
        items = [st for st in states if isinstance(st, dict)]
        if not items:
            return "error"
        ok_count = sum(1 for st in items if st.get("status") == "completed")
        cancel_count = sum(1 for st in items if st.get("status") == "cancelled")
        if ok_count == len(items):
            return "completed"
        if ok_count > 0:
            return "partial_error"
        if cancel_count == len(items):
            return "cancelled"
        return "error"

    @staticmethod
    def _persist_partial_checkpoints_locked(
        conn: sqlite3.Connection,
        *,
        room_id: str,
        round_id: str,
        run_id: str,
        states: Dict[str, Any],
        now: float,
    ) -> bool:
        """Atomically persist deduplicated `system_note` terminal notices / partial checkpoints (D5, I9).

        Persists exactly one visible, redacted terminal note per failed/interrupted/cancelled seat
        even when `partial_text` is empty, so single-seat and multi-seat errors never vanish after `finish_run()`.
        """
        changed = False
        for handle, st in list(states.items()):
            if not isinstance(st, dict):
                continue
            status = str(st.get("status") or "").strip().lower()
            if status == "completed" or st.get("event_id") or st.get("partial_event_id"):
                continue
            raw_partial = str(st.get("partial_text") or "").strip()
            raw_error = str(st.get("error") or "").strip()
            if not raw_partial and status not in ("error", "interrupted", "cancelled") and not raw_error:
                continue
            try:
                norm_handle = normalize_seat_handle(handle)
            except ValueError:
                continue
            existing_rows = conn.execute(
                """
                SELECT event_id, metadata_json FROM events
                WHERE room_id = ? AND kind = 'system_note' AND author_seat = ?
                ORDER BY seq DESC LIMIT 40
                """,
                (room_id, norm_handle),
            ).fetchall()
            existing_eid = ""
            for erow in existing_rows:
                try:
                    em = json.loads(erow["metadata_json"] or "{}")
                except (TypeError, ValueError):
                    em = {}
                if (
                    (em.get("partial_checkpoint") is True or em.get("terminal_notice") is True)
                    and em.get("run_id") == run_id
                    and em.get("seat_handle") == norm_handle
                ):
                    existing_eid = str(erow["event_id"])
                    break
            if existing_eid:
                st["partial_event_id"] = existing_eid
                st["checkpoint_seq"] = int(st.get("checkpoint_seq") or 1)
                states[handle] = st
                changed = True
                continue

            has_partial = bool(raw_partial)
            norm_term_status = status if status in ("error", "interrupted", "cancelled") else ("error" if raw_error else "interrupted")
            if status not in ("completed", "error", "interrupted", "cancelled"):
                st["status"] = norm_term_status
            fallback_msg = raw_error or f"Seat @{norm_handle} ended with status `{norm_term_status}`."
            clean_content = truncate_text(redact_text(raw_partial if has_partial else fallback_msg), MAX_EVENT_CHARS)
            if not clean_content:
                continue
            eid = f"evt_{uuid.uuid4().hex[:10]}"
            meta = redact_nested(
                {
                    "checkpoint_version": 1,
                    "partial_checkpoint": has_partial,
                    "terminal_notice": True,
                    "has_partial_text": has_partial,
                    "run_id": run_id,
                    "seat_handle": norm_handle,
                    "checkpoint_seq": 1,
                    "terminal_status": norm_term_status,
                    "provider": str(st.get("provider") or ""),
                    "model": str(st.get("model") or ""),
                    "error": raw_error[:600],
                }
            )
            conn.execute(
                """
                INSERT INTO events (
                    event_id, room_id, round_id, author_seat, kind,
                    target_seats_json, content, metadata_json, created_at
                )
                VALUES (?, ?, ?, ?, 'system_note', '[]', ?, ?, ?)
                """,
                (
                    eid,
                    room_id,
                    round_id or "",
                    norm_handle,
                    clean_content,
                    json.dumps(meta, ensure_ascii=False),
                    now,
                ),
            )
            conn.execute("UPDATE rooms SET updated_at = ? WHERE room_id = ?", (now, room_id))
            st["partial_event_id"] = eid
            st["checkpoint_seq"] = 1
            states[handle] = st
            changed = True
        return changed

    def list_active_runs(self, *, room_id: Optional[str] = None, limit: Optional[int] = 100) -> List[Dict[str, Any]]:
        """Select current runs before applying an optional display limit."""
        query = "SELECT * FROM runs WHERE status='running'"
        params: List[Any] = []
        if room_id is not None:
            query += " AND room_id=?"
            params.append(validate_id(room_id, "room_id"))
        query += " ORDER BY created_at DESC, run_id"
        if limit is not None:
            query += " LIMIT ?"
            params.append(max(1, min(int(limit), 500)))
        with self._read() as conn:
            rows = conn.execute(query, params).fetchall()
        return [self._overlay_run(self._row_to_run(r)) for r in rows]

    def active_run_summary(self, *, connection: Optional[sqlite3.Connection] = None) -> Dict[str, Any]:
        """Return a bounded status preview and the exact count from the same SQLite snapshot."""
        with self._read() if connection is None else contextlib.nullcontext(connection) as conn:
            rows = conn.execute(
                "SELECT run_id, room_id, mode, status, created_at, COUNT(*) OVER () AS total FROM runs "
                "WHERE status = 'running' ORDER BY created_at DESC LIMIT 100"
            ).fetchall()
        active = [{k: row[k] for k in ("run_id", "room_id", "mode", "status", "created_at")} for row in rows]
        return {"active_runs": active, "active_run_count": rows[0]["total"] if rows else 0}

    def reap_orphaned_runs(self, *, stale_unknown_seconds: float = 2700.0) -> int:
        """Close `running` runs left behind by dead/restarted server processes without touching live peers."""
        now = time.time()
        with self._read() as conn:
            rows = conn.execute(
                "SELECT run_id, owner_pid, created_at FROM runs WHERE status = 'running'"
            ).fetchall()
        dead_ids = []
        for row in rows:
            pid = int(row["owner_pid"] or 0)
            is_dead = (pid > 0 and pid != os.getpid() and not self._pid_alive(pid)) or (
                pid <= 0 and (now - float(row["created_at"] or 0.0)) > stale_unknown_seconds
            )
            if is_dead:
                dead_ids.append(row["run_id"])
        if not dead_ids:
            return 0
        reaped = 0
        with self._write() as conn:
            workflow_columns = {column["name"] for column in conn.execute("PRAGMA table_info(workflows)")}
            for run_id in dead_ids:
                row = conn.execute(
                    "SELECT room_id, round_id, seat_states_json, owner_pid FROM runs WHERE run_id = ? AND status = 'running'",
                    (run_id,),
                ).fetchone()
                if row is None or self._pid_alive(int(row["owner_pid"] or 0)):
                    continue
                try:
                    states = json.loads(row["seat_states_json"] or "{}")
                except (TypeError, ValueError):
                    states = {}
                for handle, st in list(states.items()):
                    if isinstance(st, dict):
                        if st.get("status") in ("queued", "running", "streaming"):
                            st["status"] = "interrupted"
                            st["error"] = t("error.interrupted_restart", self.get_locale() or None)
                            st["activity"] = ""
                            states[handle] = st
                self._persist_partial_checkpoints_locked(
                    conn,
                    room_id=str(row["room_id"]),
                    round_id=str(row["round_id"] or ""),
                    run_id=run_id,
                    states=states,
                    now=now,
                )
                run_status = self._summarize_seat_states_status(states.values())
                # Older workers could exit after all seats replied, leaving a rejected
                # workflow and its run in disagreement. Only settle proven outcomes.
                if run_status == "completed" and "driver_run_id" in workflow_columns:
                    workflow = conn.execute(
                        "SELECT workflow_id, status FROM workflows WHERE room_id = ? AND driver_run_id = ?",
                        (row["room_id"], run_id),
                    ).fetchone()
                    if workflow and workflow["status"] in ("failed", "rejected", "cancelled"):
                        run_status = "cancelled" if workflow["status"] == "cancelled" else "error"
                        receipt = {"room_id": row["room_id"], "round_id": row["round_id"], "run_id": run_id,
                                   "workflow_id": workflow["workflow_id"], "status": run_status}
                        conn.execute(
                            "UPDATE request_dedup SET status = 'failed', result_json = ?, updated_at = ? "
                            "WHERE run_id = ? AND action IN ('send','discuss','workflow_action') "
                            "AND status IN ('reserved','in_flight')",
                            (json.dumps(receipt), now, run_id),
                        )
                conn.execute(
                    "UPDATE runs SET status = ?, seat_states_json = ?, completed_at = ? WHERE run_id = ?",
                    (
                        run_status,
                        json.dumps(redact_nested(states), ensure_ascii=False),
                        now,
                        run_id,
                    ),
                )
                reaped += 1
        if reaped:
            with self._live_lock:
                for run_id in dead_ids:
                    self._live_runs.pop(run_id, None)
        return reaped

    # ------------------------------------------------------------------ row mappers

    @staticmethod
    def _row_to_room(row: sqlite3.Row, *, has_running: bool = False) -> Dict[str, Any]:
        try:
            raw_cfgs = json.loads(row["seat_configs_json"] or "[]")
        except (TypeError, ValueError):
            raw_cfgs = []
        if not raw_cfgs:
            raw_cfgs = default_seat_configs()
            try:
                legacy_active = set(json.loads(row["active_seats_json"] or "[]"))
            except (TypeError, ValueError):
                legacy_active = set()
            if legacy_active:
                for c in raw_cfgs:
                    c["enabled"] = c["handle"] in legacy_active
        seat_configs = sanitize_seat_configs(raw_cfgs)
        active_seats = [c["handle"] for c in seat_configs if c.get("enabled")]
        keys = row.keys()
        extra_dirs: List[str] = []
        if "extra_dirs_json" in keys:
            try:
                raw_ed = json.loads(row["extra_dirs_json"] or "[]")
                if isinstance(raw_ed, list):
                    extra_dirs = [str(p) for p in raw_ed if isinstance(p, str) and p.strip()]
            except (TypeError, ValueError):
                extra_dirs = []
        return {
            "room_id": row["room_id"],
            "title": row["title"],
            "workspace_path": row["workspace_path"],
            "conversation_id": row["conversation_id"],
            "active_seats": active_seats,
            "seat_configs": seat_configs,
            "layout": row["layout"] if row["layout"] in VALID_LAYOUTS else "stream",
            "default_access_mode": row["default_access_mode"] if row["default_access_mode"] in VALID_ACCESS_MODES else "full-access",
            "pinned": bool(row["pinned"]) if "pinned" in keys else False,
            "unread": bool(row["unread"]) if "unread" in keys else False,
            "archived": bool(row["archived"]) if "archived" in keys else False,
            "parent_room_id": str(row["parent_room_id"] or "") if "parent_room_id" in keys else "",
            "parent_event_seq": int(row["parent_event_seq"] or 0) if "parent_event_seq" in keys else 0,
            "worktree_enabled": bool(row["worktree_enabled"]) if "worktree_enabled" in keys else False,
            "primary_writer": str(row["primary_writer"] or "") if "primary_writer" in keys else "",
            "extra_dirs": extra_dirs,
            "has_running": bool(has_running),
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    @staticmethod
    def _row_to_event(row: sqlite3.Row) -> Dict[str, Any]:
        return {
            "seq": row["seq"],
            "event_id": row["event_id"],
            "room_id": row["room_id"],
            "round_id": row["round_id"],
            "author_seat": row["author_seat"],
            "kind": row["kind"],
            "target_seats": json.loads(row["target_seats_json"] or "[]"),
            "content": row["content"],
            "metadata": json.loads(row["metadata_json"] or "{}"),
            "created_at": row["created_at"],
        }

    @staticmethod
    def _row_to_run(row: sqlite3.Row) -> Dict[str, Any]:
        keys = row.keys()
        return {
            "run_id": row["run_id"],
            "room_id": row["room_id"],
            "round_id": row["round_id"],
            "mode": row["mode"],
            "status": row["status"],
            "prompt_preview": row["prompt_preview"],
            "seat_states": json.loads(row["seat_states_json"] or "{}"),
            "dissent": json.loads(row["dissent_json"] or "{}"),
            "goal_id": row["goal_id"] if "goal_id" in keys else "",
            "attempt_id": row["attempt_id"] if "attempt_id" in keys else "",
            "created_at": row["created_at"],
            "completed_at": row["completed_at"],
        }

    @staticmethod
    def _has_running(conn: sqlite3.Connection, rid: str) -> bool:
        return (
            conn.execute(
                "SELECT 1 FROM runs WHERE room_id = ? AND status = 'running' LIMIT 1",
                (rid,),
            ).fetchone()
            is not None
        )

    # ------------------------------------------------------------------ rooms

    def list_rooms(self, limit: int = 80) -> List[Dict[str, Any]]:
        limit = max(1, min(int(limit), 200))
        with self._read() as conn:
            running_ids = {
                r["room_id"]
                for r in conn.execute("SELECT DISTINCT room_id FROM runs WHERE status = 'running'").fetchall()
            }
            rows = conn.execute(
                "SELECT * FROM rooms ORDER BY archived ASC, pinned DESC, updated_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [self._row_to_room(r, has_running=(r["room_id"] in running_ids)) for r in rows]

    def get_room(self, room_id: str) -> Optional[Dict[str, Any]]:
        rid = validate_id(room_id, "room_id")
        if not rid:
            return None
        with self._read() as conn:
            row = conn.execute("SELECT * FROM rooms WHERE room_id = ?", (rid,)).fetchone()
            if not row:
                return None
            has_run = self._has_running(conn, rid)
        return self._row_to_room(row, has_running=has_run)

    def latest_room(self) -> Optional[Dict[str, Any]]:
        with self._read() as conn:
            row = conn.execute("SELECT * FROM rooms ORDER BY updated_at DESC LIMIT 1").fetchone()
            return self._row_to_room(row, has_running=self._has_running(conn, row["room_id"])) if row else None

    @staticmethod
    def assert_room_workspace(conn: sqlite3.Connection, room_id: str, expected_workspace: Optional[str]) -> None:
        if expected_workspace is not None:
            row = conn.execute("SELECT workspace_path FROM rooms WHERE room_id=?", (room_id,)).fetchone()
            if row is None or row[0] != expected_workspace:
                raise ValueError(t("dispatch.app.workspace_changed"))

    def set_plan_mode(self, room_id: str, handles: Sequence[str], enabled: bool) -> None:
        with self._write() as conn:
            row = conn.execute("SELECT * FROM rooms WHERE room_id = ?", (room_id,)).fetchone()
            if row is None:
                raise ValueError(f"Unknown room: {room_id}")
            configs = self._row_to_room(row)["seat_configs"]
            for cfg in configs:
                if cfg["handle"] in handles:
                    cfg["plan_mode"] = bool(enabled)
            conn.execute("UPDATE rooms SET seat_configs_json=?, updated_at=? WHERE room_id=?",
                         (json.dumps(configs, ensure_ascii=False), time.time(), room_id))

    def set_room_flags(
        self,
        room_id: str,
        *,
        pinned: Optional[bool] = None,
        unread: Optional[bool] = None,
        archived: Optional[bool] = None,
    ) -> Optional[Dict[str, Any]]:
        rid = validate_id(room_id, "room_id")
        if not rid:
            return None
        with self._write() as conn:
            row = conn.execute("SELECT * FROM rooms WHERE room_id = ?", (rid,)).fetchone()
            if not row:
                return None
            new_pinned = int(row["pinned"]) if pinned is None else (1 if pinned else 0)
            new_unread = int(row["unread"]) if unread is None else (1 if unread else 0)
            new_archived = int(row["archived"]) if archived is None else (1 if archived else 0)
            if new_archived:
                new_pinned = 0
            conn.execute(
                "UPDATE rooms SET pinned = ?, unread = ?, archived = ? WHERE room_id = ?",
                (new_pinned, new_unread, new_archived, rid),
            )
            updated = conn.execute("SELECT * FROM rooms WHERE room_id = ?", (rid,)).fetchone()
            has_run = self._has_running(conn, rid)
        return self._row_to_room(updated, has_running=has_run)

    def fork_room(
        self,
        source_room_id: str,
        *,
        title: Optional[str] = None,
        layout: Optional[str] = None,
    ) -> Dict[str, Any]:
        src = self.get_room(source_room_id)
        if src is None:
            raise ValueError(f"Unknown room_id: {source_room_id}")
        clean_title = redact_text(str(title or "").strip())[:160] or f"{src['title']} (Split)"
        clean_layout = layout if layout in VALID_LAYOUTS else src["layout"]
        forked = self.create_room(
            title=clean_title,
            workspace_path=src["workspace_path"],
            seat_configs=src["seat_configs"],
            layout=clean_layout,
            default_access_mode=src["default_access_mode"],
        )
        events = self.list_events(src["room_id"], limit=500)
        parent_seq = int(events[-1]["seq"]) if events else 0
        with self._write() as conn:
            conn.execute(
                "UPDATE rooms SET parent_room_id = ?, parent_event_seq = ? WHERE room_id = ?",
                (src["room_id"], parent_seq, forked["room_id"]),
            )
            if events:
                conn.executemany(
                    """
                    INSERT INTO events (
                        event_id, room_id, round_id, author_seat, kind,
                        target_seats_json, content, metadata_json, created_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    [
                        (
                            f"evt_{uuid.uuid4().hex[:10]}",
                            forked["room_id"],
                            ev["round_id"],
                            ev["author_seat"],
                            ev["kind"],
                            json.dumps(ev["target_seats"]),
                            ev["content"],
                            json.dumps(ev["metadata"], ensure_ascii=False),
                            ev["created_at"],
                        )
                        for ev in events
                    ],
                )
        return self.get_room(forked["room_id"]) or forked

    def add_room_dir(self, room_id: str, extra_dir: str) -> Dict[str, Any]:
        """Register an additional workspace directory on a room (`/add-dir`)."""
        rid = validate_id(room_id, "room_id")
        if not rid:
            raise ValueError("`room_id` is required.")
        norm_dir = normalize_workspace_path(extra_dir)
        if not norm_dir or not Path(norm_dir).is_dir():
            raise ValueError(f"Directory does not exist: {extra_dir!r}")
        now = time.time()
        with self._write() as conn:
            row = conn.execute("SELECT * FROM rooms WHERE room_id = ?", (rid,)).fetchone()
            if row is None:
                raise ValueError(f"Unknown room_id: {rid}")
            room = self._row_to_room(row)
            dirs = list(room.get("extra_dirs") or [])
            if norm_dir not in dirs:
                dirs.append(norm_dir)
            conn.execute(
                "UPDATE rooms SET extra_dirs_json = ?, updated_at = ? WHERE room_id = ?",
                (json.dumps(dirs, ensure_ascii=False), now, rid),
            )
            updated = conn.execute("SELECT * FROM rooms WHERE room_id = ?", (rid,)).fetchone()
            return self._row_to_room(updated, has_running=self._has_running(conn, rid))

    def worktree_binding(self, room_id: str, seat: str) -> str:
        with self._read() as conn:
            row = conn.execute("SELECT worktree_path FROM room_worktree_bindings WHERE room_id=? AND seat_handle=?",
                               (room_id, seat)).fetchone()
            return row[0] if row else ""

    @contextlib.contextmanager
    def worktree_change(self, room_id: str) -> Iterator[sqlite3.Connection]:
        # Block concurrent create_run until provisioning/removal and its bindings agree.
        with self._write() as conn:
            if self._has_running(conn, room_id):
                raise ValueError(t("worktree.busy"))
            if conn.execute("SELECT 1 FROM goals WHERE room_id=? AND status NOT IN ('completed','cancelled','failed')",
                            (room_id,)).fetchone():
                raise ValueError(t("worktree.open_goal"))
            yield conn

    def set_room_worktree_enabled(self, room_id: str, enabled: bool, *, primary_writer: str = "",
                                  bindings: Optional[Dict[str, str]] = None,
                                  connection: Optional[sqlite3.Connection] = None) -> Dict[str, Any]:
        rid = validate_id(room_id, "room_id")
        if not rid:
            raise ValueError("`room_id` is required.")
        now = time.time()
        transaction = self.worktree_change(rid) if connection is None else contextlib.nullcontext(connection)
        with transaction as conn:
            old = conn.execute("SELECT worktree_enabled, primary_writer FROM rooms WHERE room_id=?", (rid,)).fetchone()
            if old is None:
                raise ValueError(f"Unknown room_id: {rid}")
            if bool(old[0]) != enabled or old[1] != primary_writer:
                conn.execute("UPDATE seat_sessions SET external_thread_id='', last_projected_seq=0, "
                             "delivered_seqs_json='[]' WHERE room_id=?", (rid,))
            for handle, path in (bindings or {}).items():
                conn.execute("INSERT OR REPLACE INTO room_worktree_bindings VALUES (?, ?, ?)", (rid, handle, path))
                conn.execute(
                    "INSERT INTO seat_sessions (room_id, seat_handle, worktree_path, updated_at) VALUES (?, ?, ?, ?) "
                    "ON CONFLICT(room_id, seat_handle) DO UPDATE SET worktree_path=excluded.worktree_path, "
                    "external_thread_id='', last_projected_seq=0, delivered_seqs_json='[]' "
                    "WHERE seat_sessions.worktree_path<>excluded.worktree_path", (rid, handle, path, now))
            conn.execute(
                "UPDATE rooms SET worktree_enabled=?, primary_writer=?, updated_at=? WHERE room_id=?",
                (int(enabled), primary_writer, now, rid),
            )
            row = conn.execute("SELECT * FROM rooms WHERE room_id = ?", (rid,)).fetchone()
            if row is None:
                raise ValueError(f"Unknown room_id: {rid}")
            return self._row_to_room(row, has_running=self._has_running(conn, rid))

    def rewind_preview(self, room_id: str, target_seq: int, workspace: str) -> Dict[str, Any]:
        with self._read() as conn:
            base = conn.execute(
                "SELECT b.base_head FROM rewind_bases b JOIN events e ON e.seq=b.seq "
                "WHERE e.room_id=? AND e.seq=? AND b.workspace_path=?",
                (room_id, target_seq, workspace),
            ).fetchone()
            row = conn.execute("SELECT COUNT(*), COALESCE(MAX(seq), 0) FROM events WHERE room_id=? AND seq>?",
                               (room_id, target_seq)).fetchone()
        return {"base_head": base[0] if base else "", "count": row[0], "latest": row[1]}

    def rewind_room_events(self, room_id: str, target_seq: int) -> Dict[str, Any]:
        with self._write() as conn:
            return self.rewind_room_events_in_transaction(conn, room_id, max(0, int(target_seq)))

    @staticmethod
    def rewind_room_events_in_transaction(conn: sqlite3.Connection, room_id: str, target_seq: int) -> Dict[str, Any]:
        """Truncate and reset cursors in the same transaction as the user's confirmation."""
        cur = conn.execute("DELETE FROM events WHERE room_id=? AND seq>?", (room_id, target_seq))
        removed = cur.rowcount
        now = time.time()
        conn.execute("UPDATE seat_sessions SET last_projected_seq=MIN(last_projected_seq, ?), "
                     "delivered_seqs_json='[]', updated_at=? WHERE room_id=?", (target_seq, now, room_id))
        conn.execute("UPDATE rooms SET updated_at=? WHERE room_id=?", (now, room_id))
        return {"room_id": room_id, "target_seq": target_seq, "removed_events": removed}

    def export_room_markdown(self, room_id: str, *, last_round_only: bool = False) -> str:
        room = self.get_room(room_id)
        if room is None:
            raise ValueError(f"Unknown room_id: {room_id}")
        events = self.list_events(room_id, limit=500)
        if last_round_only and events:
            last_round = ""
            for ev in reversed(events):
                if ev.get("round_id"):
                    last_round = ev["round_id"]
                    break
            if last_round:
                events = [e for e in events if e.get("round_id") == last_round]
            else:
                events = events[-2:]
        out: List[str] = [f"# {room['title']}"]
        if room["workspace_path"]:
            out.append(f"Workspace: `{room['workspace_path']}`")
        out.append("")
        for ev in events:
            if ev["author_seat"] == "user":
                tgts = ev.get("target_seats") or []
                tpart = f" -> {', '.join('@' + t for t in tgts)}" if tgts else ""
                who = f"User{tpart}"
            else:
                m = str((ev.get("metadata") or {}).get("model") or "").strip()
                who = f"@{ev['author_seat']} ({m})" if m else f"@{ev['author_seat']}"
            out.append(f"## {who}\n\n{ev['content']}\n")
        return "\n".join(out).strip()

    def ensure_room(
        self,
        *,
        room_id: Optional[str] = None,
        title: Optional[str] = None,
        workspace_path: Optional[str] = None,
        seat_configs: Optional[Sequence[Dict[str, Any]]] = None,
        layout: Optional[str] = None,
        default_access_mode: Optional[str] = None,
    ) -> Dict[str, Any]:
        rid = validate_id(room_id, "room_id")
        ws = normalize_workspace_path(workspace_path) if workspace_path is not None else None
        clean_title = redact_text(str(title or "").strip())[:160]
        clean_layout = layout if layout in VALID_LAYOUTS else None
        clean_access = default_access_mode if default_access_mode in VALID_ACCESS_MODES else None
        clean_cfgs = sanitize_seat_configs(seat_configs) if seat_configs is not None else None

        with self._write() as conn:
            existing: Optional[sqlite3.Row] = None
            if rid:
                existing = conn.execute("SELECT * FROM rooms WHERE room_id = ?", (rid,)).fetchone()
            else:
                existing = conn.execute("SELECT * FROM rooms ORDER BY updated_at DESC LIMIT 1").fetchone()

            now = time.time()
            if existing is not None:
                room = self._row_to_room(existing)
                new_title = clean_title or room["title"]
                new_ws = room["workspace_path"] if ws is None else ws
                if new_ws != room["workspace_path"]:
                    if (self._has_running(conn, room["room_id"]) or room.get("worktree_enabled") or conn.execute(
                        "SELECT 1 FROM goals WHERE room_id=? AND status NOT IN ('completed','cancelled','failed') LIMIT 1",
                        (room["room_id"],),
                    ).fetchone()):
                        raise ValueError(t("dispatch.app.workspace_busy"))
                    conn.execute("DELETE FROM seat_sessions WHERE room_id=?", (room["room_id"],))
                    conn.execute("UPDATE rooms SET extra_dirs_json='[]' WHERE room_id=?", (room["room_id"],))
                new_cfgs = clean_cfgs if clean_cfgs is not None else room["seat_configs"]
                new_active = [c["handle"] for c in new_cfgs if c.get("enabled")]
                new_layout = clean_layout or room["layout"]
                new_access = clean_access or room["default_access_mode"]
                conn.execute(
                    """
                    UPDATE rooms
                    SET title = ?, workspace_path = ?, active_seats_json = ?, seat_configs_json = ?,
                        layout = ?, default_access_mode = ?, updated_at = ?
                    WHERE room_id = ?
                    """,
                    (
                        new_title,
                        new_ws,
                        json.dumps(new_active),
                        json.dumps(new_cfgs, ensure_ascii=False),
                        new_layout,
                        new_access,
                        now,
                        room["room_id"],
                    ),
                )
                row = conn.execute("SELECT * FROM rooms WHERE room_id = ?", (room["room_id"],)).fetchone()
                has_run = self._has_running(conn, room["room_id"])
                return self._row_to_room(row, has_running=has_run)

            new_rid = rid or f"room_{uuid.uuid4().hex[:8]}"
            final_ws = ws or ""
            final_title = clean_title or (Path(final_ws).name if final_ws else t("room.default_title", self._get_meta_conn(conn, "ui_locale") or None))
            final_cfgs = clean_cfgs or default_seat_configs()
            final_active = [c["handle"] for c in final_cfgs if c.get("enabled")]
            conn.execute(
                """
                INSERT INTO rooms (
                    room_id, title, workspace_path, conversation_id, active_seats_json,
                    seat_configs_json, layout, default_access_mode, created_at, updated_at
                )
                VALUES (?, ?, ?, '', ?, ?, ?, ?, ?, ?)
                """,
                (
                    new_rid,
                    final_title,
                    final_ws,
                    json.dumps(final_active),
                    json.dumps(final_cfgs, ensure_ascii=False),
                    clean_layout or "stream",
                    clean_access or "read-only",
                    now,
                    now,
                ),
            )
            row = conn.execute("SELECT * FROM rooms WHERE room_id = ?", (new_rid,)).fetchone()
            return self._row_to_room(row)

    def create_room(
        self,
        *,
        title: Optional[str] = None,
        workspace_path: Optional[str] = None,
        seat_configs: Optional[Sequence[Dict[str, Any]]] = None,
        layout: str = "stream",
        default_access_mode: str = "read-only",
    ) -> Dict[str, Any]:
        new_rid = f"room_{uuid.uuid4().hex[:8]}"
        return self.ensure_room(
            room_id=new_rid,
            title=title or t("room.default_title", self.get_locale() or None),
            workspace_path=workspace_path or "",
            seat_configs=seat_configs or default_seat_configs(),
            layout=layout,
            default_access_mode=default_access_mode,
        )

    # ------------------------------------------------------------------ metadata / locale

    @staticmethod
    def _get_meta_conn(conn: sqlite3.Connection, key: str) -> str:
        row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return str(row["value"]) if row is not None else ""

    def get_meta(self, key: str, default: str = "") -> str:
        clean_key = str(key or "").strip()[:64]
        if not clean_key:
            return default
        with self._read() as conn:
            val = self._get_meta_conn(conn, clean_key)
        return val if val != "" else default

    def set_meta(self, key: str, value: str) -> str:
        clean_key = str(key or "").strip()[:64]
        if not clean_key:
            raise ValueError("meta key must be non-empty")
        clean_val = str(value or "").strip()[:256]
        now = time.time()
        with self._write() as conn:
            conn.execute(
                """
                INSERT INTO meta (key, value, updated_at) VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
                """,
                (clean_key, clean_val, now),
            )
        return clean_val

    def get_locale(self) -> str:
        """Return persisted cross-host UI locale (`en`, `zh-TW`, `de`) or `''` if unset."""
        raw = self.get_meta("ui_locale", "")
        return normalize_locale(raw) or ""

    def set_locale(self, locale: str) -> str:
        """Validate and persist UI locale across all host surfaces sharing `concile.db`."""
        norm = normalize_locale(locale)
        if not norm:
            raise ValueError(f"Unsupported locale: {locale!r}")
        return self.set_meta("ui_locale", norm)

    def delete_room(self, room_id: str) -> bool:
        rid = validate_id(room_id, "room_id")
        if not rid:
            return False
        with self._write() as conn:
            conn.execute("DELETE FROM seat_leases WHERE room_id = ?", (rid,))
            cur = conn.execute("DELETE FROM rooms WHERE room_id = ?", (rid,))
            deleted = cur.rowcount > 0
        if deleted:
            with self._live_lock:
                # Runs cascade-deleted with the room: drop their buffered streaming state too.
                for run_id in [k for k, e in self._live_runs.items() if e.get("room_id") == rid]:
                    self._live_runs.pop(run_id, None)
        return deleted

    def clear_seat_session(self, room_id: str, seat_handle: str, *, guard=None) -> None:
        rid = validate_id(room_id, "room_id")
        if not rid:
            return
        handle = normalize_seat_handle(seat_handle)
        with self._write(guard) as conn:
            conn.execute(
                "DELETE FROM seat_sessions WHERE room_id = ? AND seat_handle = ?",
                (rid, handle),
            )

    def clear_seat_sessions(self, room_id: str) -> None:
        rid = validate_id(room_id, "room_id")
        if not rid:
            return
        with self._write() as conn:
            conn.execute("DELETE FROM seat_sessions WHERE room_id = ?", (rid,))

    # ------------------------------------------------------------------ events

    def append_event(
        self,
        room_id: str,
        *,
        guard: Optional[Callable[[sqlite3.Connection], None]] = None,
        author_seat: str,
        kind: str,
        content: str,
        round_id: str = "",
        target_seats: Optional[Sequence[str]] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        rid = validate_id(room_id, "room_id")
        if not rid:
            raise ValueError("`room_id` is required.")
        author = normalize_seat_handle(author_seat)
        clean_kind = str(kind or "").strip().lower()
        if clean_kind not in VALID_EVENT_KINDS:
            raise ValueError(f"Invalid event kind {kind!r}. Valid: {sorted(VALID_EVENT_KINDS)}")
        clean_round = (validate_id(round_id, "round_id") or "") if round_id else ""
        clean_content = truncate_text(redact_text(str(content or "").strip()), MAX_EVENT_CHARS)
        if not clean_content:
            raise ValueError("Event `content` must be non-empty.")

        targets: List[str] = []
        if target_seats:
            for t in target_seats:
                targets.append(normalize_seat_handle(t))

        meta: Dict[str, Any] = redact_nested(dict(metadata or {}))
        room = self.get_room(rid)
        if room is None:
            raise ValueError(f"Unknown room_id: {rid}")

        if "file_refs" not in meta:
            refs = extract_file_refs(clean_content, room.get("workspace_path", ""))
            if refs:
                meta["file_refs"] = refs

        workspace = str(room.get("workspace_path") or "")
        # `system_note` events (slash control/status replies, checkpoints) are never rewind anchors;
        # skipping `capture_rewind_base()` avoids 2 synchronous git subprocesses per note.
        base = capture_rewind_base(workspace) if clean_kind != "system_note" else None
        eid = f"evt_{uuid.uuid4().hex[:10]}"
        now = time.time()
        with self._write(guard) as conn:
            cur = conn.execute(
                """
                INSERT INTO events (event_id, room_id, round_id, author_seat, kind, target_seats_json, content, metadata_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    eid,
                    rid,
                    clean_round,
                    author,
                    clean_kind,
                    json.dumps(targets),
                    clean_content,
                    json.dumps(meta, ensure_ascii=False),
                    now,
                ),
            )
            if base:
                conn.execute("INSERT INTO rewind_bases VALUES (?, ?, ?)", (cur.lastrowid, workspace, base))
            conn.execute("UPDATE rooms SET updated_at = ? WHERE room_id = ?", (now, rid))
            row = conn.execute("SELECT * FROM events WHERE seq = ?", (cur.lastrowid,)).fetchone()
        return self._row_to_event(row)

    def list_events(self, room_id: str, *, after_seq: int = 0, limit: int = 200) -> List[Dict[str, Any]]:
        rid = validate_id(room_id, "room_id")
        if not rid:
            return []
        after = max(0, int(after_seq))
        lim = max(1, min(int(limit), 500))
        with self._read() as conn:
            if after > 0:
                rows = conn.execute(
                    "SELECT * FROM events WHERE room_id = ? AND seq > ? ORDER BY seq ASC LIMIT ?",
                    (rid, after, lim),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT * FROM (
                        SELECT * FROM events WHERE room_id = ? ORDER BY seq DESC LIMIT ?
                    ) ORDER BY seq ASC
                    """,
                    (rid, lim),
                ).fetchall()
        return [self._row_to_event(r) for r in rows]

    # ------------------------------------------------------------------ seat sessions

    @staticmethod
    def _row_to_session(row: sqlite3.Row) -> Dict[str, Any]:
        keys = row.keys()
        delivered_raw = row["delivered_seqs_json"] if "delivered_seqs_json" in keys else "[]"
        try:
            delivered_seqs = sorted({int(x) for x in json.loads(delivered_raw or "[]") if int(x) > 0})
        except (TypeError, ValueError):
            delivered_seqs = []
        usage_raw = row["last_usage_json"] if "last_usage_json" in keys else "{}"
        try:
            last_usage = json.loads(usage_raw or "{}")
            if not isinstance(last_usage, dict):
                last_usage = {}
        except (TypeError, ValueError):
            last_usage = {}
        return {
            "room_id": row["room_id"],
            "seat_handle": row["seat_handle"],
            "external_thread_id": row["external_thread_id"],
            "transport": row["transport"],
            "last_projected_seq": row["last_projected_seq"],
            "delivered_seqs": delivered_seqs,
            "parent_thread_id": str(row["parent_thread_id"] or "") if "parent_thread_id" in keys else "",
            "worktree_path": str(row["worktree_path"] or "") if "worktree_path" in keys else "",
            "last_usage": last_usage,
            "updated_at": row["updated_at"],
        }

    def update_seat_session_meta(
        self,
        room_id: str,
        seat_handle: str,
        *,
        guard: Optional[Callable[[sqlite3.Connection], None]] = None,
        parent_thread_id: Optional[str] = None,
        worktree_path: Optional[str] = None,
        last_usage: Optional[Dict[str, Any]] = None,
    ) -> Optional[Dict[str, Any]]:
        """Update additive metadata columns (`parent_thread_id`, `worktree_path`, `last_usage_json`) on a seat session."""
        rid = validate_id(room_id, "room_id")
        if not rid:
            return None
        handle = normalize_seat_handle(seat_handle)
        now = time.time()
        with self._write(guard) as conn:
            cur = conn.execute(
                "SELECT * FROM seat_sessions WHERE room_id = ? AND seat_handle = ?",
                (rid, handle),
            ).fetchone()
            if cur is None:
                conn.execute(
                    """
                    INSERT INTO seat_sessions (
                        room_id, seat_handle, external_thread_id, transport, last_projected_seq,
                        parent_thread_id, worktree_path, last_usage_json, updated_at
                    )
                    VALUES (?, ?, '', '', 0, ?, ?, ?, ?)
                    """,
                    (
                        rid,
                        handle,
                        str(parent_thread_id or ""),
                        str(worktree_path or ""),
                        json.dumps(redact_nested(last_usage or {}), ensure_ascii=False),
                        now,
                    ),
                )
            else:
                keys = cur.keys()
                new_parent = str(parent_thread_id) if parent_thread_id is not None else (str(cur["parent_thread_id"] or "") if "parent_thread_id" in keys else "")
                new_wt = str(worktree_path) if worktree_path is not None else (str(cur["worktree_path"] or "") if "worktree_path" in keys else "")
                new_usage = (
                    json.dumps(redact_nested(last_usage), ensure_ascii=False)
                    if last_usage is not None
                    else (str(cur["last_usage_json"] or "{}") if "last_usage_json" in keys else "{}")
                )
                conn.execute(
                    """
                    UPDATE seat_sessions
                    SET parent_thread_id = ?, worktree_path = ?, last_usage_json = ?, updated_at = ?
                    WHERE room_id = ? AND seat_handle = ?
                    """,
                    (new_parent, new_wt, new_usage, now, rid, handle),
                )
            row = conn.execute(
                "SELECT * FROM seat_sessions WHERE room_id = ? AND seat_handle = ?",
                (rid, handle),
            ).fetchone()
        return self._row_to_session(row) if row else None

    def get_seat_session(self, room_id: str, seat_handle: str) -> Optional[Dict[str, Any]]:
        rid = validate_id(room_id, "room_id")
        handle = normalize_seat_handle(seat_handle)
        if not rid:
            return None
        with self._read() as conn:
            row = conn.execute(
                "SELECT * FROM seat_sessions WHERE room_id = ? AND seat_handle = ?",
                (rid, handle),
            ).fetchone()
        return self._row_to_session(row) if row else None

    def list_seat_sessions(self, room_id: str) -> Dict[str, Dict[str, Any]]:
        rid = validate_id(room_id, "room_id")
        if not rid:
            return {}
        with self._read() as conn:
            rows = conn.execute("SELECT * FROM seat_sessions WHERE room_id = ?", (rid,)).fetchall()
        return {row["seat_handle"]: self._row_to_session(row) for row in rows}

    def upsert_seat_session(
        self,
        room_id: str,
        seat_handle: str,
        *,
        guard: Optional[Callable[[sqlite3.Connection], None]] = None,
        external_thread_id: Optional[str] = None,
        transport: Optional[str] = None,
        last_projected_seq: Optional[int] = None,
    ) -> Dict[str, Any]:
        rid = validate_id(room_id, "room_id")
        if not rid:
            raise ValueError("`room_id` is required.")
        handle = normalize_seat_handle(seat_handle)
        now = time.time()
        with self._write(guard) as conn:
            cur = conn.execute(
                "SELECT * FROM seat_sessions WHERE room_id = ? AND seat_handle = ?",
                (rid, handle),
            ).fetchone()
            old_tid = cur["external_thread_id"] if cur else ""
            old_tr = cur["transport"] if cur else ""
            old_seq = cur["last_projected_seq"] if cur else 0
            cand_tid = "" if external_thread_id is None else str(external_thread_id).strip()
            new_tid = cand_tid or old_tid
            cand_tr = "" if transport is None else str(transport).strip()
            new_tr = cand_tr or old_tr
            new_seq = old_seq if last_projected_seq is None else max(old_seq, int(last_projected_seq))
            conn.execute(
                """
                INSERT INTO seat_sessions (room_id, seat_handle, external_thread_id, transport, last_projected_seq, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(room_id, seat_handle) DO UPDATE SET
                    external_thread_id = excluded.external_thread_id,
                    transport = excluded.transport,
                    last_projected_seq = excluded.last_projected_seq,
                    updated_at = excluded.updated_at
                """,
                (rid, handle, new_tid, new_tr, new_seq, now),
            )
        return {
            "room_id": rid,
            "seat_handle": handle,
            "external_thread_id": new_tid,
            "transport": new_tr,
            "last_projected_seq": new_seq,
            "updated_at": now,
        }

    def acknowledge_delivered_events(
        self,
        room_id: str,
        seat_handle: str,
        seqs: Sequence[int],
        *,
        guard: Optional[Callable[[sqlite3.Connection], None]] = None,
        connection: Optional[sqlite3.Connection] = None,
        external_thread_id: Optional[str] = None,
        transport: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Record ONLY confirmed delivered event seqs for `seat_handle` without skipping parallel peer events (I7).

        Maintains `last_projected_seq` strictly as a contiguous watermark over non-decision room events:
        any gap (e.g. a concurrent peer event written while this seat was thinking) halts watermark
        advancement while storing acknowledged higher seqs in `delivered_seqs_json` so they are never
        re-injected and parallel events are never skipped.
        """
        rid = validate_id(room_id, "room_id")
        if not rid:
            raise ValueError("`room_id` is required.")
        handle = normalize_seat_handle(seat_handle)
        ack_set = {int(s) for s in (seqs or []) if int(s) > 0}
        now = time.time()
        transaction = self._write() if connection is None else contextlib.nullcontext(connection)
        with transaction as conn:
            if guard is not None:
                guard(conn)
            cur = conn.execute(
                "SELECT * FROM seat_sessions WHERE room_id = ? AND seat_handle = ?",
                (rid, handle),
            ).fetchone()
            old_tid = str(cur["external_thread_id"]) if cur else ""
            old_tr = str(cur["transport"]) if cur else ""
            old_watermark = int(cur["last_projected_seq"]) if cur else 0
            try:
                old_delivered = {
                    int(x)
                    for x in json.loads((cur["delivered_seqs_json"] if cur and "delivered_seqs_json" in cur.keys() else "[]") or "[]")
                    if int(x) > old_watermark
                }
            except (TypeError, ValueError):
                old_delivered = set()

            merged = {s for s in (old_delivered | ack_set) if s > old_watermark}
            # Compact contiguous watermark forward ONLY across room events already confirmed delivered (or decisions).
            rows = conn.execute(
                "SELECT seq, kind FROM events WHERE room_id = ? AND seq > ? ORDER BY seq ASC",
                (rid, old_watermark),
            ).fetchall()
            new_watermark = old_watermark
            for erow in rows:
                s = int(erow["seq"])
                if erow["kind"] == "decision" or s in merged:
                    new_watermark = s
                else:
                    break
            remaining = sorted(s for s in merged if s > new_watermark)[-250:]

            new_tid = (str(external_thread_id).strip() if external_thread_id is not None else "") or old_tid
            new_tr = (str(transport).strip() if transport is not None else "") or old_tr
            conn.execute(
                """
                INSERT INTO seat_sessions (
                    room_id, seat_handle, external_thread_id, transport,
                    last_projected_seq, delivered_seqs_json, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(room_id, seat_handle) DO UPDATE SET
                    external_thread_id = excluded.external_thread_id,
                    transport = excluded.transport,
                    last_projected_seq = excluded.last_projected_seq,
                    delivered_seqs_json = excluded.delivered_seqs_json,
                    updated_at = excluded.updated_at
                """,
                (rid, handle, new_tid, new_tr, new_watermark, json.dumps(remaining), now),
            )
        return {
            "room_id": rid,
            "seat_handle": handle,
            "external_thread_id": new_tid,
            "transport": new_tr,
            "last_projected_seq": new_watermark,
            "delivered_seqs": remaining,
            "updated_at": now,
        }

    # ------------------------------------------------------------------ runs

    def create_run(
        self,
        *,
        room_id: str,
        run_id: Optional[str] = None,
        round_id: str,
        mode: str,
        prompt_preview: str,
        seat_configs: Sequence[Dict[str, Any]],
        goal_id: str = "",
        attempt_id: str = "",
        expected_workspace: Optional[str] = None,
    ) -> Dict[str, Any]:
        rid = validate_id(room_id, "room_id")
        if not rid:
            raise ValueError("`room_id` is required.")
        clean_mode = str(mode or "chat").strip().lower()
        if clean_mode not in VALID_CHAT_MODES:
            clean_mode = "chat"
        clean_goal_id = (validate_id(goal_id, "goal_id") or "") if goal_id else ""
        clean_attempt_id = (validate_id(attempt_id, "attempt_id") or "") if attempt_id else ""
        run_id = validate_id(run_id, "run_id") if run_id else f"run_{uuid.uuid4().hex[:10]}"
        now = time.time()
        seat_states = {
            cfg["handle"]: {
                "status": "queued",
                "provider": cfg.get("provider", ""),
                "label": cfg.get("label", cfg["handle"]),
                "model": cfg.get("model", ""),
                "effort": cfg.get("effort", ""),
                "access_mode": cfg.get("access_mode", ""),
                "partial_text": "",
                "partial_thinking": "",
                "activity": "",
                "transport": "",
                "thread_id": "",
                "event_id": "",
                "error": "",
                "duration_ms": 0,
                "updated_at": now,
            }
            for cfg in seat_configs
        }
        with self._write() as conn:
            self.assert_room_workspace(conn, rid, expected_workspace)
            conn.execute(
                """
                INSERT INTO runs (
                    run_id, room_id, round_id, mode, status, prompt_preview,
                    seat_states_json, dissent_json, created_at, completed_at,
                    owner_pid, attempt_id, goal_id
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?)
                """,
                (
                    run_id,
                    rid,
                    round_id,
                    clean_mode,
                    "running",
                    redact_text(prompt_preview)[:300],
                    json.dumps(seat_states, ensure_ascii=False),
                    json.dumps({"detected": False, "notes": []}),
                    now,
                    os.getpid(),
                    clean_attempt_id,
                    clean_goal_id,
                ),
            )
            row = conn.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
        return self._row_to_run(row)

    # -- buffered live seat states

    def _load_live_entry(self, run_id: str) -> Optional[Dict[str, Any]]:
        with self._read() as conn:
            row = conn.execute(
                "SELECT room_id, seat_states_json FROM runs WHERE run_id = ? AND status = 'running'", (run_id,)
            ).fetchone()
        if not row:
            return None
        try:
            states = json.loads(row["seat_states_json"] or "{}")
        except (TypeError, ValueError):
            states = {}
        if not isinstance(states, dict):
            states = {}
        return {
            "room_id": row["room_id"],
            "states": states,
            "version": 0,
            "flushed_version": 0,
            "dirty": False,
            "last_flush": 0.0,
            "last_touch": time.monotonic(),
            "red_version": -1,
            "red_states": {},
            "flush_lock": threading.Lock(),
        }

    def update_run_seat(self, run_id: str, seat_handle: str, patch: Dict[str, Any]) -> None:
        """Merge a seat patch. Streaming partials coalesce in memory; transitions flush immediately."""
        handle = normalize_seat_handle(seat_handle)
        clean_patch = dict(patch or {})
        clean_patch["updated_at"] = time.time()
        coalesce = _is_streaming_patch(patch or {})

        with self._live_lock:
            entry = self._live_runs.get(run_id)
        if entry is None:
            loaded = self._load_live_entry(run_id)
            if loaded is None:
                return
            with self._live_lock:
                entry = self._live_runs.setdefault(run_id, loaded)

        flush_now = False
        with self._live_lock:
            cur_entry = self._live_runs.get(run_id)
            if cur_entry is None:
                self._live_runs[run_id] = entry
            else:
                entry = cur_entry
            cur = entry["states"].get(handle)
            if not isinstance(cur, dict):
                cur = {}
            # Monotonic terminal-status guard: a late streaming/activity callback MUST NEVER
            # overwrite a terminal seat state (`completed`/`error`/`interrupted`/`cancelled`)
            # back to `streaming` / `running` / `queued`.
            cur_status = str(cur.get("status") or "").strip().lower()
            patch_status = str(clean_patch.get("status") or "").strip().lower()
            if cur_status in ("completed", "error", "interrupted", "cancelled") and (
                coalesce or patch_status in ("streaming", "running", "queued")
            ):
                return
            cur.update(clean_patch)
            if isinstance(cur.get("partial_text"), str):
                cur["partial_text"] = truncate_text(cur["partial_text"], MAX_ADAPTER_RESPONSE_CHARS)
            if isinstance(cur.get("partial_thinking"), str):
                cur["partial_thinking"] = truncate_text(cur["partial_thinking"], 16_000)
            entry["states"][handle] = cur
            entry["version"] += 1
            entry["dirty"] = True
            entry["last_touch"] = time.monotonic()
            if not coalesce:
                flush_now = True
            else:
                # Never block adapter stdout-reader threads with synchronous DB flushes;
                # hand periodic streaming persistence strictly to `concile-db-flusher`.
                self._ensure_flusher_locked()
                self._flush_cond.notify_all()
        self._notify_change(min_interval=0.05 if coalesce else 0.0)
        if flush_now:
            self._flush_run(run_id)

    def record_provider_send(self, run_id, seat_handle, method, thread_id, guard) -> None:
        """Persist the pre-send marker and require the running seat and all fences to still match."""
        marker = {"method": method, "thread_id": thread_id}
        self.update_run_seat(run_id, seat_handle, {"provider_send": marker})
        with self._read() as conn:
            guard(conn)
            row = conn.execute("SELECT seat_states_json FROM runs WHERE run_id=? AND status='running'",
                               (run_id,)).fetchone()
            if not row or json.loads(row["seat_states_json"]).get(seat_handle, {}).get("provider_send") != marker:
                raise RuntimeError("The provider send could not be recorded on the active run")

    def _ensure_flusher_locked(self) -> None:
        if self._flusher is None or not self._flusher.is_alive():
            self._flusher = threading.Thread(target=self._flush_loop, daemon=True, name="concile-db-flusher")
            self._flusher.start()

    def _flush_loop(self) -> None:
        idle_since = time.monotonic()
        while True:
            due: List[str] = []
            with self._live_lock:
                if getattr(self, "_closed_live", False):
                    return
                now = time.monotonic()
                next_wait: Optional[float] = None
                for rid, e in list(self._live_runs.items()):
                    if e["dirty"]:
                        wait = e["last_flush"] + STREAM_FLUSH_INTERVAL - now
                        if wait <= 0:
                            due.append(rid)
                        else:
                            next_wait = wait if next_wait is None else min(next_wait, wait)
                    elif now - e["last_touch"] > _LIVE_IDLE_EVICT_S:
                        # Finished/abandoned runs: drop clean buffers so memory never grows unbounded.
                        self._live_runs.pop(rid, None)
                if not due:
                    if next_wait is None:
                        if not self._live_runs and now - idle_since > 10.0:
                            self._flusher = None
                            return
                        self._flush_cond.wait(timeout=2.0)
                    else:
                        self._flush_cond.wait(timeout=next_wait)
                    continue
                idle_since = now
            for rid in due:
                try:
                    self._flush_run(rid)
                except Exception:
                    time.sleep(0.05)

    def _flush_run(self, run_id: str, conn: Optional[sqlite3.Connection] = None) -> bool:
        with self._live_lock:
            entry = self._live_runs.get(run_id)
        if entry is None:
            return False
        with entry["flush_lock"]:
            with self._live_lock:
                if not entry["dirty"]:
                    return False
                snapshot = {h: dict(st) if isinstance(st, dict) else st for h, st in entry["states"].items()}
                version = entry["version"]
                entry["dirty"] = False
                entry["last_flush"] = time.monotonic()
            try:
                payload = json.dumps(redact_nested(snapshot), ensure_ascii=False)
                if conn is not None:
                    conn.execute("UPDATE runs SET seat_states_json = ? WHERE run_id = ? AND status = 'running'", (payload, run_id))
                else:
                    with self._write() as wconn:
                        wconn.execute("UPDATE runs SET seat_states_json = ? WHERE run_id = ? AND status = 'running'", (payload, run_id))
            except BaseException:
                with self._live_lock:
                    entry["dirty"] = True
                raise
            with self._live_lock:
                entry["flushed_version"] = max(entry["flushed_version"], version)
        return True

    def flush_live_states(self) -> None:
        """Force-write every buffered streaming state (used by shutdown and tests)."""
        with self._live_lock:
            run_ids = [rid for rid, e in self._live_runs.items() if e["dirty"]]
        for rid in run_ids:
            try:
                self._flush_run(rid)
            except Exception:
                pass

    def _overlay_run(self, run: Dict[str, Any]) -> Dict[str, Any]:
        if run["status"] != "running":
            return run
        with self._live_lock:
            entry = self._live_runs.get(run["run_id"])
            if entry is None:
                return run
            if entry["red_version"] == entry["version"]:
                run["seat_states"] = {h: dict(st) if isinstance(st, dict) else st for h, st in entry["red_states"].items()}
                return run
            version = entry["version"]
            raw_copy = {h: dict(st) if isinstance(st, dict) else st for h, st in entry["states"].items()}
        # Run heavy redaction OUTSIDE `_live_lock` so streaming writers never stall on polls.
        red_copy = redact_nested(raw_copy)
        with self._live_lock:
            cur_entry = self._live_runs.get(run["run_id"])
            if cur_entry is entry and entry["version"] == version:
                entry["red_states"] = red_copy
                entry["red_version"] = version
        run["seat_states"] = {h: dict(st) if isinstance(st, dict) else st for h, st in red_copy.items()}
        return run

    def finish_run(
        self,
        run_id: str,
        *,
        status: str,
        dissent: Optional[Dict[str, Any]] = None,
    ) -> Optional[Dict[str, Any]]:
        now = time.time()
        with self._live_lock:
            entry = self._live_runs.get(run_id)
        flush_lock = entry["flush_lock"] if entry is not None else contextlib.nullcontext()
        with flush_lock:
            with self._write() as conn:
                if entry is not None:
                    with self._live_lock:
                        entry["dirty"] = True
                    self._flush_run_locked(run_id, entry, conn)
                cur_row = conn.execute(
                    "SELECT room_id, round_id, seat_states_json FROM runs WHERE run_id = ? AND status = 'running'",
                    (run_id,),
                ).fetchone()
                if cur_row is not None:
                    try:
                        states = json.loads(cur_row["seat_states_json"] or "{}")
                    except (TypeError, ValueError):
                        states = {}
                    if isinstance(states, dict) and self._persist_partial_checkpoints_locked(
                        conn,
                        room_id=str(cur_row["room_id"]),
                        round_id=str(cur_row["round_id"] or ""),
                        run_id=run_id,
                        states=states,
                        now=now,
                    ):
                        conn.execute(
                            "UPDATE runs SET seat_states_json = ? WHERE run_id = ? AND status = 'running'",
                            (json.dumps(redact_nested(states), ensure_ascii=False), run_id),
                        )
                conn.execute(
                    "UPDATE runs SET status = ?, dissent_json = ?, completed_at = ? WHERE run_id = ? AND status = 'running'",
                    (
                        status,
                        json.dumps(redact_nested(dissent or {"detected": False, "notes": []}), ensure_ascii=False),
                        now,
                        run_id,
                    ),
                )
                row = conn.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
            with self._live_lock:
                if self._live_runs.get(run_id) is entry:
                    self._live_runs.pop(run_id, None)
        return self._row_to_run(row) if row else None

    def _flush_run_locked(self, run_id: str, entry: Dict[str, Any], conn: sqlite3.Connection) -> None:
        """Write buffered states inside an existing transaction (caller holds entry flush_lock)."""
        with self._live_lock:
            snapshot = {h: dict(st) if isinstance(st, dict) else st for h, st in entry["states"].items()}
            entry["dirty"] = False
            entry["last_flush"] = time.monotonic()
        payload = json.dumps(redact_nested(snapshot), ensure_ascii=False)
        conn.execute("UPDATE runs SET seat_states_json = ? WHERE run_id = ? AND status = 'running'", (payload, run_id))

    def get_run(self, run_id: str) -> Optional[Dict[str, Any]]:
        rid = validate_id(run_id, "run_id")
        if not rid:
            return None
        with self._read() as conn:
            row = conn.execute("SELECT * FROM runs WHERE run_id = ?", (rid,)).fetchone()
        return self._overlay_run(self._row_to_run(row)) if row else None

    def list_runs(self, room_id: str, limit: int = 10, *, include_all_running: bool = False) -> List[Dict[str, Any]]:
        rid = validate_id(room_id, "room_id")
        if not rid:
            return []
        lim = max(1, min(int(limit), 50))
        recent = "SELECT run_id FROM runs WHERE room_id=? ORDER BY created_at DESC, run_id LIMIT ?"
        if include_all_running:
            query = (f"SELECT * FROM runs WHERE run_id IN (SELECT * FROM ({recent}) UNION ALL "
                     "SELECT run_id FROM runs WHERE room_id=? AND status='running') ORDER BY created_at DESC, run_id")
            params = (rid, lim, rid)
        else:
            query = "SELECT * FROM runs WHERE room_id=? ORDER BY created_at DESC, run_id LIMIT ?"
            params = (rid, lim)
        with self._read() as conn:
            rows = conn.execute(query, params).fetchall()
        return [self._overlay_run(self._row_to_run(r)) for r in rows]

    # -- cross-process cancellation

    def request_cancel(self, room_id: str, seat_handles: Optional[Sequence[str]] = None,
                       *, run_id: Optional[str] = None) -> List[str]:
        """Flag running runs of a room (or only specific seats within them) for cancellation."""
        rid = validate_id(room_id, "room_id")
        if not rid:
            return []
        clean_run_id = str(run_id or "").strip() or None
        norm_seats = sorted({normalize_seat_handle(h) for h in (seat_handles or []) if str(h or "").strip()})
        with self._write() as conn:
            rows = conn.execute(
                "SELECT run_id, seat_states_json, cancel_seats_json FROM runs "
                "WHERE room_id = ? AND status = 'running'" + (" AND run_id = ?" if clean_run_id is not None else ""),
                (rid, clean_run_id) if clean_run_id is not None else (rid,),
            ).fetchall()
            ids = []
            for r in rows:
                if norm_seats:
                    selected = set(norm_seats).intersection(json.loads(r["seat_states_json"]))
                    if not selected:
                        continue
                    try:
                        existing = json.loads(r["cancel_seats_json"] or "[]")
                    except (TypeError, ValueError):
                        existing = []
                    merged = sorted(set(existing) | selected)
                    conn.execute(
                        "UPDATE runs SET cancel_seats_json = ? WHERE run_id = ?",
                        (json.dumps(merged, ensure_ascii=False), r["run_id"]),
                    )
                else:
                    conn.execute("UPDATE runs SET cancel_requested = 1 WHERE run_id = ?", (r["run_id"],))
                ids.append(r["run_id"])
        return ids

    def cancel_requested_runs(self, run_ids: Sequence[str]) -> List[Dict[str, Any]]:
        """Return cancellation directives for the given runs requested by peer processes."""
        ids = [str(r) for r in run_ids if r]
        if not ids:
            return []
        placeholders = ",".join("?" for _ in ids)
        with self._read() as conn:
            rows = conn.execute(
                f"""
                SELECT run_id, room_id, cancel_requested, cancel_seats_json
                FROM runs
                WHERE run_id IN ({placeholders})
                  AND (cancel_requested = 1 OR cancel_seats_json != '[]')
                """,
                ids,
            ).fetchall()
        out: List[Dict[str, Any]] = []
        for r in rows:
            try:
                cseats = json.loads(r["cancel_seats_json"] or "[]")
            except (TypeError, ValueError):
                cseats = []
            out.append(
                {
                    "run_id": r["run_id"],
                    "room_id": r["room_id"],
                    "cancel_all": bool(r["cancel_requested"]),
                    "cancel_seats": [str(s) for s in cseats if s],
                }
            )
        return out

    def build_projection(
        self,
        room_id: str,
        *,
        target_seat: str,
        mode: str = "chat",
        current_round_id: str = "",
        budget_chars: int = DEFAULT_PROJECTION_BUDGET,
        prompt_override: str = "",
        parallel_writers: int = 1,
        force_full_history: bool = False,
    ) -> Dict[str, Any]:
        """Build a compact group-chat context projection tailored for one seat."""
        room = self.get_room(room_id)
        if room is None:
            raise ValueError(f"Unknown room_id: {room_id}")
        seat = normalize_seat_handle(target_seat)
        clean_mode = str(mode or "chat").strip().lower()
        session = None if force_full_history else self.get_seat_session(room_id, seat)
        has_warm_thread = bool(not force_full_history and session and session.get("external_thread_id"))
        last_seq = session["last_projected_seq"] if session else 0
        delivered_above = set(session.get("delivered_seqs") or []) if session else set()

        if has_warm_thread and clean_mode not in ("discuss", "critique"):
            # Warm-thread fast path: avoid loading 250 full historical events when only catch-up
            # rows + last 6 decisions + current round question are needed.
            with self._read() as conn:
                max_row = conn.execute("SELECT MAX(seq) AS mx FROM events WHERE room_id = ?", (room_id,)).fetchone()
                max_seq = int(max_row["mx"] or 0) if max_row else 0
                dec_rows = conn.execute(
                    "SELECT * FROM events WHERE room_id = ? AND kind = 'decision' ORDER BY seq DESC LIMIT 6",
                    (room_id,),
                ).fetchall()
                decisions = [self._row_to_event(r) for r in reversed(dec_rows)]
                filters = ["room_id=?", "seq>?", "kind!='decision'"]
                args: List[Any] = [room_id, last_seq]
                if delivered_above:
                    filters.append("seq NOT IN (" + ",".join("?" for _ in delivered_above) + ")")
                    args.extend(delivered_above)
                if current_round_id:
                    filters.append("round_id != ?")
                    args.append(current_round_id)
                rows = conn.execute(
                    "SELECT * FROM events WHERE " + " AND ".join(filters) + " ORDER BY seq ASC LIMIT 12",
                    args,
                ).fetchall()
                current: List[Dict[str, Any]] = []
                if current_round_id:
                    cur_row = conn.execute(
                        "SELECT * FROM events WHERE room_id = ? AND round_id = ? AND kind = 'question' ORDER BY seq DESC LIMIT 1",
                        (room_id, current_round_id),
                    ).fetchone()
                    if cur_row is not None:
                        current = [self._row_to_event(cur_row)]
            relevant = [self._row_to_event(row) for row in rows[: 12 - len(current)]] + current
        else:
            events = self.list_events(room_id, limit=250)
            max_seq = events[-1]["seq"] if events else 0
            decisions = [e for e in events if e["kind"] == "decision"][-6:]

            # Select recent peer/user events not yet seen by this seat (or recent window on first turn).
            if clean_mode in ("discuss", "critique"):
                relevant = [
                    e for e in events
                    if e["kind"] in ("question", "proposal", "critique")
                    or (
                        e["kind"] == "system_note"
                        and isinstance(e.get("metadata"), dict)
                        and (e["metadata"].get("partial_checkpoint") is True or e["metadata"].get("terminal_notice") is True)
                    )
                ][-12:]
            else:
                # Exclude peer answers from the SAME concurrent round so responses stay independent.
                eligible = [
                    e for e in events
                    if e["kind"] != "decision"
                    and not (
                        current_round_id
                        and e["round_id"] == current_round_id
                        and e["kind"] in ("proposal", "critique")
                        and e["author_seat"] != seat
                    )
                ]
                relevant = eligible[-12:]

        peers = [f"@{c['handle']} ({c['provider']}/{c['model'] or 'default'})" for c in room["seat_configs"] if c.get("enabled")]
        lines: List[str] = [
            f"[Concile Group Chat: {room['title']} | You are @{seat}]",
            f"Participants: {', '.join(peers)}",
        ]
        if room["workspace_path"]:
            lines.append(f"Workspace: {room['workspace_path']}")
        if parallel_writers > 1:
            lines.append(
                "Coordination note: multiple agents are answering this group turn in parallel. "
                "Do not overwrite the same project files concurrently unless the user addressed you directly with @mention; "
                "inspect freely and propose or clearly scope any edits."
            )

        if decisions:
            lines.append("\n## Active Decisions")
            for d in decisions:
                lines.append(f"- [@{d['author_seat']}] {truncate_text(d['content'], 500)}")

        max_chars = max(1500, int(budget_chars))
        header = truncate_text(redact_text("\n".join(lines)), max_chars // 3)
        instruction = (
            "Respond directly to the other participants' latest messages above: point out where you agree, "
            "where you disagree or spot concrete risks/bugs, and propose the best concrete path forward."
            if clean_mode in ("discuss", "critique") else
            "Respond naturally, concisely, and directly as part of this shared project chat."
        )
        footer = "\n## Turn Instruction\n" + instruction
        if prompt_override:
            footer += "\n[User]: " + truncate_text(redact_text(str(prompt_override).strip()), max_chars - len(header) - len(footer) - 200)
        lines = [header]
        projected_seqs = []
        if relevant:
            lines.append("\n## Group Chat History (includes @-addressed exchanges with other participants so you stay fully in sync)")
            authors = []
            for event in relevant:
                author = event["author_seat"]
                meta = event.get("metadata") or {}
                if author == "user":
                    recips = ", ".join("@" + h for h in event.get("target_seats", []))
                    who = "User" + (" -> " + recips if recips else "")
                elif meta.get("partial_checkpoint") or meta.get("terminal_notice"):
                    who = f"@{author} (interrupted partial checkpoint)" if meta.get("partial_checkpoint") else f"@{author} (terminal notice)"
                else:
                    who = f"@{author}" + (f" ({meta['model']})" if meta.get("model") else "")
                authors.append(redact_text(who))
            free = max_chars - len("\n".join(lines + [footer])) - sum(len(who) + 5 for who in authors)
            caps = _allocate_event_caps([len(e["content"]) for e in relevant], max(0, free))
            for event, who, cap in zip(relevant, authors, caps):
                if cap <= 0:
                    continue
                content = redact_text(event["content"])
                # Account for the label and truncation marker before acknowledging this event.
                body = truncate_text(content, cap)[:cap]
                lines.append(f"[{who}]: {body}")
                projected_seqs.append(int(event["seq"]))
        lines.append(footer)
        projected_text = "\n".join(lines)
        return {
            "room_id": room_id,
            "target_seat": seat,
            "mode": clean_mode,
            "text": projected_text,
            "max_seq": max_seq,
            "projected_seqs": projected_seqs,
            "included_events": len(projected_seqs) + len(decisions),
        }
