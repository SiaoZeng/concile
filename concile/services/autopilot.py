"""Autopilot sessions (`AutopilotService`, plan task 4D, delta sota-1.2 row 4D).

The service owns the session registry (room -> live `AutopilotSession`s, guarded by `RunRegistry.lock`) and
is the host of every `turns/coordinator.AutopilotCoordinator` (`AutopilotHost` there): it creates a session's
coordinator for the root wave the turn engine opened, launches each further wave the coordinator decides
(through the `WaveOpener` port, never through `send_message`) and ends the session (unlist, settle its
`room.autopilot` effect, release the room executor). Stop, shutdown and provider continuations reach the
sessions through the `AutopilotSessions` port.
"""

from __future__ import annotations

import math
import os
import threading
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple, Union

from concile.autopilot import DEFAULT_ROLLING_GRACE_S
from concile.event_log_rooms import RoomNotFoundError
from concile.i18n import t
from concile.log import get_logger
from concile.providers import registry
from concile.providers.registry import Instance
from concile.redaction import redact_text
from concile.services.ports import Instances, RoomWork, SeatScopes, WaveOpener
from concile.services.runtime import Executors, RunRegistry, ShutdownGate, effective_locale, settle_effect
from concile.turns.coordinator import AutopilotCoordinator, SteeringEvidence
from concile.turns.group_chat import GroupChat
from concile.turns.effects import RoomDeletionRejected, autopilot_outcome
from concile.turns.group import permits_peer
from concile.turns.plan import SendCommand, route_send
from concile.turns.waves import AutopilotSession, WaveLaunch, WaveRunner, WaveSpec

logger = get_logger(__name__)


def _delay_seconds(raw: Any, default: float) -> float:
    """Keep invalid or unrepresentable durations off the shared deadline clock."""
    if raw is None or raw == "":
        return default
    try:
        seconds = float(raw)
    except (TypeError, ValueError, OverflowError):
        logger.warning("invalid Autopilot delay, using %s seconds", default, exc_info=True)
        return default
    if math.isfinite(seconds) and 0 <= seconds < threading.TIMEOUT_MAX:
        return seconds
    logger.warning("Autopilot delay outside supported range, using %s seconds", default)
    return default


def peer_wait_seconds() -> float:
    """Zero disables escalation without disabling live steering."""
    return _delay_seconds(os.environ.get("CONCILE_AUTOPILOT_DISCUSS_WAIT_S"), 900.0)


class AutopilotService:
    """Autopilot session registry and the host of the event-driven Autopilot coordinators."""

    def __init__(self, log: Any, *, scheduler: Any, effects: Any, runs: RunRegistry, gate: ShutdownGate,
                 executors: Executors, scopes: SeatScopes, room_work: RoomWork, waves: WaveOpener, instances: Instances) -> None:
        self.log = log
        self.scheduler = scheduler
        self.effects = effects
        self._runs = runs
        self._gate = gate
        self._executors = executors
        self._scopes = scopes
        self._room_work = room_work
        self._waves = waves
        self._instances = instances
        self._sessions: Dict[str, List[AutopilotSession]] = {}  # under `runs.lock`
        # Grace window override in seconds (None: `CONCILE_AUTOPILOT_ROLLING_GRACE_S`, else the default).
        self.rolling_grace_s: Optional[float] = None
        # Test observation of coordinator transitions: `hook(coordinator, transition, info)`.
        self.transition_hook: Optional[Callable[[Any, Any, Dict[str, Any]], None]] = None
        admission = getattr(scheduler, "admission", None)
        if admission is not None:
            # A drain stops every session (`shutting_down`): wake the coordinators instead of letting them notice
            # it at their next seat completion or the end of a grace window.
            admission.on_drain(self.wake_sessions)

    # ------------------------------------------------------------------ coordinator host (`AutopilotHost`)

    @property
    def run_lock(self) -> Any:
        return self._runs.lock

    @property
    def coord_pool(self) -> Any:
        return self._executors.coord

    @property
    def closed(self) -> bool:
        return self._gate.closed

    def shutting_down(self) -> bool:
        """True once `close()` started or the worker drains; Autopilot then stops with reason `shutdown`."""
        admission = getattr(self.scheduler, "admission", None)
        return bool(self._gate.closed or (admission is not None and admission.is_draining()))

    def seat_execution_scope(self, room: Dict[str, Any], seat: Dict[str, Any]) -> Tuple[str, str]:
        return self._scopes.seat_execution_scope(room, seat)

    def resolve_rolling_grace_s(self) -> float:
        """Return coalesce grace window (seconds) before rolling idle Autopilot peers past a slow seat."""
        raw = self.rolling_grace_s
        if raw is None:
            raw = os.environ.get("CONCILE_AUTOPILOT_ROLLING_GRACE_S")
        return _delay_seconds(raw, DEFAULT_ROLLING_GRACE_S)

    def steer_peer(self, room_id: str, handle: str, run_id: str, text: str,
                   stopped: Callable[[], bool]) -> Optional[SteeringEvidence]:
        """Bind the send to the original turn. SeatTurn.release holds this same lock until unregister."""
        key = f"{room_id}:{handle}"
        with self._runs.steering_target(key, handle, run_id) as instance_id:
            if not instance_id:
                return None
            inst = self._instances.instance(instance_id)
            if (not isinstance(inst, Instance) or not registry.native_steering(inst)
                    or not callable(getattr(inst.adapter, "steer_turn", None)) or stopped()):
                return None
            # The run key is scoped to this locked seat. Never fall back to a room or a cached session.
            reply = registry.steer(inst, redact_text(text), room_id=room_id, seat=handle,
                                   run_id=run_id, run_key=key, session_id="")
            if reply.get("ok") is not True or reply.get("steered") is False:
                return None
            # The synchronous steering RPCs return only after the provider accepts the request.
            # A locally enqueued prompt has weaker evidence and must keep the request pending.
            evidence = reply.get("steering_evidence", "transport_accepted")
            return evidence if evidence in ("queued", "transport_accepted") else None

    def submit_peer(self, send: Callable[[], None]) -> None:
        """Provider I/O must not occupy a coordinator worker or the shared deadline clock."""
        self._executors.seat.submit(send)

    def launch_autopilot_wave(self, coordinator: Union[GroupChat, AutopilotCoordinator], launch: WaveLaunch) -> WaveRunner:
        """Open and start the next wave of an Autopilot session (the coordinator's decision; no user message)."""
        self._gate.raise_if_closed()  # `close()` admits no further wave
        room_id = coordinator.room_id
        with self._room_work.room_work_admission(room_id):
            room = self.log.get_room(room_id)
            if room is None:
                raise RoomNotFoundError(t("room.not_found", effective_locale(self.log), room=room_id))
            if launch.group_inputs:
                root = coordinator.root.ctx
                handle, = launch.targets
                original = root.dispatch_policy_hashes.get(handle)
                if (not original or coordinator.session.cancel_ev.is_set() or coordinator.session.superseded_ev.is_set()
                        or (not coordinator.explicit_auto_mode and room.get("auto_mode") != "group")
                        or not permits_peer(root.room, room, handle, coordinator.root.handles)
                        or original != self._scopes.compute_seat_policy_hash(room_id, handle, room=room)):
                    raise ValueError(t("group.group_blocked", coordinator.locale))
            cmd = SendCommand(
                prompt="", mode=launch.mode, explicit_targets=launch.targets, timeout=coordinator.timeout,
                auto_mode=coordinator.auto_mode, autopilot_round=launch.round_num,
                autopilot_max_rounds=coordinator.max_rounds, continues_autopilot=True,
                serial_writers_override=launch.serial_writers,
            )
            route = route_send(cmd, None, room["seat_configs"], locale=effective_locale(self.log))
            locale = effective_locale(self.log)
            if not route.targets:
                raise ValueError(t("error.no_active_seats", locale))
            if self._room_work.is_room_deleting(room_id):
                raise RoomDeletionRejected(t("dispatch.app.room_deleting", locale, room=room_id))
            wave = self._waves.open_wave(WaveSpec(
                room=room, room_id=room_id, locale=locale, cmd=cmd, route=route, targets=list(route.targets),
                request=("", room_id), ap_session=coordinator.session, round_id=launch.round_id,
                group_inputs=launch.group_inputs, prompt_override=launch.prompt_override, in_flight=launch.in_flight,
                late_results=launch.late_results, stream=launch.stream,
            ))
            coordinator.start_wave(wave)
        return wave

    def notify_confirmed_work(self, room_id: str, run_id: str, item_id: str) -> None:
        """Only a user confirmation can wake an idle peer before the source turn ends."""
        with self._runs.lock:
            session = next((s for s in self.sessions_locked(room_id) if run_id in s.run_ids), None)
            if not session or session.cancel_ev.is_set() or session.superseded_ev.is_set():
                return
            wake = session.wakeup_cb
            if wake:
                session.confirmed_work[item_id] = run_id
        if wake:
            wake()

    def wake_sessions(self) -> None:
        """Re-enter every coordinator of this process (`wakeup_cb`), e.g. when the worker starts to drain."""
        with self._runs.lock:
            wakers = [entry.wakeup_cb for entry in self.all_sessions_locked() if entry.wakeup_cb is not None]
        for waker in wakers:
            try:
                waker()
            except Exception:
                logger.warning("autopilot: waking a coordinator failed", exc_info=True)

    def end_autopilot_session(self, coordinator: Union[GroupChat, AutopilotCoordinator]) -> None:
        """The coordinator reached DONE: unlist the session, settle its effect, release the root run."""
        ctx = coordinator.root.ctx
        try:
            with self._runs.lock:
                self.unlist_locked(ctx.room_id, coordinator.session)
            status, error = autopilot_outcome(coordinator.summary.stop_reason,
                                              stopped=coordinator.session.cancel_ev.is_set(),
                                              aborted=coordinator.aborted)
            settle_effect(self.effects, ctx.admission_effect_id, status, error)
            ctx.done_ev.set()
        finally:
            self._room_work.release_room_executor(ctx.room_id)

    # ------------------------------------------------------------------ session registry (turn engine)

    def coordinator_for(self, wave: WaveRunner, *, timeout: Optional[int], explicit_auto_mode: bool) -> Union[GroupChat, AutopilotCoordinator]:
        """The coordinator of the session whose root wave `wave` is (started by the turn engine's dispatch job)."""
        if wave.ctx.group_chat:
            return GroupChat(self, wave, timeout=timeout, explicit_auto_mode=explicit_auto_mode)
        return AutopilotCoordinator(self, wave, timeout=timeout, explicit_auto_mode=explicit_auto_mode,
                                     peer_wait_s=peer_wait_seconds())

    def sibling_multi_autopilot(self, room_id: str, targets: Sequence[Dict[str, Any]]) -> bool:
        """Whether a live multi-seat Autopilot session runs seats of the room outside `targets`.

        A 1-seat session must not start beside it (split-brain `quorum_done`); `plan_round` decides.
        """
        tgt_set = {c["handle"] for c in targets}
        with self._runs.lock:
            return any(
                len(prev.participants) > 1
                and not prev.cancel_ev.is_set()
                and not prev.superseded_ev.is_set()
                and any(
                    info.get("room_id") == room_id and info.get("seat_handle") not in tgt_set
                    for info in self._runs.active_seats.values()
                )
                for prev in self._sessions.get(room_id, ())
            )

    def supersede_and_list_locked(self, room_id: str, session: AutopilotSession) -> List[Callable[[], None]]:
        """List a new session root; mark the room's older sessions superseded. Returns their wakers to call
        outside the lock. Caller holds `runs.lock`."""
        wakers: List[Callable[[], None]] = []
        # Mark prior autopilot sessions as superseded (never `cancel_ev`!) so active
        # turns finish cleanly without spurious `turn/interrupt` or false `user_stop`.
        for prev_ap in self._sessions.get(room_id, ()):
            prev_ap.superseded_ev.set()
            if prev_ap.wakeup_cb is not None:
                wakers.append(prev_ap.wakeup_cb)
        self._sessions.setdefault(room_id, []).append(session)
        return wakers

    def unlist_locked(self, room_id: str, session: AutopilotSession) -> None:
        """Remove an ended or never-started session. Caller holds `runs.lock`."""
        ap_list = self._sessions.get(room_id)
        if ap_list and session in ap_list:
            ap_list.remove(session)
        if ap_list is not None and not ap_list:
            self._sessions.pop(room_id, None)

    # ------------------------------------------------------------------ `AutopilotSessions` (stop, shutdown, continuations)

    def sessions_locked(self, room_id: str) -> Sequence[AutopilotSession]:
        """The room's listed sessions (oldest first). Caller holds `runs.lock`."""
        return self._sessions.get(room_id, ())

    def all_sessions_locked(self) -> List[AutopilotSession]:
        """Every listed session of this process. Caller holds `runs.lock`."""
        return [entry for entries in self._sessions.values() for entry in entries]

    def running_session(self, room_id: str) -> Tuple[Optional[AutopilotSession], str]:
        """The room's live session (neither stopped nor superseded) and its current run id, if any."""
        with self._runs.lock:
            for entry in reversed(self._sessions.get(room_id) or ()):
                if entry.cancel_ev.is_set() or entry.superseded_ev.is_set():
                    continue
                return entry, entry.run_id
        return None, ""

    def note_late_continuation(self, session: AutopilotSession, handle: str) -> None:
        """A continuation of `handle` reached the room: every other participant's next turn lists it."""
        with self._runs.lock:
            pending = session.late_continuations
            for peer in session.participants:
                if peer != handle:
                    sources = pending.setdefault(peer, [])
                    if handle not in sources:
                        sources.append(handle)

    def take_late_continuations(self, session: Optional[AutopilotSession], handle: str) -> List[str]:
        """Pop the seats whose continuation reached the room since `handle`'s last Autopilot turn.

        Consumed once per receiving seat when its next Autopilot turn builds its instruction, where
        they join the wave's `late_result_handles` (see `InteractionService.handle_provider_continuation`).
        """
        if session is None:
            return []
        with self._runs.lock:
            sources = session.late_continuations.pop(handle, [])
        return [h for h in sources if h != handle]
