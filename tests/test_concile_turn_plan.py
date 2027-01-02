"""Table tests of the pure round planner `concile/turns/plan.py` (plan task 4C, part 1).

Inputs are plain facts (seat configs, policies, capabilities, room flags, environment); outputs are the plan
dataclasses. Edge cases come from the Autopilot/wave characterization goldens (`test_concile_characterization`).
"""

from __future__ import annotations

import sys
from dataclasses import replace
from pathlib import Path
from typing import Any, Dict, Optional

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from concile.providers.drivers import default_capabilities
from concile.slash_commands import parse_slash_command
from concile.turns import plan as P

CODEX_CAPS = default_capabilities("codex")
AGY_CAPS = default_capabilities("antigravity")  # expands its native slash commands itself
SCHEMA_RO_CAPS = replace(CODEX_CAPS, structured_output=True, read_only_enforced=True)
PLAIN_CAPS = replace(CODEX_CAPS, structured_output=False, read_only_enforced=False, native_slash_expansion=False)


def _cfg(handle: str, provider: str = "", enabled: bool = True) -> Dict[str, Any]:
    return {"handle": handle, "provider": provider or handle, "enabled": enabled, "model": "", "label": handle}


SEATS = [_cfg("codex"), _cfg("pi"), _cfg("claude"), _cfg("off", enabled=False)]


def _pol(mode: str = "full-access", *, blocked: bool = False) -> Dict[str, Any]:
    return {"configured_access_mode": mode, "effective_access_mode": mode, "blocked": blocked,
            "blocks_file_writes": mode == "read-only", "reason": "nope" if blocked else ""}


def _route(prompt: str, **kw: Any) -> P.CommandRoute:
    cmd = P.SendCommand(prompt=prompt, **kw)
    return P.route_send(cmd, parse_slash_command(prompt) if prompt else None, SEATS, locale="en")


def _facts(handle: str, mode: str = "full-access", *, caps: Any = PLAIN_CAPS, blocked: bool = False,
           ro_blocked: bool = False, provider: str = "") -> P.SeatFacts:
    return P.SeatFacts(handle=handle, provider=provider or handle, caps=caps, workspace="/ws", access_mode=mode,
                       policy=_pol(mode, blocked=blocked), read_only_blocked=ro_blocked)


def _state(route: P.CommandRoute, *seats: P.SeatFacts, serial: bool = False, worktree: bool = False,
           auto: str = "off", max_rounds: Any = 12, goal: bool = False, sibling: bool = False) -> P.RoundState:
    return P.RoundState(route=route, seats=seats, room_serial_writers=serial, worktree_enabled=worktree,
                        room_auto_mode=auto, room_auto_max_rounds=max_rounds, durable_goal_run=goal,
                        sibling_multi_autopilot=sibling)


# --------------------------------------------------------------------------- route_send

@pytest.mark.parametrize("prompt, kw, expect", [
    # plain chat: mentions pick seats; a mention makes the message a pre-dispatch candidate
    ("@codex hi", {}, {"kind": "turn", "mode": "chat", "targets": ["codex"], "queued": True, "steer": "codex"}),
    ("@codex @pi hi", {}, {"targets": ["codex", "pi"], "queued": True, "steer": ""}),
    ("hello all", {}, {"targets": ["codex", "pi", "claude"], "queued": False, "steer": ""}),
    # explicit targets count as addressing; Autopilot waves (round > 1) never live-steer
    ("go on", {"explicit_targets": ("codex",)}, {"targets": ["codex"], "queued": True, "steer": "codex"}),
    ("go on", {"explicit_targets": ("codex",), "autopilot_round": 2}, {"queued": True, "steer": ""}),
    # attachments, schedules and workflow steps never take a pre-dispatch side path
    ("@codex hi", {"has_attachments": True}, {"queued": False, "steer": ""}),
    ("@codex hi", {"scheduled": True}, {"queued": False, "steer": ""}),
    ("@codex hi", {"workflow_id": "wf_1"}, {"queued": False, "steer": ""}),
    # /discuss is consumed into the mode; its argument is the prompt; every enabled seat joins
    ("/discuss Which DB?", {}, {"mode": "discuss", "prompt": "Which DB?", "slash": "", "targets": ["codex", "pi", "claude"],
                                "queued": False}),
    ("", {"mode": "discuss"}, {"mode": "discuss", "prompt": "", "targets": ["codex", "pi", "claude"]}),
    # /btw and /goal: only leading mentions select seats
    ("@pi /btw what is @codex doing?", {}, {"slash": "btw", "targets": ["pi"], "queued": False}),
    ("/btw what is @codex doing?", {}, {"slash": "btw", "targets": ["codex", "pi", "claude"]}),
    # /stop: a Stop route, mentions may name disabled seats, no mention stops the whole room
    ("/stop @off", {}, {"kind": "stop", "stop": ("off",), "targets": []}),
    ("/stop", {"explicit_targets": ("pi",)}, {"kind": "stop", "stop": ("pi",)}),
    ("/stop", {}, {"kind": "stop", "stop": None}),
])
def test_route_send_table(prompt, kw, expect):
    route = _route(prompt, **kw)
    got = {"kind": route.kind, "mode": route.mode, "prompt": route.prompt, "slash": route.slash_name,
           "targets": [c["handle"] for c in route.targets], "queued": route.queued_guidance,
           "steer": route.live_steer_handle, "stop": route.stop_handles}
    assert {k: got[k] for k in expect} == expect


def test_route_send_unknown_mention_raises():
    with pytest.raises(ValueError):
        _route("@nobody hi")


# --------------------------------------------------------------------------- plan_round: writers and serialization

@pytest.mark.parametrize("name, prompt, kw, seats, room, expect", [
    ("two writers parallel chat", "@codex @pi go", {}, [("codex", "full-access"), ("pi", "full-access")], {},
     {"writers": ("codex", "pi"), "serial": False, "parallel": True, "workers": 2, "reject": None}),
    ("serial_writers room", "@codex @pi go", {}, [("codex", "full-access"), ("pi", "full-access")], {"serial": True},
     {"serial": True, "parallel": False, "workers": 1, "reject": None}),
    ("override wins over room", "@codex @pi go", {"serial_writers_override": False},
     [("codex", "full-access"), ("pi", "full-access")], {"serial": True}, {"serial": False, "parallel": True}),
    ("discuss is always parallel", "/discuss which?", {}, [("codex", "full-access"), ("pi", "full-access")],
     {"serial": True}, {"serial": False, "parallel": True}),
    ("read-only seat is no writer", "@codex @pi go", {}, [("codex", "read-only"), ("pi", "full-access")], {},
     {"writers": ("pi",), "serial": False, "parallel": False, "workers": 1}),
    ("worktrees isolate writers", "@codex @pi go", {}, [("codex", "full-access"), ("pi", "full-access")],
     {"worktree": True}, {"serial": False, "parallel": False, "reject": None}),
    ("btw has no writers", "@codex @pi /btw why?", {}, [("codex", "full-access"), ("pi", "full-access")], {},
     {"writers": (), "parallel": False}),
    ("multi-seat goal serializes", "@codex @pi /goal ship it", {}, [("codex", "full-access"), ("pi", "full-access")],
     {}, {"serial": True, "parallel": False}),
    ("workflow step with shared writers is refused", "@codex @pi go", {"workflow_id": "wf_1"},
     [("codex", "full-access"), ("pi", "full-access")], {},
     {"serial": False, "parallel": False, "reject": "worktree.parallel_writers"}),
])
def test_plan_round_writers_table(name, prompt, kw, seats, room, expect):
    cmd = P.SendCommand(prompt=prompt, **kw)
    route = P.route_send(cmd, parse_slash_command(prompt), SEATS, locale="en")
    plan = P.plan_round(_state(route, *(_facts(h, m) for h, m in seats), **room), cmd)
    got = {"writers": plan.writers, "serial": plan.serial_chat, "parallel": plan.parallel_shared_writers,
           "workers": plan.parallel_writers, "reject": plan.reject.key if plan.reject else None}
    assert {k: got[k] for k in expect} == expect, name


def test_plan_round_rejects_when_every_target_is_blocked():
    cmd = P.SendCommand(prompt="@codex @pi go")
    route = P.route_send(cmd, None, SEATS, locale="en")
    plan = P.plan_round(_state(route, _facts("codex", blocked=True), _facts("pi", blocked=True)), cmd)
    assert plan.reject == P.Rejection("policy.mode_blocked", {"seat": "@codex", "mode": "full-access",
                                                               "reason": "nope"})
    one_open = P.plan_round(_state(route, _facts("codex", blocked=True), _facts("pi")), cmd)
    assert one_open.reject is None and one_open.writers == ("pi",)


# --------------------------------------------------------------------------- plan_round: workflows

def test_plan_round_workflow_verifier_prefers_schema_enforced_read_only_seat():
    cmd = P.SendCommand(prompt="@codex @pi @claude /teamwork build it")
    route = P.route_send(cmd, parse_slash_command(cmd.prompt), SEATS, locale="en")
    assert P.needs_verifier_probe(route, 3)
    plan = P.plan_round(_state(route, _facts("codex"), _facts("pi", "read-only"),
                               _facts("claude", "read-only", caps=SCHEMA_RO_CAPS)), cmd)
    assert plan.verifier == "claude"
    assert plan.workflow is not None and plan.workflow.workers == ("codex", "pi")
    assert plan.workflow_serial and plan.is_workflow_run and plan.native_slash_handles == ()
    assert plan.writers == ("codex",)  # the verifier never writes
    # A read-only seat whose read-only mode is blocked cannot verify; without candidates no verifier.
    plan2 = P.plan_round(_state(route, _facts("codex"), _facts("pi", "read-only", ro_blocked=True),
                                _facts("claude")), cmd)
    assert plan2.verifier == "" and plan2.workflow.workers == ("codex", "pi", "claude")


@pytest.mark.parametrize("prompt, timeout, expect", [
    ("@codex /review", None, {"objective": "uncommitted", "single": True, "budget": 300}),
    ("@codex /learn", 120, {"objective": "Capture key lessons from this conversation", "single": False,
                            "budget": 120}),
    ("@codex /teamwork ship", None, {"objective": "ship", "single": False, "budget": 300}),
])
def test_plan_round_workflow_table(prompt, timeout, expect):
    cmd = P.SendCommand(prompt=prompt, timeout=timeout)
    route = P.route_send(cmd, parse_slash_command(prompt), SEATS, locale="en")
    wf = P.plan_round(_state(route, _facts("codex")), cmd).workflow
    assert wf is not None
    assert {"objective": wf.objective, "single": wf.single_native_steps is not None,
            "budget": wf.verifier_max_seconds} == expect


@pytest.mark.parametrize("prompt, seats, expect", [
    # `native_single_step` kinds: one target seat whose CLI expands its own slash commands
    ("@codex /teamwork ship", (("codex", "full-access", AGY_CAPS),), True),
    ("@codex /swarm ship", (("codex", "full-access", AGY_CAPS),), True),
    ("@codex /learn", (("codex", "full-access", AGY_CAPS),), True),
    ("@codex /teamwork ship", (("codex", "full-access", PLAIN_CAPS),), False),
    ("@codex @pi /teamwork ship", (("codex", "full-access", AGY_CAPS), ("pi", "full-access", AGY_CAPS)), False),
    ("@codex /research it", (("codex", "full-access", AGY_CAPS),), False),
    # `native_command` (/review): exactly one worker, whatever its capabilities
    ("@codex @pi /review", (("codex", "full-access", PLAIN_CAPS), ("pi", "read-only", PLAIN_CAPS)), True),
    ("@codex @pi /review", (("codex", "full-access", PLAIN_CAPS), ("pi", "full-access", PLAIN_CAPS)), False),
])
def test_plan_round_native_single_step_table(prompt, seats, expect):
    cmd = P.SendCommand(prompt=prompt)
    route = P.route_send(cmd, parse_slash_command(prompt), SEATS, locale="en")
    wf = P.plan_round(_state(route, *(_facts(h, mode, caps=caps) for h, mode, caps in seats)), cmd).workflow
    assert wf is not None
    assert (wf.single_native_steps is not None) is expect
    if expect:
        assert wf.single_native_steps == ({"name": wf.kind, "title": prompt, "seat": wf.workers[0]},)


# --------------------------------------------------------------------------- plan_round: Autopilot

@pytest.mark.parametrize("prompt, kw, room, expect", [
    ("@codex @pi go", {}, {"auto": "complete"}, {"active": True, "session": "start", "rolling": True}),
    ("/discuss Review the change", {}, {"auto": "complete", "max_rounds": 0},
     {"active": True, "session": "start", "rolling": False, "max_rounds": 0}),
    ("Review the change", {"mode": "discuss"}, {"auto": "complete"},
     {"active": True, "session": "start", "rolling": False}),
    ("/discuss", {}, {"auto": "consensus"}, {"active": True, "session": "start", "rolling": False}),
    ("/discuss", {}, {"auto": "group"}, {"active": False, "rolling": False}),
    ("@codex go", {}, {"auto": "complete"}, {"active": True, "session": "start", "rolling": False}),
    ("@codex @pi go", {}, {"auto": "consensus", "serial": True},
     {"active": True, "session": "start", "rolling": False}),  # serial writers: synchronous round loop
    ("@codex @pi go", {}, {"auto": "off"}, {"active": False, "session": "none", "rolling": False}),
    ("@codex @pi go", {"auto_mode": "complete"}, {"auto": "off"}, {"active": True, "mode": "complete"}),
    ("@codex go", {}, {"auto": "complete", "sibling": True}, {"active": False, "session": "suppressed"}),
    ("@codex @pi go", {}, {"auto": "complete", "sibling": True}, {"active": True, "session": "start"}),
    ("", {"mode": "chat", "explicit_targets": ("codex", "pi"), "autopilot_round": 3, "continues_autopilot": True,
          "auto_mode": "complete", "autopilot_max_rounds": 5}, {"auto": "off"},
     {"active": True, "session": "continue", "rolling": False, "max_rounds": 5}),
    ("@codex /btw why?", {}, {"auto": "complete"}, {"active": False, "session": "none"}),
    ("@codex go", {"scheduled": True}, {"auto": "complete"}, {"active": False}),
    ("@codex go", {}, {"auto": "complete", "goal": True}, {"active": False}),
    ("@codex go", {}, {"auto": "complete", "max_rounds": 999}, {"max_rounds": 120}),
    ("@codex go", {}, {"auto": "complete", "max_rounds": 0}, {"max_rounds": 0}),
    ("@codex go", {}, {"auto": "complete", "max_rounds": "x"}, {"max_rounds": 12}),
])
def test_plan_round_autopilot_table(prompt, kw, room, expect):
    cmd = P.SendCommand(prompt=prompt, **kw)
    route = P.route_send(cmd, parse_slash_command(prompt) if prompt else None, SEATS, locale="en")
    ap = P.plan_round(_state(route, *(_facts(c["handle"]) for c in route.targets), **room), cmd).autopilot
    got = {"active": ap.active, "session": ap.session, "rolling": ap.rolling, "mode": ap.mode,
           "max_rounds": ap.max_rounds}
    assert {k: got[k] for k in expect} == expect


@pytest.mark.parametrize("prompt, kw, expect", [
    ("@codex hi", {}, "question"),
    ("/discuss", {}, "discuss_note"),
    ("", {"mode": "discuss", "autopilot_round": 2}, ""),
    ("", {"mode": "chat", "explicit_targets": ("codex",), "autopilot_round": 2}, ""),
])
def test_plan_round_opening_event(prompt, kw, expect):
    cmd = P.SendCommand(prompt=prompt, **kw)
    route = P.route_send(cmd, parse_slash_command(prompt) if prompt else None, SEATS, locale="en")
    assert P.plan_round(_state(route, _facts("codex")), cmd).question == expect


# --------------------------------------------------------------------------- native slash commands

def test_native_slash_handles_and_embedded_token_rejection():
    cmd = P.SendCommand(prompt="@codex @agy /boost run it")
    slash = parse_slash_command(cmd.prompt)
    seats = [_cfg("codex"), _cfg("agy", provider="antigravity")]
    route = P.route_send(cmd, slash, seats, locale="en")
    plan = P.plan_round(_state(route, _facts("codex", caps=CODEX_CAPS),
                               _facts("agy", caps=AGY_CAPS, provider="antigravity")), cmd)
    assert plan.native_slash_handles == ("agy",)
    assert plan.long_horizon
    escaped = parse_slash_command("@agy /boost -- run it")
    escaped_route = P.route_send(P.SendCommand(prompt="@agy /boost -- run it"), escaped, seats, locale="en")
    if escaped is not None and escaped.escaped:
        assert P.plan_round(_state(escaped_route, _facts("agy", caps=AGY_CAPS, provider="antigravity")),
                            P.SendCommand(prompt="x")).native_slash_handles == ()
    bad = parse_slash_command("@agy /boost do /goal x")
    assert P.embedded_native_slash_rejection(bad, [("codex", CODEX_CAPS)]) is None
    rej = P.embedded_native_slash_rejection(bad, [("codex", CODEX_CAPS), ("antigravity", AGY_CAPS)])
    assert rej is not None and rej.key == "" and "Embedded slash token `/goal`" in rej.message


# --------------------------------------------------------------------------- seat-turn helpers

@pytest.mark.parametrize("effort, mode, expect", [
    ("high", "full-access", ("medium", True)),
    ("max", "read-only", ("medium", False)),
    ("low", "full-access", ("low", True)),
    (None, "read-only", (None, False)),
])
def test_plan_btw_access(effort, mode, expect):
    assert P.plan_btw_access(effort, mode) == expect


@pytest.mark.parametrize("kw, expect", [
    ({"lock_acquired": False, "is_btw": True, "read_only_enforced": True, "has_goal": False, "workflow_turn": False}, True),
    ({"lock_acquired": True, "is_btw": True, "read_only_enforced": True, "has_goal": False, "workflow_turn": False}, False),
    ({"lock_acquired": False, "is_btw": True, "read_only_enforced": False, "has_goal": False, "workflow_turn": False}, False),
    ({"lock_acquired": False, "is_btw": False, "read_only_enforced": True, "has_goal": False, "workflow_turn": False}, False),
    ({"lock_acquired": False, "is_btw": True, "read_only_enforced": True, "has_goal": True, "workflow_turn": False}, False),
    ({"lock_acquired": False, "is_btw": True, "read_only_enforced": True, "has_goal": False, "workflow_turn": True}, False),
])
def test_btw_sidecar_allowed(kw, expect):
    assert P.btw_sidecar_allowed(**kw) is expect


@pytest.mark.parametrize("kw, expect", [
    ({"is_btw": True, "sidecar": False, "session_id": "t1", "can_fork": True}, True),
    ({"is_btw": True, "sidecar": True, "session_id": "t1", "can_fork": True}, False),
    ({"is_btw": True, "sidecar": False, "session_id": "", "can_fork": True}, False),
    ({"is_btw": True, "sidecar": False, "session_id": "t1", "can_fork": False}, False),
])
def test_btw_fork_allowed(kw, expect):
    assert P.btw_fork_allowed(**kw) is expect


# --------------------------------------------------------------------------- timeouts

@pytest.mark.parametrize("env, kw, expect", [
    ({}, {}, (3600, 0, 0)),
    ({"CONCILE_TURN_TIMEOUT": "120"}, {}, (120, 0, 0)),
    ({"CONCILE_TURN_TIMEOUT": "5"}, {}, (60, 0, 0)),  # at least one minute
    ({"CONCILE_TURN_MAX_TIMEOUT": "7200"}, {}, (3600, 0, 7200)),
    ({"CONCILE_IDLE_TIMEOUT": "10"}, {}, (3600, 30, 0)),
    ({"CONCILE_IDLE_TIMEOUT": "junk"}, {}, (3600, 0, 0)),
    ({}, {"timeout": 5}, (15, 15, None)),
    ({}, {"timeout": 9000}, (9000, 9000, None)),
    ({"CONCILE_TURN_MAX_TIMEOUT": "4000"}, {"timeout": 9000}, (4000, 4000, None)),
    ({}, {"long_horizon": True}, (28800, 0, 0)),
    ({"CONCILE_GOAL_TIMEOUT": "7200"}, {"long_horizon": True}, (7200, 1800, None)),
    ({"CONCILE_GOAL_TIMEOUT": "bad"}, {"long_horizon": True}, (28800, 0, 0)),
    ({}, {"workflow_active": True}, (3600, 3600, None)),
    ({}, {"goal_budget": (100, 40)}, (60, 60, None)),
    ({}, {"scheduled_limits": {"seconds": 30}}, (30, 30, None)),
    ({}, {"scheduled_limits": {"usd": 1.0}}, (3600, 3600, None)),
])
def test_plan_timeouts_table(env, kw, expect):
    args: Dict[str, Optional[Any]] = {"timeout": None, "long_horizon": False, "scheduled_limits": None,
                                      "workflow_active": False, "goal_budget": None}
    args.update(kw)
    got = P.plan_timeouts(env, **args)
    assert (got.timeout, got.idle, got.auto_max) == expect


@pytest.mark.parametrize("env, change, guarded", [
    ({}, {}, True),
    ({"CONCILE_IDLE_TIMEOUT": "0"}, {}, False),
    ({"CONCILE_IDLE_TIMEOUT": "600"}, {}, False),
    ({}, {"interactive_autopilot": False}, False),
    ({}, {"timeout": 3600}, False),
    ({}, {"scheduled_limits": {"usd": 1}}, False),
    ({}, {"long_horizon": True}, False),
    ({}, {"workflow_active": True}, False),
    ({}, {"goal_budget": (120, 45)}, False),
])
def test_only_interactive_autopilot_guards_quiet_prompts(env, change, guarded):
    args = dict(timeout=None, long_horizon=False, scheduled_limits=None, workflow_active=False,
                goal_budget=None, interactive_autopilot=True)
    args.update(change)
    assert P.plan_timeouts(env, **args).guard_quiet_prompt is guarded
