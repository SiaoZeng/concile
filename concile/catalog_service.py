"""Workspace discovery and TTL-cached provider capability/skill discovery service.

Extracted from `concile/orchestrator.py` so hot `get_catalog()` / `_slash_catalog()` calls
avoid spawning synchronous `agy agents` (280-1850ms) and `codex skills/list` subprocesses
on every non-refresh request while keeping explicit `force_refresh=True` instant and fresh.
"""

from __future__ import annotations

import threading
import time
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


class CatalogDiscoveryCache:
    """Thread-safe short-TTL cache for slow provider discovery calls (`agy agents`, `codex skills/list`).

    Keys include `id(adapter)` so unit tests that swap or stub adapters never observe stale entries.
    """

    def __init__(self, *, ttl_seconds: float = 60.0) -> None:
        self._ttl = max(1.0, float(ttl_seconds))
        self._lock = threading.Lock()
        self._entries: Dict[Tuple[Any, ...], Tuple[float, Any]] = {}

    def invalidate(self) -> None:
        with self._lock:
            self._entries.clear()

    def get_or_load(
        self,
        key: Tuple[Any, ...],
        loader: Callable[[], Any],
        *,
        force_refresh: bool = False,
        ttl_override: Optional[float] = None,
    ) -> Any:
        ttl = self._ttl if ttl_override is None else max(0.5, float(ttl_override))
        now = time.monotonic()
        if not force_refresh:
            with self._lock:
                hit = self._entries.get(key)
                if hit is not None and (now - hit[0]) < ttl:
                    return hit[1]
        value = loader()
        with self._lock:
            if len(self._entries) > 128:
                self._entries.clear()
            self._entries[key] = (time.monotonic(), value)
        return value
