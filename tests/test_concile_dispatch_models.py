"""Typed dispatch API (plan task 4E, assessment P2-5): request dataclasses, validator, handler table, schema."""

from __future__ import annotations

import dataclasses
import json
import logging
import typing
from pathlib import Path
from typing import Any, Dict, List

import pytest

import concile_server
from concile.dispatch_models import (
    DISPATCH_ACTIONS,
    REQUEST_TYPES,
    DispatchInputError,
    SendRequest,
    WorkflowActionRequest,
    dispatch_input_schema,
    field_schema,
    parse_request,
)
from concile.event_log import EventLog
from concile.i18n import use_locale
from concile.mcp_protocol import TOOLS
from concile.orchestrator import ConcileOrchestrator
from concile.server_dispatch import DISPATCH_TABLE

_CORPUS = Path(__file__).parent / "fixtures" / "dispatch_corpus.json"
# Built at runtime so no secret-shaped literal sits in the repository.
_SECRET = "sk-" + "4e" * 12 + "Zq9"


def _entries() -> List[Dict[str, Any]]:
    return json.loads(_CORPUS.read_text(encoding="utf-8"))["entries"]


# --------------------------------------------------------------------------- backwards compatibility corpus


def test_every_corpus_payload_keeps_its_verdict():
    """Every payload the pre-4E server accepted (test suite capture) and every UI call site still parses; the UI
    payloads parse even strictly (the UI sends no field the schema lacks). Refusals stay refusals."""
    entries = _entries()
    ui_sites = {e["source"] for e in entries if e["source"].startswith("ui/")}
    assert len(entries) >= 250 and len(ui_sites) >= 30
    for entry in entries:
        strict = entry["source"] != "tests"
        if entry["expect"] == "accept":
            request = parse_request(entry["action"], entry["args"], strict=strict)
            assert type(request) is REQUEST_TYPES[entry["action"]] and request.action == entry["action"]
        else:
            with pytest.raises(DispatchInputError):
                parse_request(entry["action"], entry["args"])
    # The only verdict changes: inputs the pre-4E handler refused with the same message after reservation.
    moved = [e for e in entries if e["legacy_validated"] and e["expect"] == "reject"]
    assert sorted(e["action"] for e in moved) == ["delete_room", "stop_run", "workflow_action"]


def test_corpus_covers_every_action_the_ui_sends():
    ui_actions = {e["action"] for e in _entries() if e["source"].startswith("ui/")}
    not_sent_by_ui = {"reset_sessions", "reconcile_goals", "steer_codex", "schedule_action"}  # slash/MCP-only
    not_sent_by_ui |= {"export_room"}  # whole-document export: MCP-only (the UI downloads `export_room_chunk`)
    assert ui_actions == set(DISPATCH_ACTIONS) - not_sent_by_ui


# --------------------------------------------------------------------------- validator


def test_unknown_fields_are_ignored_and_logged_by_name_only_or_refused_strictly():
    logger = logging.getLogger("concile.dispatch_models")
    records: List[logging.LogRecord] = []
    handler = logging.Handler(logging.DEBUG)
    handler.emit = records.append  # type: ignore[method-assign]
    old_level = logger.level
    logger.addHandler(handler)
    logger.setLevel(logging.DEBUG)
    try:
        request = parse_request("create_room", {"title": "T", "prompt": _SECRET, "wait_seconds": 3})
    finally:
        logger.removeHandler(handler)
        logger.setLevel(old_level)
    assert request.title == "T"
    logged = " ".join(r.getMessage() for r in records)
    assert "prompt" in logged and "wait_seconds" in logged and _SECRET not in logged
    with pytest.raises(DispatchInputError) as exc:
        parse_request("create_room", {"title": "T", "prompt": _SECRET}, strict=True)
    assert "prompt" in str(exc.value) and _SECRET not in str(exc.value)
    with pytest.raises(DispatchInputError) as exc:  # nested objects follow the same rule
        parse_request("worktree_action", {"subaction": "plan", "payload": {"bogus": 1}}, strict=True)
    assert "payload.bogus" in str(exc.value)
    assert parse_request("worktree_action", {"subaction": "plan", "payload": {"bogus": 1}}).op == "plan"


@pytest.mark.parametrize("action,payload,field,expected", [
    ("send", {"prompt": "x", "targets": "codex"}, "`targets`", "array of string"),
    ("send", {"prompt": "x", "targets": ["codex", 7]}, "`targets[1]`", "string"),
    ("update_room", {"auto_max_rounds": True}, "`auto_max_rounds`", "integer"),  # a boolean is no integer
    ("update_room", {"auto_max_rounds": "5"}, "`auto_max_rounds`", "integer"),
    ("set_room_flags", {"pinned": "yes"}, "`pinned`", "boolean"),
    ("resolve_interaction", {"interaction_id": "i", "decision": "d", "answers": [1]}, "`answers`", "object"),
    ("worktree_action", {"payload": {"writer_seats": [1]}}, "`payload.writer_seats[0]`", "string"),
    ("worktree_action", {"payload": "plan"}, "`payload`", "object"),
    ("schedule_action", {"subaction": "create", "payload": {"expr": [1]}}, "`payload.expr`", "string or number"),
    ("instance_action", {"subaction": "enable", "instance_id": "pi", "enabled": "yes"}, "`enabled`", "boolean"),
])
def test_wrong_types_name_the_field_and_type_never_the_value(action, payload, field, expected):
    secretive = json.loads(json.dumps(payload).replace('"yes"', json.dumps(_SECRET)).replace('"5"', json.dumps(_SECRET)))
    with use_locale("en"), pytest.raises(DispatchInputError) as exc:
        parse_request(action, secretive)
    message = str(exc.value)
    assert field in message and f"JSON {expected}." in message and _SECRET not in message


def test_missing_required_fields_keep_their_precise_messages_and_null_means_absent():
    with use_locale("en"):
        cases = {
            ("send", "prompt"): "`prompt` must be non-empty.",
            ("record_decision", "prompt"): "`prompt` must be non-empty.",
            ("update_seats", "seat_configs"): "`seat_configs` must be a non-empty list.",
            ("resolve_interaction", "interaction_id"): "`interaction_id` and `decision` are required.",
            ("delete_attachment", "attachment_id"): "`attachment_id` is required.",
        }
        for (action, name), message in cases.items():
            for missing in ({}, {name: None}, {name: "  "} if name != "seat_configs" else {name: []}):
                with pytest.raises(DispatchInputError) as exc:
                    parse_request(action, {"decision": "approve", **missing})
                assert str(exc.value) == message, (action, missing)
        with pytest.raises(DispatchInputError, match="Unsupported locale"):
            parse_request("set_locale", {"locale": None})
        with pytest.raises(DispatchInputError, match=r"`upload_attachment` requires"):
            parse_request("upload_attachment", {"filename": "a.txt"})
    # `null` takes the default: the UI sends `run_id: null`, `expected_goal_revision: null`, ...
    stop = parse_request("stop_run", {"run_id": None, "seat_handle": "pi", "targets": None})
    assert stop.run_id is None and stop.seat_handles == ["pi"]
    room = parse_request("create_room", {"auto_max_rounds": None, "layout": None, "serial_writers": None})
    assert (room.auto_max_rounds, room.layout, room.serial_writers) == (None, "stream", False)


def test_action_checks_and_refusals_never_echo_secret_values():
    with use_locale("en"):
        for action, payload in (
            ("not_an_action_" + _SECRET, {}),
            ("set_locale", {"locale": _SECRET}),
            ("set_access_all", {"access_mode": _SECRET}),
            ("workflow_action", {"subaction": _SECRET}),
            ("worktree_action", {"subaction": _SECRET}),
            ("schedule_action", {"subaction": _SECRET}),
            ("instance_action", {"subaction": _SECRET}),
            ("instance_action", {"subaction": "save", "instance_id": "pi-x", "driver": "pi",
                                 "env": [{"name": "OPENAI_API_KEY", "value": _SECRET}]}),
        ):
            with pytest.raises(DispatchInputError) as exc:
                parse_request(action, payload)
            assert _SECRET not in str(exc.value), (action, str(exc.value))


def test_typed_views_reproduce_the_legacy_normalization():
    assert parse_request("copy_room", {"copy_mode": " Last_Round "}).mode == "last_round"
    assert parse_request("copy_room", {"copy_mode": ""}).mode == "markdown"
    workflow = parse_request("workflow_action", {"subaction": "START", "wait_seconds": 99_999})
    assert isinstance(workflow, WorkflowActionRequest) and workflow.op == "start" and workflow.wait_budget == 1810
    assert parse_request("workflow_action", {"subaction": "get", "wait_seconds": 30}).wait_budget == 0
    assert parse_request("workflow_action", {"subaction": "verify", "wait_seconds": -4}).wait_budget == 0
    worktree = parse_request("worktree_action", {"subaction": "inspect", "payload": {"seat_handle": " pi "}})
    assert worktree.seat == "pi" and worktree.payload.enabled is True
    assert parse_request("stop_run", {"targets": [" a ", "", "b"], "seat_handle": "c"}).seat_handles == ["a", "b"]
    with pytest.raises(DispatchInputError, match="targets"):
        parse_request("stop_run", {"targets": ["   "]})
    with pytest.raises(dataclasses.FrozenInstanceError):
        workflow.subaction = "list"  # type: ignore[misc]


# --------------------------------------------------------------------------- one schema source, one handler table


# The smallest payload each action accepts (its required fields and action checks satisfied).
_MINIMAL: Dict[str, Dict[str, Any]] = {
    "work_create": {"work_kind": "job", "work_summary": "Review the output", "work_target": "alpha"},
    "work_link": {"work_item_id": "wi_ab", "work_revision": 1, "work_duplicate_of": "wi_cd", "work_other_revision": 2},
    "work_update": {"work_item_id": "wi_ab", "work_revision": 1, "work_state": "completed"},
    "work_forward": {"work_draft_id": "work_123"},
    "work_review": {"work_review_digest": "a" * 64},
    "work_team": {"work_team_digest": "a" * 64},
    "work_check": {"work_item_id": "wi_ab", "work_revision": 1},
    "confirm_goal": {"goal_id": "goal_a", "expected_goal_revision": 2},
    "request_context_gap": {"seat_handle": "alpha", "seq": 2, "revision": "a"},
    "send": {"prompt": "x"}, "record_decision": {"prompt": "x"}, "update_seats": {"seat_configs": [{}]},
    "set_access_all": {"access_mode": "read-only"}, "set_locale": {"locale": "en"}, "delete_room": {"room_id": "r"},
    "resolve_interaction": {"interaction_id": "i", "decision": "d"}, "upload_attachment": {"text": "t"},
    "delete_attachment": {"attachment_id": "a"}, "search": {"query": "abc"}, "export_room": {"room_id": "r"},
    "import_room": {"document": "{}"}, "export_room_chunk": {"room_id": "r"},
}
_VALID_SAMPLES = {"work_team_digest": "a" * 64, "work_review_digest": "a" * 64, "work_resume_digest": "a" * 64, "subaction": "list", "locale": "de", "chunk_bytes": 64 * 1024}


def _sample(name: str, schema: Dict[str, Any]) -> Any:
    if name in _VALID_SAMPLES:
        return _VALID_SAMPLES[name]
    if "enum" in schema:
        return schema["enum"][0]
    if schema["type"] == "array":
        return [_sample("", schema.get("items", {"type": "string"}))]
    return {"string": "pi", "integer": 3, "boolean": True, "number": 1.5, "object": {}}[schema["type"]]


def test_the_dispatch_tool_schema_is_derived_from_the_request_dataclasses():
    """`concile_app_dispatch.inputSchema` is the dataclasses' union; every advertised field parses with a value of
    its advertised type and is refused with any other JSON type, so schema and validator cannot drift."""
    schema = next(tool for tool in TOOLS if tool["name"] == "concile_app_dispatch")["inputSchema"]
    assert schema == dispatch_input_schema()
    assert schema["additionalProperties"] is False and schema["required"] == ["action"]
    assert schema["properties"]["action"]["enum"] == DISPATCH_ACTIONS == list(REQUEST_TYPES)
    declared = set()
    for action, cls in REQUEST_TYPES.items():
        hints = typing.get_type_hints(cls)
        for f in dataclasses.fields(cls):
            declared.add(f.name)
            if f.name == "action":
                continue
            prop = schema["properties"][f.name]
            assert prop == field_schema(hints[f.name], f.metadata), (action, f.name)
            base = _MINIMAL.get(action, {})
            request = parse_request(action, {**base, f.name: _sample(f.name, prop)}, strict=True)
            assert getattr(request, f.name) is not None, (action, f.name)
            with pytest.raises(DispatchInputError, match=f"`{f.name}`"):
                parse_request(action, {**base, f.name: 1.5 if prop["type"] != "number" else "x"})
    assert declared == set(schema["properties"]) | {"action"}


def test_a_field_declared_twice_must_advertise_one_schema(monkeypatch):
    @dataclasses.dataclass(frozen=True)
    class Drifted(REQUEST_TYPES["copy_room"]):  # type: ignore[misc, valid-type]
        layout: int = 0  # `layout` is a string elsewhere

    monkeypatch.setitem(REQUEST_TYPES, "drifted", Drifted)
    with pytest.raises(TypeError, match="`layout`"):
        dispatch_input_schema()


def test_the_handler_table_covers_every_journaled_action_with_its_request_type():
    assert set(DISPATCH_TABLE) == set(REQUEST_TYPES) - {"request_status"}
    for action, (request_type, handler) in DISPATCH_TABLE.items():
        assert request_type is REQUEST_TYPES[action]
        assert typing.get_type_hints(handler)["request"] is request_type, action


def test_send_request_is_the_turn_dispatcher_contract():
    request = SendRequest(room_id="r", prompt="hi", explicit_targets=["pi"], wait_seconds=2)
    assert (request.mode, request.reserved_request, request.workflow_verify_only) == ("chat", None, False)
    with pytest.raises(TypeError):
        SendRequest(room_id="r", prompt="hi", not_a_field=1)  # type: ignore[call-arg]


# --------------------------------------------------------------------------- server boundary


@pytest.fixture()
def server(tmp_path):
    log = EventLog(db_path=tmp_path / "concile.db")
    orch = ConcileOrchestrator(event_log=log)
    srv = concile_server.ConcileServer(orch)
    try:
        yield srv, log, orch
    finally:
        orch.close()
        log.close()


def _call(srv: Any, **arguments: Any) -> Dict[str, Any]:
    reply = srv.handle_rpc({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                            "params": {"name": "concile_app_dispatch", "arguments": arguments}})
    return reply["result"]


def test_a_refused_payload_is_journaled_failed_before_any_handler_runs(server, monkeypatch):
    srv, log, orch = server
    rid = log.create_room(title="Typed", workspace_path="")["room_id"]
    calls: List[Any] = []
    monkeypatch.setattr(srv, "_execute_app_dispatch", lambda request, reserved: calls.append(request))
    res = _call(srv, action="record_decision", room_id=rid, prompt=["not", "text"], client_request_id="typed-1")
    assert res["isError"] and "`prompt`" in res["structuredContent"]["error"] and calls == []
    assert orch.ledger.get_request("typed-1", scope_room_id=rid)["status"] == "failed"
    again = _call(srv, action="request_status", room_id=rid, client_request_id="typed-1")
    assert again["structuredContent"]["request_status"] == "failed"


def test_handlers_receive_typed_requests_and_extra_fields_are_ignored(server, monkeypatch):
    srv, log, _orch = server
    rid = log.create_room(title="Typed", workspace_path="")["room_id"]
    seen: List[Any] = []
    original = srv._execute_app_dispatch

    def spy(request: Any, reserved: Any) -> Dict[str, Any]:
        seen.append(request)
        return original(request, reserved)

    monkeypatch.setattr(srv, "_execute_app_dispatch", spy)
    res = _call(srv, action="record_decision", room_id=rid, prompt="Ship it", unknown_extra=True,
                client_request_id="typed-2")
    assert not res["isError"], res
    assert [type(r).__name__ for r in seen] == ["RecordDecisionRequest"] and seen[0].prompt == "Ship it"
    assert [e["content"] for e in log.list_events(rid) if e["kind"] == "decision"] == ["Ship it"]
