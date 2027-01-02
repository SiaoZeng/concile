"""Multi-seat turn dispatch, streaming execution, dissent checks, and workflow step handoffs (`TurnService`,
plan task 4D).

`TurnService.send_message` is the turn engine: resolve -> plan (`turns/plan.py`) -> `open_wave` ->
`_dispatch_wave`. The service is the host of its `WaveRunner`s and `SeatTurn`s: they reach its collaborators
through its public attributes (`runs`, `executors`, `instances`, `scopes`, `goals`, `interactions`, `autopilot`,
`heartbeat`, `seat_locks`, `log`, `ledger`, `effects`, `workflows`, `worktrees`, `owner_id`), each typed by its
port. Slash commands, `/goal` control, Stop and steering are other services' behavior behind ports.
"""

from __future__ import annotations

import functools
import json
import os
import re
import threading
import time
import uuid
from contextlib import nullcontext
from operator import attrgetter
from typing import Any, Callable, Dict, List, NoReturn, Optional, Sequence, Tuple, Union

from concile.autopilot import (
    recheck_on_cold_resume,
    should_auto_compact,
    with_compact_baseline,
    with_compact_failure_cooldown,
)
from concile.dispatch_models import SendRequest
from concile.event_log_rooms import RoomNotFoundError
from concile.execution_ledger import (
    LeaseConflictError,
    LeaseError,
    StaleInteractionError,
    StaleLeaseOwnerError,
    TERMINAL_GOAL_STATUSES,
    session_lease_key,
)
from concile.i18n import error_text, keyed_error, t, use_locale
from concile.ledger_common import check_goal_budget_exhausted
from concile.work_checks import WorkItemError, verify_check
from concile.orchestrator_common import strip_leading_target_mentions
from concile.providers import registry
from concile.providers.base import SeatRef, SteerUnsupported, TurnCallbacks, TurnInput
from concile.providers.context_policy import context_profile
from concile.providers.registry import Instance
from concile.redaction import TurnCancelledError, redact_text
from concile.services.ports import (
    Autopilot,
    Goals,
    Instances,
    Interactions,
    RoomControl,
    RoomWork,
    SeatScopes,
    SlashCatalog,
    SlashCommands,
)
from concile.services.runtime import (
    Executors,
    LeaseHeartbeat,
    RunRegistry,
    SeatLocks,
    ShutdownGate,
    effective_locale,
    settle_effect,
)
from concile.turns.coordinator import AutopilotCoordinator
from concile.turns.group_chat import GroupChat
from concile.turns.effects import RoomDeletionRejected
from concile.turns.plan import (
    ROUTE_STOP,
    SESSION_CONTINUE,
    SESSION_START,
    CommandRoute,
    RoundPlan,
    RoundState,
    SeatFacts,
    SendCommand,
    embedded_native_slash_rejection,
    needs_verifier_probe,
    plan_round,
    plan_timeouts,
    route_send,
)
from concile.slash import registry as slash_registry
from concile.slash.skills import read_workspace_skill
from concile.slash_commands import parse_slash_command, validate_slash_dispatch
from concile.turns.seat_turn import SeatTurn, SeatTurnRequest, dispatch_policy_current
from concile.turns.waves import (
    AutopilotSession,
    InflightRun,
    WaveContext,
    WaveKind,
    WaveRunner,
    WaveSpec,
    WaveSubmitError,
)
from concile.workflow import kinds as workflow_kinds
from concile.workflow.store import WorkflowError
from concile.workspace_evidence import capture_workspace_anchor
from concile.worktree_manager import WorktreeError
from concile.log import get_logger

logger = get_logger(__name__)

# Capability predicates for `Instances.seat_has`.
_USD_BUDGET = attrgetter("usd_budget")
_EXPANDS_SLASH = attrgetter("native_slash_expansion")


class TurnService:
    """Multi-seat turn dispatch, streaming execution, dissent checks, and workflow step handoffs."""

    def __init__(self, log: Any, *, ledger: Any, effects: Any, workflows: Any, worktrees: Any, attachments: Any,
                 owner_id: str, runs: RunRegistry, gate: ShutdownGate, executors: Executors, heartbeat: LeaseHeartbeat,
                 seat_locks: SeatLocks, instances: Instances, scopes: SeatScopes, room_work: RoomWork,
                 rooms: RoomControl, autopilot: Autopilot, goals: Goals, interactions: Interactions,
                 slash: SlashCommands, catalog: SlashCatalog) -> None:
        # Turn-engine host contract (`WaveRunner`, `SeatTurn`): public collaborators.
        self.log = log
        self.ledger = ledger
        self.effects = effects
        self.workflows = workflows
        self.worktrees = worktrees
        self.attachments = attachments
        self.owner_id = owner_id
        self.runs = runs
        self.executors = executors
        self.heartbeat = heartbeat
        self.seat_locks = seat_locks
        self.instances = instances
        self.scopes = scopes
        self.autopilot = autopilot
        self.goals = goals
        self.interactions = interactions
        self._gate = gate
        self._room_work = room_work
        self._rooms = rooms
        self._slash = slash
        self._catalog = catalog

    def maybe_auto_compact_seat(
        self,
        *,
        room: Dict[str, Any],
        cfg: Dict[str, Any],
        sess: Dict[str, Any],
        ext_tid: str,
        run_id: str,
        run_key: str,
        seat_ws: str,
        access_mode: str,
        timeout_s: int,
        run_locale: str,
        guard: Any,
        on_status: Any,
        cancellation_requested: Any,
    ) -> None:
        """Automatically compact a native-compaction seat pre-turn when context usage crosses threshold."""
        if not bool(room.get("auto_compact", True)) or not ext_tid:
            return
        if cancellation_requested():
            return
        inst = self.instances.seat_instance(cfg)
        if not isinstance(inst, Instance) or not registry.capabilities_for_access(inst, access_mode).native_compact:
            return
        strategy = inst.compaction_strategy
        if strategy == "provider_managed":
            return
        handle = str(cfg.get("handle") or "")
        room_id = str(room.get("room_id") or "")
        prev_usage = sess.get("last_usage") if isinstance(sess.get("last_usage"), dict) else {}
        last_seq = int(sess.get("last_projected_seq") or 0)
        profile = context_profile(inst.spec.config, cfg.get("model"))
        needs_compact, reason = should_auto_compact(
            inst.capabilities, prev_usage, last_projected_seq=last_seq, window_tokens=profile.window_tokens,
            window_pct_threshold=profile.compact_percent, active_tokens_threshold=profile.active_tokens,
        )
        if not needs_compact:
            return

        # Native thread APIs can probe long operations. Other drivers keep their existing cap.
        compact_timeout = (max(1, int(timeout_s or 1800)) if inst.capabilities.native_goal == "thread_api"
                           else max(30, min(int(timeout_s or 180), 180)))
        started = time.monotonic()

        def metrics() -> Dict[str, Any]:
            return {"provider": inst.spec.driver, "compact_strategy": strategy,
                    "duration_ms": int((time.monotonic() - started) * 1000)}

        self.log.coalescer.update_seat(run_id, handle, {"activity": t("status.auto_compacting", run_locale, reason=reason)})
        compact_slash = parse_slash_command("/compact")
        compact_slash_dict = compact_slash.to_dict() if compact_slash else {"name": "compact", "action": "run", "subcommand": "", "arg": ""}

        def _on_compact_send(_method: str) -> None:
            if cancellation_requested():
                raise TurnCancelledError(t("error.cancelled_queued", run_locale))
            guard()

        try:
            turn = TurnInput(room_id=room_id, seat=handle, run_id=run_id, run_key=run_key, prompt="/compact",
                             workspace_path=seat_ws, access_mode=access_mode, model=str(cfg.get("model") or ""),
                             effort=str(cfg.get("effort") or "medium"), native_session_id=ext_tid,
                             timeout_s=compact_timeout, idle_timeout_s=compact_timeout,
                             mcp_profile=str(room.get("mcp_profile") or "lean"),
                             extras={"recheck_window": recheck_on_cold_resume(prev_usage, profile)},
                             cancellation_requested=cancellation_requested)
            comp_out = inst.open_session(SeatRef(room_id, handle)).compact(
                turn, TurnCallbacks(on_status=on_status), before_send=_on_compact_send, slash_payload=compact_slash_dict)
            if not registry.compact_confirmed(inst, comp_out):
                raise keyed_error(RuntimeError, registry.COMPACT_UNCONFIRMED)
            if comp_out.get("compact_skipped"):
                return
            new_usage = comp_out.get("usage") if isinstance(comp_out, dict) and isinstance(comp_out.get("usage"), dict) else None
            compacted_usage = with_compact_baseline(prev_usage, new_usage, seq=last_seq)
            self.log.update_seat_session_meta(room_id, handle, last_usage=compacted_usage, guard=guard)
            sess["last_usage"] = compacted_usage
            self.log.append_event(
                room_id,
                author_seat="user",
                kind="system_note",
                content=t("compact.auto_done", run_locale, seat=handle, reason=reason),
                target_seats=[handle],
                metadata={**metrics(), "auto_compact": True, "seat_handle": handle, "reason": reason},
            )
        except (TurnCancelledError, LeaseError, StaleLeaseOwnerError):
            raise
        except Exception as exc:
            # A cooldown throttles further compact requests. It never establishes thread readiness.
            logger.debug("auto-compact failed; recording a retry cooldown", exc_info=True)
            cooldown_usage = with_compact_failure_cooldown(prev_usage)
            try:
                self.log.update_seat_session_meta(room_id, handle, last_usage=cooldown_usage, guard=guard)
                sess["last_usage"] = cooldown_usage
            except (LeaseError, StaleLeaseOwnerError):
                raise
            except Exception:
                logger.debug("auto-compact: could not persist the retry cooldown", exc_info=True)
            try:
                self.log.append_event(
                    room_id,
                    author_seat="user",
                    kind="system_note",
                    content=t("compact.auto_failed", run_locale, seat=handle, error=redact_text(str(exc))[:200]),
                    target_seats=[handle],
                    metadata={**metrics(), "auto_compact": False, "seat_handle": handle, "error": redact_text(str(exc))[:200]},
                )
            except Exception:
                logger.debug("auto-compact: could not record the failure note", exc_info=True)
            if getattr(exc, "outcome_unknown", isinstance(exc, TimeoutError)):
                # Leave the projected input unacknowledged for recovery on the next seat admission.
                raise
        finally:
            try:
                self.log.coalescer.update_seat(run_id, handle, {"activity": ""})
            except Exception:
                logger.debug("auto-compact: could not clear the seat activity", exc_info=True)

    def send_message(self, request: SendRequest) -> Dict[str, Any]:
        """Dispatch a user message: resolve it, take a pre-dispatch side path, or plan, open and dispatch one wave.

        An Autopilot session continues on its own (`turns/coordinator.AutopilotCoordinator`); its further waves
        never pass through here. `request.wait_seconds` waits for the run (for an Autopilot session: for the
        session).

        Refused once `close()` started (`OrchestratorClosedError`), then admitted as room work: refused with
        `RoomDeletionRejected` before its first write while the room is being deleted, and a deletion waits
        until every call admitted before its barrier rose has returned.
        """
        self._gate.raise_if_closed()  # `close()` admits no new message (Autopilot waves check it in the service)
        with self._room_work.room_work_admission(str(request.room_id or "")):
            return self._send(request)

    def _send(self, req: SendRequest) -> Dict[str, Any]:
        room_id, prompt, mode, explicit_targets = req.room_id, req.prompt, req.mode, req.explicit_targets
        attachment_ids, scheduled_limits, auto_mode = req.attachment_ids, req.scheduled_limits, req.auto_mode
        confirmed_resume_revision = req.confirmed_resume_revision
        room = self.log.get_room(room_id)
        if room is None:
            raise RoomNotFoundError(t("room.not_found", effective_locale(self.log), room=room_id))
        if attachment_ids is not None and (
            not isinstance(attachment_ids, (list, tuple)) or any(not isinstance(aid, str) for aid in attachment_ids)
        ):
            raise ValueError(t("attachment.invalid_ids", effective_locale(self.log)))
        dedup_req_id = str(req.client_request_id or "").strip()
        if dedup_req_id:
            cached = self._reserve_send_request(dedup_req_id, room_id, {
                "prompt": str(prompt or ""),
                "mode": str(mode or "chat"),
                "explicit_targets": list(explicit_targets or []),
                **({"attachment_ids": list(attachment_ids)} if attachment_ids else {}),
                **({"confirmed_resume_revision": confirmed_resume_revision} if confirmed_resume_revision is not None else {}),
            })
            if cached is not None:
                return cached
        request = req.reserved_request or (dedup_req_id, room_id)
        clean_prompt = redact_text(str(prompt or "").strip())
        parsed_slash = parse_slash_command(clean_prompt) if clean_prompt else None
        cmd = SendCommand(
            prompt=clean_prompt, mode=mode, explicit_targets=tuple(explicit_targets or ()),
            has_attachments=bool(attachment_ids), scheduled=scheduled_limits is not None, workflow_id=req.workflow_id,
            workflow_verifier=req.workflow_verifier, timeout=req.timeout,
            auto_mode=room.get("auto_mode") if auto_mode is None else auto_mode,
        )
        try:
            if ((req.expected_auto_mode is not None and req.expected_auto_mode != room.get("auto_mode"))
                    or (req.expected_serial_writers is not None and req.expected_serial_writers != room.get("serial_writers"))
                    or (req.expected_auto_max_rounds is not None and req.expected_auto_max_rounds != room.get("auto_max_rounds"))):
                raise ValueError(t("group.mode_changed", effective_locale(self.log)))
            self._validate_send_inputs(room["seat_configs"], parsed_slash, mode, explicit_targets, scheduled_limits,
                                       attachment_ids)
            # Concile-native meta slash commands (`/stop [@seat]`, `/discuss`) and the target seats.
            route = route_send(cmd, parsed_slash, room["seat_configs"], locale=effective_locale(self.log))
        except ValueError as refused:  # an invalid input or an unresolvable `@mention`: nothing was dispatched
            self._reject_send(request, refused)
        if route.kind == ROUTE_STOP:
            return self._send_stop(room_id, route, request)
        spec = WaveSpec(
            room=room, room_id=room_id, locale=effective_locale(self.log), cmd=cmd, route=route,
            targets=list(route.targets), request=request, dedup_req_id=dedup_req_id, raw_prompt=prompt,
            attachment_ids=attachment_ids, scheduled_limits=scheduled_limits, work_check_id=req.work_check_id,
            confirmed_resume_revision=confirmed_resume_revision, workflow_verify_only=req.workflow_verify_only,
        )
        early = self._send_side_path(spec)
        if early is None:
            early = self._prepare_turn(spec, explicit_targets)
        if early is not None:
            return early
        # Order the persisted question and its queue reservation together, even across client windows.
        # Never hold this short admission lock while waiting for a reply or steering a running agent.
        group = cmd.auto_mode == "group" and route.mode == "chat" and not parsed_slash
        with self.seat_locks.get(room_id, "#group-admission") if group else nullcontext():
            wave = self.open_wave(spec)
            coordinator = self._dispatch_wave(wave, timeout=req.timeout, explicit_auto_mode=auto_mode is not None)
        wait = max(0, min(int(req.wait_seconds), wave.ctx.timeout_clamped + 10))
        if wait > 0:
            wave.ctx.done_ev.wait(timeout=float(wait))
        return self._send_response(wave, coordinator)

    def _reserve_send_request(self, dedup_req_id: str, room_id: str,
                              payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """Reserve `client_request_id`; a repeated request returns its journaled outcome instead of running."""
        res_dedup = self.ledger.reserve_request(dedup_req_id, scope_room_id=room_id, action="send", payload=payload)
        if res_dedup["created"]:
            return None
        rec = res_dedup["record"]
        cached_res = dict(rec.get("result") or {})
        if rec.get("run_id") and "run" not in cached_res:
            cached_res["run"] = self.log.get_run(rec["run_id"])
        return {
            "deduplicated": True,
            "request_status": rec["status"],
            "run_id": rec.get("run_id", ""),
            "room_id": room_id,
            **cached_res,
        }

    def _validate_send_inputs(self, seat_configs: List[Dict[str, Any]], parsed_slash: Any, mode: str,
                              explicit_targets: Optional[Sequence[str]],
                              scheduled_limits: Optional[Dict[str, float]],
                              attachment_ids: Optional[Sequence[str]]) -> None:
        if scheduled_limits is not None:
            if parsed_slash or len(explicit_targets or []) != 1:
                raise ValueError(t("scheduler.commands", effective_locale(self.log)))
            cfg = next((c for c in seat_configs if c["handle"] == list(explicit_targets or [])[0]), {})
            if not cfg.get("enabled") or ("usd" in scheduled_limits and not self.instances.seat_has(cfg, _USD_BUDGET)):
                raise ValueError(t("scheduler.policy", effective_locale(self.log)))
        if attachment_ids and (parsed_slash is not None or mode != "chat"):
            raise ValueError(t("attachment.chat_only", effective_locale(self.log)))

    def _send_stop(self, room_id: str, route: CommandRoute, request: Tuple[str, str]) -> Dict[str, Any]:
        stop_seat_handles = list(route.stop_handles) if route.stop_handles is not None else None
        stopped = self._rooms.stop_room_run(room_id, seat_handles=stop_seat_handles)
        stop_req, stop_scope = request
        if stop_req:
            self.ledger.update_request(
                stop_req, scope_room_id=stop_scope, status="completed",
                result={"room_id": room_id, "stopped": stopped.get("stopped", [])},
            )
        return {
            "run_id": "",
            "round_id": "",
            "room_id": room_id,
            "targets": list(stop_seat_handles or []),
            "question_event_id": "",
            "stopped": stopped.get("stopped", []),
            "run": None,
        }

    def _reject_send(self, request: Tuple[str, str], exc: Exception) -> NoReturn:
        """Refuse the message before dispatch: mark its journaled request failed, then raise `exc`."""
        try:
            self._journal_rejection(request, exc)
        except Exception:
            logger.debug("pre-dispatch rejection: could not mark the request failed", exc_info=True)
        raise exc

    def _journal_rejection(self, request: Tuple[str, str], exc: BaseException) -> None:
        """Mark the journaled request (if any) `failed` with the user-facing text of `exc`."""
        req_id, req_scope = request
        if req_id:
            self.ledger.update_request(req_id, scope_room_id=req_scope, status="failed",
                                       result={"error": redact_text(error_text(exc))[:400]})

    def _send_side_path(self, spec: WaveSpec) -> Optional[Dict[str, Any]]:
        """Refuse a message without targets or into a room being deleted; else queued guidance or a live steer."""
        if not spec.targets:
            self._reject_send(spec.request, ValueError(t("error.no_active_seats", spec.locale)))
        # Queued guidance and the auto-live-steer below write into the room and return before run
        # registration, so the deletion fence is checked here too; the admission of this call
        # (`RoomWorkService.room_work_admission` in `send_message`) makes the deletion wait for whatever passed this check before the fence.
        if self._room_work.is_room_deleting(spec.room_id):
            self._reject_send(spec.request, RoomDeletionRejected(
                t("dispatch.app.room_deleting", spec.locale, room=spec.room_id)))
        if not spec.route.queued_guidance:
            return None
        queued = self._send_queued_guidance(spec)
        return queued if queued is not None else self._send_live_steer(spec)

    def _send_queued_guidance(self, spec: WaveSpec) -> Optional[Dict[str, Any]]:
        """A follow-up addressed solely to seats queued in an active serial run attaches as pre-turn guidance
        instead of colliding with the active workspace lease."""
        room_id, clean_prompt = spec.room_id, spec.route.prompt
        queued_res: Optional[Dict[str, Any]] = None
        try:
            queued_res = self._rooms.attach_queued_seat_guidance(
                room_id,
                [c["handle"] for c in spec.targets],
                clean_prompt,
                raw_prompt=clean_prompt,
                locale=spec.locale,
            )
        except ValueError as q_exc:
            self._reject_send(spec.request, q_exc)
        if queued_res is None:
            return None
        q_req, q_scope = spec.request
        if q_req:
            self.ledger.update_request(
                q_req,
                scope_room_id=q_scope,
                status="completed",
                run_id=queued_res["run_id"],
                result={
                    "room_id": room_id,
                    "queued_guidance": True,
                    "event_id": queued_res["event_id"],
                    "question_event_id": queued_res["event_id"],
                    "targets": queued_res["seat_handles"],
                },
            )
        return {
            "run_id": queued_res["run_id"],
            "round_id": "",
            "room_id": room_id,
            "targets": queued_res["seat_handles"],
            "question_event_id": queued_res["event_id"],
            "queued_guidance": True,
            "run": self.log.get_run(queued_res["run_id"]),
        }

    def _send_live_steer(self, spec: WaveSpec) -> Optional[Dict[str, Any]]:
        """A follow-up addressed to a single running seat with native mid-turn steering goes to `steer_seat()`
        instead of starting a colliding concurrent run."""
        tgt_h = spec.route.live_steer_handle
        if not tgt_h:
            return None
        room_id = spec.room_id
        with self.runs.lock:
            active_info = dict(self.runs.active_seats.get(f"{room_id}:{tgt_h}") or {})
        if not active_info.get("run_id"):
            return None
        tgt_inst = self.instances.seat_instance(spec.targets[0])
        if not (isinstance(tgt_inst, Instance) and registry.native_steering(tgt_inst)):
            return None
        steer_text = strip_leading_target_mentions(spec.route.prompt, [tgt_h]) or spec.route.prompt
        try:
            steer_res = self._rooms.steer_seat(room_id, steer_text, seat_handle=tgt_h,
                                        run_id=str(active_info.get("run_id") or ""))
            steered_run = str(steer_res.get("run_id") or active_info.get("run_id") or "")
            s_req, s_scope = spec.request
            if s_req:
                self.ledger.update_request(
                    s_req,
                    scope_room_id=s_scope,
                    status="completed",
                    run_id=steered_run,
                    result={
                        "room_id": room_id,
                        "live_steered": True,
                        "steer": steer_res,
                        "event_id": str(steer_res.get("event_id") or ""),
                        "targets": [tgt_h],
                    },
                )
            return {
                "run_id": steered_run,
                "round_id": "",
                "room_id": room_id,
                "targets": [tgt_h],
                "question_event_id": str(steer_res.get("event_id") or ""),
                "live_steered": True,
                "steer": steer_res,
                "run": self.log.get_run(steered_run),
            }
        except (RuntimeError, ValueError) as exc:
            # A lost acknowledgement or persistence failure after injection must not start a second turn.
            if registry.requires_local_steering_target(tgt_inst) and not isinstance(exc, SteerUnsupported):
                raise
            # Turn ended or not yet steerable (e.g., pre-turn_id Codex window): fall through cleanly.
            logger.debug("live steer not possible; dispatching a regular turn instead", exc_info=True)
            return None

    def _prepare_turn(self, spec: WaveSpec, explicit_targets: Optional[Sequence[str]]) -> Optional[Dict[str, Any]]:
        """Attachments, then (P1-C2 / P1-C3) slash validation, Concile slash commands and `/goal`, all before any
        chat event is written or provider touched. Returns the response of a command answered here."""
        if spec.attachment_ids:
            self._resolve_attachments(spec)
        slash = spec.parsed_slash
        if slash is None:
            return None
        if slash.name != "goal":
            try:
                return self._prepare_slash(spec, explicit_targets)
            except SteerUnsupported as exc:
                self._reject_send(spec.request, exc)
        return self._prepare_goal(spec)

    def _resolve_attachments(self, spec: WaveSpec) -> None:
        targets = spec.targets
        if any(not self.instances.seat_has(cfg, lambda c: c.attachments) or not cfg.get("enabled") for cfg in targets):
            self._reject_send(spec.request, ValueError(t("attachment.target", spec.locale)))
        try:
            with use_locale(spec.locale):
                spec.attachment_inputs = self.attachments.codex_inputs(
                    spec.room_id, spec.attachment_ids, [cfg["handle"] for cfg in targets])
        except (ValueError, PermissionError) as att_exc:
            self._reject_send(spec.request, att_exc)

    def _prepare_slash(self, spec: WaveSpec, explicit_targets: Optional[Sequence[str]]) -> Optional[Dict[str, Any]]:
        room, slash, locale = spec.room, spec.parsed_slash, spec.locale
        catalog = self._catalog.slash_catalog(room, room.get("workspace_path") or "", locale,
                                      discover=not slash_registry.is_builtin(slash.name),
                                      probe_interview=slash.name == "grill-me")
        try:
            spec.command_entry = validate_slash_dispatch(slash, spec.targets, catalog=catalog,
                                                         worktrees_enabled=self.worktrees.is_enabled())
        except (ValueError, PermissionError) as slash_exc:
            self._reject_send(spec.request, slash_exc)
        entry = spec.command_entry
        if entry and entry.get("path") and entry["execution_kind"] == "prompt_template":
            spec.skill_text = redact_text(read_workspace_skill(entry, room.get("workspace_path") or ""))
        concile_slash_out = self._slash.handle_concile_slash(
            room=room,
            targets=spec.targets,
            parsed_slash=slash,
            run_locale=locale,
            explicit_targets=explicit_targets,
        )
        if concile_slash_out is not None and spec.dedup_req_id:
            self.ledger.update_request(
                spec.dedup_req_id,
                scope_room_id=spec.room_id,
                status="completed",
                result=concile_slash_out,
            )
        return concile_slash_out

    def _prepare_goal(self, spec: WaveSpec) -> Optional[Dict[str, Any]]:
        """P0-A1, P0-B3 & multi-seat consensus: `/goal` syntax, control actions and the durable goal lifecycle."""
        slash, locale = spec.parsed_slash, spec.locale
        if slash.action == "invalid":
            self._reject_send(spec.request, ValueError(t("goal.invalid_syntax", locale, detail=slash.error)))
        goal_entries = self._catalog.slash_catalog(spec.room, spec.room.get("workspace_path") or "", locale, discover=False)
        if slash.action not in ("status", "pause", "resume", "clear", "budget"):
            self._goal_start(spec, goal_entries)
            return None
        if not self.goals.lifecycle_enabled:
            self._reject_send(spec.request, ValueError(t(
                "goal.control_unavailable",
                locale,
                subcommand=slash.subcommand,
                seat=", ".join(f"@{c['handle']}" for c in spec.targets),
            )))
        if len(spec.targets) == 1:
            try:
                validate_slash_dispatch(slash, spec.targets, catalog=goal_entries)
            except (ValueError, PermissionError) as goal_val_exc:
                self._reject_send(spec.request, goal_val_exc)
        if slash.action != "resume":
            return self._goal_control(spec, goal_entries)
        self._goal_resume(spec, goal_entries)
        return None

    def _no_goal_error(self, spec: WaveSpec) -> ValueError:
        return ValueError(t("goal.none_found", spec.locale, seat=", ".join(f"@{c['handle']}" for c in spec.targets)))

    def _mark_goal_control_failed(self, request: Tuple[str, str], exc: Exception) -> None:
        ctrl_req, ctrl_scope = request
        if not ctrl_req:
            return
        from concile.codex_adapter import CodexRpcRejectedError

        is_known_reject = isinstance(exc, (ValueError, PermissionError, CodexRpcRejectedError))
        self.ledger.update_request(
            ctrl_req,
            scope_room_id=ctrl_scope,
            status=("failed" if is_known_reject else "outcome_unknown"),
            result={"error": redact_text(error_text(exc))[:400]},
        )

    def _goal_control(self, spec: WaveSpec, goal_entries: Any) -> Dict[str, Any]:
        """`/goal status|pause|clear|budget` for one seat, else across every targeted seat with a goal."""
        if len(spec.targets) != 1:
            if spec.parsed_slash.action == "status":
                return self._goal_status_multi(spec)
            return self._goal_control_multi(spec, goal_entries)
        try:
            ctrl_out = self.goals.handle_goal_control(
                room_id=spec.room_id,
                target_seat=spec.targets[0],
                parsed_slash=spec.parsed_slash,
                run_locale=spec.locale,
                client_request_id=spec.request[0],
            )
        except Exception as ctrl_exc:
            self._mark_goal_control_failed(spec.request, ctrl_exc)
            raise
        if spec.dedup_req_id:
            self.ledger.update_request(
                spec.dedup_req_id,
                scope_room_id=spec.room_id,
                status="completed",
                result=ctrl_out,
            )
        return ctrl_out

    def _goal_status_multi(self, spec: WaveSpec) -> Dict[str, Any]:
        room_id, locale = spec.room_id, spec.locale
        status_lines: List[str] = []
        goals_by_seat: Dict[str, Dict[str, Any]] = {}
        for cfg in spec.targets:
            h = cfg["handle"]
            og = self.ledger.get_active_seat_goal(room_id, h)
            if og is None:
                all_g = self.ledger.list_goals(room_id, seat_handle=h, open_only=False, limit=1)
                og = all_g[0] if all_g else None
            if og is None:
                continue
            if self.goals.seat_thread_goal_api(cfg) is not None:
                og = self.goals.observe_codex_goal_status(og)
            observed = og.get("native_observation") or og
            goals_by_seat[h] = og
            status_lines.append(
                t(
                    "goal.status_note",
                    locale,
                    seat=f"@{h}",
                    goal_id=og["goal_id"],
                    status=observed["status"],
                    objective=og["objective"],
                    tokens=observed["used_tokens"],
                    seconds=observed["used_seconds"],
                )
            )
        if not goals_by_seat:
            self._reject_send(spec.request, self._no_goal_error(spec))
        first_g = next(iter(goals_by_seat.values()))
        ev = self.log.append_event(
            room_id,
            author_seat="user",
            kind="system_note",
            content="\n".join(status_lines),
            target_seats=list(goals_by_seat.keys()),
            metadata={"goal_control": "status", "goal_ids": {h: g["goal_id"] for h, g in goals_by_seat.items()}},
        )
        multi_out = {
            "run_id": "",
            "round_id": "",
            "room_id": room_id,
            "targets": list(goals_by_seat.keys()),
            "goal_id": first_g["goal_id"],
            "goal": first_g,
            "goals": goals_by_seat,
            "question_event_id": ev["event_id"],
            "run": None,
        }
        if spec.dedup_req_id:
            self.ledger.update_request(spec.dedup_req_id, scope_room_id=room_id, status="completed", result=multi_out)
        return multi_out

    def _goal_control_multi(self, spec: WaveSpec, goal_entries: Any) -> Dict[str, Any]:
        """Multi-seat `/goal pause|clear|budget`."""
        room_id = spec.room_id
        seats_with_goals = [
            cfg for cfg in spec.targets
            if self.ledger.get_active_seat_goal(room_id, cfg["handle"]) is not None
        ]
        if not seats_with_goals:
            self._reject_send(spec.request, self._no_goal_error(spec))
        controlled_goals: Dict[str, Dict[str, Any]] = {}
        ctrl_errors: Dict[str, str] = {}
        first_err: Optional[Exception] = None
        last_ev_id = ""
        for cfg in seats_with_goals:
            h = cfg["handle"]
            try:
                validate_slash_dispatch(spec.parsed_slash, [cfg], catalog=goal_entries)
                c_out = self.goals.handle_goal_control(
                    room_id=room_id,
                    target_seat=cfg,
                    parsed_slash=spec.parsed_slash,
                    run_locale=spec.locale,
                    client_request_id=spec.request[0],
                )
                controlled_goals[h] = c_out["goal"]
                last_ev_id = str(c_out.get("question_event_id") or last_ev_id)
            except Exception as ctrl_exc:
                logger.debug("goal control command rejected for one seat", exc_info=True)
                if first_err is None:
                    first_err = ctrl_exc
                ctrl_errors[h] = redact_text(str(ctrl_exc))[:300]
        if not controlled_goals:
            assert first_err is not None
            self._mark_goal_control_failed(spec.request, first_err)
            raise first_err
        first_g = next(iter(controlled_goals.values()))
        multi_out = {
            "run_id": "",
            "round_id": "",
            "room_id": room_id,
            "targets": list(controlled_goals.keys()),
            "goal_id": first_g["goal_id"],
            "goal": first_g,
            "goals": controlled_goals,
            **({"skipped": ctrl_errors} if ctrl_errors else {}),
            "question_event_id": last_ev_id,
            "run": None,
        }
        if spec.dedup_req_id:
            self.ledger.update_request(spec.dedup_req_id, scope_room_id=room_id, status="completed", result=multi_out)
        return multi_out

    def _goal_resume(self, spec: WaveSpec, goal_entries: Any) -> None:
        """`/goal resume [goal_id]`: narrow the targets to the seats whose goal resumes."""
        slash = spec.parsed_slash
        req_gid = slash.arg.strip()
        if req_gid:
            cand = self.ledger.get_goal(req_gid)
            owner_cfg = next((c for c in spec.targets if cand and c["handle"] == cand["seat_handle"]), None)
            if cand is None or cand["room_id"] != spec.room_id or owner_cfg is None:
                self._reject_send(spec.request, self._no_goal_error(spec))
            try:
                validate_slash_dispatch(slash, [owner_cfg], catalog=goal_entries)
            except (ValueError, PermissionError) as goal_val_exc:
                self._reject_send(spec.request, goal_val_exc)
            spec.targets = [owner_cfg]
            resume_pairs = [(owner_cfg, cand)]
        else:
            resume_pairs = []
            first_skip_err: Optional[Exception] = None
            for cfg in spec.targets:
                cand = self.ledger.get_active_seat_goal(spec.room_id, cfg["handle"])
                if cand is None:
                    continue
                try:
                    validate_slash_dispatch(slash, [cfg], catalog=goal_entries)
                except (ValueError, PermissionError) as goal_val_exc:
                    if len(spec.targets) == 1:
                        self._reject_send(spec.request, goal_val_exc)
                    if first_skip_err is None:
                        first_skip_err = goal_val_exc
                    continue
                resume_pairs.append((cfg, cand))
            if not resume_pairs:
                if first_skip_err is not None:
                    self._reject_send(spec.request, first_skip_err)
                self._reject_send(spec.request, self._no_goal_error(spec))
            spec.targets = [cfg for cfg, _ in resume_pairs]
        for cfg, cand in resume_pairs:
            self._check_goal_resumable(spec, cfg, cand)
            spec.seat_goals[cfg["handle"]] = cand
        spec.active_goal = spec.seat_goals.get(spec.targets[0]["handle"])
        spec.durable_goal_run = bool(spec.seat_goals)

    def _check_goal_resumable(self, spec: WaveSpec, cfg: Dict[str, Any], cand: Dict[str, Any]) -> None:
        locale, request = spec.locale, spec.request
        t_handle = cfg["handle"]
        t_provider = str(cfg.get("provider") or "")
        if cand["status"] in TERMINAL_GOAL_STATUSES:
            self._reject_send(request, ValueError(
                t("goal.terminal_cannot_resume", locale, goal_id=cand["goal_id"], status=cand["status"])
            ))
        if spec.confirmed_resume_revision is not None:
            if (cand["status"] != "created" or cand["revision"] != spec.confirmed_resume_revision
                    or cand["checkpoint"].get("resume_request_id") != spec.dedup_req_id):
                self._reject_send(request, StaleInteractionError(t("goal.resume_stale", locale)))
        elif cand["status"] in ("created", "active", "waiting_approval", "waiting_input"):
            self._reject_send(request, ValueError(
                t("goal.already_running", locale, goal_id=cand["goal_id"], seat=f"@{t_handle}")
            ))
        if cand["status"] == "needs_reconcile":
            self._reject_send(request, ValueError(t("goal.needs_reconcile", locale, goal_id=cand["goal_id"])))
        if cand["status"] in ("clear_requested", "pause_requested"):
            self._reject_send(request, ValueError(
                f"Goal `{cand['goal_id']}` has an unconfirmed control request (`{cand['status']}`); "
                f"reconcile or finish `/goal clear` / `/goal pause` before resuming."
            ))
        if cand["checkpoint"].get("cost_uncertain"):
            self._reject_send(request, ValueError(t("goal.cost_uncertain", locale)))
        exhausted, detail = check_goal_budget_exhausted(cand)
        if exhausted:
            if cand["status"] != "budget_limited":
                self.ledger.transition_goal(cand["goal_id"], status="budget_limited")
            self._reject_send(request, ValueError(
                t("goal.budget_exhausted", locale, goal_id=cand["goal_id"], detail=detail)))
        if cand.get("external_thread_id"):
            key = session_lease_key(t_provider, self.goals.session_instance(cfg), cand["external_thread_id"])
            if self.ledger.get_lease(key):
                self._reject_send(request, keyed_error(LeaseConflictError, "goal.resume_session_leased"))

    def _goal_start(self, spec: WaveSpec, goal_entries: Any) -> None:
        """`/goal <objective>`: validate every target; durable goals are created once the round is planned."""
        slash, locale = spec.parsed_slash, spec.locale
        try:
            validate_slash_dispatch(slash, spec.targets, catalog=goal_entries)
        except (ValueError, PermissionError) as goal_val_exc:
            self._reject_send(spec.request, goal_val_exc)
        durable_targets: List[Dict[str, Any]] = []
        for cfg in spec.targets:
            t_handle = cfg["handle"]
            t_provider = str(cfg.get("provider") or "")
            if not isinstance(self.instances.seat_instance(cfg), Instance):
                self._reject_send(spec.request, ValueError(t(
                    "goal.unsupported_provider", locale, seat=f"@{t_handle}", provider=t_provider or "unknown",
                    subcommand="start",
                )))
            if self.instances.seat_has(cfg, lambda c: c.native_slash_expansion) and slash.escaped:
                self._reject_send(spec.request, ValueError(t(
                    "goal.unsupported_provider", locale, seat=f"@{t_handle}", provider=t_provider, subcommand="--",
                )))
            if self.instances.seat_has(cfg, lambda c: c.durable_goal) and self.goals.lifecycle_enabled:
                existing_open = self.ledger.get_active_seat_goal(spec.room_id, t_handle)
                if existing_open is not None:
                    self._reject_send(spec.request, ValueError(t(
                        "goal.already_active", locale, seat=f"@{t_handle}", goal_id=existing_open["goal_id"],
                        status=existing_open["status"],
                    )))
                durable_targets.append(cfg)
        spec.durable_goal_run = bool(durable_targets)

    def _start_goals(self, spec: WaveSpec) -> None:
        """Create (`/goal`) or activate (`/goal resume`) the durable goals of a planned, accepted round."""
        if not spec.durable_goal_run:
            return
        targets = spec.targets
        if not spec.seat_goals and spec.parsed_slash is not None:
            # D4: Objective is strictly the user's explicit `/goal` argument (never peer history).
            for cfg in targets:
                if self.instances.seat_has(cfg, lambda c: c.durable_goal) and self.goals.lifecycle_enabled:
                    spec.seat_goals[cfg["handle"]] = self.ledger.create_goal(
                        room_id=spec.room_id,
                        seat_handle=cfg["handle"],
                        provider=str(cfg.get("provider") or ""),
                        objective=spec.parsed_slash.arg,
                        status="created",
                        require_free_owner=True,
                        expected_workspace=spec.room["workspace_path"],
                    )
            spec.active_goal = spec.seat_goals.get(targets[0]["handle"]) or (
                next(iter(spec.seat_goals.values())) if spec.seat_goals else None)
        elif spec.seat_goals:
            # Competing resumes must not enqueue two attempts from a single revision.
            for h, g_rec in list(spec.seat_goals.items()):
                spec.seat_goals[h] = self.ledger.transition_goal(
                    g_rec["goal_id"], status="active", expected_revision=g_rec["revision"],
                )
            spec.active_goal = spec.seat_goals.get(targets[0]["handle"]) or next(iter(spec.seat_goals.values()))

    def open_wave(self, spec: WaveSpec) -> WaveRunner:
        """Plan the round (`turns/plan.plan_round`) and open its run: goals, workflow, opening event, run record,
        goal attempts, request journal and the run's registration. Returns the wave, not yet started."""
        room, room_id, locale, targets = spec.room, spec.room_id, spec.locale, spec.targets
        slash = spec.parsed_slash
        # I8 / D4: Reject embedded AGY slash command tokens inside native AGY slash arguments pre-event!
        native_reject = embedded_native_slash_rejection(slash, [(c["provider"], self.instances.seat_caps(c)) for c in targets])
        if native_reject is not None:
            self._reject_send(spec.request, ValueError(native_reject.message))
        # P0-A3 & D3: Fail-closed dispatch guard when EVERY targeted seat has an unavailable/blocked access policy.
        try:
            seat_scopes = {cfg["handle"]: self.scopes.seat_execution_scope(room, cfg) for cfg in targets}
        except (ValueError, WorktreeError, OSError) as no_scope:  # e.g. a broken worktree: nothing dispatched yet
            self._reject_send(spec.request, no_scope)
        dispatch_policy_hashes = {
            cfg["handle"]: self.scopes.compute_seat_policy_hash(room_id, cfg["handle"], room=room) for cfg in targets}
        target_policies = {
            cfg["handle"]: self.instances.seat_access_policy(cfg, seat_scopes[cfg["handle"]][1], locale=locale)
            for cfg in targets}
        plan = self._plan_wave(spec, seat_scopes, target_policies)
        if plan.autopilot.active and not spec.ap_session:
            for cfg in room["seat_configs"]:
                h = cfg["handle"]
                if cfg.get("enabled") and h not in dispatch_policy_hashes:
                    dispatch_policy_hashes[h] = self.scopes.compute_seat_policy_hash(room_id, h, room=room)
        self._start_goals(spec)
        active_goal_id = spec.active_goal["goal_id"] if spec.active_goal else ""
        active_workflow_id = spec.cmd.workflow_id
        if plan.workflow is not None:
            wf_plan = plan.workflow
            active_workflow_id = self.workflows.start_workflow(
                room_id, wf_plan.kind, wf_plan.objective,
                builder_seat=wf_plan.workers[0], worker_seats=list(wf_plan.workers),
                verifier_seat=wf_plan.verifier,
                verifier_budget={"max_seconds": wf_plan.verifier_max_seconds},
                steps=[dict(step) for step in wf_plan.single_native_steps] if wf_plan.single_native_steps else None,
            )["workflow_id"]
        round_id = str(spec.round_id or "").strip() or f"rnd_{uuid.uuid4().hex[:8]}"
        # A refused observation must never leave a phantom question.
        question_ev = None if spec.work_check_id else self._open_question(
            spec, plan, round_id, active_goal_id, active_workflow_id)
        ap_session: Optional[AutopilotSession] = None
        if plan.autopilot.session == SESSION_CONTINUE:
            ap_session = spec.ap_session
        elif plan.autopilot.session == SESSION_START:
            ap_session = AutopilotSession(cancel_ev=threading.Event(), superseded_ev=threading.Event(),
                                          participants=[c["handle"] for c in targets])
        admission, run_id = self._create_wave_run(spec, round_id, active_goal_id, active_workflow_id, ap_session)
        # From here on the run exists (and a session root's `room.autopilot` effect is claimed): every failure
        # until the wave is registered is compensated before it propagates (`_abandon_unstarted`).
        seat_attempts: Dict[str, Dict[str, Any]] = {}
        seat_before_anchors: Dict[str, Dict[str, Any]] = {}
        wave: Optional[WaveRunner] = None
        try:
            if spec.work_check_id:
                question_ev = self._open_question(spec, plan, round_id, active_goal_id, active_workflow_id)
            self._reserve_goal_attempts(spec, run_id, seat_scopes, target_policies, seat_attempts, seat_before_anchors)
            timeouts = plan_timeouts(
                os.environ, timeout=spec.cmd.timeout, long_horizon=plan.long_horizon, scheduled_limits=spec.scheduled_limits,
                workflow_active=bool(active_workflow_id),
                interactive_autopilot=plan.autopilot.active and not active_goal_id and not spec.seat_goals,
                goal_budget=(
                    (int(spec.active_goal["budget_seconds"]), int(spec.active_goal.get("used_seconds") or 0))
                    if spec.active_goal is not None and spec.active_goal.get("budget_seconds") is not None else None),
            )
            group_queue = plan.autopilot.active and plan.autopilot.mode == "group"
            inflight = InflightRun(
                room_id=room_id, cancel_ev=threading.Event(),
                seat_cancel_evs={c["handle"]: threading.Event() for c in targets}, locale=locale,
                pending_serial_seats={c["handle"] for c in targets} if plan.serial_chat or group_queue else set(),
                unstarted_seats=set() if plan.is_workflow_run else {c["handle"] for c in targets},
                native_slash_handles=set(plan.native_slash_handles),
                serial_current_seat=targets[0]["handle"] if (plan.serial_chat and targets) else "",
            )
            ctx = WaveContext(
                room=room, room_id=room_id, run_id=run_id, round_id=round_id, mode=spec.route.mode,
                prompt=spec.raw_prompt, targets=targets, run_locale=locale, inflight=inflight, done_ev=threading.Event(),
                admission_effect_id=admission.effect_id, parsed_slash=slash,
                slash_payload=slash.to_dict() if slash else None, command_entry=spec.command_entry,
                skill_text=spec.skill_text, attachment_inputs=spec.attachment_inputs, seat_goals=spec.seat_goals,
                seat_attempts=seat_attempts, seat_before_anchors=seat_before_anchors,
                active_goal_id=active_goal_id,
                workflow_id=spec.cmd.workflow_id, active_workflow_id=active_workflow_id,
                workflow_verifier=spec.cmd.workflow_verifier, workflow_verify_only=spec.workflow_verify_only,
                confirmed_resume_revision=spec.confirmed_resume_revision, scheduled_limits=spec.scheduled_limits,
                work_check_id=spec.work_check_id,
                question_ev=question_ev, run_request=spec.request[0], request_scope=spec.request[1],
                seat_scopes=seat_scopes, target_policies=target_policies, dispatch_policy_hashes=dispatch_policy_hashes,
                writers=list(plan.writers), strict_serial=plan.strict_serial, serial_chat=plan.serial_chat,
                parallel_shared_writers=plan.parallel_shared_writers, is_btw_slash=spec.route.is_btw,
                is_goal_slash=spec.route.is_goal, is_workflow_run=plan.is_workflow_run,
                effective_parallel=plan.parallel_writers, timeout_clamped=timeouts.timeout, idle_clamped=timeouts.idle,
                guard_quiet_prompt=timeouts.guard_quiet_prompt,
                turn_auto_max_timeout=timeouts.auto_max, autopilot_active=plan.autopilot.active,
                effective_auto_mode=plan.autopilot.mode, ap_round=spec.cmd.autopilot_round,
                ap_max_rounds=plan.autopilot.max_rounds, ap_session=ap_session,
                all_enabled_handles=[c["handle"] for c in room["seat_configs"] if c.get("enabled")],
                group_inputs=spec.group_inputs, addressed=spec.addressed,
                ap_in_flight=spec.in_flight, ap_late_results=spec.late_results, ap_prompt_override=spec.prompt_override,
            )
            if active_workflow_id:
                kind = WaveKind.WORKFLOW
            elif plan.serial_chat:
                kind = WaveKind.SERIAL
            elif plan.autopilot.rolling or spec.stream:
                kind = WaveKind.STREAMING
            else:
                kind = WaveKind.PARALLEL
            wave = WaveRunner(self, ctx, kind, session_root=plan.autopilot.session == SESSION_START)
            self._register_wave(wave)
        except BaseException as exc:
            self._abandon_unstarted(
                exc, room_id=room_id, run_id=run_id, locale=locale, targets=targets, seat_attempts=seat_attempts,
                resume=bool(slash and slash.action == "resume"), effect_id=admission.effect_id,
                request=spec.request, wave=wave)
            raise
        return wave

    def _plan_wave(self, spec: WaveSpec, seat_scopes: Dict[str, Tuple[str, str]],
                   target_policies: Dict[str, Dict[str, Any]]) -> RoundPlan:
        """The round plan (`turns/plan.py`): verifier, writer set and serialization, workflow, Autopilot."""
        route, targets, locale, room = spec.route, spec.targets, spec.locale, spec.room
        probe_ro = needs_verifier_probe(route, len(targets))
        plan = plan_round(RoundState(
            route=route,
            seats=tuple(SeatFacts(
                handle=c["handle"], provider=str(c.get("provider") or ""), caps=self.instances.seat_caps(c),
                workspace=seat_scopes[c["handle"]][0], access_mode=seat_scopes[c["handle"]][1],
                policy=target_policies[c["handle"]],
                read_only_blocked=bool(probe_ro and self.instances.seat_access_policy(
                    c, "read-only", locale=locale).get("blocked")),
            ) for c in targets),
            room_serial_writers=bool(room.get("serial_writers", False)),
            worktree_enabled=bool(room.get("worktree_enabled")),
            room_auto_mode=room.get("auto_mode", "off"),
            room_auto_max_rounds=room.get("auto_max_rounds", 12),
            durable_goal_run=spec.durable_goal_run,
            sibling_multi_autopilot=self.autopilot.sibling_multi_autopilot(spec.room_id, targets),
        ), spec.cmd)
        if plan.reject is not None:
            self._reject_send(spec.request, ValueError(t(plan.reject.key, locale, **plan.reject.params)))
        return plan

    def _open_question(self, spec: WaveSpec, plan: RoundPlan, round_id: str, active_goal_id: str,
                       active_workflow_id: str) -> Optional[Dict[str, Any]]:
        """The round's opening event: the user's question, or the `/discuss` note."""
        targets = [c["handle"] for c in spec.targets]
        if plan.question == "question":
            q_meta: Dict[str, Any] = {"mode": spec.route.mode}
            if spec.work_check_id:
                q_meta["work_check_id"] = spec.work_check_id
            if spec.attachment_ids:
                q_meta["attachment_ids"] = list(dict.fromkeys(spec.attachment_ids))
            if spec.parsed_slash:
                q_meta["slash"] = spec.parsed_slash.to_dict()
            if active_goal_id:
                q_meta["goal_id"] = active_goal_id
            if active_workflow_id:
                q_meta["workflow_id"] = active_workflow_id
            return self.log.append_event(
                spec.room_id,
                author_seat="user",
                kind="question",
                content=spec.route.prompt,
                round_id=round_id,
                target_seats=targets,
                metadata=q_meta,
            )
        if plan.question == "discuss_note":
            return self.log.append_event(
                spec.room_id,
                author_seat="user",
                kind="system_note",
                content=t("dispatch.discuss", spec.locale),
                round_id=round_id,
                target_seats=targets,
                metadata={"mode": "discuss"},
            )
        return None

    def _create_wave_run(self, spec: WaveSpec, round_id: str, active_goal_id: str, active_workflow_id: str,
                         ap_session: Optional[AutopilotSession]) -> Tuple[Any, str]:
        """Admission and run record. Refused in a room under its deletion barrier; the first run of an Autopilot
        session claims the session's `room.autopilot` effect in the same transaction (plan Anhang C.3)."""
        slash = spec.parsed_slash
        admission = self.effects.run_admission(
            spec.room_id, coordinator=ap_session is not None and spec.ap_session is None, locale=spec.locale)

        def guard(conn: Any) -> None:
            verify_check(conn, self.log, self.instances, spec.work_check_id, spec.room_id, spec.dedup_req_id,
                         spec.route.prompt, targets=spec.targets)

        run: Dict[str, Any] = {}
        try:
            run = self.log.create_run(
                guard=guard if spec.work_check_id else None,
                room_id=spec.room_id, run_id=spec.dedup_req_id if spec.scheduled_limits is not None else None,
                round_id=round_id, mode=spec.route.mode,
                prompt_preview=spec.route.prompt or spec.prompt_override or t(
                    "group.turn" if spec.group_inputs else "dispatch.discuss_preview", spec.locale),
                group_chat=bool(ap_session and spec.cmd.auto_mode == "group"),
                seat_configs=spec.targets, goal_id=active_goal_id, expected_workspace=spec.room["workspace_path"],
                slash_name=(slash.name if slash else ""), admission=admission,
            )
        except (RoomDeletionRejected, WorkItemError) as refused:
            self._reject_send(spec.request, refused)
        run_id = run["run_id"]
        if active_workflow_id:
            try:
                self.workflows.claim_driver(active_workflow_id, run_id)
            except WorkflowError:
                self.log.finish_run(run_id, status="cancelled")
                self.effects.settle(admission.effect_id, "cancelled")
                raise
        return admission, run_id

    def _reserve_goal_attempts(
        self, spec: WaveSpec, run_id: str, seat_scopes: Dict[str, Tuple[str, str]],
        target_policies: Dict[str, Dict[str, Any]], seat_attempts: Dict[str, Dict[str, Any]],
        seat_before_anchors: Dict[str, Dict[str, Any]],
    ) -> None:
        """Reserve a goal attempt per goal seat (with its workspace anchor) and journal the request in flight.

        Fills `seat_attempts` and `seat_before_anchors` as it goes, so the caller settles what was reserved
        when a later step fails.
        """
        room = spec.room
        ws_anchor_cache: Dict[str, Dict[str, Any]] = {}
        for cfg in spec.targets:
            h = cfg["handle"]
            g_rec = spec.seat_goals.get(h)
            if g_rec is None:
                continue
            if spec.confirmed_resume_revision is not None and g_rec.get("checkpoint", {}).get("attempt_id"):
                previous = self.ledger.get_attempt(g_rec["checkpoint"]["attempt_id"]) or {}
                b_anchor = previous.get("workspace_anchor_after") or {}
            else:
                scope_ws = seat_scopes[h][0]
                if scope_ws not in ws_anchor_cache:
                    ws_anchor_cache[scope_ws] = capture_workspace_anchor(scope_ws)
                b_anchor = ws_anchor_cache[scope_ws]
            seat_before_anchors[h] = b_anchor
            seat_mode_init = str(cfg.get("access_mode") or room.get("default_access_mode") or "read-only")
            seat_pol_init = target_policies.get(h) or self.instances.seat_access_policy(cfg, seat_mode_init, locale=spec.locale)
            seat_attempts[h] = self.ledger.create_attempt(
                goal_id=g_rec["goal_id"],
                run_id=run_id,
                seat_handle=h,
                external_thread_id=str(g_rec.get("external_thread_id") or ""),
                status="reserved",
                workspace_anchor_before=b_anchor,
                external_effects={
                    "access_mode": str(seat_pol_init.get("effective_access_mode") or seat_mode_init),
                    "configured_access_mode": seat_mode_init,
                    "effective_access_mode": str(seat_pol_init.get("effective_access_mode") or seat_mode_init),
                    "policy_enforceable": bool(seat_pol_init.get("enforceable")),
                    "blocks_file_writes": bool(seat_pol_init.get("blocks_file_writes")),
                    "blocks_shell": bool(seat_pol_init.get("blocks_shell")),
                    "blocks_mcp_mutations": bool(seat_pol_init.get("blocks_mcp_mutations")),
                    "enforcement": str(seat_pol_init.get("enforcement") or ""),
                    "mutating_sent": False,
                },
            )
        active_attempt: Optional[Dict[str, Any]] = (
            seat_attempts.get(spec.targets[0]["handle"]) or (next(iter(seat_attempts.values())) if seat_attempts else None)
        )
        if active_attempt is not None:
            with self.log._write() as conn:
                conn.execute("UPDATE runs SET attempt_id = ? WHERE run_id = ?", (active_attempt["attempt_id"], run_id))
        run_request, request_scope = spec.request
        if run_request:
            self.ledger.update_request(
                run_request, scope_room_id=request_scope,
                status="in_flight",
                result={"room_id": spec.room_id, "goal_id": spec.active_goal["goal_id"] if spec.active_goal else ""},
                run_id=run_id,
                attempt_id=(active_attempt["attempt_id"] if active_attempt else ""),
            )

    def _register_wave(self, wave: WaveRunner) -> None:
        """Register the run (Stop, queued notes, shutdown find it); a session root supersedes the room's older
        sessions. Refused (`RoomDeletionRejected`) when the room's deletion barrier rose after `create_run`."""
        ctx = wave.ctx
        room_id, run_id, ap_session = ctx.room_id, ctx.run_id, ctx.ap_session
        superseded_wakers: List[Callable[[], None]] = []
        # A barrier raised after `create_run` refuses the run before registration. One raised later still holds:
        # every seat claims its `seat.turn.start` effect, which a room under its barrier refuses (Anhang C.2).
        room_deleting = self._room_work.is_room_deleting(room_id)
        with self.runs.lock:
            if not room_deleting:
                self.runs.run_events[run_id] = ctx.done_ev
                self.runs.room_cancel_events.setdefault(room_id, []).append(ctx.cancel_ev)
                if ap_session is not None:
                    if wave.session_root:
                        superseded_wakers = self.autopilot.supersede_and_list_locked(room_id, ap_session)
                    ap_session.run_id = run_id
                    ap_session.run_ids.add(run_id)
                self.runs.inflight_runs[run_id] = ctx.inflight
        if room_deleting:
            # Nothing was started: `open_wave` closes the persisted run and its reserved attempts (as `cancelled`)
            # so the deletion does not wait for a writer that never existed.
            raise RoomDeletionRejected(t("dispatch.app.room_deleting", ctx.run_locale, room=room_id))
        for cb in superseded_wakers:
            try:
                cb()
            except Exception:
                logger.debug("superseded autopilot waker failed", exc_info=True)
        if ctx.serial_chat and len(ctx.targets) > 1:
            wave.mark_serial_peers_waiting(ctx.targets[1:], ctx.targets[0]["handle"])
        self._rooms.ensure_cancel_watcher()
        if ctx.scheduled_limits and "seconds" in ctx.scheduled_limits:
            timer = threading.Timer(ctx.scheduled_limits["seconds"], self._rooms.stop_room_run, args=(room_id,),
                                    kwargs={"run_id": run_id})
            timer.daemon = True
            timer.start()
            ctx.deadline_timer = timer

    def _dispatch_wave(self, wave: WaveRunner, *, timeout: Optional[int],
                       explicit_auto_mode: bool) -> Optional[Union[GroupChat, AutopilotCoordinator]]:
        """Start the wave from a short coordinator-pool job; a session root starts its Autopilot coordinator.

        No pool thread waits for the wave: its seats settle it (and step the coordinator) when they finish. The
        room executor stays counted until the wave settled or the session ended; room deletion waits for it,
        since a run can still write into the room after its record was finalized.
        """
        coordinator: Optional[Union[GroupChat, AutopilotCoordinator]] = None
        if wave.session_root:
            coordinator = self.autopilot.coordinator_for(wave, timeout=timeout, explicit_auto_mode=explicit_auto_mode)
            job: Callable[[], None] = coordinator.start
        else:
            wave.on_settled = self._release_wave_executor
            job = functools.partial(self._start_wave, wave)
        self._room_work.track_room_executor(wave.ctx.room_id)
        try:
            self.executors.coord.submit(job)
        except Exception as exc:
            if isinstance(coordinator, GroupChat):
                coordinator.withdraw()
            self._abort_dispatch(wave, exc)
            raise
        return coordinator

    def _start_wave(self, wave: WaveRunner) -> None:
        try:
            wave.start()
        except WaveSubmitError as exc:
            logger.warning("run %s: %d of %d seats were submitted", wave.run_id, exc.submitted, len(wave.handles),
                           exc_info=exc.cause)
            if exc.submitted == 0:  # finalized without a settle callback
                self._room_work.release_room_executor(wave.ctx.room_id)

    def _release_wave_executor(self, wave: WaveRunner) -> None:
        self._room_work.release_room_executor(wave.ctx.room_id)

    def _abort_dispatch(self, wave: WaveRunner, exc: BaseException) -> None:
        """The dispatch job could not be submitted: release the room executor and abandon the unstarted run."""
        ctx = wave.ctx
        self._room_work.release_room_executor(ctx.room_id)
        self._abandon_unstarted(
            exc, room_id=ctx.room_id, run_id=ctx.run_id, locale=ctx.run_locale, targets=ctx.targets,
            seat_attempts=ctx.seat_attempts, resume=bool(ctx.parsed_slash and ctx.parsed_slash.action == "resume"),
            effect_id=ctx.admission_effect_id, request=(ctx.run_request, ctx.request_scope), wave=wave)

    def _abandon_unstarted(self, exc: BaseException, *, room_id: str, run_id: str, locale: str,
                           targets: Sequence[Dict[str, Any]], seat_attempts: Dict[str, Dict[str, Any]], resume: bool,
                           effect_id: Optional[str], request: Tuple[str, str], wave: Optional[WaveRunner]) -> None:
        """Compensate a run whose seats never started (its wave failed to open or to be dispatched; `exc`).

        Undo the wave's registration (and list a session root no more), settle the reserved goal attempts, end
        the seats and the run (`cancelled` with `dispatch.app.room_deleting` when the room's deletion barrier
        refused it, as a refused seat claim ends; else `error` with `error.not_started`), settle a session
        root's `room.autopilot` effect and fail the request journal: nothing was sent to a provider, so the
        outcome is known. Each step is logged on failure and never masks `exc`, which the caller re-raises.
        """
        refused = isinstance(exc, RoomDeletionRejected)
        if refused:
            status, note = "cancelled", t("dispatch.app.room_deleting", locale, room=room_id)
        else:
            status, note = "error", t("error.not_started", locale, error=redact_text(error_text(exc, locale)))
        steps: List[Tuple[str, Callable[[], Any]]] = []
        if wave is not None:
            steps.append(("unregister the wave", functools.partial(self._unregister_unstarted, wave)))
        steps.extend((f"settle goal attempt {attempt['attempt_id']}", functools.partial(
            self.ledger.finish_unstarted_attempt, attempt["attempt_id"], run_id=run_id, cancelled=refused,
            resume=resume)) for attempt in seat_attempts.values())
        steps.extend((f"end seat @{cfg['handle']}", functools.partial(
            self.log.coalescer.update_seat, run_id, cfg["handle"], {"status": status, "error": note, "activity": ""}))
            for cfg in targets)
        steps.append(("finish the run", functools.partial(self.log.finish_run, run_id, status=status)))
        steps.append(("settle the session effect", functools.partial(
            settle_effect, self.effects, effect_id, "cancelled" if refused else "failed")))
        steps.append(("fail the request journal", functools.partial(self._journal_rejection, request, exc)))
        for what, step in steps:
            try:
                step()
            except Exception:
                logger.warning("run %s never started: could not %s", run_id, what, exc_info=True)
        if wave is not None:
            wave.ctx.done_ev.set()

    def _unregister_unstarted(self, wave: WaveRunner) -> None:
        """Undo `_register_wave` (deadline timer, run registry, a session root's listing); idempotent."""
        ctx = wave.ctx
        if ctx.deadline_timer is not None:
            ctx.deadline_timer.cancel()
        if wave.session_root and ctx.ap_session is not None:
            with self.runs.lock:
                self.autopilot.unlist_locked(ctx.room_id, ctx.ap_session)
        wave.unregister()

    def _send_response(self, wave: WaveRunner, coordinator: Optional[Union[GroupChat, AutopilotCoordinator]]) -> Dict[str, Any]:
        ctx = wave.ctx
        final_rid = (coordinator.summary.final_run_id if coordinator is not None else "") or ctx.run_id
        return {
            "run_id": ctx.run_id,
            "round_id": ctx.round_id,
            "room_id": ctx.room_id,
            "goal_id": ctx.active_goal_id,
            **({"goal_ids": {h: g["goal_id"] for h, g in ctx.seat_goals.items()}} if len(ctx.seat_goals) > 1 else {}),
            **({"workflow_id": ctx.active_workflow_id} if ctx.active_workflow_id else {}),
            **({"autopilot": coordinator.summary.to_dict()} if coordinator is not None else {}),
            "targets": [c["handle"] for c in ctx.targets],
            "question_event_id": ctx.question_ev["event_id"] if ctx.question_ev else "",
            "run": self.log.get_run(final_rid),
        }

    def execute_workflow_turn(self, w: WaveContext, wf: Dict[str, Any], seat: str, packet: Dict[str, Any],
                               verifier: bool, step: Dict[str, Any]) -> Dict[str, Any]:
        """One workflow step on `seat` (the `WorkflowEngine.drive` callback of a WORKFLOW wave)."""
        live_room = self.log.get_room(w.room_id)
        cfg = next((c for c in live_room["seat_configs"] if c["handle"] == seat and c["enabled"]), None)
        if not cfg or seat not in w.seat_scopes:
            raise keyed_error(WorkflowError, "workflow.err.seat_missing")
        if w.seat_cancelled(seat):
            raise keyed_error(InterruptedError, "workflow.err.stopped")
        if not dispatch_policy_current(self, w, seat):
            raise keyed_error(WorkflowError, "workflow.err.policy_changed")
        props = {"summary": {"type": "string"}}
        if verifier:
            props.update({"verdict": {"type": "string", "enum": ["approved", "rejected"]},
                          "counter_findings": {"type": "array", "items": {
                              "type": "object", "properties": {
                                  "code": {"type": "string"}, "message": {"type": "string"},
                                  "severity": {"type": "string", "enum": ["blocking", "advisory"]},
                                  "evidence_refs": {"type": "array", "items": {"type": "string"}}},
                              "required": ["code", "message", "severity", "evidence_refs"],
                              "additionalProperties": False}}})
        else:
            props.update({"evidence": {"type": "array", "items": {"type": "string"}},
                          "claims": {"type": "array", "items": {"type": "string"}}})
        schema = {"type": "object", "properties": props, "required": list(props), "additionalProperties": False}
        budget = wf["verifier_budget"] if verifier else wf["artifacts"]["budget"]
        # Native token caps for non-goal turns are unavailable. Do not dispatch
        # an unbounded turn when the caller explicitly requires one.
        if budget.get("max_tokens") is not None or (budget.get("max_usd") is not None and not self.instances.seat_has(cfg, _USD_BUDGET)):
            raise keyed_error(WorkflowError, "workflow.err.budget_unenforceable")
        usd = None if budget.get("max_usd") is None else budget["max_usd"] - budget["used_usd"]
        seconds = w.timeout_clamped if budget.get("max_seconds") is None else min(w.timeout_clamped, int(budget["max_seconds"] - budget["used_seconds"]))
        if usd is not None:
            usd = int(usd * 10000) / 10000
        if seconds < 1 or (usd is not None and usd < 0.0001):
            raise keyed_error(WorkflowError, "workflow.err.budget_exhausted")
        if not verifier and seat == wf["builder_seat"] and wf["artifacts"].get("confirmed_handover_id"):
            policy = self.instances.seat_access_policy(cfg, self.scopes.seat_execution_scope(live_room, cfg)[1])
            policy["policy_hash"] = self.scopes.compute_seat_policy_hash(w.room_id, seat)
            bundle = self.workflows.get_authorized_handover_bundle(
                wf["artifacts"]["confirmed_handover_id"], live_target_policy=policy)
            packet["confirmed_handover"] = bundle["workspace_payload"]
        instruction = ("Independently check the user's objective and criteria. Return your verdict." if verifier else
                       "Perform the current step for the user's objective. Cite workspace evidence as file:relative/path.")
        prompt = instruction + "\nReturn JSON matching " + json.dumps(schema) + "\n" + json.dumps(packet, ensure_ascii=False)
        native = None
        kind = workflow_kinds.find(wf["kind"])
        # The kind's own slash command runs natively as its like-named step (`WorkflowKind.native_command` for any
        # role, `native_single_step` for the builder) when the seat has the capability the kind names.
        capability = (kind.native_command or ("" if verifier else kind.native_single_step)) if kind else ""
        if (capability and step.get("name") == kind.name
                and self.instances.seat_has(cfg, attrgetter(capability))):
            proposed = parse_slash_command(step["title"])
            if proposed and proposed.name == kind.name and proposed.action != "invalid":
                native = proposed
        request = SeatTurnRequest(
            parsed_slash=native, slash_payload=native.to_dict() if native else None, timeout_clamped=seconds,
            workflow_prompt=None if (native and self.instances.seat_has(cfg, _EXPANDS_SLASH)) else prompt,
            workflow_schema=None if native else schema, verifier=verifier, workflow_usd=usd)
        deadline = threading.Timer(seconds, self._rooms.stop_room_run, args=(w.room_id,), kwargs={"run_id": w.run_id})
        deadline.daemon = True
        deadline.start()
        try:
            latest = SeatTurn(self, w, cfg, request).run() or {}
        finally:
            deadline.cancel()
        if not latest.get("ok"):
            if latest.get("status") in ("cancelled", "interrupted"):
                raise InterruptedError(latest.get("error") or "Workflow turn interrupted.")
            raise WorkflowError(latest.get("error") or "Workflow turn failed.")
        raw_reply = str(latest.get("text") or "").strip()
        obj = None
        try:
            obj = json.loads(raw_reply)
        except ValueError:
            fence_m = re.search(r"```(?:json)?\s*(\{[\s\S]*?\})\s*```", raw_reply, re.IGNORECASE)
            if fence_m:
                try:
                    obj = json.loads(fence_m.group(1))
                except ValueError:
                    obj = None
        if obj is None:
            non_schema_single = (
                not verifier
                and not wf.get("verifier_seat")
                and not self.instances.seat_has(cfg, lambda c: c.structured_output)
                and bool(raw_reply)
            )
            if not native and not non_schema_single:
                raise keyed_error(WorkflowError, "workflow.err.no_structured_result")
            obj = {"summary": raw_reply, "claims": [], "evidence": []}
        if (not isinstance(obj, dict) or not isinstance(obj.get("summary"), str) or not obj["summary"].strip()
                or (verifier and not isinstance(obj.get("counter_findings"), list))
                or (verifier and obj.get("verdict") not in ("approved", "rejected"))
                or (not verifier and any(not isinstance(obj.get(k), list) for k in ("claims", "evidence")))):
            raise keyed_error(WorkflowError, "workflow.err.incomplete_result")
        metadata = latest["event"]["metadata"]
        telemetry = metadata.get("usage") or {}
        obj["usage"] = {"tokens": telemetry.get("total_tokens", 0), "usd": telemetry.get("cost_usd", 0),
                        "seconds": metadata.get("duration_ms", 0) / 1000}
        return obj
