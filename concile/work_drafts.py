"""Evidence that an earlier draft travelled with a completed, addressed final message.

A receipt concerns the original message, never the independent completion of a draft.
Reconstruct both marker identities so no similarity heuristic or human-created request
can suppress a different handoff. A fresh request remains available for new work.
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any

from concile.work_markers import directions


def _pairs(conn: sqlite3.Connection, rid: str, drafts: dict) -> dict:
    # Resolve the final direction even when its row is off the current page.
    slots = ",".join("?" for _ in drafts)
    rows = conn.execute(
        f"""SELECT w.item_id, w.revision, w.target, w.source, w.origin, w.origin_seq, e.content, e.metadata_json
            FROM work_items w JOIN events e ON e.seq=w.origin_seq AND e.room_id=w.room_id
            WHERE w.room_id=? AND w.origin_seq IN ({slots}) AND e.author_seat=w.source
              AND e.kind IN ('proposal','critique') AND w.state='completed' AND w.kind='request'
              AND w.delivery_only=1""",
        (rid, *drafts),
    )
    pairs = {}
    for row in rows:
        target, source, seq = row["target"], row["source"], row["origin_seq"]
        meta = json.loads(row["metadata_json"])
        run = meta.get("run_id")
        if not run or meta.get("incomplete"):
            continue
        routed = directions(row["content"], run, source, [source, target])
        if not any(d["final"] and d["draft_id"] == row["origin"] and d["report_index"] is None for d in routed):
            continue
        early = {d["draft_id"] for d in routed if not d["final"]}
        held = [w for w in drafts[seq] if w["source"] == source and w["target"] == target and w["origin"] in early]
        if held:
            pairs[row["item_id"]] = (seq, target, row["revision"], held)
    return pairs


def annotate_drafts(conn: sqlite3.Connection, rid: str, items: list[dict[str, Any]]) -> None:
    """Read and write guards share this projection, including older schema-10 rooms."""
    drafts: dict[int, list] = {}
    for w in items:
        if w["state"] == "draft" and w["origin_seq"] and w["origin"].startswith("work_"):
            drafts.setdefault(w["origin_seq"], []).append(w)
    if not drafts:
        return
    pairs = {}
    origins = list(drafts)
    for start in range(0, len(origins), 900):  # SQLite 3.31 and earlier allow 999 parameters.
        pairs.update(_pairs(conn, rid, {seq: drafts[seq] for seq in origins[start:start + 900]}))
    if not pairs:
        return
    # One chronological scan for all visible draft origins. A partial range, water mark,
    # attempted steer or receipt of another request is never proof of delivery.
    rows = conn.execute(
        """SELECT seq, author_seat, metadata_json FROM events WHERE room_id=? AND seq>?
           AND kind IN ('proposal','critique') AND instr(metadata_json, '"work_projection"')>0
           ORDER BY seq""", (rid, min(drafts)),
    )
    for receipt, seat, raw in rows:
        meta = json.loads(raw)
        if any(meta.get(k) for k in ("incomplete", "btw_fork", "btw_sidecar", "work_check_id", "slash", "workflow_id")):
            continue
        projection, delivered = meta.get("work_projection"), meta.get("delivered_seqs")
        if not isinstance(projection, dict) or not isinstance(delivered, list):
            continue
        full = {n for n in delivered if type(n) is int}
        for iid in pairs.keys() & projection.keys():
            seq, target, rev, held = pairs[iid]
            v = projection[iid]
            if seat != target or receipt <= seq or seq not in full or type(v) is not int or not 0 < v < rev:
                continue
            for item in held:
                item["draft_seen_seq"] = receipt
                item["allowed_next"] = [s for s in item["allowed_next"] if s != "pending"]
            del pairs[iid]
        if not pairs:
            break
