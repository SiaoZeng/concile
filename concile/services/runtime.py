"""Shared kernel of the orchestrator services (plan task 4D): boundary errors and the process-local state
several services read, each piece with exactly one owner.

| State | Owner | Writers | Readers |
|---|---|---|---|
| `ShutdownGate.closed` | `ShutdownGate` | `LifecycleService.close` | every service (admission) |
| `RunRegistry` (runs, seats, cancel events; `lock`) | `RunRegistry` | turns, waves, seat turns, room control | goals, lifecycle, instances, autopilot |
| `Executors.coord` / `Executors.seat` | `Executors` | composition root (tests may swap a pool) | turns, autopilot, catalog, waves; lifecycle shuts them down |
| lease heartbeat slots | `LeaseHeartbeat` | seat turns, the effect store's claim hook | the heartbeat thread |
| seat locks | `SeatLocks` | seat turns | room control (evicts a deleted room's locks) |

The Autopilot session registry is owned by `AutopilotService` (`concile/services/autopilot.py`); other
services reach it through the `AutopilotSessions` port. No class here holds service behavior.
"""

from __future__ import annotations

import concurrent.futures
import functools
import threading
from typing import Any, Callable, Dict, List, Optional, Set

from concile.execution_ledger import StaleLeaseOwnerError
from concile.i18n import resolve_locale, t
from concile.log import CRITICAL_LEASE_HEARTBEAT, RateLimiter, get_logger, warn_critical
from concile.turns.effects import RoomDeletionRejected  # noqa: F401 (re-exported boundary error)
from concile.turns.waves import InflightRun

logger = get_logger(__name__)
_hb_limiter = RateLimiter(interval=60.0)

# Heartbeat slot that keeps this owner's process lease alive while it has open effects.
_OWNER_LEASE_SLOT = "effects:owner-lease"
# Upper bound for a room's work to settle before a deletion gives up (`delete_room`; tests inject less).
ROOM_DELETE_IDLE_TIMEOUT_S = 20.0


class OrchestratorClosedError(RuntimeError):
    """Raised for new work submitted after `ConcileOrchestrator.close()` started."""


class InstanceRejected(ValueError):
    """An instance change refused before any write (busy, unknown, locked default, still used by a seat)."""


class InstanceBusyError(InstanceRejected):
    """A provider instance cannot change while one of its seats runs a turn."""


def effective_locale(log: Any, explicit: Optional[str] = None) -> str:
    """The locale of user-facing text: `explicit`, else the stored UI locale, else the default."""
    get_loc = getattr(log, "get_locale", None)
    stored = get_loc() if callable(get_loc) else ""
    return resolve_locale(explicit=explicit, stored=stored)


def safe_call(fn: Any, default: Any, *args: Any, **kwargs: Any) -> Any:
    """`fn(*args, **kwargs)`, or `default` when `fn` is None or raises (logged at debug)."""
    if fn is None:
        return default
    try:
        return fn(*args, **kwargs)
    except Exception:
        logger.debug("catalog provider call failed; using the default", exc_info=True)
        return default


def settle_effect(effects: Any, effect_id: Optional[str], status: str, error: Optional[str] = None) -> None:
    """Settle an own effect from a cleanup path (never raises; a failure is logged, shutdown settles it)."""
    if not effect_id:
        return
    try:
        effects.settle(effect_id, status, error)
    except Exception:
        logger.warning("could not settle effect %s as %s", effect_id, status, exc_info=True)


class ShutdownGate:
    """Admission of new work: open until `LifecycleService.close` closes it (its only writer)."""

    def __init__(self, log: Any) -> None:
        self._log = log
        self.closed = False

    def raise_if_closed(self) -> None:
        if self.closed:
            raise OrchestratorClosedError(t("dispatch.app.draining", effective_locale(self._log)))


class RunRegistry:
    """This process's in-flight bookkeeping for fast, race-free Stop (local + cross-process) and shutdown.

    Every field is read and written under `lock`, which also guards the Autopilot session registry and the
    room work counters (`RoomWorkService`).
    """

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.run_events: Dict[str, threading.Event] = {}
        self.room_cancel_events: Dict[str, List[threading.Event]] = {}
        self.inflight_runs: Dict[str, InflightRun] = {}
        self.active_seats: Dict[str, Dict[str, Any]] = {}
        self.cancelled_runs: Set[str] = set()


class Executors:
    """The orchestrator's thread pools: `coord` runs short dispatch, coordinator and catalog jobs, `seat` runs
    seat turns. Services read the attributes at use time, so a test may swap a pool."""

    def __init__(self) -> None:
        self.coord = concurrent.futures.ThreadPoolExecutor(max_workers=16, thread_name_prefix="concile-coord")
        self.seat = concurrent.futures.ThreadPoolExecutor(max_workers=24, thread_name_prefix="concile-chat")


class SeatLocks:
    """One in-process lock per `room:seat` (a seat runs one turn at a time)."""

    def __init__(self) -> None:
        self.locks: Dict[str, threading.Lock] = {}
        self._guard = threading.Lock()

    def get(self, room_id: str, handle: str) -> threading.Lock:
        key = f"{room_id}:{handle}"
        with self._guard:
            lk = self.locks.get(key)
            if lk is None:
                lk = threading.Lock()
                self.locks[key] = lk
            return lk

    def evict_room(self, room_id: str) -> None:
        prefix = f"{room_id}:"
        with self._guard:
            for k in [k for k in self.locks if k.startswith(prefix)]:
                self.locks.pop(k, None)


class LeaseHeartbeat:
    """The single worker-level lease heartbeat (one thread for every seat turn instead of one per turn).

    A slot is a callable returning the fences to renew; the effect store's claim hook adds the owner-lease
    slot that keeps this owner's process lease alive while it has open effects.
    """

    def __init__(self, ledger: Any, gate: ShutdownGate) -> None:
        self._ledger = ledger
        self._gate = gate
        self.lock = threading.Lock()
        self.slots: Dict[str, Any] = {}
        self.stop_event = threading.Event()
        self.thread: Optional[threading.Thread] = None
        self._effect_claims = 0  # claims seen by the owner-lease slot

    def register(self, slot_id: str, fences_fn: Any) -> None:
        with self.lock:
            if self._gate.closed:
                return
            self.slots[slot_id] = fences_fn
            if self.thread is None or not self.thread.is_alive():
                self.stop_event.clear()
                t_hb = threading.Thread(target=self._loop, daemon=True, name="concile-lease-hb")
                self.thread = t_hb
                t_hb.start()

    def unregister(self, slot_id: str) -> None:
        with self.lock:
            self.slots.pop(slot_id, None)

    def _loop(self) -> None:
        try:
            while not self.stop_event.wait(10.0):
                with self.lock:
                    if self._gate.closed or not self.slots:
                        if self.thread is threading.current_thread():
                            self.thread = None
                        return
                    items = list(self.slots.items())
                for slot_id, fences_fn in items:
                    try:
                        fences = fences_fn()
                        if fences:
                            self._ledger.heartbeat_leases(fences, ttl_seconds=45.0)
                    except StaleLeaseOwnerError:
                        with self.lock:
                            self.slots.pop(slot_id, None)
                    except Exception:  # noqa: BLE001 - counted and logged with traceback by warn_critical
                        # A failing heartbeat lets 45 s leases expire mid-turn: make it visible.
                        warn_critical(logger, CRITICAL_LEASE_HEARTBEAT, "lease heartbeat failed for slot %s", slot_id,
                                      limiter=_hb_limiter, key=slot_id)
                        continue
        finally:
            with self.lock:
                if self.thread is threading.current_thread():
                    self.thread = None

    def keep_owner_lease_alive(self, keep_lease: Callable[[], bool]) -> None:
        """After an effect claim: renew the process lease while `keep_lease()` reports open effects."""
        with self.lock:
            self._effect_claims += 1
        self.register(_OWNER_LEASE_SLOT, functools.partial(self._owner_lease_beat, keep_lease))

    def _owner_lease_beat(self, keep_lease: Callable[[], bool]) -> List[Any]:
        with self.lock:
            seen = self._effect_claims
        if not keep_lease():
            with self.lock:
                if self._effect_claims == seen:  # no claim raced the check: nothing left to keep alive
                    self.slots.pop(_OWNER_LEASE_SLOT, None)
        return []

    def stop(self) -> None:
        with self.lock:
            self.stop_event.set()
            self.slots.clear()
            hb_thread, self.thread = self.thread, None
        if hb_thread is not None and hb_thread.is_alive() and hb_thread is not threading.current_thread():
            hb_thread.join(timeout=1.0)
