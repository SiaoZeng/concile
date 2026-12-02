"""Active turn steering, adapter cancellation, cancel retry watcher, and room stop control."""

from __future__ import annotations

import os
import threading
import time
from typing import Any, Dict, List, Optional, Sequence, Set

from concile.i18n import t
from concile.redaction import normalize_seat_handle, redact_text

class OrchestratorCancelMixin:
    """Active turn steering, adapter cancellation, cancel retry watcher, and room stop control."""

    def steer_seat(
        self,
        room_id: str,
        text: str,
        *,
        seat_handle: str = "",
        run_id: str = "",
        expected_turn_id: str = "",
    ) -> Dict[str, Any]:
        """Native mid-turn live steering across Codex, Pi, and OpenCode (never falls back to prompt template)."""
        clean = redact_text(str(text or "").strip())
        if not clean:
            raise ValueError("`text` must be non-empty.")
        room = self.log.get_room(room_id)
        if room is None:
            raise ValueError(f"Unknown room_id: {room_id}")
        norm_h = normalize_seat_handle(seat_handle) if seat_handle else ""
        cfg = next((c for c in (room.get("seat_configs") or []) if c.get("handle") == norm_h), None) if norm_h else None
        provider = str((cfg or {}).get("provider") or "codex")
        if provider == "codex":
            return self.steer_codex(
                room_id,
                clean,
                seat_handle=norm_h,
                run_id=run_id,
                expected_turn_id=expected_turn_id,
            )
        sess = self.log.get_seat_session(room_id, norm_h) or {} if norm_h else {}
        ext_tid = str(sess.get("external_thread_id") or "")
        run_key = f"{room_id}:{norm_h}" if norm_h else ""
        if provider == "pi":
            res = self.pi.steer_turn(clean, run_key=run_key, session_id=ext_tid)
        elif provider == "opencode":
            res = self.opencode.steer_turn(clean, run_key=run_key, session_id=ext_tid)
        elif provider == "acp":
            res = self.acp.steer_turn(clean, run_key=run_key, session_id=ext_tid)
        elif provider == "hermes_acp":
            res = self.hermes_acp.steer_turn(clean, run_key=run_key, session_id=ext_tid)
        else:
            raise ValueError(f"Provider `{provider}` does not support native mid-turn steering.")
        ev = self.log.append_event(
            room_id,
            author_seat="user",
            kind="system_note",
            content=f"[Live-Steer → @{norm_h}] {clean}",
            target_seats=[norm_h] if norm_h else None,
            metadata={"steer": True, "seat_handle": norm_h, "provider": provider, "run_id": run_id},
        )
        return {**res, "seat_handle": norm_h, "provider": provider, "run_id": run_id, "event_id": ev["event_id"]}

    def steer_codex(
        self,
        room_id: str,
        text: str,
        *,
        seat_handle: str = "",
        run_id: str = "",
        expected_turn_id: str = "",
    ) -> Dict[str, Any]:
        clean = redact_text(str(text or "").strip())
        if not clean:
            raise ValueError("`text` must be non-empty.")
        norm_seat = normalize_seat_handle(seat_handle) if str(seat_handle or "").strip() else ""
        steer_fn = getattr(self.codex, "steer_turn", None)
        if callable(steer_fn):
            res = steer_fn(
                room_id=room_id,
                text=clean,
                seat_handle=norm_seat,
                run_id=run_id,
                expected_turn_id=expected_turn_id,
            )
        else:
            res = self.codex.steer_room(room_id, clean)
        resolved_seat = str(res.get("seat_handle") or norm_seat or "codex")
        resolved_run = str(res.get("run_id") or run_id or "")
        ev = self.log.append_event(
            room_id,
            author_seat="user",
            kind="system_note",
            content=f"[Live-Steer → @{resolved_seat}] {clean}",
            target_seats=[resolved_seat],
            metadata={
                "steer": True,
                "seat_handle": resolved_seat,
                "run_id": resolved_run,
                "turn_id": res.get("turn_id", ""),
            },
        )
        return {**res, "seat_handle": resolved_seat, "run_id": resolved_run, "event_id": ev["event_id"]}

    def _adapter_cancel(self, key: str, active: Dict[str, Any]) -> bool:
        # Provider cancel keys are reused by successive turns on the same seat.
        with active["control_lock"]:
            with self._run_lock:
                if self._active_seats.get(key) is not active:
                    return False
            cancel = getattr(self._adapter_for(active["provider"]), "cancel", None)
            try:
                return bool(cancel and cancel(key))
            except Exception:
                return False

    def _cancel_local(
        self,
        room_id: str,
        run_ids: Set[str],
        seat_handles: Optional[Set[str]] = None,
    ) -> List[str]:
        """Cancel this process's in-flight turns of a room (all runs/seats, or scoped to `run_ids`/`seat_handles`)."""
        norm_seats = {normalize_seat_handle(h) for h in (seat_handles or set())} if seat_handles else None
        with self._run_lock:
            if norm_seats is None and run_ids:
                for entry in self._autopilot_sessions.get(room_id, ()):
                    if entry.get("run_id") in run_ids:
                        entry["cancel_ev"].set()
            targets = {
                rid: info for rid, info in self._inflight_runs.items()
                if info["room_id"] == room_id and rid in run_ids
            }
            for rid, info in targets.items():
                if norm_seats is None:
                    info["cancel_ev"].set()
                    for ev in (info.get("seat_cancel_evs") or {}).values():
                        ev.set()
                    self._cancelled_runs.add(rid)
                else:
                    seat_evs = info.get("seat_cancel_evs") or {}
                    for h in norm_seats:
                        if h in seat_evs:
                            seat_evs[h].set()
                    info.setdefault("cancelled_seats", set()).update(norm_seats)
            active = {
                key: info for key, info in self._active_seats.items()
                if info.get("room_id") == room_id
                and info.get("run_id") in targets
                and (norm_seats is None or info["seat_handle"] in norm_seats)
            }
            serial_targets = [
                (rid, info["serial_lock"], info["pending_serial_seats"], info["serial_cancelled_seats"], info["locale"])
                for rid, info in targets.items()
                if info.get("serial_lock") is not None and info.get("pending_serial_seats")
            ]
        stopped: List[str] = []
        for rid, s_lock, pending_set, cancelled_set, loc in serial_targets:
            with s_lock:
                to_cancel = sorted(pending_set if norm_seats is None else (pending_set & norm_seats))
                for h in to_cancel:
                    pending_set.discard(h)
                    cancelled_set.add(h)
                    self.log.update_run_seat(
                        rid,
                        h,
                        {
                            "status": "cancelled",
                            "error": t("error.cancelled_queued", loc),
                            "activity": "",
                            "duration_ms": 0,
                        },
                    )
                    stopped.append(h)
        done = set()
        for key, info in active.items():
            if self._adapter_cancel(key, info):
                done.add((info["run_id"], key))
                stopped.append(info["seat_handle"])
        pending_runs = set(targets.keys())
        if pending_runs and not self._closed:
            threading.Thread(
                target=self._retry_cancel,
                args=(room_id, pending_runs, done, norm_seats),
                daemon=True,
                name="concile-stop-retry",
            ).start()
        return stopped

    def _retry_cancel(
        self,
        room_id: str,
        run_ids: Set[str],
        done: Set[tuple[str, str]],
        seat_handles: Optional[Set[str]] = None,
        window: float = 15.0,
    ) -> None:
        """Close the Stop race: a turn may register its process/turn-id just after Stop was pressed."""
        end = time.monotonic() + window
        while time.monotonic() < end and not self._closed:
            with self._run_lock:
                pending = {
                    key: info for key, info in self._active_seats.items()
                    if info.get("room_id") == room_id and info.get("run_id") in run_ids
                    and (info["run_id"], key) not in done
                    and (seat_handles is None or info["seat_handle"] in seat_handles)
                }
                alive = any(rid in self._inflight_runs for rid in run_ids)
            if not alive:
                return
            for key, info in pending.items():
                if self._adapter_cancel(key, info):
                    done.add((info["run_id"], key))
            time.sleep(0.2)

    def _ensure_cancel_watcher(self) -> None:
        with self._run_lock:
            if self._closed or (self._cancel_watcher is not None and self._cancel_watcher.is_alive()):
                return
            self._cancel_watcher = threading.Thread(target=self._cancel_watch_loop, daemon=True, name="concile-cancel-watch")
            self._cancel_watcher.start()

    def _cancel_watch_loop(self) -> None:
        """Honour room-wide and seat-targeted Stop requests issued by OTHER host processes sharing concile.db."""
        while not self._closed:
            with self._run_lock:
                inflight = {
                    rid: set(info.get("cancelled_seats") or set())
                    for rid, info in self._inflight_runs.items()
                    if rid not in self._cancelled_runs
                }
                if not self._inflight_runs:
                    self._cancel_watcher = None
                    return
            if inflight:
                try:
                    flagged = self.log.cancel_requested_runs(list(inflight.keys()))
                except Exception:
                    flagged = []
                for item in flagged:
                    try:
                        rid = item["run_id"]
                        if item.get("cancel_all"):
                            self._cancel_local(item["room_id"], run_ids={rid})
                        else:
                            new_seats = set(item.get("cancel_seats") or []) - inflight.get(rid, set())
                            if new_seats:
                                self._cancel_local(item["room_id"], run_ids={rid}, seat_handles=new_seats)
                    except Exception:
                        pass
            time.sleep(0.2)

    def stop_room_run(self, room_id: str, *, seat_handles: Optional[Sequence[str]] = None,
                      run_id: Optional[str] = None) -> Dict[str, Any]:
        room = self.log.get_room(room_id)
        if not room:
            return {"stopped": []}
        norm_seats = [normalize_seat_handle(h) for h in (seat_handles or []) if str(h or "").strip()]
        if not norm_seats:
            with self._run_lock:
                for entry in self._autopilot_sessions.get(room["room_id"], ()):
                    if run_id is None or entry.get("run_id") == run_id:
                        entry["cancel_ev"].set()
        runs = self.log.request_cancel(room["room_id"], seat_handles=norm_seats or None, run_id=run_id)
        stopped = self._cancel_local(
            room["room_id"],
            run_ids=set(runs),
            seat_handles=set(norm_seats) if norm_seats else None,
        )
        # Reap any orphaned/wedged running DB rows that have no live local thread and no living peer owner.
        run_locale = self._effective_locale()
        for rid_cand in runs:
            with self._run_lock:
                is_local = rid_cand in self._inflight_runs
            if is_local:
                continue
            row = self.log.get_run(rid_cand)
            if not row or row.get("status") != "running":
                continue
            owner_pid = int(row.get("owner_pid") or 0)
            if owner_pid != os.getpid() and self.log._pid_alive(owner_pid):
                continue
            states = row.get("seat_states") or {}
            target_set = set(norm_seats) if norm_seats else set(states.keys())
            err_msg = t("error.cancelled_stop", run_locale)
            for h, st in states.items():
                if h in target_set and isinstance(st, dict) and st.get("status") in ("queued", "running", "streaming"):
                    self.log.update_run_seat(rid_cand, h, {"status": "cancelled", "error": err_msg, "activity": ""})
                    stopped.append(h)
            updated = self.log.get_run(rid_cand) or {}
            rem_active = [
                h for h, st in (updated.get("seat_states") or {}).items()
                if isinstance(st, dict) and st.get("status") in ("queued", "running", "streaming")
            ]
            if not rem_active:
                self.log.finish_run(
                    rid_cand,
                    status=self.log._summarize_seat_states_status((updated.get("seat_states") or {}).values()),
                )
        return {"stopped": sorted(set(stopped))}
