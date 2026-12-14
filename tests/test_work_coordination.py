"""Turn state, independent requests, and decisions survive overlapping conversations."""

import pytest

from concile.ledger_work import WorkItemError
from concile.turns.peer import requests_from
from concile.work_protocol import confirm_draft, record_reply, work_context
from test_concile_characterization import Harness

DONE = 'Verified.\n[CONCILE_STATUS status=done reason="verified"]'
QUESTION = 'Review the latest output.\n[CONCILE_STATUS status=continue to=@codex reason="review"]'


@pytest.fixture
def room(tmp_path, monkeypatch):
    h = Harness(tmp_path, monkeypatch, gates=["busy", "submit"], auto_mode="complete", auto_max_rounds=5)
    h.orch.autopilot.rolling_grace_s = 0
    for provider in h.providers.values():
        provider.default_text = DONE
    try:
        yield h
    finally:
        h.close()



def test_continue_can_request_peer_help_without_yielding_own_work():
    text = 'Check the missing controls too.\n[CONCILE_STATUS status=continue to=@beta reason="Working"]'
    requests = requests_from({"ok": True, "handle": "alpha", "event": {"event_id": "evt_1", "content": text}},
                             {"beta": "run_1"}, ["alpha", "beta"])
    assert len(requests) == 1 and requests[0].status == "continue"
    assert "missing controls" in requests[0].text and "CONCILE_STATUS" not in requests[0].text


def test_same_wave_continue_steers_once_and_sender_continues(room):
    h = room
    h.providers["codex"].script("reply", text=DONE, gate="busy")
    h.providers["pi"].script("reply", text=QUESTION, gate="submit")
    box = h.send_async("Work in parallel")
    h.gates.wait_reached("busy")
    h.gates.release("submit")
    try:
        h.gates.wait_passed("note:peer_forwarded", timeout=3)
        h.gates.wait_passed("pi:returning#2", timeout=3)
        item, = h.log.list_work_items(h.room_id)
        assert item["state"] == "forwarded" and item["target"] == "codex"
        assert len(h.providers["codex"].steers) == 1
    finally:
        h.gates.release("busy")
    h.finish(box)


def test_human_preview_rechecks_text_and_wakes_idle_peer_before_source_ends(room):
    h = room
    h.providers["pi"].script("reply", text=DONE, gate="busy")
    box = h.send_async("Observe external work")
    h.gates.wait_reached("busy")
    h.gates.wait_passed("note:waiting_inflight")
    try:
        run = h.log.list_runs(h.room_id)[0]["run_id"]

        def preview(text):
            h.log.coalescer.update_seat(run, "pi", {"status": "streaming", "partial_text": text})
            draft, = h.orch.get_snapshot(room_id=h.room_id)["work_drafts"]
            return draft["draft_id"]

        old = preview(QUESTION)
        current = preview("Version two. " + QUESTION)
        assert len(h.providers["codex"].calls) == 1 and not h.log.list_work_items(h.room_id)
        info = h.log.get_room(h.room_id)
        with pytest.raises(WorkItemError):
            confirm_draft(h.orch, info, old)
        confirm_draft(h.orch, info, current)
        with pytest.raises(WorkItemError):
            confirm_draft(h.orch, info, current)
        h.gates.wait_passed("codex:returning#2", timeout=3)
        assert "Version two" in h.providers["codex"].calls[1]["prompt"]
    finally:
        h.gates.release("busy")
    h.finish(box)
    item, = h.log.list_work_items(h.room_id)
    assert item["state"] == "forwarded"


def test_external_job_prevents_false_done_without_creating_a_timer(room):
    h = room
    job = 'CONCILE_WORK {"kind":"job","summary":"Output pending","reference":"work-1","after":43200}\n'
    h.providers["pi"].script("reply", text=job + DONE.splitlines()[-1])
    result = h.finish(h.send_async("Record external work"))
    item, = h.log.list_work_items(h.room_id)
    assert item["kind"] == "job" and item["state"] == "waiting" and item["due_at"]
    assert result["autopilot"]["stop_reason"] == "work_pending"
    assert not h.orch.scheduler.list_schedules(room_id=h.room_id)


def _report(h, content, versions=None, source="pi"):
    ev = h.log.append_event(h.room_id, kind="proposal", author_seat=source, content=content,
                            metadata={"run_id": "run_first"})
    return record_reply(h.log, h.room_id, source, ["pi", "codex"], ev, versions or {}, autopilot=True, reply=content)


def test_distinct_requests_revision_bound_ack_and_human_approval(room):
    h = room
    text = ('CONCILE_WORK {"kind":"request","to":"@codex","summary":"Check the output"}\n'
            'CONCILE_WORK {"kind":"decision","summary":"Approve?","reference":"v2"}\n'
            '[CONCILE_STATUS status=need_human reason="Approve?"]')
    request, decision = _report(h, text)
    versions = work_context(h.log, h.room_id, "codex")["revisions"]
    for item in [request, decision]:
        ack = ('CONCILE_WORK {"item_id":"%s","revision":1,"state":"completed","detail":"Done"}\n'
               '[CONCILE_STATUS status=done]') % item["item_id"]
        _report(h, ack, {}, "codex")
        _report(h, ack, versions, "pi")
        assert h.log.get_work_item(h.room_id, item["item_id"])["state"] == "pending"
        _report(h, ack, versions, "codex")
    assert h.log.get_work_item(h.room_id, request["item_id"])["state"] == "completed"
    assert h.log.get_work_item(h.room_id, decision["item_id"])["state"] == "pending"
    reason = "x" * 266
    h.log.transition_work_item(h.room_id, decision["item_id"], revision=1, state="completed", detail=reason)
    assert reason in work_context(h.log, h.room_id, "pi")["text"]


@pytest.mark.parametrize("prefix,suffix", [("~~~\n", ""), ("", "\nExample"), ("", "\n" + DONE), ("    ", "")])
def test_examples_and_intermediate_text_are_not_instructions(room, prefix, suffix):
    text = prefix + QUESTION.splitlines()[-1] + suffix
    assert not _report(room, text)
    assert not work_context(room.log, room.room_id, "codex")
    assert not requests_from({"ok": True, "handle": "pi", "event": {"event_id": "evt_1", "content": text}},
                             {"codex": "run_1"}, ["pi", "codex"])


def test_42_earlier_requests_survive_end_of_turn_without_becoming_authority(room):
    h = room
    merged = "\n".join(f"Step {n}. {QUESTION}" for n in range(42)) + "\n" + DONE
    assert _report(h, merged) == []
    held = h.log.list_work_items(h.room_id)
    assert len(held) == 42 and all(r["state"] == "draft" for r in held)
    assert not work_context(h.log, h.room_id, "codex")
    chosen = held[0]["item_id"]
    with pytest.raises(WorkItemError):
        h.log.claim_work_forward(h.room_id, chosen, revision=1)
    h.log.transition_work_item(h.room_id, chosen, revision=1, state="pending")
    assert work_context(h.log, h.room_id, "codex")["revisions"] == {chosen: 2}


def test_live_forward_includes_only_the_confirmed_section(room):
    joined = "Do not forward this yet.\n" + QUESTION.splitlines()[-1] + "\n" + QUESTION
    work = _report(room, joined)
    event = {"event_id": "evt_1", "content": joined}
    request, = requests_from({"handle": "pi", "event": event, "work_items": work, "ok": True},
                             {"codex": "run_1"}, ["pi", "codex"])
    assert "Do not forward" not in request.text and "latest output" in request.text
    assert sorted(i["state"] for i in room.log.list_work_items(room.room_id)) == ["draft", "pending"]
