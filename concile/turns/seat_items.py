"""Storage model of a seat-run (plan 4A, Anhang B.4): status part in `runs`, streamed items in `seat_items`.

A seat state as every reader sees it (`run["seat_states"][handle]`) is composed of two stored parts:

* the **status part** in `runs.seat_states_json[handle]`: status, provider/label/model/effort/access mode,
  transport, thread/turn ids, `event_id`, error, duration, usage/cost, `updated_at` and the other small
  markers (`provider_send`, `outcome_unknown`, `queued_note_mode`, ...). It is rewritten on status
  transitions only, never for a streamed delta.
* the **items** in the `seat_items` table (migration 005), one row per (run, seat, kind): `partial_text`
  (kind `text`), `partial_thinking` (`reasoning`) and the `activity` line (`activity`). The text item
  also carries the partial checkpoint pointer (`partial_event_id`, `checkpoint_seq`): the `system_note`
  event that persisted the seat's partial answer or terminal notice, on which crash recovery and
  `finish_run` deduplicate. `snapshot_seq` is the item's snapshot version; an upsert never replaces a
  newer snapshot (last snapshot wins).

A missing item row reads as an empty item, so empty items need no row. `compose_seat_states` is the one
read path for every run; `split_seat_state` is its inverse (also used by migration 005).

Stored values are written as given: callers redact (`redact_nested`/`redact_text`) before, outside the
write transaction. Stdlib-only leaf module: migration 005 imports it while `db_schema` is initializing.

The seat states of a settled (terminal) run never change again: every seat-state write is guarded by
`status = 'running'` in its own transaction. `SettledSeatStates` therefore caches their composition.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from collections import OrderedDict
from typing import Any, Dict, Hashable, Iterable, List, NamedTuple, Optional, Tuple

# Seat-state field -> item kind. The order is the order of the composed fields.
ITEM_FIELDS: Tuple[Tuple[str, str], ...] = (
    ("partial_text", "text"),
    ("partial_thinking", "reasoning"),
    ("activity", "activity"),
)
FIELD_KIND: Dict[str, str] = dict(ITEM_FIELDS)
ITEM_KINDS: Tuple[str, ...] = tuple(kind for _, kind in ITEM_FIELDS)
# Partial checkpoint pointer of a seat, stored on its `text` item.
CHECKPOINT_FIELDS: Tuple[str, str] = ("partial_event_id", "checkpoint_seq")
CHECKPOINT_KIND = "text"
# Seat-state keys that live in `seat_items`, never in `runs.seat_states_json`.
ITEM_STATE_KEYS = frozenset(FIELD_KIND) | frozenset(CHECKPOINT_FIELDS)

_IN_CHUNK = 500  # bound parameters per `IN (...)` lookup
_SELECT_ITEMS = ("SELECT run_id, seat_handle, kind, content, partial_event_id, checkpoint_seq, snapshot_seq, updated_at "
                 "FROM seat_items WHERE run_id ")


class SeatItem(NamedTuple):
    content: str = ""
    partial_event_id: str = ""
    checkpoint_seq: int = 0
    snapshot_seq: int = 0
    updated_at: float = 0.0

    def same_payload(self, other: "SeatItem") -> bool:
        return (self.content, self.partial_event_id, self.checkpoint_seq) == (
            other.content, other.partial_event_id, other.checkpoint_seq)


EMPTY_ITEM = SeatItem()
_EMPTY_ITEM_FIELDS: Dict[str, str] = {field: "" for field, _ in ITEM_FIELDS}


def _text(value: Any) -> str:
    if value is None:
        return ""
    return value if isinstance(value, str) else str(value)


def _int(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def split_seat_state(state: Dict[str, Any]) -> Tuple[Dict[str, Any], Dict[str, SeatItem]]:
    """Split one composed seat state into its status part and its non-empty items (by kind)."""
    status = {key: value for key, value in state.items() if key not in ITEM_STATE_KEYS}
    items: Dict[str, SeatItem] = {}
    for field, kind in ITEM_FIELDS:
        content = _text(state.get(field))
        peid = _text(state.get("partial_event_id")) if kind == CHECKPOINT_KIND else ""
        cseq = _int(state.get("checkpoint_seq")) if kind == CHECKPOINT_KIND else 0
        if content or peid:
            items[kind] = SeatItem(content, peid, cseq if peid else 0)
    return status, items


def split_seat_states(states: Dict[str, Any]) -> Tuple[Dict[str, Any], Dict[str, Dict[str, SeatItem]]]:
    """`split_seat_state` for every seat; non-dict seat values stay in the status part unchanged."""
    status: Dict[str, Any] = {}
    items: Dict[str, Dict[str, SeatItem]] = {}
    for handle, state in states.items():
        if isinstance(state, dict):
            status[handle], seat_items = split_seat_state(state)
            if seat_items:
                items[handle] = seat_items
        else:
            status[handle] = state
    return status, items


def compose_seat_state(status: Dict[str, Any], items: Optional[Dict[str, SeatItem]]) -> Dict[str, Any]:
    """The seat state readers see: status part plus every item field (empty without a row)."""
    state = dict(status)
    if not items:
        state.update(_EMPTY_ITEM_FIELDS)
        return state
    latest = 0.0
    for field, kind in ITEM_FIELDS:
        item = items.get(kind, EMPTY_ITEM)
        state[field] = item.content
        latest = max(latest, item.updated_at)
        if kind == CHECKPOINT_KIND and item.partial_event_id:
            state["partial_event_id"] = item.partial_event_id
            state["checkpoint_seq"] = item.checkpoint_seq
    if latest and isinstance(state.get("updated_at"), (int, float)) and latest > state["updated_at"]:
        state["updated_at"] = latest
    return state


def compose_seat_states(status_states: Any, items: Optional[Dict[str, Dict[str, SeatItem]]]) -> Any:
    if not isinstance(status_states, dict):
        return status_states
    items = items or {}
    return {
        handle: compose_seat_state(status, items.get(handle)) if isinstance(status, dict) else status
        for handle, status in status_states.items()
    }


def load_seat_items(conn: sqlite3.Connection, run_ids: Iterable[str]) -> Dict[str, Dict[str, Dict[str, SeatItem]]]:
    """`{run_id: {seat_handle: {kind: SeatItem}}}` for the given runs (one indexed lookup per 500 ids)."""
    ids = list(dict.fromkeys(str(rid) for rid in run_ids if rid))
    out: Dict[str, Dict[str, Dict[str, SeatItem]]] = {}
    cur = conn.cursor()
    cur.row_factory = None  # plain tuples: this is the hot read path of every run projection
    for start in range(0, len(ids), _IN_CHUNK):
        chunk = ids[start:start + _IN_CHUNK]
        cur.execute(_SELECT_ITEMS + ("= ?" if len(chunk) == 1 else f"IN ({','.join('?' * len(chunk))})"), chunk)
        # The columns are NOT NULL and typed by their affinity, so the values need no conversion.
        for run_id, handle, kind, content, peid, cseq, sseq, updated in cur:
            out.setdefault(run_id, {}).setdefault(handle, {})[kind] = SeatItem(content, peid, cseq, sseq, updated)
    return out


def load_run_seat_states(conn: sqlite3.Connection, run_id: str, seat_states_json: str) -> Dict[str, Any]:
    """Composed seat states of one run from its stored status JSON (unparsable/non-dict JSON reads as `{}`)."""
    return compose_seat_states(parse_status_states(seat_states_json), load_seat_items(conn, [run_id]).get(run_id))


def parse_status_states(seat_states_json: str) -> Dict[str, Any]:
    """The stored status parts of a run (unparsable/non-dict JSON reads as `{}`)."""
    try:
        status = json.loads(seat_states_json or "{}")
    except (TypeError, ValueError):
        return {}
    return status if isinstance(status, dict) else {}


def write_status_states(conn: sqlite3.Connection, run_id: str, stored_json: str, *, only_running: bool = True) -> bool:
    """Replace the run's status parts (`stored_json` = redacted JSON of `split_seat_states(...)[0]`).

    Returns whether the run row was updated (False: unknown run, or not running with `only_running`).
    """
    cur = conn.execute(
        "UPDATE runs SET seat_states_json = ? WHERE run_id = ?" + (" AND status = 'running'" if only_running else ""),
        (stored_json, run_id),
    )
    return cur.rowcount > 0


_UPSERT_ITEM = """
INSERT INTO seat_items (run_id, seat_handle, kind, content, partial_event_id, checkpoint_seq,
                        snapshot_seq, created_at, updated_at)
VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT(run_id, seat_handle, kind) DO UPDATE SET
    content = excluded.content,
    partial_event_id = excluded.partial_event_id,
    checkpoint_seq = excluded.checkpoint_seq,
    snapshot_seq = excluded.snapshot_seq,
    updated_at = excluded.updated_at
WHERE excluded.snapshot_seq >= seat_items.snapshot_seq
"""

_UPSERT_CHECKPOINT = """
INSERT INTO seat_items (run_id, seat_handle, kind, content, partial_event_id, checkpoint_seq,
                        snapshot_seq, created_at, updated_at)
VALUES (?, ?, 'text', '', ?, ?, ?, ?, ?)
ON CONFLICT(run_id, seat_handle, kind) DO UPDATE SET
    partial_event_id = excluded.partial_event_id,
    checkpoint_seq = excluded.checkpoint_seq,
    snapshot_seq = max(seat_items.snapshot_seq, excluded.snapshot_seq),
    updated_at = excluded.updated_at
"""


def upsert_items(conn: sqlite3.Connection, run_id: str, items: Iterable[Tuple[str, str, SeatItem]],
                 *, snapshot_seq: int, now: float) -> int:
    """Upsert `(seat_handle, kind, item)` snapshots (`item.content` already redacted); returns the count."""
    rows: List[Tuple[Any, ...]] = [
        (run_id, handle, kind, item.content, item.partial_event_id if kind == CHECKPOINT_KIND else "",
         item.checkpoint_seq if kind == CHECKPOINT_KIND and item.partial_event_id else 0, int(snapshot_seq), now, now)
        for handle, kind, item in items
    ]
    if rows:
        conn.executemany(_UPSERT_ITEM, rows)
    return len(rows)


def upsert_checkpoint(conn: sqlite3.Connection, run_id: str, seat_handle: str, partial_event_id: str,
                      checkpoint_seq: int, *, snapshot_seq: int, now: float) -> None:
    """Set the seat's checkpoint pointer without rewriting its stored text."""
    conn.execute(_UPSERT_CHECKPOINT, (run_id, seat_handle, partial_event_id, int(checkpoint_seq),
                                      int(snapshot_seq), now, now))


def _content_chars(states: Dict[str, Any]) -> int:
    return sum(len(st.get(field) or "") for st in states.values() if isinstance(st, dict) for field, _ in ITEM_FIELDS
               if isinstance(st.get(field), str))


class SettledSeatStates:
    """Bounded LRU of the composed seat states of settled runs (they are immutable once a run is terminal).

    Keyed by run id plus a caller-supplied `stamp` (the row's `created_at`/`completed_at`), so a reused run
    id never hits a stale entry. Holds at most `max_runs` runs and `max_chars` item characters; `get`
    returns per-seat copies.
    """

    def __init__(self, *, max_runs: int = 512, max_chars: int = 4_000_000) -> None:
        self._lock = threading.Lock()
        self._entries: "OrderedDict[str, Tuple[Hashable, str, Dict[str, Any], int]]" = OrderedDict()
        self._chars = 0
        self._max_runs = max_runs
        self._max_chars = max_chars

    def get(self, run_id: str, stamp: Hashable) -> Optional[Dict[str, Any]]:
        with self._lock:
            entry = self._entries.get(run_id)
            if entry is None or entry[0] != stamp:
                return None
            self._entries.move_to_end(run_id)
            states = entry[2]
        return {h: dict(st) if isinstance(st, dict) else st for h, st in states.items()}

    def put(self, run_id: str, stamp: Hashable, room_id: str, states: Dict[str, Any]) -> None:
        stored = {h: dict(st) if isinstance(st, dict) else st for h, st in states.items()}
        chars = _content_chars(stored)
        if chars > self._max_chars:
            return
        with self._lock:
            old = self._entries.pop(run_id, None)
            if old is not None:
                self._chars -= old[3]
            self._entries[run_id] = (stamp, room_id, stored, chars)
            self._chars += chars
            while self._entries and (len(self._entries) > self._max_runs or self._chars > self._max_chars):
                _, evicted = self._entries.popitem(last=False)
                self._chars -= evicted[3]

    def discard_room(self, room_id: str) -> None:
        with self._lock:
            for run_id in [rid for rid, entry in self._entries.items() if entry[1] == room_id]:
                self._chars -= self._entries.pop(run_id)[3]
