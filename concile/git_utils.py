"""Shared Git subprocess and SHA-256 helpers for workspace evidence and worktrees."""

from __future__ import annotations

import hashlib
import subprocess
from pathlib import Path
from typing import Optional, Sequence, Tuple


def sha256_bytes(data: bytes) -> str:
    """Return lowercase hex SHA-256 digest for `data`."""
    return hashlib.sha256(data).hexdigest()


def run_git(
    cwd: Path,
    args: Sequence[str],
    *,
    input_bytes: Optional[bytes] = None,
    timeout: float = 30.0,
) -> Tuple[int, bytes, bytes]:
    """Run a `git` command in `cwd` and return `(returncode, stdout, stderr)` without raising."""
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            input=input_bytes,
            capture_output=True,
            timeout=timeout,
            check=False,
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
