"""Room export and import as a versioned JSON document (plan task 5A).

**Format** (`format = "concile.room"`, `schema_version = 1`): one JSON object with the keys `format`,
`schema_version`, `concile_version`, `exported_at`, `room` (title, workspace, layout and the room settings),
`seats` (the sanitized seat configurations) and the collections `events`, `runs`, `seat_items`, `goals`,
`goal_attempts`, `interactions` and `workflows`. Records are ordered stably (events by `seq`, the other collections
by creation time, then id; seat items by run, seat and kind) and the document is serialized with sorted keys, so
the same room state always exports to the same bytes apart from `exported_at`.

**Never exported:** provider credentials and instances (seats carry only an instance id), provider session
bindings (`seat_sessions`, external thread/turn/goal/request ids), leases, effects, the request journal,
schedules, attachments, worktree bindings, rewind bases and staged handover workspace payloads. Every string
field (free text, handles, the workspace path, settings) is passed through `redact_text` and every JSON value
through `redact_nested` where the document is built, so the document needs no further egress redaction: the
single-reply export and the base64 chunks (`export_room_chunk`) carry the same bytes. Free text and JSON values are
redacted again on import.

**Import** always creates a new room: every id (room, event, run, round, goal, attempt, interaction, workflow,
and the event `seq`s) gets a fresh value, consistently in the columns and inside the JSON values (exact string
matches and dict keys; `seq`-valued keys are mapped order-preservingly). The document is validated strictly
(exact key sets, types, enumerations, unique ids, references), then written in one transaction (all or nothing).
An imported room is quarantined: it gets no workspace (the document's `workspace_path` is ignored; the user
picks one), the `lean` MCP profile, every seat and the room default are `read-only`, Autopilot is `off`, extra
directories, the primary writer and worktrees are dropped, and live states are settled (a `running` run is
`interrupted`, an open goal `paused`, a reserved/running attempt `interrupted`, a pending interaction
`cancelled`, an active workflow `paused`).

**Limits:** `MAX_DOCUMENT_BYTES` for the UTF-8 document (export and import) and `MAX_RECORDS` per collection.
"""

from __future__ import annotations

import base64
import bisect
import hashlib
import json
import math
import time
import uuid
from dataclasses import dataclass
from typing import Any, Callable, Dict, FrozenSet, List, Mapping, Optional, Sequence, Set, Tuple

from concile import __version__
from concile.context_coverage import remap_receipts
from concile.db_schema import (
    MAX_AUTO_MAX_ROUNDS,
    MAX_EVENT_CHARS,
    MIN_AUTO_MAX_ROUNDS,
    VALID_ACCESS_MODES,
    VALID_AUTO_MODES,
    VALID_LAYOUTS,
    VALID_MCP_PROFILES,
    sanitize_seat_configs,
)
from concile.i18n import t
from concile.ledger_common import (
    TERMINAL_GOAL_STATUSES,
    TERMINAL_WORKFLOW_STATUSES,
    VALID_ATTEMPT_STATUSES,
    VALID_GOAL_STATUSES,
    VALID_INTERACTION_STATUSES,
    VALID_RUN_STATUSES,
    VALID_WORKFLOW_STATUSES,
)
from concile.log import get_logger
from concile.event_log_rooms import RoomNotFoundError
from concile.redaction import (
    VALID_EVENT_KINDS,
    normalize_seat_handle,
    redact_nested,
    redact_text,
    validate_id,
)
from concile.turns.effects import check_room_barrier_locked

logger = get_logger(__name__)

FORMAT = "concile.room"
SCHEMA_VERSION = 1
MAX_DOCUMENT_BYTES = 8 * 1024 * 1024
# Chunked export (`export_room_chunk`): a chunk is sent base64 (4/3 of its bytes), so the largest chunk plus its
# envelope stays well below the 1 MiB cap Antigravity puts on an app tool result.
MIN_CHUNK_BYTES = 64 * 1024
MAX_CHUNK_BYTES = 512 * 1024
MAX_SEATS = 64
MAX_SEAT_VALUE_CHARS = 256
MAX_RECORDS: Dict[str, int] = {
    "events": 50_000, "runs": 20_000, "seat_items": 100_000, "goals": 5_000, "goal_attempts": 50_000,
    "interactions": 20_000, "workflows": 2_000,
}
MAX_TITLE_CHARS = 160
MAX_TEXT_CHARS = MAX_EVENT_CHARS

# Keys of JSON values that hold event `seq`s (mapped order-preservingly on import).
_SEQ_KEYS: FrozenSet[str] = frozenset({
    "seq", "target_seq", "latest_seq", "max_seq", "after_seq", "cold_start_floor_seq", "parent_event_seq",
    "projected_seqs", "delivered_seqs", "delivered_ack_seqs",
})
_NEW_ID_HEX = {"room": 8, "round": 8}
_ID_PREFIX = {"room": "room", "event": "evt", "run": "run", "round": "rnd", "goal": "goal", "attempt": "att",
              "interaction": "int", "workflow": "wf"}
_ENUMS: Dict[str, FrozenSet[str]] = {
    "event_kind": frozenset(VALID_EVENT_KINDS), "run": VALID_RUN_STATUSES, "goal": VALID_GOAL_STATUSES,
    "attempt": VALID_ATTEMPT_STATUSES, "interaction": VALID_INTERACTION_STATUSES,
    "workflow": VALID_WORKFLOW_STATUSES, "item_kind": frozenset({"text", "reasoning", "activity"}),
}


class RoomDocumentError(ValueError):
    """An import document (or an export) the limits or the validator refused; the message is localized."""


# ---------------------------------------------------------------------- collection specs

# A field: (document key, column, kind). Kinds: `id:<ns>` (the record's id), `ref:<ns>` (must name a record of
# the document), `soft:<ns>` (mapped when it names one, else ''), `round`, `seq`, `text` (redacted free text),
# `str`, `handle`, `enum:<name>`, `bool`, `int`, `int?`, `num`, `num?`, `json:object`, `json:list`.
Field = Tuple[str, str, str]


@dataclass(frozen=True)
class Collection:
    name: str
    table: str
    where: str  # selects the room's rows; `?` is the room id
    order: str
    fields: Tuple[Field, ...]

    @property
    def has_room_column(self) -> bool:
        return self.where == "room_id = ?"


_TIMES: Tuple[Field, ...] = (("created_at", "created_at", "num"), ("updated_at", "updated_at", "num"))
COLLECTIONS: Tuple[Collection, ...] = (
    Collection("events", "events", "room_id = ?", "seq", (
        ("event_id", "event_id", "id:event"), ("seq", "seq", "seq"), ("round_id", "round_id", "round"),
        ("author_seat", "author_seat", "handle"), ("kind", "kind", "enum:event_kind"),
        ("target_seats", "target_seats_json", "json:list"), ("content", "content", "text"),
        ("metadata", "metadata_json", "json:object"), ("created_at", "created_at", "num"))),
    Collection("runs", "runs", "room_id = ?", "created_at, run_id", (
        ("run_id", "run_id", "id:run"), ("round_id", "round_id", "round"), ("mode", "mode", "str"),
        ("status", "status", "enum:run"), ("prompt_preview", "prompt_preview", "text"),
        ("seat_states", "seat_states_json", "json:object"), ("dissent", "dissent_json", "json:object"),
        ("created_at", "created_at", "num"), ("completed_at", "completed_at", "num?"),
        ("attempt_id", "attempt_id", "soft:attempt"), ("goal_id", "goal_id", "soft:goal"))),
    Collection("seat_items", "seat_items",
               "run_id IN (SELECT run_id FROM runs WHERE room_id = ?)", "created_at, run_id, seat_handle, kind", (
        ("run_id", "run_id", "ref:run"), ("seat_handle", "seat_handle", "handle"),
        ("kind", "kind", "enum:item_kind"), ("content", "content", "text"),
        ("partial_event_id", "partial_event_id", "soft:event"), ("checkpoint_seq", "checkpoint_seq", "int"),
        ("snapshot_seq", "snapshot_seq", "int")) + _TIMES),
    Collection("goals", "goals", "room_id = ?", "created_at, goal_id", (
        ("goal_id", "goal_id", "id:goal"), ("seat_handle", "seat_handle", "handle"), ("provider", "provider", "str"),
        ("revision", "revision", "int"), ("objective", "objective", "text"),
        ("acceptance_criteria", "acceptance_criteria", "text"), ("status", "status", "enum:goal"),
        ("budget_tokens", "budget_tokens", "int?"), ("budget_usd", "budget_usd", "num?"),
        ("budget_seconds", "budget_seconds", "int?"), ("used_tokens", "used_tokens", "int"),
        ("used_usd", "used_usd", "num"), ("used_seconds", "used_seconds", "int"),
        ("checkpoint", "checkpoint_json", "json:object"), ("last_reconcile", "last_reconcile_json", "json:object"),
        ("completed_at", "completed_at", "num?"), ("objective_sha256", "objective_sha256", "str")) + _TIMES),
    Collection("goal_attempts", "goal_attempts",
               "goal_id IN (SELECT goal_id FROM goals WHERE room_id = ?)", "started_at, attempt_id", (
        ("attempt_id", "attempt_id", "id:attempt"), ("goal_id", "goal_id", "ref:goal"),
        ("run_id", "run_id", "soft:run"), ("seat_handle", "seat_handle", "handle"),
        ("status", "status", "enum:attempt"), ("interrupt_reason", "interrupt_reason", "text"),
        ("workspace_anchor_before", "workspace_anchor_before_json", "json:object"),
        ("workspace_anchor_after", "workspace_anchor_after_json", "json:object"),
        ("external_effects", "external_effects_json", "json:object"),
        ("partial_event_id", "partial_event_id", "soft:event"), ("tokens_delta", "tokens_delta", "int"),
        ("cost_usd_delta", "cost_usd_delta", "num"), ("duration_ms", "duration_ms", "int"),
        ("started_at", "started_at", "num"), ("ended_at", "ended_at", "num?"))),
    Collection("interactions", "pending_interactions", "room_id = ?", "created_at, interaction_id", (
        ("interaction_id", "interaction_id", "id:interaction"), ("run_id", "run_id", "soft:run"),
        ("goal_id", "goal_id", "soft:goal"), ("seat_handle", "seat_handle", "handle"), ("kind", "kind", "str"),
        ("payload", "payload_json", "json:object"), ("scope", "scope_json", "json:object"),
        ("status", "status", "enum:interaction"), ("response", "response_json", "json:object"),
        ("created_at", "created_at", "num"), ("resolved_at", "resolved_at", "num?"),
        ("expires_at", "expires_at", "num?"))),
    Collection("workflows", "workflows", "room_id = ?", "created_at, workflow_id", (
        ("workflow_id", "workflow_id", "id:workflow"), ("kind", "kind", "str"), ("objective", "objective", "text"),
        ("acceptance_criteria", "acceptance_criteria", "text"), ("status", "status", "enum:workflow"),
        ("current_step_index", "current_step_index", "int"), ("steps", "steps_json", "json:list"),
        ("artifacts", "artifacts_json", "json:object"), ("verifier_seat", "verifier_seat", "str"),
        ("verifier_budget", "verifier_budget_json", "json:object"),
        ("verifier_result", "verifier_result_json", "json:object"), ("builder_seat", "builder_seat", "str"),
        ("revision", "revision", "int"), ("driver_run_id", "driver_run_id", "soft:run")) + _TIMES),
)
_ROOM_FIELDS: Tuple[Field, ...] = (
    ("source_room_id", "room_id", "id:room"), ("title", "title", "text"),
    ("workspace_path", "workspace_path", "str"), ("layout", "layout", "str"),
    ("default_access_mode", "default_access_mode", "str"), ("serial_writers", "serial_writers", "bool"),
    ("mcp_profile", "mcp_profile", "str"), ("auto_mode", "auto_mode", "str"),
    ("auto_max_rounds", "auto_max_rounds", "int"), ("auto_compact", "auto_compact", "bool"),
    ("extra_dirs", "extra_dirs_json", "json:list"), ("primary_writer", "primary_writer", "str"),
) + _TIMES
TOP_LEVEL_KEYS: FrozenSet[str] = frozenset(
    {"format", "schema_version", "concile_version", "exported_at", "room", "seats"} | {c.name for c in COLLECTIONS})


# ---------------------------------------------------------------------- export


def _export_value(kind: str, value: Any) -> Any:
    if kind.startswith("json:"):
        try:
            parsed = json.loads(value) if isinstance(value, str) and value else ([] if kind == "json:list" else {})
        except ValueError:
            logger.debug("export: unreadable JSON column replaced by its empty value", exc_info=True)
            parsed = [] if kind == "json:list" else {}
        return redact_nested(parsed)
    if kind == "text":
        return redact_text(str(value or ""))
    if kind == "bool":
        return bool(value)
    # Every other string (ids, handles, enums, the workspace path, settings) is redacted as well: the document
    # leaves the process without egress redaction (`pre_redacted`), so nothing in it may carry a secret.
    return redact_text(value) if isinstance(value, str) else value


def _export_rows(conn: Any, coll_fields: Sequence[Field], table: str, where: str, order: str,
                 room_id: str) -> List[Dict[str, Any]]:
    columns = ", ".join(column for _, column, _ in coll_fields)
    rows = conn.execute(f"SELECT {columns} FROM {table} WHERE {where} ORDER BY {order}", (room_id,)).fetchall()
    return [{key: _export_value(kind, row[i]) for i, (key, _, kind) in enumerate(coll_fields)} for row in rows]


def export_room(log: Any, room_id: str, *, locale: Optional[str] = None,
                exported_at: Optional[float] = None, include_history: bool = True) -> Tuple[str, Dict[str, int]]:
    """The room's export document (UTF-8 JSON text) and its record counts, read in one snapshot.

    `exported_at` pins the document's timestamp (default: now), so equal room states export to equal bytes.
    With `include_history=False`, exports a reusable team template (room settings and seats, empty collections,
    and no local workspace/extra-directory paths) that imports through the same quarantined `import_room` path.
    Raises `RoomDeletionRejected` for a room under its barrier and `RoomDocumentError` beyond the limits.
    """
    with log._read() as conn:
        conn.execute("BEGIN")
        check_room_barrier_locked(conn, room_id, locale)
        rooms = _export_rows(conn, _ROOM_FIELDS, "rooms", "room_id = ?", "room_id", room_id)
        if not rooms:
            raise RoomNotFoundError(t("room.not_found", locale, room=room_id))
        seats_raw = conn.execute("SELECT seat_configs_json FROM rooms WHERE room_id = ?", (room_id,)).fetchone()[0]
        collections = {
            c.name: (_export_rows(conn, c.fields, c.table, c.where, c.order, room_id) if include_history else [])
            for c in COLLECTIONS
        }
        conn.execute("COMMIT")
    room = rooms[0]
    if not include_history:
        room = {**room, "workspace_path": "", "extra_dirs": [], "primary_writer": ""}
    seats = sanitize_seat_configs(json.loads(seats_raw or "[]") or [])
    for name, records in collections.items():
        if len(records) > MAX_RECORDS[name]:
            raise RoomDocumentError(t("room_io.too_many", locale, path=name, limit=MAX_RECORDS[name]))
    doc = {"format": FORMAT, "schema_version": SCHEMA_VERSION, "concile_version": __version__,
           "exported_at": time.time() if exported_at is None else float(exported_at), "room": room, "seats": redact_nested(seats), **collections}
    text = json.dumps(doc, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    size = len(text.encode("utf-8"))
    if size > MAX_DOCUMENT_BYTES:
        raise RoomDocumentError(t("room_io.too_large", locale, limit=MAX_DOCUMENT_BYTES))
    counts = {name: len(records) for name, records in collections.items()}
    counts["bytes"] = size
    return text, counts


def export_room_chunk(log: Any, room_id: str, *, byte_offset: int = 0, chunk_bytes: int = MAX_CHUNK_BYTES,
                      exported_at: Optional[float] = None, locale: Optional[str] = None,
                      include_history: bool = True) -> Dict[str, Any]:
    """One byte range of the room's export document, for clients whose tool results are size-capped.

    The document is exported with `exported_at` (now for the first chunk), so a client that passes the first
    reply's `exported_at` back gets slices of one and the same document as long as the room is unchanged; each
    reply carries the whole document's `total_bytes` and `sha256`, so the client detects a room that changed
    between two chunks (another hash) and verifies the assembled bytes. The chunk is the base64 of
    `document[byte_offset:byte_offset + chunk_bytes]` (UTF-8 bytes; a slice may split a character, the client
    joins bytes, not text). Raises `RoomDocumentError` for an offset beyond the end.
    """
    chunk_bytes = max(MIN_CHUNK_BYTES, min(int(chunk_bytes), MAX_CHUNK_BYTES))
    stamp = time.time() if exported_at is None else float(exported_at)
    text, counts = export_room(log, room_id, locale=locale, exported_at=stamp, include_history=include_history)
    raw = text.encode("utf-8")
    total = len(raw)
    start = int(byte_offset)
    if start < 0 or start >= total:
        raise RoomDocumentError(t("room_io.chunk_offset", locale, offset=start, total=total))
    part = raw[start:start + chunk_bytes]
    end = start + len(part)
    return {
        "exported_at": stamp, "byte_offset": start, "chunk_length": len(part), "total_bytes": total,
        "sha256": hashlib.sha256(raw).hexdigest(), "chunk_base64": base64.b64encode(part).decode("ascii"),
        "next_offset": end if end < total else None, "counts": counts,
    }


# ---------------------------------------------------------------------- import: validation


def _fail(key: str, **params: Any) -> RoomDocumentError:
    return RoomDocumentError(t(key, **params))


def _is_id(value: str) -> bool:
    try:
        return validate_id(value, "id") == value
    except ValueError:
        return False


def _refuse_constant(name: str) -> Any:
    raise ValueError(f"non-finite number {name}")


def _check_value(kind: str, value: Any, path: str) -> Any:
    """`value` checked against the field kind (no coercion); returns it."""
    base = kind.split(":", 1)[0]
    optional = kind.endswith("?")
    if value is None and optional:
        return None
    is_int = isinstance(value, int) and not isinstance(value, bool)
    if base == "bool":
        ok = isinstance(value, bool)
    elif base in ("int", "int?", "seq"):
        ok = is_int and (base != "seq" or value > 0) and (base == "seq" or abs(value) < 2 ** 62)
    elif base in ("num", "num?"):
        ok = (is_int or isinstance(value, float)) and math.isfinite(value)
    elif base == "json":
        ok = isinstance(value, list if kind == "json:list" else dict)
    elif base in ("id", "ref", "soft", "round"):
        ok = isinstance(value, str) and ((value == "" and base != "id") or _is_id(value))
    elif base == "text":
        ok = isinstance(value, str)  # The whole document already passed MAX_DOCUMENT_BYTES.
    else:  # str, handle, enum
        ok = isinstance(value, str) and len(value) <= MAX_TEXT_CHARS
        if ok and base == "enum":
            ok = value in _ENUMS[kind.split(":", 1)[1]]
    if not ok:
        raise _fail("room_io.field_value", path=path)
    return value


def _check_record(record: Any, fields: Sequence[Field], path: str) -> Dict[str, Any]:
    if not isinstance(record, dict):
        raise _fail("room_io.field_value", path=path)
    keys = {key for key, _, _ in fields}
    unknown = sorted(str(k) for k in record if k not in keys)
    if unknown:
        raise _fail("room_io.field_unknown", path=f"{path}.{redact_text(unknown[0])[:40]}")
    missing = [key for key, _, _ in fields if key not in record]
    if missing:
        raise _fail("room_io.field_missing", path=f"{path}.{missing[0]}")
    return {key: _check_value(kind, record[key], f"{path}.{key}") for key, _, kind in fields}


def parse_document(text: str) -> Dict[str, Any]:
    """The checked import document from its JSON text; raises `RoomDocumentError`."""
    if not isinstance(text, str) or len(text.encode("utf-8")) > MAX_DOCUMENT_BYTES:
        raise _fail("room_io.too_large", limit=MAX_DOCUMENT_BYTES)
    try:
        doc = json.loads(text, parse_constant=_refuse_constant)
    except (ValueError, RecursionError):
        logger.debug("import: the room document is not valid JSON", exc_info=True)
        raise _fail("room_io.not_json") from None
    if not isinstance(doc, dict) or doc.get("format") != FORMAT:
        raise _fail("room_io.format", format=FORMAT)
    version = doc.get("schema_version")
    if not isinstance(version, int) or isinstance(version, bool) or version != SCHEMA_VERSION:
        raise _fail("room_io.version", version=redact_text(str(version))[:20], supported=SCHEMA_VERSION)
    unknown = sorted(str(k) for k in doc if k not in TOP_LEVEL_KEYS)
    if unknown:
        raise _fail("room_io.field_unknown", path=redact_text(unknown[0])[:40])
    missing = sorted(TOP_LEVEL_KEYS - set(doc))
    if missing:
        raise _fail("room_io.field_missing", path=missing[0])
    out: Dict[str, Any] = {"room": _check_record(doc["room"], _ROOM_FIELDS, "room")}
    out["seats"] = _check_seats(doc["seats"])
    for coll in COLLECTIONS:
        records = doc[coll.name]
        if not isinstance(records, list):
            raise _fail("room_io.field_value", path=coll.name)
        if len(records) > MAX_RECORDS[coll.name]:
            raise _fail("room_io.too_many", path=coll.name, limit=MAX_RECORDS[coll.name])
        out[coll.name] = [_check_record(r, coll.fields, f"{coll.name}[{i}]") for i, r in enumerate(records)]
    _check_room_settings(out["room"])
    _check_identities(out)
    return out


def _check_seats(seats: Any) -> List[Dict[str, Any]]:
    """Seat configurations: flat objects of short strings and booleans. `sanitize_seat_configs` (the canonicalizer
    of every seat write) then keeps only the keys it knows and normalizes provider, instance and access mode."""
    if not isinstance(seats, list):
        raise _fail("room_io.field_value", path="seats")
    if len(seats) > MAX_SEATS:
        raise _fail("room_io.too_many", path="seats", limit=MAX_SEATS)
    for i, seat in enumerate(seats):
        if not isinstance(seat, dict):
            raise _fail("room_io.field_value", path=f"seats[{i}]")
        for key, value in seat.items():
            if not isinstance(value, (str, bool)) or (isinstance(value, str) and len(value) > MAX_SEAT_VALUE_CHARS):
                raise _fail("room_io.field_value", path=f"seats[{i}].{redact_text(str(key))[:40]}")
    return seats


def _check_room_settings(room: Mapping[str, Any]) -> None:
    allowed = {"layout": VALID_LAYOUTS, "default_access_mode": VALID_ACCESS_MODES, "mcp_profile": VALID_MCP_PROFILES,
               "auto_mode": VALID_AUTO_MODES}
    for key, values in allowed.items():
        if room[key] not in values:
            raise _fail("room_io.field_value", path=f"room.{key}")
    if not MIN_AUTO_MAX_ROUNDS <= room["auto_max_rounds"] <= MAX_AUTO_MAX_ROUNDS:
        raise _fail("room_io.field_value", path="room.auto_max_rounds")
    if len(room["title"]) > MAX_TITLE_CHARS or not all(isinstance(d, str) for d in room["extra_dirs"]):
        raise _fail("room_io.field_value", path="room.title" if len(room["title"]) > MAX_TITLE_CHARS
                    else "room.extra_dirs")


def _check_identities(doc: Mapping[str, Any]) -> None:
    """Unique ids and `seq`s per namespace, and every strict reference names a record of the document."""
    seen: Dict[str, Set[Any]] = {}
    for coll in COLLECTIONS:
        for i, record in enumerate(doc[coll.name]):
            for key, _, kind in coll.fields:
                if kind.startswith("id:") or kind == "seq":
                    bucket = seen.setdefault(kind, set())
                    if record[key] in bucket:
                        raise _fail("room_io.duplicate_id", path=f"{coll.name}[{i}].{key}")
                    bucket.add(record[key])
    for coll in COLLECTIONS:
        for i, record in enumerate(doc[coll.name]):
            for key, _, kind in coll.fields:
                if kind.startswith("ref:") and record[key] not in seen.get("id:" + kind[4:], set()):
                    raise _fail("room_io.reference", path=f"{coll.name}[{i}].{key}")


# ---------------------------------------------------------------------- import: id mapping and rows


class _IdMap:
    """Old -> new ids (all namespaces; ids are unique random tokens) and the order-preserving `seq` map."""

    def __init__(self, doc: Mapping[str, Any], next_seq: int) -> None:
        self.ids: Dict[str, str] = {}
        self.known: Dict[str, Set[str]] = {}
        self._add("room", doc["room"]["source_room_id"])
        for coll in COLLECTIONS:
            for record in doc[coll.name]:
                for key, _, kind in coll.fields:
                    if kind.startswith("id:") or (kind == "round" and record[key]):
                        self._add("round" if kind == "round" else kind[3:], record[key])
        self.old_seqs = sorted(record["seq"] for record in doc["events"])
        self.new_seqs = [next_seq + i for i in range(len(self.old_seqs))]
        self.seqs = dict(zip(self.old_seqs, self.new_seqs))
        self.room_id = self.ids[doc["room"]["source_room_id"]]

    def _add(self, namespace: str, old: str) -> None:
        self.known.setdefault(namespace, set()).add(old)
        if old not in self.ids:
            self.ids[old] = f"{_ID_PREFIX[namespace]}_{uuid.uuid4().hex[:_NEW_ID_HEX.get(namespace, 10)]}"

    def seq(self, value: int) -> int:
        if value <= 0 or not self.old_seqs:
            return value
        index = bisect.bisect_right(self.old_seqs, value) - 1
        return self.new_seqs[index] if index >= 0 else self.new_seqs[0] - 1

    def ref(self, namespace: str, old: str) -> str:
        return self.ids[old] if old in self.known.get(namespace, ()) else ""

    def remap(self, value: Any, key: str = "") -> Any:
        """A JSON value with every id string and dict key mapped, and `seq`-valued keys mapped by order."""
        if isinstance(value, dict):
            # Generic cursor remapping rounds down to the nearest event. Source receipts require
            # an exact match, including when an older export had references outside the room.
            receipts = remap_receipts(value, self.seqs)
            mapped = {self.ids.get(k, k): self.remap(v, k) for k, v in value.items() if k not in receipts}
            return {**mapped, **receipts}
        if isinstance(value, list):
            return [self.remap(v, key) for v in value]
        if isinstance(value, str):
            return self.ids.get(value, value)
        if key in _SEQ_KEYS and isinstance(value, int) and not isinstance(value, bool):
            return self.seq(value)
        return value


def _settle(name: str, row: Dict[str, Any], now: float) -> None:
    """Live states of the source installation become resting states (nothing resumes on its own after import)."""
    status = row.get("status")
    if name == "runs" and status == "running":
        row["status"], row["completed_at"] = "interrupted", row["completed_at"] or now
    elif name == "goals" and status not in TERMINAL_GOAL_STATUSES and status != "paused":
        row["status"] = "paused"
    elif name == "goal_attempts" and status in ("reserved", "running"):
        row["status"], row["ended_at"] = "interrupted", row["ended_at"] or now
        row["interrupt_reason"] = row["interrupt_reason"] or "imported"
    elif name == "interactions" and status == "pending":
        row["status"], row["resolved_at"] = "cancelled", now
    elif name == "workflows" and status not in TERMINAL_WORKFLOW_STATUSES | {"created", "paused", "failed", "rejected"}:
        row["status"] = "paused"


def _import_value(kind: str, value: Any, ids: _IdMap) -> Any:
    if kind.startswith("id:"):
        return ids.ids[value]
    if kind.startswith(("ref:", "soft:")):
        return ids.ref(kind.split(":", 1)[1], value)
    if kind == "round":
        return ids.ids.get(value, "") if value else ""
    if kind == "seq":
        return ids.seqs[value]
    if kind == "handle":
        return normalize_seat_handle(value)
    if kind == "text":
        return redact_text(value)
    if kind.startswith("json:"):
        return json.dumps(redact_nested(ids.remap(value)), ensure_ascii=False)
    return value


def _rows(coll: Collection, records: Sequence[Dict[str, Any]], ids: _IdMap,
          now: float) -> Tuple[str, List[Tuple[Any, ...]]]:
    columns = [column for _, column, _ in coll.fields]
    extra: List[str] = ["room_id"] if coll.has_room_column else []
    rows: List[Tuple[Any, ...]] = []
    for record in records:
        row = {column: _import_value(kind, record[key], ids) for key, column, kind in coll.fields}
        _settle(coll.name, row, now)
        rows.append(tuple(row[c] for c in columns) + ((ids.room_id,) if extra else ()))
    names = columns + extra
    sql = f"INSERT INTO {coll.table} ({', '.join(names)}) VALUES ({', '.join('?' for _ in names)})"
    return sql, rows


def _room_row(room: Mapping[str, Any], seats_raw: Sequence[Dict[str, Any]], ids: _IdMap,
              now: float) -> Tuple[Any, ...]:
    seats = [dict(seat, access_mode="read-only") for seat in sanitize_seat_configs(redact_nested(list(seats_raw)))]
    active = [seat["handle"] for seat in seats if seat.get("enabled")]
    return (ids.room_id, redact_text(room["title"]).strip()[:MAX_TITLE_CHARS] or ids.room_id, json.dumps(active),
            json.dumps(seats, ensure_ascii=False), room["layout"], 1 if room["serial_writers"] else 0,
            int(room["auto_max_rounds"]), 1 if room["auto_compact"] else 0, room["created_at"], now)


# The quarantined settings are literals: an imported room never takes its workspace (a directory the document
# names, e.g. the home directory), its MCP profile, access modes, Autopilot, extra directories, primary writer or
# worktrees from the untrusted document.
_ROOM_INSERT = (
    "INSERT INTO rooms (room_id, title, active_seats_json, seat_configs_json, layout, serial_writers, "
    "auto_max_rounds, auto_compact, created_at, updated_at, workspace_path, mcp_profile, default_access_mode, "
    "auto_mode, extra_dirs_json, primary_writer, worktree_enabled) "
    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '', 'lean', 'read-only', 'off', '[]', '', 0)"
)


def _next_seq(conn: Any) -> int:
    row = conn.execute("SELECT MAX(COALESCE((SELECT seq FROM sqlite_sequence WHERE name = 'events'), 0), "
                       "COALESCE((SELECT MAX(seq) FROM events), 0))").fetchone()
    return int(row[0]) + 1


def import_room(log: Any, text: str, *, on_inserted: Optional[Callable[[str], None]] = None) -> Dict[str, Any]:
    """Validate the document `text` and create it as a NEW room in one transaction; the new room id and counts.

    Raises `RoomDocumentError` (nothing written) for an invalid, oversized or foreign-version document.
    `on_inserted` (tests) runs inside the transaction after the last insert.
    """
    doc = parse_document(text)
    now = time.time()
    started = time.monotonic()
    with log._write() as conn:
        ids = _IdMap(doc, _next_seq(conn))
        conn.execute(_ROOM_INSERT, _room_row(doc["room"], doc["seats"], ids, now))
        counts: Dict[str, int] = {}
        for coll in COLLECTIONS:
            records = sorted(doc[coll.name], key=lambda r: r["seq"]) if coll.name == "events" else doc[coll.name]
            sql, rows = _rows(coll, records, ids, now)
            conn.executemany(sql, rows)
            counts[coll.name] = len(rows)
        if on_inserted is not None:
            on_inserted(ids.room_id)
    logger.info("Imported a room document as %s: %s (%.0f ms).", ids.room_id, counts,
                (time.monotonic() - started) * 1000.0)
    return {"room_id": ids.room_id, "counts": counts}
