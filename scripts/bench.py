#!/usr/bin/env python3
"""Concile benchmark gate (G-perf): deterministic mock benchmarks of the orchestration hot paths.

Runs entirely in-process with fake provider adapters (no real CLIs, no network) against a fresh
SQLite database inside a temporary directory. `HOME`, `CONCILE_DATA_DIR`, `CODEX_HOME` and
`HERMES_HOME` are redirected into that directory for the duration of the bench so the user's
`~/.concile` and home-directory discovery (`~/gh`, skills) are never read or written.

Metrics (each scenario is executed in `RUNS` independent runs on a fresh database; the reported
`value` is the median of the per-run values, `runs` holds the raw per-run values):

* `turn_{2,4}seat_overhead_ms` (timing): steady-state `send_message(..., wait_seconds=...)` wall time
  of one parallel chat turn minus the critical-path fake-adapter time (max over seats of the time
  the fake spent in its own code; orchestrator callbacks such as `on_delta` count as overhead).
  Each run does `TURN_WARMUP` warm-up turns, then the median of `TURN_ITERATIONS` measured turns.
* `turn_{2,4}seat_write_txns` (counter): SQLite write transactions (`BEGIN IMMEDIATE`) issued by
  non-background threads during one turn with the seats sequenced (`SeatSequencer`: seat k starts
  once seat k-1 settled the run, so no peer is mid-turn at a transition and the count and bytes are
  deterministic; the timing turns keep free parallelism), counted at the single write chokepoint
  `EventLog._write_impl` (used by both `_write` and `_write_quiet`). Writes issued by the
  timer-driven `concile-db-flusher` thread are timing-dependent and are reported separately as
  `turn_{2,4}seat_flusher_txns` (informational, not gated).
* `turn_{2,4}seat_write_bytes` (bytes): logical write volume of the same foreground transactions:
  UTF-8 bytes of the text/blob parameters (8 per number) of every non-`SELECT` statement (see
  `TxnCounter`). Measures write amplification, e.g. re-serializing every seat's state per update.
  The flusher's share is `turn_{2,4}seat_flusher_bytes` (informational).
* `autopilot_2seat_2round_{overhead_ms,write_txns,flusher_txns,write_bytes,flusher_bytes}`: one user message in a 2-seat room
  with `auto_mode=complete` that the Autopilot coordinator drives through two rolling waves (fakes
  answer `status=continue`, then `status=done`; stop reason `quorum_done`). Overhead is the wall
  time minus the per-round critical-path fake time summed over both rounds; write transactions are
  counted like the plain turns (the coordinator thread is a foreground thread).
* `poll_incremental_{bytes,ms}`: one `concile_app_state` JSON-RPC call exactly as the UI issues it
  (`compact`, `after_seq`, `known_version`, `known_rooms_hash`, `known_runs_hash`) right after a
  2-seat turn completed. Bytes are the compact UTF-8 JSON-RPC reply (the HTTP bridge wire encoding).
* `poll_unchanged_{bytes,ms}`: follow-up polls with the updated cursor (short-circuit path;
  `UNCHANGED_POLLS_PER_ITERATION` samples per iteration because a single call takes only ~10 us).
* `idle_wakeups` (counter, must be 0): returns from blocking waits (`threading.Condition.wait`, and
  therefore `Event.wait`/`Timer`, plus `time.sleep`) in background threads created by the bench,
  during an `IDLE_WINDOW_S` idle window that starts `IDLE_SETTLE_S` after the last turn. The
  settle time exceeds the flusher's 0.25 s coalescing timer, which still fires once after a turn.
* `idle_timed_waiters` (counter): background threads that, at the end of the idle window, are
  blocked in a wait WITH a timeout, i.e. threads that will wake up again without any external
  event (idle pollers). Their names/timeouts are listed in `details` for diagnosis.
* `catalog_warm_ms` (timing): `get_catalog()` served from the warm provider cache (median of
  `CATALOG_ITERATIONS` calls after one cold load).

Comparison rule (`compare()`), applied per metric against `tests/bench_baseline.json`:

* timing  : fail if  current > baseline + max(TIMING_REL_TOL * baseline, TIMING_ABS_FLOOR_MS)
            (+10 % with an absolute floor so sub-millisecond values are not flagged on jitter).
* bytes   : fail if  current > baseline + max(BYTES_REL_TOL * baseline, BYTES_ABS_FLOOR)
            (payloads embed float timestamps/ids whose JSON length varies by a few bytes).
* counter : fail if  current > baseline (exact: write transactions, wakeups, idle pollers).
Values below the baseline are reported as `improved` and never fail; adopt them with
`--update-baseline` (on a quiet machine). Timing values depend on the interpreter (CPython 3.14
is ~30 % faster here than 3.9) and the CPU, so timing metrics are only gated when the baseline's
`implementation`, Python major.minor, `machine` and `cpu_model` match the running environment;
otherwise they are reported as `skipped` with the reason, while counters/bytes stay gated.
Record the baseline with the interpreter that runs the test gate (Python 3.9, see below).
`--update-baseline` stores the 1/5/15-minute load average in the metadata and warns when the
1-minute load exceeds `LOAD_WARN`: absolute timings recorded under load are not reproducible.

Interleaved A/B timing gate (`--ab [REF]`, used by `tests/test_concile_bench.py`):

Absolute timings drift with machine load (a shared laptop measured the unchanged baseline code
+15 % slower a few hours after recording it), so the default timing gate compares the current
working tree (B) against the production code of a reference commit (A, default: the baseline's
`metadata.git_commit`) measured on the same machine at the same time. REF is checked out into a
temporary detached `git worktree` under the system temp dir (always removed, also on error or
Ctrl-C). Both sides are measured with THIS harness, each measurement in a fresh interpreter
subprocess (`--ab-worker`, imports `concile` from the side's root) so imports, caches and
allocator state never leak between A and B. Measurements are interleaved A B | B A | A B ... for
`AB_ROUNDS` rounds (`AB_RUNS` scenario runs each); both measurements of round r run with
PYTHONHASHSEED = AB_HASH_SEED + r (randomised per-process dict/set layout was the dominant noise
source: same code vs itself showed up to +22 % with random seeds). Per timing metric:

* timing  : delta = median_r(B_r / A_r) - 1  (paired median ratio; per-side medians are reported)
            fail if  delta > max(AB_REL_TOL, AB_ABS_FLOOR_MS / median(A))
            (+10 %; the 1 us floor only absorbs sub-microsecond noise of the ~5 us unchanged poll).
            A failing scenario is re-measured with fresh interleaved rounds up to `AB_RETRIES`
            times; the attempt with the lowest delta is kept (a real slowdown fails all).
* counters/bytes are deterministic and stay gated against `tests/bench_baseline.json` exactly as
  in `--compare` (in-process, `gate(..., timing=False)`); A vs B values are reported as `info`.

Measured on the M5 Max at load 3.5-5 (10 rounds x 1 run, ~11 s per A/B): same code vs itself
|delta| <= 8.4 % over 14 repetitions x 5 metrics; injected +20 % slowdown: delta +15.7..+31.6 %.
Re-measured on the sota-1.2 line (6 timing metrics incl. Autopilot, load 4.2-5.1 with six other
agents running, ~40 s per A/B): production-identical code vs itself -1.4..+9.4 % over 3 A/B runs
(18 deltas; one retry needed); injected +20 % slowdown: +15.8..+26.1 %, all 6 flagged without retry.

The harness must be able to drive REF's production code; when a refactoring changes the APIs the
harness uses, re-record the baseline at the new commit (`--update-baseline` on a committed tree).
`--inject-slowdown` applies to side B only in `--ab` mode.

Usage (from the repository root, Python 3.9+ stdlib only; `PY` = the G-test interpreter
`uv run --python 3.9 --no-project python`, which neither creates a venv nor a lock file):
    PY scripts/bench.py --update-baseline --code-ref REF  # (re-)record tests/bench_baseline.json for REF
    PY scripts/bench.py --ab               # timing A/B vs baseline commit + counter gate
    PY scripts/bench.py --ab HEAD~3 --rounds 8   # A/B against another commit
    PY scripts/bench.py --compare          # absolute gate against the baseline file
    python3 scripts/bench.py               # print current metrics as JSON
    python3 scripts/bench.py --compare --inject-slowdown 0.2   # demonstrate that the gate trips
    python3 scripts/bench.py --ab HEAD --inject-slowdown 0.2   # same code, B slowed: A/B trips
"""

from __future__ import annotations

import argparse
import contextlib
import datetime
import json
import os
import platform
import shutil
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional, Sequence, Tuple

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

BASELINE_PATH = ROOT / "tests" / "bench_baseline.json"
SCHEMA_VERSION = 1

RUNS = 3
TURN_WARMUP = 3
TURN_ITERATIONS = 11
STREAM_DELTAS = 8
POLL_WARMUP_TURNS = 3
POLL_ITERATIONS = 11
UNCHANGED_POLLS_PER_ITERATION = 5
IDLE_WARMUP_TURNS = 2
# Longer than the flusher's coalescing timer (STREAM_FLUSH_INTERVAL = 0.25 s) so the stale
# post-turn flush timer is part of the turn tail, not of the idle window.
IDLE_SETTLE_S = 0.5
IDLE_WINDOW_S = 1.0
CATALOG_ITERATIONS = 101
TURN_WAIT_SECONDS = 30

TIMING_REL_TOL = 0.10
TIMING_ABS_FLOOR_MS = 0.02
BYTES_REL_TOL = 0.01
BYTES_ABS_FLOOR = 16

# Interleaved A/B timing gate (see module docstring).
AB_ROUNDS = 10
AB_RUNS = 1
AB_RETRIES = 1
AB_REL_TOL = 0.10
AB_ABS_FLOOR_MS = 0.001
AB_WORKER_TIMEOUT_S = 600
# PYTHONHASHSEED of round r is AB_HASH_SEED + r for both sides, so each A/B pair shares its layout.
AB_HASH_SEED = 1
# 1-minute load average above which `--update-baseline` warns that timings are not reproducible.
LOAD_WARN = 1.0

PROVIDERS = ("antigravity", "codex", "claude", "hermes", "opencode", "pi", "acp", "hermes_acp")
SEATS_2 = ("antigravity", "codex")
SEATS_4 = ("antigravity", "codex", "claude", "hermes")
# Access modes the default transports can enforce (mirrors the standard seats used by the test suite).
SEAT_ACCESS = {"antigravity": "turbo", "codex": "full-access", "claude": "read-only", "hermes": "full-access"}
# Runtime capability attributes of the real adapters that the registry consults to pick a seat's dispatch
# path (capabilities themselves are declared by the drivers). The fakes advertise the production defaults so
# every seat takes the default route of a real install (Antigravity: native ACP transport via `run_acp_turn`).
# `supports_mid_turn_steering` is deliberately not advertised: live-steer needs a user message while a turn is
# running, which no scenario does, and the fakes implement no `steer_turn`.
FAKE_CAPABILITIES: Dict[str, Dict[str, bool]] = {
    "antigravity": {"supports_acp_transport": True},
}
# Autopilot scenario: a 2-seat room in `complete` mode. Round 1 every seat answers
# `[CONCILE_STATUS status=continue]` (the coordinator starts a second wave), round 2 `status=done`
# (cross-seat quorum, stop reason `quorum_done`). `auto_max_rounds` is set to the same bound.
AUTOPILOT_SEATS = SEATS_2
AUTOPILOT_STATUS_SCRIPT = ("continue", "done")
AUTOPILOT_ROUNDS = len(AUTOPILOT_STATUS_SCRIPT)

# metric name -> (kind, unit, scenario that produces it, absolute counter tolerance)
# Write counters and bytes are measured with the seats sequenced (`SeatSequencer`): with free
# parallelism, seats race their status transitions into one flush (the 4-seat turn measured 45-47
# transactions) and pick up a varying number of peer streaming partials (bytes moved by 2-25 %), so
# every counter is compared exactly.
METRICS: Dict[str, Tuple[str, str, str, float]] = {
    "turn_2seat_overhead_ms": ("timing", "ms", "turn_2seat", 0.0),
    "turn_2seat_write_txns": ("counter", "txns", "turn_2seat", 0.0),
    "turn_2seat_flusher_txns": ("info", "txns", "turn_2seat", 0.0),
    "turn_2seat_write_bytes": ("bytes", "B", "turn_2seat", 0.0),
    "turn_2seat_flusher_bytes": ("info", "B", "turn_2seat", 0.0),
    "turn_4seat_overhead_ms": ("timing", "ms", "turn_4seat", 0.0),
    "turn_4seat_write_txns": ("counter", "txns", "turn_4seat", 0.0),
    "turn_4seat_flusher_txns": ("info", "txns", "turn_4seat", 0.0),
    "turn_4seat_write_bytes": ("bytes", "B", "turn_4seat", 0.0),
    "turn_4seat_flusher_bytes": ("info", "B", "turn_4seat", 0.0),
    "autopilot_2seat_2round_overhead_ms": ("timing", "ms", "autopilot", 0.0),
    "autopilot_2seat_2round_write_txns": ("counter", "txns", "autopilot", 0.0),
    "autopilot_2seat_2round_flusher_txns": ("info", "txns", "autopilot", 0.0),
    "autopilot_2seat_2round_write_bytes": ("bytes", "B", "autopilot", 0.0),
    "autopilot_2seat_2round_flusher_bytes": ("info", "B", "autopilot", 0.0),
    "poll_incremental_bytes": ("bytes", "B", "poll", 0.0),
    "poll_incremental_ms": ("timing", "ms", "poll", 0.0),
    "poll_unchanged_bytes": ("bytes", "B", "poll", 0.0),
    "poll_unchanged_ms": ("timing", "ms", "poll", 0.0),
    "idle_wakeups": ("counter", "wakeups", "idle", 0.0),
    "idle_timed_waiters": ("counter", "threads", "idle", 0.0),
    "catalog_warm_ms": ("timing", "ms", "catalog", 0.0),
}
SCENARIOS = ("turn_2seat", "turn_4seat", "autopilot", "poll", "idle", "catalog")
# Scenarios that produce timing metrics (the idle scenario only yields deterministic counters).
AB_SCENARIOS = tuple(s for s in SCENARIOS if any(k == "timing" and sc == s for k, _u, sc, _t in METRICS.values()))


# --------------------------------------------------------------------------- fakes


class FakeAdapter:
    """In-memory provider adapter usable for every Concile provider slot (catalog + turns).

    `run_turn` binds a session, acknowledges context delivery and streams `STREAM_DELTAS` deltas
    through the orchestrator callbacks, like a real adapter does, but performs no I/O. The time
    spent in the fake's own code (excluding orchestrator callbacks) is recorded per call so the
    harness can subtract it from the turn wall time. It advertises the real adapter's dispatch
    capabilities (`FAKE_CAPABILITIES`), so Antigravity seats arrive through `run_acp_turn`. With a
    status script (`script_status`) the k-th answer ends with `[CONCILE_STATUS status=<k-th entry>]`,
    which drives the Autopilot coordinator deterministically.
    """

    def __init__(self, provider: str) -> None:
        self.provider = provider
        self._lock = threading.Lock()
        self.self_times: List[float] = []
        self.turns = 0
        self._status_script: Tuple[str, ...] = ()
        self._status_calls = 0
        for name, value in FAKE_CAPABILITIES.get(provider, {}).items():
            setattr(self, name, value)

    def script_status(self, statuses: Sequence[str]) -> None:
        """Answer the next `len(statuses)` turns with these trailing Autopilot status tags."""
        with self._lock:
            self._status_script = tuple(statuses)
            self._status_calls = 0

    def is_available(self) -> bool:
        return True

    def health(self) -> Dict[str, Any]:
        return {"available": True}

    def list_models(self, force_refresh: bool = False, **_kw: Any) -> List[Dict[str, Any]]:
        _ = force_refresh
        return [{"id": f"{self.provider}-bench", "displayName": self.provider, "defaultEffort": "medium",
                 "efforts": ["low", "medium", "high"]}]

    def list_seats(self) -> List[Dict[str, Any]]:
        return [{"handle": self.provider, "target": "default", "model": "", "available": True}]

    def list_agents(self) -> List[Dict[str, Any]]:
        return []

    def run_turn(self, prompt: str, **kw: Any) -> Dict[str, Any]:
        t_start = time.perf_counter()
        in_callbacks = 0.0

        def _cb(name: str, *args: Any) -> None:
            nonlocal in_callbacks
            fn = kw.get(name)
            if fn is None:
                return
            c0 = time.perf_counter()
            fn(*args)
            in_callbacks += time.perf_counter() - c0

        with self._lock:
            self.turns += 1
            call = self._status_calls
            self._status_calls += 1
            status = self._status_script[call] if call < len(self._status_script) else ""
        tid = (
            kw.get("thread_id") or kw.get("conversation_id") or kw.get("session_id")
            or f"{self.provider}_bench_thread"
        )
        _cb("on_session_bound", tid, f"{self.provider}_bench")
        _cb("on_context_delivered")
        text = ""
        for i in range(STREAM_DELTAS):
            chunk = f"token{i} "
            text += chunk
            _cb("on_delta", text, chunk)
        result = {
            "transport": f"{self.provider}_bench",
            "thread_id": tid,
            "session_id": tid,
            "model": kw.get("model") or f"{self.provider}-bench",
            "effort": kw.get("effort") or "medium",
            "thinking": "",
            "response": f"{self.provider} answer: {text.strip()}",
        }
        if status:
            result["response"] += f'\n[CONCILE_STATUS status={status} reason="bench"]'
        elapsed = time.perf_counter() - t_start - in_callbacks
        with self._lock:
            self.self_times.append(elapsed)
        return result

    def run_acp_turn(self, prompt: str, **kw: Any) -> Dict[str, Any]:
        """Antigravity's native ACP entry point (selected because `supports_acp_transport` is set)."""
        return self.run_turn(prompt, **kw)

    def take_self_times(self) -> List[float]:
        with self._lock:
            out = list(self.self_times)
            self.self_times.clear()
        return out

    def cancel(self, key: str) -> bool:
        _ = key
        return False

    def close(self) -> None:
        return None


# --------------------------------------------------------------------------- instrumentation


def _param_bytes(params: Any) -> int:
    """Payload bytes of one statement's bound parameters (UTF-8 text/blob length, 8 per number)."""
    values = params.values() if isinstance(params, dict) else (params or ())
    total = 0
    for value in values:
        if isinstance(value, str):
            total += len(value.encode("utf-8"))
        elif isinstance(value, (bytes, bytearray, memoryview)):
            total += len(value)
        elif value is not None:
            total += 8
    return total


class _ByteCountingConnection:
    """Forwards to a `sqlite3.Connection` and reports the parameter bytes of every non-`SELECT` statement."""

    def __init__(self, conn: Any, sink: Callable[[int], None]) -> None:
        self._conn = conn
        self._sink = sink

    @staticmethod
    def _writes(sql: str) -> bool:
        return not str(sql).lstrip().upper().startswith("SELECT")

    def execute(self, sql: str, params: Any = ()) -> Any:
        if self._writes(sql):
            self._sink(_param_bytes(params))
        return self._conn.execute(sql, params)

    def executemany(self, sql: str, seq_of_params: Any) -> Any:
        rows = list(seq_of_params)
        if self._writes(sql):
            self._sink(sum(_param_bytes(p) for p in rows))
        return self._conn.executemany(sql, rows)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._conn, name)


class TxnCounter:
    """Counts write transactions and their bound payload bytes at `EventLog._write_impl`.

    `_write_impl` is the only `BEGIN IMMEDIATE` site. Bytes are the UTF-8 lengths of the text/blob
    parameters (8 per number) of every non-`SELECT` statement run on the yielded connection: the
    logical write volume (e.g. a full `seat_states_json` rewrite vs. one per-item upsert).
    """

    BACKGROUND_THREADS = ("concile-db-flusher",)

    def __init__(self, log: Any) -> None:
        self._log = log
        self._lock = threading.Lock()
        self.foreground = 0
        self.background = 0
        self.foreground_bytes = 0
        self.background_bytes = 0
        orig = log._write_impl

        @contextlib.contextmanager
        def _counting_write_impl(*args: Any, **kwargs: Any) -> Iterator[Any]:
            background = threading.current_thread().name in self.BACKGROUND_THREADS
            with self._lock:
                if background:
                    self.background += 1
                else:
                    self.foreground += 1

            def _sink(nbytes: int) -> None:
                with self._lock:
                    if background:
                        self.background_bytes += nbytes
                    else:
                        self.foreground_bytes += nbytes

            with orig(*args, **kwargs) as conn:
                yield _ByteCountingConnection(conn, _sink)

        log._write_impl = _counting_write_impl

    def reset(self) -> None:
        with self._lock:
            self.foreground = 0
            self.background = 0
            self.foreground_bytes = 0
            self.background_bytes = 0

    def snapshot(self) -> Tuple[int, int]:
        with self._lock:
            return self.foreground, self.background

    def bytes_snapshot(self) -> Tuple[int, int]:
        with self._lock:
            return self.foreground_bytes, self.background_bytes


class WaitTracer:
    """Records blocking waits of background threads without touching production code.

    Patches `threading.Condition.wait` (which `Event.wait`, `Timer`, `Queue` and `Condition.wait_for`
    use) and `time.sleep` for the lifetime of the context. Only the outermost wait of a thread is
    recorded. Threads that existed before `install()` and the measuring thread are ignored, so
    leftovers of other tests in the same process never pollute the counters.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._local = threading.local()
        self._ignored: set = set()
        self.returns: List[Tuple[float, str]] = []
        self.blocked: Dict[int, Tuple[str, Optional[float]]] = {}
        self._orig_cond_wait: Optional[Callable[..., Any]] = None
        self._orig_sleep: Optional[Callable[[float], None]] = None

    def _track(self, timeout: Optional[float], call: Callable[[], Any]) -> Any:
        depth = getattr(self._local, "depth", 0)
        thread = threading.current_thread()
        if depth > 0 or thread in self._ignored:
            self._local.depth = depth + 1
            try:
                return call()
            finally:
                self._local.depth = depth
        key = id(thread)
        with self._lock:
            self.blocked[key] = (thread.name, None if timeout is None else float(timeout))
        self._local.depth = 1
        try:
            return call()
        finally:
            self._local.depth = 0
            now = time.monotonic()
            with self._lock:
                self.blocked.pop(key, None)
                self.returns.append((now, thread.name))

    def install(self) -> None:
        self._ignored = set(threading.enumerate()) | {threading.current_thread()}
        self._orig_cond_wait = threading.Condition.wait
        self._orig_sleep = time.sleep
        orig_wait = self._orig_cond_wait
        orig_sleep = self._orig_sleep
        tracer = self

        def _traced_wait(cond: Any, timeout: Optional[float] = None) -> bool:
            return tracer._track(timeout, lambda: orig_wait(cond, timeout))

        def _traced_sleep(seconds: float) -> None:
            return tracer._track(seconds, lambda: orig_sleep(seconds))

        threading.Condition.wait = _traced_wait  # type: ignore[method-assign]
        time.sleep = _traced_sleep  # type: ignore[assignment]

    def uninstall(self) -> None:
        if self._orig_cond_wait is not None:
            threading.Condition.wait = self._orig_cond_wait  # type: ignore[method-assign]
        if self._orig_sleep is not None:
            time.sleep = self._orig_sleep  # type: ignore[assignment]

    def real_sleep(self, seconds: float) -> None:
        (self._orig_sleep or time.sleep)(seconds)

    def wakeups_between(self, t0: float, t1: float) -> List[str]:
        with self._lock:
            return [name for ts, name in self.returns if t0 <= ts <= t1]

    def timed_waiters(self) -> List[Tuple[str, float]]:
        with self._lock:
            return sorted((name, tmo) for name, tmo in self.blocked.values() if tmo is not None)


# --------------------------------------------------------------------------- harness


@contextlib.contextmanager
def isolated_env(base: Path) -> Iterator[None]:
    """Point every home/data directory the code under test may read into `base`."""
    keys = {
        "HOME": base / "home",
        "CONCILE_DATA_DIR": base / "data",
        "CODEX_HOME": base / "home" / ".codex",
        "HERMES_HOME": base / "home" / ".hermes",
    }
    saved = {k: os.environ.get(k) for k in keys}
    for k, p in keys.items():
        p.mkdir(parents=True, exist_ok=True)
        os.environ[k] = str(p)
    try:
        yield
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


class SeatSequencer:
    """Serializes the seats of each run while enabled, so write counters and bytes are deterministic.

    Parallel seats of one run share its live state: a seat's status transition flushes every dirty part
    of the run, including the streaming partial of a peer that is mid-turn (by design, see
    `concile/turns/coalescer.py`), and two seats' transitions can merge into one flush. Which of that
    happens depends on thread scheduling, so with free parallelism one turn writes a varying number of
    peer partials and status rewrites. While enabled, seat k's first status update of a run (and with it
    the rest of its turn) waits until seat k-1 settled that run (terminal seat status persisted), so
    seats never overlap. Timings are measured with the sequencer disabled (free parallelism).
    """

    def __init__(self, seats: Sequence[str], timeout: float) -> None:
        self._seats = tuple(seats)
        self._timeout = timeout
        self._cond = threading.Condition()
        self._enabled = False
        self._admitted: set = set()
        self._settled: set = set()

    def enable(self, enabled: bool) -> None:
        with self._cond:
            self._enabled = enabled
            self._admitted = set()
            self._settled = set()
            self._cond.notify_all()

    def admit(self, run_id: str, seat: str) -> None:
        """Block the first status update of `seat` in `run_id` until the previous seat settled the run."""
        with self._cond:
            if not self._enabled or seat not in self._seats or (run_id, seat) in self._admitted:
                return
            index = self._seats.index(seat)
            if index:
                prev = self._seats[index - 1]
                if not self._cond.wait_for(lambda: not self._enabled or (run_id, prev) in self._settled,
                                           self._timeout):
                    raise RuntimeError(f"bench sequencer: seat {prev!r} did not settle run {run_id} "
                                       f"within {self._timeout}s (before seat {seat!r})")
            self._admitted.add((run_id, seat))

    def settled(self, run_id: str, seat: str) -> None:
        with self._cond:
            if self._enabled:
                self._settled.add((run_id, seat))
                self._cond.notify_all()


def _turn_sender(orch: Any) -> Callable[..., Dict[str, Any]]:
    """`orch.send_message` for the side's API: a typed `SendRequest` (plan 4E) or, on an older `--ab` REF,
    keyword arguments. Resolved once per rig (after the side's code root was selected), outside the timed path."""
    try:
        from concile.dispatch_models import SendRequest
    except ImportError:  # REF predates the typed dispatch API
        return orch.send_message
    return lambda **fields: orch.send_message(SendRequest(**fields))


class Rig:
    """One fresh EventLog + orchestrator + MCP server on a temp database with fake adapters."""

    def __init__(self, base: Path, seats: Sequence[str], *, autopilot: bool = False) -> None:
        import concile_server
        from concile.event_log import EventLog
        from concile.orchestrator import ConcileOrchestrator

        self.workspace = base / "workspace"
        self.workspace.mkdir(parents=True, exist_ok=True)
        self.log = EventLog(db_path=base / "data" / "concile.db")
        self.txns = TxnCounter(self.log)
        self.fakes = {p: FakeAdapter(p) for p in PROVIDERS}
        self.orch = ConcileOrchestrator(
            event_log=self.log,
            agy=self.fakes["antigravity"],
            codex=self.fakes["codex"],
            claude=self.fakes["claude"],
            hermes=self.fakes["hermes"],
            opencode=self.fakes["opencode"],
            pi=self.fakes["pi"],
            acp=self.fakes["acp"],
            hermes_acp=self.fakes["hermes_acp"],
        )
        self.server = concile_server.ConcileServer(self.orch)
        self.send = _turn_sender(self.orch)
        self.seats = tuple(seats)
        self.sequencer = SeatSequencer(self.seats, TURN_WAIT_SECONDS)
        self._wrap_seat_settle()
        seat_configs = [
            {"handle": p, "provider": p, "label": p, "model": f"{p}-bench", "effort": "medium",
             "access_mode": SEAT_ACCESS[p], "enabled": True,
             **({"profile": "default"} if p == "hermes" else {})}
            for p in self.seats
        ]
        # Keep the historical parallel-vs-parallel benchmark comparable across the new room default.
        auto = {"auto_mode": "complete", "auto_max_rounds": AUTOPILOT_ROUNDS} if autopilot else {"auto_mode": "off"}
        self.room = self.log.create_room(title="Bench", workspace_path=str(self.workspace), seat_configs=seat_configs,
                                         **auto)
        self.room_id = self.room["room_id"]
        self._turn_no = 0

    def _wrap_seat_settle(self) -> None:
        """Route every seat update through the sequencer (a no-op while it is disabled)."""
        from concile.ledger_common import TERMINAL_SEAT_STATUSES

        coalescer = self.log.coalescer
        orig = coalescer.update_seat
        sequencer = self.sequencer

        def _update_seat(run_id: str, seat_handle: str, patch: Dict[str, Any], **kw: Any) -> None:
            sequencer.admit(run_id, seat_handle)
            orig(run_id, seat_handle, patch, **kw)
            if str((patch or {}).get("status") or "").strip().lower() in TERMINAL_SEAT_STATUSES:
                sequencer.settled(run_id, seat_handle)

        coalescer.update_seat = _update_seat

    def autopilot_turn(self) -> Tuple[float, float, int, int]:
        """Run one user message through `AUTOPILOT_ROUNDS` Autopilot waves until cross-seat quorum.

        Returns (wall_s, adapter_critical_s, fg_txns, bg_txns) like `turn`; the adapter critical
        path is the sum over rounds of the slowest seat's fake time in that round. `send_message`
        returns after the coordinator released its session (`done_ev`), so every wave is finished.
        """
        self._turn_no += 1
        for f in self.fakes.values():
            f.take_self_times()
        for p in self.seats:
            self.fakes[p].script_status(AUTOPILOT_STATUS_SCRIPT)
        self.txns.reset()
        t0 = time.perf_counter()
        res = self.send(room_id=self.room_id, prompt=f"bench autopilot {self._turn_no}", mode="chat",
                        wait_seconds=TURN_WAIT_SECONDS)
        wall = time.perf_counter() - t0
        fg, bg = self.txns.snapshot()
        ap = res.get("autopilot") or {}
        run = res.get("run") or {}
        if (ap.get("rounds"), ap.get("stop_reason"), run.get("status")) != (AUTOPILOT_ROUNDS, "quorum_done",
                                                                            "completed"):
            raise RuntimeError(f"bench autopilot did not reach quorum after {AUTOPILOT_ROUNDS} rounds: "
                               f"autopilot={ap!r} run_status={run.get('status')!r}")
        per_seat = [self.fakes[p].take_self_times() for p in self.seats]
        if any(len(times) != AUTOPILOT_ROUNDS for times in per_seat):
            raise RuntimeError(f"bench autopilot dispatched {[len(t) for t in per_seat]} turns per seat, "
                               f"expected {AUTOPILOT_ROUNDS}")
        critical = sum(max(times[r] for times in per_seat) for r in range(AUTOPILOT_ROUNDS))
        return wall, critical, fg, bg

    def turn(self) -> Tuple[float, float, int, int]:
        """Run one parallel chat turn; return (wall_s, adapter_critical_s, fg_txns, bg_txns)."""
        self._turn_no += 1
        for f in self.fakes.values():
            f.take_self_times()
        self.txns.reset()
        t0 = time.perf_counter()
        res = self.send(room_id=self.room_id, prompt=f"bench turn {self._turn_no}", mode="chat",
                        wait_seconds=TURN_WAIT_SECONDS)
        wall = time.perf_counter() - t0
        fg, bg = self.txns.snapshot()
        run = res.get("run") or {}
        if run.get("status") != "completed":
            raise RuntimeError(
                f"bench turn did not complete: status={run.get('status')!r} seats={run.get('seat_states')!r}"
            )
        per_seat = [sum(self.fakes[p].take_self_times()) for p in self.seats]
        if any(t <= 0.0 for t in per_seat):
            raise RuntimeError("a bench seat was not dispatched to its fake adapter")
        return wall, max(per_seat), fg, bg

    def rpc(self, name: str, args: Dict[str, Any]) -> Tuple[Dict[str, Any], int, float]:
        msg = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": args}}
        t0 = time.perf_counter()
        reply = self.server.handle_rpc(msg)
        elapsed = time.perf_counter() - t0
        if not reply or reply.get("result", {}).get("isError"):
            raise RuntimeError(f"{name} failed: {reply!r}")
        wire = json.dumps(reply, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        return reply["result"]["structuredContent"], len(wire), elapsed

    def close(self) -> None:
        try:
            self.orch.close()
        finally:
            self.log.close()


def _median(values: Sequence[float]) -> float:
    return float(statistics.median(values))


def _scenario_dir(prefix: str) -> "tempfile.TemporaryDirectory[str]":
    return tempfile.TemporaryDirectory(prefix=f"concile-bench-{prefix}-")


def _measure_turns(seats: Sequence[str], prefix: str, details: Optional[Dict[str, Any]], *,
                   autopilot: bool = False) -> Dict[str, float]:
    """Warm up, then measure `TURN_ITERATIONS` turns (plain or Autopilot) on one fresh rig.

    Timings come from turns with free seat parallelism; write counters and bytes from another
    `TURN_ITERATIONS` turns with the seats sequenced (`SeatSequencer`), which makes them deterministic.
    """
    with _scenario_dir("turn") as tmp:
        base = Path(tmp)
        with isolated_env(base):
            rig = Rig(base, seats, autopilot=autopilot)
            turn = rig.autopilot_turn if autopilot else rig.turn
            try:
                for _ in range(TURN_WARMUP):
                    turn()
                overheads: List[float] = []
                for _ in range(TURN_ITERATIONS):
                    wall, adapter, _fg, _bg = turn()
                    overheads.append((wall - adapter) * 1000.0)
                # Counters and bytes: same turns with the seats sequenced (deterministic, see `SeatSequencer`).
                fgs: List[int] = []
                bgs: List[int] = []
                fg_bytes: List[int] = []
                bg_bytes: List[int] = []
                rig.sequencer.enable(True)
                try:
                    for _ in range(TURN_ITERATIONS):
                        _wall, _adapter, fg, bg = turn()
                        fgb, bgb = rig.txns.bytes_snapshot()
                        fgs.append(fg)
                        bgs.append(bg)
                        fg_bytes.append(fgb)
                        bg_bytes.append(bgb)
                finally:
                    rig.sequencer.enable(False)
            finally:
                rig.close()
    if details is not None:
        details.setdefault(f"{prefix}_write_txns_min_max", []).append([min(fgs), max(fgs)])
        details.setdefault(f"{prefix}_write_bytes_min_max", []).append([min(fg_bytes), max(fg_bytes)])
    return {
        f"{prefix}_overhead_ms": _median(overheads),
        f"{prefix}_write_txns": _median(fgs),
        f"{prefix}_flusher_txns": _median(bgs),
        f"{prefix}_write_bytes": _median(fg_bytes),
        f"{prefix}_flusher_bytes": _median(bg_bytes),
    }


def run_turn_scenario(seats: Sequence[str], details: Optional[Dict[str, Any]] = None) -> Dict[str, float]:
    return _measure_turns(seats, f"turn_{len(seats)}seat", details)


def run_autopilot_scenario(details: Optional[Dict[str, Any]] = None) -> Dict[str, float]:
    """One user message -> `AUTOPILOT_ROUNDS` rolling Autopilot waves on `AUTOPILOT_SEATS` (quorum stop)."""
    prefix = f"autopilot_{len(AUTOPILOT_SEATS)}seat_{AUTOPILOT_ROUNDS}round"
    return _measure_turns(AUTOPILOT_SEATS, prefix, details, autopilot=True)


def _ui_poll_args(rig: Rig, state: Dict[str, Any]) -> Dict[str, Any]:
    args: Dict[str, Any] = {"room_id": rig.room_id, "compact": True}
    for key, arg in (("after_seq", "after_seq"), ("rooms_hash", "known_rooms_hash"),
                     ("runs_hash", "known_runs_hash"), ("state_version", "known_version")):
        if state.get(key):
            args[arg] = state[key]
    return args


def _absorb(state: Dict[str, Any], structured: Dict[str, Any]) -> None:
    """Update the client-side cursor exactly like `ui/src/actions.ts` does after a poll."""
    events = structured.get("events") or []
    if events:
        state["after_seq"] = max(int(state.get("after_seq") or 0), int(events[-1]["seq"]))
    for key in ("state_version", "rooms_hash", "runs_hash"):
        if structured.get(key):
            state[key] = structured[key]


def run_poll_scenario() -> Dict[str, float]:
    with _scenario_dir("poll") as tmp:
        base = Path(tmp)
        with isolated_env(base):
            rig = Rig(base, SEATS_2)
            try:
                for _ in range(POLL_WARMUP_TURNS):
                    rig.turn()
                state: Dict[str, Any] = {}
                boot, _, _ = rig.rpc("concile_app_state", _ui_poll_args(rig, state))
                _absorb(state, boot)
                inc_b: List[int] = []
                inc_ms: List[float] = []
                unc_b: List[int] = []
                unc_ms: List[float] = []
                for _ in range(POLL_ITERATIONS):
                    rig.turn()
                    inc, nbytes, el = rig.rpc("concile_app_state", _ui_poll_args(rig, state))
                    if inc.get("unchanged") or not inc.get("events"):
                        raise RuntimeError("incremental poll after a turn returned no new events")
                    inc_b.append(nbytes)
                    inc_ms.append(el * 1000.0)
                    _absorb(state, inc)
                    for _ in range(UNCHANGED_POLLS_PER_ITERATION):
                        same, nbytes, el = rig.rpc("concile_app_state", _ui_poll_args(rig, state))
                        if same.get("unchanged") is not True:
                            raise RuntimeError("follow-up poll without changes was not answered as unchanged")
                        unc_b.append(nbytes)
                        unc_ms.append(el * 1000.0)
            finally:
                rig.close()
    return {
        "poll_incremental_bytes": _median(inc_b),
        "poll_incremental_ms": _median(inc_ms),
        "poll_unchanged_bytes": _median(unc_b),
        "poll_unchanged_ms": _median(unc_ms),
    }


def run_idle_scenario(details: Optional[Dict[str, Any]] = None) -> Dict[str, float]:
    tracer = WaitTracer()
    with _scenario_dir("idle") as tmp:
        base = Path(tmp)
        with isolated_env(base):
            tracer.install()
            try:
                rig = Rig(base, SEATS_2)
                try:
                    # Exercise turns, a UI poll and the catalog, then end with a turn so the idle
                    # window has a fixed phase relative to the last streaming activity.
                    rig.turn()
                    state: Dict[str, Any] = {}
                    snap, _, _ = rig.rpc("concile_app_state", _ui_poll_args(rig, state))
                    _absorb(state, snap)
                    rig.orch.get_catalog()
                    for _ in range(max(1, IDLE_WARMUP_TURNS - 1)):
                        rig.turn()
                    tracer.real_sleep(IDLE_SETTLE_S)
                    t0 = time.monotonic()
                    tracer.real_sleep(IDLE_WINDOW_S)
                    t1 = time.monotonic()
                    woke = tracer.wakeups_between(t0, t1)
                    timed = tracer.timed_waiters()
                finally:
                    rig.close()
            finally:
                tracer.uninstall()
    if details is not None:
        details.setdefault("idle_wakeup_threads", []).append(sorted(woke))
        details.setdefault("idle_timed_waiters", []).append([f"{name}:{tmo:g}s" for name, tmo in timed])
    return {"idle_wakeups": float(len(woke)), "idle_timed_waiters": float(len(timed))}


def run_catalog_scenario() -> Dict[str, float]:
    with _scenario_dir("catalog") as tmp:
        base = Path(tmp)
        with isolated_env(base):
            rig = Rig(base, SEATS_2)
            try:
                rig.orch.get_catalog()  # cold load (parallel provider fan-out)
                samples: List[float] = []
                for _ in range(CATALOG_ITERATIONS):
                    t0 = time.perf_counter()
                    cat = rig.orch.get_catalog()
                    samples.append((time.perf_counter() - t0) * 1000.0)
                    if cat.get("refreshing"):
                        raise RuntimeError("catalog unexpectedly refreshing during warm measurement")
            finally:
                rig.close()
    return {"catalog_warm_ms": _median(samples)}


def run_scenario(name: str, details: Optional[Dict[str, Any]] = None) -> Dict[str, float]:
    if name == "turn_2seat":
        return run_turn_scenario(SEATS_2, details)
    if name == "turn_4seat":
        return run_turn_scenario(SEATS_4, details)
    if name == "autopilot":
        return run_autopilot_scenario(details)
    if name == "poll":
        return run_poll_scenario()
    if name == "idle":
        return run_idle_scenario(details)
    if name == "catalog":
        return run_catalog_scenario()
    raise ValueError(f"unknown scenario {name!r}")


def measure_scenario(
    name: str, runs: int = RUNS, details: Optional[Dict[str, Any]] = None
) -> Dict[str, Dict[str, Any]]:
    """Run one scenario `runs` times; return {metric: {value: median, runs: [...]}}."""
    raw: Dict[str, List[float]] = {}
    for _ in range(runs):
        for metric, value in run_scenario(name, details).items():
            raw.setdefault(metric, []).append(round(float(value), 4))
    out: Dict[str, Dict[str, Any]] = {}
    for metric, values in raw.items():
        kind, unit, _, _ = METRICS[metric]
        out[metric] = {"kind": kind, "unit": unit, "value": round(_median(values), 4), "runs": values}
    return out


def measure_all(runs: int = RUNS, scenarios: Sequence[str] = SCENARIOS) -> Dict[str, Any]:
    details: Dict[str, Any] = {}
    metrics: Dict[str, Dict[str, Any]] = {}
    for name in scenarios:
        metrics.update(measure_scenario(name, runs, details))
    return {"metrics": metrics, "details": details}


# --------------------------------------------------------------------------- comparison


def limit_for(kind: str, baseline: float, counter_tol: float = 0.0) -> Optional[float]:
    """Highest accepted value for a metric of `kind` with the given baseline (None = not gated)."""
    if kind == "timing":
        return baseline + max(TIMING_REL_TOL * baseline, TIMING_ABS_FLOOR_MS)
    if kind == "bytes":
        return baseline + max(BYTES_REL_TOL * baseline, BYTES_ABS_FLOOR)
    if kind == "counter":
        return baseline + counter_tol
    return None


def compare(baseline: Dict[str, Any], current: Dict[str, Any], *, timing: bool = True) -> List[Dict[str, Any]]:
    """Compare metric dicts ({name: {kind, value, ...}}); one finding per baseline metric.

    With `timing=False` (baseline recorded on another interpreter/CPU) timing metrics are reported
    as `skipped` instead of being gated; counters and bytes are interpreter-independent.
    """
    findings: List[Dict[str, Any]] = []
    for name in sorted(baseline):
        base = baseline[name]
        spec = METRICS.get(name, ("info", "", "", 0.0))
        kind = base.get("kind") or spec[0]
        base_v = float(base["value"])
        cur = current.get(name)
        if cur is None:
            findings.append({"metric": name, "kind": kind, "baseline": base_v, "current": None, "limit": None,
                             "status": "missing" if kind != "info" else "info"})
            continue
        cur_v = float(cur["value"])
        limit = limit_for(kind, base_v, spec[3])
        if kind == "timing" and not timing:
            status = "skipped"
        elif limit is None:
            status = "info"
        elif cur_v > limit + 1e-9:
            status = "regressed"
        elif cur_v < base_v:
            status = "improved"
        else:
            status = "ok"
        findings.append({"metric": name, "kind": kind, "baseline": base_v, "current": cur_v,
                         "limit": None if limit is None else round(limit, 4), "status": status})
    return findings


def failures(findings: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    return [f for f in findings if f["status"] in ("regressed", "missing")]


def environment_key() -> Dict[str, Any]:
    """Properties that must match for timing values to be comparable with a baseline."""
    return {
        "implementation": platform.python_implementation(),
        "python_minor": ".".join(platform.python_version_tuple()[:2]),
        "machine": platform.machine(),
        "cpu_model": _cpu_model(),
    }


def timing_comparable(baseline_doc: Dict[str, Any]) -> Tuple[bool, str]:
    meta = baseline_doc.get("metadata") or {}
    recorded = {
        "implementation": meta.get("implementation"),
        "python_minor": ".".join(str(meta.get("python", "")).split(".")[:2]),
        "machine": meta.get("machine"),
        "cpu_model": meta.get("cpu_model"),
    }
    current = environment_key()
    diff = {k: (recorded[k], current[k]) for k in current if recorded[k] != current[k]}
    if not diff:
        return True, ""
    detail = ", ".join(f"{k}: baseline {a!r} vs current {b!r}" for k, (a, b) in sorted(diff.items()))
    return False, (f"timing metrics skipped, baseline environment differs ({detail}); re-record with this "
                   f"interpreter: `{Path(sys.executable).name} scripts/bench.py --update-baseline`")


def gate(baseline_doc: Dict[str, Any], *, runs: int = RUNS, retries: int = 2,
         scenarios: Sequence[str] = SCENARIOS, timing: Optional[bool] = None,
         measure: Callable[[str, int], Dict[str, Dict[str, Any]]] = lambda s, r: measure_scenario(s, r),
         log: Callable[[str], None] = lambda _m: None) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """Measure `scenarios` and compare them with the baseline.

    A scenario with a failing TIMING metric is re-measured up to `retries` more times and the best
    (lowest) median per metric is kept, so transient machine load cannot fail the gate while a real
    slowdown fails every attempt. Counter and byte regressions are deterministic: never retried.
    `timing=None` gates timing metrics only if the baseline was recorded on the same interpreter
    and CPU (`timing_comparable`); the reason for skipping is passed to `log`.
    """
    if timing is None:
        timing, reason = timing_comparable(baseline_doc)
        if not timing:
            log(reason)
    base_metrics = {
        m: v for m, v in baseline_doc["metrics"].items() if METRICS.get(m, ("", "", "", 0.0))[2] in scenarios
    }
    current: Dict[str, Dict[str, Any]] = {}
    for name in scenarios:
        current.update(measure(name, runs))
    findings = compare(base_metrics, current, timing=timing)
    for attempt in range(retries):
        flaky = sorted(f["metric"] for f in failures(findings) if f["kind"] == "timing" and f["current"] is not None)
        if not flaky:
            break
        for scen in sorted({METRICS[m][2] for m in flaky}):
            log(f"retry {attempt + 1}/{retries}: re-measuring {scen} for {[m for m in flaky if METRICS[m][2] == scen]}")
            again = measure(scen, runs)
            for metric in flaky:
                if metric in again and again[metric]["value"] < current[metric]["value"]:
                    current[metric] = again[metric]
        findings = compare(base_metrics, current, timing=timing)
    return findings, current


@contextlib.contextmanager
def inject_slowdown(factor: float) -> Iterator[None]:
    """Gate validation aid: make every measured entry point `factor` slower (e.g. 0.2 = +20 %).

    Wraps `ConcileOrchestrator.send_message`, `ConcileOrchestrator.get_catalog` and
    `ConcileServer.handle_rpc` so that each call busy-waits `factor` x its own duration after
    returning (busy-wait instead of `time.sleep` for sub-millisecond precision). Counters and
    payloads are unaffected. Restores the original class attributes on exit.
    """
    import concile_server
    from concile.orchestrator import ConcileOrchestrator

    targets = ((ConcileOrchestrator, "send_message"), (ConcileOrchestrator, "get_catalog"),
               (concile_server.ConcileServer, "handle_rpc"))
    missing = object()
    saved = [(cls, name, cls.__dict__.get(name, missing)) for cls, name in targets]

    def _slowed(orig: Callable[..., Any]) -> Callable[..., Any]:
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            t0 = time.perf_counter()
            try:
                return orig(*args, **kwargs)
            finally:
                spin_until = time.perf_counter() + (time.perf_counter() - t0) * factor
                while time.perf_counter() < spin_until:
                    pass
        return wrapper

    for cls, name, _ in saved:
        setattr(cls, name, _slowed(getattr(cls, name)))
    try:
        yield
    finally:
        for cls, name, orig in saved:
            if orig is missing:
                delattr(cls, name)
            else:
                setattr(cls, name, orig)


# --------------------------------------------------------------------------- interleaved A/B

# measure(code_root, scenarios, runs, slowdown, hash_seed) -> {metric: {value, ...}}
MeasureFn = Callable[[Path, Sequence[str], int, float, Optional[int]], Dict[str, Dict[str, Any]]]
Samples = Dict[str, Dict[str, List[float]]]


def _stderr(message: str) -> None:
    print(message, file=sys.stderr)


def ab_order(rounds: int) -> List[str]:
    """Measurement order A B B A A B ... (`rounds` measurements per side, linear drift cancels)."""
    order: List[str] = []
    for r in range(max(1, int(rounds))):
        order.extend(("A", "B") if r % 2 == 0 else ("B", "A"))
    return order


def ab_tolerance(a_median: float) -> float:
    """Accepted relative slowdown of B for a timing metric whose median on side A is `a_median`.

    `AB_REL_TOL`, widened so that the absolute slowdown it allows is at least `AB_ABS_FLOOR_MS`.
    """
    if a_median <= 0:
        return float("inf")
    return max(AB_REL_TOL, AB_ABS_FLOOR_MS / a_median)


def ab_ratio(a_vals: Sequence[float], b_vals: Sequence[float]) -> float:
    """Paired B/A ratio: median over rounds of B_r / A_r; ratio of the medians if not paired.

    The two measurements of a round are adjacent in time and share a hash seed, so the per-round
    ratio cancels load drift and per-seed layout effects that a ratio of medians keeps.
    """
    if a_vals and len(a_vals) == len(b_vals) and all(x > 0 for x in a_vals):
        return _median([y / x for x, y in zip(a_vals, b_vals)])
    a_med, b_med = _median(a_vals), _median(b_vals)
    if a_med > 0:
        return b_med / a_med
    return 1.0 if b_med <= 0 else float("inf")


def ab_compare(a: Dict[str, List[float]], b: Dict[str, List[float]]) -> List[Dict[str, Any]]:
    """Compare per-round values of side A (reference) and B (current); one finding per metric.

    A timing metric regresses if its paired median ratio (`ab_ratio`) exceeds 1 + `ab_tolerance`
    of A's median; `delta_pct` is that ratio in percent, `a`/`b` are the per-side medians. A
    timing metric measured on only one side is `missing`. Counters, bytes and info metrics are
    reported (`info`) but not gated here: they are deterministic and gated against the baseline
    file by `gate(..., timing=False)`.
    """
    findings: List[Dict[str, Any]] = []
    for name in sorted(set(a) | set(b)):
        kind = METRICS.get(name, ("info", "", "", 0.0))[0]
        a_vals, b_vals = list(a.get(name) or []), list(b.get(name) or [])
        a_med = round(_median(a_vals), 4) if a_vals else None
        b_med = round(_median(b_vals), 4) if b_vals else None
        ratio = ab_ratio(a_vals, b_vals) if a_vals and b_vals else None
        delta_pct = None if ratio is None or ratio == float("inf") else round((ratio - 1.0) * 100.0, 2)
        tol_pct: Optional[float] = None
        if kind != "timing":
            status = "info"
        elif a_med is None or b_med is None or ratio is None:
            status = "missing"
        else:
            tol = ab_tolerance(a_med)
            tol_pct = None if tol == float("inf") else round(tol * 100.0, 2)
            if ratio - 1.0 > tol + 1e-9:
                status = "regressed"
            elif 1.0 - ratio > tol + 1e-9:
                status = "improved"
            else:
                status = "ok"
        findings.append({"metric": name, "kind": kind, "a": a_med, "b": b_med, "delta_pct": delta_pct,
                         "tol_pct": tol_pct, "status": status, "a_values": a_vals, "b_values": b_vals})
    return findings


def _ab_rank(finding: Dict[str, Any]) -> float:
    """Sort key for keeping the best A/B attempt of a metric (lower = B relatively faster)."""
    delta = finding.get("delta_pct")
    return float("inf") if delta is None else float(delta)


def measure_in_subprocess(code_root: Path, scenarios: Sequence[str], runs: int, slowdown: float = 0.0,
                          hash_seed: Optional[int] = None) -> Dict[str, Dict[str, Any]]:
    """Measure `scenarios` against the production code in `code_root` in a fresh interpreter.

    Runs this harness file with `--ab-worker CODE_ROOT` under the current interpreter, so both
    A/B sides use the same harness and Python, while `concile` is imported from `code_root`.
    `hash_seed` sets PYTHONHASHSEED for the worker (dict/set layout is part of per-process noise).
    """
    env = dict(os.environ)
    if hash_seed is not None:
        env["PYTHONHASHSEED"] = str(int(hash_seed))
    cmd = [sys.executable, str(Path(__file__).resolve()), "--ab-worker", str(code_root), "--runs", str(int(runs))]
    for scen in scenarios:
        cmd += ["--scenario", scen]
    if slowdown > 0:
        cmd += ["--inject-slowdown", repr(float(slowdown))]
    proc = subprocess.run(cmd, cwd=str(code_root), env=env, capture_output=True, text=True,
                          timeout=AB_WORKER_TIMEOUT_S, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"bench worker for {code_root} failed with exit code {proc.returncode}:\n"
                           f"{proc.stderr[-4000:]}")
    return json.loads(proc.stdout)["metrics"]


def ab_measure(a_root: Path, b_root: Path, *, rounds: int = AB_ROUNDS, runs: int = AB_RUNS,
               scenarios: Sequence[str] = AB_SCENARIOS, slowdown_b: float = 0.0, first_seed: int = AB_HASH_SEED,
               measure: MeasureFn = measure_in_subprocess,
               log: Callable[[str], None] = lambda _m: None) -> Samples:
    """Measure A and B interleaved (`ab_order`); return {"A"|"B": {metric: [value per measurement]}}.

    Both measurements of round r run with PYTHONHASHSEED = `first_seed` + r.
    """
    samples: Samples = {"A": {}, "B": {}}
    order = ab_order(rounds)
    for i, side in enumerate(order, 1):
        root, slowdown = (a_root, 0.0) if side == "A" else (b_root, slowdown_b)
        t0 = time.perf_counter()
        metrics = measure(root, scenarios, runs, slowdown, first_seed + (i - 1) // 2)
        for name, m in metrics.items():
            samples[side].setdefault(name, []).append(float(m["value"]))
        log(f"A/B measurement {i}/{len(order)} ({side}) done in {time.perf_counter() - t0:.1f} s")
    return samples


def ab_run(a_root: Path, b_root: Path, *, rounds: int = AB_ROUNDS, runs: int = AB_RUNS,
           scenarios: Sequence[str] = AB_SCENARIOS, retries: int = AB_RETRIES, slowdown_b: float = 0.0,
           measure: MeasureFn = measure_in_subprocess,
           log: Callable[[str], None] = lambda _m: None) -> List[Dict[str, Any]]:
    """Interleaved A/B comparison of two code roots, with retries for failing timing scenarios.

    A scenario with a regressed timing metric is re-measured with fresh interleaved rounds up to
    `retries` times; per failing metric the attempt with the lowest B/A median ratio is kept, so a
    transient load spike cannot fail the gate while a real slowdown fails every attempt.
    """
    kwargs = dict(rounds=rounds, runs=runs, slowdown_b=slowdown_b, measure=measure, log=log)
    samples = ab_measure(a_root, b_root, scenarios=scenarios, **kwargs)
    findings = {f["metric"]: f for f in ab_compare(samples["A"], samples["B"])}
    for attempt in range(max(0, int(retries))):
        failing = sorted(m for m, f in findings.items() if f["status"] == "regressed")
        if not failing:
            break
        scens = sorted({METRICS[m][2] for m in failing})
        log(f"A/B retry {attempt + 1}/{retries}: re-measuring {scens} for {failing}")
        # Fresh seeds: a retry must not replay a layout effect of the failing attempt's seeds.
        again = ab_measure(a_root, b_root, scenarios=scens, first_seed=AB_HASH_SEED + (attempt + 1) * rounds,
                           **kwargs)
        for f in ab_compare(again["A"], again["B"]):
            if f["metric"] in failing and _ab_rank(f) < _ab_rank(findings[f["metric"]]):
                findings[f["metric"]] = f
    return [findings[m] for m in sorted(findings)]


def resolve_commit(ref: str) -> str:
    """Full SHA of `ref` (a commit-ish) in this repository; RuntimeError if unknown."""
    return _git_checked("rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}")


def commit_available(ref: Optional[str]) -> bool:
    """True if this file lives in a git checkout that contains commit `ref` (`git cat-file -e`)."""
    if not ref or ref == "unknown":
        return False
    try:
        _git_checked("cat-file", "-e", f"{ref}^{{commit}}")
    except RuntimeError as exc:
        _stderr(f"bench: reference commit {ref} not available: {exc}")
        return False
    return True


@contextlib.contextmanager
def ref_worktree(sha: str, log: Callable[[str], None] = _stderr) -> Iterator[Path]:
    """Temporary detached `git worktree` of `sha` under the system temp dir; always removed."""
    holder = Path(tempfile.mkdtemp(prefix="concile-bench-ab-"))
    path = holder / "ref"
    try:
        _git_checked("worktree", "add", "--detach", "--quiet", str(path), sha)
        yield path
    finally:
        remove_worktree(path, holder, log)


def worktree_registered(path: Path) -> bool:
    """True if `path` is listed by `git worktree list` (compared after resolving symlinks)."""
    target = str(path.resolve())
    listing = _git_checked("worktree", "list", "--porcelain")
    return any(line[len("worktree "):] in (target, str(path))
               for line in listing.splitlines() if line.startswith("worktree "))


def remove_worktree(path: Path, holder: Path, log: Callable[[str], None] = _stderr) -> None:
    """Unregister and delete a worktree created by `ref_worktree` (best effort, every failure logged).

    `git worktree prune` (which touches all stale entries of the shared repository) only runs if
    the entry is still registered after a failed `git worktree remove` and the directory is gone.
    """
    if path.exists():
        try:
            _git_checked("worktree", "remove", "--force", str(path))
        except RuntimeError as exc:
            log(f"bench: warning: `git worktree remove` failed for {path}: {exc}")
    try:
        shutil.rmtree(holder)
    except FileNotFoundError:
        log(f"bench: temp dir {holder} already removed")
    except OSError as exc:
        log(f"bench: warning: could not delete {holder}: {exc}")
    try:
        if not path.exists() and worktree_registered(path):
            log(f"bench: pruning stale worktree entry for {path}")
            _git_checked("worktree", "prune")
    except RuntimeError as exc:
        log(f"bench: warning: could not unregister worktree {path}: {exc}")


def ab_gate(baseline_doc: Dict[str, Any], *, ref: Optional[str] = None, rounds: int = AB_ROUNDS,
            runs: int = AB_RUNS, scenarios: Sequence[str] = AB_SCENARIOS, retries: int = AB_RETRIES,
            slowdown_b: float = 0.0, measure: MeasureFn = measure_in_subprocess,
            log: Callable[[str], None] = lambda _m: None) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """Timing gate: interleaved A/B of REF (default: baseline `git_commit`) vs the working tree (ROOT).

    Returns (findings, info) with info = {ref, sha}. Counters are not gated here (see `gate`).
    """
    meta = baseline_doc.get("metadata") or {}
    ref = ref or meta.get("git_commit")
    if not ref or ref == "unknown":
        raise RuntimeError("no A/B reference: the baseline metadata has no git_commit; pass a REF")
    sha = resolve_commit(ref)
    if ref == meta.get("git_commit") and meta.get("production_code_dirty"):
        log(f"warning: the baseline was recorded with uncommitted production code; A = {sha[:12]} differs from it")
    log(f"A/B: A = {sha[:12]} (temporary worktree), B = working tree {ROOT}")
    with ref_worktree(sha, log=log) as a_root:
        findings = ab_run(a_root, ROOT, rounds=rounds, runs=runs, scenarios=scenarios, retries=retries,
                          slowdown_b=slowdown_b, measure=measure, log=log)
    return findings, {"ref": ref, "sha": sha}


def format_ab_findings(findings: Sequence[Dict[str, Any]], a_label: str = "A (ref)",
                       b_label: str = "B (head)") -> str:
    """Table of A/B findings: per-side medians, paired delta and accepted tolerance."""
    fmt = lambda v: "-" if v is None else f"{v:.4f}".rstrip("0").rstrip(".")
    pct = lambda v, sign: "-" if v is None else f"{v:{sign}.1f}%"
    lines = [f"{'metric':<36} {'kind':<8} {a_label:>11} {b_label:>11} {'delta':>9} {'tol':>7}  status"]
    for f in findings:
        lines.append(f"{f['metric']:<36} {f['kind']:<8} {fmt(f['a']):>11} {fmt(f['b']):>11} "
                     f"{pct(f['delta_pct'], '+'):>9} {pct(f['tol_pct'], '+'):>7}  {f['status']}")
    return "\n".join(lines)


# --------------------------------------------------------------------------- baseline I/O


def _git(*args: str) -> str:
    try:
        return subprocess.run(["git", *args], cwd=str(ROOT), capture_output=True, text=True, timeout=10,
                              check=True).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return "unknown"


def _git_checked(*args: str) -> str:
    """Run git in ROOT; return stdout or raise RuntimeError with git's stderr."""
    try:
        proc = subprocess.run(["git", *args], cwd=str(ROOT), capture_output=True, text=True, timeout=120,
                              check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError(f"git {' '.join(args)}: {exc}") from exc
    if proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed ({proc.returncode}): {proc.stderr.strip()}")
    return proc.stdout.strip()


def load_average() -> Optional[List[float]]:
    """1/5/15-minute load average, or None where the platform has none."""
    try:
        return [round(v, 2) for v in os.getloadavg()]
    except (AttributeError, OSError):
        return None


def _cpu_model() -> str:
    if sys.platform == "darwin":
        try:
            out = subprocess.run(["sysctl", "-n", "machdep.cpu.brand_string"], capture_output=True, text=True,
                                 timeout=5, check=True).stdout.strip()
            if out:
                return out
        except (OSError, subprocess.SubprocessError):
            pass
    try:
        for line in Path("/proc/cpuinfo").read_text(encoding="utf-8", errors="replace").splitlines():
            if line.lower().startswith(("model name", "hardware", "cpu model")):
                return line.split(":", 1)[1].strip()
    except OSError:
        pass
    return platform.processor() or "unknown"


PRODUCTION_PATHS = ("concile", "concile_server.py")


def production_code_commit(ref: str) -> str:
    """Full SHA of `ref` after verifying that the working tree's production code equals it.

    Lets `--update-baseline --code-ref REF` record REF as the baseline (= default A/B reference)
    while the harness itself is newer than REF: tracked differences (`git diff REF`) and untracked
    files under `PRODUCTION_PATHS` both refuse the recording.
    """
    sha = resolve_commit(ref)
    changed = _git_checked("diff", "--name-only", sha, "--", *PRODUCTION_PATHS).splitlines()
    changed += _git_checked("ls-files", "--others", "--exclude-standard", "--", *PRODUCTION_PATHS).splitlines()
    if changed:
        raise RuntimeError(f"production code differs from {ref} ({sha[:12]}): {', '.join(sorted(set(changed)))}")
    return sha


def metadata(code_commit: Optional[str] = None) -> Dict[str, Any]:
    """Recording environment. `code_commit` (verified by `production_code_commit`) becomes `git_commit`."""
    head = _git("rev-parse", "HEAD")
    if code_commit:
        commit, dirty = code_commit, False
    else:
        commit, dirty = head, bool(_git("status", "--porcelain", "--", *PRODUCTION_PATHS))
    return {
        "python": platform.python_version(),
        "cpu_model": _cpu_model(),
        "implementation": platform.python_implementation(),
        "machine": platform.machine(),
        "platform": platform.platform(),
        "cpu_count": os.cpu_count(),
        "git_commit": commit,
        "harness_commit": head,
        "production_code_dirty": dirty,
        "date": datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0).isoformat(),
        "runs": RUNS,
        "rules": {
            "timing": f"fail if current > baseline + max({TIMING_REL_TOL} * baseline, {TIMING_ABS_FLOOR_MS} ms)",
            "bytes": f"fail if current > baseline + max({BYTES_REL_TOL} * baseline, {BYTES_ABS_FLOOR} B)",
            "counter": "fail if current > baseline (exact)",
            "info": "not gated",
        },
    }


def build_doc(result: Dict[str, Any], load_avg: Optional[List[float]] = None,
              code_commit: Optional[str] = None) -> Dict[str, Any]:
    meta = metadata(code_commit)
    if load_avg is not None:
        meta["load_avg"] = load_avg
    return {"schema": SCHEMA_VERSION, "metadata": meta, "metrics": result["metrics"],
            "details": result.get("details", {})}


def load_warning(load_avg: Optional[List[float]]) -> Optional[str]:
    """Warning text if the 1-minute load average makes absolute timings unreliable, else None."""
    if load_avg is None or load_avg[0] <= LOAD_WARN:
        return None
    return (f"warning: 1-minute load average {load_avg[0]} > {LOAD_WARN}: timing values recorded now are "
            f"pessimistic and not reproducible (absolute --compare); the test gate compares timings via "
            f"interleaved A/B and is unaffected. Re-record on a quiet machine if possible.")


def dump(doc: Dict[str, Any]) -> str:
    return json.dumps(doc, indent=2, sort_keys=True, ensure_ascii=False) + "\n"


def load_baseline(path: Path = BASELINE_PATH) -> Dict[str, Any]:
    doc = json.loads(path.read_text(encoding="utf-8"))
    if doc.get("schema") != SCHEMA_VERSION:
        raise ValueError(f"unsupported bench baseline schema {doc.get('schema')!r} in {path}")
    return doc


def format_findings(findings: Sequence[Dict[str, Any]]) -> str:
    lines = [f"{'metric':<36} {'kind':<8} {'baseline':>11} {'current':>11} {'limit':>11}  status"]
    for f in findings:
        fmt = lambda v: "-" if v is None else f"{v:.4f}".rstrip("0").rstrip(".")
        lines.append(f"{f['metric']:<36} {f['kind']:<8} {fmt(f['baseline']):>11} {fmt(f['current']):>11} "
                     f"{fmt(f['limit']):>11}  {f['status']}")
    return "\n".join(lines)


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--update-baseline", action="store_true", help=f"write {BASELINE_PATH.relative_to(ROOT)}")
    mode.add_argument("--compare", action="store_true",
                      help="compare absolute values against the baseline; exit 1 on regression")
    mode.add_argument("--ab", nargs="?", const="", default=None, metavar="REF",
                      help="gate counters against the baseline and timings via interleaved A/B of REF "
                           "(default: the baseline's git_commit) vs the working tree; exit 1 on regression")
    mode.add_argument("--ab-worker", type=Path, default=None, metavar="CODE_ROOT", help=argparse.SUPPRESS)
    parser.add_argument("--baseline", type=Path, default=BASELINE_PATH, help="baseline path (default: %(default)s)")
    parser.add_argument("--runs", type=int, default=None,
                        help=f"independent runs per scenario (default: {RUNS}; per A/B measurement: {AB_RUNS})")
    parser.add_argument("--rounds", type=int, default=AB_ROUNDS,
                        help="--ab: interleaved measurements per side (default: %(default)s)")
    parser.add_argument("--retries", type=int, default=AB_RETRIES,
                        help="--ab: re-measurements of a failing timing scenario (default: %(default)s)")
    parser.add_argument("--scenario", action="append", choices=SCENARIOS, help="limit to scenario(s)")
    parser.add_argument("--code-ref", default=None, metavar="REF",
                        help="--update-baseline: record REF as the baseline commit (default A/B reference) after "
                             "verifying that the working tree's production code is identical to REF")
    parser.add_argument("--inject-slowdown", type=float, default=0.0, metavar="FACTOR",
                        help="gate validation: slow measured entry points by FACTOR (0.2 = +20%%; side B only "
                             "with --ab); refused together with --update-baseline")
    args = parser.parse_args(argv)
    scenarios = tuple(args.scenario or SCENARIOS)
    if args.inject_slowdown and args.update_baseline:
        parser.error("--inject-slowdown cannot be combined with --update-baseline")
    if args.code_ref and not args.update_baseline:
        parser.error("--code-ref requires --update-baseline")

    if args.ab_worker is not None:
        return _ab_worker(args.ab_worker, scenarios, max(1, int(args.runs or AB_RUNS)), args.inject_slowdown)

    if args.ab is not None:
        return _ab_main(args, scenarios)

    runs = max(1, int(args.runs or RUNS))
    slowdown = inject_slowdown(args.inject_slowdown) if args.inject_slowdown > 0 else contextlib.nullcontext()

    if args.compare:
        baseline_doc = load_baseline(args.baseline)
        with slowdown:
            findings, current = gate(baseline_doc, runs=runs, scenarios=scenarios,
                                     log=lambda m: print(m, file=sys.stderr))
        print(format_findings(findings), file=sys.stderr)
        print(json.dumps({"metrics": current, "findings": findings}, indent=2, sort_keys=True))
        return 1 if failures(findings) else 0

    if args.update_baseline and set(scenarios) != set(SCENARIOS):
        parser.error("--update-baseline requires all scenarios")
    code_commit = production_code_commit(args.code_ref) if args.code_ref else None
    load_avg = load_average()  # before measuring: the bench itself adds ~1 to the load
    with slowdown:
        result = measure_all(runs, scenarios)
    doc = build_doc(result, load_avg=load_avg, code_commit=code_commit)
    if args.update_baseline:
        warning = load_warning(load_avg)
        if warning:
            _stderr(warning)
        args.baseline.write_text(dump(doc), encoding="utf-8")
        print(f"wrote {args.baseline}", file=sys.stderr)
    print(dump(doc), end="")
    return 0


def _ab_worker(code_root: Path, scenarios: Sequence[str], runs: int, slowdown: float) -> int:
    """`--ab-worker`: measure the production code in `code_root` with this harness; JSON on stdout."""
    import importlib

    code_root = code_root.resolve()
    if "concile" in sys.modules or "concile_server" in sys.modules:
        raise RuntimeError("bench worker: concile was imported before the code root was selected")
    sys.path.insert(0, str(code_root))
    for module in ("concile_server", "concile.orchestrator", "concile.event_log"):
        origin = Path(importlib.import_module(module).__file__ or "").resolve()
        if code_root not in origin.parents:
            raise RuntimeError(f"bench worker: {module} imported from {origin}, expected below {code_root}")
    ctx = inject_slowdown(slowdown) if slowdown > 0 else contextlib.nullcontext()
    with ctx:
        result = measure_all(runs, scenarios)
    print(json.dumps({"code_root": str(code_root), "metrics": result["metrics"], "details": result["details"]},
                     sort_keys=True))
    return 0


def _ab_main(args: argparse.Namespace, scenarios: Sequence[str]) -> int:
    """`--ab [REF]`: counters/bytes against the baseline file (in-process), timings via A/B."""
    baseline_doc = load_baseline(args.baseline)
    runs = max(1, int(args.runs or AB_RUNS))
    counter_findings, counter_current = gate(baseline_doc, runs=RUNS, scenarios=scenarios, timing=False,
                                             retries=0, log=_stderr)
    counter_findings = [f for f in counter_findings if f["kind"] != "timing"]
    timing_scenarios = [s for s in scenarios if s in AB_SCENARIOS]
    ab_findings: List[Dict[str, Any]] = []
    info: Dict[str, Any] = {}
    if timing_scenarios:
        ab_findings, info = ab_gate(baseline_doc, ref=args.ab or None, rounds=args.rounds, runs=runs,
                                    scenarios=timing_scenarios, retries=args.retries,
                                    slowdown_b=args.inject_slowdown, log=_stderr)
    _stderr("counters/bytes vs " + str(args.baseline) + ":\n" + format_findings(counter_findings))
    if ab_findings:
        _stderr(f"\ninterleaved A/B ({args.rounds} rounds x {runs} runs; A = {info['sha'][:12]}, "
                f"B = working tree):\n" + format_ab_findings(ab_findings))
    print(json.dumps({"counters": {"findings": counter_findings, "metrics": counter_current},
                      "ab": {"findings": ab_findings, "rounds": args.rounds, "runs": runs, **info},
                      "load_avg": load_average()}, indent=2, sort_keys=True))
    return 1 if failures(counter_findings) or failures(ab_findings) else 0


if __name__ == "__main__":
    sys.exit(main())
