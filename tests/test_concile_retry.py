"""Generic retry/backoff of provider turns (plan task 5D): the pure policy, per-instance config, the cancellable
wait, and the Autopilot's usage-limit stop through the failure class (no regex on error text).

Deterministic: injected clocks and jitter, no real sleeps, no real provider turns.
"""

from __future__ import annotations

import sys
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from concile.autopilot import evaluate_autopilot_round, format_reset_time, parse_seat_signal
from concile.claude_adapter import ClaudeCodeAdapter, ClaudeTurnError
from concile.codex_adapter import CodexTurnError
from concile.i18n import t
from concile.providers.base import ProviderFailure
from concile.providers.codex.session import codex_failure
from concile.providers.drivers import CLI_RETRY_DEFAULT, DRIVER_SPECS, HTTP_RETRY_DEFAULT
from concile.providers.failure import classify_failure, reads_as_usage_limit
from concile.providers.instances import validate_instance
from concile.providers.oneshot_drivers import claude_failure
from concile.providers.openai_http.runtime import HttpTurnError
from concile.providers.openai_http.session import _failure as http_failure
from concile.providers.retry import (
    GIVE_UP_REASONS,
    AttemptFacts,
    GiveUp,
    Retry,
    RetryPolicy,
    parse_retry_lines,
    wait_for_retry,
)
from concile.redaction import TurnExecutionError
from concile.turns.seat_turn import classify_seat_error

NOW = 1_800_000_000.0
POLICY = RetryPolicy(max_attempts=3, base_delay_s=2.0, max_delay_s=60.0, jitter=0.2)
LIMIT = ProviderFailure("usage_limit", "HTTP 429", code="http_429", retryable=True)
BUSY = ProviderFailure("provider_error", "HTTP 503", code="http_503", retryable=True)


# --------------------------------------------------------------------------- the policy table


@pytest.mark.parametrize("failure, attempt, facts, expected", [
    # retried: exponential backoff from base_delay_s (rand=0.5 places no jitter)
    (LIMIT, 1, AttemptFacts(), Retry(2.0, 2, "usage_limit")),
    (BUSY, 2, AttemptFacts(), Retry(4.0, 3, "provider_error")),
    # exhausted: max_attempts counts the first attempt
    (BUSY, 3, AttemptFacts(), GiveUp("attempts_exhausted")),
    # never retried, whatever the class: a Stop, side effects, a (partly) delivered prompt
    (LIMIT, 1, AttemptFacts(cancelled=True), GiveUp("cancelled")),
    (LIMIT, 1, AttemptFacts(side_effects=True), GiveUp("side_effects")),
    (LIMIT, 1, AttemptFacts(prompt_delivered=True), GiveUp("prompt_delivered")),
    (LIMIT, 1, AttemptFacts(prompt_delivered=True, side_effects=True, cancelled=True), GiveUp("cancelled")),
    # auth / config errors, uncertain outcomes, lost sessions and access refusals are not retryable
    (ProviderFailure("provider_error", "HTTP 401", code="auth"), 1, AttemptFacts(), GiveUp("not_retryable")),
    (ProviderFailure("provider_error", "no model", code="no_model"), 1, AttemptFacts(), GiveUp("not_retryable")),
    (ProviderFailure("outcome_unknown", "lost", retryable=True), 1, AttemptFacts(), GiveUp("not_retryable")),
    (ProviderFailure("session_lost", "gone", retryable=True), 1, AttemptFacts(), GiveUp("not_retryable")),
    (ProviderFailure("access_blocked", "denied", retryable=True), 1, AttemptFacts(), GiveUp("not_retryable")),
    # a retryable class the policy does not name
    (ProviderFailure("timeout", "idle", retryable=True), 1, AttemptFacts(), GiveUp("class_not_retried")),
])
def test_policy_table(failure: ProviderFailure, attempt: int, facts: AttemptFacts, expected: Any) -> None:
    assert POLICY.decide(failure, attempt, NOW, facts=facts, rand=0.5) == expected


def test_give_up_reasons_are_the_documented_vocabulary() -> None:
    failures = [LIMIT, BUSY, ProviderFailure("provider_error", "x"), ProviderFailure("timeout", "x", retryable=True)]
    seen = {d.reason for f in failures for a in (1, 3) for facts in (AttemptFacts(), AttemptFacts(cancelled=True),
                                                                      AttemptFacts(side_effects=True),
                                                                      AttemptFacts(prompt_delivered=True))
            for d in [POLICY.decide(f, a, NOW, facts=facts)] if isinstance(d, GiveUp)}
    assert seen <= set(GIVE_UP_REASONS)


def test_backoff_is_capped_and_jitter_is_bounded_and_deterministic() -> None:
    policy = RetryPolicy(max_attempts=5, base_delay_s=10.0, max_delay_s=30.0, jitter=0.5)
    assert [policy.decide(BUSY, a, NOW).delay_s for a in (1, 2, 3, 4)] == [10.0, 20.0, 30.0, 30.0]
    assert policy.decide(BUSY, 1, NOW, rand=0.0).delay_s == 5.0  # -50 %
    assert policy.decide(BUSY, 1, NOW, rand=1.0).delay_s == 15.0  # +50 %
    assert policy.decide(BUSY, 3, NOW, rand=1.0).delay_s == 30.0  # never above max_delay_s
    assert policy.decide(BUSY, 1, NOW, rand=0.3) == policy.decide(BUSY, 1, NOW, rand=0.3)


def test_backoff_honours_retry_after_exactly_and_never_waits_beyond_max_delay() -> None:
    after_7s = ProviderFailure("usage_limit", "429", retryable=True, reset_at=NOW + 7.0)
    assert POLICY.decide(after_7s, 1, NOW, rand=1.0) == Retry(7.0, 2, "usage_limit")  # no jitter on a reset time
    past = ProviderFailure("provider_error", "503", retryable=True, reset_at=NOW - 5.0)
    assert POLICY.decide(past, 1, NOW) == Retry(0.0, 2, "provider_error")
    in_hours = ProviderFailure("usage_limit", "quota", retryable=True, reset_at=NOW + 3 * 3600.0)
    assert POLICY.decide(in_hours, 1, NOW) == GiveUp("reset_too_far")


def test_retry_after_from_the_http_driver_reaches_the_decision() -> None:
    exc = HttpTurnError("Local: HTTP 429", code="http_429", retryable=True, reset_at=NOW + 12.0, status=429)
    failure = http_failure(exc)
    assert (failure.cls, failure.reset_at) == ("usage_limit", NOW + 12.0)
    assert HTTP_RETRY_DEFAULT.decide(failure, 1, NOW) == Retry(12.0, 2, "usage_limit")
    unavailable = HttpTurnError("Local: HTTP 503", code="http_503", retryable=True, reset_at=NOW + 3.0, status=503)
    assert HTTP_RETRY_DEFAULT.decide(http_failure(unavailable), 1, NOW) == Retry(3.0, 2, "provider_error")
    denied = HttpTurnError("Local: HTTP 401", code="auth", retryable=False, status=401)
    assert HTTP_RETRY_DEFAULT.decide(http_failure(denied), 1, NOW) == GiveUp("not_retryable")


@pytest.mark.parametrize("kwargs", [
    {"max_attempts": 0}, {"max_attempts": 6}, {"max_attempts": True}, {"base_delay_s": -1.0},
    {"max_delay_s": 301.0}, {"jitter": 1.5}, {"base_delay_s": 10.0, "max_delay_s": 5.0},
    {"classes": frozenset({"session_lost"})}, {"classes": frozenset({"outcome_unknown"})},
    {"max_delay_s": float("inf")},
])
def test_policy_rejects_unsafe_values(kwargs: Dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        RetryPolicy(**kwargs)


# --------------------------------------------------------------------------- per-driver defaults, per-instance override


def test_driver_defaults() -> None:
    for kind, spec in DRIVER_SPECS.items():
        expected = HTTP_RETRY_DEFAULT if kind == "openai_http" else CLI_RETRY_DEFAULT
        assert spec.retry_policy({}) == expected, kind
        assert spec.config_schema[-1].name == "retry" and spec.config_schema[-1].optional, kind
    assert HTTP_RETRY_DEFAULT.enabled and not CLI_RETRY_DEFAULT.enabled
    assert HTTP_RETRY_DEFAULT.classes == CLI_RETRY_DEFAULT.classes == frozenset({"usage_limit", "provider_error"})


def test_instance_override_is_validated_normalized_and_applied() -> None:
    spec = validate_instance(instance_id="pi-retry", driver="pi",
                             config={"retry": [" classes = timeout , usage_limit", "max_attempts=3", "", "max_delay_s=120"]})
    # Canonical lines (key order, sorted classes), only the overridden keys.
    assert spec.config == {"retry": ["max_attempts=3", "max_delay_s=120", "classes=timeout,usage_limit"]}
    policy = DRIVER_SPECS["pi"].retry_policy(spec.config)
    assert policy == RetryPolicy(max_attempts=3, max_delay_s=120.0, classes=frozenset({"timeout", "usage_limit"}))
    # Without an override the stored config keeps its exact shape (no `retry` key).
    assert validate_instance(instance_id="pi-plain", driver="pi").config == {}
    http = validate_instance(instance_id="local", driver="openai_http",
                             config={"base_url": "http://127.0.0.1:8013/v1", "retry": ["max_attempts=1"]})
    assert not DRIVER_SPECS["openai_http"].retry_policy(http.config).enabled  # retries switched off


@pytest.mark.parametrize("lines, fragment", [
    (["max_attempts=6"], "max_attempts"),
    (["max_attempts=two"], "integer"),
    (["max_attempts=2", "max_attempts=3"], "twice"),
    (["jitter=nan"], "finite"),
    (["base_delay_s=30", "max_delay_s=10"], "must not exceed"),
    (["max_delay_s=1"], "must not exceed"),  # merged with the driver default base_delay_s=2
    (["classes=session_lost"], "classes"),
    (["backoff=2"], "key=value"),
    (["max_attempts"], "key=value"),
    ("max_attempts=2", "list"),
])
def test_instance_override_rejects_invalid_lines(lines: Any, fragment: str) -> None:
    with pytest.raises(ValueError, match=fragment) as info:
        validate_instance(instance_id="acp-retry", driver="acp",
                          config={"flavor": "generic", "command": "/opt/agent", "retry": lines})
    assert str(info.value).startswith("acp: retry ")
    with pytest.raises(ValueError):
        parse_retry_lines("acp", lines, CLI_RETRY_DEFAULT)


def test_default_instances_cannot_change_their_retry_policy() -> None:
    spec = validate_instance(instance_id="codex", driver="codex", config={"retry": ["max_attempts=2"]})
    from concile.providers.instances import is_builtin_default

    assert not is_builtin_default(spec)  # the registry reports it `default_modified`


# --------------------------------------------------------------------------- the cancellable wait


class _Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


class _ClockEvent(threading.Event):
    """A Stop event whose `wait` advances the fake clock instead of sleeping; `stop_at` sets it at that time."""

    def __init__(self, clock: _Clock, stop_at: Optional[float] = None) -> None:
        super().__init__()
        self.clock, self.stop_at, self.waits = clock, stop_at, []  # type: ignore[var-annotated]

    def wait(self, timeout: Optional[float] = None) -> bool:
        self.waits.append(timeout)
        if self.stop_at is not None and self.clock.now + (timeout or 0.0) >= self.stop_at:
            self.clock.now = self.stop_at
            self.set()
        else:
            self.clock.now += timeout or 0.0
        return self.is_set()


def test_wait_runs_the_full_delay_in_poll_slices() -> None:
    clock = _Clock()
    stop = _ClockEvent(clock)
    assert wait_for_retry(1.0, stop, lambda: False, clock=clock, poll_s=0.25) is True
    assert clock.now == pytest.approx(1.0) and len(stop.waits) == 4


def test_stop_ends_the_wait_at_once() -> None:
    clock = _Clock()
    stop = _ClockEvent(clock, stop_at=0.05)
    assert wait_for_retry(30.0, stop, lambda: stop.is_set(), clock=clock) is False
    assert clock.now == pytest.approx(0.05)
    already = _ClockEvent(clock)
    already.set()
    assert wait_for_retry(30.0, already, lambda: True, clock=clock) is False and already.waits == []


def test_other_cancellation_sources_are_polled() -> None:
    clock = _Clock()
    flags = {"cancelled": False}

    def cancelled() -> bool:
        flags["cancelled"] = flags["cancelled"] or clock.now >= 0.3
        return flags["cancelled"]

    assert wait_for_retry(30.0, _ClockEvent(clock), cancelled, clock=clock, poll_s=0.1) is False
    assert clock.now == pytest.approx(0.3)


# --------------------------------------------------------------------------- Autopilot: usage limit by class


def _seat_result(exc: BaseException, failure: Optional[ProviderFailure]) -> Dict[str, Any]:
    """The seat result `SeatTurn.fail` records for `exc` (classified by its driver as `failure`)."""
    err = classify_seat_error(exc, confirmed_resume=False, stop_requested=lambda: False, failure=failure)
    return {"handle": "seat", "ok": False, "status": err.status, "error": err.message, "text": "",
            "outcome_unknown": err.outcome_unknown, "timed_out": False, "user_stopped": False,
            "failure_class": err.failure.cls if err.failure is not None else "",
            "reset_at": err.failure.reset_at if err.failure is not None else None}


def _evaluate(results: List[Dict[str, Any]], locale: str = "en") -> Dict[str, Any]:
    return evaluate_autopilot_round(
        auto_mode="complete", round_num=1, max_rounds=5, results=results, enabled_handles=["seat", "peer"],
        done_seats=set(), dissent=None, workspace_changed=True, no_progress_streak=0, locale=locale)


def _claude_usage_limit_error(tmp_path: Path) -> BaseException:
    script = f"""#!{sys.executable}
import json, sys
sys.stdin.read()
print(json.dumps({{"type": "system", "subtype": "init", "session_id": "cl_lim", "model": "claude-opus-4-6"}}), flush=True)
print(json.dumps({{"type": "result", "session_id": "cl_lim", "is_error": True,
                   "result": "Claude AI usage limit reached|1767225600"}}), flush=True)
"""
    fake_bin = tmp_path / "fake_claude_limit"
    fake_bin.write_text(script, encoding="utf-8")
    fake_bin.chmod(0o755)
    with pytest.raises(Exception) as info:
        ClaudeCodeAdapter(claude_bin=str(fake_bin)).run_turn("work", run_key="r:claude", workspace_path=str(tmp_path),
                                                              timeout=20)
    return info.value


def test_autopilot_stops_on_usage_limit_by_class_for_codex_openai_http_and_claude(tmp_path: Path) -> None:
    windows = {"primary": {"usedPercent": 100, "resetsAt": int(NOW) + 600}}
    codex_exc = CodexTurnError("Codex turn failed: slow down", error_info="rateLimitExceeded", rate_limits=windows)
    http_exc = HttpTurnError("Local: slow down", code="http_429", retryable=True, reset_at=NOW + 30.0, status=429)
    claude_exc = _claude_usage_limit_error(tmp_path)
    cases = [(codex_exc, codex_failure(codex_exc), NOW + 600.0), (http_exc, http_failure(http_exc), NOW + 30.0),
             (claude_exc, claude_failure(claude_exc), None)]
    for exc, failure, reset_at in cases:
        result = _seat_result(exc, failure)
        assert (result["failure_class"], result["reset_at"]) == ("usage_limit", reset_at), exc
        decision = _evaluate([result])
        assert (decision["action"], decision["reason_code"]) == ("stop_andon", "usage_limit"), exc
        if reset_at is None:
            assert "reset_at" not in decision
            assert decision["reason_text"] == t("autopilot.stop.usage_limit", "en", seats="@seat")
        else:
            assert decision["reset_at"] == reset_at
            assert decision["reason_text"] == t("autopilot.stop.usage_limit_reset", "en", seats="@seat",
                                                reset=format_reset_time(reset_at))


def test_the_stop_note_shows_a_reset_only_when_every_limited_seat_reported_one() -> None:
    def limited(handle: str, reset_at: Optional[float]) -> Dict[str, Any]:
        return {"handle": handle, "ok": False, "status": "error", "error": "quota", "text": "",
                "failure_class": "usage_limit", "reset_at": reset_at}

    both = _evaluate([limited("seat", NOW + 60), limited("peer", NOW + 900)], locale="de")
    assert both["reset_at"] == NOW + 900 and format_reset_time(NOW + 900) in both["reason_text"]
    assert both["reason_text"].startswith("[Autopilot] Pausiert")
    one_unknown = _evaluate([limited("seat", NOW + 60), limited("peer", None)])
    assert "reset_at" not in one_unknown and one_unknown["reason_code"] == "usage_limit"


def test_old_regex_only_case_is_still_detected_through_the_classification() -> None:
    """The text that the Autopilot regex matched before 5D now reaches it as the failure class."""
    for exc in (RuntimeError("You've hit your usage limit. Try again at Dec 3rd, 2026 8:19 PM."),
                TurnExecutionError("Pi turn failed: rate limit 429")):
        result = _seat_result(exc, None)  # no driver classification: the generic fallback
        assert result["failure_class"] == "usage_limit"
        assert _evaluate([result])["reason_code"] == "usage_limit"


def test_error_text_alone_no_longer_stops_the_autopilot_as_a_usage_limit() -> None:
    text = "You've hit your usage limit."
    assert parse_seat_signal("", handle="seat", enabled_handles=["seat"], mode="chat", ok=False,
                             error=text)["status"] == "error"
    assert parse_seat_signal("", handle="seat", enabled_handles=["seat"], mode="chat", ok=False, error="boom",
                             failure_class="usage_limit", reset_at=NOW)["reset_at"] == NOW
    # An uncertain outcome is classified `outcome_unknown` even when its text reads like a limit.
    unknown = TurnExecutionError("usage limit reached mid-turn", outcome_unknown=True)
    assert _seat_result(unknown, None)["failure_class"] == "outcome_unknown"


# --------------------------------------------------------------------------- Claude Code 2.x usage limits
CLAUDE_2X_LIMIT_TEXTS = [
    "You've hit your session limit \u00b7 resets 3pm (Europe/Berlin)",
    "You've hit your weekly limit \u00b7 resets Mon 10am",
    "You've hit your Opus limit \u00b7 resets Mon 10am",
    "You've hit your monthly spend limit.",
    "You've hit your channel's monthly spend limit.",
    "You\u2019ve hit your session limit",
    "You've reached your Fable limit for this week.",
    "You're out of usage credits. Run /usage-credits to keep using Opus.",
    "Your org is out of usage \u00b7 add funds to continue",
    "Claude AI usage limit reached|1767225600",  # the 1.x shape
]
NOT_LIMIT_TEXTS = [
    "The build may hit your memory limit on large inputs",
    "You've reached your destination",
    "You've hit your stride",
    "You've reached your context window limit",
    "Prompt is too long",
    "Error: unexpected token at line 429 of parser.py",
    "limit the output to 10 lines",
]


@pytest.mark.parametrize("text", CLAUDE_2X_LIMIT_TEXTS)
def test_claude_2x_limit_phrasings_read_as_usage_limit(text: str) -> None:
    assert reads_as_usage_limit(text)
    assert classify_failure(TurnExecutionError(f"claude CLI exited 1: {text}")).cls == "usage_limit"


@pytest.mark.parametrize("text", NOT_LIMIT_TEXTS)
def test_ordinary_text_mentioning_a_limit_is_not_a_usage_limit(text: str) -> None:
    assert not reads_as_usage_limit(text)
    assert classify_failure(TurnExecutionError(text)).cls == "provider_error"


RESETS_AT = 1765119600


def _fake_claude(tmp_path: Path, records: List[Dict[str, Any]], *, exit_code: int) -> str:
    """A fake `claude -p` printing `records` as stream-json lines, then exiting with `exit_code`."""
    script = f"""#!{sys.executable}
import json, sys
sys.stdin.read()
for rec in {records!r}:
    print(json.dumps(rec), flush=True)
sys.exit({exit_code})
"""
    fake_bin = tmp_path / "fake_claude_2x"
    fake_bin.write_text(script, encoding="utf-8")
    fake_bin.chmod(0o755)
    return str(fake_bin)


def _claude_turn_error(tmp_path: Path, records: List[Dict[str, Any]], *, exit_code: int = 1) -> BaseException:
    with pytest.raises(Exception) as info:
        ClaudeCodeAdapter(claude_bin=_fake_claude(tmp_path, records, exit_code=exit_code)).run_turn(
            "work", run_key="r:claude", workspace_path=str(tmp_path), access_mode="full-access", timeout=20)
    return info.value


def _rate_limit_event(status: str, **extra: Any) -> Dict[str, Any]:
    info = {"status": status, "resetsAt": RESETS_AT, "rateLimitType": "five_hour", "isUsingOverage": False, **extra}
    return {"type": "rate_limit_event", "rate_limit_info": info, "uuid": "u1", "session_id": "cl_2x"}


# Deliberately text the regex does not know: only the structured records can classify these turns.
_OPAQUE = "Request refused (see /usage)"
_INIT = {"type": "system", "subtype": "init", "session_id": "cl_2x", "model": "opus"}
_FAILED_RESULT = {"type": "result", "subtype": "success", "is_error": True, "result": _OPAQUE, "session_id": "cl_2x"}


def test_claude_structured_usage_limit_carries_the_reset_time(tmp_path: Path) -> None:
    """Claude Code 2.1.x: `rate_limit_event{status: rejected, resetsAt}` plus the typed refusal of the assistant
    record (`error: rate_limit`, `api_error: usage_limit_reached` with its `rate_limit_info`)."""
    refusal = {"type": "assistant", "error": "rate_limit", "api_error": "usage_limit_reached",
               "api_error_params": {"rate_limit_info": {"status": "rejected", "resetsAt": RESETS_AT + 60}},
               "message": {"model": "<synthetic>", "role": "assistant", "content": [{"type": "text", "text": _OPAQUE}]},
               "session_id": "cl_2x"}
    exc = _claude_turn_error(tmp_path, [_INIT, _rate_limit_event("rejected"), refusal, _FAILED_RESULT])
    assert classify_failure(exc).cls == "provider_error"  # the text alone says nothing
    failure = claude_failure(exc)
    assert failure == ProviderFailure("usage_limit", failure.message, code="usage_limit_reached", retryable=True,
                                      reset_at=float(RESETS_AT + 60))
    result = _seat_result(exc, failure)
    assert (result["failure_class"], result["reset_at"]) == ("usage_limit", float(RESETS_AT + 60))
    assert _evaluate([result])["reset_at"] == float(RESETS_AT + 60)


@pytest.mark.parametrize("records, code, reset_at", [
    # The reviewer's reproduction shape: `assistant.error` itself names the refusal; reset from the event.
    ([_rate_limit_event("rejected"), {"type": "assistant", "error": "usage_limit_reached", "session_id": "cl_2x",
                                      "message": {"role": "assistant", "content": []}}], "usage_limit_reached",
     float(RESETS_AT)),
    # Only the result record carries the typed refusal.
    ([{**_FAILED_RESULT, "api_error": "usage_limit_reached"}], "usage_limit_reached", None),
    # A rejected window without overage cover and nothing typed: the window's limit type and reset.
    ([_rate_limit_event("rejected")], "five_hour", float(RESETS_AT)),
])
def test_claude_structured_limit_variants(tmp_path: Path, records: List[Dict[str, Any]], code: str,
                                          reset_at: Optional[float]) -> None:
    end = [] if records[-1]["type"] == "result" else [_FAILED_RESULT]
    exc = _claude_turn_error(tmp_path, [_INIT, *records, *end])
    failure = claude_failure(exc)
    assert (failure.cls, failure.code, failure.reset_at, failure.retryable) == ("usage_limit", code, reset_at, True)


@pytest.mark.parametrize("records", [
    [_rate_limit_event("rejected", overageStatus="allowed")],  # paid extra usage covers the window
    [_rate_limit_event("rejected"), _rate_limit_event("allowed")],  # superseded by an allowed window
    [_rate_limit_event("allowed_warning")],
])
def test_claude_failure_without_a_refusal_stays_a_provider_error(tmp_path: Path, records: List[Dict[str, Any]]) -> None:
    exc = _claude_turn_error(tmp_path, [_INIT, *records, _FAILED_RESULT])
    assert claude_failure(exc).cls == "provider_error"


def test_claude_limit_evidence_never_fails_a_successful_turn_or_hides_an_uncertain_outcome(tmp_path: Path) -> None:
    ok = [_INIT, _rate_limit_event("rejected"), {"type": "result", "subtype": "success", "is_error": False,
                                                 "result": "done", "session_id": "cl_2x"}]
    out = ClaudeCodeAdapter(claude_bin=_fake_claude(tmp_path, ok, exit_code=0)).run_turn(
        "work", run_key="r:claude", workspace_path=str(tmp_path), access_mode="full-access", timeout=20)
    assert out["response"] == "done"
    unknown = ClaudeTurnError("usage limit reached mid-turn", limit_code="usage_limit_reached",
                              reset_at=float(RESETS_AT), outcome_unknown=True)
    assert claude_failure(unknown).cls == "outcome_unknown"

