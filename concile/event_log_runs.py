"""Run lifecycle, buffered live streaming, orphan reaping, and context projection."""

from __future__ import annotations

import contextlib
import json
import os
import sqlite3
import threading
import time
import uuid
from typing import Any, Dict, Iterable, List, Optional, Sequence

from concile.db_schema import (
    DEFAULT_PROJECTION_BUDGET,
    MAX_ADAPTER_RESPONSE_CHARS,
    MAX_EVENT_CHARS,
    VALID_CHAT_MODES,
    _allocate_event_caps,
)
from concile.i18n import t
from concile.ledger_common import (
    ACTIVE_SEAT_STATUSES,
    TERMINAL_RUN_STATUSES,
    TERMINAL_SEAT_STATUSES,
    UNSUCCESSFUL_WORKFLOW_STATUSES,
    VALID_SEAT_STATUSES,
    RunStatus,
    SeatStatus,
    StatusEntity,
    is_allowed_transition,
    rejected_transition,
    transition,
)
from concile.redaction import (
    normalize_seat_handle,
    redact_nested,
    redact_text,
    truncate_text,
    validate_id,
)
from concile.log import RateLimiter, get_logger

logger = get_logger(__name__)
_LOG_LIMITER = RateLimiter(30.0)
_FLUSH_LIMITER = RateLimiter(30.0)

STREAM_FLUSH_INTERVAL = 0.25
_LIVE_IDLE_EVICT_S = 45.0
_STREAMING_PATCH_KEYS = frozenset({"partial_text", "partial_thinking", "activity", "status", "updated_at"})
_FAILED_SEAT_STATUSES = TERMINAL_SEAT_STATUSES - {SeatStatus.COMPLETED.value}



def _is_streaming_patch(patch: Dict[str, Any]) -> bool:
    """True when a seat patch only carries high-frequency streaming data (safe to coalesce)."""
    if not patch:
        return True
    for key in patch:
        if key not in _STREAMING_PATCH_KEYS:
            return False
    status = patch.get("status")
    return status is None or status == "streaming"


class EventLogRunsMixin:
    """Run lifecycle, buffered live streaming, orphan reaping, and context projection."""

    # Host contract (set by `EventLog.__init__`); declared for readers and type checkers.
    _live_lock: Any
    _flush_cond: Any
    _live_runs: Dict[str, Dict[str, Any]]
    _flusher: Optional[threading.Thread]
    _closed_live: bool

    @staticmethod
    def _pid_alive(pid: int) -> bool:
        if pid <= 0:
            return False
        try:
            os.kill(pid, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            logger.debug("pid exists but belongs to another user", exc_info=True)
            return True
        except OSError:
            logger.debug("pid liveness probe failed; treating the process as gone", exc_info=True)
            return False

    @staticmethod
    def _summarize_seat_states_status(states: Iterable[Dict[str, Any]]) -> str:
        items = [st for st in states if isinstance(st, dict)]
        if not items:
            return RunStatus.ERROR.value
        ok_count = sum(1 for st in items if st.get("status") == SeatStatus.COMPLETED)
        cancel_count = sum(1 for st in items if st.get("status") == SeatStatus.CANCELLED)
        if ok_count == len(items):
            return RunStatus.COMPLETED.value
        if ok_count > 0:
            return RunStatus.PARTIAL_ERROR.value
        if cancel_count == len(items):
            return RunStatus.CANCELLED.value
        return RunStatus.ERROR.value

    @staticmethod
    def _persist_partial_checkpoints_locked(
        conn: sqlite3.Connection,
        *,
        room_id: str,
        round_id: str,
        run_id: str,
        states: Dict[str, Any],
        now: float,
    ) -> bool:
        """Atomically persist deduplicated `system_note` terminal notices / partial checkpoints (D5, I9).

        Persists exactly one visible, redacted terminal note per failed/interrupted/cancelled seat
        even when `partial_text` is empty, so single-seat and multi-seat errors never vanish after `finish_run()`.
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
            if not raw_partial and status not in _FAILED_SEAT_STATUSES and not raw_error:
                continue
            try:
                norm_handle = normalize_seat_handle(handle)
            except ValueError:
                if _LOG_LIMITER.allow("run seat has an invalid handle; skipping its checkpoint"):
                    logger.debug("run seat has an invalid handle; skipping its checkpoint", exc_info=True)
                continue
            existing_rows = conn.execute(
                """
                SELECT event_id, metadata_json FROM events
                WHERE room_id = ? AND kind = 'system_note' AND author_seat = ?
                ORDER BY seq DESC LIMIT 40
                """,
                (room_id, norm_handle),
            ).fetchall()
            existing_eid = ""
            for erow in existing_rows:
                try:
                    em = json.loads(erow["metadata_json"] or "{}")
                except (TypeError, ValueError):
                    em = {}
                if (
                    (em.get("partial_checkpoint") is True or em.get("terminal_notice") is True)
                    and em.get("run_id") == run_id
                    and em.get("seat_handle") == norm_handle
                ):
                    existing_eid = str(erow["event_id"])
                    break
            if existing_eid:
                st["partial_event_id"] = existing_eid
                st["checkpoint_seq"] = int(st.get("checkpoint_seq") or 1)
                states[handle] = st
                changed = True
                continue

            has_partial = bool(raw_partial)
            norm_term_status = status if status in _FAILED_SEAT_STATUSES else (
                SeatStatus.ERROR.value if raw_error else SeatStatus.INTERRUPTED.value)
            if status not in TERMINAL_SEAT_STATUSES:
                st["status"] = norm_term_status
            fallback_msg = raw_error or f"Seat @{norm_handle} ended with status `{norm_term_status}`."
            clean_content = truncate_text(redact_text(raw_partial if has_partial else fallback_msg), MAX_EVENT_CHARS)
            if not clean_content:
                continue
            eid = f"evt_{uuid.uuid4().hex[:10]}"
            meta = redact_nested(
                {
                    "checkpoint_version": 1,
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
            )
            conn.execute(
                """
                INSERT INTO events (
                    event_id, room_id, round_id, author_seat, kind,
                    target_seats_json, content, metadata_json, created_at
                )
                VALUES (?, ?, ?, ?, 'system_note', '[]', ?, ?, ?)
                """,
                (
                    eid,
                    room_id,
                    round_id or "",
                    norm_handle,
                    clean_content,
                    json.dumps(meta, ensure_ascii=False),
                    now,
                ),
            )
            conn.execute("UPDATE rooms SET updated_at = ? WHERE room_id = ?", (now, room_id))
            st["partial_event_id"] = eid
            st["checkpoint_seq"] = 1
            states[handle] = st
            changed = True
        return changed

    @staticmethod
    def _is_housekeeping_system_note(kind: str, metadata: Any) -> bool:
        """Return True for internal Concile status notes (Autopilot/Auto-Compact/hints) that must not pollute prompts."""
        if kind != "system_note":
            return False
        if isinstance(metadata, str):
            try:
                meta = json.loads(metadata or "{}")
            except (TypeError, ValueError):
                meta = {}
        elif isinstance(metadata, dict):
            meta = metadata
        else:
            meta = {}
        if meta.get("partial_checkpoint") is True or meta.get("terminal_notice") is True:
            return False
        if meta.get("queued_guidance") or meta.get("steer"):
            return False
        return bool(
            meta.get("autopilot") is True
            or "auto_compact" in meta
            or meta.get("external_artifacts_hint") is True
        )

    def persist_seat_partial_checkpoint(self, run_id: str, seat_handle: str) -> Optional[str]:
        """Persist one failed/interrupted seat's `partial_checkpoint` immediately at failure time (not after peer join)."""
        rid = validate_id(run_id, "run_id")
        if not rid or not seat_handle:
            return None
        try:
            norm_h = normalize_seat_handle(seat_handle)
        except ValueError:
            logger.debug("invalid seat handle for a partial checkpoint", exc_info=True)
            return None
        now = time.time()
        with self._write() as conn:
            row = conn.execute(
                "SELECT room_id, round_id, seat_states_json FROM runs WHERE run_id = ?",
                (rid,),
            ).fetchone()
            if row is None:
                return None
            try:
                states = json.loads(row["seat_states_json"] or "{}")
            except (TypeError, ValueError):
                states = {}
            if not isinstance(states, dict):
                return None
            with self._live_lock:
                live = self._live_runs.get(rid)
                live_st = dict(live["states"].get(norm_h) or {}) if live and isinstance(live.get("states"), dict) else None
            st = live_st if live_st else states.get(norm_h)
            if not isinstance(st, dict):
                return None
            single = {norm_h: dict(st)}
            changed = self._persist_partial_checkpoints_locked(
                conn,
                room_id=str(row["room_id"] or ""),
                round_id=str(row["round_id"] or ""),
                run_id=rid,
                states=single,
                now=now,
            )
            if changed:
                states[norm_h] = single[norm_h]
                conn.execute(
                    "UPDATE runs SET seat_states_json = ? WHERE run_id = ?",
                    (json.dumps(redact_nested(states), ensure_ascii=False), rid),
                )
                with self._live_lock:
                    live = self._live_runs.get(rid)
                    if live and isinstance(live.get("states"), dict) and norm_h in live["states"]:
                        live["states"][norm_h]["partial_event_id"] = single[norm_h].get("partial_event_id", "")
                        live["states"][norm_h]["checkpoint_seq"] = single[norm_h].get("checkpoint_seq", 1)
                        live["version"] = int(live.get("version") or 0) + 1
            return str(single[norm_h].get("partial_event_id") or "") or None

    def list_active_runs(self, *, room_id: Optional[str] = None, limit: Optional[int] = 100) -> List[Dict[str, Any]]:
        """Select current runs before applying an optional display limit."""
        query = "SELECT * FROM runs WHERE status='running'"
        params: List[Any] = []
        if room_id is not None:
            query += " AND room_id=?"
            params.append(validate_id(room_id, "room_id"))
        query += " ORDER BY created_at DESC, run_id"
        if limit is not None:
            query += " LIMIT ?"
            params.append(max(1, min(int(limit), 500)))
        with self._read() as conn:
            rows = conn.execute(query, params).fetchall()
        return [self._overlay_run(self._row_to_run(r)) for r in rows]

    def active_run_summary(self, *, connection: Optional[sqlite3.Connection] = None) -> Dict[str, Any]:
        """Return a bounded status preview and the exact count from the same SQLite snapshot."""
        with self._read() if connection is None else contextlib.nullcontext(connection) as conn:
            rows = conn.execute(
                "SELECT run_id, room_id, mode, status, created_at, COUNT(*) OVER () AS total FROM runs "
                "WHERE status = 'running' ORDER BY created_at DESC LIMIT 100"
            ).fetchall()
        active = [{k: row[k] for k in ("run_id", "room_id", "mode", "status", "created_at")} for row in rows]
        return {"active_runs": active, "active_run_count": rows[0]["total"] if rows else 0}

    def reap_orphaned_runs(self, *, stale_unknown_seconds: float = 2700.0) -> int:
        """Close `running` runs left behind by dead/restarted server processes without touching live peers."""
        now = time.time()
        with self._read() as conn:
            rows = conn.execute(
                "SELECT run_id, owner_pid, created_at FROM runs WHERE status = 'running'"
            ).fetchall()
        dead_ids = []
        for row in rows:
            pid = int(row["owner_pid"] or 0)
            is_dead = (pid > 0 and pid != os.getpid() and not self._pid_alive(pid)) or (
                pid <= 0 and (now - float(row["created_at"] or 0.0)) > stale_unknown_seconds
            )
            if is_dead:
                dead_ids.append(row["run_id"])
        if not dead_ids:
            return 0
        reaped = 0
        with self._write() as conn:
            for run_id in dead_ids:
                row = conn.execute(
                    "SELECT room_id, round_id, seat_states_json, owner_pid FROM runs WHERE run_id = ? AND status = 'running'",
                    (run_id,),
                ).fetchone()
                if row is None or self._pid_alive(int(row["owner_pid"] or 0)):
                    continue
                try:
                    states = json.loads(row["seat_states_json"] or "{}")
                except (TypeError, ValueError):
                    states = {}
                for handle, st in list(states.items()):
                    if isinstance(st, dict):
                        if st.get("status") in ACTIVE_SEAT_STATUSES:
                            st["status"] = SeatStatus.INTERRUPTED.value
                            st["error"] = t("error.interrupted_restart", self.get_locale() or None)
                            st["activity"] = ""
                            states[handle] = st
                self._persist_partial_checkpoints_locked(
                    conn,
                    room_id=str(row["room_id"]),
                    round_id=str(row["round_id"] or ""),
                    run_id=run_id,
                    states=states,
                    now=now,
                )
                run_status = self._summarize_seat_states_status(states.values())
                # Older workers could exit after all seats replied, leaving a rejected
                # workflow and its run in disagreement. Only settle proven outcomes.
                if run_status == "completed":
                    workflow = conn.execute(
                        "SELECT workflow_id, status FROM workflows WHERE room_id = ? AND driver_run_id = ?",
                        (row["room_id"], run_id),
                    ).fetchone()
                    if workflow and workflow["status"] in UNSUCCESSFUL_WORKFLOW_STATUSES:
                        run_status = (RunStatus.CANCELLED.value if workflow["status"] == "cancelled"
                                      else RunStatus.ERROR.value)
                        receipt = {"room_id": row["room_id"], "round_id": row["round_id"], "run_id": run_id,
                                   "workflow_id": workflow["workflow_id"], "status": run_status}
                        conn.execute(
                            "UPDATE request_dedup SET status = 'failed', result_json = ?, updated_at = ? "
                            "WHERE run_id = ? AND action IN ('send','discuss','workflow_action') "
                            "AND status IN ('reserved','in_flight')",
                            (json.dumps(receipt), now, run_id),
                        )
                conn.execute(
                    "UPDATE runs SET status = ?, seat_states_json = ?, completed_at = ? WHERE run_id = ?",
                    (
                        transition(StatusEntity.RUN, RunStatus.RUNNING, run_status, subject=run_id),
                        json.dumps(redact_nested(states), ensure_ascii=False),
                        now,
                        run_id,
                    ),
                )
                reaped += 1
        if reaped:
            with self._live_lock:
                for run_id in dead_ids:
                    self._live_runs.pop(run_id, None)
        return reaped

    def create_run(
        self,
        *,
        room_id: str,
        run_id: Optional[str] = None,
        round_id: str,
        mode: str,
        prompt_preview: str,
        seat_configs: Sequence[Dict[str, Any]],
        goal_id: str = "",
        attempt_id: str = "",
        expected_workspace: Optional[str] = None,
        slash_name: str = "",
    ) -> Dict[str, Any]:
        rid = validate_id(room_id, "room_id")
        if not rid:
            raise ValueError("`room_id` is required.")
        clean_mode = str(mode or "chat").strip().lower()
        if clean_mode not in VALID_CHAT_MODES:
            clean_mode = "chat"
        clean_goal_id = (validate_id(goal_id, "goal_id") or "") if goal_id else ""
        clean_attempt_id = (validate_id(attempt_id, "attempt_id") or "") if attempt_id else ""
        clean_slash = str(slash_name or "").strip().lower()[:40]
        run_id = validate_id(run_id, "run_id") if run_id else f"run_{uuid.uuid4().hex[:10]}"
        now = time.time()
        seat_states = {
            cfg["handle"]: {
                "status": SeatStatus.QUEUED.value,
                "provider": cfg.get("provider", ""),
                "label": cfg.get("label", cfg["handle"]),
                "model": cfg.get("model", ""),
                "effort": cfg.get("effort", ""),
                "access_mode": cfg.get("access_mode", ""),
                **({"slash": clean_slash} if clean_slash else {}),
                "partial_text": "",
                "partial_thinking": "",
                "activity": "",
                "transport": "",
                "thread_id": "",
                "event_id": "",
                "error": "",
                "duration_ms": 0,
                "updated_at": now,
            }
            for cfg in seat_configs
        }
        with self._write() as conn:
            self.assert_room_workspace(conn, rid, expected_workspace)
            conn.execute(
                """
                INSERT INTO runs (
                    run_id, room_id, round_id, mode, status, prompt_preview,
                    seat_states_json, dissent_json, created_at, completed_at,
                    owner_pid, attempt_id, goal_id
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?)
                """,
                (
                    run_id,
                    rid,
                    round_id,
                    clean_mode,
                    RunStatus.RUNNING.value,
                    redact_text(prompt_preview)[:300],
                    json.dumps(seat_states, ensure_ascii=False),
                    json.dumps({"detected": False, "notes": []}),
                    now,
                    os.getpid(),
                    clean_attempt_id,
                    clean_goal_id,
                ),
            )
            row = conn.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
        return self._row_to_run(row)

    def _load_live_entry(self, run_id: str) -> Optional[Dict[str, Any]]:
        with self._read() as conn:
            row = conn.execute(
                "SELECT room_id, seat_states_json FROM runs WHERE run_id = ? AND status = 'running'", (run_id,)
            ).fetchone()
        if not row:
            return None
        try:
            states = json.loads(row["seat_states_json"] or "{}")
        except (TypeError, ValueError):
            states = {}
        if not isinstance(states, dict):
            states = {}
        return {
            "room_id": row["room_id"],
            "states": states,
            "version": 0,
            "flushed_version": 0,
            "dirty": False,
            "last_flush": 0.0,
            "last_touch": time.monotonic(),
            "red_version": -1,
            "red_states": {},
            "flush_lock": threading.Lock(),
        }

    def update_run_seat(
        self,
        run_id: str,
        seat_handle: str,
        patch: Dict[str, Any],
        *,
        only_if_status: Optional[str] = None,
    ) -> None:
        """Merge a seat patch. Streaming partials coalesce in memory; transitions flush immediately.

        `only_if_status` is a compare-and-set precondition: the patch applies only while the seat is in
        exactly that (valid) status. Status changes follow `ALLOWED_TRANSITIONS[seat]`; a disallowed one
        (e.g. a late streaming/activity callback on a terminal seat) is dropped, an unknown value raises.
        """
        handle = normalize_seat_handle(seat_handle)
        clean_patch = dict(patch or {})
        clean_patch["updated_at"] = time.time()
        coalesce = _is_streaming_patch(patch or {})
        req_status = str(only_if_status or "").strip().lower()
        patch_status = str(clean_patch.get("status") or "").strip().lower()
        if req_status and req_status not in VALID_SEAT_STATUSES:
            raise rejected_transition(StatusEntity.SEAT, req_status, patch_status or req_status, subject="only_if_status")
        if patch_status and patch_status not in VALID_SEAT_STATUSES:
            raise rejected_transition(StatusEntity.SEAT, None, patch_status, subject=handle)

        with self._live_lock:
            entry = self._live_runs.get(run_id)
        if entry is None:
            loaded = self._load_live_entry(run_id)
            if loaded is None:
                return
            with self._live_lock:
                entry = self._live_runs.setdefault(run_id, loaded)

        flush_now = False
        with self._live_lock:
            cur_entry = self._live_runs.get(run_id)
            if cur_entry is None:
                self._live_runs[run_id] = entry
            else:
                entry = cur_entry
            cur = entry["states"].get(handle)
            if not isinstance(cur, dict):
                cur = {}
            cur_status = str(cur.get("status") or "").strip().lower()
            if req_status and cur_status != req_status:
                return
            # Monotonic guard as a table lookup: a status-less streaming patch counts as `streaming`, so a
            # late streaming/activity callback MUST NEVER touch a terminal seat; a seat without a (known)
            # status yet accepts any valid patch.
            target = patch_status or (SeatStatus.STREAMING.value if coalesce else cur_status)
            if cur_status in VALID_SEAT_STATUSES and not is_allowed_transition(StatusEntity.SEAT, cur_status, target):
                return
            cur.update(clean_patch)
            if isinstance(cur.get("partial_text"), str):
                cur["partial_text"] = truncate_text(cur["partial_text"], MAX_ADAPTER_RESPONSE_CHARS)
            if isinstance(cur.get("partial_thinking"), str):
                cur["partial_thinking"] = truncate_text(cur["partial_thinking"], 16_000)
            entry["states"][handle] = cur
            entry["version"] += 1
            entry["dirty"] = True
            entry["last_touch"] = time.monotonic()
            if not coalesce:
                flush_now = True
            else:
                # Never block adapter stdout-reader threads with synchronous DB flushes;
                # hand periodic streaming persistence strictly to `concile-db-flusher`.
                self._ensure_flusher_locked()
                self._flush_cond.notify_all()
        self._notify_change(min_interval=0.05 if coalesce else 0.0)
        if flush_now:
            self._flush_run(run_id)

    def record_provider_send(self, run_id, seat_handle, method, thread_id, guard) -> None:
        """Persist the pre-send marker and require the running seat and all fences to still match."""
        marker = {"method": method, "thread_id": thread_id}
        self.update_run_seat(run_id, seat_handle, {"provider_send": marker})
        with self._read() as conn:
            guard(conn)
            row = conn.execute("SELECT seat_states_json FROM runs WHERE run_id=? AND status='running'",
                               (run_id,)).fetchone()
            if not row or json.loads(row["seat_states_json"]).get(seat_handle, {}).get("provider_send") != marker:
                raise RuntimeError("The provider send could not be recorded on the active run")

    def _ensure_flusher_locked(self) -> None:
        if self._flusher is None or not self._flusher.is_alive():
            self._flusher = threading.Thread(target=self._flush_loop, daemon=True, name="concile-db-flusher")
            self._flusher.start()

    def _flush_loop(self) -> None:
        idle_since = time.monotonic()
        while True:
            due: List[str] = []
            with self._live_lock:
                if self._closed_live:
                    return
                now = time.monotonic()
                next_wait: Optional[float] = None
                for rid, e in list(self._live_runs.items()):
                    if e["dirty"]:
                        wait = e["last_flush"] + STREAM_FLUSH_INTERVAL - now
                        if wait <= 0:
                            due.append(rid)
                        else:
                            next_wait = wait if next_wait is None else min(next_wait, wait)
                    elif now - e["last_touch"] > _LIVE_IDLE_EVICT_S:
                        # Finished/abandoned runs: drop clean buffers so memory never grows unbounded.
                        self._live_runs.pop(rid, None)
                if not due:
                    if next_wait is None:
                        if not self._live_runs and now - idle_since > 10.0:
                            self._flusher = None
                            return
                        self._flush_cond.wait(timeout=2.0)
                    else:
                        self._flush_cond.wait(timeout=next_wait)
                    continue
                idle_since = now
            for rid in due:
                try:
                    self._flush_run(rid)
                except Exception:
                    # The entry stays dirty and is retried after STREAM_FLUSH_INTERVAL (its
                    # `last_flush` was bumped before the attempt), so this never hot-loops; but a
                    # persistent failure (locked DB, non-JSON patch value) must be visible.
                    if _FLUSH_LIMITER.allow(f"flush:{rid}"):
                        logger.warning("live-state flush for run %s failed; will retry", rid, exc_info=True)
                    time.sleep(0.05)

    def _flush_run(self, run_id: str, conn: Optional[sqlite3.Connection] = None) -> bool:
        with self._live_lock:
            entry = self._live_runs.get(run_id)
        if entry is None:
            return False
        with entry["flush_lock"]:
            with self._live_lock:
                if not entry["dirty"]:
                    return False
                snapshot = {h: dict(st) if isinstance(st, dict) else st for h, st in entry["states"].items()}
                version = entry["version"]
                entry["dirty"] = False
                entry["last_flush"] = time.monotonic()
            try:
                payload = json.dumps(redact_nested(snapshot), ensure_ascii=False)
                if conn is not None:
                    conn.execute("UPDATE runs SET seat_states_json = ? WHERE run_id = ? AND status = 'running'", (payload, run_id))
                else:
                    with self._write() as wconn:
                        wconn.execute("UPDATE runs SET seat_states_json = ? WHERE run_id = ? AND status = 'running'", (payload, run_id))
            except BaseException:
                with self._live_lock:
                    entry["dirty"] = True
                raise
            with self._live_lock:
                entry["flushed_version"] = max(entry["flushed_version"], version)
        return True

    def flush_live_states(self) -> None:
        """Force-write every buffered streaming state (used by shutdown and tests)."""
        with self._live_lock:
            run_ids = [rid for rid, e in self._live_runs.items() if e["dirty"]]
        for rid in run_ids:
            try:
                self._flush_run(rid)
            except Exception:
                logger.warning("forced live-state flush for run %s failed", rid, exc_info=True)

    def _overlay_run(self, run: Dict[str, Any]) -> Dict[str, Any]:
        if run["status"] != "running":
            return run
        with self._live_lock:
            entry = self._live_runs.get(run["run_id"])
            if entry is None:
                return run
            if entry["red_version"] == entry["version"]:
                run["seat_states"] = {h: dict(st) if isinstance(st, dict) else st for h, st in entry["red_states"].items()}
                return run
            version = entry["version"]
            raw_copy = {h: dict(st) if isinstance(st, dict) else st for h, st in entry["states"].items()}
        # Run heavy redaction OUTSIDE `_live_lock` so streaming writers never stall on polls.
        red_copy = redact_nested(raw_copy)
        with self._live_lock:
            cur_entry = self._live_runs.get(run["run_id"])
            if cur_entry is entry and entry["version"] == version:
                entry["red_states"] = red_copy
                entry["red_version"] = version
        run["seat_states"] = {h: dict(st) if isinstance(st, dict) else st for h, st in red_copy.items()}
        return run

    def finish_run(
        self,
        run_id: str,
        *,
        status: str,
        dissent: Optional[Dict[str, Any]] = None,
    ) -> Optional[Dict[str, Any]]:
        # Only a `running` run is finished (compare-and-set below); the target must be a terminal run status.
        if str(status) not in TERMINAL_RUN_STATUSES:
            raise rejected_transition(StatusEntity.RUN, RunStatus.RUNNING, status, subject=run_id)
        status = str(status)
        now = time.time()
        with self._live_lock:
            entry = self._live_runs.get(run_id)
        flush_lock = entry["flush_lock"] if entry is not None else contextlib.nullcontext()
        with flush_lock:
            with self._write() as conn:
                if entry is not None:
                    with self._live_lock:
                        entry["dirty"] = True
                    self._flush_run_locked(run_id, entry, conn)
                cur_row = conn.execute(
                    "SELECT room_id, round_id, seat_states_json FROM runs WHERE run_id = ? AND status = 'running'",
                    (run_id,),
                ).fetchone()
                if cur_row is not None:
                    try:
                        states = json.loads(cur_row["seat_states_json"] or "{}")
                    except (TypeError, ValueError):
                        states = {}
                    if isinstance(states, dict) and self._persist_partial_checkpoints_locked(
                        conn,
                        room_id=str(cur_row["room_id"]),
                        round_id=str(cur_row["round_id"] or ""),
                        run_id=run_id,
                        states=states,
                        now=now,
                    ):
                        conn.execute(
                            "UPDATE runs SET seat_states_json = ? WHERE run_id = ? AND status = 'running'",
                            (json.dumps(redact_nested(states), ensure_ascii=False), run_id),
                        )
                conn.execute(
                    "UPDATE runs SET status = ?, dissent_json = ?, completed_at = ? WHERE run_id = ? AND status = 'running'",
                    (
                        status,
                        json.dumps(redact_nested(dissent or {"detected": False, "notes": []}), ensure_ascii=False),
                        now,
                        run_id,
                    ),
                )
                row = conn.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
            with self._live_lock:
                if self._live_runs.get(run_id) is entry:
                    self._live_runs.pop(run_id, None)
        return self._row_to_run(row) if row else None

    def _flush_run_locked(self, run_id: str, entry: Dict[str, Any], conn: sqlite3.Connection) -> None:
        """Write buffered states inside an existing transaction (caller holds entry flush_lock)."""
        with self._live_lock:
            snapshot = {h: dict(st) if isinstance(st, dict) else st for h, st in entry["states"].items()}
            entry["dirty"] = False
            entry["last_flush"] = time.monotonic()
        payload = json.dumps(redact_nested(snapshot), ensure_ascii=False)
        conn.execute("UPDATE runs SET seat_states_json = ? WHERE run_id = ? AND status = 'running'", (payload, run_id))

    def get_run(self, run_id: str) -> Optional[Dict[str, Any]]:
        rid = validate_id(run_id, "run_id")
        if not rid:
            return None
        with self._read() as conn:
            row = conn.execute("SELECT * FROM runs WHERE run_id = ?", (rid,)).fetchone()
        return self._overlay_run(self._row_to_run(row)) if row else None

    def list_runs(self, room_id: str, limit: int = 10, *, include_all_running: bool = False) -> List[Dict[str, Any]]:
        rid = validate_id(room_id, "room_id")
        if not rid:
            return []
        lim = max(1, min(int(limit), 50))
        recent = "SELECT run_id FROM runs WHERE room_id=? ORDER BY created_at DESC, run_id LIMIT ?"
        if include_all_running:
            query = (f"SELECT * FROM runs WHERE run_id IN (SELECT * FROM ({recent}) UNION ALL "
                     "SELECT run_id FROM runs WHERE room_id=? AND status='running') ORDER BY created_at DESC, run_id")
            params = (rid, lim, rid)
        else:
            query = "SELECT * FROM runs WHERE room_id=? ORDER BY created_at DESC, run_id LIMIT ?"
            params = (rid, lim)
        with self._read() as conn:
            rows = conn.execute(query, params).fetchall()
        return [self._overlay_run(self._row_to_run(r)) for r in rows]

    def request_cancel(self, room_id: str, seat_handles: Optional[Sequence[str]] = None,
                       *, run_id: Optional[str] = None) -> List[str]:
        """Flag running runs of a room (or only specific seats within them) for cancellation."""
        rid = validate_id(room_id, "room_id")
        if not rid:
            return []
        clean_run_id = str(run_id or "").strip() or None
        norm_seats = sorted({normalize_seat_handle(h) for h in (seat_handles or []) if str(h or "").strip()})
        with self._write() as conn:
            rows = conn.execute(
                "SELECT run_id, seat_states_json, cancel_seats_json FROM runs "
                "WHERE room_id = ? AND status = 'running'" + (" AND run_id = ?" if clean_run_id is not None else ""),
                (rid, clean_run_id) if clean_run_id is not None else (rid,),
            ).fetchall()
            ids = []
            for r in rows:
                if norm_seats:
                    selected = set(norm_seats).intersection(json.loads(r["seat_states_json"]))
                    if not selected:
                        continue
                    try:
                        existing = json.loads(r["cancel_seats_json"] or "[]")
                    except (TypeError, ValueError):
                        existing = []
                    merged = sorted(set(existing) | selected)
                    conn.execute(
                        "UPDATE runs SET cancel_seats_json = ? WHERE run_id = ?",
                        (json.dumps(merged, ensure_ascii=False), r["run_id"]),
                    )
                else:
                    conn.execute("UPDATE runs SET cancel_requested = 1 WHERE run_id = ?", (r["run_id"],))
                ids.append(r["run_id"])
        return ids

    def cancel_requested_runs(self, run_ids: Sequence[str]) -> List[Dict[str, Any]]:
        """Return cancellation directives for the given runs requested by peer processes."""
        ids = [str(r) for r in run_ids if r]
        if not ids:
            return []
        placeholders = ",".join("?" for _ in ids)
        with self._read() as conn:
            rows = conn.execute(
                f"""
                SELECT run_id, room_id, cancel_requested, cancel_seats_json
                FROM runs
                WHERE run_id IN ({placeholders})
                  AND (cancel_requested = 1 OR cancel_seats_json != '[]')
                """,
                ids,
            ).fetchall()
        out: List[Dict[str, Any]] = []
        for r in rows:
            try:
                cseats = json.loads(r["cancel_seats_json"] or "[]")
            except (TypeError, ValueError):
                cseats = []
            out.append(
                {
                    "run_id": r["run_id"],
                    "room_id": r["room_id"],
                    "cancel_all": bool(r["cancel_requested"]),
                    "cancel_seats": [str(s) for s in cseats if s],
                }
            )
        return out

    def build_projection(
        self,
        room_id: str,
        *,
        target_seat: str,
        mode: str = "chat",
        current_round_id: str = "",
        budget_chars: int = DEFAULT_PROJECTION_BUDGET,
        prompt_override: str = "",
        extra_instruction: str = "",
        parallel_writers: int = 1,
        force_full_history: bool = False,
        room: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Build a compact group-chat context projection tailored for one seat."""
        room = room if (isinstance(room, dict) and room.get("room_id") == room_id) else self.get_room(room_id)
        if room is None:
            raise ValueError(f"Unknown room_id: {room_id}")
        seat = normalize_seat_handle(target_seat)
        clean_mode = str(mode or "chat").strip().lower()
        session = None if force_full_history else self.get_seat_session(room_id, seat)
        has_warm_thread = bool(not force_full_history and session and session.get("external_thread_id"))
        last_seq = session["last_projected_seq"] if session else 0
        delivered_above = set(session.get("delivered_seqs") or []) if session else set()

        cold_start_floor_seq = 0
        if has_warm_thread and clean_mode not in ("discuss", "critique"):
            # Warm-thread fast path: avoid loading 250 full historical events when only catch-up
            # rows + last 6 decisions + current round question are needed.
            with self._read() as conn:
                max_row = conn.execute("SELECT MAX(seq) AS mx FROM events WHERE room_id = ?", (room_id,)).fetchone()
                max_seq = int(max_row["mx"] or 0) if max_row else 0
                dec_rows = conn.execute(
                    "SELECT * FROM events WHERE room_id = ? AND kind = 'decision' ORDER BY seq DESC LIMIT 6",
                    (room_id,),
                ).fetchall()
                decisions = [self._row_to_event(r) for r in reversed(dec_rows)]
                filters = ["room_id=?", "seq>?", "kind!='decision'"]
                args: List[Any] = [room_id, last_seq]
                if delivered_above:
                    filters.append("seq NOT IN (" + ",".join("?" for _ in delivered_above) + ")")
                    args.extend(delivered_above)
                if current_round_id:
                    filters.append("round_id != ?")
                    args.append(current_round_id)
                rows = conn.execute(
                    "SELECT * FROM events WHERE " + " AND ".join(filters) + " ORDER BY seq ASC LIMIT 48",
                    args,
                ).fetchall()
                current: List[Dict[str, Any]] = []
                if current_round_id:
                    cur_row = conn.execute(
                        "SELECT * FROM events WHERE room_id = ? AND round_id = ? AND kind = 'question' ORDER BY seq DESC LIMIT 1",
                        (room_id, current_round_id),
                    ).fetchone()
                    if cur_row is not None:
                        current = [self._row_to_event(cur_row)]
            filtered_rows = [
                ev for ev in (self._row_to_event(row) for row in rows)
                if not self._is_housekeeping_system_note(ev["kind"], ev.get("metadata"))
            ]
            relevant = filtered_rows[: max(0, 12 - len(current))] + current
        else:
            events = self.list_events(room_id, limit=250)
            max_seq = events[-1]["seq"] if events else 0
            decisions = [e for e in events if e["kind"] == "decision"][-6:]

            # Select recent peer/user events not yet seen by this seat (or recent window on first turn).
            if clean_mode in ("discuss", "critique"):
                relevant = [
                    e for e in events
                    if e["kind"] in ("question", "proposal", "critique")
                    or (
                        e["kind"] == "system_note"
                        and isinstance(e.get("metadata"), dict)
                        and (e["metadata"].get("partial_checkpoint") is True or e["metadata"].get("terminal_notice") is True)
                    )
                ][-12:]
            else:
                # Exclude peer answers from the SAME concurrent round so responses stay independent,
                # and exclude internal Concile housekeeping notes (Autopilot/Auto-Compact banners).
                eligible = [
                    e for e in events
                    if e["kind"] != "decision"
                    and not self._is_housekeeping_system_note(e["kind"], e.get("metadata"))
                    and not (
                        current_round_id
                        and e["round_id"] == current_round_id
                        and e["kind"] in ("proposal", "critique")
                        and e["author_seat"] != seat
                    )
                ]
                if not has_warm_thread and last_seq == 0 and len(eligible) > 12:
                    cold_start_floor_seq = int(eligible[-13]["seq"])
                relevant = eligible[-12:]

        peers = [f"@{c['handle']} ({c['provider']}/{c['model'] or 'default'})" for c in room["seat_configs"] if c.get("enabled")]
        lines: List[str] = [
            f"[Concile Group Chat: {room['title']} | You are @{seat}]",
            f"Participants: {', '.join(peers)}",
        ]
        if room["workspace_path"]:
            lines.append(f"Workspace: {room['workspace_path']}")
        if parallel_writers > 1:
            lines.append(
                "Coordination note: multiple agents are answering this group turn in parallel. "
                "Do not overwrite the same project files concurrently unless the user addressed you directly with @mention; "
                "inspect freely and propose or clearly scope any edits."
            )

        if decisions:
            lines.append("\n## Active Decisions")
            for d in decisions:
                lines.append(f"- [@{d['author_seat']}] {truncate_text(d['content'], 500)}")

        max_chars = max(1500, int(budget_chars))
        header = truncate_text(redact_text("\n".join(lines)), max_chars // 3)
        instruction = (
            "Respond directly to the other participants' latest messages above: point out where you agree, "
            "where you disagree or spot concrete risks/bugs, and propose the best concrete path forward."
            if clean_mode in ("discuss", "critique") else
            "Respond naturally, concisely, and directly as part of this shared project chat."
        )
        footer = "\n## Turn Instruction\n" + instruction
        if extra_instruction:
            footer += "\n" + redact_text(str(extra_instruction).strip())
        if prompt_override:
            footer += "\n[User]: " + truncate_text(redact_text(str(prompt_override).strip()), max_chars - len(header) - len(footer) - 200)
        lines = [header]
        projected_seqs = []
        if relevant:
            lines.append("\n## Group Chat History (includes @-addressed exchanges with other participants so you stay fully in sync)")
            authors = []
            for event in relevant:
                author = event["author_seat"]
                meta = event.get("metadata") or {}
                if author == "user":
                    recips = ", ".join("@" + h for h in event.get("target_seats", []))
                    is_sys_note = event.get("kind") == "system_note" and not (meta.get("queued_guidance") or meta.get("steer"))
                    speaker = "System" if is_sys_note else "User"
                    who = speaker + (" -> " + recips if recips else "")
                elif meta.get("partial_checkpoint") or meta.get("terminal_notice"):
                    who = f"@{author} (interrupted partial checkpoint)" if meta.get("partial_checkpoint") else f"@{author} (terminal notice)"
                else:
                    who = f"@{author}" + (f" ({meta['model']})" if meta.get("model") else "")
                authors.append(redact_text(who))
            free = max_chars - len("\n".join(lines + [footer])) - sum(len(who) + 5 for who in authors)
            caps = _allocate_event_caps([len(e["content"]) for e in relevant], max(0, free))
            for event, who, cap in zip(relevant, authors, caps):
                if cap <= 0:
                    continue
                content = redact_text(event["content"])
                # Account for the label and truncation marker before acknowledging this event.
                body = truncate_text(content, cap)[:cap]
                lines.append(f"[{who}]: {body}")
                projected_seqs.append(int(event["seq"]))
        lines.append(footer)
        projected_text = "\n".join(lines)
        return {
            "room_id": room_id,
            "target_seat": seat,
            "mode": clean_mode,
            "text": projected_text,
            "max_seq": max_seq,
            "projected_seqs": projected_seqs,
            "cold_start_floor_seq": cold_start_floor_seq,
            "included_events": len(projected_seqs) + len(decisions),
            "session": session,
        }
