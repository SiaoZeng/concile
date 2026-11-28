"""Unit tests for the durable SQLite WAL ExecutionLedger (Slice B.1: P0-B1..B3, D1, D2)."""

from __future__ import annotations

import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from concile.event_log import EventLog  # noqa: E402
from concile.execution_ledger import (  # noqa: E402
    DedupConflictError,
    DedupScopeError,
    ExecutionLedger,
    InteractionExpiredError,
    LeaseConflictError,
    LeaseExpiredNeedsRecoveryError,
    StaleInteractionError,
    StaleLeaseOwnerError,
)


def test_goal_and_attempt_lifecycle_and_fenced_owner_writes(tmp_path):
    log = EventLog(db_path=tmp_path / "concile.db")
    ledger = ExecutionLedger(log)
    try:
        room = log.ensure_room(title="Ledger Room", workspace_path=str(tmp_path))
        rid = room["room_id"]

        goal = ledger.create_goal(
            room_id=rid,
            seat_handle="codex",
            provider="codex",
            objective="Ship resilient recovery",
            budget_tokens=100_000,
            budget_usd=3.0,
            budget_seconds=1800,
        )
        assert goal["status"] == "created"
        assert goal["revision"] == 1
        assert goal["budget_tokens"] == 100_000

        # Acquire pre-bind seat lease (owner A, generation 1)
        lease1 = ledger.acquire_seat_lease(
            room_id=rid,
            seat_handle="codex",
            owner_id="worker_A",
            owner_pid=1001,
            ttl_seconds=0.2,
            run_id="run_1",
        )
        assert lease1["generation"] == 1
        assert lease1["lease_key"] == f"seat:{rid}:codex"

        # Another live owner MUST be rejected while lease1 is fresh
        with pytest.raises(LeaseConflictError):
            ledger.acquire_seat_lease(
                room_id=rid,
                seat_handle="codex",
                owner_id="worker_B",
                owner_pid=1002,
                ttl_seconds=10.0,
            )

        # Create attempt & transition goal using valid fence
        att = ledger.create_attempt(
            goal_id=goal["goal_id"],
            run_id="run_1",
            seat_handle="codex",
            fence=(lease1["lease_key"], "worker_A", lease1["generation"]),
        )
        assert att["status"] == "reserved"
        active_goal = ledger.transition_goal(
            goal["goal_id"],
            status="active",
            external_thread_id="thr_shared_1",
            fence=(lease1["lease_key"], "worker_A", lease1["generation"]),
        )
        assert active_goal["status"] == "active"
        assert active_goal["revision"] == 2
        assert active_goal["external_thread_id"] == "thr_shared_1"

        # Wait for lease1 to expire: blind normal dispatch MUST fail with LeaseExpiredNeedsRecoveryError!
        time.sleep(0.25)
        with pytest.raises(LeaseExpiredNeedsRecoveryError):
            ledger.acquire_seat_lease(
                room_id=rid,
                seat_handle="codex",
                owner_id="worker_B",
                owner_pid=1002,
                ttl_seconds=10.0,
            )

        # Recovery path explicitly reclaims expired lease -> generation increments to 2
        lease2 = ledger.acquire_seat_lease(
            room_id=rid,
            seat_handle="codex",
            owner_id="worker_B",
            owner_pid=1002,
            ttl_seconds=10.0,
            reclaim_expired=True,
        )
        assert lease2["generation"] == 2

        # Stale owner A (gen 1) can NO LONGER heartbeat, mutate goal, mutate attempt, or release lease!
        with pytest.raises(StaleLeaseOwnerError):
            ledger.heartbeat_lease(lease1["lease_key"], "worker_A", lease1["generation"])
        with pytest.raises(StaleLeaseOwnerError):
            ledger.transition_goal(
                goal["goal_id"],
                status="completed",
                fence=(lease1["lease_key"], "worker_A", lease1["generation"]),
            )
        with pytest.raises(StaleLeaseOwnerError):
            ledger.update_attempt(
                att["attempt_id"],
                status="completed",
                fence=(lease1["lease_key"], "worker_A", lease1["generation"]),
            )
        assert ledger.release_lease(lease1["lease_key"], "worker_A", lease1["generation"]) is False
        # Lease2 is still held by worker_B
        assert ledger.get_lease(lease2["lease_key"])["owner_id"] == "worker_B"
    finally:
        log.close()


def test_canonical_session_lease_blocks_cross_room_same_provider_session(tmp_path):
    log = EventLog(db_path=tmp_path / "concile.db")
    ledger = ExecutionLedger(log)
    try:
        r1 = log.create_room(title="Room 1", workspace_path=str(tmp_path))
        r2 = log.create_room(title="Room 2", workspace_path=str(tmp_path))

        sess_lease = ledger.bind_session_lease(
            room_id=r1["room_id"],
            seat_handle="codex",
            provider="codex",
            profile_or_instance="default",
            external_thread_id="thr_same_99",
            owner_id="worker_1",
            owner_pid=2001,
            ttl_seconds=30.0,
            run_id="run_r1",
        )
        assert sess_lease["lease_key"] == "session:codex:default:thr_same_99"

        # A second room referencing the EXACT same provider session MUST collide even with a different room/seat!
        with pytest.raises(LeaseConflictError):
            ledger.bind_session_lease(
                room_id=r2["room_id"],
                seat_handle="codex-2",
                provider="codex",
                profile_or_instance="default",
                external_thread_id="thr_same_99",
                owner_id="worker_2",
                owner_pid=2002,
                ttl_seconds=30.0,
                run_id="run_r2",
            )
    finally:
        log.close()


def test_request_dedup_atomic_pre_reservation_conflict_scope_and_unknown_retention(tmp_path):
    log = EventLog(db_path=tmp_path / "concile.db")
    ledger = ExecutionLedger(log)
    try:
        r1 = log.create_room(title="Dedup R1", workspace_path=str(tmp_path))
        r2 = log.create_room(title="Dedup R2", workspace_path=str(tmp_path))

        # 1. Atomic pre-reservation
        first = ledger.reserve_request(
            client_request_id="req_001",
            scope_room_id=r1["room_id"],
            action="send",
            payload={"prompt": "@codex /goal Fix bug"},
        )
        assert first["created"] is True
        assert first["record"]["status"] == "reserved"

        # 2. Identical ID + identical payload -> idempotent return (no duplicate execution!)
        replay = ledger.reserve_request(
            client_request_id="req_001",
            scope_room_id=r1["room_id"],
            action="send",
            payload={"prompt": "@codex /goal Fix bug"},
        )
        assert replay["created"] is False
        assert replay["record"]["payload_sha256"] == first["record"]["payload_sha256"]

        # 3. Same ID + diverging payload -> rejected with DedupConflictError!
        with pytest.raises(DedupConflictError):
            ledger.reserve_request(
                client_request_id="req_001",
                scope_room_id=r1["room_id"],
                action="send",
                payload={"prompt": "@codex /goal DIFFERENT OBJECTIVE"},
            )

        # 4. Same ID from another room -> rejected with DedupScopeError!
        with pytest.raises(DedupScopeError):
            ledger.reserve_request(
                client_request_id="req_001",
                scope_room_id=r2["room_id"],
                action="send",
                payload={"prompt": "@codex /goal Fix bug"},
            )
        with pytest.raises(DedupScopeError):
            ledger.get_request("req_001", scope_room_id=r2["room_id"])

        # 5. TTL cleanup deletes ONLY terminal completed/failed entries, NEVER reserved/in_flight/outcome_unknown!
        ledger.update_request("req_001", scope_room_id=r1["room_id"], status="outcome_unknown")
        ledger.reserve_request("req_002", scope_room_id=r1["room_id"], action="send", payload={"prompt": "done"})
        ledger.update_request("req_002", scope_room_id=r1["room_id"], status="completed", result={"run_id": "run_ok"})
        ledger.reserve_request("req_003", scope_room_id=r1["room_id"], action="send", payload={"prompt": "inflight"})
        ledger.update_request("req_003", scope_room_id=r1["room_id"], status="in_flight")

        # Age all timestamps into the past and run cleanup
        with log._write() as conn:
            conn.execute("UPDATE request_dedup SET updated_at = ?", (time.time() - 7200.0,))
        removed = ledger.cleanup_expired_dedup(max_age_seconds=3600.0)
        assert removed == 1
        assert ledger.get_request("req_002", scope_room_id=r1["room_id"]) is None
        assert ledger.get_request("req_001", scope_room_id=r1["room_id"])["status"] == "outcome_unknown"
        assert ledger.get_request("req_003", scope_room_id=r1["room_id"])["status"] == "in_flight"
    finally:
        log.close()


def test_pending_interactions_atomic_single_resolution_expiry_and_revision_binding(tmp_path):
    log = EventLog(db_path=tmp_path / "concile.db")
    ledger = ExecutionLedger(log)
    try:
        r1 = log.create_room(title="Inter R1", workspace_path=str(tmp_path))
        r2 = log.create_room(title="Inter R2", workspace_path=str(tmp_path))
        goal = ledger.create_goal(room_id=r1["room_id"], seat_handle="codex", provider="codex", objective="Test recovery")

        inter = ledger.create_interaction(
            room_id=r1["room_id"],
            goal_id=goal["goal_id"],
            seat_handle="codex",
            kind="reconcile_confirm",
            payload={"summary": "Unknown write outcome"},
            scope={"goal_revision": 1, "attempt_id": "att_1", "workspace_anchor_hash": "hash_abc"},
            ttl_seconds=60.0,
        )
        assert inter["status"] == "pending"

        # Wrong room rejected
        with pytest.raises(PermissionError):
            ledger.resolve_interaction(inter["interaction_id"], room_id=r2["room_id"], response={"decision": "discard_goal"})

        # Stale revision / anchor rejected
        with pytest.raises(StaleInteractionError):
            ledger.resolve_interaction(
                inter["interaction_id"],
                room_id=r1["room_id"],
                response={"decision": "resume_from_checkpoint"},
                expected_goal_revision=2,
            )
        with pytest.raises(StaleInteractionError):
            ledger.resolve_interaction(
                inter["interaction_id"],
                room_id=r1["room_id"],
                response={"decision": "resume_from_checkpoint"},
                expected_workspace_anchor_hash="hash_DRIFTED",
            )

        # Valid atomic resolution succeeds ONCE
        resolved = ledger.resolve_interaction(
            inter["interaction_id"],
            room_id=r1["room_id"],
            response={"decision": "resume_from_checkpoint"},
            expected_goal_revision=1,
            expected_attempt_id="att_1",
            expected_workspace_anchor_hash="hash_abc",
        )
        assert resolved["status"] == "resolved"
        assert resolved["response"]["decision"] == "resume_from_checkpoint"

        # Duplicate resolution MUST fail!
        with pytest.raises(ValueError, match="already|pending"):
            ledger.resolve_interaction(
                inter["interaction_id"],
                room_id=r1["room_id"],
                response={"decision": "discard_goal"},
            )

        # Expired interaction fails closed and transitions to expired
        exp_inter = ledger.create_interaction(
            room_id=r1["room_id"],
            goal_id=goal["goal_id"],
            seat_handle="codex",
            kind="reconcile_confirm",
            payload={"summary": "Expiring"},
            scope={"goal_revision": 1},
            ttl_seconds=0.05,
        )
        time.sleep(0.08)
        with pytest.raises(InteractionExpiredError):
            ledger.resolve_interaction(
                exp_inter["interaction_id"],
                room_id=r1["room_id"],
                response={"decision": "resume_from_checkpoint"},
            )
        assert ledger.get_interaction(exp_inter["interaction_id"])["status"] == "expired"
    finally:
        log.close()


def test_release_reacquire_preserves_generation_and_expiry_blocks_writes(tmp_path):
    log = EventLog(db_path=tmp_path / "aba.db")
    ledger = ExecutionLedger(log)
    try:
        room_id = log.create_room(title="Fences")["room_id"]
        scope = dict(room_id=room_id, seat_handle="codex", owner_id="worker", owner_pid=123)
        first = ledger.acquire_seat_lease(run_id="first", **scope)
        old_fence = (first["lease_key"], "worker", first["generation"])
        assert ledger.release_lease(*old_fence)
        second = ledger.acquire_seat_lease(run_id="second", **scope)
        fence = (second["lease_key"], "worker", second["generation"])
        assert second["generation"] > first["generation"]
        with pytest.raises(StaleLeaseOwnerError):
            ledger.assert_fence(old_fence)
        with log._write() as conn:
            conn.execute("UPDATE seat_leases SET expires_at = 0 WHERE lease_key = ?", (second["lease_key"],))
        with pytest.raises(StaleLeaseOwnerError):
            ledger.heartbeat_lease(*fence)
    finally:
        log.close()
