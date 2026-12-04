"""Standalone secret redaction, error types, token validation, and path containment guards.

Pure Python 3.9+ standard library — zero external runtime dependencies.
"""

from __future__ import annotations

import re
import threading
import time
from collections import OrderedDict
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

MAX_RESULT_CHARS = 32_000
_SAFE_CLI_TOKEN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/@-]{0,127}$")
_ID_TOKEN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,95}$")
_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:@/-]{0,127}$")
_LEASE_KEY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:@/-]{0,191}$")
_SEAT_HANDLE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")

# Conservative egress redaction patterns so secrets never leak across app boundaries.
_SECRET_PATTERNS: Tuple[Tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(?i)(authorization\s*[:=]\s*bearer\s+)[A-Za-z0-9._~+/=-]{8,}"), r"\1<REDACTED>"),
    (re.compile(r"(?i)\b(bearer\s+)[A-Za-z0-9._~+/=-]{16,}"), r"\1<REDACTED>"),
    (
        re.compile(
            r"\b(?:"
            r"sk-[A-Za-z0-9_-]{16,}|"
            r"gh[pousr]_[A-Za-z0-9]{20,}|"
            r"AIza[0-9A-Za-z_-]{20,}|"
            r"(?:AKIA|ASIA)[0-9A-Z]{16}|"
            r"xox[baprs]-[A-Za-z0-9-]{10,}|"
            r"\d{8,10}:[A-Za-z0-9_-]{35}|"
            r"eyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"
            r")\b"
        ),
        "<REDACTED>",
    ),
    (re.compile(r"(https?://)([^:@/\s]+):([^@/\s]+)@"), r"\1\2:<REDACTED>@"),
    (re.compile(r"(?i)(#cap=)[A-Za-z0-9._~+/=-]{8,}"), r"\1<REDACTED>"),
    (re.compile(r"(?i)(\bconcile_session(?:_\d+)?=)[A-Za-z0-9._~+/=-]{8,}"), r"\1<REDACTED>"),
    (
        # NOTE: no leading `[A-Za-z0-9_]*` identifier prefix. That prefix made the pattern O(n²)
        # on long word-character runs (base64 blobs, hashes, minified code: 7 s for 23 KB) while
        # matching exactly the same spans at the keyword; the untouched prefix (e.g. `GITHUB_`)
        # stays in the output either way, so redaction results are identical.
        re.compile(
            r"(?i)((?:api[_-]?key|token|secret|password|private[_-]?key|session[_-]?proof|capability)\b\s*[:=]\s*['\"]?)"
            r"([^\s'\",;}{&]{8,})"
        ),
        r"\1<REDACTED>",
    ),
    (
        re.compile(r"-----BEGIN (?:[A-Z0-9 ]+ )?PRIVATE KEY-----[\s\S]*?-----END (?:[A-Z0-9 ]+ )?PRIVATE KEY-----"),
        "<REDACTED_KEY>",
    ),
)

VALID_EVENT_KINDS = frozenset({
    "question",
    "proposal",
    "critique",
    "decision",
    "artifact_ref",
    "system_note",
})

VALID_MODES = frozenset({"blind", "critique", "direct"})


class SessionResumeError(RuntimeError):
    """Raised ONLY when a provider confirms an external thread/session ID cannot be resumed."""


class TurnCancelledError(RuntimeError):
    """Raised when an active or queued turn was cancelled explicitly via Stop."""

    def __init__(
        self,
        message: str,
        *,
        partial_text: str = "",
        partial_thinking: str = "",
        thread_id: str = "",
        turn_id: str = "",
        terminal_status: str = "cancelled",
        outcome_unknown: bool = False,
        usage: Optional[Dict[str, Any]] = None,
    ) -> None:
        super().__init__(message)
        self.partial_text = partial_text
        self.partial_thinking = partial_thinking
        self.thread_id = thread_id
        self.turn_id = turn_id
        self.terminal_status = terminal_status
        self.outcome_unknown = bool(outcome_unknown)
        self.usage: Dict[str, Any] = dict(usage) if isinstance(usage, dict) else {}


class TurnTimeoutError(TimeoutError):
    """TimeoutError carrying any partial output and thread identity observed before expiry."""

    def __init__(
        self,
        message: str,
        *,
        partial_text: str = "",
        partial_thinking: str = "",
        thread_id: str = "",
        turn_id: str = "",
        terminal_status: str = "interrupted",
        outcome_unknown: bool = False,
        usage: Optional[Dict[str, Any]] = None,
    ) -> None:
        super().__init__(message)
        self.partial_text = partial_text
        self.partial_thinking = partial_thinking
        self.thread_id = thread_id
        self.turn_id = turn_id
        self.terminal_status = terminal_status
        self.outcome_unknown = bool(outcome_unknown)
        self.usage: Dict[str, Any] = dict(usage) if isinstance(usage, dict) else {}


class ProgressDeadline:
    """Progress-aware soft/hard deadline tracker shared across all provider harnesses.

    Starts with `timeout` as the initial soft deadline and extends in bounded steps while
    within the idle budget:
    - `max_timeout is None`: no auto-extension (strict `timeout` cap).
    - `max_timeout == 0`: unlimited total duration (`hard_deadline = inf`).
    - `max_timeout > 0`: extends up to `max(timeout, max_timeout)`.
    - `idle_timeout is None`: defaults to `timeout`.
    - `idle_timeout == 0`: idle freeze-guard disabled (`active_idle_limit = inf`) for multi-day silent jobs.
    - `idle_timeout > 0`: enforces idle timeout (boosted 2x up to `1800 s` when `active_work=True`).
    """

    def __init__(
        self,
        timeout: int,
        idle_timeout: Optional[int] = None,
        max_timeout: Optional[int] = None,
        *,
        now: Optional[float] = None,
    ) -> None:
        self.eff_timeout = max(1, int(timeout))
        self.idle_unlimited = idle_timeout is not None and int(idle_timeout) <= 0
        if self.idle_unlimited:
            self.eff_idle = 0
        else:
            raw_idle = self.eff_timeout if idle_timeout is None else int(idle_timeout)
            self.eff_idle = max(1, min(raw_idle, self.eff_timeout))
        self.unlimited = max_timeout is not None and int(max_timeout) == 0
        if self.unlimited:
            self.eff_max_timeout = 0
        elif max_timeout is not None:
            self.eff_max_timeout = max(self.eff_timeout, int(max_timeout))
        else:
            self.eff_max_timeout = self.eff_timeout
        ts = time.monotonic() if now is None else float(now)
        self.start_ts = ts
        self.soft_deadline = ts + float(self.eff_timeout)
        self.hard_deadline = float("inf") if self.unlimited else ts + float(self.eff_max_timeout)

    def active_idle_limit(self, *, active_work: bool = False) -> float:
        if self.idle_unlimited:
            return float("inf")
        if (self.unlimited or self.eff_max_timeout > self.eff_timeout) and active_work:
            return min(1800.0, float(self.eff_idle) * 2.0)
        return float(self.eff_idle)

    def maybe_extend(
        self,
        now: float,
        last_activity: float,
        *,
        active_work: bool = False,
    ) -> Optional[Tuple[int, int]]:
        if now <= self.soft_deadline or (not self.unlimited and self.soft_deadline >= self.hard_deadline):
            return None
        idle_lim = self.active_idle_limit(active_work=active_work)
        if (now - last_activity) <= idle_lim:
            step_ext = min(1800.0, max(float(self.eff_timeout) * 0.5, 1.0))
            self.soft_deadline = (now + step_ext) if self.unlimited else min(self.hard_deadline, now + step_ext)
            elapsed_m = max(1, int(round((now - self.start_ts) / 60.0)))
            max_m = 0 if self.unlimited else max(1, int(round(self.eff_max_timeout / 60.0)))
            return elapsed_m, max_m
        return None

    @staticmethod
    def format_extension(label: str, ext_info: Tuple[int, int]) -> str:
        elapsed_m, max_m = ext_info
        cap = "unlimited" if max_m <= 0 else f"max {max_m}m"
        return f"{label}: active · timeout extended ({elapsed_m}m / {cap})"

    def check(
        self,
        now: float,
        last_activity: float,
        *,
        active_work: bool = False,
    ) -> Tuple[str, int, Optional[Tuple[int, int]]]:
        """Return `(kind, limit_s, ext_info)` where `kind` is `""`, `"total"`, or `"idle"`."""
        idle_lim = self.active_idle_limit(active_work=active_work)
        ext = self.maybe_extend(now, last_activity, active_work=active_work)
        if (now - last_activity) > idle_lim and (self.unlimited or now <= self.hard_deadline):
            return "idle", int(round(idle_lim)), ext
        if now > self.soft_deadline:
            return "total", int(round(max(self.eff_timeout, now - self.start_ts))), ext
        if (now - last_activity) > idle_lim:
            return "idle", int(round(idle_lim)), ext
        return "", 0, ext

    def remaining(self, now: float, last_activity: float, *, active_work: bool = False) -> float:
        idle_lim = self.active_idle_limit(active_work=active_work)
        return max(0.0, min(self.soft_deadline - now, idle_lim - (now - last_activity)))


class TurnExecutionError(RuntimeError):
    """Provider failure/interruption carrying partial output separately from terminal status."""

    def __init__(
        self,
        message: str,
        *,
        partial_text: str = "",
        partial_thinking: str = "",
        thread_id: str = "",
        turn_id: str = "",
        terminal_status: str = "error",
        exit_code: Optional[int] = None,
        outcome_unknown: bool = False,
        usage: Optional[Dict[str, Any]] = None,
    ) -> None:
        super().__init__(message)
        self.partial_text = partial_text
        self.partial_thinking = partial_thinking
        self.thread_id = thread_id
        self.turn_id = turn_id
        self.terminal_status = terminal_status
        self.exit_code = exit_code
        self.outcome_unknown = bool(outcome_unknown)
        self.usage: Dict[str, Any] = dict(usage) if isinstance(usage, dict) else {}


_SESSION_NOT_FOUND_RE = re.compile(
    r"(?:conversation|session|thread)(?:\s+id)?(?:\s+['\"`]?(?P<id>[A-Za-z0-9._:-]+)['\"`]?)?\s+"
    r"(?:(?:is|was)\s+)?(?:not found|does not exist|unknown|expired|invalid|missing)|"
    r"no such (?:conversation|session|thread)(?:\s+['\"`]?(?P<id2>[A-Za-z0-9._:-]+)['\"`]?)?|"
    r"unknown (?:conversation|session|thread)(?:\s+['\"`]?(?P<id3>[A-Za-z0-9._:-]+)['\"`]?)?|"
    r"cannot resume.*(?:not found|missing|invalid|unknown)",
    re.IGNORECASE,
)

_AUTH_ERROR_RE = re.compile(
    r"\b(?:auth(?:entication|orization)?|unauthorized|forbidden|login|oauth|credential|api[\s_-]?key|access[\s_-]?token|401)\b",
    re.IGNORECASE,
)


def is_session_not_found_error(message: str, *, expected_session_id: Optional[str] = None) -> bool:
    """Return True only when an error clearly reports the requested session ID is unresumable."""
    text = message or ""
    m = _SESSION_NOT_FOUND_RE.search(text)
    if not m:
        return False
    mentioned_id = m.group("id") or m.group("id2") or m.group("id3")
    if _AUTH_ERROR_RE.search(text) and not mentioned_id:
        return False
    if expected_session_id:
        exp = str(expected_session_id).strip()
        if mentioned_id:
            clean_mentioned = mentioned_id.strip().strip("'\"`")
            if clean_mentioned.lower() not in ("id", "is", "was") and clean_mentioned != exp:
                return False
    return True


# Single C-level fast-reject prefilter matching any possible prefix/keyword of `_SECRET_PATTERNS`.
# ~99% of short strings in snapshots (IDs, statuses, model names, handles, timestamps) exit in 1 C scan
# instead of running all 8 compiled regex `.sub()` passes.
_MAYBE_SECRET_RE = re.compile(
    r"(?i)bearer\s|sk-|gh[pousr]_|AIza|AKIA|ASIA|xox[baprs]-|eyJ|://|#cap=|concile_session|"
    r"key\b|token\b|secret\b|password\b|session[_-]?proof\b|capability\b|PRIVATE KEY|\d{8,10}:"
)


# Per-pattern cheap literal/char pre-guards paired with `_SECRET_PATTERNS` so long markdown
# messages containing common words (`https://`, `token`, `key`) only execute the specific
# regex(es) that could possibly match while maintaining 100% identical egress redaction.
_RE_AUTH_BEARER, _REPL_AUTH_BEARER = _SECRET_PATTERNS[0]
_RE_BEARER, _REPL_BEARER = _SECRET_PATTERNS[1]
_RE_TOKEN_PREFIXES, _REPL_TOKEN_PREFIXES = _SECRET_PATTERNS[2]
_RE_URL_AUTH, _REPL_URL_AUTH = _SECRET_PATTERNS[3]
_RE_CAP_FRAG, _REPL_CAP_FRAG = _SECRET_PATTERNS[4]
_RE_SESSION_COOKIE, _REPL_SESSION_COOKIE = _SECRET_PATTERNS[5]
_RE_SECRET_ASSIGN, _REPL_SECRET_ASSIGN = _SECRET_PATTERNS[6]
_RE_PEM_KEY, _REPL_PEM_KEY = _SECRET_PATTERNS[7]

_PREFIX_HINT_RE = re.compile(r"sk-|gh[pousr]_|AIza|AKIA|ASIA|xox[baprs]-|eyJ|\d{8,10}:")
_ASSIGN_HINT_RE = re.compile(r"(?i)(?:key|token|secret|password|session[_-]?proof|capability)\b\s*[:=]")


def _redact_uncached(text: str) -> str:
    if len(text) < 10 or _MAYBE_SECRET_RE.search(text) is None:
        return text
    cleaned = text
    low = cleaned.lower()
    if "bearer" in low:
        if "authorization" in low:
            cleaned = _RE_AUTH_BEARER.sub(_REPL_AUTH_BEARER, cleaned)
        cleaned = _RE_BEARER.sub(_REPL_BEARER, cleaned)
    if _PREFIX_HINT_RE.search(cleaned) is not None:
        cleaned = _RE_TOKEN_PREFIXES.sub(_REPL_TOKEN_PREFIXES, cleaned)
    if "://" in cleaned and "@" in cleaned:
        cleaned = _RE_URL_AUTH.sub(_REPL_URL_AUTH, cleaned)
    if "#cap=" in low:
        cleaned = _RE_CAP_FRAG.sub(_REPL_CAP_FRAG, cleaned)
    if "concile_session" in low:
        cleaned = _RE_SESSION_COOKIE.sub(_REPL_SESSION_COOKIE, cleaned)
    if (":" in cleaned or "=" in cleaned) and _ASSIGN_HINT_RE.search(cleaned) is not None:
        cleaned = _RE_SECRET_ASSIGN.sub(_REPL_SECRET_ASSIGN, cleaned)
    if "PRIVATE KEY" in cleaned:
        cleaned = _RE_PEM_KEY.sub(_REPL_PEM_KEY, cleaned)
    return cleaned


# Bounded LRU memo for long strings. State polls re-serialize the same (already redacted) chat
# messages and streaming partials many times per second; hashing a string is ~50-100x cheaper
# than running all secret regexes over it again. Output is a pure function of the input.
_REDACT_MEMO_MIN_CHARS = 256
_REDACT_MEMO_MAX_ITEMS = 4096
_REDACT_MEMO_MAX_CHARS = 12_000_000
_redact_memo: "OrderedDict[str, str]" = OrderedDict()
_redact_memo_chars = 0
_redact_memo_lock = threading.Lock()


def _memo_cost(src: str, out: str) -> int:
    return len(src) if out is src or out == src else len(src) + len(out)


def redact_text(text: str) -> str:
    """Scrub common credential patterns before returning text across app boundaries."""
    global _redact_memo_chars
    if not isinstance(text, str):
        text = str(text)
    if len(text) < _REDACT_MEMO_MIN_CHARS:
        return _redact_uncached(text)
    with _redact_memo_lock:
        hit = _redact_memo.get(text)
        if hit is not None:
            _redact_memo.move_to_end(text)
            return hit
    out = _redact_uncached(text)
    # Never retain unredacted secret inputs as keys in process-global memory.
    if out != text:
        return out
    cost = _memo_cost(text, out)
    if cost > _REDACT_MEMO_MAX_CHARS // 4:
        return out
    with _redact_memo_lock:
        if text not in _redact_memo:
            # Store the canonical (identical) object when nothing was redacted to halve memory.
            _redact_memo[text] = text if out == text else out
            _redact_memo_chars += cost
            while _redact_memo and (
                len(_redact_memo) > _REDACT_MEMO_MAX_ITEMS or _redact_memo_chars > _REDACT_MEMO_MAX_CHARS
            ):
                old_src, old_out = _redact_memo.popitem(last=False)
                _redact_memo_chars -= _memo_cost(old_src, old_out)
    return out


def clear_redaction_cache() -> None:
    global _redact_memo_chars
    with _redact_memo_lock:
        _redact_memo.clear()
        _redact_memo_chars = 0


def truncate_text(text: str, limit: int = MAX_RESULT_CHARS) -> str:
    if len(text) <= limit:
        return text
    safe_limit = max(60, int(limit))
    return text[: safe_limit - 40] + f"\n... [truncated {len(text) - safe_limit + 40} chars]"


def validate_cli_token(value: Optional[str], field: str) -> Optional[str]:
    if value is None:
        return None
    cleaned = str(value).strip()
    if not cleaned:
        return None
    if not _SAFE_CLI_TOKEN_RE.fullmatch(cleaned) or ".." in cleaned:
        raise ValueError(f"Invalid `{field}` value: {cleaned!r}")
    return cleaned


def validate_id(value: Optional[str], field: str) -> Optional[str]:
    if value is None:
        return None
    cleaned = str(value).strip()
    if not cleaned:
        return None
    if not _ID_TOKEN_RE.fullmatch(cleaned) or ".." in cleaned:
        raise ValueError(f"Invalid `{field}` identifier: {cleaned!r}")
    return cleaned


def validate_request_id(value: Optional[str], field: str = "client_request_id") -> Optional[str]:
    if value is None:
        return None
    cleaned = str(value).strip()
    if not cleaned:
        return None
    if not _REQUEST_ID_RE.fullmatch(cleaned) or ".." in cleaned:
        raise ValueError(f"Invalid `{field}` identifier: {cleaned!r}")
    return cleaned


def validate_lease_key(value: Optional[str], field: str = "lease_key") -> str:
    cleaned = str(value or "").strip()
    if not cleaned or not _LEASE_KEY_RE.fullmatch(cleaned) or ".." in cleaned:
        raise ValueError(f"Invalid `{field}` value: {cleaned!r}")
    return cleaned


def normalize_seat_handle(raw: Any) -> str:
    cleaned = str(raw or "").strip().lstrip("@").lower()
    if cleaned == "default":
        cleaned = "hermes"
    if not cleaned or not _SEAT_HANDLE_RE.fullmatch(cleaned) or ".." in cleaned:
        raise ValueError(f"Invalid seat handle: {raw!r}")
    return cleaned


def normalize_workspace_path(raw: Optional[str]) -> str:
    if raw is None:
        return ""
    cleaned = str(raw).strip()
    if not cleaned:
        return ""
    if cleaned.startswith("file://"):
        cleaned = cleaned[7:]
    p = Path(cleaned).expanduser()
    try:
        resolved = p.resolve()
    except OSError:
        return ""
    if resolved.is_dir():
        return str(resolved)
    return ""


def redact_nested(obj: Any) -> Any:
    """Recursively redact strings inside dicts/lists/tuples for safe storage and egress."""
    if isinstance(obj, str):
        return redact_text(obj)
    if isinstance(obj, dict):
        return {str(k): redact_nested(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [redact_nested(v) for v in obj]
    return obj


_FILE_REF_RE = re.compile(
    r"(?:file://)?(/[A-Za-z0-9._/@-]+\.[A-Za-z0-9]{1,10}|"
    r"\b[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+\.[A-Za-z0-9]{1,10}\b)"
)
_FILE_REF_MAX_CANDIDATES = 300


def extract_file_refs(text: str, workspace_path: str = "", limit: int = 12) -> List[str]:
    """Extract plausible local file paths mentioned in text for clickable UI links."""
    if not text:
        return []
    found: List[str] = []
    seen = set()
    checked = set()
    try:
        ws = Path(workspace_path).resolve() if workspace_path else None
    except OSError:
        ws = None
    # Bound filesystem syscalls: huge provider replies can contain thousands of path-like tokens.
    for m in _FILE_REF_RE.finditer(text):
        raw = m.group(1)
        if raw.startswith("http") or "//" in raw or raw in checked:
            continue
        checked.add(raw)
        if len(checked) > _FILE_REF_MAX_CANDIDATES:
            break
        p = Path(raw)
        if not p.is_absolute():
            if ws is None:
                continue
            p = (ws / raw)
        try:
            rp = p.resolve()
        except OSError:
            continue
        if rp.is_file():
            s = str(rp)
            if s not in seen:
                seen.add(s)
                found.append(s)
                if len(found) >= limit:
                    break
    return found
