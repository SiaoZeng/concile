"""Drafts are not obligations. Releasing an already delivered section needs a fresh request."""
import json
from contextlib import closing

import pytest

from concile.event_log import EventLog
from concile.ledger_work import WorkItemError
from concile.work_protocol import record_reply
from concile.work_panel import read_panel

SEATS = ["codex", "antigravity"]
EARLY = ('CONCILE_WORK {"kind":"request","to":"@antigravity","summary":"Check previous output","reference":"v1"}\n'
         '[CONCILE_STATUS status=handoff to=@antigravity reason="verify previous output"]')
FINAL = 'More information.\n[CONCILE_STATUS status=handoff to=@antigravity reason="check both outputs"]'


@pytest.fixture
def board(tmp_path):
    with closing(EventLog(tmp_path / "drafts.db")) as log:
        yield log, log.create_room(workspace_path=str(tmp_path))["room_id"]


def _record(board, *, final=FINAL):
    log, rid = board
    text = EARLY + "\n" + final
    event = log.append_event(rid, author_seat="codex", kind="proposal", content=text, metadata={"run_id": "run_source"})
    last, = record_reply(log, rid, "codex", SEATS, event, {}, autopilot=True, reply=text)
    draft, = [r for r in log.list_work_items(rid) if r["state"] == "draft"]
    return draft, last


def _receipt(board, last, seat="antigravity", **fields):
    log, rid = board
    metadata = {"run_id": "run_receipt", "delivered_seqs": [last["origin_seq"]],
                "work_projection": {last["item_id"]: 1}, **fields}
    return log.append_event(rid, author_seat=seat, kind="critique", content="Checked", metadata=metadata)


def _complete(board, last):
    log, rid = board
    log.transition_work_item(rid, last["item_id"], revision=1, state="completed", actor_seat="antigravity", detail="Verified")


def test_source_seen_after_final_request_closes_keeps_draft_but_prevents_stale_release(board):
    log, rid = board
    draft, last = _record(board)
    receipt = _receipt(board, last)
    assert "pending" in log.get_work_item(rid, draft["item_id"])["allowed_next"]
    _complete(board, last)
    assert not log.has_open_obligations(rid)
    assert read_panel(log, rid, 0, [])["work_open"] == 0
    assert read_panel(log, rid, 0, [])["work_items"][0]["allowed_next"] == []
    assert "cancelled" in log.get_work_item(rid, draft["item_id"])["allowed_next"]
    for item in [log.get_work_item(rid, draft["item_id"]), log.list_work_items(rid)[0],
                 read_panel(log, rid, 0, [])["work_items"][0]]:
        assert item["state"] == "draft" and item["draft_seen_seq"] == receipt["seq"]
        assert "pending" not in item["allowed_next"]
    with pytest.raises(WorkItemError):
        log.transition_work_item(rid, draft["item_id"], revision=1, state="pending")
    assert not log.work_inbox(rid, "antigravity")
    log.transition_work_item(rid, draft["item_id"], revision=1, state="cancelled")
    assert not log.has_open_obligations(rid)
    new = log.put_work_item(rid, kind="request", origin="ui:2", source="user", target="antigravity",
                            summary=draft["summary"], reference=draft["reference"])
    assert new["state"] == "pending"


@pytest.mark.parametrize("case", ["wrong_seat", "wrong_room", "other_item", "partial", "bad_seq", "incomplete",
                                  "sidecar", "different_request", "other_event", "missing"])
def test_no_retirement_from_text_matching_partial_delivery_or_unrelated_activity(board, case):
    log, rid = board
    final = FINAL
    if case == "different_request":
        final = 'CONCILE_WORK {"kind":"request","to":"@antigravity","summary":"Review appendix"}\n' + FINAL.splitlines()[-1]
    draft, last = _record(board, final=final)
    if case == "wrong_room":
        _receipt((log, log.create_room()["room_id"]), last)
    elif case != "missing":
        fields = {"wrong_seat": {"seat": "codex"}, "other_item": {"work_projection": {"another": 1}},
                  "partial": {"delivered_seqs": [], "delivered_ranges": [{"seq": last["origin_seq"]}]},
                  "bad_seq": {"delivered_seqs": [True]}, "incomplete": {"incomplete": True},
                  "sidecar": {"btw_sidecar": True}, "other_event": {"delivered_seqs": [last["origin_seq"] + 1]}}
        _receipt(board, last, **fields.get(case, {}))
    _complete(board, last)
    row = read_panel(log, rid, 0, [])["work_items"][0]
    assert "draft_seen_seq" not in row and "pending" in row["allowed_next"]
    assert log.transition_work_item(rid, draft["item_id"], state="pending", revision=1)["state"] == "pending"


def test_receipt_outside_page_and_after_reopen(board):
    log, rid = board
    draft, last = _record(board)
    receipt = _receipt(board, last)
    _complete(board, last)
    for n in range(100):
        log.put_work_item(rid, kind="request", source="user", target="codex", summary="Check", origin=f"ui:{n}")
    with closing(EventLog(log.db_path)) as reopened:
        panel = read_panel(reopened, rid, 1, [])
        assert panel["work_open"] == read_panel(reopened, rid, 0, [])["work_open"] == 100
        row = next(i for i in panel["work_items"] if i["item_id"] == draft["item_id"])
        assert row["draft_seen_seq"] == receipt["seq"] and "pending" not in row["allowed_next"]


def test_review_round_reports_only_successful_state_changes_and_new_review_evidence(board):
    log, rid = board
    job = log.put_work_item(rid, kind="job", source="codex", target="codex", state="running",
                            summary="Export", reference="v1", origin="job")
    for rev, state, detail, expected in [(1, "running", "More progress", []), (2, "waiting", "Queued", [job["item_id"]]),
                                         (3, "review", "Ready", [job["item_id"]]), (4, "review", "Ready", []),
                                         (4, "review", "Verified", [job["item_id"]]), (5, "completed", "Done", [])]:
        text = "CONCILE_WORK " + json.dumps(dict(item_id=job["item_id"], revision=rev, state=state, detail=detail))
        text += "\n[CONCILE_STATUS status=done]"
        event = log.append_event(rid, author_seat="codex", kind="proposal", content=text, metadata={"run_id": "r"})
        changed = []
        assert not record_reply(log, rid, "codex", SEATS, event, {job["item_id"]: rev}, autopilot=False,
                                reply=text, changed_jobs=changed)
        assert changed == expected
