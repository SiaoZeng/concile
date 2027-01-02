"""Context-window overrides belong to one native thread, including exec fallback."""

from unittest.mock import Mock

import pytest

from concile import codex_adapter
from concile.codex_adapter import CodexAdapter
from concile.providers.base import SeatRef, TurnCallbacks, TurnInput, run_turn
from concile.providers.codex.protocol import request_problems
from concile.providers.instances import validate_instance
from concile.providers.registry import build_instance, fork_session


def test_seat_applies_only_model_window_to_native_transport():
    config = {"context_profiles": {
        "*": {"active_tokens": 50000, "compact_percent": 85},
        "gpt-test": {"window_tokens": 872000},
    }}
    spec = validate_instance(instance_id="codex", driver="codex", config=config)
    adapter = Mock()
    adapter.run_turn.return_value = {"response": "done"}
    session = build_instance(spec, adapter=adapter).open_session(SeatRef("r", "seat"))
    for model in ("gpt-test", "gpt-other", None):
        turn = TurnInput("r", "seat", "run", "r:seat", "hello", ".", "full-access", model=model)
        run_turn(session, turn, TurnCallbacks())
    selected, other, default = adapter.run_turn.call_args_list
    assert selected.kwargs["model_context_window"] == 872000
    assert all("model_context_window" not in call.kwargs for call in (other, default))
    assert "active_tokens" not in selected.kwargs and "compact_percent" not in selected.kwargs


@pytest.fixture
def transport(monkeypatch):
    adapter = CodexAdapter(codex_bin="/bin/false")
    client = adapter._client
    monkeypatch.setattr(client, "connect", lambda: "fake")
    calls = []

    def request(method, params, timeout):
        calls.append((method, params))
        assert not request_problems(method, params)
        if method == "model/list":
            return {"data": [{"id": "gpt-test", "model": "gpt-test"}], "nextCursor": None}
        if method == "thread/fork":
            return {"thread": {"id": "child"}}
        if method in ("thread/start", "thread/resume", "thread/read"):
            tid = params.get("threadId") or f"thread_{len(calls)}"
            return {"thread": {"id": tid, "status": {"type": "idle"}, "turns": []}}
        if method == "thread/goal/get":
            return {"goal": None}
        assert method == "turn/start"
        turn = {"id": f"turn_{len(calls)}", "status": "completed"}
        client._handle_notification("turn/completed", {"threadId": params["threadId"], "turn": turn})
        return {"turn": turn}

    monkeypatch.setattr(client, "_request", request)
    return adapter, calls


def test_window_only_on_configured_thread_start_and_resume(transport):
    adapter, calls = transport
    kwargs = {"model_context_window": 872000, "access_mode": "full-access", "model": "gpt-test"}
    first = adapter.run_turn("first", **kwargs)
    adapter.run_turn("second seat", access_mode="full-access")
    kwargs["model_context_window"] = 622000
    adapter.run_turn("resume", thread_id=first["thread_id"], **kwargs)
    start, other, resume = [p for m, p in calls if m in ("thread/start", "thread/resume")]
    assert start["config"] == {"model_context_window": 872000}
    assert resume["config"] == {"model_context_window": 622000}
    assert "config" not in other
    assert all(p["sandbox"] == "danger-full-access" and p["approvalPolicy"] == "never"
               for p in (start, other, resume))
    assert all("config" not in p for m, p in calls if m == "turn/start")
    assert [m for m, _ in calls if m in ("model/list", "thread/start", "thread/resume")] == [
        "model/list", "thread/start", "thread/start", "model/list", "thread/resume",
    ]


@pytest.mark.parametrize("thread_id", [None, "existing"])
@pytest.mark.parametrize("failure", ["missing", "invalid", "loop", "disconnect"])
def test_unverified_model_cannot_silently_shrink_window_or_send(transport, monkeypatch, failure, thread_id):
    adapter, calls = transport
    client = adapter._client
    original = client._request
    model = "gpt-6.3-astra"
    # A previous UI listing does not prove the current app-server knows the model.
    monkeypatch.setattr(adapter, "list_models", lambda **kw: [{"id": model}])
    monkeypatch.setattr(codex_adapter, "_run_exec_process", lambda *a: pytest.fail("unexpected exec fallback"))
    probes = []

    def request(method, params, timeout):
        if method != "model/list":
            return original(method, params, timeout)
        probes.append(params)
        assert len(probes) <= 3
        if failure == "disconnect":
            raise RuntimeError("transport closed")
        if failure == "loop":
            return {"data": [], "nextCursor": "same"}
        if failure == "invalid":
            return {"data": {"id": model}}
        return {"data": [{"id": model + "-other"}], "nextCursor": None}

    monkeypatch.setattr(client, "_request", request)
    sent = []
    with pytest.raises(codex_adapter.CodexTurnError) as caught:
        adapter.run_turn("question", thread_id=thread_id, model=model, access_mode="full-access",
                         model_context_window=872000, on_mutating_send=sent.append)
    assert caught.value.stage == "model_catalog_unverified"
    assert not caught.value.outcome_unknown and caught.value.pause_autopilot
    assert not calls and not sent and probes


def test_window_probe_uses_active_server_and_all_pages(transport, monkeypatch):
    adapter, calls = transport
    client = adapter._client
    original = client._request
    pages = []

    def request(method, params, timeout):
        if method != "model/list":
            return original(method, params, timeout)
        assert params["includeHidden"] is True
        pages.append(params.get("cursor"))
        if "cursor" not in params:
            return {"data": [{"id": "another"}], "nextCursor": "next"}
        return {"data": [{"id": "gpt-test", "model": "gpt-test"}], "nextCursor": None}

    monkeypatch.setattr(client, "_request", request)
    monkeypatch.setattr(adapter, "_full_client", client)
    monkeypatch.setattr(adapter, "_client", Mock())
    adapter.run_turn("question", model="gpt-test", model_context_window=872000, access_mode="full-access",
                     mcp_profile="full")
    assert pages == [None, "next"]
    assert [m for m, _ in calls].count("turn/start") == 1


@pytest.mark.parametrize("thread_id", [None, "thread_123"])
@pytest.mark.parametrize("window", [None, 0, -1, True, 872000])
def test_exec_override_preserves_argv_and_access(monkeypatch, thread_id, window):
    adapter = CodexAdapter(codex_bin="/bin/false", prefer_app_server=False)
    argv = []

    def run(cmd, *args):
        argv.extend(cmd)
        return 0, "done", ""

    monkeypatch.setattr(codex_adapter, "_run_exec_process", run)
    kwargs = {"thread_id": thread_id, "model_context_window": window}
    with pytest.raises(PermissionError):
        adapter.run_turn("blocked", access_mode="read-only", **kwargs)
    assert argv == []
    adapter.run_turn("ok", access_mode="full-access", **kwargs)
    overrides = [v for i, v in enumerate(argv) if argv[i - 1] == "-c" and v.startswith("model_context_window=")]
    assert overrides == (["model_context_window=872000"] if window == 872000 else [])
    assert argv[-1] == "-"
    if thread_id:
        assert argv[2] == "resume" and argv[-2] == thread_id


def test_fork_uses_profile_at_thread_creation(transport):
    adapter, calls = transport
    spec = validate_instance(instance_id="codex", driver="codex", config={
        "context_profiles": {"gpt-test": {"window_tokens": 872000}},
    })
    inst = build_instance(spec, adapter=adapter)
    assert fork_session(inst, "parent", model="gpt-test") == "child"
    assert fork_session(inst, "other", model="gpt-other") == "child"
    assert calls == [
        ("thread/fork", {"threadId": "parent", "config": {"model_context_window": 872000}}),
        ("thread/fork", {"threadId": "other"}),
    ]
