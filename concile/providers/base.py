"""Provider contract (plan v1.1 Anhang A.3, docs/T3CODE_PROVIDER_PATTERNS.md §3.1/§3.2): typed capabilities,
turn input, the event stream, `ProviderFailure`, instance specs, the driver / seat-session protocols and
`run_turn`, the turn engine's blocking consumer of one seat-session turn (`TurnCallbacks`).

Stdlib only and free of other `concile` modules except the leaves `providers.timeouts` and `providers.usage`,
so every layer can import it. Classification lives in `providers.failure`, normalization in `providers.usage`.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import (
    Any,
    Callable,
    Dict,
    FrozenSet,
    List,
    Mapping,
    Optional,
    Protocol,
    Tuple,
    Union,
)

from concile.log import get_logger
from concile.providers.timeouts import TimeoutPolicy
from concile.providers.usage import Usage

logger = get_logger(__name__)

__all__ = [
    "FAILURE_CLASSES",
    "GOAL_MODES",
    "MAX_FAILURE_MESSAGE",
    "NEGOTIABLE_VALUES",
    "ROOM_FORK_VALUES",
    "AccessModeOption",
    "Capabilities",
    "ContextDelivered",
    "EnvEntry",
    "InstanceSpec",
    "ModelInfo",
    "ProbeResult",
    "ProviderDriver",
    "ProviderEvent",
    "ProviderFailure",
    "QuietActivity",
    "RuntimeRequest",
    "RuntimeRequestResolved",
    "SeatRef",
    "SeatSession",
    "SessionBound",
    "SteerUnavailable",
    "SteerUnsupported",
    "SteerUpdated",
    "TextSnapshot",
    "TimeoutPolicy",
    "ToolActivity",
    "TurnCallbacks",
    "TurnInput",
    "TurnStarted",
    "TurnTerminal",
    "Usage",
    "UsageReport",
    "resolve_negotiable",
    "run_turn",
]

# How a capability that the agent negotiates at runtime (e.g. in the ACP `initialize` result) resolves:
#   always           supported, nothing to negotiate
#   never            not supported
#   if_advertised    supported only when the runtime capabilities report it (fail closed when unknown)
#   unless_declined  supported unless the runtime capabilities explicitly report it as unsupported
NEGOTIABLE_VALUES: FrozenSet[str] = frozenset({"always", "never", "if_advertised", "unless_declined"})

# How `/fork` carries a seat's provider session into the forked room:
#   immediate     a native thread fork right away (Codex `thread/fork`)
#   on_next_turn  the first turn in the forked room forks the parent session (Claude `--fork-session`)
#   none          history only; the forked seat starts a new provider session
ROOM_FORK_VALUES: FrozenSet[str] = frozenset({"immediate", "on_next_turn", "none"})

# How the provider itself keeps a durable `/goal` (Concile's goal ledger is used in every mode):
#   thread_api    native thread-bound goals with set/get/clear calls (Codex `thread/goal/*`)
#   slash_prompt  the CLI's own `/goal <objective>` prompt command (Claude Code)
#   none          the provider keeps no native goal state
GOAL_MODES: FrozenSet[str] = frozenset({"thread_api", "slash_prompt", "none"})


def resolve_negotiable(value: str, advertised: Any, key: str) -> bool:
    """Resolve a negotiable capability against the runtime capability mapping `advertised`.

    `advertised` is what the live adapter reports (`adapter.capabilities()`), or None when that is not
    available. Mirrors the orchestrator's existing checks: `unless_declined` only turns off when the
    mapping contains `key` with a falsy value; `if_advertised` only turns on with a truthy `key`.
    """
    if value == "always":
        return True
    if value == "never":
        return False
    if value == "if_advertised":
        return isinstance(advertised, Mapping) and bool(advertised.get(key))
    if value == "unless_declined":
        return not isinstance(advertised, Mapping) or key not in advertised or bool(advertised.get(key))
    raise ValueError(f"unknown negotiable capability value: {value!r}")


@dataclass(frozen=True)
class AccessModeOption:
    """One entry of the access-mode picker (id + display label + i18n key of the label), in catalog order."""

    id: str
    label: str
    label_key: str = ""  # `concile.i18n` key of the localized label


@dataclass(frozen=True)
class Capabilities:
    """Everything the orchestrator may ask about an instance, declared up front (no `getattr` probing).

    A capability left enabled that fails at runtime is a bug. Negotiated capabilities use the
    `NEGOTIABLE_VALUES` vocabulary and are resolved with `resolve_negotiable`.
    """

    # Wire transport of the instance: app-server | stream-json | acp | rpc | oneshot.
    transport: str
    # Access ------------------------------------------------------------------------------------
    access_mode_options: Tuple[AccessModeOption, ...]  # picker entries, incl. ones shown as unavailable
    access_modes: FrozenSet[str]  # configured modes the provider enforces natively (with the approval bridge on)
    approval_bridge_modes: FrozenSet[str]  # subset of `access_modes` that needs the interactive approval bridge
    read_only_enforced: bool  # `read-only` is enforced AND blocks file writes (prerequisite of the `/btw` sidecar)
    # Turns -------------------------------------------------------------------------------------
    interrupt: bool
    emits_turn_started: bool  # a provider turn id is reported (`TurnStarted`) before output
    mid_turn_steering: str  # negotiable
    steer_via_prompt: bool  # steering sends a fresh prompt that becomes the active one (agy ACP >= 1.5)
    warm_followup: bool  # follow-up turns reuse a live provider process/session
    runtime_requests: bool  # approvals / user-input requests are bridged (`RuntimeRequest`)
    structured_interview: str  # negotiable (Codex `item/tool/requestUserInput`)
    timeout_policy: TimeoutPolicy
    background_activity: bool  # background work reported by the provider extends the progress deadline
    post_settle_continuation: bool  # the agent may answer again after its turn settled (continuation turns)
    # Sessions ----------------------------------------------------------------------------------
    fork_session: bool  # ephemeral fork of the live session for `/btw`
    room_fork: str  # one of ROOM_FORK_VALUES
    session_commands: bool  # the agent advertises its own slash commands per session (ACP available_commands)
    room_steer: bool  # room-level live steering that resolves the active seat itself (Codex `steer_room`)
    # Features ----------------------------------------------------------------------------------
    durable_goal: bool  # `/goal` runs with the durable goal ledger
    native_goal: str  # one of GOAL_MODES
    native_compact: bool  # verified native context compaction (Auto-Compact)
    active_context_compaction: bool  # can use last_turn_input_tokens when a native window is unavailable
    mcp_profile: bool  # honours the room's lean/full MCP profile
    attachments: bool  # accepts file attachments as native inputs
    usd_budget: bool  # enforces a USD budget per turn
    native_schedules: bool  # exposes provider-native schedules to the scheduler inventory
    structured_output: bool  # constrains the final answer with a JSON schema (workflow steps)
    slash_payload: bool  # takes slash commands as a structured payload (native `/review`, skills, `/compact`)
    native_slash_expansion: bool  # the CLI expands its own slash commands found in the prompt text
    seat_profiles: bool  # a seat selects a native profile of the CLI (`seat.profile`, catalog `profiles`)
    skill_discovery: bool  # lists native skills of a workspace (`list_skills`)
    agent_discovery: bool  # lists native subagents (`list_agents`)
    live_catalog: bool  # the model catalog follows a cheap file/runtime signature instead of a CLI listing

    def __post_init__(self) -> None:
        for name in ("mid_turn_steering", "structured_interview"):
            if getattr(self, name) not in NEGOTIABLE_VALUES:
                raise ValueError(f"Capabilities.{name} must be one of {sorted(NEGOTIABLE_VALUES)}")
        if self.room_fork not in ROOM_FORK_VALUES:
            raise ValueError(f"Capabilities.room_fork must be one of {sorted(ROOM_FORK_VALUES)}")
        if self.native_goal not in GOAL_MODES:
            raise ValueError(f"Capabilities.native_goal must be one of {sorted(GOAL_MODES)}")
        if self.native_goal != "none" and not self.durable_goal:
            raise ValueError("Capabilities.native_goal needs durable_goal")
        if not self.approval_bridge_modes <= self.access_modes:
            raise ValueError("Capabilities.approval_bridge_modes must be a subset of access_modes")

    def enforced_access_modes(self, *, approval_bridge_enabled: bool) -> FrozenSet[str]:
        """The configured access modes that run natively enforced with the given approval-bridge state."""
        if approval_bridge_enabled:
            return self.access_modes
        return self.access_modes - self.approval_bridge_modes

    def access_mode_or_read_only(self, access_mode: str, *, approval_bridge_enabled: bool) -> str:
        """Rule A.3/4: a stored mode the instance does not enforce falls back to `read-only` (fail closed)."""
        mode = str(access_mode or "").strip().lower()
        return mode if mode in self.enforced_access_modes(approval_bridge_enabled=approval_bridge_enabled) else "read-only"


# --------------------------------------------------------------------------- instances


@dataclass(frozen=True)
class EnvEntry:
    """One environment overlay entry of an instance: a literal `value` or a secret reference `ref`."""

    name: str
    value: Optional[str] = field(default=None, repr=False)
    ref: Optional[str] = None

    def to_json(self) -> Dict[str, str]:
        return {"name": self.name, "ref": self.ref} if self.ref is not None else {"name": self.name, "value": self.value or ""}


@dataclass(frozen=True)
class InstanceSpec:
    """A validated row of `provider_instances` (see `providers.instances`)."""

    instance_id: str
    driver: str
    label: str
    config: Mapping[str, Any] = field(default_factory=dict)
    env: Tuple[EnvEntry, ...] = ()
    enabled: bool = True
    created_at: float = 0.0
    updated_at: float = 0.0


@dataclass(frozen=True)
class SeatRef:
    room_id: str
    seat: str


@dataclass(frozen=True)
class ProbeResult:
    """Passive health probe (binary + `--version`, never a session)."""

    status: str  # ready | unavailable | unsupported_version
    version: Optional[str]
    reason: str = ""  # curated and redacted


@dataclass(frozen=True)
class ModelInfo:
    id: str
    label: str
    details: Mapping[str, Any] = field(default_factory=dict)  # the adapter's catalog entry (efforts, defaults, ...)


# --------------------------------------------------------------------------- failures

MAX_FAILURE_MESSAGE = 4096

# usage_limit      quota / rate limit (HTTP 429, "usage limit", ...): retry after `reset_at`
# timeout          total or idle deadline expired (`TurnTimeoutError`)
# session_lost     the provider confirmed the resumed session does not exist (`SessionResumeError`)
# access_blocked   the access policy refused the turn before it started (`PermissionError`)
# outcome_unknown  the turn may have had effects (`TurnExecutionError(outcome_unknown=True)`)
# provider_error   anything else the provider or its CLI reported
FAILURE_CLASSES: FrozenSet[str] = frozenset({"usage_limit", "timeout", "session_lost", "access_blocked",
                                             "outcome_unknown", "provider_error"})


@dataclass(frozen=True)
class ProviderFailure:
    """Rule A.3/6: every provider error becomes one classified failure (see `providers.failure`)."""

    cls: str
    message: str  # redacted, at most MAX_FAILURE_MESSAGE characters
    code: Optional[str] = None
    retryable: bool = False
    reset_at: Optional[float] = None  # epoch seconds when a usage limit resets, if the provider said so
    # Only driver-owned enums and counters. Never include provider payloads or user content.
    diagnostics: Optional[Mapping[str, Any]] = field(default=None, compare=False)

    def __post_init__(self) -> None:
        if self.cls not in FAILURE_CLASSES:
            raise ValueError(f"ProviderFailure.cls must be one of {sorted(FAILURE_CLASSES)}")
        if not isinstance(self.message, str) or len(self.message) > MAX_FAILURE_MESSAGE:
            raise ValueError(f"ProviderFailure.message must be a string of at most {MAX_FAILURE_MESSAGE} characters")
        if self.reset_at is not None and not (isinstance(self.reset_at, float) and math.isfinite(self.reset_at)):
            raise ValueError("ProviderFailure.reset_at must be a finite float or None")


# --------------------------------------------------------------------------- turns and events


@dataclass(frozen=True)
class TurnInput:
    room_id: str
    seat: str
    run_id: str
    run_key: str  # cancel / session key of the seat turn (`<room_id>:<seat>` for regular turns)
    prompt: str
    workspace_path: str
    access_mode: str
    model: Optional[str] = None
    effort: Optional[str] = None
    native_session_id: Optional[str] = None
    attempt_id: str = ""
    attachments: Tuple[Mapping[str, str], ...] = ()
    timeout_s: int = 1800
    idle_timeout_s: int = 600
    max_timeout_s: Optional[int] = None  # only honoured with `timeout_policy.progress_deadline`
    mcp_profile: str = "lean"  # only honoured with `Capabilities.mcp_profile`
    interactive_requests: bool = False  # bridge approvals / user input (fail closed: off unless asked for)
    interaction_ttl_s: float = 120.0
    extras: Mapping[str, Any] = field(default_factory=dict)  # driver-specific, validated by the session
    # Stop requested by the caller (checked by adapters before mutating sends), in addition to `interrupt()`.
    cancellation_requested: Optional[Callable[[], bool]] = field(default=None, compare=False, repr=False)
    guard_quiet_prompt: bool = False  # interactive Autopilot only, for drivers awaiting a terminal prompt reply


@dataclass(frozen=True)
class TurnStarted:
    provider_turn_id: str
    native_session_id: str = ""  # thread / session the turn runs in, when the provider reports it with the turn id


@dataclass(frozen=True)
class TextSnapshot:
    item_id: str
    text: str
    reasoning: bool = False


class QuietActivity(str):
    """A localized status label plus a clock anchor for live displays.

    Adapter callbacks accept plain strings. Keep those consumers compatible while
    carrying the structured data through ToolActivity without parsing translated text.
    A zero timestamp clears the previous warning.
    """

    since: float
    tool: bool

    def __new__(cls, label: str, *, since: float = 0.0, tool: bool = False) -> QuietActivity:
        activity = super().__new__(cls, label)
        activity.since = since
        activity.tool = tool
        return activity


@dataclass(frozen=True)
class ToolActivity:
    item_id: str
    label: str
    status: str


@dataclass(frozen=True)
class RuntimeRequest:
    request_id: str
    kind: str  # approval | user_input
    payload: Mapping[str, Any]


@dataclass(frozen=True)
class RuntimeRequestResolved:
    request_id: str
    decision: str
    reason: str = ""  # answered | cancelled | expired | closed


@dataclass(frozen=True)
class UsageReport:
    usage: Usage


@dataclass(frozen=True)
class SessionBound:
    native_session_id: str
    transport: str = ""


@dataclass(frozen=True)
class ContextDelivered:
    """The provider confirmed receipt of the turn input (delivered events may be acknowledged)."""


@dataclass(frozen=True)
class SteerUpdated:
    message_id: str
    status: str  # pending | completed | cancelled


@dataclass(frozen=True)
class TurnTerminal:
    status: str  # completed | interrupted | cancelled | failed
    failure: Optional[ProviderFailure]
    disposition: str  # reusable | broken
    prompt_dropped: bool = False
    # Strangler phase: the legacy adapter result (completed) and the original exception (otherwise), so the
    # orchestrator can keep its provider-specific bookkeeping until the adapters emit typed events (3D-3G).
    details: Mapping[str, Any] = field(default_factory=dict, repr=False, compare=False)
    error: Optional[BaseException] = field(default=None, repr=False, compare=False)


ProviderEvent = Union[
    TurnStarted,
    TextSnapshot,
    ToolActivity,
    RuntimeRequest,
    RuntimeRequestResolved,
    UsageReport,
    SessionBound,
    ContextDelivered,
    SteerUpdated,
    TurnTerminal,
]


class SessionWriterConflict(RuntimeError):
    """An explicit pre-send rejection. A provider can isolate a verified, completed turn."""

    def __init__(self, message: str, session_id: str, fork_completed: Callable[[str], str]) -> None:
        super().__init__(message)
        self.session_id = session_id
        self.fork_completed = fork_completed


class SteerUnavailable(RuntimeError):
    """The native turn cannot take guidance. No steering request was written."""


class SteerUnsupported(ValueError):
    """The instance cannot steer this turn (capability off, or not negotiated by the agent)."""


# --------------------------------------------------------------------------- protocols


class SeatSession(Protocol):
    caps: Capabilities

    def start_turn(self, inp: TurnInput, emit: Callable[[ProviderEvent], None]) -> None: ...

    def steer(self, provider_turn_id: str, message: str) -> Dict[str, Any]: ...

    def interrupt(self, provider_turn_id: str, timeout: float = 15.0) -> bool: ...

    def respond(self, request_id: str, decision: str, answers: Optional[Mapping[str, Any]] = None, *,
                response: Optional[Mapping[str, Any]] = None) -> bool: ...

    # Retire the seat's warm provider state (process, client) so the next turn starts fresh: after a native
    # compaction, and for every `broken` turn (`run_turn`). A session without warm state does nothing.
    def reset_warm_session(self, run_key: str) -> None: ...

    def close(self) -> None: ...


class ProviderDriver(Protocol):
    kind: str
    label: str
    multi_instance: bool
    credential_env: FrozenSet[str]  # for the other drivers' denylist

    def default_config(self) -> Dict[str, Any]: ...

    def validate_config(self, config: Mapping[str, Any]) -> Dict[str, Any]: ...  # raise ValueError

    def probe(self, inst: InstanceSpec) -> ProbeResult: ...  # passive: binary, --version, <= 4 s

    def capabilities(self, inst: InstanceSpec) -> Capabilities: ...

    def open_session(self, inst: Any, seat: SeatRef) -> SeatSession: ...  # `inst`: a built registry Instance

    def list_models(self, inst: Any, *, refresh: bool = False) -> List[ModelInfo]: ...


# --------------------------------------------------------------------------- blocking turns with callbacks


@dataclass
class TurnCallbacks:
    """Callbacks the turn engine registers for one blocking turn (all optional)."""

    on_delta: Optional[Callable[[str, str], None]] = None
    on_thinking: Optional[Callable[[str, str], None]] = None
    on_status: Optional[Callable[[str], None]] = None
    on_session_bound: Optional[Callable[[str, str], None]] = None
    on_context_delivered: Optional[Callable[[], None]] = None
    on_turn_started: Optional[Callable[[str, str], None]] = None  # (native session id, provider turn id)
    on_request: Optional[Callable[[Dict[str, Any]], Dict[str, Any]]] = None  # approvals / user input
    # A failed turn: the driver's classification (rule A.3/6) of the error `run_turn` is about to re-raise.
    on_failure: Optional[Callable[[BaseException, "ProviderFailure"], None]] = None


def run_turn(session: SeatSession, inp: TurnInput, callbacks: TurnCallbacks) -> Dict[str, Any]:
    """Run one turn on `session`, dispatching its events to `callbacks`; returns the terminal's details.

    The original exception of a non-completed turn is re-raised (the turn engine keeps its exception-based
    bookkeeping). An exception raised by a callback aborts the turn and is re-raised the same way.
    """
    terminal: List[TurnTerminal] = []
    cb = callbacks

    def emit(event: ProviderEvent) -> None:
        if isinstance(event, TextSnapshot):
            fn = cb.on_thinking if event.reasoning else cb.on_delta
            if fn is not None:
                fn(event.text, "")
        elif isinstance(event, ToolActivity):
            if cb.on_status is not None:
                cb.on_status(event.label)
        elif isinstance(event, SessionBound):
            if cb.on_session_bound is not None:
                cb.on_session_bound(event.native_session_id, event.transport)
        elif isinstance(event, ContextDelivered):
            if cb.on_context_delivered is not None:
                cb.on_context_delivered()
        elif isinstance(event, TurnStarted):
            if cb.on_turn_started is not None and session.caps.emits_turn_started:
                cb.on_turn_started(event.native_session_id, event.provider_turn_id)
        elif isinstance(event, RuntimeRequest):
            if cb.on_request is not None:
                response = cb.on_request(dict(event.payload))
                session.respond(event.request_id, str((response or {}).get("decision") or "deny"), response=response)
        elif isinstance(event, TurnTerminal):
            terminal.append(event)

    session.start_turn(inp, emit)
    if not terminal:
        raise RuntimeError("seat session ended without a terminal event")
    end = terminal[-1]
    if end.disposition == "broken":
        _retire_broken_session(session, inp)
    if end.error is not None:
        if end.failure is not None and cb.on_failure is not None:
            cb.on_failure(end.error, end.failure)
        raise end.error
    if end.status != "completed":
        raise RuntimeError(f"seat turn ended as {end.status} without an error")
    return dict(end.details)


def _retire_broken_session(session: SeatSession, inp: TurnInput) -> None:
    """A `broken` terminal (uncertain outcome, lost session, timeout mid-turn): the warm provider state of the
    seat must not serve the next turn, so it is retired here once for every driver instead of in each adapter."""
    try:
        session.reset_warm_session(inp.run_key)
    except Exception:
        logger.warning("could not retire the warm session after a broken turn of seat %s", inp.seat, exc_info=True)
