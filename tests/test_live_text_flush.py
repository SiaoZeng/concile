"""A finished text block reaches the room before the tool call after it, not with the next text."""

import pytest

from concile.claude_adapter import _ClaudeStream
from concile.codex_adapter import _TurnTracker
from concile.hermes_adapter import _HermesStream
from concile.pi_adapter import _PiTurnTracker

PARTS = ("Checked. ", '[CONCILE_STATUS status=handoff to=@b reason="Review"]')


def _claude(seen):
    stream = _ClaudeStream(session_id=None, fork_session=False, model="m", json_schema=None, on_delta=seen,
                           on_thinking=None, on_status=None, on_session_bound=None, on_context_delivered=None)

    def event(body):
        stream.handle({"type": "stream_event", "event": body})

    return (lambda text: event({"type": "content_block_delta", "delta": {"type": "text_delta", "text": text}}),
            lambda: event({"type": "content_block_stop", "index": 0}))


def _hermes(seen):
    stream = _HermesStream(session_id=None, model="m", on_delta=seen, on_thinking=None, on_status=None,
                           on_session_bound=None, on_context_delivered=None)
    return (lambda text: stream.handle({"type": "text", "text": text}),
            lambda: stream.handle({"type": "tool_call", "name": "shell"}))


def _pi(seen):
    tracker = _PiTurnTracker(on_delta=seen, on_thinking=None, on_status=None)

    def event(body):
        tracker.handle("message_update", {"assistantMessageEvent": {"contentIndex": 0, **body}})

    return (lambda text: event({"type": "text_delta", "delta": text}),
            lambda: event({"type": "text_end", "content": "".join(PARTS)}))


def _codex(seen):
    tracker = _TurnTracker("thread", seen, None, None)
    return (lambda text: tracker.append_delta(text, "item"),
            lambda: tracker.complete_item({"type": "agentMessage", "id": "item", "phase": "commentary"}))


@pytest.mark.parametrize("adapter", [_claude, _codex, _hermes, _pi])
def test_finished_text_is_published_once_before_a_long_tool_call(adapter, monkeypatch):
    monkeypatch.setattr("time.monotonic", lambda: 1000.0)  # every later delta falls into the throttle window
    seen = []
    delta, end = adapter(lambda full, _chunk: seen.append(full))
    for part in PARTS:
        delta(part)
    assert seen == [PARTS[0]]
    end()
    end()
    assert seen == [PARTS[0], "".join(PARTS)]


def test_codex_child_turn_publishes_new_text_only():
    seen = []
    tracker = _TurnTracker("thread", lambda full, _chunk: seen.append(full), None, None)
    for text in ("one", "two"):
        tracker.append_delta(text)
        tracker.complete_item({"type": "agentMessage"})
        tracker.begin_child()
        tracker.complete_item({"type": "agentMessage"})
    assert seen == ["one", "one\n\ntwo"]
