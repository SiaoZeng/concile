"""Room, event, metadata, and seat-session persistence methods for EventLog."""

from __future__ import annotations

import contextlib
import json
import sqlite3
import time
import uuid
import weakref
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional, Sequence

from concile.context_coverage import merge_receipts, remap_receipts, reserve_gap, rewind_coverage
from concile.db_schema import (
    ROOM_DESIGNS,
    UNLIMITED_AUTO_MAX_ROUNDS,
    VALID_ACCESS_MODES,
    VALID_AUTO_MODES,
    VALID_LAYOUTS,
    VALID_MCP_PROFILES,
    clamp_auto_max_rounds,
    default_seat_configs,
    sanitize_seat_configs,
)
from concile.event_log_write import clean_event_content, insert_event
from concile.git_utils import register_filter_trust_source
from concile.i18n import keyed_error, normalize_locale, t
from concile.redaction import (
    VALID_EVENT_KINDS,
    extract_file_refs,
    normalize_seat_handle,
    normalize_workspace_path,
    redact_nested,
    redact_text,
    validate_id,
)
from concile.workspace_evidence import capture_rewind_base


# UI preference, scoped to the local room (excluded from exports). Read in the
# same statement as the room so listing many rooms needs no extra round trips.
_ROOM_SELECT = "SELECT rooms.*, (SELECT value FROM meta WHERE key = 'design:' || rooms.room_id) AS design FROM rooms"


def _room_summary(row: sqlite3.Row, has_running: bool) -> Dict[str, Any]:
    """Fields used by sidebar actions, notifications and workspace recovery."""
    keys = row.keys()
    return {
        "room_id": row["room_id"],
        "title": row["title"],
        "workspace_path": row["workspace_path"],
        "layout": row["layout"] if row["layout"] in VALID_LAYOUTS else "stream",
        "pinned": bool(row["pinned"]) if "pinned" in keys else False,
        "unread": bool(row["unread"]) if "unread" in keys else False,
        "archived": bool(row["archived"]) if "archived" in keys else False,
        "worktree_enabled": bool(row["worktree_enabled"]) if "worktree_enabled" in keys else False,
        "primary_writer": str(row["primary_writer"] or "") if "primary_writer" in keys else "",
        "has_running": bool(has_running),
        "updated_at": row["updated_at"],
    }


def _room_row(conn: sqlite3.Connection, rid: str) -> Optional[sqlite3.Row]:
    return conn.execute(_ROOM_SELECT + " WHERE room_id = ?", (rid,)).fetchone()


def _latest_room_row(conn: sqlite3.Connection, workspace: Optional[str] = None) -> Optional[sqlite3.Row]:
    """Select independently of sidebar pins and pagination. Only an unscoped open can fall back to the archive."""
    if workspace is not None:
        return conn.execute(
            _ROOM_SELECT + " WHERE workspace_path = ? AND archived = 0 ORDER BY updated_at DESC, room_id LIMIT 1",
            (workspace,),
        ).fetchone()
    return conn.execute(_ROOM_SELECT + " ORDER BY archived, updated_at DESC, room_id LIMIT 1").fetchone()


def _save_design(conn: sqlite3.Connection, rid: str, design: Optional[str], now: float) -> None:
    if design in ROOM_DESIGNS:
        conn.execute(
            "INSERT INTO meta(key,value,updated_at) VALUES (?, ?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
            ("design:" + rid, design, now),
        )


class RoomNotFoundError(ValueError):
    """An existing room was addressed by id, but no room with that id exists (never created or deleted).

    Access paths raise it instead of creating the room, so a request that arrives after `delete_room`
    cannot resurrect the deleted room under its old id.
    """


# Access modes whose seats run without a provider sandbox: they can already execute arbitrary code
# as the user, so a filter driver Concile runs on their behalf adds no new capability.
_UNSANDBOXED_ACCESS_MODES = frozenset({"full-access", "turbo"})


def _check_seat_access_changes(old: Dict[str, Dict[str, Any]], new: Dict[str, Dict[str, Any]]) -> None:
    """Reject combined replacement and privilege expansion, including automatic handle changes."""
    rank = {"read-only": 0, "workspace-edit": 1, "full-access": 2, "turbo": 2}
    # When several seats disappear, the mapping to new handles is ambiguous. Require separate
    # edits if any possible predecessor had a narrower scope. Pure additions have no predecessor.
    removed = [rank[old[h]["access_mode"]] for h in old.keys() - new.keys()]
    for handle, seat in new.items():
        prior = old.get(handle)
        if prior and all(prior[k] == seat[k] for k in ("provider", "instance")):
            continue
        ceiling = rank[prior["access_mode"]] if prior else min(removed, default=2)
        if rank[seat["access_mode"]] > ceiling:
            raise keyed_error(ValueError, "dispatch.app.separate_access_change", seat=handle)


def sandbox_writable_paths(room: Dict[str, Any]) -> List[str]:
    """Return the room's main-work-tree directories that some seat may write *inside a sandbox*.

    Mirrors `_seat_execution_scope`: a seat writes the main workspace (plus `extra_dirs`) when
    worktree isolation is off, or when it is the non-Git `primary_writer`; with per-seat worktrees
    it writes only its Concile-managed linked worktree. `read-only`/plan-mode seats write nothing
    and full-access seats are unsandboxed. Every other mode (workspace-edit or anything unknown)
    counts as a sandboxed writer, enabled or not, so enabling a seat never outruns this answer.
    """
    workspace = str(room.get("workspace_path") or "")
    if not workspace:
        return []
    isolated = bool(room.get("worktree_enabled"))
    primary = str(room.get("primary_writer") or "")
    for seat in room.get("seat_configs") or []:
        mode = "read-only" if seat.get("plan_mode") else str(
            seat.get("access_mode") or room.get("default_access_mode") or ""
        )
        if mode == "read-only" or mode in _UNSANDBOXED_ACCESS_MODES:
            continue
        if isolated and (not primary or seat.get("handle") != primary):
            continue  # linked worktree, or clamped to read-only behind the primary writer
        return [workspace, *([] if isolated else list(room.get("extra_dirs") or []))]
    return []


@dataclass
class QuestionAppend:
    """Return the immutable stored row to the transaction owner before publishing a change."""
    row: Optional[sqlite3.Row] = None


class EventLogRoomsMixin:
    """Room, event, metadata, and seat-session persistence methods for EventLog."""

    # Host contract (set by `EventLog.__init__`); declared for readers and type checkers.
    _meta_lock: Any
    _meta_cache: Dict[str, str]
    _meta_cache_dv: int
    _meta_gen: int

    @staticmethod
    def _row_to_room(row: sqlite3.Row, *, has_running: bool = False) -> Dict[str, Any]:
        try:
            raw_cfgs = json.loads(row["seat_configs_json"] or "[]")
        except (TypeError, ValueError):
            raw_cfgs = []
        if not raw_cfgs:
            raw_cfgs = default_seat_configs()
            try:
                legacy_active = set(json.loads(row["active_seats_json"] or "[]"))
            except (TypeError, ValueError):
                legacy_active = set()
            if legacy_active:
                for c in raw_cfgs:
                    c["enabled"] = c["handle"] in legacy_active
        seat_configs = sanitize_seat_configs(raw_cfgs)
        active_seats = [c["handle"] for c in seat_configs if c.get("enabled")]
        keys = row.keys()
        extra_dirs: List[str] = []
        if "extra_dirs_json" in keys:
            try:
                raw_ed = json.loads(row["extra_dirs_json"] or "[]")
                if isinstance(raw_ed, list):
                    extra_dirs = [str(p) for p in raw_ed if isinstance(p, str) and p.strip()]
            except (TypeError, ValueError):
                extra_dirs = []
        return {
            "room_id": row["room_id"],
            "title": row["title"],
            "workspace_path": row["workspace_path"],
            "conversation_id": row["conversation_id"],
            "active_seats": active_seats,
            "seat_configs": seat_configs,
            "design": row["design"] if "design" in keys and row["design"] in ROOM_DESIGNS else "matte",
            "layout": row["layout"] if row["layout"] in VALID_LAYOUTS else "stream",
            # Fail closed like `sanitize_seat_configs`: an unknown stored mode never widens access.
            "default_access_mode": row["default_access_mode"] if row["default_access_mode"] in VALID_ACCESS_MODES else "read-only",
            "pinned": bool(row["pinned"]) if "pinned" in keys else False,
            "unread": bool(row["unread"]) if "unread" in keys else False,
            "archived": bool(row["archived"]) if "archived" in keys else False,
            "parent_room_id": str(row["parent_room_id"] or "") if "parent_room_id" in keys else "",
            "parent_event_seq": int(row["parent_event_seq"] or 0) if "parent_event_seq" in keys else 0,
            "worktree_enabled": bool(row["worktree_enabled"]) if "worktree_enabled" in keys else False,
            "primary_writer": str(row["primary_writer"] or "") if "primary_writer" in keys else "",
            "serial_writers": bool(row["serial_writers"]) if "serial_writers" in keys else False,
            "mcp_profile": (
                str(row["mcp_profile"] or "lean")
                if "mcp_profile" in keys and str(row["mcp_profile"] or "") in VALID_MCP_PROFILES
                else "lean"
            ),
            "auto_mode": (
                str(row["auto_mode"] or "off")
                if "auto_mode" in keys and str(row["auto_mode"] or "") in VALID_AUTO_MODES
                else "off"
            ),
            "auto_max_rounds": clamp_auto_max_rounds(row["auto_max_rounds"] if "auto_max_rounds" in keys else None),
            "auto_compact": bool(row["auto_compact"]) if "auto_compact" in keys else True,
            "extra_dirs": extra_dirs,
            "has_running": bool(has_running),
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    @staticmethod
    def _row_to_event(row: sqlite3.Row) -> Dict[str, Any]:
        return {
            "seq": row["seq"],
            "event_id": row["event_id"],
            "room_id": row["room_id"],
            "round_id": row["round_id"],
            "author_seat": row["author_seat"],
            "kind": row["kind"],
            "target_seats": json.loads(row["target_seats_json"] or "[]"),
            "content": row["content"],
            "metadata": json.loads(row["metadata_json"] or "{}"),
            "created_at": row["created_at"],
        }

    @staticmethod
    def _has_running(conn: sqlite3.Connection, rid: str) -> bool:
        return (
            conn.execute(
                "SELECT 1 FROM runs WHERE room_id = ? AND status = 'running' LIMIT 1",
                (rid,),
            ).fetchone()
            is not None
        )

    def list_rooms(self, limit: int = 80, *, detail_room_id: Optional[str] = None) -> List[Dict[str, Any]]:
        """Keep complete rooms by default. Compact polls need seat data only for the selected room."""
        limit = max(1, min(int(limit), 200))
        with self._read() as conn:
            running_ids = {
                r["room_id"]
                for r in conn.execute("SELECT DISTINCT room_id FROM runs WHERE status = 'running'").fetchall()
            }
            rows = conn.execute(
                _ROOM_SELECT + " ORDER BY archived ASC, pinned DESC, updated_at DESC, room_id LIMIT ?",
                (limit,),
            ).fetchall()
        return [
            self._row_to_room(r, has_running=r["room_id"] in running_ids)
            if detail_room_id is None or r["room_id"] == detail_room_id
            else _room_summary(r, r["room_id"] in running_ids)
            for r in rows
        ]

    def get_room(self, room_id: str) -> Optional[Dict[str, Any]]:
        rid = validate_id(room_id, "room_id")
        if not rid:
            return None
        with self._read() as conn:
            row = _room_row(conn, rid)
            if not row:
                return None
            has_run = self._has_running(conn, rid)
        return self._row_to_room(row, has_running=has_run)

    def sandbox_writable_workspaces(self) -> Optional[List[str]]:
        """All persisted directories a sandboxed seat may write in a main work tree (None once closed).

        Recomputed from the `rooms` table whenever `change_token()` moves (any commit, from any
        connection or process), so every room, seat, access-mode, workspace or worktree change is
        reflected on the next Git call and the answer survives restarts.
        """
        if self._closed:
            return None
        token = self.change_token()
        cached = getattr(self, "_sandbox_writable_cache", None)
        if cached is not None and cached[0] == token and not token.startswith("x."):
            return cached[1]
        with self._read() as conn:
            rows = conn.execute("SELECT * FROM rooms").fetchall()
        paths = sorted({p for row in rows for p in sandbox_writable_paths(self._row_to_room(row))})
        self._sandbox_writable_cache = (token, paths)
        return paths

    def register_git_filter_trust(self) -> None:
        """Make this log the source that decides whether user-owned Git filter drivers may run."""
        ref = weakref.ref(self)

        def provider() -> Optional[List[str]]:
            log = ref()
            return None if log is None else log.sandbox_writable_workspaces()

        register_filter_trust_source(f"event_log:{self.db_path}", provider)

    def latest_room(self, workspace: Optional[str] = None) -> Optional[Dict[str, Any]]:
        with self._read() as conn:
            row = _latest_room_row(conn, workspace)
            return self._row_to_room(row, has_running=self._has_running(conn, row["room_id"])) if row else None

    @staticmethod
    def assert_room_workspace(conn: sqlite3.Connection, room_id: str, expected_workspace: Optional[str]) -> None:
        if expected_workspace is not None:
            row = conn.execute("SELECT workspace_path FROM rooms WHERE room_id=?", (room_id,)).fetchone()
            if row is None or row[0] != expected_workspace:
                raise ValueError(t("dispatch.app.workspace_changed"))

    def set_plan_mode(self, room_id: str, handles: Sequence[str], enabled: bool) -> None:
        with self._write() as conn:
            row = _room_row(conn, room_id)
            if row is None:
                raise ValueError(f"Unknown room: {room_id}")
            configs = self._row_to_room(row)["seat_configs"]
            for cfg in configs:
                if cfg["handle"] in handles:
                    cfg["plan_mode"] = bool(enabled)
            conn.execute("UPDATE rooms SET seat_configs_json=?, updated_at=? WHERE room_id=?",
                         (json.dumps(configs, ensure_ascii=False), time.time(), room_id))

    def set_room_flags(
        self,
        room_id: str,
        *,
        pinned: Optional[bool] = None,
        unread: Optional[bool] = None,
        archived: Optional[bool] = None,
    ) -> Optional[Dict[str, Any]]:
        rid = validate_id(room_id, "room_id")
        if not rid:
            return None
        with self._write() as conn:
            row = _room_row(conn, rid)
            if not row:
                return None
            new_pinned = int(row["pinned"]) if pinned is None else (1 if pinned else 0)
            new_unread = int(row["unread"]) if unread is None else (1 if unread else 0)
            new_archived = int(row["archived"]) if archived is None else (1 if archived else 0)
            if new_archived:
                new_pinned = 0
            conn.execute(
                "UPDATE rooms SET pinned = ?, unread = ?, archived = ? WHERE room_id = ?",
                (new_pinned, new_unread, new_archived, rid),
            )
            updated = _room_row(conn, rid)
            has_run = self._has_running(conn, rid)
        return self._row_to_room(updated, has_running=has_run)

    def fork_room(
        self,
        source_room_id: str,
        *,
        title: Optional[str] = None,
        layout: Optional[str] = None,
    ) -> Dict[str, Any]:
        src = self.get_room(source_room_id)
        if src is None:
            raise ValueError(f"Unknown room_id: {source_room_id}")
        clean_title = redact_text(str(title or "").strip())[:160] or f"{src['title']} (Split)"
        clean_layout = layout if layout in VALID_LAYOUTS else src["layout"]
        forked = self.create_room(
            title=clean_title,
            workspace_path=src["workspace_path"],
            seat_configs=src["seat_configs"],
            layout=clean_layout,
            default_access_mode=src["default_access_mode"],
            serial_writers=bool(src.get("serial_writers", False)),
            mcp_profile=str(src.get("mcp_profile") or "lean"),
            auto_mode=str(src.get("auto_mode") or "off"),
            auto_max_rounds=clamp_auto_max_rounds(src.get("auto_max_rounds")),
            auto_compact=bool(src.get("auto_compact", True)),
        )
        events = self.list_events(src["room_id"], limit=500)
        parent_seq = int(events[-1]["seq"]) if events else 0
        with self._write() as conn:
            conn.execute(
                "UPDATE rooms SET parent_room_id = ?, parent_event_seq = ? WHERE room_id = ?",
                (src["room_id"], parent_seq, forked["room_id"]),
            )
            # Copies go through the one event writer: a legacy row stored before a redaction rule existed is
            # copied redacted (and indexed redacted), the source row stays as it is.
            copied: Dict[int, int] = {}
            for ev in events:
                copied[ev["seq"]], _ = insert_event(
                    conn,
                    room_id=forked["room_id"],
                    round_id=ev["round_id"],
                    author_seat=ev["author_seat"],
                    kind=ev["kind"],
                    target_seats=ev["target_seats"],
                    content=ev["content"],
                    metadata={**ev["metadata"], **remap_receipts(ev["metadata"], copied)},
                    created_at=ev["created_at"],
                )
        return self.get_room(forked["room_id"]) or forked

    def add_room_dir(self, room_id: str, extra_dir: str) -> Dict[str, Any]:
        """Register an additional workspace directory on a room (`/add-dir`)."""
        rid = validate_id(room_id, "room_id")
        if not rid:
            raise ValueError("`room_id` is required.")
        norm_dir = normalize_workspace_path(extra_dir)
        if not norm_dir or not Path(norm_dir).is_dir():
            raise ValueError(f"Directory does not exist: {extra_dir!r}")
        now = time.time()
        with self._write() as conn:
            row = _room_row(conn, rid)
            if row is None:
                raise ValueError(f"Unknown room_id: {rid}")
            room = self._row_to_room(row)
            dirs = list(room.get("extra_dirs") or [])
            if norm_dir not in dirs:
                dirs.append(norm_dir)
            conn.execute(
                "UPDATE rooms SET extra_dirs_json = ?, updated_at = ? WHERE room_id = ?",
                (json.dumps(dirs, ensure_ascii=False), now, rid),
            )
            updated = _room_row(conn, rid)
            return self._row_to_room(updated, has_running=self._has_running(conn, rid))

    def worktree_binding(self, room_id: str, seat: str) -> str:
        with self._read() as conn:
            row = conn.execute("SELECT worktree_path FROM room_worktree_bindings WHERE room_id=? AND seat_handle=?",
                               (room_id, seat)).fetchone()
            return row[0] if row else ""

    @contextlib.contextmanager
    def worktree_change(self, room_id: str) -> Iterator[sqlite3.Connection]:
        # Block concurrent create_run until provisioning/removal and its bindings agree.
        with self._write() as conn:
            if self._has_running(conn, room_id):
                raise ValueError(t("worktree.busy"))
            if conn.execute("SELECT 1 FROM goals WHERE room_id=? AND status NOT IN ('completed','cancelled','failed')",
                            (room_id,)).fetchone():
                raise ValueError(t("worktree.open_goal"))
            yield conn

    def set_room_worktree_enabled(self, room_id: str, enabled: bool, *, primary_writer: str = "",
                                  bindings: Optional[Dict[str, str]] = None,
                                  connection: Optional[sqlite3.Connection] = None) -> Dict[str, Any]:
        rid = validate_id(room_id, "room_id")
        if not rid:
            raise ValueError("`room_id` is required.")
        now = time.time()
        transaction = self.worktree_change(rid) if connection is None else contextlib.nullcontext(connection)
        with transaction as conn:
            old = conn.execute("SELECT worktree_enabled, primary_writer FROM rooms WHERE room_id=?", (rid,)).fetchone()
            if old is None:
                raise ValueError(f"Unknown room_id: {rid}")
            if bool(old[0]) != enabled or old[1] != primary_writer:
                conn.execute("UPDATE seat_sessions SET external_thread_id='', last_projected_seq=0, "
                             "delivered_seqs_json='[]', context_gaps_json='[]' WHERE room_id=?", (rid,))
            for handle, path in (bindings or {}).items():
                conn.execute("INSERT OR REPLACE INTO room_worktree_bindings VALUES (?, ?, ?)", (rid, handle, path))
                conn.execute(
                    "INSERT INTO seat_sessions (room_id, seat_handle, worktree_path, updated_at) VALUES (?, ?, ?, ?) "
                    "ON CONFLICT(room_id, seat_handle) DO UPDATE SET worktree_path=excluded.worktree_path, "
                    "external_thread_id='', last_projected_seq=0, delivered_seqs_json='[]', context_gaps_json='[]' "
                    "WHERE seat_sessions.worktree_path<>excluded.worktree_path", (rid, handle, path, now))
            conn.execute(
                "UPDATE rooms SET worktree_enabled=?, primary_writer=?, updated_at=? WHERE room_id=?",
                (int(enabled), primary_writer, now, rid),
            )
            row = _room_row(conn, rid)
            if row is None:
                raise ValueError(f"Unknown room_id: {rid}")
            return self._row_to_room(row, has_running=self._has_running(conn, rid))

    def rewind_preview(self, room_id: str, target_seq: int, workspace: str) -> Dict[str, Any]:
        with self._read() as conn:
            base = conn.execute(
                "SELECT b.base_head FROM rewind_bases b JOIN events e ON e.seq=b.seq "
                "WHERE e.room_id=? AND e.seq=? AND b.workspace_path=?",
                (room_id, target_seq, workspace),
            ).fetchone()
            row = conn.execute("SELECT COUNT(*), COALESCE(MAX(seq), 0) FROM events WHERE room_id=? AND seq>?",
                               (room_id, target_seq)).fetchone()
        return {"base_head": base[0] if base else "", "count": row[0], "latest": row[1]}

    def rewind_room_events(self, room_id: str, target_seq: int) -> Dict[str, Any]:
        with self._write() as conn:
            return self.rewind_room_events_in_transaction(conn, room_id, max(0, int(target_seq)))

    @staticmethod
    def rewind_room_events_in_transaction(conn: sqlite3.Connection, room_id: str, target_seq: int) -> Dict[str, Any]:
        """Truncate and reset cursors in the same transaction as the user's confirmation."""
        cur = conn.execute("DELETE FROM events WHERE room_id=? AND seq>?", (room_id, target_seq))
        removed = cur.rowcount
        now = time.time()
        rewind_coverage(conn, room_id, target_seq, now)
        conn.execute("UPDATE rooms SET updated_at=? WHERE room_id=?", (now, room_id))
        return {"room_id": room_id, "target_seq": target_seq, "removed_events": removed}

    def export_room_markdown(self, room_id: str, *, last_round_only: bool = False) -> str:
        room = self.get_room(room_id)
        if room is None:
            raise ValueError(f"Unknown room_id: {room_id}")
        events = self.list_events(room_id, limit=500)
        if last_round_only and events:
            last_round = ""
            for ev in reversed(events):
                if ev.get("round_id"):
                    last_round = ev["round_id"]
                    break
            if last_round:
                events = [e for e in events if e.get("round_id") == last_round]
            else:
                events = events[-2:]
        out: List[str] = [f"# {room['title']}"]
        if room["workspace_path"]:
            out.append(f"Workspace: `{room['workspace_path']}`")
        out.append("")
        for ev in events:
            if ev["author_seat"] == "user":
                tgts = ev.get("target_seats") or []
                tpart = f" -> {', '.join('@' + tgt for tgt in tgts)}" if tgts else ""
                who = f"User{tpart}"
            else:
                m = str((ev.get("metadata") or {}).get("model") or "").strip()
                who = f"@{ev['author_seat']} ({m})" if m else f"@{ev['author_seat']}"
            out.append(f"## {who}\n\n{ev['content']}\n")
        return "\n".join(out).strip()

    def _prepare_workspace_change(self, conn: sqlite3.Connection, room: Dict[str, Any]) -> None:
        """Release the old workspace's bindings in the same transaction as the explicit change."""
        rid = room["room_id"]
        if self._has_running(conn, rid) or room.get("worktree_enabled") or conn.execute(
            "SELECT 1 FROM goals WHERE room_id=? AND status NOT IN ('completed','cancelled','failed') LIMIT 1",
            (rid,),
        ).fetchone():
            raise ValueError(t("dispatch.app.workspace_busy"))
        conn.execute("DELETE FROM seat_sessions WHERE room_id=?", (rid,))
        conn.execute("UPDATE rooms SET extra_dirs_json='[]' WHERE room_id=?", (rid,))

    def ensure_room(
        self,
        *,
        room_id: Optional[str] = None,
        title: Optional[str] = None,
        workspace_path: Optional[str] = None,
        seat_configs: Optional[Sequence[Dict[str, Any]]] = None,
        layout: Optional[str] = None,
        design: Optional[str] = None,
        default_access_mode: Optional[str] = None,
        serial_writers: Optional[bool] = None,
        mcp_profile: Optional[str] = None,
        auto_mode: Optional[str] = None,
        auto_max_rounds: Optional[int] = None,
        auto_compact: Optional[bool] = None,
        must_exist: bool = False,
        separate_access_changes: bool = False,
        bootstrap: bool = False,
    ) -> Dict[str, Any]:
        """Update the room `room_id` (or the most recent room when no id is given), creating it when absent.

        `must_exist=True` turns this into a pure update of an existing room: an unknown `room_id` raises
        `RoomNotFoundError` inside the same write transaction instead of inserting a new row. Every path
        that addresses an existing room must pass it. With `bootstrap`, recheck the opening target
        under the write lock and reuse a concurrently created room without modifying it.
        """
        rid = validate_id(room_id, "room_id")
        ws = normalize_workspace_path(workspace_path) if workspace_path is not None else None
        if (bootstrap or must_exist) and workspace_path and not ws:
            raise keyed_error(ValueError, "dispatch.app.invalid_workspace")
        clean_title = redact_text(str(title or "").strip())[:160]
        clean_layout = layout if layout in VALID_LAYOUTS else None
        clean_access = default_access_mode if default_access_mode in VALID_ACCESS_MODES else None
        clean_mcp = str(mcp_profile).strip().lower() if mcp_profile is not None else None
        if clean_mcp not in VALID_MCP_PROFILES:
            clean_mcp = None
        clean_auto_mode = str(auto_mode).strip().lower() if auto_mode is not None else None
        if clean_auto_mode not in VALID_AUTO_MODES:
            clean_auto_mode = None
        clean_cfgs = sanitize_seat_configs(seat_configs) if seat_configs is not None else None

        with self._write() as conn:
            existing = _room_row(conn, rid) if rid else _latest_room_row(conn, ws if bootstrap else None)
            if bootstrap and existing is not None:
                return self._row_to_room(existing, has_running=self._has_running(conn, existing["room_id"]))

            now = time.time()
            if existing is not None:
                room = self._row_to_room(existing)
                new_title = clean_title or room["title"]
                new_ws = room["workspace_path"] if ws is None else ws
                if new_ws != room["workspace_path"]:
                    self._prepare_workspace_change(conn, room)
                new_cfgs = clean_cfgs if clean_cfgs is not None else room["seat_configs"]
                if clean_cfgs is not None:
                    old_list = list(room.get("seat_configs") or [])
                    old_by_handle = {str(c.get("handle") or ""): c for c in old_list}
                    new_by_handle = {str(c.get("handle") or ""): c for c in new_cfgs}
                    if separate_access_changes:
                        _check_seat_access_changes(old_by_handle, new_by_handle)
                    renamed_map: Dict[str, str] = {}
                    # Preserve provider session thread when a seat is purely renamed (same provider/profile/hermes_provider).
                    if len(old_list) == len(new_cfgs):
                        for old_c, new_c in zip(old_list, new_cfgs):
                            oh = str(old_c.get("handle") or "")
                            nh = str(new_c.get("handle") or "")
                            if (
                                oh
                                and nh
                                and oh != nh
                                and oh not in new_by_handle
                                and nh not in old_by_handle
                                and old_c.get("provider") == new_c.get("provider") and old_c.get("instance") == new_c.get("instance")
                                and (
                                    new_c.get("provider") != "hermes"
                                    or (
                                        (old_c.get("profile") or "default") == (new_c.get("profile") or "default")
                                        and (old_c.get("hermes_provider") or "") == (new_c.get("hermes_provider") or "")
                                    )
                                )
                            ):
                                renamed_map[oh] = nh
                    for old_h, new_h in renamed_map.items():
                        if not room.get("worktree_enabled"):
                            conn.execute(
                                "UPDATE seat_sessions SET seat_handle = ?, updated_at = ? "
                                "WHERE room_id = ? AND seat_handle = ?",
                                (new_h, now, room["room_id"], old_h),
                            )
                    stale_handles = []
                    for old_h, old_c in old_by_handle.items():
                        if not old_h or old_h in renamed_map:
                            continue
                        new_c = new_by_handle.get(old_h)
                        if new_c is None:
                            stale_handles.append(old_h)
                            continue
                        if (
                            old_c.get("provider") != new_c.get("provider") or old_c.get("instance") != new_c.get("instance")
                            or (
                                new_c.get("provider") == "hermes"
                                and (
                                    (old_c.get("profile") or "default") != (new_c.get("profile") or "default")
                                    or (old_c.get("hermes_provider") or "") != (new_c.get("hermes_provider") or "")
                                )
                            )
                        ):
                            stale_handles.append(old_h)
                    for sh in stale_handles:
                        if room.get("worktree_enabled") and sh in new_by_handle:
                            conn.execute(
                                "UPDATE seat_sessions SET external_thread_id='', transport='', "
                                "parent_thread_id='', last_projected_seq=0, delivered_seqs_json='[]', context_gaps_json='[]', "
                                "last_usage_json='{}', updated_at=? WHERE room_id = ? AND seat_handle = ?",
                                (now, room["room_id"], sh),
                            )
                        else:
                            conn.execute(
                                "DELETE FROM seat_sessions WHERE room_id = ? AND seat_handle = ? "
                                "AND COALESCE(worktree_path, '') = ''",
                                (room["room_id"], sh),
                            )
                            conn.execute(
                                "UPDATE seat_sessions SET external_thread_id='', transport='', "
                                "parent_thread_id='', last_projected_seq=0, delivered_seqs_json='[]', context_gaps_json='[]', "
                                "last_usage_json='{}', updated_at=? WHERE room_id = ? AND seat_handle = ?",
                                (now, room["room_id"], sh),
                            )
                    old_pw = str(room.get("primary_writer") or "")
                    if old_pw and not room.get("worktree_enabled"):
                        if old_pw in renamed_map:
                            conn.execute(
                                "UPDATE rooms SET primary_writer = ? WHERE room_id = ?",
                                (renamed_map[old_pw], room["room_id"]),
                            )
                        elif old_pw not in new_by_handle:
                            conn.execute(
                                "UPDATE rooms SET primary_writer = '' WHERE room_id = ?",
                                (room["room_id"],),
                            )
                new_active = [c["handle"] for c in new_cfgs if c.get("enabled")]
                _save_design(conn, room["room_id"], design, now)
                new_layout = clean_layout or room["layout"]
                new_access = clean_access or room["default_access_mode"]
                new_serial = bool(serial_writers) if serial_writers is not None else bool(room.get("serial_writers", False))
                new_mcp = clean_mcp or str(room.get("mcp_profile") or "lean")
                new_auto_mode = clean_auto_mode or str(room.get("auto_mode") or "off")
                new_auto_rounds = clamp_auto_max_rounds(auto_max_rounds, room["auto_max_rounds"])
                new_auto_compact = bool(auto_compact) if auto_compact is not None else bool(room.get("auto_compact", True))
                conn.execute(
                    """
                    UPDATE rooms
                    SET title = ?, workspace_path = ?, active_seats_json = ?, seat_configs_json = ?,
                        layout = ?, default_access_mode = ?, serial_writers = ?, mcp_profile = ?,
                        auto_mode = ?, auto_max_rounds = ?, auto_compact = ?, updated_at = ?
                    WHERE room_id = ?
                    """,
                    (
                        new_title,
                        new_ws,
                        json.dumps(new_active),
                        json.dumps(new_cfgs, ensure_ascii=False),
                        new_layout,
                        new_access,
                        1 if new_serial else 0,
                        new_mcp,
                        new_auto_mode,
                        new_auto_rounds,
                        1 if new_auto_compact else 0,
                        now,
                        room["room_id"],
                    ),
                )
                row = _room_row(conn, room["room_id"])
                has_run = self._has_running(conn, room["room_id"])
                return self._row_to_room(row, has_running=has_run)

            if must_exist and rid:
                raise RoomNotFoundError(t("room.not_found", self._get_meta_conn(conn, "ui_locale") or None, room=rid))
            new_rid = rid or f"room_{uuid.uuid4().hex[:8]}"
            final_ws = ws or ""
            final_title = clean_title or (Path(final_ws).name if final_ws else t("room.default_title", self._get_meta_conn(conn, "ui_locale") or None))
            final_access = clean_access or "full-access"
            new_auto_mode = clean_auto_mode or ("complete" if auto_mode is None else "off")
            unlimited = new_auto_mode in ("group", "complete") and auto_max_rounds is None
            if clean_cfgs is not None:
                final_cfgs = clean_cfgs
            else:
                final_cfgs = []
                for base in default_seat_configs():
                    cfg = dict(base)
                    if final_access in ("full-access", "turbo"):
                        cfg["access_mode"] = "turbo" if cfg["provider"] == "antigravity" else "full-access"
                    else:
                        cfg["access_mode"] = final_access
                    final_cfgs.append(cfg)
            final_active = [c["handle"] for c in final_cfgs if c.get("enabled")]
            conn.execute(
                """
                INSERT INTO rooms (
                    room_id, title, workspace_path, conversation_id, active_seats_json,
                    seat_configs_json, layout, default_access_mode, serial_writers, mcp_profile,
                    auto_mode, auto_max_rounds, auto_compact, created_at, updated_at
                )
                VALUES (?, ?, ?, '', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    new_rid,
                    final_title,
                    final_ws,
                    json.dumps(final_active),
                    json.dumps(final_cfgs, ensure_ascii=False),
                    clean_layout or "stream",
                    final_access,
                    1 if bool(serial_writers) else 0,
                    clean_mcp or "lean",
                    new_auto_mode,
                    UNLIMITED_AUTO_MAX_ROUNDS if unlimited else clamp_auto_max_rounds(auto_max_rounds),
                    1 if (True if auto_compact is None else bool(auto_compact)) else 0,
                    now,
                    now,
                ),
            )
            _save_design(conn, new_rid, design, now)
            row = _room_row(conn, new_rid)
            return self._row_to_room(row)

    def create_room(
        self,
        *,
        title: Optional[str] = None,
        workspace_path: Optional[str] = None,
        seat_configs: Optional[Sequence[Dict[str, Any]]] = None,
        layout: str = "stream",
        default_access_mode: str = "full-access",
        serial_writers: bool = False,
        mcp_profile: str = "lean",
        auto_mode: str = "complete",
        auto_max_rounds: Optional[int] = None,
        auto_compact: bool = True,
    ) -> Dict[str, Any]:
        new_rid = f"room_{uuid.uuid4().hex[:8]}"
        return self.ensure_room(
            room_id=new_rid,
            title=title or t("room.default_title", self.get_locale() or None),
            workspace_path=workspace_path or "",
            seat_configs=seat_configs,
            layout=layout,
            default_access_mode=default_access_mode,
            serial_writers=serial_writers,
            mcp_profile=mcp_profile,
            auto_mode=auto_mode,
            auto_max_rounds=auto_max_rounds,
            auto_compact=auto_compact,
        )

    @staticmethod
    def _get_meta_conn(conn: sqlite3.Connection, key: str) -> str:
        row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return str(row["value"]) if row is not None else ""

    def get_meta(self, key: str, default: str = "") -> str:
        clean_key = str(key or "").strip()[:64]
        if not clean_key:
            return default
        cache = self._meta_cache
        dv_before = self._data_version(max_age=0.0)
        with self._meta_lock:
            if dv_before >= 0 and self._meta_cache_dv == dv_before and clean_key in cache:
                val = cache[clean_key]
                return val if val != "" else default
            gen_before = self._meta_gen
        with self._read() as conn:
            val = self._get_meta_conn(conn, clean_key)
        if dv_before >= 0:
            dv_after = self._data_version(max_age=0.0)
            if dv_after == dv_before:
                with self._meta_lock:
                    if self._meta_gen == gen_before:
                        if self._meta_cache_dv != dv_before:
                            cache.clear()
                            self._meta_cache_dv = dv_before
                        cache[clean_key] = val
        return val if val != "" else default

    def set_meta(self, key: str, value: str) -> str:
        clean_key = str(key or "").strip()[:64]
        if not clean_key:
            raise ValueError("meta key must be non-empty")
        clean_val = str(value or "").strip()[:256]
        now = time.time()
        with self._write() as conn:
            conn.execute(
                """
                INSERT INTO meta (key, value, updated_at) VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
                """,
                (clean_key, clean_val, now),
            )
        with self._meta_lock:
            self._meta_gen += 1
            self._meta_cache.clear()
            self._meta_cache_dv = -1
        return clean_val

    def get_locale(self) -> str:
        """Return persisted cross-host UI locale (`en`, `zh-TW`, `de`) or `''` if unset."""
        raw = self.get_meta("ui_locale", "")
        return normalize_locale(raw) or ""

    def set_locale(self, locale: str) -> str:
        """Validate and persist UI locale across all host surfaces sharing `concile.db`."""
        norm = normalize_locale(locale)
        if not norm:
            raise ValueError(f"Unsupported locale: {locale!r}")
        return self.set_meta("ui_locale", norm)

    def delete_room(self, room_id: str) -> bool:
        rid = validate_id(room_id, "room_id")
        if not rid:
            return False
        with self._write() as conn:
            conn.execute("DELETE FROM seat_leases WHERE room_id = ?", (rid,))
            conn.execute("DELETE FROM meta WHERE key = ?", ("design:" + rid,))
            cur = conn.execute("DELETE FROM rooms WHERE room_id = ?", (rid,))
            deleted = cur.rowcount > 0
        if deleted:
            # Runs (and their `seat_items`) cascade-deleted with the room: drop their live state too.
            self.coalescer.discard_room(rid)
        return deleted

    def clear_seat_session(self, room_id: str, seat_handle: str, *, guard=None) -> None:
        rid = validate_id(room_id, "room_id")
        if not rid:
            return
        handle = normalize_seat_handle(seat_handle)
        with self._write(guard) as conn:
            conn.execute(
                "DELETE FROM seat_sessions WHERE room_id = ? AND seat_handle = ?",
                (rid, handle),
            )

    def clear_seat_sessions(self, room_id: str) -> None:
        rid = validate_id(room_id, "room_id")
        if not rid:
            return
        with self._write() as conn:
            conn.execute("DELETE FROM seat_sessions WHERE room_id = ?", (rid,))

    def append_event(
        self,
        room_id: str,
        *,
        guard: Optional[Callable[[sqlite3.Connection], None]] = None,
        author_seat: str,
        kind: str,
        content: str,
        round_id: str = "",
        target_seats: Optional[Sequence[str]] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        rid = validate_id(room_id, "room_id")
        if not rid:
            raise ValueError("`room_id` is required.")
        author = normalize_seat_handle(author_seat)
        clean_kind = str(kind or "").strip().lower()
        if clean_kind not in VALID_EVENT_KINDS:
            raise ValueError(f"Invalid event kind {kind!r}. Valid: {sorted(VALID_EVENT_KINDS)}")
        clean_round = (validate_id(round_id, "round_id") or "") if round_id else ""
        clean_content = clean_event_content(str(content or "").strip(), clean_kind)
        if not clean_content:
            raise ValueError("Event `content` must be non-empty.")

        targets: List[str] = []
        if target_seats:
            for target_seat in target_seats:
                targets.append(normalize_seat_handle(target_seat))

        meta: Dict[str, Any] = redact_nested(dict(metadata or {}))
        room = self.get_room(rid)
        if room is None:
            raise ValueError(f"Unknown room_id: {rid}")

        if "file_refs" not in meta:
            refs = extract_file_refs(clean_content, room.get("workspace_path", ""))
            if refs:
                meta["file_refs"] = refs

        workspace = str(room.get("workspace_path") or "")
        # `system_note` events (slash control/status replies, checkpoints) are never rewind anchors;
        # skipping `capture_rewind_base()` avoids 2 synchronous git subprocesses per note.
        base = capture_rewind_base(workspace) if clean_kind != "system_note" else None
        now = time.time()
        question = QuestionAppend() if clean_kind == "question" and author == "user" and guard is None else None
        with self._write_impl(guard=guard, question=question) as conn:
            seq, _eid = insert_event(
                conn,
                room_id=rid,
                round_id=clean_round,
                author_seat=author,
                kind=clean_kind,
                target_seats=targets,
                content=clean_content,
                metadata=meta,
                created_at=now,
            )
            if base:
                conn.execute("INSERT INTO rewind_bases VALUES (?, ?, ?)", (seq, workspace, base))
            conn.execute("UPDATE rooms SET updated_at = ? WHERE room_id = ?", (now, rid))
            row = conn.execute("SELECT * FROM events WHERE seq = ?", (seq,)).fetchone()
            if question is not None:
                question.row = row
        return self._row_to_event(row)

    def event_before(self, room_id: str, seq: int) -> Optional[Dict[str, Any]]:
        """Return the preceding event in this room, even across a snapshot boundary."""
        rid = validate_id(room_id, "room_id")
        with self._read() as conn:
            row = conn.execute(
                "SELECT * FROM events WHERE room_id = ? AND seq < ? ORDER BY seq DESC LIMIT 1",
                (rid, seq),
            ).fetchone()
        return self._row_to_event(row) if row else None

    def list_events(self, room_id: str, *, after_seq: int = 0, limit: int = 200) -> List[Dict[str, Any]]:
        rid = validate_id(room_id, "room_id")
        if not rid:
            return []
        after = max(0, int(after_seq))
        lim = max(1, min(int(limit), 500))
        with self._read() as conn:
            if after > 0:
                rows = conn.execute(
                    "SELECT * FROM events WHERE room_id = ? AND seq > ? ORDER BY seq ASC LIMIT ?",
                    (rid, after, lim),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT * FROM (
                        SELECT * FROM events WHERE room_id = ? ORDER BY seq DESC LIMIT ?
                    ) ORDER BY seq ASC
                    """,
                    (rid, lim),
                ).fetchall()
        return [self._row_to_event(r) for r in rows]

    @staticmethod
    def _row_to_session(row: sqlite3.Row) -> Dict[str, Any]:
        keys = row.keys()
        delivered_raw = row["delivered_seqs_json"] if "delivered_seqs_json" in keys else "[]"
        try:
            delivered_seqs = sorted({int(x) for x in json.loads(delivered_raw or "[]") if int(x) > 0})
        except (TypeError, ValueError):
            delivered_seqs = []
        gaps = json.loads(row["context_gaps_json"]) if "context_gaps_json" in keys else []
        usage_raw = row["last_usage_json"] if "last_usage_json" in keys else "{}"
        try:
            last_usage = json.loads(usage_raw or "{}")
            if not isinstance(last_usage, dict):
                last_usage = {}
        except (TypeError, ValueError):
            last_usage = {}
        return {
            "room_id": row["room_id"],
            "seat_handle": row["seat_handle"],
            "external_thread_id": row["external_thread_id"],
            "transport": row["transport"],
            "last_projected_seq": row["last_projected_seq"],
            "delivered_seqs": delivered_seqs,
            **({"context_gaps": gaps} if gaps else {}),
            "parent_thread_id": str(row["parent_thread_id"] or "") if "parent_thread_id" in keys else "",
            "worktree_path": str(row["worktree_path"] or "") if "worktree_path" in keys else "",
            "last_usage": last_usage,
            "updated_at": row["updated_at"],
        }

    def update_seat_session_meta(
        self,
        room_id: str,
        seat_handle: str,
        *,
        guard: Optional[Callable[[sqlite3.Connection], None]] = None,
        parent_thread_id: Optional[str] = None,
        worktree_path: Optional[str] = None,
        last_usage: Optional[Dict[str, Any]] = None,
    ) -> Optional[Dict[str, Any]]:
        """Update additive metadata columns (`parent_thread_id`, `worktree_path`, `last_usage_json`) on a seat session."""
        rid = validate_id(room_id, "room_id")
        if not rid:
            return None
        handle = normalize_seat_handle(seat_handle)
        now = time.time()
        with self._write(guard) as conn:
            cur = conn.execute(
                "SELECT * FROM seat_sessions WHERE room_id = ? AND seat_handle = ?",
                (rid, handle),
            ).fetchone()
            if cur is None:
                conn.execute(
                    """
                    INSERT INTO seat_sessions (
                        room_id, seat_handle, external_thread_id, transport, last_projected_seq,
                        parent_thread_id, worktree_path, last_usage_json, updated_at
                    )
                    VALUES (?, ?, '', '', 0, ?, ?, ?, ?)
                    """,
                    (
                        rid,
                        handle,
                        str(parent_thread_id or ""),
                        str(worktree_path or ""),
                        json.dumps(redact_nested(last_usage or {}), ensure_ascii=False),
                        now,
                    ),
                )
            else:
                keys = cur.keys()
                new_parent = str(parent_thread_id) if parent_thread_id is not None else (str(cur["parent_thread_id"] or "") if "parent_thread_id" in keys else "")
                new_wt = str(worktree_path) if worktree_path is not None else (str(cur["worktree_path"] or "") if "worktree_path" in keys else "")
                new_usage = (
                    json.dumps(redact_nested(last_usage), ensure_ascii=False)
                    if last_usage is not None
                    else (str(cur["last_usage_json"] or "{}") if "last_usage_json" in keys else "{}")
                )
                conn.execute(
                    """
                    UPDATE seat_sessions
                    SET parent_thread_id = ?, worktree_path = ?, last_usage_json = ?, updated_at = ?
                    WHERE room_id = ? AND seat_handle = ?
                    """,
                    (new_parent, new_wt, new_usage, now, rid, handle),
                )
            row = conn.execute(
                "SELECT * FROM seat_sessions WHERE room_id = ? AND seat_handle = ?",
                (rid, handle),
            ).fetchone()
        return self._row_to_session(row) if row else None

    def get_seat_session(self, room_id: str, seat_handle: str) -> Optional[Dict[str, Any]]:
        rid = validate_id(room_id, "room_id")
        handle = normalize_seat_handle(seat_handle)
        if not rid:
            return None
        with self._read() as conn:
            row = conn.execute(
                "SELECT * FROM seat_sessions WHERE room_id = ? AND seat_handle = ?",
                (rid, handle),
            ).fetchone()
        return self._row_to_session(row) if row else None

    def list_seat_sessions(self, room_id: str) -> Dict[str, Dict[str, Any]]:
        rid = validate_id(room_id, "room_id")
        if not rid:
            return {}
        with self._read() as conn:
            rows = conn.execute("SELECT * FROM seat_sessions WHERE room_id = ?", (rid,)).fetchall()
        return {row["seat_handle"]: self._row_to_session(row) for row in rows}

    def request_context_gap(self, room_id: str, seat_handle: str, seq: int, revision: str) -> bool:
        """Prioritize an outstanding passage for the next regular turn, once per revision."""
        rid = validate_id(room_id, "room_id")
        handle = normalize_seat_handle(seat_handle)
        if not rid or not revision or seq <= 0:
            return False
        with self._write() as conn:
            if self._has_running(conn, rid):
                return False
            return reserve_gap(conn, rid, handle, seq, revision)

    def last_completed_turn(self, room_id: str, handle: str, thread: str) -> str:
        """Only an actual completed provider turn in this room can anchor a native fork."""
        with self._read() as conn:
            row = conn.execute(
                """SELECT e.event_id,r.seat_states_json FROM events e
                   LEFT JOIN runs r ON r.room_id=e.room_id AND r.run_id=json_extract(e.metadata_json,'$.run_id')
                   WHERE e.room_id=? AND e.author_seat=? AND e.kind IN ('proposal','critique')
                   ORDER BY e.seq DESC LIMIT 1""", (room_id, handle)).fetchone()
        if not row or not row["seat_states_json"]:
            return ""
        seat = json.loads(row["seat_states_json"]).get(handle, {})
        if (seat.get("event_id") != row["event_id"] or seat.get("thread_id") != thread
                or seat.get("status") != "completed"):
            return ""
        return str(seat.get("turn_id") or "")

    def confirm_failed_turn(self, room_id: str, handle: str, thread: str, turn_id: str, run_id: str) -> bool:
        """Match the native failed head to one local failed turn and its confirmed question.

        A held follow-up has no native turn. Look through those, but never through a newer
        submission with a missing ACK. Read the current binding and receipts in the same snapshot.
        """
        if not thread or not turn_id:
            return False
        with self._read() as conn:
            rows = conn.execute(
                """WITH attempts AS (
                       SELECT r.round_id, r.created_at, r.run_id, json_extract(s.value,'$.turn_id') AS native_id,
                              json_extract(s.value,'$.status') AS status, json_extract(s.value,'$.outcome_unknown') AS uncertain
                       FROM runs r, json_each(r.seat_states_json) s
                       WHERE r.room_id=:room AND r.run_id<>:run AND s.key=:seat AND s.type='object'
                         AND json_extract(s.value,'$.thread_id')=:thread
                         AND (json_extract(s.value,'$.turn_id')<>'' OR json_extract(s.value,'$.mutating_sent')=1
                              OR json_extract(s.value,'$.provider_send') IS NOT NULL)
                   ), latest AS (
                       SELECT *, COUNT(*) OVER (PARTITION BY native_id) AS copies FROM attempts
                       ORDER BY created_at DESC, run_id LIMIT 1
                   )
                   SELECT e.seq, ss.last_projected_seq, ss.delivered_seqs_json
                   FROM latest a JOIN events e ON e.room_id=:room AND e.round_id=a.round_id
                   JOIN seat_sessions ss ON ss.room_id=:room AND ss.seat_handle=:seat AND ss.external_thread_id=:thread
                   WHERE a.native_id=:turn AND a.copies=1 AND a.status='error' AND COALESCE(a.uncertain,0)=0
                     AND a.round_id<>'' AND e.author_seat='user' AND e.kind='question' LIMIT 2""",
                {"room": room_id, "seat": handle, "thread": thread, "turn": turn_id, "run": run_id}).fetchall()
        if len(rows) != 1:
            return False
        row = rows[0]
        return row["seq"] <= row["last_projected_seq"] or row["seq"] in json.loads(row["delivered_seqs_json"])

    def adopt_verified_fork(self, room_id: str, handle: str, parent: str, child: str, *,
                            guard: Callable[[sqlite3.Connection], None], locale: str) -> None:
        """Swap the exact parent only. Its fork already contains all confirmed deliveries."""
        if not child or not parent or child == parent:
            raise ValueError(t("session.fork_unconfirmed", locale))
        now = time.time()
        with self._write(guard) as conn:
            changed = conn.execute(
                """UPDATE seat_sessions SET external_thread_id=?, parent_thread_id=?, updated_at=?
                   WHERE room_id=? AND seat_handle=? AND external_thread_id=?
                   AND NOT EXISTS (SELECT 1 FROM seat_sessions WHERE external_thread_id=?)""",
                (child, parent, now, room_id, handle, parent, child))
            if changed.rowcount != 1:
                raise ValueError(t("session.fork_unconfirmed", locale))
            insert_event(conn, room_id=room_id, author_seat="user", kind="system_note", created_at=now,
                         content=t("status.session_forked", locale, seat=handle),
                         metadata={"session_forked": True, "seat_handle": handle})
            conn.execute("UPDATE rooms SET updated_at=? WHERE room_id=?", (now, room_id))

    def upsert_seat_session(
        self,
        room_id: str,
        seat_handle: str,
        *,
        guard: Optional[Callable[[sqlite3.Connection], None]] = None,
        external_thread_id: Optional[str] = None,
        transport: Optional[str] = None,
        last_projected_seq: Optional[int] = None,
    ) -> Dict[str, Any]:
        rid = validate_id(room_id, "room_id")
        if not rid:
            raise ValueError("`room_id` is required.")
        handle = normalize_seat_handle(seat_handle)
        now = time.time()
        with self._write(guard) as conn:
            cur = conn.execute(
                "SELECT * FROM seat_sessions WHERE room_id = ? AND seat_handle = ?",
                (rid, handle),
            ).fetchone()
            old_tid = cur["external_thread_id"] if cur else ""
            old_tr = cur["transport"] if cur else ""
            old_seq = cur["last_projected_seq"] if cur else 0
            cand_tid = "" if external_thread_id is None else str(external_thread_id).strip()
            new_tid = cand_tid or old_tid
            cand_tr = "" if transport is None else str(transport).strip()
            new_tr = cand_tr or old_tr
            if old_tid and old_tid != new_tid:
                # A replacement session inherited none of the old thread's delivery history.
                old_seq = 0
                conn.execute("UPDATE seat_sessions SET delivered_seqs_json='[]', context_gaps_json='[]', "
                             "last_usage_json='{}' WHERE room_id=? AND seat_handle=?", (rid, handle))
            new_seq = old_seq if last_projected_seq is None else max(old_seq, int(last_projected_seq))
            if cur and old_tid == new_tid and new_seq > old_seq:
                if any(g["seq"] <= new_seq for g in self._row_to_session(cur).get("context_gaps", [])):
                    new_seq = old_seq  # Only a confirmed receipt may close a partial event.
            conn.execute(
                """
                INSERT INTO seat_sessions (room_id, seat_handle, external_thread_id, transport, last_projected_seq, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(room_id, seat_handle) DO UPDATE SET
                    external_thread_id = excluded.external_thread_id,
                    transport = excluded.transport,
                    last_projected_seq = excluded.last_projected_seq,
                    updated_at = excluded.updated_at
                """,
                (rid, handle, new_tid, new_tr, new_seq, now),
            )
        return {
            "room_id": rid,
            "seat_handle": handle,
            "external_thread_id": new_tid,
            "transport": new_tr,
            "last_projected_seq": new_seq,
            "updated_at": now,
        }

    def acknowledge_delivered_events(
        self,
        room_id: str,
        seat_handle: str,
        seqs: Sequence[int],
        *,
        guard: Optional[Callable[[sqlite3.Connection], None]] = None,
        connection: Optional[sqlite3.Connection] = None,
        external_thread_id: Optional[str] = None,
        transport: Optional[str] = None,
        last_usage: Optional[Dict[str, Any]] = None,
        floor_seq: int = 0,
        projected_ranges: Sequence[Dict[str, Any]] = (),
    ) -> Dict[str, Any]:
        """Record ONLY confirmed delivered event seqs for `seat_handle` without skipping parallel peer events (I7).

        Maintains `last_projected_seq` strictly as a contiguous watermark over non-decision room events:
        any gap (e.g. a concurrent peer event written while this seat was thinking) halts watermark
        advancement while storing acknowledged higher seqs in `delivered_seqs_json` so they are never
        re-injected and parallel events are never skipped.
        """
        rid = validate_id(room_id, "room_id")
        if not rid:
            raise ValueError("`room_id` is required.")
        handle = normalize_seat_handle(seat_handle)
        ack_set = {int(s) for s in (seqs or []) if int(s) > 0}
        now = time.time()
        transaction = self._write() if connection is None else contextlib.nullcontext(connection)
        with transaction as conn:
            if guard is not None:
                guard(conn)
            cur = conn.execute(
                "SELECT * FROM seat_sessions WHERE room_id = ? AND seat_handle = ?",
                (rid, handle),
            ).fetchone()
            old_tid = str(cur["external_thread_id"]) if cur else ""
            old_tr = str(cur["transport"]) if cur else ""
            new_tid = (str(external_thread_id).strip() if external_thread_id is not None else "") or old_tid
            new_tr = (str(transport).strip() if transport is not None else "") or old_tr
            switched = bool(old_tid and old_tid != new_tid)
            session = self._row_to_session(cur) if cur and not switched else {}
            old_watermark = int(session.get("last_projected_seq") or 0)
            previous_gaps = session.get("context_gaps") or []
            if old_watermark == 0 and not previous_gaps and int(floor_seq or 0) > 0:
                old_watermark = int(floor_seq)
            merged = {s for s in (set(session.get("delivered_seqs") or []) | ack_set) if s > old_watermark}
            gaps = merge_receipts(conn, rid, previous_gaps, projected_ranges, merged, old_watermark)
            withdrawn = self._withdrawn_groups(conn, rid)
            # Scan until the first unconfirmed room event. Do not fetch the rest of a long backlog.
            rows = conn.execute(
                "SELECT seq, kind, round_id, metadata_json FROM events WHERE room_id = ? AND seq > ? ORDER BY seq ASC",
                (rid, old_watermark),
            )
            new_watermark = old_watermark
            for erow in rows:
                s = int(erow["seq"])
                if (
                    erow["kind"] == "decision"
                    or s in merged
                    or self._withdrawn_input(withdrawn, erow["kind"], erow["round_id"], erow["metadata_json"])
                    or self._is_housekeeping_system_note(str(erow["kind"] or ""), erow["metadata_json"])
                ):
                    new_watermark = s
                else:
                    break
            remaining = sorted(s for s in merged if s > new_watermark)
            redacted_usage = redact_nested(last_usage) if last_usage is not None else None
            usage_json = json.dumps(redacted_usage, ensure_ascii=False) if redacted_usage is not None else (
                cur["last_usage_json"] if cur and not switched else "{}")
            conn.execute(
                """
                INSERT INTO seat_sessions (
                    room_id, seat_handle, external_thread_id, transport,
                    last_projected_seq, delivered_seqs_json, context_gaps_json, last_usage_json, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(room_id, seat_handle) DO UPDATE SET
                    external_thread_id = excluded.external_thread_id,
                    transport = excluded.transport,
                    last_projected_seq = excluded.last_projected_seq,
                    delivered_seqs_json = excluded.delivered_seqs_json,
                    context_gaps_json = excluded.context_gaps_json,
                    last_usage_json = excluded.last_usage_json,
                    updated_at = excluded.updated_at
                """,
                (rid, handle, new_tid, new_tr, new_watermark, json.dumps(remaining), json.dumps(gaps), usage_json, now),
            )
        out: Dict[str, Any] = {
            "room_id": rid,
            "seat_handle": handle,
            "external_thread_id": new_tid,
            "transport": new_tr,
            "last_projected_seq": new_watermark,
            "delivered_seqs": remaining,
            **({"context_gaps": gaps} if gaps else {}),
            "updated_at": now,
        }
        if redacted_usage is not None:
            out["last_usage"] = redacted_usage
        return out
