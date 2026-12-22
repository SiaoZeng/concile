"""Conservative incremental projection for compact polls after one question."""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any, Callable, Dict, Optional

from concile.redaction import redact_nested


@dataclass(frozen=True)
class QuestionBase:
    """One redacted snapshot per server. Never mutate an already delivered snapshot."""

    snapshot: Dict[str, Any]
    token: str
    prefix_hash: Any
    suffix: bytes

    @classmethod
    def seed(cls, log: Any, token: str, raw: Dict[str, Any], safe: Dict[str, Any],
             rooms_json: bytes) -> Optional[QuestionBase]:
        room = safe["room"]
        if (not safe.get("events") or not safe.get("rooms") or safe["rooms"][0] != room
                or room.get("worktree_enabled") or room.get("has_running")
                or any(safe.get(k) for k in ("active_runs", "pending_interactions", "workspace_recovery_interactions",
                                             "worktrees", "goals", "workflows", "attachments"))
                or raw["room"] != room or raw["seat_sessions"] != safe["seat_sessions"]):
            return None
        # A recovery prompt in another room may expire or become relevant after a Git root change.
        if log.has_pending_interactions():
            return None
        # Keep the existing hash protocol byte-for-byte. Split only the first room's timestamp.
        # Serialize the top-level keys preceding updated_at, so a nested key of the
        # same name cannot change which bytes are hashed.
        before = {k: v for k, v in room.items() if k < "updated_at"}
        head = b"[" + json.dumps(before, sort_keys=True, ensure_ascii=False).encode()[:-1] + b', "updated_at": '
        stamp = json.dumps(room["updated_at"]).encode()
        if not rooms_json.startswith(head + stamp):
            return None
        return cls(safe, token, hashlib.sha1(head), rooms_json[len(head) + len(stamp):])

    def advance(self, orch: Any, rid: str, after: int, token: str, prefix: str, known: str,
                compact_snapshot: Callable[[Dict[str, Any], list], None]) -> Optional[QuestionBase]:
        prev = self.snapshot
        if known != prev["state_version"] or known != prefix + self.token or prev["events"][-1]["seq"] != after:
            return None
        old_log, _, old_catalog = self.token.partition(":")
        new_log, _, new_catalog = token.partition(":")
        if old_catalog != new_catalog:
            return None
        event = orch.log.appended_question(rid, old_log, new_log)
        if event is None or event["seq"] <= after:
            return None
        stamp = event["created_at"]
        if (event["kind"] != "question" or event["author_seat"] != "user"
                or event["metadata"].get("reason_code") or stamp <= prev["room"]["updated_at"]):
            return None
        # An increasing timestamp preserves the first position, even in a pinned group.
        room = dict(prev["room"], updated_at=stamp)
        catalog = orch.catalog
        live = catalog.live_room_fields(room, prev["seat_sessions"], prev["locale"])
        if (any(prev[k] != v for k, v in live.items()) or catalog.attachments.list_attachments(rid)
                or catalog.worktrees.list_worktrees(rid, lightweight=True)):
            return None
        events = [event]
        delta = {"events": events}
        compact_snapshot(delta, events)
        digest = self.prefix_hash.copy()
        digest.update(repr(stamp).encode())
        digest.update(self.suffix)
        current = dict(prev, incremental=True, after_seq=after, room=room, rooms=[room, *prev["rooms"][1:]],
                       events=redact_nested(delta["events"]), rooms_hash=digest.hexdigest()[:16])
        return QuestionBase(current, token, self.prefix_hash, self.suffix)
