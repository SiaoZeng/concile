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
import time
from typing import Any, Dict, Optional

from concile.i18n import t
from concile.redaction import SessionResumeError

_IS_POSIX = os.name == "posix"
_MAX_EXTERNAL_ID_LEN = 256


def is_safe_external_id(value: Optional[str]) -> bool:
    """True when a provider-supplied session/conversation id is safe for argv and path joins.

    Rejects ids that a CLI could parse as a flag (leading ``-``), that could escape a directory
    join (path separators, ``..``, NUL) or that contain whitespace/control characters.
    """
    if value is None:
        return False
    s = str(value)
    if not s or len(s) > _MAX_EXTERNAL_ID_LEN or s != s.strip():
        return False
    if s.startswith("-") or s.startswith(".") or ".." in s:
        return False
    if "/" in s or "\\" in s or os.sep in s or (os.altsep and os.altsep in s):
        return False
    return not any(ord(ch) < 0x21 or ord(ch) == 0x7F for ch in s)


def validate_resume_id(value: Optional[str], provider: str, *, locale: Optional[str] = None) -> str:
    """Return the cleaned resume id ('' when empty) or fail closed with `SessionResumeError` (F33)."""
    cleaned = str(value or "").strip()
    if not cleaned:
        return ""
    if not is_safe_external_id(cleaned):
        shown = cleaned[:64].encode("unicode_escape").decode("ascii", "replace")
        raise SessionResumeError(t("error.session_id_invalid", locale, provider=provider, id=repr(shown)))
    return cleaned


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


def _group_alive(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
        return True
    except PermissionError:
        # The group exists but is not ours to signal; treat it as gone (never escalate).
        return False
    except (ProcessLookupError, OSError):
        return False


def remember_process_group(proc: Optional["subprocess.Popen[Any]"]) -> Optional[int]:
    """Record (and return) the child's own process-group id while the leader is still alive.

    Every provider process is spawned with ``popen_group_kwargs()`` (``start_new_session``), so
    its pgid equals its pid. The value is cached on the Popen object so that the group can still
    be reaped after the leader itself has exited (see :func:`terminate_tree`).
    """
    if proc is None or not _IS_POSIX:
        return None
    cached = getattr(proc, "_concile_pgid", None)
    if cached is not None:
        return int(cached) if cached else None
    pgid: Optional[int] = None
    if proc.returncode is None:
        try:
            cand = os.getpgid(proc.pid)
            if cand == proc.pid and cand != os.getpgrp():
                pgid = cand
        except (ProcessLookupError, PermissionError, OSError):
            pgid = None
        try:
            proc._concile_pgid = pgid if pgid is not None else 0  # type: ignore[attr-defined]
        except Exception:
            pass
    return pgid


def _orphaned_group_id(proc: "subprocess.Popen[Any]") -> Optional[int]:
    """Process-group id of an already-exited leader (POSIX only), or None."""
    if not _IS_POSIX:
        return None
    cached = getattr(proc, "_concile_pgid", None)
    if cached is not None:
        return int(cached) or None
    # Not observed while alive: provider processes are always spawned with
    # ``start_new_session`` so pgid == pid. POSIX never reuses a pid while a process group with
    # that id still exists, so a live group with this id right after the leader exited is ours.
    if not isinstance(proc, subprocess.Popen):
        return None  # test doubles / foreign handles: never guess a pgid
    try:
        pgid = int(proc.pid)
    except (TypeError, ValueError):
        return None
    if pgid <= 1 or pgid == os.getpgrp():
        return None
    return pgid


def _kill_orphaned_group(pgid: int, *, grace: float, wait: bool) -> bool:
    """SIGTERM → SIGKILL the remaining members of a group whose leader already exited."""
    try:
        os.killpg(pgid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError, OSError):
        return False
    kill_sig = getattr(signal, "SIGKILL", signal.SIGTERM)

    def _escalate() -> None:
        deadline = time.monotonic() + max(0.05, float(grace))
        while time.monotonic() < deadline:
            if not _group_alive(pgid):
                return
            time.sleep(0.05)
        try:
            os.killpg(pgid, kill_sig)
        except (ProcessLookupError, PermissionError, OSError):
            pass

    if wait:
        _escalate()
    else:
        threading.Thread(target=_escalate, daemon=True, name="concile-pgrp-reaper").start()
    return True


def terminate_tree(proc: Optional["subprocess.Popen[Any]"], *, grace: float = 3.0, wait: bool = False) -> bool:
    """SIGTERM the whole process group, escalating to SIGKILL after `grace` seconds.

    Returns True when a signal was delivered to a still-running process (the leader or, when
    the leader already exited, any remaining member of its process group). With `wait=False`
    (default) the SIGKILL escalation runs on a short-lived daemon timer so callers such as
    Stop handlers return immediately.

    Leftover group members (tool commands, MCP servers, background jobs) are reaped even after
    the group leader exited normally, so it is safe – and intended – to call this
    unconditionally in ``finally`` blocks.
    """
    if proc is None:
        return False
    if proc.poll() is not None:
        pgid_left = _orphaned_group_id(proc)
        if pgid_left is None:
            return False
        return _kill_orphaned_group(pgid_left, grace=grace, wait=wait)
    pgid = remember_process_group(proc)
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
        code = proc.wait(timeout=timeout)
        # The leader exited; background members of its group must not outlive the turn (F01).
        terminate_tree(proc, grace=2.0, wait=False)
        return code
    except subprocess.TimeoutExpired:
        terminate_tree(proc, grace=2.0, wait=True)
        return proc.poll()
