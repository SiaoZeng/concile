"""Waves: one run of a round and the process-local records of a running run (plan task 4C, part b).

`InflightRun` is the in-memory state of a run while it executes (`_inflight_runs[run_id]`): its cancel
events, the serial order of its seats and the guidance queued for seats that have not started yet. Stop,
queued notes and shutdown read and write it under `serial_lock` / the orchestrator's `_run_lock`.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from typing import Any, Dict, List, Set


@dataclass(eq=False)
class InflightRun:
    """Process-local state of a running run (`_inflight_runs[run_id]`); identity semantics."""

    room_id: str
    cancel_ev: threading.Event
    seat_cancel_evs: Dict[str, threading.Event]
    locale: str
    serial_lock: threading.Lock = field(default_factory=threading.Lock)
    pending_serial_seats: Set[str] = field(default_factory=set)  # serial writers that have not started yet
    unstarted_seats: Set[str] = field(default_factory=set)  # every seat before its projection (not workflows)
    serial_cancelled_seats: Set[str] = field(default_factory=set)  # queued serial seats a Stop cancelled
    pending_guidance: Dict[str, List[Dict[str, Any]]] = field(default_factory=dict)  # queued notes per seat
    native_slash_handles: Set[str] = field(default_factory=set)  # seats whose CLI expands the slash command
    serial_current_seat: str = ""  # the serial writer the queued seats wait for
    cancelled_seats: Set[str] = field(default_factory=set)  # seats a seat-targeted Stop cancelled
