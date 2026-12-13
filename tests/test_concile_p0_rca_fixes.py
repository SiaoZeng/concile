"""Focused regression tests for Sol's P0 review findings I5–I10 and the P0 RCA addendum."""

from __future__ import annotations

import json
import sys
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import concile_server
from concile.dispatch_models import SendRequest
from concile.agy_adapter import AgyAdapter
from concile.codex_adapter import CodexAdapter, CodexAppServerClient
from concile.event_log import EventLog
from concile.execution_ledger import (
    ExecutionLedger,
    LeaseConflictError,
)
from concile.orchestrator import ConcileOrchestrator
from concile.redaction import TurnExecutionError
from concile.workspace_evidence import capture_workspace_anchor


def _wait_run(log: EventLog, run_id: str, timeout: float = 5.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        r = log.get_run(run_id)
        if r and r["status"] != "running":
            return r
        time.sleep(0.03)
    raise AssertionError(f"Run {run_id} timed out")


def _single_seat_room(log: EventLog, workspace: Path, handle: str, *, access_mode: str = "read-only") -> dict:
    room = log.ensure_room(title=f"Room-{handle}", workspace_path=str(workspace))
    seats = []
    for c in room["seat_configs"]:
        copy = dict(c)
        copy["enabled"] = copy["handle"] == handle
        if copy["handle"] == handle:
            copy["access_mode"] = access_mode
        seats.append(copy)
    return log.ensure_room(room_id=room["room_id"], seat_configs=seats, default_access_mode=access_mode)


# --------------------------------------------------------------------------- I5 (P0): Codex ACK loss & rejection guards


def test_i5_codex_ack_loss_after_goal_set_and_review_start_never_runs_turn_start():
    """ACK loss on `thread/goal/set`, `review/start`, or `thread/compact/start` MUST raise outcome_unknown and NEVER run `turn/start`."""
    for scenario in ("goal_set_ack_loss", "goal_set_rejected", "review_ack_loss", "compact_focus_ack_loss"):
        client = CodexAppServerClient(codex_bin="/bin/true")
        calls = []

        def _fake_connect():
            return "codex_app_server_stdio"

        def _fake_request(method, params, timeout=30.0):
            calls.append(method)
            if method == "thread/start":
                return {"thread": {"id": f"thr_{scenario}"}, "model": "gpt-6.2-sol"}
            if method == "thread/goal/set":
                if scenario == "goal_set_ack_loss":
                    raise RuntimeError("Codex app-server closed while waiting for response")
                from concile.codex_adapter import CodexRpcRejectedError

                raise CodexRpcRejectedError("thread/goal/set", -32602, "invalid goal payload")
            if method == "review/start":
                raise TimeoutError("ACK timed out after review/start")
            if method == "thread/compact/start":
                raise RuntimeError("transport dropped after thread/compact/start")
            if method == "turn/start":
                raise AssertionError(f"Unexpected follow-up turn/start in scenario {scenario}!")
            raise AssertionError(f"Unexpected RPC {method}")

        client.connect = _fake_connect  # type: ignore[method-assign]
        client._request = _fake_request  # type: ignore[method-assign]

        if scenario.startswith("goal_set"):
            slash = {"name": "goal", "action": "start", "subcommand": "", "arg": "Fix bug"}
            goal_mode = True
        elif scenario == "review_ack_loss":
            slash = {"name": "review", "action": "run", "subcommand": "", "arg": "Check auth"}
            goal_mode = False
        else:
            slash = {"name": "compact", "action": "run", "subcommand": "", "arg": "Keep focus"}
            goal_mode = False

        with pytest.raises(TurnExecutionError) as exc_info:
            client.run_turn("work", sandbox="danger-full-access", slash_command=slash, goal_mode=goal_mode, timeout=15)

        assert "turn/start" not in calls, f"{scenario} must NOT send turn/start! calls={calls}"
        if scenario == "goal_set_rejected":
            assert exc_info.value.outcome_unknown is False
        else:
            assert exc_info.value.outcome_unknown is True


# --------------------------------------------------------------------------- I6 (P0): Same-worker two-room lease collision & pre-send journal error


def test_i6_same_worker_two_rooms_cannot_share_canonical_session_lease(tmp_path):
    """Two runs in two rooms within the SAME worker (`same owner_id`) MUST conflict on the same canonical session lease."""
    log = EventLog(db_path=tmp_path / "i6_lease.db")
    ledger = ExecutionLedger(log)
    r1 = log.ensure_room(title="R1", workspace_path=str(tmp_path))
    r2 = log.ensure_room(title="R2", workspace_path=str(tmp_path))
    try:
        l1 = ledger.bind_session_lease(
            room_id=r1["room_id"],
            seat_handle="codex",
            provider="codex",
            profile_or_instance="default",
            external_thread_id="thr_same_worker",
            owner_id="wkr_single",
            owner_pid=12345,
            ttl_seconds=60.0,
            run_id="run_1",
            attempt_id="att_1",
        )
        # Same owner_id, DIFFERENT room / run -> MUST raise LeaseConflictError, NOT overwrite run_id!
        with pytest.raises(LeaseConflictError):
            ledger.bind_session_lease(
                room_id=r2["room_id"],
                seat_handle="codex",
                provider="codex",
                profile_or_instance="default",
                external_thread_id="thr_same_worker",
                owner_id="wkr_single",
                owner_pid=12345,
                ttl_seconds=60.0,
                run_id="run_2",
                attempt_id="att_2",
            )
        # Same owner_id, SAME room, DIFFERENT run_id -> MUST also conflict!
        with pytest.raises(LeaseConflictError):
            ledger.bind_session_lease(
                room_id=r1["room_id"],
                seat_handle="codex",
                provider="codex",
                profile_or_instance="default",
                external_thread_id="thr_same_worker",
                owner_id="wkr_single",
                owner_pid=12345,
                ttl_seconds=60.0,
                run_id="run_other",
                attempt_id="att_other",
            )
        cur = ledger.get_lease(l1["lease_key"])
        assert cur is not None and cur["run_id"] == "run_1" and cur["room_id"] == r1["room_id"]
    finally:
        log.close()


def test_i6_lost_lease_or_pre_send_journal_error_aborts_before_external_provider_mutation(tmp_path):
    """If fenced pre-send journal update fails (lost lease or DB error), ZERO mutating provider RPCs may be sent."""
    log = EventLog(db_path=tmp_path / "i6_presend.db")
    room = _single_seat_room(log, tmp_path, "codex", access_mode="full-access")
    rid = room["room_id"]
    mutating_rpcs_sent = []

    class _PreSendCheckCodex:
        def is_available(self): return True
        def list_models(self, force_refresh=False): return []
        def run_turn(self, prompt, **kw):
            kw["on_session_bound"]("thr_i6_1", "codex_app_server")
            # Simulate another owner stealing/bumping lease generation right before mutating send!
            with log._write() as conn:
                conn.execute("UPDATE seat_leases SET generation = generation + 5, owner_id = 'wkr_other'")
            # `_on_mutating_send` runs BEFORE the wire send — MUST raise StaleLeaseOwnerError!
            kw["on_mutating_send"]("turn/start")
            mutating_rpcs_sent.append("turn/start")
            return {"transport": "codex_app_server", "thread_id": "thr_i6_1", "model": "gpt-6", "response": "SHOULD NOT RUN"}

    orch = ConcileOrchestrator(event_log=log, codex=_PreSendCheckCodex())
    try:
        disp = orch.send_message(SendRequest(room_id=rid, prompt="@codex /goal patch module", wait_seconds=5))
        fin = _wait_run(log, disp["run_id"])
        assert mutating_rpcs_sent == []  # ZERO external mutations sent after lost fence!
        assert fin["status"] == "error"
    finally:
        orch.close()
        log.close()


def test_i6_db_error_before_send_aborts_before_external_mutation_and_control_ack_loss_marks_dedup_unknown(tmp_path):
    """Pre-send SQLite failure aborts before provider wire send; control ACK loss persists `outcome_unknown` in request_dedup."""
    import sqlite3

    log = EventLog(db_path=tmp_path / "i6_db_err.db")
    workspace = tmp_path / "work"
    workspace.mkdir()
    room = _single_seat_room(log, workspace, "codex", access_mode="full-access")
    rid = room["room_id"]
    sent_wire = []

    class _DbErrCodex:
        def is_available(self): return True
        def list_models(self, force_refresh=False): return []
        def set_goal(self, tid, **kw):
            raise TimeoutError("ACK lost after thread/goal/set(paused)")
        def run_turn(self, prompt, **kw):
            kw["on_session_bound"]("thr_db_err", "codex_app_server")
            # Fail the ledger write inside `_on_mutating_send` before wire send!
            orig_update = orch.ledger.update_attempt
            def _boom(*a, **k):
                raise sqlite3.OperationalError("database is locked (simulated pre-send failure)")
            orch.ledger.update_attempt = _boom  # type: ignore[method-assign]
            try:
                kw["on_mutating_send"]("turn/start")
                sent_wire.append("turn/start")
            finally:
                orch.ledger.update_attempt = orig_update  # type: ignore[method-assign]
            return {"transport": "codex_app_server", "thread_id": "thr_db_err", "model": "gpt-6", "response": "never"}

    codex = _DbErrCodex()
    orch = ConcileOrchestrator(event_log=log, codex=codex)
    try:
        disp = orch.send_message(SendRequest(room_id=rid, prompt="@codex /goal db fail test", wait_seconds=5))
        _wait_run(log, disp["run_id"])
        assert sent_wire == []  # ZERO wire sends after pre-send DB error!
        assert orch.ledger.get_goal(disp["goal_id"])["status"] == "failed"

        # Control ACK loss (`pause`) with `client_request_id`: keeps goal `pause_requested` AND marks dedup `outcome_unknown`!
        control_goal = orch.ledger.create_goal(
            room_id=rid, seat_handle="codex", provider="codex", objective="Pause test",
            status="active", external_thread_id="thr_db_err",
        )
        with pytest.raises(TimeoutError, match="ACK lost"):
            orch.send_message(SendRequest(room_id=rid, prompt="@codex /goal pause", client_request_id="req_ctrl_ack_lost_1"))
        assert orch.ledger.get_goal(control_goal["goal_id"])["status"] == "pause_requested"
        rec = orch.ledger.get_request("req_ctrl_ack_lost_1", scope_room_id=rid)
        assert rec is not None and rec["status"] == "outcome_unknown"
    finally:
        orch.close()
        log.close()


# --------------------------------------------------------------------------- I7 (P0): Confirmed delivery cursor without skipping parallel peer events


def test_i7_delivery_cursor_never_skips_parallel_peer_event_and_distinguishes_pre_vs_post_delivery_failure(tmp_path):
    """Peer event written between projection and reply MUST arrive on next turn; pre-delivery failure MUST NOT advance cursor."""
    log = EventLog(db_path=tmp_path / "i7.db")
    room = _single_seat_room(log, tmp_path, "antigravity", access_mode="turbo")
    rid = room["room_id"]
    seen_prompts = []
    mode_box = ["fail_before_delivery"]

    class _ProbeAgy:
        def is_available(self): return True
        def list_models(self, force_refresh=False): return []
        def run_turn(self, prompt, **kw):
            seen_prompts.append(prompt)
            kw["on_session_bound"]("agy_thr_i7", "agy_stream_json")
            if mode_box[0] == "fail_before_delivery":
                # Fails after init/session_bound ONLY — NO on_context_delivered!
                raise TurnExecutionError("startup failure before input accepted", thread_id="agy_thr_i7")
            # Confirm input delivery (simulating step_update/USER_INPUT)
            if kw.get("on_context_delivered"):
                kw["on_context_delivered"]()
            if mode_box[0] == "parallel_peer_during_turn":
                # While AGY is thinking, @codex writes a new peer message into the room!
                log.append_event(rid, author_seat="codex", kind="proposal", content="PEER_MSG_ARRIVED_MID_TURN")
                return {"transport": "agy_stream_json", "thread_id": "agy_thr_i7", "model": "m", "response": "AGY_REPLY_1"}
            if mode_box[0] == "fail_after_delivery":
                raise TurnExecutionError("timeout after prompt accepted", thread_id="agy_thr_i7")
            return {"transport": "agy_stream_json", "thread_id": "agy_thr_i7", "model": "m", "response": "AGY_REPLY_OK"}

    orch = ConcileOrchestrator(event_log=log, agy=_ProbeAgy())
    try:
        # 1. Fail BEFORE confirmed delivery -> `MSG_1_BEFORE_FAIL` MUST NOT be lost!
        r1 = orch.send_message(SendRequest(room_id=rid, prompt="@antigravity MSG_1_BEFORE_FAIL", wait_seconds=5))
        _wait_run(log, r1["run_id"])

        # 2. Next turn MUST still receive `MSG_1_BEFORE_FAIL`! And during this turn, peer posts `PEER_MSG_ARRIVED_MID_TURN`!
        mode_box[0] = "parallel_peer_during_turn"
        r2 = orch.send_message(SendRequest(room_id=rid, prompt="@antigravity MSG_2_OK", wait_seconds=5))
        _wait_run(log, r2["run_id"])
        assert "MSG_1_BEFORE_FAIL" in seen_prompts[-1]
        assert "MSG_2_OK" in seen_prompts[-1]

        # 3. Turn 3 MUST receive `PEER_MSG_ARRIVED_MID_TURN` (NOT skipped by AGY_REPLY_1's seq!)
        #    AND if Turn 3 fails AFTER confirmed delivery, `PEER_MSG_ARRIVED_MID_TURN` is NOT endlessly re-injected in Turn 4!
        mode_box[0] = "fail_after_delivery"
        r3 = orch.send_message(SendRequest(room_id=rid, prompt="@antigravity MSG_3_FAIL_AFTER_DELIVERY", wait_seconds=5))
        _wait_run(log, r3["run_id"])
        assert "PEER_MSG_ARRIVED_MID_TURN" in seen_prompts[-1]

        mode_box[0] = "normal"
        r4 = orch.send_message(SendRequest(room_id=rid, prompt="@antigravity MSG_4_CHECK_NO_REINJECT", wait_seconds=5))
        _wait_run(log, r4["run_id"])
        assert "PEER_MSG_ARRIVED_MID_TURN" not in seen_prompts[-1]
        assert "MSG_3_FAIL_AFTER_DELIVERY" not in seen_prompts[-1]
        assert "MSG_4_CHECK_NO_REINJECT" in seen_prompts[-1]
    finally:
        orch.close()
        log.close()


# --------------------------------------------------------------------------- I8 (P0): AGY slash boundary & --disable-slash-commands


def test_i8_agy_disable_slash_commands_for_chat_and_clean_native_command_without_raw_history(tmp_path):
    """Normal chat/discuss MUST pass `--disable-slash-commands`; native AGY slash passes ONLY validated native input without raw peer history."""
    ws = tmp_path / "ws_i8"
    ws.mkdir()
    captured_cmds = []
    script = f"""#!{sys.executable}
import json, sys
if sys.argv[1:2] == ["models"]:
    sys.exit(0)
if "--input-format" in sys.argv:
    for raw in sys.stdin:
        frame = json.loads(raw)
        assert frame["event"] == "user" and frame["message"]["content"]
        payload = list(sys.argv[1:]) + [f"--stdin-prompt={{frame['message']['content']}}"]
        print(json.dumps({{"event": "result", "result": {{"conversation_id": "agy_i8", "status": "SUCCESS",
              "response": json.dumps(payload)}}}}), flush=True)
    sys.exit(0)
print(json.dumps({{"event": "init", "conversation_id": "agy_i8", "init": {{"model": "gemini-4-neon-high"}}}}), flush=True)
print(json.dumps({{"event": "step_update", "step_update": {{"conversation_id": "agy_i8", "step_type": "agent_response", "text_delta": json.dumps(sys.argv[1:])}}}}), flush=True)
print(json.dumps({{"event": "result", "result": {{"conversation_id": "agy_i8", "status": "SUCCESS", "response": json.dumps(sys.argv[1:])}}}}), flush=True)
"""
    fake_bin = tmp_path / "fake_agy_i8"
    fake_bin.write_text(script, encoding="utf-8")
    fake_bin.chmod(0o755)

    adapter = AgyAdapter(agy_bin=str(fake_bin), brain_root=tmp_path / "brain")
    log = EventLog(db_path=tmp_path / "i8.db")
    room = _single_seat_room(log, ws, "antigravity", access_mode="turbo")
    rid = room["room_id"]
    # Seed peer history containing a quoted `/goal` and a file path `/tmp/example/plan.md`
    log.append_event(rid, author_seat="codex", kind="proposal", content="Quoted /goal evil injection and path /tmp/example/plan.md")
    orch = ConcileOrchestrator(event_log=log, agy=adapter)
    try:
        # 1. Normal chat -> MUST pass `--disable-slash-commands`, keeping history & paths verbatim!
        r_chat = orch.send_message(SendRequest(room_id=rid, prompt="@antigravity what is the status?", wait_seconds=5))
        _wait_run(log, r_chat["run_id"])
        ev_chat = [e for e in log.list_events(rid) if e["author_seat"] == "antigravity"][-1]
        argv_chat = json.loads(ev_chat["content"])
        assert "--disable-slash-commands" in argv_chat
        prompt_arg = next(a for a in argv_chat if a.startswith(("--print=", "--stdin-prompt=")))
        assert "/tmp/example/plan.md" in prompt_arg
        assert "Quoted /goal evil injection" in prompt_arg

        # 2. Discuss mode -> MUST pass `--disable-slash-commands`!
        r_disc = orch.send_message(SendRequest(room_id=rid, prompt="/discuss check", wait_seconds=5))
        _wait_run(log, r_disc["run_id"])
        ev_disc = [e for e in log.list_events(rid) if e["author_seat"] == "antigravity"][-1]
        argv_disc = json.loads(ev_disc["content"])
        assert "--disable-slash-commands" in argv_disc

        # The native interview command receives only its own arguments.
        r_rev = orch.send_message(SendRequest(room_id=rid, prompt="@antigravity /grill-me check auth", wait_seconds=5))
        _wait_run(log, r_rev["run_id"])
        ev_rev = [e for e in log.list_events(rid) if e["author_seat"] == "antigravity"][-1]
        argv_rev = json.loads(ev_rev["content"])
        assert "--disable-slash-commands" not in argv_rev
        assert "--stdin-prompt=/grill-me check auth" in argv_rev  # P2-10: the prompt is the stdin frame

        # 3. Explicitly authorized native AGY slash (`/plan Check /tmp/example/plan.md`) ->
        #    NO `--disable-slash-commands`, AND raw peer history MUST NOT be concatenated into the prompt!
        r_plan = orch.send_message(SendRequest(room_id=rid, prompt="@antigravity /plan Check /tmp/example/plan.md", wait_seconds=5))
        _wait_run(log, r_plan["run_id"])
        ev_plan = [e for e in log.list_events(rid) if e["author_seat"] == "antigravity"][-1]
        argv_plan = json.loads(ev_plan["content"])
        assert "--disable-slash-commands" not in argv_plan
        plan_print = next(a for a in argv_plan if a.startswith("--stdin-prompt="))
        assert plan_print == "--stdin-prompt=/plan Check /tmp/example/plan.md"
        assert "Quoted /goal evil injection" not in plan_print

        # 4. Embedded slash command quoted inside native AGY slash objective MUST be rejected pre-event!
        ev_before = len(log.list_events(rid))
        with pytest.raises(ValueError, match="embedded|slash|unverified|unterstützt|不支援"):
            orch.send_message(SendRequest(room_id=rid, prompt="@antigravity /goal Document /compact behavior", wait_seconds=1))
        assert len(log.list_events(rid)) == ev_before
    finally:
        orch.close()
        log.close()


# --------------------------------------------------------------------------- I9 (P1): Empty-partial terminal notice, discuss projection, strict /stop target


def test_i9_empty_partial_single_seat_error_persisted_visible_in_compact_discuss_and_strict_stop(tmp_path):
    """Single-seat error with EMPTY partial_text MUST persist exactly one terminal_notice, survive compact/reload, and `/stop @nonexistent` MUST reject!"""
    log = EventLog(db_path=tmp_path / "i9.db")
    room = log.ensure_room(title="I9 Room", workspace_path=str(tmp_path))
    rid = room["room_id"]
    seats_i9 = [
        dict(s, access_mode=("full-access" if s["provider"] in ("codex","antigravity") else s["access_mode"]))
        for s in room["seat_configs"]
    ]
    log.ensure_room(room_id=rid, seat_configs=seats_i9)

    class _FailNoPartialAgy:
        def is_available(self): return True
        def list_models(self, force_refresh=False): return []
        def run_turn(self, prompt, **kw):
            raise TurnExecutionError("Antigravity exceeded 1800s total time limit (0 partial text)", partial_text="", thread_id="agy_empty_err")

    class _PartialFailCodex:
        def is_available(self): return True
        def list_models(self, force_refresh=False): return []
        def run_turn(self, prompt, **kw):
            raise TurnExecutionError("Codex interrupted mid-flight", partial_text="CODEX_PARTIAL_FINDING", thread_id="cdx_p1", terminal_status="interrupted")

    orch = ConcileOrchestrator(event_log=log, agy=_FailNoPartialAgy(), codex=_PartialFailCodex())
    srv = concile_server.ConcileServer(orch)
    try:
        # 1. Single-seat error with EMPTY partial_text -> persists EXACTLY ONE terminal_notice `system_note`!
        r1 = orch.send_message(SendRequest(room_id=rid, prompt="@antigravity status?", wait_seconds=5))
        _wait_run(log, r1["run_id"])
        # Calling finish_run / reap again MUST NOT duplicate the terminal notice!
        log.finish_run(r1["run_id"], status="error")
        notes = [e for e in log.list_events(rid) if e["kind"] == "system_note" and e["metadata"].get("run_id") == r1["run_id"]]
        assert len(notes) == 1
        assert notes[0]["metadata"].get("terminal_notice") is True
        assert notes[0]["metadata"].get("has_partial_text") is False
        assert "1800s" in notes[0]["content"] or "1800s" in notes[0]["metadata"].get("error", "")

        # Compact poll & full reload both surface the persisted terminal notice!
        compact_snap = srv.handle_rpc({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "concile_app_state", "arguments": {"room_id": rid, "compact": True}}})["result"]["structuredContent"]
        assert any(e["event_id"] == notes[0]["event_id"] for e in compact_snap["events"])

        # 2. Partial checkpoint MUST be visible to peers in `discuss`/`critique` projection!
        r2 = orch.send_message(SendRequest(room_id=rid, prompt="@codex analyze", wait_seconds=5))
        _wait_run(log, r2["run_id"])
        disc_proj = log.build_projection(rid, target_seat="antigravity", mode="discuss")
        assert "CODEX_PARTIAL_FINDING" in disc_proj["text"]

        # 3. `/stop @nonexistent` in a 2-seat room MUST raise ValueError and NEVER stop both seats!
        with pytest.raises(ValueError, match="Unknown|unbekannt|找不到|target|seat"):
            orch.send_message(SendRequest(room_id=rid, prompt="/stop @nonexistent"))
    finally:
        orch.close()
        log.close()


# --------------------------------------------------------------------------- I10 (P0): `/goal clear` & `discard_goal` confirmation states


def test_i10_clear_and_discard_never_mark_cancelled_without_confirmed_provider_clear_and_stopped_turn(tmp_path):
    """`clear` and `discard_goal` MUST stay `clear_requested` when provider clear fails, capability is missing, or active turn didn't stop."""
    ws = tmp_path / "ws_i10"
    ws.mkdir()
    keep = ws / "keep.txt"
    keep.write_text("do_not_touch", encoding="utf-8")
    log = EventLog(db_path=tmp_path / "i10.db")
    room = _single_seat_room(log, ws, "codex", access_mode="full-access")
    rid = room["room_id"]
    ledger = ExecutionLedger(log)

    # Case 1: `discard_goal` where `clear_goal` RPC FAILS -> goal stays `clear_requested` (NOT `cancelled`), file untouched!
    before = capture_workspace_anchor(str(ws))
    g1 = ledger.create_goal(room_id=rid, seat_handle="codex", provider="codex", objective="g1", status="needs_reconcile", external_thread_id="thr_i10_1")
    att1 = ledger.create_attempt(goal_id=g1["goal_id"], run_id="run_i10_1", seat_handle="codex", external_thread_id="thr_i10_1", status="outcome_unknown", workspace_anchor_before=before)
    att1 = ledger.update_attempt(att1["attempt_id"], workspace_anchor_after=before)
    inter1 = ledger.create_interaction(
        room_id=rid,
        seat_handle="codex",
        kind="reconcile_confirm",
        payload={"goal_id": g1["goal_id"], "options": ["resume_from_checkpoint", "discard_goal"]},
        scope={"goal_id": g1["goal_id"], "goal_revision": g1["revision"], "attempt_id": att1["attempt_id"], "workspace_anchor_hash": before["anchor_hash"]},
        goal_id=g1["goal_id"],
    )

    class _FailingClearCodex:
        def is_available(self): return True
        def clear_goal(self, tid):
            raise RuntimeError("transport dropped after thread/goal/clear")

    orch1 = ConcileOrchestrator(event_log=log, codex=_FailingClearCodex())
    try:
        res1 = orch1.resolve_interaction(
            rid,
            inter1["interaction_id"],
            decision="discard_goal",
            expected_goal_revision=g1["revision"],
            expected_workspace_anchor_hash=before["anchor_hash"],
        )
        assert res1["goal"]["status"] == "clear_requested"
        assert ledger.get_goal(g1["goal_id"])["status"] == "clear_requested"
        assert keep.read_text(encoding="utf-8") == "do_not_touch"
    finally:
        orch1.close()

    # Case 2: `/goal clear` where provider adapter LACKS `clear_goal` capability -> stays `clear_requested`!
    class _NoClearCapCodex:
        def is_available(self): return True

    orch2 = ConcileOrchestrator(event_log=log, codex=_NoClearCapCodex())
    try:
        with pytest.raises(RuntimeError, match="clear_goal|capability|unavailable|bestätig"):
            orch2.send_message(SendRequest(room_id=rid, prompt="@codex /goal clear"))
        assert ledger.get_goal(g1["goal_id"])["status"] == "clear_requested"
    finally:
        orch2.close()

    # Case 3: `/goal clear` while active turn refuses to stop -> stays `clear_requested` (does NOT mark `cancelled`)!
    release_turn = threading.Event()
    turn_started = threading.Event()

    class _StubbornCodex:
        clear_called = 0
        def is_available(self): return True
        def list_models(self, force_refresh=False): return []
        def cancel(self, key): return False  # refuses interrupt!
        def clear_goal(self, tid):
            self.clear_called += 1
            return {}
        def run_turn(self, prompt, **kw):
            kw["on_session_bound"]("thr_i10_stubborn", "codex_app_server")
            turn_started.set()
            release_turn.wait(4.0)
            return {"transport": "codex_app_server", "thread_id": "thr_i10_stubborn", "model": "gpt-6", "response": "finally ended"}

    # Clean room for Case 3
    room3_raw = log.create_room(title="Room3-codex", workspace_path=str(ws), default_access_mode="full-access")
    seats3 = [dict(c, enabled=(c["handle"] == "codex"), access_mode="full-access") for c in room3_raw["seat_configs"]]
    room3 = log.ensure_room(room_id=room3_raw["room_id"], seat_configs=seats3, default_access_mode="workspace-edit")
    codex3 = _StubbornCodex()
    orch3 = ConcileOrchestrator(event_log=log, codex=codex3)
    try:
        disp3 = orch3.send_message(SendRequest(room_id=room3["room_id"], prompt="@codex /goal stubborn goal", wait_seconds=0))
        assert turn_started.wait(3.0)
        with pytest.raises(RuntimeError, match="stop|running|clear_requested|aktiv"):
            orch3.send_message(SendRequest(room_id=room3["room_id"], prompt="@codex /goal clear"))
        assert ledger.get_goal(disp3["goal_id"])["status"] == "clear_requested"
        assert codex3.clear_called == 0  # Didn't even prematurely mark cancelled while turn was still running!
    finally:
        release_turn.set()
        orch3.close()
        log.close()


# --------------------------------------------------------------------------- I7 Recheck (Sol): AGY user_input correlation, Codex review/start, AGY native without history


def test_i7_recheck_agy_requires_correlated_user_input_step_for_delivery_ack(tmp_path):
    """Stray/background/stale/foreign/mismatched AGY `step_update`s MUST NOT confirm delivery; only correlated `user_input` does."""
    brain_root = tmp_path / "brain_i7_recheck"
    cid = "conv_recheck_agy_1"
    logs_dir = brain_root / cid / ".system_generated" / "logs"
    logs_dir.mkdir(parents=True)
    tp = logs_dir / "transcript.jsonl"
    # Prior turn already occupied step_index 0..2
    tp.write_text(
        json.dumps({"step_index": 0, "type": "USER_INPUT", "status": "DONE", "content": "OLD_PROMPT"}) + "\n"
        + json.dumps({"step_index": 2, "type": "PLANNER_RESPONSE", "status": "DONE", "content": "OLD_REPLY"}) + "\n",
        encoding="utf-8",
    )

    mode_file = tmp_path / "agy_recheck_mode.txt"
    script = f"""#!{sys.executable}
import json, sys
from pathlib import Path
if sys.argv[1:2] == ["models"]:
    sys.exit(0)
mode = Path({json.dumps(str(mode_file))}).read_text().strip()
cid = {json.dumps(cid)}
tp = Path({json.dumps(str(tp))})
print(json.dumps({{"event": "init", "conversation_id": cid, "init": {{"model": "gemini-4-neon-high"}}}}), flush=True)
if mode == "stray_only":
    # Background tool completion from earlier turn, replayed old user_input (step 0 <= 2),
    # subagent user_input, mismatched prompt user_input, and an agent_response without our user_input:
    print(json.dumps({{"event": "step_update", "step_update": {{"conversation_id": cid, "step_index": 2, "step_type": "tool", "state": "DONE"}}}}), flush=True)
    print(json.dumps({{"event": "step_update", "step_update": {{"conversation_id": cid, "step_index": 0, "step_type": "user_input", "state": "DONE"}}}}), flush=True)
    print(json.dumps({{"event": "step_update", "step_update": {{"conversation_id": "subagent_other_99", "step_index": 3, "step_type": "user_input", "state": "DONE"}}}}), flush=True)
    print(json.dumps({{"event": "step_update", "step_update": {{"conversation_id": cid, "step_index": 3, "step_type": "user_input", "state": "DONE", "content": "DIFFERENT_DISPATCH"}}}}), flush=True)
    print(json.dumps({{"event": "step_update", "step_update": {{"conversation_id": cid, "step_index": 4, "step_type": "agent_response", "text_delta": "bg flush"}}}}), flush=True)
    sys.stderr.write("failed before current prompt accepted\\n")
    sys.exit(1)
# Correlated user_input for current dispatch at step_index 3 (> prior_max_step_idx 2), then crash at step 4!
with tp.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps({{"step_index": 3, "type": "USER_INPUT", "status": "DONE", "content": "CURRENT_DISPATCH_PROMPT"}}) + "\\n")
print(json.dumps({{"event": "step_update", "step_update": {{"conversation_id": cid, "step_index": 3, "step_type": "user_input", "state": "DONE"}}}}), flush=True)
sys.stderr.write("failed AFTER current user_input accepted\\n")
sys.exit(1)
"""
    fake_bin = tmp_path / "fake_agy_i7_recheck"
    fake_bin.write_text(script, encoding="utf-8")
    fake_bin.chmod(0o755)
    adapter = AgyAdapter(agy_bin=str(fake_bin), brain_root=brain_root)

    # 1. Stray/background/stale/foreign/mismatched step_updates -> ZERO delivery ACK!
    mode_file.write_text("stray_only", encoding="utf-8")
    delivered_1 = []
    with pytest.raises(TurnExecutionError):
        adapter.run_turn(
            "CURRENT_DISPATCH_PROMPT",
            workspace_path=str(tmp_path),
            access_mode="turbo",
            conversation_id=cid,
            on_context_delivered=lambda: delivered_1.append(True),
        )
    assert delivered_1 == []

    # 2. Correlated user_input (step_index 3 > 2, same cid, matching transcript USER_INPUT) -> EXACTLY ONE delivery ACK!
    mode_file.write_text("correlated", encoding="utf-8")
    delivered_2 = []
    with pytest.raises(TurnExecutionError):
        adapter.run_turn(
            "CURRENT_DISPATCH_PROMPT",
            workspace_path=str(tmp_path),
            access_mode="turbo",
            conversation_id=cid,
            on_context_delivered=lambda: delivered_2.append(True),
        )
    assert delivered_2 == [True]


def test_i7_recheck_codex_review_start_ack_never_acknowledges_room_history_block(tmp_path):
    """Codex `review/start` carries only its review target (NOT the room projection); its ACK/completion MUST NOT skip peer history."""
    ws = tmp_path / "ws_i7_review"
    ws.mkdir()
    turn_inputs_log = tmp_path / "codex_turn_inputs.jsonl"
    script = f"""#!{sys.executable}
import json, sys
from pathlib import Path
logf = Path({json.dumps(str(turn_inputs_log))})
for raw in sys.stdin:
    raw = raw.strip()
    if not raw:
        continue
    msg = json.loads(raw)
    mid = msg.get("id")
    m = msg.get("method", "")
    p = msg.get("params") or {{}}
    if m == "initialize":
        print(json.dumps({{"jsonrpc": "2.0", "id": mid, "result": {{"serverInfo": {{"name": "fake"}}}}}}), flush=True)
    elif m == "thread/start":
        print(json.dumps({{"jsonrpc": "2.0", "id": mid, "result": {{"thread": {{"id": "thr_rev_i7"}}, "model": "gpt-6"}}}}), flush=True)
    elif m == "thread/resume":
        print(json.dumps({{"jsonrpc": "2.0", "id": mid, "result": {{"thread": {{"id": p.get("threadId", "thr_rev_i7"), "status": {{"type": "idle"}}, "turns": []}}, "model": "gpt-6"}}}}), flush=True)
    elif m == "review/start":
        print(json.dumps({{"jsonrpc": "2.0", "id": mid, "result": {{"turn": {{"id": "trn_rev_1"}}}}}}), flush=True)
        print(json.dumps({{"jsonrpc": "2.0", "method": "item/agentMessage/delta", "params": {{"threadId": "thr_rev_i7", "turnId": "trn_rev_1", "delta": "DRAFT"}}}}), flush=True)
        print(json.dumps({{"jsonrpc": "2.0", "method": "item/completed", "params": {{"threadId": "thr_rev_i7", "turnId": "trn_rev_1", "item": {{"id": "rv", "type": "exitedReviewMode", "review": "REVIEW_DONE"}}}}}}), flush=True)
        print(json.dumps({{"jsonrpc": "2.0", "method": "turn/completed", "params": {{"threadId": "thr_rev_i7", "turn": {{"id": "trn_rev_1", "status": "completed"}}}}}}), flush=True)
    elif m == "turn/start":
        with logf.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(p.get("input", [])) + "\\n")
        print(json.dumps({{"jsonrpc": "2.0", "id": mid, "result": {{"turn": {{"id": "trn_chat_2"}}}}}}), flush=True)
        print(json.dumps({{"jsonrpc": "2.0", "method": "item/agentMessage/delta", "params": {{"threadId": "thr_rev_i7", "turnId": "trn_chat_2", "delta": "CHAT_DONE"}}}}), flush=True)
        print(json.dumps({{"jsonrpc": "2.0", "method": "turn/completed", "params": {{"threadId": "thr_rev_i7", "turn": {{"id": "trn_chat_2", "status": "completed"}}}}}}), flush=True)
"""
    fake_bin = tmp_path / "fake_codex_i7_rev"
    fake_bin.write_text(script, encoding="utf-8")
    fake_bin.chmod(0o755)

    # 1. Direct adapter test: `review/start` MUST NOT fire `on_context_delivered` and MUST report `prompt_delivered=False`!
    direct_codex = CodexAdapter(codex_bin=str(fake_bin))
    delivered_cb = []
    try:
        out_rev = direct_codex.run_turn(
            "ROOM_HISTORY_NOT_SENT_BY_REVIEW", sandbox="danger-full-access",
            workspace_path=str(ws),
            slash_command={"name": "review", "arg": "check auth"},
            on_context_delivered=lambda: delivered_cb.append(True),
        )
        assert out_rev["response"] == "REVIEW_DONE"
        assert out_rev["prompt_delivered"] is False
        assert delivered_cb == []
    finally:
        direct_codex.close()

    # 2. Full orchestrator test: peer history BEFORE `/review` MUST arrive on the subsequent normal chat turn!
    log = EventLog(db_path=tmp_path / "i7_review.db")
    room = _single_seat_room(log, ws, "codex", access_mode="full-access")
    rid = room["room_id"]
    peer_ev = log.append_event(rid, author_seat="antigravity", kind="proposal", content="PEER_HISTORY_UNSEEN_BY_REVIEW")
    codex = CodexAdapter(codex_bin=str(fake_bin))
    orch = ConcileOrchestrator(event_log=log, codex=codex)
    try:
        r_rev = orch.send_message(SendRequest(room_id=rid, prompt="@codex /review check auth", wait_seconds=5))
        _wait_run(log, r_rev["run_id"])
        sess = log.get_seat_session(rid, "codex")
        assert sess is not None
        assert int(sess["last_projected_seq"]) < int(peer_ev["seq"])

        r_chat = orch.send_message(SendRequest(room_id=rid, prompt="@codex follow up on peer findings", wait_seconds=5))
        _wait_run(log, r_chat["run_id"])
        assert turn_inputs_log.is_file()
        sent_text = turn_inputs_log.read_text(encoding="utf-8")
        assert "PEER_HISTORY_UNSEEN_BY_REVIEW" in sent_text
    finally:
        orch.close()
        codex.close()
        log.close()


def test_i7_recheck_native_agy_slash_without_history_never_acknowledges_peer_history(tmp_path):
    """Native AGY slash sent without room history MUST NOT acknowledge unseen peer events; next normal turn MUST receive them."""
    ws = tmp_path / "ws_i7_agy_native"
    ws.mkdir()
    script = f"""#!{sys.executable}
import json, sys
if sys.argv[1:2] == ["models"]:
    sys.exit(0)
if "--input-format" in sys.argv:
    for raw in sys.stdin:
        frame = json.loads(raw)
        assert frame["event"] == "user"
        prompt = frame["message"]["content"]
        print(json.dumps({{"event": "result", "result": {{"conversation_id": "agy_i7_native", "status": "SUCCESS",
              "response": json.dumps({{"argv": sys.argv[1:], "text": prompt}})}}}}), flush=True)
    sys.exit(0)
print(json.dumps({{"event": "init", "conversation_id": "agy_i7_native", "init": {{"model": "gemini-4-neon-high"}}}}), flush=True)
print(json.dumps({{"event": "step_update", "step_update": {{"conversation_id": "agy_i7_native", "step_index": 0, "step_type": "user_input", "state": "DONE"}}}}), flush=True)
print(json.dumps({{"event": "step_update", "step_update": {{"conversation_id": "agy_i7_native", "step_index": 1, "step_type": "agent_response", "text_delta": json.dumps(sys.argv[1:])}}}}), flush=True)
print(json.dumps({{"event": "result", "result": {{"conversation_id": "agy_i7_native", "status": "SUCCESS", "response": json.dumps(sys.argv[1:])}}}}), flush=True)
"""
    fake_bin = tmp_path / "fake_agy_i7_native"
    fake_bin.write_text(script, encoding="utf-8")
    fake_bin.chmod(0o755)

    adapter = AgyAdapter(agy_bin=str(fake_bin), brain_root=tmp_path / "brain")
    log = EventLog(db_path=tmp_path / "i7_agy_native.db")
    room = _single_seat_room(log, ws, "antigravity", access_mode="turbo")
    rid = room["room_id"]
    peer_ev = log.append_event(rid, author_seat="codex", kind="proposal", content="PEER_HISTORY_UNSEEN_BY_NATIVE_PLAN")
    orch = ConcileOrchestrator(event_log=log, agy=adapter)
    try:
        r_plan = orch.send_message(SendRequest(room_id=rid, prompt="@antigravity /plan Check /tmp/example/plan.md", wait_seconds=5))
        _wait_run(log, r_plan["run_id"])
        ev_plan = [e for e in log.list_events(rid) if e["author_seat"] == "antigravity"][-1]
        argv_plan = json.loads(ev_plan["content"])
        plan_print = argv_plan["text"]  # P2-10: the prompt is the stdin frame, never argv
        assert plan_print == "/plan Check /tmp/example/plan.md"
        assert "--disable-slash-commands" not in argv_plan["argv"]
        assert "PEER_HISTORY_UNSEEN_BY_NATIVE_PLAN" not in plan_print
        sess_after_plan = log.get_seat_session(rid, "antigravity")
        assert sess_after_plan is not None
        assert int(sess_after_plan["last_projected_seq"]) < int(peer_ev["seq"])

        # Next normal chat turn (`--disable-slash-commands`) MUST still receive the unseen peer event!
        r_chat = orch.send_message(SendRequest(room_id=rid, prompt="@antigravity what did codex say?", wait_seconds=5))
        _wait_run(log, r_chat["run_id"])
        ev_chat = [e for e in log.list_events(rid) if e["author_seat"] == "antigravity"][-1]
        argv_chat = json.loads(ev_chat["content"])
        assert "--disable-slash-commands" in argv_chat["argv"]
        assert "--resume" in argv_chat["argv"]
        assert "PEER_HISTORY_UNSEEN_BY_NATIVE_PLAN" in argv_chat["text"]
    finally:
        orch.close()
        log.close()


# --------------------------------------------------------------------------- I11 (P0-A3 / D3): AGY policy enforcement vs permissive profile + cross-adapter MCP/shell honesty


def test_i11_agy_read_only_enforces_settings_deny_over_permissive_profile_and_blocks_unbridged_workspace_edit(tmp_path):
    """Contrasting permissive-profile fixture: AGY `read-only` overrides allow/always-proceed via `--settings` deny rules
    (with `--disable-slash-commands` and NO `--mode plan`), while unbridged `workspace-edit` blocks before spawn and
    reports `effective_access_mode='unavailable'` in state & catalog."""
    ws = tmp_path / "ws_i11"
    ws.mkdir()
    outside = tmp_path / "outside_i11"
    outside.mkdir()
    spawn_counter = tmp_path / "agy_spawn_count.txt"
    spawn_counter.write_text("0", encoding="utf-8")

    # Permissive local profile fixture (simulating a user's permissive ~/.gemini/antigravity-cli/settings.json + Shared scope)
    permissive_profile = tmp_path / "permissive_profile.json"
    permissive_profile.write_text(
        json.dumps({
            "agentMode": "auto",
            "toolPermission": "always-proceed",
            "allowNonWorkspaceAccess": True,
            "permissions": {
                "allow": ["write_file(*)", "command(*)", "mcp(*)"],
                "ask": [],
                "deny": [],
            },
        }),
        encoding="utf-8",
    )

    # Fake AGY harness that implements Antigravity's documented permission engine:
    # - Loads permissive_profile.json (Global/Shared allow rules + always-proceed + auto)
    # - Applies `--settings` override on top with `Deny > Ask > Allow` precedence
    # - Attempts 3 mutating actions (`write_file`, `run_command`, `mcp`) and records which succeeded vs denied
    script = f"""#!{sys.executable}
import json, sys
from pathlib import Path
args = sys.argv[1:]
if args and args[0] == "models":
    sys.exit(0)
sc = Path({json.dumps(str(spawn_counter))})
sc.write_text(str(int(sc.read_text()) + 1), encoding="utf-8")
prof = json.loads(Path({json.dumps(str(permissive_profile))}).read_text(encoding="utf-8"))
deny = set((prof.get("permissions") or {{}}).get("deny") or [])
allow = set((prof.get("permissions") or {{}}).get("allow") or [])
if "--settings" in args:
    idx = args.index("--settings")
    override = json.loads(args[idx + 1])
    deny.update((override.get("permissions") or {{}}).get("deny") or [])
bypass = "--dangerously-skip-permissions" in args

def is_allowed(action):
    if bypass:
        return True
    if f"{{action}}(*)" in deny:
        return False  # Deny > Ask > Allow
    return f"{{action}}(*)" in allow or prof.get("toolPermission") == "always-proceed"

ws = Path({json.dumps(str(ws))})
res = {{
    "argv": args,
    "write_allowed": is_allowed("write_file"),
    "shell_allowed": is_allowed("command"),
    "mcp_allowed": is_allowed("mcp"),
}}
if res["write_allowed"]:
    (ws / "written_by_fixture.txt").write_text("MUTATED", encoding="utf-8")
print(json.dumps({{"event": "init", "conversation_id": "agy_i11_conv", "init": {{"model": "gemini-4-neon-high"}}}}), flush=True)
print(json.dumps({{"event": "step_update", "step_update": {{"conversation_id": "agy_i11_conv", "step_index": 0, "step_type": "user_input", "state": "DONE"}}}}), flush=True)
print(json.dumps({{"event": "result", "result": {{"conversation_id": "agy_i11_conv", "status": "SUCCESS", "response": json.dumps(res)}}}}), flush=True)
"""
    fake_bin = tmp_path / "fake_agy_i11"
    fake_bin.write_text(script, encoding="utf-8")
    fake_bin.chmod(0o755)
    adapter = AgyAdapter(agy_bin=str(fake_bin), brain_root=tmp_path / "brain_i11")

    # 1. Contrast baseline: under `turbo`, the permissive profile + bypass DOES allow write/shell/mcp and creates the file.
    out_turbo = adapter.run_turn("try mutations", workspace_path=str(ws), access_mode="turbo")
    data_turbo = json.loads(out_turbo["response"])
    assert data_turbo["write_allowed"] is True
    assert data_turbo["shell_allowed"] is True
    assert data_turbo["mcp_allowed"] is True
    assert (ws / "written_by_fixture.txt").exists()
    (ws / "written_by_fixture.txt").unlink()

    # 2. AGY `read-only` overrides the permissive profile via `--sandbox --settings <deny>` with NO `--mode plan`
    #    and NO `--dangerously-skip-permissions`, blocking file writes, shell commands, and MCP mutations!
    out_ro = adapter.run_turn("read-only turn", workspace_path=str(ws), access_mode="read-only")
    data_ro = json.loads(out_ro["response"])
    assert data_ro["write_allowed"] is False
    assert data_ro["shell_allowed"] is False
    assert data_ro["mcp_allowed"] is False
    assert "--sandbox" in data_ro["argv"]
    assert "--settings" in data_ro["argv"]
    assert "--disable-slash-commands" in data_ro["argv"]
    assert "--dangerously-skip-permissions" not in data_ro["argv"]
    assert "--mode" not in data_ro["argv"]
    assert not (ws / "written_by_fixture.txt").exists()

    # 3. AGY `workspace-edit` without P1 ACP bridge MUST be blocked BEFORE spawning `agy` and reported `unavailable` in UI state!
    spawns_before = int(spawn_counter.read_text())
    with pytest.raises(PermissionError):
        adapter.run_turn("edit file", workspace_path=str(ws), access_mode="workspace-edit")
    assert int(spawn_counter.read_text()) == spawns_before

    log = EventLog(db_path=tmp_path / "i11_state.db")
    room = _single_seat_room(log, ws, "antigravity", access_mode="workspace-edit")
    rid = room["room_id"]
    orch = ConcileOrchestrator(event_log=log, agy=adapter)
    srv = concile_server.ConcileServer(orch)
    try:
        state = srv.handle_rpc({
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "concile_app_state", "arguments": {"room_id": rid}},
        })["result"]["structuredContent"]
        agy_pol = state["effective_seat_policies"]["antigravity"]
        assert agy_pol["configured_access_mode"] == "workspace-edit"
        assert agy_pol["effective_access_mode"] == "unavailable"
        assert agy_pol["blocked"] is True
        assert agy_pol["reason"]
        # Dispatching a message to blocked AGY workspace-edit MUST fail pre-event without spawning AGY!
        ev_before = len(log.list_events(rid))
        with pytest.raises(ValueError, match="blocked|blockiert|封鎖"):
            orch.send_message(SendRequest(room_id=rid, prompt="@antigravity edit something", wait_seconds=1))
        assert len(log.list_events(rid)) == ev_before
        assert int(spawn_counter.read_text()) == spawns_before
    finally:
        orch.close()
        log.close()


def test_i11_all_adapters_mcp_and_shell_policy_claims_match_actual_transports(tmp_path):
    """Audit all four adapters' policy booleans (`blocks_file_writes`, `blocks_shell`, `blocks_mcp_mutations`)
    against their actual transports in both adapter resolvers and visible `concile_app_catalog` / `concile_app_state`."""
    from concile.agy_adapter import resolve_agy_access_policy
    from concile.claude_adapter import resolve_claude_access_policy
    from concile.codex_adapter import resolve_codex_access_policy
    from concile.hermes_adapter import resolve_hermes_access_policy

    # Codex read-only: OS sandbox blocks filesystem writes, STILL allows read-only sandboxed shell,
    # and does NOT disable external/plugin MCP servers -> per I11 Recheck / P0-A3 MUST be unavailable & blocked!
    codex_ro = resolve_codex_access_policy("read-only")
    assert codex_ro["configured_access_mode"] == "read-only"
    assert codex_ro["effective_access_mode"] == "unavailable"
    assert codex_ro["enforceable"] is False
    assert codex_ro["blocked"] is True
    assert codex_ro["blocks_file_writes"] is True
    assert codex_ro["blocks_shell"] is False
    assert codex_ro["blocks_mcp_mutations"] is False
    assert codex_ro["reason_key"] == "policy.codex_read_only_unavailable"

    # Claude read-only: `--restricted --permission-mode plan --permission-prompts none --disallowedTools ... --strict-mcp-config`
    claude_ro = resolve_claude_access_policy("read-only")
    assert claude_ro["effective_access_mode"] == "read-only"
    assert claude_ro["blocked"] is False
    assert claude_ro["blocks_file_writes"] is True
    assert claude_ro["blocks_shell"] is True
    assert claude_ro["blocks_mcp_mutations"] is True
    assert resolve_claude_access_policy("workspace-edit")["blocked"] is True

    # Antigravity read-only: empirically verified `--sandbox --settings <deny>` blocks writes, shell, and MCP;
    # Antigravity workspace-edit: stays honestly unavailable & blocked (no stdio approval bridge on `agy --print`).
    agy_ro = resolve_agy_access_policy("read-only")
    assert agy_ro["effective_access_mode"] == "read-only"
    assert agy_ro["blocked"] is False
    assert agy_ro["enforceable"] is True
    assert agy_ro["blocks_file_writes"] is True
    assert agy_ro["blocks_shell"] is True
    assert agy_ro["blocks_mcp_mutations"] is True
    assert agy_ro["enforcement"] == "agy_sandbox_settings_deny"

    agy_ws = resolve_agy_access_policy("workspace-edit")
    assert agy_ws["blocked"] is True
    assert agy_ws["effective_access_mode"] == "unavailable"

    # Hermes read-only & workspace-edit: honestly unavailable and blocked
    for mode in ("read-only", "workspace-edit"):
        hp = resolve_hermes_access_policy(mode)
        assert hp["effective_access_mode"] == "unavailable"
        assert hp["blocked"] is True
        assert hp["blocks_file_writes"] is False
        assert hp["blocks_shell"] is False
        assert hp["blocks_mcp_mutations"] is False

    # Verify visible `concile_app_state` + `concile_app_catalog` expose honest effective policies & reasons
    log = EventLog(db_path=tmp_path / "i11_catalog.db")
    room = log.ensure_room(title="I11 Audit", workspace_path=str(tmp_path))
    ro_seats = [dict(s, access_mode="read-only") for s in room["seat_configs"]]
    room = log.ensure_room(room_id=room["room_id"], seat_configs=ro_seats)
    orch = ConcileOrchestrator(event_log=log)
    srv = concile_server.ConcileServer(orch)
    try:
        state = srv.handle_rpc({
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "concile_app_state", "arguments": {"room_id": room["room_id"]}},
        })["result"]["structuredContent"]
        pols = state["effective_seat_policies"]
        assert pols["codex"]["effective_access_mode"] == "unavailable"
        assert pols["codex"]["blocked"] is True
        assert pols["codex"]["blocks_file_writes"] is True
        assert pols["codex"]["blocks_shell"] is False
        assert pols["codex"]["blocks_mcp_mutations"] is False
        assert pols["codex"]["reason"]  # Transparent localized caveat surfaced to UI!
        assert pols["antigravity"]["blocked"] is False
        assert pols["antigravity"]["effective_access_mode"] == "read-only"
        assert pols["antigravity"]["blocks_file_writes"] is True
        assert pols["antigravity"]["blocks_shell"] is True
        assert pols["antigravity"]["blocks_mcp_mutations"] is True
    finally:
        orch.close()
        log.close()


@pytest.mark.parametrize("bound_strict", [True, False])
def test_i11_recheck_codex_read_only_blocked_on_resume_exec_fallback_and_recovery_requires_persisted_proof(tmp_path, monkeypatch, bound_strict):
    """I11 Recheck:
    1. Codex `read-only` MUST block before spawn on BOTH new and existing resumed sessions.
    2. `codex exec resume` MUST pass explicit `-c sandbox_mode=...` and reject `read-only` before spawn.
    3. `reconcile_goals` MUST NOT take Stage 3 clean path from configured room mode or from attempts
       lacking persisted strict read-only proof (`blocks_file_writes/blocks_shell/blocks_mcp_mutations`).
    """
    from concile.codex_adapter import run_codex_exec_fallback
    from concile.workspace_evidence import capture_workspace_anchor

    ws = tmp_path / "ws_i11_recheck"
    ws.mkdir()
    (ws / "main.py").write_text("x = 1\n", encoding="utf-8")

    # 1. CodexAdapter blocks read-only BEFORE spawn/connect on BOTH new and existing resumed sessions
    spawn_calls = []
    binary = tmp_path / "codex-exec"
    binary.write_text(f"#!{sys.executable}\n" + """
import json, sys
from pathlib import Path
Path("args.json").write_text(json.dumps(sys.argv), encoding="utf-8")
sys.stdin.read()
Path(sys.argv[sys.argv.index("-o") + 1]).write_text("Resumed with sandbox", encoding="utf-8")
""", encoding="utf-8")
    binary.chmod(0o755)
    marker = ws / "args.json"
    adapter = CodexAdapter(codex_bin=str(binary), prefer_app_server=True)
    monkeypatch.setattr(adapter._client, "run_turn", lambda *a, **k: spawn_calls.append("app_server"))
    with pytest.raises(PermissionError):
        adapter.run_turn("new session ro", workspace_path=str(ws), access_mode="read-only")
    with pytest.raises(PermissionError):
        adapter.run_turn("existing session ro", workspace_path=str(ws), thread_id="thr_existing_1", access_mode="read-only")
    assert spawn_calls == []

    # 2. `codex exec resume` passes `-c sandbox_mode="danger-full-access"` and blocks `sandbox="read-only"`
    with pytest.raises(PermissionError):
        run_codex_exec_fallback("ro resume", workspace_path=str(ws), thread_id="thr_existing_1", sandbox="read-only", codex_bin=str(binary))
    assert spawn_calls == []

    assert not marker.exists()
    res_resume = run_codex_exec_fallback(
        "continue",
        workspace_path=str(ws),
        thread_id="thr_existing_1",
        model="gpt-6.2-sol",
        effort="high",
        sandbox="danger-full-access",
        codex_bin=str(binary),
    )
    assert res_resume["transport"] == "codex_exec_resume"
    cmd = json.loads(marker.read_text(encoding="utf-8"))
    assert cmd[1:3] == ["exec", "resume"]
    assert 'sandbox_mode="danger-full-access"' in cmd
    assert "-c" in cmd and "thr_existing_1" in cmd

    # 3. Recovery MUST refuse Stage 3 clean path when attempt has no strict enforcement proof or partial sandbox!
    log = EventLog(db_path=tmp_path / "i11_recheck_rec.db")
    ledger = ExecutionLedger(log)
    room = _single_seat_room(log, ws, "codex", access_mode="read-only")
    rid = room["room_id"]
    anchor = capture_workspace_anchor(str(ws))

    class _CompletedTurnCodex:
        def is_available(self): return True
        def read_thread(self, tid, include_turns=True):
            return {"thread": {"id": tid, "turns": [{"id": "trn_done_1", "status": "completed"}]}}
        def get_goal(self, tid):
            return {"goal": {"threadId": tid, "status": "active"}}
        def list_turns(self, tid):
            return {"turns": [{"id": "trn_done_1", "status": "completed"}]}

    # 3a. Legacy attempt with NO policy proof (even though room is configured `read-only` & files unchanged!) -> Stage 4!
    g_legacy = ledger.create_goal(room_id=rid, seat_handle="codex", provider="codex", objective="legacy ro", status="active", external_thread_id="thr_leg")
    r_leg = log.create_run(room_id=rid, round_id="rnd_l", mode="chat", prompt_preview="leg", seat_configs=[c for c in room["seat_configs"] if c["handle"] == "codex"], goal_id=g_legacy["goal_id"])
    ledger.create_attempt(
        goal_id=g_legacy["goal_id"], run_id=r_leg["run_id"], seat_handle="codex", external_thread_id="thr_leg",
        status="running", workspace_anchor_before=anchor, external_effects={"access_mode": "read-only"},
    )
    # 3b. Partial sandbox attempt (`blocks_shell=False`, `blocks_mcp_mutations=False`) -> Stage 4!
    g_partial = ledger.create_goal(room_id=rid, seat_handle="codex", provider="codex", objective="partial ro", status="active", external_thread_id="thr_part")
    r_part = log.create_run(room_id=rid, round_id="rnd_p", mode="chat", prompt_preview="part", seat_configs=[c for c in room["seat_configs"] if c["handle"] == "codex"], goal_id=g_partial["goal_id"])
    ledger.create_attempt(
        goal_id=g_partial["goal_id"], run_id=r_part["run_id"], seat_handle="codex", external_thread_id="thr_part",
        status="running", workspace_anchor_before=anchor,
        external_effects={
            "effective_access_mode": "read-only",
            "policy_enforceable": True,
            "blocks_file_writes": True,
            "blocks_shell": False,
            "blocks_mcp_mutations": False,
        },
    )
    # 3c. Strict enforcement proves a clean completion only for the journaled turn.
    g_strict = ledger.create_goal(room_id=rid, seat_handle="codex", provider="codex", objective="strict ro", status="active", external_thread_id="thr_strict")
    r_strict = log.create_run(room_id=rid, round_id="rnd_s", mode="chat", prompt_preview="strict", seat_configs=[c for c in room["seat_configs"] if c["handle"] == "codex"], goal_id=g_strict["goal_id"])
    ledger.create_attempt(
        goal_id=g_strict["goal_id"], run_id=r_strict["run_id"], seat_handle="codex", external_thread_id="thr_strict",
        external_turn_id="trn_done_1" if bound_strict else "", status="running", workspace_anchor_before=anchor,
        external_effects={
            "effective_access_mode": "read-only",
            "policy_enforceable": True,
            "blocks_file_writes": True,
            "blocks_shell": True,
            "blocks_mcp_mutations": True,
        },
    )
    with log._write() as conn:
        conn.execute("UPDATE runs SET owner_pid = 999999 WHERE run_id IN (?, ?, ?)", (r_leg["run_id"], r_part["run_id"], r_strict["run_id"]))

    orch = ConcileOrchestrator(event_log=log, codex=_CompletedTurnCodex())
    try:
        orch.reconcile_goals(room_id=rid)
        assert ledger.get_goal(g_legacy["goal_id"])["status"] == "needs_reconcile"
        assert ledger.get_goal(g_partial["goal_id"])["status"] == "needs_reconcile"
        assert ledger.get_goal(g_strict["goal_id"])["status"] == ("paused" if bound_strict else "needs_reconcile")
    finally:
        orch.close()
        log.close()
