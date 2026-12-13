"""Claude Code stream-json terminal evidence and accounting boundaries."""

import pytest

from concile.claude_adapter import ClaudeTurnError, _ClaudeStream
from concile.providers.timeouts import TurnTimeoutError
from concile.providers.transport.oneshot import OneShotOutcome
from concile.redaction import TurnCancelledError, TurnExecutionError


def _parse(*records, status="exited", exit_code=0, bound=None):
    stream = _ClaudeStream(session_id=None, fork_session=False, model="m", json_schema=None, on_delta=None,
                           on_thinking=None, on_status=None, on_session_bound=bound, on_context_delivered=None)
    for record in records:
        stream.handle(record)
    return stream.finish(OneShotOutcome(status, exit_code, "timeout", ""), locale="en", session_id=None, effort="high")


@pytest.mark.parametrize("field,scope", [("total_cost_usd", "session"), ("cost_usd", "turn")])
def test_claude_reports_scope_with_cost(field, scope):
    result = _parse({"type": "result", "result": "ok", "result_index": 0, field: 0.8, "usage": {"output_tokens": 5}})
    assert result["usage"] == {"output_tokens": 5, "cost_scope": scope, "cost_usd": 0.8}
    assert result["cost_usd"] == 0.8


@pytest.mark.parametrize("status,exit_code,error", [
    ("cancelled", None, TurnCancelledError), ("timeout", None, TurnTimeoutError), ("exited", 1, ClaudeTurnError),
])
def test_claude_cost_survives_process_failure(status, exit_code, error):
    with pytest.raises(error) as exc:
        _parse({"type": "result", "result": "partial", "total_cost_usd": 0.6}, status=status, exit_code=exit_code)
    assert exc.value.usage == {"cost_scope": "session", "cost_usd": 0.6}
    assert exc.value.partial_text == "partial"


@pytest.mark.parametrize("amount", [True, float("nan"), float("inf"), -1, 10 ** 330])
def test_invalid_cost_does_not_become_a_charge(amount):
    result = _parse({"type": "result", "result": "ok", "total_cost_usd": amount, "usage": {"cost_usd": 1}})
    assert result["cost_usd"] is None and "cost_usd" not in result["usage"]
    assert result["usage"]["cost_uncertain"]


def test_claude_two_input_probe_has_no_per_request_correlation():
    # Reduced Claude Code 2.1.341 --bare stream-json probe with two user frames and no credentials.
    # session_id, UUIDs and text replaced. result_index orders the records but does not identify either request.
    records = [
        {"type": "result", "session_id": "sid", "uuid": "a", "result_index": 0, "is_error": True,
         "subtype": "success", "terminal_reason": "api_error", "total_cost_usd": 0, "result": "first"},
        {"type": "result", "session_id": "sid", "uuid": "b", "result_index": 1, "is_error": True,
         "subtype": "success", "terminal_reason": "api_error", "total_cost_usd": 0, "result": "second"},
    ]
    with pytest.raises(TurnExecutionError) as exc:
        _parse(*records, exit_code=1)
    assert exc.value.pause_autopilot and exc.value.outcome_unknown
    assert exc.value.partial_text == "first\n\nsecond"
    assert exc.value.usage == {"result_count": 2, "cost_scope": "session", "cost_usd": 0}
    assert exc.value.exit_code == 1


def test_claude_conflicting_session_does_not_rebind_or_bill_foreign_output():
    bound = []
    with pytest.raises(TurnExecutionError) as exc:
        _parse({"type": "result", "session_id": "one", "result": "first", "total_cost_usd": 0.6},
               {"type": "result", "session_id": "two", "result": "foreign", "total_cost_usd": 1},
               bound=lambda sid, _: bound.append(sid))
    assert bound == ["one"] and exc.value.thread_id == "one"
    assert exc.value.pause_autopilot and exc.value.outcome_unknown
    assert exc.value.partial_text == "first"
    assert exc.value.usage["cost_usd"] == 0.6


def test_duplicate_limit_result_does_not_authorize_an_automatic_retry():
    from concile.providers.oneshot_drivers import claude_failure

    result = {"type": "result", "session_id": "one", "result": "declined", "is_error": True}
    with pytest.raises(TurnExecutionError) as exc:
        _parse(dict(result, api_error="usage_limit_reached"), result, exit_code=1)
    failure = claude_failure(exc.value)
    assert failure.cls == "outcome_unknown" and not failure.retryable
    assert exc.value.pause_autopilot and exc.value.usage["result_count"] == 2


def test_multiple_turn_charges_are_not_assigned_to_a_single_input():
    with pytest.raises(TurnExecutionError) as exc:
        _parse({"type": "result", "result": "first", "cost_usd": 0.6},
               {"type": "result", "result": "second", "cost_usd": 0.8})
    assert exc.value.usage == {"result_count": 2, "cost_scope": "turn", "cost_uncertain": True}
    assert exc.value.partial_text == "first\n\nsecond"
    assert exc.value.pause_autopilot and exc.value.outcome_unknown
