"""Shared Git subprocess and SHA-256 helpers for workspace evidence and worktrees.

All Concile git invocations go through :func:`run_git`, which hardens the subprocess:

* ``stdin`` is ``DEVNULL`` unless input bytes are supplied (stdin may be the MCP stdio pipe).
* ``GIT_OPTIONAL_LOCKS=0`` so polling ``git status`` on the user's repository never takes the
  optional ``index.lock`` and races the user's own git commands.
* ``GIT_TERMINAL_PROMPT=0`` so git never blocks waiting for credentials.
* Inherited variables that redirect git to a different repository/index/object store
  (``GIT_DIR``, ``GIT_WORK_TREE``, ``GIT_INDEX_FILE``, …) are stripped: Concile always
  addresses repositories through ``cwd``. Discovery limits such as
  ``GIT_CEILING_DIRECTORIES`` are intentionally preserved.
* ``-c core.fsmonitor=false`` so a repository-configured fsmonitor hook is never spawned.

Repository hooks are deliberately *not* disabled (``git worktree add`` / ``checkout`` still
run ``post-checkout``): suppressing them would silently change behaviour for repositories
that rely on them. Locale is left untouched because no caller parses human-readable git
output (only porcelain/``-z``/plumbing output, which is locale-independent); stderr is only
surfaced to users, so it stays in their language.
"""

from __future__ import annotations

import hashlib
import os
import subprocess
from pathlib import Path
from typing import Dict, Mapping, Optional, Sequence, Tuple

# Environment variables that would make git operate on a different repository, index,
# object store or diff driver than the one addressed by ``cwd``.
_GIT_REDIRECT_ENV_KEYS = frozenset({
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_COMMON_DIR",
    "GIT_NAMESPACE",
    "GIT_PREFIX",
    "GIT_EXTERNAL_DIFF",
})

_GIT_HARDENING_ARGS = ("-c", "core.fsmonitor=false")


def sha256_bytes(data: bytes) -> str:
    """Return lowercase hex SHA-256 digest for `data`."""
    return hashlib.sha256(data).hexdigest()


def git_env(base: Optional[Mapping[str, str]] = None) -> Dict[str, str]:
    """Return a scrubbed environment for git subprocesses (see module docstring)."""
    env = {k: v for k, v in (os.environ if base is None else base).items() if k not in _GIT_REDIRECT_ENV_KEYS}
    env["GIT_OPTIONAL_LOCKS"] = "0"
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


def run_git(
    cwd: Path,
    args: Sequence[str],
    *,
    input_bytes: Optional[bytes] = None,
    timeout: float = 30.0,
) -> Tuple[int, bytes, bytes]:
    """Run a hardened `git` command in `cwd` and return `(returncode, stdout, stderr)` without raising.

    A spawn failure or timeout is reported as returncode ``-1`` with the error text on stderr.
    """
    try:
        proc = subprocess.run(
            ["git", *_GIT_HARDENING_ARGS, *args],
            cwd=str(cwd),
            input=input_bytes,
            stdin=subprocess.DEVNULL if input_bytes is None else None,
            capture_output=True,
            timeout=timeout,
            check=False,
            env=git_env(),
        )
        return proc.returncode, proc.stdout, proc.stderr
    except Exception as exc:
        return -1, b"", str(exc).encode("utf-8", errors="replace")


def run_git_stdout(
    cwd: Path,
    args: Sequence[str],
    *,
    timeout: float = 10.0,
) -> Tuple[int, bytes]:
    """Run a `git` command in `cwd` and return `(returncode, stdout)`."""
    rc, out, _err = run_git(cwd, args, timeout=timeout)
    return rc, out
