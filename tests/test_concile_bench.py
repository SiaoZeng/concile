"""G-perf benchmark gate: compares in-process mock benchmarks against `tests/bench_baseline.json`.

The measurement harness and the comparison rule live in `scripts/bench.py` (see its docstring).
Re-record the baseline on a quiet machine with `python3 scripts/bench.py --update-baseline`.
"""

from __future__ import annotations

import importlib.util
import sys
import threading
import time
import warnings
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

_spec = importlib.util.spec_from_file_location("concile_bench", ROOT / "scripts" / "bench.py")
bench = importlib.util.module_from_spec(_spec)
assert _spec.loader is not None
sys.modules["concile_bench"] = bench
_spec.loader.exec_module(bench)


def _metric(kind: str, value: float) -> dict:
    return {"kind": kind, "unit": "", "value": value, "runs": [value] * 3}


def _status(findings, name):
    return next(f["status"] for f in findings if f["metric"] == name)


# --------------------------------------------------------------------------- comparison rule


def test_compare_flags_regressions_and_tolerates_noise():
    base = {
        "turn_2seat_overhead_ms": _metric("timing", 3.0),
        "poll_unchanged_ms": _metric("timing", 0.01),
        "poll_incremental_bytes": _metric("bytes", 14000.0),
        "poll_unchanged_bytes": _metric("bytes", 278.0),
        "turn_2seat_write_txns": _metric("counter", 25.0),
        "turn_4seat_write_txns": _metric("counter", 46.0),
        "idle_wakeups": _metric("counter", 0.0),
        "turn_2seat_flusher_txns": _metric("info", 0.0),
        "catalog_warm_ms": _metric("timing", 0.3),
    }
    ok = {
        "turn_2seat_overhead_ms": _metric("timing", 3.0 * 1.09),  # inside +10 %
        "poll_unchanged_ms": _metric("timing", 0.025),  # sub-ms jitter inside the 0.02 ms floor
        "poll_incremental_bytes": _metric("bytes", 14000.0 + 100),  # float/id length jitter
        "poll_unchanged_bytes": _metric("bytes", 278.0 + 16),
        "turn_2seat_write_txns": _metric("counter", 25.0),
        "turn_4seat_write_txns": _metric("counter", 47.0),  # documented +1 race tolerance
        "idle_wakeups": _metric("counter", 0.0),
        "turn_2seat_flusher_txns": _metric("info", 9.0),  # informational only
        "catalog_warm_ms": _metric("timing", 0.2),
    }
    findings = bench.compare(base, ok)
    assert bench.failures(findings) == []
    assert _status(findings, "catalog_warm_ms") == "improved"
    assert _status(findings, "turn_2seat_flusher_txns") == "info"

    slow = dict(ok)
    slow["turn_2seat_overhead_ms"] = _metric("timing", 3.0 * 1.2)  # +20 %
    slow["catalog_warm_ms"] = _metric("timing", 0.3 * 1.2)
    slow["poll_incremental_bytes"] = _metric("bytes", 14000.0 * 1.02)
    slow["turn_2seat_write_txns"] = _metric("counter", 26.0)  # one extra transaction
    slow["turn_4seat_write_txns"] = _metric("counter", 48.0)
    slow["idle_wakeups"] = _metric("counter", 1.0)
    del slow["poll_unchanged_bytes"]
    failed = {f["metric"]: f["status"] for f in bench.failures(bench.compare(base, slow))}
    assert failed == {
        "turn_2seat_overhead_ms": "regressed",
        "catalog_warm_ms": "regressed",
        "poll_incremental_bytes": "regressed",
        "turn_2seat_write_txns": "regressed",
        "turn_4seat_write_txns": "regressed",
        "idle_wakeups": "regressed",
        "poll_unchanged_bytes": "missing",
    }


def test_gate_retries_only_timing_metrics_and_keeps_best_median():
    baseline = {"metrics": {name: _metric(spec[0], 10.0) for name, spec in bench.METRICS.items()}}
    calls = []

    def fake_measure(scenario, runs):
        calls.append(scenario)
        attempt = calls.count(scenario)
        out = {}
        for name, (kind, _unit, scen, _tol) in bench.METRICS.items():
            if scen != scenario:
                continue
            value = 10.0
            if name == "catalog_warm_ms":
                value = 20.0 if attempt < 3 else 10.5  # transient load, recovers on the 2nd retry
            if name == "turn_2seat_overhead_ms":
                value = 13.0  # persistent slowdown
            if name == "turn_4seat_write_txns":
                value = 12.0  # deterministic counter regression: must not be retried
            out[name] = _metric(kind, value)
        return out

    findings, current = bench.gate(baseline, retries=2, measure=fake_measure, timing=True)
    failed = {f["metric"] for f in bench.failures(findings)}
    assert failed == {"turn_2seat_overhead_ms", "turn_4seat_write_txns"}
    assert current["catalog_warm_ms"]["value"] == 10.5
    assert calls.count("catalog") == 3 and calls.count("turn_2seat") == 3
    assert calls.count("turn_4seat") == 1  # counter regressions are never re-measured


def test_timing_is_only_gated_on_the_recording_interpreter_and_cpu():
    base = {"catalog_warm_ms": _metric("timing", 1.0), "idle_wakeups": _metric("counter", 0.0)}
    cur = {"catalog_warm_ms": _metric("timing", 5.0), "idle_wakeups": _metric("counter", 1.0)}
    findings = bench.compare(base, cur, timing=False)
    assert _status(findings, "catalog_warm_ms") == "skipped"
    assert [f["metric"] for f in bench.failures(findings)] == ["idle_wakeups"]

    same = {"metadata": bench.metadata()}
    assert bench.timing_comparable(same) == (True, "")
    other = {"metadata": dict(bench.metadata(), python="2.7.18")}
    ok, reason = bench.timing_comparable(other)
    assert ok is False and "python_minor" in reason and "--update-baseline" in reason


# --------------------------------------------------------------------------- instrumentation


def test_idle_instrument_detects_a_polling_background_thread(monkeypatch):
    """The idle metric is only meaningful if a real poller shows up in it."""
    orig_wait, orig_sleep = threading.Condition.wait, time.sleep
    stop = threading.Event()
    orig_init = bench.Rig.__init__
    orig_close = bench.Rig.close

    def init_with_poller(self, *args, **kwargs):
        orig_init(self, *args, **kwargs)

        def _poll():
            while not stop.wait(0.1):
                pass

        threading.Thread(target=_poll, daemon=True, name="bench-test-poller").start()

    def close_and_stop(self):
        stop.set()
        orig_close(self)

    monkeypatch.setattr(bench.Rig, "__init__", init_with_poller)
    monkeypatch.setattr(bench.Rig, "close", close_and_stop)
    details: dict = {}
    got = bench.run_idle_scenario(details)
    assert got["idle_wakeups"] >= 5, got
    assert got["idle_timed_waiters"] >= 1, got
    assert "bench-test-poller" in details["idle_wakeup_threads"][0]
    assert any(w.startswith("bench-test-poller:0.1") for w in details["idle_timed_waiters"][0])
    # Instrumentation is fully removed afterwards.
    assert threading.Condition.wait is orig_wait
    assert time.sleep is orig_sleep


# --------------------------------------------------------------------------- the gate


def test_benchmark_gate_against_baseline():
    baseline = bench.load_baseline()
    assert set(baseline["metrics"]) == set(bench.METRICS), (
        "baseline is stale: re-run scripts/bench.py --update-baseline"
    )
    messages = []
    findings, current = bench.gate(baseline, retries=2, log=messages.append)
    report = bench.format_findings(findings)
    print(report)
    print("\n".join(messages))
    comparable, reason = bench.timing_comparable(baseline)
    if not comparable:
        warnings.warn(reason, stacklevel=2)
    assert current["idle_wakeups"]["value"] == 0, report
    assert bench.failures(findings) == [], f"G-perf regression against tests/bench_baseline.json:\n{report}"


def test_gate_detects_injected_twenty_percent_slowdown():
    """Validation required by the plan: +20 % on the measured entry points must fail the gate.

    Clean and slowed measurements are taken back-to-back (the clean run acts as baseline) so the
    check does not depend on the machine the committed baseline was recorded on. Under heavy
    machine load a single attempt can miss, so a metric counts as detected if any of 3 attempts
    flags it. The ~10 us unchanged poll is below the 0.02 ms absolute floor and is not expected
    to trip on +20 % (by design of the floor).
    """
    scenarios = ("turn_2seat", "poll", "catalog")
    expected = {"turn_2seat_overhead_ms", "poll_incremental_ms", "catalog_warm_ms"}
    detected: set = set()
    counters_clean = True
    for _attempt in range(3):
        clean = {}
        for scen in scenarios:
            clean.update(bench.measure_scenario(scen))
        with bench.inject_slowdown(0.2):
            slowed = {}
            for scen in scenarios:
                slowed.update(bench.measure_scenario(scen))
        findings = bench.compare(clean, slowed)
        flagged = {f["metric"] for f in bench.failures(findings)}
        detected |= flagged & expected
        counters_clean = counters_clean and not any(
            f["kind"] in ("counter", "bytes") for f in bench.failures(findings))
        if detected == expected:
            break
    assert detected == expected, f"slowdown not detected for {sorted(expected - detected)}"
    assert counters_clean, "a pure timing slowdown must not change counters or payload sizes"
    # The injection is fully reverted.
    from concile.orchestrator import ConcileOrchestrator

    assert "get_catalog" not in ConcileOrchestrator.__dict__


@pytest.mark.parametrize("path", [bench.BASELINE_PATH])
def test_baseline_file_is_stable_sorted_json_with_metadata(path):
    text = path.read_text(encoding="utf-8")
    doc = bench.load_baseline(path)
    assert text == bench.dump(doc), "baseline must be written by scripts/bench.py (sorted, indented)"
    meta = doc["metadata"]
    for key in ("python", "machine", "git_commit", "date", "runs", "rules"):
        assert meta.get(key), key
    for name, m in doc["metrics"].items():
        assert len(m["runs"]) == meta["runs"], name
        assert m["kind"] == bench.METRICS[name][0], name
