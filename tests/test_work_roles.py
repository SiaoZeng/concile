"""Role-specific work transitions, including the technical review / human acceptance boundary."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from itertools import product
from pathlib import Path
from threading import Barrier

import pytest

from concile.event_log import EventLog
from concile.ledger_work import WorkItemError, complete_review_locked


@pytest.fixture
def board(tmp_path):
    with closing(EventLog(tmp_path / "roles.db")) as log:
        rid = log.create_room(workspace_path=str(tmp_path))["room_id"]
        yield log, rid


def _put(board, key, **overrides):
    log, rid = board
    fields = dict(kind="job", source="user", target="codex", summary="Check output", origin=key, reference=key)
    return log.put_work_item(rid, **{**fields, **overrides})


def _report(board, item, state, detail="Checked output", seat="codex"):
    log, rid = board
    return log.transition_work_item(rid, item["item_id"], revision=item["revision"], state=state,
                                    detail=detail, actor_seat=seat)


def test_review_evidence_is_distinct_from_acceptance(board):
    log, rid = board
    review = _report(board, _put(board, "export"), "review", seat=None)
    assert "completed" in review["allowed_next"] and "review" not in review["allowed_next"]
    for state, seat, detail in [
        ("completed", "codex", "Accepted"),
        ("review", None, "Another manual note"),
        ("review", "codex", "  "),
        ("review", "codex", " Checked output "),
        ("review", "antigravity", "Second opinion"),
        ("review", "user", "Assume permission"),
    ]:
        with pytest.raises(WorkItemError):
            _report(board, review, state, detail, seat)
        assert log.get_work_item(rid, review["item_id"]) == review
    checked = _report(board, review, "review", "Checksum OK")
    assert checked["revision"] == review["revision"] + 1 and checked["state"] == "review"
    assert checked["detail"] == "Checksum OK" and log.has_open_obligations(rid)
    with pytest.raises(WorkItemError):
        _report(board, review, "completed", seat=None)
    assert _report(board, checked, "completed", seat=None)["state"] == "completed"
    assert not log.has_open_obligations(rid)


def test_agent_cannot_forward_release_or_decide_for_someone_else(board):
    decision = _put(board, "approval", kind="decision", target="user")
    request = _put(board, "peer", kind="request")
    held = _put(board, "held", kind="request", state="draft")
    for item, state, seat in [
        (decision, "completed", "codex"), (decision, "completed", "user"),
        (request, "completed", "antigravity"), (request, "completed", ""),
        (request, "cancelled", "codex"), (request, "failed", "codex"),
        (held, "pending", "codex"),
    ]:
        with pytest.raises(WorkItemError):
            _report(board, item, state, seat=seat)
    log, rid = board
    claimed = log.claim_work_forward(rid, request["item_id"], revision=1)
    with pytest.raises(WorkItemError):
        _report(board, claimed, "forwarded")
    assert _report(board, claimed, "completed")["state"] == "completed"


def test_commit_rechecks_resource_prerequisite_and_enabled_seat(board):
    log, rid = board
    decision = _put(board, "permit", kind="decision", target="user")
    item = _put(board, "dependent", resource="drive", depends_on=decision["item_id"])
    with pytest.raises(WorkItemError) as error:
        _report(board, item, "review")
    assert error.value.i18n_key == "ledger.work.dependency"
    _report(board, decision, "completed", seat=None)
    _put(board, "competitor", state="running", resource="DRIVE")
    with pytest.raises(WorkItemError) as error:
        _report(board, item, "running")
    assert error.value.i18n_key == "ledger.work.resource"
    log.ensure_room(room_id=rid, seat_configs=[{"provider": "antigravity", "handle": "antigravity", "enabled": True}])
    with pytest.raises(WorkItemError) as error:
        _report(board, item, "review")
    assert error.value.i18n_key == "ledger.work.seat"


def test_locked_acceptance_shares_commit_and_rollback_with_its_caller(board):
    log, rid = board
    request = _put(board, "request", kind="request")
    job = _put(board, "job")
    review = _report(board, job, "review")
    iid = job["item_id"]
    with pytest.raises(WorkItemError), log._read() as conn:
        complete_review_locked(conn, rid, iid, review["revision"])
    for key, revision in [(iid, 1), (iid, True), (request["item_id"], 1)]:
        with pytest.raises(WorkItemError), log._write() as conn:
            complete_review_locked(conn, rid, key, revision)
    with pytest.raises(RuntimeError, match="abort"), log._write() as conn:
        complete_review_locked(conn, rid, iid, review["revision"])
        assert conn.execute("SELECT state FROM work_items WHERE item_id=?", (iid,)).fetchone()[0] == "completed"
        raise RuntimeError("abort")
    assert log.get_work_item(rid, iid) == review
    with log._write() as conn:
        complete_review_locked(conn, rid, iid, review["revision"])
    closed = log.get_work_item(rid, iid)
    assert closed["state"] == "completed" and closed["detail"] == review["detail"] and closed["revision"] == 3


def test_concurrent_human_acceptance_and_agent_evidence_have_one_winner(board, tmp_path):
    log, rid = board
    review = _report(board, _put(board, "job"), "review")
    iid = review["item_id"]
    start = Barrier(2, timeout=5)

    def finish(actor):
        with closing(EventLog(tmp_path / "roles.db")) as writer:
            start.wait()
            try:
                if actor == "agent":
                    _report((writer, rid), review, "review", "New evidence")
                    return "review"
                with writer._write() as conn:
                    complete_review_locked(conn, rid, iid, review["revision"])
                return "completed"
            except WorkItemError as exc:
                return exc.i18n_key

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(finish, ("human", "agent")))
    current = log.get_work_item(rid, iid)
    assert sorted(outcomes) == sorted([current["state"], "ledger.work.stale"])
    assert current["revision"] == review["revision"] + 1
    assert current["detail"] == {"review": "New evidence", "completed": review["detail"]}[current["state"]]


def test_role_actions_match_lean_vectors():
    """Regenerate with lean --run tests/formal/WorkRoles.lean > tests/fixtures/work_roles.txt."""
    from concile.ledger_work import _status_detail
    from concile.work_roles import WORK_KINDS, WORK_STATES, agent_actions, human_actions

    kinds = ("request", "job", "decision")
    states = ("draft", "pending", "forwarded", "acknowledged", "running", "waiting", "review",
              "blocked", "completed", "failed", "cancelled")
    assert set(kinds) == WORK_KINDS and set(states) == WORK_STATES
    rows = (Path(__file__).parent / "fixtures/work_roles.txt").read_text().splitlines()
    rows, evidence = rows[:-len(kinds)], rows[-len(kinds):]
    assert len(rows) == len(kinds) * len(states)
    for kind, vector in zip(kinds, evidence):
        assert vector.split() == [_status_detail(kind, dst, "old", incoming)
                                  for dst, incoming in product(states, ("", "new"))]
    contexts = list(product((None, "assigned", "other"), ("completed", "running", "failed"), (False, True), (False, True)))
    for (kind, state), row in zip(product(kinds, states), rows):
        assert len(row.split()) == len(contexts)
        for (actor, dep, free, check), bits in zip(contexts, row.split()):
            actions = human_actions(kind, state, ready=dep == "completed", broken=dep == "failed", available=free, pending_check=check)
            if actor:
                item = dict(kind=kind, state=state, target="assigned", depends_on="parent", dependency_state=dep, allowed_next=actions)
                actions = agent_actions(item, actor)
            assert len(bits) == len(states) and set(bits) <= {"0", "1"}
            expected = sorted(dst for dst, bit in zip(states, bits) if bit == "1")
            assert actions == expected, (kind, state, actor, dep, free, check)
