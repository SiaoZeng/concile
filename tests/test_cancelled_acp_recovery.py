"""Recovery of a locally stopped ACP turn with an existing provider thread."""

import json
import time

import pytest

from concile.event_log import EventLog
from concile.execution_ledger import LeaseConflictError
from concile.orchestrator import ConcileOrchestrator
from concile.workspace_evidence import capture_workspace_anchor


@pytest.fixture
def stopped(tmp_path):
    ws = tmp_path / "work"
    ws.mkdir()
    log = EventLog(db_path=tmp_path / "events.db")
    orch = ConcileOrchestrator(log)
    try:
        room = log.create_room(workspace_path=str(ws), seat_configs=[
            {"handle": "review", "provider": "antigravity", "model": "gemini-4-neon", "access_mode": "turbo"},
        ])
        rid = room["room_id"]
        anchor = capture_workspace_anchor(str(ws))
        goal = orch.ledger.create_goal(room_id=rid, seat_handle="review", provider="antigravity",
                                       objective="review", status="active", external_thread_id="session1")
        gid = goal["goal_id"]
        run = log.create_run(room_id=rid, round_id="round1", mode="chat", prompt_preview="review",
                             seat_configs=room["seat_configs"], goal_id=gid)
        run_id = run["run_id"]
        log.upsert_seat_session(rid, "review", external_thread_id="session1", transport="agy_acp_stdio")
        att = orch.ledger.create_attempt(goal_id=gid, run_id=run_id, seat_handle="review", status="running",
                                         external_thread_id="session1", workspace_anchor_before=anchor)
        log.request_cancel(rid, run_id=run_id)
        log.coalescer.update_seat(run_id, "review", {"status": "running", "thread_id": "session1",
                                                     "transport": "agy_acp_stdio"})
        log.coalescer.update_seat(run_id, "review", {"status": "streaming", "partial_text": "unfinished " * 1600})
        log.coalescer.update_seat(run_id, "review", {"status": "cancelled", "outcome_unknown": True})
        log.finish_run(run_id, status="cancelled")
        with log._write() as conn:
            conn.execute("UPDATE goal_attempts SET status='outcome_unknown',ended_at=? WHERE attempt_id=?",
                         (time.time(), att["attempt_id"]))
            conn.execute("""INSERT INTO effects(effect_id,room_id,seat_handle,kind,payload_json,status,process_bound,
                            owner_id,created_at,claimed_at,finished_at)
                            VALUES('effect1',?,'review','seat.turn.start',?,'cancelled',1,'owner',?,?,?)""",
                         (rid, json.dumps({"run_id": run_id}), time.time(), time.time(), time.time()))
        goal = orch.ledger.transition_goal(gid, status="needs_reconcile")
        inter = orch.goals.ensure_reconcile_interaction(
            room_id=rid, goal=goal, attempt=att, diff={"after_hash": anchor["anchor_hash"]}, reason="cancelled")
        yield orch, rid, run_id, inter["interaction_id"]
    finally:
        orch.close()
        log.close()


def test_stopped_acp_unlocks_without_dispatch_and_keeps_full_partial(stopped):
    orch, rid, run_id, iid = stopped
    for n in range(4):
        orch.log.append_event(rid, author_seat="user", kind="system_note", content=f"note {n}",
                              metadata={"queued_guidance": True, "target_run_id": run_id})
    response = orch.resolve_interaction(rid, iid, decision="resume_from_checkpoint", resume_now=True)
    assert response["goal"]["status"] == "paused" and "run_id" not in response
    assert "/goal resume" not in response["event"]["content"]
    history = orch.log.build_projection(rid, target_seat="review")
    assert ("unfinished " * 1600).strip() in history["text"]
    assert all(history["text"].count(f"note {n}") == 1 for n in range(4))
    assert len(orch.log.list_runs(rid)) == 1


@pytest.mark.parametrize("fault", ["no_stop", "orphan", "active", "session_changed", "wrong_run", "missing_effect"])
def test_local_cancel_requires_complete_evidence(stopped, fault):
    orch, rid, run_id, iid = stopped
    with orch.log._write() as conn:
        conn.execute({
            "no_stop": "UPDATE runs SET cancel_requested=0",
            "orphan": "UPDATE effects SET error='owner lost'",
            "active": "UPDATE effects SET status='running', finished_at=NULL",
            "session_changed": "UPDATE seat_sessions SET external_thread_id='other'",
            "wrong_run": """UPDATE effects SET payload_json='{"run_id":"other"}'""",
            "missing_effect": "DELETE FROM effects",
        }[fault])
    with pytest.raises(LeaseConflictError):
        orch.resolve_interaction(rid, iid, decision="resume_from_checkpoint", resume_now=True)
    assert orch.ledger.get_interaction(iid)["status"] == "pending"


@pytest.mark.parametrize("busy", ["binding", "continuation"])
def test_current_native_activity_keeps_barrier(stopped, monkeypatch, busy):
    orch, rid, _, iid = stopped
    if busy == "binding":
        monkeypatch.setitem(orch.agy._acp_active_sessions, f"{rid}:review", "")
    else:
        class Continuing:
            def has_open_continuation(self):
                return True

        monkeypatch.setattr(orch.agy._acp, "peek", lambda key: Continuing())
    with pytest.raises(LeaseConflictError):
        orch.resolve_interaction(rid, iid, decision="resume_from_checkpoint")
    assert orch.ledger.get_interaction(iid)["status"] == "pending"
