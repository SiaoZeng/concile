"""Multi-provider Concile group-chat orchestrator facade (Antigravity, Codex, Claude, Hermes, OpenCode, Pi, ACP)."""

from __future__ import annotations

import concurrent.futures
import os
import threading
import uuid
from typing import Any, Dict, List, Optional, Sequence, Set

from concile.acp_adapter import AcpAdapter
from concile.agy_adapter import AgyAdapter
from concile.attachments import AttachmentStore
from concile.catalog_service import CatalogDiscoveryCache
from concile.claude_adapter import ClaudeCodeAdapter
from concile.codex_adapter import CodexAdapter
from concile.event_log import EventLog
from concile.execution_ledger import ExecutionLedger
from concile.hermes_adapter import HermesAdapter
from concile.i18n import t
from concile.log import CRITICAL_LEASE_HEARTBEAT, RateLimiter, get_logger, warn_critical
from concile.pi_adapter import PiAdapter
from concile.redaction import normalize_seat_handle
from concile.scheduler import ConcileScheduler
from concile.slash_commands import parse_slash_command
from concile.workflows import WorkflowEngine
from concile.worktree_manager import WorktreeManager
from concile.execution_ledger import StaleLeaseOwnerError
from concile.workspace_evidence import apply_rewind_patch  # noqa: F401 (re-exported)
from concile.orchestrator_cancel import OrchestratorCancelMixin
from concile.orchestrator_catalog import OrchestratorCatalogMixin
from concile.orchestrator_common import (  # noqa: F401 (re-exported)
    CATALOG_TTL_SECONDS,
    _ACCESS_MODES,
    _ACP_PROVIDERS,
    _CATALOG_PROVIDER_TIMEOUT,
    _DURABLE_GOAL_PROVIDERS,
    _PROVIDER_LABELS,
    detect_dissent,
    parse_mentions,
)
from concile.orchestrator_goals import OrchestratorGoalMixin
from concile.orchestrator_interactions import OrchestratorInteractionMixin
from concile.orchestrator_slash import OrchestratorSlashMixin
from concile.orchestrator_turns import OrchestratorTurnMixin

_log = get_logger(__name__)
_hb_limiter = RateLimiter(interval=60.0)

__all__ = [
    "CATALOG_TTL_SECONDS",
    "ConcileOrchestrator",
    "StaleLeaseOwnerError",
    "detect_dissent",
    "parse_mentions",
]


class ConcileOrchestrator(
    OrchestratorCatalogMixin,
    OrchestratorSlashMixin,
    OrchestratorGoalMixin,
    OrchestratorInteractionMixin,
    OrchestratorTurnMixin,
    OrchestratorCancelMixin,
):
    """Drives Antigravity, Codex, Claude, Hermes, OpenCode (ACP), Pi (RPC), and ACP agents symmetrically."""

    def __init__(
        self,
        event_log: Optional[EventLog] = None,
        agy: Optional[AgyAdapter] = None,
        codex: Optional[CodexAdapter] = None,
        claude: Optional[ClaudeCodeAdapter] = None,
        hermes: Optional[HermesAdapter] = None,
        *,
        opencode: Optional[AcpAdapter] = None,
        pi: Optional[PiAdapter] = None,
        acp: Optional[AcpAdapter] = None,
        hermes_acp: Optional[AcpAdapter] = None,
        ledger: Optional[ExecutionLedger] = None,
        scheduler: Optional[ConcileScheduler] = None,
        attachments: Optional[AttachmentStore] = None,
        owner_id: Optional[str] = None,
        goal_lifecycle_enabled: bool = True,
        interactive_approvals_enabled: bool = True,
        interaction_ttl_seconds: float = 120.0,
    ) -> None:
        self.log = event_log or EventLog()
        self.ledger = ledger or ExecutionLedger(self.log)
        self._owner_id = owner_id or f"proc_{os.getpid()}_{uuid.uuid4().hex[:8]}"
        self._goal_lifecycle_enabled = bool(goal_lifecycle_enabled)
        self._interactive_approvals_enabled = bool(interactive_approvals_enabled)
        self._interaction_ttl_seconds = max(0.05, float(interaction_ttl_seconds))
        data_dir = self.log.db_path.parent
        self.agy = agy or AgyAdapter(data_dir=data_dir)
        self.codex = codex or CodexAdapter(approval_bridge_enabled=self._interactive_approvals_enabled)
        self.claude = claude or ClaudeCodeAdapter(approval_bridge_enabled=self._interactive_approvals_enabled)
        self.hermes = hermes or HermesAdapter()
        notify_commands = lambda _commands: self.log._notify_change()
        notify_models = lambda _models: self.log._notify_change()
        self.opencode = opencode or AcpAdapter(
            "opencode",
            on_commands_updated=notify_commands,
            on_models_updated=notify_models,
            approval_bridge_enabled=self._interactive_approvals_enabled,
        )
        self.pi = pi or PiAdapter(session_dir=str(data_dir / "pi_sessions"))
        self.acp = acp or AcpAdapter(
            "agy_acp",
            on_commands_updated=notify_commands,
            on_models_updated=notify_models,
            approval_bridge_enabled=self._interactive_approvals_enabled,
        )
        self.hermes_acp = hermes_acp or AcpAdapter(
            "hermes_acp",
            on_commands_updated=notify_commands,
            on_models_updated=notify_models,
            approval_bridge_enabled=self._interactive_approvals_enabled,
        )
        self.worktrees = WorktreeManager(data_dir)
        self.log.register_git_filter_trust()  # user-owned filter drivers only where no seat sandbox-writes .git
        self.workflows = WorkflowEngine(self.log, self.ledger, resolve_workspace=self._seat_execution_scope)
        self.attachments = attachments or AttachmentStore(data_dir)
        self.scheduler = scheduler or ConcileScheduler(
            self.log,
            self._dispatch_scheduled_job,
            owner_id=self._owner_id,
            check_policy_fn=self._check_schedule_policy,
            check_budget_fn=self._check_schedule_budget,
            provider_schedules_fn=self._provider_schedules,
            journaled_dispatch=True,
        )
        self._interaction_waiters_lock = threading.Lock()
        self._interaction_waiters: Dict[str, tuple[threading.Event, Dict[str, Any]]] = {}
        self._coord_pool = concurrent.futures.ThreadPoolExecutor(max_workers=16, thread_name_prefix="concile-coord")
        self._pool = concurrent.futures.ThreadPoolExecutor(max_workers=24, thread_name_prefix="concile-chat")
        self._run_events: Dict[str, threading.Event] = {}
        self._run_lock = threading.Lock()
        self._seat_locks: Dict[str, threading.Lock] = {}
        self._seat_locks_guard = threading.Lock()
        self._room_cancel_events: Dict[str, List[threading.Event]] = {}
        self._autopilot_sessions: Dict[str, List[Dict[str, Any]]] = {}
        self._autopilot_rolling_grace_s: Optional[float] = None
        # In-flight bookkeeping for fast, race-free Stop (local + cross-process).
        self._inflight_runs: Dict[str, Dict[str, Any]] = {}
        self._active_seats: Dict[str, Dict[str, Any]] = {}
        self._cancelled_runs: Set[str] = set()
        self._reconcile_lock = threading.RLock()
        self._cancel_watcher: Optional[threading.Thread] = None
        # Single shared worker-level lease heartbeat (avoids spawning an OS thread per seat turn).
        self._hb_lock = threading.Lock()
        self._hb_slots: Dict[str, Any] = {}
        self._hb_stop = threading.Event()
        self._hb_thread: Optional[threading.Thread] = None
        self._closed = False
        # Provider catalog cache (parallel load + stale-while-revalidate + background warmup).
        self._catalog_lock = threading.Lock()
        self._catalog_load_lock = threading.Lock()
        self._catalog_providers: Optional[Dict[str, Any]] = None
        self._catalog_ts = 0.0
        self._catalog_version = ""
        self._catalog_fast_sigs: Dict[str, str] = {}
        self._catalog_refreshing = False
        self._discovery_cache = CatalogDiscoveryCache(ttl_seconds=60.0)

    def _check_schedule_policy(self, sched: Dict[str, Any]) -> tuple[bool, str]:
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
        pol = self.resolve_seat_access_policy(str(cfg.get("provider") or ""), cfg_mode)
        if pol.get("blocked"):
            return False, str(pol.get("reason") or t("scheduler.policy"))
        return True, ""

    def _provider_schedules(self, room_id: str, handle: str) -> Sequence[Dict[str, Any]]:
        room = self.log.get_room(room_id) or {}
        cfg = next((c for c in room.get("seat_configs", []) if c["handle"] == handle), {})
        adapter = self.hermes if cfg.get("provider") == "hermes_acp" else self._adapter_for(cfg.get("provider", ""))
        discover = getattr(adapter, "list_native_schedules", None)
        if discover is not None:
            return discover(room_id=room_id, seat_handle=handle, profile=cfg.get("profile") or "")
        if getattr(adapter, "supports_native_scheduler", False):
            raise ValueError(t("scheduler.inventory", self._effective_locale()))
        return []

    def _check_schedule_budget(self, sched: Dict[str, Any]) -> tuple[bool, str]:
        rid = str(sched.get("room_id") or "")
        handle = str(sched.get("seat_handle") or "")
        if rid and handle:
            open_g = self.ledger.get_active_seat_goal(rid, handle)
            if open_g is not None:
                exhausted, detail = self._check_goal_budget_exhausted(open_g)
                if exhausted:
                    return False, t("goal.budget_exhausted", goal_id=open_g["goal_id"], detail=detail)
        budget = sched.get("budget") or {}
        if budget.get("budget_tokens") is not None:
            return False, t("scheduler.tokens")
        if budget.get("budget_usd") is not None:
            room = self.log.get_room(rid) or {}
            provider = next((c["provider"] for c in room.get("seat_configs", []) if c["handle"] == handle), "")
            if provider != "claude":
                return False, t("scheduler.usd")
            if float(budget["budget_usd"]) - float(budget.get("used_usd", 0)) < 0.0001:
                return False, t("scheduler.usd_precision")
        return True, ""

    def _dispatch_scheduled_job(self, sched: Dict[str, Any]) -> Dict[str, Any]:
        budget = sched.get("budget") or {}
        remaining = {key: float(budget["budget_" + key]) - float(budget.get("used_" + key, 0))
                     for key in ("seconds", "usd") if budget.get("budget_" + key) is not None}
        res = self.send_message(
            room_id=str(sched["room_id"]),
            prompt=str(sched["prompt"]),
            explicit_targets=[str(sched["seat_handle"])],
            client_request_id=sched["claim_run_id"],
            scheduled_limits=remaining,
            wait_seconds=0,
        )
        return {"run_id": res["run_id"], "pending_run": True}

    def _get_seat_lock(self, room_id: str, handle: str) -> threading.Lock:
        key = f"{room_id}:{handle}"
        with self._seat_locks_guard:
            lk = self._seat_locks.get(key)
            if lk is None:
                lk = threading.Lock()
                self._seat_locks[key] = lk
            return lk

    def _register_hb_slot(self, slot_id: str, fences_fn: Any) -> None:
        with self._hb_lock:
            if self._closed:
                return
            self._hb_slots[slot_id] = fences_fn
            if self._hb_thread is None or not self._hb_thread.is_alive():
                self._hb_stop.clear()
                t_hb = threading.Thread(target=self._shared_hb_loop, daemon=True, name="concile-lease-hb")
                self._hb_thread = t_hb
                t_hb.start()

    def _unregister_hb_slot(self, slot_id: str) -> None:
        with self._hb_lock:
            self._hb_slots.pop(slot_id, None)

    def _shared_hb_loop(self) -> None:
        from concile.execution_ledger import StaleLeaseOwnerError

        try:
            while not self._hb_stop.wait(10.0):
                with self._hb_lock:
                    if self._closed or not self._hb_slots:
                        if self._hb_thread is threading.current_thread():
                            self._hb_thread = None
                        return
                    items = list(self._hb_slots.items())
                for slot_id, fences_fn in items:
                    try:
                        fences = fences_fn()
                        if fences:
                            self.ledger.heartbeat_leases(fences, ttl_seconds=45.0)
                    except StaleLeaseOwnerError:
                        with self._hb_lock:
                            self._hb_slots.pop(slot_id, None)
                    except Exception:
                        # A failing heartbeat lets 45 s leases expire mid-turn: make it visible.
                        warn_critical(_log, CRITICAL_LEASE_HEARTBEAT, "lease heartbeat failed for slot %s", slot_id,
                                      limiter=_hb_limiter, key=slot_id)
                        continue
        finally:
            with self._hb_lock:
                if self._hb_thread is threading.current_thread():
                    self._hb_thread = None

    def evict_room_locks(self, room_id: str) -> None:
        prefix = f"{room_id}:"
        with self._seat_locks_guard:
            for k in [k for k in self._seat_locks if k.startswith(prefix)]:
                self._seat_locks.pop(k, None)

    def close(self) -> None:
        with self._reconcile_lock:
            self._closed = True
        with self._hb_lock:
            self._hb_stop.set()
            self._hb_slots.clear()
            hb_thread = self._hb_thread
            self._hb_thread = None
        if hb_thread is not None and hb_thread.is_alive() and hb_thread is not threading.current_thread():
            hb_thread.join(timeout=1.0)
        try:
            self.scheduler.stop(timeout=2.0)
        except Exception:
            _log.warning("scheduler stop failed during close", exc_info=True)
        with self._run_lock:
            for info in self._inflight_runs.values():
                info["cancel_ev"].set()
            wakers = []
            for entries in self._autopilot_sessions.values():
                for entry in entries:
                    entry["cancel_ev"].set()
                    cb = entry.get("wakeup_cb")
                    if callable(cb):
                        wakers.append(cb)
        for cb in wakers:
            try:
                cb()
            except Exception:
                pass
        with self._interaction_waiters_lock:
            for _iid, (ev, box) in list(self._interaction_waiters.items()):
                self.ledger.cancel_pending_interactions(interaction_id=_iid)
                box.setdefault("response", {"decision": "deny", "cancelled": True})
                ev.set()
        for adapter in (self.agy, self.codex, self.claude, self.hermes, self.opencode, self.pi, self.acp, self.hermes_acp):
            closer = getattr(adapter, "close", None)
            if closer is not None:
                try:
                    closer()
                except Exception:
                    _log.warning("adapter %s close failed", type(adapter).__name__, exc_info=True)
        try:
            self.log.flush_live_states()
        except Exception:
            _log.warning("flushing live run states failed during close", exc_info=True)
        self._coord_pool.shutdown(wait=False)
        self._pool.shutdown(wait=False)
