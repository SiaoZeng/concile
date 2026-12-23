"""Claude Code SDK discovery, selection and model evidence without a provider turn."""

import json
import os
import sys
from pathlib import Path

import pytest

from concile.providers import claude_models
from concile.catalog_service import compact_catalog_payload
from concile.claude_adapter import ClaudeCodeAdapter, ClaudeTurnError, find_claude_bin
from concile.services.catalog import CatalogService

OPUS = "claude-opus-5-5"
PIN = "claude-opus-4-6"
HAIKU = "claude-haiku-4-5-20251001"


def _data(version="2.1.352", resolved=OPUS):
    return {"claude_code_version": version, "models": [
        {"value": "default", "resolvedModel": resolved},
        {"value": "opus", "resolvedModel": resolved, "displayName": "Unsafe label",
         "supportsEffort": True, "supportedEffortLevels": ["high", "low", "unknown"]},
        {"value": PIN, "resolvedModel": PIN, "supportedEffortLevels": ["medium"]},
        {"value": HAIKU, "supportsEffort": False},
    ], "account": {"private": "not for export"}}


def _script(tmp_path, data, monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    monkeypatch.delenv("ANTHROPIC_MODEL", raising=False)
    script = tmp_path / "claude"
    script.write_text(f"""#!{sys.executable}
import json, sys
from pathlib import Path
args = sys.argv[1:]
if args == ["--version"]:
    print("2.1.352 (Claude Code)")
    sys.exit()
payload = sys.stdin.read()
if "--input-format" in args:
    assert Path.cwd() != Path(__file__).parent
    assert args[args.index("--tools")+1] == ""
    assert args[args.index("--setting-sources")+1] == "user"
    assert json.loads(args[args.index("--settings")+1])["disableAllHooks"]
    assert all(opt in args for opt in ("--strict-mcp-config", "--disable-slash-commands", "--no-session-persistence"))
    req = json.loads(payload)
    assert req["type"] == "control_request" and req["request"] == {{"subtype":"initialize"}}
    print(json.dumps({{"type":"system", "subtype":"ui_invalidate"}}))
    print(json.dumps({{"type":"control_response","response":{{"request_id":"other","response":{{}}}}}}))
    print(json.dumps({{"type":"control_response","response":{{"request_id":req["request_id"], "subtype":"success",
                      "response":{data!r}}}}}))
else:
    def emit(kind, **kw):
        print(json.dumps(dict(type=kind,session_id="session",**kw)))
    emit("system",subtype="init",model={OPUS!r})
    if payload == "stream":
        emit("stream_event",event={{"type":"message_start", "message":{{"model":{HAIKU!r}}}}})
    if payload == "assistant":
        emit("assistant",message={{"model":{PIN!r},"content":[]}})
    emit("result",is_error=False,result=json.dumps(args))
""")
    script.chmod(0o700)
    return ClaudeCodeAdapter(claude_bin=str(script))


def test_sdk_discovery_separates_alias_pin_and_fallback_model(tmp_path, monkeypatch):
    adapter = _script(tmp_path, _data(), monkeypatch)
    rows = adapter.list_models()
    assert [m["id"] for m in rows] == ["opus", OPUS, PIN, HAIKU]
    assert rows[0]["displayName"] == rows[1]["displayName"] == "Claude Opus 5.5"
    assert rows[0]["selection"] == "alias" and rows[1]["selection"] == "pinned"
    assert rows[3]["displayName"] == "Claude Haiku 4.5"
    assert all(r["verification"] == "listed" and r["cliVersion"] == "2.1.352" for r in rows)
    assert rows[0]["efforts"] == ["low", "high"] and not rows[3]["efforts"]
    wire = compact_catalog_payload({"providers": {"claude": {"models": rows}}})["providers"]["claude"]
    assert wire["models"][3]["efforts"] == []
    assert wire["models"][1]["selection"] == "pinned"
    assert "Unsafe label" not in str(wire) and "not for export" not in str(wire)
    rows[1]["efforts"].append("max")
    for model, effort, sent in [("opus", "high", True), (OPUS, "max", False), (HAIKU, "high", False),
                                (PIN, "medium", True), (PIN, "default", False)]:
        result = adapter.run_turn("assistant", model=model, effort=effort, workspace_path=str(tmp_path))
        args = json.loads(result["response"])
        assert args[args.index("--model") + 1] == model
        assert ("--effort" in args) == sent
        assert sent or result["confirmed_effort"] == ""
        assert result["requested_model"] == model and result["reported_model"] == PIN
    assert adapter.run_turn("stream", model="opus")["reported_model"] == HAIKU
    init = adapter.run_turn("init", model=OPUS)
    assert init["model"] == OPUS and init["reported_model"] == ""


def test_unsupported_version_never_starts_and_no_alias_substitution(tmp_path, monkeypatch):
    model = "claude-opus-5-6"
    adapter = _script(tmp_path, _data(resolved=model), monkeypatch)
    # A stored selection may be used before any catalog has loaded.
    with pytest.raises(ClaudeTurnError, match="2.1.354"):
        adapter.run_turn("test", model=model)
    rows = adapter.list_models()
    assert rows[0]["verification"] == rows[1]["verification"] == "incompatible"
    assert rows[0]["minCliVersion"] == "2.1.354" and rows[2]["verification"] == "listed"
    with pytest.raises(ClaudeTurnError, match="2.1.354"):
        adapter.run_turn("test", model="opus")
    assert claude_models.required_upgrade(model, "2.0.0") == "2.1.354"
    assert claude_models.required_upgrade("claude-sonnet-5-6", "2.1.354") == ""
    assert claude_models.required_upgrade("opus", "2.0.0") == "2.1.0"


def test_catalog_reload_same_size_changes_revision_and_tracks_binary(tmp_path, monkeypatch):
    adapter = _script(tmp_path, _data(), monkeypatch)
    original = adapter.config_signature()
    first = adapter.list_models()
    binary = tmp_path / "claude"
    os.utime(binary, (1, 1))
    assert adapter.config_signature() != original
    monkeypatch.setattr(claude_models, "discover", lambda *args: _data("2.1.357", "claude-opus-5-6"))
    second = adapter.list_models(force_refresh=True)
    assert len(first) == len(second)
    assert second[0]["resolvedModel"] == "claude-opus-5-6"
    fp = CatalogService._providers_fingerprint
    assert fp({"claude": {"models": first}}) != fp({"claude": {"models": second}})
    monkeypatch.setenv("ANTHROPIC_MODEL", "custom-deployment")
    custom = adapter.list_models()[0]
    assert custom["selection"] == "custom" and custom["verification"] == "unverified"


@pytest.mark.parametrize("bad", [None, {}, [], 0, "mock", "--option", "/tmp/local", "claude-opus-5-6\n", "../id"])
def test_catalog_does_not_guess_ids_from_invalid_rows_or_display_text(bad):
    data = _data()
    data["models"] = [{"value": bad}, {"value": "opus", "resolvedModel": bad, "description": "Opus 9.9"}]
    rows, _ = claude_models.catalog(data, "")
    assert [r["id"] for r in rows] == ["opus"] and "resolvedModel" not in rows[0]
    assert "9.9" not in str(rows)


@pytest.mark.parametrize("code", ["print('not-json')", "print('{}')", "import time;time.sleep(10)", "exit(2)"])
def test_missing_control_response_yields_unverified_choices(code, tmp_path, monkeypatch):
    monkeypatch.setattr(claude_models, "_TIMEOUT", 0.15)
    adapter = _script(tmp_path, {}, monkeypatch)
    (tmp_path / "claude").write_text(f"#!{sys.executable}\nimport sys\nif '--version' in sys.argv: print('2.1.352')\nelse: {code}\n")
    rows = adapter.list_models()
    assert [m["id"] for m in rows] == ["opus", "sonnet", "fable", "haiku"]
    assert all(m["verification"] == "unverified" and "resolvedModel" not in m for m in rows)


@pytest.mark.live
def test_installed_claude_sdk_lists_models_without_a_user_turn():
    binary = find_claude_bin()
    if not binary:
        pytest.skip("Claude Code unavailable")
    rows = ClaudeCodeAdapter(claude_bin=str(Path(binary).absolute())).list_models()
    assert any(m["verification"] == "listed" for m in rows)
    ids = {m["id"] for m in rows}
    assert all(m["resolvedModel"] in ids for m in rows if m.get("resolvedModel"))


def test_nested_agent_cannot_claim_the_model_of_the_outer_reply():
    from concile.claude_adapter import _ClaudeStream

    stream = _ClaudeStream(model="opus", session_id=None, fork_session=False, json_schema=None, on_delta=None,
                           on_status=None, on_thinking=None, on_session_bound=None, on_context_delivered=None)
    stream.handle({"type": "stream_event", "event": {"type": "message_start", "message": {"id": "outer", "model": PIN}}})
    stream.handle({"type": "stream_event", "parent_tool_use_id": "sub",
                   "event": {"type": "message_start", "message": {"id": "inner", "model": HAIKU}}})
    stream.handle({"type": "assistant", "parent_tool_use_id": "sub", "message": {"model": HAIKU}})
    stream.handle({"type": "assistant", "message": {"id": "outer"}})
    assert stream.reported_model == PIN
    stream.handle({"type": "assistant", "message": {"id": "new"}})
    assert stream.reported_model == ""


def test_contradictory_entries_cannot_supply_a_pin():
    data = _data()
    data["models"].append({"value": OPUS, "resolvedModel": PIN})
    rows, _ = claude_models.catalog(data, "")
    assert OPUS not in {m["id"] for m in rows}
    data["models"].append({"value": "opus", "resolvedModel": PIN})
    rows, _ = claude_models.catalog(data, "")
    assert "opus" not in {m["id"] for m in rows}
    assert not claude_models.versioned_id("claude-opus-５-６")
