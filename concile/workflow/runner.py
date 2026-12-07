"""Step execution of durable workflows: one step at a time, resume, remediation and the run-bound `drive` loop.

The running state is persisted BEFORE a step's callback runs, so a crash or an interrupt leaves the exact step
index; a resumed workflow continues at the interrupted step and never repeats completed steps. Step outputs are
validated against their requested JSON schema, stripped of the Hard D4 override keys, redacted and accumulated
into the workflow artifacts (step outputs, evidence, claims, builder budget usage).
"""

from __future__ import annotations

import json
import time
from typing import Any, Callable, Dict, List, Optional, Sequence

from concile.i18n import error_text
from concile.ledger_common import TERMINAL_WORKFLOW_STATUSES, WorkflowStatus
from concile.redaction import normalize_seat_handle, redact_nested, redact_text
from concile.workflow import kinds
from concile.workflow.store import (
    D4_FORBIDDEN_OVERRIDE_KEYS,
    WorkflowError,
    WorkflowSchemaError,
    dumps_redacted,
    new_step,
    next_status,
    normalize_budget,
    select_workflow,
    update_workflow,
)
from concile.workflow.verifier import INTERRUPTIONS, WorkflowVerifier

StepFn = Callable[[Dict[str, Any], Dict[str, Any]], Any]


def validate_step_output_schema(output: Any, required_schema: Sequence[str]) -> Dict[str, Any]:
    """Validate structured JSON step output against requested schema keys."""
    parsed = output
    if isinstance(parsed, str):
        try:
            parsed = json.loads(parsed)
        except ValueError as exc:
            raise WorkflowSchemaError(f"Step output is not valid JSON: {exc}") from exc
    if not isinstance(parsed, dict):
        raise WorkflowSchemaError(f"Step output must be a JSON object/dict, got {type(parsed).__name__}.")

    missing = [k for k in required_schema if k not in parsed]
    if missing:
        raise WorkflowSchemaError(f"Step output missing required schema fields: {', '.join(missing)}.")

    if "summary" in required_schema:
        if not isinstance(parsed.get("summary"), str) or not str(parsed.get("summary")).strip():
            raise WorkflowSchemaError("Field `summary` must be a non-empty string.")
    for list_field in ("evidence", "claims", "counter_findings"):
        if list_field in required_schema and not isinstance(parsed.get(list_field), list):
            raise WorkflowSchemaError(f"Field `{list_field}` must be a list.")
    return parsed


def _normalize_output(raw_output: Any, schema_keys: List[str]) -> Any:
    """The step output as stored: schema-validated (raises `WorkflowSchemaError`) or wrapped, D4 keys stripped."""
    if schema_keys:
        normalized_output: Any = validate_step_output_schema(raw_output, schema_keys)
    elif isinstance(raw_output, str):
        normalized_output = {"summary": redact_text(raw_output)}
    elif isinstance(raw_output, dict):
        normalized_output = dict(raw_output)
    else:
        normalized_output = {"result": raw_output}
    # Strip D4 immutable fields from step output records just in case
    if isinstance(normalized_output, dict):
        return {k: v for k, v in normalized_output.items() if k not in D4_FORBIDDEN_OVERRIDE_KEYS}
    return normalized_output


def _accumulate(artifacts: Dict[str, Any], step_name: str, output: Any, elapsed_s: float) -> Dict[str, Any]:
    """`artifacts` plus one completed step: its output, evidence, claims and builder budget usage."""
    artifacts = dict(artifacts)
    step_outputs = dict(artifacts.get("step_outputs") or {})
    step_outputs[step_name] = output
    artifacts["step_outputs"] = step_outputs
    if isinstance(output, dict):
        ev_list = list(artifacts.get("evidence") or [])
        if isinstance(output.get("evidence"), list):
            ev_list.extend(output["evidence"])
        artifacts["evidence"] = ev_list

        claims_list = list(artifacts.get("claims") or [])
        if isinstance(output.get("claims"), list):
            claims_list.extend(output["claims"])
        artifacts["claims"] = claims_list

        usage = output.get("usage") if isinstance(output.get("usage"), dict) else {}
        bud = normalize_budget(artifacts.get("budget"))
        bud["used_tokens"] += max(0, int(usage.get("tokens") or 0))
        bud["used_usd"] += max(0.0, float(usage.get("usd") or 0.0))
        bud["used_seconds"] += max(0.0, float(usage.get("seconds") or elapsed_s))
        artifacts["budget"] = bud
    return artifacts


def _is_cooperative_interrupt(raw_output: Any) -> bool:
    return isinstance(raw_output, dict) and (
        raw_output.get("interrupted") is True or str(raw_output.get("status") or "").lower() == "interrupted")


class WorkflowRunner(WorkflowVerifier):
    """Step execution over the store; `drive` hands a finished builder phase to the verifier gate."""

    def _write_step(self, wf: Dict[str, Any], status: WorkflowStatus, idx: int,
                    steps: List[Dict[str, Any]]) -> Dict[str, Any]:
        """Persist `steps` with the cursor at `idx` and the validated `status`; returns the stored workflow."""
        new_status = next_status(wf, status)
        with self._write_revision(wf) as conn:
            update_workflow(conn, wf["workflow_id"], {
                "status": new_status, "current_step_index": idx, "steps_json": dumps_redacted(steps)},
                updated_at=time.time())
            return select_workflow(conn, wf["workflow_id"])

    def step_workflow(
        self,
        workflow_id: str,
        *,
        execute_step_fn: StepFn,
        required_schema: Optional[Sequence[str]] = None,
        expected_revision: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Run the next pending/interrupted step and persist output cleanly.

        Supports clean mid-workflow interruption and resuming from the exact interrupted
        step without repeating already-completed steps. Never mutates `objective` or
        `acceptance_criteria` (D4).
        """
        wf = self.require_workflow(workflow_id)
        if expected_revision is not None and wf["revision"] != expected_revision:
            raise WorkflowError("Workflow changed before dispatch.")
        if wf["status"] in TERMINAL_WORKFLOW_STATUSES:
            raise WorkflowError(f"Workflow {workflow_id!r} is already {wf['status']!r}.")
        if wf["status"] == "needs_handover":
            raise WorkflowError(
                f"Workflow {workflow_id!r} is waiting for `handover_confirm`; resolve handover before stepping."
            )

        steps: List[Dict[str, Any]] = list(wf["steps"])
        idx = int(wf["current_step_index"])
        # Never repeat already-completed steps.
        while idx < len(steps) and steps[idx].get("status") == "completed":
            idx += 1

        if idx >= len(steps):
            # All steps already completed; ensure status reflects ready for verification.
            ready = next_status(wf, wf["status"] if wf["status"] in ("verifying", "rejected") else "verifying")
            with self._write_revision(wf) as conn:
                update_workflow(conn, wf["workflow_id"], {"current_step_index": idx, "status": ready},
                                updated_at=time.time())
                return select_workflow(conn, wf["workflow_id"])

        step = dict(steps[idx])
        now = time.time()
        running = next_status(wf, WorkflowStatus.RUNNING)
        step["status"] = "running"
        step["attempts"] = int(step.get("attempts") or 0) + 1
        step["started_at"] = now
        step["error"] = ""
        steps[idx] = step

        # Persist running state BEFORE executing callback so crashes/interrupts leave exact step index.
        with self._write_revision(wf) as conn:
            update_workflow(conn, wf["workflow_id"], {
                "status": running, "current_step_index": idx,
                "steps_json": dumps_redacted(steps)}, updated_at=now)
            running_wf = select_workflow(conn, wf["workflow_id"])
        return self._execute_step(running_wf, steps, idx, step, execute_step_fn, required_schema)

    def _execute_step(self, running_wf: Dict[str, Any], steps: List[Dict[str, Any]], idx: int,
                      step: Dict[str, Any], execute_step_fn: StepFn,
                      required_schema: Optional[Sequence[str]]) -> Dict[str, Any]:
        """Run the persisted running step `idx`: pause on interruption, fail on error, else store its output."""
        t0 = time.monotonic()
        try:
            raw_output = execute_step_fn(running_wf, dict(step))
        except INTERRUPTIONS as exc:
            step["status"] = "interrupted"
            step["error"] = redact_text(error_text(exc))[:800]
            partial = getattr(exc, "partial_text", None)
            if partial:
                step["partial_output"] = redact_text(str(partial))[:4000]
            steps[idx] = step
            return self._write_step(running_wf, WorkflowStatus.PAUSED, idx, steps)
        except Exception as exc:
            step["status"] = "failed"
            step["error"] = redact_text(error_text(exc))[:800]
            steps[idx] = step
            self._write_step(running_wf, WorkflowStatus.FAILED, idx, steps)
            raise

        elapsed_s = max(0.0, time.monotonic() - t0)

        # Clean cooperative interruption signal from callback
        if _is_cooperative_interrupt(raw_output):
            step["status"] = "interrupted"
            step["partial_output"] = redact_nested(raw_output.get("partial_output") or raw_output)
            step["error"] = redact_text(str(raw_output.get("reason") or "Step interrupted"))[:800]
            steps[idx] = step
            return self._write_step(running_wf, WorkflowStatus.PAUSED, idx, steps)

        # Validate structured JSON schema when requested
        schema_keys = list(required_schema) if required_schema is not None else list(step.get("required_schema") or [])
        try:
            sanitized_output = _normalize_output(raw_output, schema_keys)
        except WorkflowSchemaError as exc:
            step["status"] = "failed"
            step["error"] = redact_text(str(exc))[:800]
            steps[idx] = step
            self._write_step(running_wf, WorkflowStatus.FAILED, idx, steps)
            raise

        redacted_output = redact_nested(sanitized_output)
        step["output"] = redacted_output
        step["status"] = "completed"
        step["completed_at"] = time.time()
        steps[idx] = step
        artifacts = _accumulate(running_wf["artifacts"], str(step["name"]), redacted_output, elapsed_s)

        next_idx = idx + 1
        while next_idx < len(steps) and steps[next_idx].get("status") == "completed":
            next_idx += 1
        new_status = next_status(running_wf, "verifying" if next_idx >= len(steps) else "running")

        # NOTE (D4): SQL UPDATE intentionally NEVER touches `objective` or `acceptance_criteria`.
        with self._write_revision(running_wf) as conn:
            update_workflow(conn, running_wf["workflow_id"], {
                "status": new_status, "current_step_index": next_idx, "steps_json": dumps_redacted(steps),
                "artifacts_json": dumps_redacted(artifacts)}, updated_at=time.time())
            return select_workflow(conn, running_wf["workflow_id"])

    def resume_workflow(
        self,
        workflow_id: str,
        *,
        execute_step_fn: StepFn,
        required_schema: Optional[Sequence[str]] = None,
        run_all: bool = False,
    ) -> Dict[str, Any]:
        """Resume a paused/running workflow from its exact interrupted step without repeating completed steps."""
        wf = self.step_workflow(
            workflow_id,
            execute_step_fn=execute_step_fn,
            required_schema=required_schema,
        )
        while run_all and wf["status"] == "running":
            wf = self.step_workflow(
                workflow_id,
                execute_step_fn=execute_step_fn,
                required_schema=required_schema,
            )
        return wf

    def drive(self, workflow_id: str, run_id: str, execute_turn: Callable[..., Any], *,
              verifier_seat: str = "", verify_only: bool = False) -> Dict[str, Any]:
        """Advance the durable cursor using only real seat results from this run."""
        wf = self.get_workflow(workflow_id)
        if not wf or wf["driver_run_id"] != run_id:
            raise WorkflowError("Workflow run ownership changed.")

        def build(current: Dict[str, Any], step: Dict[str, Any]) -> Any:
            packet = {
                "objective": current["objective"],
                "acceptance_criteria": current["acceptance_criteria"],
                "step": step["title"],
                "previous_outputs": current["artifacts"]["step_outputs"],
                "partial_output": step.get("partial_output"),
                "counter_findings": current["verifier_result"].get("counter_findings", []),
            }
            return execute_turn(current, step["seat"] or current["builder_seat"], packet, False, step)

        if verify_only and any(step["status"] != "completed" for step in wf["steps"]):
            raise WorkflowError("Verification requires completed builder steps.")
        if not verify_only and wf["status"] == "rejected":
            wf = self.add_remediation_step(workflow_id)
        while wf["current_step_index"] < len(wf["steps"]):
            wf = self.step_workflow(workflow_id, execute_step_fn=build, expected_revision=wf["revision"])
            if wf["status"] not in ("running", "verifying"):
                return wf
        verifier = verifier_seat or wf["verifier_seat"]
        if not verifier:
            return wf
        return self.run_verifier(
            workflow_id, verifier_seat=verifier, expected_revision=wf["revision"],
            execute_verifier_fn=lambda ctx: execute_turn(wf, verifier, ctx, True, {}),
        )

    def add_remediation_step(
        self,
        workflow_id: str,
        *,
        name: str = "remediate",
        title: Optional[str] = None,
        seat: Optional[str] = None,
        required_schema: Optional[Sequence[str]] = None,
    ) -> Dict[str, Any]:
        """Append a remediation step (e.g. after verifier rejection) so builder can address counter-findings.

        `title` defaults to the kind's `VerifierPolicy.remediation_title`.
        """
        wf = self.require_workflow(workflow_id)
        if wf["status"] in TERMINAL_WORKFLOW_STATUSES:
            raise WorkflowError(f"Cannot reopen terminal workflow {workflow_id!r} (status={wf['status']!r}).")
        if title is None:
            title = kinds.get(wf["kind"]).verifier.remediation_title
        steps = list(wf["steps"])
        new_idx = len(steps)
        seat_norm = normalize_seat_handle(seat) if str(seat or "").strip() else wf["builder_seat"]
        failed_steps = wf["verifier_result"].get("evidence_audit", {}).get("failed_step_indices", [])
        targets = failed_steps if wf["status"] == "rejected" and failed_steps else [None]
        for target in targets:
            index = len(steps)
            step = new_step(index, str(name or "remediate").strip(), redact_text(str(title or name).strip())[:300],
                            "builder", seat_norm, [str(k) for k in (required_schema or []) if str(k).strip()])
            if target is not None:
                original = steps[target]
                step.update({
                    "name": f"remediate_evidence_{index}",
                    "title": f"Correct the evidence for step {target + 1}: {original['title']}",
                    "seat": original["seat"] or wf["builder_seat"],
                    "replaces_evidence_for": target,
                })
            steps.append(step)
        # NOTE (D4): Never touches `objective` or `acceptance_criteria`.
        return self._write_step(wf, WorkflowStatus.RUNNING, new_idx, steps)
