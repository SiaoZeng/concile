"""Validate the Codex turn history used as crash-recovery evidence."""

import time


ACTIVE_TURN_STATES = frozenset({"inprogress", "in_progress", "running", "active"})
TERMINAL_TURN_STATES = frozenset({"completed", "failed", "interrupted", "cancelled", "canceled"})


def validate_turn_history(turns):
    """Require identifiable turns and a single, chronologically last active turn."""
    if not isinstance(turns, list) or len(turns) > 4096:
        raise ValueError("Invalid Codex turn history.")
    ids = set()
    for index, turn in enumerate(turns):
        if not isinstance(turn, dict):
            raise ValueError("Invalid Codex turn record.")
        tid = turn.get("id")
        status = str(turn.get("status") or "").lower()
        if not isinstance(tid, str) or not tid.strip() or tid in ids:
            raise ValueError("Missing or duplicate Codex turn identity.")
        if status not in ACTIVE_TURN_STATES | TERMINAL_TURN_STATES:
            raise ValueError("Unrecognized Codex turn status.")
        if status in ACTIVE_TURN_STATES and index != len(turns) - 1:
            raise ValueError("Conflicting active Codex turns.")
        ids.add(tid)
    return turns


def read_codex_turn_pages(list_turns, thread_id):
    """Read v2 pages (newest first) or the unpaginated legacy chronological list."""
    if not callable(list_turns):
        raise ValueError("Codex turn listing is unavailable.")
    turns, cursors = [], set()
    cursor = None
    deadline = time.monotonic() + 30
    for _ in range(32):
        if time.monotonic() > deadline:
            break
        result = list_turns(thread_id) if cursor is None else list_turns(thread_id, cursor=cursor)
        if time.monotonic() > deadline:
            break
        if not isinstance(result, dict) or result.get("threadId", thread_id) != thread_id:
            raise ValueError("Invalid Codex turn-list response.")
        if "turns" in result:
            if cursor is not None or "data" in result or result.get("nextCursor") is not None:
                raise ValueError("Ambiguous Codex turn-list format.")
            return validate_turn_history(result["turns"])
        page = result.get("data")
        if not isinstance(page, list) or len(turns) + len(page) > 4096:
            raise ValueError("Incomplete Codex turn page.")
        turns.extend(page)
        cursor = result.get("nextCursor")
        if cursor is None:
            return validate_turn_history(list(reversed(turns)))
        if not page or not isinstance(cursor, str) or not cursor or cursor in cursors:
            raise ValueError("Non-advancing Codex turn cursor.")
        cursors.add(cursor)
    raise ValueError("Codex turn history exceeds the bounded recovery window.")


def goal_turn_lineage(turns, anchor_id):
    """Return the journaled turn and its directly evidenced native continuation."""
    anchor = next((i for i, turn in enumerate(turns) if turn["id"] == anchor_id), None)
    if anchor is None:
        return []
    chain = turns[anchor:]
    if any(t.get("rootTurnId") != anchor_id for t in chain[1:]):
        return []
    if any(str(t["status"]).lower() != "completed" for t in chain[:-1]):
        return []
    return chain


def active_goal_turn(turns, anchor_id):
    chain = goal_turn_lineage(turns, anchor_id)
    if not chain:
        return ""
    return chain[-1]["id"] if str(chain[-1]["status"]).lower() in ACTIVE_TURN_STATES else ""
