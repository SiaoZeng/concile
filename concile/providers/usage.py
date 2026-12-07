"""Usage normalization (plan task 3A): one `Usage` shape for the adapters' camelCase/snake_case variants.

Only the normalization helpers live here; the adapters adopt `Usage` in tasks 3D-3G. Known source shapes:

* Codex app-server `thread/tokenUsage/updated`: `{"total_tokens", "total": {inputTokens, cachedInputTokens,
  outputTokens, reasoningOutputTokens, totalTokens}, "last": {...}, "modelContextWindow"}`
* Claude stream-json: `input_tokens`, `output_tokens`, `cache_read_input_tokens`, `cache_creation_input_tokens`
* ACP (`agy acp`, opencode, hermes): `inputTokens`, `outputTokens`, `thoughtTokens`, `cachedReadTokens`,
  `totalTokens`, plus the adapter's snake_case copies (`thinking_tokens`, `cache_read_tokens`, ...)
* Pi RPC: `input`, `output`, `cacheRead`, `cacheWrite`, `totalTokens`, `cost: {"total": usd}`
"""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass
from typing import Any, Dict, Mapping, Optional, Tuple

_INPUT_KEYS = ("input_tokens", "inputTokens", "input")
_OUTPUT_KEYS = ("output_tokens", "outputTokens", "output")
_TOTAL_KEYS = ("total_tokens", "totalTokens")
_CACHE_READ_KEYS = ("cache_read_tokens", "cachedReadTokens", "cache_read_input_tokens", "cachedInputTokens", "cacheRead")
_CACHE_WRITE_KEYS = ("cache_write_tokens", "cache_creation_input_tokens", "cacheWriteTokens", "cacheWrite")
_REASONING_KEYS = ("reasoning_tokens", "thinking_tokens", "thoughtTokens", "reasoningOutputTokens",
                   "reasoning_output_tokens")
_CONTEXT_WINDOW_KEYS = ("context_window", "modelContextWindow")


@dataclass(frozen=True)
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0
    total_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    reasoning_tokens: int = 0
    context_window: int = 0
    cost_usd: Optional[float] = None

    def as_dict(self) -> Dict[str, Any]:
        return asdict(self)


def _count(value: Any) -> Optional[int]:
    """A non-negative finite token count, or None for anything else (bools, strings, NaN, negatives)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if not math.isfinite(value) or value < 0:
        return None
    return int(value)


def _first(sources: Tuple[Mapping[str, Any], ...], keys: Tuple[str, ...]) -> Optional[int]:
    for src in sources:
        for key in keys:
            if key in src:
                num = _count(src[key])
                if num is not None:
                    return num
    return None


def _cost(raw: Mapping[str, Any], cost_usd: Any) -> Optional[float]:
    candidate = cost_usd
    if candidate is None:
        candidate = raw.get("cost_usd")
    if candidate is None and isinstance(raw.get("cost"), Mapping):
        candidate = raw["cost"].get("total")
    if isinstance(candidate, bool) or not isinstance(candidate, (int, float)):
        return None
    value = float(candidate)
    return value if math.isfinite(value) and value >= 0 else None


def normalize_usage(raw: Any, *, cost_usd: Any = None) -> Usage:
    """Normalize one adapter usage mapping (top-level keys win over Codex's nested `total` object)."""
    if not isinstance(raw, Mapping):
        return Usage(cost_usd=_cost({}, cost_usd))
    sources: Tuple[Mapping[str, Any], ...] = (raw,)
    if isinstance(raw.get("total"), Mapping):
        sources = (raw, raw["total"])
    inp = _first(sources, _INPUT_KEYS) or 0
    out = _first(sources, _OUTPUT_KEYS) or 0
    total = _first(sources, _TOTAL_KEYS)
    return Usage(
        input_tokens=inp,
        output_tokens=out,
        total_tokens=total if total is not None else inp + out,
        cache_read_tokens=_first(sources, _CACHE_READ_KEYS) or 0,
        cache_write_tokens=_first(sources, _CACHE_WRITE_KEYS) or 0,
        reasoning_tokens=_first(sources, _REASONING_KEYS) or 0,
        context_window=_first((raw,), _CONTEXT_WINDOW_KEYS) or 0,
        cost_usd=_cost(raw, cost_usd),
    )


def turn_token_counts(usage_raw: Mapping[str, Any]) -> Tuple[int, int, int]:
    """(input, output, total) exactly as the turn engine derives them today (`turns/seat_turn.SeatTurn._measure_usage`).

    Kept bit-for-bit (including `int()` of the first truthy value) so 3B can switch call sites without drift.
    """
    in_toks = int(usage_raw.get("input_tokens") or usage_raw.get("inputTokens") or 0)
    out_toks = int(usage_raw.get("output_tokens") or usage_raw.get("outputTokens") or 0)
    tot_toks = int(usage_raw.get("total_tokens") or usage_raw.get("totalTokens") or (in_toks + out_toks))
    return in_toks, out_toks, tot_toks
