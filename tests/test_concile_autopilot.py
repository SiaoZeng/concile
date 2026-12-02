"""Tests for Concile Autopilot (consensus/complete loops, Andon stops, Quorum) & Auto-Compact."""

from __future__ import annotations

import threading
import time
from pathlib import Path
from typing import Any, Dict, List

import pytest

from concile.autopilot import (
    evaluate_autopilot_round,
    parse_seat_signal,
    preserve_compact_baseline,
    should_auto_compact,
    strip_control_footer,
    with_compact_baseline,
    with_compact_failure_cooldown,
)
from concile.event_log import EventLog
from concile.execution_ledger import StaleLeaseOwnerError
from concile.orchestrator import ConcileOrchestrator
from concile.redaction import SessionResumeError, TurnCancelledError


def _two_seat_configs() -> List[Dict[str, Any]]:
    return [
        {
            "handle": "antigravity",
            "provider": "antigravity",
            "label": "Antigravity",
            "model": "gemini-4-neon",
            "effort": "medium",
            "access_mode": "turbo",
            "enabled": True,
        },
        {
            "handle": "codex",
            "provider": "codex",
            "label": "Codex",
            "model": "gpt-6.2-astra",
            "effort": "medium",
            "access_mode": "full-access",
            "enabled": True,
        },
    ]


def test_room_autopilot_and_autocompact_settings_persist_and_fork(tmp_path: Path) -> None:
    log = EventLog(tmp_path / "concile.db")
    try:
        room = log.create_room(
            title="AutoRoom",
            workspace_path=str(tmp_path),
            seat_configs=_two_seat_configs(),
            default_access_mode="full-access",
        )
        assert room["auto_mode"] == "off"
        assert room["auto_max_rounds"] == 12
        assert room["auto_compact"] is True

        updated = log.ensure_room(
            room_id=room["room_id"],
            auto_mode="complete",
            auto_max_rounds=99,  # clamped to 50
            auto_compact=False,
        )
        assert updated["auto_mode"] == "complete"
        assert updated["auto_max_rounds"] == 50
        assert updated["auto_compact"] is False

        forked = log.fork_room(room["room_id"], title="ForkedAuto")
        assert forked["auto_mode"] == "complete"
        assert forked["auto_max_rounds"] == 50
        assert forked["auto_compact"] is False
    finally:
        log.close()


def test_autopilot_consensus_runs_until_agreement(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    log = EventLog(tmp_path / "concile.db")
    orch = ConcileOrchestrator(log)
    try:
        room = log.create_room(
            title="ConsensusRoom",
            workspace_path=str(tmp_path),
            seat_configs=_two_seat_configs(),
            default_access_mode="full-access",
            auto_mode="consensus",
            auto_max_rounds=5,
        )
        rid = room["room_id"]
        agy_calls: List[str] = []
        codex_calls: List[str] = []

        def fake_agy(prompt: str, **kw: Any) -> Dict[str, Any]:
            agy_calls.append(prompt)
            if len(agy_calls) == 1:
                return {
                    "response": 'Option A is best.\n[CONCILE_STATUS status=discuss to=@codex reason="compare options"]',
                    "thread_id": "agy-c1",
                    "transport": "agy_warm",
                    "model": "gemini-4-neon",
                }
            return {
                "response": 'Agreed on hybrid plan.\n[CONCILE_STATUS status=done reason="consensus"]',
                "thread_id": "agy-c1",
                "transport": "agy_warm",
                "model": "gemini-4-neon",
            }

        def fake_codex(prompt: str, **kw: Any) -> Dict[str, Any]:
            codex_calls.append(prompt)
            if len(codex_calls) == 1:
                return {
                    "response": 'I disagree, Option B is safer.\n[CONCILE_STATUS status=discuss to=@antigravity reason="risk in A"]',
                    "thread_id": "codex-c1",
                    "transport": "codex_mock",
                    "model": "gpt-6.2-astra",
                }
            return {
                "response": 'Agreed on hybrid plan.\n[CONCILE_STATUS status=done reason="consensus"]',
                "thread_id": "codex-c1",
                "transport": "codex_mock",
                "model": "gpt-6.2-astra",
            }

        monkeypatch.setattr(orch.agy, "run_warm_turn", fake_agy)
        monkeypatch.setattr(orch.agy, "run_turn", fake_agy)
        monkeypatch.setattr(orch.codex, "run_turn", fake_codex)

        res = orch.send_message(room_id=rid, prompt="Choose architecture A or B", wait_seconds=15)
        assert len(agy_calls) == 2
        assert len(codex_calls) == 2
        assert res["autopilot"]["rounds"] == 2
        assert res["autopilot"]["stop_reason"] == "quorum_consensus"
        events = log.list_events(rid, limit=50)
        critiques = [e for e in events if e["kind"] == "critique"]
        assert len(critiques) == 2  # Round 2 ran in `discuss` mode
        assert any(e["metadata"].get("reason_code") == "quorum_consensus" for e in events)
    finally:
        orch.close()
        log.close()


def test_autopilot_complete_work_blocker_discuss_selective_continuation_and_quorum(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    log = EventLog(tmp_path / "concile.db")
    orch = ConcileOrchestrator(log)
    try:
        room = log.create_room(
            title="HNetAuto",
            workspace_path=str(tmp_path),
            seat_configs=_two_seat_configs(),
            default_access_mode="full-access",
            auto_mode="complete",
            auto_max_rounds=6,
        )
        rid = room["room_id"]
        agy_rounds = [0]
        codex_rounds = [0]

        def fake_agy(prompt: str, **kw: Any) -> Dict[str, Any]:
            agy_rounds[0] += 1
            if agy_rounds[0] == 1:
                (tmp_path / "agy_step1.txt").write_text("v1\n", encoding="utf-8")
                return {
                    "response": 'Implemented step 1.\n[CONCILE_STATUS status=continue reason="step 2 pending"]',
                    "thread_id": "agy-w1",
                    "transport": "agy_warm",
                    "model": "gemini-4-neon",
                }
            # Round 2 (blocker discussion): AGY resolves and finishes its part!
            (tmp_path / "agy_step2.txt").write_text("v2\n", encoding="utf-8")
            return {
                "response": 'Blocker resolved, my module is verified.\n[CONCILE_STATUS status=done reason="verified"]',
                "thread_id": "agy-w1",
                "transport": "agy_warm",
                "model": "gemini-4-neon",
            }

        def fake_codex(prompt: str, **kw: Any) -> Dict[str, Any]:
            codex_rounds[0] += 1
            if codex_rounds[0] == 1:
                (tmp_path / "codex_step1.txt").write_text("v1\n", encoding="utf-8")
                return {
                    "response": 'Hit a blocker on shared contract.\n[CONCILE_STATUS status=discuss to=@antigravity reason="contract mismatch"]',
                    "thread_id": "codex-w1",
                    "transport": "codex_mock",
                    "model": "gpt-6.2-astra",
                }
            if codex_rounds[0] == 2:
                return {
                    "response": 'Contract agreed; running final edit.\n[CONCILE_STATUS status=continue reason="apply final fix"]',
                    "thread_id": "codex-w1",
                    "transport": "codex_mock",
                    "model": "gpt-6.2-astra",
                }
            # Round 3: ONLY codex runs selectively, modifies workspace, and completes!
            (tmp_path / "codex_step3.txt").write_text("done\n", encoding="utf-8")
            return {
                "response": 'Final verification passed.\n[CONCILE_STATUS status=done reason="all checks green"]',
                "thread_id": "codex-w1",
                "transport": "codex_mock",
                "model": "gpt-6.2-astra",
            }

        monkeypatch.setattr(orch.agy, "run_warm_turn", fake_agy)
        monkeypatch.setattr(orch.agy, "run_turn", fake_agy)
        monkeypatch.setattr(orch.codex, "run_turn", fake_codex)

        res = orch.send_message(room_id=rid, prompt="Continue until H-Net is ready", wait_seconds=15)
        assert res["autopilot"]["rounds"] == 3
        assert res["autopilot"]["stop_reason"] == "quorum_done"
        # AGY ran R1 + R2 (blocker discuss) and was NOT redundantly invoked in R3 after saying `done`
        assert agy_rounds[0] == 2
        assert codex_rounds[0] == 3
    finally:
        orch.close()
        log.close()


def test_autopilot_stagnation_need_human_and_usage_limit_andon_stops(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    log = EventLog(tmp_path / "concile.db")
    orch = ConcileOrchestrator(log)
    try:
        # 1. Stagnation Andon: no file changes across 2 consecutive rounds -> stops early before max_rounds=10
        r_stag = log.create_room(
            title="StagnationRoom",
            workspace_path=str(ws),
            seat_configs=_two_seat_configs(),
            default_access_mode="full-access",
            auto_mode="complete",
            auto_max_rounds=10,
        )
        calls = [0]

        def idle_seat(prompt: str, **kw: Any) -> Dict[str, Any]:
            calls[0] += 1
            return {
                "response": 'Still thinking about next step.\n[CONCILE_STATUS status=continue reason="thinking"]',
                "thread_id": "tid-idle",
                "transport": "mock",
                "model": "mock",
            }

        monkeypatch.setattr(orch.agy, "run_warm_turn", idle_seat)
        monkeypatch.setattr(orch.agy, "run_turn", idle_seat)
        monkeypatch.setattr(orch.codex, "run_turn", idle_seat)

        res_stag = orch.send_message(room_id=r_stag["room_id"], prompt="Work on it", wait_seconds=15)
        assert res_stag["autopilot"]["stop_reason"] == "stagnation"
        assert res_stag["autopilot"]["rounds"] == 2

        # 2. Explicit `need_human` Andon stops immediately after round 1
        def ask_human(prompt: str, **kw: Any) -> Dict[str, Any]:
            return {
                "response": 'Which license should we pick?\n[CONCILE_STATUS status=need_human reason="choose MIT or Apache"]',
                "thread_id": str(kw.get("conversation_id") or kw.get("thread_id") or "tid-idle"),
                "transport": "mock",
                "model": "mock",
            }

        monkeypatch.setattr(orch.agy, "run_warm_turn", ask_human)
        monkeypatch.setattr(orch.agy, "run_turn", ask_human)
        res_human = orch.send_message(room_id=r_stag["room_id"], prompt="Prepare release", wait_seconds=15)
        assert res_human["autopilot"]["stop_reason"] == "need_human"
        assert res_human["autopilot"]["rounds"] == 1

        # 3. Provider usage limit stops autopilot cleanly
        def rate_limited(prompt: str, **kw: Any) -> Dict[str, Any]:
            raise RuntimeError("You've hit your usage limit. Try again at Dec 3rd, 2026 8:19 PM.")

        monkeypatch.setattr(orch.codex, "run_turn", rate_limited)
        monkeypatch.setattr(orch.agy, "run_warm_turn", idle_seat)
        monkeypatch.setattr(orch.agy, "run_turn", idle_seat)
        res_lim = orch.send_message(room_id=r_stag["room_id"], prompt="Keep going", wait_seconds=15)
        assert res_lim["autopilot"]["stop_reason"] == "usage_limit"
        assert res_lim["autopilot"]["rounds"] == 1
    finally:
        orch.close()
        log.close()


def test_autopilot_stop_button_prevents_next_round(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    log = EventLog(tmp_path / "concile.db")
    orch = ConcileOrchestrator(log)
    try:
        room = log.create_room(
            title="StopAutoRoom",
            workspace_path=str(tmp_path),
            seat_configs=[_two_seat_configs()[1]],  # single codex seat
            default_access_mode="full-access",
            auto_mode="complete",
            auto_max_rounds=5,
        )
        rid = room["room_id"]
        entered = threading.Event()
        release = threading.Event()
        calls = [0]

        def slow_codex(prompt: str, **kw: Any) -> Dict[str, Any]:
            calls[0] += 1
            entered.set()
            release.wait(timeout=5.0)
            return {
                "response": 'Step done.\n[CONCILE_STATUS status=continue reason="more"]',
                "thread_id": "codex-stop",
                "transport": "codex_mock",
                "model": "gpt-6.2-astra",
            }

        monkeypatch.setattr(orch.codex, "run_turn", slow_codex)
        out = orch.send_message(room_id=rid, prompt="Run autopilot", wait_seconds=0)
        assert entered.wait(timeout=5.0)
        orch.stop_room_run(rid)
        release.set()
        # Wait for background coordinator to settle
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            events = log.list_events(rid, limit=20)
            if any(e.get("metadata", {}).get("reason_code") == "user_stop" for e in events):
                break
            time.sleep(0.05)
        assert calls[0] == 1
        assert any(e.get("metadata", {}).get("reason_code") == "user_stop" for e in log.list_events(rid, limit=20))
    finally:
        orch.close()
        log.close()


def test_autopilot_off_stays_single_round(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    log = EventLog(tmp_path / "concile.db")
    orch = ConcileOrchestrator(log)
    try:
        room = log.create_room(
            title="ClassicRoom",
            workspace_path=str(tmp_path),
            seat_configs=_two_seat_configs(),
            default_access_mode="full-access",
            auto_mode="off",
        )
        seen_prompts: List[str] = []

        def fake_turn(prompt: str, **kw: Any) -> Dict[str, Any]:
            seen_prompts.append(prompt)
            return {
                "response": "Als Nächstes prüfe ich noch @codex.",
                "thread_id": "tid-classic",
                "transport": "mock",
                "model": "mock",
            }

        monkeypatch.setattr(orch.agy, "run_warm_turn", fake_turn)
        monkeypatch.setattr(orch.agy, "run_turn", fake_turn)
        monkeypatch.setattr(orch.codex, "run_turn", fake_turn)

        res = orch.send_message(room_id=room["room_id"], prompt="Quick question", wait_seconds=10)
        assert "autopilot" not in res
        assert len(seen_prompts) == 2  # Exactly 1 round across 2 seats
        assert all("CONCILE_STATUS" not in p for p in seen_prompts)
    finally:
        orch.close()
        log.close()


def test_auto_compact_triggers_for_codex_and_agy_and_respects_baseline_and_toggle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    log = EventLog(tmp_path / "concile.db")
    orch = ConcileOrchestrator(log)
    try:
        room = log.create_room(
            title="CompactRoom",
            workspace_path=str(tmp_path),
            seat_configs=_two_seat_configs(),
            default_access_mode="full-access",
            auto_compact=True,
        )
        rid = room["room_id"]
        # Seed exact live H-Net high-usage sessions for Codex (86%) & Antigravity (10M / 201M cache)
        log.upsert_seat_session(rid, "codex", external_thread_id="codex-full-1", transport="codex_app_server_stdio")
        log.update_seat_session_meta(
            rid,
            "codex",
            last_usage={
                "total_tokens": 315_698_548,
                "last": {"totalTokens": 222_541, "inputTokens": 222_199},
                "modelContextWindow": 258_400,
            },
        )
        log.upsert_seat_session(rid, "antigravity", external_thread_id="agy-full-1", transport="agy_warm_stream_json")
        log.update_seat_session_meta(
            rid,
            "antigravity",
            last_usage={
                "input_tokens": 8_686_021,
                "output_tokens": 1_269_093,
                "cache_read_tokens": 201_799_051,
                "total_tokens": 9_955_114,
            },
        )

        codex_compacts = [0]
        agy_compacts = [0]
        agy_resets = [0]

        def fake_codex(prompt: str, **kw: Any) -> Dict[str, Any]:
            sc = kw.get("slash_command") or {}
            if sc.get("name") == "compact":
                codex_compacts[0] += 1
                return {"response": "Compacted.", "thread_id": "codex-full-1", "transport": "codex_mock", "model": "gpt-6.2-astra"}
            return {
                "response": "Codex reply after compact.",
                "thread_id": "codex-full-1",
                "transport": "codex_mock",
                "model": "gpt-6.2-astra",
                "usage": {"total_tokens": 316_000_000, "last": {"totalTokens": 42_000}, "modelContextWindow": 258_400},
            }

        def fake_agy_cold(prompt: str, **kw: Any) -> Dict[str, Any]:
            if prompt.strip() == "/compact" and kw.get("allow_slash_commands"):
                agy_compacts[0] += 1
                return {"response": "AGY compacted.", "thread_id": "agy-full-1", "transport": "agy_print", "model": "gemini-4-neon"}
            return {
                "response": "AGY cold reply.",
                "thread_id": "agy-full-1",
                "transport": "agy_print",
                "model": "gemini-4-neon",
                "usage": {"total_tokens": 10_200_000, "cache_read_tokens": 202_100_000},
            }

        def fake_agy_warm(prompt: str, **kw: Any) -> Dict[str, Any]:
            return {
                "response": "AGY warm reply after compact.",
                "thread_id": "agy-full-1",
                "transport": "agy_warm_stream_json",
                "model": "gemini-4-neon",
                "usage": {"total_tokens": 10_200_000, "cache_read_tokens": 202_100_000},
            }

        def fake_reset_warm(key: str) -> None:
            agy_resets[0] += 1

        monkeypatch.setattr(orch.codex, "run_turn", fake_codex)
        monkeypatch.setattr(orch.agy, "run_turn", fake_agy_cold)
        monkeypatch.setattr(orch.agy, "run_warm_turn", fake_agy_warm)
        monkeypatch.setattr(orch.agy, "reset_warm_session", fake_reset_warm)

        # Turn 1: BOTH seats must auto-compact before answering!
        orch.send_message(room_id=rid, prompt="Continue H-Net", wait_seconds=10)
        assert codex_compacts[0] == 1
        assert agy_compacts[0] == 1
        assert agy_resets[0] >= 1

        # Verify AGY preserved its compact_baseline after Turn 1's cumulative usage update!
        agy_sess = log.get_seat_session(rid, "antigravity")
        assert agy_sess is not None
        assert agy_sess["last_usage"].get("compact_baseline", {}).get("total_tokens") == 9_955_114

        # Turn 2: Post-compact delta is tiny (245k for AGY, 16% for Codex) -> MUST NOT re-compact!
        orch.send_message(room_id=rid, prompt="Next tiny check", wait_seconds=10)
        assert codex_compacts[0] == 1
        assert agy_compacts[0] == 1

        # Verify `auto_compact=False` disables auto-compaction even above threshold
        log.ensure_room(room_id=rid, auto_compact=False)
        log.update_seat_session_meta(
            rid,
            "codex",
            last_usage={
                "total_tokens": 400_000_000,
                "last": {"totalTokens": 230_000, "inputTokens": 230_000},
                "modelContextWindow": 258_400,
            },
        )
        orch.send_message(room_id=rid, prompt="Do not auto-compact", wait_seconds=10)
        assert codex_compacts[0] == 1
    finally:
        orch.close()
        log.close()


def test_autopilot_unit_helpers_baseline_and_signal_parsing() -> None:
    sig = parse_seat_signal(
        'Work done.\n`[CONCILE_STATUS status=handoff to=@codex reason="verify blind panel"]`',
        handle="antigravity",
        enabled_handles=["antigravity", "codex"],
        mode="chat",
    )
    assert sig == {"status": "handoff", "to": ["codex"], "reason": "verify blind panel", "explicit": True}

    prev = {"total_tokens": 9_955_114, "cache_read_tokens": 201_799_051}
    assert should_auto_compact("antigravity", prev, now=1000.0)[0] is True
    after = with_compact_baseline(prev, None, seq=212, now=1000.0)
    assert should_auto_compact("antigravity", after, last_projected_seq=212, now=1010.0)[0] is False
    next_turn = preserve_compact_baseline(after, {"total_tokens": 10_200_000, "cache_read_tokens": 202_000_000})
    assert should_auto_compact("antigravity", next_turn, last_projected_seq=216, now=2000.0)[0] is False
    huge_turn = preserve_compact_baseline(after, {"total_tokens": 14_000_000, "cache_read_tokens": 202_000_000})
    assert should_auto_compact("antigravity", huge_turn, last_projected_seq=220, now=2000.0)[0] is True


def test_autopilot_done_plus_discuss_stagnates_instead_of_looping_to_max_rounds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P0-1: One seat saying done while the other stays in discuss must hit stagnation early."""
    ws = tmp_path / "ws"
    ws.mkdir()
    log = EventLog(tmp_path / "concile.db")
    orch = ConcileOrchestrator(log)
    try:
        room = log.create_room(
            title="DoneDiscussStag",
            workspace_path=str(ws),
            seat_configs=_two_seat_configs(),
            default_access_mode="full-access",
            auto_mode="complete",
            auto_max_rounds=10,
        )
        rid = room["room_id"]

        def agy_always_done(prompt: str, **kw: Any) -> Dict[str, Any]:
            return {
                "response": 'My part is done.\n[CONCILE_STATUS status=done reason="finished"]',
                "thread_id": "agy-p01",
                "transport": "agy_warm",
                "model": "gemini-4-neon",
            }

        def codex_always_discuss(prompt: str, **kw: Any) -> Dict[str, Any]:
            return {
                "response": 'Still blocked, need discussion.\n[CONCILE_STATUS status=discuss to=@antigravity reason="same blocker"]',
                "thread_id": "codex-p01",
                "transport": "codex_mock",
                "model": "gpt-6.2-astra",
            }

        monkeypatch.setattr(orch.agy, "run_warm_turn", agy_always_done)
        monkeypatch.setattr(orch.agy, "run_turn", agy_always_done)
        monkeypatch.setattr(orch.codex, "run_turn", codex_always_discuss)

        res = orch.send_message(room_id=rid, prompt="Resolve task", wait_seconds=15)
        assert res["autopilot"]["stop_reason"] == "stagnation"
        assert res["autopilot"]["rounds"] <= 3
    finally:
        orch.close()
        log.close()


def test_auto_compact_cooldown_and_failure_semantics(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P0-2 & P0-3: Cooldown stops thrashing; failed compact never fakes success or erases AGY token debt."""
    # Unit: cooldown holds for 300s even if seq advances, except >=90% emergency after >=60s.
    codex_80 = {
        "total_tokens": 200_000_000,
        "last": {"totalTokens": 206_720},  # 80% of 258,400
        "modelContextWindow": 258_400,
        "compact_baseline": {"total_tokens": 200_000_000, "cache_read_tokens": 0, "compacted_at": 1000.0, "seq": 10},
    }
    assert should_auto_compact("codex", codex_80, last_projected_seq=14, now=1030.0)[0] is False
    assert should_auto_compact("codex", codex_80, last_projected_seq=14, now=1250.0)[0] is False
    assert should_auto_compact("codex", codex_80, last_projected_seq=14, now=1305.0)[0] is True

    codex_92 = {
        **codex_80,
        "last": {"totalTokens": 238_000},  # 92% of 258,400
    }
    assert should_auto_compact("codex", codex_92, last_projected_seq=14, now=1030.0)[0] is False
    assert should_auto_compact("codex", codex_92, last_projected_seq=14, now=1065.0)[0] is True

    # Unit: failure cooldown never creates compact_baseline or wipes AGY debt; re-enables after 300s.
    agy_debt = {"total_tokens": 9_955_114, "cache_read_tokens": 201_799_051}
    failed = with_compact_failure_cooldown(agy_debt, now=2000.0)
    assert "compact_baseline" not in failed
    assert failed["compact_failed_at"] == 2000.0
    assert should_auto_compact("antigravity", failed, now=2100.0)[0] is False
    assert should_auto_compact("antigravity", failed, now=2305.0)[0] is True

    # Integration: failed pre-turn compact records compact_failed_at, NOT last.compacted or compact_baseline.
    log = EventLog(tmp_path / "concile.db")
    orch = ConcileOrchestrator(log)
    try:
        room = log.create_room(
            title="CompactFailRoom",
            workspace_path=str(tmp_path),
            seat_configs=_two_seat_configs(),
            default_access_mode="full-access",
            auto_compact=True,
        )
        rid = room["room_id"]
        log.upsert_seat_session(rid, "codex", external_thread_id="codex-fail-1", transport="codex_app_server_stdio")
        log.update_seat_session_meta(
            rid,
            "codex",
            last_usage={"total_tokens": 50_000_000, "last": {"totalTokens": 220_000}, "modelContextWindow": 258_400},
        )
        log.upsert_seat_session(rid, "antigravity", external_thread_id="agy-fail-1", transport="agy_warm_stream_json")
        log.update_seat_session_meta(
            rid,
            "antigravity",
            last_usage={"total_tokens": 9_900_000, "cache_read_tokens": 200_000_000},
        )
        compact_attempts = {"codex": 0, "antigravity": 0}

        def fake_codex(prompt: str, **kw: Any) -> Dict[str, Any]:
            if (kw.get("slash_command") or {}).get("name") == "compact":
                compact_attempts["codex"] += 1
                raise RuntimeError("compact RPC 503")
            return {
                "response": "Still answered.",
                "thread_id": "codex-fail-1",
                "transport": "codex_mock",
                "model": "gpt-6.2-astra",
                "usage": {"total_tokens": 50_001_000, "last": {"totalTokens": 221_000}, "modelContextWindow": 258_400},
            }

        def fake_agy_cold(prompt: str, **kw: Any) -> Dict[str, Any]:
            if prompt.strip() == "/compact":
                compact_attempts["antigravity"] += 1
                raise RuntimeError("agy compact timeout")
            return {"response": "AGY cold.", "thread_id": "agy-fail-1", "transport": "agy_print", "model": "gemini-4-neon"}

        def fake_agy_warm(prompt: str, **kw: Any) -> Dict[str, Any]:
            return {
                "response": "AGY answered.",
                "thread_id": "agy-fail-1",
                "transport": "agy_warm_stream_json",
                "model": "gemini-4-neon",
                "usage": {"total_tokens": 9_950_000, "cache_read_tokens": 200_500_000},
            }

        monkeypatch.setattr(orch.codex, "run_turn", fake_codex)
        monkeypatch.setattr(orch.agy, "run_turn", fake_agy_cold)
        monkeypatch.setattr(orch.agy, "run_warm_turn", fake_agy_warm)

        orch.send_message(room_id=rid, prompt="Turn 1", wait_seconds=10)
        assert compact_attempts == {"codex": 1, "antigravity": 1}

        c_sess = log.get_seat_session(rid, "codex")
        a_sess = log.get_seat_session(rid, "antigravity")
        assert c_sess is not None and a_sess is not None
        assert "compact_baseline" not in c_sess["last_usage"]
        assert c_sess["last_usage"].get("last", {}).get("compacted") is not True
        assert c_sess["last_usage"].get("compact_failed_at", 0) > 0
        assert "compact_baseline" not in a_sess["last_usage"]
        assert a_sess["last_usage"].get("compact_failed_at", 0) > 0

        # Turn 2 immediately within cooldown must NOT re-attempt compact.
        orch.send_message(room_id=rid, prompt="Turn 2", wait_seconds=10)
        assert compact_attempts == {"codex": 1, "antigravity": 1}
    finally:
        orch.close()
        log.close()


def test_auto_compact_skips_non_native_providers_and_propagates_stale_lease(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P1-5: Non-native providers never auto-compact; StaleLeaseOwnerError inside compact is not swallowed."""
    huge_usage = {"total_tokens": 25_000_000, "cache_read_tokens": 300_000_000}
    for prov in ("claude", "pi", "hermes", "opencode", "acp", "hermes_acp"):
        assert should_auto_compact(prov, huge_usage, now=1000.0) == (False, "")

    log = EventLog(tmp_path / "concile.db")
    orch = ConcileOrchestrator(log)
    try:
        room = log.create_room(
            title="FenceCompactRoom",
            workspace_path=str(tmp_path),
            seat_configs=[_two_seat_configs()[1]],  # codex only
            default_access_mode="full-access",
            auto_compact=True,
        )
        rid = room["room_id"]
        log.upsert_seat_session(rid, "codex", external_thread_id="codex-fence-1", transport="codex_app_server_stdio")
        log.update_seat_session_meta(
            rid,
            "codex",
            last_usage={"total_tokens": 100_000_000, "last": {"totalTokens": 230_000}, "modelContextWindow": 258_400},
        )
        main_turn_called = [False]

        def fake_codex(prompt: str, **kw: Any) -> Dict[str, Any]:
            if (kw.get("slash_command") or {}).get("name") == "compact":
                assert callable(kw.get("on_mutating_send"))
                raise StaleLeaseOwnerError("lost fence during compact")
            main_turn_called[0] = True
            return {"response": "Should not run", "thread_id": "codex-fence-1", "transport": "codex_mock", "model": "gpt-6.2-astra"}

        monkeypatch.setattr(orch.codex, "run_turn", fake_codex)
        res = orch.send_message(room_id=rid, prompt="Run guarded turn", wait_seconds=10)
        assert main_turn_called[0] is False
        assert res["run"]["seat_states"]["codex"]["status"] == "error"
        assert "lost fence during compact" in res["run"]["seat_states"]["codex"]["error"]
    finally:
        orch.close()
        log.close()


def test_autopilot_explicit_mention_scoping_and_handoff_expansion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P1-6: Explicit @codex does not wake unmentioned @antigravity unless @codex explicitly hands off."""
    ws = tmp_path / "ws"
    ws.mkdir()
    log = EventLog(tmp_path / "concile.db")
    orch = ConcileOrchestrator(log)
    try:
        room = log.create_room(
            title="MentionScopeRoom",
            workspace_path=str(ws),
            seat_configs=_two_seat_configs(),
            default_access_mode="full-access",
            auto_mode="complete",
            auto_max_rounds=5,
        )
        rid = room["room_id"]
        agy_calls = [0]
        codex_calls = [0]

        def fake_agy(prompt: str, **kw: Any) -> Dict[str, Any]:
            agy_calls[0] += 1
            return {
                "response": 'Reviewed and approved.\n[CONCILE_STATUS status=done reason="reviewed"]',
                "thread_id": "agy-m1",
                "transport": "agy_warm",
                "model": "gemini-4-neon",
            }

        def fake_codex_solo(prompt: str, **kw: Any) -> Dict[str, Any]:
            codex_calls[0] += 1
            return {
                "response": 'Typo fixed.\n[CONCILE_STATUS status=done reason="fixed typo"]',
                "thread_id": "codex-m1",
                "transport": "codex_mock",
                "model": "gpt-6.2-astra",
            }

        monkeypatch.setattr(orch.agy, "run_warm_turn", fake_agy)
        monkeypatch.setattr(orch.agy, "run_turn", fake_agy)
        monkeypatch.setattr(orch.codex, "run_turn", fake_codex_solo)

        res_solo = orch.send_message(room_id=rid, prompt="@codex fix typo", wait_seconds=15)
        assert res_solo["autopilot"]["rounds"] == 1
        assert res_solo["autopilot"]["stop_reason"] == "quorum_done"
        assert codex_calls[0] == 1
        assert agy_calls[0] == 0

        # Now explicit handoff from @codex to @antigravity wakes @antigravity in Round 2.
        def fake_codex_handoff(prompt: str, **kw: Any) -> Dict[str, Any]:
            codex_calls[0] += 1
            return {
                "response": 'Patch applied, please verify.\n[CONCILE_STATUS status=handoff to=@antigravity reason="verify patch"]',
                "thread_id": "codex-m1",
                "transport": "codex_mock",
                "model": "gpt-6.2-astra",
            }

        monkeypatch.setattr(orch.codex, "run_turn", fake_codex_handoff)
        res_ho = orch.send_message(room_id=rid, prompt="@codex apply patch", wait_seconds=15)
        assert res_ho["autopilot"]["rounds"] == 2
        assert res_ho["autopilot"]["stop_reason"] == "quorum_done"
        assert agy_calls[0] == 1
    finally:
        orch.close()
        log.close()


def test_autopilot_per_seat_stop_and_unrelated_run_id_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P1-7: Per-seat stop halts autopilot cleanly (no resurrection); unrelated run_id stop does not cancel."""
    ws = tmp_path / "ws"
    ws.mkdir()
    log = EventLog(tmp_path / "concile.db")
    orch = ConcileOrchestrator(log)
    try:
        room = log.create_room(
            title="SeatStopRoom",
            workspace_path=str(ws),
            seat_configs=_two_seat_configs(),
            default_access_mode="full-access",
            auto_mode="complete",
            auto_max_rounds=5,
        )
        rid = room["room_id"]
        codex_entered = threading.Event()
        codex_release = threading.Event()
        codex_calls = [0]

        def fake_agy(prompt: str, **kw: Any) -> Dict[str, Any]:
            return {
                "response": 'Continuing work.\n[CONCILE_STATUS status=continue reason="more work"]',
                "thread_id": "agy-ss1",
                "transport": "agy_warm",
                "model": "gemini-4-neon",
            }

        def fake_codex(prompt: str, **kw: Any) -> Dict[str, Any]:
            codex_calls[0] += 1
            codex_entered.set()
            codex_release.wait(timeout=5.0)
            if kw.get("cancellation_requested") and kw["cancellation_requested"]():
                raise TurnCancelledError("Stopped by user.")
            return {
                "response": 'Done.\n[CONCILE_STATUS status=done reason="done"]',
                "thread_id": "codex-ss1",
                "transport": "codex_mock",
                "model": "gpt-6.2-astra",
            }

        monkeypatch.setattr(orch.agy, "run_warm_turn", fake_agy)
        monkeypatch.setattr(orch.agy, "run_turn", fake_agy)
        monkeypatch.setattr(orch.codex, "run_turn", fake_codex)

        orch.send_message(room_id=rid, prompt="Start work", wait_seconds=0)
        assert codex_entered.wait(timeout=5.0)
        # Unrelated run_id must NOT stop our active autopilot session.
        orch.stop_room_run(rid, run_id="run_unrelated_999")
        with orch._run_lock:
            sessions = orch._autopilot_sessions.get(rid, [])
            assert len(sessions) == 1 and not sessions[0]["cancel_ev"].is_set()

        # Per-seat stop on @codex must halt autopilot with user_stop instead of waking @codex in Round 2!
        orch.stop_room_run(rid, seat_handles=["codex"])
        codex_release.set()

        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            evs = log.list_events(rid, limit=30)
            if any(e.get("metadata", {}).get("reason_code") == "user_stop" for e in evs):
                break
            time.sleep(0.05)
        assert codex_calls[0] == 1
        assert any(e.get("metadata", {}).get("reason_code") == "user_stop" for e in log.list_events(rid, limit=30))
    finally:
        orch.close()
        log.close()


def test_autopilot_explicit_done_overrides_dissent_and_consensus_crosscheck() -> None:
    """P2-8: Explicit signals beat keyword dissent; parallel chat Round 1 in consensus requires Round 2 cross-check."""
    res_r1 = [
        {"handle": "antigravity", "ok": True, "text": 'No failure left.\n[CONCILE_STATUS status=done reason="verified"]'},
        {"handle": "codex", "ok": True, "text": 'Zero errors found.\n[CONCILE_STATUS status=done reason="verified"]'},
    ]
    # In complete mode, unanimous explicit done closes immediately even if heuristic dissent says detected=True.
    dec_complete = evaluate_autopilot_round(
        auto_mode="complete",
        round_num=1,
        max_rounds=5,
        results=res_r1,
        enabled_handles=["antigravity", "codex"],
        done_seats=set(),
        dissent={"detected": True, "notes": ["keyword heuristic"]},
        workspace_changed=False,
        no_progress_streak=0,
        phase="chat",
    )
    assert dec_complete["action"] == "stop_done"
    assert dec_complete["reason_code"] == "quorum_done"

    # In consensus mode, parallel Round 1 (`phase="chat"`) with 2 seats requires a cross-check Round 2!
    dec_cons_r1 = evaluate_autopilot_round(
        auto_mode="consensus",
        round_num=1,
        max_rounds=5,
        results=res_r1,
        enabled_handles=["antigravity", "codex"],
        done_seats=set(),
        dissent={"detected": False, "notes": []},
        workspace_changed=False,
        no_progress_streak=0,
        phase="chat",
    )
    assert dec_cons_r1["action"] == "continue_discuss"
    assert dec_cons_r1["next_mode"] == "discuss"

    dec_cons_r2 = evaluate_autopilot_round(
        auto_mode="consensus",
        round_num=2,
        max_rounds=5,
        results=res_r1,
        enabled_handles=["antigravity", "codex"],
        done_seats=dec_cons_r1["done_seats"],
        dissent={"detected": False, "notes": []},
        workspace_changed=False,
        no_progress_streak=0,
        phase="discuss",
    )
    assert dec_cons_r2["action"] == "stop_done"
    assert dec_cons_r2["reason_code"] == "quorum_consensus"


def test_autopilot_worktree_edits_count_as_progress(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P2-10: Edits inside a seat's isolated worktree count as workspace progress (no false stagnation)."""
    ws_root = tmp_path / "root_ws"
    ws_codex = tmp_path / "codex_wt"
    ws_root.mkdir()
    ws_codex.mkdir()
    log = EventLog(tmp_path / "concile.db")
    orch = ConcileOrchestrator(log)
    try:
        room = log.create_room(
            title="WorktreeAutoRoom",
            workspace_path=str(ws_root),
            seat_configs=[_two_seat_configs()[1]],  # codex only
            default_access_mode="full-access",
            auto_mode="complete",
            auto_max_rounds=6,
        )
        rid = room["room_id"]
        monkeypatch.setattr(orch, "_seat_execution_scope", lambda _room, _cfg: (str(ws_codex), "full-access"))
        step = [0]

        def fake_codex(prompt: str, **kw: Any) -> Dict[str, Any]:
            step[0] += 1
            # Edit ONLY inside the seat's worktree, never ws_root!
            (ws_codex / f"change_{step[0]}.txt").write_text(f"step {step[0]}\n", encoding="utf-8")
            if step[0] < 4:
                return {
                    "response": f'Step {step[0]} written in worktree.\n[CONCILE_STATUS status=continue reason="step {step[0]}"]',
                    "thread_id": "codex-wt1",
                    "transport": "codex_mock",
                    "model": "gpt-6.2-astra",
                }
            return {
                "response": 'All 4 worktree steps complete.\n[CONCILE_STATUS status=done reason="done"]',
                "thread_id": "codex-wt1",
                "transport": "codex_mock",
                "model": "gpt-6.2-astra",
            }

        monkeypatch.setattr(orch.codex, "run_turn", fake_codex)
        res = orch.send_message(room_id=rid, prompt="Do 4 worktree steps", wait_seconds=15)
        assert res["autopilot"]["rounds"] == 4
        assert res["autopilot"]["stop_reason"] == "quorum_done"
    finally:
        orch.close()
        log.close()


def test_codex_no_cumulative_fallthrough_session_reset_and_trailing_strip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P2-11 & P3-14: Codex ctx_win never falls through; SessionResumeError clears stale baseline; trailing-only strip."""
    codex_zero_last = {
        "total_tokens": 50_000_000,
        "last": {"totalTokens": 0},
        "modelContextWindow": 258_400,
    }
    assert should_auto_compact("codex", codex_zero_last, now=1000.0) == (False, "")

    sample = 'Docs mention `[CONCILE_STATUS status=done]` inline.\nAll checks pass.\n[CONCILE_STATUS status=done reason="ok"]'
    stripped = strip_control_footer(sample)
    assert "`[CONCILE_STATUS status=done]`" in stripped
    assert 'reason="ok"' not in stripped

    # SessionResumeError must NOT copy the dead session's compact_baseline to the new session!
    log = EventLog(tmp_path / "concile.db")
    orch = ConcileOrchestrator(log)
    try:
        room = log.create_room(
            title="ResumeResetRoom",
            workspace_path=str(tmp_path),
            seat_configs=[_two_seat_configs()[1]],
            default_access_mode="full-access",
            auto_compact=False,
        )
        rid = room["room_id"]
        log.upsert_seat_session(rid, "codex", external_thread_id="dead-tid", transport="codex_app_server_stdio")
        log.update_seat_session_meta(
            rid,
            "codex",
            last_usage={
                "total_tokens": 50_000_000,
                "compact_baseline": {"total_tokens": 50_000_000, "cache_read_tokens": 0, "compacted_at": 100.0, "seq": 1},
            },
        )
        attempts = [0]

        def fake_codex(prompt: str, **kw: Any) -> Dict[str, Any]:
            attempts[0] += 1
            if kw.get("thread_id") == "dead-tid":
                raise SessionResumeError("thread gone")
            return {
                "response": "Fresh session reply.",
                "thread_id": "fresh-tid",
                "transport": "codex_mock",
                "model": "gpt-6.2-astra",
                "usage": {"total_tokens": 500, "last": {"totalTokens": 500}, "modelContextWindow": 258_400},
            }

        monkeypatch.setattr(orch.codex, "run_turn", fake_codex)
        orch.send_message(room_id=rid, prompt="Recover session", wait_seconds=10)
        assert attempts[0] == 2
        fresh_sess = log.get_seat_session(rid, "codex")
        assert fresh_sess is not None
        assert fresh_sess["external_thread_id"] == "fresh-tid"
        assert "compact_baseline" not in fresh_sess["last_usage"]
    finally:
        orch.close()
        log.close()
