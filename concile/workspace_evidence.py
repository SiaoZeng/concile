"""Workspace Truth Anchors for Git (incl. subdirs & linked worktrees) and Non-Git directories.

Implements Spec v2 P0-B5 & R4 using pure Python 3.9+ stdlib:
- Git workspaces are detected via `git rev-parse --show-toplevel` (correctly handling
  nested subdirectories and linked `git worktree` checkouts where `.git` is a file).
- Captures compact, redacted cryptographic hashes (`HEAD`, `git diff`, status, modified and
  untracked file SHA-256s) — NEVER stores raw file contents, bulk copies, or secrets in SQLite.
- Non-Git workspaces build a bounded content-hash manifest (`max_files`, `max_file_bytes`),
  rechecking content on each observation and marking truncated / omitted
  observations explicitly as `coverage_incomplete` so reconciliation fails closed.
"""

from __future__ import annotations

import json
import os
import re
import stat
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from concile.git_utils import diff_patch, end_of_options, run_git, run_git_stdout, sha256_bytes
from concile.redaction import normalize_workspace_path, redact_text
from concile.log import RateLimiter, get_logger

logger = get_logger(__name__)
_LOG_LIMITER = RateLimiter(30.0)

DEFAULT_MAX_FILES = 500
DEFAULT_MAX_FILE_BYTES = 2_000_000
_GIT_ROOT_TTL_S = 15.0
_GIT_ROOT_CACHE_LOCK = threading.Lock()
_GIT_ROOT_CACHE: Dict[str, Tuple[float, Optional[Path]]] = {}
# `git_utils` scrubs every other `GIT_*` variable (including `GIT_DIR`/`GIT_WORK_TREE`), so only
# these discovery limits can still change what `rev-parse --show-toplevel` resolves; bypass the
# root cache when one is set.
_GIT_ENV_OVERRIDE_KEYS = (
    "GIT_CEILING_DIRECTORIES",
    "GIT_DISCOVERY_ACROSS_FILESYSTEM",
)


def clear_git_root_cache() -> None:
    with _GIT_ROOT_CACHE_LOCK:
        _GIT_ROOT_CACHE.clear()


def _has_closer_git_marker(ws: Path, root: Path) -> bool:
    """Return True if any directory from `ws` up to (excluding) `root` contains `.git`, or `ws` is not inside `root`."""
    cur = ws
    while True:
        if cur == root:
            return False
        if (cur / ".git").exists():
            return True
        parent = cur.parent
        if parent == cur:
            return True
        cur = parent
_IGNORED_DIRS: Set[str] = {
    ".git",
    "node_modules",
    "__pycache__",
    ".venv",
    "venv",
    ".concile",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".tox",
    ".nox",
    "dist",
    "build",
}


def _sha256_bytes(data: bytes) -> str:
    return sha256_bytes(data)


def _sha256_file(path: Path, *, max_bytes: int = DEFAULT_MAX_FILE_BYTES) -> Tuple[str, bool]:
    """Return `(digest_or_marker, truncated_flag)` without following symlinks."""
    try:
        flags = os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW
        with os.fdopen(os.open(path, flags), "rb") as fh:
            before = os.fstat(fh.fileno())
            if not stat.S_ISREG(before.st_mode):
                return "<nonfile>", True
            if before.st_size > max_bytes:
                return f"<oversize:{before.st_size}>", True
            data = fh.read(max_bytes + 1)
            after = os.fstat(fh.fileno())
            if len(data) != before.st_size or before.st_ctime_ns != after.st_ctime_ns:
                return "<changed during capture>", True
            return _sha256_bytes(data), False
    except OSError:
        return "<unreadable>", True


def _canonical_hash(payload: Dict[str, Any]) -> str:
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return _sha256_bytes(raw)


def _run_git(cwd: Path, args: List[str], *, timeout: float = 10.0) -> Tuple[int, bytes]:
    return run_git_stdout(cwd, args, timeout=timeout)


def _diff_patch(
    cwd: Path, args: List[str], *, timeout: float = 10.0, global_options: Sequence[str] = ()
) -> Tuple[int, bytes]:
    rc, out, _err = diff_patch(cwd, args, timeout=timeout, global_options=global_options)
    return rc, out


def detect_git_root(workspace_path: str) -> Optional[Path]:
    """Resolve canonical Git worktree root via Git itself (handles subdirs and linked worktrees)."""
    norm = normalize_workspace_path(workspace_path)
    if not norm:
        return None
    ws = Path(norm)
    env_override = any(k in os.environ for k in _GIT_ENV_OVERRIDE_KEYS)
    now = time.monotonic()
    if not env_override:
        with _GIT_ROOT_CACHE_LOCK:
            cached = _GIT_ROOT_CACHE.get(norm)
            if cached is not None and (now - cached[0]) < _GIT_ROOT_TTL_S:
                cached_root = cached[1]
                if (
                    cached_root is not None
                    and ws.is_dir()
                    and (cached_root / ".git" / "HEAD").is_file()
                    and not _has_closer_git_marker(ws, cached_root)
                ):
                    return cached_root
                if (
                    cached_root is None
                    and ws.is_dir()
                    and not any((p / ".git").exists() for p in (ws, *ws.parents))
                ):
                    return None
    rc, out = _run_git(ws, ["rev-parse", "--show-toplevel"])
    if rc != 0:
        resolved: Optional[Path] = None
    else:
        root_str = out.decode("utf-8", errors="replace").strip()
        if not root_str:
            resolved = None
        else:
            try:
                resolved = Path(root_str).resolve()
            except OSError:
                resolved = Path(root_str)
    if not env_override and (resolved is None or (resolved / ".git" / "HEAD").is_file()):
        with _GIT_ROOT_CACHE_LOCK:
            if len(_GIT_ROOT_CACHE) > 128:
                _GIT_ROOT_CACHE.clear()
            _GIT_ROOT_CACHE[norm] = (now, resolved)
    return resolved


def _rewind_status(ws: Path) -> Tuple[str, List[bytes]]:
    # --branch binds status and HEAD in one observation. Ignore untracked files:
    # the reverse patch below only contains tracked changes under this directory.
    code, output = _run_git(ws, ["status", "--porcelain=v2", "--branch", "-z",
                                 "--untracked-files=no", "--no-renames", "--", "."])
    if code:
        return "", []
    entries = output.split(b"\0")
    head = next((e[13:].decode("ascii") for e in entries if e.startswith(b"# branch.oid ")), "")
    if not re.fullmatch(r"[a-f0-9]{40}|[a-f0-9]{64}", head):
        return "", []
    return head, [e for e in entries if e and not e.startswith(b"#")]


def capture_rewind_base(workspace: str) -> str:
    """A clean tracked state has an existing immutable Git object for this event."""
    if not workspace:
        return ""
    ws = Path(workspace)
    # Avoid spawning git on every message in non-Git rooms.
    if not any((parent / ".git").exists() for parent in (ws, *ws.parents)):
        return ""
    head, changes = _rewind_status(ws)
    if not head or changes:
        return ""
    rc, flags = _run_git(ws, ["ls-files", "-v", "-z", "--", "."])
    if rc or any(entry[:1] != b"H" for entry in flags.split(b"\0") if entry):
        return ""
    return head


def rewind_patch(workspace: str, base_head: str) -> Optional[Tuple[Path, List[str], bytes]]:
    """Return the exact reversible workspace patch. Leave the index and other paths alone."""
    if not workspace or not base_head:
        return None
    ws = Path(workspace).resolve()
    root = detect_git_root(str(ws))
    if root is None:
        return None
    head, changes = _rewind_status(ws)
    if head != base_head:
        return None
    paths = []
    for line in changes:
        fields = line.split(b" ", 8)
        # Decline staged, unmerged, renamed, submodule, and type changes.
        if (len(fields) != 9 or fields[0] != b"1" or fields[1] not in (b".M", b".D")
                or fields[2] != b"N..." or fields[3] not in (b"100644", b"100755")):
            return None
        try:
            path = fields[8].decode("utf-8")
            relative = (root / path).relative_to(ws)
        except (UnicodeError, ValueError):
            logger.debug("patch entry path is not a UTF-8 path inside the workspace", exc_info=True)
            return None
        if redact_text(path) != path or ".." in relative.parts:
            return None
        paths.append(str(relative))
    spec = str(ws.relative_to(root))
    rc, patch = _diff_patch(root, ["--no-renames", *end_of_options(), base_head, "--", spec],
                            global_options=("--literal-pathspecs",))
    if rc or bool(patch) != bool(paths):
        return None
    return root, sorted(paths), patch


def apply_rewind_patch(root: Path, patch: bytes) -> None:
    if not patch:
        return
    # git apply checks the preimage, has all-or-nothing conflict semantics, and
    # leaves staged files alone. Never invoke a repository-wide checkout.
    rc, _out, err = run_git(root, ["apply", "--reverse", "--binary", "--whitespace=nowarn", "-"],
                            input_bytes=patch, timeout=30)
    if rc:
        raise RuntimeError(redact_text(err.decode("utf-8", "replace"))[:400])


def _has_top_level_ignored(git_root: Path) -> int:
    """Fast O(top-level entries) check (~8ms) for ignored root dirs/files (avoids walking 200k ML/venv files)."""
    try:
        names = [e.name for e in os.scandir(git_root) if e.name != ".git"]
    except OSError:
        logger.debug("could not list the git root for ignored entries", exc_info=True)
        return 0
    if not names:
        return 0
    payload = ("\0".join(names) + "\0").encode("utf-8", errors="surrogateescape")
    rc, out, _err = run_git(git_root, ["check-ignore", "--stdin", "-z"], input_bytes=payload, timeout=2.5)
    if rc < 0:
        return 1  # fail-closed: Git did not complete (spawn failure, timeout or signal)
    if rc == 0 and out:
        return sum(1 for tok in out.split(b"\x00") if tok)
    return 0


def _filter_ignored_paths(git_root: Path, rel_paths: Sequence[str], *, fail_closed: bool = False) -> Tuple[Set[str], bool]:
    """Return `(ignored_subset, check_failed)` for `rel_paths` respecting nested `.gitignore`."""
    if not rel_paths:
        return set(), False
    payload = ("\0".join(rel_paths) + "\0").encode("utf-8", errors="surrogateescape")
    rc, out, err = run_git(git_root, ["check-ignore", "--stdin", "-z"], input_bytes=payload, timeout=2.5)
    if rc < 0:
        if fail_closed:
            raise RuntimeError(f"git check-ignore failed: {err.decode('utf-8', errors='replace')}")
        return set(), True
    if rc == 0 and out:
        return {tok.decode("utf-8", errors="replace") for tok in out.split(b"\x00") if tok}, False
    if rc == 1:
        # Exit code 1 means none of the candidate paths were ignored (normal git check-ignore contract).
        return set(), False
    if fail_closed:
        raise RuntimeError(f"git check-ignore exited {rc}")
    return set(), True


def _capture_git_anchor(
    ws: Path,
    git_root: Path,
    *,
    max_files: int,
    max_file_bytes: int,
) -> Dict[str, Any]:
    rc_head, out_head = _run_git(git_root, ["rev-parse", "--verify", "HEAD"])
    head = out_head.decode("utf-8", errors="replace").strip() if rc_head == 0 else ""

    if head:
        rc_diff, out_diff = _diff_patch(git_root, ["HEAD", "--"])
        tracked_diff_sha = _sha256_bytes(out_diff) if rc_diff == 0 else ""
    else:
        rc_d1, out_d1 = _diff_patch(git_root, [])
        rc_d2, out_d2 = _diff_patch(git_root, ["--cached"])
        tracked_diff_sha = _sha256_bytes((out_d1 if rc_d1 == 0 else b"") + b"\x00" + (out_d2 if rc_d2 == 0 else b""))

    status_lines: List[str] = []
    tracked_modified_hashes: Dict[str, str] = {}
    untracked_hashes: Dict[str, str] = {}
    truncated = False
    unobserved_count = 0
    seen_count = 0
    hit_walk_cap = False

    # Fast top-level ignored probe first (~8ms). `--no-renames` avoids O(N^2) rename detection (~250ms faster).
    top_ignored = _has_top_level_ignored(git_root)
    if top_ignored > 0:
        truncated = True
        unobserved_count += top_ignored
        rc_st, out_st = _run_git(git_root, ["status", "--porcelain=v1", "-z", "-unormal", "--no-renames"])
    else:
        rc_st, out_st = _run_git(
            git_root,
            ["status", "--porcelain=v1", "--ignored=matching", "-z", "-unormal", "--no-renames"],
            timeout=3.0,
        )
        if rc_st != 0:
            # Timeout or error on ignored scan -> fail-closed `truncated=True`, fall back to non-ignored status.
            truncated = True
            unobserved_count += 1
            rc_st, out_st = _run_git(git_root, ["status", "--porcelain=v1", "-z", "-unormal", "--no-renames"])

    if rc_st == 0 and out_st:
        tokens = out_st.split(b"\x00")
        idx = 0
        deferred_walk_files: List[Tuple[str, Path]] = []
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
            # Renamed/copied entries in `-z` porcelain emit an extra NUL-terminated source path.
            if xy[0] in ("R", "C") or xy[1] in ("R", "C"):
                if idx < len(tokens):
                    idx += 1
            if xy == "!!":
                truncated = True
                unobserved_count += 1
                continue
            if xy == "??" and rel_path.endswith("/"):
                # Collect bounded candidates across ALL untracked directories and filter ignored
                # paths in ONE single batched `git check-ignore --stdin -z` call after the loop.
                if hit_walk_cap:
                    truncated = True
                    unobserved_count += 1
                    continue
                dir_full = git_root / rel_path
                if dir_full.is_dir() and not os.path.islink(dir_full):
                    walk_limit = max_files + 64
                    for root_d, subdirs, fnames in os.walk(dir_full, followlinks=False):
                        kept_subdirs: List[str] = []
                        for d in sorted(subdirs):
                            if d == ".git":
                                continue
                            d_path = Path(root_d) / d
                            if d in _IGNORED_DIRS or os.path.islink(d_path):
                                # Fail-closed: skipping ignored-name subdirs or symlinked dirs marks coverage incomplete.
                                truncated = True
                                unobserved_count += 1
                                continue
                            kept_subdirs.append(d)
                        subdirs[:] = kept_subdirs
                        fnames.sort()
                        for fn in fnames:
                            f_full = Path(root_d) / fn
                            try:
                                f_rel = str(f_full.relative_to(git_root))
                            except ValueError:
                                if _LOG_LIMITER.allow("git anchor path outside the git root; skipping it"):
                                    logger.debug("git anchor path outside the git root; skipping it", exc_info=True)
                                continue
                            deferred_walk_files.append((f_rel, f_full))
                            if len(deferred_walk_files) >= walk_limit:
                                hit_walk_cap = True
                                subdirs[:] = []
                                break
                        if hit_walk_cap:
                            break
                continue
            safe_rel = redact_text(rel_path)
            seen_count += 1
            if seen_count > max_files:
                truncated = True
                unobserved_count += 1
                continue
            status_lines.append(f"{xy} {safe_rel}")
            full_path = git_root / rel_path
            dest = untracked_hashes if xy == "??" else tracked_modified_hashes
            missing_marker = "<missing>" if xy == "??" else "<deleted>"
            if full_path.exists() or os.path.islink(full_path):
                dig, over = _sha256_file(full_path, max_bytes=max_file_bytes)
                if over:
                    truncated = True
                dest[safe_rel] = dig
            else:
                dest[safe_rel] = missing_marker

        if deferred_walk_files:
            ignored_set, ignore_err = _filter_ignored_paths(git_root, [r for r, _ in deferred_walk_files])
            if ignore_err:
                truncated = True
                unobserved_count += 1
            if ignored_set:
                truncated = True
                unobserved_count += len(ignored_set)
            for f_rel, f_full in deferred_walk_files:
                if f_rel in ignored_set:
                    continue
                seen_count += 1
                if seen_count > max_files:
                    truncated = True
                    unobserved_count += 1
                    continue
                safe_sub = redact_text(f_rel)
                status_lines.append(f"?? {safe_sub}")
                if f_full.exists() or os.path.islink(f_full):
                    dig, over = _sha256_file(f_full, max_bytes=max_file_bytes)
                    if over:
                        truncated = True
                    untracked_hashes[safe_sub] = dig
                else:
                    untracked_hashes[safe_sub] = "<missing>"
            if hit_walk_cap:
                truncated = True
                unobserved_count += 1
    elif rc_st != 0:
        truncated = True

    status_lines.sort()
    scan_cap_hit = bool(hit_walk_cap or seen_count > max_files)
    hash_basis = {
        "kind": "git",
        "git_root": str(git_root),
        "head": head,
        "tracked_diff_sha256": tracked_diff_sha,
        "status_lines": status_lines,
        "tracked_modified_hashes": tracked_modified_hashes,
        "untracked_hashes": untracked_hashes,
        "truncated": truncated,
        "unobserved_paths_count": unobserved_count,
    }
    return {
        **hash_basis,
        "scan_cap_hit": scan_cap_hit,
        "workspace_path": str(ws),
        "captured_at": time.time(),
        "captured_at_ns": time.time_ns(),
        "anchor_hash": _canonical_hash(hash_basis),
    }


def _capture_non_git_anchor(
    ws: Path,
    *,
    max_files: int,
    max_file_bytes: int,
    prior_anchor: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    file_hashes: Dict[str, str] = {}
    file_meta: Dict[str, List[int]] = {}
    truncated = False
    scan_cap_hit = False
    unobserved_count = 0

    if not ws.is_dir():
        truncated = True
        unobserved_count += 1

    def on_walk_error(_error: OSError) -> None:
        nonlocal truncated, unobserved_count
        truncated = True
        unobserved_count += 1

    for root, dirs, files in os.walk(ws, followlinks=False, onerror=on_walk_error):
        omitted = sum(d in _IGNORED_DIRS or os.path.islink(os.path.join(root, d)) for d in dirs)
        if omitted:
            truncated = True
            unobserved_count += omitted
        dirs[:] = sorted(d for d in dirs if d not in _IGNORED_DIRS and not os.path.islink(os.path.join(root, d)))
        sorted_files = sorted(files)
        for file_idx, fname in enumerate(sorted_files):
            full = Path(root) / fname
            if os.path.islink(full):
                truncated = True
                unobserved_count += 1
                continue
            try:
                rel = str(full.relative_to(ws))
            except ValueError:
                if _LOG_LIMITER.allow("workspace anchor path outside the workspace; skipping it"):
                    logger.debug("workspace anchor path outside the workspace; skipping it", exc_info=True)
                continue
            safe_rel = redact_text(rel)
            if len(file_hashes) >= max_files:
                # Cap reached: stop walking entirely (a huge non-git tree such as `~` must not be
                # enumerated in full). Coverage is reported as incomplete so reconciliation fails
                # closed; the count covers the rest of this directory only (a lower bound).
                truncated = True
                scan_cap_hit = True
                unobserved_count += len(sorted_files) - file_idx
                break
            try:
                st = os.lstat(full)
            except OSError:
                file_hashes[safe_rel] = "<unreadable>"
                truncated = True
                continue
            size = int(st.st_size)
            mtime_ns = int(st.st_mtime_ns)
            file_meta[safe_rel] = [size, mtime_ns]

            prior_meta = (prior_anchor or {}).get("file_meta") if isinstance(prior_anchor, dict) else None
            prior_hashes = (prior_anchor or {}).get("file_hashes") if isinstance(prior_anchor, dict) else None
            if (
                isinstance(prior_meta, dict)
                and isinstance(prior_hashes, dict)
                and prior_meta.get(safe_rel) == [size, mtime_ns]
                and safe_rel in prior_hashes
                and size <= max_file_bytes
            ):
                file_hashes[safe_rel] = str(prior_hashes[safe_rel])
                continue

            dig, over = _sha256_file(full, max_bytes=max_file_bytes)
            if over:
                truncated = True
            file_hashes[safe_rel] = dig
        if scan_cap_hit:
            dirs[:] = []
            break

    hash_basis = {
        "kind": "non_git",
        "workspace_path": str(ws),
        "file_hashes": file_hashes,
        "truncated": truncated,
        "unobserved_paths_count": unobserved_count,
    }
    return {
        **hash_basis,
        "scan_cap_hit": scan_cap_hit,
        "file_meta": file_meta,
        "captured_at": time.time(),
        "captured_at_ns": time.time_ns(),
        "anchor_hash": _canonical_hash(hash_basis),
    }


def capture_workspace_anchor(
    workspace_path: str,
    *,
    max_files: int = DEFAULT_MAX_FILES,
    max_file_bytes: int = DEFAULT_MAX_FILE_BYTES,
    prior_anchor: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Capture a redacted, bounded truth anchor for a Git or Non-Git workspace."""
    norm = normalize_workspace_path(workspace_path)
    if not norm:
        return {
            "kind": "none",
            "workspace_path": "",
            "truncated": True,
            "scan_cap_hit": False,
            "unobserved_paths_count": 0,
            "captured_at": time.time(),
            "captured_at_ns": time.time_ns(),
            "anchor_hash": "",
        }
    ws = Path(norm)
    cap_files = max(1, min(int(max_files), 2000))
    cap_bytes = max(1024, min(int(max_file_bytes), 10_000_000))
    git_root = detect_git_root(norm)
    if git_root is not None:
        return _capture_git_anchor(ws, git_root, max_files=cap_files, max_file_bytes=cap_bytes)
    return _capture_non_git_anchor(ws, max_files=cap_files, max_file_bytes=cap_bytes, prior_anchor=prior_anchor)


def _has_external_effects(effects: Optional[Dict[str, Any]]) -> bool:
    if not isinstance(effects, dict) or not effects:
        return False
    if effects.get("unobserved_side_effects") or effects.get("unobserved_paths"):
        return True
    for key in ("shell_commands", "mcp_writes", "network_calls", "external_tools"):
        val = effects.get(key)
        if isinstance(val, (list, dict, set)) and len(val) > 0:
            return True
        if isinstance(val, (int, float)) and val > 0:
            return True
        if isinstance(val, bool) and val:
            return True
    return False


def compare_anchors(
    before: Optional[Dict[str, Any]],
    after: Optional[Dict[str, Any]],
    *,
    external_effects: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Compare before/after workspace truth anchors and summarize observed/unobserved changes."""
    b = before if isinstance(before, dict) else {}
    a = after if isinstance(after, dict) else {}
    before_hash = str(b.get("anchor_hash") or "")
    after_hash = str(a.get("anchor_hash") or "")
    b_kind = str(b.get("kind") or "none")
    a_kind = str(a.get("kind") or "none")

    coverage_incomplete = bool(
        not b
        or not a
        or b_kind == "none"
        or a_kind == "none"
        or b_kind != a_kind
        or b.get("truncated")
        or a.get("truncated")
        or int(b.get("unobserved_paths_count") or 0) > 0
        or int(a.get("unobserved_paths_count") or 0) > 0
    )
    ext_present = _has_external_effects(external_effects)

    changed_set: Set[str] = set()
    untracked_changed: Set[str] = set()
    head_changed = False

    if b_kind == "git" and a_kind == "git":
        head_changed = str(b.get("head") or "") != str(a.get("head") or "")
        b_mod = b.get("tracked_modified_hashes") if isinstance(b.get("tracked_modified_hashes"), dict) else {}
        a_mod = a.get("tracked_modified_hashes") if isinstance(a.get("tracked_modified_hashes"), dict) else {}
        for p in set(b_mod) | set(a_mod):
            if b_mod.get(p) != a_mod.get(p):
                changed_set.add(str(p))

        b_unt = b.get("untracked_hashes") if isinstance(b.get("untracked_hashes"), dict) else {}
        a_unt = a.get("untracked_hashes") if isinstance(a.get("untracked_hashes"), dict) else {}
        for p in set(b_unt) | set(a_unt):
            if b_unt.get(p) != a_unt.get(p):
                changed_set.add(str(p))
                untracked_changed.add(str(p))

        # Also catch status-only transitions (e.g., staged vs unstaged) if diff hash shifted.
        if not changed_set and (b.get("status_lines") != a.get("status_lines")):
            for line in (set(a.get("status_lines") or []) ^ set(b.get("status_lines") or [])):
                parts = str(line).split(" ", 1)
                if len(parts) == 2:
                    changed_set.add(parts[1].strip())
    elif b_kind == "non_git" and a_kind == "non_git":
        b_files = b.get("file_hashes") if isinstance(b.get("file_hashes"), dict) else {}
        a_files = a.get("file_hashes") if isinstance(a.get("file_hashes"), dict) else {}
        for p in set(b_files) | set(a_files):
            if b_files.get(p) != a_files.get(p):
                changed_set.add(str(p))

    changed_files = sorted(changed_set)[:200]
    untracked_sorted = sorted(untracked_changed)[:200]
    scan_cap_hit = bool(b.get("scan_cap_hit") or a.get("scan_cap_hit"))
    changed = bool(
        (before_hash and after_hash and before_hash != after_hash)
        or changed_files
        or head_changed
    )

    parts: List[str] = []
    if head_changed:
        parts.append("Git HEAD changed")
    if changed_files:
        preview = ", ".join(changed_files[:8])
        if len(changed_files) > 8:
            preview += f" (+{len(changed_files) - 8} more)"
        parts.append(f"Changed files ({len(changed_files)}): {preview}")
    if coverage_incomplete:
        parts.append("Workspace coverage incomplete (truncated or non-observed paths)")
    if ext_present:
        parts.append("Potential unobserved external side effects recorded")
    if not parts:
        parts.append("No workspace changes detected")

    return {
        "kind": a_kind,
        "changed": changed,
        "changed_files": changed_files,
        "untracked_changed": untracked_sorted,
        "head_changed": head_changed,
        "coverage_incomplete": coverage_incomplete,
        "scan_cap_hit": scan_cap_hit,
        "external_effects_present": ext_present,
        "before_hash": before_hash,
        "after_hash": after_hash,
        "summary": redact_text("; ".join(parts)),
    }


def _is_within_allowed_roots(resolved: Path, roots: Sequence[Path]) -> bool:
    for root in roots:
        try:
            rel = resolved.relative_to(root)
        except ValueError:
            if _LOG_LIMITER.allow("path is outside an allowed artifact root"):
                logger.debug("path is outside an allowed artifact root", exc_info=True)
            continue
        if any(part in (".git", ".concile") for part in rel.parts):
            return False
        return True
    return False


def capture_artifact_fingerprint(
    paths: Sequence[str],
    *,
    workspace_root: str = "",
    allowed_roots: Optional[Sequence[str]] = None,
    max_paths: int = 128,
) -> Dict[str, Tuple[int, int]]:
    """Fast O(1)-stat `(size, mtime_ns)` fingerprint for explicit file paths inside allowed workspace roots.

    Detects newly written/updated files even beyond git's 500-file anchor scan cap or inside
    explicitly attached room `extra_dirs` / worktrees without recursive walks or external leaks.
    """
    roots: List[Path] = []
    seen_roots: Set[str] = set()
    ws_base: Optional[Path] = None
    for idx, raw_root in enumerate((workspace_root, *(allowed_roots or ()))):
        norm_r = normalize_workspace_path(str(raw_root or ""))
        if not norm_r:
            continue
        try:
            res_r = Path(norm_r).resolve()
        except OSError:
            if _LOG_LIMITER.allow("could not resolve an artifact root; skipping it"):
                logger.debug("could not resolve an artifact root; skipping it", exc_info=True)
            continue
        r_key = str(res_r)
        if idx == 0:
            ws_base = res_r
        if r_key not in seen_roots:
            seen_roots.add(r_key)
            roots.append(res_r)
    if not roots:
        return {}
    if ws_base is None:
        ws_base = roots[0]

    cap = max(1, int(max_paths))
    max_candidates = cap * 4
    out: Dict[str, Tuple[int, int]] = {}
    seen: Set[str] = set()
    inspected = 0
    for raw in paths or ():
        if len(out) >= cap or inspected >= max_candidates:
            break
        s = str(raw or "").strip()
        if not s:
            continue
        inspected += 1
        p = Path(s).expanduser()
        if not p.is_absolute():
            p = ws_base / p
        try:
            resolved = p.resolve(strict=True)
        except OSError:
            if _LOG_LIMITER.allow("could not resolve an artifact candidate; skipping it"):
                logger.debug("could not resolve an artifact candidate; skipping it", exc_info=True)
            continue
        norm_key = str(resolved)
        if norm_key in seen:
            continue
        seen.add(norm_key)
        if not _is_within_allowed_roots(resolved, roots):
            continue
        try:
            st = os.lstat(resolved)
        except OSError:
            if _LOG_LIMITER.allow("could not stat an artifact candidate; skipping it"):
                logger.debug("could not stat an artifact candidate; skipping it", exc_info=True)
            continue
        if not stat.S_ISREG(st.st_mode):
            continue
        out[norm_key] = (int(st.st_size), int(st.st_mtime_ns))
    return out


def detect_artifact_progress(
    prev_fingerprints: Dict[str, Tuple[int, int]],
    cur_fingerprints: Dict[str, Tuple[int, int]],
    *,
    round_started_ns: int = 0,
) -> bool:
    """Return True iff any referenced artifact changed since last round or was modified during this round."""
    # Tight 50ms filesystem granularity buffer plus upper bound against future-skewed mtimes.
    min_fresh_ns = max(0, int(round_started_ns) - 50_000_000) if round_started_ns > 0 else 0
    max_fresh_ns = time.time_ns() + 5_000_000_000
    for path_key, cur_meta in cur_fingerprints.items():
        prev_meta = prev_fingerprints.get(path_key)
        if prev_meta is not None:
            if prev_meta != cur_meta:
                return True
        elif min_fresh_ns > 0 and min_fresh_ns <= cur_meta[1] <= max_fresh_ns:
            return True
    return False


def detect_external_artifact_dirs(
    paths: Sequence[str],
    *,
    workspace_root: str = "",
    allowed_roots: Optional[Sequence[str]] = None,
    max_dirs: int = 3,
) -> List[str]:
    """Return unique existing parent directories for referenced artifacts outside `allowed_roots`."""
    roots: List[Path] = []
    ws_base: Optional[Path] = None
    for idx, raw_root in enumerate((workspace_root, *(allowed_roots or ()))):
        norm_r = normalize_workspace_path(str(raw_root or ""))
        if not norm_r:
            continue
        try:
            res_r = Path(norm_r).resolve()
        except OSError:
            if _LOG_LIMITER.allow("could not resolve an artifact root; skipping it"):
                logger.debug("could not resolve an artifact root; skipping it", exc_info=True)
            continue
        if idx == 0:
            ws_base = res_r
        roots.append(res_r)
    if not roots:
        return []
    if ws_base is None:
        ws_base = roots[0]

    found: List[str] = []
    seen_dirs: Set[str] = set()
    for raw in (paths or ())[:64]:
        s = str(raw or "").strip()
        if not s:
            continue
        p = Path(s).expanduser()
        if not p.is_absolute():
            p = ws_base / p
        try:
            resolved = p.resolve(strict=True)
        except OSError:
            if _LOG_LIMITER.allow("could not resolve an external artifact candidate; skipping it"):
                logger.debug("could not resolve an external artifact candidate; skipping it", exc_info=True)
            continue
        if _is_within_allowed_roots(resolved, roots):
            continue
        try:
            st = os.lstat(resolved)
        except OSError:
            if _LOG_LIMITER.allow("could not stat an external artifact candidate; skipping it"):
                logger.debug("could not stat an external artifact candidate; skipping it", exc_info=True)
            continue
        if not stat.S_ISREG(st.st_mode):
            continue
        if any(part in (".git", ".concile") for part in resolved.parts):
            continue
        parent = resolved.parent
        # Suggest the parent directory (or 1 level up when inside per-run subdirs like `runs/<run>/file.md`).
        cand = parent.parent if parent.parent.name in ("runs", "outputs", "artifacts") else parent
        cand_str = str(cand)
        if cand_str and cand_str not in seen_dirs:
            seen_dirs.add(cand_str)
            found.append(cand_str)
            if len(found) >= max(1, int(max_dirs)):
                break
    return found
