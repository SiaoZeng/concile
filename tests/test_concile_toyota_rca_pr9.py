"""Regression suite for all 6 verified Toyota 5-Why RCA roots from `room_cca30b07` (PR #9):
1. Signal separation (`ap_superseded_ev` vs `_is_seat_cancelled` / `user_stop`) — zero spurious Codex `turn/interrupt` or false `user_stop`.
2. Auto-live-steer for targeted `@seat <text>` against a running steerable seat + `server_dispatch` `RuntimeError` handling.
3. Multi-run quorum coordination (`status=done to=@peer` handoff, no competing 1-seat Autopilot, symmetric workspace lease sharing).
4. Immediate `partial_checkpoint` persistence, housekeeping `system_note` projection filtering (`[System]` vs `[User]`), cold-start floor watermark, and watermark auto-skip.
5. Cross-dir external artifact diagnostic hint (`/add-dir`) and `phase != next_mode` oscillation guard.
6. AGY ACP `/compact` baseline reset (`last.totalTokens = 0` despite pre-compact `used = 283,327`), `strict_resume=True`, and cleared `activity`.
"""

from __future__ import annotations

import threading
import time
from pathlib import Path
from typing import Any, Dict, List

import pytest

from concile.dispatch_models import SendRequest
from concile.autopilot import (
    evaluate_autopilot_round,
    should_auto_compact,
    with_compact_baseline,
)
from concile.event_log import EventLog
from concile.orchestrator import ConcileOrchestrator
from concile.workspace_evidence import detect_external_artifact_dirs


def _two_seats() -> List[Dict[str, Any]]:
    return [
        {
            "handle": "antigravity",
            "label": "Antigravity",
            "provider": "antigravity",
            "model": "gemini-4-neon",
            "effort": "xhigh",
            "access_mode": "turbo",
            "enabled": True,
        },
        {
            "handle": "codex",
            "label": "Codex",
            "provider": "codex",
            "model": "gpt-6.2-astra",
            "effort": "xhigh",
            "access_mode": "full-access",
            "enabled": True,
        },
    ]


def test_auto_live_steer_in_active_2seat_autopilot_prevents_interrupt_and_continues_round2(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Roots 1, 2, 3 (exact room_cca30b07 replay): `@codex <note>` while running steers live; 0 interrupt, Round 2 runs."""
    log = EventLog(tmp_path / "concile.db")
    orch = ConcileOrchestrator(log)
    codex_entered = threading.Event()
    release_r1 = threading.Event()
    codex_cancelled_seen: List[bool] = []
    steered_texts: List[str] = []
    agy_calls = [0]
    codex_calls = [0]

    def fake_agy(prompt: str, **kw: Any) -> Dict[str, Any]:
        agy_calls[0] += 1
        if agy_calls[0] == 1:
            release_r1.wait(timeout=10.0)
            return {
                "response": 'Round 1 audit complete.\n[CONCILE_STATUS status=discuss to=@codex reason="peer critique needed"]',
                "thread_id": "agy-r1",
                "transport": "agy_acp_stdio",
                "model": "gemini-4-neon",
            }
        return {
            "response": 'Agreed after peer review.\n[CONCILE_STATUS status=done reason="verified"]',
            "thread_id": "agy-r1",
            "transport": "agy_acp_stdio",
            "model": "gemini-4-neon",
        }

    def fake_codex(prompt: str, **kw: Any) -> Dict[str, Any]:
        codex_calls[0] += 1
        cancel_fn = kw.get("cancellation_requested")
        if codex_calls[0] == 1:
            codex_entered.set()
            release_r1.wait(timeout=10.0)
            codex_cancelled_seen.append(bool(cancel_fn and cancel_fn()))
            return {
                "response": 'Round 1 codex done.\n[CONCILE_STATUS status=done reason="part1 done"]',
                "thread_id": "codex-r1",
                "transport": "codex_app_server_stdio",
                "model": "gpt-6.2-astra",
            }
        return {
            "response": 'Round 2 codex agreed.\n[CONCILE_STATUS status=done reason="verified"]',
            "thread_id": "codex-r1",
            "transport": "codex_app_server_stdio",
            "model": "gpt-6.2-astra",
        }

    def fake_steer_codex(room_id: str, text: str, **kw: Any) -> Dict[str, Any]:
        steered_texts.append(text)
        return {"ok": True, "seat_handle": "codex", "run_id": kw.get("run_id") or "", "turn_id": "trn_1"}

    monkeypatch.setattr(orch.agy, "run_warm_turn", fake_agy)
    monkeypatch.setattr(orch.agy, "run_turn", fake_agy)
    monkeypatch.setattr(orch.codex, "run_turn", fake_codex)
    monkeypatch.setattr(orch.rooms, "steer_codex", fake_steer_codex)

    try:
        room = log.create_room(
            title="RoomCCA Replay",
            workspace_path=str(tmp_path),
            seat_configs=_two_seats(),
            default_access_mode="full-access",
            auto_mode="complete",
            auto_max_rounds=5,
        )
        rid = room["room_id"]

        main_res: Dict[str, Any] = {}
        t_main = threading.Thread(
            target=lambda: main_res.update(orch.send_message(SendRequest(room_id=rid, prompt="Research Qwen4", wait_seconds=20))),
            daemon=True,
        )
        t_main.start()
        assert codex_entered.wait(timeout=5.0)

        # User sends `@codex nutze max 2 subagents` in main composer while @codex is running!
        nudge = orch.send_message(SendRequest(room_id=rid, prompt="@codex nutze max 2 subagents", wait_seconds=5))
        assert nudge.get("live_steered") is True
        assert steered_texts == ["nutze max 2 subagents"]

        release_r1.set()
        t_main.join(timeout=15.0)
        assert not t_main.is_alive()

        # Codex MUST NOT have seen cancellation_requested()==True!
        assert codex_cancelled_seen == [False]
        # Autopilot MUST have advanced into Round 2 (NOT stopped with user_stop!)
        assert agy_calls[0] == 2 and codex_calls[0] == 2
        evs = log.list_events(rid, limit=50)
        assert not any((e.get("metadata") or {}).get("reason_code") == "user_stop" for e in evs)
    finally:
        release_r1.set()
        orch.close()
        log.close()


def test_fallback_single_seat_message_never_kills_codex_steals_lease_or_emits_false_user_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Roots 1, 3 defense-in-depth: even if live-steer falls through, active turns & multi-seat Autopilot survive."""
    log = EventLog(tmp_path / "concile.db")
    orch = ConcileOrchestrator(log)
    agy_entered = threading.Event()
    codex_entered = threading.Event()
    release_codex = threading.Event()
    release_agy = threading.Event()
    codex_cancel_flags: List[bool] = []
    codex_calls = [0]
    agy_calls = [0]

    def fake_agy(prompt: str, **kw: Any) -> Dict[str, Any]:
        agy_calls[0] += 1
        if agy_calls[0] == 1:
            agy_entered.set()
            release_agy.wait(timeout=10.0)
            return {
                "response": 'AGY done.\n[CONCILE_STATUS status=done reason="agy complete"]',
                "thread_id": "agy-1",
                "transport": "agy_acp_stdio",
                "model": "gemini-4-neon",
            }
        return {
            "response": 'AGY R2.\n[CONCILE_STATUS status=done reason="done"]',
            "thread_id": "agy-1",
            "transport": "agy_acp_stdio",
            "model": "gemini-4-neon",
        }

    def fake_codex(prompt: str, **kw: Any) -> Dict[str, Any]:
        codex_calls[0] += 1
        cancel_fn = kw.get("cancellation_requested")
        if codex_calls[0] == 1:
            codex_entered.set()
            release_codex.wait(timeout=10.0)
            codex_cancel_flags.append(bool(cancel_fn and cancel_fn()))
        return {
            "response": f'Codex call {codex_calls[0]}.\n[CONCILE_STATUS status=done reason="codex ok"]',
            "thread_id": "codex-1",
            "transport": "codex_app_server_stdio",
            "model": "gpt-6.2-astra",
        }

    # Force live-steer to raise RuntimeError (simulating pre-turn_id window) so fallback path runs!
    monkeypatch.setattr(orch.rooms, "steer_codex", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("not ready")))
    monkeypatch.setattr(orch.agy, "run_warm_turn", fake_agy)
    monkeypatch.setattr(orch.agy, "run_turn", fake_agy)
    monkeypatch.setattr(orch.codex, "run_turn", fake_codex)

    try:
        room = log.create_room(
            title="Fallback Safety",
            workspace_path=str(tmp_path),
            seat_configs=_two_seats(),
            default_access_mode="full-access",
            auto_mode="complete",
            auto_max_rounds=5,
        )
        rid = room["room_id"]

        t_main = threading.Thread(
            target=lambda: orch.send_message(SendRequest(room_id=rid, prompt="Start task", wait_seconds=20)),
            daemon=True,
        )
        t_main.start()
        assert agy_entered.wait(timeout=5.0) and codex_entered.wait(timeout=5.0)

        # Launch fallback targeted `@codex` run while both seats are active
        side_box: Dict[str, Any] = {}
        t_side = threading.Thread(
            target=lambda: side_box.update(orch.send_message(SendRequest(room_id=rid, prompt="@codex extra check", wait_seconds=15))),
            daemon=True,
        )
        t_side.start()
        time.sleep(0.25)

        # Release Codex Turn 1 -> MUST NOT have been cancelled by the targeted follow-up!
        release_codex.set()
        t_side.join(timeout=10.0)
        assert not t_side.is_alive()
        assert codex_cancel_flags == [False]
        assert (side_box.get("run") or {}).get("status") == "completed"

        # While `@antigravity` is STILL running, side run MUST NOT have emitted a premature `quorum_done`!
        evs_mid = log.list_events(rid, limit=40)
        assert not any((e.get("metadata") or {}).get("reason_code") == "quorum_done" for e in evs_mid)

        release_agy.set()
        t_main.join(timeout=10.0)
        assert not t_main.is_alive()

        evs_final = log.list_events(rid, limit=40)
        assert not any((e.get("metadata") or {}).get("reason_code") == "user_stop" for e in evs_final)
    finally:
        release_codex.set()
        release_agy.set()
        orch.close()
        log.close()


def test_status_done_to_peer_hands_off_and_mode_flip_pingpong_cannot_reset_stagnation() -> None:
    """Roots 3 & 5: `status=done to=@peer` wakes `@peer`; repeated sig blocks mode-flip streak reset."""
    dec = evaluate_autopilot_round(
        auto_mode="complete",
        round_num=1,
        max_rounds=10,
        results=[{
            "handle": "codex",
            "ok": True,
            "text": 'Audit ready.\n[CONCILE_STATUS status=done to=@antigravity reason="ready for peer"]',
        }],
        enabled_handles=["codex"],
        room_enabled_handles=["codex", "antigravity"],
        done_seats=set(),
        dissent={"detected": False},
        workspace_changed=False,
        no_progress_streak=0,
        phase="chat",
    )
    assert dec["action"] in ("continue_discuss", "continue_work")
    assert dec["next_targets"] == ["antigravity"]

    # Mode-flip ping-pong with repeated progress signature MUST NOT reset `no_progress_streak`!
    res_discuss = [{
        "handle": "codex",
        "ok": True,
        "text": 'Still debating same point.\n[CONCILE_STATUS status=discuss to=@antigravity reason="same unresolved design tension here"]',
    }]
    d1 = evaluate_autopilot_round(
        auto_mode="complete",
        round_num=2,
        max_rounds=10,
        results=res_discuss,
        enabled_handles=["codex", "antigravity"],
        done_seats=set(),
        dissent={"detected": False},
        workspace_changed=False,
        no_progress_streak=1,
        phase="chat",
        prev_progress_sig="",
        seen_progress_sigs=[],
    )
    sig = d1["progress_sig"]
    assert sig
    d2 = evaluate_autopilot_round(
        auto_mode="complete",
        round_num=3,
        max_rounds=10,
        results=res_discuss,
        enabled_handles=["codex", "antigravity"],
        done_seats=set(),
        dissent={"detected": False},
        workspace_changed=False,
        no_progress_streak=1,
        phase="chat",  # phase != next_mode ("discuss"), but sig already seen!
        prev_progress_sig=sig,
        seen_progress_sigs=[sig],
    )
    assert d2["action"] == "stop_andon" and d2["reason_code"] == "stagnation"


def test_agy_acp_compact_baseline_resets_precompact_used_and_enforces_strict_resume(tmp_path: Path) -> None:
    """Root 6 (exact live seq=358 replay): AGY ACP `/compact` pre-compact `used=283327` resets `last.totalTokens=0`."""
    prev = {
        "sessionUpdate": "usage_update",
        "used": 275650,
        "size": 1048576,
        "modelContextWindow": 1048576,
        "last": {"totalTokens": 275650, "inputTokens": 273633},
        "total_tokens": 3227739,
        "cache_read_tokens": 2882563,
    }
    acp_compact_usage = {
        "sessionUpdate": "usage_update",
        "used": 283327,
        "size": 1048576,
        "modelContextWindow": 1048576,
        "last": {"totalTokens": 283327, "inputTokens": 7008},
        "inputTokens": 7008,
        "outputTokens": 6767,
        "cachedReadTokens": 269552,
        "totalTokens": 283327,
        "total_tokens": 283327,
    }
    reset = with_compact_baseline(prev, acp_compact_usage, seq=349, now=1000.0)
    assert reset["last"] == {"totalTokens": 0, "inputTokens": 0, "compacted": True}
    assert "used" not in reset and "totalTokens" not in reset
    assert reset["total_tokens"] == 3227739
    assert reset["cache_read_tokens"] == 2882563
    # Even AFTER the 300s cooldown expires, already-compacted session MUST NOT thrash re-compact!
    need_c, _ = should_auto_compact("antigravity", reset, last_projected_seq=360, now=1600.0)
    assert need_c is False

    # Verify `_maybe_auto_compact_seat` passes `strict_resume=True` and clears `activity` on completion!
    log = EventLog(tmp_path / "concile.db")
    captured_kwargs: Dict[str, Any] = {}

    class _AcpCompactStub:
        supports_acp_transport = True

        def run_acp_turn(self, prompt: str, **kw: Any) -> Dict[str, Any]:
            captured_kwargs.update(kw)
            return {"thread_id": kw["conversation_id"], "usage": acp_compact_usage, "response": "",
                    "transport": "agy_acp_stdio", "compact_confirmed": True}

        def close(self) -> None:
            pass

    orch = ConcileOrchestrator(log, agy=_AcpCompactStub())
    try:
        # Replay the original 200k policy. The current default leaves this 26% window alone.
        assert not should_auto_compact("antigravity", prev)[0]
        orch.save_provider_instance(instance_id="antigravity", driver="antigravity", config={
            "context_profiles": {"*": {"active_tokens": 200_000}},
        })
        room = log.create_room(title="CompactStrict", workspace_path=str(tmp_path), seat_configs=_two_seats()[:1])
        rid = room["room_id"]
        run = log.create_run(room_id=rid, round_id="rnd_c1", mode="chat", prompt_preview="hi", seat_configs=_two_seats()[:1])
        log.upsert_seat_session(rid, "antigravity", external_thread_id="agy-live-1", transport="agy_acp_stdio")
        log.update_seat_session_meta(rid, "antigravity", last_usage=prev)
        sess = log.get_seat_session(rid, "antigravity")
        orch.turns.maybe_auto_compact_seat(
            room=room,
            cfg=_two_seats()[0],
            sess=sess,
            ext_tid="agy-live-1",
            run_id=run["run_id"],
            run_key=f"{rid}:antigravity",
            seat_ws=str(tmp_path),
            access_mode="turbo",
            timeout_s=120,
            run_locale="de",
            guard=lambda _conn=None: None,
            on_status=lambda _s: None,
            cancellation_requested=lambda: False,
        )
        assert captured_kwargs.get("strict_resume") is True
        saved_sess = log.get_seat_session(rid, "antigravity")
        assert saved_sess["last_usage"]["last"]["totalTokens"] == 0
        assert saved_sess["last_usage"]["last"]["compacted"] is True
        live_run = log.get_run(run["run_id"])
        assert live_run["seat_states"]["antigravity"]["activity"] == ""
    finally:
        orch.close()
        log.close()


def test_immediate_partial_checkpoint_clean_projection_and_cold_start_floor(tmp_path: Path) -> None:
    """Root 4: immediate checkpoint timing, no housekeeping system_note spoofing, no cold-start replay storm."""
    log = EventLog(tmp_path / "concile.db")
    try:
        room = log.create_room(title="ProjClean", workspace_path=str(tmp_path), seat_configs=_two_seats())
        rid = room["room_id"]

        # 1. Immediate partial checkpoint persists BEFORE sibling finishes and deduplicates in finish_run()
        run = log.create_run(room_id=rid, round_id="rnd_p1", mode="chat", prompt_preview="go", seat_configs=_two_seats())
        log.coalescer.update_seat(run["run_id"], "codex", {"status": "interrupted", "partial_text": "Codex early work", "error": "stopped"})
        cp_eid = log.coalescer.checkpoint_seat(run["run_id"], "codex")
        assert cp_eid
        ev_later = log.append_event(rid, author_seat="antigravity", kind="proposal", content="AGY later answer")
        log.coalescer.update_seat(run["run_id"], "antigravity", {"status": "completed", "event_id": ev_later["event_id"]})
        log.finish_run(run["run_id"], status="partial_error")

        evs = log.list_events(rid, limit=50)
        cps = [e for e in evs if (e.get("metadata") or {}).get("partial_checkpoint") is True]
        assert len(cps) == 1
        assert cps[0]["seq"] < ev_later["seq"], "Partial checkpoint MUST precede later sibling reply!"

        # 2. Housekeeping system_notes (`autopilot`, `auto_compact`, `external_artifacts_hint`) excluded from projection
        #    AND skipped by `acknowledge_delivered_events` so watermarks never stall!
        e_ap = log.append_event(rid, author_seat="user", kind="system_note", content="[Autopilot] Abgeschlossen", metadata={"autopilot": True, "reason_code": "quorum_done"})
        e_ac = log.append_event(rid, author_seat="user", kind="system_note", content="[Auto-Compact] Done", metadata={"auto_compact": True})
        e_st = log.append_event(rid, author_seat="user", kind="system_note", content="[Live-Steer -> @codex] stay brief", metadata={"steer": True})
        e_q = log.append_event(rid, author_seat="user", kind="question", content="Next step")

        log.upsert_seat_session(rid, "codex", external_thread_id="c-1", transport="codex_app_server_stdio")
        log.acknowledge_delivered_events(rid, "codex", [cps[0]["seq"], ev_later["seq"]])
        proj = log.build_projection(rid, target_seat="codex", mode="chat")
        assert e_ap["seq"] not in proj["projected_seqs"]
        assert e_ac["seq"] not in proj["projected_seqs"]
        assert e_st["seq"] in proj["projected_seqs"]
        assert e_q["seq"] in proj["projected_seqs"]
        assert "[Autopilot] Abgeschlossen" not in proj["text"]
        assert "[Auto-Compact] Done" not in proj["text"]
        assert "[User]: [Live-Steer -> @codex] stay brief" in proj["text"]

        # Watermark compacts right past housekeeping notes e_ap & e_ac!
        log.acknowledge_delivered_events(rid, "codex", [e_st["seq"], e_q["seq"]])
        assert log.get_seat_session(rid, "codex")["last_projected_seq"] == e_q["seq"]

        # 3. Cold-start in a room with >12 events advances floor_seq so Turn 2 NEVER replays seq=1..8!
        room2 = log.create_room(title="ColdStart", workspace_path=str(tmp_path), seat_configs=_two_seats())
        rid2 = room2["room_id"]
        q_seqs = [log.append_event(rid2, author_seat="user", kind="question", content=f"Msg {i}")["seq"] for i in range(1, 21)]
        cold_proj = log.build_projection(rid2, target_seat="codex", mode="chat")
        assert cold_proj["projected_seqs"] == q_seqs[-12:]
        assert cold_proj["cold_start_floor_seq"] == q_seqs[7]
        log.acknowledge_delivered_events(
            rid2, "codex", cold_proj["projected_seqs"],
            external_thread_id="c-warm", transport="codex_app_server_stdio",
            floor_seq=cold_proj["cold_start_floor_seq"],
        )
        assert log.get_seat_session(rid2, "codex")["last_projected_seq"] == q_seqs[-1]
        # Turn 2 warm projection MUST NOT replay Msg 1..8!
        q21 = log.append_event(rid2, author_seat="user", kind="question", content="Msg 21")["seq"]
        warm_proj = log.build_projection(rid2, target_seat="codex", mode="chat")
        assert warm_proj["projected_seqs"] == [q21]
    finally:
        log.close()


def test_cross_dir_external_artifact_detection_and_steer_runtime_error_dispatch(tmp_path: Path) -> None:
    """Roots 2 & 5: external artifact dirs detected cleanly; steer_seat RuntimeError never strands dedup."""
    ws = tmp_path / "AGI"
    ws.mkdir()
    ext_run = tmp_path / "ASF" / "runs" / "2026-12-05-qwen4"
    ext_run.mkdir(parents=True)
    art = ext_run / "MACHBARKEIT.md"
    art.write_text("# Audit\n", encoding="utf-8")

    ext_dirs = detect_external_artifact_dirs([str(art)], workspace_root=str(ws), allowed_roots=[str(ws)])
    assert ext_dirs == [str((tmp_path / "ASF" / "runs").resolve())]
    # Once added to allowed_roots, it is no longer flagged as external!
    assert detect_external_artifact_dirs([str(art)], workspace_root=str(ws), allowed_roots=[str(ws), ext_dirs[0]]) == []

    # Verify `server_dispatch` catches RuntimeError on `steer_seat` and marks dedup as `failed` (not `outcome_unknown`)!
    from concile_server import ConcileServer

    log = EventLog(tmp_path / "srv.db")
    orch = ConcileOrchestrator(log)
    srv = ConcileServer(orch)
    try:
        room = log.create_room(title="SteerErr", workspace_path=str(ws), seat_configs=_two_seats())
        rid = room["room_id"]
        out = srv._tool_app_dispatch(
            {
                "action": "steer_seat",
                "room_id": rid,
                "seat_handle": "codex",
                "prompt": "adjust",
                "client_request_id": "req_steer_err_1",
            }
        )
        assert out.get("isError") is True or (out.get("structured") or {}).get("error")
        rec = orch.ledger.get_request("req_steer_err_1", scope_room_id=rid)
        assert rec is not None and rec["status"] == "failed"
    finally:
        orch.close()
        log.close()
