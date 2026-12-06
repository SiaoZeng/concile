"""Standalone secret redaction, error types, token validation, and path containment guards.

Pure Python 3.9+ standard library — zero external runtime dependencies.
"""

from __future__ import annotations

import logging
import re
import threading
import time
from collections import OrderedDict
from pathlib import Path
from typing import Any, Callable, Dict, List, NamedTuple, Optional, Tuple, Union

# A plain stdlib child of the `concile` logger: `concile.log` imports this module (redacting
# formatter), so importing `concile.log.get_logger` here would create an import cycle. Handlers
# live on the `concile` root, which `get_logger` configures on first use anywhere.
logger = logging.getLogger("concile.redaction")

MAX_RESULT_CHARS = 32_000
_SAFE_CLI_TOKEN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/@-]{0,127}$")
_ID_TOKEN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,95}$")
_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:@/-]{0,127}$")
_LEASE_KEY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:@/-]{0,191}$")
_SEAT_HANDLE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")

_REDACTED = "<REDACTED>"


class SecretRule(NamedTuple):
    """One egress redaction rule of the table-driven `SECRET_RULES` list.

    ``name``         stable identifier (tests and docs refer to it).
    ``pattern``      compiled regex. It must stay linear on long word-character runs: no unbounded
                     identifier prefix before the anchor literal, bounded repeats where a failed attempt
                     could otherwise rescan the rest of the text.
    ``replacement``  `re.sub` replacement: template string or callable.
    ``triggers``     regex fragments unioned into the global fast-reject prefilter `_MAYBE_SECRET_RE`.
                     They are lowercased and matched case-sensitively against the lowercased text (so no
                     uppercase escapes such as `\\S`, `\\D`, `\\W`, `\\B`). Every text the pattern can match
                     MUST contain one of them.
    ``guard``        cheap `(text, lowered_text) -> bool` check run before the pattern, so long
                     messages containing common words only execute the regexes that could match.
    ``locator``      optional case-sensitive regex over the lowercased text. Every pattern match must
                     start at most ``lookback`` characters before a locator match and no later than its
                     end. When set, the (expensive) pattern is only tried anchored around locator hits
                     instead of scanning the whole text; results are identical to `pattern.sub`.
    """

    name: str
    pattern: re.Pattern[str]
    replacement: Union[str, Callable[[re.Match[str]], str]]
    triggers: Tuple[str, ...]
    guard: Callable[[str, str], bool]
    locator: Optional[re.Pattern[str]] = None
    lookback: int = 0


# Vendor token shapes with a distinctive literal prefix: (name, prefix regex, body regex).
# The prefixes double as prefilter triggers.
# Shapes are modelled on public token formats (gitleaks rules served as a reference only).
VENDOR_TOKEN_SHAPES: Tuple[Tuple[str, str, str], ...] = (
    ("openai_anthropic", r"sk-", r"[A-Za-z0-9_-]{16,}"),
    ("stripe_secret", r"[sr]k_(?:live|test)_", r"[A-Za-z0-9]{16,}"),
    ("stripe_webhook", r"whsec_", r"[A-Za-z0-9]{24,}"),
    ("github_classic", r"gh[pousr]_", r"[A-Za-z0-9]{20,}"),
    ("github_fine_grained", r"github_pat_", r"[A-Za-z0-9_]{22,}"),
    ("gitlab", r"gl(?:pat|dt|rt|ptt|cbt|soat|oas)-", r"[A-Za-z0-9_-]{20,}"),
    ("huggingface", r"hf_", r"[A-Za-z0-9]{30,}"),
    ("npm", r"npm_", r"[A-Za-z0-9]{36,}"),
    ("pypi", r"pypi-", r"[A-Za-z0-9_-]{50,}"),
    ("google_oauth_access", r"ya29\.", r"[A-Za-z0-9_-]{20,}"),
    ("google_oauth_client_secret", r"GOCSPX-", r"[A-Za-z0-9_-]{20,}"),
    ("google_api_key", r"AIza", r"[0-9A-Za-z_-]{20,}"),
    ("aws_access_key_id", r"(?:AKIA|ASIA)", r"[0-9A-Z]{16}"),
    ("slack_token", r"xox[abeoprs]-", r"[A-Za-z0-9-]{10,}"),
    ("slack_app_token", r"xapp-", r"[0-9]-[A-Za-z0-9-]{10,}"),
    ("sendgrid", r"SG\.", r"[A-Za-z0-9_-]{16,}\.[A-Za-z0-9_-]{16,}"),
    ("digitalocean", r"do[opr]_v1_", r"[a-f0-9]{64}"),
    ("shopify", r"shp(?:at|ca|pa|ss)_", r"[a-fA-F0-9]{32}"),
    ("telegram_bot", r"\d{8,10}:", r"[A-Za-z0-9_-]{35}"),
    ("jwt", r"eyJ", r"[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"),
)

# Credential key names for `key = value` / `"key": "value"` / `--key value` forms. The keyword may be
# preceded by anything (`GITHUB_TOKEN`, `x-api-key`, `SharedAccessKey`) but must END the key name, except
# `secret`, which also matches with a separator-led suffix (`AWS_SECRET_ACCESS_KEY`, `secret.value`).
# Deliberately absent: `pwd` (`PWD=` is the working directory), bare `key`, `credentials`, `auth`.
_KEYWORD_KEYS: Tuple[str, ...] = (
    r"(?:api|access|secret|account|private|signing|encryption|master|client|app|auth)[_-]?key",
    r"token",
    r"passw(?:or)?d",
    r"passphrase",
    r"[_-]pass",
    r"session[_-]?proof",
    r"capability",
    r"secret(?:[_.-][a-z0-9_.-]{0,40})?",
)
_KEYWORD_TRIGGERS: Tuple[str, ...] = (
    r"key\b", r"token\b", r"secret", r"passw", r"passphrase", r"[_-]pass\b", r"session[_-]?proof\b", r"capability\b",
)


def _secret_value(min_unquoted: int) -> str:
    """Value forms: double/single-quoted (escape-aware, >= 6 chars) or an unquoted run."""
    return (
        r"(?:\"(?P<dq>(?:[^\"\\\r\n]|\\.){6,})\""
        r"|'(?P<sq>(?:[^'\\\r\n]|\\.){6,})'"
        r"|(?P<uv>[^\s'\",;}{&]{%d,}))" % min_unquoted
    )


# Values that only reference an environment variable (`$TOKEN`, `${DB_PASSWORD}`, `%API_KEY%`) carry no
# secret. Upper-case names only, so a mixed-case literal password such as `$Abc_def1` is still redacted.
_VAR_REFERENCE_RE = re.compile(r"\$\{?[A-Z_][A-Z0-9_]*\}?|%[A-Z_][A-Z0-9_]*%")


def _repl_assignment(m: "re.Match[str]") -> str:
    quote = ""
    value = m.group("uv")
    if m.group("dq") is not None:
        quote, value = '"', m.group("dq")
    elif m.group("sq") is not None:
        quote, value = "'", m.group("sq")
    if _VAR_REFERENCE_RE.fullmatch(value):
        return m.group(0)
    return f"{m.group('head')}{quote}{_REDACTED}{quote}"


def _repl_url_userinfo(m: "re.Match[str]") -> str:
    # `scheme://user:password@` keeps the user (diagnostic value, usually not secret) and redacts the
    # password; `scheme://<long token>@` (token-as-username, e.g. git over HTTPS) redacts the whole user.
    if m.group("pw") is not None:
        return f"{m.group('scheme')}{m.group('user')}:{_REDACTED}@"
    return f"{m.group('scheme')}{_REDACTED}@"


# Case-sensitive scan of the lowercased text. All branch heads are plain literals, so `sre` derives a
# first-character set and rejects positions in C; IGNORECASE heads disable that and cost ~5x more on
# long messages (measured: 45 us vs 240 us per 7.5 KB markdown message).
_KEYWORD_HINT_RE = re.compile(
    r"(?:key|token|secret[a-z0-9_.-]{0,41}|passw(?:or)?d|passphrase|_pass|-pass|session[_-]?proof|capability)"
    r"[\"']?\s*(?::=|=>|[:=])"
)


def _has_any(*needles: str) -> Callable[[str, str], bool]:
    return lambda _text, low: any(n in low for n in needles)


SECRET_RULES: Tuple[SecretRule, ...] = (
    SecretRule(
        # PEM/OpenSSH/PGP private key blocks, incl. JSON-escaped (`\n`) bodies. A block whose END line is
        # missing (truncated output) is redacted through the trailing run of key-material characters.
        "private_key_block",
        re.compile(
            r"-----BEGIN (?:[A-Z0-9 ]+ )?PRIVATE KEY(?: BLOCK)?-----"
            r"(?:[\s\S]*?-----END (?:[A-Z0-9 ]+ )?PRIVATE KEY(?: BLOCK)?-----|(?:[A-Za-z0-9+/=:,\s-]|\\[rn])*)"
        ),
        "<REDACTED_KEY>",
        (r"PRIVATE KEY",),
        lambda text, _low: "PRIVATE KEY" in text,
    ),
    SecretRule(
        # `Authorization: Bearer|Basic|Token|Bot <credential>`, also `Proxy-Authorization` and JSON/dict forms.
        "authorization_header",
        re.compile(
            r"(?i)(authorization[\"']?\s*[:=]\s*[\"']?(?:bearer|basic|token|bot)\s+)[A-Za-z0-9._~+/=-]{8,}"
        ),
        r"\1" + _REDACTED,
        (r"authorization",),
        _has_any("authorization"),
    ),
    SecretRule(
        "bearer_token",
        re.compile(r"(?i)\b(bearer\s+)[A-Za-z0-9._~+/=-]{16,}"),
        r"\1" + _REDACTED,
        (r"bearer\s",),
        _has_any("bearer"),
    ),
    SecretRule(
        "vendor_token",
        re.compile(r"\b(?:" + "|".join(prefix + body for _, prefix, body in VENDOR_TOKEN_SHAPES) + r")\b"),
        _REDACTED,
        tuple(prefix for _, prefix, _ in VENDOR_TOKEN_SHAPES),
        # No separate hint: the `\b`-anchored pattern itself is as cheap as any prefix pre-scan measured
        # (~130 us per 7.5 KB message), so a guard would only add a second pass on hits.
        lambda _text, _low: True,
    ),
    SecretRule(
        # Userinfo in URLs of ANY scheme (postgres, mongodb+srv, redis, amqp, ftp, git+https, ...).
        # Repeats are bounded so failed attempts never rescan long runs; the greedy password part
        # backtracks to the LAST `@` of the authority, so passwords containing `@` are fully covered.
        "url_userinfo",
        re.compile(
            r"(?i)\b(?P<scheme>[a-z][a-z0-9+.-]{0,31}://)"
            r"(?:(?P<user>[^:@/\s]{0,256}):(?P<pw>[^/\s]{1,512})|[A-Za-z0-9._~%+-]{16,256})@"
        ),
        _repl_url_userinfo,
        (r"://",),
        lambda text, _low: "://" in text and "@" in text,
        locator=re.compile("://"),
        lookback=32,  # longest scheme `[a-z][a-z0-9+.-]{0,31}`
    ),
    SecretRule(
        "capability_fragment",
        re.compile(r"(?i)(#cap=)[A-Za-z0-9._~+/=-]{8,}"),
        r"\1" + _REDACTED,
        (r"#cap=",),
        _has_any("#cap="),
    ),
    SecretRule(
        "concile_session_cookie",
        re.compile(r"(?i)(\bconcile_session(?:_\d+)?=)[A-Za-z0-9._~+/=-]{8,}"),
        r"\1" + _REDACTED,
        (r"concile_session",),
        _has_any("concile_session"),
    ),
    SecretRule(
        # `Cookie:` / `Set-Cookie:` header values (whole value up to line end or closing quote). Requires a
        # `name=value` pair so prose such as "cookie: chocolate chip" is left alone.
        "cookie_header",
        re.compile(r"(?i)\b((?:set-)?cookie[\"']?\s*:\s*[\"']?)[^\s=;,\"']+=[^\r\n\"']+"),
        r"\1" + _REDACTED,
        (r"cookie",),
        lambda text, low: "cookie" in low and ":" in text,
    ),
    SecretRule(
        # Signed-URL query signatures: Azure SAS `sig=`, S3 `X-Amz-Signature=`, GCS `X-Goog-Signature=`.
        "url_signature",
        re.compile(r"(?i)([?&](?:x-(?:amz|goog)-)?sig(?:nature)?=)[^&#\s\"'<>]{8,}"),
        r"\1" + _REDACTED,
        (r"sig(?:nature)?=",),
        lambda text, low: "sig" in low and "=" in text,
    ),
    SecretRule(
        # Command-line flags with a separate value: `--password hunter2`, `--api-key "..."`.
        "cli_flag_secret",
        re.compile(
            r"(?i)(?P<head>--(?:[a-z0-9]+-)*(?:password|passwd|passphrase|token|secret|api-key|access-key|secret-key)"
            r"\s+)(?!-)" + _secret_value(6)
        ),
        _repl_assignment,
        _KEYWORD_TRIGGERS,
        lambda text, _low: "--" in text,
    ),
    SecretRule(
        # `key=value`, `key: value`, `"key": "value"`, `'key' => 'value'`, `key := "value"` with quoted or
        # unquoted keys. NOTE: no leading `[A-Za-z0-9_]*` identifier prefix. That prefix made the pattern
        # O(n²) on long word-character runs (base64 blobs, hashes, minified code: 7 s for 23 KB) while
        # matching the same spans at the keyword; the untouched prefix (e.g. `GITHUB_`) stays in the output.
        "keyword_assignment",
        re.compile(
            r"(?i)(?P<head>(?:" + "|".join(_KEYWORD_KEYS) + r")[\"']?\s*(?::=|=>|[:=])\s*)" + _secret_value(8)
        ),
        _repl_assignment,
        _KEYWORD_TRIGGERS,
        lambda text, _low: "=" in text or ":" in text,
        locator=_KEYWORD_HINT_RE,
        lookback=len("encryption_"),  # longest `(?:api|...|encryption|...)[_-]?` head before the `key` hint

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


# Single C-level fast-reject prefilter: the union of every rule's triggers (deduplicated, table order).
# ~99% of short strings in snapshots (IDs, statuses, model names, handles, timestamps) exit in 1 C scan
# instead of evaluating the per-rule guards and `.sub()` passes.
# It runs case-sensitively on the lowercased text for the same reason as `_KEYWORD_HINT_RE`.
_MAYBE_SECRET_RE = re.compile(
    "|".join(OrderedDict.fromkeys(t.lower() for rule in SECRET_RULES for t in rule.triggers))
)


def _sub_located(rule: SecretRule, locator: "re.Pattern[str]", text: str, low: str) -> str:
    """`rule.pattern.sub(rule.replacement, text)`, but only trying anchored matches near locator hits."""
    if len(low) != len(text):
        # A few code points (e.g. U+0130) lowercase to two characters: indices no longer align.
        return rule.pattern.sub(rule.replacement, text)
    pattern, repl = rule.pattern, rule.replacement
    pieces: List[str] = []
    last = 0
    for hit in locator.finditer(low):
        if hit.end() <= last:
            continue
        for pos in range(max(last, hit.start() - rule.lookback), hit.end()):
            m = pattern.match(text, pos)
            if m is not None:
                break
        else:
            continue
        pieces.append(text[last:m.start()])
        pieces.append(repl(m) if callable(repl) else m.expand(repl))
        last = m.end()
    if not pieces:
        return text
    pieces.append(text[last:])
    return "".join(pieces)


def _redact_uncached(text: str) -> str:
    if len(text) < 10:
        return text
    low = text.lower()
    if _MAYBE_SECRET_RE.search(low) is None:
        return text
    cleaned = low_src = text
    for rule in SECRET_RULES:
        # Guards may see a stale `low` (they are only necessary conditions and substitutions only remove
        # text); locators need exact index alignment, so `low` is refreshed after any substitution.
        if not rule.guard(cleaned, low):
            continue
        if rule.locator is None:
            cleaned = rule.pattern.sub(rule.replacement, cleaned)
            continue
        if cleaned is not low_src:
            low, low_src = cleaned.lower(), cleaned
        cleaned = _sub_located(rule, rule.locator, cleaned, low)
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
        logger.debug("could not resolve a workspace path", exc_info=True)
        return ""
    if resolved.is_dir():
        return str(resolved)
    return ""


# Structured key names whose value is a credential whatever its shape (`{"password": "x"}`). Single
# source of truth: the `keyword_assignment` key set `_KEYWORD_KEYS` plus the header names of the
# `authorization_header` / `cookie_header` rules. As there, the keyword must END the lowercased key
# (`GITHUB_TOKEN`, `x-api-key`, `clientSecret`, `Set-Cookie`, `Proxy-Authorization`); only `secret` also
# takes a separator-led suffix. Counters and flags such as `max_tokens`, `token_count` or
# `password_required` therefore do not match.
_HEADER_KEYS: Tuple[str, ...] = (r"authorization", r"cookie")
_SECRET_KEY_RE = re.compile(r"(?:" + "|".join(_KEYWORD_KEYS + _HEADER_KEYS) + r")\Z")
_SECRET_KEY_MEMO: Dict[str, bool] = {}
_SECRET_KEY_MEMO_MAX = 8192
_SECRET_KEY_MEMO_MAX_KEY_CHARS = 128


def is_secret_key(key: str) -> bool:
    """True when a mapping key names a credential (case-insensitive, suffix forms included)."""
    hit = _SECRET_KEY_MEMO.get(key)
    if hit is not None:
        return hit
    hit = _SECRET_KEY_RE.search(key.lower()) is not None
    # Snapshots repeat a small set of keys; the bound keeps arbitrary (e.g. path-like) keys from piling up.
    if len(key) <= _SECRET_KEY_MEMO_MAX_KEY_CHARS and len(_SECRET_KEY_MEMO) < _SECRET_KEY_MEMO_MAX:
        _SECRET_KEY_MEMO[key] = hit
    return hit


def redact_nested(obj: Any) -> Any:
    """Recursively redact strings inside dicts/lists/tuples for safe storage and egress.

    Every value below a secret-named key (`is_secret_key`), at any depth, is replaced by `<REDACTED>`
    whatever its length or shape, strings and numbers alike. Kept as is: booleans and `None` (presence
    flags such as `{"api_key": true}` carry no secret material and stay typed), empty strings, and values
    that only reference an environment variable (`"$OPENAI_API_KEY"`), mirroring the text rules.
    """
    return _redact_nested(obj, False)


def _redact_nested(obj: Any, secret: bool) -> Any:
    if isinstance(obj, str):
        if secret and obj and not _VAR_REFERENCE_RE.fullmatch(obj):
            return _REDACTED
        return redact_text(obj)
    if isinstance(obj, dict):
        out: Dict[str, Any] = {}
        for k, v in obj.items():
            key = k if type(k) is str else str(k)
            out[key] = _redact_nested(v, secret or is_secret_key(key))
        return out
    if isinstance(obj, (list, tuple)):
        return [_redact_nested(v, secret) for v in obj]
    if secret and isinstance(obj, (int, float)) and not isinstance(obj, bool):
        return _REDACTED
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
            logger.debug("could not resolve a file reference candidate; skipping it", exc_info=True)
            continue
        if rp.is_file():
            s = str(rp)
            if s not in seen:
                seen.add(s)
                found.append(s)
                if len(found) >= limit:
                    break
    return found
