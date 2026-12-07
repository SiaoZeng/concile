"""The slash-command registry is the single source of the catalog, the parser and the Concile handlers (plan 4F)."""

from __future__ import annotations

import ast
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from concile.providers import slash_modes
from concile.providers.drivers import default_capabilities
from concile.slash import registry
from concile.slash.spec import SlashCommandSpec, run_args
from concile.slash_commands import (
    LONG_HORIZON_SLASH,
    NATIVE_UI_ONLY_SLASH,
    build_capability_catalog,
    get_slash_commands,
    parse_slash_command,
    seat_execution_kind,
)

LOCALES = ("en", "de", "zh-TW")
SLASH_DIR = ROOT / "concile" / "slash"


def test_every_registered_command_is_in_provider_modes_and_the_catalog_in_one_order():
    names = [spec.name for spec in registry.COMMANDS]
    assert names == list(slash_modes.PROVIDER_MODES)
    assert len(set(names)) == len(names)
    assert set(slash_modes.NATIVE_REQUIRES) <= set(names)
    for loc in LOCALES:
        entries = get_slash_commands(loc)
        assert [e["name"] for e in entries] == names
        for spec, entry in zip(registry.COMMANDS, entries):
            help_text = spec.help[loc]
            assert (entry["usage"], entry["description"], entry["badges"]) == (
                help_text["usage"], help_text["description"], list(help_text["badges"]))
            assert (entry["family"], entry["execution_kind"], entry["insert"]) == (
                spec.family, spec.execution_kind, spec.insert)
            assert (entry["is_control"], entry["requires_single_seat"]) == (spec.is_control, spec.requires_single_seat)
            expected_modes = slash_modes.share_acp_modes(slash_modes.PROVIDER_MODES[spec.name])
            if spec.required_capability is None:
                assert entry["provider_modes"] == expected_modes
            else:
                assert set(entry["provider_modes"]) == set(expected_modes)


def test_room_catalog_lists_every_registered_command_with_its_seat_kind():
    seats = [{"handle": prov, "provider": prov, "enabled": True} for prov in slash_modes.ALL_PROVIDER_IDS]
    caps = {prov: default_capabilities(prov) for prov in slash_modes.ALL_PROVIDER_IDS}
    by_name = {e["name"]: e for e in build_capability_catalog(seat_configs=seats, instance_caps=caps)}
    for spec in registry.COMMANDS:
        entry = by_name[spec.name]
        for prov in slash_modes.ALL_PROVIDER_IDS:
            kind = spec.seat_kind(prov, caps[prov])
            assert kind == seat_execution_kind(spec.name, prov, caps[prov])
            seat = entry["seat_capabilities"][prov]
            if kind is None:
                assert seat["execution_kind"] == "unavailable"
            elif kind != "native_ui_only":
                assert seat["execution_kind"] == kind


def test_every_spec_is_complete_and_its_flags_feed_the_derived_sets():
    for spec in registry.COMMANDS:
        assert set(spec.help) == set(LOCALES), spec.name
        for loc in LOCALES:
            assert set(spec.help[loc]) == {"usage", "description", "badges"}, (spec.name, loc)
        assert spec.required_capability == slash_modes.NATIVE_REQUIRES.get(spec.name)
        if spec.handler is not None:
            assert spec.is_control, f"/{spec.name} is answered by Concile, so it never falls back to a template"
        if " " in spec.name:
            assert spec.parser is run_args, f"sub-entry {spec.name!r} is parsed by its command word"
        for alias in spec.aliases:
            assert registry.get(alias) is spec
    assert NATIVE_UI_ONLY_SLASH == {s.name for s in registry.COMMANDS if s.execution_kind == "native_ui_only"}
    assert LONG_HORIZON_SLASH == {s.name for s in registry.COMMANDS if s.long_horizon}


def test_parsed_commands_resolve_to_their_catalog_entry_and_handler():
    cases = {
        "/plan on": ("plan on", True), "/plan": ("plan", False), "/goal pause": ("goal pause", False),
        "/goal ship it": ("goal", False), "/schedule once 5m x": ("schedule", True), "/worktree": ("worktree", True),
        "/review branch main": ("review", False), "/teamwork x": ("teamwork", False), "/my-skill": ("my-skill", False),
    }
    for prompt, (key, has_handler) in cases.items():
        parsed = parse_slash_command(prompt)
        assert registry.catalog_key(parsed) == key
        spec = registry.get(key)
        assert (spec is not None and spec.handler is not None) == has_handler, prompt


def test_handlers_live_in_domain_modules_within_the_function_budget():
    """Each handler module stays small; no handler function exceeds 150 LOC (G-arch MAX_FUNCTION_LOC)."""
    for path in sorted(SLASH_DIR.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                assert node.end_lineno - node.lineno + 1 <= 150, f"{path.name}::{node.name}"
    modules = {spec.handler.__module__ for spec in registry.COMMANDS if spec.handler is not None}
    assert modules == {"concile.slash.session", "concile.slash.schedule", "concile.slash.worktree",
                       "concile.slash.settings", "concile.slash.info"}
    assert all(isinstance(spec, SlashCommandSpec) for spec in registry.COMMANDS)
