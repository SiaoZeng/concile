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


def discover_workspaces(extra_paths: Optional[Sequence[str]] = None) -> List[str]:
    """Return local project workspace directories (e.g. ~/gh/*) for the UI project picker."""
    found: List[str] = []
    seen = set()

    def _add(p: Path) -> None:
        try:
            rp = p.resolve()
        except OSError:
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
