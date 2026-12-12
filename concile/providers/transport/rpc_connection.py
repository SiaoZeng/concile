"""JSON-line RPC connection over a child process' stdio, shared by the provider adapters (task 3C, M4).

Replaces the three hand-rolled clients (`codex_adapter.CodexAppServerClient`, `pi_adapter.PiRpcClient`,
`acp_adapter.AcpClient`) with one implementation of their common requirements plus the guarantees
none of them had: dispatch off the reader thread, an overload answer, and exactly-once termination.

Threading model (stdlib threads; asyncio would force every adapter, the orchestrator and the worker
onto an event loop, while the adapters' callers are plain blocking threads):

* **Reader** (one thread): reads stdout lines, parses and classifies them through the codec, and
  routes each one. Responses settle their `PendingRequest` (or are queued, see *keyed requests*);
  notifications and server→client requests are appended to a per-key *lane*. The reader never runs
  a handler, so a slow consumer can never block it (no head-of-line blocking). A failure while
  routing one frame is logged and only drops that frame (F06).
* **Lanes** (one short-lived thread per busy key): `key_fn(method, params)` maps every inbound
  notification/request to a key (Codex `threadId`, ACP `sessionId`, Pi a single lane). Items of one
  key run strictly in arrival order; different keys run in parallel. A lane thread exits when its
  queue is empty. Handler exceptions are logged; a failing request handler is answered with
  `INTERNAL_ERROR` because the peer would otherwise wait forever.
* **Writer** (one thread): the only thread that touches stdin. Frames are written in the order they
  were enqueued (FIFO, e.g. a `session/cancel` never overtakes the `session/prompt` before it).
  Callers block only while the bounded queue is full; replies the connection itself must send
  (overload, method-not-found, handler answers) bypass the bound so the reader never blocks on a peer
  that stopped reading stdin.
* **stderr** (one thread): drains stderr continuously (an unread pipe would stall the child) into a
  bounded, redacted tail.
* **Exit watcher** (one thread, blocked in `wait()` until the child exits): stdout EOF normally ends the
  connection, but a descendant that inherited stdout (a tool's background job) keeps the pipe open after the
  child exited. When the connection has not terminated `orphan_grace` seconds after the exit, the watcher
  terminates the child's process group; if stdout is still open and the reader has read nothing for another
  `orphan_grace` (a holder outside the group), it terminates the connection itself (`process exited`), so
  pending requests never wait for a process that is gone.

Keyed requests: a request sent with `key=` is a barrier in that key's lane. Its response is
delivered after every frame of that key read before it has been handled, so e.g. ACP's
`session/prompt` waiter never wakes while `session/update` chunks of the same session are still
queued. `on_response(result, error)` runs right before the waiter wakes: on the key's lane, or for
unkeyed requests on the reader thread before the next frame is read (Codex `turn/start` →
`turnId` bookkeeping, ACP prompt-settle hook).

Termination runs exactly once (process exit, stdout EOF, stdin write failure or `close()`): every
unsettled request fails with the same `RpcConnectionClosed` carrying exit code and redacted stderr
tail, later writes fail fast, and the `on_close` callbacks run once. Frames already read keep being
dispatched (final notifications are not lost); queued server requests are dropped unanswered because
nobody can receive the answer.

The wire dialect is pluggable through a codec: `JsonRpcCodec` covers JSON-RPC 2.0 (ACP) and the
Codex app-server dialect without the ``"jsonrpc"`` member (`include_version=False`); Pi's typed
records (`{"type": ..., "id": ...}`) map onto the same `Inbound` kinds with an adapter-side codec.
"""

from __future__ import annotations

import codecs
import collections
import io
import itertools
import json
import re
import subprocess
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, Deque, Dict, Hashable, List, Optional, Set, Union

from concile import jsonrpc
from concile.log import RateLimiter, get_logger, warn_critical
from concile.proc_utils import terminate_tree
from concile.redaction import redact_text

logger = get_logger(__name__)
_LOG_LIMIT = RateLimiter(30.0)

# Implementation-defined JSON-RPC server error codes (-32000..-32099). `concile/jsonrpc.py` holds the
# MCP/worker codes; these two belong to the client side of provider transports. -32001 matches the
# "connection closed" code the hand-rolled adapter clients already use.
OVERLOADED = -32000
CONNECTION_CLOSED = -32001

DEFAULT_REQUEST_TIMEOUT = 30.0
DEFAULT_STDERR_TAIL_CHARS = 8192
DEFAULT_MAX_REQUESTS_PER_KEY = 32
DEFAULT_WRITE_QUEUE_FRAMES = 1024
DEFAULT_LANE_HIGH_WATER = 10_000
DEFAULT_CLOSE_GRACE = 2.0
DEFAULT_EXIT_WAIT = 0.5
DEFAULT_ORPHAN_GRACE = 1.0
_STDERR_CHUNK = 16384
_MESSAGE_TAIL_CHARS = 300
_METHOD_LOG_CHARS = 120
_WHITESPACE = re.compile(r"\s")


class _Sentinel:
    __slots__ = ("_name",)

    def __init__(self, name: str) -> None:
        self._name = name

    def __repr__(self) -> str:
        return self._name


# Returned by a request handler that answers later through `ServerRequest.respond/fail/discard`.
DEFERRED: Any = _Sentinel("DEFERRED")
# Lane of every inbound frame whose `key_fn` returns None (and of the default `key_fn`).
DEFAULT_LANE: Any = _Sentinel("DEFAULT_LANE")


# --------------------------------------------------------------------------- errors
class RpcError(RuntimeError):
    """Base of every transport error (a `RuntimeError`, like the adapters' existing errors)."""

    code: int = jsonrpc.INTERNAL_ERROR


class RpcRemoteError(RpcError):
    """The peer answered a request with an error object."""

    def __init__(self, method: str, code: int, message: str, data: Any = None) -> None:
        self.method = str(method)
        self.code = int(code)
        self.rpc_message = redact_text(str(message))
        self.data = data
        super().__init__(f"`{self.method}` failed ({self.code}): {self.rpc_message}")


class RpcConnectionClosed(RpcError):
    """The connection terminated; every unsettled request fails with the same instance."""

    code = CONNECTION_CLOSED

    def __init__(self, name: str, reason: str, *, exit_code: Optional[int] = None, stderr_tail: str = "") -> None:
        self.name = str(name)
        self.reason = str(reason)
        self.exit_code = exit_code
        self.stderr_tail = stderr_tail
        message = f"{self.name}: {self.reason}"
        if exit_code is not None:
            message += f" (exit code {exit_code})"
        tail = _safe_tail(stderr_tail.strip(), _MESSAGE_TAIL_CHARS)
        if tail:
            message += f": {tail}"
        super().__init__(message)


class RpcTimeout(RpcError, TimeoutError):
    """A request was not answered within its timeout; its route is removed (a late answer is dropped)."""

    def __init__(self, name: str, method: str, timeout: float) -> None:
        self.method = str(method)
        self.timeout = float(timeout)
        super().__init__(f"{name}: `{self.method}` timed out after {self.timeout:g}s")


class RpcCancelled(RpcError):
    """The caller cancelled the request locally; a late answer is dropped."""

    def __init__(self, name: str, method: str) -> None:
        self.method = str(method)
        super().__init__(f"{name}: `{self.method}` was cancelled")


class RpcHandlerError(Exception):
    """Raised by a server-request handler to answer with a specific JSON-RPC error."""

    def __init__(self, code: int, message: str, data: Any = None) -> None:
        super().__init__(message)
        self.code = int(code)
        self.message = str(message)
        self.data = data


# --------------------------------------------------------------------------- codec
@dataclass(frozen=True)
class Inbound:
    """One classified inbound frame. ``kind`` is ``response`` | ``request`` | ``notification``."""

    kind: str
    id: Any = None
    method: str = ""
    params: Any = None
    result: Any = None
    error: Optional[Dict[str, Any]] = None


class JsonRpcCodec:
    """JSON-RPC 2.0 framing; ``include_version=False`` omits ``"jsonrpc"`` (Codex app-server dialect).

    A codec for another JSON-line dialect implements the same five methods plus ``make_id``.
    """

    def __init__(self, *, include_version: bool = True) -> None:
        self.include_version = bool(include_version)

    def make_id(self, seq: int) -> Any:
        return seq

    def _finish(self, frame: Dict[str, Any]) -> Dict[str, Any]:
        if not self.include_version:
            frame.pop("jsonrpc", None)
        return frame

    def encode_request(self, req_id: Any, method: str, params: Any) -> Dict[str, Any]:
        frame: Dict[str, Any] = {"jsonrpc": jsonrpc.JSONRPC_VERSION, "id": req_id, "method": method}
        if params is not None:
            frame["params"] = params
        return self._finish(frame)

    def encode_notification(self, method: str, params: Any) -> Dict[str, Any]:
        frame: Dict[str, Any] = {"jsonrpc": jsonrpc.JSONRPC_VERSION, "method": method}
        if params is not None:
            frame["params"] = params
        return self._finish(frame)

    def encode_result(self, request: Inbound, result: Any) -> Dict[str, Any]:
        return self._finish(jsonrpc.ok(request.id, result))

    def encode_error(self, request: Inbound, code: int, message: str, data: Any = None) -> Dict[str, Any]:
        return self._finish(jsonrpc.err(request.id, code, message, data))

    def decode(self, msg: Dict[str, Any]) -> Optional[Inbound]:
        if jsonrpc.is_response(msg):
            error = msg.get("error")
            if error is not None:
                return Inbound("response", id=msg["id"], error=_normalize_error(error))
            return Inbound("response", id=msg["id"], result=msg.get("result"))
        if jsonrpc.is_request(msg) and msg["id"] is not None:
            return Inbound("request", id=msg["id"], method=msg["method"], params=msg.get("params"))
        if isinstance(msg.get("method"), str):
            # A notification; a request with `"id": null` cannot be answered, so it is one too.
            return Inbound("notification", method=msg["method"], params=msg.get("params"))
        return None


def _normalize_error(error: Any) -> Dict[str, Any]:
    if isinstance(error, dict):
        try:
            code = int(error.get("code", jsonrpc.INTERNAL_ERROR))
        except (TypeError, ValueError):
            code = jsonrpc.INTERNAL_ERROR
        out: Dict[str, Any] = {"code": code, "message": str(error.get("message") or "")}
        if "data" in error:
            out["data"] = error["data"]
        return out
    return {"code": jsonrpc.INTERNAL_ERROR, "message": str(error)}


def _safe_tail(text: str, limit: int) -> str:
    """Last ``limit`` characters, never starting inside a token (a cut secret must not leak a fragment)."""
    if len(text) <= limit:
        return text
    if limit <= 0:
        return ""
    cut = text[-limit:]
    if text[-limit - 1].isspace():
        return cut
    match = _WHITESPACE.search(cut)
    return cut[match.end():] if match else ""


class _StderrTail:
    """Bounded tail of complete stderr lines, redacted on arrival and again when read."""

    def __init__(self, limit: int) -> None:
        self._limit = max(0, int(limit))
        self._lock = threading.Lock()
        self._lines: Deque[str] = collections.deque()
        self._size = 0
        self._carry = ""
        self._decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")

    def feed(self, chunk: Union[str, bytes]) -> None:
        text = self._decoder.decode(chunk) if isinstance(chunk, bytes) else chunk
        with self._lock:
            self._carry += text
            if self._carry.endswith("\n"):
                line, self._carry = self._carry, ""
                self._append_locked(line)
            elif len(self._carry) > 4 * self._limit:
                # An endless line: keep a bounded, token-aligned suffix until its newline arrives.
                self._carry = _safe_tail(self._carry, 2 * self._limit)

    def finish(self) -> None:
        with self._lock:
            rest = self._carry + self._decoder.decode(b"", final=True)
            self._carry = ""
            if rest:
                self._append_locked(rest)

    def _append_locked(self, line: str) -> None:
        clean = _safe_tail(redact_text(line), self._limit)
        if not clean:
            return
        self._lines.append(clean)
        self._size += len(clean)
        while self._size > self._limit and len(self._lines) > 1:
            self._size -= len(self._lines.popleft())

    def text(self) -> str:
        """Complete lines only: a partially read line may hold a secret that is not matchable yet."""
        with self._lock:
            joined = "".join(self._lines)
        return _safe_tail(redact_text(joined), self._limit)


# --------------------------------------------------------------------------- handles
@dataclass(frozen=True)
class Notification:
    method: str
    params: Any
    key: Hashable


ResponseHook = Callable[[Any, Optional[RpcRemoteError]], None]
NotificationHandler = Callable[[Notification], None]
RequestHandler = Callable[["ServerRequest"], Any]
CloseCallback = Callable[[RpcConnectionClosed], None]
KeyFn = Callable[[str, Any], Optional[Hashable]]


_TRACE_IDS = itertools.count(1)


class PendingRequest:
    """A client→server request; settles exactly once (result, remote error, timeout, cancel, close)."""

    def __init__(self, conn: "JsonRpcConnection", req_id: Any, method: str, key: Optional[Hashable],
                 on_response: Optional[ResponseHook]) -> None:
        self._conn = conn
        self.id = req_id
        self.trace_id = next(_TRACE_IDS)  # process-local, independent of provider and session identifiers
        self.response_received = False  # reader boundary, before the keyed delivery lane
        self.method = method
        self.key = key
        self._hook = on_response
        self._event = threading.Event()
        self._lock = threading.Lock()
        self._result: Any = None
        self._error: Optional[BaseException] = None

    def done(self) -> bool:
        return self._event.is_set()

    def wait(self, timeout: Optional[float] = None) -> bool:
        """Wait without side effects; True once settled."""
        return self._event.wait(timeout)

    def result(self, timeout: Optional[float] = None) -> Any:
        """The result; raises the settling error. On timeout the request is abandoned (`RpcTimeout`)."""
        if not self._event.wait(timeout):
            self._conn._abandon(self, RpcTimeout(self._conn.name, self.method, timeout or 0.0))
        if self._error is not None:
            raise self._error
        return self._result

    def exception(self) -> Optional[BaseException]:
        return self._error if self._event.is_set() else None

    def cancel(self) -> bool:
        """Abandon the request locally (protocol-level cancels are the adapter's job). True if it was still open."""
        return self._conn._abandon(self, RpcCancelled(self._conn.name, self.method))

    def _settle(self, result: Any = None, error: Optional[BaseException] = None) -> bool:
        with self._lock:
            if self._event.is_set():
                return False
            self._result = result
            self._error = error
            self._event.set()
        self._conn._forget(self)
        return True

    def __repr__(self) -> str:
        state = "done" if self.done() else "open"
        return f"<PendingRequest {self.method!r} id={self.id!r} {state}>"


class ServerRequest:
    """A server→client request. Answer it exactly once: return from the handler, or `respond`/`fail`
    later after returning `DEFERRED`; `discard` releases it without an answer (the peer resolved it)."""

    def __init__(self, conn: "JsonRpcConnection", inbound: Inbound, key: Hashable) -> None:
        self._conn = conn
        self._inbound = inbound
        self.id = inbound.id
        self.method = inbound.method
        self.params = inbound.params
        self.key = key
        self._lock = threading.Lock()
        self._answered = False

    @property
    def answered(self) -> bool:
        with self._lock:
            return self._answered

    def respond(self, result: Any = None) -> bool:
        """Send a success answer; False if already answered or the connection is closed."""
        return self._answer(self._conn._encode_line(self._conn._codec.encode_result(self._inbound, result)))

    def fail(self, code: int, message: str, data: Any = None) -> bool:
        """Send an error answer; False if already answered or the connection is closed."""
        frame = self._conn._codec.encode_error(self._inbound, code, message, data)
        return self._answer(self._conn._encode_line(frame))

    def discard(self) -> bool:
        """Release the request without answering it; False if it was already answered."""
        return self._answer(None)

    def _answer(self, payload: Any) -> bool:
        with self._lock:
            if self._answered:
                logger.debug("%s: server request %r id=%r was already answered", self._conn.name,
                             self.method[:_METHOD_LOG_CHARS], self.id)
                return False
            self._answered = True
        try:
            return True if payload is None else self._conn._enqueue_write(payload, force=True)
        finally:
            self._conn._release_request_slot(self.key)

    def __repr__(self) -> str:
        return f"<ServerRequest {self.method!r} id={self.id!r} key={self.key!r}>"


class _Lane:
    __slots__ = ("key", "items", "running", "open_requests")

    def __init__(self, key: Hashable) -> None:
        self.key = key
        self.items: Deque[tuple] = collections.deque()
        self.running = False
        self.open_requests = 0


# --------------------------------------------------------------------------- connection
class JsonRpcConnection:
    """JSON-line RPC client over a Popen-like process with stdin/stdout pipes (stderr pipe optional).

    The process is spawned by the adapter (`popen_group_kwargs()`, `child_seat_env(...)`); binary
    pipes are preferred (strict LF framing), text pipes work too. Register handlers, then `start()`.
    """

    def __init__(
        self,
        proc: Any,
        *,
        name: str = "rpc",
        codec: Optional[Any] = None,
        key_fn: Optional[KeyFn] = None,
        request_timeout: float = DEFAULT_REQUEST_TIMEOUT,
        stderr_tail_chars: int = DEFAULT_STDERR_TAIL_CHARS,
        max_requests_per_key: int = DEFAULT_MAX_REQUESTS_PER_KEY,
        write_queue_frames: int = DEFAULT_WRITE_QUEUE_FRAMES,
        lane_high_water: int = DEFAULT_LANE_HIGH_WATER,
        close_grace: float = DEFAULT_CLOSE_GRACE,
        exit_wait: float = DEFAULT_EXIT_WAIT,
        orphan_grace: float = DEFAULT_ORPHAN_GRACE,
        critical_path: Optional[str] = None,
    ) -> None:
        if getattr(proc, "stdin", None) is None or getattr(proc, "stdout", None) is None:
            raise ValueError("JsonRpcConnection needs a process with stdin and stdout pipes")
        self._proc = proc
        self.name = str(name)
        self._codec = codec if codec is not None else JsonRpcCodec()
        self._key_fn = key_fn
        self._request_timeout = float(request_timeout)
        self._max_requests_per_key = max(1, int(max_requests_per_key))
        self._write_queue_frames = max(1, int(write_queue_frames))
        self._lane_high_water = max(1, int(lane_high_water))
        self._close_grace = max(0.0, float(close_grace))
        self._exit_wait = max(0.0, float(exit_wait))
        self._orphan_grace = max(0.0, float(orphan_grace))
        self._critical_path = critical_path
        self._text_stdin = isinstance(proc.stdin, io.TextIOBase)

        self._lock = threading.Lock()
        self._seq = itertools.count(1)
        self._routes: Dict[Any, PendingRequest] = {}
        self._unsettled: Dict[int, PendingRequest] = {}
        self._notification_handlers: Dict[Optional[str], NotificationHandler] = {}
        self._request_handlers: Dict[Optional[str], RequestHandler] = {}
        self._close_callbacks: List[CloseCallback] = []
        self._termination: Optional[RpcConnectionClosed] = None
        self._started = False
        self._close_requested = False
        self._close_done = threading.Event()
        self._closed_event = threading.Event()

        self._wcond = threading.Condition(threading.Lock())
        self._wq: Deque[Any] = collections.deque()
        self._accepting = True
        self._writing = False
        self._wstop = False

        self._lanes_lock = threading.Lock()
        self._lanes: Dict[Hashable, _Lane] = {}
        self._lane_threads: Set[threading.Thread] = set()

        self._stderr = _StderrTail(stderr_tail_chars)
        self._reader_thread: Optional[threading.Thread] = None
        self._writer_thread: Optional[threading.Thread] = None
        self._stderr_thread: Optional[threading.Thread] = None
        self._exit_thread: Optional[threading.Thread] = None
        self._lines_read = 0  # reader progress (written by the reader only), read by the exit watcher

    # ------------------------------------------------------------------ setup
    def on_notification(self, method: Optional[str], handler: NotificationHandler) -> None:
        """Handle notifications of ``method`` (``None``: every method without its own handler)."""
        with self._lock:
            self._notification_handlers[method] = handler

    def on_request(self, method: Optional[str], handler: RequestHandler) -> None:
        """Handle server requests of ``method`` (``None``: catch-all). Unhandled ones get METHOD_NOT_FOUND."""
        with self._lock:
            self._request_handlers[method] = handler

    def on_close(self, callback: CloseCallback) -> None:
        """Run ``callback(error)`` once at termination (immediately if the connection already terminated)."""
        with self._lock:
            error = self._termination
            if error is None:
                self._close_callbacks.append(callback)
                return
        self._run_close_callback(callback, error)

    def start(self) -> "JsonRpcConnection":
        with self._lock:
            if self._close_requested or self._termination is not None:
                raise self._closed_error_locked()
            if self._started:
                return self
            self._started = True
        prefix = f"concile-rpc-{self.name}"
        self._reader_thread = threading.Thread(target=self._read_loop, daemon=True, name=f"{prefix}-reader")
        self._writer_thread = threading.Thread(target=self._write_loop, daemon=True, name=f"{prefix}-writer")
        self._exit_thread = threading.Thread(target=self._exit_watch, daemon=True, name=f"{prefix}-exit")
        threads = [self._writer_thread, self._reader_thread, self._exit_thread]
        if getattr(self._proc, "stderr", None) is not None:
            self._stderr_thread = threading.Thread(target=self._stderr_loop, daemon=True, name=f"{prefix}-stderr")
            threads.insert(0, self._stderr_thread)
        for thread in threads:
            thread.start()
        return self

    def __enter__(self) -> "JsonRpcConnection":
        return self.start()

    def __exit__(self, *exc: Any) -> None:
        self.close()

    # ------------------------------------------------------------------ state
    @property
    def pid(self) -> Optional[int]:
        return getattr(self._proc, "pid", None)

    @property
    def process(self) -> Any:
        return self._proc

    @property
    def closed(self) -> bool:
        return self._closed_event.is_set()

    @property
    def termination(self) -> Optional[RpcConnectionClosed]:
        with self._lock:
            return self._termination

    def is_alive(self) -> bool:
        return not self.closed and self._proc.poll() is None

    def wait_closed(self, timeout: Optional[float] = None) -> bool:
        return self._closed_event.wait(timeout)

    def stderr_tail(self) -> str:
        """Redacted, bounded tail of the child's stderr (complete lines)."""
        return self._stderr.text()

    def pending_count(self) -> int:
        with self._lock:
            return len(self._unsettled)

    # ------------------------------------------------------------------ outbound
    def send_request(self, method: str, params: Any = None, *, key: Optional[Hashable] = None,
                     on_response: Optional[ResponseHook] = None) -> PendingRequest:
        """Write a request and return its handle without waiting.

        ``key`` makes the response a barrier in that key's lane (see module doc); ``on_response`` runs
        right before the waiter wakes and must not block (it holds up its lane or the reader). A
        handler must never wait for a request keyed to its own lane: the barrier queues behind it.
        """
        with self._lock:
            if not self._started:
                raise RpcError(f"{self.name}: connection not started")
            if self._termination is not None or self._close_requested:
                raise self._closed_error_locked()
            req_id = self._codec.make_id(next(self._seq))
            pending = PendingRequest(self, req_id, str(method), key, on_response)
            self._routes[req_id] = pending
            self._unsettled[id(pending)] = pending
        try:
            payload = self._encode_line(self._codec.encode_request(req_id, method, params))
            self._enqueue_write(payload, force=False)
        except BaseException:
            with self._lock:
                if self._routes.get(req_id) is pending:
                    del self._routes[req_id]
                self._unsettled.pop(id(pending), None)
            raise
        return pending

    def request(self, method: str, params: Any = None, *, timeout: Optional[float] = None,
                key: Optional[Hashable] = None, on_response: Optional[ResponseHook] = None) -> Any:
        """Send a request and wait for its result (`RpcRemoteError`, `RpcTimeout`, `RpcConnectionClosed`)."""
        pending = self.send_request(method, params, key=key, on_response=on_response)
        return pending.result(self._request_timeout if timeout is None else max(0.0, float(timeout)))

    def notify(self, method: str, params: Any = None) -> None:
        """Enqueue a notification (FIFO with every other outbound frame)."""
        with self._lock:
            if not self._started:
                raise RpcError(f"{self.name}: connection not started")
            if self._termination is not None or self._close_requested:
                raise self._closed_error_locked()
        self._enqueue_write(self._encode_line(self._codec.encode_notification(method, params)), force=False)

    def _encode_line(self, frame: Dict[str, Any]) -> Any:
        line = json.dumps(frame, ensure_ascii=False, separators=(",", ":")) + "\n"
        data = line.encode("utf-8")  # fail in the caller (e.g. lone surrogates), not in the writer
        return line if self._text_stdin else data

    def _closed_error_locked(self) -> RpcConnectionClosed:
        return self._termination or RpcConnectionClosed(self.name, "connection is closing")

    def _enqueue_write(self, payload: Any, *, force: bool) -> bool:
        """Queue one encoded frame. Callers wait for room (bounded by the request timeout); forced
        replies bypass the bound. Returns False only for a forced reply after the writer stopped."""
        with self._wcond:
            if force:
                if self._wstop:
                    logger.debug("%s: reply dropped, the writer has stopped", self.name)
                    return False
            else:
                deadline = time.monotonic() + self._request_timeout
                while self._accepting and len(self._wq) >= self._write_queue_frames:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise RpcError(f"{self.name}: write queue full (the process is not reading stdin)")
                    self._wcond.wait(remaining)
                if not self._accepting:
                    with self._lock:
                        raise self._closed_error_locked()
            self._wq.append(payload)
            self._wcond.notify_all()
        return True

    # ------------------------------------------------------------------ writer
    def _write_loop(self) -> None:
        stream = self._proc.stdin
        while True:
            with self._wcond:
                while not self._wq and not self._wstop:
                    self._wcond.wait()
                if not self._wq:
                    return
                payload = self._wq.popleft()
                self._writing = True
                self._wcond.notify_all()
            try:
                stream.write(payload)
                stream.flush()
            except (OSError, ValueError):
                logger.debug("%s: stdin write failed", self.name, exc_info=True)
                with self._wcond:
                    self._writing = False
                    self._wstop = True
                    self._accepting = False
                    self._wq.clear()
                    self._wcond.notify_all()
                self._transport_failed("stdin write failed")
                return
            with self._wcond:
                self._writing = False
                self._wcond.notify_all()

    def _stop_writer(self, *, discard: bool) -> None:
        with self._wcond:
            self._accepting = False
            self._wstop = True
            if discard:
                self._wq.clear()
            self._wcond.notify_all()

    def _wait_flushed(self, timeout: float) -> bool:
        deadline = time.monotonic() + timeout
        writer = self._writer_thread
        with self._wcond:
            while (self._wq or self._writing) and writer is not None and writer.is_alive():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._wcond.wait(remaining)
            return not self._wq and not self._writing

    # ------------------------------------------------------------------ reader
    def _read_loop(self) -> None:
        stream = self._proc.stdout
        try:
            while True:
                raw = stream.readline()
                if not raw:
                    break
                self._lines_read += 1
                self._handle_line(raw)
        except Exception:  # noqa: BLE001 - logged with traceback below (warn_critical or logger.warning)
            self._log_failure("%s: stdout reader stopped unexpectedly", self.name)
        finally:
            exit_code = self._await_exit()
            with self._lock:
                reason = "connection closed" if self._close_requested else "process exited"
            self._terminate(reason, exit_code)

    def _await_exit(self) -> Optional[int]:
        proc = self._proc
        try:
            exit_code: Optional[int] = proc.wait(timeout=self._exit_wait)
        except subprocess.TimeoutExpired:
            exit_code = None
        # Reaps the group: a leader that closed stdout but keeps running, or leftovers of an exited one.
        terminate_tree(proc, grace=self._close_grace, wait=False)
        stderr_thread = self._stderr_thread
        if stderr_thread is not None and stderr_thread is not threading.current_thread():
            stderr_thread.join(self._exit_wait)  # the last stderr lines belong into the termination error
        return exit_code

    def _exit_watch(self) -> None:
        """End the connection when the child exited but a descendant keeps its stdout open (module docstring)."""
        proc = self._proc
        try:
            exit_code: Optional[int] = proc.wait()
        except Exception:  # noqa: BLE001 - logged with traceback below (warn_critical or logger.warning)
            self._log_failure("%s: waiting for the process exit failed", self.name, key="exit")
            return
        if self._closed_event.wait(self._orphan_grace):
            return
        # Reaping the group after the leader exited is always right (`_await_exit` does it at EOF, too).
        if terminate_tree(proc, grace=self._close_grace, wait=False):
            logger.info("%s: process exited (%s) but its group kept stdout open; terminated the group",
                        self.name, exit_code)
        seen = self._lines_read
        while not self._closed_event.wait(self._orphan_grace):
            if self._lines_read != seen:  # the reader is still draining what was written before the exit
                seen = self._lines_read
                continue
            logger.warning("%s: process exited (%s) but stdout is still held open; closing the connection",
                           self.name, exit_code)
            self._terminate("process exited", exit_code)
            return

    def _handle_line(self, raw: Union[str, bytes]) -> None:
        line = (raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else raw).strip()
        if not line:
            return
        if not line.startswith("{"):
            if _LOG_LIMIT.allow(f"{self.name}:non-json"):
                logger.debug("%s: skipped a non-JSON stdout line (%d chars)", self.name, len(line))
            return
        try:
            msg = json.loads(line)
        except ValueError:
            if _LOG_LIMIT.allow(f"{self.name}:bad-json"):
                logger.debug("%s: skipped an unparsable stdout line (%d chars)", self.name, len(line))
            return
        if not isinstance(msg, dict):
            return
        # One bad frame must never kill the shared reader (and with it every seat on it): F06.
        try:
            inbound = self._codec.decode(msg)
            if inbound is None:
                if _LOG_LIMIT.allow(f"{self.name}:unroutable"):
                    logger.debug("%s: dropped an unroutable frame (keys=%s)", self.name, sorted(msg)[:8])
                return
            self._route(inbound)
        except Exception:  # noqa: BLE001 - logged with traceback by _log_failure
            self._log_failure("%s: dropped an inbound frame that failed to route (method=%r)", self.name,
                              str(msg.get("method") or "")[:_METHOD_LOG_CHARS], key="route")

    def _route(self, inbound: Inbound) -> None:
        if inbound.kind == "response":
            self._route_response(inbound)
        elif inbound.kind == "request":
            self._route_request(inbound)
        elif inbound.kind == "notification":
            self._route_notification(inbound)
        else:
            raise ValueError(f"codec returned unknown frame kind {inbound.kind!r}")

    def _route_response(self, inbound: Inbound) -> None:
        with self._lock:
            pending = self._routes.pop(inbound.id, None)
        if pending is None:
            if _LOG_LIMIT.allow(f"{self.name}:stray-response"):
                logger.debug("%s: dropped a response for an unknown, cancelled or timed-out id %r", self.name, inbound.id)
            return
        pending.response_received = True
        error = None
        if inbound.error is not None:
            error = RpcRemoteError(pending.method, inbound.error.get("code", jsonrpc.INTERNAL_ERROR),
                                   inbound.error.get("message", ""), inbound.error.get("data"))
        if pending.key is None:
            self._deliver_response(pending, inbound.result, error)
        else:
            self._enqueue(pending.key, ("response", pending, inbound.result, error), counts_request=False)

    def _route_request(self, inbound: Inbound) -> None:
        method = inbound.method
        with self._lock:
            handler = self._request_handlers.get(method) or self._request_handlers.get(None)
        if handler is None:
            frame = self._codec.encode_error(inbound, jsonrpc.METHOD_NOT_FOUND,
                                             f"Method not found: {method[:_METHOD_LOG_CHARS]}")
            self._enqueue_write(self._encode_line(frame), force=True)
            return
        key = self._key_for(method, inbound.params)
        sreq = ServerRequest(self, inbound, key)
        if not self._enqueue(key, ("request", sreq, handler), counts_request=True):
            if _LOG_LIMIT.allow(f"{self.name}:overload"):
                logger.warning("%s: answered server request %r with OVERLOADED (lane %r has %d open requests)",
                               self.name, method[:_METHOD_LOG_CHARS], key, self._max_requests_per_key)
            frame = self._codec.encode_error(inbound, OVERLOADED, "Client is busy: too many pending requests")
            self._enqueue_write(self._encode_line(frame), force=True)

    def _route_notification(self, inbound: Inbound) -> None:
        method = inbound.method
        with self._lock:
            handler = self._notification_handlers.get(method) or self._notification_handlers.get(None)
        if handler is None:
            if _LOG_LIMIT.allow(f"{self.name}:unhandled:{method[:_METHOD_LOG_CHARS]}"):
                logger.debug("%s: no handler for notification %r", self.name, method[:_METHOD_LOG_CHARS])
            return
        key = self._key_for(method, inbound.params)
        self._enqueue(key, ("notification", Notification(method, inbound.params, key), handler), counts_request=False)

    def _key_for(self, method: str, params: Any) -> Hashable:
        if self._key_fn is None:
            return DEFAULT_LANE
        try:
            key = self._key_fn(method, params)
            hash(key)
        except Exception:
            if _LOG_LIMIT.allow(f"{self.name}:key-fn"):
                logger.warning("%s: key_fn failed for %r; using the default lane", self.name,
                               method[:_METHOD_LOG_CHARS], exc_info=True)
            return DEFAULT_LANE
        return DEFAULT_LANE if key is None else key

    # ------------------------------------------------------------------ lanes
    def _enqueue(self, key: Hashable, item: tuple, *, counts_request: bool) -> bool:
        with self._lanes_lock:
            lane = self._lanes.get(key)
            if lane is None:
                lane = self._lanes[key] = _Lane(key)
            if counts_request:
                if lane.open_requests >= self._max_requests_per_key:
                    return False
                lane.open_requests += 1
            lane.items.append(item)
            depth = len(lane.items)
            if not lane.running:
                lane.running = True
                thread = threading.Thread(target=self._lane_loop, args=(lane,), daemon=True,
                                          name=f"concile-rpc-{self.name}-lane")
                self._lane_threads.add(thread)
                thread.start()
        if depth > self._lane_high_water and _LOG_LIMIT.allow(f"{self.name}:high-water"):
            logger.warning("%s: dispatch lane %r holds %d queued frames (slow handler)", self.name, key, depth)
        return True

    def _lane_loop(self, lane: _Lane) -> None:
        while True:
            with self._lanes_lock:
                if not lane.items:
                    lane.running = False
                    if lane.open_requests == 0 and self._lanes.get(lane.key) is lane:
                        del self._lanes[lane.key]
                    self._lane_threads.discard(threading.current_thread())
                    return
                item = lane.items.popleft()
            try:
                self._run_item(item)
            except Exception:  # noqa: BLE001 - logged with traceback by _log_failure; the lane keeps running
                self._log_failure("%s: dispatch of a %s failed", self.name, item[0], key="lane")

    def _run_item(self, item: tuple) -> None:
        kind = item[0]
        if kind == "notification":
            _, note, handler = item
            try:
                handler(note)
            except Exception:
                if _LOG_LIMIT.allow(f"{self.name}:notification-handler:{note.method[:_METHOD_LOG_CHARS]}"):
                    logger.warning("%s: handler for notification %r failed", self.name,
                                   note.method[:_METHOD_LOG_CHARS], exc_info=True)
        elif kind == "request":
            self._run_request(item[1], item[2])
        else:
            _, pending, result, error = item
            self._deliver_response(pending, result, error)

    def _run_request(self, sreq: ServerRequest, handler: RequestHandler) -> None:
        if self.closed:
            logger.debug("%s: dropped queued server request %r: connection terminated", self.name,
                         sreq.method[:_METHOD_LOG_CHARS])
            sreq.discard()
            return
        try:
            result = handler(sreq)
        except RpcHandlerError as exc:
            self._answer_failure(sreq, exc.code, exc.message, exc.data)
            return
        except Exception:
            if _LOG_LIMIT.allow(f"{self.name}:request-handler:{sreq.method[:_METHOD_LOG_CHARS]}"):
                logger.warning("%s: handler for server request %r failed; answering INTERNAL_ERROR", self.name,
                               sreq.method[:_METHOD_LOG_CHARS], exc_info=True)
            self._answer_failure(sreq, jsonrpc.INTERNAL_ERROR, "Internal error")
            return
        if result is DEFERRED or sreq.answered:
            return
        try:
            sreq.respond(result)
        except (TypeError, ValueError):
            logger.warning("%s: result of server request %r is not JSON-serializable; answering INTERNAL_ERROR",
                           self.name, sreq.method[:_METHOD_LOG_CHARS], exc_info=True)
            self._answer_failure(sreq, jsonrpc.INTERNAL_ERROR, "Internal error")

    def _answer_failure(self, sreq: ServerRequest, code: int, message: str, data: Any = None) -> None:
        if sreq.answered:
            return
        try:
            sreq.fail(code, message, data)
        except (TypeError, ValueError):
            logger.warning("%s: error data for %r is not JSON-serializable", self.name,
                           sreq.method[:_METHOD_LOG_CHARS], exc_info=True)
            sreq.fail(code, message)

    def _release_request_slot(self, key: Hashable) -> None:
        with self._lanes_lock:
            lane = self._lanes.get(key)
            if lane is None:
                return
            lane.open_requests = max(0, lane.open_requests - 1)
            if lane.open_requests == 0 and not lane.running and not lane.items:
                del self._lanes[key]

    def _deliver_response(self, pending: PendingRequest, result: Any, error: Optional[RpcRemoteError]) -> None:
        if pending.done():
            return  # timed out or cancelled meanwhile: its hook must not act on a request nobody awaits
        try:
            if pending._hook is not None:
                pending._hook(result, error)
        except Exception:
            logger.warning("%s: response hook of %r failed", self.name, pending.method[:_METHOD_LOG_CHARS],
                           exc_info=True)
        finally:
            pending._settle(result, error)

    # ------------------------------------------------------------------ pending bookkeeping
    def _abandon(self, pending: PendingRequest, error: RpcError) -> bool:
        with self._lock:
            if self._routes.get(pending.id) is pending:
                del self._routes[pending.id]
        return pending._settle(None, error)

    def _forget(self, pending: PendingRequest) -> None:
        with self._lock:
            self._unsettled.pop(id(pending), None)

    # ------------------------------------------------------------------ stderr
    def _stderr_loop(self) -> None:
        stream = self._proc.stderr
        try:
            while True:
                chunk = stream.readline(_STDERR_CHUNK)
                if not chunk:
                    break
                self._stderr.feed(chunk)
        except (OSError, ValueError):
            logger.debug("%s: stderr reader stopped", self.name, exc_info=True)
        finally:
            self._stderr.finish()

    # ------------------------------------------------------------------ termination
    def _transport_failed(self, reason: str) -> None:
        with self._lock:
            if self._close_requested:
                reason = "connection closed"  # close() killed a child that had stopped reading stdin
        self._terminate(reason, self._proc.poll())
        terminate_tree(self._proc, grace=self._close_grace, wait=False)

    def _terminate(self, reason: str, exit_code: Optional[int]) -> None:
        """Exactly once: fail every routed request, stop the writer, run the close callbacks."""
        with self._lock:
            if self._termination is not None:
                return
            error = RpcConnectionClosed(self.name, reason, exit_code=exit_code, stderr_tail=self._stderr.text())
            self._termination = error
            routed = list(self._routes.values())
            self._routes.clear()
            callbacks = list(self._close_callbacks)
            self._close_callbacks.clear()
        self._closed_event.set()
        self._stop_writer(discard=True)
        for pending in routed:
            pending._settle(None, error)
        for callback in callbacks:
            self._run_close_callback(callback, error)

    def _run_close_callback(self, callback: CloseCallback, error: RpcConnectionClosed) -> None:
        try:
            callback(error)
        except Exception:
            logger.warning("%s: close callback failed", self.name, exc_info=True)

    def _owns(self, thread: threading.Thread) -> bool:
        if thread in (self._reader_thread, self._writer_thread, self._stderr_thread, self._exit_thread):
            return True
        with self._lanes_lock:
            return thread in self._lane_threads

    def close(self, *, grace: Optional[float] = None) -> None:
        """Idempotent clean shutdown: flush queued frames, close stdin, wait, `terminate_tree`, join threads.

        A concurrent second caller waits for the first one; a call from the connection's own threads
        (handlers, hooks, close callbacks) starts or joins the shutdown without waiting for itself.
        """
        grace_s = self._close_grace if grace is None else max(0.0, float(grace))
        me = threading.current_thread()
        with self._lock:
            first = not self._close_requested
            self._close_requested = True
        if not first:
            if not self._owns(me) and not self._close_done.wait(6 * grace_s + 5.0):
                logger.warning("%s: concurrent close did not finish in time", self.name)
            return
        try:
            self._close(grace_s, me)
        finally:
            self._close_done.set()

    def _close(self, grace: float, me: threading.Thread) -> None:
        proc = self._proc
        with self._wcond:
            self._accepting = False
            self._wcond.notify_all()
        flushed = me is self._writer_thread or self._wait_flushed(grace)
        self._stop_writer(discard=not flushed)
        writer = self._writer_thread
        if writer is not None and writer is not me:
            writer.join(grace if flushed else 0.0)
        if writer is None or not writer.is_alive():
            self._close_stream(proc.stdin, "stdin")  # EOF: the child's cue to exit on its own
        try:
            proc.wait(timeout=grace)
        except subprocess.TimeoutExpired:
            logger.debug("%s: process did not exit within %.1fs after stdin EOF", self.name, grace)
        if me is not self._reader_thread:
            terminate_tree(proc, grace=grace, wait=True)
        else:
            terminate_tree(proc, grace=grace, wait=False)
        for thread in (writer, self._reader_thread, self._stderr_thread, self._exit_thread):
            if thread is not None and thread is not me:
                thread.join(grace + self._exit_wait)
                if thread.is_alive():
                    logger.warning("%s: thread %s did not stop", self.name, thread.name)
        self._close_stream(proc.stdin, "stdin")
        self._terminate("connection closed", proc.poll())
        deadline = time.monotonic() + grace
        while True:
            with self._lanes_lock:
                lanes = [t for t in self._lane_threads if t is not me]
            if not lanes:
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                logger.warning("%s: %d dispatch lane(s) still busy after close", self.name, len(lanes))
                break
            lanes[0].join(remaining)
        with self._lock:
            leftovers = list(self._unsettled.values())
            error = self._termination
        for pending in leftovers:  # keyed responses stuck behind a handler that never returned
            pending._settle(None, error)
        reader = self._reader_thread
        if reader is None or not reader.is_alive():
            self._close_stream(proc.stdout, "stdout")
        stderr_thread = self._stderr_thread
        if stderr_thread is None or not stderr_thread.is_alive():
            self._close_stream(getattr(proc, "stderr", None), "stderr")

    def _close_stream(self, stream: Any, label: str) -> None:
        if stream is None:
            return
        try:
            stream.close()
        except (OSError, ValueError):
            logger.debug("%s: closing %s failed", self.name, label, exc_info=True)

    def _log_failure(self, message: str, *args: Any, key: str = "reader") -> None:
        if self._critical_path:
            warn_critical(logger, self._critical_path, message, *args, limiter=_LOG_LIMIT, key=f"{self.name}:{key}")
        elif _LOG_LIMIT.allow(f"{self.name}:{key}"):
            logger.warning(message, *args, exc_info=True)

    def __repr__(self) -> str:
        state = "closed" if self.closed else ("open" if self._started else "new")
        return f"<JsonRpcConnection {self.name} pid={self.pid} {state}>"
