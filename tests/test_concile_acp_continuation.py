"""ACP gaps closed by wave-1 task 1F: post-settle continuation turns (P1-8) and `elicitation/create`.

Replays hand-authored transcripts (`tests/replay/fixtures/{opencode,hermes_acp,agy_acp}/`) through
the real `AcpAdapter`, and drives the real orchestrator interaction bridge (temp SQLite) for the
elicitation form <-> `user_input` mapping and the continuation sink. Interleavings use
`ReplayGates`/`threading.Event`; no test sleeps.
"""

from __future__ import annotations

import logging
import sys
import threading
from pathlib import Path
from typing import Any, Callable, Dict, List

import pytest

ROOT = Path(__file__).resolve().parents[1]
for _p in (ROOT, ROOT / "tests"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from concile.dispatch_models import SendRequest
from concile.providers.acp import adapter as acp_adapter
from concile.providers.acp.adapter import AcpAdapter, elicitation_result_from_response
from concile.agy_adapter import AgyAdapter
from concile.event_log import EventLog
from concile.log import ROOT_LOGGER_NAME
from concile.orchestrator import ConcileOrchestrator
from concile.services.interactions import elicitation_form_content, render_elicitation_params
from concile.redaction import normalize_workspace_path

from replay.fake_popen import ReplayProcessFactory
from replay.fake_provider import scripted_providers
from replay.gates import ReplayGates, join_thread, wait_event
from replay.harness import CallbackRecorder, isolate_env, make_stub_bin
from replay.transcript import load_fixture


@pytest.fixture
def concile_caplog(caplog: pytest.LogCaptureFixture):
    """`caplog` for the `concile` logger tree, which does not propagate to the root logger."""
    root = logging.getLogger(ROOT_LOGGER_NAME)
    root.addHandler(caplog.handler)
    try:
        yield caplog
    finally:
        root.removeHandler(caplog.handler)


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    ws = tmp_path / "ws"
    ws.mkdir()
    return Path(normalize_workspace_path(str(ws)))


@pytest.fixture
def replay(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, workspace: Path):
    isolate_env(monkeypatch, tmp_path)
    factories: List[ReplayProcessFactory] = []

    def _make(provider: str, scenario: str, *, binary: str, env_var: str,
              gates: ReplayGates = None) -> ReplayProcessFactory:
        monkeypatch.setenv(env_var, make_stub_bin(tmp_path / "bin", binary))
        factory = ReplayProcessFactory([load_fixture(provider, scenario)], gates=gates,
                                       placeholders={"<workspace>": str(workspace)})
        factory.install(monkeypatch, acp_adapter)
        factories.append(factory)
        return factory

    yield _make
    for factory in factories:
        factory.close()


def _opencode_turn(replay, workspace: Path, scenario: str, prompt: str,
                   on_interaction: Callable[[Dict[str, Any]], Dict[str, Any]]) -> Dict[str, Any]:
    factory = replay("opencode", scenario, binary="opencode", env_var="CONCILE_OPENCODE_BIN")
    adapter = AcpAdapter("opencode")
    try:
        res = adapter.run_turn(prompt, run_key="room_x:opencode", workspace_path=str(workspace),
                               access_mode="full-access", timeout=120, idle_timeout=120,
                               on_permission_request=on_interaction)
    finally:
        adapter.close()
    factory.assert_complete()
    return res


# --------------------------------------------------------------------------- elicitation: adapter side


@pytest.mark.parametrize(
    "resp, result",
    [
        ({"decision": "submit", "answers": {"a": "x"}}, {"action": "accept", "content": {"a": "x"}}),
        ({"decision": "submit", "answers": {}}, {"action": "accept", "content": {}}),
        ({"decision": "submit"}, {"action": "cancel"}),
        ({"decision": "decline"}, {"action": "decline"}),
        ({"decision": "deny"}, {"action": "decline"}),
        ({"decision": "deny", "policy_drift": True}, {"action": "decline"}),
        ({"decision": "cancel", "cancelled": True, "reason": "Cancelled by Stop"}, {"action": "cancel"}),
        ({"decision": "deny", "expired": True}, {"action": "cancel"}),
        ({"decision": "deny", "cancelled": True, "reason": "Interactive bridge closed"}, {"action": "cancel"}),
    ],
)
def test_elicitation_result_maps_interaction_outcomes_to_acp_actions(resp, result):
    assert elicitation_result_from_response(resp) == result


def test_acp_elicitation_free_text_boolean_integer_accept(replay, workspace):
    seen: List[Dict[str, Any]] = []

    def _answer(req: Dict[str, Any]) -> Dict[str, Any]:
        seen.append(req)
        return {"decision": "submit", "answers": {"table": "app_users", "migrate": True, "pool": 8}}

    res = _opencode_turn(replay, workspace, "elicitation_free_text", "Create the users table", _answer)
    props = seen[0]["params"]["requestedSchema"]["properties"]
    assert set(props) == {"table", "migrate", "pool"} and seen[0]["params"]["message"] == "Table details?"
    assert res["response"] == "Created app_users."
    assert [e["action"] for e in res["elicitation_events"]] == ["accept"]


def test_acp_elicitation_decline_and_unsupported_url_mode(replay, workspace):
    seen: List[Dict[str, Any]] = []

    def _decline(req: Dict[str, Any]) -> Dict[str, Any]:
        seen.append(req)
        return {"decision": "decline"}

    res = _opencode_turn(replay, workspace, "elicitation_decline", "Deploy to production", _decline)
    # Only the form request reached the user; the URL-mode request was declined fail-closed.
    assert [r["provider_request_id"] for r in seen] == ["11"]
    assert [(e["request_id"], e["action"], e["reason"]) for e in res["elicitation_events"]] == [
        ("11", "decline", "decline"), ("12", "decline", "unsupported_mode")]
    assert res["response"] == "Deployment skipped."


def test_acp_elicitation_expiry_answers_cancel(replay, workspace):
    res = _opencode_turn(replay, workspace, "elicitation_cancel", "Pick a license",
                         lambda _req: {"decision": "deny", "expired": True,
                                       "reason": "Interaction timed out (fail-closed)"})
    assert [e["action"] for e in res["elicitation_events"]] == ["cancel"]
    assert res["response"] == "No license chosen."


def test_acp_elicitation_without_bridge_is_declined(replay, workspace):
    factory = replay("opencode", "elicitation_decline", binary="opencode", env_var="CONCILE_OPENCODE_BIN")
    adapter = AcpAdapter("opencode", approval_bridge_enabled=True)
    try:
        res = adapter.run_turn("Deploy to production", run_key="room_x:opencode", workspace_path=str(workspace),
                               access_mode="full-access", timeout=120, idle_timeout=120)
    finally:
        adapter.close()
    factory.assert_complete()
    assert [(e["action"], e["reason"]) for e in res["elicitation_events"]] == [
        ("decline", "approval_bridge_disabled"), ("decline", "unsupported_mode")]


# --------------------------------------------------------------------------- elicitation: orchestrator mapping


def _seat(handle: str, provider: str) -> Dict[str, Any]:
    return {"handle": handle, "provider": provider, "label": handle.capitalize(), "model": provider,
            "effort": "medium", "access_mode": "full-access", "enabled": True}


class _Orch:
    """Real orchestrator + event log + ledger on temp SQLite, scripted adapters except overrides."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, workspace: Path, **adapters: Any) -> None:
        monkeypatch.setenv("CONCILE_DATA_DIR", str(tmp_path / "data"))
        monkeypatch.setenv("CONCILE_LANG", "en")
        self.gates = ReplayGates()
        providers: Dict[str, Any] = scripted_providers(self.gates)
        self._scripted = list(providers.values())
        providers.update(adapters)
        self.log = EventLog(db_path=tmp_path / "concile.db")
        self.orch = ConcileOrchestrator(event_log=self.log, **providers)
        room = self.log.create_room(title="ACP 1F", workspace_path=str(workspace),
                                    seat_configs=[_seat("opencode", "opencode"), _seat("hermes", "hermes_acp"),
                                                  _seat("agy", "antigravity")])
        self.room_id = room["room_id"]
        self.created = threading.Event()
        orig_create = self.orch.ledger.create_interaction

        def _create(*args: Any, **kwargs: Any) -> Dict[str, Any]:
            inter = orig_create(*args, **kwargs)
            self.created.set()
            return inter

        monkeypatch.setattr(self.orch.ledger, "create_interaction", _create)

    def bridge(self, handle: str, **kwargs: Any) -> Callable[[Dict[str, Any]], Dict[str, Any]]:
        def _on_interaction(req: Dict[str, Any]) -> Dict[str, Any]:
            return self.orch.interactions.request_provider_interaction(room_id=self.room_id, run_id="", goal_id="",
                                                           seat_handle=handle, req_info=req, **kwargs)
        return _on_interaction

    def pending(self) -> Dict[str, Any]:
        wait_event(self.created, "interaction created")
        items = self.orch.ledger.list_pending_interactions(self.room_id)
        assert len(items) == 1, items
        return items[0]

    def close(self) -> None:
        self.gates.abort()
        for p in self._scripted:
            p.close()
        self.orch.close()
        self.log.close()


@pytest.fixture
def orch_factory(tmp_path, monkeypatch, workspace):
    made: List[_Orch] = []

    def _make(**adapters: Any) -> _Orch:
        h = _Orch(tmp_path, monkeypatch, workspace, **adapters)
        made.append(h)
        return h

    yield _make
    for h in made:
        h.close()


def _run_adapter_turn_async(adapter: AcpAdapter, prompt: str, workspace: Path, run_key: str,
                            on_interaction: Callable[[Dict[str, Any]], Dict[str, Any]]) -> Dict[str, Any]:
    box: Dict[str, Any] = {}

    def _target() -> None:
        try:
            box["result"] = adapter.run_turn(prompt, run_key=run_key, workspace_path=str(workspace),
                                             access_mode="full-access", timeout=120, idle_timeout=120,
                                             on_permission_request=on_interaction)
        except BaseException as exc:  # noqa: BLE001 - re-raised in the test thread
            box["error"] = exc

    box["thread"] = threading.Thread(target=_target, daemon=True, name="acp-1f-turn")
    box["thread"].start()
    return box


def _finish(box: Dict[str, Any]) -> Dict[str, Any]:
    join_thread(box["thread"], "ACP turn")
    if "error" in box:
        raise box["error"]
    return box["result"]


def test_elicitation_choice_end_to_end_through_interaction_bridge(replay, orch_factory, workspace):
    """opencode `elicitation/create` -> pending `user_input` interaction -> resolve -> ACP `accept`."""
    factory = replay("opencode", "elicitation_create", binary="opencode", env_var="CONCILE_OPENCODE_BIN")
    h = orch_factory()
    adapter = AcpAdapter("opencode")
    try:
        box = _run_adapter_turn_async(adapter, "Set up the database layer", workspace, f"{h.room_id}:opencode",
                                      h.bridge("opencode"))
        inter = h.pending()
        assert inter["kind"] == "user_input" and inter["seat_handle"] == "opencode"
        assert inter["payload"]["method"] == "elicitation/create"
        assert inter["payload"]["params"]["message"] == "Which database should I configure?"
        assert inter["scope"]["allowed_decisions"] == ["submit", "decline", "cancel"]
        with pytest.raises(ValueError, match="Invalid field value"):
            h.orch.resolve_interaction(h.room_id, inter["interaction_id"], decision="submit",
                                       answers={"database": "mysql"})
        with pytest.raises(ValueError, match="requested elicitation form"):
            h.orch.resolve_interaction(h.room_id, inter["interaction_id"], decision="submit", answers={})
        resolved = h.orch.resolve_interaction(h.room_id, inter["interaction_id"], decision="submit",
                                              answers={"database": "postgres"})
        res = _finish(box)
    finally:
        adapter.close()
    factory.assert_complete()  # asserts the exact `{action: accept, content: {database: postgres}}` reply
    assert resolved["interaction"]["status"] == "resolved"
    assert resolved["interaction"]["response"]["answers"] == {"database": "postgres"}
    assert res["response"] == "I need to know which database to use. Configuring postgres."


def test_elicitation_decline_end_to_end_maps_deny_to_decline(replay, orch_factory, workspace):
    factory = replay("opencode", "elicitation_decline", binary="opencode", env_var="CONCILE_OPENCODE_BIN")
    h = orch_factory()
    adapter = AcpAdapter("opencode")
    try:
        box = _run_adapter_turn_async(adapter, "Deploy to production", workspace, f"{h.room_id}:opencode",
                                      h.bridge("opencode"))
        inter = h.pending()
        # Titled single-select options are rendered as an enum the generic user_input form shows.
        region = inter["payload"]["params"]["requestedSchema"]["properties"]["region"]
        assert region["enum"] == ["eu-1", "us-1"] and region["oneOf"][0]["title"] == "Europe"
        resolved = h.orch.resolve_interaction(h.room_id, inter["interaction_id"], decision="deny")
        res = _finish(box)
    finally:
        adapter.close()
    factory.assert_complete()
    assert resolved["interaction"]["response"]["decision"] == "decline"
    assert [e["action"] for e in res["elicitation_events"]] == ["decline", "decline"]


def test_elicitation_expiry_end_to_end_answers_cancel(replay, orch_factory, workspace):
    factory = replay("opencode", "elicitation_cancel", binary="opencode", env_var="CONCILE_OPENCODE_BIN")
    h = orch_factory()
    adapter = AcpAdapter("opencode")
    try:
        # The interaction's own fail-closed TTL ends the wait (bridge timeout, not a test sleep).
        res = adapter.run_turn("Pick a license", run_key=f"{h.room_id}:opencode", workspace_path=str(workspace),
                               access_mode="full-access", timeout=120, idle_timeout=120,
                               on_permission_request=h.bridge("opencode", ttl_seconds=0.05))
    finally:
        adapter.close()
    factory.assert_complete()
    statuses = [i["status"] for i in h.orch.ledger.list_pending_interactions(h.room_id, include_terminal=True)]
    assert statuses == ["expired"]
    assert [e["action"] for e in res["elicitation_events"]] == ["cancel"]


def test_elicitation_stop_end_to_end_answers_cancel(replay, orch_factory, workspace):
    factory = replay("opencode", "elicitation_cancel", binary="opencode", env_var="CONCILE_OPENCODE_BIN")
    h = orch_factory()
    stop = threading.Event()
    adapter = AcpAdapter("opencode")
    try:
        box = _run_adapter_turn_async(adapter, "Pick a license", workspace, f"{h.room_id}:opencode",
                                      h.bridge("opencode", seat_cancel_ev=stop))
        h.pending()
        stop.set()
        res = _finish(box)
    finally:
        adapter.close()
    factory.assert_complete()
    statuses = [i["status"] for i in h.orch.ledger.list_pending_interactions(h.room_id, include_terminal=True)]
    assert statuses == ["cancelled"]
    assert [e["action"] for e in res["elicitation_events"]] == ["cancel"]


@pytest.mark.parametrize(
    "schema, answers, text, content",
    [
        ({"properties": {"name": {"type": "string"}}}, None, "Ada", {"name": "Ada"}),
        ({"properties": {"ok": {"type": "boolean"}}, "required": ["ok"]}, {"ok": False}, None, {"ok": False}),
        ({"properties": {"n": {"type": "number", "minimum": 0}}}, {"n": 2.5}, None, {"n": 2.5}),
        ({"properties": {"tags": {"type": "array", "items": {"anyOf": [{"const": "a", "title": "A"},
                                                                       {"const": "b", "title": "B"}]}}}},
         {"tags": ["b"]}, None, {"tags": ["b"]}),
        ({"properties": {}}, {}, None, {}),
    ],
)
def test_elicitation_form_content_accepts_valid_answers(schema, answers, text, content):
    params = {"mode": "form", "requestedSchema": {"type": "object", **schema}}
    assert elicitation_form_content("elicitation/create", params, answers, text=text) == content


@pytest.mark.parametrize(
    "schema, answers",
    [
        ({"properties": {"n": {"type": "integer"}}}, {"n": True}),
        ({"properties": {"n": {"type": "integer", "maximum": 3}}}, {"n": 4}),
        ({"properties": {"n": {"type": "number"}}}, {"n": float("inf")}),
        ({"properties": {"s": {"type": "string", "minLength": 2}}}, {"s": "x"}),
        ({"properties": {"s": {"type": "string", "pattern": "^v\\d+$"}}}, {"s": "latest"}),
        ({"properties": {"s": {"type": "string", "oneOf": [{"const": "a", "title": "A"}]}}}, {"s": "A"}),
        ({"properties": {"t": {"type": "array", "items": {"type": "string", "enum": ["a"]}}}}, {"t": ["a", "a"]}),
        ({"properties": {"o": {"type": "object"}}}, {"o": "x"}),
        ({"properties": {"s": {"type": "string"}}, "required": ["s"]}, {}),
        ({"properties": {"s": {"type": "string"}}}, {"s": "x", "extra": "y"}),
    ],
)
def test_elicitation_form_content_rejects_invalid_answers(schema, answers):
    params = {"mode": "form", "requestedSchema": {"type": "object", **schema}}
    with pytest.raises(ValueError):
        elicitation_form_content("elicitation/create", params, answers)


def test_elicitation_form_content_enforces_protocol_modes():
    form = {"requestedSchema": {"properties": {"s": {"type": "string"}}}}
    with pytest.raises(ValueError):
        elicitation_form_content("elicitation/create", {**form, "mode": "openai/form"}, {"s": "x"})
    assert elicitation_form_content("mcpServer/elicitation/request", {**form, "mode": "openai/form"},
                                    {"s": "x"}) == {"s": "x"}
    rendered = render_elicitation_params({"mode": "form", **form})
    assert rendered == {"mode": "form", **form}  # nothing to render; provider schema untouched


# --------------------------------------------------------------------------- opencode steering (1H-a)


def test_opencode_steer_uses_session_steering_extension(replay, workspace):
    """Steering is the `_session/steering` request, not a second `session/prompt` (opencode -32603)."""
    factory = replay("opencode", "steer_mid_turn", binary="opencode", env_var="CONCILE_OPENCODE_BIN")
    adapter = AcpAdapter("opencode")
    first_delta = threading.Event()
    box: Dict[str, Any] = {}

    def _turn() -> None:
        try:
            box["result"] = adapter.run_turn("Refactor the parser", run_key="room_x:opencode",
                                             workspace_path=str(workspace), access_mode="full-access",
                                             timeout=120, idle_timeout=120,
                                             on_delta=lambda *_args: first_delta.set())
        except BaseException as exc:  # noqa: BLE001 - re-raised in the test thread
            box["error"] = exc

    thread = threading.Thread(target=_turn, daemon=True, name="acp-1h-steer")
    thread.start()
    try:
        wait_event(first_delta, "first opencode delta")
        steer = adapter.steer_turn("Focus on the tests first", run_key="room_x:opencode", session_id="ses_oc_st")
        join_thread(thread, "opencode turn")
    finally:
        adapter.close()
    factory.assert_complete()
    assert "error" not in box, box.get("error")
    assert steer["ok"] is True and steer["outcome"] == "injected" and steer["session_id"] == "ses_oc_st"
    assert box["result"]["response"] == "Working on the parser. Switching to the tests as asked."


# --------------------------------------------------------------------------- post-settle continuation


def test_continuation_is_superseded_by_next_prompt_then_closed_with_connection(replay, workspace):
    gates = ReplayGates(["late_update", "late_update_2"])
    factory = replay("hermes_acp", "continuation_superseded", binary="hermes", env_var="CONCILE_HERMES_BIN",
                     gates=gates)
    delivered: List[Dict[str, Any]] = []
    order: List[str] = []
    adapter = AcpAdapter("hermes_acp", on_continuation=lambda ev: (delivered.append(ev), order.append("cont")))
    common = dict(run_key="room_x:hermes", workspace_path=str(workspace), access_mode="full-access",
                  timeout=120, idle_timeout=120)
    try:
        first = adapter.run_turn("Run the tests in the background", **common)
        gates.release("late_update")
        gates.wait_passed("barrier_reply")
        assert delivered == []  # no reply-end signal yet: the continuation stays open
        second = adapter.run_turn("Thanks, now lint", session_id="ses_hm_02",
                                  on_session_bound=lambda *_a: order.append("bound"), **common)
        assert [d["end_reason"] for d in delivered] == ["superseded"]
        gates.release("late_update_2")
        gates.wait_passed("barrier2_reply")
    finally:
        adapter.close()
    factory.assert_complete()
    assert first["response"] == "Tests started." and second["response"] == "Lint started."
    assert order[:2] == ["bound", "cont"]  # delivered after the session bound, before session/prompt
    assert [(d["response"], d["end_reason"]) for d in delivered] == [
        ("Tests passed: 12/12.", "superseded"),
        ("Lint finished with 0 warnings.", "connection_closed"),
    ]
    assert all(d["run_key"] == "room_x:hermes" and d["session_id"] == "ses_hm_02" for d in delivered)


def test_agy_acp_continuation_collects_tool_thought_and_reply(replay, workspace):
    gates = ReplayGates(["late_update"])
    factory = replay("agy_acp", "update_after_settlement", binary="agy", env_var="CONCILE_AGY_BIN", gates=gates)
    delivered: List[Dict[str, Any]] = []
    adapter = AcpAdapter("agy_acp", on_continuation=delivered.append)
    try:
        res = adapter.run_turn("Build in the background", run_key="room_x:acp", workspace_path=str(workspace),
                               access_mode="full-access", timeout=120, idle_timeout=120)
        gates.wait_passed("settled_usage")
        gates.release("late_update")
        gates.wait_passed("barrier_reply")
    finally:
        adapter.close()
    factory.assert_complete()
    assert res["response"] == "Build running."
    assert len(delivered) == 1
    cont = delivered[0]
    assert cont["end_reason"] == "usage_update" and cont["provider"] == "agy_acp"
    assert cont["response"] == "Build succeeded." and cont["thinking"] == "Checking the build log."
    assert [(t["tool_call_id"], t["status"]) for t in cont["tool_calls"]] == [("cmd_1", "completed")]


def test_unflagged_provider_drops_late_update_and_logs_it(replay, workspace, concile_caplog):
    gates = ReplayGates(["late_update"])
    factory = replay("opencode", "update_after_settlement", binary="opencode", env_var="CONCILE_OPENCODE_BIN",
                     gates=gates)
    delivered: List[Dict[str, Any]] = []
    adapter = AcpAdapter("opencode", on_continuation=delivered.append)
    concile_caplog.set_level(logging.DEBUG, logger=ROOT_LOGGER_NAME)
    try:
        res = adapter.run_turn("Say hi", run_key="room_x:opencode", workspace_path=str(workspace),
                               access_mode="full-access", timeout=120, idle_timeout=120)
        gates.release("late_update")
        gates.wait_passed("barrier_reply")
    finally:
        adapter.close()
    factory.assert_complete()
    assert res["response"] == "Hi."
    assert delivered == []
    assert any("dropped session/update 'agent_message_chunk' for session ses_oc_06" in r.getMessage()
               for r in concile_caplog.records)


def test_continuation_without_handler_is_logged_not_silent(replay, workspace, concile_caplog):
    gates = ReplayGates(["late_update"])
    factory = replay("hermes_acp", "update_after_settlement", binary="hermes", env_var="CONCILE_HERMES_BIN",
                     gates=gates)
    adapter = AcpAdapter("hermes_acp")
    concile_caplog.set_level(logging.WARNING, logger=ROOT_LOGGER_NAME)
    try:
        adapter.run_turn("Index the docs in the background", run_key="room_x:hermes", workspace_path=str(workspace),
                         access_mode="full-access", timeout=120, idle_timeout=120)
        gates.release("late_update")
        gates.wait_passed("barrier_reply")
    finally:
        adapter.close()
    factory.assert_complete()
    assert any("continuation for room_x:hermes" in r.getMessage() and "no handler registered" in r.getMessage()
               for r in concile_caplog.records)


def test_orchestrator_registers_continuation_handler_on_acp_adapters(tmp_path, monkeypatch):
    """Default-constructed ACP seat adapters deliver continuations to the orchestrator (1F blocker 1)."""
    monkeypatch.setenv("CONCILE_DATA_DIR", str(tmp_path / "data"))
    log = EventLog(db_path=tmp_path / "concile.db")
    orch = ConcileOrchestrator(event_log=log)
    try:
        for adapter in (orch.opencode, orch.acp, orch.hermes_acp):
            assert isinstance(adapter, AcpAdapter)
            assert adapter._on_continuation == orch.handle_provider_continuation, adapter.provider_id
        # The AGY seat adapter forwards to the `AcpClient(provider_id="agy_acp")` it builds per seat.
        assert isinstance(orch.agy, AgyAdapter)
        assert orch.agy._on_continuation == orch.handle_provider_continuation
    finally:
        orch.close()
        log.close()


def test_orchestrated_turn_continuation_lands_as_seat_reply(replay, orch_factory, workspace):
    """End to end through `send_message`: the orchestrator dispatches the hermes_acp turn, the agent
    answers again after `session/prompt` settled, and the late reply lands as a seat `proposal` via
    the handler the orchestrator registered itself (no manual `set_continuation_handler`)."""
    gates = ReplayGates(["late_update"])
    factory = replay("hermes_acp", "orchestrated_continuation", binary="hermes", env_var="CONCILE_HERMES_BIN",
                     gates=gates)
    adapter = AcpAdapter("hermes_acp")
    h = orch_factory(hermes_acp=adapter)
    try:
        out = h.orch.send_message(SendRequest(room_id=h.room_id, prompt="@hermes Index the docs in the background",
                                  wait_seconds=60))
        assert out.get("run_id")
        gates.release("late_update")
        gates.wait_passed("barrier_reply")
    finally:
        adapter.close()
    factory.assert_complete()
    events = [e for e in h.log.list_events(h.room_id) if e["author_seat"] == "hermes"]
    assert [e["content"] for e in events] == [
        "Started the indexing job in the background; I will report when it finishes.",
        "Background job finished: 3 files indexed.",
    ]
    late = events[1]
    assert late["kind"] == "proposal" and late["metadata"]["continuation"] is True
    assert late["metadata"]["continuation_end"] == "usage_update"
    assert late["metadata"]["transport"] == "acp_stdio:hermes_acp"
    sess = h.log.get_seat_session(h.room_id, "hermes")
    assert sess["external_thread_id"] == "ses_hm_01" and sess["transport"] == "acp_stdio:hermes_acp"


def test_continuation_is_persisted_as_seat_follow_up_reply(replay, orch_factory, workspace):
    """Adapter-level turn -> continuation sink registered by the orchestrator -> seat `proposal` event."""
    gates = ReplayGates(["late_update"])
    factory = replay("hermes_acp", "update_after_settlement", binary="hermes", env_var="CONCILE_HERMES_BIN",
                     gates=gates)
    adapter = AcpAdapter("hermes_acp")
    h = orch_factory(hermes_acp=adapter)
    h.log.upsert_seat_session(h.room_id, "hermes", external_thread_id="ses_hm_01", transport="acp_stdio:hermes_acp")
    try:
        adapter.run_turn("Index the docs in the background", run_key=f"{h.room_id}:hermes",
                         workspace_path=str(workspace), access_mode="full-access",
                         timeout=120, idle_timeout=120)
        gates.release("late_update")
        gates.wait_passed("barrier_reply")
    finally:
        adapter.close()
    factory.assert_complete()
    events = [e for e in h.log.list_events(h.room_id) if e["author_seat"] == "hermes"]
    assert len(events) == 1
    ev = events[0]
    assert ev["kind"] == "proposal" and ev["content"] == "Background job finished: 3 files indexed."
    assert ev["metadata"]["continuation"] is True and ev["metadata"]["continuation_end"] == "usage_update"
    assert ev["metadata"]["provider"] == "hermes_acp" and ev["metadata"]["transport"] == "acp_stdio:hermes_acp"
    assert "autopilot_late_result" not in ev["metadata"] and "run_id" not in ev["metadata"]  # no Autopilot running
    sess = h.log.get_seat_session(h.room_id, "hermes")
    assert sess["external_thread_id"] == "ses_hm_01"
    assert ev["seq"] <= sess["last_projected_seq"] or ev["seq"] in sess["delivered_seqs"]


def test_continuation_sink_drops_output_for_rebound_or_unknown_seat(orch_factory):
    h = orch_factory()
    h.log.upsert_seat_session(h.room_id, "hermes", external_thread_id="ses_new", transport="acp_stdio:hermes_acp")
    base = {"provider": "hermes_acp", "transport": "acp_stdio:hermes_acp", "response": "late", "end_reason": "x"}
    assert h.orch.handle_provider_continuation({**base, "run_key": f"{h.room_id}:hermes",
                                                "session_id": "ses_old"}) is None
    assert h.orch.handle_provider_continuation({**base, "run_key": f"{h.room_id}:ghost",
                                                "session_id": "ses_new"}) is None
    assert h.orch.handle_provider_continuation({**base, "run_key": "", "session_id": "ses_new"}) is None
    assert h.orch.handle_provider_continuation({**base, "response": "  ", "run_key": f"{h.room_id}:hermes",
                                                "session_id": "ses_new"}) is None
    # Housekeeping only: a bare Autopilot status footer is no reply.
    assert h.orch.handle_provider_continuation({**base, "response": '[CONCILE_STATUS status=done reason="ok"]',
                                                "run_key": f"{h.room_id}:hermes", "session_id": "ses_new"}) is None
    assert [e for e in h.log.list_events(h.room_id) if e["author_seat"] == "hermes"] == []
    ev = h.orch.handle_provider_continuation({**base, "run_key": f"{h.room_id}:hermes", "session_id": "ses_new"})
    assert ev is not None and ev["content"] == "late"


# --------------------------------------------------------------------------- native AGY ACP (AgyAdapter)


def _agy_native(tmp_path: Path) -> AgyAdapter:
    """AGY seat as the sota-1.2 orchestrator runs it: native `agy acp` with the lean GEMINI_HOME."""
    return AgyAdapter(agy_bin=make_stub_bin(tmp_path / "bin", "agy"), brain_root=tmp_path / "agy_brain",
                      prefer_acp=True, data_dir=tmp_path / "data")


def test_agy_native_acp_background_continuation_reaches_registered_handler(replay, orch_factory, workspace,
                                                                          tmp_path):
    """agy native ACP: a background process finishes after settlement -> continuation delivered.

    The continuation leaves the `AcpClient` that `AgyAdapter` builds internally, passes the adapter's
    sink (seat `run_key`, seat transport `agy_acp_stdio`) and reaches the handler registered by hand
    here (the orchestrator's own registration is covered by the send_message test below), which
    persists it as the seat's follow-up reply.
    """
    gates = ReplayGates(["late_update"])
    factory = replay("agy_acp", "background_continuation", binary="agy", env_var="CONCILE_AGY_BIN", gates=gates)
    h = orch_factory()
    adapter = _agy_native(tmp_path)
    adapter.set_continuation_handler(h.orch.handle_provider_continuation)
    h.log.upsert_seat_session(h.room_id, "agy", external_thread_id="agy_ses_02", transport="agy_acp_stdio")
    try:
        res = adapter.run_acp_turn("Build in the background", run_key=f"{h.room_id}:agy",
                                   workspace_path=str(workspace), access_mode="full-access",
                                   timeout=120, idle_timeout=120)
        gates.wait_passed("settled_usage")
        gates.release("late_update")
        gates.wait_passed("barrier_reply")
    finally:
        adapter.close()
    factory.assert_complete()
    assert res["transport"] == "agy_acp_stdio" and res["thread_id"] == "agy_ses_02"
    assert res["response"] == "Build started in the background."
    events = [e for e in h.log.list_events(h.room_id) if e["author_seat"] == "agy"]
    assert len(events) == 1
    ev = events[0]
    assert ev["kind"] == "proposal" and ev["content"] == "Background build finished: 0 errors."
    meta = ev["metadata"]
    assert meta["continuation"] is True and meta["continuation_end"] == "usage_update"
    assert meta["provider"] == "antigravity" and meta["transport"] == "agy_acp_stdio"
    assert meta["thinking"] == "Reading the build log." and meta["usage"]["used"] == 2400
    sess = h.log.get_seat_session(h.room_id, "agy")
    assert ev["seq"] <= sess["last_projected_seq"] or ev["seq"] in sess["delivered_seqs"]


def test_agy_native_acp_orchestrated_continuation_lands_as_seat_reply(replay, orch_factory, workspace, tmp_path):
    """End to end through `send_message` for the native AGY ACP seat: the orchestrator dispatches the
    turn to `AgyAdapter.run_acp_turn`, the agent reports its background build after the prompt
    settled, and the late reply lands as the seat's follow-up `proposal` via the handler the
    orchestrator registered on `AgyAdapter` itself (no manual `set_continuation_handler`)."""
    gates = ReplayGates(["late_update"])
    factory = replay("agy_acp", "orchestrated_continuation", binary="agy", env_var="CONCILE_AGY_BIN", gates=gates)
    adapter = _agy_native(tmp_path)
    h = orch_factory(agy=adapter)
    # The seat runs the session's current model, so the transcript needs no `session/set_model`.
    room_id = h.log.create_room(title="ACP 1Ha agy", workspace_path=str(workspace),
                                seat_configs=[dict(_seat("agy", "antigravity"), model="gemini-4-neon")])["room_id"]
    try:
        out = h.orch.send_message(SendRequest(room_id=room_id, prompt="@agy Build in the background", wait_seconds=60))
        assert out.get("run_id") and out["run"]["seat_states"]["agy"]["status"] == "completed", out["run"]
        gates.release("late_update")
        gates.wait_passed("barrier_reply")
    finally:
        adapter.close()
    factory.assert_complete()
    events = [e for e in h.log.list_events(room_id) if e["author_seat"] == "agy"]
    assert [e["content"] for e in events] == ["Build started in the background.",
                                              "Background build finished: 0 errors."]
    late = events[1]
    assert late["kind"] == "proposal" and late["metadata"]["continuation"] is True
    assert late["metadata"]["continuation_end"] == "usage_update"
    assert late["metadata"]["provider"] == "antigravity" and late["metadata"]["transport"] == "agy_acp_stdio"
    sess = h.log.get_seat_session(room_id, "agy")
    assert sess["external_thread_id"] == "agy_ses_02" and sess["transport"] == "agy_acp_stdio"


def test_agy_native_acp_steering_neither_opens_nor_closes_a_continuation(replay, workspace, tmp_path):
    """`steersWithPrompt` during a turn keeps the turn open; after settlement steering is rejected.

    The steered-away prompt's `end_turn` settles nothing (the reply continues under the steering
    prompt and no continuation opens). Once the active prompt settled, late output opens a
    continuation; a steering attempt then writes no `session/prompt` (the transcript would reject
    it) and does not supersede the continuation, which ends on the agent's `usage_update`.
    """
    gates = ReplayGates(["late_update", "reply_end"])
    factory = replay("agy_acp", "steer_then_continuation", binary="agy", env_var="CONCILE_AGY_BIN", gates=gates)
    delivered: List[Dict[str, Any]] = []
    adapter = _agy_native(tmp_path)
    adapter.set_continuation_handler(delivered.append)
    rec = CallbackRecorder()
    box: Dict[str, Any] = {}

    def _turn() -> None:
        try:
            box["result"] = adapter.run_acp_turn("Refactor the parser", run_key="room_x:agy",
                                                 workspace_path=str(workspace), access_mode="full-access",
                                                 timeout=120, idle_timeout=120, on_delta=rec.on_delta)
        except BaseException as exc:  # noqa: BLE001 - re-raised in the test thread
            box["error"] = exc

    thread = threading.Thread(target=_turn, daemon=True, name="agy-1f-steer")
    thread.start()
    try:
        rec.wait_for("delta", lambda full, _chunk: full == "Working")
        steer = adapter.steer_turn("Focus on tests", run_key="room_x:agy")
        join_thread(thread, "agy native ACP steered turn")
        if "error" in box:
            raise box["error"]
        assert box["result"]["response"] == "Working on tests."
        assert delivered == []  # the steered-away prompt's settlement opened nothing

        gates.release("late_update")
        gates.wait_passed("barrier_reply")
        assert delivered == []  # continuation open: no reply-end signal yet
        client = adapter._acp.peek("room_x:agy")
        with pytest.raises(RuntimeError, match="No active ACP"):
            client.steer_session("agy_ses_03", "Too late")
        with pytest.raises(RuntimeError, match="No active Antigravity ACP turn"):
            adapter.steer_turn("Too late", run_key="room_x:agy")
        assert delivered == []  # the rejected steer did not supersede the continuation

        gates.release("reply_end")
        gates.wait_passed("barrier2_reply")
    finally:
        adapter.close()
    factory.assert_complete()
    assert steer == {"ok": True, "session_id": "agy_ses_03", "steered": True, "steering_evidence": "queued"}
    assert len(delivered) == 1
    cont = delivered[0]
    assert cont["end_reason"] == "usage_update" and cont["response"] == "Background tests passed: 42/42."
    assert cont["run_key"] == "room_x:agy" and cont["transport"] == "agy_acp_stdio"
    assert cont["session_id"] == "agy_ses_03"
    assert [(tc["tool_call_id"], tc["status"]) for tc in cont["tool_calls"]] == [("cmd_bg_2", "completed")]


# --------------------------------------------------------------------------- continuation during Autopilot


def test_continuation_during_autopilot_session_is_fed_in_as_late_result(orch_factory):
    """A peer's continuation while an Autopilot session runs becomes a late result of that session.

    It is tied to the session's run and announced once in the next Autopilot turn of every other
    participant (`late_result_handles` -> "Background result from @hermes just arrived").
    """
    h = orch_factory()
    h.gates.add_gate("opencode:before_return")
    oc = h.orch.opencode
    oc.script(text='Step 1 done.\n[CONCILE_STATUS status=continue reason="step 2 next"]')
    oc.script(text='All done.\n[CONCILE_STATUS status=done reason="verified"]')
    h.log.upsert_seat_session(h.room_id, "hermes", external_thread_id="ses_hm_09", transport="acp_stdio:hermes_acp")
    box: Dict[str, Any] = {}

    def _send() -> None:
        try:
            box["result"] = h.orch.send_message(SendRequest(room_id=h.room_id, prompt="Ship the feature",
                                                explicit_targets=["opencode"], auto_mode="complete",
                                                wait_seconds=60))
        except BaseException as exc:  # noqa: BLE001 - re-raised in the test thread
            box["error"] = exc

    thread = threading.Thread(target=_send, daemon=True, name="acp-1f-autopilot")
    thread.start()
    try:
        h.gates.wait_passed("opencode:entered#1")
        ap_session = h.orch.autopilot._sessions[h.room_id][-1]
        ap_run_id = ap_session.run_id
        ev = h.orch.handle_provider_continuation({
            "run_key": f"{h.room_id}:hermes", "session_id": "ses_hm_09", "transport": "acp_stdio:hermes_acp",
            "provider": "hermes_acp", "response": "BG_INDEX_DONE: 3 files indexed.", "end_reason": "usage_update",
        })
        h.gates.release("opencode:before_return")
        join_thread(thread, "Autopilot send_message")
    finally:
        h.gates.release_all()
    if "error" in box:
        raise box["error"]
    assert ev is not None and ev["kind"] == "proposal" and ev["author_seat"] == "hermes"
    assert ev["metadata"]["continuation"] is True and ev["metadata"]["autopilot_late_result"] is True
    assert ev["metadata"]["run_id"] == ap_run_id != ""
    prompts = [c["prompt"] for c in oc.calls]
    assert len(prompts) >= 2
    assert "Background result from" not in prompts[0]
    assert "Background result from @hermes just arrived" in prompts[1] and "BG_INDEX_DONE" in prompts[1]
    assert all("Background result from @hermes" not in p for p in prompts[2:])  # announced once
    assert ap_session.late_continuations == {}  # consumed by the receiving seat
