"""Streaming handoffs for one parallel Autopilot session.

Only the coordinator admits requests. A seat thread can confirm its own pinned inputs,
but cannot start work. The ordinary room event log is the durable delivery record.
"""

from __future__ import annotations

import hashlib
import threading
from collections import Counter
from dataclasses import dataclass
from typing import Any, Dict, Optional, Sequence, Set, Tuple

from concile.i18n import t
from concile.log import get_logger
from concile.turns.live_signals import LiveSignal

logger = get_logger(__name__)

# 0 means uncapped; callers and tests may still supply positive bounds.
MAX_REQUESTS = 0
MAX_PER_PAIR = 0
# Ordinary final footers finish almost immediately. Give the final routing path priority.
SETTLE_SECONDS = 0.25


def _fingerprint(signal: LiveSignal) -> bytes:
    """Keep a fixed-size duplicate marker instead of retaining every assignment's text."""
    return hashlib.sha256(repr(signal.key).encode("utf-8")).digest()


@dataclass
class Request:
    signal: LiveSignal
    source_run: str
    seq: int
    target_run: str = ""
    confirmed: bool = False


class LiveHandoffs:
    def __init__(self, log: Any, room_id: str, locale: str, *,
                 max_requests: int = MAX_REQUESTS, max_per_pair: int = MAX_PER_PAIR) -> None:
        self.log = log
        self.room_id = room_id
        self.locale = locale
        self.max_requests = max(0, int(max_requests))
        self.max_per_pair = max(0, int(max_per_pair))
        self.requests: Dict[int, Request] = {}
        self.seen: Set[bytes] = set()
        self._pair_counts: Counter[Tuple[str, ...]] = Counter()
        self._denied: Dict[Tuple[str, str], Set[bytes]] = {}
        # A wave can settle before its final routing decision. Keep only the return addresses
        # until that seat's result has been evaluated, independently of the receipt lifetime.
        self._senders: Dict[Tuple[str, str], Set[str]] = {}
        self.limited = False
        self._lock = threading.Lock()

    def _event(self, signal: LiveSignal, run_id: str, status: str, *, seq: int = 0,
               target_run: str = "") -> Dict[str, Any]:
        source, target = signal.source, signal.target
        content = t(f"autopilot.live.{status}", self.locale, source=source, target=target)
        if status == "pending":
            content += " " + signal.reason
        return self.log.append_event(
            self.room_id, author_seat=source, kind="system_note", target_seats=[target], content=content,
            metadata={"autopilot": True, "autopilot_event": "live_handoff", "live_handoff": status,
                      "source_seat": source, "source_run_id": run_id, "target_seat": target,
                      **({"source_seq": seq} if seq else {}),
                      **({"target_run_id": target_run} if target_run else {})})

    def admit(self, signal: LiveSignal, run_id: str) -> int:
        """Deduplicate repeats and enforce any configured session or pair cap."""
        key = _fingerprint(signal)
        if key in self.seen:
            return 0
        pair = tuple(sorted((signal.source, signal.target)))
        if ((self.max_requests and len(self.seen) >= self.max_requests)
                or (self.max_per_pair and self._pair_counts[pair] >= self.max_per_pair)):
            # A limit-rejected live marker must not become a fresh call at end of stream.
            self._denied.setdefault((run_id, signal.source), set()).add(key)
            if not self.limited:
                self.limited = True
                self._event(signal, run_id, "limited")
            return 0
        event = self._event(signal, run_id, "pending")
        seq = int(event["seq"])
        with self._lock:
            self.requests[seq] = Request(signal, run_id, seq)
        self.seen.add(key)
        if self.max_per_pair:
            self._pair_counts[pair] += 1
        return seq

    def bind(self, ctx: Any) -> None:
        """Register the exact recipient wave before any provider can acknowledge."""
        for target, seqs in ctx.addressed.items():
            for seq in seqs:
                req = self.requests.get(seq)
                if req and req.signal.target == target and not req.target_run:
                    req.target_run = ctx.run_id
                    self._senders.setdefault((ctx.run_id, target), set()).add(req.signal.source)
                    ctx.live_receipts[target] = self.confirm

    def confirm(self, run_id: str, target: str, projected: Sequence[int]) -> None:
        """Only called after a fenced context receipt. Neither queuing nor opening a wave proves delivery."""
        with self._lock:
            for seq in projected:
                req = self.requests.get(seq)
                if not req or req.confirmed or req.target_run != run_id or req.signal.target != target:
                    continue
                try:
                    self._event(req.signal, req.source_run, "delivered", seq=seq, target_run=run_id)
                except Exception:
                    logger.warning("could not record live handoff receipt", exc_info=True)
                else:
                    req.confirmed = True

    def settled(self, run_id: str = "") -> None:
        """Close unconfirmed sends once. At session end include requests that never got a wave."""
        with self._lock:
            finished = [r for r in self.requests.values() if not run_id or r.target_run == run_id]
            for req in finished:
                del self.requests[req.seq]
        if not run_id:
            self._senders.clear()
            self._denied.clear()
        for req in finished:
            if req.confirmed:
                continue
            try:
                self._event(req.signal, req.source_run, "unconfirmed", seq=req.seq, target_run=run_id)
            except Exception:
                logger.warning("could not record unconfirmed live handoff", exc_info=True)

    def consumed(self, source: str, run_id: str, signal: Optional[Dict[str, Any]]) -> bool:
        """Never re-route an accepted footer or bounce a live assignment straight back."""
        denied = self._denied.pop((run_id, source), ())
        senders = self._senders.pop((run_id, source), ())
        if not signal:
            return False
        targets = signal.get("to") or ()
        if len(targets) != 1 or signal["status"] not in ("handoff", "done", "continue"):
            return False
        target = targets[0]
        if target in senders:
            return True
        key = _fingerprint(LiveSignal(source, target, signal.get("reason") or ""))
        return key in self.seen or key in denied
