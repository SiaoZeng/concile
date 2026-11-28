"""Unit tests for Codex app-server JSON-RPC 2.0 client: model/list, effort, full-access, thinking, fallback."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from concile.codex_adapter import CodexAdapter, CodexAppServerClient, map_access_to_sandbox  # noqa: E402


FAKE_CODEX_SCRIPT = r"""
import json, sys, time

for raw in sys.stdin:
    line = raw.strip()
    if not line:
        continue
    msg = json.loads(line)
    method = msg.get("method")
    mid = msg.get("id")
    params = msg.get("params") or {}
    if mid is None:
        continue
    if method == "initialize":
        sys.stdout.write(json.dumps({"id": mid, "result": {"userAgent": "fake-codex"}}) + "\n")
        sys.stdout.flush()
    elif method == "model/list":
        sys.stdout.write(json.dumps({
            "id": mid,
            "result": {
                "data": [{
                    "id": "gpt-6.2-sol",
                    "displayName": "GPT-6.2-Sol",
                    "defaultReasoningEffort": "low",
                    "supportedReasoningEfforts": [{"reasoningEffort": "low"}, {"reasoningEffort": "xhigh"}],
                }]
            }
        }) + "\n")
        sys.stdout.flush()
    elif method == "thread/start":
        sys.stdout.write(json.dumps({"id": mid, "result": {"thread": {"id": "thr_1"}, "model": params.get("model") or "gpt-6.2-sol"}}) + "\n")
        sys.stdout.flush()
    elif method == "thread/resume":
        tid = params.get("threadId", "thr_1")
        sys.stdout.write(json.dumps({"id": mid, "result": {"thread": {"id": tid}, "model": params.get("model") or "gpt-6.2-sol"}}) + "\n")
        sys.stdout.flush()
    elif method == "turn/start":
        tid = params.get("threadId", "thr_1")
        eff = params.get("effort", "")
        sys.stdout.write(json.dumps({"id": mid, "result": {"turn": {"id": "turn_1"}}}) + "\n")
        sys.stdout.flush()
        sys.stdout.write(json.dumps({"method": "item/reasoning/summaryTextDelta", "params": {"threadId": tid, "turnId": "turn_1", "delta": "Thinking deeply..."}}) + "\n")
        sys.stdout.flush()
        sys.stdout.write(json.dumps({"method": "item/agentMessage/delta", "params": {"threadId": tid, "turnId": "turn_1", "itemId": "it1", "delta": f"Codex({eff}): OK"}}) + "\n")
        sys.stdout.flush()
        sys.stdout.write(json.dumps({"method": "turn/completed", "params": {"threadId": tid, "turn": {"id": "turn_1", "items": [], "error": None}}}) + "\n")
        sys.stdout.flush()
"""


def test_codex_app_server_models_thinking_and_effort(tmp_path):
    fake_bin = tmp_path / "fake_codex"
    fake_bin.write_text(f"#!{sys.executable}\n{FAKE_CODEX_SCRIPT}", encoding="utf-8")
    fake_bin.chmod(0o755)

    assert map_access_to_sandbox("full-access") == "danger-full-access"
    assert map_access_to_sandbox("read-only") == "read-only"
    assert map_access_to_sandbox("workspace-edit") == "workspace-write"

    client = CodexAppServerClient(codex_bin=str(fake_bin))
    deltas = []
    thoughts = []
    try:
        models = client.list_models()
        assert models[0]["id"] == "gpt-6.2-sol"
        assert models[0]["efforts"] == ["low", "xhigh"]

        res1 = client.run_turn(
            "Evaluate this plan",
            workspace_path=str(tmp_path),
            model="gpt-6.2-sol",
            effort="xhigh",
            sandbox="danger-full-access",
            on_delta=lambda full, _: deltas.append(full),
            on_thinking=lambda full, _: thoughts.append(full),
        )
        assert res1["transport"] == "codex_app_server_stdio"
        assert res1["response"] == "Codex(xhigh): OK"
        assert res1["thinking"] == "Thinking deeply..."
        assert thoughts and thoughts[-1] == "Thinking deeply..."
    finally:
        client.close()


def test_codex_adapter_falls_back_to_codex_exec(tmp_path, monkeypatch):
    adapter = CodexAdapter(codex_bin="/usr/bin/codex", prefer_app_server=True)
    monkeypatch.setattr(adapter._client, "run_turn", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("daemon down")))

    seen = {}

    def fake_run(cmd, **kw):
        seen["cmd"] = cmd
        out_idx = cmd.index("-o") + 1
        Path(cmd[out_idx]).write_text("Fallback Codex reply", encoding="utf-8")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    res = adapter.run_turn("Check repo", sandbox="danger-full-access", workspace_path=str(tmp_path), effort="high", access_mode="full-access")
    assert res["transport"] == "codex_exec"
    assert res["response"] == "Fallback Codex reply"
    assert "danger-full-access" in seen["cmd"]
    assert 'model_reasoning_effort="high"' in seen["cmd"]


def test_codex_partial_text_does_not_mask_failed_or_interrupted_turn_or_exec_error(tmp_path, monkeypatch):
    import pytest
    from concile.codex_adapter import run_codex_exec_fallback

    script = r"""
import json, sys

for raw in sys.stdin:
    line = raw.strip()
    if not line:
        continue
    msg = json.loads(line)
    method = msg.get("method")
    mid = msg.get("id")
    params = msg.get("params") or {}
    if mid is None:
        continue
    if method == "initialize":
        sys.stdout.write(json.dumps({"id": mid, "result": {"userAgent": "fake-codex"}}) + "\n")
    elif method == "thread/start":
        sys.stdout.write(json.dumps({"id": mid, "result": {"thread": {"id": "thr_fail_1"}, "model": "gpt-6.2-sol"}}) + "\n")
    elif method == "thread/resume":
        sys.stdout.write(json.dumps({"id": mid, "result": {"thread": {"id": params["threadId"]}, "model": "gpt-6.2-sol"}}) + "\n")
    elif method == "turn/start":
        tid = params["threadId"]
        text = params["input"][0]["text"]
        turn_id = "turn_int" if "interrupt" in text else "turn_fail"
        status = "interrupted" if "interrupt" in text else "failed"
        err = None if status == "interrupted" else {"message": "sandbox crash"}
        sys.stdout.write(json.dumps({"id": mid, "result": {"turn": {"id": turn_id}}}) + "\n")
        sys.stdout.flush()
        sys.stdout.write(json.dumps({"method": "item/agentMessage/delta", "params": {"threadId": tid, "turnId": turn_id, "itemId": "i1", "delta": "CODEX_PARTIAL_PROGRESS"}}) + "\n")
        sys.stdout.flush()
        sys.stdout.write(json.dumps({"method": "turn/completed", "params": {"threadId": tid, "turn": {"id": turn_id, "status": status, "items": [], "error": err}}}) + "\n")
    sys.stdout.flush()
"""
    fake_bin = tmp_path / "fake_codex_fail"
    fake_bin.write_text(f"#!{sys.executable}\n{script}", encoding="utf-8")
    fake_bin.chmod(0o755)

    client = CodexAppServerClient(codex_bin=str(fake_bin))
    try:
        with pytest.raises(RuntimeError) as exc_fail:
            client.run_turn("trigger fail", sandbox="danger-full-access", timeout=10)
        assert "sandbox crash" in str(exc_fail.value)
        assert getattr(exc_fail.value, "partial_text", "") == "CODEX_PARTIAL_PROGRESS"
        assert getattr(exc_fail.value, "terminal_status", "") == "error"

        with pytest.raises(RuntimeError) as exc_int:
            client.run_turn("trigger interrupt", sandbox="danger-full-access", thread_id="thr_fail_1", timeout=10)
        assert "interrupted" in str(exc_int.value).lower()
        assert getattr(exc_int.value, "partial_text", "") == "CODEX_PARTIAL_PROGRESS"
        assert getattr(exc_int.value, "terminal_status", "") == "interrupted"
    finally:
        client.close()

    # codex exec fallback also must NOT mask non-zero exit with partial stdout
    def fake_exec_fail(cmd, **kw):
        return subprocess.CompletedProcess(cmd, 2, stdout="PARTIAL_EXEC_TEXT", stderr="exec failed hard")

    monkeypatch.setattr(subprocess, "run", fake_exec_fail)
    with pytest.raises(RuntimeError) as exc_exec:
        run_codex_exec_fallback("hi", sandbox="danger-full-access", codex_bin="/usr/bin/codex")
    assert "exited 2" in str(exc_exec.value)
    assert getattr(exc_exec.value, "partial_text", "") == "PARTIAL_EXEC_TEXT"


def test_codex_compact_waits_for_context_compaction_item_and_turn_completed_before_focus_turn():
    import pytest
    import threading

    # 1. Bare transport ACK without contextCompaction + turn/completed MUST time out (never report success or launch focus turn!)
    client_hang = CodexAppServerClient(codex_bin="/bin/true")
    rpc_hang = []
    client_hang.connect = lambda: "codex_app_server_stdio"  # type: ignore[method-assign]

    def _req_hang(method, params, timeout=30.0):
        rpc_hang.append((method, params))
        if method == "thread/resume":
            return {"thread": {"id": params["threadId"]}, "model": "gpt-6.2-sol"}
        if method == "thread/compact/start":
            return {}
        raise AssertionError(f"Focus turn must NOT start before compaction completes: {method}")

    client_hang._request = _req_hang  # type: ignore[method-assign]
    with pytest.raises(TimeoutError):
        client_hang.run_turn(
            "focus follow-up", sandbox="danger-full-access",
            thread_id="thr_cmp_hang",
            slash_command={"name": "compact", "arg": "keep decisions", "subcommand": ""},
            timeout=1,
            idle_timeout=1,
        )
    assert [m for m, _ in rpc_hang] == ["thread/resume", "thread/compact/start"]

    # 2. Failed compaction turn MUST raise and NOT launch focus turn!
    client_fail = CodexAppServerClient(codex_bin="/bin/true")
    rpc_fail = []
    client_fail.connect = lambda: "codex_app_server_stdio"  # type: ignore[method-assign]

    def _req_fail(method, params, timeout=30.0):
        rpc_fail.append((method, params))
        if method == "thread/resume":
            return {"thread": {"id": params["threadId"]}, "model": "gpt-6.2-sol"}
        if method == "thread/compact/start":
            tid = params["threadId"]
            client_fail._handle_incoming({"method": "turn/started", "params": {"threadId": tid, "turn": {"id": "cmp_t1"}}})
            threading.Timer(
                0.05,
                lambda: client_fail._handle_incoming({
                    "method": "turn/completed",
                    "params": {"threadId": tid, "turn": {"id": "cmp_t1", "status": "failed", "error": {"message": "compact failed"}, "items": []}},
                }),
            ).start()
            return {}
        raise AssertionError(f"Unexpected RPC after failed compact: {method}")

    client_fail._request = _req_fail  # type: ignore[method-assign]
    with pytest.raises(RuntimeError, match="compact failed"):
        client_fail.run_turn(
            "focus follow-up", sandbox="danger-full-access",
            thread_id="thr_cmp_fail",
            slash_command={"name": "compact", "arg": "keep decisions", "subcommand": ""},
            timeout=5,
        )
    assert [m for m, _ in rpc_fail] == ["thread/resume", "thread/compact/start"]

    # 3. Foreign thread / duplicate events ignored; focus turn starts strictly AFTER item/completed(contextCompaction) + turn/completed!
    client_ok = CodexAppServerClient(codex_bin="/bin/true")
    events_order = []
    client_ok.connect = lambda: "codex_app_server_stdio"  # type: ignore[method-assign]

    def _req_ok(method, params, timeout=30.0):
        events_order.append(f"rpc:{method}")
        if method == "thread/resume":
            return {"thread": {"id": params["threadId"]}, "model": "gpt-6.2-sol"}
        if method == "thread/compact/start":
            tid = params["threadId"]

            def _emit():
                # Foreign thread compaction event must be ignored
                client_ok._handle_incoming({
                    "method": "item/completed",
                    "params": {"threadId": "thr_FOREIGN", "turnId": "cmp_foreign", "item": {"type": "contextCompaction", "id": "ic_f"}},
                })
                client_ok._handle_incoming({
                    "method": "turn/completed",
                    "params": {"threadId": "thr_FOREIGN", "turn": {"id": "cmp_foreign", "status": "completed", "items": []}},
                })
                client_ok._handle_incoming({"method": "turn/started", "params": {"threadId": tid, "turn": {"id": "cmp_t2"}}})
                # Real thread compaction item (including duplicate) followed by turn/completed
                events_order.append("evt:contextCompaction")
                for _ in range(2):
                    client_ok._handle_incoming({
                        "method": "item/completed",
                        "params": {"threadId": tid, "turnId": "cmp_t2", "item": {"type": "contextCompaction", "id": "ic_1"}},
                    })
                events_order.append("evt:compact_turn_completed")
                client_ok._handle_incoming({
                    "method": "turn/completed",
                    "params": {"threadId": tid, "turn": {"id": "cmp_t2", "status": "completed", "items": []}},
                })

            threading.Timer(0.05, _emit).start()
            return {}
        if method == "turn/start":
            tid = params["threadId"]
            threading.Timer(
                0.02,
                lambda: (
                    client_ok._handle_incoming({"method": "item/agentMessage/delta", "params": {"threadId": tid, "turnId": "focus_t1", "itemId": "m1", "delta": "Focus summary"}}),
                    client_ok._handle_incoming({"method": "turn/completed", "params": {"threadId": tid, "turn": {"id": "focus_t1", "status": "completed", "items": []}}}),
                ),
            ).start()
            return {"turn": {"id": "focus_t1"}}
        raise AssertionError(f"Unexpected RPC: {method}")

    client_ok._request = _req_ok  # type: ignore[method-assign]
    out = client_ok.run_turn(
        "focus prompt", sandbox="danger-full-access",
        thread_id="thr_cmp_ok",
        slash_command={"name": "compact", "arg": "keep decisions", "subcommand": ""},
        timeout=5,
    )
    assert "Focus summary" in out["response"]
    assert events_order.index("evt:contextCompaction") < events_order.index("rpc:turn/start")
    assert events_order.index("evt:compact_turn_completed") < events_order.index("rpc:turn/start")


def test_codex_dual_seat_steering_and_expected_turn_id_validation():
    import pytest

    adapter = CodexAdapter(codex_bin="/bin/true")
    steered_rpcs = []
    adapter._client.is_connected = lambda: True  # type: ignore[method-assign]

    def _fake_steer(tid, expected_tid, text):
        steered_rpcs.append((tid, expected_tid, text))
        return {"ok": True, "thread_id": tid, "turn_id": expected_tid}

    adapter._client.steer_turn = _fake_steer  # type: ignore[method-assign]

    # Register TWO concurrent Codex seats in the SAME room
    adapter.register_active_turn(room_id="room_dual", seat_handle="codex-a", run_id="run_1", thread_id="thr_a", turn_id="turn_a")
    adapter.register_active_turn(room_id="room_dual", seat_handle="codex-b", run_id="run_1", thread_id="thr_b", turn_id="turn_b")

    # Ambiguous legacy room-only steer MUST be rejected BEFORE RPC
    with pytest.raises(ValueError, match="ambiguous|mehrdeutig|multiple"):
        adapter.steer_room("room_dual", "switch direction")
    assert steered_rpcs == []

    # Stale expectedTurnId MUST be rejected BEFORE RPC
    with pytest.raises(ValueError, match="stale|mismatch|expectedTurnId"):
        adapter.steer_turn(room_id="room_dual", seat_handle="codex-a", run_id="run_1", expected_turn_id="turn_OLD", text="oops")
    assert steered_rpcs == []

    # Exact seat + run + expectedTurnId steers ONLY codex-b!
    res_b = adapter.steer_turn(room_id="room_dual", seat_handle="codex-b", run_id="run_1", expected_turn_id="turn_b", text="focus B")
    assert res_b["turn_id"] == "turn_b"
    assert steered_rpcs == [("thr_b", "turn_b", "focus B")]

    # Unregister codex-b -> now legacy steer_room works unambiguously for the single remaining turn codex-a
    adapter.unregister_active_turn(room_id="room_dual", seat_handle="codex-b", run_id="run_1")
    res_a = adapter.steer_room("room_dual", "focus A")
    assert res_a["turn_id"] == "turn_a"
    assert steered_rpcs[-1] == ("thr_a", "turn_a", "focus A")


def test_codex_early_session_bind_no_exec_fallback_on_goal_or_mutating_send_and_multiturn_goal_observer(tmp_path, monkeypatch):
    import pytest
    import threading

    # 1. Early on_session_bound fires strictly BEFORE thread/goal/set and turn/start, even if crash happens before first delta!
    events_log = []
    client = CodexAppServerClient(codex_bin="/bin/true")
    client.connect = lambda: "codex_app_server_stdio"  # type: ignore[method-assign]

    def _req_crash_after_send(method, params, timeout=30.0):
        events_log.append(f"rpc:{method}")
        if method == "thread/start":
            return {"thread": {"id": "thr_bound_early"}, "model": "gpt-6.2-sol"}
        if method == "thread/goal/set":
            return {}
        if method == "turn/start":
            # Simulate transport drop AFTER wire send before ACK!
            raise RuntimeError("Codex app-server stream ended")
        raise AssertionError(f"Unexpected RPC: {method}")

    client._request = _req_crash_after_send  # type: ignore[method-assign]
    bound_calls = []
    mutating_calls = []
    with pytest.raises(RuntimeError):
        client.run_turn(
            "run goal", sandbox="danger-full-access",
            slash_command={"name": "goal", "action": "start", "arg": "Finish parser", "subcommand": ""},
            on_session_bound=lambda tid, tr: (bound_calls.append((tid, tr)), events_log.append(f"bound:{tid}")),
            on_mutating_send=lambda m: mutating_calls.append(m),
        )
    assert bound_calls == [("thr_bound_early", "codex_app_server_stdio")]
    assert events_log.index("bound:thr_bound_early") < events_log.index("rpc:thread/goal/set")
    assert events_log.index("rpc:thread/goal/set") < events_log.index("rpc:turn/start")
    assert "thread/goal/set" in mutating_calls and "turn/start" in mutating_calls

    # 2. CodexAdapter NEVER falls back to `codex exec` for native /goal or after ANY mutating RPC send,
    #    while preserving regular non-goal fallback BEFORE any mutating send!
    adapter = CodexAdapter(codex_bin="/usr/bin/codex", prefer_app_server=True)
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: pytest.fail("codex exec fallback forbidden for native /goal or post-mutating-send"))
    monkeypatch.setattr(adapter._client, "run_turn", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("app-server unavailable")))
    with pytest.raises(RuntimeError, match="app-server unavailable"):
        adapter.run_turn("work", sandbox="danger-full-access", slash_command={"name": "goal", "action": "start", "arg": "Do X", "subcommand": ""})

    def _fail_after_mutating(*_a, **kw):
        if kw.get("on_mutating_send"):
            kw["on_mutating_send"]("turn/start")
        raise RuntimeError("transport dropped before ACK")

    monkeypatch.setattr(adapter._client, "run_turn", _fail_after_mutating)
    with pytest.raises(RuntimeError, match="transport dropped"):
        adapter.run_turn("regular prompt after mutating send", sandbox="danger-full-access")

    # 3. Multi-turn Codex Goal Observer stays bound across >= 2 turns and ignores foreign thread notifications!
    mt_client = CodexAppServerClient(codex_bin="/bin/true")
    mt_client.connect = lambda: "codex_app_server_stdio"  # type: ignore[method-assign]
    goal_events = []

    def _req_multiturn(method, params, timeout=30.0):
        if method == "thread/start":
            return {"thread": {"id": "thr_mt_1"}, "model": "gpt-6.2-sol"}
        if method == "thread/goal/set":
            return {}
        if method == "turn/start":
            tid = params["threadId"]

            def _emit_two_turns():
                # Foreign thread completion must be ignored
                mt_client._handle_incoming({"method": "turn/completed", "params": {"threadId": "thr_FOREIGN", "turn": {"id": "tf", "status": "completed", "items": []}}})
                # Turn 1 completes while goal stays active
                mt_client._handle_incoming({"method": "item/agentMessage/delta", "params": {"threadId": tid, "turnId": "t1", "itemId": "m1", "delta": "Step 1 done."}})
                mt_client._handle_incoming({"method": "thread/tokenUsage/updated", "params": {"threadId": tid, "tokenUsage": {"total": {"totalTokens": 1200}}}})
                mt_client._handle_incoming({"method": "thread/goal/updated", "params": {"threadId": tid, "turnId": "t1", "goal": {"threadId": tid, "objective": "Multi-turn goal", "status": "active", "tokensUsed": 1200, "timeUsedSeconds": 3, "createdAt": 1, "updatedAt": 2}}})
                mt_client._handle_incoming({"method": "turn/completed", "params": {"threadId": tid, "turn": {"id": "t1", "status": "completed", "items": []}}})
                # Turn 2 starts and completes the goal
                mt_client._handle_incoming({"method": "turn/started", "params": {"threadId": tid, "turn": {"id": "t2"}}})
                mt_client._handle_incoming({"method": "turn/plan/updated", "params": {"threadId": tid, "turnId": "t2", "plan": [{"step": "Verify", "status": "completed"}]}})
                mt_client._handle_incoming({"method": "turn/diff/updated", "params": {"threadId": tid, "turnId": "t2", "diff": "+ok"}})
                mt_client._handle_incoming({"method": "item/agentMessage/delta", "params": {"threadId": tid, "turnId": "t2", "itemId": "m2", "delta": "Step 2 verified."}})
                mt_client._handle_incoming({"method": "thread/goal/updated", "params": {"threadId": tid, "turnId": "t2", "goal": {"threadId": tid, "objective": "Multi-turn goal", "status": "complete", "tokensUsed": 2500, "timeUsedSeconds": 6, "createdAt": 1, "updatedAt": 3}}})
                mt_client._handle_incoming({"method": "turn/completed", "params": {"threadId": tid, "turn": {"id": "t2", "status": "completed", "items": []}}})

            threading.Timer(0.05, _emit_two_turns).start()
            return {"turn": {"id": "t1"}}
        raise AssertionError(f"Unexpected RPC: {method}")

    mt_client._request = _req_multiturn  # type: ignore[method-assign]
    out_mt = mt_client.run_turn(
        "execute goal", sandbox="danger-full-access",
        slash_command={"name": "goal", "action": "start", "arg": "Multi-turn goal", "subcommand": ""},
        goal_mode=True,
        on_goal_event=lambda ev_name, payload: goal_events.append((ev_name, payload)),
        timeout=5,
    )
    assert "Step 1 done." in out_mt["response"]
    assert "Step 2 verified." in out_mt["response"]
    assert out_mt["turns_completed"] == 2
    assert out_mt["goal_state"]["status"] == "complete"
    assert out_mt["goal_state"]["tokensUsed"] == 2500
    assert any(name == "turn/diff/updated" for name, _ in goal_events)
    assert any(name == "turn/plan/updated" for name, _ in goal_events)


def test_compact_requires_new_turn_and_two_independent_completion_frames(monkeypatch):
    client = CodexAppServerClient(codex_bin="/bin/true")
    monkeypatch.setattr(client, "connect", lambda: "codex_app_server_stdio")
    started = []

    def request(method, params, timeout):
        if method == "thread/resume":
            return {"thread": {"id": "thread", "turns": [{"id": "old"}]}}
        assert method == "thread/compact/start"
        comp = client._compactions_by_thread["thread"]

        def emit(method_name, **fields):
            client._handle_incoming({"method": method_name, "params": {"threadId": "thread", **fields}})

        emit("turn/started", turn={"id": "old"})
        emit("turn/completed", turn={"id": "old", "status": "completed", "items": [{"type": "contextCompaction"}]})
        assert not comp.done.is_set()
        emit("turn/started", turn={"id": "new"})
        emit("turn/completed", turn={"id": "new", "status": "completed", "items": [{"type": "contextCompaction"}]})
        emit("item/completed", turnId="old", item={"type": "contextCompaction"})
        assert not comp.done.is_set()
        emit("item/completed", turnId="new", item={"type": "contextCompaction"})
        assert comp.done.is_set()
        return {}

    monkeypatch.setattr(client, "_request", request)
    result = client.run_turn("", sandbox="danger-full-access", thread_id="thread",
                             slash_command={"name": "compact"}, on_turn_started=lambda th, tr: started.append((th, tr)))
    assert result["turn_id"] == "new"
    assert started == [("thread", "new")]


def test_cancel_registered_compaction_prevents_focus_turn(monkeypatch):
    import pytest
    from concile.redaction import TurnCancelledError

    adapter = CodexAdapter(codex_bin="/bin/true")
    client = adapter._client
    monkeypatch.setattr(client, "connect", lambda: "codex_app_server_stdio")
    monkeypatch.setattr(client, "is_connected", lambda: True)
    calls = []

    def request(method, params, timeout):
        calls.append(method)
        if method == "thread/resume":
            return {"thread": {"id": "thread", "turns": []}}
        if method == "thread/compact/start":
            client._handle_incoming({"method": "turn/started", "params": {"threadId": "thread", "turn": {"id": "active"}}})
            if not stopped_before_registration:
                assert adapter.cancel("room:codex")
            return {}
        assert method == "turn/interrupt"
        assert params == {"threadId": "thread", "turnId": "active"}
        client._handle_incoming({"method": "turn/completed",
                                 "params": {"threadId": "thread", "turn": {"id": "active", "status": "interrupted"}}})
        return {}

    monkeypatch.setattr(client, "_request", request)
    for stopped_before_registration in (False, True):
        calls.clear()
        with pytest.raises(TurnCancelledError):
            adapter.run_turn("focus", room_id="room", seat_handle="codex", run_id="run", thread_id="thread",
                             access_mode="full-access", slash_command={"name": "compact", "arg": "focus"},
                             cancellation_requested=lambda: stopped_before_registration)
        assert calls == ["thread/resume", "thread/compact/start", "turn/interrupt"]


def test_foreign_server_requests_never_attach_to_single_active_turn(monkeypatch):
    from concile.codex_adapter import _TurnTracker
    from concile.acp_adapter import AcpClient

    client = CodexAppServerClient(codex_bin="/bin/true")
    replies = []
    monkeypatch.setattr(client, "_write_json", replies.append)
    tracker = _TurnTracker("thread", None, None, None, on_server_request=lambda _: {"decision": "approve"})
    tracker.turn_id = "turn"
    client._turns_by_thread["thread"] = tracker
    client._turns_by_id["turn"] = tracker
    for thread, turn in (("foreign", "turn"), ("thread", "foreign"), ("foreign", "")):
        client._handle_incoming({"method": "item/commandExecution/requestApproval", "id": 1,
                                 "params": {"threadId": thread, "turnId": turn}})
    assert len(replies) == 3
    assert all("error" in reply for reply in replies)
    acp = AcpClient(provider_id="agy_acp", command=["/bin/true"])
    acp._turns_by_session["session"] = object()
    assert acp._find_tracker("foreign") is None


def test_worktree_test_telemetry_requires_current_turn_and_observed_exit_code():
    from concile.codex_adapter import _TurnTracker

    events = []
    client = CodexAppServerClient(codex_bin="/bin/true")
    tracker = _TurnTracker("thread", None, None, None, on_goal_event=lambda n, value: events.append((n, value)))
    tracker.turn_id = "turn"
    client._turns_by_thread["thread"] = tracker
    client._turns_by_id["turn"] = tracker
    for turn, code in [("previous", 0), ("turn", None), ("turn", 2)]:
        client._handle_incoming({"method": "item/completed", "params": {
            "threadId": "thread", "turnId": turn, "item": {
                "type": "commandExecution", "status": "failed", "command": "pytest",
                "cwd": "/workspace", "exitCode": code}}})
    assert events == [("commandExecution/completed", {"command": "pytest", "cwd": "/workspace", "exit_code": 2})]


def test_supervised_exec_requires_prebound_session_and_committed_send(tmp_path, monkeypatch):
    from concile.event_log import EventLog
    from concile.orchestrator import ConcileOrchestrator

    log = EventLog(db_path=tmp_path / 'state.db')
    adapter = CodexAdapter(codex_bin="/bin/true")
    orch = ConcileOrchestrator(event_log=log, codex=adapter)
    room = log.create_room(title="Fallback", seat_configs=[
        {"handle": "codex", "provider": "codex", "access_mode": "full-access", "enabled": True}])
    rid = room["room_id"]
    monkeypatch.setattr(adapter._client, "run_turn", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("stdio unavailable")))
    launches = []

    def run_cli(args, **kw):
        assert args[1:3] == ["exec", "resume"]
        assert "thread_fixture" in args
        # Read durable state through a separate SQLite connection before the fixture returns an ACK.
        import sqlite3
        with sqlite3.connect(str(tmp_path / 'state.db')) as conn:
            state = json.loads(conn.execute("SELECT seat_states_json FROM runs WHERE status='running'").fetchone()[0])
            marker = state["codex"]["provider_send"]
            assert marker == {"method": "codex/exec", "thread_id": "thread_fixture"}
            assert conn.execute("SELECT count(*) FROM seat_leases WHERE external_thread_id=? AND owner_id<>''",
                                ("thread_fixture",)).fetchone()[0] >= 1
        launches.append(args)
        Path(args[args.index("-o") + 1]).write_text("result", encoding="utf-8")
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", run_cli)
    try:
        fresh = orch.send_message(room_id=rid, prompt="@codex first", wait_seconds=3)
        assert log.get_run(fresh["run_id"])["status"] == "error"
        assert not launches
        log.upsert_seat_session(rid, "codex", external_thread_id="thread_fixture", transport="codex_app_server_stdio")
        resumed = orch.send_message(room_id=rid, prompt="@codex next", wait_seconds=3)
        assert log.get_run(resumed["run_id"])["status"] == "completed"
        assert len(launches) == 1
    finally:
        orch.close()
        log.close()


def test_private_daemon_websocket_roundtrip_survives_client_disconnect():
    import base64
    import concurrent.futures
    import hashlib
    import socket
    import tempfile

    from concile.codex_daemon import CodexDaemonSocket

    with tempfile.TemporaryDirectory(dir="/tmp", prefix="cx-wire-") as temp, socket.socket(socket.AF_UNIX) as server:
        path = Path(temp) / "daemon.sock"
        server.bind(str(path))
        server.listen(1)

        def receive_frame(stream):
            opcode, size = stream.read(2)
            assert size & 128
            size &= 127
            mask = stream.read(4)
            raw = stream.read(size)
            return opcode, bytes(b ^ mask[i % 4] for i, b in enumerate(raw))

        def peer():
            with server.accept()[0] as conn, conn.makefile("rb") as stream:
                conn.settimeout(4)
                assert stream.readline().startswith(b"GET ")
                hdr = dict(line.strip().split(b": ", 1) for line in iter(stream.readline, b"\r\n"))
                digest = hashlib.sha1(hdr[b"Sec-WebSocket-Key"] + b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11").digest()
                conn.sendall(b"HTTP/1.1 101 Switching Protocols\r\nConnection: Upgrade\r\nUpgrade: websocket\r\n"
                             + b"Sec-WebSocket-Accept: " + base64.b64encode(digest) + b"\r\n\r\n")
                assert receive_frame(stream) == (0x81, b"request")
                conn.sendall(b"\x01\x03hel\x89\x01p\x80\x02lo")
                assert receive_frame(stream) == (0x8a, b"p")
                assert stream.read(1) == b""

        with concurrent.futures.ThreadPoolExecutor(1) as pool:
            completed = pool.submit(peer)
            connection = CodexDaemonSocket(path)
            try:
                connection.write_message("request")
                assert next(connection.messages()) == "hello"
            finally:
                connection.close()
            completed.result(timeout=6)
        assert path.is_socket()


def test_daemon_identity_requires_private_owned_path_and_detects_replacement():
    import os
    import socket
    import tempfile
    import pytest

    from concile.codex_daemon import socket_identity

    with tempfile.TemporaryDirectory(dir="/tmp", prefix="cx-identity-") as temp:
        root = Path(temp)
        target = root / "endpoint.sock"
        published = root / "published.sock"
        published.symlink_to(target)
        with socket.socket(socket.AF_UNIX) as first, socket.socket(socket.AF_UNIX) as second:
            first.bind(str(target))
            original = socket_identity(published)
            target.unlink()
            second.bind(str(target))
            assert socket_identity(published) != original
            os.chmod(root, 0o755)
            with pytest.raises(PermissionError):
                socket_identity(published)


def test_daemon_observer_binds_turn_goal_and_native_lineage(monkeypatch):
    import pytest

    adapter = CodexAdapter()
    calls = []
    original = {"id": "turn-a", "status": "inProgress", "items": []}
    turns = [original]
    goal = {"threadId":"thread-a", "objective":"Synthetic goal", "status":"active", "tokensUsed":27, "createdAt":123}
    monkeypatch.setattr(adapter, "daemon_identity", lambda: "instance-a")
    monkeypatch.setattr(adapter, "read_thread", lambda tid, include_turns: {"thread":{"id":tid, "turns":turns}})
    monkeypatch.setattr(adapter, "get_goal", lambda tid: {"goal":goal})
    monkeypatch.setattr(adapter, "list_turns", lambda tid: {"data":[], "nextCursor":None})

    def subscriber(method, params):
        calls.append((method, params))
        return {"thread":{"id":"thread-a"}}

    monkeypatch.setattr(adapter._client, "_request", subscriber)
    kw = {"daemon_identity":"instance-a", "objective":"Synthetic goal", "goal_created_at":123}
    assert adapter.attach_turn("thread-a", "turn-a", **kw)
    assert calls == [("thread/resume", {"threadId":"thread-a"})]
    for tid, turn, params in [("thread-b","turn-a",kw), ("thread-a","turn-b",kw),
                              ("thread-a","turn-a",{**kw,"daemon_identity":"other"}),
                              ("thread-a","turn-a",{**kw,"objective":"Different goal"}),
                              ("thread-a","turn-a",{**kw,"goal_created_at":122})]:
        with pytest.raises((ValueError, RuntimeError)):
            adapter.attach_turn(tid, turn, **params)
    original["status"] = "completed"
    turns.append({"id":"turn-b", "status":"inProgress", "rootTurnId":"turn-a", "items":[]})
    assert adapter.observe_attached_turn("thread-a","turn-a", **kw)["active_turn_id"] == "turn-b"
    turns[-1].pop("rootTurnId")
    with pytest.raises(RuntimeError, match="independent"):
        adapter.attach_turn("thread-a","turn-a", **kw)
    assert len(calls) == 1


def test_watchdog_targets_the_current_child_even_when_root_ack_arrives_late(monkeypatch):
    import pytest
    from concile.redaction import TurnTimeoutError

    client = CodexAppServerClient(codex_bin="/bin/true")
    monkeypatch.setattr(client, "connect", lambda: "fixture")
    interrupts, starts = [], []

    def incoming(method, **turn):
        client._handle_incoming({"method": method, "params": {"threadId": "thread", "turn": turn}})

    def request(method, params, timeout):
        if method == "thread/resume":
            return {"thread": {"id": "thread", "turns": []}}
        if method == "turn/start":
            incoming("turn/started", id="root")
            incoming("turn/completed", id="root", status="completed")
            incoming("turn/started", id="child", rootTurnId="root")
            return {"turn": {"id": "root"}}
        assert method == "turn/interrupt"
        interrupts.append(params["turnId"])
        incoming("turn/completed", id="child", status="interrupted")
        return {}

    monkeypatch.setattr(client, "_request", request)
    with pytest.raises(TurnTimeoutError) as err:
        client.run_turn("wait", thread_id="thread", sandbox="danger-full-access", goal_mode=True,
                        timeout=5, idle_timeout=5, on_turn_started=lambda _, tid: starts.append(tid))
    assert interrupts == ["child"] and starts == ["root", "child"]
    assert err.value.turn_id == "child" and not err.value.outcome_unknown


def test_stop_requires_correlated_terminal_evidence(monkeypatch):
    import pytest
    from concile.codex_adapter import CodexRpcRejectedError
    from concile.redaction import TurnCancelledError, TurnExecutionError

    for action in ("turn/start", "thread/compact/start"):
        for terminal, interrupt_rejected in (("completed", False), ("completed", True), ("interrupted", False),
                                              ("failed", False), ("disconnected", False), ("disconnected", "lost_ack")):
            client = CodexAppServerClient(codex_bin="/bin/true")
            monkeypatch.setattr(client, "connect", lambda: "fixture")
            monkeypatch.setattr(client, "is_connected", lambda: True)
            calls = []

            def incoming(method, **payload):
                client._handle_incoming({"method":method, "params":{"threadId":"thread", **payload}})

            def request(method, params, timeout):
                calls.append(method)
                if method == "thread/resume":
                    return {"thread":{"id":"thread", "turns":[]}}
                if method == "turn/interrupt":
                    if interrupt_rejected == "lost_ack":
                        raise OSError("fixture lost the interrupt ACK")
                    if interrupt_rejected:
                        raise CodexRpcRejectedError(method, -32600, "turn already ended")
                    return {}
                assert method == action
                incoming("turn/started", turn={"id":"active"})
                assert client.interrupt_turn("thread", "active") == (not interrupt_rejected)
                if terminal == "disconnected":
                    client._teardown_proc()
                else:
                    if action == "thread/compact/start" and terminal == "completed":
                        incoming("item/completed", turnId="active", item={"type":"contextCompaction"})
                    incoming("turn/completed", turn={"id":"active", "status":terminal})
                return {"turn":{"id":"active"}}

            monkeypatch.setattr(client, "_request", request)
            def drive():
                return client.run_turn("focus", thread_id="thread", sandbox="danger-full-access",
                                       slash_command={"name":"compact", "arg":"focus"}
                                       if action == "thread/compact/start" else None)

            if terminal == "completed":
                assert drive()["turn_id"] == "active"
            elif terminal == "interrupted":
                with pytest.raises(TurnCancelledError):
                    drive()
            else:
                with pytest.raises(TurnExecutionError) as exc:
                    drive()
                assert exc.value.outcome_unknown is (terminal == "disconnected")
            assert calls == ["thread/resume", action, "turn/interrupt"]


def test_recovered_daemon_routes_new_requests_to_current_native_child(monkeypatch):
    import queue
    import threading
    import pytest

    adapter = CodexAdapter()
    client = adapter._client
    replies = queue.Queue()
    entered, release = threading.Event(), threading.Event()

    class Connection:
        identity = "private"
        def write_message(self, line):
            replies.put(json.loads(line))

    client._daemon = Connection()
    monkeypatch.setattr(adapter, "daemon_identity", lambda: "private")
    turns = [{"id":"root", "status":"completed"}, {"id":"child", "rootTurnId":"root", "status":"inProgress"}]
    monkeypatch.setattr(adapter, "read_thread", lambda tid, include_turns: {"thread":{"id":tid, "turns":turns}})
    monkeypatch.setattr(adapter, "get_goal", lambda tid: {"goal":{"threadId":tid, "objective":"sample",
                                                               "status":"active", "createdAt":123}})
    def ask(req, turn):
        client._handle_incoming({"id":req, "method":"item/tool/requestUserInput",
                                 "params":{"threadId":"thread", "turnId":turn,
                                           "questions":[{"id":"colour", "question":"Choose a colour"}]}})
    seen = []
    def handler(info):
        seen.append(info["provider_request_id"])
        if info["provider_request_id"] == "9":
            entered.set()
            assert release.wait(3)
        return {"decision":"submit", "answers":{"colour":{"answers":["Blue"]}}}

    def resume(method, params):
        assert method == "thread/resume"
        ask(5, "child")  # Notification precedes the resume ACK.
        return {"thread":{"id":"thread"}}

    monkeypatch.setattr(client, "_request", resume)
    kw = {"daemon_identity":"private", "objective":"sample", "goal_created_at":123, "on_server_request":handler}
    assert adapter.attach_turn("thread", "root", **kw) == "child"
    assert replies.get(timeout=2) == {"id":5, "result":{"answers":{"colour":{"answers":["Blue"]}}}}
    ask(6, "past")
    assert replies.get(timeout=2) == {"id":6, "result":{"answers":{}}}
    assert seen == ["5"]
    ask(9, "child")
    assert entered.wait(2)
    turns[-1]["status"] = "failed"
    release.set()
    assert replies.get(timeout=2) == {"id":9, "result":{"answers":{}}}
    snap = adapter.observe_attached_turn("thread", "root", daemon_identity="private", objective="sample", goal_created_at=123)
    assert snap["turn_status"] == "failed" and not snap["active_turn_id"]
    turns[-1]["status"] = "interrupted"
    assert adapter.observe_attached_turn("thread", "root", daemon_identity="private",
                                         objective="sample", goal_created_at=123)["turn_status"] == "interrupted"
    adapter.detach_turn("thread")
    ask(10, "child")
    assert replies.get(timeout=2)["error"]["code"] == -32000
    turns[0]["rootTurnId"] = "earlier"
    turns[-1]["rootTurnId"] = "earlier"
    with pytest.raises(RuntimeError, match="independent"):
        adapter.observe_attached_turn("thread", "root", daemon_identity="private", objective="sample", goal_created_at=123)


def test_codex_progress_aware_timeout_approval_pause_and_clean_interrupt_usage(tmp_path):
    """Verify progress-aware soft->hard extension, hard-cap enforcement with confirmed interrupt & usage, and approval pause."""
    import stat
    import time
    import pytest
    from concile.redaction import TurnTimeoutError

    script = tmp_path / "fake_codex_timing.py"
    script.write_text(
        r'''#!/usr/bin/env python3
import json, sys, threading, time

state = {"interrupted": False}
lock = threading.Lock()
out_lock = threading.Lock()

def emit(obj):
    with out_lock:
        sys.stdout.write(json.dumps(obj) + "\n")
        sys.stdout.flush()

def run_active_complete(tid, turn_id):
    emit({"method": "turn/started", "params": {"threadId": tid, "turn": {"id": turn_id}}})
    for i in range(6):
        time.sleep(0.28)
        emit({"method": "item/agentMessage/delta", "params": {"threadId": tid, "turnId": turn_id, "delta": f"chunk-{i} "}})
    emit({"method": "thread/tokenUsage/updated", "params": {"threadId": tid, "tokenUsage": {"total": {"totalTokens": 12345}}}})
    emit({"method": "turn/completed", "params": {"threadId": tid, "turn": {"id": turn_id, "status": "completed"}}})

def run_active_until_hard_cap(tid, turn_id):
    emit({"method": "turn/started", "params": {"threadId": tid, "turn": {"id": turn_id}}})
    emit({"method": "thread/tokenUsage/updated", "params": {"threadId": tid, "tokenUsage": {"total": {"totalTokens": 42000}}}})
    for i in range(30):
        with lock:
            if state["interrupted"]:
                break
        emit({"method": "item/agentMessage/delta", "params": {"threadId": tid, "turnId": turn_id, "delta": f"step-{i} "}})
        time.sleep(0.25)
    emit({"method": "turn/completed", "params": {"threadId": tid, "turn": {"id": turn_id, "status": "interrupted"}}})

def run_approval_pause(tid, turn_id):
    emit({"method": "turn/started", "params": {"threadId": tid, "turn": {"id": turn_id}}})
    emit({"id": 901, "method": "item/commandExecution/requestApproval", "params": {"threadId": tid, "turnId": turn_id, "command": "pytest"}})

pending_approval = {}

for raw in sys.stdin:
    line = raw.strip()
    if not line:
        continue
    msg = json.loads(line)
    if "method" not in msg and msg.get("id") == 901:
        tid, turn_id = pending_approval["pair"]
        emit({"method": "item/agentMessage/delta", "params": {"threadId": tid, "turnId": turn_id, "delta": "approved-done"}})
        emit({"method": "turn/completed", "params": {"threadId": tid, "turn": {"id": turn_id, "status": "completed"}}})
        continue
    method = msg.get("method")
    mid = msg.get("id")
    params = msg.get("params") or {}
    if mid is None:
        continue
    if method == "initialize":
        emit({"id": mid, "result": {"userAgent": "fake-codex-timing"}})
    elif method in ("thread/start", "thread/resume"):
        tid = params.get("threadId") or "thr_timing_1"
        emit({"id": mid, "result": {"thread": {"id": tid, "model": "gpt-6.2-astra"}}})
    elif method == "turn/start":
        tid = params["threadId"]
        text = (params.get("input") or [{}])[0].get("text", "")
        with lock:
            state["interrupted"] = False
        if "MODE:EXTEND" in text:
            turn_id = "trn_extend"
            emit({"id": mid, "result": {"turn": {"id": turn_id}}})
            threading.Thread(target=run_active_complete, args=(tid, turn_id), daemon=True).start()
        elif "MODE:HARDCAP" in text:
            turn_id = "trn_hardcap"
            emit({"id": mid, "result": {"turn": {"id": turn_id}}})
            threading.Thread(target=run_active_until_hard_cap, args=(tid, turn_id), daemon=True).start()
        elif "MODE:APPROVAL" in text:
            turn_id = "trn_approval"
            pending_approval["pair"] = (tid, turn_id)
            emit({"id": mid, "result": {"turn": {"id": turn_id}}})
            threading.Thread(target=run_approval_pause, args=(tid, turn_id), daemon=True).start()
    elif method == "turn/interrupt":
        with lock:
            state["interrupted"] = True
        emit({"id": mid, "result": {"ok": True}})
    else:
        emit({"id": mid, "result": {}})
''',
        encoding="utf-8",
    )
    script.chmod(script.stat().st_mode | stat.S_IXUSR)

    adapter = CodexAdapter(codex_bin=str(script), prefer_app_server=True)
    try:
        # 1. Actively streaming turn exceeds soft timeout (1s) but completes cleanly under max_timeout (5s)!
        statuses = []
        res_ext = adapter.run_turn(
            "MODE:EXTEND",
            workspace_path=str(tmp_path),
            access_mode="full-access",
            timeout=1,
            idle_timeout=1,
            max_timeout=5,
            on_status=lambda s: statuses.append(s),
        )
        assert "chunk-5" in res_ext["response"]
        assert any("extended" in s.lower() for s in statuses), statuses

        # 2. Hard cap (2s) stops endless active stream, confirms turn/interrupt cleanly (outcome_unknown=False),
        #    preserves partial text & token usage, and detaches late delta callbacks!
        late_deltas_after_exc = []
        after_exc = [False]

        def _delta_cb(full, chunk):
            if after_exc[0]:
                late_deltas_after_exc.append(full)

        with pytest.raises(TurnTimeoutError) as exc_info:
            adapter.run_turn(
                "MODE:HARDCAP",
                workspace_path=str(tmp_path),
                access_mode="full-access",
                timeout=1,
                idle_timeout=1,
                max_timeout=2,
                on_delta=_delta_cb,
            )
        after_exc[0] = True
        time.sleep(0.35)
        err = exc_info.value
        assert err.outcome_unknown is False
        assert "step-0" in err.partial_text
        assert err.usage.get("total_tokens") == 42000
        assert late_deltas_after_exc == []

        # 3. Approval / user-input wait (1.3s > timeout=1s) pauses deadline & idle timer instead of false timeout!
        def _slow_approval(req):
            time.sleep(1.3)
            return {"decision": "approve"}

        res_app = adapter.run_turn(
            "MODE:APPROVAL",
            workspace_path=str(tmp_path),
            access_mode="full-access",
            timeout=1,
            idle_timeout=1,
            max_timeout=1,
            on_server_request=_slow_approval,
        )
        assert "approved-done" in res_app["response"]
    finally:
        adapter.close()


def test_codex_timeout_env_defaults_and_monotonic_terminal_status_guard(tmp_path, monkeypatch):
    """Verify extended configurable turn timeouts and monotonic terminal status protection against streaming regressions."""
    from concile.event_log import EventLog
    from concile.orchestrator import ConcileOrchestrator

    # 1. EventLog monotonic terminal-status guard + partial_checkpoint status normalization
    log = EventLog(db_path=tmp_path / "concile.db")
    try:
        room = log.create_room(
            title="Monotonic",
            workspace_path=str(tmp_path),
            seat_configs=[{"handle": "codex", "provider": "codex", "enabled": True, "access_mode": "full-access"}],
        )
        rid = room["room_id"]
        run = log.create_run(room_id=rid, round_id="rnd_m1", mode="chat", prompt_preview="p", seat_configs=room["seat_configs"])
        log.update_run_seat(run["run_id"], "codex", {"status": "streaming", "partial_text": "working..."})
        log.update_run_seat(run["run_id"], "codex", {"status": "interrupted", "error": "Codex exceeded total limit", "partial_text": "working..."})
        # Late streaming delta MUST NOT regress terminal status back to `streaming`!
        log.update_run_seat(run["run_id"], "codex", {"status": "streaming", "partial_text": "late delta"})
        snap_run = log.get_run(run["run_id"])
        assert snap_run["seat_states"]["codex"]["status"] == "interrupted"
        assert snap_run["seat_states"]["codex"]["partial_text"] == "working..."

        # Even if a row in SQLite has corrupt `streaming` status alongside an error, finish_run normalizes checkpoint!
        run2 = log.create_run(room_id=rid, round_id="rnd_m2", mode="chat", prompt_preview="p2", seat_configs=room["seat_configs"])
        log.update_run_seat(run2["run_id"], "codex", {"status": "streaming", "partial_text": "half done", "error": "Timeout 1800s"})
        finished = log.finish_run(run2["run_id"], status="partial_error")
        assert finished["seat_states"]["codex"]["status"] == "error"
        notes = [e for e in log.list_events(rid) if e["kind"] == "system_note" and e["metadata"].get("run_id") == run2["run_id"]]
        assert len(notes) == 1
        assert notes[0]["metadata"]["terminal_status"] == "error"

        # 2. Orchestrator default & env-configurable turn timeouts pass `timeout=3600`, `idle_timeout=900`, `max_timeout=14400`
        captured = []

        class _SpyProgressCodex:
            supports_progress_timeout = True
            def is_available(self): return True
            def list_models(self, force_refresh=False): return []
            def cancel(self, key): return False
            def close(self): pass
            def run_turn(self, prompt, **kw):
                captured.append(dict(kw))
                return {"transport": "codex_app_server_stdio", "thread_id": "t1", "model": "gpt-6.2-astra", "response": "ok"}

        monkeypatch.delenv("CONCILE_TURN_TIMEOUT", raising=False)
        monkeypatch.delenv("CONCILE_TURN_MAX_TIMEOUT", raising=False)
        monkeypatch.delenv("CONCILE_IDLE_TIMEOUT", raising=False)
        orch = ConcileOrchestrator(event_log=log, codex=_SpyProgressCodex())
        try:
            res_def = orch.send_message(room_id=rid, prompt="@codex deep research", wait_seconds=5)
            assert res_def["run"]["status"] == "completed"
            assert captured[-1]["timeout"] == 3600
            assert captured[-1]["idle_timeout"] == 900
            assert captured[-1]["max_timeout"] == 14400

            # Explicit short timeout MUST NOT silently auto-extend!
            res_exp = orch.send_message(room_id=rid, prompt="@codex quick check", timeout=45, wait_seconds=5)
            assert res_exp["run"]["status"] == "completed"
            assert captured[-1]["timeout"] == 45
            assert "max_timeout" not in captured[-1]
        finally:
            orch.close()
    finally:
        log.close()
