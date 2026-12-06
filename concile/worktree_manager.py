"""Per-seat Git worktree isolation, verified patch application, and safe pruning.

Implements Spec v2 P2-E1 (Plan Slice E.1) using pure Python 3.9+ stdlib:
- Isolates parallel writing seats in detached Git worktrees rooted at
  `<data_dir>/worktrees/<room_id>/<seat_handle>/` (`0700` dirs, rejecting symlinks
  and path traversal) checked out on the EXACT SAME `base_commit`.
- Non-Git fallback (`plan_writer_isolation`) assigns AT MOST 1 explicit writer seat
  (`primary_writer`) and marks all remaining seats `read_only_proposal`.
- Stores Concile worktree metadata in a sibling file outside the Git working tree
  (`<data_dir>/worktrees/<room_id>/.meta_<seat_handle>.json`, mode `0600`) so
  `git status` inside each worktree remains 100% clean.
- Verified patch application (`preview_patch` -> `apply_patch`) computes `patch_sha256`,
  verifies `base_commit`, canonical HEAD, touched-file drift, and `git apply --check`
  before mutating the canonical repository — raising `WorktreeDriftError` without
  touching any file on drift or conflict, and never touching unrelated uncommitted edits.
- Safe pruning (`prune_worktrees`) ONLY prunes Concile-owned worktrees verified as
  `clean == True` (zero uncommitted AND zero unapplied changes) and NEVER deletes
  dirty worktrees or unmanaged user directories.
- Rollback (`set_enabled(False)`) disables creating/applying new worktrees while
  keeping existing worktree contents, metadata, and user files completely intact.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple, Union

from concile.git_utils import (
    DIFF_SAFETY_OPTIONS,
    HOOKS_ALLOWLIST_FILENAME,
    diff_patch,
    end_of_options,
    register_hooks_allowlist,
    register_managed_worktrees,
    run_git,
    sha256_bytes,
    validate_commit_id,
)
from concile.log import RateLimiter, get_logger
from concile.redaction import (
    MAX_RESULT_CHARS,
    normalize_seat_handle,
    normalize_workspace_path,
    redact_nested,
    redact_text,
    truncate_text,
    validate_cli_token,
    validate_id,
)
from concile.workspace_evidence import (
    _filter_ignored_paths,
    _has_top_level_ignored,
    capture_workspace_anchor,
    clear_git_root_cache,
    detect_git_root,
)

_EMPTY_SHA256 = sha256_bytes(b"")
_INSPECT_CACHE_TTL_S = 2.0

_GIT_TIMEOUT_S = 30.0
# `--whitespace=nowarn` pins `git apply` against `apply.whitespace=fix|error` repository config,
# so the bytes written are exactly the SHA-256-verified patch (and the check matches the apply).
_APPLY_CHECK_ARGS = ("apply", "--check", "--whitespace=nowarn", "-")
_APPLY_ARGS = ("apply", "--whitespace=nowarn", "-")
_META_PREFIX = ".meta_"
_META_SUFFIX = ".json"
_META_TMP_PREFIX = ".tmpmeta_"

logger = get_logger(__name__)
_LIMITER = RateLimiter(30.0)


class WorktreeError(RuntimeError):
    """Base error for worktree provisioning, inspection, patching, or pruning failures."""


class WorktreeDisabledError(WorktreeError):
    """Raised when attempting to create or apply worktrees while the manager is disabled."""


class WorktreeDirtyError(WorktreeError):
    """Raised when refusing to overwrite or prune a dirty or unmanaged worktree."""


class WorktreeDriftError(WorktreeError):
    """Raised when base commit, canonical HEAD, patch hash, or target files drifted."""


class WorktreeSecurityError(ValueError):
    """Raised when a path traversal or symlink boundary violation is detected."""


def _sha256_bytes(data: bytes) -> str:
    return sha256_bytes(data)


def _chmod_quiet(path: Path, mode: int) -> None:
    try:
        os.chmod(path, mode)
    except OSError:
        logger.debug("could not chmod a worktree path", exc_info=True)


def _run_git(
    cwd: Path,
    args: Sequence[str],
    *,
    input_bytes: Optional[bytes] = None,
    timeout: float = _GIT_TIMEOUT_S,
) -> Tuple[int, bytes, bytes]:
    return run_git(cwd, args, input_bytes=input_bytes, timeout=timeout)


def _require_commit_id(value: str, field: str) -> str:
    """Reject anything but a full hex object id before it reaches a Git command line."""
    try:
        return validate_commit_id(value)
    except ValueError as exc:
        raise WorktreeError(
            f"Invalid {field} {redact_text(repr(value[:80]))}: "
            "expected a full 40-64 character lowercase hex commit id."
        ) from exc


def _parse_porcelain_z(raw: bytes) -> List[Tuple[str, str]]:
    """Parse `git status --porcelain=v1 -z -uall` into `[(xy, rel_path), ...]`."""
    entries: List[Tuple[str, str]] = []
    if not raw:
        return entries
    tokens = raw.split(b"\x00")
    idx = 0
    while idx < len(tokens):
        entry = tokens[idx]
        idx += 1
        if not entry:
            continue
        text = entry.decode("utf-8", errors="replace")
        if len(text) < 4:
            continue
        xy = text[:2]
        rel_path = text[3:]
        if xy[0] in ("R", "C") or xy[1] in ("R", "C"):
            if idx < len(tokens):
                idx += 1
        entries.append((xy, rel_path))
    return entries


def _normalize_no_index_patch(raw_patch: bytes) -> bytes:
    """Rewrite `diff --git a/dev/null b/<p>` header to standard `diff --git a/<p> b/<p>`."""
    if not raw_patch:
        return b""
    first_nl = raw_patch.find(b"\n")
    if first_nl < 0:
        header = raw_patch
        rest_body = b""
    else:
        header = raw_patch[:first_nl]
        rest_body = raw_patch[first_nl:]

    unquoted_prefix = b"diff --git a/dev/null b/"
    quoted_prefix = b'diff --git a/dev/null "b/'
    if header.startswith(unquoted_prefix):
        rel = header[len(unquoted_prefix) :]
        header = b"diff --git a/" + rel + b" b/" + rel
    elif header.startswith(quoted_prefix):
        rel_q = header[len(quoted_prefix) :]
        header = b'diff --git "a/' + rel_q + b' "b/' + rel_q
    return header + rest_body


class WorktreeManager:
    """Manages per-seat isolated Git worktrees, non-Git single-writer fallback, and verified patches."""

    def __init__(self, data_dir: Union[str, Path], *, enabled: bool = True) -> None:
        raw_dir = Path(data_dir).expanduser()
        if raw_dir.is_symlink():
            raise WorktreeSecurityError(f"Refusing symlinked data_dir: {raw_dir}")
        self.data_dir = raw_dir.resolve()
        self.worktrees_root = self.data_dir / "worktrees"
        self._enabled = bool(enabled)
        self._lock = threading.RLock()
        self._inspect_cache: Dict[Tuple[str, str], Tuple[float, Dict[str, Any]]] = {}
        self._dispatch_cache: Dict[Tuple[str, str, str, str], Tuple[float, str]] = {}
        # Git calls inside `<worktrees_root>/<room>/<seat>` are pinned to the admin dir that the
        # main repository recorded in this manager's metadata, never to the seat-writable `.git`
        # file; the hooks opt-in is read from Concile's own data directory, not repository config.
        register_managed_worktrees(self.worktrees_root, self._trusted_main_work_tree)
        register_hooks_allowlist(self.data_dir / HOOKS_ALLOWLIST_FILENAME)

    def _trusted_main_work_tree(self, worktree: Path) -> Optional[Path]:
        """Return the main repository recorded for a managed worktree directory, or None."""
        try:
            meta = self._read_meta(worktree.parent.name, worktree.name)
        except (WorktreeError, WorktreeSecurityError) as exc:
            if _LIMITER.allow("worktrees: no trusted metadata for %s: %s"):
                logger.warning("worktrees: no trusted metadata for %s: %s", worktree, exc)
            return None
        if not meta or not meta.get("git_root"):
            return None
        if os.path.realpath(str(meta.get("worktree_path") or "")) != os.path.realpath(str(worktree)):
            return None
        return Path(str(meta["git_root"]))

    def _invalidate_caches(self, room_id: Optional[str] = None, seat_handle: Optional[str] = None) -> None:
        clear_git_root_cache()
        with self._lock:
            if room_id is None:
                self._inspect_cache.clear()
                self._dispatch_cache.clear()
                return
            for k in [k for k in self._inspect_cache if k[0] == room_id and (seat_handle is None or k[1] == seat_handle)]:
                self._inspect_cache.pop(k, None)
            for k in [k for k in self._dispatch_cache if k[0] == room_id and (seat_handle is None or k[1] == seat_handle)]:
                self._dispatch_cache.pop(k, None)

    # ------------------------------------------------------------------ feature flag / rollback

    @property
    def enabled(self) -> bool:
        return self._enabled

    def is_enabled(self) -> bool:
        return self._enabled

    def set_enabled(self, enabled: bool) -> Dict[str, Any]:
        """Toggle worktree creation/application without touching existing worktrees or user files."""
        with self._lock:
            self._enabled = bool(enabled)
            self._invalidate_caches()
            return {
                "enabled": self._enabled,
                "worktrees_root": str(self.worktrees_root),
            }

    # ------------------------------------------------------------------ path containment & metadata

    def _validate_room_and_seat(self, room_id: str, seat_handle: str) -> Tuple[str, str]:
        if any(sep in str(room_id or "") for sep in ("/", "\\", "\x00")) or ".." in str(room_id or ""):
            raise WorktreeSecurityError(f"Invalid `room_id` path component: {room_id!r}")
        if any(sep in str(seat_handle or "") for sep in ("/", "\\", "\x00")) or ".." in str(seat_handle or ""):
            raise WorktreeSecurityError(f"Invalid `seat_handle` path component: {seat_handle!r}")
        try:
            rid = validate_id(room_id, "room_id")
        except ValueError as exc:
            raise WorktreeSecurityError(str(exc)) from exc
        if not rid:
            raise WorktreeSecurityError("`room_id` is required.")
        try:
            seat = normalize_seat_handle(seat_handle)
        except ValueError as exc:
            raise WorktreeSecurityError(str(exc)) from exc
        return rid, seat

    def _validate_room_only(self, room_id: str) -> str:
        if any(sep in str(room_id or "") for sep in ("/", "\\", "\x00")) or ".." in str(room_id or ""):
            raise WorktreeSecurityError(f"Invalid `room_id` path component: {room_id!r}")
        try:
            rid = validate_id(room_id, "room_id")
        except ValueError as exc:
            raise WorktreeSecurityError(str(exc)) from exc
        if not rid:
            raise WorktreeSecurityError("`room_id` is required.")
        return rid

    def _assert_no_symlink_and_contained(self, path: Path, *, root: Optional[Path] = None) -> None:
        raw_root = root or self.worktrees_root
        if raw_root.is_symlink():
            raise WorktreeSecurityError(f"Refusing symlinked worktree root: {raw_root}")
        base = raw_root.resolve()
        # Check every component from base downward without following symlinks.
        cur = base
        try:
            rel = path.relative_to(base)
        except ValueError as exc:
            raise WorktreeSecurityError(f"Path escapes worktree root: {path}") from exc
        for part in rel.parts:
            if part in ("", ".", ".."):
                raise WorktreeSecurityError(f"Unsafe path traversal segment in {path}")
            cur = cur / part
            if cur.is_symlink():
                raise WorktreeSecurityError(f"Refusing symlink inside worktrees tree: {cur}")
        # Final resolved containment check when target exists.
        if path.exists():
            resolved = path.resolve()
            try:
                resolved.relative_to(base)
            except ValueError as exc:
                raise WorktreeSecurityError(f"Resolved path escapes worktree root: {resolved}") from exc

    def _ensure_secure_dir(self, path: Path) -> None:
        if path.is_symlink():
            raise WorktreeSecurityError(f"Refusing symlinked directory: {path}")
        if not path.exists():
            path.mkdir(mode=0o700, parents=True, exist_ok=True)
        elif not path.is_dir():
            raise WorktreeSecurityError(f"Expected directory at {path}")
        _chmod_quiet(path, 0o700)

    def _ensure_root_dir(self) -> Path:
        self._ensure_secure_dir(self.data_dir)
        self._ensure_secure_dir(self.worktrees_root)
        return self.worktrees_root

    def _room_dir(self, room_id: str, *, create: bool = False) -> Path:
        rid = self._validate_room_only(room_id)
        if create:
            self._ensure_root_dir()
        elif self.worktrees_root.is_symlink():
            raise WorktreeSecurityError(f"Refusing symlinked worktree root: {self.worktrees_root}")
        rdir = self.worktrees_root / rid
        self._assert_no_symlink_and_contained(rdir)
        if create:
            self._ensure_secure_dir(rdir)
        return rdir

    def _worktree_path(self, room_id: str, seat_handle: str, *, create_parent: bool = False) -> Path:
        rid, seat = self._validate_room_and_seat(room_id, seat_handle)
        rdir = self._room_dir(rid, create=create_parent)
        wt_path = rdir / seat
        self._assert_no_symlink_and_contained(wt_path)
        return wt_path

    def _meta_path(self, room_id: str, seat_handle: str, *, create_parent: bool = False) -> Path:
        rid, seat = self._validate_room_and_seat(room_id, seat_handle)
        rdir = self._room_dir(rid, create=create_parent)
        mpath = rdir / f"{_META_PREFIX}{seat}{_META_SUFFIX}"
        self._assert_no_symlink_and_contained(mpath)
        return mpath

    def _read_meta(self, room_id: str, seat_handle: str) -> Optional[Dict[str, Any]]:
        mpath = self._meta_path(room_id, seat_handle, create_parent=False)
        if not mpath.exists():
            return None
        if mpath.is_symlink() or not mpath.is_file():
            raise WorktreeSecurityError(f"Invalid worktree metadata file: {mpath}")
        try:
            data = json.loads(mpath.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise WorktreeError(f"Corrupt worktree metadata at {mpath}: {exc}") from exc
        if not isinstance(data, dict) or not data.get("concile_managed"):
            return None
        return data

    def _write_meta(self, room_id: str, seat_handle: str, data: Dict[str, Any]) -> None:
        mpath = self._meta_path(room_id, seat_handle, create_parent=True)
        payload = json.dumps(redact_nested(data), indent=2, sort_keys=True, ensure_ascii=False)
        # The temp prefix must NOT match the `.meta_*.json` glob, otherwise a crash leftover would be
        # parsed as metadata for a phantom seat `tmp_xxx` and "pruned" as stale metadata.
        fd, tmp_name = tempfile.mkstemp(prefix=_META_TMP_PREFIX, suffix=".json", dir=str(mpath.parent))
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(payload)
            _chmod_quiet(tmp_path, 0o600)
            os.replace(tmp_path, mpath)
            _chmod_quiet(mpath, 0o600)
        except Exception:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                logger.debug("could not remove a temporary worktree metadata file", exc_info=True)
            raise

    # ------------------------------------------------------------------ git inspection

    def has_commits(self, workspace_path: Union[str, Path]) -> bool:
        """Fast check (~7ms) whether `workspace_path` is a Git repo with at least one HEAD commit."""
        norm = normalize_workspace_path(str(workspace_path))
        if not norm:
            return False
        ws = Path(norm)
        if not ws.is_dir():
            return False
        rc_head, out_head, _ = _run_git(ws, ["rev-parse", "--verify", "HEAD"])
        return rc_head == 0 and bool(out_head.strip())

    def inspect_repo(self, workspace_path: Union[str, Path]) -> Dict[str, Any]:
        """Detect canonical Git root, HEAD commit, and dirty working tree state."""
        norm = normalize_workspace_path(str(workspace_path))
        if not norm:
            return {
                "is_git": False,
                "workspace_path": "",
                "git_root": None,
                "head": "",
                "has_commits": False,
                "dirty": False,
                "dirty_files": [],
            }
        ws = Path(norm)
        rc_top, out_top, _ = _run_git(ws, ["rev-parse", "--show-toplevel"])
        if rc_top != 0:
            return {
                "is_git": False,
                "workspace_path": str(ws),
                "git_root": None,
                "head": "",
                "has_commits": False,
                "dirty": False,
                "dirty_files": [],
            }
        top_str = out_top.decode("utf-8", errors="replace").strip()
        if not top_str:
            return {
                "is_git": False,
                "workspace_path": str(ws),
                "git_root": None,
                "head": "",
                "has_commits": False,
                "dirty": False,
                "dirty_files": [],
            }
        git_root = Path(top_str).resolve()
        rc_head, out_head, _ = _run_git(git_root, ["rev-parse", "--verify", "HEAD"])
        head = out_head.decode("utf-8", errors="replace").strip() if rc_head == 0 else ""

        rc_st, out_st, _ = _run_git(git_root, ["status", "--porcelain=v1", "-z", "-unormal", "--no-renames"])
        entries = _parse_porcelain_z(out_st) if rc_st == 0 else []
        dirty_files = sorted({p for _xy, p in entries})
        return {
            "is_git": True,
            "workspace_path": str(ws),
            "git_root": str(git_root),
            "head": head,
            "has_commits": bool(head),
            "dirty": bool(dirty_files),
            "dirty_files": dirty_files,
        }

    # ------------------------------------------------------------------ writer isolation & provisioning

    def plan_writer_isolation(
        self,
        workspace_path: Union[str, Path],
        writer_seats: Sequence[str],
        *,
        room_id: Optional[str] = None,
        provision: Optional[bool] = None,
        primary_writer: Optional[str] = None,
        reset_dirty: bool = False,
    ) -> Dict[str, Any]:
        """Plan (and optionally provision) writer isolation for Git or Non-Git workspaces.

        - Git repository with commits: returns `mode="git_worktree"`. When `room_id` is
          supplied (and `provision` is not False), provisions detached linked worktrees
          on the EXACT SAME `base_commit` for every writing seat.
        - Non-Git folder (or unborn Git repo): returns `mode="non_git_single_writer"`,
          assigning AT MOST 1 explicit writer seat (`primary_writer`) and marking all
          other seats `read_only_proposal`.
        """
        seats: List[str] = []
        seen: Set[str] = set()
        for raw in writer_seats:
            norm_seat = normalize_seat_handle(raw)
            if norm_seat not in seen:
                seen.add(norm_seat)
                seats.append(norm_seat)

        repo = self.inspect_repo(workspace_path)
        if repo["is_git"] and repo["has_commits"] and repo["git_root"]:
            base_commit = str(repo["head"])
            git_root = str(repo["git_root"])
            should_provision = bool(room_id is not None) if provision is None else bool(provision)
            if should_provision and not room_id:
                raise ValueError("`room_id` is required when `provision=True`.")

            worktrees: Dict[str, Dict[str, Any]] = {}
            assignments: Dict[str, Dict[str, Any]] = {}
            if should_provision:
                if not self._enabled:
                    raise WorktreeDisabledError("WorktreeManager is disabled; cannot provision new worktrees.")
                assert room_id is not None
                for seat in seats:
                    wt_info = self.provision_worktree(
                        room_id,
                        seat,
                        workspace_path,
                        base_commit=base_commit,
                        reset_dirty=reset_dirty,
                    )
                    worktrees[seat] = wt_info
                    assignments[seat] = {
                        "role": "worktree_writer",
                        "can_write": True,
                        "worktree_path": wt_info["worktree_path"],
                        "base_commit": base_commit,
                    }
            else:
                for seat in seats:
                    assignments[seat] = {
                        "role": "worktree_writer",
                        "can_write": True,
                        "worktree_path": None,
                        "base_commit": base_commit,
                    }

            return {
                "mode": "git_worktree",
                "is_git": True,
                "git_root": git_root,
                "base_commit": base_commit,
                "repo_dirty": bool(repo["dirty"]),
                "primary_writer": None,
                "writer_seats": list(seats),
                "read_only_proposal_seats": [],
                "assignments": assignments,
                "worktrees": worktrees,
                "provisioned": should_provision,
            }

        # Non-Git fallback (or unborn repo): at most ONE explicit writer, all others read-only proposals.
        chosen_primary: Optional[str] = None
        if seats:
            if primary_writer is not None:
                norm_primary = normalize_seat_handle(primary_writer)
                if norm_primary in seats:
                    chosen_primary = norm_primary
                else:
                    raise ValueError(
                        f"`primary_writer` @{norm_primary} must be one of `writer_seats`: {seats}"
                    )
            else:
                chosen_primary = seats[0]

        read_only_seats = [s for s in seats if s != chosen_primary]
        assignments = {}
        ws_str = str(repo["workspace_path"] or normalize_workspace_path(str(workspace_path)))
        if chosen_primary is not None:
            assignments[chosen_primary] = {
                "role": "primary_writer",
                "can_write": True,
                "workspace_path": ws_str,
            }
        for seat in read_only_seats:
            assignments[seat] = {
                "role": "read_only_proposal",
                "can_write": False,
                "workspace_path": ws_str,
            }

        return {
            "mode": "non_git_single_writer",
            "is_git": False,
            "git_root": None,
            "base_commit": "",
            "repo_dirty": False,
            "primary_writer": chosen_primary,
            "writer_seats": [chosen_primary] if chosen_primary else [],
            "read_only_proposal_seats": read_only_seats,
            "assignments": assignments,
            "worktrees": {},
            "provisioned": False,
        }

    def provision_worktree(
        self,
        room_id: str,
        seat_handle: str,
        workspace_path: Union[str, Path],
        *,
        base_commit: Optional[str] = None,
        reset_dirty: bool = False,
        new_branch: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Provision (or safely reuse) a detached linked Git worktree for `(room_id, seat_handle)`."""
        with self._lock:
            if not self._enabled:
                raise WorktreeDisabledError("WorktreeManager is disabled; cannot create worktrees.")

            rid, seat = self._validate_room_and_seat(room_id, seat_handle)
            repo = self.inspect_repo(workspace_path)
            if not repo["is_git"] or not repo["git_root"]:
                raise WorktreeError(f"Workspace is not a Git repository: {workspace_path}")
            if not repo["has_commits"] and not base_commit:
                raise WorktreeError("Git repository has no commits yet (unborn HEAD); cannot create worktree.")

            git_root = Path(repo["git_root"]).resolve()
            target_commit = _require_commit_id(str(base_commit or repo["head"]).strip(), "base_commit")
            rc_ver, out_ver, err_ver = _run_git(
                git_root, ["rev-parse", "--verify", *end_of_options(), f"{target_commit}^{{commit}}"]
            )
            if rc_ver != 0:
                raise WorktreeError(
                    f"Invalid base_commit {target_commit!r}: {redact_text(err_ver.decode('utf-8', errors='replace'))}"
                )
            resolved_commit = _require_commit_id(out_ver.decode("utf-8", errors="replace").strip(), "resolved commit")

            clean_branch: Optional[str] = None
            if new_branch is not None:
                clean_branch = validate_cli_token(new_branch, "new_branch")
                if not clean_branch:
                    raise ValueError("`new_branch` must be non-empty when specified.")

            wt_path = self._worktree_path(rid, seat, create_parent=True)
            existing_meta = self._read_meta(rid, seat)

            if wt_path.exists():
                if existing_meta is None:
                    raise WorktreeDirtyError(
                        f"Refusing to overwrite pre-existing unmanaged directory at {wt_path}."
                    )
                if Path(str(existing_meta.get("git_root") or "")).resolve() != git_root:
                    raise WorktreeDirtyError(
                        f"Existing worktree at {wt_path} belongs to a different repository."
                    )

                wt_clean, cur_head, _ = self._check_worktree_clean(wt_path, str(existing_meta.get("base_commit") or ""))
                if not wt_clean:
                    if reset_dirty:
                        rc_r, _, err_r = _run_git(wt_path, ["reset", "--hard", *end_of_options(), resolved_commit])
                        if rc_r != 0:
                            raise WorktreeError(
                                f"Failed to reset worktree: {redact_text(err_r.decode('utf-8', errors='replace'))}"
                            )
                        rc_c, _, err_c = _run_git(wt_path, ["clean", "-fd"])
                        if rc_c != 0:
                            raise WorktreeError(
                                f"Failed to clean worktree: {redact_text(err_c.decode('utf-8', errors='replace'))}"
                            )
                        if clean_branch:
                            rc_b, _, err_b = _run_git(
                                wt_path, ["checkout", "-b", clean_branch, *end_of_options(), resolved_commit]
                            )
                            if rc_b != 0:
                                raise WorktreeError(
                                    f"Failed to create branch {clean_branch!r}: "
                                    f"{redact_text(err_b.decode('utf-8', errors='replace'))}"
                                )
                    elif clean_branch:
                        rc_b, _, err_b = _run_git(wt_path, ["checkout", "-b", clean_branch])
                        if rc_b != 0:
                            raise WorktreeError(
                                f"Failed to branch dirty worktree to {clean_branch!r}: "
                                f"{redact_text(err_b.decode('utf-8', errors='replace'))}"
                            )
                    else:
                        raise WorktreeDirtyError(
                            f"Refusing to overwrite dirty worktree for @{seat} in room {rid}; "
                            "pass `reset_dirty=True` or `new_branch=...` explicitly."
                        )
                else:
                    # Clean existing worktree: reposition cleanly if requested commit/branch differs.
                    if clean_branch:
                        rc_b, _, err_b = _run_git(
                            wt_path, ["checkout", "-b", clean_branch, *end_of_options(), resolved_commit]
                        )
                        if rc_b != 0:
                            raise WorktreeError(
                                f"Failed to create branch {clean_branch!r}: "
                                f"{redact_text(err_b.decode('utf-8', errors='replace'))}"
                            )
                    elif cur_head != resolved_commit:
                        rc_co, _, err_co = _run_git(
                            wt_path, ["checkout", "--detach", *end_of_options(), resolved_commit]
                        )
                        if rc_co != 0:
                            raise WorktreeError(
                                f"Failed to checkout {resolved_commit}: "
                                f"{redact_text(err_co.decode('utf-8', errors='replace'))}"
                            )

                _chmod_quiet(wt_path, 0o700)
                now = time.time()
                updated_meta = dict(existing_meta)
                updated_meta["workspace_subdir"] = str(Path(repo["workspace_path"]).resolve().relative_to(git_root))
                updated_meta["base_commit"] = (
                    resolved_commit if (wt_clean or reset_dirty) else str(existing_meta.get("base_commit") or resolved_commit)
                )
                if clean_branch:
                    updated_meta["branch"] = clean_branch
                updated_meta["updated_at"] = now
                self._write_meta(rid, seat, updated_meta)
                self._invalidate_caches(rid, seat)
                return self.inspect_worktree(rid, seat)

            # Brand-new linked worktree creation
            if clean_branch:
                git_args = ["worktree", "add", "-b", clean_branch, *end_of_options(), str(wt_path), resolved_commit]
            else:
                git_args = ["worktree", "add", "--detach", *end_of_options(), str(wt_path), resolved_commit]
            rc_add, _, err_add = _run_git(git_root, git_args)
            if rc_add != 0:
                raise WorktreeError(
                    f"git worktree add failed: {redact_text(err_add.decode('utf-8', errors='replace'))}"
                )
            _chmod_quiet(wt_path, 0o700)

            now = time.time()
            meta = {
                "concile_managed": True,
                "schema_version": 1,
                "room_id": rid,
                "seat_handle": seat,
                "git_root": str(git_root),
                "worktree_path": str(wt_path),
                "workspace_subdir": str(Path(repo["workspace_path"]).resolve().relative_to(git_root)),
                "base_commit": resolved_commit,
                "branch": clean_branch or "",
                "created_at": now,
                "updated_at": now,
                "test_status": {},
                "applied_patches": [],
            }
            self._write_meta(rid, seat, meta)
            self._invalidate_caches(rid, seat)
            return self.inspect_worktree(rid, seat)

    # ------------------------------------------------------------------ inspection & patch generation

    def dispatch_workspace(self, room_id: str, seat: str, workspace: str, binding: str) -> str:
        """Resolve the seat's provisioned checkout and retain a room's subdirectory boundary."""
        rid = validate_id(room_id, "room_id")
        norm_seat = normalize_seat_handle(seat)
        cache_key = (rid, norm_seat, str(workspace or ""), str(binding or ""))
        now = time.monotonic()
        with self._lock:
            hit = self._dispatch_cache.get(cache_key)
        if hit is not None and (now - hit[0]) < _INSPECT_CACHE_TTL_S:
            wt_cached = Path(hit[1])
            if self._enabled and wt_cached.is_dir() and not wt_cached.is_symlink():
                return hit[1]
        wt = self._worktree_path(rid, norm_seat)
        meta = self._read_meta(rid, norm_seat)
        if (not self._enabled or not meta or binding != str(wt) or not wt.is_dir()
                or meta.get("room_id") != rid or meta.get("seat_handle") != norm_seat):
            raise WorktreeError(f"Missing or invalid worktree binding for @{norm_seat}.")
        ws = Path(normalize_workspace_path(workspace)).resolve()
        git_root = Path(meta["git_root"]).resolve()
        rc, listing, _ = _run_git(git_root, ["worktree", "list", "--porcelain", "-z"])
        if rc or b"worktree " + os.fsencode(wt) not in listing.split(b"\0"):
            raise WorktreeError(f"Unregistered worktree for @{seat}.")
        if detect_git_root(str(ws)) != git_root or detect_git_root(str(wt)) != wt:
            raise WorktreeError(f"Worktree repository changed for @{seat}.")
        target = wt / ws.relative_to(git_root)
        self._assert_no_symlink_and_contained(target, root=wt)
        if not target.is_dir():
            raise WorktreeError(f"Worktree workspace missing for @{seat}.")
        target_str = str(target)
        with self._lock:
            if len(self._dispatch_cache) > 128:
                self._dispatch_cache.clear()
            self._dispatch_cache[cache_key] = (time.monotonic(), target_str)
        return target_str

    def _check_worktree_clean(self, wt_path: Path, base_commit: str) -> Tuple[bool, str, List[Tuple[str, str]]]:
        rc_head, out_head, _ = _run_git(wt_path, ["rev-parse", "--verify", "HEAD"])
        current_head = out_head.decode("utf-8", errors="replace").strip() if rc_head == 0 else ""
        # Fast top-level ignored probe avoids stalling 10-60s on `--ignored=matching -uall`.
        top_ignored = _has_top_level_ignored(wt_path)
        has_ignored = top_ignored > 0
        # The facade pins `--ignore-submodules=dirty` (no `git status` spawned inside agent-populated
        # submodules); prune stays safe because `git worktree remove` refuses worktrees with submodules.
        if has_ignored:
            rc_st, out_st, _ = _run_git(
                wt_path,
                ["status", "--porcelain=v1", "-z", "-unormal", "--no-renames"],
            )
        else:
            rc_st, out_st, _ = _run_git(
                wt_path,
                ["status", "--porcelain=v1", "--ignored=matching", "-z", "-unormal", "--no-renames"],
                timeout=3.0,
            )
            if rc_st != 0:
                # Fail-closed on timeout: treat worktree as non-clean so ignored user artifacts are never pruned.
                has_ignored = True
                rc_st, out_st, _ = _run_git(
                    wt_path,
                    ["status", "--porcelain=v1", "-z", "-unormal", "--no-renames"],
                )
        if rc_st != 0 or rc_head != 0:
            return False, current_head, []
        entries = _parse_porcelain_z(out_st)
        is_clean = (not has_ignored) and (len(entries) == 0) and bool(base_commit) and (current_head == base_commit)
        return is_clean, current_head, entries

    def _build_worktree_patch(
        self,
        wt_path: Path,
        base_commit: str,
        porcelain_entries: List[Tuple[str, str]],
    ) -> Tuple[bytes, List[str], str]:
        """Generate unified patch bytes (tracked + untracked), changed_files list, and diff_stat."""
        base_commit = _require_commit_id(base_commit, "worktree base_commit")
        eoo = end_of_options()
        rc_diff, tracked_diff, err_diff = diff_patch(wt_path, [*eoo, base_commit], timeout=_GIT_TIMEOUT_S)
        if rc_diff != 0:
            raise WorktreeError(
                f"git diff failed in worktree {wt_path}: {redact_text(err_diff.decode('utf-8', errors='replace'))}"
            )
        rc_names, out_names, _ = _run_git(
            wt_path, ["diff", *DIFF_SAFETY_OPTIONS, "--name-only", "-z", *eoo, base_commit]
        )
        changed_set: Set[str] = set()
        if rc_names == 0 and out_names:
            for tok in out_names.split(b"\x00"):
                if tok:
                    changed_set.add(tok.decode("utf-8", errors="replace"))

        patch_chunks: List[bytes] = []
        if tracked_diff:
            patch_chunks.append(tracked_diff)

        # Expand `-unormal` directory entries (`?? dir/`) while skipping `.git` and filtering
        # ignored paths via a SINGLE batched `git check-ignore --stdin -z` call.
        expanded_untracked: Set[str] = set()
        walk_candidates: List[str] = []
        for xy, rel in porcelain_entries:
            if xy != "??":
                continue
            if rel.endswith("/"):
                dir_full = wt_path / rel
                if dir_full.is_symlink():
                    raise WorktreeSecurityError(f"Refusing symlinked untracked directory in worktree: {rel}")
                if dir_full.is_dir():
                    for root_d, subdirs, fnames in os.walk(dir_full, followlinks=False):
                        kept_subdirs: List[str] = []
                        for d in sorted(subdirs):
                            if d == ".git":
                                continue
                            d_full = Path(root_d) / d
                            if d_full.is_symlink():
                                d_rel = str(d_full.relative_to(wt_path))
                                raise WorktreeSecurityError(f"Refusing symlinked untracked directory in worktree: {d_rel}")
                            kept_subdirs.append(d)
                        subdirs[:] = kept_subdirs
                        fnames.sort()
                        for fn in fnames:
                            try:
                                walk_candidates.append(str((Path(root_d) / fn).relative_to(wt_path)))
                            except ValueError:
                                if _LIMITER.allow("worktree walk path outside the worktree; skipping it"):
                                    logger.debug("worktree walk path outside the worktree; skipping it", exc_info=True)
                                continue
            else:
                expanded_untracked.add(rel)
        if walk_candidates:
            try:
                ignored_walk, _ = _filter_ignored_paths(wt_path, walk_candidates, fail_closed=True)
            except RuntimeError as exc:
                raise WorktreeError(f"Failed to check ignored untracked files in worktree: {exc}") from exc
            for f_rel in walk_candidates:
                if f_rel not in ignored_walk:
                    expanded_untracked.add(f_rel)

        untracked_paths = sorted(expanded_untracked)
        for rel in untracked_paths:
            full = wt_path / rel
            if full.is_symlink():
                raise WorktreeSecurityError(f"Refusing symlinked untracked file in worktree: {rel}")
            if not full.is_file():
                continue
            changed_set.add(rel)
            # `git diff --no-index` returns exit code 1 whenever files differ (normal).
            rc_u, out_u, err_u = diff_patch(
                wt_path, ["--no-index", "--", "/dev/null", rel], timeout=_GIT_TIMEOUT_S
            )
            if rc_u not in (0, 1):
                raise WorktreeError(
                    f"Failed to diff untracked file {rel!r}: {redact_text(err_u.decode('utf-8', errors='replace'))}"
                )
            norm_u = _normalize_no_index_patch(out_u)
            if norm_u:
                if not norm_u.endswith(b"\n"):
                    norm_u += b"\n"
                patch_chunks.append(norm_u)

        combined = b"".join(patch_chunks)
        changed_files = sorted(changed_set)

        diff_stat = ""
        if combined:
            rc_stat, out_stat, _ = _run_git(wt_path, ["apply", "--stat", "-"], input_bytes=combined)
            if rc_stat == 0:
                diff_stat = out_stat.decode("utf-8", errors="replace").strip()
            else:
                rc_s2, out_s2, _ = _run_git(wt_path, ["diff", *DIFF_SAFETY_OPTIONS, "--stat", *eoo, base_commit])
                diff_stat = out_s2.decode("utf-8", errors="replace").strip() if rc_s2 == 0 else ""

        return combined, changed_files, diff_stat

    def inspect_worktree(
        self,
        room_id: str,
        seat_handle: str,
        *,
        max_diff_chars: int = MAX_RESULT_CHARS,
        include_diff: bool = True,
    ) -> Dict[str, Any]:
        """Inspect a Concile-managed worktree: HEAD, diff stat, changed files, redacted diff, clean flag, tests."""
        rid, seat = self._validate_room_and_seat(room_id, seat_handle)
        meta = self._read_meta(rid, seat)
        if meta is None:
            raise WorktreeError(f"No Concile-managed worktree found for room={rid!r}, seat=@{seat}.")
        wt_path = self._worktree_path(rid, seat, create_parent=False)
        if not wt_path.is_dir():
            raise WorktreeError(f"Worktree directory missing on disk: {wt_path}")

        base_commit = str(meta.get("base_commit") or "")
        is_clean, current_head, entries = self._check_worktree_clean(wt_path, base_commit)
        if is_clean and not entries and current_head == base_commit:
            # Fast path: clean worktree at base_commit has zero diff — skip all `git diff` subprocesses.
            changed_files: List[str] = []
            diff_stat = ""
            diff_text = ""
            patch_sha = _EMPTY_SHA256
        else:
            patch_bytes, changed_files, diff_stat = self._build_worktree_patch(wt_path, base_commit, entries)
            if changed_files:
                is_clean = False
            patch_sha = _sha256_bytes(patch_bytes)
            diff_text = (
                truncate_text(redact_text(patch_bytes.decode("utf-8", errors="replace")), max_diff_chars)
                if include_diff
                else ""
            )
        return {
            "room_id": rid,
            "seat_handle": seat,
            "git_root": str(meta.get("git_root") or ""),
            "worktree_path": str(wt_path),
            "base_commit": base_commit,
            "current_head": current_head,
            "branch": str(meta.get("branch") or ""),
            "diff_stat": redact_text(diff_stat),
            "changed_files": [redact_text(p) for p in changed_files],
            "diff_text": diff_text,
            "patch_sha256": patch_sha,
            "clean": bool(is_clean),
            "test_status": dict(meta.get("test_status") or {}),
            "created_at": meta.get("created_at"),
            "updated_at": meta.get("updated_at"),
        }

    def observe_test_command(self, room_id: str, seat: str, workspace: str, result: Dict[str, Any]) -> None:
        """Bind an observed, standalone test invocation to the currently inspected patch."""
        cwd = str(result.get("cwd") or "")
        command = str(result.get("command") or "")
        code = result.get("exit_code")
        if not cwd or Path(cwd).resolve() != Path(workspace).resolve() or type(code) is not int:
            return
        try:
            argv = shlex.split(command)
            if len(argv) == 3 and Path(argv[0]).name in ("sh", "bash", "zsh") and argv[1] in ("-c", "-lc"):
                command = argv[2]
                argv = shlex.split(command)
        except ValueError:
            logger.debug("test command is not shell-splittable; not observing it", exc_info=True)
            return
        if not argv or re.search(r"[;&|<>$`\n]", command):
            return
        tool = Path(argv[0]).name
        is_test = (tool == "pytest"
                   or (tool in ("python", "python3") and argv[1:3] in (["-m", "pytest"], ["-m", "unittest"]))
                   or (tool in ("npm", "pnpm", "yarn", "go", "cargo") and argv[1:2] == ["test"]))
        if is_test:
            self.record_test_status(room_id, seat, passed=code == 0, command=command, exit_code=code)

    def record_test_status(
        self,
        room_id: str,
        seat_handle: str,
        *,
        passed: bool,
        command: str = "",
        summary: str = "",
        exit_code: Optional[int] = None,
        details: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Persist redacted test verification evidence for a seat's worktree in sibling metadata."""
        with self._lock:
            rid, seat = self._validate_room_and_seat(room_id, seat_handle)
            meta = self._read_meta(rid, seat)
            if meta is None:
                raise WorktreeError(f"No Concile-managed worktree found for room={rid!r}, seat=@{seat}.")
            wt_path = self._worktree_path(rid, seat, create_parent=False)
            base_commit = str(meta.get("base_commit") or "")
            _, current_head, entries = self._check_worktree_clean(wt_path, base_commit)
            patch_bytes, _, _ = self._build_worktree_patch(wt_path, base_commit, entries)

            now = time.time()
            test_status: Dict[str, Any] = {
                "passed": bool(passed),
                "command": redact_text(str(command or "").strip())[:1000],
                "summary": redact_text(str(summary or "").strip())[:2000],
                "exit_code": int(exit_code) if exit_code is not None else (0 if passed else 1),
                "base_commit": base_commit,
                "current_head": current_head,
                "patch_sha256": _sha256_bytes(patch_bytes),
                "recorded_at": now,
            }
            if isinstance(details, dict) and details:
                test_status["details"] = redact_nested(details)

            meta["test_status"] = test_status
            meta["updated_at"] = now
            self._write_meta(rid, seat, meta)
            self._invalidate_caches(rid, seat)
            return dict(test_status)

    def list_worktrees(self, room_id: Optional[str] = None, *, lightweight: bool = False) -> List[Dict[str, Any]]:
        """List all Concile-managed worktrees (optionally scoped to `room_id`).

        When `lightweight=True` (used by hot `get_snapshot()` polls), uses a short 2s cache
        and omits full `diff_text` payloads (the UI fetches diffs on demand via `preview_patch`).
        """
        if not self.worktrees_root.exists():
            return []
        if self.worktrees_root.is_symlink():
            raise WorktreeSecurityError(f"Refusing symlinked worktree root: {self.worktrees_root}")

        room_dirs: List[Tuple[str, Path]] = []
        if room_id is not None:
            rid = self._validate_room_only(room_id)
            rdir = self._room_dir(rid, create=False)
            if rdir.is_dir():
                room_dirs.append((rid, rdir))
        else:
            for child in sorted(self.worktrees_root.iterdir()):
                if child.is_symlink() or not child.is_dir():
                    continue
                try:
                    rid = self._validate_room_only(child.name)
                except WorktreeSecurityError:
                    if _LIMITER.allow("worktree directory name is not a room id; skipping it"):
                        logger.debug("worktree directory name is not a room id; skipping it", exc_info=True)
                    continue
                room_dirs.append((rid, child))

        results: List[Dict[str, Any]] = []
        now = time.monotonic()
        for rid, rdir in room_dirs:
            for item in sorted(rdir.iterdir()):
                if item.is_symlink() or not item.is_file():
                    continue
                name = item.name
                if not (name.startswith(_META_PREFIX) and name.endswith(_META_SUFFIX)):
                    continue
                seat = name[len(_META_PREFIX) : -len(_META_SUFFIX)]
                try:
                    meta = self._read_meta(rid, seat)
                except Exception:
                    if _LIMITER.allow("worktrees: unreadable metadata %s"):
                        logger.warning("worktrees: unreadable metadata %s", item, exc_info=True)
                    continue
                if meta is None:
                    continue
                wt_path = rdir / seat
                if wt_path.is_dir() and not wt_path.is_symlink():
                    if lightweight:
                        ck = (rid, seat)
                        with self._lock:
                            hit = self._inspect_cache.get(ck)
                        if hit is not None and (now - hit[0]) < _INSPECT_CACHE_TTL_S:
                            results.append(dict(hit[1]))
                            continue
                        try:
                            info = self.inspect_worktree(rid, seat, include_diff=False)
                        except Exception:
                            if _LIMITER.allow("worktrees: inspect failed for %s/%s"):
                                logger.warning("worktrees: inspect failed for %s/%s", rid, seat, exc_info=True)
                            continue
                        with self._lock:
                            if len(self._inspect_cache) > 128:
                                self._inspect_cache.clear()
                            self._inspect_cache[ck] = (time.monotonic(), dict(info))
                        results.append(info)
                    else:
                        try:
                            results.append(self.inspect_worktree(rid, seat))
                        except Exception:
                            if _LIMITER.allow("worktrees: inspect failed for %s/%s"):
                                logger.warning("worktrees: inspect failed for %s/%s", rid, seat, exc_info=True)
                            continue
        return results

    # ------------------------------------------------------------------ verified patch preview & apply

    @staticmethod
    def _patch_in_workspace(meta: Dict[str, Any], paths: Sequence[str], patch: bytes,
                            workspace: Optional[str]) -> bool:
        # Check the bytes being applied even if the source checkout changes during validation.
        if re.search(rb"^(?:new(?: file)? mode 120000|index [0-9a-f]+\.\.[0-9a-f]+ 120000)$",
                     patch, re.MULTILINE):
            return False
        git_root = Path(meta["git_root"])
        initial = Path(meta.get("workspace_subdir") or ".")
        current = Path(".")
        if workspace is not None:
            if not workspace or detect_git_root(workspace) != git_root:
                return False
            current = Path(workspace).resolve().relative_to(git_root)
        wt = Path(meta["worktree_path"])
        for path in paths:
            relative = Path(path)
            if ".." in relative.parts or not relative.is_relative_to(initial) or not relative.is_relative_to(current):
                return False
            if any((wt / part).is_symlink() for part in (relative, *relative.parents)):
                return False
        return True

    def _canonical_dirty_touched_files(self, git_root: Path, changed_files: Sequence[str]) -> List[str]:
        rc_st, out_st, _ = _run_git(git_root, ["status", "--porcelain=v1", "-z", "-unormal", "--no-renames"])
        if rc_st != 0:
            return list(changed_files)
        dirty_set = {rel for _xy, rel in _parse_porcelain_z(out_st)}
        dirty_dirs = tuple(d for d in dirty_set if d.endswith("/"))
        return sorted(
            f for f in changed_files
            if f in dirty_set or (dirty_dirs and any(f.startswith(d) for d in dirty_dirs))
        )

    def preview_patch(
        self,
        room_id: str,
        seat_handle: str,
        *,
        max_diff_chars: int = MAX_RESULT_CHARS,
        workspace: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Preview unified diff against `base_commit`, compute `patch_sha256`, and dry-run against canonical repo."""
        rid, seat = self._validate_room_and_seat(room_id, seat_handle)
        meta = self._read_meta(rid, seat)
        if meta is None:
            raise WorktreeError(f"No Concile-managed worktree found for room={rid!r}, seat=@{seat}.")
        wt_path = self._worktree_path(rid, seat, create_parent=False)
        if not wt_path.is_dir():
            raise WorktreeError(f"Worktree directory missing on disk: {wt_path}")

        git_root = Path(str(meta.get("git_root") or "")).resolve()
        base_commit = str(meta.get("base_commit") or "")
        _, current_head, entries = self._check_worktree_clean(wt_path, base_commit)
        patch_bytes, changed_files, diff_stat = self._build_worktree_patch(wt_path, base_commit, entries)
        patch_sha256 = _sha256_bytes(patch_bytes)

        repo = self.inspect_repo(git_root)
        canonical_head = str(repo.get("head") or "")
        head_drifted = canonical_head != base_commit
        touched_dirty = self._canonical_dirty_touched_files(git_root, changed_files)

        apply_check_ok = True
        apply_check_err = ""
        if patch_bytes:
            rc_chk, _, err_chk = _run_git(git_root, _APPLY_CHECK_ARGS, input_bytes=patch_bytes)
            apply_check_ok = rc_chk == 0
            if not apply_check_ok:
                apply_check_err = err_chk.decode("utf-8", errors="replace").strip()

        target_anchor = capture_workspace_anchor(str(git_root))
        can_apply = self._patch_in_workspace(meta, changed_files, patch_bytes, workspace) and not head_drifted and not touched_dirty and apply_check_ok
        patch_text = patch_bytes.decode("utf-8", errors="replace")

        return {
            "room_id": rid,
            "seat_handle": seat,
            "git_root": str(git_root),
            "worktree_path": str(wt_path),
            "base_commit": base_commit,
            "current_head": current_head,
            "canonical_head": canonical_head,
            "head_drifted": head_drifted,
            "patch_sha256": patch_sha256,
            "empty": len(patch_bytes) == 0,
            "changed_files": [redact_text(p) for p in changed_files],
            "diff_stat": redact_text(diff_stat),
            "diff_text": truncate_text(redact_text(patch_text), max_diff_chars),
            "patch_bytes_len": len(patch_bytes),
            "target_touched_dirty_files": [redact_text(p) for p in touched_dirty],
            "apply_check_ok": apply_check_ok,
            "apply_check_error": redact_text(apply_check_err),
            "can_apply": can_apply,
            "target_anchor_hash": str(target_anchor.get("anchor_hash") or ""),
            "test_status": dict(meta.get("test_status") or {}),
        }

    def apply_patch(
        self,
        room_id: str,
        seat_handle: str,
        *,
        expected_base_commit: str,
        expected_patch_sha256: str,
        workspace: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Verify base commit, patch hash, target-repo drift, and `git apply --check`, then apply cleanly.

        Raises `WorktreeDriftError` WITHOUT mutating any file if base commit, canonical HEAD,
        patch hash, or touched files drifted since preview, or if `git apply --check` fails.
        Unrelated uncommitted user edits in the canonical repository are preserved untouched.
        """
        with self._lock:
            if not self._enabled:
                raise WorktreeDisabledError("WorktreeManager is disabled; refusing to apply patch.")

            rid, seat = self._validate_room_and_seat(room_id, seat_handle)
            meta = self._read_meta(rid, seat)
            if meta is None:
                raise WorktreeError(f"No Concile-managed worktree found for room={rid!r}, seat=@{seat}.")
            wt_path = self._worktree_path(rid, seat, create_parent=False)
            if not wt_path.is_dir():
                raise WorktreeError(f"Worktree directory missing on disk: {wt_path}")

            git_root = Path(str(meta.get("git_root") or "")).resolve()
            base_commit = str(meta.get("base_commit") or "")
            exp_base = str(expected_base_commit or "").strip()
            exp_sha = str(expected_patch_sha256 or "").strip().lower()

            if not exp_base or base_commit != exp_base:
                raise WorktreeDriftError(
                    f"Base commit mismatch: worktree base is {base_commit!r}, caller expected {exp_base!r}."
                )

            _, _, entries = self._check_worktree_clean(wt_path, base_commit)
            patch_bytes, changed_files, diff_stat = self._build_worktree_patch(wt_path, base_commit, entries)
            if not self._patch_in_workspace(meta, changed_files, patch_bytes, workspace):
                raise WorktreeDriftError("The patch changes paths outside the room workspace.")
            actual_sha = _sha256_bytes(patch_bytes)
            if actual_sha != exp_sha:
                raise WorktreeDriftError(
                    f"Patch drifted since preview: expected sha256 {exp_sha!r}, got {actual_sha!r}."
                )

            repo = self.inspect_repo(git_root)
            canonical_head = str(repo.get("head") or "")
            if canonical_head != exp_base:
                raise WorktreeDriftError(
                    f"Canonical repository HEAD drifted ({exp_base} -> {canonical_head}); "
                    "re-preview or rebase before applying."
                )

            touched_dirty = self._canonical_dirty_touched_files(git_root, changed_files)
            if touched_dirty:
                raise WorktreeDriftError(
                    f"Canonical repository has uncommitted changes on touched files: {', '.join(touched_dirty)}."
                )

            if not patch_bytes:
                return {
                    "applied": False,
                    "empty": True,
                    "room_id": rid,
                    "seat_handle": seat,
                    "git_root": str(git_root),
                    "base_commit": base_commit,
                    "patch_sha256": actual_sha,
                    "changed_files": [],
                    "diff_stat": "",
                }

            # Dry-run check BEFORE any write!
            rc_chk, _, err_chk = _run_git(git_root, _APPLY_CHECK_ARGS, input_bytes=patch_bytes)
            if rc_chk != 0:
                raise WorktreeDriftError(
                    "Patch conflict detected by `git apply --check` (no files mutated): "
                    f"{redact_text(err_chk.decode('utf-8', errors='replace').strip())}"
                )

            # Apply cleanly to canonical working tree (never touches unrelated uncommitted files).
            rc_app, _, err_app = _run_git(git_root, _APPLY_ARGS, input_bytes=patch_bytes)
            if rc_app != 0:
                raise WorktreeError(
                    f"`git apply` failed: {redact_text(err_app.decode('utf-8', errors='replace').strip())}"
                )

            now = time.time()
            applied_list = list(meta.get("applied_patches") or [])
            applied_list.append(
                {
                    "base_commit": base_commit,
                    "patch_sha256": actual_sha,
                    "changed_files": [redact_text(p) for p in changed_files],
                    "applied_at": now,
                }
            )
            meta["applied_patches"] = applied_list[-20:]
            meta["updated_at"] = now
            self._write_meta(rid, seat, meta)
            self._invalidate_caches(rid, seat)

            return {
                "applied": True,
                "empty": False,
                "room_id": rid,
                "seat_handle": seat,
                "git_root": str(git_root),
                "base_commit": base_commit,
                "patch_sha256": actual_sha,
                "changed_files": [redact_text(p) for p in changed_files],
                "diff_stat": redact_text(diff_stat),
            }

    # ------------------------------------------------------------------ safe pruning

    def prune_worktrees(
        self,
        room_id: Optional[str] = None,
        *,
        force_clean_only: bool = True,
    ) -> Dict[str, Any]:
        """Safely prune ONLY clean Concile-owned worktrees tracked in sibling metadata.

        NEVER deletes dirty worktrees (uncommitted changes or unapplied commits) and
        NEVER deletes non-Concile user directories.
        """
        with self._lock:
            pruned: List[Dict[str, Any]] = []
            skipped_dirty: List[Dict[str, Any]] = []
            ignored_unmanaged: List[str] = []

            if not self.worktrees_root.exists():
                return {
                    "pruned": pruned,
                    "skipped_dirty": skipped_dirty,
                    "ignored_unmanaged": ignored_unmanaged,
                }
            if self.worktrees_root.is_symlink():
                raise WorktreeSecurityError(f"Refusing symlinked worktree root: {self.worktrees_root}")

            room_targets: List[Tuple[str, Path]] = []
            if room_id is not None:
                rid = self._validate_room_only(room_id)
                rdir = self._room_dir(rid, create=False)
                if rdir.is_dir():
                    room_targets.append((rid, rdir))
            else:
                for child in sorted(self.worktrees_root.iterdir()):
                    if child.is_symlink() or not child.is_dir():
                        ignored_unmanaged.append(str(child))
                        continue
                    try:
                        rid = self._validate_room_only(child.name)
                    except WorktreeSecurityError:
                        ignored_unmanaged.append(str(child))
                        continue
                    room_targets.append((rid, child))

            for rid, rdir in room_targets:
                managed_seats: Set[str] = set()
                for entry in sorted(rdir.iterdir()):
                    if entry.is_symlink():
                        ignored_unmanaged.append(str(entry))
                        continue
                    if entry.is_file() and entry.name.startswith(_META_PREFIX) and entry.name.endswith(_META_SUFFIX):
                        seat_candidate = entry.name[len(_META_PREFIX) : -len(_META_SUFFIX)]
                        try:
                            _, seat = self._validate_room_and_seat(rid, seat_candidate)
                            meta = self._read_meta(rid, seat)
                        except Exception:
                            if _LIMITER.allow("unmanaged or invalid worktree entry; leaving it alone"):
                                logger.debug("unmanaged or invalid worktree entry; leaving it alone", exc_info=True)
                            ignored_unmanaged.append(str(entry))
                            continue
                        if meta is None:
                            ignored_unmanaged.append(str(entry))
                            continue
                        managed_seats.add(seat)

                        wt_path = rdir / seat
                        if wt_path.is_symlink():
                            ignored_unmanaged.append(str(wt_path))
                            continue
                        if not wt_path.exists():
                            # Worktree already gone on disk; clean stale metadata only.
                            entry.unlink(missing_ok=True)
                            self._invalidate_caches(rid, seat)
                            pruned.append(
                                {
                                    "room_id": rid,
                                    "seat_handle": seat,
                                    "worktree_path": str(wt_path),
                                    "stale_metadata_only": True,
                                }
                            )
                            continue

                        base_commit = str(meta.get("base_commit") or "")
                        is_clean, current_head, porcelain = self._check_worktree_clean(wt_path, base_commit)
                        # Always protect dirty worktrees (Concile never deletes dirty worktrees during prune).
                        if not is_clean:
                            skipped_dirty.append(
                                {
                                    "room_id": rid,
                                    "seat_handle": seat,
                                    "worktree_path": str(wt_path),
                                    "base_commit": base_commit,
                                    "current_head": current_head,
                                    "dirty_entries_count": len(porcelain),
                                }
                            )
                            continue

                        git_root = Path(str(meta.get("git_root") or "")).resolve()
                        if git_root.is_dir():
                            # Never pass `--force` to `git worktree remove` so Git independently enforces cleanliness!
                            rc_rm, _, err_rm = _run_git(
                                git_root, ["worktree", "remove", *end_of_options(), str(wt_path)]
                            )
                            if rc_rm != 0:
                                skipped_dirty.append(
                                    {
                                        "room_id": rid,
                                        "seat_handle": seat,
                                        "worktree_path": str(wt_path),
                                        "reason": redact_text(err_rm.decode("utf-8", errors="replace").strip()),
                                    }
                                )
                                continue
                        else:
                            skipped_dirty.append({"room_id": rid, "seat_handle": seat, "worktree_path": str(wt_path)})
                            continue

                        entry.unlink(missing_ok=True)
                        self._invalidate_caches(rid, seat)
                        pruned.append(
                            {
                                "room_id": rid,
                                "seat_handle": seat,
                                "worktree_path": str(wt_path),
                                "stale_metadata_only": False,
                            }
                        )

                # Record unmanaged sibling entries (never deleted!)
                for entry in sorted(rdir.iterdir()):
                    if entry.name.startswith(_META_PREFIX) and entry.name.endswith(_META_SUFFIX):
                        continue
                    if entry.name not in managed_seats:
                        ignored_unmanaged.append(str(entry))

                # Remove empty room directory only if completely empty.
                try:
                    if rdir.is_dir() and not any(rdir.iterdir()):
                        rdir.rmdir()
                except OSError:
                    logger.debug("could not check an empty room worktree directory", exc_info=True)

            return {
                "pruned": pruned,
                "skipped_dirty": skipped_dirty,
                "ignored_unmanaged": ignored_unmanaged,
            }
