"""OpenAI-compatible HTTP driver (plan task 3H) against a local, threaded stdlib fake server.

Covers config validation (base-URL policy, secret references, non-secret headers), the model catalog, SSE
streaming with thinking and usage, cancel mid-stream (the connection is closed, one terminal event), deadline,
HTTP failure classification (429 / 401 / 500 / unreachable), secret handling (never logged, never echoed),
honest capabilities, an end-to-end seat turn through the orchestrator with an instance saved via
`instance_action`, and (3K) the model listings of custom instances in the catalog (cached, refreshable, failures
as a reason that never blocks the catalog). No external endpoint is contacted.
"""

from __future__ import annotations

import json
import logging
import socket
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import concile_server
from concile.dispatch_models import SendRequest
from concile.event_log import EventLog
from concile.i18n import t
from concile.log import ROOT_LOGGER_NAME
from concile.orchestrator import ConcileOrchestrator
from concile.providers import registry
from concile.providers.base import (
    SeatRef,
    SteerUnsupported,
    TextSnapshot,
    TurnInput,
    TurnStarted,
    TurnTerminal,
    UsageReport,
)
from concile.providers.drivers import DRIVER_SPECS, INSTANCE_ONLY_DRIVERS
from concile.providers.instances import validate_instance
from concile.providers.openai_http.client import iter_sse_data, parse_retry_after
from concile.providers.openai_http.config import is_loopback_host
from concile.providers.openai_http.runtime import OpenAIHttpRuntime
from concile.providers.registry import Instance, Unavailable

DRIVER = "openai_http"
# Deliberately not shaped like any known token, so redaction cannot hide a leak from the assertions.
_SECRET = "zebra-quartz-pineapple-4242-lantern"
_SECRET_ENV = "CONCILE_TEST_HTTP_KEY_REF"  # read by `env:` references only (never inherited by a child)


# --------------------------------------------------------------------------- fake OpenAI-compatible server


class _FakeState:
    def __init__(self) -> None:
        self.mode = "stream"
        self.requests: List[Dict[str, Any]] = []
        self.models = [{"id": "local-model", "object": "model"}, {"id": "second-model", "object": "model"}]
        self.retry_after = "7"
        self.first_chunk_sent = threading.Event()
        self.client_closed = threading.Event()
        self.stop = threading.Event()
        self.lock = threading.Lock()


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    state: _FakeState

    def log_message(self, fmt: str, *args: Any) -> None:  # keep pytest output clean
        return

    def _record(self, body: Optional[Dict[str, Any]]) -> None:
        with self.state.lock:
            self.state.requests.append({"method": self.command, "path": self.path,
                                        "headers": {k.lower(): v for k, v in self.headers.items()}, "body": body})

    def _json(self, status: int, payload: Any, headers: Optional[Dict[str, str]] = None) -> None:
        raw = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(raw)

    def _chunk(self, text: str) -> None:
        data = text.encode("utf-8")
        self.wfile.write(f"{len(data):x}\r\n".encode("ascii") + data + b"\r\n")
        self.wfile.flush()

    def _event(self, payload: Any) -> None:
        self._chunk("data: " + (payload if isinstance(payload, str) else json.dumps(payload)) + "\n\n")

    def do_GET(self) -> None:
        self._record(None)
        if self.path != "/v1/models":
            self._json(404, {"error": {"message": "not found"}})
            return
        self._json(200, {"object": "list", "data": self.state.models})

    def do_POST(self) -> None:
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
        self._record(body)
        mode = self.state.mode
        if mode == "429":
            self._json(429, {"error": {"message": "slow down"}}, {"Retry-After": self.state.retry_after})
        elif mode == "401":
            self._json(401, {"error": {"message": "invalid api key", "type": "invalid_request_error"}})
        elif mode == "500":
            self._json(500, {"error": {"message": "backend exploded"}})
        elif mode == "json":
            self._json(200, {"model": body.get("model"), "choices": [
                {"index": 0, "message": {"role": "assistant", "content": "whole answer", "reasoning_content": "hmm"},
                 "finish_reason": "stop"}], "usage": {"prompt_tokens": 4, "completion_tokens": 2, "total_tokens": 6}})
        else:
            self._stream(body, hang=mode == "hang")

    def _stream(self, body: Dict[str, Any], *, hang: bool) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        model = body.get("model")
        self._chunk(": keep-alive comment\n\n")
        self._event({"model": model, "choices": [{"index": 0, "delta": {"role": "assistant",
                                                                        "reasoning_content": "Think"}}]})
        self._event({"model": model, "choices": [{"index": 0, "delta": {"reasoning_content": "ing."}}]})
        self._event({"model": model, "choices": [{"index": 0, "delta": {"content": "Hello"}}]})
        self.state.first_chunk_sent.set()
        if hang:
            deadline = time.monotonic() + 15
            try:
                while time.monotonic() < deadline and not self.state.stop.is_set():
                    time.sleep(0.05)
                    self._chunk(": still thinking\n\n")
            except (BrokenPipeError, ConnectionResetError):
                self.state.client_closed.set()
            return
        self._event({"model": model, "choices": [{"index": 0, "delta": {"content": " world"}}]})
        self._event({"model": model, "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]})
        self._event({"model": model, "choices": [], "usage": {
            "prompt_tokens": 11, "completion_tokens": 3, "total_tokens": 14,
            "prompt_tokens_details": {"cached_tokens": 5}, "completion_tokens_details": {"reasoning_tokens": 2}}})
        self._event("[DONE]")
        self._chunk("")  # terminating zero-length chunk


@pytest.fixture
def fake():
    state = _FakeState()
    handler = type("Handler", (_Handler,), {"state": state})
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    state.base_url = f"http://127.0.0.1:{server.server_address[1]}/v1"
    yield state
    state.stop.set()
    server.shutdown()
    server.server_close()


@pytest.fixture
def secret_env(monkeypatch):
    monkeypatch.setenv(_SECRET_ENV, _SECRET)


def _spec(base_url: str, **config: Any):
    return validate_instance(instance_id="local", driver=DRIVER, label="Local LLM",
                             config={"base_url": base_url, **config})


def _bind(spec) -> Instance:
    result, runtime = registry.bind_instance(spec, default_adapters={}, data_dir=Path("/nonexistent"),
                                             approval_bridge_enabled=False, on_change=lambda: None)
    assert isinstance(result, Instance), result
    assert result.adapter is runtime
    return result


def _turn(**kw: Any) -> TurnInput:
    base = dict(room_id="r1", seat="llm", run_id="run1", run_key="r1:llm", prompt="Say hello",
                workspace_path="/tmp", access_mode="read-only", timeout_s=30, idle_timeout_s=30)
    base.update(kw)
    return TurnInput(**base)


def _run(inst: Instance, inp: TurnInput, events: List[Any]) -> threading.Thread:
    session = inst.open_session(SeatRef(inp.room_id, inp.seat))
    th = threading.Thread(target=session.start_turn, args=(inp, events.append), daemon=True)
    th.start()
    return th


def _terminal(events: List[Any]) -> TurnTerminal:
    terminals = [e for e in events if isinstance(e, TurnTerminal)]
    assert len(terminals) == 1, events
    assert events[-1] is terminals[0]
    return terminals[0]


def _chat_requests(state: _FakeState) -> List[Dict[str, Any]]:
    return [r for r in state.requests if r["method"] == "POST"]


# --------------------------------------------------------------------------- config and capabilities


def test_registered_without_default_instance_and_capabilities_are_honest():
    assert DRIVER in registry.DRIVERS and DRIVER in DRIVER_SPECS and DRIVER in INSTANCE_ONLY_DRIVERS
    assert registry.DRIVERS[DRIVER].multi_instance
    assert DRIVER not in registry.DEFAULT_INSTANCE_IDS
    caps = DRIVER_SPECS[DRIVER].capabilities({})
    assert caps.access_modes == frozenset({"read-only"}) and caps.read_only_enforced
    assert [o.id for o in caps.access_mode_options] == ["read-only"]
    assert caps.interrupt and caps.mid_turn_steering == "never" and not caps.steer_via_prompt
    assert not (caps.fork_session or caps.native_compact or caps.durable_goal or caps.runtime_requests
                or caps.warm_followup or caps.attachments or caps.mcp_profile or caps.room_steer)
    assert caps.room_fork == "none" and caps.native_goal == "none" and caps.structured_interview == "never"
    assert DRIVER_SPECS[DRIVER].credential_family({}) == "" and not DRIVER_SPECS[DRIVER].credential_env
    policy = OpenAIHttpRuntime.resolve_access_policy("full-access")
    assert policy["effective_access_mode"] == "read-only" and not policy["blocked"]
    assert policy["blocks_file_writes"] and policy["blocks_shell"] and policy["blocks_mcp_mutations"]
    assert policy["reason_key"] == "http_provider.read_only_only"
    assert OpenAIHttpRuntime.resolve_access_policy("read-only")["reason_key"] == ""


@pytest.mark.parametrize("base_url, extra, fragment", [
    ("", {}, "base_url is required"),
    ("ftp://127.0.0.1/v1", {}, "http or https"),
    ("127.0.0.1:8013/v1", {}, "http or https"),
    ("https://user:pw@example.test/v1", {}, "must not contain credentials"),
    ("https://example.test/v1?x=1", {}, "query or fragment"),
    ("https://example.test:99999/v1", {}, "invalid port"),
    ("http://10.0.0.5:8000/v1", {}, "only allowed for loopback hosts"),
    ("http://gpu.lan:8000/v1", {}, "only allowed for loopback hosts"),
    ("https://example.test/v1", {"api_key_ref": "sk-literal-not-a-ref"}, "secret reference"),
    ("https://example.test/v1", {"headers": {"X-Api-Key": "abc"}}, "looks like a credential"),
    ("https://example.test/v1", {"headers": {"Authorization": "Bearer abc"}}, "looks like a credential"),
    ("https://example.test/v1", {"headers": {"Content-Type": "text/plain"}}, "set by Concile"),
    ("https://example.test/v1", {"connect_timeout_s": 0}, "connect_timeout_s"),
    ("https://example.test/v1", {"unknown": 1}, "unknown config keys"),
])
def test_invalid_configs_are_refused_without_echoing_values(base_url, extra, fragment):
    with pytest.raises(ValueError) as err:
        _spec(base_url, **extra)
    assert fragment in str(err.value)
    assert "sk-literal-not-a-ref" not in str(err.value) and "pw@" not in str(err.value)


def test_valid_configs_are_normalized():
    spec = _spec("http://127.0.0.1:8013/v1/", api_key_ref="env:X", headers={"X-Org": "acme"}, default_model="m")
    assert dict(spec.config) == {"base_url": "http://127.0.0.1:8013/v1", "api_key_ref": "env:X", "default_model": "m",
                                 "headers": {"X-Org": "acme"}, "allow_insecure_http": False,
                                 "connect_timeout_s": 10.0}
    assert _spec("http://localhost:11434/v1").config["base_url"] == "http://localhost:11434/v1"
    assert _spec("http://[::1]:8080/v1").config["base_url"] == "http://[::1]:8080/v1"
    # Plain http to another host only with the explicit opt-in; https never needs it.
    assert _spec("http://10.0.0.5:8000/v1", allow_insecure_http=True).config["allow_insecure_http"] is True
    assert _spec("https://api.example.test/v1").config["base_url"] == "https://api.example.test/v1"
    assert is_loopback_host("127.0.0.2") and is_loopback_host("LOCALHOST") and not is_loopback_host("localhost.evil")
    with pytest.raises(ValueError, match="applies no per-instance env overlay"):
        validate_instance(instance_id="local", driver=DRIVER, config={"base_url": "http://127.0.0.1/v1"},
                          env=[{"name": "OPENAI_API_KEY", "ref": "env:X"}])


def test_sse_parser_and_retry_after():
    lines = iter([b": comment\n", b"event: message\n", b"data: {\"a\":\n", b"data: 1}\n", b"\n", b"data:[DONE]\r\n",
                  b"\r\n", b"data: tail"])
    assert list(iter_sse_data(lambda _limit: next(lines, b""))) == ['{"a":\n1}', "[DONE]", "tail"]
    assert parse_retry_after("30", now=1000.0) == 1030.0
    assert parse_retry_after("Wed, 21 Oct 2037 07:28:00 GMT", now=0.0) == pytest.approx(2139722880.0)
    assert parse_retry_after("soon") is None and parse_retry_after(None) is None


# --------------------------------------------------------------------------- catalog


def test_models_listing_is_cached_and_refreshable(fake, secret_env):
    inst = _bind(_spec(fake.base_url, api_key_ref=f"env:{_SECRET_ENV}"))
    models = registry.DRIVERS[DRIVER].list_models(inst)
    assert [m.id for m in models] == ["local-model", "second-model"]
    assert inst.adapter.list_models() == [{"id": "local-model", "label": "local-model"},
                                          {"id": "second-model", "label": "second-model"}]
    gets = [r for r in fake.requests if r["method"] == "GET"]
    assert len(gets) == 1 and gets[0]["path"] == "/v1/models"
    assert gets[0]["headers"]["authorization"] == f"Bearer {_SECRET}"
    fake.models = [{"id": "fresh-model"}]
    assert [m.id for m in registry.DRIVERS[DRIVER].list_models(inst, refresh=True)] == ["fresh-model"]
    assert len([r for r in fake.requests if r["method"] == "GET"]) == 2
    probe = registry.DRIVERS[DRIVER].probe(inst.spec)
    assert probe.status == "ready"


# --------------------------------------------------------------------------- streaming turns


def test_streaming_deltas_thinking_and_usage(fake):
    inst = _bind(_spec(fake.base_url, default_model="local-model", headers={"X-Org": "acme"}))
    events: List[Any] = []
    _run(inst, _turn(), events).join(10)
    end = _terminal(events)
    assert end.status == "completed" and end.failure is None and end.disposition == "reusable"
    assert isinstance(events[0], TurnStarted) and events[0].provider_turn_id == "r1:llm"
    answers = [e.text for e in events if isinstance(e, TextSnapshot) and not e.reasoning]
    thoughts = [e.text for e in events if isinstance(e, TextSnapshot) and e.reasoning]
    assert answers == ["Hello", "Hello world"] and thoughts == ["Think", "Thinking."]
    usage = [e.usage for e in events if isinstance(e, UsageReport)]
    assert len(usage) == 1
    assert (usage[0].input_tokens, usage[0].output_tokens, usage[0].total_tokens) == (11, 3, 14)
    assert usage[0].cache_read_tokens == 5 and usage[0].reasoning_tokens == 2
    details = dict(end.details)
    assert details["response"] == "Hello world" and details["thinking"] == "Thinking."
    assert details["model"] == "local-model" and details["thread_id"] == "" and details["finish_reason"] == "stop"
    assert details["usage"]["input_tokens"] == 11
    (req,) = _chat_requests(fake)
    assert req["path"] == "/v1/chat/completions"
    assert req["body"] == {"model": "local-model", "messages": [{"role": "user", "content": "Say hello"}],
                           "stream": True, "stream_options": {"include_usage": True}}
    assert req["headers"]["x-org"] == "acme" and req["headers"]["accept"] == "text/event-stream"
    assert "authorization" not in req["headers"]  # no api_key_ref configured


def test_model_falls_back_to_the_seat_model_then_the_first_listed(fake):
    inst = _bind(_spec(fake.base_url))
    events: List[Any] = []
    _run(inst, _turn(model="second-model"), events).join(10)
    assert _terminal(events).status == "completed"
    events = []
    _run(inst, _turn(), events).join(10)
    assert _terminal(events).status == "completed"
    assert [r["body"]["model"] for r in _chat_requests(fake)] == ["second-model", "local-model"]
    fake.models = []
    empty = _bind(_spec(fake.base_url))
    events = []
    _run(empty, _turn(), events).join(10)
    end = _terminal(events)
    assert end.status == "failed" and end.failure.code == "no_model" and not end.failure.retryable


def test_non_streamed_json_answer_is_accepted(fake):
    fake.mode = "json"
    inst = _bind(_spec(fake.base_url, default_model="m"))
    events: List[Any] = []
    _run(inst, _turn(), events).join(10)
    end = _terminal(events)
    assert end.status == "completed" and end.details["response"] == "whole answer" and end.details["thinking"] == "hmm"
    assert end.details["usage"] == {"input_tokens": 4, "output_tokens": 2, "total_tokens": 6}


def test_cancel_mid_stream_closes_the_connection_with_one_terminal(fake):
    fake.mode = "hang"
    inst = _bind(_spec(fake.base_url, default_model="m"))
    events: List[Any] = []
    session = inst.open_session(SeatRef("r1", "llm"))
    th = threading.Thread(target=session.start_turn, args=(_turn(), events.append), daemon=True)
    th.start()
    assert fake.first_chunk_sent.wait(5)
    deadline = time.monotonic() + 5
    while not any(isinstance(e, TextSnapshot) and not e.reasoning for e in events) and time.monotonic() < deadline:
        time.sleep(0.01)
    assert inst.adapter.cancel("r1:llm") is True  # Stop path of the orchestrator (`adapter.cancel(run_key)`)
    th.join(5)
    assert not th.is_alive()
    end = _terminal(events)
    assert end.status == "cancelled" and end.failure is None
    assert end.error.partial_text == "Hello" and end.error.partial_thinking == "Thinking."
    assert fake.client_closed.wait(5), "the server never saw the client close the connection"
    assert inst.adapter.cancel("r1:llm") is False  # nothing left to cancel
    with pytest.raises(SteerUnsupported):
        session.steer("r1:llm", "faster")
    assert session.respond("req", "allow") is False


def test_interrupt_before_the_request_is_local_and_terminal_once(fake):
    inst = _bind(_spec(fake.base_url, default_model="m"))
    events: List[Any] = []
    session = inst.open_session(SeatRef("r1", "llm"))
    session.start_turn(_turn(cancellation_requested=lambda: True), events.append)
    end = _terminal(events)
    assert end.status == "cancelled" and not _chat_requests(fake)


def test_idle_deadline_interrupts_with_a_timeout_failure(fake):
    fake.mode = "hang"
    inst = _bind(_spec(fake.base_url, default_model="m"))
    events: List[Any] = []
    # The fake keeps sending SSE comments (no tokens): the idle deadline counts data events only.
    _run(inst, _turn(timeout_s=1, idle_timeout_s=1), events).join(10)
    end = _terminal(events)
    assert end.status == "interrupted" and end.failure.cls == "timeout" and end.failure.retryable
    assert end.error.partial_text == "Hello"
    assert fake.client_closed.wait(5)


# --------------------------------------------------------------------------- failures


def test_429_is_a_usage_limit_with_reset_at(fake):
    fake.mode = "429"
    inst = _bind(_spec(fake.base_url, default_model="m"))
    events: List[Any] = []
    before = time.time()
    _run(inst, _turn(), events).join(10)
    end = _terminal(events)
    assert end.status == "failed" and end.disposition == "reusable"
    assert end.failure.cls == "usage_limit" and end.failure.retryable and end.failure.code == "http_429"
    assert before + 6 <= end.failure.reset_at <= time.time() + 8
    assert "slow down" in end.failure.message and "HTTP 429" in end.failure.message
    assert not end.error.outcome_unknown


@pytest.mark.parametrize("locale", ["en", "de", "zh-TW"])
def test_429_is_a_usage_limit_by_status_in_every_locale(locale):
    """Plan 5D: the class comes from the HTTP status, not from the (localized) message text."""
    from concile.providers.openai_http.runtime import HttpTurnError
    from concile.providers.openai_http.session import _failure

    exc = HttpTurnError(t("http_provider.rate_limited", locale, provider="Local", retry="", detail="x"),
                        code="http_429", retryable=True, reset_at=123.0, status=429)
    assert (_failure(exc).cls, _failure(exc).reset_at, _failure(exc).retryable) == ("usage_limit", 123.0, True)
    plain = HttpTurnError("Local: slow down", code="http_429", retryable=True, status=429)  # no limit wording
    assert _failure(plain).cls == "usage_limit"
    busy = HttpTurnError("Local: HTTP 503", code="http_503", retryable=True, reset_at=50.0, status=503)
    assert (_failure(busy).cls, _failure(busy).reset_at, _failure(busy).retryable) == ("provider_error", 50.0, True)
    auth = HttpTurnError("Local: HTTP 401", code="auth", retryable=False, status=401)
    assert (_failure(auth).cls, _failure(auth).retryable) == ("provider_error", False)


def test_401_is_an_auth_failure_without_the_secret(fake, secret_env):
    fake.mode = "401"
    inst = _bind(_spec(fake.base_url, default_model="m", api_key_ref=f"env:{_SECRET_ENV}"))
    events: List[Any] = []
    _run(inst, _turn(), events).join(10)
    end = _terminal(events)
    assert end.status == "failed" and end.failure.cls == "provider_error"
    assert end.failure.code == "auth" and not end.failure.retryable
    assert "invalid api key" in end.failure.message and _SECRET not in end.failure.message
    assert _chat_requests(fake)[0]["headers"]["authorization"] == f"Bearer {_SECRET}"


def test_500_is_retryable(fake):
    fake.mode = "500"
    inst = _bind(_spec(fake.base_url, default_model="m"))
    events: List[Any] = []
    _run(inst, _turn(), events).join(10)
    end = _terminal(events)
    assert end.status == "failed" and end.failure.cls == "provider_error"
    assert end.failure.code == "http_500" and end.failure.retryable and "backend exploded" in end.failure.message


def test_unreachable_endpoint_is_a_retryable_network_failure():
    with socket.socket() as sock:  # a port nobody listens on
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    inst = _bind(_spec(f"http://127.0.0.1:{port}/v1", default_model="m", connect_timeout_s=2))
    events: List[Any] = []
    _run(inst, _turn(), events).join(10)
    end = _terminal(events)
    assert end.status == "failed" and end.failure.code == "network" and end.failure.retryable
    assert registry.DRIVERS[DRIVER].probe(inst.spec).status == "unavailable"


# --------------------------------------------------------------------------- secrets


def test_secret_reference_is_resolved_at_bind_and_never_logged(fake, secret_env, caplog, monkeypatch):
    root = logging.getLogger(ROOT_LOGGER_NAME)
    root.addHandler(caplog.handler)
    caplog.set_level(logging.DEBUG, logger=ROOT_LOGGER_NAME)
    try:
        spec = _spec(fake.base_url, default_model="m", api_key_ref=f"env:{_SECRET_ENV}")
        assert _SECRET not in json.dumps(dict(spec.config)) and _SECRET not in repr(spec)
        inst = _bind(spec)
        assert _SECRET not in repr(inst) and _SECRET not in repr(inst.adapter)
        for mode in ("stream", "401", "500"):
            fake.mode = mode
            events: List[Any] = []
            _run(inst, _turn(), events).join(10)
            end = _terminal(events)
            assert _SECRET not in repr(events) and _SECRET not in str(end.error)
        fake.mode = "hang"
        events = []
        th = _run(inst, _turn(), events)
        assert fake.first_chunk_sent.wait(5)
        inst.adapter.cancel("r1:llm")
        th.join(5)
        assert all(r["headers"].get("authorization") == f"Bearer {_SECRET}" for r in fake.requests)
        logged = "\n".join(f"{r.getMessage()} {r.exc_text or ''}" for r in caplog.records)
        assert caplog.records, "the turns above log at debug level"
        assert _SECRET not in logged and "authorization" not in logged.lower()
    finally:
        root.removeHandler(caplog.handler)
    # An unresolvable reference makes the instance unavailable (the reason names the reference, not a value).
    monkeypatch.delenv(_SECRET_ENV)
    result, runtime = registry.bind_instance(spec, default_adapters={}, data_dir=Path("/nonexistent"),
                                             approval_bridge_enabled=False, on_change=lambda: None)
    assert isinstance(result, Unavailable) and runtime is None
    assert _SECRET_ENV in result.reason and "secret reference" in result.reason
    # Keychain references go through the injected runner, the value never appears in the instance.
    calls = []

    def runner(argv, timeout):
        calls.append(list(argv))
        import subprocess

        return subprocess.CompletedProcess(argv, 0, stdout=_SECRET + "\n", stderr="")

    kc_spec = _spec(fake.base_url, api_key_ref="keychain:concile-test:local")
    result, runtime = registry.bind_instance(kc_spec, default_adapters={}, data_dir=Path("/nonexistent"),
                                             approval_bridge_enabled=False, on_change=lambda: None,
                                             keychain_runner=runner)
    assert isinstance(result, Instance) and calls[0][-5:] == ["-s", "concile-test", "-a", "local", "-w"]
    fake.requests.clear()
    runtime.list_models(force_refresh=True)
    assert fake.requests[0]["headers"]["authorization"] == f"Bearer {_SECRET}"


# --------------------------------------------------------------------------- orchestrator end-to-end


class _Idle:
    """Every default provider: available, never called in these tests."""

    def is_available(self) -> bool:
        return True

    def list_models(self, force_refresh: bool = False) -> List[Dict[str, Any]]:
        return []

    def cancel(self, key: str) -> bool:
        return False


def _dispatch(srv, **arguments: Any) -> Dict[str, Any]:
    res = srv.handle_rpc({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                          "params": {"name": "concile_app_dispatch", "arguments": arguments}})
    return res["result"]


def _wait_done(log: EventLog, run_id: str) -> Dict[str, Any]:
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        run = log.get_run(run_id)
        if run and run["status"] != "running":
            return run
        time.sleep(0.02)
    raise AssertionError("run did not finish")


@pytest.fixture
def orch_rig(tmp_path, fake, secret_env):
    log = EventLog(tmp_path / "data" / "concile.db")
    orch = ConcileOrchestrator(event_log=log, agy=_Idle(), codex=_Idle(), claude=_Idle(), hermes=_Idle(),
                               opencode=_Idle(), pi=_Idle(), acp=_Idle(), hermes_acp=_Idle())
    srv = concile_server.ConcileServer(orch)
    workspace = tmp_path / "ws"
    workspace.mkdir()
    yield {"orch": orch, "srv": srv, "log": log, "workspace": workspace, "fake": fake}
    orch.close()
    log.close()


def test_seat_turn_through_the_orchestrator_with_an_instance_saved_by_dispatch(orch_rig):
    orch, srv, log, fake = orch_rig["orch"], orch_rig["srv"], orch_rig["log"], orch_rig["fake"]
    saved = _dispatch(srv, action="instance_action", subaction="save", instance_id="local-llm", driver=DRIVER,
                      label="Local LLM", config={"base_url": fake.base_url, "api_key_ref": f"env:{_SECRET_ENV}",
                                                 "default_model": "local-model"})
    assert not saved.get("isError"), saved
    listing = {i["instance_id"]: i for i in saved["structuredContent"]["instances"]}
    assert listing["local-llm"]["available"] and listing["local-llm"]["driver"] == DRIVER
    assert listing["local-llm"]["config"]["api_key_ref"] == f"env:{_SECRET_ENV}"
    assert _SECRET not in json.dumps(saved)
    literal = _dispatch(srv, action="instance_action", subaction="save", instance_id="leaky", driver=DRIVER,
                        config={"base_url": fake.base_url, "api_key_ref": "sk-literal-0123456789abcdef"})
    assert literal.get("isError") and "sk-literal-0123456789abcdef" not in json.dumps(literal)
    remote_http = _dispatch(srv, action="instance_action", subaction="save", instance_id="lan", driver=DRIVER,
                            config={"base_url": "http://10.1.2.3:8000/v1"})
    assert remote_http.get("isError")

    room = log.create_room(title="Local", workspace_path=str(orch_rig["workspace"]), seat_configs=[
        {"handle": "llm", "label": "LLM", "provider": DRIVER, "instance": "local-llm",
         "access_mode": "full-access", "enabled": True}])
    (seat,) = room["seat_configs"]
    assert seat["provider"] == DRIVER and seat["instance"] == "local-llm" and seat["enabled"]
    assert isinstance(orch.instances.seat_instance(seat), Instance)
    policy = orch.instances.seat_access_policy(seat, "full-access", locale="de")
    assert policy["effective_access_mode"] == "read-only" and not policy["blocked"]
    assert policy["reason"] == t("http_provider.read_only_only", "de")

    res = orch.send_message(SendRequest(room_id=room["room_id"], prompt="hello local model", wait_seconds=10))
    run = _wait_done(log, res["run_id"])
    assert run["status"] == "completed", run
    replies = [e for e in log.list_events(room["room_id"]) if e["kind"] == "proposal"]
    assert [e["author_seat"] for e in replies] == ["llm"] and replies[0]["content"] == "Hello world"
    first = _chat_requests(fake)[0]
    assert first["body"]["model"] == "local-model" and first["headers"]["authorization"] == f"Bearer {_SECRET}"
    assert "hello local model" in first["body"]["messages"][0]["content"]
    assert not log.list_seat_sessions(room["room_id"]).get("llm", {}).get("external_thread_id")

    # No server-side session: the next turn carries the room transcript (incl. the previous answer) again.
    res = orch.send_message(SendRequest(room_id=room["room_id"], prompt="and once more", wait_seconds=10))
    assert _wait_done(log, res["run_id"])["status"] == "completed"
    second = _chat_requests(fake)[1]["body"]["messages"]
    assert len(second) == 1 and second[0]["role"] == "user"
    assert "hello local model" in second[0]["content"] and "Hello world" in second[0]["content"]
    assert "and once more" in second[0]["content"]

    # A seat of this driver on an instance of another driver is refused (fail closed).
    other = dict(seat, instance="pi")
    assert isinstance(orch.instances.seat_instance(other), Unavailable)



# --------------------------------------------------------------------------- 3K: custom instance models in the catalog


def _instance_item(orch: ConcileOrchestrator, iid: str, until: Any, timeout: float = 10.0) -> Dict[str, Any]:
    deadline = time.monotonic() + timeout
    while True:
        item = next(i for i in orch.list_provider_instances() if i["instance_id"] == iid)
        if until(item) or time.monotonic() > deadline:
            return item
        time.sleep(0.02)


def _model_gets(fake: _FakeState) -> int:
    with fake.lock:
        return sum(1 for r in fake.requests if r["method"] == "GET" and r["path"] == "/v1/models")


def test_custom_instance_models_are_listed_in_the_catalog_cached_and_refreshable(orch_rig, monkeypatch, tmp_path):
    orch, fake = orch_rig["orch"], orch_rig["fake"]
    monkeypatch.setenv("HOME", str(tmp_path))  # workspace discovery reads ~/gh
    orch.save_provider_instance(instance_id="local-llm", driver=DRIVER, label="Local",
                                config={"base_url": fake.base_url, "api_key_ref": f"env:{_SECRET_ENV}"})
    cat = orch.get_catalog()  # cold load: the listing runs alongside, never waited for
    item = _instance_item(orch, "local-llm", lambda i: "models" in i)
    assert [(m["id"], m["displayName"]) for m in item["models"]] == [("local-model", "local-model"),
                                                                       ("second-model", "second-model")]
    # Either the listing landed before the payload was read (then the payload carries it under the current
    # revision) or after it (then the revision moved, so the UI refetches) — whichever came first under load.
    in_payload = next(i for i in cat["providerInstances"] if i["instance_id"] == "local-llm")
    assert in_payload.get("models") == item["models"] or orch.catalog_revision() != cat["catalogRevision"]
    listed = next(i for i in orch.get_catalog()["providerInstances"] if i["instance_id"] == "local-llm")
    assert listed["models"] == item["models"] and "models_reason_code" not in listed
    gets = _model_gets(fake)
    orch.get_catalog()
    assert _model_gets(fake) == gets, "a cached listing is not fetched again"
    fake.models = [{"id": "fresh-model"}]
    orch.get_catalog(force_refresh=True)  # refresh on demand
    item = _instance_item(orch, "local-llm", lambda i: [m["id"] for m in i.get("models", [])] == ["fresh-model"])
    assert [m["id"] for m in item["models"]] == ["fresh-model"]
    assert _SECRET not in json.dumps(orch.get_catalog())


def test_catalog_revision_never_covers_a_change_its_payload_missed(orch_rig, monkeypatch, tmp_path):
    """A model listing that lands WHILE the catalog payload is assembled must not be hidden behind the returned
    revision: either the payload carries the models, or the returned revision differs from the current one (the
    UI adopts `catalogRevision` and refetches only when a snapshot shows a different token). Regression: the
    revision used to be computed after the payload, so under load it already covered the landed listing while
    `providerInstances` lacked it, and the UI never refetched."""
    orch, fake = orch_rig["orch"], orch_rig["fake"]
    monkeypatch.setenv("HOME", str(tmp_path))
    orch.save_provider_instance(instance_id="local-llm", driver=DRIVER,
                                config={"base_url": fake.base_url, "api_key_ref": f"env:{_SECRET_ENV}"})
    release = threading.Event()
    real_store, real_snapshot = orch.instances._store_instance_models, orch.instances.instance_catalog_snapshot

    def store_when_released(inst: Any, fut: Any) -> None:
        assert release.wait(10.0)
        real_store(inst, fut)

    def instance_catalog_then_listing_lands() -> Any:
        snapshot = real_snapshot()  # read before the listing lands ...
        release.set()
        _instance_item(orch, "local-llm", lambda i: "models" in i)  # ... which lands mid-assembly
        return snapshot

    monkeypatch.setattr(orch.instances, "_store_instance_models", store_when_released)
    monkeypatch.setattr(orch.instances, "instance_catalog_snapshot", instance_catalog_then_listing_lands)
    cat = orch.get_catalog()
    listed = next(i for i in cat["providerInstances"] if i["instance_id"] == "local-llm")
    assert "models" not in listed, "precondition: the payload was read before the listing landed"
    assert orch.catalog_revision() != cat["catalogRevision"], "the returned revision hides the landed listing"


def test_failing_or_hanging_model_listing_is_a_reason_and_never_blocks_the_catalog(orch_rig, monkeypatch, tmp_path):
    orch, fake = orch_rig["orch"], orch_rig["fake"]
    monkeypatch.setenv("HOME", str(tmp_path))
    hang = socket.socket()
    hang.bind(("127.0.0.1", 0))
    hang.listen(4)  # accepts connections (backlog) but never answers
    try:
        orch.get_catalog()
        orch.save_provider_instance(instance_id="hang-llm", driver=DRIVER, config={
            "base_url": f"http://127.0.0.1:{hang.getsockname()[1]}/v1", "connect_timeout_s": 1})
        orch.save_provider_instance(instance_id="wrong-path", driver=DRIVER,
                                    config={"base_url": fake.base_url.replace("/v1", "/v2")})
        started = time.monotonic()
        cat = orch.get_catalog()
        assert time.monotonic() - started < 0.9, "the catalog never waits for a model listing"
        assert all("models" not in i for i in cat["providerInstances"] if i["instance_id"] in ("hang-llm", "wrong-path"))
        for iid in ("wrong-path", "hang-llm"):
            item = _instance_item(orch, iid, lambda i: "models_reason_code" in i)
            assert item["models_reason_code"] == "models_unavailable" and item["models"] == [], item
            assert item["available"] is True and "reason_code" not in item  # the instance itself stays usable
            assert item["models_reason"]
    finally:
        hang.close()
