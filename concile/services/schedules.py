"""Scheduler callbacks (`ScheduleService`, plan task 4D): policy and budget admission of a due schedule, the
provider-native schedule inventory, and the dispatch of a due job as a turn (through the `TurnDispatcher`
port)."""

from __future__ import annotations

from typing import Any, Dict, Sequence, Tuple

from concile.dispatch_models import SendRequest
from concile.i18n import t
from concile.ledger_common import check_goal_budget_exhausted
from concile.providers import registry
from concile.providers.registry import Instance
from concile.redaction import normalize_seat_handle
from concile.services.ports import Instances, TurnDispatcher
from concile.services.runtime import effective_locale
from concile.slash_commands import parse_slash_command
from concile.work_checks import WorkItemError, is_work_check, verify_check


class ScheduleService:
    """The four callbacks `ConcileScheduler` is built with."""

    def __init__(self, log: Any, *, ledger: Any, instances: Instances, dispatcher: TurnDispatcher) -> None:
        self.log = log
        self.ledger = ledger
        self._instances = instances
        self._dispatcher = dispatcher

    def check_schedule_policy(self, sched: Dict[str, Any]) -> Tuple[bool, str]:
        if is_work_check(sched):
            try:
                with self.log._read() as conn:
                    verify_check(conn, self.log, self._instances, sched["schedule_id"], sched["room_id"],
                                 sched["claim_run_id"], sched["prompt"])
            except WorkItemError as exc:
                return False, str(exc)
        room = self.log.get_room(str(sched.get("room_id") or ""))
        if room is None:
            return False, t("scheduler.policy")
        handle = normalize_seat_handle(str(sched.get("seat_handle") or ""))
        cfg = next((c for c in (room.get("seat_configs") or []) if c.get("handle") == handle), None)
        if cfg is None:
            return False, t("scheduler.seat", seat=handle)
        if not cfg.get("enabled"):
            return False, t("scheduler.seat", seat=handle)
        if parse_slash_command(str(sched.get("prompt") or "")):
            return False, t("scheduler.commands")
        cfg_mode = str(cfg.get("access_mode") or room.get("default_access_mode") or "read-only")
        pol = self._instances.seat_access_policy(cfg, cfg_mode)
        if pol.get("blocked"):
            return False, str(pol.get("reason") or t("scheduler.policy"))
        return True, ""

    def provider_schedules(self, room_id: str, handle: str) -> Sequence[Dict[str, Any]]:
        room = self.log.get_room(room_id) or {}
        cfg = next((c for c in room.get("seat_configs", []) if c["handle"] == handle), {})
        inst = self._instances.seat_instance(cfg)
        adapter = self._instances.adapter_for(registry.schedule_instance_for(inst)) if isinstance(inst, Instance) else None
        discover = getattr(adapter, "list_native_schedules", None)
        if discover is not None:
            return discover(room_id=room_id, seat_handle=handle, profile=cfg.get("profile") or "")
        if getattr(adapter, "supports_native_scheduler", False):
            raise ValueError(t("scheduler.inventory", effective_locale(self.log)))
        return []

    def check_schedule_budget(self, sched: Dict[str, Any]) -> Tuple[bool, str]:
        rid = str(sched.get("room_id") or "")
        handle = str(sched.get("seat_handle") or "")
        if rid and handle:
            open_g = self.ledger.get_active_seat_goal(rid, handle)
            if open_g is not None:
                exhausted, detail = check_goal_budget_exhausted(open_g)
                if exhausted:
                    return False, t("goal.budget_exhausted", goal_id=open_g["goal_id"], detail=detail)
        budget = sched.get("budget") or {}
        if budget.get("budget_tokens") is not None:
            return False, t("scheduler.tokens")
        if budget.get("budget_usd") is not None:
            room = self.log.get_room(rid) or {}
            cfg = next((c for c in room.get("seat_configs", []) if c["handle"] == handle), {})
            if not self._instances.seat_has(cfg, lambda caps: caps.usd_budget):
                return False, t("scheduler.usd")
            if float(budget["budget_usd"]) - float(budget.get("used_usd", 0)) < 0.0001:
                return False, t("scheduler.usd_precision")
        return True, ""

    def dispatch_scheduled_job(self, sched: Dict[str, Any]) -> Dict[str, Any]:
        budget = sched.get("budget") or {}
        remaining = {key: float(budget["budget_" + key]) - float(budget.get("used_" + key, 0))
                     for key in ("seconds", "usd") if budget.get("budget_" + key) is not None}
        res = self._dispatcher.send_message(SendRequest(
            room_id=str(sched["room_id"]),
            prompt=str(sched["prompt"]),
            explicit_targets=[str(sched["seat_handle"])],
            client_request_id=sched["claim_run_id"],
            scheduled_limits=remaining,
            work_check_id=sched["schedule_id"] if is_work_check(sched) else "",
            auto_mode="off" if is_work_check(sched) else None,
            wait_seconds=0,
        ))
        return {"run_id": res["run_id"], "pending_run": True}
