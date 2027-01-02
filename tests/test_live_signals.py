"""Only a complete, explicit request in the answer stream can authorize a live handoff."""

import pytest

from concile.reply_text import keep_ends
from concile.turns.live_signals import LiveSignal, LiveSignalScanner


SENDER = "antigravity"
TARGET = "gpt-6.3-astra"
MARKER = f'[CONCILE_STATUS status=handoff to=@{TARGET} reason="Review patch"]'
EXPECTED = LiveSignal(SENDER, TARGET, "Review patch")


def scanner():
    return LiveSignalScanner(SENDER, [SENDER, TARGET, "claude"])


def test_split_snapshots_and_quiet_tail_emit_exactly_once():
    stream = scanner()
    text = "Running tests.\r\n" + MARKER
    for n in range(len(text)):
        assert stream.feed(text[:n]) == []
    assert stream.feed(text) == [EXPECTED]
    assert stream.feed(text) == []
    assert stream.feed(text + "\r\n" + MARKER) == []
    assert stream.feed("") == []
    assert stream.feed(MARKER.replace("Review patch", " REVIEW   Patch ")) == []
    assert stream.feed(MARKER.replace(TARGET, "claude")) == [LiveSignal(SENDER, "claude", "Review patch")]


def test_strict_fields_in_any_order_and_multiple_markers_per_snapshot():
    text = f"   [CONCILE_STATUS reason='Review patch' To=@{TARGET.upper()} STATUS=HANDOFF]\n"
    assert scanner().feed(text + MARKER.replace("Review patch", "Check tests")) == [
        EXPECTED, LiveSignal(SENDER, TARGET, "Check tests")]


@pytest.mark.parametrize("text", [
    "@gpt-6.3-astra please review",
    "Example: " + MARKER, "> " + MARKER, "    " + MARKER, "\t" + MARKER, "`" + MARKER + "`",
    MARKER + " example", MARKER + MARKER, MARKER[:-1], MARKER[:-2] + "]",
    MARKER.replace("handoff", "done"), MARKER.replace("handoff", "delegate"),
    MARKER.replace("handoff", "handoff status=done"),
    MARKER.replace("handoff", "handoff extra=value"),
    MARKER.replace(TARGET, TARGET + ",@claude"), MARKER.replace(TARGET, SENDER),
    MARKER.replace(TARGET, "disabled"), MARKER.replace("@" + TARGET, TARGET),
    MARKER.replace(TARGET, TARGET + " to=@claude"),
    MARKER.replace("Review patch", " "), MARKER.replace("Review patch", "a" * 513),
    MARKER.replace("Review patch", "a\nb"), MARKER.replace("Review patch", "a\x00b"),
    MARKER.replace(' reason="Review patch"', ""),
])
def test_invalid_or_ambiguous_controls_are_inert(text):
    assert not scanner().feed(text + "\n")


@pytest.mark.parametrize("fence", ["````", "~~~~"])
def test_fences_split_across_updates_and_rewrites(fence):
    stream = scanner()
    quoted = f"  {fence}text\n{fence[:3]}\n{MARKER}\n{fence} not the end\n{MARKER}"
    for i in range(len(quoted) + 1):
        assert stream.feed(quoted[:i]) == []
    assert stream.feed(quoted + "\n" + fence + "\n" + MARKER) == [EXPECTED]
    # A rewritten prefix must be reparsed, even if the new snapshot is longer.
    assert stream.feed(fence + "\n" + "a" * 1000 + "\n" + MARKER.replace(TARGET, "claude")) == []
    assert stream.feed(MARKER.replace(TARGET, "claude")) == [LiveSignal(SENDER, "claude", "Review patch")]


def test_a_synthetic_excerpt_cannot_reveal_an_authoritative_marker():
    text = "a" * 500 + "\n```\n" + "b" * 500 + "\n" + MARKER
    stream = scanner()
    clipped = keep_ends(text, 400)
    assert clipped.endswith(MARKER)
    assert not stream.feed(clipped)
    assert not stream.feed(clipped + "\n" + MARKER)
    assert not stream.feed(text)
    assert stream.feed(text + "\n```\n" + MARKER) == [EXPECTED]


def test_a_long_reply_can_request_many_different_handoffs():
    markers = [MARKER.replace("Review patch", f"Task {i}") for i in range(20)]
    assert len(scanner().feed("\n".join(markers))) == 20


def test_distinct_budget_survives_rewrites_and_reasons_are_redacted(monkeypatch):
    monkeypatch.setattr("concile.turns.live_signals._MAX_SIGNALS", 4)
    stream = scanner()
    first, = stream.feed(MARKER.replace("Review patch", "password=synthetic_test_value"))
    assert "synthetic_test_value" not in first.reason
    assert "synthetic_test_value" not in first.key[-1]
    markers = [MARKER.replace("Review patch", str(i)) for i in range(10)]
    assert [s.reason for s in stream.feed("\n".join(markers))] == ["0", "1", "2"]
    assert not stream.feed(MARKER)


def test_revalidate_before_dispatch_after_replacement_or_tail_extension():
    stream = scanner()
    assert not stream.contains(EXPECTED)
    assert stream.feed(MARKER) == [EXPECTED]
    assert stream.contains(EXPECTED)
    assert not stream.feed(MARKER + " was the example.")
    assert not stream.contains(EXPECTED)
    assert not stream.feed(MARKER + "\nNow running.")
    assert stream.contains(EXPECTED)
    assert not stream.feed("```text\n" + MARKER)
    assert not stream.contains(EXPECTED)
    assert not stream.feed(MARKER + "\n" + "a" * 300_000)
    assert not stream.contains(EXPECTED)


def test_revalidate_after_distinct_budget_exhausted(monkeypatch):
    monkeypatch.setattr("concile.turns.live_signals._MAX_SIGNALS", 4)
    stream = scanner()
    text = "\n".join(MARKER.replace("Review patch", str(i)) for i in range(4))
    signals = stream.feed(text)
    assert all(stream.contains(signal) for signal in signals)
    assert not stream.feed(text + " illustration")
    assert not stream.contains(signals[-1])
    assert stream.contains(signals[0])
