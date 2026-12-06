"""Per-instance runtime of the OpenAI-compatible HTTP driver, bound as `registry.Instance.adapter`.

One runtime per instance, shared by every seat on it. It answers what the orchestrator asks of an adapter
(`resolve_access_policy`, `list_models`, `cancel`, `close`) and runs one streamed chat completion per turn:

* Context: there is no server-side session. The turn prompt is the room projection Concile builds for a seat
  without a provider session (the full transcript within the projection budget), sent as one `user` message;
  the session never reports a session id, so every turn gets the full context again.
* Streaming: `stream: true` with `stream_options.include_usage`; `choices[0].delta.content` grows the answer,
  `reasoning_content` / `reasoning` the thinking text; `data: [DONE]` ends the stream. A server that ignores
  `stream` and answers with one JSON body is accepted as well.
* Cancel: Stop (`cancel(run_key)`), `TurnInput.cancellation_requested` and the turn deadlines close the
  connection (`client.Connection.abort`); the blocked read returns and the turn ends cancelled/interrupted.
* Deadlines: a `ProgressDeadline` (total, idle, progress-extended maximum) checked by a watchdog thread.
* Secrets: the API key is resolved from its reference when the instance is bound, kept only here (never in a
  repr), and the `Authorization` header is built right before each request. Headers are never logged.
"""

from __future__ import annotations

import json
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Mapping, Optional

from concile import __version__
from concile.i18n import t
from concile.log import get_logger
from concile.providers.base import TurnInput
from concile.providers.openai_http.client import (
    Connection,
    HttpStatusError,
    ProtocolError,
    TransportError,
    iter_sse_data,
    json_headers,
    open_request,
    read_json,
)
from concile.providers.openai_http.config import DRIVER_KIND
from concile.providers.timeouts import ProgressDeadline, TurnTimeoutError
from concile.redaction import TurnCancelledError, TurnExecutionError, redact_text

logger = get_logger(__name__)

MODELS_TTL_S = 300.0
WATCHDOG_INTERVAL_S = 0.2
_USER_AGENT = f"Concile/{__version__}"
_RETRYABLE_STATUS = frozenset({408, 409, 425, 429})
_AUTH_STATUS = frozenset({401, 403})


class HttpTurnError(TurnExecutionError):
    """A failed HTTP turn with what `ProviderFailure` needs beyond the message (never outcome-unknown:
    the seat has no tools, so a failed completion had no effects)."""

    def __init__(self, message: str, *, code: str, retryable: bool, reset_at: Optional[float] = None,
                 status: Optional[int] = None, **kwargs: Any) -> None:
        super().__init__(message, **kwargs)
        self.code = code
        self.retryable = retryable
        self.reset_at = reset_at
        self.status = status


@dataclass
class _Accumulator:
    text: str = ""
    thinking: str = ""
    model: str = ""
    usage: Dict[str, int] = field(default_factory=dict)
    finish_reason: str = ""
    done: bool = False


@dataclass
class _ActiveTurn:
    """Control block of one running request: its connection and why it was aborted ('' = not aborted)."""

    conn: Connection = field(default_factory=Connection)
    reason: str = ""  # cancel | total | idle | closed
    limit_s: int = 0
    last_activity: float = field(default_factory=time.monotonic)
    lock: threading.Lock = field(default_factory=threading.Lock)

    def abort(self, reason: str, limit_s: int = 0) -> bool:
        with self.lock:
            if self.reason:
                return False
            self.reason, self.limit_s = reason, limit_s
        return self.conn.abort()

    def touch(self) -> None:
        self.last_activity = time.monotonic()


def _count(value: Any) -> int:
    return int(value) if isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0 else 0


def usage_from_openai(raw: Any) -> Dict[str, int]:
    """OpenAI `usage` (`prompt_tokens`, `completion_tokens`, `*_details`) in Concile's snake_case shape."""
    if not isinstance(raw, Mapping):
        return {}
    inp, out = _count(raw.get("prompt_tokens")), _count(raw.get("completion_tokens"))
    usage = {"input_tokens": inp, "output_tokens": out, "total_tokens": _count(raw.get("total_tokens")) or inp + out}
    prompt_details = raw.get("prompt_tokens_details")
    if isinstance(prompt_details, Mapping) and _count(prompt_details.get("cached_tokens")):
        usage["cache_read_tokens"] = _count(prompt_details["cached_tokens"])
    completion_details = raw.get("completion_tokens_details")
    if isinstance(completion_details, Mapping) and _count(completion_details.get("reasoning_tokens")):
        usage["reasoning_tokens"] = _count(completion_details["reasoning_tokens"])
    return usage


def _model_entries(payload: Any) -> List[Dict[str, Any]]:
    """`GET /models` (`{"data": [...]}`, also a bare list or `{"models": [...]}`) as catalog entries."""
    items = payload
    if isinstance(payload, Mapping):
        items = payload.get("data") if isinstance(payload.get("data"), list) else payload.get("models")
    if not isinstance(items, list):
        raise ProtocolError("model listing is not a list")
    out: List[Dict[str, Any]] = []
    seen = set()
    for item in items:
        mid = item.get("id") or item.get("model") or item.get("name") if isinstance(item, Mapping) else item
        mid = str(mid or "").strip()[:200] if isinstance(mid, str) else ""
        if mid and mid not in seen:
            seen.add(mid)
            out.append({"id": mid, "label": mid})
    return out


class OpenAIHttpRuntime:
    """Runtime of one OpenAI-compatible HTTP instance (see the module docstring)."""

    supports_progress_timeout = True  # honours `max_timeout` through `ProgressDeadline`
    supports_mcp_profile = False

    def __init__(self, instance_id: str, label: str, config: Mapping[str, Any], *, api_key: str = "") -> None:
        self.instance_id = instance_id
        self.label = label or instance_id
        self._base_url = str(config["base_url"])
        self._extra_headers: Dict[str, str] = dict(config.get("headers") or {})
        self._default_model = str(config.get("default_model") or "")
        self._connect_timeout = float(config["connect_timeout_s"])
        self._api_key = api_key
        self._lock = threading.Lock()
        self._models_lock = threading.Lock()  # single-flight model listing
        self._models: Optional[List[Dict[str, Any]]] = None
        self._models_at = 0.0
        self._active: Dict[str, _ActiveTurn] = {}
        self._closed = False

    def __repr__(self) -> str:
        return f"OpenAIHttpRuntime(instance_id={self.instance_id!r}, base_url={self._base_url!r})"

    # ------------------------------------------------------------------ requests

    def _headers(self, *, accept: str) -> Dict[str, str]:
        headers = json_headers(self._extra_headers, _USER_AGENT, accept=accept)
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"
        return headers

    def _url(self, path: str) -> str:
        return f"{self._base_url}/{path}"

    # ------------------------------------------------------------------ catalog

    def list_models(self, force_refresh: bool = False) -> List[Dict[str, Any]]:
        """Models of `GET <base_url>/models`, cached for `MODELS_TTL_S` (raises when the listing fails)."""
        with self._models_lock:
            if (not force_refresh and self._models is not None
                    and time.monotonic() - self._models_at < MODELS_TTL_S):
                return [dict(m) for m in self._models]
            conn = Connection()
            try:
                resp = open_request(self._url("models"), method="GET", headers=self._headers(accept="application/json"),
                                    body=None, connect_timeout=self._connect_timeout,
                                    read_timeout=self._connect_timeout, tracker=conn)
                with resp:
                    payload = read_json(resp)
            except (OSError, ValueError) as exc:  # socket errors and malformed JSON (json.JSONDecodeError)
                raise TransportError(redact_text(f"{type(exc).__name__}: {exc}")[:300]) from None
            models = _model_entries(payload)
            self._models, self._models_at = models, time.monotonic()
            return [dict(m) for m in models]

    # ------------------------------------------------------------------ access policy

    @staticmethod
    def resolve_access_policy(access_mode: str) -> Dict[str, Any]:
        """Every mode runs read-only: the endpoint gets no tools, so it can neither read nor write the workspace.

        Modes above read-only are not blocked (that would refuse a seat for asking more than it can use) but
        reported with the effective mode `read-only` and a reason (fail closed, rule A.3/4).
        """
        norm = str(access_mode or "read-only").strip().lower()
        return {
            "configured_access_mode": norm,
            "effective_access_mode": "read-only",
            "enforceable": True,
            "blocked": False,
            "enforcement": "http_no_tools",
            "blocks_file_writes": True,
            "blocks_shell": True,
            "blocks_mcp_mutations": True,
            "reason_key": "" if norm == "read-only" else "http_provider.read_only_only",
            "cli_flags": [],
        }

    # ------------------------------------------------------------------ control

    def cancel(self, run_key: str) -> bool:
        """Close the connection of the turn `run_key` (Stop). Returns True when a running request was aborted."""
        with self._lock:
            turn = self._active.get(str(run_key or ""))
        return bool(turn is not None and turn.abort("cancel"))

    def close(self) -> None:
        """Abort every running request; the runtime refuses new turns afterwards."""
        with self._lock:
            self._closed = True
            turns = list(self._active.values())
        for turn in turns:
            turn.abort("closed")

    # ------------------------------------------------------------------ turns

    def _resolve_model(self, requested: Optional[str]) -> str:
        model = str(requested or "").strip() or self._default_model
        if model:
            return model
        try:
            listed = self.list_models()
        except (TransportError, HttpStatusError, ProtocolError) as exc:
            logger.info("Model listing of instance %r failed while choosing a model: %s", self.instance_id, exc)
            listed = []
        if not listed:
            raise HttpTurnError(t("http_provider.no_model", instance=self.instance_id), code="no_model", retryable=False)
        return str(listed[0]["id"])

    def run_turn(
        self,
        inp: TurnInput,
        *,
        on_text: Callable[[str], None],
        on_thinking: Callable[[str], None],
        on_activity: Callable[[str], None],
    ) -> Dict[str, Any]:
        """Run one streamed completion for `inp`; returns the turn result (`response`, `thinking`, `usage`, ...).

        Raises `TurnCancelledError` (Stop / close), `TurnTimeoutError` (deadline) or `HttpTurnError`, each with
        the partial output streamed so far.
        """
        run_key = inp.run_key
        turn = _ActiveTurn()
        with self._lock:
            if self._closed:
                raise RuntimeError(f"instance `{self.instance_id}` is closed")
            if run_key in self._active:
                raise RuntimeError(t("provider.turn_already_active", provider=self.label))
            self._active[run_key] = turn
        acc = _Accumulator()
        stop = threading.Event()
        watchdog = threading.Thread(target=self._watch, args=(turn, inp, stop, on_activity), daemon=True,
                                    name=f"concile-http-watchdog-{self.instance_id}")
        try:
            if inp.cancellation_requested is not None and inp.cancellation_requested():
                turn.abort("cancel")
                raise self._turn_error(turn, acc, None)
            model = self._resolve_model(inp.model)
            acc.model = model
            watchdog.start()
            self._stream(inp, model, turn, acc, on_text, on_thinking)
        except (TransportError, HttpStatusError, ProtocolError, OSError, ValueError) as exc:
            raise self._turn_error(turn, acc, exc) from None
        finally:
            stop.set()
            if watchdog.is_alive():  # no activity event may follow the turn's terminal event
                watchdog.join(2.0)
            with self._lock:
                if self._active.get(run_key) is turn:
                    del self._active[run_key]
        if turn.reason and not acc.finish_reason:  # aborted mid-stream (a finished answer stays completed)
            raise self._turn_error(turn, acc, None)
        return {"response": acc.text, "thinking": acc.thinking, "thread_id": "", "transport": DRIVER_KIND,
                "model": acc.model, "usage": dict(acc.usage), "finish_reason": acc.finish_reason}

    def _watch(self, turn: _ActiveTurn, inp: TurnInput, stop: threading.Event,
               on_activity: Callable[[str], None]) -> None:
        """Deadline / Stop watchdog: aborts the connection; never raises (it runs on its own thread)."""
        deadline = ProgressDeadline(inp.timeout_s, inp.idle_timeout_s, inp.max_timeout_s)
        try:
            while not stop.wait(WATCHDOG_INTERVAL_S):
                if inp.cancellation_requested is not None and inp.cancellation_requested():
                    turn.abort("cancel")
                    return
                kind, limit, ext = deadline.check(time.monotonic(), turn.last_activity)
                if ext is not None:
                    on_activity(ProgressDeadline.format_extension(self.label, ext))
                if kind:
                    turn.abort(kind, limit)
                    return
        except Exception:
            logger.warning("HTTP turn watchdog of instance %r failed; closing the request", self.instance_id,
                           exc_info=True)
            turn.abort("closed")

    def _stream(self, inp: TurnInput, model: str, turn: _ActiveTurn, acc: _Accumulator,
                on_text: Callable[[str], None], on_thinking: Callable[[str], None]) -> None:
        body = json.dumps({
            "model": model,
            "messages": [{"role": "user", "content": inp.prompt}],
            "stream": True,
            "stream_options": {"include_usage": True},
        }, ensure_ascii=False).encode("utf-8")
        resp = open_request(self._url("chat/completions"), method="POST",
                            headers=self._headers(accept="text/event-stream"), body=body,
                            connect_timeout=self._connect_timeout, read_timeout=None, tracker=turn.conn)
        with resp:
            turn.touch()
            content_type = str(resp.headers.get("Content-Type") or "").lower()
            if "text/event-stream" not in content_type:
                self._apply_message(read_json(resp), acc, on_text, on_thinking)
                return
            for data in iter_sse_data(resp.readline):
                turn.touch()
                if data.strip() == "[DONE]":
                    acc.done = True
                    return
                try:
                    chunk = json.loads(data)
                except ValueError:
                    raise ProtocolError("a stream chunk is not JSON") from None
                self._apply_chunk(chunk, acc, on_text, on_thinking)
        if not acc.finish_reason and not turn.reason:
            raise ProtocolError("the stream ended before the completion finished")

    @staticmethod
    def _apply_chunk(chunk: Any, acc: _Accumulator, on_text: Callable[[str], None],
                     on_thinking: Callable[[str], None]) -> None:
        if not isinstance(chunk, Mapping):
            raise ProtocolError("a stream chunk is not an object")
        if chunk.get("error"):
            raise ProtocolError(f"error event: {_error_text(chunk['error'])}")
        if isinstance(chunk.get("model"), str) and chunk["model"].strip():
            acc.model = chunk["model"].strip()[:200]
        if isinstance(chunk.get("usage"), Mapping):
            acc.usage = usage_from_openai(chunk["usage"])
        choices = chunk.get("choices")
        for choice in choices if isinstance(choices, list) else ():
            if not isinstance(choice, Mapping) or choice.get("index", 0) != 0:
                continue
            delta = choice.get("delta") if isinstance(choice.get("delta"), Mapping) else {}
            thinking = delta.get("reasoning_content") or delta.get("reasoning")
            if isinstance(thinking, str) and thinking:
                acc.thinking += thinking
                on_thinking(acc.thinking)
            content = delta.get("content")
            if isinstance(content, str) and content:
                acc.text += content
                on_text(acc.text)
            if isinstance(choice.get("finish_reason"), str) and choice["finish_reason"]:
                acc.finish_reason = choice["finish_reason"]

    @staticmethod
    def _apply_message(payload: Any, acc: _Accumulator, on_text: Callable[[str], None],
                       on_thinking: Callable[[str], None]) -> None:
        """A non-streamed chat completion (`choices[0].message`)."""
        if not isinstance(payload, Mapping) or payload.get("error"):
            detail = _error_text(payload.get("error")) if isinstance(payload, Mapping) else "not an object"
            raise ProtocolError(f"invalid completion: {detail}")
        choices = payload.get("choices")
        first = choices[0] if isinstance(choices, list) and choices and isinstance(choices[0], Mapping) else None
        message = first.get("message") if first is not None else None
        if not isinstance(message, Mapping):
            raise ProtocolError("the completion has no message")
        if isinstance(payload.get("model"), str) and payload["model"].strip():
            acc.model = payload["model"].strip()[:200]
        acc.usage = usage_from_openai(payload.get("usage"))
        thinking = message.get("reasoning_content") or message.get("reasoning")
        if isinstance(thinking, str) and thinking:
            acc.thinking = thinking
            on_thinking(acc.thinking)
        if isinstance(message.get("content"), str):
            acc.text = message["content"]
            if acc.text:
                on_text(acc.text)
        acc.finish_reason = str(first.get("finish_reason") or "stop")
        acc.done = True

    def _turn_error(self, turn: _ActiveTurn, acc: _Accumulator, exc: Optional[BaseException]) -> BaseException:
        """The turn's terminal exception: the abort reason wins over the read error it caused."""
        partial = {"partial_text": acc.text, "partial_thinking": acc.thinking, "usage": dict(acc.usage)}
        if turn.reason in ("cancel", "closed"):
            return TurnCancelledError(t("provider.cancelled", provider=self.label), **partial)
        if turn.reason == "total":
            return TurnTimeoutError(t("provider.timeout_total", provider=self.label, timeout=turn.limit_s), **partial)
        if turn.reason == "idle":
            return TurnTimeoutError(t("provider.timeout_idle", provider=self.label, idle=turn.limit_s), **partial)
        if isinstance(exc, HttpTurnError):
            return exc
        if isinstance(exc, HttpStatusError):
            return self._status_error(exc, partial)
        if isinstance(exc, ProtocolError):
            return HttpTurnError(t("http_provider.bad_response", provider=self.label, detail=redact_text(str(exc))[:300]),
                                 code="protocol", retryable=False, **partial)
        detail = redact_text(str(exc) or type(exc).__name__)[:300]
        return HttpTurnError(t("http_provider.unreachable", provider=self.label, url=self._base_url, detail=detail),
                             code="network", retryable=True, **partial)

    def _status_error(self, exc: HttpStatusError, partial: Dict[str, Any]) -> HttpTurnError:
        status, detail = exc.status, exc.detail or "-"
        if status == 429:
            retry = ""
            if exc.reset_at is not None:
                retry = t("http_provider.retry_after", seconds=max(0, int(round(exc.reset_at - time.time()))))
            return HttpTurnError(t("http_provider.rate_limited", provider=self.label, retry=retry, detail=detail),
                                 code="http_429", retryable=True, reset_at=exc.reset_at, status=status, **partial)
        if status in _AUTH_STATUS:
            return HttpTurnError(t("http_provider.auth_failed", provider=self.label, status=status, detail=detail),
                                 code="auth", retryable=False, status=status, **partial)
        return HttpTurnError(t("http_provider.http_error", provider=self.label, status=status, detail=detail),
                             code=f"http_{status}", retryable=status >= 500 or status in _RETRYABLE_STATUS,
                             reset_at=exc.reset_at, status=status, **partial)


def _error_text(err: Any) -> str:
    if isinstance(err, Mapping):
        err = err.get("message") or err.get("type") or err.get("code") or ""
    return redact_text(" ".join(str(err or "").split()))[:300]

