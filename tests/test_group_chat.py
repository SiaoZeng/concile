"""Exercise the production turn service through the normal effect, lease and projection paths."""
import pytest

from test_concile_characterization import Harness


@pytest.fixture
def group(tmp_path, monkeypatch):
    h = Harness(tmp_path, monkeypatch, auto_mode="group", auto_max_rounds=0)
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
        assert room["auto_max_rounds"] == (0 if mode in ("group", "complete") else 12)
        updated = log.ensure_room(room_id=room["room_id"], title="Renamed")
        forked = log.fork_room(room["room_id"])
        for saved in (updated, forked):
            assert (saved["auto_mode"], saved["auto_max_rounds"]) == (mode, room["auto_max_rounds"])
    capped = log.create_room(auto_max_rounds=12)
    assert log.ensure_room(room_id=capped["room_id"], title="Renamed")["auto_max_rounds"] == 12
    assert log.fork_room(capped["room_id"])["auto_max_rounds"] == 12
    assert log.create_room(auto_mode="typo")["auto_mode"] == "off"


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
    for text, kw in [("Hi", {"expected_auto_mode": "off"}), ("@cod Hi", {}), ("@pi @missing Hi", {})]:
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


@pytest.mark.parametrize("cap", [1, 2, 12])
def test_cycle_bound_and_recovery_by_normal_message(group, cap):
    h = group
    h.log.ensure_room(room_id=h.room_id, auto_max_rounds=cap)
    h.providers["codex"].default_text = "@pi Danke"
    h.providers["pi"].default_text = "@codex Gern"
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
    h = Harness(tmp_path, monkeypatch, auto_mode="group", gates=["codex:before_return"])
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
    h = Harness(tmp_path, monkeypatch, auto_mode="group", gates=["codex:before_return"])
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
