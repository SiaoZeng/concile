"""Unit & isolated live 0-token probe tests for Concile Pi (`pi --mode rpc`) adapter."""

from __future__ import annotations

import json
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, List

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from concile import pi_adapter
from concile.pi_adapter import PiAdapter
from concile.providers.failure import classify_failure
from concile.providers import registry
from concile.providers.pi.protocol import PI_READ_ONLY_TOOLS, find_pi_bin, resolve_pi_access_policy
from concile.redaction import (
    TurnCancelledError,
    TurnExecutionError,
    TurnTimeoutError,
)


def _write_fake_pi(tmp_path: Path, name: str, script_body: str) -> Path:
    path = tmp_path / name
    path.write_text(f"#!{sys.executable}\n{script_body}", encoding="utf-8")
    path.chmod(0o755)
    return path


FAKE_PI_RPC_SCRIPT = r"""
import json, os, sys, threading, time

ARGV_LOG = os.environ.get("FAKE_PI_ARGV_LOG", "")
CMD_LOG = os.environ.get("FAKE_PI_CMD_LOG", "")

if ARGV_LOG:
    with open(ARGV_LOG, "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"pid": os.getpid(), "argv": sys.argv[1:]}) + "\n")

write_lock = threading.Lock()
state_lock = threading.Lock()
steer_event = threading.Event()
abort_event = threading.Event()
steered_messages = []

current_model = {"id": "gpt-6.2-sol", "name": "GPT-6.2 Sol", "provider": "openai-codex"}
current_thinking = "medium"
session_id = "pi_sess_001"
session_file = "/tmp/pi_sess_001.jsonl"
for idx, arg in enumerate(sys.argv[1:]):
    if arg == "--session" and idx + 1 < len(sys.argv[1:]):
        session_id = sys.argv[1:][idx + 1]
    elif arg == "--fork" and idx + 1 < len(sys.argv[1:]):
        session_id = sys.argv[1:][idx + 1] + "_fork"
    elif arg == "--thinking" and idx + 1 < len(sys.argv[1:]):
        current_thinking = sys.argv[1:][idx + 1]

def send(obj):
    raw = (json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8")
    with write_lock:
        sys.stdout.buffer.write(raw)
        sys.stdout.buffer.flush()

def log_cmd(obj):
    if CMD_LOG:
        with open(CMD_LOG, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(obj) + "\n")

def run_prompt_bg(prompt_text):
    steer_event.clear()
    abort_event.clear()
    steered_messages.clear()

    send({"type": "agent_start"})
    send({"type": "turn_start"})

    if "CRASH_MID_STREAM" in prompt_text:
        send({"type": "message_update", "usage": {"input": 10, "output": 2, "totalTokens": 12}, "assistantMessageEvent": {"type": "text_delta", "contentIndex": 0, "delta": "PI_PARTIAL_CRASH"}})
        sys.stderr.write("pi backend exploded\n")
        sys.stderr.flush()
        os._exit(2)

    if "ERROR_END" in prompt_text:
        send({"type": "message_update", "usage": {"input": 10, "output": 2, "totalTokens": 12}, "assistantMessageEvent": {"type": "text_delta", "contentIndex": 0, "delta": "PI_PARTIAL_ERR"}})
        send({
            "type": "message_end",
            "message": {
                "role": "assistant",
                "content": [{"type": "text", "text": "PI_PARTIAL_ERR"}],
                "stopReason": "error",
                "errorMessage": "rate limit 429",
            },
        })
        send({"type": "agent_end", "messages": [], "willRetry": False})
        send({"type": "agent_settled", "aborted": False})
        return

    if "WAIT_STEER" in prompt_text:
        send({"type": "message_update", "usage": {}, "assistantMessageEvent": {"type": "text_delta", "contentIndex": 0, "delta": "initial|"}})
        steer_event.wait(timeout=5.0)
        joined = ",".join(steered_messages)
        send({"type": "message_update", "usage": {"input": 20, "output": 10, "totalTokens": 30}, "assistantMessageEvent": {"type": "text_delta", "contentIndex": 0, "delta": f"steered:{joined}"}})
        send({"type": "turn_end", "message": {"role": "assistant", "content": [{"type": "text", "text": f"initial|steered:{joined}"}], "stopReason": "stop"}, "toolResults": []})
        send({"type": "agent_end", "messages": [], "willRetry": False})
        send({"type": "agent_settled", "aborted": False})
        return

    if "WAIT_ABORT" in prompt_text:
        send({"type": "message_update", "usage": {}, "assistantMessageEvent": {"type": "text_delta", "contentIndex": 0, "delta": "PI_PARTIAL_ABORT"}})
        abort_event.wait(timeout=5.0)
        send({"type": "turn_end", "message": {"role": "assistant", "content": [{"type": "text", "text": "PI_PARTIAL_ABORT"}], "stopReason": "aborted"}, "toolResults": []})
        send({"type": "agent_end", "messages": [], "willRetry": False})
        send({"type": "agent_settled", "aborted": True})
        return

    if "HANG_TIMEOUT" in prompt_text:
        send({"type": "message_update", "usage": {}, "assistantMessageEvent": {"type": "text_delta", "contentIndex": 0, "delta": "PI_PARTIAL_TIMEOUT"}})
        time.sleep(10)
        return

    # Standard rich streaming turn with thinking, tool execution, U+2028 in JSON string, and usage/cost
    send({"type": "message_update", "usage": {"input": 50, "output": 5, "totalTokens": 55}, "assistantMessageEvent": {"type": "thinking_delta", "contentIndex": 0, "delta": "Checking codebase..."}})
    send({"type": "tool_execution_start", "toolCallId": "tc1", "toolName": "read", "args": {"path": "README.md"}})
    send({"type": "tool_execution_end", "toolCallId": "tc1", "toolName": "read", "result": {"content": []}, "isError": False, "durationMs": 12})
    # Include Unicode U+2028 inside JSON string to verify strict LF-only byte framing!
    text_chunk = f"Pi({os.getpid()}|{current_model['id']}|{current_thinking}):\u2028{prompt_text}"
    send({"type": "message_update", "usage": {"input": 50, "output": 20, "totalTokens": 70, "cost": {"input": 0.001, "output": 0.002, "total": 0.003}}, "assistantMessageEvent": {"type": "text_delta", "contentIndex": 1, "delta": text_chunk}})
    send({
        "type": "turn_end",
        "message": {
            "role": "assistant",
            "content": [
                {"type": "thinking", "thinking": "Checking codebase..."},
                {"type": "text", "text": text_chunk},
            ],
            "usage": {"input": 50, "output": 20, "totalTokens": 70, "cost": {"input": 0.001, "output": 0.002, "total": 0.003}},
            "stopReason": "stop",
        },
        "toolResults": [],
    })
    send({"type": "agent_end", "messages": [], "willRetry": False})
    send({"type": "agent_settled", "aborted": False})

while True:
    raw = sys.stdin.buffer.readline()
    if not raw:
        break
    line = raw.decode("utf-8", errors="replace").strip()
    if not line:
        continue
    cmd = json.loads(line)
    log_cmd(cmd)
    cid = cmd.get("id")
    ctype = cmd.get("type")

    if ctype == "get_state":
        send({
            "id": cid,
            "type": "response",
            "command": "get_state",
            "success": True,
            "data": {
                "model": current_model,
                "thinkingLevel": current_thinking,
                "isStreaming": False,
                "sessionId": session_id,
                "sessionFile": session_file,
            },
        })
    elif ctype == "get_available_models":
        send({
            "id": cid,
            "type": "response",
            "command": "get_available_models",
            "success": True,
            "data": {
                "models": [
                    {
                        "id": "gpt-6.2-sol",
                        "name": "GPT-6.2 Sol",
                        "provider": "openai-codex",
                        "reasoning": True,
                        "contextWindow": 500000,
                        "thinkingLevelMap": {"off": None, "low": "low", "medium": "medium", "high": "high", "xhigh": "xhigh"},
                    },
                    {
                        "id": "fast-chat",
                        "name": "Fast Chat",
                        "provider": "local",
                        "reasoning": False,
                        "contextWindow": 64000,
                    },
                ]
            },
        })
    elif ctype == "set_model":
        if cmd.get("modelId") == "slow-model":
            time.sleep(1.5)  # a Stop lands while this command is in flight
        current_model = {
            "id": cmd.get("modelId", current_model["id"]),
            "name": cmd.get("modelId", current_model["id"]),
            "provider": cmd.get("provider", current_model["provider"]),
        }
        send({"id": cid, "type": "response", "command": "set_model", "success": True, "data": current_model})
    elif ctype == "set_thinking_level":
        current_thinking = cmd.get("level", current_thinking)
        send({"id": cid, "type": "response", "command": "set_thinking_level", "success": True})
    elif ctype == "prompt" and cmd.get("streamingBehavior") == "steer":
        # Pi >= 0.32.2: `prompt` + streamingBehavior "steer" queues a steering message mid-run.
        steered_messages.append(cmd.get("message", ""))
        steer_event.set()
        send({"id": cid, "type": "response", "command": "prompt", "success": True, "data": {"disposition": "queued"}})
    elif ctype == "prompt":
        msg_text = cmd.get("message", "")
        if "REJECT_PROMPT" in msg_text:
            send({"id": cid, "type": "response", "command": "prompt", "success": False, "error": "session busy"})
        elif "NO_PROMPT_ACK" in msg_text:
            # The run starts, but the answer to `prompt` never arrives (slow preflight / extension hook).
            threading.Thread(target=run_prompt_bg, args=("WAIT_ABORT",), daemon=True).start()
        elif "EXIT_ON_PROMPT" in msg_text:
            os._exit(3)
        else:
            send({"id": cid, "type": "response", "command": "prompt", "success": True, "data": {"disposition": "started"}})
            threading.Thread(target=run_prompt_bg, args=(msg_text,), daemon=True).start()
    elif ctype == "steer":
        steered_messages.append(cmd.get("message", ""))
        steer_event.set()
        send({"id": cid, "type": "response", "command": "steer", "success": True, "data": {"disposition": "queued"}})
    elif ctype == "abort":
        abort_event.set()
        send({"id": cid, "type": "response", "command": "abort", "success": True})
"""


def test_pi_access_policy_modes():
    ro = resolve_pi_access_policy("read-only")
    assert ro["configured_access_mode"] == "read-only"
    assert ro["effective_access_mode"] == "read-only"
    assert ro["enforceable"] is True
    assert ro["blocked"] is False
    assert ro["blocks_file_writes"] is True
    assert ro["blocks_shell"] is True
    assert ro["blocks_mcp_mutations"] is True
    assert ro["reason_key"] == ""
    assert ro["cli_flags"] == ["--tools", PI_READ_ONLY_TOOLS, "--no-mcp", "--no-extensions"]
    assert PI_READ_ONLY_TOOLS == "read,grep,find,ls"

    ws = resolve_pi_access_policy("workspace-edit")
    assert ws["configured_access_mode"] == "workspace-edit"
    assert ws["effective_access_mode"] == "unavailable"
    assert ws["blocked"] and not ws["enforceable"]

    for mode in ("full-access", "turbo"):
        full = resolve_pi_access_policy(mode)
        assert full["effective_access_mode"] == "full-access"
        assert full["enforceable"] is True
        assert full["blocked"] is False
        assert full["blocks_file_writes"] is False
        assert full["blocks_shell"] is False
        assert full["blocks_mcp_mutations"] is False
        assert full["cli_flags"] == []


def test_pi_rpc_streaming_session_bind_warm_followup_and_flags(tmp_path):
    fake_pi = _write_fake_pi(tmp_path, "fake_pi", FAKE_PI_RPC_SCRIPT)
    argv_log = tmp_path / "argv.jsonl"
    cmd_log = tmp_path / "cmds.jsonl"
    sess_dir = tmp_path / "sessions"
    sess_dir.mkdir()

    adapter = PiAdapter(
        pi_bin=str(fake_pi),
        session_dir=str(sess_dir),
        env={"FAKE_PI_ARGV_LOG": str(argv_log), "FAKE_PI_CMD_LOG": str(cmd_log)},
    )
    try:
        caps = adapter.capabilities()
        assert registry.capabilities_for("pi").warm_followup is True  # declared by the driver, not the adapter
        assert caps["supports_mid_turn_steering"] is True

        order: List[str] = []
        deltas: List[str] = []
        thoughts: List[str] = []
        statuses: List[str] = []

        res1 = adapter.run_turn(
            "Review src/main.py",
            run_key="room1:pi",
            workspace_path=str(tmp_path),
            access_mode="read-only",
            thinking="high",
            on_session_bound=lambda sid, tr: order.append(f"bound:{sid}:{tr}"),
            on_context_delivered=lambda: order.append("delivered"),
            on_delta=lambda full, _: deltas.append(full),
            on_thinking=lambda full, _: thoughts.append(full),
            on_status=lambda st: statuses.append(st),
        )
        assert res1["transport"] == "pi_rpc_stdio"
        assert res1["session_id"] == "pi_sess_001"
        assert res1["thread_id"] == "pi_sess_001"
        assert res1["thinking"] == "Checking codebase..."
        assert "Review src/main.py" in res1["response"]
        assert "\u2028" in res1["response"]
        assert res1["usage"]["totalTokens"] == 70
        assert res1["cost"]["total"] == 0.003
        assert res1["tool_calls"][0]["tool_name"] == "read"
        assert res1["tool_calls"][0]["status"] == "completed"
        assert order == ["bound:pi_sess_001:pi_rpc_stdio", "delivered"]
        assert deltas and "Review src/main.py" in deltas[-1]
        assert thoughts and thoughts[-1] == "Checking codebase..."
        assert any("read" in s for s in statuses)

        # Verify exact read-only CLI flags passed to subprocess
        spawns = [json.loads(ln) for ln in argv_log.read_text(encoding="utf-8").splitlines() if ln.strip()]
        assert len(spawns) == 1
        argv1 = spawns[0]["argv"]
        assert argv1[:7] == ["--mode", "rpc", "--tools", "read,grep,find,ls", "--no-mcp", "--no-extensions", "--session-dir"]
        assert "--thinking" in argv1 and argv1[argv1.index("--thinking") + 1] == "high"

        # Warm follow-up on SAME session_id reuses the live process (no second spawn!) and updates model/thinking
        res2 = adapter.run_turn(
            "Now summarize",
            run_key="room1:pi",
            workspace_path=str(tmp_path),
            session_id=res1["session_id"],
            access_mode="read-only",
            model="anthropic/claude-sonnet-4-5",
            thinking="low",
        )
        spawns_after = [json.loads(ln) for ln in argv_log.read_text(encoding="utf-8").splitlines() if ln.strip()]
        assert len(spawns_after) == 1  # Warm follow-up reused same subprocess!
        assert "claude-sonnet-4-5|low" in res2["response"]

        # Fork spawns a new process and preserves the read-only tool restriction
        res_fork = adapter.run_turn(
            "Fork branch",
            workspace_path=str(tmp_path),
            session_id="pi_sess_001",
            fork_session=True,
            access_mode="read-only",
        )
        assert res_fork["session_id"] == "pi_sess_001_fork"
        spawns_fork = [json.loads(ln) for ln in argv_log.read_text(encoding="utf-8").splitlines() if ln.strip()]
        assert len(spawns_fork) == 2
        argv_fork = spawns_fork[1]["argv"]
        assert "--tools" in argv_fork and argv_fork[argv_fork.index("--tools") + 1] == PI_READ_ONLY_TOOLS
        assert "--no-mcp" in argv_fork
        assert "--no-extensions" in argv_fork
        assert "--fork" in argv_fork and argv_fork[argv_fork.index("--fork") + 1] == "pi_sess_001"
    finally:
        adapter.close()


def test_pi_rpc_steer_and_abort(tmp_path):
    fake_pi = _write_fake_pi(tmp_path, "fake_pi_ctrl", FAKE_PI_RPC_SCRIPT)
    adapter = PiAdapter(pi_bin=str(fake_pi))
    try:
        # 1. Mid-turn steering via `prompt` + streamingBehavior "steer"
        started_ev = threading.Event()
        res_box: List[Dict[str, Any]] = []
        err_box: List[BaseException] = []

        def _run_steer() -> None:
            try:
                res = adapter.run_turn(
                    "WAIT_STEER",
                    run_key="room2:pi",
                    workspace_path=str(tmp_path),
                    timeout=10,
                    on_delta=lambda full, _: started_ev.set() if "initial|" in full else None,
                )
                res_box.append(res)
            except BaseException as exc:  # noqa: BLE001 - surfaced to the test thread
                err_box.append(exc)

        t1 = threading.Thread(target=_run_steer)
        t1.start()
        assert started_ev.wait(timeout=5.0)
        steer_ack = adapter.steer("focus on security", run_key="room2:pi")
        assert steer_ack["ok"] is True
        assert steer_ack["data"]["disposition"] == "queued"
        t1.join(timeout=5.0)
        assert not err_box
        assert res_box[0]["response"] == "initial|steered:focus on security"

        # 2. Mid-turn cancellation via `cancel(run_key)` -> `abort` -> TurnCancelledError with partial text
        abort_started = threading.Event()
        abort_err: List[BaseException] = []

        def _run_abort() -> None:
            try:
                adapter.run_turn(
                    "WAIT_ABORT",
                    run_key="room3:pi",
                    workspace_path=str(tmp_path),
                    timeout=10,
                    on_delta=lambda full, _: abort_started.set() if "PI_PARTIAL_ABORT" in full else None,
                )
            except BaseException as exc:  # noqa: BLE001 - surfaced to the test thread
                abort_err.append(exc)

        t2 = threading.Thread(target=_run_abort)
        t2.start()
        assert abort_started.wait(timeout=5.0)
        assert adapter.cancel("room3:pi") is True
        t2.join(timeout=5.0)
        assert len(abort_err) == 1 and isinstance(abort_err[0], TurnCancelledError)
        assert abort_err[0].partial_text == "PI_PARTIAL_ABORT"
    finally:
        adapter.close()


def test_pi_rpc_list_models_and_fallback(tmp_path):
    fake_pi = _write_fake_pi(tmp_path, "fake_pi_models", FAKE_PI_RPC_SCRIPT)
    adapter = PiAdapter(pi_bin=str(fake_pi))
    try:
        models = adapter.list_models(force_refresh=True)
        assert len(models) == 2
        assert models[0]["id"] == "openai-codex/gpt-6.2-sol"
        assert models[0]["reasoning"] is True
        assert "xhigh" in models[0]["efforts"]
        assert models[1]["id"] == "local/fast-chat"
        assert models[1]["efforts"] == ["off"]
    finally:
        adapter.close()

    # Missing binary safely falls back to static fallback list
    missing = PiAdapter(pi_bin=str(tmp_path / "nonexistent_pi_bin"))
    fallback = missing.list_models(force_refresh=True)
    assert len(fallback) >= 1
    assert all("id" in m and "efforts" in m for m in fallback)


def test_pi_rpc_errors_and_timeout_preserve_partial_text(tmp_path):
    fake_pi = _write_fake_pi(tmp_path, "fake_pi_err", FAKE_PI_RPC_SCRIPT)
    adapter = PiAdapter(pi_bin=str(fake_pi))
    try:
        # 1. Assistant stopReason=error preserves partial text
        with pytest.raises(TurnExecutionError) as exc_err:
            adapter.run_turn("ERROR_END", workspace_path=str(tmp_path), timeout=10, no_session=True)
        assert exc_err.value.partial_text == "PI_PARTIAL_ERR"
        assert "rate limit 429" in str(exc_err.value)

        # 2. Non-zero crash mid-stream preserves partial text and exit_code
        with pytest.raises(TurnExecutionError) as exc_crash:
            adapter.run_turn("CRASH_MID_STREAM", workspace_path=str(tmp_path), timeout=10, no_session=True)
        assert exc_crash.value.partial_text == "PI_PARTIAL_CRASH"
        assert exc_crash.value.exit_code == 2

        # 3. Rejected prompt does NOT fire on_context_delivered
        delivered = []
        with pytest.raises(TurnExecutionError, match="session busy"):
            adapter.run_turn(
                "REJECT_PROMPT",
                workspace_path=str(tmp_path),
                timeout=10,
                no_session=True,
                on_context_delivered=lambda: delivered.append(True),
            )
        assert delivered == []

        # 4. Timeout preserves partial text
        with pytest.raises(TurnTimeoutError) as exc_to:
            adapter.run_turn("HANG_TIMEOUT", workspace_path=str(tmp_path), timeout=1, idle_timeout=1, no_session=True)
        assert exc_to.value.partial_text == "PI_PARTIAL_TIMEOUT"
        assert exc_to.value.outcome_unknown is True
    finally:
        adapter.close()


def test_pi_live_zero_token_get_state_and_models():
    """Isolated 0-LLM-token live probe against installed `pi` binary (skipped if missing)."""
    if not find_pi_bin():
        pytest.skip("Local `pi` binary is not installed")
    adapter = PiAdapter()
    try:
        state = adapter.get_state(access_mode="read-only", no_session=True, timeout=15.0)
        assert isinstance(state, dict)
        assert state.get("sessionId")
        assert state.get("isStreaming") is False

        models = adapter.list_models(force_refresh=True)
        assert isinstance(models, list) and len(models) > 0
        assert all(isinstance(m.get("id"), str) and m["id"] for m in models)
    finally:
        adapter.close()


def test_namespaced_pi_selectors_reach_matching_rpc_routes(tmp_path):
    models = [{"provider": p, "id": model} for p, model in [
        ("one", "org/model"), ("two", "org/model"), ("two", "org/unique"), ("two", "org/model")]]
    script = FAKE_PI_RPC_SCRIPT.replace('"models": [', '"models": ' + repr(models) + ', "unused": [')
    binary = _write_fake_pi(tmp_path, "pi_routes", script)
    log = tmp_path / "commands"
    adapter = PiAdapter(pi_bin=str(binary), env={"FAKE_PI_CMD_LOG": str(log)})
    try:
        ids = [m["id"] for m in adapter.list_models(force_refresh=True)]
        assert ids == ["one/org/model", "two/org/model", "two/org/unique"]
        for selector in [*ids[:2], "org/unique"]:
            result = adapter.run_turn("check", model=selector, workspace_path=str(tmp_path), no_session=True)
            assert result["model"] == (ids[2] if selector == "org/unique" else selector)
        with pytest.raises(ValueError, match="Ambiguous"):
            adapter.run_turn("do not send", model="org/model", workspace_path=str(tmp_path), no_session=True)
        commands = [json.loads(line) for line in log.read_text().splitlines()]
        assert [(c["provider"], c["modelId"]) for c in commands if c["type"] == "set_model"] == [
            ("one", "org/model"), ("two", "org/model"), ("two", "org/unique")]
        assert sum(c["type"] == "prompt" for c in commands) == 3
    finally:
        adapter.close()


def _cmd_types(log: Path) -> List[str]:
    if not log.exists():
        return []
    return [json.loads(line).get("type") for line in log.read_text(encoding="utf-8").splitlines() if line.strip()]


@pytest.mark.parametrize("prompt", ["NO_PROMPT_ACK", "EXIT_ON_PROMPT"])
def test_pi_unanswered_prompt_aborts_the_run_and_retires_the_warm_process(tmp_path, monkeypatch, prompt):
    """A `prompt` Pi never answered (timeout, connection lost after the send) may already run: the turn aborts
    it, ends as `outcome_unknown`, and the warm process leaves the pool instead of carrying an orphan run."""
    monkeypatch.setattr(pi_adapter, "_PROMPT_ACK_TIMEOUT_BOUNDS", (0.5, 0.5))
    fake_pi = _write_fake_pi(tmp_path, "fake_pi_ack", FAKE_PI_RPC_SCRIPT)
    argv_log, cmd_log = tmp_path / "argv.jsonl", tmp_path / "cmd.jsonl"
    adapter = PiAdapter(pi_bin=str(fake_pi), env={"FAKE_PI_ARGV_LOG": str(argv_log), "FAKE_PI_CMD_LOG": str(cmd_log)})
    delivered: List[bool] = []
    try:
        with pytest.raises(TurnExecutionError) as info:
            adapter.run_turn(prompt, run_key="room:pi", workspace_path=str(tmp_path), access_mode="full-access",
                             timeout=10, idle_timeout=10, on_context_delivered=lambda: delivered.append(True))
        assert info.value.outcome_unknown is True and classify_failure(info.value).cls == "outcome_unknown"
        assert delivered == []
        if prompt == "NO_PROMPT_ACK":
            assert _cmd_types(cmd_log)[-2:] == ["prompt", "abort"]
        assert adapter._warm.peek("pi_sess_001") is None, "the warm process must not serve the next turn"
        assert adapter.cancel("room:pi") is False
        # The next turn resumes the session in a fresh process.
        res = adapter.run_turn("hello again", run_key="room:pi", workspace_path=str(tmp_path),
                               session_id="pi_sess_001", access_mode="full-access", timeout=10)
        assert "hello again" in res["response"]
        assert len(argv_log.read_text(encoding="utf-8").splitlines()) == 2
    finally:
        adapter.close()


def test_pi_stop_during_set_model_ends_cancelled_without_restarting_pi(tmp_path):
    """A Stop while `set_model` is in flight closes the process: the turn ends as cancelled (not as a provider
    error) and no new `pi` process is started for the stopped turn."""
    fake_pi = _write_fake_pi(tmp_path, "fake_pi_stop", FAKE_PI_RPC_SCRIPT)
    argv_log, cmd_log = tmp_path / "argv.jsonl", tmp_path / "cmd.jsonl"
    adapter = PiAdapter(pi_bin=str(fake_pi), env={"FAKE_PI_ARGV_LOG": str(argv_log), "FAKE_PI_CMD_LOG": str(cmd_log)})
    box: Dict[str, Any] = {}

    def turn() -> None:
        try:
            box["result"] = adapter.run_turn("hello", run_key="room:pi", workspace_path=str(tmp_path),
                                             model="local/slow-model", access_mode="full-access", timeout=30)
        except BaseException as exc:  # noqa: BLE001 - the test inspects the turn's exception
            box["error"] = exc

    worker = threading.Thread(target=turn)
    worker.start()
    try:
        deadline = time.monotonic() + 10
        while "set_model" not in _cmd_types(cmd_log) and time.monotonic() < deadline:
            time.sleep(0.02)
        assert "set_model" in _cmd_types(cmd_log)
        assert adapter.cancel("room:pi") is True
        worker.join(15)
        assert not worker.is_alive()
        assert isinstance(box.get("error"), TurnCancelledError), box
        assert "prompt" not in _cmd_types(cmd_log)
        assert len(argv_log.read_text(encoding="utf-8").splitlines()) == 1
    finally:
        adapter.close()

