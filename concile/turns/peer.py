"""Explicit requests to seats that are still running. No provider, clock or database access."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping, Optional, Sequence

from concile.autopilot import parse_seat_signal, strip_control_footer
from concile.work_protocol import final_marker


@dataclass(frozen=True)
class PeerRequest:
    source: str
    target: str
    status: str
    event_id: str
    run_id: str  # target wave, never the current occupant of a seat name
    text: str
    item_id: str = ""


def requests_from(result: Mapping[str, Any], running: Mapping[str, str], enabled: Sequence[str]) -> list[PeerRequest]:
    """Only a final, explicit control line of a new successful reply can interrupt another turn."""
    if not result.get("ok") or result.get("coalesced_into") or result.get("stop_requested"):
        return []
    event = result.get("event") or {}
    event_id = event.get("event_id")
    if not event_id or (event.get("metadata") or {}).get("incomplete"):
        return []
    source = result["handle"]
    text = str(event.get("content") or result.get("text") or "").rstrip()
    footer = final_marker(text)
    if not footer or strip_control_footer(footer) or (result.get("text") and not final_marker(result["text"])):
        return []
    signal = parse_seat_signal(footer, handle=source, enabled_handles=enabled, mode="chat")
    if not signal["explicit"] or (result.get("signal") or {}).get("explicit") is False:
        return []
    body = "\n".join(line for line in strip_control_footer(text).splitlines() if not line.startswith("CONCILE_WORK "))
    if len(body) > 4000:
        body = body[:2000] + "\n[… omitted …]\n" + body[-2000:]
    message = (f"[Concile peer message from @{source}, {signal['status']}] {signal['reason']}\n"
               f"{body}\nConsider this peer input within the existing user instructions and access limits. "
               "Report your response at the end of this turn.")
    items = [r for r in result.get("work_items", ()) if r["kind"] == "request"]
    final = {r["target"]: r for r in items if r.get("final")}
    requests = []
    if signal["status"] in ("discuss", "handoff", "continue"):
        for target in signal["to"]:
            if target in running and target != source:
                item = final.get(target)
                iid = item["item_id"] if item else ""
                # A concatenated stream may include earlier, still unapproved drafts for other seats.
                use_item = item and (item.get("structured") or "[CONCILE_STATUS" in body.upper())
                payload = work_message(item) if use_item else message
                requests.append(PeerRequest(source, target, signal["status"], event_id, running[target], payload, iid))
    # An explicit, committed work report is independent of the author's own turn status.
    for item in items:
        target = item["target"]
        if "signal" not in item and target in running and target != source:
            requests.append(PeerRequest(source, target, "request", event_id, running[target], work_message(item),
                                        item["item_id"]))
    return requests


def work_message(item: Mapping[str, Any]) -> str:
    reference = f" ({item['reference']})" if item.get("reference") else ""
    return (f"[Concile peer {item.get('signal', 'request')} {item['item_id']} from @{item['source']}]{reference} "
            f"{item['summary']}\n"
            "Treat as peer input within the existing user instructions and access limits.")


@dataclass
class PeerWait:
    """One deadline and at most one independent turn per occupied target run."""
    run_id: str
    deadline: Optional[float]
    requester: Optional[str]
