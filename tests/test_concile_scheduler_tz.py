"""Scheduler task 2C: user time zone, DST rules, claim columns, owner leases, sleep/wake, migration 003."""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import sys
import threading
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from concile import cron_expr, ledger_leases, migrations_003_schedules
from concile import scheduler as scheduler_mod
from concile.cron_expr import (
    CronExpression,
    DetectedTimeZone,
    ScheduleExpressionError,
    detect_user_tz,
    normalize_tz_name,
    parse_once_timestamp,
)
from concile.db_schema import migrate_database, schema_signature
from concile.event_log import EventLog
from concile.execution_ledger import ExecutionLedger, StaleLeaseOwnerError
from concile.i18n import t
from concile.ledger_leases import OWNER_LEASE_TTL_SECONDS, WallClockJumpDetector, owner_lease_key
from concile.scheduler import ConcileScheduler, scheduler_timezone_status

FIXTURES = Path(__file__).resolve().parent / "fixtures"
RELEASE_FIXTURES = ("db_v1_0_0.sql", "db_v1_0_1.sql", "db_v1_1_0.sql", "db_v1_2_0.sql")


def _utc(year: int, month: int, day: int, hour: int = 0, minute: int = 0) -> float:
    return datetime(year, month, day, hour, minute, tzinfo=timezone.utc).timestamp()


def _series(cron: CronExpression, start: float, count: int) -> List[float]:
    out, cur = [], start
    for _ in range(count):
        cur = cron.next_after(cur)
        out.append(cur)
    return out


class FakeClock:
    """Controllable wall and monotonic clocks; `sleep()` advances only the wall clock."""

    def __init__(self, wall: float) -> None:
        self.wall, self.mono = float(wall), 1000.0

    def awake(self, seconds: float) -> None:
        self.wall += seconds
        self.mono += seconds

    def sleep(self, seconds: float) -> None:
        self.wall += seconds

    def detector(self) -> WallClockJumpDetector:
        return WallClockJumpDetector(wall=lambda: self.wall, mono=lambda: self.mono)


@pytest.fixture
def zone(monkeypatch):
    """Pin the detected user zone for schedule creation and migration 003."""
    def pin(name: str, source: str = "localtime") -> DetectedTimeZone:
        detected = DetectedTimeZone(name, source)
        monkeypatch.setattr(scheduler_mod, "detect_user_tz", lambda: detected)
        monkeypatch.setattr(migrations_003_schedules, "detect_user_tz", lambda: detected)
        return detected
    return pin


@pytest.fixture
def room(tmp_path):
    log = EventLog(db_path=tmp_path / "concile.db")
    try:
        yield log, log.ensure_room(title="TZ Room", workspace_path=str(tmp_path))["room_id"]
    finally:
        log.close()


# --------------------------------------------------------------------------- DST rules


def test_asia_taipei_has_no_dst_and_fires_at_local_wall_time():
    cron = CronExpression.parse("0 9 * * *", "Asia/Taipei")
    # 09:00 CST (UTC+8) is 01:00 UTC on every day of the year, including the European DST weekends.
    for day in (_utc(2027, 1, 15), _utc(2027, 3, 27, 12), _utc(2027, 3, 28, 12), _utc(2027, 10, 30, 12),
                _utc(2027, 10, 31, 12)):
        fire = cron.next_after(day)
        assert datetime.fromtimestamp(fire, timezone.utc).strftime("%H:%M") == "01:00"
    assert _series(cron, _utc(2027, 3, 27, 2), 3) == [_utc(2027, 3, 28, 1), _utc(2027, 3, 29, 1), _utc(2027, 3, 30, 1)]
    assert cron.count_due_slots(_utc(2027, 3, 28, 1), _utc(2027, 3, 30, 1)) == 3
    assert CronExpression.parse("0 9 * * *").next_after(_utc(2027, 1, 15)) == _utc(2027, 1, 15, 9)  # default UTC


def test_europe_berlin_spring_forward_gap_fires_at_next_valid_time():
    # 2027-03-28 02:00 CET -> 03:00 CEST (01:00 UTC); 02:30 does not exist that night.
    daily = CronExpression.parse("30 2 * * *", "Europe/Berlin")
    assert _series(daily, _utc(2027, 3, 27, 12), 2) == [_utc(2027, 3, 28, 1, 0), _utc(2027, 3, 29, 0, 30)]
    assert daily.matches(_utc(2027, 3, 28, 1, 0)) and not daily.matches(_utc(2027, 3, 28, 1, 30))
    # Every quarter hour: 02:00/02:15/02:30/02:45 collapse into one run at 03:00 CEST, then normal.
    quarter = CronExpression.parse("*/15 * * * *", "Europe/Berlin")
    assert _series(quarter, _utc(2027, 3, 28, 0, 40), 4) == [
        _utc(2027, 3, 28, 0, 45), _utc(2027, 3, 28, 1, 0), _utc(2027, 3, 28, 1, 15), _utc(2027, 3, 28, 1, 30)]
    assert parse_once_timestamp("2027-03-28T02:30", tz="Europe/Berlin") == _utc(2027, 3, 28, 1, 0)


def test_europe_berlin_fall_back_overlap_fires_first_occurrence_only():
    # 2027-10-31 03:00 CEST -> 02:00 CET (01:00 UTC); 02:00-02:59 happens twice.
    daily = CronExpression.parse("30 2 * * *", "Europe/Berlin")
    assert _series(daily, _utc(2027, 10, 30, 12), 2) == [_utc(2027, 10, 31, 0, 30), _utc(2027, 11, 1, 1, 30)]
    assert daily.matches(_utc(2027, 10, 31, 0, 30)) and not daily.matches(_utc(2027, 10, 31, 1, 30))
    half = CronExpression.parse("*/30 * * * *", "Europe/Berlin")
    assert _series(half, _utc(2027, 10, 31, 0, 0), 3) == [
        _utc(2027, 10, 31, 0, 30),  # 02:30 CEST
        _utc(2027, 10, 31, 2, 0),  # 03:00 CET: the second 02:00 and 02:30 (CET) are skipped
        _utc(2027, 10, 31, 2, 30),
    ]
    # Starting inside the second occurrence still never fires a repeated wall time.
    assert half.next_after(_utc(2027, 10, 31, 1, 10)) == _utc(2027, 10, 31, 2, 0)
    assert parse_once_timestamp("2027-10-31T02:30", tz="Europe/Berlin") == _utc(2027, 10, 31, 0, 30)
    assert parse_once_timestamp("2027-10-31T02:30Z", tz="Europe/Berlin") == _utc(2027, 10, 31, 2, 30)


def test_time_zone_names_are_validated():
    assert normalize_tz_name("America/Argentina/Buenos_Aires") == "America/Argentina/Buenos_Aires"
    for bad in ("", "../../etc/passwd", "/etc/localtime", "Mars/Olympus_Mons", "Europe/../Berlin", "Europe Berlin"):
        with pytest.raises(ScheduleExpressionError):
            normalize_tz_name(bad)
    with pytest.raises(ScheduleExpressionError):
        CronExpression.parse("0 9 * * *", "Not/AZone")


# --------------------------------------------------------------------------- tz detection


def test_detect_user_tz_reads_the_localtime_symlink(tmp_path):
    link = tmp_path / "localtime"
    link.symlink_to("/var/db/timezone/zoneinfo/Europe/Berlin")  # macOS layout; the target need not exist
    assert detect_user_tz(localtime_path=str(link), environ={"TZ": "Asia/Taipei"}) == ("Europe/Berlin", "localtime")
    posix = tmp_path / "posix_localtime"
    posix.symlink_to("../usr/share/zoneinfo/posix/Asia/Taipei")  # relative Linux link into the posix/ variant
    assert detect_user_tz(localtime_path=str(posix), environ={}) == ("Asia/Taipei", "localtime")


def test_detect_user_tz_falls_back_to_tz_then_utc_with_warning(tmp_path, caplog, monkeypatch):
    copied = tmp_path / "localtime"
    copied.write_bytes(b"TZif")  # a copied zone file, not a symlink
    missing = str(tmp_path / "missing")
    assert detect_user_tz(localtime_path=str(copied), environ={"TZ": ":Asia/Taipei"}) == ("Asia/Taipei", "TZ")
    assert detect_user_tz(localtime_path=missing, environ={"TZ": "/usr/share/zoneinfo/America/New_York"}) == (
        "America/New_York", "TZ")
    bogus = tmp_path / "bogus"
    bogus.symlink_to("/opt/zoneinfo/Not/AZone")
    monkeypatch.setattr(cron_expr, "_TZ_WARN_LIMITER", cron_expr.RateLimiter(3600.0))
    concile_root = logging.getLogger("concile")  # the `concile` tree does not propagate to the root logger
    concile_root.addHandler(caplog.handler)
    try:
        fallback = detect_user_tz(localtime_path=str(bogus), environ={"TZ": "CET-1CEST"})
    finally:
        concile_root.removeHandler(caplog.handler)
    assert fallback == ("UTC", "fallback") and fallback.is_fallback
    assert any(r.levelno == logging.WARNING and "use UTC" in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize("locale", ["en", "de", "zh-TW"])
def test_status_reports_the_zone_and_warns_on_utc_fallback(zone, locale, monkeypatch):
    monkeypatch.setenv("CONCILE_LANG", locale)
    zone("Asia/Taipei")
    assert scheduler_timezone_status() == {"name": "Asia/Taipei", "source": "localtime", "fallback": False,
                                           "warning": ""}
    zone("UTC", "fallback")
    status = scheduler_timezone_status()
    assert status["fallback"] is True and status["name"] == "UTC"
    assert status["warning"] == t("scheduler.tz_fallback", locale) != "scheduler.tz_fallback"


def test_worker_status_payload_includes_the_scheduler_zone():
    import inspect

    from concile.worker import WorkerServer

    assert '"scheduler_timezone": scheduler_timezone_status()' in inspect.getsource(WorkerServer._status_payload)


# --------------------------------------------------------------------------- schedules in the user's zone


def test_new_schedules_store_the_user_zone_and_fire_at_local_time(room, zone):
    log, rid = room
    zone("Europe/Berlin")
    fired: List[Dict[str, Any]] = []
    sched = ConcileScheduler(log, lambda s: (fired.append(s), "run_local")[1], owner_id="owner_tz")
    rec = sched.create_schedule(room_id=rid, seat_handle="codex", kind="cron", expr="30 2 * * *",
                                prompt="Nightly", now=_utc(2027, 3, 27, 12))
    assert rec["tz"] == "Europe/Berlin" and rec["next_run_at"] == _utc(2027, 3, 28, 1, 0)  # DST gap -> 03:00 CEST
    taipei = sched.create_schedule(room_id=rid, seat_handle="claude", kind="cron", expr="0 9 * * *",
                                   prompt="Morning", now=_utc(2027, 3, 27, 12), tz="Asia/Taipei")
    assert taipei["tz"] == "Asia/Taipei" and taipei["next_run_at"] == _utc(2027, 3, 28, 1, 0)
    once = sched.create_schedule(room_id=rid, seat_handle="hermes", kind="once", expr="2027-10-31T02:30",
                                 prompt="Once", now=_utc(2027, 10, 1))
    assert once["next_run_at"] == _utc(2027, 10, 31, 0, 30)
    with pytest.raises(ScheduleExpressionError):
        sched.create_schedule(room_id=rid, seat_handle="pi", kind="cron", expr="0 9 * * *", prompt="x", tz="Nope/Zone")

    results = sched.tick(now=_utc(2027, 3, 28, 1, 0))
    assert sorted(r["schedule_id"] for r in results) == sorted([rec["schedule_id"], taipei["schedule_id"]])
    after = sched.get_schedule(rec["schedule_id"])
    assert after["next_run_at"] == _utc(2027, 3, 29, 0, 30)  # 02:30 CEST
    sched.pause_schedule(rec["schedule_id"])
    resumed = sched.resume_schedule(rec["schedule_id"], now=_utc(2027, 10, 30, 12))
    assert resumed["next_run_at"] == _utc(2027, 10, 31, 0, 30)  # overlap -> first occurrence


# --------------------------------------------------------------------------- claims, owner leases, crash recovery


def _row(log: EventLog, sql: str, *params: Any) -> sqlite3.Row:
    with log._read() as conn:
        return conn.execute(sql, params).fetchone()


def _expire_owner_lease(log: EventLog, owner_id: str, *, pid: int = 0) -> None:
    """Model a crashed owner: its lease ran out. A live PID (PID reuse) must not keep it alive."""
    with log._write() as conn:
        conn.execute("UPDATE seat_leases SET expires_at = 1, owner_pid = ? WHERE lease_key = ?",
                     (pid or os.getpid(), owner_lease_key(owner_id)))


def test_two_owners_race_claims_exactly_once_and_only_the_claimer_dispatches(tmp_path, zone):
    zone("UTC")
    db = tmp_path / "shared.db"
    log_a, log_b = EventLog(db_path=db), EventLog(db_path=db)
    calls: List[str] = []
    lock = threading.Lock()

    def dispatcher(name):
        def run(sched):
            with lock:
                calls.append(f"{name}:{sched['schedule_id']}:{sched['claimed_slot_at']}")
            return f"run_{name}_{len(calls)}"
        return run

    try:
        rid = log_a.ensure_room(title="Race", workspace_path=str(tmp_path))["room_id"]
        a = ConcileScheduler(log_a, dispatcher("a"), owner_id="owner_a")
        b = ConcileScheduler(log_b, dispatcher("b"), owner_id="owner_b")
        t0 = _utc(2027, 1, 1)
        job = a.create_schedule(room_id=rid, seat_handle="codex", kind="cron", expr="*/5 * * * *", prompt="P", now=t0)
        for slot in range(1, 7):
            barrier = threading.Barrier(2)
            errors: List[BaseException] = []

            def race(inst, now=t0 + slot * 300):
                try:
                    barrier.wait(5)
                    inst.claim_due_schedules(now=now)
                except BaseException as exc:  # noqa: BLE001 - surfaced to the test thread below
                    errors.append(exc)

            threads = [threading.Thread(target=race, args=(inst,)) for inst in (a, b)]
            for th in threads:
                th.start()
            for th in threads:
                th.join(10)
            assert not errors
            claimed = a.get_schedule(job["schedule_id"])
            assert claimed["status"] == "claimed" and claimed["claim_slot"] == t0 + slot * 300
            owner = claimed["claim_owner"]
            other = b if owner == "owner_a" else a
            assert other.tick(now=t0 + slot * 300) == []  # a live owner's claim is never taken
            mine = a if owner == "owner_a" else b
            result, = mine.tick(now=t0 + slot * 300)
            assert result["dispatched"] and result["claim_run_id"] == claimed["last_run_id"]
        assert len(calls) == 6 and len({c.split(":", 1)[1] for c in calls}) == 6
        history = a.list_schedule_runs(job["schedule_id"])
        assert [h["slot"] for h in history] == [t0 + s * 300 for s in range(6, 0, -1)]
        assert {h["status"] for h in history} == {"dispatched"}
        assert all(h["owner_id"] in ("owner_a", "owner_b") and h["finished_at"] for h in history)
        assert a.get_schedule(job["schedule_id"])["budget"]["used_runs"] == 6
    finally:
        log_a.close()
        log_b.close()


def test_crashed_owner_claim_is_taken_over_after_lease_expiry(room, zone):
    log, rid = room
    zone("UTC")
    a = ConcileScheduler(log, lambda s: pytest.fail("crashed owner must not dispatch"), owner_id="owner_dead")
    b_calls: List[str] = []
    b = ConcileScheduler(log, lambda s: (b_calls.append(s["claim_run_id"]), "run_b")[1], owner_id="owner_live")
    job = a.create_schedule(room_id=rid, seat_handle="codex", kind="once", expr="1s", prompt="P", now=100)
    claim, = a.claim_due_schedules(now=101)
    lease = _row(log, "SELECT * FROM seat_leases WHERE lease_key = ?", owner_lease_key("owner_dead"))
    assert lease["owner_id"] == "owner_dead" and lease["room_id"] == "" and lease["expires_at"] > lease["heartbeat_at"]
    assert b.tick(now=102) == []  # lease live: the claim stays with its owner

    _expire_owner_lease(log, "owner_dead")  # crash; its PID is alive and reused, which no longer matters
    result, = b.tick(now=103)
    assert result["dispatched"] and b_calls == [claim["claim_run_id"]]
    history, = b.list_schedule_runs(job["schedule_id"])
    assert (history["owner_id"], history["status"], history["run_id"]) == ("owner_live", "dispatched", "run_b")
    assert b.get_schedule(job["schedule_id"])["status"] == "completed"


@pytest.mark.parametrize("journaled, expected", [(True, "claimed"), (False, "needs_reconcile")])
def test_crash_during_dispatch_recovers_by_lease_not_pid(room, zone, journaled, expected):
    log, rid = room
    zone("UTC")
    a = ConcileScheduler(log, lambda s: None, owner_id="owner_crashed")
    job = a.create_schedule(room_id=rid, seat_handle="codex", kind="once", expr="1s", prompt="P", now=100)
    claim, = a.claim_due_schedules(now=101)
    assert a._begin_dispatch(a.get_schedule(job["schedule_id"]))  # crashed after this, before any run existed
    b_calls: List[str] = []
    b = ConcileScheduler(log, lambda s: (b_calls.append(s["claim_run_id"]), "run_retry")[1],
                         owner_id="owner_recovery", journaled_dispatch=journaled)
    assert b.tick(now=102) == [] and b.get_schedule(job["schedule_id"])["status"] == "dispatching"

    _expire_owner_lease(log, "owner_crashed")
    results = b.tick(now=103)
    if journaled:  # nothing reached the request journal: safe to dispatch the slot once more
        assert [r["action"] for r in results] == ["dispatched"] and b_calls == [claim["claim_run_id"]]
        assert b.get_schedule(job["schedule_id"])["status"] == "completed"
    else:
        assert results == [] and b_calls == []
        state = b.get_schedule(job["schedule_id"])
        assert state["status"] == expected and state["claim_owner"] == "owner_crashed"
        history, = b.list_schedule_runs(job["schedule_id"])
        assert history["status"] == "needs_reconcile" and "lease expired" in history["error"]


def test_stopped_owner_hands_over_undispatched_claims_but_keeps_inflight_ones(room, zone):
    log, rid = room
    zone("UTC")
    a = ConcileScheduler(log, lambda s: None, owner_id="owner_stop")
    first = a.create_schedule(room_id=rid, seat_handle="codex", kind="once", expr="1s", prompt="P", now=100)
    a.create_schedule(room_id=rid, seat_handle="claude", kind="once", expr="1s", prompt="Q", now=100)
    claims = a.claim_due_schedules(now=101)
    assert len(claims) == 2
    assert a._begin_dispatch(a.get_schedule(first["schedule_id"]))
    assert a.release_owner_lease() is False  # a dispatch may be in flight: keep the lease
    assert _row(log, "SELECT owner_id FROM seat_leases WHERE lease_key = ?", owner_lease_key("owner_stop"))[0]
    with log._write() as conn:
        conn.execute("UPDATE schedules SET status = 'active' WHERE schedule_id = ?", (first["schedule_id"],))
    a.stop()
    assert _row(log, "SELECT owner_id FROM seat_leases WHERE lease_key = ?", owner_lease_key("owner_stop"))[0] == ""
    taken = ConcileScheduler(log, lambda s: "run_new", owner_id="owner_next").tick(now=102)
    assert [r["seat_handle"] for r in taken] == ["claude"]


def test_lost_update_in_finish_dispatch_is_gone(room, zone):
    log, rid = room
    zone("UTC")

    def dispatch(sched):
        # A concurrent writer changes the caps while the run is in flight (e.g. an edited budget).
        with log._write() as conn:
            conn.execute("UPDATE schedules SET budget_json = ? WHERE schedule_id = ?",
                         (json.dumps({"execution_owner": "concile", "max_runs": 5}), sched["schedule_id"]))
        return "run_ok"

    sched = ConcileScheduler(log, dispatch, owner_id="owner_lu")
    job = sched.create_schedule(room_id=rid, seat_handle="codex", kind="cron", expr="* * * * *", prompt="P",
                                budget={"max_runs": 2, "used_runs": 1}, now=_utc(2027, 1, 1))
    assert sched.get_schedule(job["schedule_id"])["budget"]["used_runs"] == 1
    sched.tick(now=_utc(2027, 1, 1, 0, 1))
    stored = _row(log, "SELECT budget_json, used_runs FROM schedules WHERE schedule_id = ?", job["schedule_id"])
    assert json.loads(stored["budget_json"]) == {"execution_owner": "concile", "max_runs": 5}  # not overwritten
    assert stored["used_runs"] == 2
    with pytest.raises(ValueError, match="used_runs"):
        sched.create_schedule(room_id=rid, seat_handle="claude", kind="once", expr="1s", prompt="P",
                              budget={"used_runs": "many"})


# --------------------------------------------------------------------------- sleep/wake


@pytest.mark.parametrize("policy", ["coalesce_one", "skip_missed"])
def test_wake_jump_turns_slots_due_while_asleep_into_missed_slots(room, zone, policy):
    log, rid = room
    zone("UTC")
    clock = FakeClock(10_000.0)
    fired: List[Dict[str, Any]] = []
    sched = ConcileScheduler(log, lambda s: (fired.append(s), "run_w")[1], owner_id="owner_wake",
                             clock=clock.detector(), missed_grace_seconds=60.0)
    job = sched.create_schedule(room_id=rid, seat_handle="codex", kind="once", expr="30s", prompt="P",
                                missed_policy=policy, now=clock.wall)
    clock.sleep(45.0)  # the slot passed while the laptop slept; 15 s late is still inside the grace period
    results = sched.tick(now=clock.wall)
    history, = sched.list_schedule_runs(job["schedule_id"])
    if policy == "skip_missed":
        assert results == [] and fired == []
        assert sched.get_schedule(job["schedule_id"])["status"] == "expired"
        assert (history["status"], history["missed"]) == ("skipped", 1)
    else:
        assert [(r["dispatched"], r["coalesced"], r["missed_intervals"]) for r in results] == [(True, True, 1)]
        assert history["missed"] == 1 and history["status"] == "dispatched"


def test_same_delay_while_awake_is_an_on_time_run(room, zone):
    log, rid = room
    zone("UTC")
    clock = FakeClock(10_000.0)
    sched = ConcileScheduler(log, lambda s: "run_awake", owner_id="owner_awake", clock=clock.detector())
    sched.create_schedule(room_id=rid, seat_handle="codex", kind="once", expr="30s", prompt="P",
                          missed_policy="skip_missed", now=clock.wall)
    clock.awake(45.0)  # e.g. a busy tick, no sleep: within grace, runs normally
    result, = sched.tick(now=clock.wall)
    assert result["dispatched"] and result["coalesced"] is False


def test_cron_coalesces_after_wake_and_resumes_on_local_schedule(room, zone):
    log, rid = room
    zone("Europe/Berlin")
    clock = FakeClock(_utc(2027, 3, 27, 23, 0))  # 00:00 CET
    fired: List[Dict[str, Any]] = []
    sched = ConcileScheduler(log, lambda s: (fired.append(s), "run_c")[1], owner_id="owner_cron",
                             clock=clock.detector())
    job = sched.create_schedule(room_id=rid, seat_handle="codex", kind="cron", expr="*/30 * * * *", prompt="P",
                                now=clock.wall)
    clock.sleep(3 * 3600 + 600)  # sleeps across the DST gap until 04:10 CEST (02:10 UTC)
    result, = sched.tick(now=clock.wall)
    assert result["coalesced"] and len(fired) == 1
    # 00:30, 01:00, 01:30 CET, 03:00 (02:00/02:30 fall into the gap), 03:30, 04:00 CEST: six slots, one run.
    assert result["missed_intervals"] == 5
    assert sched.get_schedule(job["schedule_id"])["next_run_at"] == _utc(2027, 3, 28, 2, 30)  # 04:30 CEST


def test_wake_does_not_fence_leases_or_declare_owners_dead(room, zone, monkeypatch):
    log, rid = room
    zone("UTC")
    clock = FakeClock(50_000.0)
    monkeypatch.setattr(ledger_leases, "WALL_CLOCK", clock.detector())
    ledger = ExecutionLedger(log)
    lease = ledger.acquire_seat_lease(room_id=rid, seat_handle="codex", owner_id="proc_owner", owner_pid=os.getpid(),
                                      ttl_seconds=30.0)
    fence = (lease["lease_key"], "proc_owner", lease["generation"])
    clock.awake(5.0)
    ledger.assert_fence(fence)
    clock.sleep(2 * 3600.0)  # lid closed for two hours: the 30 s lease is far past its wall-clock expiry
    ledger.assert_fence(fence)  # still ours: nobody took it over, the owner merely slept
    ledger.heartbeat_leases([fence], ttl_seconds=30.0)
    renewed = ledger.get_lease(lease["lease_key"])
    assert renewed["expires_at"] == pytest.approx(clock.wall + 30.0)
    with pytest.raises(StaleLeaseOwnerError):
        ledger.assert_fence((lease["lease_key"], "proc_owner", lease["generation"] + 1))
    clock.awake(31.0)  # awake and not heartbeating: a real expiry still fences
    with pytest.raises(StaleLeaseOwnerError):
        ledger.assert_fence(fence)


def test_scheduler_defers_owner_death_verdict_for_one_ttl_after_wake(room, zone):
    log, rid = room
    zone("UTC")
    a = ConcileScheduler(log, lambda s: None, owner_id="owner_sleeper")
    job = a.create_schedule(room_id=rid, seat_handle="codex", kind="once", expr="1s", prompt="P", now=100)
    a.claim_due_schedules(now=101)
    assert a._begin_dispatch(a.get_schedule(job["schedule_id"]))
    _expire_owner_lease(log, "owner_sleeper")  # every lease looks expired right after the host wakes
    clock = FakeClock(1_000_000.0)
    b = ConcileScheduler(log, lambda s: "run_b", owner_id="owner_waking", journaled_dispatch=True,
                         clock=clock.detector())
    clock.sleep(3600.0)
    assert b.tick(now=200) == [] and b.get_schedule(job["schedule_id"])["status"] == "dispatching"
    clock.awake(OWNER_LEASE_TTL_SECONDS + 1.0)  # the sleeper had a full TTL to renew and did not: it is gone
    result, = b.tick(now=300)
    assert result["dispatched"]


# --------------------------------------------------------------------------- poison rows


def test_poison_rows_are_isolated_with_claim_columns(room, zone):
    log, rid = room
    zone("UTC")
    fired: List[str] = []
    sched = ConcileScheduler(log, lambda s: (fired.append(s["schedule_id"]), "run_ok")[1], owner_id="owner_poison")
    rows = {name: sched.create_schedule(room_id=rid, seat_handle=seat, kind="once", expr="1h", prompt=name, now=100)
            for name, seat in (("no_slot", "codex"), ("no_owner", "claude"), ("bad_tz", "hermes"))}
    good = sched.create_schedule(room_id=rid, seat_handle="pi", kind="once", expr="5s", prompt="good", now=100)
    with log._write() as conn:
        conn.execute("UPDATE schedules SET status = 'claimed', claim_owner = 'owner_poison', last_run_id = 'srun_x' "
                     "WHERE schedule_id = ?", (rows["no_slot"]["schedule_id"],))
        conn.execute("UPDATE schedules SET status = 'dispatching', claim_slot = 100, last_run_id = 'srun_y' "
                     "WHERE schedule_id = ?", (rows["no_owner"]["schedule_id"],))
        conn.execute("UPDATE schedules SET kind = 'cron', expr = '* * * * *', tz = 'Mars/Base', next_run_at = 101 "
                     "WHERE schedule_id = ?", (rows["bad_tz"]["schedule_id"],))
    results = sched.tick(now=106)
    assert [r["schedule_id"] for r in results if r["dispatched"]] == [good["schedule_id"]] and len(fired) == 1
    for name, status in (("no_slot", "needs_reconcile"), ("no_owner", "needs_reconcile"), ("bad_tz", "paused")):
        after = sched.get_schedule(rows[name]["schedule_id"])
        assert after["status"] == status, name
    assert sched.get_schedule(rows["no_slot"]["schedule_id"])["budget"]["last_error"]
    assert sched.tick(now=107) == []


# --------------------------------------------------------------------------- migration 003


def _load_fixture(db_path: Path, name: str) -> Path:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    sql = (FIXTURES / name).read_text(encoding="utf-8").replace(
        "CREATE TABLE IF NOT EXISTS sqlite_sequence(name,seq);\n", "")
    with closing(sqlite3.connect(db_path)) as conn:
        conn.executescript(sql)
    return db_path


def _dict_rows(db: Path, sql: str, *params: Any) -> List[Dict[str, Any]]:
    with closing(sqlite3.connect(db)) as conn:
        conn.row_factory = sqlite3.Row
        return [dict(r) for r in conn.execute(sql, params)]


@pytest.mark.parametrize("fixture", RELEASE_FIXTURES)
def test_migration_003_on_release_fixtures(tmp_path, zone, fixture):
    zone("Europe/Berlin")
    db = _load_fixture(tmp_path / "old" / "concile.db", fixture)
    room_id = _dict_rows(db, "SELECT room_id FROM schedules LIMIT 1")[0]["room_id"]
    with closing(sqlite3.connect(db)) as conn:
        conn.execute("INSERT OR REPLACE INTO meta (key, value, updated_at) VALUES ('ui_locale', 'de', 1)")
        # Claim and counter data the old scheduler kept in budget_json.
        conn.execute(
            "INSERT INTO schedules VALUES ('sch_fixture_busy', ?, 'claude', 'cron', '*/5 * * * *', 'Busy', ?, "
            "'coalesce_one', 'dispatching', 1796634300.0, 'srun_fixture', 1796570769.0)",
            (room_id, json.dumps({"execution_owner": "concile", "max_runs": 9, "used_runs": 3, "used_tokens": 120,
                                  "used_usd": 0.25, "used_seconds": 4.5, "used_bogus": 1,
                                  "_claim": {"slot": 1796634000.0, "missed": 2, "pid": 4242}})))
        conn.execute(
            "INSERT INTO schedules VALUES ('sch_fixture_done', ?, 'codex', 'once', '1s', 'Done', ?, "
            "'coalesce_one', 'completed', NULL, '', 1796570770.0)",
            (room_id, json.dumps({"execution_owner": "concile", "used_runs": "x", "last_run_status": "completed"})))
        # Gate failures never removed the claim: it becomes the slot's history row.
        conn.execute(
            "INSERT INTO schedules VALUES ('sch_fixture_blocked', ?, 'pi', 'once', '1s', 'Blocked', ?, "
            "'coalesce_one', 'policy_blocked', 1796634000.0, 'srun_blocked', 1796570771.0)",
            (room_id, json.dumps({"execution_owner": "concile", "policy_blocked": True,
                                  "_claim": {"slot": 1796634000.0, "missed": 0}})))
        conn.commit()
    before = {r["schedule_id"]: r for r in _dict_rows(db, "SELECT * FROM schedules")}
    events_before = len(_dict_rows(db, "SELECT seq FROM events"))

    result = migrate_database(db)
    assert 3 in result.applied and result.backup_path is not None
    fresh = tmp_path / "fresh" / "concile.db"
    migrate_database(fresh)
    with closing(sqlite3.connect(db)) as old, closing(sqlite3.connect(fresh)) as new:
        assert schema_signature(old) == schema_signature(new)
        assert old.execute("PRAGMA foreign_key_check").fetchall() == []

    after = {r["schedule_id"]: r for r in _dict_rows(db, "SELECT * FROM schedules")}
    assert set(after) == set(before)
    for sid, row in after.items():
        assert row["tz"] == "Europe/Berlin"
        assert row["next_run_at"] == before[sid]["next_run_at"]  # not recomputed
        assert {k: row[k] for k in ("expr", "prompt", "status", "created_at")} == {
            k: before[sid][k] for k in ("expr", "prompt", "status", "created_at")}
    busy = after["sch_fixture_busy"]
    assert json.loads(busy["budget_json"]) == {"execution_owner": "concile", "max_runs": 9, "used_bogus": 1}
    assert (busy["used_runs"], busy["used_tokens"], busy["used_usd"], busy["used_seconds"]) == (3, 120, 0.25, 4.5)
    assert (busy["claim_owner"], busy["claim_slot"], busy["claim_missed"]) == ("legacy_pid_4242", 1796634000.0, 2)
    done = after["sch_fixture_done"]
    # The invalid counter stays in budget_json; `last_run_status` stays because no run backs it.
    assert json.loads(done["budget_json"]) == {"execution_owner": "concile", "used_runs": "x",
                                               "last_run_status": "completed"}
    assert after["sch_fixture_paused"]["budget_json"] == before["sch_fixture_paused"]["budget_json"]

    notes = _dict_rows(db, "SELECT * FROM events WHERE kind = 'system_note' AND metadata_json LIKE ?",
                       "%schedule_tz_migration%")
    assert len(_dict_rows(db, "SELECT seq FROM events")) == events_before + 1
    note, = notes
    meta = json.loads(note["metadata_json"])
    assert note["room_id"] == room_id and meta["tz"] == "Europe/Berlin"
    assert meta["schedule_ids"] == ["sch_fixture_cron", "sch_fixture_paused", "sch_fixture_busy"]
    assert note["content"].startswith(t("scheduler.tz_migrated", "de", tz="Europe/Berlin"))
    # `0 9 * * *` was 09:00 UTC = 10:00 CET; the pending run keeps its time, the next one is 09:00 local.
    assert t("scheduler.tz_migrated_line", "de", sid="sch_fixture_cron", expr="0 9 * * *", seat="codex",
             next_run="2026-12-07 10:00", following="2026-12-08 09:00") in note["content"]
    assert t("scheduler.tz_migrated_line", "de", sid="sch_fixture_paused", expr="30 7 * * 1", seat="codex",
             next_run="2026-12-07 08:30", following="2026-12-14 07:30") in note["content"]
    assert json.loads(after["sch_fixture_blocked"]["budget_json"]) == {"execution_owner": "concile",
                                                                       "policy_blocked": True}
    assert _dict_rows(db, "SELECT schedule_run_id, schedule_id, slot, owner_id, status FROM schedule_runs") == [
        {"schedule_run_id": "srun_blocked", "schedule_id": "sch_fixture_blocked", "slot": 1796634000.0,
         "owner_id": "legacy", "status": "policy_blocked"}]

    # The migrated legacy claim belongs to no live owner: a scheduler recovers it instead of waiting on a PID.
    with closing(EventLog(db)) as log:
        sched = ConcileScheduler(log, lambda s: "run_after_migration", owner_id="owner_post", journaled_dispatch=True)
        sched.tick(now=1796634400.0)
        busy_after = sched.get_schedule("sch_fixture_busy")
        assert (busy_after["status"], busy_after["budget"]["used_runs"], busy_after["claim_owner"]) == ("active", 4, "")
        history = sched.list_schedule_runs("sch_fixture_busy")
        assert [(h["schedule_run_id"], h["owner_id"], h["status"]) for h in history] == [
            ("srun_fixture", "owner_post", "dispatched")]
        assert migrate_database(db).applied == ()


def test_migration_003_in_utc_adds_no_notice(tmp_path, zone):
    zone("UTC", "fallback")
    db = _load_fixture(tmp_path / "concile.db", "db_v1_2_0.sql")
    events = len(_dict_rows(db, "SELECT seq FROM events"))
    migrate_database(db)
    assert len(_dict_rows(db, "SELECT seq FROM events")) == events
    assert {r["tz"] for r in _dict_rows(db, "SELECT tz FROM schedules")} == {"UTC"}
