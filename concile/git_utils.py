"""Hardened Git subprocess facade and SHA-256 helpers for workspace evidence and worktrees.

Every Git invocation in Concile goes through :func:`run_git`. Concile's worker is not
sandboxed, but it runs Git inside directories that sandboxed seat agents can write to: the
room workspace (``workspace-edit`` seats, non-Git single-writer rooms where an agent can
``git init``) and each seat's Concile-managed linked worktree. Whatever such an agent can
write -- the worktree's ``.git`` pointer file, ``.git/config``, ``.git/info/attributes``,
``.gitattributes``, ``.gitmodules``, nested repositories -- is therefore attacker input,
and Git must never turn it into a program that Concile executes. The facade enforces:

* Environment allowlist: every ``GIT_*`` variable is dropped except the discovery limits
  (``GIT_CEILING_DIRECTORIES``, ``GIT_DISCOVERY_ACROSS_FILESYSTEM``) and the author/committer
  identity. This removes repository redirection (``GIT_DIR``, ``GIT_WORK_TREE``,
  ``GIT_INDEX_FILE``, ``GIT_OBJECT_DIRECTORY``, ``GIT_ALTERNATE_OBJECT_DIRECTORIES``,
  ``GIT_COMMON_DIR``, ``GIT_NAMESPACE``, ``GIT_PREFIX``), config injection (``GIT_CONFIG*``,
  ``GIT_CONFIG_PARAMETERS``), program injection (``GIT_EXTERNAL_DIFF``, ``GIT_EXEC_PATH``,
  ``GIT_SSH*``, ``GIT_ASKPASS``, ``GIT_PAGER``, ``GIT_EDITOR``), pathspec-semantics switches
  (``GIT_*_PATHSPECS``) and trace file writers (``GIT_TRACE*``). An allowlist also covers
  variables added by future Git versions.
* ``GIT_OPTIONAL_LOCKS=0`` so polling ``git status`` never takes the optional ``index.lock``
  and races the user's own git commands; ``GIT_TERMINAL_PROMPT=0`` so Git never blocks on
  credentials; ``GIT_NO_LAZY_FETCH=1`` (Git 2.45+) so a partial-clone promisor remote named by
  repository config can never make a local read start a transport (``ext::``, ``core.sshCommand``,
  credential helpers). Concile's own Git calls never use the network.
* ``GIT_CONFIG_NOSYSTEM`` is intentionally NOT set: the system config is root-owned, not
  attacker-controlled, and legitimately carries ``safe.directory`` exemptions and platform
  defaults. Env overrides of the system/global config path are still dropped.
* Repository pinning (no ``.git`` discovery through agent-writable pointers):

  - Concile-managed linked worktrees (directories below a root registered with
    :func:`register_managed_worktrees`) always run with ``--git-dir=<admin dir>
    --work-tree=<worktree>``. The admin dir is looked up in the trusted main repository
    (``<common-dir>/worktrees/*/gitdir``), never read from the worktree's ``.git`` file, and
    that file must still point to it; otherwise the call fails closed (return code ``-1``)
    without starting Git. A seat can therefore not redirect Concile to a gitdir whose
    config, hooks or attributes it wrote.
  - Any other repository runs with ``--work-tree=<directory holding the discovered .git>``,
    so ``core.worktree`` in repository config cannot redirect reads or ``git apply`` writes
    outside the workspace. The gitdir itself is still discovered by Git, so ``safe.directory``
    ownership checks keep applying.
* Every call passes ``-c core.fsmonitor=false`` (no fsmonitor program), ``-c
  submodule.recurse=false`` (``checkout``/``reset`` never recurse into submodules) and, unless
  the repository is on the hooks allowlist (below), ``-c core.hooksPath=/dev/null``.
* Repository-controlled content filters never run. Before each call the facade classifies
  every configured filter driver from ``git config -z --list --show-origin --show-scope``
  (reading config executes nothing). A driver is trusted -- and runs normally, e.g. the
  global ``filter.lfs.*`` written by ``git lfs install`` -- only if every one of its keys comes
  from ``global``/``system`` scope in a file outside the repository's work trees and git
  dirs (realpath, so a symlink into the repository does not count). A key from ``local`` or
  ``worktree`` scope (``<common-dir>/config``, ``config.worktree``), from any file they include,
  from Git's ``unknown`` scope, or from a global include that resolves into the repository
  taints the whole driver, which is blanked with ``-c filter.<name>.clean= -c
  filter.<name>.smudge= -c filter.<name>.process= -c filter.<name>.required=false``.
  Command-line config wins over every file, so no ``filter=<name>`` attribute can start a
  tainted driver during ``status``, ``diff``, ``apply``, ``checkout``, ``reset`` or ``worktree
  add``. A tainted name that cannot be a ``-c`` key (contains ``=``) fails the call closed; on
  Git < 2.26 (no ``--show-scope``) every driver is blanked. The classification is cached per
  location and revalidated on every call by the stat signatures (device, inode, size, mtime,
  ctime) of every config file involved -- local, worktree, global, XDG, system, include targets
  and, for ``includeIf "onbranch:"``, ``HEAD`` -- including files that do not exist yet, so any
  config change forces a fresh listing.
* Even a user-owned driver runs only while no seat has *sandboxed* write access to the
  repository's main work tree. The answer comes from persisted room/seat configuration
  (registered via :func:`register_filter_trust_source`; ``EventLog`` recomputes it whenever its
  change token moves): a seat in ``workspace-edit`` (or any unknown writing mode) whose execution
  scope is a main workspace -- not its Concile-managed linked worktree -- taints every repository
  that contains, or is contained in, that workspace (or its ``extra_dirs``), including the
  repository's linked worktrees, which share its config. ``read-only``/plan-mode seats write
  nothing; ``full-access``/``turbo`` seats run unsandboxed and can already execute anything as the
  user, so they add no vector. While the registry is uninitialized (``git_utils`` used
  standalone) or any source fails, every driver is blanked. This also closes the driver
  program's own config surface: git-lfs reads ``lfs.customtransfer.*.path``,
  ``lfs.extension.*`` and credential/ssh settings from ``.git/config``, so a user-owned ``lfs``
  driver must never run where a sandboxed seat can write that file. Seat-written
  ``.gitattributes`` (and ``.lfsconfig``) can still route worktree paths through a user-owned
  driver; Git LFS installed with ``--local`` is blanked, so Concile then sees pointer files.
* ``status`` and ``diff`` always run with ``--ignore-submodules=dirty`` (inserted by the
  facade; a conflicting caller value is a programming error). Without it Git spawns
  ``git status`` inside every populated submodule -- a nested repository whose config,
  filters and attributes an agent may have written, and whose driver names the superproject
  config does not know. ``.gitmodules`` ``ignore=none`` cannot override a command-line value.
* stdin is ``/dev/null`` unless bytes are supplied, so Git can never consume the parent's
  stdin (the MCP stdio JSON-RPC stream) or block on it.
* Patches are produced by :func:`diff_patch` with ``--no-ext-diff --no-textconv --no-color
  --src-prefix=a/ --dst-prefix=b/ --unified=3``, so ``diff.external``, per-driver diff commands,
  textconv drivers, ``color.diff=always``, ``diff.noprefix``/``diff.mnemonicPrefix`` and
  ``diff.context`` cannot alter, break, or execute code while producing patch bytes.
* Not reachable by construction: pagers and editors (stdout is a pipe, no command Concile
  runs opens an editor), aliases (only built-in subcommands are used), merge drivers (no
  merge, ``checkout -m`` or ``apply --3way``), ``gpg.program`` (nothing signs or verifies),
  ``core.sshCommand``/``credential.helper``/``remote.*``/``uploadpack.*`` (no transport).
* :func:`end_of_options` returns ``["--end-of-options"]`` when the installed Git supports it
  for every subcommand Concile uses (``rev-parse`` gained it last, in Git 2.30), so a
  user-influenced revision can never be parsed as an option. On older Git it returns an empty
  list; callers additionally validate revisions with :func:`validate_commit_id` and separate
  paths with ``--``, so the fallback stays safe.

Residual risk: when an agent can write the *main* workspace's ``.git`` directory (a
``workspace-edit`` seat working directly in the room workspace under a provider whose sandbox
does not protect ``.git``), it can change the filter configuration between the enumeration
and the actual call. The same agent can already plant hooks and filters that the user's own
``git`` runs; the per-seat linked worktree flow keeps ``.git`` out of the seat's reach.

Git hooks: off by default, opt-in from Concile's own data directory
--------------------------------------------------------------------
Concile-internal Git operations never run repository hooks unless the repository is listed
in a hooks allowlist file that Concile owns, ``<data_dir>/git-hooks-allowlist`` (registered
with :func:`register_hooks_allowlist`). One absolute path per line, ``#`` starts a comment;
an entry names a repository's top-level directory or its git common dir (``.../.git``)::

    echo /path/to/repo >> ~/.concile/git-hooks-allowlist   # run hooks for Concile's git calls
    # remove the line again to return to the default (hooks off)

The opt-in lives outside every repository on purpose: an agent that can write a
workspace's ``.git/config`` or redirect a worktree's ``.git`` file must not be able to turn
hooks on, and a clone, tracked file, include, global/system config or the process
environment cannot either. The file is ignored (hooks stay off, a warning is logged) unless
it is a regular file owned by the current user and not writable by group or others. It is
re-read whenever its identity, size or timestamps change, so revoking takes effect on the next
call. A repository matches when the realpath of its git common dir (for a managed linked
worktree: the main repository's, taken from the pinned admin dir) equals an entry or
``<entry>/.git``. When the opt-in is active, ``core.hooksPath=/dev/null`` is simply not passed,
so hooks run exactly as for the user's own ``git``; ``core.fsmonitor`` and content filters stay
disabled regardless. Opting in means trusting the repository's hook code; with a relative
``core.hooksPath`` (for example husky's ``.husky/_``) that code lives in the worktree, where
writer seats can edit it.

Locale is left untouched because no caller parses human-readable git output (only
porcelain/``-z``/plumbing output, which is locale-independent); stderr is only surfaced to
users, so it stays in their language.
"""

from __future__ import annotations

import hashlib
import os
import re
import stat
import subprocess
import threading
from pathlib import Path
from typing import Callable, Dict, FrozenSet, Iterable, List, Mapping, NamedTuple, Optional, Sequence, Set, Tuple, Union

from concile.log import RateLimiter, get_logger

logger = get_logger(__name__)
_LIMITER = RateLimiter(60.0)

DEFAULT_GIT_TIMEOUT_S = 30.0

# File name, inside Concile's data directory, of the per-repository hooks opt-in list.
HOOKS_ALLOWLIST_FILENAME = "git-hooks-allowlist"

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
_ALWAYS_CONFIG: Tuple[str, ...] = ("-c", "core.fsmonitor=false", "-c", "submodule.recurse=false")

# `status`/`diff` without this spawn `git status` inside populated (possibly agent-made) submodules.
SUBMODULE_SAFETY_OPTION = "--ignore-submodules=dirty"
_SUBMODULE_GUARDED = frozenset({"status", "diff"})

# Flags that keep diff output free of repository-configured programs, colors and submodule probes.
DIFF_SAFETY_OPTIONS: Tuple[str, ...] = ("--no-ext-diff", "--no-textconv", "--no-color", SUBMODULE_SAFETY_OPTION)

# Fixed patch shape: `git apply` expects `a/`/`b/` prefixes and context lines.
PATCH_FORMAT_OPTIONS: Tuple[str, ...] = ("--src-prefix=a/", "--dst-prefix=b/", "--unified=3")

_END_OF_OPTIONS_MIN_VERSION = (2, 30)
_COMMIT_ID_RE = re.compile(r"[0-9a-f]{40,64}")
_VERSION_RE = re.compile(rb"git version (\d+)\.(\d+)")
_GITDIR_POINTER_RE = re.compile(rb"gitdir: ([^\r\n]+)\r?\n?")

_version_lock = threading.Lock()
_version_cache: Optional[Tuple[int, int]] = None
_version_probed = False

_PROBE_TIMEOUT_S = 10.0
_POINTER_MAX_BYTES = 4096
_ALLOWLIST_MAX_BYTES = 64 * 1024

# Resolver contract: given a managed worktree directory, return the trusted main repository's
# work tree recorded by Concile (or None if the directory is not a Concile-managed worktree).
ManagedWorktreeResolver = Callable[[Path], Optional[Path]]

_registry_lock = threading.Lock()
# realpath of a managed worktrees root -> resolver
_managed_roots: Dict[str, ManagedWorktreeResolver] = {}
# worktree realpath -> (main work tree realpath, admin dir realpath)
_admin_dir_cache: Dict[str, Tuple[str, str]] = {}
# hooks allowlist file paths (insertion ordered)
_hooks_allowlist_files: Dict[str, None] = {}
# allowlist file path -> (stat signature, entries)
_allowlist_cache: Dict[str, Tuple[Tuple[int, int, int, int, int], Tuple[str, ...]]] = {}
# location key -> (((config path, stat signature), ...), ((driver, user-owned), ...))
_filter_cache: Dict[Tuple[str, ...], Tuple[Tuple[Tuple[str, object], ...], Tuple[Tuple[str, bool], ...]]] = {}

# Provider contract: return the directories in which some seat has *sandboxed* write access to a
# main work tree (from persisted room/seat config), or None once the source is retired.
FilterTrustProvider = Callable[[], Optional[Iterable[str]]]
# source key -> provider (empty registry = never initialized = no global driver is trusted)
_filter_trust_sources: Dict[str, FilterTrustProvider] = {}

# `git config --show-scope` (needed to tell user-owned from repository-controlled drivers).
_SHOW_SCOPE_MIN_VERSION = (2, 26)
_TRUSTED_FILTER_SCOPES = frozenset({"global", "system"})


class GitTrustError(RuntimeError):
    """Concile refused to run Git because the repository location could not be pinned safely."""


def sha256_bytes(data: bytes) -> str:
    """Return lowercase hex SHA-256 digest for `data`."""
    return hashlib.sha256(data).hexdigest()


def git_env(base: Optional[Mapping[str, str]] = None) -> Dict[str, str]:
    """Return a scrubbed copy of `base` (default `os.environ`) suitable for running Git."""
    source = os.environ if base is None else base
    env = {k: v for k, v in source.items() if not k.startswith("GIT_") or k in _ENV_ALLOWLIST}
    env["GIT_OPTIONAL_LOCKS"] = "0"
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_NO_LAZY_FETCH"] = "1"
    return env


def validate_commit_id(value: object) -> str:
    """Return `value` if it is a full lowercase SHA-1/SHA-256 object id, else raise `ValueError`."""
    text = value if isinstance(value, str) else ""
    if not _COMMIT_ID_RE.fullmatch(text):
        raise ValueError(f"expected a full lowercase hex commit id (40-64 chars), got {value!r}")
    return text


def register_managed_worktrees(root: Union[str, Path], resolver: ManagedWorktreeResolver) -> None:
    """Declare `root/<room>/<seat>` directories as Concile-managed linked worktrees.

    Git calls below `root` are pinned to the admin dir that the main repository returned by
    `resolver` records for the worktree; anything that cannot be pinned fails closed.
    """
    with _registry_lock:
        _managed_roots[os.path.realpath(str(root))] = resolver
        _admin_dir_cache.clear()


def register_hooks_allowlist(path: Union[str, Path]) -> None:
    """Add a Concile-owned hooks allowlist file (see module docstring) to the opt-in sources."""
    with _registry_lock:
        _hooks_allowlist_files[os.path.realpath(str(path))] = None


def register_filter_trust_source(key: str, provider: FilterTrustProvider) -> None:
    """Register (or replace) the source of seat-writable main work trees for filter trust.

    While no source is registered, or any source fails, every filter driver is blanked.
    """
    with _registry_lock:
        _filter_trust_sources[str(key)] = provider


def _within(path: str, root: str) -> bool:
    return path == root or path.startswith(root.rstrip(os.sep) + os.sep)


def _seat_writable_roots() -> Optional[FrozenSet[str]]:
    """Union of all sources' seat-writable directories, or None if unknown (fail closed)."""
    with _registry_lock:
        sources = list(_filter_trust_sources.items())
    roots: Set[str] = set()
    live = 0
    for key, provider in sources:
        try:
            result = provider()
        except Exception as exc:  # noqa: BLE001 - any provider failure fails closed (all drivers blanked), logged
            if _LIMITER.allow(f"trust-source:{key}"):
                logger.warning("filter trust source %s failed; blanking every filter driver: %s", key, exc)
            return None
        if result is None:
            with _registry_lock:
                if _filter_trust_sources.get(key) is provider:
                    del _filter_trust_sources[key]
            continue
        live += 1
        roots.update(os.path.realpath(os.path.expanduser(str(r))) for r in result if r)
    return frozenset(roots) if live else None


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
        logger.warning("git %s could not be started in %s", label, cwd, exc_info=True)
        return -1, b"", str(exc).encode("utf-8", errors="replace")
    return proc.returncode, proc.stdout, proc.stderr


def _probe(cwd: Path, pins: Sequence[str], args: Sequence[str], label: str) -> Tuple[int, bytes, bytes]:
    """Run an internal read-only Git probe: hooks off, no filters needed (nothing reads content)."""
    return _spawn(cwd, ["git", *_HOOKS_OFF_CONFIG, *_ALWAYS_CONFIG, *pins, *args], None, _PROBE_TIMEOUT_S, label)


# ------------------------------------------------------------------ repository pinning


class _Location(NamedTuple):
    """Where a Git call runs: pins to pass, and the repository-controlled directories."""

    pins: Tuple[str, ...]
    in_repo: bool
    cwd_real: str
    # Directories whose contents a seat may control (work trees, git dirs, common dir).
    repo_roots: Tuple[str, ...]
    git_dir: Optional[str]
    common_dir: Optional[str]


def _is_git_dir(path: str) -> bool:
    return (
        os.path.isfile(os.path.join(path, "HEAD"))
        and os.path.isdir(os.path.join(path, "objects"))
        and os.path.isdir(os.path.join(path, "refs"))
    )


def _common_dir_of(git_dir: str) -> str:
    """Resolve `<git_dir>/commondir` (linked worktrees) without trusting it for anything but roots."""
    try:
        raw = _read_small(os.path.join(git_dir, "commondir")).strip()
    except (OSError, GitTrustError):
        return git_dir
    return os.path.realpath(os.path.join(git_dir, os.fsdecode(raw))) if raw else git_dir


def _roots(*paths: Optional[str]) -> Tuple[str, ...]:
    out: List[str] = []
    for path in paths:
        if not path:
            continue
        real = os.path.realpath(path)
        if real not in out:
            out.append(real)
        if os.path.basename(real) == ".git" and os.path.dirname(real) not in out:
            out.append(os.path.dirname(real))  # the main work tree that holds this `.git`
    return tuple(out)


def _discover(cwd_real: str) -> _Location:
    """Mirror Git's upward `.git` discovery and pin the work tree it finds."""
    cur = cwd_real
    while True:
        dotgit = os.path.join(cur, ".git")
        if os.path.isfile(dotgit) or (os.path.isdir(dotgit) and _is_git_dir(dotgit)):
            git_dir: Optional[str] = None
            if os.path.isdir(dotgit):
                git_dir = os.path.realpath(dotgit)
            else:
                try:
                    git_dir = os.path.realpath(_pointer_target(dotgit, cur))
                except (OSError, GitTrustError):
                    git_dir = None  # Git itself will reject the pointer
            common = _common_dir_of(git_dir) if git_dir else None
            return _Location((f"--work-tree={cur}",), True, cwd_real, _roots(cur, git_dir, common), git_dir, common)
        if _is_git_dir(cur):
            # Inside a git dir or bare repository: there is no work tree to pin.
            common = _common_dir_of(cur)
            return _Location((), True, cwd_real, _roots(cur, common), cur, common)
        parent = os.path.dirname(cur)
        if parent == cur:
            return _Location((), False, cwd_real, (), None, None)
        cur = parent


def _keep_last_component(path: str) -> str:
    """Resolve symlinks in the parent only, so a symlinked final component never matches."""
    return os.path.join(os.path.realpath(os.path.dirname(path)), os.path.basename(path))


def _read_small(path: str) -> bytes:
    """Read a small regular file without following a symlinked final component."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise GitTrustError(f"{path} is not a regular file")
        return os.read(fd, _POINTER_MAX_BYTES + 1)
    finally:
        os.close(fd)


def _pointer_target(pointer_file: str, base_dir: str) -> str:
    raw = _read_small(pointer_file)
    match = _GITDIR_POINTER_RE.fullmatch(raw) if len(raw) <= _POINTER_MAX_BYTES else None
    if match is None:
        raise GitTrustError(f"{pointer_file} is not a gitdir pointer")
    return os.path.join(base_dir, os.fsdecode(match.group(1)))


def _find_admin_dir(main_real: str, wt_real: str) -> str:
    """Return the admin dir that the trusted main repository records for `wt_real`."""
    rc, out, err = run_git(Path(main_real), ["rev-parse", "--git-common-dir"], timeout=_PROBE_TIMEOUT_S)
    raw = out[:-1] if out.endswith(b"\n") else out
    if rc != 0 or not raw:
        raise GitTrustError(
            f"main repository {main_real} is not readable: {err.decode('utf-8', errors='replace').strip()[:200]}"
        )
    admin_root = os.path.join(os.path.realpath(os.path.join(main_real, os.fsdecode(raw))), "worktrees")
    expected = os.path.join(wt_real, ".git")
    try:
        names = sorted(os.listdir(admin_root))
    except OSError as exc:
        raise GitTrustError(f"main repository {main_real} has no linked worktrees: {exc}") from exc
    for name in names:
        admin = os.path.join(admin_root, name)
        if os.path.islink(admin) or not os.path.isdir(admin):
            continue
        try:
            recorded = _read_small(os.path.join(admin, "gitdir")).strip()
        except (OSError, GitTrustError):
            if _LIMITER.allow("could not read a git worktree gitdir record; skipping it"):
                logger.debug("could not read a git worktree gitdir record; skipping it", exc_info=True)
            continue
        if recorded and _keep_last_component(os.path.join(admin, os.fsdecode(recorded))) == expected:
            return os.path.realpath(admin)
    raise GitTrustError(f"{wt_real} is not a registered linked worktree of {main_real}")


def _verify_worktree_pointer(wt_real: str, admin_real: str) -> None:
    try:
        target = _pointer_target(os.path.join(wt_real, ".git"), wt_real)
    except OSError as exc:
        raise GitTrustError(f"{wt_real}/.git is unreadable: {exc}") from exc
    if os.path.realpath(target) != admin_real:
        raise GitTrustError(f"{wt_real}/.git no longer points to the worktree's admin dir {admin_real}")


def _managed_location(cwd_real: str) -> Optional[_Location]:
    """Return a `--git-dir/--work-tree` pinned location if `cwd_real` lies in a managed root."""
    with _registry_lock:
        roots = list(_managed_roots.items())
    for root, resolver in roots:
        if cwd_real != root and not cwd_real.startswith(root + os.sep):
            continue
        parts = cwd_real[len(root):].split(os.sep)[1:3]
        if len(parts) < 2 or not all(parts):
            raise GitTrustError(f"{cwd_real} is not inside a Concile-managed worktree")
        wt_real = os.path.join(root, *parts)
        try:
            main = resolver(Path(wt_real))
        except Exception as exc:
            raise GitTrustError(f"no trusted record for worktree {wt_real}: {exc}") from exc
        if main is None:
            raise GitTrustError(f"{wt_real} is not a Concile-managed worktree")
        main_real = os.path.realpath(str(main))
        if any(main_real == r or main_real.startswith(r + os.sep) for r, _ in roots):
            raise GitTrustError(f"main repository {main_real} lies inside a managed worktree root")
        with _registry_lock:
            cached = _admin_dir_cache.get(wt_real)
        admin_real = cached[1] if cached is not None and cached[0] == main_real else ""
        if admin_real:
            try:
                recorded = _read_small(os.path.join(admin_real, "gitdir")).strip()
                still_registered = _keep_last_component(
                    os.path.join(admin_real, os.fsdecode(recorded))
                ) == os.path.join(wt_real, ".git")
            except (OSError, GitTrustError):
                still_registered = False
            if not still_registered:
                admin_real = ""
        if not admin_real:
            admin_real = _find_admin_dir(main_real, wt_real)
            with _registry_lock:
                if len(_admin_dir_cache) >= 256:
                    _admin_dir_cache.clear()
                _admin_dir_cache[wt_real] = (main_real, admin_real)
        _verify_worktree_pointer(wt_real, admin_real)
        common = _common_dir_of(admin_real)
        return _Location(
            (f"--git-dir={admin_real}", f"--work-tree={wt_real}"),
            True,
            cwd_real,
            _roots(wt_real, admin_real, common, main_real),
            admin_real,
            common,
        )
    return None


def _location(cwd: Path) -> _Location:
    """Resolve where a Git call in `cwd` runs; raise `GitTrustError` to fail closed."""
    cwd_real = os.path.realpath(str(cwd))
    return _managed_location(cwd_real) or _discover(cwd_real)


# ------------------------------------------------------------------ filters and hooks


def _blank_driver(driver: str) -> List[str]:
    if "=" in driver or "\n" in driver:
        raise GitTrustError(f"filter driver name {driver!r} cannot be neutralized")
    options: List[str] = []
    for key, value in (("clean", ""), ("smudge", ""), ("process", ""), ("required", "false")):
        options += ["-c", f"filter.{driver}.{key}={value}"]
    return options


def _driver_of(key: str) -> str:
    driver, sep, _var = key[len("filter."):].rpartition(".")
    return driver if sep else ""  # `filter.<var>` without a subsection is not a driver


def _blank_all_filters(cwd: Path, loc: _Location) -> Tuple[str, ...]:
    """Fallback for Git < 2.26 (no `--show-scope`): blank every configured driver, uncached."""
    rc, out, err = _probe(cwd, loc.pins, ["config", "-z", "--name-only", "--get-regexp", r"^filter\."], "config")
    if rc == 1 and not out:
        return ()
    if rc != 0:
        raise GitTrustError(
            f"cannot enumerate filter drivers (git config rc={rc}): "
            f"{err.decode('utf-8', errors='replace').strip()[:200]}"
        )
    drivers = {_driver_of(os.fsdecode(raw)) for raw in out.split(b"\0") if raw.startswith(b"filter.")}
    options: List[str] = []
    for driver in sorted(d for d in drivers if d):
        options += _blank_driver(driver)
    return tuple(options)


def _file_signature(path: str) -> object:
    try:
        st = os.stat(path)
    except FileNotFoundError:
        return None
    except OSError as exc:
        return ("error", exc.errno)
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


def _config_candidates(loc: _Location) -> Set[str]:
    """Config files Git reads for this location even when they do not exist yet."""
    env = git_env()
    paths: Set[str] = set()
    home = env.get("HOME", "")
    if home:
        paths.add(os.path.join(home, ".gitconfig"))
    xdg = env.get("XDG_CONFIG_HOME") or (os.path.join(home, ".config") if home else "")
    if xdg:
        paths.add(os.path.join(xdg, "git", "config"))
    if loc.common_dir:
        paths.add(os.path.join(loc.common_dir, "config"))
    if loc.git_dir:
        paths.add(os.path.join(loc.git_dir, "config.worktree"))
    return paths


def _classify_listing(out: bytes, loc: _Location) -> Tuple[Set[str], Dict[str, bool]]:
    """Parse `git config -z --list --show-origin --show-scope` into (watched files, driver trust)."""
    home = git_env().get("HOME", "")
    watched: Set[str] = set()
    trusted: Dict[str, bool] = {}
    fields = out.split(b"\0")
    for idx in range(0, len(fields) - 2, 3):
        scope = os.fsdecode(fields[idx])
        origin = os.fsdecode(fields[idx + 1])
        key, _nl, value = os.fsdecode(fields[idx + 2]).partition("\n")
        origin_file = origin[len("file:"):] if origin.startswith("file:") else ""
        if origin_file and os.path.isabs(origin_file):
            watched.add(origin_file)
        if key == "include.path" or (key.startswith("includeif.") and key.endswith(".path")):
            if value.startswith("~/") and home:
                target = os.path.join(home, value[2:])
            elif os.path.isabs(value):
                target = value
            else:
                target = os.path.join(os.path.dirname(origin_file), value) if origin_file else ""
            if target:
                watched.add(target)
            if key.startswith("includeif.onbranch:") and loc.git_dir:
                watched.add(os.path.join(loc.git_dir, "HEAD"))
        if not key.startswith("filter."):
            continue
        driver = _driver_of(key)
        if not driver:
            continue
        real = os.path.realpath(origin_file) if origin_file and os.path.isabs(origin_file) else ""
        key_trusted = (
            scope in _TRUSTED_FILTER_SCOPES
            and bool(real)
            and not any(real == r or real.startswith(r + os.sep) for r in loc.repo_roots)
        ) or scope == "command"
        trusted[driver] = trusted.get(driver, True) and key_trusted
    return watched, trusted


def _driver_options(user_owned: Mapping[str, bool], loc: _Location) -> Tuple[str, ...]:
    """Blank repository-controlled drivers, and user-owned ones where a seat can write `.git`."""
    seat_writes_repo = False
    if any(user_owned.values()):  # only user-owned drivers need the (cached) DB-backed answer
        writable = _seat_writable_roots()
        seat_writes_repo = writable is None or any(
            _within(repo, root) or _within(root, repo) for root in writable for repo in loc.repo_roots
        )
    options: List[str] = []
    for driver in sorted(user_owned):
        if seat_writes_repo or not user_owned[driver]:
            options += _blank_driver(driver)
    return tuple(options)


def _filter_overrides(cwd: Path, loc: _Location) -> Tuple[str, ...]:
    """Return `-c` options that blank every filter driver a repository could control.

    A driver is user-owned only if every one of its keys comes from global/system scope in a
    file outside the repository's work trees and git dirs. Any key from local/worktree scope, an
    include of such a file, an unknown scope, or a file inside the repository taints the whole
    driver, which is blanked. A user-owned driver (e.g. `git lfs install`'s global `filter.lfs.*`)
    still runs only while no seat has sandboxed write access to the repository's main work tree
    (see `register_filter_trust_source`); otherwise it is blanked too.
    The classification is cached per location and revalidated by stat signatures of every
    config file involved (including absent candidates and include targets), so any config
    change forces a fresh listing.
    """
    version = git_version()
    if version is None or version < _SHOW_SCOPE_MIN_VERSION:
        return _blank_all_filters(cwd, loc)
    env = git_env()
    # HOME/XDG select the global config files, so they are part of the location's identity.
    cache_key = (*(loc.pins or (loc.cwd_real,)), env.get("HOME", ""), env.get("XDG_CONFIG_HOME", ""))
    with _registry_lock:
        hit = _filter_cache.get(cache_key)
    if hit is not None and all(_file_signature(path) == sig for path, sig in hit[0]):
        return _driver_options(dict(hit[1]), loc)
    known = _config_candidates(loc)
    if hit is not None:
        known |= {path for path, _sig in hit[0]}
    for _attempt in range(4):
        before = {path: _file_signature(path) for path in known}
        rc, out, err = _probe(cwd, loc.pins, ["config", "-z", "--list", "--show-origin", "--show-scope"], "config")
        if rc != 0 and not (rc == 1 and not out):
            raise GitTrustError(
                f"cannot list git config (rc={rc}): {err.decode('utf-8', errors='replace').strip()[:200]}"
            )
        watched, trusted = _classify_listing(out, loc)
        result = _driver_options(trusted, loc)
        if not watched <= known:
            known |= watched  # newly seen files: snapshot them too before trusting the listing
            continue
        if {path: _file_signature(path) for path in known} != before:
            continue  # a config file changed while Git read it
        with _registry_lock:
            if len(_filter_cache) >= 256:
                _filter_cache.clear()
            _filter_cache[cache_key] = (
                tuple(sorted(before.items(), key=lambda item: item[0])),
                tuple(sorted(trusted.items())),
            )
        return result
    return result  # config kept changing: use the latest listing without caching it


def _allowlist_entries(path: str) -> Tuple[str, ...]:
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return ()
    except OSError as exc:
        if _LIMITER.allow(f"allowlist-stat:{path}"):
            logger.warning("ignoring git hooks allowlist %s: %s", path, exc)
        return ()
    if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o022:
        if _LIMITER.allow(f"allowlist-perm:{path}"):
            logger.warning(
                "ignoring git hooks allowlist %s: must be a regular file owned by you and not "
                "writable by group or others", path,
            )
        return ()
    signature = (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)
    with _registry_lock:
        hit = _allowlist_cache.get(path)
    if hit is not None and hit[0] == signature:
        return hit[1]
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            data = os.read(fd, _ALLOWLIST_MAX_BYTES + 1)
        finally:
            os.close(fd)
    except OSError as exc:
        if _LIMITER.allow(f"allowlist-read:{path}"):
            logger.warning("ignoring git hooks allowlist %s: %s", path, exc)
        return ()
    if len(data) > _ALLOWLIST_MAX_BYTES:
        logger.warning("ignoring git hooks allowlist %s: larger than %d bytes", path, _ALLOWLIST_MAX_BYTES)
        return ()
    entries: List[str] = []
    for line in data.decode("utf-8", errors="surrogateescape").splitlines():
        entry = line.split("#", 1)[0].strip()
        if not entry:
            continue
        if not os.path.isabs(entry):
            if _LIMITER.allow(f"allowlist-entry:{path}:{entry}"):
                logger.warning("ignoring relative entry %r in git hooks allowlist %s", entry, path)
            continue
        entries.append(entry)
    result = tuple(entries)
    with _registry_lock:
        _allowlist_cache[path] = (signature, result)
    return result


def _hooks_allowlist() -> FrozenSet[str]:
    """Return the realpaths a repository's git common dir must equal to run hooks."""
    with _registry_lock:
        files = list(_hooks_allowlist_files)
    allowed: Set[str] = set()
    for path in files:
        for entry in _allowlist_entries(path):
            allowed.add(os.path.realpath(entry))
            allowed.add(os.path.realpath(os.path.join(entry, ".git")))
    return frozenset(allowed)


def _hooks_opted_in(cwd: Path, pins: Sequence[str]) -> bool:
    """Return True only if the repository's git common dir is on a Concile-owned allowlist."""
    allowed = _hooks_allowlist()
    if not allowed:
        return False  # the common case: no probe at all
    rc, out, _err = _probe(cwd, pins, ["rev-parse", "--git-common-dir"], "rev-parse")
    raw = out[:-1] if out.endswith(b"\n") else out
    if rc != 0 or not raw:
        return False
    common = os.path.realpath(os.path.join(str(cwd), os.fsdecode(raw)))
    if common in allowed:
        if _LIMITER.allow(f"hooks-on:{common}"):
            logger.info("git hooks enabled for Concile git calls in %s (hooks allowlist)", common)
        return True
    return False


def _guard_submodules(args: Sequence[str]) -> List[str]:
    out = list(args)
    if not out or out[0] not in _SUBMODULE_GUARDED:
        return out
    options = out[1:out.index("--")] if "--" in out else out[1:]
    for arg in options:
        if arg.startswith("--ignore-submodules") and arg != SUBMODULE_SAFETY_OPTION:
            raise ValueError(f"git {out[0]}: {arg!r} would let Git run commands inside submodules")
    if SUBMODULE_SAFETY_OPTION not in options:
        out.insert(1, SUBMODULE_SAFETY_OPTION)
    return out


def run_git(
    cwd: Path,
    args: Sequence[str],
    *,
    input_bytes: Optional[bytes] = None,
    timeout: float = DEFAULT_GIT_TIMEOUT_S,
    global_options: Sequence[str] = (),
) -> Tuple[int, bytes, bytes]:
    """Run hardened `git <global_options> <args>` in `cwd`; return `(returncode, stdout, stderr)`.

    Never raises for process failures: a spawn error, timeout, or a repository that cannot be
    pinned safely yields returncode `-1` with the reason in stderr. Negative return codes
    therefore always mean "Git did not complete" and callers that must fail closed treat them
    as such. Raises `ValueError` only for caller errors (a submodule mode that spawns Git).
    """
    cwd = Path(cwd)
    guarded = _guard_submodules(args)
    label = next((a for a in guarded if not a.startswith("-")), "")
    try:
        loc = _location(cwd)
        filters = _filter_overrides(cwd, loc) if loc.in_repo else ()
        hooks = () if loc.in_repo and _hooks_opted_in(cwd, loc.pins) else _HOOKS_OFF_CONFIG
    except (GitTrustError, OSError) as exc:
        if _LIMITER.allow(f"untrusted:{cwd}"):
            logger.warning("refusing git %s in %s: %s", label, cwd, exc)
        return -1, b"", f"concile refused to run git: {exc}".encode("utf-8", errors="replace")
    argv = ["git", *hooks, *_ALWAYS_CONFIG, *filters, *loc.pins, *global_options, *guarded]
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
