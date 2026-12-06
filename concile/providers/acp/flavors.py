"""ACP flavors: the per-agent differences of the generic ACP driver, as data (pattern M5, patterns doc §5a).

t3code's `AcpAdapterV2Flavor` has 87 optional hooks; Concile's agents (opencode, Antigravity `agy acp`, Hermes)
need about ten of them. Every hook below has a spec-conformant default, so an unknown agent runs as the
`generic` flavor without code. The declarative part (capabilities, credential family, compat key) is read by
`providers.drivers`; the runtime part by `providers.acp.adapter`.

| hook (t3code analog)                                   | opencode       | agy                  | hermes        | generic |
|--------------------------------------------------------|----------------|----------------------|---------------|---------|
| `command`, `binary_env` (settings command/args)        | `opencode acp` | `agy acp --stdio`    | `hermes acp`  | config  |
| `sandbox_flag` (CLI-enforced read-only)                | -              | `--sandbox`          | -             | -       |
| `steering` (`steering` / `steersWithPrompt`)           | extension      | prompt (>= 1.5)      | extension     | ext.    |
| `post_settle_continuation` (enablePostSettleContinuation, deferFinalizeForBackgroundWork, wakeOnDetachedRequest) | off | on | on | off |
| `reply_end_updates` (replyEndsWithUsageUpdate)         | -              | `usage_update`       | `usage_update`| -       |
| `resume_methods` (fork/resume/load preference)         | load, resume   | resume, load         | load, resume  | l, r    |
| `split_model_effort` (applyModelSelection)             | -              | `<model>-<effort>`   | -             | -       |
| `cli_models_argv` (customModels)                       | `models`       | -                    | -             | -       |
| `elicitation` (extractElicitationForm)                 | form           | form                 | form          | form    |
| `answerable_permission_kinds` (answerablePermissionOptions) | allow_once | allow_once          | allow_once    | a_once  |
| `agent_name` (detection from `initialize`)             | `opencode`     | `*antigravity*`      | `hermes-agent`| -       |

Prompt failures are classified generically (`providers.failure.classify_failure`, t3code `promptFailure`), and
the `usage_update` payload (`used` = active context, `size` = window) is spec semantics for every agent.

The agent branching happens in exactly one place, `runtime_flavor()`: the configured flavor launches the
agent; the `initialize` response then decides which flavor's runtime hooks apply (t3code recognises Hermes by
`agentInfo.name == "hermes-agent"`, not by a configuration name).

Pure data plus functions: imported by `providers.drivers` (and through it by `proc_utils`), so it must not
import an adapter or `providers.drivers`.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, FrozenSet, Mapping, Optional, Tuple

from concile.agy_profile import agy_version_supports_prompt_steering, split_agy_model_effort

# How steering reaches a running turn once the agent negotiated it in `initialize`:
#   extension  opencode's `_session/steering` request (advertised as `_meta.steering.supported`)
#   prompt     a fresh `session/prompt` that becomes the turn's active prompt (Antigravity ACP >= 1.5.0)
STEERING_MODES: FrozenSet[str] = frozenset({"extension", "prompt"})
SESSION_RESUME_METHODS: FrozenSet[str] = frozenset({"session/load", "session/resume"})

ModelEffortSplit = Callable[[Optional[str], Optional[str]], Tuple[str, str]]


@dataclass(frozen=True)
class AcpFlavor:
    """One ACP agent family. Declarative fields feed the registry; runtime hooks feed the ACP client."""

    name: str
    label: str  # the agent's display name (catalog fallback model label)
    adapter_id: str  # provider id the agent's adapter, transport tag and policy use ('' = the instance id)
    credential_family: str  # credential-table key of the agent's CLI ('' = keeps no declared credential)
    credential_env: FrozenSet[str]  # names this flavor declares itself (only flavors with their own CLI family)
    compat_key: str  # '' = not rated
    mid_turn_steering: str  # capability (NEGOTIABLE_VALUES)
    steer_via_prompt: bool  # capability: steering sends a fresh prompt (`steering == "prompt"`)
    post_settle_continuation: bool  # hook + capability: late output after settlement opens a continuation turn
    native_schedules: bool
    live_catalog: bool  # models come from the live ACP session (`models_revision`), not from a CLI listing
    schedule_instance: str = ""  # default instance whose CLI lists the native schedules ('' = this instance)
    # ---------------------------------------------------------------- launch hooks
    command: Tuple[str, ...] = ()  # default argv (binary first); empty = the instance config names the command
    binary_env: str = ""  # environment variable that overrides the binary path
    sandbox_flag: str = ""  # CLI flag enforcing read-only / workspace-edit (appended unless live permissions)
    # ---------------------------------------------------------------- runtime hooks
    steering: str = "extension"
    reply_end_updates: FrozenSet[str] = frozenset()  # updates that end a continuation (normalized type names)
    resume_methods: Tuple[str, ...] = ("session/load", "session/resume")  # tried in order when advertised
    split_model_effort: Optional[ModelEffortSplit] = None  # legacy `<model>-<effort>` ids -> thought_level
    cli_models_argv: Tuple[str, ...] = ()  # CLI arguments listing `provider/model` ids (custom models)
    elicitation: bool = True  # bridge `elicitation/create` (form mode); False declines fail-closed
    answerable_permission_kinds: Tuple[str, ...] = ("allow_once",)  # options an approval may select
    agent_name: str = ""  # `agentInfo.name` that identifies the agent (lower case)
    agent_name_contains: bool = False  # match `agent_name` as a substring instead of exactly

    def __post_init__(self) -> None:
        if self.steering not in STEERING_MODES:
            raise ValueError(f"AcpFlavor.steering must be one of {sorted(STEERING_MODES)}")
        if not set(self.resume_methods) <= SESSION_RESUME_METHODS:
            raise ValueError(f"AcpFlavor.resume_methods must be taken from {sorted(SESSION_RESUME_METHODS)}")
        if self.steer_via_prompt is not (self.steering == "prompt"):
            raise ValueError("AcpFlavor.steer_via_prompt must match steering == 'prompt'")
        if bool(self.reply_end_updates) is not self.post_settle_continuation:
            raise ValueError("AcpFlavor.reply_end_updates are needed exactly with post_settle_continuation")
        if self.sandbox_flag and not self.command:
            raise ValueError("AcpFlavor.sandbox_flag needs a default command")

    def matches_agent(self, agent_info: Any) -> bool:
        """True when the `initialize` result's `agentInfo` names this flavor's agent."""
        if not self.agent_name or not isinstance(agent_info, Mapping):
            return False
        name = str(agent_info.get("name") or "").strip().lower()
        return (self.agent_name in name) if self.agent_name_contains else (name == self.agent_name)


_REPLY_ENDS_WITH_USAGE_UPDATE = frozenset({"usage_update", "usageupdate"})


def build_acp_flavors(opencode_credential_env: FrozenSet[str]) -> Mapping[str, AcpFlavor]:
    """The flavor table (`providers.drivers.ACP_FLAVORS`); credential sets stay with the other drivers' sets."""
    return {
        "opencode": AcpFlavor(
            "opencode", "OpenCode (ACP)", "opencode", "opencode", opencode_credential_env, "opencode",
            mid_turn_steering="unless_declined", steer_via_prompt=False, post_settle_continuation=False,
            native_schedules=False, live_catalog=False,
            command=("opencode", "acp"), binary_env="CONCILE_OPENCODE_BIN", cli_models_argv=("models",),
            agent_name="opencode"),
        # E-5: the legacy provider id `acp` runs `agy acp --stdio` (adapter id `agy_acp`).
        "agy": AcpFlavor(
            "agy", "Antigravity (ACP)", "agy_acp", "antigravity", frozenset(), "antigravity",
            mid_turn_steering="if_advertised", steer_via_prompt=True, post_settle_continuation=True,
            native_schedules=False, live_catalog=True,
            command=("agy", "acp", "--stdio"), binary_env="CONCILE_AGY_BIN", sandbox_flag="--sandbox",
            steering="prompt", reply_end_updates=_REPLY_ENDS_WITH_USAGE_UPDATE,
            # `session/resume` avoids replaying hundreds of historical tool calls.
            resume_methods=("session/resume", "session/load"), split_model_effort=split_agy_model_effort,
            agent_name="antigravity", agent_name_contains=True),
        "hermes": AcpFlavor(
            "hermes", "Hermes Agent (ACP)", "hermes_acp", "hermes", frozenset(), "hermes",
            mid_turn_steering="if_advertised", steer_via_prompt=False, post_settle_continuation=True,
            native_schedules=True, live_catalog=True, schedule_instance="hermes",
            command=("hermes", "acp"), binary_env="CONCILE_HERMES_BIN",
            reply_end_updates=_REPLY_ENDS_WITH_USAGE_UPDATE, agent_name="hermes-agent"),
        "generic": AcpFlavor(
            "generic", "ACP Agent", "", "", frozenset(), "",
            mid_turn_steering="if_advertised", steer_via_prompt=False, post_settle_continuation=False,
            native_schedules=False, live_catalog=True),
    }


GENERIC_FLAVOR = "generic"


def flavor_for_adapter_id(flavors: Mapping[str, AcpFlavor], adapter_id: str) -> AcpFlavor:
    """The flavor whose adapter id is `adapter_id` (a preset like `opencode`); anything else is generic."""
    key = str(adapter_id or "").strip().lower()
    for flavor in flavors.values():
        if flavor.adapter_id and flavor.adapter_id == key:
            return flavor
    return flavors[GENERIC_FLAVOR]


def runtime_flavor(flavors: Mapping[str, AcpFlavor], configured: AcpFlavor, agent_info: Any) -> AcpFlavor:
    """The single place that tells ACP agents apart: the agent named in `initialize` wins over the configured
    flavor (a generic instance running `hermes acp` gets the Hermes hooks); otherwise the configured one."""
    for flavor in flavors.values():
        if flavor.matches_agent(agent_info):
            return flavor
    return configured


def negotiate_steering(flavor: AcpFlavor, init_result: Any, agent_caps: Any) -> str:
    """The steering transport the agent negotiated in `initialize`: `prompt`, `extension` or '' (none).

    `prompt` needs a `prompt`-steering flavor whose agent version supports it (Antigravity ACP >= 1.5.0);
    `extension` needs `_meta.steering.supported` in the result or in its `agentCapabilities`.
    """
    agent_info = None
    if isinstance(init_result, Mapping):
        agent_info = init_result.get("agentInfo")
        if not isinstance(agent_info, Mapping):
            agent_info = init_result.get("agent_info")
    if flavor.steering == "prompt" and agy_version_supports_prompt_steering(
            dict(agent_info) if isinstance(agent_info, Mapping) else None):
        return "prompt"
    for container in (init_result, agent_caps):
        meta = container.get("_meta") if isinstance(container, Mapping) else None
        steering = meta.get("steering") if isinstance(meta, Mapping) else None
        if isinstance(steering, Mapping) and steering.get("supported") is True:
            return "extension"
    return ""


def split_model_effort(flavor: AcpFlavor, model: Optional[str], effort: Optional[str]) -> Tuple[str, str]:
    """`(model, effort)` after the flavor's legacy suffix split; `max` is always `xhigh` (ACP thought levels)."""
    if flavor.split_model_effort is not None:
        return flavor.split_model_effort(model, effort)
    clean_effort = str(effort or "").strip().lower()
    return str(model or "").strip(), "xhigh" if clean_effort == "max" else clean_effort
