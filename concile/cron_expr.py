"""Cron expression parsing, once-timestamp normalization, user time zone detection and schedule errors.

Cron fields are wall-clock fields of the schedule's IANA time zone (plan §1: always the user's zone,
Anhang B.2). Every computed instant is an epoch-UTC float. Wall times that do not exist (DST gap)
fire at the next valid instant, i.e. the end of the gap; wall times that occur twice (DST overlap)
fire only at their first occurrence.
"""

from __future__ import annotations

import calendar
import json
import math
import os
import re
import time
from datetime import datetime, timedelta, timezone, tzinfo
from typing import Any, FrozenSet, Mapping, NamedTuple, Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from concile.log import RateLimiter, get_logger

logger = get_logger(__name__)
_TZ_WARN_LIMITER = RateLimiter(3600.0)

VALID_SCHEDULE_KINDS = frozenset({"once", "cron"})
VALID_MISSED_POLICIES = frozenset({"coalesce_one", "skip_missed"})
VALID_SCHEDULE_STATUSES = frozenset({
    "active",
    "paused",
    "completed",
    "cancelled",
    "expired",
    "budget_limited",
    "policy_blocked",
    "claimed",
    "dispatching",
    "needs_reconcile",
})
NON_TERMINAL_SCHEDULE_STATUSES = frozenset({
    "active",
    "paused",
    "budget_limited",
    "policy_blocked",
    "claimed",
    "dispatching",
    "needs_reconcile",
})

MAX_SCHEDULE_PROMPT_CHARS = 32_000
_MAX_CRON_SEARCH_YEARS = 8
_RELATIVE_DELAY_RE = re.compile(
    r"^(?:in\s+)?\+?(?P<num>\d+(?:\.\d+)?)\s*(?P<unit>s|sec|secs|second|seconds|m|min|mins|minute|minutes|h|hr|hrs|hour|hours|d|day|days)$",
    re.IGNORECASE,
)
_EPOCH_RE = re.compile(r"^\d+(?:\.\d+)?$")
_EXEC_OWNER_RE = re.compile(r"^[a-z0-9][a-z0-9._:-]{0,63}$")
# IANA keys such as `UTC`, `Asia/Taipei`, `America/Argentina/Buenos_Aires`, `Etc/GMT+8`.
_TZ_NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_+-]{0,63}(?:/[A-Za-z0-9_+-]{1,64}){0,3}$")
_TZDATA_VARIANT_PREFIXES = ("posix/", "right/")
UTC_TZ = "UTC"
LOCALTIME_PATH = "/etc/localtime"

_UNIT_SECONDS = {
    "s": 1.0,
    "sec": 1.0,
    "secs": 1.0,
    "second": 1.0,
    "seconds": 1.0,
    "m": 60.0,
    "min": 60.0,
    "mins": 60.0,
    "minute": 60.0,
    "minutes": 60.0,
    "h": 3600.0,
    "hr": 3600.0,
    "hrs": 3600.0,
    "hour": 3600.0,
    "hours": 3600.0,
    "d": 86400.0,
    "day": 86400.0,
    "days": 86400.0,
}


class ScheduleError(RuntimeError):
    """Base error for Concile persistent schedule operations."""


class ScheduleConflictError(ScheduleError):
    """Raised when a Concile schedule conflicts with a provider-owned schedule or duplicate owner."""


class ScheduleExpressionError(ValueError):
    """Raised when a `once` timestamp/delay or 5-field `cron` expression is invalid."""


class DetectedTimeZone(NamedTuple):
    """The user's IANA time zone and where it came from (`localtime`, `TZ` or `fallback`)."""

    name: str
    source: str

    @property
    def is_fallback(self) -> bool:
        return self.source == "fallback"


def normalize_tz_name(raw: Any) -> str:
    """Validate an IANA time zone key against the installed tz database; return it unchanged."""
    name = str(raw or "").strip()
    if not _TZ_NAME_RE.fullmatch(name) or ".." in name:
        raise ScheduleExpressionError(f"Invalid time zone: {raw!r}")
    try:
        ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError, OSError) as exc:
        raise ScheduleExpressionError(f"Unknown time zone: {raw!r}") from exc
    return name


def _zone_from_tzdata_path(path: str) -> Optional[str]:
    """`/var/db/timezone/zoneinfo/Asia/Taipei` or `../usr/share/zoneinfo/posix/Europe/Berlin` -> IANA key."""
    marker = "zoneinfo/"
    idx = path.rfind(marker)
    if idx < 0:
        return None
    key = path[idx + len(marker):]
    for prefix in _TZDATA_VARIANT_PREFIXES:
        if key.startswith(prefix):
            key = key[len(prefix):]
    try:
        return normalize_tz_name(key)
    except ScheduleExpressionError:
        logger.debug("tz database path %r does not name a known zone", path, exc_info=True)
        return None


def detect_user_tz(
    *,
    localtime_path: str = LOCALTIME_PATH,
    environ: Optional[Mapping[str, str]] = None,
) -> DetectedTimeZone:
    """Detect the user's IANA time zone (plan Anhang B.2).

    1. The `/etc/localtime` symlink target, read with `os.readlink` (the part after `zoneinfo/`).
    2. The `TZ` environment variable (`Europe/Berlin`, `:Europe/Berlin` or a tz database path).
    3. `UTC`, with a warning in the log; `--status` reports the fallback as well.

    Every candidate is validated with `zoneinfo.ZoneInfo`. Not cached: a moved laptop picks up the new
    zone for schedules created afterwards, while existing schedules keep their stored zone.
    """
    try:
        target = os.readlink(localtime_path)
    except FileNotFoundError:
        target = ""
    except OSError:
        # Not a symlink (e.g. a copied zone file on some Linux images): fall through to `TZ`.
        logger.debug("%s is not a readable symlink", localtime_path, exc_info=True)
        target = ""
    name = _zone_from_tzdata_path(target) if target else None
    if name:
        return DetectedTimeZone(name, "localtime")
    env = os.environ if environ is None else environ
    raw = str(env.get("TZ") or "").strip()
    if raw.startswith(":"):
        raw = raw[1:]
    if raw:
        if "zoneinfo/" in raw:
            name = _zone_from_tzdata_path(raw)
        else:
            try:
                name = normalize_tz_name(raw)
            except ScheduleExpressionError:
                logger.debug("TZ=%r is not an IANA time zone", raw, exc_info=True)
                name = None
        if name:
            return DetectedTimeZone(name, "TZ")
    if _TZ_WARN_LIMITER.allow("utc_fallback"):
        logger.warning("Could not detect the user's time zone from %s or TZ; schedules use UTC.", localtime_path)
    return DetectedTimeZone(UTC_TZ, "fallback")


def _zone(tz: Optional[str]) -> tzinfo:
    return ZoneInfo(normalize_tz_name(tz or UTC_TZ))


def _wall(ts: float, zone: tzinfo) -> datetime:
    """Naive wall-clock time of `ts` in `zone`."""
    return datetime.fromtimestamp(ts, tz=zone).replace(tzinfo=None, fold=0)


def local_to_epoch(naive: datetime, zone: tzinfo) -> float:
    """Epoch-UTC instant of a naive wall-clock time in `zone`.

    DST overlap (the wall time occurs twice): the first occurrence (`fold=0`).
    DST gap (the wall time does not exist): the next valid instant, i.e. the end of the gap
    (Europe/Berlin spring-forward: 02:30 -> 03:00 CEST).
    """
    naive = naive.replace(tzinfo=None, fold=0)
    first = naive.replace(tzinfo=zone, fold=0).timestamp()
    if _wall(first, zone) == naive:
        return first
    # Nonexistent: fold=0 applies the offset before the transition, fold=1 the one after; the
    # transition instant lies between them. Binary search the first second whose wall time is >= naive.
    second = naive.replace(tzinfo=zone, fold=1).timestamp()
    lo, hi = math.floor(min(first, second)), math.ceil(max(first, second))
    while hi - lo > 1:
        mid = (lo + hi) // 2
        if _wall(mid, zone) >= naive:
            hi = mid
        else:
            lo = mid
    return float(hi)


def _safe_json_loads(raw: Any, default: Any) -> Any:
    try:
        parsed = json.loads(raw) if isinstance(raw, str) and raw else default
        return parsed if isinstance(parsed, type(default)) else default
    except (TypeError, ValueError):
        return default


def normalize_execution_owner(raw: Optional[str]) -> str:
    """Normalize an execution owner tag (`'concile'` or `'provider'`/`'provider:<name>'`)."""
    cleaned = str(raw or "concile").strip().lower()
    if not cleaned:
        return "concile"
    if not _EXEC_OWNER_RE.fullmatch(cleaned) or ".." in cleaned:
        raise ValueError(f"Invalid execution_owner: {raw!r}")
    return cleaned


def normalize_schedule_expr(expr: Any) -> str:
    """Collapse internal whitespace for canonical schedule expression comparison."""
    text = " ".join(str(expr if expr is not None else "").strip().split())
    if not text:
        raise ScheduleExpressionError("Schedule `expr` must be non-empty.")
    return text


def parse_once_timestamp(expr: Any, *, now: Optional[float] = None, tz: str = UTC_TZ) -> float:
    """Parse a `kind='once'` expression into a UTC epoch timestamp (seconds).

    Accepts:
    - Numeric epoch seconds (`int`, `float`, or numeric string)
    - Relative delays (`30s`, `5m`, `2h`, `1d`, `+30s`, `in 5m`)
    - ISO-8601 timestamps (`2026-11-28T12:00:00Z`, `+00:00`, or naive = wall time in `tz`)
    """
    base_now = time.time() if now is None else float(now)
    if isinstance(expr, bool):
        raise ScheduleExpressionError(f"Invalid `once` schedule expression: {expr!r}")
    if isinstance(expr, (int, float)):
        val = float(expr)
        if not math.isfinite(val) or val < 0:
            raise ScheduleExpressionError(f"Invalid epoch timestamp: {expr!r}")
        return val

    raw = str(expr or "").strip()
    if not raw:
        raise ScheduleExpressionError("`once` schedule expression must be non-empty.")

    m_rel = _RELATIVE_DELAY_RE.fullmatch(raw)
    if m_rel:
        amount = float(m_rel.group("num"))
        unit = m_rel.group("unit").lower()
        if amount < 0:
            raise ScheduleExpressionError(f"Relative delay must be non-negative: {raw!r}")
        return base_now + amount * _UNIT_SECONDS[unit]

    if _EPOCH_RE.fullmatch(raw):
        val = float(raw)
        if val < 0:
            raise ScheduleExpressionError(f"Negative epoch timestamp not allowed: {raw!r}")
        return val

    # ISO-8601 timestamp (normalize trailing Z for Python 3.9/3.10 compatibility)
    iso = raw
    if iso.endswith(("Z", "z")):
        iso = iso[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(iso)
    except ValueError as exc:
        raise ScheduleExpressionError(f"Invalid `once` schedule expression: {raw!r}") from exc
    if dt.tzinfo is None:
        return local_to_epoch(dt, _zone(tz))
    return dt.astimezone(timezone.utc).timestamp()


def _parse_cron_field(
    raw_field: str,
    lo: int,
    hi: int,
    *,
    field_name: str,
    is_dow: bool = False,
) -> FrozenSet[int]:
    token = str(raw_field or "").strip()
    if not token:
        raise ScheduleExpressionError(f"Empty cron `{field_name}` field.")

    values: set[int] = set()
    wildcard_hi = 6 if is_dow else hi
    for part in token.split(","):
        if not part:
            raise ScheduleExpressionError(f"Empty list item in cron `{field_name}` field: {raw_field!r}")
        if "/" in part:
            pieces = part.split("/")
            if len(pieces) != 2 or not pieces[0] or not pieces[1]:
                raise ScheduleExpressionError(f"Invalid step syntax in cron `{field_name}`: {part!r}")
            base, step_str = pieces
            if not step_str.isdigit():
                raise ScheduleExpressionError(f"Invalid step value in cron `{field_name}`: {part!r}")
            step = int(step_str)
            if step <= 0:
                raise ScheduleExpressionError(f"Cron `{field_name}` step must be >= 1: {part!r}")
        else:
            base = part
            step = 1

        if base == "*":
            start, end = lo, wildcard_hi
        elif "-" in base:
            bounds = base.split("-")
            if len(bounds) != 2 or not bounds[0].isdigit() or not bounds[1].isdigit():
                raise ScheduleExpressionError(f"Invalid range in cron `{field_name}`: {part!r}")
            start, end = int(bounds[0]), int(bounds[1])
            if start < lo or end > hi or start > end:
                raise ScheduleExpressionError(
                    f"Out-of-range cron `{field_name}` range {start}-{end} (allowed {lo}-{hi})."
                )
        else:
            if not base.isdigit():
                raise ScheduleExpressionError(f"Invalid integer in cron `{field_name}`: {part!r}")
            start = int(base)
            if start < lo or start > hi:
                raise ScheduleExpressionError(
                    f"Out-of-range cron `{field_name}` value {start} (allowed {lo}-{hi})."
                )
            end = (wildcard_hi if is_dow and start <= wildcard_hi else hi) if "/" in part else start

        for v in range(start, end + 1, step):
            values.add(0 if (is_dow and v == 7) else v)

    if not values:
        raise ScheduleExpressionError(f"Cron `{field_name}` produced no valid values: {raw_field!r}")
    return frozenset(values)


class CronExpression:
    """Pure-Python 5-field cron expression (`minute hour dom month dow`) in one IANA time zone."""

    __slots__ = (
        "expr",
        "tz",
        "_zone",
        "minutes",
        "hours",
        "doms",
        "months",
        "dows",
        "dom_wildcard",
        "dow_wildcard",
        "_sorted_minutes",
        "_sorted_hours",
        "_sorted_months",
    )

    def __init__(
        self,
        expr: str,
        *,
        minutes: FrozenSet[int],
        hours: FrozenSet[int],
        doms: FrozenSet[int],
        months: FrozenSet[int],
        dows: FrozenSet[int],
        dom_wildcard: bool,
        dow_wildcard: bool,
        tz: str = UTC_TZ,
    ) -> None:
        self.expr = expr
        self.tz = normalize_tz_name(tz)
        self._zone = ZoneInfo(self.tz)
        self.minutes = minutes
        self.hours = hours
        self.doms = doms
        self.months = months
        self.dows = dows
        self.dom_wildcard = dom_wildcard
        self.dow_wildcard = dow_wildcard
        self._sorted_minutes = tuple(sorted(minutes))
        self._sorted_hours = tuple(sorted(hours))
        self._sorted_months = tuple(sorted(months))

    @classmethod
    def parse(cls, expr: str, tz: str = UTC_TZ) -> "CronExpression":
        """Parse `expr`; its fields are wall-clock fields of the IANA zone `tz`."""
        norm = normalize_schedule_expr(expr)
        fields = norm.split(" ")
        if len(fields) != 5:
            raise ScheduleExpressionError(
                f"Cron expression must have exactly 5 fields (min hour dom month dow), got {len(fields)}: {expr!r}"
            )
        f_min, f_hour, f_dom, f_month, f_dow = fields
        parsed = cls(
            norm,
            minutes=_parse_cron_field(f_min, 0, 59, field_name="minute"),
            hours=_parse_cron_field(f_hour, 0, 23, field_name="hour"),
            doms=_parse_cron_field(f_dom, 1, 31, field_name="dom"),
            months=_parse_cron_field(f_month, 1, 12, field_name="month"),
            dows=_parse_cron_field(f_dow, 0, 7, field_name="dow", is_dow=True),
            dom_wildcard=f_dom.startswith("*"),
            dow_wildcard=f_dow.startswith("*"),
            tz=tz,
        )
        # Fail fast on impossible calendar dates like `0 0 31 2 *`.
        parsed.next_after(0.0)
        return parsed

    def _matches_day(self, dt: datetime) -> bool:
        dom_match = dt.day in self.doms
        cron_dow = (dt.weekday() + 1) % 7  # 0=Sun .. 6=Sat
        dow_match = cron_dow in self.dows
        if self.dom_wildcard or self.dow_wildcard:
            return dom_match and dow_match
        # Standard Vixie cron: if both dom and dow are restricted, match either.
        return dom_match or dow_match

    def matches(self, ts: float) -> bool:
        """True if the minute containing `ts` is a firing instant (gap and overlap rules included)."""
        minute = math.floor(float(ts) / 60.0) * 60.0
        return self.next_after(minute - 1.0) == minute

    def next_after(self, after_ts: float) -> float:
        """Return the earliest epoch-UTC firing instant strictly greater than `after_ts`."""
        after = float(after_ts)
        cur = _wall(after, self._zone).replace(second=0, microsecond=0) + timedelta(minutes=1)
        max_year = cur.year + _MAX_CRON_SEARCH_YEARS
        while True:
            candidate = self._next_wall_match(cur, max_year)
            ts = local_to_epoch(candidate, self._zone)
            # A second occurrence of an overlap maps to its (earlier) first occurrence and is skipped here.
            if ts > after:
                return ts
            cur = candidate + timedelta(minutes=1)

    def _next_wall_match(self, dt: datetime, max_year: int) -> datetime:
        """Earliest naive wall-clock minute >= `dt` whose fields match."""
        while dt.year <= max_year:
            if dt.month not in self.months:
                next_months = [m for m in self._sorted_months if m > dt.month]
                if next_months:
                    dt = dt.replace(month=next_months[0], day=1, hour=0, minute=0)
                else:
                    dt = dt.replace(year=dt.year + 1, month=self._sorted_months[0], day=1, hour=0, minute=0)
                continue

            if not self._matches_day(dt):
                days_in_month = calendar.monthrange(dt.year, dt.month)[1]
                if dt.day < days_in_month:
                    dt = dt.replace(day=dt.day + 1, hour=0, minute=0)
                else:
                    if dt.month < 12:
                        dt = dt.replace(month=dt.month + 1, day=1, hour=0, minute=0)
                    else:
                        dt = dt.replace(year=dt.year + 1, month=1, day=1, hour=0, minute=0)
                continue

            if dt.hour not in self.hours:
                next_hours = [h for h in self._sorted_hours if h > dt.hour]
                if next_hours:
                    dt = dt.replace(hour=next_hours[0], minute=self._sorted_minutes[0])
                else:
                    dt = (dt.replace(hour=0, minute=0) + timedelta(days=1))
                continue

            if dt.minute not in self.minutes:
                next_mins = [m for m in self._sorted_minutes if m > dt.minute]
                if next_mins:
                    dt = dt.replace(minute=next_mins[0])
                else:
                    dt = dt.replace(minute=0) + timedelta(hours=1)
                continue

            return dt

        raise ScheduleExpressionError(f"Cron expression has no valid calendar match within {_MAX_CRON_SEARCH_YEARS} years: {self.expr!r}")

    def count_due_slots(self, first_due_at: float, now: float, *, max_count: int = 1000) -> int:
        """Count scheduled slots in `[first_due_at, now]` (capped at `max_count`)."""
        cur = float(first_due_at)
        end = float(now)
        if cur > end:
            return 0
        count = 1
        while count < max_count:
            nxt = self.next_after(cur)
            if nxt > end:
                break
            count += 1
            cur = nxt
        return count


def parse_cron_expression(expr: str, tz: str = UTC_TZ) -> CronExpression:
    """Parse and validate a 5-field cron expression evaluated in the IANA zone `tz`."""
    return CronExpression.parse(expr, tz)
