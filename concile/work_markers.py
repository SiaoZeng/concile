"""Parse work markers and reconstruct their stable identities without reading room state."""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any, Dict, List, Mapping, Sequence

from concile.autopilot import parse_seat_signal
from concile.redaction import redact_text
from concile.reply_text import control_lines, status_fields

_STATUS = re.compile(r'^`?\[CONCILE_STATUS\s+[^\]\n]+\]`?', re.I)


def _digest(*parts: Any) -> str:
    return "work_" + hashlib.sha256(json.dumps(parts, ensure_ascii=False).encode()).hexdigest()[:32]


def directions(text: str, run_id: str, source: str, enabled: Sequence[str]) -> List[Dict[str, Any]]:
    """Preserve individual addressed markers, even if another response immediately follows a bracket."""
    found: List[Dict[str, Any]] = []
    section = start = offset = 0
    end = len(text.rstrip())
    for line, visible in control_lines(text):
        here = offset
        offset += len(line)
        if not visible:
            continue
        stripped = line.strip()
        marker = _STATUS.match(stripped)
        if not marker:
            continue
        fields = status_fields(marker.group())
        signal = parse_seat_signal(marker.group(), handle=source, enabled_handles=enabled, mode="chat")
        section += 1
        block = text[start:here]
        body = "\n".join(s for s in block.splitlines() if not s.startswith("CONCILE_WORK ")).strip()
        start = here + line.index(marker.group()) + marker.end()
        if not fields.get("to") or not signal["explicit"] or signal["status"] not in ("continue", "handoff", "discuss"):
            continue
        reason = fields.get("reason", "")
        summary = redact_text((reason + "\n" + body).strip())
        # The marker routes the first structured request per addressee. All further
        # requests remain independent, including requests sent to the same seat.
        reports = reports_from(block + marker.group())
        for target in signal["to"]:
            if target == source:
                continue
            index = next((i for i, r in enumerate(reports) if _addresses(r, target)), None)
            report = reports[index] if index is not None else {}
            description = redact_text(report["summary"]) if report else summary
            reference = redact_text(report.get("reference", ""))
            if not description:
                continue
            # Stable over trimming of the stream, distinct across repeated identical
            # sections. Changed text or reference invalidates prior human approval.
            key = _digest(run_id, source, target, section, marker.group(), description, reference)
            found.append(dict(draft_id=key, run_id=run_id, source=source, target=target, signal=signal["status"],
                              summary=description, final=start == end, reference=reference,
                              report_index=index))
    return found


def drafts(runs: Sequence[Mapping[str, Any]], enabled: Sequence[str],
           items: Sequence[Mapping[str, Any]]) -> List[Dict[str, Any]]:
    known = {item["origin"] for item in items}
    result = []
    for run in runs:
        if run.get("status") != "running" or run.get("cancel_requested"):
            continue
        for source, seat in run.get("seat_states", {}).items():
            if (seat.get("auto_mode") == "group" or source not in enabled or source in run.get("cancel_seats", ())
                    or seat.get("status") != "streaming"):
                continue
            text = seat.get("partial_text") or ""
            if re.search(r"(?m)^\.\.\. \[truncated [0-9]+ chars\] \.\.\.$", text):
                # The middle may contain the opening fence or part of the recipient's evidence.
                continue
            for item in directions(text, run["run_id"], source, enabled):
                if item["draft_id"] not in known:
                    result.append(item)
    return result


def final_marker(text: str) -> str:
    """Only a standalone terminal line outside code can authorize a new report or live forwarding."""
    last = ""
    for line, visible in control_lines(text.rstrip()):
        last = line.strip() if visible else ""
    return last if _STATUS.fullmatch(last) else ""


def _addresses(report: Mapping[str, Any], target: str) -> bool:
    """Only a valid independent request may own the final routing marker."""
    name, summary, ref = report.get("to"), report.get("summary"), report.get("reference", "")
    return ("item_id" not in report and report.get("kind") == "request" and report.get("after") is None
            and isinstance(name, str) and name.lstrip("@") == target
            and isinstance(summary, str) and bool(summary.strip())
            and isinstance(ref, str) and "\x00" not in summary + ref
            and not re.search(r"[\ud800-\udfff]", summary + ref))


def reports_from(text: str) -> List[Dict[str, Any]]:
    lines = text.rstrip().splitlines()
    reports = []
    for line in reversed(lines[:-1]):
        if not line.strip():
            continue
        if not line.startswith("CONCILE_WORK "):
            break
        try:
            row = json.loads(line[len("CONCILE_WORK "):])
        except (ValueError, RecursionError):
            row = None
        reports.append(row if isinstance(row, dict) else {})
    return reports[::-1]
