"""Pure work policy shared by human controls, seat projections and transactional writes."""

from __future__ import annotations

from typing import Any, Mapping

WORK_KINDS = frozenset({"request", "job", "decision"})
TERMINAL_WORK_STATES = frozenset({"completed", "cancelled", "failed"})
WORK_STATES = TERMINAL_WORK_STATES | {"draft", "pending", "forwarded", "acknowledged", "running", "waiting", "review", "blocked"}
RESERVED = frozenset({"running", "waiting"})

# Public transitions are returned with each item. Forwarding has its own private admission.
_REQUEST = {
    "draft": {"pending"},
    "pending": {"acknowledged", "running", "review", "completed", "blocked"},
    "forwarded": {"acknowledged", "running", "review", "completed", "blocked"},
    "acknowledged": {"running", "review", "completed", "blocked"},
    "running": {"waiting", "review", "completed", "blocked"},
    "waiting": {"running", "review", "completed", "blocked"},
    "review": {"running", "completed", "blocked"},
    "blocked": {"pending", "running"},
}
_JOB = {
    "pending": {"running", "waiting", "review", "blocked"},
    "running": {"waiting", "review", "blocked"},
    "waiting": {"running", "review", "blocked"},
    "review": {"running", "completed", "blocked"},
    "blocked": {"pending", "running"},
}
_NEXT = {"request": _REQUEST, "job": _JOB, "decision": {"pending": {"completed"}}}


def human_actions(kind: str, state: str, *, ready: bool, broken: bool, available: bool, pending_check: bool) -> list[str]:
    """Return only actions admissible in this snapshot, before validating the supplied evidence."""
    if state not in _NEXT.get(kind, {}):
        return []
    if broken:
        return ["cancelled", "failed"]
    targets = _NEXT[kind][state] | {"cancelled", "failed"}
    if kind == "job" and state in RESERVED and not pending_check:
        targets.add(state)
    if not ready:
        targets &= {"pending", "blocked", "cancelled", "failed"}
    if not available:
        targets -= RESERVED
    return sorted(targets)


def agent_actions(item: Mapping[str, Any], seat: str) -> list[str]:
    """Project a ledger item for a particular active seat. Never accept this list from a client."""
    kind, state = item["kind"], item["state"]
    if (not seat or seat == "user" or seat != item["target"] or kind not in ("job", "request")
            or state == "draft" or state not in _NEXT[kind]
            or (item.get("depends_on") and item.get("dependency_state") != "completed")):
        return []
    targets = set(item["allowed_next"]) & {"acknowledged", "running", "waiting", "review", "blocked", "completed"}
    if kind == "job":
        # A seat may submit new technical evidence wherever the user could accept a review.
        if state == "review" and "completed" in targets:
            targets.add("review")
        targets.discard("completed")
    return sorted(targets)
