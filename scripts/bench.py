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
  non-background threads during one measured turn, counted at the single write chokepoint
  `EventLog._write_impl` (used by both `_write` and `_write_quiet`). Writes issued by the
  timer-driven `concile-db-flusher` thread are timing-dependent and are reported separately as
  `turn_{2,4}seat_flusher_txns` (informational, not gated).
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
* counter : fail if  current > baseline + tolerance (write transactions, wakeups, idle pollers;
            tolerance is 0 = exact, except +1 txn for the 4-seat turn, see `METRICS`).
Values below the baseline are reported as `improved` and never fail; adopt them with
`--update-baseline` (on a quiet machine). Timing values depend on the interpreter (CPython 3.14
is ~30 % faster here than 3.9) and the CPU, so timing metrics are only gated when the baseline's
`implementation`, Python major.minor, `machine` and `cpu_model` match the running environment;
otherwise they are reported as `skipped` with the reason, while counters/bytes stay gated.
Record the baseline with the interpreter that runs the test gate (`uv run`, see below).

Usage (from the repository root, Python 3.9+ stdlib only; `uv run python` = the G-test interpreter):
    uv run python scripts/bench.py --update-baseline  # (re-)record tests/bench_baseline.json
    uv run python scripts/bench.py --compare          # gate against the baseline, exit 1 on regression
    python3 scripts/bench.py                          # print current metrics as JSON
    python3 scripts/bench.py --compare --inject-slowdown 0.2   # demonstrate that the gate trips
"""

from __future__ import annotations

import argparse
import contextlib
import datetime
import json
import os
import platform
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

PROVIDERS = ("antigravity", "codex", "claude", "hermes", "opencode", "pi", "acp", "hermes_acp")
SEATS_2 = ("antigravity", "codex")
SEATS_4 = ("antigravity", "codex", "claude", "hermes")
# Access modes the default transports can enforce (mirrors the standard seats used by the test suite).
SEAT_ACCESS = {"antigravity": "turbo", "codex": "full-access", "claude": "read-only", "hermes": "full-access"}

# metric name -> (kind, unit, scenario that produces it, absolute counter tolerance)
# `turn_4seat_write_txns` gets +1: four parallel seats race their status transitions into
# `EventLog._flush_run`, and one flush may cover two dirty seats, so single turns measure 45-47
# (the 2-seat turn is exactly 25 in steady state). Every other counter is compared exactly.
METRICS: Dict[str, Tuple[str, str, str, float]] = {
    "turn_2seat_overhead_ms": ("timing", "ms", "turn_2seat", 0.0),
    "turn_2seat_write_txns": ("counter", "txns", "turn_2seat", 0.0),
    "turn_2seat_flusher_txns": ("info", "txns", "turn_2seat", 0.0),
    "turn_4seat_overhead_ms": ("timing", "ms", "turn_4seat", 0.0),
    "turn_4seat_write_txns": ("counter", "txns", "turn_4seat", 1.0),
    "turn_4seat_flusher_txns": ("info", "txns", "turn_4seat", 0.0),
    "poll_incremental_bytes": ("bytes", "B", "poll", 0.0),
    "poll_incremental_ms": ("timing", "ms", "poll", 0.0),
    "poll_unchanged_bytes": ("bytes", "B", "poll", 0.0),
    "poll_unchanged_ms": ("timing", "ms", "poll", 0.0),
    "idle_wakeups": ("counter", "wakeups", "idle", 0.0),
    "idle_timed_waiters": ("counter", "threads", "idle", 0.0),
    "catalog_warm_ms": ("timing", "ms", "catalog", 0.0),
}
SCENARIOS = ("turn_2seat", "turn_4seat", "poll", "idle", "catalog")


# --------------------------------------------------------------------------- fakes


class FakeAdapter:
    """In-memory provider adapter usable for every Concile provider slot (catalog + turns).

    `run_turn` binds a session, acknowledges context delivery and streams `STREAM_DELTAS` deltas
    through the orchestrator callbacks, like a real adapter does, but performs no I/O. The time
    spent in the fake's own code (excluding orchestrator callbacks) is recorded per call so the
    harness can subtract it from the turn wall time.
    """

    def __init__(self, provider: str) -> None:
        self.provider = provider
        self._lock = threading.Lock()
        self.self_times: List[float] = []
        self.turns = 0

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
        elapsed = time.perf_counter() - t_start - in_callbacks
        with self._lock:
            self.self_times.append(elapsed)
        return result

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


class TxnCounter:
    """Counts write transactions at `EventLog._write_impl` (the only `BEGIN IMMEDIATE` site)."""

    BACKGROUND_THREADS = ("concile-db-flusher",)

    def __init__(self, log: Any) -> None:
        self._log = log
        self._lock = threading.Lock()
        self.foreground = 0
        self.background = 0
        orig = log._write_impl

        def _counting_write_impl(*args: Any, **kwargs: Any) -> Any:
            name = threading.current_thread().name
            with self._lock:
                if name in self.BACKGROUND_THREADS:
                    self.background += 1
                else:
                    self.foreground += 1
            return orig(*args, **kwargs)

        log._write_impl = _counting_write_impl

    def reset(self) -> None:
        with self._lock:
            self.foreground = 0
            self.background = 0

    def snapshot(self) -> Tuple[int, int]:
        with self._lock:
            return self.foreground, self.background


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


class Rig:
    """One fresh EventLog + orchestrator + MCP server on a temp database with fake adapters."""

    def __init__(self, base: Path, seats: Sequence[str]) -> None:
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
        self.seats = tuple(seats)
        seat_configs = [
            {"handle": p, "provider": p, "label": p, "model": f"{p}-bench", "effort": "medium",
             "access_mode": SEAT_ACCESS[p], "enabled": True,
             **({"profile": "default"} if p == "hermes" else {})}
            for p in self.seats
        ]
        self.room = self.log.create_room(title="Bench", workspace_path=str(self.workspace), seat_configs=seat_configs)
        self.room_id = self.room["room_id"]
        self._turn_no = 0

    def turn(self) -> Tuple[float, float, int, int]:
        """Run one parallel chat turn; return (wall_s, adapter_critical_s, fg_txns, bg_txns)."""
        self._turn_no += 1
        for f in self.fakes.values():
            f.take_self_times()
        self.txns.reset()
        t0 = time.perf_counter()
        res = self.orch.send_message(room_id=self.room_id, prompt=f"bench turn {self._turn_no}", mode="chat",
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


def run_turn_scenario(seats: Sequence[str], details: Optional[Dict[str, Any]] = None) -> Dict[str, float]:
    with _scenario_dir("turn") as tmp:
        base = Path(tmp)
        with isolated_env(base):
            rig = Rig(base, seats)
            try:
                for _ in range(TURN_WARMUP):
                    rig.turn()
                overheads: List[float] = []
                fgs: List[int] = []
                bgs: List[int] = []
                for _ in range(TURN_ITERATIONS):
                    wall, adapter, fg, bg = rig.turn()
                    overheads.append((wall - adapter) * 1000.0)
                    fgs.append(fg)
                    bgs.append(bg)
            finally:
                rig.close()
    n = len(seats)
    if details is not None:
        details.setdefault(f"turn_{n}seat_write_txns_min_max", []).append([min(fgs), max(fgs)])
    return {
        f"turn_{n}seat_overhead_ms": _median(overheads),
        f"turn_{n}seat_write_txns": _median(fgs),
        f"turn_{n}seat_flusher_txns": _median(bgs),
    }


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


# --------------------------------------------------------------------------- baseline I/O


def _git(*args: str) -> str:
    try:
        return subprocess.run(["git", *args], cwd=str(ROOT), capture_output=True, text=True, timeout=10,
                              check=True).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return "unknown"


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


def metadata() -> Dict[str, Any]:
    return {
        "python": platform.python_version(),
        "cpu_model": _cpu_model(),
        "implementation": platform.python_implementation(),
        "machine": platform.machine(),
        "platform": platform.platform(),
        "cpu_count": os.cpu_count(),
        "git_commit": _git("rev-parse", "HEAD"),
        "production_code_dirty": bool(_git("status", "--porcelain", "--", "concile", "concile_server.py")),
        "date": datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0).isoformat(),
        "runs": RUNS,
        "rules": {
            "timing": f"fail if current > baseline + max({TIMING_REL_TOL} * baseline, {TIMING_ABS_FLOOR_MS} ms)",
            "bytes": f"fail if current > baseline + max({BYTES_REL_TOL} * baseline, {BYTES_ABS_FLOOR} B)",
            "counter": "fail if current > baseline + tolerance (0, or 1 for turn_4seat_write_txns)",
            "info": "not gated",
        },
    }


def build_doc(result: Dict[str, Any]) -> Dict[str, Any]:
    return {"schema": SCHEMA_VERSION, "metadata": metadata(), "metrics": result["metrics"],
            "details": result.get("details", {})}


def dump(doc: Dict[str, Any]) -> str:
    return json.dumps(doc, indent=2, sort_keys=True, ensure_ascii=False) + "\n"


def load_baseline(path: Path = BASELINE_PATH) -> Dict[str, Any]:
    doc = json.loads(path.read_text(encoding="utf-8"))
    if doc.get("schema") != SCHEMA_VERSION:
        raise ValueError(f"unsupported bench baseline schema {doc.get('schema')!r} in {path}")
    return doc


def format_findings(findings: Sequence[Dict[str, Any]]) -> str:
    lines = [f"{'metric':<28} {'kind':<8} {'baseline':>11} {'current':>11} {'limit':>11}  status"]
    for f in findings:
        fmt = lambda v: "-" if v is None else f"{v:.4f}".rstrip("0").rstrip(".")  # noqa: E731
        lines.append(f"{f['metric']:<28} {f['kind']:<8} {fmt(f['baseline']):>11} {fmt(f['current']):>11} "
                     f"{fmt(f['limit']):>11}  {f['status']}")
    return "\n".join(lines)


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--update-baseline", action="store_true", help=f"write {BASELINE_PATH.relative_to(ROOT)}")
    mode.add_argument("--compare", action="store_true", help="compare against the baseline; exit 1 on regression")
    parser.add_argument("--baseline", type=Path, default=BASELINE_PATH, help="baseline path (default: %(default)s)")
    parser.add_argument("--runs", type=int, default=RUNS, help="independent runs per scenario (default: %(default)s)")
    parser.add_argument("--scenario", action="append", choices=SCENARIOS, help="limit to scenario(s)")
    parser.add_argument("--inject-slowdown", type=float, default=0.0, metavar="FACTOR",
                        help="gate validation: slow measured entry points by FACTOR (0.2 = +20%%); "
                             "refused together with --update-baseline")
    args = parser.parse_args(argv)
    runs = max(1, int(args.runs))
    scenarios = tuple(args.scenario or SCENARIOS)
    if args.inject_slowdown and args.update_baseline:
        parser.error("--inject-slowdown cannot be combined with --update-baseline")
    slowdown = inject_slowdown(args.inject_slowdown) if args.inject_slowdown > 0 else contextlib.nullcontext()

    if args.compare:
        baseline_doc = load_baseline(args.baseline)
        with slowdown:
            findings, current = gate(baseline_doc, runs=runs, scenarios=scenarios,
                                     log=lambda m: print(m, file=sys.stderr))
        print(format_findings(findings), file=sys.stderr)
        print(json.dumps({"metrics": current, "findings": findings}, indent=2, sort_keys=True))
        return 1 if failures(findings) else 0

    with slowdown:
        result = measure_all(runs, scenarios)
    doc = build_doc(result)
    if args.update_baseline:
        if set(scenarios) != set(SCENARIOS):
            parser.error("--update-baseline requires all scenarios")
        args.baseline.write_text(dump(doc), encoding="utf-8")
        print(f"wrote {args.baseline}", file=sys.stderr)
    print(dump(doc), end="")
    return 0


if __name__ == "__main__":
    sys.exit(main())
