"""Queued turns of one seat: FIFO start order and coalescing into one provider turn.

Live finding (2026-12-08): while a seat ran a 70-minute turn, every further user message of the room queued its
own turn for that seat. The waiters polled a plain lock, so they started in random order, and each started a
full provider turn although the first of them had already received every pending message.
"""

from __future__ import annotations

import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from concile.dispatch_models import SendRequest
from concile.event_log import EventLog
from concile.orchestrator import ConcileOrchestrator
from concile.services.runtime import FifoSeatLock
from concile.turns.plan import coalescing_reply, queued_turn_coalescible

DONE = '[CONCILE_STATUS status=done reason="answered"]'


class _GatedStub:
    """One-shot provider stub: the first turn blocks on `gate`; every turn records its prompt."""

    def __init__(self, provider: str, *, gate: Optional[threading.Event] = None, suffix: str = "") -> None:
        self.provider = provider
        self.gate = gate
        self.suffix = suffix
        self.started = threading.Event()
        self.prompts: List[str] = []
        self._lock = threading.Lock()

    def run_turn(self, prompt: str, **kwargs: Any) -> Dict[str, Any]:
        with self._lock:
            self.prompts.append(prompt)
            n = len(self.prompts)
        on_bound = kwargs.get("on_session_bound")
        if callable(on_bound):
            on_bound(f"sess-{self.provider}", f"{self.provider}_stub")
        on_delivered = kwargs.get("on_context_delivered")
        if callable(on_delivered):
            on_delivered()
        self.started.set()
        if n == 1 and self.gate is not None:
            assert self.gate.wait(timeout=15.0)
        return {"transport": f"{self.provider}_stub", "thread_id": f"sess-{self.provider}",
                "model": kwargs.get("model") or "stub-model", "response": f"{self.provider} answer {n}\n{self.suffix}",
                "usage": {}}

    def close(self) -> None:
        return None


def _seat(handle: str, provider: str) -> Dict[str, Any]:
    return {"handle": handle, "provider": provider, "model": "stub-model", "effort": "high", "enabled": True,
            "access_mode": "full-access"}


def _wait(predicate: Any, what: str, timeout: float = 15.0) -> Any:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.02)
    raise AssertionError(f"timed out waiting for {what}")


def _seat_state(log: EventLog, run_id: str, handle: str) -> Dict[str, Any]:
    return ((log.get_run(run_id) or {}).get("seat_states") or {}).get(handle) or {}


def _run_done(log: EventLog, run_id: str) -> Dict[str, Any]:
    return _wait(lambda: (lambda r: r if r and r["status"] != "running" else None)(log.get_run(run_id)),
                 f"run {run_id}")


def _open_effects(log: EventLog, room_id: str) -> List[Dict[str, Any]]:
    with log._read() as conn:
        rows = conn.execute("SELECT kind, seat_handle, status FROM effects WHERE room_id = ? "
                            "AND status IN ('pending', 'running')", (room_id,)).fetchall()
    return [dict(r) for r in rows]


def _effects(log: EventLog, room_id: str, kind: str) -> List[Dict[str, Any]]:
    with log._read() as conn:
        rows = conn.execute("SELECT seat_handle, status, payload_json FROM effects WHERE room_id = ? AND kind = ?",
                            (room_id, kind)).fetchall()
    return [dict(r) for r in rows]


@pytest.fixture()
def queue_room(tmp_path, monkeypatch):
    """A room whose @astra seat is busy with a gated first turn; `build(auto_mode)` creates it."""
    monkeypatch.setenv("CONCILE_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("CONCILE_LANG", "en")
    made: List[Any] = []

    def build(*, auto_mode: str = "off", with_peer: bool = False):
        gate = threading.Event()
        slow = _GatedStub("claude", gate=gate, suffix=DONE)
        fast = _GatedStub("hermes", suffix=DONE)
        log = EventLog(tmp_path / "concile.db")
        orch = ConcileOrchestrator(event_log=log, claude=slow, hermes=fast)
        seats = [_seat("astra", "claude")] + ([_seat("neon", "hermes")] if with_peer else [])
        room = log.create_room(title="Seat queue", workspace_path=str(tmp_path), seat_configs=seats,
                               default_access_mode="full-access", auto_mode=auto_mode, auto_max_rounds=4)
        made.append((gate, orch, log))
        return gate, slow, fast, log, orch, room["room_id"]

    yield build
    for gate, orch, log in made:
        gate.set()
        orch.close()
        log.close()


def _queue_behind_busy_seat(log: EventLog, orch: ConcileOrchestrator, slow: _GatedStub, rid: str,
                            prompts: List[str]) -> List[str]:
    """Start the gated first turn of @astra, then queue one run per prompt behind it (oldest first)."""
    first = orch.send_message(SendRequest(room_id=rid, prompt="first long task", wait_seconds=0))
    assert slow.started.wait(timeout=10.0)
    run_ids = [first["run_id"]]
    for text in prompts:
        out = orch.send_message(SendRequest(room_id=rid, prompt=text, wait_seconds=0))
        assert not out.get("queued_guidance") and not out.get("live_steered")
        run_ids.append(out["run_id"])
    lock = orch.seat_locks.get(rid, "astra")
    _wait(lambda: lock.queued() == len(prompts), "every queued turn to wait for @astra")
    for run_id in run_ids[1:]:
        _wait(lambda r=run_id: _seat_state(log, r, "astra").get("status") == "queued", f"{run_id} queued")
    return run_ids


# --------------------------------------------------------------------------- FIFO lock


def test_fifo_seat_lock_grants_in_queue_order_and_refuses_barging() -> None:
    lock = FifoSeatLock()
    assert lock.try_acquire()
    late, early = lock.enqueue(7), lock.enqueue(3)  # arrival order differs from creation order
    assert not lock.try_acquire()  # a newcomer never barges past waiters
    lock.release()
    assert not lock.wait_turn(late, 0.01)  # `early` was created first
    assert lock.wait_turn(early, 0.01)
    lock.release()
    assert lock.wait_turn(late, 0.01)
    lock.release()
    withdrawn = lock.enqueue(1)
    kept = lock.enqueue(2)
    lock.withdraw(withdrawn)
    assert lock.wait_turn(kept, 0.01) and lock.queued() == 0
    lock.release()
    with pytest.raises(RuntimeError):
        lock.release()
    with lock:  # `threading.Lock` protocol for holders outside the turn engine
        assert lock.locked() and not lock.acquire(blocking=False)
    assert not lock.locked()


def test_fifo_seat_lock_wakes_threads_in_order() -> None:
    lock = FifoSeatLock()
    assert lock.try_acquire()
    order: List[int] = []
    tickets = {n: lock.enqueue(n) for n in (5, 1, 4, 2, 3)}

    def waiter(n: int) -> None:
        while not lock.wait_turn(tickets[n], 0.05):
            pass
        order.append(n)
        lock.release()

    threads = [threading.Thread(target=waiter, args=(n,)) for n in (5, 1, 4, 2, 3)]
    for th in threads:
        th.start()
    lock.release()
    for th in threads:
        th.join(timeout=5.0)
    assert order == [1, 2, 3, 4, 5]


# --------------------------------------------------------------------------- pure decisions


_PLAIN = dict(mode="chat", has_question=True, is_btw=False, workflow_turn=False, verifier=False, has_goal=False,
              slash=False, attachments=False, scheduled=False, autopilot_continuation=False)


@pytest.mark.parametrize("override", [
    {"is_btw": True}, {"workflow_turn": True}, {"verifier": True}, {"has_goal": True}, {"slash": True},
    {"attachments": True}, {"scheduled": True}, {"autopilot_continuation": True}, {"has_question": False},
    {"mode": "discuss"},
])
def test_only_plain_chat_turns_coalesce(override: Dict[str, Any]) -> None:
    assert queued_turn_coalescible(**_PLAIN)
    assert not queued_turn_coalescible(**{**_PLAIN, **override})


def test_coalescing_reply_requires_the_question_and_every_note_delivered() -> None:
    def reply(seq: int, delivered: Any) -> Dict[str, Any]:
        return {"seq": seq, "metadata": {"run_id": f"run_{seq}", "delivered_seqs": delivered}}

    earlier = reply(20, [5, 9])  # answered before the question arrived
    answer = reply(30, [9, 12, 14])
    assert coalescing_reply([12], [earlier, answer]) is answer
    assert coalescing_reply([12, 14], [answer]) is answer
    assert coalescing_reply([12, 16], [answer]) is None  # a note the answer did not carry
    assert coalescing_reply([12, 16], [answer, reply(40, [16])]) is answer
    assert coalescing_reply([12, 0], [answer]) is None  # an unpublished note
    assert coalescing_reply([12], [reply(30, None), {"seq": 31}]) is None  # replies without provenance
    assert coalescing_reply([12], [reply(30, ["12", True])]) is None
    assert coalescing_reply([], [answer]) is None


# --------------------------------------------------------------------------- integration


def test_queued_turns_start_fifo_and_coalesce_into_one_provider_turn(queue_room) -> None:
    gate, slow, _fast, log, orch, rid = queue_room()
    first, oldest, *later = _queue_behind_busy_seat(
        log, orch, slow, rid, ["second: use Q8", "third: write findings as md", "fourth: option 3 sequential?"])
    gate.set()
    for run_id in (first, oldest, *later):
        assert _run_done(log, run_id)["status"] == "completed"

    # Exactly one provider turn after the long one, started by the OLDEST queued run, carrying every message.
    assert len(slow.prompts) == 2
    for text in ("second: use Q8", "third: write findings as md", "fourth: option 3 sequential?"):
        assert text in slow.prompts[1]
    oldest_state = _seat_state(log, oldest, "astra")
    answer = next(e for e in log.list_events(rid, limit=100) if e["event_id"] == oldest_state["event_id"])
    assert answer["metadata"]["run_id"] == oldest and "coalesced_into" not in oldest_state
    assert answer["metadata"]["delivered_seqs"]  # the reply records what its turn delivered (I7)

    # The later runs end `completed` without a turn of their own, pointing to the answer.
    notes = [e for e in log.list_events(rid, limit=100) if (e.get("metadata") or {}).get("coalesced_turn")]
    assert sorted(n["metadata"]["run_id"] for n in notes) == sorted(later)
    for run_id in later:
        state = _seat_state(log, run_id, "astra")
        assert state["status"] == "completed" and not state.get("error")
        assert state["coalesced_into"] == oldest and state["event_id"] == answer["event_id"]
    for note in notes:
        assert note["metadata"]["answered_by_run_id"] == oldest
        assert note["metadata"]["answer_event_id"] == answer["event_id"]
        assert oldest in note["content"] and "@astra" in note["content"]

    # No seat effect for the coalesced runs; nothing left open.
    turn_runs = sorted(e["payload_json"] for e in _effects(log, rid, "seat.turn.start"))
    assert len(turn_runs) == 2 and all(r not in "".join(turn_runs) for r in later)
    assert _open_effects(log, rid) == []
    lock = orch.seat_locks.get(rid, "astra")
    assert lock.queued() == 0 and not lock.locked()

    # The coalescing note is housekeeping: the next turn neither re-projects it nor re-answers the messages.
    out = orch.send_message(SendRequest(room_id=rid, prompt="fifth: anything else?", wait_seconds=10))
    assert out["run"]["status"] == "completed" and len(slow.prompts) == 3
    assert "already answered" not in slow.prompts[2] and "second: use Q8" not in slow.prompts[2]


def test_a_note_attached_after_the_answer_still_runs_its_turn(queue_room) -> None:
    gate, slow, _fast, log, orch, rid = queue_room()
    _first, oldest, later = _queue_behind_busy_seat(log, orch, slow, rid, ["second", "third"])
    hold = threading.Event()
    seat_turns = orch.seat_locks.get(rid, "astra")
    real_release = seat_turns.release

    def release_after_note() -> None:
        # When the oldest queued turn finishes, attach a note to the last queued run before its seat starts.
        if hold.is_set() is False and _seat_state(log, oldest, "astra").get("status") == "completed":
            hold.set()
            note = orch.steer_seat(rid, "late note for the third", seat_handle="astra", run_id=later)
            assert note.get("queued") is True
        real_release()

    seat_turns.release = release_after_note  # type: ignore[method-assign]
    gate.set()
    assert _run_done(log, later)["status"] == "completed"
    assert hold.is_set()
    # The answer of the oldest run carried "third" but not the late note: the last run still ran its own turn.
    assert len(slow.prompts) == 3 and "late note for the third" in slow.prompts[2]
    assert "coalesced_into" not in _seat_state(log, later, "astra")


def test_coalesced_runs_close_their_autopilot_sessions_without_extra_rounds(queue_room) -> None:
    gate, slow, fast, log, orch, rid = queue_room(auto_mode="complete", with_peer=True)
    runs = _queue_behind_busy_seat(log, orch, slow, rid, ["second", "third", "fourth"])
    for run_id in runs:
        _wait(lambda r=run_id: _seat_state(log, r, "neon").get("status") == "completed", f"@neon in {run_id}")
    gate.set()
    for run_id in runs:
        assert _run_done(log, run_id)["status"] == "completed"
    _wait(lambda: not _open_effects(log, rid), "every effect of the room to settle")
    sessions = _effects(log, rid, "room.autopilot")
    assert len(sessions) == 4 and all(s["status"] in ("done", "cancelled") for s in sessions)
    # No session started another round: the four user runs are all there is, and every provider turn belongs
    # to a seat that did not coalesce (the busy seat: the long turn plus one turn for the three queued runs).
    assert len(log.list_runs(rid, limit=20)) == 4
    assert len(slow.prompts) == 2
    assert [_seat_state(log, r, "astra").get("coalesced_into") for r in runs[2:]] == [runs[1], runs[1]]
    assert len(fast.prompts) == sum(1 for r in runs if not _seat_state(log, r, "neon").get("coalesced_into"))


def test_stop_of_a_queued_seat_still_cancels_it_and_frees_its_place(queue_room) -> None:
    gate, slow, _fast, log, orch, rid = queue_room()
    _first, stopped, later = _queue_behind_busy_seat(log, orch, slow, rid, ["second", "third"])
    orch.stop_room_run(rid, run_id=stopped, seat_handles=["astra"])
    assert _run_done(log, stopped)["status"] == "cancelled"
    lock = orch.seat_locks.get(rid, "astra")
    _wait(lambda: lock.queued() == 1, "the stopped turn to leave the queue")
    gate.set()
    assert _run_done(log, later)["status"] == "completed"
    # The stopped run's message was never answered by its own turn; the next queued turn ran and carried it.
    assert len(slow.prompts) == 2 and "second" in slow.prompts[1] and "third" in slow.prompts[1]
    assert "coalesced_into" not in _seat_state(log, later, "astra")
    assert lock.queued() == 0 and not lock.locked() and _open_effects(log, rid) == []


def test_queued_slash_and_btw_turns_never_coalesce(queue_room) -> None:
    gate, slow, _fast, log, orch, rid = queue_room()
    _first, plain, compact = _queue_behind_busy_seat(log, orch, slow, rid, ["second", "/compact"])
    side = orch.send_message(SendRequest(room_id=rid, prompt="/btw quick question?", wait_seconds=0))
    gate.set()
    for run_id in (plain, compact, side["run_id"]):
        _run_done(log, run_id)
    # The queued slash command and the `/btw` run their own turns although the plain message's turn came first.
    for run_id in (compact, side["run_id"]):
        assert "coalesced_into" not in _seat_state(log, run_id, "astra")
    assert not [e for e in log.list_events(rid, limit=100) if (e.get("metadata") or {}).get("coalesced_turn")]
    assert len(slow.prompts) == 4, slow.prompts


def test_waiters_leave_the_executor_available_for_unrelated_rooms(queue_room, tmp_path):
    gate, slow, fast, log, orch, rid = queue_room()
    separate = tmp_path / "other"
    separate.mkdir()
    other = log.create_room(title="Independent", workspace_path=str(separate),
                            seat_configs=[_seat("neon", "hermes")], default_access_mode="full-access")
    runs = _queue_behind_busy_seat(log, orch, slow, rid, [f"message {i}" for i in range(23)])
    try:
        probe = orch.send_message(SendRequest(room_id=other["room_id"], prompt="Independent", wait_seconds=0))
        assert fast.started.wait(3), "waiting for one seat occupied the entire shared executor"
        assert _run_done(log, probe["run_id"])["status"] == "completed"
        assert len(slow.prompts) == 1
    finally:
        gate.set()
    for run_id in runs:
        assert _run_done(log, run_id)["status"] == "completed"
    assert not _open_effects(log, rid)


def test_coalesced_incomplete_replies_keep_the_warning_and_instance(queue_room, monkeypatch):
    gate, slow, _, log, orch, rid = queue_room()
    real_turn = slow.run_turn

    def truncated(*args, **kwargs):
        return {**real_turn(*args, **kwargs), "incomplete": True, "stop_reason": "max_tokens"}

    monkeypatch.setattr(slow, "run_turn", truncated)
    _, oldest, last = _queue_behind_busy_seat(log, orch, slow, rid, ["second", "third"])
    gate.set()
    assert _run_done(log, last)["status"] == "completed"
    events = log.list_events(rid)
    reply = next(e for e in events if e["kind"] == "proposal" and e["metadata"]["run_id"] == oldest)
    assert reply["metadata"]["instance"] == "claude"
    assert reply["metadata"]["incomplete"] is True
    note = next(e for e in events if e["metadata"].get("coalesced_turn"))
    assert note["metadata"]["incomplete"] is True and "incomplete" in note["content"].lower()
    assert len(slow.prompts) == 2


def test_fifo_withdraw_and_grant_resolve_once_outside_lock() -> None:
    lock = FifoSeatLock()
    events = []
    assert lock.try_acquire()
    first, second = lock.enqueue(1), lock.enqueue(2)
    lock.when_ready(first, lambda granted: events.append((1, granted, lock.queued())))
    lock.when_ready(second, lambda granted: events.append((2, granted, lock.queued())))
    lock.withdraw(first)
    lock.release()
    lock.withdraw(second)
    assert events == [(1, False, 1), (2, True, 0)]
    assert lock.locked() and not lock.try_acquire()
    lock.release()


def test_fifo_synchronous_release_chain_has_bounded_stack() -> None:
    lock = FifoSeatLock()
    assert lock.try_acquire()
    resolved = []

    def stopped(granted: bool) -> None:
        resolved.append(granted)
        lock.release()

    for n in range(1200):
        lock.when_ready(lock.enqueue(n), stopped)
    lock.release()
    assert resolved == [True] * 1200
    assert lock.queued() == 0 and not lock.locked()


def test_close_withdraws_queued_serial_wave_without_provider_calls(queue_room) -> None:
    _, slow, fast, log, orch, rid = queue_room(with_peer=True)
    with orch.seat_locks.get(rid, "astra") as lock:
        out = orch.send_message(SendRequest(room_id=rid, prompt="write together", wait_seconds=0))
        _wait(lambda: lock.queued() == 1, "the serial wave to park")
        orch.close()
        assert lock.queued() == 0 and lock.locked()
        for handle in ("astra", "neon"):
            assert _seat_state(log, out["run_id"], handle)["status"] == "interrupted"
        assert not _open_effects(log, rid)
    assert not slow.prompts and not fast.prompts
