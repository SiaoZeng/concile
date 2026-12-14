"""Work panel, wait decisions and explicit reconciliation across two clients."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

import pytest

from concile.event_log import EventLog
from concile.ledger_work import WorkItemError
from test_concile_characterization import Harness
from test_work_coordination import DONE


@pytest.fixture
def harness(tmp_path, monkeypatch):
    h = Harness(tmp_path, monkeypatch, auto_mode="complete", auto_max_rounds=5)
    for provider in h.providers.values():
        provider.default_text = DONE
    try:
        yield h
    finally:
        h.close()


def put(h, kind, key, **overrides):
    fields = dict(kind=kind, target="user" if kind == "decision" else "codex", source="pi",
                  summary=key, origin=key, reference="run1")
    return h.log.put_work_item(h.room_id, **{**fields, **overrides})


def test_wait_is_not_a_replay_prompt_and_new_tasks_still_run(harness):
    h = harness
    put(h, "job", "export", state="waiting")
    put(h, "job", "observation", state="running")
    for n in range(2):
        result = h.finish(h.send_async(f"@pi Independent question {n}"))
        assert result["autopilot"]["stop_reason"] == "work_pending"
        note = h.log.list_events(h.room_id)[-1]["metadata"]
        assert note["resumable"] is False and note["work_blockers"] == {"job": 2, "decision": 0, "request": 0}
        assert len(h.providers["pi"].calls) == n + 1


def test_structured_request_outside_group_is_visible_without_starting_target(harness):
    h = harness
    text = 'CONCILE_WORK {"kind":"request","to":"@codex","summary":"Check this"}\n' + DONE.splitlines()[-1]
    h.providers["pi"].script("reply", text=text)
    result = h.finish(h.send_async("@pi Only you"))
    assert not h.providers["codex"].calls
    assert result["autopilot"]["stop_reason"] == "work_pending"
    assert h.log.list_events(h.room_id)[-1]["metadata"]["work_blockers"]["request"] == 1


def test_blocker_and_history_survive_first_page(harness):
    h = harness
    decision = put(h, "decision", "approval")
    for n in range(104):
        put(h, "request", f"task{n}")
    snap = h.orch.get_snapshot(h.room_id)
    assert snap["work_total"] == snap["work_open"] == 105
    assert len(snap["work_items"]) == 100
    assert snap["work_items"][0]["item_id"] == decision["item_id"]
    rest = h.orch.catalog.work_page(h.room_id, 1)
    assert len(rest["work_items"]) == 5
    assert len({r["item_id"] for r in snap["work_items"] + rest["work_items"]}) == 105


def test_explicit_reconciliation_is_atomic_and_keeps_canonical_job(harness):
    from concile.work_panel import reconcile_job

    h = harness
    a, b = [put(h, "job", name, state="waiting") for name in ("one", "two")]
    assert h.log.work_blockers(h.room_id)["job"] == 2
    with closing(EventLog(h.log.db_path)) as db, ThreadPoolExecutor(max_workers=2) as pool:
        def link(log, source, target):
            try:
                reconcile_job(log, h.room_id, source["item_id"], 1, target["item_id"], 1)
                return True
            except WorkItemError:
                return False

        first, second = pool.submit(link, h.log, a, b), pool.submit(link, db, b, a)
        assert first.result() != second.result()
    main, other = h.log.list_work_items(h.room_id)
    assert main["state"] == "waiting"
    assert other["state"] == "cancelled" and other["duplicate_of"] == main["item_id"]
    assert h.log.work_blockers(h.room_id)["job"] == 1


def test_no_reconciliation_on_stale_unrelated_or_dependent_jobs(harness):
    from concile.work_panel import reconcile_job

    h = harness
    a = put(h, "job", "original")
    b = put(h, "job", "second")
    c = put(h, "request", "other")
    for target, rev in ((a, 1), (b, 5), (c, 1)):
        with pytest.raises(WorkItemError):
            reconcile_job(h.log, h.room_id, a["item_id"], 1, target["item_id"], rev)
    put(h, "job", "dependent", depends_on=a["item_id"])
    with pytest.raises(WorkItemError):
        reconcile_job(h.log, h.room_id, a["item_id"], 1, b["item_id"], 1)
    assert h.log.get_work_item(h.room_id, a["item_id"])["state"] == "pending"


def test_lean_decisions_match_python():
    from concile.work_gate import WorkGate

    table = (Path(__file__).parents[1] / "tests/fixtures/work_gate.txt").read_text().strip()
    assert len(table) == 1024
    for n, expected in enumerate(table):
        assert WorkGate(*(bool(n & 1 << bit) for bit in range(10))).choose() == expected, n


def test_cancel_source_after_confirmation_prevents_queued_live_send(tmp_path, monkeypatch):
    from threading import Event

    from concile.services.autopilot import AutopilotService
    from concile.work_protocol import confirm_draft
    from test_work_coordination import QUESTION

    pending = []
    queued = Event()

    def enqueue(self, send):
        pending.append(send)
        queued.set()

    monkeypatch.setattr(AutopilotService, "submit_peer", enqueue)
    h = Harness(tmp_path, monkeypatch, gates=["source", "target"], auto_mode="complete", auto_max_rounds=3)
    try:
        h.orch.autopilot.rolling_grace_s = 0
        h.providers["pi"].script("reply", text=DONE, gate="source")
        h.providers["codex"].script("reply", text=DONE, gate="target")
        box = h.send_async("Start both")
        h.gates.wait_reached("source")
        h.gates.wait_reached("target")
        run = h.log.list_runs(h.room_id)[0]["run_id"]
        h.log.coalescer.update_seat(run, "pi", {"status": "streaming", "partial_text": QUESTION})
        draft, = h.orch.get_snapshot(h.room_id)["work_drafts"]
        confirm_draft(h.orch, h.log.get_room(h.room_id), draft["draft_id"])
        assert queued.wait(3)
        assert h.log.request_cancel(h.room_id, ["pi"], run_id=run)
        pending[0]()
        assert not h.providers["codex"].steers
        h.gates.release("source")
        h.gates.release("target")
        h.finish(box)
    finally:
        h.close()


def test_confirmed_draft_outside_first_page_does_not_resurface(harness):
    from concile.work_panel import read_panel

    h = harness
    item = put(h, "request", "work_accepted")
    h.log.transition_work_item(h.room_id, item["item_id"], revision=1, state="completed")
    for n in range(100):
        put(h, "job", f"job{n}")
    page = read_panel(h.log, h.room_id, 0, [{"draft_id": "work_accepted"}, {"draft_id": "new"}])
    assert page["work_drafts"] == [{"draft_id": "new"}]
    assert not any(row["item_id"] == item["item_id"] for row in page["work_items"])


def test_independent_work_can_finish_while_a_local_decision_is_open(harness):
    h = harness
    h.providers["pi"].script("reply", text='CONCILE_WORK {"kind":"decision","summary":"Publish?","reference":"v1"}\n'
                             '[CONCILE_STATUS status=continue reason="Finish the independent preview"]')
    result = h.finish(h.send_async("@pi Finish preview"))
    assert len(h.providers["pi"].calls) == 2
    assert result["autopilot"]["stop_reason"] == "work_pending"
    assert h.log.work_blockers(h.room_id)["decision"] == 1
