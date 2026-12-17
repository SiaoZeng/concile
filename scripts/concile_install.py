#!/usr/bin/env python3
"""Concile host installer (stdlib only).

Registers the Concile MCP App with Google Antigravity, ChatGPT/Codex Desktop, Claude Desktop and
Hermes. Design rules:

* **Fail closed:** a malformed host config is never overwritten; that host is skipped with an error.
* **Atomic + reversible:** every config write goes through a temp file + ``os.replace`` and the
  previous file is backed up as ``<name>.bak-<timestamp>``.
* **Relocatable Antigravity plugin:** the committed ``plugins/antigravity/mcp_config.json`` only
  references ``${PLUGIN_ROOT}/runtime/concile_server.py``; the installer stages ``runtime`` as a
  symlink to this checkout (default) or as a copy (``--copy-runtime``).

Usage: ``python3 scripts/concile_install.py [--antigravity] [--codex] [--claude] [--hermes] [--all]
[--dry-run] [--copy-runtime] [--uninstall]`` (no host flag = all hosts).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sqlite3
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Sequence

REPO_ROOT = Path(__file__).resolve().parents[1]
HOSTS = ("antigravity", "codex", "claude", "hermes")
_RUNTIME_ITEMS = ("concile", "concile_server.py", "ui/dist/concile.html", "LICENSE")


class InstallError(RuntimeError):
    """A host could not be configured safely (nothing was written for it)."""


def package_version() -> str:
    """The release version from its single source, `concile/__init__.py` (see `scripts/bump_version.py`)."""
    match = re.search(r'^__version__\s*=\s*"([^"]+)"', (REPO_ROOT / "concile" / "__init__.py").read_text(encoding="utf-8"),
                      flags=re.M)
    if not match:
        raise InstallError("concile/__init__.py has no __version__")
    return match.group(1)


def versioned_manifest(path: Path) -> str:
    """A plugin manifest as staged: its `version` is injected from `package_version()`, never copied."""
    data = json.loads(path.read_text(encoding="utf-8"))
    data["version"] = package_version()
    return json.dumps(data, indent=2, ensure_ascii=False) + "\n"


@dataclass
class Options:
    hosts: List[str]
    dry_run: bool = False
    copy_runtime: bool = False
    uninstall: bool = False
    python: str = "/usr/bin/python3"
    home: Path = field(default_factory=Path.home)
    data_dir: Optional[Path] = None

    @property
    def shared_data_dir(self) -> Path:
        return self.data_dir or Path(os.environ.get("CONCILE_DATA_DIR") or (self.home / ".concile"))


def parse_args(argv: Sequence[str]) -> Options:
    parser = argparse.ArgumentParser(description="Install Concile into desktop AI hosts.")
    for host in HOSTS:
        parser.add_argument(f"--{host}", action="store_true", help=f"Configure {host}")
    parser.add_argument("--chatgpt", dest="codex_alias", action="store_true", help="Alias for --codex")
    parser.add_argument("--all", action="store_true", help="Configure every host (default)")
    parser.add_argument("--dry-run", action="store_true", help="Print what would change without writing")
    parser.add_argument("--copy-runtime", action="store_true", help="Copy the runtime into the Antigravity plugin instead of symlinking")
    parser.add_argument("--uninstall", action="store_true", help="Remove the staged Antigravity plugin directory")
    parser.add_argument("--no-build", action="store_true", help="Accepted for install.sh compatibility (build happens there)")
    ns = parser.parse_args(list(argv))
    selected = [h for h in HOSTS if getattr(ns, h) or (h == "codex" and ns.codex_alias)]
    if ns.all or not selected:
        selected = list(HOSTS)
        if sys.platform != "darwin" and not ns.claude:
            selected.remove("claude")  # Claude Desktop config path is macOS-only
    python = os.environ.get("CONCILE_PYTHON") or "/usr/bin/python3"
    return Options(hosts=selected, dry_run=ns.dry_run, copy_runtime=ns.copy_runtime, uninstall=ns.uninstall, python=python)


# --------------------------------------------------------------------------- file helpers
def atomic_write(path: Path, text: str, *, backup: bool = True, dry_run: bool = False) -> bool:
    """Write ``text`` atomically; back up a differing previous file. Returns True if changed."""
    old = path.read_text(encoding="utf-8") if path.is_file() else None
    if old == text:
        return False
    if dry_run:
        print(f"    would write {path}")
        return True
    path.parent.mkdir(parents=True, exist_ok=True)
    if backup and old is not None:
        shutil.copy2(path, path.with_name(f"{path.name}.bak-{time.strftime('%Y%m%d-%H%M%S')}"))
    mode = (path.stat().st_mode & 0o777) if path.exists() else 0o600
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise
    return True


def _server_args(opts: Options) -> List[str]:
    return [str(REPO_ROOT / "concile_server.py"), "--data-dir", str(opts.shared_data_dir)]


# --------------------------------------------------------------------------- shared DB
def prepare_data_dir(opts: Options) -> None:
    data_dir = opts.shared_data_dir
    if opts.dry_run:
        print(f"    would ensure {data_dir} (0700)")
        return
    (data_dir / "run").mkdir(parents=True, exist_ok=True)
    os.chmod(data_dir, 0o700)
    os.chmod(data_dir / "run", 0o700)
    old_db = opts.home / ".gemini" / "antigravity" / "plugin_data" / "concile" / "concile.db"
    new_db = data_dir / "concile.db"
    if not new_db.exists() and old_db.is_file():
        src, dst = sqlite3.connect(str(old_db)), sqlite3.connect(str(new_db))
        try:
            with dst:
                src.backup(dst)
        finally:
            dst.close()
            src.close()
        os.chmod(new_db, 0o600)
        print(f"    migrated legacy Antigravity DB -> {new_db}")


# --------------------------------------------------------------------------- Antigravity
def install_antigravity(opts: Options) -> str:
    src = REPO_ROOT / "plugins" / "antigravity"
    dest = opts.home / ".gemini" / "config" / "plugins" / "concile"
    if opts.uninstall:
        if dest.is_symlink() or dest.is_file():
            dest.unlink()
        elif dest.is_dir() and not opts.dry_run:
            shutil.rmtree(dest)
        return f"removed {dest}"
    if dest.is_symlink():
        raise InstallError(f"{dest} is a symlink; remove it or point it elsewhere first")
    cfg = json.loads((src / "mcp_config.json").read_text(encoding="utf-8"))
    args = cfg["mcpServers"]["concile"]["args"]
    if any(str(a).startswith("/") for a in args):
        raise InstallError("plugins/antigravity/mcp_config.json must not contain absolute paths")
    if opts.python != "/usr/bin/python3":
        cfg["mcpServers"]["concile"]["command"] = opts.python
    if opts.dry_run:
        print(f"    would stage {src} -> {dest} (runtime: {'copy' if opts.copy_runtime else 'symlink'})")
        return str(dest)
    dest.mkdir(parents=True, exist_ok=True)
    atomic_write(dest / "plugin.json", versioned_manifest(src / "plugin.json"), backup=False)
    atomic_write(dest / "README.md", (src / "README.md").read_text(encoding="utf-8"), backup=False)
    atomic_write(dest / "mcp_config.json", json.dumps(cfg, indent=2) + "\n")
    for sub in ("assets", "skills"):
        target = dest / sub
        if target.exists() or target.is_symlink():
            shutil.rmtree(target) if target.is_dir() and not target.is_symlink() else target.unlink()
        shutil.copytree(src / sub, target)
    runtime = dest / "runtime"
    if runtime.is_symlink() or runtime.is_file():
        runtime.unlink()
    elif runtime.is_dir():
        shutil.rmtree(runtime)
    if opts.copy_runtime:
        runtime.mkdir()
        for item in _RUNTIME_ITEMS:
            s, d = REPO_ROOT / item, runtime / item
            d.parent.mkdir(parents=True, exist_ok=True)
            if s.is_dir():
                shutil.copytree(s, d, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
            elif s.is_file():
                shutil.copy2(s, d)
    else:
        runtime.symlink_to(REPO_ROOT, target_is_directory=True)
    return str(dest)


# --------------------------------------------------------------------------- Codex
_TOML_HEADER = re.compile(r'^\s*\[\s*mcp_servers\s*\.\s*(?:"concile"|\'concile\'|concile)\s*\]\s*(?:#.*)?$')
_TOML_ANY_HEADER = re.compile(r"^\s*\[")


def upsert_codex_toml(raw: str, block_lines: List[str]) -> str:
    """Replace (or append) the `[mcp_servers.concile]` table, tolerant of CRLF, quotes, comments."""
    newline = "\r\n" if "\r\n" in raw else "\n"
    lines = raw.splitlines()
    start = next((i for i, ln in enumerate(lines) if _TOML_HEADER.match(ln)), None)
    if start is None:
        body = raw.rstrip("\r\n")
        return (body + newline + newline if body else "") + newline.join(block_lines) + newline
    end = next((j for j in range(start + 1, len(lines)) if _TOML_ANY_HEADER.match(lines[j])), len(lines))
    out = lines[:start] + block_lines + ([""] if end < len(lines) else []) + lines[end:]
    return newline.join(out) + newline


def install_codex(opts: Options) -> str:
    dest = opts.home / ".codex" / "plugins" / "concile"
    src = REPO_ROOT / "plugins" / "codex"
    mcp_cfg = {"mcpServers": {"concile": {
        "command": opts.python, "args": _server_args(opts), "startup_timeout_sec": 15, "tool_timeout_sec": 3600,
    }}}
    if not opts.dry_run:
        (dest / ".codex-plugin").mkdir(parents=True, exist_ok=True)
    atomic_write(dest / "assets" / "logo.svg", (src / "assets" / "logo.svg").read_text(encoding="utf-8"),
                 backup=False, dry_run=opts.dry_run)
    atomic_write(dest / ".codex-plugin" / "plugin.json", versioned_manifest(src / ".codex-plugin" / "plugin.json"),
                 backup=False, dry_run=opts.dry_run)
    atomic_write(dest / "skills" / "concile" / "SKILL.md",
                 (REPO_ROOT / "plugins" / "antigravity" / "skills" / "concile" / "SKILL.md").read_text(encoding="utf-8"),
                 backup=False, dry_run=opts.dry_run)
    atomic_write(dest / ".mcp.json", json.dumps(mcp_cfg, indent=2) + "\n", backup=False, dry_run=opts.dry_run)
    toml_path = opts.home / ".codex" / "config.toml"
    block = [
        "[mcp_servers.concile]",
        f"command = {json.dumps(opts.python)}",
        "args = [" + ", ".join(json.dumps(a) for a in _server_args(opts)) + "]",
        "startup_timeout_sec = 15",
        "tool_timeout_sec = 3600",
    ]
    raw = toml_path.read_text(encoding="utf-8") if toml_path.is_file() else ""
    atomic_write(toml_path, upsert_codex_toml(raw, block), dry_run=opts.dry_run)
    return f"{dest} (+ {toml_path} [mcp_servers.concile])"


# --------------------------------------------------------------------------- Claude Desktop
def merge_claude_config(raw: str, server: Dict[str, object]) -> str:
    try:
        data = json.loads(raw) if raw.strip() else {}
    except json.JSONDecodeError as exc:
        raise InstallError(f"claude_desktop_config.json is not valid JSON ({exc}); left untouched") from exc
    if not isinstance(data, dict):
        raise InstallError("claude_desktop_config.json must contain a JSON object; left untouched")
    servers = data.setdefault("mcpServers", {})
    if not isinstance(servers, dict):
        raise InstallError("claude_desktop_config.json `mcpServers` is not an object; left untouched")
    servers["concile"] = server
    return json.dumps(data, indent=2, ensure_ascii=False) + "\n"


def install_claude(opts: Options) -> str:
    cfg = opts.home / "Library" / "Application Support" / "Claude" / "claude_desktop_config.json"
    raw = cfg.read_text(encoding="utf-8") if cfg.is_file() else ""
    text = merge_claude_config(raw, {"command": opts.python, "args": _server_args(opts)})
    atomic_write(cfg, text, dry_run=opts.dry_run)
    return str(cfg)


# --------------------------------------------------------------------------- Hermes
def enable_hermes_plugin(raw: str) -> Optional[str]:
    """Add `- concile` to `plugins.enabled` (block list). Returns None when it cannot edit safely."""
    lines = raw.splitlines()
    try:
        p_idx = next(i for i, ln in enumerate(lines) if re.match(r"^plugins:\s*(#.*)?$", ln))
    except StopIteration:
        return None
    e_idx = None
    for j in range(p_idx + 1, len(lines)):
        if lines[j] and not lines[j][0].isspace():
            break
        if re.match(r"^\s+enabled:\s*(#.*)?$", lines[j]):
            e_idx = j
            break
    if e_idx is None:
        return None
    indent = len(lines[e_idx]) - len(lines[e_idx].lstrip()) + 2
    k = e_idx + 1
    while k < len(lines) and re.match(r"^\s+-\s", lines[k]):
        if lines[k].strip() == "- concile":
            return raw
        k += 1
    lines.insert(e_idx + 1, " " * indent + "- concile")
    return "\n".join(lines) + ("\n" if raw.endswith("\n") else "")


def install_hermes(opts: Options) -> str:
    dest = opts.home / ".hermes" / "plugins" / "concile"
    src = REPO_ROOT / "plugins" / "hermes"
    atomic_write(dest / "plugin.yaml", (src / "plugin.yaml").read_text(encoding="utf-8"), backup=False, dry_run=opts.dry_run)
    code = (src / "__init__.py").read_text(encoding="utf-8")
    code = code.replace("__CONCILE_REPO_DIR__", json.dumps(str(REPO_ROOT))[1:-1], 1)
    atomic_write(dest / "__init__.py", code, backup=False, dry_run=opts.dry_run)
    cfg = opts.home / ".hermes" / "config.yaml"
    note = ""
    if cfg.is_file():
        updated = enable_hermes_plugin(cfg.read_text(encoding="utf-8"))
        if updated is None:
            note = " (could not edit ~/.hermes/config.yaml safely: add `- concile` under plugins.enabled manually)"
        else:
            atomic_write(cfg, updated, dry_run=opts.dry_run)
    return f"{dest}{note}"


_INSTALLERS = {
    "antigravity": install_antigravity,
    "codex": install_codex,
    "claude": install_claude,
    "hermes": install_hermes,
}


def main(argv: Sequence[str]) -> int:
    opts = parse_args(argv)
    failures = 0
    if not opts.uninstall:
        print(f"==> Shared data directory: {opts.shared_data_dir}")
        prepare_data_dir(opts)
    for host in opts.hosts:
        if opts.uninstall and host != "antigravity":
            continue
        try:
            where = _INSTALLERS[host](opts)
            print(f"[OK] {host}: {where}")
        except InstallError as exc:
            failures += 1
            print(f"[SKIPPED] {host}: {exc}", file=sys.stderr)
    if not opts.uninstall and not opts.dry_run:
        print("==> Done. A running Concile worker is replaced automatically once idle (or run "
              "`concile_server.py --shutdown`).")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
