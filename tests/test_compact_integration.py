"""An auto-compact must never consume the waiting chat message or acknowledge its projection."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from concile.dispatch_models import SendRequest
from concile.event_log import EventLog
from concile.orchestrator import ConcileOrchestrator
from concile.redaction import TurnExecutionError, TurnTimeoutError


@pytest.fixture
def compact_room(tmp_path, monkeypatch):
    log = EventLog(tmp_path / "concile.db")
    orch = ConcileOrchestrator(log)
    try:
        seat = {"handle": "astra", "provider": "codex", "label": "Astra", "model": "gpt-6.3-astra",
                "access_mode": "full-access", "effort": "medium", "enabled": True}
        rid = log.create_room(title="Compact", workspace_path=str(tmp_path), seat_configs=[seat],
                              default_access_mode="full-access", auto_compact=True)["room_id"]
        log.upsert_seat_session(rid, "astra", external_thread_id="thread", transport="codex_app_server_stdio")
        log.update_seat_session_meta(rid, "astra", last_usage={
            "total_tokens": 500_000, "last": {"totalTokens": 212_940}, "modelContextWindow": 258_400,
        })
        calls = []

        def bind(outcome):
            def run(prompt, **kw):
                assert kw["thread_id"] == "thread"
                if (kw.get("slash_command") or {}).get("name") == "compact":
                    calls.append("compact")
                    if isinstance(outcome, Exception):
                        raise outcome
                    return {"thread_id": "thread", **outcome}
                calls.append(prompt)
                return {"response": "Delivered", "thread_id": "thread", "transport": "codex_app_server_stdio",
                        "usage": {"total_tokens": 501_000, "last": {"totalTokens": 31_000},
                                  "modelContextWindow": 258_400}}

            monkeypatch.setattr(orch.codex, "run_turn", run)

        def send(prompt):
            return orch.send_message(SendRequest(room_id=rid, prompt=prompt, wait_seconds=10))["run"]

        yield log, rid, bind, send, calls
    finally:
        orch.close()
        log.close()


def _compact_notes(log, rid):
    return [e["metadata"] for e in log.list_events(rid) if "auto_compact" in e["metadata"]]


@pytest.mark.parametrize("state,used,cap,should_compact", [
    ("notLoaded", 216802, 0, False),
    ("idle", 216802, 0, True),
    ("notLoaded", 232560, 0, True),  # emergency threshold
    ("notLoaded", 216802, 200000, True),
])
def test_window_after_restart_waits_for_fresh_measurement_only_when_safe(tmp_path, monkeypatch, state, used, cap, should_compact):
    from concile.codex_adapter import CodexAdapter

    model = "gpt-6.3-astra"
    adapter = CodexAdapter(codex_bin="/bin/false")
    log = EventLog(tmp_path / "room.db")
    orch = ConcileOrchestrator(log, codex=adapter)
    client = adapter._client
    calls = []
    catalog_ready = should_compact
    monkeypatch.setattr(client, "connect", lambda: "codex_app_server_stdio")

    def rpc(method, params, timeout):
        calls.append(method)
        if method == "model/list":
            return {"data": [{"model": model}] if catalog_ready else []}
        if method == "thread/read":
            return {"thread": {"id": "th", "model": model, "status": {"type": state}}}
        if method == "thread/resume":
            assert params["config"] == {"model_context_window": 872000}
            return {"thread": {"id": "th", "status": {"type": "idle"}, "turns": []}}
        if method == "thread/goal/get":
            return {"goal": None}
        assert method in ("thread/compact/start", "turn/start")
        compact = method == "thread/compact/start"
        tid = "compaction" if compact else "reply"
        item = {"type": "contextCompaction"} if compact else {"type": "agentMessage", "text": "ok"}
        turn = {"id": tid, "status": "completed", "items": [item]}
        client._handle_notification("turn/started", {"threadId": "th", "turn": {"id": tid}})
        if not compact:
            if not should_compact:
                assert params["input"][0]["text"].count("Original pending question") == 1
            assert log.get_seat_session(rid, "astra")["last_usage"]["modelContextWindow"] == 258400
            client._handle_notification("thread/tokenUsage/updated", {"threadId": "th", "turnId": tid,
                                        "tokenUsage": {"modelContextWindow": 828400, "last": {"totalTokens": 220000}}})
        client._handle_notification("item/completed", {"threadId": "th", "turnId": tid, "item": item})
        client._handle_notification("turn/completed", {"threadId": "th", "turn": turn})
        return {"turn": turn}

    monkeypatch.setattr(client, "_request", rpc)
    try:
        orch.save_provider_instance(instance_id="codex", driver="codex", config={
            "context_profiles": {model: {"window_tokens": 872000, "active_tokens": cap}}})
        rid = log.create_room(title="Window", workspace_path=str(tmp_path), seat_configs=[
            {"handle": "astra", "provider": "codex", "model": model, "access_mode": "full-access", "enabled": True}],
            default_access_mode="full-access", auto_compact=True)["room_id"]
        log.upsert_seat_session(rid, "astra", external_thread_id="th", transport="codex_app_server_stdio")
        log.update_seat_session_meta(rid, "astra", last_usage={"modelContextWindow": 258400, "last": {"totalTokens": used}})
        if not catalog_ready:
            blocked = orch.send_message(SendRequest(room_id=rid, prompt="Original pending question", wait_seconds=10))["run"]
            assert blocked["status"] == "error"
            assert not log.get_seat_session(rid, "astra")["delivered_seqs"]
            assert calls == ["thread/read", "model/list"]
            catalog_ready = True
        run = orch.send_message(SendRequest(room_id=rid, prompt="Continue", wait_seconds=10))["run"]
        assert run["status"] == "completed"
        assert calls.count("thread/compact/start") == int(should_compact)
        assert calls.count("turn/start") == 1
        usage = log.get_seat_session(rid, "astra")["last_usage"]
        assert usage["modelContextWindow"] == 828400
        assert ("compact_baseline" in usage) == should_compact
        assert "compact_failed_at" not in usage
    finally:
        orch.close()
        log.close()


@pytest.mark.parametrize("error", [
    TurnTimeoutError("compaction deadline", thread_id="thread", turn_id="compact-turn", outcome_unknown=True),
    TurnExecutionError("compact ACK lost", thread_id="thread", outcome_unknown=True),
])
def test_unknown_compact_outcome_preserves_unanswered_question(compact_room, error):
    log, rid, bind, send, calls = compact_room
    bind(error)
    first = send("Inspect the original issue")
    assert calls == ["compact"]
    assert first["seat_states"]["astra"]["outcome_unknown"] is True
    session = log.get_seat_session(rid, "astra")
    question = next(e for e in log.list_events(rid) if e["kind"] == "question")
    assert session["last_projected_seq"] < question["seq"]
    assert question["seq"] not in session["delivered_seqs"]
    assert "compact_baseline" not in session["last_usage"]
    assert not any(note["auto_compact"] for note in _compact_notes(log, rid))

    # The next send reaches a recovered provider. No user needs to retype the original request.
    bind({})
    assert send("Please continue")["status"] == "completed"
    prompts = [p for p in calls if p != "compact"]
    assert len(prompts) == 1
    assert prompts[0].count("Inspect the original issue") == 1 and "Please continue" in prompts[0]
    reply = next(e for e in log.list_events(rid) if e["kind"] == "proposal")
    assert question["seq"] in reply["metadata"]["delivered_seqs"]


@pytest.mark.parametrize("outcome, confirmed", [
    (TurnExecutionError("compact rejected", outcome_unknown=False), False),
    ({"compact_skipped": True}, None),
    ({}, True),
])
def test_compact_result_controls_baseline_and_metrics(compact_room, outcome, confirmed):
    log, rid, bind, send, calls = compact_room
    bind(outcome)
    assert send("Inspect the issue")["status"] == "completed"
    assert len(calls) == 2 and calls[0] == "compact" and "Inspect the issue" in calls[1]
    usage = log.get_seat_session(rid, "astra")["last_usage"]
    assert ("compact_baseline" in usage) == (confirmed is True)
    notes = _compact_notes(log, rid)
    if confirmed is None:
        assert not notes and "compact_failed_at" not in usage
    else:
        assert len(notes) == 1
        note = notes[0]
        assert note["auto_compact"] is confirmed
        assert note["provider"] == "codex" and note["compact_strategy"] == "hybrid"
        assert isinstance(note["duration_ms"], int) and note["duration_ms"] >= 0


def test_pure_autopilot_continuation_may_observe_but_new_question_must_send(tmp_path, monkeypatch):
    log = EventLog(tmp_path / "room.db")
    orch = ConcileOrchestrator(log)
    seen = []
    try:
        seat = {"handle": "astra", "provider": "codex", "label": "Astra", "model": "gpt-6.3-astra",
                "access_mode": "full-access", "effort": "medium", "enabled": True}
        rid = log.create_room(title="Goal", workspace_path=str(tmp_path), seat_configs=[seat],
                              default_access_mode="full-access", auto_mode="complete", auto_max_rounds=3)["room_id"]

        def run(prompt, **kw):
            seen.append(kw.get("observe_continuation", False))
            signal = "continue" if len(seen) == 1 else "done"
            return {"response": f'Work {len(seen)}\n[CONCILE_STATUS status={signal} reason="progress"]',
                    "thread_id": "thread", "transport": "codex_app_server_stdio", "prompt_delivered": not seen[-1]}

        monkeypatch.setattr(orch.codex, "run_turn", run)
        orch.send_message(SendRequest(room_id=rid, prompt="First question", wait_seconds=10))
        assert seen == [False, True]
        orch.send_message(SendRequest(room_id=rid, prompt="Second question", wait_seconds=10))
        assert seen == [False, True, False]
    finally:
        orch.close()
        log.close()


@pytest.mark.parametrize("disconnect", [False, True])
def test_reopen_after_lost_compact_ack_checks_busy_thread_before_reprojecting(tmp_path, monkeypatch, disconnect):
    from concile.codex_adapter import CodexAdapter
    from concile.providers.transport import RpcConnectionClosed

    sends = []
    for phase in (["first", "offline", "recovered"] if disconnect else ["first", "recovered"]):
        reopened = phase != "first"
        log = EventLog(tmp_path / "restart.db")
        adapter = CodexAdapter(codex_bin="/bin/false")
        orch = ConcileOrchestrator(log, codex=adapter)
        calls = []
        try:
            if not reopened:
                seat = {"handle": "astra", "provider": "codex", "label": "Astra", "model": "gpt-6.3-astra",
                        "access_mode": "full-access", "effort": "medium", "enabled": True}
                rid = log.create_room(title="Recovery", workspace_path=str(tmp_path), seat_configs=[seat],
                                      default_access_mode="full-access", auto_compact=True)["room_id"]
                log.upsert_seat_session(rid, "astra", external_thread_id="t1", transport="codex_app_server_stdio")
                log.update_seat_session_meta(rid, "astra", last_usage={
                    "last": {"totalTokens": 212940}, "modelContextWindow": 258400})
            client = adapter._client
            monkeypatch.setattr(client, "connect", lambda: "codex_app_server_stdio")

            def rpc(method, params, timeout, on_response=None):
                calls.append(method)
                if phase == "offline":
                    raise RpcConnectionClosed("fixture", "end of stream")
                if method in ("thread/resume", "thread/read"):
                    busy = reopened and method == "thread/resume"
                    turn = {"id": "compact", "status": "inProgress" if busy else "completed",
                            "items": [{"type": "contextCompaction"}]}
                    return {"thread": {"id": "t1", "status": {"type": "active" if busy else "idle"},
                                       "turns": [turn] if reopened else []}}
                if method == "thread/goal/get":
                    return {"goal": None}
                if method == "thread/compact/start":
                    raise TimeoutError("lost compact acknowledgement")
                assert method == "turn/start" and reopened and "thread/read" in calls
                text = params["input"][0]["text"]
                sends.append(text)
                turn = {"id": "reply", "status": "completed", "items": [{"type": "agentMessage", "text": "finished"}]}
                client._handle_notification("turn/started", {"threadId": "t1", "turn": {"id": "reply"}})
                client._handle_notification("turn/completed", {"threadId": "t1", "turn": turn})
                return {"turn": turn}

            # Exercise _request's actual transport error mapping and both adapter layers.
            def unexpected_exec(*args, **kwargs):
                calls.append("exec")
                return {"thread_id": "t1", "transport": "codex_exec_resume", "response": "duplicate"}

            monkeypatch.setattr(client, "_live_connection", lambda: SimpleNamespace(request=rpc))
            monkeypatch.setattr("concile.codex_adapter.run_codex_exec_fallback", unexpected_exec)
            prompt = {"first": "original-request", "offline": "held-request", "recovered": "resume-request"}[phase]
            out = orch.send_message(SendRequest(room_id=rid, prompt=prompt, wait_seconds=8))
            assert "exec" not in calls
            assert calls.count("turn/start") == int(phase == "recovered")
            assert calls.count("thread/compact/start") == int(not reopened)
            assert out["run"]["status"] == ("completed" if phase == "recovered" else "error")
            if phase != "recovered":
                assert out["run"]["seat_states"]["astra"]["outcome_unknown"]
                assert log.get_seat_session(rid, "astra")["last_projected_seq"] == 0
            if phase == "offline":
                assert calls == ["thread/resume"]
        finally:
            orch.close()
            log.close()
    assert len(sends) == 1
    assert sends[0].count("original-request") == 1 and sends[0].count("resume-request") == 1
    assert sends[0].count("held-request") == int(disconnect)


@pytest.mark.parametrize("automatic", [False, True], ids=["manual", "automatic"])
@pytest.mark.parametrize("outcome", ["connect_error", "new_thread", "model_text", "native_ack"])
def test_agy_compact_only_rebases_the_resumed_native_command(tmp_path, monkeypatch, automatic, outcome):
    """A plain reply with the same conversation id can never acknowledge an ACP compaction."""
    import json

    from test_concile_agy_acp_and_fast_btw import FAKE_AGY_ACP_SCRIPT, _write_exec

    from concile.agy_adapter import AgyAdapter

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("CONCILE_AGY_LEAN_HOME", str(tmp_path / "lean"))
    monkeypatch.setenv("CONCILE_AGY_TRANSPORT", "acp")
    monkeypatch.setenv("FAKE_AGY_LOG", str(tmp_path / "rpc.log"))
    monkeypatch.setenv("FAKE_AGY_FAIL_ACP", "1" if outcome == "connect_error" else "0")
    script = FAKE_AGY_ACP_SCRIPT
    if outcome == "new_thread":
        script = script.replace('sid = params.get("sessionId") or "agy_resumed"', 'sid = "different"')
    if outcome == "native_ack":
        script = script.replace('    else:\n        reply = f"ACP_OK', '    elif text != "/compact":\n        reply = f"ACP_OK')
    adapter = AgyAdapter(agy_bin=_write_exec(tmp_path / "fake", script), prefer_acp=True,
                         data_dir=tmp_path / "data", brain_root=tmp_path / "brain")
    log = EventLog(tmp_path / "test.db")
    orch = ConcileOrchestrator(log, agy=adapter)
    try:
        seat = {"handle": "neon", "provider": "antigravity", "label": "Neon", "model": "gemini-4-neon",
                "access_mode": "turbo", "enabled": True}
        rid = log.create_room(title="Probe", workspace_path=str(tmp_path), seat_configs=[seat],
                              auto_compact=automatic, default_access_mode="turbo")["room_id"]
        log.upsert_seat_session(rid, "neon", external_thread_id="conv_fallback_1", transport="agy_acp_stdio")
        log.update_seat_session_meta(rid, "neon", last_usage={
            "modelContextWindow": 100000, "last": {"totalTokens": 97000}})
        orch.send_message(SendRequest(room_id=rid, prompt="Inspect" if automatic else "/compact", wait_seconds=10))
        session = log.get_seat_session(rid, "neon")
        assert ("compact_baseline" in session["last_usage"]) == (outcome == "native_ack")
        if automatic:
            assert any(note["auto_compact"] for note in _compact_notes(log, rid)) == (outcome == "native_ack")
        events = [json.loads(line) for line in (tmp_path / "rpc.log").read_text().splitlines()]
        if outcome == "connect_error":
            # An ordinary pending question can still fall back on a new attempt.
            assert sum("--input-format" in e["argv"] for e in events if e.get("event") == "spawn") <= int(automatic)
        else:
            commands = [e["params"] for e in events if e.get("method") == "session/prompt"
                        and e["params"]["prompt"][0]["text"] == "/compact"]
            assert [p["sessionId"] for p in commands] == ([] if outcome == "new_thread" else ["conv_fallback_1"])
    finally:
        orch.close()
        log.close()
