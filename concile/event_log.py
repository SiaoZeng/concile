"""Canonical SQLite WAL event log and room/session/run state for Concile."""

from __future__ import annotations

import contextlib
import os
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional, Set, Tuple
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
    _allocate_event_caps,
    default_data_dir,
    default_seat_configs,
    migrate_database,
    sanitize_seat_configs,
)
from concile.event_log_rooms import EventLogRoomsMixin, QuestionAppend
from concile.event_log_runs import EventLogRunsMixin
from concile.ledger_work import LedgerWorkMixin
from concile.turns.coalescer import SeatCoalescer

_BUSY_TIMEOUT_S = 15.0
_POOL_MAX_IDLE = 8
_FLUSHER_JOIN_TIMEOUT_S = 2.0
logger = get_logger(__name__)


class EventLog(EventLogRoomsMixin, EventLogRunsMixin, LedgerWorkMixin):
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
        # One committed, unguarded question can advance an otherwise stable UI snapshot.
        self._append_transition: Optional[Tuple[str, str, sqlite3.Row]] = None
        self._last_stream_notify = 0.0
        self._watch_lock = threading.Lock()
        self._watch_conn: Optional[sqlite3.Connection] = None
        self._watch_dv = -1
        self._watch_ts = 0.0
        # Single owner of live seat-run state (streaming partials coalesced, transitions flushed at once).
        self.coalescer = SeatCoalescer(self)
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
        question: Optional[QuestionAppend] = None,
    ) -> Iterator[sqlite3.Connection]:
        did_mutate = False
        with self._lock:
            conn = self._acquire()
            broken = False
            try:
                conn.execute("BEGIN IMMEDIATE")
                before_changes = conn.total_changes
                writer_dv = None
                if question is not None and guard is None and notify:
                    # BEGIN IMMEDIATE excludes other writers. Only compare data_version
                    # readings made on the same connection, never across the pool.
                    before_dv = self._data_version()
                    with self._change_cond:
                        before_local = self._local_version
                    if before_dv >= 0:
                        writer_dv = self._writer_version(conn)
                if guard is not None:
                    guard(conn)
                yield conn
                did_mutate = conn.total_changes > before_changes
                conn.execute("COMMIT")
                if did_mutate:
                    self._append_transition = None
                if writer_dv is not None and question is not None and question.row is not None:
                    # The watcher sees our commit. The writer only sees foreign commits.
                    # Check the writer last to catch a peer racing the watch read. The
                    # notification below must also be the only local change.
                    dv = self._data_version()
                    if dv >= 0 and dv != before_dv and writer_dv == self._writer_version(conn):
                        self._append_transition = (
                            f"{before_dv}.{before_local}", f"{dv}.{before_local + 1}", question.row,
                        )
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

    @staticmethod
    def _writer_version(conn: sqlite3.Connection) -> Optional[int]:
        try:
            return int(conn.execute("PRAGMA data_version").fetchone()[0])
        except sqlite3.Error:
            logger.debug("could not verify append isolation", exc_info=True)
            return None

    def has_pending_interactions(self) -> bool:
        with self._read() as conn:
            return conn.execute("SELECT 1 FROM pending_interactions WHERE status='pending' LIMIT 1").fetchone() is not None

    def appended_question(self, rid: str, previous: str, current: str) -> Optional[Dict[str, Any]]:
        transition = self._append_transition
        if transition is None or transition[:2] != (previous, current) or transition[2]["room_id"] != rid:
            return None
        return self._row_to_event(transition[2])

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
        """Flush buffered seat-run state, stop its flusher and close every pooled connection."""
        try:
            self.coalescer.close(_FLUSHER_JOIN_TIMEOUT_S)
        except Exception:
            logger.warning("closing the seat-run coalescer failed", exc_info=True)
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
        # `db_schema` owns the schema: versioned migrations under the data directory's owner flock.
        # A database already at the current version is only read here.
        migrate_database(self.db_path)
        with self._lock:
            conn = self._new_conn()
            try:
                # WAL is a per-database setting; a restored backup may come back in rollback-journal mode.
                try:
                    conn.execute("PRAGMA journal_mode = WAL")
                except sqlite3.OperationalError:
                    logger.warning("could not enable SQLite WAL mode for %s", self.db_path, exc_info=True)
            finally:
                conn.close()
        try:
            if self.db_path.exists():
                os.chmod(self.db_path, 0o600)
        except OSError:
            logger.debug("could not check the database file for permission tightening", exc_info=True)
        self.reap_orphaned_runs()
