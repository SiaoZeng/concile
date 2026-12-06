"""Stdlib logging for Concile (stderr only; stdout is reserved for MCP JSON-RPC).

Usage inside any module::

    from concile.log import get_logger
    _log = get_logger(__name__)
    ...
    except OSError:
        _log.debug("teardown failed", exc_info=True)

Configuration (environment):

* ``CONCILE_LOG_LEVEL`` – ``DEBUG`` / ``INFO`` / ``WARNING`` (default) / ``ERROR`` / ``OFF``.
* ``CONCILE_LOG_FILE`` – optional path; when set, records are appended there instead of stderr.

Design rules:

* Never log to stdout (it carries the MCP stdio protocol).
* Logging must never raise into callers: handlers are configured with ``logging.raiseExceptions``
  semantics preserved, and secrets are redacted by :class:`_RedactingFilter`.
* Configuration is idempotent and lazy; importing this module has no side effects.
"""

from __future__ import annotations

import logging
import os
import sys
import threading
import time
from typing import Dict, Optional, Tuple

_ROOT_NAME = "concile"
_CONFIG_LOCK = threading.Lock()
_CONFIGURED = False

_LEVELS = {
    "DEBUG": logging.DEBUG,
    "INFO": logging.INFO,
    "WARNING": logging.WARNING,
    "WARN": logging.WARNING,
    "ERROR": logging.ERROR,
    "CRITICAL": logging.CRITICAL,
    "OFF": logging.CRITICAL + 10,
    "NONE": logging.CRITICAL + 10,
}


class _RedactingFilter(logging.Filter):
    """Best-effort secret redaction for log messages (reuses the egress redactor)."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            from concile.redaction import redact_text

            msg = record.getMessage()
            red = redact_text(msg)
            if red != msg:
                record.msg = red
                record.args = None
        except Exception:  # pragma: no cover - logging must never fail the caller
            pass
        return True


def configure_logging(level: Optional[str] = None, log_file: Optional[str] = None) -> logging.Logger:
    """Configure the ``concile`` logger tree once (idempotent)."""
    global _CONFIGURED
    root = logging.getLogger(_ROOT_NAME)
    with _CONFIG_LOCK:
        if _CONFIGURED and level is None and log_file is None:
            return root
        raw_level = (level or os.environ.get("CONCILE_LOG_LEVEL") or "WARNING").strip().upper()
        root.setLevel(_LEVELS.get(raw_level, logging.WARNING))
        for handler in list(root.handlers):
            if getattr(handler, "_concile_handler", False):
                root.removeHandler(handler)
                handler.close()
        target = log_file or os.environ.get("CONCILE_LOG_FILE") or ""
        handler: logging.Handler
        if target:
            handler = logging.FileHandler(os.path.expanduser(target), encoding="utf-8")
        else:
            handler = logging.StreamHandler(sys.stderr)
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s[%(threadName)s]: %(message)s"))
        handler.addFilter(_RedactingFilter())
        handler._concile_handler = True  # type: ignore[attr-defined]
        root.addHandler(handler)
        root.propagate = False
        _CONFIGURED = True
    return root


def get_logger(name: str) -> logging.Logger:
    """Return a child of the ``concile`` logger, configuring the tree on first use."""
    if not _CONFIGURED:
        configure_logging()
    if name == _ROOT_NAME or name.startswith(_ROOT_NAME + "."):
        return logging.getLogger(name)
    return logging.getLogger(f"{_ROOT_NAME}.{name}")


class RateLimiter:
    """Allow at most one log record per ``key`` every ``interval`` seconds.

    Use for hot loops (heartbeats, flushers, pollers) so a persistent failure is visible
    without flooding stderr::

        if _limiter.allow("hb"):
            _log.warning("lease heartbeat failed", exc_info=True)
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
