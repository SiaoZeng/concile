"""The independent verifier gate of a workflow (Spec v2 D4).

* Seat independence: the verifier seat differs from the builder seat and from every step seat.
* Its own `verifier_budget` (`max_tokens`, `max_usd`, `max_seconds`), separate from the builder budget: checked
  strictly before the turn, and after it against the usage the verifier reports (or the elapsed time).
* Evidence audit: every builder step needs an independently resolvable workspace file, and every file it declares
  must resolve inside its seat's workspace; failed checks and nonzero exit codes reject the item. Whether a file
  supports a claim stays the verifier's judgment.
* Hard D4 invariant: the user's `objective` and `acceptance_criteria` are never mutated, even when the verifier
  output carries override keys (they are reported as `blocked_override_fields`).
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from concile.i18n import error_text
from concile.ledger_common import TERMINAL_WORKFLOW_STATUSES, WorkflowStatus
from concile.log import get_logger
from concile.redaction import TurnCancelledError, TurnTimeoutError, normalize_seat_handle, redact_nested, redact_text
from concile.workflow.store import (
    D4_FORBIDDEN_OVERRIDE_KEYS,
    WorkflowError,
    WorkflowSchemaError,
    WorkflowStore,
    dumps_redacted,
    next_status,
    normalize_budget,
    sanitize_artifacts_for_export,
    select_workflow,
    update_workflow,
)

logger = get_logger(__name__)

_EVIDENCE_PATH_KEYS = ("file", "file_path", "path", "artifact_path")
_APPROVE_VERDICTS = ("approved", "approve", "pass", "passed", "accepted")
# A step or verifier turn that stopped cooperatively (the workflow pauses instead of failing).
INTERRUPTIONS = (InterruptedError, TimeoutError, TurnCancelledError, TurnTimeoutError)


class VerifierBudgetExceededError(WorkflowError):
    """Raised when the independent verifier exhausts or exceeds its own verifier_budget cap."""


def check_budget_limits(budget: Dict[str, Any], *, strict_at_limit: bool) -> Optional[str]:
    checks = (
        ("max_tokens", "used_tokens", "tokens"),
        ("max_usd", "used_usd", "usd"),
        ("max_seconds", "used_seconds", "seconds"),
    )
    for limit_key, used_key, label in checks:
        lim = budget.get(limit_key)
        if lim is None:
            continue
        used = float(budget.get(used_key) or 0)
        cap = float(lim)
        if (used >= cap) if strict_at_limit else (used > cap):
            return f"Verifier {label} budget exceeded ({used} / {cap})."
    return None


def check_evidence_item(item: Any, workspace: Optional[Path]) -> Tuple[bool, str]:
    """Check declared files and failed checks. Other references supply verifier context."""
    paths = []
    if isinstance(item, dict):
        paths = [item[key] for key in _EVIDENCE_PATH_KEYS if key in item]
        if item.get("passed") is False:
            return False, "Evidence reports a failed check."
        if item.get("exit_code") is not None:
            try:
                if int(item["exit_code"]) != 0:
                    return False, "Evidence reports a nonzero exit code."
            except (TypeError, ValueError):
                return False, "Evidence reports an invalid exit code."
    if isinstance(item, str) and item.strip().lower().startswith(("file:", "path:")):
        paths = [item.strip().split(":", 1)[1].strip()]
    for path in paths:
        if not isinstance(path, str) or not path.strip() or not workspace:
            return False, "Missing workspace file reference."
        try:
            candidate = (workspace / path).resolve(strict=True)
            candidate.relative_to(workspace)
            if candidate.is_file():
                continue
        except (ValueError, OSError, RuntimeError):
            logger.debug("evidence path not resolvable inside the workspace", exc_info=True)
        return False, f"Unresolvable workspace file: {path}"
    return bool(paths), ""


def _blocking(code: str, message: str, evidence_refs: Any) -> Dict[str, Any]:
    return {"code": code, "severity": "blocking", "message": message, "evidence_refs": evidence_refs}


def _counter_findings(raw_cf: Any) -> List[Dict[str, Any]]:
    """The verifier's counter-findings, normalized and redacted (a bare string is a blocking finding)."""
    findings: List[Dict[str, Any]] = []
    for item in raw_cf if isinstance(raw_cf, list) else ():
        if isinstance(item, dict):
            findings.append({
                "code": str(item.get("code") or "verifier_finding"),
                "severity": str(item.get("severity") or "blocking"),
                "message": redact_text(str(item.get("message") or item.get("summary") or "")),
                "evidence_refs": redact_nested(list(item.get("evidence_refs") or [])),
            })
        elif isinstance(item, str) and item.strip():
            findings.append(_blocking("verifier_finding", redact_text(item.strip()), []))
    return findings


def _charge_usage(v_budget: Dict[str, Any], raw_result: Dict[str, Any], elapsed_s: float) -> None:
    """Add the verifier turn's reported usage (or the elapsed time) to its own budget."""
    usage = raw_result.get("usage") if isinstance(raw_result.get("usage"), dict) else {}
    tokens_used = max(0, int(usage.get("tokens") if usage.get("tokens") is not None else (raw_result.get("tokens_used") or 0)))
    usd_used = max(0.0, float(usage.get("usd") if usage.get("usd") is not None else (raw_result.get("cost_usd") or 0.0)))
    rep_seconds = usage.get("seconds") if usage.get("seconds") is not None else raw_result.get("duration_seconds")
    seconds_used = max(elapsed_s, float(rep_seconds)) if rep_seconds is not None else elapsed_s
    v_budget["used_tokens"] += tokens_used
    v_budget["used_usd"] = round(v_budget["used_usd"] + usd_used, 6)
    v_budget["used_seconds"] = round(v_budget["used_seconds"] + seconds_used, 6)


def _verdict(raw_result: Dict[str, Any], evidence_audit: Dict[str, Any], v_seat: str,
             builder_seat: str) -> Dict[str, Any]:
    """The stored verifier result: approval needs a requested approval, concrete evidence and no blocking finding."""
    blocked_override_fields = sorted(k for k in raw_result.keys() if k in D4_FORBIDDEN_OVERRIDE_KEYS)
    approved_requested = str(raw_result.get("verdict") or "").strip().lower() in _APPROVE_VERDICTS
    counter_findings = _counter_findings(raw_result.get("counter_findings"))
    evidence_refs = redact_nested(list(raw_result.get("evidence_refs") or []))
    if not evidence_refs and evidence_audit["valid_proofs"]:
        evidence_refs = redact_nested(list(evidence_audit["valid_proofs"]))

    if not evidence_audit["has_concrete_evidence"]:
        approved_requested = False
        if not any(cf.get("code") == "missing_concrete_evidence" for cf in counter_findings):
            counter_findings.insert(0, _blocking(
                "missing_concrete_evidence",
                "Each builder step needs a verifiable workspace file and all declared files must resolve.",
                redact_nested([f"Step {r['step_index'] + 1} ({r['step']}): {r['reason']}"
                               for r in evidence_audit["rejected_items"]]),
            ))

    approved = approved_requested and not any(f["severity"] == "blocking" for f in counter_findings)
    if not approved and not counter_findings:
        counter_findings.append(_blocking(
            "verifier_rejected",
            redact_text(str(raw_result.get("summary") or "Independent verifier rejected workflow output.")),
            evidence_refs,
        ))
    verdict = "approved" if approved else "rejected"
    return {
        "verdict": verdict,
        "verifier_seat": v_seat,
        "builder_seat": builder_seat,
        "returned_to_builder": verdict == "rejected",
        "summary": redact_text(str(raw_result.get("summary") or "")),
        "counter_findings": counter_findings,
        "evidence_refs": evidence_refs,
        "evidence_audit": {
            "total_items": evidence_audit["total_items"],
            "valid_proofs_count": len(evidence_audit["valid_proofs"]),
            "failed_step_indices": evidence_audit["failed_step_indices"],
            "has_concrete_evidence": evidence_audit["has_concrete_evidence"],
        },
        "d4_override_blocked": bool(blocked_override_fields),
        "blocked_override_fields": blocked_override_fields,
        "verified_at": time.time(),
    }


class WorkflowVerifier(WorkflowStore):
    """The independent verifier gate over the workflow store."""

    def _step_workspace(self, room: Dict[str, Any], seat: str) -> Optional[Path]:
        """The resolved workspace root of `seat` (its worktree when the room isolates seats), None if unresolvable."""
        workspace = room.get("workspace_path")
        try:
            if room.get("worktree_enabled"):
                cfg = next((c for c in room["seat_configs"] if c["handle"] == seat), None)
                workspace = self.resolve_workspace(room, cfg)[0] if self.resolve_workspace and cfg else ""
            return Path(workspace).resolve(strict=True) if workspace else None
        except (ValueError, OSError, RuntimeError):
            return None

    def _audit_builder_evidence(self, wf: Dict[str, Any]) -> Dict[str, Any]:
        room = self.log.get_room(wf["room_id"]) or {}
        steps = wf["steps"]
        superseded = {step["replaces_evidence_for"] for step in steps
                      if step["status"] == "completed" and "replaces_evidence_for" in step}
        proofs: List[Any] = []
        failures: List[Dict[str, Any]] = []
        failed_indices: List[int] = []
        total = 0
        for index, step in enumerate(steps):
            if index in superseded:
                continue
            root = self._step_workspace(room, step.get("seat") or wf["builder_seat"])
            output = step.get("output") or {}
            items = output.get("evidence") if isinstance(output, dict) else None
            found_file = False
            problems = []
            for item in items if isinstance(items, list) else ():
                total += 1
                verified, reason = check_evidence_item(item, root)
                if reason:
                    problems.append(reason)
                if verified:
                    found_file = True
                    proofs.append(item)
            if not found_file:
                problems.append("Step has no independently resolvable workspace file.")
            if problems:
                failed_indices.append(index)
                failures.extend({"step_index": index, "step": step["name"], "reason": reason}
                                for reason in problems)
        return {
            "total_items": total,
            "valid_proofs": proofs,
            "rejected_items": failures,
            "failed_step_indices": failed_indices,
            "has_concrete_evidence": bool(proofs) and not failed_indices,
        }

    def _verifier_seat(self, wf: Dict[str, Any], verifier_seat: Optional[str]) -> str:
        eff_v_seat = normalize_seat_handle(verifier_seat) if str(verifier_seat or "").strip() else wf["verifier_seat"]
        if not eff_v_seat:
            raise ValueError("An independent `verifier_seat` is required to run verification.")
        if eff_v_seat in {wf["builder_seat"], *(step["seat"] for step in wf["steps"])}:
            raise ValueError("`verifier_seat` must be independent from `builder_seat`.")
        return eff_v_seat

    def run_verifier(
        self,
        workflow_id: str,
        *,
        execute_verifier_fn: Callable[[Dict[str, Any]], Any],
        verifier_seat: Optional[str] = None,
        expected_revision: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Run the independent verifier gate with its own `verifier_budget` and Hard D4 protection.

        - Enforces seat independence (`verifier_seat != builder_seat`).
        - Enforces `verifier_budget` (`max_tokens`, `max_usd`, `max_seconds`) separately from builder budget.
        - Requires resolvable files for each builder step. The verifier judges their relevance and the claims.
        - NEVER mutates stored `objective` or `acceptance_criteria`, even if verifier output attempts overrides.
        """
        wf = self.require_workflow(workflow_id)
        if expected_revision is not None and wf["revision"] != expected_revision:
            raise WorkflowError("Workflow changed before verification.")
        if wf["status"] in TERMINAL_WORKFLOW_STATUSES or wf["status"] == "needs_handover":
            raise WorkflowError(f"Workflow cannot be verified while {wf['status']}.")
        if not wf["steps"] or any(step["status"] != "completed" for step in wf["steps"]):
            raise WorkflowError("Independent verification requires all steps to be completed.")

        eff_v_seat = self._verifier_seat(wf, verifier_seat)
        v_budget = normalize_budget(wf.get("verifier_budget"))
        pre_err = check_budget_limits(v_budget, strict_at_limit=True)
        if pre_err is not None:
            raise VerifierBudgetExceededError(pre_err)

        # Persist verifying transition first.
        verifying_status = next_status(wf, WorkflowStatus.VERIFYING)
        with self._write_revision(wf) as conn:
            update_workflow(conn, wf["workflow_id"], {"status": verifying_status, "verifier_seat": eff_v_seat},
                            updated_at=time.time())
            verifying_wf = select_workflow(conn, wf["workflow_id"])

        evidence_audit = self._audit_builder_evidence(verifying_wf)
        verify_context = {
            "workflow_id": verifying_wf["workflow_id"],
            "room_id": verifying_wf["room_id"],
            "kind": verifying_wf["kind"],
            "objective": wf["objective"],
            "acceptance_criteria": wf["acceptance_criteria"],
            "builder_seat": verifying_wf["builder_seat"],
            "verifier_seat": eff_v_seat,
            "steps": verifying_wf["steps"],
            "artifacts": sanitize_artifacts_for_export(verifying_wf["artifacts"]),
            "verifier_budget": dict(v_budget),
            "evidence_audit": evidence_audit,
        }
        raw_result = self._call_verifier(verifying_wf, execute_verifier_fn, verify_context, v_budget)
        return self._settle_verdict(wf, verifying_wf, raw_result, evidence_audit, eff_v_seat, v_budget)

    def _call_verifier(self, verifying_wf: Dict[str, Any], execute_verifier_fn: Callable[[Dict[str, Any]], Any],
                       verify_context: Dict[str, Any], v_budget: Dict[str, Any]) -> Dict[str, Any]:
        """Run the verifier turn and charge its budget; an exhausted budget pauses the workflow and raises."""
        t0 = time.monotonic()
        try:
            raw_result = execute_verifier_fn(verify_context)
        except Exception as exc:
            interrupted = isinstance(exc, INTERRUPTIONS)
            v_budget["used_seconds"] += max(0.0, time.monotonic() - t0)
            result = {"verdict": "interrupted" if interrupted else "failed", "summary": redact_text(error_text(exc))[:800]}
            settled = next_status(verifying_wf, WorkflowStatus.PAUSED if interrupted else WorkflowStatus.FAILED)
            with self._write_revision(verifying_wf) as conn:
                update_workflow(conn, verifying_wf["workflow_id"], {
                    "status": settled, "verifier_result_json": json.dumps(result),
                    "verifier_budget_json": json.dumps(v_budget)}, updated_at=time.time())
            raise
        elapsed_s = max(0.0, time.monotonic() - t0)

        if isinstance(raw_result, str):
            try:
                raw_result = json.loads(raw_result)
            except ValueError:
                raw_result = {"verdict": "rejected", "summary": raw_result}
        if not isinstance(raw_result, dict):
            raise WorkflowSchemaError(f"Verifier output must be a dict, got {type(raw_result).__name__}.")

        _charge_usage(v_budget, raw_result, elapsed_s)
        post_err = check_budget_limits(v_budget, strict_at_limit=False)
        if post_err is not None:
            budget_result = {
                "verdict": "budget_exceeded",
                "verifier_seat": verify_context["verifier_seat"],
                "summary": post_err,
                "counter_findings": [_blocking("verifier_budget_exceeded", post_err, [])],
                "evidence_refs": [],
                "verified_at": time.time(),
            }
            paused = next_status(verifying_wf, WorkflowStatus.PAUSED)
            with self._write_revision(verifying_wf) as conn:
                update_workflow(conn, verifying_wf["workflow_id"], {
                    "status": paused, "verifier_budget_json": json.dumps(v_budget, ensure_ascii=False),
                    "verifier_result_json": dumps_redacted(budget_result)}, updated_at=time.time())
            raise VerifierBudgetExceededError(post_err)
        return raw_result

    def _settle_verdict(self, wf: Dict[str, Any], verifying_wf: Dict[str, Any], raw_result: Dict[str, Any],
                        evidence_audit: Dict[str, Any], eff_v_seat: str, v_budget: Dict[str, Any]) -> Dict[str, Any]:
        """Store the verdict (completing a bound goal on approval) and re-check the D4 post-condition."""
        orig_objective, orig_criteria = wf["objective"], wf["acceptance_criteria"]
        verifier_result = _verdict(raw_result, evidence_audit, eff_v_seat, verifying_wf["builder_seat"])
        final_status = next_status(verifying_wf, "completed" if verifier_result["verdict"] == "approved" else "rejected")
        # NOTE (D4): SQL UPDATE NEVER touches `objective` or `acceptance_criteria`.
        with self._write_revision(verifying_wf) as conn:
            binding = verifying_wf["artifacts"].get("goal_binding")
            if final_status == "completed" and binding:
                completed = conn.execute(
                    "UPDATE goals SET status = 'completed', completed_at = ?, updated_at = ?, revision = revision + 1 "
                    "WHERE goal_id = ? AND room_id = ? AND revision = ? AND seat_handle = ? AND objective = ? "
                    "AND (acceptance_criteria = ? OR acceptance_criteria = '') AND status IN ('created','paused') "
                    "AND NOT EXISTS (SELECT 1 FROM runs WHERE runs.goal_id = goals.goal_id AND runs.status = 'running')",
                    (time.time(), time.time(), binding["goal_id"], verifying_wf["room_id"], binding["revision"],
                     binding["seat"], orig_objective, orig_criteria),
                )
                if completed.rowcount != 1:
                    raise WorkflowError("Goal contract changed during verification; its completion requires a fresh review.")
            update_workflow(conn, wf["workflow_id"], {
                "status": final_status, "verifier_seat": eff_v_seat,
                "verifier_budget_json": json.dumps(v_budget, ensure_ascii=False),
                "verifier_result_json": dumps_redacted(verifier_result)}, updated_at=time.time())
            updated = select_workflow(conn, wf["workflow_id"])

        # Explicit D4 post-condition (a real check: `assert` would be stripped under `python -O`).
        if updated["objective"] != orig_objective:
            raise WorkflowError("D4 invariant violated: objective mutated!")
        if updated["acceptance_criteria"] != orig_criteria:
            raise WorkflowError("D4 invariant violated: acceptance_criteria mutated!")
        return updated
