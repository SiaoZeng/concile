"""Release version must be single-sourced from ``concile/__init__.py``.

Every manifest that carries a version (host plugins, UI package) has to match, and the
runtime surfaces (MCP ``serverInfo``, ACP/Codex ``clientInfo``, UI bundle) derive it.
Use ``scripts/bump_version.py <new>`` to change the version everywhere at once.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import concile
from concile import http_transport
from concile.providers.acp import adapter as acp_adapter

ROOT = Path(__file__).resolve().parents[1]
VERSION = concile.__version__


def test_version_is_semver() -> None:
    assert re.fullmatch(r"\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?", VERSION)


def test_runtime_surfaces_derive_the_package_version() -> None:
    assert http_transport.SERVER_VERSION == VERSION
    assert acp_adapter.ACP_CLIENT_INFO["version"] == VERSION
    codex_src = (ROOT / "concile" / "codex_adapter.py").read_text(encoding="utf-8")
    assert '"version": __version__' in codex_src


def test_json_manifests_match_package_version() -> None:
    for rel in (
        "plugins/antigravity/plugin.json",
        "plugins/codex/.codex-plugin/plugin.json",
        "ui/package.json",
    ):
        data = json.loads((ROOT / rel).read_text(encoding="utf-8"))
        assert data["version"] == VERSION, rel
    lock = json.loads((ROOT / "ui" / "package-lock.json").read_text(encoding="utf-8"))
    assert lock["version"] == VERSION
    assert lock["packages"][""]["version"] == VERSION


def test_hermes_manifest_matches_package_version() -> None:
    text = (ROOT / "plugins" / "hermes" / "plugin.yaml").read_text(encoding="utf-8")
    match = re.search(r"^version:\s*([^\s#]+)", text, re.M)
    assert match and match.group(1) == VERSION


def test_ui_bundle_embeds_package_version() -> None:
    html = (ROOT / "ui" / "dist" / "concile.html").read_text(encoding="utf-8")
    assert f'"{VERSION}"' in html
    state_src = (ROOT / "ui" / "src" / "state.ts").read_text(encoding="utf-8")
    assert "__CONCILE_VERSION__" in state_src
