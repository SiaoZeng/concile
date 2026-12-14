"""Turn state, independent requests, and decisions survive overlapping conversations."""

import pytest

from concile.turns.peer import requests_from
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
        assert not h.log.list_work_items(h.room_id)
        assert len(h.providers["codex"].steers) == 1
    finally:
        h.gates.release("busy")
    h.finish(box)
