"""Tests for Concile persistent SQLite-backed scheduler (Slice C.4: Spec v2 §3.1 #6, P1-C3)."""

from __future__ import annotations

import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from concile.event_log import EventLog
from concile.scheduler import (
    ConcileScheduler,
    CronExpression,
    ScheduleConflictError,
    ScheduleExpressionError,
    parse_cron_expression,
    parse_once_timestamp,
    provider_scheduler_conflict_check,
)


def _utc(year: int, month: int, day: int, hour: int = 0, minute: int = 0, second: int = 0) -> float:
    return datetime(year, month, day, hour, minute, second, tzinfo=timezone.utc).timestamp()


def test_cron_parsing_and_edge_cases():
    # Exact, step, range, range-step, list, and dow=7 Sunday normalization
    c_step = parse_cron_expression("*/5 * * * *")
    assert c_step.next_after(_utc(2026, 11, 28, 0, 0, 0)) == _utc(2026, 11, 28, 0, 5, 0)
    assert c_step.next_after(_utc(2026, 11, 28, 0, 4, 59)) == _utc(2026, 11, 28, 0, 5, 0)
    assert c_step.next_after(_utc(2026, 11, 28, 0, 5, 0)) == _utc(2026, 11, 28, 0, 10, 0)

    c_list_range = CronExpression.parse("10,20-24/2 9-11 * * 1-5")
    assert c_list_range.minutes == frozenset({10, 20, 22, 24})
    assert c_list_range.hours == frozenset({9, 10, 11})
    assert c_list_range.dows == frozenset({1, 2, 3, 4, 5})
    # 2026-11-28 is Saturday -> next matching weekday is Monday 2026-11-30 09:10 UTC
    assert c_list_range.next_after(_utc(2026, 11, 28, 8, 0, 0)) == _utc(2026, 11, 30, 9, 10, 0)

    # Sunday via 7 and range 5-7 (Fri, Sat, Sun)
    c_sun7 = parse_cron_expression("0 12 * * 7")
    assert c_sun7.dows == frozenset({0})
    assert c_sun7.next_after(_utc(2026, 11, 28, 12, 0, 0)) == _utc(2026, 11, 29, 12, 0, 0)

    c_fri_sun = parse_cron_expression("30 8 * * 5-7")
    assert c_fri_sun.dows == frozenset({5, 6, 0})

    # Month/year rollover
    c_new_year = parse_cron_expression("0 0 1 1 *")
    assert c_new_year.next_after(_utc(2026, 12, 31, 23, 59, 0)) == _utc(2027, 1, 1, 0, 0, 0)

    # Leap year Feb 29
    c_leap = parse_cron_expression("0 0 29 2 *")
    assert c_leap.next_after(_utc(2026, 1, 1, 0, 0, 0)) == _utc(2028, 2, 29, 0, 0, 0)

    # Vixie OR semantics when both dom and dow are restricted: 15th OR Monday
    c_or = parse_cron_expression("0 9 15 * 1")
    # 2026-11-28 is Sat -> Monday 2026-11-30 comes before Dec 15
    assert c_or.next_after(_utc(2026, 11, 28, 9, 0, 0)) == _utc(2026, 11, 30, 9, 0, 0)

    # Invalid cron expressions
    for bad in (
        "",
        "* * * *",
        "* * * * * *",
        "60 * * * *",
        "* 24 * * *",
        "* * 0 * *",
        "* * * 13 *",
        "* * * * 8",
        "*/0 * * * *",
        "10-5 * * * *",
        "1,,2 * * * *",
        "abc * * * *",
        "0 0 31 2 *",
        "0 0 31 4 *",
    ):
        with pytest.raises(ScheduleExpressionError):
            parse_cron_expression(bad)


def test_once_schedule_formats_and_auto_complete(tmp_path):
    base = _utc(2026, 11, 28, 10, 0, 0)
    assert parse_once_timestamp("30s", now=base) == base + 30.0
    assert parse_once_timestamp("5m", now=base) == base + 300.0
    assert parse_once_timestamp("2h", now=base) == base + 7200.0
    assert parse_once_timestamp("in 10s", now=base) == base + 10.0
    assert parse_once_timestamp(str(int(base + 42)), now=base) == base + 42.0
    assert parse_once_timestamp(base + 15.5, now=base) == base + 15.5
    assert parse_once_timestamp("2026-11-28T10:05:00Z", now=base) == base + 300.0
    assert parse_once_timestamp("2026-11-28T12:05:00+02:00", now=base) == base + 300.0

    for bad in ("", "not-a-date", "-10", "-5m", True):
        with pytest.raises(ScheduleExpressionError):
            parse_once_timestamp(bad, now=base)

    log = EventLog(db_path=tmp_path / "concile.db")
    dispatched: List[Dict[str, Any]] = []
    try:
        room = log.ensure_room(title="Once Room", workspace_path=str(tmp_path))
        sched = ConcileScheduler(
            log,
            lambda s: (dispatched.append(s), "run_once_001")[1],
        )
        rec = sched.create_schedule(
            room_id=room["room_id"],
            seat_handle="codex",
            kind="once",
            expr="5m",
            prompt="Run smoke check",
            now=base,
        )
        assert rec["status"] == "active"
        assert rec["next_run_at"] == base + 300.0
        assert rec["execution_owner"] == "concile"
        assert rec["budget"]["execution_owner"] == "concile"

        # Not due yet
        assert sched.tick(now=base + 299.0) == []
        assert len(dispatched) == 0

        # Fires once and auto-completes
        res = sched.tick(now=base + 300.0)
        assert len(res) == 1
        assert res[0]["dispatched"] is True
        assert res[0]["run_id"] == "run_once_001"
        assert len(dispatched) == 1

        after = sched.get_schedule(rec["schedule_id"])
        assert after is not None
        assert after["status"] == "completed"
        assert after["next_run_at"] is None
        assert after["last_run_id"] == "run_once_001"

        # Subsequent ticks never re-fire
        assert sched.tick(now=base + 600.0) == []
        assert len(dispatched) == 1
    finally:
        log.close()


def test_dual_owner_concurrent_tick_executes_exactly_once_per_slot(tmp_path):
    db_path = tmp_path / "shared_concile.db"
    log_a = EventLog(db_path=db_path)
    log_b = EventLog(db_path=db_path)
    executions: List[Dict[str, Any]] = []
    exec_lock = threading.Lock()

    def _record_dispatch(worker_name: str):
        def _fn(sched: Dict[str, Any]) -> str:
            with exec_lock:
                executions.append(
                    {
                        "worker": worker_name,
                        "schedule_id": sched["schedule_id"],
                        "claimed_slot_at": sched["claimed_slot_at"],
                        "owner_id": sched["owner_id"],
                    }
                )
            return f"run_{worker_name}_{len(executions)}"
        return _fn

    try:
        room = log_a.ensure_room(title="Dual Owner Room", workspace_path=str(tmp_path))
        sched_a = ConcileScheduler(log_a, _record_dispatch("worker_a"), owner_id="owner_a")
        sched_b = ConcileScheduler(log_b, _record_dispatch("worker_b"), owner_id="owner_b")

        t0 = _utc(2026, 11, 28, 12, 0, 0)
        cron_s = sched_a.create_schedule(
            room_id=room["room_id"],
            seat_handle="codex",
            kind="cron",
            expr="*/5 * * * *",
            prompt="Periodic status check",
            now=t0,
        )
        once_s = sched_a.create_schedule(
            room_id=room["room_id"],
            seat_handle="hermes",
            kind="once",
            expr="5m",
            prompt="One-shot report",
            now=t0,
        )

        # Race 2 independent scheduler instances across 4 consecutive 5-minute slots
        for slot_idx in range(1, 5):
            slot_ts = t0 + slot_idx * 300.0
            barrier = threading.Barrier(2)
            errors: List[BaseException] = []

            def _run(inst: ConcileScheduler) -> None:
                try:
                    barrier.wait(timeout=5.0)
                    inst.tick(now=slot_ts)
                except BaseException as exc:  # pragma: no cover  # noqa: BLE001 - surfaced to the test thread
                    errors.append(exc)

            ta = threading.Thread(target=_run, args=(sched_a,))
            tb = threading.Thread(target=_run, args=(sched_b,))
            ta.start()
            tb.start()
            ta.join(timeout=10.0)
            tb.join(timeout=10.0)
            assert not errors

        cron_runs = [e for e in executions if e["schedule_id"] == cron_s["schedule_id"]]
        once_runs = [e for e in executions if e["schedule_id"] == once_s["schedule_id"]]
        assert len(cron_runs) == 4
        assert len({e["claimed_slot_at"] for e in cron_runs}) == 4
        assert len(once_runs) == 1
    finally:
        log_a.close()
        log_b.close()


def test_six_missed_intervals_coalesce_one_runs_at_most_once(tmp_path):
    log = EventLog(db_path=tmp_path / "concile.db")
    dispatched: List[Dict[str, Any]] = []
    try:
        room = log.ensure_room(title="Coalesce Room", workspace_path=str(tmp_path))
        sched = ConcileScheduler(log, lambda s: (dispatched.append(s), f"run_{len(dispatched)}")[1])

        t0 = _utc(2026, 11, 28, 0, 0, 0)
        rec = sched.create_schedule(
            room_id=room["room_id"],
            seat_handle="codex",
            kind="cron",
            expr="*/5 * * * *",
            prompt="Check build queue",
            missed_policy="coalesce_one",
            now=t0,
        )
        assert rec["next_run_at"] == _utc(2026, 11, 28, 0, 5, 0)

        # Simulate machine sleep across 6 missed intervals: 00:05, 00:10, 00:15, 00:20, 00:25, 00:30
        wake_ts = _utc(2026, 11, 28, 0, 32, 0)
        res = sched.tick(now=wake_ts)
        assert len(res) == 1
        assert res[0]["dispatched"] is True
        assert res[0]["coalesced"] is True
        assert res[0]["missed_intervals"] == 5
        assert len(dispatched) == 1

        # next_run_at MUST be strictly after wake_ts -> 00:35:00 UTC
        updated = sched.get_schedule(rec["schedule_id"])
        assert updated is not None
        assert updated["status"] == "active"
        assert updated["next_run_at"] == _utc(2026, 11, 28, 0, 35, 0)
        assert updated["next_run_at"] > wake_ts

        # Re-ticking at same wake timestamp triggers ZERO additional runs
        assert sched.tick(now=wake_ts) == []
        assert len(dispatched) == 1

        # Normal firing at 00:35:00 works cleanly
        res2 = sched.tick(now=_utc(2026, 11, 28, 0, 35, 0))
        assert len(res2) == 1
        assert res2[0]["coalesced"] is False
        assert len(dispatched) == 2
        assert sched.get_schedule(rec["schedule_id"])["next_run_at"] == _utc(2026, 11, 28, 0, 40, 0)
    finally:
        log.close()


def test_six_missed_intervals_skip_missed_runs_zero_catchups(tmp_path):
    log = EventLog(db_path=tmp_path / "concile.db")
    dispatched: List[Dict[str, Any]] = []
    try:
        room = log.ensure_room(title="Skip Missed Room", workspace_path=str(tmp_path))
        sched = ConcileScheduler(log, lambda s: (dispatched.append(s), f"run_{len(dispatched)}")[1])

        t0 = _utc(2026, 11, 28, 0, 0, 0)
        cron_rec = sched.create_schedule(
            room_id=room["room_id"],
            seat_handle="codex",
            kind="cron",
            expr="*/5 * * * *",
            prompt="Check metrics",
            missed_policy="skip_missed",
            now=t0,
        )
        once_rec = sched.create_schedule(
            room_id=room["room_id"],
            seat_handle="hermes",
            kind="once",
            expr="5m",
            prompt="Ephemeral reminder",
            missed_policy="skip_missed",
            now=t0,
        )

        # Sleep across 6 missed intervals -> ZERO catch-up executions
        wake_ts = _utc(2026, 11, 28, 0, 32, 0)
        res = sched.tick(now=wake_ts)
        assert res == []
        assert len(dispatched) == 0

        cron_after = sched.get_schedule(cron_rec["schedule_id"])
        assert cron_after is not None
        assert cron_after["status"] == "active"
        assert cron_after["next_run_at"] == _utc(2026, 11, 28, 0, 35, 0)
        assert cron_after["next_run_at"] > wake_ts

        once_after = sched.get_schedule(once_rec["schedule_id"])
        assert once_after is not None
        assert once_after["status"] == "expired"
        assert once_after["next_run_at"] is None

        # Next on-time cron slot at 00:35:00 fires normally
        res_ontime = sched.tick(now=_utc(2026, 11, 28, 0, 35, 0))
        assert len(res_ontime) == 1
        assert res_ontime[0]["dispatched"] is True
        assert len(dispatched) == 1
    finally:
        log.close()


def test_provider_scheduler_conflict_guard(tmp_path):
    log = EventLog(db_path=tmp_path / "concile.db")
    dispatched: List[Dict[str, Any]] = []
    try:
        room = log.ensure_room(title="Conflict Room", workspace_path=str(tmp_path))
        rid = room["room_id"]
        sched = ConcileScheduler(log, lambda s: (dispatched.append(s), "run_x")[1])
        t0 = _utc(2026, 11, 28, 12, 0, 0)

        # 1. Concile-owned schedule records execution_owner='concile' in budget_json
        c_rec = sched.create_schedule(
            room_id=rid,
            seat_handle="hermes",
            kind="cron",
            expr="*/10 * * * *",
            prompt="Run audit",
            now=t0,
        )
        assert c_rec["budget"]["execution_owner"] == "concile"

        # 2. Reject duplicate provider-owned schedule for same room/seat/expr
        with pytest.raises(ScheduleConflictError):
            sched.create_schedule(
                room_id=rid,
                seat_handle="hermes",
                kind="cron",
                expr="*/10  *   * * *",  # extra spaces normalize to same expr
                prompt="Provider duplicate",
                execution_owner="provider:hermes",
                now=t0,
            )

        # 3. Direct guard function detects external provider-native schedule conflicts
        with pytest.raises(ScheduleConflictError):
            provider_scheduler_conflict_check(
                log,
                room_id=rid,
                seat_handle="agy",
                expr="0 * * * *",
                execution_owner="concile",
                provider_schedules=[
                    {"room_id": rid, "seat_handle": "agy", "expr": "0 * * * *", "execution_owner": "provider:agy"}
                ],
            )

        # 4. Provider-owned schedule stored in DB blocks Concile duplicate AND is never fired by Concile tick()
        p_rec = sched.create_schedule(
            room_id=rid,
            seat_handle="antigravity",
            kind="cron",
            expr="*/5 * * * *",
            prompt="Delegated to AGY native scheduler",
            execution_owner="provider:agy",
            now=t0,
        )
        assert p_rec["execution_owner"] == "provider:agy"

        with pytest.raises(ScheduleConflictError):
            sched.create_schedule(
                room_id=rid,
                seat_handle="antigravity",
                kind="cron",
                expr="*/5 * * * *",
                prompt="Would double-fire",
                execution_owner="concile",
                now=t0,
            )

        # At t0 + 5m, provider-owned schedule is due, but Concile MUST NOT claim or fire it
        assert sched.tick(now=t0 + 300.0) == []
        assert len(dispatched) == 0
    finally:
        log.close()


def test_runtime_policy_revocation_blocks_trigger(tmp_path):
    log = EventLog(db_path=tmp_path / "concile.db")
    dispatched: List[Dict[str, Any]] = []
    policy_state = {"allowed": True, "reason": ""}

    def _check_policy(s: Dict[str, Any]):
        return (policy_state["allowed"], policy_state["reason"])

    try:
        room = log.ensure_room(title="Policy Room", workspace_path=str(tmp_path))
        sched = ConcileScheduler(
            log,
            lambda s: (dispatched.append(s), "run_ok")[1],
            check_policy_fn=_check_policy,
        )
        t0 = _utc(2026, 11, 28, 12, 0, 0)
        rec = sched.create_schedule(
            room_id=room["room_id"],
            seat_handle="hermes",
            kind="cron",
            expr="*/5 * * * *",
            prompt="Write report",
            now=t0,
        )

        # Revoke seat policy before trigger time
        policy_state["allowed"] = False
        policy_state["reason"] = "Seat effective_access_mode became unavailable (unenforceable)"

        res = sched.tick(now=t0 + 300.0)
        assert len(res) == 1
        assert res[0]["dispatched"] is False
        assert res[0]["action"] == "policy_blocked"
        assert len(dispatched) == 0

        after = sched.get_schedule(rec["schedule_id"])
        assert after is not None
        assert after["status"] == "policy_blocked"
        assert after["budget"]["policy_blocked"] is True
        assert "unavailable" in after["budget"]["policy_block_reason"]

        # Verify audit system_note event was recorded in room
        events = log.list_events(room["room_id"])
        assert any(
            ev["kind"] == "system_note" and ev["metadata"].get("policy_blocked") is True
            for ev in events
        )

        # Restore policy + explicitly resume -> fires on next slot
        policy_state["allowed"] = True
        policy_state["reason"] = ""
        resumed = sched.resume_schedule(rec["schedule_id"], now=t0 + 300.0)
        assert resumed is not None
        assert resumed["status"] == "active"
        assert resumed["next_run_at"] == t0 + 600.0

        res2 = sched.tick(now=t0 + 600.0)
        assert len(res2) == 1
        assert res2[0]["dispatched"] is True
        assert len(dispatched) == 1
    finally:
        log.close()


def test_runtime_budget_exhaustion_pauses_schedule(tmp_path):
    log = EventLog(db_path=tmp_path / "concile.db")
    dispatched: List[Dict[str, Any]] = []
    budget_state = {"ok": True}

    try:
        room = log.ensure_room(title="Budget Room", workspace_path=str(tmp_path))
        sched = ConcileScheduler(
            log,
            lambda s: (dispatched.append(s), f"run_{len(dispatched)}")[1],
            check_budget_fn=lambda s: {"allowed": budget_state["ok"], "reason": "USD budget cap reached"},
        )
        t0 = _utc(2026, 11, 28, 12, 0, 0)
        # External budget check exhaustion
        rec_ext = sched.create_schedule(
            room_id=room["room_id"],
            seat_handle="codex",
            kind="cron",
            expr="*/5 * * * *",
            prompt="Run regression suite",
            budget={"budget_usd": 2.0},
            now=t0,
        )
        # Built-in max_runs budget exhaustion
        rec_runs = sched.create_schedule(
            room_id=room["room_id"],
            seat_handle="hermes",
            kind="cron",
            expr="*/5 * * * *",
            prompt="One-run capped cron",
            budget={"max_runs": 1, "used_runs": 0},
            now=t0,
        )

        # Slot 1: both within budget -> both dispatch (rec_runs increments used_runs -> 1)
        res1 = sched.tick(now=t0 + 300.0)
        assert sum(1 for r in res1 if r["dispatched"]) == 2
        assert len(dispatched) == 2

        # Slot 2: external budget now exhausted, and rec_runs hit max_runs=1 -> BOTH transition to budget_limited!
        budget_state["ok"] = False
        res2 = sched.tick(now=t0 + 600.0)
        assert len(res2) == 2
        assert all(r["dispatched"] is False and r["action"] == "budget_limited" for r in res2)
        assert len(dispatched) == 2

        assert sched.get_schedule(rec_ext["schedule_id"])["status"] == "budget_limited"
        assert sched.get_schedule(rec_runs["schedule_id"])["status"] == "budget_limited"

        events = log.list_events(room["room_id"])
        assert sum(1 for ev in events if ev["kind"] == "system_note" and ev["metadata"].get("budget_limited") is True) == 2
    finally:
        log.close()


def test_rollback_set_enabled_false_stops_firing_preserves_rows(tmp_path):
    log = EventLog(db_path=tmp_path / "concile.db")
    dispatched: List[Dict[str, Any]] = []
    try:
        room = log.ensure_room(title="Rollback Room", workspace_path=str(tmp_path))
        sched = ConcileScheduler(log, lambda s: (dispatched.append(s), "run_rb")[1])
        t0 = _utc(2026, 11, 28, 12, 0, 0)
        rec = sched.create_schedule(
            room_id=room["room_id"],
            seat_handle="codex",
            kind="once",
            expr="1m",
            prompt="Scheduled task",
            now=t0,
        )
        orig_next = rec["next_run_at"]

        # Rollback: disable scheduler
        assert sched.set_enabled(False) is False
        assert sched.enabled is False

        # Even well past due time, nothing fires and DB row is completely preserved
        assert sched.claim_due_schedules(now=t0 + 600.0) == []
        assert sched.tick(now=t0 + 600.0) == []
        assert len(dispatched) == 0

        preserved = sched.get_schedule(rec["schedule_id"])
        assert preserved is not None
        assert preserved["status"] == "active"
        assert preserved["next_run_at"] == orig_next
        assert len(sched.list_schedules(room_id=room["room_id"])) == 1

        # Re-enable -> fires cleanly
        assert sched.set_enabled(True) is True
        res = sched.tick(now=t0 + 600.0)
        assert len(res) == 1
        assert res[0]["dispatched"] is True
        assert len(dispatched) == 1
    finally:
        log.close()


def test_crud_pause_resume_delete_and_background_loop(tmp_path):
    log = EventLog(db_path=tmp_path / "concile.db")
    fired_event = threading.Event()
    dispatched: List[Dict[str, Any]] = []

    def _dispatch(s: Dict[str, Any]) -> str:
        dispatched.append(s)
        fired_event.set()
        return "run_bg_1"

    try:
        room = log.ensure_room(title="CRUD Room", workspace_path=str(tmp_path))
        sched = ConcileScheduler(log, _dispatch, poll_interval=0.05)

        t0 = time.time()
        # Prompt secret must be redacted on persistence
        fake_tok = "sk-" + "secret123456" + "7890abcdef"
        rec = sched.create_schedule(
            room_id=room["room_id"],
            seat_handle="codex",
            kind="cron",
            expr="*/5 * * * *",
            prompt=f"Check token {fake_tok}",
            now=t0,
        )
        assert fake_tok not in rec["prompt"]
        assert "<REDACTED>" in rec["prompt"]

        assert len(sched.list_schedules(room_id=room["room_id"], status="active")) == 1
        paused = sched.pause_schedule(rec["schedule_id"])
        assert paused is not None and paused["status"] == "paused"
        assert len(sched.list_schedules(room_id=room["room_id"], status="paused")) == 1
        assert sched.tick(now=rec["next_run_at"] + 10.0) == []

        resumed = sched.resume_schedule(rec["schedule_id"], now=t0)
        assert resumed is not None and resumed["status"] == "active"

        assert sched.delete_schedule(rec["schedule_id"]) is True
        assert sched.delete_schedule(rec["schedule_id"]) is False
        assert sched.get_schedule(rec["schedule_id"]) is None

        # Background start/stop dispatches an immediate once schedule
        sched.create_schedule(
            room_id=room["room_id"],
            seat_handle="codex",
            kind="once",
            expr="0s",
            prompt="Background trigger test",
        )
        sched.start()
        assert sched.is_running() is True
        assert fired_event.wait(timeout=3.0) is True
        sched.stop(timeout=3.0)
        assert sched.is_running() is False
        assert len(dispatched) == 1
    finally:
        log.close()


def test_product_dispatch_resumes_claim_and_accounts_terminal_run(tmp_path):
    from concile.orchestrator import ConcileOrchestrator

    entered = threading.Event()
    release = threading.Event()

    class Claude:
        calls = []

        def is_available(self):
            return True

        def run_turn(self, prompt, **kwargs):
            self.calls.append(kwargs)
            entered.set()
            assert release.wait(5)
            return {"response": "verified", "cost_usd": 0.125, "usage": {"total_tokens": 3}}

    log = EventLog(db_path=tmp_path / "state.db")
    adapter = Claude()
    orch = ConcileOrchestrator(event_log=log, claude=adapter)
    try:
        rid = log.ensure_room(title="Scheduler", workspace_path=str(tmp_path), seat_configs=[
            {"provider": "claude", "handle": "claude", "enabled": True, "access_mode": "full-access"}])["room_id"]
        scheduler = orch.scheduler
        s = scheduler.create_schedule(room_id=rid, seat_handle="claude", kind="once", expr="1s",
                                      prompt="Run report", now=100, budget={"budget_seconds": 7, "budget_usd": 0.5})
        claim, = scheduler.claim_due_schedules(now=101)
        assert scheduler.get_schedule(s["schedule_id"])["status"] == "claimed"
        result, = scheduler.tick(now=102)
        assert entered.wait(2)
        assert scheduler.get_schedule(s["schedule_id"])["status"] == "dispatching"
        assert scheduler.tick(now=103) == []
        req = orch.ledger.get_request(claim["claim_run_id"], scope_room_id=rid)
        assert req["run_id"] == result["run_id"]
        assert adapter.calls[0]["max_budget_usd"] == 0.5
        assert adapter.calls[0]["timeout"] <= 7
        release.set()
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            scheduler.tick(now=104)
            observed = scheduler.get_schedule(s["schedule_id"])
            if observed["status"] == "completed":
                break
            time.sleep(0.01)
        assert observed["status"] == "completed"
        assert observed["last_run_id"] == req["run_id"]
        assert observed["budget"]["used_usd"] == 0.125
        assert observed["budget"]["used_tokens"] == 3
        assert observed["budget"]["used_seconds"] > 0
        assert len(adapter.calls) == 1
    finally:
        release.set()
        orch.close()
        log.close()


def test_schedules_gate_unenforceable_caps_commands_and_scope(tmp_path):
    from concile.orchestrator import ConcileOrchestrator

    log = EventLog(db_path=tmp_path / "state.db")
    orch = ConcileOrchestrator(event_log=log)
    try:
        rid = log.ensure_room(workspace_path=str(tmp_path), seat_configs=[
            {"provider": "codex", "handle": "codex", "enabled": True, "access_mode": "full-access"}])["room_id"]
        other = log.ensure_room(room_id="other_room", title="Different room", workspace_path=str(tmp_path))["room_id"]
        scheduler = orch.scheduler
        for budget, prompt, expected in (
            ({"budget_seconds": 0}, "Report", "budget_limited"),
            ({"budget_tokens": 10}, "Report", "budget_limited"),
            ({}, "/tasks", "policy_blocked")
        ):
            job = scheduler.create_schedule(room_id=rid, seat_handle="codex", kind="once", expr="1s",
                                             prompt=prompt, now=100, budget=budget)
            sid = job["schedule_id"]
            assert scheduler.pause_schedule(sid, room_id=other) is None
            assert scheduler.resume_schedule(sid, room_id=other) is None
            assert not scheduler.delete_schedule(sid, room_id=other)
            result, = scheduler.tick(now=101)
            assert result["action"] == expected and not result["dispatched"]
        assert not log.list_runs(rid)
    finally:
        orch.close()
        log.close()


def test_provider_schedule_inventory_checked_again_at_trigger(tmp_path):
    from concile.orchestrator import ConcileOrchestrator

    class Adapter:
        rows = []

        def list_native_schedules(self, **kwargs):
            return self.rows

    log = EventLog(db_path=tmp_path / "state.db")
    adapter = Adapter()
    orch = ConcileOrchestrator(event_log=log, claude=adapter)
    try:
        rid = log.ensure_room(workspace_path=str(tmp_path), seat_configs=[
            {"provider": "claude", "handle": "claude", "enabled": True, "access_mode": "full-access"}])["room_id"]
        job = orch.scheduler.create_schedule(room_id=rid, seat_handle="claude", kind="once", expr="1s",
                                              prompt="Report", now=100)
        adapter.rows.append({"room_id": rid, "seat_handle": "claude", "expr": "1s"})
        result, = orch.scheduler.tick(now=101)
        assert result["action"] == "provider_conflict"
        assert orch.scheduler.get_schedule(job["schedule_id"])["next_run_at"] == 101
        assert not log.list_runs(rid)
    finally:
        orch.close()
        log.close()


def test_hermes_profile_inventory_blocks_preexisting_matching_native_slot(tmp_path, monkeypatch):
    import json
    from concile.orchestrator import ConcileOrchestrator

    hermes_home = tmp_path / "hermes"
    cron_dir = hermes_home / "profiles" / "assistant" / "cron"
    cron_dir.mkdir(parents=True)
    (cron_dir / "jobs.json").write_text(json.dumps({"jobs": [
        {"id": "external", "enabled": True, "schedule": {"kind": "once", "run_at": "1970-01-01T00:01:41Z"}}
    ]}))
    monkeypatch.setenv("HERMES_HOME", str(hermes_home))
    log = EventLog(db_path=tmp_path / "state.db")
    orch = ConcileOrchestrator(event_log=log)
    try:
        rid = log.ensure_room(workspace_path=str(tmp_path), seat_configs=[
            {"provider": "hermes", "handle": "hermes", "profile": "assistant", "enabled": True,
             "access_mode": "full-access"}])["room_id"]
        with pytest.raises(ScheduleConflictError):
            orch.scheduler.create_schedule(room_id=rid, seat_handle="hermes", kind="once", expr="1s",
                                            prompt="Inspect", now=100)
    finally:
        orch.close()
        log.close()


def test_scheduler_deadline_cancels_the_dispatched_turn(tmp_path):
    from concile.orchestrator import ConcileOrchestrator
    from concile.redaction import TurnCancelledError

    class SlowClaude:
        started = threading.Event()
        cancelled = threading.Event()

        def is_available(self):
            return True

        def cancel(self, run_key):
            self.cancelled.set()
            return True

        def run_turn(self, prompt, **kwargs):
            self.started.set()
            assert self.cancelled.wait(4), "Scheduled runtime budget must interrupt the active provider."
            raise TurnCancelledError("Deadline")

    log = EventLog(db_path=tmp_path / "state.db")
    adapter = SlowClaude()
    orch = ConcileOrchestrator(event_log=log, claude=adapter)
    try:
        rid = log.ensure_room(workspace_path=str(tmp_path), seat_configs=[
            {"provider": "claude", "handle": "claude", "enabled": True, "access_mode": "full-access"}])["room_id"]
        job = orch.scheduler.create_schedule(room_id=rid, seat_handle="claude", kind="once", expr="1s",
                                              prompt="Report", budget={"budget_seconds": 1}, now=100)
        item, = orch.scheduler.tick(now=101)
        assert adapter.started.wait(1)
        assert adapter.cancelled.wait(2)
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline and not log.get_run(item["run_id"])["completed_at"]:
            time.sleep(0.01)
        orch.scheduler.tick(now=102)
        terminal = orch.scheduler.get_schedule(job["schedule_id"])
        assert terminal["status"] == "needs_reconcile"
        history, = orch.scheduler.list_schedule_runs(job["schedule_id"])  # run status lives in the history
        assert (history["status"], history["run_id"]) == ("cancelled", item["run_id"])
        assert "last_run_status" not in terminal["budget"]
        assert terminal["budget"]["used_runs"] == 1
    finally:
        adapter.cancelled.set()
        orch.close()
        log.close()



def test_cron_stepped_day_wildcard_intersects_weekday_constraint():
    expression = parse_cron_expression("0 0 */2 * 1")
    assert expression.matches(_utc(2026, 11, 9))  # Monday and odd day.
    assert not expression.matches(_utc(2026, 11, 2))  # Monday, even day.
    assert not expression.matches(_utc(2026, 11, 3))  # Odd day, Tuesday.



@pytest.mark.parametrize("locale", ["en", "de", "zh-TW"])
def test_scheduler_records_localized_budget_reason(tmp_path, locale):
    from concile.i18n import t

    log = EventLog(db_path=tmp_path / "state.db")
    try:
        log.set_locale(locale)
        rid = log.ensure_room(workspace_path=str(tmp_path))["room_id"]
        sched = ConcileScheduler(log, lambda s: pytest.fail("Exhausted schedule ran"))
        rec = sched.create_schedule(room_id=rid, seat_handle="codex", kind="once", expr="1s",
                                    prompt="Report", budget={"budget_tokens": 0}, now=100)
        result, = sched.tick(now=101)
        reason = t("scheduler.exhausted", locale, key_name="budget_tokens", used="0", cap="0")
        assert result["reason"] == reason
        assert log.list_events(rid)[-1]["content"] == t(
            "scheduler.task_blocked", locale, task=rec["schedule_id"], reason=reason,
        )
    finally:
        log.close()


def test_queued_schedule_rechecks_seat_policy_before_provider_call(tmp_path):
    from concile.orchestrator import ConcileOrchestrator

    class Claude:
        def is_available(self):
            return True

        def run_turn(self, *args, **kwargs):
            calls.append(True)
            return {"response": "unexpected"}

    calls = []
    log = EventLog(db_path=tmp_path / "queue.db")
    orch = ConcileOrchestrator(event_log=log, claude=Claude())
    cfg = {"provider": "claude", "handle": "claude", "enabled": True, "access_mode": "full-access"}
    try:
        rid = log.ensure_room(workspace_path=str(tmp_path), seat_configs=[cfg])["room_id"]
        orch.scheduler.create_schedule(room_id=rid, seat_handle="claude", kind="once", expr="1s",
                                      prompt="Report", now=100)
        with orch.seat_locks.get(rid, "claude"):
            started, = orch.scheduler.tick(now=101)
            log.ensure_room(room_id=rid, seat_configs=[{**cfg, "enabled": False}])
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline and not log.get_run(started["run_id"])["completed_at"]:
            time.sleep(0.01)
        assert log.get_run(started["run_id"])["status"] == "error"
        assert calls == []
    finally:
        orch.close()
        log.close()



def test_drain_preserves_due_slot_until_worker_restarts(tmp_path):
    from concile.orchestrator import ConcileOrchestrator
    from concile_server import ConcileServer

    log = EventLog(tmp_path / "drain.db")
    calls = []
    scheduler = ConcileScheduler(log, lambda job: (calls.append(job["claim_run_id"]), "observed_run")[1])
    orch = ConcileOrchestrator(event_log=log, scheduler=scheduler)
    server = ConcileServer(orch)
    try:
        rid = log.ensure_room(workspace_path=str(tmp_path))["room_id"]
        job = scheduler.create_schedule(room_id=rid, seat_handle="codex", kind="once", expr="1s",
                                        prompt="Report", now=100)
        server.set_draining(True)
        assert scheduler.tick(now=101) == [] and not calls
        assert scheduler.get_schedule(job["schedule_id"])["status"] == "active"
        restarted = ConcileScheduler(log, scheduler.dispatch_fn)
        dispatched, = restarted.tick(now=101)
        assert dispatched["dispatched"] and len(calls) == 1
        assert restarted.tick(now=102) == []
    finally:
        orch.close()
        log.close()



def test_drain_during_scheduler_batch_keeps_second_slot_recoverable(tmp_path):
    import concurrent.futures
    from concile.orchestrator import ConcileOrchestrator
    from concile_server import ConcileServer

    calls = []
    entered = threading.Event()
    release = threading.Event()

    def dispatch(sched):
        calls.append(sched["schedule_id"])
        if len(calls) == 1:
            entered.set()
            assert release.wait(5)
        return sched["claim_run_id"]

    log = EventLog(tmp_path / "batch.db")
    scheduler = ConcileScheduler(log, dispatch)
    orch = ConcileOrchestrator(event_log=log, scheduler=scheduler)
    server = ConcileServer(orch)
    try:
        rid = log.ensure_room(workspace_path=str(tmp_path))["room_id"]
        for seat in ("codex", "claude"):
            scheduler.create_schedule(room_id=rid, seat_handle=seat, kind="once", expr="1s", prompt="Report", now=100)
        with concurrent.futures.ThreadPoolExecutor(2) as pool:
            tick = pool.submit(scheduler.tick, now=101)
            assert entered.wait(2)
            drain = pool.submit(server.set_draining, True)
            deadline = time.monotonic() + 2
            while not server.is_draining() and time.monotonic() < deadline:
                time.sleep(0.01)
            assert server.is_draining()
            assert not drain.done()
            release.set()
            drain.result(timeout=3)
            assert len(tick.result(timeout=3)) == 1
        assert scheduler.tick(now=102) == []
        pending, = scheduler.list_schedules(status="claimed")
        assert pending["claim_owner"] == scheduler.owner_id
        # The claim belongs to the live drained owner until it stops (the worker stops its scheduler when draining).
        assert ConcileScheduler(log, dispatch).tick(now=102) == []
        scheduler.stop()
        restarted = ConcileScheduler(log, dispatch)
        resumed, = restarted.tick(now=103)
        assert resumed["claim_run_id"] == pending["last_run_id"]
        assert len(set(calls)) == 2 and len(calls) == 2
    finally:
        release.set()
        orch.close()
        log.close()
