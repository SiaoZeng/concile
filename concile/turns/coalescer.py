"""Seat-run coalescer (plan 4A, M9): the single owner of live seat state and of its persistence.

Every seat update of a running run goes through `SeatCoalescer.update_seat`. The coalescer keeps the
composed seat states of the runs this process drives in memory (same-process readers see every delta
at once through `live_states`) and persists them in the `seat_items` storage model
(`concile/turns/seat_items.py`):

* **Streaming partials** (`partial_text`, `partial_thinking`, `activity`, `status: streaming`) are
  coalesced per (run, seat, item): only the latest snapshot of a dirty item is written, by the
  `concile-db-flusher` thread at most every `STREAM_FLUSH_INTERVAL` per run. One flusher pass writes the
  due runs together, at most `MAX_UPSERTS_PER_TXN` item upserts per transaction (a run's status part and
  its items always share one transaction).
* **Status transitions** and every other non-streaming field flush **immediately**: the run's small
  status JSON plus the dirty items, in one transaction. Seat status writes are validated against
  `ALLOWED_TRANSITIONS[seat]` (a late streaming callback never touches a terminal seat).
* **Error checkpoints** are immediate too: `update_seat(..., checkpoint=True)` (the failure path of a
  seat turn) and `checkpoint_seat` persist the seat's partial answer or terminal notice as a
  `system_note` event in the same transaction as its state, not after the peer seats joined.
  `persist_partial_checkpoints` is the one checkpoint writer, shared with `finish_run` and crash recovery
  (`reap_orphaned_runs`); it deduplicates on `partial_event_id`/`checkpoint_seq`.

Host contract (`EventLog`): `_write()` / `_read()` transaction context managers and
`_notify_change(min_interval=...)`. Looked up on every call, so instrumentation of the host applies.

Lock order: a run's `flush_lock` (several only in ascending `run_id` order) -> host write lock -> the
coalescer's `_lock`. `_lock` is held only for in-memory work, never across I/O.
"""

from __future__ import annotations

import contextlib
import json
import sqlite3
import threading
import time
from typing import Any, Dict, Iterator, List, NamedTuple, Optional, Set, Tuple

from concile.db_schema import MAX_ADAPTER_RESPONSE_CHARS
from concile.event_log_write import clean_event_content, insert_event
from concile.ledger_common import (
    TERMINAL_SEAT_STATUSES,
    VALID_SEAT_STATUSES,
    SeatStatus,
    StatusEntity,
    is_allowed_transition,
    rejected_transition,
)
from concile.log import RateLimiter, get_logger
from concile.redaction import normalize_seat_handle, redact_nested, redact_text
from concile.reply_text import keep_ends
from concile.turns.seat_items import (
    CHECKPOINT_FIELDS,
    CHECKPOINT_KIND,
    FIELD_KIND,
    SeatItem,
    SettledSeatStates,
    compose_seat_states,
    load_seat_items,
    split_seat_state,
    split_seat_states,
    upsert_checkpoint,
    upsert_items,
    write_status_states,
)

logger = get_logger(__name__)
_LOG_LIMITER = RateLimiter(30.0)
_FLUSH_LIMITER = RateLimiter(30.0)

STREAM_FLUSH_INTERVAL = 0.25
LIVE_IDLE_EVICT_S = 45.0
MAX_UPSERTS_PER_TXN = 64
_FLUSHER_IDLE_EXIT_S = 10.0
_FLUSHER_IDLE_WAIT_S = 2.0
_STREAMING_PATCH_KEYS = frozenset({"partial_text", "partial_thinking", "activity", "status", "updated_at",
                                   "quiet_since", "quiet_tool"})
_ITEM_LIMITS = {"partial_text": MAX_ADAPTER_RESPONSE_CHARS, "partial_thinking": 16_000}
FAILED_SEAT_STATUSES = TERMINAL_SEAT_STATUSES - {SeatStatus.COMPLETED.value}


def is_streaming_patch(patch: Dict[str, Any]) -> bool:
    """True when a seat patch only carries high-frequency streaming data (safe to coalesce)."""
    if not patch:
        return True
    for key in patch:
        if key not in _STREAMING_PATCH_KEYS:
            return False
    status = patch.get("status")
    return status is None or status == "streaming"


# --------------------------------------------------------------------------- partial checkpoints


def _existing_checkpoint(conn: sqlite3.Connection, room_id: str, run_id: str, handle: str) -> str:
    rows = conn.execute(
        """
        SELECT event_id, metadata_json FROM events
        WHERE room_id = ? AND kind = 'system_note' AND author_seat = ?
        ORDER BY seq DESC LIMIT 40
        """,
        (room_id, handle),
    ).fetchall()
    for row in rows:
        try:
            meta = json.loads(row["metadata_json"] or "{}")
        except (TypeError, ValueError):
            meta = {}
        if (
            (meta.get("partial_checkpoint") is True or meta.get("terminal_notice") is True)
            and meta.get("run_id") == run_id
            and meta.get("seat_handle") == handle
        ):
            return str(row["event_id"])
    return ""


def persist_partial_checkpoints(
    conn: sqlite3.Connection,
    *,
    room_id: str,
    round_id: str,
    run_id: str,
    states: Dict[str, Any],
    now: float,
) -> bool:
    """Atomically persist deduplicated `system_note` terminal notices / partial checkpoints (D5, I9).

    Persists exactly one visible, redacted terminal note per failed/interrupted/cancelled seat even when
    `partial_text` is empty, so single-seat and multi-seat errors never vanish after `finish_run()`.
    Mutates `states` (composed seat states): sets `partial_event_id`/`checkpoint_seq` and settles a
    still-open seat to its terminal status. Returns True when any seat changed.
    """
    changed = False
    for handle, st in list(states.items()):
        if not isinstance(st, dict):
            continue
        status = str(st.get("status") or "").strip().lower()
        if status == "completed" or st.get("event_id") or st.get("partial_event_id"):
            continue
        raw_partial = str(st.get("partial_text") or "").strip()
        raw_error = str(st.get("error") or "").strip()
        if not raw_partial and status not in FAILED_SEAT_STATUSES and not raw_error:
            continue
        try:
            norm_handle = normalize_seat_handle(handle)
        except ValueError:
            if _LOG_LIMITER.allow("run seat has an invalid handle; skipping its checkpoint"):
                logger.debug("run seat has an invalid handle; skipping its checkpoint", exc_info=True)
            continue
        existing_eid = _existing_checkpoint(conn, room_id, run_id, norm_handle)
        if existing_eid:
            st["partial_event_id"] = existing_eid
            st["checkpoint_seq"] = int(st.get("checkpoint_seq") or 1)
            changed = True
            continue
        has_partial = bool(raw_partial)
        norm_term_status = status if status in FAILED_SEAT_STATUSES else (
            SeatStatus.ERROR.value if raw_error else SeatStatus.INTERRUPTED.value)
        if status not in TERMINAL_SEAT_STATUSES:
            st["status"] = norm_term_status
        fallback_msg = raw_error or f"Seat @{norm_handle} ended with status `{norm_term_status}`."
        clean_content = clean_event_content(raw_partial if has_partial else fallback_msg)
        if not clean_content:
            continue
        meta = {
            "checkpoint_version": 1,
            **({"usage": st["usage"], "cost_usd": st["cost_usd"], "cost_reported": True,
                "instance": st.get("instance") or st.get("provider")}
               if st.get("cost_reported") and st.get("usage") and "cost_usd" in st else {}),
            "partial_checkpoint": has_partial,
            "terminal_notice": True,
            "has_partial_text": has_partial,
            "run_id": run_id,
            "seat_handle": norm_handle,
            "checkpoint_seq": 1,
            "terminal_status": norm_term_status,
            "provider": str(st.get("provider") or ""),
            "model": str(st.get("model") or ""),
            "error": raw_error[:600],
        }
        _seq, eid = insert_event(conn, room_id=room_id, round_id=round_id or "", author_seat=norm_handle,
                                 kind="system_note", content=clean_content, metadata=meta, created_at=now)
        conn.execute("UPDATE rooms SET updated_at = ? WHERE room_id = ?", (now, room_id))
        st["partial_event_id"] = eid
        st["checkpoint_seq"] = 1
        changed = True
    return changed


def store_seat_state_changes(
    conn: sqlite3.Connection,
    run_id: str,
    before: Dict[str, Any],
    after: Dict[str, Any],
    *,
    now: float,
    only_running: bool = True,
) -> None:
    """Persist the difference of two composed seat-state maps of a run (status JSON, items, checkpoints).

    Used by the settle paths (`finish_run`, crash recovery) whose states come from the store itself; only
    changed parts are written, a moved checkpoint pointer never rewrites its text. Changed items get a
    snapshot version above every stored one (the run is no longer streaming).
    """
    status_before, items_before = split_seat_states(before)
    status_after, items_after = split_seat_states(after)
    if status_after != status_before:
        write_status_states(conn, run_id, json.dumps(redact_nested(status_after), ensure_ascii=False),
                            only_running=only_running)
    changed: List[Tuple[str, str, SeatItem]] = []
    for handle in status_after:
        old_items = items_before.get(handle, {})
        new_items = items_after.get(handle, {})
        for kind in set(old_items) | set(new_items):
            old = old_items.get(kind, SeatItem())
            new = new_items.get(kind, SeatItem())
            if new.same_payload(old):
                continue
            if new.content == old.content:
                upsert_checkpoint(conn, run_id, handle, new.partial_event_id, new.checkpoint_seq,
                                  snapshot_seq=0, now=now)
            else:
                changed.append((handle, kind, new._replace(content=redact_text(new.content))))
    if changed:
        newest = conn.execute("SELECT COALESCE(MAX(snapshot_seq), 0) FROM seat_items WHERE run_id = ?",
                              (run_id,)).fetchone()[0]
        upsert_items(conn, run_id, changed, snapshot_seq=int(newest) + 1, now=now)


# --------------------------------------------------------------------------- live state


class _LiveRun:
    """Buffered composed seat states of one running run (guarded by `SeatCoalescer._lock`)."""

    __slots__ = ("room_id", "states", "version", "status_dirty", "dirty_items", "last_flush", "last_touch",
                 "red_version", "red_states", "flush_lock", "progress")

    def __init__(self, room_id: str, states: Dict[str, Any], version: int) -> None:
        self.room_id = room_id
        self.states = states
        self.progress: Dict[str, float] = {}
        self.version = version
        self.status_dirty = False
        self.dirty_items: Set[Tuple[str, str]] = set()
        self.last_flush = 0.0
        self.last_touch = time.monotonic()
        self.red_version = -1
        self.red_states: Dict[str, Any] = {}
        self.flush_lock = threading.Lock()

    @property
    def dirty(self) -> bool:
        return self.status_dirty or bool(self.dirty_items)


class _Snapshot(NamedTuple):
    """Redacted, ready-to-write state of one run (taken under the run's `flush_lock`)."""

    run_id: str
    entry: _LiveRun
    status_json: Optional[str]
    items: List[Tuple[str, str, SeatItem]]
    seq: int
    taken_status: bool
    taken_items: Set[Tuple[str, str]]


class SeatCoalescer:
    """Single owner of live seat-run state: coalesces streaming partials, flushes transitions at once."""

    def __init__(self, host: Any) -> None:
        self._host = host
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._runs: Dict[str, _LiveRun] = {}
        self._flusher: Optional[threading.Thread] = None
        self._closed = False
        # Composed seat states of settled runs (immutable: every write above requires a running run).
        self.settled = SettledSeatStates()

    # ----------------------------------------------------------------- updates

    def update_seat(
        self,
        run_id: str,
        seat_handle: str,
        patch: Dict[str, Any],
        *,
        only_if_status: Optional[str] = None,
        checkpoint: bool = False,
    ) -> None:
        """Merge a seat patch. Streaming partials coalesce in memory; everything else flushes immediately.

        `only_if_status` is a compare-and-set precondition: the patch applies only while the seat is in
        exactly that (valid) status. Status changes follow `ALLOWED_TRANSITIONS[seat]`; a disallowed one
        (e.g. a late streaming/activity callback on a terminal seat) is dropped, an unknown value raises.
        `checkpoint=True` (a failed seat) also persists the seat's partial checkpoint in the same
        transaction (`checkpoint_seat`).
        """
        handle = normalize_seat_handle(seat_handle)
        clean_patch = dict(patch or {})
        # Keep late progress and handoffs visible after the stream exceeds its display
        # budget. Redact before cutting a value away from its key, outside the shared lock.
        for key, limit in _ITEM_LIMITS.items():
            value = clean_patch.get(key)
            if isinstance(value, str) and len(value) > limit:
                clean_patch[key] = keep_ends(redact_text(value), limit)
        clean_patch["updated_at"] = time.time()
        coalesce = is_streaming_patch(patch or {}) and not checkpoint
        req_status = str(only_if_status or "").strip().lower()
        patch_status = str(clean_patch.get("status") or "").strip().lower()
        if req_status and req_status not in VALID_SEAT_STATUSES:
            raise rejected_transition(StatusEntity.SEAT, req_status, patch_status or req_status, subject="only_if_status")
        if patch_status and patch_status not in VALID_SEAT_STATUSES:
            raise rejected_transition(StatusEntity.SEAT, None, patch_status, subject=handle)
        entry = self._entry(run_id)
        if entry is None:
            return
        with self._lock:
            entry = self._runs.setdefault(run_id, entry)
            cur = entry.states.get(handle)
            if not isinstance(cur, dict):
                cur = {}
            cur_status = str(cur.get("status") or "").strip().lower()
            # Monotonic guard as a table lookup: a status-less streaming patch counts as `streaming`, so a
            # late streaming/activity callback MUST NEVER touch a terminal seat; a seat without a (known)
            # status yet accepts any valid patch.
            target = patch_status or (SeatStatus.STREAMING.value if coalesce else cur_status)
            applied = not (req_status and cur_status != req_status) and not (
                cur_status in VALID_SEAT_STATUSES and not is_allowed_transition(StatusEntity.SEAT, cur_status, target))
            if applied:
                self._apply_locked(entry, handle, cur, clean_patch)
                if coalesce:
                    # Never block adapter stdout-reader threads with synchronous DB flushes;
                    # hand periodic streaming persistence strictly to `concile-db-flusher`.
                    self._ensure_flusher_locked()
                    self._cond.notify_all()
        if checkpoint:
            # A dropped patch still checkpoints what the seat already holds (e.g. a seat a stop settled).
            if applied:
                self._host._notify_change()
            self.checkpoint_seat(run_id, handle)
            return
        if not applied:
            return
        self._host._notify_change(min_interval=0.05 if coalesce else 0.0)
        if not coalesce:
            self._flush_entries([(run_id, entry)])

    @staticmethod
    def _apply_locked(entry: _LiveRun, handle: str, cur: Dict[str, Any], patch: Dict[str, Any]) -> None:
        for key, value in patch.items():
            if key in cur and cur[key] == value:
                continue
            # Progress is a live observation. Keep it out of persisted status and the streaming write path.
            if value and (key in ("partial_text", "partial_thinking") or (key == "activity" and "quiet_since" not in patch)):
                entry.progress[handle] = patch["updated_at"]
            cur[key] = value
            kind = FIELD_KIND.get(key) or (CHECKPOINT_KIND if key in CHECKPOINT_FIELDS else "")
            if kind:
                entry.dirty_items.add((handle, kind))
            elif key != "updated_at":
                # `updated_at` alone never rewrites the status JSON (it is composed with the items' time).
                entry.status_dirty = True
        entry.states[handle] = cur
        entry.version += 1
        entry.last_touch = time.monotonic()

    def checkpoint_seat(self, run_id: str, seat_handle: str) -> Optional[str]:
        """Persist one failed/interrupted seat's partial checkpoint now (not after the peer seats joined).

        Flushes the run's buffered state and writes the checkpoint event in one transaction; returns the
        checkpoint's event id (also an existing one), or None if there is nothing to checkpoint.
        """
        try:
            handle = normalize_seat_handle(seat_handle)
        except ValueError:
            logger.debug("invalid seat handle for a partial checkpoint", exc_info=True)
            return None
        entry = self._entry(run_id)
        if entry is None:
            return None
        with entry.flush_lock:
            snapshot = self._take_snapshot(run_id, entry)
            try:
                with self._host._write() as conn:
                    running = self._write_snapshot(conn, snapshot) if snapshot else self._is_running(conn, run_id)
                    eid = self._checkpoint_locked(conn, run_id, entry, handle) if running else None
            except BaseException:
                if snapshot:
                    self._restore(snapshot)
                raise
        return eid

    def _checkpoint_locked(self, conn: sqlite3.Connection, run_id: str, entry: _LiveRun, handle: str) -> Optional[str]:
        row = conn.execute("SELECT room_id, round_id FROM runs WHERE run_id = ?", (run_id,)).fetchone()
        with self._lock:
            live = entry.states.get(handle)
            before = {handle: dict(live)} if isinstance(live, dict) else {}
            version = entry.version
        if row is None or not before:
            return None
        after = {handle: dict(before[handle])}
        now = time.time()
        if persist_partial_checkpoints(conn, room_id=str(row["room_id"] or ""), round_id=str(row["round_id"] or ""),
                                       run_id=run_id, states=after, now=now):
            changes = {k: v for k, v in after[handle].items() if before[handle].get(k) != v}
            with self._lock:
                cur = entry.states.get(handle)
                if isinstance(cur, dict):
                    cur.update(changes)
                else:
                    entry.states[handle] = dict(after[handle])
                entry.version += 1
                status_part = ({h: split_seat_state(st)[0] if isinstance(st, dict) else st
                                for h, st in entry.states.items()} if "status" in changes else None)
            if status_part is not None:
                write_status_states(conn, run_id, json.dumps(redact_nested(status_part), ensure_ascii=False))
            upsert_checkpoint(conn, run_id, handle, str(after[handle].get("partial_event_id") or ""),
                              int(after[handle].get("checkpoint_seq") or 1), snapshot_seq=version, now=now)
        return str(after[handle].get("partial_event_id") or "") or None

    # ----------------------------------------------------------------- flushing

    def _entry(self, run_id: str) -> Optional[_LiveRun]:
        with self._lock:
            entry = self._runs.get(run_id)
        if entry is not None:
            return entry
        loaded = self._load(run_id)
        if loaded is None:
            return None
        with self._lock:
            return self._runs.setdefault(run_id, loaded)

    def _load(self, run_id: str) -> Optional[_LiveRun]:
        with self._host._read() as conn:
            row = conn.execute(
                "SELECT room_id, seat_states_json FROM runs WHERE run_id = ? AND status = 'running'", (run_id,)
            ).fetchone()
            if not row:
                return None
            items = load_seat_items(conn, [run_id]).get(run_id, {})
        try:
            status = json.loads(row["seat_states_json"] or "{}")
        except (TypeError, ValueError):
            status = {}
        if not isinstance(status, dict):
            status = {}
        version = max((item.snapshot_seq for seat in items.values() for item in seat.values()), default=0)
        return _LiveRun(str(row["room_id"]), compose_seat_states(status, items), version)

    def _take_snapshot(self, run_id: str, entry: _LiveRun) -> Optional[_Snapshot]:
        """Take and clear the run's dirty state (caller holds `entry.flush_lock`); redacts outside `_lock`."""
        with self._lock:
            if not entry.dirty:
                return None
            status_raw: Optional[Dict[str, Any]] = {} if entry.status_dirty else None
            dirty_handles = {handle for handle, _ in entry.dirty_items}
            split: Dict[str, Tuple[Dict[str, Any], Dict[str, SeatItem]]] = {}
            for handle, st in entry.states.items():
                if not isinstance(st, dict):
                    if status_raw is not None:
                        status_raw[handle] = st
                    continue
                if status_raw is not None or handle in dirty_handles:
                    split[handle] = split_seat_state(st)
                    if status_raw is not None:
                        status_raw[handle] = split[handle][0]
            raw_items: List[Tuple[str, str, SeatItem]] = [
                (handle, kind, split[handle][1].get(kind, SeatItem()))
                for handle, kind in sorted(entry.dirty_items) if handle in split
            ]
            snapshot = _Snapshot(run_id, entry, None, [], entry.version, entry.status_dirty, set(entry.dirty_items))
            entry.status_dirty = False
            entry.dirty_items = set()
            entry.last_flush = time.monotonic()
        status_json = None if status_raw is None else json.dumps(redact_nested(status_raw), ensure_ascii=False)
        items = [(h, k, item._replace(content=redact_text(item.content))) for h, k, item in raw_items]
        return snapshot._replace(status_json=status_json, items=items)

    def _restore(self, snapshot: _Snapshot) -> None:
        with self._lock:
            snapshot.entry.status_dirty = snapshot.entry.status_dirty or snapshot.taken_status
            snapshot.entry.dirty_items |= snapshot.taken_items

    @staticmethod
    def _is_running(conn: sqlite3.Connection, run_id: str) -> bool:
        return conn.execute("SELECT 1 FROM runs WHERE run_id = ? AND status = 'running'", (run_id,)).fetchone() is not None

    def _write_snapshot(self, conn: sqlite3.Connection, snapshot: _Snapshot) -> bool:
        """Write one run's snapshot; a finished or deleted run is left alone. Returns whether it is running.

        The guarded status UPDATE doubles as the running check, so a transition costs one statement plus
        its item upserts; only an items-only (streaming) snapshot needs the explicit check.
        """
        if snapshot.status_json is not None:
            if not write_status_states(conn, snapshot.run_id, snapshot.status_json):
                return False
        elif not self._is_running(conn, snapshot.run_id):
            return False
        if snapshot.items:
            upsert_items(conn, snapshot.run_id, snapshot.items, snapshot_seq=snapshot.seq, now=time.time())
        return True

    def _flush_entries(self, entries: List[Tuple[str, _LiveRun]]) -> int:
        """Flush the dirty state of the given runs; returns the number of write transactions.

        Runs are batched into transactions of at most `MAX_UPSERTS_PER_TXN` item upserts (a run is never
        split). Their `flush_lock`s are taken in ascending `run_id` order. A failed transaction re-marks
        its runs dirty and raises.
        """
        if len(entries) == 1:
            # The immediate (transition) path: one run, one transaction, no batching machinery.
            run_id, entry = entries[0]
            with entry.flush_lock:
                snapshot = self._take_snapshot(run_id, entry)
                if snapshot is None:
                    return 0
                try:
                    with self._host._write() as conn:
                        self._write_snapshot(conn, snapshot)
                except BaseException:
                    self._restore(snapshot)
                    raise
            return 1
        ordered = sorted({rid: entry for rid, entry in entries}.items())
        with contextlib.ExitStack() as stack:
            for _, entry in ordered:
                stack.enter_context(entry.flush_lock)
            snapshots = [s for s in (self._take_snapshot(rid, entry) for rid, entry in ordered) if s is not None]
            batches: List[List[_Snapshot]] = []
            size = MAX_UPSERTS_PER_TXN
            for snapshot in snapshots:
                if not batches or size + len(snapshot.items) > MAX_UPSERTS_PER_TXN:
                    batches.append([])
                    size = 0
                batches[-1].append(snapshot)
                size += len(snapshot.items)
            for pos, batch in enumerate(batches):
                try:
                    with self._host._write() as conn:
                        for snapshot in batch:
                            self._write_snapshot(conn, snapshot)
                except BaseException:
                    for pending in batches[pos:]:
                        for snapshot in pending:
                            self._restore(snapshot)
                    raise
        return len(batches)

    @contextlib.contextmanager
    def settling(self, run_id: str) -> Iterator[sqlite3.Connection]:
        """Write transaction that first persists the run's buffered state; drops its live state on success.

        `finish_run` settles the run inside it, so no flush can interleave with the final status write.
        """
        with self._lock:
            entry = self._runs.get(run_id)
        with entry.flush_lock if entry is not None else contextlib.nullcontext():
            snapshot = self._take_snapshot(run_id, entry) if entry is not None else None
            try:
                with self._host._write() as conn:
                    if snapshot is not None:
                        self._write_snapshot(conn, snapshot)
                    yield conn
            except BaseException:
                if snapshot is not None:
                    self._restore(snapshot)
                raise
            with self._lock:
                if entry is not None and self._runs.get(run_id) is entry:
                    self._runs.pop(run_id, None)

    def flush_all(self) -> None:
        """Force-write every buffered state (shutdown step 'Coalescer flush', tests)."""
        with self._lock:
            dirty = [(rid, e) for rid, e in self._runs.items() if e.dirty]
        if not dirty:
            return
        try:
            self._flush_entries(dirty)
        except Exception:
            logger.warning("forced flush of %d buffered seat-run states failed", len(dirty), exc_info=True)

    def _ensure_flusher_locked(self) -> None:
        if self._flusher is None or not self._flusher.is_alive():
            self._flusher = threading.Thread(target=self._flush_loop, daemon=True, name="concile-db-flusher")
            self._flusher.start()

    def _flush_loop(self) -> None:
        idle_since = time.monotonic()
        while True:
            due: List[Tuple[str, _LiveRun]] = []
            with self._lock:
                if self._closed:
                    return
                now = time.monotonic()
                next_wait: Optional[float] = None
                for rid, entry in list(self._runs.items()):
                    if entry.dirty:
                        wait = entry.last_flush + STREAM_FLUSH_INTERVAL - now
                        if wait <= 0:
                            due.append((rid, entry))
                        else:
                            next_wait = wait if next_wait is None else min(next_wait, wait)
                    elif now - entry.last_touch > LIVE_IDLE_EVICT_S:
                        # Finished/abandoned runs: drop clean buffers so memory never grows unbounded.
                        self._runs.pop(rid, None)
                if not due:
                    if next_wait is None:
                        if not self._runs and now - idle_since > _FLUSHER_IDLE_EXIT_S:
                            self._flusher = None
                            return
                        self._cond.wait(timeout=_FLUSHER_IDLE_WAIT_S)
                    else:
                        self._cond.wait(timeout=next_wait)
                    continue
                idle_since = now
            try:
                self._flush_entries(due)
            except Exception:
                # The runs stay dirty and are retried after STREAM_FLUSH_INTERVAL (their `last_flush` was
                # bumped before the attempt), so this never hot-loops; but a persistent failure (locked DB,
                # non-JSON patch value) must be visible.
                key = "flush:" + ",".join(rid for rid, _ in sorted(due))
                if _FLUSH_LIMITER.allow(key):
                    logger.warning("seat-run flush for run(s) %s failed; will retry",
                                   ", ".join(rid for rid, _ in sorted(due)), exc_info=True)
                time.sleep(0.05)

    # ----------------------------------------------------------------- readers and lifecycle

    def adopt(self, run_id: str, room_id: str, states: Dict[str, Any]) -> None:
        """Start owning a run this process just created (`states`: its composed, stored seat states).

        Saves the first `update_seat` the reload of what the creating transaction wrote.
        """
        with self._lock:
            self._runs.setdefault(run_id, _LiveRun(room_id, {h: dict(st) if isinstance(st, dict) else st
                                                             for h, st in states.items()}, 0))

    def live_states(self, run_id: str) -> Optional[Dict[str, Any]]:
        """A redacted copy of the run's live seat states, or None when this process does not own the run."""
        with self._lock:
            entry = self._runs.get(run_id)
            if entry is None:
                return None
            if entry.red_version == entry.version:
                return {h: dict(st) if isinstance(st, dict) else st for h, st in entry.red_states.items()}
            version = entry.version
            raw_copy = {h: dict(st) if isinstance(st, dict) else st for h, st in entry.states.items()}
            for handle, at in entry.progress.items():
                state = raw_copy.get(handle)
                if isinstance(state, dict) and state.get("status") in ("running", "streaming"):
                    state["last_progress_at"] = at
        # Run heavy redaction OUTSIDE `_lock` so streaming writers never stall on polls.
        red_copy = redact_nested(raw_copy)
        with self._lock:
            if self._runs.get(run_id) is entry and entry.version == version:
                entry.red_states = red_copy
                entry.red_version = version
        return {h: dict(st) if isinstance(st, dict) else st for h, st in red_copy.items()}

    def discard(self, run_ids: Any) -> None:
        """Drop the live state of runs that no longer run here (reaped elsewhere)."""
        with self._lock:
            for run_id in run_ids:
                self._runs.pop(run_id, None)

    def discard_room(self, room_id: str) -> None:
        """Drop the live and settled states of a deleted room's runs (their rows cascade-deleted with the room)."""
        with self._lock:
            for run_id in [rid for rid, entry in self._runs.items() if entry.room_id == room_id]:
                self._runs.pop(run_id, None)
        self.settled.discard_room(room_id)

    def is_live(self, run_id: str) -> bool:
        with self._lock:
            return run_id in self._runs

    def flusher_thread(self) -> Optional[threading.Thread]:
        with self._lock:
            return self._flusher

    def close(self, join_timeout: float) -> None:
        """Flush buffered states, then stop and join the flusher thread."""
        try:
            self.flush_all()
        finally:
            with self._lock:
                self._closed = True
                self._cond.notify_all()
                flusher = self._flusher
            if flusher is not None and flusher is not threading.current_thread() and flusher.is_alive():
                flusher.join(timeout=join_timeout)
                if flusher.is_alive():
                    logger.warning("seat-run flusher thread did not stop within %.1fs", join_timeout)
