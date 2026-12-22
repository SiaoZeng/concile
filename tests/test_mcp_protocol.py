"""MCP protocol conformance & transport robustness (SOTA refactor 1.2)."""

from __future__ import annotations

import io
import json
import threading
from pathlib import Path

import pytest

import concile_server
from concile import __version__, jsonrpc
from concile import worker as worker_mod
from concile.event_log import EventLog
from concile.mcp_protocol import (
    APP_URI,
    LATEST_PROTOCOL_VERSION,
    SUPPORTED_PROTOCOL_VERSIONS,
    TOOLS,
    UI_RESOURCE,
    negotiate_protocol_version,
)
from concile.orchestrator import ConcileOrchestrator
from concile.worker import WorkerClient, WorkerServer


@pytest.fixture()
def server(tmp_path):
    log = EventLog(tmp_path / "concile.db")
    orch = ConcileOrchestrator(event_log=log)
    srv = concile_server.ConcileServer(orch)
    try:
        yield srv
    finally:
        orch.close()
        log.close()


@pytest.mark.parametrize(
    "requested,expected",
    [
        ("2025-11-25", "2025-11-25"),
        ("2025-06-18", "2025-06-18"),
        ("2025-03-26", "2025-03-26"),
        ("2024-11-05", "2024-11-05"),
        ("2099-01-01", LATEST_PROTOCOL_VERSION),
        ("", LATEST_PROTOCOL_VERSION),
        (None, LATEST_PROTOCOL_VERSION),
    ],
)
def test_protocol_version_negotiation(requested, expected):
    assert negotiate_protocol_version(requested) == expected


def test_structured_content_versions_are_advertised():
    # `structuredContent` / `outputSchema` exist since 2025-06-18; those versions must be negotiable.
    assert "2025-06-18" in SUPPORTED_PROTOCOL_VERSIONS
    assert SUPPORTED_PROTOCOL_VERSIONS[0] == LATEST_PROTOCOL_VERSION == "2025-11-25"


def test_initialize_reports_version_capabilities_and_instructions(server):
    reply = server.handle_rpc({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}})
    result = reply["result"]
    assert result["protocolVersion"] == "2025-06-18"
    assert result["serverInfo"] == {
        "name": "concile", "title": "Concile", "version": __version__, "icons": UI_RESOURCE["icons"],
    }
    assert "tools" in result["capabilities"] and "resources" in result["capabilities"]
    assert "concile_open" in result["instructions"]


def test_tools_carry_annotations_output_schema_and_app_visibility():
    by_name = {t["name"]: t for t in TOOLS}
    assert by_name["concile_app_state"]["annotations"]["readOnlyHint"] is True
    assert by_name["concile_app_catalog"]["annotations"]["readOnlyHint"] is True
    assert by_name["concile_app_dispatch"]["annotations"]["destructiveHint"] is True
    for name in ("concile_app_state", "concile_app_catalog", "concile_app_dispatch"):
        assert by_name[name]["_meta"]["ui"]["visibility"] == ["app"]
    open_meta = by_name["concile_open"]["_meta"]
    assert open_meta["ui"]["resourceUri"] == APP_URI
    assert {e["type"] for e in open_meta["com.google.antigravity/ui"]["entrypoints"]} == {"global", "aux_pane"}
    for tool in TOOLS:
        assert tool["outputSchema"] == {"type": "object"}
        # Entrypoint launches call the tool with `{}`: nothing may be required except dispatch's action.
        assert tool["inputSchema"].get("required", []) in ([], ["action"])


def test_unknown_resource_uses_mcp_resource_not_found_code(server):
    reply = server.handle_rpc({"jsonrpc": "2.0", "id": 7, "method": "resources/read", "params": {"uri": "ui://nope"}})
    assert reply["id"] == 7
    assert reply["error"]["code"] == jsonrpc.RESOURCE_NOT_FOUND


def test_desktop_entrypoints_and_display_mode_contract(server, monkeypatch):
    monkeypatch.setattr(server, "warm_catalog", lambda: None)

    def rpc(method, **params):
        return server.handle_rpc({"jsonrpc": "2.0", "id": 1, "method": method, "params": params})["result"]

    tools = rpc("tools/list")["tools"]
    opener, = [tool for tool in tools if tool["name"] == "concile_open"]
    assert not opener["inputSchema"].get("required")
    assert "visibility" not in opener["_meta"]["ui"]
    for namespace in ("ui", "openai/ui"):
        assert opener["_meta"][namespace]["entrypoints"] == [{"type": "global"}, {"type": "thread"}]
        assert all("entrypoints" not in tool["_meta"].get(namespace, {}) for tool in tools if tool != opener)
    assert opener["_meta"]["com.google.antigravity/ui"]["entrypoints"] == [
        {"type": "global", "title": "Concile"}, {"type": "aux_pane", "title": "Concile"},
    ]
    item, = rpc("resources/read", uri=opener["_meta"]["ui"]["resourceUri"])["contents"]
    assert item["_meta"]["ui"]["preferredDisplayMode"] == "fullscreen"
    assert item["_meta"]["openai/ui"] == {
        "availableDisplayModes": ["inline", "fullscreen"], "preferredDisplayMode": "inline",
    }
    assert server.orch.log.list_rooms() == []
    first = rpc("tools/call", name="concile_open", arguments={})
    assert not first["isError"]
    rid = first["structuredContent"]["room"]["room_id"]
    assert json.loads(first["content"][0]["text"])["room_id"] == rid
    again = rpc("tools/call", name="concile_open", arguments={})["structuredContent"]
    assert again["room"]["room_id"] == rid
    assert len(again["rooms"]) == 1
    assert again["events"] == again["runs"] == []


def test_client_responses_and_notifications_are_not_answered(server):
    assert server.handle_rpc({"jsonrpc": "2.0", "id": 3, "result": {}}) is None
    assert server.handle_rpc({"jsonrpc": "2.0", "method": "notifications/initialized"}) is None
    assert server.handle_rpc({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 1}}) is None


def test_tool_failure_is_reported_in_band(server):
    reply = server.handle_rpc({
        "jsonrpc": "2.0", "id": 9, "method": "tools/call",
        "params": {"name": "concile_app_dispatch", "arguments": {}},
    })
    assert reply["id"] == 9
    assert reply["result"]["isError"] is True
    assert reply["result"]["structuredContent"]["error"]


class _BrokenStdout(io.StringIO):
    def write(self, _s):  # mimic a host that closed the pipe
        raise BrokenPipeError(32, "Broken pipe")


def test_stdio_loop_survives_closed_stdout_and_dispatch_errors(monkeypatch):
    calls = []

    def _dispatch(msg):
        calls.append(msg.get("method"))
        raise RuntimeError("boom")

    lines = "\n".join(json.dumps({"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": {}}) for i in range(5))
    monkeypatch.setattr("sys.stdin", io.StringIO(lines + "\n"))
    monkeypatch.setattr("sys.stdout", _BrokenStdout())
    assert concile_server._run_stdio_loop(_dispatch) == 0


def test_stdio_loop_answers_internal_errors_with_request_id(monkeypatch):
    out = io.StringIO()
    reqs = [
        {"jsonrpc": "2.0", "id": "a", "method": "ping"},
        "not-a-json-object",
    ]
    stdin = json.dumps(reqs[0]) + "\n" + json.dumps(reqs[1]) + "\n{broken\n"
    monkeypatch.setattr("sys.stdin", io.StringIO(stdin))
    monkeypatch.setattr("sys.stdout", out)

    def _dispatch(msg):
        raise ValueError("kaputt")

    concile_server._run_stdio_loop(_dispatch)
    replies = [json.loads(line) for line in out.getvalue().splitlines() if line.strip()]
    assert replies[0]["id"] == "a" and replies[0]["error"]["code"] == jsonrpc.INTERNAL_ERROR
    assert replies[1]["error"]["code"] == jsonrpc.INVALID_REQUEST
    assert replies[2]["error"]["code"] == jsonrpc.PARSE_ERROR


def test_proxy_reply_id_is_normalized_to_the_request_id():
    fixed = concile_server._with_request_id({"jsonrpc": "2.0", "id": None, "error": {"code": -32603}}, {"id": 42})
    assert fixed["id"] == 42
    assert concile_server._with_request_id(None, {"id": 1}) is None


class _ExplodingServer:
    """Minimal RpcServer whose MCP handler raises (simulates a non-serializable snapshot, DB error...)."""

    def __init__(self, real):
        self._real = real
        self.session_manager = real.session_manager
        self.orch = real.orch

    def handle_rpc(self, _msg):
        raise RuntimeError("handler exploded")

    def is_draining(self):
        return self._real.is_draining()

    def set_draining(self, enabled):
        self._real.set_draining(enabled)


def test_worker_error_reply_keeps_request_id(tmp_path, server):
    worker = WorkerServer(tmp_path, _ExplodingServer(server))
    worker.start_background()
    try:
        reply = WorkerClient(tmp_path).forward_rpc({"jsonrpc": "2.0", "id": 77, "method": "tools/list", "params": {}})
        assert reply["id"] == 77
        assert reply["error"]["code"] == jsonrpc.INTERNAL_ERROR
    finally:
        worker.stop()


def test_stale_idle_worker_is_replaced_and_busy_worker_is_kept(tmp_path, server, monkeypatch):
    monkeypatch.setattr(worker_mod, "CODE_FINGERPRINT", "old-build")
    worker = WorkerServer(tmp_path, server)
    worker.start_background()
    stopped = threading.Event()
    try:
        status = WorkerClient(tmp_path).call("worker/status", {})
        assert status["code_fingerprint"] == "old-build"
        busy = {**status, "active_run_count": 1}
        assert worker_mod._replace_stale_worker(Path(tmp_path).resolve(), busy, local_fingerprint="new-build") is False
        same = worker_mod._replace_stale_worker(Path(tmp_path).resolve(), status, local_fingerprint="old-build")
        assert same is False
        assert worker_mod._replace_stale_worker(
            Path(tmp_path).resolve(), status, local_fingerprint="new-build", wait_seconds=5.0
        ) is True
        stopped.set()
    finally:
        if not stopped.is_set():
            worker.stop()


def test_undrain_reverses_drain(tmp_path, server):
    worker = WorkerServer(tmp_path, server)
    worker.start_background()
    try:
        client = WorkerClient(tmp_path)
        assert client.call("worker/drain", {})["draining"] is True
        assert client.call("worker/undrain", {})["draining"] is False
    finally:
        worker.stop()
