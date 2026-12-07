"""Workspace and CLI skill discovery (`.agents/skills`, `.claude/skills`, `.codex/skills`, `~/.hermes/skills`).

Discovered skills become `prompt_template` catalog entries (`slash_commands.build_capability_catalog`) and are
listed by `/skills`; `read_workspace_skill` opens a catalogued SKILL.md under its declared root only.
"""

from __future__ import annotations

import os
import re
import stat
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from concile.log import get_logger
from concile.providers import slash_modes

logger = get_logger(__name__)


def _parse_skill_frontmatter(skill_md: Path) -> Tuple[str, str]:
    """Extract `(name, description)` from a SKILL.md YAML frontmatter using pure stdlib."""
    name = skill_md.parent.name
    desc = ""
    try:
        st = os.lstat(skill_md)
        if stat.S_ISLNK(st.st_mode) or st.st_size > 256_000:
            return name, desc
        text = skill_md.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return name, desc
    if text.startswith("---"):
        parts = text.split("---", 2)
        if len(parts) >= 3:
            fm = parts[1]
            for raw in fm.splitlines():
                line = raw.strip()
                if line.lower().startswith("name:"):
                    cand = line.split(":", 1)[1].strip().strip("'\"")
                    if cand:
                        name = cand
                elif line.lower().startswith("description:"):
                    cand = line.split(":", 1)[1].strip().strip("'\"")
                    if cand:
                        desc = cand[:220]
    return name, desc


def read_workspace_skill(entry: Dict[str, Any], workspace_path: str) -> str:
    """Open only the catalogued SKILL.md under its declared skill root."""
    roots = {**dict(slash_modes.WORKSPACE_SKILL_ROOTS), slash_modes.HOME_SKILL_ORIGIN: slash_modes.HOME_SKILL_ROOT}
    origin = entry.get("origin")
    if origin not in roots:
        raise ValueError("Unknown workspace skill source.")
    base = (_home_skill_base() if origin == slash_modes.HOME_SKILL_ORIGIN
            else Path(workspace_path)).expanduser().resolve()
    path = Path(entry["path"])
    parts = path.relative_to(base).parts
    if (parts[:len(roots[origin])] != roots[origin] or parts[-1] != "SKILL.md"
            or ".." in parts or len(parts) not in (len(roots[origin]) + 1, len(roots[origin]) + 2)):
        raise ValueError("Invalid workspace skill path.")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(base, flags)
    try:
        for part in parts[:-1]:
            new_fd = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = new_fd
        with os.fdopen(os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd), "rb") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise ValueError("Skill must be a regular file.")
            data = stream.read(256_001)
            if len(data) > 256_000:
                raise ValueError("Skill exceeds the size limit.")
            return data.decode("utf-8")
    finally:
        os.close(fd)


def _home_skill_base() -> Path:
    return Path(os.environ.get(slash_modes.HOME_SKILL_ENV) or Path.home() / slash_modes.HOME_SKILL_DIR)


def discover_workspace_skills(
    workspace_path: str = "",
    *,
    include_home_hermes: bool = True,
    extra_roots: Optional[Sequence[Tuple[str, Path]]] = None,
) -> List[Dict[str, Any]]:
    """Discover local skills from `.agents/skills`, `.claude/skills`, `.codex/skills`, and `~/.hermes/skills`."""
    roots: List[Tuple[str, Path]] = []
    if workspace_path:
        ws = Path(workspace_path).expanduser()
        if ws.is_dir():
            for origin, rel_parts in slash_modes.WORKSPACE_SKILL_ROOTS:
                roots.append((origin, ws.joinpath(*rel_parts)))
    if include_home_hermes:
        roots.append((slash_modes.HOME_SKILL_ORIGIN, _home_skill_base().expanduser().joinpath(*slash_modes.HOME_SKILL_ROOT)))
    if extra_roots:
        roots.extend(extra_roots)

    found: List[Dict[str, Any]] = []
    seen_paths: set[str] = set()
    for origin, root_dir in roots:
        try:
            if not root_dir.is_dir() or root_dir.is_symlink():
                continue
            resolved_root = root_dir.resolve()
            for entry in sorted(root_dir.iterdir()):
                if entry.name.startswith(".") or entry.is_symlink():
                    continue
                skill_md = entry / "SKILL.md" if entry.is_dir() else (entry if entry.name == "SKILL.md" else None)
                if skill_md is None or not skill_md.is_file() or skill_md.is_symlink():
                    continue
                rp = str(skill_md.resolve())
                if resolved_root not in Path(rp).parents or rp in seen_paths:
                    continue
                seen_paths.add(rp)
                sname, sdesc = _parse_skill_frontmatter(skill_md)
                clean_cmd = re.sub(r"[^a-z0-9_-]+", "-", sname.strip().lower()).strip("-")[:48]
                if not clean_cmd:
                    continue
                found.append(
                    {
                        "name": clean_cmd,
                        "display_name": sname,
                        "description": sdesc or f"Workspace skill `{sname}`",
                        "origin": origin,
                        "path": rp,
                        "execution_kind": "prompt_template",
                    }
                )
                if len(found) >= 80:
                    return found
        except OSError:
            logger.debug("could not scan a workspace skills directory; skipping it", exc_info=True)
            continue
    return found
