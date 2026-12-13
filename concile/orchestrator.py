"""Multi-provider Concile group-chat orchestrator: the composition root of the control-plane services.

`ConcileOrchestrator` builds the shared kernel (`concile/services/runtime.py`), wires the services of
`concile/services/` in dependency order through their `typing.Protocol` ports (`concile/services/ports.py`)
and keeps the public API of `server_dispatch`, `concile_server` and the worker. It holds no behavior of its
own: every method delegates to the one service that owns it, and three of them are the upward ports the
root implements for its services (`TurnDispatcher.send_message`, `ContinuationSink.handle_provider_continuation`,
`WaveOpener.open_wave`), which close the runtime cycles turns <-> slash/interactions/autopilot.

Service map (docs/ARCHITECTURE.md "Control-plane services"): `instances` (provider instances, adapters, access
policies), `scopes` (seat execution scope, policy hash, worktree isolation), `schedules` (scheduler callbacks),
`room_work` (room admission, deletion barrier, idle wait), `autopilot` (session registry, coordinator host),
`rooms` (Stop, steering, queued guidance, room deletion), `goals`, `interactions`, `slash`, `catalog`
(provider and slash catalogs, snapshots), `turns` (the turn engine) and `lifecycle` (recovery, `close()`).
"""

from __future__ import annotations

import os
import uuid
from typing import Any, Dict, Optional

from concile.agy_adapter import AgyAdapter
from concile.attachments import AttachmentStore
from concile.claude_adapter import ClaudeCodeAdapter
from concile.codex_adapter import CodexAdapter
from concile.dispatch_models import SendRequest
from concile.event_log import EventLog
from concile.execution_ledger import ExecutionLedger, StaleLeaseOwnerError
from concile.hermes_adapter import HermesAdapter
from concile.orchestrator_common import (  # noqa: F401 (re-exported)
    CATALOG_TTL_SECONDS,
    _CATALOG_PROVIDER_TIMEOUT,
    detect_dissent,
    parse_mentions,
)
from concile.pi_adapter import PiAdapter
from concile.providers.acp.adapter import AcpAdapter
from concile.providers.pool import SessionPool
from concile.scheduler import ConcileScheduler
from concile.services.autopilot import AutopilotService
from concile.services.catalog import CatalogService
from concile.services.goals import GoalService
from concile.services.instances import InstanceService
from concile.services.interactions import InteractionService
from concile.services.lifecycle import LifecycleService
from concile.services.rooms import RoomControlService, RoomWorkService
from concile.services.runtime import (
    Executors,
    LeaseHeartbeat,
    OrchestratorClosedError,
    RunRegistry,
    SeatLocks,
    ShutdownGate,
    effective_locale,
)
from concile.services.schedules import ScheduleService
from concile.services.scopes import SeatScopeService
from concile.services.slash import SlashService
from concile.services.turns import TurnService
from concile.turns.effects import ROOM_DELETE, EffectStore, EffectWorker
from concile.turns.waves import WaveRunner, WaveSpec
from concile.workflow.engine import WorkflowEngine
from concile.workspace_evidence import apply_rewind_patch  # noqa: F401 (re-exported)
from concile.worktree_manager import WorktreeManager

__all__ = [
    "CATALOG_TTL_SECONDS",
    "ConcileOrchestrator",
    "OrchestratorClosedError",
    "StaleLeaseOwnerError",
    "detect_dissent",
    "parse_mentions",
]


class ConcileOrchestrator:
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
        owns_log = event_log is None
        log = self.log = event_log or EventLog()
        ledger = self.ledger = ledger or ExecutionLedger(log)
        owner_id = self.owner_id = owner_id or f"proc_{os.getpid()}_{uuid.uuid4().hex[:8]}"
        # Shared kernel: admission gate, in-flight bookkeeping, pools, lease heartbeat, seat locks.
        gate = self.gate = ShutdownGate(log)
        runs = self.runs = RunRegistry()
        executors = self.executors = Executors()
        heartbeat = self.heartbeat = LeaseHeartbeat(ledger, gate)
        seat_locks = self.seat_locks = SeatLocks()
        # Persisted control plane (plan Anhang C): this owner's effects and the replay worker (`turns/effects.py`).
        effects = self.effects = EffectStore(
            log, owner_id, on_claim=lambda: heartbeat.keep_owner_lease_alive(effects.keep_owner_lease),
            on_orphans=lambda: self.effect_worker.kick())
        data_dir = log.db_path.parent
        # The one owner of warm provider processes and instance adapters (`providers.pool`, closed in `close()`).
        session_pool = self.session_pool = SessionPool()
        # Adapters of the default instances (injected or built per instance), then every stored instance
        # bound to its adapter (`providers.registry.bind_instance`); each is adopted by the session pool.
        instances = self.instances = InstanceService(
            log, runs=runs, gate=gate, session_pool=session_pool, continuations=self, data_dir=data_dir,
            injected=dict(agy=agy, codex=codex, claude=claude, hermes=hermes, opencode=opencode, pi=pi, acp=acp,
                          hermes_acp=hermes_acp),
            approvals_enabled=interactive_approvals_enabled)
        for attr, adapter in instances.default_adapters.items():  # `orch.agy`, `orch.codex`, ...
            setattr(self, attr, adapter)
        worktrees = self.worktrees = WorktreeManager(data_dir)
        log.register_git_filter_trust()  # user-owned filter drivers only where no seat sandbox-writes .git
        scopes = self.scopes = SeatScopeService(log, worktrees=worktrees, instances=instances)
        workflows = self.workflows = WorkflowEngine(log, ledger, resolve_workspace=scopes.seat_execution_scope)
        attachments = self.attachments = attachments or AttachmentStore(data_dir)
        schedules = self.schedules = ScheduleService(log, ledger=ledger, instances=instances, dispatcher=self)
        scheduler = self.scheduler = scheduler or ConcileScheduler(
            log,
            schedules.dispatch_scheduled_job,
            owner_id=owner_id,
            check_policy_fn=schedules.check_schedule_policy,
            check_budget_fn=schedules.check_schedule_budget,
            provider_schedules_fn=schedules.provider_schedules,
            journaled_dispatch=True,
        )
        room_work = self.room_work = RoomWorkService(log, effects=effects, runs=runs, gate=gate)
        autopilot = self.autopilot = AutopilotService(
            log, scheduler=scheduler, effects=effects, runs=runs, gate=gate, executors=executors, scopes=scopes,
            room_work=room_work, waves=self, instances=instances)
        rooms = self.rooms = RoomControlService(
            log, effects=effects, runs=runs, gate=gate, instances=instances, room_work=room_work, autopilot=autopilot,
            worktrees=worktrees, attachments=attachments, seat_locks=seat_locks)
        self.effect_worker = EffectWorker(effects, {ROOM_DELETE: rooms.replay_room_deletion})
        goals = self.goals = GoalService(log, ledger=ledger, runs=runs, owner_id=owner_id, instances=instances,
                                         rooms=rooms, lifecycle_enabled=goal_lifecycle_enabled)
        interactions = self.interactions = InteractionService(
            log, ledger=ledger, workflows=workflows, gate=gate, instances=instances, scopes=scopes, goals=goals,
            rooms=rooms, autopilot=autopilot, dispatcher=self, ttl_seconds=interaction_ttl_seconds)
        slash = self.slash = SlashService(
            log, ledger=ledger, worktrees=worktrees, workflows=workflows, scheduler=scheduler, attachments=attachments,
            instances=instances, scopes=scopes, steering=rooms, dispatcher=self)
        catalog = self.catalog = CatalogService(
            log, ledger=ledger, workflows=workflows, worktrees=worktrees, attachments=attachments, scheduler=scheduler,
            gate=gate, executors=executors, instances=instances, scopes=scopes)
        self.turns = TurnService(
            log, ledger=ledger, effects=effects, workflows=workflows, worktrees=worktrees, attachments=attachments,
            owner_id=owner_id, runs=runs, gate=gate, executors=executors, heartbeat=heartbeat, seat_locks=seat_locks,
            instances=instances, scopes=scopes, room_work=room_work, rooms=rooms, autopilot=autopilot, goals=goals,
            interactions=interactions, slash=slash, catalog=catalog)
        self.lifecycle = LifecycleService(
            log, owns_log=owns_log, ledger=ledger, owner_id=owner_id, effects=effects, effect_worker=self.effect_worker,
            scheduler=scheduler, gate=gate, runs=runs, executors=executors, heartbeat=heartbeat,
            session_pool=session_pool, goals=goals, interactions=interactions, autopilot=autopilot, rooms=rooms)

    # ------------------------------------------------------------------ upward ports implemented by the root

    def send_message(self, request: SendRequest) -> Dict[str, Any]:
        """`TurnDispatcher`: dispatch a user message (`TurnService.send_message`)."""
        return self.turns.send_message(request)

    def handle_provider_continuation(self, event: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """`ContinuationSink`: a provider's post-settle reply (`InteractionService.handle_provider_continuation`)."""
        return self.interactions.handle_provider_continuation(event)

    def open_wave(self, spec: WaveSpec) -> WaveRunner:
        """`WaveOpener`: open an Autopilot session's next wave (`TurnService.open_wave`)."""
        return self.turns.open_wave(spec)

    # ------------------------------------------------------------------ public API (dispatch, server, worker)

    def effective_locale(self, explicit: Optional[str] = None) -> str:
        return effective_locale(self.log, explicit)

    def recover_before_dispatch(self) -> None:
        self.lifecycle.recover_before_dispatch()

    def close(self, *, timeout: float = 15.0, pool_timeout: float = 5.0) -> None:
        self.lifecycle.close(timeout=timeout, pool_timeout=pool_timeout)

    def session_pool_metrics(self) -> Dict[str, Any]:
        """Sizes and eviction counters of the session pool (`worker/status`)."""
        return self.session_pool.metrics()

    def steer_seat(self, *args: Any, **kwargs: Any) -> Dict[str, Any]:
        return self.rooms.steer_seat(*args, **kwargs)

    def stop_room_run(self, *args: Any, **kwargs: Any) -> Dict[str, Any]:
        return self.rooms.stop_room_run(*args, **kwargs)

    def delete_room(self, *args: Any, **kwargs: Any) -> Any:
        return self.rooms.delete_room(*args, **kwargs)

    def room_work_admission(self, room_id: str) -> Any:
        return self.room_work.room_work_admission(room_id)

    def resume_workflow(self, *args: Any, **kwargs: Any) -> Dict[str, Any]:
        return self.slash.resume_workflow(*args, **kwargs)

    def activate_isolation(self, *args: Any, **kwargs: Any) -> Dict[str, Any]:
        return self.scopes.activate_isolation(*args, **kwargs)

    def resolve_interaction(self, *args: Any, **kwargs: Any) -> Dict[str, Any]:
        return self.interactions.resolve_interaction(*args, **kwargs)

    def reconcile_goals(self, *args: Any, **kwargs: Any) -> Dict[str, Any]:
        return self.goals.reconcile_goals(*args, **kwargs)

    def get_snapshot(self, *args: Any, **kwargs: Any) -> Dict[str, Any]:
        return self.catalog.get_snapshot(*args, **kwargs)

    def get_catalog(self, **kwargs: Any) -> Dict[str, Any]:
        return self.catalog.get_catalog(**kwargs)

    def catalog_revision(self) -> str:
        return self.catalog.catalog_revision()

    def warm_catalog_async(self) -> Any:
        return self.catalog.warm_catalog_async()

    def open_room(self, *args: Any, **kwargs: Any) -> Dict[str, Any]:
        return self.catalog.open_room(*args, **kwargs)

    def list_provider_instances(self) -> Any:
        return self.instances.list_provider_instances()

    def save_provider_instance(self, **kwargs: Any) -> Dict[str, Any]:
        return self.instances.save_provider_instance(**kwargs)

    def set_provider_instance_enabled(self, instance_id: str, enabled: bool) -> Dict[str, Any]:
        return self.instances.set_provider_instance_enabled(instance_id, enabled)

    def delete_provider_instance(self, instance_id: str) -> bool:
        return self.instances.delete_provider_instance(instance_id)
