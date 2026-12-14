"""A status question is a scoped, single chat round. It never approves or restarts a job."""
import json
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

import concile_server
from test_concile_characterization import Harness
from test_work_checks import _finish
from test_work_coordination import DONE
from test_work_flow import put


@pytest.fixture
def paused(tmp_path, monkeypatch):
    h = Harness(tmp_path, monkeypatch, auto_mode="complete", auto_max_rounds=5)
    h.orch.autopilot.rolling_grace_s = 0
    try:
        for p in h.providers.values():
            p.default_text = DONE
        h.render = put(h, "job", "render", target="pi", state="running")
        h.export = put(h, "job", "export", target="pi", state="waiting")
        h.review = put(h, "job", "master", target="codex", state="running")
        h.log.transition_work_item(h.room_id, h.review["item_id"], revision=1, state="review", detail="verified")
        assert h.finish(h.send_async("Check the results"))["autopilot"]["stop_reason"] == "work_pending"
        yield h
    finally:
        h.close()


def snapshot(h):
    return h.orch.get_snapshot(h.room_id)


def send(h, offer, key="check"):
    args = dict(action="work_review", room_id=h.room_id, client_request_id=key, work_review_digest=offer["digest"])
    reply = concile_server.ConcileServer(h.orch).handle_rpc({
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": "concile_app_dispatch", "arguments": args},
    })
    return reply["result"]


def test_mixed_pause_one_round_and_final_acceptance_keeps_original_scope(paused):
    h = paused
    panel = snapshot(h)
    assert panel["work_blockers"] == dict(job=3, review=1, running=1, waiting=1, observing=2, request=0, decision=0)
    offer = panel["work_review"]
    assert offer["targets"] == ["pi"] and offer["pause_seq"] == h.log.list_events(h.room_id)[-1]["seq"]
    assert set(offer["items"]) == {h.render["item_id"], h.export["item_id"]}
    assert len(h.log.list_runs(h.room_id)) == 1
    answer = "".join("CONCILE_WORK " + json.dumps(dict(item_id=i, revision=1, state="review", detail="evidence"))
                     + "\n" for i in offer["items"]) + '[CONCILE_STATUS status=handoff to=@codex reason="more"]'
    h.providers["pi"].script("reply", text=answer)
    assert not send(h, offer).get("isError")
    run_id = h.orch.ledger.get_request("check", scope_room_id=h.room_id)["run_id"]
    assert run_id and _finish(h.orch, run_id) == "completed"
    assert not send(h, offer).get("isError")
    assert send(h, offer, "other")["isError"]
    assert len(h.log.list_runs(h.room_id)) == 2
    assert len(h.providers["pi"].calls) == 2 and len(h.providers["codex"].calls) == 1
    assert all(i in h.providers["pi"].calls[-1]["prompt"] for i in offer["items"])
    assert len(h.log.list_work_items(h.room_id)) == 3
    assert snapshot(h)["work_blockers"]["review"] == 3 and not snapshot(h).get("work_review")
    marked = [e for e in h.log.list_events(h.room_id) if e["metadata"].get("work_review_round")]
    assert [e["kind"] for e in marked] == ["question", "proposal"]
    assert all(e["metadata"]["work_pause_seq"] == offer["pause_seq"] for e in marked)
    for iid in offer["items"]:
        h.log.transition_work_item(h.room_id, iid, revision=2, state="completed")
    last = snapshot(h)["work_items"][0]
    assert last["item_id"] == h.review["item_id"] and set(last["resume_targets"]) == {"pi", "codex"}


@pytest.mark.parametrize("change", ["job", "decision", "seat", "stop", "scope", "newer"])
def test_race_before_admission_rolls_back_question_and_call(paused, monkeypatch, change):
    h = paused
    offer = snapshot(h)["work_review"]
    create = h.log.create_run

    def conflicting(**kwargs):
        if change == "job":
            h.log.transition_work_item(h.room_id, h.render["item_id"], revision=1, state="review")
        elif change == "decision":
            put(h, "decision", "human")
        elif change == "seat":
            with h.log._write() as conn:
                conn.execute("UPDATE provider_instances SET enabled=0 WHERE instance_id='pi'")
        elif change == "scope":
            with h.log._write() as conn:
                conn.execute("UPDATE rooms SET serial_writers=1 WHERE room_id=?", (h.room_id,))
        else:
            h.log.append_event(h.room_id, author_seat="user", kind="question" if change == "newer" else "system_note",
                               content="New activity")
        return create(**kwargs)

    monkeypatch.setattr(h.log, "create_run", conflicting)
    assert send(h, offer)["isError"]
    assert not any(e["metadata"].get("work_review_round") for e in h.log.list_events(h.room_id))
    assert len(h.log.list_runs(h.room_id)) == 1
    assert h.orch.ledger.get_request("check", scope_room_id=h.room_id)["status"] == "failed"


def test_two_confirmations_and_no_status_change_require_new_consent(paused):
    h = paused
    offer = snapshot(h)["work_review"]
    barrier = Barrier(2)

    def start(key):
        barrier.wait(timeout=10)
        return not send(h, offer, key).get("isError")

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sum(pool.map(start, ("one", "two"))) == 1
    runs = h.log.list_runs(h.room_id)
    assert len(runs) == 2 and all(_finish(h.orch, r["run_id"]) == "completed" for r in runs)
    new = snapshot(h)["work_review"]
    assert new["digest"] != offer["digest"] and new["pause_seq"] == offer["pause_seq"]
    assert send(h, offer, "stale")["isError"]
    assert not send(h, new, "fresh").get("isError")


def test_each_owner_only_receives_their_own_job_ids(paused):
    h = paused
    h.log.transition_work_item(h.room_id, h.review["item_id"], revision=2, state="running")
    offer = snapshot(h)["work_review"]
    assert set(offer["targets"]) == {"pi", "codex"}
    for seat in offer["targets"]:
        h.providers[seat].script("reply", text='CONCILE_WORK {"kind":"job","summary":"Another","reference":"run:1"}\n' + DONE)
    assert not send(h, offer).get("isError")
    run_id = h.orch.ledger.get_request("check", scope_room_id=h.room_id)["run_id"]
    assert _finish(h.orch, run_id) == "completed"
    replies = [e for e in h.log.list_events(h.room_id) if e["metadata"].get("run_id") == run_id]
    assert len(replies) == 2
    for reply in replies:
        mine = [h.review] if reply["author_seat"] == "codex" else [h.render, h.export]
        assert set(reply["metadata"]["work_projection"]) == {w["item_id"] for w in mine}
    assert len(h.log.list_work_items(h.room_id)) == 3


def test_review_of_one_job_survives_a_sibling_observation(paused):
    h = paused
    check = {"work_check_id": f"sch_check_{h.render['item_id']}_1"}
    h.log.append_event(h.room_id, author_seat="user", kind="question", target_seats=["pi"], metadata=check, content="Check")
    h.log.append_event(h.room_id, author_seat="pi", kind="proposal", metadata=check, content="Report")
    h.log.transition_work_item(h.room_id, h.render["item_id"], revision=1, state="review")
    assert snapshot(h)["work_review"]["items"] == [h.export["item_id"]]
    for job in (h.render, h.export):
        if job == h.export:
            h.log.transition_work_item(h.room_id, job["item_id"], revision=1, state="review")
        h.log.transition_work_item(h.room_id, job["item_id"], revision=2, state="completed")
    assert set(snapshot(h)["work_items"][0]["resume_targets"]) == {"codex", "pi"}


def test_no_status_round_can_be_requested_with_human_gate(paused):
    h = paused
    offer = snapshot(h)["work_review"]
    put(h, "decision", "approval")
    assert not snapshot(h).get("work_review")
    assert send(h, offer)["isError"]
    assert len(h.log.list_runs(h.room_id)) == 1
