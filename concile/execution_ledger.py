"""Durable execution ledger for Concile: goals, attempts, fenced leases, dedup, and interactions."""

from __future__ import annotations

from collections import OrderedDict
import threading
from typing import Any, Dict

from concile.event_log import EventLog
from concile.ledger_common import (  # noqa: F401 (re-exported)
    VALID_GOAL_STATUSES,
    TERMINAL_GOAL_STATUSES,
    OPEN_GOAL_STATUSES,
    DRAIN_BLOCKING_GOAL_STATUSES,
    VALID_ATTEMPT_STATUSES,
    VALID_DEDUP_STATUSES,
    VALID_INTERACTION_KINDS,
    VALID_INTERACTION_STATUSES,
    Fence,
    LeaseError,
    LeaseConflictError,
    LeaseExpiredNeedsRecoveryError,
    StaleLeaseOwnerError,
    DedupConflictError,
    DedupScopeError,
    InteractionExpiredError,
    StaleInteractionError,
    seat_lease_key,
    session_lease_key,
    GLOBAL_REQUEST_SCOPE,
    _request_scope,
    compute_payload_sha256,
    goal_objective_matches,
    _safe_json_loads,
)
from concile.ledger_goals import LedgerGoalMixin
from concile.ledger_interactions import LedgerInteractionMixin
from concile.ledger_leases import LedgerLeaseMixin


class ExecutionLedger(LedgerLeaseMixin, LedgerGoalMixin, LedgerInteractionMixin):
    """Transactional execution ledger backed by Concile's canonical SQLite WAL DB."""

    def __init__(self, event_log: EventLog) -> None:
        self.log = event_log
        self._dedup_cache_lock = threading.Lock()
        self._dedup_cache: "OrderedDict[str, Dict[str, Any]]" = OrderedDict()
        self._dedup_cache_dv = -1
