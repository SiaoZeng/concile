"""Room deletion over the persisted barrier (P0-3, plan Anhang C) and the fail-closed `default_access_mode`
column migration.

`delete_room` raises the room's `room.delete` barrier (no new run, seat turn or Autopilot session of the
room can start), stops its runs and deletes it only once every seat effect, coordinator effect, run and
local executor of the room settled; otherwise it gives up after a timeout, lifts the barrier and leaves
the room intact. Seat turns are
driven by the gate-controlled fake adapters from `tests/replay`; the only timing input is the
injected idle timeout of the deletion itself, never a sleep.
"""

from __future__ import annotations

import os
import re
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

import concile_server
from concile.dispatch_models import SendRequest
from concile.event_log import EventLog, default_seat_configs
from concile.i18n import t
from concile.orchestrator import ConcileOrchestrator
from concile.services.runtime import RoomDeletionRejected
from concile.redaction import normalize_workspace_path
from concile.turns.effects import AUTOPILOT, ROOM_DELETE, SEAT_TURN, EffectStore

from replay.fake_provider import ScriptedProvider, scripted_providers
from replay.gates import ReplayGates, join_thread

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
        orig_wait = self.orch.room_work.wait_room_idle

        def _wait_room_idle(room_id: str, timeout: float) -> bool:
            self.gates.mark("delete:waiting_idle")
            return orig_wait(room_id, timeout)

        monkeypatch.setattr(self.orch.room_work, "wait_room_idle", _wait_room_idle)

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
    assert harness.orch.room_work.is_room_deleting(harness.room_id)
    assert harness.providers["codex"].cancel_keys, "delete_room must stop the room's runs"

    harness.gates.release(GATE)
    reply = harness.finish(box)

    assert not reply.get("is_error"), reply
    assert reply["text"] == t("dispatch.app.room_deleted", "en", room=harness.room_id)
    assert reply["structured"]["cleanup_errors"] == []
    assert harness.log.get_room(harness.room_id) is None
    assert harness.log.get_run(run_id) is None  # cascaded only after the run had finished
    assert not harness.orch.room_work.is_room_deleting(harness.room_id)
    with harness.orch.runs.lock:
        assert run_id not in harness.orch.runs.inflight_runs


def test_delete_room_aborts_after_timeout_and_leaves_room_intact(harness):
    harness.srv.room_delete_idle_timeout = 0.3
    run_id = harness.start_streaming_turn()
    request_id = uuid.uuid4().hex

    reply = harness.dispatch(action="delete_room", room_id=harness.room_id, client_request_id=request_id)

    assert reply.get("is_error") is True
    assert reply["text"] == t("dispatch.app.room_delete_busy", "en", room=harness.room_id, seconds="0.3")
    assert harness.log.get_room(harness.room_id) is not None
    assert harness.log.get_run(run_id)["status"] == "running"
    assert not harness.orch.room_work.is_room_deleting(harness.room_id)
    journal = harness.orch.ledger.get_request(request_id, scope_room_id=harness.room_id)
    assert journal["status"] == "failed"  # refused before any state change, not `outcome_unknown`

    # The fence is lifted: the room accepts work again.
    decision = harness.dispatch(action="record_decision", room_id=harness.room_id, prompt="Keep the room")
    assert not decision.get("is_error"), decision

    harness.gates.release(GATE)
    assert harness.orch.room_work.wait_room_idle(harness.room_id, 20.0)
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
    """Scheduler jobs, slash and interaction resumption and autopilot rounds call `send_message` directly.

    `send_message` runs under room admission itself, so a fenced room refuses the call before its first
    write: no run, question event or request journal entry is created for the deleting room.
    """
    rid = harness.room_id
    request_id = uuid.uuid4().hex
    rejected = t("dispatch.app.room_deleting", "en", room=rid)
    assert harness.orch.room_work.begin_room_deletion(rid)
    try:
        with pytest.raises(RoomDeletionRejected) as err:
            harness.orch.send_message(SendRequest(room_id=rid, prompt="@codex Scheduled check", client_request_id=request_id))
        assert str(err.value) == rejected
        assert harness.log.list_runs(rid, limit=10, include_all_running=True) == []
        assert harness.log.list_events(rid) == []
        assert harness.orch.ledger.get_request(request_id, scope_room_id=rid) is None
        assert harness.providers["codex"].calls == []
        assert harness.orch.room_work.room_idle_blockers(rid) == []
        assert harness.orch.room_work.wait_room_idle(rid, 0.0)  # the deletion has nothing to wait for
    finally:
        harness.orch.room_work.end_room_deletion(rid)

    # Without the fence the same internal call registers and runs normally.
    result = harness.orch.send_message(SendRequest(room_id=rid, prompt="@codex Scheduled check"))
    harness.gates.wait_reached(GATE)
    with harness.orch.runs.lock:
        assert result["run_id"] in harness.orch.runs.inflight_runs
    harness.gates.release(GATE)
    assert harness.orch.room_work.wait_room_idle(rid, 20.0)


def test_send_message_fenced_after_admission_is_refused_at_run_registration(harness, monkeypatch):
    """The fence can rise while an admitted `send_message` prepares its run; registration refuses it.

    The check shares `_run_lock` with the run registration, so the run never registers: its persisted
    record and seats are closed as cancelled and the request is journaled as `failed`.
    """
    rid = harness.room_id
    request_id = uuid.uuid4().hex
    orig_create_run = harness.log.create_run

    def _create_run_then_fence(*args: Any, **kwargs: Any) -> Dict[str, Any]:
        run = orig_create_run(*args, **kwargs)
        assert harness.orch.room_work.begin_room_deletion(rid)  # `delete_room` fences right now
        return run

    monkeypatch.setattr(harness.log, "create_run", _create_run_then_fence)
    try:
        with pytest.raises(RoomDeletionRejected) as err:
            harness.orch.send_message(SendRequest(room_id=rid, prompt="@codex Scheduled check", client_request_id=request_id))
        assert str(err.value) == t("dispatch.app.room_deleting", "en", room=rid)
        runs = harness.log.list_runs(rid, limit=10, include_all_running=True)
        assert len(runs) == 1 and runs[0]["status"] == "cancelled"
        assert runs[0]["seat_states"]["codex"]["status"] == "cancelled"
        assert harness.providers["codex"].calls == []  # no provider turn was ever started
        assert harness.orch.room_work.room_idle_blockers(rid) == []
        assert harness.orch.room_work.wait_room_idle(rid, 0.0)
        assert harness.orch.ledger.get_request(request_id, scope_room_id=rid)["status"] == "failed"
    finally:
        harness.orch.room_work.end_room_deletion(rid)


def test_room_work_admission_counts_and_fences(harness):
    rid = harness.room_id
    orch = harness.orch
    assert orch.room_work.wait_room_idle(rid, 0.0)
    with orch.room_work_admission(rid):
        assert orch.room_work.room_idle_blockers(rid) == ["admitted_calls=1"]
        assert not orch.room_work.wait_room_idle(rid, 0.05)
    assert orch.room_work.room_idle_blockers(rid) == []
    assert orch.room_work.wait_room_idle(rid, 0.0)

    assert orch.room_work.begin_room_deletion(rid)
    assert not orch.room_work.begin_room_deletion(rid)
    with pytest.raises(RoomDeletionRejected):
        with orch.room_work_admission(rid):
            pytest.fail("admission must be refused while the room is deleting")
    assert orch.room_work.room_idle_blockers(rid) == []
    orch.room_work.end_room_deletion(rid)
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
    assert harness.orch.room_work.wait_room_idle(rid, 0.0)
    peer_run = _peer_run(harness.log, rid, os.getppid())

    # Stop must not reap a run whose owner process is alive; that process cancels it itself.
    harness.orch.stop_room_run(rid)
    assert harness.log.get_run(peer_run)["status"] == "running"
    assert not harness.orch.room_work.wait_room_idle(rid, 0.2)

    box: Dict[str, Optional[bool]] = {"idle": None}
    waiter = threading.Thread(target=lambda: box.update(idle=harness.orch.room_work.wait_room_idle(rid, 20.0)), daemon=True)
    started = time.monotonic()
    waiter.start()
    harness.log.finish_run(peer_run, status="cancelled")  # the peer finishes its run
    join_thread(waiter, "wait_room_idle")
    assert box["idle"] is True
    assert time.monotonic() - started < 20.0


def test_stop_reaps_runs_of_dead_owners_so_the_room_becomes_idle(harness):
    rid = harness.room_id
    orphan = _peer_run(harness.log, rid, DEAD_PID)
    assert harness.orch.room_work.wait_room_idle(rid, 0.0)  # no live writer
    harness.orch.stop_room_run(rid)
    assert harness.log.get_run(orphan)["status"] != "running"


# --------------------------------------------------------------------------- live steer, autopilot, rolling waves

def test_auto_live_steer_to_a_deleting_room_is_rejected(harness, monkeypatch):
    """A targeted follow-up to the busy seat would be live-steered and return before run registration."""
    rid = harness.room_id
    codex = harness.providers["codex"]
    codex.script("wait_steer")
    first = harness.dispatch(action="send", room_id=rid, prompt="@codex Refactor the module")
    assert not first.get("is_error"), first
    harness.gates.wait_passed("codex:streaming")
    rejected = t("dispatch.app.room_deleting", "en", room=rid)
    events_before = len(harness.log.list_events(rid))

    # 1. Fenced before the call: refused at admission.
    assert harness.orch.room_work.begin_room_deletion(rid)
    try:
        with pytest.raises(RoomDeletionRejected) as err:
            harness.orch.send_message(SendRequest(room_id=rid, prompt="@codex Focus on the parser"))
        assert str(err.value) == rejected
    finally:
        harness.orch.room_work.end_room_deletion(rid)

    # 2. Fenced after admission, before the live-steer early return: refused and journaled as failed.
    request_id = uuid.uuid4().hex
    orig_get_room = harness.log.get_room
    fence_on_next_lookup = threading.Event()
    fence_on_next_lookup.set()

    def _get_room_then_fence(room_id: str) -> Optional[Dict[str, Any]]:
        room = orig_get_room(room_id)
        if room_id == rid and fence_on_next_lookup.is_set():
            fence_on_next_lookup.clear()
            assert harness.orch.room_work.begin_room_deletion(rid)
        return room

    monkeypatch.setattr(harness.log, "get_room", _get_room_then_fence)
    try:
        with pytest.raises(RoomDeletionRejected) as err:
            harness.orch.send_message(SendRequest(room_id=rid, prompt="@codex Focus on the parser", client_request_id=request_id))
        assert str(err.value) == rejected
        assert harness.orch.ledger.get_request(request_id, scope_room_id=rid)["status"] == "failed"
    finally:
        harness.orch.room_work.end_room_deletion(rid)
    monkeypatch.setattr(harness.log, "get_room", orig_get_room)

    assert codex.steers == []
    assert len(harness.log.list_events(rid)) == events_before  # no steer note, no question event
    assert len(harness.log.list_runs(rid, limit=10, include_all_running=True)) == 1

    # Without the fence the same follow-up is live-steered into the running turn.
    steered = harness.orch.send_message(SendRequest(room_id=rid, prompt="@codex Focus on the parser"))
    assert steered.get("live_steered") is True
    harness.gates.release(GATE)
    assert harness.orch.room_work.wait_room_idle(rid, 20.0)


_CONTINUE = 'Parser drafted.\n[CONCILE_STATUS status=continue reason="write the parser tests next"]'
_DONE = 'Done.\n[CONCILE_STATUS status=done reason="{}"]'
COORD_GATE = "coord:between_rounds"


def _seat(handle: str, provider: str) -> Dict[str, Any]:
    return {"handle": handle, "provider": provider, "label": handle.capitalize(), "model": f"{provider}-m1",
            "effort": "medium", "access_mode": "full-access", "enabled": True}


class AutopilotDeleteHarness(DeleteHarness):
    """Autopilot `complete` room driven by gated fake seats; records every write after the deletion."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, gates: List[str],
                 seats: List[Dict[str, Any]]) -> None:
        monkeypatch.setenv("CONCILE_DATA_DIR", str(tmp_path / "data"))
        monkeypatch.setenv("CONCILE_LANG", "en")
        for var in ("CONCILE_TURN_TIMEOUT", "CONCILE_TURN_MAX_TIMEOUT", "CONCILE_IDLE_TIMEOUT", "CONCILE_GOAL_TIMEOUT"):
            monkeypatch.delenv(var, raising=False)
        ws = tmp_path / "ws"
        ws.mkdir()
        self.gates = ReplayGates(gates)
        self.providers = scripted_providers(self.gates)
        self.log = EventLog(db_path=tmp_path / "concile.db")
        self.orch = ConcileOrchestrator(event_log=self.log, **self.providers)
        # No coalescing window: gates alone decide which completions share a batch.
        self.orch.autopilot.rolling_grace_s = 0.0
        self.srv = concile_server.ConcileServer(self.orch)
        self.room_id = self.log.create_room(
            title="Autopilot delete", workspace_path=normalize_workspace_path(str(ws)), seat_configs=seats,
            default_access_mode="read-only", auto_mode="complete", auto_max_rounds=5,
        )["room_id"]
        self.deleted = threading.Event()
        self.late_writes: List[str] = []

        def _recording(name: str, orig: Any) -> Any:
            def _call(*args: Any, **kwargs: Any) -> Any:
                if self.deleted.is_set():
                    self.late_writes.append(name)
                return orig(*args, **kwargs)
            return _call

        for name in ("create_run", "finish_run"):
            monkeypatch.setattr(self.log, name, _recording(name, getattr(self.log, name)))
        monkeypatch.setattr(self.log.coalescer, "update_seat",
                            _recording("update_seat", self.log.coalescer.update_seat))
        orig_append = _recording("append_event", self.log.append_event)

        def _append_event(*args: Any, **kwargs: Any) -> Dict[str, Any]:
            meta = kwargs.get("metadata") if isinstance(kwargs.get("metadata"), dict) else {}
            if str(meta.get("autopilot_event") or "").startswith("continue") and self.gates.is_gate(COORD_GATE):
                # The coordinator announces its next round: hold it between two rounds.
                self.gates.before(COORD_GATE)
            ev = orig_append(*args, **kwargs)
            if meta.get("reason_code"):
                self.gates.mark(f"note:{meta['reason_code']}")
            return ev

        monkeypatch.setattr(self.log, "append_event", _append_event)
        orig_wait = self.orch.room_work.wait_room_idle

        def _wait_room_idle(room_id: str, timeout: float) -> bool:
            self.gates.mark("delete:waiting_idle")
            return orig_wait(room_id, timeout)

        monkeypatch.setattr(self.orch.room_work, "wait_room_idle", _wait_room_idle)

    def finish_delete(self, box: Dict[str, Any]) -> Dict[str, Any]:
        reply = self.finish(box)
        if not reply.get("is_error"):
            self.deleted.set()
        return reply

    def assert_room_gone_without_late_writes(self) -> None:
        rid = self.room_id
        assert self.log.get_room(rid) is None
        assert self.orch.room_work.room_idle_blockers(rid) == []
        assert not self.orch.room_work.is_room_deleting(rid)
        with self.log._read() as conn:
            for table in ("events", "runs"):
                count = conn.execute(f"SELECT COUNT(*) FROM {table} WHERE room_id = ?", (rid,)).fetchone()[0]
                assert count == 0, (table, count)
        assert self.late_writes == []


@pytest.fixture
def autopilot_factory(tmp_path, monkeypatch):
    made: List[AutopilotDeleteHarness] = []

    def _make(gates: List[str], seats: Optional[List[Dict[str, Any]]] = None) -> AutopilotDeleteHarness:
        h = AutopilotDeleteHarness(tmp_path, monkeypatch, gates=gates,
                                   seats=seats or [_seat("codex", "codex"), _seat("pi", "pi")])
        made.append(h)
        return h

    yield _make
    for h in made:
        h.close()


def _start_rolling_wave_two(h: AutopilotDeleteHarness) -> None:
    """Wave 1: @codex `continue` rolls into wave 2 (held at `codex:hold2`) while @pi is held in wave 1."""
    codex, pi = h.providers["codex"], h.providers["pi"]
    codex.script("reply", text=_CONTINUE)
    codex.script("reply", text=_DONE.format("parser and tests complete"), gate="codex:hold2")
    pi.script("reply", text=_DONE.format("documentation complete"), gate="pi:hold")
    out = h.orch.send_message(SendRequest(room_id=h.room_id, prompt="Build the parser and document it"))
    assert out["autopilot"]["active"] is True
    h.gates.wait_reached("codex:hold2")
    h.gates.wait_reached("pi:hold")


def test_delete_room_during_rolling_wave_waits_for_open_wave_futures(autopilot_factory):
    h = autopilot_factory(["codex:hold2", "pi:hold"])
    rid = h.room_id
    _start_rolling_wave_two(h)
    blockers = h.orch.room_work.room_idle_blockers(rid)
    # Wave 1 @pi and wave 2 @codex hold their seat effects; the coordinator holds its `room.autopilot` effect.
    assert "seat_effects=2" in blockers and "autopilot_effects=1" in blockers, blockers

    box = h.delete_async()
    h.gates.wait_passed("delete:waiting_idle")
    assert h.providers["codex"].cancel_keys and h.providers["pi"].cancel_keys, "deletion must stop both waves"
    h.gates.release("codex:hold2")
    h.gates.wait_passed("codex:returning#2")
    # @pi's wave-1 future is still open: the room must still exist.
    assert h.log.get_room(rid) is not None
    assert h.orch.room_work.is_room_deleting(rid)

    h.gates.release("pi:hold")
    reply = h.finish_delete(box)
    assert not reply.get("is_error"), reply
    assert len(h.providers["codex"].calls) == 2  # no third wave after the stop
    assert len(h.providers["pi"].calls) == 1
    h.assert_room_gone_without_late_writes()


def test_delete_room_barrier_settles_every_effect_of_both_waves_and_the_coordinator(autopilot_factory, monkeypatch):
    """Concurrent deletion vs a rolling wave plus its coordinator: under the barrier nothing new is claimed
    (this owner or a peer), and the room is deleted only after every seat and coordinator effect settled."""
    h = autopilot_factory(["codex:hold2", "pi:hold"])
    rid = h.room_id
    _start_rolling_wave_two(h)
    at_delete: List[Dict[str, Any]] = []
    orig_delete = h.log.delete_room

    def _delete_room(room_id: str, *args: Any, **kwargs: Any) -> Any:
        with h.log._read() as conn:
            at_delete.extend(dict(r) for r in conn.execute(
                "SELECT kind, seat_handle, status, owner_id FROM effects WHERE room_id = ? ORDER BY created_at",
                (room_id,)))
        return orig_delete(room_id, *args, **kwargs)

    monkeypatch.setattr(h.log, "delete_room", _delete_room)
    box = h.delete_async()
    h.gates.wait_passed("delete:waiting_idle")
    barrier = h.orch.effects.barrier(rid)
    assert barrier is not None and barrier["kind"] == ROOM_DELETE and barrier["owner_id"] == h.orch.owner_id
    rejected = t("dispatch.app.room_deleting", "en", room=rid)
    reply = h.dispatch(action="send", room_id=rid, prompt="@codex One more thing")
    assert reply.get("is_error") is True and reply["text"] == rejected, reply
    # No claim under the barrier: neither a seat turn nor a new Autopilot session, from any owner.
    peer = EffectStore(h.log, "proc_peer_4b0001")
    with pytest.raises(RoomDeletionRejected, match=re.escape(rejected)):
        h.orch.effects.seat_turn(rid, "codex", "run_late").claim()
    with pytest.raises(RoomDeletionRejected, match=re.escape(rejected)):
        peer.seat_turn(rid, "pi", "run_peer").claim()
    with pytest.raises(RoomDeletionRejected):
        h.log.create_run(room_id=rid, round_id="", mode="chat", prompt_preview="late session",
                         seat_configs=[_seat("codex", "codex")], admission=peer.run_admission(rid, coordinator=True))

    h.gates.release("codex:hold2")
    h.gates.wait_passed("codex:returning#2")
    assert h.log.get_room(rid) is not None  # @pi's wave-1 seat effect is still running
    h.gates.release("pi:hold")
    reply = h.finish_delete(box)
    assert not reply.get("is_error"), reply

    lanes = {(r["kind"], r["seat_handle"].split(":", 1)[0] if r["seat_handle"] else None, r["status"])
             for r in at_delete}
    open_lanes = [r for r in at_delete if r["kind"] != ROOM_DELETE and r["status"] in ("pending", "running")]
    assert open_lanes == [], at_delete
    assert {(k, lane) for k, lane, _ in lanes} >= {(SEAT_TURN, "codex"), (SEAT_TURN, "pi"), (AUTOPILOT, "#autopilot"),
                                                  (ROOM_DELETE, None)}
    assert [r["status"] for r in at_delete if r["kind"] == ROOM_DELETE] == ["running"]  # claimed, deleted with the room
    h.assert_room_gone_without_late_writes()
    with h.log._read() as conn:
        assert conn.execute("SELECT COUNT(*) FROM effects WHERE room_id = ?", (rid,)).fetchone()[0] == 0


def test_delete_room_during_rolling_wave_rejects_after_timeout(autopilot_factory):
    h = autopilot_factory(["codex:hold2", "pi:hold"])
    rid = h.room_id
    h.srv.room_delete_idle_timeout = 0.3
    _start_rolling_wave_two(h)

    reply = h.dispatch(action="delete_room", room_id=rid)
    assert reply.get("is_error") is True
    assert reply["text"] == t("dispatch.app.room_delete_busy", "en", room=rid, seconds="0.3")
    assert h.log.get_room(rid) is not None
    assert not h.orch.room_work.is_room_deleting(rid)

    h.gates.release("codex:hold2")
    h.gates.release("pi:hold")
    assert h.orch.room_work.wait_room_idle(rid, 20.0)
    assert h.orch.room_work.room_idle_blockers(rid) == []
    # The aborted deletion stopped the autopilot (`user_stop`); the room stays usable.
    notes = [e for e in h.log.list_events(rid) if (e.get("metadata") or {}).get("reason_code") == "user_stop"]
    assert notes, "the coordinator must end as on a user stop"


def test_rolling_wave_submitted_after_the_fence_starts_no_seat(autopilot_factory, monkeypatch):
    """The fence rises between the wave's run registration and its seat submission."""
    h = autopilot_factory(["pi:hold"])
    rid = h.room_id
    codex, pi = h.providers["codex"], h.providers["pi"]
    codex.script("reply", text=_CONTINUE)
    pi.script("reply", text=_DONE.format("documentation complete"), gate="pi:hold")
    orig_watch = h.orch.rooms.ensure_cancel_watcher
    registered: List[str] = []

    def _registered_then_fence() -> None:
        # `_register_wave` ends here: the wave's run is registered, its seats are not submitted yet.
        orig_watch()
        registered.append(rid)
        if len(registered) == 2:  # wave 2 (launched by the Autopilot coordinator)
            assert h.orch.room_work.begin_room_deletion(rid)
            h.gates.mark("fence:raised")

    monkeypatch.setattr(h.orch.rooms, "ensure_cancel_watcher", _registered_then_fence)
    try:
        h.orch.send_message(SendRequest(room_id=rid, prompt="Build the parser and document it"))
        h.gates.wait_passed("fence:raised")
        h.gates.release("pi:hold")
        assert h.orch.room_work.wait_room_idle(rid, 20.0)

        assert len(codex.calls) == 1  # wave 2 never started its seat
        rejected = t("dispatch.app.room_deleting", "en", room=rid)
        refused = [r for r in h.log.list_runs(rid, limit=10)
                   if (r["seat_states"].get("codex") or {}).get("error") == rejected]
        assert len(refused) == 1 and refused[0]["seat_states"]["codex"]["status"] == "cancelled"
        assert all(r["status"] != "running" for r in h.log.list_runs(rid, limit=10, include_all_running=True))
        assert h.orch.room_work.room_idle_blockers(rid) == []
    finally:
        h.orch.room_work.end_room_deletion(rid)


def test_delete_room_while_autopilot_coordinator_is_between_rounds(autopilot_factory):
    """Between two rounds no run is in flight, yet the coordinator would still start the next one."""
    h = autopilot_factory([COORD_GATE], seats=[_seat("codex", "codex")])
    rid = h.room_id
    codex = h.providers["codex"]
    codex.script("reply", text=_CONTINUE)
    codex.default_text = _DONE.format("parser complete")
    h.orch.send_message(SendRequest(room_id=rid, prompt="Build the parser"))
    h.gates.wait_reached(COORD_GATE)
    blockers = h.orch.room_work.room_idle_blockers(rid)
    assert blockers == ["run_executors=1", "autopilot_effects=1"], blockers
    assert not h.orch.room_work._room_has_live_writer(rid)  # the persisted runs alone look idle

    box = h.delete_async()
    h.gates.wait_passed("delete:waiting_idle")
    assert h.log.get_room(rid) is not None
    h.gates.release(COORD_GATE)  # the coordinator's next round is refused by the fence
    reply = h.finish_delete(box)
    assert not reply.get("is_error"), reply
    assert len(codex.calls) == 1
    h.assert_room_gone_without_late_writes()


# --------------------------------------------------------------------------- a wave that fails to open


def _open_effects(log: EventLog, room_id: str) -> List[Dict[str, Any]]:
    with log._read() as conn:
        return [dict(r) for r in conn.execute(
            "SELECT kind, status FROM effects WHERE room_id = ? AND status IN ('pending', 'running')", (room_id,))]


def _assert_nothing_left_registered(orch: ConcileOrchestrator, room_id: str) -> None:
    with orch.runs.lock:
        assert orch.runs.inflight_runs == {} and orch.runs.run_events == {}
        assert room_id not in orch.runs.room_cancel_events
        assert list(orch.autopilot.sessions_locked(room_id)) == []


@pytest.mark.parametrize("auto_mode", ["off", "complete"])
@pytest.mark.parametrize("stage", ["reserve", "register"])
def test_a_wave_that_fails_to_open_after_its_run_was_created_leaves_nothing_running(harness, monkeypatch, stage,
                                                                                   auto_mode):
    """`open_wave` is compensated from `create_run` on: a failure while reserving the goal attempts and
    journaling the request (`capture_workspace_anchor`, ledger) or after the run was registered (cancel watcher,
    serial peers, timers) finishes the run as `error` with a localized seat note, settles the session's
    `room.autopilot` effect, undoes the registration and fails the request journal, so the room can be deleted
    at once (the run used to stay `running` with this live PID and the effect open: deletion timed out busy)."""
    rid = harness.room_id
    harness.log.ensure_room(room_id=rid, auto_mode=auto_mode)
    if stage == "reserve":
        boom: Exception = OSError("workspace anchor failed")
        target: Any = harness.orch.turns
        name = "_reserve_goal_attempts"
    else:
        boom = RuntimeError("cancel watcher failed")
        target, name = harness.orch.rooms, "ensure_cancel_watcher"

    def _fail(*_args: Any, **_kwargs: Any) -> Any:
        raise boom

    monkeypatch.setattr(target, name, _fail)
    reply = harness.dispatch(action="send", room_id=rid, prompt="@codex Summarize the plan", client_request_id="req_1")
    assert harness.orch.ledger.get_request("req_1", scope_room_id=rid)["status"] == "failed"
    if stage == "reserve":  # the journal names no run yet: the receipt is the error
        assert reply.get("is_error") is True, reply
    else:  # the receipt shows the failed run and its seat note
        assert (reply["structured"]["request_status"], reply["structured"]["run"]["status"]) == ("failed", "error")
    runs = harness.log.list_runs(rid, include_all_running=True)
    assert [r["status"] for r in runs] == ["error"]
    seat = runs[0]["seat_states"]["codex"]
    assert (seat["status"], seat["error"]) == ("error", t("error.not_started", "en", error=str(boom)))
    assert _open_effects(harness.log, rid) == []
    assert not harness.orch.room_work._room_has_live_writer(rid)
    _assert_nothing_left_registered(harness.orch, rid)
    assert harness.providers["codex"].calls == []
    harness.srv.room_delete_idle_timeout = 2.0
    deleted = harness.dispatch(action="delete_room", room_id=rid)
    assert not deleted.get("is_error"), deleted
    assert harness.log.get_room(rid) is None


def test_a_follow_up_wave_that_fails_to_open_ends_the_session_with_its_run_finished(autopilot_factory, monkeypatch):
    """The same for a wave the Autopilot coordinator launches (`launch_autopilot_wave` -> `open_wave`): its run
    is finished, the session ends `seat_error` and settles its effect, and the room can be deleted."""
    h = autopilot_factory([], seats=[_seat("codex", "codex")])
    rid = h.room_id
    h.providers["codex"].script("reply", text=_CONTINUE)
    orig_reserve = h.orch.turns._reserve_goal_attempts
    calls: List[int] = []

    def _second_fails(*args: Any, **kwargs: Any) -> Any:
        calls.append(1)
        if len(calls) == 2:
            raise OSError("workspace anchor failed")
        return orig_reserve(*args, **kwargs)

    monkeypatch.setattr(h.orch.turns, "_reserve_goal_attempts", _second_fails)
    out = h.orch.send_message(SendRequest(room_id=rid, prompt="Build the parser", wait_seconds=60))
    assert out["autopilot"]["stop_reason"] == "seat_error"
    runs = h.log.list_runs(rid, include_all_running=True)
    assert sorted(r["status"] for r in runs) == ["completed", "error"]
    failed = next(r for r in runs if r["status"] == "error")
    assert failed["seat_states"]["codex"]["error"] == t("error.not_started", "en", error="workspace anchor failed")
    assert _open_effects(h.log, rid) == []
    assert not h.orch.room_work._room_has_live_writer(rid)
    _assert_nothing_left_registered(h.orch, rid)
    assert len(h.providers["codex"].calls) == 1
    h.srv.room_delete_idle_timeout = 2.0
    reply = h.dispatch(action="delete_room", room_id=rid)
    assert not reply.get("is_error"), reply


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
        # Seats synthesized for a legacy room keep the explicit product defaults of new seats
        # (`default_seat_configs`, decision E-2 of the sota-1.2 delta); only the room default fails closed.
        by_handle = {c["handle"]: c["access_mode"] for c in default_seat_configs()}
        assert {c["handle"]: c["access_mode"] for c in room["seat_configs"]} == by_handle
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
