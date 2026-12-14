"""Normal chat is independent of historical work, including jobs awaiting a decision."""
from contextlib import closing

import pytest

from test_concile_characterization import Harness

DONE = 'Verified.\n[CONCILE_STATUS status=done]'


@pytest.fixture
def chat(tmp_path, monkeypatch):
    with closing(Harness(tmp_path, monkeypatch, auto_mode="complete", auto_max_rounds=0)) as h:
        for provider in h.providers.values():
            provider.default_text = DONE
        yield h


def test_auto_continues_without_mentions_and_ignores_archived_work(chat):
    h = chat
    for name, kind, state in (("job", "job", "waiting"), ("decision", "decision", "pending"),
                              ("first", "request", "running"), ("second", "request", "acknowledged")):
        item = h.log.put_work_item(h.room_id, kind=kind, origin=name, source="pi",
                                   target="user" if kind == "decision" else "codex",
                                   summary="archived-" + name, reference="external-v1",
                                   state=state if kind == "job" else "pending")
        if kind == "request":
            h.log.transition_work_item(h.room_id, item["item_id"], revision=1, state=state, detail="Accepted")
    before = h.log.list_work_items(h.room_id)
    h.providers["codex"].script("reply", text='First pass.\n[CONCILE_STATUS status=continue]')
    result = h.finish(h.send_async("@codex Check the output"))
    assert result["autopilot"]["stop_reason"] == "quorum_done"
    assert len(h.providers["codex"].calls) == 2
    assert not h.providers["pi"].calls
    assert h.log.list_work_items(h.room_id) == before
    for call in h.providers["codex"].calls:
        assert "archived-" not in call["prompt"] and "CONCILE_WORK" not in call["prompt"]


@pytest.mark.parametrize("footer", ["", "\n[CONCILE_STATUS status=done]", "\n[CONCILE_STATUS status=handoff to=@pi]"])
def test_direct_peer_request_reaches_target_once_without_persistent_task(chat, footer):
    h = chat
    h.providers["codex"].script("reply", text="@pi Inspect FR-17/A" + footer)
    result = h.finish(h.send_async("@codex Check"))
    assert result["autopilot"]["stop_reason"] == "quorum_done"
    peer, = h.providers["pi"].calls
    assert "FR-17/A" in peer["prompt"]
    assert h.log.list_work_items(h.room_id) == []


@pytest.mark.parametrize("text", [
    "I reviewed this with @pi. Any issues?",
    "    @pi Example only",
    "@missing Check",
    "@user Result",
    "~~~\n@pi Code\n[CONCILE_STATUS status=handoff to=@pi]\n~~~",
    "CONCILE_WORK {\"kind\":\"request\",\"to\":\"@pi\",\"summary\":\"Check\"}\n" + DONE,
])
def test_plain_replies_do_not_authorize_extra_calls(chat, text):
    h = chat
    h.providers["codex"].script(text=text)
    result = h.finish(h.send_async("@codex Verify"))
    assert result["autopilot"]["stop_reason"] == "quorum_done"
    assert len(h.providers["codex"].calls) == 1 and not h.providers["pi"].calls
    assert not h.log.list_work_items(h.room_id)


def test_auto_human_decision_overrides_an_address_and_preserves_question(chat):
    question = "Confirm this version? " + "a" * 300
    chat.providers["codex"].script(text=f'@pi Review\n[CONCILE_STATUS status=need_human reason="{question}"]')
    result = chat.finish(chat.send_async("@codex Inspect"))
    assert result["autopilot"]["stop_reason"] == "need_human"
    assert question in chat.log.list_events(chat.room_id)[-1]["content"]
    assert not chat.providers["pi"].calls
    assert not chat.log.list_work_items(chat.room_id)


def test_auto_peer_cannot_expand_access(tmp_path, monkeypatch):
    from test_concile_characterization import _seat

    seats = [_seat("pi", "pi", "", "read-only"), _seat("codex", "codex", "", "full-access")]
    with closing(Harness(tmp_path, monkeypatch, auto_mode="complete", seats=seats)) as h:
        h.providers["pi"].script(text="@codex Change this")
        result = h.finish(h.send_async("@pi Inspect"))
        assert result["autopilot"]["stop_reason"] == "seat_error"
        assert not h.providers["codex"].calls


def test_invalid_handoff_pauses_without_opening_a_discussion(chat):
    chat.providers["codex"].script(text="Review.\n[CONCILE_STATUS status=handoff to=@missing]")
    result = chat.finish(chat.send_async("@codex Inspect"))
    assert result["autopilot"]["stop_reason"] == "need_human"
    assert len(chat.providers["codex"].calls) == 1 and not chat.providers["pi"].calls


def test_direct_result_reaches_requester_before_quorum(chat):
    chat.providers["codex"].script(text="@pi Inspect FR-17")
    chat.providers["pi"].script(text="@codex FR-17 verified.\n[CONCILE_STATUS status=done]")
    result = chat.finish(chat.send_async("@codex Check"))
    assert result["autopilot"]["stop_reason"] == "quorum_done"
    _, receipt = chat.providers["codex"].calls
    assert "FR-17 verified." in receipt["prompt"]
    assert len(chat.providers["pi"].calls) == 1


def test_divergent_prose_alone_does_not_buy_a_discussion(chat):
    chat.providers["codex"].script(text="I agree.")
    chat.providers["pi"].script(text="I disagree.")
    result = chat.finish(chat.send_async("Check"))
    assert result["autopilot"]["stop_reason"] == "quorum_done"
    assert len(chat.providers["codex"].calls) == len(chat.providers["pi"].calls) == 1
