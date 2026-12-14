"""Isolated, in-memory group chat experiment. No connection to the user's worker or rooms."""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Callable, Sequence

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from concile.redaction import normalize_seat_handle, redact_text

from concile.turns.group import RoutingError, instruction, recipients


def transcript(messages: list[dict[str, str]]) -> str:
    return "\n".join(json.dumps(row, ensure_ascii=False) for row in messages)


class Chat:
    """One speaker at a time. Only a new address can add a speaker to the queue."""

    def __init__(self, seats: Sequence[str], invoke: Callable[[str, str], str]):
        self.seats = tuple(normalize_seat_handle(s) for s in seats)
        if len(set(self.seats)) != len(seats) or {"user", "all"}.intersection(self.seats) or not self.seats:
            raise RoutingError("invalid_seats")
        self.invoke = invoke
        self.messages: list[dict[str, str]] = []

    def send(self, text: str, limit: int = 4) -> str:
        text = redact_text(text)
        pending = list(recipients("user", text, self.seats))
        self.messages.append({"author": "user", "text": text})
        while pending:
            if len(pending) > limit:
                return "limit"
            author = pending.pop(0)
            prompt = instruction(author, self.seats) + "\n" + transcript(self.messages)
            reply = redact_text(self.invoke(author, prompt))
            limit -= 1
            self.messages.append({"author": author, "text": reply})
            try:
                targets = recipients(author, reply, self.seats)
            except RoutingError:
                return "invalid_target"
            for target in targets:
                if target != "user" and target not in pending:
                    pending.append(target)
        return "idle"
