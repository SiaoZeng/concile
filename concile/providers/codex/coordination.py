"""Read-only interpretation of Codex thread snapshots for turn admission."""

from __future__ import annotations

import time
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from concile.codex_recovery import read_codex_turn_pages, validate_turn_history


FailedHistory = Tuple[Tuple[str, str], ...]


def system_error(thread: Any) -> bool:
    status = thread.get("status") if isinstance(thread, dict) else None
    return isinstance(status, dict) and status.get("type") == "systemError"


def failed_history(thread: Any, thread_id: str) -> FailedHistory:
    """Evidence for a new chat input only. A sticky error is never a general idle signal."""
    if (not system_error(thread) or thread.get("id") != thread_id
            or thread["status"] != {"type": "systemError"}
            or thread.get("historyMode", "legacy") not in ("legacy", "paginated")):
        return ()
    try:
        turns = validate_turn_history(thread.get("turns"))
    except ValueError:
        return ()
    if not turns or turns[-1]["status"] != "failed" or any(
            tr["status"] not in ("completed", "interrupted", "failed") for tr in turns):
        return ()
    return tuple((tr["id"], tr["status"]) for tr in turns)


def has_item(turn: Dict[str, Any], kind: str) -> bool:
    items = turn.get("items")
    return (turn.get("itemsView", "full") == "full" and isinstance(items, list)
            and any(isinstance(it, dict) and it.get("type") == kind for it in items))


def find_turn(thread: Dict[str, Any], turn_id: str) -> Optional[Dict[str, Any]]:
    turns = thread.get("turns")
    if not turn_id or not isinstance(turns, list):
        return None
    matches = [tr for tr in turns if isinstance(tr, dict) and tr.get("id") == turn_id]
    return matches[0] if len(matches) == 1 else None


def occupancy(thread: Any, thread_id: str) -> str:
    """Return idle, active or unknown. Never equate a stale/absent turn list with an idle thread."""
    if not isinstance(thread, dict) or thread.get("id") != thread_id:
        return "unknown"
    status = thread.get("status")
    kind = status.get("type") if isinstance(status, dict) else None
    turns = thread.get("turns")
    if kind == "active" and isinstance(turns, list):
        return "active"
    if kind != "idle" or not isinstance(turns, list):
        return "unknown"
    if any(not isinstance(turn, dict) or turn.get("status") not in ("completed", "failed", "interrupted")
           for turn in turns):
        return "unknown"
    return "idle"


def working_turn(thread: Dict[str, Any]) -> str:
    """Identify a single running model turn. Empty turns and compactions cannot accept steering."""
    turns = thread.get("turns")
    if not isinstance(turns, list):
        return ""
    active = [tr for tr in turns if isinstance(tr, dict) and tr.get("status") == "inProgress"]
    if len(active) != 1 or active[0] is not turns[-1]:
        return ""
    tr = active[0]
    if (not isinstance(tr.get("id"), str) or has_item(tr, "contextCompaction")
            or not any(has_item(tr, k) for k in ("agentMessage", "reasoning", "commandExecution", "fileChange"))):
        return ""
    return tr["id"]


def _checked_page(page: Any, thread_id: str, turn_id: Optional[str] = None) -> Dict[str, Any]:
    # A missing continuation field is not an explicit end-of-history receipt.
    if (not isinstance(page, dict) or page.get("threadId", thread_id) != thread_id
            or page.get("turnId", turn_id) != turn_id or not isinstance(page.get("data"), list)
            or "nextCursor" not in page or "turns" in page):
        raise ValueError("Incomplete or unrelated Codex history page")
    return page


def _item_pages(request: Callable[..., Dict[str, Any]], thread_id: str, turn_id: str,
                deadline: float) -> List[Dict[str, Any]]:
    # Only item identities and types are needed for admission and compaction receipts.
    params: Dict[str, Any] = {"threadId": thread_id, "turnId": turn_id, "limit": 128}
    seen, cursors = set(), set()
    items = []
    for _ in range(32):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        result = request("thread/items/list", params.copy(), timeout=min(15.0, remaining))
        page = _checked_page(result, thread_id, turn_id)
        if time.monotonic() > deadline or len(items) + len(page["data"]) > 4096:
            break
        for entry in page["data"]:
            item = entry.get("item") if isinstance(entry, dict) and entry.get("turnId") == turn_id else None
            ident = item.get("id") if isinstance(item, dict) else None
            if (not isinstance(ident, str) or not ident.strip() or ident in seen
                    or not isinstance(item.get("type"), str) or not item["type"]):
                raise ValueError("Invalid or duplicate Codex turn item")
            seen.add(ident)
            items.append({"id": ident, "type": item["type"]})
        cursor = page["nextCursor"]
        if cursor is None:
            return items
        if not page["data"] or not isinstance(cursor, str) or not cursor.strip() or cursor in cursors:
            raise ValueError("Non-advancing Codex item cursor")
        cursors.add(cursor)
        params["cursor"] = cursor
    raise ValueError("Codex items exceed the bounded recovery window")


def paginated_snapshot(request: Callable[..., Dict[str, Any]], thread: Dict[str, Any], thread_id: str,
                       *, receipt: str = "", previous: Optional[Set[str]] = None) -> Dict[str, Any]:
    """Rebuild chronological turns and load evidence only for a working turn or a compact receipt."""
    if thread.get("id") != thread_id or thread.get("historyMode") != "paginated":
        raise ValueError("Missing Codex paginated thread identity")
    deadline = time.monotonic() + 30.0

    def turns(tid: str, cursor: Optional[str] = None) -> Dict[str, Any]:
        params: Dict[str, Any] = {"threadId": tid, "limit": 128, "itemsView": "notLoaded", "sortDirection": "desc"}
        if cursor is not None:
            params["cursor"] = cursor
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ValueError("Expired Codex history read")
        return _checked_page(request("thread/turns/list", params, timeout=min(15.0, remaining)), tid)

    history = read_codex_turn_pages(turns, thread_id)
    if previous is not None and not receipt:
        new = [tr["id"] for tr in history if tr["id"] not in previous]
        receipt = new[0] if len(new) == 1 else ""
    for turn in history:
        if turn["status"] == "inProgress" or turn["id"] == receipt:
            turn["items"] = _item_pages(request, thread_id, turn["id"], deadline)
            turn["itemsView"] = "full"
    return {**thread, "turns": history}
