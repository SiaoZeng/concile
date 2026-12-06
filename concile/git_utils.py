"""Hardened Git subprocess facade and SHA-256 helpers for workspace evidence and worktrees.

Every Git invocation in Concile goes through :func:`run_git`. Concile runs Git inside
repositories it does not control (user workspaces, agent-written worktrees), so the
repository's own configuration, hooks, and the server process environment are treated
as untrusted inputs:

* Environment allowlist: every ``GIT_*`` variable is dropped except the discovery limits
  (``GIT_CEILING_DIRECTORIES``, ``GIT_DISCOVERY_ACROSS_FILESYSTEM``) and the author/committer
  identity. This removes repository redirection (``GIT_DIR``, ``GIT_WORK_TREE``,
  ``GIT_INDEX_FILE``, ``GIT_OBJECT_DIRECTORY``, ``GIT_ALTERNATE_OBJECT_DIRECTORIES``,
  ``GIT_COMMON_DIR``, ``GIT_NAMESPACE``, ``GIT_PREFIX``), config injection (``GIT_CONFIG*``,
  ``GIT_CONFIG_PARAMETERS``), program injection (``GIT_EXTERNAL_DIFF``, ``GIT_EXEC_PATH``,
  ``GIT_SSH*``, ``GIT_ASKPASS``, ``GIT_PAGER``, ``GIT_EDITOR``), pathspec-semantics switches
  (``GIT_*_PATHSPECS``) and trace file writers (``GIT_TRACE*``). An allowlist also covers
  variables added by future Git versions. Concile always addresses repositories through ``cwd``.
* ``GIT_OPTIONAL_LOCKS=0`` so polling ``git status`` on the user's repository never takes the
  optional ``index.lock`` and races the user's own git commands.
* ``GIT_TERMINAL_PROMPT=0`` so Git never blocks waiting for credentials.
* ``GIT_CONFIG_NOSYSTEM`` is intentionally NOT set: the system config is root-owned, so it is
  not attacker-controlled under this threat model (hostile repo-local config/env), but it
  legitimately carries ``safe.directory`` exemptions, credential helpers and platform defaults
  whose removal would break otherwise valid repositories. Env overrides of the system/global
  config path (``GIT_CONFIG_SYSTEM``, ``GIT_CONFIG_GLOBAL``) are still dropped.
* Every call passes ``-c core.fsmonitor=false`` (no repository-configured fsmonitor program
  runs) and, unless the repository opted in (below), ``-c core.hooksPath=/dev/null`` (no
  repository hook runs on ``worktree add``, ``checkout``, ``reset``, index refreshes, ...).
  ``-c`` values propagate to Git child processes via ``GIT_CONFIG_PARAMETERS``.
* stdin is ``/dev/null`` unless bytes are supplied, so Git can never consume the parent's
  stdin (the MCP stdio JSON-RPC stream) or block on it.
* Patches are produced by :func:`diff_patch` with ``--no-ext-diff --no-textconv --no-color
  --src-prefix=a/ --dst-prefix=b/ --unified=3``, so ``diff.external``, textconv drivers,
  ``color.diff=always``, ``diff.noprefix``/``diff.mnemonicPrefix`` and ``diff.context`` cannot
  alter, break, or execute code while producing patch bytes.
* :func:`end_of_options` returns ``["--end-of-options"]`` when the installed Git supports it
  for every subcommand Concile uses (``rev-parse`` gained it last, in Git 2.30), so a
  user-influenced revision can never be parsed as an option. On older Git it returns an empty
  list; callers additionally validate revisions with :func:`validate_commit_id` and separate
  paths with ``--``, so the fallback stays safe.

Git hooks: off by default, per-repository opt-in
------------------------------------------------
Concile-internal Git operations never run repository hooks unless the repository's *local*
config file sets ``concile.allowHooks`` to true::

    git config --local concile.allowHooks true     # run hooks for Concile's git calls here
    git config --local --unset concile.allowHooks  # back to the default (hooks off)

When the opt-in is active, ``core.hooksPath=/dev/null`` is simply not passed, so hooks run
exactly as they would for the user's own ``git`` (``core.hooksPath`` or ``.git/hooks``);
``core.fsmonitor`` stays disabled regardless. The value is read only from the file
``<git-common-dir>/config`` (the file ``git config --local`` writes; linked worktrees share it
with their main repository) via ``git config --file <that file> --no-includes``, so:

* a clone never carries it (``.git/config`` is not part of the transported repository);
* a tracked file cannot enable it, even if the local config ``include.path``/``includeIf``-
  includes a file from the working tree (includes are not followed for this key);
* global, XDG and system config, ``-c`` and ``GIT_CONFIG_*`` / ``GIT_CONFIG_PARAMETERS`` in
  the environment are never consulted for this key;
* a missing, unreadable or non-boolean value, or any Git failure while reading it, means
  hooks stay off (fail closed).

Whoever can write ``.git/config`` can already plant hooks that the user's own ``git commit``
runs, so the opt-in grants nothing an attacker without that write access could obtain.
The resolved config path is cached per ``cwd`` for a few seconds; the value itself is
re-read whenever the file's identity, size or timestamps change, so revoking takes effect
on the next call. Nothing else about the opt-in is exposed.

Locale is left untouched because no caller parses human-readable git output (only
porcelain/``-z``/plumbing output, which is locale-independent); stderr is only surfaced to
users, so it stays in their language.
"""

from __future__ import annotations

import hashlib
import os
import re
import subprocess
import threading
import time
from pathlib import Path
from typing import Dict, List, Mapping, Optional, Sequence, Tuple

from concile.log import get_logger

logger = get_logger(__name__)

DEFAULT_GIT_TIMEOUT_S = 30.0

# `GIT_*` variables that may pass through. Discovery limits only ever narrow repository
# discovery; identity variables only label objects. Nothing here redirects Git to another
# repository, injects configuration, or names a program to execute.
_ENV_ALLOWLIST = frozenset(
    {
        "GIT_CEILING_DIRECTORIES",
        "GIT_DISCOVERY_ACROSS_FILESYSTEM",
        "GIT_AUTHOR_NAME",
        "GIT_AUTHOR_EMAIL",
        "GIT_COMMITTER_NAME",
        "GIT_COMMITTER_EMAIL",
    }
)

_HOOKS_OFF_CONFIG: Tuple[str, ...] = ("-c", "core.hooksPath=/dev/null")
_ALWAYS_CONFIG: Tuple[str, ...] = ("-c", "core.fsmonitor=false")

# Flags that keep diff output free of repository-configured programs and colors.
DIFF_SAFETY_OPTIONS: Tuple[str, ...] = ("--no-ext-diff", "--no-textconv", "--no-color")

# Fixed patch shape: `git apply` expects `a/`/`b/` prefixes and context lines.
PATCH_FORMAT_OPTIONS: Tuple[str, ...] = ("--src-prefix=a/", "--dst-prefix=b/", "--unified=3")

_END_OF_OPTIONS_MIN_VERSION = (2, 30)
_COMMIT_ID_RE = re.compile(r"[0-9a-f]{40,64}")
_VERSION_RE = re.compile(rb"git version (\d+)\.(\d+)")

_version_lock = threading.Lock()
_version_cache: Optional[Tuple[int, int]] = None
_version_probed = False

_HOOKS_OPT_IN_KEY = "concile.allowHooks"
_PROBE_TIMEOUT_S = 10.0
_CONFIG_PATH_TTL_S = 5.0
_OPT_IN_CACHE_MAX = 256
_opt_in_lock = threading.Lock()
# cwd -> (expires_at_monotonic, `<git-common-dir>/config`)
_config_path_cache: Dict[str, Tuple[float, Path]] = {}
# config path -> (stat signature, hooks allowed)
_opt_in_cache: Dict[str, Tuple[Tuple[int, int, int, int, int], bool]] = {}


def sha256_bytes(data: bytes) -> str:
    """Return lowercase hex SHA-256 digest for `data`."""
    return hashlib.sha256(data).hexdigest()


def git_env(base: Optional[Mapping[str, str]] = None) -> Dict[str, str]:
    """Return a scrubbed copy of `base` (default `os.environ`) suitable for running Git."""
    source = os.environ if base is None else base
    env = {k: v for k, v in source.items() if not k.startswith("GIT_") or k in _ENV_ALLOWLIST}
    env["GIT_OPTIONAL_LOCKS"] = "0"
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


def validate_commit_id(value: object) -> str:
    """Return `value` if it is a full lowercase SHA-1/SHA-256 object id, else raise `ValueError`."""
    text = value if isinstance(value, str) else ""
    if not _COMMIT_ID_RE.fullmatch(text):
        raise ValueError(f"expected a full lowercase hex commit id (40-64 chars), got {value!r}")
    return text


def _spawn(
    cwd: Path,
    argv: List[str],
    input_bytes: Optional[bytes],
    timeout: float,
    label: str,
) -> Tuple[int, bytes, bytes]:
    try:
        proc = subprocess.run(
            argv,
            cwd=str(cwd),
            input=input_bytes,
            stdin=subprocess.DEVNULL if input_bytes is None else None,
            capture_output=True,
            timeout=timeout,
            check=False,
            env=git_env(),
        )
    except subprocess.TimeoutExpired:
        logger.info("git %s timed out after %.1fs in %s", label, timeout, cwd)
        return -1, b"", f"git timed out after {timeout:.1f}s".encode("utf-8")
    except Exception as exc:
        # Contract: never raise. Fail-closed callers treat any negative return code as
        # "Git did not complete", so every spawn failure must map onto that code path.
        logger.warning("git %s could not be started in %s: %s", label, cwd, exc)
        return -1, b"", str(exc).encode("utf-8", errors="replace")
    return proc.returncode, proc.stdout, proc.stderr


def _probe(cwd: Path, args: Sequence[str], label: str) -> Tuple[int, bytes, bytes]:
    """Run a fully hardened (hooks always off) Git probe used to evaluate the hooks opt-in."""
    return _spawn(cwd, ["git", *_HOOKS_OFF_CONFIG, *_ALWAYS_CONFIG, *args], None, _PROBE_TIMEOUT_S, label)


def _local_config_path(cwd: Path) -> Optional[Path]:
    """Return `<git-common-dir>/config` for the repository at `cwd`, or None if not a repository."""
    key = str(cwd)
    now = time.monotonic()
    with _opt_in_lock:
        hit = _config_path_cache.get(key)
    if hit is not None and hit[0] > now:
        return hit[1]
    rc, out, _err = _probe(cwd, ["rev-parse", "--git-common-dir"], "rev-parse")
    if rc != 0:
        return None  # not a repository (or Git failed): hooks stay off; not cached
    raw = out[:-1] if out.endswith(b"\n") else out
    if not raw:
        return None
    path = cwd / os.fsdecode(raw) / "config"  # an absolute result replaces `cwd`
    with _opt_in_lock:
        if len(_config_path_cache) >= _OPT_IN_CACHE_MAX:
            _config_path_cache.clear()
        _config_path_cache[key] = (now + _CONFIG_PATH_TTL_S, path)
    return path


def _hooks_opted_in(cwd: Path) -> bool:
    """Return True only if the repository's local config file itself sets `concile.allowHooks`."""
    config = _local_config_path(cwd)
    if config is None:
        return False
    try:
        st = os.stat(config)
    except OSError:
        return False
    signature = (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)
    key = str(config)
    with _opt_in_lock:
        hit = _opt_in_cache.get(key)
    if hit is not None and hit[0] == signature:
        return hit[1]
    # `--file` reads exactly this file: no global/system/env/`-c` config, and `--no-includes`
    # keeps `include.path`/`includeIf` targets (possibly tracked files) out of the lookup.
    rc, out, err = _probe(
        config.parent,
        ["config", "--file", str(config), "--no-includes", "--bool", "--get", _HOOKS_OPT_IN_KEY],
        "config",
    )
    if rc not in (0, 1):
        # Invalid boolean, unreadable file, spawn failure or timeout: fail closed, re-read next call.
        logger.warning(
            "ignoring %s in %s (git config rc=%s): %s",
            _HOOKS_OPT_IN_KEY,
            config,
            rc,
            err.decode("utf-8", errors="replace").strip()[:200],
        )
        return False
    allowed = rc == 0 and out.strip() == b"true"
    if allowed:
        logger.info("git hooks enabled for Concile git calls by %s=true in %s", _HOOKS_OPT_IN_KEY, config)
    with _opt_in_lock:
        if len(_opt_in_cache) >= _OPT_IN_CACHE_MAX:
            _opt_in_cache.clear()
        _opt_in_cache[key] = (signature, allowed)
    return allowed


def run_git(
    cwd: Path,
    args: Sequence[str],
    *,
    input_bytes: Optional[bytes] = None,
    timeout: float = DEFAULT_GIT_TIMEOUT_S,
    global_options: Sequence[str] = (),
) -> Tuple[int, bytes, bytes]:
    """Run hardened `git <global_options> <args>` in `cwd`; return `(returncode, stdout, stderr)`.

    Never raises for process failures: a spawn error or timeout yields returncode `-1`
    with the reason in stderr. Negative return codes therefore always mean "Git did not
    complete" and callers that must fail closed treat them as such.
    """
    cwd = Path(cwd)
    hooks = () if _hooks_opted_in(cwd) else _HOOKS_OFF_CONFIG
    argv = ["git", *hooks, *_ALWAYS_CONFIG, *global_options, *args]
    label = next((a for a in args if not a.startswith("-")), "")
    return _spawn(cwd, argv, input_bytes, timeout, label)


def run_git_stdout(
    cwd: Path,
    args: Sequence[str],
    *,
    timeout: float = 10.0,
    global_options: Sequence[str] = (),
) -> Tuple[int, bytes]:
    """Run hardened `git` in `cwd` and return `(returncode, stdout)`."""
    rc, out, _err = run_git(cwd, args, timeout=timeout, global_options=global_options)
    return rc, out


def diff_patch(
    cwd: Path,
    args: Sequence[str],
    *,
    binary: bool = True,
    timeout: float = DEFAULT_GIT_TIMEOUT_S,
    global_options: Sequence[str] = (),
) -> Tuple[int, bytes, bytes]:
    """Run `git diff` producing an applyable patch regardless of repository diff configuration.

    `args` follow the fixed safety and format options (for example
    `[*end_of_options(), base_commit, "--", path]` or `["--no-index", "--", "/dev/null", rel]`).
    """
    fixed = [*DIFF_SAFETY_OPTIONS, *PATCH_FORMAT_OPTIONS]
    if binary:
        fixed.append("--binary")
    return run_git(cwd, ["diff", *fixed, *args], timeout=timeout, global_options=global_options)


def git_version() -> Optional[Tuple[int, int]]:
    """Return the installed Git `(major, minor)` version (cached), or None if undeterminable."""
    global _version_cache, _version_probed
    with _version_lock:
        if _version_probed:
            return _version_cache
    rc, out, _err = _spawn(Path("/"), ["git", "--version"], None, 10.0, "--version")
    match = _VERSION_RE.search(out) if rc == 0 else None
    version = (int(match.group(1)), int(match.group(2))) if match else None
    if version is None:
        logger.warning("could not determine git version (rc=%s); --end-of-options disabled", rc)
    with _version_lock:
        _version_cache, _version_probed = version, True
    return version


def end_of_options() -> List[str]:
    """Return `["--end-of-options"]` when supported by the installed Git, else `[]`."""
    version = git_version()
    if version is not None and version >= _END_OF_OPTIONS_MIN_VERSION:
        return ["--end-of-options"]
    return []
