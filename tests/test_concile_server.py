"""Integration tests for Concile v0.2 Sidebar Multi-Provider Chat MCP-App server."""

from __future__ import annotations

import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import concile_server
from concile.dispatch_models import SendRequest
from concile.event_log import EventLog
from concile.orchestrator import ConcileOrchestrator


class _FakeAgy:
    def is_available(self): return True
    def list_models(self, force_refresh=False):
        return [{"id": "gemini-4-neon", "displayName": "Gemini 4 Neon", "defaultEffort": "high", "efforts": ["low", "high", "xhigh"]}]
    def run_turn(self, prompt, **kw):
        if kw.get("on_delta"): kw["on_delta"]("Neon reply", "Neon reply")
        return {"transport": "agy_stream_json", "thread_id": "agy_1", "model": "gemini-4-neon-xhigh", "effort": kw.get("effort") or "high", "thinking": "Neon thinking", "response": "Neon reply"}
    def cancel(self, key): return False


class _ReadOnlyFakeAgy(_FakeAgy):
    """Text-only test driver for concurrent group runs with one writer."""
    def resolve_access_policy(self, mode):
        return {"configured_access_mode": mode, "effective_access_mode": "read-only",
                "enforceable": True, "blocked": False, "blocks_file_writes": True}


class _FakeCodex:
    def is_available(self): return True
    def list_models(self, force_refresh=False):
        return [{"id": "gpt-6.2-sol", "displayName": "GPT-6.2-Sol", "defaultEffort": "medium", "efforts": ["low", "medium", "high", "xhigh"]}]
    def run_turn(self, prompt, **kw):
        self.last_prompt = prompt
        if kw.get("on_delta"): kw["on_delta"]("Codex reply", "Codex reply")
        return {"transport": "codex_app_server_stdio", "thread_id": "cdx_1", "model": kw.get("model") or "gpt-6.2-sol", "effort": kw.get("effort") or "high", "thinking": "Codex thinking", "response": "Codex reply"}
    def steer_room(self, room_id, text): return {"ok": True, "turn_id": "t1"}
    def cancel(self, key): return False
    def close(self): pass


class _FakeHermes:
    def is_available(self): return True
    def list_seats(self): return [{"handle": "hermes", "kind": "hermes_profile", "target": "default", "model": "hermes-agent", "available": True}]
    def list_models(self): return [{"id": "", "profile": "default", "displayName": "Hermes Default", "defaultEffort": "medium", "efforts": ["low", "medium", "high"]}]
    def run_turn(self, prompt, **kw):
        return {"transport": "hermes_stream_json", "thread_id": "h_1", "session_id": "h_1", "model": "hermes-agent", "effort": kw.get("effort") or "medium", "thinking": "", "response": "Hermes reply"}
    def cancel(self, key): return False


class _FakeClaude:
    def is_available(self): return True
    def list_models(self, force_refresh=False):
        return [{"id": "opus", "displayName": "Claude Opus (Latest)", "defaultEffort": "high", "efforts": ["low", "medium", "high", "xhigh", "max"]}]
    def run_turn(self, prompt, **kw):
        return {"transport": "claude_stream_json", "thread_id": "cl_1", "session_id": "cl_1", "model": "claude-opus-4-6", "effort": kw.get("effort") or "high", "thinking": "Claude thinking", "response": "Claude reply"}
    def cancel(self, key): return False


def _wait_run(srv, room_id, run_id):
    for _ in range(40):
        st = srv.handle_rpc({"jsonrpc": "2.0", "id": 99, "method": "tools/call", "params": {"name": "concile_app_state", "arguments": {"room_id": room_id}}})
        run = next(r for r in st["result"]["structuredContent"]["runs"] if r["run_id"] == run_id)
        if run["status"] in ("completed", "error"):
            return st["result"]["structuredContent"], run
        time.sleep(0.05)
    raise AssertionError("Run did not complete in time")


def test_tasks_reports_all_outstanding_work_across_history_windows(tmp_path):
    log = EventLog(tmp_path / "task-history.db")
    orch = ConcileOrchestrator(event_log=log)
    srv = concile_server.ConcileServer(orch)
    try:
        rid = log.ensure_room(workspace_path=str(tmp_path))["room_id"]
        run_args = dict(room_id=rid, round_id="", mode="chat", seat_configs=[], prompt_preview="")
        active = log.create_run(**run_args)
        for _ in range(21):
            log.finish_run(log.create_run(**run_args)["run_id"], status="completed")
        for i in range(51):
            orch.ledger.create_goal(room_id=rid, seat_handle="codex", provider="codex", objective=str(i), status="paused")
        workflow = orch.workflows.start_workflow(rid, "review", "unresolved")
        for i in range(21):
            completed = orch.workflows.start_workflow(rid, "review", str(i))
            orch.workflows.cancel_workflow(completed["workflow_id"])
        with log._write() as conn:
            conn.executemany(
                "INSERT INTO schedules(schedule_id,room_id,seat_handle,kind,expr,prompt,status,created_at) "
                "VALUES (?,?,'codex','once','future','observe','active',?)",
                [(f"sched_{i}", rid, i) for i in range(201)],
            )
        result = srv.handle_rpc({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
            "name": "concile_app_dispatch", "arguments": {"room_id": rid, "action": "send", "prompt": "/tasks"},
        }})["result"]
        assert not result["isError"], result["structuredContent"]
        tasks = result["structuredContent"]["tasks"]
        assert ([r["run_id"] for r in tasks["active_runs"]], len(tasks["open_goals"]),
                [w["workflow_id"] for w in tasks["active_workflows"]], len(tasks["active_schedules"])) == (
            [active["run_id"]], 51, [workflow["workflow_id"]], 201)
    finally:
        orch.close()
        log.close()


def test_mcp_schema_and_proxy_honor_workflow_wait(tmp_path, monkeypatch):
    log = EventLog(tmp_path / "wait-contract.db")
    orch = ConcileOrchestrator(event_log=log)
    try:
        tools = concile_server.ConcileServer(orch).handle_rpc({
            "jsonrpc": "2.0", "id": 1, "method": "tools/list",
        })["result"]["tools"]
        schema = next(t["inputSchema"] for t in tools if t["name"] == "concile_app_dispatch")
        assert schema["additionalProperties"] is False
        assert schema["properties"].get("wait_seconds", {}).get("type") == "integer"
        class Client:
            def __init__(self, data_dir): pass
            def forward_rpc(self, msg, *, timeout):
                assert timeout > 300
                return {"id": msg["id"], "result": {}}
        monkeypatch.setattr(concile_server, "WorkerClient", Client)
        monkeypatch.setattr(concile_server, "ensure_worker_running", lambda *_: None)
        def drive(dispatch):
            result = dispatch({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
                "name": "concile_app_dispatch", "arguments": {"action": "workflow_action", "subaction": "start",
                                                               "wait_seconds": 300},
            }})
            assert result["id"] == 1
            return 0
        monkeypatch.setattr(concile_server, "_run_stdio_loop", drive)
        assert concile_server.main(["--data-dir", str(tmp_path)]) == 0
    finally:
        orch.close()
        log.close()


def test_sidebar_global_entrypoint_catalog_group_chat_and_neon_mention(tmp_path, monkeypatch):
    fake_html = tmp_path / "concile.html"
    fake_html.write_text("<!doctype html><html><body>Concile Sidebar Chat</body></html>", encoding="utf-8")
    monkeypatch.setenv("CONCILE_APP_HTML", str(fake_html))

    log = EventLog(db_path=tmp_path / "concile.db")
    class ReadOnlyFakeCodex(_FakeCodex):
        resolve_access_policy = _ReadOnlyFakeAgy.resolve_access_policy

    fake_codex = ReadOnlyFakeCodex()
    orch = ConcileOrchestrator(
        event_log=log, agy=_ReadOnlyFakeAgy(), codex=fake_codex, claude=_FakeClaude(), hermes=_FakeHermes()
    )
    srv = concile_server.ConcileServer(orch)

    try:
        tools = {t["name"]: t for t in srv.handle_rpc({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})["result"]["tools"]}
        assert tools["concile_open"]["_meta"]["com.google.antigravity/ui"]["entrypoints"] == [
            {"type": "global", "title": "Concile"},
            {"type": "aux_pane", "title": "Concile"},
        ]
        assert tools["concile_open"]["_meta"]["openai/outputTemplate"] == "ui://concile/app.html"
        assert tools["concile_app_catalog"]["_meta"]["ui"]["visibility"] == ["app"]
        assert tools["concile_app_dispatch"]["_meta"]["ui"]["visibility"] == ["app"]

        cat = srv.handle_rpc({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "concile_app_catalog", "arguments": {}}})
        assert "antigravity" in cat["result"]["structuredContent"]["providers"]
        assert "codex" in cat["result"]["structuredContent"]["providers"]
        assert "claude" in cat["result"]["structuredContent"]["providers"]
        assert "hermes" in cat["result"]["structuredContent"]["providers"]

        opened = srv.handle_rpc({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "concile_open", "arguments": {}}})
        room_id = opened["result"]["structuredContent"]["room"]["room_id"]
        assert opened["result"]["structuredContent"]["room"]["default_access_mode"] == "full-access"
        seats_opt = [dict(s, access_mode="full-access" if s["provider"] == "hermes" else "read-only")
                     for s in opened["result"]["structuredContent"]["room"]["seat_configs"]]
        srv.handle_rpc({
            "jsonrpc": "2.0",
            "id": 31,
            "method": "tools/call",
            "params": {"name": "concile_app_dispatch", "arguments": {"action": "update_seats", "room_id": room_id, "seat_configs": seats_opt}},
        })

        assert opened["result"]["structuredContent"]["room"]["auto_mode"] == "complete"
        assert opened["result"]["structuredContent"]["room"]["auto_max_rounds"] == 0
        # Model aliases remain available in manual mode. Group chat requires exact handles.
        log.ensure_room(room_id=room_id, auto_mode="off")
        # Turn 1: `@Neon` targets ONLY Antigravity (Neon).
        r1 = srv.handle_rpc({
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {"name": "concile_app_dispatch", "arguments": {"action": "send", "room_id": room_id, "prompt": "@Neon prüfe das Modul"}},
        })["result"]["structuredContent"]
        assert r1["targets"] == ["antigravity"]
        _, run1 = _wait_run(srv, room_id, r1["run_id"])
        assert run1["status"] == "completed"

        # Turn 2: Normal group chat (no @mention) -> ALL 3 answer AND Codex sees the `@Neon` exchange!
        r2 = srv.handle_rpc({
            "jsonrpc": "2.0",
            "id": 5,
            "method": "tools/call",
            "params": {"name": "concile_app_dispatch", "arguments": {"action": "send", "room_id": room_id, "prompt": "Wie machen wir weiter?"}},
        })["result"]["structuredContent"]
        assert set(r2["targets"]) == {"antigravity", "codex", "hermes"}
        snap, run2 = _wait_run(srv, room_id, r2["run_id"])
        assert run2["status"] == "completed"
        assert "@Neon prüfe das Modul" in fake_codex.last_prompt
        assert "Neon reply" in fake_codex.last_prompt
        assert any(e["metadata"].get("thinking") == "Neon thinking" for e in snap["events"])

        # Incremental cursor polling (`after_seq`) returns ONLY new events after last seq.
        max_seq = snap["events"][-1]["seq"]
        inc_empty = srv.handle_rpc({
            "jsonrpc": "2.0",
            "id": 6,
            "method": "tools/call",
            "params": {"name": "concile_app_state", "arguments": {"room_id": room_id, "after_seq": max_seq}},
        })["result"]["structuredContent"]
        assert inc_empty["incremental"] is True
        assert inc_empty["events"] == []

        log.append_event(room_id, author_seat="user", kind="system_note", content="Incremental check")
        inc_one = srv.handle_rpc({
            "jsonrpc": "2.0",
            "id": 7,
            "method": "tools/call",
            "params": {"name": "concile_app_state", "arguments": {"room_id": room_id, "after_seq": max_seq}},
        })["result"]["structuredContent"]
        assert len(inc_one["events"]) == 1
        assert inc_one["events"][0]["content"] == "Incremental check"

        # 8-item context menu actions: Pin, Mark Unread, Copy, Split/Fork, Archive, Delete
        pinned = srv.handle_rpc({
            "jsonrpc": "2.0",
            "id": 8,
            "method": "tools/call",
            "params": {"name": "concile_app_dispatch", "arguments": {"action": "set_room_flags", "room_id": room_id, "pinned": True, "unread": True}},
        })["result"]["structuredContent"]
        assert pinned["room"]["pinned"] is True
        assert pinned["room"]["unread"] is True

        copied = srv.handle_rpc({
            "jsonrpc": "2.0",
            "id": 9,
            "method": "tools/call",
            "params": {"name": "concile_app_dispatch", "arguments": {"action": "copy_room", "room_id": room_id, "copy_mode": "markdown"}},
        })["result"]["structuredContent"]
        assert "@Neon prüfe das Modul" in copied["copied_text"]
        assert "Codex reply" in copied["copied_text"]

        forked = srv.handle_rpc({
            "jsonrpc": "2.0",
            "id": 10,
            "method": "tools/call",
            "params": {"name": "concile_app_dispatch", "arguments": {"action": "fork_room", "room_id": room_id, "layout": "split"}},
        })["result"]["structuredContent"]
        fork_id = forked["room"]["room_id"]
        assert fork_id != room_id
        assert forked["room"]["layout"] == "split"
        assert len(forked["events"]) >= 4

        archived = srv.handle_rpc({
            "jsonrpc": "2.0",
            "id": 11,
            "method": "tools/call",
            "params": {"name": "concile_app_dispatch", "arguments": {"action": "set_room_flags", "room_id": fork_id, "archived": True}},
        })["result"]["structuredContent"]
        arch_room = next(r for r in archived["rooms"] if r["room_id"] == fork_id)
        assert arch_room["archived"] is True
        assert arch_room["pinned"] is False
    finally:
        orch.close()


def test_per_seat_serialization_timeout_session_preserve_and_resume_full_rebuild(tmp_path):
    import threading
    from concile.redaction import SessionResumeError

    class _ControlledAgy:
        def __init__(self):
            self.active = 0
            self.max_concurrent = 0
            self.lock = threading.Lock()
            self.calls = []
            self.mode = "slow_ok"
            self.fail_resume_once = False

        def is_available(self): return True
        def list_models(self, force_refresh=False): return []
        def cancel(self, key): return False

        def run_turn(self, prompt, **kw):
            with self.lock:
                self.active += 1
                self.max_concurrent = max(self.max_concurrent, self.active)
                self.calls.append({"prompt": prompt, "cid": kw.get("conversation_id")})
            try:
                if self.mode == "slow_ok":
                    time.sleep(0.25)
                    return {
                        "transport": "agy_stream_json",
                        "thread_id": kw.get("conversation_id") or "agy_session_orig",
                        "model": "gemini-4-neon-xhigh",
                        "effort": "xhigh",
                        "thinking": "",
                        "response": f"Reply #{len(self.calls)}",
                    }
                if self.mode == "timeout":
                    raise TimeoutError("timed out cleanly")
                if self.mode == "resume_lost":
                    if kw.get("conversation_id") and self.fail_resume_once:
                        self.fail_resume_once = False
                        raise SessionResumeError("conversation id not found")
                    return {
                        "transport": "agy_stream_json",
                        "thread_id": "agy_session_rebuilt",
                        "model": "gemini-4-neon-xhigh",
                        "effort": "xhigh",
                        "thinking": "",
                        "response": "Rebuilt with full history",
                    }
            finally:
                with self.lock:
                    self.active -= 1

    log = EventLog(db_path=tmp_path / "concile.db")
    agy = _ControlledAgy()
    orch = ConcileOrchestrator(event_log=log, agy=agy, codex=_FakeCodex(), hermes=_FakeHermes())
    srv = concile_server.ConcileServer(orch)
    try:
        room = log.ensure_room(title="Serial Test", auto_mode="off", workspace_path=str(tmp_path))
        log.ensure_room(room_id=room["room_id"], seat_configs=[dict(cfg, access_mode="turbo") if cfg["provider"] == "antigravity" else cfg for cfg in room["seat_configs"]])
        rid = room["room_id"]

        # 1. Dispatch TWO overlapping turns to `@antigravity` -> MUST serialize (no concurrent `--resume` race!).
        r1 = orch.send_message(SendRequest(room_id=rid, prompt="@antigravity Erster Auftrag mit Kontext-Marker-ALPHA"))
        time.sleep(0.05)
        r2 = orch.send_message(SendRequest(room_id=rid, prompt="@antigravity Zweiter Auftrag"))

        # Snapshot while running exposes active_runs.
        snap_mid = orch.get_snapshot(rid)
        assert len(snap_mid["active_runs"]) >= 1

        _wait_run(srv, rid, r1["run_id"])
        _wait_run(srv, rid, r2["run_id"])
        assert agy.max_concurrent == 1
        assert agy.calls[0]["cid"] is None
        assert agy.calls[1]["cid"] == "agy_session_orig"
        assert log.get_seat_session(rid, "antigravity")["external_thread_id"] == "agy_session_orig"

        # 2. Timeout MUST preserve `agy_session_orig` untouched (no silent blank session!).
        agy.mode = "timeout"
        r3 = orch.send_message(SendRequest(room_id=rid, prompt="@antigravity Langer Testlauf"))
        _, run3 = _wait_run(srv, rid, r3["run_id"])
        assert run3["status"] == "error"
        assert log.get_seat_session(rid, "antigravity")["external_thread_id"] == "agy_session_orig"

        # 3. True SessionResumeError triggers full-history rebuild (`Kontext-Marker-ALPHA` included!).
        agy.mode = "resume_lost"
        agy.fail_resume_once = True
        r4 = orch.send_message(SendRequest(room_id=rid, prompt="@antigravity ja bitte"))
        _, run4 = _wait_run(srv, rid, r4["run_id"])
        assert run4["status"] == "completed"
        rebuilt_call = agy.calls[-1]
        assert rebuilt_call["cid"] is None
        assert "Kontext-Marker-ALPHA" in rebuilt_call["prompt"]
        assert "Reply #1" in rebuilt_call["prompt"]
        assert "@antigravity ja bitte" in rebuilt_call["prompt"]
        assert log.get_seat_session(rid, "antigravity")["external_thread_id"] == "agy_session_rebuilt"
    finally:
        orch.close()


def test_group_run_distinguishes_partial_error_and_cancelled_and_preserves_partial_in_compact_poll(tmp_path):
    from concile.redaction import TurnCancelledError, TurnExecutionError

    class _PartialFailCodex(_FakeCodex):
        def __init__(self):
            self.mode = "partial_fail"

        def run_turn(self, prompt, **kw):
            if kw.get("on_delta"):
                kw["on_delta"]("Codex partial draft", "Codex partial draft")
            if self.mode == "cancel":
                raise TurnCancelledError("cancelled mid-turn", partial_text="Codex partial before cancel", thread_id="cdx_c1")
            raise TurnExecutionError("Codex failed after draft", partial_text="Codex partial draft", thread_id="cdx_p1", terminal_status="error")

    class _CancelAgy(_ReadOnlyFakeAgy):
        def __init__(self):
            self.mode = "ok"

        def run_turn(self, prompt, **kw):
            if self.mode == "cancel":
                raise TurnCancelledError("agy cancelled", partial_text="Agy partial before cancel", thread_id="agy_c1")
            return super().run_turn(prompt, **kw)

    log = EventLog(db_path=tmp_path / "concile.db")
    agy = _CancelAgy()
    codex = _PartialFailCodex()
    orch = ConcileOrchestrator(event_log=log, agy=agy, codex=codex, claude=_FakeClaude(), hermes=_FakeHermes())
    srv = concile_server.ConcileServer(orch)
    try:
        room = log.ensure_room(title="Status Matrix", auto_mode="group", workspace_path=str(tmp_path))
        rid = room["room_id"]
        seats = [
            dict(
                s,
                enabled=(s["handle"] in ("antigravity", "codex")),
                access_mode=("full-access" if s["provider"] == "codex" else s["access_mode"]),
            )
            for s in room["seat_configs"]
        ]
        log.ensure_room(room_id=rid, seat_configs=seats)

        # 1. Mixed group run: antigravity succeeds, codex fails after partial text -> run.status == "partial_error"
        res1 = orch.send_message(SendRequest(room_id=rid, prompt="Analyze both", wait_seconds=10))
        run1 = log.get_run(res1["run_id"])
        assert run1["status"] == "partial_error"
        assert run1["seat_states"]["antigravity"]["status"] == "completed"
        assert run1["seat_states"]["codex"]["status"] == "error"
        assert run1["seat_states"]["codex"]["partial_event_id"]

        # Both compact=True and compact=False polls expose identical committed partial progress!
        full_snap = srv.handle_rpc({
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "concile_app_state", "arguments": {"room_id": rid, "compact": False}},
        })["result"]["structuredContent"]
        compact_snap = srv.handle_rpc({
            "jsonrpc": "2.0", "id": 2, "method": "tools/call",
            "params": {"name": "concile_app_state", "arguments": {"room_id": rid, "compact": True}},
        })["result"]["structuredContent"]
        cp_full = [e for e in full_snap["events"] if e["kind"] == "system_note" and e["metadata"].get("partial_checkpoint")]
        cp_compact = [e for e in compact_snap["events"] if e["kind"] == "system_note" and e["metadata"].get("partial_checkpoint")]
        assert len(cp_full) == 1 and cp_full == cp_compact
        assert cp_compact[0]["content"] == "Codex partial draft"

        # A provider can report cancellation without a Stop from this room.
        agy.mode = "cancel"
        codex.mode = "cancel"
        res2 = orch.send_message(SendRequest(room_id=rid, prompt="Cancel both", wait_seconds=10))
        run2 = log.get_run(res2["run_id"])
        assert run2["status"] == "error"
        assert run2["seat_states"]["antigravity"]["status"] == "interrupted"
        assert run2["seat_states"]["codex"]["status"] == "interrupted"
        assert run2["seat_states"]["antigravity"]["partial_event_id"]
        assert run2["seat_states"]["codex"]["partial_event_id"]
    finally:
        orch.close()
        log.close()


def test_effective_access_policies_new_room_defaults_preserve_existing_and_block_unenforceable(tmp_path):
    import pytest

    hermes_calls = [0]

    class _SpyHermes(_FakeHermes):
        def run_turn(self, prompt, **kw):
            hermes_calls[0] += 1
            return super().run_turn(prompt, **kw)

    log = EventLog(db_path=tmp_path / "concile.db")
    orch = ConcileOrchestrator(
        event_log=log, agy=_FakeAgy(), codex=_FakeCodex(), claude=_FakeClaude(), hermes=_SpyHermes()
    )
    srv = concile_server.ConcileServer(orch)
    try:
        # 1. Existing room with explicit full-access preference MUST be preserved untouched
        existing = log.create_room(
            title="Legacy Full Room",
            workspace_path=str(tmp_path),
            default_access_mode="full-access",
            seat_configs=[
                {"handle": "hermes", "label": "Hermes", "provider": "hermes", "model": "", "effort": "medium", "access_mode": "full-access", "profile": "default", "enabled": True},
            ],
        )
        assert existing["default_access_mode"] == "full-access"
        assert existing["seat_configs"][0]["access_mode"] == "full-access"

        # 2. Brand-new room via dispatch defaults to ready-to-run Turbo / Full-Access with zero blocked seats.
        created = srv.handle_rpc({
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "concile_app_dispatch", "arguments": {"action": "create_room", "title": "Turbo Default Room", "workspace": str(tmp_path)}},
        })["result"]["structuredContent"]
        new_room = created["room"]
        assert new_room["default_access_mode"] == "full-access"
        assert (new_room["auto_mode"], new_room["auto_max_rounds"]) == ("complete", 0)
        by_seat = {s["handle"]: s for s in new_room["seat_configs"]}
        assert by_seat["antigravity"]["access_mode"] == "turbo"
        assert by_seat["codex"]["access_mode"] == "full-access"
        assert by_seat["claude"]["access_mode"] == "full-access"
        assert by_seat["hermes"]["access_mode"] == "full-access"
        for h in ("antigravity", "codex", "claude", "hermes"):
            assert created["effective_seat_policies"][h]["blocked"] is False

        # 2b. Explicit `read-only` room keeps verified AGY & Claude unblocked while honestly blocking Codex & Hermes.
        ro_created = srv.handle_rpc({
            "jsonrpc": "2.0", "id": 2, "method": "tools/call",
            "params": {"name": "concile_app_dispatch", "arguments": {"action": "create_room", "title": "Safe RO Room", "workspace": str(tmp_path), "access_mode": "read-only"}},
        })["result"]["structuredContent"]
        ro_room = ro_created["room"]
        assert ro_room["default_access_mode"] == "read-only"
        policies = ro_created["effective_seat_policies"]
        assert policies["antigravity"]["effective_access_mode"] == "read-only"
        assert policies["antigravity"]["blocked"] is False
        assert policies["codex"]["effective_access_mode"] == "unavailable"
        assert policies["codex"]["blocked"] is True
        assert policies["claude"]["effective_access_mode"] == "read-only"
        assert policies["claude"]["blocked"] is False
        assert policies["hermes"]["configured_access_mode"] == "read-only"
        assert policies["hermes"]["effective_access_mode"] == "unavailable"
        assert policies["hermes"]["blocked"] is True

        cat = orch.get_catalog(locale="en")
        hermes_ro = next(m for m in cat["providers"]["hermes"]["accessModes"] if m["id"] == "read-only")
        assert hermes_ro["effective"] == "unavailable"
        assert hermes_ro["blocked"] is True
        assert "Safe Mode" not in hermes_ro["label"]

        # 3. Dispatching directly to blocked @hermes in the read-only room fails BEFORE event append or adapter call!
        with pytest.raises(ValueError, match="unavailable|nicht verfügbar|無法使用|blocked|blockiert|封鎖"):
            orch.send_message(SendRequest(room_id=ro_room["room_id"], prompt="@hermes read the repo"))
        assert log.list_events(ro_room["room_id"]) == []
        assert hermes_calls[0] == 0

        # 4. Existing full-access room STILL allows Hermes to run cleanly
        res_ok = orch.send_message(SendRequest(room_id=existing["room_id"], prompt="@hermes hello", wait_seconds=5))
        assert log.get_run(res_ok["run_id"])["status"] == "completed"
        assert hermes_calls[0] == 1
    finally:
        orch.close()
        log.close()


def test_stop_intent_must_match_room_run_and_seat_and_a_known_terminal_interrupt(tmp_path):
    import threading
    from concile.redaction import TurnExecutionError

    started = threading.Event()
    release = threading.Event()

    class InterruptedCodex(_FakeCodex):
        def run_turn(self, prompt, **kw):
            started.set()
            assert release.wait(5)
            raise TurnExecutionError("Provider interrupted", terminal_status="interrupted",
                                     partial_text="Draft", outcome_unknown=self.unknown)

    log = EventLog(db_path=tmp_path / "stop.db")
    codex = InterruptedCodex()
    orch = ConcileOrchestrator(event_log=log, codex=codex)
    config = [{"handle": "codex", "provider": "codex", "enabled": True, "access_mode": "full-access"}]
    rid, other = [log.create_room(title=title, workspace_path=str(tmp_path), seat_configs=config)["room_id"]
                  for title in ("Current", "Other")]
    try:
        previous_run = ""
        for scope, seat_status, run_status, receipt_status in (
            ("room", "interrupted", "error", "failed"),
            ("run", "interrupted", "error", "failed"),
            ("seat", "interrupted", "error", "failed"),
            ("unknown", "interrupted", "error", "outcome_unknown"),
            ("exact", "cancelled", "cancelled", "failed"),
        ):
            started.clear()
            release.clear()
            codex.unknown = scope == "unknown"
            request = "test-stop-" + scope
            run = orch.send_message(SendRequest(room_id=rid, prompt="@codex Draft", client_request_id=request))
            run_id = run["run_id"]
            assert started.wait(5)
            orch.stop_room_run(other if scope == "room" else rid,
                               run_id=previous_run if scope == "run" else run_id,
                               seat_handles=["another" if scope == "seat" else "codex"])
            release.set()
            deadline = time.monotonic() + 5
            receipt = orch.ledger.get_request(request, scope_room_id=rid)
            while receipt["status"] == "in_flight" and time.monotonic() < deadline:
                time.sleep(0.01)
                receipt = orch.ledger.get_request(request, scope_room_id=rid)
            final = log.get_run(run_id)
            seat = final["seat_states"]["codex"]
            assert (seat["status"], final["status"]) == (seat_status, run_status)
            assert seat["partial_event_id"]
            assert bool(seat.get("outcome_unknown")) == codex.unknown
            assert (receipt["status"], receipt["result"]["status"]) == (receipt_status, run_status)
            previous_run = run_id
    finally:
        release.set()
        orch.close()
        log.close()


def test_targeted_stop_cancels_only_selected_seat_including_queue_and_cross_process(tmp_path):
    import threading
    from concile.redaction import TurnCancelledError

    class _SeatBlockingAgy(_ReadOnlyFakeAgy):
        def __init__(self):
            self.started = threading.Event()
            self.release = threading.Event()
            self.cancelled = threading.Event()

        def run_turn(self, prompt, **kw):
            self.started.set()
            if self.release.wait(5):
                return super().run_turn(prompt, **kw)
            raise TurnCancelledError("agy stopped")

        def cancel(self, key):
            if key.endswith(":antigravity"):
                self.cancelled.set()
                return True
            return False

    class _SeatBlockingCodex(_FakeCodex):
        def __init__(self):
            self.started = threading.Event()
            self.cancelled = threading.Event()

        def run_turn(self, prompt, **kw):
            self.started.set()
            if self.cancelled.wait(5):
                raise TurnCancelledError("codex stopped")
            return super().run_turn(prompt, **kw)

        def steer_room(self, room_id, text):
            # Simulate pre-turn_id/non-steerable window so follow-up queues as a 2nd run.
            raise ValueError("No steerable turn_id active")

        def cancel(self, key):
            if key.endswith(":codex"):
                self.cancelled.set()
                return True
            return False

    db = tmp_path / "concile.db"
    owner_log = EventLog(db_path=db)
    peer_log = EventLog(db_path=db)
    agy = _SeatBlockingAgy()
    codex = _SeatBlockingCodex()
    owner = ConcileOrchestrator(event_log=owner_log, agy=agy, codex=codex, claude=_FakeClaude(), hermes=_FakeHermes())
    peer = ConcileOrchestrator(event_log=peer_log, agy=_FakeAgy(), codex=_FakeCodex(), claude=_FakeClaude(), hermes=_FakeHermes())
    try:
        room = owner_log.ensure_room(title="Targeted Stop", workspace_path=str(tmp_path), auto_mode="off")
        rid = room["room_id"]
        seats = [
            dict(
                s,
                enabled=(s["handle"] in ("antigravity", "codex")),
                access_mode=("full-access" if s["provider"] == "codex" else s["access_mode"]),
            )
            for s in room["seat_configs"]
        ]
        owner_log.ensure_room(room_id=rid, seat_configs=seats)

        # Start group run with both antigravity and codex running
        r1 = owner.send_message(SendRequest(room_id=rid, prompt="Run both seats"))
        assert agy.started.wait(3) and codex.started.wait(3)

        # Queue a second turn specifically on @codex
        r2 = owner.send_message(SendRequest(room_id=rid, prompt="@codex queued follow-up"))
        time.sleep(0.15)

        # Cross-process targeted stop of ONLY @codex via peer process (`stop_room_run(..., seat_handles=["codex"])`)
        peer.stop_room_run(rid, seat_handles=["codex"])
        assert codex.cancelled.wait(3), "cross-process targeted stop must cancel @codex"
        assert not agy.cancelled.is_set(), "targeted stop of @codex MUST NOT cancel @antigravity"

        # Let @antigravity finish normally
        agy.release.set()
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            run1 = owner_log.get_run(r1["run_id"])
            run2 = owner_log.get_run(r2["run_id"])
            if run1["status"] != "running" and run2["status"] != "running":
                break
            time.sleep(0.05)

        run1 = owner_log.get_run(r1["run_id"])
        run2 = owner_log.get_run(r2["run_id"])
        assert run1["seat_states"]["antigravity"]["status"] == "completed"
        assert run1["seat_states"]["codex"]["status"] == "cancelled"
        assert run1["status"] == "partial_error"
        assert run2["seat_states"]["codex"]["status"] == "cancelled"
        assert run2["status"] == "cancelled"
    finally:
        owner.close()
        peer.close()
        owner_log.close()
        peer_log.close()


def test_shared_workspace_chat_routes_replies_and_keeps_mentions_in_room_history(tmp_path):
    import threading
    from concile.redaction import TurnExecutionError

    first_started, first_release = threading.Event(), threading.Event()
    calls = []
    class Agy(_FakeAgy):
        def run_turn(self, prompt, **kwargs):
            calls.append(("gemini", prompt))
            if "wait for peer test" in prompt and not first_release.is_set():
                first_started.set()
                assert first_release.wait(5)
            if "unknown writer test" in prompt:
                raise TurnExecutionError("Connection lost", outcome_unknown=True)
            return super().run_turn(prompt, **kwargs)

    class Codex(_FakeCodex):
        def run_turn(self, prompt, **kwargs):
            calls.append(("code", prompt))
            return super().run_turn(prompt, **kwargs)

    log = EventLog(tmp_path / "room.db")
    orch = ConcileOrchestrator(event_log=log, agy=Agy(), codex=Codex())
    srv = concile_server.ConcileServer(orch)
    try:
        rid = log.create_room(workspace_path=str(tmp_path), auto_mode="group", serial_writers=True, seat_configs=[
            {"handle": "gemini", "provider": "antigravity", "access_mode": "turbo", "enabled": True},
            {"handle": "code", "provider": "codex", "access_mode": "full-access", "enabled": True},
        ])["room_id"]
        def dispatch(action, request_id, **kwargs):
            args = {"room_id": rid, "action": action, "client_request_id": request_id, **kwargs}
            return srv.handle_rpc({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
                "name": "concile_app_dispatch", "arguments": args}})["result"]["structuredContent"]

        addressed = dispatch("send", "one-seat", prompt="@code remember the blue cup")
        _, run = _wait_run(srv, rid, addressed["run_id"])
        assert run["status"] == "completed" and set(run["seat_states"]) == {"code"}
        assert [handle for handle, _ in calls] == ["code"]

        both = dispatch("send", "both-seats", prompt="wait for peer test")
        assert first_started.wait(5)
        assert [handle for handle, _ in calls] == ["code", "gemini"]
        assert "@code remember the blue cup" in calls[-1][1] and "Codex reply" in calls[-1][1]
        first_release.set()
        _, run = _wait_run(srv, rid, both["run_id"])
        assert run["status"] == "completed" and [handle for handle, _ in calls][-2:] == ["gemini", "code"]
        assert "answering this group turn in parallel" not in calls[-1][1]
        assert dispatch("send", "both-seats", prompt="wait for peer test")["run_id"] == run["run_id"]
        assert len(calls) == 3

        for action, text in [("discuss", ""), ("send", "/discuss")]:
            result = dispatch(action, "discuss-" + action, prompt=text)
            _, run = _wait_run(srv, rid, result["run_id"])
            assert run["status"] == "completed" and run["mode"] == "discuss"
            assert {handle for handle, _ in calls[-2:]} == {"gemini", "code"}
            assert all("Respond directly to the other participants" in prompt for _, prompt in calls[-2:])

        count = len(calls)
        result = dispatch("send", "uncertain-writer", prompt="unknown writer test")
        _, run = _wait_run(srv, rid, result["run_id"])
        assert run["status"] == "error" and len(calls) == count + 1
        assert "@gemini" in run["seat_states"]["code"]["error"]
        assert dispatch("request_status", "uncertain-writer")["request_status"] == "outcome_unknown"
    finally:
        first_release.set()
        orch.close()
        log.close()


def test_send_to_an_unknown_seat_is_a_failed_request_not_an_uncertain_one(tmp_path):
    """An unresolvable target is refused before dispatch: the journal records `failed`, never `outcome_unknown`."""
    log = EventLog(tmp_path / "room.db")
    orch = ConcileOrchestrator(event_log=log, agy=_FakeAgy(), codex=_FakeCodex())
    srv = concile_server.ConcileServer(orch)
    try:
        rid = log.create_room(workspace_path=str(tmp_path), seat_configs=[
            {"handle": "code", "provider": "codex", "access_mode": "full-access", "enabled": True}])["room_id"]
        for request_id, extra in (("unknown-mention", {"prompt": "@nobody hello"}),
                                  ("unknown-target", {"prompt": "hello", "targets": ["nobody"]})):
            reply = srv.handle_rpc({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
                "name": "concile_app_dispatch",
                "arguments": {"room_id": rid, "action": "send", "client_request_id": request_id, **extra}}})["result"]
            assert reply["isError"] is True and reply["structuredContent"]["request_status"] == "failed"
            assert orch.ledger.get_request(request_id, scope_room_id=rid)["status"] == "failed"
        assert log.list_events(rid) == []
    finally:
        orch.close()
        log.close()


def test_open_chat_file_is_scoped_to_saved_link_and_deduplicated(tmp_path, monkeypatch):
    from concile import chat_files

    log = EventLog(tmp_path / "room.db")
    orch = ConcileOrchestrator(event_log=log, agy=_FakeAgy(), codex=_FakeCodex())
    srv = concile_server.ConcileServer(orch)
    root = tmp_path.resolve() / "project"
    root.mkdir()
    calls = []
    monkeypatch.setattr(chat_files, "IS_MAC", True)
    monkeypatch.setattr(chat_files, "run", lambda argv, **kw: calls.append((argv, kw)))

    def request(rid, seq, uri, key):
        return srv.handle_rpc({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
            "name": "concile_app_dispatch", "arguments": {
                "action": "open_chat_file", "room_id": rid, "seq": seq, "file_uri": uri,
                "client_request_id": key}}})["result"]

    try:
        rid = log.create_room(workspace_path=str(root))["room_id"]
        other = log.create_room(workspace_path=str(root))["room_id"]
        player = root / "Film #1.html"
        movie = root / "Movie.mp4"
        outside = root.parent / "outside.mp4"
        script = root / "run.command"
        for path in (player, movie, outside, script):
            path.touch()
        (root / "link.mp4").symlink_to(outside)
        (root / "sub").symlink_to(root.parent, target_is_directory=True)
        invalid = [outside.as_uri(), (root / "link.mp4").as_uri(), (root / "sub/outside.mp4").as_uri(),
                   script.as_uri(), root.as_uri() + "/%2e%2e/outside.mp4", "file://remote" + str(movie),
                   root.as_uri() + "/missing.html", root.as_uri() + "/bad%00.mp4"]
        seq = log.append_event(rid, author_seat="agent", kind="proposal",
                               content=" ".join(f"[Test]({uri})" for uri in [player.as_uri(), *invalid]))["seq"]
        for index, uri in enumerate([*invalid, movie.as_uri()]):
            result = request(rid, seq, uri, f"reject-{index}")
            assert result["isError"] and result["structuredContent"]["request_status"] == "failed"
        assert request(other, seq, player.as_uri(), "wrong-room")["isError"]
        assert request(rid, seq + 1, player.as_uri(), "wrong-event")["isError"]
        assert calls == []
        for _ in range(2):
            assert not request(rid, seq, player.as_uri(), "one-click").get("isError")
        assert len(calls) == 1
        argv, kw = calls[0]
        assert argv == ["/usr/bin/open", "-a", "/Applications/Safari.app", str(player)]
        assert kw["timeout"] > 0 and kw["check"] and not kw.get("shell")
        seq = log.append_event(rid, author_seat="agent", kind="proposal",
                               content=f'[Movie]({movie.as_uri()}#t=10 "Preview")')["seq"]
        assert not request(rid, seq, movie.as_uri() + "#t=10", "video").get("isError")
        assert calls[-1][0][-2:] == ["/System/Applications/QuickTime Player.app", str(movie)]
        monkeypatch.setattr(chat_files, "IS_MAC", False)
        assert request(rid, seq, movie.as_uri() + "#t=10", "unsupported")["isError"]
        assert len(calls) == 2
    finally:
        orch.close()
        log.close()


def test_old_rejected_chat_receipt_can_be_retried_without_replaying_uncertain_turns(tmp_path):
    from concile.execution_ledger import ExecutionLedger
    db = tmp_path / "legacy.db"
    log = EventLog(db)
    rid = log.create_room()["room_id"]
    ledger = ExecutionLedger(log)
    old = "Vor einem gemeinsamen Schreibauftrag einen Writer auswählen oder Worktrees je Seat anlegen."
    for key, action, error, run_id in [
        ("old-chat", "send", old, ""), ("old-discuss", "discuss", old, ""),
        ("started", "send", old, "run_1"), ("other", "send", "Network failure", ""),
        ("unrelated", "workflow_action", old, ""),
    ]:
        ledger.reserve_request(key, scope_room_id=rid, action=action, payload={})
        ledger.update_request(key, scope_room_id=rid, status="outcome_unknown", run_id=run_id, result={"error": error})
    log.close()
    # These receipts only exist in pre-versioning (<= 1.2.0) databases; baseline migration 001 fixes them once.
    import sqlite3
    from contextlib import closing
    with closing(sqlite3.connect(db)) as conn:
        conn.execute("PRAGMA user_version = 0")

    for _ in range(2):
        log = EventLog(db)
        orch = ConcileOrchestrator(event_log=log)
        try:
            srv = concile_server.ConcileServer(orch)
            for key in ("old-chat", "old-discuss"):
                rec = orch.ledger.get_request(key, scope_room_id=rid)
                assert rec["status"] == "failed" and rec["result"]["error"] == old
                receipt = srv._dispatch_receipt(rec)["structured"]
                assert receipt["error"] != old and receipt["request_status"] == "failed"
            for key in ("started", "other", "unrelated"):
                assert orch.ledger.get_request(key, scope_room_id=rid)["status"] == "outcome_unknown"
            assert not log.list_runs(rid)
        finally:
            orch.close()
            log.close()


def test_stop_run_dispatch_without_run_id_and_serial_chat_queue_cancel(tmp_path):
    import threading
    from concile.redaction import TurnCancelledError

    started = threading.Event()
    release = threading.Event()
    cancelled = threading.Event()
    codex_calls = []

    class BlockingAgy(_FakeAgy):
        def run_turn(self, prompt, **kwargs):
            started.set()
            while not release.is_set():
                if cancelled.wait(0.02):
                    raise TurnCancelledError("agy stopped")
            return super().run_turn(prompt, **kwargs)

        def cancel(self, key):
            if key.endswith(":gemini"):
                cancelled.set()
                return True
            return False

    class SpyCodex(_FakeCodex):
        def run_turn(self, prompt, **kwargs):
            codex_calls.append(prompt)
            return super().run_turn(prompt, **kwargs)

    log = EventLog(tmp_path / "serial-stop.db")
    orch = ConcileOrchestrator(event_log=log, agy=BlockingAgy(), codex=SpyCodex())
    srv = concile_server.ConcileServer(orch)
    try:
        log.set_locale("de")
        rid = log.create_room(workspace_path=str(tmp_path), serial_writers=True, seat_configs=[
            {"handle": "gemini", "provider": "antigravity", "access_mode": "turbo", "enabled": True},
            {"handle": "code", "provider": "codex", "access_mode": "full-access", "enabled": True},
        ])["room_id"]

        def dispatch(action, request_id, **kwargs):
            args = {"room_id": rid, "action": action, "client_request_id": request_id, **kwargs}
            return srv.handle_rpc({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
                "name": "concile_app_dispatch", "arguments": args}})["result"]["structuredContent"]

        def wait_terminal(run_id):
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                cur = log.get_run(run_id)
                if cur and cur["status"] != "running":
                    return cur
                time.sleep(0.02)
            raise AssertionError(f"Run {run_id} stayed running: {log.get_run(run_id)}")

        # 1. Serial chat exposes which peer the queued seat is waiting on, and targeted stop_run
        #    without run_id immediately cancels the queued seat while the active seat keeps running.
        r1 = dispatch("send", "serial-1", prompt="run both")
        assert started.wait(5)
        live1 = log.get_run(r1["run_id"])
        assert live1["seat_states"]["code"]["status"] == "queued"
        assert "@gemini" in live1["seat_states"]["code"]["activity"]

        stop_code = dispatch("stop_run", "stop-code-only", seat_handle="code")
        assert stop_code["stopped"] == ["code"]
        after_stop = log.get_run(r1["run_id"])
        assert after_stop["seat_states"]["code"]["status"] == "cancelled"
        assert after_stop["seat_states"]["code"]["activity"] == ""
        assert not cancelled.is_set()

        release.set()
        fin1 = wait_terminal(r1["run_id"])
        assert fin1["seat_states"]["gemini"]["status"] == "completed"
        assert fin1["seat_states"]["code"]["status"] == "cancelled"
        assert fin1["status"] == "partial_error"
        assert codex_calls == []

        # 2. Room-wide stop_run without run_id (and empty run_id) cancels both active and queued seats.
        started.clear()
        release.clear()
        cancelled.clear()
        r2 = dispatch("send", "serial-2", prompt="run both again")
        assert started.wait(5)

        stop_all = dispatch("stop_run", "stop-room-all", run_id="")
        assert set(stop_all["stopped"]) == {"gemini", "code"}
        assert cancelled.wait(3)
        fin2 = wait_terminal(r2["run_id"])
        assert fin2["seat_states"]["gemini"]["status"] == "cancelled"
        assert fin2["seat_states"]["code"]["status"] == "cancelled"
        assert fin2["status"] == "cancelled"
        assert codex_calls == []
    finally:
        release.set()
        cancelled.set()
        orch.close()
        log.close()


def test_seat_replacement_requires_separate_access_change(tmp_path):
    log = EventLog(tmp_path / "room.db")
    orch = ConcileOrchestrator(event_log=log, agy=_FakeAgy(), codex=_FakeCodex(), claude=_FakeClaude())
    srv = concile_server.ConcileServer(orch)
    try:
        room = log.create_room(workspace_path=str(tmp_path), default_access_mode="read-only",
                               seat_configs=[{"handle": "alpha", "provider": "claude"}])
        rid = room["room_id"]

        def update(handle, access):
            provider = log.get_room(rid)["seat_configs"][0]["provider"]
            args = {"room_id": rid, "action": "update_seats", "client_request_id": f"{handle}-{access}-{provider}",
                    "seat_configs": [{"handle": handle, "provider": "codex", "access_mode": access}]}
            return srv.handle_rpc({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
                "name": "concile_app_dispatch", "arguments": args}})["result"]

        for handle, access in [("alpha", "workspace-edit"), ("beta", "full-access")]:
            assert update(handle, access).get("isError")
            assert log.get_room(rid)["seat_configs"] == room["seat_configs"]
        assert not update("beta", "read-only").get("isError")
        assert not update("beta", "full-access").get("isError")  # new request id after switching
        assert log.get_room(rid)["seat_configs"][0]["access_mode"] == "full-access"
    finally:
        orch.close()
        log.close()


def test_retired_work_check_is_journaled_as_failed_without_scheduling(tmp_path):
    log = EventLog(tmp_path / "check-now.db")
    orch = ConcileOrchestrator(event_log=log, claude=_FakeClaude())
    srv = concile_server.ConcileServer(orch)
    try:
        rid = log.create_room(workspace_path=str(tmp_path), seat_configs=[
            {"handle": "observer", "provider": "claude", "access_mode": "read-only", "enabled": True},
        ])["room_id"]
        job = log.put_work_item(rid, kind="job", source="user", target="observer", state="running",
                                reference="queue:export-2", origin="check", summary="Export")

        def check(value, request):
            args = {"action": "work_check", "room_id": rid, "work_item_id": job["item_id"],
                    "work_revision": 1, "work_check_now": value, "client_request_id": request}
            return srv.handle_rpc({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
                "name": "concile_app_dispatch", "arguments": args}})

        for flag in (False, True):
            key = "legacy-now" if flag else "legacy-scheduled"
            for _ in range(2):
                assert check(flag, key)["result"]["isError"]
            assert orch.ledger.get_request(key, scope_room_id=rid)["status"] == "failed"
        assert not orch.scheduler.list_schedules()
        assert log.get_work_item(rid, job["item_id"]) == job
    finally:
        orch.close()
        log.close()


def test_room_design_is_shared_per_room_and_removed_on_delete(tmp_path):
    path = tmp_path / "design.db"
    log = EventLog(path)
    orch = ConcileOrchestrator(event_log=log)
    srv = concile_server.ConcileServer(orch)
    try:
        first = log.create_room(title="First")
        second = log.create_room(title="Second")
        rid = first["room_id"]
        assert first["design"] == second["design"] == "matte"
        # Rooms from the preview may still carry the retired palette in metadata.
        log.set_meta("design:" + rid, "classic")
        assert log.get_room(rid)["design"] == "matte"
        for design in ("metal", "matte", "metal"):
            result = srv.handle_rpc({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
                "name": "concile_app_dispatch", "arguments": {"room_id": rid, "action": "update_room", "design": design},
            }})["result"]
            assert not result["isError"], result["structuredContent"]
            assert result["structuredContent"]["room"]["design"] == design
        assert log.ensure_room(room_id=rid, layout="split", design="unknown")["design"] == "metal"
        assert log.get_room(second["room_id"])["design"] == "matte"
    finally:
        orch.close()
        log.close()
    reopened = EventLog(path)
    try:
        assert reopened.get_room(rid)["design"] == "metal"
        assert reopened.delete_room(rid)
        assert reopened.get_meta("design:" + rid) == ""
    finally:
        reopened.close()
