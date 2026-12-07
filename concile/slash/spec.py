"""Types of the slash-command registry: the command spec, the parsed arguments and the handler context.

Low-level and side-effect free: imported by `concile.slash_commands` (parser, catalog, validator) and the domain
modules. A handler's collaborators arrive through `SlashDeps` (typed `Any`: naming the service ports here would
make the low-level parser import the control plane).
"""

from __future__ import annotations

import functools
import re
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from concile.providers import slash_modes

# One `@mention` token (leading seat mentions of a command, and mentions inside its argument).
MENTION_TOKEN_RE = re.compile(r"@([A-Za-z0-9\u4e00-\u9fff][A-Za-z0-9\u4e00-\u9fff._-]{0,63})")


@dataclass(frozen=True)
class SlashArgs:
    """What a command's parser makes of the text after `/name` (the fields of `ParsedSlashCommand`)."""

    arg: str
    action: str = "run"
    subcommand: str = ""
    escaped: bool = False
    budget: Dict[str, Any] = field(default_factory=dict)
    params: Dict[str, Any] = field(default_factory=dict)
    error: str = ""


def run_args(_name: str, arg: str) -> SlashArgs:
    """The default parser: the whole argument is the command's text (`action="run"`)."""
    return SlashArgs(arg=arg)


def named_action(name: str, arg: str) -> SlashArgs:
    """A Concile command whose action is its own name (`/diff`, `/model <value>`, ...)."""
    return SlashArgs(arg=arg, action=name)


def invalid(error: str, *, subcommand: str = "", arg: str = "") -> SlashArgs:
    return SlashArgs(arg=arg, action="invalid", subcommand=subcommand, error=error)


Parser = Callable[[str, str], SlashArgs]


def subcommand_parser(subcommands: Tuple[str, ...], default: str, expected: str) -> Parser:
    """A parser for `/name [<subcommand> [rest]]`: the subcommand (lower-cased, `default` when absent) becomes the
    action, `rest` the argument; an unknown one is a syntax error that lists `expected`."""
    def parse(name: str, arg: str) -> SlashArgs:
        parts = arg.split(None, 1) if arg else []
        sub = parts[0].lower() if parts else default
        if sub not in subcommands:
            return invalid(f"Unknown `/{name}` subcommand `{sub}`. Expected: {expected}.", arg=arg)
        return SlashArgs(arg=parts[1].strip() if len(parts) > 1 else "", action=sub, subcommand=sub)

    return parse


@dataclass(frozen=True)
class SlashDeps:
    """The collaborators of the Concile handlers, wired once by `SlashService` (its injected ports)."""

    log: Any
    ledger: Any
    worktrees: Any
    workflows: Any
    scheduler: Any
    attachments: Any
    instances: Any  # services.ports.Instances
    scopes: Any  # services.ports.SeatScopes
    steering: Any  # services.ports.Steering


@dataclass
class SlashContext:
    """One Concile-answered command: the room, its validated targets, the parsed command and the collaborators."""

    room: Dict[str, Any]
    targets: List[Dict[str, Any]]
    parsed: Any  # slash_commands.ParsedSlashCommand
    locale: str
    deps: SlashDeps
    explicit_targets: Optional[Sequence[str]] = None

    @property
    def room_id(self) -> str:
        return self.room["room_id"]

    @property
    def workspace(self) -> str:
        return str(self.room.get("workspace_path") or "")

    @property
    def arg(self) -> str:
        return str(self.parsed.arg or "").strip()

    @property
    def target_handles(self) -> List[str]:
        return [c["handle"] for c in self.targets]

    def note(self, content: str, *, meta: Optional[Dict[str, Any]] = None,
             extra: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Answer with a user-authored system note in the room (the reply of most Concile commands)."""
        handles = self.target_handles
        ev = self.deps.log.append_event(self.room_id, author_seat="user", kind="system_note", content=content,
                                        target_seats=handles, metadata={"slash": self.parsed.name, **(meta or {})})
        return {"run_id": "", "round_id": "", "room_id": self.room_id, "targets": handles,
                "question_event_id": ev["event_id"], "run": None, **(extra or {})}


Handler = Callable[[SlashContext], Optional[Dict[str, Any]]]


@functools.lru_cache(maxsize=None)
def _shared_modes(name: str) -> Mapping[str, str]:
    return MappingProxyType(slash_modes.share_acp_modes(slash_modes.PROVIDER_MODES[name]))


@dataclass(frozen=True)
class SlashCommandSpec:
    """One built-in command (or catalog sub-entry such as `goal status` / `plan on`).

    * `name`: the catalog key; `aliases` are further keys that resolve to this spec.
    * `help`: locale -> {`usage`, `description`, `badges`} (catalog and palette text), `insert`: palette insert.
    * `parser`: `(name, arg) -> SlashArgs` for a top-level command word (sub-entries are reached through
      `registry.catalog_key`); `handler`: answers the command without a provider turn (`execution_kind`
      `concile`), None for a command that runs as a provider turn or is answered by the turn engine (`/goal`).
    * `mandate`: the prompt preamble a seat gets when the command runs as a prompt template.
    * gates: `is_control` (never a prompt-template fallback), `requires_single_seat`, `native_only` (every
      target must run it natively), `requires_worktrees` with its `ungated_subcommands` (run even when the gate
      is closed), `default_subcommand`, `long_horizon` (extended turn timeout).
    * per seat: `provider_modes` (provider id -> kind, `providers.slash_modes.PROVIDER_MODES` with the shared ACP
      modes) and `required_capability` (`NATIVE_REQUIRES`); `seat_kind` resolves both for one instance.
    """

    name: str
    family: str
    execution_kind: str
    insert: str
    help: Mapping[str, Mapping[str, Any]]
    is_control: bool = False
    requires_single_seat: bool = False
    required_access: str = "any"
    native_ui_hint: str = ""
    aliases: Tuple[str, ...] = ()
    parser: Parser = run_args
    handler: Optional[Handler] = None
    mandate: str = ""
    native_only: bool = False
    requires_worktrees: bool = False
    ungated_subcommands: Tuple[str, ...] = ()
    default_subcommand: str = ""
    long_horizon: bool = False
    origin: str = "builtin"

    @property
    def provider_modes(self) -> Mapping[str, str]:
        """Provider id -> execution kind (the ACP transports share OpenCode's Concile/template modes), read-only."""
        return _shared_modes(self.name)

    @property
    def required_capability(self) -> Optional[Tuple[str, str]]:
        """(capability, fallback kind) a provider's `native` mode needs on the instance, None when ungated."""
        return slash_modes.NATIVE_REQUIRES.get(self.name)

    def seat_kind(self, provider: str, caps: Any) -> Optional[str]:
        """How the command runs on a seat of `provider` whose instance has `caps` (None: unsupported)."""
        return slash_modes.resolve_mode(self.name, self.provider_modes.get(provider), caps)

    def gate_open(self, subcommand: str, *, worktrees_enabled: bool) -> bool:
        """Whether the command's feature gate admits `subcommand` (`ungated_subcommands` always run)."""
        return (not self.requires_worktrees or worktrees_enabled
                or (subcommand or self.default_subcommand) in self.ungated_subcommands)

    def is_ungated(self, subcommand: str) -> bool:
        return (subcommand or self.default_subcommand) in self.ungated_subcommands
