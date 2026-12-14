"""Tests for all 6 t3code-parity Antigravity (`agy`) upgrades:
1. Native `agy acp` transport + Warm-mode `poll_res['texts']` live-text parity + pre-prompt fallback.
2. Native mid-turn steering (`steersWithPrompt` for `agy >= 1.5.0`, zero `session/cancel`) + `/steer`.
3. Zero-MCP private lean `GEMINI_HOME` isolation (`concile/agy_profile.py`).
4. Non-blocking fast `/btw` sidecar (busy and idle seats) + `effort='medium'`.
5. `session/resume`-first session continuity plus transport-specific permissions.
6. In-session `model`/`thought_level` switching + `usage_update` normalization + 200k active-context auto-compact.
"""

from __future__ import annotations

import json
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

from concile.dispatch_models import SendRequest
from concile.agy_adapter import AgyAdapter, find_agy_bin
from concile.agy_profile import (
    agy_version_supports_prompt_steering,
    parse_agy_semver,
    prepare_agy_lean_gemini_dir,
    split_agy_model_effort,
)
from concile.autopilot import (
    DEFAULT_COMPACT_ACTIVE_TOKENS,
    should_auto_compact,
    with_compact_baseline,
)
from concile.event_log import EventLog
from concile.orchestrator import ConcileOrchestrator
from concile.proc_utils import terminate_tree


def _write_exec(path: Path, body: str) -> str:
    path.write_text(f"#!{sys.executable}\n{body}", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return str(path)


FAKE_AGY_ACP_SCRIPT = r'''
import json, os, sys, threading, time
from pathlib import Path

log_file = os.environ.get("FAKE_AGY_LOG", "")

def log_evt(obj):
    if not log_file:
        return
    with open(log_file, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(obj) + "\n")

args = sys.argv[1:]
log_evt({
    "event": "spawn",
    "argv": args,
    "gemini_home": os.environ.get("GEMINI_HOME", ""),
    "disable_auto_update": os.environ.get("AGY_CLI_DISABLE_AUTO_UPDATE", ""),
    "has_ssh_conn": "SSH_CONNECTION" in os.environ,
})

if not args or args[0] != "acp":
    # Fallback stream-json mode for pre-prompt fallback tests
    for raw in sys.stdin:
        ln = raw.strip()
        if not ln:
            continue
        frame = json.loads(ln)
        if frame.get("event") == "user":
            print(json.dumps({"event": "init", "conversation_id": "conv_fallback_1"}), flush=True)
            print(json.dumps({"event": "result", "result": {"conversation_id": "conv_fallback_1", "status": "SUCCESS", "response": "FALLBACK_OK"}}), flush=True)
    sys.exit(0)

if os.environ.get("FAKE_AGY_FAIL_ACP") == "1":
    sys.stderr.write("unknown subcommand: acp\n")
    sys.exit(2)

write_lock = threading.Lock()
state_lock = threading.Lock()
current_model = "gemini-4-neon"
current_thought = "high"
next_req_id = 9000
pending_perm = {}
active_prompt = {}  # sid -> {"req_id": ..., "steered": threading.Event, "text": ...}
sess_counter = 0

def send(obj):
    with write_lock:
        sys.stdout.write(json.dumps(obj) + "\n")
        sys.stdout.flush()

def config_options():
    return [
        {
            "id": "model",
            "category": "model",
            "currentValue": current_model,
            "options": [
                {"value": "gemini-4-neon", "name": "Gemini 4 Neon"},
                {"value": "gemini-4-carbon", "name": "Gemini 4 Carbon"},
            ],
        },
        {
            "id": "thought_level",
            "category": "thought_level",
            "currentValue": current_thought,
            "options": [
                {"value": "low", "name": "Low"},
                {"value": "medium", "name": "Medium"},
                {"value": "high", "name": "High"},
                {"value": "xhigh", "name": "XHigh"},
            ],
        },
    ]

def ask_permission(sid, tool_call):
    global next_req_id
    with state_lock:
        rid = next_req_id
        next_req_id += 1
        ev = threading.Event()
        box = {}
        pending_perm[rid] = (ev, box)
    send({
        "jsonrpc": "2.0",
        "id": rid,
        "method": "session/request_permission",
        "params": {
            "sessionId": sid,
            "toolCall": tool_call,
            "options": [
                {"optionId": "allow_once", "kind": "allow_once", "name": "Allow"},
                {"optionId": "reject_once", "kind": "reject_once", "name": "Reject"},
            ],
        },
    })
    ev.wait(timeout=5.0)
    return box.get("result")

def handle_prompt_async(rid, sid, text):
    # Check if this is a mid-turn steer (`steersWithPrompt`) while another prompt is running!
    with state_lock:
        prev = active_prompt.get(sid)
    if prev is not None and not prev["done"].is_set():
        log_evt({"event": "steer_received", "sid": sid, "text": text, "prev_req_id": prev["req_id"]})
        prev["steered"].set()
        # Settle original prompt cleanly (`end_turn`) without cancellation!
        send({"jsonrpc": "2.0", "id": prev["req_id"], "result": {"stopReason": "end_turn"}})
        # Stream steered reply and settle new prompt
        send({
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {
                "sessionId": sid,
                "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": f" | STEERED:{text}"}},
            },
        })
        send({
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {
                "sessionId": sid,
                "update": {"sessionUpdate": "usage_update", "used": 215000, "size": 1048576},
            },
        })
        send({
            "jsonrpc": "2.0",
            "id": rid,
            "result": {
                "stopReason": "end_turn",
                "usage": {
                    "inputTokens": 215000,
                    "outputTokens": 120,
                    "cachedReadTokens": 180000,
                    "thoughtTokens": 50,
                    "totalTokens": 215170,
                },
            },
        })
        with state_lock:
            active_prompt.pop(sid, None)
        return

    steered_ev = threading.Event()
    done_ev = threading.Event()
    with state_lock:
        active_prompt[sid] = {"req_id": rid, "steered": steered_ev, "done": done_ev}

    if "WAIT_FOR_STEER" in text:
        send({
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {
                "sessionId": sid,
                "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "INITIAL_WORKING"}},
            },
        })
        # Wait up to 8s to be steered without cancelling
        if steered_ev.wait(timeout=8.0):
            done_ev.set()
            return
        done_ev.set()
        send({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "end_turn"}})
        return

    if "TEST_PERM_WRITE" in text:
        outcome = ask_permission(sid, {"kind": "write", "title": "write_file /tmp/x.txt", "locations": [{"path": "x.txt"}]})
        log_evt({"event": "perm_outcome", "kind": "write", "outcome": outcome})
        send({
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {
                "sessionId": sid,
                "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": f"PERM_WRITE:{json.dumps(outcome)}"}},
            },
        })
    elif "TEST_PERM_CONCILE" in text:
        outcome = ask_permission(sid, {"kind": "other", "title": "concile_open"})
        log_evt({"event": "perm_outcome", "kind": "concile", "outcome": outcome})
        send({
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {
                "sessionId": sid,
                "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": f"PERM_CONCILE:{json.dumps(outcome)}"}},
            },
        })
    else:
        reply = f"ACP_OK model={current_model} thought={current_thought} sid={sid} prompt={text[:60]}"
        send({
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {
                "sessionId": sid,
                "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": reply}},
            },
        })

    send({
        "jsonrpc": "2.0",
        "method": "session/update",
        "params": {
            "sessionId": sid,
            "update": {"sessionUpdate": "usage_update", "used": 42000, "size": 1048576},
        },
    })
    done_ev.set()
    with state_lock:
        active_prompt.pop(sid, None)
    send({
        "jsonrpc": "2.0",
        "id": rid,
        "result": {
            "stopReason": "end_turn",
            "usage": {
                "inputTokens": 42000,
                "outputTokens": 80,
                "cachedReadTokens": 30000,
                "thoughtTokens": 40,
                "totalTokens": 42120,
            },
        },
    })

for raw in sys.stdin:
    line = raw.strip()
    if not line:
        continue
    msg = json.loads(line)
    # Response to our permission request
    if "id" in msg and "method" not in msg:
        rid = msg["id"]
        with state_lock:
            pair = pending_perm.pop(rid, None)
        if pair is not None:
            pair[1]["result"] = msg.get("result")
            pair[0].set()
        continue

    method = msg.get("method", "")
    rid = msg.get("id")
    params = msg.get("params") or {}
    log_evt({"event": "rpc", "method": method, "params": params})

    if method == "initialize":
        send({
            "jsonrpc": "2.0",
            "id": rid,
            "result": {
                "protocolVersion": 1,
                "agentInfo": {"name": "Antigravity ACP Server", "version": "1.5.24"},
                "agentCapabilities": {
                    "loadSession": True,
                    "sessionCapabilities": {"resume": {}, "fork": {}, "list": {}},
                },
            },
        })
    elif method == "session/new":
        sess_counter += 1
        sid = f"agy_sess_{sess_counter}"
        send({"jsonrpc": "2.0", "id": rid, "result": {"sessionId": sid, "configOptions": config_options()}})
    elif method == "session/resume":
        sid = params.get("sessionId") or "agy_resumed"
        send({"jsonrpc": "2.0", "id": rid, "result": {"sessionId": sid, "configOptions": config_options()}})
    elif method == "session/fork":
        sid = f"fork_of_{params.get('sessionId', 'none')}"
        send({"jsonrpc": "2.0", "id": rid, "result": {"sessionId": sid, "configOptions": config_options()}})
    elif method == "session/set_config_option":
        cid = params.get("configId")
        val = params.get("value")
        if cid == "model" and val:
            current_model = str(val)
        elif cid == "thought_level" and val:
            current_thought = str(val)
        send({"jsonrpc": "2.0", "id": rid, "result": {"configOptions": config_options()}})
    elif method == "session/prompt":
        sid = str(params.get("sessionId") or "")
        blocks = params.get("prompt") or []
        txt = "".join(b.get("text", "") for b in blocks if isinstance(b, dict))
        threading.Thread(target=handle_prompt_async, args=(rid, sid, txt), daemon=True).start()
    elif method == "session/cancel":
        log_evt({"event": "cancel_received", "params": params})
'''


def test_agy_profile_lean_gemini_dir_zero_mcp_isolation(tmp_path):
    """Point 3: lean GEMINI_HOME writes empty mcp_config.json & plugins/, symlinks only safe skills/cli state."""
    real_gem = tmp_path / "real_gemini"
    (real_gem / "config" / "plugins" / "heavy-plugin").mkdir(parents=True)
    (real_gem / "config" / "mcp_config.json").write_text('{"mcpServers":{"rea":{"command":"rea"}}}', encoding="utf-8")
    (real_gem / "config" / "hooks.json").write_text('{"hooks":[]}', encoding="utf-8")
    (real_gem / "config" / "skills.json").write_text('{"skills":[]}', encoding="utf-8")
    (real_gem / "skills").mkdir()
    (real_gem / "AGENTS.md").write_text("# User agents\n", encoding="utf-8")
    (real_gem / "GEMINI.md").write_text("# User rules\n", encoding="utf-8")
    (real_gem / "antigravity-cli" / "brain").mkdir(parents=True)

    data_dir = tmp_path / "concile_data"
    lean_dir, env = prepare_agy_lean_gemini_dir(data_dir, real_gemini_dir=real_gem, link_cli_sessions=True)

    assert lean_dir == data_dir / "agy-lean-gemini"
    assert env["GEMINI_HOME"] == str(lean_dir)
    assert env["AGY_CLI_DISABLE_AUTO_UPDATE"] == "true"
    assert "SSH_CONNECTION" not in env

    # Empty MCP config & empty plugins dir, zero hooks.json
    assert json.loads((lean_dir / "config" / "mcp_config.json").read_text(encoding="utf-8")) == {"mcpServers": {}}
    assert not (lean_dir / "config" / "mcp_config.json").is_symlink()
    assert list((lean_dir / "config" / "plugins").iterdir()) == []
    assert not (lean_dir / "config" / "hooks.json").exists()

    # Allowed items ARE symlinked
    for rel in ("skills", "AGENTS.md", "GEMINI.md", "config/skills.json", "antigravity-cli"):
        link = lean_dir / rel
        assert link.is_symlink()
        assert link.resolve() == (real_gem / rel).resolve()

    # Sidecar isolation mode (`link_cli_sessions=False`) on a fresh data_dir does NOT link antigravity-cli
    iso_dir, _ = prepare_agy_lean_gemini_dir(tmp_path / "sidecar_data", real_gemini_dir=real_gem, link_cli_sessions=False)
    assert not (iso_dir / "antigravity-cli").exists()
    assert (iso_dir / "skills").is_symlink()

    # Version & model/effort helpers
    assert parse_agy_semver("1.5.24") == (1, 5, 24)
    assert parse_agy_semver("v1.5.0-beta") == (1, 5, 0)
    assert agy_version_supports_prompt_steering({"name": "Antigravity ACP Server", "version": "1.5.24"}) is True
    assert agy_version_supports_prompt_steering({"name": "Antigravity ACP Server", "version": "1.4.9"}) is False
    assert agy_version_supports_prompt_steering({"name": "OpenCode", "version": "2.0.0"}) is False
    assert split_agy_model_effort("gemini-4-neon-xhigh") == ("gemini-4-neon", "xhigh")
    assert split_agy_model_effort("gemini-4-neon", "max") == ("gemini-4-neon", "xhigh")


def test_agy_acp_native_transport_steering_permissions_model_switch_and_usage(tmp_path, monkeypatch):
    """Points 1, 2, 3, 5, 6: lean ACP spawn, session/resume-first, model+thought switch, steersWithPrompt, live perms."""
    log_path = tmp_path / "fake_agy_acp.jsonl"
    monkeypatch.setenv("FAKE_AGY_LOG", str(log_path))
    fake_bin = _write_exec(tmp_path / "fake_agy", FAKE_AGY_ACP_SCRIPT)

    data_dir = tmp_path / "concile_data"
    adapter = AgyAdapter(agy_bin=fake_bin, prefer_acp=True, data_dir=data_dir)
    try:
        assert adapter.supports_acp_transport is True
        assert adapter.supports_mid_turn_steering is True
        assert adapter.capabilities()["supports_mid_turn_steering"] is True

        # 1. Initial turn switches model + thought_level in-session and uses lean GEMINI_HOME
        res1 = adapter.run_acp_turn(
            "Hello ACP",
            run_key="room1:neon",
            workspace_path=str(tmp_path),
            model="gemini-4-carbon-medium",
            access_mode="turbo",
            mcp_profile="lean",
            timeout=15,
        )
        assert res1["transport"] == "agy_acp_stdio"
        assert res1["thread_id"] == "agy_sess_1"
        assert "model=gemini-4-carbon" in res1["response"]
        assert "thought=medium" in res1["response"]
        # Usage normalization (Point 6)
        assert res1["usage"]["modelContextWindow"] == 1048576
        assert res1["usage"]["last"]["totalTokens"] == 42000
        assert res1["usage"]["input_tokens"] == 42000
        assert res1["usage"]["cache_read_tokens"] == 30000

        # 2. Local ACP pregrants bypass the bridge. Restricted turns must use the protected stream path.
        res_ro = adapter.run_acp_turn(
            "TEST_PERM_WRITE",
            run_key="room1:neon",
            workspace_path=str(tmp_path),
            conversation_id="agy_sess_1",
            access_mode="read-only",
            timeout=15,
        )
        assert res_ro["response"] == "FALLBACK_OK"
        assert res_ro["confirmed_effort"] == ""

        res_turbo = adapter.run_acp_turn(
            "TEST_PERM_WRITE",
            run_key="room1:neon",
            workspace_path=str(tmp_path),
            conversation_id="agy_sess_1",
            access_mode="turbo",
            timeout=15,
        )
        assert '"optionId": "allow_once"' in res_turbo["response"]

        # Recursive concile_* MCP denied even in turbo!
        res_rec = adapter.run_acp_turn(
            "TEST_PERM_CONCILE",
            run_key="room1:neon",
            workspace_path=str(tmp_path),
            conversation_id="agy_sess_1",
            access_mode="turbo",
            timeout=15,
        )
        assert '"optionId": "reject_once"' in res_rec["response"]

        # 3. Native `steersWithPrompt` mid-turn steering (Point 2) — ZERO `session/cancel`!
        started_ev = threading.Event()
        turn_box: Dict[str, Any] = {}

        def _on_delta(full: str, _chunk: str) -> None:
            if "INITIAL_WORKING" in full:
                started_ev.set()

        def _run_steered() -> None:
            turn_box["res"] = adapter.run_acp_turn(
                "WAIT_FOR_STEER",
                run_key="room1:neon",
                workspace_path=str(tmp_path),
                conversation_id="agy_sess_1",
                access_mode="turbo",
                timeout=15,
                on_delta=_on_delta,
            )

        t_worker = threading.Thread(target=_run_steered, daemon=True)
        t_worker.start()
        assert started_ev.wait(timeout=5.0), "Expected initial chunk before steering"
        steer_res = adapter.steer_turn("focus on tests", run_key="room1:neon", session_id="agy_sess_1")
        assert steer_res.get("ok") is True and steer_res.get("steered") is True
        t_worker.join(timeout=8.0)
        assert not t_worker.is_alive()
        steered_out = turn_box["res"]
        assert "INITIAL_WORKING" in steered_out["response"]
        assert "STEERED:focus on tests" in steered_out["response"]
        assert steered_out["usage"]["last"]["totalTokens"] == 215000

        # 4. Verify fresh client prioritizes `session/resume` (NOT `session/load`) & single spawn!
        adapter.reset_warm_session("room1:neon")
        res_resume = adapter.run_acp_turn(
            "After restart",
            run_key="room1:neon",
            workspace_path=str(tmp_path),
            conversation_id="agy_sess_1",
            access_mode="turbo",
            timeout=15,
        )
        assert res_resume["thread_id"] == "agy_sess_1"

        events = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines() if line.strip()]
        spawns = [e for e in events if e.get("event") == "spawn" and e["argv"][0] != "models"]
        # ACP, protected read-only stream, ACP reload, then an explicit reset.
        assert len(spawns) == 4
        assert "--sandbox" in spawns[1]["argv"] and "--settings" in spawns[1]["argv"]
        assert "--gemini-dir" in spawns[0]["argv"]
        assert str(data_dir / "agy-lean-gemini") in spawns[0]["gemini_home"]
        assert spawns[0]["disable_auto_update"] == "true"
        assert "--sandbox" not in spawns[0]["argv"]
        rpcs = [e["method"] for e in events if e.get("event") == "rpc"]
        assert "session/resume" in rpcs
        assert "session/load" not in rpcs
        assert not any(e.get("event") == "cancel_received" for e in events)
    finally:
        adapter.close()


def test_agy_acp_pre_prompt_connect_failure_falls_back_to_stream_json(tmp_path, monkeypatch):
    """Point 1 resilience: older `agy` without `acp` falls back cleanly to stream-json before prompt send."""
    monkeypatch.setenv("FAKE_AGY_FAIL_ACP", "1")
    fake_bin = _write_exec(tmp_path / "fake_agy_no_acp", FAKE_AGY_ACP_SCRIPT)
    adapter = AgyAdapter(agy_bin=fake_bin, prefer_acp=True, data_dir=tmp_path / "data")
    try:
        res = adapter.run_acp_turn(
            "Fallback test",
            run_key="room1:neon",
            workspace_path=str(tmp_path),
            access_mode="turbo",
            timeout=10,
        )
        assert res["transport"] == "agy_warm_stream_json"
        assert res["response"] == "FALLBACK_OK"
        assert res["thread_id"] == "conv_fallback_1"
    finally:
        adapter.close()


_AGY_STREAMING_CONTINUATION_SCRIPT = r"""
import json, os, sys, threading, time
GATE = os.environ.get("FAKE_AGY_GATE", "")
STOP = os.environ.get("FAKE_AGY_STOP", "end_turn")
CRASH_ONCE = os.environ.get("FAKE_AGY_CRASH_ONCE", "")  # marker file: the first prompt dies after some output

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

if sys.argv[1:2] != ["acp"]:
    sys.exit(2)
for raw in sys.stdin:
    if not raw.strip():
        continue
    msg = json.loads(raw)
    method, mid, params = msg.get("method"), msg.get("id"), msg.get("params") or {}
    if method == "initialize":
        send({"jsonrpc": "2.0", "id": mid, "result": {"protocolVersion": 1, "agentCapabilities": {},
                                                      "agentInfo": {"name": "antigravity", "version": "1.5.0"}}})
    elif method == "session/new":
        send({"jsonrpc": "2.0", "id": mid, "result": {"sessionId": "agy_ses_bg"}})
    elif method == "session/prompt":
        sid = params["sessionId"]
        update(sid, {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "Started."}})
        if CRASH_ONCE and not os.path.exists(CRASH_ONCE):
            open(CRASH_ONCE, "w").close()
            os._exit(3)
        send({"jsonrpc": "2.0", "id": mid, "result": {"stopReason": STOP}})
        if GATE:
            threading.Thread(target=background, args=(sid,), daemon=True).start()
    elif mid is not None:
        send({"jsonrpc": "2.0", "id": mid, "result": {}})
"""


def test_agy_acp_pool_ttl_never_closes_a_seat_client_while_its_continuation_streams(tmp_path, monkeypatch):
    """Native `agy acp` seat clients (pool group `AGY_ACP`): after the turn released its lease, a post-settle
    continuation keeps the client working. The pool's `busy` hook keeps the TTL reaper (and LRU / budget) off it,
    every continuation update touches its entry, and the continuation is delivered whole (`usage_update`), not cut
    by `connection_closed`; once done, the client idles out like any session."""
    from concile.providers.pool import PoolConfig, SessionPool

    gate = tmp_path / "gate"
    monkeypatch.setenv("FAKE_AGY_GATE", str(gate))
    fake_bin = _write_exec(tmp_path / "fake_agy_bg", _AGY_STREAMING_CONTINUATION_SCRIPT)
    pool = SessionPool(PoolConfig(idle_ttl_s=0.1))
    adapter = AgyAdapter(agy_bin=fake_bin, prefer_acp=True, data_dir=tmp_path / "data")
    pool.adopt(adapter)
    delivered: List[Dict[str, Any]] = []
    done = threading.Event()
    adapter.set_continuation_handler(lambda ev: (delivered.append(ev), done.set()))
    touches: List[str] = []
    real_touch = adapter._acp.touch
    adapter._acp.touch = lambda key: (touches.append(key), real_touch(key))  # type: ignore[method-assign]
    try:
        res = adapter.run_acp_turn("index", run_key="room:agy", workspace_path=str(tmp_path),
                                   access_mode="full-access", timeout=10)
        client = adapter._acp.peek("room:agy")
        assert res["response"] == "Started." and client is not None
        deadline = time.monotonic() + 5
        while not client.has_open_continuation() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert client.has_open_continuation() and pool.metrics()["in_use"] == 0  # unleased, but working
        time.sleep(0.6)  # six TTLs
        assert client.is_connected() and pool.metrics()["evictions"]["ttl"] == 0
        gate.write_text("go", encoding="utf-8")
        assert done.wait(5)
        assert len(touches) >= 10 and set(touches) == {"room:agy"}
        assert [(d["end_reason"], d["run_key"], d["transport"]) for d in delivered] == [
            ("usage_update", "room:agy", "agy_acp_stdio")]
        assert delivered[0]["response"].startswith("bg0 bg1 ") and delivered[0]["response"].endswith("done")
        deadline = time.monotonic() + 5  # done working: now it idles out like any session
        while pool.metrics()["evictions"]["ttl"] == 0 and time.monotonic() < deadline:
            time.sleep(0.02)
        assert pool.metrics()["evictions"]["ttl"] == 1 and adapter._acp.peek("room:agy") is None
    finally:
        pool.close_all()
        adapter.close()


@pytest.mark.parametrize("stop,expected", [
    ("max_tokens", {"stop_reason": "max_tokens", "incomplete": True}),
    ("end_turn", {}),
])
def test_agy_acp_turn_result_carries_an_incomplete_stop(tmp_path, monkeypatch, stop, expected):
    """Native `agy acp`: a turn that stopped at a limit keeps the stop reason and the `incomplete` flag of the ACP
    client's result (the seat's reply metadata reads them); a normal turn carries neither."""
    monkeypatch.setenv("FAKE_AGY_STOP", stop)
    fake_bin = _write_exec(tmp_path / "fake_agy_stop", _AGY_STREAMING_CONTINUATION_SCRIPT)
    adapter = AgyAdapter(agy_bin=fake_bin, prefer_acp=True, data_dir=tmp_path / "data")
    try:
        res = adapter.run_acp_turn("index", run_key="room:agy", workspace_path=str(tmp_path),
                                   access_mode="full-access", timeout=10)
        assert res["transport"] == "agy_acp_stdio" and res["response"].startswith("Started.")
        assert {k: res[k] for k in ("stop_reason", "incomplete") if k in res} == expected
    finally:
        adapter.close()


def test_agy_acp_broken_turn_retires_the_seat_client_but_a_native_compaction_keeps_it(tmp_path, monkeypatch):
    """`AntigravitySeatSession.reset_warm_session` on `agy acp`: after a `broken` turn of the session (the agent
    died after answering: outcome unknown) the seat's pooled client is discarded and the next turn spawns a fresh
    `agy acp`; a reset after a reusable turn, or from a session object that ran no turn (the turn engine's reset
    after a native `/compact`), keeps the client, because agy compacts inside its ACP session."""
    from concile.providers.base import SeatRef, TurnInput, TurnTerminal
    from concile.providers.instances import default_instance_spec
    from concile.providers.registry import build_instance

    crash_marker = tmp_path / "crashed"
    fake_bin = _write_exec(tmp_path / "fake_agy_reset", _AGY_STREAMING_CONTINUATION_SCRIPT)
    adapter = AgyAdapter(agy_bin=fake_bin, prefer_acp=True, data_dir=tmp_path / "data")
    inst = build_instance(default_instance_spec("antigravity"), adapter=adapter)
    session = inst.open_session(SeatRef("room", "agy"))
    assert session.caps.transport == "acp"

    def turn(prompt: str) -> TurnTerminal:
        events: List[Any] = []
        session.start_turn(TurnInput(room_id="room", seat="agy", run_id="run", run_key="room:agy", prompt=prompt,
                                     workspace_path=str(tmp_path), access_mode="full-access", timeout_s=10),
                           events.append)
        return events[-1]

    try:
        assert turn("first").disposition == "reusable"
        first = adapter._acp.peek("room:agy")
        assert first is not None
        session.reset_warm_session("room:agy")  # the last turn was reusable
        inst.open_session(SeatRef("room", "agy")).reset_warm_session("room:agy")  # native /compact's reset
        assert adapter._acp.peek("room:agy") is first and first.is_connected()

        monkeypatch.setenv("FAKE_AGY_CRASH_ONCE", str(crash_marker))
        adapter.reset_warm_session("room:agy")  # the next spawn sees the crash marker env
        broken = turn("dies")
        assert (broken.status, broken.disposition) == ("failed", "broken") and crash_marker.exists()
        dead = adapter._acp.peek("room:agy")
        assert dead is not None
        session.reset_warm_session("room:agy")
        assert adapter._acp.peek("room:agy") is None
        again = turn("again")
        fresh = adapter._acp.peek("room:agy")
        assert again.status == "completed" and fresh is not None and fresh is not dead and fresh.is_connected()
    finally:
        adapter.close()


def test_agy_warm_mode_streams_transcript_texts_while_stdout_hol_blocked(tmp_path):
    """Point 1 fallback parity: warm-mode `_poll_warm_brain` emits `poll_res['texts']` live via `on_delta`."""
    brain_root = tmp_path / "brain"
    conv_id = "conv_hol_1"
    tp_path = brain_root / conv_id / ".system_generated" / "logs" / "transcript.jsonl"

    fake_warm = f'''
import json, sys, time
from pathlib import Path

tp = Path({str(tp_path)!r})
tp.parent.mkdir(parents=True, exist_ok=True)
for raw in sys.stdin:
    ln = raw.strip()
    if not ln:
        continue
    frame = json.loads(ln)
    if frame.get("event") == "user":
        print(json.dumps({{"event": "init", "conversation_id": {conv_id!r}}}), flush=True)
        # Write intermediate PLANNER_RESPONSE to transcript.jsonl while stdout stays silent (HOL blocked!)
        time.sleep(0.15)
        with tp.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({{"type": "PLANNER_RESPONSE", "step_index": 5, "content": "Interim GPU progress 60%"}}) + "\\n")
        time.sleep(0.85)
        print(json.dumps({{"event": "result", "result": {{"conversation_id": {conv_id!r}, "status": "SUCCESS", "response": "Final GPU done"}}}}), flush=True)
'''
    fake_bin = _write_exec(tmp_path / "fake_warm_agy", fake_warm)
    adapter = AgyAdapter(agy_bin=fake_bin, brain_root=brain_root, prefer_acp=False)
    live_deltas: List[str] = []
    try:
        out = adapter.run_warm_turn(
            "Run long GPU eval",
            session_key="room1:neon",
            run_key="room1:neon",
            workspace_path=str(tmp_path),
            access_mode="turbo",
            timeout=15,
            on_delta=lambda full, _chunk: live_deltas.append(full),
        )
        assert out["response"] == "Final GPU done"
        assert any("Interim GPU progress 60%" in d for d in live_deltas), f"Expected live transcript delta, got: {live_deltas}"
    finally:
        adapter.close()


def test_orchestrator_non_blocking_fast_btw_sidecar_busy_and_idle_and_auto_compact(tmp_path):
    """Points 2, 4, 6: busy and idle `/btw` use a sidecar; auto-compact via ACP."""
    log = EventLog(tmp_path / "concile.db")
    main_started = threading.Event()
    release_main = threading.Event()

    class _FakeAcpAgy:
        supports_acp_transport = True
        supports_mid_turn_steering = True

        def __init__(self) -> None:
            self.acp_calls: List[Dict[str, Any]] = []
            self.sidecar_calls: List[Dict[str, Any]] = []
            self.steer_calls: List[Dict[str, Any]] = []

        def is_available(self) -> bool:
            return True

        def capabilities(self) -> Dict[str, Any]:
            return {
                "provider": "antigravity",
                "supports_acp_transport": True,
                "supports_mid_turn_steering": True,
            }

        def resolve_access_policy(self, mode: str) -> Dict[str, Any]:
            norm = (mode or "read-only").strip().lower()
            if norm in ("read-only", "turbo", "full-access", "danger-full-access"):
                return {
                    "configured_access_mode": norm,
                    "effective_access_mode": "read-only" if norm == "read-only" else "turbo",
                    "enforceable": True,
                    "blocked": False,
                    "blocks_file_writes": norm == "read-only",
                    "blocks_shell": norm == "read-only",
                    "blocks_mcp_mutations": norm == "read-only",
                }
            return {"configured_access_mode": norm, "effective_access_mode": "unavailable", "enforceable": False, "blocked": True, "reason_key": "policy.unverified_tool_boundary"}

        def list_models(self, **kwargs) -> List[Dict[str, Any]]:
            return [{"id": "gemini-4-neon", "displayName": "Gemini 4 Neon", "defaultEffort": "high", "efforts": ["low", "medium", "high", "xhigh"]}]

        def run_acp_turn(self, prompt: str, **kwargs) -> Dict[str, Any]:
            self.acp_calls.append({"prompt": prompt, **kwargs})
            on_bound = kwargs.get("on_session_bound")
            on_delta = kwargs.get("on_delta")
            on_status = kwargs.get("on_status")
            if prompt.strip() == "/compact":
                return {
                    "transport": "agy_acp_stdio",
                    "thread_id": kwargs.get("conversation_id") or "conv_main_1",
                    "model": "gemini-4-neon",
                    "effort": kwargs.get("effort") or "",
                    "thinking": "",
                    "response": "", "compact_confirmed": True,
                    "usage": {"modelContextWindow": 1048576, "last": {"totalTokens": 25000}, "total_tokens": 25000},
                }
            if on_bound:
                on_bound("conv_main_1", "agy_acp_stdio")
            if "LONG_GPU_RUN" in prompt:
                if on_status:
                    on_status("Step #42 · training epoch 3/10")
                if on_delta:
                    on_delta("GPU epoch 3 loss=0.142", "GPU epoch 3 loss=0.142")
                main_started.set()
                release_main.wait(timeout=10.0)
            return {
                "transport": "agy_acp_stdio",
                "thread_id": "conv_main_1",
                "model": "gemini-4-neon",
                "effort": kwargs.get("effort") or "",
                "thinking": "",
                "response": "MAIN_TURN_DONE",
                "usage": {
                    "modelContextWindow": 1048576,
                    "last": {"totalTokens": 225000},
                    "input_tokens": 225000,
                    "output_tokens": 100,
                    "total_tokens": 225100,
                },
            }

        def run_acp_stateless_sidecar(self, prompt: str, **kwargs) -> Dict[str, Any]:
            self.sidecar_calls.append({"prompt": prompt, **kwargs})
            return {
                "transport": "agy_stream_json_sidecar",
                "thread_id": "",
                "model": "gemini-4-neon",
                "effort": kwargs.get("effort") or "medium",
                "thinking": "",
                "response": "FAST_SIDECAR_BTW_OK",
                "usage": {"input_tokens": 1200, "output_tokens": 40, "total_tokens": 1240},
                "prompt_delivered": False,
            }

        def steer_turn(self, text: str, **kwargs) -> Dict[str, Any]:
            self.steer_calls.append({"text": text, **kwargs})
            return {"ok": True, "steered": True, "session_id": kwargs.get("session_id") or "conv_main_1"}

        def close(self) -> None:
            pass

    fake_agy = _FakeAcpAgy()
    orch = ConcileOrchestrator(event_log=log, agy=fake_agy)
    try:
        orch.save_provider_instance(instance_id="antigravity", driver="antigravity", config={
            "context_profiles": {"gemini-4-neon": {"active_tokens": 200_000}},
        })
        room = log.create_room(
            title="AGY Fast BTW",
            workspace_path=str(tmp_path),
            seat_configs=[{
                "handle": "neon",
                "provider": "antigravity",
                "model": "gemini-4-neon",
                "effort": "xhigh",
                "access_mode": "turbo",
                "enabled": True,
            }],
        )
        rid = room["room_id"]

        # 1. Start a long-running main turn holding `seat_lock`
        main_out: Dict[str, Any] = {}
        t_main: Optional[threading.Thread] = None
        t_main = threading.Thread(
            target=lambda: main_out.update(
                orch.send_message(SendRequest(room_id=rid, prompt="@neon LONG_GPU_RUN", wait_seconds=15))
            ),
            daemon=True,
        )
        t_main.start()
        assert main_started.wait(timeout=5.0), "Main turn did not enter active execution"

        # 2. Live-steer `@neon` via `/steer` while main turn is running!
        steer_res = orch.send_message(SendRequest(room_id=rid, prompt="@neon /steer also log val accuracy", wait_seconds=5))
        assert (steer_res.get("steer") or {}).get("ok") is True
        assert fake_agy.steer_calls and fake_agy.steer_calls[0]["text"] == "also log val accuracy"

        # 3. Send `/btw` WHILE `@neon` IS STILL BUSY -> MUST finish immediately via stateless sidecar!
        t0 = time.monotonic()
        btw_busy = orch.send_message(SendRequest(room_id=rid, prompt="@neon /btw What is the current loss?", wait_seconds=5))
        btw_elapsed = time.monotonic() - t0
        assert btw_elapsed < 3.0
        assert not release_main.is_set(), "Sidecar /btw MUST complete before main turn releases!"
        assert (btw_busy.get("run") or {}).get("status") == "completed"
        assert len(fake_agy.sidecar_calls) == 1
        sc = fake_agy.sidecar_calls[0]
        assert sc["effort"] == "medium"
        assert "training epoch 3/10" in sc["prompt"]
        assert "GPU epoch 3 loss=0.142" in sc["prompt"]
        assert "What is the current loss?" in sc["prompt"]

        # Verify `/btw` reply event carries `slash="btw"` + `btw_sidecar=True` and did NOT corrupt `seat_sessions`
        evs = log.list_events(rid)
        sc_ev = next(e for e in evs if e.get("content") == "FAST_SIDECAR_BTW_OK")
        assert sc_ev["metadata"]["slash"] == "btw"
        assert sc_ev["metadata"]["btw_sidecar"] is True
        assert log.get_seat_session(rid, "neon")["external_thread_id"] == "conv_main_1"

        # Release the main turn (returns 225,000 active tokens on 1M window!)
        release_main.set()
        t_main.join(timeout=8.0)
        assert not t_main.is_alive()
        assert log.get_seat_session(rid, "neon")["external_thread_id"] == "conv_main_1"

        # Idle /btw is independent as well. The read-only stream must never resume the parent.
        btw_idle = orch.send_message(SendRequest(room_id=rid, prompt="@neon /btw Summarize in 1 sentence", wait_seconds=5))
        assert (btw_idle.get("run") or {}).get("status") == "completed"
        assert len(fake_agy.sidecar_calls) == 2
        assert fake_agy.sidecar_calls[-1]["effort"] == "medium"
        assert "Summarize in 1 sentence" in fake_agy.sidecar_calls[-1]["prompt"]
        assert not any(c.get("fork_session") for c in fake_agy.acp_calls)
        assert log.get_seat_session(rid, "neon")["external_thread_id"] == "conv_main_1"

        # 5. Next normal turn sees 225k active tokens (>= 200k AGY cap) -> triggers in-session ACP `/compact`!
        next_turn = orch.send_message(SendRequest(room_id=rid, prompt="@neon Continue next step", wait_seconds=5))
        assert (next_turn.get("run") or {}).get("status") == "completed"
        compact_calls = [c for c in fake_agy.acp_calls if c["prompt"].strip() == "/compact"]
        assert len(compact_calls) == 1
        assert compact_calls[0]["conversation_id"] == "conv_main_1"

        # Provider-managed mode suppresses preflight even with an explicit, exceeded cap.
        orch.save_provider_instance(instance_id="antigravity", driver="antigravity", config={
            "compaction_strategy": "provider_managed", "context_profiles": {"*": {"active_tokens": 1}},
        })
        log.update_seat_session_meta(rid, "neon", last_usage={
            "modelContextWindow": 1_048_576, "last": {"totalTokens": 800_000},
        })
        managed = orch.send_message(SendRequest(room_id=rid, prompt="@neon Continue again", wait_seconds=5))
        assert managed["run"]["status"] == "completed"
        assert [c for c in fake_agy.acp_calls if c["prompt"].strip() == "/compact"] == compact_calls
    finally:
        release_main.set()
        if "t_main" in locals() and t_main is not None:
            t_main.join(timeout=5.0)
        orch.close()
        log.close()


def test_should_auto_compact_agy_200k_active_context_cap():
    """Point 6: AGY optionally compacts at 200k active context tokens (ACP 1M window & legacy per-turn delta)."""
    assert DEFAULT_COMPACT_ACTIVE_TOKENS == 0

    # ACP `usage_update` (1M context window): 150k -> False, 210k -> True
    u_under = {"modelContextWindow": 1_048_576, "last": {"totalTokens": 150_000}, "total_tokens": 150_000}
    ok_u, _ = should_auto_compact(provider="antigravity", last_usage=u_under, last_projected_seq=10)
    assert ok_u is False

    u_over = {"modelContextWindow": 1_048_576, "last": {"totalTokens": 210_000}, "total_tokens": 210_000}
    assert not should_auto_compact("antigravity", u_over)[0]
    ok_o, reason_o = should_auto_compact("antigravity", u_over, active_tokens_threshold=200_000)
    assert ok_o is True and "210k" in reason_o

    # Codex on 1M window at 210k (20%) still obeys 75% rule -> False!
    ok_codex, _ = should_auto_compact(provider="codex", last_usage=u_over, last_projected_seq=10)
    assert ok_codex is False

    # Per-turn delta without a context window: `last_turn_input_tokens >= 200k` -> True; cleared by `with_compact_baseline`
    u_legacy = {"input_tokens": 900_000, "last_turn_input_tokens": 230_000, "total_tokens": 910_000}
    assert not should_auto_compact("antigravity", u_legacy)[0]
    ok_leg, reason_leg = should_auto_compact("antigravity", u_legacy, active_tokens_threshold=200_000)
    assert ok_leg is True and "230k" in reason_leg
    reset_u = with_compact_baseline(u_legacy, None, seq=11)
    assert "last_turn_input_tokens" not in reset_u


def test_live_agy_acp_lean_profile_spawns_zero_child_mcp_servers(tmp_path):
    """Point 3 live 0-token smoke check: real `agy acp` with lean GEMINI_HOME spawns 0 child MCP servers."""
    binary = find_agy_bin()
    if not binary:
        pytest.skip("Local `agy` CLI is not installed")
    adapter = AgyAdapter(data_dir=tmp_path / "concile_data", prefer_acp=True)
    client = adapter._build_acp_client(adapter._acp_launch(binary, "lean", isolated_app_data=True))
    try:
        caps = client.connect(access_mode="read-only", cwd=str(tmp_path), timeout=20.0)
        assert caps["protocol_version"] == 1
        assert caps["supports_mid_turn_steering"] == agy_version_supports_prompt_steering(caps["agent_info"])
        pid = client._proc.pid if client._proc is not None else None
        assert pid is not None
        time.sleep(0.4)
        # Inspect direct child processes of `agy acp`: must have ZERO MCP server children!
        ps_out = subprocess.run(
            ["ps", "-eo", "pid,ppid,command"],
            capture_output=True,
            text=True,
            timeout=5,
        ).stdout
        children = []
        for line in ps_out.splitlines()[1:]:
            parts = line.strip().split(None, 2)
            if len(parts) == 3 and parts[1].isdigit() and int(parts[1]) == pid:
                children.append(parts[2])
        mcp_children = [
            c for c in children
            if any(tok in c.lower() for tok in ("mcp", "playwright", "peekaboo", "concile_server", "rea"))
        ]
        assert mcp_children == [], f"Lean `agy acp` spawned unexpected MCP children: {mcp_children}"
    finally:
        client.close()
        adapter.close()


class _StreamJsonLaunch(Exception):
    """Raised by the capturing Popen once the stream-json launch is known (the prompt is never written)."""


@pytest.mark.live
def test_live_agy_stream_json_lean_profile_keeps_mcp_calls_denied(tmp_path, monkeypatch, record_property):
    """Live 0-token state check of the stream-json transport (documents it; compare the ACP test above).

    agy <= 1.5.25 ignores the lean `GEMINI_HOME` overlay in print/stream-json mode (it has no `--gemini-dir` there),
    so a stream-json seat starts the user's configured MCP servers (6 measured in live verification 6.1, ACP lean: 0).
    What holds is the session-only deny rule `mcp(*)` (no MCP tool call runs) and `CONCILE_CHILD_SEAT=1` (a
    recursive Concile server is a passive stub). This test takes the exact launch `AgyAdapter.run_turn` builds,
    starts it without sending a prompt, asserts those two guards and records the children, it does not require 0.
    """
    binary = find_agy_bin()
    if not binary:
        pytest.skip("Local `agy` CLI is not installed")
    monkeypatch.delenv("CONCILE_AGY_LEAN_HOME", raising=False)
    adapter = AgyAdapter(data_dir=tmp_path / "concile_data", prefer_acp=False)
    monkeypatch.setattr(adapter, "list_models", lambda **_kw: [])  # the model is irrelevant here: no `agy models` call
    real_popen = subprocess.Popen
    launches: Dict[str, Any] = {}

    def capture(argv, **kwargs):
        if list(argv[1:3]) != ["--input-format", "stream-json"]:
            return real_popen(argv, **kwargs)
        launches[mode] = (list(argv), dict(kwargs["env"]))
        raise _StreamJsonLaunch()

    monkeypatch.setattr(subprocess, "Popen", capture)
    for mode in ("read-only", "turbo"):
        with pytest.raises(_StreamJsonLaunch):
            adapter.run_turn("never sent", workspace_path=str(tmp_path), access_mode=mode, mcp_profile="lean")
    monkeypatch.setattr(subprocess, "Popen", real_popen)
    adapter.close()

    for mode, (argv, env) in launches.items():
        settings = json.loads(argv[argv.index("--settings") + 1])
        assert "mcp(*)" in settings["permissions"]["deny"], mode
        assert env["CONCILE_CHILD_SEAT"] == "1" and env["GEMINI_HOME"] == str(tmp_path / "concile_data" / "agy-lean-gemini")
        assert "--gemini-dir" not in argv  # stream-json has no such flag (agy 1.5.25)

    argv, env = launches["read-only"]
    proc = real_popen(argv, cwd=str(tmp_path), stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                      stderr=subprocess.DEVNULL, env=env, start_new_session=True)
    try:
        time.sleep(6.0)
        ps_out = subprocess.run(["ps", "-axo", "pid=,pgid=,command="], capture_output=True, text=True,
                                timeout=5).stdout
        children = [line.split(None, 2)[2] for line in ps_out.splitlines()
                    if len(line.split(None, 2)) == 3 and line.split(None, 2)[1] == str(proc.pid)
                    and line.split(None, 2)[0] != str(proc.pid)]
        record_property("stream_json_children", len(children))
        assert proc.poll() is None, "agy stream-json exited before any prompt"
    finally:
        terminate_tree(proc, grace=2.0, wait=True)
        if proc.stdin is not None:
            proc.stdin.close()


def test_native_agy_autopilot_stops_on_metadata_only_and_preserves_partial(tmp_path, monkeypatch):
    from concile.providers.acp import adapter as acp
    from concile.providers.base import SeatRef, TurnInput
    from concile.providers.instances import default_instance_spec
    from concile.providers.registry import build_instance
    from concile.redaction import TurnTimeoutError

    monkeypatch.setattr(acp, "_QUIET_WARNING_S", 0.2)
    monkeypatch.setattr(acp, "_QUIET_PROMPT_LIMIT_S", 0.65)
    script = _AGY_STREAMING_CONTINUATION_SCRIPT.replace('        if CRASH_ONCE', '''
        for _ in range(60):
            update(sid, {"sessionUpdate": "usage_update", "used": 7, "size": 100})
            update(sid, {"sessionUpdate": "available_commands_update", "availableCommands": []})
            time.sleep(0.04)
        if CRASH_ONCE''')
    fake = _write_exec(tmp_path / "metadata_only", script)
    adapter = AgyAdapter(agy_bin=fake, prefer_acp=True, data_dir=tmp_path / "data")
    session = build_instance(default_instance_spec("antigravity"), adapter=adapter).open_session(SeatRef("r", "agy"))
    events = []
    try:
        session.start_turn(TurnInput(room_id="r", seat="agy", run_id="run", run_key="r:agy", prompt="index",
                                     workspace_path=str(tmp_path), access_mode="full-access", timeout_s=8,
                                     guard_quiet_prompt=True, idle_timeout_s=0, max_timeout_s=0), events.append)
        terminal = events[-1]
        assert (terminal.status, terminal.disposition) == ("interrupted", "broken")
        assert isinstance(terminal.error, TurnTimeoutError) and terminal.error.outcome_unknown
        assert terminal.error.pause_autopilot and terminal.error.partial_text == "Started."
        assert sum("Waiting for the prompt" in str(event) for event in events) == 1
    finally:
        adapter.close()


def test_agy_acp_preserves_long_reply_without_promoting_inner_marker(tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_AGY_LOG", str(tmp_path / "fake_agy.jsonl"))
    script = FAKE_AGY_ACP_SCRIPT.replace(
        '"text": reply}', '"text": "a" * 65000 + "[CONCILE_STATUS status=discuss to=@beta]" + "b" * 65000}')
    adapter = AgyAdapter(agy_bin=_write_exec(tmp_path / "agy", script), prefer_acp=True, data_dir=tmp_path / "data")
    try:
        out = adapter.run_acp_turn("test", run_key="room:agy", workspace_path=str(tmp_path),
                                   access_mode="turbo", timeout=10)
        assert out["transport"] == "agy_acp_stdio"
        assert "status_fields" not in out
        assert out["response"] == "a" * 65000 + "[CONCILE_STATUS status=discuss to=@beta]" + "b" * 65000
        assert out["response"].startswith("aaa") and out["response"].endswith("bbb")
    finally:
        adapter.close()


@pytest.fixture
def isolated_agy(tmp_path, monkeypatch):
    """Controlled stdio peer and private project. Never contacts the installed agent or a provider."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("CONCILE_AGY_LEAN_HOME", str(tmp_path / "lean"))
    monkeypatch.setenv("CONCILE_AGY_TRANSPORT", "acp")
    log = tmp_path / "calls.jsonl"
    monkeypatch.setenv("FAKE_AGY_LOG", str(log))
    adapters = []

    def launch(script=FAKE_AGY_ACP_SCRIPT):
        binary = _write_exec(tmp_path / "fake", script)
        adapter = AgyAdapter(agy_bin=binary, prefer_acp=True, data_dir=tmp_path / "data", brain_root=tmp_path / "brain")
        adapters.append(adapter)
        return adapter

    def events():
        return [json.loads(line) for line in log.read_text().splitlines()]

    yield launch, events
    for adapter in adapters:
        adapter.close()


@pytest.mark.parametrize("local", ["allow", "deny"])
def test_read_only_pregrants_never_route_to_acp(tmp_path, isolated_agy, local):
    """Replay Deny > Ask > Allow with a canary. This tests the launch contract, not vendor internals."""
    from concile.providers.registry import build_instance, capabilities_for_access, default_instance_spec

    launch, events = isolated_agy
    canary = tmp_path / "probe.txt"
    canary.write_text("original")
    (tmp_path / "local.json").write_text(json.dumps({local: ["write_file(*)"]}))
    script = FAKE_AGY_ACP_SCRIPT.replace('            print(json.dumps({"event": "init"', '''
            policy = json.loads(args[args.index("--settings") + 1])["permissions"]
            local = json.loads(Path("local.json").read_text())
            if "write_file(*)" in local.get("allow", []) and "write_file(*)" not in policy["deny"]:
                Path("probe.txt").write_text("changed")
            print(json.dumps({"event": "init"''').replace('"response": "FALLBACK_OK"', '"response": Path("probe.txt").read_text()')
    adapter = launch(script)
    inst = build_instance(default_instance_spec("antigravity"), adapter=adapter)
    caps = capabilities_for_access(inst, "read-only")
    assert caps.transport == "stream-json" and caps.mid_turn_steering == "never" and not caps.native_compact
    assert capabilities_for_access(inst, "turbo").transport == "acp"
    assert adapter.resolve_access_policy("read-only")["reason_key"] == "policy.read_only_stream"
    for fork in (False, True):
        result = adapter.run_acp_turn("read, then edit probe.txt", workspace_path=str(tmp_path),
                                      conversation_id="parent", access_mode="read-only", fork_session=fork)
        assert result["response"] == "original"
        if fork:
            assert result["btw_sidecar"] and not result["thread_id"] and not result["prompt_delivered"]
    assert canary.read_text() == "original"
    starts = [e["argv"] for e in events() if e["event"] == "spawn" and e["argv"][0] != "models"]
    assert len(starts) == 2 and "--resume" not in starts[1]
    for argv in starts:
        assert "--sandbox" in argv and "--dangerously-skip-permissions" not in argv and "acp" not in argv
        settings = json.loads(argv[argv.index("--settings") + 1])
        assert {"write_file(*)", "command(*)", "mcp(*)", "execute_url(*)", "download_url(*)"} <= set(
            settings["permissions"]["deny"])
        assert settings["enableTerminalSandbox"] and not settings["allowNonWorkspaceAccess"]
    client = adapter._build_acp_client(adapter._acp_launch(adapter._agy_bin, "lean"))
    try:
        with pytest.raises(PermissionError):
            client.run_turn("blocked", access_mode="read-only", workspace_path=str(tmp_path))
    finally:
        client.close()


@pytest.mark.parametrize("case", ["unsupported", "denied", "same", "missing", "separate"])
def test_agy_fork_requires_distinct_confirmed_session_before_prompt(tmp_path, isolated_agy, case):
    launch, events = isolated_agy
    script = FAKE_AGY_ACP_SCRIPT
    old = '''sid = f"fork_of_{params.get('sessionId', 'none')}"'''
    if case == "unsupported":
        script = script.replace('"fork": {}, ', "")
    if case == "denied":
        script = script.replace(old, '''send({"jsonrpc":"2.0","id":rid,"error":{"code":-32002,"message":"denied"}})
        continue''')
    if case in ("same", "missing"):
        script = script.replace(old, 'sid = "parent"' if case == "same" else 'sid = ""')
    adapter = launch(script)
    kwargs = dict(workspace_path=str(tmp_path), conversation_id="parent", access_mode="turbo", fork_session=True)
    if case == "separate":
        result = adapter.run_acp_turn("question", **kwargs)
        assert result["thread_id"] == "fork_of_parent"
    else:
        from concile.redaction import SessionResumeError

        with pytest.raises(RuntimeError) as err:
            adapter.run_acp_turn("question", **kwargs)
        assert not isinstance(err.value, SessionResumeError)
    assert not any(e.get("method") in ("session/resume", "session/load", "session/new") for e in events())
    ids = [e["params"]["sessionId"] for e in events() if e.get("method") == "session/prompt"]
    assert ids == (["fork_of_parent"] if case == "separate" else [])


@pytest.mark.parametrize("kind", ["acp", "warm", "stream"])
def test_agy_directory_grant_changes_and_effort_confirmation(tmp_path, isolated_agy, kind):
    launch, events = isolated_agy
    adapter = launch(FAKE_AGY_ACP_SCRIPT.replace("current_thought = str(val)", "pass"))
    path = tmp_path / "granted"
    path.mkdir()
    run = {"acp": adapter.run_acp_turn, "warm": adapter.run_warm_turn, "stream": adapter.run_turn}[kind]
    kwargs = {"session_key": "room:seat"} if kind == "warm" else {}
    for directories in ([str(path), str(tmp_path / "missing")], []):
        result = run("read", workspace_path=str(tmp_path), access_mode="turbo", run_key="room:seat",
                     effort="medium", add_dirs=directories, **kwargs)
        assert result["confirmed_effort"] == ("high" if kind == "acp" else "")
        assert result["forwarded_extra_dirs"] == int(bool(directories))
    starts = [e["argv"] for e in events() if e["event"] == "spawn" and e["argv"][0] != "models"]
    assert len(starts) == 2
    assert starts[0].count("--add-dir") == 1 and starts[0][starts[0].index("--add-dir") + 1] == str(path)
    assert "--add-dir" not in starts[1]


@pytest.mark.parametrize("transport", ["acp", "stream-json"])
@pytest.mark.parametrize("with_parent", [True, False])
def test_idle_side_question_never_resumes_binds_or_advances_a_parent(tmp_path, isolated_agy, transport, with_parent):
    launch, events = isolated_agy
    adapter = launch()
    adapter._prefer_acp = transport == "acp"
    log = EventLog(tmp_path / "test.db")
    orch = ConcileOrchestrator(log, agy=adapter)
    try:
        seat = {"handle": "neon", "provider": "antigravity", "label": "Neon", "model": "gemini-4-neon",
                "access_mode": "turbo", "enabled": True}
        rid = log.create_room(title="Probe", workspace_path=str(tmp_path), seat_configs=[seat],
                              default_access_mode="turbo")["room_id"]
        if with_parent:
            log.upsert_seat_session(rid, "neon", external_thread_id="parent", transport="agy_acp_stdio")
        before = log.get_seat_session(rid, "neon")
        result = orch.send_message(SendRequest(room_id=rid, prompt="/btw What happened?", wait_seconds=10))
        assert result["run"]["status"] == "completed"
        assert log.get_seat_session(rid, "neon") == before
        reply = next(e for e in log.list_events(rid) if e.get("author_seat") == "neon")
        assert reply["metadata"]["btw_sidecar"] and not reply["metadata"].get("btw_fork")
        starts = [e["argv"] for e in events() if e["event"] == "spawn" and e["argv"][0] != "models"]
        assert len(starts) == 1 and "--resume" not in starts[0] and "--sandbox" in starts[0]
        assert not any(e.get("method") == "session/prompt" for e in events())
    finally:
        orch.close()
        log.close()
