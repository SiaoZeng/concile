"""The projected source, delivered pieces, and remaining work agree across sessions."""

from __future__ import annotations

import sys
from contextlib import closing
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from concile.event_log import EventLog
from concile.room_io import export_room, import_room


@pytest.fixture()
def warm(tmp_path):
    with closing(EventLog(tmp_path / "room.db")) as log:
        rid = log.ensure_room()["room_id"]
        log.upsert_seat_session(rid, "codex", external_thread_id="thread_one")
        yield log, rid


def _append(log, rid, text, **meta):
    return log.append_event(rid, author_seat="pi", kind="proposal", content=text, metadata=meta)["seq"]


def _ask(log, rid, text):
    return _append(log, rid, text, autopilot={"status": "discuss", "explicit": True, "to": ["codex"]})


def _ack(log, rid, projection, **kw):
    return log.acknowledge_delivered_events(
        rid, "codex", projection["projected_seqs"], projected_ranges=projection["projected_ranges"], **kw)


@pytest.mark.parametrize("n", [11, 12, 13, 48, 49])
def test_oldest_addressed_request_survives_history_pages(warm, n):
    log, rid = warm
    backlog = [_append(log, rid, f"Preceding {i}") for i in range(n)]
    first = _ask(log, rid, "First request")
    second = _ask(log, rid, "Second request")
    for i in range(49):
        _append(log, rid, f"Newer {i}")
    current = log.append_event(rid, author_seat="user", kind="question", content="Current", round_id="now")["seq"]
    log.append_event(rid, author_seat="pi", kind="proposal", content="Peer same round", round_id="now",
                     metadata={"autopilot": {"status": "handoff", "explicit": True, "to": ["codex"]}})
    proj = log.build_projection(rid, target_seat="codex", current_round_id="now")
    assert proj["projected_seqs"] == [*backlog[:10], first, current]
    assert "Peer same round" not in proj["text"]
    _ack(log, rid, proj)
    next_page = log.build_projection(rid, target_seat="codex", current_round_id="later")
    assert second in next_page["projected_seqs"] and first not in next_page["projected_seqs"]
    assert next_page["projected_seqs"] == sorted(next_page["projected_seqs"])


def test_housekeeping_does_not_hide_regular_input(warm):
    log, rid = warm
    for _ in range(97):
        log.append_event(rid, kind="system_note", author_seat="user", content="Internal", metadata={"autopilot": True})
    expected = _append(log, rid, "Useful")
    assert log.build_projection(rid, target_seat="codex")["projected_seqs"] == [expected]


@pytest.mark.parametrize("n", [249, 250, 251, 1001])
def test_no_ack_eviction_or_sql_variable_ceiling(warm, n):
    log, rid = warm
    first = _append(log, rid, "Missing")
    later = [_append(log, rid, str(i)) for i in range(n)]
    ack = log.acknowledge_delivered_events(rid, "codex", later)
    assert ack["delivered_seqs"] == later
    assert log.build_projection(rid, target_seat="codex")["projected_seqs"] == [first]
    log.acknowledge_delivered_events(rid, "codex", [first])
    assert log.get_seat_session(rid, "codex")["last_projected_seq"] == later[-1]
    assert not log.build_projection(rid, target_seat="codex")["projected_seqs"]


def test_clipped_input_is_delivered_exactly_once_across_acknowledgements(warm):
    log, rid = warm
    source = "START" + "ü🚦" * 58835 + "FINISH"
    seq = _append(log, rid, source)
    after = _append(log, rid, "Later")
    first = log.build_projection(rid, target_seat="codex", budget_chars=62000)
    assert len(first["text"]) <= 62000 and "START" in first["text"] and "FINISH" in first["text"]
    assert first["projected_seqs"] == [after]
    piece, = first["projected_ranges"]
    assert piece["chars"] == len(source) and piece["seq"] == seq
    (begin, left), (right, end) = piece["ranges"]
    assert begin == 0 < left < right < end == len(source)

    def reject(_conn):
        raise RuntimeError("lease expired")

    with pytest.raises(RuntimeError, match="lease expired"):
        _ack(log, rid, first, guard=reject)
    assert log.build_projection(rid, target_seat="codex", budget_chars=62000)["text"] == first["text"]
    _ack(log, rid, first)
    session = log.get_seat_session(rid, "codex")
    gap, = session["context_gaps"]
    assert gap["missing"] == [[left, right]] and session["last_projected_seq"] < seq
    _ack(log, rid, first)
    assert log.get_seat_session(rid, "codex")["context_gaps"] == [gap]
    second = log.build_projection(rid, target_seat="codex", budget_chars=62000)
    assert source[left:right] in second["text"] and "START" not in second["text"] and "FINISH" not in second["text"]
    assert second["projected_ranges"][0]["ranges"] == [[left, right]]
    _ack(log, rid, second)
    _ack(log, rid, first)
    closed = log.get_seat_session(rid, "codex")
    assert closed["last_projected_seq"] == after and not closed.get("context_gaps")
    assert log.request_context_gap(rid, "codex", seq, gap["revision"]) is False
    assert not log.build_projection(rid, target_seat="codex")["projected_ranges"]


def test_own_checkpoint_is_a_reference_only_for_its_bound_session(warm):
    log, rid = warm
    seat = next(s for s in log.get_room(rid)["seat_configs"] if s["handle"] == "codex")
    run = log.create_run(room_id=rid, round_id="old", mode="chat", prompt_preview="old", seat_configs=[seat])
    source = "FIRST" + "a" * 58500 + "RESTORE" + "b" * 59165 + "LAST"
    log.coalescer.update_seat(run["run_id"], "codex",
                              {"thread_id": "thread_one", "status": "error", "partial_text": source})
    log.finish_run(run["run_id"], status="error")
    seq = log.list_events(rid)[-1]["seq"]
    first = log.build_projection(rid, target_seat="codex")
    assert str(seq) in first["text"] and len(first["text"]) < 2000 and "RESTORE" not in first["text"]
    _ack(log, rid, first)
    gap, = log.get_seat_session(rid, "codex")["context_gaps"]
    assert not gap["requested"] and gap["seq"] == seq
    assert not log.build_projection(rid, target_seat="codex")["projected_ranges"]
    assert log.request_context_gap(rid, "codex", seq, gap["revision"])
    assert not log.request_context_gap(rid, "codex", seq, gap["revision"])
    missing = log.build_projection(rid, target_seat="codex")
    assert "RESTORE" in missing["text"]
    _ack(log, rid, missing)
    assert not log.get_seat_session(rid, "codex").get("context_gaps")
    log.upsert_seat_session(rid, "codex", external_thread_id="thread_two")
    assert "RESTORE" in log.build_projection(rid, target_seat="codex")["text"]


def test_gap_revision_is_local_to_the_room_and_session(warm):
    log, rid = warm
    seq = _append(log, rid, "A" * 5000)
    clipped = log.build_projection(rid, target_seat="codex", budget_chars=2000)
    _ack(log, rid, clipped)
    gap, = log.get_seat_session(rid, "codex")["context_gaps"]
    fork = log.fork_room(rid)
    assert not log.list_seat_sessions(fork["room_id"])
    doc, _ = export_room(log, rid)
    assert gap["revision"] not in doc and "thread_one" not in doc
    imported = import_room(log, doc)
    assert not log.list_seat_sessions(imported["room_id"])
    log.upsert_seat_session(rid, "codex", external_thread_id="thread_two")
    assert not log.get_seat_session(rid, "codex").get("context_gaps")
    _ack(log, rid, log.build_projection(rid, target_seat="codex", budget_chars=2000))
    assert not log.request_context_gap(rid, "codex", seq, gap["revision"])
    log.rewind_room_events(rid, 0)
    assert not log.get_seat_session(rid, "codex").get("context_gaps")


def test_fork_and_import_remap_receipts_to_exact_local_sources(warm):
    log, rid = warm
    first = _append(log, rid, "Prefix")
    other = log.create_room(title="Separate", workspace_path="")["room_id"]
    omitted = _append(log, other, "Unrelated")
    second = _append(log, rid, "Source")
    piece = {"seq": second, "chars": 6, "ranges": [[0, 2], [5, 6]]}
    _append(log, rid, "Reply", delivered_seqs=[first, omitted], delivered_ranges=[piece, {**piece, "seq": omitted}])
    doc, _ = export_room(log, rid)
    for copy in (log.fork_room(rid), import_room(log, doc)):
        a, b, reply = log.list_events(copy["room_id"])
        assert a["seq"] != first and b["seq"] != second
        assert reply["metadata"]["delivered_seqs"] == [a["seq"]]
        assert reply["metadata"]["delivered_ranges"] == [{**piece, "seq": b["seq"]}]
        assert not log.list_seat_sessions(copy["room_id"])


def test_v007_upgrade_preserves_sparse_receipts_and_reopens_gaps(tmp_path, monkeypatch):
    import json
    import sqlite3

    from concile import db_schema

    db = tmp_path / "v007.db"
    with monkeypatch.context() as patch:
        patch.setattr(db_schema, "MIGRATIONS", db_schema.MIGRATIONS[:7])
        with closing(EventLog(db)) as old:
            rid = old.ensure_room()["room_id"]
            first = _append(old, rid, "Large" * 5000)
            later = [_append(old, rid, str(i)) for i in range(250)]
            with old._write() as conn:
                conn.execute("INSERT INTO seat_sessions (room_id, seat_handle, external_thread_id, "
                             "delivered_seqs_json, updated_at) VALUES (?, 'codex', 'one', ?, 1)",
                             (rid, json.dumps(later)))
    result = db_schema.migrate_database(db)
    assert result.from_version == 7 and result.applied[0] == 8 and result.backup_path
    with closing(sqlite3.connect(result.backup_path)) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 7
        assert json.loads(conn.execute("SELECT delivered_seqs_json FROM seat_sessions").fetchone()[0]) == later
    with closing(EventLog(db)) as log:
        assert log.get_seat_session(rid, "codex")["delivered_seqs"] == later
        partial = log.build_projection(rid, target_seat="codex", budget_chars=3000)
        assert not partial["projected_seqs"] and partial["projected_ranges"][0]["seq"] == first
        _ack(log, rid, partial)
        outstanding = log.get_seat_session(rid, "codex")["context_gaps"]
        assert outstanding
    with closing(sqlite3.connect(db)) as conn:
        conn.execute("PRAGMA user_version = 0")
    with closing(EventLog(db)) as log:
        assert log.get_seat_session(rid, "codex")["context_gaps"] == outstanding
        _ack(log, rid, log.build_projection(rid, target_seat="codex"))
        assert log.get_seat_session(rid, "codex")["last_projected_seq"] == later[-1]


@pytest.mark.parametrize("change", ["worktree", "clear", "all", "instance"])
def test_requests_rejected_when_running_or_after_session_invalidation(warm, change):
    log, rid = warm
    seq = _append(log, rid, "Source" * 1000)
    _ack(log, rid, log.build_projection(rid, target_seat="codex", budget_chars=1500))
    gap, = log.get_seat_session(rid, "codex")["context_gaps"]
    seats = log.get_room(rid)["seat_configs"]
    run = log.create_run(room_id=rid, round_id="new", mode="chat", prompt_preview="new", seat_configs=seats)
    assert not log.request_context_gap(rid, "codex", seq, gap["revision"])
    log.finish_run(run["run_id"], status="error")
    assert log.request_context_gap(rid, "codex", seq, gap["revision"])
    if change == "worktree":
        log.set_room_worktree_enabled(rid, True, primary_writer="codex")
    elif change == "clear":
        log.clear_seat_session(rid, "codex")
    elif change == "all":
        log.clear_seat_sessions(rid)
    else:
        next(s for s in seats if s["handle"] == "codex")["instance"] = "new-instance"
        log.ensure_room(room_id=rid, seat_configs=seats)
    assert not (log.get_seat_session(rid, "codex") or {}).get("context_gaps")
    assert not log.request_context_gap(rid, "codex", seq, gap["revision"])


def test_request_context_gap_rpc_reserves_one_actual_delivery(tmp_path):
    from concile.dispatch_models import SendRequest
    from concile.orchestrator import ConcileOrchestrator
    from concile_server import ConcileServer
    from test_concile_p1_integration import _StubProvider

    with closing(EventLog(tmp_path / "rpc.db")) as log:
        provider = _StubProvider("codex")
        seat = {"handle": "codex", "provider": "codex", "access_mode": "full-access"}
        rid = log.create_room(workspace_path=str(tmp_path), seat_configs=[seat])["room_id"]
        with closing(ConcileOrchestrator(log, codex=provider)) as orch:
            server = ConcileServer(orch)

            def send(prompt):
                run = orch.send_message(SendRequest(room_id=rid, prompt=prompt, wait_seconds=5))["run"]
                assert run["status"] == "completed"
                return provider.turn_calls[-1]["prompt"]

            def dispatch(**fields):
                result = server.handle_rpc({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
                    "name": "concile_app_dispatch",
                    "arguments": {"room_id": rid, "action": "request_context_gap", **fields}}})
                return result["result"]

            log.upsert_seat_session(rid, "codex", external_thread_id="thread_one")
            run = log.create_run(room_id=rid, round_id="old", mode="chat", prompt_preview="old", seat_configs=[seat])
            source = "FIRST" + "a" * 2000 + "UNSEEN_PASSAGE" + "b" * 2000 + "LAST"
            log.coalescer.update_seat(run["run_id"], "codex",
                                      {"thread_id": "thread_one", "status": "error", "partial_text": source})
            log.finish_run(run["run_id"], status="error")
            seq = log.list_events(rid)[-1]["seq"]
            first = send("Continue")
            assert "FIRST" in first and "LAST" in first and "UNSEEN_PASSAGE" not in first
            gap, = log.get_seat_session(rid, "codex")["context_gaps"]
            args = {"seat_handle": "codex", "seq": seq, "revision": gap["revision"]}
            assert dispatch(**dict(args, revision="stale"))["isError"]
            assert dispatch(**dict(args, seat_handle="other"))["isError"]
            reply = dispatch(**args)
            assert not reply["isError"]
            assert reply["structuredContent"]["seat_sessions"]["codex"]["context_gaps"][0]["requested"]
            assert dispatch(**args)["isError"]
            assert len(provider.turn_calls) == 1
            before_review = log.list_events(rid)[-1]["seq"]
            send("@codex /review check auth")
            assert all("delivered_ranges" not in e["metadata"] for e in log.list_events(rid, after_seq=before_review))
            assert log.get_seat_session(rid, "codex")["context_gaps"] == [{**gap, "requested": True}]
            before_delivery = log.list_events(rid)[-1]["seq"]
            second = send("Proceed")
            assert second.count("UNSEEN_PASSAGE") == 1 and "FIRST" not in second and "LAST" not in second
            assert not log.get_seat_session(rid, "codex").get("context_gaps")
            # Auto appends a closing note. The delivery receipt belongs to the agent reply.
            reply, = [e for e in log.list_events(rid, after_seq=before_delivery)
                      if e["author_seat"] == "codex" and e["kind"] == "proposal"]
            delivered, = reply["metadata"]["delivered_ranges"]
            assert delivered["seq"] == seq and delivered["ranges"] == gap["missing"]
            assert dispatch(**args)["isError"]
            assert "UNSEEN_PASSAGE" not in send("Continue")


def test_rewind_keeps_surviving_receipts_without_stale_requests(warm):
    log, rid = warm
    seq = _append(log, rid, "E" * 8000)
    keep = _append(log, rid, "Keep")
    _append(log, rid, "Delete")
    _ack(log, rid, log.build_projection(rid, target_seat="codex", budget_chars=2500))
    gap, = log.get_seat_session(rid, "codex")["context_gaps"]
    assert log.request_context_gap(rid, "codex", seq, gap["revision"])
    log.rewind_room_events(rid, keep)
    log.upsert_seat_session(rid, "codex", last_projected_seq=keep)
    current = log.get_seat_session(rid, "codex")
    remaining, = current["context_gaps"]
    assert current["last_projected_seq"] < seq and current["delivered_seqs"] == [keep]
    assert not remaining["requested"] and remaining["missing"] == gap["missing"]
    assert not log.request_context_gap(rid, "codex", seq, gap["revision"])
    projection = log.build_projection(rid, target_seat="codex")
    assert not projection["projected_seqs"] and projection["projected_ranges"][0]["ranges"] == gap["missing"]
    _ack(log, rid, projection)
    assert log.get_seat_session(rid, "codex")["last_projected_seq"] == keep


@pytest.mark.parametrize("warm_thread", [False, True])
def test_large_checkpoint_with_direct_warning_and_current_question(warm, warm_thread):
    log, rid = warm
    if not warm_thread:
        log.clear_seat_session(rid, "codex")
    for n in range(11):
        _append(log, rid, f"Old {n}")
    warning = _ask(log, rid, "Check isolation before proceeding")
    source = "BEGIN" + "x" * 117670 + "FINISH"
    checkpoint = log.append_event(rid, kind="system_note", author_seat="codex", content=source,
                                  metadata={"partial_checkpoint": True})["seq"]
    current = log.append_event(rid, kind="question", author_seat="user", round_id="new",
                               content="Continue safely")["seq"]
    projection = log.build_projection(rid, target_seat="codex", budget_chars=3000, current_round_id="new")
    assert warning in projection["projected_seqs"] and current in projection["projected_seqs"]
    assert "Check isolation" in projection["text"] and "Continue safely" in projection["text"]
    assert len(projection["text"]) <= 3000
    if warm_thread:
        assert checkpoint not in projection["projected_seqs"] and not projection["projected_ranges"]
        _ack(log, rid, projection)
        projection = log.build_projection(rid, target_seat="codex", budget_chars=3000)
    assert "BEGIN" in projection["text"] and "FINISH" in projection["text"]
    partial, = projection["projected_ranges"]
    assert partial["seq"] == checkpoint and partial["chars"] == 117681 and not partial.get("deferred")
    assert [s["seq"] for s in projection["projected_sources"]] == sorted([
        *projection["projected_seqs"], checkpoint])
    _ack(log, rid, projection, external_thread_id="thread_one", floor_seq=projection["cold_start_floor_seq"])
    assert log.get_seat_session(rid, "codex")["context_gaps"][0]["seq"] == checkpoint


def test_manual_repair_and_direct_request_fit_behind_long_fifo(warm):
    log, rid = warm
    for n in range(49):
        _append(log, rid, f"Old {n}")
    repair = _append(log, rid, "Unseen" * 1000)
    log.acknowledge_delivered_events(rid, "codex", [], projected_ranges=[
        {"seq": repair, "chars": 6000, "ranges": [[0, 1000], [5000, 6000]]}])
    gap, = log.get_seat_session(rid, "codex")["context_gaps"]
    requested = _ask(log, rid, "Warning")
    current = log.append_event(rid, kind="question", author_seat="user", round_id="new",
                               content="START" + "x" * 11000 + "DONE")["seq"]
    assert log.request_context_gap(rid, "codex", repair, gap["revision"])
    projection = log.build_projection(rid, target_seat="codex", current_round_id="new", budget_chars=1500)
    assert "START" + "x" * 11000 + "DONE" in projection["text"] and "Warning" in projection["text"]
    assert projection["projected_seqs"][-2:] == [requested, current]
    assert [p["seq"] for p in projection["projected_ranges"]] == [repair]
    assert projection["projected_ranges"][0]["ranges"][0][0] == 1000
    assert projection["projected_ranges"][0]["ranges"][-1][-1] == 5000

def test_disabled_recipient_rejects_a_previously_visible_gap(warm):
    log, rid = warm
    seq = _append(log, rid, "Source" * 1000)
    _ack(log, rid, log.build_projection(rid, target_seat="codex", budget_chars=1500))
    gap, = log.get_seat_session(rid, "codex")["context_gaps"]
    seats = log.get_room(rid)["seat_configs"]
    next(s for s in seats if s["handle"] == "codex")["enabled"] = False
    log.ensure_room(room_id=rid, seat_configs=seats)
    assert not log.request_context_gap(rid, "codex", seq, gap["revision"])


@pytest.mark.parametrize("mode", ["chat", "discuss"])
def test_current_instruction_survives_long_work_and_history_window(tmp_path, mode):
    from contextlib import closing
    with closing(EventLog(tmp_path / "current.db")) as log:
        rid = log.create_room(workspace_path=str(tmp_path))["room_id"]
        question = "OPEN " + "p " * 82000 + "CLOSE"
        original = log.append_event(rid, kind="question", author_seat="user", round_id="now", content=question)
        for _ in range(13):
            _ask(log, rid, "Later update")
        override = "Confirm " + "all " * 800 + "steps"
        projection = log.build_projection(rid, mode=mode, target_seat="codex", current_round_id="now",
                                          extra_instruction="work " * 600, prompt_override=override, budget_chars=1500)
        assert question in projection["text"] and override in projection["text"]
        assert original["seq"] in projection["projected_seqs"]
