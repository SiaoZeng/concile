"""Task 3D: Codex on the shared JSON-RPC transport, the generated protocol digest and the native seat session.

* Transport integration: the client runs on `JsonRpcConnection` (no hand-rolled reader / pending map), seats are
  dispatched on their own lanes (a slow consumer of one seat never blocks another), a process that exits right
  after its final frame still completes the turn, `serverRequest/resolved` suppresses a late answer.
* Delta performance: streamed text costs linear, not quadratic time.
* Schema: every method the adapter names exists in the digest generated from the installed CLI, the params it
  sends match the digest, the generator itself works on a schema bundle.
* Native session (Anhang A.3 for Codex): exactly one terminal event, Stop only after `TurnStarted`, `emit` never
  blocks the reader, `Usage` normalization and `usage_limit` failures with `reset_at`.
"""

from __future__ import annotations

import ast
import importlib.util
import json
import logging
import re
import sys
import threading
import time
import types
from pathlib import Path
from typing import Any, Dict, List

import pytest

from concile import codex_adapter
from concile.codex_adapter import CodexAdapter, CodexAppServerClient, CodexTurnError, _TurnTracker
from concile.providers import registry
from concile.providers.base import (
    ProviderFailure,
    RuntimeRequest,
    SeatRef,
    SessionBound,
    TextSnapshot,
    TurnInput,
    TurnStarted,
    TurnTerminal,
    UsageReport,
)
from concile.providers.codex import protocol
from concile.providers.codex.cli import EXEC_SEND_METHOD, RPC_NAME
from concile.providers.codex.driver import CodexProviderDriver
from concile.providers.codex.session import CodexSeatSession, codex_failure, usage_limit_reset_at
from concile.providers.compat import rate
from concile.providers.instances import default_instance_spec
from concile.providers.transport import JsonRpcConnection
from concile.providers.usage import Usage
from concile.redaction import TurnExecutionError

REPO = Path(__file__).resolve().parents[1]
CODEX_SOURCES = [REPO / "concile" / "codex_adapter.py",
                 *sorted(p for p in (REPO / "concile" / "providers" / "codex").glob("*.py") if p.name != "__init__.py")]

FAKE_APP_SERVER = r'''
import json, sys

LOG = sys.argv[-1]
threads = 0
waiting = {}
limits = {}


def out(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()


def note(method, **params):
    out({"method": method, "params": params})


for raw in sys.stdin:
    msg = json.loads(raw)
    with open(LOG, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(msg) + "\n")
    method, mid, params = msg.get("method"), msg.get("id"), msg.get("params") or {}
    if method is None:
        if mid == "srv-keep":  # our approval was answered: finish the turn
            note("turn/completed", threadId=waiting.pop("srv-keep"),
                 turn={"id": "turn_keep", "status": "completed", "items": []})
        continue
    if mid is None:
        continue
    if method == "thread/start":
        threads += 1
        out({"id": mid, "result": {"thread": {"id": f"thr_{threads}", "turns": []}, "model": "gpt-test"}})
    elif method == "account/rateLimits/read":
        out({"id": mid, "result": {"rateLimits": limits, "rateLimitsByLimitId": None}})
    elif method == "turn/interrupt":
        out({"id": mid, "result": {}})
        tid = waiting.pop(params["turnId"], None)
        if tid:
            note("turn/completed", threadId=tid, turn={"id": params["turnId"], "status": "interrupted", "items": []})
    elif method == "turn/start":
        tid, text = params["threadId"], params["input"][0]["text"]
        word = text.split(":")[0]
        turn = "turn_keep" if word == "approve-keep" else f"turn_{tid}"
        out({"id": mid, "result": {"turn": {"id": turn, "status": "inProgress", "items": []}}})
        note("turn/started", threadId=tid, turn={"id": turn, "status": "inProgress", "items": []})
        if word in ("hello", "many", "final", "exit"):
            count = int(text.split(":")[1]) if word == "many" else 1
            chunks = ["Hello", " world"] if word == "hello" else ["x" * 10] * count if word == "many" else [word]
            for chunk in chunks:
                note("item/agentMessage/delta", threadId=tid, turnId=turn, itemId="m1", delta=chunk)
            if word == "exit":
                sys.exit(3)
            usage = {"totalTokens": 42, "inputTokens": 30, "outputTokens": 12, "cachedInputTokens": 5,
                     "reasoningOutputTokens": 2}
            note("thread/tokenUsage/updated", threadId=tid, turnId=turn,
                 tokenUsage={"total": usage, "last": usage, "modelContextWindow": 1000})
            note("turn/completed", threadId=tid, turn={"id": turn, "status": "completed", "items": []})
            if word == "final":
                sys.exit(0)
        elif word == "limit":
            limits.update(primary={"usedPercent": 100, "windowDurationMins": 300, "resetsAt": 1800000000},
                          secondary={"usedPercent": 40, "windowDurationMins": 10080, "resetsAt": 1800500000})
            note("account/rateLimits/updated", rateLimits=limits)
            note("turn/completed", threadId=tid, turn={"id": turn, "status": "failed", "items": [], "error": {
                "message": "You've hit your usage limit.", "codexErrorInfo": "usageLimitExceeded"}})
        elif word == "wait":
            waiting[turn] = tid
        elif word in ("approve", "approve-keep"):
            rid = "srv-keep" if word == "approve-keep" else "srv-1"
            out({"id": rid, "method": "item/commandExecution/requestApproval", "params": {
                "threadId": tid, "turnId": turn, "itemId": "i1", "startedAtMs": 0, "command": "ls"}})
            if word == "approve":
                note("serverRequest/resolved", threadId=tid, requestId=rid)
                note("turn/completed", threadId=tid, turn={"id": turn, "status": "completed", "items": []})
            else:
                waiting["srv-keep"] = tid
    else:
        out({"id": mid, "result": {}})
'''


@pytest.fixture
def fake_codex(tmp_path: Path):
    """A fake `codex` binary speaking the app-server dialect; returns (binary, frames-received reader)."""
    log = tmp_path / "frames.ndjson"
    script = tmp_path / "fake_app_server.py"
    script.write_text(FAKE_APP_SERVER, encoding="utf-8")
    binary = tmp_path / "codex"
    binary.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@" "{log}"\n', encoding="utf-8")
    binary.chmod(0o755)

    def frames() -> List[Dict[str, Any]]:
        return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()] if log.exists() else []

    return str(binary), frames


@pytest.fixture
def strict_protocol(monkeypatch: pytest.MonkeyPatch):
    """Every request the adapter sends must match the digest of the installed CLI."""
    def check(method: str, params: Any) -> None:
        problems = protocol.request_problems(method, params)
        assert not problems, problems

    monkeypatch.setattr(codex_adapter, "check_request", check)


def _wait_for(predicate: Any, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < deadline, "condition not reached"
        time.sleep(0.01)


# --------------------------------------------------------------------------- transport integration


def test_client_runs_on_the_shared_transport(fake_codex, strict_protocol) -> None:
    binary, frames = fake_codex
    client = CodexAppServerClient(codex_bin=binary)
    try:
        res = client.run_turn("hello", sandbox="danger-full-access", timeout=10, idle_timeout=10)
        assert isinstance(client._conn, JsonRpcConnection) and client._conn.name == RPC_NAME
        for gone in ("_pending", "_reader_loop", "_write_json", "_stderr_loop", "_next_id"):
            assert not hasattr(client, gone), gone
    finally:
        client.close()
    assert res["response"] == "Hello world" and res["usage"]["total_tokens"] == 42
    sent = frames()
    assert [f.get("method") for f in sent] == ["initialize", "initialized", "thread/start", "turn/start"]
    assert all("jsonrpc" not in f for f in sent), "the Codex dialect carries no `jsonrpc` member"
    assert "params" not in sent[1]


def test_a_slow_consumer_of_one_seat_never_blocks_another_seat(fake_codex, strict_protocol) -> None:
    binary, _ = fake_codex
    client = CodexAppServerClient(codex_bin=binary)
    blocked, release = threading.Event(), threading.Event()
    results: Dict[str, Any] = {}

    def slow_delta(full: str, _chunk: str) -> None:
        blocked.set()
        release.wait(10)

    def run(name: str, on_delta: Any) -> None:
        results[name] = client.run_turn("hello", sandbox="danger-full-access", timeout=20, idle_timeout=20,
                                        on_delta=on_delta)

    try:
        slow = threading.Thread(target=run, args=("slow", slow_delta))
        slow.start()
        assert blocked.wait(10), "the slow seat never streamed"
        run("fast", None)  # completes while the other seat's dispatch lane is held by its consumer
        assert results["fast"]["response"] == "Hello world" and "slow" not in results
        release.set()
        slow.join(10)
        assert results["slow"]["response"] == "Hello world"
    finally:
        release.set()
        client.close()


def test_a_process_that_exits_after_its_final_frame_still_completes_the_turn(fake_codex) -> None:
    binary, _ = fake_codex
    client = CodexAppServerClient(codex_bin=binary)
    try:
        assert client.run_turn("final", sandbox="danger-full-access", timeout=10)["response"] == "final"
        _wait_for(lambda: not client.is_connected())
        with pytest.raises(CodexTurnError, match="exited before turn completed") as exc:
            client.run_turn("exit", sandbox="danger-full-access", timeout=10)  # reconnects, then dies mid-turn
        assert exc.value.partial_text == "exit" and exc.value.outcome_unknown is True
    finally:
        client.close()


def test_a_request_codex_resolved_itself_is_never_answered_late(fake_codex) -> None:
    binary, frames = fake_codex
    adapter = CodexAdapter(codex_bin=binary, approval_bridge_enabled=True)
    session = _session(adapter)
    events: List[Any] = []

    def emit(event: Any) -> None:
        events.append(event)
        if isinstance(event, RuntimeRequest) and event.payload.get("provider_request_id") == "srv-keep":
            threading.Thread(target=session.respond, args=(event.request_id, "approve")).start()

    try:
        session.start_turn(_turn("approve", interactive_requests=True, interaction_ttl_s=0.3), emit)
        _wait_for(lambda: not [t for t in threading.enumerate() if t.name.endswith("-srvreq")])
        session.start_turn(_turn("approve-keep", interactive_requests=True), emit)
    finally:
        adapter.close()
    answers = {f["id"]: f for f in frames() if "method" not in f}
    assert "srv-1" not in answers, "resolved by Codex: the bridged answer must be dropped"
    assert answers["srv-keep"]["result"] == {"decision": "accept"}
    assert [e.status for e in events if isinstance(e, TurnTerminal)] == ["completed", "completed"]


# --------------------------------------------------------------------------- delta performance


def _stream(n: int, monkeypatch: pytest.MonkeyPatch) -> int:
    """Characters copied into snapshots while streaming `n` 10-char deltas, one per simulated millisecond."""
    clock = {"now": 1000.0}

    def monotonic() -> float:
        clock["now"] += 0.0005
        return clock["now"]

    monkeypatch.setattr(codex_adapter, "time", types.SimpleNamespace(monotonic=monotonic))
    copied = [0]
    client = CodexAppServerClient(codex_bin="/bin/true")
    tracker = _TurnTracker("thr", lambda full, _chunk: copied.__setitem__(0, copied[0] + len(full)), None, None)
    tracker.turn_id = "turn"
    client._turns_by_thread["thr"] = tracker
    client._turns_by_id["turn"] = tracker
    for _ in range(n):
        client._handle_notification("item/agentMessage/delta",
                                    {"threadId": "thr", "turnId": "turn", "itemId": "m", "delta": "0123456789"})
    assert len(tracker.final_text()) == 10 * n
    return copied[0]


def test_streamed_text_costs_linear_time(monkeypatch: pytest.MonkeyPatch) -> None:
    small, large = _stream(20_000, monkeypatch), _stream(80_000, monkeypatch)
    assert large <= 6 * small, (small, large)  # linear: ~4x for 4x the deltas
    # The same measurement detects the quadratic behaviour of fixed-interval full snapshots.
    monkeypatch.setattr(codex_adapter, "_SNAPSHOT_CHARS_PER_S", float("inf"))
    quad_small, quad_large = _stream(20_000, monkeypatch), _stream(80_000, monkeypatch)
    assert quad_large >= 12 * quad_small, (quad_small, quad_large)


def test_snapshot_reads_are_cached() -> None:
    tracker = _TurnTracker("thr", None, None, None)
    for chunk in ("a", "b", "c"):
        tracker.append_delta(chunk, "m1")
    tracker.append_delta("d", "m2")
    assert tracker.final_text() == "abc\n\nd"
    assert tracker.text.value() is tracker.text.value()


# --------------------------------------------------------------------------- generated protocol digest


_METHOD_RE = re.compile(r"^[a-z][A-Za-z]*(/[A-Za-z_]+)+$")
# Not app-server methods: the journal name of a `codex exec` fallback send and a Concile goal-event name.
_NOT_RPC = {EXEC_SEND_METHOD, "commandExecution/completed"}


def _literals(paths: List[Path]) -> List[str]:
    out: List[str] = []
    for path in paths:
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                out.append(node.value)
    return out


def test_every_method_the_adapter_names_exists_in_the_installed_protocol() -> None:
    named = {v for v in _literals(CODEX_SOURCES) if _METHOD_RE.fullmatch(v)} - _NOT_RPC
    assert {"turn/start", "item/agentMessage/delta", "item/commandExecution/requestApproval"} <= named
    assert not named - protocol.ALL_METHODS, sorted(named - protocol.ALL_METHODS)
    assert set(codex_adapter._NOTIFICATION_HANDLERS) <= protocol.SERVER_NOTIFICATIONS
    assert codex_adapter._BRIDGED_REQUESTS <= protocol.SERVER_REQUESTS
    assert "serverRequest/resolved" in protocol.SERVER_NOTIFICATIONS


def test_requests_the_adapter_sends_match_the_digest() -> None:
    sent = 0
    # The live probe's own requests (`account/read`) are in the digest too (`gen_codex_protocol.SCANNED`).
    for path in [*CODEX_SOURCES, REPO / "scripts" / "live_restart_codex.py"]:
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                    and node.func.attr in ("_request", "_mutating_request") and node.args
                    and isinstance(node.args[0], ast.Constant)):
                continue
            method = node.args[0].value
            assert method in protocol.CLIENT_REQUESTS, method
            params = node.args[1] if len(node.args) > 1 else None
            if isinstance(params, ast.Dict) and all(isinstance(k, ast.Constant) for k in params.keys):
                assert not protocol.request_problems(method, {k.value: None for k in params.keys}), method
                sent += 1
    assert sent >= 10


def test_enums_the_adapter_branches_on_exist() -> None:
    assert codex_adapter._TOOL_ITEM_TYPES | {"agentMessage", "userMessage", "contextCompaction"} <= set(
        protocol.THREAD_ITEM_TYPES)
    assert {"completed", "failed", "interrupted"} <= set(protocol.TURN_STATUSES)
    assert codex_adapter._HALTED_CODEX_GOAL_STATUSES <= {s.lower() for s in protocol.GOAL_STATUSES}
    assert protocol.USAGE_LIMIT_ERROR_INFOS == {"usageLimitExceeded", "rateLimitExceeded",
                                                "apiKeySpendLimitExceeded", "projectSpendLimitExceeded",
                                                "organizationSpendLimitExceeded", "gatewaySpendLimitExceeded"}
    assert protocol.USAGE_LIMIT_ERROR_INFOS <= set(protocol.ERROR_INFOS)


def test_digest_names_a_supported_cli_version_and_stays_small() -> None:
    digest = REPO / "concile" / "providers" / "codex" / "_generated" / "app_server_protocol.py"
    head = digest.read_text(encoding="utf-8").splitlines()[0]
    assert protocol.CODEX_VERSION in head and "generate-json-schema" in head
    assert re.fullmatch(r"codex-cli \d+\.\d+\.\d+", protocol.CODEX_VERSION)
    assert rate("codex", protocol.CODEX_VERSION).startable
    assert digest.stat().st_size < 32 * 1024


class _Records(logging.Handler):
    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self.messages: List[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.messages.append(record.getMessage())


def test_protocol_problems_are_warned_once() -> None:
    assert protocol.request_problems("turn/start", {"input": [], "bogus": 1}) == [
        "`turn/start` misses required param `threadId`", "`turn/start` sends unknown param `bogus`"]
    assert protocol.request_problems("thread/nope", {}) == ["unknown client request `thread/nope`"]
    records = _Records()
    protocol.logger.addHandler(records)  # `concile` loggers do not propagate to the root logger
    try:
        for _ in range(3):
            protocol.check_inbound("test/onlyOnce", request=False)
            protocol.check_request("thread/nope", {})
    finally:
        protocol.logger.removeHandler(records)
    assert len([m for m in records.messages if "test/onlyOnce" in m]) == 1
    assert len([m for m in records.messages if "thread/nope" in m]) == 1


def test_generator_builds_the_digest_from_a_schema_bundle(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    spec = importlib.util.spec_from_file_location("gen_codex_protocol", REPO / "scripts" / "gen_codex_protocol.py")
    gen = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(gen)
    defs = {
        "TurnStartParams": {"required": ["threadId"], "properties": {"threadId": {}, "input": {}}},
        "TurnStatus": {"enum": ["completed", "failed"]}, "ThreadGoalStatus": {"enum": ["active"]},
        "ThreadItem": {"oneOf": [{"properties": {"type": {"enum": ["agentMessage"]}}}]},
        "CodexErrorInfo": {"anyOf": [{"enum": ["usageLimitExceeded"]}, {"required": ["httpConnectionFailed"]}]},
    }
    (tmp_path / "codex_app_server_protocol.v2.schemas.json").write_text(json.dumps({"definitions": defs}))

    def bundle(*methods: str, params: str = "") -> Dict[str, Any]:
        props = {"params": {"$ref": f"#/definitions/{params}"}} if params else {}
        return {"oneOf": [{"properties": {"method": {"enum": [m]}, **props}} for m in methods]}

    for name, body in (("ClientRequest", bundle("turn/start", "other/unused", params="TurnStartParams")),
                       ("ClientNotification", bundle("initialized")), ("ServerRequest", bundle()),
                       ("ServerNotification", bundle("turn/completed"))):
        (tmp_path / f"{name}.json").write_text(json.dumps(body))
    monkeypatch.setattr(gen, "SCANNED", [CODEX_SOURCES[0]])
    namespace: Dict[str, Any] = {}
    exec(compile(gen.build_digest(tmp_path, "codex-cli 9.9.9"), "digest", "exec"), namespace)
    assert namespace["CODEX_VERSION"] == "codex-cli 9.9.9"
    assert namespace["CLIENT_REQUESTS"] == {"turn/start", "other/unused"}
    assert namespace["CLIENT_REQUESTS_PARAMS"] == {"turn/start": (("threadId",), ("input", "threadId"))}
    assert namespace["ERROR_INFOS"] == ("usageLimitExceeded", "httpConnectionFailed")


# --------------------------------------------------------------------------- native session (Anhang A.3)


def _session(adapter: Any) -> CodexSeatSession:
    inst = registry.build_instance(default_instance_spec("codex"), adapter=adapter)
    assert isinstance(inst, registry.Instance) and isinstance(inst.driver, CodexProviderDriver)
    session = inst.open_session(SeatRef("room1", "codex"))
    assert isinstance(session, CodexSeatSession)
    return session


def _turn(prompt: str, **kw: Any) -> TurnInput:
    base = dict(room_id="room1", seat="codex", run_id="run1", run_key="room1:codex", prompt=prompt,
                workspace_path="", access_mode="full-access", model="gpt-test", timeout_s=20, idle_timeout_s=20)
    base.update(kw)
    return TurnInput(**base)


def test_native_session_streams_typed_events_with_normalized_usage(fake_codex, strict_protocol) -> None:
    binary, _ = fake_codex
    adapter = CodexAdapter(codex_bin=binary, approval_bridge_enabled=False)
    events: List[Any] = []
    try:
        _session(adapter).start_turn(_turn("hello"), events.append)
    finally:
        adapter.close()
    kinds = [type(e) for e in events]
    assert kinds[0] is SessionBound and TurnStarted in kinds and kinds[-1] is TurnTerminal
    assert kinds.count(TurnTerminal) == 1 and kinds.index(TurnStarted) < kinds.index(TextSnapshot)
    assert [e for e in events if isinstance(e, TextSnapshot)][-1].text == "Hello world"
    (usage,) = [e.usage for e in events if isinstance(e, UsageReport)]
    assert usage == Usage(input_tokens=30, output_tokens=12, total_tokens=42, cache_read_tokens=5, reasoning_tokens=2,
                          context_window=1000)
    assert events[-1].status == "completed" and events[-1].details["thread_id"] == "thr_1"


def test_usage_limit_failures_carry_codex_reset_time(fake_codex) -> None:
    binary, _ = fake_codex
    adapter = CodexAdapter(codex_bin=binary, approval_bridge_enabled=False)
    events: List[Any] = []
    try:
        _session(adapter).start_turn(_turn("limit"), events.append)
    finally:
        adapter.close()
    terminal = events[-1]
    assert isinstance(terminal, TurnTerminal) and terminal.status == "failed" and terminal.disposition == "reusable"
    assert terminal.failure == ProviderFailure("usage_limit", terminal.failure.message, code="usageLimitExceeded",
                                               retryable=True, reset_at=1800000000.0)
    assert sum(isinstance(e, TurnTerminal) for e in events) == 1


def test_codex_failure_classification() -> None:
    limited = {"primary": {"usedPercent": 100, "resetsAt": 1700000000},
               "secondary": {"usedPercent": 100, "resetsAt": 1700009000}}
    assert usage_limit_reset_at(limited) == 1700009000.0
    assert usage_limit_reset_at({"primary": {"usedPercent": 10, "resetsAt": 1}}) is None
    assert usage_limit_reset_at({"rateLimitReachedType": "x", "primary": {"usedPercent": 10, "resetsAt": 5}}) == 5.0
    rate_limited = CodexTurnError("Codex turn failed: slow down", error_info="rateLimitExceeded", rate_limits=limited)
    assert codex_failure(rate_limited).cls == "usage_limit" and codex_failure(rate_limited).reset_at == 1700009000.0
    http = CodexTurnError("Codex turn failed: 502", error_info={"httpConnectionFailed": {"httpStatusCode": 502}})
    assert codex_failure(http).cls == "provider_error"
    unknown = CodexTurnError("lost", error_info="usageLimitExceeded", outcome_unknown=True)
    assert codex_failure(unknown).cls == "outcome_unknown"
    assert codex_failure(TurnExecutionError("You've hit your usage limit")).reset_at is None


def test_stop_before_turn_started_never_reaches_codex(fake_codex) -> None:
    binary, frames = fake_codex
    adapter = CodexAdapter(codex_bin=binary, approval_bridge_enabled=False)
    session = _session(adapter)
    events: List[Any] = []
    interrupted: List[bool] = []

    def emit(event: Any) -> None:
        events.append(event)
        if isinstance(event, SessionBound):  # thread bound, `turn/start` not sent yet
            interrupted.append(session.interrupt())

    try:
        session.start_turn(_turn("wait"), emit)
    finally:
        adapter.close()
    assert interrupted == [False], "before TurnStarted a Stop is only marked locally"
    assert not any(isinstance(e, TurnStarted) for e in events)
    assert events[-1].status == "cancelled" and events[-1].disposition == "reusable"
    assert [f.get("method") for f in frames()] == ["initialize", "initialized", "thread/start"]


def test_stop_after_turn_started_interrupts_the_codex_turn(fake_codex) -> None:
    binary, frames = fake_codex
    adapter = CodexAdapter(codex_bin=binary, approval_bridge_enabled=False)
    session = _session(adapter)
    events: List[Any] = []
    done = threading.Event()

    def run() -> None:
        session.start_turn(_turn("wait"), events.append)
        done.set()

    try:
        threading.Thread(target=run).start()
        _wait_for(lambda: any(isinstance(e, TurnStarted) for e in events))
        started = next(e for e in events if isinstance(e, TurnStarted))
        assert session.interrupt("some-other-turn") is False
        assert session.interrupt(started.provider_turn_id) is True
        assert done.wait(15)
    finally:
        adapter.close()
    assert events[-1].status == "cancelled" and sum(isinstance(e, TurnTerminal) for e in events) == 1
    assert "turn/interrupt" in [f.get("method") for f in frames()]


def test_emit_never_blocks_the_reader(fake_codex) -> None:
    binary, _ = fake_codex
    adapter = CodexAdapter(codex_bin=binary, approval_bridge_enabled=False)
    slow, fast = _session(adapter), _session(adapter)
    held, release = threading.Event(), threading.Event()
    slow_events: List[Any] = []
    fast_events: List[Any] = []

    def slow_emit(event: Any) -> None:
        slow_events.append(event)
        if isinstance(event, TextSnapshot):
            held.set()
            release.wait(10)

    slow_turn = threading.Thread(target=slow.start_turn, args=(_turn("hello", seat="a", run_key="room1:a"), slow_emit))
    try:
        slow_turn.start()
        assert held.wait(10)
        fast.start_turn(_turn("hello", seat="b", run_key="room1:b"), fast_events.append)
        assert fast_events[-1].status == "completed" and not any(isinstance(e, TurnTerminal) for e in slow_events)
        release.set()
        slow_turn.join(10)
        assert slow_events[-1].status == "completed"
    finally:
        release.set()
        adapter.close()


def test_turn_extras_and_room_steering_are_the_drivers() -> None:
    driver = registry.DRIVERS["codex"]
    assert isinstance(driver, CodexProviderDriver)
    facts = {"slash": {"name": "goal"}, "goal_mode": 1, "budget_tokens": 5, "on_mutating_send": print}
    assert driver.turn_extras(registry.capabilities_for("codex"), facts) == {
        "slash_command": {"name": "goal"}, "goal_mode": True, "budget_tokens": 5, "on_mutating_send": print}
    with pytest.raises(ValueError, match="unsupported turn extras"):
        _session(CodexAdapter(codex_bin="/bin/true")).start_turn(_turn("x", extras={"agent": "a"}), lambda e: None)
