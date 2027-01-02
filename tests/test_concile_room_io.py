"""Room export/import (plan task 5A): versioned JSON document, round trip modulo ids, strict validation, limits,
quarantine of imported rooms, all-or-nothing writes and no secrets in exports; plus the dispatch actions."""

from __future__ import annotations

import base64
import hashlib
import json
import re
import sys
import time
import uuid
from contextlib import closing
from pathlib import Path
from typing import Any, Dict, List

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
import concile_server
from concile import room_io
from concile.event_log import EventLog
from concile.ledger_common import GLOBAL_REQUEST_SCOPE
from concile.orchestrator import ConcileOrchestrator
from concile.room_io import (
    FORMAT,
    MAX_CHUNK_BYTES,
    MIN_CHUNK_BYTES,
    SCHEMA_VERSION,
    RoomDocumentError,
    export_room,
    export_room_chunk,
    import_room,
    parse_document,
)
from concile.turns.effects import RoomDeletionRejected

SECRET = "ghp_" + "Kd7" * 12
SEQ_KEYS = {"seq", "target_seq", "latest_seq", "projected_seqs"}
_ID_RE = re.compile(r"^(room|evt|run|rnd|goal|att|int|wf)_[0-9a-f]{8,10}$")


@pytest.fixture
def log(tmp_path):
    with closing(EventLog(tmp_path / "concile.db")) as event_log:
        yield event_log


def _hex(prefix: str, n: int = 10) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:n]}"


def _populate(log: EventLog, tmp_path: Path) -> str:
    """A read-only room with every exported family, cross-references by id and by `seq`, terminal states only."""
    seats = [{"handle": "codex", "provider": "codex", "access_mode": "read-only", "enabled": True},
             {"handle": "claude", "provider": "claude", "access_mode": "read-only", "enabled": False}]
    rid = log.create_room(title="Export Ä 你好", workspace_path=str(tmp_path), seat_configs=seats,
                          default_access_mode="read-only", mcp_profile="full", auto_max_rounds=7)["room_id"]
    rnd, run, run2, goal, att, iid, wf = (_hex("rnd", 8), _hex("run"), _hex("run"), _hex("goal"), _hex("att"),
                                          _hex("int"), _hex("wf"))
    q = log.append_event(rid, author_seat="user", kind="question", content="Wie weit ist der Export?", round_id=rnd)
    a = log.append_event(rid, author_seat="codex", kind="proposal", content="Fertig. 完成。", round_id=rnd,
                         target_seats=["user"],
                         metadata={"run_id": run, "projected_seqs": [q["seq"]], "goal_id": goal})
    t0 = time.time() - 100
    with log._write() as conn:
        conn.execute("INSERT INTO runs (run_id, room_id, round_id, mode, status, prompt_preview, seat_states_json, "
                     "dissent_json, created_at, completed_at, attempt_id, goal_id) VALUES (?, ?, ?, 'chat', "
                     "'completed', 'Wie weit', ?, '{}', ?, ?, ?, ?)",
                     (run, rid, rnd, json.dumps({"codex": {"status": "completed", "partial_event_id": a["event_id"]}}),
                      t0, t0 + 5, att, goal))
        conn.execute("INSERT INTO runs (run_id, room_id, mode, status, created_at, completed_at) "
                     "VALUES (?, ?, 'discuss', 'partial_error', ?, ?)", (run2, rid, t0 + 10, t0 + 12))
        conn.execute("INSERT INTO seat_items (run_id, seat_handle, kind, content, partial_event_id, checkpoint_seq, "
                     "snapshot_seq, created_at, updated_at) VALUES (?, 'codex', 'text', 'Fertig.', ?, 1, 2, ?, ?)",
                     (run, a["event_id"], t0 + 1, t0 + 2))
        conn.execute("INSERT INTO seat_items (run_id, seat_handle, kind, content, created_at, updated_at) "
                     "VALUES (?, 'codex', 'reasoning', 'denke', ?, ?)", (run, t0 + 1, t0 + 2))
        conn.execute("INSERT INTO goals (goal_id, room_id, seat_handle, provider, objective, status, "
                     "checkpoint_json, created_at, updated_at, completed_at, budget_tokens) VALUES (?, ?, 'codex', "
                     "'codex', 'Export bauen', 'completed', ?, ?, ?, ?, 5000)",
                     (goal, rid, json.dumps({"run_id": run, "seq": a["seq"]}), t0, t0 + 6, t0 + 6))
        conn.execute("INSERT INTO goal_attempts (attempt_id, goal_id, run_id, seat_handle, status, partial_event_id, "
                     "tokens_delta, started_at, ended_at) VALUES (?, ?, ?, 'codex', 'completed', ?, 42, ?, ?)",
                     (att, goal, run, a["event_id"], t0 + 1, t0 + 5))
        conn.execute("INSERT INTO pending_interactions (interaction_id, room_id, run_id, goal_id, seat_handle, kind, "
                     "payload_json, scope_json, status, response_json, created_at, resolved_at) VALUES (?, ?, ?, ?, "
                     "'codex', 'rewind_confirm', ?, '{}', 'resolved', '{\"decision\": \"approve\"}', ?, ?)",
                     (iid, rid, run, goal, json.dumps({"target_seq": q["seq"], "workflow_id": wf}), t0 + 3, t0 + 4))
        conn.execute("INSERT INTO workflows (workflow_id, room_id, kind, objective, status, steps_json, artifacts_json, "
                     "builder_seat, created_at, updated_at, driver_run_id) VALUES (?, ?, 'teamwork', 'Export', "
                     "'completed', ?, ?, 'codex', ?, ?, ?)",
                     (wf, rid, json.dumps([{"seat": "codex", "status": "completed", "run_id": run}]),
                      json.dumps({"handovers": {iid: {"target_seat": "claude"}}}), t0 + 2, t0 + 8, run))
    return rid


def _canonical(doc: Dict[str, Any]) -> Dict[str, Any]:
    """The document with ids replaced by their order of first appearance and `seq`s by their rank."""
    seq_rank = {seq: i + 1 for i, seq in enumerate(sorted(e["seq"] for e in doc["events"]))}
    names: Dict[str, str] = {}

    def walk(value: Any, key: str = "") -> Any:
        if isinstance(value, dict):
            return {walk(k): walk(v, k) for k, v in value.items()}
        if isinstance(value, list):
            return [walk(v, key) for v in value]
        if isinstance(value, str) and _ID_RE.match(value):
            return names.setdefault(value, f"<{value.split('_')[0]}{len(names)}>")
        if key in SEQ_KEYS and isinstance(value, int):
            return f"<seq{seq_rank[value]}>"
        return value

    body = {k: v for k, v in doc.items() if k != "exported_at"}
    body["room"] = {k: v for k, v in body["room"].items() if k != "updated_at"}
    return walk(json.loads(json.dumps(body, sort_keys=True)))


def _room_count(log: EventLog) -> int:
    with log._read() as conn:
        return conn.execute("SELECT COUNT(*) FROM rooms").fetchone()[0]


# --------------------------------------------------------------------------- export format and round trip


def test_export_is_versioned_stable_and_complete(log, tmp_path):
    rid = _populate(log, tmp_path)
    text, counts = export_room(log, rid)
    doc = json.loads(text)
    assert set(doc) == room_io.TOP_LEVEL_KEYS
    assert (doc["format"], doc["schema_version"]) == (FORMAT, SCHEMA_VERSION)
    assert counts == {"events": 2, "runs": 2, "seat_items": 2, "goals": 1, "goal_attempts": 1, "interactions": 1,
                      "workflows": 1, "bytes": len(text.encode("utf-8"))}
    assert [e["kind"] for e in doc["events"]] == ["question", "proposal"]
    assert [r["status"] for r in doc["runs"]] == ["completed", "partial_error"]
    assert doc["room"]["source_room_id"] == rid and doc["room"]["title"] == "Export Ä 你好"
    again, _ = export_room(log, rid)
    assert _canonical(json.loads(again)) == _canonical(doc)  # stable apart from `exported_at`
    assert text == json.dumps(doc, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


@pytest.mark.parametrize("cap", [0, 6, 20, 120])
def test_round_limit_survives_export_import(log, tmp_path, cap):
    rid = _populate(log, tmp_path)
    log.ensure_room(room_id=rid, auto_max_rounds=cap)
    text, _ = export_room(log, rid)
    restored = import_room(log, text)["room_id"]
    assert log.get_room(restored)["auto_max_rounds"] == cap


def test_export_import_round_trip_is_equal_modulo_ids(log, tmp_path):
    rid = _populate(log, tmp_path)
    text, _ = export_room(log, rid)
    imported = import_room(log, text)
    new_rid = imported["room_id"]
    assert new_rid != rid and imported["counts"]["events"] == 2
    copy, _ = export_room(log, new_rid)
    source_doc, copy_doc = json.loads(text), json.loads(copy)
    # The import quarantine drops the workspace and resets the MCP profile and mode. Everything else round-trips.
    assert (source_doc["room"]["workspace_path"], source_doc["room"]["mcp_profile"]) == (str(tmp_path.resolve()),
                                                                                         "full")
    assert (copy_doc["room"]["workspace_path"], copy_doc["room"]["mcp_profile"]) == ("", "lean")
    assert (source_doc["room"]["auto_mode"], copy_doc["room"]["auto_mode"]) == ("complete", "off")
    source_doc["room"].update(workspace_path="", mcp_profile="lean", auto_mode="off")
    assert _canonical(copy_doc) == _canonical(source_doc)
    # Every id is new, and the references inside JSON values follow their records.
    source_ids = set(re.findall(r'"((?:evt|run|rnd|goal|att|int|wf)_[0-9a-f]{8,10})"', text))
    assert source_ids and not source_ids & set(re.findall(r'"((?:evt|run|rnd|goal|att|int|wf)_[0-9a-f]{8,10})"', copy))
    events = copy_doc["events"]
    assert events[1]["metadata"]["projected_seqs"] == [events[0]["seq"]]
    assert events[1]["metadata"]["run_id"] == copy_doc["runs"][0]["run_id"]
    assert list(copy_doc["workflows"][0]["artifacts"]["handovers"]) == [copy_doc["interactions"][0]["interaction_id"]]
    assert copy_doc["interactions"][0]["payload"]["target_seq"] == events[0]["seq"]
    # The source room is untouched.
    source_counts, copy_counts = export_room(log, rid)[1], export_room(log, new_rid)[1]
    assert {k: v for k, v in source_counts.items() if k != "bytes"} == {
        k: v for k, v in copy_counts.items() if k != "bytes"}
    with log._read() as conn:
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        assert conn.execute("SELECT COUNT(*) FROM events WHERE room_id = ?", (rid,)).fetchone()[0] == 2


def test_import_never_overwrites_and_each_import_is_a_new_room(log, tmp_path):
    rid = _populate(log, tmp_path)
    text, _ = export_room(log, rid)
    before = _room_count(log)
    first, second = import_room(log, text)["room_id"], import_room(log, text)["room_id"]
    assert len({rid, first, second}) == 3 and _room_count(log) == before + 2
    log.delete_room(rid)
    assert import_room(log, text)["room_id"] not in (rid, first, second)


def test_imported_rooms_are_quarantined_and_live_states_settled(log, tmp_path):
    rid = _populate(log, tmp_path)
    doc = json.loads(export_room(log, rid)[0])
    doc["room"].update(default_access_mode="turbo", auto_mode="complete", extra_dirs=["/"], primary_writer="codex")
    doc["seats"][0]["access_mode"] = "full-access"
    doc["runs"][1]["status"] = "running"
    doc["goals"][0]["status"] = "active"
    doc["goal_attempts"][0]["status"] = "running"
    doc["interactions"][0]["status"] = "pending"
    doc["workflows"][0]["status"] = "running"
    new_rid = import_room(log, json.dumps(doc))["room_id"]
    room = log.get_room(new_rid)
    assert room["default_access_mode"] == "read-only" and room["auto_mode"] == "off"
    assert room["extra_dirs"] == [] and room["primary_writer"] == "" and room["worktree_enabled"] is False
    assert {s["access_mode"] for s in room["seat_configs"]} == {"read-only"}
    assert room["parent_room_id"] == ""
    copy = json.loads(export_room(log, new_rid)[0])
    assert [r["status"] for r in copy["runs"]] == ["completed", "interrupted"]
    assert copy["runs"][1]["completed_at"] is not None
    assert copy["goals"][0]["status"] == "paused"
    assert (copy["goal_attempts"][0]["status"], copy["goal_attempts"][0]["interrupt_reason"]) == ("interrupted",
                                                                                                    "imported")
    assert copy["interactions"][0]["status"] == "cancelled"
    assert copy["workflows"][0]["status"] == "paused"
    assert log.list_seat_sessions(new_rid) == {}


def test_imported_rooms_get_no_workspace_and_the_lean_mcp_profile(log, tmp_path):
    """A crafted document cannot point the new room at a directory of its choice or widen the MCP profile."""
    doc = json.loads(export_room(log, _populate(log, tmp_path))[0])
    target = tmp_path / "ssh-like"
    target.mkdir()
    doc["room"].update(workspace_path=str(target), mcp_profile="full")
    new_rid = import_room(log, json.dumps(doc))["room_id"]
    room = log.get_room(new_rid)
    assert (room["workspace_path"], room["mcp_profile"]) == ("", "lean")
    with log._read() as conn:
        stored = conn.execute("SELECT workspace_path, mcp_profile FROM rooms WHERE room_id = ?", (new_rid,)).fetchone()
    assert tuple(stored) == ("", "lean")
    # The room without a workspace is an ordinary room: the snapshot renders it and the user can pick one.
    orch = ConcileOrchestrator(event_log=log)
    assert orch.get_snapshot(new_rid)["room"]["workspace_path"] == ""
    log.ensure_room(room_id=new_rid, workspace_path=str(tmp_path), must_exist=True)
    assert log.get_room(new_rid)["workspace_path"] == str(tmp_path.resolve())


def test_exports_carry_no_secrets_or_provider_bindings(log, tmp_path):
    rid = _populate(log, tmp_path)
    with log._write() as conn:  # rows a pre-redaction writer stored raw
        conn.execute("INSERT INTO events (event_id, room_id, author_seat, kind, content, metadata_json, created_at) "
                     "VALUES (?, ?, 'user', 'question', ?, ?, ?)",
                     (_hex("evt"), rid, f"key {SECRET}", json.dumps({"api_key": "plain-value", "note": SECRET}),
                      time.time()))
        conn.execute("UPDATE goals SET objective = ?, external_thread_id = 'thread-secret-binding', "
                     "provider_goal_id = 'pgoal-binding' WHERE room_id = ?", (f"use {SECRET}", rid))
        conn.execute("INSERT INTO seat_sessions (room_id, seat_handle, external_thread_id, updated_at) "
                     "VALUES (?, 'codex', 'thread-session-binding', ?)", (rid, time.time()))
    text, _ = export_room(log, rid)
    for forbidden in (SECRET, "plain-value", "thread-secret-binding", "pgoal-binding", "thread-session-binding"):
        assert forbidden not in text
    assert "<REDACTED>" in text
    doc = json.loads(text)
    assert all(set(seat) <= {"handle", "label", "provider", "instance", "model", "effort", "access_mode",
                             "plan_mode", "profile", "enabled"} for seat in doc["seats"])
    new_rid = import_room(log, text)["room_id"]
    assert SECRET not in export_room(log, new_rid)[0]


def test_import_redacts_secrets_planted_in_a_document(log, tmp_path):
    doc = json.loads(export_room(log, _populate(log, tmp_path))[0])
    doc["events"][0]["content"] = f"planted {SECRET}"
    doc["goals"][0]["checkpoint"] = {"token": "raw-planted-value"}
    doc["seats"][0]["label"] = f"seat {SECRET}"
    new_rid = import_room(log, json.dumps(doc))["room_id"]
    with log._read() as conn:
        dump = json.dumps([list(r) for r in conn.execute(
            "SELECT content FROM events WHERE room_id = ? UNION ALL SELECT checkpoint_json FROM goals "
            "WHERE room_id = ? UNION ALL SELECT seat_configs_json FROM rooms WHERE room_id = ?",
            (new_rid, new_rid, new_rid))])
    assert SECRET not in dump and "raw-planted-value" not in dump


# --------------------------------------------------------------------------- refusals


def _valid_doc(log: EventLog, tmp_path: Path) -> Dict[str, Any]:
    return json.loads(export_room(log, _populate(log, tmp_path))[0])


def _mutations() -> List[Any]:
    def setter(path: List[Any], value: Any):
        def apply(doc):
            target = doc
            for part in path[:-1]:
                target = target[part]
            target[path[-1]] = value
        return apply

    def dropper(path: List[Any]):
        def apply(doc):
            target = doc
            for part in path[:-1]:
                target = target[part]
            del target[path[-1]]
        return apply

    return [
        ("room_io.format", setter(["format"], "other.room")),
        ("room_io.version", setter(["schema_version"], 2)),
        ("room_io.version", setter(["schema_version"], "1")),
        ("room_io.field_unknown", setter(["extra"], 1)),
        ("room_io.field_missing", dropper(["goals"])),
        ("room_io.field_unknown", setter(["events", 0, "external_thread_id"], "x")),
        ("room_io.field_missing", dropper(["events", 0, "content"])),
        ("room_io.field_value", setter(["events", 0, "kind"], "shell_command")),
        ("room_io.field_value", setter(["events", 0, "seq"], 0)),
        ("room_io.field_value", setter(["events", 0, "created_at"], "yesterday")),
        ("room_io.field_value", setter(["events", 0, "metadata"], [])),
        ("room_io.field_value", setter(["runs", 0, "run_id"], "../../etc")),
        ("room_io.field_value", setter(["runs", 0, "status"], "exploded")),
        ("room_io.field_value", setter(["room", "layout"], "grid")),
        ("room_io.field_value", setter(["room", "auto_max_rounds"], -1)),
        ("room_io.field_value", setter(["room", "auto_max_rounds"], 121)),
        ("room_io.field_value", setter(["room", "serial_writers"], 1)),
        ("room_io.field_value", setter(["seats"], {"codex": {}})),
        ("room_io.field_value", setter(["seats", 0, "model"], {"nested": True})),
        ("room_io.field_value", setter(["events"], {})),
        ("room_io.duplicate_id", lambda d: d["events"][1].update(event_id=d["events"][0]["event_id"])),
        ("room_io.duplicate_id", lambda d: d["events"][1].update(seq=d["events"][0]["seq"])),
        ("room_io.reference", setter(["seat_items", 0, "run_id"], "run_0000000000")),
        ("room_io.reference", setter(["goal_attempts", 0, "goal_id"], "goal_0000000000")),
    ]


@pytest.mark.parametrize("index", range(len(_mutations())))
def test_malformed_documents_are_refused_without_any_write(log, tmp_path, index):
    key, mutate = _mutations()[index]
    doc = _valid_doc(log, tmp_path)
    mutate(doc)
    before = _room_count(log)
    with pytest.raises(RoomDocumentError) as exc:
        import_room(log, json.dumps(doc))
    message = str(exc.value)
    assert message and "{" not in message, (key, message)
    assert _room_count(log) == before


@pytest.mark.parametrize("text", ["", "not json", "[]", "{\"format\": \"concile.room\"", "1e999",
                                  '{"format": "concile.room", "schema_version": NaN}', "[" * 100_000])
def test_non_json_and_foreign_texts_are_refused(log, text):
    with pytest.raises(RoomDocumentError):
        parse_document(text)


def test_oversized_documents_and_collections_are_refused(log, tmp_path, monkeypatch):
    rid = _populate(log, tmp_path)
    text, counts = export_room(log, rid)
    doc = json.loads(text)
    limit = counts["bytes"] - 40  # below the size of this room's export (`exported_at` varies by a few bytes)
    monkeypatch.setattr(room_io, "MAX_DOCUMENT_BYTES", limit)
    with pytest.raises(RoomDocumentError, match=str(limit)):
        import_room(log, text)
    with pytest.raises(RoomDocumentError, match=str(limit)):
        export_room(log, rid)
    monkeypatch.undo()
    monkeypatch.setattr(room_io, "MAX_RECORDS", {**room_io.MAX_RECORDS, "events": 1})
    with pytest.raises(RoomDocumentError, match="events"):
        import_room(log, text)
    with pytest.raises(RoomDocumentError, match="events"):
        export_room(log, rid)
    doc["events"][0]["content"] = "x" * (room_io.MAX_TEXT_CHARS + 1)
    monkeypatch.undo()
    # Conversation sources can exceed the display limit within the document limit.
    import_room(log, json.dumps(doc))
    doc["events"][0]["content"] = 23
    with pytest.raises(RoomDocumentError, match=r"events\[0\]\.content"):
        import_room(log, json.dumps(doc))


def test_a_failing_import_rolls_back_completely(log, tmp_path):
    text, _ = export_room(log, _populate(log, tmp_path))
    with log._read() as conn:
        before = {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                  for t in ("rooms", "events", "runs", "seat_items", "goals", "goal_attempts", "pending_interactions",
                            "workflows", "events_fts")}

    def boom(_room_id: str) -> None:
        raise RuntimeError("disk full")

    with pytest.raises(RuntimeError, match="disk full"):
        import_room(log, text, on_inserted=boom)
    with log._read() as conn:
        after = {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in before}
    assert after == before


def test_export_respects_the_delete_barrier(log, tmp_path):
    rid = _populate(log, tmp_path)
    orch = ConcileOrchestrator(event_log=log)
    effect_id = orch.effects.open_barrier(rid)
    with pytest.raises(RoomDeletionRejected):
        export_room(log, rid)
    orch.effects.lift_barrier(rid, effect_id)
    assert export_room(log, rid)[1]["events"] == 2


# --------------------------------------------------------------------------- dispatch


def _call(srv, arguments: dict) -> dict:
    reply = srv.handle_rpc({"jsonrpc": "2.0", "id": 9, "method": "tools/call",
                            "params": {"name": "concile_app_dispatch", "arguments": arguments}})
    return reply["result"]


def test_export_and_import_dispatch_actions(log, tmp_path):
    rid = _populate(log, tmp_path)
    srv = concile_server.ConcileServer(ConcileOrchestrator(event_log=log))
    exported = _call(srv, {"action": "export_room", "room_id": rid, "client_request_id": "req_5a_export"})
    data = exported["structuredContent"]
    assert not exported.get("isError") and data["filename"] == f"concile-room-{rid}.json"
    assert data["counts"]["events"] == 2 and json.loads(data["document"])["format"] == FORMAT
    receipt = srv.orch.ledger.get_request("req_5a_export", scope_room_id=rid)
    assert receipt["status"] == "completed" and "document" not in json.dumps(receipt["result"])
    imported = _call(srv, {"action": "import_room", "document": data["document"], "client_request_id": "req_5a_imp"})
    new_rid = imported["structuredContent"]["room"]["room_id"]
    assert new_rid != rid and imported["structuredContent"]["imported"]["events"] == 2
    again = _call(srv, {"action": "import_room", "document": data["document"], "client_request_id": "req_5a_imp"})
    assert again["structuredContent"]["deduplicated"] is True  # a retried request creates no second room
    refused = _call(srv, {"action": "import_room", "document": "{}", "client_request_id": "req_5a_bad"})
    assert refused["isError"] is True
    assert srv.orch.ledger.get_request("req_5a_bad", scope_room_id=GLOBAL_REQUEST_SCOPE)["status"] == "failed"
    missing = _call(srv, {"action": "export_room", "room_id": "room_deadbeef"})
    assert missing["isError"] is True
    srv.set_draining(True)
    try:
        assert not _call(srv, {"action": "export_room", "room_id": rid}).get("isError")
        assert _call(srv, {"action": "import_room", "document": data["document"]})["isError"] is True
    finally:
        srv.set_draining(False)


# --------------------------------------------------------------------------- chunked export (plan task 5E)


def _download(fetch, chunk_bytes: int) -> bytes:
    """Client-side assembly as the UI does it: pin `exported_at`, join bytes, require one hash, verify it."""
    first = fetch(0, chunk_bytes, None)
    parts, sha, total = [base64.b64decode(first["chunk_base64"])], first["sha256"], first["total_bytes"]
    offset = first["next_offset"]
    while offset is not None:
        chunk = fetch(offset, chunk_bytes, first["exported_at"])
        assert (chunk["sha256"], chunk["total_bytes"], chunk["byte_offset"]) == (sha, total, offset)
        parts.append(base64.b64decode(chunk["chunk_base64"]))
        offset = chunk["next_offset"]
    raw = b"".join(parts)
    assert len(raw) == total and hashlib.sha256(raw).hexdigest() == sha
    return raw


def test_chunked_export_round_trip_across_chunk_boundaries(log, tmp_path):
    rid = _populate(log, tmp_path)
    # Multi-byte text so that chunk boundaries fall inside UTF-8 sequences (3-byte CJK, 4-byte emoji).
    for i in range(40):
        log.append_event(rid, author_seat="codex", kind="proposal", content=f"{i} 你好世界 🧪 " * 900)
    whole, _ = export_room(log, rid, exported_at=1234.5)
    raw = whole.encode("utf-8")
    assert len(raw) > 3 * MIN_CHUNK_BYTES

    def fetch(offset, size, stamp):
        return export_room_chunk(log, rid, byte_offset=offset, chunk_bytes=size,
                                 exported_at=1234.5 if stamp is None else stamp)

    for size in (MIN_CHUNK_BYTES, MIN_CHUNK_BYTES + 1, MAX_CHUNK_BYTES):
        assert _download(fetch, size) == raw
    split = [o for o in range(MIN_CHUNK_BYTES, len(raw), MIN_CHUNK_BYTES) if (raw[o] & 0xC0) == 0x80]
    assert split, "no chunk boundary fell inside a multi-byte character"
    imported = import_room(log, _download(fetch, MIN_CHUNK_BYTES).decode("utf-8"))
    assert imported["counts"]["events"] == 42
    first = export_room_chunk(log, rid)  # without a pin, the first chunk names the stamp the next ones reuse
    again = export_room_chunk(log, rid, byte_offset=first["next_offset"], exported_at=first["exported_at"])
    assert again["sha256"] == first["sha256"] and again["byte_offset"] == first["chunk_length"]


def test_chunked_export_detects_a_room_change_and_refuses_bad_offsets(log, tmp_path):
    rid = _populate(log, tmp_path)
    first = export_room_chunk(log, rid, chunk_bytes=MIN_CHUNK_BYTES)
    log.append_event(rid, author_seat="user", kind="question", content="changed between two chunks")
    later = export_room_chunk(log, rid, exported_at=first["exported_at"])
    assert later["sha256"] != first["sha256"]  # the client compares hashes and refuses to assemble
    with pytest.raises(RoomDocumentError):
        export_room_chunk(log, rid, byte_offset=later["total_bytes"], exported_at=first["exported_at"])
    with pytest.raises(RoomDocumentError):
        export_room_chunk(log, rid, byte_offset=-1)


def test_export_room_chunk_dispatch_action(log, tmp_path):
    rid = _populate(log, tmp_path)
    log.append_event(rid, author_seat="codex", kind="proposal", content="x" * (3 * MIN_CHUNK_BYTES))
    srv = concile_server.ConcileServer(ConcileOrchestrator(event_log=log))

    def fetch(offset, size, stamp):
        args = {"action": "export_room_chunk", "room_id": rid, "byte_offset": offset, "chunk_bytes": size}
        if stamp is not None:
            args["exported_at"] = stamp
        reply = _call(srv, args)
        assert not reply.get("isError"), reply
        # The base64 chunk is sent unredacted (`pre_redacted`) and stays far below the 1 MiB result cap.
        assert len(json.dumps(reply)) < 1024 * 1024
        return reply["structuredContent"]

    raw = _download(fetch, MIN_CHUNK_BYTES)
    assert json.loads(raw.decode("utf-8"))["format"] == FORMAT
    receipt_args = {"action": "export_room_chunk", "room_id": rid, "client_request_id": "req_5e_chunk"}
    _call(srv, receipt_args)
    receipt = srv.orch.ledger.get_request("req_5e_chunk", scope_room_id=rid)
    assert receipt["status"] == "completed" and "chunk_base64" not in json.dumps(receipt["result"])
    for bad in ({"chunk_bytes": MIN_CHUNK_BYTES - 1}, {"chunk_bytes": MAX_CHUNK_BYTES + 1}, {"byte_offset": -1},
                {"exported_at": -1.0}, {"byte_offset": 2 * len(raw)}):
        refused = _call(srv, {"action": "export_room_chunk", "room_id": rid, **bad})
        assert refused["isError"] is True, bad


def test_export_document_is_redacted_field_by_field_and_both_export_paths_agree(log, tmp_path, monkeypatch):
    """Every string of the document is redacted where it is built (not only `text`/`json:*` fields), so the
    `pre_redacted` base64 chunks and the single-reply export deliver the same, redacted bytes."""
    raw = "Hunter2Hunter2"
    workspace = tmp_path / f"proj_password={raw}"
    workspace.mkdir()
    rid = log.create_room(title="t", workspace_path=str(workspace), default_access_mode="read-only")["room_id"]
    assert raw in log.get_room(rid)["workspace_path"]  # stored as the user chose it
    log.append_event(rid, author_seat="user", kind="question", content="x" * (2 * MIN_CHUNK_BYTES))
    text, _ = export_room(log, rid, exported_at=1234.5)
    assert raw not in text and "<REDACTED>" in json.loads(text)["room"]["workspace_path"]
    doc = json.loads(text)
    assert room_io.redact_nested(doc) == doc  # nothing left for egress redaction to change

    monkeypatch.setattr(room_io, "time", type("FixedClock", (), {"time": staticmethod(lambda: 1234.5),
                                                                  "monotonic": staticmethod(time.monotonic)}))
    srv = concile_server.ConcileServer(ConcileOrchestrator(event_log=log))
    single = _call(srv, {"action": "export_room", "room_id": rid})["structuredContent"]["document"].encode("utf-8")

    def fetch(offset, size, stamp):
        args = {"action": "export_room_chunk", "room_id": rid, "byte_offset": offset, "chunk_bytes": size}
        if stamp is not None:
            args["exported_at"] = stamp
        return _call(srv, args)["structuredContent"]

    assert _download(fetch, MIN_CHUNK_BYTES) == single == text.encode("utf-8")


def test_team_template_export_omits_history_and_paths_and_imports_quarantined(log, tmp_path):
    """`include_history=False` exports a reusable team template (seats + room layout/settings, zero history,
    zero local machine paths) that imports cleanly through the same quarantined `import_room` path."""
    rid = _populate(log, tmp_path)
    log.ensure_room(
        room_id=rid,
        default_access_mode="turbo",
        auto_mode="complete",
        seat_configs=[
            {"handle": "codex", "label": "Astra", "provider": "codex", "model": "gpt-6.3-astra",
             "effort": "high", "access_mode": "full-access", "enabled": True},
            {"handle": "claude", "label": "Opus", "provider": "claude", "model": "opus",
             "effort": "max", "access_mode": "turbo", "enabled": True},
        ],
    )
    with log._write() as conn:
        conn.execute("UPDATE rooms SET extra_dirs_json = ?, primary_writer = 'codex' WHERE room_id = ?",
                     (json.dumps([str(tmp_path)]), rid))
    text, counts = export_room(log, rid, exported_at=1234.5, include_history=False)
    doc = json.loads(text)
    assert set(doc) == room_io.TOP_LEVEL_KEYS
    assert (doc["format"], doc["schema_version"]) == (FORMAT, SCHEMA_VERSION)
    assert all(doc[c.name] == [] for c in room_io.COLLECTIONS)
    assert all(counts[c.name] == 0 for c in room_io.COLLECTIONS)
    assert doc["room"]["workspace_path"] == ""
    assert doc["room"]["extra_dirs"] == []
    assert doc["room"]["primary_writer"] == ""
    assert str(tmp_path) not in text
    assert [s["handle"] for s in doc["seats"]] == ["codex", "claude"]
    assert [(s["model"], s["effort"], s["label"]) for s in doc["seats"]] == [
        ("gpt-6.3-astra", "high", "Astra"),
        ("opus", "max", "Opus"),
    ]

    # Single-reply and chunked dispatch paths produce the same bytes and use the `concile-team-*` filename.
    srv = concile_server.ConcileServer(ConcileOrchestrator(event_log=log))
    single_reply = _call(srv, {"action": "export_room", "room_id": rid, "include_history": False})
    assert not single_reply.get("isError"), single_reply
    single_sc = single_reply["structuredContent"]
    assert single_sc["filename"] == f"concile-team-{rid}.json"
    assert json.loads(single_sc["document"])["events"] == []

    chunk_reply = _call(srv, {"action": "export_room_chunk", "room_id": rid, "include_history": False})
    assert not chunk_reply.get("isError"), chunk_reply
    chunk_sc = chunk_reply["structuredContent"]
    assert chunk_sc["filename"] == f"concile-team-{rid}.json"
    assert chunk_sc["next_offset"] is None
    chunk_doc = json.loads(base64.b64decode(chunk_sc["chunk_base64"]).decode("utf-8"))
    assert chunk_doc["events"] == [] and chunk_doc["room"]["workspace_path"] == ""

    # Importing the template creates a fresh quarantined room with the team's seats and zero history.
    imported = import_room(log, text)
    new_rid = imported["room_id"]
    assert new_rid != rid and all(v == 0 for v in imported["counts"].values())
    new_room = log.get_room(new_rid)
    assert (new_room["workspace_path"], new_room["mcp_profile"], new_room["default_access_mode"],
            new_room["auto_mode"], new_room["worktree_enabled"]) == ("", "lean", "read-only", "off", False)
    assert {s["access_mode"] for s in new_room["seat_configs"]} == {"read-only"}
    assert [(s["handle"], s["model"], s["effort"]) for s in new_room["seat_configs"]] == [
        ("codex", "gpt-6.3-astra", "high"),
        ("claude", "opus", "max"),
    ]
    assert log.list_events(new_rid) == []
