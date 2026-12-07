"""`concile.providers.transport.rpc_connection.JsonRpcConnection` (plan v1.1 task 3C, pattern M4).

Every test drives the real connection against `replay.fake_popen` processes (real OS pipes,
transcript-driven child). Interleavings are ordered with `ReplayGates` labels and
`threading.Event`s; no test sleeps. The only real wait is the request-timeout test, whose late
answer is held back by a gate until the timeout has fired. The leader-exit tests at the end spawn real
Python children, because they need a descendant in the child's process group that inherits stdout.
"""

from __future__ import annotations

import itertools
import logging
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

import pytest

ROOT = Path(__file__).resolve().parents[1]
for _p in (ROOT, ROOT / "tests"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from concile import jsonrpc
from concile.proc_utils import popen_group_kwargs
from concile.providers.transport import (
    CONNECTION_CLOSED,
    DEFERRED,
    OVERLOADED,
    Inbound,
    JsonRpcCodec,
    JsonRpcConnection,
    RpcCancelled,
    RpcConnectionClosed,
    RpcError,
    RpcHandlerError,
    RpcRemoteError,
    RpcTimeout,
)
from concile.providers.transport.rpc_connection import _safe_tail, _StderrTail

from replay.fake_popen import FakePopen, ReplayProcessFactory
from replay.gates import DEFAULT_TIMEOUT, ReplayGates, join_thread, wait_event
from replay.transcript import dump_transcript, parse_transcript

GUARD = DEFAULT_TIMEOUT  # failure guard only; never orders events
SECRET = "sk-" + "Zq9" * 10
_names = itertools.count(1)


# --------------------------------------------------------------------------- transcript helpers
def expect(frame: Any, *, label: Optional[str] = None, match: str = "exact") -> Dict[str, Any]:
    entry: Dict[str, Any] = {"type": "expect_outbound", "frame": frame, "match": match}
    if label:
        entry["label"] = label
    return entry


def emit(frame: Any, *, label: Optional[str] = None) -> Dict[str, Any]:
    entry: Dict[str, Any] = {"type": "emit_inbound", "frame": frame}
    if label:
        entry["label"] = label
    return entry


def emit_raw(text: str, *, stream: str = "stdout", label: Optional[str] = None) -> Dict[str, Any]:
    entry: Dict[str, Any] = {"type": "emit_inbound", "raw": text, "stream": stream}
    if label:
        entry["label"] = label
    return entry


def exit_on_eof(code: int = 0) -> Dict[str, Any]:
    return {"type": "runtime_exit", "trigger": "stdin_eof", "code": code}


def req(req_id: Any, method: str, params: Any = None) -> Dict[str, Any]:
    frame: Dict[str, Any] = {"jsonrpc": "2.0", "id": req_id, "method": method}
    if params is not None:
        frame["params"] = params
    return frame


def note(method: str, params: Any = None) -> Dict[str, Any]:
    frame: Dict[str, Any] = {"jsonrpc": "2.0", "method": method}
    if params is not None:
        frame["params"] = params
    return frame


def ok(req_id: Any, result: Any) -> Dict[str, Any]:
    return jsonrpc.ok(req_id, result)


def err(req_id: Any, code: int, message: Any) -> Dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}


def session_key(method: str, params: Any) -> Any:
    return params.get("sessionId") if isinstance(params, dict) else None


class GatedStdin:
    """Stdin wrapper whose first write blocks until released (makes the writer's queue observable)."""

    def __init__(self, inner: Any) -> None:
        self._inner = inner
        self.entered = threading.Event()
        self.release = threading.Event()
        self._first = True

    def write(self, data: Any) -> int:
        if self._first:
            self._first = False
            self.entered.set()
            wait_event(self.release, "release of the gated stdin write")
        return self._inner.write(data)

    def flush(self) -> None:
        self._inner.flush()

    def close(self) -> None:
        self._inner.close()


class BrokenStdin:
    """Stdin whose writes fail like a pipe whose reader died."""

    def __init__(self, inner: Any) -> None:
        self._inner = inner

    def write(self, data: Any) -> int:
        raise BrokenPipeError(32, "Broken pipe")

    def flush(self) -> None:
        self._inner.flush()

    def close(self) -> None:
        self._inner.close()


class LogRecords(logging.Handler):
    def __init__(self) -> None:
        super().__init__(logging.DEBUG)
        self.records: List[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)

    def text(self) -> str:
        return "\n".join(self.format(r) for r in self.records)


@pytest.fixture
def rpc():
    made: List[Any] = []

    def _make(entries: List[Dict[str, Any]], *, gates: Optional[ReplayGates] = None, text: bool = False,
              protocol: str = "jsonrpc-stdio", wrap_stdin: Optional[Callable[[Any], Any]] = None,
              start: bool = True, **kwargs: Any):
        header = {"provider": "rpc-test", "protocol": protocol, "scenario": "connection", "version": "hand-authored"}
        transcript = parse_transcript(dump_transcript(header, entries), source="<rpc-test>")
        factory = ReplayProcessFactory([transcript], gates=gates)
        proc: FakePopen = factory.popen_class(["fake-rpc"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                              stderr=subprocess.PIPE, text=text, bufsize=1 if text else -1)
        if wrap_stdin is not None:
            proc.stdin = wrap_stdin(proc.stdin)
        kwargs.setdefault("close_grace", 1.0)
        conn = JsonRpcConnection(proc, name=f"t{next(_names)}", **kwargs)
        made.append((conn, factory))
        if start:
            conn.start()
        return conn, factory, proc

    yield _make
    for conn, factory in made:
        conn.close()
        factory.close()
        leftover = [t.name for t in threading.enumerate() if t.name.startswith(f"concile-rpc-{conn.name}-")]
        assert not leftover, f"connection threads outlived close(): {leftover}"


# --------------------------------------------------------------------------- routing
def test_routes_responses_notifications_and_server_requests(rpc) -> None:
    conn, factory, proc = rpc([
        expect(req(1, "initialize", {"v": 1})),
        emit(note("progress", {"n": 1})),
        emit(req("srv-1", "fs/read", {"path": "a.txt"})),
        expect(ok("srv-1", {"content": "A"})),
        emit(req(7, "terminal/create", {})),
        expect(err(7, jsonrpc.METHOD_NOT_FOUND, {"$contains": "terminal/create"})),
        emit(note("unhandled/notification")),
        emit(ok(1, {"ok": True})),
        exit_on_eof(),
    ], start=False)
    seen: List[Any] = []
    progressed = threading.Event()

    def on_progress(n: Any) -> None:
        seen.append((n.method, n.params))
        progressed.set()

    conn.on_notification("progress", on_progress)
    conn.on_request("fs/read", lambda r: {"content": "A"} if r.params == {"path": "a.txt"} else None)
    conn.start()

    assert conn.request("initialize", {"v": 1}, timeout=GUARD) == {"ok": True}
    wait_event(progressed, "progress notification")
    assert seen == [("progress", {"n": 1})]
    conn.close()
    factory.assert_complete()
    assert proc.returncode == 0
    assert conn.termination is not None and conn.termination.reason == "connection closed"
    assert conn.termination.exit_code == 0


def test_codex_dialect_without_version_member_over_text_pipes(rpc) -> None:
    conn, factory, _ = rpc([
        expect({"id": 1, "method": "initialize", "params": {"clientInfo": {"name": "concile"}}}),
        expect({"method": "initialized"}),
        emit({"id": 0, "method": "item/commandExecution/requestApproval", "params": {"threadId": "t1"}}),
        expect({"id": 0, "error": {"code": -32000, "message": "No authorized handler for this server request."}}),
        emit({"id": 1, "result": {"userAgent": "codex"}}),
        exit_on_eof(),
    ], text=True, codec=JsonRpcCodec(include_version=False), start=False)

    def deny(_request: Any) -> Any:
        raise RpcHandlerError(-32000, "No authorized handler for this server request.")

    conn.on_request(None, deny)
    conn.start()
    pending = conn.send_request("initialize", {"clientInfo": {"name": "concile"}})
    conn.notify("initialized")
    assert pending.result(GUARD) == {"userAgent": "codex"}
    conn.close()
    factory.assert_complete()


def test_remote_error_is_typed_and_redacted(rpc) -> None:
    conn, factory, _ = rpc([
        expect(req(1, "session/new", {})),
        emit({"jsonrpc": "2.0", "id": 1, "error": {"code": -32002, "message": f"auth failed token={SECRET}",
                                                     "data": {"authMethods": ["oauth"]}}}),
        exit_on_eof(),
    ])
    with pytest.raises(RpcRemoteError) as info:
        conn.request("session/new", {}, timeout=GUARD)
    assert info.value.code == -32002 and info.value.method == "session/new"
    assert info.value.data == {"authMethods": ["oauth"]}
    assert SECRET not in str(info.value) and SECRET not in info.value.rpc_message
    conn.close()
    factory.assert_complete()


# --------------------------------------------------------------------------- termination
@pytest.mark.parametrize("exit_entry, exit_code", [
    ({"type": "runtime_exit", "code": 3}, 3),
    ({"type": "runtime_exit", "signal": "SIGKILL"}, -9),
])
def test_pending_requests_fail_once_on_crash_with_redacted_stderr_tail(rpc, exit_entry, exit_code) -> None:
    conn, factory, _ = rpc([
        expect(req(1, "a", {})),
        expect(req(2, "b", {})),
        emit_raw(f"fatal: token={SECRET}", stream="stderr"),
        emit_raw("panic: worker crashed", stream="stderr"),
        exit_entry,
    ])
    closed: List[RpcConnectionClosed] = []
    conn.on_close(closed.append)
    first, second = conn.send_request("a", {}), conn.send_request("b", {})

    for pending in (first, second):
        with pytest.raises(RpcConnectionClosed) as info:
            pending.result(GUARD)
        assert info.value is conn.termination  # one error instance, settled exactly once
    error = conn.termination
    assert error is not None and error.exit_code == exit_code and error.code == CONNECTION_CLOSED
    assert error.reason == "process exited"
    assert "panic: worker crashed" in error.stderr_tail and "panic: worker crashed" in str(error)
    assert SECRET not in error.stderr_tail and SECRET not in str(error) and "<REDACTED>" in error.stderr_tail
    assert closed == [error]
    assert conn.pending_count() == 0

    with pytest.raises(RpcConnectionClosed) as late:  # writes after termination fail fast
        conn.send_request("c", {})
    assert late.value is error
    conn.close()
    conn.close()
    assert closed == [error] and conn.termination is error
    late_callback: List[RpcConnectionClosed] = []
    conn.on_close(late_callback.append)  # registered after termination: runs at once
    assert late_callback == [error]
    factory.assert_complete()


def test_termination_runs_once_under_concurrent_close(rpc) -> None:
    conn, factory, proc = rpc([expect(req(1, "slow", {}), label="sent"), exit_on_eof(0)], gates=ReplayGates())
    calls: List[RpcConnectionClosed] = []
    conn.on_close(calls.append)
    pending = conn.send_request("slow", {})
    factory.gates.wait_passed("sent")

    start = threading.Barrier(4)

    def closer() -> None:
        start.wait(GUARD)
        conn.close()

    threads = [threading.Thread(target=closer, name=f"closer-{i}") for i in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        join_thread(thread, "concurrent close()")
    assert len(calls) == 1 and calls[0] is conn.termination
    with pytest.raises(RpcConnectionClosed) as info:
        pending.result(GUARD)
    assert info.value is calls[0]
    assert proc.returncode == 0  # stdin EOF let the child exit on its own
    factory.assert_complete()


def test_stdin_write_failure_terminates_and_fails_pending(rpc) -> None:
    conn, factory, proc = rpc([{"type": "runtime_exit", "trigger": "signal"}], wrap_stdin=BrokenStdin)
    pending = conn.send_request("never/written", {})
    with pytest.raises(RpcConnectionClosed) as info:
        pending.result(GUARD)
    assert info.value.reason == "stdin write failed"
    assert conn.wait_closed(GUARD)
    with pytest.raises(RpcConnectionClosed):
        conn.notify("after/failure")
    conn.close()
    assert proc.returncode is not None and proc.returncode < 0  # terminate_tree signalled the child
    factory.assert_complete()


# --------------------------------------------------------------------------- stderr tail
def test_stderr_tail_is_bounded_and_redacted(rpc) -> None:
    lines = [emit_raw(f"noise line {i:02d} " + "x" * 20, stream="stderr") for i in range(30)]
    conn, factory, _ = rpc([
        *lines,
        emit_raw("word " * 200 + f"Authorization: Bearer {SECRET}", stream="stderr"),
        emit_raw("last line: done", stream="stderr"),
        {"type": "runtime_exit", "code": 1},
    ], stderr_tail_chars=200)
    assert conn.wait_closed(GUARD)
    tail = conn.stderr_tail()
    assert len(tail) <= 200
    assert tail.endswith("last line: done\n")
    assert "noise line 00" not in tail
    assert SECRET not in tail and SECRET[:12] not in tail
    assert conn.termination is not None and SECRET not in str(conn.termination)
    conn.close()
    factory.assert_complete()


def test_safe_tail_never_starts_inside_a_token() -> None:
    text = "prefix " + SECRET
    assert _safe_tail(text, 10) == ""  # the cut falls inside the token: nothing of it survives
    assert _safe_tail("aaa bbb ccc", 7) == "bbb ccc"  # the cut lands on a token boundary
    assert _safe_tail("aaa bbb ccc", 6) == "ccc"
    assert _safe_tail("short", 10) == "short"

    tail = _StderrTail(64)
    tail.feed(b"x" * 300)  # an endless line is bounded while it streams in
    tail.feed(b" Authorization: Bearer " + SECRET.encode() + b"\n")
    tail.feed("partial secret-in-progress sk-ab".encode())  # incomplete line: not visible yet
    text_now = tail.text()
    assert SECRET not in text_now and "Bearer <REDACTED>" in text_now
    assert "partial" not in text_now and len(text_now) <= 64
    tail.finish()
    assert tail.text().endswith("partial secret-in-progress sk-ab")


# --------------------------------------------------------------------------- server requests
def test_overload_answer_when_a_lane_is_full_other_lanes_unaffected(rpc) -> None:
    gates = ReplayGates()
    conn, factory, _ = rpc([
        emit(req(1, "session/request_permission", {"sessionId": "s1"})),
        emit(req(2, "session/request_permission", {"sessionId": "s1"})),
        expect(err(2, OVERLOADED, {"$any": True}), label="busy"),
        emit(req(3, "session/request_permission", {"sessionId": "s2"})),
        expect(ok(3, {"outcome": "allow-3"}), label="other-lane"),
        expect(ok(1, {"outcome": "allow-1"})),
        emit(req(4, "session/request_permission", {"sessionId": "s1"})),
        expect(ok(4, {"outcome": "allow-4"}), label="done"),
        exit_on_eof(),
    ], gates=gates, key_fn=session_key, max_requests_per_key=1, start=False)
    release = threading.Event()

    def permission(request: Any) -> Dict[str, Any]:
        if request.id == 1:
            wait_event(release, "release of the first permission handler")
        return {"outcome": f"allow-{request.id}"}

    conn.on_request("session/request_permission", permission)
    conn.start()
    gates.wait_passed("busy")
    gates.wait_passed("other-lane")
    release.set()
    gates.wait_passed("done")
    conn.close()
    factory.assert_complete()


def test_deferred_server_request_holds_its_slot_until_answered(rpc) -> None:
    gates = ReplayGates(["send-d"])
    conn, factory, _ = rpc([
        emit(req("a", "item/tool/requestUserInput", {"threadId": "t"})),
        emit(req("b", "item/tool/requestUserInput", {"threadId": "t"})),
        expect(err("b", OVERLOADED, {"$any": True}), label="busy"),
        expect(ok("a", {"answers": {"q": "yes"}})),
        emit(req("c", "item/tool/requestUserInput", {"threadId": "t"})),
        emit(note("serverRequest/resolved", {"threadId": "t", "requestId": "c"})),
        emit(req("d", "item/tool/requestUserInput", {"threadId": "t"}), label="send-d"),
        expect(ok("d", {"answers": {}}), label="done"),
        exit_on_eof(),
    ], gates=gates, key_fn=lambda m, p: p.get("threadId"), max_requests_per_key=1, start=False)
    deferred: Dict[str, Any] = {}
    arrived = {k: threading.Event() for k in "acd"}

    def ask(request: Any) -> Any:
        deferred[request.id] = request
        arrived[request.id].set()
        return DEFERRED if request.id in ("a", "c") else {"answers": {}}

    discarded = threading.Event()

    def resolved(n: Any) -> None:  # the peer settled the request itself: release the slot unanswered
        assert deferred[n.params["requestId"]].discard() is True
        discarded.set()

    conn.on_request("item/tool/requestUserInput", ask)
    conn.on_notification("serverRequest/resolved", resolved)
    conn.start()
    wait_event(arrived["a"], "deferred request a")
    gates.wait_passed("busy")
    assert deferred["a"].respond({"answers": {"q": "yes"}}) is True
    assert deferred["a"].respond({"answers": {}}) is False  # exactly one answer
    assert deferred["a"].fail(1, "late") is False
    wait_event(discarded, "discard of request c")
    gates.release("send-d")  # the slot is free again only once the lane has processed the discard
    wait_event(arrived["d"], "request d after the discarded request c")
    gates.wait_passed("done")
    conn.close()
    factory.assert_complete()


def test_handler_isolation_keeps_the_reader_alive(rpc) -> None:
    records = LogRecords()
    concile_logger = logging.getLogger("concile")
    concile_logger.addHandler(records)
    try:
        conn, factory, _ = rpc([
            expect(req(1, "ping", {})),
            emit_raw("this is not json"),
            emit_raw("{broken json"),
            emit({"jsonrpc": "2.0", "id": [1], "result": {}}),  # unhashable id: routing fails for this frame only
            emit(note("evt", {"n": 1, "payload": "PAYLOAD-123"})),
            emit(note("evt", {"n": 2})),
            emit(req("r", "fs/write_text_file", {"content": "PAYLOAD-456"})),
            expect(err("r", jsonrpc.INTERNAL_ERROR, "Internal error")),
            emit(ok(1, "pong")),
            exit_on_eof(),
        ], start=False)
        delivered: List[int] = []
        second = threading.Event()

        def on_evt(n: Any) -> None:
            if n.params["n"] == 1:
                raise RuntimeError("notification handler exploded")
            delivered.append(n.params["n"])
            second.set()

        def on_write(_request: Any) -> Any:
            raise RuntimeError("request handler exploded")

        conn.on_notification("evt", on_evt)
        conn.on_request("fs/write_text_file", on_write)
        conn.start()
        assert conn.request("ping", {}, timeout=GUARD) == "pong"
        wait_event(second, "notification after the failing one")
        assert delivered == [2]
        conn.close()
        factory.assert_complete()
    finally:
        concile_logger.removeHandler(records)
    logged = records.text()
    assert "handler for notification 'evt' failed" in logged
    assert "handler for server request 'fs/write_text_file' failed" in logged
    assert "failed to route" in logged
    assert "PAYLOAD-123" not in logged and "PAYLOAD-456" not in logged


# --------------------------------------------------------------------------- writer
def test_fifo_writer_keeps_enqueue_order_and_never_blocks_callers(rpc) -> None:
    gated: Dict[str, GatedStdin] = {}

    def wrap(inner: Any) -> GatedStdin:
        gated["stdin"] = GatedStdin(inner)
        return gated["stdin"]

    conn, factory, _ = rpc([
        expect(req(1, "session/prompt", {"sessionId": "s"})),
        expect(note("session/cancel", {"sessionId": "s"})),
        expect(note("session/cancel", {"sessionId": "s", "again": True})),
        emit(ok(1, {"stopReason": "cancelled"})),
        exit_on_eof(),
    ], wrap_stdin=wrap)
    stdin = gated["stdin"]
    pending = conn.send_request("session/prompt", {"sessionId": "s"})
    wait_event(stdin.entered, "writer blocked on the first frame")
    conn.notify("session/cancel", {"sessionId": "s"})  # returns although the writer is blocked
    conn.notify("session/cancel", {"sessionId": "s", "again": True})
    stdin.release.set()
    assert pending.result(GUARD) == {"stopReason": "cancelled"}
    conn.close()
    factory.assert_complete()


def test_fifo_order_under_concurrent_senders(rpc) -> None:
    senders, per_sender = 8, 25
    conn, factory, proc = rpc(
        [expect({"$any": True}) for _ in range(senders * per_sender)] + [exit_on_eof()])
    start = threading.Barrier(senders)

    def send(sender: int) -> None:
        start.wait(GUARD)
        for seq in range(per_sender):
            conn.notify("tick", {"sender": sender, "seq": seq})

    threads = [threading.Thread(target=send, args=(i,), name=f"sender-{i}") for i in range(senders)]
    for thread in threads:
        thread.start()
    for thread in threads:
        join_thread(thread, "concurrent sender")
    conn.close()
    factory.assert_complete()
    frames = [value for kind, value in proc.outbound if kind == "frame"]
    assert len(frames) == senders * per_sender  # every line arrived whole (no interleaved bytes)
    for sender in range(senders):
        seqs = [f["params"]["seq"] for f in frames if f["params"]["sender"] == sender]
        assert seqs == list(range(per_sender))


# --------------------------------------------------------------------------- lanes
def test_slow_lane_never_blocks_the_reader_or_other_lanes(rpc) -> None:
    conn, factory, _ = rpc([
        expect(req(1, "status", {})),
        emit(note("session/update", {"sessionId": "s1", "n": 1})),
        emit(note("session/update", {"sessionId": "s1", "n": 2})),
        emit(note("session/update", {"sessionId": "s2", "n": 1})),
        emit(ok(1, {"ok": True})),
        exit_on_eof(),
    ], key_fn=session_key, start=False)
    order: List[Any] = []
    s1_entered, s1_release, s1_done, s2_done = (threading.Event() for _ in range(4))

    def update(n: Any) -> None:
        sid, seq = n.params["sessionId"], n.params["n"]
        if (sid, seq) == ("s1", 1):
            s1_entered.set()
            wait_event(s1_release, "release of the slow s1 handler")
        order.append((sid, seq))
        if (sid, seq) == ("s1", 2):
            s1_done.set()
        if sid == "s2":
            s2_done.set()

    conn.on_notification("session/update", update)
    conn.start()
    pending = conn.send_request("status", {})
    wait_event(s1_entered, "slow s1 handler")
    wait_event(s2_done, "s2 handled while s1 is blocked")
    assert pending.result(GUARD) == {"ok": True}  # the reader kept routing
    assert ("s1", 2) not in order  # strict per-key order: s1#2 waits for s1#1
    s1_release.set()
    wait_event(s1_done, "s1#2 after release")
    assert [x for x in order if x[0] == "s1"] == [("s1", 1), ("s1", 2)]
    conn.close()
    factory.assert_complete()


def test_keyed_response_is_a_barrier_and_its_hook_runs_before_the_waiter(rpc) -> None:
    conn, factory, _ = rpc([
        expect(req(1, "session/prompt", {"sessionId": "s1"})),
        emit(note("session/update", {"sessionId": "s1", "chunk": "hello"})),
        emit(ok(1, {"stopReason": "end_turn"})),
        emit(note("marker")),  # default lane: proves the reader already routed the response
        exit_on_eof(),
    ], key_fn=session_key, start=False)
    chunks: List[str] = []
    release, entered, marker = threading.Event(), threading.Event(), threading.Event()
    hook_saw: List[Any] = []

    def update(n: Any) -> None:
        entered.set()
        wait_event(release, "release of the update handler")
        chunks.append(n.params["chunk"])

    conn.on_notification("session/update", update)
    conn.on_notification("marker", lambda _n: marker.set())
    conn.start()
    holder: Dict[str, Any] = {}

    def settle_hook(result: Any, error: Any) -> None:
        hook_saw.append((list(chunks), result, error, holder["pending"].done()))

    holder["pending"] = pending = conn.send_request("session/prompt", {"sessionId": "s1"}, key="s1",
                                                    on_response=settle_hook)
    wait_event(entered, "update handler")
    wait_event(marker, "marker after the response")
    assert not pending.done()  # queued behind the update of the same session
    release.set()
    assert pending.result(GUARD) == {"stopReason": "end_turn"}
    assert hook_saw == [(["hello"], {"stopReason": "end_turn"}, None, False)]
    conn.close()
    factory.assert_complete()


def test_unkeyed_response_hook_runs_before_the_next_frame_is_routed(rpc) -> None:
    conn, factory, _ = rpc([
        expect({"id": 1, "method": "turn/start", "params": {"threadId": "t1"}}),
        emit({"id": 1, "result": {"turn": {"id": "turn-9"}}}),
        emit({"id": 5, "method": "item/fileChange/requestApproval", "params": {"threadId": "t1", "turnId": "turn-9"}}),
        expect({"id": 5, "result": {"decision": "accept"}}, label="answered"),
        exit_on_eof(),
    ], gates=ReplayGates(), codec=JsonRpcCodec(include_version=False), key_fn=lambda m, p: p.get("threadId"),
        start=False)
    tracker: Dict[str, str] = {}

    def approval(request: Any) -> Dict[str, Any]:
        known = tracker.get("turn_id") == request.params["turnId"]
        return {"decision": "accept" if known else "decline"}

    def remember_turn(result: Any, error: Any) -> None:
        tracker["turn_id"] = result["turn"]["id"]

    conn.on_request("item/fileChange/requestApproval", approval)
    conn.start()
    pending = conn.send_request("turn/start", {"threadId": "t1"}, on_response=remember_turn)
    assert pending.result(GUARD) == {"turn": {"id": "turn-9"}}
    factory.gates.wait_passed("answered")
    conn.close()
    factory.assert_complete()


# --------------------------------------------------------------------------- timeouts / cancel / close
def test_request_timeout_removes_the_route_and_drops_the_late_answer(rpc) -> None:
    gates = ReplayGates(["late"])
    conn, factory, _ = rpc([
        expect(req(1, "slow", {})),
        emit(ok(1, "too late"), label="late"),
        emit(note("marker")),
        expect(req(2, "fast", {})),
        emit(ok(2, "in time")),
        exit_on_eof(),
    ], gates=gates, start=False)
    marker = threading.Event()
    conn.on_notification("marker", lambda _n: marker.set())
    conn.start()
    with pytest.raises(RpcTimeout) as info:
        conn.request("slow", {}, timeout=0.05)
    assert isinstance(info.value, TimeoutError) and isinstance(info.value, RpcError)
    assert conn.pending_count() == 0
    gates.release("late")
    wait_event(marker, "marker after the late answer")
    assert conn.request("fast", {}, timeout=GUARD) == "in time"
    conn.close()
    factory.assert_complete()


def test_cancel_settles_the_request_once(rpc) -> None:
    conn, factory, _ = rpc([
        expect(req(1, "session/prompt", {}), label="sent"),
        emit(ok(1, {"stopReason": "end_turn"})),
        emit(note("marker")),
        exit_on_eof(),
    ], gates=ReplayGates(), start=False)
    marker = threading.Event()
    conn.on_notification("marker", lambda _n: marker.set())
    conn.start()
    hook_calls: List[Any] = []
    pending = conn.send_request("session/prompt", {}, on_response=lambda r, e: hook_calls.append(r))
    assert pending.cancel() is True
    assert pending.cancel() is False
    with pytest.raises(RpcCancelled):
        pending.result(GUARD)
    wait_event(marker, "marker after the dropped answer")
    assert hook_calls == []  # nobody awaits a cancelled request: its hook never runs
    assert conn.pending_count() == 0
    conn.close()
    factory.assert_complete()


def test_close_is_idempotent_and_later_writes_fail_fast(rpc) -> None:
    conn, factory, proc = rpc([exit_on_eof(0)])
    conn.close()
    conn.close()
    assert conn.closed and proc.returncode == 0
    with pytest.raises(RpcConnectionClosed):
        conn.notify("late")
    with pytest.raises(RpcConnectionClosed):
        conn.send_request("late", {})
    with pytest.raises(RpcConnectionClosed):
        conn.start()
    factory.assert_complete()


def test_close_without_start_terminates_the_process(rpc) -> None:
    conn, factory, proc = rpc([{"type": "runtime_exit", "trigger": "signal"}], start=False)
    conn.close(grace=0.0)
    assert proc.returncode is not None and proc.returncode < 0
    assert conn.termination is not None and conn.termination.reason == "connection closed"
    factory.assert_complete()


def test_send_before_start_is_rejected(rpc) -> None:
    conn, factory, _ = rpc([exit_on_eof()], start=False)
    with pytest.raises(RpcError):
        conn.send_request("x", {})
    conn.start()
    conn.close()
    factory.assert_complete()


# --------------------------------------------------------------------------- other dialects
class PiStyleCodec:
    """Pi `--mode rpc` typed records mapped onto the connection (what task 3E plugs in)."""

    def make_id(self, seq: int) -> str:
        return f"pi-{seq}"

    def encode_request(self, req_id: Any, method: str, params: Any) -> Dict[str, Any]:
        return {"id": req_id, "type": method, **(params or {})}

    def encode_notification(self, method: str, params: Any) -> Dict[str, Any]:
        return {"type": method, **(params or {})}

    def encode_result(self, request: Inbound, result: Any) -> Dict[str, Any]:
        return {"type": "extension_ui_response", "id": request.id, **(result or {})}

    def encode_error(self, request: Inbound, code: int, message: str, data: Any = None) -> Dict[str, Any]:
        return {"type": "extension_ui_response", "id": request.id, "cancelled": True}  # fail closed

    def decode(self, msg: Dict[str, Any]) -> Optional[Inbound]:
        kind = msg.get("type")
        if kind == "response":
            if msg.get("success"):
                return Inbound("response", id=msg.get("id"), result=msg.get("data"))
            return Inbound("response", id=msg.get("id"), error={"code": -32000, "message": str(msg.get("error") or "")})
        if kind == "extension_ui_request":
            return Inbound("request", id=msg.get("id"), method=kind, params=msg)
        return Inbound("notification", method=str(kind), params=msg) if isinstance(kind, str) else None


def test_custom_codec_drives_a_non_jsonrpc_dialect(rpc) -> None:
    conn, factory, _ = rpc([
        expect({"id": "pi-1", "type": "get_state"}),
        emit({"type": "agent_start"}),
        emit({"type": "extension_ui_request", "id": "ui-1", "method": "confirm"}),
        expect({"type": "extension_ui_response", "id": "ui-1", "cancelled": True}),
        emit({"type": "response", "id": "pi-1", "command": "get_state", "success": True, "data": {"isStreaming": False}}),
        expect({"id": "pi-2", "type": "set_model", "provider": "x", "modelId": "m"}),
        emit({"type": "response", "id": "pi-2", "command": "set_model", "success": False, "error": "unknown model"}),
        exit_on_eof(),
    ], protocol="pi-rpc", codec=PiStyleCodec(), start=False)
    events: List[str] = []
    started = threading.Event()

    def on_event(n: Any) -> None:
        events.append(n.method)
        started.set()

    conn.on_notification(None, on_event)
    conn.start()
    assert conn.request("get_state", timeout=GUARD) == {"isStreaming": False}
    with pytest.raises(RpcRemoteError) as info:
        conn.request("set_model", {"provider": "x", "modelId": "m"}, timeout=GUARD)
    assert info.value.rpc_message == "unknown model" and info.value.method == "set_model"
    wait_event(started, "agent_start event")
    assert events == ["agent_start"]
    conn.close()
    factory.assert_complete()


# --------------------------------------------------------------------------- leader exit, stdout still held open
# These need a real process group (a descendant inheriting the stdout pipe), so they spawn small Python children.
_ORPHAN_CHILD = """
import subprocess, sys
sys.stdin.readline()  # the request
job = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"],
                       start_new_session=sys.argv[2] == "escaped")
open(sys.argv[1], "w").write(str(job.pid))
sys.exit(3)  # never answers; the job keeps stdout open
"""


def _orphan_connection(tmp_path: Path, mode: str) -> tuple:
    script = tmp_path / "orphan_child.py"
    script.write_text(_ORPHAN_CHILD, encoding="utf-8")
    pid_file = tmp_path / f"{mode}.pid"
    proc = subprocess.Popen([sys.executable, str(script), str(pid_file), mode], stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, **popen_group_kwargs())
    conn = JsonRpcConnection(proc, name=f"t{next(_names)}", close_grace=0.5, orphan_grace=0.2).start()
    return conn, proc, pid_file


def _pid_of(pid_file: Path) -> int:
    """The holder's pid, or 0 when the child did not write one (never a group/broadcast pid)."""
    text = pid_file.read_text(encoding="utf-8").strip() if pid_file.exists() else ""
    return int(text) if text.isdigit() and int(text) > 1 else 0


def _holder_gone(pid: int, timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    while True:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.05)


@pytest.mark.parametrize("mode", ["group", "escaped"])
def test_leader_exit_fails_pending_requests_although_a_descendant_holds_stdout(tmp_path, mode) -> None:
    """A tool's background job inherited stdout: the exit watcher reaps the group (`group`) or, for a holder
    outside it (`escaped`), terminates the connection itself; pending requests never wait for a gone process."""
    conn, proc, pid_file = _orphan_connection(tmp_path, mode)
    started = time.monotonic()
    try:
        with pytest.raises(RpcConnectionClosed) as info:
            conn.request("ping", {}, timeout=GUARD)
        assert time.monotonic() - started < 8
        assert info.value.exit_code == 3 and conn.closed and not conn.is_alive()
        holder = _pid_of(pid_file)
        assert holder, "the child did not report its background job"
        if mode == "group":
            assert _holder_gone(holder, 5.0), "the process group of the exited leader was not reaped"
    finally:
        holder = _pid_of(pid_file)
        if holder and not _holder_gone(holder, 0.0):
            try:
                os.kill(holder, signal.SIGKILL)  # outside the group: the test cleans up what Concile cannot reach
            except ProcessLookupError:
                pass
        conn.close()
    assert proc.poll() == 3
