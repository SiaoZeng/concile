"""Recognize explicit peer requests on cumulative, original answer snapshots only."""

from __future__ import annotations

import re
import threading
from dataclasses import dataclass
from typing import List, Optional, Sequence, Set, Tuple

from concile.redaction import redact_text


_MAX_SIGNALS = 64  # per reply; bounds memory for runaway output, not teamwork
_MAX_SNAPSHOT = 256_000
_MAX_LINE = 1_024
_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})")
_CLIPPED = re.compile(r"\.\.\. \[truncated [0-9]+ chars\](?: \.\.\.)?")
_MARKER = re.compile(r" {0,3}\[CONCILE_STATUS([^\[\]\r\n]+)\][ \t]*", re.ASCII | re.IGNORECASE)
_FIELD = re.compile(
    r"""[ \t]+(status|to|reason)[ \t]*=[ \t]*(?:"([^"]*)"|'([^']*)'|([^\s"']+))""",
    re.ASCII | re.IGNORECASE,
)
SignalKey = Tuple[str, str, str]


@dataclass(frozen=True)
class LiveSignal:
    source: str
    target: str
    reason: str

    @property
    def key(self) -> SignalKey:
        return self.source.casefold(), self.target.casefold(), " ".join(self.reason.casefold().split())


class LiveSignalScanner:
    """One scanner per originating seat turn. Rewrites reset syntax, never the delivery budget.

    Only complete lines advance the Markdown fence state. Also inspect a complete marker at
    the current end of the stream: the provider can go silent for hours without a newline.
    """

    def __init__(self, source: str, enabled: Sequence[str]) -> None:
        self._source = source
        self._lock = threading.Lock()
        self._targets = {"@" + h.lower(): h for h in enabled if h.lower() not in (source.lower(), "user", "all")}
        self._seen: Set[SignalKey] = set()
        self._complete: Set[SignalKey] = set()
        self._tail: Optional[SignalKey] = None
        self._previous = ""
        self._line_start = 0
        self._fence = ""
        self._clipped = False

    def _parse(self, line: str) -> Optional[LiveSignal]:
        # Unlike final reply routing, never infer a request, recover from malformed
        # fields, accept an alias, or act on a quoted example or a list of targets.
        match = _MARKER.fullmatch(line)
        if not match:
            return None
        body = match[1].rstrip(" \t")
        fields = {}
        offset = 0
        while offset < len(body):
            field = _FIELD.match(body, offset)
            if not field or field[1].lower() in fields:
                return None
            fields[field[1].lower()] = next(value for value in field.groups()[1:] if value is not None)
            offset = field.end()
        target = self._targets.get(fields.get("to", "").lower())
        reason = fields.get("reason", "").strip()
        if (not target or fields.get("status", "").lower() != "handoff" or not reason
                or len(reason) > 512 or not reason.isprintable()):
            return None
        return LiveSignal(self._source, target, redact_text(reason))

    def feed(self, full_text: str) -> List[LiveSignal]:
        with self._lock:
            return self._feed(full_text)

    def contains(self, signal: LiveSignal) -> bool:
        """Revalidate at dispatch. A quiet-tail marker might have become inline prose."""
        with self._lock:
            return signal.key == self._tail or signal.key in self._complete

    def _feed(self, full_text: str) -> List[LiveSignal]:
        if len(full_text) > _MAX_SNAPSHOT:
            full_text = ""
        if full_text == self._previous:
            return []
        self._tail = None
        # Search only newly appended text for line breaks, even on a very long single line.
        offset = len(self._previous)
        if not full_text.startswith(self._previous):
            offset = 0
            self._complete.clear()
            self._line_start = 0
            self._fence = ""
            self._clipped = False
        self._previous = full_text
        signals = []
        while not self._clipped and len(self._complete) < _MAX_SIGNALS:
            end = full_text.find("\n", offset)
            start = self._line_start
            if end < 0:
                if self._fence or len(full_text) - start > _MAX_LINE:
                    break
                line = full_text[start:].removesuffix("\r")
            else:
                self._line_start = offset = end + 1
                line = full_text[start:end].removesuffix("\r")
                if _CLIPPED.fullmatch(line):
                    # Missing source may contain an opening fence. Never authorize its tail.
                    self._clipped = True
                    break
                edge = _FENCE.match(line)
                if edge:
                    if not self._fence:
                        self._fence = edge[1]
                    elif edge[1].startswith(self._fence) and not line[edge.end():].strip():
                        self._fence = ""
                    continue
                if self._fence or len(line) > _MAX_LINE:
                    continue
            signal = self._parse(line)
            if signal:
                key = signal.key
                if key not in self._seen and len(self._seen) < _MAX_SIGNALS:
                    self._seen.add(key)
                    signals.append(signal)
                if key in self._seen:
                    if end < 0:
                        self._tail = key
                    else:
                        self._complete.add(key)
            if end < 0:
                break
        return signals
