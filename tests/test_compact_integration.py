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
