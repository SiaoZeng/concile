"""urllib transport of the OpenAI-compatible HTTP driver: abortable requests and the SSE event parser.

* `Connection` tracks the socket of one in-flight request so another thread (Stop, deadline watchdog) can
  `abort()` it: `shutdown(SHUT_RDWR)` makes the blocked read return at once and the server sees the client
  close the connection, which is how an OpenAI-compatible server cancels a generation.
* The opener has no proxy handler (environment proxies are ignored: the bearer key and the prompt go only to
  the configured host) and no redirect handler (urllib would replay the `Authorization` header to any
  redirect target, even over plain http); a 3xx answer is an error.
* Request headers are built by the caller at request time and never logged; `HttpStatusError` carries the
  status, the `Retry-After` value and a redacted, length-capped error detail from the body, never headers.
"""

from __future__ import annotations

import email.utils
import functools
import http.client
import json
import socket
import ssl
import threading
import time
import urllib.error
import urllib.request
from typing import Any, Callable, Dict, Iterator, Mapping, Optional

from concile.log import get_logger
from concile.redaction import redact_text

logger = get_logger(__name__)

MAX_SSE_LINE = 1 << 20  # one SSE line (a JSON chunk) may not exceed 1 MiB
MAX_JSON_BODY = 8 << 20  # non-streamed answers and model listings
MAX_ERROR_DETAIL = 300
_ERROR_BODY_PEEK = 16 << 10


class HttpStatusError(Exception):
    """A non-2xx answer: status, parsed `Retry-After` (epoch seconds or None) and a redacted detail."""

    def __init__(self, status: int, detail: str, *, reset_at: Optional[float] = None) -> None:
        super().__init__(f"HTTP {status}: {detail}" if detail else f"HTTP {status}")
        self.status = int(status)
        self.detail = detail
        self.reset_at = reset_at


class TransportError(Exception):
    """The endpoint could not be reached or the connection broke (message is redacted, without headers)."""


class ProtocolError(Exception):
    """The answer is not a valid OpenAI-compatible response (message is redacted)."""


class ReadTimeout(TransportError):
    """A socket read exceeded the request's read timeout (no answer within the bound)."""


class Connection:
    """The socket of one request, abortable from another thread (before or after it is connected)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._sock: Optional[socket.socket] = None
        self._aborted = False

    @property
    def aborted(self) -> bool:
        return self._aborted

    def attach(self, sock: socket.socket) -> None:
        with self._lock:
            self._sock = sock
            aborted = self._aborted
        if aborted:
            _shutdown(sock)

    def abort(self) -> bool:
        """Close the connection now (idempotent). Returns True the first time."""
        with self._lock:
            first = not self._aborted
            self._aborted = True
            sock = self._sock
        if sock is not None:
            _shutdown(sock)
        return first


def _shutdown(sock: socket.socket) -> None:
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:  # already closed by the peer or by urllib's own cleanup
        logger.debug("socket shutdown on abort failed (already closed)", exc_info=True)


class _TrackedHTTPConnection(http.client.HTTPConnection):
    def __init__(self, host: str, *, tracker: Connection, read_timeout: Optional[float], **kwargs: Any) -> None:
        super().__init__(host, **kwargs)
        self._tracker, self._read_timeout = tracker, read_timeout

    def connect(self) -> None:
        super().connect()
        self.sock.settimeout(self._read_timeout)  # connect used the connect timeout; reads use the idle bound
        self._tracker.attach(self.sock)


class _TrackedHTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, host: str, *, tracker: Connection, read_timeout: Optional[float], **kwargs: Any) -> None:
        super().__init__(host, **kwargs)
        self._tracker, self._read_timeout = tracker, read_timeout

    def connect(self) -> None:
        super().connect()
        self.sock.settimeout(self._read_timeout)
        self._tracker.attach(self.sock)


class _HTTPHandler(urllib.request.HTTPHandler):
    def __init__(self, tracker: Connection, read_timeout: Optional[float]) -> None:
        super().__init__()
        self._conn_class = functools.partial(_TrackedHTTPConnection, tracker=tracker, read_timeout=read_timeout)

    def http_open(self, req: urllib.request.Request) -> http.client.HTTPResponse:
        return self.do_open(self._conn_class, req)


class _HTTPSHandler(urllib.request.HTTPSHandler):
    def __init__(self, tracker: Connection, read_timeout: Optional[float]) -> None:
        super().__init__(context=ssl.create_default_context())
        self._conn_class = functools.partial(_TrackedHTTPSConnection, tracker=tracker, read_timeout=read_timeout)

    def https_open(self, req: urllib.request.Request) -> http.client.HTTPResponse:
        return self.do_open(self._conn_class, req, context=self._context)


def _opener(tracker: Connection, read_timeout: Optional[float]) -> urllib.request.OpenerDirector:
    opener = urllib.request.OpenerDirector()
    for handler in (_HTTPHandler(tracker, read_timeout), _HTTPSHandler(tracker, read_timeout),
                    urllib.request.HTTPDefaultErrorHandler(), urllib.request.HTTPErrorProcessor()):
        opener.add_handler(handler)
    return opener


def parse_retry_after(value: Optional[str], *, now: Optional[float] = None) -> Optional[float]:
    """`Retry-After` (delta seconds or HTTP date) as epoch seconds; None when absent or malformed."""
    raw = str(value or "").strip()
    if not raw:
        return None
    current = time.time() if now is None else float(now)
    if raw.isdigit():
        return current + float(min(int(raw), 7 * 86400))
    try:
        parsed = email.utils.parsedate_to_datetime(raw)
    except (TypeError, ValueError, IndexError):
        logger.debug("ignoring a malformed Retry-After header", exc_info=True)
        return None
    if parsed is None or parsed.tzinfo is None:
        return None
    return max(current, parsed.timestamp())


def error_detail(body: bytes) -> str:
    """The server's error message (`{"error": {"message"}}`, `{"error": "..."}`, `{"detail"}` or text), redacted."""
    text = body.decode("utf-8", "replace").strip()
    try:
        data = json.loads(text)
    except ValueError:
        data = None
    if isinstance(data, Mapping):
        err = data.get("error")
        if isinstance(err, Mapping):
            text = str(err.get("message") or err.get("type") or err.get("code") or text)
        elif isinstance(err, str) and err.strip():
            text = err
        elif isinstance(data.get("detail"), str):
            text = data["detail"]
        elif isinstance(data.get("message"), str):
            text = data["message"]
    return redact_text(" ".join(text.split()))[:MAX_ERROR_DETAIL]


def open_request(
    url: str,
    *,
    method: str,
    headers: Mapping[str, str],
    body: Optional[bytes],
    connect_timeout: float,
    read_timeout: Optional[float],
    tracker: Connection,
) -> http.client.HTTPResponse:
    """Send one request; the 2xx response is returned open. Raises `HttpStatusError` / `TransportError`.

    `read_timeout` bounds every socket read after the connect (None = block until data or `abort()`).
    """
    req = urllib.request.Request(url, data=body, method=method, headers=dict(headers))
    try:
        return _opener(tracker, read_timeout).open(req, timeout=connect_timeout)
    except urllib.error.HTTPError as exc:
        try:
            peek = exc.read(_ERROR_BODY_PEEK) if exc.fp is not None else b""
        except (OSError, http.client.HTTPException):
            logger.debug("could not read the HTTP error body", exc_info=True)
            peek = b""
        finally:
            exc.close()
        reset_at = parse_retry_after(exc.headers.get("Retry-After") if exc.headers is not None else None)
        raise HttpStatusError(exc.code, error_detail(peek), reset_at=reset_at) from None
    except urllib.error.URLError as exc:
        raise TransportError(redact_text(str(exc.reason))[:MAX_ERROR_DETAIL]) from None
    except socket.timeout:
        raise ReadTimeout("no response within the read timeout") from None
    except (OSError, http.client.HTTPException) as exc:
        raise TransportError(redact_text(f"{type(exc).__name__}: {exc}")[:MAX_ERROR_DETAIL]) from None


def read_json(resp: http.client.HTTPResponse) -> Any:
    """The whole (bounded) JSON body of a response."""
    raw = resp.read(MAX_JSON_BODY + 1)
    if len(raw) > MAX_JSON_BODY:
        raise ValueError(f"response body exceeds {MAX_JSON_BODY} bytes")
    return json.loads(raw.decode("utf-8"))


def iter_sse_data(readline: Callable[[int], bytes]) -> Iterator[str]:
    """The `data` payloads of a `text/event-stream`, one per event (multi-line data joined with newlines).

    Comment lines and the `event`/`id`/`retry` fields are ignored; the caller stops at `[DONE]`.
    """
    data_lines = []
    while True:
        raw = readline(MAX_SSE_LINE + 1)
        if not raw:
            if data_lines:
                yield "\n".join(data_lines)
            return
        if len(raw) > MAX_SSE_LINE:
            raise ValueError(f"SSE line exceeds {MAX_SSE_LINE} bytes")
        line = raw.decode("utf-8", "replace").rstrip("\r\n")
        if not line:
            if data_lines:
                yield "\n".join(data_lines)
                data_lines = []
            continue
        if line.startswith(":"):
            continue
        name, _, value = line.partition(":")
        if name == "data":
            data_lines.append(value[1:] if value.startswith(" ") else value)


def json_headers(extra: Mapping[str, str], user_agent: str, *, accept: str) -> Dict[str, str]:
    """Non-secret request headers (the caller adds `Authorization` right before sending)."""
    return {**dict(extra), "Accept": accept, "Content-Type": "application/json", "User-Agent": user_agent}
