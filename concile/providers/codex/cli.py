"""Codex CLI identifiers: binary discovery, transport ids, process/thread names and i18n keys (task 3D).

Everything that names the Codex CLI lives here (G-arch: provider literals belong in `concile/providers/`),
so `concile/codex_adapter.py` only implements the protocol.
"""

from __future__ import annotations

import os
import shutil
from pathlib import Path
from typing import Optional

from concile.providers.drivers import EXEC_RESUME_SEND_METHOD, CodexDriver

DRIVER = CodexDriver.kind  # credential family for `child_seat_env()` and the provider id in bridged requests
LABEL = "Codex"  # provider name in user-facing messages (`error.session_not_found`, resume-id validation)
BIN_ENV = "CONCILE_CODEX_BIN"
MCP_ALLOWLIST_ENV = "CONCILE_CODEX_MCP_ALLOWLIST"
_BIN_NAME = "codex"
_BIN_CANDIDATES = (Path("/opt/homebrew/bin") / _BIN_NAME, Path.home() / ".local" / "bin" / _BIN_NAME)

# Transport ids recorded with a seat session (`seat_sessions.transport`).
TRANSPORT_APP_SERVER = "codex_app_server_stdio"
TRANSPORT_EXEC = "codex_exec"
TRANSPORT_EXEC_RESUME = "codex_exec_resume"
EXEC_SEND_METHOD = EXEC_RESUME_SEND_METHOD  # journaled mutating send of a `codex exec` fallback

RPC_NAME = "codex-app-server"  # `JsonRpcConnection` name (logs, thread names, termination errors)
THREAD_PREFIX = "concile-codex"  # helper threads of the adapter (stop, server requests)
EXEC_TMP_PREFIX = "concile-codex-"
DEFAULT_SEAT = DRIVER  # seat handle used when a turn names none
MODEL_FALLBACK = DRIVER  # model reported when Codex named none


class Msg:
    """i18n keys of the Codex adapter (`concile.i18n`)."""

    CANCELLED = "codex.cancelled"
    COMPACT_DONE = "codex.compact_done"
    GOAL_ACTIVE = "codex.goal_active"
    GOAL_CLEARED = "codex.goal_cleared"
    INTERVIEW_INCOMPLETE = "codex.interview_incomplete"
    INTERVIEW_MODEL = "codex.interview_model"
    INTERVIEW_PRIOR = "codex.interview_prior"
    INTERVIEW_RESTORE = "codex.interview_restore"
    INTERVIEW_SETTINGS = "codex.interview_settings"
    INTERVIEW_UNAVAILABLE = "slash.interview_unavailable"  # the former `codex.interview_unavailable` had no catalog entry
    TIMEOUT_IDLE = "codex.timeout_idle"
    TIMEOUT_TOTAL = "codex.timeout_total"
    EXEC_SESSION_REQUIRED = "policy.codex_exec_session_required"
    READ_ONLY_UNAVAILABLE = "policy.codex_read_only_unavailable"
    WORKSPACE_UNAVAILABLE = "policy.codex_workspace_unavailable"


def find_codex_bin() -> Optional[str]:
    override = (os.environ.get(BIN_ENV) or "").strip()
    if override and Path(override).is_file():
        return override
    found = shutil.which(_BIN_NAME)
    if found:
        return found
    for candidate in _BIN_CANDIDATES:
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return None
