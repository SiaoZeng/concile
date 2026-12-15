"""A native thread held by a second client is neither a missing session nor an accepted turn."""
from contextlib import closing

import pytest

from concile.providers.base import SessionWriterConflict
from test_concile_characterization import Harness


@pytest.mark.parametrize("mode", ["group", "complete", "off"])
@pytest.mark.parametrize("failure", ["first", "delivered", "sent", "fork", "again", "none"])
def test_writer_recovery_is_scoped_to_one_pre_send_conflict(tmp_path, monkeypatch, mode, failure):
    with closing(Harness(tmp_path, monkeypatch, auto_mode=mode)) as h:
        provider = h.providers["codex"]
        provider.default_text = "Finished."
        send = provider.run_turn
        if failure != "first":
            h.finish(h.send_async("@codex Verify the source"))
        previous = h.log.get_seat_session(h.room_id, "codex") or {}
        calls, forks = [], []

        def fork(turn):
            forks.append(turn)
            if failure == "fork":
                raise RuntimeError("Changed head")
            return "native_copy"

        def run(prompt, **kw):
            calls.append(kw.get("thread_id"))
            if len(calls) == 1 or failure == "again":
                if failure == "sent":
                    kw["on_mutating_send"]("turn/start")
                if failure == "delivered":
                    kw["on_context_delivered"]()
                raise SessionWriterConflict("Busy", kw.get("thread_id") or "", fork)
            return send(prompt, **kw)

        monkeypatch.setattr(provider, "run_turn", run)
        h.finish(h.send_async("@codex Compare the final frame"))
        current = h.log.get_seat_session(h.room_id, "codex") or {}
        notes = [e for e in h.log.list_events(h.room_id) if e["metadata"].get("session_forked")]
        if failure in ("again", "none"):
            assert calls == [previous["external_thread_id"], "native_copy"]
            assert current["external_thread_id"] == "native_copy"
            assert current["parent_thread_id"] == previous["external_thread_id"]
            assert len(notes) == 1 and forks == ["codex_turn_1"]
            if failure == "none":
                assert len(provider.calls) == 2
                assert "Compare the final frame" in provider.calls[-1]["prompt"]
                assert current["last_projected_seq"] > previous["last_projected_seq"]
            else:
                assert current["last_projected_seq"] == previous["last_projected_seq"]
        else:
            assert len(calls) == 1 and not notes
            assert len(forks) == int(failure == "fork")
            assert current.get("external_thread_id") == previous.get("external_thread_id")


def test_successful_peer_cannot_retry_a_rejected_fork(tmp_path, monkeypatch):
    with closing(Harness(tmp_path, monkeypatch, auto_mode="complete", auto_max_rounds=6)) as h:
        h.providers["codex"].default_text = "Complete"
        h.providers["pi"].default_text = "Complete"
        h.finish(h.send_async("@codex Inspect"))
        forks = []

        def fork(turn):
            forks.append(turn)
            raise RuntimeError("Foreign turn")

        def reject(prompt, **kw):
            raise SessionWriterConflict("Busy", kw["thread_id"], fork)

        monkeypatch.setattr(h.providers["codex"], "run_turn", reject)
        out = h.finish(h.send_async("Both review"))
        assert forks == ["codex_turn_1"]
        assert out["autopilot"]["stop_reason"] == "seat_error"


def test_changed_binding_rejects_stale_native_copy_and_keeps_receipts(tmp_path, monkeypatch):
    with closing(Harness(tmp_path, monkeypatch, auto_mode="complete")) as h:
        h.providers["codex"].default_text = "Verified."
        h.finish(h.send_async("@codex Inspect"))
        s = h.log.get_seat_session(h.room_id, "codex")
        assert h.log.last_completed_turn(h.room_id, "codex", "wrong") == ""
        assert h.log.last_completed_turn(h.room_id, "codex", s["external_thread_id"]) == "codex_turn_1"
        h.log.upsert_seat_session(h.room_id, "codex", external_thread_id="replacement")
        expected = h.log.get_seat_session(h.room_id, "codex")
        with pytest.raises(ValueError):
            h.log.adopt_verified_fork(h.room_id, "codex", s["external_thread_id"], "stale_copy",
                                      guard=lambda conn: None, locale="en")
        assert h.log.get_seat_session(h.room_id, "codex") == expected
        assert not any(e["metadata"].get("session_forked") for e in h.log.list_events(h.room_id))
