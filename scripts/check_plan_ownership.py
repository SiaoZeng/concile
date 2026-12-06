#!/usr/bin/env python3
"""Check file ownership rules from a plan document's ```ownership block.

Default plan: docs/REFACTORING_PLAN_v1.1.md (section 5); the port of waves 0+1 onto
refactor/v1.2 uses docs/REFACTORING_DELTA_sota-1.2.md (section 5) via ``--plan``.

Two modes:

1. Plan check (default): within each parallel group (``waveN:`` label) no file
   or glob may belong to two tasks.

2. Branch check (``--task ID --branch REF [--base REF]``): every file changed on
   ``REF`` relative to its merge base with ``--base`` (default
   ``refactor/v1.2``) must be owned by task ``ID`` (or be listed via
   ``--extra``). Used by the coordinator before merging an agent branch.

Python 3.9 stdlib only.
"""

import argparse
import fnmatch
import re
import subprocess
import sys
from collections import defaultdict
from pathlib import Path
from typing import Dict, List, Tuple

ROOT = Path(__file__).resolve().parent.parent
PLAN = ROOT / "docs" / "REFACTORING_PLAN_v1.1.md"

_BLOCK_RE = re.compile(r"```ownership\n(.*?)```", re.S)
_ANNOTATION_RE = re.compile(r"\(.*?\)$")


def _normalize(entry: str) -> str:
    """Strip the ``+`` (new file) marker and ``(annotation)`` suffixes."""
    entry = _ANNOTATION_RE.sub("", entry.strip())
    if entry.endswith("+"):
        entry = entry[:-1]
    return entry


def parse_plan(text: str) -> Dict[str, Dict[str, List[str]]]:
    """Return ``{group: {task: [patterns]}}`` from the ownership block."""
    match = _BLOCK_RE.search(text)
    if not match:
        raise SystemExit("no ```ownership block found in plan")
    groups: Dict[str, Dict[str, List[str]]] = defaultdict(dict)
    for raw in match.group(1).splitlines():
        line = raw.strip()
        if not line:
            continue
        group, _, rest = line.partition(":")
        parts = rest.split()
        if len(parts) < 2:
            raise SystemExit("malformed ownership line: %r" % raw)
        task, entries = parts[0], [_normalize(p) for p in parts[1:]]
        groups[group.strip()].setdefault(task, []).extend(entries)
    return groups


def matches(pattern: str, path: str) -> bool:
    """Directory patterns end with ``/``; others are fnmatch globs."""
    if pattern.endswith("/"):
        return path.startswith(pattern)
    return fnmatch.fnmatchcase(path, pattern)


def _overlap(a: str, b: str) -> bool:
    if a == b:
        return True
    if a.endswith("/") or b.endswith("/"):
        da = a if a.endswith("/") else None
        db = b if b.endswith("/") else None
        return bool((da and b.startswith(da)) or (db and a.startswith(db)))
    return fnmatch.fnmatchcase(a, b) or fnmatch.fnmatchcase(b, a)


def check_plan(groups: Dict[str, Dict[str, List[str]]]) -> List[str]:
    errors: List[str] = []
    for group, tasks in sorted(groups.items()):
        items: List[Tuple[str, str]] = [
            (task, pat) for task, pats in tasks.items() for pat in pats
        ]
        for i, (task_a, pat_a) in enumerate(items):
            for task_b, pat_b in items[i + 1:]:
                if task_a != task_b and _overlap(pat_a, pat_b):
                    errors.append(
                        "%s: %s (%s) overlaps %s (%s)"
                        % (group, pat_a, task_a, pat_b, task_b)
                    )
    return errors


def changed_files(branch: str, base: str) -> List[str]:
    merge_base = subprocess.run(
        ["git", "merge-base", base, branch],
        cwd=ROOT, check=True, capture_output=True, text=True,
    ).stdout.strip()
    out = subprocess.run(
        ["git", "diff", "--name-only", merge_base, branch, "--"],
        cwd=ROOT, check=True, capture_output=True, text=True,
    ).stdout
    return [line for line in out.splitlines() if line]


def check_branch(groups, task: str, branch: str, base: str,
                 extra: List[str]) -> List[str]:
    patterns: List[str] = []
    for tasks in groups.values():
        patterns.extend(tasks.get(task, []))
    if not patterns:
        return ["task %s not found in ownership block" % task]
    patterns.extend(extra)
    return [
        "%s: %s not owned by task %s" % (branch, path, task)
        for path in changed_files(branch, base)
        if not any(matches(p, path) for p in patterns)
    ]


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--task")
    ap.add_argument("--branch")
    ap.add_argument("--base", default="refactor/v1.2")
    ap.add_argument("--plan", type=Path, default=PLAN,
                    help="plan document with an ```ownership block (default: %(default)s)")
    ap.add_argument("--extra", action="append", default=[],
                    help="additional allowed path/glob (repeatable)")
    args = ap.parse_args(argv)

    plan = args.plan if args.plan.is_absolute() else ROOT / args.plan
    groups = parse_plan(plan.read_text(encoding="utf-8"))
    if args.task or args.branch:
        if not (args.task and args.branch):
            ap.error("--task and --branch must be given together")
        errors = check_branch(groups, args.task, args.branch, args.base,
                              args.extra)
    else:
        errors = check_plan(groups)
    for err in errors:
        print(err)
    if not errors:
        print("ownership OK")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
