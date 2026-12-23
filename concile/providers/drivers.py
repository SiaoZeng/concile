"""Declarative driver specs: capabilities, config validation, credential sets, ACP flavors, default instances.

Plan v1.1 Anhang A.1/A.3, delta sota-1.2 §1.3/§4.1 (3A) and decision E-5. This module is pure data plus
validation: it imports no adapter, so `concile.proc_utils` (which every adapter imports) can derive its
credential table from here. `providers.registry` binds these specs to their native drivers and adapters and
exposes the complete drivers as `DRIVERS`.

Drivers: `codex`, `claude`, `pi`, `antigravity` (one driver, config `transport` = auto | acp | stream-json),
`hermes` and `acp` (generic ACP, config `flavor` = opencode | agy | hermes | generic, plus `command`/`args` for
custom agents; the flavors' data and runtime hooks live in `providers.acp.flavors`). The legacy provider ids
of `db_schema.VALID_PROVIDERS` are the ids of the default instances (`DEFAULT_INSTANCES`); `opencode`,
`acp` (flavor agy, E-5) and `hermes_acp` are ACP instances. `openai_http` (OpenAI-compatible HTTP endpoints,
task 3H) has no default instance: the user creates one per endpoint, and its seats name it as `instance`
with `provider` = the driver kind (`INSTANCE_ONLY_DRIVERS`).
"""

from __future__ import annotations

import functools
import os
import re
from dataclasses import dataclass
from typing import Any, Dict, FrozenSet, List, Mapping, Optional, Tuple

from concile.providers.acp.flavors import GENERIC_FLAVOR, AcpFlavor, build_acp_flavors
from concile.providers.base import AccessModeOption, Capabilities, InstanceSpec
from concile.providers.context_policy import validate_context_profiles
from concile.providers.openai_http import config as openai_http_config
from concile.providers.retry import RETRY_CONFIG_KEY, RetryPolicy, normalize_retry_lines, parse_retry_lines
from concile.providers.timeouts import TimeoutPolicy

# --------------------------------------------------------------------------- credential sets
#
# Environment variable NAMES (never values) through which each driver's CLI authenticates against
# its model provider. Sources (2026-12-06): `strings` of the installed codex 0.171.0, claude-code,
# agy and opencode 2.3.2 binaries; pi-coding-agent 1.6.0 `pi-ai/dist/env-api-keys.js`; hermes-agent
# Python sources. Only model-provider credentials are listed. Generic tool/cloud credentials
# (GH_TOKEN, GITHUB_TOKEN, HF_TOKEN, AWS_ACCESS_KEY_ID/AWS_SECRET_ACCESS_KEY,
# GOOGLE_APPLICATION_CREDENTIALS, search/scraping keys, ...) are intentionally NOT listed: agents
# call tools (gh, aws, gcloud, MCP servers) that need them, and they are not specific to a driver.
#
# Multi-provider drivers (pi, hermes, opencode) can reach almost any model provider, so they are
# treated conservatively: they declare every model-provider key they read. A driver never loses
# a variable it declares itself (see `proc_utils.denied_credential_env`), so these seats keep all keys
# they can use, while single-provider seats (codex, claude, antigravity) only keep their own family.

_OPENAI_ENV = frozenset({"OPENAI_API_KEY"})
_CODEX_ENV = frozenset({"CODEX_API_KEY", "CODEX_ACCESS_TOKEN"})
_ANTHROPIC_ENV = frozenset({"ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"})
_CLAUDE_CODE_ENV = frozenset({
    "CLAUDE_CODE_OAUTH_TOKEN",
    "CLAUDE_CODE_OAUTH_REFRESH_TOKEN",
    "ANTHROPIC_FOUNDRY_API_KEY",
    "ANTHROPIC_FOUNDRY_AUTH_TOKEN",
    "AWS_BEARER_TOKEN_BEDROCK",
})
_GOOGLE_ENV = frozenset({
    "GEMINI_API_KEY",
    "GOOGLE_API_KEY",
    "GOOGLE_GENERATIVE_AI_API_KEY",
    "GOOGLE_CLOUD_API_KEY",
    "GOOGLE_VERTEX_API_KEY",
})
# Third-party model gateways/providers reachable through the multi-provider drivers.
_GATEWAY_ENV = frozenset({
    "AI_GATEWAY_API_KEY",
    "AWS_BEARER_TOKEN_BEDROCK",
    "AZURE_OPENAI_API_KEY",
    "BASETEN_API_KEY",
    "CEREBRAS_API_KEY",
    "COHERE_API_KEY",
    "DASHSCOPE_API_KEY",
    "DEEPINFRA_API_KEY",
    "DEEPSEEK_API_KEY",
    "FIREWORKS_API_KEY",
    "GLM_API_KEY",
    "GROQ_API_KEY",
    "KIMI_API_KEY",
    "MINIMAX_API_KEY",
    "MISTRAL_API_KEY",
    "MOONSHOT_API_KEY",
    "MOONSHOTAI_API_KEY",
    "NVIDIA_API_KEY",
    "OPENCODE_API_KEY",
    "OPENROUTER_API_KEY",
    "TOGETHER_AI_API_KEY",
    "TOGETHER_API_KEY",
    "XAI_API_KEY",
    "XIAOMI_API_KEY",
    "ZAI_API_KEY",
})
_MULTI_PROVIDER_ENV = _OPENAI_ENV | _ANTHROPIC_ENV | _GOOGLE_ENV | _GATEWAY_ENV

CODEX_CREDENTIAL_ENV = _OPENAI_ENV | _CODEX_ENV
CLAUDE_CREDENTIAL_ENV = _ANTHROPIC_ENV | _CLAUDE_CODE_ENV
ANTIGRAVITY_CREDENTIAL_ENV = _GOOGLE_ENV
PI_CREDENTIAL_ENV = _MULTI_PROVIDER_ENV | {"ANTHROPIC_OAUTH_TOKEN", "COPILOT_GITHUB_TOKEN"}
# hermes-agent also reuses Claude Code / Codex logins and its own Nous Portal key.
HERMES_CREDENTIAL_ENV = _MULTI_PROVIDER_ENV | {"ANTHROPIC_TOKEN", "NOUS_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN",
                                               "CODEX_ACCESS_TOKEN"}
# opencode bundles the Claude Agent SDK, which hands CLAUDE_CODE_OAUTH_TOKEN to `claude`.
OPENCODE_CREDENTIAL_ENV = _MULTI_PROVIDER_ENV | {"CLAUDE_CODE_OAUTH_TOKEN"}

# --------------------------------------------------------------------------- access-mode pickers

_PICKER_ACCEPT_EDITS = (
    AccessModeOption("read-only", "Read-Only", "access.ro"),
    AccessModeOption("workspace-edit", "Accept Edits", "access.accept_edits"),
    AccessModeOption("full-access", "Full Access", "access.full"),
)
_PICKER_WORKSPACE_WRITE = (
    AccessModeOption("read-only", "Read-Only", "access.ro"),
    AccessModeOption("workspace-edit", "Workspace Write", "access.ws_write"),
    AccessModeOption("full-access", "Full Access", "access.full"),
)
# Picker of a provider whose read-only / workspace-edit modes cannot be enforced (Hermes), also the
# catalog fallback for an id no instance answers to.
PICKER_UNENFORCED = (
    AccessModeOption("read-only", "Read-Only (Unavailable)", "access.safe_ro"),
    AccessModeOption("workspace-edit", "Workspace Edit (Unavailable)", "access.ws_edit"),
    AccessModeOption("full-access", "Full Access (Yolo)", "access.full_yolo"),
)
_FULL_ACCESS_MODES = frozenset({"full-access", "turbo"})  # `turbo` runs as full access where there is no turbo

# --------------------------------------------------------------------------- driver specs

AGY_TRANSPORTS = ("auto", "acp", "stream-json")
_AGY_STREAM_JSON_ALIASES = frozenset({"stream-json", "stream_json", "legacy", "print"})
AGY_TRANSPORT_ENV = "CONCILE_AGY_TRANSPORT"


def resolve_agy_transport(config: Mapping[str, Any], environ: Optional[Mapping[str, str]] = None) -> str:
    """`acp` or `stream-json` for an antigravity config; `auto` follows `AgyAdapter` for a real install.

    `auto` honours `CONCILE_AGY_TRANSPORT` (stream-json / stream_json / legacy / print, or acp) and
    otherwise prefers native `agy acp` — the same rule `AgyAdapter.__init__` applies without a fake binary.
    """
    transport = str(config.get("transport") or "auto")
    if transport != "auto":
        return transport
    raw = str((os.environ if environ is None else environ).get(AGY_TRANSPORT_ENV) or "").strip().lower()
    return "stream-json" if raw in _AGY_STREAM_JSON_ALIASES else "acp"


def _reject_unknown_keys(kind: str, config: Mapping[str, Any], allowed: Tuple[str, ...]) -> None:
    if not isinstance(config, Mapping):
        raise ValueError(f"{kind}: config must be a JSON object")
    unknown = sorted(str(k) for k in config if k not in allowed)
    if unknown:
        raise ValueError(f"{kind}: unknown config keys {unknown}")


# --------------------------------------------------------------------------- config schemas (3K)

# Field kinds of a driver config schema; the UI renders one control per kind (`ui/src/provider_panel.ts`).
CONFIG_FIELD_KINDS = ("text", "url", "ref", "select", "lines", "headers", "bool", "int", "context")
_KIND_CHECKS: Mapping[str, Any] = {
    "text": lambda v: isinstance(v, str),
    "url": lambda v: isinstance(v, str),
    "ref": lambda v: isinstance(v, str),
    "select": lambda v: isinstance(v, str),
    "lines": lambda v: isinstance(v, (list, tuple)) and all(isinstance(x, str) for x in v),
    "headers": lambda v: isinstance(v, Mapping) and all(isinstance(k, str) and isinstance(x, str) for k, x in v.items()),
    "context": lambda v: isinstance(v, Mapping),
    "bool": lambda v: isinstance(v, bool),
    "int": lambda v: isinstance(v, (int, float)) and not isinstance(v, bool),
}


@dataclass(frozen=True)
class ConfigField:
    """One field of a driver's declarative config schema (catalog `providerDrivers`, the UI form).

    The schema is the single source of the driver's config keys, and `DriverSpec.validate_config` enforces its
    structural part (known keys, kind, `required`, `enum`) on every config; richer rules (URL policy, secret
    references, ranges) stay in the driver's own validator. `label_key` / `help_key` are UI i18n keys.
    """

    name: str
    kind: str
    required: bool = False
    enum: Tuple[str, ...] = ()
    label_key: str = ""
    help_key: str = ""
    # Absent from a normalized config unless set: the driver default applies (the generic `retry` field).
    optional: bool = False

    def __post_init__(self) -> None:
        if self.kind not in CONFIG_FIELD_KINDS:
            raise ValueError(f"ConfigField {self.name}: kind must be one of {list(CONFIG_FIELD_KINDS)}")
        if bool(self.enum) != (self.kind == "select"):
            raise ValueError(f"ConfigField {self.name}: exactly the select fields declare an enum")

    def check(self, kind: str, value: Any) -> None:
        """Structural check of a normalized value; raises ValueError naming the field, never the value."""
        if not _KIND_CHECKS[self.kind](value):
            raise ValueError(f"{kind}: {self.name} has the wrong type (expected {self.kind})")
        if self.enum and value not in self.enum:
            raise ValueError(f"{kind}: {self.name} must be one of {list(self.enum)}")
        if self.required and value in ("", None):
            raise ValueError(f"{kind}: {self.name} is required")

    def to_json(self, default: Any) -> Dict[str, Any]:
        out: Dict[str, Any] = {"name": self.name, "kind": self.kind}
        if self.required:
            out["required"] = True
        if self.enum:
            out["enum"] = list(self.enum)
        if self.label_key:
            out["label_key"] = self.label_key
        if self.help_key:
            out["help_key"] = self.help_key
        if default not in (None, "", [], {}):
            out["default"] = default
        return out


def check_config_schema(kind: str, schema: Tuple[ConfigField, ...], config: Mapping[str, Any]) -> None:
    """Structural schema check of a complete normalized config (every non-optional key present, no other key)."""
    _reject_unknown_keys(kind, config, tuple(f.name for f in schema))
    for f in schema:
        if f.name not in config:
            if f.optional:
                continue
            raise ValueError(f"{kind}: config is missing `{f.name}`")
        f.check(kind, config[f.name])


# Generic per-instance retry override of every driver (plan 5D, `providers.retry`): `key=value` lines over the
# driver's `retry_default`; stored only when set, so configs without an override keep their exact shape.
CONTEXT_FIELD = ConfigField("context_profiles", "context", optional=True, label_key="instance.field.contextProfiles",
                            help_key="instance.help.contextProfiles")
RETRY_FIELD = ConfigField(RETRY_CONFIG_KEY, "lines", optional=True, label_key="instance.field.retry",
                          help_key="instance.help.retry")

# Driver defaults. A CLI retries its own transport errors and its usage limits reset in hours, so the turn
# engine does not retry it again unless an instance enables it (`max_attempts`); an HTTP endpoint gets the
# usual bounded backoff for 429 / 5xx / network errors (only failures its driver marks `retryable`).
CLI_RETRY_DEFAULT = RetryPolicy(max_attempts=1)
HTTP_RETRY_DEFAULT = RetryPolicy(max_attempts=3, base_delay_s=2.0, max_delay_s=60.0, jitter=0.2)


class DriverSpec:
    """Declarative part of a driver. Subclasses set the class attributes and may override the hooks."""

    kind: str = ""
    label: str = ""
    multi_instance: bool = False
    # The legacy adapter of the driver applies a per-instance env overlay (`child_seat_env(driver, overlay)`).
    # Drivers without it accept no `env` entries: an overlay they would silently ignore is rejected.
    env_overlay: bool = False
    credential_env: FrozenSet[str] = frozenset()
    # Declarative config schema: the single source of the config keys (`config_keys`) and of the UI form. Every
    # driver's schema ends with the generic optional `RETRY_FIELD`.
    config_schema: Tuple[ConfigField, ...] = (RETRY_FIELD,)
    retry_default: RetryPolicy = CLI_RETRY_DEFAULT

    @property
    def config_keys(self) -> Tuple[str, ...]:
        return tuple(f.name for f in self.config_schema)

    def default_config(self) -> Dict[str, Any]:
        return {}

    def validate_config(self, config: Mapping[str, Any]) -> Dict[str, Any]:
        """The normalized config: the driver's own keys (`validate_driver_config`) plus a set `retry` override."""
        _reject_unknown_keys(self.kind, config, self.config_keys)
        out = self.validate_driver_config({k: v for k, v in config.items() if k != RETRY_CONFIG_KEY})
        retry = normalize_retry_lines(self.kind, config.get(RETRY_CONFIG_KEY, []), self.retry_default)
        if retry:
            out[RETRY_CONFIG_KEY] = retry
        check_config_schema(self.kind, self.config_schema, out)
        return out

    def validate_driver_config(self, config: Mapping[str, Any]) -> Dict[str, Any]:
        """Hook: normalize the driver's own keys (`config` has no `retry`); raise ValueError."""
        return {**self.default_config(), **dict(config)}

    def retry_policy(self, config: Mapping[str, Any]) -> RetryPolicy:
        """The retry policy of an instance with the (validated) `config`."""
        return parse_retry_lines(self.kind, config.get(RETRY_CONFIG_KEY, []), self.retry_default)

    def describe(self) -> Dict[str, Any]:
        """Catalog entry of the driver (`providerDrivers`): what the instance editor needs, no capabilities."""
        defaults = self.default_config()
        return {"driver": self.kind, "label": self.label, "multi_instance": self.multi_instance,
                "env_overlay": self.env_overlay,
                "fields": [f.to_json(defaults.get(f.name)) for f in self.config_schema]}

    def capabilities(self, config: Mapping[str, Any]) -> Capabilities:
        raise NotImplementedError

    def credential_family(self, config: Mapping[str, Any]) -> str:
        """Key of `proc_utils.CREDENTIAL_ENV` whose names a child of this instance keeps ('' = none)."""
        return self.kind

    def compat_key(self, config: Mapping[str, Any]) -> str:
        """Key of `compat.json` that rates the CLI version ('' = not rated)."""
        return self.kind

    def adapter_id(self, config: Mapping[str, Any], instance_id: str) -> str:
        """The provider id the legacy adapter / policy resolver of this instance uses."""
        return self.kind

    def schedule_instance(self, config: Mapping[str, Any]) -> str:
        """Default instance whose CLI lists this instance's native schedules ('' = the instance itself)."""
        return ""


COMPACTION_STRATEGIES = ("hybrid", "provider_managed", "concile_managed")


def compaction_strategy(spec: InstanceSpec) -> str:
    """Only the Codex driver currently implements native-goal-aware preflight."""
    default = "hybrid" if spec.driver == "codex" else "concile_managed"
    return str(spec.config.get("compaction_strategy", default))


def _normalize_context_config(config: Mapping[str, Any], defaults: Mapping[str, Any]) -> Dict[str, Any]:
    """Keep existing built-in rows byte-compatible when clearing overrides."""
    out = {**defaults, **config}
    profiles = validate_context_profiles(out.pop("context_profiles", {}))
    if profiles:
        out["context_profiles"] = profiles
    if out["compaction_strategy"] == defaults["compaction_strategy"]:
        del out["compaction_strategy"]
    return out


class CodexDriver(DriverSpec):
    kind = "codex"
    label = "ChatGPT / Codex"
    credential_env = CODEX_CREDENTIAL_ENV
    config_schema = (
        ConfigField("compaction_strategy", "select", optional=True, enum=COMPACTION_STRATEGIES,
                    label_key="instance.field.compactionStrategy", help_key="instance.help.compactionStrategy"),
        CONTEXT_FIELD,
        RETRY_FIELD,
    )

    def default_config(self) -> Dict[str, Any]:
        return {"compaction_strategy": "hybrid"}

    def validate_driver_config(self, config: Mapping[str, Any]) -> Dict[str, Any]:
        return _normalize_context_config(config, self.default_config())

    def capabilities(self, config: Mapping[str, Any]) -> Capabilities:
        return Capabilities(
            transport="app-server",
            access_mode_options=_PICKER_WORKSPACE_WRITE,
            access_modes=_FULL_ACCESS_MODES,
            approval_bridge_modes=frozenset(),
            read_only_enforced=False,
            interrupt=True,
            emits_turn_started=True,
            mid_turn_steering="always",
            steer_via_prompt=False,
            warm_followup=True,
            runtime_requests=True,
            structured_interview="if_advertised",
            timeout_policy=TimeoutPolicy(idle_timeout=True, progress_deadline=True),
            background_activity=False,
            post_settle_continuation=False,
            fork_session=False,
            room_fork="immediate",
            session_commands=False,
            room_steer=True,
            durable_goal=True,
            native_goal='thread_api',
            native_compact=True,
            mcp_profile=True,
            attachments=True,
            usd_budget=False,
            native_schedules=False,
            active_context_compaction=False,
            structured_output=True,
            slash_payload=True,
            native_slash_expansion=False,
            seat_profiles=False,
            skill_discovery=True,
            agent_discovery=False,
            live_catalog=False,
        )


class ClaudeDriver(DriverSpec):
    kind = "claude"
    label = "Claude Code"
    credential_env = CLAUDE_CREDENTIAL_ENV

    def capabilities(self, config: Mapping[str, Any]) -> Capabilities:
        return Capabilities(
            transport="stream-json",
            access_mode_options=(
                AccessModeOption("read-only", "Plan (Read-Only)", "access.plan_ro"),
                AccessModeOption("workspace-edit", "Accept Edits", "access.accept_edits"),
                AccessModeOption("full-access", "Full Access", "access.full"),
            ),
            access_modes=frozenset({"read-only", "workspace-edit"}) | _FULL_ACCESS_MODES,
            approval_bridge_modes=frozenset({"workspace-edit"}),
            read_only_enforced=True,
            interrupt=True,
            emits_turn_started=False,
            mid_turn_steering="never",
            steer_via_prompt=False,
            warm_followup=False,
            runtime_requests=True,
            structured_interview="never",
            timeout_policy=TimeoutPolicy(idle_timeout=True, progress_deadline=True),
            background_activity=False,
            post_settle_continuation=False,
            fork_session=False,
            room_fork="on_next_turn",
            session_commands=False,
            room_steer=False,
            durable_goal=True,
            native_goal='slash_prompt',
            native_compact=False,
            mcp_profile=False,
            attachments=False,
            usd_budget=True,
            native_schedules=False,
            active_context_compaction=False,
            structured_output=True,
            slash_payload=False,
            native_slash_expansion=False,
            seat_profiles=False,
            skill_discovery=False,
            agent_discovery=False,
            live_catalog=False,
        )


class AntigravityDriver(DriverSpec):
    kind = "antigravity"
    label = "Antigravity (Gemini / Claude)"
    credential_env = ANTIGRAVITY_CREDENTIAL_ENV
    config_schema = (
        ConfigField("transport", "select", enum=AGY_TRANSPORTS, label_key="instance.field.transport",
                    help_key="instance.help.transport"),
        ConfigField("compaction_strategy", "select", optional=True, enum=("concile_managed", "provider_managed"),
                    label_key="instance.field.compactionStrategy", help_key="instance.help.compactionStrategy"),
        CONTEXT_FIELD,
        RETRY_FIELD,
    )

    def default_config(self) -> Dict[str, Any]:
        return {"transport": "auto", "compaction_strategy": "concile_managed"}

    def validate_driver_config(self, config: Mapping[str, Any]) -> Dict[str, Any]:
        return _normalize_context_config(config, self.default_config())

    def capabilities(self, config: Mapping[str, Any]) -> Capabilities:
        acp = resolve_agy_transport(config) == "acp"
        return Capabilities(
            transport="acp" if acp else "stream-json",
            access_mode_options=(
                AccessModeOption("read-only", "Read-Only", "access.ro"),
                AccessModeOption("workspace-edit", "Accept Edits", "access.accept_edits"),
                AccessModeOption("turbo", "Turbo Mode", "access.turbo"),
            ),
            access_modes=frozenset({"read-only"}) | _FULL_ACCESS_MODES,
            approval_bridge_modes=frozenset(),
            read_only_enforced=True,
            interrupt=True,
            emits_turn_started=False,
            mid_turn_steering="always" if acp else "never",
            steer_via_prompt=acp,
            warm_followup=True,
            runtime_requests=acp,
            structured_interview="never",
            timeout_policy=TimeoutPolicy(idle_timeout=True, progress_deadline=True),
            background_activity=not acp,
            post_settle_continuation=acp,
            fork_session=acp,
            room_fork="none",
            session_commands=False,
            room_steer=False,
            durable_goal=True,
            native_goal='none',
            # Only `agy acp` handles `/compact` as a command (empty reply, same session). On stream-json the prompt
            # reaches the model as a regular message, even with `allow_slash_commands` and the `--print=` framing
            # (agy 1.5.25, verified with real turns): the model writes a summary, agy's stored context stays.
            native_compact=acp,
            mcp_profile=True,
            attachments=False,
            usd_budget=False,
            native_schedules=False,
            active_context_compaction=acp,  # qualifies the native auto-compaction above
            structured_output=False,
            slash_payload=False,
            native_slash_expansion=True,
            seat_profiles=False,
            skill_discovery=False,
            agent_discovery=True,
            live_catalog=False,
        )


class HermesDriver(DriverSpec):
    kind = "hermes"
    label = "Hermes Agent"
    credential_env = HERMES_CREDENTIAL_ENV

    def capabilities(self, config: Mapping[str, Any]) -> Capabilities:
        return Capabilities(
            transport="oneshot",
            access_mode_options=PICKER_UNENFORCED,
            access_modes=_FULL_ACCESS_MODES,
            approval_bridge_modes=frozenset(),
            read_only_enforced=False,
            interrupt=True,
            emits_turn_started=False,
            mid_turn_steering="never",
            steer_via_prompt=False,
            warm_followup=False,
            runtime_requests=False,
            structured_interview="never",
            timeout_policy=TimeoutPolicy(idle_timeout=True, progress_deadline=True),
            background_activity=False,
            post_settle_continuation=False,
            fork_session=False,
            room_fork="none",
            session_commands=False,
            room_steer=False,
            durable_goal=False,
            native_goal='none',
            native_compact=False,
            mcp_profile=False,
            attachments=False,
            usd_budget=False,
            native_schedules=True,
            active_context_compaction=False,
            structured_output=False,
            slash_payload=False,
            native_slash_expansion=False,
            seat_profiles=True,
            skill_discovery=False,
            agent_discovery=False,
            live_catalog=True,
        )


class PiDriver(DriverSpec):
    kind = "pi"
    label = "Pi Coding Agent (RPC)"
    multi_instance = True
    env_overlay = True
    credential_env = PI_CREDENTIAL_ENV

    def capabilities(self, config: Mapping[str, Any]) -> Capabilities:
        return Capabilities(
            transport="rpc",
            access_mode_options=_PICKER_WORKSPACE_WRITE,
            access_modes=frozenset({"read-only"}) | _FULL_ACCESS_MODES,
            approval_bridge_modes=frozenset(),
            read_only_enforced=True,
            interrupt=True,
            emits_turn_started=False,
            mid_turn_steering="always",
            steer_via_prompt=False,
            warm_followup=True,
            runtime_requests=False,
            structured_interview="never",
            timeout_policy=TimeoutPolicy(idle_timeout=True, progress_deadline=True),
            background_activity=False,
            post_settle_continuation=False,
            fork_session=False,
            room_fork="none",
            session_commands=False,
            room_steer=False,
            durable_goal=False,
            native_goal='none',
            native_compact=False,
            mcp_profile=False,
            attachments=False,
            usd_budget=False,
            native_schedules=False,
            active_context_compaction=False,
            structured_output=False,
            slash_payload=False,
            native_slash_expansion=False,
            seat_profiles=False,
            skill_discovery=False,
            agent_discovery=False,
            live_catalog=False,
        )


# The ACP agents' per-flavor data and runtime hooks live in `providers.acp.flavors` (task 3F); their
# credential sets stay here with the other drivers' sets.
ACP_FLAVORS: Mapping[str, AcpFlavor] = build_acp_flavors(OPENCODE_CREDENTIAL_ENV)

_MAX_ARGS = 64
_MAX_ARG_CHARS = 4096


def _clean_arg(kind: str, field_name: str, value: Any) -> str:
    if not isinstance(value, str) or not value or len(value) > _MAX_ARG_CHARS or "\x00" in value or "\n" in value:
        raise ValueError(f"{kind}: {field_name} entries must be non-empty single-line strings")
    return value


class AcpDriver(DriverSpec):
    kind = "acp"
    label = "ACP Agent"
    multi_instance = True
    env_overlay = True
    config_schema = (
        ConfigField("flavor", "select", required=True,
                    enum=(GENERIC_FLAVOR, *(f for f in ACP_FLAVORS if f != GENERIC_FLAVOR)),
                    label_key="instance.field.flavor", help_key="instance.help.flavor"),
        ConfigField("command", "text", label_key="instance.field.command", help_key="instance.help.command"),
        ConfigField("args", "lines", label_key="instance.field.args"),
        RETRY_FIELD,
    )

    def default_config(self) -> Dict[str, Any]:
        return {"flavor": GENERIC_FLAVOR, "command": "", "args": []}

    def validate_driver_config(self, config: Mapping[str, Any]) -> Dict[str, Any]:
        out = super().validate_driver_config(config)
        check_config_schema(self.kind, self.config_schema, out)
        command = out["command"]
        if command != "":
            command = _clean_arg(self.kind, "command", command)
        args = out["args"]
        if len(args) > _MAX_ARGS:  # the schema check made it a list of strings
            raise ValueError(f"acp: args must be a list of at most {_MAX_ARGS} strings")
        args = [_clean_arg(self.kind, "args", a) for a in args]
        if args and not command:
            raise ValueError("acp: args need a command")
        if out["flavor"] == GENERIC_FLAVOR and not command:
            raise ValueError("acp: the generic flavor needs a command")
        return {"flavor": out["flavor"], "command": command, "args": args}

    @staticmethod
    def flavor(config: Mapping[str, Any]) -> AcpFlavor:
        return ACP_FLAVORS[str(config.get("flavor") or GENERIC_FLAVOR)]

    def capabilities(self, config: Mapping[str, Any]) -> Capabilities:
        flavor = self.flavor(config)
        return Capabilities(
            transport="acp",
            access_mode_options=_PICKER_ACCEPT_EDITS,
            access_modes=_FULL_ACCESS_MODES,
            approval_bridge_modes=frozenset(),
            read_only_enforced=False,
            interrupt=True,
            emits_turn_started=False,
            mid_turn_steering=flavor.mid_turn_steering,
            steer_via_prompt=flavor.steer_via_prompt,
            warm_followup=True,
            runtime_requests=True,
            structured_interview="never",
            timeout_policy=TimeoutPolicy(idle_timeout=True, progress_deadline=True),
            background_activity=False,
            post_settle_continuation=flavor.post_settle_continuation,
            fork_session=False,
            room_fork="none",
            session_commands=True,
            room_steer=False,
            durable_goal=False,
            native_goal='none',
            native_compact=False,
            mcp_profile=False,
            attachments=False,
            usd_budget=False,
            native_schedules=flavor.native_schedules,
            active_context_compaction=False,
            structured_output=False,
            slash_payload=False,
            native_slash_expansion=False,
            seat_profiles=False,
            skill_discovery=False,
            agent_discovery=False,
            live_catalog=flavor.live_catalog,
        )

    def credential_family(self, config: Mapping[str, Any]) -> str:
        return self.flavor(config).credential_family

    def compat_key(self, config: Mapping[str, Any]) -> str:
        return self.flavor(config).compat_key

    def adapter_id(self, config: Mapping[str, Any], instance_id: str) -> str:
        return self.flavor(config).adapter_id or instance_id

    def schedule_instance(self, config: Mapping[str, Any]) -> str:
        return self.flavor(config).schedule_instance


class OpenAIHttpDriverSpec(DriverSpec):
    """OpenAI-compatible chat-completions endpoint (task 3H): stateless, tool-less, read-only by construction.

    No child process, so no credential family and no env overlay: the API key is a secret reference in the
    config (`openai_http.config`), resolved when the instance is bound.
    """

    kind = openai_http_config.DRIVER_KIND
    label = "OpenAI-compatible HTTP"
    multi_instance = True
    config_schema = (*(ConfigField(**field) for field in openai_http_config.CONFIG_SCHEMA), RETRY_FIELD)
    retry_default = HTTP_RETRY_DEFAULT

    def default_config(self) -> Dict[str, Any]:
        return openai_http_config.default_config()

    def validate_driver_config(self, config: Mapping[str, Any]) -> Dict[str, Any]:
        return openai_http_config.validate_config(config)

    def capabilities(self, config: Mapping[str, Any]) -> Capabilities:
        return Capabilities(
            transport="http-sse",
            access_mode_options=(AccessModeOption("read-only", "Read-Only", "access.ro"),),
            access_modes=frozenset({"read-only"}),  # no tools: the endpoint never touches the workspace
            approval_bridge_modes=frozenset(),
            read_only_enforced=True,
            interrupt=True,  # closes the HTTP connection
            emits_turn_started=False,
            mid_turn_steering="never",
            steer_via_prompt=False,
            warm_followup=False,
            runtime_requests=False,
            structured_interview="never",
            timeout_policy=TimeoutPolicy(idle_timeout=True, progress_deadline=True),
            background_activity=False,
            post_settle_continuation=False,
            fork_session=False,
            room_fork="none",
            session_commands=False,
            room_steer=False,
            durable_goal=False,
            native_goal='none',
            native_compact=False,
            mcp_profile=False,
            attachments=False,
            usd_budget=False,
            native_schedules=False,
            active_context_compaction=False,
            structured_output=False,
            slash_payload=False,
            native_slash_expansion=False,
            seat_profiles=False,
            skill_discovery=False,
            agent_discovery=False,
            live_catalog=False,
        )

    def credential_family(self, config: Mapping[str, Any]) -> str:
        return ""

    def compat_key(self, config: Mapping[str, Any]) -> str:
        return ""


DRIVER_SPECS: Mapping[str, DriverSpec] = {
    spec.kind: spec
    for spec in (CodexDriver(), ClaudeDriver(), AntigravityDriver(), PiDriver(), HermesDriver(), AcpDriver(),
                 OpenAIHttpDriverSpec())
}


def driver_catalog() -> List[Dict[str, Any]]:
    """Every driver's editor description (`DriverSpec.describe`), in registration order (catalog `providerDrivers`)."""
    return [spec.describe() for spec in DRIVER_SPECS.values()]

# --------------------------------------------------------------------------- default instances


@dataclass(frozen=True)
class DefaultInstance:
    instance_id: str  # == the legacy provider id of `seat.provider`
    driver: str
    label: str
    config: Mapping[str, Any]


DEFAULT_INSTANCES: Tuple[DefaultInstance, ...] = (
    DefaultInstance("antigravity", "antigravity", "Antigravity (Gemini / Claude)", {"transport": "auto"}),
    DefaultInstance("codex", "codex", "ChatGPT / Codex", {}),
    DefaultInstance("claude", "claude", "Claude Code", {}),
    DefaultInstance("hermes", "hermes", "Hermes Agent", {}),
    DefaultInstance("opencode", "acp", "OpenCode (ACP)", {"flavor": "opencode", "command": "", "args": []}),
    DefaultInstance("pi", "pi", "Pi Coding Agent (RPC)", {}),
    DefaultInstance("acp", "acp", "ACP Agent", {"flavor": "agy", "command": "", "args": []}),
    DefaultInstance("hermes_acp", "acp", "Hermes (ACP)", {"flavor": "hermes", "command": "", "args": []}),
)
DEFAULT_INSTANCE_BY_ID: Mapping[str, DefaultInstance] = {d.instance_id: d for d in DEFAULT_INSTANCES}

# Drivers without a default instance: a seat names one of their stored instances as `instance` and the driver
# kind as `provider` (plan A.1: `seat.provider` = driver). Every other `seat.provider` is a default instance id.
INSTANCE_ONLY_DRIVERS: FrozenSet[str] = frozenset(
    kind for kind in DRIVER_SPECS if not any(d.driver == kind for d in DEFAULT_INSTANCES))

# Ids that name an existing instance under another name: `agy` (mention/driver alias of antigravity) and
# `agy_acp` (the ACP adapter preset behind the `acp` instance, also used by AgyAdapter's embedded client).
INSTANCE_ALIASES: Mapping[str, str] = {"agy": "antigravity", "agy_acp": "acp"}

# `@mention` words that name a provider without being a seat handle (orchestrator_common.parse_mentions).
MENTION_ALIASES: Mapping[str, str] = {"agy": "antigravity", "gemini": "antigravity", "gpt": "codex",
                                      "chatgpt": "codex", "openai": "codex"}

# Orchestrator attribute (and constructor keyword) holding the adapter of each default instance, in
# construction order. Legacy API of `ConcileOrchestrator(agy=..., codex=..., ...)` until 3J's SessionPool.
LEGACY_ADAPTER_ATTRS: Mapping[str, str] = {
    "antigravity": "agy",
    "codex": "codex",
    "claude": "claude",
    "hermes": "hermes",
    "opencode": "opencode",
    "pi": "pi",
    "acp": "acp",
    "hermes_acp": "hermes_acp",
}

# Legacy dispatch action name of room-level live steering (alias of `steer_seat`, UI wire name).
ROOM_STEER_DISPATCH_ACTION = "steer_codex"

# Mutating-send method of a one-shot CLI resume (`codex exec resume`): it continues the fenced session, so the
# turn engine requires the session lease and journals the send before it happens.
EXEC_RESUME_SEND_METHOD = "codex/exec"

# `seat_sessions.transport` of a seat whose first turn forks the parent session (`room_fork == "on_next_turn"`).
ROOM_FORK_PENDING_TRANSPORT = "claude_fork_pending"

_INSTANCE_ID_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,47}")


def is_valid_instance_id(value: Any) -> bool:
    """`[a-z0-9][a-z0-9_-]{0,47}` (plan A.2)."""
    return isinstance(value, str) and _INSTANCE_ID_RE.fullmatch(value) is not None


def resolve_instance_id(name: str) -> str:
    """Map a legacy provider id or alias to its instance id (unknown names are returned unchanged)."""
    key = str(name or "").strip().lower()
    return INSTANCE_ALIASES.get(key, key)


def default_capabilities(name: str) -> Optional[Capabilities]:
    """Capabilities of the default instance `name` (legacy provider id or alias); None for other ids.

    Adapter-free (for the low-level modules `slash_commands` and `autopilot`); the antigravity transport
    follows `resolve_agy_transport`.
    """
    return _default_capabilities(resolve_instance_id(name), os.environ.get(AGY_TRANSPORT_ENV) or "")


@functools.lru_cache(maxsize=None)
def _default_capabilities(instance_id: str, agy_transport_env: str) -> Optional[Capabilities]:
    """`default_capabilities`, cached: a built-in config's capabilities depend only on it and on the
    `AGY_TRANSPORT_ENV` value (`resolve_agy_transport`), which is part of the key; `Capabilities` is frozen."""
    default = DEFAULT_INSTANCE_BY_ID.get(instance_id)
    if default is None:
        return None
    return DRIVER_SPECS[default.driver].capabilities(default.config)


# --------------------------------------------------------------------------- credential table (proc_utils)


def credential_table() -> Dict[str, FrozenSet[str]]:
    """Credential family -> declared names, from the drivers and the ACP flavors with their own CLI family."""
    table: Dict[str, FrozenSet[str]] = {}
    for spec in DRIVER_SPECS.values():
        if spec.credential_env:
            table[spec.kind] = spec.credential_env
    for flavor in ACP_FLAVORS.values():
        if flavor.credential_env:
            table[flavor.credential_family] = flavor.credential_env
    return table


def credential_aliases() -> Dict[str, str]:
    """Provider/adapter ids whose child processes run another family's CLI (`hermes_acp` -> `hermes`, ...)."""
    family_by_instance = {
        d.instance_id: DRIVER_SPECS[d.driver].credential_family(d.config) for d in DEFAULT_INSTANCES
    }
    aliases = {iid: fam for iid, fam in family_by_instance.items() if fam and fam != iid}
    for alias, iid in INSTANCE_ALIASES.items():
        family = family_by_instance[iid]
        if family and family != alias:
            aliases[alias] = family
    return aliases
