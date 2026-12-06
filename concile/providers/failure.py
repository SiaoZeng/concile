"""Provider failure classification (plan v1.1 Anhang A.3 rule 6, pattern M8).

Every failed turn becomes one `ProviderFailure(cls, message, code, retryable, reset_at)` (the contract type
lives in `providers.base` and is re-exported here) with a redacted message of at most 4096 characters. Usage
limits reuse the existing detection (`autopilot.is_usage_limit_error`), so Autopilot, goals and the failure
class agree on what a quota/rate-limit error is (5D later switches the Autopilot to `cls == "usage_limit"`).
"""

from __future__ import annotations

from typing import Optional, Union

from concile.autopilot import is_usage_limit_error
from concile.providers.base import FAILURE_CLASSES, MAX_FAILURE_MESSAGE, ProviderFailure
from concile.providers.timeouts import TurnTimeoutError
from concile.redaction import SessionResumeError, TurnCancelledError, TurnExecutionError, redact_text

__all__ = ["FAILURE_CLASSES", "MAX_FAILURE_MESSAGE", "ProviderFailure", "classify_failure", "failure_message"]


def failure_message(text: object) -> str:
    """Redacted, length-capped failure text."""
    return redact_text(str(text or ""))[:MAX_FAILURE_MESSAGE]


def classify_failure(error: Union[BaseException, str], *, reset_at: Optional[float] = None) -> ProviderFailure:
    """Map a provider exception (or error text) to a `ProviderFailure`.

    A cancellation is not a failure (`TurnTerminal(status="cancelled")`); passing one raises `ValueError`.
    """
    if isinstance(error, TurnCancelledError):
        raise ValueError("a cancelled turn is not a provider failure")
    message = failure_message(error)
    reset = float(reset_at) if reset_at is not None else None
    if isinstance(error, TurnTimeoutError):
        return ProviderFailure("timeout", message, retryable=True)
    if isinstance(error, SessionResumeError):
        return ProviderFailure("session_lost", message)
    if isinstance(error, PermissionError):
        return ProviderFailure("access_blocked", message)
    if isinstance(error, TurnExecutionError):
        code = None if error.exit_code is None else str(error.exit_code)
        if error.outcome_unknown:
            return ProviderFailure("outcome_unknown", message, code=code)
        if is_usage_limit_error(str(error)):
            return ProviderFailure("usage_limit", message, code=code, retryable=True, reset_at=reset)
        return ProviderFailure("provider_error", message, code=code)
    if is_usage_limit_error(str(error)):
        return ProviderFailure("usage_limit", message, retryable=True, reset_at=reset)
    return ProviderFailure("provider_error", message)
