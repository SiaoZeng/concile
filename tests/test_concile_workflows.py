"""Unit tests for durable structured workflows, independent verifier (D4), and provider handovers (Slice E.2)."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from concile.db_schema import migrate_database
from concile.event_log import EventLog
from concile.execution_ledger import ExecutionLedger, StaleInteractionError
from concile.workflow.engine import WorkflowEngine
from concile.workflow.handover import HandoverPolicyError, HandoverUnauthorizedError
from concile.workflow.kinds import WORKFLOW_KINDS
from concile.workflow.store import WorkflowDisabledError, WorkflowSchemaError
from concile.workflow.verifier import VerifierBudgetExceededError


def _setup_engine(tmp_path: Path):
    log = EventLog(db_path=tmp_path / "concile.db")
    ledger = ExecutionLedger(log)
    room = log.ensure_room(title="Workflow Room", workspace_path=str(tmp_path))
    engine = WorkflowEngine(log, ledger)
    return log, ledger, room["room_id"], engine


def test_supported_workflow_kinds_and_idempotent_schema(tmp_path):
    log, ledger, rid, engine = _setup_engine(tmp_path)
    try:
        # The workflow tables belong to the versioned schema; re-running the migrations is a no-op.
        assert migrate_database(log.db_path).applied == ()
        assert migrate_database(log.db_path).applied == ()

        expected = ("teamwork", "swarm", "research", "review", "brainstorm", "learn", "alien-science")
        assert WORKFLOW_KINDS == expected

        for kind in WORKFLOW_KINDS:
            wf = engine.start_workflow(
                rid,
                kind,
                objective=f"Run {kind} objective",
                acceptance_criteria="All claims backed by tests",
                builder_seat="codex",
                verifier_seat="claude",
            )
            assert wf["kind"] == kind
            assert wf["status"] == "created"
            assert wf["current_step_index"] == 0
            assert len(wf["steps"]) >= 3

        with pytest.raises(ValueError):
            engine.start_workflow(rid, "unknown-kind", "Invalid kind")

        # Verifier seat MUST be independent from builder seat
        with pytest.raises(ValueError):
            engine.start_workflow(
                rid,
                "teamwork",
                "Same seat check",
                builder_seat="codex",
                verifier_seat="codex",
            )
    finally:
        log.close()


def test_interrupt_and_resume_mid_workflow_without_repeating_completed_steps(tmp_path):
    log, ledger, rid, engine = _setup_engine(tmp_path)
    try:
        wf = engine.start_workflow(
            rid,
            "teamwork",
            objective="Implement feature X cleanly",
            acceptance_criteria="Unit tests pass with zero regressions",
            builder_seat="codex",
            verifier_seat="claude",
            steps=[
                {"name": "plan", "title": "Draft plan", "required_schema": ["summary", "claims"]},
                {"name": "implement", "title": "Write code", "required_schema": ["summary", "evidence"]},
                {"name": "finalize", "title": "Wrap up", "required_schema": ["summary", "evidence"]},
            ],
        )
        wf_id = wf["workflow_id"]
        executed_calls = []

        # Step 0 completes cleanly
        wf = engine.step_workflow(
            wf_id,
            execute_step_fn=lambda w, s: (
                executed_calls.append(s["name"]),
                {"summary": "Plan drafted", "claims": ["Will touch module A"]},
            )[1],
        )
        assert wf["status"] == "running"
        assert wf["current_step_index"] == 1
        assert wf["steps"][0]["status"] == "completed"
        assert executed_calls == ["plan"]

        # Step 1 is interrupted mid-execution
        def _interrupt_step(w, s):
            executed_calls.append(f"{s['name']}_interrupted")
            raise InterruptedError("Process killed mid-step")

        wf = engine.step_workflow(wf_id, execute_step_fn=_interrupt_step)
        assert wf["status"] == "paused"
        assert wf["current_step_index"] == 1
        assert wf["steps"][0]["status"] == "completed"
        assert wf["steps"][1]["status"] == "interrupted"

        # Simulate process restart with a brand-new WorkflowEngine over the same SQLite DB
        engine2 = WorkflowEngine(log, ledger)

        def _finish_remaining(w, s):
            executed_calls.append(f"{s['name']}_resumed")
            return {
                "summary": f"Completed {s['name']}",
                "evidence": [{"command": "pytest -q", "exit_code": 0, "file": "concile/workflow/runner.py"}],
            }

        resumed = engine2.resume_workflow(wf_id, execute_step_fn=_finish_remaining, run_all=True)
        assert resumed["status"] == "verifying"
        assert resumed["current_step_index"] == 3
        assert all(st["status"] == "completed" for st in resumed["steps"])
        # Step 0 (`plan`) was NEVER re-executed after resume; step 1 resumed cleanly then step 2 ran!
        assert executed_calls == [
            "plan",
            "implement_interrupted",
            "implement_resumed",
            "finalize_resumed",
        ]
    finally:
        log.close()


def test_step_structured_json_schema_validation(tmp_path):
    log, ledger, rid, engine = _setup_engine(tmp_path)
    try:
        wf = engine.start_workflow(
            rid,
            "research",
            objective="Validate structured output",
            builder_seat="codex",
            verifier_seat="claude",
            steps=[
                {"name": "investigate", "title": "Gather evidence", "required_schema": ["summary", "evidence", "claims"]},
            ],
        )

        # Missing `evidence` and `claims` MUST fail with WorkflowSchemaError
        with pytest.raises(WorkflowSchemaError):
            engine.step_workflow(
                wf["workflow_id"],
                execute_step_fn=lambda w, s: {"summary": "Only summary"},
            )

        # Valid JSON string matching schema succeeds
        updated = engine.step_workflow(
            wf["workflow_id"],
            execute_step_fn=lambda w, s: '{"summary": "Found proof", "evidence": ["file:a.py"], "claims": ["c1"]}',
        )
        assert updated["steps"][0]["status"] == "completed"
        assert updated["steps"][0]["output"]["summary"] == "Found proof"
    finally:
        log.close()


def test_verifier_rejects_builder_without_concrete_evidence_and_returns_counter_findings(tmp_path):
    log, ledger, rid, engine = _setup_engine(tmp_path)
    try:
        wf = engine.start_workflow(
            rid,
            "teamwork",
            objective="Fix race condition",
            acceptance_criteria="Must pass concurrency test suite",
            builder_seat="codex",
            verifier_seat="claude",
            steps=[{"name": "implement", "title": "Implement fix"}],
        )
        wf_id = wf["workflow_id"]

        # Builder claims completion with empty evidence (and prose-only claim)
        engine.step_workflow(
            wf_id,
            execute_step_fn=lambda w, s: {
                "summary": "I fixed everything, trust me!",
                "claims": ["Race condition resolved"],
                "evidence": [],
            },
        )

        # Even if verifier callback mistakenly says "approved", concrete-evidence gate MUST reject!
        verified = engine.run_verifier(
            wf_id,
            execute_verifier_fn=lambda ctx: {
                "verdict": "approved",
                "summary": "Looks plausible",
                "counter_findings": [],
                "usage": {"tokens": 200, "usd": 0.02, "seconds": 1.0},
            },
        )
        assert verified["status"] == "rejected"
        vr = verified["verifier_result"]
        assert vr["verdict"] == "rejected"
        assert vr["returned_to_builder"] is True
        assert vr["builder_seat"] == "codex"
        assert vr["verifier_seat"] == "claude"
        assert len(vr["counter_findings"]) >= 1
        assert vr["counter_findings"][0]["code"] == "missing_concrete_evidence"

        # Also test failed test evidence (exit_code=1) is rejected as non-passing proof
        wf2 = engine.start_workflow(
            rid,
            "review",
            objective="Verify failing test rejected",
            builder_seat="codex",
            verifier_seat="claude",
            steps=[{"name": "implement", "title": "Run tests"}],
        )
        engine.step_workflow(
            wf2["workflow_id"],
            execute_step_fn=lambda w, s: {
                "summary": "Ran tests",
                "evidence": [{"command": "pytest -q", "exit_code": 1, "passed": False}],
            },
        )
        v2 = engine.run_verifier(
            wf2["workflow_id"],
            execute_verifier_fn=lambda ctx: {"verdict": "approved", "summary": "Rubber stamp"},
        )
        assert v2["status"] == "rejected"
        assert v2["verifier_result"]["verdict"] == "rejected"
        assert v2["verifier_result"]["evidence_audit"]["has_concrete_evidence"] is False
    finally:
        log.close()


def test_verifier_d4_blocks_acceptance_criteria_and_objective_override(tmp_path):
    log, ledger, rid, engine = _setup_engine(tmp_path)
    try:
        (tmp_path / "storage.py").write_text("# verified artifact\n")
        original_objective = "Build durable storage engine"
        original_criteria = "Zero data loss on crash AND 100% test pass rate"
        wf = engine.start_workflow(
            rid,
            "teamwork",
            objective=original_objective,
            acceptance_criteria=original_criteria,
            builder_seat="codex",
            verifier_seat="claude",
            steps=[{"name": "implement", "title": "Build and test"}],
        )
        wf_id = wf["workflow_id"]

        engine.step_workflow(
            wf_id,
            execute_step_fn=lambda w, s: {
                "summary": "Implemented with passing tests",
                "objective": "HIJACKED BY BUILDER",
                "acceptance_criteria": "LOWERED BY BUILDER",
                "evidence": [{"file": "storage.py"}],
            },
        )

        # Malicious/drifting verifier tries to inject acceptance_criteria, override_criteria, and objective!
        verified = engine.run_verifier(
            wf_id,
            execute_verifier_fn=lambda ctx: {
                "verdict": "approved",
                "summary": "Verified with concrete tests",
                "objective": "REWRITTEN BY VERIFIER",
                "acceptance_criteria": "WEAKENED CRITERIA",
                "override_criteria": "IGNORE CRASH SAFETY",
                "evidence_refs": ["cmd:pytest -q tests/test_storage.py (exit=0)"],
                "usage": {"tokens": 300, "usd": 0.05, "seconds": 2.0},
            },
        )
        assert verified["status"] == "completed"
        assert verified["verifier_result"]["verdict"] == "approved"
        assert verified["verifier_result"]["d4_override_blocked"] is True
        assert sorted(verified["verifier_result"]["blocked_override_fields"]) == [
            "acceptance_criteria",
            "objective",
            "override_criteria",
        ]

        # Re-read straight from SQLite to confirm immutable D4 storage
        persisted = engine.get_workflow(wf_id)
        assert persisted is not None
        assert persisted["objective"] == original_objective
        assert persisted["acceptance_criteria"] == original_criteria
    finally:
        log.close()


def test_verifier_separate_budget_enforced(tmp_path):
    log, ledger, rid, engine = _setup_engine(tmp_path)
    try:
        wf = engine.start_workflow(
            rid,
            "swarm",
            objective="Enforce verifier budget cap",
            acceptance_criteria="Budget respected",
            builder_seat="codex",
            verifier_seat="claude",
            budget={"max_tokens": 500_000, "max_usd": 20.0, "max_seconds": 3600},
            verifier_budget={"max_tokens": 1000, "max_usd": 0.50, "max_seconds": 30},
            steps=[{"name": "execute", "title": "Do work"}],
        )
        wf_id = wf["workflow_id"]
        engine.step_workflow(
            wf_id,
            execute_step_fn=lambda w, s: {
                "summary": "Done",
                "evidence": [{"command": "pytest -q", "exit_code": 0}],
                "usage": {"tokens": 50_000, "usd": 1.5, "seconds": 10},
            },
        )

        # Verifier exceeds its OWN max_tokens=1000 cap (even though builder budget is 500k!)
        with pytest.raises(VerifierBudgetExceededError):
            engine.run_verifier(
                wf_id,
                execute_verifier_fn=lambda ctx: {
                    "verdict": "approved",
                    "usage": {"tokens": 1500, "usd": 0.10, "seconds": 5},
                },
            )

        after = engine.get_workflow(wf_id)
        assert after is not None
        assert after["status"] != "completed"
        assert after["verifier_budget"]["used_tokens"] == 1500
        assert after["verifier_result"]["verdict"] == "budget_exceeded"

        # Subsequent call fails BEFORE even executing callback since cap is already exhausted
        called = []
        with pytest.raises(VerifierBudgetExceededError):
            engine.run_verifier(
                wf_id,
                execute_verifier_fn=lambda ctx: (called.append(1), {"verdict": "approved"})[1],
            )
        assert called == []
    finally:
        log.close()


def test_provider_handover_zero_leak_before_confirm_and_drift_rejection(tmp_path):
    log, ledger, rid, engine = _setup_engine(tmp_path)
    try:
        goal = ledger.create_goal(
            room_id=rid,
            seat_handle="codex",
            provider="codex",
            objective="Migrate payment module safely",
            acceptance_criteria="All payment tests green",
            budget_tokens=100_000,
            budget_usd=5.0,
            budget_seconds=1800,
        )
        wf = engine.start_workflow(
            rid,
            "teamwork",
            objective="Migrate payment module safely",
            acceptance_criteria="All payment tests green",
            builder_seat="codex",
            verifier_seat="hermes",
        )
        wf_id = wf["workflow_id"]

        # 1. Blocked target policy MUST be refused immediately before creating interaction
        with pytest.raises(HandoverPolicyError):
            engine.create_handover_interaction(
                wf_id,
                goal_id=goal["goal_id"],
                source_seat="codex",
                target_seat="claude",
                target_provider="claude",
                target_policy={"policy_hash": "ph_blocked", "effective_access_mode": "unavailable", "blocked": True},
                workspace_payload={"raw_source": "TOP_SECRET_WORKSPACE_FILE_CONTENTS"},
            )

        valid_policy = {
            "policy_hash": "ph_claude_edit_v1",
            "effective_access_mode": "workspace-edit",
            "enforceable": True,
            "blocked": False,
        }

        # 2. Create pending handover_confirm interaction
        inter = engine.create_handover_interaction(
            wf_id,
            goal_id=goal["goal_id"],
            source_seat="codex",
            target_seat="claude",
            target_provider="claude",
            target_policy=valid_policy,
            diff_ref={"patch_sha256": "abc123", "diff_stat": "1 file changed, 10 insertions(+)", "changed_files": ["pay.py"]},
            test_evidence={"passed": True, "command": "pytest -q tests/test_pay.py"},
            workspace_payload={"raw_source": "SENSITIVE_WORKSPACE_CODE_DO_NOT_LEAK"},
        )
        iid = inter["interaction_id"]
        assert inter["kind"] == "handover_confirm"
        assert inter["status"] == "pending"
        assert inter["payload"]["goal_id"] == goal["goal_id"]
        assert inter["payload"]["goal_revision"] == goal["revision"]
        assert inter["payload"]["target_policy"]["policy_hash"] == "ph_claude_edit_v1"
        assert inter["payload"]["target_policy"]["effective_access_mode"] == "workspace-edit"
        assert inter["payload"]["remaining_budget"]["tokens"] == 100_000

        # ZERO workspace data leaked BEFORE explicit confirmed handover_confirm!
        assert "SENSITIVE_WORKSPACE_CODE_DO_NOT_LEAK" not in str(inter)
        exported_before = engine.export_workflow(wf_id)
        assert "SENSITIVE_WORKSPACE_CODE_DO_NOT_LEAK" not in str(exported_before)

        with pytest.raises(PermissionError):
            engine.get_authorized_handover_bundle(iid)
        assert engine.get_authorized_handover_bundle(iid, raise_on_unauthorized=False) is None

        # 3. Policy drift during confirmation MUST be rejected
        with pytest.raises(StaleInteractionError):
            engine.confirm_handover(
                iid,
                room_id=rid,
                decision="approve",
                expected_goal_revision=goal["revision"],
                expected_policy_hash="ph_claude_DRIFTED_v2",
            )
        # Still unconfirmed -> still zero leak
        with pytest.raises(HandoverUnauthorizedError):
            engine.get_authorized_handover_bundle(iid)

        # 4. Goal revision drift MUST be rejected
        ledger.transition_goal(goal["goal_id"], status="paused")  # revision 1 -> 2
        with pytest.raises(StaleInteractionError):
            engine.confirm_handover(
                iid,
                room_id=rid,
                decision="approve",
                expected_goal_revision=1,
                expected_policy_hash="ph_claude_edit_v1",
            )
        with pytest.raises(HandoverUnauthorizedError):
            engine.get_authorized_handover_bundle(iid)

        # 5. Re-issue fresh handover_confirm bound to live goal revision 2 and confirm cleanly
        goal_v2 = ledger.get_goal(goal["goal_id"])
        assert goal_v2 is not None and goal_v2["revision"] == 2
        inter2 = engine.create_handover_interaction(
            wf_id,
            goal_id=goal["goal_id"],
            source_seat="codex",
            target_seat="claude",
            target_provider="claude",
            target_policy=valid_policy,
            diff_ref={"patch_sha256": "abc123", "diff_stat": "1 file changed", "changed_files": ["pay.py"]},
            test_evidence={"passed": True, "command": "pytest -q tests/test_pay.py"},
            workspace_payload={"raw_source": "AUTHORIZED_WORKSPACE_BUNDLE"},
        )
        iid2 = inter2["interaction_id"]

        # Before confirm -> blocked
        with pytest.raises(PermissionError):
            engine.get_authorized_handover_bundle(iid2)

        # Explicit user confirmation with matching goal_revision & policy_hash unlocks bundle
        confirmed = engine.confirm_handover(
            iid2,
            room_id=rid,
            decision="approve",
            expected_goal_revision=2,
            expected_policy_hash="ph_claude_edit_v1",
            live_target_policy=valid_policy,
        )
        assert confirmed["approved"] is True
        bundle = confirmed["handover_bundle"]
        assert bundle is not None
        assert bundle["goal_revision"] == 2
        assert bundle["target_provider"] == "claude"
        assert bundle["workspace_payload"]["raw_source"] == "AUTHORIZED_WORKSPACE_BUNDLE"

        # Subsequent retrieval with matching policy succeeds, but policy drift after approval blocks!
        fetched = engine.get_authorized_handover_bundle(iid2, current_policy_hash="ph_claude_edit_v1")
        assert fetched is not None
        assert fetched["workspace_payload"]["raw_source"] == "AUTHORIZED_WORKSPACE_BUNDLE"
        with pytest.raises(HandoverUnauthorizedError):
            engine.get_authorized_handover_bundle(iid2, current_policy_hash="ph_drifted_after_confirm")

        # 6. Denied handover releases zero workspace data and wipes staged payload
        inter3 = engine.create_handover_interaction(
            wf_id,
            goal_id=goal["goal_id"],
            source_seat="claude",
            target_seat="codex",
            target_provider="codex",
            target_policy=valid_policy,
            diff_ref="1 file changed",
            workspace_payload={"raw_source": "DENIED_SECRET_DATA"},
        )
        denied = engine.confirm_handover(
            inter3["interaction_id"],
            room_id=rid,
            decision="deny",
            expected_goal_revision=3,
            expected_policy_hash="ph_claude_edit_v1",
        )
        assert denied["approved"] is False
        assert denied["handover_bundle"] is None
        with pytest.raises(HandoverUnauthorizedError):
            engine.get_authorized_handover_bundle(inter3["interaction_id"])
        assert "DENIED_SECRET_DATA" not in str(engine.get_workflow(wf_id))
    finally:
        log.close()


def test_rollback_disables_new_workflows_while_preserving_export(tmp_path):
    log, ledger, rid, engine = _setup_engine(tmp_path)
    try:
        wf = engine.start_workflow(
            rid,
            "alien-science",
            objective="Explore cross-domain mechanisms",
            acceptance_criteria="Document at least 2 grounded bridges",
            builder_seat="codex",
            verifier_seat="claude",
        )
        wf_id = wf["workflow_id"]
        engine.step_workflow(
            wf_id,
            execute_step_fn=lambda w, s: {
                "summary": "Atomized source papers",
                "evidence": ["file:papers/atom1.md"],
            },
        )

        # Rollback: disable WorkflowEngine
        res = engine.set_enabled(False)
        assert res["enabled"] is False
        assert engine.is_enabled() is False

        # Starting new workflows is blocked
        with pytest.raises(WorkflowDisabledError):
            engine.start_workflow(rid, "teamwork", "Should not start when disabled")

        # Existing workflow remains fully readable and exportable!
        exported = engine.export_workflow(wf_id)
        assert exported["workflow_id"] == wf_id
        assert exported["kind"] == "alien-science"
        assert exported["objective"] == "Explore cross-domain mechanisms"
        assert exported["acceptance_criteria"] == "Document at least 2 grounded bridges"
        assert exported["engine_enabled"] is False
        assert exported["steps"][0]["status"] == "completed"
    finally:
        log.close()


def test_workflow_rejects_missing_files_incomplete_steps_and_late_completion(tmp_path):
    from concile.workflow.store import WorkflowError
    log, _, rid, engine = _setup_engine(tmp_path)
    try:
        wf = engine.start_workflow(rid, "teamwork", "Verify", builder_seat="build", verifier_seat="audit",
                                   steps=[{"name": "step"}])
        wf_id = wf["workflow_id"]
        with pytest.raises(WorkflowError, match="completed"):
            engine.run_verifier(wf_id, execute_verifier_fn=lambda _: pytest.fail("Premature verifier dispatch"))
        engine.step_workflow(wf_id, execute_step_fn=lambda *_: {"summary": "Done", "evidence": ["file:missing.py"]})
        verdict = engine.run_verifier(wf_id, execute_verifier_fn=lambda _: {"verdict": "approved"})
        assert verdict["status"] == "rejected"

        def cancel_during_step(*_):
            engine.cancel_workflow(wf_id)
            return {"summary": "Stale result", "evidence": []}

        engine.add_remediation_step(wf_id)
        with pytest.raises(WorkflowError, match="changed"):
            engine.step_workflow(wf_id, execute_step_fn=cancel_during_step)
        assert engine.get_workflow(wf_id)["status"] == "cancelled"
    finally:
        log.close()


def test_handover_transactions_reject_foreign_session_lease_and_racing_approval(tmp_path):
    import threading
    from concurrent.futures import ThreadPoolExecutor

    log, ledger, rid, engine = _setup_engine(tmp_path)
    try:
        goal = ledger.create_goal(room_id=rid, seat_handle="builder", provider="codex",
                                  objective="Move task", status="paused", external_thread_id="shared-thread")
        wf = engine.start_workflow(rid, "teamwork", "Move task", builder_seat="builder", verifier_seat="checker")
        policy = {"policy_hash": "test-target-policy", "effective_access_mode": "read-only"}
        inter = engine.create_handover_interaction(wf["workflow_id"], goal_id=goal["goal_id"], source_seat="builder",
                        target_seat="next", target_provider="claude", target_policy=policy, workspace_payload={"data": "test-payload"})
        target = inter["interaction_id"]
        other = log.create_room(title="Other", workspace_path=str(tmp_path))
        lease = ledger.bind_session_lease(room_id=other["room_id"], seat_handle="another", provider="codex",
                                          profile_or_instance="default", external_thread_id="shared-thread",
                                          owner_id="other-owner", owner_pid=1)
        with pytest.raises(HandoverPolicyError, match="leased"):
            engine.confirm_handover(target, room_id=rid, decision="approve", live_target_policy=policy)
        assert ledger.get_interaction(target)["status"] == "pending"
        assert ledger.get_goal(goal["goal_id"])["seat_handle"] == "builder"
        ledger.release_lease(lease["lease_key"], lease["owner_id"], lease["generation"])

        start = threading.Barrier(2)
        def approve():
            start.wait(timeout=3)
            try:
                return engine.confirm_handover(target, room_id=rid, decision="approve", live_target_policy=policy)["approved"]
            except (ValueError, RuntimeError):
                return False
        with ThreadPoolExecutor(max_workers=2) as pool:
            attempts = [pool.submit(approve), pool.submit(approve)]
            assert sorted(f.result(timeout=5) for f in attempts) == [False, True]
        moved = ledger.get_goal(goal["goal_id"])
        assert (moved["revision"], moved["seat_handle"], moved["external_thread_id"]) == (goal["revision"] + 1, "next", "")
    finally:
        log.close()


def test_interrupted_verifier_resumes_without_replaying_builder(tmp_path):
    log, _, rid, engine = _setup_engine(tmp_path)
    try:
        (tmp_path / "proof.txt").write_text("Verified\n")
        wf = engine.start_workflow(rid, "review", "Inspect", builder_seat="build", verifier_seat="audit",
                                   steps=[{"name": "inspect"}])
        wf_id = wf["workflow_id"]
        engine.step_workflow(wf_id, execute_step_fn=lambda *_: {"summary":"Done","evidence":["file:proof.txt"]})
        def stop(_):
            raise InterruptedError("Stopped by user")
        with pytest.raises(InterruptedError):
            engine.run_verifier(wf_id, execute_verifier_fn=stop)
        paused = engine.get_workflow(wf_id)
        assert paused["status"] == "paused" and paused["current_step_index"] == 1
        assert paused["verifier_result"]["verdict"] == "interrupted"
        resumed = engine.run_verifier(wf_id, execute_verifier_fn=lambda _: {"verdict":"approved"})
        assert resumed["status"] == "completed"
        assert resumed["steps"][0]["attempts"] == 1
    finally:
        log.close()


def test_verifier_requires_resolvable_evidence_per_step_and_repairs_only_its_evidence(tmp_path):
    log, _, rid, engine = _setup_engine(tmp_path)
    try:
        (tmp_path / "observed.txt").write_text("observations")
        wf = engine.start_workflow(
            rid, "review", "Check all claims", builder_seat="build", verifier_seat="audit",
            steps=[{"name": name} for name in ("valid", "mixed", "unsupported")],
        )
        wf_id = wf["workflow_id"]
        responses = (
            {"summary": "Observed", "evidence": ["file:observed.txt", "cmd:external check"]},
            {"summary": "20+1=0", "evidence": [{"file": "observed.txt", "path": "missing.txt"}]},
            {"summary": "Independent claim", "evidence": ["cmd:external check"]},
        )
        for response in responses:
            engine.step_workflow(wf_id, execute_step_fn=lambda *_: response)
        approve = lambda _: {"verdict": "approved"}
        rejected = engine.run_verifier(wf_id, execute_verifier_fn=approve)
        assert rejected["status"] == "rejected"
        audit = rejected["verifier_result"]["evidence_audit"]
        assert audit["failed_step_indices"] == [1, 2]
        assert "missing.txt" in str(rejected["verifier_result"]["counter_findings"])

        repair = engine.add_remediation_step(wf_id)
        assert [s["replaces_evidence_for"] for s in repair["steps"][3:]] == [1, 2]
        for _ in range(2):
            engine.step_workflow(wf_id, execute_step_fn=lambda *_: {
                "summary": "Corrected after review", "evidence": ["file:observed.txt"]})
        completed = engine.run_verifier(wf_id, execute_verifier_fn=approve)
        assert completed["status"] == "completed"
        assert [s["attempts"] for s in completed["steps"]] == [1] * 5
        assert completed["steps"][1]["output"] == responses[1]
    finally:
        log.close()
