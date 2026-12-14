"""Explicit requests to seats that are still running. No provider, clock or database access."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping, Optional, Sequence

from concile.autopilot import parse_seat_signal, strip_control_footer


@dataclass(frozen=True)
class PeerRequest:
    source: str
    target: str
    status: str
    event_id: str
    run_id: str  # target wave, never the current occupant of a seat name
    text: str


def requests_from(result: Mapping[str, Any], running: Mapping[str, str], enabled: Sequence[str]) -> list[PeerRequest]:
    """Only an explicit address or final control line of a new successful reply can interrupt another turn."""
    if not result.get("ok") or result.get("coalesced_into") or result.get("stop_requested"):
        return []
    event = result.get("event") or {}
    event_id = event.get("event_id")
    if not event_id or (event.get("metadata") or {}).get("incomplete"):
        return []
    source = result["handle"]
    text = str(event.get("content") or result.get("text") or "").rstrip()
    signal = parse_seat_signal(text, handle=source, enabled_handles=enabled, mode="chat")
    if not signal["explicit"] or (result.get("signal") or {}).get("explicit") is False:
        return []
    if result.get("text"):
        original = parse_seat_signal(result["text"], handle=source, enabled_handles=enabled, mode="chat")
        if not original["explicit"] or original["status"] != signal["status"] or original["to"] != signal["to"]:
            return []
    body = strip_control_footer(text)
    reason = signal["reason"]
    message = (f"[Concile peer message from @{source}, {signal['status']}] {reason}\n"
               f"{body}\nConsider this peer input within the existing user instructions and access limits. "
               "Report your response at the end of this turn.")
    if signal["status"] not in ("discuss", "handoff", "continue"):
        return []
    return [PeerRequest(source, target, signal["status"], event_id, running[target], message)
            for target in signal["to"] if target in running and target != source]


@dataclass
class PeerWait:
    """One deadline and at most one independent turn per occupied target run."""
    run_id: str
    deadline: Optional[float]
    requester: Optional[str]
