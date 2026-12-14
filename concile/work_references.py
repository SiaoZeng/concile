"""Read-only hints about two records, never proof of a shared external attempt."""

from __future__ import annotations

import re
import sqlite3
from typing import Any, Dict, List, Optional, Tuple

# Preserve path case, extensions, query strings, input versions and attempt suffixes.
# A process annotation is optional evidence, never a primary key.
_LOCATION = re.compile(r"([A-Za-z0-9_][A-Za-z0-9_.-]*):(?:pid-([1-9][0-9]*):)?(/(?!/).+)")
_SCOPED = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*:(?!pid[-:= ]*[0-9]+$)\S+", re.I)
_UUID = re.compile(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")


def _key(ref: str) -> Optional[Tuple[str, str, str]]:
    if not ref or "<redacted" in ref.casefold() or not ref.isprintable():
        return None
    location = _LOCATION.fullmatch(ref)
    if location:
        host, pid, path = location.groups()
        return host.lower(), path, pid or ""
    if ref.lower().startswith("pid:"):
        return None
    if _SCOPED.fullmatch(ref) or _UUID.fullmatch(ref):
        return "", ref, ""
    return None


def annotate_matches(conn: sqlite3.Connection, rid: str, items: List[Dict[str, Any]]) -> None:
    """One room scan for the visible open jobs. Never build all pairs or return hidden row content."""
    keys = {w["item_id"]: k for w in items if w["kind"] == "job" and w["allowed_next"]
            if (k := _key(w["reference"])) is not None}
    if not keys:
        return
    groups: Dict[tuple, Dict[str, List[str]]] = {k[:2]: {} for k in keys.values()}
    for iid, ref in conn.execute(
        """SELECT item_id, reference FROM work_items WHERE room_id=? AND kind='job'
           AND state NOT IN ('failed','completed','cancelled') ORDER BY created_at DESC, rowid DESC""", (rid,)
    ):
        key = _key(ref)
        if key and key[:2] in groups:
            pair = groups[key[:2]].setdefault(key[2], [])
            if len(pair) < 2:
                pair.append(iid)
    for item in items:
        iid = item["item_id"]
        if iid not in keys:
            continue
        host, path, pid = keys[iid]
        group = groups[host, path]
        exact = group[pid]
        other = next((i for i in exact if i != iid), None)
        # A bare location cannot bridge two different known processes.
        if other is None and "" in group and len(group) == 2:
            other = next(ids[0] for p, ids in group.items() if p != pid)
        if other:
            item.update(match_id=other, match_reason="location" if host else "reference")
