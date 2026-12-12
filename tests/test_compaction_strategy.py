"""Compaction policy belongs to the bound instance, with manual compact available in all modes."""

import dataclasses
from unittest.mock import Mock

import pytest

from concile.codex_adapter import CodexAppServerClient
from concile.event_log import EventLog
from concile.orchestrator import ConcileOrchestrator
from concile.providers.base import SeatRef, TurnCallbacks, TurnInput, run_turn
from concile.providers.drivers import DRIVER_SPECS
from concile.providers.instances import default_instance_spec, is_builtin_default, validate_instance
from concile.providers.registry import Instance, build_instance
from concile.services.runtime import InstanceBusyError


def test_strategy_is_scoped_to_supported_drivers_and_leaves_old_rows_unchanged():
    field = next(f for f in DRIVER_SPECS["codex"].describe()["fields"] if f["name"] == "compaction_strategy")
    assert field["enum"] == ["hybrid", "provider_managed", "concile_managed"]
    assert field["default"] == "hybrid"
    assert default_instance_spec("codex").config == {}
    assert build_instance(default_instance_spec("codex")).compaction_strategy == "hybrid"
    assert build_instance(default_instance_spec("antigravity")).compaction_strategy == "concile_managed"
    for provider, value in [("antigravity", "hybrid"), ("claude", "hybrid"), ("codex", "bogus"), ("codex", False)]:
        with pytest.raises(ValueError, match="compaction_strategy"):
            validate_instance(instance_id=provider, driver=provider, config={"compaction_strategy": value})


def test_instance_setting_rebinds_without_unlocking_other_config(tmp_path):
    log = EventLog(tmp_path / "data" / "concile.db")
    adapter = Mock()
    adapter.list_models.return_value = []
    orch = ConcileOrchestrator(event_log=log, codex=adapter)
    try:
        policy = {"compaction_strategy": "provider_managed"}
        orch.save_provider_instance(instance_id="codex", driver="codex", config=policy)
        orch.set_provider_instance_enabled("codex", False)
        orch.set_provider_instance_enabled("codex", True)
        inst = orch.instances.instance("codex")
        assert inst.adapter is adapter
        assert inst.compaction_strategy == "provider_managed"
        with orch.runs.lock:
            orch.runs.active_seats["r:seat"] = {"provider": "codex", "instance": "codex", "run_id": "run1"}
        try:
            with pytest.raises(InstanceBusyError):
                orch.save_provider_instance(instance_id="codex", driver="codex",
                                            config={"compaction_strategy": "concile_managed"})
            assert orch.instances.instance("codex") is inst
        finally:
            with orch.runs.lock:
                orch.runs.active_seats.pop("r:seat")
        with pytest.raises(ValueError):
            orch.save_provider_instance(instance_id="codex", driver="codex",
                                        config={**policy, "retry": ["max_attempts=2"]})
        with pytest.raises(ValueError):
            orch.save_provider_instance(instance_id="codex", driver="codex", config=policy,
                                        env=[{"name": "EXTRA", "value": "foo"}])
        assert orch.instances.instance("codex").compaction_strategy == "provider_managed"
        orch.save_provider_instance(instance_id="codex", driver="codex", config={"compaction_strategy": "hybrid"})
        assert orch.instances.instance("codex").spec.config == {}
        assert orch.instances.instance("codex").adapter is adapter
        adapter.close.assert_not_called()
    finally:
        orch.close()
        log.close()


@pytest.mark.parametrize("strategy", ["hybrid", "provider_managed", "concile_managed"])
def test_session_distinguishes_manual_and_automatic_compaction(strategy):
    spec = validate_instance(instance_id="codex", driver="codex", config={"compaction_strategy": strategy})
    assert is_builtin_default(spec)
    adapter = Mock()
    adapter.run_turn.return_value = {"response": "ok"}
    inst = build_instance(spec, adapter=adapter)
    assert isinstance(inst, Instance)
    session = inst.open_session(SeatRef("r", "seat"))
    turn = TurnInput("r", "seat", "run", "r:seat", "hello", ".", "read-only", native_session_id="thread")
    slash = {"name": "compact", "arg": ""}
    run_turn(session, turn, TurnCallbacks())
    run_turn(session, dataclasses.replace(turn, prompt="/compact", extras={"slash_command": slash}), TurnCallbacks())
    session.compact(turn, TurnCallbacks(), before_send=lambda _method: None, slash_payload=slash)
    extras = inst.driver.turn_extras(inst.capabilities, {"observe_continuation": True})
    run_turn(session, dataclasses.replace(turn, extras=extras), TurnCallbacks())
    normal, manual, auto, followup = adapter.run_turn.call_args_list
    assert "observe_continuation" not in normal.kwargs and followup.kwargs["observe_continuation"] is True
    assert all(c.kwargs["compaction_strategy"] == strategy for c in (normal, manual, auto))
    assert not normal.kwargs.get("automatic_compact") and not manual.kwargs.get("automatic_compact")
    assert auto.kwargs["automatic_compact"] is True and auto.kwargs["slash_command"] == slash


@pytest.mark.parametrize(("strategy", "state", "expected"), [
    ("hybrid", "idle", True),
    ("hybrid", "active_goal", False),
    ("hybrid", "unknown_goal", False),
    ("hybrid", "busy", False),
    ("hybrid", "unknown_thread", False),
    ("provider_managed", "idle", False),
    ("provider_managed", "active_goal", False),
    ("provider_managed", "unknown_goal", False),
    ("provider_managed", "busy", False),
    ("provider_managed", "unknown_thread", False),
    ("concile_managed", "idle", True),
    ("concile_managed", "active_goal", True),
    ("concile_managed", "busy", False),
    ("concile_managed", "unknown_goal", True),
    ("concile_managed", "unknown_thread", False),
])
def test_preflight_compares_policies_without_starting_another_turn(strategy, state, expected, monkeypatch):
    client = CodexAppServerClient(codex_bin="/bin/false")
    monkeypatch.setattr(client, "connect", lambda: "fake")
    calls = []

    def request(method, params, timeout):
        calls.append(method)
        if method in ("thread/resume", "thread/read"):
            if state == "unknown_thread":
                return {"thread": {"id": "th"}}
            busy = state == "busy"
            return {"thread": {"id": "th", "status": {"type": "active" if busy else "idle"},
                               "turns": [{"id": "g", "status": "inProgress", "items": []}] if busy else []}}
        if method == "thread/goal/get":
            if state == "unknown_goal":
                raise TimeoutError("No goal reply")
            return {"goal": {"threadId": "th", "status": "active"} if state == "active_goal" else None}
        assert method == "thread/compact/start"
        item = {"type": "contextCompaction"}
        client._handle_notification("turn/started", {"threadId": "th", "turn": {"id": "c"}})
        client._handle_notification("item/completed", {"threadId": "th", "turnId": "c", "item": item})
        client._handle_notification("turn/completed", {"threadId": "th", "turn": {"id": "c", "items": [item],
                                                                                  "status": "completed"}})
        return {}

    monkeypatch.setattr(client, "_request", request)
    result = client.run_turn("/compact", sandbox="danger-full-access", thread_id="th", automatic_compact=True,
                             compaction_strategy=strategy, slash_command={"name": "compact"})
    assert calls.count("thread/compact/start") == int(expected)
    if expected:
        assert result["turn_id"] == "c"
    else:
        assert result["compact_skipped"] and not result["prompt_delivered"]
