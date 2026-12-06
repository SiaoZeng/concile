"""`threading.Event`-based sequencing for replay and characterization tests (no sleeps).

Two primitives keyed by label:

- **Gate** (registered up front): a transcript ``emit_inbound`` entry (or any harness hook) whose
  label is a registered gate blocks in `before(label)` until the test calls `release(label)`.
  `wait_reached(label)` lets the test observe that the producer arrived at the gate.
- **Checkpoint** (implicit, every label): `mark(label)` records that an entry/hook completed;
  `wait_passed(label)` blocks until then.

Timeouts on the waiting side are failure guards only (a broken sequence fails loudly instead of
hanging the suite); they never order events. The default is generous so heavily loaded CI hosts
running other test suites in parallel do not produce false failures.
"""

from __future__ import annotations

import threading
from typing import Dict, Iterable, List, Optional

DEFAULT_TIMEOUT = 20.0


class GateTimeout(AssertionError):
    """A gate/checkpoint was not reached within the failure-guard timeout."""


class ReplayGates:
    def __init__(self, gates: Iterable[str] = (), *, timeout: float = DEFAULT_TIMEOUT) -> None:
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._timeout = float(timeout)
        self._release: Dict[str, threading.Event] = {}
        self._reached: Dict[str, threading.Event] = {}
        self._passed: Dict[str, threading.Event] = {}
        self._abort = threading.Event()
        self.history: List[str] = []
        for label in gates:
            self.add_gate(label)

    # ------------------------------------------------------------------ registration
    def add_gate(self, label: str) -> None:
        with self._lock:
            if label in self._release:
                raise ValueError(f"duplicate gate label {label!r}")
            self._release[label] = threading.Event()
            self._reached.setdefault(label, threading.Event())

    def is_gate(self, label: Optional[str]) -> bool:
        with self._lock:
            return bool(label) and label in self._release

    def _event(self, table: Dict[str, threading.Event], label: str) -> threading.Event:
        with self._cond:
            ev = table.get(label)
            if ev is None:
                ev = threading.Event()
                table[label] = ev
            return ev

    # ------------------------------------------------------------------ producer side
    def before(self, label: Optional[str], abort: Optional[threading.Event] = None) -> bool:
        """Block at gate `label` until released. Returns False when aborted instead of released."""
        if not label or not self.is_gate(label):
            return True
        self._event(self._reached, label).set()
        with self._cond:
            self.history.append(f"reached:{label}")
            release_ev = self._release[label]
            # Woken by release()/release_all()/abort()/wake(); no polling.
            while not release_ev.is_set():
                if self._abort.is_set() or (abort is not None and abort.is_set()):
                    return False
                self._cond.wait()
        return True

    def wake(self) -> None:
        """Re-evaluate blocked producers (called when a producer's own abort event was set)."""
        with self._cond:
            self._cond.notify_all()

    def mark(self, label: Optional[str]) -> None:
        if not label:
            return
        with self._lock:
            self.history.append(f"passed:{label}")
        self._event(self._passed, label).set()

    # ------------------------------------------------------------------ test side
    def release(self, label: str) -> None:
        with self._cond:
            ev = self._release.get(label)
            if ev is None:
                raise KeyError(f"unknown gate {label!r}")
            self.history.append(f"released:{label}")
            ev.set()
            self._cond.notify_all()

    def release_all(self) -> None:
        with self._cond:
            for ev in self._release.values():
                ev.set()
            self._cond.notify_all()

    def abort(self) -> None:
        """Unblock every producer waiting at a gate (teardown)."""
        with self._cond:
            self._abort.set()
            self._cond.notify_all()

    def reached(self, label: str) -> bool:
        return self._event(self._reached, label).is_set()

    def passed(self, label: str) -> bool:
        return self._event(self._passed, label).is_set()

    def wait_reached(self, label: str, timeout: Optional[float] = None) -> None:
        if not self._event(self._reached, label).wait(self._timeout if timeout is None else timeout):
            raise GateTimeout(f"gate {label!r} was never reached; history={self.history}")

    def wait_passed(self, label: str, timeout: Optional[float] = None) -> None:
        if not self._event(self._passed, label).wait(self._timeout if timeout is None else timeout):
            raise GateTimeout(f"checkpoint {label!r} was never passed; history={self.history}")


def wait_event(ev: threading.Event, what: str, timeout: float = DEFAULT_TIMEOUT) -> None:
    """Wait for a plain event with a failure guard and a descriptive error."""
    if not ev.wait(timeout):
        raise GateTimeout(f"timed out waiting for {what}")


def join_thread(thread: threading.Thread, what: str, timeout: float = DEFAULT_TIMEOUT) -> None:
    thread.join(timeout)
    if thread.is_alive():
        raise GateTimeout(f"thread for {what} did not finish")
