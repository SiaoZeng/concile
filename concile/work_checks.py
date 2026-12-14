"""User-authorized, read-only status observations. Markers never create schedules.

One deterministic schedule per job revision. Bind the permission and target at creation,
recheck at the scheduler gate, under run admission, and after waiting on the seat lock.
A changed or deleted job never grants authority to observe its successor.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from datetime import datetime, timezone
from typing import Any, Dict, Mapping, Optional, Sequence

from concile.cron_expr import ScheduleError
from concile.i18n import keyed_error, t
from concile.ledger_common import OPEN_GOAL_STATUSES
from concile.ledger_work import _ROOM, WorkItemError, _as_item, _get
from concile.providers.instances import spec_from_row
from concile.providers.registry import Instance
from concile.redaction import redact_text

_PREFIX = "sch_check_"
_CHECK_SECONDS = 300


def work_record(log: Any, rid: str, item: Mapping[str, Any]) -> str:
    """Render protected ledger values unchanged. Without an assignee this is a read-only observation."""
    entry = {k: item[k] for k in ("item_id", "revision", "kind", "source", "target", "state", "depends_on",
                                  "due_at", "reference", "summary", "detail")}
    entry["allowed_next"] = []
    if item["kind"] == "job":
        recorded = datetime.fromtimestamp(item["updated_at"], timezone.utc)
        entry["recorded_at_utc"] = recorded.isoformat(timespec="seconds")
    if item["depends_on"]:
        parent = log.get_work_item(rid, item["depends_on"])
        if not parent or parent["state"] != "completed":
            raise keyed_error(WorkItemError, "ledger.work.dependency")
        entry["prerequisite"] = {k: parent[k] for k in ("item_id", "kind", "revision", "state", "reference",
                                                        "summary", "detail")}
    return json.dumps(entry, ensure_ascii=False, separators=(",", ":"))


def check_id(item: Dict[str, Any]) -> str:
    return f"{_PREFIX}{item['item_id']}_{item['revision']}"


def check_statuses(log: Any, room_id: str, items: Sequence[Dict[str, Any]]) -> Dict[str, str]:
    """Look up only the visible jobs. A timer can fall outside the schedule tab's history window."""
    ids = [check_id(item) for item in items if item["kind"] == "job"]
    if not ids:
        return {}
    with log._read() as conn:
        rows = conn.execute(
            "SELECT schedule_id, status FROM schedules WHERE room_id=? AND schedule_id IN ("
            + ",".join("?" for _ in ids) + ")", (room_id, *ids),
        )
        return {row["schedule_id"]: row["status"] for row in rows}


def is_work_check(sched: Dict[str, Any]) -> bool:
    return str(sched.get("schedule_id") or "").startswith(_PREFIX)


def check_eligible(item: Dict[str, Any], policy: Dict[str, Any], *, future: bool = True,
                   immediate: bool = False) -> bool:
    if item["kind"] != "job" or item["target"] == "user":
        return False
    due = item["due_at"]
    if immediate:
        if due and due > time.time():
            return False
    elif not due or (future and due <= time.time()):
        return False
    running = item["state"] == "running"
    return bool(
        (item["state"] in ("pending", "waiting") or (running and immediate))
        and ("waiting" if running else "running") in item["allowed_next"]
        and policy.get("configured_access_mode") == policy.get("effective_access_mode") == "read-only"
        and not policy.get("blocked") and policy.get("enforceable") and policy.get("blocks_file_writes")
        and policy.get("blocks_shell") and policy.get("blocks_mcp_mutations")
    )


def _denied() -> WorkItemError:
    return keyed_error(WorkItemError, "ledger.work.check_denied")


def _binding(conn: sqlite3.Connection, log: Any, instances: Any, rid: str, iid: str, prompt: str, *,
             future: bool, immediate_at: Optional[float] = None, targets: Optional[Sequence[Dict[str, Any]]] = None) -> tuple:
    row = _get(conn, rid, iid)
    room_row = conn.execute(_ROOM, (rid,)).fetchone()
    if not row or not room_row or room_row["archived"]:
        raise _denied()
    item, room = _as_item(row), log._row_to_room(room_row)
    handle = item["target"]
    cfg = next((c for c in room["seat_configs"] if c["handle"] == handle and c["enabled"]), None)
    if not cfg or (targets is not None and list(targets) != [cfg]):
        raise _denied()
    mode = cfg.get("access_mode") or room["default_access_mode"]
    policy = instances.seat_access_policy(cfg, mode)
    if not check_eligible(item, policy, future=future, immediate=immediate_at is not None):
        raise _denied()
    instance = instances.seat_instance(cfg)
    if not isinstance(instance, Instance):
        raise _denied()
    stored = conn.execute("SELECT * FROM provider_instances WHERE instance_id=?", (instance.spec.instance_id,)).fetchone()
    try:
        if not stored or not stored["enabled"] or spec_from_row(dict(stored)) != instance.spec:
            raise _denied()
    except ValueError as exc:
        raise _denied() from exc
    binding = conn.execute("SELECT worktree_path FROM room_worktree_bindings WHERE room_id=? AND seat_handle=?",
                           (rid, handle)).fetchone()
    scope = {k: room[k] for k in ("workspace_path", "extra_dirs", "mcp_profile", "worktree_enabled", "primary_writer")}
    # Hash the stored instance settings. Never copy provider config or environment into the schedule.
    material = [rid, check_id(item), prompt, cfg, scope, binding[0] if binding else "", dict(stored),
                {k: v for k, v in policy.items() if k != "reason"}]
    if immediate_at is not None:
        # Bind immediate consent to this exact slot without invalidating existing timers.
        material.append(["immediate", immediate_at])
    digest = hashlib.sha256(json.dumps(material, sort_keys=True).encode()).hexdigest()
    return item, digest


def schedule_check(orch: Any, room_id: str, item_id: str, revision: int, *, immediate: bool = False) -> Dict[str, Any]:
    """The only entry point for scheduling an observation, called by explicit user action."""
    log, scheduler = orch.log, orch.scheduler
    job = log.get_work_item(room_id, item_id)
    if not job or type(revision) is not int or revision != job["revision"]:
        raise keyed_error(WorkItemError, "ledger.work.stale")
    if not isinstance(immediate, bool) or not scheduler.is_enabled():
        raise _denied()
    immediate_at = time.time() if immediate else None
    data = work_record(log, room_id, job)
    prompt = redact_text(t("ledger.work.check", data=data))
    with log._read() as conn:
        item, digest = _binding(conn, log, orch.instances, room_id, item_id, prompt, future=True,
                                immediate_at=immediate_at)
    if job["revision"] != item["revision"]:
        raise keyed_error(WorkItemError, "ledger.work.stale")

    def guard(conn: sqlite3.Connection) -> None:
        _, current = _binding(conn, log, orch.instances, room_id, item_id, prompt, future=True,
                              immediate_at=immediate_at)
        if current != digest or not scheduler.is_enabled():
            raise _denied()

    try:
        return scheduler.create_schedule(
            room_id=room_id, seat_handle=item["target"], kind="once", prompt=prompt,
            expr=immediate_at if immediate else item["due_at"],
            missed_policy="skip_missed" if immediate else "coalesce_one",
            schedule_id=check_id(item), guard=guard,
            budget={"max_runs": 1, "budget_seconds": _CHECK_SECONDS, "work_item_id": item_id, "work_digest": digest,
                    **({"immediate_at": immediate_at} if immediate else {})},
        )
    except (ScheduleError, ValueError, sqlite3.IntegrityError) as exc:
        raise _denied() from exc


def verify_check(conn: sqlite3.Connection, log: Any, instances: Any, sid: str, rid: str, run_id: str, prompt: str,
                 *, targets: Optional[Sequence[Dict[str, Any]]] = None, admitted: bool = False) -> None:
    """Re-read the claimed slot. No nested log calls or provider I/O inside the write transaction."""
    row = conn.execute(
        """SELECT * FROM schedules WHERE schedule_id=? AND room_id=? AND status='dispatching'
           AND last_run_id=? AND kind='once' AND used_runs=0""", (sid, rid, run_id)
    ).fetchone()
    if not row or row["prompt"] != prompt:
        raise _denied()
    budget = json.loads(row["budget_json"])
    slot = budget.get("immediate_at")
    if slot is not None and (type(slot) not in (int, float) or not 0 <= time.time() - slot <= _CHECK_SECONDS):
        raise _denied()
    item, digest = _binding(conn, log, instances, rid, budget.get("work_item_id"), prompt, future=False,
                            immediate_at=slot, targets=targets)
    if (check_id(item) != sid or item["target"] != row["seat_handle"] or (slot if slot is not None else item["due_at"]) != row["claim_slot"]
            or digest != budget.get("work_digest") or budget.get("max_runs") != 1
            or budget.get("budget_seconds") != _CHECK_SECONDS):
        raise _denied()
    if conn.execute(
        """SELECT 1 FROM runs WHERE room_id=? AND status='running' AND run_id<>?
           UNION ALL SELECT 1 FROM effects WHERE room_id=? AND kind='room.autopilot' AND status IN ('pending','running')
           UNION ALL SELECT 1 FROM workflows WHERE room_id=? AND status IN ('running','verifying')
           UNION ALL SELECT 1 FROM goals WHERE room_id=? AND seat_handle=? AND status IN ("""
        + ",".join("?" for _ in OPEN_GOAL_STATUSES) + ") LIMIT 1",
        (rid, run_id if admitted else "", rid, rid, rid, item["target"], *OPEN_GOAL_STATUSES),
    ).fetchone():
        raise _denied()
