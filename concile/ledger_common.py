"""Shared status sets, exception types, and key helpers for ExecutionLedger."""

from __future__ import annotations

import hashlib
import json
from typing import Any, Dict, Optional, Tuple

from concile.redaction import normalize_seat_handle, validate_id, validate_lease_key

VALID_GOAL_STATUSES = frozenset({
    "created",
    "active",
    "pause_requested",
    "clear_requested",
    "paused",
    "waiting_approval",
    "waiting_input",
    "blocked",
    "interrupted",
    "usage_limited",
    "budget_limited",
    "needs_reconcile",
    "verifying",
    "completed",
    "cancelled",
    "failed",
})

TERMINAL_GOAL_STATUSES = frozenset({"completed", "cancelled", "failed"})

OPEN_GOAL_STATUSES = frozenset({
    "created",
    "active",
    "pause_requested",
    "clear_requested",
    "paused",
    "waiting_approval",
    "waiting_input",
    "blocked",
    "interrupted",
    "usage_limited",
    "budget_limited",
    "needs_reconcile",
    "verifying",
})

# These states can still own provider work or require observation before shutdown.
DRAIN_BLOCKING_GOAL_STATUSES = OPEN_GOAL_STATUSES - {"paused", "blocked", "usage_limited", "budget_limited"}

VALID_ATTEMPT_STATUSES = frozenset({
    "reserved",
    "running",
    "completed",
    "failed",
    "interrupted",
    "cancelled",
    "outcome_unknown",
})

VALID_DEDUP_STATUSES = frozenset({
    "reserved",
    "in_flight",
    "completed",
    "failed",
    "outcome_unknown",
})

VALID_INTERACTION_KINDS = frozenset({
    "approval",
    "user_input",
    "rewind_confirm",
    "reconcile_confirm",
    "handover_confirm",
})

VALID_INTERACTION_STATUSES = frozenset({"pending", "resolved", "expired", "cancelled"})

Fence = Tuple[str, str, int]  # (lease_key, owner_id, generation)


class LeaseError(RuntimeError):
    """Base error for fencing-lease ownership, conflict, expiry, or stale-generation violations."""


class LeaseConflictError(LeaseError):
    """Raised when an active, unexpired lease is held by another owner."""


class LeaseExpiredNeedsRecoveryError(LeaseError):
    """Raised when an expired lease exists and must go through recovery before new dispatch."""


class StaleLeaseOwnerError(LeaseError):
    """Raised when a stale owner/generation tries to heartbeat or perform a fenced DB write."""


class DedupConflictError(ValueError):
    """Raised when a client_request_id is reused with a different action or payload."""


class DedupScopeError(PermissionError):
    """Raised when a client_request_id is accessed or reserved across room boundaries."""


class InteractionExpiredError(RuntimeError):
    """Raised when attempting to resolve an expired pending interaction (fail-closed)."""


class StaleInteractionError(ValueError):
    """Raised when a recovery/approval decision does not match current revision/attempt/evidence."""


def seat_lease_key(room_id: str, seat_handle: str) -> str:
    rid = validate_id(room_id, "room_id")
    if not rid:
        raise ValueError("`room_id` is required.")
    handle = normalize_seat_handle(seat_handle)
    return validate_lease_key(f"seat:{rid}:{handle}")


def session_lease_key(provider: str, profile_or_instance: str, external_thread_id: str) -> str:
    prov = str(provider or "").strip().lower()
    if not prov:
        raise ValueError("`provider` is required.")
    prof = str(profile_or_instance or "default").strip().lower() or "default"
    tid = str(external_thread_id or "").strip()
    if not tid:
        raise ValueError("`external_thread_id` is required.")
    return validate_lease_key(f"session:{prov}:{prof}:{tid}")


# This scope cannot be the ID of an actual room.
GLOBAL_REQUEST_SCOPE = "@app"


def _request_scope(value: str) -> Optional[str]:
    return GLOBAL_REQUEST_SCOPE if value == GLOBAL_REQUEST_SCOPE else validate_id(value, "scope_room_id")


def compute_payload_sha256(payload: Any) -> str:
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def goal_objective_matches(goal: Dict[str, Any], objective: Any) -> bool:
    if not isinstance(objective, str):
        return False
    digest = goal.get("objective_sha256")
    if digest:
        return hashlib.sha256(objective.encode("utf-8")).hexdigest() == digest
    return objective == goal["objective"]


def _safe_json_loads(raw: Any, default: Any) -> Any:
    try:
        parsed = json.loads(raw) if isinstance(raw, str) and raw else default
        return parsed if isinstance(parsed, type(default)) else default
    except (TypeError, ValueError):
        return default

