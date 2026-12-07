"""Private lean `GEMINI_HOME` profile and version/model helpers for Antigravity (`agy`).

Follows the `t3code` isolation pattern using pure Python 3.9+ standard library:
- Creates a private `GEMINI_HOME` directory with an empty `config/mcp_config.json` and empty
  `config/plugins/` (no `hooks.json`). `agy acp` is launched with `--gemini-dir <profile>` and then boots
  none of the user's MCP servers (e.g. `rea`, `playwright`, `peekaboo`, recursive `concile`) in `lean` mode.
  The stream-json transport only gets `GEMINI_HOME`, which agy <= 1.5.25 ignores in print/stream-json mode
  (it has no `--gemini-dir` there): such a process starts the user's configured MCP servers (live
  verification 6.1). There the session deny rule `mcp(*)` keeps every MCP tool call from running and
  `CONCILE_CHILD_SEAT=1` turns a recursive Concile server into a passive stub; `agy acp` is the transport
  for lean isolation.
- Symlinks ONLY user skills/rules (`skills`, `AGENTS.md`, `GEMINI.md`, `config/skills.json`)
  and `antigravity-cli` (so existing conversations resume seamlessly with zero lost history).
- Preserves native OS Keyring OAuth (never forces `SSH_CONNECTION`), avoiding re-login.
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Dict, Optional, Tuple

from concile.log import get_logger

logger = get_logger(__name__)

_AGY_SEMVER_RE = re.compile(r"^(?:v|agy_acp_server_)?(\d+)\.(\d+)\.(\d+)")
_AGY_EFFORT_SUFFIX_RE = re.compile(r"^(.*?)-(low|medium|high|xhigh|max)$", re.IGNORECASE)

AGY_PROMPT_STEERING_MIN_VERSION: Tuple[int, int, int] = (1, 5, 0)

_LEAN_LINK_RELS: Tuple[str, ...] = (
    "skills",
    "AGENTS.md",
    "GEMINI.md",
    "config/skills.json",
    "antigravity-cli",
)


def parse_agy_semver(version: Optional[str]) -> Optional[Tuple[int, int, int]]:
    """Parse an `agy` / `agy acp` version string into `(major, minor, patch)`."""
    raw = str(version or "").strip()
    m = _AGY_SEMVER_RE.match(raw)
    if not m:
        return None
    return int(m.group(1)), int(m.group(2)), int(m.group(3))


def agy_version_supports_prompt_steering(agent_info: Optional[Dict[str, object]]) -> bool:
    """Return True when `agentInfo` identifies Antigravity ACP >= 1.5.0 (native `steersWithPrompt`)."""
    if not isinstance(agent_info, dict):
        return False
    name = str(agent_info.get("name") or "").strip().lower()
    if "antigravity" not in name:
        return False
    parsed = parse_agy_semver(str(agent_info.get("version") or ""))
    return parsed is not None and parsed >= AGY_PROMPT_STEERING_MIN_VERSION


def split_agy_model_effort(
    model: Optional[str],
    effort: Optional[str] = None,
) -> Tuple[str, str]:
    """Split legacy effort-suffixed AGY model IDs (`gemini-4-neon-xhigh`) into `(base_model, effort)`."""
    clean_model = str(model or "").strip()
    clean_effort = str(effort or "").strip().lower()
    if clean_effort == "max":
        clean_effort = "xhigh"
    if not clean_model:
        return "", clean_effort
    m = _AGY_EFFORT_SUFFIX_RE.match(clean_model)
    if m and m.group(1):
        base = m.group(1)
        inferred = m.group(2).lower()
        if inferred == "max":
            inferred = "xhigh"
        return base, (clean_effort or inferred)
    return clean_model, clean_effort


def _refresh_symlink(link: Path, target: Path) -> None:
    """Maintain `link -> target` safely without ever deleting real non-empty user data."""
    if not target.exists():
        if link.is_symlink():
            try:
                link.unlink()
            except OSError:
                logger.debug("could not remove a stale AGY profile symlink", exc_info=True)
        return
    try:
        if link.is_symlink():
            try:
                if link.resolve() == target.resolve():
                    return
            except OSError:
                logger.debug("could not resolve an AGY profile symlink", exc_info=True)
            link.unlink()
        elif link.exists():
            # Never remove a real populated file/dir; only replace an empty placeholder dir.
            if link.is_dir():
                try:
                    link.rmdir()
                except OSError:
                    logger.debug("could not remove an empty AGY profile directory", exc_info=True)
                    return
            else:
                return
        link.parent.mkdir(parents=True, exist_ok=True)
        link.symlink_to(target)
    except OSError:
        logger.debug("could not refresh an AGY profile symlink", exc_info=True)


def prepare_agy_lean_gemini_dir(
    data_dir: Optional[Path] = None,
    *,
    real_gemini_dir: Optional[Path] = None,
    link_cli_sessions: bool = True,
) -> Tuple[Path, Dict[str, str]]:
    """Create/refresh the lean `GEMINI_HOME` profile (no MCP servers) for child `agy` processes.

    Returns `(lean_dir, env_overrides)` where `env_overrides` sets `GEMINI_HOME` and disables
    CLI auto-updates while preserving native OS Keyring OAuth. Only `agy acp --gemini-dir <lean_dir>` honors
    the profile; agy <= 1.5.25 ignores `GEMINI_HOME` in stream-json mode (see the module docstring).
    """
    override = (os.environ.get("CONCILE_AGY_LEAN_HOME") or "").strip()
    if override:
        lean_dir = Path(override).expanduser()
    elif data_dir is not None:
        lean_dir = Path(data_dir).expanduser() / "agy-lean-gemini"
    else:
        raw_data = (os.environ.get("CONCILE_DATA_DIR") or "").strip()
        base = Path(raw_data).expanduser() if raw_data else (Path.home() / ".concile")
        lean_dir = base / "agy-lean-gemini"

    cfg_dir = lean_dir / "config"
    plugins_dir = cfg_dir / "plugins"
    for d in (lean_dir, cfg_dir, plugins_dir):
        d.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(d, 0o700)
        except OSError:
            logger.debug("could not tighten the AGY lean profile directory permissions", exc_info=True)

    mcp_cfg = cfg_dir / "mcp_config.json"
    if not mcp_cfg.is_file() or mcp_cfg.read_text(encoding="utf-8", errors="replace").strip() != '{"mcpServers":{}}':
        mcp_cfg.write_text('{"mcpServers":{}}\n', encoding="utf-8")

    # Never inherit hooks.json in lean child profiles.
    hooks_cfg = cfg_dir / "hooks.json"
    if hooks_cfg.is_symlink():
        try:
            hooks_cfg.unlink()
        except OSError:
            logger.debug("could not remove the AGY hooks config", exc_info=True)

    src_gemini = Path(real_gemini_dir).expanduser() if real_gemini_dir is not None else (Path.home() / ".gemini")
    if src_gemini.is_dir():
        for rel in _LEAN_LINK_RELS:
            if rel == "antigravity-cli" and not link_cli_sessions:
                continue
            _refresh_symlink(lean_dir / rel, src_gemini / rel)

    env_overrides: Dict[str, str] = {
        "GEMINI_HOME": str(lean_dir),
        "AGY_CLI_DISABLE_AUTO_UPDATE": "true",
    }
    return lean_dir, env_overrides
