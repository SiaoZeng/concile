"""Unit & isolated live protocol conformance tests for Concile Universal ACP v1 adapter."""

from __future__ import annotations

import json
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, List

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import concile
from concile.dispatch_models import SendRequest
from concile.providers.acp.adapter import (
    ACP_PROTOCOL_VERSION,
    AcpAdapter,
    AcpClient,
    find_acp_command,
    is_path_within_workspace,
    resolve_acp_access_policy,
)
from concile.event_log import EventLog
from concile.orchestrator import ConcileOrchestrator
from concile.providers import registry
from concile.providers.transport.rpc_connection import JsonRpcConnection
from concile.providers.acp import flavors as acp_flavors
from concile.providers.acp.session import AcpProviderDriver, AcpSeatSession
from concile.providers.base import (
    RuntimeRequest,
    RuntimeRequestResolved,
    SeatRef,
    SessionBound,
    TextSnapshot,
    TurnInput,
    TurnStarted,
    TurnTerminal,
    UsageReport,
)
from concile.providers.drivers import ACP_FLAVORS
from concile.providers.instances import default_instance_spec
from concile.providers.registry import Instance
from concile.redaction import (
    SessionResumeError,
    TurnCancelledError,
    TurnExecutionError,
    TurnTimeoutError,
)


def _write_fake_acp_server(tmp_path: Path, name: str, script_body: str) -> Path:
    path = tmp_path / name
    path.write_text(f"#!{sys.executable}\n{script_body}", encoding="utf-8")
    path.chmod(0o755)
    return path


FAKE_ACP_SERVER_SCRIPT = r"""
import json, os, sys, time

MODE = os.environ.get("FAKE_ACP_MODE", "full")
LOG_FILE = os.environ.get("FAKE_ACP_LOG", "")
ARGV_FILE = os.environ.get("FAKE_ACP_ARGV", "")

if ARGV_FILE:
    with open(ARGV_FILE, "w", encoding="utf-8") as fh:
        json.dump(sys.argv[1:], fh)

def log_event(obj):
    if LOG_FILE:
        with open(LOG_FILE, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(obj) + "\n")

def send(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()

def read_msg():
    line = sys.stdin.readline()
    if not line:
        return None
    line = line.strip()
    if not line:
        return {}
    return json.loads(line)

session_counter = 0

while True:
    msg = read_msg()
    if msg is None:
        break
    if not msg:
        continue
    log_event(msg)
    method = msg.get("method")
    mid = msg.get("id")
    params = msg.get("params") or {}

    if method == "initialize":
        if MODE == "minimal_no_load":
            result = {
                "protocolVersion": 1,
                "agentCapabilities": {},
                "agentInfo": {"name": "Minimal ACP", "version": "0.1.0"},
                "authMethods": [],
            }
        elif MODE == "resume_only":
            result = {
                "protocolVersion": 1,
                "agentCapabilities": {
                    "loadSession": False,
                    "sessionCapabilities": {"resume": {}},
                },
                "agentInfo": {"name": "ResumeOnly ACP", "version": "0.2.0"},
                "authMethods": [],
            }
        elif MODE == "opencode_like":
            result = {
                "protocolVersion": 1,
                "agentCapabilities": {
                    "loadSession": True,
                    "promptCapabilities": {"image": True, "embeddedContext": True},
                    "sessionCapabilities": {"resume": {}, "fork": {}, "list": {}},
                },
                "_meta": {"steering": {"supported": True}},
                "agentInfo": {"name": "OpenCode", "version": "2.3.2"},
                "authMethods": [{"id": "opencode-login", "name": "Login"}],
            }
        else:
            result = {
                "protocolVersion": 1,
                "agentCapabilities": {
                    "loadSession": True,
                    "load_session": True,
                    "promptCapabilities": {"image": True},
                    "sessionCapabilities": {"resume": {}, "load": {}, "list": {}},
                },
                "agentInfo": {"name": "Antigravity ACP Server", "version": "1.4.9"},
                "authMethods": [{"id": "oauth-personal", "name": "Google"}],
            }
        send({"jsonrpc": "2.0", "id": mid, "result": result})

    elif method == "session/new":
        session_counter += 1
        sid = f"sess_new_{session_counter}"
        result = {"sessionId": sid}
        if MODE == "model_config":
            result["configOptions"] = [{"id": "model-picker", "category": "model", "currentValue": "default-model"}]
        send({"jsonrpc": "2.0", "id": mid, "result": result})
        if MODE == "hermes_commands":
            send({
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {
                    "sessionId": sid,
                    "update": {
                        "sessionUpdate": "available_commands_update",
                        "availableCommands": [
                            {"name": "status", "description": "Show runtime status"},
                            {"name": "compact", "description": "Compact context"},
                        ],
                    },
                },
            })

    elif method in ("session/load", "session/resume"):
        sid = params.get("sessionId") or ""
        if sid == "missing_sess":
            send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32002, "message": f"Session {sid} not found"}})
        else:
            send({"jsonrpc": "2.0", "id": mid, "result": {"sessionId": sid}})

    elif method == "session/fork":
        sid = params.get("sessionId") or ""
        send({"jsonrpc": "2.0", "id": mid, "result": {"sessionId": f"{sid}_fork"}})

    elif method == "session/set_config_option":
        requested = params["value"]
        if requested == "rejected":
            send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32602, "message": "Unavailable model"}})
        else:
            actual = "default-model" if requested == "ignored" else requested
            send({"jsonrpc": "2.0", "id": mid, "result": {
                "configOptions": [{"id": "model-picker", "category": "model", "currentValue": actual}]
            }})

    elif method == "_session/steering":
        sid = params.get("sessionId") or ""
        if sid == "sess_oc_idle":
            send({"jsonrpc": "2.0", "id": mid, "result": {"outcome": "promptRequired", "reason": "noRunningTurn"}})
        else:
            send({"jsonrpc": "2.0", "id": mid, "result": {"outcome": "injected"}})

    elif method == "session/prompt":
        sid = params.get("sessionId") or "sess_new_1"
        prompt_blocks = params.get("prompt") or []
        prompt_text = prompt_blocks[0].get("text", "") if prompt_blocks else ""
        if (params.get("_meta") or {}).get("steering"):
            # opencode 2.3.2 rejects a second prompt; steering uses `_session/steering` instead.
            busy = f"Internal error: Session already has an active ACP prompt: {sid}"
            send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32603, "message": busy}})
            continue

        if "STREAM_RICH" in prompt_text:
            send({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": sid, "update": {"sessionUpdate": "agent_thought_chunk", "content": {"type": "text", "text": "Inspecting files..."}}}})
            send({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": sid, "update": {"sessionUpdate": "tool_call", "toolCallId": "tc_1", "title": "Read README.md", "kind": "read", "status": "in_progress"}}})
            send({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": sid, "update": {"sessionUpdate": "tool_call_update", "toolCallId": "tc_1", "status": "completed"}}})
            send({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": sid, "update": {"sessionUpdate": "plan", "entries": [{"content": "Step 1", "status": "completed"}]}}})
            send({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": sid, "update": {"sessionUpdate": "availableCommandsUpdate", "availableCommands": [{"name": "review", "description": "Code review"}]}}})
            send({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": sid, "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "Hello "}}}})
            send({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": sid, "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "from ACP!"}}}})
            send({"jsonrpc": "2.0", "id": mid, "result": {"stopReason": "end_turn"}})

        elif "PERM_TEST:" in prompt_text:
            spec = json.loads(prompt_text.split("PERM_TEST:", 1)[1])
            perm_id = 9001
            send({
                "jsonrpc": "2.0",
                "id": perm_id,
                "method": "session/request_permission",
                "params": {
                    "sessionId": sid,
                    "toolCall": spec["toolCall"],
                    "options": spec.get("options") or [
                        {"optionId": "allow-once", "name": "Allow once", "kind": "allow_once"},
                        {"optionId": "reject-once", "name": "Reject", "kind": "reject_once"},
                    ],
                },
            })
            # Emit a streaming chunk right after requesting permission to verify reader is NOT blocked!
            send({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": sid, "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "waiting-perm|"}}}})
            # Wait for client's JSON-RPC response to perm_id
            perm_reply = None
            while True:
                incoming = read_msg()
                if incoming is None:
                    sys.exit(1)
                log_event(incoming)
                if incoming.get("id") == perm_id:
                    perm_reply = incoming.get("result") or {}
                    break
            outcome = perm_reply.get("outcome") or {}
            send({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": sid, "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": json.dumps(outcome, sort_keys=True)}}}})
            send({"jsonrpc": "2.0", "id": mid, "result": {"stopReason": "end_turn"}})

        elif "CRASH_AFTER_PARTIAL" in prompt_text:
            send({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": sid, "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "PARTIAL_BEFORE_CRASH"}}}})
            sys.stderr.write("fatal backend panic\n")
            sys.stderr.flush()
            sys.exit(3)

        elif "CRASH_AFTER_TOOL_429" in prompt_text:
            send({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": sid, "update": {"sessionUpdate": "tool_call", "toolCallId": "tc_edit", "title": "Edit file", "kind": "edit", "status": "in_progress"}}})
            send({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": sid, "update": {"sessionUpdate": "tool_call_update", "toolCallId": "tc_edit", "status": "completed"}}})
            sys.stderr.write("upstream error: 429 Too Many Requests\n")
            sys.stderr.flush()
            sys.exit(1)

        elif "CRASH_BEFORE_OUTPUT_429" in prompt_text:
            sys.stderr.write("upstream error: 429 Too Many Requests\n")
            sys.stderr.flush()
            sys.exit(1)

        elif "RPC_ERROR_DATA" in prompt_text:
            send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32603, "message": "Internal error", "data": {
                "details": "You have hit your usage limit (429 Too Many Requests); try again at 14:00. key sk-ant-api03-" + "A" * 40,
                "message": 31337, "trace": "usage limit in an ignored field"}}})

        elif "STOP_REASON:" in prompt_text:
            reason = prompt_text.split("STOP_REASON:", 1)[1].strip()
            send({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": sid, "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "PARTIAL_" + reason}}}})
            send({"jsonrpc": "2.0", "id": mid, "result": {"stopReason": reason}})

        elif "RPC_ERROR_AFTER_PARTIAL" in prompt_text:
            send({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": sid, "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "PARTIAL_BEFORE_RPC_ERR"}}}})
            send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32005, "message": "upstream model error"}})

        elif "CANCELLED_STOP_REASON" in prompt_text:
            send({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": sid, "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "PARTIAL_BEFORE_CANCEL"}}}})
            send({"jsonrpc": "2.0", "id": mid, "result": {"stopReason": "cancelled"}})

        elif "WAIT_FOR_CANCEL" in prompt_text:
            send({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": sid, "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "PARTIAL_WAITING_CANCEL"}}}})
            while True:
                incoming = read_msg()
                if incoming is None:
                    break
                log_event(incoming)
                if incoming.get("method") == "session/cancel":
                    send({"jsonrpc": "2.0", "id": mid, "result": {"stopReason": "cancelled"}})
                    break

        elif "HANG_TIMEOUT" in prompt_text:
            send({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": sid, "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "PARTIAL_BEFORE_TIMEOUT"}}}})
            time.sleep(10)

        else:
            send({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": sid, "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": f"ECHO:{sid}:{prompt_text}"}}}})
            send({"jsonrpc": "2.0", "id": mid, "result": {"stopReason": "end_turn"}})
"""


def test_explicit_model_requires_provider_confirmation_before_prompt(tmp_path):
    fake = _write_fake_acp_server(tmp_path, "fake_acp_model", FAKE_ACP_SERVER_SCRIPT)
    log = tmp_path / "rpc.jsonl"
    adapter = AcpAdapter("opencode", command=[str(fake)], env={"FAKE_ACP_MODE": "model_config", "FAKE_ACP_LOG": str(log)})
    try:
        options = {"workspace_path": str(tmp_path), "access_mode": "full-access"}
        assert adapter.run_turn("read", **options)["model"] == "default-model"
        assert adapter.run_turn("read", model="chosen", **options)["model"] == "chosen"
        with pytest.raises(RuntimeError, match="did not confirm"):
            adapter.run_turn("must not run", model="ignored", **options)
        with pytest.raises(RuntimeError, match="Unavailable model"):
            adapter.run_turn("must not run", model="rejected", **options)
        records = [json.loads(line) for line in log.read_text().splitlines()]
        set_models = [r["params"] for r in records if r.get("method") == "session/set_config_option"]
        assert [r["value"] for r in set_models] == ["chosen", "ignored", "rejected"]
        assert all(r["configId"] == "model-picker" for r in set_models)
        assert sum(r.get("method") == "session/prompt" for r in records) == 2
    finally:
        adapter.close()


def test_acp_access_policy_matrix_and_presets(tmp_path):
    assert ACP_FLAVORS["agy"].command == ("agy", "acp", "--stdio") and ACP_FLAVORS["agy"].sandbox_flag
    assert ACP_FLAVORS["opencode"].command == ("opencode", "acp")
    assert ACP_FLAVORS["hermes"].command == ("hermes", "acp")

    for provider in ("agy_acp", "opencode", "hermes_acp"):
        for mode in ("read-only", "workspace-edit"):
            for enabled in (False, True):
                policy = resolve_acp_access_policy(provider, mode, approval_bridge_enabled=enabled)
                assert policy["blocked"] and not policy["enforceable"]
                assert policy["effective_access_mode"] == "unavailable"

    full = resolve_acp_access_policy("hermes_acp", "full-access")
    assert full["effective_access_mode"] == "full-access"
    assert full["blocked"] is False
    assert full["blocks_file_writes"] is False
    assert full["blocks_shell"] is False
    assert full["blocks_mcp_mutations"] is False

    # Adapter blocks workspace-edit before spawning when approval_bridge_enabled=False
    fake = _write_fake_acp_server(tmp_path, "fake_acp_blocked", FAKE_ACP_SERVER_SCRIPT)
    adapter = AcpAdapter("agy_acp", command=[str(fake)], approval_bridge_enabled=False)
    with pytest.raises(PermissionError):
        adapter.run_turn("edit file", workspace_path=str(tmp_path), access_mode="workspace-edit")
    assert not adapter._client.is_connected()


def test_acp_handshake_capabilities_steering_and_sandbox_flag(tmp_path):
    fake = _write_fake_acp_server(tmp_path, "fake_acp", FAKE_ACP_SERVER_SCRIPT)
    log_file = tmp_path / "rpc.jsonl"
    argv_file = tmp_path / "argv.json"

    # 1. AGY preset: steering False, passes --sandbox in read-only, omits in full-access
    agy = AcpAdapter(
        "agy_acp",
        command=[str(fake)],
        env={"FAKE_ACP_MODE": "agy", "FAKE_ACP_LOG": str(log_file), "FAKE_ACP_ARGV": str(argv_file)},
    )
    try:
        caps = agy.connect(access_mode="read-only", cwd=str(tmp_path))
        assert caps["protocol_version"] == ACP_PROTOCOL_VERSION
        assert caps["agent_info"]["name"] == "Antigravity ACP Server"
        assert caps["supports_load_session"] is True
        assert caps["supports_resume_session"] is True
        assert caps["supports_fork_session"] is False
        assert registry.capabilities_for("agy_acp").warm_followup is True  # declared by the driver
        assert caps["supports_mid_turn_steering"] is False
        assert "--sandbox" in json.loads(argv_file.read_text(encoding="utf-8"))

        # Verify exact initialize request shape
        sent = [json.loads(ln) for ln in log_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
        init_req = sent[0]
        assert init_req == {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": 1,
                "clientCapabilities": {
                    "fs": {"readTextFile": False, "writeTextFile": False},
                    "terminal": False,
                    "elicitation": {"form": {}},
                },
                "clientInfo": {"name": "concile", "version": concile.__version__},
            },
        }

        # Steering on non-steering agent MUST raise RuntimeError
        with pytest.raises(RuntimeError, match="steering"):
            agy.steer_turn("change plan", session_id="sess_1")

        # Switching to full-access restarts without --sandbox
        agy.connect(access_mode="full-access", cwd=str(tmp_path))
        assert "--sandbox" not in json.loads(argv_file.read_text(encoding="utf-8"))
    finally:
        agy.close()

    # 2. OpenCode preset: _meta.steering.supported == True -> supports_mid_turn_steering True!
    oc = AcpAdapter(
        "opencode",
        command=[str(fake)],
        env={"FAKE_ACP_MODE": "opencode_like"},
    )
    try:
        caps_oc = oc.connect(access_mode="read-only", cwd=str(tmp_path))
        assert caps_oc["supports_mid_turn_steering"] is True
        assert caps_oc["supports_fork_session"] is True
        assert registry.capabilities_for("opencode").warm_followup is True  # declared by the driver
        steer_res = oc.steer_turn("focus on tests", session_id="sess_oc_1")
        assert steer_res["ok"] is True and steer_res["outcome"] == "injected"
        with pytest.raises(RuntimeError, match="noRunningTurn"):
            oc.steer_turn("too late", session_id="sess_oc_idle")
    finally:
        oc.close()


def test_acp_missing_load_session_fallback_and_strict_resume(tmp_path):
    fake = _write_fake_acp_server(tmp_path, "fake_acp_min", FAKE_ACP_SERVER_SCRIPT)
    log_file = tmp_path / "min_rpc.jsonl"
    adapter = AcpAdapter(
        "custom_min",
        command=[str(fake)],
        env={"FAKE_ACP_MODE": "minimal_no_load", "FAKE_ACP_LOG": str(log_file)},
    )
    try:
        # Strict resume MUST raise SessionResumeError without sending session/load or session/resume
        with pytest.raises(SessionResumeError):
            adapter.run_turn("hi", access_mode="full-access", workspace_path=str(tmp_path), session_id="stale_123", strict_resume=True)

        # Non-strict resume cleanly falls back to session/new without crashing!
        bound: List[tuple] = []
        res = adapter.run_turn(
            "hello fresh", access_mode="full-access",
            workspace_path=str(tmp_path),
            session_id="stale_123",
            strict_resume=False,
            on_session_bound=lambda sid, tr: bound.append((sid, tr)),
        )
        assert res["session_id"] == "sess_new_1"
        assert res["session_recreated"] is True
        assert bound == [("sess_new_1", "acp_stdio:custom_min")]
        assert "ECHO:sess_new_1:hello fresh" in res["response"]

        methods = [json.loads(ln).get("method") for ln in log_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
        assert "session/load" not in methods
        assert "session/resume" not in methods
        assert "session/new" in methods
    finally:
        adapter.close()

    # Server advertising ONLY sessionCapabilities.resume (loadSession=False) calls session/resume!
    log_resume = tmp_path / "resume_rpc.jsonl"
    adapter_res = AcpAdapter(
        "custom_resume",
        command=[str(fake)],
        env={"FAKE_ACP_MODE": "resume_only", "FAKE_ACP_LOG": str(log_resume)},
    )
    try:
        res2 = adapter_res.run_turn("continue", access_mode="full-access", workspace_path=str(tmp_path), session_id="existing_42")
        assert res2["session_id"] == "existing_42"
        assert res2["session_recreated"] is False
        methods2 = [json.loads(ln).get("method") for ln in log_resume.read_text(encoding="utf-8").splitlines() if ln.strip()]
        assert "session/resume" in methods2
        assert "session/load" not in methods2

        with pytest.raises(SessionResumeError):
            adapter_res.run_turn("continue", access_mode="full-access", workspace_path=str(tmp_path), session_id="missing_sess")
    finally:
        adapter_res.close()


def test_acp_streaming_updates_and_dynamic_available_commands(tmp_path):
    fake = _write_fake_acp_server(tmp_path, "fake_acp_hermes", FAKE_ACP_SERVER_SCRIPT)
    cmd_updates: List[List[Dict[str, Any]]] = []
    deltas: List[str] = []
    thoughts: List[str] = []
    statuses: List[str] = []
    order: List[str] = []

    adapter = AcpAdapter(
        "hermes_acp",
        command=[str(fake)],
        env={"FAKE_ACP_MODE": "hermes_commands"},
        on_commands_updated=lambda cmds: cmd_updates.append(cmds),
    )
    try:
        caps_before = adapter.connect(access_mode="read-only", cwd=str(tmp_path))
        # Hermes ACP MUST NOT hardcode commands before available_commands_update arrives!
        assert caps_before["available_commands"] == []

        turn_cmds: List[List[Dict[str, Any]]] = []
        res = adapter.run_turn(
            "STREAM_RICH", access_mode="full-access",
            workspace_path=str(tmp_path),
            on_session_bound=lambda sid, tr: order.append(f"bound:{sid}"),
            on_context_delivered=lambda: order.append("delivered"),
            on_delta=lambda full, _chunk: deltas.append(full),
            on_thinking=lambda full, _chunk: thoughts.append(full),
            on_status=lambda st: statuses.append(st),
            on_commands_updated=lambda cmds: turn_cmds.append(cmds),
        )
        assert res["response"] == "Hello from ACP!"
        assert res["thinking"] == "Inspecting files..."
        assert res["prompt_delivered"] is True
        assert order == ["bound:sess_new_1", "delivered"]
        assert deltas[-1] == "Hello from ACP!"
        assert thoughts[-1] == "Inspecting files..."
        assert any("Read README.md" in s for s in statuses)
        assert res["plan"] == [{"content": "Step 1", "status": "completed"}]
        assert len(res["tool_calls"]) == 1
        assert res["tool_calls"][0]["status"] == "completed"

        # Dynamic command updates: first from session/new ("status", "compact"), then during turn ("review")
        assert len(cmd_updates) >= 2
        assert [c["name"] for c in cmd_updates[0]] == ["status", "compact"]
        assert [c["name"] for c in turn_cmds[-1]] == ["review"]
        assert [c["name"] for c in adapter.capabilities()["available_commands"]] == ["review"]
    finally:
        adapter.close()


def test_acp_permission_bridge_approve_deny_cancel_timeout_disabled(tmp_path):
    fake = _write_fake_acp_server(tmp_path, "fake_acp_perm", FAKE_ACP_SERVER_SCRIPT)
    target_file = tmp_path / "src" / "app.py"
    target_file.parent.mkdir(parents=True, exist_ok=True)
    target_file.write_text("x = 1\n", encoding="utf-8")

    edit_spec = {
        "toolCall": {
            "toolCallId": "call_edit_1",
            "title": "Edit src/app.py",
            "kind": "edit",
            "locations": [{"path": str(target_file)}],
            "rawInput": {"path": str(target_file)},
        }
    }

    adapter = AcpAdapter("agy_acp", command=[str(fake)], approval_bridge_enabled=True)
    try:
        # 1. Approve -> selected + optionId
        seen_reqs: List[Dict[str, Any]] = []
        deltas_seen: List[str] = []

        def _approve(req: Dict[str, Any]) -> Dict[str, Any]:
            seen_reqs.append(req)
            # Wait briefly to prove reader thread keeps streaming while worker thread handles permission
            time.sleep(0.05)
            return {"decision": "approve"}

        res_ok = adapter.run_turn(
            "PERM_TEST:" + json.dumps(edit_spec),
            workspace_path=str(tmp_path),
            access_mode="full-access",
            on_permission_request=_approve,
            on_delta=lambda full, _: deltas_seen.append(full),
        )
        assert len(seen_reqs) == 1
        assert seen_reqs[0]["method"] == "session/request_permission"
        assert "waiting-perm|" in res_ok["response"]
        outcome_ok = json.loads(res_ok["response"].split("waiting-perm|", 1)[1])
        assert outcome_ok == {"optionId": "allow-once", "outcome": "selected"}

        # 2. Deny -> cancelled (fail-closed)
        res_deny = adapter.run_turn(
            "PERM_TEST:" + json.dumps(edit_spec),
            workspace_path=str(tmp_path),
            access_mode="full-access",
            on_permission_request=lambda _req: {"decision": "deny"},
        )
        outcome_deny = json.loads(res_deny["response"].split("waiting-perm|", 1)[1])
        assert outcome_deny == {"outcome": "cancelled"}

        # 3. Cancel -> cancelled (fail-closed)
        res_cancel = adapter.run_turn(
            "PERM_TEST:" + json.dumps(edit_spec),
            workspace_path=str(tmp_path),
            access_mode="full-access",
            on_permission_request=lambda _req: {"decision": "cancel"},
        )
        outcome_cancel = json.loads(res_cancel["response"].split("waiting-perm|", 1)[1])
        assert outcome_cancel == {"outcome": "cancelled"}

        # 4. Timeout -> cancelled (fail-closed)
        t0 = time.monotonic()
        res_to = adapter.run_turn(
            "PERM_TEST:" + json.dumps(edit_spec),
            workspace_path=str(tmp_path),
            access_mode="full-access",
            permission_timeout=0.15,
            on_permission_request=lambda _req: (time.sleep(2.0) or {"decision": "approve"}),
        )
        elapsed = time.monotonic() - t0
        assert elapsed < 1.5
        outcome_to = json.loads(res_to["response"].split("waiting-perm|", 1)[1])
        assert outcome_to == {"outcome": "cancelled"}

        # 5. Disabled approval bridge in full-access -> fail-closed cancelled without calling callback
        adapter.set_approval_bridge_enabled(False)
        called = []
        res_dis = adapter.run_turn(
            "PERM_TEST:" + json.dumps(edit_spec),
            workspace_path=str(tmp_path),
            access_mode="full-access",
            on_permission_request=lambda req: (called.append(req) or {"decision": "approve"}),
        )
        assert called == []
        outcome_dis = json.loads(res_dis["response"].split("waiting-perm|", 1)[1])
        assert outcome_dis == {"outcome": "cancelled"}
    finally:
        adapter.close()


def test_acp_read_only_auto_denies_write_execute_mcp(tmp_path, monkeypatch):
    fake = _write_fake_acp_server(tmp_path, "fake_acp_ro", FAKE_ACP_SERVER_SCRIPT)
    monkeypatch.setattr("concile.providers.acp.adapter.resolve_acp_access_policy", lambda *a, **kw: {"blocked": False})
    adapter = AcpAdapter("agy_acp", command=[str(fake)], approval_bridge_enabled=True)
    try:
        callback_invocations: List[Dict[str, Any]] = []

        def _always_approve(req: Dict[str, Any]) -> Dict[str, Any]:
            callback_invocations.append(req)
            return {"decision": "approve"}

        dangerous_specs = [
            {"toolCall": {"title": "Edit README.md", "kind": "edit", "locations": [{"path": str(tmp_path / "README.md")}]}},
            {"toolCall": {"title": "Run shell command", "kind": "execute", "rawInput": {"command": "rm -rf /tmp/x"}}},
            {"toolCall": {"title": "mcp__github__create_issue", "kind": "other", "rawInput": {"repo": "x/y"}}},
        ]
        for spec in dangerous_specs:
            res = adapter.run_turn(
                "PERM_TEST:" + json.dumps(spec),
                workspace_path=str(tmp_path),
                access_mode="read-only",
                on_permission_request=_always_approve,
            )
            outcome = json.loads(res["response"].split("waiting-perm|", 1)[1])
            assert outcome == {"outcome": "cancelled"}
            assert res["permission_events"][-1]["status"] == "auto_denied"

        # User callback MUST NEVER have been prompted for write/shell/MCP in read-only mode!
        assert callback_invocations == []
    finally:
        adapter.close()


def test_acp_workspace_edit_enforces_workspace_boundary(tmp_path, monkeypatch):
    ws = tmp_path / "workspace"
    outside = tmp_path / "workspace2"
    ws.mkdir()
    outside.mkdir()
    secret = outside / "secret.txt"
    secret.write_text("top-secret", encoding="utf-8")
    escape_link = ws / "escape_link"
    escape_link.symlink_to(outside)

    # Direct unit checks for `is_path_within_workspace`
    assert is_path_within_workspace(str(ws / "src" / "main.py"), str(ws)) is True
    assert is_path_within_workspace("src/main.py", str(ws)) is True
    assert is_path_within_workspace(str(secret), str(ws)) is False
    assert is_path_within_workspace(str(ws / ".." / "workspace2" / "secret.txt"), str(ws)) is False
    assert is_path_within_workspace("../workspace2/secret.txt", str(ws)) is False
    assert is_path_within_workspace(str(escape_link / "secret.txt"), str(ws)) is False
    assert is_path_within_workspace(str(ws / "a.py"), "") is False

    # End-to-end ACP permission handler check
    fake = _write_fake_acp_server(tmp_path, "fake_acp_ws", FAKE_ACP_SERVER_SCRIPT)
    monkeypatch.setattr("concile.providers.acp.adapter.resolve_acp_access_policy", lambda *a, **kw: {"blocked": False})
    adapter = AcpAdapter("agy_acp", command=[str(fake)], approval_bridge_enabled=True)
    try:
        forwarded: List[Dict[str, Any]] = []

        def _approve(req: Dict[str, Any]) -> Dict[str, Any]:
            forwarded.append(req)
            return {"decision": "approve"}

        # Escapes (absolute outside, .. traversal, nested traversal, symlink escape) MUST be auto-denied without calling bridge!
        for bad_path in (str(secret), "../workspace2/secret.txt", "sub/../../workspace2/secret.txt", str(escape_link / "secret.txt")):
            spec = {"toolCall": {"title": f"Edit {bad_path}", "kind": "edit", "locations": [{"path": bad_path}]}}
            res = adapter.run_turn(
                "PERM_TEST:" + json.dumps(spec),
                workspace_path=str(ws),
                access_mode="workspace-edit",
                on_permission_request=_approve,
            )
            outcome = json.loads(res["response"].split("waiting-perm|", 1)[1])
            assert outcome == {"outcome": "cancelled"}
            assert res["permission_events"][-1]["reason"] == "outside_workspace"
        assert forwarded == []

        # In-workspace edit IS forwarded to bridge and approved
        good_spec = {"toolCall": {"title": "Edit inside.py", "kind": "edit", "locations": [{"path": str(ws / "inside.py")}]}}
        res_good = adapter.run_turn(
            "PERM_TEST:" + json.dumps(good_spec),
            workspace_path=str(ws),
            access_mode="workspace-edit",
            on_permission_request=_approve,
        )
        outcome_good = json.loads(res_good["response"].split("waiting-perm|", 1)[1])
        assert outcome_good == {"optionId": "allow-once", "outcome": "selected"}
        assert len(forwarded) == 1
    finally:
        adapter.close()


def test_acp_error_cancel_timeout_preserve_partial_text(tmp_path):
    fake = _write_fake_acp_server(tmp_path, "fake_acp_err", FAKE_ACP_SERVER_SCRIPT)
    adapter = AcpAdapter("agy_acp", command=[str(fake)])
    try:
        # 1. Process crash mid-turn preserves partial text & exit_code
        with pytest.raises(TurnExecutionError) as exc_crash:
            adapter.run_turn("CRASH_AFTER_PARTIAL", access_mode="full-access", workspace_path=str(tmp_path), timeout=10)
        assert exc_crash.value.partial_text == "PARTIAL_BEFORE_CRASH"
        assert exc_crash.value.exit_code == 3

        # 2. JSON-RPC error mid-turn preserves partial text
        with pytest.raises(TurnExecutionError) as exc_rpc:
            adapter.run_turn("RPC_ERROR_AFTER_PARTIAL", access_mode="full-access", workspace_path=str(tmp_path), timeout=10)
        assert exc_rpc.value.partial_text == "PARTIAL_BEFORE_RPC_ERR"
        assert "upstream model error" in str(exc_rpc.value)

        # 3. Cancelled stopReason preserves partial text and raises TurnCancelledError
        with pytest.raises(TurnCancelledError) as exc_stop:
            adapter.run_turn("CANCELLED_STOP_REASON", access_mode="full-access", workspace_path=str(tmp_path), timeout=10)
        assert exc_stop.value.partial_text == "PARTIAL_BEFORE_CANCEL"

        # 4. Active cancel(run_key) sends session/cancel and raises TurnCancelledError with partial text
        partial_seen = threading.Event()
        err_box: List[BaseException] = []

        def _worker() -> None:
            try:
                adapter.run_turn(
                    "WAIT_FOR_CANCEL", access_mode="full-access",
                    run_key="room1:agy",
                    workspace_path=str(tmp_path),
                    timeout=10,
                    on_delta=lambda full, _: partial_seen.set() if "PARTIAL_WAITING_CANCEL" in full else None,
                )
            except BaseException as exc:  # noqa: BLE001 - surfaced to the test thread
                err_box.append(exc)

        t = threading.Thread(target=_worker)
        t.start()
        assert partial_seen.wait(timeout=5.0)
        assert adapter.cancel("room1:agy") is True
        t.join(timeout=5.0)
        assert not t.is_alive()
        assert len(err_box) == 1 and isinstance(err_box[0], TurnCancelledError)
        assert err_box[0].partial_text == "PARTIAL_WAITING_CANCEL"

        # 5. Timeout preserves partial text
        with pytest.raises(TurnTimeoutError) as exc_to:
            adapter.run_turn("HANG_TIMEOUT", access_mode="full-access", workspace_path=str(tmp_path), timeout=1, idle_timeout=1)
        assert exc_to.value.partial_text == "PARTIAL_BEFORE_TIMEOUT"
        assert exc_to.value.outcome_unknown is True
    finally:
        adapter.close()


@pytest.mark.parametrize(
    "provider_id,expected_steering",
    [
        ("agy_acp", None),
        ("opencode", True),
    ],
)
def test_acp_live_protocol_conformance_handshake(provider_id, expected_steering, tmp_path):
    """Isolated 0-LLM-token live ACP v1 initialize handshake conformance check."""
    if not find_acp_command(provider_id):
        pytest.skip(f"Local binary for ACP provider `{provider_id}` is not installed")
    from concile.agy_profile import agy_version_supports_prompt_steering
    client = AcpClient(provider_id=provider_id)
    try:
        caps = client.connect(access_mode="read-only", cwd=str(tmp_path), timeout=15.0)
        assert caps["protocol_version"] == 1
        assert isinstance(caps["agent_info"], dict) and caps["agent_info"].get("name")
        assert isinstance(caps["agent_capabilities"], dict)
        assert registry.capabilities_for(provider_id).warm_followup is True  # declared by the driver
        exp = agy_version_supports_prompt_steering(caps["agent_info"]) if expected_steering is None else expected_steering
        assert caps["supports_mid_turn_steering"] is exp
    finally:
        client.close()


def test_acp_rejects_incompatible_version_and_isolates_concurrent_seat_processes(tmp_path):
    incompatible = FAKE_ACP_SERVER_SCRIPT.replace('"protocolVersion": 1', '"protocolVersion": 2')
    bad = AcpAdapter("hermes_acp", command=[str(_write_fake_acp_server(tmp_path, "v2", incompatible))])
    try:
        with pytest.raises(ValueError, match="protocol version"):
            bad.connect(access_mode="full-access", cwd=str(tmp_path))
        assert not bad.capabilities()["connected"]
    finally:
        bad.close()

    adapter = AcpAdapter("hermes_acp", command=[str(_write_fake_acp_server(tmp_path, "v1", FAKE_ACP_SERVER_SCRIPT))])
    waiting = threading.Event()
    failures = []

    def wait_turn():
        try:
            adapter.run_turn("WAIT_FOR_CANCEL", workspace_path=str(tmp_path), access_mode="full-access",
                             run_key="room:a", timeout=8, on_delta=lambda *_: waiting.set())
        except Exception as exc:  # noqa: BLE001 - surfaced to the test thread
            failures.append(exc)

    thread = threading.Thread(target=wait_turn)
    thread.start()
    try:
        assert waiting.wait(4)
        with pytest.raises(TurnTimeoutError):
            adapter.run_turn("HANG_TIMEOUT", workspace_path=str(tmp_path), access_mode="full-access",
                             run_key="room:b", timeout=1)
        assert thread.is_alive()
        assert adapter.cancel("room:a")
        thread.join(4)
        assert not thread.is_alive()
        assert len(failures) == 1 and isinstance(failures[0], TurnCancelledError)
    finally:
        adapter.close()
        thread.join(4)


# --------------------------------------------------------------------------- task 3F: flavors, transport, native sessions


# A minimal agent whose `initialize` names `FAKE_AGENT_NAME`; its reply goes on after the prompt settled.
_LATE_OUTPUT_AGENT = r"""
import json, os, sys
NAME = os.environ.get("FAKE_AGENT_NAME", "hermes-agent")
VERSION = os.environ.get("FAKE_AGENT_VERSION", "0.22.5")

def send(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()

for raw in sys.stdin:
    if not raw.strip():
        continue
    msg = json.loads(raw)
    method, mid, params = msg.get("method"), msg.get("id"), msg.get("params") or {}
    if method == "initialize":
        send({"jsonrpc": "2.0", "id": mid, "result": {"protocolVersion": 1, "agentCapabilities": {},
                                                      "agentInfo": {"name": NAME, "version": VERSION}}})
    elif method == "session/new":
        send({"jsonrpc": "2.0", "id": mid, "result": {"sessionId": "ses_late"}})
    elif method == "session/prompt":
        sid = params["sessionId"]

        def update(body):
            send({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": sid, "update": body}})

        update({"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "Started."}})
        send({"jsonrpc": "2.0", "id": mid, "result": {"stopReason": "end_turn"}})
        update({"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "Background done."}})
        update({"sessionUpdate": "usage_update", "used": 42, "size": 1000})
"""


def test_flavor_table_hooks_and_detection_live_in_one_place():
    hermes, agy, opencode, generic = (ACP_FLAVORS[n] for n in ("hermes", "agy", "opencode", "generic"))
    # Hermes is recognised by its `initialize` answer, not by a configuration name.
    assert acp_flavors.runtime_flavor(ACP_FLAVORS, generic, {"name": "hermes-agent", "version": "0.22.5"}) is hermes
    assert acp_flavors.runtime_flavor(ACP_FLAVORS, opencode, {"name": "Antigravity ACP Server"}) is agy
    assert acp_flavors.runtime_flavor(ACP_FLAVORS, generic, {"name": "OpenCode"}) is opencode
    assert acp_flavors.runtime_flavor(ACP_FLAVORS, hermes, {"name": "my-agent"}) is hermes  # configured flavor
    assert acp_flavors.runtime_flavor(ACP_FLAVORS, generic, None) is generic
    # Steering transport per flavor and `initialize` result.
    assert acp_flavors.negotiate_steering(agy, {"agentInfo": {"name": "Antigravity", "version": "1.5.2"}}, {}) == "prompt"
    assert acp_flavors.negotiate_steering(agy, {"agentInfo": {"name": "Antigravity", "version": "1.4.9"}}, {}) == ""
    meta = {"_meta": {"steering": {"supported": True}}}
    assert acp_flavors.negotiate_steering(generic, meta, {}) == "extension"
    assert acp_flavors.negotiate_steering(hermes, {}, meta) == "extension"
    assert acp_flavors.negotiate_steering(generic, {"agentInfo": {"name": "Antigravity", "version": "9.0.0"}}, {}) == ""
    # Post-settle continuations are a flavor flag (the former provider-id table).
    assert {f.adapter_id for f in ACP_FLAVORS.values() if f.post_settle_continuation} == {"agy_acp", "hermes_acp"}
    assert agy.resume_methods == ("session/resume", "session/load") and generic.resume_methods[0] == "session/load"
    assert acp_flavors.split_model_effort(agy, "gemini-4-neon-high", None) == ("gemini-4-neon", "high")
    assert acp_flavors.split_model_effort(generic, "my-model-high", "max") == ("my-model-high", "xhigh")
    assert opencode.cli_models_argv == ("models",) and not generic.command and agy.sandbox_flag == "--sandbox"
    with pytest.raises(ValueError, match="steering"):
        acp_flavors.AcpFlavor("x", "X", "", "", frozenset(), "", "never", False, False, False, False, steering="carrier")
    with pytest.raises(ValueError, match="reply_end_updates"):
        acp_flavors.AcpFlavor("x", "X", "", "", frozenset(), "", "never", False, True, False, False)


def test_initialize_detection_gives_a_generic_hermes_agent_its_continuations(tmp_path):
    fake = _write_fake_acp_server(tmp_path, "late_agent", _LATE_OUTPUT_AGENT)
    delivered: List[Dict[str, Any]] = []
    client = AcpClient(provider_id="my-hermes", command=[str(fake)], flavor="generic", on_continuation=delivered.append,
                       env={"FAKE_AGENT_NAME": "hermes-agent"})
    try:
        assert client.flavor.name == "generic"  # before `initialize`
        res = client.run_turn("index", workspace_path=str(tmp_path), access_mode="full-access", timeout=10)
        assert client.flavor.name == "hermes" and res["response"] == "Started."
    finally:
        client.close()  # drains the session lane: the late reply is handled before close returns
    assert [(d["response"], d["end_reason"], d["session_id"]) for d in delivered] == [
        ("Background done.", "usage_update", "ses_late")]
    assert delivered[0]["usage"]["used"] == 42 and delivered[0]["transport"] == "acp_stdio:my-hermes"


def test_unknown_agent_keeps_the_generic_flavor_and_drops_late_output(tmp_path):
    fake = _write_fake_acp_server(tmp_path, "late_agent", _LATE_OUTPUT_AGENT)
    delivered: List[Dict[str, Any]] = []
    client = AcpClient(provider_id="my-agent", command=[str(fake)], flavor="generic", on_continuation=delivered.append,
                       env={"FAKE_AGENT_NAME": "my-agent"})
    try:
        res = client.run_turn("index", workspace_path=str(tmp_path), access_mode="full-access", timeout=10)
        assert client.flavor.name == "generic" and res["response"] == "Started."
    finally:
        client.close()
    assert delivered == []


def test_antigravity_agent_behind_another_flavor_steers_with_prompt(tmp_path):
    fake = _write_fake_acp_server(tmp_path, "agy_like", _LATE_OUTPUT_AGENT)
    client = AcpClient(provider_id="opencode", command=[str(fake)],
                       env={"FAKE_AGENT_NAME": "Antigravity", "FAKE_AGENT_VERSION": "1.5.2"})
    try:
        caps = client.connect(access_mode="full-access", cwd=str(tmp_path))
        assert client.flavor.name == "agy" and caps["supports_mid_turn_steering"] is True
        with pytest.raises(RuntimeError, match="No active ACP"):
            client.steer_session("ses_late", "too late")  # prompt steering needs a running turn
    finally:
        client.close()
    assert not client.is_connected() and client.flavor.name == "opencode"  # the handshake state left with the process


def test_agent_exit_fails_the_pending_request_and_retires_the_connection(tmp_path, monkeypatch):
    """The shared transport owns the reader: an agent that dies mid-request fails it (never hangs) and the
    client retires the connection (the transport's stream-failure logging is covered in its own tests)."""
    from concile.providers.transport.rpc_connection import CONNECTION_CLOSED, RpcConnectionClosed

    fake = _write_fake_acp_server(tmp_path, "dies", 'import sys\nsys.stdin.readline()\nprint("{not json")\nsys.exit(4)\n')
    client = AcpClient(provider_id="opencode", command=[str(fake)])
    with pytest.raises(RpcConnectionClosed) as exc_info:
        client.connect(access_mode="full-access", cwd=str(tmp_path), timeout=5)
    assert exc_info.value.code == CONNECTION_CLOSED and exc_info.value.exit_code == 4
    assert not client.is_connected() and client._proc is None


class _ScriptedAcpAdapter:
    """Bound-adapter stand-in: plays a turn through the `AcpAdapter.run_turn` callbacks."""

    def __init__(self, script: Any) -> None:
        self.script = script
        self.calls: List[Dict[str, Any]] = []

    def run_turn(self, prompt: str, **kw: Any) -> Dict[str, Any]:
        self.calls.append({"prompt": prompt, **kw})
        return self.script(kw)

    def capabilities(self) -> Dict[str, Any]:
        return {}

    def cancel(self, run_key: str) -> bool:
        return True


def _acp_turn(**kw: Any) -> TurnInput:
    base = dict(room_id="r", seat="s", run_id="run", run_key="r:s", prompt="hi", workspace_path="/tmp",
                access_mode="full-access", native_session_id="ses_1")
    base.update(kw)
    return TurnInput(**base)


def test_acp_instances_open_native_sessions_with_declared_capabilities():
    assert isinstance(registry.DRIVERS["acp"], AcpProviderDriver)
    answers: List[Dict[str, Any]] = []

    def script(kw):
        kw["on_session_bound"]("ses_1", "acp_stdio:hermes_acp")
        kw["on_delta"]("Hello", "Hello")
        answers.append(kw["on_permission_request"]({"kind": "user_input", "method": "elicitation/create"}))
        return {"response": "Hello", "usage": {"inputTokens": 3, "outputTokens": 4, "used": 9}}

    adapter = _ScriptedAcpAdapter(script)  # capabilities are declared by the driver
    inst = registry.build_instance(default_instance_spec("hermes_acp"), adapter=adapter)
    assert isinstance(inst, Instance) and inst.capabilities == registry.capabilities_for("hermes_acp")
    assert inst.capabilities.timeout_policy.progress_deadline is True
    session = inst.open_session(SeatRef("r", "s"))
    assert isinstance(session, AcpSeatSession)
    assert registry.turn_extras(inst, session.caps, {"session_command": "review"}) == {
        "required_command": "review", "strict_resume": True}
    assert registry.access_policy(inst, "read-only", approval_bridge_enabled=True)["blocked"] is True

    events: List[Any] = []

    def emit(event: Any) -> None:
        events.append(event)
        if isinstance(event, RuntimeRequest):
            threading.Thread(target=session.respond, args=(event.request_id, "submit"),
                             kwargs={"answers": {"name": "x"}}).start()

    session.start_turn(_acp_turn(interactive_requests=True, max_timeout_s=0, extras={"strict_resume": True}), emit)
    assert [type(e) for e in events] == [TurnStarted, SessionBound, TextSnapshot, RuntimeRequest,
                                         RuntimeRequestResolved, UsageReport, TurnTerminal]
    assert events[3].kind == "user_input" and answers == [{"decision": "submit", "answers": {"name": "x"}}]
    assert events[-1].status == "completed" and events[5].usage.input_tokens == 3
    (call,) = adapter.calls
    assert call["session_id"] == "ses_1" and call["max_timeout"] == 0 and call["strict_resume"] is True
    assert "effort" not in call and "mcp_profile" not in call
    with pytest.raises(ValueError, match="unsupported turn extras"):
        session.start_turn(_acp_turn(extras={"agent": "x"}), events.append)


def test_custom_generic_acp_instance_runs_end_to_end(tmp_path, monkeypatch):
    """A user-configured ACP agent (`driver=acp`, `flavor=generic`, own command and args, env overlay) runs a
    seat turn through the orchestrator, the registry and the native ACP session against a fake agent."""
    monkeypatch.setenv("CONCILE_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("CONCILE_LANG", "en")
    fake = _write_fake_acp_server(tmp_path, "my_acp_agent", FAKE_ACP_SERVER_SCRIPT)
    argv_file, rpc_log = tmp_path / "argv.json", tmp_path / "rpc.jsonl"
    workspace = tmp_path / "ws"
    workspace.mkdir()
    log = EventLog(db_path=tmp_path / "concile.db")
    orch = ConcileOrchestrator(event_log=log)
    try:
        orch.save_provider_instance(
            instance_id="my-agent", driver="acp", label="My ACP agent",
            config={"flavor": "generic", "command": str(fake), "args": ["--acp", "--quiet"]},
            env=[{"name": "FAKE_ACP_MODE", "value": "minimal_no_load"}, {"name": "FAKE_ACP_ARGV", "value": str(argv_file)},
                 {"name": "FAKE_ACP_LOG", "value": str(rpc_log)}])
        inst = orch.instances.instance("my-agent")
        assert isinstance(inst, Instance) and isinstance(inst.driver, AcpProviderDriver)
        assert isinstance(inst.adapter, AcpAdapter) and inst.adapter.flavor.name == "generic"
        assert inst.capabilities.post_settle_continuation is False and inst.capabilities.transport == "acp"
        assert inst.driver.probe(inst.spec).status == "ready"  # custom agents are not version-rated
        room = log.create_room(title="Custom ACP", workspace_path=str(workspace), seat_configs=[
            {"handle": "mine", "label": "Mine", "provider": "acp", "instance": "my-agent", "model": "",
             "effort": "medium", "access_mode": "full-access", "enabled": True}])
        out = orch.send_message(SendRequest(room_id=room["room_id"], prompt="@mine hello custom agent", wait_seconds=30))
        deadline = time.monotonic() + 15
        while log.get_run(out["run_id"])["status"] == "running" and time.monotonic() < deadline:
            time.sleep(0.05)
        assert log.get_run(out["run_id"])["status"] == "completed"
        replies = [e for e in log.list_events(room["room_id"]) if e["author_seat"] == "mine"]
        assert replies and replies[-1]["kind"] == "proposal" and replies[-1]["content"].startswith("ECHO:sess_new_1:")
        assert json.loads(argv_file.read_text(encoding="utf-8")) == ["--acp", "--quiet"]
        sess = log.get_seat_session(room["room_id"], "mine")
        assert sess["external_thread_id"] == "sess_new_1" and sess["transport"] == "acp_stdio:my-agent"
        methods = [json.loads(line).get("method") for line in rpc_log.read_text(encoding="utf-8").splitlines()]
        assert methods[:3] == ["initialize", "session/new", "session/prompt"]
    finally:
        orch.close()
        log.close()


# --------------------------------------------------------------------------- provider review 6.1: failures, stop reasons,
# Stop before the prompt, continuations in the session pool


def test_agent_death_after_tool_call_is_outcome_unknown_whatever_its_stderr_says(tmp_path):
    """An agent that dies after it worked on the prompt (a completed edit) left an unknown outcome: its `429` stderr
    must not make the failure a clean, retryable usage-limit end. Dying before any output keeps the known outcome."""
    from concile.providers.failure import classify_failure

    fake = _write_fake_acp_server(tmp_path, "fake_acp_429", FAKE_ACP_SERVER_SCRIPT)
    adapter = AcpAdapter("agy_acp", command=[str(fake)])
    opts = dict(access_mode="full-access", workspace_path=str(tmp_path), timeout=10)
    try:
        with pytest.raises(TurnExecutionError) as after_tool:
            adapter.run_turn("CRASH_AFTER_TOOL_429", **opts)
        assert after_tool.value.outcome_unknown is True and after_tool.value.exit_code == 1
        assert after_tool.value.pause_autopilot
        assert "429 Too Many Requests" in str(after_tool.value)  # the stderr tail stays in the message
        failure = classify_failure(after_tool.value)
        assert failure.cls == "outcome_unknown" and failure.retryable is False

        with pytest.raises(TurnExecutionError) as before_output:
            adapter.run_turn("CRASH_BEFORE_OUTPUT_429", **opts)
        assert before_output.value.outcome_unknown is False and not before_output.value.pause_autopilot
        assert classify_failure(before_output.value).cls == "usage_limit"
    finally:
        adapter.close()


def test_remote_error_data_details_reach_the_failure_text_redacted_and_bounded(tmp_path):
    """ACP SDKs answer `Internal error` and carry the cause in `error.data.details`: it is part of the failure
    text (redacted, strings only), so the shared classifier sees the usage limit."""
    from concile.providers.failure import classify_failure

    fake = _write_fake_acp_server(tmp_path, "fake_acp_data", FAKE_ACP_SERVER_SCRIPT)
    adapter = AcpAdapter("agy_acp", command=[str(fake)])
    try:
        with pytest.raises(TurnExecutionError) as exc_info:
            adapter.run_turn("RPC_ERROR_DATA", access_mode="full-access", workspace_path=str(tmp_path), timeout=10)
    finally:
        adapter.close()
    message = str(exc_info.value)
    assert message.startswith("ACP (agy_acp) turn failed: Internal error: You have hit your usage limit")
    assert "sk-ant-api03" not in message and "<REDACTED>" in message
    assert "31337" not in message and "ignored field" not in message  # non-string / other `data` fields stay out
    assert classify_failure(exc_info.value).cls == "usage_limit"

    from concile.providers.acp import wire
    assert wire.remote_error_text("Internal error", {"details": "x" * 2000}) == "Internal error: " + "x" * wire.ERROR_DATA_CHARS
    assert wire.remote_error_text("Internal error", {"message": "Internal error"}) == "Internal error"
    assert wire.remote_error_text("boom", ["not", "a", "mapping"]) == "boom"


def test_refusal_fails_the_turn_and_truncated_answers_complete_marked_incomplete(tmp_path):
    from concile.i18n import error_text, t
    from concile.providers.failure import classify_failure

    fake = _write_fake_acp_server(tmp_path, "fake_acp_stop", FAKE_ACP_SERVER_SCRIPT)
    adapter = AcpAdapter("agy_acp", command=[str(fake)])
    opts = dict(access_mode="full-access", workspace_path=str(tmp_path), timeout=10)
    try:
        with pytest.raises(TurnExecutionError) as refused:
            adapter.run_turn("STOP_REASON:refusal", **opts)
        exc = refused.value
        assert getattr(exc, "i18n_key", "") == "provider.refusal" and exc.partial_text == "PARTIAL_refusal"
        assert exc.thread_id == "sess_new_1" and exc.outcome_unknown is False
        assert str(exc) == t("provider.refusal", "en", provider="ACP (agy_acp)")
        assert error_text(exc, "de") == t("provider.refusal", "de", provider="ACP (agy_acp)") != str(exc)
        failure = classify_failure(exc)
        assert failure.cls == "provider_error" and failure.retryable is False

        for reason in ("max_tokens", "max_turn_requests"):
            out = adapter.run_turn(f"STOP_REASON:{reason}", **opts)
            note = t(f"provider.incomplete.{reason}", "en", provider="ACP (agy_acp)")
            assert out["stop_reason"] == reason and out["incomplete"] is True
            assert out["response"] == f"PARTIAL_{reason}\n\n{note}"
        assert "incomplete" not in adapter.run_turn("plain", **opts)  # `end_turn`: no marker
    finally:
        adapter.close()


def test_reset_warm_session_retires_the_seat_client_and_the_next_turn_spawns_a_fresh_one(tmp_path):
    """A `broken` turn retires the seat's warm state (`SeatSession.reset_warm_session`): the ACP seat session
    discards the seat's pooled `AcpClient` (closed now, it is idle), so the next turn of the seat starts a fresh
    agent process; other seats keep their clients."""
    fake = _write_fake_acp_server(tmp_path, "fake_acp_reset", FAKE_ACP_SERVER_SCRIPT)
    adapter = AcpAdapter("agy_acp", command=[str(fake)])
    session = registry.build_instance(default_instance_spec("hermes_acp"), adapter=adapter).open_session(
        SeatRef("room", "seat"))
    assert isinstance(session, AcpSeatSession)
    opts = dict(access_mode="full-access", workspace_path=str(tmp_path), timeout=10)
    try:
        adapter.run_turn("first", run_key="room:seat", **opts)
        adapter.run_turn("other seat", run_key="room:other", **opts)
        old, other = adapter._seat_clients.peek("room:seat"), adapter._seat_clients.peek("room:other")
        assert old is not None and old.is_connected() and other is not None
        old_pid = old._proc.pid
        session.reset_warm_session("room:seat")
        assert adapter._seat_clients.peek("room:seat") is None and not old.is_connected()
        assert adapter._seat_clients.peek("room:other") is other and other.is_connected()
        out = adapter.run_turn("second", run_key="room:seat", **opts)
        fresh = adapter._seat_clients.peek("room:seat")
        assert out["response"].endswith(":second") and fresh is not None and fresh is not old
        assert fresh._proc.pid != old_pid
        session.reset_warm_session("")  # no seat key: nothing to retire
        assert adapter._seat_clients.peek("room:seat") is fresh
    finally:
        adapter.close()


def test_stop_during_spawn_reaps_child_without_initializing_and_allows_next_turn(tmp_path, monkeypatch):
    """Stop after the process exists but before the connection is visible to abort_connect()."""
    fake = _write_fake_acp_server(tmp_path, "fake_acp_spawn", FAKE_ACP_SERVER_SCRIPT)
    log = tmp_path / "rpc.jsonl"
    adapter = AcpAdapter("agy_acp", command=[str(fake)], env={"FAKE_ACP_LOG": str(log)})
    opts = dict(run_key="room:seat", access_mode="full-access", workspace_path=str(tmp_path), timeout=10)
    init = JsonRpcConnection.__init__
    children = []
    cancelled = []

    def stop_before_registration(self, proc, *args, **kwargs):
        init(self, proc, *args, **kwargs)
        children.append(proc)
        cancelled.append(adapter.cancel("room:seat"))

    try:
        with monkeypatch.context() as patch:
            patch.setattr(JsonRpcConnection, "__init__", stop_before_registration)
            with pytest.raises(TurnCancelledError):
                adapter.run_turn("must not initialize", **opts)
        assert cancelled == [True]
        assert not log.exists() or not log.read_text(encoding="utf-8")
        assert children[0].poll() is not None
        assert adapter.run_turn("after stop", **opts)["response"] == "ECHO:sess_new_1:after stop"
    finally:
        adapter.close()


def test_stop_between_session_bound_and_prompt_cancels_before_the_prompt_is_sent(tmp_path):
    """A Stop that lands after `on_session_bound` but before the prompt is registered (model selection) is kept
    and refuses the prompt; the next turn of the seat runs normally."""
    fake = _write_fake_acp_server(tmp_path, "fake_acp_stop_window", FAKE_ACP_SERVER_SCRIPT)
    log = tmp_path / "rpc.jsonl"
    adapter = AcpAdapter("agy_acp", command=[str(fake)], env={"FAKE_ACP_LOG": str(log)})
    cancelled: List[bool] = []
    opts = dict(run_key="room:seat", access_mode="full-access", workspace_path=str(tmp_path), timeout=10)
    try:
        with pytest.raises(TurnCancelledError) as exc_info:
            adapter.run_turn("must not be sent", on_session_bound=lambda *_a: cancelled.append(adapter.cancel("room:seat")),
                             **opts)
        assert cancelled == [True] and exc_info.value.thread_id == "sess_new_1"
        methods = [json.loads(line).get("method") for line in log.read_text(encoding="utf-8").splitlines()]
        assert "session/prompt" not in methods
        out = adapter.run_turn("after stop", session_id="sess_new_1", **opts)
        assert out["response"] == "ECHO:sess_new_1:after stop"
        assert adapter.cancel("room:seat") is False  # nothing running: a Stop is not kept for a later turn
    finally:
        adapter.close()


_STREAMING_CONTINUATION_AGENT = r"""
import json, os, sys, threading, time
GATE = os.environ["FAKE_GATE"]

def send(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()

def update(sid, body):
    send({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": sid, "update": body}})

def background(sid):
    i = 0
    while not os.path.exists(GATE):
        update(sid, {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": f"bg{i} "}})
        i += 1
        time.sleep(0.03)
    update(sid, {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "done"}})
    update(sid, {"sessionUpdate": "usage_update", "used": 7, "size": 100})

for raw in sys.stdin:
    if not raw.strip():
        continue
    msg = json.loads(raw)
    method, mid, params = msg.get("method"), msg.get("id"), msg.get("params") or {}
    if method == "initialize":
        send({"jsonrpc": "2.0", "id": mid, "result": {"protocolVersion": 1, "agentCapabilities": {},
                                                      "agentInfo": {"name": "hermes-agent", "version": "0.22.5"}}})
    elif method == "session/new":
        send({"jsonrpc": "2.0", "id": mid, "result": {"sessionId": "ses_bg"}})
    elif method == "session/prompt":
        sid = params["sessionId"]
        update(sid, {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "Started."}})
        send({"jsonrpc": "2.0", "id": mid, "result": {"stopReason": "end_turn"}})
        threading.Thread(target=background, args=(sid,), daemon=True).start()
"""


def test_pool_ttl_never_closes_a_seat_client_while_its_continuation_streams(tmp_path):
    """After the turn released its lease, a post-settle continuation keeps the seat client working: the pool's
    `busy` hook keeps the TTL reaper (and LRU / budget) off it, every continuation update touches its entry, and
    the continuation is delivered whole (`usage_update`), not cut by `connection_closed`."""
    from concile.providers.pool import PoolConfig, SessionPool

    gate = tmp_path / "gate"
    fake = _write_fake_acp_server(tmp_path, "bg_agent", _STREAMING_CONTINUATION_AGENT)
    pool = SessionPool(PoolConfig(idle_ttl_s=0.1))
    delivered: List[Dict[str, Any]] = []
    done = threading.Event()
    adapter = AcpAdapter("my-hermes", command=[str(fake)], flavor="generic", env={"FAKE_GATE": str(gate)},
                         on_continuation=lambda ev: (delivered.append(ev), done.set()))
    pool.adopt(adapter)
    touches: List[str] = []
    real_touch = adapter._seat_clients.touch
    adapter._seat_clients.touch = lambda key: (touches.append(key), real_touch(key))  # type: ignore[method-assign]
    try:
        res = adapter.run_turn("index", run_key="room:hermes", workspace_path=str(tmp_path), access_mode="full-access",
                               timeout=10)
        client = adapter._seat_clients.peek("room:hermes")
        assert res["response"] == "Started." and client is not None and client.flavor.name == "hermes"
        deadline = time.monotonic() + 5
        while not client.has_open_continuation() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert client.has_open_continuation() and pool.metrics()["in_use"] == 0  # unleased, but working
        time.sleep(0.6)  # six TTLs
        assert client.is_connected() and pool.metrics()["evictions"]["ttl"] == 0
        gate.write_text("go", encoding="utf-8")
        assert done.wait(5)
        assert len(touches) >= 10 and set(touches) == {"room:hermes"}
        assert [(d["end_reason"], d["run_key"]) for d in delivered] == [("usage_update", "room:hermes")]
        assert delivered[0]["response"].startswith("bg0 bg1 ") and delivered[0]["response"].endswith("done")
        deadline = time.monotonic() + 5  # done working: now it idles out like any session
        while pool.metrics()["evictions"]["ttl"] == 0 and time.monotonic() < deadline:
            time.sleep(0.02)
        assert pool.metrics()["evictions"]["ttl"] == 1 and adapter._seat_clients.peek("room:hermes") is None
    finally:
        pool.close_all()


@pytest.mark.parametrize("result", [{}, None, [], {"stopReason": "bogus"}, {"stopReason": 1},
                                     {"stopReason": "end_turn", "stop_reason": "cancelled"}])
def test_invalid_prompt_reply_preserves_output_without_continuation(tmp_path, result):
    script = _LATE_OUTPUT_AGENT.replace('{"stopReason": "end_turn"}', repr(result))
    fake = _write_fake_acp_server(tmp_path, "invalid_reply", script)
    late = []
    client = AcpClient(provider_id="my-hermes", command=[str(fake)], flavor="hermes", on_continuation=late.append)
    try:
        with pytest.raises(TurnExecutionError) as error:
            client.run_turn("index", workspace_path=str(tmp_path), access_mode="full-access", timeout=5)
        assert error.value.outcome_unknown and error.value.thread_id == "ses_late"
        assert error.value.pause_autopilot
        assert error.value.partial_text == "Started." and error.value.i18n_key == "provider.invalid_stop"
    finally:
        client.close()
    assert not late


def test_usage_does_not_confirm_delivery_of_malformed_reply(tmp_path):
    script = _LATE_OUTPUT_AGENT.replace('{"stopReason": "end_turn"}', '{}').replace(
        '{"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "Started."}}',
        '{"sessionUpdate": "usage_update", "used": 1, "size": 1000}')
    fake = _write_fake_acp_server(tmp_path, "empty_reply", script)
    delivered = []
    adapter = AcpAdapter("agy_acp", command=[str(fake)])
    try:
        with pytest.raises(TurnExecutionError) as error:
            adapter.run_turn("empty", access_mode="full-access", workspace_path=str(tmp_path), timeout=5,
                             on_context_delivered=lambda: delivered.append(True))
        assert error.value.outcome_unknown and not delivered
    finally:
        adapter.close()


def test_ongoing_tool_exempts_quiet_autopilot_prompt(tmp_path, monkeypatch):
    from concile.providers.acp import adapter as acp

    monkeypatch.setattr(acp, "_QUIET_PROMPT_LIMIT_S", 0.25)
    monkeypatch.setattr(acp, "_QUIET_WARNING_S", 0.15)
    statuses = []
    script = _LATE_OUTPUT_AGENT.replace('        send({"jsonrpc": "2.0", "id": mid, "result": {"stopReason": "end_turn"}})', '''
        update({"sessionUpdate": "tool_call", "toolCallId": "test", "status": "in_progress"})
        __import__("time").sleep(0.65)
        update({"sessionUpdate": "tool_call_update", "toolCallId": "test", "status": "completed"})
        send({"jsonrpc": "2.0", "id": mid, "result": {"stop_reason": "end_turn"}})''')
    fake = _write_fake_acp_server(tmp_path, "silent_tool", script)
    adapter = AcpAdapter("agy_acp", command=[str(fake)])
    try:
        out = adapter.run_turn("index", access_mode="full-access", workspace_path=str(tmp_path), timeout=5,
                               idle_timeout=0, guard_quiet_prompt=True, on_status=statuses.append)
        assert sum("active tool" in status for status in statuses) == 1
        assert out["stop_reason"] == "end_turn" and out["tool_calls"][0]["status"] == "completed"
    finally:
        adapter.close()
