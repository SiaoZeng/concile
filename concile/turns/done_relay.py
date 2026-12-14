"""Bound explicit done-to notifications by their causal path, not by the finishing order."""

from __future__ import annotations

from dataclasses import dataclass
from typing import FrozenSet, Optional


@dataclass(frozen=True)
class DoneRelay:
    """One path per recipient, coalesced before launch. An empty path represents independent work."""

    seen: FrozenSet[str] = frozenset()

    def follow(self, sender: str, target: str) -> Optional[DoneRelay]:
        """An acknowledgement can notify a new peer but never echo along the same path."""
        if target == sender or target in self.seen:
            return None
        return DoneRelay(self.seen | {sender, target})

    def merge(self, other: DoneRelay) -> DoneRelay:
        """A real assignment takes precedence. Coalescing receipts cannot replenish their allowance."""
        if not self.seen or not other.seen:
            return DoneRelay()
        return DoneRelay(self.seen | other.seen)
