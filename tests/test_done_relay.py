"""Explicitly addressed outcomes survive completion order, without receipt ping-pong."""
from itertools import product
from pathlib import Path

import pytest

from concile.autopilot import evaluate_autopilot_round
from concile.turns.coordinator import Progress, SeatCompletion
from concile.turns.waves import WaveKind
from test_concile_characterization import Harness
from test_unlimited_wave_retention import _coordinator, _wave


def _reply(source, target, status="done", **extra):
    return dict(handle=source, ok=True,
                text=f'Output from {source}.\n[CONCILE_STATUS status={status} to=@{target} reason="Output ready"]',
                **extra)


@pytest.mark.parametrize("mode", ["complete", "consensus"])
@pytest.mark.parametrize("first", ["a", "b", "batch"])
def test_two_outputs_reach_both_seats_in_either_order(mode, first):
    def decide(results, done, wakes=(), inflight=(), **override):
        return evaluate_autopilot_round(
            auto_mode=mode, round_num=2, max_rounds=0, results=results, enabled_handles=["a", "b"],
            done_seats=done, pending_wakes=wakes, in_flight_handles=inflight, dissent=None,
            workspace_changed=False, no_progress_streak=0, **override)

    if first == "batch":
        result = decide([_reply("a", "b"), _reply("b", "a")], set())
    else:
        second = "b" if first == "a" else "a"
        wait = decide([_reply(first, second)], set(), inflight=[second])
        assert wait["pending_wakes"] == [second]
        result = decide([_reply(second, first)], wait["done_seats"], wait["pending_wakes"])
    assert result["next_targets"] == ["a", "b"] and result["done_seats"] == set()


def _finish_first_wave(h, first):
    # Both prompts must be projected before either reply arrives.
    h.gates.wait_reached("pi")
    h.gates.wait_reached("codex")
    h.gates.release(first)
    h.gates.wait_passed("note:waiting_inflight")
    h.gates.release("codex" if first == "pi" else "pi")


@pytest.mark.parametrize("first", ["pi", "codex"])
def test_reciprocal_results_have_one_followup_each_even_with_persistent_acknowledgements(tmp_path, monkeypatch, first):
    second = "pi" if first == "codex" else "codex"
    h = Harness(tmp_path, monkeypatch, gates=["pi", "codex"], auto_mode="complete", auto_max_rounds=0)
    try:
        h.orch.autopilot.rolling_grace_s = 0
        for source, target in [(first, second), (second, first)]:
            provider = h.providers[source]
            provider.script("reply", text=_reply(source, target)["text"], gate=source)
            provider.default_text = f'Received.\n[CONCILE_STATUS status=done to=@{target}]'
        box = h.send_async("Review outputs")
        _finish_first_wave(h, first)
        result = h.finish(box)
        assert result["autopilot"]["stop_reason"] == "quorum_done"
        assert result["autopilot"]["rounds"] == 2
        for source, target in [(first, second), (second, first)]:
            calls = h.providers[source].calls
            assert len(calls) == 2
            assert f"Output from {target}." in calls[1]["prompt"]
            assert "acknowledgements" in calls[1]["prompt"]
    finally:
        h.close()


def test_prior_handoff_does_not_hide_a_job_start_from_the_outgoing_seat(tmp_path, monkeypatch):
    h = Harness(tmp_path, monkeypatch, auto_mode="complete", auto_max_rounds=0)
    try:
        h.orch.autopilot.rolling_grace_s = 0
        h.providers["codex"].script("reply", text=_reply("codex", "pi", "handoff")["text"])
        h.providers["pi"].script("reply", text='Started export.\n'
                                'CONCILE_WORK {"kind":"job","summary":"Export","reference":"run:17"}\n'
                                '[CONCILE_STATUS status=done to=@codex reason="Export started"]')
        h.providers["codex"].default_text = 'Agreed.\n[CONCILE_STATUS status=done to=@pi]'
        result = h.finish(h.send_async("@codex Review"))
        assert result["autopilot"]["stop_reason"] == "work_pending"
        assert len(h.providers["pi"].calls) == 1
        assert len(h.providers["codex"].calls) == 2
        assert "Started export." in h.providers["codex"].calls[1]["prompt"]
        assert len(h.log.list_runs(h.room_id)) == 3
    finally:
        h.close()


def _drive(handles, monkeypatch, *, cap=0, ws_changed=True):
    root = _wave(WaveKind.STREAMING, 1, handles)
    co = _coordinator(root)
    co.max_rounds = cap
    monkeypatch.setattr(co, "_measure", lambda *_: Progress(ws_changed=ws_changed))
    launches = []

    def launch(co, spec):
        launches.append(spec)
        return _wave(WaveKind.STREAMING, spec.round_num, spec.targets)

    co.host.launch_autopilot_wave = launch

    def finish(n, *results, inflight=None):
        remaining = inflight or {}
        batch = [SeatCompletion(r["handle"], r, f"run_{n}", n) for r in results]
        monkeypatch.setattr(co, "_active", remaining)
        co._evaluate(batch, remaining)

    return co, finish, launches


def test_new_job_evidence_can_return_once_even_with_continual_activity(monkeypatch):
    co, finish, launches = _drive(("a", "b"), monkeypatch)
    finish(1, _reply("a", "b"), {"ok": True, "handle": "b", "text": "[CONCILE_STATUS status=done]"})
    finish(2, _reply("b", "a", work_changed=True))
    finish(3, _reply("a", "b", work_changed=True))
    assert [launch.targets for launch in launches] == [("b",), ("a",)]
    assert co.summary.stop_reason == "quorum_done"


def test_a_third_addressee_is_distinct_from_an_echo(monkeypatch):
    co, finish, launches = _drive(("a", "b", "c"), monkeypatch)
    co.state.done_seats.update(("b", "c"))
    finish(1, _reply("a", "b"))
    finish(2, _reply("b", "c"))
    finish(3, _reply("c", "a"))
    assert [launch.targets for launch in launches] == [("b",), ("c",)]
    assert co.summary.stop_reason == "quorum_done"


@pytest.mark.parametrize("kind", ["handoff", "request"])
def test_new_work_can_request_another_turn(monkeypatch, kind):
    co, finish, launches = _drive(("a", "b"), monkeypatch)
    co.state.done_seats.add("b")
    finish(1, _reply("a", "b"))
    if kind == "handoff":
        finish(2, _reply("b", "a", "handoff"))
    else:
        finish(2, _reply("b", "a", work_items=[{"kind": "request", "target": "a", "item_id": "1"}]))
    assert [launch.targets for launch in launches] == [("b",), ("a",)]


@pytest.mark.parametrize("cause", ["stop", "human", "cap", "stagnation", "parked"])
def test_done_relay_obeys_existing_controls(monkeypatch, cause):
    co, finish, launches = _drive(("a", "b"), monkeypatch, cap=1 if cause == "cap" else 0, ws_changed=False)
    co.state.done_seats.add("b")
    if cause == "stop":
        co.session.cancel_ev.set()
    elif cause == "parked":
        co.state.parked["b"] = None
    elif cause == "stagnation":
        co.state.no_progress_streak = 1
    finish(1, _reply("a", "b", "need_human" if cause == "human" else "done"))
    assert not launches
    assert co.summary.stop_reason == {
        "stop": "user_stop", "human": "need_human", "cap": "max_rounds", "stagnation": "stagnation",
        "parked": "usage_limit",
    }[cause]


def test_lean_done_relay_policy():
    from concile.turns.done_relay import DoneRelay

    rows = (Path(__file__).parent / "fixtures" / "done_relay.txt").read_text().strip()
    assert len(rows) == 16
    for (self_target, seen, changed, returned), expected in zip(product([False, True], repeat=4), rows):
        target = "a" if self_target else "b"
        path = DoneRelay(frozenset({target}) if seen else frozenset(), returned)
        follow = path.follow("a", target, changed)
        assert ("-" if follow is None else str(int(follow.returned))) == expected


@pytest.mark.parametrize("changed", [False, True])
@pytest.mark.parametrize("first", ["pi", "codex"])
def test_only_accepted_job_evidence_grants_the_return_hop(tmp_path, monkeypatch, changed, first):
    import json

    h = Harness(tmp_path, monkeypatch, gates=["pi", "codex"], auto_mode="complete", auto_max_rounds=0)
    try:
        h.orch.autopilot.rolling_grace_s = 0
        item = h.log.put_work_item(h.room_id, kind="job", target="pi", source="user", state="running",
                                   origin="ui:export", summary="Export", reference="run:7")
        report = json.dumps(dict(item_id=item["item_id"], revision=1 if changed else 99, state="review",
                                 detail="Validated sample"))
        h.providers["codex"].default_text = _reply("codex", "pi")["text"]
        h.providers["codex"].script("reply", text=h.providers["codex"].default_text, gate="codex")
        h.providers["pi"].script("reply", text="[CONCILE_STATUS status=done]", gate="pi")
        h.providers["pi"].script("reply", text=f'CONCILE_WORK {report}\n[CONCILE_STATUS status=done to=@codex]')
        box = h.send_async("Check the export")
        _finish_first_wave(h, first)
        result = h.finish(box)
        assert result["autopilot"]["stop_reason"] == "work_pending"
        assert len(h.providers["pi"].calls) == 2 and len(h.providers["codex"].calls) == 1 + int(changed)
        assert h.log.get_work_item(h.room_id, item["item_id"])["state"] == ("review" if changed else "running")
    finally:
        h.close()


@pytest.mark.parametrize("reverse", [False, True])
def test_exact_receipt_settles_the_old_cause_only(monkeypatch, reverse):
    co, finish, launches = _drive(("a", "b", "c"), monkeypatch)
    finish(1, _reply("a", "b", event={"seq": 42}), inflight={"b": "run_1", "c": "run_1"})
    prior = {"handle": "b", "ok": True, "text": "[CONCILE_STATUS status=done]",
             "event": {"metadata": {"delivered_seqs": [42]}}}
    current = _reply("c", "b", event={"seq": 45})
    finish(1, *([prior, current] if reverse else [current, prior]))
    finish(2, _reply("b", "c"))
    assert [launch.targets for launch in launches] == [("b",)]
    assert co.summary.stop_reason == "quorum_done"
    assert not co.state.active_relays and not co.state.pending_relays


@pytest.mark.parametrize("reverse", [False, True])
def test_coalesced_outcomes_do_not_reset_a_return_allowance(monkeypatch, reverse):
    co, finish, launches = _drive(("a", "b", "c"), monkeypatch)
    co.state.done_seats.add("b")
    pair = [_reply("a", "b"), _reply("c", "b")]
    finish(1, *(reversed(pair) if reverse else pair))
    finish(2, _reply("b", "a,@c", work_changed=True))
    finish(3, _reply("a", "b", work_changed=True), _reply("c", "b", work_changed=True))
    assert [launch.targets for launch in launches] == [("b",), ("a", "c")]
    assert co.summary.stop_reason == "quorum_done"


def test_repeated_evidence_signature_still_hits_stagnation():
    def decide(changed, prev=""):
        return evaluate_autopilot_round(
            auto_mode="complete", round_num=3, max_rounds=0, results=[_reply("a", "b")],
            enabled_handles=["a", "b"], done_seats={"b"}, dissent=None, workspace_changed=False,
            work_changed=changed, no_progress_streak=1 if prev else 0, prev_progress_sig=prev)

    ordinary = decide(False)
    fresh = decide(True, ordinary["progress_sig"])
    assert fresh["reason_code"] == "peer_handoff"
    assert decide(True, fresh["progress_sig"])["reason_code"] == "stagnation"
