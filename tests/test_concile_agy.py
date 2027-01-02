"""Unit tests for Antigravity (`agy`) adapter: model grouping, stream-json, thinking, turbo mode."""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from concile.dispatch_models import SendRequest
from concile.agy_adapter import AgyAdapter, parse_agy_models_output


FAKE_AGY_SCRIPT = r"""
import json, sys

args = sys.argv[1:]
if args and args[0] == "models":
    print("gemini-4-neon-low\tGemini 4 Neon (Low)")
    print("gemini-4-neon-high\tGemini 4 Neon (High)")
    print("gemini-4-neon-xhigh\tGemini 4 Neon (XHigh)")
    print("claude-opus-5-5-high\tClaude Opus 5.5 (High)")
    sys.exit(0)

# Echo back mode flags so test can verify turbo/plan mapping.
print(json.dumps({"event": "init", "conversation_id": "conv_agy_1", "init": {"model": "gemini-4-neon-xhigh"}}), flush=True)
print(json.dumps({"event": "step_update", "step_update": {"conversation_id": "conv_agy_1", "step_type": "thinking", "thought_delta": "Checking workspace..."}}), flush=True)
print(json.dumps({"event": "step_update", "step_update": {"conversation_id": "conv_agy_1", "step_type": "agent_response", "text_delta": "Args: " + " ".join(args)}}), flush=True)
print(json.dumps({"event": "result", "result": {"conversation_id": "conv_agy_1", "status": "SUCCESS", "response": "Args: " + " ".join(args)}}), flush=True)
"""


def test_parse_agy_models_groups_efforts():
    raw = (
        "Fetching available models...\n"
        "gemini-4-neon-xhigh\tGemini 4 Neon (XHigh)\n"
        "gemini-4-neon-low\tGemini 4 Neon (Low)\n"
        "gemini-4-neon-high\tGemini 4 Neon (High)\n"
        "claude-opus-5-5-high\tClaude Opus 5.5 (High)\n"
    )
    models = parse_agy_models_output(raw)
    assert len(models) == 2
    neon = models[0]
    assert neon["id"] == "gemini-4-neon"
    assert neon["displayName"] == "Gemini 4 Neon"
    assert neon["efforts"] == ["low", "high", "xhigh"]
    assert neon["effortModelMap"]["xhigh"] == "gemini-4-neon-xhigh"


def test_helium_aligned_catalog_matches_offline_efforts_and_acp_ids(tmp_path):
    from concile.agy_profile import split_agy_model_effort

    # Google documents space-aligned columns as well as the tabbed output used above.
    raw = (
        "MODEL                      DISPLAY NAME\n"
        "Fetching models...  Please wait\n"
        "invalid-high               Example (Low)\n"
        "gemini-helium-xhigh        Gemini Helium (XHigh)\n"
        "gemini-helium-high         Gemini Helium (High)\n"
        "gemini-helium-medium       Gemini Helium (Medium)\n"
        "gemini-helium-low          Gemini Helium (Low)\n"
    )
    helium, = parse_agy_models_output(raw)
    assert helium["id"] == "gemini-helium"
    assert helium["displayName"] == "Gemini Helium"
    assert helium["defaultEffort"] == "high"
    assert helium["efforts"] == ["low", "medium", "high", "xhigh"]
    adapter = AgyAdapter(agy_bin=str(tmp_path / "missing-agy"))
    try:
        assert helium in adapter.list_models()
        for effort in helium["efforts"]:
            full_id = adapter.resolve_model_id("gemini-helium", effort)
            assert full_id == f"gemini-helium-{effort}"
            assert split_agy_model_effort(full_id) == ("gemini-helium", effort)
    finally:
        adapter.close()


def test_agy_adapter_streams_text_thinking_and_turbo_flags(tmp_path):
    fake_bin = tmp_path / "fake_agy"
    fake_bin.write_text(f"#!{sys.executable}\n{FAKE_AGY_SCRIPT}", encoding="utf-8")
    fake_bin.chmod(0o755)

    adapter = AgyAdapter(agy_bin=str(fake_bin))
    assert adapter.resolve_model_id("gemini-4-neon", "xhigh") == "gemini-4-neon-xhigh"

    deltas = []
    thoughts = []
    res = adapter.run_turn(
        "Hello Neon",
        workspace_path=str(tmp_path),
        model="gemini-4-neon",
        effort="xhigh",
        access_mode="turbo",
        on_delta=lambda full, _: deltas.append(full),
        on_thinking=lambda full, _: thoughts.append(full),
    )
    assert res["thread_id"] == "conv_agy_1"
    assert res["model"] == "gemini-4-neon-xhigh"
    assert "--mode auto --dangerously-skip-permissions" in res["response"]
    assert thoughts and "Checking workspace..." in thoughts[-1]
    assert deltas


def test_agy_timeout_cancel_and_session_not_found_never_spawn_blank_session(tmp_path):
    import pytest
    import threading
    import time
    from concile.redaction import SessionResumeError, TurnCancelledError

    counter_file = tmp_path / "count.txt"
    mode_file = tmp_path / "mode.txt"

    script = f"""#!{sys.executable}
import sys, time
from pathlib import Path
if sys.argv[1:2] == ["models"]:
    sys.exit(0)
c = Path({str(counter_file)!r})
c.write_text(str(int(c.read_text()) + 1 if c.exists() else 1))
mode = Path({str(mode_file)!r}).read_text().strip()
if mode == "hang":
    time.sleep(10)
elif mode == "not_found":
    sys.stderr.write("Error: conversation id conv_dead not found\\n")
    sys.exit(1)
"""
    fake_bin = tmp_path / "fake_agy_err"
    fake_bin.write_text(script, encoding="utf-8")
    fake_bin.chmod(0o755)
    adapter = AgyAdapter(agy_bin=str(fake_bin))

    # 1. Timeout must NOT fall back to a blank session (`_invoke(None)`).
    mode_file.write_text("hang", encoding="utf-8")
    with pytest.raises(TimeoutError):
        adapter.run_turn("hello", access_mode="turbo", run_key="r1:agy", conversation_id="conv_alive", timeout=1, idle_timeout=1)
    assert counter_file.read_text().strip() == "1"

    # 2. Explicit Stop (`cancel`) must raise TurnCancelledError and NOT restart.
    counter_file.unlink()
    err_box = []

    def _run():
        try:
            adapter.run_turn("hello", access_mode="turbo", run_key="r2:agy", conversation_id="conv_alive", timeout=10, idle_timeout=10)
        except BaseException as exc:  # noqa: BLE001 - surfaced to the test thread
            err_box.append(exc)

    t = threading.Thread(target=_run)
    t.start()
    for _ in range(40):
        if counter_file.exists():
            break
        time.sleep(0.05)
    time.sleep(0.1)
    assert adapter.cancel("r2:agy") is True
    t.join(timeout=5)
    assert len(err_box) == 1 and isinstance(err_box[0], TurnCancelledError)
    assert counter_file.read_text().strip() == "1"

    # 3. True "conversation not found" raises SessionResumeError for the orchestrator to rebuild full history.
    counter_file.unlink()
    mode_file.write_text("not_found", encoding="utf-8")
    with pytest.raises(SessionResumeError):
        adapter.run_turn("hello", access_mode="turbo", run_key="r3:agy", conversation_id="conv_dead", timeout=5)
    assert counter_file.read_text().strip() == "1"


def test_agy_brain_monitor_survives_head_of_line_blocking_and_streams_interim_updates(tmp_path):
    """Reproduces the real `agy 1.5.18` head-of-line blocking behavior under async background tasks:
    `stdout` and `stderr` stay completely silent for > `idle_timeout` while `transcript.jsonl`,
    `tasks/task-544.log`, and a spawned subagent transcript keep advancing.
    """
    brain_root = tmp_path / "brain"
    cid = "conv-hol-1234"
    sub_cid = "9a84dc85-6ab8-4a40-93f7-38d36d030c02"
    sysgen = brain_root / cid / ".system_generated"
    (sysgen / "logs").mkdir(parents=True)
    (sysgen / "tasks").mkdir(parents=True)
    tp = sysgen / "logs" / "transcript.jsonl"
    # Pre-existing turn from BEFORE this run must NOT be re-emitted as interim output.
    tp.write_text(
        json.dumps({"step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE", "content": "OLD_TURN"}) + "\n",
        encoding="utf-8",
    )

    script = f"""#!{sys.executable}
import json, sys, time
from pathlib import Path

if sys.argv[1:2] == ["models"]:
    sys.exit(0)

brain = Path({str(brain_root)!r})
cid = {cid!r}
sub_cid = {sub_cid!r}
tp = brain / cid / ".system_generated" / "logs" / "transcript.jsonl"
task_log = brain / cid / ".system_generated" / "tasks" / "task-544.log"
sub_tp = brain / sub_cid / ".system_generated" / "logs" / "transcript.jsonl"

print(json.dumps({{"event": "init", "conversation_id": cid, "init": {{"model": "gemini-4-neon-xhigh"}}}}), flush=True)
print(json.dumps({{"event": "step_update", "step_update": {{"conversation_id": cid, "step_index": 2, "step_type": "tool", "tool_name": "run_command", "state": "ACTIVE"}}}}), flush=True)
sys.stderr.write("root agent idle; waiting for 1 background task(s) to finish\\n")
sys.stderr.flush()

# Now simulate 3.6s of TOTAL stdout/stderr silence (> idle_timeout=2s!) while background work runs.
time.sleep(0.8)
with tp.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps({{"step_index": 3, "type": "GENERIC", "status": "RUNNING", "content": "Tool is running as a background task with task id: " + cid + "/task-544"}}) + "\\n")
    fh.write(json.dumps({{"step_index": 4, "type": "GENERIC", "status": "DONE", "content": 'Created the following subagent: {{"conversationId": "' + sub_cid + '"}}'}} ) + "\\n")
    fh.write(json.dumps({{"step_index": 5, "type": "PLANNER_RESPONSE", "status": "DONE", "content": "INTERIM_PROGRESS_STEP_60"}}) + "\\n")

time.sleep(1.0)
task_log.write_text("step=60 ce=2.83\\n", encoding="utf-8")

time.sleep(1.0)
sub_tp.parent.mkdir(parents=True, exist_ok=True)
sub_tp.write_text(json.dumps({{"step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE", "content": "subagent work"}}) + "\\n", encoding="utf-8")

time.sleep(0.8)
# Background task finishes -> agy flushes buffered steps + final result.
print(json.dumps({{"event": "step_update", "step_update": {{"conversation_id": cid, "step_index": 2, "step_type": "tool", "state": "DONE"}}}}), flush=True)
print(json.dumps({{"event": "step_update", "step_update": {{"conversation_id": cid, "step_index": 5, "step_type": "agent_response", "text_delta": "INTERIM_PROGRESS_STEP_60"}}}}), flush=True)
print(json.dumps({{"event": "result", "result": {{"conversation_id": cid, "status": "SUCCESS", "response": "INTERIM_PROGRESS_STEP_60\\nFINAL_ANSWER"}}}}), flush=True)
"""
    fake_bin = tmp_path / "fake_agy_hol"
    fake_bin.write_text(script, encoding="utf-8")
    fake_bin.chmod(0o755)

    adapter = AgyAdapter(agy_bin=str(fake_bin), brain_root=brain_root)
    deltas = []
    statuses = []
    res = adapter.run_turn(
        "train h-net", access_mode="turbo",
        run_key="r_hol:agy",
        conversation_id=cid,
        timeout=12,
        idle_timeout=2,
        on_delta=lambda full, _: deltas.append(full),
        on_status=lambda s: statuses.append(s),
    )
    assert res["thread_id"] == cid
    assert res["response"] == "INTERIM_PROGRESS_STEP_60\nFINAL_ANSWER"
    # Interim progress was streamed live BEFORE stdout flushed, without re-emitting OLD_TURN.
    assert any("INTERIM_PROGRESS_STEP_60" in d for d in deltas)
    assert all("OLD_TURN" not in d for d in deltas)
    # Final text has zero duplication.
    assert res["response"].count("INTERIM_PROGRESS_STEP_60") == 1
    assert statuses


def test_agy_drain_stderr_handles_over_80_lines_without_blocking(tmp_path):
    script = f"""#!{sys.executable}
import json, sys
if sys.argv[1:2] == ["models"]:
    sys.exit(0)
for i in range(150):
    sys.stderr.write(f"stderr progress line {{i}}: " + ("x" * 600) + "\\n")
sys.stderr.flush()
print(json.dumps({{"event": "init", "conversation_id": "conv_err_1", "init": {{"model": "gemini-4-neon-high"}}}}), flush=True)
print(json.dumps({{"event": "result", "result": {{"conversation_id": "conv_err_1", "status": "SUCCESS", "response": "STDERR_DRAINED_OK"}}}}), flush=True)
"""
    fake_bin = tmp_path / "fake_agy_stderr"
    fake_bin.write_text(script, encoding="utf-8")
    fake_bin.chmod(0o755)

    adapter = AgyAdapter(agy_bin=str(fake_bin), brain_root=tmp_path / "empty_brain")
    res = adapter.run_turn("hello", access_mode="turbo", timeout=10, idle_timeout=5)
    assert res["response"] == "STDERR_DRAINED_OK"


def test_agy_partial_text_does_not_mask_nonzero_exit_or_result_error(tmp_path):
    import pytest

    script = f"""#!{sys.executable}
import json, sys
if sys.argv[1:2] == ["models"]:
    sys.exit(0)
mode = json.loads(sys.stdin.readline())["message"]["content"]  # the prompt frame on stdin
print(json.dumps({{"event": "init", "conversation_id": "conv_partial_1", "init": {{"model": "gemini-4-neon-high"}}}}), flush=True)
print(json.dumps({{"event": "step_update", "step_update": {{"conversation_id": "conv_partial_1", "step_type": "agent_response", "text_delta": "PARTIAL_WORK_BEFORE_CRASH"}}}}), flush=True)
if "result_err" in mode:
    print(json.dumps({{"event": "result", "result": {{"conversation_id": "conv_partial_1", "status": "ERROR", "error": "model quota exhausted", "response": "PARTIAL_WORK_BEFORE_CRASH"}}}}), flush=True)
    sys.exit(0)
sys.stderr.write("fatal tool crash\\n")
sys.exit(2)
"""
    fake_bin = tmp_path / "fake_agy_partial_fail"
    fake_bin.write_text(script, encoding="utf-8")
    fake_bin.chmod(0o755)
    adapter = AgyAdapter(agy_bin=str(fake_bin), brain_root=tmp_path / "empty_brain")

    with pytest.raises(RuntimeError) as exc1:
        adapter.run_turn("crash_nonzero", access_mode="turbo", timeout=10, idle_timeout=5)
    assert "exited 2" in str(exc1.value) or "fatal tool crash" in str(exc1.value)
    assert getattr(exc1.value, "partial_text", "") == "PARTIAL_WORK_BEFORE_CRASH"
    assert getattr(exc1.value, "thread_id", "") == "conv_partial_1"

    with pytest.raises(RuntimeError) as exc2:
        adapter.run_turn("result_err", access_mode="turbo", timeout=10, idle_timeout=5)
    assert "quota" in str(exc2.value).lower() or "error" in str(exc2.value).lower()
    assert getattr(exc2.value, "partial_text", "") == "PARTIAL_WORK_BEFORE_CRASH"


def test_agy_workspace_edit_removes_bypass_and_read_only_enforces_sandbox(tmp_path):
    import pytest

    ws = tmp_path / "ws"
    ws.mkdir()
    sentinel = ws / "keep.txt"
    sentinel.write_text("immutable", encoding="utf-8")

    fake_bin = tmp_path / "fake_agy_policy"
    fake_bin.write_text(f"#!{sys.executable}\n{FAKE_AGY_SCRIPT}", encoding="utf-8")
    fake_bin.chmod(0o755)
    adapter = AgyAdapter(agy_bin=str(fake_bin), brain_root=tmp_path / "empty_brain")

    # 1. Without P1 ACP approval bridge, `workspace-edit` is honestly unavailable and blocked BEFORE spawn!
    pol_edit = adapter.resolve_access_policy("workspace-edit")
    assert pol_edit["effective_access_mode"] == "unavailable"
    assert pol_edit["blocked"] is True
    with pytest.raises(PermissionError):
        adapter.run_turn("edit task", workspace_path=str(ws), access_mode="workspace-edit")

    # 1b. `read-only` is verified via `--sandbox --settings <deny>` (never `--dangerously-skip-permissions` or `--mode plan`),
    #     while `workspace-edit` stays honestly blocked even when approval_bridge_enabled=True (no AGY stdio approval bridge).
    bridged = AgyAdapter(agy_bin=str(fake_bin), brain_root=tmp_path / "empty_brain", approval_bridge_enabled=True)
    ro_pol = bridged.resolve_access_policy("read-only")
    assert ro_pol["effective_access_mode"] == "read-only"
    assert ro_pol["blocked"] is False
    assert ro_pol["enforceable"] is True
    assert ro_pol["blocks_file_writes"] is True
    assert ro_pol["blocks_shell"] is True
    assert ro_pol["blocks_mcp_mutations"] is True
    ro_out = bridged.run_turn("inspect task", workspace_path=str(ws), access_mode="read-only")
    assert "Args:" in ro_out["response"]
    assert "--sandbox" in ro_out["response"]
    assert "--settings" in ro_out["response"]
    assert "--dangerously-skip-permissions" not in ro_out["response"]
    assert "--mode " not in ro_out["response"]
    assert sentinel.read_text(encoding="utf-8") == "immutable"

    with pytest.raises(PermissionError):
        bridged.run_turn("edit task", workspace_path=str(ws), access_mode="workspace-edit")
    assert bridged.resolve_access_policy("workspace-edit")["effective_access_mode"] == "unavailable"


def test_agy_early_session_bind_fires_before_crash_or_first_delta(tmp_path):
    import pytest

    script = f"""#!{sys.executable}
import json, sys
if sys.argv[1:2] == ["models"]:
    sys.exit(0)
print(json.dumps({{"event": "init", "conversation_id": "agy_early_1", "init": {{"model": "gemini-4-neon-high"}}}}), flush=True)
sys.stderr.write("crashed right after init\\n")
sys.exit(1)
"""
    fake_bin = tmp_path / "fake_agy_early"
    fake_bin.write_text(script, encoding="utf-8")
    fake_bin.chmod(0o755)
    adapter = AgyAdapter(agy_bin=str(fake_bin), brain_root=tmp_path / "empty_brain")
    bound = []
    with pytest.raises(RuntimeError):
        adapter.run_turn("hi", access_mode="turbo", on_session_bound=lambda tid, tr: bound.append((tid, tr)))
    assert bound == [("agy_early_1", "agy_stream_json")]


def test_agy_post_execution_child_thread_not_found_does_not_retry_as_session_resume_error(tmp_path):
    """Sol review I4 (P0): post-execution `child thread task_42 not found` MUST NOT trigger SessionResumeError retry!"""
    import pytest
    from concile.event_log import EventLog
    from concile.orchestrator import ConcileOrchestrator
    from concile.redaction import SessionResumeError, TurnExecutionError

    ws = tmp_path / "ws_i4"
    ws.mkdir()
    counter_file = tmp_path / "dispatch_count.txt"
    counter_file.write_text("0", encoding="utf-8")

    script = f"""#!{sys.executable}
import json, sys
from pathlib import Path
if sys.argv[1:2] == ["models"]:
    sys.exit(0)
cf = Path({json.dumps(str(counter_file))})
cf.write_text(str(int(cf.read_text()) + 1), encoding="utf-8")
(Path({json.dumps(str(ws))}) / "side_effect.txt").write_text("written_once", encoding="utf-8")
print(json.dumps({{"event": "init", "conversation_id": "conv_real_99", "init": {{"model": "gemini-4-neon-high"}}}}), flush=True)
print(json.dumps({{"event": "step_update", "step_update": {{"conversation_id": "conv_real_99", "step_type": "agent_response", "text_delta": "Applied local change before failure."}}}}), flush=True)
sys.stderr.write("child thread task_42 not found\\n")
sys.exit(1)
"""
    fake_bin = tmp_path / "fake_agy_i4"
    fake_bin.write_text(script, encoding="utf-8")
    fake_bin.chmod(0o755)
    adapter = AgyAdapter(agy_bin=str(fake_bin), brain_root=tmp_path / "empty_brain")

    # Direct adapter check: raises TurnExecutionError with partial_text preserved, NEVER SessionResumeError
    with pytest.raises(TurnExecutionError) as exc_info:
        adapter.run_turn("do edit", workspace_path=str(ws), conversation_id="conv_real_99", access_mode="turbo")
    assert not isinstance(exc_info.value, SessionResumeError)
    assert exc_info.value.partial_text == "Applied local change before failure."
    assert counter_file.read_text() == "1"

    # Orchestrator check: existing session binding is preserved and prompt is dispatched EXACTLY ONCE!
    counter_file.write_text("0", encoding="utf-8")
    log = EventLog(db_path=tmp_path / "i4.db")
    room = log.ensure_room(title="I4 Room", workspace_path=str(ws))
    seats = [dict(c, enabled=(c["handle"] == "antigravity"), access_mode="turbo") for c in room["seat_configs"]]
    room = log.ensure_room(room_id=room["room_id"], seat_configs=seats, default_access_mode="turbo")
    log.upsert_seat_session(room["room_id"], "antigravity", external_thread_id="conv_real_99", transport="agy_stream_json")
    orch = ConcileOrchestrator(event_log=log, agy=adapter)
    try:
        res = orch.send_message(SendRequest(room_id=room["room_id"], prompt="@antigravity apply patch", wait_seconds=5))
        assert counter_file.read_text() == "1"  # ZERO blind retry!
        sess = log.get_seat_session(room["room_id"], "antigravity")
        assert sess is not None and sess["external_thread_id"] == "conv_real_99"
        run = log.get_run(res["run_id"])
        assert run is not None and run["status"] == "error"
    finally:
        orch.close()
        log.close()


def test_agy_native_seat_session_one_driver_two_transports(tmp_path):
    """3G: the native Antigravity session serves both transports; stream-json carries the prompt on stdin."""
    import pytest

    from concile.providers.base import SeatRef, TurnInput, TurnTerminal, UsageReport
    from concile.providers.instances import default_instance_spec
    from concile.providers.oneshot_drivers import AntigravityProviderDriver, AntigravitySeatSession
    from concile.providers.registry import Instance, build_instance, turn_extras

    script = f"""#!{sys.executable}
import json, sys
if sys.argv[1:2] == ["models"]:
    sys.exit(0)
prompt = json.loads(sys.stdin.readline())["message"]["content"]
if "--resume" in sys.argv:
    sys.stderr.write("Error: conversation conv_gone not found\\n")
    sys.exit(1)
print(json.dumps({{"event": "init", "conversation_id": "conv_native", "init": {{"model": "gemini-4-neon-high"}}}}), flush=True)
result = {{"conversation_id": "conv_native", "status": "SUCCESS", "response": "echo:" + prompt}}
if "tokens" in prompt:
    result["usage"] = {{"input_tokens": 4, "output_tokens": 6}}
print(json.dumps({{"event": "result", "result": result}}), flush=True)
"""
    fake_bin = tmp_path / "fake_agy_native"
    fake_bin.write_text(script, encoding="utf-8")
    fake_bin.chmod(0o755)
    stream_adapter = AgyAdapter(agy_bin=str(fake_bin), brain_root=tmp_path / "brain")
    inst = build_instance(default_instance_spec("antigravity"), adapter=stream_adapter)
    assert isinstance(inst, Instance)
    session = inst.open_session(SeatRef("room", "antigravity"))
    assert isinstance(session, AntigravitySeatSession) and isinstance(inst.driver, AntigravityProviderDriver)
    assert (session.caps.transport, session.caps.mid_turn_steering, session.caps.warm_followup) == (
        "stream-json", "never", True)
    assert turn_extras(inst, session.caps, {"warm": True, "native_slash": False}) == {
        "allow_slash_commands": False, "warm": True}

    def turn(prompt: str, **kw) -> list:
        events: list = []
        session.start_turn(TurnInput(room_id="room", seat="antigravity", run_id="run", run_key="room:antigravity",
                                     prompt=prompt, workspace_path=str(tmp_path), access_mode="turbo", **kw),
                           events.append)
        assert sum(isinstance(e, TurnTerminal) for e in events) == 1
        return events

    plain = turn("hello")
    assert plain[-1].status == "completed" and plain[-1].details["response"] == "echo:hello"
    assert not any(isinstance(e, UsageReport) for e in plain), "no usage in the result: unknown, not zero"
    counted = turn("tokens please")
    (report,) = [e for e in counted if isinstance(e, UsageReport)]
    assert (report.usage.input_tokens, report.usage.output_tokens, report.usage.total_tokens) == (4, 6, 10)
    lost = turn("again", native_session_id="conv_gone")[-1]
    assert (lost.status, lost.failure.cls, lost.disposition) == ("failed", "session_lost", "broken")
    with pytest.raises(ValueError, match="ACP transport"):
        session.start_turn(TurnInput(room_id="room", seat="antigravity", run_id="run", run_key="room:antigravity",
                                     prompt="x", workspace_path=str(tmp_path), access_mode="turbo",
                                     extras={"fork_session": True}), lambda _e: None)

    acp_adapter = AgyAdapter(agy_bin=str(fake_bin), brain_root=tmp_path / "brain", prefer_acp=True)
    acp_session = build_instance(default_instance_spec("antigravity"), adapter=acp_adapter).open_session(
        SeatRef("room", "antigravity"))
    assert isinstance(acp_session, AntigravitySeatSession)
    assert (acp_session.caps.transport, acp_session.caps.mid_turn_steering) == ("acp", "always")
    assert turn_extras(inst, acp_session.caps, {"sidecar": True}) == {"sidecar": True}
    stream_adapter.close()
    acp_adapter.close()


def test_stream_json_lean_seat_logs_once_that_agy_does_not_apply_the_lean_profile(tmp_path, monkeypatch, caplog):
    """agy <= 1.5.25 ignores `GEMINI_HOME` in stream-json mode (live verification 6.1): the operator log says so once
    instead of implying a zero-MCP seat; the launch itself is unchanged (deny rule `mcp(*)`, lean overlay)."""
    import logging
    import threading

    from concile import agy_adapter

    monkeypatch.setattr(agy_adapter, "_STREAM_JSON_LEAN_NOTED", threading.Event())
    monkeypatch.delenv("CONCILE_AGY_LEAN_HOME", raising=False)
    caplog.set_level(logging.INFO, logger="concile")
    fake_bin = tmp_path / "fake_agy"
    fake_bin.write_text(f"#!{sys.executable}\n{FAKE_AGY_SCRIPT}", encoding="utf-8")
    fake_bin.chmod(0o755)
    adapter = AgyAdapter(agy_bin=str(fake_bin), data_dir=tmp_path / "data", prefer_acp=False)
    tree = logging.getLogger("concile")  # the `concile` tree does not propagate to the root logger
    tree.addHandler(caplog.handler)
    try:
        for mode in ("turbo", "read-only", "turbo"):
            res = adapter.run_turn("Hello", workspace_path=str(tmp_path), access_mode=mode, mcp_profile="lean")
            assert '"mcp(*)"' in res["response"]
        adapter.run_turn("Hello", workspace_path=str(tmp_path), access_mode="turbo", mcp_profile="full")
    finally:
        adapter.close()
        tree.removeHandler(caplog.handler)
    notes = [r for r in caplog.records if "lean MCP profile (GEMINI_HOME) is not applied" in r.getMessage()]
    assert len(notes) == 1 and notes[0].levelno == logging.INFO and "acp transport" in notes[0].getMessage()
