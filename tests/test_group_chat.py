"""Exercise the production turn service through the normal effect, lease and projection paths."""
import pytest

from test_concile_characterization import Harness


@pytest.fixture
def group(tmp_path, monkeypatch, request):
    h = Harness(tmp_path, monkeypatch, auto_mode="group", auto_max_rounds=0, serial_writers=getattr(request, "param", False))
    try:
        yield h
    finally:
        h.close()


def test_new_default_and_existing_mode(group):
    log = group.log
    for room in (log.create_room(), log.ensure_room(room_id="room_fresh")):
        assert (room["auto_mode"], room["auto_max_rounds"]) == ("complete", 0)
    assert log.create_room(auto_max_rounds=False)["auto_max_rounds"] == 12
    for mode in ("off", "complete", "consensus", "group"):
        room = log.create_room(auto_mode=mode)
        assert room["auto_max_rounds"] == 0  # switching modes later must not bring back a cap nobody chose
        updated = log.ensure_room(room_id=room["room_id"], title="Renamed")
        forked = log.fork_room(room["room_id"])
        for saved in (updated, forked):
            assert (saved["auto_mode"], saved["auto_max_rounds"]) == (mode, room["auto_max_rounds"])
    capped = log.create_room(auto_max_rounds=12)
    assert log.ensure_room(room_id=capped["room_id"], title="Renamed")["auto_max_rounds"] == 12
    assert log.fork_room(capped["room_id"])["auto_max_rounds"] == 12
    assert log.create_room(auto_mode="typo")["auto_mode"] == "off"


def test_parallel_group_starts_both_before_either_finishes(group, monkeypatch):
    from concile.dispatch_models import SendRequest
    from concile.turns.seat_turn import SeatTurn

    h = group
    release = SeatTurn.release

    def observed_release(turn):
        release(turn)
        h.gates.mark("released:" + turn.st.handle)

    monkeypatch.setattr(SeatTurn, "release", observed_release)
    for handle in ("codex", "pi"):
        h.gates.add_gate(handle + ":before_return")
        h.providers[handle].script(text="Done")
    box = h.send_async("Independent work")
    for handle in ("codex", "pi"):
        h.gates.wait_reached(handle + ":before_return")
    other = h.log.create_room(workspace_path=h.workspace, auto_mode="group",
                              seat_configs=h.log.get_room(h.room_id)["seat_configs"])
    request = SendRequest(room_id=other["room_id"], prompt="@pi Other room", wait_seconds=5)
    h.gates.release("pi:before_return")
    h.gates.wait_passed("released:pi")
    # The first writer to leave must not release the other writer's protection.
    assert h.orch.send_message(request)["autopilot"]["stop_reason"] == "seat_error"
    assert len(h.providers["pi"].calls) == 1
    h.gates.release("codex:before_return")
    out = h.finish(box)
    assert h.orch.send_message(request)["autopilot"]["stop_reason"] == "idle"
    assert len(h.providers["pi"].calls) == 2
    assert out["autopilot"]["stop_reason"] == "idle"
    assert out["autopilot"]["rounds"] == 1


@pytest.mark.parametrize("first,second", [("codex", "pi"), ("pi", "codex")])
def test_parallel_group_delivers_request_once_after_opening_round(group, first, second):
    h = group
    gate = f"project:{second}#1"
    h.gates.add_gate(gate)
    h.providers[first].script(text=f"@{second} Verify E-9087")
    h.providers[second].script(text="Independent result")
    h.providers[second].script(text="Verified")
    box = h.send_async("Compare")
    h.gates.wait_reached(gate)
    h.gates.wait_passed("event:" + first)
    h.gates.release(gate)
    out = h.finish(box)
    assert out["autopilot"]["stop_reason"] == "idle"
    assert out["autopilot"]["rounds"] == 2
    opening, followup = h.providers[second].calls
    assert "E-9087" not in opening["prompt"]
    assert followup["prompt"].count("E-9087") == 1
    assert len(h.providers[first].calls) == 1


@pytest.mark.parametrize("group", [True], indirect=True)
def test_group_broadcast_sees_predecessor_once_and_ignores_inline_mentions(group):
    h = group
    h.providers["codex"].script("reply", text="@pi Check the exact code FR-17/A")
    h.providers["pi"].script("reply", text="@user Confirmed")
    out = h.finish(h.send_async("Question about @pi"))
    assert out["targets"] == ["codex", "pi"]
    assert out["autopilot"]["stop_reason"] == "idle"
    prompt, = h.providers["pi"].calls
    assert prompt["prompt"].count("FR-17/A") == 1
    assert "CONCILE_STATUS" not in prompt["prompt"] and "CONCILE_WORK" not in prompt["prompt"]
    assert h.gates.history.index("passed:codex:returning") < h.gates.history.index("passed:pi:entered")


@pytest.mark.parametrize("last", ["codex", "pi"])
def test_parallel_reciprocal_requests_use_selection_order_at_cap(group, last):
    h = group
    h.log.ensure_room(room_id=h.room_id, auto_max_rounds=2)
    h.gates.add_gate(last + ":before_return")
    h.providers["codex"].script(text="@pi Review A")
    h.providers["pi"].script(text="@codex Review B")
    h.providers["pi"].script(text="Reviewed A")
    box = h.send_async("@codex @pi Check both")
    h.gates.wait_passed("event:" + ("pi" if last == "codex" else "codex"))
    h.gates.release(last + ":before_return")
    assert h.finish(box)["autopilot"]["stop_reason"] == "max_rounds"
    assert len(h.providers["codex"].calls) == 1
    assert len(h.providers["pi"].calls) == 2
    assert h.providers["pi"].calls[1]["prompt"].count("Review A") == 1


def test_partial_parallel_submission_failure_drains_before_next_message(group, monkeypatch):
    from concile.turns.seat_turn import SeatTurn

    h = group
    submit = SeatTurn.submit
    h.gates.add_gate("codex:before_return")

    def fail_second(turn, done):
        if turn.cfg["handle"] == "pi":
            h.gates.mark("submission_failed")
            raise RuntimeError("seat pool rejected submission")
        submit(turn, done)

    monkeypatch.setattr(SeatTurn, "submit", fail_second)
    first = h.send_async("Both")
    h.gates.wait_reached("codex:before_return")
    h.gates.wait_passed("submission_failed")
    assert not h.gates.passed("run_finished")
    h.gates.release("codex:before_return")
    assert h.finish(first)["autopilot"]["stop_reason"] == "seat_error"
    assert not h.providers["pi"].calls
    assert h.finish(h.send_async("@codex Next"))["autopilot"]["stop_reason"] == "idle"


def test_group_can_return_to_origin_without_work_protocol_or_human_roundtrip(group):
    h = group
    h.providers["codex"].script("reply", text="@pi Please check 960/24")
    h.providers["pi"].script("reply", text="@codex Confirm 40")
    h.providers["codex"].script("reply", text="40 is right. Thanks, @pi.")
    out = h.finish(h.send_async("@codex Start"))
    assert out["autopilot"]["rounds"] == 3
    assert "@codex Confirm 40" in h.providers["codex"].calls[1]["prompt"]
    assert h.orch.get_snapshot(h.room_id)["work_total"] == 0
    assert [e["author_seat"] for e in h.log.list_events(h.room_id)] == ["user", "codex", "pi", "codex"]


@pytest.mark.parametrize("reply", ["Thanks, @pi", "    @pi example", "> @pi Quote", "@user Result",
                                   "[CONCILE_STATUS status=handoff to=@pi]", "First.\n\n@pi Later"])
def test_no_implicit_handoff_or_draft(group, reply):
    h = group
    h.providers["codex"].script(text=reply)
    out = h.finish(h.send_async("@codex Check"))
    assert out["autopilot"]["stop_reason"] == "idle"
    assert not h.providers["pi"].calls
    assert h.orch.get_snapshot(h.room_id)["work_total"] == 0


@pytest.mark.parametrize("reply", ["@unknown Verify", "@codex Verify", "@all Verify", "@pi @codex Check"])
def test_invalid_address_does_not_expand_and_has_visible_reason(group, reply):
    h = group
    h.providers["codex"].script(text=reply)
    out = h.finish(h.send_async("@codex Start"))
    assert out["autopilot"]["stop_reason"] == "invalid_target"
    assert not h.providers["pi"].calls
    note = h.log.list_events(h.room_id)[-1]
    assert note["metadata"]["resumable"] is False and note["kind"] == "system_note"


def test_reject_stale_mode_and_unknown_user_target_before_opening(group):
    h = group
    for text, kw in [("Hi", {"expected_auto_mode": "off"}), ("Hi", {"expected_serial_writers": True}),
                      ("@cod Hi", {}), ("@pi @missing Hi", {})]:
        with pytest.raises(ValueError):
            h.finish(h.send_async(text, **kw))
    assert not h.log.list_events(h.room_id)
    assert not any(p.calls for p in h.providers.values())


@pytest.mark.parametrize("mode", ["group", "complete"])
def test_stale_next_run_limit_never_invokes_a_seat(group, mode):
    h = group
    h.log.ensure_room(room_id=h.room_id, auto_mode=mode, auto_max_rounds=0)
    with pytest.raises(ValueError, match="round limit"):
        h.finish(h.send_async("Hi", expected_auto_mode=mode, expected_auto_max_rounds=3))
    assert not h.log.list_events(h.room_id)
    assert not any(p.calls for p in h.providers.values())


def test_unrelated_work_stays_read_only_and_cannot_pause_group(group):
    h = group
    job = h.log.put_work_item(h.room_id, kind="job", target="codex", source="pi",
                              summary="Archived export FR-21", origin="job1", reference="ref1", state="waiting")
    h.providers["codex"].script(text='CONCILE_WORK {"kind":"decision","summary":"Agree?"}\n'
                                    '[CONCILE_STATUS status=done to=@pi]')
    out = h.finish(h.send_async("@codex Unrelated"))
    prompt = h.providers["codex"].calls[0]["prompt"]
    assert "Archived export FR-21" not in prompt and "CONCILE_WORK" not in prompt and "CONCILE_STATUS" not in prompt
    assert out["autopilot"]["stop_reason"] == "idle"
    assert h.log.get_work_item(h.room_id, job["item_id"])["revision"] == job["revision"]
    assert h.orch.get_snapshot(h.room_id)["work_total"] == 1


def test_unlimited_group_follows_explicit_requests_past_twelve_then_stops(group):
    for _ in range(6):
        group.providers["codex"].script(text="@pi Check")
        group.providers["pi"].script(text="@codex Next")
    group.providers["codex"].script(text="Finished")
    out = group.finish(group.send_async("@codex Start"))["autopilot"]
    assert (out["max_rounds"], out["rounds"], out["stop_reason"]) == (0, 13, "idle")
    assert sum(len(p.calls) for p in group.providers.values()) == 13


def test_addressed_thanks_end_a_group_exchange_but_the_user_still_controls_routing(group):
    group.providers["codex"].script(text="@pi Danke")
    out = group.finish(group.send_async("@codex Danke"))
    assert out["autopilot"]["stop_reason"] == "idle"
    assert len(group.providers["codex"].calls) == 1
    assert not group.providers["pi"].calls


@pytest.mark.parametrize("cap", [1, 2, 12])
def test_cycle_bound_and_recovery_by_normal_message(group, cap):
    h = group
    h.log.ensure_room(room_id=h.room_id, auto_max_rounds=cap)
    h.providers["codex"].default_text = "@pi Please verify"
    h.providers["pi"].default_text = "@codex Check again"
    out = h.finish(h.send_async("@codex Start"))
    assert out["autopilot"]["stop_reason"] == "max_rounds"
    assert sum(len(p.calls) for p in h.providers.values()) == cap
    h.providers["pi"].script(text="OK")
    assert h.finish(h.send_async("@pi New question"))["autopilot"]["stop_reason"] == "idle"


def test_no_automatic_privilege_increase(tmp_path, monkeypatch):
    from test_concile_characterization import _seat
    h = Harness(tmp_path, monkeypatch, auto_mode="group",
                seats=[_seat("pi", "pi", "", "read-only"), _seat("codex", "codex", "", "full-access")])
    try:
        h.providers["pi"].script(text="@codex Change this")
        out = h.finish(h.send_async("@pi Inspect"))
        assert out["autopilot"]["stop_reason"] == "group_blocked"
        assert not h.providers["codex"].calls
        assert h.finish(h.send_async("@codex Explicit"))["autopilot"]["stop_reason"] == "idle"
    finally:
        h.close()


@pytest.mark.parametrize("group", [True], indirect=True)
def test_stop_during_long_turn_keeps_checkpoint_and_does_not_start_queued_peer(group):
    h = group
    h.providers["codex"].script("stream_until_cancel")
    box = h.send_async("Long work")
    h.gates.wait_passed("codex:streaming")
    h.orch.stop_room_run(h.room_id)
    out = h.finish(box)
    assert out["autopilot"]["stop_reason"] == "user_stop"
    assert not h.providers["pi"].calls
    assert any("Partial answer" in e["content"] for e in h.log.list_events(h.room_id))
    h.finish(h.send_async("@pi Check the partial output"))
    assert "Partial answer" in h.providers["pi"].calls[0]["prompt"]


def test_legacy_coordinator_never_instantiated_in_group(group, monkeypatch):
    import concile.services.autopilot as service
    monkeypatch.setattr(service, "AutopilotCoordinator", lambda *a, **kw: pytest.fail("legacy coordinator"))
    group.providers["codex"].script(text="@pi Check")
    assert group.finish(group.send_async("@codex Start"))["autopilot"]["rounds"] == 2


def test_long_direct_reply_survives_warm_backlog_and_is_acknowledged(group):
    h = group
    h.finish(h.send_async("@pi Warm up"))
    for n in range(16):
        h.log.append_event(h.room_id, kind="proposal", author_seat="codex", content=f"Older {n}")
    body = "@pi " + "b" * 50000 + "FR-17/A" + "c" * 52000
    h.providers["codex"].script(text=body)
    h.finish(h.send_async("@codex Forward it"))
    assert body in h.providers["pi"].calls[-1]["prompt"]
    assert "Forward it" in h.providers["pi"].calls[-1]["prompt"]
    source, reply = h.log.list_events(h.room_id)[-2:]
    assert source["seq"] in reply["metadata"]["delivered_seqs"]


def test_mode_change_while_running_prevents_followup(tmp_path, monkeypatch):
    h = Harness(tmp_path, monkeypatch, auto_mode="group", serial_writers=True, gates=["codex:before_return"])
    try:
        h.providers["codex"].script(text="@pi Review")
        box = h.send_async("@codex Check")
        h.gates.wait_reached("codex:before_return")
        h.log.ensure_room(room_id=h.room_id, auto_mode="off")
        h.gates.release("codex:before_return")
        out = h.finish(box)
        assert not h.providers["pi"].calls
        assert out["autopilot"]["stop_reason"] == "group_blocked"
    finally:
        h.close()


def test_group_crash_recovers_without_replaying_a_provider(tmp_path, monkeypatch):
    from contextlib import closing
    from concile.event_log import EventLog
    from concile.orchestrator import ConcileOrchestrator
    from test_concile_characterization import _crashed_owner, _seat, ReplayGates, scripted_providers

    monkeypatch.setenv("CONCILE_DATA_DIR", str(tmp_path / "data"))
    db = tmp_path / "concile.db"
    workspace = tmp_path / "ws"
    workspace.mkdir()
    crashed = _crashed_owner(tmp_path, str(workspace), db, [_seat("codex", "codex", "test"),
                                                          _seat("pi", "pi", "test")], mode="group")
    providers = scripted_providers(ReplayGates([]))
    with closing(EventLog(db)) as log, closing(ConcileOrchestrator(log, **providers)) as orch:
        orch.recover_before_dispatch()
        assert log.get_room(crashed["room_id"])["auto_mode"] == "group"
        assert log.get_run(crashed["run_id"])["seat_states"]["codex"]["status"] == "interrupted"
        with log._read() as conn:
            rows = conn.execute("SELECT kind, status FROM effects WHERE room_id=?", (crashed["room_id"],))
            assert dict(rows) == {"room.autopilot": "cancelled", "seat.turn.start": "cancelled"}
        assert not any(p.calls for p in providers.values())
        assert any(e["metadata"].get("partial_checkpoint") for e in log.list_events(crashed["room_id"]))


def test_queued_guidance_during_a_long_group_answer_delivered_once(tmp_path, monkeypatch):
    h = Harness(tmp_path, monkeypatch, auto_mode="group", serial_writers=True, gates=["codex:before_return"])
    try:
        h.providers["codex"].script(text="@pi Verify first version")
        box = h.send_async("Check both")
        h.gates.wait_reached("codex:before_return")
        h.finish(h.send_async("@pi Also check revised data"))
        assert not h.providers["pi"].calls
        h.gates.release("codex:before_return")
        assert h.finish(box)["autopilot"]["stop_reason"] == "idle"
        call, = h.providers["pi"].calls
        assert call["prompt"].count("revised data") == call["prompt"].count("first version") == 1
    finally:
        h.close()


@pytest.mark.parametrize("flags", [{"incomplete": True}, {"prompt_delivered": False}])
def test_unconfirmed_output_never_drives_another_agent(group, monkeypatch, flags):
    provider = group.providers["codex"]
    original = provider.run_turn
    provider.script(text="@pi Execute")
    monkeypatch.setattr(provider, "run_turn", lambda *a, **kw: {**original(*a, **kw), **flags})
    out = group.finish(group.send_async("@codex Check"))
    assert out["autopilot"]["stop_reason"] == "seat_error"
    assert not group.providers["pi"].calls


@pytest.fixture
def busy_group(group, monkeypatch):
    """Hold the second speaker across another send. Observe admission without timing sleeps."""
    from concile.turns.group_chat import GroupChat

    start = GroupChat.start

    def observed_start(chat):
        start(chat)
        group.gates.mark("registered:" + chat.root.ctx.prompt)

    monkeypatch.setattr(GroupChat, "start", observed_start)
    group.gates.add_gate("pi:before_return")
    group.providers["pi"].script(text="@codex Earlier handoff")
    first = group.send_async("@pi First")
    group.gates.wait_reached("pi:before_return")
    return group, first


@pytest.mark.parametrize("group", [True, False], indirect=True)
def test_broadcast_waits_for_current_group_writer(busy_group):
    h, first = busy_group
    h.providers["codex"].script(text="Peer evidence")
    h.providers["pi"].script(text="All done")
    second = h.send_async("Broadcast second")
    h.gates.wait_passed("registered:Broadcast second")
    with h.log._read() as conn:
        # No seat effect, lease or provider call for a waiting message.
        assert conn.execute("SELECT COUNT(*) FROM effects WHERE kind='seat.turn.start'").fetchone()[0] == 1
    h.gates.release("pi:before_return")
    assert h.finish(first)["autopilot"]["stop_reason"] == "superseded"
    assert h.finish(second)["autopilot"]["stop_reason"] == "idle"
    assert len(h.providers["codex"].calls) == 1
    assert len(h.providers["pi"].calls) == 2
    for name in ("codex", "pi"):
        assert h.providers[name].calls[-1]["prompt"].count("Broadcast second") == 1
    assert ("Peer evidence" in h.providers["pi"].calls[-1]["prompt"]) == h.log.get_room(h.room_id)["serial_writers"]
    with h.log._read() as conn:
        assert not conn.execute("SELECT 1 FROM effects WHERE status IN ('pending','running')").fetchall()


def test_group_fifo_keeps_later_questions_out_of_earlier_prompts(busy_group):
    h, first = busy_group
    for name in ("pi", "codex"):
        h.providers[name].script(text="Second result")
        h.providers[name].script(text="Third result")
    second = h.send_async("Second task")
    h.gates.wait_passed("registered:Second task")
    third = h.send_async("Third task")
    h.gates.wait_passed("registered:Third task")
    h.gates.release("pi:before_return")
    for box in (first, second, third):
        assert h.finish(box)["autopilot"]["stop_reason"] in ("superseded", "idle")
    for name in ("codex", "pi"):
        a, b = h.providers[name].calls[-2:]
        assert a["prompt"].count("Second task") == 1
        assert "Third task" not in a["prompt"]
        assert b["prompt"].count("Third task") == 1


@pytest.mark.parametrize("group", [True, False], indirect=True)
def test_withdraw_queued_group_does_not_stop_current_writer(busy_group):
    from concile.dispatch_models import SendRequest

    h, first = busy_group
    queued = h.orch.send_message(SendRequest(room_id=h.room_id, prompt="Withdraw me", wait_seconds=0))
    h.gates.wait_passed("registered:Withdraw me")
    assert h.finish(h.send_async("@codex Also withdraw this note"))["queued_guidance"]
    transcript = h.log.list_events(h.room_id)
    h.orch.stop_room_run(h.room_id, run_id=queued["run_id"])
    h.gates.wait_passed("run_finished")
    assert h.log.get_run(queued["run_id"])["status"] == "cancelled"
    assert not h.providers["codex"].calls
    assert not h.gates.passed("pi:returning")
    h.gates.release("pi:before_return")
    h.finish(first)
    assert h.finish(h.send_async("@codex Fresh"))["autopilot"]["stop_reason"] == "idle"
    assert "Withdraw me" not in h.providers["codex"].calls[-1]["prompt"]
    assert "Also withdraw this note" not in h.providers["codex"].calls[-1]["prompt"]
    assert h.log.list_events(h.room_id)[:len(transcript)] == transcript
    cold = h.log.build_projection(h.room_id, target_seat="pi", force_full_history=True)
    warm = h.log.build_projection(h.room_id, target_seat="pi")
    for prompt in (cold["text"], warm["text"]):
        assert "Withdraw me" not in prompt and "Also withdraw this note" not in prompt


@pytest.mark.parametrize("group", [True], indirect=True)
def test_overlapping_broadcast_finishes_the_previous_round_in_order(group):
    """The last speaker of the previous round must not read the next question or its guidance."""
    from concile.dispatch_models import SendRequest

    h = group
    h.gates.add_gate("codex:before_return")
    h.providers["codex"].script(text="@pi Previous evidence")
    h.providers["pi"].script(text="@codex Stale follow-up")
    h.providers["codex"].script(text="Next evidence")
    h.providers["pi"].script(text="Done")
    first = h.send_async("First broadcast")
    h.gates.wait_reached("codex:before_return")
    second = h.orch.send_message(SendRequest(room_id=h.room_id, prompt="Next broadcast", wait_seconds=0))
    note = h.finish(h.send_async("@pi Extra guidance"))
    assert note["queued_guidance"] and note["run_id"] == second["run_id"]
    h.gates.release("codex:before_return")
    assert h.finish(first)["autopilot"]["stop_reason"] == "superseded"
    h.gates.wait_passed("run_finished#2")
    assert h.log.get_run(second["run_id"])["status"] == "completed"
    before, after = h.providers["pi"].calls
    assert "Previous evidence" in before["prompt"]
    assert "Next broadcast" not in before["prompt"] and "Extra guidance" not in before["prompt"]
    assert after["prompt"].count("Next broadcast") == after["prompt"].count("Extra guidance") == 1
    assert len(h.providers["codex"].calls) == 2


def test_group_dispatch_rejection_releases_reservation(group, monkeypatch):
    from concile.dispatch_models import SendRequest

    def refuse(*args, **kwargs):
        raise RuntimeError("coord rejected")

    with monkeypatch.context() as patch:
        patch.setattr(group.orch.executors.coord, "submit", refuse)
        with pytest.raises(RuntimeError, match="coord rejected"):
            group.orch.send_message(SendRequest(room_id=group.room_id, prompt="Old", wait_seconds=0))
    assert group.finish(group.send_async("@codex Retry"))["autopilot"]["stop_reason"] == "idle"
    assert len(group.providers["codex"].calls) == 1


def test_group_queue_reordered_coordinator_jobs_follow_chat_order(group, monkeypatch):
    from concile.dispatch_models import SendRequest

    jobs = []
    h = group
    with monkeypatch.context() as patch:
        patch.setattr(h.orch.executors.coord, "submit", jobs.append)
        for prompt in ("@pi Start here", "@codex Follow here"):
            h.orch.send_message(SendRequest(room_id=h.room_id, prompt=prompt, wait_seconds=0))
    first, second = jobs
    second()
    assert not h.providers["codex"].calls
    first()
    h.gates.wait_passed("run_finished#2")
    assert h.gates.history.index("passed:pi:returning") < h.gates.history.index("passed:codex:entered")
    assert "Follow here" not in h.providers["pi"].calls[0]["prompt"]


def test_queue_in_one_group_leaves_other_rooms_free(busy_group, tmp_path):
    from concile.dispatch_models import SendRequest

    h, first = busy_group
    queued = h.send_async("Queue first room")
    h.gates.wait_passed("registered:Queue first room")
    other = tmp_path / "another"
    other.mkdir()
    room = h.log.create_room(workspace_path=str(other), auto_mode="group",
                             seat_configs=h.log.get_room(h.room_id)["seat_configs"])
    response = h.orch.send_message(SendRequest(room_id=room["room_id"], prompt="@codex Independent", wait_seconds=5))
    assert response["autopilot"]["stop_reason"] == "idle"
    assert "Independent" in h.providers["codex"].calls[0]["prompt"]
    h.gates.release("pi:before_return")
    h.finish(first)
    assert h.finish(queued)["autopilot"]["stop_reason"] == "idle"


def test_group_shutdown_withdraws_queue_before_next_speaker(group):
    from concile.dispatch_models import SendRequest

    h = group
    h.providers["pi"].script("stream_until_cancel")
    first = h.send_async("@pi Long")
    h.gates.wait_passed("pi:streaming")
    second = h.orch.send_message(SendRequest(room_id=h.room_id, prompt="Queued", wait_seconds=0))
    h.orch.close()
    h.finish(first)
    assert h.log.get_run(second["run_id"])["status"] in ("cancelled", "interrupted")
    assert len(h.providers["pi"].calls) == 1
    assert not h.providers["codex"].calls
    with h.log._read() as conn:
        assert not conn.execute("SELECT 1 FROM effects WHERE status IN ('pending','running')").fetchall()
