"""Unit tests for the standalone Hermes Agent (`hermes`) adapter."""

from __future__ import annotations

import sys
import threading
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from concile.hermes_adapter import HermesAdapter
from concile.redaction import SessionResumeError, TurnCancelledError


def test_hermes_adapter_streams_text_thinking_and_captures_session(tmp_path):
    script = f"""#!{sys.executable}
import json, sys
prompt = sys.stdin.read()
args = sys.argv[1:]
print(json.dumps({{"type": "thinking", "session_id": "hermes_s1", "model": "hermes-4", "text": "Checking files..."}}), flush=True)
print(json.dumps({{"type": "tool_call", "session_id": "hermes_s1", "name": "read_file"}}), flush=True)
print(json.dumps({{"type": "text", "session_id": "hermes_s1", "text": "Args: " + " ".join(args)}}), flush=True)
print(json.dumps({{"type": "result", "session_id": "hermes_s1", "text": "Args: " + " ".join(args) + " | " + prompt.strip()}}), flush=True)
"""
    fake_bin = tmp_path / "fake_hermes"
    fake_bin.write_text(script, encoding="utf-8")
    fake_bin.chmod(0o755)

    adapter = HermesAdapter(hermes_bin=str(fake_bin))
    deltas, thoughts, statuses = [], [], []
    res = adapter.run_turn(
        "Review patch",
        run_key="r1:hermes",
        workspace_path=str(tmp_path),
        access_mode="full-access",
        on_delta=lambda full, _: deltas.append(full),
        on_thinking=lambda full, _: thoughts.append(full),
        on_status=lambda s: statuses.append(s),
    )
    assert res["thread_id"] == "hermes_s1"
    assert res["model"] == "hermes-4"
    assert "Review patch" in res["response"]
    assert thoughts and "Checking files..." in thoughts[-1]
    assert statuses and "read_file" in statuses[0]
    assert deltas


def test_hermes_partial_text_does_not_mask_nonzero_exit_or_error_event(tmp_path):
    script = f"""#!{sys.executable}
import json, sys
prompt = sys.stdin.read()
print(json.dumps({{"type": "text", "session_id": "hermes_p1", "text": "HERMES_PARTIAL_PROGRESS"}}), flush=True)
if "err_event" in prompt:
    print(json.dumps({{"type": "error", "session_id": "hermes_p1", "error": "upstream timeout"}}), flush=True)
    sys.exit(0)
sys.stderr.write("hermes tool crash\\n")
sys.exit(1)
"""
    fake_bin = tmp_path / "fake_hermes_fail"
    fake_bin.write_text(script, encoding="utf-8")
    fake_bin.chmod(0o755)
    adapter = HermesAdapter(hermes_bin=str(fake_bin))

    with pytest.raises(RuntimeError) as exc1:
        adapter.run_turn("nonzero_fail", access_mode="full-access", timeout=10)
    assert "exited 1" in str(exc1.value) or "hermes tool crash" in str(exc1.value)
    assert getattr(exc1.value, "partial_text", "") == "HERMES_PARTIAL_PROGRESS"
    assert getattr(exc1.value, "thread_id", "") == "hermes_p1"

    with pytest.raises(RuntimeError) as exc2:
        adapter.run_turn("err_event", access_mode="full-access", timeout=10)
    assert "upstream timeout" in str(exc2.value)
    assert getattr(exc2.value, "partial_text", "") == "HERMES_PARTIAL_PROGRESS"


def test_hermes_cancel_timeout_and_session_not_found(tmp_path):
    # A shell builtin emits the first streaming event immediately. Cancellation
    # waits for the adapter to observe it, independent of Python startup time.
    script = """#!/bin/sh
for arg in "$@"; do
    if [ "$arg" = "--resume=h_dead" ]; then
        echo "session h_dead not found" >&2
        exit 1
    fi
done
echo '{"type":"text","session_id":"h_hang","text":"PARTIAL_BEFORE_CANCEL"}'
exec sleep 30
"""
    fake_bin = tmp_path / "fake_hermes_ctrl"
    fake_bin.write_text(script, encoding="utf-8")
    fake_bin.chmod(0o755)
    adapter = HermesAdapter(hermes_bin=str(fake_bin))

    with pytest.raises(TimeoutError) as exc_to:
        adapter.run_turn("hi", run_key="r1:h", access_mode="full-access", timeout=3, idle_timeout=3)
    assert getattr(exc_to.value, "partial_text", "") == "PARTIAL_BEFORE_CANCEL"

    observed = threading.Event()
    errors = []

    def run():
        try:
            adapter.run_turn("hi", run_key="r2:h", access_mode="full-access", timeout=10,
                             on_delta=lambda *_: observed.set())
        except BaseException as exc:  # noqa: BLE001 - surfaced to the test thread
            errors.append(exc)

    thread = threading.Thread(target=run)
    thread.start()
    try:
        assert observed.wait(5)
        assert adapter.cancel("r2:h") is True
        thread.join(timeout=5)
        assert len(errors) == 1 and isinstance(errors[0], TurnCancelledError)
        assert getattr(errors[0], "partial_text", "") == "PARTIAL_BEFORE_CANCEL"
    finally:
        adapter.close()
        thread.join(timeout=5)

    with pytest.raises(SessionResumeError):
        adapter.run_turn("hi", run_key="r3:h", session_id="h_dead", access_mode="full-access", timeout=5)


def test_hermes_never_uses_safe_mode_for_read_only_and_blocks_unenforceable_modes(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    spawn_marker = tmp_path / "spawned.txt"
    script = f"""#!{sys.executable}
import sys
from pathlib import Path
Path({str(spawn_marker)!r}).write_text(" ".join(sys.argv[1:]))
"""
    fake_bin = tmp_path / "fake_hermes_pol"
    fake_bin.write_text(script, encoding="utf-8")
    fake_bin.chmod(0o755)
    adapter = HermesAdapter(hermes_bin=str(fake_bin))

    # Hermes --safe-mode is troubleshooting ONLY, never read-only!
    for mode in ("read-only", "workspace-edit"):
        pol = adapter.resolve_access_policy(mode)
        assert pol["configured_access_mode"] == mode
        assert pol["effective_access_mode"] == "unavailable"
        assert pol["enforceable"] is False
        assert pol["blocked"] is True
        with pytest.raises(PermissionError):
            adapter.run_turn("inspect repo", workspace_path=str(ws), access_mode=mode)
    assert not spawn_marker.exists(), "Hermes must never spawn (nor pass --safe-mode) for blocked modes"
    assert list(ws.iterdir()) == []

    pol_full = adapter.resolve_access_policy("full-access")
    assert pol_full["effective_access_mode"] == "full-access"
    assert pol_full["blocked"] is False


def test_hermes_early_session_bind_fires_before_crash_or_first_delta(tmp_path):
    script = f"""#!{sys.executable}
import json, sys
_ = sys.stdin.read()
print(json.dumps({{"type": "status", "session_id": "hermes_early_1"}}), flush=True)
sys.stderr.write("boom after init\\n")
sys.exit(1)
"""
    fake_bin = tmp_path / "fake_hermes_early"
    fake_bin.write_text(script, encoding="utf-8")
    fake_bin.chmod(0o755)
    adapter = HermesAdapter(hermes_bin=str(fake_bin))
    bound = []
    with pytest.raises(RuntimeError):
        adapter.run_turn("hi", access_mode="full-access", on_session_bound=lambda tid, tr: bound.append((tid, tr)))
    assert bound == [("hermes_early_1", "hermes_stream_json")]


def test_hermes_native_seat_session_leaves_usage_unknown_and_classifies_failures(tmp_path):
    """3G: `Instance.open_session` runs the native Hermes session (no token report -> no UsageReport)."""
    from concile.providers.base import SeatRef, TurnInput, TurnTerminal, UsageReport
    from concile.providers.instances import default_instance_spec
    from concile.providers.oneshot_drivers import HermesProviderDriver, HermesSeatSession
    from concile.providers.registry import Instance, build_instance, capabilities_for, turn_extras

    script = f"""#!{sys.executable}
import json, sys
prompt = sys.stdin.read()
args = sys.argv[1:]
if "quota" in prompt:
    sys.stderr.write("HTTP 429 Too Many Requests: usage limit reached\\n")
    sys.exit(1)
print(json.dumps({{"type": "text", "session_id": "hm_native", "text": "profile=" + args[args.index("-p") + 1]}}), flush=True)
print(json.dumps({{"type": "result", "session_id": "hm_native", "status": "success"}}), flush=True)
"""
    fake_bin = tmp_path / "fake_hermes_native"
    fake_bin.write_text(script, encoding="utf-8")
    fake_bin.chmod(0o755)
    inst = build_instance(default_instance_spec("hermes"), adapter=HermesAdapter(hermes_bin=str(fake_bin)))
    assert isinstance(inst, Instance)
    session = inst.open_session(SeatRef("room", "hermes"))
    assert isinstance(session, HermesSeatSession) and session.caps == capabilities_for("hermes")
    assert isinstance(inst.driver, HermesProviderDriver)
    extras = turn_extras(inst, session.caps, {"seat": {"profile": "work", "hermes_provider": " openrouter "}})
    assert extras == {"profile": "work", "hermes_provider": "openrouter"}

    def turn(prompt: str) -> list:
        events: list = []
        session.start_turn(TurnInput(room_id="room", seat="hermes", run_id="run", run_key="room:hermes",
                                     prompt=prompt, workspace_path=str(tmp_path), access_mode="full-access",
                                     extras={"profile": "work"}), events.append)
        assert sum(isinstance(e, TurnTerminal) for e in events) == 1 and isinstance(events[-1], TurnTerminal)
        return events

    ok = turn("hello")
    assert ok[-1].status == "completed" and ok[-1].details["response"] == "profile=work"
    assert not any(isinstance(e, UsageReport) for e in ok), "Hermes reports no tokens: usage stays unknown"
    failed = turn("quota please")[-1]
    assert failed.status == "failed" and failed.failure.cls == "usage_limit" and failed.failure.retryable
    with pytest.raises(ValueError, match="unsupported turn extras"):
        session.start_turn(TurnInput(room_id="room", seat="hermes", run_id="run", run_key="room:hermes", prompt="x",
                                     workspace_path=str(tmp_path), access_mode="full-access",
                                     extras={"json_schema": {}}), lambda _e: None)
