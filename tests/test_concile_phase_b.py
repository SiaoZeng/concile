"""Regression tests for Phase B (Concile Lean) and Gate-B hardening invariants."""

from __future__ import annotations

import sqlite3
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Dict

import pytest

from concile.dispatch_models import SendRequest
from concile.event_log import EventLog
from concile.execution_ledger import ExecutionLedger, session_lease_key
from concile.orchestrator import ConcileOrchestrator
from concile.workspace_evidence import clear_git_root_cache, detect_git_root


def _git(cwd: Path, *args: str) -> None:
    res = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=True,
    )
    assert res.returncode == 0


def test_meta_cache_cross_process_and_concurrent_coherence(tmp_path: Path) -> None:
    db_path = tmp_path / "concile.db"
    log1 = EventLog(db_path)
    log2 = EventLog(db_path)
    try:
        log1.set_locale("en")
        assert log1.get_locale() == "en"
        # Warm cache hit on log1
        assert log1.get_locale() == "en"
        assert log1._meta_cache.get("ui_locale") == "en"

        # Peer connection (simulating separate worker/CLI process) updates locale
        log2.set_locale("de")
        assert log1.get_locale() == "de"

        # Direct external SQLite write also invalidates log1's cache immediately
        raw = sqlite3.connect(str(db_path))
        try:
            raw.execute("UPDATE meta SET value = 'zh-TW' WHERE key = 'ui_locale'")
            raw.commit()
        finally:
            raw.close()
        assert log1.get_locale() == "zh-TW"

        # Concurrent readers and writers must never leave stale cached meta after writers settle
        errors: list[BaseException] = []

        def _writer() -> None:
            try:
                for loc in ("en", "de", "zh-TW", "en", "de"):
                    log1.set_locale(loc)
            except BaseException as exc:  # noqa: BLE001 - surfaced to the test thread
                errors.append(exc)

        def _reader() -> None:
            try:
                for _ in range(30):
                    val = log1.get_locale()
                    assert val in ("en", "de", "zh-TW")
            except BaseException as exc:  # noqa: BLE001 - surfaced to the test thread
                errors.append(exc)

        t_w = threading.Thread(target=_writer)
        t_r = threading.Thread(target=_reader)
        t_w.start()
        t_r.start()
        t_w.join(timeout=5.0)
        t_r.join(timeout=5.0)
        assert not errors
        assert log1.get_locale() == "de"
        assert log2.get_locale() == "de"
    finally:
        log2.close()
        log1.close()


def test_dedup_cache_deepcopy_and_out_of_band_invalidation(tmp_path: Path) -> None:
    db_path = tmp_path / "concile.db"
    log1 = EventLog(db_path)
    log2 = EventLog(db_path)
    try:
        ledger1 = ExecutionLedger(log1)
        ledger2 = ExecutionLedger(log2)
        rid = log1.create_room(title="DedupRoom", workspace_path=str(tmp_path))["room_id"]

        req_id = "req-phaseb-deepcopy-1"
        payload = {"prompt": "hello"}
        ledger1.reserve_request(req_id, scope_room_id=rid, action="send", payload=payload)
        ledger1.update_request(
            req_id,
            scope_room_id=rid,
            status="completed",
            result={"nested": {"flag": "original", "items": [1, 2]}},
        )

        # First read populates cache; mutating the returned nested dict must NOT corrupt cache
        r1 = ledger1.get_request(req_id, scope_room_id=rid)
        assert r1 is not None
        assert r1["result"]["nested"]["flag"] == "original"
        r1["result"]["nested"]["flag"] = "MUTATED"
        r1["result"]["nested"]["items"].append(999)

        r2 = ledger1.get_request(req_id, scope_room_id=rid)
        assert r2 is not None
        assert r2["result"]["nested"]["flag"] == "original"
        assert r2["result"]["nested"]["items"] == [1, 2]

        # Out-of-band direct DB update on same log (e.g. reap_orphaned_runs / direct SQL) invalidates cache
        with log1._write() as conn:
            conn.execute(
                "UPDATE request_dedup SET status = 'in_flight', result_json = '{}' WHERE client_request_id = ?",
                (req_id,),
            )
        r3 = ledger1.get_request(req_id, scope_room_id=rid)
        assert r3 is not None
        assert r3["status"] == "in_flight"
        assert r3["result"] == {}

        # Transition back to completed, cache on ledger1, then purge from peer ledger2
        ledger1.update_request(req_id, scope_room_id=rid, status="completed", result={"ok": True})
        assert ledger1.get_request(req_id, scope_room_id=rid)["status"] == "completed"
        with log2._write() as conn:
            conn.execute(
                "UPDATE request_dedup SET updated_at = ? WHERE client_request_id = ?",
                (time.time() - 99999.0, req_id),
            )
        assert ledger2.cleanup_expired_dedup(max_age_seconds=60.0) == 1
        assert ledger1.get_request(req_id, scope_room_id=rid) is None
    finally:
        log2.close()
        log1.close()


def test_detect_git_root_cache_nested_init_worktree_and_env_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clear_git_root_cache()
    parent = tmp_path / "parent_repo"
    sub = parent / "nested_dir"
    sub.mkdir(parents=True)
    _git(parent, "init")
    _git(parent, "config", "user.email", "test@example.com")
    _git(parent, "config", "user.name", "Test")
    (parent / "README.md").write_text("root\n", encoding="utf-8")
    _git(parent, "add", "README.md")
    _git(parent, "commit", "-m", "init")

    # Populate cache for subdir -> parent
    assert detect_git_root(str(sub)) == parent.resolve()
    assert detect_git_root(str(sub)) == parent.resolve()

    # Nested `git init` inside subdir must immediately supersede cached parent root
    _git(sub, "init")
    assert detect_git_root(str(sub)) == sub.resolve()

    # Linked worktree must reflect broken .git pointer immediately (never stale positive hit)
    wt = tmp_path / "linked_wt"
    _git(parent, "worktree", "add", "-b", "wt-branch", str(wt))
    assert detect_git_root(str(wt)) == wt.resolve()
    (wt / ".git").write_text("gitdir: /nonexistent/broken/worktree/gitdir\n", encoding="utf-8")
    assert detect_git_root(str(wt)) is None

    # Git environment override must bypass cached root
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(parent.resolve()))
    deep = parent / "deep_child"
    deep.mkdir()
    assert detect_git_root(str(deep)) is None
    monkeypatch.delenv("GIT_CEILING_DIRECTORIES", raising=False)
    assert detect_git_root(str(deep)) == parent.resolve()


def test_shared_heartbeat_cannot_resurrect_after_close(tmp_path: Path) -> None:
    log = EventLog(tmp_path / "concile.db")
    orch = ConcileOrchestrator(log)
    try:
        orch.heartbeat.register("slot-1", lambda: [])
        hb_thread = orch.heartbeat.thread
        assert hb_thread is not None and hb_thread.is_alive()

        orch.close()
        assert orch.heartbeat.thread is None
        assert not hb_thread.is_alive()

        # Late registration after close() must be ignored and never spawn a new thread
        orch.heartbeat.register("slot-after-close", lambda: [])
        assert orch.heartbeat.thread is None
        assert orch.heartbeat.slots == {}
    finally:
        log.close()


def test_bind_run_session_aborts_on_lost_writer_fence(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    log = EventLog(tmp_path / "concile.db")
    orch = ConcileOrchestrator(log)
    try:
        room = log.create_room(
            title="FenceRoom",
            workspace_path=str(tmp_path),
            seat_configs=[
                {
                    "handle": "codex",
                    "provider": "codex",
                    "label": "Codex",
                    "model": "gpt-5.4",
                    "effort": "medium",
                    "access_mode": "full-access",
                },
            ],
            default_access_mode="full-access",
            serial_writers=True,
        )
        rid = room["room_id"]
        new_tid = "codex-tid-stale-writer-test"
        stolen_count = [0]

        def _fake_codex_run(prompt: str, **kwargs: Any) -> Dict[str, Any]:
            # Simulate another worker stealing the workspace lease while provider is running
            with log._write() as conn:
                cur = conn.execute(
                    "UPDATE seat_leases SET owner_id = 'other-worker', generation = generation + 1 "
                    "WHERE lease_key LIKE 'workspace:%'"
                )
                stolen_count[0] = int(cur.rowcount or 0)
            return {
                "response": "done",
                "thread_id": new_tid,
                "transport": "codex_mock",
                "model": "gpt-5.4",
            }

        monkeypatch.setattr(orch.codex, "run_turn", _fake_codex_run)
        res = orch.send_message(SendRequest(
            room_id=rid,
            prompt="edit file",
            explicit_targets=["codex"],
            wait_seconds=10.0,
        ))
        assert stolen_count[0] == 1
        run = log.get_run(res["run_id"])
        assert run is not None
        assert run["seat_states"]["codex"]["status"] == "error"
        # Session lease MUST NOT have been bound/bumped after losing writer_fence
        sess_key = session_lease_key("codex", orch.goals.session_instance(room["seat_configs"][0]), new_tid)
        assert orch.ledger.get_lease(sess_key) is None
    finally:
        orch.close()
        log.close()


def test_phase_b_codex_daemon_removed_and_ack_folds_last_usage(tmp_path: Path) -> None:
    with pytest.raises(ImportError):
        __import__("concile.codex_daemon")

    log = EventLog(tmp_path / "concile.db")
    try:
        room = log.create_room(title="AckUsageRoom", workspace_path=str(tmp_path))
        rid = room["room_id"]
        ev = log.append_event(rid, author_seat="user", kind="question", content="hi")
        sess = log.acknowledge_delivered_events(
            rid,
            "codex",
            [ev["seq"]],
            external_thread_id="tid-123",
            transport="codex_app_server",
            last_usage={"input_tokens": 120, "output_tokens": 45, "total_tokens": 165},
        )
        assert sess["external_thread_id"] == "tid-123"
        assert sess["last_projected_seq"] == ev["seq"]
        assert sess["last_usage"]["total_tokens"] == 165
        persisted = log.get_seat_session(rid, "codex")
        assert persisted is not None
        assert persisted["last_usage"]["total_tokens"] == 165
    finally:
        log.close()
