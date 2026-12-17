"""Behavioral tests for the fail-closed host installer (scripts/concile_install.py)."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("concile_install", ROOT / "scripts" / "concile_install.py")
inst = importlib.util.module_from_spec(_spec)
assert _spec.loader is not None
sys.modules["concile_install"] = inst
_spec.loader.exec_module(inst)


def _opts(tmp_path: Path, hosts, **kw):
    return inst.Options(hosts=list(hosts), home=tmp_path, data_dir=tmp_path / ".concile", **kw)


def test_parse_args_defaults_to_all_hosts_and_selects_individual_hosts(monkeypatch):
    monkeypatch.setattr(sys, "platform", "darwin")
    assert inst.parse_args([]).hosts == ["antigravity", "codex", "claude", "hermes"]
    assert inst.parse_args(["--no-build"]).hosts == ["antigravity", "codex", "claude", "hermes"]
    assert inst.parse_args(["--claude", "--no-build"]).hosts == ["claude"]
    assert inst.parse_args(["--chatgpt"]).hosts == ["codex"]
    monkeypatch.setattr(sys, "platform", "linux")
    assert "claude" not in inst.parse_args([]).hosts
    assert inst.parse_args(["--claude"]).hosts == ["claude"]


def test_malformed_claude_config_is_never_overwritten(tmp_path):
    cfg = tmp_path / "Library" / "Application Support" / "Claude" / "claude_desktop_config.json"
    cfg.parent.mkdir(parents=True)
    broken = '{"mcpServers": {"other": {"command": "x"}},}'
    cfg.write_text(broken)
    with pytest.raises(inst.InstallError):
        inst.install_claude(_opts(tmp_path, ["claude"]))
    assert cfg.read_text() == broken


def test_claude_merge_preserves_other_servers_and_backs_up(tmp_path):
    cfg = tmp_path / "Library" / "Application Support" / "Claude" / "claude_desktop_config.json"
    cfg.parent.mkdir(parents=True)
    cfg.write_text(json.dumps({"mcpServers": {"other": {"command": "x"}}, "theme": "dark"}))
    inst.install_claude(_opts(tmp_path, ["claude"]))
    data = json.loads(cfg.read_text())
    assert data["theme"] == "dark" and "other" in data["mcpServers"] and "concile" in data["mcpServers"]
    assert list(cfg.parent.glob("claude_desktop_config.json.bak-*"))


@pytest.mark.parametrize(
    "existing",
    [
        "",
        "model = \"o5\"\n",
        "model = \"o5\"\n\n[mcp_servers.concile]\ncommand = \"old\"\nargs = []\n\n[profiles.fast]\nx = 1\n",
        "model = \"o5\"\r\n[mcp_servers.\"concile\"]  # managed\r\ncommand = \"old\"\r\n",
    ],
)
def test_codex_toml_upsert_is_idempotent_and_keeps_other_tables(existing):
    block = ["[mcp_servers.concile]", 'command = "/usr/bin/python3"', 'args = ["/a b/concile_server.py"]']
    once = inst.upsert_codex_toml(existing, block)
    twice = inst.upsert_codex_toml(once, block)
    assert once == twice
    assert once.count("mcp_servers") == 1
    assert '"old"' not in once
    if "profiles.fast" in existing:
        assert "[profiles.fast]" in once and "x = 1" in once


def test_hermes_enable_is_exact_and_refuses_unknown_shapes():
    raw = "plugins:\n  enabled:\n    - concile-foo\nother: 1\n"
    out = inst.enable_hermes_plugin(raw)
    assert out is not None and "    - concile\n" in out and "- concile-foo" in out
    assert inst.enable_hermes_plugin(out) == out
    assert inst.enable_hermes_plugin("plugins: {enabled: [a]}\n") is None


def test_antigravity_plugin_is_staged_relocatably(tmp_path):
    dest = Path(inst.install_antigravity(_opts(tmp_path, ["antigravity"])))
    cfg = json.loads((dest / "mcp_config.json").read_text())
    args = cfg["mcpServers"]["concile"]["args"]
    assert args[0] == "${PLUGIN_ROOT}/runtime/concile_server.py"
    assert (dest / "runtime").is_symlink() and (dest / "runtime" / "concile_server.py").is_file()
    assert (dest / "skills" / "concile" / "SKILL.md").is_file()
    assert (dest / "assets" / "logo.svg").is_file()
    manifest = json.loads((dest / "plugin.json").read_text())
    assert manifest["logo"] == "assets/logo.svg"
    assert manifest["version"] == inst.package_version()  # injected from concile/__init__.py
    # Re-running is idempotent and the copy mode produces a self-contained runtime.
    inst.install_antigravity(_opts(tmp_path, ["antigravity"], copy_runtime=True))
    assert not (dest / "runtime").is_symlink()
    assert (dest / "runtime" / "concile" / "__init__.py").is_file()
    assert (dest / "runtime" / "ui" / "dist" / "concile.html").is_file()
    inst.install_antigravity(_opts(tmp_path, ["antigravity"], uninstall=True))
    assert not dest.exists()


def test_atomic_write_dry_run_writes_nothing(tmp_path):
    target = tmp_path / "x.json"
    assert inst.atomic_write(target, "{}", dry_run=True) is True
    assert not target.exists()


def test_staged_manifests_take_the_version_from_the_single_source(tmp_path, monkeypatch):
    """The installer injects `concile/__init__.py::__version__`; a drifted committed manifest is not copied."""
    import concile

    assert inst.package_version() == concile.__version__
    src = tmp_path / "plugin.json"
    src.write_text(json.dumps({"name": "concile", "version": "0.0.1"}))
    assert json.loads(inst.versioned_manifest(src)) == {"name": "concile", "version": concile.__version__}
    dest = tmp_path / ".codex" / "plugins" / "concile" / ".codex-plugin" / "plugin.json"
    inst.install_codex(_opts(tmp_path, ["codex"]))
    manifest = json.loads(dest.read_text())
    assert manifest["version"] == concile.__version__
    assert (dest.parent.parent / manifest["interface"]["logo"]).read_bytes() == (inst.REPO_ROOT / "concile/logo.svg").read_bytes()
