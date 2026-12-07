"""The Autopilot coordinator (plan task 4C, part b).

`AutopilotSession` is the process-local registry entry of a running Autopilot session
(`_autopilot_sessions[room_id]`): Stop, supersession, shutdown and provider continuations reach the
session through it.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Set


@dataclass(eq=False)
class AutopilotSession:
    """A running Autopilot session (`_autopilot_sessions[room_id]`); identity semantics.

    `run_id` is the session's newest live run, `run_ids` every live run (its waves); a run leaves the set
    when it is finalized. Mutable fields are read and written under the orchestrator's `_run_lock`.
    """

    cancel_ev: threading.Event  # Stop / shutdown: the session ends after its waves drained
    superseded_ev: threading.Event  # a newer session of the room took over: no further wave
    participants: List[str]
    run_id: str = ""
    run_ids: Set[str] = field(default_factory=set)
    wakeup_cb: Optional[Callable[[], None]] = None  # re-enters the coordinator (stop, supersession, close)
    rolling_multi_writer: bool = False  # parallel writers of a rolling session share the workspace
    late_continuations: Dict[str, List[str]] = field(default_factory=dict)  # receiving seat -> late sources
