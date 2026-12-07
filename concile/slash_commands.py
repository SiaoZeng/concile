"""Slash-command parser, catalog, pre-dispatch validation and prompt adaptation over the command registry.

Every built-in command is a `SlashCommandSpec` of the registry `concile.slash.registry` (plan task 4F), the
single source of the parser, the orchestrator's pre-dispatch validation, the Concile handlers and the UI
command palette (Spec v2 P1-C2, P1-C3, P0-A1, D2, D4):
- Four explicit execution kinds: `native`, `concile`, `prompt_template`, `native_ui_only`.
- Control commands (`is_control=True`) NEVER fall back to `prompt_template`.
- Dynamic discovery from workspace skills (`.agents/skills`, `.claude/skills`, `.codex/skills`,
  `~/.hermes/skills`), Codex `skills/list`, `agy agents`, and ACP `available_commands_update`,
  with deterministic collision disambiguation so built-in control commands cannot be shadowed.
- Trilingual metadata (`en`, `zh-TW`, `de`).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from concile.i18n import DEFAULT_LOCALE, normalize_locale
from concile.log import get_logger
from concile.providers import slash_modes
from concile.providers.compat import bundled_min_versions
from concile.providers.drivers import default_capabilities
from concile.providers.base import Capabilities
from concile.slash import registry
from concile.slash.skills import discover_workspace_skills
from concile.slash.spec import MENTION_TOKEN_RE, SlashCommandSpec

logger = get_logger(__name__)

# Leading optional `@mentions` followed by `/command [rest]`
_SLASH_RE = re.compile(
    r"^(?P<mentions>(?:@[A-Za-z0-9\u4e00-\u9fff][A-Za-z0-9\u4e00-\u9fff._-]{0,63}\s+)*)/(?P<cmd>[a-z][a-z0-9_:-]{0,63})(?:\s+(?P<arg>[\s\S]*))?$",
    re.IGNORECASE,
)

VALID_EXECUTION_KINDS = frozenset({"native", "concile", "prompt_template", "native_ui_only"})

# Commands agy expands itself when slash expansion is enabled (stream-json and `agy acp`; `/browser`: agy 1.5.25
# answers it with its browser subagent, live verification 6.1). `/compact` is gated further (`NATIVE_REQUIRES`).
AGY_NATIVE_SLASH = frozenset({
    "goal",
    "plan",
    "grill-me",
    "compact",
    "boost",
    "teamwork",
    "swarm",
    "learn",
    "browser",
})

# CLI-internal AGY commands that run as single `--print` probes (P1-C4 / S3).
AGY_CLI_INTERNAL_SLASH = frozenset({"model", "usage"})

# Native desktop/TUI menu commands that MUST NEVER execute headless (Spec v2 §1.2, P1-C3).
NATIVE_UI_ONLY_SLASH = registry.names_where(execution_kind="native_ui_only")

# Standalone slash tokens that `agy --print` expands anywhere in its scanned input (ignoring file paths like `/a/b/plan.md`).
_AGY_EMBEDDED_SLASH_RE = re.compile(
    r"(?:^|[\s\[(\"':`])/(goal|plan|grill-me|compact|boost|teamwork|swarm|learn|schedule|browser)\b(?![./_-])",
    re.IGNORECASE | re.MULTILINE,
)


def find_embedded_agy_slash(text: str) -> Optional[str]:
    """Return the first standalone AGY slash command token embedded inside `text`, or None for plain text/paths."""
    if not text:
        return None
    m = _AGY_EMBEDDED_SLASH_RE.search(text)
    return f"/{m.group(1).lower()}" if m else None


# Extended timeouts for autonomous long-horizon slash commands.
LONG_HORIZON_SLASH = registry.names_where(long_horizon=True)

# ---------------------------------------------------------------------------
# Catalog of the registry's commands (P1-C2 / P1-C3)
# ---------------------------------------------------------------------------

_EXEC_KIND_BADGE_LABELS: Dict[str, Dict[str, str]] = {
    "en": {
        "native": "Native",
        "concile": "Concile",
        "prompt_template": "Prompt Template",
        "native_ui_only": "Native UI Only",
    },
    "zh-TW": {
        "native": "原生",
        "concile": "Concile",
        "prompt_template": "提示模板",
        "native_ui_only": "僅限原生介面",
    },
    "de": {
        "native": "Nativ",
        "concile": "Concile",
        "prompt_template": "Prompt-Vorlage",
        "native_ui_only": "Nur native UI",
    },
}

# Minimum supported CLI versions, single-sourced in `concile/providers/compat.json` (plan A.5).
_PROVIDER_MIN_VERSIONS: Dict[str, str] = bundled_min_versions()
_GATED_SPEC_INDEXES: Tuple[int, ...] = tuple(
    i for i, spec in enumerate(registry.COMMANDS) if spec.required_capability is not None)


def seat_execution_kind(name: str, provider: str, caps: Optional[Capabilities]) -> Optional[str]:
    """How the built-in command `name` runs on a seat of `provider` whose instance has `caps` (None: unsupported).

    The one per-seat decision (catalog `seat_capabilities`, dispatch, compaction accounting): the provider's mode
    (`slash_modes.PROVIDER_MODES`) resolved against the bound instance's verified capabilities
    (`SlashCommandSpec.seat_kind`).
    """
    spec = registry.get(name)
    return spec.seat_kind(provider, caps) if spec is not None else slash_modes.resolve_mode(name, None, caps)


def expands_natively(name: str, provider: str, caps: Optional[Capabilities]) -> bool:
    """Whether the seat's CLI expands `/name` itself (sent as the bare command, Antigravity's `AGY_NATIVE_SLASH`)."""
    return (caps is not None and caps.native_slash_expansion and name in AGY_NATIVE_SLASH
            and seat_execution_kind(name, provider, caps) == "native")


def _spec_to_localized_entry(spec: SlashCommandSpec, locale: str, *, worktrees_enabled: bool = True) -> Dict[str, Any]:
    loc_table = spec.help.get(locale) or spec.help[DEFAULT_LOCALE]
    available = not spec.requires_worktrees or worktrees_enabled
    return {
        "name": spec.name,
        "family": spec.family,
        "origin": spec.origin,
        "execution_kind": spec.execution_kind,
        "execution_kind_label": _EXEC_KIND_BADGE_LABELS.get(locale, _EXEC_KIND_BADGE_LABELS["en"]).get(
            spec.execution_kind, spec.execution_kind),
        "is_control": spec.is_control,
        "requires_single_seat": spec.requires_single_seat,
        "required_access": spec.required_access,
        "provider_modes": dict(spec.provider_modes),
        "min_versions": dict(_PROVIDER_MIN_VERSIONS),
        "usage": loc_table["usage"],
        "description": loc_table["description"],
        "badges": list(loc_table["badges"]),
        "insert": spec.insert,
        "available": available,
        **({} if available else {"unavailable_reason": "Worktree isolation is currently disabled."}),
        **({"native_ui_hint": spec.native_ui_hint} if spec.native_ui_hint else {}),
    }


def get_slash_commands(locale: Optional[str] = None, *, worktrees_enabled: bool = True) -> List[Dict[str, Any]]:
    """The built-in catalog entries of the registry, in catalog order, localized to `locale`."""
    loc = normalize_locale(locale) or DEFAULT_LOCALE
    entries = [_spec_to_localized_entry(spec, loc, worktrees_enabled=worktrees_enabled) for spec in registry.COMMANDS]
    # A capability-gated native mode shows what each provider's default instance runs (`seat_capabilities`
    # resolves the room's seat instances).
    for idx in _GATED_SPEC_INDEXES:
        entries[idx]["provider_modes"] = slash_modes.resolve_modes(
            entries[idx]["name"], entries[idx]["provider_modes"], default_capabilities)
    return entries


def _annotate_seat_matrix(
    entries: List[Dict[str, Any]],
    seat_configs: Sequence[Dict[str, Any]],
    effective_policies: Mapping[str, Dict[str, Any]],
    instance_caps: Optional[Mapping[str, Optional[Capabilities]]],
) -> None:
    """Per-seat capability matrix (`seat_capabilities`) of every catalog entry (see `build_capability_catalog`)."""
    seats = [(str(cfg.get("handle") or ""), str(cfg.get("provider") or "")) for cfg in seat_configs]
    # Only a capability-gated built-in mode differs per seat from the provider's default-instance mode.
    gated_modes: Dict[str, Dict[str, Optional[str]]] = {}
    for name in (slash_modes.NATIVE_REQUIRES if instance_caps is not None else ()):
        gated_modes[name] = {
            h: seat_execution_kind(name, prov, instance_caps[h] if h in instance_caps else default_capabilities(prov))
            for h, prov in seats}
    for entry in entries:
        p_modes = entry.get("provider_modes") or {}
        seat_modes = gated_modes.get(entry["name"])  # a built-in name is never a dynamic entry's (renamed on collision)
        sessions = entry.get("seat_sessions")
        available = entry.get("available", True)
        seat_caps: Dict[str, Dict[str, Any]] = {}
        any_ok = False
        for h, prov in seats:
            mode = seat_modes[h] if seat_modes is not None else p_modes.get(prov)
            pol = effective_policies.get(h) or {}
            if not mode or (sessions and h not in sessions):
                seat_caps[h] = {
                    "execution_kind": "unavailable",
                    "available": False,
                    "reason": f"Not supported on {prov}",
                }
            elif mode == "native_ui_only":
                seat_caps[h] = {
                    "execution_kind": "native_ui_only",
                    "available": False,
                    "reason": entry.get("native_ui_hint") or "Native UI only",
                }
            elif pol.get("blocked") and not entry.get("is_control"):
                seat_caps[h] = {
                    "execution_kind": mode,
                    "available": False,
                    "reason": str(pol.get("reason") or "Access mode blocked"),
                }
            else:
                seat_caps[h] = {
                    "execution_kind": mode,
                    "available": bool(available),
                    "min_version": _PROVIDER_MIN_VERSIONS.get(prov, ""),
                }
                if available:
                    any_ok = True
        entry["seat_capabilities"] = seat_caps
        if entry["execution_kind"] == "native_ui_only":
            entry["available"] = False
        elif not any_ok and any(c.get("enabled") for c in seat_configs):
            entry["mixed_or_unavailable"] = True


def build_capability_catalog(
    *,
    locale: Optional[str] = None,
    seat_configs: Optional[Sequence[Dict[str, Any]]] = None,
    effective_policies: Optional[Dict[str, Dict[str, Any]]] = None,
    workspace_path: str = "",
    dynamic_commands: Optional[Sequence[Dict[str, Any]]] = None,
    codex_skills: Optional[Sequence[Dict[str, Any]]] = None,
    agy_agents: Optional[Sequence[Dict[str, Any]]] = None,
    include_home_hermes: bool = True,
    worktrees_enabled: bool = True,
    instance_caps: Optional[Mapping[str, Optional[Capabilities]]] = None,
) -> List[Dict[str, Any]]:
    """Build the merged, collision-safe, seat-aware declarative command palette (P1-C2).

    `instance_caps` (handle -> capabilities of the seat's bound instance, None when unavailable) resolves the
    built-in commands' per-seat execution kind (`seat_execution_kind`); a seat missing from it is resolved
    against its provider's default instance.
    """
    loc = normalize_locale(locale) or DEFAULT_LOCALE
    entries = get_slash_commands(loc, worktrees_enabled=worktrees_enabled)
    by_name: Dict[str, Dict[str, Any]] = {e["name"]: e for e in entries}

    # Merge dynamic discoveries (workspace skills, Codex skills/list, AGY agents, ACP available_commands_update)
    dynamic_sources: List[Dict[str, Any]] = []
    if workspace_path:
        dynamic_sources.extend(discover_workspace_skills(workspace_path, include_home_hermes=include_home_hermes))
    for sk in (codex_skills or []):
        if isinstance(sk, dict) and sk.get("name"):
            dynamic_sources.append(
                {
                    "name": str(sk["name"]).strip().lower().lstrip("/"),
                    "description": str(sk.get("description") or "Codex skill"),
                    "origin": slash_modes.NATIVE_SKILL_SOURCE[0],
                    "execution_kind": "native" if sk.get("path") else "prompt_template",
                    "path": str(sk.get("path") or ""),
                    "provider": slash_modes.NATIVE_SKILL_SOURCE[1],
                }
            )
    for ag in (agy_agents or []):
        if isinstance(ag, dict) and ag.get("name"):
            dynamic_sources.append(
                {
                    "name": f"agent:{str(ag['name']).strip().lower()}",
                    "description": str(ag.get("description") or "Antigravity agent"),
                    "origin": slash_modes.NATIVE_AGENT_SOURCE[0],
                    "execution_kind": "native",
                    "provider": slash_modes.NATIVE_AGENT_SOURCE[1],
                    "agent": str(ag["name"]),
                }
            )
    for dc in (dynamic_commands or []):
        if isinstance(dc, dict) and dc.get("name"):
            dynamic_sources.append(
                {
                    "name": str(dc["name"]).strip().lower().lstrip("/"),
                    "description": str(dc.get("description") or "ACP dynamic command"),
                    "origin": str(dc.get("origin") or slash_modes.SESSION_COMMAND_SOURCE[0]),
                    "execution_kind": str(dc.get("execution_kind") or "native"),
                    "provider": str(dc.get("provider") or slash_modes.SESSION_COMMAND_SOURCE[1]),
                    "seat_sessions": dict(dc.get("seat_sessions") or {}),
                    "wire_name": str(dc["name"]).strip().lstrip("/"),
                }
            )

    kind_labels = _EXEC_KIND_BADGE_LABELS.get(loc, _EXEC_KIND_BADGE_LABELS["en"])
    for dyn in dynamic_sources:
        raw_name = re.sub(r"[^a-z0-9_:-]+", "-", str(dyn.get("name") or "").strip().lower()).strip("-")
        if not raw_name:
            continue
        origin = str(dyn.get("origin") or "dynamic")
        exec_kind = str(dyn.get("execution_kind") or "prompt_template")
        if exec_kind not in VALID_EXECUTION_KINDS:
            exec_kind = "prompt_template"
        collision = False
        shadowed = ""
        final_name = raw_name
        if raw_name in by_name:
            # Built-in commands (especially control commands!) are NEVER shadowed — disambiguate cleanly!
            collision = True
            shadowed = raw_name
            prefix = origin.split("_", 1)[0]
            final_name = f"{prefix}:{raw_name}"
            idx = 2
            while final_name in by_name:
                final_name = f"{prefix}:{raw_name}-{idx}"
                idx += 1
        prov_hint = str(dyn.get("provider") or "")
        p_modes = {prov_hint: exec_kind} if prov_hint else slash_modes.all_provider_modes(exec_kind)
        entry: Dict[str, Any] = {
            "name": final_name,
            "wire_name": dyn.get("wire_name") or raw_name,
            **({"seat_sessions": dyn["seat_sessions"]} if dyn.get("seat_sessions") else {}),
            **({"agent": dyn["agent"]} if dyn.get("agent") else {}),
            "family": "skill",
            "origin": origin,
            "execution_kind": exec_kind,
            "execution_kind_label": kind_labels.get(exec_kind, exec_kind),
            "is_control": False,
            "requires_single_seat": False,
            "required_access": "any",
            "provider_modes": p_modes,
            "min_versions": dict(_PROVIDER_MIN_VERSIONS),
            "usage": f"/{final_name} [args]",
            "description": str(dyn.get("description") or ""),
            "badges": [origin, kind_labels.get(exec_kind, exec_kind)],
            "insert": f"/{final_name} ",
            "available": True,
            "collision": collision,
            **({"shadowed_builtin": shadowed} if shadowed else {}),
            **({"path": dyn["path"]} if dyn.get("path") else {}),
        }
        entries.append(entry)
        by_name[final_name] = entry

    if seat_configs:
        _annotate_seat_matrix(entries, seat_configs, effective_policies or {}, instance_caps)
    return entries

@dataclass(frozen=True)
class ParsedSlashCommand:
    name: str
    arg: str
    subcommand: str
    raw_prompt: str
    action: str = "run"
    escaped: bool = False
    budget: Dict[str, Any] = field(default_factory=dict)
    error: str = ""
    leading_mentions: Tuple[str, ...] = ()
    params: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        out: Dict[str, Any] = {
            "name": self.name,
            "action": self.action,
            "arg": self.arg,
            "subcommand": self.subcommand,
        }
        if self.escaped:
            out["escaped"] = True
        if self.budget:
            out["budget"] = dict(self.budget)
        if self.params:
            out["params"] = dict(self.params)
        if self.error:
            out["error"] = self.error
        return out


def parse_slash_command(prompt: str) -> Optional[ParsedSlashCommand]:
    """Parse a leading `/command` (optionally preceded by `@mentions`) with the command's registered parser."""
    text = (prompt or "").strip()
    if not text:
        return None
    m = _SLASH_RE.match(text)
    if not m:
        return None
    leading_mentions = tuple(tok.lower() for tok in MENTION_TOKEN_RE.findall(m.group("mentions") or ""))
    name = m.group("cmd").lower()
    args = registry.command_parser(name)(name, (m.group("arg") or "").strip())
    return ParsedSlashCommand(
        name=name,
        arg=args.arg,
        subcommand=args.subcommand,
        raw_prompt=text,
        action=args.action,
        escaped=args.escaped,
        budget=args.budget,
        error=args.error,
        leading_mentions=leading_mentions,
        params=args.params,
    )


def validate_slash_dispatch(
    parsed: ParsedSlashCommand,
    targets: Sequence[Dict[str, Any]],
    *,
    worktrees_enabled: bool = True,
    catalog: Optional[Sequence[Dict[str, Any]]] = None,
) -> Optional[Dict[str, Any]]:
    """Pre-dispatch multi-seat capability guard (P1-C2).

    - Rejects `native_ui_only` commands with explicit native-UI guidance.
    - Never falls back a `is_control=True` command to `prompt_template`.
    - Validates mixed-seat support BEFORE appending any event or mutating any provider!

    Returns the command's catalog entry; the gates of a built-in command come from its registry spec.
    """
    entries = catalog if catalog is not None else get_slash_commands(worktrees_enabled=worktrees_enabled)
    key = registry.catalog_key(parsed)
    spec = next((entry for entry in entries if entry["name"] == key), None)
    if spec is None:
        raise ValueError(f"Unknown slash command: /{parsed.name}")
    if parsed.action == "invalid":
        raise ValueError(parsed.error or f"Invalid `/{parsed.name}` syntax.")
    if parsed.action == "native_ui_only" or spec.get("execution_kind") == "native_ui_only":
        hint = spec.get("native_ui_hint") or "Open this menu directly in your native host CLI/Desktop UI."
        raise ValueError(f"`/{parsed.name}` is `native_ui_only` and cannot run headless. {hint}")
    builtin = registry.get(key)
    if builtin is not None and not builtin.gate_open(parsed.subcommand, worktrees_enabled=worktrees_enabled):
        raise ValueError(f"`/{parsed.name}` is currently disabled / phase-gated.")
    ungated = builtin is not None and builtin.requires_worktrees and builtin.is_ungated(parsed.subcommand)
    for cfg in targets:
        handle = cfg["handle"]
        mode = spec["provider_modes"].get(cfg["provider"])
        seat = (spec.get("seat_capabilities") or {}).get(handle, {})
        if not mode or mode == "native_ui_only" or (seat.get("available") is False and not ungated):
            raise ValueError(f"`/{parsed.name}` unavailable for @{handle}: {seat.get('reason') or cfg['provider']}")
    if spec.get("is_control"):
        _check_control_targets(parsed, spec, builtin, targets)
    return spec


def _check_control_targets(parsed: ParsedSlashCommand, entry: Dict[str, Any], builtin: Optional[SlashCommandSpec],
                           targets: Sequence[Dict[str, Any]]) -> None:
    """A control command never falls back to a prompt template: a `native_only` one needs every target to run it
    natively, a `requires_single_seat` one exactly one target."""
    p_modes = entry.get("provider_modes") or {}
    if builtin is not None and builtin.native_only:
        unsupported = [
            f"@{c['handle']} ({c.get('provider')})"
            for c in targets
            if p_modes.get(str(c.get("provider") or "")) != "native"
        ]
        if unsupported:
            raise ValueError(
                f"`/{parsed.name}` is a native mid-turn control command (never falls back to a prompt template) "
                f"and is unsupported on: {', '.join(unsupported)}."
            )
    if entry.get("requires_single_seat") and len(targets) != 1:
        raise ValueError(
            f"`/{parsed.name}` requires exactly one target seat (currently targeted: "
            f"{', '.join('@' + c['handle'] for c in targets)})."
        )


def format_prompt_for_provider(
    projected_text: str,
    *,
    provider: str = "",
    slash: Optional[ParsedSlashCommand], caps: Optional[Capabilities] = None,
) -> str:
    """Adapt a projected prompt to the seat instance's `caps` (default: those of the default instance `provider`).

    `provider` is the seat's provider id: its slash modes, resolved against `caps`, decide a native expansion.
    """
    if slash is None:
        return projected_text
    caps = caps if caps is not None else default_capabilities(provider)

    if slash.name == "goal" and slash.action != "start":
        if caps is not None and caps.native_slash_expansion and slash.subcommand == "clear":
            return "[Concile Slash Notice: `/goal clear` — previous autonomous goal cleared by user.]\n\n" + projected_text
        return projected_text

    # Antigravity (`agy --print`) scans the entire `--print` payload when slash expansion is active (I8 / D4).
    # Pass ONLY the validated native command (NEVER concatenated raw peer history!) and reject embedded slash quotes.
    if expands_natively(slash.name, provider, caps):
        if slash.name == "goal" and slash.escaped:
            raise ValueError(
                "Escaped `/goal -- <objective>` is unavailable on Antigravity native `--print` transport "
                "(literal escape semantics are unverified; use Codex structured `thread/goal/set`)."
            )
        embedded = find_embedded_agy_slash(slash.arg)
        if embedded:
            raise ValueError(
                f"Embedded slash command `{embedded}` inside native Antigravity `/{slash.name}` argument is "
                f"unavailable on `agy --print` (unanchored body scanner lacks a separate literal field)."
            )
        return f"/{slash.name} {slash.arg}".strip()

    # Claude native `/goal` (P1-C4 / D4): pass `/goal <objective>` cleanly with user-level context separated.
    if caps is not None and caps.native_goal == "slash_prompt" and slash.name == "goal" and slash.action == "start":
        return f"/goal {slash.arg}"

    if caps is not None and caps.structured_interview != "never" and slash.name == "grill-me":
        return ("Conduct a design interview. Use the request_user_input tool to ask focused questions "
                "and wait for the user's choices before summarizing the decisions.\n\n" + projected_text)

    spec = registry.get(slash.name)
    mandate = spec.mandate if spec is not None else ""
    if not mandate:
        return projected_text
    return f"[{mandate}]\n\n{projected_text}"
