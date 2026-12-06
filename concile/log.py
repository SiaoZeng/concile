"""Stdlib logging for Concile (stderr by default; stdout is reserved for MCP JSON-RPC).

Usage inside any module::

    from concile.log import get_logger
    logger = get_logger(__name__)
    ...
    except OSError:
        logger.debug("teardown failed", exc_info=True)

Sinks:

* **Primary sink, every process** – stderr, or ``CONCILE_LOG_FILE`` when that is set. The file
  variant uses :class:`PrivateRotatingFileHandler` without size rotation (proxies and the worker
  may share the path, and rotation is not multi-process safe): ``0600``, ``O_NOFOLLOW``.
* **Owner sink, owner process only** – :func:`setup_logging` adds a private rotating file
  ``<data_dir>/logs/concile.log`` (5 MiB x 5 backups, directory ``0700``, files ``0600`` incl.
  after rollover, symlinks refused). Only the owner-lock holder (worker / standalone / HTTP)
  may call it; :func:`shutdown_logging` removes it again.

Configuration (environment):

* ``CONCILE_LOG_LEVEL`` – ``DEBUG`` / ``INFO`` / ``WARNING`` / ``ERROR`` / ``OFF`` or a number.
  Unset: primary sink ``WARNING``, owner file ``INFO``. When set, it applies to both sinks.
* ``CONCILE_LOG_FILE`` – optional path for the primary sink instead of stderr.

Design rules:

* Never log to stdout (it carries the MCP stdio protocol).
* Every rendered record (message, arguments, traceback, stack info) passes through
  :class:`RedactingFormatter`; when redaction itself fails, the record is replaced by a
  placeholder instead of being written unredacted.
* Failures on critical background paths (Codex reader, scheduler tick, lease heartbeat) go
  through :func:`warn_critical`, which counts every failure (``critical_error_counts`` in
  ``worker/status``) even when the log record itself is rate-limited.
* Configuration is idempotent and lazy; importing this module has no side effects.
"""

from __future__ import annotations

import logging
import logging.handlers
import os
import stat
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, Optional, Tuple, Union

_ROOT_NAME = "concile"
ROOT_LOGGER_NAME = _ROOT_NAME
LOG_LEVEL_ENV = "CONCILE_LOG_LEVEL"
LOG_FILE_ENV = "CONCILE_LOG_FILE"
LOG_DIR_NAME = "logs"
LOG_FILE_NAME = "concile.log"
LOG_MAX_BYTES = 5 * 1024 * 1024
LOG_BACKUP_COUNT = 5
DEFAULT_STREAM_LEVEL = logging.WARNING
DEFAULT_OWNER_FILE_LEVEL = logging.INFO
LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s[%(threadName)s]: %(message)s"

# Critical background paths whose failures are counted and surfaced in `worker/status`.
CRITICAL_CODEX_READER = "codex_reader"
CRITICAL_SCHEDULER_TICK = "scheduler_tick"
CRITICAL_LEASE_HEARTBEAT = "lease_heartbeat"
CRITICAL_PATHS = (CRITICAL_CODEX_READER, CRITICAL_SCHEDULER_TICK, CRITICAL_LEASE_HEARTBEAT)

_ROLE_ATTR = "_concile_role"
_ROLE_PRIMARY = "primary"
_ROLE_OWNER_FILE = "owner_file"

_CONFIG_LOCK = threading.RLock()
_CONFIGURED = False
_ERROR_LOCK = threading.Lock()
_ERROR_COUNTS: Dict[str, int] = {name: 0 for name in CRITICAL_PATHS}

_OFF = logging.CRITICAL + 10
_LEVELS = {
    "DEBUG": logging.DEBUG,
    "INFO": logging.INFO,
    "WARNING": logging.WARNING,
    "WARN": logging.WARNING,
    "ERROR": logging.ERROR,
    "CRITICAL": logging.CRITICAL,
    "OFF": _OFF,
    "NONE": _OFF,
}


def resolve_log_level(raw: Optional[str] = None, default: int = DEFAULT_STREAM_LEVEL) -> int:
    """Map a level name or number (``raw``, else ``CONCILE_LOG_LEVEL``) to a level; else ``default``."""
    value = (os.environ.get(LOG_LEVEL_ENV, "") if raw is None else str(raw)).strip().upper()
    if not value:
        return default
    if value.isdigit():
        return int(value)
    return _LEVELS.get(value, default)


class RedactingFormatter(logging.Formatter):
    """Formatter that scrubs secrets from the fully rendered record, including tracebacks."""

    def format(self, record: logging.LogRecord) -> str:
        rendered = super().format(record)
        try:
            from concile.redaction import redact_text

            return redact_text(rendered)
        except Exception as exc:  # noqa: BLE001 - surfaced in the placeholder record; logging here would recurse
            # Fail closed: never emit the unredacted text, but say why the record is missing.
            return (
                f"{self.formatTime(record)} {record.levelname} {record.name}: "
                f"<log record withheld: redaction failed ({type(exc).__name__})>"
            )


class PrivateRotatingFileHandler(logging.handlers.RotatingFileHandler):
    """Rotating handler whose every opened file (initial and post-rollover) is ``0600``, no symlinks."""

    def _open(self):  # type: ignore[override]
        flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(self.baseFilename, flags, 0o600)
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                raise OSError(f"Refusing non-regular log file: {self.baseFilename}")
            os.fchmod(fd, 0o600)
            return open(fd, "a", encoding=self.encoding, errors=getattr(self, "errors", None))
        except BaseException:
            os.close(fd)
            raise


def _handler_with_role(root: logging.Logger, role: str) -> Optional[logging.Handler]:
    for handler in root.handlers:
        if getattr(handler, _ROLE_ATTR, None) == role:
            return handler
    return None


def _sync_root_level(root: logging.Logger) -> None:
    """Root level = most verbose Concile sink, so each handler's own level does the filtering."""
    levels = [h.level for h in root.handlers if getattr(h, _ROLE_ATTR, None) in (_ROLE_PRIMARY, _ROLE_OWNER_FILE)]
    root.setLevel(min(levels) if levels else _OFF)


def _remove_handler(root: logging.Logger, handler: Optional[logging.Handler]) -> None:
    if handler is not None:
        root.removeHandler(handler)
        handler.close()


def configure_logging(level: Optional[str] = None, log_file: Optional[str] = None) -> logging.Logger:
    """Configure the primary (stderr / ``CONCILE_LOG_FILE``) sink of the ``concile`` tree once.

    Repeated calls without arguments are no-ops; explicit arguments replace the primary sink.
    The owner file sink installed by :func:`setup_logging` is left untouched.
    """
    global _CONFIGURED
    root = logging.getLogger(_ROOT_NAME)
    refused: Optional[Tuple[str, OSError]] = None
    with _CONFIG_LOCK:
        if _CONFIGURED and level is None and log_file is None:
            return root
        resolved = resolve_log_level(level)
        _remove_handler(root, _handler_with_role(root, _ROLE_PRIMARY))
        target = log_file or os.environ.get(LOG_FILE_ENV) or ""
        handler: logging.Handler
        if target:
            path = os.path.abspath(os.path.expanduser(target))
            try:
                # maxBytes=0: no rotation, because several processes may share this path.
                handler = PrivateRotatingFileHandler(path, maxBytes=0, backupCount=0, encoding="utf-8")
            except OSError as exc:
                refused = (path, exc)
                handler = logging.StreamHandler(sys.stderr)
        else:
            handler = logging.StreamHandler(sys.stderr)
        handler.setLevel(resolved)
        handler.setFormatter(RedactingFormatter(LOG_FORMAT))
        setattr(handler, _ROLE_ATTR, _ROLE_PRIMARY)
        root.addHandler(handler)
        root.propagate = False
        _sync_root_level(root)
        _CONFIGURED = True
    if refused is not None:
        # Logging setup must not kill module imports; the default sink takes over, visibly.
        root.warning("%s %s refused (%s); logging to stderr instead", LOG_FILE_ENV, refused[0], refused[1])
    return root


def get_logger(name: str) -> logging.Logger:
    """Return a child of the ``concile`` logger, configuring the tree on first use."""
    if not _CONFIGURED:
        configure_logging()
    clean = str(name or "").strip()
    if not clean or clean == "__main__":
        return logging.getLogger(_ROOT_NAME)
    if clean == _ROOT_NAME or clean.startswith(_ROOT_NAME + "."):
        return logging.getLogger(clean)
    return logging.getLogger(f"{_ROOT_NAME}.{clean}")


def _ensure_private_log_dir(path: Path) -> Path:
    for candidate in (path.parent, path):
        try:
            st = os.lstat(candidate)
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(st.st_mode):
            raise OSError(f"Refusing symlinked log directory component: {candidate}")
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    st = os.lstat(path)
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        raise OSError(f"Log path is not a private directory: {path}")
    if hasattr(os, "getuid") and st.st_uid != os.getuid():
        raise OSError(f"Refusing log directory owned by another user: {path}")
    os.chmod(path, 0o700)
    return path


def setup_logging(data_dir: Union[str, Path]) -> Path:
    """Install the owner's private rotating file sink for ``data_dir`` once; return the log path.

    Only the owner-lock holder may call this (rotation is not multi-process safe). Repeated calls
    with the same ``data_dir`` only re-read the level; a different ``data_dir`` replaces the
    previous owner sink instead of duplicating it. Raises ``OSError`` on symlinked or foreign
    log directories and on a symlinked log file; nothing is installed in that case.
    """
    log_dir = Path(data_dir).expanduser().resolve() / LOG_DIR_NAME
    log_file = log_dir / LOG_FILE_NAME
    root = logging.getLogger(_ROOT_NAME)
    level = resolve_log_level(default=DEFAULT_OWNER_FILE_LEVEL)
    with _CONFIG_LOCK:
        if not _CONFIGURED:
            configure_logging()
        current = _handler_with_role(root, _ROLE_OWNER_FILE)
        if isinstance(current, logging.FileHandler) and Path(current.baseFilename) == log_file:
            current.setLevel(level)
            _sync_root_level(root)
            return log_file
        _ensure_private_log_dir(log_dir)
        handler = PrivateRotatingFileHandler(
            str(log_file), maxBytes=LOG_MAX_BYTES, backupCount=LOG_BACKUP_COUNT, encoding="utf-8"
        )
        handler.setLevel(level)
        handler.setFormatter(RedactingFormatter(LOG_FORMAT))
        setattr(handler, _ROLE_ATTR, _ROLE_OWNER_FILE)
        _remove_handler(root, current)
        root.addHandler(handler)
        _sync_root_level(root)
    return log_file


def shutdown_logging() -> None:
    """Detach and close the owner file sink (owner shutdown and tests); the primary sink stays."""
    root = logging.getLogger(_ROOT_NAME)
    with _CONFIG_LOCK:
        current = _handler_with_role(root, _ROLE_OWNER_FILE)
        if current is not None:
            _remove_handler(root, current)
            _sync_root_level(root)


def owner_log_file() -> Optional[str]:
    """Path of the active owner file sink, or ``None`` when this process has none."""
    with _CONFIG_LOCK:
        current = _handler_with_role(logging.getLogger(_ROOT_NAME), _ROLE_OWNER_FILE)
        return current.baseFilename if isinstance(current, logging.FileHandler) else None


class RateLimiter:
    """Allow at most one log record per ``key`` every ``interval`` seconds.

    Use for hot loops (heartbeats, flushers, pollers) so a persistent failure is visible
    without flooding stderr::

        if _limiter.allow("hb"):
            logger.warning("lease heartbeat failed", exc_info=True)
    """

    def __init__(self, interval: float = 30.0) -> None:
        self._interval = float(interval)
        self._lock = threading.Lock()
        self._last: Dict[str, Tuple[float, int]] = {}

    def allow(self, key: str) -> bool:
        now = time.monotonic()
        with self._lock:
            entry = self._last.get(key)
            if entry is None or now - entry[0] >= self._interval:
                self._last[key] = (now, 0)
                return True
            self._last[key] = (entry[0], entry[1] + 1)
            return False


def record_critical_error(path: str) -> int:
    """Increment the failure counter of a critical background path; return the new count."""
    with _ERROR_LOCK:
        count = _ERROR_COUNTS.get(path, 0) + 1
        _ERROR_COUNTS[path] = count
        return count


def warn_critical(
    logger: logging.Logger,
    path: str,
    message: str,
    *args: Any,
    limiter: Optional[Any] = None,
    key: str = "",
    level: int = logging.WARNING,
) -> int:
    """Count a critical-path failure and log it with the active exception attached.

    The counter always increments; the record is emitted only when ``limiter`` is ``None`` or
    ``limiter.allow(key or path)`` is true, so hot loops stay rate-limited. Returns the new count.
    """
    count = record_critical_error(path)
    if limiter is None or limiter.allow(key or path):
        logger.log(level, message + " (critical_path=%s, failures=%d)", *args, path, count, exc_info=True)
    return count


def critical_error_counts() -> Dict[str, int]:
    """Snapshot of critical-path failure counters since process start."""
    with _ERROR_LOCK:
        return dict(_ERROR_COUNTS)
