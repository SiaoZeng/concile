"""A serial writer withdrawn before dispatch must not strand its own goal or block a peer."""

import threading
from pathlib import Path

import pytest

from test_concile_recovery import _wait_run_done
from test_concile_slash_matrix import _make_8_harness_orch, _seat_cfg

from concile.dispatch_models import SendRequest
from concile.redaction import TurnCancelledError


@pytest.fixture
def serial_goals(tmp_path):
    log, orch, providers = _make_8_harness_orch(tmp_path)
    try:
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        room = log.create_room(
            title="Consensus", workspace_path=str(workspace),
            seat_configs=[_seat_cfg("antigravity", access_mode="turbo"), _seat_cfg("codex", access_mode="full-access")],
            serial_writers=True,
        )
        yield log, orch, providers, room
    finally:
        orch.close()
        log.close()


def test_stop_serial_goal_closes_the_withdrawn_writer(serial_goals):
    log, orch, providers, room = serial_goals
    entered, release = threading.Event(), threading.Event()

    def blocked(*args, **kwargs):
        entered.set()
        assert release.wait(5)
        raise TurnCancelledError("Stopped")

    providers["antigravity"].run_turn = blocked
    rid = room["room_id"]
    try:
        sent = orch.send_message(SendRequest(room_id=rid, prompt="/goal Check both writers", wait_seconds=0))
        assert entered.wait(5)
        gid = sent["goal_ids"]["codex"]
        assert orch.ledger.latest_attempt(gid)["status"] == "reserved"
        orch.stop_room_run(rid)
    finally:
        release.set()
    run = _wait_run_done(log, sent["run_id"])
    assert run["seat_states"]["codex"]["status"] == "cancelled"
    assert orch.ledger.latest_attempt(gid)["status"] == "cancelled"
    assert orch.ledger.get_goal(gid)["status"] == "cancelled"
    assert not providers["codex"].turn_calls


def test_skipped_writer_does_not_inherit_its_predecessors_recovery(serial_goals):
    _, orch, providers, room = serial_goals

    def interrupted(*args, **kwargs):
        (Path(room["workspace_path"]) / "partial.txt").write_text("first writer")
        raise TurnCancelledError("Interrupted")

    providers["antigravity"].run_turn = interrupted
    sent = orch.send_message(SendRequest(room_id=room["room_id"], prompt="/goal Review", wait_seconds=5))
    assert orch.ledger.get_goal(sent["goal_ids"]["antigravity"])["status"] == "needs_reconcile"
    gid = sent["goal_ids"]["codex"]
    assert not providers["codex"].turn_calls
    assert orch.ledger.get_goal(gid)["status"] == "failed"
    assert orch.ledger.latest_attempt(gid)["status"] == "failed"


def _legacy_reservation(serial_goals, *, finish=True):
    log, orch, _, room = serial_goals
    rid = room["room_id"]
    run = log.create_run(room_id=rid, round_id="rnd_legacy", mode="chat", prompt_preview="/goal Review",
                         seat_configs=room["seat_configs"], slash_name="goal")
    goal = orch.ledger.create_goal(room_id=rid, seat_handle="codex", provider="codex", objective="Review")
    attempt = orch.ledger.create_attempt(goal_id=goal["goal_id"], run_id=run["run_id"], seat_handle="codex",
                                         external_effects={"mutating_sent": False})
    log.request_cancel(rid, run_id=run["run_id"])
    log.coalescer.update_seat(run["run_id"], "codex", {"status": "cancelled"})
    if finish:
        log.finish_run(run["run_id"], status="cancelled")
    return goal, attempt


def test_reconcile_withdrawn_reservation_ignores_sibling_workspace_changes(serial_goals):
    _, orch, providers, room = serial_goals
    goal, attempt = _legacy_reservation(serial_goals)
    orch.reconcile_goals(room["room_id"], auto_reap=False)
    assert orch.ledger.get_goal(goal["goal_id"])["status"] == "cancelled"
    assert orch.ledger.get_attempt(attempt["attempt_id"])["status"] == "cancelled"
    assert not providers["codex"].turn_calls
    assert not orch.ledger.reconcile_unstarted_attempt(goal, attempt)


@pytest.mark.parametrize("change", ["running", "revision", "session", "effects", "new_attempt"])
def test_unstarted_recovery_rechecks_current_evidence(serial_goals, change):
    _, orch, _, _ = serial_goals
    goal, attempt = _legacy_reservation(serial_goals, finish=change != "running")
    ledger = orch.ledger
    if change == "revision":
        ledger.transition_goal(goal["goal_id"], status="paused")
    elif change == "session":
        ledger.update_attempt(attempt["attempt_id"], external_thread_id="native")
    elif change == "effects":
        ledger.update_attempt(attempt["attempt_id"], external_effects={"mutating_sent": True})
    elif change == "new_attempt":
        ledger.create_attempt(goal_id=goal["goal_id"], run_id=attempt["run_id"], seat_handle="codex")
    assert not ledger.reconcile_unstarted_attempt(goal, attempt)
    assert ledger.get_attempt(attempt["attempt_id"])["status"] == "reserved"
