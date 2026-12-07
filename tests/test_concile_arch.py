"""G-arch gate (plan v1.1 §3, blocking from wave 3 / task 3B).

(a) Provider-name literals: every identifier-like `str` constant (no whitespace; docstrings excluded, f-string
    parts included) in `concile/` and `concile_server.py` that names a provider (`scripts/arch_report.py`
    tokens: codex, claude, pi, agy/antigravity, hermes, opencode, acp and the compound ids `agy_acp`,
    `hermes_acp`) lives in `concile/providers/` or in a file of `PROVIDER_LITERAL_ALLOWLIST`, at most as often
    as listed there. Prose (user/log text with whitespace) is out of scope: it encodes no provider decision and
    is covered by the i18n rules. `plugins/`, `tests/` and `scripts/` are not scanned.
(b) Function LOC budget: no function over `MAX_FUNCTION_LOC` may grow beyond `OVER_BUDGET_FUNCTIONS`, and
    every other function (new ones included) stays within `MAX_FUNCTION_LOC` (`scripts/arch_report.py`).

Both tables are ratchets: an entry whose count shrank must be lowered, a file that no longer needs one must
be removed. They may only shrink.
"""

from __future__ import annotations

import ast
import importlib.util
import re
import sys
from pathlib import Path
from typing import Dict, List, Tuple

REPO = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("concile_arch_gate_report", REPO / "scripts" / "arch_report.py")
arch_report = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = arch_report
_spec.loader.exec_module(arch_report)

MAX_FUNCTION_LOC = 150
_IDENTIFIER_LIKE = re.compile(r"\S+")

# file -> number of identifier-like provider literals it may still contain. MAY ONLY SHRINK.
PROVIDER_LITERAL_ALLOWLIST: Dict[str, int] = {
    # Adapters behind the native drivers (3D codex, 3E pi, 3F acp, 3G claude / hermes / agy). `codex_adapter.py` /
    # `codex_recovery.py` need none (3D: names live in `concile/providers/codex/`); `pi_adapter.py` takes its
    # names from `providers/pi/protocol.py` since 3E; the ACP adapter lives in `providers/acp/` since 3F.
    "concile/agy_adapter.py": 58,
    "concile/claude_adapter.py": 25,
    "concile/hermes_adapter.py": 35,
    # i18n catalog keys (`provider.<id>` labels, provider-specific notices and errors).
    "concile/i18n.py": 179,
    # Schema owner: default seats of new rooms, legacy seat inference, the `rooms` column default.
    "concile/db_schema.py": 26,
    # Antigravity lean-profile installer (agy CLI files and names).
    "concile/agy_profile.py": 8,
    # Outside 3B's files; each moves behind the registry with the task that owns the module:
    "concile/proc_utils.py": 28,  # CLI config scanners per credential family (`_CONFIG_SOURCES`)
    "concile/event_log_rooms.py": 7,  # seat migration defaults (hermes profile/provider, agy turbo)
    "concile/catalog_service.py": 1,  # hermes default-profile model merge
    "concile/redaction.py": 1,  # legacy hermes profile fallback
    "concile/log.py": 1,  # critical-error counter name `codex_reader`
    "concile/mcp_protocol.py": 1,  # MCP host metadata key `com.google.antigravity/ui` (a host, not a provider)
}

# "file::qualname" -> LOC of the functions already over MAX_FUNCTION_LOC. MAY ONLY SHRINK.
OVER_BUDGET_FUNCTIONS: Dict[str, int] = {
    "concile/agy_adapter.py::AgyAdapter._run_warm_slot_turn": 399,
    "concile/agy_adapter.py::_AgyBrainMonitor._poll_locked": 187,
    "concile/autopilot.py::evaluate_autopilot_round": 582,
    "concile/codex_adapter.py::CodexAdapter.run_turn": 215,
    "concile/codex_adapter.py::run_codex_exec_fallback": 183,
    "concile/event_log_rooms.py::EventLogRoomsMixin.ensure_room": 229,
    "concile/event_log_runs.py::EventLogRunsMixin.build_projection": 169,
    "concile/hermes_adapter.py::_parse_hermes_config": 164,
    "concile/http_transport.py::make_http_server": 271,
    "concile/ledger_leases.py::LedgerLeaseMixin._acquire_lease_key": 172,
    "concile/orchestrator_cancel.py::OrchestratorCancelMixin._attach_queued_seat_guidance": 156,
    "concile/orchestrator_goals.py::OrchestratorGoalMixin._handle_goal_control": 185,
    "concile/orchestrator_goals.py::OrchestratorGoalMixin._reconcile_goals": 208,
    "concile/orchestrator_interactions.py::OrchestratorInteractionMixin.resolve_interaction": 352,
    "concile/orchestrator_slash.py::OrchestratorSlashMixin._handle_concile_slash": 560,
    "concile/orchestrator_turns.py::OrchestratorTurnMixin.send_message": 3593,
    "concile/orchestrator_turns.py::OrchestratorTurnMixin.send_message.<locals>._execute": 2664,
    "concile/orchestrator_turns.py::OrchestratorTurnMixin.send_message.<locals>._execute.<locals>._run_seat": 1140,
    "concile/orchestrator_turns.py::OrchestratorTurnMixin.send_message.<locals>._execute.<locals>._submit_rolling_wave": 166,
    "concile/scheduler.py::ConcileScheduler._dispatch_claim": 230,
    "concile/server_dispatch.py::ServerDispatchMixin._execute_room_action": 430,
    "concile/slash_commands.py::parse_slash_command": 152,
    "concile/workflows.py::WorkflowEngine.confirm_handover": 182,
    "concile/workflows.py::WorkflowEngine.create_handover_interaction": 202,
    "concile/workflows.py::WorkflowEngine.run_verifier": 269,
    "concile/workflows.py::WorkflowEngine.step_workflow": 227,
    "concile/workspace_evidence.py::_capture_git_anchor": 176,
    "concile/worktree_manager.py::WorktreeManager.provision_worktree": 152,
    "concile_server.py::ConcileServer._tool_app_state": 191,
    "concile_server.py::main": 216,
}


# Pure planning modules of the turn engine (plan task 4C): per-function LOC budget (never above
# MAX_FUNCTION_LOC) and no I/O, locking, clock or randomness imports. MAY ONLY SHRINK (budgets) / GROW (modules).
PURE_MODULE_BUDGETS: Dict[str, int] = {
    "concile/turns/plan.py": 150,
}
_IMPURE_IMPORTS = frozenset({
    "os", "time", "threading", "sqlite3", "subprocess", "socket", "uuid", "random", "datetime", "select", "signal",
    "concurrent", "asyncio", "pathlib", "shutil", "tempfile", "io",
})
_IMPURE_CALLS = frozenset({"open", "print", "input", "exec", "eval", "__import__"})


def _provider_literals(path: Path) -> List[Tuple[int, str]]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    docstrings = arch_report._docstring_nodes(tree)
    hits: List[Tuple[int, str]] = []
    for node in ast.walk(tree):
        if (isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docstrings
                and _IDENTIFIER_LIKE.fullmatch(node.value) and arch_report.provider_tokens(node.value)):
            hits.append((node.lineno, node.value))
    return sorted(hits)


def _scanned_files() -> List[Path]:
    provider_dir = (REPO / arch_report.PROVIDER_DIR).resolve()
    return [p for p in arch_report.iter_python_files(arch_report.DEFAULT_PATHS, REPO)
            if p != provider_dir and provider_dir not in p.parents]


def test_provider_name_literals_only_in_providers_or_allowlist():
    counts: Dict[str, List[Tuple[int, str]]] = {}
    for path in _scanned_files():
        hits = _provider_literals(path)
        if hits:
            counts[arch_report._rel(path, REPO)] = hits
    offenders = {f: hits for f, hits in counts.items() if f not in PROVIDER_LITERAL_ALLOWLIST}
    assert not offenders, (
        "provider-name literals outside concile/providers/ (ask the registry: capabilities, labels, "
        f"access modes, adapter ids): {offenders}")
    for rel, allowed in PROVIDER_LITERAL_ALLOWLIST.items():
        actual = len(counts.get(rel, []))
        assert actual <= allowed, f"{rel}: {actual} provider literals > allowlist {allowed}: {counts.get(rel)}"
        assert actual == allowed, f"{rel}: {actual} < {allowed}; lower its allowlist entry (it may only shrink)"


def test_function_loc_budget():
    sizes: Dict[str, int] = {}
    for path in arch_report.iter_python_files(arch_report.DEFAULT_PATHS, REPO):
        for fn in arch_report.function_sizes(path, REPO):
            sizes[f"{fn['file']}::{fn['function']}"] = fn["loc"]
    over = {name: loc for name, loc in sizes.items() if loc > MAX_FUNCTION_LOC}
    new_over = {name: loc for name, loc in over.items() if name not in OVER_BUDGET_FUNCTIONS}
    assert not new_over, f"functions over {MAX_FUNCTION_LOC} LOC (split them): {new_over}"
    for name, budget in OVER_BUDGET_FUNCTIONS.items():
        assert name in sizes, f"{name} no longer exists; remove its budget entry (it may only shrink)"
        assert sizes[name] <= budget, f"{name} grew to {sizes[name]} LOC (budget {budget})"
        assert sizes[name] > MAX_FUNCTION_LOC, f"{name} is within {MAX_FUNCTION_LOC} LOC now; remove its entry"


def test_pure_turn_planning_modules():
    for rel, budget in PURE_MODULE_BUDGETS.items():
        assert budget <= MAX_FUNCTION_LOC, rel
        path = REPO / rel
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                roots = {alias.name.split(".", 1)[0] for alias in node.names}
            elif isinstance(node, ast.ImportFrom):
                roots = {(node.module or "").split(".", 1)[0]}
            else:
                roots = set()
            assert not roots & _IMPURE_IMPORTS, f"{rel}:{node.lineno} imports {roots & _IMPURE_IMPORTS} (must stay pure)"
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                assert node.func.id not in _IMPURE_CALLS, f"{rel}:{node.lineno} calls {node.func.id}()"
        for fn in arch_report.function_sizes(path, REPO):
            assert fn["loc"] <= budget, f"{rel}::{fn['function']} has {fn['loc']} LOC (budget {budget})"


def test_allowlists_name_existing_files():
    for rel in PROVIDER_LITERAL_ALLOWLIST:
        assert (REPO / rel).is_file(), rel
        assert not rel.startswith(arch_report.PROVIDER_DIR.as_posix()), rel
