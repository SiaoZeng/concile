"""TDD regression suite for non-blocking rolling Autopilot and late-result re-injection."""

from __future__ import annotations

import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Dict, List

import pytest

from concile.dispatch_models import SendRequest
from concile.turns import coordinator as coordinator_mod
from concile.autopilot import build_autopilot_instruction, evaluate_autopilot_round
from concile.event_log import EventLog
from concile.orchestrator import ConcileOrchestrator
from concile.redaction import TurnCancelledError


def _three_seat_configs() -> List[Dict[str, Any]]:
    return [
        {
            "handle": "antigravity",
            "label": "Antigravity",
            "provider": "antigravity",
            "model": "gemini-4-neon",
            "effort": "medium",
            "access_mode": "turbo",
            "enabled": True,
        },
        {
            "handle": "codex",
            "label": "Codex",
            "provider": "codex",
            "model": "gpt-6.2-astra",
            "effort": "medium",
            "access_mode": "full-access",
            "enabled": True,
        },
        {
            "handle": "carbon",
            "label": "Carbon",
            "provider": "antigravity",
            "model": "gemini-4-carbon",
            "effort": "high",
            "access_mode": "turbo",
            "enabled": True,
        },
    ]


def _two_seat_configs() -> List[Dict[str, Any]]:
    return _three_seat_configs()[:2]


# ---------------------------------------------------------------------------
# 1. Pure Policy State-Machine Unit Tests (`concile/autopilot.py`)
# ---------------------------------------------------------------------------


def test_rolling_eval_continues_idle_seats_while_long_runner_in_flight_complete() -> None:
    dec = evaluate_autopilot_round(
        auto_mode="complete",
        round_num=1,
        max_rounds=10,
        results=[
            {
                "handle": "antigravity",
                "ok": True,
                "text": 'Part 1 done.\n[CONCILE_STATUS status=continue reason="build part 2 next"]',
            },
            {
                "handle": "codex",
                "ok": True,
                "text": 'Audit 1 done.\n[CONCILE_STATUS status=continue reason="run verification suite next"]',
            },
        ],
        enabled_handles=["antigravity", "codex", "carbon"],
        in_flight_handles=["carbon"],
        done_seats=set(),
        dissent={"detected": False, "notes": []},
        workspace_changed=True,
        no_progress_streak=0,
        phase="chat",
        locale="en",
    )
    assert dec["action"] == "continue_work"
    assert dec["next_mode"] == "chat"
    assert dec["next_targets"] == ["antigravity", "codex"]
    assert "carbon" not in dec["next_targets"]
    assert dec["reason_code"] == "rolling_work"
    assert "@carbon" in dec["reason_text"]
    assert "carbon" not in dec["done_seats"]


def test_rolling_eval_never_declares_quorum_while_in_flight_and_waits() -> None:
    dec = evaluate_autopilot_round(
        auto_mode="complete",
        round_num=2,
        max_rounds=10,
        results=[
            {
                "handle": "antigravity",
                "ok": True,
                "text": 'Verified.\n[CONCILE_STATUS status=done reason="part complete"]',
            },
            {
                "handle": "codex",
                "ok": True,
                "text": 'Verified.\n[CONCILE_STATUS status=done reason="tests pass"]',
            },
        ],
        enabled_handles=["antigravity", "codex", "carbon"],
        in_flight_handles=["carbon"],
        done_seats=set(),
        dissent={"detected": False, "notes": []},
        workspace_changed=True,
        no_progress_streak=0,
        phase="chat",
        locale="en",
    )
    assert dec["action"] == "wait_inflight"
    assert dec["next_targets"] == []
    assert dec["reason_code"] == "waiting_inflight"
    assert "@carbon" in dec["reason_text"]
    assert dec["done_seats"] == {"antigravity", "codex"}


def test_rolling_eval_late_result_sync_wakes_peers_after_rolling_then_quorum() -> None:
    # Step 1: Long-runner `@carbon` finishes with `done` after peers rolled ahead -> wake peers for integration!
    dec_sync = evaluate_autopilot_round(
        auto_mode="complete",
        round_num=2,
        max_rounds=10,
        results=[
            {
                "handle": "carbon",
                "ok": True,
                "text": 'GPU eval complete: +13 pts.\n[CONCILE_STATUS status=done reason="eval sealed"]',
            },
        ],
        enabled_handles=["antigravity", "codex", "carbon"],
        in_flight_handles=[],
        late_result_handles=["carbon"],
        pending_sync_peers=["antigravity", "codex"],
        done_seats={"antigravity", "codex"},
        dissent={"detected": False, "notes": []},
        workspace_changed=False,
        no_progress_streak=1,
        phase="chat",
        locale="en",
    )
    assert dec_sync["action"] == "continue_work"
    assert dec_sync["next_mode"] == "chat"
    assert dec_sync["next_targets"] == ["antigravity", "codex"]
    assert dec_sync["reason_code"] == "late_result_sync"
    assert "@carbon" in dec_sync["reason_text"]
    assert dec_sync["done_seats"] == {"carbon"}
    assert dec_sync["no_progress_streak"] == 0

    # Step 2: Peers integrate `@carbon`'s result and reply `done` -> clean `quorum_done`!
    dec_done = evaluate_autopilot_round(
        auto_mode="complete",
        round_num=3,
        max_rounds=10,
        results=[
            {"handle": "antigravity", "ok": True, "text": 'Integrated carbon.\n[CONCILE_STATUS status=done reason="ok"]'},
            {"handle": "codex", "ok": True, "text": 'Verified with carbon.\n[CONCILE_STATUS status=done reason="ok"]'},
        ],
        enabled_handles=["antigravity", "codex", "carbon"],
        in_flight_handles=[],
        late_result_handles=[],
        pending_sync_peers=[],
        done_seats={"carbon"},
        dissent={"detected": False, "notes": []},
        workspace_changed=False,
        no_progress_streak=0,
        phase="chat",
        locale="en",
    )
    assert dec_done["action"] == "stop_done"
    assert dec_done["reason_code"] == "quorum_done"


def test_rolling_eval_defers_handoff_to_in_flight_seat_and_wakes_on_completion() -> None:
    dec_defer = evaluate_autopilot_round(
        auto_mode="complete",
        round_num=1,
        max_rounds=10,
        results=[
            {
                "handle": "antigravity",
                "ok": True,
                "text": 'Please verify this on GPU.\n[CONCILE_STATUS status=handoff to=@carbon reason="run gpu verify"]',
            },
        ],
        enabled_handles=["antigravity", "carbon"],
        in_flight_handles=["carbon"],
        done_seats=set(),
        dissent={"detected": False, "notes": []},
        workspace_changed=True,
        no_progress_streak=0,
        phase="chat",
        locale="en",
    )
    assert dec_defer["action"] == "wait_inflight"
    assert dec_defer["next_targets"] == []
    assert "carbon" in (dec_defer.get("pending_wakes") or [])

    # Once `@carbon` finishes its old turn (even saying `done`), the deferred handoff wakes `@carbon`!
    dec_wake = evaluate_autopilot_round(
        auto_mode="complete",
        round_num=1,
        max_rounds=10,
        results=[
            {
                "handle": "carbon",
                "ok": True,
                "text": 'Old job finished.\n[CONCILE_STATUS status=done reason="old job done"]',
            },
        ],
        enabled_handles=["antigravity", "carbon"],
        in_flight_handles=[],
        pending_wakes=dec_defer.get("pending_wakes"),
        done_seats=dec_defer["done_seats"],
        dissent={"detected": False, "notes": []},
        workspace_changed=False,
        no_progress_streak=0,
        phase="chat",
        locale="en",
    )
    assert dec_wake["action"] == "continue_discuss"
    assert dec_wake["next_targets"] == ["carbon"]
    assert "carbon" not in (dec_wake.get("pending_wakes") or [])


def test_rolling_eval_consensus_rolls_with_two_idle_waits_with_one_idle_and_syncs_all() -> None:
    # 2-seat consensus with 1 idle + 1 in-flight -> MUST wait (no self-talk!)
    dec_two = evaluate_autopilot_round(
        auto_mode="consensus",
        round_num=1,
        max_rounds=8,
        results=[
            {"handle": "antigravity", "ok": True, "text": 'Proposal A.\n[CONCILE_STATUS status=done reason="ready"]'}
        ],
        enabled_handles=["antigravity", "carbon"],
        in_flight_handles=["carbon"],
        done_seats=set(),
        dissent={"detected": False, "notes": []},
        workspace_changed=False,
        no_progress_streak=0,
        phase="chat",
        locale="en",
    )
    assert dec_two["action"] == "wait_inflight"

    # 3-seat consensus with 2 idle + 1 in-flight -> the 2 idle peers cross-check in `discuss`!
    dec_three = evaluate_autopilot_round(
        auto_mode="consensus",
        round_num=1,
        max_rounds=8,
        results=[
            {"handle": "antigravity", "ok": True, "text": 'Opt A.\n[CONCILE_STATUS status=discuss to=@codex reason="compare"]'},
            {"handle": "codex", "ok": True, "text": 'Opt B.\n[CONCILE_STATUS status=discuss to=@antigravity reason="compare"]'},
        ],
        enabled_handles=["antigravity", "codex", "carbon"],
        in_flight_handles=["carbon"],
        done_seats=set(),
        dissent={"detected": False, "notes": []},
        workspace_changed=False,
        no_progress_streak=0,
        phase="chat",
        locale="en",
    )
    assert dec_three["action"] == "continue_discuss"
    assert dec_three["next_mode"] == "discuss"
    assert dec_three["next_targets"] == ["antigravity", "codex"]

    # After the 2 idle peers reach agreement while `@carbon` is STILL running -> wait (do NOT loop them!)
    dec_wait = evaluate_autopilot_round(
        auto_mode="consensus",
        round_num=2,
        max_rounds=8,
        results=[
            {"handle": "antigravity", "ok": True, "text": 'Agreed.\n[CONCILE_STATUS status=done reason="agreed"]'},
            {"handle": "codex", "ok": True, "text": 'Agreed.\n[CONCILE_STATUS status=done reason="agreed"]'},
        ],
        enabled_handles=["antigravity", "codex", "carbon"],
        in_flight_handles=["carbon"],
        done_seats=set(),
        dissent={"detected": False, "notes": []},
        workspace_changed=False,
        no_progress_streak=0,
        phase="discuss",
        locale="en",
    )
    assert dec_wait["action"] == "wait_inflight"

    # Once `@carbon` finishes after being rolled past -> wake ALL 3 seats for final 3-way consensus!
    dec_all = evaluate_autopilot_round(
        auto_mode="consensus",
        round_num=2,
        max_rounds=8,
        results=[
            {"handle": "carbon", "ok": True, "text": 'My analysis.\n[CONCILE_STATUS status=done reason="analyzed"]'},
        ],
        enabled_handles=["antigravity", "codex", "carbon"],
        in_flight_handles=[],
        late_result_handles=["carbon"],
        pending_sync_peers=["antigravity", "codex", "carbon"],
        done_seats={"antigravity", "codex"},
        dissent={"detected": False, "notes": []},
        workspace_changed=False,
        no_progress_streak=0,
        phase="discuss",
        locale="en",
    )
    assert dec_all["action"] == "continue_discuss"
    assert dec_all["next_mode"] == "discuss"
    assert set(dec_all["next_targets"]) == {"antigravity", "codex", "carbon"}


def test_rolling_eval_single_idle_blocker_discuss_and_failed_idle_and_stagnation_wait() -> None:
    # 1. Single idle seat requesting `discuss` while peer is in-flight -> wait_inflight (no self-talk)
    dec_disc = evaluate_autopilot_round(
        auto_mode="complete",
        round_num=1,
        max_rounds=8,
        results=[
            {"handle": "antigravity", "ok": True, "text": 'Blocker.\n[CONCILE_STATUS status=discuss to=@carbon reason="check"]'}
        ],
        enabled_handles=["antigravity", "carbon"],
        in_flight_handles=["carbon"],
        done_seats=set(),
        dissent={"detected": False, "notes": []},
        workspace_changed=False,
        no_progress_streak=0,
        phase="chat",
        locale="en",
    )
    assert dec_disc["action"] == "wait_inflight"
    assert set(dec_disc.get("pending_wakes") or ()) == {"antigravity", "carbon"}

    # 2. All finished seats in this batch errored while another seat is still in-flight -> wait_inflight (NOT abort!)
    dec_err = evaluate_autopilot_round(
        auto_mode="complete",
        round_num=1,
        max_rounds=8,
        results=[
            {"handle": "antigravity", "ok": False, "status": "error", "error": "transient network error", "text": ""}
        ],
        enabled_handles=["antigravity", "carbon"],
        in_flight_handles=["carbon"],
        done_seats=set(),
        dissent={"detected": False, "notes": []},
        workspace_changed=False,
        no_progress_streak=0,
        phase="chat",
        locale="en",
    )
    assert dec_err["action"] == "wait_inflight"
    assert "antigravity" not in dec_err["done_seats"]

    # 3. Stagnation among idle peers while long-runner is still active -> wait_inflight (pause rolling, don't kill!)
    dec_stag = evaluate_autopilot_round(
        auto_mode="complete",
        round_num=3,
        max_rounds=10,
        results=[
            {"handle": "antigravity", "ok": True, "text": 'Still thinking.\n[CONCILE_STATUS status=continue reason="thinking"]'}
        ],
        enabled_handles=["antigravity", "carbon"],
        in_flight_handles=["carbon"],
        done_seats=set(),
        dissent={"detected": False, "notes": []},
        workspace_changed=False,
        no_progress_streak=1,
        phase="chat",
        locale="en",
    )
    assert dec_stag["action"] == "wait_inflight"
    assert dec_stag["reason_code"] == "waiting_inflight"


def test_build_autopilot_instruction_includes_in_flight_and_late_result_notes() -> None:
    base = build_autopilot_instruction(
        "complete", round_num=1, max_rounds=5, phase="chat", peer_handles=["codex", "carbon"]
    )
    assert "still working in the background" not in base
    assert "just arrived" not in base

    with_busy = build_autopilot_instruction(
        "complete",
        round_num=2,
        max_rounds=5,
        phase="chat",
        peer_handles=["codex", "carbon"],
        in_flight_handles=["carbon"],
    )
    assert "@carbon" in with_busy
    assert "background" in with_busy.lower()

    with_late = build_autopilot_instruction(
        "complete",
        round_num=3,
        max_rounds=5,
        phase="chat",
        peer_handles=["codex", "carbon"],
        late_result_handles=["carbon"],
    )
    assert "@carbon" in with_late
    assert "arrived" in with_late.lower()


# ---------------------------------------------------------------------------
# 2. Full Orchestrator Integration & Concurrency Tests
# ---------------------------------------------------------------------------


def test_rolling_complete_peers_advance_while_long_runner_runs_and_late_result_is_injected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fast seats roll into Wave 2 while `@carbon` is blocked in Wave 1; late result is projected into Wave 3."""
    ws = tmp_path / "ws"
    ws.mkdir()
    log = EventLog(tmp_path / "concile.db")
    orch = ConcileOrchestrator(log)
    orch.autopilot.rolling_grace_s = 0.05

    carbon_entered = threading.Event()
    release_carbon = threading.Event()
    agy_wave2_entered = threading.Event()
    codex_wave2_entered = threading.Event()
    agy_prompts: List[str] = []
    codex_prompts: List[str] = []
    carbon_calls = [0]

    def fake_agy(prompt: str, **kw: Any) -> Dict[str, Any]:
        model = str(kw.get("model") or "")
        if "carbon" in model:
            carbon_calls[0] += 1
            carbon_entered.set()
            assert release_carbon.wait(timeout=10.0)
            (ws / "carbon_eval.json").write_text('{"gain": 13}\n', encoding="utf-8")
            return {
                "response": 'CARBON_GPU_RESULT_42: W4A4 +13 pts verified.\n[CONCILE_STATUS status=done reason="gpu eval complete"]',
                "thread_id": "carbon-t1",
                "transport": "agy_acp_stdio",
                "model": "gemini-4-carbon",
            }
        agy_prompts.append(prompt)
        n = len(agy_prompts)
        if n == 1:
            (ws / "agy_r1.txt").write_text("r1\n", encoding="utf-8")
            return {
                "response": 'AGY R1 done.\n[CONCILE_STATUS status=continue reason="execute local step 2 now"]',
                "thread_id": "agy-t1",
                "transport": "agy_acp_stdio",
                "model": "gemini-4-neon",
            }
        if n == 2:
            agy_wave2_entered.set()
            (ws / "agy_r2.txt").write_text("r2\n", encoding="utf-8")
            return {
                "response": 'AGY R2 complete.\n[CONCILE_STATUS status=done reason="local steps verified"]',
                "thread_id": "agy-t1",
                "transport": "agy_acp_stdio",
                "model": "gemini-4-neon",
            }
        # Wave 3: late-result integration
        return {
            "response": 'Integrated CARBON_GPU_RESULT_42.\n[CONCILE_STATUS status=done reason="all integrated"]',
            "thread_id": "agy-t1",
            "transport": "agy_acp_stdio",
            "model": "gemini-4-neon",
        }

    def fake_codex(prompt: str, **kw: Any) -> Dict[str, Any]:
        codex_prompts.append(prompt)
        n = len(codex_prompts)
        if n == 1:
            (ws / "codex_r1.txt").write_text("r1\n", encoding="utf-8")
            return {
                "response": 'Codex R1 done.\n[CONCILE_STATUS status=continue reason="run local audit step 2"]',
                "thread_id": "codex-t1",
                "transport": "codex_mock",
                "model": "gpt-6.2-astra",
            }
        if n == 2:
            codex_wave2_entered.set()
            (ws / "codex_r2.txt").write_text("r2\n", encoding="utf-8")
            return {
                "response": 'Codex R2 complete.\n[CONCILE_STATUS status=done reason="local audit verified"]',
                "thread_id": "codex-t1",
                "transport": "codex_mock",
                "model": "gpt-6.2-astra",
            }
        return {
            "response": 'Verified CARBON_GPU_RESULT_42.\n[CONCILE_STATUS status=done reason="all verified"]',
            "thread_id": "codex-t1",
            "transport": "codex_mock",
            "model": "gpt-6.2-astra",
        }

    monkeypatch.setattr(orch.agy, "run_warm_turn", fake_agy)
    monkeypatch.setattr(orch.agy, "run_turn", fake_agy)
    monkeypatch.setattr(orch.agy, "run_acp_turn", fake_agy)
    monkeypatch.setattr(orch.codex, "run_turn", fake_codex)

    try:
        room = log.create_room(
            title="RollingComplete",
            workspace_path=str(ws),
            seat_configs=_three_seat_configs(),
            default_access_mode="full-access",
            auto_mode="complete",
            auto_max_rounds=6,
        )
        rid = room["room_id"]

        res_box: Dict[str, Any] = {}
        t_main = threading.Thread(
            target=lambda: res_box.update(orch.send_message(SendRequest(room_id=rid, prompt="Evaluate new ASF paper", wait_seconds=20))),
            daemon=True,
        )
        t_main.start()

        assert carbon_entered.wait(timeout=5.0)
        # Wave 2 MUST execute on `@antigravity` and `@codex` WHILE `@carbon` is STILL blocked!
        assert agy_wave2_entered.wait(timeout=5.0), "antigravity did not roll into Wave 2 while carbon was active"
        assert codex_wave2_entered.wait(timeout=5.0), "codex did not roll into Wave 2 while carbon was active"
        assert "@carbon" in agy_prompts[1] and "background" in agy_prompts[1].lower()
        assert "@carbon" in codex_prompts[1] and "background" in codex_prompts[1].lower()

        # Wait until both fast peers finish Wave 2 and enter waiting_inflight (MUST NOT declare quorum_done!)
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            evs = log.list_events(rid, limit=50)
            if any((e.get("metadata") or {}).get("reason_code") == "waiting_inflight" for e in evs):
                break
            time.sleep(0.03)
        evs_mid = log.list_events(rid, limit=50)
        assert any((e.get("metadata") or {}).get("reason_code") == "waiting_inflight" for e in evs_mid)
        assert not any((e.get("metadata") or {}).get("reason_code") == "quorum_done" for e in evs_mid)

        # Now release `@carbon`! Its result must be projected into Wave 3 on `@antigravity` and `@codex`.
        release_carbon.set()
        t_main.join(timeout=15.0)
        assert not t_main.is_alive()

        assert res_box["autopilot"]["stop_reason"] == "quorum_done"
        assert res_box["autopilot"]["rounds"] == 3
        assert carbon_calls[0] == 1
        assert len(agy_prompts) == 3
        assert len(codex_prompts) == 3
        assert "CARBON_GPU_RESULT_42" in agy_prompts[2]
        assert "CARBON_GPU_RESULT_42" in codex_prompts[2]
        assert log.list_active_runs(room_id=rid) == []
        assert orch.ledger.list_leases(room_id=rid) == []
    finally:
        release_carbon.set()
        orch.close()
        log.close()


def test_rolling_late_result_arriving_mid_wave2_still_triggers_sync_after_wave2(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """If `@carbon` finishes AFTER Wave 2 started (so Wave 2 missed its output), Wave 3 still syncs `@carbon`."""
    ws = tmp_path / "ws"
    ws.mkdir()
    log = EventLog(tmp_path / "concile.db")
    orch = ConcileOrchestrator(log)
    orch.autopilot.rolling_grace_s = 0.05

    carbon_entered = threading.Event()
    release_carbon = threading.Event()
    carbon_finished_ev = threading.Event()
    agy_wave2_entered = threading.Event()
    release_wave2 = threading.Event()
    agy_prompts: List[str] = []

    def fake_agy(prompt: str, **kw: Any) -> Dict[str, Any]:
        model = str(kw.get("model") or "")
        if "carbon" in model:
            carbon_entered.set()
            assert release_carbon.wait(timeout=10.0)
            return {
                "response": 'MID_WAVE_CARBON_DATA_99\n[CONCILE_STATUS status=done reason="carbon done"]',
                "thread_id": "carbon-mw1",
                "transport": "agy_acp_stdio",
                "model": "gemini-4-carbon",
            }
        agy_prompts.append(prompt)
        n = len(agy_prompts)
        if n == 1:
            (ws / "a1.txt").write_text("1\n", encoding="utf-8")
            return {
                "response": 'AGY R1.\n[CONCILE_STATUS status=continue reason="do step 2"]',
                "thread_id": "agy-mw1",
                "transport": "agy_acp_stdio",
                "model": "gemini-4-neon",
            }
        if n == 2:
            agy_wave2_entered.set()
            assert release_wave2.wait(timeout=10.0)
            (ws / "a2.txt").write_text("2\n", encoding="utf-8")
            return {
                "response": 'AGY R2 done (before seeing carbon).\n[CONCILE_STATUS status=done reason="step 2 done"]',
                "thread_id": "agy-mw1",
                "transport": "agy_acp_stdio",
                "model": "gemini-4-neon",
            }
        return {
            "response": 'AGY R3 synced carbon.\n[CONCILE_STATUS status=done reason="synced"]',
            "thread_id": "agy-mw1",
            "transport": "agy_acp_stdio",
            "model": "gemini-4-neon",
        }

    def fake_codex(prompt: str, **kw: Any) -> Dict[str, Any]:
        return {
            "response": 'Codex done.\n[CONCILE_STATUS status=done reason="ok"]',
            "thread_id": "codex-mw1",
            "transport": "codex_mock",
            "model": "gpt-6.2-astra",
        }

    monkeypatch.setattr(orch.agy, "run_warm_turn", fake_agy)
    monkeypatch.setattr(orch.agy, "run_turn", fake_agy)
    monkeypatch.setattr(orch.agy, "run_acp_turn", fake_agy)
    monkeypatch.setattr(orch.codex, "run_turn", fake_codex)

    try:
        room = log.create_room(
            title="MidWaveArrival",
            workspace_path=str(ws),
            seat_configs=_three_seat_configs(),
            default_access_mode="full-access",
            auto_mode="complete",
            auto_max_rounds=6,
        )
        rid = room["room_id"]
        res_box: Dict[str, Any] = {}
        t_main = threading.Thread(
            target=lambda: res_box.update(orch.send_message(SendRequest(room_id=rid, prompt="Work in parallel", wait_seconds=20))),
            daemon=True,
        )
        t_main.start()

        assert carbon_entered.wait(timeout=5.0)
        assert agy_wave2_entered.wait(timeout=5.0)
        # Release `@carbon` WHILE `@antigravity` is still blocked inside Wave 2!
        release_carbon.set()
        # Wait until `@carbon`'s reply is committed to DB before letting Wave 2 finish.
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if any("MID_WAVE_CARBON_DATA_99" in (e.get("content") or "") for e in log.list_events(rid, limit=50)):
                carbon_finished_ev.set()
                break
            time.sleep(0.02)
        assert carbon_finished_ev.is_set()
        release_wave2.set()

        t_main.join(timeout=15.0)
        assert not t_main.is_alive()
        assert res_box["autopilot"]["stop_reason"] == "quorum_done"
        assert len(agy_prompts) == 3
        assert "MID_WAVE_CARBON_DATA_99" not in agy_prompts[1]
        assert "MID_WAVE_CARBON_DATA_99" in agy_prompts[2]
        assert log.list_active_runs(room_id=rid) == []
    finally:
        release_carbon.set()
        release_wave2.set()
        orch.close()
        log.close()


def test_rolling_single_seat_continuation_never_grabs_exclusive_workspace_lease_collision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A 1-seat rolling wave in a multi-seat parallel Autopilot must never take an exclusive workspace lock that blocks Wave 3."""
    ws = tmp_path / "ws"
    ws.mkdir()
    log = EventLog(tmp_path / "concile.db")
    orch = ConcileOrchestrator(log)
    orch.autopilot.rolling_grace_s = 0.05

    carbon_entered = threading.Event()
    release_carbon = threading.Event()
    codex_w2_entered = threading.Event()
    release_codex_w2 = threading.Event()
    agy_w3_entered = threading.Event()
    codex_calls = [0]
    agy_calls = [0]

    def fake_agy(prompt: str, **kw: Any) -> Dict[str, Any]:
        if "carbon" in str(kw.get("model") or ""):
            carbon_entered.set()
            assert release_carbon.wait(timeout=10.0)
            return {
                "response": 'CARBON_LATE_DATA\n[CONCILE_STATUS status=handoff to=@antigravity reason="verify carbon result now"]',
                "thread_id": "carbon-l1",
                "transport": "agy_acp_stdio",
                "model": "gemini-4-carbon",
            }
        agy_calls[0] += 1
        if agy_calls[0] >= 2:
            agy_w3_entered.set()
        return {
            "response": f'AGY call {agy_calls[0]}.\n[CONCILE_STATUS status=done reason="agy ok"]',
            "thread_id": "agy-l1",
            "transport": "agy_acp_stdio",
            "model": "gemini-4-neon",
        }

    def fake_codex(prompt: str, **kw: Any) -> Dict[str, Any]:
        codex_calls[0] += 1
        if codex_calls[0] == 1:
            (ws / "c1.txt").write_text("1\n", encoding="utf-8")
            return {
                "response": 'Codex R1.\n[CONCILE_STATUS status=continue reason="solo wave 2 work"]',
                "thread_id": "codex-l1",
                "transport": "codex_mock",
                "model": "gpt-6.2-astra",
            }
        if codex_calls[0] == 2:
            codex_w2_entered.set()
            assert release_codex_w2.wait(timeout=10.0)
            (ws / "c2.txt").write_text("2\n", encoding="utf-8")
            return {
                "response": 'Codex R2.\n[CONCILE_STATUS status=done reason="wave 2 ok"]',
                "thread_id": "codex-l1",
                "transport": "codex_mock",
                "model": "gpt-6.2-astra",
            }
        return {
            "response": 'Codex R3 synced.\n[CONCILE_STATUS status=done reason="synced"]',
            "thread_id": "codex-l1",
            "transport": "codex_mock",
            "model": "gpt-6.2-astra",
        }

    monkeypatch.setattr(orch.agy, "run_warm_turn", fake_agy)
    monkeypatch.setattr(orch.agy, "run_turn", fake_agy)
    monkeypatch.setattr(orch.agy, "run_acp_turn", fake_agy)
    monkeypatch.setattr(orch.codex, "run_turn", fake_codex)

    try:
        room = log.create_room(
            title="SoloWaveLease",
            workspace_path=str(ws),
            seat_configs=_three_seat_configs(),
            default_access_mode="full-access",
            auto_mode="complete",
            auto_max_rounds=6,
        )
        rid = room["room_id"]
        res_box: Dict[str, Any] = {}
        t_main = threading.Thread(
            target=lambda: res_box.update(orch.send_message(SendRequest(room_id=rid, prompt="Parallel job", wait_seconds=20))),
            daemon=True,
        )
        t_main.start()

        assert carbon_entered.wait(timeout=5.0)
        assert codex_w2_entered.wait(timeout=5.0)
        # While 1-seat Wave 2 (`codex`) is active, release `@carbon`; Wave 3 (`antigravity`) MUST launch
        # concurrently with Wave 2 and MUST NOT fail with LeaseConflictError!
        release_carbon.set()
        assert agy_w3_entered.wait(timeout=5.0), "Wave 3 on @antigravity did not run concurrently alongside 1-seat Wave 2"
        release_codex_w2.set()

        t_main.join(timeout=15.0)
        assert not t_main.is_alive()
        assert res_box["autopilot"]["stop_reason"] == "quorum_done"
        evs = log.list_events(rid, limit=60)
        assert not any("currently locked by another active run" in (e.get("content") or "") for e in evs)
        assert log.list_active_runs(room_id=rid) == []
    finally:
        release_carbon.set()
        release_codex_w2.set()
        orch.close()
        log.close()


def test_rolling_deferred_handoff_to_busy_long_runner_executes_after_completion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    log = EventLog(tmp_path / "concile.db")
    orch = ConcileOrchestrator(log)
    orch.autopilot.rolling_grace_s = 0.05

    carbon_entered = threading.Event()
    release_carbon = threading.Event()
    carbon_prompts: List[str] = []

    def fake_agy(prompt: str, **kw: Any) -> Dict[str, Any]:
        if "carbon" in str(kw.get("model") or ""):
            carbon_prompts.append(prompt)
            if len(carbon_prompts) == 1:
                carbon_entered.set()
                assert release_carbon.wait(timeout=10.0)
                return {
                    "response": 'Old carbon job done.\n[CONCILE_STATUS status=done reason="job 1 done"]',
                    "thread_id": "carbon-h1",
                    "transport": "agy_acp_stdio",
                    "model": "gemini-4-carbon",
                }
            (ws / "handoff_done.txt").write_text("verified\n", encoding="utf-8")
            return {
                "response": 'Executed handoff task!\n[CONCILE_STATUS status=done reason="handoff complete"]',
                "thread_id": "carbon-h1",
                "transport": "agy_acp_stdio",
                "model": "gemini-4-carbon",
            }
        return {
            "response": 'HANDOFF_PAYLOAD_777 please verify on GPU.\n[CONCILE_STATUS status=handoff to=@carbon reason="verify on gpu"]',
            "thread_id": "agy-h1",
            "transport": "agy_acp_stdio",
            "model": "gemini-4-neon",
        }

    monkeypatch.setattr(orch.agy, "run_warm_turn", fake_agy)
    monkeypatch.setattr(orch.agy, "run_turn", fake_agy)
    monkeypatch.setattr(orch.agy, "run_acp_turn", fake_agy)

    try:
        seats = [_three_seat_configs()[0], _three_seat_configs()[2]]
        room = log.create_room(
            title="DeferredHandoff",
            workspace_path=str(ws),
            seat_configs=seats,
            default_access_mode="full-access",
            auto_mode="complete",
            auto_max_rounds=5,
        )
        rid = room["room_id"]
        res_box: Dict[str, Any] = {}
        t_main = threading.Thread(
            target=lambda: res_box.update(orch.send_message(SendRequest(room_id=rid, prompt="Start handoff test", wait_seconds=15))),
            daemon=True,
        )
        t_main.start()

        assert carbon_entered.wait(timeout=5.0)
        # Wait briefly so AGY's handoff hits `wait_inflight` while carbon is busy
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if any((e.get("metadata") or {}).get("reason_code") == "waiting_inflight" for e in log.list_events(rid, limit=30)):
                break
            time.sleep(0.03)
        assert len(carbon_prompts) == 1
        release_carbon.set()

        t_main.join(timeout=15.0)
        assert not t_main.is_alive()
        assert res_box["autopilot"]["stop_reason"] == "quorum_done"
        assert len(carbon_prompts) == 2
        assert "HANDOFF_PAYLOAD_777" in carbon_prompts[1]
        assert "Deferred peer handoff" in carbon_prompts[1]
        assert "verify on gpu" in carbon_prompts[1]
        assert log.list_active_runs(room_id=rid) == []
    finally:
        release_carbon.set()
        orch.close()
        log.close()


def test_rolling_consensus_two_idle_converge_wait_then_sync_with_third(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    log = EventLog(tmp_path / "concile.db")
    orch = ConcileOrchestrator(log)
    orch.autopilot.rolling_grace_s = 0.05

    carbon_entered = threading.Event()
    release_carbon = threading.Event()
    agy_prompts: List[str] = []
    codex_prompts: List[str] = []
    carbon_prompts: List[str] = []

    def fake_agy(prompt: str, **kw: Any) -> Dict[str, Any]:
        if "carbon" in str(kw.get("model") or ""):
            carbon_prompts.append(prompt)
            if len(carbon_prompts) == 1:
                carbon_entered.set()
                assert release_carbon.wait(timeout=10.0)
                return {
                    "response": 'CARBON_CONSENSUS_NOTE\n[CONCILE_STATUS status=done reason="carbon proposal ready"]',
                    "thread_id": "carbon-c1",
                    "transport": "agy_acp_stdio",
                    "model": "gemini-4-carbon",
                }
            return {
                "response": 'Carbon agrees with team.\n[CONCILE_STATUS status=done reason="consensus"]',
                "thread_id": "carbon-c1",
                "transport": "agy_acp_stdio",
                "model": "gemini-4-carbon",
            }
        agy_prompts.append(prompt)
        if len(agy_prompts) == 1:
            return {
                "response": 'Prefer A.\n[CONCILE_STATUS status=discuss to=@codex reason="compare A/B"]',
                "thread_id": "agy-c1",
                "transport": "agy_acp_stdio",
                "model": "gemini-4-neon",
            }
        return {
            "response": 'Agreed.\n[CONCILE_STATUS status=done reason="consensus"]',
            "thread_id": "agy-c1",
            "transport": "agy_acp_stdio",
            "model": "gemini-4-neon",
        }

    def fake_codex(prompt: str, **kw: Any) -> Dict[str, Any]:
        codex_prompts.append(prompt)
        if len(codex_prompts) == 1:
            return {
                "response": 'Prefer B.\n[CONCILE_STATUS status=discuss to=@antigravity reason="compare A/B"]',
                "thread_id": "codex-c1",
                "transport": "codex_mock",
                "model": "gpt-6.2-astra",
            }
        return {
            "response": 'Agreed.\n[CONCILE_STATUS status=done reason="consensus"]',
            "thread_id": "codex-c1",
            "transport": "codex_mock",
            "model": "gpt-6.2-astra",
        }

    monkeypatch.setattr(orch.agy, "run_warm_turn", fake_agy)
    monkeypatch.setattr(orch.agy, "run_turn", fake_agy)
    monkeypatch.setattr(orch.agy, "run_acp_turn", fake_agy)
    monkeypatch.setattr(orch.codex, "run_turn", fake_codex)

    try:
        room = log.create_room(
            title="RollingConsensus",
            workspace_path=str(ws),
            seat_configs=_three_seat_configs(),
            default_access_mode="full-access",
            auto_mode="consensus",
            auto_max_rounds=6,
        )
        rid = room["room_id"]
        res_box: Dict[str, Any] = {}
        t_main = threading.Thread(
            target=lambda: res_box.update(orch.send_message(SendRequest(room_id=rid, prompt="Pick A or B", wait_seconds=20))),
            daemon=True,
        )
        t_main.start()

        assert carbon_entered.wait(timeout=5.0)
        # Wait for agy + codex to finish Wave 2 and wait on carbon
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if len(agy_prompts) >= 2 and len(codex_prompts) >= 2:
                if any((e.get("metadata") or {}).get("reason_code") == "waiting_inflight" for e in log.list_events(rid, limit=40)):
                    break
            time.sleep(0.03)
        assert len(agy_prompts) == 2 and len(codex_prompts) == 2
        assert not any((e.get("metadata") or {}).get("reason_code") == "quorum_consensus" for e in log.list_events(rid, limit=40))

        release_carbon.set()
        t_main.join(timeout=15.0)
        assert not t_main.is_alive()

        assert res_box["autopilot"]["stop_reason"] == "quorum_consensus"
        assert len(agy_prompts) == 3 and len(codex_prompts) == 3 and len(carbon_prompts) == 2
        assert "CARBON_CONSENSUS_NOTE" in agy_prompts[2]
        assert "CARBON_CONSENSUS_NOTE" in codex_prompts[2]
        assert "Background result from @carbon" not in carbon_prompts[1]
        assert log.list_active_runs(room_id=rid) == []
    finally:
        release_carbon.set()
        orch.close()
        log.close()


def test_rolling_disabled_in_serial_writers_room(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    log = EventLog(tmp_path / "concile.db")
    orch = ConcileOrchestrator(log)
    orch.autopilot.rolling_grace_s = 0.02
    active_now = [0]
    max_concurrent = [0]
    lock = threading.Lock()

    def _run_serial(handle: str):
        with lock:
            active_now[0] += 1
            max_concurrent[0] = max(max_concurrent[0], active_now[0])
        try:
            time.sleep(0.08)
            return {
                "response": f'{handle} done.\n[CONCILE_STATUS status=done reason="done"]',
                "thread_id": f"{handle}-s1",
                "transport": "mock",
                "model": "m",
            }
        finally:
            with lock:
                active_now[0] -= 1

    monkeypatch.setattr(orch.agy, "run_warm_turn", lambda *a, **kw: _run_serial("agy"))
    monkeypatch.setattr(orch.agy, "run_turn", lambda *a, **kw: _run_serial("agy"))
    monkeypatch.setattr(orch.agy, "run_acp_turn", lambda *a, **kw: _run_serial("agy"))
    monkeypatch.setattr(orch.codex, "run_turn", lambda *a, **kw: _run_serial("codex"))

    try:
        room = log.create_room(
            title="SerialRoom",
            workspace_path=str(ws),
            seat_configs=_two_seat_configs(),
            default_access_mode="full-access",
            auto_mode="complete",
            auto_max_rounds=4,
            serial_writers=True,
        )
        res = orch.send_message(SendRequest(room_id=room["room_id"], prompt="Serial work", wait_seconds=15))
        assert res["autopilot"]["stop_reason"] == "quorum_done"
        assert max_concurrent[0] == 1
    finally:
        orch.close()
        log.close()


def test_rolling_room_stop_cancels_all_overlapping_waves(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    log = EventLog(tmp_path / "concile.db")
    orch = ConcileOrchestrator(log)
    orch.autopilot.rolling_grace_s = 0.05

    carbon_entered = threading.Event()
    agy_w2_entered = threading.Event()
    cancelled_keys: set[str] = set()
    cancel_lock = threading.Lock()
    agy_calls = [0]

    def fake_cancel(key: str) -> bool:
        with cancel_lock:
            cancelled_keys.add(key)
        return True

    def fake_agy(prompt: str, **kw: Any) -> Dict[str, Any]:
        rk = str(kw.get("run_key") or "")
        if "carbon" in str(kw.get("model") or ""):
            carbon_entered.set()
            end = time.monotonic() + 10.0
            while time.monotonic() < end:
                with cancel_lock:
                    if rk in cancelled_keys:
                        raise TurnCancelledError("Stopped by user.")
                time.sleep(0.02)
            return {"response": "timeout", "thread_id": "c-1", "transport": "agy_acp_stdio", "model": "gemini-4-carbon"}
        agy_calls[0] += 1
        if agy_calls[0] == 1:
            (ws / "s1.txt").write_text("1\n", encoding="utf-8")
            return {
                "response": 'Step 1.\n[CONCILE_STATUS status=continue reason="step 2"]',
                "thread_id": "a-1",
                "transport": "agy_acp_stdio",
                "model": "gemini-4-neon",
            }
        agy_w2_entered.set()
        end = time.monotonic() + 10.0
        while time.monotonic() < end:
            with cancel_lock:
                if rk in cancelled_keys:
                    raise TurnCancelledError("Stopped by user.")
            time.sleep(0.02)
        return {"response": "timeout", "thread_id": "a-1", "transport": "agy_acp_stdio", "model": "gemini-4-neon"}

    monkeypatch.setattr(orch.agy, "run_warm_turn", fake_agy)
    monkeypatch.setattr(orch.agy, "run_turn", fake_agy)
    monkeypatch.setattr(orch.agy, "run_acp_turn", fake_agy)
    monkeypatch.setattr(orch.agy, "cancel", fake_cancel)

    try:
        seats = [_three_seat_configs()[0], _three_seat_configs()[2]]
        room = log.create_room(
            title="StopOverlap",
            workspace_path=str(ws),
            seat_configs=seats,
            default_access_mode="full-access",
            auto_mode="complete",
            auto_max_rounds=5,
        )
        rid = room["room_id"]
        res_box: Dict[str, Any] = {}
        t_main = threading.Thread(
            target=lambda: res_box.update(orch.send_message(SendRequest(room_id=rid, prompt="Run both", wait_seconds=15))),
            daemon=True,
        )
        t_main.start()

        assert carbon_entered.wait(timeout=5.0)
        assert agy_w2_entered.wait(timeout=5.0)
        assert len(log.list_active_runs(room_id=rid)) == 2

        orch.stop_room_run(rid)
        t_main.join(timeout=10.0)
        assert not t_main.is_alive()
        assert res_box["autopilot"]["stop_reason"] == "user_stop"
        assert log.list_active_runs(room_id=rid) == []
        assert orch.ledger.list_leases(room_id=rid) == []
        stop_notes = [
            e for e in log.list_events(rid, limit=40)
            if (e.get("metadata") or {}).get("autopilot_event") == "stop_andon"
            and (e.get("metadata") or {}).get("reason_code") == "user_stop"
        ]
        assert len(stop_notes) == 1
    finally:
        orch.close()
        log.close()


def test_rolling_need_human_waits_for_background_seat_before_emitting_pause_card(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When a fast seat emits `need_human` while `@carbon` is running, `@carbon` finishes cleanly first, THEN pause note emits."""
    ws = tmp_path / "ws"
    ws.mkdir()
    log = EventLog(tmp_path / "concile.db")
    orch = ConcileOrchestrator(log)
    orch.autopilot.rolling_grace_s = 0.05

    carbon_entered = threading.Event()
    release_carbon = threading.Event()
    carbon_cancelled = [False]

    def fake_agy(prompt: str, **kw: Any) -> Dict[str, Any]:
        cancel_fn = kw.get("cancellation_requested")
        if "carbon" in str(kw.get("model") or ""):
            carbon_entered.set()
            assert release_carbon.wait(timeout=10.0)
            carbon_cancelled[0] = bool(cancel_fn and cancel_fn())
            return {
                "response": 'CARBON_FINISHED_CLEANLY\n[CONCILE_STATUS status=done reason="done"]',
                "thread_id": "c-nh1",
                "transport": "agy_acp_stdio",
                "model": "gemini-4-carbon",
            }
        return {
            "response": 'Need user approval.\n[CONCILE_STATUS status=need_human reason="approve deploy target"]',
            "thread_id": "a-nh1",
            "transport": "agy_acp_stdio",
            "model": "gemini-4-neon",
        }

    monkeypatch.setattr(orch.agy, "run_warm_turn", fake_agy)
    monkeypatch.setattr(orch.agy, "run_turn", fake_agy)
    monkeypatch.setattr(orch.agy, "run_acp_turn", fake_agy)

    try:
        seats = [_three_seat_configs()[0], _three_seat_configs()[2]]
        room = log.create_room(
            title="NeedHumanOverlap",
            workspace_path=str(ws),
            seat_configs=seats,
            default_access_mode="full-access",
            auto_mode="complete",
            auto_max_rounds=5,
        )
        rid = room["room_id"]
        res_box: Dict[str, Any] = {}
        t_main = threading.Thread(
            target=lambda: res_box.update(orch.send_message(SendRequest(room_id=rid, prompt="Deploy check", wait_seconds=15))),
            daemon=True,
        )
        t_main.start()

        assert carbon_entered.wait(timeout=5.0)
        time.sleep(0.2)
        # While `@carbon` is still running, pause card MUST NOT have been emitted yet!
        evs_mid = log.list_events(rid, limit=30)
        assert not any((e.get("metadata") or {}).get("reason_code") == "need_human" for e in evs_mid)

        release_carbon.set()
        t_main.join(timeout=10.0)
        assert not t_main.is_alive()

        assert carbon_cancelled[0] is False
        assert res_box["autopilot"]["stop_reason"] == "need_human"
        evs_end = log.list_events(rid, limit=40)
        carbon_seq = next(e["seq"] for e in evs_end if "CARBON_FINISHED_CLEANLY" in (e.get("content") or ""))
        pause_seq = next(e["seq"] for e in evs_end if (e.get("metadata") or {}).get("reason_code") == "need_human")
        assert pause_seq > carbon_seq, "Pause card must land AFTER background seat reply so it is never superseded"
        assert log.list_active_runs(room_id=rid) == []
    finally:
        release_carbon.set()
        orch.close()
        log.close()


def test_rolling_per_seat_stop_lets_other_wave_finish_and_emits_single_user_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Per-seat stop on `@carbon` while Wave 2 (`@antigravity`) is running cancels ONLY `@carbon`, lets Wave 2 finish, then halts cleanly."""
    ws = tmp_path / "ws"
    ws.mkdir()
    log = EventLog(tmp_path / "concile.db")
    orch = ConcileOrchestrator(log)
    orch.autopilot.rolling_grace_s = 0.05

    carbon_entered = threading.Event()
    agy_w2_entered = threading.Event()
    release_agy_w2 = threading.Event()
    cancelled_keys: set[str] = set()
    cancel_lock = threading.Lock()
    agy_calls = [0]

    def fake_cancel(key: str) -> bool:
        with cancel_lock:
            cancelled_keys.add(key)
        return True

    def fake_agy(prompt: str, **kw: Any) -> Dict[str, Any]:
        rk = str(kw.get("run_key") or "")
        if "carbon" in str(kw.get("model") or ""):
            carbon_entered.set()
            end = time.monotonic() + 10.0
            while time.monotonic() < end:
                with cancel_lock:
                    if rk in cancelled_keys:
                        raise TurnCancelledError("Stopped by user.")
                time.sleep(0.02)
            return {"response": "timeout", "thread_id": "c-ps1", "transport": "agy_acp_stdio", "model": "gemini-4-carbon"}
        agy_calls[0] += 1
        if agy_calls[0] == 1:
            (ws / "ps1.txt").write_text("1\n", encoding="utf-8")
            return {
                "response": 'Step 1.\n[CONCILE_STATUS status=continue reason="step 2 work"]',
                "thread_id": "a-ps1",
                "transport": "agy_acp_stdio",
                "model": "gemini-4-neon",
            }
        agy_w2_entered.set()
        assert release_agy_w2.wait(timeout=10.0)
        with cancel_lock:
            assert rk not in cancelled_keys, "Per-seat stop on @carbon must NOT cancel @antigravity Wave 2!"
        (ws / "ps2.txt").write_text("2\n", encoding="utf-8")
        return {
            "response": 'AGY_W2_FINISHED\n[CONCILE_STATUS status=continue reason="would continue if not stopped"]',
            "thread_id": "a-ps1",
            "transport": "agy_acp_stdio",
            "model": "gemini-4-neon",
        }

    monkeypatch.setattr(orch.agy, "run_warm_turn", fake_agy)
    monkeypatch.setattr(orch.agy, "run_turn", fake_agy)
    monkeypatch.setattr(orch.agy, "run_acp_turn", fake_agy)
    monkeypatch.setattr(orch.agy, "cancel", fake_cancel)

    try:
        seats = [_three_seat_configs()[0], _three_seat_configs()[2]]
        room = log.create_room(
            title="PerSeatStopOverlap",
            workspace_path=str(ws),
            seat_configs=seats,
            default_access_mode="full-access",
            auto_mode="complete",
            auto_max_rounds=5,
        )
        rid = room["room_id"]
        res_box: Dict[str, Any] = {}
        t_main = threading.Thread(
            target=lambda: res_box.update(orch.send_message(SendRequest(room_id=rid, prompt="Start parallel", wait_seconds=15))),
            daemon=True,
        )
        t_main.start()

        assert carbon_entered.wait(timeout=5.0)
        assert agy_w2_entered.wait(timeout=5.0)

        # Stop ONLY `@carbon`!
        orch.stop_room_run(rid, seat_handles=["carbon"])
        time.sleep(0.15)
        release_agy_w2.set()

        t_main.join(timeout=10.0)
        assert not t_main.is_alive()
        assert res_box["autopilot"]["stop_reason"] == "user_stop"
        assert agy_calls[0] == 2  # Wave 2 finished, Wave 3 did NOT start!
        evs = log.list_events(rid, limit=50)
        assert any("AGY_W2_FINISHED" in (e.get("content") or "") for e in evs)
        stop_notes = [e for e in evs if (e.get("metadata") or {}).get("reason_code") == "user_stop"]
        assert len(stop_notes) == 1
        assert log.list_active_runs(room_id=rid) == []
    finally:
        release_agy_w2.set()
        orch.close()
        log.close()


def test_rolling_superseded_by_new_user_message_never_cancels_active_waves(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A new multi-seat user message supersedes Rolling Autopilot without aborting running waves or emitting false user_stop."""
    ws = tmp_path / "ws"
    ws.mkdir()
    log = EventLog(tmp_path / "concile.db")
    orch = ConcileOrchestrator(log)
    orch.autopilot.rolling_grace_s = 0.05

    carbon_entered = threading.Event()
    release_carbon = threading.Event()
    agy_w2_entered = threading.Event()
    release_agy_w2 = threading.Event()
    cancelled_keys: List[str] = []
    agy_calls = [0]

    def fake_cancel(key: str) -> bool:
        cancelled_keys.append(key)
        return True

    def fake_agy(prompt: str, **kw: Any) -> Dict[str, Any]:
        if "carbon" in str(kw.get("model") or ""):
            carbon_entered.set()
            assert release_carbon.wait(timeout=10.0)
            return {
                "response": 'CARBON_SURVIVED_SUPERSEDE\n[CONCILE_STATUS status=done reason="done"]',
                "thread_id": "c-sup1",
                "transport": "agy_acp_stdio",
                "model": "gemini-4-carbon",
            }
        agy_calls[0] += 1
        if agy_calls[0] == 1:
            (ws / "sup1.txt").write_text("1\n", encoding="utf-8")
            return {
                "response": 'Step 1.\n[CONCILE_STATUS status=continue reason="step 2"]',
                "thread_id": "a-sup1",
                "transport": "agy_acp_stdio",
                "model": "gemini-4-neon",
            }
        if agy_calls[0] == 2:
            agy_w2_entered.set()
            assert release_agy_w2.wait(timeout=10.0)
            return {
                "response": 'AGY_W2_SURVIVED\n[CONCILE_STATUS status=continue reason="more"]',
                "thread_id": "a-sup1",
                "transport": "agy_acp_stdio",
                "model": "gemini-4-neon",
            }
        return {
            "response": 'New task done.\n[CONCILE_STATUS status=done reason="done"]',
            "thread_id": "a-sup1",
            "transport": "agy_acp_stdio",
            "model": "gemini-4-neon",
        }

    def fake_codex(prompt: str, **kw: Any) -> Dict[str, Any]:
        return {
            "response": 'Codex done.\n[CONCILE_STATUS status=done reason="done"]',
            "thread_id": "x-sup1",
            "transport": "codex_mock",
            "model": "gpt-6.2-astra",
        }

    monkeypatch.setattr(orch.agy, "run_warm_turn", fake_agy)
    monkeypatch.setattr(orch.agy, "run_turn", fake_agy)
    monkeypatch.setattr(orch.agy, "run_acp_turn", fake_agy)
    monkeypatch.setattr(orch.agy, "cancel", fake_cancel)
    monkeypatch.setattr(orch.codex, "run_turn", fake_codex)

    try:
        room = log.create_room(
            title="SupersedeOverlap",
            workspace_path=str(ws),
            seat_configs=_three_seat_configs(),
            default_access_mode="full-access",
            auto_mode="complete",
            auto_max_rounds=5,
        )
        rid = room["room_id"]
        res_old: Dict[str, Any] = {}
        t_old = threading.Thread(
            target=lambda: res_old.update(orch.send_message(SendRequest(room_id=rid, prompt="Old task", wait_seconds=20))),
            daemon=True,
        )
        t_old.start()

        assert carbon_entered.wait(timeout=5.0)
        assert agy_w2_entered.wait(timeout=5.0)

        # User starts a brand-new 2-seat message to `@antigravity @codex` -> supersedes old 3-seat Autopilot!
        res_new: Dict[str, Any] = {}
        t_new = threading.Thread(
            target=lambda: res_new.update(
                orch.send_message(SendRequest(room_id=rid, prompt="@antigravity @codex Switch to new task", wait_seconds=20))
            ),
            daemon=True,
        )
        t_new.start()
        time.sleep(0.15)
        release_agy_w2.set()
        release_carbon.set()

        t_old.join(timeout=15.0)
        t_new.join(timeout=15.0)
        assert not t_old.is_alive() and not t_new.is_alive()
        assert cancelled_keys == []
        assert res_old["autopilot"]["stop_reason"] == "superseded"
        evs = log.list_events(rid, limit=60)
        assert any("CARBON_SURVIVED_SUPERSEDE" in (e.get("content") or "") for e in evs)
        assert not any((e.get("metadata") or {}).get("reason_code") == "user_stop" for e in evs)
        assert log.list_active_runs(room_id=rid) == []
    finally:
        release_agy_w2.set()
        release_carbon.set()
        orch.close()
        log.close()


def test_ver1_mid_run_serial_writers_toggle_drains_and_runs_wave2_serially_without_lease_conflict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """VER-1: Enabling `serial_writers=True` mid-run drains in-flight waves and runs Wave 2 strictly serially."""
    ws = tmp_path / "ws"
    ws.mkdir()
    log = EventLog(tmp_path / "concile.db")
    orch = ConcileOrchestrator(log)
    orch.autopilot.rolling_grace_s = 0.05

    carbon_entered = threading.Event()
    release_carbon = threading.Event()
    w2_active = [0]
    w2_max_concurrent = [0]
    w2_lock = threading.Lock()
    counts = {"agy": 0, "codex": 0, "carbon": 0}

    def fake_agy(prompt: str, **kw: Any) -> Dict[str, Any]:
        if "carbon" in str(kw.get("model") or ""):
            counts["carbon"] += 1
            carbon_entered.set()
            assert release_carbon.wait(timeout=10.0)
            return {
                "response": 'Carbon done.\n[CONCILE_STATUS status=done reason="done"]',
                "thread_id": "c-v1",
                "transport": "agy_acp_stdio",
                "model": "gemini-4-carbon",
            }
        counts["agy"] += 1
        if counts["agy"] == 1:
            (ws / "v1_a1.txt").write_text("1\n", encoding="utf-8")
            return {
                "response": 'AGY R1.\n[CONCILE_STATUS status=continue reason="step 2"]',
                "thread_id": "a-v1",
                "transport": "agy_acp_stdio",
                "model": "gemini-4-neon",
            }
        with w2_lock:
            w2_active[0] += 1
            w2_max_concurrent[0] = max(w2_max_concurrent[0], w2_active[0])
        try:
            time.sleep(0.08)
            (ws / "v1_a2.txt").write_text("2\n", encoding="utf-8")
            return {
                "response": 'AGY R2.\n[CONCILE_STATUS status=done reason="done"]',
                "thread_id": "a-v1",
                "transport": "agy_acp_stdio",
                "model": "gemini-4-neon",
            }
        finally:
            with w2_lock:
                w2_active[0] -= 1

    def fake_codex(prompt: str, **kw: Any) -> Dict[str, Any]:
        counts["codex"] += 1
        if counts["codex"] == 1:
            (ws / "v1_c1.txt").write_text("1\n", encoding="utf-8")
            return {
                "response": 'Codex R1.\n[CONCILE_STATUS status=continue reason="step 2"]',
                "thread_id": "x-v1",
                "transport": "codex_mock",
                "model": "gpt-6.2-astra",
            }
        with w2_lock:
            w2_active[0] += 1
            w2_max_concurrent[0] = max(w2_max_concurrent[0], w2_active[0])
        try:
            time.sleep(0.08)
            (ws / "v1_c2.txt").write_text("2\n", encoding="utf-8")
            return {
                "response": 'Codex R2.\n[CONCILE_STATUS status=done reason="done"]',
                "thread_id": "x-v1",
                "transport": "codex_mock",
                "model": "gpt-6.2-astra",
            }
        finally:
            with w2_lock:
                w2_active[0] -= 1

    monkeypatch.setattr(orch.agy, "run_warm_turn", fake_agy)
    monkeypatch.setattr(orch.agy, "run_turn", fake_agy)
    monkeypatch.setattr(orch.agy, "run_acp_turn", fake_agy)
    monkeypatch.setattr(orch.codex, "run_turn", fake_codex)

    try:
        room = log.create_room(
            title="MidSerialToggle",
            workspace_path=str(ws),
            seat_configs=_three_seat_configs(),
            default_access_mode="full-access",
            auto_mode="complete",
            auto_max_rounds=5,
        )
        rid = room["room_id"]
        res_box: Dict[str, Any] = {}
        t_main = threading.Thread(
            target=lambda: res_box.update(orch.send_message(SendRequest(room_id=rid, prompt="Start parallel", wait_seconds=20))),
            daemon=True,
        )
        t_main.start()

        assert carbon_entered.wait(timeout=5.0)
        # Toggle `serial_writers=True` immediately BEFORE grace window fires Wave 2!
        log.ensure_room(room_id=rid, serial_writers=True)
        time.sleep(0.15)
        assert counts["agy"] == 1 and counts["codex"] == 1  # Draining carbon before starting serial Wave 2
        release_carbon.set()

        t_main.join(timeout=15.0)
        assert not t_main.is_alive()
        assert res_box["autopilot"]["stop_reason"] == "quorum_done"
        assert w2_max_concurrent[0] == 1, "Wave 2 writers must run serially after serial_writers=True"
        evs = log.list_events(rid, limit=60)
        assert not any("currently held by owner" in (e.get("content") or "") for e in evs)
        assert log.list_active_runs(room_id=rid) == []
    finally:
        release_carbon.set()
        orch.close()
        log.close()


def test_ver2_serial_writers_and_single_writer_ro_preserve_exclusive_workspace_lease_on_round2(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """VER-2: Round 2 1-seat continuation in `serial_writers=True` (and 1-writer+1-RO) rooms MUST hold workspace lease."""
    ws = tmp_path / "ws"
    ws.mkdir()
    log = EventLog(tmp_path / "concile.db")
    orch = ConcileOrchestrator(log)
    orch.autopilot.rolling_grace_s = 0.05

    codex_r2_ws_leased: List[bool] = []
    codex_n = [0]

    def fake_agy(prompt: str, **kw: Any) -> Dict[str, Any]:
        return {
            "response": 'AGY done.\n[CONCILE_STATUS status=done reason="done"]',
            "thread_id": "a-v2",
            "transport": "agy_acp_stdio",
            "model": "gemini-4-neon",
        }

    def fake_codex(prompt: str, **kw: Any) -> Dict[str, Any]:
        codex_n[0] += 1
        leases = [lease for lease in orch.ledger.list_leases(room_id=kw.get("room_id")) if lease["lease_key"].startswith("workspace:")]
        if codex_n[0] == 2:
            codex_r2_ws_leased.append(bool(leases))
            (ws / "v2_done.txt").write_text("ok\n", encoding="utf-8")
            return {
                "response": 'Codex R2 done.\n[CONCILE_STATUS status=done reason="done"]',
                "thread_id": "x-v2",
                "transport": "codex_mock",
                "model": "gpt-6.2-astra",
            }
        (ws / "v2_r1.txt").write_text("1\n", encoding="utf-8")
        return {
            "response": 'Codex R1.\n[CONCILE_STATUS status=continue reason="step 2"]',
            "thread_id": "x-v2",
            "transport": "codex_mock",
            "model": "gpt-6.2-astra",
        }

    monkeypatch.setattr(orch.agy, "run_warm_turn", fake_agy)
    monkeypatch.setattr(orch.agy, "run_turn", fake_agy)
    monkeypatch.setattr(orch.agy, "run_acp_turn", fake_agy)
    monkeypatch.setattr(orch.codex, "run_turn", fake_codex)

    try:
        # 1. `serial_writers=True` room
        r_ser = log.create_room(
            title="SerialFence",
            workspace_path=str(ws),
            seat_configs=_two_seat_configs(),
            default_access_mode="full-access",
            auto_mode="complete",
            auto_max_rounds=4,
            serial_writers=True,
        )
        res1 = orch.send_message(SendRequest(room_id=r_ser["room_id"], prompt="Serial fence check", wait_seconds=15))
        assert res1["autopilot"]["stop_reason"] == "quorum_done"
        assert codex_r2_ws_leased == [True], "serial_writers=True Round 2 writer MUST hold exclusive workspace lease"

        # 2. 1-writer + 1-read-only room (`serial_writers=False`)
        codex_n[0] = 0
        codex_r2_ws_leased.clear()
        ro_seats = [
            {**_two_seat_configs()[0], "access_mode": "read-only"},
            {**_two_seat_configs()[1], "access_mode": "full-access"},
        ]
        r_ro = log.create_room(
            title="OneWriterRO",
            workspace_path=str(ws),
            seat_configs=ro_seats,
            default_access_mode="read-only",
            auto_mode="complete",
            auto_max_rounds=4,
            serial_writers=False,
        )
        res2 = orch.send_message(SendRequest(room_id=r_ro["room_id"], prompt="Single writer fence check", wait_seconds=15))
        assert res2["autopilot"]["stop_reason"] == "quorum_done"
        assert codex_r2_ws_leased == [True], "1-writer + 1-RO Round 2 writer MUST hold exclusive workspace lease"
    finally:
        orch.close()
        log.close()


def test_ver3_toctou_background_finishes_during_eval_never_declares_premature_consensus(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """VER-3: If `@carbon` finishes right during `evaluate_autopilot_round`, coordinator re-evaluates and never drops `@carbon`."""
    ws = tmp_path / "ws"
    ws.mkdir()
    log = EventLog(tmp_path / "concile.db")
    orch = ConcileOrchestrator(log)
    orch.autopilot.rolling_grace_s = 0.05

    carbon_entered = threading.Event()
    release_carbon = threading.Event()
    carbon_done_in_eval = threading.Event()
    counts = {"agy": 0, "codex": 0, "carbon": 0}
    orig_eval = evaluate_autopilot_round

    def racing_eval(*args: Any, **kwargs: Any) -> Dict[str, Any]:
        dec = orig_eval(*args, **kwargs)
        # On the first rolling consensus evaluation while `carbon` is in-flight, release `carbon`
        # AND wait until it finishes before returning so it lands in `completed_queue` BEFORE Wave 2 launch!
        if kwargs.get("in_flight_handles") and not carbon_done_in_eval.is_set():
            release_carbon.set()
            carbon_done_in_eval.wait(timeout=5.0)
            time.sleep(0.05)
        return dec

    monkeypatch.setattr("concile.turns.coordinator.evaluate_autopilot_round", racing_eval)

    def fake_agy(prompt: str, **kw: Any) -> Dict[str, Any]:
        if "carbon" in str(kw.get("model") or ""):
            counts["carbon"] += 1
            if counts["carbon"] == 1:
                carbon_entered.set()
                assert release_carbon.wait(timeout=10.0)
                carbon_done_in_eval.set()
                return {
                    "response": 'CARBON_R1_PROPOSAL\n[CONCILE_STATUS status=done reason="ready"]',
                    "thread_id": "c-v3",
                    "transport": "agy_acp_stdio",
                    "model": "gemini-4-carbon",
                }
            return {
                "response": 'Carbon consensus.\n[CONCILE_STATUS status=done reason="agreed"]',
                "thread_id": "c-v3",
                "transport": "agy_acp_stdio",
                "model": "gemini-4-carbon",
            }
        counts["agy"] += 1
        return {
            "response": 'AGY ok.\n[CONCILE_STATUS status=done reason="ok"]',
            "thread_id": "a-v3",
            "transport": "agy_acp_stdio",
            "model": "gemini-4-neon",
        }

    def fake_codex(prompt: str, **kw: Any) -> Dict[str, Any]:
        counts["codex"] += 1
        return {
            "response": 'Codex ok.\n[CONCILE_STATUS status=done reason="ok"]',
            "thread_id": "x-v3",
            "transport": "codex_mock",
            "model": "gpt-6.2-astra",
        }

    monkeypatch.setattr(orch.agy, "run_warm_turn", fake_agy)
    monkeypatch.setattr(orch.agy, "run_turn", fake_agy)
    monkeypatch.setattr(orch.agy, "run_acp_turn", fake_agy)
    monkeypatch.setattr(orch.codex, "run_turn", fake_codex)

    try:
        room = log.create_room(
            title="TOCTOUConsensus",
            workspace_path=str(ws),
            seat_configs=_three_seat_configs(),
            default_access_mode="full-access",
            auto_mode="consensus",
            auto_max_rounds=5,
        )
        res = orch.send_message(SendRequest(room_id=room["room_id"], prompt="Reach 3-way consensus", wait_seconds=15))
        assert res["autopilot"]["stop_reason"] == "quorum_consensus"
        assert counts["carbon"] >= 2, f"Carbon MUST participate in discuss round before quorum_consensus: {counts}"
        assert counts["agy"] >= 2 and counts["codex"] >= 2
    finally:
        release_carbon.set()
        orch.close()
        log.close()


def test_ver4_scoped_run_id_stop_ignores_finished_wave_and_cancels_overlapping_sibling_symmetrically(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """VER-4a & VER-4b: Stopping finished wave2_rid must NOT kill active session; stopping active wave2_rid cancels Wave 1 cleanly too."""
    ws = tmp_path / "ws"
    ws.mkdir()
    log = EventLog(tmp_path / "concile.db")
    orch = ConcileOrchestrator(log)
    orch.autopilot.rolling_grace_s = 0.05

    # --- 4a: Stop already-finished Wave 2 run_id while Wave 1 (`@carbon`) is still running ---
    carbon_entered = threading.Event()
    release_carbon = threading.Event()
    agy_calls = [0]

    def fake_agy_4a(prompt: str, **kw: Any) -> Dict[str, Any]:
        if "carbon" in str(kw.get("model") or ""):
            carbon_entered.set()
            assert release_carbon.wait(timeout=10.0)
            return {
                "response": 'CARBON_4A_DONE\n[CONCILE_STATUS status=done reason="done"]',
                "thread_id": "c-4a",
                "transport": "agy_acp_stdio",
                "model": "gemini-4-carbon",
            }
        agy_calls[0] += 1
        if agy_calls[0] == 1:
            (ws / "4a1.txt").write_text("1\n", encoding="utf-8")
            return {
                "response": 'Step 1.\n[CONCILE_STATUS status=continue reason="step 2"]',
                "thread_id": "a-4a",
                "transport": "agy_acp_stdio",
                "model": "gemini-4-neon",
            }
        return {
            "response": f'AGY #{agy_calls[0]}.\n[CONCILE_STATUS status=done reason="done"]',
            "thread_id": "a-4a",
            "transport": "agy_acp_stdio",
            "model": "gemini-4-neon",
        }

    monkeypatch.setattr(orch.agy, "run_warm_turn", fake_agy_4a)
    monkeypatch.setattr(orch.agy, "run_turn", fake_agy_4a)
    monkeypatch.setattr(orch.agy, "run_acp_turn", fake_agy_4a)

    try:
        seats = [_three_seat_configs()[0], _three_seat_configs()[2]]
        r4a = log.create_room(
            title="ScopedStop4A",
            workspace_path=str(ws),
            seat_configs=seats,
            default_access_mode="full-access",
            auto_mode="complete",
            auto_max_rounds=5,
        )
        rid_a = r4a["room_id"]
        res_4a: Dict[str, Any] = {}
        t_4a = threading.Thread(
            target=lambda: res_4a.update(orch.send_message(SendRequest(room_id=rid_a, prompt="Test 4a", wait_seconds=15))),
            daemon=True,
        )
        t_4a.start()
        assert carbon_entered.wait(timeout=5.0)
        # Wait until Wave 2 finishes and coordinator enters `waiting_inflight`.
        deadline = time.monotonic() + 5.0
        w2_rid = ""
        while time.monotonic() < deadline:
            runs = log.list_runs(rid_a, limit=5)
            completed_runs = [r for r in runs if r["status"] == "completed"]
            if completed_runs:
                w2_rid = completed_runs[0]["run_id"]
                break
            time.sleep(0.03)
        assert w2_rid, "Expected completed Wave 2 run_id"
        # Stopping already-finished `w2_rid` MUST NOT cancel the active Autopilot session!
        orch.stop_room_run(rid_a, run_id=w2_rid)
        release_carbon.set()
        t_4a.join(timeout=15.0)
        assert not t_4a.is_alive()
        assert res_4a["autopilot"]["stop_reason"] == "quorum_done"
        assert agy_calls[0] == 3  # Wave 3 late-result sync still ran!

        # --- 4b: Stop active `wave2_rid` while Wave 1 (`@carbon`) overlaps -> BOTH Wave 1 and Wave 2 cancel cleanly ---
        carbon_entered_b = threading.Event()
        agy_w2_entered_b = threading.Event()
        cancelled_keys_b: set[str] = set()
        cancel_lock_b = threading.Lock()
        agy_calls_b = [0]

        def fake_cancel_b(key: str) -> bool:
            with cancel_lock_b:
                cancelled_keys_b.add(key)
            return True

        def fake_agy_4b(prompt: str, **kw: Any) -> Dict[str, Any]:
            rk = str(kw.get("run_key") or "")
            if "carbon" in str(kw.get("model") or ""):
                carbon_entered_b.set()
                end = time.monotonic() + 10.0
                while time.monotonic() < end:
                    with cancel_lock_b:
                        if rk in cancelled_keys_b:
                            raise TurnCancelledError("Stopped by user.")
                    time.sleep(0.02)
                return {"response": "timeout", "thread_id": "c-4b", "transport": "agy_acp_stdio", "model": "gemini-4-carbon"}
            agy_calls_b[0] += 1
            if agy_calls_b[0] == 1:
                (ws / "4b1.txt").write_text("1\n", encoding="utf-8")
                return {
                    "response": 'Step 1.\n[CONCILE_STATUS status=continue reason="step 2"]',
                    "thread_id": "a-4b",
                    "transport": "agy_acp_stdio",
                    "model": "gemini-4-neon",
                }
            agy_w2_entered_b.set()
            end = time.monotonic() + 10.0
            while time.monotonic() < end:
                with cancel_lock_b:
                    if rk in cancelled_keys_b:
                        raise TurnCancelledError("Stopped by user.")
                time.sleep(0.02)
            return {"response": "timeout", "thread_id": "a-4b", "transport": "agy_acp_stdio", "model": "gemini-4-neon"}

        monkeypatch.setattr(orch.agy, "run_warm_turn", fake_agy_4b)
        monkeypatch.setattr(orch.agy, "run_turn", fake_agy_4b)
        monkeypatch.setattr(orch.agy, "run_acp_turn", fake_agy_4b)
        monkeypatch.setattr(orch.agy, "cancel", fake_cancel_b)

        r4b = log.create_room(
            title="ScopedStop4B",
            workspace_path=str(ws),
            seat_configs=seats,
            default_access_mode="full-access",
            auto_mode="complete",
            auto_max_rounds=5,
        )
        rid_b = r4b["room_id"]
        res_4b: Dict[str, Any] = {}
        t_4b = threading.Thread(
            target=lambda: res_4b.update(orch.send_message(SendRequest(room_id=rid_b, prompt="Test 4b", wait_seconds=15))),
            daemon=True,
        )
        t_4b.start()
        assert carbon_entered_b.wait(timeout=5.0)
        assert agy_w2_entered_b.wait(timeout=5.0)
        active_b = log.list_active_runs(room_id=rid_b)
        assert len(active_b) == 2
        newest_rid_b = active_b[0]["run_id"]
        oldest_rid_b = active_b[1]["run_id"]

        orch.stop_room_run(rid_b, run_id=newest_rid_b)
        t_4b.join(timeout=10.0)
        assert not t_4b.is_alive()
        assert res_4b["autopilot"]["stop_reason"] == "user_stop"
        with cancel_lock_b:
            assert f"{rid_b}:carbon" in cancelled_keys_b, "Wave 1 @carbon MUST also receive adapter cancel"
            assert f"{rid_b}:antigravity" in cancelled_keys_b
        r_old_final = log.get_run(oldest_rid_b)
        assert r_old_final["seat_states"]["carbon"]["status"] == "cancelled"
        assert log.list_active_runs(room_id=rid_b) == []
    finally:
        release_carbon.set()
        orch.close()
        log.close()


def test_ver5_partial_timeout_after_grace_window_survives_regardless_of_arrival_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """VER-5: Fast `@antigravity` + slow `@codex` timeout (> grace_s) still retries `@codex` in Wave 2 cleanly."""
    from concile.redaction import TurnTimeoutError

    ws = tmp_path / "ws"
    ws.mkdir()
    log = EventLog(tmp_path / "concile.db")
    orch = ConcileOrchestrator(log)
    orch.autopilot.rolling_grace_s = 0.05

    codex_calls = [0]

    def fake_agy(prompt: str, **kw: Any) -> Dict[str, Any]:
        (ws / "v5_a.txt").write_text("ok\n", encoding="utf-8")
        return {
            "response": 'AGY done.\n[CONCILE_STATUS status=done reason="done"]',
            "thread_id": "a-v5",
            "transport": "agy_acp_stdio",
            "model": "gemini-4-neon",
        }

    def fake_codex(prompt: str, **kw: Any) -> Dict[str, Any]:
        codex_calls[0] += 1
        if codex_calls[0] == 1:
            time.sleep(0.18)  # Arrives in Batch 2 AFTER grace_s=0.05!
            raise TurnTimeoutError("Codex timed out", partial_text="halfway", outcome_unknown=True)
        (ws / "v5_c.txt").write_text("ok\n", encoding="utf-8")
        return {
            "response": 'Codex recovered!\n[CONCILE_STATUS status=done reason="recovered"]',
            "thread_id": "x-v5",
            "transport": "codex_mock",
            "model": "gpt-6.2-astra",
        }

    monkeypatch.setattr(orch.agy, "run_warm_turn", fake_agy)
    monkeypatch.setattr(orch.agy, "run_turn", fake_agy)
    monkeypatch.setattr(orch.agy, "run_acp_turn", fake_agy)
    monkeypatch.setattr(orch.codex, "run_turn", fake_codex)

    try:
        room = log.create_room(
            title="PartialTimeoutSlow",
            workspace_path=str(ws),
            seat_configs=_two_seat_configs(),
            default_access_mode="full-access",
            auto_mode="complete",
            auto_max_rounds=5,
        )
        res = orch.send_message(SendRequest(room_id=room["room_id"], prompt="Partial timeout test", wait_seconds=15))
        assert res["autopilot"]["stop_reason"] == "quorum_done"
        assert codex_calls[0] == 2
        assert log.list_active_runs(room_id=room["room_id"]) == []
    finally:
        orch.close()
        log.close()


def test_ver6_pool_submit_failure_never_double_finalizes_or_leaks_wave1_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """VER-6: Partial `self._pool.submit` failure on Wave 1 never leaks `status='running'` or double-finalizes."""
    ws = tmp_path / "ws"
    ws.mkdir()
    log = EventLog(tmp_path / "concile.db")
    orch = ConcileOrchestrator(log)
    orch.autopilot.rolling_grace_s = 0.05

    finish_counts: Dict[str, int] = {}
    orig_finish = log.finish_run

    def counting_finish(rid: str, *args: Any, **kwargs: Any) -> Any:
        finish_counts[rid] = finish_counts.get(rid, 0) + 1
        return orig_finish(rid, *args, **kwargs)

    monkeypatch.setattr(log, "finish_run", counting_finish)

    orig_submit = orch.executors.seat.submit
    submit_n = [0]

    def failing_second_submit(*args: Any, **kwargs: Any) -> Any:
        submit_n[0] += 1
        if submit_n[0] == 2:
            raise RuntimeError("pool exhausted on seat 2")
        return orig_submit(*args, **kwargs)

    monkeypatch.setattr(orch.executors.seat, "submit", failing_second_submit)
    monkeypatch.setattr(
        orch.agy,
        "run_acp_turn",
        lambda *a, **kw: {"response": 'ok\n[CONCILE_STATUS status=done reason="ok"]', "thread_id": "a", "transport": "agy_acp_stdio", "model": "gemini-4-neon"},
    )
    monkeypatch.setattr(
        orch.codex,
        "run_turn",
        lambda *a, **kw: {"response": 'ok\n[CONCILE_STATUS status=done reason="ok"]', "thread_id": "x", "transport": "codex_mock", "model": "gpt-6.2-astra"},
    )

    try:
        room = log.create_room(
            title="SubmitFailWave1",
            workspace_path=str(ws),
            seat_configs=_two_seat_configs(),
            default_access_mode="full-access",
            auto_mode="complete",
            auto_max_rounds=4,
        )
        rid = room["room_id"]
        orch.send_message(SendRequest(room_id=rid, prompt="Trigger partial submit fail", wait_seconds=10))
        assert log.list_active_runs(room_id=rid) == [], "Wave 1 run must be finalized even on partial submit failure"
        with orch.runs.lock:
            assert not orch.runs.inflight_runs
        assert all(cnt == 1 for cnt in finish_counts.values()), f"Expected single finish_run per run: {finish_counts}"
    finally:
        orch.close()
        log.close()


def test_ver7_deferred_single_idle_discuss_runs_wave2_in_discuss_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """VER-7: Single idle seat emitting `status=discuss` while peer is in-flight runs Wave 2 in `discuss` mode (`critique`)."""
    ws = tmp_path / "ws"
    ws.mkdir()
    log = EventLog(tmp_path / "concile.db")
    orch = ConcileOrchestrator(log)
    orch.autopilot.rolling_grace_s = 0.05

    codex_entered = threading.Event()
    release_codex = threading.Event()
    agy_n = [0]
    codex_n = [0]

    def fake_agy(prompt: str, **kw: Any) -> Dict[str, Any]:
        agy_n[0] += 1
        if agy_n[0] == 1:
            return {
                "response": 'Blocker found.\n[CONCILE_STATUS status=discuss to=@codex reason="need architecture alignment"]',
                "thread_id": "a-v7",
                "transport": "agy_acp_stdio",
                "model": "gemini-4-neon",
            }
        return {
            "response": 'Resolved.\n[CONCILE_STATUS status=done reason="agreed"]',
            "thread_id": "a-v7",
            "transport": "agy_acp_stdio",
            "model": "gemini-4-neon",
        }

    def fake_codex(prompt: str, **kw: Any) -> Dict[str, Any]:
        codex_n[0] += 1
        if codex_n[0] == 1:
            codex_entered.set()
            assert release_codex.wait(timeout=10.0)
            return {
                "response": 'R1 done.\n[CONCILE_STATUS status=done reason="r1 done"]',
                "thread_id": "x-v7",
                "transport": "codex_mock",
                "model": "gpt-6.2-astra",
            }
        return {
            "response": 'Agreed on fix.\n[CONCILE_STATUS status=done reason="agreed"]',
            "thread_id": "x-v7",
            "transport": "codex_mock",
            "model": "gpt-6.2-astra",
        }

    monkeypatch.setattr(orch.agy, "run_warm_turn", fake_agy)
    monkeypatch.setattr(orch.agy, "run_turn", fake_agy)
    monkeypatch.setattr(orch.agy, "run_acp_turn", fake_agy)
    monkeypatch.setattr(orch.codex, "run_turn", fake_codex)

    try:
        room = log.create_room(
            title="DeferredDiscuss",
            workspace_path=str(ws),
            seat_configs=_two_seat_configs(),
            default_access_mode="full-access",
            auto_mode="complete",
            auto_max_rounds=5,
        )
        rid = room["room_id"]
        res_box: Dict[str, Any] = {}
        t = threading.Thread(
            target=lambda: res_box.update(orch.send_message(SendRequest(room_id=rid, prompt="Discuss blocker", wait_seconds=15))),
            daemon=True,
        )
        t.start()
        assert codex_entered.wait(timeout=5.0)
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if any((e.get("metadata") or {}).get("reason_code") == "waiting_inflight" for e in log.list_events(rid, limit=20)):
                break
            time.sleep(0.03)
        release_codex.set()
        t.join(timeout=10.0)
        assert not t.is_alive()
        assert res_box["autopilot"]["stop_reason"] == "quorum_done"
        evs = log.list_events(rid, limit=40)
        assert any((e.get("metadata") or {}).get("reason_code") == "blocker_discuss" for e in evs)
        assert len([e for e in evs if e["kind"] == "critique"]) == 2
    finally:
        release_codex.set()
        orch.close()
        log.close()


def test_ver9_auto_mode_off_mid_run_still_evaluates_the_running_round(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """VER-9, decision E-7: `auto_mode="off"` mid-run ends the rolling session after its running round, which is
    still evaluated like in the synchronous loop: @agy's early `done` waits for @codex, and the round's terminal
    `quorum_done` note appears; no further round starts. (Before E-7 the rolling loop drained silently.)"""
    ws = tmp_path / "ws"
    ws.mkdir()
    log = EventLog(tmp_path / "concile.db")
    orch = ConcileOrchestrator(log)
    orch.autopilot.rolling_grace_s = 0.05

    codex_entered = threading.Event()
    release_codex = threading.Event()

    def fake_agy(prompt: str, **kw: Any) -> Dict[str, Any]:
        assert codex_entered.wait(timeout=5.0)
        time.sleep(0.08)
        return {
            "response": 'AGY done.\n[CONCILE_STATUS status=done reason="done"]',
            "thread_id": "a-v9",
            "transport": "agy_acp_stdio",
            "model": "gemini-4-neon",
        }

    def fake_codex(prompt: str, **kw: Any) -> Dict[str, Any]:
        codex_entered.set()
        assert release_codex.wait(timeout=10.0)
        return {
            "response": 'Codex done.\n[CONCILE_STATUS status=done reason="done"]',
            "thread_id": "x-v9",
            "transport": "codex_mock",
            "model": "gpt-6.2-astra",
        }

    monkeypatch.setattr(orch.agy, "run_warm_turn", fake_agy)
    monkeypatch.setattr(orch.agy, "run_turn", fake_agy)
    monkeypatch.setattr(orch.agy, "run_acp_turn", fake_agy)
    monkeypatch.setattr(orch.codex, "run_turn", fake_codex)

    try:
        room = log.create_room(
            title="AutoOffMidRun",
            workspace_path=str(ws),
            seat_configs=_two_seat_configs(),
            default_access_mode="full-access",
            auto_mode="complete",
            auto_max_rounds=5,
        )
        rid = room["room_id"]
        res_box: Dict[str, Any] = {}
        t = threading.Thread(
            target=lambda: res_box.update(orch.send_message(SendRequest(room_id=rid, prompt="Start then turn off", wait_seconds=15))),
            daemon=True,
        )
        t.start()
        assert codex_entered.wait(timeout=5.0)
        log.ensure_room(room_id=rid, auto_mode="off")
        time.sleep(0.2)
        release_codex.set()
        t.join(timeout=10.0)
        assert not t.is_alive()
        assert res_box["autopilot"]["stop_reason"] == "quorum_done"
        assert res_box["autopilot"]["rounds"] == 1
        evs = log.list_events(rid, limit=30)
        ap_codes = [
            (e.get("metadata") or {}).get("reason_code") for e in evs
            if e.get("kind") == "system_note" and (e.get("metadata") or {}).get("autopilot")
        ]
        assert ap_codes and ap_codes[-1] == "quorum_done", ap_codes
        assert set(ap_codes[:-1]) <= {"waiting_inflight"}, ap_codes
    finally:
        release_codex.set()
        orch.close()
        log.close()


def test_bonus_checkpoint_seat_bumps_live_version_and_ux7_plural_i18n(tmp_path: Path) -> None:
    """UX-1 bonus + UX-7: `SeatCoalescer.checkpoint_seat` invalidates the overlay cache; EN/DE strings are number-neutral."""
    log = EventLog(tmp_path / "concile.db")
    try:
        room = log.create_room(
            title="OverlayVersion",
            workspace_path=str(tmp_path),
            seat_configs=_two_seat_configs(),
            default_access_mode="full-access",
        )
        run = log.create_run(
            room_id=room["room_id"],
            round_id="rnd_ov1",
            mode="chat",
            prompt_preview="test",
            seat_configs=_two_seat_configs(),
        )
        rid = run["run_id"]
        log.coalescer.update_seat(rid, "antigravity", {"status": "error", "error": "boom", "partial_text": "partial"})
        snap1 = log.get_run(rid)
        assert not snap1["seat_states"]["antigravity"].get("partial_event_id")
        eid = log.coalescer.checkpoint_seat(rid, "antigravity")
        assert eid
        snap2 = log.get_run(rid)
        assert snap2["seat_states"]["antigravity"].get("partial_event_id") == eid
    finally:
        log.close()

    # UX-7: Number-neutral phrasing for 2+ busy / late seats in EN & DE
    for loc in ("en", "de", "zh-TW"):
        dec_roll = evaluate_autopilot_round(
            auto_mode="complete",
            round_num=1,
            max_rounds=6,
            results=[{"handle": "antigravity", "ok": True, "text": '[CONCILE_STATUS status=continue reason="next step"]'}],
            enabled_handles=["antigravity", "codex", "carbon"],
            in_flight_handles=["codex", "carbon"],
            done_seats=set(),
            dissent={"detected": False, "notes": []},
            workspace_changed=True,
            no_progress_streak=0,
            phase="chat",
            locale=loc,
        )
        assert "is still running" not in dec_roll["reason_text"]
        assert "noch läuft" not in dec_roll["reason_text"]


def test_bf1_serial_writers_toggle_between_eval_and_nested_send_never_drops_wave2(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """BF-1: Flipping `serial_writers=True` in the window between coordinator `live_room` read and nested `send_message` must NOT drop Wave 2 results."""
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "seed.txt").write_text("seed\n", encoding="utf-8")
    log = EventLog(tmp_path / "concile.db")
    orch = ConcileOrchestrator(log)
    orch.autopilot.rolling_grace_s = 0.05
    toggled = [False]
    agy_n = [0]
    codex_n = [0]

    def fake_agy(prompt: str, **kw: Any) -> Dict[str, Any]:
        agy_n[0] += 1
        if agy_n[0] == 1:
            (ws / "bf1_a1.txt").write_text("1\n", encoding="utf-8")
            return {
                "response": 'AGY R1.\n[CONCILE_STATUS status=continue reason="step 2"]',
                "thread_id": "a-bf1",
                "transport": "agy_acp_stdio",
                "model": "gemini-4-neon",
            }
        (ws / "bf1_a2.txt").write_text("2\n", encoding="utf-8")
        return {
            "response": 'AGY R2 done.\n[CONCILE_STATUS status=done reason="finished"]',
            "thread_id": "a-bf1",
            "transport": "agy_acp_stdio",
            "model": "gemini-4-neon",
        }

    def fake_codex(prompt: str, **kw: Any) -> Dict[str, Any]:
        codex_n[0] += 1
        if codex_n[0] == 1:
            (ws / "bf1_c1.txt").write_text("1\n", encoding="utf-8")
            return {
                "response": 'Codex R1.\n[CONCILE_STATUS status=continue reason="step 2"]',
                "thread_id": "c-bf1",
                "transport": "codex_mock",
                "model": "gpt-6.2-astra",
            }
        (ws / "bf1_c2.txt").write_text("2\n", encoding="utf-8")
        return {
            "response": 'Codex R2 done.\n[CONCILE_STATUS status=done reason="finished"]',
            "thread_id": "c-bf1",
            "transport": "codex_mock",
            "model": "gpt-6.2-astra",
        }

    monkeypatch.setattr(orch.agy, "run_acp_turn", fake_agy)
    monkeypatch.setattr(orch.codex, "run_turn", fake_codex)
    try:
        room = log.create_room(
            title="BF1RaceWindow",
            workspace_path=str(ws),
            seat_configs=_two_seat_configs(),
            default_access_mode="full-access",
            auto_mode="complete",
            auto_max_rounds=5,
            serial_writers=False,
        )
        rid = room["room_id"]
        orig_append = log.append_event

        def hook_append(*args: Any, **kwargs: Any) -> Any:
            res = orig_append(*args, **kwargs)
            meta = kwargs.get("metadata") or {}
            # Flip `serial_writers=True` right after coordinator emitted Round 2 transition note
            # and BEFORE nested `send_message` re-reads `room` from SQLite!
            if not toggled[0] and meta.get("autopilot") and meta.get("round") == 2:
                toggled[0] = True
                log.ensure_room(room_id=rid, serial_writers=True)
            return res

        monkeypatch.setattr(log, "append_event", hook_append)
        out = orch.send_message(SendRequest(room_id=rid, prompt="Trigger BF-1 toggle window", wait_seconds=15))
        assert toggled[0] is True
        assert agy_n[0] == 2 and codex_n[0] == 2
        assert out["autopilot"]["stop_reason"] == "quorum_done"
        assert log.list_active_runs(room_id=rid) == []
    finally:
        orch.close()
        log.close()


def test_bf2_mid_run_serial_writers_drain_prose_only_never_triggers_false_round1_stagnation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """BF-2: Prose-only Batch 1 draining after mid-run `serial_writers=True` toggle must NOT double-count `no_progress_streak` into Round-1 stagnation."""
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "seed.txt").write_text("seed\n", encoding="utf-8")
    log = EventLog(tmp_path / "concile.db")
    orch = ConcileOrchestrator(log)
    orch.autopilot.rolling_grace_s = 0.05

    carbon_entered = threading.Event()
    release_carbon = threading.Event()
    agy_n = [0]
    codex_n = [0]
    carbon_n = [0]

    def fake_agy(prompt: str, **kw: Any) -> Dict[str, Any]:
        is_carbon = str(kw.get("run_key") or "").endswith(":carbon")
        if is_carbon:
            carbon_n[0] += 1
            if carbon_n[0] == 1:
                carbon_entered.set()
                release_carbon.wait(timeout=10.0)
                return {
                    "response": 'Carbon R1 analysis.\n[CONCILE_STATUS status=continue reason="analyzing"]',
                    "thread_id": "k-bf2",
                    "transport": "agy_acp_stdio",
                    "model": "gemini-4-carbon",
                }
            (ws / "bf2_k2.txt").write_text("done\n", encoding="utf-8")
            return {
                "response": 'Carbon R2 done.\n[CONCILE_STATUS status=done reason="done"]',
                "thread_id": "k-bf2",
                "transport": "agy_acp_stdio",
                "model": "gemini-4-carbon",
            }
        agy_n[0] += 1
        if agy_n[0] == 1:
            return {
                "response": 'AGY R1 analysis.\n[CONCILE_STATUS status=continue reason="analyzing"]',
                "thread_id": "a-bf2",
                "transport": "agy_acp_stdio",
                "model": "gemini-4-neon",
            }
        (ws / "bf2_a2.txt").write_text("done\n", encoding="utf-8")
        return {
            "response": 'AGY R2 done.\n[CONCILE_STATUS status=done reason="done"]',
            "thread_id": "a-bf2",
            "transport": "agy_acp_stdio",
            "model": "gemini-4-neon",
        }

    def fake_codex(prompt: str, **kw: Any) -> Dict[str, Any]:
        codex_n[0] += 1
        if codex_n[0] == 1:
            return {
                "response": 'Codex R1 analysis.\n[CONCILE_STATUS status=continue reason="analyzing"]',
                "thread_id": "c-bf2",
                "transport": "codex_mock",
                "model": "gpt-6.2-astra",
            }
        (ws / "bf2_c2.txt").write_text("done\n", encoding="utf-8")
        return {
            "response": 'Codex R2 done.\n[CONCILE_STATUS status=done reason="done"]',
            "thread_id": "c-bf2",
            "transport": "codex_mock",
            "model": "gpt-6.2-astra",
        }

    monkeypatch.setattr(orch.agy, "run_acp_turn", fake_agy)
    monkeypatch.setattr(orch.codex, "run_turn", fake_codex)
    try:
        room = log.create_room(
            title="BF2ProseDrain",
            workspace_path=str(ws),
            seat_configs=_three_seat_configs(),
            default_access_mode="full-access",
            auto_mode="complete",
            auto_max_rounds=5,
            serial_writers=False,
        )
        rid = room["room_id"]
        res_box: Dict[str, Any] = {}
        t = threading.Thread(
            target=lambda: res_box.update(orch.send_message(SendRequest(room_id=rid, prompt="Analyze first", wait_seconds=15))),
            daemon=True,
        )
        t.start()
        assert carbon_entered.wait(timeout=5.0)
        log.ensure_room(room_id=rid, serial_writers=True)
        # Allow AGY + Codex prose-only Batch 1 to finish and hit the serial drain path BEFORE releasing carbon.
        time.sleep(0.25)
        release_carbon.set()
        t.join(timeout=15.0)
        assert not t.is_alive()
        assert res_box["autopilot"]["stop_reason"] == "quorum_done", f"Unexpected stop_reason: {res_box['autopilot']}"
        assert agy_n[0] >= 2 and codex_n[0] >= 2 and carbon_n[0] >= 2
    finally:
        release_carbon.set()
        orch.close()
        log.close()


def test_bf3_single_writer_plus_active_ro_peer_keeps_exclusive_workspace_lease_on_round2(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """BF-3: A slow read-only seat active in `_active_seats` MUST NOT cause the sole writer to skip its exclusive workspace lease on Round 2+."""
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "seed.txt").write_text("seed\n", encoding="utf-8")
    log = EventLog(tmp_path / "concile.db")
    orch = ConcileOrchestrator(log)
    orch.autopilot.rolling_grace_s = 0.05

    ro_entered = threading.Event()
    release_ro = threading.Event()
    codex_r2_entered = threading.Event()
    codex_r2_ws_leased: List[bool] = []
    codex_n = [0]

    def fake_agy(prompt: str, **kw: Any) -> Dict[str, Any]:
        ro_entered.set()
        release_ro.wait(timeout=10.0)
        return {
            "response": 'RO review done.\n[CONCILE_STATUS status=done reason="reviewed"]',
            "thread_id": "a-bf3",
            "transport": "agy_acp_stdio",
            "model": "gemini-4-neon",
        }

    def fake_codex(prompt: str, **kw: Any) -> Dict[str, Any]:
        codex_n[0] += 1
        if codex_n[0] == 1:
            assert ro_entered.wait(timeout=5.0)
            (ws / "bf3_1.txt").write_text("1\n", encoding="utf-8")
            return {
                "response": 'Writer R1.\n[CONCILE_STATUS status=continue reason="next edit"]',
                "thread_id": "c-bf3",
                "transport": "codex_mock",
                "model": "gpt-6.2-astra",
            }
        # Round 2 runs while RO peer `@antigravity` is STILL active in `_active_seats`!
        leases = [
            lease for lease in orch.ledger.list_leases(room_id=kw.get("room_id"))
            if lease["lease_key"].startswith("workspace:")
        ]
        codex_r2_ws_leased.append(bool(leases))
        codex_r2_entered.set()
        (ws / "bf3_2.txt").write_text("2\n", encoding="utf-8")
        return {
            "response": 'Writer R2 done.\n[CONCILE_STATUS status=done reason="done"]',
            "thread_id": "c-bf3",
            "transport": "codex_mock",
            "model": "gpt-6.2-astra",
        }

    monkeypatch.setattr(orch.agy, "run_acp_turn", fake_agy)
    monkeypatch.setattr(orch.codex, "run_turn", fake_codex)
    try:
        seats = [
            {"handle": "antigravity", "provider": "antigravity", "access_mode": "read-only", "enabled": True},
            {"handle": "codex", "provider": "codex", "access_mode": "full-access", "enabled": True},
        ]
        room = log.create_room(
            title="BF3ActiveRO",
            workspace_path=str(ws),
            seat_configs=seats,
            default_access_mode="full-access",
            auto_mode="complete",
            auto_max_rounds=5,
            serial_writers=False,
        )
        rid = room["room_id"]
        res_box: Dict[str, Any] = {}
        t = threading.Thread(
            target=lambda: res_box.update(orch.send_message(SendRequest(room_id=rid, prompt="Write while RO reads", wait_seconds=15))),
            daemon=True,
        )
        t.start()
        assert codex_r2_entered.wait(timeout=8.0)
        release_ro.set()
        t.join(timeout=15.0)
        assert not t.is_alive()
        assert codex_r2_ws_leased and all(codex_r2_ws_leased), f"Sole writer MUST hold exclusive workspace lease on Round 2+ even while RO peer is active: {codex_r2_ws_leased}"
        assert res_box["autopilot"]["stop_reason"] == "quorum_done"
    finally:
        release_ro.set()
        orch.close()
        log.close()


def test_bf4_newly_arrived_after_batch1_workspace_edit_preserves_progress_without_false_stagnation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """BF-4: If Batch 1 writes a workspace file (absorbing diff into `ap_prev_anchors`) and a background seat arrives during `evaluate_autopilot_round` (`newly_arrived=True`), Batch 2 MUST preserve `deferred_ws_changed=True` and NOT hit false stagnation."""
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "seed.txt").write_text("seed\n", encoding="utf-8")
    log = EventLog(tmp_path / "concile.db")
    orch = ConcileOrchestrator(log)
    orch.autopilot.rolling_grace_s = 0.05

    carbon_r2_entered = threading.Event()
    release_carbon_r2 = threading.Event()
    carbon_r2_finished = threading.Event()
    injected_race = [False]
    batch2_eval_observed: List[Dict[str, Any]] = []
    agy_n = [0]
    carbon_n = [0]

    def fake_agy(prompt: str, **kw: Any) -> Dict[str, Any]:
        is_carbon = str(kw.get("run_key") or "").endswith(":carbon")
        if is_carbon:
            carbon_n[0] += 1
            if carbon_n[0] == 1:
                # Round 1: prose-only so no_progress_streak becomes 1
                return {
                    "response": 'Carbon R1 plan.\n[CONCILE_STATUS status=continue reason="ok"]',
                    "thread_id": "k-bf4",
                    "transport": "agy_acp_stdio",
                    "model": "gemini-4-carbon",
                }
            if carbon_n[0] == 2:
                carbon_r2_entered.set()
                release_carbon_r2.wait(timeout=10.0)
                return {
                    "response": 'Carbon R2 prose check.\n[CONCILE_STATUS status=continue reason="ok"]',
                    "thread_id": "k-bf4",
                    "transport": "agy_acp_stdio",
                    "model": "gemini-4-carbon",
                }
            if carbon_n[0] == 3:
                # Round 3 prose-only: would trigger `1 -> 2` false stagnation if Batch 2 lost `deferred_ws_changed`!
                return {
                    "response": 'Carbon R3 prose review.\n[CONCILE_STATUS status=continue reason="ok"]',
                    "thread_id": "k-bf4",
                    "transport": "agy_acp_stdio",
                    "model": "gemini-4-carbon",
                }
            return {
                "response": 'Carbon R4 done.\n[CONCILE_STATUS status=done reason="done"]',
                "thread_id": "k-bf4",
                "transport": "agy_acp_stdio",
                "model": "gemini-4-carbon",
            }
        agy_n[0] += 1
        if agy_n[0] == 1:
            return {
                "response": 'AGY R1 plan.\n[CONCILE_STATUS status=continue reason="ok"]',
                "thread_id": "a-bf4",
                "transport": "agy_acp_stdio",
                "model": "gemini-4-neon",
            }
        if agy_n[0] == 2:
            assert carbon_r2_entered.wait(timeout=5.0)
            # Batch 1 in Round 2 writes a real file!
            (ws / "bf4_edit.txt").write_text("real workspace progress\n", encoding="utf-8")
            return {
                "response": 'AGY R2 edited file.\n[CONCILE_STATUS status=continue reason="ok"]',
                "thread_id": "a-bf4",
                "transport": "agy_acp_stdio",
                "model": "gemini-4-neon",
            }
        if agy_n[0] == 3:
            return {
                "response": 'AGY R3 prose review.\n[CONCILE_STATUS status=continue reason="ok"]',
                "thread_id": "a-bf4",
                "transport": "agy_acp_stdio",
                "model": "gemini-4-neon",
            }
        return {
            "response": 'AGY R4 done.\n[CONCILE_STATUS status=done reason="done"]',
            "thread_id": "a-bf4",
            "transport": "agy_acp_stdio",
            "model": "gemini-4-neon",
        }

    orig_eval = coordinator_mod.evaluate_autopilot_round

    def hooked_eval(*args: Any, **kwargs: Any) -> Dict[str, Any]:
        dec = orig_eval(*args, **kwargs)
        # On Round 2 Batch 1 (`antigravity` edited file while `carbon` was in-flight and `no_progress_streak` was 1):
        # release `carbon` right inside `evaluate_autopilot_round` to trigger `newly_arrived=True`!
        if (
            not injected_race[0]
            and kwargs.get("round_num") == 2
            and kwargs.get("workspace_changed") is True
            and list(kwargs.get("in_flight_handles") or ()) == ["carbon"]
        ):
            injected_race[0] = True
            release_carbon_r2.set()
            # Wait briefly so carbon's result actually lands in `completed_queue` before `newly_arrived` check!
            time.sleep(0.15)
            carbon_r2_finished.set()
        elif injected_race[0] and kwargs.get("round_num") == 2 and not list(kwargs.get("in_flight_handles") or ()):
            batch2_eval_observed.append({
                "workspace_changed": kwargs.get("workspace_changed"),
                "no_progress_streak_out": dec.get("no_progress_streak"),
            })
        return dec

    monkeypatch.setattr(orch.agy, "run_acp_turn", fake_agy)
    monkeypatch.setattr(coordinator_mod, "evaluate_autopilot_round", hooked_eval)
    try:
        seats = [
            {"handle": "antigravity", "provider": "antigravity", "access_mode": "full-access", "enabled": True},
            {"handle": "carbon", "provider": "antigravity", "access_mode": "full-access", "enabled": True},
        ]
        room = log.create_room(
            title="BF4DeferredProgress",
            workspace_path=str(ws),
            seat_configs=seats,
            default_access_mode="full-access",
            auto_mode="complete",
            auto_max_rounds=6,
        )
        rid = room["room_id"]
        out = orch.send_message(SendRequest(room_id=rid, prompt="Edit after prose round", wait_seconds=15))
        assert injected_race[0] is True
        assert batch2_eval_observed == [{"workspace_changed": True, "no_progress_streak_out": 0}], (
            f"Batch 2 after newly_arrived MUST observe deferred workspace_changed=True and reset streak to 0: {batch2_eval_observed}"
        )
        assert out["autopilot"]["stop_reason"] == "quorum_done", f"False stagnation triggered: {out['autopilot']}"
        assert agy_n[0] == 4 and carbon_n[0] == 4
    finally:
        release_carbon_r2.set()
        orch.close()
        log.close()


def test_bf4_wait_inflight_preserves_deferred_ws_changed_without_false_stagnation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """BF-4 (`wait_inflight` path): Batch 1 writes a workspace file + emits `status=done` (`wait_inflight` keeps `no_progress_streak=1`); Batch 2 prose-only `continue` MUST see `deferred_ws_changed=True` and NOT hit false `1 -> 2` stagnation."""
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "seed.txt").write_text("seed\n", encoding="utf-8")
    log = EventLog(tmp_path / "concile.db")
    orch = ConcileOrchestrator(log)
    orch.autopilot.rolling_grace_s = 0.05

    carbon_r2_entered = threading.Event()
    release_carbon_r2 = threading.Event()
    agy_n = [0]
    carbon_n = [0]

    def fake_agy(prompt: str, **kw: Any) -> Dict[str, Any]:
        is_carbon = str(kw.get("run_key") or "").endswith(":carbon")
        if is_carbon:
            carbon_n[0] += 1
            if carbon_n[0] == 1:
                return {
                    "response": 'Carbon R1 prose.\n[CONCILE_STATUS status=continue reason="ok"]',
                    "thread_id": "k-bf4w",
                    "transport": "agy_acp_stdio",
                    "model": "gemini-4-carbon",
                }
            if carbon_n[0] == 2:
                carbon_r2_entered.set()
                release_carbon_r2.wait(timeout=10.0)
                # Prose-only continue after AGY hit wait_inflight with a file edit:
                # without deferred_ws_changed, streak jumps 1 -> 2 => false stagnation!
                return {
                    "response": 'Carbon R2 needs follow-up.\n[CONCILE_STATUS status=continue reason="ok"]',
                    "thread_id": "k-bf4w",
                    "transport": "agy_acp_stdio",
                    "model": "gemini-4-carbon",
                }
            return {
                "response": 'Carbon R3 done.\n[CONCILE_STATUS status=done reason="done"]',
                "thread_id": "k-bf4w",
                "transport": "agy_acp_stdio",
                "model": "gemini-4-carbon",
            }
        agy_n[0] += 1
        if agy_n[0] == 1:
            return {
                "response": 'AGY R1 prose.\n[CONCILE_STATUS status=continue reason="ok"]',
                "thread_id": "a-bf4w",
                "transport": "agy_acp_stdio",
                "model": "gemini-4-neon",
            }
        assert carbon_r2_entered.wait(timeout=5.0)
        (ws / "bf4_wait_edit.txt").write_text("file edit before wait_inflight\n", encoding="utf-8")
        return {
            "response": 'AGY R2 edited file and done.\n[CONCILE_STATUS status=done reason="done"]',
            "thread_id": "a-bf4w",
            "transport": "agy_acp_stdio",
            "model": "gemini-4-neon",
        }

    monkeypatch.setattr(orch.agy, "run_acp_turn", fake_agy)
    try:
        seats = [
            {"handle": "antigravity", "provider": "antigravity", "access_mode": "full-access", "enabled": True},
            {"handle": "carbon", "provider": "antigravity", "access_mode": "full-access", "enabled": True},
        ]
        room = log.create_room(
            title="BF4WaitInflight",
            workspace_path=str(ws),
            seat_configs=seats,
            default_access_mode="full-access",
            auto_mode="complete",
            auto_max_rounds=5,
        )
        rid = room["room_id"]
        res_box: Dict[str, Any] = {}
        t = threading.Thread(
            target=lambda: res_box.update(orch.send_message(SendRequest(room_id=rid, prompt="Wait inflight progress", wait_seconds=15))),
            daemon=True,
        )
        t.start()
        assert carbon_r2_entered.wait(timeout=5.0)
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if any((e.get("metadata") or {}).get("reason_code") == "waiting_inflight" for e in log.list_events(rid, limit=30)):
                break
            time.sleep(0.03)
        release_carbon_r2.set()
        t.join(timeout=15.0)
        assert not t.is_alive()
        assert res_box["autopilot"]["stop_reason"] == "quorum_done", f"False stagnation after wait_inflight: {res_box['autopilot']}"
        assert carbon_n[0] == 3
    finally:
        release_carbon_r2.set()
        orch.close()
        log.close()


def test_bf5_cross_process_cancel_watcher_cancels_sibling_wave_as_cancelled_not_interrupted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """BF-5: Cross-process `log.request_cancel(rid, run_id=wave2_rid)` picked up by `_cancel_watch_loop` -> `_cancel_local` MUST persist `request_cancel` for Wave 1 BEFORE setting Wave 1's cancel event so polling seats record `cancelled` (never `interrupted`)."""
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "seed.txt").write_text("seed\n", encoding="utf-8")
    log = EventLog(tmp_path / "concile.db")
    orch = ConcileOrchestrator(log)
    orch.autopilot.rolling_grace_s = 0.05

    wave1_codex_entered = threading.Event()
    wave2_agy_entered = threading.Event()
    db_flagged_at_cancel_observe: List[bool] = []
    agy_n = [0]

    def fake_agy(prompt: str, **kw: Any) -> Dict[str, Any]:
        agy_n[0] += 1
        if agy_n[0] == 1:
            assert wave1_codex_entered.wait(timeout=5.0)
            (ws / "bf5_1.txt").write_text("1\n", encoding="utf-8")
            return {
                "response": 'AGY R1.\n[CONCILE_STATUS status=continue reason="rolling into wave 2"]',
                "thread_id": "a-bf5",
                "transport": "agy_acp_stdio",
                "model": "gemini-4-neon",
            }
        wave2_agy_entered.set()
        for _ in range(200):
            if orch.runs.cancelled_runs:
                raise TurnCancelledError("wave2 cancelled")
            time.sleep(0.02)
        return {"response": "unreachable", "thread_id": "a-bf5", "transport": "agy_acp_stdio", "model": "gemini-4-neon"}

    def fake_codex(prompt: str, **kw: Any) -> Dict[str, Any]:
        # Codex `run_turn` receives `cancellation_requested` callable pointing directly to `_is_seat_cancelled`!
        cancel_cb = kw.get("cancellation_requested")
        wave1_codex_entered.set()
        for _ in range(400):
            if callable(cancel_cb) and cancel_cb():
                # Immediately verify SQLite ALREADY persisted `cancel_requested == 1` for Wave 1!
                run_id_w1 = str(kw.get("run_id") or "")
                flagged = log.cancel_requested_runs([run_id_w1]) if run_id_w1 else []
                db_flagged_at_cancel_observe.append(bool(flagged and flagged[0].get("cancel_all")))
                raise TurnCancelledError("wave1 polling seat cancelled")
            time.sleep(0.01)
        return {"response": "unreachable", "thread_id": "c-bf5", "transport": "codex_mock", "model": "gpt-6.2-astra"}

    monkeypatch.setattr(orch.agy, "run_acp_turn", fake_agy)
    monkeypatch.setattr(orch.codex, "run_turn", fake_codex)
    try:
        room = log.create_room(
            title="BF5CrossProc",
            workspace_path=str(ws),
            seat_configs=_two_seat_configs(),
            default_access_mode="full-access",
            auto_mode="complete",
            auto_max_rounds=5,
        )
        rid = room["room_id"]
        res_box: Dict[str, Any] = {}
        t = threading.Thread(
            target=lambda: res_box.update(orch.send_message(SendRequest(room_id=rid, prompt="Start cross-process cancel test", wait_seconds=15))),
            daemon=True,
        )
        t.start()
        assert wave2_agy_entered.wait(timeout=8.0)

        active = log.list_active_runs(room_id=rid)
        assert len(active) == 2
        # Active runs are newest-first from `list_active_runs` (or match by seat_states)
        wave1_rid = next(r["run_id"] for r in active if "codex" in (r.get("seat_states") or {}))
        wave2_rid = next(r["run_id"] for r in active if r["run_id"] != wave1_rid)

        # Simulate ANOTHER process writing ONLY `wave2_rid` cancel into SQLite (picked up by `_cancel_watch_loop`)!
        log.request_cancel(rid, run_id=wave2_rid)

        t.join(timeout=15.0)
        assert not t.is_alive()
        assert db_flagged_at_cancel_observe == [True], "SQLite cancel_requested MUST commit for Wave 1 BEFORE Wave 1 cancel_ev fires"
        w1_row = log.get_run(wave1_rid)
        assert w1_row is not None
        assert w1_row["seat_states"]["codex"]["status"] == "cancelled", f"Expected cancelled, got: {w1_row['seat_states']['codex']}"
        assert res_box["autopilot"]["stop_reason"] == "user_stop"
    finally:
        orch.close()
        log.close()


def test_bf6_done_to_peer_deferred_handoff_survives_12plus_events_and_sync_auto_off_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """BF-6 (6b + 6c): Explicit `status=done to=@carbon reason=...` deferred handoff reaches `@carbon` via `next_prompt_override` even when >12 events intervene, AND non-rolling `serial_writers=True` mid-run `auto_mode='off'` reports `stop_reason='auto_off'`."""
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "seed.txt").write_text("seed\n", encoding="utf-8")
    log = EventLog(tmp_path / "concile.db")
    orch = ConcileOrchestrator(log)
    orch.autopilot.rolling_grace_s = 0.05

    carbon_entered = threading.Event()
    release_carbon = threading.Event()
    carbon_prompts: List[str] = []
    agy_n = [0]

    def fake_agy(prompt: str, **kw: Any) -> Dict[str, Any]:
        is_carbon = str(kw.get("run_key") or "").endswith(":carbon")
        if is_carbon:
            carbon_prompts.append(prompt)
            if len(carbon_prompts) == 1:
                carbon_entered.set()
                release_carbon.wait(timeout=10.0)
                return {
                    "response": 'Carbon R1 done.\n[CONCILE_STATUS status=done reason="r1 finished"]',
                    "thread_id": "k-bf6",
                    "transport": "agy_acp_stdio",
                    "model": "gemini-4-carbon",
                }
            return {
                "response": 'Carbon verified artifact.\n[CONCILE_STATUS status=done reason="verified"]',
                "thread_id": "k-bf6",
                "transport": "agy_acp_stdio",
                "model": "gemini-4-carbon",
            }
        agy_n[0] += 1
        assert carbon_entered.wait(timeout=5.0)
        (ws / "bf6_artifact.txt").write_text("ok\n", encoding="utf-8")
        # Explicit `status=done` with `to=@carbon` + specific reason!
        return {
            "response": 'Built artifact.\n[CONCILE_STATUS status=done to=@carbon reason="check bf6_artifact on gpu"]',
            "thread_id": "a-bf6",
            "transport": "agy_acp_stdio",
            "model": "gemini-4-neon",
        }

    monkeypatch.setattr(orch.agy, "run_acp_turn", fake_agy)
    try:
        seats = [
            {"handle": "antigravity", "provider": "antigravity", "access_mode": "full-access", "enabled": True},
            {"handle": "carbon", "provider": "antigravity", "access_mode": "full-access", "enabled": True},
        ]
        room = log.create_room(
            title="BF6DoneHandoff",
            workspace_path=str(ws),
            seat_configs=seats,
            default_access_mode="full-access",
            auto_mode="complete",
            auto_max_rounds=5,
        )
        rid = room["room_id"]
        res_box: Dict[str, Any] = {}
        t = threading.Thread(
            target=lambda: res_box.update(orch.send_message(SendRequest(room_id=rid, prompt="Build and hand off", wait_seconds=15))),
            daemon=True,
        )
        t.start()
        assert carbon_entered.wait(timeout=5.0)
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if any((e.get("metadata") or {}).get("reason_code") == "waiting_inflight" for e in log.list_events(rid, limit=30)):
                break
            time.sleep(0.03)
        # Flood >12 intervening events so raw 12-event incremental history window alone cannot surface the original proposal!
        for i in range(15):
            log.append_event(rid, author_seat="user", kind="system_note", content=f"Intervening note {i}")
        release_carbon.set()
        t.join(timeout=15.0)
        assert not t.is_alive()
        assert res_box["autopilot"]["stop_reason"] == "quorum_done"
        assert len(carbon_prompts) == 2
        assert "Deferred peer handoff" in carbon_prompts[1]
        assert "check bf6_artifact on gpu" in carbon_prompts[1]

        # Part 2 (BF-6c): Non-rolling (`serial_writers=True`) mid-run `auto_mode="off"` reports `stop_reason == "auto_off"`.
        sync_room = log.create_room(
            title="BF6SyncAutoOff",
            workspace_path=str(ws),
            seat_configs=_two_seat_configs(),
            default_access_mode="full-access",
            auto_mode="complete",
            auto_max_rounds=5,
            serial_writers=True,
        )
        srid = sync_room["room_id"]

        def fake_sync_agy(prompt: str, **kw: Any) -> Dict[str, Any]:
            log.ensure_room(room_id=srid, auto_mode="off")
            return {
                "response": 'Sync AGY.\n[CONCILE_STATUS status=continue reason="need more"]',
                "thread_id": "sa-bf6",
                "transport": "agy_acp_stdio",
                "model": "gemini-4-neon",
            }

        def fake_sync_codex(prompt: str, **kw: Any) -> Dict[str, Any]:
            return {
                "response": 'Sync Codex.\n[CONCILE_STATUS status=continue reason="need more"]',
                "thread_id": "sc-bf6",
                "transport": "codex_mock",
                "model": "gpt-6.2-astra",
            }

        monkeypatch.setattr(orch.agy, "run_acp_turn", fake_sync_agy)
        monkeypatch.setattr(orch.codex, "run_turn", fake_sync_codex)
        sync_out = orch.send_message(SendRequest(room_id=srid, prompt="Sync turn off mid-run", wait_seconds=15))
        assert sync_out["autopilot"]["stop_reason"] == "auto_off"

        # Also verify `stop_room_run` returns `stopped_run_ids` (UX-5 backend contract).
        stop_empty = orch.stop_room_run(srid)
        assert stop_empty["stopped_run_ids"] == []
    finally:
        release_carbon.set()
        orch.close()
        log.close()


# ---------------------------------------------------------------------------
# 3. UI DOM Regression Tests (`live_zone.ts` dedup + `transcript.ts` split late arrival)
# ---------------------------------------------------------------------------


def test_rolling_ui_live_zone_dedup_and_split_late_arrival_chronology() -> None:
    node = shutil.which("node")
    repo_root = Path(__file__).resolve().parents[1]
    esbuild_bin = repo_root / "ui" / "node_modules" / "esbuild"
    if not node or not esbuild_bin.exists():
        pytest.skip("node/esbuild not installed in this environment")

    script = r"""
import esbuild from 'esbuild';
import assert from 'node:assert/strict';

const built = await esbuild.build({
  stdin: {
    contents: `
      export { reconcileLiveZone } from './src/live_zone.ts';
      export { appendCommittedEvents, resetHistoryDOM, syncAutopilotPauseCards } from './src/transcript.ts';
      export { D, H, S, ST, store, pruneStoppingRoom, registerUiHooks } from './src/state.ts';
      export { isSeatHandleLocked } from './src/utils.ts';
    `,
    resolveDir: process.cwd(),
    loader: 'ts',
  },
  bundle: true,
  format: 'esm',
  platform: 'node',
  write: false,
});

// Minimal fake DOM sufficient for live_zone + transcript unit assertions
class FakeClassList {
  constructor(el) { this.el = el; this.set = new Set(); }
  _sync() { this.el._className = Array.from(this.set).join(' '); }
  add(...cs) { for (const c of cs) if (c) this.set.add(c); this._sync(); }
  remove(...cs) { for (const c of cs) this.set.delete(c); this._sync(); }
  toggle(c, force) {
    if (force === undefined) { if (this.set.has(c)) this.set.delete(c); else this.set.add(c); }
    else if (force) this.set.add(c); else this.set.delete(c);
    this._sync();
  }
  contains(c) { return this.set.has(c); }
}

class FakeEl {
  constructor(tag) {
    this.tagName = tag.toUpperCase();
    this.children = [];
    this.parentNode = null;
    this.dataset = {};
    this.style = {};
    this._className = '';
    this.classList = new FakeClassList(this);
    this._textContent = '';
    this._innerHTML = '';
    this.listeners = {};
    this.disabled = false;
    this.title = '';
    this.value = '';
    this.scrollHeight = 0;
    this.scrollTop = 0;
    this.clientHeight = 0;
  }
  get className() { return this._className; }
  set className(v) {
    this._className = String(v || '');
    this.classList.set = new Set(this._className.split(/\s+/).filter(Boolean));
  }
  get textContent() { return this._textContent; }
  set textContent(v) { this._textContent = String(v ?? ''); }
  get innerHTML() { return this._innerHTML; }
  set innerHTML(v) { this._innerHTML = String(v ?? ''); if (!v) this.children = []; }
  get lastElementChild() { return this.children.length ? this.children[this.children.length - 1] : null; }
  appendChild(c) {
    if (c.tagName === '#FRAGMENT') {
      for (const ch of c.children.slice()) this.appendChild(ch);
      c.children = [];
      return c;
    }
    if (c.parentNode) c.remove();
    c.parentNode = this;
    this.children.push(c);
    return c;
  }
  append(...nodes) { for (const n of nodes) this.appendChild(n); }
  replaceChildren(...nodes) { for (const ch of this.children.slice()) ch.remove(); this.append(...nodes); }
  remove() {
    if (!this.parentNode) return;
    const idx = this.parentNode.children.indexOf(this);
    if (idx >= 0) this.parentNode.children.splice(idx, 1);
    this.parentNode = null;
  }
  addEventListener(ev, fn) { (this.listeners[ev] ||= []).push(fn); }
  setAttribute(k, v) { this[k] = v; }
  querySelectorAll(sel) {
    const out = [];
    const walk = (el) => {
      for (const ch of el.children) {
        if (sel === '.sys-note.autopilot-paused[data-pause-seq]' && ch.classList.contains('autopilot-paused') && ch.dataset.pauseSeq !== undefined) {
          out.push(ch);
        }
        walk(ch);
      }
    };
    walk(this);
    return out;
  }
  querySelector(sel) {
    const walk = (el) => {
      for (const ch of el.children) {
        if (sel === '.autopilot-pause-btn' && ch.classList.contains('autopilot-pause-btn')) return ch;
        const found = walk(ch);
        if (found) return found;
      }
      return null;
    };
    return walk(this);
  }
}

globalThis.document = {
  createElement: (tag) => new FakeEl(tag),
  createDocumentFragment: () => new FakeEl('#FRAGMENT'),
};
globalThis.window = { setTimeout, clearTimeout };

const modUrl = 'data:text/javascript;base64,' + Buffer.from(built.outputFiles[0].text).toString('base64');
const { reconcileLiveZone, appendCommittedEvents, resetHistoryDOM, syncAutopilotPauseCards, D, S, ST, store, pruneStoppingRoom, isSeatHandleLocked, registerUiHooks } = await import(modUrl);

for (const k of Object.keys(D)) {
  if (!D[k]) D[k] = new FakeEl('div');
}
D.elLiveZone = new FakeEl('div');
D.elHistoryZone = new FakeEl('div');
D.elEmptyZone = new FakeEl('div');
D.elComposerTa = new FakeEl('textarea');
registerUiHooks({
  dispatch: async () => ({}),
  fetchState: async () => {},
  handleActionError: () => {},
  updateRoutePreview: () => {},
  reconcileLiveZone,
  syncAutopilotPauseCards,
});

const room = {
  room_id: 'room_1',
  title: 'RollTest',
  workspace_path: '/tmp',
  active_seats: ['antigravity', 'codex', 'carbon'],
  seat_configs: [
    { handle: 'antigravity', label: 'AGY', provider: 'antigravity', model: 'gemini-4-neon', effort: 'medium', access_mode: 'turbo', profile: '', enabled: true },
    { handle: 'codex', label: 'Codex', provider: 'codex', model: 'gpt-6.2-astra', effort: 'medium', access_mode: 'full-access', profile: '', enabled: true },
    { handle: 'carbon', label: 'Carbon', provider: 'antigravity', model: 'gemini-4-carbon', effort: 'high', access_mode: 'turbo', profile: '', enabled: true },
  ],
  layout: 'split',
  default_access_mode: 'full-access',
  updated_at: 1,
};
store.set({ currentRoom: room });

// 1. UX-1: Production oldest-first `active_runs` ([run_1, run_2]) WITHOUT `partial_event_id` on `run_1:antigravity`!
store.set({ activeRuns: [
  {
    run_id: 'run_1', room_id: 'room_1', round_id: 'rnd_1', mode: 'chat', status: 'running', prompt_preview: 'R1', created_at: 10,
    seat_states: {
      antigravity: { status: 'error', provider: 'antigravity', error: 'transient' },
      codex: { status: 'interrupted', provider: 'codex', error: 'timeout', partial_event_id: 'evt_p1' },
      carbon: { status: 'streaming', provider: 'antigravity', partial_text: 'gpu running' },
    },
  },
  {
    run_id: 'run_2', room_id: 'room_1', round_id: 'rnd_2', mode: 'chat', status: 'running', prompt_preview: 'R2', created_at: 20,
    seat_states: {
      antigravity: { status: 'streaming', provider: 'antigravity', partial_text: 'wave2' },
    },
  },
] });
reconcileLiveZone(room);
assert.deepEqual(
  Array.from(S.liveCards.keys()).sort(),
  ['run_1:carbon', 'run_2:antigravity'],
  'Two-pass liveHandles must suppress stale terminal run_1:antigravity even in oldest-first [run_1, run_2] order without partial_event_id',
);
assert.equal(D.elLiveZone.children.length, 2);

// 2. UX-6: Idle terminal seats (`error` / `interrupted`) must NOT stay handle-locked while sibling `@carbon` streams!
store.set({ activeRuns: [ST.activeRuns[0]] });
assert.equal(isSeatHandleLocked('antigravity'), false, 'error seat in open run_1 must be unlocked');
assert.equal(isSeatHandleLocked('codex'), false, 'interrupted seat in open run_1 must be unlocked');
assert.equal(isSeatHandleLocked('carbon'), true, 'streaming seat in open run_1 must stay locked');

// 3. UX-5: `S.stoppingRooms` clears when a brand-new `run_3` starts while stopped `run_1` is still winding down.
S.stoppingRooms.set('room_1', new Set(['run_1']));
S.stoppingSeats.add('run_1:carbon');
store.set({ activeRuns: [
  {
    run_id: 'run_1', room_id: 'room_1', round_id: 'rnd_1', mode: 'chat', status: 'running', prompt_preview: 'R1', created_at: 10,
    seat_states: { carbon: { status: 'streaming', provider: 'antigravity' } },
  },
  {
    run_id: 'run_3', room_id: 'room_1', round_id: 'rnd_3', mode: 'chat', status: 'running', prompt_preview: 'R3', created_at: 30,
    seat_states: { antigravity: { status: 'streaming', provider: 'antigravity' } },
  },
] });
reconcileLiveZone(room);
assert.equal(S.stoppingRooms.has('room_1'), false, 'New run_3 must clear room-wide stopping lock');
assert.equal(S.liveCards.get('run_1:carbon').card.classList.contains('stopping'), true, 'Old run_1:carbon keeps stopping state');
assert.equal(S.liveCards.get('run_3:antigravity').card.classList.contains('stopping'), false, 'New run_3:antigravity must render live');

// 4. UX-2 & UX-3: Split layout chronology across Autopilot waiting/rolling notes + multi-seat `/btw`!
resetHistoryDOM();
S.allEvents = [];
const mkEv = (seq, round_id, author_seat, kind, content, metadata = {}) => ({
  seq, event_id: `evt_${seq}`, room_id: 'room_1', round_id, author_seat, kind, target_seats: [], content, metadata, created_at: seq,
});
const pushEvs = (evs) => { S.allEvents.push(...evs); appendCommittedEvents(evs, room); };

pushEvs([
  mkEv(1, 'rnd_1', 'user', 'question', 'Start'),
  mkEv(2, 'rnd_1', 'antigravity', 'proposal', 'AGY R1'),
  mkEv(3, '', 'user', 'system_note', '[Live-Steer -> @carbon] keep going', { steer: true }),
  mkEv(4, 'rnd_1', 'codex', 'proposal', 'Codex R1'),
]);
// Interleaved steer note still keeps AGY R1 + Codex R1 side-by-side in Grid #1.
assert.equal(D.elHistoryZone.children.filter((c) => c.className === 'split-grid').length, 1);
assert.equal(D.elHistoryZone.children.filter((c) => c.className === 'split-grid')[0].children.length, 2);

// UX-2: Autopilot waiting_inflight note closes rnd_1 grid so late `@carbon` lands BELOW the waiting note!
pushEvs([
  mkEv(5, '', 'user', 'system_note', '[Autopilot] Waiting for @carbon…', { autopilot: true, autopilot_event: 'wait_inflight', reason_code: 'waiting_inflight' }),
  mkEv(6, 'rnd_1', 'carbon', 'proposal', 'Carbon late after wait'),
]);
const topChildren = D.elHistoryZone.children;
assert.equal(topChildren[topChildren.length - 1].className, 'split-grid', 'Late carbon reply must appear AFTER waiting_inflight note');
assert.equal(topChildren[topChildren.length - 2].className, 'sys-note', 'Waiting note must precede late carbon reply');

// UX-3: Multi-seat `/btw` groups side-by-side AND closes any prior split grid!
pushEvs([
  mkEv(7, 'rnd_btw', 'user', 'question', '/btw status?', { slash: { name: 'btw' } }),
  mkEv(8, 'rnd_btw', 'antigravity', 'proposal', 'AGY btw', { slash: 'btw' }),
  mkEv(9, 'rnd_btw', 'codex', 'proposal', 'Codex btw', { slash: 'btw' }),
]);
const btwGrid = D.elHistoryZone.lastElementChild;
assert.equal(btwGrid.className, 'split-grid');
assert.equal(btwGrid.children.length, 2, 'Multi-seat /btw replies must sit side-by-side in one split-grid');

// 5. UX-4: Superseded Wave 2 (`rnd_2` with Autopilot transition note) arriving after Session B pause card MUST NOT supersede pause card!
resetHistoryDOM();
S.allEvents = [];
store.set({ activeRuns: [] });
pushEvs([
  mkEv(10, 'rnd_a1', 'user', 'question', 'Session A'),
  mkEv(11, 'rnd_a2', 'user', 'system_note', '[Autopilot · Round 2/6] Continuing with @antigravity…', { autopilot: true, autopilot_event: 'continue_work', reason_code: 'rolling_work' }),
  mkEv(12, 'rnd_b1', 'user', 'question', '@codex Session B'),
  mkEv(13, 'rnd_b1', 'codex', 'proposal', 'Need decision'),
  mkEv(14, '', 'user', 'system_note', '[Autopilot] Paused — input needed', { autopilot: true, autopilot_event: 'stop_andon', reason_code: 'need_human', resumable: false }),
]);
const pauseNode = D.elHistoryZone.querySelectorAll('.sys-note.autopilot-paused[data-pause-seq]')[0];
assert.equal(pauseNode.classList.contains('superseded'), false);
// Now superseded Wave 2 (`rnd_a2`) completes late at seq 15!
pushEvs([
  mkEv(15, 'rnd_a2', 'antigravity', 'proposal', 'Late superseded Wave 2'),
]);
assert.equal(pauseNode.classList.contains('superseded'), false, 'Late superseded Wave 2 (origin seq 11 < pause seq 14) must NOT hide active pause CTA');
assert.equal(pauseNode.querySelector('.autopilot-pause-btn').style.display, '');

// Keep the same live card while compaction, reconciliation and autonomous work replace the generic placeholder.
const setActivity = (activity) => {
  store.set({ activeRuns: [{ run_id: 'run_4', room_id: 'room_1', status: 'running',
    seat_states: { codex: { status: 'running', provider: 'codex', activity } } }] });
  reconcileLiveZone(room);
  return S.liveCards.get('run_4:codex');
};
const card = setActivity('');
for (const status of ['Compacting…', 'Checking thread…', 'Observing goal…']) {
  assert.equal(setActivity(status), card);
  assert.equal(card.activityEl.textContent, '⚙ ' + status);
  assert.equal(card.activityEl.style.display, 'block');
  assert.equal(card.placeholderEl.style.display, 'none');
  assert.equal(card.seatStopBtn.disabled, false);
}
setActivity('');
assert.equal(card.activityEl.style.display, 'none');
assert.equal(card.placeholderEl.style.display, 'block');
console.log('UI_ROLLING_OK');
"""
    proc = subprocess.run(
        [node, "--input-type=module", "-e", script],
        cwd=str(repo_root / "ui"),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, f"Node UI test failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    assert "UI_ROLLING_OK" in proc.stdout


def test_rolling_ui_ux5_background_stop_and_poll_gap_wave2_stop() -> None:
    """UX5-A & UX5-B: Verify real `requestStop` + `dispatch` + `applySnapshot` + `reconcileLiveZone` flows for background sidebar Stop + room switch + new run, and active-room poll-gap Wave 2 Stop."""
    node = shutil.which("node")
    repo_root = Path(__file__).resolve().parents[1]
    esbuild_bin = repo_root / "ui" / "node_modules" / "esbuild"
    if not node or not esbuild_bin.exists():
        pytest.skip("node/esbuild not installed in this environment")

    script = r"""
import esbuild from 'esbuild';
import assert from 'node:assert/strict';

const built = await esbuild.build({
  stdin: {
    contents: `
      export { requestStop, dispatch, applySnapshot, markSwitchingRoom } from './src/actions.ts';
      export { reconcileLiveZone } from './src/live_zone.ts';
      export { D, H, S, ST, store, pruneStoppingRoom, registerUiHooks } from './src/state.ts';
    `,
    resolveDir: process.cwd(),
    loader: 'ts',
  },
  bundle: true,
  format: 'esm',
  platform: 'node',
  write: false,
});

class FakeClassList {
  constructor(el) { this.el = el; this.set = new Set(); }
  _sync() { this.el._className = Array.from(this.set).join(' '); }
  add(...cs) { for (const c of cs) if (c) this.set.add(c); this._sync(); }
  remove(...cs) { for (const c of cs) this.set.delete(c); this._sync(); }
  toggle(c, force) {
    if (force === undefined) { if (this.set.has(c)) this.set.delete(c); else this.set.add(c); }
    else if (force) this.set.add(c); else this.set.delete(c);
    this._sync();
  }
  contains(c) { return this.set.has(c); }
}

class FakeEl {
  constructor(tag) {
    this.tagName = tag.toUpperCase();
    this._className = '';
    this.classList = new FakeClassList(this);
    this.children = [];
    this.parentNode = null;
    this.dataset = {};
    this.style = {};
    this.attributes = {};
    this._textContent = '';
    this._innerHTML = '';
    this.disabled = false;
    this.scrollTop = 0;
    this.scrollHeight = 100;
    this.clientHeight = 100;
  }
  get className() { return this._className; }
  set className(v) {
    this._className = String(v || '');
    this.classList.set = new Set(this._className.split(/\s+/).filter(Boolean));
  }
  get textContent() { return this._textContent; }
  set textContent(v) { this._textContent = String(v ?? ''); }
  get innerHTML() { return this._innerHTML; }
  set innerHTML(v) { this._innerHTML = String(v ?? ''); if (v === '') this.children = []; }
  get lastElementChild() { return this.children.length ? this.children[this.children.length - 1] : null; }
  appendChild(c) { if (c.parentNode) c.remove(); c.parentNode = this; this.children.push(c); return c; }
  append(...cs) { for (const c of cs) if (c && typeof c === 'object') this.appendChild(c); }
  replaceChildren(...cs) { this.children = []; this.append(...cs); }
  remove() {
    if (this.parentNode) {
      const idx = this.parentNode.children.indexOf(this);
      if (idx >= 0) this.parentNode.children.splice(idx, 1);
      this.parentNode = null;
    }
  }
  addEventListener() {}
  setAttribute(k, v) { this.attributes[k] = String(v); }
  getAttribute(k) { return this.attributes[k] ?? null; }
  querySelector() { return null; }
  querySelectorAll() { return []; }
  closest() { return null; }
}

globalThis.document = {
  createElement: (tag) => new FakeEl(tag),
  createDocumentFragment: () => new FakeEl('fragment'),
  getElementById: () => new FakeEl('div'),
  querySelector: () => null,
  querySelectorAll: () => [],
  body: new FakeEl('body'),
};
globalThis.window = {
  setTimeout: () => 0,
  clearTimeout: () => {},
  requestAnimationFrame: (fn) => { fn(); return 1; },
  location: { hash: '', pathname: '/', search: '' },
  history: { replaceState: () => {} },
};

const code = built.outputFiles[0].text;
const mod = await import('data:text/javascript;base64,' + Buffer.from(code).toString('base64'));
const { requestStop, applySnapshot, markSwitchingRoom, reconcileLiveZone, D, H, S, ST, store, registerUiHooks } = mod;

for (const k of Object.keys(D)) {
  if (!D[k]) D[k] = new FakeEl('div');
}
D.elLiveZone = new FakeEl('div');
D.elHistoryZone = new FakeEl('div');
D.elRoomList = new FakeEl('div');
D.elToast = new FakeEl('div');
D.elMessages = new FakeEl('div');
D.elJumpBtn = new FakeEl('button');
D.elEmpty = new FakeEl('div');
D.elEmptyTitle = new FakeEl('div');
D.elEmptySub = new FakeEl('div');
D.elConfigPanel = new FakeEl('div');
D.elComposerTa = new FakeEl('textarea');
D.elRoomTitle = new FakeEl('div');
D.elRoomSub = new FakeEl('div');
D.elRoomWorkspace = new FakeEl('div');
D.elWorkspacePill = new FakeEl('div');
D.elHeaderSeats = new FakeEl('div');
D.elModeChat = new FakeEl('button');
D.elModeDiscuss = new FakeEl('button');
D.elLayoutStream = new FakeEl('button');
D.elLayoutSplit = new FakeEl('button');
D.elAutoOff = new FakeEl('button');
D.elAutoConsensus = new FakeEl('button');
D.elAutoComplete = new FakeEl('button');

const noop = () => {};
Object.setPrototypeOf(H, new Proxy({}, { get: () => noop }));
registerUiHooks({
  reconcileLiveZone,
  updateComposerActions: noop,
  updateSidebar: noop,
  updateBanners: noop,
  updateHeader: noop,
  updateRoomControls: noop,
  updateAttachmentStrip: noop,
  renderInteractions: noop,
  renderGoalPanel: noop,
  renderConfigPanel: noop,
  renderHistory: noop,
  appendCommittedEvents: noop,
  resetHistoryDOM: noop,
  closeRoomMenu: noop,
  syncHeaderLayout: noop,
});

const mkRoom = (room_id) => ({
  room_id, title: room_id, workspace_path: '/tmp/ws', layout: 'stream',
  default_access_mode: 'full-access', auto_mode: 'complete', auto_max_rounds: 6,
  seat_configs: [
    { handle: 'antigravity', label: 'Antigravity', provider: 'antigravity', model: 'm', enabled: true, access_mode: 'full-access' },
    { handle: 'carbon', label: 'Carbon', provider: 'antigravity', model: 'm', enabled: true, access_mode: 'full-access' },
  ],
});

S.transportMode = 'http';
S.sessionProof = 'test-proof';

let stopResolver = null;
let stopFetchReady = null;
const waitForStopFetch = () => stopResolver ? Promise.resolve() : new Promise((r) => { stopFetchReady = r; });
globalThis.fetch = async (_url, opts) => {
  const body = JSON.parse(opts?.body || '{}');
  if (body?.arguments?.action === 'stop_run') {
    return await new Promise((resolve) => {
      stopResolver = resolve;
      if (stopFetchReady) { const cb = stopFetchReady; stopFetchReady = null; cb(); }
    });
  }
  return { ok: true, status: 200, json: async () => ({ structuredContent: {} }) };
};
const resolveStopTool = async (sc) => {
  await waitForStopFetch();
  const fn = stopResolver;
  stopResolver = null;
  fn({ ok: true, status: 200, json: async () => ({ structuredContent: sc }) });
};

// === Case 1 (UX5-A): Background sidebar Stop on room_B -> switch into room_B before stop_run settles -> new run_B2 ===
const roomA = mkRoom('room_A');
const roomB = mkRoom('room_B');
store.set({ currentRoom: roomA });
S.desiredRoomId = 'room_A';
store.set({ activeRuns: [] });

const stopPromiseB = requestStop('room_B');
assert.equal(S.stoppingRooms.has('room_B'), true);
assert.equal(S.stoppingRooms.get('room_B').size, 0, 'In-flight room-wide stop uses empty wildcard Set');

// User switches into room_B while stop_run is STILL in-flight, and an intermediate poll arrives!
markSwitchingRoom('room_B');
const runB1 = {
  run_id: 'run_B1', room_id: 'room_B', round_id: 'rnd_b1', mode: 'chat', status: 'running', prompt_preview: 'B1', created_at: 10,
  seat_states: { carbon: { status: 'streaming', provider: 'antigravity' } },
};
applySnapshot({ room: roomB, rooms: [roomA, roomB], events: [], active_runs: [runB1], interactions: [], goals: [] }, 'poll');
assert.equal(S.stoppingRooms.has('room_B'), true, 'Wildcard stop survives intermediate poll');
assert.equal(S.liveCards.get('run_B1:carbon').card.classList.contains('stopping'), true, 'No split-brain: run_B1 card renders Stopping during in-flight wildcard');

// Now stop_run resolves with authoritative stopped_run_ids = ['run_B1']!
await resolveStopTool({
  room: roomB, rooms: [roomA, roomB], events: [], active_runs: [runB1], interactions: [], goals: [],
  stopped: ['carbon'], stopped_run_ids: ['run_B1'],
});
await stopPromiseB;
assert.deepEqual(Array.from(S.stoppingRooms.get('room_B') || []), ['run_B1']);
assert.equal(S.stoppingSeats.has('run_B1:carbon'), true, 'Confirmed stopped run_B1 seat is locked in S.stoppingSeats');

// Now user launches brand-new run_B2 while run_B1 is still winding down!
const runB2 = {
  run_id: 'run_B2', room_id: 'room_B', round_id: 'rnd_b2', mode: 'chat', status: 'running', prompt_preview: 'B2', created_at: 20,
  seat_states: { antigravity: { status: 'streaming', provider: 'antigravity' } },
};
applySnapshot({ room: roomB, rooms: [roomA, roomB], events: [], active_runs: [runB1, runB2], interactions: [], goals: [] }, 'poll');
assert.equal(S.stoppingRooms.has('room_B'), false, 'Composer Stop MUST re-enable for brand-new run_B2 (never trapped on Stopping...)');
assert.equal(S.liveCards.get('run_B1:carbon').card.classList.contains('stopping'), true, 'Old run_B1 stays Stopping...');
assert.equal(S.liveCards.get('run_B2:antigravity').card.classList.contains('stopping'), false, 'New run_B2 renders Streaming');

// === Case 2 (UX5-B): Poll-gap Wave 2 launched right before Stop click in active room_A ===
S.stoppingRooms.clear();
S.stoppingSeats.clear();
D.elLiveZone.innerHTML = '';
S.liveCards.clear();
const run1 = {
  run_id: 'run_1', room_id: 'room_A', round_id: 'rnd_1', mode: 'chat', status: 'running', prompt_preview: 'R1', created_at: 10,
  seat_states: { carbon: { status: 'streaming', provider: 'antigravity' } },
};
const run2 = {
  run_id: 'run_2', room_id: 'room_A', round_id: 'rnd_2', mode: 'chat', status: 'running', prompt_preview: 'R2', created_at: 15,
  seat_states: { antigravity: { status: 'streaming', provider: 'antigravity' } },
};
markSwitchingRoom('room_A');
applySnapshot({ room: roomA, rooms: [roomA, roomB], events: [], active_runs: [run1], interactions: [], goals: [] }, 'poll');

// User clicks Stop while UI only knows about [run_1], even though server already launched Wave 2 [run_2] in poll gap!
const stopPromiseA = requestStop('room_A');
// Intermediate poll arrives with [run_1, run_2] while stop_run is in flight: wildcard keeps BOTH Stopping!
applySnapshot({ room: roomA, rooms: [roomA, roomB], events: [], active_runs: [run1, run2], interactions: [], goals: [] }, 'poll');
assert.equal(S.stoppingRooms.has('room_A'), true, 'In-flight stop_run must not be pruned by poll-gap Wave 2');
assert.equal(S.liveCards.get('run_2:antigravity').card.classList.contains('stopping'), true);

// stop_run returns authoritative stopped_run_ids = ['run_1', 'run_2']!
await resolveStopTool({
  room: roomA, rooms: [roomA, roomB], events: [], active_runs: [run1, run2], interactions: [], goals: [],
  stopped: ['antigravity', 'carbon'], stopped_run_ids: ['run_1', 'run_2'],
});
await stopPromiseA;
assert.equal(S.stoppingRooms.has('room_A'), true, 'Composer Stop must stay Stopping... while both stopped waves wind down');
assert.deepEqual(Array.from(S.stoppingRooms.get('room_A')).sort(), ['run_1', 'run_2']);
assert.equal(S.liveCards.get('run_1:carbon').card.classList.contains('stopping'), true);
assert.equal(S.liveCards.get('run_2:antigravity').card.classList.contains('stopping'), true);

// === Case 3 (U2-1): Overlapping new run_B2 ALREADY present in stop_run's own snapshot ===
S.stoppingRooms.clear();
S.stoppingSeats.clear();
D.elLiveZone.innerHTML = '';
S.liveCards.clear();
store.set({ currentRoom: roomA });
S.desiredRoomId = 'room_A';
store.set({ activeRuns: [] });
const stopPromiseOverlap = requestStop('room_B');
markSwitchingRoom('room_B');
await resolveStopTool({
  room: roomB, rooms: [roomA, roomB], events: [], active_runs: [runB1, runB2], interactions: [], goals: [],
  stopped: ['carbon'], stopped_run_ids: ['run_B1'],
});
await stopPromiseOverlap;
assert.equal(S.stoppingRooms.has('room_B'), false, 'pruneStoppingRoom runs after card loop and clears room lock for new run_B2');
assert.equal(S.stoppingSeats.has('run_B1:carbon'), true, 'U2-1: run_B1:carbon MUST lock into S.stoppingSeats before pruning');
assert.equal(S.liveCards.get('run_B1:carbon').card.classList.contains('stopping'), true, 'U2-1: stopped run_B1 stays Stopping...');
assert.equal(S.liveCards.get('run_B2:antigravity').card.classList.contains('stopping'), false, 'U2-1: concurrent run_B2 renders Streaming');

// === Case 4 (U2-3): Failed room-wide Stop (503) MUST preserve pre-existing per-seat Stop ===
S.stoppingRooms.clear();
S.stoppingSeats.clear();
D.elLiveZone.innerHTML = '';
S.liveCards.clear();
const runBoth = {
  run_id: 'run_both', room_id: 'room_A', round_id: 'rnd_both', mode: 'chat', status: 'running', prompt_preview: 'Both', created_at: 30,
  seat_states: {
    carbon: { status: 'streaming', provider: 'antigravity' },
    antigravity: { status: 'streaming', provider: 'antigravity' },
  },
};
markSwitchingRoom('room_A');
applySnapshot({ room: roomA, rooms: [roomA, roomB], events: [], active_runs: [runBoth], interactions: [], goals: [] }, 'poll');
// Simulate already-confirmed per-seat Stop on @carbon
S.stoppingSeats.add('run_both:carbon');
reconcileLiveZone(roomA);
assert.equal(S.liveCards.get('run_both:carbon').card.classList.contains('stopping'), true);
const rejectStopPromise = requestStop('room_A');
await waitForStopFetch();
const failFn = stopResolver;
stopResolver = null;
failFn({ ok: false, status: 503, json: async () => ({ error: 'temporarily unavailable', serverReplied: true }) });
await rejectStopPromise;
assert.equal(S.stoppingSeats.has('run_both:carbon'), true, 'U2-3: failed room-wide Stop must NOT delete prior per-seat Stop');
assert.equal(S.liveCards.get('run_both:carbon').card.classList.contains('stopping'), true, 'U2-3: prior per-seat card must stay Stopping...');
assert.equal(S.stoppingSeats.has('run_both:antigravity'), false, 'U2-3: newly added seat rolls back cleanly');
assert.equal(S.liveCards.get('run_both:antigravity').card.classList.contains('stopping'), false, 'U2-3: rolled-back card reverts to Streaming');

console.log('UI_UX5_OK');
"""
    proc = subprocess.run(
        [node, "--input-type=module", "-e", script],
        cwd=str(repo_root / "ui"),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, f"Node UX5 test failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    assert "UI_UX5_OK" in proc.stdout
