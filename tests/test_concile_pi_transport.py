"""Pi on the shared JSON-RPC transport and its native seat session (task 3E).

Covers the Pi codec on `JsonRpcConnection` (framing, fail-closed extension dialogs, command failures, the
lane barrier that orders command answers behind earlier events), usage summation over multi-message
turns (P2-11), failure classification of the native `PiSeatSession`, the native driver registration and
per-instance env overlays of multi-instance Pi. Replays run through `tests/replay` fake processes; the
overlay test runs a tiny fake `pi` script. No real provider CLI runs.
"""

from __future__ import annotations

import json
import logging
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

ROOT = Path(__file__).resolve().parents[1]
for _p in (ROOT, ROOT / "tests"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from concile import pi_adapter
from concile.log import RateLimiter
from concile.pi_adapter import PiAdapter
from concile.providers import base as provider_base
from concile.providers import registry
from concile.providers.base import (
    ProviderFailure,
    SeatRef,
    TurnCallbacks,
    SessionBound,
    TextSnapshot,
    TurnInput,
    TurnStarted,
    TurnTerminal,
    UsageReport,
    run_turn,
)
from concile.providers.instances import default_instance_spec, validate_instance
from concile.providers.pi.driver import PiProviderDriver, PiSeatSession
from concile.providers.pi.protocol import COMMAND_FAILED, TRANSPORT, PiRpcCodec, PiTurnUsage
from concile.providers.timeouts import TurnTimeoutError
from concile.providers.transport import rpc_connection
from concile.providers.transport.rpc_connection import (
    DEFAULT_LANE,
    JsonRpcConnection,
    RpcConnectionClosed,
    RpcRemoteError,
)
from concile.providers.usage import Usage
from concile.redaction import SessionResumeError, TurnCancelledError, TurnExecutionError, normalize_workspace_path

from replay.fake_popen import ReplayProcessFactory
from replay.harness import isolate_env, make_stub_bin
from replay.transcript import parse_transcript

_HEADER = {"type": "transcript_start", "format": 1, "provider": "pi", "protocol": "pi-rpc",
           "version": "hand-authored", "argv": ["<bin>/pi", "--mode", "rpc"]}
_IDLE_STATE = {"sessionId": "ses_pi_sum", "model": {"id": "m1", "provider": "p"}, "thinkingLevel": "medium",
               "isStreaming": False, "isCompacting": False, "pendingMessageCount": 0}
U1 = {"input": 100, "output": 10, "cacheRead": 40, "cacheWrite": 5, "totalTokens": 155,
      "cost": {"input": 0.001, "output": 0.002, "total": 0.003}}
U2 = {"input": 150, "output": 20, "cacheRead": 60, "cacheWrite": 0, "totalTokens": 230,
      "cost": {"input": 0.0015, "output": 0.004, "total": 0.0055}}


def _transcript(scenario: str, entries: List[Dict[str, Any]]):
    lines = [dict(_HEADER, scenario=scenario), *entries]
    return parse_transcript("\n".join(json.dumps(e) for e in lines), source=f"<{scenario}>")


def _emit(frame: Dict[str, Any], **extra: Any) -> Dict[str, Any]:
    return {"type": "emit_inbound", "frame": frame, **extra}


def _expect(frame: Dict[str, Any], **extra: Any) -> Dict[str, Any]:
    return {"type": "expect_outbound", "frame": frame, **extra}


def _assistant(text: str, usage: Optional[Dict[str, Any]], stop: str = "stop") -> Dict[str, Any]:
    msg: Dict[str, Any] = {"role": "assistant", "content": [{"type": "text", "text": text}], "stopReason": stop}
    if usage is not None:
        msg["usage"] = usage
    return msg


def _turn_opening(prompt: str) -> List[Dict[str, Any]]:
    return [
        _expect({"id": {"$capture": "state"}, "type": "get_state"}),
        _emit({"type": "response", "id": {"$ref": "state"}, "command": "get_state", "success": True,
               "data": _IDLE_STATE}),
        _expect({"id": {"$capture": "prompt"}, "type": "prompt", "message": prompt}),
        _emit({"type": "response", "id": {"$ref": "prompt"}, "command": "prompt", "success": True,
               "data": {"disposition": "started"}}),
    ]


def _settlement() -> List[Dict[str, Any]]:
    return [
        _emit({"type": "agent_settled", "aborted": False}),
        _expect({"id": {"$capture": "probe"}, "type": "get_state"}, label="settle_probe"),
        _emit({"type": "response", "id": {"$ref": "probe"}, "command": "get_state", "success": True,
               "data": _IDLE_STATE}),
        {"type": "runtime_exit", "trigger": "stdin_eof", "code": 0},
    ]


# A tool loop: two assistant messages, each reported by message_end and repeated by turn_end and agent_end;
# an extension dialog in between; a non-JSON stdout line and U+2028 inside a JSON string.
MULTI_MESSAGE_TURN = [
    *_turn_opening("Fix the parser"),
    {"type": "emit_inbound", "raw": "pi: warming up (not JSON)"},
    _emit({"type": "agent_start"}),
    _emit({"type": "turn_start"}),
    _emit({"type": "message_update", "assistantMessageEvent": {"type": "text_delta", "contentIndex": 0,
                                                               "delta": "Reading the parser."}}),
    _emit({"type": "message_end", "message": _assistant("Reading the parser.", U1, stop="toolUse")}),
    _emit({"type": "tool_execution_start", "toolCallId": "tc1", "toolName": "read"}),
    _emit({"type": "tool_execution_end", "toolCallId": "tc1", "toolName": "read", "isError": False}),
    _emit({"type": "turn_end", "message": _assistant("Reading the parser.", U1, stop="toolUse"),
           "toolResults": []}),
    _emit({"type": "turn_start"}),
    _emit({"type": "extension_ui_request", "id": "ui-1", "method": "confirm", "title": "Allow?"}),
    _expect({"type": "extension_ui_response", "id": "ui-1", "cancelled": True}),
    _emit({"type": "message_update", "assistantMessageEvent": {"type": "text_delta", "contentIndex": 0,
                                                               "delta": "Fixed."}}),
    _emit({"type": "message_end", "message": _assistant("Fixed.", U2)}),
    _emit({"type": "turn_end", "message": _assistant("Fixed.", U2), "toolResults": []}),
    _emit({"type": "agent_end", "messages": [{"role": "user", "content": "Fix the parser"},
                                             _assistant("Reading the parser.", U1, stop="toolUse"),
                                             _assistant("Fixed.", U2)]}),
    *_settlement(),
]


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    ws = tmp_path / "ws"
    ws.mkdir()
    return Path(normalize_workspace_path(str(ws)))


@pytest.fixture
def replay(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, workspace: Path):
    isolate_env(monkeypatch, tmp_path)
    factories: List[ReplayProcessFactory] = []

    def _make(*transcripts: Any) -> ReplayProcessFactory:
        factory = ReplayProcessFactory(list(transcripts), placeholders={"<workspace>": str(workspace)})
        factory.install(monkeypatch, pi_adapter)
        factories.append(factory)
        return factory

    yield _make
    for factory in factories:
        factory.close()


def _turn(workspace: Path, prompt: str, **kw: Any) -> TurnInput:
    base: Dict[str, Any] = dict(room_id="room_pi", seat="pi", run_id="run1", run_key="room_pi:pi", prompt=prompt,
                                workspace_path=str(workspace), access_mode="full-access", timeout_s=60,
                                idle_timeout_s=60)
    base.update(kw)
    return TurnInput(**base)


def _run(session: Any, inp: TurnInput) -> List[Any]:
    events: List[Any] = []
    session.start_turn(inp, events.append)
    assert sum(isinstance(e, TurnTerminal) for e in events) == 1 and isinstance(events[-1], TurnTerminal)
    return events


# --------------------------------------------------------------------------- codec


def test_codec_maps_pi_records_onto_inbound_kinds():
    seen: List[int] = []
    codec = PiRpcCodec(on_notification=lambda: seen.append(1))
    assert codec.make_id(7) == "pi-7"
    assert codec.encode_request("pi-7", "prompt", {"message": "hi"}) == {"id": "pi-7", "type": "prompt", "message": "hi"}
    assert codec.encode_request("pi-8", "get_state", None) == {"id": "pi-8", "type": "get_state"}
    ok = codec.decode({"type": "response", "id": "pi-7", "command": "prompt", "success": True, "data": {"a": 1}})
    assert (ok.kind, ok.id, ok.result, ok.error) == ("response", "pi-7", {"a": 1}, None)
    failed = codec.decode({"type": "response", "id": "pi-8", "command": "set_model", "success": False})
    assert failed.kind == "response" and failed.error == {"code": COMMAND_FAILED, "message": "command `set_model` failed"}
    ui = codec.decode({"type": "extension_ui_request", "id": "ui-1", "method": "confirm"})
    assert (ui.kind, ui.method, ui.id) == ("request", "extension_ui_request", "ui-1")
    # Fail closed: a success answer carries the handler's result, every error answer cancels the dialog.
    assert codec.encode_result(ui, {"cancelled": True}) == {"type": "extension_ui_response", "id": "ui-1", "cancelled": True}
    assert codec.encode_error(ui, -32603, "boom") == {"type": "extension_ui_response", "id": "ui-1", "cancelled": True}
    assert seen == []
    # An id-less extension request cannot be answered: it is an event like every other typed record.
    assert codec.decode({"type": "extension_ui_request", "method": "notify"}).kind == "notification"
    event = codec.decode({"type": "agent_start"})
    assert (event.kind, event.method, event.params) == ("notification", "agent_start", {"type": "agent_start"})
    assert codec.decode({"id": 1, "method": "x"}) is None and codec.decode({"type": ""}) is None
    assert seen == [1, 1]


def test_codec_on_the_connection_answers_dialogs_and_maps_failures(tmp_path, monkeypatch):
    isolate_env(monkeypatch, tmp_path)
    factory = ReplayProcessFactory([_transcript("codec_on_connection", [
        _expect({"id": "pi-1", "type": "get_state"}),
        _emit({"type": "extension_ui_request", "id": "ui-9", "method": "select", "options": ["a", "b"]}),
        _expect({"type": "extension_ui_response", "id": "ui-9", "cancelled": True}),
        _emit({"type": "agent_start"}),
        _emit({"type": "response", "id": "pi-1", "command": "get_state", "success": True, "data": {"isStreaming": False}}),
        _expect({"id": "pi-2", "type": "set_model", "provider": "x", "modelId": "m"}),
        _emit({"type": "response", "id": "pi-2", "command": "set_model", "success": False, "error": "unknown model"}),
        {"type": "runtime_exit", "trigger": "stdin_eof", "code": 0},
    ])])
    proc = factory.popen_class([make_stub_bin(tmp_path / "bin", "pi"), "--mode", "rpc"], stdin=subprocess.PIPE,
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    conn = JsonRpcConnection(proc, name="pi", codec=PiRpcCodec())
    events: List[str] = []
    conn.on_notification(None, lambda note: events.append(note.method))
    conn.on_request("extension_ui_request", lambda req: {"cancelled": True})
    conn.start()
    try:
        assert conn.request("get_state", timeout=10, key=DEFAULT_LANE) == {"isStreaming": False}
        assert events == ["agent_start"]  # keyed: the answer waits for the event read before it
        with pytest.raises(RpcRemoteError) as info:
            conn.request("set_model", {"provider": "x", "modelId": "m"}, timeout=10, key=DEFAULT_LANE)
        assert info.value.code == COMMAND_FAILED and info.value.rpc_message == "unknown model"
    finally:
        conn.close()
    factory.assert_complete()
    factory.close()


def test_command_answer_is_delivered_after_earlier_events_were_handled(tmp_path, monkeypatch):
    """The settle probe relies on it: an answer never overtakes an event Pi wrote before it."""
    isolate_env(monkeypatch, tmp_path)
    factory = ReplayProcessFactory([_transcript("lane_barrier", [
        _expect({"id": "pi-1", "type": "get_state"}),
        _emit({"type": "agent_start"}),
        _emit({"type": "response", "id": "pi-1", "command": "get_state", "success": True, "data": {}}),
        {"type": "runtime_exit", "trigger": "stdin_eof", "code": 0},
    ])])
    proc = factory.popen_class([make_stub_bin(tmp_path / "bin", "pi"), "--mode", "rpc"], stdin=subprocess.PIPE,
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    conn = JsonRpcConnection(proc, name="pi", codec=PiRpcCodec())
    entered, release = threading.Event(), threading.Event()

    def blocking_handler(_note: Any) -> None:
        entered.set()
        release.wait(10)

    conn.on_notification(None, blocking_handler)
    conn.start()
    try:
        pending = conn.send_request("get_state", key=DEFAULT_LANE)
        assert entered.wait(10)
        # The answer follows `agent_start` on stdout but stays queued behind its running handler
        # (the only bounded wait in this module: it proves a negative).
        assert not pending.wait(0.2)
        release.set()
        assert pending.result(10) == {}
    finally:
        release.set()
        conn.close()
    factory.assert_complete()
    factory.close()


# --------------------------------------------------------------------------- usage (P2-11)


def test_turn_usage_counts_each_message_once():
    usage = PiTurnUsage()
    usage.run_started()
    usage.snapshot({"input": 100, "output": 3, "totalTokens": 103})  # cumulative within the open message
    usage.message_end(U1)
    usage.turn_end(U1)  # the repeat of the message just counted
    usage.snapshot({"input": 150, "output": 1})
    usage.turn_end(None)  # no message_end: the open snapshot counts
    usage.agent_end(U2)  # already counted in this run: not again
    assert usage.messages == 2
    assert usage.as_dict()["input"] == 250 and usage.as_dict()["totalTokens"] == 155
    # A run that only reports usage in its agent_end (sparse stream) still counts once.
    usage.run_started()
    usage.agent_end(U2)
    out = usage.as_dict()
    assert usage.messages == 3 and out["input"] == 400 and out["input_tokens"] == 400 and out["output_tokens"] == 31
    assert out["cost"]["total"] == pytest.approx(0.003 + 0.0055)
    assert PiTurnUsage().as_dict() == {} and PiTurnUsage().cost() == {}


def test_multi_message_turn_sums_usage_and_cost(tmp_path, replay, workspace):
    """P2-11: the adapter used to overwrite the usage/cost with the last message (and take `input_tokens`
    from the first one); a turn with two assistant messages must report their sum."""
    factory = replay(_transcript("multi_message_usage", MULTI_MESSAGE_TURN))
    adapter = PiAdapter(pi_bin=make_stub_bin(tmp_path / "bin", "pi"))
    try:
        res = adapter.run_turn("Fix the parser", run_key="room_pi:pi", workspace_path=str(workspace),
                               access_mode="full-access", timeout=60, idle_timeout=60)
    finally:
        adapter.close()
    factory.assert_complete()
    usage = res["usage"]
    assert (usage["input"], usage["output"], usage["cacheRead"], usage["cacheWrite"], usage["totalTokens"]) == (
        250, 30, 100, 5, 385)
    assert (usage["input_tokens"], usage["output_tokens"]) == (250, 30)
    assert res["cost"]["total"] == pytest.approx(0.0085) and usage["cost"]["total"] == pytest.approx(0.0085)
    assert res["response"] == "Fixed." and res["turns_completed"] == 2
    assert res["tool_calls"] == [{"tool_call_id": "tc1", "tool_name": "read", "status": "completed"}]


def test_native_session_reports_the_summed_usage(tmp_path, replay, workspace):
    factory = replay(_transcript("multi_message_usage_session", MULTI_MESSAGE_TURN))
    adapter = PiAdapter(pi_bin=make_stub_bin(tmp_path / "bin", "pi"))
    inst = registry.build_instance(default_instance_spec("pi"), adapter=adapter)
    try:
        session = inst.open_session(SeatRef("room_pi", "pi"))
        assert isinstance(session, PiSeatSession)
        events = _run(session, _turn(workspace, "Fix the parser"))
    finally:
        adapter.close()
    factory.assert_complete()
    assert events[0] == TurnStarted("room_pi:pi")
    assert SessionBound("ses_pi_sum", TRANSPORT) in events
    assert [e.text for e in events if isinstance(e, TextSnapshot)][-1].endswith("Fixed.")
    assert events[-1].details["response"] == "Fixed."
    (report,) = [e for e in events if isinstance(e, UsageReport)]
    assert report.usage == Usage(input_tokens=250, output_tokens=30, total_tokens=385, cache_read_tokens=100,
                                 cache_write_tokens=5, cost_usd=pytest.approx(0.0085))
    assert events[-1].status == "completed" and events[-1].disposition == "reusable"


# --------------------------------------------------------------------------- failure classification


class _RaisingPi:
    """`PiAdapter` stand-in whose turn ends with `error`."""

    def __init__(self, error: BaseException) -> None:
        self.error = error
        self.cancelled: List[str] = []

    def run_turn(self, prompt: str, **kw: Any) -> Dict[str, Any]:
        kw["on_delta"]("partial", "partial")
        raise self.error

    def cancel(self, run_key: str) -> bool:
        self.cancelled.append(run_key)
        return True


_SPENT = {"input": 7, "output": 2, "totalTokens": 9, "cost": {"total": 0.001}}


@pytest.mark.parametrize("error, status, cls, disposition", [
    (TurnExecutionError("Pi turn failed: rate limit 429", exit_code=None, usage=_SPENT), "failed", "usage_limit",
     "reusable"),
    (TurnExecutionError("Pi turn settlement not confirmed", outcome_unknown=True, usage=_SPENT), "failed",
     "outcome_unknown", "broken"),
    (SessionResumeError("Pi session ses_x not found"), "failed", "session_lost", "broken"),
    (PermissionError("workspace-edit is unavailable"), "failed", "access_blocked", "reusable"),
    (TurnTimeoutError("Pi idle timeout", outcome_unknown=True, usage=_SPENT), "interrupted", "timeout", "broken"),
    (TurnCancelledError("Pi cancelled", usage=_SPENT), "cancelled", None, "reusable"),
    (RuntimeError("Pi RPC process exited unexpectedly (code 2)"), "failed", "provider_error", "reusable"),
])
def test_native_session_classifies_failures(error, status, cls, disposition, workspace):
    inst = registry.build_instance(default_instance_spec("pi"), adapter=_RaisingPi(error))
    events = _run(inst.open_session(SeatRef("room_pi", "pi")), _turn(workspace, "go"))
    end = events[-1]
    assert (end.status, end.disposition, end.error) == (status, disposition, error)
    if cls is None:
        assert end.failure is None
    else:
        assert isinstance(end.failure, ProviderFailure) and end.failure.cls == cls
    reports = [e.usage for e in events if isinstance(e, UsageReport)]
    assert reports == ([Usage(7, 2, 9, cost_usd=0.001)] if getattr(error, "usage", None) else [])


class _BindingPi(_RaisingPi):
    """`_RaisingPi` that binds its Pi session first and records which warm sessions were retired."""

    def __init__(self, error: BaseException) -> None:
        super().__init__(error)
        self.retired: List[str] = []

    def run_turn(self, prompt: str, **kw: Any) -> Dict[str, Any]:
        kw["on_session_bound"]("ses_warm", TRANSPORT)
        return super().run_turn(prompt, **kw)

    def reset_warm_session(self, session_id: str) -> None:
        self.retired.append(session_id)


@pytest.mark.parametrize("error, retired", [
    (TurnExecutionError("Pi did not acknowledge the prompt", outcome_unknown=True), ["ses_warm"]),
    (TurnTimeoutError("Pi idle timeout", outcome_unknown=True), ["ses_warm"]),
    (SessionResumeError("Pi session ses_warm not found"), ["ses_warm"]),
    (TurnCancelledError("Pi cancelled", outcome_unknown=True), ["ses_warm"]),
    (TurnExecutionError("Pi turn failed: boom"), []),  # reusable: the warm process keeps serving the seat
    (TurnCancelledError("Pi cancelled"), []),
])
def test_a_broken_terminal_retires_the_warm_session_centrally(error, retired, workspace):
    """`base.run_turn` evaluates `TurnTerminal.disposition`: a `broken` turn retires the seat's warm provider
    state through `reset_warm_session` (for Pi: its warm `pi --mode rpc` process), whatever the adapter did."""
    adapter = _BindingPi(error)
    inst = registry.build_instance(default_instance_spec("pi"), adapter=adapter)
    with pytest.raises(type(error)):
        run_turn(inst.open_session(SeatRef("room_pi", "pi")), _turn(workspace, "go"), TurnCallbacks())
    assert adapter.retired == retired


def test_a_failing_retirement_never_masks_the_turn_error(workspace):
    error = TurnExecutionError("Pi did not acknowledge the prompt", outcome_unknown=True)
    adapter = _BindingPi(error)

    def broken_reset(session_id: str) -> None:
        raise OSError("pool is gone")

    adapter.reset_warm_session = broken_reset  # type: ignore[method-assign]
    inst = registry.build_instance(default_instance_spec("pi"), adapter=adapter)
    handler = _Records()
    provider_base.logger.addHandler(handler)
    try:
        with pytest.raises(TurnExecutionError) as info:
            run_turn(inst.open_session(SeatRef("room_pi", "pi")), _turn(workspace, "go"), TurnCallbacks())
    finally:
        provider_base.logger.removeHandler(handler)
    assert info.value is error
    assert any(r.levelno == logging.WARNING and "retire the warm session" in r.getMessage() for r in handler.records)


def test_failed_pi_turn_carries_partial_usage_and_classifies_the_rate_limit(tmp_path, replay, workspace):
    factory = replay(_transcript("rate_limited", [
        *_turn_opening("Profile it"),
        _emit({"type": "agent_start"}),
        _emit({"type": "message_update", "usage": {"input": 12, "output": 1, "totalTokens": 13},
               "assistantMessageEvent": {"type": "text_delta", "contentIndex": 0, "delta": "Partial"}}),
        _emit({"type": "message_end", "message": dict(_assistant("Partial", None, stop="error"),
                                                      errorMessage="429 rate limit exceeded")}),
        _emit({"type": "agent_end", "messages": []}),
        *_settlement(),
    ]))
    adapter = PiAdapter(pi_bin=make_stub_bin(tmp_path / "bin", "pi"))
    inst = registry.build_instance(default_instance_spec("pi"), adapter=adapter)
    try:
        events = _run(inst.open_session(SeatRef("room_pi", "pi")), _turn(workspace, "Profile it"))
    finally:
        adapter.close()
    factory.assert_complete()
    end = events[-1]
    assert end.status == "failed" and end.failure.cls == "usage_limit" and end.failure.retryable
    assert isinstance(end.error, TurnExecutionError) and end.error.partial_text == "Partial"
    assert [e.usage for e in events if isinstance(e, UsageReport)] == [Usage(12, 1, 13)]


# --------------------------------------------------------------------------- native driver and instances


class _FlaglessPi:
    """A minimal adapter stand-in: capabilities come from the driver, never from adapter attributes."""

    def __init__(self) -> None:
        self.calls: List[Dict[str, Any]] = []

    def run_turn(self, prompt: str, **kw: Any) -> Dict[str, Any]:
        self.calls.append(kw)
        return {"response": "ok", "thread_id": "s"}


def test_pi_runs_on_its_native_driver(workspace):
    driver = registry.DRIVERS["pi"]
    assert type(driver) is PiProviderDriver
    adapter = _FlaglessPi()
    inst = registry.build_instance(default_instance_spec("pi"), adapter=adapter)
    # Capabilities are declared by the driver, never derived from adapter flags.
    assert inst.capabilities == registry.capabilities_for("pi") and inst.capabilities.timeout_policy.progress_deadline
    _run(inst.open_session(SeatRef("r", "s")), _turn(workspace, "go", max_timeout_s=0))
    assert adapter.calls[0]["max_timeout"] == 0
    assert registry.turn_extras(inst, inst.capabilities, {"slash": {"name": "review"}, "goal_mode": True}) == {}
    ro = registry.access_policy(inst, "read-only", approval_bridge_enabled=True)
    assert ro["blocks_file_writes"] is True and "--no-mcp" in ro["cli_flags"]
    assert registry.access_policy(inst, "workspace-edit", approval_bridge_enabled=True)["blocked"] is True
    with pytest.raises(ValueError, match="unsupported turn extras"):
        inst.open_session(SeatRef("r", "s")).start_turn(_turn(workspace, "go", extras={"warm": True}), lambda e: None)


FAKE_PI = r"""
import json, os, sys

def send(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()

tier = os.environ.get("PI_TIER", "-")
for raw in sys.stdin:
    cmd = json.loads(raw)
    cid, kind = cmd.get("id"), cmd.get("type")
    if kind == "get_state":
        send({"type": "response", "id": cid, "command": "get_state", "success": True,
              "data": {"sessionId": "ses_" + tier, "isStreaming": False, "pendingMessageCount": 0}})
    elif kind == "prompt":
        send({"type": "response", "id": cid, "command": "prompt", "success": True, "data": {"disposition": "started"}})
        text = "tier=%s or=%s codex=%s" % (tier, "set" if os.environ.get("OPENROUTER_API_KEY") else "unset",
                                           "leaked" if os.environ.get("CODEX_API_KEY") else "scrubbed")
        send({"type": "agent_start"})
        send({"type": "message_end", "message": {"role": "assistant", "content": [{"type": "text", "text": text}],
                                                 "usage": {"input": 1, "output": 1, "totalTokens": 2}}})
        send({"type": "agent_end", "messages": []})
        send({"type": "agent_settled"})
    else:
        send({"type": "response", "id": cid, "command": kind, "success": True})
"""


def test_multi_instance_pi_honours_each_instance_overlay(tmp_path, monkeypatch, workspace):
    isolate_env(monkeypatch, tmp_path)
    fake = tmp_path / "bin" / "pi"
    fake.parent.mkdir(parents=True, exist_ok=True)
    fake.write_text(f"#!{sys.executable}\n{FAKE_PI}", encoding="utf-8")
    fake.chmod(0o755)
    monkeypatch.setenv("CONCILE_PI_BIN", str(fake))
    monkeypatch.setenv("CODEX_API_KEY", "codex-secret-not-for-pi")
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    data_dir = tmp_path / "data"
    specs = [
        validate_instance(instance_id="pi-fast", driver="pi", label="Pi fast", env=[{"name": "PI_TIER", "value": "fast"}]),
        validate_instance(instance_id="pi-deep", driver="pi", label="Pi deep",
                          env=[{"name": "PI_TIER", "value": "deep"},
                               {"name": "OPENROUTER_API_KEY", "ref": "env:TEST_PI_OR_SECRET"}]),
    ]
    environ = {"TEST_PI_OR_SECRET": "or-secret-value"}
    bound = [registry.bind_instance(spec, default_adapters={}, data_dir=data_dir, approval_bridge_enabled=True,
                                    on_change=lambda: None, environ=environ) for spec in specs]
    adapters = [adapter for _, adapter in bound]
    try:
        texts = {}
        for inst, adapter in bound:
            assert isinstance(adapter, PiAdapter) and inst.adapter is adapter
            assert adapter._default_session_dir == str(data_dir / "pi_sessions")
            events = _run(inst.open_session(SeatRef("room_pi", inst.instance_id)),
                          _turn(workspace, "which tier?", run_key=f"room_pi:{inst.instance_id}"))
            assert events[-1].status == "completed", events[-1]
            texts[inst.instance_id] = events[-1].details["response"]
            assert events[-1].details["session_id"] == "ses_" + inst.instance_id.split("-")[1]
        assert texts == {"pi-fast": "tier=fast or=unset codex=scrubbed", "pi-deep": "tier=deep or=set codex=scrubbed"}
        assert adapters[0] is not adapters[1]
    finally:
        for adapter in adapters:
            adapter.close()


# --------------------------------------------------------------------------- transport failure isolation
# (successors of the hand-rolled reader tests: the guarantees now come from `JsonRpcConnection`)


class _Records(logging.Handler):
    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self.records: List[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


@pytest.fixture
def transport_log():
    handler = _Records()
    rpc_connection.logger.addHandler(handler)
    try:
        yield handler
    finally:
        rpc_connection.logger.removeHandler(handler)


def test_a_failing_event_is_logged_and_later_events_are_still_handled(tmp_path, replay, transport_log, monkeypatch):
    monkeypatch.setattr(rpc_connection, "_LOG_LIMIT", RateLimiter(30.0))  # fresh per-key rate limits
    factory = replay(_transcript("poison_event", [
        _emit({"type": "poison"}),
        _emit({"type": "poison"}),
        _emit({"type": "agent_start"}),
        _expect({"id": {"$capture": "state"}, "type": "get_state"}),
        _emit({"type": "response", "id": {"$ref": "state"}, "command": "get_state", "success": True,
               "data": _IDLE_STATE}),
        {"type": "runtime_exit", "trigger": "stdin_eof", "code": 0},
    ]))
    client = pi_adapter.PiRpcClient(pi_bin=make_stub_bin(tmp_path / "bin", "pi"))
    tracker = pi_adapter._PiTurnTracker(on_delta=None, on_thinking=None, on_status=None)
    handled: List[str] = []

    def handle(rtype: str, rec: Dict[str, Any]) -> None:
        if rtype == "poison":
            raise KeyError("injected malformed record")
        handled.append(rtype)

    monkeypatch.setattr(tracker, "handle", handle)
    client._active_tracker = tracker
    try:
        client.get_state(timeout=10)  # keyed: answered only after the three earlier events were handled
        assert handled == ["agent_start"] and client.session_id == "ses_pi_sum"
    finally:
        client.close()
    factory.assert_complete()
    warnings = [r for r in transport_log.records if "handler for notification" in r.getMessage()]
    assert len(warnings) == 1, "the per-event warning is rate-limited"
    assert warnings[0].levelno == logging.WARNING and warnings[0].exc_info is not None


def test_process_exit_fails_the_pending_command_with_exit_code_and_stderr(tmp_path, replay):
    factory = replay(_transcript("exit_while_pending", [
        _expect({"id": {"$capture": "state"}, "type": "get_state"}),
        {"type": "emit_inbound", "stream": "stderr", "raw": "pi backend exploded"},
        {"type": "runtime_exit", "trigger": "self", "code": 3},
    ]))
    client = pi_adapter.PiRpcClient(pi_bin=make_stub_bin(tmp_path / "bin", "pi"))
    try:
        with pytest.raises(RpcConnectionClosed) as info:
            client.get_state(timeout=10)
        assert info.value.exit_code == 3 and "pi backend exploded" in str(info.value)
        assert not client.is_alive() and "pi backend exploded" in client.stderr_tail()
        with pytest.raises(RuntimeError, match="not running"):
            client._command("get_state", timeout=1)
    finally:
        client.close()
    factory.assert_complete()
