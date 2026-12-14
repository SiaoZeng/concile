"""Exact protected work records across chat, one-shot reports and independent team turns."""
import json

from concile.work_markers import reports_from
from concile.work_protocol import work_context
from test_concile_characterization import Harness
from test_work_coordination import DONE
from test_work_flow import put
from test_work_team import dispatch, finish, snap


def test_escaped_json_and_long_batches_do_not_hide_earlier_reports():
    reports = [{"kind": "job", "summary": str(i), "reference": f"job-{i}"} for i in range(20)]
    reports.insert(12, {"kind": "request", "to": "@pi", "summary": '"' * 1900})
    body = "".join("CONCILE_WORK " + json.dumps(report) + "\n" for report in reports)
    assert reports_from(body + DONE.splitlines()[-1]) == reports


def _records(text):
    rows = [json.loads(line) for line in text.splitlines() if line.startswith('{"item_id":')]
    assert len(rows) == len({r["item_id"] for r in rows})
    return {r["item_id"]: r for r in rows}


def test_owner_status_and_team_use_the_same_complete_records_with_scoped_rights(tmp_path, monkeypatch):
    h = Harness(tmp_path, monkeypatch, auto_mode="complete", auto_max_rounds=5)
    try:
        h.orch.autopilot.rolling_grace_s = 0
        for p in h.providers.values():
            p.default_text = DONE
        jobs = {}
        for n in range(17):
            row = put(h, "job", f"job-{n}", source="user", target="pi", state="running",
                      summary="begin " * 100 + f"task {n}" + " end" * 135, reference=f"record-{n}")
            iid = row["item_id"]
            jobs[iid] = h.log.transition_work_item(
                h.room_id, iid, revision=1, state="waiting",
                detail='"' * 820 + f"\nresult {n}\n" + "\\" * 820)
        owner = work_context(h.log, h.room_id, "pi")
        assert owner["revisions"] == {iid: j["revision"] for iid, j in jobs.items()}
        records = _records(owner["text"])
        for iid, job in jobs.items():
            assert all(records[iid][field] == job[field] for field in ("summary", "detail", "reference"))
            assert "review" in records[iid]["allowed_next"] and "completed" not in records[iid]["allowed_next"]
        assert not work_context(h.log, h.room_id, "codex")
        h.finish(h.send_async("Check outputs"))
        for action in ("work_review", "work_team"):
            offer = snap(h)[action]
            assert set(offer["items"]) == set(jobs)
            assert not dispatch(h, offer, action, action).get("isError")
            finish(h, action)
            assert _records(h.providers["pi"].calls[-1]["prompt"]) == records
        peer = _records(h.providers["codex"].calls[-1]["prompt"])
        assert peer == {iid: dict(record, allowed_next=[]) for iid, record in records.items()}
    finally:
        h.close()


def test_no_partial_consent_and_large_review_does_not_hide_the_pause(tmp_path, monkeypatch):
    h = Harness(tmp_path, monkeypatch, auto_mode="complete", auto_max_rounds=5)
    try:
        h.orch.autopilot.rolling_grace_s = 0
        for p in h.providers.values():
            p.default_text = DONE
        ids = [put(h, "job", f"run-{n}", source="user", target="pi", state="running")["item_id"] for n in range(101)]
        h.finish(h.send_async("Check together"))
        panel = snap(h)
        assert panel["work_blockers"]["observing"] == 101 and len(panel["work_items"]) == 100
        assert not panel.get("work_review") and not panel.get("work_team")
        assert set(_records(h.providers["pi"].calls[-1]["prompt"])) == set(ids)
        h.log.transition_work_item(h.room_id, ids.pop(), revision=1, state="cancelled")
        offer = snap(h)["work_review"]
        assert set(offer["items"]) == set(ids)
        reports = [dict(item_id=iid, revision=1, state="review", detail="Verified") for iid in ids[:65]]
        answer = "".join("CONCILE_WORK " + json.dumps(r) + "\n" for r in reports) + DONE.splitlines()[-1]
        h.providers["pi"].script("reply", text=answer)
        assert not dispatch(h, offer, "status", "work_review").get("isError")
        finish(h, "status")
        panel = snap(h)
        assert panel["work_blockers"]["review"] == 65
        assert set(panel["work_review"]["items"]) == set(ids[65:])
        assert set(panel["work_team"]["items"]) == set(ids)
    finally:
        h.close()


def test_old_approval_stays_bound_to_the_one_dependent_item(tmp_path, monkeypatch):
    h = Harness(tmp_path, monkeypatch)
    try:
        rid = h.room_id
        consent = put(h, "decision", "first", summary="Approve just this version?", reference="v1")
        job = put(h, "job", "waiting", depends_on=consent["item_id"])
        assert job["item_id"] not in work_context(h.log, rid, "codex")["revisions"]
        evidence = "  exactly v1\n" + "limited " * 1000 + "only\n"
        approval = h.log.transition_work_item(rid, consent["item_id"], revision=1, state="completed", detail=evidence)
        for origin in ("second", "third"):
            other = put(h, "decision", origin)
            h.log.transition_work_item(rid, other["item_id"], revision=1, state="completed", detail="Another version")
        ctx = work_context(h.log, rid, "codex")
        assert ctx["revisions"] == {job["item_id"]: job["revision"]}
        prerequisite = _records(ctx["text"])[job["item_id"]]["prerequisite"]
        assert prerequisite == {k: approval[k] for k in ("item_id", "kind", "state", "revision", "summary", "reference", "detail")}
        assert prerequisite["detail"] == evidence
    finally:
        h.close()
