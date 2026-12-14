"""Deferred work must still have a cause when the busy seat becomes available."""

import pytest

from concile.turns.coordinator import SeatCompletion
from concile.turns.peer import PeerRequest
from concile.turns.waves import WaveKind
from test_concile_characterization import Harness
from test_unlimited_wave_retention import _coordinator, _wave

DONE = '[CONCILE_STATUS status=done]'
ADDRESSED = '[CONCILE_STATUS status=done to=@codex]'
REQUEST = 'CONCILE_WORK {"kind":"request","to":"@codex","summary":"Verify export","reference":"a"}\n'


@pytest.fixture
def rolling(tmp_path, monkeypatch):
    h = Harness(tmp_path, monkeypatch, gates=["busy", "send"], auto_mode="complete", auto_max_rounds=5)
    h.orch.autopilot.rolling_grace_s = 0
    for provider in h.providers.values():
        provider.default_text = DONE
    try:
        yield h
    finally:
        h.close()


@pytest.mark.parametrize("body,reason,close_count,calls", [
    ("", "", 2, 1),
    ("", "Verify export", 2, 1),
    ("", "Export checksum changed", 2, 2),
    ("New export has a checksum mismatch.\n", "", 2, 2),
    ("", "", 1, 2),
])
def test_deferred_wake_rechecks_each_request_and_preserves_a_new_result(rolling, body, reason, close_count, calls):
    h = rolling
    reports = REQUEST + REQUEST.replace('"a"', '"b"')
    h.providers["codex"].script("reply", text=DONE, gate="busy")
    footer = ADDRESSED.replace("]", f' reason="{reason}"]') if reason else ADDRESSED
    h.providers["pi"].script("reply", text=body + reports + footer, gate="send")
    box = h.send_async("Verify the export")
    h.gates.wait_reached("busy")
    if body:
        # Only the addressed result makes this second call useful. It must survive the 12-event window.
        for n in range(15):
            h.log.append_event(h.room_id, author_seat="user", kind="system_note", content=f"Earlier note {n}")
    h.gates.release("send")
    try:
        h.gates.wait_passed("note:waiting_inflight")
        h.gates.wait_passed("note:peer_forwarded#2")
        items = h.log.list_work_items(h.room_id)
        assert len(items) == 2
        for item in items[:close_count]:
            h.log.transition_work_item(h.room_id, item["item_id"], revision=item["revision"], state="completed")
    finally:
        h.gates.release("busy")
    result = h.finish(box)
    assert len(h.providers["codex"].calls) == calls
    if body:
        assert body.strip() in h.providers["codex"].calls[1]["prompt"]
    if reason and calls == 2:
        assert reason in h.providers["codex"].calls[1]["prompt"]
    if close_count == 2:
        assert result["autopilot"]["stop_reason"] == "quorum_done"
    else:
        events = h.log.list_events(h.room_id)
        accepted = [e["metadata"] for e in events if e["metadata"].get("reason_code") == "peer_forwarded"]
        assert [m["steering_evidence"] for m in accepted] == ["transport_accepted"] * 2
        first, second = [e["metadata"] for e in events if e["author_seat"] == "codex"]
        assert "work_projection" not in first
        assert second["work_projection"] == {items[1]["item_id"]: items[1]["revision"]}
        assert h.log.get_work_item(h.room_id, items[1]["item_id"])["state"] == "forwarded"


@pytest.mark.parametrize("delivered,calls", [([42], 0), ([41, 43], 1)])
def test_only_exact_delivery_evidence_consumes_an_addressed_result(delivered, calls):
    root = _wave(WaveKind.STREAMING, 1, ("pi", "codex"))
    co = _coordinator(root)
    launched = []
    co.host.launch_autopilot_wave = lambda _, launch: launched.append(launch) or root
    source = {"ok": True, "handle": "pi", "text": "New result.\n" + ADDRESSED, "event": {"seq": 42}}
    co._evaluate([SeatCompletion("pi", source, "r1", 1)], {"codex": "r1"})
    target = {"ok": True, "handle": "codex", "text": DONE, "event": {"metadata": {"delivered_seqs": delivered}}}
    co._evaluate([SeatCompletion("codex", target, "r1", 1)], {})
    assert [wave.targets for wave in launched] == [("codex",)] * calls


def test_cancel_after_local_queue_has_no_receipt_or_second_interruption(rolling, monkeypatch):
    h = rolling
    attempts = []

    def enqueue(*args, **kwargs):
        attempts.append(kwargs["run_id"])
        return {"ok": True, "steered": True, "steering_evidence": "queued"}

    monkeypatch.setattr("concile.providers.registry.steer", enqueue)
    h.providers["codex"].script("stream_until_cancel")
    h.providers["pi"].script("reply", text=REQUEST + DONE, gate="send")
    box = h.send_async("Review the export")
    h.gates.wait_passed("codex:streaming")
    h.gates.release("send")
    try:
        h.gates.wait_passed("note:peer_queued", timeout=3)
        item, = h.log.list_work_items(h.room_id)
        queued, = [e["metadata"] for e in h.log.list_events(h.room_id)
                   if e["metadata"].get("reason_code") == "peer_queued"]
        assert queued["steering_evidence"] == "queued" and queued["work_item_id"] == item["item_id"]
        session, _ = h.orch.autopilot.running_session(h.room_id)
        co = session.wakeup_cb.__self__
        co._forward_peer(PeerRequest("pi", "codex", "request", "evt", attempts[0], "Verify", item["item_id"]))
        assert len(attempts) == 1
        assert not h.gates.passed("note:peer_forwarded")
    finally:
        h.orch.stop_room_run(h.room_id)
    assert h.finish(box)["autopilot"]["stop_reason"] == "user_stop"
    item, = h.log.list_work_items(h.room_id)
    assert item["state"] == "pending" and item["forward_claimed"]
