"""Active turn steering, adapter cancellation, cancel retry watcher, room stop control, and the room
deletion plan over the persisted barrier (plan Anhang C)."""

from __future__ import annotations

import contextlib
import functools
import os
import re
import threading
import time
from typing import Any, Callable, Dict, Iterator, List, Optional, Sequence, Set, TypeVar, cast

from concile.i18n import t
from concile.providers import registry
from concile.providers.registry import Instance
from concile.redaction import normalize_seat_handle, redact_text
from concile.slash_commands import find_embedded_agy_slash
from concile.log import RateLimiter, get_logger
from concile.turns.effects import AUTOPILOT, SEAT_TURN, RoomDeletionRejected

logger = get_logger(__name__)
_LOG_LIMITER = RateLimiter(30.0)


def _strip_leading_target_mentions(text: str, handles: Sequence[str]) -> str:
    """Remove redundant leading `@handle` prefixes already captured by `handles`."""
    handle_set = {normalize_seat_handle(h) for h in handles if normalize_seat_handle(h)}
    if not handle_set:
        return text.strip()
    rem = text.strip()
    while rem.startswith("@"):
        m = re.match(r"^@([A-Za-z0-9\u4e00-\u9fff][A-Za-z0-9\u4e00-\u9fff._-]{0,63})(?:[:,;]+)?(?:\s+|$)", rem)
        if not m:
            break
        tok = normalize_seat_handle(m.group(1))
        if tok not in handle_set:
            break
        rest = rem[m.end():].lstrip()
        if not rest:
            break
        rem = rest
    return rem



# Upper bound for a room's work to settle before a deletion gives up (`delete_room`; tests inject less).
ROOM_DELETE_IDLE_TIMEOUT_S = 20.0
_IDLE_POLL_S = 0.5  # a deletion wait re-checks shutdown at least this often


class _RoomWork:
    """Process-local room work a room deletion joins before it deletes (plan Anhang C).

    The cross-process part lives in the database: the deletion barrier and every seat turn and Autopilot
    session are effects (`turns/effects.py`), and runs carry their owner. What only this process knows is
    counted here: `admitted` calls inside `room_work_admission` (UI dispatches and every `send_message`,
    which may still write before their run exists) and `executors`, launched run executors (`_execute`,
    which for Autopilot includes the coordinator loop between waves and writes after its run record was
    finalized). `cond` shares the orchestrator's `_run_lock` and is notified when a count shrinks.
    """

    def __init__(self, lock: threading.Lock) -> None:
        self.cond = threading.Condition(lock)
        self.admitted: Dict[str, int] = {}
        self.executors: Dict[str, int] = {}


def _count_add(counter: Dict[str, int], key: str, delta: int) -> None:
    left = counter.get(key, 0) + delta
    if left > 0:
        counter[key] = left
    else:
        counter.pop(key, None)


# Blocker label per lane-effect kind (`room_idle_blockers`).
_EFFECT_LABELS = {SEAT_TURN: "seat_effects", AUTOPILOT: "autopilot_effects"}


_F = TypeVar("_F", bound=Callable[..., Any])


def room_admitted(method: _F) -> _F:
    """Run an orchestrator method that starts room work (keyword `room_id`) under room admission.

    Every caller of the decorated method (UI dispatch, scheduler jobs, slash resumption, interaction
    resumption, autopilot coordinator rounds and rolling waves) is refused with `RoomDeletionRejected`
    before its first write while the room is being deleted, and a deletion waits until every call
    admitted before the fence has returned.
    """

    @functools.wraps(method)
    def _admitted(self: Any, *args: Any, **kwargs: Any) -> Any:
        with self.room_work_admission(str(kwargs.get("room_id") or "")):
            return method(self, *args, **kwargs)

    return cast(_F, _admitted)


class OrchestratorCancelMixin:
    """Active turn steering, adapter cancellation, cancel retry watcher, and room stop control."""

    def _attach_queued_seat_guidance(
        self,
        room_id: str,
        target_handles: Sequence[str],
        text: str,
        *,
        run_id: str = "",
        raw_prompt: str = "",
        locale: Optional[str] = None,
        allow_any_unstarted: bool = False,
    ) -> Optional[Dict[str, Any]]:
        """Attach user guidance to seat(s) still queued before projection in an active run."""
        clean_raw = redact_text(str(text or "").strip())
        if not clean_raw:
            return None
        handles: List[str] = []
        seen: Set[str] = set()
        for raw_h in target_handles:
            nh = normalize_seat_handle(raw_h)
            if nh and nh not in seen:
                seen.add(nh)
                handles.append(nh)
        if not handles:
            return None
        clean = _strip_leading_target_mentions(clean_raw, handles) or clean_raw

        with self._run_lock:
            candidates = [
                (rid_cand, info)
                for rid_cand, info in reversed(list(self._inflight_runs.items()))
                if info.get("room_id") == room_id and (not run_id or rid_cand == run_id)
            ]

        matched_run_id = ""
        matched_info: Optional[Dict[str, Any]] = None
        note_items: List[Dict[str, Any]] = []
        note_counts: Dict[str, int] = {}
        waiting_for = ""
        eff_locale = locale or self._effective_locale()

        for rid_cand, info in candidates:
            s_lock = info.get("serial_lock")
            pending = info.get("unstarted_seats") if allow_any_unstarted else info.get("pending_serial_seats")
            cancelled = info.get("serial_cancelled_seats") or set()
            cancelled_seats = info.get("cancelled_seats") or set()
            cancel_ev = info.get("cancel_ev")
            seat_cancel_evs = info.get("seat_cancel_evs") or {}
            if s_lock is None or pending is None:
                continue
            if cancel_ev is not None and cancel_ev.is_set():
                continue
            with s_lock:
                if not all(
                    h in pending
                    and h not in cancelled
                    and h not in cancelled_seats
                    and not (seat_cancel_evs.get(h) is not None and seat_cancel_evs[h].is_set())
                    for h in handles
                ):
                    continue
                agy_native = info.get("native_slash_handles") or set()
                if any(h in agy_native for h in handles):
                    embedded = find_embedded_agy_slash(clean)
                    if embedded:
                        raise ValueError(
                            f"Embedded slash token `{embedded}` cannot be attached to a queued native Antigravity slash turn."
                        )
                pending_guidance = info.setdefault("pending_guidance", {})
                pub_ev = threading.Event()
                for h in handles:
                    item: Dict[str, Any] = {
                        "text": clean,
                        "seq": 0,
                        "published": pub_ev,
                        "failed": False,
                    }
                    pending_guidance.setdefault(h, []).append(item)
                    note_items.append(item)
                    note_counts[h] = len(pending_guidance[h])
                waiting_for = str(info.get("serial_current_seat") or "").strip()
                eff_locale = str(info.get("locale") or eff_locale)
                matched_run_id = rid_cand
                matched_info = info
                break

        if not matched_run_id or matched_info is None:
            return None

        recips = ", ".join("@" + h for h in handles)
        s_lock = matched_info.get("serial_lock")
        ev: Optional[Dict[str, Any]] = None
        try:
            ev = self.log.append_event(
                room_id,
                author_seat="user",
                kind="system_note",
                content=f"[Queued-Note → {recips}] {clean}",
                target_seats=handles,
                metadata={
                    "queued_guidance": True,
                    "seat_handles": handles,
                    "target_run_id": matched_run_id,
                    "note_body": clean,
                    **({"raw_text": redact_text(str(raw_prompt).strip())} if raw_prompt else {}),
                },
            )
            ev_seq = int(ev.get("seq") or 0)
            if s_lock is not None:
                with s_lock:
                    for item in note_items:
                        item["seq"] = ev_seq
        except Exception:
            if s_lock is not None:
                with s_lock:
                    pg = matched_info.get("pending_guidance") or {}
                    for h in handles:
                        lst = pg.get(h)
                        if lst:
                            pg[h] = [it for it in lst if it not in note_items]
                    for item in note_items:
                        item["failed"] = True
            raise
        finally:
            if note_items:
                note_items[0]["published"].set()

        assert ev is not None
        ev_seq = int(ev.get("seq") or 0)
        if s_lock is not None:
            with s_lock:
                still_pending = (
                    matched_info.get("unstarted_seats")
                    if allow_any_unstarted
                    else matched_info.get("pending_serial_seats")
                ) or set()
                waiting_now = str(matched_info.get("serial_current_seat") or waiting_for).strip()
                updates: List[tuple] = []
                for h in handles:
                    if h in still_pending:
                        cnt = len((matched_info.get("pending_guidance") or {}).get(h) or ()) or note_counts.get(h, 1)
                        if waiting_now and waiting_now != h:
                            act = t("status.queued_serial_peer_noted", eff_locale, seat="@" + waiting_now, count=cnt)
                        else:
                            act = t("status.queued_noted", eff_locale, count=cnt)
                        updates.append((h, act))
            for h, act in updates:
                self.log.coalescer.update_seat(matched_run_id, h, {"activity": act}, only_if_status="queued")

        return {
            "queued": True,
            "run_id": matched_run_id,
            "seat_handles": handles,
            "event_id": ev["event_id"],
            "seq": ev_seq,
            "note_count": note_counts,
        }

    def steer_seat(
        self,
        room_id: str,
        text: str,
        *,
        seat_handle: str = "",
        run_id: str = "",
        expected_turn_id: str = "",
    ) -> Dict[str, Any]:
        """Native mid-turn live steering across Codex, Pi, and OpenCode, plus pre-turn notes for queued seats."""
        clean = redact_text(str(text or "").strip())
        if not clean:
            raise ValueError("`text` must be non-empty.")
        room = self.log.get_room(room_id)
        if room is None:
            raise ValueError(f"Unknown room_id: {room_id}")
        norm_h = normalize_seat_handle(seat_handle) if seat_handle else ""
        cfg = next((c for c in (room.get("seat_configs") or []) if c.get("handle") == norm_h), None) if norm_h else None
        # Without a seat the room-steer instance resolves the running seat itself.
        inst = self._seat_instance(cfg) if cfg else self._room_steer_instance()
        provider = str((cfg or {}).get("provider") or (inst.instance_id if isinstance(inst, Instance) else ""))
        if norm_h:
            queued_res = self._attach_queued_seat_guidance(
                room_id,
                [norm_h],
                clean,
                run_id=run_id,
                allow_any_unstarted=True,
            )
            if queued_res is not None:
                return {
                    "ok": True,
                    "queued": True,
                    "seat_handle": norm_h,
                    "provider": provider,
                    "run_id": queued_res["run_id"],
                    "event_id": queued_res["event_id"],
                    "note_count": queued_res["note_count"].get(norm_h, 1),
                }
        if isinstance(inst, Instance) and inst.capabilities.room_steer:
            return self.steer_codex(
                room_id,
                clean,
                seat_handle=norm_h,
                run_id=run_id,
                expected_turn_id=expected_turn_id,
                instance=inst,
            )
        sess = self.log.get_seat_session(room_id, norm_h) or {} if norm_h else {}
        ext_tid = str(sess.get("external_thread_id") or "")
        run_key = f"{room_id}:{norm_h}" if norm_h else ""
        # Negotiated steering is answered by the agent itself; a provider that never steers fails here.
        if not isinstance(inst, Instance) or inst.capabilities.mid_turn_steering == "never":
            raise ValueError(f"Provider `{provider}` does not support native mid-turn steering.")
        res = registry.steer(inst, clean, room_id=room_id, seat=norm_h, run_id=run_id, run_key=run_key,
                             session_id=ext_tid)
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
        instance: Any = None,
    ) -> Dict[str, Any]:
        """Live steering through a room-steer instance (default: the first default instance with `room_steer`)."""
        clean = redact_text(str(text or "").strip())
        if not clean:
            raise ValueError("`text` must be non-empty.")
        norm_seat = normalize_seat_handle(seat_handle) if str(seat_handle or "").strip() else ""
        inst = instance if instance is not None else self._room_steer_instance()
        if not isinstance(inst, Instance):
            raise ValueError("No provider instance supports room-level live steering.")
        res = registry.steer(inst, clean, room_id=room_id, seat=norm_seat, run_id=run_id, run_key="", session_id="",
                             expected_turn_id=expected_turn_id)
        resolved_seat = str(res.get("seat_handle") or norm_seat or inst.instance_id)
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

    def _room_steer_instance(self) -> Any:
        """The default instance that steers a room without a named seat (`room_steer`), or None."""
        return next(iter(self._default_instances_with(lambda caps: caps.room_steer)), None)

    def _adapter_cancel(self, key: str, active: Dict[str, Any]) -> bool:
        # Provider cancel keys are reused by successive turns on the same seat.
        with active["control_lock"]:
            with self._run_lock:
                if self._active_seats.get(key) is not active:
                    return False
            cancel = getattr(self._adapter_for(active.get("instance") or active["provider"]), "cancel", None)
            try:
                return bool(cancel and cancel(key))
            except Exception:
                logger.debug("adapter cancel failed", exc_info=True)
                return False

    def _cancel_local(
        self,
        room_id: str,
        run_ids: Set[str],
        seat_handles: Optional[Set[str]] = None,
    ) -> List[str]:
        """Cancel this process's in-flight turns of a room (all runs/seats, or scoped to `run_ids`/`seat_handles`)."""
        norm_seats = {normalize_seat_handle(h) for h in (seat_handles or set())} if seat_handles else None
        wakers: List[Any] = []
        effective_run_ids: Set[str] = set(run_ids)
        persisted_rids: Set[str] = set(run_ids)
        targets: Dict[str, Dict[str, Any]] = {}
        active: Dict[str, Dict[str, Any]] = {}
        serial_targets: List[Any] = []
        for attempt in range(4):
            to_persist: Set[str] = set()
            with self._run_lock:
                if norm_seats is None and effective_run_ids:
                    for entry in self._autopilot_sessions.get(room_id, ()):
                        raw_rids = entry.get("run_ids")
                        if isinstance(raw_rids, set):
                            entry_rids = set(raw_rids)
                        else:
                            entry_rids = {entry["run_id"]} if entry.get("run_id") else set()
                        if entry_rids & effective_run_ids:
                            effective_run_ids.update(entry_rids)
                            to_persist.update(r for r in entry_rids if r and r not in persisted_rids)
                if to_persist and attempt < 3:
                    pass
                else:
                    if norm_seats is None and effective_run_ids:
                        for entry in self._autopilot_sessions.get(room_id, ()):
                            raw_rids = entry.get("run_ids")
                            if isinstance(raw_rids, set):
                                entry_rids = set(raw_rids)
                            else:
                                entry_rids = {entry["run_id"]} if entry.get("run_id") else set()
                            if entry_rids & effective_run_ids:
                                entry["cancel_ev"].set()
                                cb = entry.get("wakeup_cb")
                                if callable(cb):
                                    wakers.append(cb)
                    targets = {
                        rid: info for rid, info in self._inflight_runs.items()
                        if info["room_id"] == room_id and rid in effective_run_ids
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
                        (
                            rid,
                            info["serial_lock"],
                            info.get("pending_serial_seats"),
                            info.get("unstarted_seats"),
                            info.get("pending_guidance"),
                            info["serial_cancelled_seats"],
                            info["locale"],
                        )
                        for rid, info in targets.items()
                        if info.get("serial_lock") is not None
                        and (info.get("pending_serial_seats") or info.get("unstarted_seats"))
                    ]
                    break
            for extra_rid in sorted(to_persist):
                try:
                    self.log.request_cancel(room_id, run_id=extra_rid)
                except Exception:
                    logger.debug("could not request cancel of a related run", exc_info=True)
                persisted_rids.add(extra_rid)
        for cb in wakers:
            try:
                cb()
            except Exception:
                if _LOG_LIMITER.allow("cancel waker failed"):
                    logger.debug("cancel waker failed", exc_info=True)
        stopped: List[str] = []
        for rid, s_lock, pending_set, unstarted_set, p_guidance, cancelled_set, loc in serial_targets:
            cancel_patches: List[str] = []
            with s_lock:
                if unstarted_set:
                    to_unstart = list(unstarted_set if norm_seats is None else (unstarted_set & norm_seats))
                    for h in to_unstart:
                        unstarted_set.discard(h)
                        if p_guidance is not None:
                            p_guidance.pop(h, None)
                if pending_set:
                    to_cancel = sorted(pending_set if norm_seats is None else (pending_set & norm_seats))
                    for h in to_cancel:
                        pending_set.discard(h)
                        cancelled_set.add(h)
                        cancel_patches.append(h)
            for h in cancel_patches:
                self.log.coalescer.update_seat(
                    rid,
                    h,
                    {
                        "status": "cancelled",
                        "error": t("error.cancelled_queued", loc),
                        "activity": "",
                        "queued_note_mode": "",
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
                    if _LOG_LIMITER.allow("cancel watcher could not read cancel requests"):
                        logger.warning("cancel watcher could not read cancel requests", exc_info=True)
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
                        if _LOG_LIMITER.allow("cancel watcher failed to propagate a cancel"):
                            logger.warning("cancel watcher failed to propagate a cancel", exc_info=True)
            time.sleep(0.2)

    # ------------------------------------------------------------------ room deletion (barrier plan, Anhang C)
    def _room_work_locked(self) -> _RoomWork:
        """Process-local room work counters. Caller holds `_run_lock`.

        Created on first use because the orchestrator constructor lives outside this mixin; never persisted.
        """
        work: Optional[_RoomWork] = getattr(self, "_room_work", None)
        if work is None:
            work = _RoomWork(self._run_lock)
            self._room_work = work
        return work

    @contextlib.contextmanager
    def room_work_admission(self, room_id: str) -> Iterator[None]:
        """Admit one piece of room work; refuse it while the room is under its deletion barrier.

        Admitted calls are counted, so a deletion waits until every call that passed this check before the
        barrier rose has returned (a run it creates afterwards is refused by `create_run` itself).
        """
        rejected = self.is_room_deleting(room_id)
        if not rejected:
            with self._run_lock:
                _count_add(self._room_work_locked().admitted, room_id, 1)
        if rejected:
            raise RoomDeletionRejected(t("dispatch.app.room_deleting", self._effective_locale(), room=room_id))
        try:
            yield
        finally:
            with self._run_lock:
                work = self._room_work_locked()
                _count_add(work.admitted, room_id, -1)
                work.cond.notify_all()

    def begin_room_deletion(self, room_id: str) -> bool:
        """Raise the room's `room.delete` barrier. False when a deletion of the room is already in progress."""
        return self.effects.open_barrier(room_id) is not None

    def end_room_deletion(self, room_id: str) -> None:
        """Lift this process's barrier of the room (the deletion gave up); the room accepts work again."""
        self.effects.lift_barrier(room_id)

    def is_room_deleting(self, room_id: str) -> bool:
        return self.effects.barrier(room_id) is not None

    def _track_room_executor(self, room_id: str) -> None:
        """Count a launched run executor of `room_id` until `_release_room_executor`."""
        with self._run_lock:
            _count_add(self._room_work_locked().executors, room_id, 1)

    def _release_room_executor(self, room_id: str) -> None:
        with self._run_lock:
            work = self._room_work_locked()
            _count_add(work.executors, room_id, -1)
            work.cond.notify_all()

    def _room_idle_blockers_locked(self, room_id: str) -> List[str]:
        """Process-local room work that can still write into `room_id`. Caller holds `_run_lock`."""
        work = self._room_work_locked()
        counts = (("admitted_calls", work.admitted.get(room_id, 0)), ("run_executors", work.executors.get(room_id, 0)))
        return [f"{name}={n}" for name, n in counts if n]

    def room_idle_blockers(self, room_id: str) -> List[str]:
        """Diagnostic labels (`name=count`) of the room work `wait_room_idle` still waits for."""
        with self._run_lock:
            labels = self._room_idle_blockers_locked(room_id)
        effects = self.effects.room_blockers(room_id)
        labels += [f"{_EFFECT_LABELS.get(kind, kind)}={n}" for kind, n in sorted(effects.items())]
        live = sum(1 for pid in self._running_run_owners(room_id).values() if self.log._pid_alive(pid))
        return labels + ([f"running_runs={live}"] if live else [])

    def _room_has_live_writer(self, room_id: str) -> bool:
        """True while a persisted `running` run of the room may still have a live executor.

        Rows owned by this process count even without an `_inflight_runs` entry: a call admitted just
        before the barrier rose persists its run before registering (or refusing) it locally. Only
        rows whose owner process is gone (the same rows the orphan reaper in `stop_room_run` finalizes)
        have no writer left and do not block deletion.
        """
        return any(self.log._pid_alive(pid) for pid in self._running_run_owners(room_id).values())

    def _running_run_owners(self, room_id: str) -> Dict[str, int]:
        """`run_id -> owner_pid` of the room's `running` runs.

        `owner_pid` is not part of the public run projection (`_runs_from_rows`), so it is read directly.
        """
        with self.log._read() as conn:
            rows = conn.execute(
                "SELECT run_id, owner_pid FROM runs WHERE room_id = ? AND status = 'running'", (room_id,)
            ).fetchall()
        return {str(row["run_id"]): int(row["owner_pid"] or 0) for row in rows}

    def wait_room_idle(self, room_id: str, timeout: float) -> bool:
        """Block until nothing can still write into `room_id`, or `timeout` seconds elapse (or shutdown).

        Local work (admitted calls, run executors) is awaited on the work condition; then the open lane
        effects of the room (seat turns of every wave and Autopilot coordinators of every process; those of
        gone owners are settled on the way) and its `running` runs with a live owner, through the event
        log change notification (local commits + SQLite `data_version`). A barrier does not wait for
        itself. Returns True when the room is idle, False on timeout.
        """
        deadline = time.monotonic() + max(0.0, float(timeout))
        while not self._closed:
            # Take the change token before inspecting state so a commit in between is not missed.
            token = self.log.change_token()
            with self._run_lock:
                if self._room_idle_blockers_locked(room_id):
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        return False
                    self._room_work_locked().cond.wait(min(remaining, _IDLE_POLL_S))
                    continue
            if not self.effects.room_blockers(room_id) and not self._room_has_live_writer(room_id):
                return True
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            self.log.wait_for_change(token, min(remaining, _IDLE_POLL_S))
        return False

    def delete_room(self, room_id: str, *, timeout: float = ROOM_DELETE_IDLE_TIMEOUT_S) -> List[str]:
        """Delete a room as a plan over its `room.delete` barrier (plan Anhang C); returns cleanup errors.

        1. Raise the barrier: from now on no run of the room is created and no seat turn or Autopilot session
           claims its effect (in this or any other process). 2. Stop: cancel queued effects, stop every run
           and Autopilot session of the room. 3. Wait (<= `timeout`) until the seat effects of all waves, the
           coordinator effects, the room's runs and the local executors settled, then claim the barrier.
           4. Delete. On timeout the barrier is lifted, the room stays intact and `RoomDeletionRejected`
           reports it busy. A crash leaves the barrier open: start-up recovery replays the deletion.
        """
        effect_id = self.effects.open_barrier(room_id)
        if effect_id is None:
            raise RoomDeletionRejected(t("dispatch.app.room_deleting", self._effective_locale(), room=room_id))
        try:
            return self._run_room_deletion(room_id, effect_id, timeout)
        except BaseException:
            self.effects.lift_barrier(room_id, effect_id)
            raise

    def _run_room_deletion(self, room_id: str, effect_id: str, timeout: float) -> List[str]:
        self.stop_room_run(room_id)
        deadline = time.monotonic() + max(0.0, float(timeout))
        while True:
            if not self.wait_room_idle(room_id, max(0.0, deadline - time.monotonic())):
                logger.warning("Room deletion aborted: room %s did not become idle within %.1f s (pending: %s)",
                               room_id, timeout, ", ".join(self.room_idle_blockers(room_id)) or "runs of live peer processes")
                raise RoomDeletionRejected(t("dispatch.app.room_delete_busy", self._effective_locale(), room=room_id,
                                             seconds=f"{timeout:g}"))
            if self.effects.claim_barrier(room_id, effect_id):
                break
        cleanup_errors: List[str] = []
        try:
            self.worktrees.prune_worktrees(room_id)
        except Exception as exc:
            logger.warning("Worktree prune failed during deletion of room %s", room_id, exc_info=True)
            cleanup_errors.append(f"worktrees: {redact_text(str(exc))[:200]}")
        self.log.delete_room(room_id)  # the room's effects, its barrier included, go with it
        for step, cleanup in (("seat_locks", self.evict_room_locks),
                              ("attachments", self.attachments.cleanup_room_attachments)):
            try:
                cleanup(room_id)
            except Exception as exc:
                logger.warning("Cleanup step %s failed after deletion of room %s", step, room_id, exc_info=True)
                cleanup_errors.append(f"{step}: {redact_text(str(exc))[:200]}")
        return cleanup_errors

    def _replay_room_deletion(self, effect: Dict[str, Any]) -> None:
        """`EffectWorker` handler: finish a deletion whose owner is gone (crash or shutdown mid-deletion)."""
        room_id = str(effect["room_id"])
        logger.info("Replaying the interrupted deletion of room %s (effect %s)", room_id, effect["effect_id"])
        try:
            errors = self._run_room_deletion(room_id, str(effect["effect_id"]), ROOM_DELETE_IDLE_TIMEOUT_S)
        except Exception:
            logger.warning("Replayed deletion of room %s failed; its barrier is lifted and the room stays",
                           room_id, exc_info=True)
            self.effects.lift_barrier(room_id, str(effect["effect_id"]))
            return
        logger.info("Replayed deletion of room %s finished%s", room_id,
                    f" (cleanup errors: {'; '.join(errors)})" if errors else "")

    def stop_room_run(self, room_id: str, *, seat_handles: Optional[Sequence[str]] = None,
                      run_id: Optional[str] = None) -> Dict[str, Any]:
        room = self.log.get_room(room_id)
        if not room:
            return {"stopped": [], "stopped_run_ids": []}
        norm_seats = [normalize_seat_handle(h) for h in (seat_handles or []) if str(h or "").strip()]
        sibling_ap_rids: Set[str] = set()
        if not norm_seats and run_id is not None:
            with self._run_lock:
                for entry in self._autopilot_sessions.get(room["room_id"], ()):
                    raw_rids = entry.get("run_ids")
                    if isinstance(raw_rids, set):
                        entry_rids = set(raw_rids)
                    else:
                        entry_rids = {entry["run_id"]} if entry.get("run_id") else set()
                    if run_id in entry_rids:
                        sibling_ap_rids.update(entry_rids)
        runs = self.log.request_cancel(room["room_id"], seat_handles=norm_seats or None, run_id=run_id)
        if not norm_seats and sibling_ap_rids:
            for sib_rid in sorted(sibling_ap_rids):
                if sib_rid and sib_rid != run_id:
                    for r_extra in self.log.request_cancel(room["room_id"], seat_handles=None, run_id=sib_rid):
                        if r_extra not in runs:
                            runs.append(r_extra)
        if not norm_seats:
            stop_wakers: List[Any] = []
            runs_set = set(runs)
            for _ in range(3):
                late_sibs: Set[str] = set()
                with self._run_lock:
                    for entry in self._autopilot_sessions.get(room["room_id"], ()):
                        raw_rids = entry.get("run_ids")
                        if isinstance(raw_rids, set):
                            entry_rids = set(raw_rids)
                        else:
                            entry_rids = {entry["run_id"]} if entry.get("run_id") else set()
                        if run_id is None or run_id in entry_rids or bool(entry_rids & runs_set):
                            missing = {r for r in entry_rids if r and r not in runs_set}
                            if missing:
                                late_sibs.update(missing)
                                continue
                            entry["cancel_ev"].set()
                            cb = entry.get("wakeup_cb")
                            if callable(cb):
                                stop_wakers.append(cb)
                if not late_sibs:
                    break
                for sib_rid in sorted(late_sibs):
                    for r_extra in self.log.request_cancel(room["room_id"], seat_handles=None, run_id=sib_rid):
                        if r_extra not in runs:
                            runs.append(r_extra)
                    runs_set.add(sib_rid)
            for cb in stop_wakers:
                try:
                    cb()
                except Exception:
                    if _LOG_LIMITER.allow("stop waker failed"):
                        logger.debug("stop waker failed", exc_info=True)
        stopped = self._cancel_local(
            room["room_id"],
            run_ids=set(runs),
            seat_handles=set(norm_seats) if norm_seats else None,
        )
        # Reap any orphaned/wedged running DB rows that have no live local thread and no living peer owner.
        run_locale = self._effective_locale()
        owners = self._running_run_owners(room["room_id"]) if runs else {}
        for rid_cand in runs:
            with self._run_lock:
                is_local = rid_cand in self._inflight_runs
            if is_local:
                continue
            row = self.log.get_run(rid_cand)
            if not row or row.get("status") != "running":
                continue
            owner_pid = owners.get(rid_cand, 0)
            if owner_pid != os.getpid() and self.log._pid_alive(owner_pid):
                continue
            states = row.get("seat_states") or {}
            target_set = set(norm_seats) if norm_seats else set(states.keys())
            err_msg = t("error.cancelled_stop", run_locale)
            for h, st in states.items():
                if h in target_set and isinstance(st, dict) and st.get("status") in ("queued", "running", "streaming"):
                    self.log.coalescer.update_seat(rid_cand, h, {"status": "cancelled", "error": err_msg, "activity": ""})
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
        return {"stopped": sorted(set(stopped)), "stopped_run_ids": list(runs)}
