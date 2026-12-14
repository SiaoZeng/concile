"""Replay fixtures through the REAL adapter classes (Codex, Pi, ACP, Claude, AGY, Hermes).

Each test loads an NDJSON transcript from `tests/replay/fixtures/<provider>/`, patches the adapter
module's `subprocess` reference with the transcript-driven fake (`tests/replay/fake_popen.py`), runs
the adapter's public API, and asserts both the adapter result and that the transcript was replayed
completely (every expected outbound frame seen, every inbound frame delivered). Interleavings are
sequenced with `threading.Event` gates; no test sleeps.
"""

from __future__ import annotations

import json
import queue
import sys
import threading
import types
from pathlib import Path
from typing import Any, Dict, List

import pytest

ROOT = Path(__file__).resolve().parents[1]
for _p in (ROOT, ROOT / "tests"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from concile import agy_adapter, claude_adapter, codex_adapter, hermes_adapter, pi_adapter
from concile.providers.acp import adapter as acp_adapter
from concile.providers.acp.adapter import AcpAdapter
from concile.agy_adapter import AgyAdapter
from concile.claude_adapter import ClaudeCodeAdapter
from concile.codex_adapter import CodexAdapter
from concile.hermes_adapter import HermesAdapter
from concile.pi_adapter import PiAdapter
from concile.redaction import TurnCancelledError, TurnExecutionError, normalize_workspace_path

from replay.fake_popen import ReplayProcessFactory
from replay.gates import DEFAULT_TIMEOUT, ReplayGates, join_thread
from replay.harness import CallbackRecorder, isolate_env, make_stub_bin
from replay.transcript import (
    TranscriptError,
    list_fixtures,
    load_fixture,
    match_frame,
    parse_transcript,
)


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    ws = tmp_path / "ws"
    ws.mkdir()
    return Path(normalize_workspace_path(str(ws)))


@pytest.fixture
def replay_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, workspace: Path):
    isolate_env(monkeypatch, tmp_path)
    factories: List[ReplayProcessFactory] = []

    def _make(module: Any, *scenarios: str, provider: str, gates: ReplayGates = None) -> ReplayProcessFactory:
        factory = ReplayProcessFactory(
            [load_fixture(provider, s) for s in scenarios],
            gates=gates,
            placeholders={"<workspace>": str(workspace)},
        )
        factory.install(monkeypatch, module)
        factories.append(factory)
        return factory

    yield _make
    for factory in factories:
        factory.close()


def _bin(tmp_path: Path, name: str) -> str:
    return make_stub_bin(tmp_path / "bin", name)


# --------------------------------------------------------------------------- format & harness


def test_every_fixture_parses_and_is_well_formed():
    fixtures = list_fixtures()
    assert fixtures, "no replay fixtures found"
    providers = set()
    for path in fixtures:
        tr = parse_transcript(path.read_text(encoding="utf-8"), source=str(path))
        assert tr.scenario == path.stem, f"{path}: scenario must equal file name"
        assert tr.provider == path.parent.name, f"{path}: provider must equal directory name"
        providers.add(tr.provider)
    assert {"codex", "pi", "opencode", "hermes_acp", "claude", "agy", "agy_acp", "hermes"} <= providers


_START = (
    '{"type": "transcript_start", "format": 1, "provider": "x", "protocol": "stream-json", '
    '"scenario": "s", "version": "v"}'
)


@pytest.mark.parametrize(
    "text, fragment",
    [
        ('{"type": "expect_outbound", "frame": {}}', "first record must be transcript_start"),
        (_START,
         "last record must be runtime_exit"),
        (_START.replace('"format": 1', '"format": 2'),
         "unsupported format"),
        (_START + '\n'
         '{"type": "emit_inbound", "frame": {"id": {"$ref": "nope"}}}\n{"type": "runtime_exit"}',
         "$ref 'nope' used before any $capture"),
        (_START + '\n'
         '{"type": "emit_inbound", "frame": {}, "extra": 1}\n{"type": "runtime_exit"}',
         "unknown keys for emit_inbound"),
        (_START[:-1] + ', "stdin_framing": "none"}\n'
         '{"type": "expect_outbound", "eof": true}\n{"type": "runtime_exit"}',
         "impossible with stdin_framing 'none'"),
        (_START + '\n'
         '{"type": "runtime_exit"}\n{"type": "runtime_exit"}',
         "no record may follow runtime_exit"),
        (_START + '\n'
         '{"type": "runtime_exit", "trigger": "signal", "signal": "SIGNOPE"}',
         "unknown signal name"),
        (_START + '\nnot json',
         "invalid JSON"),
    ],
)
def test_transcript_validator_reports_clear_errors(text: str, fragment: str):
    with pytest.raises(TranscriptError) as excinfo:
        parse_transcript(text, source="case.ndjson")
    assert fragment in str(excinfo.value)
    assert "case.ndjson" in str(excinfo.value)


def test_matcher_tokens_and_modes():
    caps: Dict[str, Any] = {}
    err, new = match_frame({"id": {"$capture": "rid"}, "method": "x", "params": {"cwd": "<workspace>/a"}},
                           {"id": 7, "method": "x", "params": {"cwd": "/w/a"}}, placeholders={"<workspace>": "/w"})
    assert err is None and new == {"rid": 7}
    caps.update(new)
    err, _ = match_frame({"id": {"$ref": "rid"}}, {"id": 8}, captures=caps)
    assert err and "captured rid=7" in err
    err, _ = match_frame({"a": 1}, {"a": 1, "b": 2})
    assert err and "unexpected keys ['b']" in err
    assert match_frame({"a": 1}, {"a": 1, "b": 2}, mode="subset")[0] is None
    assert match_frame({"t": {"$contains": "hello"}}, {"t": "say hello!"})[0] is None
    assert match_frame({"t": {"$regex": "^pi-\\d+$"}}, {"t": "pi-12"})[0] is None
    assert match_frame({"t": {"$type": "integer"}}, {"t": True})[0] is not None
    assert match_frame({"t": True}, {"t": 1})[0] is not None
    assert match_frame([1, {"$any": True}], [1, {"x": 1}])[0] is None


# --------------------------------------------------------------------------- Codex app-server


def test_codex_simple_turn_replay(tmp_path, replay_env, workspace):
    factory = replay_env(codex_adapter, "simple_turn", provider="codex")
    adapter = CodexAdapter(codex_bin=_bin(tmp_path, "codex"), approval_bridge_enabled=False)
    rec = CallbackRecorder()
    try:
        res = adapter.run_turn(
            "Say hello",
            room_id="room_replay", seat_handle="codex", run_id="run_replay",
            workspace_path=str(workspace), model="gpt-6.2-sol", effort="medium", access_mode="full-access",
            timeout=120, idle_timeout=120,
            on_delta=rec.on_delta, on_session_bound=rec.on_session_bound, on_turn_started=rec.on_turn_started,
            on_context_delivered=rec.on_context_delivered,
        )
    finally:
        adapter.close()
    factory.assert_complete()
    assert res["response"] == "Hello from Codex."
    assert res["thread_id"] == "thr_replay_01"
    assert res["turn_id"] == "turn_replay_01"
    assert res["transport"] == "codex_app_server_stdio"
    assert res["usage"]["total_tokens"] == 42
    assert rec.of("session_bound") == [("thr_replay_01", "codex_app_server_stdio")]
    assert ("thr_replay_01", "turn_replay_01") in rec.of("turn_started")
    assert rec.last("delta")[0] == "Hello from Codex."
    proc = factory.processes[0]
    assert proc.argv[1:] == ["app-server", "--stdio"]
    assert proc.child_seat_env and proc.start_new_session


# --------------------------------------------------------------------------- Pi RPC


def _run_in_thread(fn: Any) -> Dict[str, Any]:
    box: Dict[str, Any] = {}

    def _target() -> None:
        try:
            box["result"] = fn()
        except BaseException as exc:  # noqa: BLE001 - surfaced to the test thread
            box["error"] = exc

    th = threading.Thread(target=_target, daemon=True, name="replay-test-turn")
    box["thread"] = th
    th.start()
    return box


def test_pi_simple_turn_replay(tmp_path, replay_env, workspace):
    factory = replay_env(pi_adapter, "simple_turn", provider="pi")
    adapter = PiAdapter(pi_bin=_bin(tmp_path, "pi"))
    rec = CallbackRecorder()
    try:
        res = adapter.run_turn(
            "Say hello", run_key="room_replay:pi", workspace_path=str(workspace), access_mode="full-access",
            timeout=120, idle_timeout=120, on_delta=rec.on_delta, on_session_bound=rec.on_session_bound,
            on_context_delivered=rec.on_context_delivered,
        )
        factory.gates.wait_passed("settled")
    finally:
        adapter.close()
    factory.assert_complete()
    assert res["response"] == "Hello from Pi."
    assert res["session_id"] == "ses_pi_01"
    assert res["model"] == "anthropic/claude-sonnet-4-5"
    assert res["usage"]["totalTokens"] == 42 and res["cost"]["total"] == 0.0003
    assert res["prompt_delivered"] is True
    assert rec.of("session_bound") == [("ses_pi_01", "pi_rpc_stdio")]
    assert rec.names().count("context_delivered") == 1
    assert factory.processes[0].argv[1:] == ["--mode", "rpc"]
    assert factory.processes[0].cwd == str(workspace)


def test_pi_steer_during_streaming_replay(tmp_path, replay_env, workspace):
    factory = replay_env(pi_adapter, "steer_during_streaming", provider="pi")
    adapter = PiAdapter(pi_bin=_bin(tmp_path, "pi"))
    rec = CallbackRecorder()
    try:
        box = _run_in_thread(lambda: adapter.run_turn(
            "Refactor the parser", run_key="room_replay:pi", workspace_path=str(workspace),
            access_mode="full-access", timeout=120, idle_timeout=120, on_delta=rec.on_delta,
        ))
        rec.wait_for("delta", lambda full, _chunk: full == "Working")
        steer = adapter.steer_turn("Focus on tests", run_key="room_replay:pi")
        join_thread(box["thread"], "pi steer turn")
    finally:
        adapter.close()
    factory.assert_complete()
    assert "error" not in box, box.get("error")
    assert steer["ok"] is True and steer["session_id"] == "ses_pi_steer"
    assert box["result"]["response"] == "Working on tests."


def test_pi_agent_end_then_auto_retry_waits_for_settlement(tmp_path, replay_env, workspace):
    """P1-7 fixed (task 1E): `agent_end` does not end the turn; `agent_settled` + idle `get_state` does.

    The gate holds `auto_retry_start` right after the failed attempt's `agent_end`. Nothing can end
    the turn while it is held (no timer heuristic), so after the release the retried answer is
    delivered and the turn completes without the superseded 529 error.
    """
    gates = ReplayGates(["auto_retry_start"])
    factory = replay_env(pi_adapter, "agent_end_then_auto_retry", provider="pi", gates=gates)
    adapter = PiAdapter(pi_bin=_bin(tmp_path, "pi"))
    rec = CallbackRecorder()
    try:
        box = _run_in_thread(lambda: adapter.run_turn(
            "Summarize the repo", run_key="room_replay:pi", workspace_path=str(workspace),
            access_mode="full-access", timeout=120, idle_timeout=120, on_delta=rec.on_delta,
        ))
        gates.wait_reached("auto_retry_start")
        # The failed attempt's agent_end was delivered, yet the turn is still open.
        assert box["thread"].is_alive() and "result" not in box and "error" not in box, box
        gates.release("auto_retry_start")
        join_thread(box["thread"], "pi turn settled after the auto-retry")
        gates.wait_passed("settle_probe")
    finally:
        adapter.close()
    factory.assert_complete()
    assert "error" not in box, box.get("error")
    res = box["result"]
    assert res["response"] == "Recovered answer after retry."
    assert res["stop_reason"] == "stop"
    assert res["usage"]["totalTokens"] == 37
    assert rec.last("delta")[0] == "Recovered answer after retry."
    assert "529 overloaded_error" not in json.dumps(res, default=str)


# --------------------------------------------------------------------------- ACP (opencode, hermes_acp)


def test_acp_opencode_simple_turn_replay(tmp_path, replay_env, workspace, monkeypatch):
    monkeypatch.setenv("CONCILE_OPENCODE_BIN", _bin(tmp_path, "opencode"))
    factory = replay_env(acp_adapter, "simple_turn", provider="opencode")
    rec = CallbackRecorder()
    adapter = AcpAdapter("opencode")
    try:
        res = adapter.run_turn(
            "Say hello", run_key="room_replay:opencode", workspace_path=str(workspace), access_mode="full-access",
            timeout=120, idle_timeout=120, on_delta=rec.on_delta, on_thinking=rec.on_thinking,
            on_session_bound=rec.on_session_bound, on_commands_updated=rec.on_commands_updated,
        )
    finally:
        adapter.close()
    factory.assert_complete()
    assert res["response"] == "Hello from OpenCode."
    assert res["thinking"] == "Greeting the user."
    assert res["session_id"] == "ses_oc_01" and res["stop_reason"] == "end_turn"
    assert res["model"] == "anthropic/claude-sonnet-4-5"
    assert [c["name"] for c in res["available_commands"]] == ["init"]
    assert rec.of("session_bound") == [("ses_oc_01", "acp_stdio:opencode")]
    assert rec.last("delta")[0] == "Hello from OpenCode."
    assert factory.processes[0].argv[1:] == ["acp"]


def test_acp_opencode_elicitation_choice_accept_replay(tmp_path, replay_env, workspace, monkeypatch):
    """ACP `elicitation/create` (form, enum field) reaches the interaction bridge as `user_input`.

    The bridge answer `submit` + answers becomes the ACP result `{action: accept, content}` (the
    exact reply frame is asserted by the transcript via factory.assert_complete()).
    """
    monkeypatch.setenv("CONCILE_OPENCODE_BIN", _bin(tmp_path, "opencode"))
    factory = replay_env(acp_adapter, "elicitation_create", provider="opencode")
    interactions: List[Dict[str, Any]] = []

    def _on_interaction(req: Dict[str, Any]) -> Dict[str, Any]:
        interactions.append(req)
        return {"decision": "submit", "answers": {"database": "postgres"}}

    adapter = AcpAdapter("opencode")
    try:
        res = adapter.run_turn(
            "Set up the database layer", run_key="room_replay:opencode", workspace_path=str(workspace),
            access_mode="full-access", timeout=120, idle_timeout=120, on_permission_request=_on_interaction,
        )
    finally:
        adapter.close()
    factory.assert_complete()
    assert len(interactions) == 1
    req = interactions[0]
    assert req["kind"] == "user_input" and req["method"] == "elicitation/create"
    assert req["provider_request_id"] == "0" and req["session_id"] == "ses_oc_02"
    assert req["allowed_decisions"] == ["submit", "decline", "cancel"]
    assert req["params"]["requestedSchema"]["properties"]["database"]["enum"] == ["postgres", "sqlite"]
    assert res["response"] == "I need to know which database to use. Configuring postgres."
    assert res["permission_events"] == []
    assert res["elicitation_events"] == [{"request_id": "0", "mode": "form", "action": "accept", "reason": "submit"}]


def test_acp_hermes_update_after_settlement_opens_continuation(tmp_path, replay_env, workspace, monkeypatch):
    """P1-8: output after the prompt settled opens a continuation turn for flagged agents (hermes_acp).

    The settled turn's result is unchanged; the late chunk (plus the background tool's completion)
    is delivered once through `on_continuation` when the reply's closing `usage_update` arrives.
    A bookkeeping-only `usage_update` right after settlement opens nothing.
    """
    monkeypatch.setenv("CONCILE_HERMES_BIN", _bin(tmp_path, "hermes"))
    gates = ReplayGates(["late_update"])
    factory = replay_env(acp_adapter, "update_after_settlement", provider="hermes_acp", gates=gates)
    rec = CallbackRecorder()
    continuations: List[Dict[str, Any]] = []
    adapter = AcpAdapter("hermes_acp", on_commands_updated=rec.on_commands_updated,
                         on_continuation=continuations.append)
    try:
        res = adapter.run_turn(
            "Index the docs in the background", run_key="room_replay:hermes", workspace_path=str(workspace),
            access_mode="full-access", timeout=120, idle_timeout=120, on_delta=rec.on_delta,
            on_status=rec.on_status,
        )
        # run_turn returned => the turn is settled; only now deliver the background-job update.
        gates.release("late_update")
        gates.wait_passed("barrier_reply")  # the reader handled the continuation before this request
        delivered_before_close = list(continuations)
    finally:
        adapter.close()
    factory.assert_complete()
    assert res["response"] == "Started the indexing job in the background; I will report when it finishes."
    assert res["stop_reason"] == "end_turn"
    assert [tc["tool_call_id"] for tc in res["tool_calls"]] == ["call_bg_1"]
    assert "Background job finished" not in " ".join(str(args[0]) for args in rec.of("delta"))
    assert continuations == delivered_before_close  # closing the adapter delivers nothing twice
    assert len(continuations) == 1
    cont = continuations[0]
    assert cont["run_key"] == "room_replay:hermes" and cont["session_id"] == "ses_hm_01"
    assert cont["provider"] == "hermes_acp" and cont["transport"] == "acp_stdio:hermes_acp"
    assert cont["response"] == "Background job finished: 3 files indexed."
    assert cont["end_reason"] == "usage_update"
    assert cont["tool_calls"] == [{"tool_call_id": "call_bg_1", "title": "", "kind": "", "status": "completed"}]
    assert cont["usage"]["used"] == 1234


# --------------------------------------------------------------------------- one-shot stream-json


def test_claude_simple_turn_replay(tmp_path, replay_env, workspace):
    factory = replay_env(claude_adapter, "simple_turn", provider="claude")
    adapter = ClaudeCodeAdapter(claude_bin=_bin(tmp_path, "claude"))
    rec = CallbackRecorder()
    res = adapter.run_turn(
        "Say hello", run_key="room_replay:claude", workspace_path=str(workspace), access_mode="full-access",
        timeout=120, idle_timeout=120, on_delta=rec.on_delta, on_session_bound=rec.on_session_bound,
        on_context_delivered=rec.on_context_delivered,
    )
    factory.assert_complete()
    assert res["response"] == "Hello from Claude."
    assert res["session_id"] == "cl_ses_01" and res["model"] == "claude-opus-4-6"
    assert res["cost_usd"] == 0.0123
    assert rec.of("session_bound") == [("cl_ses_01", "claude_stream_json")]
    assert rec.names().count("context_delivered") == 1
    proc = factory.processes[0]
    assert proc.returncode == 0
    assert proc.argv[1:] == proc.transcript.header["argv"][1:]
    assert proc.cwd == str(workspace)


def test_claude_cancel_during_streaming_replay(tmp_path, replay_env, workspace):
    factory = replay_env(claude_adapter, "cancel_during_streaming", provider="claude")
    adapter = ClaudeCodeAdapter(claude_bin=_bin(tmp_path, "claude"))
    rec = CallbackRecorder()
    box = _run_in_thread(lambda: adapter.run_turn(
        "Write a long essay", run_key="room_replay:claude", workspace_path=str(workspace),
        access_mode="full-access", timeout=120, idle_timeout=120, on_delta=rec.on_delta,
    ))
    rec.wait_for("delta", lambda full, _chunk: full == "Partial essay")
    assert adapter.cancel("room_replay:claude") is True
    join_thread(box["thread"], "claude cancelled turn")
    factory.assert_complete()
    err = box.get("error")
    assert isinstance(err, TurnCancelledError), box
    assert err.partial_text == "Partial essay"
    assert factory.processes[0].returncode == -15


def test_agy_simple_turn_replay(tmp_path, replay_env, workspace):
    factory = replay_env(agy_adapter, "simple_turn", provider="agy")
    adapter = AgyAdapter(agy_bin=_bin(tmp_path, "agy"), brain_root=tmp_path / "agy_brain")
    rec = CallbackRecorder()
    res = adapter.run_turn(
        "Say hello", run_key="room_replay:agy", workspace_path=str(workspace), access_mode="full-access",
        timeout=120, idle_timeout=120, on_delta=rec.on_delta, on_session_bound=rec.on_session_bound,
        on_context_delivered=rec.on_context_delivered,
    )
    factory.assert_complete()
    assert res["response"] == "Hello from Antigravity."
    assert res["thread_id"] == "conv_agy_01" and res["model"] == "gemini-4-neon-high"
    assert rec.of("session_bound") == [("conv_agy_01", "agy_stream_json")]
    assert rec.names().count("context_delivered") == 1
    proc = factory.processes[0]
    # P2-10: the prompt travels as a stdin frame (the fixture's `expect_outbound`), never on argv.
    assert not any("Say hello" in arg for arg in proc.argv)
    assert proc.argv[1:3] == ["--input-format", "stream-json"] and proc.argv[-1] == "--disable-slash-commands"
    # Model resolution shells out to `agy models` via subprocess.run (unscripted -> fallback catalog).
    assert any(call[1:] == ["models"] for call in factory.run_calls)


def _agy_warm_stop_transcript() -> str:
    """AGY 1.5.25 answers the Stop's SIGTERM with an ERROR "interrupted" result (see recorded/agy)."""
    cid = "conv_agy_warm_stop"
    lines = [
        {"type": "transcript_start", "format": 1, "provider": "agy", "protocol": "stream-json",
         "scenario": "warm_stop", "version": "hand-authored", "stdin_framing": "lines"},
        {"type": "expect_outbound", "frame": {"event": "user", "message": {"role": "user", "content": "Count"}}},
        {"type": "emit_inbound", "frame": {"event": "init", "conversation_id": cid}},
        {"type": "emit_inbound", "frame": {"event": "step_update", "step_update": {
            "conversation_id": cid, "step_index": 1, "step_type": "agent_response", "text_delta": "1\n2\n"}}},
        {"type": "expect_signal", "signal": "SIGTERM"},
        {"type": "emit_inbound", "stream": "stderr", "raw": "error: interrupted"},
        {"type": "emit_inbound", "frame": {"event": "result", "result": {
            "conversation_id": cid, "status": "ERROR", "response": "1\n2\n", "error": "interrupted"}}},
        {"type": "runtime_exit", "trigger": "stdin_eof", "code": 1},
    ]
    return "\n".join(json.dumps(x) for x in lines) + "\n"


def test_agy_warm_stop_answered_by_an_interrupted_result_is_a_cancellation(tmp_path, monkeypatch, workspace):
    # Pinned interleaving: the warm loop passed its Stop check and waits for the next line when Stop lands;
    # the CLI's reply to the SIGTERM is an ERROR result. Stop requested before the turn's end was
    # classified must win over that result (it was reported as "agy exited/interrupted" failure).
    isolate_env(monkeypatch, tmp_path)
    factory = ReplayProcessFactory([parse_transcript(_agy_warm_stop_transcript(), source="agy_warm_stop")],
                                   placeholders={"<workspace>": str(workspace)})
    factory.install(monkeypatch, agy_adapter)
    adapter = AgyAdapter(agy_bin=_bin(tmp_path, "agy"), brain_root=tmp_path / "agy_brain")
    run_key = "room_replay:antigravity"
    armed = threading.Event()
    stop: Dict[str, bool] = {}

    class _StopWhileWaiting(queue.Queue):  # the warm slot's stdout line queue
        def get(self, block: bool = True, timeout: Any = None) -> Any:
            if armed.is_set() and "action" not in stop:
                stop["action"] = adapter.cancel(run_key)
                with self.not_empty:  # the CLI's answer to the SIGTERM is the next line (guard only)
                    assert self.not_empty.wait_for(self._qsize, timeout=DEFAULT_TIMEOUT)
            return super().get(block, timeout)

    pinned_queue = types.ModuleType("queue")
    pinned_queue.__dict__.update({k: v for k, v in vars(queue).items() if not k.startswith("__")})
    pinned_queue.Queue = _StopWhileWaiting  # type: ignore[attr-defined]
    monkeypatch.setattr(agy_adapter, "queue", pinned_queue)
    try:
        with pytest.raises(TurnCancelledError) as caught:
            adapter.run_warm_turn("Count", session_key="room_replay:antigravity", run_key=run_key,
                                  workspace_path=str(workspace), access_mode="full-access", timeout=60,
                                  idle_timeout=60, on_delta=lambda full, _chunk: armed.set() if full else None)
    finally:
        adapter.close()
    assert stop == {"action": True}
    assert caught.value.partial_text.startswith("1\n2") and caught.value.thread_id == "conv_agy_warm_stop"
    factory.assert_complete()


def _agy_native_acp(tmp_path: Path) -> AgyAdapter:
    """AGY seat as the sota-1.2 orchestrator runs it: native `agy acp` with the lean GEMINI_HOME."""
    return AgyAdapter(agy_bin=_bin(tmp_path, "agy"), brain_root=tmp_path / "agy_brain", prefer_acp=True,
                      data_dir=tmp_path / "data")


def _assert_lean_launch(tmp_path: Path, factory: ReplayProcessFactory, workspace: Path) -> None:
    proc = factory.processes[0]
    lean = tmp_path / "data" / "agy-lean-gemini"
    header_argv = [a.replace("<data>", str(tmp_path / "data")) for a in proc.transcript.header["argv"]]
    assert proc.argv[1:] == header_argv[1:]
    assert proc.env_markers == {"GEMINI_HOME": str(lean), "AGY_CLI_DISABLE_AUTO_UPDATE": "true"}
    assert (lean / "config" / "mcp_config.json").read_text(encoding="utf-8").strip() == '{"mcpServers":{}}'
    assert proc.child_seat_env and proc.cwd == str(workspace)


def test_agy_native_acp_simple_turn_replay(tmp_path, replay_env, workspace):
    # The AcpClient spawns from `concile.providers.acp.adapter`; patching `agy_adapter.subprocess` would miss it.
    factory = replay_env(acp_adapter, "simple_turn", provider="agy_acp")
    adapter = _agy_native_acp(tmp_path)
    rec = CallbackRecorder()
    assert adapter.supports_acp_transport and adapter.supports_mid_turn_steering
    try:
        res = adapter.run_acp_turn(
            "Say hello", run_key="room_replay:agy", workspace_path=str(workspace), access_mode="full-access",
            timeout=120, idle_timeout=120, on_delta=rec.on_delta, on_session_bound=rec.on_session_bound,
        )
    finally:
        adapter.close()
    factory.assert_complete()
    assert res["transport"] == "agy_acp_stdio" and res["thread_id"] == "agy_ses_01"
    assert res["response"] == "Hello from Antigravity." and res["model"] == "gemini-4-neon"
    assert rec.of("session_bound") == [("agy_ses_01", "agy_acp_stdio")]
    _assert_lean_launch(tmp_path, factory, workspace)


def test_agy_native_acp_steers_with_prompt_replay(tmp_path, replay_env, workspace):
    """Antigravity ACP >= 1.5.0 steers with a second `session/prompt` (no `session/cancel`, no `_meta`)."""
    factory = replay_env(acp_adapter, "steer_with_prompt", provider="agy_acp")
    adapter = _agy_native_acp(tmp_path)
    rec = CallbackRecorder()
    try:
        box = _run_in_thread(lambda: adapter.run_acp_turn(
            "Refactor the parser", run_key="room_replay:agy", workspace_path=str(workspace),
            access_mode="full-access", timeout=120, idle_timeout=120, on_delta=rec.on_delta,
        ))
        rec.wait_for("delta", lambda full, _chunk: full == "Working")
        steer = adapter.steer_turn("Focus on tests", run_key="room_replay:agy")
        join_thread(box["thread"], "agy native ACP steered turn")
    finally:
        adapter.close()
    factory.assert_complete()
    assert "error" not in box, box.get("error")
    assert steer == {"ok": True, "session_id": "agy_ses_01", "steered": True, "steering_evidence": "queued"}
    assert box["result"]["response"] == "Working on tests."
    _assert_lean_launch(tmp_path, factory, workspace)


def test_hermes_simple_turn_replay(tmp_path, replay_env, workspace):
    factory = replay_env(hermes_adapter, "simple_turn", provider="hermes")
    adapter = HermesAdapter(hermes_bin=_bin(tmp_path, "hermes"))
    rec = CallbackRecorder()
    res = adapter.run_turn(
        "Say hello", run_key="room_replay:hermes", workspace_path=str(workspace), access_mode="full-access",
        timeout=120, idle_timeout=120, on_delta=rec.on_delta, on_thinking=rec.on_thinking,
        on_session_bound=rec.on_session_bound, on_context_delivered=rec.on_context_delivered,
    )
    factory.assert_complete()
    assert res["response"] == "Hello from Hermes."
    assert res["thinking"] == "Composing a greeting."
    assert res["session_id"] == "hm_ses_01" and res["model"] == "hermes-4-405b"
    assert rec.of("session_bound") == [("hm_ses_01", "hermes_stream_json")]
    argv = factory.processes[0].argv
    assert argv[1:4] == ["chat", "--query-file", "-"] and argv[-1] == "--yolo"
    assert argv[argv.index("--in") + 1] == str(workspace)


# --------------------------------------------------------------------------- harness failure modes


def test_outbound_mismatch_is_reported_with_context(tmp_path, replay_env, workspace):
    factory = replay_env(claude_adapter, "simple_turn", provider="claude")
    adapter = ClaudeCodeAdapter(claude_bin=_bin(tmp_path, "claude"))
    with pytest.raises(TurnExecutionError):
        adapter.run_turn("Something else", workspace_path=str(workspace), access_mode="full-access",
                         timeout=120, idle_timeout=120)
    with pytest.raises(AssertionError) as excinfo:
        factory.assert_complete()
    msg = str(excinfo.value)
    assert "simple_turn.ndjson entry #1 (expect_outbound label='prompt')" in msg
    assert "outbound mismatch" in msg and "Something else" in msg


def _load_recorder_module() -> Any:
    import importlib.util

    spec = importlib.util.spec_from_file_location("concile_record_replay", ROOT / "scripts" / "record_replay.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_recorder_scrubber_redacts_secrets_and_local_paths(tmp_path):
    rr = _load_recorder_module()
    home = tmp_path / "home"
    ws = home / "work" / "ws"
    ws.mkdir(parents=True)
    binary = make_stub_bin(home / ".local" / "bin", "pi")
    scrub = rr.Scrubber(workspace=str(ws), home=str(home), binaries=[binary])
    # Fake credential built at runtime so repository secret scanners never see a literal assignment.
    fake_cred = "_".join(("GITHUB", "TOKEN")) + "=" + "abcdefghijklmnop1234"
    out = scrub.value({"cwd": str(ws), "file": f"{ws}/a.py", "cfg": f"{home}/.pi/x.json", "bin": binary,
                       "note": f"export {fake_cred}", str(ws): ["nested", f"{home}"]})
    text = json.dumps(out)
    assert str(home) not in text and "abcdefghijklmnop1234" not in text
    assert out["cwd"] == "<workspace>" and out["file"] == "<workspace>/a.py"
    assert out["cfg"] == "<home>/.pi/x.json" and out["bin"] == "<bin>/pi"
    assert "GITHUB_TOKEN=<REDACTED>" in out["note"]
    assert out["<workspace>"] == ["nested", "<home>"]



def test_recorder_scrubber_removes_host_tmp_slug_and_extra_terms(tmp_path):
    rr = _load_recorder_module()
    home = tmp_path / "home" / "someuser"
    home.mkdir(parents=True)
    scrub = rr.Scrubber(workspace=None, home=str(home), host_names=["build-host-42.example.ts.net", "build-host-42"],
                        tmp_dirs=[str(tmp_path / "scratch")], extra_terms=["internal-gw-07"])
    slug = str(home).replace("/", "-")
    text = (f"host build-host-42 / build-host-42.example.ts.net, scratch {tmp_path / 'scratch'}/x, "
            f"project dir {slug}-proj, provider internal-gw-07-qwen, word buildings")
    out = scrub.text(text)
    for leaked in ("build-host-42", "example.ts.net", "scratch/x", slug, "internal-gw-07", "someuser"):
        assert leaked not in out, (leaked, out)
    assert "<host>" in out and "<tmp>/x" in out and "<home-slug>-proj" in out and "<redacted>-qwen" in out
    assert "word buildings" in out

def _scrub_probe_transcript(home: Path, fake_cred: str) -> str:
    lines = [
        {"type": "transcript_start", "format": 1, "provider": "hermes", "protocol": "stream-json",
         "scenario": "scrub_probe", "version": "test", "stdin_framing": "eof"},
        {"type": "expect_outbound", "raw": "Say hello"},
        {"type": "expect_outbound", "eof": True},
        {"type": "emit_inbound", "raw": "Session: hm_rec_01"},
        {"type": "emit_inbound", "frame": {"type": "text", "session_id": "hm_rec_01",
                                           "text": f"Read <workspace>/notes.md and {home}/.hermes/config.yaml"}},
        {"type": "emit_inbound", "stream": "stderr", "raw": f"debug: {fake_cred}"},
        {"type": "emit_inbound", "frame": {"type": "result", "session_id": "hm_rec_01", "text": "Done."}},
        {"type": "runtime_exit", "code": 0},
    ]
    return "\n".join(json.dumps(x) for x in lines) + "\n"


def test_recorder_round_trip_one_shot_is_scrubbed_and_replayable(tmp_path, monkeypatch, workspace):
    rr = _load_recorder_module()
    isolate_env(monkeypatch, tmp_path)
    home = tmp_path / "fakehome"
    home.mkdir()
    fake_cred = "_".join(("OPENAI", "API", "KEY")) + "=" + "sk-" + "a1b2c3d4e5f6g7h8i9j0"
    source = parse_transcript(_scrub_probe_transcript(home, fake_cred), source="scrub_probe")
    fake = ReplayProcessFactory([source], placeholders={"<workspace>": str(workspace)})
    hermes_bin = _bin(tmp_path, "hermes")
    recorder = rr.Recorder(provider="hermes", scenario="scrub_probe", workspace=str(workspace), home=str(home),
                           binaries=[hermes_bin], cli_version="hermes 0.0-test", popen_impl=fake.popen_class)
    monkeypatch.setattr(hermes_adapter, "subprocess", rr.RecordingSubprocessModule(recorder))
    try:
        res = HermesAdapter(hermes_bin=hermes_bin).run_turn(
            "Say hello", workspace_path=str(workspace), access_mode="full-access", timeout=60, idle_timeout=60)
        recorder.wait_all()
        fake.assert_complete()
    finally:
        fake.close()
    out = recorder.write(tmp_path / "rec" / "scrub_probe.ndjson")[0]
    text = out.read_text(encoding="utf-8")
    assert str(workspace) not in text and str(home) not in text and "a1b2c3d4e5f6g7h8i9j0" not in text
    assert "<workspace>/notes.md" in text and "<home>/.hermes/config.yaml" in text and "<REDACTED>" in text
    recorded = parse_transcript(text, source=str(out))
    assert recorded.stdin_framing == "eof" and recorded.header["argv"][0] == "<bin>/hermes"
    assert [e["type"] for e in recorded.entries] == [
        "expect_outbound", "expect_outbound", "emit_inbound", "emit_inbound", "emit_inbound", "emit_inbound",
        "runtime_exit",
    ]
    assert recorded.entries[0] == {"type": "expect_outbound", "raw": "Say hello"}
    assert recorded.entries[-1] == {"type": "runtime_exit", "trigger": "self", "code": 0}

    # The recorded transcript replays through the real adapter again.
    replay = ReplayProcessFactory([recorded], placeholders={"<workspace>": str(workspace)})
    replay.install(monkeypatch, hermes_adapter)
    try:
        res2 = HermesAdapter(hermes_bin=hermes_bin).run_turn(
            "Say hello", workspace_path=str(workspace), access_mode="full-access", timeout=60, idle_timeout=60)
        replay.assert_complete()
    finally:
        replay.close()
    assert res2["response"] == res["response"] == "Done."


def test_recorder_round_trip_jsonrpc_rewrites_ids(tmp_path, monkeypatch, workspace):
    rr = _load_recorder_module()
    isolate_env(monkeypatch, tmp_path)
    fake = ReplayProcessFactory([load_fixture("pi", "simple_turn")], placeholders={"<workspace>": str(workspace)})
    pi_bin = _bin(tmp_path, "pi")
    recorder = rr.Recorder(provider="pi", scenario="simple_turn", workspace=str(workspace), home=str(tmp_path / "h"),
                           binaries=[pi_bin], popen_impl=fake.popen_class)
    monkeypatch.setattr(pi_adapter, "subprocess", rr.RecordingSubprocessModule(recorder))
    adapter = PiAdapter(pi_bin=pi_bin)
    try:
        adapter.run_turn("Say hello", run_key="r:pi", workspace_path=str(workspace), access_mode="full-access",
                         timeout=60, idle_timeout=60)
        fake.gates.wait_passed("settled")
    finally:
        adapter.close()
    recorder.wait_all()
    fake.assert_complete()
    fake.close()
    out = recorder.write(tmp_path / "rec" / "pi.ndjson")[0]
    recorded = parse_transcript(out.read_text(encoding="utf-8"), source=str(out))
    assert recorded.stdin_framing == "lines" and recorded.protocol == "pi-rpc"
    outbound = [e for e in recorded.entries if e["type"] == "expect_outbound"]
    assert outbound[0]["frame"] == {"id": {"$capture": "req_1"}, "type": "get_state"}
    assert outbound[1]["frame"] == {"id": {"$capture": "req_2"}, "type": "prompt", "message": "Say hello"}
    # Task 1E: the settlement probe after `agent_settled`.
    assert outbound[2]["frame"] == {"id": {"$capture": "req_3"}, "type": "get_state"}
    assert len(outbound) == 3
    responses = [
        e["frame"] for e in recorded.entries
        if e["type"] == "emit_inbound" and e["frame"].get("type") == "response"
    ]
    assert [r["id"] for r in responses] == [{"$ref": "req_1"}, {"$ref": "req_2"}, {"$ref": "req_3"}]
    assert recorded.entries[-1] == {"type": "runtime_exit", "trigger": "stdin_eof", "code": 0}

    replay = ReplayProcessFactory([recorded], placeholders={"<workspace>": str(workspace)})
    replay.install(monkeypatch, pi_adapter)
    adapter2 = PiAdapter(pi_bin=pi_bin)
    try:
        res = adapter2.run_turn("Say hello", run_key="r:pi", workspace_path=str(workspace), access_mode="full-access",
                                timeout=60, idle_timeout=60)
    finally:
        adapter2.close()
    replay.assert_complete()
    replay.close()
    assert res["response"] == "Hello from Pi."


def test_unscripted_spawn_fails_loudly(tmp_path, monkeypatch):
    isolate_env(monkeypatch, tmp_path)
    factory = ReplayProcessFactory([])
    factory.install(monkeypatch, hermes_adapter)
    adapter = HermesAdapter(hermes_bin=_bin(tmp_path, "hermes"))
    with pytest.raises(RuntimeError, match="no transcript left"):
        adapter.run_turn("hi", access_mode="full-access", timeout=30, idle_timeout=30)
    assert factory.problems() and "unexpected spawn" in factory.problems()[0]
