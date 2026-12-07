#!/usr/bin/env python3
"""Generate the Codex app-server protocol digest from the INSTALLED `codex` CLI (plan v1.1 task 3D, pattern M6).

Runs ``codex app-server generate-json-schema --experimental --out <tmp>`` (a static schema dump: no app-server,
no session, no model turn) and writes ``concile/providers/codex/_generated/app_server_protocol.py``.

The full bundle is ~6 MiB of JSON Schema (883 v2 definitions). Concile needs a compact digest of it:

* every method name per direction (client requests / notifications, server requests / notifications), so the
  adapter can be checked against the protocol of the installed binary (unknown methods are warned about once);
* the parameter shape (`required`, `properties`) of exactly the methods Concile's Codex code mentions as string
  literals (found by AST over ``concile/codex_adapter.py``, ``concile/providers/codex/*.py`` and the live probe
  ``scripts/live_restart_codex.py``), for the runtime required-field check and the schema tests;
* the few enums the adapter branches on (turn status, thread item types, goal status, `codexErrorInfo` values).

Usage: ``python3 scripts/gen_codex_protocol.py [--codex /path/to/codex] [--check]``. ``--check`` exits 1 when
the committed digest differs from what the installed CLI generates (no file is written).
Python 3.9 stdlib only.
"""

from __future__ import annotations

import argparse
import ast
import json
import pprint
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Set, Tuple

REPO = Path(__file__).resolve().parents[1]
OUT = REPO / "concile" / "providers" / "codex" / "_generated" / "app_server_protocol.py"
# The live probe sends requests the adapter does not (`account/read`); its shapes belong in the digest too, or
# `check_request` warns "no parameter shape in the digest" for a request that is correct.
SCANNED = [REPO / "concile" / "codex_adapter.py", *sorted((REPO / "concile" / "providers" / "codex").glob("*.py")),
           REPO / "scripts" / "live_restart_codex.py"]
TIMEOUT_S = 60

# (schema file, digest name, frames carry an `id`)
_DIRECTIONS = (
    ("ClientRequest.json", "CLIENT_REQUESTS"),
    ("ClientNotification.json", "CLIENT_NOTIFICATIONS"),
    ("ServerRequest.json", "SERVER_REQUESTS"),
    ("ServerNotification.json", "SERVER_NOTIFICATIONS"),
)
_ENUMS = (("TurnStatus", "TURN_STATUSES"), ("ThreadGoalStatus", "GOAL_STATUSES"))


def _run_generator(codex: str, out_dir: Path) -> str:
    version = subprocess.run([codex, "--version"], capture_output=True, text=True, timeout=TIMEOUT_S, check=True)
    subprocess.run([codex, "app-server", "generate-json-schema", "--experimental", "--out", str(out_dir)],
                   capture_output=True, text=True, timeout=TIMEOUT_S, check=True)
    return version.stdout.strip()


def _load(path: Path) -> Dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def _methods(bundle: Mapping[str, Any]) -> Dict[str, str]:
    """method -> params definition name ('' when the method takes no params)."""
    out: Dict[str, str] = {}
    for variant in bundle.get("oneOf", []):
        props = variant.get("properties", {})
        enum = props.get("method", {}).get("enum") or []
        if len(enum) != 1:
            raise SystemExit(f"unexpected method variant: {json.dumps(variant)[:200]}")
        ref = str(props.get("params", {}).get("$ref") or "")
        out[str(enum[0])] = ref.rsplit("/", 1)[-1] if ref else ""
    return out


def _shape(definitions: Mapping[str, Any], name: str) -> Tuple[Tuple[str, ...], Tuple[str, ...]]:
    if not name:
        return (), ()
    schema = definitions[name]
    return tuple(sorted(schema.get("required") or ())), tuple(sorted((schema.get("properties") or {}).keys()))


def _string_literals(paths: Iterable[Path]) -> Set[str]:
    found: Set[str] = set()
    for path in paths:
        if path.name.startswith("_"):
            continue
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"), filename=str(path))):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                found.add(node.value)
    return found


def _enum(definitions: Mapping[str, Any], name: str) -> Tuple[str, ...]:
    return tuple(definitions[name]["enum"])


def _error_infos(definitions: Mapping[str, Any]) -> Tuple[str, ...]:
    values: List[str] = []
    for variant in definitions["CodexErrorInfo"]["anyOf"]:
        values.extend(variant.get("enum") or ())
        values.extend(variant.get("required") or ())  # object variants: their single key names the error
    return tuple(values)


def _item_types(definitions: Mapping[str, Any]) -> Tuple[str, ...]:
    return tuple(v["properties"]["type"]["enum"][0] for v in definitions["ThreadItem"]["oneOf"])


def build_digest(schema_dir: Path, version: str) -> str:
    v2 = _load(schema_dir / "codex_app_server_protocol.v2.schemas.json")["definitions"]
    used = _string_literals(SCANNED)
    sections: List[str] = []
    for file_name, digest_name in _DIRECTIONS:
        bundle = _load(schema_dir / file_name)
        definitions = {**v2, **bundle.get("definitions", {})}
        methods = _methods(bundle)
        shapes = {m: _shape(definitions, ref) for m, ref in sorted(methods.items()) if m in used}
        sections.append(f"{digest_name}: FrozenSet[str] = frozenset({pprint.pformat(sorted(methods), width=116, compact=True)})")
        sections.append(f"{digest_name}_PARAMS: Dict[str, Tuple[Tuple[str, ...], Tuple[str, ...]]] = "
                        f"{pprint.pformat(shapes, width=116, compact=True, sort_dicts=True)}")
    for def_name, digest_name in _ENUMS:
        sections.append(f"{digest_name}: Tuple[str, ...] = {_enum(v2, def_name)!r}")
    sections.append(f"THREAD_ITEM_TYPES: Tuple[str, ...] = {_item_types(v2)!r}")
    sections.append(f"ERROR_INFOS: Tuple[str, ...] = {pprint.pformat(_error_infos(v2), width=116, compact=True)}")
    header = (
        f'"""GENERATED by scripts/gen_codex_protocol.py from `{version}`'
        ' (`codex app-server generate-json-schema --experimental`). Do not edit.\n\n'
        "Method names of every direction, the parameter shapes `(required, properties)` of the methods Concile's\n"
        'Codex code names, and the enums it branches on. Regenerate after a Codex CLI upgrade.\n"""\n\n'
        "from typing import Dict, FrozenSet, Tuple\n\n"
        f"CODEX_VERSION = {version!r}\n\n"
    )
    return header + "\n\n".join(sections) + "\n"


def main(argv: List[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--codex", default=shutil.which("codex") or "", help="codex binary (default: PATH)")
    parser.add_argument("--check", action="store_true", help="fail if the committed digest is out of date")
    args = parser.parse_args(argv)
    if not args.codex:
        parser.error("`codex` not found on PATH; pass --codex")
    with tempfile.TemporaryDirectory(prefix="concile-gen-protocol-") as tmp:
        version = _run_generator(args.codex, Path(tmp))
        text = build_digest(Path(tmp), version)
    if args.check:
        current = OUT.read_text(encoding="utf-8") if OUT.is_file() else ""
        if current != text:
            print(f"{OUT.relative_to(REPO)} is out of date for {version}; rerun scripts/gen_codex_protocol.py",
                  file=sys.stderr)
            return 1
        return 0
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(text, encoding="utf-8")
    print(f"wrote {OUT.relative_to(REPO)} ({len(text.encode('utf-8'))} bytes) from {version}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
