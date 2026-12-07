"""Confirmed provider handover of a workflow (`create_handover_interaction`, `confirm_handover`, bundle).

* A `handover_confirm` interaction in `ExecutionLedger` binds `goal_id`, `goal_revision`, `objective`, `open_step`,
  `diff_ref`, `test_evidence`, `remaining_budget`, `source_seat`, `target_seat`, `target_provider` and
  `target_policy` (`policy_hash`, `effective_access_mode`); its lifetime is the kind's `HandoverRules.ttl_seconds`.
* A blocked/unavailable target policy, or a drifted `goal_revision` / `policy_hash`, blocks the handover.
* The staged workspace payload (`workflow_handovers`) leaks to nobody before an explicit `approve` decision:
  `get_authorized_handover_bundle` releases it only for a confirmed, non-drifted handover.
"""

from __future__ import annotations

import json
import sqlite3
import time
from typing import Any, Callable, Dict, Optional, Tuple, Union

from concile.execution_ledger import StaleInteractionError
from concile.ledger_common import TERMINAL_WORKFLOW_STATUSES, WorkflowStatus
from concile.redaction import normalize_seat_handle, redact_nested, truncate_text, validate_id
from concile.workflow import kinds
from concile.workflow.store import WorkflowError, WorkflowStore, dumps_redacted, next_status, safe_json_loads

_DECISIONS = ("approve", "deny", "cancel")


class HandoverPolicyError(PermissionError):
    """Raised when a provider handover targets a blocked or unavailable seat policy."""


class HandoverUnauthorizedError(PermissionError):
    """Raised when requesting a handover bundle without a confirmed, non-drifted `handover_confirm`."""


def is_policy_blocked(policy: Optional[Dict[str, Any]]) -> Tuple[bool, str]:
    if not isinstance(policy, dict) or not policy:
        return True, "Missing target_policy."
    if policy.get("blocked"):
        return True, str(policy.get("reason") or "Target seat policy is blocked.")
    mode = str(policy.get("effective_access_mode") or "").strip().lower()
    if mode in ("", "unavailable", "blocked", "denied"):
        return True, f"Target seat effective_access_mode is {mode or 'empty'!r}."
    policy_hash = str(policy.get("policy_hash") or "").strip()
    if not policy_hash:
        return True, "Target seat policy is missing `policy_hash`."
    return False, ""


def _open_step(wf: Dict[str, Any]) -> Dict[str, Any]:
    """The step the target resumes (the final verification when every step is done)."""
    steps = wf.get("steps") or []
    idx = int(wf.get("current_step_index") or 0)
    if 0 <= idx < len(steps):
        s = steps[idx]
        return {
            "index": idx,
            "name": str(s.get("name") or ""),
            "title": str(s.get("title") or ""),
            "status": str(s.get("status") or "pending"),
        }
    return {"index": idx, "name": "verification", "title": "Final verification", "status": wf["status"]}


def _compact_diff_ref(diff_ref: Optional[Union[Dict[str, Any], str]]) -> Dict[str, Any]:
    """Keep diff_ref compact (summary/hash/stats only — NEVER raw workspace file bodies)."""
    if isinstance(diff_ref, str):
        raw_diff: Dict[str, Any] = {
            "summary": diff_ref,
            "patch_sha256": diff_ref.strip() if len(diff_ref.strip()) == 64 else "",
        }
    elif isinstance(diff_ref, dict):
        raw_diff = diff_ref
    else:
        raw_diff = {}
    return redact_nested(
        {
            "patch_sha256": str(raw_diff.get("patch_sha256") or ""),
            "base_commit": str(raw_diff.get("base_commit") or ""),
            "diff_stat": truncate_text(str(raw_diff.get("diff_stat") or ""), 2000),
            "summary": truncate_text(str(raw_diff.get("summary") or ""), 2000),
            "changed_files_count": int(
                raw_diff.get("changed_files_count")
                if raw_diff.get("changed_files_count") is not None
                else len(raw_diff.get("changed_files") or [])
            ),
        }
    )


def _remaining_goal_budget(goal: Dict[str, Any]) -> Dict[str, Any]:
    """The goal's unspent budget (None for an unlimited dimension)."""
    return {
        "tokens": (
            max(0, int(goal["budget_tokens"]) - int(goal["used_tokens"]))
            if goal.get("budget_tokens") is not None
            else None
        ),
        "usd": (
            round(max(0.0, float(goal["budget_usd"]) - float(goal["used_usd"])), 6)
            if goal.get("budget_usd") is not None
            else None
        ),
        "seconds": (
            max(0, int(goal["budget_seconds"]) - int(goal["used_seconds"]))
            if goal.get("budget_seconds") is not None
            else None
        ),
    }


class WorkflowHandover(WorkflowStore):
    """The confirmed provider handover over the workflow store."""

    def _handover_goal(self, wf: Dict[str, Any], goal_id: str) -> Tuple[str, Dict[str, Any]]:
        """The validated goal id and the goal a handover moves (it must live in the workflow's room)."""
        gid = validate_id(goal_id, "goal_id")
        if not gid:
            raise ValueError("`goal_id` is required.")
        goal = self.ledger.get_goal(gid)
        if goal is None:
            raise ValueError(f"Unknown goal_id: {gid}")
        if str(goal["room_id"]) != wf["room_id"]:
            raise PermissionError(f"Goal {gid!r} does not belong to workflow room {wf['room_id']!r}.")
        return gid, goal

    def create_handover_interaction(
        self,
        workflow_id: str,
        *,
        goal_id: str,
        source_seat: str,
        target_seat: str,
        target_provider: str,
        target_policy: Dict[str, Any],
        diff_ref: Optional[Union[Dict[str, Any], str]] = None,
        test_evidence: Optional[Any] = None,
        remaining_budget: Optional[Dict[str, Any]] = None,
        workspace_payload: Optional[Dict[str, Any]] = None,
        ttl_seconds: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Create a `handover_confirm` pending interaction in `ExecutionLedger`.

        - Refuses immediately (`HandoverPolicyError`) if `target_policy` is blocked/unavailable.
        - Binds `goal_id`, `goal_revision`, `objective`, `open_step`, `diff_ref`, `test_evidence`,
          `remaining_budget`, `source_seat`, `target_seat`, `target_provider`, and `target_policy`.
        - Does NOT emit or expose `workspace_payload` until explicit user confirmation!
        - `ttl_seconds` defaults to the kind's `HandoverRules.ttl_seconds`.
        """
        wf = self.require_workflow(workflow_id)
        blocked, block_reason = is_policy_blocked(target_policy)
        if blocked:
            raise HandoverPolicyError(f"Cannot create provider handover: {block_reason}")
        gid, goal = self._handover_goal(wf, goal_id)

        src_seat = normalize_seat_handle(source_seat)
        tgt_seat = normalize_seat_handle(target_seat)
        tgt_provider = str(target_provider or "").strip().lower()
        if not tgt_provider:
            raise ValueError("`target_provider` is required.")

        policy_hash = str(target_policy.get("policy_hash") or "").strip()
        effective_mode = str(target_policy.get("effective_access_mode") or "").strip().lower()
        clean_target_policy = {
            "policy_hash": policy_hash,
            "effective_access_mode": effective_mode,
            "enforceable": bool(target_policy.get("enforceable", True)),
            "blocked": False,
        }

        if src_seat != wf["builder_seat"] or src_seat != goal["seat_handle"] or tgt_seat in (src_seat, wf["verifier_seat"]):
            raise HandoverPolicyError("Invalid source owner or non-independent handover target.")
        if goal["objective"] != wf["objective"] or (goal["acceptance_criteria"] and goal["acceptance_criteria"] != wf["acceptance_criteria"]):
            raise HandoverPolicyError("The workflow must preserve the goal objective and acceptance criteria.")
        if goal["status"] not in ("created", "paused"):
            raise HandoverPolicyError("Pause and reconcile the goal before handover.")
        if wf["status"] in TERMINAL_WORKFLOW_STATUSES:
            raise WorkflowError("Cannot hand over a terminal workflow.")
        goal_revision = int(goal["revision"])
        # Pending interaction payload is strictly review metadata (never emits workspace_payload!).
        review = {
            "open_step": _open_step(wf),
            "diff_ref": _compact_diff_ref(diff_ref),
            "test_evidence": redact_nested(test_evidence if test_evidence is not None else {}),
            "remaining_budget": (redact_nested(dict(remaining_budget)) if remaining_budget is not None
                                 else _remaining_goal_budget(goal)),
        }
        binding = {"source_seat": src_seat, "target_seat": tgt_seat, "target_provider": tgt_provider}

        def stage(conn: sqlite3.Connection, iid: str) -> None:
            self._stage_handover(conn, wf, iid, {
                "goal_id": gid, "goal_revision": goal_revision, **binding,
                "target_policy": clean_target_policy, **review,
            }, workspace_payload)

        return self.ledger.create_interaction(
            room_id=wf["room_id"],
            seat_handle=tgt_seat,
            kind="handover_confirm",
            payload={
                "workflow_id": wf["workflow_id"], "goal_id": gid, "goal_revision": goal_revision,
                "objective": wf["objective"], "open_step": review["open_step"], "diff_ref": review["diff_ref"],
                "test_evidence": review["test_evidence"], "remaining_budget": review["remaining_budget"],
                **binding, "target_policy": clean_target_policy,
            },
            scope={
                "workflow_id": wf["workflow_id"], "goal_id": gid, "goal_revision": goal_revision,
                "policy_hash": policy_hash, "effective_access_mode": effective_mode, **binding,
                "allowed_decisions": list(_DECISIONS),
            },
            goal_id=gid,
            ttl_seconds=ttl_seconds if ttl_seconds is not None else kinds.get(wf["kind"]).handover.ttl_seconds,
            apply_in_transaction=stage,
        )

    def _stage_handover(self, conn: sqlite3.Connection, wf: Dict[str, Any], iid: str, record: Dict[str, Any],
                        workspace_payload: Optional[Dict[str, Any]]) -> None:
        """In the interaction's transaction: supersede a prior request, stage the payload, await confirmation."""
        self._assert_revision(conn, wf)
        if wf["driver_run_id"] and conn.execute("SELECT 1 FROM runs WHERE run_id = ? AND status = 'running'", (wf["driver_run_id"],)).fetchone():
            raise HandoverPolicyError("Pause the active workflow before requesting a handover.")
        prior = wf["artifacts"].get("pending_handover_id")
        if prior:
            conn.execute("UPDATE pending_interactions SET status = 'cancelled', resolved_at = ? WHERE interaction_id = ? AND status = 'pending'", (time.time(), prior))
            conn.execute("DELETE FROM workflow_handovers WHERE interaction_id = ?", (prior,))
        artifacts = dict(wf["artifacts"])
        handovers = dict(artifacts.get("handovers") or {})
        handovers[iid] = {
            "interaction_id": iid,
            "authorized": False,
            "created_at": time.time(),
            "goal_id": record["goal_id"],
            "goal_revision": record["goal_revision"],
            "source_seat": record["source_seat"],
            "target_seat": record["target_seat"],
            "target_provider": record["target_provider"],
            "target_policy": record["target_policy"],
            "open_step": record["open_step"],
            "diff_ref": record["diff_ref"],
            "test_evidence": record["test_evidence"],
            "remaining_budget": record["remaining_budget"],
        }
        artifacts["handovers"] = handovers
        artifacts["pending_handover_id"] = iid
        next_status(wf, WorkflowStatus.NEEDS_HANDOVER)

        conn.execute("INSERT INTO workflow_handovers VALUES (?, ?)", (iid, dumps_redacted(workspace_payload or {})))
        conn.execute(
            """
            UPDATE workflows
            SET status = 'needs_handover', artifacts_json = ?, revision = revision + 1, updated_at = ?
            WHERE workflow_id = ?
            """,
            (dumps_redacted(artifacts), time.time(), wf["workflow_id"]),
        )

    @staticmethod
    def _check_approval_drift(goal: Dict[str, Any], bound_rev: int, bound_policy_hash: str,
                              expected_goal_revision: Optional[int], expected_policy_hash: Optional[str],
                              live_target_policy: Optional[Dict[str, Any]]) -> None:
        """An approval needs the bound goal revision and policy hash (deny/cancel stay possible after drift)."""
        live_rev = int(goal["revision"])
        if live_rev != bound_rev:
            raise StaleInteractionError(
                f"Goal revision drifted ({bound_rev} -> {live_rev}); fresh handover confirmation required."
            )
        if expected_goal_revision is not None and int(expected_goal_revision) != bound_rev:
            raise StaleInteractionError(
                f"Stale goal_revision: handover bound to {bound_rev}, caller sent {expected_goal_revision}."
            )
        live_hash = expected_policy_hash
        if live_target_policy is not None:
            blocked, reason = is_policy_blocked(live_target_policy)
            if blocked:
                raise HandoverPolicyError(f"Target policy became blocked/unavailable before handover: {reason}")
            if live_target_policy.get("policy_hash"):
                live_hash = str(live_target_policy["policy_hash"]).strip()
        if live_hash is not None and str(live_hash) != bound_policy_hash:
            raise StaleInteractionError(
                f"Target policy_hash drifted ({bound_policy_hash!r} -> {live_hash!r}); re-confirmation required."
            )

    def confirm_handover(
        self,
        interaction_id: str,
        *,
        room_id: str,
        decision: str,
        expected_goal_revision: Optional[int] = None,
        expected_policy_hash: Optional[str] = None,
        live_target_policy: Optional[Dict[str, Any]] = None,
        refresh_policy: Optional[Callable[[], Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        """Resolve a `handover_confirm` interaction with strict goal_revision and policy_hash drift checks."""
        inter = self.ledger.get_interaction(interaction_id)
        if inter is None:
            raise ValueError(f"Unknown interaction_id: {interaction_id}")
        if str(inter["room_id"]) != str(room_id):
            raise PermissionError(f"Interaction {interaction_id!r} does not belong to room {room_id!r}.")
        if str(inter["kind"]) != "handover_confirm":
            raise ValueError(f"Interaction {interaction_id!r} is not a handover_confirm (kind={inter['kind']!r}).")
        if str(inter["status"]) != "pending":
            raise ValueError(f"Interaction {interaction_id!r} is already {inter['status']!r} (not pending).")

        clean_dec = str(decision or "").strip().lower()
        if clean_dec not in _DECISIONS:
            raise ValueError(f"Unsupported handover decision: {decision!r} (expected approve/deny/cancel).")

        scope = inter.get("scope") or {}
        wf_id = str(scope.get("workflow_id") or "")
        gid = str(scope.get("goal_id") or inter.get("goal_id") or "")
        bound_rev = int(scope.get("goal_revision") if scope.get("goal_revision") is not None else -1)
        bound_policy_hash = str(scope.get("policy_hash") or "")

        wf = self.get_workflow(wf_id) if wf_id else None
        if wf is None:
            raise ValueError(f"Associated workflow not found for handover interaction {interaction_id!r}.")
        goal = self.ledger.get_goal(gid) if gid else None
        if goal is None:
            raise ValueError(f"Associated goal not found for handover interaction {interaction_id!r}.")

        # Live drift checks BEFORE resolving! Allow deny/cancel even after drift so users can unlock.
        live_rev = int(goal["revision"])
        if clean_dec == "approve":
            self._check_approval_drift(goal, bound_rev, bound_policy_hash, expected_goal_revision,
                                       expected_policy_hash, live_target_policy)

        artifacts = dict(wf["artifacts"])
        handovers = dict(artifacts.get("handovers") or {})
        rec = dict(handovers.get(interaction_id) or {})
        if wf["status"] != "needs_handover" or artifacts.get("pending_handover_id") != interaction_id:
            raise StaleInteractionError("Handover was superseded or cancelled.")
        now = time.time()
        if clean_dec == "approve":
            rec["authorized"] = True
            rec["confirmed_at"] = now
            rec["confirmed_goal_revision"] = live_rev + 1
            rec["confirmed_policy_hash"] = bound_policy_hash
            new_status = "running"
            next_builder = str(scope.get("target_seat") or wf["builder_seat"])
        else:
            rec["authorized"] = False
            rec["denied_at"] = now
            rec["decision"] = clean_dec
            # Wipe staged workspace payload on deny/cancel!
            rec.pop("_staged_workspace_payload", None)
            new_status = "paused"
            next_builder = wf["builder_seat"]
        handovers[interaction_id] = rec
        artifacts["handovers"] = handovers
        new_status = next_status(wf, new_status)
        if artifacts.get("pending_handover_id") == interaction_id:
            artifacts["pending_handover_id"] = ""

        def apply_handover(conn: sqlite3.Connection) -> None:
            self._assert_revision(conn, wf)
            if clean_dec == "approve":
                policy = refresh_policy() if refresh_policy else live_target_policy
                self._move_goal(conn, wf, gid, goal, artifacts, policy, scope, interaction_id, room_id, next_builder, now)
            else:
                conn.execute("DELETE FROM workflow_handovers WHERE interaction_id = ?", (interaction_id,))
            conn.execute(
                """
                UPDATE workflows
                SET status = ?, builder_seat = ?, artifacts_json = ?,
                    revision = revision + 1, updated_at = ?
                WHERE workflow_id = ?
                """,
                (new_status, next_builder, dumps_redacted(artifacts), now, wf["workflow_id"]),
            )
        resolved = self.ledger.resolve_interaction(
            interaction_id,
            room_id=room_id,
            response={
                "decision": clean_dec,
                "goal_revision": live_rev,
                "policy_hash": bound_policy_hash,
                "resolved_at": time.time(),
            },
            expected_goal_revision=live_rev if clean_dec == "approve" else None,
            expected_policy_hash=bound_policy_hash if clean_dec == "approve" else None,
            apply_in_transaction=apply_handover,
        )

        updated_wf = self.get_workflow(wf_id)
        bundle = (
            self.get_authorized_handover_bundle(
                interaction_id,
                current_policy_hash=bound_policy_hash,
                live_target_policy=live_target_policy,
            )
            if clean_dec == "approve"
            else None
        )
        return {
            "interaction": resolved,
            "approved": clean_dec == "approve",
            "workflow": updated_wf,
            "handover_bundle": bundle,
        }

    @staticmethod
    def _move_goal(conn: sqlite3.Connection, wf: Dict[str, Any], gid: str, goal: Dict[str, Any], artifacts: Dict[str, Any],
                   policy: Optional[Dict[str, Any]], scope: Dict[str, Any], interaction_id: str, room_id: str,
                   next_builder: str, now: float) -> None:
        """In the approval's transaction: re-check the live policy, leases and goal attempt, then move the goal and
        the open steps to the target seat (recorded in `artifacts`)."""
        live_rev = int(goal["revision"])
        bound_policy_hash = str(scope.get("policy_hash") or "")
        blocked, reason = is_policy_blocked(policy)
        if blocked or policy.get("policy_hash") != bound_policy_hash or policy.get("effective_access_mode") != scope["effective_access_mode"]:
            raise HandoverPolicyError(reason or "Target policy changed before confirmation.")
        if conn.execute(
            "SELECT 1 FROM seat_leases WHERE owner_id != '' AND "
            "((room_id = ? AND seat_handle IN (?, ?)) OR "
            "(external_thread_id != '' AND (external_thread_id = ? OR external_thread_id IN "
            "(SELECT external_thread_id FROM seat_sessions WHERE room_id = ? AND seat_handle IN (?, ?))))) LIMIT 1",
            (room_id, scope["source_seat"], next_builder, goal["external_thread_id"],
             room_id, scope["source_seat"], next_builder),
        ).fetchone():
            raise HandoverPolicyError("The source or destination session is leased.")
        latest = conn.execute("SELECT attempt_id, status FROM goal_attempts WHERE goal_id = ? "
                              "ORDER BY started_at DESC, rowid DESC LIMIT 1", (gid,)).fetchone()
        if latest and latest["status"] in ("reserved", "running", "outcome_unknown"):
            confirmed = goal["checkpoint"]
            if confirmed.get("decision") != "resume_from_checkpoint" or confirmed.get("attempt_id") != latest["attempt_id"]:
                raise HandoverPolicyError("The last goal attempt requires reconciliation.")
        if conn.execute(
            "SELECT 1 FROM goals WHERE room_id = ? AND seat_handle = ? AND status NOT IN ('completed','cancelled','failed')",
            (room_id, next_builder),
        ).fetchone():
            raise HandoverPolicyError("The destination already owns an open goal.")
        changed = conn.execute(
            "UPDATE goals SET seat_handle = ?, provider = ?, external_thread_id = '', provider_goal_id = '', "
            "provider_goal_created_at = NULL, "
            "checkpoint_json = ?, status = 'paused', revision = revision + 1, updated_at = ? WHERE goal_id = ? AND revision = ? "
            "AND seat_handle = ? AND status IN ('created','paused')",
            (next_builder, scope["target_provider"], json.dumps({**goal["checkpoint"], "handover_interaction_id": interaction_id}), now, gid, live_rev, scope["source_seat"]),
        )
        if changed.rowcount != 1:
            raise StaleInteractionError("Goal changed before handover.")
        artifacts["confirmed_handover_id"] = interaction_id
        artifacts["goal_binding"] = {"goal_id": gid, "revision": live_rev + 1, "seat": next_builder}
        steps = wf["steps"]
        for step in steps:
            if step["status"] != "completed" and step["seat"] == scope["source_seat"]:
                step["seat"] = next_builder
        conn.execute("UPDATE workflows SET steps_json = ? WHERE workflow_id = ?", (json.dumps(steps, ensure_ascii=False), wf["workflow_id"]))

    def get_authorized_handover_bundle(
        self,
        interaction_id: str,
        *,
        current_policy_hash: Optional[str] = None,
        live_target_policy: Optional[Dict[str, Any]] = None,
        raise_on_unauthorized: bool = True,
    ) -> Optional[Dict[str, Any]]:
        """Return the target-provider handover bundle ONLY after confirmed, non-drifted `handover_confirm`.

        Without explicit confirmed approval (matching `goal_revision` and `policy_hash`),
        raises `HandoverUnauthorizedError` (a `PermissionError` subclass) or returns `None`
        when `raise_on_unauthorized=False` — guaranteeing ZERO workspace data is leaked.
        """
        def _deny(msg: str) -> Optional[Dict[str, Any]]:
            if raise_on_unauthorized:
                raise HandoverUnauthorizedError(msg)
            return None

        inter = self.ledger.get_interaction(interaction_id)
        if inter is None:
            return _deny(f"Unknown handover interaction: {interaction_id!r}.")
        if str(inter.get("kind") or "") != "handover_confirm":
            return _deny(f"Interaction {interaction_id!r} is not a handover_confirm.")
        if str(inter.get("status") or "") != "resolved":
            return _deny(
                f"Handover {interaction_id!r} is not confirmed (status={inter.get('status')!r}); "
                "refusing to release workspace data."
            )
        resp = inter.get("response") or {}
        if str(resp.get("decision") or "").strip().lower() != "approve":
            return _deny(f"Handover {interaction_id!r} was not approved (decision={resp.get('decision')!r}).")

        scope = inter.get("scope") or {}
        wf_id = str(scope.get("workflow_id") or "")
        gid = str(scope.get("goal_id") or inter.get("goal_id") or "")
        bound_rev = int(scope.get("goal_revision") if scope.get("goal_revision") is not None else -1)
        bound_policy_hash = str(scope.get("policy_hash") or "")

        goal = self.ledger.get_goal(gid) if gid else None
        if goal is None or int(goal["revision"]) != bound_rev + 1 or goal["seat_handle"] != scope["target_seat"]:
            return _deny("Goal owner or revision changed after handover.")
        if live_target_policy is not None:
            blocked, reason = is_policy_blocked(live_target_policy)
            if blocked:
                return _deny(f"Target seat policy is blocked: {reason}")
            live_hash = str(live_target_policy.get("policy_hash") or "")
            if live_hash != bound_policy_hash or live_target_policy.get("effective_access_mode") != scope["effective_access_mode"]:
                return _deny("Target seat policy drifted; refusing to emit handover bundle.")
        if current_policy_hash is not None and str(current_policy_hash) != bound_policy_hash:
            return _deny("Target seat policy_hash mismatch; refusing to emit handover bundle.")

        wf = self.get_workflow(wf_id) if wf_id else None
        if wf is None:
            return _deny(f"Workflow {wf_id!r} not found.")
        rec = (wf.get("artifacts") or {}).get("handovers", {}).get(interaction_id)
        if not isinstance(rec, dict) or not rec.get("authorized"):
            return _deny(f"Handover record {interaction_id!r} is not marked authorized.")

        with self.log._read() as conn:
            staged = conn.execute("SELECT workspace_payload FROM workflow_handovers WHERE interaction_id = ?", (interaction_id,)).fetchone()
        return redact_nested(
            {
                "interaction_id": interaction_id,
                "workflow_id": wf["workflow_id"],
                "room_id": wf["room_id"],
                "goal_id": gid,
                "goal_revision": bound_rev,
                "objective": wf["objective"],
                "acceptance_criteria": wf["acceptance_criteria"],
                "open_step": rec.get("open_step") or {},
                "diff_ref": rec.get("diff_ref") or {},
                "test_evidence": rec.get("test_evidence") or {},
                "remaining_budget": rec.get("remaining_budget") or {},
                "source_seat": rec.get("source_seat") or scope.get("source_seat") or "",
                "target_seat": rec.get("target_seat") or scope.get("target_seat") or "",
                "target_provider": rec.get("target_provider") or scope.get("target_provider") or "",
                "target_policy": rec.get("target_policy") or {},
                "workspace_payload": safe_json_loads(staged[0], {}) if staged else {},
                "confirmed_at": rec.get("confirmed_at"),
            }
        )
