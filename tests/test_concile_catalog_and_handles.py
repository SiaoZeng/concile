"""Regression tests for automatic model-card discovery, Hermes providers, live catalog sync, and seat handles."""

from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import concile_server  # noqa: E402
from concile.acp_adapter import AcpAdapter, AcpClient  # noqa: E402
from concile.claude_adapter import ClaudeCodeAdapter  # noqa: E402
from concile.db_schema import sanitize_seat_configs  # noqa: E402
from concile.event_log import EventLog  # noqa: E402
from concile.hermes_adapter import HermesAdapter, _parse_hermes_config  # noqa: E402
from concile.orchestrator import ConcileOrchestrator  # noqa: E402


class _CountingAdapter:
    def __init__(self, models=None):
        self.calls = []
        self.models = list(models or [{"id": "m1", "displayName": "M1", "defaultEffort": "high", "efforts": ["high"]}])

    def is_available(self):
        return True

    def list_models(self, *, force_refresh: bool = False):
        self.calls.append(force_refresh)
        return list(self.models)

    def cancel(self, _key):
        return False

    def close(self):
        pass


def test_hermes_yaml_parser_handles_colons_same_indent_lists_comments_nested_keys_and_dicts(tmp_path):
    cfg = tmp_path / "config.yaml"
    cfg.write_text(
        """
model:
  default: qwen3:32b # inline comment
  provider: ollama-lan
  fallback:
    provider: should-not-clobber
    default: should-not-clobber
providers:
  ollama-lan:
    name: Ollama LAN # trailing note
    headers:
      name: should-not-clobber-name
    models:
      qwen3:32b:
        context_length: 65536
      "deepseek/r1:free":
        context_length: 131072
  pyyaml-list:
    name: Same-Indent List
    models:
    - llama3:8b
    - # comment only
    - null
    - ~
  dict-list:
    name: List Of Dicts
    models:
      - id: anthropic.claude-3:0
        context_length: 200000
      - model: mistral:latest
        supports_vision: true
""".lstrip(),
        encoding="utf-8",
    )
    parsed = _parse_hermes_config(cfg)
    assert parsed["default_model"] == "qwen3:32b"
    assert parsed["default_provider"] == "ollama-lan"
    by_id = {p["id"]: p for p in parsed["providers"]}
    assert by_id["ollama-lan"]["name"] == "Ollama LAN"
    assert by_id["ollama-lan"]["models"] == ["qwen3:32b", "deepseek/r1:free"]
    assert by_id["pyyaml-list"]["models"] == ["llama3:8b"]
    assert by_id["dict-list"]["models"] == ["anthropic.claude-3:0", "mistral:latest"]


def test_hermes_auto_discovers_profiles_custom_providers_cache_and_mtime_refresh(tmp_path, monkeypatch):
    hermes_home = tmp_path / "hermes_home"
    hermes_home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(hermes_home))

    (hermes_home / "config.yaml").write_text(
        """
model:
  default: orcarouter/Qwen3.8-Flash-Next-Uncensored-NVFP4
  provider: remote-lan
providers:
  remote-lan:
    name: Local GPU LAN
    api: http://127.0.0.1:8012/v1
    api_key: super-secret-key-should-never-appear
    default_model: orcarouter/Qwen3.8-Flash-Next-Uncensored-NVFP4
    models:
      orcarouter/Qwen3.8-Flash-Next-Uncensored-NVFP4:
        context_length: 262144
  local-mlx:
    name: Root MLX
    models:
      - shared-model
""".lstrip(),
        encoding="utf-8",
    )

    prof_dir = hermes_home / "profiles" / "mlx-lab"
    prof_dir.mkdir(parents=True)
    (prof_dir / "config.yaml").write_text(
        """
model:
  default: /srv/models/MLX/Qwen3.8-27B-4bit
  provider: local-mlx
providers:
  local-mlx:
    name: MLX Lab
    default_model: /srv/models/MLX/Qwen3.8-27B-4bit
    models:
      /srv/models/MLX/Qwen3.8-27B-4bit:
        context_length: 131072
      shared-model:
        context_length: 65536
""".lstrip(),
        encoding="utf-8",
    )

    (hermes_home / "provider_models_cache.json").write_text(
        json.dumps(
            {
                "copilot": {"fp": "a", "at": 1, "models": ["gpt-5.4", "gpt-5.4-mini"]},
                "ollama-cloud": {"fp": "b", "at": 1, "models": ["kimi-k3.1-pro"]},
            }
        ),
        encoding="utf-8",
    )

    fake_bin = tmp_path / "hermes"
    fake_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_bin.chmod(0o755)
    adapter = HermesAdapter(hermes_bin=str(fake_bin))

    sig1 = adapter.catalog_signature()
    models1 = adapter.list_models()
    assert "super-secret-key" not in json.dumps(models1)

    # Profiles group exposes resolved default models cleanly without full path leaks.
    prof_entries = [m for m in models1 if m.get("groupKind") == "profile"]
    assert [p["profile"] for p in prof_entries] == ["default", "mlx-lab"]
    assert prof_entries[0]["id"] == ""
    assert prof_entries[0]["resolvedModel"] == "orcarouter/Qwen3.8-Flash-Next-Uncensored-NVFP4"
    assert prof_entries[1]["resolvedModel"] == "Qwen3.8-27B-4bit"
    assert "/srv/models" not in prof_entries[1]["displayName"]

    # Same provider ID in different profiles is preserved per profile (not hidden or misrouted).
    shared_entries = [m for m in models1 if m.get("hermesProvider") == "local-mlx" and m["id"] == "shared-model"]
    assert sorted(m["profile"] for m in shared_entries) == ["default", "mlx-lab"]

    # Empty profile directory also bumps catalog_signature().
    (hermes_home / "profiles" / "empty-prof").mkdir()
    sig_empty = adapter.catalog_signature()
    assert sig_empty != sig1
    assert any(m.get("profile") == "empty-prof" for m in adapter.list_models(force_refresh=False))

    # Updating provider_models_cache.json bumps signature and auto-refreshes list_models() without force_refresh.
    time.sleep(0.02)
    (hermes_home / "provider_models_cache.json").write_text(
        json.dumps({"copilot": {"fp": "a2", "at": 2, "models": ["gpt-5.4", "gpt-6.0-new"]}}),
        encoding="utf-8",
    )
    sig2 = adapter.catalog_signature()
    assert sig2 != sig_empty
    models2 = adapter.list_models(force_refresh=False)
    assert any(m.get("hermesProvider") == "copilot" and m["id"] == "gpt-6.0-new" for m in models2)


def test_hermes_run_turn_passes_provider_profile_and_safe_local_model_path(tmp_path):
    script = f"""#!{sys.executable}
import json, sys
_ = sys.stdin.read()
print(json.dumps({{"type": "result", "session_id": "h_p1", "text": json.dumps(sys.argv[1:])}}), flush=True)
"""
    fake_bin = tmp_path / "fake_hermes"
    fake_bin.write_text(script, encoding="utf-8")
    fake_bin.chmod(0o755)
    adapter = HermesAdapter(hermes_bin=str(fake_bin))

    res = adapter.run_turn(
        "hello",
        profile="mlx-lab",
        hermes_provider="local-mlx",
        model="/srv/models/MLX/Qwen3.8-27B-4bit",
        access_mode="full-access",
    )
    argv = json.loads(res["response"])
    assert argv[:2] == ["-p", "mlx-lab"]
    assert "--provider" in argv
    assert argv[argv.index("--provider") + 1] == "local-mlx"
    assert "--model=/srv/models/MLX/Qwen3.8-27B-4bit" in argv

    # Path traversal in model path is rejected fail-closed.
    with pytest.raises(ValueError):
        adapter.run_turn("hello", model="/srv/models/../etc/passwd", access_mode="full-access")


def test_claude_adapter_reads_configured_model_from_settings_and_env(tmp_path, monkeypatch):
    cfg_dir = tmp_path / "claude_cfg"
    cfg_dir.mkdir()
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(cfg_dir))
    monkeypatch.delenv("ANTHROPIC_MODEL", raising=False)

    adapter = ClaudeCodeAdapter(claude_bin="/bin/sh")
    sig0 = adapter.config_signature()
    assert [m["id"] for m in adapter.list_models()][:2] == ["opus", "sonnet"]

    (cfg_dir / "settings.json").write_text(json.dumps({"model": "claude-opus-5-preview"}), encoding="utf-8")
    sig1 = adapter.config_signature()
    assert sig1 != sig0
    assert adapter.list_models()[0]["id"] == "claude-opus-5-preview"

    monkeypatch.setenv("ANTHROPIC_MODEL", "claude-sonnet-5-env")
    sig2 = adapter.config_signature()
    assert sig2 != sig1
    assert adapter.list_models()[0]["id"] == "claude-sonnet-5-env"


def test_opencode_cli_negative_cache_strict_filter_and_acp_turn2_config_options(tmp_path, monkeypatch):
    calls_file = tmp_path / "oc_calls.txt"
    fake_oc = tmp_path / "opencode"
    fake_oc.write_text(
        f"""#!{sys.executable}
import sys
from pathlib import Path
Path({str(calls_file)!r}).open("a").write("call\\n")
if len(sys.argv) > 1 and sys.argv[1] == "models":
    print("\\x1b[?25lopencode/big-pickle\\x1b[0m")
    print("opencode/deepseek-v4.1-flash-free")
    print("./relative/bad")
    print("../traversal/bad")
    print("-flag/bad")
    print("not a valid model line")
""",
        encoding="utf-8",
    )
    fake_oc.chmod(0o755)
    monkeypatch.setenv("CONCILE_OPENCODE_BIN", str(fake_oc))

    oc = AcpAdapter("opencode")
    ms = oc.list_models(force_refresh=True)
    assert [m["id"] for m in ms] == ["opencode/big-pickle", "opencode/deepseek-v4.1-flash-free"]
    assert all(m.get("group") == "opencode" for m in ms)

    # Negative cache prevents repeated subprocess spawns when CLI fails.
    fail_oc = tmp_path / "fail_dir" / "opencode"
    fail_oc.parent.mkdir()
    fail_calls = tmp_path / "fail_calls.txt"
    fail_oc.write_text(
        f"""#!{sys.executable}
import sys
from pathlib import Path
Path({str(fail_calls)!r}).open("a").write("x\\n")
sys.exit(1)
""",
        encoding="utf-8",
    )
    fail_oc.chmod(0o755)
    monkeypatch.setenv("CONCILE_OPENCODE_BIN", str(fail_oc))
    oc_fail = AcpAdapter("opencode")
    oc_fail.list_models(force_refresh=False)
    oc_fail.list_models(force_refresh=False)
    assert len(fail_calls.read_text().splitlines()) == 1

    # ACP Turn 2 (`already_open=True`) preserves cached configOptions & uses session/set_config_option.
    seen_updates = []
    rpc_calls = []
    client = AcpClient(provider_id="hermes_acp", on_models_updated=lambda items: seen_updates.append(items))

    def _fake_request(method, params, timeout=30.0):
        rpc_calls.append((method, params))
        if method == "session/new":
            return {
                "sessionId": "acp_s1",
                "configOptions": [
                    {
                        "id": "model",
                        "category": "model",
                        "currentValue": "openai/gpt-6.2-sol",
                        "options": [
                            {"value": "openai/gpt-6.2-sol", "name": "GPT 6.2 Sol"},
                            {"value": "anthropic/claude-opus-4-6", "name": "Claude Opus 4.6"},
                        ],
                    }
                ],
            }
        if method == "session/set_config_option":
            return {
                "configOptions": [
                    {"id": "model", "category": "model", "currentValue": params["value"]},
                ]
            }
        raise AssertionError(f"Unexpected legacy RPC method on Turn 2: {method}")

    client._request = _fake_request  # type: ignore[method-assign]
    sid1, _rec1, s1 = client._open_or_resume_session(cwd=str(tmp_path), session_id=None, strict_resume=False, fork_session=False)
    client._record_discovered_models(s1)
    assert sid1 == "acp_s1"
    assert len(seen_updates) == 1
    assert client._select_model(sid1, s1, "openai/gpt-6.2-sol") == "openai/gpt-6.2-sol"
    # Turn 2 on same open session switches model via session/set_config_option (never legacy session/set_model).
    sid2, _rec2, s2 = client._open_or_resume_session(cwd=str(tmp_path), session_id=sid1, strict_resume=False, fork_session=False)
    assert sid2 == sid1
    assert client._select_model(sid2, s2, "anthropic/claude-opus-4-6") == "anthropic/claude-opus-4-6"
    # Turn 3 with same model does NOT re-call set_config_option because cached settings updated.
    sid3, _rec3, s3 = client._open_or_resume_session(cwd=str(tmp_path), session_id=sid1, strict_resume=False, fork_session=False)
    assert client._select_model(sid3, s3, "anthropic/claude-opus-4-6") == "anthropic/claude-opus-4-6"
    assert [m for m, _ in rpc_calls] == ["session/new", "session/set_config_option"]


def test_live_catalog_revision_updates_once_without_reloading_slow_clis_or_busylooping_longpoll(tmp_path, monkeypatch):
    hermes_home = tmp_path / "hermes_live"
    hermes_home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(hermes_home))
    (hermes_home / "config.yaml").write_text("model:\n  default: qwen-v1\n", encoding="utf-8")

    fake_hermes = tmp_path / "hermes"
    fake_hermes.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_hermes.chmod(0o755)

    log = EventLog(db_path=tmp_path / "concile.db")
    agy = _CountingAdapter([{"id": "gemini-4-neon", "displayName": "Gemini 4 Neon", "defaultEffort": "high", "efforts": ["high"]}])
    codex = _CountingAdapter([{"id": "gpt-6.2-sol", "displayName": "GPT-6.2-Sol", "defaultEffort": "high", "efforts": ["high"]}])
    pi = _CountingAdapter([{"id": "pi-m1", "displayName": "Pi M1", "defaultEffort": "medium", "efforts": ["medium"]}])
    opencode = _CountingAdapter([{"id": "opencode/m1", "displayName": "m1", "defaultEffort": "medium", "efforts": ["medium"]}])
    acp = _CountingAdapter([{"id": "agy_acp", "displayName": "ACP", "defaultEffort": "medium", "efforts": ["medium"]}])
    hermes_acp = _CountingAdapter([{"id": "hermes_acp", "displayName": "Hermes ACP", "defaultEffort": "medium", "efforts": ["medium"]}])
    hermes = HermesAdapter(hermes_bin=str(fake_hermes))
    claude = ClaudeCodeAdapter(claude_bin="/bin/sh")

    orch = ConcileOrchestrator(
        event_log=log,
        agy=agy,
        codex=codex,
        claude=claude,
        hermes=hermes,
        opencode=opencode,
        pi=pi,
        acp=acp,
        hermes_acp=hermes_acp,
    )
    server = concile_server.ConcileServer(orch)
    try:
        room = log.ensure_room(title="CatalogSync", workspace_path=str(tmp_path))
        cat1 = orch.get_catalog(room_id=room["room_id"])
        rev1 = cat1["catalogRevision"]
        assert rev1
        assert len(agy.calls) == 1
        assert len(codex.calls) == 1

        st1 = server._tool_app_state({"room_id": room["room_id"], "compact": True})["structured"]
        ver1 = st1["state_version"]
        assert st1["catalog_revision"] == rev1

        # Idle long-poll with known_version must wait cleanly (no busy loop) and return unchanged.
        t0 = time.monotonic()
        st_idle = server._tool_app_state(
            {"room_id": room["room_id"], "compact": True, "known_version": ver1, "wait_ms": 150}
        )["structured"]
        elapsed = time.monotonic() - t0
        assert st_idle["unchanged"] is True
        assert elapsed >= 0.12

        # Externally editing Hermes config flips catalog_revision ONCE (stable before and after get_catalog!).
        time.sleep(0.02)
        (hermes_home / "config.yaml").write_text("model:\n  default: qwen-v2\n", encoding="utf-8")
        st2 = server._tool_app_state(
            {"room_id": room["room_id"], "compact": True, "known_version": ver1, "wait_ms": 50}
        )["structured"]
        assert not st2.get("unchanged")
        rev2 = st2["catalog_revision"]
        assert rev2 != rev1

        cat2 = orch.get_catalog(room_id=room["room_id"])
        assert cat2["catalogRevision"] == rev2, "catalog_revision must not flip a second time after fast reload"
        assert any(m.get("resolvedModel") == "qwen-v2" for m in cat2["providers"]["hermes"]["models"])
        assert len(agy.calls) == 1, "Fast Hermes refresh must not re-run slow agy CLI"
        assert len(codex.calls) == 1, "Fast Hermes refresh must not re-run slow codex CLI"
    finally:
        orch.close()


def test_seat_config_sanitization_rename_migration_and_provider_change_session_reset(tmp_path):
    long_path = "/srv/" + ("m" * 180)
    cleaned = sanitize_seat_configs(
        [
            {
                "handle": "qwen3.8-flash-next",
                "provider": "hermes",
                "model": long_path,
                "profile": "mlx-lab",
                "hermes_provider": "local-mlx",
                "custom_handle": True,
                "access_mode": "full-access",
                "enabled": True,
            },
            {
                "handle": "carbon",
                "provider": "hermes_acp",
                "model": "hermes_acp",
                "hermes_provider": "should-be-dropped-on-acp",
                "access_mode": "full-access",
                "enabled": True,
            },
        ]
    )
    assert cleaned[0]["model"] == long_path
    assert cleaned[0]["hermes_provider"] == "local-mlx"
    assert cleaned[0]["custom_handle"] is True
    assert "hermes_provider" not in cleaned[1]
    assert "custom_handle" not in cleaned[1]

    log = EventLog(db_path=tmp_path / "sessions.db")
    room = log.ensure_room(
        title="ResetTest",
        workspace_path=str(tmp_path),
        seat_configs=[
            {"handle": "codex", "provider": "codex", "model": "gpt-6.2-sol", "access_mode": "full-access", "enabled": True},
            {"handle": "hermes", "provider": "hermes", "model": "", "profile": "default", "access_mode": "full-access", "enabled": True},
        ],
    )
    rid = room["room_id"]
    log.upsert_seat_session(rid, "codex", external_thread_id="thr_codex_1", transport="codex_app_server_stdio")
    log.upsert_seat_session(rid, "hermes", external_thread_id="thr_hermes_1", transport="hermes_stream_json")

    # 1. Pure handle rename (same provider/profile/hermes_provider) preserves the session thread!
    log.ensure_room(
        room_id=rid,
        seat_configs=[
            {"handle": "reviewer", "provider": "codex", "model": "gpt-6.2-sol", "access_mode": "full-access", "enabled": True},
            {"handle": "hermes", "provider": "hermes", "model": "", "profile": "default", "access_mode": "full-access", "enabled": True},
        ],
    )
    sessions_after_rename = log.list_seat_sessions(rid)
    assert "codex" not in sessions_after_rename
    assert sessions_after_rename["reviewer"]["external_thread_id"] == "thr_codex_1"

    # 2. Provider switch (reviewer -> antigravity) & Hermes hermes_provider change clear stale sessions.
    log.ensure_room(
        room_id=rid,
        seat_configs=[
            {"handle": "carbon", "provider": "antigravity", "model": "gemini-4-carbon", "access_mode": "turbo", "enabled": True},
            {"handle": "hermes", "provider": "hermes", "model": "gpt-5.4", "profile": "default", "hermes_provider": "copilot", "access_mode": "full-access", "enabled": True},
        ],
    )
    sessions = log.list_seat_sessions(rid)
    assert "reviewer" not in sessions
    assert "hermes" not in sessions


def test_ui_model_handle_derivation_and_validation_via_node():
    ui_dir = ROOT / "ui"
    if not (ui_dir / "node_modules").is_dir():
        pytest.skip("ui/node_modules not installed")

    script = r"""
import assert from 'node:assert/strict';
import esbuild from 'esbuild';

const built = await esbuild.build({
  stdin: {
    contents: `export * as utils from './src/utils.ts';`,
    resolveDir: process.cwd(),
    loader: 'ts',
  },
  bundle: true,
  format: 'esm',
  platform: 'node',
  write: false,
});

const dataUrl = 'data:text/javascript;base64,' + Buffer.from(built.outputFiles[0].text, 'utf8').toString('base64');
const { utils } = await import(dataUrl);

assert.equal(utils.deriveModelHandleBase('antigravity', 'gemini-4-neon'), 'neon');
assert.equal(utils.deriveModelHandleBase('antigravity', 'gemini-4-carbon'), 'carbon');
assert.equal(utils.deriveModelHandleBase('antigravity', 'gemini-3.1-pro-high'), 'gemini-3.1-pro-high');
assert.equal(utils.deriveModelHandleBase('antigravity', 'claude-opus-5-5'), 'claude-opus-5-5');
assert.equal(utils.deriveModelHandleBase('codex', 'gpt-6.2-astra'), 'gpt-6.2-astra');
assert.equal(utils.deriveModelHandleBase('claude', 'opus'), 'opus');
assert.equal(utils.deriveModelHandleBase('hermes', '', { profile: 'default', resolvedModel: 'orcarouter/Qwen3.8-Flash-Next-Uncensored-NVFP4' }), 'qwen3.8-flash-next');
assert.equal(utils.deriveModelHandleBase('hermes', '/srv/models/MLX/Qwen3.8-27B-4bit'), 'qwen3.8-27b-4bit');
assert.equal(utils.deriveModelHandleBase('opencode', 'opencode/deepseek-v4.1-flash-free'), 'deepseek-v4.1-flash');
assert.equal(utils.deriveModelHandleBase('hermes', 'default'), 'hermes');

// Models ending in -<digits> stay auto-synced (H1 / P0 #2 regression).
assert.equal(utils.isAutoDerivedHandle({ handle: 'claude-opus-5-5', provider: 'antigravity', model: 'claude-opus-5-5', label: '', effort: 'high', access_mode: 'turbo', profile: '', enabled: true }), true);
assert.equal(utils.isAutoDerivedHandle({ handle: 'claude-opus-5-5-2', provider: 'antigravity', model: 'claude-opus-5-5', label: '', effort: 'high', access_mode: 'turbo', profile: '', enabled: true }), true);
assert.equal(utils.isAutoDerivedHandle({ handle: 'codex', provider: 'antigravity', model: 'gemini-4-carbon', label: '', effort: 'high', access_mode: 'turbo', profile: '', enabled: true }), true);
assert.equal(utils.isAutoDerivedHandle({ handle: 'reviewer', provider: 'antigravity', model: 'gemini-4-carbon', label: '', effort: 'high', access_mode: 'turbo', profile: '', enabled: true }), false);
assert.equal(utils.isAutoDerivedHandle({ handle: 'carbon', provider: 'antigravity', model: 'gemini-4-carbon', label: '', effort: 'high', access_mode: 'turbo', profile: '', enabled: true, custom_handle: true }), false);

// Sanitization & reserved handles (H2 / P1 #6 regression).
assert.equal(utils.sanitizeHandleInput('a..b'), 'a.b');
assert.equal(utils.sanitizeHandleInput('!!!'), '');
assert.equal(utils.RESERVED_SEAT_HANDLES.has('default'), true);
assert.equal(utils.RESERVED_SEAT_HANDLES.has('all'), true);
assert.equal(utils.RESERVED_SEAT_HANDLES.has('user'), true);

console.log('UI_HANDLES_OK');
"""
    proc = subprocess.run(
        ["node", "--input-type=module", "-e", script],
        cwd=str(ui_dir),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, f"Node UI handle test failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    assert "UI_HANDLES_OK" in proc.stdout
