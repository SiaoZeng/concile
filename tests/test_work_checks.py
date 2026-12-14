"""Explicit, single-use observations. Fake clock and temporary databases only."""

from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager

import pytest

from concile.event_log import EventLog
from concile.ledger_work import WorkItemError
from concile.orchestrator import ConcileOrchestrator

CFG = {"provider": "claude", "handle": "observer", "enabled": True, "access_mode": "read-only"}


class Observer:
    def __init__(self):
        self.prompts = []

    def is_available(self):
        return True

    def run_turn(self, prompt, **kwargs):
        self.prompts.append(prompt)
        return {"response": "No changes."}


@contextmanager
def _session(tmp_path):
    with closing(EventLog(tmp_path / "jobs.db")) as log, closing(
        ConcileOrchestrator(event_log=log, claude=Observer())
    ) as orch:
        yield orch


def _job(orch, tmp_path, **fields):
    rid = orch.log.ensure_room(workspace_path=str(tmp_path), seat_configs=[CFG], auto_mode="complete")["room_id"]
    data = dict(kind="job", target="observer", source="user", summary="Check stage", origin="ui1",
                reference="v2", due_at=time.time() + 12 * 3600)
    return orch.log.put_work_item(rid, **{**data, **fields})


def _schedule(orch, job):
    from concile.work_checks import schedule_check

    return schedule_check(orch, job["room_id"], job["item_id"], job["revision"])


def _finish(orch, run_id):
    deadline = time.monotonic() + 4
    while time.monotonic() < deadline and not orch.log.get_run(run_id)["completed_at"]:
        time.sleep(0.01)
    return orch.log.get_run(run_id)["status"]


@pytest.mark.parametrize("state", ["pending", "waiting"])
def test_once_twelve_hours_restart_and_no_autopilot(tmp_path, state):
    from concile.work_checks import check_id

    with _session(tmp_path) as orch:
        job = _job(orch, tmp_path, state=state)
        due, rid = job["due_at"], job["room_id"]
        assert not orch.scheduler.list_schedules(room_id=rid)
        sched = _schedule(orch, job)
        assert sched["schedule_id"] == check_id(job)
        assert sched["next_run_at"] == due and sched["kind"] == "once"
        assert not orch.scheduler.tick(now=due - 1)
    with _session(tmp_path) as orch:
        result, = orch.scheduler.tick(now=due)
        assert result["dispatched"], result
        assert _finish(orch, result["run_id"]) == "completed"
        assert len(orch.claude.prompts) == 1 and job["item_id"] in orch.claude.prompts[0]
        assert not orch.scheduler.tick(now=due + 12 * 3600)
        assert len(orch.log.list_runs(rid)) == 1
        assert orch.log.get_work_item(rid, job["item_id"]) == job


@pytest.mark.parametrize("change", ["cancelled", "waiting", "archived", "model", "permission", "disabled",
                                    "instance", "busy", "resource", "prompt"])
def test_revalidate_mutable_state_at_due_time(tmp_path, change):
    with _session(tmp_path) as orch:
        log = orch.log
        job = _job(orch, tmp_path, resource="stage")
        rid = job["room_id"]
        sched = _schedule(orch, job)
        if change in ("cancelled", "waiting"):
            log.transition_work_item(rid, job["item_id"], revision=1, state=change)
            assert orch.scheduler.get_schedule(sched["schedule_id"])["status"] == "cancelled"
        elif change == "archived":
            log.set_room_flags(rid, archived=True)
        elif change in ("model", "permission", "disabled"):
            updates = {"model": {"model": "new-model"}, "permission": {"access_mode": "full-access"},
                       "disabled": {"enabled": False}}
            log.ensure_room(room_id=rid, seat_configs=[{**CFG, **updates[change]}])
        elif change == "instance":
            with log._write() as conn:
                conn.execute("UPDATE provider_instances SET updated_at=updated_at + 1 WHERE instance_id='claude'")
        elif change == "busy":
            log.create_run(room_id=rid, round_id="round1", mode="chat", prompt_preview="busy", seat_configs=[CFG])
        elif change == "resource":
            log.put_work_item(rid, kind="job", source="user", target="observer", origin="ui2",
                              summary="Already in use", resource="Stage", state="running")
        elif change == "prompt":
            with log._write() as conn:
                conn.execute("UPDATE schedules SET prompt='Unapproved' WHERE schedule_id=?", (sched["schedule_id"],))
        results = orch.scheduler.tick(now=job["due_at"])
        assert all(not result["dispatched"] for result in results)
        assert len(log.list_runs(rid)) == int(change == "busy")
        assert not orch.claude.prompts


@pytest.mark.parametrize("fields", [
    {"state": "running"}, {"state": "blocked"}, {"due_at": None}, {"due_at": 1},
    {"kind": "request"}, {"target": "user"}, {"kind": "decision", "target": "user"},
])
def test_no_timer_without_eligible_work(tmp_path, fields):
    with _session(tmp_path) as orch:
        job = _job(orch, tmp_path, **fields)
        with pytest.raises(WorkItemError):
            _schedule(orch, job)
        assert not orch.scheduler.list_schedules()


def test_unapproved_dependency_and_permission_denied(tmp_path):
    with _session(tmp_path) as orch:
        decision = _job(orch, tmp_path, kind="decision", target="user")
        rid = decision["room_id"]
        job = orch.log.put_work_item(rid, kind="job", source="user", target="observer", origin="ui2",
                                     summary="Status", depends_on=decision["item_id"], due_at=decision["due_at"])
        with pytest.raises(WorkItemError):
            _schedule(orch, job)
        orch.log.transition_work_item(rid, decision["item_id"], revision=1, state="completed", detail="Approved")
        with pytest.raises(WorkItemError):
            _schedule(orch, dict(job, revision=2))
        orch.scheduler.set_enabled(False)
        with pytest.raises(WorkItemError):
            _schedule(orch, job)
        orch.scheduler.set_enabled(True)
        orch.log.ensure_room(room_id=rid, seat_configs=[{**CFG, "access_mode": "full-access"}])
        with pytest.raises(WorkItemError):
            _schedule(orch, job)
        assert not orch.scheduler.list_schedules()


def test_duplicate_concurrent_creation_one_winner_and_visible_snapshot(tmp_path):
    with _session(tmp_path) as orch, ThreadPoolExecutor(max_workers=2) as workers:
        job = _job(orch, tmp_path)
        assert orch.get_snapshot(job["room_id"])["work_items"][0]["check_eligible"]
        barrier = threading.Barrier(2)

        def schedule():
            barrier.wait(timeout=3)
            try:
                _schedule(orch, job)
                return True
            except WorkItemError:
                return False

        assert sum(f.result() for f in [workers.submit(schedule), workers.submit(schedule)]) == 1
        assert len(orch.scheduler.list_schedules()) == 1
        item, = orch.get_snapshot(job["room_id"])["work_items"]
        assert item["check_status"] == "active" and not item["check_eligible"]


@pytest.mark.parametrize("before", ["create_schedule", "create_run"])
def test_cancel_race_inside_admission_before_write(tmp_path, monkeypatch, before):
    with _session(tmp_path) as orch:
        job = _job(orch, tmp_path)
        rid = job["room_id"]
        obj = orch.scheduler if before == "create_schedule" else orch.log
        create = getattr(obj, before)

        def cancel_then_create(**kwargs):
            orch.log.transition_work_item(rid, job["item_id"], revision=1, state="cancelled")
            return create(**kwargs)

        monkeypatch.setattr(obj, before, cancel_then_create)
        if before == "create_schedule":
            with pytest.raises(WorkItemError):
                _schedule(orch, job)
            assert not orch.scheduler.list_schedules()
        else:
            _schedule(orch, job)
            result, = orch.scheduler.tick(now=job["due_at"])
            assert not result["dispatched"]
        assert not orch.log.list_runs(rid) and not orch.claude.prompts
        assert not any(e["kind"] == "question" for e in orch.log.list_events(rid))


def test_cancel_while_waiting_for_seat_lock(tmp_path):
    with _session(tmp_path) as orch:
        job = _job(orch, tmp_path)
        rid = job["room_id"]
        _schedule(orch, job)
        with orch.seat_locks.get(rid, "observer"):
            started, = orch.scheduler.tick(now=job["due_at"])
            orch.log.transition_work_item(rid, job["item_id"], revision=1, state="cancelled")
        assert _finish(orch, started["run_id"]) == "error"
        assert not orch.claude.prompts


def test_rewind_removes_timer_payload(tmp_path):
    with _session(tmp_path) as orch:
        rid = orch.log.ensure_room(workspace_path=str(tmp_path), seat_configs=[CFG])["room_id"]
        orch.log.append_event(rid, kind="question", author_seat="user", content="Review")
        job = orch.log.put_work_item(rid, kind="job", source="user", target="observer", origin="ui2",
                                     summary="Status", due_at=time.time() + 3600)
        _schedule(orch, job)
        orch.log.rewind_room_events(rid, 0)
        assert not orch.scheduler.list_schedules()
        assert not orch.scheduler.tick(now=job["due_at"])


def test_observation_never_resumes_or_advances_provider_session(tmp_path, monkeypatch):
    with _session(tmp_path) as orch:
        job = _job(orch, tmp_path)
        rid = job["room_id"]
        ev = orch.log.append_event(rid, kind="question", author_seat="user", content="Previous")
        orch.log.upsert_seat_session(rid, "observer", external_thread_id="original", last_projected_seq=ev["seq"])
        orch.log.append_event(rid, kind="question", author_seat="user", content="Unrelated pending question")
        before = orch.log.get_seat_session(rid, "observer")
        calls = []

        def answer(prompt, **kwargs):
            calls.append((prompt, kwargs))
            return {"response": "Unknown", "thread_id": "isolated"}

        monkeypatch.setattr(orch.claude, "run_turn", answer)
        schedule = _schedule(orch, job)
        result, = orch.scheduler.tick(now=job["due_at"])
        assert _finish(orch, result["run_id"]) == "completed"
        (prompt, kwargs), = calls
        assert "Unrelated pending question" not in prompt and job["item_id"] in prompt
        assert "original" not in kwargs.values()
        assert orch.log.get_seat_session(rid, "observer") == before
        reply = orch.log.list_events(rid)[-1]
        assert reply["metadata"]["work_check_id"] == schedule["schedule_id"]
        assert "delivered_seqs" not in reply["metadata"]


def test_observation_never_retries_against_the_main_session(tmp_path, monkeypatch):
    from concile.redaction import SessionResumeError

    with _session(tmp_path) as orch:
        job = _job(orch, tmp_path)
        rid = job["room_id"]
        orch.log.upsert_seat_session(rid, "observer", external_thread_id="original")
        calls = []

        def fail(prompt, **kwargs):
            calls.append(prompt)
            raise SessionResumeError("Gone")

        monkeypatch.setattr(orch.claude, "run_turn", fail)
        _schedule(orch, job)
        result, = orch.scheduler.tick(now=job["due_at"])
        assert _finish(orch, result["run_id"]) == "error"
        assert len(calls) == 1
        assert orch.log.get_seat_session(rid, "observer")["external_thread_id"] == "original"


def test_protected_stateless_transport_and_unenforceable_read_only_refusal(tmp_path):
    class ProtectedObserver:
        supports_acp_transport = True

        def __init__(self):
            self.calls = []

        def is_available(self):
            return True

        def capabilities(self):
            return {"provider": "antigravity", "supports_acp_transport": True}

        def run_acp_stateless_sidecar(self, prompt, **kwargs):
            self.calls.append("isolated")
            return {"response": "Unknown", "btw_sidecar": True}

        def run_acp_turn(self, *args, **kwargs):
            self.calls.append("shared")
            raise AssertionError("The timer must never resume the shared session")

    adapter = ProtectedObserver()
    with closing(EventLog(tmp_path / "checks.db")) as log, closing(
        ConcileOrchestrator(event_log=log, agy=adapter)
    ) as orch:
        seats = [{**CFG, "provider": provider, "handle": provider} for provider in ("antigravity", "codex")]
        rid = log.ensure_room(workspace_path=str(tmp_path), seat_configs=seats)["room_id"]
        data = dict(kind="job", source="user", summary="Status", origin="ui1", due_at=time.time() + 3600)
        unprotected = log.put_work_item(rid, target="codex", **data)
        with pytest.raises(WorkItemError):
            _schedule(orch, unprotected)
        protected = log.put_work_item(rid, target="antigravity", **data)
        _schedule(orch, protected)
        result, = orch.scheduler.tick(now=protected["due_at"])
        assert _finish(orch, result["run_id"]) == "completed"
        assert adapter.calls == ["isolated"]
        assert "btw_sidecar" not in log.list_events(rid)[-1]["metadata"]


def test_check_visibility_independent_of_schedule_history_window(tmp_path, monkeypatch):
    with _session(tmp_path) as orch:
        job = _job(orch, tmp_path)
        sched = _schedule(orch, job)
        # The scheduler tab lists the first 200 schedules. An omitted timer is still armed.
        monkeypatch.setattr(orch.scheduler, "list_schedules", lambda **kwargs: [
            {"schedule_id": f"sch_old_{i}", "status": "completed"} for i in range(200)
        ])
        item, = orch.get_snapshot(job["room_id"])["work_items"]
        assert item["check_status"] == sched["status"] and not item["check_eligible"]


@pytest.mark.parametrize("phase", ["claimed", "dispatching", "writing_note"])
def test_rewind_retires_claims_without_recreating_history(tmp_path, monkeypatch, phase):
    with _session(tmp_path) as orch:
        log, scheduler = orch.log, orch.scheduler
        rid = log.ensure_room(workspace_path=str(tmp_path), seat_configs=[CFG])["room_id"]
        log.append_event(rid, kind="question", author_seat="user", content="Review")
        job = log.put_work_item(rid, kind="job", source="user", target="observer", origin="ui2",
                                summary="Discarded stage", due_at=time.time() + 3600)
        sid = _schedule(orch, job)["schedule_id"]
        claimed, = scheduler.claim_due_schedules(now=job["due_at"])
        if phase == "claimed":
            log.rewind_room_events(rid, 0)
            assert not scheduler._begin_dispatch(claimed)
        elif phase == "dispatching":
            check = scheduler.check_policy_fn

            def rewind_then_check(sched):
                log.rewind_room_events(rid, 0)
                return check(sched)

            monkeypatch.setattr(scheduler, "check_policy_fn", rewind_then_check)
        else:
            original = log.append_event

            def rewind_then_append(*args, **kwargs):
                log.rewind_room_events(rid, 0)
                return original(*args, **kwargs)

            monkeypatch.setattr(scheduler, "check_policy_fn", lambda _: False)
            monkeypatch.setattr(log, "append_event", rewind_then_append)

        scheduler.tick(now=job["due_at"])
        assert not scheduler.tick(now=job["due_at"] + 300)
        assert not scheduler.get_schedule(sid)
        assert not log.list_events(rid)
        assert not log.list_work_items(rid)
        assert not orch.claude.prompts and not log.list_runs(rid)
        history, = scheduler.list_schedule_runs(sid)
        assert history["status"] == {"claimed": "cancelled", "dispatching": "needs_reconcile",
                                     "writing_note": "policy_blocked"}[phase]
        assert history["finished_at"] is not None
        assert "Discarded stage" not in str(history)


@pytest.mark.parametrize("state,due", [("waiting", None), ("running", None), ("waiting", 1)])
def test_explicit_check_now_no_implicit_grant_and_no_replay(tmp_path, state, due):
    from concile.work_checks import schedule_check

    with _session(tmp_path) as orch:
        job = _job(orch, tmp_path, due_at=due, state=state)
        rid, iid = job["room_id"], job["item_id"]
        item, = orch.get_snapshot(rid)["work_items"]
        assert item["check_now_eligible"] and not item["check_eligible"]
        with pytest.raises(WorkItemError):
            _schedule(orch, job)
        assert not orch.scheduler.list_schedules()
        sched = schedule_check(orch, rid, iid, 1, immediate=True)
        with pytest.raises(WorkItemError):
            schedule_check(orch, rid, iid, 1, immediate=True)
        result, = orch.scheduler.tick(now=sched["next_run_at"] + 1)
        assert result["dispatched"] and _finish(orch, result["run_id"]) == "completed"
        assert len(orch.claude.prompts) == 1
        assert not orch.scheduler.tick(now=time.time() + 999)
        assert orch.log.get_work_item(rid, iid) == job


def test_no_silent_rescheduling_or_invalidating_a_pending_observation(tmp_path):
    from concile.work_checks import schedule_check

    with _session(tmp_path) as orch:
        job = _job(orch, tmp_path, state="waiting")
        rid, iid = job["room_id"], job["item_id"]
        with pytest.raises(WorkItemError):
            schedule_check(orch, rid, iid, 1, immediate=True)
        scheduled = _schedule(orch, job)
        with pytest.raises(WorkItemError):
            orch.log.transition_work_item(rid, iid, revision=1, state="waiting", detail="Same queue")
        assert orch.scheduler.get_schedule(scheduled["schedule_id"])["status"] == "active"


@pytest.mark.parametrize("change", ["expired", "different_slot", "write_access", "withdrawn"])
def test_immediate_grant_cannot_be_reused_after_change(tmp_path, change, monkeypatch):
    from concile import work_checks

    with _session(tmp_path) as orch:
        job = _job(orch, tmp_path, due_at=None, state="running")
        rid, iid = job["room_id"], job["item_id"]
        sched = work_checks.schedule_check(orch, rid, iid, 1, immediate=True)
        now = sched["next_run_at"]
        if change == "expired":
            monkeypatch.setattr(time, "time", lambda: now + 301)
        elif change == "different_slot":
            with orch.log._write() as c:
                c.execute("UPDATE schedules SET next_run_at=? WHERE schedule_id=?", (now - 1, sched["schedule_id"]))
        elif change == "write_access":
            orch.log.ensure_room(room_id=rid, seat_configs=[{**CFG, "access_mode": "full-access"}])
        else:
            orch.log.transition_work_item(rid, iid, revision=1, state="review", detail="Reviewed")
        assert not any(result["dispatched"] for result in orch.scheduler.tick(now=now + 1))
        assert not orch.log.list_runs(rid) and not orch.claude.prompts


def test_signed_observation_preserves_long_technical_evidence(tmp_path):
    import json

    with _session(tmp_path) as orch:
        job = _job(orch, tmp_path, state="waiting", summary="s" * 2200, reference="ref/" * 200)
        evidence = '  "frame" \n' + "a " * 82000 + "MID\tEND\n"
        job = orch.log.transition_work_item(job["room_id"], job["item_id"], revision=1, state="waiting", detail=evidence)
        assert job["detail"] == evidence
        scheduled = _schedule(orch, job)
        assert json.dumps(evidence) in scheduled["prompt"]
        result, = orch.scheduler.tick(now=job["due_at"])
        assert result["dispatched"], result
        assert _finish(orch, result["run_id"]) == "completed"
        assert json.dumps(evidence) in orch.claude.prompts[-1]
