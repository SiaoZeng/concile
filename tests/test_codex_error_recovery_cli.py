"""Opt-in real Codex app-server regression test with a local, credential-free Responses endpoint."""

import json
import os
import shutil
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from concile.codex_adapter import CodexAppServerClient, CodexTurnError


def _reply():
    message = {"id": "msg1", "type": "message", "role": "assistant", "status": "completed",
               "content": [{"type": "output_text", "text": "fixture-ack", "annotations": []}]}
    events = [
        {"type": "response.created", "response": {"id": "resp1", "status": "in_progress"}},
        {"type": "response.output_item.added", "output_index": 0,
         "item": {**message, "status": "in_progress", "content": []}},
        {"type": "response.output_item.done", "output_index": 0, "item": message},
        {"type": "response.completed", "response": {"id": "resp1", "status": "completed", "output": [message]}},
    ]
    return "".join(f"event: {event['type']}\ndata: {json.dumps(event)}\n\n" for event in events).encode()


@pytest.fixture
def local_responses():
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_POST(self):
            if self.path != "/v1/responses":
                self.send_error(404)
                return
            payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            inputs = json.dumps(payload["input"])
            requests.append((inputs.count("probe-first-a"), inputs.count("probe-follow-b")))
            if len(requests) == 1:
                body = b'{"error":{"type":"invalid_request_error","message":"fixture unavailable"}}'
                self.send_response(400)
                self.send_header("Content-Type", "application/json")
            else:
                body = _reply()
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield server.server_port, requests
        finally:
            server.shutdown()
            thread.join()


@pytest.mark.live
def test_codex_cli_new_input_after_system_error(tmp_path, monkeypatch, local_responses):
    """A failed input is retained as history, never replayed as an additional turn."""
    binary = shutil.which("codex")
    if not binary:
        pytest.skip("Local Codex CLI is not installed")
    port, requests = local_responses
    home, workspace = tmp_path / "home", tmp_path / "workspace"
    codex_home = home / ".codex"
    codex_home.mkdir(parents=True)
    workspace.mkdir()
    monkeypatch.chdir(workspace)
    monkeypatch.setattr(os, "environ", {"HOME": str(home), "CODEX_HOME": str(codex_home), "PATH": os.defpath,
                                        "LANG": "en_US.UTF-8", "TMPDIR": str(tmp_path)})
    (codex_home / "config.toml").write_text(f"""
model = "gpt-5"
model_provider = "localfixture"
cli_auth_credentials_store = "file"
check_for_update_on_startup = false
[model_providers.localfixture]
name = "Local fixture"
base_url = "http://127.0.0.1:{port}/v1"
wire_api = "responses"
request_max_retries = 0
stream_max_retries = 0
requires_openai_auth = false
supports_websockets = false
[analytics]
enabled = false
""", encoding="utf-8")

    client = CodexAppServerClient(codex_bin=binary)
    events = []
    options = dict(workspace_path=str(workspace), model="gpt-5", sandbox="danger-full-access",
                   timeout=15, idle_timeout=10, compaction_strategy="hybrid",
                   on_session_bound=lambda tid, _transport: events.append(tid), on_mutating_send=events.append,
                   on_context_delivered=lambda: events.append("delivered"))
    try:
        with pytest.raises(CodexTurnError) as failed:
            client.run_turn("probe-first-a", **options)
        tid = failed.value.thread_id
        connection = client._live_connection()
        before = client.read_thread(tid)["thread"]
        assert before["status"]["type"] == "systemError"
        assert [(t["status"], t["id"]) for t in before["turns"]] == [("failed", failed.value.turn_id)]
        assert requests == [(1, 0)]
        assert events == [tid, "turn/start", "delivered"]

        result = client.run_turn("probe-follow-b", thread_id=tid, allow_error_recovery=True,
                                 confirm_failed_turn=lambda turn: turn == failed.value.turn_id, **options)
        assert result["thread_id"] == tid and result["response"] == "fixture-ack"
        assert client._live_connection() is connection
        after = client.read_thread(tid)["thread"]
        assert after["status"]["type"] == "idle"
        assert [(t["status"], t["id"]) for t in after["turns"]] == [
            ("failed", failed.value.turn_id), ("completed", result["turn_id"])]
        assert events == [tid, "turn/start", "delivered"] * 2
        assert requests == [(1, 0), (1, 1)]
    finally:
        client.close()
