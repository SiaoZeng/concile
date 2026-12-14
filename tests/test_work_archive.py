"""Read-only compatibility with records saved before Auto chat stopped managing work."""

from contextlib import closing
import json

import pytest

import concile_server
from concile.event_log import EventLog
from concile.orchestrator import ConcileOrchestrator


@pytest.fixture
def archive(tmp_path):
    with closing(EventLog(tmp_path / "old.db")) as log, closing(ConcileOrchestrator(event_log=log)) as orch:
        rid = log.create_room(title="Historical")["room_id"]
        yield concile_server.ConcileServer(orch), rid


def call(server, room, tool="concile_app_state", **args):
    return server.handle_rpc({
        "jsonrpc": "2.0", "method": "tools/call", "id": 1,
        "params": {"name": tool, "arguments": {"room_id": room, **args}},
    })["result"]


def test_archive_is_loaded_only_on_demand_with_stable_room_scoped_paging(archive):
    server, rid = archive
    log = server.orch.log
    other = log.create_room(title="Separate")["room_id"]
    assert call(server, rid, work_page=0)["structuredContent"]["work_items"] == []
    for n in range(101):
        log.put_work_item(rid, kind="request", source="user", target="codex", origin=f"old{n}",
                          state="draft" if n == 0 else "pending", summary=f"task {n}")
    assert call(server, other, work_page=0)["structuredContent"]["work_total"] == 0
    snapshot = call(server, rid)["structuredContent"]
    assert snapshot["work_total"] == 101
    assert set(k for k in snapshot if k.startswith("work_")) == {"work_total", "work_stamp"}
    result = []
    for offset, count in ((0, 100), (100, 1), (101, 0)):
        page = call(server, rid, work_page=offset)["structuredContent"]
        assert page["room_id"] == rid and page["work_page"] == offset
        assert page["work_total"] == 101 and page["work_stamp"] == snapshot["work_stamp"]
        assert len(page["work_items"]) == count
        result.extend(page["work_items"])
    assert [item["summary"] for item in result] == [f"task {n}" for n in reversed(range(101))]
    assert result[-1]["state"] == "draft"
    assert all(not {"allowed_next", "resume_digest", "check_eligible"}.intersection(item) for item in result)
    assert log.list_runs(rid) == []


@pytest.mark.parametrize("page", [-1, True, 0.5, "1", 2**63])
def test_invalid_archive_offsets_are_rejected(archive, page):
    server, rid = archive
    assert call(server, rid, work_page=page)["isError"]


def test_archive_keeps_whole_records_and_uses_smaller_pages_for_large_evidence(archive):
    server, rid = archive
    log = server.orch.log
    evidence = ('  "sample"\n' * 44_000) + "END\n"
    for n in range(2):
        item = log.put_work_item(rid, kind="job", source="user", target="codex", origin=f"task{n}",
                                 summary="Export", reference=f"v{n}", state="running")
        log.transition_work_item(rid, item["item_id"], state="review", revision=1, detail=evidence)
    for offset in range(2):
        result = call(server, rid, work_page=offset)
        assert len(json.dumps(result).encode()) < 1024**2
        item, = result["structuredContent"]["work_items"]
        assert item["detail"] == evidence and item["reference"] == f"v{1-offset}"


@pytest.mark.parametrize("action", [
    "work_create", "work_update", "work_check", "work_team", "work_review", "work_link", "work_forward",
])
def test_stale_ui_cannot_change_archived_records_or_start_turns(archive, action):
    server, rid = archive
    log = server.orch.log
    item = log.put_work_item(rid, kind="request", source="user", target="codex", origin="legacy", summary="Check")
    assert action not in concile_server.DISPATCH_ACTIONS
    result = call(server, rid, "concile_app_dispatch", action=action, client_request_id="retired",
                  work_item_id=item["item_id"], work_revision=1, work_state="cancelled", work_kind="job",
                  work_summary="Duplicate", work_target="codex")
    assert result["isError"]
    assert log.list_work_items(rid) == [item]
    assert not log.list_runs(rid) and not server.orch.scheduler.list_schedules(room_id=rid)


def test_oversized_archive_record_is_redacted_before_chunking_and_round_trips(archive):
    server, rid = archive
    log = server.orch.log
    item = log.put_work_item(rid, kind="job", source="user", target="codex", origin="old-job", summary="Export")
    marker = "sk-" + "4e" * 14 + "Zq9"
    detail = "α\n" * 160_000 + "  exact evidence " + marker + "\n"
    # Simulate an old database predating today's redaction rules.
    with log._write() as conn:
        conn.execute("UPDATE work_items SET detail=? WHERE item_id=?", (detail, item["item_id"]))
    page = call(server, rid, work_page=0)["structuredContent"]
    count = page["work_chunk_count"]
    assert count > 1
    chunks = []
    for n in range(count):
        result = call(server, rid, work_page=0, work_chunk=n)
        assert len(json.dumps(result).encode()) < 1024**2
        part = result["structuredContent"]
        assert part["work_chunk"] == n and part["work_chunk_count"] == count and part["work_items"] == []
        chunks.append(part["work_json_chunk"])
    restored = json.loads("".join(chunks))
    assert marker not in restored["detail"]
    assert restored["detail"].startswith(detail.split(marker)[0])
    assert restored["detail"].endswith("\n")
    assert call(server, rid, work_page=0, work_chunk=count)["isError"]
    assert call(server, rid, work_chunk=0)["isError"]
