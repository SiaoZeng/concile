"""Canonical SQLite WAL event log and room/session/run state for Concile."""

from __future__ import annotations

import contextlib
import json
import os
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional, Set
from concile.log import get_logger
from concile.redaction import normalize_workspace_path  # noqa: F401 (re-exported)
from concile.db_schema import (  # noqa: F401 (re-exported)
    DEFAULT_PROJECTION_BUDGET,
    LATEST_EVENT_CAP,
    MAX_ADAPTER_RESPONSE_CHARS,
    MAX_EVENT_CHARS,
    VALID_ACCESS_MODES,
    VALID_AUTO_MODES,
    VALID_CHAT_MODES,
    VALID_LAYOUTS,
    VALID_PROVIDERS,
    _POST_MIGRATION_INDEXES,
    _ROOM_COLUMN_MIGRATIONS,
    _RUN_COLUMN_MIGRATIONS,
    _SCHEMA_SQL,
    _SEAT_SESSION_COLUMN_MIGRATIONS,
    _allocate_event_caps,
    default_data_dir,
    default_seat_configs,
    sanitize_seat_configs,
)
from concile.event_log_rooms import EventLogRoomsMixin
from concile.event_log_runs import (  # noqa: F401 (re-exported)
    STREAM_FLUSH_INTERVAL,
    EventLogRunsMixin,
    _LIVE_IDLE_EVICT_S,
    _STREAMING_PATCH_KEYS,
    _is_streaming_patch,
)

_BUSY_TIMEOUT_S = 15.0
_POOL_MAX_IDLE = 8
_FLUSHER_JOIN_TIMEOUT_S = 2.0
logger = get_logger(__name__)
# Streaming partials are merged in memory and flushed to SQLite at most this often per run.


class EventLog(EventLogRoomsMixin, EventLogRunsMixin):
    """Thread-safe SQLite-backed canonical group-chat event log with connection pool & buffered streaming."""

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
        self._meta_lock = threading.Lock()
        self._meta_cache: Dict[str, str] = {}
        self._meta_cache_dv = -1
        self._meta_gen = 0
        self._prepare_storage()
        self._ensure_schema()

    def _prepare_storage(self) -> None:
        parent = self.db_path.parent
        parent.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(parent, 0o700)
        except OSError:
            logger.debug("could not tighten database directory permissions", exc_info=True)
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
            logger.debug("could not close a SQLite connection", exc_info=True)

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
                    logger.debug("could not close the stale data-version watch connection", exc_info=True)
                self._watch_conn = None
                self._watch_dv = -1
                return -1

    def change_token(self, *, max_dv_age: float = 0.0) -> str:
        """Cheap opaque token that changes whenever ANY process commits or local live state moves."""
        dv = self._data_version(max_age=max_dv_age)
        with self._change_cond:
            lv = self._local_version
        if dv < 0:
            # Degraded (PRAGMA data_version unavailable): return a STABLE token so long-poll
            # clients do not hot-loop; `wait_for_change` falls back to sleeping `poll_interval`.
            return f"x.{lv}"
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
                    # Local writes wake us instantly; peer-process commits are caught by the shared poll
                    # (and, in degraded mode, by retrying `PRAGMA data_version` every `poll_interval`).
                    self._change_cond.wait(min(poll_interval, remaining))

    def close(self) -> None:
        """Flush buffered streaming state and close every pooled connection."""
        try:
            self.flush_live_states()
        except Exception:
            logger.warning("flushing live states on close failed", exc_info=True)
        with self._live_lock:
            self._closed_live = True
            self._flush_cond.notify_all()
            flusher = self._flusher
        if flusher is not None and flusher is not threading.current_thread() and flusher.is_alive():
            flusher.join(timeout=_FLUSHER_JOIN_TIMEOUT_S)
            if flusher.is_alive():
                logger.warning("live-state flusher thread did not stop within %.1fs", _FLUSHER_JOIN_TIMEOUT_S)
        with self._pool_lock:
            self._closed = True
            idle = list(self._idle)
            self._idle.clear()
            self._open_conns.clear()
        for conn in idle:
            try:
                conn.close()
            except sqlite3.Error:
                logger.debug("could not close a SQLite connection during close", exc_info=True)
        with self._watch_lock:
            if self._watch_conn is not None:
                try:
                    self._watch_conn.close()
                except sqlite3.Error:
                    logger.debug("could not close the data-version watch connection during close", exc_info=True)
                self._watch_conn = None
        with self._change_cond:
            self._change_cond.notify_all()

    def _ensure_schema(self) -> None:
        with self._lock:
            conn = self._new_conn()
            try:
                try:
                    conn.execute("PRAGMA journal_mode = WAL")
                except sqlite3.OperationalError:
                    logger.debug("could not enable SQLite WAL mode", exc_info=True)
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
            logger.debug("could not check the database file for permission tightening", exc_info=True)
        self.reap_orphaned_runs()
