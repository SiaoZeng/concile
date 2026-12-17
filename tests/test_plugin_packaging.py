"""Host plugin packaging invariants (Antigravity / Codex / Hermes manifests and bundled skill)."""

from __future__ import annotations

import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
AGY = ROOT / "plugins" / "antigravity"

_ALLOWED_PLUGIN_FIELDS = {
    "name", "displayName", "version", "description", "logo", "suggestedPrompts",
    "author", "homepage", "repository", "license", "keywords", "disabled", "$schema",
}


def test_antigravity_manifest_is_rich_and_loader_compatible():
    manifest = json.loads((AGY / "plugin.json").read_text(encoding="utf-8"))
    assert set(manifest) <= _ALLOWED_PLUGIN_FIELDS, set(manifest) - _ALLOWED_PLUGIN_FIELDS
    assert manifest["name"] == "concile"
    assert manifest["displayName"] == "Concile"
    assert len(manifest["suggestedPrompts"]) == 3 and all(p.strip() for p in manifest["suggestedPrompts"])
    logo = manifest["logo"]
    assert not logo.startswith(("/", "http")) and logo.endswith((".svg", ".png"))
    assert (AGY / logo).is_file()
    for key in ("homepage", "repository"):
        assert manifest[key].startswith("https://")


def test_antigravity_mcp_config_is_relocatable():
    cfg = json.loads((AGY / "mcp_config.json").read_text(encoding="utf-8"))
    server = cfg["mcpServers"]["concile"]
    assert server["args"][0] == "${PLUGIN_ROOT}/runtime/concile_server.py"
    raw = (AGY / "mcp_config.json").read_text(encoding="utf-8")
    assert "/Users/" not in raw and "/home/" not in raw and "/path/to" not in raw
    assert server["tools"]["concile_open"]["eager"] is True


def test_bundled_skill_has_valid_front_matter_and_is_shared_with_codex():
    skill = (AGY / "skills" / "concile" / "SKILL.md").read_text(encoding="utf-8")
    match = re.match(r"^---\nname: (?P<name>[a-z0-9-]+)\ndescription: (?P<desc>.+?)\n---\n", skill, re.S)
    assert match and match.group("name") == "concile"
    assert "concile_open" in skill and len(match.group("desc")) > 80
    codex_skill = (ROOT / "plugins" / "codex" / "skills" / "concile" / "SKILL.md").read_text(encoding="utf-8")
    assert codex_skill == skill, "plugins/codex/skills/concile/SKILL.md must mirror the Antigravity skill"


def test_logo_svg_is_self_contained():
    svg = (AGY / "assets" / "logo.svg").read_text(encoding="utf-8")
    assert svg.lstrip().startswith("<svg") and "viewBox" in svg
    assert "http://" not in svg.replace("http://www.w3.org/2000/svg", "") and "https://" not in svg


def test_concile_mark_matches_plugins_app_and_mcp():
    import base64

    from concile.mcp_protocol import TOOLS, UI_RESOURCE, initialize_result

    logo = (ROOT / "concile/logo.svg").read_bytes()
    assert b'#c54d6b' in logo and b'#e4bc72' in logo
    assert (AGY / "assets/logo.svg").read_bytes() == logo
    codex = ROOT / "plugins/codex"
    interface = json.loads((codex / ".codex-plugin/plugin.json").read_text(encoding="utf-8"))["interface"]
    for key in ("logo", "composerIcon"):
        assert (codex / interface[key]).read_bytes() == logo
    uri = "data:image/svg+xml;base64," + base64.b64encode(logo).decode("ascii")
    opener = next(tool for tool in TOOLS if tool["name"] == "concile_open")
    for surface in (initialize_result({})["serverInfo"], opener, UI_RESOURCE):
        assert surface["icons"][0]["src"] == uri
    assert uri in (ROOT / "ui/dist/concile.html").read_text(encoding="utf-8")
