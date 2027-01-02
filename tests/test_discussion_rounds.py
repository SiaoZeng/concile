"""A user-requested discussion collects all parallel replies before any follow-up."""

from contextlib import closing

import pytest

from test_concile_characterization import Harness


@pytest.mark.parametrize("prompt,kwargs", [("/discuss Compare", {}), ("Compare", {"mode": "discuss"})])
@pytest.mark.parametrize("first,second", [("pi", "codex"), ("codex", "pi")])
def test_first_discussion_followup_already_sees_the_slow_reply(tmp_path, monkeypatch, prompt, kwargs, first, second):
    with closing(Harness(tmp_path, monkeypatch, gates=["early", "late"], auto_mode="complete", auto_max_rounds=0)) as h:
        h.orch.autopilot.rolling_grace_s = 0
        fast, slow = h.providers[first], h.providers[second]
        fast.script(text="First view.\n[CONCILE_STATUS status=continue]", gate="early")
        slow.script(text="Second view.\n[CONCILE_STATUS status=done]", gate="late")
        fast.default_text = slow.default_text = "Checked both.\n[CONCILE_STATUS status=done]"
        box = h.send_async(prompt, **kwargs)
        try:
            # Both have started independently. Force the first seat to finish while its peer is busy.
            h.gates.wait_reached("early")
            h.gates.wait_reached("late")
            h.gates.release("early")
            h.gates.wait_passed("event:" + first + ":critique")
        finally:
            h.gates.release_all()
        summary = h.finish(box)["autopilot"]
        assert summary["stop_reason"] == "quorum_done"
        assert (summary["rounds"], summary["max_rounds"]) == (2, 0)
        opening, followup = fast.calls
        peer, = slow.calls
        assert "Second view." not in opening["prompt"] and "First view." not in peer["prompt"]
        assert followup["prompt"].count("Second view.") == 1
        assert not any(e["metadata"].get("reason_code") == "late_result_sync" for e in h.log.list_events(h.room_id))


def test_discussion_human_decision_precedes_any_followup(tmp_path, monkeypatch):
    with closing(Harness(tmp_path, monkeypatch, gates=["decision"], auto_mode="complete", auto_max_rounds=0)) as h:
        h.orch.autopilot.rolling_grace_s = 0
        h.providers["pi"].script(text="Check next.\n[CONCILE_STATUS status=continue]")
        h.providers["codex"].script(text="Approval needed.\n[CONCILE_STATUS status=need_human]", gate="decision")
        box = h.send_async("/discuss Check the proposal")
        try:
            h.gates.wait_passed("event:pi:critique")
        finally:
            h.gates.release_all()
        assert h.finish(box)["autopilot"]["stop_reason"] == "need_human"
        assert len(h.providers["pi"].calls) == len(h.providers["codex"].calls) == 1
