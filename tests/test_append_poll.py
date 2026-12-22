"""Compare changed compact polls to an independent, uncached snapshot of the same database."""

import json
from unittest.mock import patch

import pytest

from concile.event_log import EventLog
from concile.orchestrator import ConcileOrchestrator
from concile_server import ConcileServer


def _question(log, rid, content="Next", **kwargs):
    return log.append_event(rid, author_seat="user", kind="question", content=content, **kwargs)


def _poll(server, args):
    reply = server.handle_rpc({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                               "params": {"name": "concile_app_state", "arguments": args}})
    assert not reply["result"]["isError"], reply
    return reply["result"]


def _boot(server, rid):
    return _poll(server, {"room_id": rid, "compact": True})["structuredContent"]


def _compare(server, previous, *, reuse=None, wait_ms=0):
    args = {"room_id": previous["room"]["room_id"], "compact": True,
            "after_seq": previous["events"][-1]["seq"], "known_version": previous["state_version"],
            "known_rooms_hash": previous["rooms_hash"], "known_runs_hash": previous["runs_hash"]}
    orch = server.orch
    with patch.object(orch, "get_snapshot", wraps=orch.get_snapshot) as rebuild:
        actual = _poll(server, dict(args, wait_ms=wait_ms))
    expected = _poll(ConcileServer(orch), args)
    assert actual == expected
    assert json.dumps(actual, ensure_ascii=False) == json.dumps(expected, ensure_ascii=False)
    if reuse is not None:
        assert rebuild.call_count == (0 if reuse else 1)
    return actual["structuredContent"]


@pytest.fixture
def chat(tmp_path):
    log = EventLog(tmp_path / "poll.db")
    orch = ConcileOrchestrator(event_log=log)
    try:
        log.create_room(title="Other", workspace_path=str(tmp_path))
        rid = log.create_room(title="Selected", workspace_path=str(tmp_path))["room_id"]
        _question(log, rid, "Hello")
        yield ConcileServer(orch), log, rid
    finally:
        orch.close()
        log.close()


def test_append_poll_reuses_consecutive_updates_and_compacts_metadata(chat):
    server, log, rid = chat
    boot = _boot(server, rid)
    original = json.dumps(boot)
    _question(log, rid, metadata={"diff": "raw", "file_refs": ["local"], "nested": {"api_key": "example"}})
    changed = _compare(server, boot, reuse=True, wait_ms=20000)
    assert changed["events"][0]["metadata"] == {"has_diff": True, "nested": {"api_key": "<REDACTED>"}}
    assert changed["rooms_hash"] != boot["rooms_hash"]
    assert "runs" not in changed
    _question(log, rid, "Another")
    following = _compare(server, changed, reuse=True)
    assert [e["content"] for e in following["events"]] == ["Another"]
    assert json.dumps(boot) == original


def test_append_poll_rechecks_after_long_poll_wakes(chat, monkeypatch):
    server, log, rid = chat
    boot = _boot(server, rid)
    wait = log.wait_for_change

    def wake(token, timeout):
        _question(log, rid, "Wake")
        return wait(token, timeout)

    monkeypatch.setattr(log, "wait_for_change", wake)
    changed = _compare(server, boot, reuse=True, wait_ms=1000)
    assert changed["events"][0]["content"] == "Wake"


@pytest.mark.parametrize("change", ["flag", "guard", "multiple", "peer_before", "peer_after"])
def test_append_poll_does_not_hide_other_mutations(chat, change):
    server, log, rid = chat
    peer = EventLog(log.db_path)
    try:
        boot = _boot(server, rid)

        def pin(conn):
            conn.execute("UPDATE rooms SET pinned = 1 WHERE room_id = ?", (rid,))

        if change == "flag":
            log.set_room_flags(rid, pinned=True)
        elif change == "peer_before":
            peer.set_room_flags(rid, pinned=True)
        elif change == "multiple":
            _question(log, rid, "First")
        _question(log, rid, guard=pin if change == "guard" else None)
        if change == "peer_after":
            peer.set_room_flags(rid, pinned=True)
        changed = _compare(server, boot, reuse=False)
        if change == "multiple":
            assert [e["content"] for e in changed["events"]] == ["First", "Next"]
        else:
            assert changed["room"]["pinned"] is True
    finally:
        peer.close()


@pytest.mark.parametrize("busy", ["running", "pending"])
def test_append_poll_falls_back_for_live_state(chat, busy):
    server, log, rid = chat
    if busy == "running":
        log.create_run(room_id=rid, round_id="r1", mode="chat", prompt_preview="start",
                       seat_configs=log.get_room(rid)["seat_configs"][:1])
    else:
        server.orch.ledger.create_interaction(room_id=rid, seat_handle="codex", kind="approval", payload={}, scope={})
    boot = _boot(server, rid)
    assert boot["active_runs" if busy == "running" else "pending_interactions"]
    _question(log, rid)
    _compare(server, boot, reuse=False)


def test_append_poll_does_not_replay_stale_effective_access(chat, monkeypatch):
    server, log, rid = chat
    boot = _boot(server, rid)
    monkeypatch.setattr(server.orch.scopes, "room_seat_policy",
                        lambda room, seat, locale: {"effective_access_mode": "unavailable", "blocked": True})
    _question(log, rid)
    changed = _compare(server, boot, reuse=False)
    assert all(policy["blocked"] for policy in changed["effective_seat_policies"].values())


def test_peer_commit_inside_append_publication_is_not_attributed_to_question(chat, monkeypatch):
    server, log, rid = chat
    peer = EventLog(log.db_path)
    try:
        boot = _boot(server, rid)
        observed = log._data_version
        checked = False

        def check_version(**kwargs):
            nonlocal checked
            # Simulate another process writing after COMMIT but before the watcher sees it.
            if not checked and peer.list_events(rid, after_seq=boot["events"][-1]["seq"], limit=1):
                checked = True
                peer.set_room_flags(rid, pinned=True)
            return observed(**kwargs)

        monkeypatch.setattr(log, "_data_version", check_version)
        _question(log, rid)
        assert checked
        assert _compare(server, boot, reuse=False)["room"]["pinned"]
    finally:
        peer.close()


@pytest.mark.parametrize("source", ["attachment", "worktree", "commands"])
def test_append_rechecks_sources_outside_sqlite(chat, source, monkeypatch):
    server, log, rid = chat
    boot = _boot(server, rid)
    catalog = server.orch.catalog
    if source == "attachment":
        monkeypatch.setattr(catalog.attachments, "list_attachments", lambda rid: [{"attachment_id": "new"}])
    elif source == "worktree":
        monkeypatch.setattr(catalog.worktrees, "list_worktrees", lambda rid, lightweight: [{"status": "dirty"}])
    else:
        monkeypatch.setattr(catalog, "_acp_commands", lambda *args: [{"name": "new"}])
    _question(log, rid)
    _compare(server, boot, reuse=False)


def test_change_during_append_projection_forces_full_read(chat, monkeypatch):
    server, log, rid = chat
    boot = _boot(server, rid)
    _question(log, rid)
    original = log.appended_question

    def concurrent(*args):
        event = original(*args)
        log.set_room_flags(rid, pinned=True)
        return event

    monkeypatch.setattr(log, "appended_question", concurrent)
    changed = _compare(server, boot, reuse=False)
    assert changed["room"]["pinned"]


@pytest.mark.parametrize("level", ["data", "root", "room"])
def test_append_poll_rechecks_attachment_storage_chain(chat, level, tmp_path):
    from concile.attachments import AttachmentSecurityError, AttachmentStore

    server, log, rid = chat
    data = tmp_path / "separate"
    store = AttachmentStore(data)
    server.orch.catalog.attachments = store
    boot = _boot(server, rid)
    path = {"data": data, "root": store.root_dir, "room": store.root_dir / rid}[level]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.symlink_to(tmp_path, target_is_directory=True)
    _question(log, rid)
    with pytest.raises(AttachmentSecurityError):
        server._tool_app_state({"room_id": rid, "compact": True, "known_version": boot["state_version"],
                                "after_seq": boot["events"][-1]["seq"]})
