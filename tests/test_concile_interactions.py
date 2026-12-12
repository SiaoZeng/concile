"""Comprehensive tests for Slice C.1: Bidirectional Approvals, User Input, Policy Drift & Rollback (P1-C1, D3)."""

from __future__ import annotations

import json
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import concile_server
from concile.dispatch_models import SendRequest
from concile.claude_adapter import ClaudeCodeAdapter
from concile.codex_adapter import CodexAdapter
from concile.event_log import EventLog
from concile.execution_ledger import (
    ExecutionLedger,
    InteractionExpiredError,
    StaleInteractionError,
)
from concile.orchestrator import ConcileOrchestrator


# --------------------------------------------------------------------------- Helpers


def _rpc_tool(srv: concile_server.ConcileServer, name: str, arguments: Dict[str, Any], *, req_id: int = 1) -> Dict[str, Any]:
    resp = srv.handle_rpc(
        {
            "jsonrpc": "2.0",
            "id": req_id,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        }
    )
    assert resp is not None and "result" in resp, f"Unexpected RPC response: {resp}"
    return resp["result"]


def _make_single_seat_room(
    log: EventLog,
    workspace: Path,
    *,
    seat: str,
    access_mode: str = "workspace-edit",
    title: str = "Interaction Room",
) -> Dict[str, Any]:
    room = log.ensure_room(title=title, workspace_path=str(workspace))
    seats = []
    for cfg in room["seat_configs"]:
        c = dict(cfg)
        c["enabled"] = c["handle"] == seat
        if c["handle"] == seat:
            c["access_mode"] = access_mode
        seats.append(c)
    return log.ensure_room(room_id=room["room_id"], seat_configs=seats, default_access_mode="read-only")


def _wait_until(predicate: Callable[[], Any], *, timeout: float = 6.0, interval: float = 0.03, desc: str = "condition") -> Any:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        val = predicate()
        if val:
            return val
        time.sleep(interval)
    raise AssertionError(f"Timed out after {timeout}s waiting for {desc}")


def _wait_run_done(log: EventLog, run_id: str, *, timeout: float = 8.0) -> Dict[str, Any]:
    def _done() -> Optional[Dict[str, Any]]:
        run = log.get_run(run_id)
        if run and run["status"] != "running":
            return run
        return None

    return _wait_until(_done, timeout=timeout, desc=f"run {run_id} completion")


def _write_exec_script(path: Path, body: str) -> Path:
    path.write_text(f"#!{sys.executable}\n{body.lstrip()}", encoding="utf-8")
    path.chmod(0o755)
    return path


def _make_fake_codex_bidir_script(tmp_path: Path, *, mode: str = "full_flow") -> Path:
    """Fake `codex app-server` JSON-RPC 2.0 script exercising bidirectional `ServerRequest` flows."""
    script = f"""
import json, sys

MODE = {mode!r}
state = {{"approval_policy": "", "sandbox": ""}}
trace_path = {str(tmp_path / 'interview_rpc.jsonl')!r}

def emit(obj):
    sys.stdout.write(json.dumps(obj) + "\\n")
    sys.stdout.flush()

def wait_for_response(expected_id):
    for raw in sys.stdin:
        line = raw.strip()
        if not line:
            continue
        msg = json.loads(line)
        if MODE.startswith("interview") and msg.get("method") == "thread/settings/update":
            state["collaboration"] = msg["params"]["collaborationMode"]
            with open(trace_path, "a") as trace:
                trace.write(json.dumps([msg["method"], msg["params"]]) + "\\n")
            emit({{"id": msg["id"], "result": {{}}}})
            continue
        if msg.get("id") == expected_id and "method" not in msg:
            return msg
    return {{"error": {{"message": "eof"}}}}

for raw in sys.stdin:
    line = raw.strip()
    if not line:
        continue
    msg = json.loads(line)
    method = msg.get("method")
    mid = msg.get("id")
    params = msg.get("params") or {{}}
    if mid is None:
        continue
    if MODE.startswith("interview"):
        with open(trace_path, "a") as trace:
            trace.write(json.dumps([method, params]) + "\\n")

    if method == "initialize":
        state["experimental"] = (params.get("capabilities") or {{}}).get("experimentalApi")
        emit({{"id": mid, "result": {{"userAgent": "fake-codex-c1"}}}})
    elif method == "collaborationMode/list":
        modes = ["default"] if MODE == "interview_unsupported" or not state["experimental"] else ["default", "plan"]
        emit({{"id": mid, "result": {{"data": [{{"name": m.title(), "mode": m}} for m in modes]}}}})
    elif method == "thread/settings/update":
        state["collaboration"] = params["collaborationMode"]
        emit({{"id": mid, "result": {{}}}})
    elif method == "thread/start":
        state["approval_policy"] = params.get("approvalPolicy", "")
        state["sandbox"] = params.get("sandbox", "")
        emit({{"id": mid, "result": {{"thread": {{"id": "thr_c1_1"}}, "model": params.get("model") or "gpt-6.2-sol"}}}})
    elif method == "thread/resume":
        state["approval_policy"] = params.get("approvalPolicy", "")
        state["sandbox"] = params.get("sandbox", "")
        emit({{"id": mid, "result": {{"thread": {{"id": params.get("threadId", "thr_c1_1"), "status": {{"type": "idle"}}, "turns": []}}, "model": params.get("model") or "gpt-6.2-sol",
              "collaborationMode": None if MODE == "interview_no_prior" else state.get("collaboration", {{"mode": "default", "settings": {{"model": "gpt-6.2-sol",
                                                         "reasoning_effort": "medium", "developer_instructions": "Existing settings"}}}})}}}})
    elif method == "turn/start":
        tid = params.get("threadId", "thr_c1_1")
        turn_id = "turn_c1_1"
        emit({{"id": mid, "result": {{"turn": {{"id": turn_id}}}}}})

        if MODE.startswith("interview"):
            if params.get("collaborationMode"):
                state["collaboration"] = params["collaborationMode"]
            summary = {{"mode": state["collaboration"]["mode"]}}
            if state["collaboration"]["mode"] == "plan" and MODE != "interview_silent":
                qs = [{{"id": q, "header": q.title(), "question": "Which " + q + "?", "isOther": False,
                       "isSecret": False, "options": [{{"label": v, "description": v}} for v in options]}}
                      for q, options in (("env", ["stage", "prod"]), ("region", ["north", "south"]))]
                emit({{"id": "interview_1", "method": "item/tool/requestUserInput",
                      "params": {{"threadId": tid, "turnId": turn_id, "itemId": "questions", "questions": qs}}}})
                summary["input"] = wait_for_response("interview_1").get("result")
        elif MODE == "full_flow":
            # 1) Command execution approval request
            emit({{
                "id": "srv_app_1",
                "method": "item/commandExecution/requestApproval",
                "params": {{
                    "threadId": tid,
                    "turnId": turn_id,
                    "itemId": "cmd_1",
                    "command": "pytest -q tests/test_concile_interactions.py",
                    "reason": "Verify interaction suite",
                }},
            }})
            app_resp = wait_for_response("srv_app_1")

            # 2) Structured user input request
            emit({{
                "id": "srv_in_2",
                "method": "item/tool/requestUserInput",
                "params": {{
                    "threadId": tid,
                    "turnId": turn_id,
                    "questions": [{{"id": "target_env", "question": "Which environment?"}}],
                }},
            }})
            in_resp = wait_for_response("srv_in_2")

            # 3) MCP server elicitation request
            emit({{
                "id": "srv_elicit_3",
                "method": "mcpServer/elicitation/request",
                "params": {{
                    "threadId": tid,
                    "turnId": turn_id,
                    "mode": "form",
                    "message": "Provide release tag",
                    "requestedSchema": {{"type":"object","properties":{{"release_tag":{{"type":"string"}}}},"required":["release_tag"]}},
                }},
            }})
            elicit_resp = wait_for_response("srv_elicit_3")

            summary = {{
                "approvalPolicy": state["approval_policy"],
                "sandbox": state["sandbox"],
                "approval": app_resp.get("result"),
                "user_input": in_resp.get("result"),
                "elicitation": elicit_resp.get("result"),
            }}
        else:
            # Single approval request (used for timeout, policy drift, rollback)
            emit({{
                "id": "srv_single_app",
                "method": "item/commandExecution/requestApproval",
                "params": {{
                    "threadId": tid,
                    "turnId": turn_id,
                    "itemId": "cmd_single",
                    "command": "rm -rf build/",
                    "reason": "Clean build artifacts",
                }},
            }})
            app_resp = wait_for_response("srv_single_app")
            summary = {{
                "approvalPolicy": state["approval_policy"],
                "sandbox": state["sandbox"],
                "approval": app_resp.get("result"),
                "error": app_resp.get("error"),
            }}

        emit({{
            "method": "item/agentMessage/delta",
            "params": {{
                "threadId": tid,
                "turnId": turn_id,
                "itemId": "msg_1",
                "delta": json.dumps(summary, sort_keys=True),
            }},
        }})
        emit({{
            "method": "turn/completed",
            "params": {{"threadId": tid, "turn": {{"id": turn_id, "status": "completed", "items": [], "error": None}}}},
        }})
"""
    return _write_exec_script(tmp_path / f"fake_codex_{mode}", script)


def _make_fake_claude_bidir_script(tmp_path: Path, *, spawn_marker: Optional[Path] = None) -> Path:
    """Fake `claude` CLI script verifying bidirectional `--permission-prompts stdio` protocol."""
    marker_code = (
        f"Path({str(spawn_marker)!r}).write_text('spawned', encoding='utf-8')\n"
        if spawn_marker is not None
        else ""
    )
    script = f"""
import json, sys
from pathlib import Path

{marker_code}
args = sys.argv[1:]

def _has_pair(flag, value):
    for idx in range(len(args) - 1):
        if args[idx] == flag and args[idx + 1] == value:
            return True
    return False

required = [
    ("--input-format", "stream-json"),
    ("--permission-mode", "default"),
    ("--permission-prompts", "host"),
]
missing = [f"{{k}} {{v}}" for k, v in required if not _has_pair(k, v)]
if missing:
    sys.stderr.write("Missing required bidirectional flags: " + ", ".join(missing) + "\\n")
    sys.exit(2)

raw_user = sys.stdin.readline()
if not raw_user:
    sys.stderr.write("Expected initial stream-json user frame on stdin\\n")
    sys.exit(3)
user_frame = json.loads(raw_user)
if user_frame.get("type") != "user" or not isinstance(user_frame.get("message"), dict):
    sys.stderr.write(f"Malformed user frame: {{user_frame!r}}\\n")
    sys.exit(4)

print(json.dumps({{
    "type": "system",
    "subtype": "init",
    "session_id": "cl_bidir_sess_1",
    "model": "claude-opus-4-6",
}}), flush=True)

print(json.dumps({{
    "type": "control_request",
    "request_id": "cl_perm_1",
    "request": {{
        "subtype": "can_use_tool",
        "tool_name": "Edit",
        "input": {{"file_path": "app.py"}},
    }},
}}), flush=True)

raw_ctrl = sys.stdin.readline()
if not raw_ctrl:
    sys.stderr.write("EOF waiting for control_response\\n")
    sys.exit(5)
ctrl = json.loads(raw_ctrl)
resp_outer = ctrl.get("response") or {{}}
resp_inner = resp_outer.get("response") or {{}}

payload = {{
    "argv": args,
    "user_frame_type": user_frame.get("type"),
    "user_role": user_frame.get("message", {{}}).get("role"),
    "ctrl_type": ctrl.get("type"),
    "request_id": resp_outer.get("request_id"),
    "subtype": resp_outer.get("subtype"),
    "behavior": resp_inner.get("behavior"),
    "updatedInput": resp_inner.get("updatedInput"),
    "message": resp_inner.get("message"),
}}
print(json.dumps({{
    "type": "result",
    "session_id": "cl_bidir_sess_1",
    "is_error": False,
    "result": json.dumps(payload, sort_keys=True),
}}), flush=True)
"""
    return _write_exec_script(tmp_path / "fake_claude_bidir", script)


# --------------------------------------------------------------------------- 1. Single-use, wrong, foreign, expired


@pytest.mark.parametrize(("kind", "decision", "allowed", "expected"), [
    ("approval", " Allow ", ["approve", "deny"], "approve"),
    ("approval", "reject", ["approve", "deny"], "deny"),
    ("user_input", "approve", ["submit", "deny"], "submit"),
    ("user_input", "deny", ["submit", "decline"], "decline"),
    ("user_input", "decline", ["submit", "deny"], "deny"),
])
def test_provider_decision_wakes_waiter_only_after_bound_resolution(tmp_path, kind, decision, allowed, expected):
    log = EventLog(tmp_path / "interactions.db")
    orch = ConcileOrchestrator(event_log=log, interactive_approvals_enabled=True)
    try:
        rid = log.create_room(title="Approval", workspace_path=str(tmp_path))["room_id"]
        inter = orch.ledger.create_interaction(
            room_id=rid, seat_handle="codex", kind=kind, payload={}, provider_request_id="bound",
            scope={"policy_hash": orch.scopes.compute_seat_policy_hash(rid, "codex"), "allowed_decisions": allowed},
        )
        iid = inter["interaction_id"]
        wake, box = threading.Event(), {}
        orch.interactions._waiters[iid] = (wake, box)
        with pytest.raises(StaleInteractionError):
            orch.resolve_interaction(rid, iid, decision=decision, expected_provider_request_id="stale")
        assert not wake.is_set() and not box
        assert orch.ledger.get_interaction(iid)["status"] == "pending"

        result = orch.resolve_interaction(rid, iid, decision=decision, expected_provider_request_id="bound")
        assert wake.is_set() and box["response"] == result["interaction"]["response"]
        assert box["response"]["decision"] == result["event"]["metadata"]["decision"] == expected
    finally:
        orch.close()
        log.close()


@pytest.mark.parametrize("decision", ["resume_from_checkpoint", "discard_goal"])
def test_recovery_rolls_back_confirmation_and_goal_together(tmp_path, monkeypatch, decision):
    """Even a failure after applying the recovery change must leave the confirmation usable."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    log = EventLog(tmp_path / "recovery.db")
    orch = ConcileOrchestrator(event_log=log)
    try:
        ledger = orch.ledger
        rid = log.create_room(title="Recovery", workspace_path=str(workspace))["room_id"]
        goal = ledger.create_goal(room_id=rid, seat_handle="codex", provider="codex", objective="Review",
                                  status="needs_reconcile")
        gid = goal["goal_id"]
        inter = ledger.create_interaction(
            room_id=rid, seat_handle="codex", kind="reconcile_confirm", goal_id=gid, payload={},
            scope={"goal_revision": goal["revision"], "allowed_decisions": [decision]},
        )
        iid = inter["interaction_id"]
        before = log.list_events(rid)
        apply = ledger.apply_recovery_decision

        def fail_after_update(conn, **kwargs):
            apply(conn, **kwargs)
            raise RuntimeError("injected rollback")

        with monkeypatch.context() as patch:
            patch.setattr(ledger, "apply_recovery_decision", fail_after_update)
            with pytest.raises(RuntimeError, match="injected rollback"):
                orch.resolve_interaction(rid, iid, decision=decision)
        assert ledger.get_interaction(iid)["status"] == "pending"
        assert ledger.get_goal(gid) == goal
        assert log.list_events(rid) == before

        result = orch.resolve_interaction(rid, iid, decision=decision)
        assert result["interaction"]["status"] == "resolved"
        assert result["goal"]["status"] == ("paused" if decision == "resume_from_checkpoint" else "cancelled")
    finally:
        orch.close()
        log.close()


def test_interaction_single_use_wrong_decision_foreign_scope_and_expiry(tmp_path):
    """P1-C1: Reject double-resolve, out-of-scope decisions, foreign room/seat, and expired interactions."""
    log = EventLog(db_path=tmp_path / "concile.db")
    ledger = ExecutionLedger(log)
    orch = ConcileOrchestrator(event_log=log, ledger=ledger, interactive_approvals_enabled=True)
    srv = concile_server.ConcileServer(orch)

    try:
        room_a = log.create_room(title="Room A", workspace_path=str(tmp_path))
        room_b = log.create_room(title="Room B", workspace_path=str(tmp_path))
        rid_a = room_a["room_id"]
        rid_b = room_b["room_id"]
        pol_hash = orch.scopes.compute_seat_policy_hash(rid_a, "codex")

        inter = ledger.create_interaction(
            room_id=rid_a,
            seat_handle="codex",
            kind="approval",
            payload={"command": "pytest -q"},
            scope={
                "seat_handle": "codex",
                "provider": "codex",
                "policy_hash": pol_hash,
                "allowed_decisions": ["approve", "deny"],
            },
            provider_request_id="req_single_1",
            ttl_seconds=60.0,
        )
        iid = inter["interaction_id"]
        orch.interactions._waiters[iid] = (threading.Event(), {})

        # 1a. Foreign room_id rejected at ledger, orchestrator, and server layers
        with pytest.raises(PermissionError):
            ledger.resolve_interaction(iid, room_id=rid_b, response={"decision": "approve"})
        with pytest.raises(PermissionError):
            orch.resolve_interaction(rid_b, iid, decision="approve")
        foreign_room_res = _rpc_tool(
            srv,
            "concile_app_dispatch",
            {"action": "resolve_interaction", "room_id": rid_b, "interaction_id": iid, "decision": "approve"},
        )
        assert foreign_room_res["isError"] is True
        assert ledger.get_interaction(iid)["status"] == "pending"

        # 1b. Foreign seat_handle rejected at ledger, orchestrator, and server layers
        with pytest.raises(PermissionError):
            ledger.resolve_interaction(iid, room_id=rid_a, response={"decision": "approve"}, expected_seat_handle="claude")
        with pytest.raises(PermissionError):
            orch.resolve_interaction(rid_a, iid, decision="approve", seat_handle="claude")
        foreign_seat_res = _rpc_tool(
            srv,
            "concile_app_dispatch",
            {
                "action": "resolve_interaction",
                "room_id": rid_a,
                "interaction_id": iid,
                "seat_handle": "claude",
                "decision": "approve",
            },
        )
        assert foreign_seat_res["isError"] is True
        assert ledger.get_interaction(iid)["status"] == "pending"

        # 1c. Escalated / wrong decision outside scope["allowed_decisions"] rejected
        for bad_dec in ("full-access", "accept_for_session", "cancel"):
            with pytest.raises(ValueError):
                ledger.resolve_interaction(iid, room_id=rid_a, response={"decision": bad_dec})
            with pytest.raises(ValueError):
                orch.resolve_interaction(rid_a, iid, decision=bad_dec)
        bad_srv_res = _rpc_tool(
            srv,
            "concile_app_dispatch",
            {"action": "resolve_interaction", "room_id": rid_a, "interaction_id": iid, "decision": "full-access"},
        )
        assert bad_srv_res["isError"] is True

        # 1d. Mismatched provider_request_id rejected as stale
        with pytest.raises(StaleInteractionError):
            orch.resolve_interaction(rid_a, iid, decision="approve", expected_provider_request_id="req_other_999")
        assert ledger.get_interaction(iid)["status"] == "pending"

        # 1e. First valid resolution succeeds (single-use)
        first_res = _rpc_tool(
            srv,
            "concile_app_dispatch",
            {
                "action": "resolve_interaction",
                "room_id": rid_a,
                "interaction_id": iid,
                "seat_handle": "codex",
                "decision": "approve",
                "expected_provider_request_id": "req_single_1",
            },
        )
        assert first_res["isError"] is False
        assert first_res["structuredContent"]["interaction"]["status"] == "resolved"
        assert first_res["structuredContent"]["interaction"]["response"]["decision"] == "approve"

        # 1f. Second resolution of the same interaction_id is rejected everywhere
        with pytest.raises(ValueError, match="already"):
            ledger.resolve_interaction(iid, room_id=rid_a, response={"decision": "deny"})
        with pytest.raises(ValueError, match="already"):
            orch.resolve_interaction(rid_a, iid, decision="deny")
        dup_srv_res = _rpc_tool(
            srv,
            "concile_app_dispatch",
            {"action": "resolve_interaction", "room_id": rid_a, "interaction_id": iid, "decision": "deny"},
        )
        assert dup_srv_res["isError"] is True

        # 1g. Expired interactions fail-closed with InteractionExpiredError and transition to `expired`
        exp_ledger = ledger.create_interaction(
            room_id=rid_a,
            seat_handle="codex",
            kind="approval",
            payload={"command": "echo hi"},
            scope={"policy_hash": pol_hash, "allowed_decisions": ["approve", "deny"]},
            ttl_seconds=0.02,
        )
        exp_orch = ledger.create_interaction(
            room_id=rid_a,
            seat_handle="codex",
            kind="approval",
            payload={"command": "echo hi2"},
            scope={"policy_hash": pol_hash, "allowed_decisions": ["approve", "deny"]},
            ttl_seconds=0.02,
        )
        exp_srv = ledger.create_interaction(
            room_id=rid_a,
            seat_handle="codex",
            kind="approval",
            payload={"command": "echo hi3"},
            scope={"policy_hash": pol_hash, "allowed_decisions": ["approve", "deny"]},
            ttl_seconds=0.02,
        )
        for exp in (exp_orch, exp_srv):
            orch.interactions._waiters[exp["interaction_id"]] = (threading.Event(), {})
        time.sleep(0.06)

        with pytest.raises(InteractionExpiredError):
            ledger.resolve_interaction(exp_ledger["interaction_id"], room_id=rid_a, response={"decision": "approve"})
        row_l = ledger.get_interaction(exp_ledger["interaction_id"])
        assert row_l is not None and row_l["status"] == "expired" and row_l["resolved_at"] is not None

        with pytest.raises(InteractionExpiredError):
            orch.resolve_interaction(rid_a, exp_orch["interaction_id"], decision="approve")
        row_o = ledger.get_interaction(exp_orch["interaction_id"])
        assert row_o is not None and row_o["status"] == "expired" and row_o["resolved_at"] is not None

        exp_srv_res = _rpc_tool(
            srv,
            "concile_app_dispatch",
            {
                "action": "resolve_interaction",
                "room_id": rid_a,
                "interaction_id": exp_srv["interaction_id"],
                "decision": "approve",
            },
        )
        assert exp_srv_res["isError"] is True
        assert "expired" in exp_srv_res["structuredContent"]["error"].lower()
        row_s = ledger.get_interaction(exp_srv["interaction_id"])
        assert row_s is not None and row_s["status"] == "expired"

        assert ledger.list_pending_interactions(rid_a) == []
        terminal = ledger.list_pending_interactions(rid_a, include_terminal=True)
        statuses = {it["interaction_id"]: it["status"] for it in terminal}
        assert statuses[iid] == "resolved"
        assert statuses[exp_ledger["interaction_id"]] == "expired"
        assert statuses[exp_orch["interaction_id"]] == "expired"
        assert statuses[exp_srv["interaction_id"]] == "expired"
    finally:
        orch.close()
        log.close()


# --------------------------------------------------------------------------- 2. Live Codex ServerRequest bridge


def test_codex_live_server_request_approval_user_input_and_elicitation_via_server(tmp_path):
    """P1-C1: Live Codex ServerRequest bridge (approval + requestUserInput + elicitation) + UI reconnect."""
    ws = tmp_path / "ws"
    ws.mkdir()
    fake_codex_bin = _make_fake_codex_bidir_script(tmp_path, mode="full_flow")

    log = EventLog(db_path=tmp_path / "concile.db")
    codex = CodexAdapter(codex_bin=str(fake_codex_bin), prefer_app_server=True, approval_bridge_enabled=True)
    orch = ConcileOrchestrator(event_log=log, codex=codex, interactive_approvals_enabled=True)
    srv = concile_server.ConcileServer(orch)
    # Second server instance sharing the same orchestrator simulates a freshly reconnected UI client
    reconnected_srv = concile_server.ConcileServer(orch)

    try:
        room = _make_single_seat_room(log, ws, seat="codex", access_mode="full-access")
        rid = room["room_id"]

        dispatch_res = _rpc_tool(
            srv,
            "concile_app_dispatch",
            {"action": "send", "room_id": rid, "prompt": "@codex Run checks and deploy", "targets": ["codex"]},
        )
        assert dispatch_res["isError"] is False
        run_id = dispatch_res["structuredContent"]["run_id"]

        def _poll_pending(provider_req_id: str) -> Optional[Dict[str, Any]]:
            st = _rpc_tool(reconnected_srv, "concile_app_state", {"room_id": rid})
            assert st["isError"] is False
            for item in st["structuredContent"].get("pending_interactions") or []:
                if item.get("provider_request_id") == provider_req_id and item.get("status") == "pending":
                    return item
            return None

        # Step 1: UI reconnect sees open approval interaction -> resolve with approve
        app_inter = _wait_until(lambda: _poll_pending("srv_app_1"), desc="Codex command approval")
        assert app_inter["kind"] == "approval"
        assert app_inter["seat_handle"] == "codex"
        assert app_inter["payload"]["method"] == "item/commandExecution/requestApproval"
        assert app_inter["payload"]["params"]["command"] == "pytest -q tests/test_concile_interactions.py"
        assert app_inter["scope"]["allowed_decisions"] == ["approve", "deny", "cancel"]

        res1 = _rpc_tool(
            reconnected_srv,
            "concile_app_dispatch",
            {
                "action": "resolve_interaction",
                "room_id": rid,
                "interaction_id": app_inter["interaction_id"],
                "decision": "approve",
            },
        )
        assert res1["isError"] is False
        assert res1["structuredContent"]["interaction"]["status"] == "resolved"

        # Step 2: Turn progresses to `item/tool/requestUserInput` -> resolve with structured answers
        in_inter = _wait_until(lambda: _poll_pending("srv_in_2"), desc="Codex requestUserInput")
        assert in_inter["kind"] == "user_input"
        assert in_inter["payload"]["method"] == "item/tool/requestUserInput"
        assert in_inter["scope"]["allowed_decisions"] == ["submit", "cancel"]

        res2 = _rpc_tool(
            reconnected_srv,
            "concile_app_dispatch",
            {
                "action": "resolve_interaction",
                "room_id": rid,
                "interaction_id": in_inter["interaction_id"],
                "decision": "submit",
                "answers": {"target_env": "staging"},
            },
        )
        assert res2["isError"] is False
        assert res2["structuredContent"]["interaction"]["status"] == "resolved"

        # Step 3: Turn progresses to `mcpServer/elicitation/request` -> resolve with structured answers
        elicit_inter = _wait_until(lambda: _poll_pending("srv_elicit_3"), desc="Codex elicitation")
        assert elicit_inter["kind"] == "user_input"
        assert elicit_inter["payload"]["method"] == "mcpServer/elicitation/request"

        res3 = _rpc_tool(
            reconnected_srv,
            "concile_app_dispatch",
            {
                "action": "resolve_interaction",
                "room_id": rid,
                "interaction_id": elicit_inter["interaction_id"],
                "decision": "submit",
                "answers": {"release_tag": "v2.4.0"},
            },
        )
        assert res3["isError"] is False

        # Wait for clean run completion and verify echoed decisions from fake Codex
        run = _wait_run_done(log, run_id)
        assert run["status"] == "completed", f"Unexpected run state: {run}"

        final_state = _rpc_tool(reconnected_srv, "concile_app_state", {"room_id": rid})["structuredContent"]
        assert final_state["pending_interactions"] == []
        codex_msgs = [e for e in final_state["events"] if e["author_seat"] == "codex" and e["kind"] == "proposal"]
        assert codex_msgs, f"Expected Codex message event, got events={final_state['events']}"
        echoed = json.loads(codex_msgs[-1]["content"])
        assert echoed["approvalPolicy"] == "on-request"
        assert echoed["sandbox"] == "danger-full-access"
        assert echoed["approval"] == {"decision": "accept"}
        assert echoed["user_input"] == {"answers": {"target_env": {"answers": ["staging"]}}}
        assert echoed["elicitation"] == {"action": "accept", "content": {"release_tag": "v2.4.0"}}

        all_inter = orch.ledger.list_pending_interactions(rid, include_terminal=True)
        assert len(all_inter) == 3
        assert all(it["status"] == "resolved" for it in all_inter)
    finally:
        orch.close()
        log.close()


@pytest.mark.parametrize("case", ["answered", "cancelled", "silent", "unsupported", "bridge_disabled", "exec_only", "no_prior"])
def test_codex_grill_dispatch_requires_plan_and_answered_questions(tmp_path, case):
    executable = _make_fake_codex_bidir_script(tmp_path, mode="interview_" + case)
    log = EventLog(db_path=tmp_path / "test.db")
    driver = CodexAdapter(codex_bin=str(executable), prefer_app_server=case != "exec_only")
    orch = ConcileOrchestrator(event_log=log, codex=driver, interactive_approvals_enabled=case != "bridge_disabled")
    srv = concile_server.ConcileServer(orch)
    room = _make_single_seat_room(log, tmp_path, seat="codex", access_mode="full-access")
    rid = room["room_id"]
    trace = tmp_path / "interview_rpc.jsonl"

    def rpc_calls():
        return [json.loads(line) for line in trace.read_text().splitlines()] if trace.exists() else []

    def dispatch(**payload):
        return _rpc_tool(srv, "concile_app_dispatch", {"room_id": rid, **payload})

    try:
        if case in ("answered", "no_prior"):
            log.upsert_seat_session(rid, "codex", external_thread_id="thr_existing", transport="codex_app_server_stdio")
        sent = dispatch(action="send", prompt="@codex /grill-me Release", targets=["codex"])
        if case in ("unsupported", "bridge_disabled", "exec_only"):
            assert sent["isError"] and "Plan" in str(sent)
            assert "turn/start" not in [method for method, _ in rpc_calls()]
            return
        assert not sent["isError"], sent
        run_id = sent["structuredContent"]["run_id"]
        if case == "no_prior":
            run = _wait_run_done(log, run_id)
            assert run["status"] == "error" and "previous collaboration mode" in str(run)
            assert "turn/start" not in [method for method, _ in rpc_calls()]
            return
        if case != "silent":
            def pending():
                items = _rpc_tool(srv, "concile_app_state", {"room_id": rid})["structuredContent"]["pending_interactions"]
                return next((i for i in items if i["provider_request_id"] == "interview_1"), None)

            item = _wait_until(pending, desc="interview question batch")
            assert [q["id"] for q in item["payload"]["params"]["questions"]] == ["env", "region"]
            resolve = {"action": "resolve_interaction", "interaction_id": item["interaction_id"]}
            if case == "answered":
                assert dispatch(**resolve, decision="submit", answers={"env": "stage"})["isError"]
                assert not dispatch(**resolve, decision="submit", answers={"env": "stage", "region": "north"})["isError"]
            else:
                assert not dispatch(**resolve, decision="cancel")["isError"]

        run = _wait_run_done(log, run_id)
        calls = rpc_calls()
        turns = [p for method, p in calls if method == "turn/start"]
        assert len(turns) == 1
        mode = turns[0]["collaborationMode"]
        assert mode["mode"] == "plan" and mode["settings"]["model"] and mode["settings"]["developer_instructions"] is None
        previous = [p["collaborationMode"] for method, p in calls if method == "thread/settings/update"]
        assert len(previous) == 2 and previous[0] == previous[1] and previous[1]["mode"] == "default"
        if case == "answered":
            assert previous[1]["settings"]["developer_instructions"] == "Existing settings"
            assert run["status"] == "completed", run
            events = [e for e in log.list_events(rid) if e["author_seat"] == "codex" and e["kind"] == "proposal"]
            assert events[-1]["metadata"]["answered_question_batches"] == 1
            assert json.loads(events[-1]["content"])["input"] == {"answers": {"env": {"answers": ["stage"]},
                                                                            "region": {"answers": ["north"]}}}
            follow = dispatch(action="send", prompt="@codex Continue", targets=["codex"])
            assert _wait_run_done(log, follow["structuredContent"]["run_id"])["status"] == "completed"
            latest = [e for e in log.list_events(rid) if e["kind"] == "proposal"][-1]
            assert json.loads(latest["content"]) == {"mode": "default"}
        else:
            assert run["status"] == "error", run
            assert "fully answered structured interview" in str(run)
    finally:
        orch.close()
        log.close()


def test_codex_live_server_request_timeout_fail_closed_decline(tmp_path):
    """P1-C1: Unresolved Codex approval expires after short TTL -> provider receives fail-closed `decline` & DB marks `expired`."""
    ws = tmp_path / "ws"
    ws.mkdir()
    fake_codex_bin = _make_fake_codex_bidir_script(tmp_path, mode="single_approval")

    log = EventLog(db_path=tmp_path / "concile.db")
    codex = CodexAdapter(codex_bin=str(fake_codex_bin), prefer_app_server=True, approval_bridge_enabled=True)
    orch = ConcileOrchestrator(
        event_log=log,
        codex=codex,
        interactive_approvals_enabled=True,
        interaction_ttl_seconds=0.3,
    )

    try:
        room = _make_single_seat_room(log, ws, seat="codex", access_mode="full-access")
        rid = room["room_id"]

        dispatched = orch.send_message(SendRequest(
            room_id=rid,
            prompt="@codex Clean artifacts",
            explicit_targets=["codex"],
            wait_seconds=0,
        ))
        run_id = dispatched["run_id"]

        # Confirm the interaction opens, then intentionally leave it unanswered so it times out
        pending = _wait_until(
            lambda: orch.ledger.list_pending_interactions(rid),
            timeout=4.0,
            desc="pending Codex approval before timeout",
        )
        iid = pending[0]["interaction_id"]
        assert pending[0]["provider_request_id"] == "srv_single_app"

        # Wait for the turn to unblock automatically once TTL expires
        run = _wait_run_done(log, run_id, timeout=6.0)
        assert run["status"] == "completed", f"Expected clean completion after decline, got: {run}"

        events = log.list_events(rid)
        codex_msgs = [e for e in events if e["author_seat"] == "codex" and e["kind"] == "proposal"]
        assert codex_msgs
        echoed = json.loads(codex_msgs[-1]["content"])
        assert echoed["approval"] == {"decision": "decline"}

        row = orch.ledger.get_interaction(iid)
        assert row is not None
        assert row["status"] == "expired"
        assert row["resolved_at"] is not None
        assert orch.ledger.list_pending_interactions(rid) == []
    finally:
        orch.close()
        log.close()


# --------------------------------------------------------------------------- 3. Live Claude bidirectional stdio bridge


def test_claude_live_permission_prompts_stdio_approve_and_deny(tmp_path):
    """P1-C1: Live Claude `--permission-prompts stdio` bridge works end-to-end for BOTH approve and deny."""
    ws = tmp_path / "ws"
    ws.mkdir()
    fake_claude_bin = _make_fake_claude_bidir_script(tmp_path)

    log = EventLog(db_path=tmp_path / "concile.db")
    claude = ClaudeCodeAdapter(claude_bin=str(fake_claude_bin), approval_bridge_enabled=True)
    orch = ConcileOrchestrator(event_log=log, claude=claude, interactive_approvals_enabled=True)

    try:
        room = _make_single_seat_room(log, ws, seat="claude", access_mode="workspace-edit")
        rid = room["room_id"]

        # --- Path A: Approve ---
        d_allow = orch.send_message(SendRequest(
            room_id=rid,
            prompt="@claude Run pytest with approval",
            explicit_targets=["claude"],
            wait_seconds=0,
        ))
        allow_pending = _wait_until(
            lambda: orch.ledger.list_pending_interactions(rid),
            desc="Claude approve permission request",
        )
        assert len(allow_pending) == 1
        inter_allow = allow_pending[0]
        assert inter_allow["kind"] == "approval"
        assert inter_allow["seat_handle"] == "claude"
        assert inter_allow["provider_request_id"] == "cl_perm_1"
        assert inter_allow["payload"]["params"]["tool_name"] == "Edit"
        assert inter_allow["payload"]["params"]["input"] == {"file_path": "app.py"}

        orch.resolve_interaction(rid, inter_allow["interaction_id"], decision="approve")
        run_allow = _wait_run_done(log, d_allow["run_id"])
        assert run_allow["status"] == "completed", f"Approve run failed: {run_allow}"

        claude_msgs = [e for e in log.list_events(rid) if e["author_seat"] == "claude" and e["kind"] == "proposal"]
        assert len(claude_msgs) == 1
        res_allow = json.loads(claude_msgs[-1]["content"])
        assert res_allow["user_frame_type"] == "user"
        assert res_allow["user_role"] == "user"
        assert res_allow["ctrl_type"] == "control_response"
        assert res_allow["request_id"] == "cl_perm_1"
        assert res_allow["subtype"] == "success"
        assert res_allow["behavior"] == "allow"
        assert res_allow["updatedInput"] == {"file_path": "app.py"}
        argv = res_allow["argv"]
        assert "--input-format" in argv and argv[argv.index("--input-format") + 1] == "stream-json"
        assert "--permission-mode" in argv and argv[argv.index("--permission-mode") + 1] == "default"
        assert "--permission-prompts" in argv and argv[argv.index("--permission-prompts") + 1] == "host"

        # --- Path B: Deny ---
        d_deny = orch.send_message(SendRequest(
            room_id=rid,
            prompt="@claude Attempt bash command that user denies",
            explicit_targets=["claude"],
            wait_seconds=0,
        ))
        deny_pending = _wait_until(
            lambda: orch.ledger.list_pending_interactions(rid),
            desc="Claude deny permission request",
        )
        assert len(deny_pending) == 1
        inter_deny = deny_pending[0]
        assert inter_deny["interaction_id"] != inter_allow["interaction_id"]

        orch.resolve_interaction(rid, inter_deny["interaction_id"], decision="deny")
        run_deny = _wait_run_done(log, d_deny["run_id"])
        assert run_deny["status"] == "completed", f"Deny run failed: {run_deny}"

        claude_msgs = [e for e in log.list_events(rid) if e["author_seat"] == "claude" and e["kind"] == "proposal"]
        assert len(claude_msgs) == 2
        res_deny = json.loads(claude_msgs[-1]["content"])
        assert res_deny["ctrl_type"] == "control_response"
        assert res_deny["request_id"] == "cl_perm_1"
        assert res_deny["behavior"] == "deny"
        assert res_deny["message"]

        assert orch.ledger.list_pending_interactions(rid) == []
        resolved_all = orch.ledger.list_pending_interactions(rid, include_terminal=True)
        by_id = {it["interaction_id"]: it for it in resolved_all}
        assert by_id[inter_allow["interaction_id"]]["status"] == "resolved"
        assert by_id[inter_allow["interaction_id"]]["response"]["decision"] == "approve"
        assert by_id[inter_deny["interaction_id"]]["status"] == "resolved"
        assert by_id[inter_deny["interaction_id"]]["response"]["decision"] == "deny"
    finally:
        orch.close()
        log.close()


# --------------------------------------------------------------------------- 4. Policy drift forces re-check


def test_policy_drift_access_mode_and_workspace_change_forces_recheck_and_denies(tmp_path):
    """P1-C1: Changing seat access_mode or room workspace while approval is pending raises StaleInteractionError & denies waiter."""
    ws_a = tmp_path / "ws_a"
    ws_b = tmp_path / "ws_b"
    ws_a.mkdir()
    ws_b.mkdir()
    fake_codex_bin = _make_fake_codex_bidir_script(tmp_path, mode="single_approval")
    fake_claude_bin = _make_fake_claude_bidir_script(tmp_path)

    log = EventLog(db_path=tmp_path / "concile.db")
    codex = CodexAdapter(codex_bin=str(fake_codex_bin), prefer_app_server=True, approval_bridge_enabled=True)
    claude = ClaudeCodeAdapter(claude_bin=str(fake_claude_bin), approval_bridge_enabled=True)
    orch = ConcileOrchestrator(event_log=log, codex=codex, claude=claude, interactive_approvals_enabled=True)

    try:
        # --- Case A: Seat access_mode drifts from `workspace-edit` -> `read-only` ---
        room_a = _make_single_seat_room(log, ws_a, seat="codex", access_mode="full-access", title="Drift Mode")
        rid_a = room_a["room_id"]

        d_codex = orch.send_message(SendRequest(
            room_id=rid_a,
            prompt="@codex Run command before access_mode narrows",
            explicit_targets=["codex"],
            wait_seconds=0,
        ))
        pending_a = _wait_until(
            lambda: orch.ledger.list_pending_interactions(rid_a),
            desc="pending Codex approval prior to access_mode drift",
        )
        iid_a = pending_a[0]["interaction_id"]

        # Mutate seat access_mode in room config while approval is still open
        narrowed_seats = [
            dict(cfg, access_mode=("read-only" if cfg["handle"] == "codex" else cfg["access_mode"]))
            for cfg in room_a["seat_configs"]
        ]
        log.ensure_room(room_id=rid_a, seat_configs=narrowed_seats)

        with pytest.raises(StaleInteractionError):
            orch.resolve_interaction(rid_a, iid_a, decision="approve")

        run_a = _wait_run_done(log, d_codex["run_id"])
        assert run_a["status"] == "completed"
        codex_msgs = [e for e in log.list_events(rid_a) if e["author_seat"] == "codex" and e["kind"] == "proposal"]
        assert json.loads(codex_msgs[-1]["content"])["approval"] == {"decision": "decline"}
        assert orch.ledger.get_interaction(iid_a)["status"] == "cancelled"

        # --- Case B: Room workspace_path drifts (`ws_a` -> `ws_b`) ---
        room_b = _make_single_seat_room(log, ws_a, seat="claude", access_mode="workspace-edit", title="Drift WS")
        rid_b = room_b["room_id"]

        d_claude = orch.send_message(SendRequest(
            room_id=rid_b,
            prompt="@claude Run command before workspace changes",
            explicit_targets=["claude"],
            wait_seconds=0,
        ))
        pending_b = _wait_until(
            lambda: orch.ledger.list_pending_interactions(rid_b),
            desc="pending Claude approval prior to workspace drift",
        )
        iid_b = pending_b[0]["interaction_id"]

        # Current writers must preserve the workspace while the approval is pending.
        with pytest.raises(ValueError):
            orch.open_room(rid_b, str(ws_b))
        assert log.get_room(rid_b)["workspace_path"] == str(ws_a.resolve())
        assert orch.ledger.get_interaction(iid_b)["status"] == "pending"
        # Reproduce a legacy writer changing the stored workspace without the current guard.
        with log._write() as conn:
            conn.execute("UPDATE rooms SET workspace_path=? WHERE room_id=?", (str(ws_b.resolve()), rid_b))

        with pytest.raises(StaleInteractionError):
            orch.resolve_interaction(rid_b, iid_b, decision="approve")

        run_b = _wait_run_done(log, d_claude["run_id"])
        assert run_b["status"] == "completed"
        claude_msgs = [e for e in log.list_events(rid_b) if e["author_seat"] == "claude" and e["kind"] == "proposal"]
        assert json.loads(claude_msgs[-1]["content"])["behavior"] == "deny"
        assert orch.ledger.get_interaction(iid_b)["status"] == "cancelled"

        # --- Case C: Ledger directly enforces expected_policy_hash match ---
        direct_inter = orch.ledger.create_interaction(
            room_id=rid_b,
            seat_handle="claude",
            kind="approval",
            payload={"tool": "Bash"},
            scope={"policy_hash": "hash_old_abc123", "allowed_decisions": ["approve", "deny"]},
        )
        with pytest.raises(StaleInteractionError):
            orch.ledger.resolve_interaction(
                direct_inter["interaction_id"],
                room_id=rid_b,
                response={"decision": "approve"},
                expected_policy_hash="hash_new_xyz999",
            )
        assert orch.ledger.get_interaction(direct_inter["interaction_id"])["status"] == "pending"
    finally:
        orch.close()
        log.close()


# --------------------------------------------------------------------------- 5. Per-seat workspace-edit default activation


def test_default_room_per_seat_workspace_edit_activation_d3_c1(tmp_path):
    """D3 / C.1: Brand-new room defaults to ready-to-run Turbo/Full-Access, while explicit read-only / workspace-edit
    still enforce exact per-seat C.1 policy honesty."""
    log = EventLog(db_path=tmp_path / "concile.db")
    orch = ConcileOrchestrator(event_log=log, interactive_approvals_enabled=True)
    srv = concile_server.ConcileServer(orch)

    try:
        # 1. Default brand-new room starts in Turbo / Full-Access with zero blocked seats.
        created = _rpc_tool(
            srv,
            "concile_app_dispatch",
            {"action": "create_room", "title": "Fresh C1 Room", "workspace": str(tmp_path)},
        )
        assert created["isError"] is False
        snap = created["structuredContent"]
        room = snap["room"]
        seats = {cfg["handle"]: cfg for cfg in room["seat_configs"]}
        policies = snap["effective_seat_policies"]

        assert room["default_access_mode"] == "full-access"
        assert seats["antigravity"]["access_mode"] == "turbo"
        assert seats["codex"]["access_mode"] == "full-access"
        assert seats["claude"]["access_mode"] == "full-access"
        assert seats["hermes"]["access_mode"] == "full-access"
        for handle in ("antigravity", "codex", "claude", "hermes"):
            assert policies[handle]["blocked"] is False, handle

        # 2. Explicit `workspace-edit` room activates bridged Claude workspace-edit while blocking unbridged AGY/Hermes.
        ws_edit = _rpc_tool(
            srv,
            "concile_app_dispatch",
            {"action": "create_room", "title": "WS Edit Room", "workspace": str(tmp_path), "access_mode": "workspace-edit"},
        )["structuredContent"]
        ws_pols = ws_edit["effective_seat_policies"]
        assert ws_pols["claude"]["effective_access_mode"] == "workspace-edit"
        assert ws_pols["claude"]["enforceable"] is True
        assert ws_pols["claude"]["blocked"] is False
        assert ws_pols["claude"]["enforcement"] == "claude_restricted_edits_bridged"
        assert ws_pols["antigravity"]["blocked"] is True
        assert ws_pols["hermes"]["blocked"] is True

        # 3. Explicit `read-only` room enables verified AGY + Claude read-only while blocking Codex + Hermes.
        ro = _rpc_tool(
            srv,
            "concile_app_dispatch",
            {"action": "create_room", "title": "RO Room", "workspace": str(tmp_path), "access_mode": "read-only"},
        )["structuredContent"]
        ro_pols = ro["effective_seat_policies"]
        assert ro_pols["antigravity"]["effective_access_mode"] == "read-only"
        assert ro_pols["antigravity"]["blocked"] is False
        assert ro_pols["claude"]["effective_access_mode"] == "read-only"
        assert ro_pols["claude"]["blocked"] is False
        assert ro_pols["codex"]["effective_access_mode"] == "unavailable"
        assert ro_pols["codex"]["blocked"] is True
        assert ro_pols["hermes"]["effective_access_mode"] == "unavailable"
        assert ro_pols["hermes"]["blocked"] is True
    finally:
        orch.close()
        log.close()


# --------------------------------------------------------------------------- 6. Fail-closed rollback


def test_fail_closed_rollback_cancels_open_interactions_wakes_waiters_and_blocks_claude_workspace_edit(tmp_path):
    """C.1 rollback: `set_interactive_approvals_enabled(False)` cancels pending interactions, wakes waiters with deny, and blocks Claude workspace-edit."""
    ws = tmp_path / "ws"
    ws.mkdir()
    spawn_marker = tmp_path / "claude_should_not_spawn.flag"
    fake_codex_bin = _make_fake_codex_bidir_script(tmp_path, mode="single_approval")
    fake_claude_bin = _make_fake_claude_bidir_script(tmp_path, spawn_marker=spawn_marker)

    log = EventLog(db_path=tmp_path / "concile.db")
    codex = CodexAdapter(codex_bin=str(fake_codex_bin), prefer_app_server=True, approval_bridge_enabled=True)
    claude = ClaudeCodeAdapter(claude_bin=str(fake_claude_bin), approval_bridge_enabled=True)
    orch = ConcileOrchestrator(
        event_log=log,
        codex=codex,
        claude=claude,
        interactive_approvals_enabled=True,
        interaction_ttl_seconds=60.0,
    )

    try:
        room = _make_single_seat_room(log, ws, seat="codex", access_mode="full-access", title="Rollback Room")
        rid = room["room_id"]

        # Pre-rollback baseline: Claude workspace-edit is active and enforceable
        pre_claude_pol = orch.instances.resolve_seat_access_policy("claude", "workspace-edit")
        assert pre_claude_pol["effective_access_mode"] == "workspace-edit"
        assert pre_claude_pol["blocked"] is False
        assert pre_claude_pol["enforceable"] is True

        # Waiter 1: Live Codex turn blocked waiting for `approval`
        d_codex = orch.send_message(SendRequest(
            room_id=rid,
            prompt="@codex Run command that will be rolled back",
            explicit_targets=["codex"],
            wait_seconds=0,
        ))

        # Waiter 2: Blocked `user_input` waiter thread via `_request_provider_interaction`
        user_input_result: List[Dict[str, Any]] = []

        def _wait_user_input() -> None:
            res = orch.interactions.request_provider_interaction(
                room_id=rid,
                run_id=d_codex["run_id"],
                goal_id="",
                seat_handle="codex",
                req_info={
                    "provider": "codex",
                    "provider_request_id": "srv_input_rollback",
                    "method": "item/tool/requestUserInput",
                    "kind": "user_input",
                    "params": {"questions": [{"id": "q1", "question": "Continue?"}]},
                    "allowed_decisions": ["submit", "cancel"],
                },
                ttl_seconds=60.0,
            )
            user_input_result.append(res)

        ui_thread = threading.Thread(target=_wait_user_input, daemon=True)
        ui_thread.start()

        # Wait until BOTH `approval` and `user_input` interactions are open and pending
        both_pending = _wait_until(
            lambda: (
                items
                if len(items := orch.ledger.list_pending_interactions(rid)) >= 2
                and {it["kind"] for it in items} >= {"approval", "user_input"}
                else None
            ),
            desc="both approval and user_input interactions pending",
        )
        pending_ids = {it["interaction_id"] for it in both_pending}

        # Execute fail-closed rollback
        rollback_report = orch.interactions.set_interactive_approvals_enabled(False)
        assert rollback_report["enabled"] is False
        assert pending_ids.issubset(set(rollback_report["cancelled_interactions"]))

        # Waiter 2 (`user_input`) wakes up immediately with decision="deny"
        ui_thread.join(timeout=3.0)
        assert not ui_thread.is_alive(), "user_input waiter did not wake up on rollback"
        assert len(user_input_result) == 1
        assert user_input_result[0]["decision"] == "deny"
        assert user_input_result[0].get("cancelled") is True

        # Waiter 1 (live Codex `approval`) wakes up immediately with fail-closed `decline`
        run = _wait_run_done(log, d_codex["run_id"], timeout=5.0)
        assert run["status"] == "completed"
        codex_msgs = [e for e in log.list_events(rid) if e["author_seat"] == "codex" and e["kind"] == "proposal"]
        assert json.loads(codex_msgs[-1]["content"])["approval"] == {"decision": "decline"}

        # Both DB rows are immediately marked `cancelled`
        for iid in pending_ids:
            row = orch.ledger.get_interaction(iid)
            assert row is not None and row["status"] == "cancelled"
        assert orch.ledger.list_pending_interactions(rid) == []

        # New provider interaction requests while rolled back immediately fail closed without DB insert
        immediate = orch.interactions.request_provider_interaction(
            room_id=rid,
            run_id=d_codex["run_id"],
            goal_id="",
            seat_handle="codex",
            req_info={"kind": "approval", "provider": "codex", "method": "item/commandExecution/requestApproval"},
        )
        assert immediate["decision"] == "deny"
        assert orch.ledger.list_pending_interactions(rid) == []

        # Resolving any pending approval while rolled back raises RuntimeError and cancels it
        stray = orch.ledger.create_interaction(
            room_id=rid,
            seat_handle="codex",
            kind="approval",
            payload={"command": "ls"},
            scope={"allowed_decisions": ["approve", "deny"]},
        )
        with pytest.raises(RuntimeError, match="disabled"):
            orch.resolve_interaction(rid, stray["interaction_id"], decision="approve")
        assert orch.ledger.get_interaction(stray["interaction_id"])["status"] == "cancelled"

        # After rollback, Claude `workspace-edit` reverts to `effective_access_mode="unavailable"`, `blocked=True`
        post_claude_pol = orch.instances.resolve_seat_access_policy("claude", "workspace-edit")
        assert post_claude_pol["effective_access_mode"] == "unavailable"
        assert post_claude_pol["blocked"] is True
        assert post_claude_pol["enforceable"] is False

        snap_after = orch.get_snapshot(rid)
        assert snap_after["effective_seat_policies"]["claude"]["effective_access_mode"] == "full-access"
        assert snap_after["effective_seat_policies"]["claude"]["blocked"] is False
        assert snap_after["effective_seat_policies"]["codex"]["approval_bridged"] is False

        # Claude `workspace-edit` turn is blocked fail-closed BEFORE spawning the CLI binary
        with pytest.raises(PermissionError):
            orch.claude.run_turn("edit something", workspace_path=str(ws), access_mode="workspace-edit")
        assert not spawn_marker.exists()

        # Re-enabling restores Claude `workspace-edit`
        re_enabled = orch.interactions.set_interactive_approvals_enabled(True)
        assert re_enabled["enabled"] is True
        restored_pol = orch.instances.resolve_seat_access_policy("claude", "workspace-edit")
        assert restored_pol["effective_access_mode"] == "workspace-edit"
        assert restored_pol["blocked"] is False
    finally:
        orch.close()
        log.close()


def test_codex_live_server_request_cancel_and_disabled_bridge_fail_closed(tmp_path):
    """P1-C1: Verify Codex cancel mapping for approval/user_input/elicitation and JSON-RPC -32000 when bridge is disabled."""
    ws = tmp_path / "ws"
    ws.mkdir()
    fake_codex_full = _make_fake_codex_bidir_script(tmp_path, mode="full_flow")
    fake_codex_single = _make_fake_codex_bidir_script(tmp_path, mode="single_approval")

    # Part A: Cancel path across approval, requestUserInput, and elicitation
    log = EventLog(db_path=tmp_path / "concile_cancel.db")
    codex = CodexAdapter(codex_bin=str(fake_codex_full), prefer_app_server=True, approval_bridge_enabled=True)
    orch = ConcileOrchestrator(event_log=log, codex=codex, interactive_approvals_enabled=True)
    try:
        room = _make_single_seat_room(log, ws, seat="codex", access_mode="full-access", title="Cancel Room")
        rid = room["room_id"]
        dispatched = orch.send_message(SendRequest(
            room_id=rid,
            prompt="@codex Test cancel responses",
            explicit_targets=["codex"],
            wait_seconds=0,
        ))

        for req_id in ("srv_app_1", "srv_in_2", "srv_elicit_3"):
            inter = _wait_until(
                lambda r=req_id: next(
                    (it for it in orch.ledger.list_pending_interactions(rid) if it.get("provider_request_id") == r),
                    None,
                ),
                desc=f"Codex request {req_id} before cancel",
            )
            orch.resolve_interaction(rid, inter["interaction_id"], decision="cancel")

        run = _wait_run_done(log, dispatched["run_id"])
        assert run["status"] == "completed"
        codex_msgs = [e for e in log.list_events(rid) if e["author_seat"] == "codex" and e["kind"] == "proposal"]
        echoed = json.loads(codex_msgs[-1]["content"])
        assert echoed["approval"] == {"decision": "cancel"}
        assert echoed["user_input"] == {"answers": {}}
        assert echoed["elicitation"] == {"action": "cancel", "content": None}
    finally:
        orch.close()
        log.close()

    # Part B: Disabled bridge sends fail-closed JSON-RPC error -32000 & uses approvalPolicy="never"
    log2 = EventLog(db_path=tmp_path / "concile_disabled.db")
    codex_off = CodexAdapter(codex_bin=str(fake_codex_single), prefer_app_server=True, approval_bridge_enabled=False)
    orch2 = ConcileOrchestrator(event_log=log2, codex=codex_off, interactive_approvals_enabled=False)
    try:
        room2 = _make_single_seat_room(log2, ws, seat="codex", access_mode="full-access", title="Disabled Bridge")
        rid2 = room2["room_id"]
        dispatched2 = orch2.send_message(SendRequest(
            room_id=rid2,
            prompt="@codex Run with bridge disabled",
            explicit_targets=["codex"],
            wait_seconds=0,
        ))
        run2 = _wait_run_done(log2, dispatched2["run_id"])
        assert run2["status"] == "completed"
        msgs2 = [e for e in log2.list_events(rid2) if e["author_seat"] == "codex" and e["kind"] == "proposal"]
        echoed2 = json.loads(msgs2[-1]["content"])
        assert echoed2["approvalPolicy"] == "never"
        assert echoed2["approval"] is None
        assert echoed2["error"]["code"] == -32000
        assert orch2.ledger.list_pending_interactions(rid2, include_terminal=True) == []
    finally:
        orch2.close()
        log2.close()



@pytest.mark.parametrize("change", ["disable", "remove", "extra_dirs"])
def test_pending_approval_rechecks_enabled_seat_and_directory_scope(tmp_path, change):
    log = EventLog(db_path=tmp_path / "concile.db")
    orch = ConcileOrchestrator(event_log=log)
    try:
        room = _make_single_seat_room(log, tmp_path, seat="codex", access_mode="full-access")
        rid = room["room_id"]
        seat = "codex"
        replies = []
        run = log.create_run(room_id=rid, round_id="round", mode="chat", prompt_preview="review",
                             seat_configs=[cfg for cfg in room["seat_configs"] if cfg["handle"] == seat])
        thread = threading.Thread(target=lambda: replies.append(orch.interactions.request_provider_interaction(
            room_id=rid, seat_handle=seat, goal_id="", run_id=run["run_id"],
            req_info={"provider": "codex", "kind": "approval", "provider_request_id": "request"})))
        thread.start()
        item = _wait_until(lambda: orch.ledger.list_pending_interactions(rid), desc="approval")[0]
        if change == "extra_dirs":
            extra = tmp_path / "extra"
            extra.mkdir()
            log.add_room_dir(rid, str(extra))
        else:
            seats = [dict(cfg, enabled=False) if cfg["handle"] == seat else cfg for cfg in room["seat_configs"]]
            if change == "remove":
                seats = [cfg for cfg in seats if cfg["handle"] != seat]
            log.ensure_room(room_id=rid, seat_configs=seats)
        with pytest.raises(StaleInteractionError):
            orch.resolve_interaction(rid, item["interaction_id"], decision="approve")
        thread.join(2)
        assert replies and replies[0]["decision"] == "deny"
        assert orch.ledger.get_interaction(item["interaction_id"])["status"] == "cancelled"
    finally:
        orch.close()
        log.close()


def test_orphaned_approval_and_missing_access_selection_fail_closed(tmp_path):
    log = EventLog(db_path=tmp_path / "concile.db")
    orch = ConcileOrchestrator(event_log=log)
    srv = concile_server.ConcileServer(orch)
    try:
        room = _make_single_seat_room(log, tmp_path, seat="codex", access_mode="read-only")
        rid = room["room_id"]
        initial = log.get_room(rid)["seat_configs"]
        assert _rpc_tool(srv, "concile_app_dispatch", {"room_id": rid, "action": "set_access_all"})["isError"]
        assert log.get_room(rid)["seat_configs"] == initial
        assert orch.instances.resolve_seat_access_policy("codex", "workspace-edit")["blocked"]
        for bridge in (True, False):
            driver = CodexAdapter(codex_bin="/bin/false", approval_bridge_enabled=bridge)
            with pytest.raises(PermissionError):
                driver.run_turn("noop", access_mode="workspace-edit", workspace_path=str(tmp_path))
        orphan = orch.ledger.create_interaction(room_id=rid, seat_handle="codex", kind="approval", payload={},
                                               scope={"policy_hash": orch.scopes.compute_seat_policy_hash(rid, "codex")})
        with pytest.raises(StaleInteractionError):
            orch.resolve_interaction(rid, orphan["interaction_id"], decision="approve")
        assert orch.ledger.get_interaction(orphan["interaction_id"])["status"] == "cancelled"
    finally:
        orch.close()
        log.close()
