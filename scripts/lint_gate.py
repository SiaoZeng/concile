#!/usr/bin/env python3
"""Ruff ratchet for swallowed exceptions (BLE001, S110, S112) against a frozen baseline.

The zero-error Ruff gate (``uvx ruff check concile concile_server.py tests scripts
plugins`` with the rule set in ``pyproject.toml``) stays the correctness gate. The
three exception-swallowing rules cannot join it yet because the existing code has
hundreds of violations; until the swallow sweep (task SW) removes them, this script
keeps their number from growing:

  * BLE001  blind ``except Exception`` / ``except BaseException``
  * S110    ``try``/``except``/``pass``
  * S112    ``try``/``except``/``continue``

It runs a pinned Ruff with ``--select BLE001,S110,S112`` over the gate paths, counts
violations per ``(file, rule)`` and compares them with ``.ruff-baseline.json``.
Counting instead of matching line numbers keeps the baseline stable when code moves
within a file.

The gate fails when
  * any ``(file, rule)`` pair has more violations than the baseline allows (new file,
    new rule or a higher count),
  * the repository-wide total of any ratcheted rule is higher than in the baseline, or
  * the baseline was generated with a different Ruff version.

Pairs whose count dropped below the baseline are reported; run ``--update`` to ratchet
the baseline down. ``--update`` writes deterministic JSON (sorted keys, fixed
indentation) so regenerated baselines diff cleanly. Once the sweep has brought every
count to zero, the rules move into ``[tool.ruff.lint] select`` and this script and the
baseline are removed.

Usage:
    python3 scripts/lint_gate.py            # check (exit 1 on regression)
    python3 scripts/lint_gate.py --update   # rewrite .ruff-baseline.json

Requires ``uvx`` (uv) on PATH; Ruff itself is fetched by uv at the pinned version.
Python 3.9 standard library only.
"""

import argparse
import json
import shutil
import subprocess
import sys
from collections import Counter
from pathlib import Path
from typing import Dict, List, Tuple

# Keep in sync with the Ruff steps in .github/workflows/ci.yml.
RUFF_VERSION = "0.17.6"
BASELINE_SCHEMA = 1
RATCHET_CODES = ("BLE001", "S110", "S112")
# Same paths as the zero-error gate in AGENTS.md and CI.
GATE_PATHS = ("concile", "concile_server.py", "tests", "scripts", "plugins")
SYNTAX_ERROR_KEY = "syntax-error"

REPO_ROOT = Path(__file__).resolve().parent.parent
BASELINE_PATH = REPO_ROOT / ".ruff-baseline.json"

Key = Tuple[str, str]


def _ruff_command() -> List[str]:
    uvx = shutil.which("uvx")
    if uvx is None:
        raise SystemExit("lint_gate: `uvx` not found on PATH; install uv (https://docs.astral.sh/uv/).")
    return [uvx, "ruff@{}".format(RUFF_VERSION)]


def run_ruff() -> List[dict]:
    """Run Ruff with only the ratcheted rules and return its JSON diagnostics."""
    cmd = _ruff_command() + [
        "check",
        "--output-format",
        "json",
        "--exit-zero",
        "--no-cache",
        "--select",
        ",".join(RATCHET_CODES),
        *GATE_PATHS,
    ]
    proc = subprocess.run(
        cmd,
        cwd=str(REPO_ROOT),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        universal_newlines=True,
        check=False,
    )
    if proc.returncode != 0:
        sys.stderr.write(proc.stderr)
        raise SystemExit("lint_gate: ruff exited with status {}".format(proc.returncode))
    try:
        diagnostics = json.loads(proc.stdout)
    except ValueError as exc:
        sys.stderr.write(proc.stderr)
        raise SystemExit("lint_gate: could not parse ruff JSON output: {}".format(exc)) from exc
    if not isinstance(diagnostics, list):
        raise SystemExit("lint_gate: unexpected ruff JSON output (expected a list)")
    return diagnostics


def _relative_path(filename: str) -> str:
    path = Path(filename).resolve()
    try:
        return path.relative_to(REPO_ROOT).as_posix()
    except ValueError:
        return path.as_posix()


def _code(item: dict) -> str:
    return item.get("code") or SYNTAX_ERROR_KEY


def count_violations(diagnostics: List[dict]) -> Counter:
    counts: Counter = Counter()
    for item in diagnostics:
        counts[(_relative_path(item["filename"]), _code(item))] += 1
    return counts


def load_baseline() -> Tuple[str, Counter]:
    if not BASELINE_PATH.is_file():
        raise SystemExit(
            "lint_gate: {} is missing; generate it with `python3 scripts/lint_gate.py --update`".format(BASELINE_PATH.name)
        )
    data = json.loads(BASELINE_PATH.read_text(encoding="utf-8"))
    if data.get("schema") != BASELINE_SCHEMA:
        raise SystemExit("lint_gate: unsupported baseline schema {!r}".format(data.get("schema")))
    counts: Counter = Counter()
    for filename, per_code in data.get("counts", {}).items():
        for code, count in per_code.items():
            counts[(filename, code)] = int(count)
    return str(data.get("ruff_version", "")), counts


def _totals(counts: Counter) -> Counter:
    totals: Counter = Counter()
    for (_filename, code), count in counts.items():
        totals[code] += count
    return totals


def write_baseline(counts: Counter) -> None:
    per_file: Dict[str, Dict[str, int]] = {}
    for (filename, code), count in counts.items():
        if count > 0:
            per_file.setdefault(filename, {})[code] = count
    data = {
        "schema": BASELINE_SCHEMA,
        "ruff_version": RUFF_VERSION,
        "rules": list(RATCHET_CODES),
        "totals": dict(_totals(counts)),
        "counts": per_file,
    }
    text = json.dumps(data, indent=2, sort_keys=True, ensure_ascii=True) + "\n"
    BASELINE_PATH.write_text(text, encoding="utf-8")


def _format_locations(diagnostics: List[dict], key: Key) -> List[str]:
    """List every current violation of one (file, rule) pair; counts cannot tell which one is new."""
    found = []
    for item in diagnostics:
        if (_relative_path(item["filename"]), _code(item)) != key:
            continue
        location = item.get("location") or {}
        found.append((int(location.get("row") or 0), int(location.get("column") or 0), item.get("message", "")))
    return ["      {}:{}:{}: {}".format(key[0], row, column, message) for row, column, message in sorted(found)]


def check(diagnostics: List[dict], current: Counter) -> int:
    baseline_version, baseline = load_baseline()
    if baseline_version != RUFF_VERSION:
        print(
            "lint_gate: baseline was generated with ruff {} but the gate pins ruff {}; "
            "regenerate it with --update in the same change that bumps RUFF_VERSION.".format(
                baseline_version or "<unknown>", RUFF_VERSION
            )
        )
        return 1

    regressions = sorted(key for key, count in current.items() if count > baseline.get(key, 0))
    improvements = sorted(key for key, count in baseline.items() if current.get(key, 0) < count)

    failed = False
    if regressions:
        failed = True
        print("lint_gate: new swallowed-exception violations (count per file/rule above baseline):")
        for key in regressions:
            print("  {} {}: {} > baseline {}".format(key[0], key[1], current[key], baseline.get(key, 0)))
            for line in _format_locations(diagnostics, key):
                print(line)

    current_totals = _totals(current)
    baseline_totals = _totals(baseline)
    for code in RATCHET_CODES:
        if current_totals.get(code, 0) > baseline_totals.get(code, 0):
            failed = True
            print(
                "lint_gate: {} total increased: {} > baseline {} (may only decrease)".format(
                    code, current_totals.get(code, 0), baseline_totals.get(code, 0)
                )
            )

    if improvements:
        print(
            "lint_gate: {} file/rule pair(s) are below the baseline; ratchet with "
            "`python3 scripts/lint_gate.py --update`:".format(len(improvements))
        )
        for key in improvements:
            print("  {} {}: {} < baseline {}".format(key[0], key[1], current.get(key, 0), baseline[key]))

    summary = ", ".join("{} {}".format(code, current_totals.get(code, 0)) for code in RATCHET_CODES)
    print("lint_gate: ruff {}: {} violation(s) total ({})".format(RUFF_VERSION, sum(current.values()), summary))
    if failed:
        print("lint_gate: FAILED")
        return 1
    print("lint_gate: OK (no new violations)")
    return 0


def main(argv: List[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--update", action="store_true", help="rewrite .ruff-baseline.json from the current tree")
    args = parser.parse_args(argv)

    diagnostics = run_ruff()
    current = count_violations(diagnostics)
    if args.update:
        write_baseline(current)
        print(
            "lint_gate: wrote {} ({} violation(s) in {} file/rule pair(s))".format(
                BASELINE_PATH.name, sum(current.values()), len(current)
            )
        )
        return 0
    return check(diagnostics, current)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
