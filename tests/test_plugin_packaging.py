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
