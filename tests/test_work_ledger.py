"""Run-independent coordination records, ownership, durable CAS and rewind boundaries."""

from __future__ import annotations

import secrets
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from threading import Barrier

import pytest

from concile import db_schema
from concile.event_log import EventLog


@pytest.fixture
def board(tmp_path):
    with closing(EventLog(tmp_path / "board.db")) as log:
        rid = log.create_room(workspace_path=str(tmp_path))["room_id"]
        yield log, rid


def _request(log, rid, **overrides):
    fields = dict(kind="request", source="codex", target="antigravity", summary="Check v1", origin="client1")
    return log.put_work_item(rid, **{**fields, **overrides})


def _update(log, item, state, **options):
    return log.transition_work_item(item["room_id"], item["item_id"], revision=item["revision"], state=state, **options)


def test_work_v8_upgrade_backs_up_before_creating_empty_ledger(tmp_path, monkeypatch):
    db = tmp_path / "old.db"
    with monkeypatch.context() as patch:
        patch.setattr(db_schema, "MIGRATIONS", db_schema.MIGRATIONS[:8])
        with closing(EventLog(db)) as log:
            rid = log.create_room(workspace_path=str(tmp_path))["room_id"]
            log.append_event(rid, author_seat="user", content="Keep me", kind="question")
    upgrade = db_schema.migrate_database(db)
    assert upgrade.applied[0] == 9
    with closing(sqlite3.connect(upgrade.backup_path)) as old:
        assert old.execute("PRAGMA user_version").fetchone()[0] == 8
        assert old.execute("SELECT content FROM events").fetchone()[0] == "Keep me"
        assert old.execute("SELECT name FROM sqlite_master WHERE name='work_items'").fetchone() is None
    with closing(EventLog(db)) as log:
        assert log.list_work_items(rid) == []  # never infer work from old transcript text
        assert log.list_events(rid)[0]["content"] == "Keep me"
        with log._read() as conn:
            assert not conn.execute("PRAGMA foreign_key_check").fetchall()


def test_request_dedup_restart_and_redaction(tmp_path):
    from concile.ledger_work import WorkItemError

    db = tmp_path / "board.db"
    secret = secrets.token_hex(12)
    fields = dict(summary=f"Check version one. password={secret}", reference=f"v1?token={secret}")
    with closing(EventLog(db)) as log:
        rid = log.create_room(workspace_path=str(tmp_path))["room_id"]
        first = _request(log, rid, **fields)
        assert first["revision"] == 1 and secret not in str(first)
        assert "forwarded" not in first["allowed_next"]
        claimed = log.claim_work_forward(rid, first["item_id"], revision=first["revision"])
        assert claimed["state"] == "pending" and claimed["forward_claimed"]
    with closing(EventLog(db)) as log:
        assert _request(log, rid, **fields) == claimed
        with pytest.raises(WorkItemError):
            log.claim_work_forward(rid, first["item_id"], revision=claimed["revision"])
        with pytest.raises(WorkItemError):
            _request(log, rid, summary="Different task, same request id")
        forwarded = _update(log, claimed, "forwarded")
        assert forwarded["item_id"] == first["item_id"]
        acknowledged = _update(log, forwarded, "acknowledged")
        finished = _update(log, acknowledged, "completed", detail=f"Confirmed. password={secret}")
        assert not finished["allowed_next"] and secret not in str(finished)
        with pytest.raises(WorkItemError):
            _update(log, first, "running")
        with pytest.raises(WorkItemError):
            _update(log, finished, "pending")
        assert log.list_work_items(rid, include_closed=False) == []
        assert log.get_work_item(rid, first["item_id"]) == finished
        with log._read() as conn:
            assert secret not in str(tuple(conn.execute("SELECT * FROM work_items").fetchone()))


def test_decision_blocks_until_review_and_cross_room_access_fails_closed(board):
    from concile.ledger_work import WorkItemError

    log, rid = board
    other = log.create_room()["room_id"]
    choice = _request(log, rid, kind="decision", target="user", reference="v2")
    with pytest.raises(WorkItemError):
        _request(log, rid, kind="decision", target="codex", reference="v2", origin="bad")
    with pytest.raises(WorkItemError):
        _request(log, rid, kind="decision", target="user", origin="unversioned")
    with pytest.raises(WorkItemError):
        _update(log, choice, "completed")
    with pytest.raises(WorkItemError):
        _update(log, choice, "running")
    with pytest.raises(WorkItemError):
        _request(log, other, depends_on=choice["item_id"])
    assert not log.get_work_item(other, choice["item_id"])
    with pytest.raises(WorkItemError):
        _update(log, dict(choice, room_id=other), "completed", detail="Unrelated")
    job = _request(log, rid, kind="job", depends_on=choice["item_id"], due_at=100)
    assert "running" not in job["allowed_next"]
    assert log.list_due_work_items(now=101) == []
    with pytest.raises(WorkItemError):
        _update(log, job, "running")
    _update(log, choice, "completed", detail="Approved v2")
    assert not log.list_due_work_items(now=99)
    due, = log.list_due_work_items(now=100)
    assert due["item_id"] == job["item_id"] and "running" in due["allowed_next"]
    running = _update(log, due, "running")
    with pytest.raises(WorkItemError):
        _update(log, running, "completed")
    review = _update(log, running, "review", detail="Artifact ready")
    _update(log, review, "completed", detail="Verified")
    assert log.list_due_work_items(now=1000) == []


def test_cas_and_shared_resource_admission_are_atomic(board):
    from concile.ledger_work import WorkItemError

    log, rid = board
    other = log.create_room()["room_id"]
    jobs = [_request(log, room, kind="job", origin="x", resource=name, due_at=100)
            for room, name in ((rid, "Studio A"), (other, "studio a"))]
    with closing(EventLog(log.db_path)) as parallel, ThreadPoolExecutor(max_workers=2) as pool:
        def race(items):
            gate = Barrier(2)

            def run_pair(db, job):
                gate.wait(timeout=5)
                try:
                    return _update(db, job, "running")
                except WorkItemError:
                    return None

            results = list(pool.map(run_pair, [log, parallel], items))
            winners = [row for row in results if row is not None]
            assert len(winners) == 1
            return winners[0]

        first = race(jobs)
        assert log.list_due_work_items(now=101) == []
        _update(log, first, "review")
        second, = log.list_due_work_items(now=101)
        assert first["item_id"] != second["item_id"]
        race([second, second])


def test_rewind_and_delete_do_not_leave_replayable_orphan_work(board):
    from concile.ledger_work import WorkItemError

    log, rid = board
    before = log.append_event(rid, author_seat="user", kind="question", content="First")
    kept = _request(log, rid, origin="client-before")
    parent = log.append_event(rid, author_seat="codex", kind="proposal", content="Second")
    event_work = _request(log, rid, origin=parent["event_id"] + ":1")
    assert event_work["origin_seq"] == parent["seq"]
    _request(log, rid, origin="client-after", depends_on=event_work["item_id"])
    log.rewind_room_events(rid, before["seq"])
    assert log.list_work_items(rid) == [kept]
    with pytest.raises(WorkItemError):
        _request(log, rid, origin=parent["event_id"] + ":1")
    assert log.delete_room(rid)
    assert log.list_work_items(rid) == []
    with pytest.raises(WorkItemError):
        _request(log, rid)


@pytest.mark.parametrize("invalid", [
    {"target": "other-seat"}, {"source": "wrong-seat"}, {"origin": ""}, {"origin": "token=secretvalue"},
    {"summary": " "}, {"summary": "x" * 2001}, {"state": "completed"}, {"kind": "execute"},
    {"source": "@USER", "delivery_only": True}, {"delivery_only": "false"}, {"kind": "job", "delivery_only": True},
    {"due_at": float("nan")}, {"due_at": -1}, {"due_at": True}, {"due_at": float("inf")},
])
def test_bad_input_fails_without_writing_or_exposing_values(board, invalid):
    from concile.ledger_work import WorkItemError

    log, rid = board
    with pytest.raises(WorkItemError) as error:
        _request(log, rid, **invalid)
    assert "secretvalue" not in str(error.value)
    assert log.list_work_items(rid) == []


def test_closed_history_does_not_bury_open_work(board):
    log, rid = board
    first = _request(log, rid, kind="job", state="waiting")
    for key in ("a", "b", "c"):
        _update(log, _request(log, rid, origin=key), "completed")
    visible = log.list_work_items(rid, limit=2)
    assert visible[0] == first and visible[1]["origin"] == "c"


def test_obligations_are_room_local_and_exclude_drafts(board):
    log, rid = board
    other = log.create_room()["room_id"]
    _request(log, rid, state="draft", origin="draft")
    assert not log.has_open_obligations(rid)
    request = _request(log, rid)
    assert log.work_blockers(rid) == {"job": 0, "decision": 0, "request": 1}
    assert log.has_open_obligations(rid)
    _update(log, request, "completed")
    job = _request(log, rid, kind="job")
    assert log.has_open_obligations(rid)
    assert not log.has_open_obligations(other)
    _update(log, job, "cancelled")
    assert not log.has_open_obligations(rid)
    decision = _request(log, rid, kind="decision", target="user", reference="v2")
    assert log.has_open_obligations(rid)
    _update(log, decision, "failed", detail="Declined")
    assert not log.has_open_obligations(rid)


def test_unicode_surrogates_rejected_before_persistence(board):
    from concile.ledger_work import WorkItemError

    log, rid = board
    with pytest.raises(WorkItemError):
        _request(log, rid, summary="Invalid \ud800")
    assert not log.list_work_items(rid)


def test_unversioned_rebuild_preserves_inbound_check_triggers(tmp_path):
    from concile.migrations_010_work_lifecycle import WORK_CHECK_TRIGGERS

    db = tmp_path / "legacy.db"
    with closing(EventLog(db)) as log:
        rid = log.create_room(workspace_path=str(tmp_path))["room_id"]
        request = _request(log, rid)
    with closing(sqlite3.connect(db)) as conn:
        conn.execute("PRAGMA user_version=0")
    with closing(EventLog(db)) as upgraded:
        assert upgraded.get_work_item(rid, request["item_id"]) == request
        with upgraded._read() as conn:
            triggers = dict(conn.execute("SELECT name,sql FROM sqlite_master WHERE type='trigger' AND tbl_name='work_items'"))
            assert triggers == WORK_CHECK_TRIGGERS
            assert not conn.execute("PRAGMA foreign_key_check").fetchall()


@pytest.mark.parametrize("outcome", ["cancelled", "failed"])
def test_impossible_dependencies_are_rejected_and_existing_descendants_are_visible(board, outcome):
    from concile.ledger_work import WorkItemError

    log, rid = board
    choice = _request(log, rid, kind="decision", target="user", reference="v1")
    job = _request(log, rid, kind="job", depends_on=choice["item_id"])
    child = _request(log, rid, depends_on=job["item_id"])
    _update(log, choice, outcome, detail="Declined")
    for i, original in enumerate((choice, job, child)):
        with pytest.raises(WorkItemError):
            _request(log, rid, origin=f"late{i}", depends_on=original["item_id"])
    for original in (job, child):
        item = log.get_work_item(rid, original["item_id"])
        assert item["state"] == "blocked"
        assert item["dependency_state"] == outcome
        assert item["allowed_next"] == ["cancelled", "failed"]
        assert item["revision"] > original["revision"]
        with pytest.raises(WorkItemError):
            _update(log, original, "cancelled")
        with pytest.raises(WorkItemError):
            _update(log, item, "pending")
    assert log.work_blockers(rid) == {"job": 1, "decision": 0, "request": 1}
    new = _request(log, rid, kind="decision", target="user", reference="v2", origin="next")
    retry = _request(log, rid, kind="job", depends_on=new["item_id"], origin="new_attempt")
    assert "running" not in retry["allowed_next"]
    _update(log, new, "completed", detail="Approved v2")
    assert "running" in log.get_work_item(rid, retry["item_id"])["allowed_next"]
    assert log.get_work_item(rid, job["item_id"])["state"] == "blocked"


def test_obligations_include_forwarded_requests_outside_projection_window(board):
    log, rid = board
    first = _request(log, rid)
    claimed = log.claim_work_forward(rid, first["item_id"], revision=1)
    _update(log, claimed, "forwarded")
    for i in range(101):
        _request(log, rid, origin=f"held{i}", state="draft")
    assert all(item["state"] == "draft" for item in log.list_work_items(rid))
    assert log.work_blockers(rid) == {"job": 0, "decision": 0, "request": 1}


def test_status_only_delivery_stops_blocking_after_forwarding(board):
    log, rid = board
    status = _request(log, rid, origin="work_123", delivery_only=True)
    assert log.has_open_obligations(rid)
    claimed = log.claim_work_forward(rid, status["item_id"], revision=status["revision"])
    assert log.has_open_obligations(rid)
    delivered = _update(log, claimed, "forwarded")
    assert not log.has_open_obligations(rid)
    _update(log, delivered, "running")
    assert log.has_open_obligations(rid)
