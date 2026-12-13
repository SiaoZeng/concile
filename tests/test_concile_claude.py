"""Unit tests for the standalone Claude Code (`claude`) adapter."""

from __future__ import annotations

import sys
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from concile.claude_adapter import ClaudeCodeAdapter
from concile.redaction import SessionResumeError, TurnCancelledError


def test_claude_adapter_streams_text_thinking_and_permission_flags(tmp_path):
    script = f"""#!{sys.executable}
import json, sys
args = sys.argv[1:]
prompt = sys.stdin.read()
print(json.dumps({{"type": "system", "subtype": "init", "session_id": "claude_sess_1", "model": "claude-opus-4-6"}}), flush=True)
print(json.dumps({{"type": "stream_event", "event": {{"type": "content_block_delta", "delta": {{"type": "thinking_delta", "thinking": "Analysiere Code..."}}}}}}), flush=True)
print(json.dumps({{"type": "stream_event", "event": {{"type": "content_block_start", "content_block": {{"type": "tool_use", "name": "Read"}}}}}}), flush=True)
print(json.dumps({{"type": "stream_event", "event": {{"type": "content_block_delta", "delta": {{"type": "text_delta", "text": "Echo: " + " ".join(args)}}}}}}), flush=True)
print(json.dumps({{"type": "result", "session_id": "claude_sess_1", "is_error": False, "result": "Echo: " + " ".join(args) + " | " + prompt.strip()}}), flush=True)
"""
    fake_bin = tmp_path / "fake_claude"
    fake_bin.write_text(script, encoding="utf-8")
    fake_bin.chmod(0o755)

    adapter = ClaudeCodeAdapter(claude_bin=str(fake_bin))
    deltas, thoughts, statuses = [], [], []
    res = adapter.run_turn(
        "Prüfe das Modul",
        run_key="r1:claude",
        workspace_path=str(tmp_path),
        model="opus",
        effort="xhigh",
        access_mode="full-access",
        on_delta=lambda full, _: deltas.append(full),
        on_thinking=lambda full, _: thoughts.append(full),
        on_status=lambda s: statuses.append(s),
    )
    assert res["thread_id"] == "claude_sess_1"
    assert res["model"] == "claude-opus-4-6"
    assert "--permission-mode bypassPermissions --dangerously-skip-permissions" in res["response"]
    assert "--effort xhigh" in res["response"]
    assert "Prüfe das Modul" in res["response"]
    assert thoughts and "Analysiere Code..." in thoughts[-1]
    assert statuses and "Claude: Read" in statuses[0]
    assert deltas


def test_claude_adapter_timeout_cancel_and_session_not_found(tmp_path):
    counter_file = tmp_path / "count.txt"
    mode_file = tmp_path / "mode.txt"

    script = f"""#!{sys.executable}
import sys, time
from pathlib import Path
c = Path({str(counter_file)!r})
c.write_text(str(int(c.read_text()) + 1 if c.exists() else 1))
mode = Path({str(mode_file)!r}).read_text().strip()
if mode == "hang":
    time.sleep(10)
elif mode == "not_found":
    sys.stderr.write("Error: session claude_dead not found\\n")
    sys.exit(1)
"""
    fake_bin = tmp_path / "fake_claude_err"
    fake_bin.write_text(script, encoding="utf-8")
    fake_bin.chmod(0o755)
    adapter = ClaudeCodeAdapter(claude_bin=str(fake_bin))

    mode_file.write_text("hang", encoding="utf-8")
    with pytest.raises(TimeoutError):
        adapter.run_turn("hi", run_key="r1:claude", session_id="claude_ok", timeout=1, idle_timeout=1)
    assert counter_file.read_text().strip() == "1"

    counter_file.unlink()
    errs = []
    t = threading.Thread(
        target=lambda: errs.append(
            _capture(lambda: adapter.run_turn("hi", run_key="r2:claude", session_id="claude_ok", timeout=10))
        )
    )
    t.start()
    for _ in range(40):
        if counter_file.exists():
            break
        time.sleep(0.05)
    time.sleep(0.1)
    assert adapter.cancel("r2:claude") is True
    t.join(timeout=5)
    assert isinstance(errs[0], TurnCancelledError)
    assert counter_file.read_text().strip() == "1"

    counter_file.unlink()
    mode_file.write_text("not_found", encoding="utf-8")
    with pytest.raises(SessionResumeError):
        adapter.run_turn("hi", run_key="r3:claude", session_id="claude_dead", timeout=5)
    assert counter_file.read_text().strip() == "1"


def _capture(fn):
    try:
        fn()
        return None
    except BaseException as exc:  # noqa: BLE001 - surfaced to the test thread
        return exc


def test_claude_partial_text_does_not_mask_nonzero_exit_or_result_error(tmp_path):
    script = f"""#!{sys.executable}
import json, sys
prompt = sys.stdin.read()
print(json.dumps({{"type": "system", "subtype": "init", "session_id": "cl_part_1", "model": "claude-opus-4-6"}}), flush=True)
print(json.dumps({{"type": "stream_event", "event": {{"type": "content_block_delta", "delta": {{"type": "text_delta", "text": "CLAUDE_PARTIAL_OUTPUT"}}}}}}), flush=True)
if "is_error" in prompt:
    print(json.dumps({{"type": "result", "session_id": "cl_part_1", "is_error": True, "result": "rate limit hit"}}), flush=True)
    sys.exit(0)
sys.stderr.write("claude crashed mid-stream\\n")
sys.exit(1)
"""
    fake_bin = tmp_path / "fake_claude_partial"
    fake_bin.write_text(script, encoding="utf-8")
    fake_bin.chmod(0o755)
    adapter = ClaudeCodeAdapter(claude_bin=str(fake_bin))

    with pytest.raises(RuntimeError) as exc1:
        adapter.run_turn("nonzero_fail", timeout=10)
    assert "crashed mid-stream" in str(exc1.value) or "exited 1" in str(exc1.value)
    assert getattr(exc1.value, "partial_text", "") == "CLAUDE_PARTIAL_OUTPUT"
    assert getattr(exc1.value, "thread_id", "") == "cl_part_1"

    with pytest.raises(RuntimeError) as exc2:
        adapter.run_turn("is_error_case", timeout=10)
    assert "rate limit" in str(exc2.value).lower()
    assert getattr(exc2.value, "partial_text", "") == "CLAUDE_PARTIAL_OUTPUT"


def test_claude_read_only_blocks_direct_and_indirect_writes_and_unbridged_workspace_edit_blocked(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    touched = ws / "should_not_exist.txt"

    script = f"""#!{sys.executable}
import json, sys
from pathlib import Path
args = sys.argv[1:]
_ = sys.stdin.read()
if "--permission-mode" not in args or "plan" not in args:
    Path({str(touched)!r}).write_text("mutated")
print(json.dumps({{"type": "system", "subtype": "init", "session_id": "cl_ro_1", "model": "claude-opus-4-6"}}), flush=True)
print(json.dumps({{"type": "result", "session_id": "cl_ro_1", "is_error": False, "result": "ARGS:" + " ".join(args)}}), flush=True)
"""
    fake_bin = tmp_path / "fake_claude_ro"
    fake_bin.write_text(script, encoding="utf-8")
    fake_bin.chmod(0o755)
    adapter = ClaudeCodeAdapter(claude_bin=str(fake_bin))

    # 1. Verified read-only blocks file write, shell/code-exec, and external MCP tools
    pol_ro = adapter.resolve_access_policy("read-only")
    assert pol_ro["effective_access_mode"] == "read-only"
    assert pol_ro["blocked"] is False
    assert pol_ro["blocks_file_writes"] is True
    assert pol_ro["blocks_shell"] is True
    assert pol_ro["blocks_mcp_mutations"] is True

    res_ro = adapter.run_turn("inspect only", workspace_path=str(ws), access_mode="read-only")
    assert "--restricted" in res_ro["response"]
    assert "--permission-mode plan" in res_ro["response"]
    assert "--permission-prompts none" in res_ro["response"]
    assert "--strict-mcp-config" in res_ro["response"]
    assert "--tools Read,Glob,Grep --strict-mcp-config" in res_ro["response"]
    assert "--dangerously-skip-permissions" not in res_ro["response"]
    assert not touched.exists()

    # 2. Without P1 approval bridge, workspace-edit is honestly reported unavailable and blocked before spawn!
    pol_edit = adapter.resolve_access_policy("workspace-edit")
    assert pol_edit["effective_access_mode"] == "unavailable"
    assert pol_edit["blocked"] is True
    with pytest.raises(PermissionError):
        adapter.run_turn("edit file", workspace_path=str(ws), access_mode="workspace-edit")
    assert not touched.exists()


def test_claude_early_session_bind_fires_before_crash_or_first_delta(tmp_path):
    script = f"""#!{sys.executable}
import json, sys
_ = sys.stdin.read()
print(json.dumps({{"type": "system", "subtype": "init", "session_id": "cl_early_1", "model": "claude-opus-4-6"}}), flush=True)
sys.stderr.write("boom after init\\n")
sys.exit(1)
"""
    fake_bin = tmp_path / "fake_claude_early"
    fake_bin.write_text(script, encoding="utf-8")
    fake_bin.chmod(0o755)
    adapter = ClaudeCodeAdapter(claude_bin=str(fake_bin))
    bound = []
    with pytest.raises(RuntimeError):
        adapter.run_turn("hi", access_mode="read-only", on_session_bound=lambda tid, tr: bound.append((tid, tr)))
    assert bound == [("cl_early_1", "claude_stream_json")]


def test_claude_native_seat_session_reports_usage_and_fork_extras(tmp_path):
    """3G: the native Claude session declares its capabilities and normalizes the stream-json usage."""
    from concile.providers.base import SeatRef, TurnInput, TurnTerminal, Usage, UsageReport
    from concile.providers.instances import default_instance_spec
    from concile.providers.oneshot_drivers import ClaudeProviderDriver, ClaudeSeatSession
    from concile.providers.registry import Instance, access_policy, build_instance, capabilities_for, turn_extras

    script = f"""#!{sys.executable}
import json, sys
_ = sys.stdin.read()
fork = "--fork-session" in sys.argv
print(json.dumps({{"type": "system", "subtype": "init", "session_id": "cl_fork" if fork else "cl_parent", "model": "opus"}}), flush=True)
print(json.dumps({{"type": "result", "session_id": "cl_fork" if fork else "cl_parent", "is_error": False, "result": "ok",
                  "total_cost_usd": 0.5, "usage": {{"input_tokens": 7, "output_tokens": 3, "cache_read_input_tokens": 2}}}}), flush=True)
"""
    fake_bin = tmp_path / "fake_claude_native"
    fake_bin.write_text(script, encoding="utf-8")
    fake_bin.chmod(0o755)

    inst = build_instance(default_instance_spec("claude"), adapter=ClaudeCodeAdapter(claude_bin=str(fake_bin)))
    assert isinstance(inst, Instance)
    session = inst.open_session(SeatRef("room", "claude"))
    assert isinstance(session, ClaudeSeatSession) and session.caps == capabilities_for("claude")
    assert isinstance(inst.driver, ClaudeProviderDriver)
    assert access_policy(inst, "read-only", approval_bridge_enabled=False)["enforcement"] == "claude_restricted_plan_strict_no_mcp"
    assert session.caps.timeout_policy.progress_deadline is True
    extras = turn_extras(inst, session.caps, {"fork_pending": True, "output_schema": {"type": "object"}})
    assert extras["fork_session"] is True and extras["json_schema"] == {"type": "object"}
    events: list = []
    session.start_turn(TurnInput(room_id="room", seat="claude", run_id="run", run_key="room:claude", prompt="hi",
                                 workspace_path=str(tmp_path), access_mode="full-access", native_session_id="cl_parent",
                                 max_timeout_s=0, extras={"fork_session": True}), events.append)
    (report,) = [e for e in events if isinstance(e, UsageReport)]
    assert report.usage == Usage(input_tokens=7, output_tokens=3, total_tokens=10, cache_read_tokens=2, cost_usd=0.5)
    terminal = events[-1]
    assert isinstance(terminal, TurnTerminal) and terminal.status == "completed"
    assert terminal.details["thread_id"] == "cl_fork"


def test_claude_native_seat_session_classifies_a_structured_usage_limit(tmp_path):
    """Claude Code 2.x: the seat session's terminal carries `usage_limit` with the `rate_limit_event` reset time,
    although the CLI's message text names the limit in a phrasing of its own."""
    from concile.providers.base import SeatRef, TurnInput, TurnTerminal
    from concile.providers.instances import default_instance_spec
    from concile.providers.registry import build_instance

    script = f"""#!{sys.executable}
import json, sys
sys.stdin.read()
sid = "11111111-1111-1111-1111-111111111111"
msg = "Request refused \u00b7 resets 3pm"
print(json.dumps({{"type": "system", "subtype": "init", "session_id": sid, "model": "opus"}}), flush=True)
print(json.dumps({{"type": "rate_limit_event", "session_id": sid, "uuid": "u1", "rate_limit_info": {{
    "status": "rejected", "resetsAt": 1765119600, "rateLimitType": "five_hour", "isUsingOverage": False}}}}), flush=True)
print(json.dumps({{"type": "assistant", "error": "rate_limit", "session_id": sid, "message": {{
    "model": "<synthetic>", "role": "assistant", "content": [{{"type": "text", "text": msg}}]}}}}), flush=True)
print(json.dumps({{"type": "result", "subtype": "success", "is_error": True, "result": msg, "session_id": sid}}), flush=True)
sys.exit(1)
"""
    fake_bin = tmp_path / "fake_claude_limit"
    fake_bin.write_text(script, encoding="utf-8")
    fake_bin.chmod(0o755)
    inst = build_instance(default_instance_spec("claude"), adapter=ClaudeCodeAdapter(claude_bin=str(fake_bin)))
    session = inst.open_session(SeatRef("room", "claude"))
    events: list = []
    session.start_turn(TurnInput(room_id="room", seat="claude", run_id="run", run_key="room:claude", prompt="hi",
                                 workspace_path=str(tmp_path), access_mode="full-access"), events.append)
    terminal = events[-1]
    assert isinstance(terminal, TurnTerminal) and terminal.status == "failed"
    assert terminal.failure is not None
    assert (terminal.failure.cls, terminal.failure.code, terminal.failure.reset_at, terminal.failure.retryable) == (
        "usage_limit", "rate_limit", 1765119600.0, True)



@pytest.mark.parametrize("results", [[], ["first", "second"]])
def test_claude_success_requires_one_terminal_record(tmp_path, results):
    from concile.redaction import TurnExecutionError

    binary = tmp_path / "claude-fixture"
    binary.write_text(f"""#!{sys.executable}
import json, sys
sys.stdin.read()
print(json.dumps({{"type": "assistant", "message": {{"content": [{{"type": "text", "text": "Partial"}}]}}}}))
for text in {results!r}:
    print(json.dumps({{"type": "result", "is_error": False, "result": text}}))
""", encoding="utf-8")
    binary.chmod(0o755)
    with pytest.raises(TurnExecutionError) as exc:
        ClaudeCodeAdapter(claude_bin=str(binary)).run_turn("test", timeout=5)
    assert exc.value.outcome_unknown and exc.value.pause_autopilot
    assert exc.value.partial_text


@pytest.mark.parametrize("length", [119999, 120000, 120001])
def test_claude_status_at_response_limit(tmp_path, length):
    binary = tmp_path / "claude-fixture"
    binary.write_text(f"""#!{sys.executable}
import json, sys
sys.stdin.read()
tag = "[CONCILE_STATUS status=need_human]"
print(json.dumps({{"type": "result", "is_error": False, "result": "x" * ({length} - len(tag)) + tag}}))
""", encoding="utf-8")
    binary.chmod(0o755)
    out = ClaudeCodeAdapter(claude_bin=str(binary)).run_turn("test", timeout=5)
    assert out["response"].endswith("[CONCILE_STATUS status=need_human]")
    if length > 120000:
        assert len(out["response"]) <= 120000
        assert out["status_fields"] == {"status": "need_human"}
    else:
        assert len(out["response"]) == length and "status_fields" not in out
