"""`/goal` and its control sub-entries: the typed goal grammar (P0-A1) and the budget parser.

The goal lifecycle itself is answered by the turn engine (`TurnService._prepare_goal`, `GoalService`), so no
goal spec has a Concile handler; `/goal <objective>` runs as a (natively expanded or templated) provider turn.
"""

from __future__ import annotations

import math
import re
from typing import Any, Dict, Optional, Tuple

from concile.log import get_logger
from concile.slash.spec import SlashArgs, SlashCommandSpec, invalid

logger = get_logger(__name__)

_GOAL_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,95}$")
_TOKEN_QTY_RE = re.compile(r"^(?P<num>\d+(?:\.\d+)?)(?P<unit>[km])?$", re.IGNORECASE)
_TIME_QTY_RE = re.compile(r"^(?P<num>\d+(?:\.\d+)?)(?P<unit>[smh])?$", re.IGNORECASE)
_MAX_BUDGET_TOKENS = 1_000_000_000
_MAX_BUDGET_USD = 1_000_000.0
_MAX_BUDGET_SECONDS = 7 * 24 * 3600  # 7 days
# Control words that take no argument: `/goal <word>` (anything after it is a syntax error, not an objective).
_BARE_CONTROLS = ("status", "pause", "clear")


def _parse_tokens(key: str, val: str) -> Optional[int]:
    m = _TOKEN_QTY_RE.fullmatch(val)
    if not m:
        return None
    try:
        num = float(m.group("num"))
        unit = (m.group("unit") or "").lower()
        mult = 1_000 if unit == "k" else (1_000_000 if unit == "m" else 1)
        prod = num * mult
        if not math.isfinite(prod):
            return None
        ival = int(round(prod))
    except (ValueError, OverflowError):
        logger.debug("goal budget value is not a number", exc_info=True)
        return None
    return ival if 0 < ival <= _MAX_BUDGET_TOKENS else None


def _parse_usd(key: str, val: str) -> Optional[float]:
    try:
        fval = float(val)
    except (ValueError, OverflowError):
        logger.debug("goal budget value is not a number", exc_info=True)
        return None
    if not math.isfinite(fval) or fval <= 0 or fval > _MAX_BUDGET_USD:
        return None
    rounded = round(fval, 6)
    return rounded if rounded > 0.0 else None


def _parse_seconds(key: str, val: str) -> Optional[int]:
    m = _TIME_QTY_RE.fullmatch(val)
    if not m:
        return None
    try:
        num = float(m.group("num"))
        unit = (m.group("unit") or "").lower()
        if not unit:
            unit = "m" if key in ("minutes", "mins") else ("h" if key in ("hours", "hrs") else "s")
        mult = 3600 if unit == "h" else (60 if unit == "m" else 1)
        prod = num * mult
        if not math.isfinite(prod):
            return None
        sval = int(round(prod))
    except (ValueError, OverflowError):
        logger.debug("goal budget value is not a number", exc_info=True)
        return None
    return sval if 0 < sval <= _MAX_BUDGET_SECONDS else None


# Budget key aliases -> (stored limit, value parser).
_BUDGET_KEYS: Dict[str, Any] = {
    **{k: ("tokens", _parse_tokens) for k in ("tokens", "token", "max_tokens")},
    **{k: ("usd", _parse_usd) for k in ("usd", "cost", "max_usd")},
    **{k: ("seconds", _parse_seconds)
       for k in ("time", "duration", "seconds", "secs", "minutes", "mins", "hours", "hrs")},
}


def parse_goal_budget(raw: str) -> Optional[Dict[str, Any]]:
    """Parse `/goal budget tokens=200k usd=5 time=2h` into finite, bounded, non-duplicate positive limits."""
    tokens = (raw or "").strip().split()
    if not tokens:
        return None
    parsed: Dict[str, Any] = {}
    for tok in tokens:
        if "=" not in tok:
            return None
        key, val = tok.split("=", 1)
        key = key.strip().lower()
        val = val.strip()
        if not val or len(val) > 24 or key not in _BUDGET_KEYS:
            return None
        limit, parse_value = _BUDGET_KEYS[key]
        if limit in parsed:
            return None
        value = parse_value(key, val)
        if value is None:
            return None
        parsed[limit] = value
    return parsed or None


def parse_goal(_name: str, arg: str) -> SlashArgs:
    """`/goal [status|pause|clear|resume [id]|budget k=v...|-- <objective>|<objective>]`."""
    if not arg:
        return SlashArgs(arg=arg, action="status", subcommand="status")
    parts = arg.split(None, 1)
    head = parts[0].lower()
    rest = parts[1].strip() if len(parts) > 1 else ""
    if head == "--":
        if not rest:
            return invalid("Missing goal objective after `/goal --`.", arg=arg)
        return SlashArgs(arg=rest, action="start", escaped=True)
    if head in _BARE_CONTROLS:
        if rest:
            return invalid(f"Unexpected arguments after `/goal {head}`. Use `/goal {head}` or `/goal -- <objective>`.",
                           subcommand=head, arg=arg)
        return SlashArgs(arg="", action=head, subcommand=head)
    if head == "resume":
        if not rest or (len(rest.split()) == 1 and _GOAL_ID_RE.fullmatch(rest)):
            return SlashArgs(arg=rest, action="resume", subcommand="resume")
        return invalid("Invalid `/goal resume` syntax. Use `/goal resume [goal_id]` or `/goal -- <objective>`.",
                       subcommand="resume", arg=arg)
    if head == "budget":
        budget = parse_goal_budget(rest)
        if budget is None:
            return invalid("Invalid `/goal budget` syntax. Example: `/goal budget tokens=200k usd=5 time=2h`.",
                           subcommand="budget", arg=arg)
        return SlashArgs(arg=rest, action="budget", subcommand="budget", budget=budget)
    return SlashArgs(arg=arg, action="start")


_MANDATE_GOAL = (
    "AUTONOMOUS GOAL MODE (`/goal`): Work thoroughly and autonomously until the stated objective is fully "
    "implemented AND verified with concrete evidence/tests. Do not stop early for intermediate check-ins "
    "unless truly blocked by missing credentials, permissions, or ambiguous destructive actions."
)

GOAL = SlashCommandSpec(
    name="goal", family="goal", execution_kind="native", insert="/goal ",
    mandate=_MANDATE_GOAL, parser=parse_goal, long_horizon=True,
    help={
        "en": {"usage": "/goal <objective>", "description": "Autonomous long-running mode with durable ledger & budget (Codex/AGY/Claude native · unlimited while active).", "badges": ["AGY native", "Codex native", "Claude native"]},
        "zh-TW": {"usage": "/goal <目標>", "description": "自主長時執行模式，具持久帳本與預算控制（Codex / AGY / Claude 原生 · 執行中不限時）。", "badges": ["AGY 原生", "Codex 原生", "Claude 原生"]},
        "de": {"usage": "/goal <Ziel>", "description": "Autonomer Langläufer mit dauerhaftem Ledger & Budget (Codex/AGY/Claude nativ · unbegrenzt solange aktiv).", "badges": ["AGY nativ", "Codex nativ", "Claude nativ"]},
    },
)

GOAL_STATUS = SlashCommandSpec(
    name="goal status", family="goal", execution_kind="concile", insert="/goal status",
    is_control=True,
    help={
        "en": {"usage": "/goal status", "description": "Inspect durable goal state and remaining budget without starting an LLM turn.", "badges": ["Concile", "Codex native"]},
        "zh-TW": {"usage": "/goal status", "description": "查詢目標狀態與剩餘預算（不觸發模型回合）。", "badges": ["Concile", "Codex 原生"]},
        "de": {"usage": "/goal status", "description": "Prüft Zielstatus und Restbudget ohne Modell-Turn.", "badges": ["Concile", "Codex nativ"]},
    },
)

GOAL_CLEAR = SlashCommandSpec(
    name="goal clear", family="goal", execution_kind="native", insert="/goal clear",
    is_control=True,
    help={
        "en": {"usage": "/goal clear", "description": "End/clear an active goal while retaining full audit history.", "badges": ["Codex native", "Concile"]},
        "zh-TW": {"usage": "/goal clear", "description": "結束並清除目前目標（保留完整稽核紀錄）。", "badges": ["Codex 原生", "Concile"]},
        "de": {"usage": "/goal clear", "description": "Beendet/löscht ein aktives Ziel unter Erhalt des Auditverlaufs.", "badges": ["Codex nativ", "Concile"]},
    },
)

GOAL_PAUSE = SlashCommandSpec(
    name="goal pause", family="goal", execution_kind="concile", insert="/goal pause",
    is_control=True,
    help={
        "en": {"usage": "/goal pause", "description": "Pause the goal.", "badges": ["Concile"]},
        "zh-TW": {"usage": "/goal pause", "description": "暫停目標。", "badges": ["Concile"]},
        "de": {"usage": "/goal pause", "description": "Ziel pausieren.", "badges": ["Concile"]},
    },
)

GOAL_RESUME = SlashCommandSpec(
    name="goal resume", family="goal", execution_kind="concile", insert="/goal resume",
    is_control=True,
    help={
        "en": {"usage": "/goal resume", "description": "Resume the goal.", "badges": ["Concile"]},
        "zh-TW": {"usage": "/goal resume", "description": "繼續目標。", "badges": ["Concile"]},
        "de": {"usage": "/goal resume", "description": "Ziel fortsetzen.", "badges": ["Concile"]},
    },
)

GOAL_BUDGET = SlashCommandSpec(
    name="goal budget", family="goal", execution_kind="concile", insert="/goal budget ",
    is_control=True,
    help={
        "en": {"usage": "/goal budget", "description": "Set the goal budget.", "badges": ["Concile"]},
        "zh-TW": {"usage": "/goal budget", "description": "設定目標預算。", "badges": ["Concile"]},
        "de": {"usage": "/goal budget", "description": "Zielbudget setzen.", "badges": ["Concile"]},
    },
)

SPECS: Tuple[SlashCommandSpec, ...] = (GOAL, GOAL_STATUS, GOAL_CLEAR, GOAL_PAUSE, GOAL_RESUME, GOAL_BUDGET)
