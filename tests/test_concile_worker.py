"""Multi-process & transport tests for Concile's private UDS worker and D6 HTTP auth (Slice B.3)."""

from __future__ import annotations

import concurrent.futures
import http.client
import json
import os
import socket
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import concile_server
from concile.event_log import EventLog
from concile.orchestrator import ConcileOrchestrator
from concile.worker import (
    WORKER_PROTOCOL_VERSION,
    WorkerAlreadyRunningError,
    WorkerClient,
    WorkerIncompatibleError,
    WorkerServer,
    assert_no_live_worker,
    ensure_worker_running,
)


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def test_worker_single_owner_concurrent_startup_handshake_and_standalone_guard(tmp_path):
    data_dir = tmp_path / "data"
    data_dir.mkdir()

    # Race TWO concurrent `ensure_worker_running` startups on the same canonical data_dir
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(ensure_worker_running, data_dir, start_timeout=10.0)
        f2 = pool.submit(ensure_worker_running, data_dir, start_timeout=10.0)
        meta1 = f1.result()
        meta2 = f2.result()

    try:
        assert meta1["pid"] == meta2["pid"]
        assert meta1["worker_id"] == meta2["worker_id"]
        assert Path(meta1["data_dir"]) == data_dir.resolve()

        # Verify private 0700 run dir and 0600 socket permissions
        run_dir = data_dir / "run"
        assert stat.S_IMODE(run_dir.stat().st_mode) == 0o700
        sock_path = Path(meta1["socket_path"])
        assert sock_path.exists()
        assert stat.S_IMODE(sock_path.stat().st_mode) == 0o600

        # Valid client handshake + status
        client = WorkerClient(data_dir)
        status = client.call("worker/status", {})
        assert status["ok"] is True
        assert status["pid"] == meta1["pid"]
        assert status["protocol_version"] == WORKER_PROTOCOL_VERSION
        pool = status["session_pool"]  # 3J: sizes and evictions of the session pool
        assert pool["closed"] is False and pool["sessions"] == 0 and pool["adapters"] >= 8
        assert set(pool["evictions"]) == {"ttl", "lru", "budget", "config", "dead", "discarded"}

        # Wrong data_dir in handshake MUST be rejected!
        wrong_dir = tmp_path / "other_data"
        wrong_dir.mkdir()
        with pytest.raises(WorkerIncompatibleError, match="data_dir"):
            client.handshake(expected_data_dir=wrong_dir)

        # Incompatible protocol_version MUST be rejected WITHOUT killing the live worker!
        with pytest.raises(WorkerIncompatibleError, match="protocol|version"):
            client.handshake(expected_protocol_version=WORKER_PROTOCOL_VERSION + 99)
        assert client.call("worker/status", {})["pid"] == meta1["pid"]

        # `--standalone` MUST refuse to bypass a live worker on the same data_dir!
        with pytest.raises(WorkerAlreadyRunningError):
            assert_no_live_worker(data_dir)

        # MCP proxy via stdio (`concile_server.py --data-dir <dir>`) transparently talks to the SAME worker!
        proc = subprocess.Popen(
            [sys.executable, str(Path(__file__).resolve().parents[1] / "concile_server.py"), "--data-dir", str(data_dir)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            assert proc.stdin and proc.stdout
            proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}) + "\n")
            proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}) + "\n")
            proc.stdin.flush()
            r1 = json.loads(proc.stdout.readline())
            r2 = json.loads(proc.stdout.readline())
            assert r1["result"]["serverInfo"]["name"] == "concile"
            assert {t["name"] for t in r2["result"]["tools"]} == {
                "concile_open",
                "concile_app_state",
                "concile_app_catalog",
                "concile_app_dispatch",
            }
        finally:
            proc.terminate()
            proc.wait(timeout=5)
    finally:
        # Cleanly stop the test worker
        try:
            WorkerClient(data_dir).call("worker/shutdown", {})
        except Exception:  # noqa: BLE001, S110 - optional probe/cleanup in a test helper; absence is the result
            pass


def test_worker_drain_blocks_new_dispatches_and_reports_active_run(tmp_path):
    class _SlowAgy:
        def __init__(self):
            self.started = threading.Event()
            self.release = threading.Event()
        def is_available(self): return True
        def list_models(self, force_refresh=False): return []
        def cancel(self, key): self.release.set(); return True
        def run_turn(self, prompt, **kw):
            self.started.set()
            self.release.wait(5)
            return {"transport": "agy_stream_json", "thread_id": "t1", "model": "gemini-4-neon", "effort": "high", "thinking": "", "response": "done"}

    data_dir = tmp_path / "drain_data"
    data_dir.mkdir()
    log = EventLog(db_path=data_dir / "concile.db")
    agy = _SlowAgy()
    orch = ConcileOrchestrator(event_log=log, agy=agy)
    srv = concile_server.ConcileServer(orch)
    worker = WorkerServer(data_dir=data_dir, server=srv)
    worker.start_background()
    try:
        room = log.ensure_room(title="Drain Room", workspace_path=str(tmp_path), seat_configs=[
            {"handle": "antigravity", "provider": "antigravity", "enabled": True, "access_mode": "full-access"}])
        rid = room["room_id"]
        client = WorkerClient(data_dir)
        disp = client.call(
            "tools/call",
            {"name": "concile_app_dispatch", "arguments": {"action": "send", "room_id": rid, "prompt": "@antigravity slow job"}},
        )
        run_id = disp["structuredContent"]["run_id"]
        assert agy.started.wait(3)

        # Call `worker/drain`: marks draining=True and reports the active run
        drained = client.call("worker/drain", {})
        assert drained["draining"] is True
        assert drained["active_run_count"] == 1
        assert any(r["run_id"] == run_id for r in drained["active_runs"])
        refused = client.call("worker/shutdown", {})
        assert refused["draining"] and not refused["stopping"]
        assert refused["active_run_count"] == 1

        # New mutating dispatches MUST be rejected while draining!
        blocked = client.call(
            "tools/call",
            {"name": "concile_app_dispatch", "arguments": {"action": "send", "room_id": rid, "prompt": "@antigravity blocked"}},
        )
        assert blocked["isError"] is True
        assert blocked["structuredContent"]["error"]

        # Existing active run finishes cleanly
        agy.release.set()
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            st = client.call("worker/status", {})
            if not st["active_runs"]:
                break
            time.sleep(0.05)
        assert client.call("worker/status", {})["active_run_count"] == 0
        assert client.call("worker/shutdown", {})["stopping"]
    finally:
        worker.stop()
        orch.close()
        log.close()


def test_http_d6_public_shell_uds_capability_exchange_origin_and_boot_session_boundary(tmp_path, monkeypatch):
    html = tmp_path / "concile.html"
    html.write_text("<!doctype html><html><body>Public Shell Only</body></html>", encoding="utf-8")
    monkeypatch.setenv("CONCILE_APP_HTML", str(html))

    data_dir = tmp_path / "http_auth_data"
    data_dir.mkdir()
    log = EventLog(db_path=data_dir / "concile.db")
    orch = ConcileOrchestrator(event_log=log)
    srv = concile_server.ConcileServer(orch)
    port = _free_port()
    other_port = _free_port()
    worker = WorkerServer(data_dir=data_dir, server=srv, http_host="127.0.0.1", http_port=port)
    worker.start_background()
    try:
        # 1. Public GET / returns HTML shell with ETag and ZERO credentials/project data
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        conn.request("GET", "/", headers={"Host": f"127.0.0.1:{port}"})
        r_html = conn.getresponse()
        body = r_html.read().decode("utf-8")
        assert r_html.status == 200
        assert "Public Shell Only" in body
        assert "concile_session" not in body
        assert r_html.getheader("ETag")

        # 2. Unauthenticated POST /api/tool MUST return 401!
        tool_body = json.dumps({"name": "concile_app_state", "arguments": {}})
        conn.request(
            "POST",
            "/api/tool",
            body=tool_body,
            headers={
                "Host": f"127.0.0.1:{port}",
                "Origin": f"http://127.0.0.1:{port}",
                "Content-Type": "application/json",
            },
        )
        r_unauth = conn.getresponse()
        r_unauth.read()
        assert r_unauth.status == 401

        # 3. Mint one-time capability ONLY via private UDS
        uds = WorkerClient(data_dir)
        minted = uds.call("auth/mint_capability", {"ttl_seconds": 30.0})
        cap = minted["capability"]
        assert cap and len(cap) >= 24

        # 4. Foreign loopback port Origin MUST be rejected with 403 even with valid capability!
        conn2 = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        conn2.request(
            "POST",
            "/api/session/exchange",
            body=json.dumps({"capability": cap}),
            headers={
                "Host": f"127.0.0.1:{port}",
                "Origin": f"http://127.0.0.1:{other_port}",
                "Content-Type": "application/json",
            },
        )
        r_foreign = conn2.getresponse()
        r_foreign.read()
        assert r_foreign.status == 403
        conn2.close()

        # 5. Exchange capability with exact loopback Host & Origin -> 200 + HttpOnly SameSite=Strict cookie + no-store
        conn.request(
            "POST",
            "/api/session/exchange",
            body=json.dumps({"capability": cap}),
            headers={
                "Host": f"127.0.0.1:{port}",
                "Origin": f"http://127.0.0.1:{port}",
                "Content-Type": "application/json",
            },
        )
        r_ex = conn.getresponse()
        ex_data = json.loads(r_ex.read().decode("utf-8"))
        assert r_ex.status == 200
        assert ex_data["ok"] is True
        assert "no-store" in (r_ex.getheader("Cache-Control") or "")
        set_cookie = r_ex.getheader("Set-Cookie") or ""
        assert f"concile_session_{port}=" in set_cookie
        assert "HttpOnly" in set_cookie and "SameSite=Strict" in set_cookie
        cookie_kv = set_cookie.split(";", 1)[0]

        # 6. Reusing the SAME one-time capability MUST fail with 401!
        conn.request(
            "POST",
            "/api/session/exchange",
            body=json.dumps({"capability": cap}),
            headers={
                "Host": f"127.0.0.1:{port}",
                "Origin": f"http://127.0.0.1:{port}",
                "Content-Type": "application/json",
            },
        )
        r_replay = conn.getresponse()
        r_replay.read()
        assert r_replay.status == 401

        # 7. Authenticated POST /api/tool with worker-bound session cookie succeeds (200 + no-store)
        conn.request(
            "POST",
            "/api/tool",
            body=tool_body,
            headers={
                "Host": f"127.0.0.1:{port}",
                "Origin": f"http://127.0.0.1:{port}",
                "Content-Type": "application/json",
                "Cookie": cookie_kv,
                "X-Concile-Proof": ex_data["session_proof"],
            },
        )
        r_ok = conn.getresponse()
        ok_data = json.loads(r_ok.read().decode("utf-8"))
        assert r_ok.status == 200
        assert "no-store" in (r_ok.getheader("Cache-Control") or "")
        assert ok_data["structuredContent"]["room"]["room_id"]

        # 8. Simulate worker restart (new boot_id) -> old session cookie MUST fail with 401!
        srv.session_manager.rotate_boot_id()
        conn.request(
            "POST",
            "/api/tool",
            body=tool_body,
            headers={
                "Host": f"127.0.0.1:{port}",
                "Origin": f"http://127.0.0.1:{port}",
                "Content-Type": "application/json",
                "Cookie": cookie_kv,
                "X-Concile-Proof": ex_data["session_proof"],
            },
        )
        r_stale = conn.getresponse()
        r_stale.read()
        assert r_stale.status == 401
        conn.close()
    finally:
        worker.stop()
        orch.close()
        log.close()


def test_mcp_worker_compatibility_checked_on_actual_dispatch(tmp_path):
    log = EventLog(tmp_path / "concile.db")
    orch = ConcileOrchestrator(event_log=log)
    worker = WorkerServer(tmp_path, concile_server.ConcileServer(orch))
    worker.start_background()
    try:
        client = WorkerClient(tmp_path)
        client.handshake()
        worker.protocol_version += 1
        with pytest.raises(WorkerIncompatibleError):
            client.call("tools/call", {"name": "concile_app_dispatch", "arguments": {"action": "create_room"}})
        assert not log.list_rooms()
    finally:
        worker.stop()
        orch.close()


def test_standalone_holds_owner_lock_for_whole_session(tmp_path, monkeypatch):
    def while_serving(handler):
        with pytest.raises(WorkerAlreadyRunningError):
            concile_server.acquire_owner_lock(tmp_path, "test-contender")
        return 0
    monkeypatch.setattr(concile_server, "_run_stdio_loop", while_serving)
    assert concile_server.main(["--standalone", "--data-dir", str(tmp_path)]) == 0
    os.close(concile_server.acquire_owner_lock(tmp_path, "after-standalone"))


def test_busy_owner_never_initializes_contending_db(tmp_path, monkeypatch):
    owner = concile_server.acquire_owner_lock(tmp_path, "fixture")
    monkeypatch.setattr(concile_server, "_build_local_server", lambda *_: pytest.fail("initialized DB without lock"))
    try:
        for flag in ("--worker", "--http", "--standalone"):
            assert concile_server.main([flag, "--data-dir", str(tmp_path)]) == 2
        assert not (tmp_path / "concile.db").exists()
    finally:
        os.close(owner)


def test_private_controls_bound_to_worker_data_dir(tmp_path):
    scope = tmp_path / "actual"
    log = EventLog(scope / "concile.db")
    orch = ConcileOrchestrator(event_log=log)
    srv = concile_server.ConcileServer(orch)
    worker = WorkerServer(scope, srv)
    meta = worker.start_background()
    try:
        wrong = WorkerClient(tmp_path / "other", socket_path=meta["socket_path"])
        with pytest.raises(WorkerIncompatibleError):
            wrong.call("worker/drain", {})
        assert not srv.is_draining()
    finally:
        worker.stop()
        orch.close()



@pytest.mark.parametrize("action", ["send", "discuss", "resolve_interaction"])
def test_drain_serializes_admission_and_preserves_pending_requests(tmp_path, monkeypatch, action):
    log = EventLog(tmp_path / "admission.db")
    orch = ConcileOrchestrator(event_log=log)
    server = concile_server.ConcileServer(orch)
    rid = log.ensure_room(workspace_path=str(tmp_path))["room_id"]
    entered = threading.Event()
    release = threading.Event()
    args = {"room_id": rid, "action": action, "client_request_id": "first"}
    if action == "send":
        args["prompt"] = "Existing submission"
    if action == "resolve_interaction":
        args.update(resume_now=True, interaction_id="reconcile", decision="resume_from_checkpoint")
    dispatch = server._execute_app_dispatch

    def controlled_dispatch(request, receipt):
        if receipt[0] == "first":
            entered.set()
            assert release.wait(5)
            run = log.create_run(room_id=rid, round_id="", mode="chat", prompt_preview="fixture", seat_configs=[])
            return {"text": "accepted", "structured": {"run_id": run["run_id"]}}
        if request.action == "resolve_interaction":
            return {"text": "answered", "structured": {"action": "resolve_interaction"}}
        return dispatch(request, receipt)

    monkeypatch.setattr(server, "_execute_app_dispatch", controlled_dispatch)
    try:
        with concurrent.futures.ThreadPoolExecutor(2) as ex:
            start = ex.submit(server._tool_app_dispatch, args)
            assert entered.wait(2)
            drain = ex.submit(server.set_draining, True)
            deadline = time.monotonic() + 2
            while not server.is_draining() and time.monotonic() < deadline:
                time.sleep(0.01)
            assert server.is_draining() and not drain.done()
            with pytest.raises(RuntimeError):
                server._tool_app_dispatch({**args, "client_request_id": "later"})
            assert orch.ledger.get_request("later", scope_room_id=rid) is None
            approval = server._tool_app_dispatch({"room_id": rid, "action": "resolve_interaction",
                                                   "interaction_id": "approval", "decision": "deny"})
            assert approval["text"] == "answered"
            release.set()
            assert start.result(timeout=2)["structured"]["run_id"]
            drain.result(timeout=2)
            assert log.active_run_summary()["active_run_count"] == 1
    finally:
        release.set()
        orch.close()
        log.close()


def test_worker_status_counts_beyond_preview(tmp_path):
    log = EventLog(tmp_path / "active.db")
    orch = ConcileOrchestrator(event_log=log)
    worker = WorkerServer(tmp_path, concile_server.ConcileServer(orch))
    try:
        rid = log.ensure_room(workspace_path=str(tmp_path))["room_id"]
        for _ in range(101):
            log.create_run(room_id=rid, round_id="", mode="chat", prompt_preview="fixture", seat_configs=[])
        status = worker._status_payload()
        assert status["active_run_count"] == 101 and len(status["active_runs"]) == 100
    finally:
        orch.close()
        log.close()


def test_drain_reports_hidden_goal_and_runs_and_rejects_new_mutations(tmp_path):
    log = EventLog(tmp_path / "active-history.db")
    orch = ConcileOrchestrator(event_log=log)
    srv = concile_server.ConcileServer(orch)
    worker = WorkerServer(tmp_path, srv)
    worker.start_background()
    client = WorkerClient(tmp_path)
    tool = lambda name, **args: client.call("tools/call", {"name": name, "arguments": args})
    try:
        rid = log.ensure_room(workspace_path=str(tmp_path))["room_id"]
        goal_args = dict(room_id=rid, seat_handle="codex", provider="codex", objective="fixture")
        unknown = orch.ledger.create_goal(**goal_args, status="needs_reconcile")
        for _ in range(51):
            orch.ledger.create_goal(**goal_args, status="completed")
        run_args = dict(room_id=rid, round_id="", mode="chat", prompt_preview="", seat_configs=[])
        active = log.create_run(**run_args)
        for _ in range(11):
            log.finish_run(log.create_run(**run_args)["run_id"], status="completed")
        status = client.call("worker/drain", {})
        assert status["active_goal_count"] == status["active_run_count"] == 1
        assert status["active_goals"][0]["goal_id"] == unknown["goal_id"]
        snap = tool("concile_app_state", room_id=rid)["structuredContent"]
        assert [r["run_id"] for r in snap["active_runs"]] == [active["run_id"]]
        assert unknown["goal_id"] in {g["goal_id"] for g in snap["goals"]}
        assert not tool("concile_open", room_id=rid, workspace=str(tmp_path))["isError"]
        assert not tool("concile_app_dispatch", action="copy_room", room_id=rid)["isError"]
        for name in ("concile_open", "concile_app_state"):
            assert tool(name, room_id="unseen_room")["isError"]
            assert log.get_room("unseen_room") is None
        for action in ("steer_codex", "reconcile_goals", "set_locale"):
            reply = tool("concile_app_dispatch", room_id=rid, action=action, client_request_id=action)
            assert reply["isError"] and orch.ledger.get_request(action, scope_room_id=rid) is None
        log.finish_run(active["run_id"], status="completed")
        assert not client.call("worker/shutdown", {})["stopping"]
        orch.ledger.transition_goal(unknown["goal_id"], status="cancelled")
        assert client.call("worker/shutdown", {})["stopping"]
    finally:
        worker.stop()
        orch.close()
        log.close()


def test_recovery_finds_old_goal_behind_quiescent_history(tmp_path):
    log = EventLog(tmp_path / "recovery-history.db")
    orch = ConcileOrchestrator(event_log=log)
    try:
        rid = log.ensure_room()["room_id"]
        args = dict(room_id=rid, seat_handle="codex", provider="codex", objective="fixture")
        old = orch.ledger.create_goal(**args, status="active")
        for _ in range(201):
            orch.ledger.create_goal(**args, status="paused")
        orch.recover_before_dispatch()
        assert orch.ledger.get_goal(old["goal_id"])["status"] == "needs_reconcile"
    finally:
        orch.close()
        log.close()


@pytest.mark.parametrize("entry", ["concile_open", "update_room"])
def test_workspace_change_rejects_active_work_and_atomically_unbinds_old_session(tmp_path, entry):
    log = EventLog(tmp_path / "workspace.db")
    orch = ConcileOrchestrator(event_log=log)
    srv = concile_server.ConcileServer(orch)
    new_workspace = tmp_path / "new"
    new_workspace.mkdir()
    try:
        rid = log.ensure_room(workspace_path=str(tmp_path))["room_id"]
        log.upsert_seat_session(rid, "codex", external_thread_id="old-session")
        def change_workspace():
            args = {"workspace": str(new_workspace), "room_id": rid}
            if entry == "update_room":
                args.update(action=entry)
            return srv.handle_rpc({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
                "name": "concile_app_dispatch" if entry == "update_room" else entry, "arguments": args,
            }})["result"]
        goal = orch.ledger.create_goal(room_id=rid, seat_handle="codex", provider="codex",
                                       objective="fixture", status="needs_reconcile")
        assert change_workspace()["isError"]
        assert log.get_room(rid)["workspace_path"] == str(tmp_path.resolve())
        assert log.get_seat_session(rid, "codex")["external_thread_id"] == "old-session"
        orch.ledger.transition_goal(goal["goal_id"], status="cancelled")
        srv.set_draining(True)
        assert change_workspace()["isError"]
        srv.set_draining(False)
        assert not change_workspace()["isError"]
        assert log.get_room(rid)["workspace_path"] == str(new_workspace.resolve())
        assert not log.get_seat_session(rid, "codex")
    finally:
        orch.close()
        log.close()


def test_request_receipts_distinguish_rejected_input_and_partially_executed_errors(tmp_path, monkeypatch):
    log = EventLog(tmp_path / "receipts.db")
    orch = ConcileOrchestrator(event_log=log)
    srv = concile_server.ConcileServer(orch)
    def rpc(**args):
        return srv.handle_rpc({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
            "name": "concile_app_dispatch", "arguments": args,
        }})["result"]
    try:
        invalid = {"action": "set_locale", "locale": "xx", "client_request_id": "badlocale"}
        first = rpc(**invalid)
        assert first["isError"] and first["structuredContent"]["request_status"] == "failed"
        assert rpc(**invalid)["structuredContent"] == first["structuredContent"]
        assert rpc(action="request_status", client_request_id="badlocale")["structuredContent"] == first["structuredContent"]
        assert log.get_locale() == ""
        rid = log.ensure_room()["room_id"]
        def partial_mutation(args, receipt):
            log.append_event(rid, author_seat="user", kind="decision", content="persisted")
            raise ValueError("Result unavailable after write")
        monkeypatch.setattr(srv, "_execute_app_dispatch", partial_mutation)
        request = {"action": "record_decision", "room_id": rid, "prompt": "persisted", "client_request_id": "partial"}
        assert rpc(**request)["isError"]
        assert rpc(**request)["structuredContent"]["request_status"] == "outcome_unknown"
        assert len(log.list_events(rid)) == 1
    finally:
        orch.close()
        log.close()


@pytest.mark.parametrize("native_goal", [False, True])
def test_dispatch_rechecks_workspace_before_claiming_it(tmp_path, monkeypatch, native_goal):
    log = EventLog(tmp_path / "workspace-race.db")
    class Provider:
        def is_available(self): return True
        def list_models(self, force_refresh=False): return []
        def run_turn(self, *args, **kwargs): pytest.fail("stale workspace reached provider")
    orch = ConcileOrchestrator(event_log=log, codex=Provider())
    server = concile_server.ConcileServer(orch)
    try:
        new_workspace = tmp_path / "new"
        new_workspace.mkdir()
        rid = log.ensure_room(workspace_path=str(tmp_path), seat_configs=[
            dict(handle="codex", provider="codex", enabled=True, access_mode="full-access")
        ])["room_id"]
        owner, name = (orch.ledger, "create_goal") if native_goal else (log, "create_run")
        claim = getattr(owner, name)
        def change_before_claim(**kwargs):
            orch.open_room(rid, str(new_workspace))
            return claim(**kwargs)
        monkeypatch.setattr(owner, name, change_before_claim)
        result = server.handle_rpc({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
            "name": "concile_app_dispatch", "arguments": {"room_id": rid, "action": "send",
                "prompt": "@codex /goal summarize workspace" if native_goal else "@codex summarize workspace"},
        }})["result"]
        assert result["isError"]
        assert log.get_room(rid)["workspace_path"] == str(new_workspace.resolve())
        assert not log.list_runs(rid) and not orch.ledger.list_goals(rid)
    finally:
        orch.close()
        log.close()


def test_shutdown_waits_for_accepted_drain_control_and_seals_admission(tmp_path, monkeypatch):
    log = EventLog(tmp_path / "close-admission.db")
    orch = ConcileOrchestrator(event_log=log)
    srv = concile_server.ConcileServer(orch)
    worker = WorkerServer(tmp_path, srv)
    release = threading.Event()
    entered = threading.Event()
    worker.start_background()
    client = WorkerClient(tmp_path)
    try:
        rid = log.ensure_room()["room_id"]
        client.call("worker/drain", {})
        original = srv._execute_app_dispatch
        def stop(request, receipt):
            entered.set()
            assert release.wait(3)
            return original(request, receipt)
        monkeypatch.setattr(srv, "_execute_app_dispatch", stop)
        with concurrent.futures.ThreadPoolExecutor(2) as pool:
            stop_call = pool.submit(client.call, "tools/call", {
                "name": "concile_app_dispatch", "arguments": {"room_id": rid, "action": "stop_run"},
            })
            assert entered.wait(2)
            shutdown = pool.submit(client.call, "worker/shutdown", {})
            with pytest.raises(concurrent.futures.TimeoutError):
                shutdown.result(timeout=0.05)
            release.set()
            assert not stop_call.result(timeout=2)["isError"]
            assert shutdown.result(timeout=2)["stopping"]
        with orch.scheduler.admission.admit(while_draining=True) as allowed:
            assert not allowed
    finally:
        release.set()
        worker.stop()
        orch.close()
        log.close()


def test_admitted_mutation_can_finish_room_creation_after_concurrent_drain(tmp_path, monkeypatch):
    log = EventLog(tmp_path / "nested-admission.db")
    orch = ConcileOrchestrator(event_log=log)
    srv = concile_server.ConcileServer(orch)
    entered, release = threading.Event(), threading.Event()
    original = srv._execute_app_dispatch
    def delay(request, receipt):
        entered.set()
        assert release.wait(3)
        return original(request, receipt)
    monkeypatch.setattr(srv, "_execute_app_dispatch", delay)
    try:
        with concurrent.futures.ThreadPoolExecutor(2) as pool:
            # No room id on an empty database: the first-run bootstrap creates the room under admission.
            submit = pool.submit(srv._tool_app_dispatch, {
                "action": "record_decision", "prompt": "Accepted before drain",
            })
            assert entered.wait(2)
            drain = pool.submit(srv.set_draining, True)
            deadline = time.monotonic() + 2
            while not srv.is_draining() and time.monotonic() < deadline:
                time.sleep(0.005)
            assert srv.is_draining() and not drain.done()
            release.set()
            assert submit.result(timeout=2)["structured"]["event"]["content"] == "Accepted before drain"
            drain.result(timeout=2)
        # An unknown room id is an access, never an implicit creation (P0-3: no resurrection).
        reply = srv._tool_app_dispatch({"action": "copy_room", "room_id": "new_room"})
        assert reply["is_error"] is True
        assert log.get_room("new_room") is None
    finally:
        release.set()
        orch.close()
        log.close()


def test_code_fingerprint_covers_subpackages_and_data_files(tmp_path):
    from concile.worker import compute_code_fingerprint

    (tmp_path / "concile" / "providers").mkdir(parents=True)
    (tmp_path / "concile_server.py").write_text("x = 1\n")
    (tmp_path / "concile" / "__init__.py").write_text("")
    sub = tmp_path / "concile" / "providers" / "registry.py"
    sub.write_text("A = 1\n")
    data = tmp_path / "concile" / "providers" / "compat.json"
    data.write_text("{}")
    first = compute_code_fingerprint(tmp_path)
    sub.write_text("A = 22\n")
    second = compute_code_fingerprint(tmp_path)
    data.write_text('{"codex": {}}')
    third = compute_code_fingerprint(tmp_path)
    assert len({first, second, third}) == 3


def test_cli_shutdown_reports_refusal_with_exit_2_and_stays_draining(tmp_path, capsys):
    """`--shutdown` on a busy worker used to print the status and exit 0, so a refused stop that left the
    worker draining (refusing every new run) looked like success."""
    log = EventLog(tmp_path / "cli-shutdown.db")
    orch = ConcileOrchestrator(event_log=log)
    worker = WorkerServer(tmp_path, concile_server.ConcileServer(orch))
    worker.start_background()
    try:
        rid = log.ensure_room(workspace_path=str(tmp_path))["room_id"]
        goal = orch.ledger.create_goal(room_id=rid, seat_handle="codex", provider="codex",
                                       objective="fixture", status="needs_reconcile")
        assert concile_server.main(["--shutdown", "--data-dir", str(tmp_path)]) == 2
        err = capsys.readouterr().err
        assert "did not stop" in err and "1 active goal(s)" in err and goal["goal_id"] in err
        assert "--undrain" in err
        assert WorkerClient(tmp_path).call("worker/status", {})["draining"] is True

        orch.ledger.transition_goal(goal["goal_id"], status="cancelled")
        assert concile_server.main(["--shutdown", "--data-dir", str(tmp_path)]) == 0
        assert "did not stop" not in capsys.readouterr().err
    finally:
        worker.stop()
        orch.close()
        log.close()


def test_shutdown_reaps_worker_while_parent_stays_alive(tmp_path):
    """No further Popen or parent exit should be needed to collect the detached child."""
    status = ensure_worker_running(tmp_path)
    assert WorkerClient(tmp_path).call("worker/shutdown", {}, timeout=5)["stopping"]
    deadline = time.monotonic() + 6
    while time.monotonic() < deadline:
        try:
            os.kill(status["pid"], 0)
        except ProcessLookupError:
            return
        time.sleep(0.05)
    pytest.fail("the worker PID still exists after shutdown")


@pytest.mark.skipif(sys.platform not in ("linux", "darwin"), reason="requires native process state")
def test_zombie_cannot_hold_a_run_and_probe_does_not_reap_it():
    with subprocess.Popen([sys.executable, "-c", "import sys; sys.exit(17)"], stdout=subprocess.PIPE) as child:
        assert child.stdout.read() == b""
        deadline = time.monotonic() + 3
        while EventLog._pid_alive(child.pid) and time.monotonic() < deadline:
            time.sleep(0.02)
        assert not EventLog._pid_alive(child.pid)
        os.kill(child.pid, 0)  # still in the process table
        assert child.wait(timeout=1) == 17
    assert EventLog._pid_alive(os.getpid())
