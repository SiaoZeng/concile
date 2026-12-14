"""Bound explicit done-to notifications by their causal path, not by the finishing order."""

from __future__ import annotations

from dataclasses import dataclass
from typing import FrozenSet, Optional


@dataclass(frozen=True)
class DoneRelay:
    """One path per recipient, coalesced before launch. An empty path represents independent work."""

    seen: FrozenSet[str] = frozenset()
    returned: bool = False

    def follow(self, sender: str, target: str, changed: bool) -> Optional[DoneRelay]:
        """A new addressee may read the result. Only recorded evidence can return once on this path."""
        revisiting = target in self.seen
        if target == sender or (revisiting and (self.returned or not changed)):
            return None
        return DoneRelay(self.seen | {sender, target}, self.returned or revisiting)

    def merge(self, other: DoneRelay) -> DoneRelay:
        """A real assignment takes precedence. Coalescing receipts cannot replenish their allowance."""
        if not self.seen or not other.seen:
            return DoneRelay()
        return DoneRelay(self.seen | other.seen, self.returned or other.returned)
