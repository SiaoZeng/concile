"""Orchestrator start-up recovery (plan Anhang C.4), admission control and the ordered, bounded `close()` (C.5).

Start-up (`recover_before_dispatch`, before the owner exposes mutating entry points; when the `EventLog`
opened, migrations ran and the runs of dead PIDs were reaped (C.4 step 1); the caller starts the scheduler
afterwards, C.4 step 5):

1. Effects of gone owners (`EffectStore.recover`): process-bound ones `cancelled`, runs still `running`
   (owner gone by lease, PID reused) interrupted and the owner's non-goal leases released; non-process-bound
   ones back to ownerless `pending` (C.4 steps 2-3).
2. Interactions, request journal and goal reconciliation (as before).
3. The effect worker replays the released non-process-bound effects, e.g. an interrupted room deletion (step 4).

Order (extended for Autopilot rolling waves, delta sota-1.2 §3 1D / T-1):

1. Admission closed: `send_message` / `steer_seat` raise `OrchestratorClosedError`. An Autopilot
   coordinator's next wave (`_launch_autopilot_wave`) checks the same flag, so no new wave is admitted either.
2. Scheduler stopped.
3. Pending interactions denied; every local run (`_inflight_runs`, incl. its seat events) and every
   Autopilot session (`_autopilot_sessions`, incl. its `wakeup_cb`, which re-enters its coordinator)
   is cancelled; each live provider turn is interrupted once.
4. Bounded wait (`timeout`) until runs and Autopilot sessions have ended: their seats (`_pool`) finish,
   settle their waves and step the coordinators, which end their sessions once no seat runs any more
   (no thread waits for a session; the dispatch jobs on `_coord_pool` are short).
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
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Set

from concile.i18n import t
from concile.log import get_logger
from concile.providers.pool import DEFAULT_CLOSE_TIMEOUT_S

logger = get_logger(__name__)

_POLL_S = 0.05
# Heartbeat slot that keeps this owner's process lease alive while it has open effects.
_OWNER_LEASE_SLOT = "effects:owner-lease"


class OrchestratorClosedError(RuntimeError):
    """Raised for new work submitted after `ConcileOrchestrator.close()` started."""


class OrchestratorLifecycleMixin:
    """Admission guard and ordered shutdown; must precede the turn/cancel mixins in the MRO."""

    def _raise_if_closed(self) -> None:
        if self._closed:
            raise OrchestratorClosedError(t("dispatch.app.draining", self._effective_locale()))

    def _shutting_down(self) -> bool:
        """True once `close()` started or the worker drains; Autopilot then stops with reason `shutdown`."""
        admission = getattr(getattr(self, "scheduler", None), "admission", None)
        return bool(self._closed or (admission is not None and admission.is_draining()))

    def send_message(self, **kwargs: Any) -> Dict[str, Any]:
        self._raise_if_closed()  # step 1 (Autopilot waves: `_launch_autopilot_wave` checks it too)
        return super().send_message(**kwargs)  # type: ignore[misc]

    def steer_seat(self, room_id: str, text: str, **kwargs: Any) -> Dict[str, Any]:
        self._raise_if_closed()
        return super().steer_seat(room_id, text, **kwargs)  # type: ignore[misc]

    # ------------------------------------------------------------------ effects: recovery, owner lease, settle

    def recover_before_dispatch(self) -> None:
        """Start-up recovery in the order of the module docstring (plan Anhang C.4)."""
        self.effects.recover()
        super().recover_before_dispatch()  # type: ignore[misc]
        self._effect_worker.kick()

    _effect_claims = 0  # claims seen by the owner-lease heartbeat slot (instance attribute once set)

    def _keep_owner_lease_alive(self) -> None:
        """After a claim: the shared lease heartbeat renews the process lease while this owner has open effects."""
        with self._hb_lock:
            self._effect_claims += 1
        self._register_hb_slot(_OWNER_LEASE_SLOT, self._owner_lease_beat)

    def _owner_lease_beat(self) -> List[Any]:
        with self._hb_lock:
            seen = self._effect_claims
        if not self.effects.keep_owner_lease():
            with self._hb_lock:
                if self._effect_claims == seen:  # no claim raced the check: nothing left to keep alive
                    self._hb_slots.pop(_OWNER_LEASE_SLOT, None)
        return []

    def _settle_effect(self, effect_id: Optional[str], status: str, error: Optional[str] = None) -> None:
        """Settle an own effect from a cleanup path (never raises; a failure is logged, shutdown settles it)."""
        if not effect_id:
            return
        try:
            self.effects.settle(effect_id, status, error)
        except Exception:
            logger.warning("could not settle effect %s as %s", effect_id, status, exc_info=True)

    # ------------------------------------------------------------------ adapter ownership (session pool)

    def _register_adapter_hooks(self, adapter: Any) -> None:
        """Every instance adapter the orchestrator binds is owned by its session pool (sessions, close)."""
        self._session_pool.adopt(adapter)
        super()._register_adapter_hooks(adapter)  # type: ignore[misc]

    def _close_adapter(self, adapter: Any) -> None:
        """An adapter of a changed or removed instance: the pool closes its sessions and the adapter."""
        self._session_pool.retire(adapter)

    def session_pool_metrics(self) -> Dict[str, Any]:
        """Sizes and eviction counters of the session pool (`worker/status`)."""
        return self._session_pool.metrics()

    # ------------------------------------------------------------------ shutdown helpers

    def _shutdown_step(self, what: str, fn: Callable[[], Any]) -> None:
        try:
            fn()
        except Exception:
            logger.warning("%s failed during orchestrator close", what, exc_info=True)

    def _cancel_local_work(self, interrupted: Set[int]) -> None:
        """Set every run/seat/Autopilot cancel event, wake coordinators, interrupt each live turn once."""
        wakers: List[Callable[[], Any]] = []
        with self._run_lock:
            for info in self._inflight_runs.values():
                for ev in [info.cancel_ev, *info.seat_cancel_evs.values()]:
                    ev.set()
            for entries in self._autopilot_sessions.values():
                for entry in entries:
                    entry.cancel_ev.set()
                    if entry.wakeup_cb is not None:
                        wakers.append(entry.wakeup_cb)
            active = [(key, info) for key, info in self._active_seats.items() if id(info) not in interrupted]
        for cb in wakers:
            self._shutdown_step("Autopilot coordinator wakeup", cb)
        for key, info in active:
            interrupted.add(id(info))
            self._shutdown_step(f"Interrupt of {key}", functools.partial(self._adapter_cancel, key, info))

    def _pending_local_work(self) -> int:
        """Runs (every wave) and Autopilot sessions of this process still alive."""
        with self._run_lock:
            runs = set(self._inflight_runs)
            runs.update(rid for rid, ev in self._run_events.items() if not ev.is_set())
            sessions = sum(len(entries) for entries in self._autopilot_sessions.values())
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

    def _deny_pending_interactions(self) -> None:
        with self._interaction_waiters_lock:
            waiters = list(self._interaction_waiters.items())
        for iid, (ev, box) in waiters:
            self._shutdown_step("Interaction cancel", functools.partial(
                self.ledger.cancel_pending_interactions, interaction_id=iid))
            box.setdefault("response", {"decision": "deny", "cancelled": True})
            ev.set()

    def _stop_lease_heartbeat(self) -> None:
        with self._hb_lock:
            self._hb_stop.set()
            self._hb_slots.clear()
            hb_thread, self._hb_thread = self._hb_thread, None
        if hb_thread is not None and hb_thread.is_alive() and hb_thread is not threading.current_thread():
            hb_thread.join(timeout=1.0)

    # ------------------------------------------------------------------ close

    def close(self, *, timeout: float = 15.0, pool_timeout: float = 5.0) -> None:
        """Idempotent shutdown in the order documented in this module (`timeout`/`pool_timeout` in seconds)."""
        with self._reconcile_lock:
            if self._closed:
                return
            self._closed = True  # 1. admission
        self._shutdown_step("Scheduler stop", functools.partial(self.scheduler.stop, timeout=2.0))  # 2.
        self._deny_pending_interactions()  # 3.
        interrupted: Set[int] = set()
        left = self._await_local_work(timeout, interrupted)  # 3. + 4.
        for pool in (self._coord_pool, self._pool):  # 5. queued coordinators/waves never start
            pool.shutdown(wait=False, cancel_futures=True)
        if left and self._await_local_work(pool_timeout, interrupted):
            logger.warning("Local runs still active after the close timeouts; closing adapters anyway")
        self._shutdown_step("Effect worker stop", functools.partial(self._effect_worker.stop, timeout=2.0))  # 5a.
        self._shutdown_step("Effect settlement", self.effects.settle_owner_shutdown)
        self._shutdown_step("Coalescer flush", self.log.coalescer.flush_all)  # 6.
        self._shutdown_step("Session pool close", functools.partial(  # 7.
            self._session_pool.close_all, timeout=DEFAULT_CLOSE_TIMEOUT_S))
        self._stop_lease_heartbeat()  # 8.
        self._shutdown_step("Lease release", functools.partial(self.ledger.release_owner_leases, self._owner_id))
        if self._owns_log:  # 9.
            self._shutdown_step("Event log close", self.log.close)
