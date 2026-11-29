"""Subprocess lifecycle helpers: isolated process groups, tree termination, SIGKILL escalation.

Provider CLIs (`agy`, `claude`, `hermes`, `codex`) spawn their own children (tool commands,
subagents, MCP servers). Killing only the direct child leaves orphaned grandchildren that keep
stdout pipes open (blocking our reader loops forever) and leak CPU/RAM. Every provider process is
therefore started in its own session/process group and terminated as a whole tree.

Pure Python 3.9+ standard library.
"""

from __future__ import annotations

import os
import signal
import subprocess
import threading
from typing import Any, Dict, Optional

_IS_POSIX = os.name == "posix"


def popen_group_kwargs() -> Dict[str, Any]:
    """Extra `subprocess.Popen` kwargs that isolate the child in its own process group."""
    if _IS_POSIX:
        return {"start_new_session": True}
    flag = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    return {"creationflags": flag} if flag else {}


def child_seat_env(extra: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    """Build a child process environment marked as a Concile seat (prevents recursive MCP loops)."""
    env = dict(os.environ)
    if extra:
        env.update(extra)
    env["CONCILE_CHILD_SEAT"] = "1"
    return env


def _signal_tree(proc: "subprocess.Popen[Any]", sig: int) -> bool:
    if proc.poll() is not None:
        return False
    if _IS_POSIX:
        try:
            pgid = os.getpgid(proc.pid)
        except (ProcessLookupError, PermissionError, OSError):
            pgid = None
        # Only signal the group when the child really leads its own group (never our own group!).
        if pgid is not None and pgid == proc.pid and pgid != os.getpgrp():
            try:
                os.killpg(pgid, sig)
                return True
            except (ProcessLookupError, PermissionError, OSError):
                pass
    try:
        if sig == getattr(signal, "SIGKILL", None):
            proc.kill()
        else:
            proc.terminate()
        return True
    except OSError:
        return False


def terminate_tree(proc: Optional["subprocess.Popen[Any]"], *, grace: float = 3.0, wait: bool = False) -> bool:
    """SIGTERM the whole process group, escalating to SIGKILL after `grace` seconds.

    Returns True when a signal was delivered to a still-running process. With `wait=False`
    (default) the SIGKILL escalation runs on a short-lived daemon timer so callers such as
    Stop handlers return immediately.
    """
    if proc is None or proc.poll() is not None:
        return False
    pgid: Optional[int] = None
    if _IS_POSIX:
        try:
            cand = os.getpgid(proc.pid)
            if cand == proc.pid and cand != os.getpgrp():
                pgid = cand
        except (ProcessLookupError, PermissionError, OSError):
            pgid = None
    sent = _signal_tree(proc, signal.SIGTERM)
    if not sent:
        return False
    kill_sig = getattr(signal, "SIGKILL", signal.SIGTERM)

    def _escalate() -> None:
        try:
            proc.wait(timeout=max(0.05, float(grace)))
        except subprocess.TimeoutExpired:
            _signal_tree(proc, kill_sig)
            try:
                proc.wait(timeout=2.0)
            except Exception:
                pass
        except Exception:
            pass
        if pgid is not None and _IS_POSIX:
            try:
                os.killpg(pgid, kill_sig)
            except (ProcessLookupError, PermissionError, OSError):
                pass

    if wait:
        _escalate()
    else:
        threading.Thread(target=_escalate, daemon=True, name="concile-proc-reaper").start()
    return True


def reap_after_stream(proc: "subprocess.Popen[Any]", *, timeout: float = 10.0) -> Optional[int]:
    """Wait for a provider process after its stdout closed; never leave it running on timeout."""
    try:
        return proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        terminate_tree(proc, grace=2.0, wait=True)
        return proc.poll()
