"""Workspace discovery and TTL-cached provider capability/skill discovery service.

Extracted from `concile/orchestrator.py` so hot `get_catalog()` / `_slash_catalog()` calls
avoid spawning synchronous `agy agents` (280-1850ms) and `codex skills/list` subprocesses
on every non-refresh request while keeping explicit `force_refresh=True` instant and fresh.
"""

from __future__ import annotations

import threading
import time
from collections import OrderedDict
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from concile.log import RateLimiter, get_logger

logger = get_logger(__name__)
_LOG_LIMITER = RateLimiter(30.0)


def discover_workspaces(extra_paths: Optional[Sequence[str]] = None) -> List[str]:
    """Return local project workspace directories (e.g. ~/gh/*) for the UI project picker."""
    found: List[str] = []
    seen = set()

    def _add(p: Path) -> None:
        try:
            rp = p.resolve()
        except OSError:
            logger.debug("could not resolve a workspace path", exc_info=True)
            return
        s = str(rp)
        if rp.is_dir() and s not in seen:
            seen.add(s)
            found.append(s)

    for raw in extra_paths or []:
        if raw:
            _add(Path(raw).expanduser())

    gh_dir = Path.home() / "gh"
    if gh_dir.is_dir():
        stamped: List[Any] = []
        try:
            for entry in gh_dir.iterdir():
                if entry.name.startswith("."):
                    continue
                try:
                    # One broken symlink / permission error must not drop the whole project list.
                    stamped.append((entry.stat().st_mtime, entry))
                except OSError:
                    if _LOG_LIMITER.allow("could not stat a workspace entry; skipping it"):
                        logger.debug("could not stat a workspace entry; skipping it", exc_info=True)
                    continue
        except OSError:
            stamped = []
        stamped.sort(key=lambda item: item[0], reverse=True)
        for _mtime, entry in stamped:
            if entry.is_dir():
                _add(entry)
                if len(found) >= 40:
                    break
    return found


def _shallow_copy_cached(value: Any) -> Any:
    if isinstance(value, list):
        return list(value)
    if isinstance(value, dict):
        return dict(value)
    return value


class CatalogDiscoveryCache:
    """Thread-safe short-TTL single-flight LRU cache for slow provider discovery calls.

    Keys include `id(adapter)` so unit tests that swap or stub adapters never observe stale entries.
    Per-key locks deduplicate concurrent cold misses; failed loads are not cached for the full TTL.
    """

    def __init__(self, *, ttl_seconds: float = 60.0, max_entries: int = 128) -> None:
        self._ttl = max(1.0, float(ttl_seconds))
        self._max_entries = max(8, int(max_entries))
        self._lock = threading.Lock()
        self._entries: "OrderedDict[Tuple[Any, ...], Tuple[float, Any]]" = OrderedDict()
        self._key_locks: Dict[Tuple[Any, ...], threading.Lock] = {}

    def invalidate(self) -> None:
        with self._lock:
            self._entries.clear()

    def _get_key_lock(self, key: Tuple[Any, ...]) -> threading.Lock:
        with self._lock:
            lk = self._key_locks.get(key)
            if lk is None:
                if len(self._key_locks) > self._max_entries * 2:
                    # Prune unheld locks to bound memory.
                    for old_k, old_lk in list(self._key_locks.items()):
                        if old_k not in self._entries and not old_lk.locked():
                            self._key_locks.pop(old_k, None)
                lk = threading.Lock()
                self._key_locks[key] = lk
            return lk

    def get_or_load(
        self,
        key: Tuple[Any, ...],
        loader: Callable[[], Any],
        *,
        force_refresh: bool = False,
        ttl_override: Optional[float] = None,
        fallback: Any = None,
        has_fallback: bool = False,
    ) -> Any:
        ttl = self._ttl if ttl_override is None else max(0.5, float(ttl_override))
        if not force_refresh:
            now = time.monotonic()
            with self._lock:
                hit = self._entries.get(key)
                if hit is not None and (now - hit[0]) < ttl:
                    self._entries.move_to_end(key)
                    return _shallow_copy_cached(hit[1])

        key_lock = self._get_key_lock(key)
        with key_lock:
            if not force_refresh:
                now = time.monotonic()
                with self._lock:
                    hit = self._entries.get(key)
                    if hit is not None and (now - hit[0]) < ttl:
                        self._entries.move_to_end(key)
                        return _shallow_copy_cached(hit[1])
            try:
                value = loader()
            except Exception:
                # Never cache transient adapter/subprocess failures for 60s.
                if has_fallback:
                    return _shallow_copy_cached(fallback)
                raise
            with self._lock:
                self._entries[key] = (time.monotonic(), value)
                self._entries.move_to_end(key)
                while len(self._entries) > self._max_entries:
                    self._entries.popitem(last=False)
            return _shallow_copy_cached(value)


_DROP_COMPACT_CMD_KEYS = frozenset({
    "provider_modes",
    "min_versions",
    "path",
    "wire_name",
    "family",
    "is_control",
    "required_access",
    "seat_sessions",
})


def compact_catalog_payload(cat: Dict[str, Any]) -> Dict[str, Any]:
    """Return a slimmed wire copy of `get_catalog()` for UI consumers.

    Hoists repeated `min_versions` and per-provider `defaultEfforts`/`defaultEffort`,
    drops UI-unused slash fields, and caps verbose skill descriptions.
    """
    raw_cmds = cat.get("slashCommands") or []
    hoisted_min_versions: Dict[str, Any] = {}
    slim_cmds: List[Any] = []
    for cmd in raw_cmds:
        if not isinstance(cmd, dict):
            slim_cmds.append(cmd)
            continue
        if not hoisted_min_versions and isinstance(cmd.get("min_versions"), dict):
            hoisted_min_versions = dict(cmd["min_versions"])
        slim = {k: v for k, v in cmd.items() if k not in _DROP_COMPACT_CMD_KEYS}
        desc = slim.get("description")
        if isinstance(desc, str) and len(desc) > 200:
            slim["description"] = desc[:197].rstrip() + "…"
        scaps = slim.get("seat_capabilities")
        if isinstance(scaps, dict):
            slim["seat_capabilities"] = {
                h: ({ck: cv for ck, cv in cap.items() if ck != "min_version"} if isinstance(cap, dict) else cap)
                for h, cap in scaps.items()
            }
        slim_cmds.append(slim)

    out = dict(cat)
    out["slashCommands"] = slim_cmds
    if hoisted_min_versions:
        out["min_versions"] = hoisted_min_versions

    raw_provs = out.get("providers")
    if isinstance(raw_provs, dict):
        slim_provs: Dict[str, Any] = {}
        for pk, pv in raw_provs.items():
            if not isinstance(pv, dict):
                slim_provs[pk] = pv
                continue
            p_copy = dict(pv)
            raw_models = p_copy.get("models")
            if isinstance(raw_models, list) and raw_models:
                first_effs = raw_models[0].get("efforts") if isinstance(raw_models[0], dict) else None
                first_def = raw_models[0].get("defaultEffort") if isinstance(raw_models[0], dict) else None
                if isinstance(first_effs, list) and first_effs:
                    p_copy["defaultEfforts"] = list(first_effs)
                if isinstance(first_def, str) and first_def:
                    p_copy["defaultEffort"] = first_def
                slim_models: List[Any] = []
                for m in raw_models:
                    if not isinstance(m, dict):
                        slim_models.append(m)
                        continue
                    mc = dict(m)
                    if first_effs and mc.get("efforts") == first_effs:
                        mc.pop("efforts", None)
                    if first_def and mc.get("defaultEffort") == first_def:
                        mc.pop("defaultEffort", None)
                    if mc.get("displayName") and mc.get("displayName") == mc.get("id"):
                        mc.pop("displayName", None)
                    if mc.get("hermesProvider") == "":
                        mc.pop("hermesProvider", None)
                    if pk == "hermes" and mc.get("profile") == "default":
                        mc.pop("profile", None)
                    if mc.get("groupKind") and mc.get("groupKind") != "profile":
                        mc.pop("groupKind", None)
                    mc.pop("resolvedProvider", None)
                    slim_models.append(mc)
                p_copy["models"] = slim_models
            slim_provs[pk] = p_copy
        out["providers"] = slim_provs
    return out
