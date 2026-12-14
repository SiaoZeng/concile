"""Observe a running attempt without merging, closing or launching anything."""
from contextlib import closing

import pytest

from concile.event_log import EventLog
from concile.ledger_work import WorkItemError
from concile.work_panel import read_panel
from concile.work_protocol import record_reply, work_context


@pytest.fixture
def board(tmp_path):
    with closing(EventLog(tmp_path / "work.db")) as log:
        yield log, log.create_room()["room_id"]


def job(board, key, ref, state="running"):
    log, rid = board
    return log.put_work_item(rid, kind="job", source="codex", target="codex", origin=key,
                             summary="Shared name", reference=ref, state=state)


@pytest.mark.parametrize("left,right,reason", [
    ("farm:/shots/A 9/output.log", "FARM:pid-752:/shots/A 9/output.log", "location"),
    ("https://build.example/jobs/8?rev=3", "https://build.example/jobs/8?rev=3", "reference"),
    ("studio:export-46", "studio:export-46", "reference"),
    ("farm:pid-1:/a/b", "farm:pid-2:/a/b", None),
    ("farm:/a/b", "farm:/A/b", None),
    ("farm:/a/b", "other:/a/b", None),
    ("farm:pid-33", "farm:pid-33", None),
    ("pid:33", "pid:33", None),
    ("", "", None), ("v2", "v2", None), ("7723", "7723", None),
    ("render:<REDACTED>", "render:<REDACTED>", None),
    ("https://build.example/jobs/8?rev=3", "https://build.example/jobs/8?rev=4", None),
])
def test_reference_hints_are_advisory(board, left, right, reason):
    log, rid = board
    a = job(board, "a", left)
    b = job(board, "b", right, "waiting")
    rows = read_panel(log, rid, 0, [])["work_items"]
    for row, other in zip(rows, [a, b]):
        assert row.get("match_reason") == reason
        assert row.get("match_id") == (other["item_id"] if reason else None)
    assert log.work_blockers(rid)["job"] == 2
    assert log.get_work_item(rid, a["item_id"]) == a
    assert not log.list_runs(rid)


def test_hints_cross_pages_but_not_rooms_or_terminal_states(board):
    log, rid = board
    ref = "cloud:render-204"
    older = job(board, "first", ref)
    for i in range(100):
        job(board, f"other{i}", "")
    latest = job(board, "second", ref)
    job((log, log.create_room()["room_id"]), "third", ref)
    log.put_work_item(rid, kind="request", source="user", target="codex", origin="r", summary="same", reference=ref)
    assert read_panel(log, rid, 0, [])["work_items"][0]["match_id"] == older["item_id"]
    assert read_panel(log, rid, 1, [])["work_items"][1]["match_id"] == latest["item_id"]
    log.transition_work_item(rid, latest["item_id"], revision=1, state="failed")
    assert not any("match_id" in row for row in read_panel(log, rid, 1, [])["work_items"])


@pytest.mark.parametrize("state", ["running", "waiting"])
def test_observation_needs_new_evidence_preserves_state_and_rejects_stale_version(board, state):
    log, rid = board
    a = job(board, "a", "queue:export-34", state)
    iid = a["item_id"]
    with pytest.raises(WorkItemError):
        log.transition_work_item(rid, iid, revision=1, state=state, detail=" ")
    refreshed = log.transition_work_item(rid, iid, revision=1, state=state, detail="Frame 34")
    assert refreshed["state"] == state and refreshed["revision"] == 2
    for revision, detail in [(1, "Frame 35"), (2, " Frame 34 ")]:
        with pytest.raises(WorkItemError):
            log.transition_work_item(rid, iid, revision=revision, state=state, detail=detail)
    ctx = work_context(log, rid, "codex")
    assert "recorded_at_utc" in ctx["text"]
    text = ('CONCILE_WORK {"item_id":"' + iid + '","revision":2,"state":"' + state +
            '","detail":"Frame 36"}\n[CONCILE_STATUS status=done]')
    event = log.append_event(rid, kind="proposal", author_seat="codex", content=text, metadata={"run_id": "run1"})
    record_reply(log, rid, "codex", ["codex"], event, ctx["revisions"], autopilot=True, reply=text)
    assert log.get_work_item(rid, iid)["detail"] == "Frame 36"
    assert log.work_blockers(rid)["job"] == 1


def test_bare_location_cannot_bridge_different_pid_annotations(board):
    log, rid = board
    for key, ref in [("a", "farm:pid-121:/x"), ("b", "farm:/x"), ("c", "farm:pid-122:/x")]:
        job(board, key, ref)
    assert all("match_id" not in row for row in read_panel(log, rid, 0, [])["work_items"])
