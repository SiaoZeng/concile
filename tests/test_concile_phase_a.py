"""Phase A regression & speed tests: parallel default, AGY warm streaming, MCP diet & anti-recursion."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path

from concile.dispatch_models import SendRequest
from concile.agy_adapter import AgyAdapter, build_agy_mcp_settings
from concile.codex_adapter import build_codex_mcp_override_args
from concile.event_log import EventLog
from concile.orchestrator import ConcileOrchestrator


def _write_exec(path: Path, body: str) -> str:
    path.write_text("#!/usr/bin/env python3\n" + body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return str(path)


def test_multi_seat_writers_run_parallel_in_manual_chat_and_discuss(tmp_path):
    barrier = threading.Barrier(2, timeout=3.0)
    prompts_seen = {}

    class ParallelAgy:
        def health(self):
            return {"available": True}

        def list_models(self):
            return [{"id": "gemini-4-neon", "displayName": "Neon", "defaultEffort": "medium", "efforts": ["low", "medium", "high"]}]

        def run_turn(self, prompt, **kw):
            prompts_seen["agy"] = prompt
            barrier.wait()
            return {"transport": "agy_stream_json", "thread_id": "agy_p1", "model": "gemini-4-neon", "effort": "medium", "thinking": "", "response": "AGY parallel ok"}

    class ParallelCodex:
        def health(self):
            return {"available": True}

        def list_models(self):
            return [{"id": "gpt-6.2-sol", "displayName": "Sol", "defaultEffort": "medium", "efforts": ["low", "medium", "high"]}]

        def run_turn(self, prompt, **kw):
            prompts_seen["codex"] = prompt
            barrier.wait()
            return {"transport": "codex_app_server_stdio", "thread_id": "cdx_p1", "model": "gpt-6.2-sol", "effort": "medium", "thinking": "", "response": "Codex parallel ok"}

    log = EventLog(tmp_path / "parallel.db")
    orch = ConcileOrchestrator(event_log=log, agy=ParallelAgy(), codex=ParallelCodex())
    try:
        room = log.create_room(
            workspace_path=str(tmp_path), auto_mode="off",
            seat_configs=[
                {"handle": "antigravity", "provider": "antigravity", "access_mode": "turbo", "enabled": True},
                {"handle": "codex", "provider": "codex", "access_mode": "full-access", "enabled": True},
            ],
        )
        assert room["serial_writers"] is False
        assert room["mcp_profile"] == "lean"

        # 1. Manual `chat` executes both writers concurrently (barrier succeeds!)
        r_chat = orch.send_message(SendRequest(room_id=room["room_id"], prompt="wie ist der status?", mode="chat"))
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            cur = log.get_run(r_chat["run_id"])
            if cur and cur["status"] != "running":
                break
            time.sleep(0.02)
        fin_chat = log.get_run(r_chat["run_id"])
        assert fin_chat["status"] == "completed"
        assert "agree on file ownership" in prompts_seen["agy"]
        assert "agree on file ownership" in prompts_seen["codex"]

        # 2. Even if `serial_writers=True` is opted in, `/discuss` stays parallel!
        log.ensure_room(room_id=room["room_id"], serial_writers=True)
        barrier.reset()
        r_disc = orch.send_message(SendRequest(room_id=room["room_id"], prompt="", mode="discuss"))
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            cur = log.get_run(r_disc["run_id"])
            if cur and cur["status"] != "running":
                break
            time.sleep(0.02)
        fin_disc = log.get_run(r_disc["run_id"])
        assert fin_disc["status"] == "completed"
    finally:
        orch.close()
        log.close()


def test_agy_warm_turn_streams_thinking_status_mcp_settings_and_turn1_warm(tmp_path):
    seen_file = tmp_path / "seen.json"
    fake_agy = _write_exec(
        tmp_path / "fake_agy",
        f"""
import json, os, sys
Path_seen = {str(seen_file)!r}
with open(Path_seen, "w", encoding="utf-8") as fh:
    json.dump({{"argv": sys.argv[1:], "child_seat": os.environ.get("CONCILE_CHILD_SEAT", "")}}, fh)
for raw in sys.stdin:
    raw = raw.strip()
    if not raw:
        continue
    frame = json.loads(raw)
    print(json.dumps({{"event": "step_update", "conversation_id": "warm_cid_t1", "step_update": {{"step_type": "user_input", "state": "DONE"}}}}), flush=True)
    print(json.dumps({{"event": "step_update", "conversation_id": "warm_cid_t1", "step_update": {{"step_type": "planner_thinking", "thought_delta": "Checking files..."}}}}), flush=True)
    print(json.dumps({{"event": "step_update", "conversation_id": "warm_cid_t1", "step_update": {{"step_type": "tool_call", "tool_name": "read_file", "state": "RUNNING"}}}}), flush=True)
    print(json.dumps({{"event": "step_update", "conversation_id": "warm_cid_t1", "step_update": {{"step_type": "agent_response", "step_index": 3, "text_delta": "Done!"}}}}), flush=True)
    print(json.dumps({{"event": "result", "conversation_id": "warm_cid_t1", "result": {{"status": "SUCCESS", "response": "Done!"}}}}), flush=True)
    break
""",
    )
    adapter = AgyAdapter(agy_bin=fake_agy, brain_root=tmp_path / "brain")
    thinking_updates = []
    status_updates = []
    delivered = []
    try:
        res = adapter.run_warm_turn(
            "hello warm",
            session_key="r1:antigravity",
            workspace_path=str(tmp_path),
            access_mode="turbo",
            mcp_profile="lean",
            timeout=10,
            on_thinking=lambda full, chunk: thinking_updates.append(full),
            on_status=lambda s: status_updates.append(s),
            on_context_delivered=lambda: delivered.append(True),
        )
        assert res["transport"] == "agy_warm_stream_json"
        assert res["thread_id"] == "warm_cid_t1"
        assert res["thinking"] == "Checking files..."
        assert thinking_updates and "Checking files..." in thinking_updates[-1]
        assert any("read_file" in s for s in status_updates)
        assert delivered == [True]

        seen = json.loads(seen_file.read_text(encoding="utf-8"))
        assert seen["child_seat"] == "1"
        assert "--settings" in seen["argv"]
        settings_json = json.loads(seen["argv"][seen["argv"].index("--settings") + 1])
        assert settings_json == build_agy_mcp_settings("lean")
        assert settings_json["permissions"]["deny"] == ["mcp(*)"]
        assert build_agy_mcp_settings("full")["permissions"]["deny"] == ["mcp(concile_*)"]
    finally:
        adapter.close()


def test_codex_mcp_override_args_lean_vs_full(tmp_path, monkeypatch):
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        """
[mcp_servers.concile]
command = "python3"

[mcp_servers.chrome-devtools]
command = "bunx"

[mcp_servers.rea]
command = "node"

[mcp_servers.node_repl]
command = "node_repl"

[mcp_servers.node_repl.env]
FOO = "1"
""",
        encoding="utf-8",
    )
    monkeypatch.delenv("CONCILE_CODEX_MCP_ALLOWLIST", raising=False)

    lean_args = build_codex_mcp_override_args("lean", config_path=cfg)
    assert "mcp_servers.concile.enabled=false" in lean_args
    assert "mcp_servers.chrome-devtools.enabled=false" in lean_args
    assert "mcp_servers.rea.enabled=false" in lean_args
    assert "mcp_servers.node_repl.enabled=false" in lean_args
    assert not any("node_repl.env" in a for a in lean_args)

    full_args = build_codex_mcp_override_args("full", config_path=cfg)
    assert full_args == ["-c", "mcp_servers.concile.enabled=false"]

    monkeypatch.setenv("CONCILE_CODEX_MCP_ALLOWLIST", "rea, concile")
    allow_args = build_codex_mcp_override_args("lean", config_path=cfg)
    assert "mcp_servers.concile.enabled=false" in allow_args  # concile can NEVER be allowlisted in child
    assert "mcp_servers.rea.enabled=false" not in allow_args
    assert "mcp_servers.chrome-devtools.enabled=false" in allow_args

    # Missing config or undeclared servers MUST NEVER synthesize overrides (Codex aborts with invalid transport!)
    missing_cfg = tmp_path / "does_not_exist.toml"
    assert build_codex_mcp_override_args("lean", config_path=missing_cfg) == []
    assert build_codex_mcp_override_args("full", config_path=missing_cfg) == []
    assert not any("pem_junior_dashboard" in a for a in lean_args)

    # Quoted TOML keys & inline comments & $CODEX_HOME
    home_dir = tmp_path / "codex_home"
    home_dir.mkdir()
    (home_dir / "config.toml").write_text('[mcp_servers."my.mcp"] # comment\ncommand = "echo"\n', encoding="utf-8")
    monkeypatch.setenv("CODEX_HOME", str(home_dir))
    monkeypatch.delenv("CONCILE_CODEX_MCP_ALLOWLIST", raising=False)
    quoted_args = build_codex_mcp_override_args("lean")
    assert quoted_args == ["-c", 'mcp_servers."my.mcp".enabled=false']
    assert build_codex_mcp_override_args("full") == []


def test_agy_warm_clear_respawns_and_ignores_subagent_step_updates(tmp_path):
    pids_file = tmp_path / "pids.log"
    fake_agy = _write_exec(
        tmp_path / "fake_agy_sub",
        f"""
import json, os, sys
if sys.argv[1:2] == ["models"]:
    sys.exit(0)
with open({str(pids_file)!r}, "a", encoding="utf-8") as fh:
    fh.write(f"{{os.getpid()}}\\n")
seq = 0
for raw in sys.stdin:
    raw = raw.strip()
    if not raw:
        continue
    seq += 1
    cid = f"cid_{{os.getpid()}}"
    print(json.dumps({{"event": "step_update", "conversation_id": cid, "step_update": {{"step_index": seq * 10, "step_type": "user_input", "state": "DONE"}}}}), flush=True)
    # Foreign subagent step_update MUST be ignored instead of crashing warm session!
    print(json.dumps({{"event": "step_update", "conversation_id": "subagent_other_cid", "step_update": {{"conversation_id": "subagent_other_cid", "step_index": 1, "step_type": "tool_call", "tool_name": "read_file", "state": "RUNNING"}}}}), flush=True)
    print(json.dumps({{"event": "result", "conversation_id": cid, "result": {{"status": "SUCCESS", "response": f"reply {{seq}} from {{cid}}"}}}}), flush=True)
""",
    )
    adapter = AgyAdapter(agy_bin=fake_agy, brain_root=tmp_path / "brain")
    try:
        r1 = adapter.run_warm_turn("turn 1", session_key="r1:agy", workspace_path=str(tmp_path), access_mode="turbo", timeout=10)
        assert r1["thread_id"].startswith("cid_")
        # Follow-up with same conversation_id reuses same warm process
        r2 = adapter.run_warm_turn("turn 2", session_key="r1:agy", workspace_path=str(tmp_path), access_mode="turbo", conversation_id=r1["thread_id"], timeout=10)
        assert r2["thread_id"] == r1["thread_id"]
        # After /clear (fresh_session=True, conversation_id=None), warm slot MUST respawn a fresh process!
        r3 = adapter.run_warm_turn("turn 3", session_key="r1:agy", workspace_path=str(tmp_path), access_mode="turbo", conversation_id=None, fresh_session=True, timeout=10)
        assert r3["thread_id"] != r1["thread_id"]
        pids = [ln.strip() for ln in pids_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
        assert len(pids) == 2 and pids[0] != pids[1]
    finally:
        adapter.close()


def test_child_seat_env_cannot_be_cleared_and_standalone_stub(tmp_path):
    from concile.proc_utils import child_seat_env

    assert child_seat_env("codex", {"CONCILE_CHILD_SEAT": "0"})["CONCILE_CHILD_SEAT"] == "1"

    env = dict(os.environ)
    env["CONCILE_CHILD_SEAT"] = "1"
    data_dir = tmp_path / "never_standalone"
    proc = subprocess.Popen(
        [sys.executable, str(Path(__file__).resolve().parent.parent / "concile_server.py"), "--standalone", "--data-dir", str(data_dir)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )
    try:
        out, err = proc.communicate(
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}) + "\n",
            timeout=8,
        )
        assert proc.returncode == 0, f"stderr={err}"
        assert json.loads(out.strip())["result"]["tools"] == []
        assert not data_dir.exists()
    finally:
        if proc.poll() is None:
            proc.kill()


def test_concile_server_child_seat_anti_recursion_stub(tmp_path):
    env = dict(os.environ)
    env["CONCILE_CHILD_SEAT"] = "1"
    data_dir = tmp_path / "never_created_data_dir"
    proc = subprocess.Popen(
        [sys.executable, str(Path(__file__).resolve().parent.parent / "concile_server.py"), "--data-dir", str(data_dir)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )
    try:
        reqs = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
        ]
        out, err = proc.communicate("\n".join(json.dumps(r) for r in reqs) + "\n", timeout=8)
        assert proc.returncode == 0, f"stderr={err}"
        resps = [json.loads(ln) for ln in out.splitlines() if ln.strip()]
        assert len(resps) == 2
        assert resps[0]["result"]["serverInfo"]["name"] == "concile"
        assert resps[1]["result"]["tools"] == []
        # Crucially: zero worker or DB directory was ever created!
        assert not data_dir.exists()
    finally:
        if proc.poll() is None:
            proc.kill()
