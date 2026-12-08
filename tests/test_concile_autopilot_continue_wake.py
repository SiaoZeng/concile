"""Regression: an explicit `status=continue to=@peer` wakes a peer parked in `done_seats`.

Live case (room_80c383fb): @antigravity emitted `status=handoff to=@gpt-6.2-astra` and was parked as done;
@gpt-6.2-astra then emitted `status=continue to=@antigravity` for seven waves, yet Autopilot only ever
re-targeted @gpt-6.2-astra because `to=` on `continue` was dropped.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Sequence, Set

from concile.autopilot import evaluate_autopilot_round

ASTRA = "gpt-6.2-astra"
AGY = "antigravity"


def _footer(status: str, to: str = "", reason: str = "next stage") -> str:
    to_part = f" to=@{to}" if to else ""
    return f'[CONCILE_STATUS status={status}{to_part} reason="{reason}"]'


def _evaluate(
    results: List[Dict[str, Any]],
    *,
    done_seats: Set[str],
    participants: Sequence[str] = (ASTRA, AGY),
    in_flight: Optional[Sequence[str]] = None,
) -> Dict[str, Any]:
    return evaluate_autopilot_round(
        auto_mode="complete",
        round_num=5,
        max_rounds=30,
        results=results,
        enabled_handles=list(participants),
        room_enabled_handles=[ASTRA, AGY],
        done_seats=set(done_seats),
        dissent={"detected": False},
        workspace_changed=True,
        no_progress_streak=0,
        phase="chat",
        in_flight_handles=list(in_flight or ()),
    )


def _astra(text_status: str) -> Dict[str, Any]:
    return {"handle": ASTRA, "ok": True, "text": "Stage 2 planned; @antigravity takes the Q8_0 export.\n" + text_status}


def test_explicit_continue_to_parked_peer_wakes_it_and_keeps_sender() -> None:
    dec = _evaluate([_astra(_footer("continue", AGY))], done_seats={AGY})
    assert dec["action"] == "continue_discuss"
    assert dec["reason_code"] == "peer_handoff"
    assert set(dec["next_targets"]) == {ASTRA, AGY}
    assert AGY not in dec["done_seats"]
    assert "@antigravity" in dec["reason_text"]


def test_continue_without_to_leaves_parked_peer_alone() -> None:
    dec = _evaluate([_astra(_footer("continue"))], done_seats={AGY})
    assert dec["reason_code"] == "work_remaining"
    assert dec["next_targets"] == [ASTRA]
    assert AGY in dec["done_seats"]


def test_peer_answering_in_same_wave_is_not_rewoken() -> None:
    """Ping-pong guard: the peer had not seen the request yet; the sender re-asks after reading its reply."""
    results = [
        _astra(_footer("continue", AGY)),
        {"handle": AGY, "ok": True, "text": "Stage 1 shipped.\n" + _footer("handoff", ASTRA, "stage 1 done")},
    ]
    dec = _evaluate(results, done_seats=set())
    assert dec["next_targets"] == [ASTRA]
    assert AGY in dec["done_seats"]

    # Next wave: the sender read the reply and still asks -> the parked peer is woken once.
    dec2 = _evaluate([_astra(_footer("continue", AGY))], done_seats=dec["done_seats"])
    assert set(dec2["next_targets"]) == {ASTRA, AGY}


def test_in_flight_peer_is_not_queued_by_continue() -> None:
    dec = _evaluate([_astra(_footer("continue", AGY))], done_seats=set(), in_flight=[AGY])
    assert dec["next_targets"] == [ASTRA]
    assert dec.get("pending_wakes") == []


def test_heuristic_continue_mention_does_not_wake() -> None:
    """Only the explicit footer carries intent; a prose mention without a status line stays a no-op."""
    text = "Next I will profile the loader; @antigravity could look at the export later."
    dec = _evaluate([{"handle": ASTRA, "ok": True, "text": text}], done_seats={AGY})
    assert AGY not in dec["next_targets"]
    assert AGY in dec["done_seats"]


def test_explicit_continue_to_peer_outside_participants_wakes_it() -> None:
    dec = _evaluate([_astra(_footer("continue", AGY))], done_seats=set(), participants=[ASTRA])
    assert set(dec["next_targets"]) == {ASTRA, AGY}
