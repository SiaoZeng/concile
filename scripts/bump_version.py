#!/usr/bin/env python3
"""Bump the Concile release version everywhere from one command.

Usage: ``python3 scripts/bump_version.py 1.2.0`` (then run ``npm --prefix ui run build``).

The single source of truth is ``concile/__init__.py::__version__``; this script rewrites the
manifests that cannot import it (host plugin manifests, UI package files).
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
_SEMVER = re.compile(r"\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?")


def _rewrite(path: Path, pattern: str, repl: str) -> None:
    text = path.read_text(encoding="utf-8")
    new, count = re.subn(pattern, repl, text, count=1, flags=re.M)
    if count != 1:
        raise SystemExit(f"version pattern not found in {path.relative_to(ROOT)}")
    path.write_text(new, encoding="utf-8")


def _rewrite_json(path: Path, version: str, *, lockfile: bool = False) -> None:
    data = json.loads(path.read_text(encoding="utf-8"))
    data["version"] = version
    if lockfile:
        data["packages"][""]["version"] = version
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def main(argv: list) -> int:
    if len(argv) != 2 or not _SEMVER.fullmatch(argv[1]):
        sys.stderr.write("usage: bump_version.py <MAJOR.MINOR.PATCH>\n")
        return 2
    version = argv[1]
    _rewrite(ROOT / "concile" / "__init__.py", r'^__version__\s*=\s*"[^"]+"', f'__version__ = "{version}"')
    _rewrite(ROOT / "plugins" / "hermes" / "plugin.yaml", r"^version:\s*\S+", f"version: {version}")
    for rel in ("plugins/antigravity/plugin.json", "plugins/codex/.codex-plugin/plugin.json", "ui/package.json"):
        _rewrite_json(ROOT / rel, version)
    _rewrite_json(ROOT / "ui" / "package-lock.json", version, lockfile=True)
    print(f"Concile version set to {version}. Rebuild the UI bundle: npm --prefix ui run build")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
