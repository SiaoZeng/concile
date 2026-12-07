#!/usr/bin/env python3
"""Bump the Concile release version everywhere from one command, or check that nothing drifted.

Usage: ``python3 scripts/bump_version.py 1.2.0`` (then run ``npm --prefix ui run build``);
``python3 scripts/bump_version.py --check`` exits 1 if a copy differs from the source.

The single source of truth is ``concile/__init__.py::__version__``. Python code imports it, ``ui/build.mjs``
injects it into the UI bundle (``__CONCILE_VERSION__``) and ``scripts/concile_install.py`` into the plugin
manifests it stages. ``COPIES`` lists the files that cannot import it (host plugin manifests that hosts read
from the repository, the UI package files, the README badges); this script rewrites them, and
``tests/test_version_consistency.py`` fails when one drifts.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from typing import Callable, Dict, List, NamedTuple, Optional

ROOT = Path(__file__).resolve().parents[1]
_SEMVER = re.compile(r"\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?")
SOURCE = Path("concile") / "__init__.py"
_SOURCE_PATTERN = r'^__version__\s*=\s*"([^"]+)"'


class Copy(NamedTuple):
    """A file carrying the version: `read` returns it (None if absent), `write` returns the text with `version`."""

    path: str
    read: Callable[[str], Optional[str]]
    write: Callable[[str, str], str]


def _regex_copy(path: str, pattern: str) -> Copy:
    """A text copy; group 1 of `pattern` (first match) is the version."""

    def read(text: str) -> Optional[str]:
        match = re.search(pattern, text, flags=re.M)
        return match.group(1) if match else None

    def write(text: str, version: str) -> str:
        match = re.search(pattern, text, flags=re.M)
        if not match:
            raise SystemExit(f"version pattern not found in {path}")
        return text[:match.start(1)] + version + text[match.end(1):]

    return Copy(path, read, write)


def _json_copy(path: str, *, lockfile: bool = False) -> Copy:
    def read(text: str) -> Optional[str]:
        data = json.loads(text)
        versions = {data.get("version")} | ({data["packages"][""].get("version")} if lockfile else set())
        return versions.pop() if len(versions) == 1 else None

    def write(text: str, version: str) -> str:
        data = json.loads(text)
        data["version"] = version
        if lockfile:
            data["packages"][""]["version"] = version
        return json.dumps(data, indent=2, ensure_ascii=False) + "\n"

    return Copy(path, read, write)


COPIES: List[Copy] = [
    _regex_copy("plugins/hermes/plugin.yaml", r"^version:\s*(\S+)"),
    _json_copy("plugins/antigravity/plugin.json"),
    _json_copy("plugins/codex/.codex-plugin/plugin.json"),
    _json_copy("ui/package.json"),
    _json_copy("ui/package-lock.json", lockfile=True),
    # shields.io badge `badge/<label>-<version>-1A73E8`; shields.io writes a `-` inside the version as `--`.
    *(_regex_copy(readme, r"img\.shields\.io/badge/[^-/)]+-(\d+\.\d+\.\d+(?:--[0-9A-Za-z.]+)*)-1A73E8\)")
      for readme in ("README.md", "README.de.md", "README.zh-TW.md")),
]


def _for_copy(version: str, path: str) -> str:
    return version.replace("-", "--") if path.startswith("README") else version


def read_version(root: Path = ROOT) -> str:
    """The release version from its single source, `concile/__init__.py`."""
    match = re.search(_SOURCE_PATTERN, (root / SOURCE).read_text(encoding="utf-8"), flags=re.M)
    if not match:
        raise SystemExit(f"__version__ not found in {SOURCE}")
    return match.group(1)


def drift(root: Path = ROOT) -> Dict[str, Optional[str]]:
    """`{path: found}` for every copy whose version differs from `read_version` (empty: all in sync)."""
    version = read_version(root)
    out: Dict[str, Optional[str]] = {}
    for copy in COPIES:
        found = copy.read((root / copy.path).read_text(encoding="utf-8"))
        if found != _for_copy(version, copy.path):
            out[copy.path] = found
    return out


def set_version(version: str, root: Path = ROOT) -> None:
    """Write `version` to the source and every copy."""
    source = root / SOURCE
    text = source.read_text(encoding="utf-8")
    new, count = re.subn(_SOURCE_PATTERN, f'__version__ = "{version}"', text, count=1, flags=re.M)
    if count != 1:
        raise SystemExit(f"__version__ not found in {SOURCE}")
    source.write_text(new, encoding="utf-8")
    for copy in COPIES:
        path = root / copy.path
        path.write_text(copy.write(path.read_text(encoding="utf-8"), _for_copy(version, copy.path)), encoding="utf-8")


def main(argv: List[str]) -> int:
    if argv[1:] == ["--check"]:
        drifted = drift()
        for path, found in drifted.items():
            sys.stderr.write(f"{path}: {found!r} != {read_version()!r} (run scripts/bump_version.py)\n")
        return 1 if drifted else 0
    if len(argv) != 2 or not _SEMVER.fullmatch(argv[1]):
        sys.stderr.write("usage: bump_version.py <MAJOR.MINOR.PATCH> | --check\n")
        return 2
    set_version(argv[1])
    print(f"Concile version set to {argv[1]}. Rebuild the UI bundle: npm --prefix ui run build")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
