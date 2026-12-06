"""Room deletion fencing (P0-3) and the fail-closed `default_access_mode` column migration.

`delete_room` fences the room against new work, stops its runs and deletes it only once no seat can
still write into it; otherwise it gives up after a timeout and leaves the room intact. Seat turns are
driven by the gate-controlled fake adapters from `tests/replay`; the only timing input is the
injected idle timeout of the deletion itself, never a sleep.
"""

from __future__ import annotations

import os
import sqlite3
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

ROOT = Path(__file__).resolve().parents[1]
for _p in (ROOT, ROOT / "tests"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import concile_server  # noqa: E402
from concile.event_log import EventLog  # noqa: E402
from concile.i18n import t  # noqa: E402
from concile.orchestrator import ConcileOrchestrator  # noqa: E402
from concile.orchestrator_cancel import RoomDeletionRejected  # noqa: E402
from concile.redaction import normalize_workspace_path  # noqa: E402

from replay.fake_provider import ScriptedProvider, scripted_providers  # noqa: E402
from replay.gates import ReplayGates, join_thread  # noqa: E402

GATE = "codex:before_return"
DEAD_PID = 99999999  # above the PID range: `kill(pid, 0)` reports ESRCH


class DeleteHarness:
    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("CONCILE_DATA_DIR", str(tmp_path / "data"))
        monkeypatch.setenv("CONCILE_LANG", "en")
        ws = tmp_path / "ws"
        ws.mkdir()
        self.gates = ReplayGates([GATE])
        self.providers: Dict[str, ScriptedProvider] = scripted_providers(self.gates)
        self.log = EventLog(db_path=tmp_path / "concile.db")
        self.orch = ConcileOrchestrator(event_log=self.log, **self.providers)
        self.srv = concile_server.ConcileServer(self.orch)
        self.room_id = self.log.create_room(
            title="Delete fencing",
            workspace_path=normalize_workspace_path(str(ws)),
            seat_configs=[{"handle": "codex", "provider": "codex", "label": "Codex", "model": "gpt-6.2-sol",
                           "effort": "medium", "access_mode": "read-only", "enabled": True}],
            default_access_mode="read-only",
        )["room_id"]
        # Checkpoint: the deletion fenced the room, stopped its runs and now waits for idle.
        orig_wait = self.orch.wait_room_idle

        def _wait_room_idle(room_id: str, timeout: float) -> bool:
            self.gates.mark("delete:waiting_idle")
            return orig_wait(room_id, timeout)

        monkeypatch.setattr(self.orch, "wait_room_idle", _wait_room_idle)

    def dispatch(self, **args: Any) -> Dict[str, Any]:
        return self.srv._tool_app_dispatch(args)

    def start_streaming_turn(self) -> str:
        reply = self.dispatch(action="send", room_id=self.room_id, prompt="@codex Summarize the plan")
        assert not reply.get("is_error"), reply
        self.gates.wait_reached(GATE)
        return str(reply["structured"]["run_id"])

    def delete_async(self, **extra: Any) -> Dict[str, Any]:
        box: Dict[str, Any] = {}

        def _run() -> None:
            try:
                box["reply"] = self.dispatch(action="delete_room", room_id=self.room_id, **extra)
            except BaseException as exc:  # noqa: BLE001 - re-raised in the test thread
                box["error"] = exc

        box["thread"] = threading.Thread(target=_run, daemon=True, name="room-delete")
        box["thread"].start()
        return box

    @staticmethod
    def finish(box: Dict[str, Any]) -> Dict[str, Any]:
        join_thread(box["thread"], "delete_room")
        if "error" in box:
            raise box["error"]
        return box["reply"]

    def close(self) -> None:
        self.gates.abort()
        for provider in self.providers.values():
            provider.close()
        self.orch.close()
        self.log.close()


@pytest.fixture
def harness(tmp_path, monkeypatch):
    h = DeleteHarness(tmp_path, monkeypatch)
    yield h
    h.close()


def test_delete_room_waits_until_streaming_seat_finished(harness):
    run_id = harness.start_streaming_turn()
    box = harness.delete_async()
    harness.gates.wait_passed("delete:waiting_idle")
    # The seat is still inside its turn: nothing may be deleted yet.
    assert harness.log.get_room(harness.room_id) is not None
    assert harness.orch.is_room_deleting(harness.room_id)
    assert harness.providers["codex"].cancel_keys, "delete_room must stop the room's runs"

    harness.gates.release(GATE)
    reply = harness.finish(box)

    assert not reply.get("is_error"), reply
    assert reply["text"] == t("dispatch.app.room_deleted", "en", room=harness.room_id)
    assert reply["structured"]["cleanup_errors"] == []
    assert harness.log.get_room(harness.room_id) is None
    assert harness.log.get_run(run_id) is None  # cascaded only after the run had finished
    assert not harness.orch.is_room_deleting(harness.room_id)
    with harness.orch._run_lock:
        assert run_id not in harness.orch._inflight_runs


def test_delete_room_aborts_after_timeout_and_leaves_room_intact(harness):
    harness.srv.room_delete_idle_timeout = 0.3
    run_id = harness.start_streaming_turn()
    request_id = uuid.uuid4().hex

    reply = harness.dispatch(action="delete_room", room_id=harness.room_id, client_request_id=request_id)

    assert reply.get("is_error") is True
    assert reply["text"] == t("dispatch.app.room_delete_busy", "en", room=harness.room_id, seconds="0.3")
    assert harness.log.get_room(harness.room_id) is not None
    assert harness.log.get_run(run_id)["status"] == "running"
    assert not harness.orch.is_room_deleting(harness.room_id)
    journal = harness.orch.ledger.get_request(request_id, scope_room_id=harness.room_id)
    assert journal["status"] == "failed"  # refused before any state change, not `outcome_unknown`

    # The fence is lifted: the room accepts work again.
    decision = harness.dispatch(action="record_decision", room_id=harness.room_id, prompt="Keep the room")
    assert not decision.get("is_error"), decision

    harness.gates.release(GATE)
    assert harness.orch.wait_room_idle(harness.room_id, 20.0)
    retry = harness.dispatch(action="delete_room", room_id=harness.room_id)
    assert not retry.get("is_error"), retry
    assert harness.log.get_room(harness.room_id) is None


def test_room_work_rejected_while_room_is_deleting(harness):
    harness.start_streaming_turn()
    box = harness.delete_async()
    harness.gates.wait_passed("delete:waiting_idle")
    rejected = t("dispatch.app.room_deleting", "en", room=harness.room_id)
    attempts: List[Dict[str, Any]] = [
        {"action": "send", "prompt": "@codex One more thing"},
        {"action": "steer_seat", "prompt": "Focus on tests", "seat_handle": "codex"},
        {"action": "schedule_action", "subaction": "create",
         "payload": {"seat_handle": "codex", "kind": "once", "expr": "2099-01-01T00:00:00Z", "prompt": "later"}},
        {"action": "delete_room"},
    ]
    for args in attempts:
        reply = harness.dispatch(room_id=harness.room_id, **args)
        assert reply.get("is_error") is True, (args, reply)
        assert reply["text"] == rejected, (args, reply)
    assert harness.providers["codex"].steers == []
    assert harness.orch.scheduler.list_schedules(room_id=harness.room_id) == []

    # Stop stays available and starts no new work.
    stop = harness.dispatch(action="stop_run", room_id=harness.room_id)
    assert not stop.get("is_error"), stop

    harness.gates.release(GATE)
    reply = harness.finish(box)
    assert not reply.get("is_error"), reply
    assert harness.log.get_room(harness.room_id) is None


def test_internal_send_message_rejected_while_room_is_deleting(harness):
    """Scheduler jobs and slash resumption call `send_message` directly, bypassing dispatch admission."""
    rid = harness.room_id
    request_id = uuid.uuid4().hex
    rejected = t("dispatch.app.room_deleting", "en", room=rid)
    assert harness.orch.begin_room_deletion(rid)
    try:
        with pytest.raises(RoomDeletionRejected) as err:
            harness.orch.send_message(room_id=rid, prompt="@codex Scheduled check", client_request_id=request_id)
        assert str(err.value) == rejected
        with harness.orch._run_lock:
            assert not any(info.get("room_id") == rid for info in harness.orch._inflight_runs.values())
        runs = harness.log.list_runs(rid, limit=10, include_all_running=True)
        assert len(runs) == 1 and runs[0]["status"] == "cancelled"
        assert runs[0]["seat_states"]["codex"]["status"] == "cancelled"
        assert harness.providers["codex"].cancel_keys == []  # no provider turn was ever started
        assert harness.orch.wait_room_idle(rid, 0.0)  # the deletion has nothing to wait for
        assert harness.orch.ledger.get_request(request_id, scope_room_id=rid)["status"] == "failed"
    finally:
        harness.orch.end_room_deletion(rid)

    # Without the fence the same internal call registers and runs normally.
    result = harness.orch.send_message(room_id=rid, prompt="@codex Scheduled check")
    harness.gates.wait_reached(GATE)
    with harness.orch._run_lock:
        assert result["run_id"] in harness.orch._inflight_runs
    harness.gates.release(GATE)
    assert harness.orch.wait_room_idle(rid, 20.0)


def test_room_work_admission_counts_and_fences(harness):
    rid = harness.room_id
    orch = harness.orch
    assert orch.wait_room_admissions(rid, 0.0)
    with orch.room_work_admission(rid):
        assert not orch.wait_room_admissions(rid, 0.05)
    assert orch.wait_room_admissions(rid, 0.0)

    assert orch.begin_room_deletion(rid)
    assert not orch.begin_room_deletion(rid)
    with pytest.raises(RoomDeletionRejected):
        with orch.room_work_admission(rid):
            pytest.fail("admission must be refused while the room is deleting")
    orch.end_room_deletion(rid)
    with orch.room_work_admission(rid):
        pass


def _peer_run(log: EventLog, room_id: str, owner_pid: int) -> str:
    room = log.get_room(room_id)
    run = log.create_run(room_id=room_id, round_id="", mode="chat", prompt_preview="peer",
                         seat_configs=room["seat_configs"][:1])
    with log._write() as conn:
        conn.execute("UPDATE runs SET owner_pid = ? WHERE run_id = ?", (owner_pid, run["run_id"]))
    return str(run["run_id"])


def test_wait_room_idle_follows_runs_of_live_peer_processes(harness):
    rid = harness.room_id
    assert harness.orch.wait_room_idle(rid, 0.0)
    peer_run = _peer_run(harness.log, rid, os.getppid())

    # Stop must not reap a run whose owner process is alive; that process cancels it itself.
    harness.orch.stop_room_run(rid)
    assert harness.log.get_run(peer_run)["status"] == "running"
    assert not harness.orch.wait_room_idle(rid, 0.2)

    box: Dict[str, Optional[bool]] = {"idle": None}
    waiter = threading.Thread(target=lambda: box.update(idle=harness.orch.wait_room_idle(rid, 20.0)), daemon=True)
    started = time.monotonic()
    waiter.start()
    harness.log.finish_run(peer_run, status="cancelled")  # the peer finishes its run
    join_thread(waiter, "wait_room_idle")
    assert box["idle"] is True
    assert time.monotonic() - started < 20.0


def test_stop_reaps_runs_of_dead_owners_so_the_room_becomes_idle(harness):
    rid = harness.room_id
    orphan = _peer_run(harness.log, rid, DEAD_PID)
    assert harness.orch.wait_room_idle(rid, 0.0)  # no live writer
    harness.orch.stop_room_run(rid)
    assert harness.log.get_run(orphan)["status"] != "running"


# --------------------------------------------------------------------------- legacy schema migration

# `rooms` as shipped in v1.0.0, minus `default_access_mode` (rows that predate the column).
_LEGACY_ROOMS_DDL = """
CREATE TABLE rooms (
    room_id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    workspace_path TEXT NOT NULL DEFAULT '',
    conversation_id TEXT NOT NULL DEFAULT '',
    active_seats_json TEXT NOT NULL DEFAULT '["antigravity","codex","hermes"]',
    seat_configs_json TEXT NOT NULL DEFAULT '[]',
    layout TEXT NOT NULL DEFAULT 'stream',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
)
"""


def _legacy_db(path: Path, ddl: str, columns: str, values: tuple) -> None:
    con = sqlite3.connect(str(path))
    try:
        con.execute(ddl)
        con.execute(f"INSERT INTO rooms ({columns}) VALUES ({', '.join('?' * len(values))})", values)
        con.commit()
    finally:
        con.close()


def test_column_migration_defaults_legacy_rooms_to_read_only(tmp_path):
    db = tmp_path / "legacy.db"
    _legacy_db(db, _LEGACY_ROOMS_DDL, "room_id, title, created_at, updated_at", ("legacy_room", "Legacy", 1.0, 1.0))

    log = EventLog(db_path=db)
    try:
        with log._read() as conn:
            raw = conn.execute("SELECT default_access_mode FROM rooms WHERE room_id = 'legacy_room'").fetchone()
        assert raw["default_access_mode"] == "read-only"
        room = log.get_room("legacy_room")
        assert room["default_access_mode"] == "read-only"
        assert {c["access_mode"] for c in room["seat_configs"]} == {"read-only"}
    finally:
        log.close()


def test_column_migration_keeps_existing_access_modes(tmp_path):
    db = tmp_path / "v100.db"
    ddl = _LEGACY_ROOMS_DDL.replace(
        "layout TEXT NOT NULL DEFAULT 'stream',",
        "layout TEXT NOT NULL DEFAULT 'stream',\n    default_access_mode TEXT NOT NULL DEFAULT 'full-access',",
    )
    _legacy_db(db, ddl, "room_id, title, default_access_mode, created_at, updated_at",
               ("explicit_room", "Explicit", "full-access", 1.0, 1.0))

    log = EventLog(db_path=db)
    try:
        assert log.get_room("explicit_room")["default_access_mode"] == "full-access"
    finally:
        log.close()
