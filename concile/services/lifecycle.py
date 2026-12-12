"""Orchestrator start-up recovery (plan Anhang C.4) and the ordered, bounded `close()` (C.5) (`LifecycleService`,
plan task 4D).

Start-up (`recover_before_dispatch`, before the owner exposes mutating entry points; when the `EventLog`
opened, migrations ran and the runs of dead PIDs were reaped (C.4 step 1); the caller starts the scheduler
afterwards, C.4 step 5):

1. Effects of gone owners (`EffectStore.recover`): process-bound ones `cancelled`, runs still `running`
   (owner gone by lease, PID reused) interrupted and the owner's non-goal leases released; non-process-bound
   ones back to ownerless `pending` (C.4 steps 2-3).
2. Interactions, request journal and goal reconciliation (as before).
3. The effect worker replays the released non-process-bound effects, e.g. an interrupted room deletion (step 4).

Order (extended for Autopilot rolling waves, delta sota-1.2 §3 1D / T-1):

1. Admission closed (`ShutdownGate.closed`): `send_message` / `steer_seat` raise `OrchestratorClosedError`. An
   Autopilot coordinator's next wave (`AutopilotService.launch_autopilot_wave`) checks the same gate, so no new
   wave is admitted either.
2. Scheduler stopped.
3. Pending interactions denied; every local run (`RunRegistry.inflight_runs`, incl. its seat events) and every
   Autopilot session (`AutopilotSessions`, incl. its `wakeup_cb`, which re-enters its coordinator)
   is cancelled; each live provider turn is interrupted once.
4. Bounded wait (`timeout`) until runs and Autopilot sessions have ended: their seats (`Executors.seat`)
   finish, settle their waves and step the coordinators, which end their sessions once no seat runs any more
   (no thread waits for a session; the dispatch jobs on `Executors.coord` are short).
5. Both pools `shutdown(cancel_futures=True)`: work still queued never starts. A dropped seat completes
   through its future's done callback (`interrupted` / `error.interrupted_shutdown` in a streaming wave,
   `error` in a parallel one, `interrupted` for a serial wave's seats), so its wave settles and its
   Autopilot coordinator stops with reason `shutdown` instead of waiting forever. A dropped dispatch
   job leaves its run `running` in the database; startup reaping (`EventLog.reap_orphaned_runs`) turns
   its seats into `interrupted` once this process is gone. A second bounded wait (`pool_timeout`)
   covers jobs that were already running.
5a. Effect worker stopped (bounded join) and this owner's open effects settled deterministically
   (`EffectStore.settle_owner_shutdown`): process-bound ones (seat turns, Autopilot sessions still open
   after the waits) `cancelled` with error `shutdown`, non-process-bound ones (a room deletion) released
   ownerless for replay by the next owner.
6. Coalescer flushed: buffered seat-run state (`SeatCoalescer.flush_all`) is written.
7. Sessions closed through the session pool (Anhang C.5 step 6, `providers.pool.SessionPool.close_all`): every
   pooled provider process in parallel, each bounded by 5 s with process-group escalation (SIGKILL), then every
   adapter the pool owns (default instances and the other instances' adapters) in parallel with the same bound.
8. Lease heartbeat stopped and this owner's leases (its process lease included) released.
9. Event log closed, but only when the orchestrator created it.
"""

from __future__ import annotations

import functools
import time
from typing import Any, Callable, List, Set

from concile.log import get_logger
from concile.providers.pool import DEFAULT_CLOSE_TIMEOUT_S, SessionPool
from concile.services.ports import AutopilotSessions, Goals, Interactions, RoomControl
from concile.services.runtime import Executors, LeaseHeartbeat, RunRegistry, ShutdownGate

logger = get_logger(__name__)

_POLL_S = 0.05


class LifecycleService:
    """Start-up recovery and the ordered shutdown of the module docstring; the only writer of `ShutdownGate`."""

    def __init__(self, log: Any, *, owns_log: bool, ledger: Any, owner_id: str, effects: Any, effect_worker: Any,
                 scheduler: Any, gate: ShutdownGate, runs: RunRegistry, executors: Executors,
                 heartbeat: LeaseHeartbeat, session_pool: SessionPool, goals: Goals, interactions: Interactions,
                 autopilot: AutopilotSessions, rooms: RoomControl) -> None:
        self.log = log
        self._owns_log = owns_log
        self.ledger = ledger
        self._owner_id = owner_id
        self.effects = effects
        self._effect_worker = effect_worker
        self.scheduler = scheduler
        self._gate = gate
        self._runs = runs
        self._executors = executors
        self._heartbeat = heartbeat
        self._session_pool = session_pool
        self._goals = goals
        self._interactions = interactions
        self._autopilot = autopilot
        self._rooms = rooms

    def recover_before_dispatch(self) -> None:
        """Start-up recovery in the order of the module docstring (plan Anhang C.4).

        An owner must finish it before exposing mutating entry points.
        """
        self.effects.recover()
        self._goals.recover()
        self._effect_worker.kick()

    # ------------------------------------------------------------------ shutdown helpers

    def _shutdown_step(self, what: str, fn: Callable[[], Any]) -> None:
        try:
            fn()
        except Exception:
            logger.warning("%s failed during orchestrator close", what, exc_info=True)

    def _cancel_local_work(self, interrupted: Set[int]) -> None:
        """Set every run/seat/Autopilot cancel event, wake coordinators, interrupt each live turn once."""
        wakers: List[Callable[[], Any]] = []
        with self._runs.lock:
            pending = list(self._runs.inflight_runs.values())
            for info in pending:
                for ev in [info.cancel_ev, *info.seat_cancel_evs.values()]:
                    ev.set()
            for entry in self._autopilot.all_sessions_locked():
                entry.cancel_ev.set()
                if entry.wakeup_cb is not None:
                    wakers.append(entry.wakeup_cb)
            active = [(key, info) for key, info in self._runs.active_seats.items() if id(info) not in interrupted]
        for info in pending:
            self._shutdown_step("Withdraw queued turns", info.cancel_waiters)
        for cb in wakers:
            self._shutdown_step("Autopilot coordinator wakeup", cb)
        for key, info in active:
            interrupted.add(id(info))
            self._shutdown_step(f"Interrupt of {key}", functools.partial(self._rooms.adapter_cancel, key, info))

    def _pending_local_work(self) -> int:
        """Runs (every wave) and Autopilot sessions of this process still alive."""
        with self._runs.lock:
            runs = set(self._runs.inflight_runs)
            runs.update(rid for rid, ev in self._runs.run_events.items() if not ev.is_set())
            sessions = len(self._autopilot.all_sessions_locked())
        return len(runs) + sessions

    def _await_local_work(self, timeout: float, interrupted: Set[int]) -> int:
        """Cancel and wait <= `timeout` for local work to finish; return how much is left.

        Cancellation is re-applied on every poll: a wave or coordinator that registered after the
        previous pass (it was already past the admission check) is stopped as well.
        """
        deadline = time.monotonic() + max(0.0, float(timeout))
        while True:
            self._cancel_local_work(interrupted)
            left = self._pending_local_work()
            remaining = deadline - time.monotonic()
            if not left or remaining <= 0:
                return left
            time.sleep(min(_POLL_S, remaining))

    # ------------------------------------------------------------------ close

    def close(self, *, timeout: float = 15.0, pool_timeout: float = 5.0) -> None:
        """Idempotent shutdown in the order documented in this module (`timeout`/`pool_timeout` in seconds)."""
        with self._goals.reconcile_lock:
            if self._gate.closed:
                return
            self._gate.closed = True  # 1. admission
        self._shutdown_step("Scheduler stop", functools.partial(self.scheduler.stop, timeout=2.0))  # 2.
        self._interactions.deny_pending()  # 3.
        interrupted: Set[int] = set()
        left = self._await_local_work(timeout, interrupted)  # 3. + 4.
        for pool in (self._executors.coord, self._executors.seat):  # 5. queued coordinators/waves never start
            pool.shutdown(wait=False, cancel_futures=True)
        if left and self._await_local_work(pool_timeout, interrupted):
            logger.warning("Local runs still active after the close timeouts; closing adapters anyway")
        self._shutdown_step("Effect worker stop", functools.partial(self._effect_worker.stop, timeout=2.0))  # 5a.
        self._shutdown_step("Effect settlement", self.effects.settle_owner_shutdown)
        self._shutdown_step("Coalescer flush", self.log.coalescer.flush_all)  # 6.
        self._shutdown_step("Session pool close", functools.partial(  # 7.
            self._session_pool.close_all, timeout=DEFAULT_CLOSE_TIMEOUT_S))
        self._heartbeat.stop()  # 8.
        self._shutdown_step("Lease release", functools.partial(self.ledger.release_owner_leases, self._owner_id))
        if self._owns_log:  # 9.
            self._shutdown_step("Event log close", self.log.close)
