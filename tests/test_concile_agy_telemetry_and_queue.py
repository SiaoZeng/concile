"""Regression tests for AGY live thinking/step telemetry, multi-seat /goal warning,
queued-seat guidance without workspace-lease collision, and install.sh --no-build."""

from __future__ import annotations

import json
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from concile.agy_adapter import (  # noqa: E402
    AgyAdapter,
    _AgyBrainMonitor,
    _extract_step_thinking_and_status,
    _summarize_agy_tool_call,
    _tail_bound_thinking,
)
from concile.event_log import EventLog  # noqa: E402
from concile.i18n import t  # noqa: E402
from concile.orchestrator import ConcileOrchestrator  # noqa: E402


# ---------------------------------------------------------------------------
# 1. AGY Live Thinking & Step-Indexed Tool Telemetry
# ---------------------------------------------------------------------------


def test_extract_step_thinking_and_status_includes_step_index():
    thoughts, status = _extract_step_thinking_and_status(
        {
            "step_index": 406,
            "step_type": "tool",
            "tool_name": "run_command",
            "state": "RUNNING",
            "thought_delta": "checking gpu ",
        }
    )
    assert thoughts == ["checking gpu "]
    assert status == "#406 · tool: run_command (RUNNING)"

    thoughts2, status2 = _extract_step_thinking_and_status(
        {"step_type": "tool", "tool_name": "read_file", "state": "DONE"}
    )
    assert thoughts2 == []
    assert status2 == "tool: read_file (DONE)"


def test_summarize_agy_tool_call_path_safe_and_redacted():
    assert _summarize_agy_tool_call(
        {"name": "run_command", "args": {"toolSummary": '"Run eval_hybrid_v5.py on gpu"'}}
    ) == "run_command (Run eval_hybrid_v5.py on gpu)"
    # File paths must expose basename only (never leak home/user directories).
    edit_summary = _summarize_agy_tool_call(
        {"name": "edit_file", "args": {"Path": '"/Users/secretuser/private/project/eval_hybrid_v5.py"'}}
    )
    assert edit_summary == "edit_file (eval_hybrid_v5.py)"
    assert "secretuser" not in edit_summary

    assert _summarize_agy_tool_call(
        {"name": "update_focus", "args": {"focus": "Auditing CUDA kernel outputs"}}
    ) == "focus: Auditing CUDA kernel outputs"

    steps_json = json.dumps(
        [
            {"status": "done", "title": "Setup"},
            {"status": "in_progress", "title": "Verify hybrid benchmark"},
        ]
    )
    assert _summarize_agy_tool_call(
        {"name": "update_steps", "args": {"steps": steps_json}}
    ) == "step: Verify hybrid benchmark"

    assert _summarize_agy_tool_call(
        {"name": "invoke_subagent", "args": {"Role": "Adversarial Auditor"}}
    ) == "invoke_subagent (Adversarial Auditor)"


def test_tail_bound_thinking_keeps_newest_reasoning():
    early = "EARLY_THOUGHT_" + ("A" * 12_000)
    latest = "LATEST_STEP_422_REASONING"
    bounded = _tail_bound_thinking(early + "\n\n" + latest, limit=2_000)
    assert len(bounded) <= 2_000
    assert latest in bounded
    assert "earlier thinking trimmed" in bounded


def test_brain_monitor_filters_prior_steps_after_truncation_and_counts_extra_tools(tmp_path):
    brain = tmp_path / "brain_trunc"
    cid = "conv-trunc-1"
    tp = brain / cid / ".system_generated" / "logs" / "transcript.jsonl"
    tp.parent.mkdir(parents=True)
    tp.write_text(
        "".join(
            json.dumps({"step_index": idx, "type": "PLANNER_RESPONSE", "thinking": f"OLD_THINK_{idx}_" + ("x" * 60), "content": f"OLD_{idx}"}) + "\n"
            for idx in range(1, 11)
        ),
        encoding="utf-8",
    )
    mon = _AgyBrainMonitor(brain, initial_cid=cid)
    assert mon.prior_max_step_index() == 10
    # Simulate transcript truncation/rewrite (smaller than prior offset) with stale step <= 10 and new step 11.
    tp.write_text(
        json.dumps({"step_index": 9, "type": "PLANNER_RESPONSE", "thinking": "STALE_9", "content": "STALE"}) + "\n"
        + json.dumps({
            "step_index": 11,
            "type": "PLANNER_RESPONSE",
            "thinking": "FRESH_11",
            "content": "",
            "tool_calls": [
                {"name": "read_file", "args": {"Path": "/tmp/a.py"}},
                {"name": "edit_file", "args": {"Path": "/tmp/b.py"}},
                {"name": "run_command", "args": {"toolSummary": "Run tests"}},
            ],
        }) + "\n",
        encoding="utf-8",
    )
    res = mon.poll(cid)
    assert res["thinking"] == [(11, "FRESH_11")]
    assert res["texts"] == []
    assert res["status_is_tool"] is True
    assert "(+1)" in res["status"]
    assert "Step #11 · read_file (a.py), edit_file (b.py) (+1)" == res["status"]


def test_agy_run_turn_streams_transcript_thinking_and_step_summaries_under_active_stdout(tmp_path):
    """Reproduces the live room_f1c5801d incident: active stdout step_update frames with zero
    thought_delta while transcript.jsonl logs PLANNER_RESPONSE thinking + tool_calls."""
    brain_root = tmp_path / "brain"
    cid = "conv-live-think-422"
    sysgen = brain_root / cid / ".system_generated"
    (sysgen / "logs").mkdir(parents=True)

    script = f"""#!{sys.executable}
import json, sys, time
from pathlib import Path

if sys.argv[1:2] == ["models"]:
    sys.exit(0)

brain = Path({str(brain_root)!r})
cid = {cid!r}
tp = brain / cid / ".system_generated" / "logs" / "transcript.jsonl"

print(json.dumps({{"event": "init", "conversation_id": cid, "init": {{"model": "gemini-4-neon-xhigh"}}}}), flush=True)
print(json.dumps({{"event": "step_update", "step_update": {{"conversation_id": cid, "step_index": 400, "step_type": "user_input", "state": "DONE"}}}}), flush=True)

# Write PLANNER_RESPONSE with thinking + tool_calls while stdout keeps emitting frequent step_updates (< 1.5s apart!)
with tp.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps({{
        "step_index": 401,
        "type": "PLANNER_RESPONSE",
        "status": "DONE",
        "thinking": "Analyzing CUDA Triton launch error on step 401.",
        "content": "",
        "tool_calls": [{{"name": "run_command", "args": {{"toolSummary": "Check RTX benchmark progress"}}}}],
    }}) + "\\n")
print(json.dumps({{"event": "step_update", "step_update": {{"conversation_id": cid, "step_index": 401, "step_type": "tool", "tool_name": "run_command", "state": "RUNNING"}}}}), flush=True)
time.sleep(0.75)

with tp.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps({{
        "step_index": 402,
        "type": "PLANNER_RESPONSE",
        "status": "DONE",
        "thinking": "Patching eval_hybrid_v5.py after verifying step 401 output.",
        "content": "",
        "tool_calls": [{{"name": "edit_file", "args": {{"Path": "/Users/fakeuser/repo/eval_hybrid_v5.py"}}}}],
    }}) + "\\n")
print(json.dumps({{"event": "step_update", "step_update": {{"conversation_id": cid, "step_index": 402, "step_type": "tool", "tool_name": "edit_file", "state": "DONE"}}}}), flush=True)
time.sleep(0.75)

print(json.dumps({{"event": "result", "result": {{"conversation_id": cid, "status": "SUCCESS", "response": "All benchmarks complete."}}}}), flush=True)
"""
    fake_bin = tmp_path / "fake_agy_live"
    fake_bin.write_text(script, encoding="utf-8")
    fake_bin.chmod(0o755)

    adapter = AgyAdapter(agy_bin=str(fake_bin), brain_root=brain_root)
    think_updates: List[str] = []
    status_updates: List[str] = []

    res = adapter.run_turn(
        "run benchmark",
        access_mode="turbo",
        run_key="r_live:agy",
        timeout=15,
        idle_timeout=10,
        on_thinking=lambda full, _chunk: think_updates.append(full),
        on_status=lambda s: status_updates.append(s),
    )

    assert res["response"] == "All benchmarks complete."
    assert "Analyzing CUDA Triton launch error on step 401." in res["thinking"]
    assert "Patching eval_hybrid_v5.py" in res["thinking"]
    assert any("step 401" in th for th in think_updates)
    assert any("Step #401 · run_command (Check RTX benchmark progress)" in s for s in status_updates)
    assert any("Step #402 · edit_file (eval_hybrid_v5.py)" in s for s in status_updates)
    assert all("fakeuser" not in s for s in status_updates)


def test_agy_warm_turn_streams_transcript_thinking_and_step_status(tmp_path):
    brain_root = tmp_path / "brain_warm"
    cid = "conv-warm-think-77"
    sysgen = brain_root / cid / ".system_generated"
    (sysgen / "logs").mkdir(parents=True)

    script = f"""#!{sys.executable}
import json, sys, time
from pathlib import Path

if sys.argv[1:2] == ["models"]:
    sys.exit(0)

brain = Path({str(brain_root)!r})
cid = {cid!r}
tp = brain / cid / ".system_generated" / "logs" / "transcript.jsonl"

for raw in sys.stdin:
    if not raw.strip():
        continue
    print(json.dumps({{"event": "init", "conversation_id": cid}}), flush=True)
    with tp.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({{
            "step_index": 7,
            "type": "PLANNER_RESPONSE",
            "status": "DONE",
            "thinking": "Warm turn reasoning from transcript step 7.",
            "content": "",
            "tool_calls": [{{"name": "read_file", "args": {{"Path": "/tmp/app/main.py"}}}}],
        }}) + "\\n")
    time.sleep(0.6)
    print(json.dumps({{"event": "step_update", "step_update": {{"conversation_id": cid, "step_index": 8, "step_type": "tool", "tool_name": "run_command", "state": "DONE"}}}}), flush=True)
    print(json.dumps({{"event": "result", "result": {{"conversation_id": cid, "status": "SUCCESS", "response": "Warm done."}}}}), flush=True)
    break
"""
    fake_bin = tmp_path / "fake_agy_warm"
    fake_bin.write_text(script, encoding="utf-8")
    fake_bin.chmod(0o755)

    adapter = AgyAdapter(agy_bin=str(fake_bin), brain_root=brain_root)
    think_updates: List[str] = []
    status_updates: List[str] = []
    try:
        res = adapter.run_warm_turn(
            "check status",
            session_key="warm_room:agy",
            run_key="warm_room:agy",
            fresh_session=True,
            workspace_path=str(tmp_path),
            access_mode="turbo",
            timeout=10,
            idle_timeout=6,
            on_thinking=lambda full, _chunk: think_updates.append(full),
            on_status=lambda s: status_updates.append(s),
        )
    finally:
        adapter.close()

    assert res["response"] == "Warm done."
    assert "Warm turn reasoning from transcript step 7." in res["thinking"]
    assert any("Warm turn reasoning" in th for th in think_updates)
    assert any("Step #7 · read_file (main.py)" in s for s in status_updates)
    assert any("#8 · tool: run_command (DONE)" in s for s in status_updates)


# ---------------------------------------------------------------------------
# 2. Queued-Seat Guidance (Composer @seat + Inline steer_seat)
# ---------------------------------------------------------------------------


class _BlockingStubAdapter:
    """Stub provider that lets seat #1 block while holding the workspace lease, then records prompts."""

    def __init__(
        self,
        provider: str,
        *,
        gate: Optional[threading.Event] = None,
        started: Optional[threading.Event] = None,
    ):
        self.provider = provider
        self.gate = gate
        self.started = started
        self.prompts: List[str] = []

    def run_turn(self, prompt: str, **kwargs: Any) -> Dict[str, Any]:
        self.prompts.append(prompt)
        on_bound = kwargs.get("on_session_bound")
        if callable(on_bound):
            on_bound(f"sess-{self.provider}-{len(self.prompts)}", f"{self.provider}_stub")
        on_delivered = kwargs.get("on_context_delivered")
        if callable(on_delivered):
            on_delivered()
        if self.started is not None:
            self.started.set()
        if self.gate is not None:
            self.gate.wait(timeout=10.0)
        return {
            "transport": f"{self.provider}_stub",
            "thread_id": f"sess-{self.provider}-{len(self.prompts)}",
            "model": kwargs.get("model") or "stub-model",
            "effort": kwargs.get("effort") or "",
            "response": f"{self.provider} ok",
            "usage": {},
        }

    def close(self) -> None:
        return None


def _wait_run_done(log: EventLog, run_id: str, timeout: float = 10.0) -> Dict[str, Any]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        run = log.get_run(run_id)
        if run and run.get("status") != "running":
            return run
        time.sleep(0.05)
    raise AssertionError(f"Run {run_id} did not finish within {timeout}s")


def _make_serial_orch(tmp_path: Path, *, first_gate: threading.Event, first_started: threading.Event):
    log = EventLog(tmp_path / "concile.db")
    agy_stub = _BlockingStubAdapter("antigravity", gate=first_gate, started=first_started)
    hermes_stub = _BlockingStubAdapter("hermes")
    claude_stub = _BlockingStubAdapter("claude")
    orch = ConcileOrchestrator(
        event_log=log,
        agy=agy_stub,
        hermes=hermes_stub,
        claude=claude_stub,
    )
    seats = [
        {"handle": "antigravity", "provider": "antigravity", "model": "gemini-4-neon", "effort": "high", "enabled": True, "access_mode": "turbo"},
        {"handle": "hermes", "provider": "hermes", "model": "hermes-1", "effort": "high", "enabled": True, "access_mode": "full-access"},
        {"handle": "claude", "provider": "claude", "model": "claude-opus-4-6", "effort": "high", "enabled": True, "access_mode": "full-access"},
    ]
    room = log.create_room(
        title="Serial Queue Test",
        workspace_path=str(tmp_path),
        seat_configs=seats,
        default_access_mode="full-access",
        serial_writers=True,
    )
    return log, orch, room, agy_stub, hermes_stub, claude_stub


def test_targeted_message_and_steer_attach_to_queued_seat_without_lease_collision(tmp_path):
    gate = threading.Event()
    started = threading.Event()
    log, orch, room, agy_stub, hermes_stub, claude_stub = _make_serial_orch(
        tmp_path, first_gate=gate, first_started=started
    )
    rid = room["room_id"]
    try:
        # Start a multi-seat serial turn where @antigravity runs first and @hermes + @claude are queued.
        first = orch.send_message(room_id=rid, prompt="Initial task for all seats", wait_seconds=0)
        run_id = first["run_id"]
        assert started.wait(timeout=5.0), "First serial seat did not start"

        # 1) User sends a targeted follow-up `@hermes ...` while @antigravity holds the workspace lease.
        follow = orch.send_message(room_id=rid, prompt="@hermes bitte maximal 1 subagent spawnen", wait_seconds=0)
        assert follow.get("queued_guidance") is True
        assert follow["run_id"] == run_id
        assert follow["targets"] == ["hermes"]

        # 2) User ALSO uses inline `steer_seat` on queued @hermes (even though hermes has no live-steer adapter!).
        inline = orch.steer_seat(rid, "und fasse dich kurz", seat_handle="hermes", run_id=run_id)
        assert inline.get("queued") is True
        assert inline["run_id"] == run_id
        assert inline["note_count"] == 2

        # Queued seat activity reflects the attached notes cleanly and exposes queued_note_mode == "both".
        live_run = log.get_run(run_id)
        assert "2" in (live_run["seat_states"]["hermes"].get("activity") or "")
        assert live_run["seat_states"]["hermes"].get("queued_note_mode") == "both"
        assert live_run["seat_states"]["antigravity"].get("queued_note_mode") == ""

        # Stale queued-activity guard: only_if_status="queued" MUST NOT overwrite a running seat's activity.
        log.update_run_seat(run_id, "antigravity", {"activity": "Step #9 · running"})
        log.update_run_seat(run_id, "antigravity", {"activity": "stale queued msg"}, only_if_status="queued")
        assert log.get_run(run_id)["seat_states"]["antigravity"]["activity"] == "Step #9 · running"

        # Note event strips redundant leading `@hermes` from note_body while keeping raw_text for UI bubble match.
        note_evs = [e for e in log.list_events(rid, limit=20) if e["kind"] == "system_note" and (e.get("metadata") or {}).get("queued_guidance")]
        assert len(note_evs) == 2
        assert note_evs[0]["metadata"]["note_body"] == "bitte maximal 1 subagent spawnen"
        assert note_evs[0]["metadata"]["raw_text"] == "@hermes bitte maximal 1 subagent spawnen"
        assert "[Queued-Note → @hermes] bitte maximal 1 subagent spawnen" == note_evs[0]["content"]

        # Stopping queued @claude clears it from unstarted_seats so late steer_seat cannot attach ghost notes.
        orch.stop_room_run(rid, run_id=run_id, seat_handles=["claude"])
        with pytest.raises(ValueError, match="does not support native mid-turn steering"):
            orch.steer_seat(rid, "too late for stopped claude", seat_handle="claude", run_id=run_id)

        # System note events were persisted cleanly without spawning a failed competing run.
        runs_before = log.list_runs(rid, limit=10)
        assert len(runs_before) == 1

        # Release @antigravity so @hermes executes (while stopped @claude stays cancelled).
        gate.set()
        done_run = _wait_run_done(log, run_id, timeout=10.0)
        assert done_run["seat_states"]["hermes"]["status"] == "completed"
        assert done_run["seat_states"]["hermes"].get("queued_note_mode") == ""
        assert done_run["seat_states"]["claude"]["status"] == "cancelled"
        assert len(hermes_stub.prompts) == 1
        assert "bitte maximal 1 subagent spawnen" in hermes_stub.prompts[0]
        assert "und fasse dich kurz" in hermes_stub.prompts[0]
    finally:
        gate.set()
        orch.close()
        log.close()


def test_queued_note_delivers_to_isolated_claude_goal_and_rejects_embedded_agy_slash(tmp_path):
    gate = threading.Event()
    started = threading.Event()
    log = EventLog(tmp_path / "concile_goal.db")
    hermes_stub = _BlockingStubAdapter("hermes", gate=gate, started=started)
    claude_stub = _BlockingStubAdapter("claude")
    agy_stub = _BlockingStubAdapter("antigravity")
    orch = ConcileOrchestrator(
        event_log=log,
        agy=agy_stub,
        hermes=hermes_stub,
        claude=claude_stub,
    )
    seats = [
        {"handle": "hermes", "provider": "hermes", "model": "hermes-1", "effort": "high", "enabled": True, "access_mode": "full-access"},
        {"handle": "claude", "provider": "claude", "model": "claude-opus-4-6", "effort": "high", "enabled": True, "access_mode": "full-access"},
        {"handle": "antigravity", "provider": "antigravity", "model": "gemini-4-neon", "effort": "high", "enabled": True, "access_mode": "turbo"},
    ]
    room = log.create_room(
        title="Goal Queue Test",
        workspace_path=str(tmp_path),
        seat_configs=seats,
        default_access_mode="full-access",
        serial_writers=False,  # Parallel toggle ON, yet multi-seat /goal serializes in shared folder!
    )
    rid = room["room_id"]
    try:
        res = orch.send_message(room_id=rid, prompt="/goal Run full verification suite", wait_seconds=0)
        run_id = res["run_id"]
        assert started.wait(timeout=5.0), "First /goal seat did not start"

        # Inline steer_seat on queued isolated Claude /goal seat delivers user note.
        q_claude = orch.steer_seat(rid, "skip slow GPU test", seat_handle="claude", run_id=run_id)
        assert q_claude.get("queued") is True

        # I8 safety: embedded AGY slash command inside queued note for native AGY /goal seat MUST be rejected!
        with pytest.raises(ValueError, match="Embedded slash token"):
            orch.steer_seat(rid, "also run /plan on it", seat_handle="antigravity", run_id=run_id)

        # Safe note to queued native AGY /goal seat IS accepted and appended cleanly.
        q_agy = orch.steer_seat(rid, "keep output concise", seat_handle="antigravity", run_id=run_id)
        assert q_agy.get("queued") is True

        gate.set()
        done_run = _wait_run_done(log, run_id, timeout=10.0)
        assert done_run["status"] == "completed"
        assert len(claude_stub.prompts) == 1
        assert "/goal Run full verification suite" in claude_stub.prompts[0]
        assert "skip slow GPU test" in claude_stub.prompts[0]
        assert len(agy_stub.prompts) == 1
        assert "/goal Run full verification suite" in agy_stub.prompts[0]
        assert "keep output concise" in agy_stub.prompts[0]
    finally:
        gate.set()
        orch.close()
        log.close()


# ---------------------------------------------------------------------------
# 3. i18n Parity, Bundle Budget & install.sh --no-build
# ---------------------------------------------------------------------------


def test_new_i18n_keys_present_across_all_locales_and_ui_bundle():
    for loc in ("en", "zh-TW", "de"):
        msg1 = t("status.queued_serial_peer_noted", loc, seat="@agy", count=2)
        msg2 = t("status.queued_noted", loc, count=2)
        assert "@agy" in msg1 and "2" in msg1
        assert "2" in msg2
        assert msg1 != "status.queued_serial_peer_noted"
        assert msg2 != "status.queued_noted"

    ui_i18n = (REPO_ROOT / "ui" / "src" / "i18n.ts").read_text(encoding="utf-8")
    for key in (
        "composer.routeGoalSerialWarn",
        "composer.routeQueuedNoteSuffix",
        "msg.queuedNotePlaceholder",
        "msg.queuedNoteBtn",
        "msg.steerProviderPlaceholder",
        "msg.queuedNoteTag",
        "msg.queuedNoteAdded",
        "msg.steerSent",
        "msg.draftMovedToComposer",
    ):
        assert ui_i18n.count(f"'{key}':") == 3, f"Expected 3 locale entries for {key}"

    composer_src = (REPO_ROOT / "ui" / "src" / "composer.ts").read_text(encoding="utf-8")
    assert "currentRoom?.access_mode" not in composer_src
    assert "default_access_mode" in composer_src

    bundle_path = REPO_ROOT / "ui" / "dist" / "concile.html"
    bundle_bytes = bundle_path.read_bytes()
    assert len(bundle_bytes) < 409_600, f"Bundle exceeded 400 KiB cap: {len(bundle_bytes)}"
    bundle_text = bundle_bytes.decode("utf-8")
    assert "routeGoalSerialWarn" in bundle_text
    assert "queuedNotePlaceholder" in bundle_text
    assert "currentRoom?.access_mode" not in bundle_text
    assert "/Users/" not in bundle_text


def test_install_script_no_build_defaults_to_all_hosts():
    script_src = (REPO_ROOT / "scripts" / "install.sh").read_text(encoding="utf-8")
    # Extract the argument-parsing section (up to the build step) and test via bash -c.
    marker = 'if [[ "$DO_BUILD" -eq 1'
    assert marker in script_src
    parse_block = script_src.split(marker, 1)[0]

    def _run_parse(*args: str) -> str:
        cmd = parse_block + '\necho "$DO_AGY,$DO_CODEX,$DO_CLAUDE,$DO_HERMES,$DO_BUILD"\n'
        proc = subprocess.run(["bash", "-c", cmd, "install.sh", *args], capture_output=True, text=True, check=True)
        return proc.stdout.strip()

    assert _run_parse() == "1,1,1,1,1"
    assert _run_parse("--no-build") == "1,1,1,1,0"
    assert _run_parse("--claude", "--no-build") == "0,0,1,0,0"
    assert _run_parse("--all", "--no-build") == "1,1,1,1,0"
