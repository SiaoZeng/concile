"""Durable multi-step group workflows, independent verifier gate, and confirmed provider handovers.

Implements Spec v2 P2-E2 & D4 (Plan Slice E.2) using pure Python 3.9+ stdlib:
- Persists structured group workflows (`teamwork`, `swarm`, `research`, `review`,
  `brainstorm`, `learn`, `alien-science`) in an additive idempotent SQLite table
  `workflows` via `EventLog`'s `BEGIN IMMEDIATE` WAL transactions.
- Supports structured JSON step output validation, clean mid-workflow interruption,
  and deterministic resume from the exact interrupted step without repeating
  already-completed steps.
- Independent Verifier gate (`run_verifier`):
  - Enforces seat independence (`verifier_seat != builder_seat`) and a separate
    `verifier_budget` cap (`max_tokens`, `max_usd`, `max_seconds`).
  - Requires inspectable evidence from each builder step
    with structured `counter_findings` and evidence references.
  - Enforces the **Hard D4 invariant**: user-authored `objective` and `acceptance_criteria`
    are immutable after workflow creation — even if verifier or step output injects
    `acceptance_criteria`, `override_criteria`, or `objective`, they are NEVER mutated.
- Confirmed Provider Handover (`create_handover_interaction`, `confirm_handover`,
  `get_authorized_handover_bundle`):
  - Creates a `handover_confirm` interaction in `ExecutionLedger` binding `goal_id`,
    `goal_revision`, `objective`, `open_step`, `diff_ref`, `test_evidence`,
    `remaining_budget`, `source_seat`, `target_seat`, `target_provider`, and
    `target_policy` (`policy_hash`, `effective_access_mode`).
  - Blocks handover when the target seat's policy is blocked/unavailable or when
    `goal_revision` / `policy_hash` drifted.
  - Leaks ZERO staged workspace payload before explicit confirmed `handover_confirm`
    (`decision == "approve"`).
- Rollback (`set_enabled(False)`) disables starting new workflows while keeping
  existing workflows readable and exportable via `export_workflow(workflow_id)`.
"""

from __future__ import annotations

import json
from contextlib import contextmanager
from pathlib import Path
import sqlite3
import time
import uuid
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple, Union

from concile.event_log import EventLog
from concile.execution_ledger import ExecutionLedger, StaleInteractionError
from concile.redaction import (
    TurnCancelledError,
    TurnTimeoutError,
    normalize_seat_handle,
    redact_nested,
    redact_text,
    truncate_text,
    validate_id,
)
from concile.log import get_logger

logger = get_logger(__name__)

WORKFLOW_KINDS: Tuple[str, ...] = (
    "teamwork",
    "swarm",
    "research",
    "review",
    "brainstorm",
    "learn",
    "alien-science",
)

VALID_WORKFLOW_STATUSES = frozenset({
    "created",
    "running",
    "verifying",
    "paused",
    "needs_handover",
    "completed",
    "rejected",
    "failed",
    "cancelled",
})

TERMINAL_WORKFLOW_STATUSES = frozenset({"completed", "cancelled"})

_D4_FORBIDDEN_OVERRIDE_KEYS = frozenset({
    "objective",
    "acceptance_criteria",
    "override_criteria",
    "new_objective",
    "new_acceptance_criteria",
    "updated_objective",
    "updated_acceptance_criteria",
})

_EVIDENCE_PATH_KEYS = ("file", "file_path", "path", "artifact_path")

_DEFAULT_STEP_TEMPLATES: Dict[str, Tuple[Tuple[str, str, str], ...]] = {
    "teamwork": (
        ("plan", "Decompose objective and plan changes", "builder"),
        ("implement", "Implement changes with tests and concrete proof", "builder"),
        ("summarize", "Assemble evidence package for independent verification", "builder"),
    ),
    "swarm": (
        ("shard", "Partition task across parallel worker slices", "builder"),
        ("execute", "Execute worker slices and collect artifacts", "builder"),
        ("integrate", "Integrate outputs and collect verification proof", "builder"),
    ),
    "research": (
        ("frame", "Frame research questions and source scope", "builder"),
        ("investigate", "Gather primary sources and concrete citations", "builder"),
        ("synthesize", "Synthesize findings with falsifiable claims", "builder"),
    ),
    "review": (
        ("inspect", "Inspect diff, invariants, and affected surfaces", "builder"),
        ("audit", "Check edge cases, regressions, and test coverage", "builder"),
        ("report", "Produce evidence-backed review findings", "builder"),
    ),
    "brainstorm": (
        ("diverge", "Generate distinct solution frames and alternatives", "builder"),
        ("critique", "Stress-test trade-offs and failure modes", "builder"),
        ("converge", "Select concrete recommendation with rationale", "builder"),
    ),
    "learn": (
        ("capture", "Capture root cause and concrete correction evidence", "builder"),
        ("generalize", "Distill reusable invariant or rule", "builder"),
        ("validate", "Verify rule against triggering scenario", "builder"),
    ),
    "alien-science": (
        ("atomize", "Extract reusable mechanism atoms with provenance", "builder"),
        ("recombine", "Synthesize cross-domain bridges and hypotheses", "builder"),
        ("ground", "Ground proposals with falsification criteria and evidence", "builder"),
    ),
}

_WORKFLOW_SCHEMA_STATEMENTS: Tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS workflows (
        workflow_id TEXT PRIMARY KEY,
        room_id TEXT NOT NULL,
        kind TEXT NOT NULL,
        objective TEXT NOT NULL,
        acceptance_criteria TEXT NOT NULL DEFAULT '',
        status TEXT NOT NULL,
        current_step_index INTEGER NOT NULL DEFAULT 0,
        steps_json TEXT NOT NULL DEFAULT '[]',
        artifacts_json TEXT NOT NULL DEFAULT '{}',
        verifier_seat TEXT NOT NULL DEFAULT '',
        verifier_budget_json TEXT NOT NULL DEFAULT '{}',
        verifier_result_json TEXT NOT NULL DEFAULT '{}',
        builder_seat TEXT NOT NULL DEFAULT '',
        revision INTEGER NOT NULL DEFAULT 1,
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL,
        FOREIGN KEY(room_id) REFERENCES rooms(room_id) ON DELETE CASCADE
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS workflow_handovers (
        interaction_id TEXT PRIMARY KEY REFERENCES pending_interactions(interaction_id) ON DELETE CASCADE,
        workspace_payload TEXT NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_workflows_room_status
        ON workflows(room_id, status, updated_at DESC)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_workflows_room_updated
        ON workflows(room_id, updated_at DESC, workflow_id)
    """,
)


class WorkflowError(RuntimeError):
    """Base error for workflow lifecycle and execution violations."""


class WorkflowDisabledError(WorkflowError):
    """Raised when attempting to start a new workflow while WorkflowEngine is disabled."""


class WorkflowSchemaError(ValueError):
    """Raised when a workflow step output fails required structured JSON schema validation."""


class VerifierBudgetExceededError(WorkflowError):
    """Raised when the independent verifier exhausts or exceeds its own verifier_budget cap."""


class HandoverPolicyError(PermissionError):
    """Raised when a provider handover targets a blocked or unavailable seat policy."""


class HandoverUnauthorizedError(PermissionError):
    """Raised when requesting a handover bundle without a confirmed, non-drifted `handover_confirm`."""


def ensure_workflow_schema(event_log: EventLog) -> None:
    """Create the additive `workflows` table and index idempotently on `EventLog`'s SQLite DB."""
    with event_log._write() as conn:
        for stmt in _WORKFLOW_SCHEMA_STATEMENTS:
            conn.execute(stmt)

        if "driver_run_id" not in {row[1] for row in conn.execute("PRAGMA table_info(workflows)")}:
            conn.execute("ALTER TABLE workflows ADD COLUMN driver_run_id TEXT NOT NULL DEFAULT ''")
        for row in conn.execute("SELECT workflow_id, artifacts_json FROM workflows WHERE artifacts_json LIKE '%_staged_workspace_payload%'"):
            artifacts = json.loads(row["artifacts_json"])
            for iid, record in artifacts.get("handovers", {}).items():
                if "_staged_workspace_payload" in record:
                    payload = record.pop("_staged_workspace_payload")
                    conn.execute(
                        "INSERT OR IGNORE INTO workflow_handovers SELECT interaction_id, ? FROM pending_interactions WHERE interaction_id = ?",
                        (json.dumps(payload, ensure_ascii=False), iid),
                    )
            conn.execute("UPDATE workflows SET artifacts_json = ? WHERE workflow_id = ?", (json.dumps(artifacts, ensure_ascii=False), row["workflow_id"]))


def _safe_json_loads(raw: Any, default: Any) -> Any:
    try:
        parsed = json.loads(raw) if isinstance(raw, str) and raw else default
        return parsed if isinstance(parsed, type(default)) else default
    except (TypeError, ValueError):
        return default


def _normalize_budget(raw: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    src = raw if isinstance(raw, dict) else {}
    max_tokens = src.get("max_tokens")
    max_usd = src.get("max_usd")
    max_seconds = src.get("max_seconds")
    return {
        "max_tokens": int(max_tokens) if max_tokens is not None else None,
        "max_usd": float(max_usd) if max_usd is not None else None,
        "max_seconds": float(max_seconds) if max_seconds is not None else None,
        "used_tokens": max(0, int(src.get("used_tokens") or 0)),
        "used_usd": max(0.0, float(src.get("used_usd") or 0.0)),
        "used_seconds": max(0.0, float(src.get("used_seconds") or 0.0)),
    }


def _check_budget_limits(budget: Dict[str, Any], *, strict_at_limit: bool) -> Optional[str]:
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


def _check_evidence_item(item: Any, workspace: Optional[Path]) -> Tuple[bool, str]:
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


def _validate_step_output_schema(output: Any, required_schema: Sequence[str]) -> Dict[str, Any]:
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


def _is_policy_blocked(policy: Optional[Dict[str, Any]]) -> Tuple[bool, str]:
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


class WorkflowEngine:
    """Durable engine for structured Concile group workflows, independent verification, and handovers."""

    def __init__(
        self,
        event_log: EventLog,
        ledger: ExecutionLedger,
        *,
        enabled: bool = True,
        resolve_workspace: Optional[Callable[[dict, dict], tuple]] = None,
    ) -> None:
        self.resolve_workspace = resolve_workspace
        self.log = event_log
        self.ledger = ledger
        self._enabled = bool(enabled)
        ensure_workflow_schema(self.log)

    # ------------------------------------------------------------------ feature flag / rollback

    @property
    def enabled(self) -> bool:
        return self._enabled

    def is_enabled(self) -> bool:
        return self._enabled

    def set_enabled(self, enabled: bool) -> Dict[str, Any]:
        """Enable or disable starting new workflows (existing workflows remain readable/exportable)."""
        self._enabled = bool(enabled)
        return {"enabled": self._enabled}

    # ------------------------------------------------------------------ row mapping

    @staticmethod
    def _row_to_workflow(row: sqlite3.Row) -> Dict[str, Any]:
        return {
            "workflow_id": str(row["workflow_id"]),
            "driver_run_id": str(row["driver_run_id"] or ""),
            "room_id": str(row["room_id"]),
            "kind": str(row["kind"]),
            "objective": str(row["objective"]),
            "acceptance_criteria": str(row["acceptance_criteria"]),
            "status": str(row["status"]),
            "current_step_index": int(row["current_step_index"] or 0),
            "steps": _safe_json_loads(row["steps_json"], []),
            "artifacts": WorkflowEngine._sanitize_artifacts_for_export(_safe_json_loads(row["artifacts_json"], {})),
            "verifier_seat": str(row["verifier_seat"] or ""),
            "verifier_budget": _safe_json_loads(row["verifier_budget_json"], {}),
            "verifier_result": _safe_json_loads(row["verifier_result_json"], {}),
            "builder_seat": str(row["builder_seat"] or ""),
            "revision": int(row["revision"] or 1),
            "created_at": float(row["created_at"]),
            "updated_at": float(row["updated_at"]),
        }

    # ------------------------------------------------------------------ CRUD & creation

    def start_workflow(
        self,
        room_id: str,
        kind: str,
        objective: str,
        *,
        acceptance_criteria: str = "",
        builder_seat: str = "",
        verifier_seat: str = "",
        budget: Optional[Dict[str, Any]] = None,
        verifier_budget: Optional[Dict[str, Any]] = None,
        steps: Optional[Sequence[Dict[str, Any]]] = None,
        workflow_id: Optional[str] = None,
        goal_id: str = "",
        worker_seats: Sequence[str] = (),
    ) -> Dict[str, Any]:
        """Create and persist a structured workflow with immutable user `objective` and `acceptance_criteria` (D4)."""
        if not self._enabled:
            raise WorkflowDisabledError("WorkflowEngine is disabled; cannot start new workflows.")

        rid = validate_id(room_id, "room_id")
        if not rid:
            raise ValueError("`room_id` is required.")
        clean_kind = str(kind or "").strip().lower()
        if clean_kind not in WORKFLOW_KINDS:
            raise ValueError(
                f"Unsupported workflow kind: {kind!r} (expected one of {', '.join(WORKFLOW_KINDS)})."
            )
        clean_obj = truncate_text(redact_text(str(objective or "").strip()), 16_000)
        if not clean_obj:
            raise ValueError("`objective` must be non-empty.")
        clean_criteria = truncate_text(redact_text(str(acceptance_criteria or "").strip()), 8_000)

        b_seat = normalize_seat_handle(builder_seat) if str(builder_seat or "").strip() else ""
        v_seat = normalize_seat_handle(verifier_seat) if str(verifier_seat or "").strip() else ""
        if b_seat and v_seat and b_seat == v_seat:
            raise ValueError("`verifier_seat` must be independent from `builder_seat`.")

        wf_id = validate_id(workflow_id, "workflow_id") if workflow_id else f"wf_{uuid.uuid4().hex[:10]}"
        assert wf_id is not None

        normalized_steps: List[Dict[str, Any]] = []
        if steps is not None:
            for idx, item in enumerate(steps):
                if not isinstance(item, dict):
                    raise ValueError(f"Step {idx} must be a dict.")
                name = str(item.get("name") or f"step_{idx + 1}").strip()
                title = redact_text(str(item.get("title") or name).strip())[:300]
                role = str(item.get("role") or "builder").strip().lower()
                seat_raw = item.get("seat") or (b_seat if role == "builder" else "")
                seat_norm = normalize_seat_handle(seat_raw) if str(seat_raw or "").strip() else ""
                req_schema = [str(k) for k in (item.get("required_schema") or []) if str(k).strip()]
                normalized_steps.append(
                    {
                        "index": idx,
                        "name": name,
                        "title": title,
                        "role": role,
                        "seat": seat_norm,
                        "status": "pending",
                        "required_schema": req_schema,
                        "output": None,
                        "partial_output": None,
                        "error": "",
                        "attempts": 0,
                        "started_at": None,
                        "completed_at": None,
                    }
                )
        else:
            workers = [normalize_seat_handle(s) for s in (worker_seats or []) if str(s or "").strip()] or [b_seat]
            for idx, (name, title, role) in enumerate(_DEFAULT_STEP_TEMPLATES[clean_kind]):
                normalized_steps.append(
                    {
                        "index": idx,
                        "name": name,
                        "title": title,
                        "role": role,
                        "seat": workers[idx % len(workers)] if role == "builder" else "",
                        "status": "pending",
                        "required_schema": [],
                        "output": None,
                        "partial_output": None,
                        "error": "",
                        "attempts": 0,
                        "started_at": None,
                        "completed_at": None,
                    }
                )

        if not normalized_steps:
            raise ValueError("Workflow must contain at least one step.")

        v_budget = _normalize_budget(verifier_budget or {"max_seconds": 300})
        artifacts: Dict[str, Any] = {
            "budget": _normalize_budget(budget),
            "step_outputs": {},
            "evidence": [],
            "claims": [],
            "handovers": {},
        }

        now = time.time()
        with self.log._write() as conn:
            if goal_id:
                g = conn.execute("SELECT * FROM goals WHERE goal_id = ? AND room_id = ?", (goal_id, rid)).fetchone()
                if (not g or g["status"] not in ("created", "paused") or g["seat_handle"] != b_seat
                        or g["objective"] != clean_obj or g["acceptance_criteria"] != clean_criteria):
                    raise WorkflowError("Workflow and goal must share the same inactive owner and user contract.")
                artifacts["goal_binding"] = {"goal_id": goal_id, "revision": int(g["revision"]), "seat": b_seat}
            conn.execute(
                """
                INSERT INTO workflows (
                    workflow_id, room_id, kind, objective, acceptance_criteria,
                    status, current_step_index, steps_json, artifacts_json,
                    verifier_seat, verifier_budget_json, verifier_result_json,
                    builder_seat, revision, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, 'created', 0, ?, ?, ?, ?, '{}', ?, 1, ?, ?)
                """,
                (
                    wf_id,
                    rid,
                    clean_kind,
                    clean_obj,
                    clean_criteria,
                    json.dumps(redact_nested(normalized_steps), ensure_ascii=False),
                    json.dumps(redact_nested(artifacts), ensure_ascii=False),
                    v_seat,
                    json.dumps(v_budget, ensure_ascii=False),
                    b_seat,
                    now,
                    now,
                ),
            )
            row = conn.execute("SELECT * FROM workflows WHERE workflow_id = ?", (wf_id,)).fetchone()
        return self._row_to_workflow(row)

    def get_workflow(self, workflow_id: str) -> Optional[Dict[str, Any]]:
        wf_id = validate_id(workflow_id, "workflow_id")
        if not wf_id:
            return None
        with self.log._read() as conn:
            row = conn.execute("SELECT * FROM workflows WHERE workflow_id = ?", (wf_id,)).fetchone()
        return self._row_to_workflow(row) if row else None

    def list_workflows(
        self,
        room_id: Optional[str] = None,
        *,
        status: Optional[str] = None,
        limit: Optional[int] = 50,
        open_only: bool = False,
    ) -> List[Dict[str, Any]]:
        clauses: List[str] = []
        params: List[Any] = []
        if room_id:
            rid = validate_id(room_id, "room_id")
            if not rid:
                return []
            clauses.append("room_id = ?")
            params.append(rid)
        if status:
            st = str(status).strip().lower()
            if st not in VALID_WORKFLOW_STATUSES:
                raise ValueError(f"Invalid workflow status filter: {status!r}")
            clauses.append("status = ?")
            params.append(st)
        if open_only:
            placeholders = ",".join("?" for _ in TERMINAL_WORKFLOW_STATUSES)
            clauses.append(f"status NOT IN ({placeholders})")
            params.extend(sorted(TERMINAL_WORKFLOW_STATUSES))
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        query = f"SELECT * FROM workflows {where} ORDER BY updated_at DESC, workflow_id"
        if limit is not None:
            query += " LIMIT ?"
            params.append(max(1, min(int(limit), 200)))
        with self.log._read() as conn:
            rows = conn.execute(query, params).fetchall()
        return [self._row_to_workflow(r) for r in rows]

    @contextmanager
    def _write_revision(self, expected):
        with self.log._write() as conn:
            self._assert_revision(conn, expected)
            yield conn

    @staticmethod
    def _assert_revision(conn, expected):
        row = conn.execute("SELECT revision FROM workflows WHERE workflow_id = ?", (expected["workflow_id"],)).fetchone()
        if not row or int(row[0]) != expected["revision"]:
            raise WorkflowError("Workflow changed while the operation was in progress.")

    def claim_driver(self, workflow_id, run_id):
        with self.log._write() as conn:
            row = conn.execute(
                "SELECT w.status, r.status AS run_status FROM workflows w LEFT JOIN runs r ON r.run_id = w.driver_run_id WHERE w.workflow_id = ?",
                (workflow_id,),
            ).fetchone()
            if not row or row["status"] in TERMINAL_WORKFLOW_STATUSES or row["status"] == "needs_handover":
                raise WorkflowError("Workflow cannot be executed in its current state.")
            if row["run_status"] == "running":
                raise WorkflowError("Workflow already has an active run.")
            conn.execute("UPDATE workflows SET driver_run_id = ?, revision = revision + 1 WHERE workflow_id = ?", (run_id, workflow_id))

    def pause_workflow(self, workflow_id: str, *, reason: str = "") -> Dict[str, Any]:
        wf = self.get_workflow(workflow_id)
        if wf is None:
            raise ValueError(f"Unknown workflow_id: {workflow_id}")
        if wf["status"] in TERMINAL_WORKFLOW_STATUSES:
            raise WorkflowError(f"Cannot pause terminal workflow {workflow_id!r} (status={wf['status']!r}).")
        artifacts = dict(wf["artifacts"])
        if reason:
            artifacts["pause_reason"] = redact_text(str(reason))[:500]
        now = time.time()
        with self._write_revision(wf) as conn:
            conn.execute(
                """
                UPDATE workflows
                SET status = 'paused', artifacts_json = ?, revision = revision + 1, updated_at = ?
                WHERE workflow_id = ?
                """,
                (json.dumps(redact_nested(artifacts), ensure_ascii=False), now, wf["workflow_id"]),
            )
            row = conn.execute("SELECT * FROM workflows WHERE workflow_id = ?", (wf["workflow_id"],)).fetchone()
        return self._row_to_workflow(row)

    def cancel_workflow(self, workflow_id: str, *, reason: str = "") -> Dict[str, Any]:
        wf = self.get_workflow(workflow_id)
        if wf is None:
            raise ValueError(f"Unknown workflow_id: {workflow_id}")
        if wf["status"] in TERMINAL_WORKFLOW_STATUSES:
            raise WorkflowError("Terminal workflows cannot be cancelled.")
        artifacts = dict(wf["artifacts"])
        if reason:
            artifacts["cancel_reason"] = redact_text(str(reason))[:500]
        now = time.time()
        with self._write_revision(wf) as conn:
            conn.execute(
                """
                UPDATE workflows
                SET status = 'cancelled', artifacts_json = ?, revision = revision + 1, updated_at = ?
                WHERE workflow_id = ?
                """,
                (json.dumps(redact_nested(artifacts), ensure_ascii=False), now, wf["workflow_id"]),
            )
            row = conn.execute("SELECT * FROM workflows WHERE workflow_id = ?", (wf["workflow_id"],)).fetchone()
        return self._row_to_workflow(row)

    # ------------------------------------------------------------------ step execution & resume

    def step_workflow(
        self,
        workflow_id: str,
        *,
        execute_step_fn: Callable[[Dict[str, Any], Dict[str, Any]], Any],
        required_schema: Optional[Sequence[str]] = None,
        expected_revision: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Run the next pending/interrupted step and persist output cleanly.

        Supports clean mid-workflow interruption and resuming from the exact interrupted
        step without repeating already-completed steps. Never mutates `objective` or
        `acceptance_criteria` (D4).
        """
        wf = self.get_workflow(workflow_id)
        if wf is None:
            raise ValueError(f"Unknown workflow_id: {workflow_id}")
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
            now = time.time()
            next_status = wf["status"] if wf["status"] in ("verifying", "rejected") else "verifying"
            with self._write_revision(wf) as conn:
                conn.execute(
                    """
                    UPDATE workflows
                    SET current_step_index = ?, status = ?, revision = revision + 1, updated_at = ?
                    WHERE workflow_id = ?
                    """,
                    (idx, next_status, now, wf["workflow_id"]),
                )
                row = conn.execute("SELECT * FROM workflows WHERE workflow_id = ?", (wf["workflow_id"],)).fetchone()
            return self._row_to_workflow(row)

        step = dict(steps[idx])
        now = time.time()
        step["status"] = "running"
        step["attempts"] = int(step.get("attempts") or 0) + 1
        step["started_at"] = now
        step["error"] = ""
        steps[idx] = step

        # Persist running state BEFORE executing callback so crashes/interrupts leave exact step index.
        with self._write_revision(wf) as conn:
            conn.execute(
                """
                UPDATE workflows
                SET status = 'running', current_step_index = ?, steps_json = ?,
                    revision = revision + 1, updated_at = ?
                WHERE workflow_id = ?
                """,
                (idx, json.dumps(redact_nested(steps), ensure_ascii=False), now, wf["workflow_id"]),
            )
            running_row = conn.execute("SELECT * FROM workflows WHERE workflow_id = ?", (wf["workflow_id"],)).fetchone()
        running_wf = self._row_to_workflow(running_row)

        t0 = time.monotonic()
        try:
            raw_output = execute_step_fn(running_wf, dict(step))
        except (InterruptedError, TimeoutError, TurnCancelledError, TurnTimeoutError) as exc:
            step["status"] = "interrupted"
            step["error"] = redact_text(str(exc))[:800]
            partial = getattr(exc, "partial_text", None)
            if partial:
                step["partial_output"] = redact_text(str(partial))[:4000]
            steps[idx] = step
            with self._write_revision(running_wf) as conn:
                conn.execute(
                    """
                    UPDATE workflows
                    SET status = 'paused', current_step_index = ?, steps_json = ?,
                        revision = revision + 1, updated_at = ?
                    WHERE workflow_id = ?
                    """,
                    (idx, json.dumps(redact_nested(steps), ensure_ascii=False), time.time(), wf["workflow_id"]),
                )
                row = conn.execute("SELECT * FROM workflows WHERE workflow_id = ?", (wf["workflow_id"],)).fetchone()
            return self._row_to_workflow(row)
        except Exception as exc:
            step["status"] = "failed"
            step["error"] = redact_text(str(exc))[:800]
            steps[idx] = step
            with self._write_revision(running_wf) as conn:
                conn.execute(
                    """
                    UPDATE workflows
                    SET status = 'failed', current_step_index = ?, steps_json = ?,
                        revision = revision + 1, updated_at = ?
                    WHERE workflow_id = ?
                    """,
                    (idx, json.dumps(redact_nested(steps), ensure_ascii=False), time.time(), wf["workflow_id"]),
                )
            raise

        elapsed_s = max(0.0, time.monotonic() - t0)

        # Clean cooperative interruption signal from callback
        if isinstance(raw_output, dict) and (
            raw_output.get("interrupted") is True or str(raw_output.get("status") or "").lower() == "interrupted"
        ):
            step["status"] = "interrupted"
            step["partial_output"] = redact_nested(raw_output.get("partial_output") or raw_output)
            step["error"] = redact_text(str(raw_output.get("reason") or "Step interrupted"))[:800]
            steps[idx] = step
            with self._write_revision(running_wf) as conn:
                conn.execute(
                    """
                    UPDATE workflows
                    SET status = 'paused', current_step_index = ?, steps_json = ?,
                        revision = revision + 1, updated_at = ?
                    WHERE workflow_id = ?
                    """,
                    (idx, json.dumps(redact_nested(steps), ensure_ascii=False), time.time(), wf["workflow_id"]),
                )
                row = conn.execute("SELECT * FROM workflows WHERE workflow_id = ?", (wf["workflow_id"],)).fetchone()
            return self._row_to_workflow(row)

        # Validate structured JSON schema when requested
        schema_keys = list(required_schema) if required_schema is not None else list(step.get("required_schema") or [])
        if schema_keys:
            try:
                validated = _validate_step_output_schema(raw_output, schema_keys)
            except WorkflowSchemaError as exc:
                step["status"] = "failed"
                step["error"] = redact_text(str(exc))[:800]
                steps[idx] = step
                with self._write_revision(running_wf) as conn:
                    conn.execute(
                        """
                        UPDATE workflows
                        SET status = 'failed', current_step_index = ?, steps_json = ?,
                            revision = revision + 1, updated_at = ?
                        WHERE workflow_id = ?
                        """,
                        (idx, json.dumps(redact_nested(steps), ensure_ascii=False), time.time(), wf["workflow_id"]),
                    )
                raise
            normalized_output: Any = validated
        else:
            if isinstance(raw_output, str):
                normalized_output = {"summary": redact_text(raw_output)}
            elif isinstance(raw_output, dict):
                normalized_output = dict(raw_output)
            else:
                normalized_output = {"result": raw_output}

        # Strip D4 immutable fields from step output records just in case
        if isinstance(normalized_output, dict):
            sanitized_output = {
                k: v for k, v in normalized_output.items() if k not in _D4_FORBIDDEN_OVERRIDE_KEYS
            }
        else:
            sanitized_output = normalized_output

        redacted_output = redact_nested(sanitized_output)
        step["output"] = redacted_output
        step["status"] = "completed"
        step["completed_at"] = time.time()
        steps[idx] = step

        artifacts = dict(running_wf["artifacts"])
        step_outputs = dict(artifacts.get("step_outputs") or {})
        step_outputs[str(step["name"])] = redacted_output
        artifacts["step_outputs"] = step_outputs

        if isinstance(redacted_output, dict):
            ev_list = list(artifacts.get("evidence") or [])
            if isinstance(redacted_output.get("evidence"), list):
                ev_list.extend(redacted_output["evidence"])
            artifacts["evidence"] = ev_list

            claims_list = list(artifacts.get("claims") or [])
            if isinstance(redacted_output.get("claims"), list):
                claims_list.extend(redacted_output["claims"])
            artifacts["claims"] = claims_list

            usage = redacted_output.get("usage") if isinstance(redacted_output.get("usage"), dict) else {}
            bud = _normalize_budget(artifacts.get("budget"))
            bud["used_tokens"] += max(0, int(usage.get("tokens") or 0))
            bud["used_usd"] += max(0.0, float(usage.get("usd") or 0.0))
            bud["used_seconds"] += max(0.0, float(usage.get("seconds") or elapsed_s))
            artifacts["budget"] = bud

        next_idx = idx + 1
        while next_idx < len(steps) and steps[next_idx].get("status") == "completed":
            next_idx += 1
        next_status = "verifying" if next_idx >= len(steps) else "running"

        # NOTE (D4): SQL UPDATE intentionally NEVER touches `objective` or `acceptance_criteria`.
        with self._write_revision(running_wf) as conn:
            conn.execute(
                """
                UPDATE workflows
                SET status = ?, current_step_index = ?, steps_json = ?, artifacts_json = ?,
                    revision = revision + 1, updated_at = ?
                WHERE workflow_id = ?
                """,
                (
                    next_status,
                    next_idx,
                    json.dumps(redact_nested(steps), ensure_ascii=False),
                    json.dumps(redact_nested(artifacts), ensure_ascii=False),
                    time.time(),
                    wf["workflow_id"],
                ),
            )
            row = conn.execute("SELECT * FROM workflows WHERE workflow_id = ?", (wf["workflow_id"],)).fetchone()
        return self._row_to_workflow(row)

    def resume_workflow(
        self,
        workflow_id: str,
        *,
        execute_step_fn: Callable[[Dict[str, Any], Dict[str, Any]], Any],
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

    def drive(self, workflow_id, run_id, execute_turn, *, verifier_seat="", verify_only=False):
        """Advance the durable cursor using only real seat results from this run."""
        wf = self.get_workflow(workflow_id)
        if not wf or wf["driver_run_id"] != run_id:
            raise WorkflowError("Workflow run ownership changed.")

        def build(current, step):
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
        title: str = "Address verifier counter-findings with concrete evidence",
        seat: Optional[str] = None,
        required_schema: Optional[Sequence[str]] = None,
    ) -> Dict[str, Any]:
        """Append a remediation step (e.g. after verifier rejection) so builder can address counter-findings."""
        wf = self.get_workflow(workflow_id)
        if wf is None:
            raise ValueError(f"Unknown workflow_id: {workflow_id}")
        if wf["status"] in TERMINAL_WORKFLOW_STATUSES:
            raise WorkflowError(f"Cannot reopen terminal workflow {workflow_id!r} (status={wf['status']!r}).")
        steps = list(wf["steps"])
        new_idx = len(steps)
        seat_norm = normalize_seat_handle(seat) if str(seat or "").strip() else wf["builder_seat"]
        failed_steps = wf["verifier_result"].get("evidence_audit", {}).get("failed_step_indices", [])
        targets = failed_steps if wf["status"] == "rejected" and failed_steps else [None]
        for target in targets:
            index = len(steps)
            step = {
                "index": index,
                "name": str(name or "remediate").strip(),
                "title": redact_text(str(title or name).strip())[:300],
                "role": "builder",
                "seat": seat_norm,
                "status": "pending",
                "required_schema": [str(k) for k in (required_schema or []) if str(k).strip()],
                "output": None,
                "partial_output": None,
                "error": "",
                "attempts": 0,
                "started_at": None,
                "completed_at": None,
            }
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
        with self._write_revision(wf) as conn:
            conn.execute(
                """
                UPDATE workflows
                SET status = 'running', current_step_index = ?, steps_json = ?,
                    revision = revision + 1, updated_at = ?
                WHERE workflow_id = ?
                """,
                (new_idx, json.dumps(redact_nested(steps), ensure_ascii=False), time.time(), wf["workflow_id"]),
            )
            row = conn.execute("SELECT * FROM workflows WHERE workflow_id = ?", (wf["workflow_id"],)).fetchone()
        return self._row_to_workflow(row)

    # ------------------------------------------------------------------ independent verifier gate (D4)

    def _audit_builder_evidence(self, wf: Dict[str, Any]) -> Dict[str, Any]:
        room = self.log.get_room(wf["room_id"]) or {}
        steps = wf["steps"]
        superseded = {step["replaces_evidence_for"] for step in steps
                      if step["status"] == "completed" and "replaces_evidence_for" in step}
        proofs, failures, failed_indices = [], [], []
        total = 0
        for index, step in enumerate(steps):
            if index in superseded:
                continue
            seat = step.get("seat") or wf["builder_seat"]
            workspace = room.get("workspace_path")
            try:
                if room.get("worktree_enabled"):
                    cfg = next((c for c in room["seat_configs"] if c["handle"] == seat), None)
                    workspace = self.resolve_workspace(room, cfg)[0] if self.resolve_workspace and cfg else ""
                root = Path(workspace).resolve(strict=True) if workspace else None
            except (ValueError, OSError, RuntimeError):
                root = None
            output = step.get("output") or {}
            items = output.get("evidence") if isinstance(output, dict) else None
            found_file = False
            problems = []
            for item in items if isinstance(items, list) else ():
                total += 1
                verified, reason = _check_evidence_item(item, root)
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
        wf = self.get_workflow(workflow_id)
        if wf is None:
            raise ValueError(f"Unknown workflow_id: {workflow_id}")
        if expected_revision is not None and wf["revision"] != expected_revision:
            raise WorkflowError("Workflow changed before verification.")
        if wf["status"] in TERMINAL_WORKFLOW_STATUSES or wf["status"] == "needs_handover":
            raise WorkflowError(f"Workflow cannot be verified while {wf['status']}.")
        if not wf["steps"] or any(step["status"] != "completed" for step in wf["steps"]):
            raise WorkflowError("Independent verification requires all steps to be completed.")

        orig_objective = wf["objective"]
        orig_criteria = wf["acceptance_criteria"]

        eff_v_seat = normalize_seat_handle(verifier_seat) if str(verifier_seat or "").strip() else wf["verifier_seat"]
        if not eff_v_seat:
            raise ValueError("An independent `verifier_seat` is required to run verification.")
        if eff_v_seat in {wf["builder_seat"], *(step["seat"] for step in wf["steps"])}:
            raise ValueError("`verifier_seat` must be independent from `builder_seat`.")

        v_budget = _normalize_budget(wf.get("verifier_budget"))
        pre_err = _check_budget_limits(v_budget, strict_at_limit=True)
        if pre_err is not None:
            raise VerifierBudgetExceededError(pre_err)

        # Persist verifying transition first.
        with self._write_revision(wf) as conn:
            conn.execute(
                """
                UPDATE workflows
                SET status = 'verifying', verifier_seat = ?, revision = revision + 1, updated_at = ?
                WHERE workflow_id = ?
                """,
                (eff_v_seat, time.time(), wf["workflow_id"]),
            )
            verifying_row = conn.execute("SELECT * FROM workflows WHERE workflow_id = ?", (wf["workflow_id"],)).fetchone()
        verifying_wf = self._row_to_workflow(verifying_row)

        evidence_audit = self._audit_builder_evidence(verifying_wf)
        verify_context = {
            "workflow_id": verifying_wf["workflow_id"],
            "room_id": verifying_wf["room_id"],
            "kind": verifying_wf["kind"],
            "objective": orig_objective,
            "acceptance_criteria": orig_criteria,
            "builder_seat": verifying_wf["builder_seat"],
            "verifier_seat": eff_v_seat,
            "steps": verifying_wf["steps"],
            "artifacts": self._sanitize_artifacts_for_export(verifying_wf["artifacts"]),
            "verifier_budget": dict(v_budget),
            "evidence_audit": evidence_audit,
        }

        t0 = time.monotonic()
        try:
            raw_result = execute_verifier_fn(verify_context)
        except Exception as exc:
            interrupted = isinstance(exc, (InterruptedError, TimeoutError, TurnCancelledError, TurnTimeoutError))
            v_budget["used_seconds"] += max(0.0, time.monotonic() - t0)
            result = {"verdict": "interrupted" if interrupted else "failed", "summary": redact_text(str(exc))[:800]}
            with self._write_revision(verifying_wf) as conn:
                conn.execute(
                    "UPDATE workflows SET status = ?, verifier_result_json = ?, verifier_budget_json = ?, "
                    "revision = revision + 1, updated_at = ? WHERE workflow_id = ?",
                    ("paused" if interrupted else "failed", json.dumps(result), json.dumps(v_budget),
                     time.time(), wf["workflow_id"]),
                )
            raise
        elapsed_s = max(0.0, time.monotonic() - t0)

        if isinstance(raw_result, str):
            try:
                raw_result = json.loads(raw_result)
            except ValueError:
                raw_result = {"verdict": "rejected", "summary": raw_result}
        if not isinstance(raw_result, dict):
            raise WorkflowSchemaError(f"Verifier output must be a dict, got {type(raw_result).__name__}.")

        # Account for independent verifier budget usage and enforce caps.
        usage = raw_result.get("usage") if isinstance(raw_result.get("usage"), dict) else {}
        tokens_used = max(0, int(usage.get("tokens") if usage.get("tokens") is not None else (raw_result.get("tokens_used") or 0)))
        usd_used = max(0.0, float(usage.get("usd") if usage.get("usd") is not None else (raw_result.get("cost_usd") or 0.0)))
        rep_seconds = usage.get("seconds") if usage.get("seconds") is not None else raw_result.get("duration_seconds")
        seconds_used = max(elapsed_s, float(rep_seconds)) if rep_seconds is not None else elapsed_s

        v_budget["used_tokens"] += tokens_used
        v_budget["used_usd"] = round(v_budget["used_usd"] + usd_used, 6)
        v_budget["used_seconds"] = round(v_budget["used_seconds"] + seconds_used, 6)

        post_err = _check_budget_limits(v_budget, strict_at_limit=False)
        if post_err is not None:
            budget_result = {
                "verdict": "budget_exceeded",
                "verifier_seat": eff_v_seat,
                "summary": post_err,
                "counter_findings": [
                    {
                        "code": "verifier_budget_exceeded",
                        "severity": "blocking",
                        "message": post_err,
                        "evidence_refs": [],
                    }
                ],
                "evidence_refs": [],
                "verified_at": time.time(),
            }
            with self._write_revision(verifying_wf) as conn:
                conn.execute(
                    """
                    UPDATE workflows
                    SET status = 'paused', verifier_budget_json = ?, verifier_result_json = ?,
                        revision = revision + 1, updated_at = ?
                    WHERE workflow_id = ?
                    """,
                    (
                        json.dumps(v_budget, ensure_ascii=False),
                        json.dumps(redact_nested(budget_result), ensure_ascii=False),
                        time.time(),
                        wf["workflow_id"],
                    ),
                )
            raise VerifierBudgetExceededError(post_err)

        # Hard D4 invariant: detect & block any attempted mutation of objective / acceptance_criteria.
        blocked_override_fields = sorted(k for k in raw_result.keys() if k in _D4_FORBIDDEN_OVERRIDE_KEYS)

        raw_verdict = str(raw_result.get("verdict") or "").strip().lower()
        approved_requested = raw_verdict in ("approved", "approve", "pass", "passed", "accepted")

        counter_findings: List[Dict[str, Any]] = []
        raw_cf = raw_result.get("counter_findings")
        if isinstance(raw_cf, list):
            for item in raw_cf:
                if isinstance(item, dict):
                    counter_findings.append(
                        {
                            "code": str(item.get("code") or "verifier_finding"),
                            "severity": str(item.get("severity") or "blocking"),
                            "message": redact_text(str(item.get("message") or item.get("summary") or "")),
                            "evidence_refs": redact_nested(list(item.get("evidence_refs") or [])),
                        }
                    )
                elif isinstance(item, str) and item.strip():
                    counter_findings.append(
                        {
                            "code": "verifier_finding",
                            "severity": "blocking",
                            "message": redact_text(item.strip()),
                            "evidence_refs": [],
                        }
                    )

        evidence_refs = redact_nested(list(raw_result.get("evidence_refs") or []))
        if not evidence_refs and evidence_audit["valid_proofs"]:
            evidence_refs = redact_nested(list(evidence_audit["valid_proofs"]))

        if not evidence_audit["has_concrete_evidence"]:
            approved_requested = False
            has_missing_ev = any(cf.get("code") == "missing_concrete_evidence" for cf in counter_findings)
            if not has_missing_ev:
                counter_findings.insert(
                    0,
                    {
                        "code": "missing_concrete_evidence",
                        "severity": "blocking",
                        "message": (
                            "Each builder step needs a verifiable workspace file and all declared files must resolve."
                        ),
                        "evidence_refs": redact_nested(
                            [f"Step {r['step_index'] + 1} ({r['step']}): {r['reason']}"
                             for r in evidence_audit["rejected_items"]]
                        ),
                    },
                )

        if approved_requested and not any(f["severity"] == "blocking" for f in counter_findings):
            final_verdict = "approved"
            final_status = "completed"
        else:
            final_verdict = "rejected"
            final_status = "rejected"
            if not counter_findings:
                counter_findings.append(
                    {
                        "code": "verifier_rejected",
                        "severity": "blocking",
                        "message": redact_text(
                            str(raw_result.get("summary") or "Independent verifier rejected workflow output.")
                        ),
                        "evidence_refs": evidence_refs,
                    }
                )

        verifier_result = {
            "verdict": final_verdict,
            "verifier_seat": eff_v_seat,
            "builder_seat": verifying_wf["builder_seat"],
            "returned_to_builder": final_verdict == "rejected",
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
            conn.execute(
                """
                UPDATE workflows
                SET status = ?, verifier_seat = ?, verifier_budget_json = ?,
                    verifier_result_json = ?, revision = revision + 1, updated_at = ?
                WHERE workflow_id = ?
                """,
                (
                    final_status,
                    eff_v_seat,
                    json.dumps(v_budget, ensure_ascii=False),
                    json.dumps(redact_nested(verifier_result), ensure_ascii=False),
                    time.time(),
                    wf["workflow_id"],
                ),
            )
            row = conn.execute("SELECT * FROM workflows WHERE workflow_id = ?", (wf["workflow_id"],)).fetchone()

        updated = self._row_to_workflow(row)
        # Explicit D4 post-condition (a real check: `assert` would be stripped under `python -O`).
        if updated["objective"] != orig_objective:
            raise WorkflowError("D4 invariant violated: objective mutated!")
        if updated["acceptance_criteria"] != orig_criteria:
            raise WorkflowError("D4 invariant violated: acceptance_criteria mutated!")
        return updated

    # ------------------------------------------------------------------ provider handover (confirmed)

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
        ttl_seconds: float = 1800.0,
    ) -> Dict[str, Any]:
        """Create a `handover_confirm` pending interaction in `ExecutionLedger`.

        - Refuses immediately (`HandoverPolicyError`) if `target_policy` is blocked/unavailable.
        - Binds `goal_id`, `goal_revision`, `objective`, `open_step`, `diff_ref`, `test_evidence`,
          `remaining_budget`, `source_seat`, `target_seat`, `target_provider`, and `target_policy`.
        - Does NOT emit or expose `workspace_payload` until explicit user confirmation!
        """
        wf = self.get_workflow(workflow_id)
        if wf is None:
            raise ValueError(f"Unknown workflow_id: {workflow_id}")

        blocked, block_reason = _is_policy_blocked(target_policy)
        if blocked:
            raise HandoverPolicyError(f"Cannot create provider handover: {block_reason}")

        gid = validate_id(goal_id, "goal_id")
        if not gid:
            raise ValueError("`goal_id` is required.")
        goal = self.ledger.get_goal(gid)
        if goal is None:
            raise ValueError(f"Unknown goal_id: {gid}")
        if str(goal["room_id"]) != wf["room_id"]:
            raise PermissionError(f"Goal {gid!r} does not belong to workflow room {wf['room_id']!r}.")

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
        steps = wf.get("steps") or []
        idx = int(wf.get("current_step_index") or 0)
        if 0 <= idx < len(steps):
            s = steps[idx]
            open_step = {
                "index": idx,
                "name": str(s.get("name") or ""),
                "title": str(s.get("title") or ""),
                "status": str(s.get("status") or "pending"),
            }
        else:
            open_step = {"index": idx, "name": "verification", "title": "Final verification", "status": wf["status"]}

        # Keep diff_ref compact (summary/hash/stats only — NEVER raw workspace file bodies).
        if isinstance(diff_ref, str):
            raw_diff: Dict[str, Any] = {
                "summary": diff_ref,
                "patch_sha256": diff_ref.strip() if len(diff_ref.strip()) == 64 else "",
            }
        elif isinstance(diff_ref, dict):
            raw_diff = diff_ref
        else:
            raw_diff = {}
        compact_diff_ref = redact_nested(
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

        # Compute remaining budget from goal if not explicitly provided.
        if remaining_budget is not None:
            rem_budget = redact_nested(dict(remaining_budget))
        else:
            rem_budget = {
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

        compact_test_ev = redact_nested(test_evidence if test_evidence is not None else {})

        # Pending interaction payload is strictly review metadata (never emits workspace_payload!).
        interaction_payload = {
            "workflow_id": wf["workflow_id"],
            "goal_id": gid,
            "goal_revision": goal_revision,
            "objective": wf["objective"],
            "open_step": open_step,
            "diff_ref": compact_diff_ref,
            "test_evidence": compact_test_ev,
            "remaining_budget": rem_budget,
            "source_seat": src_seat,
            "target_seat": tgt_seat,
            "target_provider": tgt_provider,
            "target_policy": clean_target_policy,
        }
        interaction_scope = {
            "workflow_id": wf["workflow_id"],
            "goal_id": gid,
            "goal_revision": goal_revision,
            "policy_hash": policy_hash,
            "effective_access_mode": effective_mode,
            "source_seat": src_seat,
            "target_seat": tgt_seat,
            "target_provider": tgt_provider,
            "allowed_decisions": ["approve", "deny", "cancel"],
        }

        def stage(conn, iid):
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
                "goal_id": gid,
                "goal_revision": goal_revision,
                "source_seat": src_seat,
                "target_seat": tgt_seat,
                "target_provider": tgt_provider,
                "target_policy": clean_target_policy,
                "open_step": open_step,
                "diff_ref": compact_diff_ref,
                "test_evidence": compact_test_ev,
                "remaining_budget": rem_budget,
            }
            artifacts["handovers"] = handovers
            artifacts["pending_handover_id"] = iid

            conn.execute("INSERT INTO workflow_handovers VALUES (?, ?)", (
                iid, json.dumps(redact_nested(workspace_payload or {}), ensure_ascii=False),
            ))
            conn.execute(
                """
                UPDATE workflows
                SET status = 'needs_handover', artifacts_json = ?, revision = revision + 1, updated_at = ?
                WHERE workflow_id = ?
                """,
                (json.dumps(redact_nested(artifacts), ensure_ascii=False), time.time(), wf["workflow_id"]),
            )

        return self.ledger.create_interaction(
            room_id=wf["room_id"],
            seat_handle=tgt_seat,
            kind="handover_confirm",
            payload=interaction_payload,
            scope=interaction_scope,
            goal_id=gid,
            ttl_seconds=ttl_seconds,
            apply_in_transaction=stage,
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
        if clean_dec not in ("approve", "deny", "cancel"):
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
                blocked, reason = _is_policy_blocked(live_target_policy)
                if blocked:
                    raise HandoverPolicyError(f"Target policy became blocked/unavailable before handover: {reason}")
                if live_target_policy.get("policy_hash"):
                    live_hash = str(live_target_policy["policy_hash"]).strip()

            if live_hash is not None and str(live_hash) != bound_policy_hash:
                raise StaleInteractionError(
                    f"Target policy_hash drifted ({bound_policy_hash!r} -> {live_hash!r}); re-confirmation required."
                )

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
            next_status = "running"
            next_builder = str(scope.get("target_seat") or wf["builder_seat"])
        else:
            rec["authorized"] = False
            rec["denied_at"] = now
            rec["decision"] = clean_dec
            # Wipe staged workspace payload on deny/cancel!
            rec.pop("_staged_workspace_payload", None)
            next_status = "paused"
            next_builder = wf["builder_seat"]
        handovers[interaction_id] = rec
        artifacts["handovers"] = handovers
        if artifacts.get("pending_handover_id") == interaction_id:
            artifacts["pending_handover_id"] = ""

        def apply_handover(conn):
            self._assert_revision(conn, wf)
            if clean_dec == "approve":
                policy = refresh_policy() if refresh_policy else live_target_policy
                blocked, reason = _is_policy_blocked(policy)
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
                conn.execute("UPDATE workflows SET steps_json = ? WHERE workflow_id = ?", (json.dumps(steps, ensure_ascii=False), wf_id))
            else:
                conn.execute("DELETE FROM workflow_handovers WHERE interaction_id = ?", (interaction_id,))
            conn.execute(
                """
                UPDATE workflows
                SET status = ?, builder_seat = ?, artifacts_json = ?,
                    revision = revision + 1, updated_at = ?
                WHERE workflow_id = ?
                """,
                (
                    next_status,
                    next_builder,
                    json.dumps(redact_nested(artifacts), ensure_ascii=False),
                    now,
                    wf["workflow_id"],
                ),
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
            blocked, reason = _is_policy_blocked(live_target_policy)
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
                "workspace_payload": _safe_json_loads(staged[0], {}) if staged else {},
                "confirmed_at": rec.get("confirmed_at"),
            }
        )

    # ------------------------------------------------------------------ export (always readable on rollback)

    @staticmethod
    def _sanitize_artifacts_for_export(artifacts: Dict[str, Any]) -> Dict[str, Any]:
        """Strip sealed/unconfirmed staged handover workspace payloads before exporting."""
        clean = dict(artifacts or {})
        raw_handovers = clean.get("handovers")
        if isinstance(raw_handovers, dict):
            safe_handovers: Dict[str, Any] = {}
            for iid, rec in raw_handovers.items():
                if not isinstance(rec, dict):
                    continue
                entry = {k: v for k, v in rec.items() if k != "_staged_workspace_payload"}
                safe_handovers[iid] = entry
            clean["handovers"] = safe_handovers
        return clean

    def export_workflow(self, workflow_id: str) -> Dict[str, Any]:
        """Export durable workflow state (remains readable even after `set_enabled(False)` rollback)."""
        wf = self.get_workflow(workflow_id)
        if wf is None:
            raise ValueError(f"Unknown workflow_id: {workflow_id}")
        return redact_nested(
            {
                "workflow_id": wf["workflow_id"],
                "room_id": wf["room_id"],
                "kind": wf["kind"],
                "objective": wf["objective"],
                "acceptance_criteria": wf["acceptance_criteria"],
                "status": wf["status"],
                "current_step_index": wf["current_step_index"],
                "steps": wf["steps"],
                "artifacts": self._sanitize_artifacts_for_export(wf["artifacts"]),
                "verifier_seat": wf["verifier_seat"],
                "verifier_budget": wf["verifier_budget"],
                "verifier_result": wf["verifier_result"],
                "builder_seat": wf["builder_seat"],
                "revision": wf["revision"],
                "created_at": wf["created_at"],
                "updated_at": wf["updated_at"],
                "exported_at": time.time(),
                "engine_enabled": self._enabled,
            }
        )
