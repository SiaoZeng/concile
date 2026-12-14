"""Tests for Concile Autopilot (consensus/complete loops, Andon stops, Quorum) & Auto-Compact."""

from __future__ import annotations

import threading
import time
from pathlib import Path
from typing import Any, Dict, List

import pytest

from concile.dispatch_models import SendRequest
from concile.autopilot import (
    build_autopilot_instruction,
    clamp_auto_max_rounds,
    evaluate_autopilot_round,
    explicit_stop_decision,
    parse_seat_signal,
    preserve_compact_baseline,
    round_cap_label,
    should_auto_compact,
    strip_control_footer,
    with_compact_baseline,
    with_compact_failure_cooldown,
)
from concile.event_log import EventLog
from concile.execution_ledger import StaleLeaseOwnerError
from concile.orchestrator import ConcileOrchestrator
from concile.providers import registry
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
        assert room["auto_mode"] == "complete"
        assert room["auto_max_rounds"] == 0
        assert room["auto_compact"] is True

        updated = log.ensure_room(
            room_id=room["room_id"],
            auto_mode="complete",
            auto_max_rounds=999,  # clamped to 120
            auto_compact=False,
        )
        assert updated["auto_mode"] == "complete"
        assert updated["auto_max_rounds"] == 120
        assert updated["auto_compact"] is False

        forked = log.fork_room(room["room_id"], title="ForkedAuto")
        assert forked["auto_mode"] == "complete"
        assert forked["auto_max_rounds"] == 120
        assert forked["auto_compact"] is False
    finally:
        log.close()


def test_room_unlimited_auto_max_rounds_persists_and_forks(tmp_path: Path) -> None:
    """`auto_max_rounds=0` (no round cap) is stored as 0, never mistaken for "unset" and replaced by 12."""
    log = EventLog(tmp_path / "concile.db")
    try:
        room = log.create_room(title="Unlimited", workspace_path=str(tmp_path), seat_configs=_two_seat_configs(),
                               default_access_mode="full-access", auto_max_rounds=0)
        assert room["auto_max_rounds"] == 0
        # An update that does not name the field keeps the unlimited cap.
        kept = log.ensure_room(room_id=room["room_id"], auto_mode="complete")
        assert kept["auto_max_rounds"] == 0
        assert log.get_room(room["room_id"])["auto_max_rounds"] == 0
        assert log.fork_room(room["room_id"], title="ForkedUnlimited")["auto_max_rounds"] == 0
        # Only explicit zero can remove the cap. Preserve the old minimum for negatives.
        assert log.ensure_room(room_id=room["room_id"], auto_max_rounds=-3)["auto_max_rounds"] == 1
        assert log.ensure_room(room_id=room["room_id"], auto_max_rounds=60)["auto_max_rounds"] == 60
        for invalid in (False, 0.3, "no limit"):
            assert log.ensure_room(room_id=room["room_id"], auto_max_rounds=invalid)["auto_max_rounds"] == 60
    finally:
        log.close()


@pytest.mark.parametrize("raw, expected", [
    (False, 12), (" 0", 12), (0.5, 12), (-0.3, 12), ("  ", 12), ("0.3", 12), (float("inf"), 12),
    (None, 12), ("", 12), ("x", 12), (True, 12), (0, 0), ("0", 0), (-5, 1), (60, 60), (120, 120), (500, 120),
])
def test_clamp_auto_max_rounds(raw: Any, expected: int) -> None:
    assert clamp_auto_max_rounds(raw) == expected


def test_unlimited_round_cap_never_trips_max_rounds() -> None:
    """With `max_rounds=0` a progressing session continues past any round number; texts show `∞`."""
    results = [{"handle": "codex", "ok": True,
                "text": 'Parser done.\n[CONCILE_STATUS status=continue reason="implement the printer next"]'}]
    for max_rounds, round_num, expect_stop in ((0, 500, False), (120, 119, False), (120, 120, True), (5, 5, True)):
        dec = evaluate_autopilot_round(
            auto_mode="complete", round_num=round_num, max_rounds=max_rounds, results=results,
            enabled_handles=["codex"], done_seats=set(), dissent=None, workspace_changed=True, no_progress_streak=0,
        )
        assert (dec["reason_code"] == "max_rounds") is expect_stop, (max_rounds, round_num, dec)
    dec = evaluate_autopilot_round(
        auto_mode="complete", round_num=7, max_rounds=0, results=results, enabled_handles=["codex"],
        done_seats=set(), dissent=None, workspace_changed=True, no_progress_streak=0,
    )
    assert dec["action"] == "continue_work"
    assert "8/\u221e" in dec["reason_text"]
    assert round_cap_label(0) == "\u221e" and round_cap_label(30) == "30"
    footer = build_autopilot_instruction("complete", round_num=3, max_rounds=0, phase="chat", peer_handles=[])
    assert "Autopilot Round 3/\u221e" in footer


def test_unlimited_round_cap_still_stops_on_stagnation() -> None:
    """No round cap does not mean no stop: repeated prose-only rounds still trip the stagnation Andon."""
    results = [{"handle": "codex", "ok": True, "text": 'Working.\n[CONCILE_STATUS status=continue reason="same"]'}]
    streak, sig, stop = 0, "", None
    for rnd in range(1, 10):
        dec = evaluate_autopilot_round(
            auto_mode="complete", round_num=rnd, max_rounds=0, results=results, enabled_handles=["codex"],
            done_seats=set(), dissent=None, workspace_changed=False, no_progress_streak=streak, prev_progress_sig=sig,
        )
        if dec["action"] == "stop_andon":
            stop = (rnd, dec["reason_code"])
            break
        streak, sig = dec["no_progress_streak"], dec.get("progress_sig", "")
    assert stop is not None and stop[1] == "stagnation"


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

        res = orch.send_message(SendRequest(room_id=rid, prompt="Choose architecture A or B", wait_seconds=15))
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

        res = orch.send_message(SendRequest(room_id=rid, prompt="Continue until H-Net is ready", wait_seconds=15))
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

        res_stag = orch.send_message(SendRequest(room_id=r_stag["room_id"], prompt="Work on it", wait_seconds=15))
        assert res_stag["autopilot"]["stop_reason"] == "stagnation"
        assert res_stag["autopilot"]["rounds"] == 2

        # 2. Explicit `need_human` Andon stops immediately after round 1
        question = "Choose the final export?"
        reason = "Ä" * (266 - len(question)) + question

        def ask_human(prompt: str, **kw: Any) -> Dict[str, Any]:
            return {
                "response": f'Export prepared.\n[CONCILE_STATUS status=need_human reason="{reason}"]',
                "thread_id": str(kw.get("conversation_id") or kw.get("thread_id") or "tid-idle"),
                "transport": "mock",
                "model": "mock",
            }

        monkeypatch.setattr(orch.agy, "run_warm_turn", ask_human)
        monkeypatch.setattr(orch.agy, "run_turn", ask_human)
        res_human = orch.send_message(SendRequest(room_id=r_stag["room_id"], prompt="Prepare release", wait_seconds=15))
        assert res_human["autopilot"]["stop_reason"] == "need_human"
        assert res_human["autopilot"]["rounds"] == 1
        events = log.list_events(r_stag["room_id"])
        pause = next(e for e in events if e["metadata"].get("reason_code") == "need_human")
        assert reason in pause["content"] and pause["metadata"]["resumable"] is False
        assert any(e["metadata"].get("autopilot", {}).get("reason") == reason
                   for e in events if e["kind"] == "proposal")

        # 3. A provider usage limit parks only that seat: the other one keeps working (here into stagnation)
        limited_calls = [0]

        def rate_limited(prompt: str, **kw: Any) -> Dict[str, Any]:
            limited_calls[0] += 1
            raise RuntimeError("You've hit your usage limit. Try again at Dec 3rd, 2026 8:19 PM.")

        monkeypatch.setattr(orch.codex, "run_turn", rate_limited)
        monkeypatch.setattr(orch.agy, "run_warm_turn", idle_seat)
        monkeypatch.setattr(orch.agy, "run_turn", idle_seat)
        res_lim = orch.send_message(SendRequest(room_id=r_stag["room_id"], prompt="Keep going", wait_seconds=15))
        assert res_lim["autopilot"]["stop_reason"] == "stagnation"
        assert limited_calls[0] == 1  # parked after round 1; its past reset time never wakes it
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
        out = orch.send_message(SendRequest(room_id=rid, prompt="Run autopilot", wait_seconds=0))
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

        res = orch.send_message(SendRequest(room_id=room["room_id"], prompt="Quick question", wait_seconds=10))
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
        log.upsert_seat_session(rid, "antigravity", external_thread_id="agy-full-1", transport="agy_acp_stdio")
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

        def fake_agy_acp(prompt: str, **kw: Any) -> Dict[str, Any]:
            if prompt.strip() == "/compact":
                # Native ACP compaction: a command in the same session (strict resume), not a model message.
                assert kw.get("allow_slash_commands") and kw.get("strict_resume")
                assert kw.get("conversation_id") == "agy-full-1"
                agy_compacts[0] += 1
                return {"response": "", "thread_id": "agy-full-1", "transport": "agy_acp_stdio",
                        "model": "gemini-4-neon", "compact_confirmed": True}
            return {
                "response": "AGY reply after compact.",
                "thread_id": "agy-full-1",
                "transport": "agy_acp_stdio",
                "model": "gemini-4-neon",
                "usage": {"total_tokens": 10_200_000, "cache_read_tokens": 202_100_000},
            }

        monkeypatch.setattr(orch.codex, "run_turn", fake_codex)
        monkeypatch.setattr(orch.agy, "run_acp_turn", fake_agy_acp)
        assert orch.instances.seat_instance(_two_seat_configs()[0]).capabilities.native_compact is True

        # Turn 1: BOTH seats must auto-compact before answering!
        orch.send_message(SendRequest(room_id=rid, prompt="Continue H-Net", wait_seconds=10))
        assert codex_compacts[0] == 1
        assert agy_compacts[0] == 1

        # Verify AGY preserved its compact_baseline after Turn 1's cumulative usage update!
        agy_sess = log.get_seat_session(rid, "antigravity")
        assert agy_sess is not None
        assert agy_sess["last_usage"].get("compact_baseline", {}).get("total_tokens") == 9_955_114

        # Turn 2: Post-compact delta is tiny (245k for AGY, 16% for Codex) -> MUST NOT re-compact!
        orch.send_message(SendRequest(room_id=rid, prompt="Next tiny check", wait_seconds=10))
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
        orch.send_message(SendRequest(room_id=rid, prompt="Do not auto-compact", wait_seconds=10))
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

        res = orch.send_message(SendRequest(room_id=rid, prompt="Resolve task", wait_seconds=15))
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
        log.upsert_seat_session(rid, "antigravity", external_thread_id="agy-fail-1", transport="agy_acp_stdio")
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

        def fake_agy_acp(prompt: str, **kw: Any) -> Dict[str, Any]:
            if prompt.strip() == "/compact":
                compact_attempts["antigravity"] += 1
                raise RuntimeError("agy compact timeout")
            return {
                "response": "AGY answered.",
                "thread_id": "agy-fail-1",
                "transport": "agy_acp_stdio",
                "model": "gemini-4-neon",
                "usage": {"total_tokens": 9_950_000, "cache_read_tokens": 200_500_000},
            }

        monkeypatch.setattr(orch.codex, "run_turn", fake_codex)
        monkeypatch.setattr(orch.agy, "run_acp_turn", fake_agy_acp)

        orch.send_message(SendRequest(room_id=rid, prompt="Turn 1", wait_seconds=10))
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
        orch.send_message(SendRequest(room_id=rid, prompt="Turn 2", wait_seconds=10))
        assert compact_attempts == {"codex": 1, "antigravity": 1}
    finally:
        orch.close()
        log.close()


def _run_manual_compact(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, seat: Dict[str, Any],
                        transport: str) -> Dict[str, Any]:
    """One user-typed `/compact` on a single seat with high prior usage; records prompts, slash payloads and
    warm-session resets."""
    from concile.providers.oneshot_drivers import AntigravitySeatSession
    from concile.providers.codex.session import CodexSeatSession

    log = EventLog(tmp_path / "concile.db")
    orch = ConcileOrchestrator(log)
    seen: Dict[str, Any] = {"prompts": [], "slash": [], "allow_slash": [], "resets": []}
    try:
        rid = log.create_room(title="ManualCompact", workspace_path=str(tmp_path), seat_configs=[seat],
                              default_access_mode="full-access", auto_compact=False)["room_id"]
        handle = seat["handle"]
        log.upsert_seat_session(rid, handle, external_thread_id="th-1", transport=transport)
        log.update_seat_session_meta(rid, handle, last_usage={"total_tokens": 9_000_000, "input_tokens": 8_000_000})

        def fake(prompt: str, **kw: Any) -> Dict[str, Any]:
            seen["prompts"].append(prompt)
            seen["slash"].append(kw.get("slash_command"))
            seen["allow_slash"].append(kw.get("allow_slash_commands"))
            return {"response": "", "thread_id": "th-1", "transport": transport, "model": seat["model"],
                    "compact_confirmed": transport == "agy_acp_stdio",
                    "usage": {"total_tokens": 9_100_000, "input_tokens": 8_050_000}}

        for name in ("run_turn", "run_warm_turn", "run_acp_turn"):
            monkeypatch.setattr(orch.agy, name, fake)
        monkeypatch.setattr(orch.codex, "run_turn", fake)
        for cls in (AntigravitySeatSession, CodexSeatSession):
            monkeypatch.setattr(cls, "reset_warm_session", lambda self, run_key: seen["resets"].append(run_key))
        res = orch.send_message(SendRequest(room_id=rid, prompt="/compact focus on decisions", wait_seconds=10))
        assert res["run"]["status"] == "completed", res["run"]
        seen["usage"] = log.get_seat_session(rid, handle)["last_usage"]
        return seen
    finally:
        orch.close()
        log.close()


def test_manual_compact_on_stream_json_agy_runs_the_prompt_template(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A user-typed `/compact` follows the seat instance's verified capability, not the provider id: on agy's
    stream-json a `/compact` prompt reaches the model as a regular message and the context is not compacted
    (agy 1.5.25, real turns, 3L), so the seat gets the prompt template like Claude, Concile records no compaction
    baseline and keeps the warm process."""
    monkeypatch.setenv("CONCILE_AGY_TRANSPORT", "stream-json")
    seen = _run_manual_compact(tmp_path, monkeypatch, _two_seat_configs()[0], "agy_warm_stream_json")
    assert len(seen["prompts"]) == 1 and not seen["prompts"][0].lstrip().startswith("/compact")
    assert "COMPACT MODE (`/compact`)" in seen["prompts"][0] and seen["allow_slash"] == [False]
    assert "compact_baseline" not in seen["usage"] and seen["usage"]["total_tokens"] == 9_100_000
    assert seen["resets"] == []


def test_manual_compact_on_acp_agy_runs_natively_and_records_the_baseline(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CONCILE_AGY_TRANSPORT", raising=False)
    seen = _run_manual_compact(tmp_path, monkeypatch, _two_seat_configs()[0], "agy_acp_stdio")
    assert seen["prompts"] == ["/compact focus on decisions"] and seen["allow_slash"] == [True]
    assert seen["usage"]["compact_baseline"]["total_tokens"] == 9_100_000
    assert len(seen["resets"]) == 1


def test_manual_compact_on_codex_is_unchanged(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen = _run_manual_compact(tmp_path, monkeypatch, _two_seat_configs()[1], "codex_app_server_stdio")
    assert [s and s.get("name") for s in seen["slash"]] == ["compact"]
    assert seen["usage"]["compact_baseline"]["total_tokens"] == 9_100_000
    assert len(seen["resets"]) == 1


def test_auto_compact_skips_stream_json_agy_seats(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Only `agy acp` compacts natively: on stream-json a `/compact` prompt reaches the model as a regular message
    (agy 1.5.25, verified with real turns, also with `allow_slash_commands` and the `--print=` framing), so the
    registry declares no native compaction and auto-compact never sends one."""
    monkeypatch.setenv("CONCILE_AGY_TRANSPORT", "stream-json")
    caps = registry.capabilities_for("antigravity")
    assert caps.transport == "stream-json" and caps.native_compact is False
    agy_debt = {"total_tokens": 25_000_000, "cache_read_tokens": 300_000_000, "last_turn_input_tokens": 400_000}
    assert should_auto_compact(caps, agy_debt, now=1000.0) == (False, "")

    log = EventLog(tmp_path / "concile.db")
    orch = ConcileOrchestrator(log)
    try:
        room = log.create_room(
            title="StreamJsonAgy",
            workspace_path=str(tmp_path),
            seat_configs=[_two_seat_configs()[0]],  # antigravity only
            default_access_mode="full-access",
            auto_compact=True,
        )
        rid = room["room_id"]
        assert orch.instances.seat_instance(_two_seat_configs()[0]).capabilities.native_compact is False
        log.upsert_seat_session(rid, "antigravity", external_thread_id="agy-sj-1", transport="agy_warm_stream_json")
        log.update_seat_session_meta(rid, "antigravity", last_usage=dict(agy_debt))
        prompts: List[str] = []

        def fake_agy(prompt: str, **kw: Any) -> Dict[str, Any]:
            prompts.append(prompt.strip())
            return {"response": "AGY answered.", "thread_id": "agy-sj-1", "transport": "agy_warm_stream_json",
                    "model": "gemini-4-neon", "usage": {"total_tokens": 25_100_000, "cache_read_tokens": 300_100_000}}

        monkeypatch.setattr(orch.agy, "run_turn", fake_agy)
        monkeypatch.setattr(orch.agy, "run_warm_turn", fake_agy)
        orch.send_message(SendRequest(room_id=rid, prompt="Keep going", wait_seconds=10))
        assert prompts and "/compact" not in prompts
        usage = log.get_seat_session(rid, "antigravity")["last_usage"]
        assert "compact_baseline" not in usage and "compact_failed_at" not in usage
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
        res = orch.send_message(SendRequest(room_id=rid, prompt="Run guarded turn", wait_seconds=10))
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

        res_solo = orch.send_message(SendRequest(room_id=rid, prompt="@codex fix typo", wait_seconds=15))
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
        res_ho = orch.send_message(SendRequest(room_id=rid, prompt="@codex apply patch", wait_seconds=15))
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

        orch.send_message(SendRequest(room_id=rid, prompt="Start work", wait_seconds=0))
        assert codex_entered.wait(timeout=5.0)
        # Unrelated run_id must NOT stop our active autopilot session.
        orch.stop_room_run(rid, run_id="run_unrelated_999")
        with orch.runs.lock:
            sessions = orch.autopilot._sessions.get(rid, [])
            assert len(sessions) == 1 and not sessions[0].cancel_ev.is_set()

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
        monkeypatch.setattr(orch.scopes, "seat_execution_scope", lambda _room, _cfg: (str(ws_codex), "full-access"))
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
        res = orch.send_message(SendRequest(room_id=rid, prompt="Do 4 worktree steps", wait_seconds=15))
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
            auto_mode="off",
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
        orch.send_message(SendRequest(room_id=rid, prompt="Recover session", wait_seconds=10))
        assert attempts[0] == 2
        fresh_sess = log.get_seat_session(rid, "codex")
        assert fresh_sess is not None
        assert fresh_sess["external_thread_id"] == "fresh-tid"
        assert "compact_baseline" not in fresh_sess["last_usage"]
    finally:
        orch.close()
        log.close()


def test_workspace_anchor_scan_cap_hit_separates_from_gitignore_and_hash_stable(tmp_path: Path) -> None:
    """P0-1/P0-2: .gitignore entries never trip scan_cap_hit; overflow trips scan_cap_hit without mtime hash drift."""
    import os
    import subprocess
    from concile.workspace_evidence import capture_workspace_anchor, compare_anchors

    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=str(repo), check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(repo), check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=str(repo), check=True)
    (repo / ".gitignore").write_text(".venv/\n__pycache__/\n", encoding="utf-8")
    (repo / "README.md").write_text("init\n", encoding="utf-8")
    subprocess.run(["git", "add", ".gitignore", "README.md"], cwd=str(repo), check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=str(repo), check=True)

    # Normal Git repo with ignored `.venv`: fail-closed `coverage_incomplete` stays True, but `scan_cap_hit` MUST be False!
    (repo / ".venv").mkdir()
    (repo / ".venv" / "pkg.py").write_text("x = 1\n", encoding="utf-8")
    a1 = capture_workspace_anchor(str(repo), max_files=12)
    assert a1["truncated"] is True
    assert a1["scan_cap_hit"] is False
    cmp_clean = compare_anchors(a1, capture_workspace_anchor(str(repo), max_files=12))
    assert cmp_clean["coverage_incomplete"] is True
    assert cmp_clean["scan_cap_hit"] is False
    assert cmp_clean["changed"] is False

    # Overflow untracked tree beyond walk cap: `scan_cap_hit` flips True, and dir mtime jitter never drifts `anchor_hash`.
    dir_a = repo / "aaa_overflow"
    dir_b = repo / "zzz_tail"
    dir_a.mkdir()
    dir_b.mkdir()
    for i in range(85):
        (dir_a / f"f_{i:03d}.txt").write_text(f"{i}\n", encoding="utf-8")
    (dir_b / "tail.txt").write_text("tail\n", encoding="utf-8")

    b1 = capture_workspace_anchor(str(repo), max_files=10)
    assert b1["scan_cap_hit"] is True
    assert "untracked_dir_mtimes" not in b1
    # Touch directory mtime without altering tracked/observed content
    os.utime(dir_b, (time.time() + 10, time.time() + 10))
    b2 = capture_workspace_anchor(str(repo), max_files=10)
    assert b2["scan_cap_hit"] is True
    assert b1["anchor_hash"] == b2["anchor_hash"]
    cmp_over = compare_anchors(b1, b2)
    assert cmp_over["scan_cap_hit"] is True
    assert cmp_over["changed"] is False


def test_artifact_fingerprint_containment_freshness_and_skew_protection(tmp_path: Path) -> None:
    """P1-1: Artifact progress strictly enforces allowed_roots, rejects .git/.concile/symlinks, 50ms window & future skew."""
    import os
    from concile.workspace_evidence import capture_artifact_fingerprint, detect_artifact_progress

    ws = tmp_path / "ws"
    extra = tmp_path / "extra_dir"
    outside = tmp_path / "outside"
    ws.mkdir()
    extra.mkdir()
    outside.mkdir()

    inside_file = ws / "notes.md"
    extra_file = extra / "bench.json"
    outside_file = outside / "secret.txt"
    git_file = ws / ".git" / "HEAD"
    concile_file = ws / ".concile" / "state.db"
    git_file.parent.mkdir()
    concile_file.parent.mkdir()
    for f in (inside_file, extra_file, outside_file, git_file, concile_file):
        f.write_text("v1\n", encoding="utf-8")

    escape_link = ws / "escape.txt"
    escape_link.symlink_to(outside_file)

    fps = capture_artifact_fingerprint(
        [
            "notes.md",
            str(extra_file),
            str(outside_file),
            str(git_file),
            str(concile_file),
            str(escape_link),
        ],
        workspace_root=str(ws),
        allowed_roots=[str(ws), str(extra)],
    )
    assert str(inside_file.resolve()) in fps
    assert str(extra_file.resolve()) in fps
    assert str(outside_file.resolve()) not in fps
    assert str(git_file.resolve()) not in fps
    assert str(concile_file.resolve()) not in fps
    assert str(escape_link.resolve()) not in fps

    # Untouched old file (>50ms before round start) must NOT trigger progress.
    old_ns = time.time_ns() - 500_000_000
    os.utime(inside_file, ns=(old_ns, old_ns))
    round_start_ns = time.time_ns()
    fp_old = capture_artifact_fingerprint(["notes.md"], workspace_root=str(ws))
    assert detect_artifact_progress({}, fp_old, round_started_ns=round_start_ns) is False

    # Future-skewed mtime (>5s in future) on untouched file must NOT trigger progress.
    future_ns = time.time_ns() + 60_000_000_000
    os.utime(inside_file, ns=(future_ns, future_ns))
    fp_future = capture_artifact_fingerprint(["notes.md"], workspace_root=str(ws))
    assert detect_artifact_progress({}, fp_future, round_started_ns=round_start_ns) is False

    # Fresh write during the round DOES trigger progress, and subsequent edit to tracked artifact DOES too.
    inside_file.write_text("v2 freshly written\n", encoding="utf-8")
    fp_fresh = capture_artifact_fingerprint(["notes.md"], workspace_root=str(ws))
    assert detect_artifact_progress({}, fp_fresh, round_started_ns=round_start_ns) is True
    assert detect_artifact_progress(fp_fresh, fp_fresh, round_started_ns=round_start_ns) is False
    inside_file.write_text("v3 updated again\n", encoding="utf-8")
    fp_v3 = capture_artifact_fingerprint(["notes.md"], workspace_root=str(ws))
    assert detect_artifact_progress(fp_fresh, fp_v3, round_started_ns=round_start_ns) is True


def test_autopilot_bounded_prose_grace_oscillation_handoff_and_truncated_reason() -> None:
    """P0-1: Bounded stagnation stops A/B oscillation, handoff ping-pong, and counter bumps while tolerating real work."""
    # 1. Counter-only bump normalizes to the same signature -> stops on Round 2!
    r1 = [{"handle": "codex", "ok": True, "text": '[CONCILE_STATUS status=continue reason="retrying benchmark verification attempt 1"]'}]
    r2 = [{"handle": "codex", "ok": True, "text": '[CONCILE_STATUS status=continue reason="retrying benchmark verification attempt 2"]'}]
    d1 = evaluate_autopilot_round(
        auto_mode="complete", round_num=1, max_rounds=10, results=r1, enabled_handles=["codex"],
        done_seats=set(), dissent=None, workspace_changed=False, no_progress_streak=0,
    )
    assert d1["action"] == "continue_work"
    d2 = evaluate_autopilot_round(
        auto_mode="complete", round_num=2, max_rounds=10, results=r2, enabled_handles=["codex"],
        done_seats=d1["done_seats"], dissent=None, workspace_changed=False,
        no_progress_streak=d1["no_progress_streak"], prev_progress_sig=d1["progress_sig"],
        seen_progress_sigs=[d1["progress_sig"]],
    )
    assert d2["action"] == "stop_andon"
    assert d2["reason_code"] == "stagnation"

    # 2. A/B prose oscillation with long distinct reasons -> stops on Round 3 when A repeats!
    rA = [{"handle": "codex", "ok": True, "text": '[CONCILE_STATUS status=continue reason="preparing synthetic training dataset on remote gpu"]'}]
    rB = [{"handle": "codex", "ok": True, "text": '[CONCILE_STATUS status=continue reason="evaluating holdout validation metrics on remote gpu"]'}]
    seen: List[str] = []
    streak = 0
    prev_sig = ""
    done_set: set = set()
    for rnd, batch in enumerate([rA, rB, rA], start=1):
        dec = evaluate_autopilot_round(
            auto_mode="complete", round_num=rnd, max_rounds=10, results=batch, enabled_handles=["codex"],
            done_seats=done_set, dissent=None, workspace_changed=False, no_progress_streak=streak,
            prev_progress_sig=prev_sig, seen_progress_sigs=seen, workspace_scan_capped=True,
        )
        done_set = dec["done_seats"]
        streak = dec["no_progress_streak"]
        prev_sig = dec["progress_sig"]
        seen.append(prev_sig)
        if rnd < 3:
            assert dec["action"] == "continue_work"
        else:
            assert dec["action"] == "stop_andon"
            assert dec["reason_code"] == "stagnation"
            assert "partial workspace scan" in dec["reason_text"].lower()

    # 3. Handoff ping-pong with long distinct reasons NEVER bypasses stagnation (stops on Round 2)!
    h1 = [
        {"handle": "antigravity", "ok": True, "text": '[CONCILE_STATUS status=handoff to=@codex reason="please inspect parser edge cases in depth"]'},
        {"handle": "codex", "ok": True, "text": '[CONCILE_STATUS status=handoff to=@antigravity reason="please inspect planner edge cases in depth"]'},
    ]
    h2 = [
        {"handle": "antigravity", "ok": True, "text": '[CONCILE_STATUS status=handoff to=@codex reason="rechecking routing edge cases thoroughly"]'},
        {"handle": "codex", "ok": True, "text": '[CONCILE_STATUS status=handoff to=@antigravity reason="rechecking locking edge cases thoroughly"]'},
    ]
    hd1 = evaluate_autopilot_round(
        auto_mode="complete", round_num=1, max_rounds=10, results=h1, enabled_handles=["antigravity", "codex"],
        done_seats=set(), dissent=None, workspace_changed=False, no_progress_streak=0, workspace_scan_capped=True,
    )
    assert hd1["action"] == "continue_discuss"
    hd2 = evaluate_autopilot_round(
        auto_mode="complete", round_num=2, max_rounds=10, results=h2, enabled_handles=["antigravity", "codex"],
        done_seats=hd1["done_seats"], dissent=None, workspace_changed=False,
        no_progress_streak=hd1["no_progress_streak"], prev_progress_sig=hd1["progress_sig"],
        seen_progress_sigs=[hd1["progress_sig"]], workspace_scan_capped=True,
    )
    assert hd2["action"] == "stop_andon"
    assert hd2["reason_code"] == "stagnation"


def test_autopilot_artifact_progress_and_btw_leading_mention_scoping(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """End-to-end orchestrator: artifact_changed keeps overflow repo running; /btw targets leading mentions & tags replies."""
    import subprocess

    repo = tmp_path / "overflow_repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=str(repo), check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(repo), check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=str(repo), check=True)
    (repo / "README.md").write_text("root\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=str(repo), check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=str(repo), check=True)

    # Create >570 untracked files in an earlier-sorted directory so `zzz_out/` falls past git's 500-file walk cap!
    bulk = repo / "aaa_bulk"
    out_dir = repo / "zzz_out"
    bulk.mkdir()
    out_dir.mkdir()
    for i in range(575):
        (bulk / f"b_{i:04d}.txt").write_text("x\n", encoding="utf-8")

    log = EventLog(tmp_path / "concile.db")
    orch = ConcileOrchestrator(log)
    try:
        room = log.create_room(
            title="OverflowAndBtwRoom",
            workspace_path=str(repo),
            seat_configs=_two_seat_configs(),
            default_access_mode="full-access",
            auto_mode="complete",
            auto_max_rounds=6,
        )
        rid = room["room_id"]
        agy_calls: List[str] = []
        codex_calls: List[str] = []

        def fake_agy(prompt: str, **kw: Any) -> Dict[str, Any]:
            agy_calls.append(prompt)
            return {
                "response": 'Done.\n[CONCILE_STATUS status=done reason="ready"]',
                "thread_id": "agy-o1",
                "transport": "agy_mock",
                "model": "gemini-4-neon",
            }

        def fake_codex(prompt: str, **kw: Any) -> Dict[str, Any]:
            codex_calls.append(prompt)
            n = len(codex_calls)
            if "/btw" in prompt or "SIDE QUESTION" in prompt:
                return {
                    "response": "Quick side answer about @antigravity.",
                    "thread_id": "codex-o1",
                    "transport": "codex_mock",
                    "model": "gpt-6.2-astra",
                }
            # Write new artifact inside overflow dir `zzz_out/` (invisible to capped git anchor!)
            art = out_dir / f"report_step_{n}.md"
            art.write_text(f"Step {n} results\n", encoding="utf-8")
            if n < 4:
                return {
                    "response": f'Wrote `{art}`.\n[CONCILE_STATUS status=continue reason="step"]',
                    "thread_id": "codex-o1",
                    "transport": "codex_mock",
                    "model": "gpt-6.2-astra",
                }
            return {
                "response": f'Wrote final `{art}`.\n[CONCILE_STATUS status=done reason="all complete"]',
                "thread_id": "codex-o1",
                "transport": "codex_mock",
                "model": "gpt-6.2-astra",
            }

        monkeypatch.setattr(orch.agy, "run_warm_turn", fake_agy)
        monkeypatch.setattr(orch.agy, "run_turn", fake_agy)
        monkeypatch.setattr(orch.codex, "run_turn", fake_codex)

        # 1. `/btw` with leading `@codex` and body mention `@antigravity` targets ONLY `@codex` and tags reply metadata!
        btw_res = orch.send_message(SendRequest(
            room_id=rid,
            prompt="@codex /btw What did @antigravity change?",
            wait_seconds=10,
        ))
        assert btw_res["targets"] == ["codex"]
        assert len(agy_calls) == 0
        assert len(codex_calls) == 1
        btw_events = [e for e in log.list_events(rid, limit=20) if e["author_seat"] == "codex"]
        assert btw_events[-1]["metadata"].get("slash") == "btw"
        codex_calls.clear()

        # 2. Autopilot in overflow repo detects real file progress in `zzz_out/` across 4 rounds -> quorum_done!
        res = orch.send_message(SendRequest(
            room_id=rid,
            prompt="@codex Generate 4 overflow reports",
            wait_seconds=20,
        ))
        assert res["autopilot"]["rounds"] == 4
        assert res["autopilot"]["stop_reason"] == "quorum_done"
    finally:
        orch.close()
        log.close()


@pytest.mark.parametrize("codex_read_only_enforceable", [False, True], ids=["codex_ro_blocked", "codex_ro_enforced"])
def test_btw_skips_workspace_write_lease_and_enforces_readonly_where_supported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, codex_read_only_enforceable: bool
) -> None:
    """/btw vs. an active workspace write lease (fail-closed, CONTRIBUTING #4).

    `/btw` downgrades a seat to read-only only when the provider's read-only policy is not `blocked`
    (`turns/seat_turn.SeatTurn._resolve`); the writer fence is then skipped only if that policy blocks file writes.

    * Read-only enforceable (agy; codex pinned to an enforced contract): downgrade, no writer fence, runs.
    * Read-only NOT enforceable (codex's real contract: `blocked`, because shell and external MCP stay
      unconfined): the seat keeps its writable mode, so it is a potential writer that must never run
      concurrently with the lease holder; it is rejected instead of starting an unfenced writable process.

    The codex capability is pinned in both branches so the outcome never depends on the host.
    """
    import hashlib
    import os
    from concile.codex_adapter import resolve_codex_access_policy
    from concile.workspace_evidence import detect_git_root

    ws = tmp_path / "shared_ws"
    ws.mkdir()
    log = EventLog(tmp_path / "concile.db")
    orch = ConcileOrchestrator(log)
    try:
        room = log.create_room(
            title="BtwLeaseRoom",
            workspace_path=str(ws),
            seat_configs=_two_seat_configs(),
            default_access_mode="full-access",
            serial_writers=True,
        )
        rid = room["room_id"]
        agy_modes: List[str] = []
        codex_prompts: List[str] = []

        def fake_agy(prompt: str, **kw: Any) -> Dict[str, Any]:
            agy_modes.append(str(kw.get("access_mode") or ""))
            return {
                "response": "AGY read-only btw answer.",
                "thread_id": "agy-btw-1",
                "transport": "agy_mock",
                "model": "gemini-4-neon",
            }

        def fake_codex(prompt: str, **kw: Any) -> Dict[str, Any]:
            codex_prompts.append(prompt)
            return {
                "response": "Codex side answer while workspace lease is held.",
                "thread_id": "codex-btw-1",
                "transport": "codex_mock",
                "model": "gpt-6.2-astra",
            }

        monkeypatch.setattr(orch.agy, "run_warm_turn", fake_agy)
        monkeypatch.setattr(orch.agy, "run_turn", fake_agy)
        monkeypatch.setattr(orch.codex, "run_turn", fake_codex)

        def pinned_codex_policy(access_mode: str) -> Dict[str, Any]:
            policy = resolve_codex_access_policy(access_mode)
            if str(access_mode).strip().lower() != "read-only":
                return policy
            if codex_read_only_enforceable:
                return {
                    **policy,
                    "effective_access_mode": "read-only",
                    "enforceable": True,
                    "blocked": False,
                    "enforcement": "test_pinned_read_only",
                    "blocks_file_writes": True,
                    "blocks_shell": True,
                    "blocks_mcp_mutations": True,
                    "reason_key": "",
                }
            return {**policy, "enforceable": False, "blocked": True, "blocks_file_writes": True}

        monkeypatch.setattr(orch.codex, "resolve_access_policy", pinned_codex_policy)

        # Simulate an active durable `/goal` writer holding the canonical workspace write lease.
        root = str(detect_git_root(str(ws)) or ws.resolve())
        writer_key = "workspace:" + hashlib.sha256(os.fsencode(root)).hexdigest()
        held_lease = orch.ledger.acquire_workspace_lease(
            writer_key,
            room_id=rid,
            seat_handle="antigravity",
            owner_id="other_goal_owner",
            owner_pid=os.getpid(),
            run_id="run_active_goal",
            attempt_id="att_active_goal",
        )
        try:
            # 1. `@codex /btw Stand?` must NOT start an unfenced writer while another run holds the lease.
            ro_policy = orch.instances.resolve_seat_access_policy("codex", "read-only")
            assert bool(ro_policy["blocked"]) is (not codex_read_only_enforceable)
            res_codex = orch.send_message(SendRequest(room_id=rid, prompt="@codex /btw Stand?", wait_seconds=10))
            assert res_codex["targets"] == ["codex"]
            codex_state = ((res_codex.get("run") or {}).get("seat_states") or {}).get("codex") or {}
            if codex_read_only_enforceable:
                # Enforced read-only: the side question runs downgraded, without a writer fence.
                assert len(codex_prompts) == 1 and "READ-ONLY" in codex_prompts[0]
                assert codex_state.get("status") == "completed"
                codex_evs = [e for e in log.list_events(rid, limit=20) if e["author_seat"] == "codex"]
                assert codex_evs[-1]["metadata"].get("effective_access_mode") == "read-only"
                assert codex_evs[-1]["metadata"].get("slash") == "btw"
            else:
                # Not enforceable: stays a potential writer, takes the writer fence and is rejected.
                assert codex_prompts == []
                assert codex_state.get("status") == "error"
                assert "other_goal_owner" in str(codex_state.get("error") or "")
            # Held workspace lease remains untouched with original owner/generation!
            still_held = orch.ledger.get_lease(writer_key)
            assert still_held is not None
            assert still_held["owner_id"] == "other_goal_owner"
            assert still_held["generation"] == held_lease["generation"]

            # 2. `@antigravity /btw ...` (seat configured as `turbo`) MUST automatically downgrade to `read-only`!
            res_agy = orch.send_message(SendRequest(room_id=rid, prompt="@antigravity /btw Status?", wait_seconds=10))
            assert res_agy["targets"] == ["antigravity"]
            assert agy_modes == ["read-only"]
            agy_evs = [e for e in log.list_events(rid, limit=20) if e["author_seat"] == "antigravity"]
            assert agy_evs[-1]["metadata"].get("effective_access_mode") == "read-only"
            assert agy_evs[-1]["metadata"].get("slash") == "btw"
        finally:
            orch.ledger.release_lease(writer_key, "other_goal_owner", held_lease["generation"])
    finally:
        orch.close()
        log.close()


def test_all_six_harnesses_support_unlimited_progress_timeout_and_agy_warm_extends(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """All 6 provider harnesses declare progress timeouts and receive unlimited (max_timeout=0) by default."""
    import json
    import math
    import stat
    import sys
    from concile.agy_adapter import AgyAdapter
    from concile.redaction import ProgressDeadline

    # 1. All 6 harnesses support progress timeouts: declared by their drivers (`Capabilities.timeout_policy`), never
    #    by adapter flags.
    from concile.providers import registry
    for instance_id in ("antigravity", "claude", "hermes", "opencode", "pi", "codex"):
        assert registry.capabilities_for(instance_id).timeout_policy.progress_deadline is True, instance_id

    # 2. ProgressDeadline unit checks: fully unlimited (idle=0, max=0) survives multi-day silence; finite idle & caps still work.
    pd_full = ProgressDeadline(3600, 0, 0, now=1000.0)
    assert pd_full.unlimited is True and pd_full.idle_unlimited is True
    assert math.isinf(pd_full.hard_deadline) and math.isinf(pd_full.active_idle_limit())
    # 3 days (259,200s) of 100% silence (e.g. multi-day GPU training) -> extends cleanly, NEVER hits total OR idle!
    kind_3d, lim_3d, ext_3d = pd_full.check(260_200.0, 1000.0)
    assert kind_3d == "" and lim_3d == 0 and ext_3d == (4320, 0)
    assert not math.isinf(pd_full.remaining(260_200.0, 1000.0))

    # ACP/OpenCode and Pi tracker active_work helpers track in-flight tool_calls cleanly.
    from concile.providers.acp.adapter import _AcpTurnTracker
    from concile.pi_adapter import _PiTurnTracker
    acp_tr = _AcpTurnTracker(
        session_id="sid-1",
        access_mode="full-access",
        workspace_path="",
        permission_timeout=30,
        on_delta=None,
        on_thinking=None,
        on_status=None,
        on_context_delivered=None,
        on_permission_request=None,
        on_commands_updated=None,
    )
    assert acp_tr.has_active_tools() is False
    acp_tr.tool_calls.append({"tool_call_id": "tc1", "status": "in_progress"})
    assert acp_tr.has_active_tools() is True
    acp_tr.tool_calls[0]["status"] = "completed"
    assert acp_tr.has_active_tools() is False

    pi_tr = _PiTurnTracker(on_delta=None, on_thinking=None, on_status=None)
    assert pi_tr.has_active_tools() is False
    pi_tr.tool_calls.append({"tool_call_id": "pt1", "status": "running"})
    assert pi_tr.has_active_tools() is True
    pi_tr.tool_calls[0]["status"] = "completed"
    assert pi_tr.has_active_tools() is False

    pd = ProgressDeadline(3600, 900, 0, now=1000.0)
    assert pd.unlimited is True and math.isinf(pd.hard_deadline)
    # Incident counterfactual: at t=3601s with last activity 758s ago (>120s, <900s idle_timeout) -> MUST extend, NEVER hit total(3600s)!
    kind, lim, ext = pd.check(4601.0, 3843.0)
    assert kind == "" and lim == 0 and ext == (60, 0)
    assert ProgressDeadline.format_extension("agy", ext) == "agy: active · timeout extended (60m / unlimited)"
    assert pd.soft_deadline == 6401.0
    # Keeps extending well past 6h/10h while within idle window (t=40_000s, activity 400s ago)
    kind_long, lim_long, ext_long = pd.check(40_000.0, 39_600.0)
    assert kind_long == "" and lim_long == 0 and ext_long == (650, 0)
    assert pd.soft_deadline == 41_800.0
    # Frozen stream crossing soft_deadline (> 900s silent) -> fails with `idle` (NEVER `total` and NO spurious extension)!
    pd_frozen = ProgressDeadline(3600, 900, 0, now=1000.0)
    kind_idle, lim_idle, ext_idle = pd_frozen.check(4601.0, 3650.0)
    assert kind_idle == "idle" and lim_idle == 900 and ext_idle is None
    # Active background task (e.g. AGY remote GPU task-990) boosts idle window to 1800s without tripping at 905s!
    from concile.agy_adapter import _AgyBrainMonitor
    brain_root = tmp_path / "agy_brain_bg"
    cid_bg = "805c315e-664f-4633-aa8b-12c0ff2dd057"
    tpath = brain_root / cid_bg / ".system_generated" / "logs" / "transcript.jsonl"
    tpath.parent.mkdir(parents=True, exist_ok=True)
    mon = _AgyBrainMonitor(brain_root, initial_cid="")
    tpath.write_text(
        json.dumps({"step_index": 990, "type": "GENERIC", "status": "RUNNING", "content": f"Tool is running as a background task with task id: {cid_bg}/task-990"}) + "\n",
        encoding="utf-8",
    )
    p1 = mon.poll(cid_bg)
    assert p1["active"] is True and p1["has_running_tasks"] is True and mon.has_running_work is True
    # 905s silent while task-990 runs on remote GPU -> still alive under active_work=True (1800s window)!
    kind_bg, lim_bg, ext_bg = pd.check(42_705.0, 41_800.0, active_work=mon.has_running_work)
    assert kind_bg == "" and lim_bg == 0 and ext_bg is not None
    # 900s "still running" SYSTEM_MESSAGE keeps task-990 tracked as running!
    with tpath.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"step_index": 992, "type": "SYSTEM_MESSAGE", "status": "DONE", "content": f"sender={cid_bg}/task-990 content=Background command is still running after 900s: ssh"}) + "\n")
    p2 = mon.poll(cid_bg)
    assert p2["active"] is True and p2["has_running_tasks"] is True and mon.has_running_work is True
    # Finished SYSTEM_MESSAGE clears task-990 so idle limit returns cleanly to 900s!
    with tpath.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"step_index": 996, "type": "SYSTEM_MESSAGE", "status": "DONE", "content": f'content=Task id "{cid_bg}/task-990" finished with result:'}) + "\n")
    p3 = mon.poll(cid_bg)
    assert p3["active"] is True and p3["has_running_tasks"] is False and mon.has_running_work is False
    assert pd.active_idle_limit(active_work=mon.has_running_work) == 900.0
    # Optional finite cap (e.g. CONCILE_TURN_MAX_TIMEOUT=7200) extends with 758s gap, then stops cleanly at hard cap!
    pd_hard = ProgressDeadline(3600, 900, 7200, now=1000.0)
    assert pd_hard.unlimited is False
    kind_f, lim_f, ext_f = pd_hard.check(4601.0, 3843.0)
    assert kind_f == "" and ext_f == (60, 120)
    assert ProgressDeadline.format_extension("agy", ext_f) == "agy: active · timeout extended (60m / max 120m)"
    pd_hard.soft_deadline = pd_hard.hard_deadline
    kind_hard, lim_hard, ext_hard = pd_hard.check(8205.0, 8204.0)
    assert kind_hard == "total" and lim_hard >= 7200 and ext_hard is None

    # 3. Orchestrator wires default `max_timeout=0` (unlimited) across ALL 6 provider paths & `/goal`.
    monkeypatch.delenv("CONCILE_TURN_TIMEOUT", raising=False)
    monkeypatch.delenv("CONCILE_TURN_MAX_TIMEOUT", raising=False)
    monkeypatch.delenv("CONCILE_GOAL_TIMEOUT", raising=False)
    monkeypatch.delenv("CONCILE_IDLE_TIMEOUT", raising=False)
    log = EventLog(tmp_path / "concile.db")
    orch = ConcileOrchestrator(log)
    try:
        captured: Dict[str, List[Dict[str, Any]]] = {
            k: [] for k in ("antigravity", "codex", "claude", "hermes", "opencode", "pi")
        }

        def _make_spy(name: str):
            def _fn(prompt: str, **kw: Any) -> Dict[str, Any]:
                captured[name].append(dict(kw))
                return {"response": f"{name} ok", "thread_id": f"{name}-t1", "transport": f"{name}_mock", "model": name}
            return _fn

        monkeypatch.setattr(orch.agy, "run_warm_turn", _make_spy("antigravity"))
        monkeypatch.setattr(orch.agy, "run_turn", _make_spy("antigravity"))
        monkeypatch.setattr(orch.codex, "run_turn", _make_spy("codex"))
        monkeypatch.setattr(orch.claude, "run_turn", _make_spy("claude"))
        monkeypatch.setattr(orch.hermes, "run_turn", _make_spy("hermes"))
        monkeypatch.setattr(orch.opencode, "run_turn", _make_spy("opencode"))
        monkeypatch.setattr(orch.pi, "run_turn", _make_spy("pi"))

        room = log.create_room(
            title="SixHarnessUnlimited",
            workspace_path=str(tmp_path),
            seat_configs=[
                {"handle": "agy_s", "provider": "antigravity", "label": "AGY", "model": "gemini-4-neon", "effort": "medium", "access_mode": "turbo", "enabled": True},
                {"handle": "codex_s", "provider": "codex", "label": "Codex", "model": "gpt-6.2-astra", "effort": "medium", "access_mode": "full-access", "enabled": True},
                {"handle": "claude_s", "provider": "claude", "label": "Claude", "model": "claude-opus-4-6", "effort": "medium", "access_mode": "full-access", "enabled": True},
                {"handle": "hermes_s", "provider": "hermes", "label": "Hermes", "model": "default", "effort": "medium", "access_mode": "full-access", "enabled": True},
                {"handle": "oc_s", "provider": "opencode", "label": "OpenCode", "model": "default", "effort": "medium", "access_mode": "full-access", "enabled": True},
                {"handle": "pi_s", "provider": "pi", "label": "Pi", "model": "default", "effort": "medium", "access_mode": "full-access", "enabled": True},
            ],
            default_access_mode="full-access",
            auto_mode="off",
        )
        rid = room["room_id"]
        for handle, prov in (
            ("agy_s", "antigravity"),
            ("codex_s", "codex"),
            ("claude_s", "claude"),
            ("hermes_s", "hermes"),
            ("oc_s", "opencode"),
            ("pi_s", "pi"),
        ):
            orch.send_message(SendRequest(room_id=rid, prompt=f"@{handle} run unlimited check", wait_seconds=10))
            assert captured[prov][-1]["timeout"] == 3600
            assert captured[prov][-1]["idle_timeout"] == 0
            assert captured[prov][-1]["max_timeout"] == 0
            # Explicit short timeout must NOT auto-extend
            orch.send_message(SendRequest(room_id=rid, prompt=f"@{handle} quick check", timeout=30, wait_seconds=10))
            assert captured[prov][-1]["timeout"] == 30
            assert captured[prov][-1]["idle_timeout"] == 30
            assert "max_timeout" not in captured[prov][-1]

        # Positive CONCILE_IDLE_TIMEOUT env override re-enables finite freeze guard cleanly.
        monkeypatch.setenv("CONCILE_IDLE_TIMEOUT", "900")
        orch.send_message(SendRequest(room_id=rid, prompt="@codex_s finite idle check", wait_seconds=10))
        assert captured["codex"][-1]["idle_timeout"] == 900
        monkeypatch.delenv("CONCILE_IDLE_TIMEOUT", raising=False)

        # `/goal` without explicit budget also runs fully unlimited (`timeout=28800, idle_timeout=0, max_timeout=0`).
        orch.send_message(SendRequest(room_id=rid, prompt="@agy_s /goal keep iterating until verified", wait_seconds=10))
        assert captured["antigravity"][-1]["timeout"] == 28800
        assert captured["antigravity"][-1]["idle_timeout"] == 0
        assert captured["antigravity"][-1]["max_timeout"] == 0
    finally:
        orch.close()
        log.close()

    # 4. Real AgyAdapter.run_warm_turn survives >1s of total silence when idle_timeout=0 and max_timeout=0!
    fake_agy_bin = tmp_path / "fake_agy.py"
    fake_agy_bin.write_text(
        f"#!{sys.executable}\n"
        "import json, sys, time\n"
        "for line in sys.stdin:\n"
        "    if not line.strip(): continue\n"
        "    print(json.dumps({'event': 'init', 'conversation_id': 'cid-ext-1', 'init': {'model': 'gemini-4-neon'}}), flush=True)\n"
        "    time.sleep(1.5)\n"
        "    print(json.dumps({'event': 'result', 'conversation_id': 'cid-ext-1', 'result': {'response': 'Extended turn completed cleanly'}}), flush=True)\n",
        encoding="utf-8",
    )
    fake_agy_bin.chmod(fake_agy_bin.stat().st_mode | stat.S_IXUSR)
    adapter = AgyAdapter(agy_bin=str(fake_agy_bin), brain_root=tmp_path / "brain")
    statuses: List[str] = []
    try:
        out = adapter.run_warm_turn(
            "long silent training",
            session_key="k-ext",
            run_key="k-ext",
            access_mode="turbo",
            timeout=1,
            idle_timeout=0,
            max_timeout=0,
            on_status=statuses.append,
        )
        assert "Extended turn completed cleanly" in out["response"]
        assert any("timeout extended" in s and "/ unlimited)" in s for s in statuses), f"Expected unlimited extension status, got: {statuses}"
    finally:
        adapter.close()


def test_autopilot_distinguishes_seat_timeout_from_user_stop_and_survives_partial_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Timeout (`TurnTimeoutError`) NEVER reports `user_stop`; partial timeout continues to Round 2 cleanly."""
    from concile.redaction import TurnTimeoutError

    # 1. Unit check: `interrupted` + timeout error -> `timeout`, NOT `cancelled` (`user_stop`).
    sig_to = parse_seat_signal(
        "",
        handle="carbon",
        enabled_handles=["antigravity", "carbon"],
        mode="chat",
        ok=False,
        error="AGY warm turn exceeded its deadline",
        seat_status="interrupted",
        timed_out=True,
        user_stopped=False,
    )
    assert sig_to["status"] == "timeout"

    # True user Stop (even when `seat_status=="interrupted"` due to stop grace) -> `cancelled` (`user_stop`).
    sig_stop = parse_seat_signal(
        "",
        handle="codex",
        enabled_handles=["antigravity", "codex"],
        mode="chat",
        ok=False,
        error="Stopped",
        seat_status="interrupted",
        timed_out=False,
        user_stopped=True,
    )
    assert sig_stop["status"] == "cancelled"

    # 2. Orchestrator Incident #1 (all seats time out) -> stops with `seat_timeout`, NEVER `user_stop`!
    log = EventLog(tmp_path / "concile.db")
    orch = ConcileOrchestrator(log)
    try:
        room = log.create_room(
            title="TimeoutRoom",
            workspace_path=str(tmp_path),
            seat_configs=_two_seat_configs(),
            default_access_mode="full-access",
            auto_mode="complete",
            auto_max_rounds=5,
        )
        rid = room["room_id"]

        def all_timeout(prompt: str, **kw: Any) -> Dict[str, Any]:
            raise TurnTimeoutError("AGY warm turn exceeded its deadline", partial_text="partial work", outcome_unknown=True)

        monkeypatch.setattr(orch.agy, "run_warm_turn", all_timeout)
        monkeypatch.setattr(orch.agy, "run_turn", all_timeout)
        monkeypatch.setattr(orch.codex, "run_turn", all_timeout)

        res1 = orch.send_message(SendRequest(room_id=rid, prompt="Run heavy benchmark", wait_seconds=15))
        assert res1["autopilot"]["stop_reason"] == "seat_timeout"
        evs1 = log.list_events(rid, limit=30)
        stop_notes1 = [e for e in evs1 if e["kind"] == "system_note" and e["metadata"].get("autopilot_event") == "stop_andon"]
        assert stop_notes1[-1]["metadata"]["reason_code"] == "seat_timeout"
        assert stop_notes1[-1]["metadata"]["resumable"] is True
        assert "user" not in stop_notes1[-1]["content"].lower()

        # 3. Orchestrator Incident #2 (partial timeout: @antigravity returns `continue`, @codex times out in R1,
        # both complete in R2) -> Autopilot MUST NOT emit `user_stop`, carries @codex into R2 -> `quorum_done`!
        agy_n = [0]
        codex_n = [0]

        def fake_agy_partial(prompt: str, **kw: Any) -> Dict[str, Any]:
            agy_n[0] += 1
            (tmp_path / f"agy_r{agy_n[0]}.txt").write_text("ok\n", encoding="utf-8")
            if agy_n[0] == 1:
                return {
                    "response": 'Step 1 done.\n[CONCILE_STATUS status=continue reason="continuing next benchmark stage cleanly"]',
                    "thread_id": "agy-pt1",
                    "transport": "agy_mock",
                    "model": "gemini-4-neon",
                }
            return {
                "response": 'Step 2 verified.\n[CONCILE_STATUS status=done reason="all complete"]',
                "thread_id": "agy-pt1",
                "transport": "agy_mock",
                "model": "gemini-4-neon",
            }

        def fake_codex_partial(prompt: str, **kw: Any) -> Dict[str, Any]:
            codex_n[0] += 1
            if codex_n[0] == 1:
                raise TurnTimeoutError("Codex exceeded total timeout (3600s)", partial_text="halfway", outcome_unknown=True)
            (tmp_path / "codex_r2.txt").write_text("ok\n", encoding="utf-8")
            return {
                "response": 'Recovered and finished.\n[CONCILE_STATUS status=done reason="verified"]',
                "thread_id": "codex-pt1",
                "transport": "codex_mock",
                "model": "gpt-6.2-astra",
            }

        monkeypatch.setattr(orch.agy, "run_warm_turn", fake_agy_partial)
        monkeypatch.setattr(orch.agy, "run_turn", fake_agy_partial)
        monkeypatch.setattr(orch.codex, "run_turn", fake_codex_partial)

        res2 = orch.send_message(SendRequest(room_id=rid, prompt="Continue multi-seat job", wait_seconds=15))
        assert res2["autopilot"]["rounds"] == 2
        assert res2["autopilot"]["stop_reason"] == "quorum_done"
        assert agy_n[0] == 2
        assert codex_n[0] == 2
    finally:
        orch.close()
        log.close()


@pytest.mark.parametrize("locale", ["en", "de", "zh-TW"])
def test_explicit_stop_reports_shutdown_distinct_from_user_stop(locale: str) -> None:
    """A stop caused by orchestrator close/drain is `shutdown`, never a false `user_stop`."""
    from concile.i18n import t

    common: Dict[str, Any] = dict(
        auto_mode="complete", round_num=2, max_rounds=5,
        results=[{"handle": "codex", "ok": False, "status": "interrupted", "error": "x", "text": ""}],
        enabled_handles=["codex"], done_seats=set(), dissent=None, workspace_changed=False,
        no_progress_streak=0, user_cancelled=True, locale=locale,
    )
    shut = evaluate_autopilot_round(**common, shutting_down=True)
    assert (shut["action"], shut["reason_code"]) == ("stop_andon", "shutdown")
    assert shut["reason_text"] == t("autopilot.stop.shutdown", locale) != t("autopilot.stop.user", locale)
    user = evaluate_autopilot_round(**common)
    assert (user["action"], user["reason_code"]) == ("stop_andon", "user_stop")
    assert user["reason_text"] == t("autopilot.stop.user", locale)
    assert explicit_stop_decision(shutting_down=True, locale=locale) == {
        "action": "stop_andon", "reason_code": "shutdown", "reason_text": shut["reason_text"]}


@pytest.mark.parametrize("scenario", ["CRASH_AFTER_TOOL_429", "STOP_REASON:bogus", "HANG_TIMEOUT"])
def test_unconfirmed_prompt_blocks_new_wave_even_after_peer_success(tmp_path, monkeypatch, scenario):
    from test_concile_acp import FAKE_ACP_SERVER_SCRIPT, _write_fake_acp_server
    from concile.providers.acp import adapter as acp

    fake = _write_fake_acp_server(tmp_path, "uncertain_acp", FAKE_ACP_SERVER_SCRIPT)
    adapter = acp.AcpAdapter("agy_acp", command=[str(fake)])
    monkeypatch.setattr(acp, "_QUIET_PROMPT_LIMIT_S", 0.5)

    monkeypatch.delenv("CONCILE_IDLE_TIMEOUT", raising=False)
    log = EventLog(tmp_path / "concile.db")
    orch = ConcileOrchestrator(log)
    calls = []
    try:
        room = log.create_room(title="Guard", workspace_path=str(tmp_path), seat_configs=_two_seat_configs(),
                               default_access_mode="full-access", auto_mode="complete", auto_max_rounds=3)

        def unconfirmed(prompt, **kw):
            calls.append(kw.get("guard_quiet_prompt"))
            return adapter.run_turn(scenario, workspace_path=str(tmp_path), access_mode="full-access",
                                    timeout=5, idle_timeout=0, guard_quiet_prompt=kw["guard_quiet_prompt"])

        def peer(prompt, **kw):
            return {"response": 'Ok.\n[CONCILE_STATUS status=continue reason="work remains"]',
                    "thread_id": "peer", "transport": "codex_mock"}

        monkeypatch.setattr(orch.agy, "run_acp_turn", unconfirmed)
        monkeypatch.setattr(orch.codex, "run_turn", peer)
        result = orch.send_message(SendRequest(room_id=room["room_id"], prompt="run", wait_seconds=15))
        assert calls == [True]
        assert result["autopilot"]["stop_reason"] == ("seat_timeout" if scenario == "HANG_TIMEOUT" else "seat_error")
    finally:
        adapter.close()
        orch.close()
        log.close()


@pytest.mark.parametrize("locale", ["en", "de", "zh-TW"])
def test_legacy_pause_display_requires_matching_reply(tmp_path, locale):
    from concile.i18n import t

    log = EventLog(tmp_path / "legacy.db")
    orch = ConcileOrchestrator(log)
    try:
        rid = log.create_room(workspace_path=str(tmp_path), seat_configs=_two_seat_configs())["room_id"]
        prefix = "🎬" * 240
        reason = prefix + " Export version A or B?"
        original = t("autopilot.stop.need_human", locale, detail=f"@codex: {prefix}")
        for author, number, suffix in [("codex", 4, ""), ("antigravity", 4, ""), ("codex", 3, ""),
                                       ("codex", 4, " unrelated text")]:
            log.append_event(rid, author_seat=author, kind="critique",
                             content=f'[CONCILE_STATUS status=need_human reason="{reason}"]{suffix}',
                             metadata={"autopilot": {"status": "need_human", "explicit": True,
                                                     "reason": prefix, "round": number}})
            log.append_event(rid, author_seat="user", kind="system_note", content=original,
                             metadata={"autopilot": True, "autopilot_event": "stop_andon",
                                       "reason_code": "need_human", "round": 4, "resumable": False})
        notes = [e for e in orch.get_snapshot(rid)["events"] if e["kind"] == "system_note"]
        assert reason in notes[0].get("display_content", "")
        assert all("display_content" not in e for e in notes[1:])
        after = notes[0]["seq"] - 1
        incremental = orch.get_snapshot(rid, after_seq=after, event_limit=1)["events"]
        assert incremental == notes[:1]
        log.append_event(rid, author_seat="user", kind="system_note", content=original,
                         metadata=notes[0]["metadata"])
        orphan, = orch.get_snapshot(rid, after_seq=notes[-1]["seq"])["events"]
        assert "display_content" not in orphan
        assert all(e["content"] == original for e in notes)
        assert all("display_content" not in e for e in log.list_events(rid))
    finally:
        orch.close()
        log.close()


def test_parallel_human_questions_keep_each_decision_in_one_event():
    from concile.event_log_write import clean_event_content

    results = [{"handle": seat, "ok": True,
                "text": f'[CONCILE_STATUS status=need_human reason="Start {seat} ' + "word " * 18000
                        + f'Final question from {seat}?"]'} for seat in ("alpha", "beta")]
    decision = evaluate_autopilot_round(auto_mode="complete", round_num=1, max_rounds=0,
                                         results=results, enabled_handles=["alpha", "beta"],
                                         done_seats=set(), dissent=None, workspace_changed=False,
                                         no_progress_streak=0, locale="en")
    assert decision["reason_code"] == "need_human"
    note = decision["reason_text"]
    assert clean_event_content(note) == note
    assert note.count("[truncated ") == 2
    for seat in ("alpha", "beta"):
        assert f"Start {seat}" in note and f"Final question from {seat}?" in note
