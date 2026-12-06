"""CLI version compatibility manifest (plan v1.1 Anhang A.5, pattern M7).

`compat.json` (shipped next to this module) maps a compat key (the CLI family of a driver/flavor) to a
version `pattern` (regex with one group, searched in the first non-empty line of `--version`) and
`ranges` of `{"gte"?, "lt"?, "status"}` checked in order. Status `broken` / `unsupported` makes an
instance not startable; a version outside every range is `supported`, an unparseable one `unknown`
(startable: today nothing is gated on versions). The bundled minimum versions are the former
`slash_commands._PROVIDER_MIN_VERSIONS`.

`<data_dir>/compat.local.json` may override entries per key (same schema). An invalid override file is
logged and ignored as a whole, the bundled manifest stays in force.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Mapping, Optional, Tuple, Union

from concile.log import get_logger

logger = get_logger(__name__)

BUNDLED_PATH = Path(__file__).with_name("compat.json")
LOCAL_FILE_NAME = "compat.local.json"
RANGE_STATUSES = frozenset({"supported", "unsupported", "broken"})
BLOCKING_STATUSES = frozenset({"unsupported", "broken"})
_VERSION_RE = re.compile(r"\d+(?:\.\d+){0,3}")
_MAX_LOCAL_BYTES = 1024 * 1024
_MAX_LINE = 512


@dataclass(frozen=True)
class VersionRange:
    status: str
    gte: Optional[Tuple[int, ...]] = None
    lt: Optional[Tuple[int, ...]] = None
    lt_text: str = ""

    def contains(self, version: Tuple[int, ...]) -> bool:
        return (self.gte is None or _cmp(version, self.gte) >= 0) and (self.lt is None or _cmp(version, self.lt) < 0)


@dataclass(frozen=True)
class CompatRule:
    pattern: "re.Pattern[str]"
    ranges: Tuple[VersionRange, ...]


@dataclass(frozen=True)
class CompatRating:
    status: str  # supported | unsupported | broken | unknown
    version: Optional[str]
    reason: str = ""

    @property
    def startable(self) -> bool:
        return self.status not in BLOCKING_STATUSES


CompatTable = Mapping[str, CompatRule]


def parse_version(text: str) -> Tuple[int, ...]:
    if not _VERSION_RE.fullmatch(text or ""):
        raise ValueError(f"not a dotted numeric version: {text!r}")
    return tuple(int(part) for part in text.split("."))


def _cmp(a: Tuple[int, ...], b: Tuple[int, ...]) -> int:
    width = max(len(a), len(b))
    pa, pb = a + (0,) * (width - len(a)), b + (0,) * (width - len(b))
    return (pa > pb) - (pa < pb)


def _parse_rule(key: str, raw: Any) -> CompatRule:
    if not isinstance(raw, dict) or set(raw) - {"pattern", "ranges"}:
        raise ValueError(f"compat[{key}] must be an object with `pattern` and `ranges`")
    pattern = raw.get("pattern")
    if not isinstance(pattern, str) or not pattern:
        raise ValueError(f"compat[{key}].pattern must be a non-empty string")
    compiled = re.compile(pattern)
    if compiled.groups != 1:
        raise ValueError(f"compat[{key}].pattern must have exactly one capturing group")
    ranges_raw = raw.get("ranges")
    if not isinstance(ranges_raw, list):
        raise ValueError(f"compat[{key}].ranges must be a list")
    ranges = []
    for item in ranges_raw:
        if not isinstance(item, dict) or set(item) - {"gte", "lt", "status"}:
            raise ValueError(f"compat[{key}].ranges entries take only `gte`, `lt` and `status`")
        status = item.get("status")
        if status not in RANGE_STATUSES:
            raise ValueError(f"compat[{key}] range status must be one of {sorted(RANGE_STATUSES)}")
        if "gte" not in item and "lt" not in item:
            raise ValueError(f"compat[{key}] range needs `gte` and/or `lt`")
        ranges.append(VersionRange(
            status=status,
            gte=parse_version(item["gte"]) if "gte" in item else None,
            lt=parse_version(item["lt"]) if "lt" in item else None,
            lt_text=str(item.get("lt") or ""),
        ))
    return CompatRule(compiled, tuple(ranges))


def parse_compat(raw: Any) -> Dict[str, CompatRule]:
    """Validate a manifest object; raises ValueError (or `re.error`) on any schema violation."""
    if not isinstance(raw, dict):
        raise ValueError("compat manifest must be a JSON object")
    return {str(key): _parse_rule(str(key), value) for key, value in raw.items()}


def _load_bundled() -> Tuple[Dict[str, Any], Dict[str, CompatRule]]:
    raw = json.loads(BUNDLED_PATH.read_text(encoding="utf-8"))
    return raw, parse_compat(raw)


# A broken bundled manifest is a packaging bug: fail at import, not at the first probe.
_BUNDLED_RAW, _BUNDLED = _load_bundled()


def bundled_min_versions() -> Dict[str, str]:
    """Per compat key, the upper bound of the first open-ended `unsupported` range (catalog `min_versions`)."""
    out: Dict[str, str] = {}
    for key, rule in _BUNDLED.items():
        for rng in rule.ranges:
            if rng.status == "unsupported" and rng.gte is None and rng.lt is not None:
                out[key] = rng.lt_text
                break
    return out


def load_compat(data_dir: Optional[Union[str, Path]] = None) -> Dict[str, CompatRule]:
    """The bundled manifest with the entries of `<data_dir>/compat.local.json` (if valid) replacing it per key."""
    table = dict(_BUNDLED)
    if data_dir is None:
        return table
    path = Path(data_dir) / LOCAL_FILE_NAME
    try:
        size = path.stat().st_size
    except FileNotFoundError:
        return table
    except OSError:
        logger.warning("Compat override %s is not readable; using the bundled manifest", path, exc_info=True)
        return table
    if size > _MAX_LOCAL_BYTES:
        logger.warning("Compat override %s exceeds %d bytes; using the bundled manifest", path, _MAX_LOCAL_BYTES)
        return table
    try:
        override = parse_compat(json.loads(path.read_text(encoding="utf-8")))
    except (OSError, ValueError, re.error):
        logger.warning("Compat override %s is invalid; using the bundled manifest", path, exc_info=True)
        return table
    table.update(override)
    return table


def rate(key: str, version_output: Optional[str], table: Optional[CompatTable] = None) -> CompatRating:
    """Rate the `--version` output of the CLI behind compat `key`."""
    rules = _BUNDLED if table is None else table
    rule = rules.get(key)
    line = next((ln.strip() for ln in str(version_output or "").splitlines() if ln.strip()), "")[:_MAX_LINE]
    if rule is None:
        return CompatRating("unknown", None, f"no compatibility entry for `{key}`" if key else "")
    match = rule.pattern.search(line)
    if not match:
        return CompatRating("unknown", None, "version not recognized")
    text = match.group(1)
    try:
        version = parse_version(text)
    except ValueError:
        return CompatRating("unknown", None, "version not recognized")
    for rng in rule.ranges:
        if rng.contains(version):
            if rng.status in BLOCKING_STATUSES:
                bound = f" (requires >= {rng.lt_text})" if rng.lt is not None and rng.gte is None else ""
                return CompatRating(rng.status, text, f"`{key}` {text} is {rng.status}{bound}")
            return CompatRating(rng.status, text)
    return CompatRating("supported", text)
