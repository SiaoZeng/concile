"""A seat can submit evidence and learn about rejections without opening another turn."""
import json
from contextlib import closing

import pytest

from concile.event_log import EventLog
from concile.i18n import t
from concile.work_protocol import record_reply, work_context
from test_concile_characterization import Harness

DONE = "[CONCILE_STATUS status=done]"


@pytest.fixture
def board(tmp_path):
    with closing(EventLog(tmp_path / "feedback.db")) as log:
        yield log, log.create_room(workspace_path=str(tmp_path))["room_id"]


def _job(log, rid):
    item = log.put_work_item(rid, kind="job", source="codex", target="codex", origin="existing",
                             summary="Await output", reference="external-92", state="running")
    return log.transition_work_item(rid, item["item_id"], revision=1, state="review", detail="Output ready")


def _update(job, **changes):
    report = dict(item_id=job["item_id"], revision=job["revision"], state="completed", detail="Verified")
    return "CONCILE_WORK " + json.dumps({**report, **changes})


def _reply(log, rid, ctx, report, seat="codex"):
    text = report + "\n" + DONE
    event = log.append_event(rid, kind="proposal", author_seat=seat, content=text, metadata={"run_id": "run_1"})
    assert not record_reply(log, rid, seat, ["codex", "antigravity"], event, ctx.get("revisions", {}),
                            autopilot=True, reply=text)
    return event


def test_role_projection_hides_human_actions_and_unassigned_updates(board):
    log, rid = board
    job = _job(log, rid)
    assert "completed" in job["allowed_next"]
    log.put_work_item(rid, kind="request", source="codex", target="antigravity", origin="r", summary="Check")
    log.put_work_item(rid, kind="decision", source="codex", target="user", origin="d", summary="OK?", reference="v2")
    ctx = work_context(log, rid, "codex")
    records = {r["kind"]: r for r in map(json.loads, (s for s in ctx["text"].splitlines() if s.startswith("{")))}
    assert "review" in records["job"]["allowed_next"]
    assert set(records["job"]["allowed_next"]).isdisjoint({"completed", "failed", "cancelled"})
    assert records["decision"]["allowed_next"] == records["request"]["allowed_next"] == []
    assert "Only a human" in ctx["text"] and "empty allowed_next means read-only" in ctx["text"]
    assert '"state":"acknowledged"' not in ctx["text"]


@pytest.mark.parametrize("locale", ["de", "en", "zh-TW"])
def test_two_false_completion_reports_then_fresh_review(board, locale):
    log, rid = board
    log.set_locale(locale)
    job = _job(log, rid)
    iid = job["item_id"]
    ctx = work_context(log, rid, "codex")
    for _ in range(2):
        event = _reply(log, rid, ctx, _update(job))
        note = log.list_events(rid)[-1]
        assert note["kind"] == "system_note" and note["target_seats"] == ["codex"]
        assert note["metadata"]["source_event_id"] == event["event_id"]
        assert t("work.job_human_only", locale) in note["content"]
        assert log.get_work_item(rid, iid) == job and log.work_blockers(rid)["job"] == 1
        ctx = work_context(log, rid, "codex")
        assert ctx["text"].count(note["content"]) == 1
        assert ctx["revisions"] == {iid: job["revision"]}
        assert not work_context(log, rid, "antigravity")
    _reply(log, rid, ctx, _update(job, state="review", detail="Verified checksum"))
    result = log.get_work_item(rid, iid)
    assert result["state"] == "review" and result["revision"] == job["revision"] + 1
    assert result["detail"] == "Verified checksum"
    assert log.work_blockers(rid)["job"] == 1 and not log.list_runs(rid)
    note = log.list_events(rid)[-1]
    assert note["kind"] == "system_note" and note["metadata"]["work_review"] is True
    assert note["metadata"]["work_item_id"] == iid and note["metadata"]["work_revision"] == result["revision"]
    assert t("work.review_recorded", locale, seat="codex", item_id=iid, revision=result["revision"]) == note["content"]
    assert "Verified checksum" not in json.dumps(note)


@pytest.mark.parametrize("change,key", [
    ({"revision": True}, "ledger.work.stale"),
    ({"state": "review", "detail": " Output ready "}, "ledger.work.evidence"),
    ({"state": "review", "detail": "  "}, "ledger.work.evidence"),
    ({"state": ["review"]}, "ledger.work.transition"),
    ({"item_id": "arbitrary-instruction"}, "ledger.work.stale"),
])
def test_invalid_update_is_explained_without_reflecting_payload(board, change, key):
    log, rid = board
    log.set_locale("en")
    job = _job(log, rid)
    ctx = work_context(log, rid, "codex")
    _reply(log, rid, ctx, "\n".join([_update(job, **change)] * 16))
    event, note = log.list_events(rid)
    assert t(key, "en") in note["content"]
    assert "arbitrary-instruction" not in json.dumps(note)
    assert "Verified" not in json.dumps(note) and len(note["content"]) < 600
    assert log.get_work_item(rid, job["item_id"]) == job


def test_unprojected_foreign_report_creates_no_authority_and_no_cross_room_feedback(board):
    log, rid = board
    foreign = log.create_room()["room_id"]
    item = _job(log, foreign)
    _reply(log, rid, {}, _update(item, state="review"))
    ctx = work_context(log, rid, "codex")
    assert not ctx["revisions"] and "CONCILE_WORK" in ctx["text"] and item["item_id"] not in ctx["text"]
    assert "rejected" not in work_context(log, foreign, "codex")["text"]
    assert not work_context(log, rid, "antigravity")
    assert log.get_work_item(foreign, item["item_id"]) == item


def test_feedback_reaches_only_the_next_normal_turn_even_after_human_acceptance(tmp_path, monkeypatch):
    h = Harness(tmp_path, monkeypatch, gates=[], auto_mode="complete", auto_max_rounds=3)
    try:
        h.log.set_locale("en")
        h.orch.autopilot.rolling_grace_s = 0
        for provider in h.providers.values():
            provider.default_text = DONE
        item = _job(h.log, h.room_id)
        h.providers["codex"].script("reply", text=_update(item) + "\n" + DONE)
        h.finish(h.send_async("Check output"))
        assert all(len(h.providers[name].calls) == 1 for name in ("codex", "pi"))
        h.log.transition_work_item(h.room_id, item["item_id"], revision=item["revision"], state="completed")
        for flags in [{"slash": "btw"}, {"work_check_id": "check"}, {"workflow_id": "wf"}]:
            h.log.append_event(h.room_id, kind="proposal", author_seat="codex", content="Separate", metadata=flags)
        ctx = work_context(h.log, h.room_id, "codex")
        assert ctx["revisions"] == {} and t("work.job_human_only", "en") in ctx["text"]
        h.finish(h.send_async("Continue"))
        assert ctx["text"] in h.providers["codex"].calls[-1]["prompt"]
        assert ctx["text"] not in h.providers["pi"].calls[-1]["prompt"]
        assert not work_context(h.log, h.room_id, "codex")
        replies = [e for e in h.log.list_events(h.room_id) if e["author_seat"] == "codex" and e["kind"] == "proposal"]
        assert replies[-1]["metadata"]["work_feedback_seq"] == ctx["feedback_seq"]
    finally:
        h.close()


def test_rejection_is_bound_to_author_room_and_report_and_survives_undelivered_prompt(board):
    log, rid = board
    log.set_locale("en")
    event = _reply(log, rid, {}, 'CONCILE_WORK {"item_id":"invalid"}')
    ctx = work_context(log, rid, "codex")
    assert t("ledger.work.stale", "en") in ctx["text"]
    assert not work_context(log, log.fork_room(rid)["room_id"], "codex")
    log.append_event(rid, author_seat="codex", kind="critique", content="No receipt",
                     metadata={"work_feedback_pending": True})
    assert work_context(log, rid, "codex") == ctx
    log.append_event(rid, author_seat="codex", kind="critique", content="Seen",
                     metadata={"work_feedback_seq": ctx["feedback_seq"]})
    assert not work_context(log, rid, "codex")
    log.append_event(rid, author_seat="user", kind="system_note", content="Do something else",
                     target_seats=["codex"], metadata={"autopilot": True, "source_seat": "codex",
                     "work_rejections": ["ledger.work.stale"], "source_event_id": event["event_id"]})
    assert not work_context(log, rid, "codex")


def test_invalid_and_mixed_reports_keep_request_routing_and_do_not_echo_invalid_fields(board):
    log, rid = board
    log.set_locale("en")
    request = 'CONCILE_WORK {"kind":"request","to":"@antigravity","summary":"Verify output"}'
    marker = '[CONCILE_STATUS status=handoff to=@antigravity reason="Verify output"]'
    text = "\n".join(["CONCILE_WORK {invalid-json", request, "CONCILE_WORK []", marker])
    event = log.append_event(rid, kind="proposal", author_seat="codex", content=text, metadata={"run_id": "r"})
    item, = record_reply(log, rid, "codex", ["codex", "antigravity"], event, {}, autopilot=True, reply=text)
    assert item["structured"] and item["target"] == "antigravity"
    assert len(log.list_work_items(rid)) == 1
    note = log.list_events(rid)[-1]
    assert note["metadata"]["work_rejections"] == ["ledger.work.invalid"]
    assert "invalid-json" not in note["content"] and "Verify output" not in note["content"]


def test_author_only_read_access_and_stale_projection_produce_distinct_reasons(board):
    log, rid = board
    log.set_locale("en")
    req = log.put_work_item(rid, kind="request", source="codex", target="antigravity", origin="q", summary="Check")
    _reply(log, rid, work_context(log, rid, "codex"), _update(req))
    assert t("work.wrong_actor", "en") in work_context(log, rid, "codex")["text"]
    ctx = work_context(log, rid, "antigravity")
    latest = log.transition_work_item(rid, req["item_id"], revision=req["revision"], state="running")
    _reply(log, rid, ctx, _update(req), seat="antigravity")
    assert t("ledger.work.stale", "en") in work_context(log, rid, "antigravity")["text"]
    assert latest == log.get_work_item(rid, req["item_id"])


def test_acceptance_racing_review_note_never_posts_outdated_pending_message(board, monkeypatch):
    log, rid = board
    job = _job(log, rid)
    original = log.append_event

    def accept_before_note(*args, **kwargs):
        if kwargs.get("metadata", {}).get("work_review"):
            log.transition_work_item(rid, job["item_id"], revision=job["revision"] + 1, state="completed")
        return original(*args, **kwargs)

    monkeypatch.setattr(log, "append_event", accept_before_note)
    _reply(log, rid, work_context(log, rid, "codex"), _update(job, state="review", detail="Verified output"))
    assert log.get_work_item(rid, job["item_id"])["state"] == "completed"
    assert not any(e["kind"] == "system_note" for e in log.list_events(rid))
