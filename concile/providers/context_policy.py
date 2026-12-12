"""Context settings on a validated provider instance, with exact model overrides."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, Mapping, Optional

from concile.i18n import keyed_error
from concile.redaction import redact_text

_MAX_TOKENS = 2_147_483_647
_LIMITS = {"window_tokens": (1, _MAX_TOKENS), "compact_percent": (1, 100), "active_tokens": (0, _MAX_TOKENS)}


@dataclass(frozen=True)
class ContextProfile:
    window_tokens: Optional[int] = None
    compact_percent: int = 75
    active_tokens: int = 0


def validate_context_profiles(raw: Any) -> Dict[str, Dict[str, int]]:
    """Accept only bounded integers. Never interpolate arbitrary model keys into errors."""
    def invalid() -> ValueError:
        return keyed_error(ValueError, "instance.invalid_context_profiles")

    if not isinstance(raw, Mapping) or len(raw) > 64:
        raise invalid()
    normalized = {}
    for model, fields in raw.items():
        if (not isinstance(model, str) or not 1 <= len(model) <= 256 or not model.isprintable()
                or any(c.isspace() for c in model) or model in ("__proto__", "prototype", "constructor")
                or redact_text(model) != model or not isinstance(fields, Mapping)):
            raise invalid()
        for key, value in fields.items():
            if key not in _LIMITS or type(value) is not int:
                raise invalid()
            low, high = _LIMITS[key]
            if not low <= value <= high:
                raise invalid()
        if fields:
            normalized[model] = dict(fields)
    return normalized


def context_profile(config: Mapping[str, Any], model: Optional[str]) -> ContextProfile:
    """Merge field by field so that an explicit zero disables an inherited cap."""
    profiles = config.get("context_profiles", {})
    return ContextProfile(**{**profiles.get("*", {}), **profiles.get(model, {})})
