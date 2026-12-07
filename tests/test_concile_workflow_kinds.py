"""Consistency of the declarative workflow-kind registry (`concile.workflow.kinds`, plan task 5B).

* every slash workflow spec (`family == "workflow"`) has exactly one `WorkflowKind`, and every kind is a built-in
  slash command whose `mandate` is the kind's preamble (single source: no preamble literal left in the slash layer);
* every kind has its i18n preamble in all supported locales;
* the declared steps and policies are well-formed and are what a new workflow is built from.
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from concile.event_log import EventLog
from concile.execution_ledger import ExecutionLedger
from concile.i18n import _MESSAGES, SUPPORTED_LOCALES
from concile.slash import registry
from concile.workflow import kinds
from concile.workflow.engine import WorkflowEngine


def test_every_slash_workflow_spec_has_exactly_one_kind():
    workflow_specs = [s for s in registry.COMMANDS if s.family == "workflow"]
    assert workflow_specs, "no slash workflow specs registered"
    for spec in workflow_specs:
        matches = [k for k in kinds.KINDS if k.name == spec.name]
        assert len(matches) == 1, f"/{spec.name}: {len(matches)} workflow kinds"


def test_every_kind_is_a_slash_command_whose_mandate_is_the_kind_preamble():
    for kind in kinds.KINDS:
        spec = registry.get(kind.name)
        assert spec is not None, f"workflow kind {kind.name!r} has no slash command"
        assert spec.mandate == kind.mandate == kind.preamble("en")


def test_every_kind_has_an_i18n_preamble_in_all_locales():
    for kind in kinds.KINDS:
        texts = {}
        for locale in SUPPORTED_LOCALES:
            text = _MESSAGES[locale].get(kind.preamble_key, "")
            assert text.strip(), f"{kind.preamble_key} missing in locale {locale}"
            assert f"`/{kind.name}`" in text, f"{kind.preamble_key} ({locale}) does not name its command"
            assert kind.preamble(locale) == text
            texts[locale] = text
        assert len(set(texts.values())) == len(SUPPORTED_LOCALES), f"{kind.preamble_key} is not translated"


def test_no_preamble_literal_outside_the_registry():
    """Single source: the slash layer holds no copy of a kind's preamble text."""
    files = [REPO / "concile" / "slash_commands.py", *sorted((REPO / "concile" / "slash").glob("*.py"))]
    preambles = {kind.mandate for kind in kinds.KINDS}
    for path in files:
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                for kind in kinds.KINDS:
                    marker = f"MODE (`/{kind.name}`)"
                    assert marker not in node.value, f"{path.name}:{node.lineno} copies the {kind.name!r} preamble"
                assert node.value not in preambles


def test_registry_shape_and_lookup():
    assert kinds.WORKFLOW_KINDS == tuple(k.name for k in kinds.KINDS)
    assert len(set(kinds.WORKFLOW_KINDS)) == len(kinds.WORKFLOW_KINDS)
    for kind in kinds.KINDS:
        assert kind.steps, kind.name
        assert len({s.name for s in kind.steps}) == len(kind.steps), kind.name
        assert all(s.role == "builder" and s.title for s in kind.steps), kind.name
        assert kind.verifier.default_budget and kind.verifier.remediation_title
        assert kind.handover.ttl_seconds > 0
        assert kinds.get(f"  {kind.name.upper()} ") is kind
    with pytest.raises(ValueError, match="Unsupported workflow kind: 'nope'"):
        kinds.get("nope")


def test_new_workflow_is_built_from_the_kind_declaration(tmp_path):
    log = EventLog(db_path=tmp_path / "concile.db")
    try:
        engine = WorkflowEngine(log, ExecutionLedger(log))
        room = log.ensure_room(title="Kinds", workspace_path=str(tmp_path))
        for kind in kinds.KINDS:
            wf = engine.start_workflow(room["room_id"], kind.name, "objective", builder_seat="codex",
                                       worker_seats=("codex", "claude"))
            assert [(s["name"], s["title"], s["role"]) for s in wf["steps"]] == [
                (s.name, s.title, s.role) for s in kind.steps]
            assert [s["seat"] for s in wf["steps"]] == ["codex", "claude", "codex"][:len(kind.steps)]
            assert wf["verifier_budget"]["max_seconds"] == kind.verifier.default_budget["max_seconds"]
            remediated = engine.add_remediation_step(wf["workflow_id"])
            assert remediated["steps"][-1]["title"] == kind.verifier.remediation_title
    finally:
        log.close()
