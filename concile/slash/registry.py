"""The registry of built-in slash commands: every `SlashCommandSpec`, in catalog order.

The catalog order is the order of `providers.slash_modes.PROVIDER_MODES` (the dict order is part of the catalog
payload); a command without provider modes, or provider modes without a command, fails at import. Lookups go by
catalog key (`catalog_key`: `/plan on` -> `plan on`, `/goal pause` -> `goal pause`) or by top-level command word
(`command_parser`), and `dispatch` runs the Concile handler of a parsed command.
"""

from __future__ import annotations

from typing import Any, Dict, Optional, Tuple

from concile.providers import slash_modes
from concile.slash import goal, info, native_ui, schedule, session, settings, turn, workflow, worktree
from concile.slash.spec import Parser, SlashCommandSpec, SlashContext, run_args


def _declared() -> Dict[str, SlashCommandSpec]:
    """Every spec of the domain modules (their `SPECS`), keyed by name (a duplicate name is a programming error)."""
    found: Dict[str, SlashCommandSpec] = {}
    for module in (goal, session, turn, schedule, worktree, settings, info, workflow, native_ui):
        for spec in module.SPECS:
            if spec.name in found:
                raise RuntimeError(f"slash command {spec.name!r} is declared twice")
            found[spec.name] = spec
    return found


def _ordered(declared: Dict[str, SlashCommandSpec]) -> Tuple[SlashCommandSpec, ...]:
    missing_modes = sorted(set(declared) - set(slash_modes.PROVIDER_MODES))
    missing_specs = sorted(set(slash_modes.PROVIDER_MODES) - set(declared))
    if missing_modes or missing_specs:
        raise RuntimeError(f"slash registry and PROVIDER_MODES disagree: commands without provider modes "
                           f"{missing_modes}, provider modes without a command {missing_specs}")
    return tuple(declared[name] for name in slash_modes.PROVIDER_MODES)


COMMANDS: Tuple[SlashCommandSpec, ...] = _ordered(_declared())
_BY_KEY: Dict[str, SlashCommandSpec] = {}
for _spec in COMMANDS:
    for _key in (_spec.name, *_spec.aliases):
        if _key in _BY_KEY:
            raise RuntimeError(f"slash key {_key!r} names two commands")
        _BY_KEY[_key] = _spec


def get(key: str) -> Optional[SlashCommandSpec]:
    """The spec of a catalog key or alias, None for a dynamic or unknown command."""
    return _BY_KEY.get(key)


def is_builtin(name: str) -> bool:
    return name in _BY_KEY


def command_parser(word: str) -> Parser:
    """The argument parser of the top-level command `/word` (the default text parser for dynamic commands)."""
    spec = _BY_KEY.get(word)
    return spec.parser if spec is not None else run_args


def catalog_key(parsed: Any) -> str:
    """The catalog entry a parsed command resolves to: `/plan on|off` and the `/goal` controls are sub-entries."""
    if parsed.name == "plan" and parsed.action in ("plan_on", "plan_off"):
        return "plan " + parsed.subcommand
    if parsed.name == "goal" and parsed.action not in ("start", "invalid"):
        return "goal " + parsed.action
    return parsed.name


def names_where(**flags: Any) -> frozenset:
    """Names of the commands whose spec attributes equal `flags` (e.g. `execution_kind="native_ui_only"`)."""
    return frozenset(s.name for s in COMMANDS if all(getattr(s, k) == v for k, v in flags.items()))


def dispatch(ctx: SlashContext) -> Optional[Dict[str, Any]]:
    """Answer a validated command with its Concile handler; None when it runs as a provider turn."""
    spec = _BY_KEY.get(catalog_key(ctx.parsed))
    if spec is None or spec.handler is None:
        return None
    return spec.handler(ctx)
