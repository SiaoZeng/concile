"""Isolated, in-memory group chat experiment. No connection to the user's worker or rooms."""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from typing import Callable, Sequence

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from concile.redaction import normalize_seat_handle, redact_text

_ADDRESS = re.compile(r"@([a-zA-Z0-9_.-]+)(?:[:,])?(?=\s|$)[ \t]*")


class RoutingError(ValueError):
    """The address was invalid. Do not turn it into a broadcast."""


def recipients(author: str, text: str, seats: Sequence[str]) -> tuple[str, ...]:
    """Only an exact address at the start can request an agent response."""
    if not text.strip():
        raise RoutingError("empty")
    if author == "user":
        text = text.lstrip()
    if not text.startswith("@"):
        return tuple(seats) if author == "user" else ()
    targets = []
    while text.startswith("@"):
        match = _ADDRESS.match(text)
        if not match:
            raise RoutingError("invalid_target")
        target = match[1].lower()
        if target == author or (target not in seats and target != "user"):
            raise RoutingError("invalid_target")
        if target not in targets:
            targets.append(target)
        text = text[match.end():]
    if not text.strip() or (author != "user" and len(targets) != 1):
        raise RoutingError("invalid_target")
    return tuple(targets)


def instruction(seat: str, seats: Sequence[str]) -> str:
    others = ["@" + h for h in seats if h != seat]
    if not others:
        return f"You are @{seat} talking to @user. Preserve evidence exactly."
    peers = ", ".join(others)
    return (
        f"You are @{seat} in a shared chat with @user and {peers}. Everyone can read the conversation. "
        f"Only the FIRST word of your entire reply can call a peer. Example: {others[0]} Please verify. "
        "Later mentions do nothing. Otherwise reply to the room normally. "
        "Use @user to address the human. Preserve evidence exactly. Never call a peer just to acknowledge."
    )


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
