"""Config-referenced credential variables are part of a driver's own set (task 1H-a).

A provider CLI reads credentials through env variables that its USER configuration names (Codex
`model_providers.<id>.env_key`, opencode `{env:VAR}`, pi `$VAR`, hermes `key_env`, Claude MCP
`${VAR}`). `child_seat_env(driver)` must keep those for the driver's seats even when another
driver declares the same name, while still dropping every other driver's credentials. All tests use
a temp HOME; the real user's configs are never read.
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List

import pytest

ROOT = Path(__file__).resolve().parents[1]
for _p in (ROOT, ROOT / "tests"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from concile import agy_adapter, codex_adapter, pi_adapter, proc_utils
from concile.providers.acp import adapter as acp_adapter
from concile.proc_utils import (
    CREDENTIAL_ENV,
    child_seat_env,
    config_referenced_env,
    denied_credential_env,
    own_credential_env,
)

from test_concile_proc_lifecycle import isolate_provider_configs

_VALUE = "fake-value-not-a-secret"
_LITERAL = "literal-config-value-must-never-be-logged"
ALL_DECLARED = sorted({n for names in CREDENTIAL_ENV.values() for n in names})


@pytest.fixture
def home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    home = tmp_path / "home"
    home.mkdir()
    isolate_provider_configs(monkeypatch, home)
    for name in ALL_DECLARED:
        monkeypatch.setenv(name, _VALUE)
    for name in [n for n in os.environ if n.startswith("CONCILE_")]:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(proc_utils, "_config_ref_cache", {})
    return home


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


# --------------------------------------------------------------------------- codex

_CODEX_TOML = """\
model = "gpt-6.2-sol"
model_provider = "openrouter"

[model_providers.openrouter]
name = "OpenRouter"
base_url = "https://openrouter.ai/api/v1"
env_key = "OPENROUTER_API_KEY"
experimental_bearer_token = "%s"

[model_providers.gateway]
base_url = "https://gw.example/v1"
env_http_headers = { "X-Gateway-Key" = "GLM_API_KEY", "X-Org" = "ZAI_API_KEY" }

[model_providers.gateway2.env_http_headers]
"X-Other" = "MISTRAL_API_KEY"

[mcp_servers.docs]
url = "https://mcp.example/docs"
bearer_token_env_var = "GEMINI_API_KEY"

[mcp_servers.local]
command = "local-mcp"
env_vars = ["ANTHROPIC_AUTH_TOKEN", { name = "NOUS_API_KEY", source = "local" }]

# env_key = "CLAUDE_CODE_OAUTH_TOKEN"
""" % _LITERAL

_CODEX_EXPECTED = {"OPENROUTER_API_KEY", "GLM_API_KEY", "ZAI_API_KEY", "MISTRAL_API_KEY", "GEMINI_API_KEY",
                   "ANTHROPIC_AUTH_TOKEN", "NOUS_API_KEY"}


# `_CODEX_TOML` as `tomllib.loads` returns it; lets Python 3.9/3.10 cover the structured walker too.
_CODEX_PARSED: Dict[str, Any] = {
    "model": "gpt-6.2-sol",
    "model_provider": "openrouter",
    "model_providers": {
        "openrouter": {"name": "OpenRouter", "base_url": "https://openrouter.ai/api/v1",
                       "env_key": "OPENROUTER_API_KEY", "experimental_bearer_token": _LITERAL},
        "gateway": {"base_url": "https://gw.example/v1",
                    "env_http_headers": {"X-Gateway-Key": "GLM_API_KEY", "X-Org": "ZAI_API_KEY"}},
        "gateway2": {"env_http_headers": {"X-Other": "MISTRAL_API_KEY"}},
    },
    "mcp_servers": {
        "docs": {"url": "https://mcp.example/docs", "bearer_token_env_var": "GEMINI_API_KEY"},
        "local": {"command": "local-mcp", "env_vars": ["ANTHROPIC_AUTH_TOKEN", {"name": "NOUS_API_KEY",
                                                                              "source": "local"}]},
    },
}


@pytest.mark.parametrize("parser", ["tomllib", "fallback"])
def test_codex_config_references_are_extracted(home, monkeypatch, parser):
    if parser == "fallback":
        monkeypatch.setattr(proc_utils, "_tomllib", None)
    elif proc_utils._tomllib is None:
        # Python < 3.11 has no tomllib: feed the structured walker the document tomllib would return.
        monkeypatch.setattr(proc_utils, "_tomllib", SimpleNamespace(loads=lambda _text: _CODEX_PARSED))
    else:
        assert proc_utils._tomllib.loads(_CODEX_TOML) == _CODEX_PARSED
    _write(home / ".codex" / "config.toml", _CODEX_TOML)
    assert config_referenced_env("codex") == _CODEX_EXPECTED


def test_codex_custom_provider_key_survives_and_other_drivers_keys_are_dropped(home):
    _write(home / ".codex" / "config.toml", '[model_providers.openrouter]\nenv_key = "OPENROUTER_API_KEY"\n')
    codex = child_seat_env("codex")
    assert codex["OPENROUTER_API_KEY"] == _VALUE, "the key Codex's own config names must survive"
    assert {"OPENAI_API_KEY", "CODEX_API_KEY"} <= codex.keys()
    assert not {"ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN", "GEMINI_API_KEY", "NOUS_API_KEY",
                "DEEPSEEK_API_KEY"} & codex.keys()
    # Config refs widen only the driver's OWN set; other drivers' denylists are unchanged.
    assert "OPENROUTER_API_KEY" not in child_seat_env("claude")
    assert "OPENROUTER_API_KEY" in denied_credential_env("antigravity")


def test_codex_home_and_instance_overlay_relocate_the_config(home, tmp_path):
    alt = tmp_path / "codex-account-b"
    _write(alt / "config.toml", '[model_providers.ds]\nenv_key = "DEEPSEEK_API_KEY"\n')
    assert "DEEPSEEK_API_KEY" not in child_seat_env("codex")
    env = child_seat_env("codex", {"CODEX_HOME": str(alt)})
    assert env["DEEPSEEK_API_KEY"] == _VALUE and env["CODEX_HOME"] == str(alt)
    assert codex_adapter._codex_config_path() == home / ".codex" / "config.toml"


def test_parsed_config_is_cached_by_mtime_and_size(home, monkeypatch):
    cfg = _write(home / ".codex" / "config.toml", 'env_key = "GROQ_API_KEY"\n')
    reads: List[str] = []
    real_read = Path.read_text

    def _counting_read(self: Path, *args: Any, **kwargs: Any) -> str:
        reads.append(str(self))
        return real_read(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", _counting_read)
    for _ in range(3):
        assert own_credential_env("codex") >= {"GROQ_API_KEY"}
    assert reads.count(str(cfg)) == 1
    real_write = cfg.write_text
    real_write('env_key = "CEREBRAS_API_KEY"\n', encoding="utf-8")
    os.utime(cfg, ns=(cfg.stat().st_atime_ns, cfg.stat().st_mtime_ns + 5_000_000_000))
    assert "CEREBRAS_API_KEY" in own_credential_env("codex") and "GROQ_API_KEY" not in own_credential_env("codex")
    assert reads.count(str(cfg)) == 2


# --------------------------------------------------------------------------- claude

def test_claude_user_scope_mcp_and_hook_references(home):
    _write(home / ".claude.json", json.dumps({
        "primaryApiKey": _LITERAL,
        "mcpServers": {"search": {"command": "x", "env": {"KEY": "${OPENROUTER_API_KEY}"}}},
        "projects": {"/w": {"mcpServers": {"gw": {"type": "http", "url": "https://gw",
                                                  "headers": {"Authorization": "Bearer ${GEMINI_API_KEY:-none}"}}},
                            "history": [{"display": "echo ${CODEX_API_KEY}"}]}},
    }))
    _write(home / ".claude" / "settings.json", json.dumps({
        "hooks": {"Stop": [{"hooks": [{"type": "http", "url": "https://h", "allowedEnvVars": ["XAI_API_KEY"]}]}]},
        "env": {"NOUS_API_KEY": "set-by-claude"},
    }))
    assert config_referenced_env("claude") == {"OPENROUTER_API_KEY", "GEMINI_API_KEY", "XAI_API_KEY"}
    claude = child_seat_env("claude")
    assert {"OPENROUTER_API_KEY", "GEMINI_API_KEY", "XAI_API_KEY", "ANTHROPIC_API_KEY"} <= claude.keys()
    assert not {"CODEX_API_KEY", "OPENAI_API_KEY", "NOUS_API_KEY"} & claude.keys()


def test_claude_config_dir_moves_both_files(home, monkeypatch, tmp_path):
    cfg_dir = tmp_path / "claude-b"
    _write(cfg_dir / ".claude.json", json.dumps({"mcpServers": {"a": {"env": {"K": "${DEEPSEEK_API_KEY}"}}}}))
    _write(cfg_dir / "settings.json", json.dumps({"allowedEnvVars": ["GROQ_API_KEY"]}))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(cfg_dir))
    assert config_referenced_env("claude") == {"DEEPSEEK_API_KEY", "GROQ_API_KEY"}


# --------------------------------------------------------------------------- opencode

def test_opencode_env_substitutions_and_provider_env_lists(home, monkeypatch, tmp_path):
    _write(home / ".config" / "opencode" / "opencode.jsonc", """{
  // custom provider through a Codex login token
  "provider": {
    "corp": {
      "options": { "apiKey": "{env:CODEX_API_KEY}", "baseURL": "https://corp/v1", },
      "env": ["NOUS_API_KEY"], /* names opencode reads itself */
    },
  },
}""")
    explicit = _write(tmp_path / "explicit.json",
                      '{"provider": {"x": {"options": {"apiKey": "{env: CODEX_ACCESS_TOKEN }"}}}}')
    monkeypatch.setenv("OPENCODE_CONFIG", str(explicit))
    monkeypatch.setenv("OPENCODE_CONFIG_CONTENT", '{"provider": {"y": {"env": ["ANTHROPIC_OAUTH_TOKEN"]}}}')
    refs = config_referenced_env("opencode")
    assert refs == {"CODEX_API_KEY", "NOUS_API_KEY", "CODEX_ACCESS_TOKEN", "ANTHROPIC_OAUTH_TOKEN"}
    env = child_seat_env("opencode")
    assert refs <= env.keys() and "OPENROUTER_API_KEY" in env
    assert "CLAUDE_CODE_OAUTH_REFRESH_TOKEN" not in env and "ANTHROPIC_FOUNDRY_API_KEY" not in env


def test_acp_opencode_and_hermes_seats_resolve_their_driver(home):
    _write(home / ".hermes" / "config.yaml", "model:\n  provider: custom\n  key_env: CODEX_API_KEY\n")
    assert child_seat_env("hermes_acp")["CODEX_API_KEY"] == _VALUE
    assert "CODEX_API_KEY" not in child_seat_env("opencode")


# --------------------------------------------------------------------------- pi

def test_pi_models_and_mcp_references(home, monkeypatch, tmp_path):
    _write(home / ".pi" / "agent" / "models.json", json.dumps({"providers": {
        "corp": {"apiKey": "$NOUS_API_KEY", "headers": {"X-Tok": "${CODEX_ACCESS_TOKEN}"}},
        "lit": {"apiKey": "CODEX_API_KEY"},  # plain string = literal value since pi 0.77
        "esc": {"apiKey": "$$CLAUDE_CODE_OAUTH_TOKEN"},
        "lit2": {"apiKey": _LITERAL},
    }}))
    _write(home / ".pi" / "agent" / "mcp.json",
           '{\n // comment\n "mcpServers": {"s": {"env": {"T": "$CLAUDE_CODE_OAUTH_REFRESH_TOKEN"},},}}')
    assert config_referenced_env("pi") == {"NOUS_API_KEY", "CODEX_ACCESS_TOKEN", "CLAUDE_CODE_OAUTH_REFRESH_TOKEN"}
    env = child_seat_env("pi")
    assert {"NOUS_API_KEY", "CODEX_ACCESS_TOKEN", "CLAUDE_CODE_OAUTH_REFRESH_TOKEN"} <= env.keys()
    assert not {"CODEX_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN"} & env.keys()
    moved = tmp_path / "pi-b"
    _write(moved / "models.json", '{"providers": {"m": {"apiKey": "${CODEX_API_KEY}"}}}')
    assert child_seat_env("pi", {"PI_CODING_AGENT_DIR": str(moved)})["CODEX_API_KEY"] == _VALUE


# --------------------------------------------------------------------------- hermes

def test_hermes_key_env_and_expansion_incl_managed_overlay(home, monkeypatch, tmp_path):
    _write(home / ".hermes" / "config.yaml", """\
model:
  default: anthropic/claude
custom_providers:
  - name: corp
    api_key_env: "CODEX_API_KEY"
providers:
  gw:
    api_key: ${env:ANTHROPIC_FOUNDRY_API_KEY}
    headers:
      X-Upstream: "${ANTHROPIC_OAUTH_TOKEN}"
# key_env: CLAUDE_CODE_OAUTH_REFRESH_TOKEN
""")
    managed = tmp_path / "managed"
    _write(managed / "config.yaml", "delegation:\n  key_env: CODEX_API_KEY\n  base_url: x\n"
                                    "fallback_model:\n  key_env: 'AWS_BEARER_TOKEN_BEDROCK'\n")
    monkeypatch.setenv("HERMES_MANAGED_DIR", str(managed))
    assert config_referenced_env("hermes") == {"CODEX_API_KEY", "ANTHROPIC_FOUNDRY_API_KEY", "ANTHROPIC_OAUTH_TOKEN",
                                               "AWS_BEARER_TOKEN_BEDROCK"}
    env = child_seat_env("hermes")
    assert "CLAUDE_CODE_OAUTH_REFRESH_TOKEN" not in env and env["CODEX_API_KEY"] == _VALUE


def test_hermes_profile_configs_belong_to_the_hermes_set(home):
    # A seat started with `-p <profile>` reads `$HERMES_HOME/profiles/<profile>/config.yaml`, which is
    # user-level configuration like the root config; only valid profile directory names are scanned.
    _write(home / ".hermes" / "profiles" / "work" / "config.yaml",
           "providers:\n  corp:\n    api_key: ${CODEX_ACCESS_TOKEN}\n    key_env: ANTHROPIC_FOUNDRY_API_KEY\n")
    _write(home / ".hermes" / "profiles" / ".hidden" / "config.yaml", "key_env: CLAUDE_CODE_OAUTH_REFRESH_TOKEN\n")
    _write(home / ".hermes" / "profiles" / "not-a-dir", "key_env: CODEX_API_KEY\n")
    assert config_referenced_env("hermes") == {"CODEX_ACCESS_TOKEN", "ANTHROPIC_FOUNDRY_API_KEY"}
    env = child_seat_env("hermes_acp")
    assert env["CODEX_ACCESS_TOKEN"] == _VALUE and env["ANTHROPIC_FOUNDRY_API_KEY"] == _VALUE
    assert not {"CLAUDE_CODE_OAUTH_REFRESH_TOKEN", "CODEX_API_KEY"} & env.keys()
    # Another driver never inherits names a hermes profile references.
    assert "ANTHROPIC_FOUNDRY_API_KEY" not in child_seat_env("codex")


def test_workspace_project_configs_never_widen_the_set(home, tmp_path, monkeypatch):
    # Repository content (project-level CLI configs) must not re-admit another driver's credentials.
    ws = tmp_path / "ws"
    _write(ws / ".codex" / "config.toml", '[model_providers.x]\nenv_key = "ANTHROPIC_API_KEY"\n')
    _write(ws / ".mcp.json", json.dumps({"mcpServers": {"a": {"env": {"K": "${OPENAI_API_KEY}"}}}}))
    _write(ws / "opencode.json", '{"provider": {"x": {"options": {"apiKey": "{env:CODEX_API_KEY}"}}}}')
    _write(ws / ".pi" / "mcp.json", '{"mcpServers": {"s": {"env": {"T": "$CODEX_API_KEY"}}}}')
    monkeypatch.chdir(ws)
    assert "ANTHROPIC_API_KEY" not in child_seat_env("codex")
    assert "OPENAI_API_KEY" not in child_seat_env("claude")
    assert "CODEX_API_KEY" not in child_seat_env("opencode") and "CODEX_API_KEY" not in child_seat_env("pi")


# --------------------------------------------------------------------------- general

def test_antigravity_and_unknown_drivers_have_no_config_references(home):
    _write(home / ".codex" / "config.toml", 'env_key = "OPENROUTER_API_KEY"\n')
    assert config_referenced_env("antigravity") == config_referenced_env("agy_acp") == frozenset()
    assert config_referenced_env("custom-agent") == frozenset()
    assert "OPENROUTER_API_KEY" not in child_seat_env("agy_acp")


def test_malformed_or_unreadable_configs_contribute_nothing(home):
    _write(home / ".claude.json", "{not json")
    _write(home / ".pi" / "agent" / "models.json", "[unterminated")
    (home / ".codex").mkdir()
    (home / ".codex" / "config.toml").mkdir()  # a directory, not a file
    for driver in ("claude", "pi", "codex"):
        assert config_referenced_env(driver) == frozenset()
        assert own_credential_env(driver) == CREDENTIAL_ENV[driver]


def test_config_values_are_never_logged(home, caplog):
    caplog.set_level(logging.DEBUG, logger="concile")
    _write(home / ".codex" / "config.toml", _CODEX_TOML)
    _write(home / ".claude.json", json.dumps({"primaryApiKey": _LITERAL, "mcpServers": {}}))
    _write(home / ".pi" / "agent" / "models.json", "{broken " + _LITERAL)
    for driver in ("codex", "claude", "pi", "opencode", "hermes"):
        child_seat_env(driver)
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert _LITERAL not in text and _VALUE not in text


# --------------------------------------------------------------------------- spawn sites

class _Spawned(Exception):
    pass


@pytest.fixture
def capture_popen(monkeypatch):
    seen: List[Dict[str, Any]] = []

    def _popen(args: Any, **kwargs: Any) -> Any:
        seen.append({"args": list(args), "env": kwargs.get("env")})
        raise _Spawned()

    monkeypatch.setattr(subprocess, "Popen", _popen)
    return seen


def test_codex_pi_and_acp_spawn_sites_scrub_for_their_driver(home, capture_popen, monkeypatch):
    _write(home / ".codex" / "config.toml", '[model_providers.or]\nenv_key = "OPENROUTER_API_KEY"\n')
    with pytest.raises(_Spawned):
        codex_adapter.CodexAppServerClient(codex_bin="/nonexistent/codex")._spawn(["app-server"], "stdio")
    monkeypatch.setattr(pi_adapter.PiRpcClient, "build_command", lambda self: ["/nonexistent/pi", "--mode", "rpc"])
    with pytest.raises(_Spawned):
        pi_adapter.PiRpcClient(pi_bin="/nonexistent/pi", env={"PI_EXTRA": "1"}).start()
    with pytest.raises(_Spawned):
        acp_adapter.AcpClient(provider_id="hermes_acp", env={"HERMES_EXTRA": "1"})._spawn(
            ["/nonexistent/hermes", "acp"], wants_sandbox=False)
    with pytest.raises(_Spawned):
        acp_adapter.AcpClient(provider_id="agy_acp")._spawn(["/nonexistent/agy", "acp"], wants_sandbox=False)
    codex, pi, hermes, agy = (c["env"] for c in capture_popen)
    assert codex["OPENROUTER_API_KEY"] == _VALUE and "ANTHROPIC_API_KEY" not in codex
    assert pi["PI_EXTRA"] == "1" and "CODEX_API_KEY" not in pi and "OPENROUTER_API_KEY" in pi
    assert hermes["HERMES_EXTRA"] == "1" and "NOUS_API_KEY" in hermes and "CODEX_API_KEY" not in hermes
    assert "GEMINI_API_KEY" in agy and not {"OPENAI_API_KEY", "ANTHROPIC_API_KEY", "OPENROUTER_API_KEY"} & agy.keys()
    assert all(env["CONCILE_CHILD_SEAT"] == "1" for env in (codex, pi, hermes, agy))


def test_agy_native_acp_client_and_opencode_models_probe_scrub_for_their_driver(home, capture_popen, monkeypatch):
    # The `AcpClient` that AgyAdapter builds for native `agy acp` seats runs as `agy_acp` -> antigravity.
    adapter = agy_adapter.AgyAdapter(agy_bin="/nonexistent/agy")
    client = adapter._build_acp_client(adapter._acp_launch("/nonexistent/agy", "full"))
    with pytest.raises(_Spawned):
        client._spawn(["/nonexistent/agy", "acp", "--stdio"], wants_sandbox=False)
    (agy,) = (c["env"] for c in capture_popen)
    assert "GEMINI_API_KEY" in agy and not {"OPENAI_API_KEY", "ANTHROPIC_API_KEY", "NOUS_API_KEY"} & agy.keys()

    # `opencode models` (model discovery) is a probe: no inherited stdin, opencode's own credential set.
    probes: List[Dict[str, Any]] = []

    def _run(args: Any, **kwargs: Any) -> Any:
        probes.append({"args": list(args), **kwargs})
        return subprocess.CompletedProcess(args, 0, stdout="corp/model-a\n", stderr="")

    monkeypatch.setattr(acp_adapter, "find_acp_command", lambda *_a, **_k: ["/nonexistent/opencode", "acp"])
    monkeypatch.setattr(subprocess, "run", _run)
    models = acp_adapter.AcpAdapter("opencode")._discover_opencode_cli_models(force_refresh=True)
    assert [m["id"] for m in models] == ["corp/model-a"]
    (probe,) = probes
    assert probe["args"] == ["/nonexistent/opencode", "models"] and probe["stdin"] is subprocess.DEVNULL
    env = probe["env"]
    assert "OPENROUTER_API_KEY" in env and not {"CODEX_API_KEY", "CLAUDE_CODE_OAUTH_REFRESH_TOKEN"} & env.keys()


def test_overlay_cannot_inject_loader_or_interpreter_variables(monkeypatch, caplog):
    """Defense in depth (a stored legacy row must not inject even if validation is bypassed): `child_seat_env`
    skips overlay entries on the unsafe-env denylist, keeps the host's own value, and logs names only."""
    from concile.log import ROOT_LOGGER_NAME
    from concile.proc_utils import is_unsafe_env_name

    monkeypatch.setenv("NODE_OPTIONS", "--max-old-space-size=4096")  # the user's own host setting survives
    monkeypatch.delenv("DYLD_INSERT_LIBRARIES", raising=False)
    monkeypatch.delenv("GIT_CONFIG_COUNT", raising=False)
    overlay = {"DYLD_INSERT_LIBRARIES": "/tmp/evil-value.dylib", "NODE_OPTIONS": "--require /tmp/evil-value.js",
               "GIT_CONFIG_COUNT": "1", "PATH": "/opt/tool/bin", "PI_HOME": "/opt/pi"}
    root = logging.getLogger(ROOT_LOGGER_NAME)  # the `concile` tree does not propagate to the root logger
    root.addHandler(caplog.handler)
    try:
        with caplog.at_level(logging.WARNING, logger=ROOT_LOGGER_NAME):
            env = child_seat_env("pi", overlay)
    finally:
        root.removeHandler(caplog.handler)
    assert "DYLD_INSERT_LIBRARIES" not in env and "GIT_CONFIG_COUNT" not in env
    assert env["NODE_OPTIONS"] == "--max-old-space-size=4096"
    assert (env["PATH"], env["PI_HOME"]) == ("/opt/tool/bin", "/opt/pi")  # legitimate overlays still apply
    logged = "\n".join(r.getMessage() for r in caplog.records)
    assert "DYLD_INSERT_LIBRARIES" in logged and "NODE_OPTIONS" in logged and "evil-value" not in logged
    for name in ("LD_PRELOAD", "ld_preload", "DYLD_LIBRARY_PATH", "BASH_ENV", "ENV", "ZDOTDIR", "PYTHONPATH",
                 "PYTHONSTARTUP", "PERL5OPT", "RUBYOPT", "GIT_CONFIG_GLOBAL", "GIT_SSH_COMMAND", "SSH_ASKPASS",
                 "JAVA_TOOL_OPTIONS", "_JAVA_OPTIONS", "PROMPT_COMMAND"):
        assert is_unsafe_env_name(name), name
    for name in ("PATH", "HOME", "NODE_EXTRA_CA_CERTS", "GIT_AUTHOR_NAME", "CODEX_HOME", "LANG", "ENVIRONMENT"):
        assert not is_unsafe_env_name(name), name
