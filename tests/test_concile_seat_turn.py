"""The seat turn's phases (plan task 4C, part c): error classification, the compaction-baseline gate and the
delivered-event acknowledgement (I7), on `concile.turns.seat_turn.SeatTurn` with a stub host.

End-to-end seat-turn behavior is pinned by the goldens in `test_concile_characterization.py`.
"""

from __future__ import annotations

import dataclasses
import sys
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Tuple

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from concile.codex_adapter import CodexTurnError
from concile.ledger_common import StaleInteractionError
from concile.providers.base import InstanceSpec, TurnCallbacks, TurnTerminal, run_turn
from concile.providers.codex.session import codex_failure
from concile.providers.drivers import default_capabilities
from concile.providers.failure import classify_failure
from concile.providers.registry import Instance, Unavailable
from concile.providers.timeouts import TurnTimeoutError
from concile.redaction import TurnCancelledError, TurnExecutionError
from concile.slash_commands import parse_slash_command
from concile.turns.seat_turn import (
    SeatLeases,
    SeatTurn,
    SeatTurnRequest,
    SeatTurnState,
    TurnUsage,
    classify_seat_error,
    delivered_ack_seqs,
    native_compaction,
    usage_to_persist,
)

NATIVE_PROVIDER = "codex"  # default instance with verified native compaction
TEMPLATE_PROVIDER = "pi"  # `/compact` runs as a prompt template (a model turn)


# --------------------------------------------------------------------------- stubs


class _Calls:
    def __init__(self) -> None:
        self.calls: List[Tuple[str, tuple, Dict[str, Any]]] = []

    def __getattr__(self, name: str) -> Any:
        def record(*args: Any, **kwargs: Any) -> Any:
            self.calls.append((name, args, kwargs))
            return None
        return record

    def named(self, name: str) -> List[Tuple[tuple, Dict[str, Any]]]:
        return [(a, k) for n, a, k in self.calls if n == name]


class _Log(_Calls):
    def __init__(self, stop_directives: Optional[List[Dict[str, Any]]] = None) -> None:
        super().__init__()
        self.coalescer = _Calls()
        self.stop_directives = stop_directives or []

    def append_event(self, room_id: str, **kwargs: Any) -> Dict[str, Any]:
        self.calls.append(("append_event", (room_id,), kwargs))
        return {"seq": 7, "event_id": "ev_7", "metadata": kwargs["metadata"]}

    def cancel_requested_runs(self, run_ids: List[str]) -> List[Dict[str, Any]]:
        return self.stop_directives


class _WarmSession:
    def __init__(self) -> None:
        self.reset_keys: List[str] = []

    def reset_warm_session(self, run_key: str) -> None:
        self.reset_keys.append(run_key)


class _Driver:
    def __init__(self) -> None:
        self.session = _WarmSession()

    def open_session(self, inst: Any, seat: Any) -> _WarmSession:
        return self.session


def _instance(provider: str, **cap_changes: Any) -> Instance:
    caps = dataclasses.replace(default_capabilities(provider), **cap_changes)
    return Instance(spec=InstanceSpec(instance_id=provider, driver=provider, label=provider), driver=_Driver(),
                    capabilities=caps)


def _turn(*, provider: str = NATIVE_PROVIDER, slash: str = "", instance: Any = None,
          projected_seqs: Tuple[int, ...] = (3, 4, 5), question_seq: int = 5,
          prev_usage: Optional[Dict[str, Any]] = None, stop_directives: Optional[List[Dict[str, Any]]] = None,
          cancelled: bool = False) -> Tuple[SeatTurn, SimpleNamespace]:
    log = _Log(stop_directives)
    host = SimpleNamespace(log=log, ledger=_Calls(), _owner_id="owner-1")
    w = SimpleNamespace(
        room_id="room_1", run_id="run_1", round_id="rnd_1", mode="chat", run_locale="en", autopilot_active=False,
        all_enabled_handles=["seat"], ap_round=0, ap_max_rounds=0, active_workflow_id="",
        question_ev={"seq": question_seq, "event_id": "ev_q"}, confirmed_resume_revision=None,
        res_lock=threading.Lock(), results=[], seat_cancelled=lambda _handle: cancelled,
    )
    parsed = parse_slash_command(slash) if slash else None
    turn = SeatTurn(host, w, {"handle": "seat", "provider": provider, "label": "Seat"},
                    SeatTurnRequest(parsed_slash=parsed, slash_payload=None, timeout_clamped=60))
    turn.st = SeatTurnState(
        handle="seat", provider=provider, model="m1", effort="medium", workspace="/ws", access_mode="full-access",
        policy={}, effective_access_mode="full-access", run_key="room_1:seat", goal=None, goal_id="",
        attempt_id="", before_anchor=None, timeout_s=60, idle_s=60, max_timeout_s=None, progress_timeout=False,
        cancel_ev=threading.Event(), started=0.0, thread_id="thr_1",
        leases=SeatLeases(session_lease={"external_thread_id": "thr_1", "lease_key": "s", "generation": 1}),
        proj={"text": "prompt", "cold_start_floor_seq": 0}, projected_seqs=list(projected_seqs),
        session={"last_usage": prev_usage} if prev_usage is not None else {}, instance=instance,
    )
    return turn, host


def _acknowledged(host: SimpleNamespace) -> Tuple[List[int], Dict[str, Any]]:
    [(args, kwargs)] = host.log.named("acknowledge_delivered_events")
    return list(args[2]), kwargs


# --------------------------------------------------------------------------- error classification


def _never_asked() -> bool:
    raise AssertionError("stop_requested must not be consulted")


@pytest.mark.parametrize("stopped,status", [(True, "cancelled"), (False, "interrupted")])
def test_classify_cancellation_asks_for_a_user_stop(stopped: bool, status: str) -> None:
    err = classify_seat_error(TurnCancelledError("stop", partial_text=" half "), confirmed_resume=False,
                              stop_requested=lambda: stopped)
    assert (err.status, err.failure, err.usage_limit, err.outcome_unknown) == (status, None, False, False)
    assert err.partial_text == "half"


def test_classify_timeout_is_an_unconfirmed_interruption() -> None:
    err = classify_seat_error(TurnTimeoutError("turn timed out", thread_id="thr_9"), confirmed_resume=False,
                              stop_requested=_never_asked)
    assert (err.status, err.failure, err.thread_id) == ("interrupted", None, "thr_9")


def test_classify_unknown_cancellation_is_never_confirmed() -> None:
    exc = TurnCancelledError("stop", outcome_unknown=True)
    err = classify_seat_error(exc, confirmed_resume=False, stop_requested=_never_asked)
    assert (err.status, err.outcome_unknown) == ("interrupted", True)


def test_classify_clean_usage_limit_through_provider_failure() -> None:
    exc = TurnExecutionError("HTTP 429 Too Many Requests", usage={"total_tokens": 12})
    err = classify_seat_error(exc, confirmed_resume=False, stop_requested=_never_asked)
    assert (err.status, err.usage_limit, err.outcome_unknown) == ("error", True, False)
    assert err.failure is not None and err.failure.cls == "usage_limit" and err.failure.retryable
    assert err.usage == {"total_tokens": 12}


def test_classify_uncertain_usage_limit_is_not_a_clean_end() -> None:
    exc = TurnExecutionError("usage limit reached", outcome_unknown=True)
    err = classify_seat_error(exc, confirmed_resume=False, stop_requested=_never_asked)
    assert (err.status, err.usage_limit, err.outcome_unknown) == ("error", False, True)
    assert err.failure is not None and err.failure.cls == "outcome_unknown"


def test_classify_usage_limit_text_outside_a_provider_error() -> None:
    """Only a provider's `TurnExecutionError` ends a goal `usage_limited`; other errors keep `failed`."""
    err = classify_seat_error(ValueError("rate limit exceeded"), confirmed_resume=False, stop_requested=_never_asked)
    assert err.failure is not None and err.failure.cls == "usage_limit"
    assert (err.status, err.usage_limit) == ("error", False)


def test_classify_takes_the_drivers_failure_of_the_raised_error() -> None:
    """Rule A.3/6: the driver classified the failure (Codex `codexErrorInfo` rateLimitExceeded, with the reset time
    of the exhausted window); re-deriving it from the message alone ("slow down") lost the usage limit."""
    exc = CodexTurnError("Codex turn failed: slow down", error_info="rateLimitExceeded",
                         rate_limits={"primary": {"usedPercent": 100, "resetsAt": 1700000000}})
    assert classify_seat_error(exc, confirmed_resume=False, stop_requested=_never_asked).usage_limit is False
    err = classify_seat_error(exc, confirmed_resume=False, stop_requested=_never_asked, failure=codex_failure(exc))
    assert (err.status, err.usage_limit, err.outcome_unknown) == ("error", True, False)
    assert err.failure == codex_failure(exc) and err.failure.reset_at == 1700000000.0


def test_classify_driver_usage_limit_of_a_non_provider_error_is_no_clean_end() -> None:
    exc = ValueError("rate limit exceeded")
    err = classify_seat_error(exc, confirmed_resume=False, stop_requested=_never_asked, failure=classify_failure(exc))
    assert err.failure is not None and err.failure.cls == "usage_limit" and err.usage_limit is False


def test_run_turn_hands_the_terminal_failure_to_the_turn_engine() -> None:
    exc = CodexTurnError("Codex turn failed: slow down", error_info="rateLimitExceeded")
    failure = codex_failure(exc)

    class _Session:
        caps = default_capabilities(NATIVE_PROVIDER)

        def start_turn(self, inp: Any, emit: Any) -> None:
            emit(TurnTerminal("failed", failure, "reusable", error=exc))

    seen: List[Tuple[BaseException, Any]] = []
    with pytest.raises(CodexTurnError) as raised:
        run_turn(_Session(), None, TurnCallbacks(on_failure=lambda e, f: seen.append((e, f))))  # type: ignore[arg-type]
    assert raised.value is exc and seen == [(exc, failure)]


def test_fail_phase_uses_the_drivers_failure_only_for_the_error_it_classified() -> None:
    exc = CodexTurnError("Codex turn failed: slow down", error_info="rateLimitExceeded")
    turn, _host = _turn()
    turn._on_failure(exc, codex_failure(exc))
    assert turn._classify(exc).usage_limit is True
    other = TurnExecutionError("Codex turn failed: slow down")  # raised after the provider turn, e.g. by a fence
    assert turn._classify(other).usage_limit is False


@pytest.mark.parametrize("confirmed_resume", [True, False])
def test_classify_stale_resume_is_uncertain_only_for_a_confirmed_resume(confirmed_resume: bool) -> None:
    err = classify_seat_error(StaleInteractionError("workspace drifted"), confirmed_resume=confirmed_resume,
                              stop_requested=_never_asked)
    assert (err.status, err.outcome_unknown) == ("error", confirmed_resume)
    assert err.failure is not None and err.failure.cls == "provider_error"


def test_fail_phase_checkpoints_and_records_the_classified_error() -> None:
    turn, host = _turn(stop_directives=[{"room_id": "room_1", "cancel_all": True, "cancel_seats": []}])
    exc = TurnExecutionError("boom", partial_text="partial", thread_id="thr_x", outcome_unknown=True,
                             usage={"total_tokens": 9})
    turn.fail(exc)
    patches = host.log.coalescer.named("update_seat")
    (_, handle, patch), kwargs = patches[0]
    assert handle == "seat" and kwargs == {"checkpoint": True}
    assert patch["status"] == "error" and patch["partial_text"] == "partial" and patch["thread_id"] == "thr_x"
    assert patch["usage"] == {"total_tokens": 9}
    assert patches[1][0][2] == {"outcome_unknown": True}
    assert turn.st.total_tokens == 9 and turn.st.finished.is_set()
    assert turn.st.result == {"handle": "seat", "ok": False, "status": "error", "error": "boom", "text": "",
                              "outcome_unknown": True, "timed_out": False, "user_stopped": True}
    assert host.log.named("acknowledge_delivered_events") == []  # a failed turn acknowledges nothing


# --------------------------------------------------------------------------- compaction-baseline gate


def test_native_compaction_gate() -> None:
    compact = parse_slash_command("/compact")
    native = _instance(NATIVE_PROVIDER)
    assert native_compaction(compact, NATIVE_PROVIDER, native)
    assert not native_compaction(compact, NATIVE_PROVIDER, _instance(NATIVE_PROVIDER, native_compact=False))
    assert not native_compaction(compact, TEMPLATE_PROVIDER, _instance(TEMPLATE_PROVIDER))
    assert not native_compaction(parse_slash_command("/review"), NATIVE_PROVIDER, native)
    assert not native_compaction(None, NATIVE_PROVIDER, native)
    unavailable = Unavailable(instance_id=NATIVE_PROVIDER, code="disabled", reason="off")
    assert not native_compaction(compact, NATIVE_PROVIDER, unavailable)


def test_finalize_native_compact_writes_the_baseline_and_drops_the_warm_process() -> None:
    inst = _instance(NATIVE_PROVIDER)
    turn, host = _turn(slash="/compact", instance=inst, prev_usage={"total_tokens": 900})
    turn.finalize({"response": "", "usage": {"input_tokens": 40, "output_tokens": 2}})
    _, kwargs = _acknowledged(host)
    baseline = kwargs["last_usage"]["compact_baseline"]
    assert baseline["seq"] == 7 and baseline["total_tokens"] == 900
    assert inst.driver.session.reset_keys == ["room_1:seat"]


@pytest.mark.parametrize("provider,changes", [(TEMPLATE_PROVIDER, {}), (NATIVE_PROVIDER, {"native_compact": False})])
def test_finalize_template_compact_keeps_the_old_baseline(provider: str, changes: Dict[str, Any]) -> None:
    inst = _instance(provider, **changes)
    old_base = {"total_tokens": 100, "cache_read_tokens": 0, "compacted_at": 1.0, "seq": 2}
    turn, host = _turn(provider=provider, slash="/compact", instance=inst,
                       prev_usage={"total_tokens": 900, "compact_baseline": old_base})
    turn.finalize({"response": "summary", "usage": {"input_tokens": 40, "output_tokens": 2}})
    _, kwargs = _acknowledged(host)
    assert kwargs["last_usage"]["compact_baseline"] == old_base
    assert kwargs["last_usage"]["total_tokens"] == 42
    assert inst.driver.session.reset_keys == []


def test_usage_to_persist_without_usage_keeps_the_session_usage() -> None:
    usage = TurnUsage(raw={}, input_tokens=0, total_tokens=0, cost_raw=None, cost_usd=0.0, telemetry={})
    assert usage_to_persist({"total_tokens": 5}, usage, native_compact=False, reply_seq=7,
                            active_context_compaction=False) is None
    assert "compact_baseline" in usage_to_persist({"total_tokens": 5}, usage, native_compact=True, reply_seq=7,
                                                  active_context_compaction=False)


def test_usage_to_persist_records_the_input_delta_of_active_compaction() -> None:
    usage = TurnUsage(raw={"input_tokens": 50}, input_tokens=50, total_tokens=50, cost_raw=None, cost_usd=0.0,
                      telemetry={"input_tokens": 50})
    out = usage_to_persist({"input_tokens": 30}, usage, native_compact=False, reply_seq=7,
                           active_context_compaction=True)
    assert out["last_turn_input_tokens"] == 20 and usage.telemetry["last_turn_input_tokens"] == 20


# --------------------------------------------------------------------------- I7 acknowledgement


def test_ack_seqs_when_the_prompt_was_not_delivered() -> None:
    assert delivered_ack_seqs([3, 4, 5], {"seq": 5}, 7, prompt_delivered=True) == [3, 4, 5, 7]
    assert delivered_ack_seqs([3, 4, 5], {"seq": 5}, 7, prompt_delivered=False) == [5, 7]
    assert delivered_ack_seqs([3, 4, 5], None, 7, prompt_delivered=False) == [7]


@pytest.mark.parametrize("delivered,expected", [(None, [3, 4, 5, 7]), (True, [3, 4, 5, 7]), (False, [5, 7])])
def test_finalize_acknowledges_only_what_the_provider_received(delivered: Optional[bool], expected: List[int]) -> None:
    turn, host = _turn(instance=_instance(NATIVE_PROVIDER))
    out: Dict[str, Any] = {"response": "ok", "thread_id": "thr_1"}
    if delivered is not None:
        out["prompt_delivered"] = delivered
    turn.finalize(out)
    seqs, kwargs = _acknowledged(host)
    assert seqs == expected and kwargs["external_thread_id"] == "thr_1"
    assert turn.st.result is not None and turn.st.result["ok"] and turn.st.result["event"]["seq"] == 7


def test_finalize_of_a_sidecar_acknowledges_nothing() -> None:
    turn, host = _turn(instance=_instance(NATIVE_PROVIDER))
    turn.st.sidecar = True
    turn.finalize({"response": "side answer", "prompt_delivered": False})
    assert host.log.named("acknowledge_delivered_events") == []
    assert turn.st.result is not None and turn.st.result["status"] == "completed"


_USER_STOP = {"room_id": "room_1", "cancel_all": True, "cancel_seats": []}


@pytest.mark.parametrize("cancelled,directives,flagged", [
    (False, [], False),  # no Stop
    (True, [_USER_STOP], True),  # a user Stop reached the seat; it still answered
    (True, [], False),  # cancelled without a Stop directive (e.g. shutdown): not a user Stop
])
def test_finalize_marks_an_answer_delivered_despite_a_stop(cancelled: bool, directives: List[Dict[str, Any]],
                                                           flagged: bool) -> None:
    """E-6: the answer is kept and the seat stays `completed`; only the in-memory result says that a user Stop
    had reached the seat, so the Autopilot stop report lists it apart from the stopped seats."""
    turn, host = _turn(instance=_instance(NATIVE_PROVIDER), stop_directives=directives, cancelled=cancelled)
    turn.finalize({"response": "late answer", "thread_id": "thr_1"})
    result = turn.st.result
    assert result is not None and result["ok"] and result["status"] == "completed"
    assert result.get("stop_requested", False) is flagged
    assert host.log.named("append_event")  # the answer is kept


# --------------------------------------------------------------------------- lost-session retry


def test_retry_with_full_history_acknowledges_against_the_rebuilt_projection() -> None:
    """The provider lost the session: the retry rebuilds the full history from the wave's room snapshot, and
    every acknowledgement of the retried turn (context delivered, reply) uses that projection's cold-start
    floor. With the first (warm) projection's floor 0 the cleared session's watermark could never pass the
    history the rebuilt prompt deliberately left out, so later turns would re-send it."""
    turn, host = _turn(instance=_instance(NATIVE_PROVIDER))
    room = {"room_id": "room_1", "title": "Snapshot"}
    turn.w.room, turn.w.ap_prompt_override, turn.w.effective_parallel = room, "", 1
    full = {"text": "full history", "projected_seqs": [20, 21, 22], "cold_start_floor_seq": 19}
    projections: List[Dict[str, Any]] = []

    def _build_projection(room_id: str, **kwargs: Any) -> Dict[str, Any]:
        projections.append(kwargs)
        return full

    host.log.build_projection = _build_projection
    prompts: List[Tuple[str, Optional[str]]] = []

    def _invoke(prompt_text: str, tid: Optional[str]) -> Dict[str, Any]:
        prompts.append((prompt_text, tid))
        turn._on_context_delivered()
        return {"response": "ok"}

    turn._invoke = _invoke  # type: ignore[method-assign]
    out = turn._retry_with_full_history()
    assert prompts == [("full history", None)]
    [kwargs] = projections
    assert kwargs["force_full_history"] is True and kwargs["room"] is room
    assert turn.st.proj is full and turn.st.projected_seqs == [20, 21, 22]
    turn.finalize(out)
    acks = host.log.named("acknowledge_delivered_events")
    assert [(list(args[2]), kwargs["floor_seq"]) for args, kwargs in acks] == [([20, 21, 22], 19), ([20, 21, 22, 7], 19)]
