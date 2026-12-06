"""Per-provider execution modes of Concile's slash commands, and the provider-specific slash data.

Pure data (stdlib only), imported by the low-level `concile.slash_commands`: which default instance runs
which built-in command `native`, through `concile`, as a `prompt_template` or `native_ui_only`; how the
ACP instances share the mode of `opencode`; the provider-native discovery sources (skills, subagents, ACP
session commands) and the CLI skill directories. Keys are the legacy provider ids of `seat.provider`
(= default instance ids, `drivers.DEFAULT_INSTANCES`).
"""

from __future__ import annotations

from typing import Dict, Mapping, Tuple

# Built-in command name -> {provider id -> execution kind}, in catalog order (the dict order is part of the
# catalog payload).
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
HOOK_LOCATIONS: Tuple[str, ...] = (".claude/settings.json", ".agents/hooks", ".git/hooks")


def provider_modes(command: str) -> Dict[str, str]:
    """A copy of the provider modes of the built-in `command` (KeyError for an unknown command)."""
    return dict(PROVIDER_MODES[command])


def share_acp_modes(modes: Mapping[str, str]) -> Dict[str, str]:
    """`modes` with the ACP transports added when OpenCode runs the command through Concile or a template."""
    out = dict(modes)
    if out.get(_ACP_SHARED_SOURCE) in _ACP_SHARED_KINDS:
        out.update({k: out[_ACP_SHARED_SOURCE] for k in _ACP_SHARED_TARGETS})
    return out


def all_provider_modes(kind: str) -> Dict[str, str]:
    """The execution kind `kind` for every provider (dynamic command without a provider hint)."""
    return {prov: kind for prov in ALL_PROVIDER_IDS}
