"""One queued group conversation. The last seat's completion drives the next turn."""
from __future__ import annotations

import uuid
from typing import Any, Optional

from concile.i18n import t
from concile.log import get_logger
from concile.turns.group import Conversation
from concile.turns.waves import AutopilotSummary, WaveLaunch, WaveRunner, WaveSubmitError

logger = get_logger(__name__)


class GroupChat:
    """Reuse the existing session lease and Stop handling without an Autopilot state machine."""

    auto_mode = "group"
    aborted = False

    def __init__(self, host: Any, root: WaveRunner, *, timeout: Optional[int], explicit_auto_mode: bool):
        ctx = root.ctx
        assert ctx.ap_session is not None
        self.host, self.root, self.session = host, root, ctx.ap_session
        self.room_id, self.locale = ctx.room_id, ctx.run_locale
        self.timeout, self.explicit_auto_mode = timeout, explicit_auto_mode
        self.max_rounds = ctx.ap_max_rounds
        self.summary = AutopilotSummary("group", True, 1, self.max_rounds)
        self.queue = Conversation(ctx.all_enabled_handles)
        self.session.group_question_seq = int((ctx.question_ev or {}).get("seq") or 0)
        # Reserve synchronously. Coordinator jobs can start in a different order.
        self._lane = root.host.seat_locks.get(self.room_id, "#group")
        self._ticket = self._lane.enqueue(ctx.queue_order)
        self._granted = False
        self._resolved = False

    def withdraw(self) -> None:
        self._lane.withdraw(self._ticket)

    def start(self) -> None:
        """Park the whole group without occupying a worker or taking any seat or workspace lease."""
        ctx = self.root.ctx
        self._lane.when_ready(self._ticket, self._resume)
        with ctx.serial_lock:
            if self._resolved:
                return
            ctx.inflight.withdraw_group = self.withdraw
        ctx.inflight.cancel_waiters()  # Stop may have raced registration.
        for handle in self.root.handles[:1] if ctx.serial_chat else self.root.handles:
            self.host.log.coalescer.update_seat(
                ctx.run_id, handle,
                {"activity": t("status.queued_waiting", ctx.run_locale), "queued_note_mode": "both"},
                only_if_status="queued")

    def _resume(self, granted: bool) -> None:
        ctx = self.root.ctx
        with ctx.serial_lock:
            self._resolved = True
            self._granted = granted
            ctx.inflight.withdraw_group = None
            if not ctx.serial_chat:
                ctx.inflight.pending_serial_seats.clear()
            if not granted or ctx.cancel_ev.is_set():
                ctx.inflight.serial_cancelled_seats.update(self.root.handles)
        try:
            self.start_wave(self.root)
        except Exception as exc:
            logger.warning("Group chat failed to start", exc_info=True)
            if isinstance(exc, WaveSubmitError) and exc.submitted:
                return  # The last submitted seat settles the wave and releases the room.
            self.aborted = True
            self._end("seat_error")

    def start_wave(self, wave: WaveRunner) -> None:
        wave.on_settled = self._settled
        wave.start()

    def _stopped(self) -> str:
        if self.host.shutting_down():
            return "shutdown"
        if self.root.ctx.cancel_ev.is_set() or self.session.cancel_ev.is_set():
            return "user_stop"
        return "superseded" if self.session.superseded_ev.is_set() else ""

    def _settled(self, wave: WaveRunner) -> None:
        self.summary.final_run_id = wave.run_id
        self.summary.rounds = wave.round_num
        try:
            reason = self._next(wave)
        except Exception:
            logger.warning("Group handoff refused or unavailable", exc_info=True)
            reason = self._stopped() or "group_blocked"
        if reason:
            self._end(reason)

    def _next(self, wave: WaveRunner) -> str:
        if stopped := self._stopped():
            return stopped
        # Completion order must not choose which peer gets the last allowed turn.
        order = {handle: i for i, handle in enumerate(wave.handles)}
        for result in sorted(wave.ctx.results, key=lambda r: order[r["handle"]]):
            if reason := self.queue.accept(result, serial=wave.ctx.serial_chat):
                return reason
        if not self.queue.pending:
            return "idle"
        if self.max_rounds and wave.round_num >= self.max_rounds:
            return "max_rounds"
        handle = next(iter(self.queue.pending))
        inputs = tuple(self.queue.pending.pop(handle))
        question = self.root.ctx.question_ev
        if question and handle not in self.session.participants:
            inputs = (question["seq"], *inputs)
        with self.host.run_lock:
            if handle not in self.session.participants:
                self.session.participants.append(handle)
        self.host.launch_autopilot_wave(self, WaveLaunch(
            mode="chat", targets=(handle,), round_num=wave.round_num + 1, round_id=f"rnd_{uuid.uuid4().hex[:8]}",
            prompt_override="", in_flight=(), late_results=(), serial_writers=True, stream=False, group_inputs=inputs))
        return ""

    def _end(self, reason: str) -> None:
        self.summary.stop_reason = reason
        try:
            if reason in ("invalid_target", "max_rounds", "group_blocked", "seat_error"):
                self.host.log.append_event(
                    self.room_id, author_seat="user", kind="system_note", content=t("group." + reason, self.locale),
                    metadata={"auto_mode": "group", "reason_code": reason, "resumable": False,
                              "round": self.summary.rounds, "max_rounds": self.max_rounds})
        except Exception:
            logger.warning("Could not save group notice", exc_info=True)
        finally:
            try:
                self.host.end_autopilot_session(self)
            finally:
                if self._granted:
                    self._granted = False
                    self._lane.release()
