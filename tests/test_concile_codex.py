"""Unit tests for Codex app-server JSON-RPC 2.0 client: model/list, effort, full-access, thinking, fallback."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from concile.dispatch_models import SendRequest
from concile.codex_adapter import CodexAdapter, CodexAppServerClient, map_access_to_sandbox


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


def _exec_fixture(tmp_path, script):
    binary = tmp_path / "fake-exec"
    binary.write_text(f"#!{sys.executable}\nimport json, sys\nfrom pathlib import Path\n{script}\n", encoding="utf-8")
    binary.chmod(0o755)
    return str(binary)


def test_codex_adapter_falls_back_to_codex_exec(tmp_path, monkeypatch):
    binary = _exec_fixture(tmp_path, """
Path("args.json").write_text(json.dumps(sys.argv), encoding="utf-8")
assert sys.stdin.read() == "Check repo"
Path(sys.argv[sys.argv.index("-o") + 1]).write_text("Fallback Codex reply", encoding="utf-8")
""")
    adapter = CodexAdapter(codex_bin=binary, prefer_app_server=True)
    monkeypatch.setattr(adapter._client, "run_turn", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("daemon down")))

    res = adapter.run_turn("Check repo", sandbox="danger-full-access", workspace_path=str(tmp_path), effort="high", access_mode="full-access")
    assert res["transport"] == "codex_exec"
    assert res["response"] == "Fallback Codex reply"
    cmd = json.loads((tmp_path / "args.json").read_text(encoding="utf-8"))
    assert "danger-full-access" in cmd
    assert 'model_reasoning_effort="high"' in cmd


def test_codex_partial_text_does_not_mask_failed_or_interrupted_turn_or_exec_error(tmp_path):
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
    binary = _exec_fixture(tmp_path, """
sys.stdin.read()
print("PARTIAL_EXEC_TEXT")
print("exec failed hard", file=sys.stderr)
sys.exit(2)
""")
    with pytest.raises(RuntimeError) as exc_exec:
        run_codex_exec_fallback("hi", sandbox="danger-full-access", codex_bin=binary)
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
            client_fail._handle_notification("turn/started", {"threadId": tid, "turn": {"id": "cmp_t1"}})
            threading.Timer(
                0.05,
                lambda: client_fail._handle_notification("turn/completed", {"threadId": tid, "turn": {"id": "cmp_t1", "status": "failed", "error": {"message": "compact failed"}, "items": []}}),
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
                client_ok._handle_notification("item/completed", {"threadId": "thr_FOREIGN", "turnId": "cmp_foreign", "item": {"type": "contextCompaction", "id": "ic_f"}})
                client_ok._handle_notification("turn/completed", {"threadId": "thr_FOREIGN", "turn": {"id": "cmp_foreign", "status": "completed", "items": []}})
                client_ok._handle_notification("turn/started", {"threadId": tid, "turn": {"id": "cmp_t2"}})
                # Real thread compaction item (including duplicate) followed by turn/completed
                events_order.append("evt:contextCompaction")
                for _ in range(2):
                    client_ok._handle_notification("item/completed", {"threadId": tid, "turnId": "cmp_t2", "item": {"type": "contextCompaction", "id": "ic_1"}})
                events_order.append("evt:compact_turn_completed")
                client_ok._handle_notification("turn/completed", {"threadId": tid, "turn": {"id": "cmp_t2", "status": "completed", "items": []}})

            threading.Timer(0.05, _emit).start()
            return {}
        if method == "turn/start":
            tid = params["threadId"]
            threading.Timer(
                0.02,
                lambda: (
                    client_ok._handle_notification("item/agentMessage/delta", {"threadId": tid, "turnId": "focus_t1", "itemId": "m1", "delta": "Focus summary"}),
                    client_ok._handle_notification("turn/completed", {"threadId": tid, "turn": {"id": "focus_t1", "status": "completed", "items": []}}),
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
    monkeypatch.setattr("concile.codex_adapter._run_exec_process",
                        lambda *a, **k: pytest.fail("codex exec forbidden for native /goal or post-mutating-send"))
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
                mt_client._handle_notification("turn/completed", {"threadId": "thr_FOREIGN", "turn": {"id": "tf", "status": "completed", "items": []}})
                # Turn 1 completes while goal stays active
                mt_client._handle_notification("item/agentMessage/delta", {"threadId": tid, "turnId": "t1", "itemId": "m1", "delta": "Step 1 done."})
                mt_client._handle_notification("thread/tokenUsage/updated", {"threadId": tid, "tokenUsage": {"total": {"totalTokens": 1200}}})
                mt_client._handle_notification("thread/goal/updated", {"threadId": tid, "turnId": "t1", "goal": {"threadId": tid, "objective": "Multi-turn goal", "status": "active", "tokensUsed": 1200, "timeUsedSeconds": 3, "createdAt": 1, "updatedAt": 2}})
                mt_client._handle_notification("turn/completed", {"threadId": tid, "turn": {"id": "t1", "status": "completed", "items": []}})
                # Turn 2 starts and completes the goal
                mt_client._handle_notification("turn/started", {"threadId": tid, "turn": {"id": "t2"}})
                mt_client._handle_notification("turn/plan/updated", {"threadId": tid, "turnId": "t2", "plan": [{"step": "Verify", "status": "completed"}]})
                mt_client._handle_notification("turn/diff/updated", {"threadId": tid, "turnId": "t2", "diff": "+ok"})
                mt_client._handle_notification("item/agentMessage/delta", {"threadId": tid, "turnId": "t2", "itemId": "m2", "delta": "Step 2 verified."})
                mt_client._handle_notification("thread/goal/updated", {"threadId": tid, "turnId": "t2", "goal": {"threadId": tid, "objective": "Multi-turn goal", "status": "complete", "tokensUsed": 2500, "timeUsedSeconds": 6, "createdAt": 1, "updatedAt": 3}})
                mt_client._handle_notification("turn/completed", {"threadId": tid, "turn": {"id": "t2", "status": "completed", "items": []}})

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
            client._handle_notification(method_name, {"threadId": "thread", **fields})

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
            client._handle_notification("turn/started", {"threadId": "thread", "turn": {"id": "active"}})
            if not stopped_before_registration:
                assert adapter.cancel("room:codex")
            return {}
        assert method == "turn/interrupt"
        assert params == {"threadId": "thread", "turnId": "active"}
        client._handle_notification("turn/completed", {"threadId": "thread", "turn": {"id": "active", "status": "interrupted"}})
        return {}

    monkeypatch.setattr(client, "_request", request)
    for stopped_before_registration in (False, True):
        calls.clear()
        with pytest.raises(TurnCancelledError):
            adapter.run_turn("focus", room_id="room", seat_handle="codex", run_id="run", thread_id="thread",
                             access_mode="full-access", slash_command={"name": "compact", "arg": "focus"},
                             cancellation_requested=lambda: stopped_before_registration)
        assert calls == ["thread/resume", "thread/compact/start", "turn/interrupt"]


def test_foreign_server_requests_never_attach_to_single_active_turn():
    import pytest
    from concile.codex_adapter import _TurnTracker
    from concile.providers.acp.adapter import AcpClient
    from concile.providers.transport import Inbound, RpcHandlerError, ServerRequest

    client = CodexAppServerClient(codex_bin="/bin/true")
    tracker = _TurnTracker("thread", None, None, None, on_server_request=lambda _: {"decision": "approve"})
    tracker.turn_id = "turn"
    client._turns_by_thread["thread"] = tracker
    client._turns_by_id["turn"] = tracker
    for thread, turn in (("foreign", "turn"), ("thread", "foreign"), ("foreign", "")):
        inbound = Inbound("request", id=1, method="item/commandExecution/requestApproval",
                          params={"threadId": thread, "turnId": turn})
        with pytest.raises(RpcHandlerError) as refused:
            client._on_server_request(ServerRequest(None, inbound, thread))  # type: ignore[arg-type]
        assert refused.value.code == -32000
    assert client._open_requests == {}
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
        client._handle_notification("item/completed", {
            "threadId": "thread", "turnId": turn, "item": {
                "type": "commandExecution", "status": "failed", "command": "pytest",
                "cwd": "/workspace", "exitCode": code}})
    assert events == [("commandExecution/completed", {"command": "pytest", "cwd": "/workspace", "exit_code": 2})]


@pytest.mark.parametrize("reply", ["result", "", "  \n"])
def test_supervised_exec_requires_fresh_binding_committed_send_and_reply(tmp_path, monkeypatch, reply):
    from concile.event_log import EventLog
    from concile.orchestrator import ConcileOrchestrator

    binary = _exec_fixture(tmp_path, """
import sqlite3
root = Path(__file__).parent
assert sys.argv[1:3] == ["exec", "resume"] and "thread_fixture" in sys.argv
assert "next" in sys.stdin.read()
with (root / "launches").open("a") as out:
    out.write("x")
# The real child must see the committed journal entry and the session lease before the ACK.
with sqlite3.connect(str(root / "state.db")) as conn:
    state = json.loads(conn.execute("SELECT seat_states_json FROM runs WHERE status='running'").fetchone()[0])
    assert state["codex"]["provider_send"] == {"method": "codex/exec", "thread_id": "thread_fixture"}
    assert conn.execute("SELECT count(*) FROM seat_leases WHERE external_thread_id=? AND owner_id<>''",
                        ("thread_fixture",)).fetchone()[0] >= 1
(root / "verified").touch()
Path(sys.argv[sys.argv.index("-o") + 1]).write_text(%r, encoding="utf-8")
""" % reply)
    log = EventLog(db_path=tmp_path / "state.db")
    adapter = CodexAdapter(codex_bin=binary)
    orch = ConcileOrchestrator(event_log=log, codex=adapter)
    room = log.create_room(title="Fallback", workspace_path=str(tmp_path), seat_configs=[
        {"handle": "codex", "provider": "codex", "access_mode": "full-access", "enabled": True}])
    rid = room["room_id"]
    monkeypatch.setattr(adapter._client, "run_turn", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("stdio unavailable")))
    launches = tmp_path / "launches"
    try:
        fresh = orch.send_message(SendRequest(room_id=rid, prompt="@codex first", wait_seconds=3))
        assert log.get_run(fresh["run_id"])["status"] == "error"
        assert not launches.exists()

        def after_start(prompt, **kw):
            # A new thread bound during this attempt has no previous turn to contend with.
            assert not kw["thread_id"]
            kw["on_session_bound"]("thread_fixture", "codex_app_server_stdio")
            raise RuntimeError("stdio unavailable")

        monkeypatch.setattr(adapter._client, "run_turn", after_start)
        result = orch.send_message(SendRequest(room_id=rid, prompt="@codex next", wait_seconds=3))
        run = log.get_run(result["run_id"])
        assert launches.read_text() == "x"
        assert (tmp_path / "verified").exists()
        session = log.get_seat_session(rid, "codex")
        if reply.strip():
            assert run["status"] == "completed"
            assert session["last_projected_seq"] > 0
        else:
            assert run["status"] == "error"
            assert run["seat_states"]["codex"]["outcome_unknown"] is True
            assert session["last_projected_seq"] == 0 and not session["delivered_seqs"]
    finally:
        orch.close()
        log.close()


def test_empty_exec_success_does_not_confirm_delivery(tmp_path):
    from concile.redaction import TurnExecutionError

    binary = _exec_fixture(tmp_path, "sys.stdin.read()\nprint('  ')")
    driver = CodexAdapter(codex_bin=binary, prefer_app_server=False)
    delivered = []
    with pytest.raises(TurnExecutionError) as exc:
        driver.run_turn("work", access_mode="full-access", timeout=5, on_context_delivered=lambda: delivered.append(True))
    assert exc.value.outcome_unknown and exc.value.exit_code == 0
    assert not delivered


def test_watchdog_targets_the_current_child_even_when_root_ack_arrives_late(monkeypatch):
    import pytest
    from concile.redaction import TurnTimeoutError

    client = CodexAppServerClient(codex_bin="/bin/true")
    monkeypatch.setattr(client, "connect", lambda: "fixture")
    interrupts, starts = [], []

    def incoming(method, **turn):
        client._handle_notification(method, {"threadId": "thread", "turn": turn})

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
                client._handle_notification(method, {"threadId":"thread", **payload})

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
        log.coalescer.update_seat(run["run_id"], "codex", {"status": "streaming", "partial_text": "working..."})
        log.coalescer.update_seat(run["run_id"], "codex", {"status": "interrupted", "error": "Codex exceeded total limit", "partial_text": "working..."})
        # Late streaming delta MUST NOT regress terminal status back to `streaming`!
        log.coalescer.update_seat(run["run_id"], "codex", {"status": "streaming", "partial_text": "late delta"})
        snap_run = log.get_run(run["run_id"])
        assert snap_run["seat_states"]["codex"]["status"] == "interrupted"
        assert snap_run["seat_states"]["codex"]["partial_text"] == "working..."

        # Even if a row in SQLite has corrupt `streaming` status alongside an error, finish_run normalizes checkpoint!
        run2 = log.create_run(room_id=rid, round_id="rnd_m2", mode="chat", prompt_preview="p2", seat_configs=room["seat_configs"])
        log.coalescer.update_seat(run2["run_id"], "codex", {"status": "streaming", "partial_text": "half done", "error": "Timeout 1800s"})
        finished = log.finish_run(run2["run_id"], status="partial_error")
        assert finished["seat_states"]["codex"]["status"] == "error"
        notes = [e for e in log.list_events(rid) if e["kind"] == "system_note" and e["metadata"].get("run_id") == run2["run_id"]]
        assert len(notes) == 1
        assert notes[0]["metadata"]["terminal_status"] == "error"

        # 2. Orchestrator default & env-configurable turn timeouts pass `timeout=3600`, `idle_timeout=0`, `max_timeout=0` (fully unlimited by default)
        captured = []

        class _SpyProgressCodex:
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
            res_def = orch.send_message(SendRequest(room_id=rid, prompt="@codex deep research", wait_seconds=5))
            assert res_def["run"]["status"] == "completed"
            assert captured[-1]["timeout"] == 3600
            assert captured[-1]["idle_timeout"] == 0
            assert captured[-1]["max_timeout"] == 0

            # Optional positive env caps still impose finite idle & total ceilings
            monkeypatch.setenv("CONCILE_TURN_MAX_TIMEOUT", "7200")
            monkeypatch.setenv("CONCILE_IDLE_TIMEOUT", "900")
            res_cap = orch.send_message(SendRequest(room_id=rid, prompt="@codex capped run", wait_seconds=5))
            assert res_cap["run"]["status"] == "completed"
            assert captured[-1]["idle_timeout"] == 900
            assert captured[-1]["max_timeout"] == 7200
            monkeypatch.delenv("CONCILE_TURN_MAX_TIMEOUT", raising=False)
            monkeypatch.delenv("CONCILE_IDLE_TIMEOUT", raising=False)

            # Explicit short timeout MUST NOT silently auto-extend!
            res_exp = orch.send_message(SendRequest(room_id=rid, prompt="@codex quick check", timeout=45, wait_seconds=5))
            assert res_exp["run"]["status"] == "completed"
            assert captured[-1]["timeout"] == 45
            assert captured[-1]["idle_timeout"] == 45
            assert "max_timeout" not in captured[-1]
        finally:
            orch.close()
    finally:
        log.close()


@pytest.mark.parametrize("variant", ["review", "review_draft", "review_terminal", "review_missing", "review_conflict", "foreign",
                                      "completed", "terminal", "overflow", "goal"])
def test_codex_uses_correlated_final_answer(variant):
    from concile.autopilot import parse_seat_signal
    from concile.redaction import TurnExecutionError

    client = CodexAppServerClient(codex_bin="/bin/false")
    client.connect = lambda: "fixture"

    def request(method, params, timeout):
        if method == "thread/start":
            return {"thread": {"id": "th"}}
        if method in ("review/start", "turn/start"):
            return {"turn": {"id": "t"}}
        raise AssertionError(method)

    client._request = request

    def finish(thread, turn):
        if turn == "child":
            return

        def note(method, **kw):
            client._handle_notification(method, {"threadId": thread, "turnId": turn, **kw})

        final = {"type": "agentMessage", "id": "answer", "text": "FINAL"}
        review = {"type": "exitedReviewMode", "id": "review", "review": "FINAL"}
        items = []
        if variant == "foreign":
            note("item/agentMessage/delta", turnId="old", itemId="x", delta="STALE")
            note("item/completed", turnId="old", item=final)
            note("item/agentMessage/delta", itemId="answer", delta="FINAL")
        elif variant == "overflow":
            note("item/agentMessage/delta", itemId="answer",
                 delta="[CONCILE_STATUS status=done]" + "z" * 121000 + "\n[CONCILE_STATUS status=need_human]")
        else:
            if variant != "review":
                note("item/agentMessage/delta", itemId="draft", delta="DRAFT")
            if variant == "review_conflict":
                note("item/completed", item=dict(review, review="CONFLICT"))
                items = [review]
            if variant in ("review", "review_draft"):
                note("item/completed", item=review)
            if variant in ("completed", "goal"):
                note("item/completed", item=final)
            if variant in ("terminal", "review_terminal"):
                items = [review if variant == "review_terminal" else final]
        note("turn/completed", turn={"id": turn, "status": "completed", "items": items})
        if variant == "goal":
            note("turn/started", turnId="child", turn={"id": "child"})
            note("item/agentMessage/delta", turnId="child", itemId="c", delta="CHILD")
            note("item/completed", item=final)  # stale parent
            note("thread/goal/updated", turnId="child", goal={"threadId": thread, "status": "complete"})
            note("turn/completed", turnId="child", turn={"id": "child", "status": "completed"})

    def run():
        return client.run_turn("test", sandbox="danger-full-access", timeout=3, goal_mode=variant == "goal",
                               slash_command={"name": "review"} if variant.startswith("review") else None,
                               on_turn_started=finish)

    if variant in ("review_missing", "review_conflict"):
        with pytest.raises(TurnExecutionError) as exc:
            run()
        assert exc.value.outcome_unknown and exc.value.pause_autopilot
        assert exc.value.partial_text == ("DRAFT" if variant == "review_missing" else "FINAL")
        return
    out = run()
    if variant == "overflow":
        assert "z" * 121000 in out["response"]
        signal = parse_seat_signal(out["response"], handle="a", enabled_handles=["a"], mode="chat")
        assert signal["explicit"] and signal["status"] == "need_human"
    else:
        assert out["response"] == ("FINAL\n\nCHILD" if variant == "goal" else "FINAL")
