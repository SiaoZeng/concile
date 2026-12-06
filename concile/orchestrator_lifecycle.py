"""Orchestrator shutdown: admission control and the ordered, bounded `close()` (plan v1.1 Anhang C.5).

Order (extended for Autopilot rolling waves, delta sota-1.2 §3 1D / T-1):

1. Admission closed: `send_message` / `steer_seat` raise `OrchestratorClosedError`. Autopilot
   coordinators start their next wave through `send_message`, so no new wave is admitted either.
2. Scheduler stopped.
3. Pending interactions denied; every local run (`_inflight_runs`, incl. its seat events) and every
   Autopilot session (`_autopilot_sessions`, incl. its `wakeup_cb`) is cancelled; each live provider
   turn is interrupted once.
4. Bounded wait (`timeout`) until coordinator loops (`_coord_pool`) and seat turns / rolling waves
   (`_pool`) have finished.
5. Both pools `shutdown(cancel_futures=True)`: work still queued never starts. A dropped rolling-wave
   seat completes through its future's done callback as `interrupted` (`error.interrupted_shutdown`),
   so its Autopilot coordinator sees the wave finish and stops with reason `shutdown` instead of
   waiting forever (which would block interpreter exit). A dropped coordinator job leaves its run
   `running` in the database; startup reaping (`EventLog.reap_orphaned_runs`) turns its seats into
   `interrupted` once this process is gone. A second bounded wait (`pool_timeout`) covers jobs that
   were already running.
6. Coalescer flushed: buffered seat-run state (`SeatCoalescer.flush_all`) is written.
7. Sessions closed through the session pool (Anhang C.5 step 6, `providers.pool.SessionPool.close_all`): every
   pooled provider process in parallel, each bounded by 5 s with process-group escalation (SIGKILL), then every
   adapter the pool owns (default instances and the other instances' adapters) in parallel with the same bound.
8. Lease heartbeat stopped and this owner's leases released.
9. Event log closed, but only when the orchestrator created it.
"""

from __future__ import annotations

import functools
import threading
import time
from typing import Any, Callable, Dict, List, Set

from concile.i18n import t
from concile.log import get_logger
from concile.providers.pool import DEFAULT_CLOSE_TIMEOUT_S

logger = get_logger(__name__)

_POLL_S = 0.05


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
        self._raise_if_closed()  # step 1: also stops Autopilot coordinators from launching new waves
        return super().send_message(**kwargs)  # type: ignore[misc]

    def steer_seat(self, room_id: str, text: str, **kwargs: Any) -> Dict[str, Any]:
        self._raise_if_closed()
        return super().steer_seat(room_id, text, **kwargs)  # type: ignore[misc]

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
                for ev in [info["cancel_ev"], *(info.get("seat_cancel_evs") or {}).values()]:
                    ev.set()
            for entries in self._autopilot_sessions.values():
                for entry in entries:
                    entry["cancel_ev"].set()
                    cb = entry.get("wakeup_cb")
                    if callable(cb):
                        wakers.append(cb)
            active = [(key, info) for key, info in self._active_seats.items() if id(info) not in interrupted]
        for cb in wakers:
            self._shutdown_step("Autopilot coordinator wakeup", cb)
        for key, info in active:
            interrupted.add(id(info))
            self._shutdown_step(f"Interrupt of {key}", functools.partial(self._adapter_cancel, key, info))

    def _pending_local_work(self) -> int:
        """Runs (incl. rolling waves) and Autopilot coordinator loops of this process still alive."""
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
        self._shutdown_step("Coalescer flush", self.log.coalescer.flush_all)  # 6.
        self._shutdown_step("Session pool close", functools.partial(  # 7.
            self._session_pool.close_all, timeout=DEFAULT_CLOSE_TIMEOUT_S))
        self._stop_lease_heartbeat()  # 8.
        self._shutdown_step("Lease release", functools.partial(self.ledger.release_owner_leases, self._owner_id))
        if self._owns_log:  # 9.
            self._shutdown_step("Event log close", self.log.close)
