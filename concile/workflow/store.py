"""Persistence of durable workflows: the `workflows` rows, status transitions, CRUD, export and rollback.

The schema of `workflows` / `workflow_handovers` is owned by the `concile.db_schema` migrations; writes go through
`EventLog`'s `BEGIN IMMEDIATE` WAL transactions. Every status write is validated against the workflow state machine
(`ALLOWED_TRANSITIONS[workflow]` in `concile.ledger_common`, `next_status`), and every read-modify-write runs under
the optimistic revision check (`_write_revision`). Hard D4 invariant: no write ever touches the user-authored
`objective` or `acceptance_criteria` after creation.

Rollback (`set_enabled(False)`) disables starting new workflows while existing workflows stay readable and
exportable via `export_workflow(workflow_id)`.
"""

from __future__ import annotations

import json
import sqlite3
import time
import uuid
from contextlib import contextmanager
from typing import Any, Callable, Dict, Iterator, List, Mapping, Optional, Sequence, Union

from concile.event_log import EventLog
from concile.execution_ledger import ExecutionLedger
from concile.ledger_common import (
    TERMINAL_WORKFLOW_STATUSES,
    VALID_WORKFLOW_STATUSES,
    StatusEntity,
    WorkflowStatus,
    transition,
)
from concile.redaction import normalize_seat_handle, redact_nested, redact_text, truncate_text, validate_id
from concile.workflow import kinds

__all__ = [
    "D4_FORBIDDEN_OVERRIDE_KEYS",
    "TERMINAL_WORKFLOW_STATUSES",
    "VALID_WORKFLOW_STATUSES",
    "WorkflowDisabledError",
    "WorkflowError",
    "WorkflowSchemaError",
    "WorkflowStore",
]

# Keys a step or verifier output may carry that would rewrite the user contract (Hard D4): stripped or blocked.
D4_FORBIDDEN_OVERRIDE_KEYS = frozenset({
    "objective",
    "acceptance_criteria",
    "override_criteria",
    "new_objective",
    "new_acceptance_criteria",
    "updated_objective",
    "updated_acceptance_criteria",
})


class WorkflowError(RuntimeError):
    """Base error for workflow lifecycle and execution violations."""


class WorkflowDisabledError(WorkflowError):
    """Raised when attempting to start a new workflow while WorkflowEngine is disabled."""


class WorkflowSchemaError(ValueError):
    """Raised when a workflow step output fails required structured JSON schema validation."""


def next_status(wf: Dict[str, Any], new: Union[str, WorkflowStatus]) -> str:
    """Validate the status write `wf -> new` against `ALLOWED_TRANSITIONS[workflow]`."""
    return transition(StatusEntity.WORKFLOW, wf["status"], new, subject=str(wf["workflow_id"]))


def safe_json_loads(raw: Any, default: Any) -> Any:
    try:
        parsed = json.loads(raw) if isinstance(raw, str) and raw else default
        return parsed if isinstance(parsed, type(default)) else default
    except (TypeError, ValueError):
        return default


def dumps_redacted(value: Any) -> str:
    """The stored JSON of a redacted steps/artifacts/result value."""
    return json.dumps(redact_nested(value), ensure_ascii=False)


def normalize_budget(raw: Optional[Dict[str, Any]]) -> Dict[str, Any]:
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


def new_step(index: int, name: str, title: str, role: str, seat: str, required_schema: List[str]) -> Dict[str, Any]:
    """A fresh pending step record (the key order is the stored `steps_json` layout)."""
    return {
        "index": index,
        "name": name,
        "title": title,
        "role": role,
        "seat": seat,
        "status": "pending",
        "required_schema": required_schema,
        "output": None,
        "partial_output": None,
        "error": "",
        "attempts": 0,
        "started_at": None,
        "completed_at": None,
    }


def sanitize_artifacts_for_export(artifacts: Dict[str, Any]) -> Dict[str, Any]:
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


def row_to_workflow(row: sqlite3.Row) -> Dict[str, Any]:
    return {
        "workflow_id": str(row["workflow_id"]),
        "driver_run_id": str(row["driver_run_id"] or ""),
        "room_id": str(row["room_id"]),
        "kind": str(row["kind"]),
        "objective": str(row["objective"]),
        "acceptance_criteria": str(row["acceptance_criteria"]),
        "status": str(row["status"]),
        "current_step_index": int(row["current_step_index"] or 0),
        "steps": safe_json_loads(row["steps_json"], []),
        "artifacts": sanitize_artifacts_for_export(safe_json_loads(row["artifacts_json"], {})),
        "verifier_seat": str(row["verifier_seat"] or ""),
        "verifier_budget": safe_json_loads(row["verifier_budget_json"], {}),
        "verifier_result": safe_json_loads(row["verifier_result_json"], {}),
        "builder_seat": str(row["builder_seat"] or ""),
        "revision": int(row["revision"] or 1),
        "created_at": float(row["created_at"]),
        "updated_at": float(row["updated_at"]),
    }


def update_workflow(conn: sqlite3.Connection, workflow_id: str, columns: Mapping[str, Any], *,
                    updated_at: float) -> None:
    """Write `columns` of one workflow row and bump its revision (D4: callers never pass the user contract)."""
    assignments = "".join(f"{name} = ?, " for name in columns)
    conn.execute(f"UPDATE workflows SET {assignments}revision = revision + 1, updated_at = ? WHERE workflow_id = ?",
                 (*columns.values(), updated_at, workflow_id))


def select_workflow(conn: sqlite3.Connection, workflow_id: str) -> Dict[str, Any]:
    return row_to_workflow(conn.execute("SELECT * FROM workflows WHERE workflow_id = ?", (workflow_id,)).fetchone())


def _normalize_steps(steps: Optional[Sequence[Dict[str, Any]]], kind: kinds.WorkflowKind, builder: str,
                     worker_seats: Sequence[str]) -> List[Dict[str, Any]]:
    """The caller's explicit steps, else the kind's default steps spread round-robin over the workers."""
    if steps is None:
        workers = [normalize_seat_handle(s) for s in (worker_seats or []) if str(s or "").strip()] or [builder]
        return [new_step(idx, tpl.name, tpl.title, tpl.role,
                         workers[idx % len(workers)] if tpl.role == "builder" else "", [])
                for idx, tpl in enumerate(kind.steps)]
    normalized: List[Dict[str, Any]] = []
    for idx, item in enumerate(steps):
        if not isinstance(item, dict):
            raise ValueError(f"Step {idx} must be a dict.")
        name = str(item.get("name") or f"step_{idx + 1}").strip()
        title = redact_text(str(item.get("title") or name).strip())[:300]
        role = str(item.get("role") or "builder").strip().lower()
        seat_raw = item.get("seat") or (builder if role == "builder" else "")
        seat_norm = normalize_seat_handle(seat_raw) if str(seat_raw or "").strip() else ""
        req_schema = [str(k) for k in (item.get("required_schema") or []) if str(k).strip()]
        normalized.append(new_step(idx, name, title, role, seat_norm, req_schema))
    return normalized


class WorkflowStore:
    """The persistence half of the workflow engine: rows, revisions, status transitions, CRUD and export."""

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
        spec = kinds.get(kind)
        clean_obj = truncate_text(redact_text(str(objective or "").strip()), 16_000)
        if not clean_obj:
            raise ValueError("`objective` must be non-empty.")
        clean_criteria = truncate_text(redact_text(str(acceptance_criteria or "").strip()), 8_000)

        b_seat = normalize_seat_handle(builder_seat) if str(builder_seat or "").strip() else ""
        v_seat = normalize_seat_handle(verifier_seat) if str(verifier_seat or "").strip() else ""
        if b_seat and v_seat and b_seat == v_seat:
            raise ValueError("`verifier_seat` must be independent from `builder_seat`.")

        wf_id = validate_id(workflow_id, "workflow_id") if workflow_id else f"wf_{uuid.uuid4().hex[:10]}"
        if not wf_id:
            raise ValueError("`workflow_id` is invalid.")

        normalized_steps = _normalize_steps(steps, spec, b_seat, worker_seats)
        if not normalized_steps:
            raise ValueError("Workflow must contain at least one step.")

        v_budget = normalize_budget(verifier_budget or dict(spec.verifier.default_budget))
        artifacts: Dict[str, Any] = {
            "budget": normalize_budget(budget),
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
                    spec.name,
                    clean_obj,
                    clean_criteria,
                    dumps_redacted(normalized_steps),
                    dumps_redacted(artifacts),
                    v_seat,
                    json.dumps(v_budget, ensure_ascii=False),
                    b_seat,
                    now,
                    now,
                ),
            )
            return select_workflow(conn, wf_id)

    def get_workflow(self, workflow_id: str) -> Optional[Dict[str, Any]]:
        wf_id = validate_id(workflow_id, "workflow_id")
        if not wf_id:
            return None
        with self.log._read() as conn:
            row = conn.execute("SELECT * FROM workflows WHERE workflow_id = ?", (wf_id,)).fetchone()
        return row_to_workflow(row) if row else None

    def require_workflow(self, workflow_id: str) -> Dict[str, Any]:
        wf = self.get_workflow(workflow_id)
        if wf is None:
            raise ValueError(f"Unknown workflow_id: {workflow_id}")
        return wf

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
        return [row_to_workflow(r) for r in rows]

    @contextmanager
    def _write_revision(self, expected: Dict[str, Any]) -> Iterator[sqlite3.Connection]:
        """A write transaction that first checks `expected` is still the stored revision (optimistic CAS)."""
        with self.log._write() as conn:
            self._assert_revision(conn, expected)
            yield conn

    @staticmethod
    def _assert_revision(conn: sqlite3.Connection, expected: Dict[str, Any]) -> None:
        row = conn.execute("SELECT revision FROM workflows WHERE workflow_id = ?", (expected["workflow_id"],)).fetchone()
        if not row or int(row[0]) != expected["revision"]:
            raise WorkflowError("Workflow changed while the operation was in progress.")

    def claim_driver(self, workflow_id: str, run_id: str) -> None:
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
        wf = self.require_workflow(workflow_id)
        if wf["status"] in TERMINAL_WORKFLOW_STATUSES:
            raise WorkflowError(f"Cannot pause terminal workflow {workflow_id!r} (status={wf['status']!r}).")
        return self._settle_by_user(wf, WorkflowStatus.PAUSED, "pause_reason", reason)

    def cancel_workflow(self, workflow_id: str, *, reason: str = "") -> Dict[str, Any]:
        wf = self.require_workflow(workflow_id)
        if wf["status"] in TERMINAL_WORKFLOW_STATUSES:
            raise WorkflowError("Terminal workflows cannot be cancelled.")
        return self._settle_by_user(wf, WorkflowStatus.CANCELLED, "cancel_reason", reason)

    def _settle_by_user(self, wf: Dict[str, Any], status: WorkflowStatus, reason_key: str,
                        reason: str) -> Dict[str, Any]:
        """Pause or cancel `wf` at the user's request, recording the redacted `reason`."""
        artifacts = dict(wf["artifacts"])
        if reason:
            artifacts[reason_key] = redact_text(str(reason))[:500]
        now = time.time()
        new_status = next_status(wf, status)
        with self._write_revision(wf) as conn:
            update_workflow(conn, wf["workflow_id"], {"status": new_status, "artifacts_json": dumps_redacted(artifacts)},
                            updated_at=now)
            return select_workflow(conn, wf["workflow_id"])

    # ------------------------------------------------------------------ export (always readable on rollback)

    def export_workflow(self, workflow_id: str) -> Dict[str, Any]:
        """Export durable workflow state (remains readable even after `set_enabled(False)` rollback)."""
        wf = self.require_workflow(workflow_id)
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
                "artifacts": sanitize_artifacts_for_export(wf["artifacts"]),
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
