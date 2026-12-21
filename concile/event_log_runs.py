"""Run lifecycle, orphan reaping, run readers and context projection.

Seat states of running runs are owned by the `SeatCoalescer` (`self.coalescer`, `concile/turns/coalescer.py`);
the stored form is the `seat_items` model (`concile/turns/seat_items.py`). Every run reader here composes
`run["seat_states"]` in `_runs_from_rows`: a running run this process owns shows its live states, every other
run is composed from `runs.seat_states_json` and `seat_items`.
"""

from __future__ import annotations

import contextlib
import json
import os
import sqlite3
import time
import uuid
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

from concile.context_coverage import event_excerpt
from concile.db_schema import (
    DEFAULT_PROJECTION_BUDGET,
    LATEST_EVENT_CAP,
    VALID_CHAT_MODES,
    _allocate_event_caps,
)
from concile.i18n import t
from concile.ledger_common import (
    ACTIVE_SEAT_STATUSES,
    TERMINAL_RUN_STATUSES,
    UNSUCCESSFUL_WORKFLOW_STATUSES,
    RunStatus,
    SeatStatus,
    StatusEntity,
    rejected_transition,
    transition,
)
from concile.process_state import is_zombie
from concile.redaction import (
    normalize_seat_handle,
    redact_nested,
    redact_text,
    truncate_text,
    validate_id,
)
from concile.log import get_logger
from concile.turns.coalescer import SeatCoalescer, persist_partial_checkpoints, store_seat_state_changes
from concile.turns.effects import check_room_barrier_locked
from concile.turns.seat_items import (
    SeatItem,
    compose_seat_states,
    load_run_seat_states,
    load_seat_items,
    parse_status_states,
)

logger = get_logger(__name__)


class EventLogRunsMixin:
    """Run lifecycle, orphan reaping, run readers and context projection."""

    # Host contract (set by `EventLog.__init__`); declared for readers and type checkers.
    coalescer: SeatCoalescer

    @staticmethod
    def _pid_alive(pid: int) -> bool:
        if pid <= 0:
            return False
        try:
            os.kill(pid, 0)
            return pid == os.getpid() or not is_zombie(pid)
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

    def _runs_from_rows(
        self,
        conn: sqlite3.Connection,
        rows: Sequence[sqlite3.Row],
        *,
        items: Optional[Dict[str, Dict[str, Dict[str, SeatItem]]]] = None,
    ) -> List[Dict[str, Any]]:
        """Public run projections of `runs` rows.

        `seat_states`: the live (redacted) states of a running run this process owns, the cached composition of
        a settled run, else the stored status parts composed with the run's `seat_items` (`items`: already
        loaded items of these runs).
        """
        known: Dict[str, Dict[str, Any]] = {}
        for row in rows:
            if row["status"] == RunStatus.RUNNING.value:
                states = self.coalescer.live_states(row["run_id"])
            else:
                states = self.coalescer.settled.get(row["run_id"], (row["created_at"], row["completed_at"]))
            if states is not None:
                known[row["run_id"]] = states
        if items is None:
            pending = [row["run_id"] for row in rows if row["run_id"] not in known]
            items = load_seat_items(conn, pending) if pending else {}
        out = []
        for row in rows:
            keys = row.keys()
            run_id = row["run_id"]
            states = known.get(run_id)
            if states is None:
                states = compose_seat_states(json.loads(row["seat_states_json"] or "{}"), items.get(run_id))
                if row["status"] in TERMINAL_RUN_STATUSES and isinstance(states, dict):
                    self.coalescer.settled.put(run_id, (row["created_at"], row["completed_at"]), row["room_id"],
                                               states)
            out.append({
                "run_id": run_id,
                "room_id": row["room_id"],
                "round_id": row["round_id"],
                "mode": row["mode"],
                "status": row["status"],
                "prompt_preview": row["prompt_preview"],
                "seat_states": states,
                **({"cancel_requested": True} if row["cancel_requested"] else {}),
                **({"cancel_seats": json.loads(row["cancel_seats_json"])} if row["cancel_seats_json"] != "[]" else {}),
                "dissent": json.loads(row["dissent_json"] or "{}"),
                "goal_id": row["goal_id"] if "goal_id" in keys else "",
                "attempt_id": row["attempt_id"] if "attempt_id" in keys else "",
                "created_at": row["created_at"],
                "completed_at": row["completed_at"],
            })
        return out

    @staticmethod
    def _is_same_round_peer_answer(event: Dict[str, Any], current_round_id: str, seat: str) -> bool:
        """A peer's answer (`proposal`/`critique`) to the round this seat is answering right now.

        Multi-seat `discuss` rounds always, and `chat` rounds without serial writers, run their seats in
        parallel: whether a peer's answer of that round has already landed when this seat's prompt is projected
        is a scheduling accident, so it is never projected (in every mode, also for serial `chat` as before):
        answers stay independent and the prompt is the same in every interleaving. The answer reaches the seat
        with its next round. Answers of other rounds that have settled (e.g. a peer that rolled ahead in a
        rolling Autopilot session) are projected as usual.
        """
        return bool(
            current_round_id
            and event["round_id"] == current_round_id
            and event["kind"] in ("proposal", "critique")
            and event["author_seat"] != seat
        )

    @staticmethod
    def _withdrawn_groups(conn: sqlite3.Connection, room_id: str) -> Dict[str, str]:
        """Map fully withdrawn rounds to runs without changing the original chat history."""
        rows = conn.execute(
            "SELECT round_id, run_id, seat_states_json FROM runs WHERE room_id=? AND status='cancelled' "
            "AND instr(seat_states_json, 'withdrawn_in_queue')>0",
            (room_id,))
        withdrawn = {}
        for row in rows:
            states = parse_status_states(row["seat_states_json"])
            if states and all(isinstance(st, dict) and st.get("withdrawn_in_queue") is True for st in states.values()):
                withdrawn[row["round_id"]] = row["run_id"]
        return withdrawn

    @staticmethod
    def _withdrawn_input(withdrawn: Dict[str, str], kind: str, round_id: str, metadata: Any) -> bool:
        if not withdrawn:
            return False
        if kind == "question":
            return round_id in withdrawn
        if kind != "system_note":
            return False
        if isinstance(metadata, str) and "queued_guidance" not in metadata:
            return False
        meta = json.loads(metadata) if isinstance(metadata, str) else metadata
        return bool(isinstance(meta, dict) and meta.get("queued_guidance")
                    and meta.get("target_run_id") in withdrawn.values())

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
            meta.get("autopilot") is True or meta.get("auto_mode") == "group"
            or meta.get("coalesced_turn") is True
            or "auto_compact" in meta
            or meta.get("external_artifacts_hint") is True
        )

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
            return self._runs_from_rows(conn, conn.execute(query, params).fetchall())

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
        return self.reap_runs(dead_ids, require_dead_pid=True)

    def reap_runs(self, run_ids: Sequence[str], *, require_dead_pid: bool = False) -> int:
        """Interrupt the open seats of `running` runs whose owner is gone and finish them like after a crash.

        The caller proved the owner gone: `reap_orphaned_runs` by PID (re-checked here with
        `require_dead_pid`), effect recovery by the owner's process lease (`turns/effects.py`).
        """
        if not run_ids:
            return 0
        now = time.time()
        dead_ids: List[str] = []
        reaped = 0
        with self._write() as conn:
            for run_id in run_ids:
                row = conn.execute(
                    "SELECT room_id, round_id, seat_states_json, owner_pid FROM runs WHERE run_id = ? AND status = 'running'",
                    (run_id,),
                ).fetchone()
                if row is None or (require_dead_pid and self._pid_alive(int(row["owner_pid"] or 0))):
                    continue
                dead_ids.append(run_id)
                before = load_run_seat_states(conn, run_id, row["seat_states_json"])
                states = {h: dict(st) if isinstance(st, dict) else st for h, st in before.items()}
                for handle, st in list(states.items()):
                    if isinstance(st, dict):
                        if st.get("status") in ACTIVE_SEAT_STATUSES:
                            st["status"] = SeatStatus.INTERRUPTED.value
                            st["error"] = t("error.interrupted_restart", self.get_locale() or None)
                            st["activity"] = ""
                            states[handle] = st
                persist_partial_checkpoints(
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
                store_seat_state_changes(conn, run_id, before, states, now=now)
                conn.execute(
                    "UPDATE runs SET status = ?, completed_at = ? WHERE run_id = ?",
                    (transition(StatusEntity.RUN, RunStatus.RUNNING, run_status, subject=run_id), now, run_id),
                )
                reaped += 1
        if reaped:
            self.coalescer.discard(dead_ids)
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
        group_chat: bool = False,
        admission: Optional[Any] = None,
        guard: Optional[Callable[[sqlite3.Connection], None]] = None,
    ) -> Dict[str, Any]:
        """Create a `running` run. `admission(conn, run_id)` runs first in the same transaction (default: refuse
        a room under its deletion barrier, `turns.effects`); a `committed()` method is called after the commit."""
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
        # Status parts only: the item fields (`partial_text`, `partial_thinking`, `activity`) start empty,
        # which in the `seat_items` model is "no row".
        seat_states = {
            cfg["handle"]: {
                "status": SeatStatus.QUEUED.value,
                "provider": cfg.get("provider", ""),
                "label": cfg.get("label", cfg["handle"]),
                "model": cfg.get("model", ""),
                "effort": cfg.get("effort", ""),
                "access_mode": cfg.get("access_mode", ""),
                **({"slash": clean_slash} if clean_slash else {}),
                **({"auto_mode": "group"} if group_chat else {}),
                "transport": "",
                "thread_id": "",
                "event_id": "",
                "error": "",
                "duration_ms": 0,
                "updated_at": now,
            }
            for cfg in seat_configs
        }
        with self._write(guard=guard) as conn:
            self.assert_room_workspace(conn, rid, expected_workspace)
            if admission is None:
                check_room_barrier_locked(conn, rid)
            else:
                admission(conn, run_id)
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
            # A new run has no items yet.
            (run,) = self._runs_from_rows(conn, [row], items={})
        self.coalescer.adopt(run_id, rid, run["seat_states"])
        if admission is not None and callable(getattr(admission, "committed", None)):
            admission.committed()
        return run

    def record_provider_send(self, run_id, seat_handle, method, thread_id, guard) -> None:
        """Persist the pre-send marker and require the running seat and all fences to still match."""
        marker = {"method": method, "thread_id": thread_id}
        self.coalescer.update_seat(run_id, seat_handle, {"provider_send": marker})
        with self._read() as conn:
            guard(conn)
            row = conn.execute("SELECT seat_states_json FROM runs WHERE run_id=? AND status='running'",
                               (run_id,)).fetchone()
            if not row or json.loads(row["seat_states_json"]).get(seat_handle, {}).get("provider_send") != marker:
                raise RuntimeError("The provider send could not be recorded on the active run")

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
        with self.coalescer.settling(run_id) as conn:
            cur_row = conn.execute(
                "SELECT room_id, round_id, seat_states_json FROM runs WHERE run_id = ? AND status = 'running'",
                (run_id,),
            ).fetchone()
            stored_items: Optional[Dict[str, Dict[str, Dict[str, SeatItem]]]] = None
            if cur_row is not None:
                stored_items = load_seat_items(conn, [run_id])
                before = compose_seat_states(parse_status_states(cur_row["seat_states_json"]), stored_items.get(run_id))
                states = {h: dict(st) if isinstance(st, dict) else st for h, st in before.items()}
                if persist_partial_checkpoints(
                    conn,
                    room_id=str(cur_row["room_id"]),
                    round_id=str(cur_row["round_id"] or ""),
                    run_id=run_id,
                    states=states,
                    now=now,
                ):
                    store_seat_state_changes(conn, run_id, before, states, now=now)
                    stored_items = None  # changed: compose the result from the store again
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
            runs = self._runs_from_rows(conn, [row], items=stored_items) if row else []
        return runs[0] if runs else None

    def get_run(self, run_id: str) -> Optional[Dict[str, Any]]:
        rid = validate_id(run_id, "run_id")
        if not rid:
            return None
        with self._read() as conn:
            row = conn.execute("SELECT * FROM runs WHERE run_id = ?", (rid,)).fetchone()
            runs = self._runs_from_rows(conn, [row]) if row else []
        return runs[0] if runs else None

    def seat_replies_after(self, room_id: str, seat_handle: str, after_seq: int, *,
                           limit: int = 50) -> List[Dict[str, Any]]:
        """The seat's replies (`proposal`/`critique`) after `after_seq`, oldest first (queued-turn coalescing)."""
        rid = validate_id(room_id, "room_id")
        if not rid:
            return []
        handle = normalize_seat_handle(seat_handle)
        with self._read() as conn:
            rows = conn.execute(
                "SELECT * FROM events WHERE room_id = ? AND seq > ? AND author_seat = ? "
                "AND kind IN ('proposal', 'critique') ORDER BY seq ASC LIMIT ?",
                (rid, max(0, int(after_seq)), handle, max(1, min(int(limit), 500))),
            ).fetchall()
        return [self._row_to_event(r) for r in rows]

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
            return self._runs_from_rows(conn, conn.execute(query, params).fetchall())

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

    def _warm_backlog(self, conn: sqlite3.Connection, room_id: str, seat: str, current_round_id: str,
                      last_seq: int, delivered_above: set, capacity: int,
                      gaps: Dict[int, Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Reserve the oldest direct request and manual recovery, then fill the window in FIFO order.

        Page through metadata, including beyond housekeeping-only pages. Keep large sparse receipt
        sets out of SQL variable lists and fetch full bodies only for the selected window.
        """
        withdrawn = self._withdrawn_groups(conn, room_id)
        query = "SELECT seq, kind, author_seat, round_id, metadata_json FROM events WHERE room_id=? AND seq>? AND kind!='decision'"
        args: List[Any] = [room_id, last_seq]
        if current_round_id:
            query += " AND round_id!=?"
            args.append(current_round_id)
        rows = conn.execute(query + " ORDER BY seq ASC", args)
        first: List[int] = []
        direct = requested = None
        has_request = any(g["requested"] for g in gaps.values())
        while page := rows.fetchmany(48):
            for row in page:
                seq = row["seq"]
                if (seq in delivered_above or self._is_housekeeping_system_note(row["kind"], row["metadata_json"])
                        or self._withdrawn_input(withdrawn, row["kind"], row["round_id"], row["metadata_json"])):
                    continue
                gap = gaps.get(seq)
                if gap and gap["requested"] and requested is None:
                    requested = seq
                elif gap and gap["deferred"] and not gap["requested"]:
                    continue
                if len(first) < capacity:
                    first.append(seq)
                if direct is None and row["kind"] in ("proposal", "critique") and row["author_seat"] != seat:
                    signal = json.loads(row["metadata_json"] or "{}").get("autopilot")
                    if (isinstance(signal, dict) and signal.get("explicit") is True
                            and signal.get("status") in ("discuss", "handoff", "done", "continue")
                            and isinstance(signal.get("to"), list) and seat in signal["to"]):
                        direct = seq
            if len(first) == capacity and direct is not None and (not has_request or requested is not None):
                break
        reserved = {seq for seq in (direct, requested) if seq is not None}
        selected = [seq for seq in first if seq not in reserved][:capacity - len(reserved)] + sorted(reserved)
        if not selected:
            return []
        result = conn.execute(
            "SELECT * FROM events WHERE room_id=? AND seq IN (" + ",".join("?" for _ in selected) + ") ORDER BY seq",
            (room_id, *selected),
        )
        return [self._row_to_event(row) for row in result]

    @staticmethod
    def _own_checkpoints(conn: sqlite3.Connection, room_id: str, seat: str, thread_id: str,
                         events: List[Dict[str, Any]]) -> set:
        """Abbreviate a checkpoint only with evidence the same native session produced it."""
        own = set()
        for event in events:
            meta = event.get("metadata") or {}
            if event["author_seat"] != seat or not meta.get("partial_checkpoint") or not meta.get("run_id"):
                continue
            # After explicit local recovery the partial may never have entered native history.
            # Keep it under the regular context budget instead of abbreviating it to 384 chars.
            row = conn.execute(
                """SELECT seat_states_json FROM runs r WHERE room_id=? AND run_id=?
                   AND NOT EXISTS (SELECT 1 FROM goal_attempts a JOIN goals g ON g.goal_id=a.goal_id
                       WHERE a.run_id=r.run_id AND a.seat_handle=?
                         AND json_extract(g.checkpoint_json,'$.attempt_id')=a.attempt_id
                         AND json_extract(g.checkpoint_json,'$.stopped_transport') IS NOT NULL)""",
                (room_id, meta["run_id"], seat)).fetchone()
            state = parse_status_states(row[0]).get(seat) if row else None
            if isinstance(state, dict) and state.get("thread_id") == thread_id:
                own.add(event["seq"])
        return own

    @staticmethod
    def _projection_author(event: Dict[str, Any]) -> str:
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
        return redact_text(who)

    def _round_question(self, conn: sqlite3.Connection, room_id: str, round_id: str) -> List[Dict[str, Any]]:
        if not round_id:
            return []
        row = conn.execute(
            "SELECT * FROM events WHERE room_id=? AND round_id=? AND kind='question' ORDER BY seq DESC LIMIT 1",
            (room_id, round_id),
        ).fetchone()
        return [self._row_to_event(row)] if row is not None else []

    def _render_history(self, lines: List[str], footer: str, max_chars: int, relevant: List[Dict[str, Any]],
                        gaps: Dict[int, Dict[str, Any]], own: set, question_seq: int,
                        group_inputs: Tuple[int, ...] = ()) -> Dict[str, Any]:
        complete, partial, sources = [], [], []
        if relevant:
            lines.append("\n## Group Chat History (includes @-addressed exchanges with other participants so you stay fully in sync)")
            authors = [self._projection_author(event) for event in relevant]
            contents = [redact_text(event["content"]) for event in relevant]
            free = max(0, max_chars - len("\n".join(lines + [footer])) - sum(len(who) + 5 for who in authors))
            lengths = []
            for event, content in zip(relevant, contents):
                seq = event["seq"]
                gap = gaps.get(seq)
                if gap and gap["chars"] == len(content):
                    lengths.append(sum(len(f"[#{seq} {a}:{b}]\n") + b - a + 1 for a, b in gap["missing"]) - 1)
                else:
                    lengths.append(min(384, len(content)) if seq in own else len(content))
            # Even a long current question should leave room for peer requests and catch-up.
            latest_cap = min(LATEST_EVENT_CAP, max(free // 2, free - 128 * (len(lengths) - 1)))
            caps = _allocate_event_caps(lengths, free, latest_cap=latest_cap)
            for event, who, content, cap in zip(relevant, authors, contents, caps):
                seq = event["seq"]
                if seq == question_seq or seq in group_inputs:
                    body, receipt = content, None
                else:
                    body, receipt = event_excerpt(content, seq, cap, gaps.get(seq), seq in own and seq not in gaps)
                if not body and content:
                    continue
                lines.append(f"[{who}]: {body}")
                if receipt is None:
                    complete.append(seq)
                    sources.append({"seq": seq, "chars": len(content), "ranges": [[0, len(content)]]})
                else:
                    partial.append(receipt)
                    sources.append(receipt)
        return {"projected_seqs": complete, "projected_ranges": partial, "projected_sources": sources}

    def _pin_group_inputs(self, room_id: str, relevant: List[Dict[str, Any]],
                          group_inputs: Tuple[int, ...]) -> List[Dict[str, Any]]:
        if not group_inputs:
            return relevant
        # Serial predecessors have definitively settled. Pin the exact causal replies even across
        # a cold retry, long warm backlog or concurrent notes. Never relabel a peer as the user.
        with self._read() as conn:
            pinned = [self._row_to_event(row) for row in conn.execute(
                "SELECT * FROM events WHERE room_id=? AND seq IN (" + ",".join("?" for _ in group_inputs)
                + ") ORDER BY seq", (room_id, *group_inputs))]
        if len(pinned) != len(set(group_inputs)):
            raise ValueError(t("group.group_blocked"))
        return [e for e in relevant if e["seq"] not in group_inputs] + pinned

    @staticmethod
    def _projection_header(room: Dict[str, Any], seat: str, decisions: List[Dict[str, Any]],
                           parallel_writers: int, group_question_seq: int) -> List[str]:
        peers = [f"@{c['handle']} ({c['provider']}/{c['model'] or 'default'})" for c in room["seat_configs"] if c.get("enabled")]
        lines: List[str] = [
            f"[Concile Group Chat: {room['title']} | You are @{seat}]",
            f"Participants: {', '.join(peers)}",
        ]
        if room["workspace_path"]:
            lines.append(f"Workspace: {room['workspace_path']}")
        if group_question_seq and parallel_writers > 1:
            lines.append(
                "Peers are working in parallel in this workspace. Edit only separate files. "
                "If ownership overlaps, ask @user to assign files or switch to serial execution."
            )
        elif parallel_writers > 1:
            lines.append(
                "Coordination note: multiple agents are answering this group turn in parallel. "
                "Do not overwrite the same project files concurrently unless the user addressed you directly with @mention; "
                "inspect freely and propose or clearly scope any edits."
            )

        if decisions:
            lines.append("\n## Active Decisions")
            for d in decisions:
                lines.append(f"- [@{d['author_seat']}] {truncate_text(d['content'], 500)}")
        return lines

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
        group_inputs: Tuple[int, ...] = (),
        group_question_seq: int = 0,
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

        gaps = {g["seq"]: g for g in (session or {}).get("context_gaps", [])} if has_warm_thread else {}
        own: set = set()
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
                current = self._round_question(conn, room_id, current_round_id)
                relevant = self._warm_backlog(
                    conn, room_id, seat, current_round_id, last_seq, delivered_above, 12 - len(current), gaps) + current
                own = self._own_checkpoints(conn, room_id, seat, session["external_thread_id"], relevant)
        else:
            events = self.list_events(room_id, limit=250)
            max_seq = events[-1]["seq"] if events else 0
            with self._read() as conn:
                withdrawn = self._withdrawn_groups(conn, room_id)
            events = [e for e in events if not self._withdrawn_input(withdrawn, e["kind"], e["round_id"], e["metadata"])]
            decisions = [e for e in events if e["kind"] == "decision"][-6:]

            if clean_mode in ("discuss", "critique"):
                # Peer answers of the SAME concurrent round are excluded here too (`_is_same_round_peer_answer`).
                relevant = [
                    e for e in events
                    if (
                        e["kind"] in ("question", "proposal", "critique")
                        or (
                            e["kind"] == "system_note"
                            and isinstance(e.get("metadata"), dict)
                            and (e["metadata"].get("partial_checkpoint") is True or e["metadata"].get("terminal_notice") is True)
                        )
                    )
                    and not self._is_same_round_peer_answer(e, current_round_id, seat)
                    and not gaps.get(e["seq"], {}).get("deferred")
                ][-12:]
                if has_warm_thread:
                    with self._read() as conn:
                        own = self._own_checkpoints(conn, room_id, seat, session["external_thread_id"], relevant)
            else:
                # Exclude peer answers from the SAME concurrent round so responses stay independent,
                # and exclude internal Concile housekeeping notes (Autopilot/Auto-Compact banners).
                eligible = [
                    e for e in events
                    if e["kind"] != "decision"
                    and not self._is_housekeeping_system_note(e["kind"], e.get("metadata"))
                    and not self._is_same_round_peer_answer(e, current_round_id, seat)
                ]
                if not has_warm_thread and last_seq == 0 and len(eligible) > 12:
                    cold_start_floor_seq = int(eligible[-13]["seq"])
                relevant = eligible[-12:]
            current = []
            if current_round_id:
                current = [e for e in reversed(events) if e["kind"] == "question" and e["round_id"] == current_round_id][:1]
                if not current and len(events) == 250:
                    with self._read() as conn:
                        current = self._round_question(conn, room_id, current_round_id)
            if current:
                relevant = [e for e in relevant if e["seq"] != current[0]["seq"]] + current

        if group_question_seq:
            # Later messages already exist in the transcript. They belong to a different queue entry.
            # Keep intervening peer evidence, and let SeatTurn inject the current seat's queued notes.
            relevant = [e for e in relevant if e["seq"] <= group_question_seq or (
                e["kind"] != "question" and not e["metadata"].get("queued_guidance"))]
            cold_start_floor_seq = min(cold_start_floor_seq, group_question_seq - 1)
        relevant = self._pin_group_inputs(room_id, relevant, group_inputs)
        lines = self._projection_header(room, seat, decisions, parallel_writers, group_question_seq)

        max_chars = max(1500, int(budget_chars))
        header = truncate_text(redact_text("\n".join(lines)), max_chars // 3)
        instruction = (
            "Respond directly to the other participants' latest messages above: point out where you agree, "
            "where you disagree or spot concrete risks/bugs, and propose the best concrete path forward."
            if clean_mode in ("discuss", "critique") else
            "Respond naturally, concisely, and directly as part of this shared project chat."
        )
        footer = "\n## Turn Instruction\n" + instruction
        # Charge the history window for historical material. Approved work and
        # current instructions must never silently evict one another.
        lines = [header]
        history = self._render_history(lines, footer, max_chars, relevant, gaps, own, current[0]["seq"] if current else 0,
                                       group_inputs)
        if extra_instruction:
            footer += "\n" + redact_text(str(extra_instruction).strip())
        if prompt_override:
            footer += "\n[User]: " + redact_text(str(prompt_override).strip())
        lines.append(footer)
        projected_text = "\n".join(lines)
        return {
            "room_id": room_id,
            "target_seat": seat,
            "mode": clean_mode,
            "text": projected_text,
            "max_seq": max_seq,
            **history,
            "cold_start_floor_seq": cold_start_floor_seq,
            "included_events": len(history["projected_sources"]) + len(decisions),
            "session": session,
        }
