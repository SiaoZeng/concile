"""A provider usage limit parks only the limited seat; the room pauses only when no other seat can go on."""

from __future__ import annotations

import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List

import pytest

from concile.dispatch_models import SendRequest
from concile.event_log import EventLog
from concile.orchestrator import ConcileOrchestrator
from concile.turns.coordinator import AutopilotCoordinator, CoordinatorState

LIMIT_ERROR = "You've hit your usage limit. Try again at 5pm."


def _two_seat_configs() -> List[Dict[str, Any]]:
    return [
        {"handle": "antigravity", "provider": "antigravity", "label": "Antigravity", "model": "gemini-4-neon",
         "effort": "medium", "access_mode": "turbo", "enabled": True},
        {"handle": "codex", "provider": "codex", "label": "Codex", "model": "gpt-6.2-astra",
         "effort": "medium", "access_mode": "full-access", "enabled": True},
    ]


def _room(log: EventLog, ws: Path) -> str:
    room = log.create_room(title="Park", workspace_path=str(ws), seat_configs=_two_seat_configs(),
                           default_access_mode="full-access", auto_mode="complete", auto_max_rounds=6)
    return room["room_id"]


def _notes(log: EventLog, rid: str, event: str) -> List[Dict[str, Any]]:
    return [e for e in log.list_events(rid, limit=100)
            if e["kind"] == "system_note" and e["metadata"].get("autopilot_event") == event]


def test_limited_seat_is_parked_and_the_peer_works_on(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    log = EventLog(tmp_path / "concile.db")
    orch = ConcileOrchestrator(log)
    try:
        rid = _room(log, tmp_path)
        agy_calls: List[str] = []
        codex_calls = [0]

        def agy(prompt: str, **kw: Any) -> Dict[str, Any]:
            agy_calls.append(prompt)
            status = "continue" if len(agy_calls) == 1 else "done"
            return {"response": f"Step {len(agy_calls)}.\n[CONCILE_STATUS status={status} reason=\"step\"]",
                    "thread_id": "tid-agy", "transport": "mock", "model": "mock"}

        def codex(prompt: str, **kw: Any) -> Dict[str, Any]:
            codex_calls[0] += 1
            raise RuntimeError(LIMIT_ERROR)

        monkeypatch.setattr(orch.agy, "run_warm_turn", agy)
        monkeypatch.setattr(orch.agy, "run_turn", agy)
        monkeypatch.setattr(orch.codex, "run_turn", codex)

        res = orch.send_message(SendRequest(room_id=rid, prompt="Build it", wait_seconds=15))

        assert len(agy_calls) == 2  # the peer kept working after the limit
        assert codex_calls[0] == 1  # the parked seat got no further wave
        parked = _notes(log, rid, "seat_parked")
        assert [n["metadata"]["parked"] for n in parked] == [["codex"]]
        assert "@codex" in parked[0]["content"]
        # The peer is done, but the parked seat never answered: pause (resumable), do not close with a quorum.
        assert res["autopilot"]["stop_reason"] == "usage_limit"
        stop = _notes(log, rid, "stop_andon")[-1]
        assert stop["metadata"]["reason_code"] == "usage_limit"
        assert "@codex" in stop["content"]
    finally:
        orch.close()
        log.close()


def test_room_pauses_when_every_seat_is_limited(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    log = EventLog(tmp_path / "concile.db")
    orch = ConcileOrchestrator(log)
    try:
        rid = _room(log, tmp_path)

        def limited(prompt: str, **kw: Any) -> Dict[str, Any]:
            raise RuntimeError(LIMIT_ERROR)

        monkeypatch.setattr(orch.agy, "run_warm_turn", limited)
        monkeypatch.setattr(orch.agy, "run_turn", limited)
        monkeypatch.setattr(orch.codex, "run_turn", limited)

        res = orch.send_message(SendRequest(room_id=rid, prompt="Build it", wait_seconds=15))

        assert res["autopilot"]["stop_reason"] == "usage_limit"
        assert res["autopilot"]["rounds"] == 1
        assert _notes(log, rid, "seat_parked") == []
    finally:
        orch.close()
        log.close()


def _limit(handle: str, reset_at: Any = None) -> Dict[str, Any]:
    return {"handle": handle, "ok": False, "error": LIMIT_ERROR, "failure_class": "usage_limit",
            "reset_at": reset_at}


def _coordinator() -> SimpleNamespace:
    state = CoordinatorState(participants=["a", "b", "c"], room_enabled=["a", "b", "c"], final_run_id="run",
                             phase_mode="chat")
    fake = SimpleNamespace(state=state)
    fake._add_wakes = lambda handles: AutopilotCoordinator._add_wakes(fake, handles)
    return fake


def test_parking_wakes_after_the_reset_and_ignores_stale_reset_times() -> None:
    co = _coordinator()
    park = AutopilotCoordinator._park_usage_limited
    soon = time.time() + 0.2
    kept, newly = park(co, [_limit("a", soon), _limit("b", time.time() - 60),
                            {"handle": "c", "ok": True, "text": "fine"}])
    assert newly == ["a", "b"]
    assert [r["handle"] for r in kept] == ["c"]
    assert co.state.parked == {"a": soon, "b": None}  # a past reset time is treated as unknown

    time.sleep(0.25)
    kept, newly = park(co, [])
    assert (kept, newly) == ([], [])
    assert co.state.parked == {"b": None}  # unknown reset: stays parked for the session
    assert co.state.pending_wakes == ["a"]  # reset passed: woken

    kept, newly = park(co, [{"handle": "b", "ok": True, "text": "back"}])
    assert co.state.parked == {}  # a parked seat that answers again is no longer parked
    assert [r["handle"] for r in kept] == ["b"]


@pytest.mark.parametrize("signal", ["handoff", "done"])
def test_only_handoff_target_is_limited(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, signal: str) -> None:
    """A pre-parsed handoff to a newly parked seat must leave the resumable UI event, just like done."""
    log = EventLog(tmp_path / "concile.db")
    orch = ConcileOrchestrator(log)
    try:
        rid = _room(log, tmp_path)

        def agy(prompt: str, **kw: Any) -> Dict[str, Any]:
            return {"response": f'[CONCILE_STATUS status={signal} to=@codex reason="peer review"]',
                    "thread_id": "tid-agy", "transport": "mock", "model": "mock"}

        def codex(prompt: str, **kw: Any) -> Dict[str, Any]:
            raise RuntimeError(LIMIT_ERROR)

        monkeypatch.setattr(orch.agy, "run_warm_turn", agy)
        monkeypatch.setattr(orch.agy, "run_turn", agy)
        monkeypatch.setattr(orch.codex, "run_turn", codex)
        res = orch.send_message(SendRequest(room_id=rid, prompt="Review it", wait_seconds=15))
        assert res["autopilot"]["stop_reason"] == "usage_limit"
        assert res["autopilot"]["rounds"] == 1
        (pause,) = _notes(log, rid, "stop_andon")
        assert pause["metadata"]["reason_code"] == "usage_limit"
        assert pause["metadata"]["resumable"] is True
        assert "@codex" in pause["content"]
        with log._read() as conn:
            effect = conn.execute("SELECT status FROM effects WHERE kind='room.autopilot' AND room_id=?", (rid,)).fetchone()
            assert effect["status"] == "failed"
    finally:
        orch.close()
        log.close()
