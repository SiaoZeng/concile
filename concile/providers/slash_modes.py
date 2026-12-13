"""Per-provider execution modes of Concile's slash commands, and the provider-specific slash data.

Pure data (stdlib only), imported by the low-level `concile.slash_commands`: which provider runs which
built-in command `native`, through `concile`, as a `prompt_template` or `native_ui_only`; which `native` modes
hold only on an instance with a verified capability (`NATIVE_REQUIRES`, resolved by `resolve_mode`); how the
ACP instances share the mode of `opencode`; the provider-native discovery sources (skills, subagents, ACP
session commands) and the CLI skill directories. Keys are the legacy provider ids of `seat.provider`
(= default instance ids, `drivers.DEFAULT_INSTANCES`).
"""

from __future__ import annotations

from typing import Any, Callable, Dict, Mapping, Optional, Tuple

# Built-in command name -> {provider id -> execution kind}, in catalog order (the dict order is part of the
# catalog payload). A `native` entry of a command in `NATIVE_REQUIRES` is the provider's mode on a capable
# instance; `resolve_mode` decides it for a concrete instance.
PROVIDER_MODES: Mapping[str, Mapping[str, str]] = {
    'goal': {'codex': 'native', 'antigravity': 'native', 'claude': 'native', 'opencode': 'prompt_template', 'pi': 'prompt_template', 'hermes': 'prompt_template'},
    'goal status': {'codex': 'native', 'antigravity': 'concile', 'claude': 'concile'},
    'goal clear': {'codex': 'native', 'claude': 'concile'},
    'fork': {'codex': 'native', 'claude': 'native', 'opencode': 'concile', 'pi': 'concile', 'antigravity': 'concile', 'hermes': 'concile'},
    'rewind': {'codex': 'concile', 'antigravity': 'concile', 'claude': 'concile', 'opencode': 'concile', 'pi': 'concile', 'hermes': 'concile'},
    'clear': {'codex': 'concile', 'antigravity': 'concile', 'claude': 'concile', 'opencode': 'concile', 'pi': 'concile', 'hermes': 'concile'},
    'compact': {'antigravity': 'native', 'codex': 'native', 'claude': 'prompt_template', 'opencode': 'prompt_template', 'pi': 'prompt_template', 'hermes': 'prompt_template'},
    'btw': {'codex': 'concile', 'antigravity': 'concile', 'claude': 'concile', 'opencode': 'concile', 'pi': 'concile', 'hermes': 'concile'},
    'steer': {'codex': 'native', 'antigravity': 'native', 'pi': 'native', 'opencode': 'native', 'acp': 'native', 'hermes_acp': 'native'},
    'schedule': {'codex': 'concile', 'antigravity': 'concile', 'claude': 'concile', 'opencode': 'concile', 'pi': 'concile', 'hermes': 'concile'},
    'browser': {'antigravity': 'native', 'codex': 'prompt_template', 'claude': 'prompt_template', 'opencode': 'prompt_template', 'pi': 'prompt_template', 'hermes': 'prompt_template'},
    'review': {'codex': 'native', 'antigravity': 'prompt_template', 'claude': 'prompt_template', 'opencode': 'prompt_template', 'pi': 'prompt_template', 'hermes': 'prompt_template'},
    'discuss': {'codex': 'concile', 'antigravity': 'concile', 'claude': 'concile', 'opencode': 'concile', 'pi': 'concile', 'hermes': 'concile'},
    'stop': {'codex': 'concile', 'antigravity': 'concile', 'claude': 'concile', 'opencode': 'concile', 'pi': 'concile', 'hermes': 'concile'},
    'plan': {'antigravity': 'native', 'claude': 'native', 'codex': 'prompt_template', 'opencode': 'prompt_template', 'pi': 'prompt_template', 'hermes': 'prompt_template'},
    'grill-me': {'antigravity': 'native', 'codex': 'native', 'claude': 'prompt_template', 'opencode': 'prompt_template', 'pi': 'prompt_template', 'hermes': 'prompt_template'},
    'boost': {'antigravity': 'native', 'codex': 'prompt_template', 'claude': 'prompt_template', 'opencode': 'prompt_template', 'pi': 'prompt_template', 'hermes': 'prompt_template'},
    'diff': {'codex': 'concile', 'antigravity': 'concile', 'claude': 'concile', 'opencode': 'concile', 'pi': 'concile', 'hermes': 'concile'},
    'context': {'codex': 'concile', 'antigravity': 'concile', 'claude': 'concile', 'opencode': 'concile', 'pi': 'concile', 'hermes': 'concile'},
    'usage': {'codex': 'concile', 'antigravity': 'concile', 'claude': 'concile', 'opencode': 'concile', 'pi': 'concile', 'hermes': 'concile'},
    'tasks': {'codex': 'concile', 'antigravity': 'concile', 'claude': 'concile', 'opencode': 'concile', 'pi': 'concile', 'hermes': 'concile'},
    'add-dir': {'codex': 'concile', 'antigravity': 'concile', 'claude': 'concile', 'opencode': 'concile', 'pi': 'concile', 'hermes': 'concile'},
    'worktree': {'codex': 'concile', 'antigravity': 'concile', 'claude': 'concile', 'opencode': 'concile', 'pi': 'concile', 'hermes': 'concile'},
    'model': {'codex': 'concile', 'antigravity': 'concile', 'claude': 'concile', 'opencode': 'concile', 'pi': 'concile', 'hermes': 'concile'},
    'effort': {'codex': 'concile', 'antigravity': 'concile', 'claude': 'concile', 'opencode': 'concile', 'pi': 'concile', 'hermes': 'concile'},
    'mode': {'codex': 'concile', 'antigravity': 'concile', 'claude': 'concile', 'opencode': 'concile', 'pi': 'concile', 'hermes': 'concile'},
    'teamwork': {'antigravity': 'native', 'codex': 'concile', 'claude': 'concile', 'opencode': 'concile', 'pi': 'concile', 'hermes': 'concile'},
    'swarm': {'antigravity': 'native', 'codex': 'concile', 'claude': 'concile', 'opencode': 'concile', 'pi': 'concile', 'hermes': 'concile'},
    'research': {'codex': 'concile', 'antigravity': 'concile', 'claude': 'concile', 'opencode': 'concile', 'pi': 'concile', 'hermes': 'concile'},
    'brainstorm': {'codex': 'concile', 'antigravity': 'concile', 'claude': 'concile', 'opencode': 'concile', 'pi': 'concile', 'hermes': 'concile'},
    'learn': {'antigravity': 'native', 'codex': 'concile', 'claude': 'concile', 'opencode': 'concile', 'pi': 'concile', 'hermes': 'concile'},
    'alien-science': {'codex': 'concile', 'antigravity': 'concile', 'claude': 'concile', 'opencode': 'concile', 'pi': 'concile', 'hermes': 'concile'},
    'skills': {'codex': 'concile', 'antigravity': 'concile', 'claude': 'concile', 'opencode': 'concile', 'pi': 'concile', 'hermes': 'concile'},
    'agents': {'codex': 'concile', 'antigravity': 'native', 'claude': 'concile', 'opencode': 'concile', 'pi': 'concile', 'hermes': 'concile'},
    'mcp': {'codex': 'concile', 'antigravity': 'concile', 'claude': 'concile', 'opencode': 'concile', 'pi': 'concile', 'hermes': 'concile'},
    'hooks': {'codex': 'concile', 'antigravity': 'concile', 'claude': 'concile', 'opencode': 'concile', 'pi': 'concile', 'hermes': 'concile'},
    'login': {'codex': 'native_ui_only', 'antigravity': 'native_ui_only', 'claude': 'native_ui_only', 'opencode': 'native_ui_only', 'pi': 'native_ui_only', 'hermes': 'native_ui_only'},
    'logout': {'codex': 'native_ui_only', 'antigravity': 'native_ui_only', 'claude': 'native_ui_only', 'opencode': 'native_ui_only', 'pi': 'native_ui_only', 'hermes': 'native_ui_only'},
    'keybindings': {'codex': 'native_ui_only', 'antigravity': 'native_ui_only', 'claude': 'native_ui_only', 'opencode': 'native_ui_only', 'pi': 'native_ui_only', 'hermes': 'native_ui_only'},
    'config': {'codex': 'native_ui_only', 'antigravity': 'native_ui_only', 'claude': 'native_ui_only', 'opencode': 'native_ui_only', 'pi': 'native_ui_only', 'hermes': 'native_ui_only'},
    'plan on': {'codex': 'concile', 'claude': 'concile', 'opencode': 'concile', 'pi': 'concile', 'antigravity': 'concile', 'hermes': 'concile'},
    'plan off': {'codex': 'concile', 'claude': 'concile', 'opencode': 'concile', 'pi': 'concile', 'antigravity': 'concile', 'hermes': 'concile'},
    'goal pause': {'codex': 'native', 'claude': 'concile'},
    'goal resume': {'codex': 'native', 'claude': 'native'},
    'goal budget': {'codex': 'native', 'claude': 'concile', 'antigravity': 'concile'},
}

# Built-in command -> (capability, fallback kind): a provider's `native` mode of the command holds only on an
# instance whose `Capabilities.<capability>` is true; on any other instance of that provider the command runs as
# the fallback kind. `/compact`: only `agy acp` handles it as a command; agy's stream-json passes it to the model
# as a regular message and its context is not compacted (agy 1.5.25, real turns, plan task 3L), so a seat
# without `native_compact` gets the prompt template like Claude/OpenCode.
NATIVE_REQUIRES: Mapping[str, Tuple[str, str]] = {
    'compact': ('native_compact', 'prompt_template'),
}

# ACP transports run Concile commands and templates like OpenCode does (`_spec_to_localized_entry`).
_ACP_SHARED_SOURCE = "opencode"
_ACP_SHARED_TARGETS: Tuple[str, ...] = ("acp", "hermes_acp")
_ACP_SHARED_KINDS = frozenset({"concile", "prompt_template", "native_ui_only"})

# Execution-kind map of a dynamic command without a provider hint (every provider), in catalog order.
ALL_PROVIDER_IDS: Tuple[str, ...] = ("antigravity", "codex", "claude", "opencode", "pi", "hermes", "acp", "hermes_acp")

# Provider-native dynamic command sources: (origin, provider id).
NATIVE_SKILL_SOURCE: Tuple[str, str] = ("codex_skill", "codex")  # `list_skills` of a skill-discovery instance
NATIVE_AGENT_SOURCE: Tuple[str, str] = ("agy_agent", "antigravity")  # `list_agents` of an agent-discovery instance
SESSION_COMMAND_SOURCE: Tuple[str, str] = ("acp_dynamic", "acp")  # ACP `available_commands_update`
# Result key of `/agents` that lists the native subagents, and the snapshot key that versions the ACP
# session commands (UI wire names).
NATIVE_AGENTS_RESULT_KEY = "agy_agents"
SESSION_COMMANDS_REVISION_KEY = "acp_command_revision"

# CLI skill directories: workspace-relative roots per origin, and the home-directory root of one CLI.
WORKSPACE_SKILL_ROOTS: Tuple[Tuple[str, Tuple[str, ...]], ...] = (
    ("workspace_agents_skill", (".agents", "skills")),
    ("workspace_claude_skill", (".claude", "skills")),
    ("workspace_codex_skill", (".codex", "skills")),
)
HOME_SKILL_ORIGIN = "hermes_skill"
HOME_SKILL_ENV = "HERMES_HOME"  # overrides the home root below
HOME_SKILL_DIR = ".hermes"
HOME_SKILL_ROOT: Tuple[str, ...] = ("skills",)
# Workspace-relative hook configurations `/hooks` reports (CLI settings, shared agent hooks, git hooks).
HOOK_LOCATIONS: Tuple[str, ...] = (".codex/hooks.json", ".claude/settings.json", ".agents/hooks", ".git/hooks")


def provider_modes(command: str) -> Dict[str, str]:
    """A copy of the provider modes of the built-in `command` (KeyError for an unknown command)."""
    return dict(PROVIDER_MODES[command])


def native_mode_holds(command: str, caps: Any) -> bool:
    """Whether a `native` mode of `command` holds on an instance with the capabilities `caps` (None: unknown)."""
    required = NATIVE_REQUIRES.get(command)
    return required is None or (caps is not None and bool(getattr(caps, required[0])))


def resolve_mode(command: str, mode: Optional[str], caps: Any) -> Optional[str]:
    """The execution kind of `command` on an instance with `caps`, given its provider's `mode` (None: unsupported).

    The one rule for a concrete instance: a `native` mode whose capability (`NATIVE_REQUIRES`) the instance lacks,
    or whose capabilities are unknown, falls back (fail closed: never claim a native run that is not verified).
    """
    if mode == 'native' and not native_mode_holds(command, caps):
        return NATIVE_REQUIRES[command][1]
    return mode


def resolve_modes(command: str, modes: Mapping[str, str], caps_of: Callable[[str], Any]) -> Dict[str, str]:
    """`modes` (provider id -> kind) resolved for each provider's default instance (`caps_of(provider id)`, only
    asked for a gated `native` mode)."""
    out = dict(modes)
    if command in NATIVE_REQUIRES:
        for prov in [prov for prov, mode in modes.items() if mode == 'native']:
            out[prov] = str(resolve_mode(command, 'native', caps_of(prov)))
    return out


def share_acp_modes(modes: Mapping[str, str]) -> Dict[str, str]:
    """`modes` with the ACP transports added when OpenCode runs the command through Concile or a template."""
    out = dict(modes)
    if out.get(_ACP_SHARED_SOURCE) in _ACP_SHARED_KINDS:
        out.update({k: out[_ACP_SHARED_SOURCE] for k in _ACP_SHARED_TARGETS})
    return out


def all_provider_modes(kind: str) -> Dict[str, str]:
    """The execution kind `kind` for every provider (dynamic command without a provider hint)."""
    return {prov: kind for prov in ALL_PROVIDER_IDS}
