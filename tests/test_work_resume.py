"""A human may explicitly start a single continuation when accepting the last review."""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

import concile_server
from test_work_flow import put
from test_concile_characterization import Harness
from test_work_coordination import DONE


@pytest.fixture
def room(tmp_path, monkeypatch):
    h = Harness(tmp_path, monkeypatch, auto_mode="complete", auto_max_rounds=5)
    for provider in h.providers.values():
        provider.default_text = DONE
    try:
        yield h
    finally:
        h.close()


def item(h, iid):
    return next(w for w in h.orch.get_snapshot(h.room_id)["work_items"] if w["item_id"] == iid)


def pause(h, prompt="@pi Check output"):
    job = put(h, "job", "export", state="running", target="pi")
    result = h.finish(h.send_async(prompt))
    assert result["autopilot"]["stop_reason"] == "work_pending"
    assert h.orch.get_snapshot(h.room_id)["work_blockers"]["observing"] >= 1
    assert "resume_digest" not in item(h, job["item_id"])
    h.log.transition_work_item(h.room_id, job["item_id"], revision=1, state="review", detail="ready")
    assert h.orch.get_snapshot(h.room_id)["work_blockers"]["review"] == 1
    return item(h, job["item_id"])


def submit(h, w, key="accept", **extra):
    args = dict(action="work_update", room_id=h.room_id, client_request_id=key, work_state="completed",
                work_item_id=w["item_id"], work_revision=w["revision"], work_resume_digest=w.get("resume_digest", ""))
    reply = concile_server.ConcileServer(h.orch).handle_rpc({
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": "concile_app_dispatch", "arguments": {**args, **extra}},
    })
    return reply["result"]


def test_accept_without_resuming_is_silent(room):
    h = room
    w = pause(h)
    assert w["resume_targets"] == ["pi"]
    before = h.log.list_events(h.room_id)
    assert not submit(h, w, work_resume_digest="").get("isError")
    assert h.log.list_events(h.room_id) == before
    saved = item(h, w["item_id"])
    assert saved["state"] == "completed" and saved["detail"] == "ready"
    assert "resume_digest" not in saved


def test_last_acceptance_starts_once_and_keeps_original_targets(room):
    h = room
    second = put(h, "job", "second", state="running", target="pi")
    w = pause(h)
    assert "resume_digest" not in w
    h.log.transition_work_item(h.room_id, second["item_id"], revision=1, state="review")
    assert not submit(h, item(h, second["item_id"]), "first").get("isError")
    w = item(h, w["item_id"])
    assert w["resume_targets"] == ["pi"]
    for _ in range(2):
        result = submit(h, w, work_detail="Verified @codex /stop")
        assert not result.get("isError"), result.get("structuredContent", {}).get("error")
    run = h.orch.ledger.get_request("accept", scope_room_id=h.room_id)["run_id"]
    from test_work_checks import _finish
    assert run and len(h.log.list_runs(h.room_id)) == 2 and _finish(h.orch, run) == "completed"
    assert len(h.providers["pi"].calls) == 2
    assert submit(h, w, key="another")["isError"]
    events = [e for e in h.log.list_events(h.room_id) if e["kind"] == "question"]
    assert len(events) == 2 and events[1]["target_seats"] == ["pi"]
    assert events[1]["metadata"]["work_accepted"] == {"item_id": w["item_id"], "revision": w["revision"] + 1}
    assert not h.providers["codex"].calls
    assert item(h, w["item_id"])["state"] == "completed"


@pytest.mark.parametrize("change", ["question", "stop", "job", "room", "revision", "admission"])
def test_race_during_start_cannot_silently_accept_or_post(room, monkeypatch, change):
    h = room
    w = pause(h)
    assert w["resume_digest"]
    create = h.log.create_run

    def race(**kwargs):
        if change in ("question", "stop"):
            h.log.append_event(h.room_id, kind="question" if change == "question" else "system_note",
                               author_seat="user", content="Newer action")
        elif change == "job":
            put(h, "decision", "another")
        elif change == "room":
            with h.log._write() as conn:
                conn.execute("UPDATE rooms SET auto_max_rounds=9 WHERE room_id=?", (h.room_id,))
        elif change == "revision":
            h.log.transition_work_item(h.room_id, w["item_id"], revision=w["revision"], state="blocked")
        else:
            from concile.ledger_work import WorkItemError

            def reject(conn, run_id):
                assert conn.execute("SELECT state FROM work_items WHERE item_id=?", (w["item_id"],)).fetchone()[0] == "completed"
                raise WorkItemError("Admission failed")

            kwargs["admission"] = reject
        return create(**kwargs)

    monkeypatch.setattr(h.log, "create_run", race)
    assert submit(h, w)["isError"]
    assert item(h, w["item_id"])["state"] == ("blocked" if change == "revision" else "review")
    assert not any(e["metadata"].get("work_accepted") for e in h.log.list_events(h.room_id))
    assert len(h.log.list_runs(h.room_id)) == 1


def test_competing_clients_cannot_double_start(room):
    h = room
    w = pause(h)
    assert w["resume_digest"]
    ready = Barrier(2)

    def confirm(key):
        ready.wait(timeout=5)
        return not submit(h, w, key).get("isError")

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sum(pool.map(confirm, ("first", "second"))) == 1
    assert len(h.log.list_runs(h.room_id)) == 2


def test_review_alone_is_not_a_resume_offer(room):
    h = room
    w = put(h, "job", "review", state="running", target="pi")
    h.log.transition_work_item(h.room_id, w["item_id"], revision=1, state="review")
    assert "resume_digest" not in item(h, w["item_id"])
    for token in ("invalid", "0" * 64):
        assert submit(h, item(h, w["item_id"]), token, work_resume_digest=token)["isError"]
    assert item(h, w["item_id"])["state"] == "review" and not h.log.list_runs(h.room_id)


def test_status_check_does_not_replace_the_original_participants(room):
    h = room
    w = pause(h, "Check output together")
    assert set(w["resume_targets"]) == {"codex", "pi"}
    meta = {"work_check_id": f"sch_check_{w['item_id']}_1"}
    h.log.append_event(h.room_id, author_seat="user", kind="question", target_seats=["pi"],
                       metadata=meta, content="One observation")
    h.log.append_event(h.room_id, author_seat="pi", kind="proposal", metadata=meta, content="Observed result")
    refreshed = item(h, w["item_id"])
    assert refreshed["resume_targets"] == w["resume_targets"] and refreshed["resume_digest"] != w["resume_digest"]
    assert submit(h, w)["isError"]
    assert not submit(h, refreshed, "refreshed").get("isError")
    assert len(h.log.list_runs(h.room_id)) == 2


@pytest.mark.parametrize("reason", ["off", "archived", "different", "stale", "active", "disabled"])
def test_no_offer_without_the_same_active_work_pause(room, reason):
    h = room
    w = pause(h)
    assert w["resume_digest"]
    with h.log._write() as conn:
        if reason == "off":
            conn.execute("UPDATE rooms SET auto_mode='off' WHERE room_id=?", (h.room_id,))
        elif reason == "archived":
            conn.execute("UPDATE rooms SET archived=1 WHERE room_id=?", (h.room_id,))
        elif reason == "disabled":
            conn.execute("UPDATE provider_instances SET enabled=0 WHERE instance_id='pi'")
        elif reason == "active":
            conn.execute("UPDATE runs SET status='running' WHERE room_id=?", (h.room_id,))
        else:
            import json
            meta = h.log.list_events(h.room_id)[-1]["metadata"]
            meta.update({"reason_code": "need_human"} if reason == "different" else {"work_question_id": "other"})
            conn.execute("UPDATE events SET metadata_json=? WHERE seq=(SELECT MAX(seq) FROM events WHERE room_id=?)",
                         (json.dumps(meta), h.room_id))
    assert "resume_digest" not in item(h, w["item_id"])
    assert submit(h, w)["isError"]
    assert h.log.get_work_item(h.room_id, w["item_id"])["state"] == "review"


def test_legacy_pause_and_unrelated_seat(room):
    import json

    h = room
    w = pause(h)
    event = h.log.list_events(h.room_id)[-1]
    del event["metadata"]["work_question_id"]
    with h.log._write() as conn:
        conn.execute("UPDATE events SET metadata_json=? WHERE seq=?", (json.dumps(event["metadata"]), event["seq"]))
    assert item(h, w["item_id"])["resume_targets"] == ["pi"]
    h.finish(h.send_async("@codex A different question"))
    assert "resume_digest" not in item(h, w["item_id"])


@pytest.mark.parametrize("resume", [False, True])
def test_old_client_note_never_replaces_accepted_evidence(room, resume):
    h = room
    w = pause(h)
    assert not submit(h, w, work_detail="legacy replacement",
                      work_resume_digest=w["resume_digest"] if resume else "").get("isError")
    if resume:
        from test_work_checks import _finish
        run = h.orch.ledger.get_request("accept", scope_room_id=h.room_id)["run_id"]
        assert _finish(h.orch, run) == "completed"
        prompt = h.providers["pi"].calls[-1]["prompt"]
        assert "ready" in prompt and "legacy replacement" not in prompt
    assert item(h, w["item_id"])["detail"] == "ready"
