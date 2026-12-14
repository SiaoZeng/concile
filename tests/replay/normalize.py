"""Normalization of persisted Concile state for golden characterization tests.

Strips everything that legitimately differs between runs (generated ids, timestamps, durations,
temp paths) while keeping structure: every generated id is replaced by a stable alias numbered in
order of first appearance (``<run#1>``, ``<evt#2>``), so "same id" relationships survive.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

GOLDEN_DIR = Path(__file__).resolve().parent / "golden"
UPDATE_ENV = "CONCILE_UPDATE_GOLDEN"

_ID_RE = re.compile(r"\b(run|rnd|evt|room|int|att|goal|wf|lease|req|proc|ses|step|wi)_[0-9a-f]{6,}\b")
_TIME_KEYS = frozenset({
    "created_at", "updated_at", "completed_at", "started_at", "finished_at", "resolved_at", "expires_at",
    "heartbeat_at", "ts", "timestamp", "duration_ms", "elapsed_ms", "deadline", "last_activity",
})


class Normalizer:
    def __init__(self, *, paths: Optional[Dict[str, str]] = None) -> None:
        self._aliases: Dict[str, str] = {}
        self._counters: Dict[str, int] = {}
        # Longest path first so nested temp paths collapse to the most specific placeholder.
        self._paths = sorted((paths or {}).items(), key=lambda kv: len(kv[0]), reverse=True)

    def alias(self, raw: str) -> str:
        if raw not in self._aliases:
            prefix = raw.split("_", 1)[0]
            self._counters[prefix] = self._counters.get(prefix, 0) + 1
            self._aliases[raw] = f"<{prefix}#{self._counters[prefix]}>"
        return self._aliases[raw]

    def text(self, value: str) -> str:
        out = value
        for raw, token in self._paths:
            if raw:
                out = out.replace(raw, token)
        return _ID_RE.sub(lambda m: self.alias(m.group(0)), out)

    def value(self, obj: Any, key: str = "") -> Any:
        if key in _TIME_KEYS:
            # Durations may legitimately be 0 ms on one run and 1 ms on the next: mask every number.
            return "<time>" if isinstance(obj, (int, float)) and not isinstance(obj, bool) else obj
        if isinstance(obj, str):
            return self.text(obj)
        if isinstance(obj, list):
            return [self.value(v) for v in obj]
        if isinstance(obj, dict):
            return {self.text(str(k)): self.value(v, str(k)) for k, v in obj.items()}
        return obj


def snapshot_events(norm: Normalizer, events: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
    out = []
    for ev in events:
        out.append(norm.value({
            "event_id": ev.get("event_id"),
            "round_id": ev.get("round_id"),
            "author_seat": ev.get("author_seat"),
            "kind": ev.get("kind"),
            "target_seats": ev.get("target_seats"),
            "content": ev.get("content"),
            "metadata": ev.get("metadata"),
        }))
    return out


def snapshot_run(norm: Normalizer, run: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if run is None:
        return None
    keep = {k: run.get(k) for k in ("run_id", "round_id", "mode", "status", "prompt_preview", "seat_states",
                                     "dissent", "goal_id", "attempt_id") if k in run}
    return norm.value(keep)


def compare_golden(name: str, actual: Any) -> None:
    """Compare `actual` with `golden/<name>.json`; set CONCILE_UPDATE_GOLDEN=1 to (re)write it."""
    path = GOLDEN_DIR / f"{name}.json"
    rendered = json.dumps(actual, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    if os.environ.get(UPDATE_ENV) == "1":
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(rendered, encoding="utf-8")
        return
    if not path.is_file():
        raise AssertionError(f"golden {path} is missing; run with {UPDATE_ENV}=1 once and review the diff")
    expected = json.loads(path.read_text(encoding="utf-8"))
    if expected != json.loads(rendered):
        import difflib

        diff = "\n".join(difflib.unified_diff(
            json.dumps(expected, indent=2, sort_keys=True, ensure_ascii=False).splitlines(),
            rendered.splitlines(), fromfile=f"golden/{name}.json", tofile="actual", lineterm="", n=2))
        raise AssertionError(f"characterization drift for {name!r} (behavior change?):\n{diff}")

