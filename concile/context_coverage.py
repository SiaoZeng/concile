"""Seat-local coverage of redacted event text.

Only whole events enter the contiguous or sparse sequence receipts. A partial receipt records the
complement (missing half-open Python character intervals), never a second copy of the prompt.
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from typing import Any, Dict, List, Mapping, Optional, Sequence, Set, Tuple

from concile.redaction import redact_text


def remap_receipts(metadata: Dict[str, Any], seqs: Mapping[int, int]) -> Dict[str, Any]:
    """Map only exact sources when copying history. Never rebind a missing source to a neighbor."""
    mapped: Dict[str, Any] = {}
    for key in ("delivered_seqs", "projected_seqs", "delivered_ack_seqs"):
        if isinstance(metadata.get(key), list):
            mapped[key] = [seqs[s] for s in metadata[key] if type(s) is int and s in seqs]
    for key in ("delivered_ranges", "projected_ranges", "projected_sources"):
        if isinstance(metadata.get(key), list):
            mapped[key] = [
                {**entry, "seq": seqs[entry["seq"]]} for entry in metadata[key]
                if isinstance(entry, dict) and type(entry.get("seq")) is int and entry["seq"] in seqs
            ]
    return mapped


def _subtract(missing: List[List[int]], ranges: Sequence[Sequence[int]], chars: int) -> List[List[int]]:
    for start, end in ranges:
        if not (0 <= start < end <= chars):
            raise ValueError("Invalid context receipt range")
        remaining = []
        for lo, hi in missing:
            if hi <= start or lo >= end:
                remaining.append([lo, hi])
                continue
            if lo < start:
                remaining.append([lo, start])
            if end < hi:
                remaining.append([end, hi])
        missing = remaining
    return missing


def merge_receipts(conn: sqlite3.Connection, room_id: str, gaps: Sequence[Dict[str, Any]],
                   projected_ranges: Sequence[Dict[str, Any]], complete: Set[int], watermark: int
                   ) -> List[Dict[str, Any]]:
    """Merge only the submitted intervals. Duplicate ACKs cannot reopen or rearm a gap."""
    outstanding = {g["seq"]: g for g in gaps if g["seq"] > watermark and g["seq"] not in complete}
    for receipt in projected_ranges:
        seq, chars = int(receipt["seq"]), int(receipt["chars"])
        if seq <= watermark or seq in complete:
            continue
        row = conn.execute("SELECT content FROM events WHERE room_id=? AND seq=?", (room_id, seq)).fetchone()
        if row is None or len(redact_text(row[0])) != chars:
            # A rewind or a redaction change invalidated these coordinates. Leave the event pending.
            outstanding.pop(seq, None)
            continue
        gap = outstanding.get(seq)
        previous = gap["missing"] if gap and gap["chars"] == chars else [[0, chars]]
        missing = _subtract(previous, receipt["ranges"], chars)
        if not missing:
            complete.add(seq)
            outstanding.pop(seq, None)
        elif missing != previous:
            outstanding[seq] = {
                "seq": seq, "chars": chars, "missing": missing, "revision": uuid.uuid4().hex,
                "requested": bool(gap and gap["requested"]), "deferred": bool(receipt.get("deferred")),
            }
    return [outstanding[seq] for seq in sorted(outstanding)]


def rewind_coverage(conn: sqlite3.Connection, room_id: str, target_seq: int, now: float) -> None:
    """Retain receipts for surviving events, invalidate old requests and visible revisions."""
    sessions = conn.execute(
        "SELECT seat_handle, delivered_seqs_json, context_gaps_json FROM seat_sessions WHERE room_id=?",
        (room_id,),
    ).fetchall()
    for seat, delivered_json, gaps_json in sessions:
        delivered = [s for s in json.loads(delivered_json) if s <= target_seq]
        gaps = [
            {**gap, "requested": False, "revision": uuid.uuid4().hex}
            for gap in json.loads(gaps_json) if gap["seq"] <= target_seq
        ]
        conn.execute(
            "UPDATE seat_sessions SET last_projected_seq=MIN(last_projected_seq, ?), "
            "delivered_seqs_json=?, context_gaps_json=?, updated_at=? WHERE room_id=? AND seat_handle=?",
            (target_seq, json.dumps(delivered), json.dumps(gaps), now, room_id, seat),
        )


def reserve_gap(conn: sqlite3.Connection, room_id: str, seat: str, seq: int, revision: str) -> bool:
    """Validate the exact session-local version seen in the UI and reserve its outstanding intervals."""
    row = conn.execute(
        "SELECT external_thread_id, context_gaps_json, active_seats_json FROM seat_sessions "
        "JOIN rooms USING (room_id) WHERE room_id=? AND seat_handle=?",
        (room_id, seat),
    ).fetchone()
    if not row or not row[0] or seat not in json.loads(row[2]):
        return False
    gaps = json.loads(row[1])
    gap = next((g for g in gaps if g["seq"] == seq and g["revision"] == revision), None)
    if not gap or gap["requested"]:
        return False
    gap["requested"] = True
    conn.execute("UPDATE seat_sessions SET context_gaps_json=? WHERE room_id=? AND seat_handle=?",
                 (json.dumps(gaps), room_id, seat))
    return True


def _excerpt(text: str, start: int, end: int, cap: int, seq: int) -> Tuple[str, List[List[int]]]:
    """Take both ends of one still missing interval, accounting for labels as well as body text."""
    label = f"[#{seq} {start}:{end}]\n" if start or end < len(text) else ""
    if len(label) + end - start <= cap:
        return label + text[start:end], [[start, end]]
    marker = f"\n[truncated #{seq}]\n"
    available = cap - len(label) - len(marker)
    if available < 2:
        return "", []
    left, right = start + (available + 1) // 2, end - available // 2
    return label + text[start:left] + marker + text[right:end], [[start, left], [right, end]]


def event_excerpt(text: str, seq: int, cap: int, gap: Optional[Dict[str, Any]],
                  deferred: bool) -> Tuple[str, Optional[Dict[str, Any]]]:
    """Return the prompt body and an interval receipt when this is not a complete source."""
    if not gap and len(text) <= cap:
        return text, None
    missing = gap["missing"] if gap and gap["chars"] == len(text) else [[0, len(text)]]
    parts, ranges = [], []
    for start, end in missing:
        body, covered = _excerpt(text, start, end, cap, seq)
        if not body:
            break
        parts.append(body)
        ranges.extend(covered)
        cap -= len(body) + 1
    receipt = {"seq": seq, "chars": len(text), "ranges": ranges}
    if deferred:
        receipt["deferred"] = True
    return "\n".join(parts), receipt
