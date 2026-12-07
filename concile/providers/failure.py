"""Provider failure classification (plan v1.1 Anhang A.3 rule 6, pattern M8).

Every failed turn becomes one `ProviderFailure(cls, message, code, retryable, reset_at)` (the contract type
lives in `providers.base` and is re-exported here) with a redacted message of at most 4096 characters. Drivers
with structured error data classify from it first (Codex `codexErrorInfo` + rate-limit windows, the HTTP status
and `Retry-After` of `openai_http`, Claude Code's `rate_limit_event` / typed refusals); `classify_failure` is the shared fallback for the exception types and for
CLIs that report a quota or rate limit only as text (`reads_as_usage_limit`). The class is the single source the
retry policy (`providers.retry`), goals (`usage_limited`) and the Autopilot (`cls == "usage_limit"`, plan 5D)
read; none of them matches error text again.

`reset_at` (epoch seconds) is when a usage limit resets or, for a retryable provider error, the earliest time a
retry may be sent (HTTP `Retry-After`).
"""

from __future__ import annotations

import re
from typing import Optional, Union

from concile.providers.base import FAILURE_CLASSES, MAX_FAILURE_MESSAGE, ProviderFailure
from concile.providers.timeouts import TurnTimeoutError
from concile.redaction import SessionResumeError, TurnCancelledError, TurnExecutionError, redact_text

__all__ = ["FAILURE_CLASSES", "MAX_FAILURE_MESSAGE", "ProviderFailure", "classify_failure", "failure_message",
           "reads_as_usage_limit"]

# Quota / rate-limit wording of the CLIs that report it only as text (Claude Code, Antigravity, Hermes, Pi, ACP
# agents, and Codex messages without `codexErrorInfo`). No bare `429`: line or port numbers must not match.
# Claude Code 2.x names the exhausted limit between "hit/reached your" and "limit" ("You've hit your session
# limit", "... Opus limit", "... channel's monthly spend limit", "You've reached your Fable limit for this week")
# and reports exhausted credits as "You're out of usage credits" / "Your org is out of usage". Only that
# second-person sentence counts for an arbitrary limit name (ordinary text such as "may hit your memory limit"
# does not), and never a context-window limit.
_USAGE_LIMIT_TEXT_RE = re.compile(
    r"(?:usage\s+limit|rate\s+limit|quota\s+exceeded|too\s+many\s+requests|"
    r"try\s+again\s+at|credit\s+balance\s+is\s+too\s+low|"
    r"hit\s+your\s+(?:usage|rate|quota|plan|weekly|daily|token|message|spend)\s+limit|"
    r"\byou(?:['’]ve|\s+have)\s+(?:hit|reached)\s+your\s+(?:(?!context\b)[\w'’.-]+\s+){0,3}limit\b|"
    r"\bout\s+of\s+usage(?:\s+credits)?\b|"
    r"\b(?:http|status|code|error)\s*[:=]?\s*429\b|\b429\s+too\s+many)",
    re.IGNORECASE,
)


def failure_message(text: object) -> str:
    """Redacted, length-capped failure text."""
    return redact_text(str(text or ""))[:MAX_FAILURE_MESSAGE]


def reads_as_usage_limit(text: object) -> bool:
    """Whether a provider's error text reports a quota or rate limit (the text-only classification)."""
    return bool(_USAGE_LIMIT_TEXT_RE.search(str(text or "")))


def classify_failure(error: Union[BaseException, str], *, reset_at: Optional[float] = None) -> ProviderFailure:
    """Map a provider exception (or error text) to a `ProviderFailure`.

    A cancellation is not a failure (`TurnTerminal(status="cancelled")`); passing one raises `ValueError`.
    `reset_at` is kept for a usage limit and for any provider error (the retry policy reads it only when the
    driver marked the failure `retryable`).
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
    code: Optional[str] = None
    if isinstance(error, TurnExecutionError):
        code = None if error.exit_code is None else str(error.exit_code)
        if error.outcome_unknown:
            return ProviderFailure("outcome_unknown", message, code=code)
    if reads_as_usage_limit(error):
        return ProviderFailure("usage_limit", message, code=code, retryable=True, reset_at=reset)
    return ProviderFailure("provider_error", message, code=code, reset_at=reset)
