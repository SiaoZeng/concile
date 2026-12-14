"""Deferred work must still have a cause when the busy seat becomes available."""

import pytest

from concile.turns.coordinator import SeatCompletion
from concile.turns.waves import WaveKind
from test_concile_characterization import Harness
from test_unlimited_wave_retention import _coordinator, _wave

DONE = '[CONCILE_STATUS status=done]'
ADDRESSED = '[CONCILE_STATUS status=done to=@codex]'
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


def test_busy_receiver_gets_full_addressed_evidence_once(rolling):
    h = rolling
    body = "checksum-A " + "e" * 105000 + " checksum-Z"
    h.providers["codex"].script("reply", text=DONE, gate="busy")
    h.providers["pi"].script("reply", text=body + "\n" + ADDRESSED, gate="send")
    box = h.send_async("Verify the export")
    h.gates.wait_reached("busy")
    h.gates.release("send")
    try:
        h.gates.wait_passed("note:waiting_inflight")
        for n in range(15):
            h.log.append_event(h.room_id, author_seat="user", kind="system_note", content=f"Later note {n}")
    finally:
        h.gates.release("busy")
    result = h.finish(box)
    first, second = h.providers["codex"].calls
    assert body not in first["prompt"] and second["prompt"].count(body) == 1
    assert result["autopilot"]["stop_reason"] == "quorum_done"
    assert not h.log.list_work_items(h.room_id)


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
    h.providers["pi"].script("reply", text="Verify export.\n[CONCILE_STATUS status=continue to=@codex]", gate="send")
    box = h.send_async("Review the export")
    h.gates.wait_passed("codex:streaming")
    h.gates.release("send")
    try:
        h.gates.wait_passed("note:peer_queued", timeout=3)
        assert not h.log.list_work_items(h.room_id)
        queued, = [e["metadata"] for e in h.log.list_events(h.room_id)
                   if e["metadata"].get("reason_code") == "peer_queued"]
        assert queued["steering_evidence"] == "queued" and queued["source_event_id"]
        assert len(attempts) == 1
        assert not h.gates.passed("note:peer_forwarded")
    finally:
        h.orch.stop_room_run(h.room_id)
    assert h.finish(box)["autopilot"]["stop_reason"] == "user_stop"
    assert not h.log.list_work_items(h.room_id)
