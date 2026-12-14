"""ACP progress lives independently of both terminal replies and the number of prompt slots."""

from types import SimpleNamespace

import pytest

from concile.event_log import EventLog
from concile.providers.acp import adapter as acp
from concile.providers.timeouts import ProgressDeadline
from concile.turns.coalescer import is_streaming_patch
from test_concile_seat_turn import _turn


class Clock:
    def __init__(self):
        self.elapsed = 0.0

    def monotonic(self):
        return 100.0 + self.elapsed

    def time(self):
        return 1_800_000_000.0 + self.elapsed


def _tracker(*, answer=None, thinking=None, status=None):
    return acp._AcpTurnTracker(
        "sid", access_mode="read-only", workspace_path="", permission_timeout=5,
        on_delta=answer, on_thinking=thinking, on_status=status, on_context_delivered=None,
        on_permission_request=None, on_commands_updated=None,
    )


def _slot(wait):
    slot = acp._PromptSlot()
    slot.pending = SimpleNamespace(wait=wait, trace_id=1, response_received=False, exception=lambda: None)
    slot.sent.set()
    return slot


def _wait(client, tracker, clock):
    return client._await_prompt(
        tracker, ProgressDeadline(3600, 0, 0, now=clock.monotonic()),
        on_timeout=lambda *args: pytest.fail(f"Unexpected timeout: {args}"), guard_quiet_prompt=True, locale="en",
    )


@pytest.mark.parametrize("steer", [False, True])
def test_quiet_tail_visible_before_prompt_settlement_even_after_steering(monkeypatch, steer):
    clock = Clock()
    monkeypatch.setattr(acp, "time", clock)
    answer, thinking = [], []
    tracker = _tracker(answer=lambda full, _: answer.append(full), thinking=lambda full, _: thinking.append(full))
    client = acp.AcpClient(provider_id="acp")
    prefix = '[CONCILE_STATUS status=handoff to=@review reason="verify this'
    suffix = ' artifact"]'
    tracker.append_delta(prefix)
    tracker.append_thinking("Checking")
    clock.elapsed = 0.05
    tracker.append_delta(suffix)
    tracker.append_thinking(" result")
    assert answer == [prefix] and thinking == ["Checking"]

    def wait(_timeout):
        clock.elapsed += 0.1
        if clock.elapsed < 0.3:
            return False
        # This must already be visible even if the turn remains open for hours.
        assert answer == [prefix, prefix + suffix]
        assert thinking == ["Checking", "Checking result"]
        tracker.cancelled = True
        return True

    latest = _slot(wait)

    def settle_old(_timeout):
        tracker.swap_slot(latest)
        return True

    tracker.swap_slot(_slot(settle_old) if steer else latest)
    try:
        assert _wait(client, tracker, clock) is latest.pending
        tracker.flush_callbacks()
        assert len(answer) == len(thinking) == 2
        assert tracker.last_activity == 100.05  # UI publication is not provider progress.
    finally:
        client.close()


@pytest.mark.parametrize("tool", [False, True])
def test_quiet_status_reaches_live_seat_without_faking_progress(tmp_path, monkeypatch, tool):
    clock = Clock()
    monkeypatch.setattr(acp, "time", clock)
    turn, host = _turn()
    log = host.log = EventLog(tmp_path / "turn.db")
    config = [{"handle": "seat", "provider": "acp", "enabled": True, "access_mode": "read-only"}]
    room = log.create_room(workspace_path=str(tmp_path), seat_configs=config)
    run_id = turn.w.run_id
    log.create_run(room_id=room["room_id"], run_id=run_id, round_id="rnd_1", mode="chat",
                   prompt_preview="", seat_configs=room["seat_configs"])
    log.coalescer.update_seat(run_id, "seat", {"status": "running"})
    turn._on_delta("first output", "first output")

    def live():
        return log.coalescer.live_states(run_id)["seat"]

    initial_progress = live()["last_progress_at"]
    warnings = []
    client = acp.AcpClient(provider_id="acp")

    def on_status(status):
        warnings.append(status)
        turn._on_provider_activity(status)

    tracker = _tracker(status=on_status)
    if tool:
        tracker.tool_calls.append({"tool_call_id": "abc", "status": "in_progress"})

    def wait(_timeout):
        if not clock.elapsed:
            clock.elapsed = 301
            return False
        assert live()["quiet_since"] == clock.time() - clock.elapsed
        assert live()["quiet_tool"] is tool
        assert live()["last_progress_at"] == initial_progress
        assert len(warnings) == 1 and isinstance(warnings[0], str)
        if clock.elapsed < 900 and tool:
            clock.elapsed = 13 * 3600
            return False
        tracker.touch()
        assert not live().get("quiet_since") and not live().get("quiet_tool")
        assert not live()["activity"]
        return True

    slot = _slot(wait)
    tracker.swap_slot(slot)
    try:
        assert _wait(client, tracker, clock) is slot.pending
        assert is_streaming_patch({"activity": "waiting", "quiet_since": clock.time(), "quiet_tool": tool})
    finally:
        client.close()
        log.close()


def test_overflow_keeps_redacted_tail_in_preview_and_interrupted_checkpoint(tmp_path):
    import secrets
    from contextlib import closing

    from concile.db_schema import MAX_ADAPTER_RESPONSE_CHARS
    from concile.autopilot import parse_seat_signal

    turn, host = _turn()
    with closing(EventLog(tmp_path / "turn.db")) as log:
        host.log = log
        config = [{"handle": "seat", "provider": "acp", "enabled": True, "access_mode": "read-only"}]
        room = log.create_room(workspace_path=str(tmp_path), seat_configs=config)
        run = turn.w.run_id
        log.create_run(room_id=room["room_id"], run_id=run, round_id="rnd_1", mode="chat",
                       prompt_preview="", seat_configs=room["seat_configs"])
        log.coalescer.update_seat(run, "seat", {"status": "running"})
        start = "Original goal\n"
        marker = '\n[CONCILE_STATUS status=handoff to=@review reason="Review latest result"]'
        sample = secrets.token_hex(32)
        # If slicing precedes redaction, a suffix of the value would lose its credential key.
        tail = (MAX_ADAPTER_RESPONSE_CHARS - 48) // 2
        raw = start + ("a" * 90000) + "\npassword=" + sample + "\n" + ("b" * (tail - 33 - len(marker))) + marker
        turn._on_delta(raw, raw)
        live = log.coalescer.live_states(run)["seat"]["partial_text"]
        assert len(live) <= MAX_ADAPTER_RESPONSE_CHARS
        assert live.startswith(start) and live.endswith(marker)
        assert "truncated" in live and sample[-24:] not in live
        signal = parse_seat_signal(live, handle="seat", enabled_handles=["seat", "review"], mode="chat")
        assert signal["status"] == "handoff" and signal["to"] == ["review"]
        assert not log.list_work_items(room["room_id"])
        log.coalescer.update_seat(run, "seat", {"status": "cancelled"}, checkpoint=True)
        ev, = log.list_events(room["room_id"])
        assert ev["metadata"]["partial_checkpoint"] and ev["content"] == live
