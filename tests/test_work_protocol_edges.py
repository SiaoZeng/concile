"""One user-visible request per action, and no authority from examples or stale previews."""
import json
from contextlib import closing
from types import SimpleNamespace

import pytest

from concile.autopilot import parse_seat_signal
from concile.event_log import EventLog
from concile.ledger_work import WorkItemError
from concile.turns.peer import requests_from
from concile.work_protocol import confirm_draft, directions, drafts, record_reply, work_context

SEATS = ["codex", "antigravity"]
MARKER = '[CONCILE_STATUS status=handoff to=@antigravity reason="Review now"]'
REPORT = 'CONCILE_WORK {"kind":"request","to":"@antigravity","summary":"Verify output","reference":"v1"}'
DONE = '[CONCILE_STATUS status=done]'


@pytest.fixture
def board(tmp_path):
    with closing(EventLog(tmp_path / "edge.db")) as log:
        room = log.create_room(workspace_path=str(tmp_path))
        yield log, room


def _record(board, text, run="run_first"):
    log, room = board
    rid = room["room_id"]
    event = log.append_event(rid, kind="proposal", author_seat="codex", content=text, metadata={"run_id": run})
    items = record_reply(log, rid, "codex", SEATS, event, {}, autopilot=True, reply=text)
    result = dict(ok=True, event=event, handle="codex", text=text, work_items=items)
    return items, requests_from(result, {"antigravity": "run_peer"}, SEATS)


@pytest.mark.parametrize("second", [False, True])
def test_structured_request_and_handoff_share_identity_but_keep_independent_requests(board, second):
    reports = [REPORT]
    if second:
        reports.append(REPORT.replace("v1", "v2"))
    items, peers = _record(board, "\n".join(reports + [MARKER]))
    assert len(items) == len(peers) == len(reports)
    assert {i["reference"] for i in items} == ({"v1", "v2"} if second else {"v1"})
    assert {p.item_id for p in peers} == {i["item_id"] for i in items}
    assert all("Verify output" in p.text for p in peers)


@pytest.mark.parametrize("prefix", ["    ", "\t", "  \t"])
def test_indented_report_never_becomes_a_job_after_storage(board, prefix):
    text = prefix + 'CONCILE_WORK {"kind":"job","summary":"test","reference":"example"}\n' + DONE
    assert _record(board, text) == ([], [])
    assert not board[0].list_work_items(board[1]["room_id"])


@pytest.mark.parametrize("prefix", ["~~~~\n~~~\n", "~~~~\n~~~~suffix\n", "````py\n```\n", "    ", " \t"])
def test_example_cannot_schedule_or_interrupt(board, prefix):
    text = prefix + MARKER
    assert _record(board, text) == ([], [])
    signal = parse_seat_signal(text, handle="codex", enabled_handles=SEATS, mode="chat")
    assert not signal["explicit"] and not signal["to"]
    assert not directions(text, "run_1", "codex", SEATS)


def test_real_report_after_longer_closing_fence_is_visible(board):
    text = "~~~~sample\n~~~\n" + MARKER + "\n~~~~~\n" + REPORT + "\n" + DONE
    items, _ = _record(board, text)
    assert len(items) == len(board[0].list_work_items(board[1]["room_id"])) == 1


def test_omitted_opening_fence_cannot_activate_clipped_example(board):
    text = "x" * 61000 + "\n~~~~\n" + "y" * 61000 + "\n" + REPORT + "\n" + MARKER
    signal = parse_seat_signal(text, handle="codex", enabled_handles=SEATS, mode="chat")
    assert not directions(text, "run_1", "codex", SEATS)
    assert not signal["explicit"] and not signal["to"]


def _preview(board, text):
    log, room = board
    rid = room["room_id"]
    run = log.create_run(room_id=rid, round_id="round_preview", mode="chat", seat_configs=room["seat_configs"],
                         prompt_preview="preview")["run_id"]
    log.coalescer.update_seat(run, "codex", {"status": "streaming", "partial_text": text})
    preview, = drafts(log.list_runs(rid), SEATS, [])
    calls = []
    orch = SimpleNamespace(log=log, autopilot=SimpleNamespace(notify_confirmed_work=lambda *args: calls.append(args)))
    return orch, run, preview["draft_id"], calls


@pytest.mark.parametrize("action", ["cancel", "cancel-seat", "finish", "replace"])
def test_preview_changes_between_read_and_insertion(board, monkeypatch, action):
    log, room = board
    rid = room["room_id"]
    orch, run, draft_id, calls = _preview(board, MARKER)
    put = log.put_work_item

    def change_before_insert(*args, **kwargs):
        if action == "finish":
            log.finish_run(run, status="completed")
        elif action == "replace":
            log.coalescer.update_seat(run, "codex", {"partial_text": "Changed\n" + MARKER})
        else:
            log.request_cancel(rid, seat_handles=["codex"] if action == "cancel-seat" else None)
        return put(*args, **kwargs)

    monkeypatch.setattr(log, "put_work_item", change_before_insert)
    with pytest.raises(WorkItemError):
        confirm_draft(orch, room, draft_id)
    assert not calls and not log.list_work_items(rid)
    if action.startswith("cancel"):
        assert not drafts(log.list_runs(rid), SEATS, [])


@pytest.mark.parametrize("report", ["Review this", REPORT])
def test_preview_and_trimmed_commit_are_one_request(board, report):
    log, room = board
    text = "\n\n" + report + "\n" + MARKER
    orch, run, draft_id, calls = _preview(board, text)
    confirm_draft(orch, room, draft_id)
    items, _ = _record(board, text.lstrip(), run)
    saved, = log.list_work_items(room["room_id"])
    assert len(calls) == 1 and saved["origin"] == draft_id
    assert len(items) == 1 and items[0]["item_id"] == saved["item_id"]


def _request(board, origin, **overrides):
    fields = dict(kind="request", source="codex", target="antigravity", summary="Review", origin=origin)
    return board[0].put_work_item(board[1]["room_id"], **dict(fields, **overrides))["item_id"]


def test_blocked_items_do_not_displace_decisions_and_requests(board):
    log, room = board
    decision = _request(board, "d1", kind="decision", target="user", reference="v1")
    request = _request(board, "r1")
    for i in range(501):
        _request(board, "b" + str(i), depends_on=decision)
    result = work_context(log, room["room_id"], "antigravity")
    assert result["revisions"] == {request: 1, decision: 1}


def test_ready_backlog_projects_together_without_forging_delivery(board):
    log, room = board
    rid = room["room_id"]
    ready = {_request(board, f"r{i}") for i in range(16)}
    result = work_context(log, rid, "antigravity")
    assert set(result["revisions"]) == ready
    assert all(log.get_work_item(rid, i)["state"] == "pending" for i in ready)


def test_escaped_decision_is_projected_fully_and_read_only(board):
    log, room = board
    rid = room["room_id"]
    decision = _request(board, "d1", kind="decision", target="user", reference="v1", summary="\x01" * 2000)
    request = _request(board, "r1")
    result = work_context(log, rid, "antigravity")
    assert result["revisions"] == {request: 1, decision: 1}
    line = next(line for line in result["text"].splitlines() if decision in line)
    assert r"\u0001" * 2000 in line and '"allowed_next":[]' in line


def test_long_structured_request_is_forwarded_once_with_exact_fields(board):
    summary = "  begin\r\n" + "x" * 4100 + "\tconstraint\n" + "y" * 4100 + "\n"
    ref = "  reference/" * 70
    report = dict(kind="request", to="@antigravity", summary=summary, reference=ref)
    items, peers = _record(board, "CONCILE_WORK " + json.dumps(report) + "\n" + MARKER)
    item, = items
    peer, = peers
    assert item["summary"] == summary and item["reference"] == ref
    assert peer.item_id == item["item_id"] and summary in peer.text and ref in peer.text


def test_cropped_stream_cannot_authorize_incomplete_draft():
    from concile.work_markers import drafts
    from concile.reply_text import keep_ends

    seat = {"status": "streaming", "partial_text": keep_ends("Start" * 130 + "\n" + MARKER, 400)}
    runs = [{"run_id": "run_large", "status": "running", "seat_states": {"codex": seat}}]
    assert drafts(runs, SEATS, []) == []
    seat["partial_text"] = MARKER
    assert drafts(runs, SEATS, [])
