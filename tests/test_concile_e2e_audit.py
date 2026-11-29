"""Comprehensive End-to-End Audit Regression Suite for Concile.

Covers breaks, softbreaks, and drifts discovered during full end-to-end testing
across Worker/HTTP/Auth/MCP dispatch, Orchestrator, EventLog, ExecutionLedger,
Worktrees, Workflows, Scheduler, Slash Commands, Provider Adapters, and UI bundle.
All tests run in isolated tmp_path directories and never touch ~/.concile.
"""

from __future__ import annotations

import base64
import http.client
import json
import os
import re
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import concile_server as srv
from concile.acp_adapter import AcpAdapter, AcpClient
from concile.agy_adapter import AgyAdapter
from concile.claude_adapter import ClaudeCodeAdapter
from concile.codex_adapter import CodexAdapter, CodexAppServerClient
from concile.event_log import EventLog
from concile.execution_ledger import ExecutionLedger, StaleInteractionError
from concile.hermes_adapter import HermesAdapter
from concile.orchestrator import ConcileOrchestrator
from concile.pi_adapter import PiAdapter
from concile.redaction import (
    SessionResumeError,
    TurnCancelledError,
    _redact_memo,
    is_session_not_found_error,
    redact_text,
)
from concile.scheduler import parse_once_timestamp
from concile.worker import WorkerClient, WorkerServer
from concile.worktree_manager import WorktreeManager


def _write_exec(path: Path, body: str) -> str:
    path.write_text("#!/usr/bin/env python3\n" + body.lstrip("\n"), encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return str(path)


def _init_git_repo(repo: Path, files: Optional[Dict[str, str]] = None) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "audit@concile.test"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Concile Audit"], cwd=repo, check=True, capture_output=True)
    for rel, content in (files or {"README.md": "hello\n"}).items():
        p = repo / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "initial"], cwd=repo, check=True, capture_output=True)


class _StubProvider:
    def __init__(self, name: str = "stub", *, text: str = "ok") -> None:
        self.name = name
        self.text = text
        self.calls: List[Dict[str, Any]] = []
        self.steers: List[Dict[str, Any]] = []

    def is_available(self) -> bool:
        return True

    def health(self) -> Dict[str, Any]:
        return {"available": True, "provider": self.name}

    def list_models(self, **_kw: Any) -> List[Dict[str, Any]]:
        return [{"id": f"{self.name}-m1", "displayName": f"{self.name} M1", "efforts": ["low", "medium", "high"], "defaultEffort": "high"}]

    def resolve_access_policy(self, mode: str) -> Dict[str, Any]:
        return {
            "configured_access_mode": mode,
            "effective_access_mode": mode,
            "enforceable": True,
            "blocked": False,
            "blocks_file_writes": mode == "read-only",
            "reason": "",
            "reason_key": "",
        }

    def run_turn(self, prompt: str, **kwargs: Any) -> Dict[str, Any]:
        self.calls.append({"prompt": prompt, **kwargs})
        tid = kwargs.get("thread_id") or kwargs.get("session_id") or kwargs.get("conversation_id") or f"{self.name}_tid_1"
        if kwargs.get("on_session_bound"):
            kwargs["on_session_bound"](tid, self.name)
        if kwargs.get("on_context_delivered"):
            kwargs["on_context_delivered"]()
        return {
            "transport": self.name,
            "thread_id": tid,
            "model": kwargs.get("model") or f"{self.name}-m1",
            "effort": kwargs.get("effort") or "high",
            "thinking": "",
            "response": f"{self.name}:{self.text}",
            "prompt_delivered": True,
        }

    def steer(self, *args: Any, **kwargs: Any) -> Dict[str, Any]:
        text = str(args[0] if args else kwargs.get("text") or kwargs.get("message") or "")
        self.steers.append({"args": args, "kwargs": kwargs, "text": text})
        return {"ok": True, "provider": self.name}

    steer_turn = steer

    def cancel(self, _run_key: str) -> bool:
        return True

    def fork_thread(self, thread_id: str) -> Dict[str, Any]:
        return {"thread": {"id": f"{thread_id}_forked"}}

    def close(self) -> None:
        pass


def _make_seats() -> List[Dict[str, Any]]:
    return [
        {"handle": "codex", "provider": "codex", "label": "Codex", "model": "codex-m1", "effort": "high", "access_mode": "full-access", "enabled": True},
        {"handle": "antigravity", "provider": "antigravity", "label": "AGY", "model": "antigravity-m1", "effort": "high", "access_mode": "turbo", "enabled": True},
        {"handle": "pi", "provider": "pi", "label": "Pi", "model": "pi-m1", "effort": "high", "access_mode": "workspace-edit", "enabled": True},
    ]


def _make_server(tmp_path: Path) -> tuple[EventLog, ConcileOrchestrator, srv.ConcileServer]:
    log = EventLog(db_path=tmp_path / "concile.db")
    orch = ConcileOrchestrator(
        event_log=log,
        agy=_StubProvider("antigravity"),
        codex=_StubProvider("codex"),
        claude=_StubProvider("claude"),
        hermes=_StubProvider("hermes"),
        pi=_StubProvider("pi"),
        opencode=_StubProvider("opencode"),
        acp=_StubProvider("acp"),
        hermes_acp=_StubProvider("hermes_acp"),
    )
    server = srv.ConcileServer(orchestrator=orch)
    return log, orch, server


def _call_tool(server: srv.ConcileServer, name: str, args: Dict[str, Any]) -> Dict[str, Any]:
    resp = server.handle_rpc(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": args}}
    )
    assert resp is not None and "result" in resp, f"Unexpected RPC response: {resp}"
    return resp["result"]


# ---------------------------------------------------------------------------
# 1. Worker UDS + HTTP + Cookie + Host/Origin Hardening
# ---------------------------------------------------------------------------

def test_e2e_worker_ensure_http_port_zero_invalid_port_ipv6_and_shutdown(tmp_path):
    log, orch, server = _make_server(tmp_path)
    data_dir = tmp_path / "wdata"
    ws = WorkerServer(
        data_dir,
        server,
        http_host="127.0.0.1",
        http_port=0,
    )
    try:
        ws.start_background()
        sock_path = ws._socket_path
        meta_path = data_dir / "run" / "worker.json"
        assert sock_path is not None and sock_path.exists()
        assert meta_path.exists()
        client = WorkerClient(data_dir)

        # 1a. Invalid non-int port returns JSON-RPC error preserving the caller's request id.
        bad = client.forward_rpc({"jsonrpc": "2.0", "id": 99, "method": "worker/ensure_http", "params": {"port": "not-an-int"}})
        assert bad is not None
        assert bad["id"] == 99
        assert "error" in bad

        # 1b. port=0 binds an ephemeral free port instead of coercing to 8787.
        ensured = client.call("worker/ensure_http", {"host": "127.0.0.1", "port": 0})
        assert ensured["ok"] is True
        parsed = urlparse(ensured["http_url"])
        assert parsed.hostname == "127.0.0.1"
        assert parsed.port is not None and parsed.port > 0

        # 1c. worker/shutdown inside start_background() runs stop() and removes socket/meta.
        client.call("worker/shutdown")
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and (sock_path.exists() or meta_path.exists()):
            time.sleep(0.05)
        assert not sock_path.exists()
        assert not meta_path.exists()
    finally:
        ws.stop()
        orch.close()
        log.close()


def test_e2e_http_cookie_resilience_and_host_origin_hardening(tmp_path):
    # Origin & Host header validation rejects userinfo and path/query tricks.
    assert srv._is_loopback_origin("http://127.0.0.1:8787") is True
    assert srv._is_loopback_origin("http://[::1]:8787") is True
    assert srv._is_loopback_origin("http://evil.com@127.0.0.1:8787") is False
    assert srv._is_loopback_host_header("127.0.0.1:8787") is True
    assert srv._is_loopback_host_header("[::1]:8787") is True
    assert srv._is_loopback_host_header("user@127.0.0.1:8787") is False
    assert srv._is_loopback_host_header("127.0.0.1:8787/evil") is False
    assert srv._is_loopback_host_header("127.0.0.1:8787?x=1") is False

    # Live HTTP server: sibling localhost cookie with brackets does not break session auth.
    log, orch, server = _make_server(tmp_path)
    httpd = srv.make_http_server(server, host="127.0.0.1", port=0)
    thread = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
    thread.start()
    try:
        port = httpd.server_address[1]
        cap = server.session_manager.mint_capability()["capability"]

        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        conn.request(
            "POST",
            "/api/session/exchange",
            body=json.dumps({"capability": cap}),
            headers={"Content-Type": "application/json", "Origin": f"http://127.0.0.1:{port}"},
        )
        resp = conn.getresponse()
        body = json.loads(resp.read().decode("utf-8"))
        assert resp.status == 200
        proof = body["session_proof"]
        set_cookie = resp.getheader("Set-Cookie") or ""
        cookie_name = f"concile_session_{port}"
        token = set_cookie.split(f"{cookie_name}=", 1)[1].split(";", 1)[0]

        # Dirty sibling cookie from another app on localhost (e.g. `foreign[bar]=1`).
        conn2 = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        conn2.request(
            "POST",
            "/api/tool",
            body=json.dumps({"name": "concile_app_state", "arguments": {}}),
            headers={
                "Content-Type": "application/json",
                "Origin": f"http://127.0.0.1:{port}",
                "Cookie": f"foreign[bar]=1; {cookie_name}={token}; other=ok",
                "X-Concile-Proof": proof,
            },
        )
        resp2 = conn2.getresponse()
        data2 = json.loads(resp2.read().decode("utf-8"))
        assert resp2.status == 200
        assert "structuredContent" in data2 and "room" in data2["structuredContent"]
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=3)
        orch.close()
        log.close()


# ---------------------------------------------------------------------------
# 2. Server Tool & Dispatch Contracts
# ---------------------------------------------------------------------------

def test_e2e_open_empty_workspace_upload_copy_dedup_delete_stop_and_state_expiry(tmp_path):
    log, orch, server = _make_server(tmp_path)
    try:
        repo = tmp_path / "my_repo"
        _init_git_repo(repo)
        room = log.create_room(title="Main", workspace_path=str(repo), seat_configs=_make_seats())
        rid = room["room_id"]
        log.upsert_seat_session(rid, "codex", external_thread_id="cdx_keep_1", transport="codex")

        # 2a. reconcile_open with workspace="" MUST NOT wipe existing workspace or sessions.
        opened = _call_tool(server, "concile_open", {"room_id": rid, "workspace": ""})
        assert opened["structuredContent"]["room"]["workspace_path"] == str(repo)
        assert log.get_seat_session(rid, "codex")["external_thread_id"] == "cdx_keep_1"

        # 2b. upload_attachment with omitted filename derives valid extension from mime_type.
        b64 = base64.b64encode(b"hello audit attachment").decode("ascii")
        up = _call_tool(server, "concile_app_dispatch", {"action": "upload_attachment", "room_id": rid, "mime_type": "text/plain", "base64_data": b64})
        assert not up.get("isError")
        att = up["structuredContent"]["attachment"]
        assert att["filename"].endswith(".txt")

        # 2c. copy_room dedup replay preserves room_id and copied_text.
        log.append_event(rid, author_seat="user", kind="question", content="Audit question 1")
        cp1 = _call_tool(server, "concile_app_dispatch", {"action": "copy_room", "room_id": rid, "copy_mode": "room_id", "client_request_id": "req_copy_dedup_1"})
        cp2 = _call_tool(server, "concile_app_dispatch", {"action": "copy_room", "room_id": rid, "copy_mode": "room_id", "client_request_id": "req_copy_dedup_1"})
        assert cp1["structuredContent"]["copied_text"] == rid
        assert cp2["structuredContent"]["copied_text"] == rid
        assert cp2["structuredContent"]["room_id"] == rid

        # 2d. stop_run with whitespace-only targets fails safely (does NOT stop whole room).
        bad_stop = _call_tool(server, "concile_app_dispatch", {"action": "stop_run", "room_id": rid, "targets": ["   "]})
        assert bad_stop.get("isError") is True

        # 2e. concile_app_state does NOT return unchanged:True after a pending_interaction expires.
        inter = orch.ledger.create_interaction(
            room_id=rid,
            seat_handle="codex",
            kind="approval",
            payload={"method": "exec"},
            scope={"policy_hash": "abc"},
            ttl_seconds=0.15,
        )
        st1 = _call_tool(server, "concile_app_state", {"room_id": rid, "compact": True})["structuredContent"]
        ver1 = st1["state_version"]
        assert any(i["interaction_id"] == inter["interaction_id"] for i in st1["pending_interactions"])
        time.sleep(0.25)
        st2 = _call_tool(server, "concile_app_state", {"room_id": rid, "compact": True, "known_version": ver1})["structuredContent"]
        assert not st2.get("unchanged")
        assert all(i["interaction_id"] != inter["interaction_id"] for i in st2["pending_interactions"])

        # 2f. delete_room without room_id returns error; valid delete_room cleans up leases + worktrees.
        bad_del = _call_tool(server, "concile_app_dispatch", {"action": "delete_room"})
        assert bad_del.get("isError") is True

        wt_res = _call_tool(server, "concile_app_dispatch", {"action": "worktree_action", "room_id": rid, "subaction": "create", "seat_handle": "@codex"})
        assert not wt_res.get("isError")
        wt_path = Path(wt_res["structuredContent"]["result"]["worktree_path"])
        assert wt_path.exists()

        orch.ledger.acquire_seat_lease(
            room_id=rid, seat_handle="codex", owner_id="own_del_1", owner_pid=os.getpid(), ttl_seconds=60.0
        )
        del_ok = _call_tool(server, "concile_app_dispatch", {"action": "delete_room", "room_id": rid})
        assert not del_ok.get("isError")
        assert not wt_path.exists()
        with log._read() as conn:
            lease_count = conn.execute("SELECT COUNT(*) FROM seat_leases WHERE room_id = ?", (rid,)).fetchone()[0]
        assert lease_count == 0
    finally:
        orch.close()
        log.close()


# ---------------------------------------------------------------------------
# 3. Worktrees, Workflows, Schedules, Ledger
# ---------------------------------------------------------------------------

def test_e2e_worktree_dispatch_and_slash_lifecycle(tmp_path):
    log, orch, server = _make_server(tmp_path)
    try:
        repo = tmp_path / "wt_repo"
        _init_git_repo(repo, {"a.txt": "v1\n"})
        room = log.create_room(title="WT", workspace_path=str(repo), seat_configs=_make_seats())
        rid = room["room_id"]

        # 3a. worktree_action create with "@codex" normalizes handle and keeps @codex unblocked.
        created = _call_tool(server, "concile_app_dispatch", {"action": "worktree_action", "room_id": rid, "subaction": "create", "seat_handle": "@codex"})
        assert not created.get("isError")
        sc = created["structuredContent"]
        assert sc["effective_seat_policies"]["codex"]["blocked"] is False
        assert sc["result"]["seat_handle"] == "codex"

        # 3b. WorktreeManager.dispatch_workspace normalizes handle & workspace path cleanly.
        wm = orch.worktrees
        resolved_ws = wm.dispatch_workspace(rid, "@codex", f"file://{repo}", sc["result"]["worktree_path"])
        assert Path(resolved_ws).resolve() == Path(sc["result"]["worktree_path"]).resolve()

        # 3c. worktree_action prune clears bindings and disables worktree_enabled so seat stays writable.
        pruned = _call_tool(server, "concile_app_dispatch", {"action": "worktree_action", "room_id": rid, "subaction": "prune"})
        assert not pruned.get("isError")
        sc_p = pruned["structuredContent"]
        assert sc_p["room"]["worktree_enabled"] is False
        assert sc_p["effective_seat_policies"]["codex"]["blocked"] is False

        # 3d. `/worktree enable` provisions worktrees for enabled seats (never bricks them).
        en_out = orch.send_message(room_id=rid, prompt="/worktree enable")
        assert en_out["room_id"] == rid
        pols = orch.get_snapshot(rid)["effective_seat_policies"]
        assert pols["codex"]["blocked"] is False

        # 3e. `/worktree apply @codex <base> <sha>` strips `@codex` before parsing commit/sha.
        wt_info = next(w for w in wm.list_worktrees(rid) if w["seat_handle"] == "codex")
        wt_file = Path(wt_info["worktree_path"]) / "a.txt"
        wt_file.write_text("v2\n", encoding="utf-8")
        diff_info = wm.preview_patch(rid, "codex")
        apply_out = orch.send_message(
            room_id=rid,
            prompt=f"/worktree apply @codex {diff_info['base_commit']} {diff_info['patch_sha256']}",
        )
        assert apply_out["room_id"] == rid
        assert (repo / "a.txt").read_text(encoding="utf-8") == "v2\n"
    finally:
        orch.close()
        log.close()


def test_e2e_workflow_dispatch_handover_and_ledger_guards(tmp_path):
    log, orch, server = _make_server(tmp_path)
    try:
        repo = tmp_path / "wf_repo"
        _init_git_repo(repo)
        room = log.create_room(title="WF", workspace_path=str(repo), seat_configs=_make_seats())
        rid = room["room_id"]

        # 3f. Bogus workflow subaction returns invalid-subaction error (not unknown workflow).
        bad_wf = _call_tool(server, "concile_app_dispatch", {"action": "workflow_action", "room_id": rid, "subaction": "bogus_sub"})
        assert bad_wf.get("isError") is True
        assert "bogus_sub" in bad_wf["structuredContent"]["error"]

        # 3g. workflow_action start normalizes @handles and worker_seats.
        wf = orch.workflows.start_workflow(
            room_id=rid,
            kind="teamwork",
            objective="Ship feature",
            builder_seat="@codex",
            verifier_seat="@pi",
            worker_seats=["@codex"],
        )
        assert wf["builder_seat"] == "codex"
        assert wf["verifier_seat"] == "pi"
        assert wf["steps"][0]["seat"] == "codex"

        # 3h. confirm_handover allows deny even after drift, and clears provider_goal_created_at on approve.
        goal = orch.ledger.create_goal(
            room_id=rid,
            seat_handle="codex",
            provider="codex",
            objective="Ship feature",
        )
        with log._write() as conn:
            conn.execute("UPDATE goals SET provider_goal_created_at = 12345.0 WHERE goal_id = ?", (goal["goal_id"],))
        # First handover: approve clears provider_goal_created_at.
        h_req1 = orch.workflows.create_handover_interaction(
            wf["workflow_id"],
            goal_id=goal["goal_id"],
            source_seat="codex",
            target_seat="antigravity",
            target_provider="antigravity",
            target_policy={"effective_access_mode": "turbo", "policy_hash": "hash_1", "enforceable": True, "blocked": False},
        )
        res1 = orch.workflows.confirm_handover(
            interaction_id=h_req1["interaction_id"],
            room_id=rid,
            decision="approve",
            expected_goal_revision=goal["revision"],
            expected_policy_hash="hash_1",
            live_target_policy={"effective_access_mode": "turbo", "policy_hash": "hash_1", "enforceable": True, "blocked": False},
        )
        assert res1["approved"] is True
        assert orch.ledger.get_goal(goal["goal_id"])["provider_goal_created_at"] is None

        # Second handover: drift happens, then deny MUST still succeed (never blocked by drift).
        g2 = orch.ledger.get_goal(goal["goal_id"])
        h_req2 = orch.workflows.create_handover_interaction(
            wf["workflow_id"],
            goal_id=goal["goal_id"],
            source_seat="antigravity",
            target_seat="codex",
            target_provider="codex",
            target_policy={"effective_access_mode": "full-access", "policy_hash": "hash_old", "enforceable": True, "blocked": False},
        )
        orch.ledger.transition_goal(goal["goal_id"], used_tokens_delta=10)  # bumps goal revision!
        with pytest.raises(StaleInteractionError):
            orch.workflows.confirm_handover(
                interaction_id=h_req2["interaction_id"],
                room_id=rid,
                decision="approve",
                expected_goal_revision=g2["revision"],
                expected_policy_hash="hash_old",
                live_target_policy={"effective_access_mode": "full-access", "policy_hash": "hash_new", "enforceable": True, "blocked": False},
            )
        denied = orch.workflows.confirm_handover(
            interaction_id=h_req2["interaction_id"],
            room_id=rid,
            decision="deny",
            expected_goal_revision=g2["revision"],
            expected_policy_hash="hash_old",
            live_target_policy={"effective_access_mode": "full-access", "policy_hash": "hash_new", "enforceable": True, "blocked": False},
        )
        assert denied["approved"] is False

        # 3i. ExecutionLedger: settle_daemon_observation confirms pause_requested -> paused,
        #     and resolve_interaction catches stale expected_provider_request_id even when stored is "".
        g_pause = orch.ledger.create_goal(room_id=rid, seat_handle="codex", provider="codex", objective="Pause test")
        p_seats = [s for s in _make_seats() if s["handle"] == "codex"]
        p_run = log.create_run(
            room_id=rid, round_id="rnd_p", mode="chat", prompt_preview="p", seat_configs=p_seats, goal_id=g_pause["goal_id"]
        )
        p_att = orch.ledger.create_attempt(
            goal_id=g_pause["goal_id"], run_id=p_run["run_id"], seat_handle="codex", status="running"
        )
        with log._write() as conn:
            conn.execute("UPDATE runs SET attempt_id = ? WHERE run_id = ?", (p_att["attempt_id"], p_run["run_id"]))
        p_lease = orch.ledger.acquire_seat_lease(
            room_id=rid, seat_handle="codex", owner_id="obs_1", owner_pid=os.getpid(),
            ttl_seconds=60.0, run_id=p_run["run_id"], attempt_id=p_att["attempt_id"],
        )
        orch.ledger.transition_goal(g_pause["goal_id"], status="pause_requested", last_reconcile={"observer_id": "obs_1"})
        fences = [(p_lease["lease_key"], "obs_1", p_lease["generation"])]
        settled = orch.ledger.settle_daemon_observation(
            orch.ledger.get_goal(g_pause["goal_id"]),
            p_att,
            fences,
            goal_status="paused",
            response="",
            reason="pause_confirmed",
            tokens=0,
            anchor={},
        )
        assert settled == "paused"
        assert orch.ledger.get_goal(g_pause["goal_id"])["status"] == "paused"

        inter_empty = orch.ledger.create_interaction(
            room_id=rid, seat_handle="codex", kind="approval", payload={}, scope={}
        )
        with pytest.raises(StaleInteractionError):
            orch.ledger.resolve_interaction(
                inter_empty["interaction_id"],
                room_id=rid,
                response={"decision": "approve"},
                expected_provider_request_id="req_xyz",
            )
    finally:
        orch.close()
        log.close()


def test_e2e_schedule_dispatch_edge_cases_and_recovery(tmp_path):
    log, orch, server = _make_server(tmp_path)
    try:
        room = log.create_room(title="Sched", workspace_path=str(tmp_path), seat_configs=_make_seats())
        rid = room["room_id"]

        # 3j. pause/resume on unknown schedule returns error.
        bad_pause = _call_tool(server, "concile_app_dispatch", {
            "action": "schedule_action", "room_id": rid, "subaction": "pause", "payload": {"schedule_id": "sched_nonexistent"}
        })
        assert bad_pause.get("isError") is True
        bad_resume = _call_tool(server, "concile_app_dispatch", {
            "action": "schedule_action", "room_id": rid, "subaction": "resume", "payload": {"schedule_id": "sched_nonexistent"}
        })
        assert bad_resume.get("isError") is True

        # 3k. parse_once_timestamp rejects NaN/Inf; schedule_action preserves expr=0.
        with pytest.raises(ValueError):
            parse_once_timestamp(float("nan"))
        with pytest.raises(ValueError):
            parse_once_timestamp(float("inf"))
        past_zero = _call_tool(server, "concile_app_dispatch", {
            "action": "schedule_action",
            "room_id": rid,
            "subaction": "create",
            "payload": {"seat_handle": "codex", "kind": "once", "expr": 0, "prompt": "run once"},
        })
        assert not past_zero.get("isError")
        sched_id = past_zero["structuredContent"]["result"]["schedule_id"]

        # 3l. needs_reconcile schedule can be recovered via resume_schedule and handles empty next_run_at.
        with log._write() as conn:
            conn.execute("UPDATE schedules SET status = 'needs_reconcile', next_run_at = '' WHERE schedule_id = ?", (sched_id,))
        resumed = orch.scheduler.resume_schedule(sched_id)
        assert resumed is not None
        assert resumed["status"] == "active"
    finally:
        orch.close()
        log.close()


# ---------------------------------------------------------------------------
# 4. Slash Commands, Orchestrator, Steering, Reconcile, EventLog
# ---------------------------------------------------------------------------

def test_e2e_slash_clear_rewind_interleaved_learn_model_effort_and_fork(tmp_path):
    log, orch, server = _make_server(tmp_path)
    try:
        r1 = log.create_room(title="Room A", workspace_path=str(tmp_path), seat_configs=_make_seats())
        r2 = log.create_room(title="Room B", workspace_path=str(tmp_path), seat_configs=_make_seats())
        rid1, rid2 = r1["room_id"], r2["room_id"]

        # 4a. `/clear @codex` (trailing mention) clears ONLY @codex, preserving @antigravity.
        log.upsert_seat_session(rid1, "codex", external_thread_id="cdx_s1", transport="codex")
        log.upsert_seat_session(rid1, "antigravity", external_thread_id="agy_s1", transport="antigravity")
        orch.send_message(room_id=rid1, prompt="/clear @codex")
        assert log.get_seat_session(rid1, "codex") is None
        assert log.get_seat_session(rid1, "antigravity")["external_thread_id"] == "agy_s1"

        # 4b. `/rewind` across interleaved rooms selects Room A's own prior seq (not Room B's).
        ev_a1 = log.append_event(rid1, author_seat="user", kind="question", content="A q1")
        _ev_b1 = log.append_event(rid2, author_seat="user", kind="question", content="B q1")
        _ev_b2 = log.append_event(rid2, author_seat="codex", kind="proposal", content="B a1")
        _ev_a2 = log.append_event(rid1, author_seat="user", kind="question", content="A q2")
        rw = orch.send_message(room_id=rid1, prompt="/rewind")
        assert rw["interaction"]["payload"]["target_seq"] == ev_a1["seq"]

        # 4c. `@codex /learn` without arg succeeds; `@codex /model` reports models; `@codex /effort bogus` fails.
        lrn = orch.send_message(room_id=rid1, prompt="@codex /learn", wait_seconds=5)
        assert lrn["room_id"] == rid1
        mdl = orch.send_message(room_id=rid1, prompt="@codex /model")
        ev_mdl = log.list_events(rid1)[-1]
        assert "codex-m1" in ev_mdl["content"]
        with pytest.raises(ValueError):
            orch.send_message(room_id=rid1, prompt="@codex /effort bogus_level")

        # 4d. `send` with `/fork` returns snapshot of the newly forked room.
        fk = _call_tool(server, "concile_app_dispatch", {"action": "send", "room_id": rid1, "prompt": "/fork Audit Fork"})
        assert not fk.get("isError")
        assert fk["structuredContent"]["room"]["room_id"] != rid1
        assert fk["structuredContent"]["room"]["title"] == "Audit Fork"
    finally:
        orch.close()
        log.close()


def test_e2e_steer_seat_reconcile_non_daemon_and_eventlog_live_reattach(tmp_path):
    log, orch, server = _make_server(tmp_path)
    try:
        room = log.create_room(title="Steer", workspace_path=str(tmp_path), seat_configs=_make_seats())
        rid = room["room_id"]

        # 4e. steer_seat normalizes @pi and routes to Pi adapter.
        pi_seats = [s for s in _make_seats() if s["handle"] == "pi"]
        run = log.create_run(room_id=rid, round_id="rnd_1", mode="chat", prompt_preview="p", seat_configs=pi_seats)
        with orch._run_lock:
            orch._active_seats[f"{run['run_id']}:pi"] = {
                "provider": "pi", "run_id": run["run_id"], "room_id": rid, "seat_handle": "pi"
            }
        steered = _call_tool(server, "concile_app_dispatch", {
            "action": "steer_seat",
            "room_id": rid,
            "seat_handle": "@pi",
            "run_id": run["run_id"],
            "prompt": "focus on tests",
        })
        assert not steered.get("isError")
        assert orch.pi.steers[-1]["text"] == "focus on tests"

        # 4f. Crashed non-daemon goal in waiting_approval reconciles instead of staying wedged forever.
        g_wait = orch.ledger.create_goal(room_id=rid, seat_handle="antigravity", provider="antigravity", objective="Crash test")
        orch.ledger.transition_goal(g_wait["goal_id"], status="waiting_approval")
        reconciled = orch.reconcile_goals()
        assert any(r["goal_id"] == g_wait["goal_id"] for r in reconciled["reconciled"])
        assert orch.ledger.get_goal(g_wait["goal_id"])["status"] == "needs_reconcile"

        # 4g. EventLog.update_run_seat re-attaches if evicted from _live_runs.
        with log._live_lock:
            log._live_runs.pop(run["run_id"], None)
        log.update_run_seat(run["run_id"], "pi", {"partial_text": "reattached delta"})
        log.flush_live_states()
        loaded = log.get_run(run["run_id"])
        assert loaded["seat_states"]["pi"]["partial_text"] == "reattached delta"

        # 4h. reap_orphaned_runs reaps dead-PID runs with localized message.
        with log._write() as conn:
            conn.execute("UPDATE runs SET owner_pid = 99999999 WHERE run_id = ?", (run["run_id"],))
        log.set_locale("en")
        reaped = log.reap_orphaned_runs()
        assert reaped >= 1
        reaped_run = log.get_run(run["run_id"])
        assert "restart" in reaped_run["seat_states"]["pi"]["error"].lower()
    finally:
        orch.close()
        log.close()


# ---------------------------------------------------------------------------
# 5. Provider Adapters & Security / Redaction Guards
# ---------------------------------------------------------------------------

def test_e2e_redaction_session_detection_and_adapter_guards(tmp_path, monkeypatch):
    # 5a. Session-not-found detection avoids auth false positives and catches "was not found".
    assert is_session_not_found_error("Authentication failed: session expired, please login (401)") is False
    assert is_session_not_found_error("Session thr_abc123 was not found", expected_session_id="thr_abc123") is True
    assert is_session_not_found_error("Thread thr_abc123 does not exist", expected_session_id="thr_abc123") is True

    # 5b. redact_text redacts secrets and does NOT retain raw secrets in _redact_memo.
    secret_tok = "sk-ant-api03-SECRETTOKEN1234567890abcdef"
    redacted = redact_text(f"Authorization: Bearer {secret_tok}")
    assert secret_tok not in redacted
    assert not any(secret_tok in k for k in list(_redact_memo.keys()))

    # 5c. CodexAdapter.cancel() handles room_id containing ':' via rsplit(":", 1).
    cdx = CodexAdapter()
    cancelled_turns: List[str] = []
    cdx.register_active_turn(room_id="room:with:colons", seat_handle="codex", run_id="r1", thread_id="t1", turn_id="u1")
    monkeypatch.setattr(cdx._client, "interrupt_turn", lambda tid, uid: (cancelled_turns.append(f"{tid}:{uid}"), True)[1])
    assert cdx.cancel("room:with:colons:codex") is True
    assert cancelled_turns == ["t1:u1"]

    # 5d. CodexAppServerClient /compact fails fast on explicit empty items=[] (no 120s hang).
    client = CodexAppServerClient(codex_bin="/bin/true")
    monkeypatch.setattr(client, "connect", lambda: "codex_app_server_stdio")

    def _compact_req(method, params, timeout):
        if method == "thread/resume":
            return {"thread": {"id": "th_fast", "turns": []}}
        assert method == "thread/compact/start"
        client._handle_incoming({"method": "turn/started", "params": {"threadId": "th_fast", "turn": {"id": "t_new"}}})
        client._handle_incoming({"method": "turn/completed", "params": {"threadId": "th_fast", "turn": {"id": "t_new", "status": "completed", "items": []}}})
        return {}

    monkeypatch.setattr(client, "_request", _compact_req)
    t0 = time.monotonic()
    with pytest.raises(Exception):
        client.run_turn("", sandbox="danger-full-access", thread_id="th_fast", slash_command={"name": "compact"})
    assert time.monotonic() - t0 < 5.0

    # 5e. PiAdapter.steer refuses idle warm clients when no active turn exists.
    pi = PiAdapter(pi_bin="/bin/true")
    pi._warm_clients["idle_key"] = object()  # type: ignore[assignment]
    with pytest.raises(RuntimeError):
        pi.steer("hello", run_key="idle_key")

    # 5f. HermesAdapter.list_native_schedules rejects malformed non-dict schedule cleanly (ValueError, not AttributeError).
    hhome = tmp_path / "hermes_home"
    (hhome / "cron").mkdir(parents=True)
    (hhome / "cron" / "jobs.json").write_text(json.dumps({"jobs": [{"id": "j1", "schedule": "bad_string"}]}), encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(hhome))
    with pytest.raises(ValueError, match="Unrecognized Hermes schedule timing"):
        HermesAdapter().list_native_schedules(room_id="room_1", seat_handle="hermes")

    # 5g. ClaudeCodeAdapter ignores empty add_dirs entries (blocks CWD leak).
    cl_argv_file = tmp_path / "cl_argv.json"
    fake_cl = _write_exec(
        tmp_path / "fake_claude_dirs",
        f"""
import json, sys
from pathlib import Path
Path({str(cl_argv_file)!r}).write_text(json.dumps(sys.argv[1:]), encoding="utf-8")
print(json.dumps({{"type": "system", "subtype": "init", "session_id": "cl_s1", "model": "claude-sonnet-4-5"}}), flush=True)
print(json.dumps({{"type": "result", "subtype": "success", "session_id": "cl_s1", "result": "ok"}}), flush=True)
""",
    )
    cl = ClaudeCodeAdapter(claude_bin=fake_cl)
    cl.run_turn("hi", workspace_path=str(tmp_path), access_mode="read-only", add_dirs=["", "   ", str(tmp_path)], timeout=10)
    cl_argv = json.loads(cl_argv_file.read_text(encoding="utf-8"))
    assert cl_argv.count("--add-dir") == 1

    # 5h. AgyAdapter.run_warm_turn detects SessionResumeError and redacts secrets in errors.
    fake_agy = _write_exec(
        tmp_path / "fake_agy_warm_err",
        """
import json, sys
for raw in sys.stdin:
    if not raw.strip():
        continue
    print(json.dumps({
        "event": "result",
        "result": {"status": "ERROR", "error": "Session agy_dead_1 was not found (Bearer sk-ant-api03-SECRETTOKEN1234567890abcdef)"}
    }), flush=True)
    sys.exit(1)
""",
    )
    agy = AgyAdapter(agy_bin=fake_agy, brain_root=tmp_path / "brain")
    with pytest.raises(SessionResumeError) as exc_info:
        agy.run_warm_turn(
            "hi",
            session_key="s_err",
            workspace_path=str(tmp_path),
            access_mode="turbo",
            conversation_id="agy_dead_1",
            timeout=10,
        )
    assert "SECRETTOKEN" not in str(exc_info.value)

    # 5i. AcpClient reuses live open sessions without calling session/load or session/new when loadSession=False.
    fake_acp = _write_exec(
        tmp_path / "fake_acp_warm",
        """
import json, sys
new_count = 0
for raw in sys.stdin:
    line = raw.strip()
    if not line:
        continue
    msg = json.loads(line)
    mid = msg.get("id")
    m = msg.get("method")
    if m == "initialize":
        print(json.dumps({"jsonrpc": "2.0", "id": mid, "result": {"protocolVersion": 1, "agentCapabilities": {"loadSession": False}}}), flush=True)
    elif m == "session/new":
        new_count += 1
        print(json.dumps({"jsonrpc": "2.0", "id": mid, "result": {"sessionId": f"sess_{new_count}"}}), flush=True)
    elif m == "session/prompt":
        sid = msg["params"]["sessionId"]
        print(json.dumps({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": sid, "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": f"ok:{sid}:{new_count}"}}}}), flush=True)
        print(json.dumps({"jsonrpc": "2.0", "id": mid, "result": {"stopReason": "end_turn"}}), flush=True)
""",
    )
    acp_client = AcpClient(command=[fake_acp], provider_id="acp")
    try:
        r1 = acp_client.run_turn("turn 1", workspace_path=str(tmp_path), access_mode="full-access", timeout=10)
        r2 = acp_client.run_turn("turn 2", workspace_path=str(tmp_path), session_id=r1["session_id"], access_mode="full-access", timeout=10)
        assert r1["session_id"] == "sess_1"
        assert r2["session_id"] == "sess_1"
        assert r2["session_recreated"] is False
        assert r2["response"] == "ok:sess_1:1"
    finally:
        acp_client.close()


# ---------------------------------------------------------------------------
# 6. End-to-End Stop / Cancellation & /goal Pre-Dispatch Rejection Contracts
# ---------------------------------------------------------------------------

def test_e2e_stop_codex_app_server_and_exec_fallback(tmp_path, monkeypatch):
    # 6a. CodexAppServerClient pre-mutating hook aborts BEFORE `turn/start` is sent.
    client = CodexAppServerClient(codex_bin="/bin/true")
    monkeypatch.setattr(client, "connect", lambda: "codex_app_server_stdio")
    rpc_methods: List[str] = []

    def _pre_cancel_req(method, params, timeout=25.0):
        rpc_methods.append(method)
        if method == "thread/start":
            return {"thread": {"id": "th_pre"}, "model": "gpt-5"}
        raise AssertionError(f"Unexpected RPC after cancel: {method}")

    monkeypatch.setattr(client, "_request", _pre_cancel_req)
    with pytest.raises(TurnCancelledError):
        client.run_turn(
            "hi",
            sandbox="danger-full-access",
            on_mutating_send=lambda _m: (_ for _ in ()).throw(TurnCancelledError("stopped pre-send")),
        )
    assert "turn/start" not in rpc_methods

    # 6b. CodexAppServerClient stalled `turn/interrupt` escapes after grace window (never hangs 10-30 min).
    client2 = CodexAppServerClient(codex_bin="/bin/true")
    client2._stop_grace_seconds = 0.5
    monkeypatch.setattr(client2, "connect", lambda: "codex_app_server_stdio")
    interrupted: List[tuple[str, str]] = []
    cancel_flag = [False]

    def _stall_req(method, params, timeout=25.0):
        if method == "thread/start":
            return {"thread": {"id": "th_stall"}, "model": "gpt-5"}
        if method == "turn/start":
            return {"turn": {"id": "turn_stall_1"}}
        return {}

    monkeypatch.setattr(client2, "_request", _stall_req)
    monkeypatch.setattr(client2, "interrupt_turn", lambda tid, uid: (interrupted.append((tid, uid)), True)[1])

    def _trigger_stop() -> None:
        time.sleep(0.1)
        cancel_flag[0] = True

    threading.Thread(target=_trigger_stop, daemon=True).start()
    t0 = time.monotonic()
    with pytest.raises(TurnCancelledError) as exc_stall:
        client2.run_turn(
            "long task",
            sandbox="danger-full-access",
            timeout=60,
            idle_timeout=60,
            cancellation_requested=lambda: cancel_flag[0],
        )
    assert time.monotonic() - t0 < 4.0
    assert ("th_stall", "turn_stall_1") in interrupted
    assert getattr(exc_stall.value, "outcome_unknown", False) is True

    # 6c. CodexAppServerClient `/compact` honours cancellation cleanly.
    client3 = CodexAppServerClient(codex_bin="/bin/true")
    client3._stop_grace_seconds = 0.4
    monkeypatch.setattr(client3, "connect", lambda: "codex_app_server_stdio")
    comp_flag = [False]

    def _compact_stall_req(method, params, timeout=25.0):
        if method == "thread/resume":
            return {"thread": {"id": "th_comp", "turns": []}}
        if method == "thread/compact/start":
            client3._handle_incoming({"method": "turn/started", "params": {"threadId": "th_comp", "turn": {"id": "tc_1"}}})
            return {}
        return {}

    monkeypatch.setattr(client3, "_request", _compact_stall_req)
    monkeypatch.setattr(client3, "interrupt_turn", lambda _tid, _uid: True)
    threading.Timer(0.1, lambda: comp_flag.__setitem__(0, True)).start()
    t_c = time.monotonic()
    with pytest.raises(TurnCancelledError):
        client3.run_turn(
            "",
            sandbox="danger-full-access",
            thread_id="th_comp",
            slash_command={"name": "compact"},
            cancellation_requested=lambda: comp_flag[0],
        )
    assert time.monotonic() - t_c < 4.0

    # 6d. Codex `exec` fallback is cancellable via `CodexAdapter.cancel(...)`.
    fake_codex = _write_exec(
        tmp_path / "fake_codex_exec_sleep",
        """
import sys, time
sys.stdin.read()
time.sleep(30)
""",
    )
    cdx = CodexAdapter(codex_bin=fake_codex, prefer_app_server=False)
    try:
        err_box: List[BaseException] = []
        cancel_exec = [False]

        def _run_exec_turn() -> None:
            try:
                cdx.run_turn(
                    "sleep forever",
                    room_id="room_ex",
                    seat_handle="codex",
                    run_id="run_ex",
                    thread_id="th_exec_1",
                    workspace_path=str(tmp_path),
                    access_mode="full-access",
                    timeout=30,
                    on_session_bound=lambda _t, _tr: None,
                    on_mutating_send=lambda _m: None,
                    cancellation_requested=lambda: cancel_exec[0],
                )
            except BaseException as exc:
                err_box.append(exc)

        th = threading.Thread(target=_run_exec_turn, daemon=True)
        th.start()
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline and "room_ex:codex" not in cdx._active_exec_procs:
            time.sleep(0.05)
        assert "room_ex:codex" in cdx._active_exec_procs
        cancel_exec[0] = True
        assert cdx.cancel("room_ex:codex") is True
        th.join(timeout=4.0)
        assert not th.is_alive()
        assert err_box and isinstance(err_box[0], TurnCancelledError)
    finally:
        cdx.close()


def test_e2e_stop_agy_warm_acp_startup_and_pi_hung_abort(tmp_path):
    # 6e. AGY warm stream stops promptly via `AgyAdapter.cancel(run_key)` even when silent.
    fake_agy = _write_exec(
        tmp_path / "fake_agy_warm_hang",
        """
import sys, time
for raw in sys.stdin:
    if raw.strip():
        time.sleep(30)
""",
    )
    agy = AgyAdapter(agy_bin=fake_agy, brain_root=tmp_path / "brain_stop")
    try:
        agy_err: List[BaseException] = []

        def _run_agy() -> None:
            try:
                agy.run_warm_turn(
                    "wait forever",
                    session_key="s_hang",
                    run_key="room_a:antigravity",
                    workspace_path=str(tmp_path),
                    access_mode="turbo",
                    timeout=30,
                    idle_timeout=30,
                )
            except BaseException as exc:
                agy_err.append(exc)

        th_agy = threading.Thread(target=_run_agy, daemon=True)
        th_agy.start()
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline and "room_a:antigravity" not in agy._active_procs:
            time.sleep(0.05)
        assert "room_a:antigravity" in agy._active_procs
        t0 = time.monotonic()
        assert agy.cancel("room_a:antigravity") is True
        th_agy.join(timeout=4.0)
        assert not th_agy.is_alive()
        assert time.monotonic() - t0 < 3.5
        assert agy_err and isinstance(agy_err[0], TurnCancelledError)
    finally:
        agy.close()

    # 6f. ACP startup hang during `initialize` stops immediately via lock-free `abort_connect()`.
    fake_acp_hang = _write_exec(
        tmp_path / "fake_acp_init_hang",
        """
import sys, time
sys.stdin.readline()
time.sleep(30)
""",
    )
    acp = AcpAdapter(command=[fake_acp_hang], provider_id="acp")
    try:
        acp_err: List[BaseException] = []

        def _run_acp() -> None:
            try:
                acp.run_turn(
                    "never initialized",
                    run_key="room_acp:acp",
                    workspace_path=str(tmp_path),
                    access_mode="full-access",
                    timeout=30,
                )
            except BaseException as exc:
                acp_err.append(exc)

        th_acp = threading.Thread(target=_run_acp, daemon=True)
        th_acp.start()
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline and "room_acp:acp" not in acp._active_sessions:
            time.sleep(0.05)
        time.sleep(0.15)  # allow subprocess spawn and `initialize` wait to start
        t1 = time.monotonic()
        assert acp.cancel("room_acp:acp") is True
        th_acp.join(timeout=4.0)
        assert not th_acp.is_alive()
        assert time.monotonic() - t1 < 3.5
        assert acp_err and isinstance(acp_err[0], TurnCancelledError)
    finally:
        acp.close()

    # 6g. Pi RPC hangs after ACKing `abort` -> grace window kills process & raises TurnCancelledError.
    fake_pi_hang = _write_exec(
        tmp_path / "fake_pi_abort_hang",
        """
import json, sys, time
for raw in sys.stdin:
    line = raw.strip()
    if not line:
        continue
    msg = json.loads(line)
    mid = msg.get("id")
    t = msg.get("type")
    if t == "get_state":
        print(json.dumps({"id": mid, "type": "response", "command": "get_state", "success": True, "data": {"sessionId": "pi_s1", "sessionFile": "", "thinkingLevel": "medium", "model": {"id": "m1", "provider": "p"}}}), flush=True)
    elif t == "prompt":
        print(json.dumps({"id": mid, "type": "response", "command": "prompt", "success": True, "data": {"disposition": "started"}}), flush=True)
    elif t == "abort":
        # ACK abort but intentionally never emit `agent_settled`!
        print(json.dumps({"id": mid, "type": "response", "command": "abort", "success": True, "data": {}}), flush=True)
        time.sleep(30)
""",
    )
    pi = PiAdapter(pi_bin=fake_pi_hang)
    try:
        pi_err: List[BaseException] = []

        def _run_pi() -> None:
            try:
                pi.run_turn(
                    "hang after abort",
                    run_key="room_pi:pi",
                    workspace_path=str(tmp_path),
                    access_mode="full-access",
                    timeout=30,
                    idle_timeout=30,
                )
            except BaseException as exc:
                pi_err.append(exc)

        th_pi = threading.Thread(target=_run_pi, daemon=True)
        th_pi.start()
        deadline = time.monotonic() + 4.0
        while time.monotonic() < deadline:
            with pi._clients_lock:
                c = pi._active_by_run_key.get("room_pi:pi")
            if c is not None and c._active_tracker is not None:
                c._abort_grace_seconds = 0.4
                break
            time.sleep(0.05)
        t2 = time.monotonic()
        assert pi.cancel("room_pi:pi") is True
        th_pi.join(timeout=5.0)
        assert not th_pi.is_alive()
        assert time.monotonic() - t2 < 4.0
        assert pi_err and isinstance(pi_err[0], TurnCancelledError)
    finally:
        pi.close()


def test_e2e_stop_server_paths_orphaned_reap_and_goal_rejection_status(tmp_path):
    class _BlockingCancelProvider(_StubProvider):
        def __init__(self, name: str) -> None:
            super().__init__(name=name)
            self.started = threading.Event()
            self.cancelled = threading.Event()
            self.release = threading.Event()

        def reset_sync(self) -> None:
            self.started.clear()
            self.cancelled.clear()
            self.release.clear()

        def run_turn(self, prompt: str, **kwargs: Any) -> Dict[str, Any]:
            self.started.set()
            cb = kwargs.get("cancellation_requested")
            deadline = time.monotonic() + 10.0
            while time.monotonic() < deadline:
                if self.cancelled.is_set() or (cb is not None and cb()):
                    raise TurnCancelledError(f"{self.name} cancelled by Stop")
                if self.release.wait(timeout=0.05):
                    break
            return super().run_turn(prompt, **kwargs)

        def cancel(self, _run_key: str) -> bool:
            self.cancelled.set()
            return True

    log = EventLog(db_path=tmp_path / "concile.db")
    cdx = _BlockingCancelProvider("codex")
    agy = _BlockingCancelProvider("antigravity")
    orch = ConcileOrchestrator(
        event_log=log,
        agy=agy,
        codex=cdx,
        claude=_StubProvider("claude"),
        hermes=_StubProvider("hermes"),
        pi=_StubProvider("pi"),
        opencode=_StubProvider("opencode"),
        acp=_StubProvider("acp"),
        hermes_acp=_StubProvider("hermes_acp"),
    )
    server = srv.ConcileServer(orchestrator=orch)
    try:
        seats = [
            {"handle": "codex", "provider": "codex", "label": "Codex", "model": "codex-m1", "effort": "high", "access_mode": "read-only", "enabled": True},
            {"handle": "antigravity", "provider": "antigravity", "label": "AGY", "model": "antigravity-m1", "effort": "high", "access_mode": "read-only", "enabled": True},
        ]
        # Allow read-only on our blocking stubs
        room = log.create_room(title="StopRoom", workspace_path=str(tmp_path), seat_configs=seats)
        rid = room["room_id"]

        # 6h. UI Stop with empty string `run_id=""` MUST cancel the active room run (never silent no-op!).
        sent = _call_tool(server, "concile_app_dispatch", {"action": "send", "room_id": rid, "prompt": "analyze both", "wait_seconds": 0})
        assert not sent.get("isError")
        run_id_1 = sent["structuredContent"]["run_id"]
        assert cdx.started.wait(timeout=3.0)
        assert agy.started.wait(timeout=3.0)
        stopped = _call_tool(server, "concile_app_dispatch", {"action": "stop_run", "room_id": rid, "run_id": ""})
        assert not stopped.get("isError")
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and (log.get_run(run_id_1) or {}).get("status") == "running":
            time.sleep(0.05)
        r1 = log.get_run(run_id_1)
        assert r1 is not None and r1["status"] == "cancelled"
        assert r1["seat_states"]["codex"]["status"] == "cancelled"
        assert r1["seat_states"]["antigravity"]["status"] == "cancelled"

        # 6i. Per-seat live-card Stop cancels ONLY `@codex` while `@antigravity` completes!
        cdx.reset_sync()
        agy.reset_sync()
        sent2 = _call_tool(server, "concile_app_dispatch", {"action": "send", "room_id": rid, "prompt": "second round", "wait_seconds": 0})
        run_id_2 = sent2["structuredContent"]["run_id"]
        assert cdx.started.wait(timeout=3.0)
        assert agy.started.wait(timeout=3.0)
        stop_one = _call_tool(server, "concile_app_dispatch", {
            "action": "stop_run", "room_id": rid, "run_id": run_id_2, "seat_handle": "codex"
        })
        assert not stop_one.get("isError")
        agy.release.set()
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and (log.get_run(run_id_2) or {}).get("status") == "running":
            time.sleep(0.05)
        r2 = log.get_run(run_id_2)
        assert r2 is not None and r2["status"] != "running"
        assert r2["seat_states"]["codex"]["status"] == "cancelled"
        assert r2["seat_states"]["antigravity"]["status"] == "completed"

        # 6j. Orphaned wedged `running` DB row with no live thread is reaped directly to `cancelled` on Stop.
        orphan = log.create_run(room_id=rid, round_id="rnd_orph", mode="chat", prompt_preview="stuck", seat_configs=seats)
        log.update_run_seat(orphan["run_id"], "codex", {"status": "streaming", "partial_text": "halfway"})
        log.update_run_seat(orphan["run_id"], "antigravity", {"status": "running"})
        log.flush_live_states()
        stop_orph = _call_tool(server, "concile_app_dispatch", {"action": "stop_run", "room_id": rid, "run_id": orphan["run_id"]})
        assert not stop_orph.get("isError")
        orph_after = log.get_run(orphan["run_id"])
        assert orph_after is not None and orph_after["status"] == "cancelled"
        assert orph_after["seat_states"]["codex"]["status"] == "cancelled"
        assert orph_after["seat_states"]["antigravity"]["status"] == "cancelled"

        # 6k. `/goal` pre-dispatch rejection marks `request_dedup` as `failed` (NOT `outcome_unknown`!).
        bad_goal = _call_tool(server, "concile_app_dispatch", {
            "action": "send",
            "room_id": rid,
            "prompt": "/goal clear extra words",
            "client_request_id": "req_goal_reject_1",
        })
        assert bad_goal.get("isError") is True
        assert bad_goal["structuredContent"]["request_status"] == "failed"
        with log._read() as conn:
            dedup_row = conn.execute(
                "SELECT status FROM request_dedup WHERE client_request_id = ?", ("req_goal_reject_1",)
            ).fetchone()
        assert dedup_row is not None and dedup_row["status"] == "failed"
    finally:
        orch.close()
        log.close()


# ---------------------------------------------------------------------------
# 7. UI Bundle & Source Contract Verification
# ---------------------------------------------------------------------------

def test_e2e_ui_bundle_and_contract_fixes():
    ui_ts_all = "\n".join(
        p.read_text(encoding="utf-8")
        for p in sorted((ROOT / "ui" / "src").glob("*.ts"))
    )
    i18n_ts = (ROOT / "ui" / "src" / "i18n.ts").read_text(encoding="utf-8")
    styles_css = (ROOT / "ui" / "src" / "styles.css").read_text(encoding="utf-8")
    dist_html = (ROOT / "ui" / "dist" / "concile.html").read_text(encoding="utf-8")

    # Sticky action error separation, dismissible banner, sticky Stop state, honest /goal preview, safe crypto, steer_seat.
    for marker in (
        "statusErrorSource",
        "safeRandomUuid",
        "safeDigestHex",
        "action: 'steer_seat'",
        "isBgRoomAction",
        "isConfirmedRewindEvent",
        "prov-hermes_acp",
        "banner-close",
        "stoppingRooms",
        "stoppingSeats",
        "run_id: refs.runId",
        "singleSeatHint",
        "requires_single_seat",
    ):
        assert marker in ui_ts_all, f"Missing UI fix marker in ui/src/*.ts: {marker}"

    # No hardcoded personal home path in i18n placeholders or built UI bundle.
    assert not re.search(r"/Users/[^/]+/", i18n_ts)

    # Styles include hermes_acp and banner-close styling.
    assert ".prov-hermes_acp" in styles_css
    assert ".banner-close" in styles_css

    # Built HTML bundle contains the updated UI fixes (non-minified string/CSS markers).
    for dist_marker in ("steer_seat", "prov-hermes_acp", "banner-close", "requires_single_seat"):
        assert dist_marker in dist_html, f"Missing built UI marker in dist/concile.html: {dist_marker}"
    assert not re.search(r"/Users/[^/]+/", dist_html)
