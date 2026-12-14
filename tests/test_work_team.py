"""A parked quorum can resume independent work without accepting or polling external jobs."""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

import concile_server
from test_concile_characterization import Harness
from test_work_checks import _finish
from test_work_coordination import DONE
from test_work_flow import put


@pytest.fixture
def parked(tmp_path, monkeypatch):
    h = Harness(tmp_path, monkeypatch, auto_mode="complete", auto_max_rounds=5)
    h.orch.autopilot.rolling_grace_s = 0
    try:
        for p in h.providers.values():
            p.default_text = DONE
        for name in ("mix", "cut", "render"):
            job = put(h, "job", name, source="user", target="pi", state="running")
            if name != "render":
                h.log.transition_work_item(h.room_id, job["item_id"], revision=1, state="review", detail="Ready")
        out = h.finish(h.send_async("Check independent outputs"))
        assert out["autopilot"]["stop_reason"] == "work_pending"
        yield h
    finally:
        h.close()


def snap(h):
    return h.orch.get_snapshot(h.room_id)


def dispatch(h, offer, key="team", action="work_team"):
    args = dict(action=action, room_id=h.room_id, client_request_id=key, **{action + "_digest": offer["digest"]})
    return concile_server.ConcileServer(h.orch).handle_rpc({
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": "concile_app_dispatch", "arguments": args},
    })["result"]


def finish(h, key):
    run = h.orch.ledger.get_request(key, scope_room_id=h.room_id)["run_id"]
    assert run and _finish(h.orch, run) == "completed"


def test_team_resumes_original_scope_after_status_without_acceptance_or_loop(parked):
    h = parked
    initial = snap(h)
    assert "No automatic restart" in initial["events"][-1]["content"]
    assert initial["work_review"]["targets"] == ["pi"]
    offer = initial["work_team"]
    assert set(offer["targets"]) == {"codex", "pi"} and len(offer["items"]) == 3
    assert offer["pause_seq"] == initial["events"][-1]["seq"]
    assert dispatch(h, initial["work_review"], "wrong")["isError"]
    assert dispatch(h, offer, "wrong-status", "work_review")["isError"]
    assert not dispatch(h, initial["work_review"], "status", "work_review").get("isError")
    finish(h, "status")
    assert dispatch(h, offer, "expired")["isError"]
    current = snap(h)["work_team"]
    assert current["targets"] == offer["targets"]
    for _ in range(2):
        assert not dispatch(h, current).get("isError")
    finish(h, "team")
    # A streaming wave can settle before the coordinator commits the new pause.
    h.gates.wait_passed("note:work_pending#2")
    after = snap(h)
    assert len(h.log.list_runs(h.room_id)) == 3
    assert len(h.providers["pi"].calls) == 3 and len(h.providers["codex"].calls) == 2
    assert after["work_blockers"] == initial["work_blockers"]
    assert after["events"][-1]["metadata"]["reason_code"] == "work_pending"
    assert after["work_team"]["pause_seq"] > offer["pause_seq"]
    questions = [e for e in after["events"] if e["kind"] == "question"]
    assert questions[-1]["target_seats"] == questions[0]["target_seats"]
    assert "work_review_round" not in questions[-1]["metadata"]
    peer = h.providers["codex"].calls[-1]["prompt"]
    assert all(iid in peer for iid in current["items"])
    assert "independent" in peer and "Do not" in peer
    assert not any(e["metadata"].get("work_projection") for e in after["events"]
                   if e["author_seat"] == "codex" and e["seq"] > questions[-1]["seq"])


@pytest.mark.parametrize("race", ["review", "seat", "stop", "decision", "request", "mode", "new_job"])
def test_team_revalidates_at_commit(parked, monkeypatch, race):
    h = parked
    before = snap(h)
    calls = {name: len(p.calls) for name, p in h.providers.items()}
    create = h.log.create_run

    def conflict(**kwargs):
        if race == "review":
            w = next(w for w in before["work_items"] if w["state"] == "review")
            h.log.transition_work_item(h.room_id, w["item_id"], revision=w["revision"], state="completed")
        elif race == "seat":
            with h.log._write() as conn:
                conn.execute("UPDATE provider_instances SET enabled=0 WHERE instance_id='codex'")
        elif race == "mode":
            h.log.ensure_room(room_id=h.room_id, auto_mode="off")
        elif race == "stop":
            h.log.append_event(h.room_id, author_seat="user", kind="system_note", content="Stop")
        elif race == "new_job":
            put(h, "job", "extra", target="pi", state="waiting")
        else:
            put(h, race, "pending")
        return create(**kwargs)

    monkeypatch.setattr(h.log, "create_run", conflict)
    assert dispatch(h, before["work_team"])["isError"]
    assert len(h.log.list_runs(h.room_id)) == 1
    assert len([e for e in h.log.list_events(h.room_id) if e["kind"] == "question"]) == 1
    assert {name: len(p.calls) for name, p in h.providers.items()} == calls


def test_competing_team_and_status_cannot_both_start(parked):
    h = parked
    offers = snap(h)
    barrier = Barrier(2)

    def start(action):
        barrier.wait(timeout=8)
        return not dispatch(h, offers[action], action, action).get("isError")

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sum(pool.map(start, ("work_team", "work_review"))) == 1
    runs = h.log.list_runs(h.room_id)
    assert len(runs) == 2 and all(_finish(h.orch, r["run_id"]) == "completed" for r in runs)


def test_single_target_must_not_expand_and_reviews_alone_do_not_restart(parked):
    h = parked
    h.finish(h.send_async("@pi Check output"))
    assert not snap(h).get("work_team")
    h.finish(h.send_async("Check together"))
    job = next(w for w in snap(h)["work_items"] if w["state"] == "running")
    h.log.transition_work_item(h.room_id, job["item_id"], revision=job["revision"], state="review")
    assert not snap(h).get("work_team")


def test_team_never_silently_skips_a_confirmed_revision(parked):
    from concile.ledger_work import WorkItemError
    from concile.work_resume import peer_context

    h = parked
    job = next(w for w in snap(h)["work_items"] if w["state"] == "running")
    versions = {job["item_id"]: job["revision"]}
    with pytest.raises(WorkItemError):
        peer_context(h.log, h.room_id, "pi", versions, {})
    h.log.transition_work_item(h.room_id, job["item_id"], revision=job["revision"], state="review", detail="Changed")
    with pytest.raises(WorkItemError):
        peer_context(h.log, h.room_id, "codex", versions, {})
