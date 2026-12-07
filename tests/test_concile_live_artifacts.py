"""Non-live guard for the opt-in live artifacts (`scripts/live_*.py`, live-marked tests).

Live probes never run in CI, so an internal refactor can break them silently (1.3.0: `client._proc` after the
Codex client moved its process into `JsonRpcConnection`, a script importing a deleted module, a live test calling
`_build_acp_client` with its pre-3J signature). Without any real CLI call this checks that every live script
imports, and that the Concile objects the live code builds have the attributes it reads and accept the arguments
it passes (a small static resolver: variables bound to a Concile class instance, method return annotations and
properties; anything it cannot type is skipped, never guessed).
"""

from __future__ import annotations

import ast
import importlib
import inspect
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

import pytest

REPO = Path(__file__).resolve().parents[1]
LIVE_SCRIPTS = sorted((REPO / "scripts").glob("live_*.py"))
_SIMPLE_ANNOTATION = re.compile(r"(?:Optional\[)?[\"']?(\w+)[\"']?\]?")
_FUNCS = (ast.FunctionDef, ast.AsyncFunctionDef)


def _concile_names(tree: ast.AST) -> Dict[str, Any]:
    """Names the module (or any function in it) imports from `concile`."""
    names: Dict[str, Any] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.level == 0 and (node.module or "").split(".")[0] == "concile":
            module = importlib.import_module(node.module)
            for alias in node.names:
                names[alias.asname or alias.name] = getattr(module, alias.name)
    return names


def _concile_class(obj: Any) -> Optional[type]:
    return obj if isinstance(obj, type) and obj.__module__.split(".")[0] == "concile" else None


def _returned_class(fn: Any) -> Optional[type]:
    """The Concile class a function or property getter is annotated to return (`X` or `Optional[X]`)."""
    annotation = inspect.signature(fn).return_annotation
    if isinstance(annotation, str):
        match = _SIMPLE_ANNOTATION.fullmatch(annotation.strip())
        annotation = fn.__globals__.get(match.group(1)) if match else None
    return _concile_class(annotation)


def _has_attribute(cls: type, attr: str) -> bool:
    if hasattr(cls, attr) or attr in getattr(cls, "__dataclass_fields__", {}):
        return True
    assigned = re.compile(rf"\bself\.{re.escape(attr)}\s*(?::[^=\n]+)?=(?!=)")
    return any(assigned.search(inspect.getsource(klass)) for klass in cls.__mro__ if _concile_class(klass))


class _Resolver:
    def __init__(self, names: Dict[str, Any]) -> None:
        self.names = names
        self.env: Dict[str, type] = {}

    def type_of(self, node: ast.AST) -> Optional[type]:
        if isinstance(node, ast.Name):
            return self.env.get(node.id)
        if isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name):
                return _concile_class(self.names.get(node.func.id))
            member = self._member(node.func)
            return _returned_class(member) if inspect.isfunction(member) else None
        member = self._member(node)
        return _returned_class(member.fget) if isinstance(member, property) and member.fget else None

    def _member(self, node: ast.AST) -> Any:
        if not isinstance(node, ast.Attribute):
            return None
        owner = self.type_of(node.value)
        return inspect.getattr_static(owner, node.attr, None) if owner is not None else None

    def bind(self, scope: ast.AST) -> None:
        """Type the scope's simple assignments (`x = Cls(...)`, `y = x.method(...)`) until nothing changes."""
        assigns = [n for n in ast.walk(scope) if isinstance(n, ast.Assign) and len(n.targets) == 1
                   and isinstance(n.targets[0], ast.Name)]
        for _ in range(len(assigns) + 1):
            typed = {n.targets[0].id: t for n in assigns for t in [self.type_of(n.value)] if t is not None}
            if typed.items() <= self.env.items():
                return
            self.env.update(typed)

    def problems(self, scope: ast.AST, label: str) -> Iterator[str]:
        for node in ast.walk(scope):
            if isinstance(node, ast.Attribute):
                owner = self.type_of(node.value)
                if owner is not None and not _has_attribute(owner, node.attr):
                    yield f"{label}:{node.lineno}: {owner.__name__} has no attribute `{node.attr}`"
            elif isinstance(node, ast.Call):
                target = self._member(node.func) if isinstance(node.func, ast.Attribute) else (
                    self.names.get(node.func.id) if isinstance(node.func, ast.Name) else None)
                problem = self._call_problem(node, target)
                if problem:
                    yield f"{label}:{node.lineno}: {problem}"

    @staticmethod
    def _call_problem(node: ast.Call, target: Any) -> str:
        bound = inspect.isfunction(target) and isinstance(node.func, ast.Attribute)
        if not (inspect.isfunction(target) or _concile_class(target)):
            return ""
        if any(isinstance(a, ast.Starred) for a in node.args) or any(k.arg is None for k in node.keywords):
            return ""
        args = ([object()] if bound else []) + [object()] * len(node.args)
        try:
            inspect.signature(target).bind(*args, **{k.arg: object() for k in node.keywords})
        except TypeError as exc:
            return f"`{getattr(target, '__qualname__', target)}` does not accept this call: {exc}"
        return ""


def static_problems(source: str, label: str, *, only: Optional[List[str]] = None) -> List[str]:
    """Unresolvable attributes and mismatched calls on Concile objects in `source` (`only`: these functions)."""
    tree = ast.parse(source)
    names = _concile_names(tree)
    scopes: List[ast.AST] = [tree] if only is None else [
        n for n in ast.walk(tree) if isinstance(n, _FUNCS) and n.name in only]
    found: List[str] = []
    for scope in scopes:
        resolver = _Resolver(names)
        resolver.bind(scope)
        found.extend(resolver.problems(scope, label))
    return found


def _is_live(func: ast.AST, listed: set) -> bool:
    marked = any(isinstance(d, ast.Attribute) and d.attr == "live" for d in getattr(func, "decorator_list", ()))
    return marked or getattr(func, "name", "") in listed


def _conftest_live_names() -> set:
    tree = ast.parse((REPO / "tests" / "conftest.py").read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(getattr(t, "id", "") == "_LIVE_TEST_NAMES" for t in node.targets):
            return set(ast.literal_eval(node.value))
    raise AssertionError("tests/conftest.py defines no _LIVE_TEST_NAMES")


def _live_tests() -> List[Tuple[Path, List[str]]]:
    listed = _conftest_live_names()
    out = []
    for path in sorted((REPO / "tests").glob("test_*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        names = [n.name for n in tree.body if isinstance(n, _FUNCS) and _is_live(n, listed)]
        if names:
            out.append((path, names))
    return out


def test_every_live_script_imports():
    assert LIVE_SCRIPTS, "no scripts/live_*.py found"
    probe = (
        "import json, runpy, sys\n"
        f"sys.path[:0] = [{str(REPO / 'scripts')!r}, {str(REPO)!r}]\n"
        "failed = {}\n"
        "for path in sys.argv[1:]:\n"
        "    try:\n"
        "        runpy.run_path(path, run_name='concile_live_import_check')\n"
        "    except Exception as exc:  # noqa: BLE001 - reported to the test as the failure\n"
        "        failed[path] = f'{type(exc).__name__}: {exc}'\n"
        "print(json.dumps(failed))\n"
    )
    proc = subprocess.run([sys.executable, "-c", probe, *map(str, LIVE_SCRIPTS)], capture_output=True, text=True,
                          timeout=120, cwd=str(REPO))
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout.strip().splitlines()[-1]) == {}


@pytest.mark.parametrize("script", LIVE_SCRIPTS, ids=lambda p: p.name)
def test_live_scripts_use_existing_concile_attributes_and_signatures(script):
    assert static_problems(script.read_text(encoding="utf-8"), script.name) == []


def test_live_tests_exist_and_use_existing_concile_attributes_and_signatures():
    live = _live_tests()
    found = {name for _path, names in live for name in names}
    assert _conftest_live_names() <= found, "tests/conftest.py lists live tests that no longer exist"
    assert len(found) >= 4
    for path, names in live:
        assert static_problems(path.read_text(encoding="utf-8"), path.name, only=names) == []


def test_the_guard_reports_the_rot_it_exists_for():
    """The two breakages live verification 6.1 found, as they were written."""
    stale_codex = (
        "from concile.codex_adapter import CodexAppServerClient\n"
        "def run_probe():\n"
        "    client = CodexAppServerClient('codex')\n"
        "    process = client._proc\n"
        "    return client._live_connection().process, process\n"
    )
    assert static_problems(stale_codex, "stale.py") == [
        "stale.py:4: CodexAppServerClient has no attribute `_proc`"]
    stale_agy = (
        "from concile.agy_adapter import AgyAdapter\n"
        "def test_live(tmp_path):\n"
        "    adapter = AgyAdapter(data_dir=tmp_path, prefer_acp=True)\n"
        "    client = adapter._build_acp_client('agy', 'lean', isolated_app_data=True)\n"
        "    client.connect(access_mode='read-only', cwd='.', timeout=20.0)\n"
        "    return client._proc.pid, client._no_such_attribute\n"
    )
    problems = static_problems(stale_agy, "stale.py", only=["test_live"])
    assert len(problems) == 2 and problems[0].startswith("stale.py:4: `AgyAdapter._build_acp_client` does not")
    assert problems[1] == "stale.py:6: AcpClient has no attribute `_no_such_attribute`"
