#!/usr/bin/env python3
"""Concile architecture report (G-arch, non-blocking in wave 0).

(a) Provider-name string literals outside `concile/providers/`: every `str` constant in code
    (docstrings excluded, f-string literal parts included) that names a provider. The compound
    provider ids `agy_acp` and `hermes_acp` (ACP presets) are matched first as whole words
    (`agy_acp_stdio` counts as `agy_acp`, not as `agy` + `acp`); the rest of the lower-cased
    text is split on non-alphanumeric characters and matched against the tokens codex, claude,
    pi, agy, hermes, opencode, acp; `antigravity` is the provider id of agy and is counted as
    `agy`. Together these cover every id in `concile.db_schema.VALID_PROVIDERS` and
    the adapter ids of `concile.providers.drivers.ACP_FLAVORS`. Counts are reported per file (literals) and per
    provider (hits).
(b) Function size budget: lines of code per function/method (AST `lineno`..`end_lineno`, the
    `def` line through the last body line; nested functions are reported on their own and are
    also part of their enclosing function), the top-N largest and every function over
    `--max-loc`.

Usage (repository root, Python 3.9+ stdlib only):
    python3 scripts/arch_report.py                     # text report
    python3 scripts/arch_report.py --max-loc 150 --top 10 --json
"""

from __future__ import annotations

import argparse
import ast
import json
import re
import sys
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Sequence, Set, Tuple

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_PATHS = ("concile", "concile_server.py")
PROVIDER_DIR = Path("concile") / "providers"
PROVIDER_TOKENS: Dict[str, str] = {
    "codex": "codex",
    "claude": "claude",
    "pi": "pi",
    "agy": "agy",
    "antigravity": "agy",
    "hermes": "hermes",
    "opencode": "opencode",
    "acp": "acp",
}
# Provider ids that contain `_` and would otherwise be split into two single-token providers.
COMPOUND_PROVIDER_IDS: Tuple[str, ...] = ("agy_acp", "hermes_acp")
_COMPOUND = re.compile(r"(?<![a-z0-9])(" + "|".join(map(re.escape, COMPOUND_PROVIDER_IDS)) + r")(?![a-z0-9])")
_SPLIT = re.compile(r"[^a-z0-9]+")


def iter_python_files(paths: Sequence[str], root: Path = ROOT) -> Iterator[Path]:
    for raw in paths:
        p = (root / raw).resolve()
        if p.is_file() and p.suffix == ".py":
            yield p
        elif p.is_dir():
            yield from sorted(q for q in p.rglob("*.py") if "__pycache__" not in q.parts)


def _rel(path: Path, root: Path = ROOT) -> str:
    try:
        return path.relative_to(root).as_posix()
    except ValueError:
        return path.as_posix()


def _docstring_nodes(tree: ast.AST) -> Set[int]:
    ids: Set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            body = getattr(node, "body", [])
            if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant) \
                    and isinstance(body[0].value.value, str):
                ids.add(id(body[0].value))
    return ids


def provider_tokens(text: str) -> List[str]:
    """Providers named in a literal (each provider at most once, compound ids first)."""
    found: List[str] = []
    lowered = text.lower()
    for match in _COMPOUND.finditer(lowered):
        if match.group(1) not in found:
            found.append(match.group(1))
    for tok in _SPLIT.split(_COMPOUND.sub(" ", lowered)):
        prov = PROVIDER_TOKENS.get(tok)
        if prov and prov not in found:
            found.append(prov)
    return found


def scan_provider_literals(path: Path) -> Tuple[int, Dict[str, int]]:
    """Return (#literals naming a provider, {provider: #literals}) for one file."""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    docstrings = _docstring_nodes(tree)
    literals = 0
    per_provider: Dict[str, int] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docstrings:
            hits = provider_tokens(node.value)
            if hits:
                literals += 1
                for prov in hits:
                    per_provider[prov] = per_provider.get(prov, 0) + 1
    return literals, per_provider


def _walk_functions(node: ast.AST, prefix: str) -> Iterator[Tuple[str, ast.AST]]:
    for child in ast.iter_child_nodes(node):
        if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
            qual = f"{prefix}{child.name}"
            yield qual, child
            yield from _walk_functions(child, f"{qual}.<locals>.")
        elif isinstance(child, ast.ClassDef):
            yield from _walk_functions(child, f"{prefix}{child.name}.")
        else:
            yield from _walk_functions(child, prefix)


def function_sizes(path: Path, root: Path = ROOT) -> List[Dict[str, Any]]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    out: List[Dict[str, Any]] = []
    for qual, fn in _walk_functions(tree, ""):
        start = fn.lineno  # type: ignore[attr-defined]
        end = getattr(fn, "end_lineno", None) or start
        out.append({"file": _rel(path, root), "function": qual, "line": start, "loc": end - start + 1})
    return out


def build_report(paths: Sequence[str] = DEFAULT_PATHS, *, max_loc: int = 150, top: int = 10,
                 root: Path = ROOT) -> Dict[str, Any]:
    files = list(iter_python_files(paths, root))
    provider_dir = (root / PROVIDER_DIR).resolve()
    literal_files: List[Dict[str, Any]] = []
    totals: Dict[str, int] = {}
    functions: List[Dict[str, Any]] = []
    for path in files:
        functions.extend(function_sizes(path, root))
        if provider_dir == path or provider_dir in path.parents:
            continue
        count, per_provider = scan_provider_literals(path)
        if count:
            literal_files.append({"file": _rel(path, root), "literals": count,
                                  "providers": dict(sorted(per_provider.items()))})
            for prov, n in per_provider.items():
                totals[prov] = totals.get(prov, 0) + n
    literal_files.sort(key=lambda r: (-r["literals"], r["file"]))
    functions.sort(key=lambda r: (-r["loc"], r["file"], r["line"]))
    offenders = [f for f in functions if f["loc"] > max_loc]
    return {
        "scanned_paths": list(paths),
        "files_scanned": len(files),
        "provider_literals": {
            "excluded_dir": PROVIDER_DIR.as_posix(),
            "total_literals": sum(r["literals"] for r in literal_files),
            "files_with_literals": len(literal_files),
            "per_provider": dict(sorted(totals.items())),
            "files": literal_files,
        },
        "function_loc": {
            "functions": len(functions),
            "max_loc": max_loc,
            "top": functions[:top],
            "over_max": offenders,
            "over_max_count": len(offenders),
        },
    }


def format_text(report: Dict[str, Any]) -> str:
    pl = report["provider_literals"]
    fl = report["function_loc"]
    lines = [
        f"G-arch report ({report['files_scanned']} files: {', '.join(report['scanned_paths'])})",
        "",
        f"(a) provider-name literals outside {pl['excluded_dir']}/: {pl['total_literals']} literals "
        f"in {pl['files_with_literals']} files",
        "    per provider: " + ", ".join(f"{k}={v}" for k, v in pl["per_provider"].items()),
    ]
    for r in pl["files"]:
        provs = " ".join(f"{k}={v}" for k, v in r["providers"].items())
        lines.append(f"    {r['literals']:>5}  {r['file']:<40} {provs}")
    lines += ["", f"(b) top {len(fl['top'])} of {fl['functions']} functions by LOC"]
    for f in fl["top"]:
        lines.append(f"    {f['loc']:>5}  {f['file']}:{f['line']}  {f['function']}")
    lines += ["", f"    functions over --max-loc {fl['max_loc']}: {fl['over_max_count']}"]
    for f in fl["over_max"]:
        lines.append(f"    {f['loc']:>5}  {f['file']}:{f['line']}  {f['function']}")
    return "\n".join(lines)


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("paths", nargs="*", default=list(DEFAULT_PATHS),
                        help="files/directories relative to the repo root (default: %(default)s)")
    parser.add_argument("--max-loc", type=int, default=150, help="function LOC budget (default: %(default)s)")
    parser.add_argument(
        "--top", type=int, default=10, help="number of largest functions to list (default: %(default)s)"
    )
    parser.add_argument("--json", action="store_true", help="emit JSON instead of text")
    args = parser.parse_args(argv)
    report = build_report(args.paths, max_loc=max(1, args.max_loc), top=max(0, args.top))
    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        print(format_text(report))
    return 0  # report only (non-blocking in wave 0)


if __name__ == "__main__":
    sys.exit(main())
