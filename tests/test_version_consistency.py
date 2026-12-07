"""Release version must be single-sourced from ``concile/__init__.py``.

Every file that carries a copy (``scripts/bump_version.py`` ``COPIES``: host plugins, UI package, README
badges) has to match, and the runtime surfaces (MCP ``serverInfo``, ACP/Codex ``clientInfo``, the UI bundle via
``ui/build.mjs``, the installer's staged manifests) derive it. Use ``scripts/bump_version.py <new>`` to change
the version everywhere at once.
"""

from __future__ import annotations

import importlib.util
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

import concile
from concile import http_transport
from concile.providers.acp import adapter as acp_adapter

ROOT = Path(__file__).resolve().parents[1]
VERSION = concile.__version__
_spec = importlib.util.spec_from_file_location("concile_bump_version", ROOT / "scripts" / "bump_version.py")
bump = importlib.util.module_from_spec(_spec)
assert _spec.loader is not None
_spec.loader.exec_module(bump)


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
    # The sidebar shows the injected value (no literal version anywhere in ui/src).
    assert "t('sidebar.version', { version: CONCILE_VERSION })" in (ROOT / "ui" / "src" / "shell.ts").read_text()
    assert not any(VERSION in p.read_text(encoding="utf-8") for p in (ROOT / "ui" / "src").glob("*.ts"))


def test_no_copy_drifts_from_the_single_source() -> None:
    assert bump.read_version() == VERSION
    assert bump.drift() == {}, "run scripts/bump_version.py <version> (or --check) to resync"
    assert {c.path for c in bump.COPIES} >= {"plugins/hermes/plugin.yaml", "plugins/antigravity/plugin.json",
                                            "plugins/codex/.codex-plugin/plugin.json", "ui/package.json",
                                            "ui/package-lock.json", "README.md", "README.de.md", "README.zh-TW.md"}


def test_bump_version_rewrites_every_copy_and_check_reports_drift(tmp_path: Path) -> None:
    for rel in [str(bump.SOURCE)] + [c.path for c in bump.COPIES]:
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / rel, tmp_path / rel)
    bump.set_version("9.8.7-rc.1", tmp_path)
    assert bump.read_version(tmp_path) == "9.8.7-rc.1" and bump.drift(tmp_path) == {}
    assert "badge/version-9.8.7--rc.1-1A73E8" in (tmp_path / "README.md").read_text(encoding="utf-8")
    hermes = tmp_path / "plugins" / "hermes" / "plugin.yaml"
    hermes.write_text(hermes.read_text(encoding="utf-8").replace("9.8.7-rc.1", "9.8.6"), encoding="utf-8")
    assert bump.drift(tmp_path) == {"plugins/hermes/plugin.yaml": "9.8.6"}


@pytest.mark.skipif(not (ROOT / "ui" / "node_modules").is_dir(), reason="ui/node_modules not installed")
def test_ui_build_reads_the_single_source() -> None:
    proc = subprocess.run(["node", "--input-type=module", "-e",
                           "import { readConcileVersion } from './build.mjs'; console.log(readConcileVersion());"],
                          cwd=str(ROOT / "ui"), capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0 and proc.stdout.strip() == VERSION, proc.stderr
