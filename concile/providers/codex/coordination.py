"""Read-only interpretation of Codex thread snapshots for turn admission."""

from __future__ import annotations

from typing import Any, Dict, Optional


def has_item(turn: Dict[str, Any], kind: str) -> bool:
    items = turn.get("items")
    return isinstance(items, list) and any(isinstance(it, dict) and it.get("type") == kind for it in items)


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
