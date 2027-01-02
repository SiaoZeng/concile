"""Pure round planning for `send_message` (plan task 4C, part 1).

`send_message` decides a lot before any seat runs: which seats a message targets, whether it is a Stop, a
`/discuss`, a pre-dispatch side path (queued guidance for a seat waiting in a serial run, a live steer into a
busy seat, a `/btw` sidecar), whether writers run serially or in parallel, which seat verifies a workflow,
whether an Autopilot session starts or continues, and the turn timeouts. Those decisions live here as pure
functions over immutable inputs; the orchestrator gathers the facts (room, policies, capabilities, live
autopilot state, environment), calls the planner and executes the plan.

Two planning steps, because the facts of the second depend on the first: `route_send` resolves the command
(Stop, `/discuss`, target seats, pre-dispatch candidates) before the orchestrator validates slash commands and
goals and reads the targets' access policies; `plan_round` then turns those facts into a `RoundPlan`.

Nothing in this module performs I/O, takes a lock or reads a clock (G-arch purity gate).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, Mapping, Optional, Sequence, Tuple

from concile.autopilot import clamp_auto_max_rounds, normalize_auto_mode
from concile.turns.group import user_targets
from concile.orchestrator_common import _MENTION_RE, parse_mentions
from concile.redaction import normalize_seat_handle
from concile.slash_commands import AGY_NATIVE_SLASH, LONG_HORIZON_SLASH, expands_natively, find_embedded_agy_slash
from concile.workflow import kinds as workflow_kinds

ROUTE_STOP = "stop"
ROUTE_TURN = "turn"

# `AutopilotPlan.session`
SESSION_NONE = "none"  # Autopilot is off for this send
SESSION_START = "start"  # round 1 of a new session: this send owns the coordinator
SESSION_CONTINUE = "continue"  # a wave of a running session (the coordinator passed its session)
SESSION_SUPPRESSED = "suppressed"  # a 1-seat session beside a live multi-seat session (no split-brain quorum)

_UNLIMITED = ("", "0", "inf", "unlimited", "none")
_IDLE_OFF = ("", "0", "off", "none", "inf", "unlimited", "false")
_RUN_ACTIONS = ("run", "start")


@dataclass(frozen=True)
class SendCommand:
    """What the caller asked for (the `send_message` arguments the planner reads)."""

    prompt: str  # redacted, stripped user text
    mode: str = "chat"
    explicit_targets: Tuple[str, ...] = ()
    has_attachments: bool = False
    scheduled: bool = False
    workflow_id: str = ""
    workflow_verifier: str = ""
    timeout: Optional[int] = None
    auto_mode: Optional[str] = None
    autopilot_round: int = 1
    autopilot_max_rounds: Optional[int] = None
    continues_autopilot: bool = False  # `_autopilot_session` was passed by a coordinator
    serial_writers_override: Optional[bool] = None


@dataclass(frozen=True)
class CommandRoute:
    """The resolved command: a Stop, or a turn with its mode, prompt, slash command and target seats."""

    kind: str  # ROUTE_STOP | ROUTE_TURN
    mode: str
    prompt: str
    slash: Any  # ParsedSlashCommand or None (`/discuss` is consumed into `mode`)
    targets: Tuple[Dict[str, Any], ...]
    stop_handles: Optional[Tuple[str, ...]] = None  # ROUTE_STOP: seats to stop (None = the whole room)
    # Pre-dispatch side paths, tried in this order before any run is created:
    queued_guidance: bool = False  # attach as guidance to target seats queued in an active serial run
    live_steer_handle: str = ""  # else steer this single busy seat natively (when its driver can)

    @property
    def slash_name(self) -> str:
        return self.slash.name if self.slash is not None else ""

    @property
    def is_btw(self) -> bool:
        return self.slash_name == "btw"

    @property
    def is_goal(self) -> bool:
        return self.slash_name == "goal"

    @property
    def is_workflow_slash(self) -> bool:
        return self.slash_name in workflow_kinds.WORKFLOW_KINDS


@dataclass(frozen=True)
class SeatFacts:
    """What the orchestrator knows about one target seat before the round (gathered, never derived here)."""

    handle: str
    provider: str
    caps: Any  # bound `Capabilities`, None when the seat's instance is unavailable
    workspace: str  # execution scope
    access_mode: str
    policy: Mapping[str, Any]  # access policy of `access_mode`
    read_only_blocked: bool = False  # read-only policy is blocked (probed only when `needs_verifier_probe`)


@dataclass(frozen=True)
class RoundState:
    route: CommandRoute
    seats: Tuple[SeatFacts, ...]  # one per target, in target order
    room_serial_writers: bool
    worktree_enabled: bool
    room_auto_mode: Any
    room_auto_max_rounds: Any
    durable_goal_run: bool
    sibling_multi_autopilot: bool  # a live multi-seat Autopilot session runs seats outside these targets


@dataclass(frozen=True)
class Rejection:
    """A pre-dispatch refusal: an i18n key with parameters, or a literal message (`key` empty)."""

    key: str
    params: Mapping[str, Any]
    message: str = ""


@dataclass(frozen=True)
class WorkflowPlan:
    kind: str
    objective: str
    workers: Tuple[str, ...]
    verifier: str
    single_native_steps: Optional[Tuple[Dict[str, Any], ...]]
    verifier_max_seconds: int


@dataclass(frozen=True)
class AutopilotPlan:
    mode: str  # normalized auto mode
    active: bool
    max_rounds: int
    session: str  # SESSION_*
    rolling: bool  # Start the session with per-seat completion events instead of a round barrier.


@dataclass(frozen=True)
class TurnPlan:
    """Per-seat decisions of the round."""

    handle: str
    writer: bool  # takes part in the writer set (not the verifier, not blocked, may write files)
    native_slash: bool  # the seat's CLI expands the slash command itself (sent bare)


@dataclass(frozen=True)
class RoundPlan:
    turns: Tuple[TurnPlan, ...]
    writers: Tuple[str, ...]
    verifier: str
    strict_serial: bool
    serial_chat: bool  # writers share the workspace and run one after another
    parallel_shared_writers: bool  # writers share the workspace and run at the same time
    workflow_serial: bool  # a workflow slash command drives the seats
    workflow: Optional[WorkflowPlan]
    question: str  # "question" | "discuss_note" | "" (no opening event)
    long_horizon: bool
    autopilot: AutopilotPlan
    is_workflow_run: bool  # a workflow drives the seats (its own step order, no queued-note UI)
    reject: Optional[Rejection] = None

    @property
    def native_slash_handles(self) -> Tuple[str, ...]:
        return tuple(tp.handle for tp in self.turns if tp.native_slash)

    @property
    def parallel_writers(self) -> int:
        """Writers that may run at once (seat prompts tell the seat whether peers write beside it)."""
        return 1 if self.serial_chat else max(1, len(self.writers))


@dataclass(frozen=True)
class TurnTimeouts:
    timeout: int  # total turn timeout (seconds)
    idle: int  # idle freeze guard (0: off)
    auto_max: Optional[int]  # progress-extended ceiling (0: unlimited, None: no auto-extension)
    guard_quiet_prompt: bool = False


# --------------------------------------------------------------------------- step 1: route the command


def route_send(cmd: SendCommand, slash: Any, seat_configs: Sequence[Dict[str, Any]], *,
               locale: Optional[str] = None) -> CommandRoute:
    """Resolve Stop, `/discuss` and the target seats. Raises `ValueError` for an unresolvable `@mention`."""
    if slash is not None and slash.name == "stop":
        stop_handles: Optional[Tuple[str, ...]] = None
        if _MENTION_RE.search(cmd.prompt):
            stop_handles = tuple(c["handle"] for c in parse_mentions(
                cmd.prompt, seat_configs, locale=locale, include_disabled=True))
        elif cmd.explicit_targets:
            stop_handles = tuple(c["handle"] for c in parse_mentions(
                _addresses(cmd.explicit_targets), seat_configs, locale=locale, include_disabled=True))
        return CommandRoute(kind=ROUTE_STOP, mode=cmd.mode, prompt=cmd.prompt, slash=slash, targets=(),
                            stop_handles=stop_handles)
    mode, prompt = cmd.mode, cmd.prompt
    if slash is not None and slash.name == "discuss":
        mode, prompt, slash = "discuss", slash.arg, None
    group = (cmd.auto_mode == "group" and mode == "chat" and slash is None
             and not cmd.scheduled and not cmd.workflow_id)
    if group:
        targets = user_targets(prompt, cmd.explicit_targets, seat_configs, locale)
    elif cmd.explicit_targets:
        targets = parse_mentions(_addresses(cmd.explicit_targets), seat_configs, locale=locale)
    elif mode == "discuss":
        targets = [c for c in seat_configs if c.get("enabled")]
    elif slash is not None and slash.name in ("goal", "btw"):
        # I1: for `/goal` and `/btw` only leading `@mentions` select seats; mentions in the body are data.
        if slash.leading_mentions:
            targets = parse_mentions(" ".join(f"@{m}" for m in slash.leading_mentions), seat_configs, locale=locale)
        else:
            targets = [c for c in seat_configs if c.get("enabled")]
    else:
        targets = parse_mentions(prompt, seat_configs, locale=locale)
    queued_guidance = bool(
        mode == "chat" and slash is None and not cmd.has_attachments and not cmd.scheduled and not cmd.workflow_id
        and prompt and (cmd.explicit_targets or (prompt.startswith("@") if group else _MENTION_RE.search(prompt))))
    live_steer = targets[0]["handle"] if queued_guidance and len(targets) == 1 and cmd.autopilot_round == 1 else ""
    return CommandRoute(kind=ROUTE_TURN, mode=mode, prompt=prompt, slash=slash, targets=tuple(targets),
                        queued_guidance=queued_guidance, live_steer_handle=live_steer)


def _addresses(handles: Sequence[str]) -> str:
    return " ".join("@" + normalize_seat_handle(h) for h in handles)


# --------------------------------------------------------------------------- step 2: plan the round


def needs_verifier_probe(route: CommandRoute, n_targets: int) -> bool:
    """Whether `plan_round` needs `SeatFacts.read_only_blocked` (a multi-seat workflow slash command)."""
    return route.is_workflow_slash and n_targets > 1


def plan_round(state: RoundState, cmd: SendCommand) -> RoundPlan:
    """Decide the round: verifier, writer set and serialization, rejection, workflow, Autopilot, opening event.

    `state.seats` are the final targets (a `/goal resume` may have narrowed `route.targets`).
    """
    route = state.route
    slash = route.slash
    reject: Optional[Rejection] = None
    verifier = _choose_verifier(state, cmd)
    policies = {s.handle: s.policy for s in state.seats}
    writers = () if route.is_btw else tuple(
        h for h, pol in policies.items()
        if h != verifier and not pol.get("blocked") and not pol.get("blocks_file_writes"))
    shared_writers = not state.worktree_enabled and len(writers) > 1
    strict_serial = (bool(state.room_serial_writers) if cmd.serial_writers_override is None
                     else bool(cmd.serial_writers_override))
    workflow_cmd = bool(cmd.workflow_id) or route.is_workflow_slash
    # In group chat the room switch also orders readers and isolated worktrees.
    group = _group_chat(state, cmd, workflow_cmd)
    serial_chat = strict_serial if group else (shared_writers and (strict_serial or route.is_goal)
                                                and not workflow_cmd and route.mode == "chat")
    parallel_shared_writers = (shared_writers and not serial_chat and not route.is_goal and not workflow_cmd
                               and route.mode in ("chat", "discuss"))
    workflow_serial = route.is_workflow_slash and not cmd.workflow_id
    if shared_writers and not serial_chat and not parallel_shared_writers and not workflow_serial:
        reject = Rejection("worktree.parallel_writers", {"seats": ", ".join("@" + h for h in writers)})
    if reject is None and state.seats and all(s.policy.get("blocked") for s in state.seats):
        first = state.seats[0]
        reject = Rejection("policy.mode_blocked", {
            "seat": f"@{first.handle}", "mode": first.policy["configured_access_mode"],
            "reason": first.policy.get("reason") or first.policy["effective_access_mode"]})
    workflow = _plan_workflow(state, cmd, verifier) if route.is_workflow_slash else None
    is_workflow_run = workflow_cmd or workflow_serial
    native = set() if is_workflow_run else {
        s.handle for s in state.seats
        if slash is not None and expands_natively(slash.name, s.provider, s.caps)
        and slash.action in _RUN_ACTIONS and not slash.escaped}
    if route.prompt:
        question = "question"
    elif route.mode == "discuss" and cmd.autopilot_round == 1:
        question = "discuss_note"
    else:
        question = ""
    return RoundPlan(
        turns=tuple(TurnPlan(handle=s.handle, writer=s.handle in writers, native_slash=s.handle in native)
                    for s in state.seats),
        writers=writers,
        verifier=verifier,
        strict_serial=strict_serial,
        serial_chat=serial_chat,
        parallel_shared_writers=parallel_shared_writers,
        workflow_serial=workflow_serial,
        workflow=workflow,
        question=question,
        long_horizon=bool(slash is not None and slash.name in LONG_HORIZON_SLASH and slash.subcommand != "clear"),
        autopilot=_plan_autopilot(state, cmd, workflow_cmd, serial_chat),
        is_workflow_run=is_workflow_run,
        reject=reject,
    )


def embedded_native_slash_rejection(slash: Any, seats: Sequence[Tuple[str, Any]]) -> Optional[Rejection]:
    """I8 / D4: an embedded slash token inside a natively expanded slash argument cannot be sent safely.

    `seats`: `(provider, caps)` of every target. Checked before the targets' policies are read.
    """
    if slash is None or slash.name not in AGY_NATIVE_SLASH or slash.action not in _RUN_ACTIONS:
        return None
    if not any(expands_natively(slash.name, provider, caps) for provider, caps in seats):
        return None
    token = find_embedded_agy_slash(slash.arg)
    if not token:
        return None
    return Rejection("", {}, message=(
        f"Embedded slash token `{token}` inside native Antigravity `/{slash.name}` "
        f"cannot be safely sent on `agy --print` (unanchored body scanner; no separate literal field)."))


def _choose_verifier(state: RoundState, cmd: SendCommand) -> str:
    """The workflow's independent read-only verifier, if one can be spared from the workers."""
    verifier = cmd.workflow_verifier if cmd.workflow_id else ""
    if not needs_verifier_probe(state.route, len(state.seats)):
        return verifier
    seats = state.seats

    def _leaves_unblocked_worker(cand: str) -> bool:
        return any(o.handle != cand and not o.policy.get("blocked") for o in seats)

    def _schema_read_only(seat: SeatFacts) -> bool:
        return seat.caps is not None and bool(seat.caps.structured_output and seat.caps.read_only_enforced)

    explicit_ro = [s.handle for s in seats
                   if s.access_mode == "read-only" and not s.read_only_blocked and _leaves_unblocked_worker(s.handle)]
    # Prefer a schema-enforced read-only seat when several seats are explicitly read-only.
    explicit_ro.sort(key=lambda h: 1 if any(s.handle == h and _schema_read_only(s) for s in seats) else 0)
    schema_ro = [s.handle for s in seats
                 if _schema_read_only(s) and not s.read_only_blocked and _leaves_unblocked_worker(s.handle)]
    candidates = explicit_ro or schema_ro
    return candidates[-1] if candidates else verifier


def _plan_workflow(state: RoundState, cmd: SendCommand, verifier: str) -> WorkflowPlan:
    slash = state.route.slash
    seats = state.seats
    kind = workflow_kinds.get(slash.name)
    workers = tuple(s.handle for s in seats if s.handle != verifier and not s.policy.get("blocked")) \
        or (seats[0].handle,)
    single_seat_native = bool(kind.native_single_step and len(seats) == 1 and seats[0].caps is not None
                              and getattr(seats[0].caps, kind.native_single_step))
    single = None
    if (kind.native_command and len(workers) == 1) or single_seat_native:
        single = ({"name": kind.name, "title": state.route.prompt, "seat": workers[0]},)
    return WorkflowPlan(kind=kind.name, objective=slash.arg or kind.default_objective, workers=workers,
                        verifier=verifier, single_native_steps=single,
                        verifier_max_seconds=min(int(cmd.timeout) if cmd.timeout is not None else 3600, 300))


def _group_chat(state: RoundState, cmd: SendCommand, workflow: bool) -> bool:
    mode = cmd.auto_mode if cmd.auto_mode is not None else state.room_auto_mode
    return (mode == "group" and state.route.mode == "chat" and not workflow and not state.durable_goal_run
            and state.route.slash is None and not cmd.scheduled)


def _plan_autopilot(state: RoundState, cmd: SendCommand, workflow_cmd: bool, serial_chat: bool) -> AutopilotPlan:
    route = state.route
    mode = normalize_auto_mode(cmd.auto_mode if cmd.auto_mode is not None else state.room_auto_mode)
    n_targets = len(state.seats)
    active = bool(mode in ("consensus", "complete") and not workflow_cmd and not state.durable_goal_run
                  and route.slash is None and not cmd.scheduled)
    max_rounds = clamp_auto_max_rounds(
        cmd.autopilot_max_rounds if cmd.autopilot_max_rounds is not None else state.room_auto_max_rounds)
    if _group_chat(state, cmd, workflow_cmd):
        return AutopilotPlan(mode=mode, active=True, max_rounds=max_rounds,
                             session=SESSION_CONTINUE if cmd.continues_autopilot else SESSION_START, rolling=False)
    if cmd.continues_autopilot:
        session = SESSION_CONTINUE
    elif active and cmd.autopilot_round == 1:
        session = SESSION_SUPPRESSED if n_targets == 1 and state.sibling_multi_autopilot else SESSION_START
    else:
        session = SESSION_NONE
    if session == SESSION_SUPPRESSED:
        active = False
    # An explicit discussion starts everyone in parallel but evaluates their replies together.
    # Its root wave selects ROUND for the whole session, including any follow-up work.
    rolling = bool(active and cmd.autopilot_round == 1 and route.mode != "discuss"
                   and not serial_chat and n_targets >= 2)
    return AutopilotPlan(mode=mode, active=active, max_rounds=max_rounds, session=session, rolling=rolling)


# --------------------------------------------------------------------------- seat-turn helpers


def plan_btw_access(effort: Any, access_mode: str) -> Tuple[Any, bool]:
    """`/btw` answers fast and read-only: effort capped at `medium`; whether read-only should be requested."""
    if str(effort or "").strip().lower() in ("high", "xhigh", "max"):
        effort = "medium"
    return effort, access_mode != "read-only"


def btw_sidecar_allowed(*, lock_acquired: bool, is_btw: bool, read_only_enforced: bool, has_goal: bool,
                        workflow_turn: bool) -> bool:
    """A `/btw` to a busy seat runs as a stateless sidecar only where read-only is enforced (fail closed)."""
    return not lock_acquired and is_btw and read_only_enforced and not has_goal and not workflow_turn


def btw_fork_allowed(*, is_btw: bool, sidecar: bool, session_id: str, can_fork: bool) -> bool:
    """A `/btw` to an idle seat with a session forks it when the driver can (the main session stays clean)."""
    return bool(is_btw and not sidecar and session_id and can_fork)


def queued_turn_coalescible(*, mode: str, has_question: bool, is_btw: bool, workflow_turn: bool, verifier: bool,
                            has_goal: bool, slash: bool, attachments: bool, scheduled: bool,
                            autopilot_continuation: bool) -> bool:
    """Whether a plain chat turn that waited for its busy seat may be answered by an earlier turn of that seat.

    The earlier turn's prompt projects every room event its seat has not seen yet, so a plain message queued
    behind it reaches the seat there; its own turn would start another provider turn with nothing new. Only a
    `chat` turn opened by a user question qualifies: `/btw`, workflow and verifier turns, goal turns (their
    attempts and leases, I6-I8), slash commands, attachments (carried only by their own turn), scheduled
    prompts and Autopilot continuations always run.
    """
    return bool(mode == "chat" and has_question and not (
        is_btw or workflow_turn or verifier or has_goal or slash or attachments or scheduled
        or autopilot_continuation))


def coalescing_reply(required_seqs: Sequence[int],
                     replies: Sequence[Mapping[str, Any]]) -> Optional[Mapping[str, Any]]:
    """The reply that already answered a queued turn, or None to run the turn.

    `required_seqs`: the turn's question seq first, then the seqs of the queued notes attached to it.
    `replies`: the seat's replies after the question, oldest first; each names the event seqs its turn
    delivered (`metadata.delivered_seqs`, I7). The answer is the first reply that delivered the question; it
    counts only if the seat's replies delivered every required seq (a note may have arrived after it).
    """
    need = [int(s) for s in required_seqs]
    if not need or any(s <= 0 for s in need):
        return None
    delivered: set = set()
    answer: Optional[Mapping[str, Any]] = None
    for reply in replies:
        meta = reply.get("metadata")
        raw = meta.get("delivered_seqs") if isinstance(meta, Mapping) else None
        seqs = {int(x) for x in raw if isinstance(x, int) and not isinstance(x, bool)} if isinstance(raw, list) else set()
        delivered |= seqs
        if answer is None and need[0] in seqs:
            answer = reply
    return answer if answer is not None and set(need) <= delivered else None


def plan_timeouts(env: Mapping[str, str], *, timeout: Optional[int], long_horizon: bool,
                  scheduled_limits: Optional[Mapping[str, Any]], workflow_active: bool,
                  goal_budget: Optional[Tuple[int, int]], interactive_autopilot: bool = False) -> TurnTimeouts:
    """Turn timeouts from the environment (`CONCILE_*_TIMEOUT`), the request and a goal's remaining budget.

    `goal_budget` is `(budget_seconds, used_seconds)` of the run's goal when it has a seconds budget.
    """
    raw_goal = str(env.get("CONCILE_GOAL_TIMEOUT") or "").strip().lower()
    goal_unlimited = raw_goal in _UNLIMITED
    goal_base = 28800
    if not goal_unlimited:
        try:
            goal_base = max(3600, int(raw_goal))
        except ValueError:
            goal_unlimited = True
    try:
        turn_default = max(60, int(env.get("CONCILE_TURN_TIMEOUT") or 3600))
    except ValueError:
        turn_default = 3600
    turn_max = _turn_max_timeout(str(env.get("CONCILE_TURN_MAX_TIMEOUT") or "").strip().lower(), turn_default)
    default_idle = _idle_timeout(str(env.get("CONCILE_IDLE_TIMEOUT") or "").strip().lower())
    explicit = timeout is not None
    requested = int(timeout) if explicit else turn_default
    auto_extend = not explicit and not scheduled_limits and not workflow_active
    auto_max: Optional[int] = None
    if long_horizon:
        total = max(15, min(max(requested, goal_base), goal_base))
        if auto_extend and goal_unlimited:
            idle = 0 if default_idle == 0 else min(default_idle, total)
            auto_max = 0
        else:
            idle = min(1800, total) if default_idle == 0 else min(default_idle, total)
    else:
        if explicit:
            ceiling = max(3600, requested) if turn_max == 0 else max(3600, turn_max)
        else:
            ceiling = max(3600, turn_default)
        total = max(15, min(requested, ceiling))
        if auto_extend:
            idle = 0 if default_idle == 0 else min(default_idle, total)
            auto_max = 0 if turn_max == 0 else max(total, turn_max)
        else:
            idle = total if default_idle == 0 else min(default_idle, total)
    # RCA addendum #4: a goal's remaining `budget_seconds` bounds the turn.
    if goal_budget is not None:
        total = min(total, max(1, int(goal_budget[0]) - int(goal_budget[1])))
        idle = total if idle <= 0 else min(idle, total)
        auto_max = None
    if scheduled_limits and "seconds" in scheduled_limits:
        total = min(total, max(1, int(scheduled_limits["seconds"])))
        idle = total if idle <= 0 else min(idle, total)
        auto_max = None
    # An explicit idle policy (including 0) wins. A silent job may be intentional outside a chat wave.
    guard = (interactive_autopilot and auto_extend and not long_horizon and goal_budget is None
             and scheduled_limits is None and not str(env.get("CONCILE_IDLE_TIMEOUT") or "").strip())
    return TurnTimeouts(timeout=total, idle=idle, auto_max=auto_max, guard_quiet_prompt=guard)


def _turn_max_timeout(raw: str, turn_default: int) -> int:
    """0: unlimited while the turn keeps progressing (the idle guard still catches hangs)."""
    if raw in _UNLIMITED:
        return 0
    try:
        parsed = int(raw)
    except ValueError:
        return 0
    return 0 if parsed <= 0 else max(turn_default, parsed)


def _idle_timeout(raw: str) -> int:
    """0: the idle freeze guard is off (the default: multi-day silent training/GPU runs)."""
    if raw in _IDLE_OFF:
        return 0
    try:
        parsed = int(raw)
    except ValueError:
        return 0
    return 0 if parsed <= 0 else max(30, parsed)
