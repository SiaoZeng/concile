"""Multi-seat turn dispatch, streaming execution, dissent checks, and workflow step handoffs."""

from __future__ import annotations

import functools
import hashlib
import json
import math
import os
import re
import threading
import time
import uuid
from operator import attrgetter
from pathlib import Path
from typing import Any, Callable, Dict, List, NoReturn, Optional, Sequence, Tuple

from concile.autopilot import (
    DEFAULT_ROLLING_GRACE_S,
    build_autopilot_instruction,
    is_usage_limit_error,
    parse_seat_signal,
    preserve_compact_baseline,
    should_auto_compact,
    with_compact_baseline,
    with_compact_failure_cooldown,
)
from concile.event_log_rooms import RoomNotFoundError
from concile.execution_ledger import (
    LeaseConflictError,
    LeaseError,
    LeaseExpiredNeedsRecoveryError,
    StaleInteractionError,
    StaleLeaseOwnerError,
    TERMINAL_GOAL_STATUSES,
    goal_objective_matches,
    seat_lease_key,
    session_lease_key,
)
from concile.i18n import t, use_locale
from concile.orchestrator_cancel import RoomDeletionRejected, _strip_leading_target_mentions, room_admitted
from concile.providers import registry
from concile.providers.base import SeatRef, TurnCallbacks, TurnInput, run_turn
from concile.providers.drivers import EXEC_RESUME_SEND_METHOD, ROOM_FORK_PENDING_TRANSPORT
from concile.providers.registry import Instance
from concile.providers.slash_modes import NATIVE_SKILL_SOURCE, SESSION_COMMAND_SOURCE
from concile.redaction import (
    SessionResumeError,
    TurnCancelledError,
    TurnExecutionError,
    redact_nested,
    redact_text,
)
from concile.turns.coordinator import AutopilotCoordinator, WaveLaunch
from concile.turns.plan import (
    ROUTE_STOP,
    SESSION_CONTINUE,
    SESSION_START,
    CommandRoute,
    RoundPlan,
    RoundState,
    SeatFacts,
    SendCommand,
    btw_fork_allowed,
    btw_sidecar_allowed,
    embedded_native_slash_rejection,
    needs_verifier_probe,
    plan_btw_access,
    plan_round,
    plan_timeouts,
    route_send,
)
from concile.slash_commands import (
    COMMAND_SPECS_BY_NAME,
    expands_natively,
    find_embedded_agy_slash,
    format_prompt_for_provider,
    parse_slash_command,
    read_workspace_skill,
    seat_execution_kind,
    validate_slash_dispatch,
)
from concile.turns.waves import (
    AutopilotSession,
    InflightRun,
    WaveContext,
    WaveKind,
    WaveRunner,
    WaveSpec,
    WaveSubmitError,
)
from concile.workflows import WorkflowError
from concile.workspace_evidence import (
    capture_workspace_anchor,
    compare_anchors,
    detect_git_root,
)
from concile.log import get_logger

logger = get_logger(__name__)

# Capability predicates for `_seat_has`.
_USD_BUDGET = attrgetter("usd_budget")
_EXPANDS_SLASH = attrgetter("native_slash_expansion")


class OrchestratorTurnMixin:
    """Multi-seat turn dispatch, streaming execution, dissent checks, and workflow step handoffs."""

    def _maybe_auto_compact_seat(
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
        inst = self._seat_instance(cfg)
        if not isinstance(inst, Instance) or not inst.capabilities.native_compact:
            return
        handle = str(cfg.get("handle") or "")
        room_id = str(room.get("room_id") or "")
        prev_usage = sess.get("last_usage") if isinstance(sess.get("last_usage"), dict) else {}
        last_seq = int(sess.get("last_projected_seq") or 0)
        needs_compact, reason = should_auto_compact(inst.capabilities, prev_usage, last_projected_seq=last_seq)
        if not needs_compact:
            return

        compact_timeout = max(30, min(int(timeout_s or 180), 180))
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
                             cancellation_requested=cancellation_requested)
            comp_out = inst.open_session(SeatRef(room_id, handle)).compact(
                turn, TurnCallbacks(on_status=on_status), before_send=_on_compact_send, slash_payload=compact_slash_dict)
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
                metadata={"auto_compact": True, "seat_handle": handle, "reason": reason},
            )
        except (TurnCancelledError, LeaseError, StaleLeaseOwnerError):
            raise
        except Exception as exc:
            # Fail-open: record ONLY a retry cooldown timestamp without faking compaction success.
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
                    metadata={"auto_compact": False, "seat_handle": handle, "error": redact_text(str(exc))[:200]},
                )
            except Exception:
                logger.debug("auto-compact: could not record the failure note", exc_info=True)
        finally:
            try:
                self.log.coalescer.update_seat(run_id, handle, {"activity": ""})
            except Exception:
                logger.debug("auto-compact: could not clear the seat activity", exc_info=True)

    @staticmethod
    def _seat_turn_facts(
        caps: Any,
        cfg: Dict[str, Any],
        room: Dict[str, Any],
        seat_goal: Optional[Dict[str, Any]],
        *,
        slash_payload: Any,
        command_entry: Optional[Dict[str, Any]],
        parsed_slash: Any,
        scheduled_limits: Optional[Dict[str, Any]],
        workflow_usd: Optional[float],
        workflow_schema: Any,
        workflow_prompt: Optional[str],
        access_mode: str,
        fork_pending: bool,
        btw_sidecar: bool,
        btw_fork: bool,
        native_slash: bool,
        on_mutating_send: Any,
        on_goal_event: Any,
    ) -> Dict[str, Any]:
        """Provider-neutral facts of one seat turn; the seat's driver derives its turn extras from them."""
        seat_goal_id = seat_goal["goal_id"] if seat_goal else ""
        eff_slash = None
        if caps.slash_payload:
            eff_slash = dict(slash_payload) if isinstance(slash_payload, dict) else None
            if command_entry and command_entry["origin"] == NATIVE_SKILL_SOURCE[0] and command_entry.get("path"):
                eff_slash.update(skill_name=command_entry["wire_name"], skill_path=command_entry["path"])
            if seat_goal_id and parsed_slash and parsed_slash.action == "resume" and seat_goal is not None:
                eff_slash = {"name": "goal", "action": "resume", "subcommand": "resume", "arg": seat_goal["objective"]}
        budget_tokens: Optional[int] = None
        if seat_goal is not None and seat_goal.get("budget_tokens") is not None:
            budget_tokens = max(1, int(seat_goal["budget_tokens"]) - int(seat_goal.get("used_tokens") or 0))
        rem_budget_usd: Optional[float] = None
        if seat_goal is not None and seat_goal.get("budget_usd") is not None:
            rem_budget_usd = max(0.01, float(seat_goal["budget_usd"]) - float(seat_goal.get("used_usd") or 0.0))
        if scheduled_limits and "usd" in scheduled_limits:
            # The CLI accepts four decimals. Round down to honor the requested cap.
            sched_usd = int(scheduled_limits["usd"] * 10000) / 10000
            rem_budget_usd = min(rem_budget_usd or sched_usd, sched_usd)
        is_session_command = bool(command_entry and command_entry["origin"] == SESSION_COMMAND_SOURCE[0])
        return {
            "slash": eff_slash,
            "output_schema": workflow_schema,
            "goal_mode": bool(seat_goal_id),
            "budget_tokens": budget_tokens,
            "on_goal_event": on_goal_event,
            "on_mutating_send": on_mutating_send,
            "max_budget_usd": min(rem_budget_usd or workflow_usd, workflow_usd) if workflow_usd else rem_budget_usd,
            "fork_pending": fork_pending,
            "add_dirs": None if room.get("worktree_enabled") else list(room.get("extra_dirs") or []) or None,
            "seat": cfg,
            "session_command": command_entry["wire_name"] if is_session_command and command_entry else "",
            "sidecar": btw_sidecar,
            "btw_fork": btw_fork,
            "native_slash": native_slash,
            "agent": command_entry.get("agent") if command_entry and command_entry.get("agent") else "",
            # Warm follow-up processes only for plain chat turns with unrestricted access.
            "warm": bool(not parsed_slash and not seat_goal_id and workflow_prompt is None
                         and access_mode in ("turbo", "full-access", "danger-full-access")),
        }

    def _resolve_rolling_grace_s(self) -> float:
        """Return coalesce grace window (seconds) before rolling idle Autopilot peers past a slow seat."""
        override = getattr(self, "_autopilot_rolling_grace_s", None)
        if override is not None:
            try:
                return max(0.0, float(override))
            except (TypeError, ValueError):
                return DEFAULT_ROLLING_GRACE_S
        raw = str(os.environ.get("CONCILE_AUTOPILOT_ROLLING_GRACE_S") or "").strip()
        if raw:
            try:
                return max(0.0, float(raw))
            except ValueError:
                return DEFAULT_ROLLING_GRACE_S
        return DEFAULT_ROLLING_GRACE_S

    def _sibling_multi_autopilot(self, room_id: str, targets: Sequence[Dict[str, Any]]) -> bool:
        """Whether a live multi-seat Autopilot session runs seats of the room outside `targets`.

        A 1-seat session must not start beside it (split-brain `quorum_done`); `plan_round` decides.
        """
        tgt_set = {c["handle"] for c in targets}
        with self._run_lock:
            return any(
                len(prev.participants) > 1
                and not prev.cancel_ev.is_set()
                and not prev.superseded_ev.is_set()
                and any(
                    info.get("room_id") == room_id and info.get("seat_handle") not in tgt_set
                    for info in self._active_seats.values()
                )
                for prev in self._autopilot_sessions.get(room_id, ())
            )

    @room_admitted
    def send_message(
        self,
        *,
        room_id: str,
        prompt: str,
        mode: str = "chat",
        explicit_targets: Optional[Sequence[str]] = None,
        attachment_ids: Optional[Sequence[str]] = None,
        timeout: Optional[int] = None,
        wait_seconds: int = 0,
        client_request_id: Optional[str] = None,
        scheduled_limits: Optional[Dict[str, float]] = None,
        confirmed_resume_revision: Optional[int] = None,
        reserved_request: Optional[Tuple[str, str]] = None,
        workflow_id: str = "",
        workflow_verifier: str = "",
        workflow_verify_only: bool = False,
        auto_mode: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Dispatch a user message: resolve it, take a pre-dispatch side path, or plan, open and dispatch one wave.

        An Autopilot session continues on its own (`turns/coordinator.AutopilotCoordinator`); its further waves
        never pass through here. `wait_seconds` waits for the run (for an Autopilot session: for the session).
        """
        room = self.log.get_room(room_id)
        if room is None:
            raise RoomNotFoundError(t("room.not_found", self._effective_locale(), room=room_id))
        if attachment_ids is not None and (
            not isinstance(attachment_ids, (list, tuple)) or any(not isinstance(aid, str) for aid in attachment_ids)
        ):
            raise ValueError(t("attachment.invalid_ids", self._effective_locale()))
        dedup_req_id = str(client_request_id or "").strip()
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
        clean_prompt = redact_text(str(prompt or "").strip())
        parsed_slash = parse_slash_command(clean_prompt) if clean_prompt else None
        self._validate_send_inputs(room["seat_configs"], parsed_slash, mode, explicit_targets, scheduled_limits,
                                   attachment_ids)
        cmd = SendCommand(
            prompt=clean_prompt, mode=mode, explicit_targets=tuple(explicit_targets or ()),
            has_attachments=bool(attachment_ids), scheduled=scheduled_limits is not None, workflow_id=workflow_id,
            workflow_verifier=workflow_verifier, timeout=timeout, auto_mode=auto_mode,
        )
        # Concile-native meta slash commands (`/stop [@seat]`, `/discuss`) and the target seats.
        route = route_send(cmd, parsed_slash, room["seat_configs"], locale=self._effective_locale())
        request = reserved_request or (dedup_req_id, room_id)
        if route.kind == ROUTE_STOP:
            return self._send_stop(room_id, route, request)
        spec = WaveSpec(
            room=room, room_id=room_id, locale=self._effective_locale(), cmd=cmd, route=route,
            targets=list(route.targets), request=request, dedup_req_id=dedup_req_id, raw_prompt=prompt,
            attachment_ids=attachment_ids, scheduled_limits=scheduled_limits,
            confirmed_resume_revision=confirmed_resume_revision, workflow_verify_only=workflow_verify_only,
        )
        early = self._send_side_path(spec)
        if early is None:
            early = self._prepare_turn(spec, explicit_targets)
        if early is not None:
            return early
        wave = self._open_wave(spec)
        coordinator = self._dispatch_wave(wave, timeout=timeout, explicit_auto_mode=auto_mode is not None)
        wait = max(0, min(int(wait_seconds), wave.ctx.timeout_clamped + 10))
        if wait > 0:
            wave.ctx.done_ev.wait(timeout=float(wait))
        return self._send_response(wave, coordinator)

    # ------------------------------------------------------------------ send_message: before the wave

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
                raise ValueError(t("scheduler.commands", self._effective_locale()))
            cfg = next((c for c in seat_configs if c["handle"] == list(explicit_targets or [])[0]), {})
            if not cfg.get("enabled") or ("usd" in scheduled_limits and not self._seat_has(cfg, _USD_BUDGET)):
                raise ValueError(t("scheduler.policy", self._effective_locale()))
        if attachment_ids and (parsed_slash is not None or mode != "chat"):
            raise ValueError(t("attachment.chat_only", self._effective_locale()))

    def _send_stop(self, room_id: str, route: CommandRoute, request: Tuple[str, str]) -> Dict[str, Any]:
        stop_seat_handles = list(route.stop_handles) if route.stop_handles is not None else None
        stopped = self.stop_room_run(room_id, seat_handles=stop_seat_handles)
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
        req_id, req_scope = request
        if req_id:
            try:
                self.ledger.update_request(
                    req_id,
                    scope_room_id=req_scope,
                    status="failed",
                    result={"error": redact_text(str(exc))[:400]},
                )
            except Exception:
                logger.debug("pre-dispatch rejection: could not mark the request failed", exc_info=True)
        raise exc

    def _send_side_path(self, spec: WaveSpec) -> Optional[Dict[str, Any]]:
        """Refuse a message without targets or into a room being deleted; else queued guidance or a live steer."""
        if not spec.targets:
            self._reject_send(spec.request, ValueError(t("error.no_active_seats", spec.locale)))
        # Queued guidance and the auto-live-steer below write into the room and return before run
        # registration, so the deletion fence is checked here too; the admission of this call
        # (`room_admitted`) makes the deletion wait for whatever passed this check before the fence.
        if self.is_room_deleting(spec.room_id):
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
            queued_res = self._attach_queued_seat_guidance(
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
        with self._run_lock:
            active_info = dict(self._active_seats.get(f"{room_id}:{tgt_h}") or {})
        if not active_info.get("run_id"):
            return None
        tgt_inst = self._seat_instance(spec.targets[0])
        if not (isinstance(tgt_inst, Instance) and registry.native_steering(tgt_inst)):
            return None
        steer_text = _strip_leading_target_mentions(spec.route.prompt, [tgt_h]) or spec.route.prompt
        try:
            steer_res = self.steer_seat(room_id, steer_text, seat_handle=tgt_h,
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
        except (RuntimeError, ValueError):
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
            return self._prepare_slash(spec, explicit_targets)
        return self._prepare_goal(spec)

    def _resolve_attachments(self, spec: WaveSpec) -> None:
        targets = spec.targets
        if any(not self._seat_has(cfg, lambda c: c.attachments) or not cfg.get("enabled") for cfg in targets):
            self._reject_send(spec.request, ValueError(t("attachment.target", spec.locale)))
        try:
            with use_locale(spec.locale):
                spec.attachment_inputs = self.attachments.codex_inputs(
                    spec.room_id, spec.attachment_ids, [cfg["handle"] for cfg in targets])
        except (ValueError, PermissionError) as att_exc:
            self._reject_send(spec.request, att_exc)

    def _prepare_slash(self, spec: WaveSpec, explicit_targets: Optional[Sequence[str]]) -> Optional[Dict[str, Any]]:
        room, slash, locale = spec.room, spec.parsed_slash, spec.locale
        catalog = self._slash_catalog(room, room.get("workspace_path") or "", locale,
                                      discover=slash.name not in COMMAND_SPECS_BY_NAME,
                                      probe_interview=slash.name == "grill-me")
        try:
            spec.command_entry = validate_slash_dispatch(slash, spec.targets, catalog=catalog,
                                                         worktrees_enabled=self.worktrees.is_enabled())
        except (ValueError, PermissionError) as slash_exc:
            self._reject_send(spec.request, slash_exc)
        entry = spec.command_entry
        if entry and entry.get("path") and entry["execution_kind"] == "prompt_template":
            spec.skill_text = redact_text(read_workspace_skill(entry, room.get("workspace_path") or ""))
        concile_slash_out = self._handle_concile_slash(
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

    # ------------------------------------------------------------------ send_message: `/goal`

    def _prepare_goal(self, spec: WaveSpec) -> Optional[Dict[str, Any]]:
        """P0-A1, P0-B3 & multi-seat consensus: `/goal` syntax, control actions and the durable goal lifecycle."""
        slash, locale = spec.parsed_slash, spec.locale
        if slash.action == "invalid":
            self._reject_send(spec.request, ValueError(t("goal.invalid_syntax", locale, detail=slash.error)))
        goal_entries = self._slash_catalog(spec.room, spec.room.get("workspace_path") or "", locale, discover=False)
        if slash.action not in ("status", "pause", "resume", "clear", "budget"):
            self._goal_start(spec, goal_entries)
            return None
        if not getattr(self, "_goal_lifecycle_enabled", False):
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
            result={"error": redact_text(str(exc))[:400]},
        )

    def _goal_control(self, spec: WaveSpec, goal_entries: Any) -> Dict[str, Any]:
        """`/goal status|pause|clear|budget` for one seat, else across every targeted seat with a goal."""
        if len(spec.targets) != 1:
            if spec.parsed_slash.action == "status":
                return self._goal_status_multi(spec)
            return self._goal_control_multi(spec, goal_entries)
        try:
            ctrl_out = self._handle_goal_control(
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
            if self._seat_thread_goal_api(cfg) is not None:
                og = self._observe_codex_goal_status(og)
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
                c_out = self._handle_goal_control(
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
        exhausted, detail = self._check_goal_budget_exhausted(cand)
        if exhausted:
            if cand["status"] != "budget_limited":
                self.ledger.transition_goal(cand["goal_id"], status="budget_limited")
            self._reject_send(request, ValueError(
                t("goal.budget_exhausted", locale, goal_id=cand["goal_id"], detail=detail)))
        if cand.get("external_thread_id"):
            key = session_lease_key(t_provider, self._session_instance(cfg), cand["external_thread_id"])
            if self.ledger.get_lease(key):
                self._reject_send(request, LeaseConflictError("Cannot resume while the provider session is leased."))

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
            if not isinstance(self._seat_instance(cfg), Instance):
                self._reject_send(spec.request, ValueError(t(
                    "goal.unsupported_provider", locale, seat=f"@{t_handle}", provider=t_provider or "unknown",
                    subcommand="start",
                )))
            if self._seat_has(cfg, lambda c: c.native_slash_expansion) and slash.escaped:
                self._reject_send(spec.request, ValueError(t(
                    "goal.unsupported_provider", locale, seat=f"@{t_handle}", provider=t_provider, subcommand="--",
                )))
            if self._seat_has(cfg, lambda c: c.durable_goal) and getattr(self, "_goal_lifecycle_enabled", False):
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
                if self._seat_has(cfg, lambda c: c.durable_goal) and getattr(self, "_goal_lifecycle_enabled", False):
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

    # ------------------------------------------------------------------ opening a wave

    def _open_wave(self, spec: WaveSpec) -> WaveRunner:
        """Plan the round (`turns/plan.plan_round`) and open its run: goals, workflow, opening event, run record,
        goal attempts, request journal and the run's registration. Returns the wave, not yet started."""
        room, room_id, locale, targets = spec.room, spec.room_id, spec.locale, spec.targets
        slash = spec.parsed_slash
        # I8 / D4: Reject embedded AGY slash command tokens inside native AGY slash arguments pre-event!
        native_reject = embedded_native_slash_rejection(slash, [(c["provider"], self._seat_caps(c)) for c in targets])
        if native_reject is not None:
            self._reject_send(spec.request, ValueError(native_reject.message))
        # P0-A3 & D3: Fail-closed dispatch guard when EVERY targeted seat has an unavailable/blocked access policy.
        seat_scopes = {cfg["handle"]: self._seat_execution_scope(room, cfg) for cfg in targets}
        dispatch_policy_hashes = {
            cfg["handle"]: self._compute_seat_policy_hash(room_id, cfg["handle"], room=room) for cfg in targets}
        target_policies = {
            cfg["handle"]: self._seat_access_policy(cfg, seat_scopes[cfg["handle"]][1], locale=locale)
            for cfg in targets}
        plan = self._plan_wave(spec, seat_scopes, target_policies)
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
        question_ev = self._open_question(spec, plan, round_id, active_goal_id, active_workflow_id)
        ap_session: Optional[AutopilotSession] = None
        if plan.autopilot.session == SESSION_CONTINUE:
            ap_session = spec.ap_session
        elif plan.autopilot.session == SESSION_START:
            ap_session = AutopilotSession(cancel_ev=threading.Event(), superseded_ev=threading.Event(),
                                          participants=[c["handle"] for c in targets])
        admission, run_id = self._create_wave_run(spec, round_id, active_goal_id, active_workflow_id, ap_session)
        seat_attempts, seat_before_anchors = self._reserve_goal_attempts(spec, run_id, seat_scopes, target_policies)
        timeouts = plan_timeouts(
            os.environ, timeout=spec.cmd.timeout, long_horizon=plan.long_horizon, scheduled_limits=spec.scheduled_limits,
            workflow_active=bool(active_workflow_id),
            goal_budget=(
                (int(spec.active_goal["budget_seconds"]), int(spec.active_goal.get("used_seconds") or 0))
                if spec.active_goal is not None and spec.active_goal.get("budget_seconds") is not None else None),
        )
        inflight = InflightRun(
            room_id=room_id, cancel_ev=threading.Event(),
            seat_cancel_evs={c["handle"]: threading.Event() for c in targets}, locale=locale,
            pending_serial_seats={c["handle"] for c in targets} if plan.serial_chat else set(),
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
            multi_seat_goal=bool(slash and slash.name == "goal" and len(targets) > 1), active_goal_id=active_goal_id,
            workflow_id=spec.cmd.workflow_id, active_workflow_id=active_workflow_id,
            workflow_verifier=spec.cmd.workflow_verifier, workflow_verify_only=spec.workflow_verify_only,
            confirmed_resume_revision=spec.confirmed_resume_revision, scheduled_limits=spec.scheduled_limits,
            question_ev=question_ev, run_request=spec.request[0], request_scope=spec.request[1],
            seat_scopes=seat_scopes, target_policies=target_policies, dispatch_policy_hashes=dispatch_policy_hashes,
            writers=list(plan.writers), strict_serial=plan.strict_serial, serial_chat=plan.serial_chat,
            parallel_shared_writers=plan.parallel_shared_writers, is_btw_slash=spec.route.is_btw,
            is_goal_slash=spec.route.is_goal, is_workflow_run=plan.is_workflow_run,
            effective_parallel=plan.parallel_writers, timeout_clamped=timeouts.timeout, idle_clamped=timeouts.idle,
            turn_auto_max_timeout=timeouts.auto_max, autopilot_active=plan.autopilot.active,
            effective_auto_mode=plan.autopilot.mode, ap_round=spec.cmd.autopilot_round,
            ap_max_rounds=plan.autopilot.max_rounds, ap_session=ap_session,
            all_enabled_handles=[c["handle"] for c in room["seat_configs"] if c.get("enabled")],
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
        self._register_wave(wave, spec.request)
        return wave

    def _plan_wave(self, spec: WaveSpec, seat_scopes: Dict[str, Tuple[str, str]],
                   target_policies: Dict[str, Dict[str, Any]]) -> RoundPlan:
        """The round plan (`turns/plan.py`): verifier, writer set and serialization, workflow, Autopilot."""
        route, targets, locale, room = spec.route, spec.targets, spec.locale, spec.room
        probe_ro = needs_verifier_probe(route, len(targets))
        plan = plan_round(RoundState(
            route=route,
            seats=tuple(SeatFacts(
                handle=c["handle"], provider=str(c.get("provider") or ""), caps=self._seat_caps(c),
                workspace=seat_scopes[c["handle"]][0], access_mode=seat_scopes[c["handle"]][1],
                policy=target_policies[c["handle"]],
                read_only_blocked=bool(probe_ro and self._seat_access_policy(
                    c, "read-only", locale=locale).get("blocked")),
            ) for c in targets),
            room_serial_writers=bool(room.get("serial_writers", False)),
            worktree_enabled=bool(room.get("worktree_enabled")),
            room_auto_mode=room.get("auto_mode", "off"),
            room_auto_max_rounds=room.get("auto_max_rounds", 12),
            durable_goal_run=spec.durable_goal_run,
            sibling_multi_autopilot=self._sibling_multi_autopilot(spec.room_id, targets),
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
        run: Dict[str, Any] = {}
        try:
            run = self.log.create_run(
                room_id=spec.room_id, run_id=spec.dedup_req_id if spec.scheduled_limits is not None else None,
                round_id=round_id, mode=spec.route.mode,
                prompt_preview=spec.route.prompt or spec.prompt_override or t("dispatch.discuss_preview", spec.locale),
                seat_configs=spec.targets, goal_id=active_goal_id, expected_workspace=spec.room["workspace_path"],
                slash_name=(slash.name if slash else ""), admission=admission,
            )
        except RoomDeletionRejected as refused:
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
        target_policies: Dict[str, Dict[str, Any]],
    ) -> Tuple[Dict[str, Dict[str, Any]], Dict[str, Dict[str, Any]]]:
        """Reserve a goal attempt per goal seat (with its workspace anchor) and journal the request in flight.

        Returns `(seat_attempts, seat_before_anchors)`.
        """
        room = spec.room
        seat_before_anchors: Dict[str, Dict[str, Any]] = {}
        seat_attempts: Dict[str, Dict[str, Any]] = {}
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
            seat_pol_init = target_policies.get(h) or self._seat_access_policy(cfg, seat_mode_init, locale=spec.locale)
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
        return seat_attempts, seat_before_anchors

    def _register_wave(self, wave: WaveRunner, request: Tuple[str, str]) -> None:
        """Register the run (Stop, queued notes, shutdown find it); a session root supersedes the room's older
        sessions. Refused when the room's deletion barrier rose after `create_run`."""
        ctx = wave.ctx
        room_id, run_id, ap_session = ctx.room_id, ctx.run_id, ctx.ap_session
        superseded_wakers: List[Callable[[], None]] = []
        # A barrier raised after `create_run` refuses the run before registration. One raised later still holds:
        # every seat claims its `seat.turn.start` effect, which a room under its barrier refuses (Anhang C.2).
        room_deleting = self.is_room_deleting(room_id)
        with self._run_lock:
            if not room_deleting:
                self._run_events[run_id] = ctx.done_ev
                self._room_cancel_events.setdefault(room_id, []).append(ctx.cancel_ev)
                if ap_session is not None:
                    if wave.session_root:
                        # Mark prior autopilot sessions as superseded (never `cancel_ev`!) so active
                        # turns finish cleanly without spurious `turn/interrupt` or false `user_stop`.
                        for prev_ap in self._autopilot_sessions.get(room_id, ()):
                            prev_ap.superseded_ev.set()
                            if prev_ap.wakeup_cb is not None:
                                superseded_wakers.append(prev_ap.wakeup_cb)
                        self._autopilot_sessions.setdefault(room_id, []).append(ap_session)
                    ap_session.run_id = run_id
                    ap_session.run_ids.add(run_id)
                self._inflight_runs[run_id] = ctx.inflight
        if room_deleting:
            # Nothing was started: close the persisted run and its reserved attempts so the deletion
            # does not wait for a writer that never existed.
            rejected_msg = t("dispatch.app.room_deleting", ctx.run_locale, room=room_id)
            for attempt in ctx.seat_attempts.values():
                self.ledger.update_attempt(attempt["attempt_id"], status="cancelled", ended=True)
            for cfg in ctx.targets:
                self.log.coalescer.update_seat(
                    run_id, cfg["handle"], {"status": "cancelled", "error": rejected_msg, "activity": ""})
            self.log.finish_run(run_id, status="cancelled")
            self.effects.settle(ctx.admission_effect_id, "cancelled")
            self._reject_send(request, RoomDeletionRejected(rejected_msg))
        for cb in superseded_wakers:
            try:
                cb()
            except Exception:
                logger.debug("superseded autopilot waker failed", exc_info=True)
        if ctx.serial_chat and len(ctx.targets) > 1:
            wave.mark_serial_peers_waiting(ctx.targets[1:], ctx.targets[0]["handle"])
        self._ensure_cancel_watcher()
        if ctx.scheduled_limits and "seconds" in ctx.scheduled_limits:
            timer = threading.Timer(ctx.scheduled_limits["seconds"], self.stop_room_run, args=(room_id,),
                                    kwargs={"run_id": run_id})
            timer.daemon = True
            timer.start()
            ctx.deadline_timer = timer

    # ------------------------------------------------------------------ dispatch

    def _dispatch_wave(self, wave: WaveRunner, *, timeout: Optional[int],
                       explicit_auto_mode: bool) -> Optional[AutopilotCoordinator]:
        """Start the wave from a short coordinator-pool job; a session root starts its Autopilot coordinator.

        No pool thread waits for the wave: its seats settle it (and step the coordinator) when they finish. The
        room executor stays counted until the wave settled or the session ended; room deletion waits for it,
        since a run can still write into the room after its record was finalized.
        """
        coordinator: Optional[AutopilotCoordinator] = None
        if wave.session_root:
            coordinator = AutopilotCoordinator(self, wave, timeout=timeout, explicit_auto_mode=explicit_auto_mode)
            job: Callable[[], None] = coordinator.start
        else:
            wave.on_settled = self._release_wave_executor
            job = functools.partial(self._start_wave, wave)
        self._track_room_executor(wave.ctx.room_id)
        try:
            self._coord_pool.submit(job)
        except Exception:
            self._abort_dispatch(wave)
            raise
        return coordinator

    def _start_wave(self, wave: WaveRunner) -> None:
        try:
            wave.start()
        except WaveSubmitError as exc:
            logger.warning("run %s: %d of %d seats were submitted", wave.run_id, exc.submitted, len(wave.handles),
                           exc_info=exc.cause)
            if exc.submitted == 0:  # finalized without a settle callback
                self._release_room_executor(wave.ctx.room_id)

    def _release_wave_executor(self, wave: WaveRunner) -> None:
        self._release_room_executor(wave.ctx.room_id)

    def _unlist_session_locked(self, room_id: str, session: AutopilotSession) -> None:
        ap_list = self._autopilot_sessions.get(room_id)
        if ap_list and session in ap_list:
            ap_list.remove(session)
        if ap_list is not None and not ap_list:
            self._autopilot_sessions.pop(room_id, None)

    def _abort_dispatch(self, wave: WaveRunner) -> None:
        """The dispatch job could not be submitted: unregister the run that never started."""
        ctx = wave.ctx
        self._release_room_executor(ctx.room_id)
        with self._run_lock:
            if wave.session_root and ctx.ap_session is not None:
                self._unlist_session_locked(ctx.room_id, ctx.ap_session)
            evs = self._room_cancel_events.get(ctx.room_id)
            if evs and ctx.cancel_ev in evs:
                evs.remove(ctx.cancel_ev)
            if evs is not None and not evs:
                self._room_cancel_events.pop(ctx.room_id, None)
            self._inflight_runs.pop(ctx.run_id, None)
            self._run_events.pop(ctx.run_id, None)
        self._settle_effect(ctx.admission_effect_id, "failed")
        ctx.done_ev.set()

    def _launch_autopilot_wave(self, coordinator: AutopilotCoordinator, launch: WaveLaunch) -> WaveRunner:
        """Open and start the next wave of an Autopilot session (the coordinator's decision; no user message)."""
        self._raise_if_closed()  # `close()` admits no further wave
        room_id = coordinator.room_id
        with self.room_work_admission(room_id):
            room = self.log.get_room(room_id)
            if room is None:
                raise RoomNotFoundError(t("room.not_found", self._effective_locale(), room=room_id))
            cmd = SendCommand(
                prompt="", mode=launch.mode, explicit_targets=launch.targets, timeout=coordinator.timeout,
                auto_mode=coordinator.auto_mode, autopilot_round=launch.round_num,
                autopilot_max_rounds=coordinator.max_rounds, continues_autopilot=True,
                serial_writers_override=launch.serial_writers,
            )
            route = route_send(cmd, None, room["seat_configs"], locale=self._effective_locale())
            locale = self._effective_locale()
            if not route.targets:
                raise ValueError(t("error.no_active_seats", locale))
            if self.is_room_deleting(room_id):
                raise RoomDeletionRejected(t("dispatch.app.room_deleting", locale, room=room_id))
            wave = self._open_wave(WaveSpec(
                room=room, room_id=room_id, locale=locale, cmd=cmd, route=route, targets=list(route.targets),
                request=("", room_id), ap_session=coordinator.session, round_id=launch.round_id,
                prompt_override=launch.prompt_override, in_flight=launch.in_flight,
                late_results=launch.late_results, stream=launch.stream,
            ))
            coordinator.start_wave(wave)
        return wave

    def _end_autopilot_session(self, coordinator: AutopilotCoordinator) -> None:
        """The coordinator reached DONE: unlist the session, settle its effect, release the root run."""
        ctx = coordinator.root.ctx
        try:
            with self._run_lock:
                self._unlist_session_locked(ctx.room_id, coordinator.session)
            self._settle_effect(ctx.admission_effect_id,
                                "cancelled" if coordinator.session.cancel_ev.is_set() else "done")
            ctx.done_ev.set()
        finally:
            self._release_room_executor(ctx.room_id)

    def _send_response(self, wave: WaveRunner, coordinator: Optional[AutopilotCoordinator]) -> Dict[str, Any]:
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

    # ------------------------------------------------------------------ seat turns

    def _run_seat(self, w: WaveContext, cfg: Dict[str, Any], *, parsed_slash: Any, slash_payload: Any,
                  timeout_clamped: int, workflow_prompt=None, workflow_schema=None, verifier=False,
                  workflow_usd=None, queued_notes=None) -> None:
        handle = cfg["handle"]
        provider = cfg["provider"]
        model = cfg.get("model") or None
        effort = cfg.get("effort") or None
        seat_ws, access_mode = w.seat_scopes[handle]
        seat_policy = w.target_policies.get(handle) or self._seat_access_policy(
            cfg, access_mode, locale=w.run_locale
        )
        effective_access_mode = str(seat_policy.get("effective_access_mode") or access_mode)
        if verifier:
            access_mode = "read-only"
            seat_policy = self._seat_access_policy(cfg, access_mode, locale=w.run_locale)
            effective_access_mode = seat_policy["effective_access_mode"]
        elif w.is_btw_slash:
            # Cap `/btw` thinking effort to `medium` (fast side answers without mutating room config)
            # and enforce read-only on every provider where read-only is supported.
            effort, wants_read_only = plan_btw_access(effort, access_mode)
            if wants_read_only:
                ro_pol = self._seat_access_policy(cfg, "read-only", locale=w.run_locale)
                if not ro_pol.get("blocked"):
                    access_mode = "read-only"
                    seat_policy = ro_pol
                    effective_access_mode = str(ro_pol.get("effective_access_mode") or "read-only")
        profile = cfg.get("profile") or None
        run_key = f"{w.room_id}:{handle}"
        seat_goal = w.seat_goals.get(handle)
        seat_goal_id = seat_goal["goal_id"] if seat_goal else ""
        seat_attempt = w.seat_attempts.get(handle)
        seat_attempt_id = seat_attempt["attempt_id"] if seat_attempt else ""
        seat_before_anchor = w.seat_before_anchors.get(handle)
        seat_timeout_clamped = timeout_clamped
        seat_idle_clamped = w.idle_clamped
        seat_max_timeout: Optional[int] = (
            None
            if (workflow_prompt is not None or verifier or w.scheduled_limits)
            else w.turn_auto_max_timeout
        )
        if seat_goal is not None and seat_goal.get("budget_seconds") is not None:
            rem_secs_seat = max(1, int(seat_goal["budget_seconds"]) - int(seat_goal.get("used_seconds") or 0))
            seat_timeout_clamped = min(seat_timeout_clamped, rem_secs_seat)
            seat_idle_clamped = seat_timeout_clamped if seat_idle_clamped <= 0 else min(seat_idle_clamped, seat_timeout_clamped)
            seat_max_timeout = None
        use_progress_timeout = (
            seat_max_timeout is not None
            and (seat_max_timeout == 0 or seat_max_timeout > seat_timeout_clamped)
        )

        def _finish_unstarted(cancelled):
            nonlocal seat_attempt_id
            if seat_attempt_id:
                self.ledger.finish_unstarted_attempt(
                    seat_attempt_id, run_id=w.run_id, cancelled=cancelled,
                    resume=bool(parsed_slash and parsed_slash.action == "resume"),
                )
                seat_attempt_id = ""

        if seat_policy.get("blocked"):
            with w.serial_lock:
                w.unstarted_seats.discard(handle)
                w.pending_guidance.pop(handle, None)
            _finish_unstarted(False)
            block_msg = t(
                "policy.mode_blocked",
                w.run_locale,
                seat=f"@{handle}",
                mode=seat_policy.get("configured_access_mode") or access_mode,
                reason=seat_policy.get("reason") or effective_access_mode,
            )
            self.log.coalescer.update_seat(
                w.run_id,
                handle,
                {
                    "status": "error",
                    "error": block_msg,
                    "activity": "",
                    "configured_access_mode": access_mode,
                    "effective_access_mode": effective_access_mode,
                    "duration_ms": 0,
                },
            )
            with w.res_lock:
                w.results.append({"handle": handle, "ok": False, "status": "error", "error": block_msg, "text": ""})
            return
        seat_lock = self._get_seat_lock(w.room_id, handle)
        seat_cancel_ev = w.seat_cancel_evs.get(handle) or w.cancel_ev

        def _is_seat_cancelled() -> bool:
            return (
                w.cancel_ev.is_set()
                or seat_cancel_ev.is_set()
                or (w.ap_cancel_ev is not None and w.ap_cancel_ev.is_set())
            )

        def _stop_requested() -> bool:
            return any(
                directive["room_id"] == w.room_id
                and (directive["cancel_all"] or handle in directive["cancel_seats"])
                for directive in self.log.cancel_requested_runs([w.run_id])
            )

        # Serialize concurrent turns per seat so a running session is NEVER corrupted
        # or raced by a second `--resume` process. Exception: `/btw` side questions run
        # immediately as a stateless read-only sidecar when the target seat is busy!
        seat_lock_acquired = seat_lock.acquire(blocking=False)
        # Fail-closed (CONTRIBUTING #4): a concurrent sidecar is only safe when the provider
        # *enforces* read-only. Otherwise `/btw` queues behind the running turn like any writer.
        btw_sidecar = btw_sidecar_allowed(
            lock_acquired=seat_lock_acquired, is_btw=w.is_btw_slash,
            read_only_enforced=bool(seat_policy.get("blocks_file_writes")), has_goal=bool(seat_goal_id),
            workflow_turn=workflow_prompt is not None)
        if btw_sidecar:
            run_key = f"{w.room_id}:{handle}:btw:{w.run_id}"
        elif not seat_lock_acquired:
            self.log.coalescer.update_seat(
                w.run_id,
                handle,
                {
                    "status": "queued",
                    "activity": t("status.queued_waiting", w.run_locale),
                    "queued_note_mode": "" if w.is_workflow_run else "inline",
                },
            )
            while not seat_lock.acquire(timeout=0.2):
                if _is_seat_cancelled():
                    with w.serial_lock:
                        w.unstarted_seats.discard(handle)
                        w.pending_guidance.pop(handle, None)
                    stopped = _stop_requested()
                    status = "cancelled" if stopped else "interrupted"
                    _finish_unstarted(stopped)
                    err_text = t("error.cancelled_queued", w.run_locale)
                    self.log.coalescer.update_seat(
                        w.run_id,
                        handle,
                        {"status": status, "error": err_text, "activity": "", "queued_note_mode": "", "duration_ms": 0},
                    )
                    with w.res_lock:
                        w.results.append({"handle": handle, "ok": False, "status": status, "error": err_text, "text": ""})
                    return
            seat_lock_acquired = True

        started = time.monotonic()
        writer_fence = None
        seat_lease: Optional[Dict[str, Any]] = None
        session_lease: Optional[Dict[str, Any]] = None
        seat_fence: Optional[tuple] = None
        heartbeat_stop = threading.Event()
        seat_finished = threading.Event()
        mutating_sent_flag = [False]
        hold_for_recovery = False
        control_lock = threading.Lock()
        with self._run_lock:
            self._active_seats[run_key] = {
                "provider": provider,
                "instance": self._seat_instance_id(cfg),
                "run_id": w.run_id,
                "room_id": w.room_id,
                "seat_handle": handle,
                "control_lock": control_lock,
                "is_writer": bool(
                    not seat_policy.get("blocks_file_writes")
                    and not w.is_btw_slash
                    and not btw_sidecar
                ),
            }
        tot_toks = 0
        turn_cost_usd = 0.0
        seat_claim = self.effects.seat_turn(w.room_id, handle, w.run_id, sidecar=btw_sidecar, locale=w.run_locale)
        try:
            refusal = ""
            if not _is_seat_cancelled():
                # The lane's `seat.turn.start` effect is claimed in the transaction that acquires the
                # stage-1 cross-process fencing lease (`seat:<room>:<seat>`), so both commit or neither
                # (Anhang C.2/C.6); a `/btw` sidecar takes no seat lease and claims on its own.
                # I6: Never blindly reclaim an expired lease; require verified dead PID + no open attempt!
                s_key = seat_lease_key(w.room_id, handle)
                can_reclaim_seat = (lambda _cur, k=s_key: self._can_safely_reclaim_expired_lease(k)) if not seat_goal_id else False
                try:
                    seat_lease = seat_claim.claim(None if btw_sidecar else lambda guard: self.ledger.acquire_seat_lease(
                        room_id=w.room_id, seat_handle=handle, owner_id=self._owner_id, owner_pid=os.getpid(),
                        ttl_seconds=45.0, run_id=w.run_id, attempt_id=seat_attempt_id,
                        reclaim_expired=can_reclaim_seat, guard=guard))
                except RoomDeletionRejected as refused:
                    refusal = str(refused)
                except (LeaseConflictError, LeaseExpiredNeedsRecoveryError):  # incl. `EffectBusy`
                    _finish_unstarted(False)
                    raise
            if refusal or _is_seat_cancelled():
                stopped = bool(refusal) or _stop_requested()
                status = "cancelled" if stopped else "interrupted"
                _finish_unstarted(stopped)
                err_text = refusal or t("error.cancelled_stop", w.run_locale)
                self.log.coalescer.update_seat(
                    w.run_id, handle, {"status": status, "error": err_text, "activity": "", "duration_ms": 0})
                with w.res_lock:
                    w.results.append({"handle": handle, "ok": False, "status": status, "error": err_text, "text": ""})
                return

            if not btw_sidecar:
                seat_fence = (seat_lease["lease_key"], self._owner_id, seat_lease["generation"])
                # `/btw` on a seat whose read-only mode is NOT enforceable is a potential
                # writer and therefore takes the workspace writer fence like any other turn.
                if not seat_policy.get("blocks_file_writes"):
                    cwd = seat_ws or os.getcwd()
                    root = str(detect_git_root(cwd) or Path(cwd).resolve())
                    writer_key = "workspace:" + hashlib.sha256(os.fsencode(root)).hexdigest()
                    with self._run_lock:
                        sibling_peer_active = any(
                            info.get("room_id") == w.room_id
                            and info.get("seat_handle") != handle
                            and bool(info.get("is_writer"))
                            for info in self._active_seats.values()
                        )
                    rolling_multi_seat_ap = bool(
                        w.ap_session is not None
                        and w.ap_session.rolling_multi_writer
                    )
                    share_workspace_with_room_peers = w.parallel_shared_writers or (
                        (sibling_peer_active or rolling_multi_seat_ap)
                        and not w.serial_chat
                        and not (w.strict_serial and w.mode == "chat")
                        and not w.is_goal_slash
                        and not w.workflow_id
                        and w.mode in ("chat", "discuss")
                        and not w.room.get("worktree_enabled")
                        and self.ledger.get_lease(writer_key) is None
                    )
                    if share_workspace_with_room_peers:
                        # Peers in the same parallel chat/discuss run share the workspace,
                        # but still respect an active exclusive fence or an unrecovered expired fence.
                        active_ws_lease = self.ledger.get_lease(writer_key)
                        if active_ws_lease is not None and str(active_ws_lease.get("run_id") or "") != w.run_id:
                            ws_att_id = str(active_ws_lease.get("attempt_id") or "")
                            ws_att = self.ledger.get_attempt(ws_att_id) if ws_att_id else None
                            if ws_att is not None and str(ws_att.get("status") or "") == "outcome_unknown":
                                _finish_unstarted(False)
                                raise LeaseExpiredNeedsRecoveryError(
                                    self.ledger.describe_expired_lease_recovery(writer_key, active_ws_lease)
                                )
                            if float(active_ws_lease.get("expires_at") or 0) > time.time():
                                _finish_unstarted(False)
                                raise LeaseConflictError(
                                    f"Workspace {root!r} is currently locked by another active run."
                                )
                            if not self._can_safely_reclaim_expired_lease(writer_key):
                                _finish_unstarted(False)
                                raise LeaseExpiredNeedsRecoveryError(
                                    self.ledger.describe_expired_lease_recovery(writer_key, active_ws_lease)
                                )
                    else:
                        try:
                            writer_lease = self.ledger.acquire_workspace_lease(
                                writer_key, room_id=w.room_id, seat_handle=handle, owner_id=self._owner_id,
                                owner_pid=os.getpid(), run_id=w.run_id, attempt_id=seat_attempt_id,
                                reclaim_expired=(lambda _cur, k=writer_key: self._can_safely_reclaim_expired_lease(k)),
                            )
                        except (LeaseConflictError, LeaseExpiredNeedsRecoveryError):
                            _finish_unstarted(False)
                            raise
                        writer_fence = (writer_key, self._owner_id, writer_lease["generation"])
            session_fence_box: List[Optional[tuple]] = [None]

            def _assert_active_fences(conn=None) -> None:
                if btw_sidecar:
                    return
                fences = (seat_fence, writer_fence, session_fence_box[0])
                if conn is None:
                    self.ledger.assert_fences(fences)
                else:
                    for fence in fences:
                        self.ledger._assert_fence_locked(conn, fence)

            hb_slot_id = f"{w.run_id}:{handle}:{uuid.uuid4().hex[:6]}"

            def _current_hb_fences() -> List[Any]:
                if heartbeat_stop.is_set():
                    return []
                out_f: List[Any] = []
                if seat_lease is not None:
                    out_f.append((seat_lease["lease_key"], self._owner_id, seat_lease["generation"]))
                if writer_fence:
                    out_f.append(writer_fence)
                cur_sess = session_lease
                if cur_sess is not None:
                    out_f.append((cur_sess["lease_key"], self._owner_id, cur_sess["generation"]))
                return out_f

            self._register_hb_slot(hb_slot_id, _current_hb_fences)

            # Build projection AFTER acquiring the seat lock so we always see the
            # latest external_thread_id, last_projected_seq, and peer replies.
            with w.serial_lock:
                w.unstarted_seats.discard(handle)
                extra_queued_notes = list(w.pending_guidance.pop(handle, ()))
            raw_queued_notes = list(queued_notes or ()) + extra_queued_notes
            effective_queued_notes: List[Dict[str, Any]] = []
            for q_item in raw_queued_notes:
                pub_ev = q_item.get("published")
                if pub_ev is not None:
                    pub_ev.wait(timeout=2.0)
                if not q_item.get("failed"):
                    effective_queued_notes.append(q_item)
            ap_extra_instr = (
                build_autopilot_instruction(
                    w.effective_auto_mode,
                    round_num=w.ap_round,
                    max_rounds=w.ap_max_rounds,
                    phase=w.mode,
                    peer_handles=[h for h in w.all_enabled_handles if h != handle],
                    in_flight_handles=[h for h in w.ap_in_flight if h != handle],
                    late_result_handles=[
                        *(h for h in w.ap_late_results if h != handle),
                        # Post-settle continuations of peers delivered during this session.
                        *self._take_autopilot_late_continuations(w.ap_session, handle),
                    ],
                )
                if w.autopilot_active
                else ""
            )
            proj = self.log.build_projection(
                w.room_id,
                target_seat=handle,
                mode=w.mode,
                current_round_id=w.round_id,
                prompt_override=w.ap_prompt_override,
                extra_instruction=ap_extra_instr,
                parallel_writers=w.effective_parallel,
                room=w.room,
            )
            seat_caps = self._seat_caps(cfg)
            agy_native_slash_active = bool(
                parsed_slash is not None
                and expands_natively(parsed_slash.name, provider, seat_caps)
                and parsed_slash.action in ("run", "start")
                and not parsed_slash.escaped
            )
            # I7 & I8: Track ONLY the exact event seqs actually sent in this turn's prompt!
            isolated_command = (agy_native_slash_active or
                                (seat_caps is not None and seat_caps.native_goal == "slash_prompt"
                                 and parsed_slash and parsed_slash.name == "goal") or
                                (w.command_entry and w.command_entry["origin"] == SESSION_COMMAND_SOURCE[0]))
            if isolated_command:
                turn_projected_seqs: List[int] = [int(w.question_ev["seq"])] if w.question_ev else []
            else:
                turn_projected_seqs = list(proj.get("projected_seqs") or [])
            if workflow_prompt is not None:
                turn_projected_seqs = []
            # Inject queued user guidance added while this seat waited to start.
            # Never inject or acknowledge queued notes on `workflow_prompt` turns (I7).
            isolated_guidance_block = ""

            def _apply_queued_notes(target_proj: Dict[str, Any], target_seqs: List[int]) -> str:
                if not effective_queued_notes or workflow_prompt is not None:
                    return ""
                proj_seq_set = set(target_seqs)
                missing_notes: List[tuple] = []
                for q_item in effective_queued_notes:
                    q_seq = int(q_item.get("seq") or 0)
                    q_txt = redact_text(str(q_item.get("text") or "").strip())
                    if not q_txt:
                        continue
                    if isolated_command or q_seq <= 0 or q_seq not in proj_seq_set:
                        missing_notes.append((q_seq, q_txt))
                if not missing_notes:
                    return ""
                guidance_lines = "\n".join(f"- {txt}" for _, txt in missing_notes)
                if isolated_command:
                    if agy_native_slash_active and find_embedded_agy_slash(guidance_lines):
                        return ""
                    for q_seq, _ in missing_notes:
                        if q_seq > 0 and q_seq not in proj_seq_set:
                            target_seqs.append(q_seq)
                            proj_seq_set.add(q_seq)
                    return f"\n\n[Additional user guidance]:\n{guidance_lines}"
                target_proj["text"] = (
                    f"{target_proj['text']}\n\n## Queued User Guidance (added before your turn)\n{guidance_lines}"
                )
                for q_seq, _ in missing_notes:
                    if q_seq > 0 and q_seq not in proj_seq_set:
                        target_seqs.append(q_seq)
                        proj_seq_set.add(q_seq)
                return ""

            isolated_guidance_block = _apply_queued_notes(proj, turn_projected_seqs)
            context_delivered_flag = [False]

            sess = {} if btw_sidecar else (proj.get("session") if isinstance(proj.get("session"), dict) else (self.log.get_seat_session(w.room_id, handle) or {}))
            ext_tid = "" if btw_sidecar else str((seat_goal or {}).get("external_thread_id") or sess.get("external_thread_id") or "")
            btw_fork = btw_fork_allowed(
                is_btw=w.is_btw_slash, sidecar=btw_sidecar, session_id=ext_tid,
                can_fork=seat_caps is not None and seat_caps.fork_session)
            if btw_sidecar:
                # Build a compact Room Context Digest + live snapshot of the busy target seat
                # so `/btw` answers immediately without touching the active seat's lock or session.
                recent_evs = self.log.list_events(w.room_id, limit=200)
                q_ev_id = str((w.question_ev or {}).get("event_id") or "")
                digest_lines: List[str] = []
                for rev in recent_evs[-14:]:
                    if q_ev_id and str(rev.get("event_id") or "") == q_ev_id:
                        continue
                    author = str(rev.get("author_seat") or "user")
                    txt_snip = redact_text(str(rev.get("content") or "").strip())
                    if len(txt_snip) > 500:
                        txt_snip = txt_snip[:500] + "…"
                    if txt_snip:
                        digest_lines.append(f"- [{author}]: {txt_snip}")
                live_bits: List[str] = []
                for ar in self.log.list_runs(w.room_id, limit=6, include_all_running=True):
                    if str(ar.get("run_id") or "") == w.run_id:
                        continue
                    seat_map = ar.get("seat_states") if isinstance(ar.get("seat_states"), dict) else (
                        ar.get("seats") if isinstance(ar.get("seats"), dict) else {}
                    )
                    s_info = seat_map.get(handle) if isinstance(seat_map.get(handle), dict) else None
                    if s_info and str(s_info.get("status") or "") in ("running", "streaming", "queued"):
                        act_s = redact_text(str(s_info.get("activity") or "").strip())
                        part_s = redact_text(str(s_info.get("partial_text") or "").strip())
                        if len(part_s) > 1200:
                            part_s = "…" + part_s[-1200:]
                        if act_s:
                            live_bits.append(f"Current activity: {act_s}")
                        if part_s:
                            live_bits.append(f"Live partial output tail:\n{part_s}")
                        break
                q_body = redact_text(str((parsed_slash.arg if parsed_slash else "") or w.prompt or "").strip())
                parts_sc = [
                    f"SIDE QUESTION (`/btw`, READ-ONLY, LIVE SIDECAR): @{handle} is currently busy in an ongoing turn. "
                    "Answer the user's side question concisely and immediately using the live room context below "
                    "(and read-only workspace inspection only if needed). Do NOT modify files, run shell commands, "
                    "or interrupt the active task.",
                ]
                if live_bits:
                    parts_sc.append("## Busy Seat Live Status\n" + "\n".join(live_bits))
                if digest_lines:
                    parts_sc.append("## Recent Room Context\n" + "\n".join(digest_lines[-12:]))
                parts_sc.append("## User `/btw` Question\n" + q_body)
                proj["text"] = "\n\n".join(parts_sc)
                turn_projected_seqs = []
            if (seat_goal and seat_goal["checkpoint"].get("handover_interaction_id")
                    and not seat_goal.get("external_thread_id")):
                ext_tid = ""
            if _is_seat_cancelled():
                raise TurnCancelledError(t("error.cancelled_stop", w.run_locale))

            if seat_goal_id and seat_attempt_id:
                if w.serial_chat and w.confirmed_resume_revision is None:
                    seat_before_anchor = capture_workspace_anchor(seat_ws)
                    self.ledger.update_attempt(
                        seat_attempt_id,
                        workspace_anchor_before=seat_before_anchor,
                        fence=seat_fence,
                    )
                self.ledger.transition_goal(seat_goal_id, status="active", fence=seat_fence)
                self.ledger.update_attempt(seat_attempt_id, status="running", external_thread_id=ext_tid, fence=seat_fence)

            self.log.coalescer.update_seat(
                w.run_id,
                handle,
                {
                    "status": "running",
                    "partial_text": "",
                    "partial_thinking": "",
                    "activity": "",
                    "queued_note_mode": "",
                    "event_id": "",
                },
            )

            last_status_ts = [0.0]
            last_status_text = [""]

            def _on_delta(full_text: str, _chunk: str) -> None:
                if seat_finished.is_set():
                    return
                self.log.coalescer.update_seat(w.run_id, handle, {"status": "streaming", "partial_text": full_text})

            def _on_thinking(full_think: str, _chunk: str) -> None:
                if seat_finished.is_set():
                    return
                self.log.coalescer.update_seat(w.run_id, handle, {"status": "streaming", "partial_thinking": full_think})

            def _on_status(activity: str) -> None:
                if seat_finished.is_set():
                    return
                now_s = time.monotonic()
                if activity == last_status_text[0] and (now_s - last_status_ts[0]) < 1.0:
                    return
                is_rich = activity.startswith("Step #")
                if not is_rich and (now_s - last_status_ts[0]) < 0.25 and activity and last_status_text[0]:
                    return
                last_status_text[0] = activity
                last_status_ts[0] = now_s
                self.log.coalescer.update_seat(w.run_id, handle, {"activity": activity})

            def _bind_run_session(clean_tid: str) -> None:
                nonlocal session_lease
                _assert_active_fences()
                if session_lease is not None and session_lease["external_thread_id"] != clean_tid:
                    raise LeaseConflictError("Adapter returned a different session from the fenced run.")
                sess_key = session_lease_key(provider, self._session_instance(cfg), clean_tid)
                can_reclaim_sess = (lambda _cur, k=sess_key: self._can_safely_reclaim_expired_lease(k)) if not seat_goal_id else False
                session_lease = self.ledger.bind_session_lease(
                    room_id=w.room_id,
                    seat_handle=handle,
                    provider=provider,
                    profile_or_instance=self._session_instance(cfg),
                    external_thread_id=clean_tid,
                    owner_id=self._owner_id,
                    owner_pid=os.getpid(),
                    ttl_seconds=45.0,
                    run_id=w.run_id,
                    attempt_id=seat_attempt_id,
                    reclaim_expired=can_reclaim_sess,
                )
                session_fence_box[0] = (session_lease["lease_key"], self._owner_id, session_lease["generation"])

            def _on_session_bound(bound_tid: str, bound_transport: str) -> None:
                clean_tid = str(bound_tid or "").strip()
                if not clean_tid:
                    raise ValueError("Provider returned an empty session identity.")
                if btw_sidecar or btw_fork:
                    # Stateless `/btw` sidecar or ephemeral ACP fork MUST NOT overwrite canonical seat session!
                    self.log.coalescer.update_seat(w.run_id, handle, {"transport": bound_transport})
                    return
                if sess.get("transport") == ROOM_FORK_PENDING_TRANSPORT and clean_tid == sess.get("parent_thread_id"):
                    raise ValueError("Claude fork returned the original session identity.")
                _bind_run_session(clean_tid)
                # P0-B1: Persist external_thread_id immediately WITHOUT advancing last_projected_seq!
                self.log.upsert_seat_session(
                    w.room_id,
                    handle,
                    external_thread_id=clean_tid,
                    transport=bound_transport, guard=_assert_active_fences,
                )
                self.log.coalescer.update_seat(w.run_id, handle, {"thread_id": clean_tid, "transport": bound_transport})
                if seat_goal_id:
                    self.ledger.transition_goal(seat_goal_id, external_thread_id=clean_tid, fence=seat_fence)
                if seat_attempt_id:
                    self.ledger.update_attempt(seat_attempt_id, external_thread_id=clean_tid, fence=seat_fence)

            def _on_context_delivered() -> None:
                # I7: Acknowledge ONLY the exact events projected into this turn AFTER provider confirms input receipt!
                if context_delivered_flag[0]:
                    return
                if btw_sidecar or btw_fork:
                    context_delivered_flag[0] = True
                    return
                if turn_projected_seqs:
                    self.log.acknowledge_delivered_events(
                        w.room_id,
                        handle,
                        turn_projected_seqs,
                        floor_seq=int(proj.get("cold_start_floor_seq") or 0),
                        guard=_assert_active_fences,
                    )
                else:
                    _assert_active_fences()
                context_delivered_flag[0] = True

            saved_mutating_method = ""

            def _on_mutating_send(_method: str) -> None:
                nonlocal saved_mutating_method
                if _is_seat_cancelled() and _method != "thread/settings/update:restore":
                    raise TurnCancelledError(t("error.cancelled_queued", w.run_locale))
                # I6: Pre-send fenced journal & lease check MUST NOT swallow errors!
                # Any lost lease or SQLite error aborts BEFORE the external provider RPC is sent.
                _assert_active_fences()
                saved_mutating_method = str(_method or "")
                if _method == EXEC_RESUME_SEND_METHOD:
                    if session_lease is None:
                        raise LeaseError("Codex CLI resume requires an established session lease")
                    self.log.record_provider_send(
                        w.run_id, handle, _method, session_lease["external_thread_id"], _assert_active_fences)
                if seat_attempt_id:
                    self.ledger.update_attempt(
                        seat_attempt_id,
                        external_effects={
                            "access_mode": effective_access_mode,
                            "configured_access_mode": access_mode,
                            "effective_access_mode": effective_access_mode,
                            "policy_enforceable": bool(seat_policy.get("enforceable")),
                            "blocks_file_writes": bool(seat_policy.get("blocks_file_writes")),
                            "blocks_shell": bool(seat_policy.get("blocks_shell")),
                            "blocks_mcp_mutations": bool(seat_policy.get("blocks_mcp_mutations")),
                            "enforcement": str(seat_policy.get("enforcement") or ""),
                            "mutating_sent": True,
                            "mutating_method": str(_method or ""),
                        },
                        fence=seat_fence,
                    )
                mutating_sent_flag[0] = True

            def _on_turn_started(t_id: str, trn_id: str) -> None:
                _assert_active_fences()
                self.log.coalescer.update_seat(w.run_id, handle, {"thread_id": t_id, "turn_id": trn_id})
                if seat_attempt_id and trn_id:
                    self.ledger.update_attempt(seat_attempt_id, external_turn_id=trn_id, fence=seat_fence)

            def _on_provider_interaction(req_info: Dict[str, Any]) -> Dict[str, Any]:
                return self._request_provider_interaction(
                    room_id=w.room_id,
                    run_id=w.run_id,
                    goal_id=seat_goal_id,
                    seat_handle=handle,
                    req_info=req_info,
                    dispatch_policy_hash=w.dispatch_policy_hashes[handle],
                    cancel_ev=w.cancel_ev,
                    seat_cancel_ev=seat_cancel_ev,
                )

            def _on_codex_event(name: str, details: Dict[str, Any]) -> None:
                if name == "commandExecution/completed" and w.room.get("worktree_enabled") and not w.room.get("primary_writer"):
                    self.worktrees.observe_test_command(w.room_id, handle, seat_ws, details)
                if name == "thread/goal/set" and seat_goal_id:
                    goal = self.ledger.get_goal(seat_goal_id)
                    if (not goal or details.get("threadId") != goal["external_thread_id"]
                            or not goal_objective_matches(goal, details.get("objective"))):
                        raise TurnExecutionError("Codex acknowledged a different goal.", outcome_unknown=True)
                    native_id = details.get("id") or details.get("goalId")
                    created_at = details.get("createdAt")
                    if ((goal["provider_goal_id"] and native_id != goal["provider_goal_id"])
                            or (goal["provider_goal_created_at"] is not None
                                and goal["provider_goal_created_at"] != created_at)):
                        raise TurnExecutionError("Codex changed the bound goal identity.", outcome_unknown=True)
                    generation = created_at if type(created_at) is int and created_at > 0 else None
                    if generation != goal["provider_goal_created_at"] or (native_id and not goal["provider_goal_id"]):
                        self.ledger.transition_goal(
                            seat_goal_id, provider_goal_created_at=generation, provider_goal_id=native_id,
                            expected_revision=goal["revision"], fence=seat_fence,
                        )

            seat_turn_box: List[Any] = [None]

            def _invoke_provider(prompt_text: str, tid: Optional[str]) -> Dict[str, Any]:
                if w.scheduled_limits is not None:
                    expected_policy = w.dispatch_policy_hashes[handle]
                    if not expected_policy or self._compute_seat_policy_hash(w.room_id, handle) != expected_policy:
                        raise ValueError(t("scheduler.policy", w.run_locale))
                current_hash = self._compute_seat_policy_hash(w.room_id, handle)
                if not current_hash or current_hash != w.dispatch_policy_hashes[handle]:
                    raise ValueError(t("policy.dispatch_changed", w.run_locale, seat=handle))
                seat_turn_inst = self._seat_instance(cfg)
                seat_turn_box[0] = seat_turn_inst
                if not isinstance(seat_turn_inst, Instance):
                    raise ValueError(t("instance.unavailable", w.run_locale, instance=seat_turn_inst.instance_id,
                                       reason=redact_text(seat_turn_inst.reason)[:300]))
                turn_caps = seat_turn_inst.capabilities
                adapted_prompt = (
                    prompt_text
                    if btw_sidecar
                    else format_prompt_for_provider(
                        workflow_prompt if workflow_prompt is not None else prompt_text,
                        provider=provider,
                        slash=parsed_slash,
                        caps=turn_caps,
                    )
                )
                if w.command_entry and w.command_entry["origin"] == SESSION_COMMAND_SOURCE[0]:
                    if (w.command_entry["seat_sessions"].get(handle) != tid):
                        raise ValueError("ACP session changed after command selection.")
                    adapted_prompt = f"/{w.command_entry['wire_name']} {parsed_slash.arg}".rstrip()
                elif w.command_entry and w.command_entry["family"] == "skill" and w.command_entry["execution_kind"] == "prompt_template":
                    adapted_prompt = f"Use the {w.command_entry['wire_name']} skill"
                    if w.skill_text:
                        adapted_prompt += f".\n\n{w.skill_text}\n\n"
                    adapted_prompt += f"\n{prompt_text}"
                if (turn_caps.native_goal == "slash_prompt" and parsed_slash and parsed_slash.name == "goal"
                        and parsed_slash.action == "resume" and seat_goal is not None):
                    adapted_prompt = "/goal " + seat_goal["objective"]
                if isolated_guidance_block:
                    adapted_prompt = adapted_prompt + isolated_guidance_block
                fork_pending = sess.get("transport") == ROOM_FORK_PENDING_TRANSPORT
                facts = self._seat_turn_facts(
                    turn_caps, cfg, w.room, seat_goal, slash_payload=slash_payload, command_entry=w.command_entry,
                    parsed_slash=parsed_slash, scheduled_limits=w.scheduled_limits, workflow_usd=workflow_usd,
                    workflow_schema=workflow_schema, workflow_prompt=workflow_prompt, access_mode=access_mode,
                    fork_pending=fork_pending and not tid, btw_sidecar=btw_sidecar, btw_fork=btw_fork,
                    native_slash=agy_native_slash_active, on_mutating_send=_on_mutating_send,
                    on_goal_event=_on_codex_event if seat_goal_id or (
                        w.room.get("worktree_enabled") and not w.room.get("primary_writer")) else None,
                )
                session = seat_turn_inst.open_session(SeatRef(w.room_id, handle))
                turn = TurnInput(
                    room_id=w.room_id, seat=handle, run_id=w.run_id, run_key=run_key, prompt=adapted_prompt,
                    workspace_path=seat_ws, access_mode=access_mode, model=model, effort=effort,
                    native_session_id=tid or (sess.get("parent_thread_id") if fork_pending else None),
                    attachments=tuple(w.attachment_inputs), timeout_s=seat_timeout_clamped,
                    idle_timeout_s=seat_idle_clamped,
                    max_timeout_s=seat_max_timeout if use_progress_timeout else None,
                    mcp_profile=str(w.room.get("mcp_profile") or "lean"),
                    interactive_requests=self._interactive_approvals_enabled,
                    interaction_ttl_s=self._interaction_ttl_seconds,
                    extras=registry.turn_extras(seat_turn_inst, session.caps, facts),
                    cancellation_requested=_is_seat_cancelled,
                )
                return run_turn(session, turn, TurnCallbacks(
                    on_delta=_on_delta, on_thinking=_on_thinking, on_status=_on_status,
                    on_session_bound=_on_session_bound, on_context_delivered=_on_context_delivered,
                    on_turn_started=_on_turn_started, on_request=_on_provider_interaction,
                ))

            if ext_tid and not btw_sidecar:
                _bind_run_session(ext_tid)
            if w.confirmed_resume_revision is not None and seat_goal is not None:
                fresh = capture_workspace_anchor(seat_ws, prior_anchor=seat_before_anchor)
                if fresh["anchor_hash"] != seat_goal["checkpoint"]["workspace_anchor_hash"]:
                    raise StaleInteractionError(t("goal.resume_workspace_drift", w.run_locale))
            with use_locale(w.run_locale):
                if (
                    ext_tid
                    and not btw_sidecar
                    and not btw_fork
                    and not seat_goal_id
                    and workflow_prompt is None
                    and not (parsed_slash and parsed_slash.name in ("compact", "clear", "rewind", "stop", "model", "usage"))
                ):
                    self._maybe_auto_compact_seat(
                        room=w.room,
                        cfg=cfg,
                        sess=sess,
                        ext_tid=ext_tid,
                        run_id=w.run_id,
                        run_key=run_key,
                        seat_ws=seat_ws,
                        access_mode=access_mode,
                        timeout_s=seat_timeout_clamped,
                        run_locale=w.run_locale,
                        guard=_assert_active_fences,
                        on_status=_on_status,
                        cancellation_requested=_is_seat_cancelled,
                    )
                try:
                    out = _invoke_provider(proj["text"], ext_tid or None)
                except SessionResumeError:
                    if mutating_sent_flag[0] or seat_goal_id or isolated_command or sess.get("transport") == ROOM_FORK_PENDING_TRANSPORT:
                        raise
                    if session_lease is not None:
                        old_sess_fence = session_fence_box[0]
                        session_lease = None
                        session_fence_box[0] = None
                        if old_sess_fence is not None:
                            self.ledger.release_lease(*old_sess_fence)
                    # Only when the provider explicitly confirms the old thread is gone pre-execution:
                    # clear that seat's dead session and rebuild FULL chat history before retrying.
                    self.log.clear_seat_session(w.room_id, handle, guard=_assert_active_fences)
                    sess = {}
                    self.log.coalescer.update_seat(
                        w.run_id,
                        handle,
                        {"activity": t("status.session_reloading", w.run_locale)},
                    )
                    full_proj = self.log.build_projection(
                        w.room_id,
                        target_seat=handle,
                        mode=w.mode,
                        current_round_id=w.round_id,
                        prompt_override=w.ap_prompt_override,
                        extra_instruction=ap_extra_instr,
                        parallel_writers=w.effective_parallel,
                        force_full_history=True,
                    )
                    if not agy_native_slash_active and workflow_prompt is None:
                        turn_projected_seqs = list(full_proj.get("projected_seqs") or [])
                        _apply_queued_notes(full_proj, turn_projected_seqs)
                    ext_tid = ""
                    btw_fork = False
                    out = _invoke_provider(full_proj["text"], None)

            elapsed_ms = int((time.monotonic() - started) * 1000)
            new_tid = "" if btw_sidecar else (ext_tid if btw_fork else str(out.get("thread_id") or ext_tid))
            if not btw_sidecar and not btw_fork and new_tid and (session_lease is None or session_lease["external_thread_id"] != new_tid):
                _bind_run_session(new_tid)
            transport = str(out.get("transport") or provider)
            resp_model = str(out.get("model") or model or provider)
            resp_text = str(out.get("response") or "")
            thinking_text = str(out.get("thinking") or "")
            usage_raw = out.get("usage") if isinstance(out.get("usage"), dict) else {}
            cost_raw = out.get("cost_usd")
            if cost_raw is None and isinstance(out.get("cost"), dict):
                cost_raw = out["cost"].get("total")
            try:
                turn_cost_usd = float(cost_raw) if cost_raw is not None else 0.0
            except (TypeError, ValueError, OverflowError):
                cost_raw, turn_cost_usd = None, 0.0
            if not math.isfinite(turn_cost_usd) or turn_cost_usd < 0:
                cost_raw, turn_cost_usd = None, 0.0
            in_toks = int(usage_raw.get("input_tokens") or usage_raw.get("inputTokens") or 0)
            out_toks = int(usage_raw.get("output_tokens") or usage_raw.get("outputTokens") or 0)
            tot_toks = int(usage_raw.get("total_tokens") or usage_raw.get("totalTokens") or (in_toks + out_toks))
            telemetry_usage = redact_nested(
                {
                    **usage_raw,
                    "input_tokens": in_toks,
                    "output_tokens": out_toks,
                    "total_tokens": tot_toks,
                    **({"cost_usd": round(turn_cost_usd, 6)} if cost_raw is not None else {}),
                }
            )
            plan_payload = out.get("plan") if out.get("plan") else None
            diff_payload = out.get("diff") if out.get("diff") else None
            rate_limits_payload = out.get("rate_limits") if isinstance(out.get("rate_limits"), dict) else None

            seat_signal = (
                parse_seat_signal(
                    resp_text,
                    handle=handle,
                    enabled_handles=w.all_enabled_handles,
                    mode=w.mode,
                    ok=True,
                )
                if w.autopilot_active
                else None
            )
            ev_kind = "critique" if w.mode == "discuss" else "proposal"
            ev = self.log.append_event(
                w.room_id,
                author_seat=handle, guard=_assert_active_fences,
                kind=ev_kind,
                content=resp_text or t("msg.empty_reply", w.run_locale),
                round_id=w.round_id,
                metadata={
                    "run_id": w.run_id,
                    "provider": provider,
                    "label": cfg.get("label", handle),
                    "model": resp_model,
                    "effort": effort or out.get("effort") or "",
                    "access_mode": effective_access_mode,
                    "configured_access_mode": access_mode,
                    "effective_access_mode": effective_access_mode,
                    "transport": transport,
                    "duration_ms": elapsed_ms,
                    **({"slash": parsed_slash.name} if parsed_slash else {}),
                    **({"btw_sidecar": True} if btw_sidecar else {}),
                    **({"btw_fork": True} if btw_fork else {}),
                    **({"goal_id": seat_goal_id} if seat_goal_id else {}),
                    **({"workflow_id": w.active_workflow_id} if w.active_workflow_id else {}),
                    **({"autopilot": {**seat_signal, "round": w.ap_round, "max_rounds": w.ap_max_rounds}}
                       if seat_signal is not None else {}),
                    **({"answered_question_batches": out["answered_question_batches"]}
                       if seat_caps is not None and seat_caps.structured_interview != "never"
                       and "answered_question_batches" in out else {}),
                    **({"usage": telemetry_usage} if (tot_toks or cost_raw is not None or usage_raw) else {}),
                    "cost_reported": cost_raw is not None,
                    **({"cost_usd": round(turn_cost_usd, 6)} if cost_raw is not None else {}),
                    **({"plan": plan_payload} if plan_payload else {}),
                    **({"diff": diff_payload} if diff_payload else {}),
                    **({"rate_limits": rate_limits_payload} if rate_limits_payload else {}),
                    **({"thinking": thinking_text} if thinking_text else {}),
                    **({"fallback_reason": out["fallback_reason"]} if out.get("fallback_reason") else {}),
                },
            )
            # I7: Acknowledge ONLY the exact events actually transmitted into this turn PLUS this seat's own reply seq!
            # Never jump `last_projected_seq` past parallel peer events or unprojected history
            # (e.g. Codex `review/start`, standalone `/compact`/`/goal clear`, or native AGY slash without history).
            if not btw_sidecar and not btw_fork:
                if out.get("prompt_delivered", True):
                    ack_seqs = [*turn_projected_seqs, int(ev["seq"])]
                else:
                    ack_seqs = ([int(w.question_ev["seq"])] if w.question_ev else []) + [int(ev["seq"])]
                has_usage = bool(tot_toks or cost_raw is not None or usage_raw)
                is_manual_compact = bool(  # only a native compaction rebases usage; a template /compact is a model turn
                    parsed_slash and parsed_slash.name == "compact" and isinstance(seat_turn_box[0], Instance)
                    and seat_execution_kind("compact", provider, seat_turn_box[0].capabilities) == "native")
                if is_manual_compact:
                    persisted_usage: Optional[Dict[str, Any]] = with_compact_baseline(
                        sess.get("last_usage"),
                        telemetry_usage if has_usage else None,
                        seq=int(ev["seq"]),
                    )  # a warm process must not outlive the compaction
                    seat_turn_box[0].open_session(SeatRef(w.room_id, handle)).reset_warm_session(run_key)
                elif has_usage:
                    if (
                        seat_caps is not None and seat_caps.active_context_compaction
                        and not telemetry_usage.get("modelContextWindow")
                        and in_toks > 0
                    ):
                        prev_u = sess.get("last_usage") if isinstance(sess.get("last_usage"), dict) else {}
                        prev_in = int(prev_u.get("input_tokens") or prev_u.get("inputTokens") or 0)
                        delta_in = (in_toks - prev_in) if (prev_in > 0 and in_toks > prev_in) else in_toks
                        if delta_in > 0:
                            telemetry_usage["last_turn_input_tokens"] = delta_in
                    persisted_usage = preserve_compact_baseline(sess.get("last_usage"), telemetry_usage)
                else:
                    persisted_usage = None
                self.log.acknowledge_delivered_events(
                    w.room_id,
                    handle,
                    ack_seqs, guard=_assert_active_fences,
                    external_thread_id=new_tid,
                    transport=transport,
                    last_usage=persisted_usage,
                    floor_seq=int(proj.get("cold_start_floor_seq") or 0),
                )
            if seat_goal_id and seat_attempt_id:
                tok_delta = tot_toks
                state = out.get("goal_state") if isinstance(out.get("goal_state"), dict) else {}
                final_g_status = "cancelled" if out.get("goal_cleared") else self._map_codex_goal_status(str(state.get("status") or ""))
                if not final_g_status or final_g_status == "active":
                    if w.multi_seat_goal and resp_text.strip():
                        final_g_status = "completed"
                    else:
                        raise TurnExecutionError(t("goal.end_unobserved", w.run_locale), partial_text=resp_text,
                                                 thread_id=new_tid, outcome_unknown=True)
                sec_delta = max(0, int(round(elapsed_ms / 1000.0)))
                after_anchor = capture_workspace_anchor(seat_ws, prior_anchor=seat_before_anchor)
                self.ledger.update_attempt(
                    seat_attempt_id,
                    status="completed",
                    external_thread_id=new_tid,
                    external_turn_id=str(out.get("turn_id") or ""),
                    workspace_anchor_after=after_anchor,
                    tokens_delta=tok_delta,
                    cost_usd_delta=turn_cost_usd,
                    duration_ms=elapsed_ms,
                    ended=True,
                    fence=seat_fence,
                )
                updated_g = self.ledger.transition_goal(
                    seat_goal_id,
                    status=final_g_status,
                    external_thread_id=new_tid,
                    used_tokens_delta=tok_delta,
                    used_usd_delta=turn_cost_usd,
                    used_seconds_delta=sec_delta,
                    fence=seat_fence,
                )
                exhausted, _ = self._check_goal_budget_exhausted(updated_g)
                if exhausted and updated_g["status"] not in TERMINAL_GOAL_STATUSES:
                    self.ledger.transition_goal(seat_goal_id, status="budget_limited", fence=seat_fence)

            seat_finished.set()
            self.log.coalescer.update_seat(
                w.run_id,
                handle,
                {
                    "status": "completed",
                    "partial_text": resp_text,
                    "partial_thinking": thinking_text,
                    "activity": "",
                    "transport": transport,
                    "model": resp_model,
                    "thread_id": new_tid,
                    "event_id": ev["event_id"],
                    "duration_ms": elapsed_ms,
                    **({"usage": telemetry_usage} if (tot_toks or cost_raw is not None or usage_raw) else {}),
                    "cost_reported": cost_raw is not None,
                    **({"cost_usd": round(turn_cost_usd, 6)} if cost_raw is not None else {}),
                },
            )
            with w.res_lock:
                w.results.append({
                    "handle": handle,
                    "ok": True,
                    "status": "completed",
                    "text": resp_text,
                    "event": ev,
                    **({"signal": seat_signal} if seat_signal is not None else {}),
                })
        except (TimeoutError, TurnCancelledError, Exception) as exc:
            logger.debug("seat turn failed", exc_info=True)
            seat_finished.set()
            elapsed_ms = int((time.monotonic() - started) * 1000)
            err_text = redact_text(str(exc))
            raw_term = str(getattr(exc, "terminal_status", "") or "").strip().lower()
            is_unknown_outcome = bool(getattr(exc, "outcome_unknown", False) or (
                w.confirmed_resume_revision is not None and isinstance(exc, StaleInteractionError)
            ))
            if isinstance(exc, TurnCancelledError) or raw_term in ("cancelled", "interrupted"):
                confirmed = not isinstance(exc, TimeoutError) and not is_unknown_outcome
                seat_status = "cancelled" if confirmed and _stop_requested() else "interrupted"
            else:
                seat_status = "error"
            exc_partial = str(getattr(exc, "partial_text", "") or "").strip()
            exc_thinking = str(getattr(exc, "partial_thinking", "") or "").strip()
            exc_tid = str(getattr(exc, "thread_id", "") or "").strip()
            exc_usage = getattr(exc, "usage", None)
            if isinstance(exc_usage, dict) and exc_usage:
                try:
                    tot_toks = max(tot_toks, int(exc_usage.get("total_tokens") or 0))
                except (TypeError, ValueError):
                    logger.debug("seat error usage has no integer total_tokens", exc_info=True)
            # An error can carry an untrusted or stale thread ID. Only a
            # successful fenced binding may replace the canonical session.
            seat_patch: Dict[str, Any] = {
                "status": seat_status,
                "error": err_text,
                "activity": "",
                "duration_ms": elapsed_ms,
            }
            if exc_partial:
                seat_patch["partial_text"] = exc_partial
            if exc_thinking:
                seat_patch["partial_thinking"] = exc_thinking
            if exc_tid:
                seat_patch["thread_id"] = exc_tid
            if isinstance(exc_usage, dict) and exc_usage:
                seat_patch["usage"] = redact_nested(exc_usage)
            try:
                # The failed/interrupted seat's state and its partial checkpoint commit together, now,
                # instead of waiting for slow sibling peers in `finish_run()` (which retries a failure).
                self.log.coalescer.update_seat(w.run_id, handle, seat_patch, checkpoint=True)
            except Exception:
                logger.warning("could not persist the state and checkpoint of a failed seat", exc_info=True)
            if seat_goal_id and seat_attempt_id and seat_lease is not None:
                # A deterministic provider usage/rate-limit failure (`TurnExecutionError` with
                # `outcome_unknown=False`) ended cleanly on the provider side: mark the goal
                # `usage_limited` and release workspace/seat leases instead of trapping peers.
                terminal_usage_limit = bool(
                    isinstance(exc, TurnExecutionError)
                    and seat_status == "error"
                    and not is_unknown_outcome
                    and is_usage_limit_error(err_text)
                )
                try:
                    cur_g = self.ledger.get_goal(seat_goal_id)
                    after_anchor = capture_workspace_anchor(seat_ws, prior_anchor=seat_before_anchor)
                    effects_rec = {
                        "access_mode": effective_access_mode,
                        "configured_access_mode": access_mode,
                        "effective_access_mode": effective_access_mode,
                        "policy_enforceable": bool(seat_policy.get("enforceable")),
                        "blocks_file_writes": bool(seat_policy.get("blocks_file_writes")),
                        "blocks_shell": bool(seat_policy.get("blocks_shell")),
                        "blocks_mcp_mutations": bool(seat_policy.get("blocks_mcp_mutations")),
                        "enforcement": str(seat_policy.get("enforcement") or ""),
                        "mutating_sent": bool(mutating_sent_flag[0]),
                        **({"mutating_method": saved_mutating_method} if saved_mutating_method else {}),
                    }
                    diff_info = compare_anchors(seat_before_anchor, after_anchor, external_effects=effects_rec)
                    att_stat = (
                        "failed"
                        if terminal_usage_limit
                        else (
                            "outcome_unknown"
                            if (
                                is_unknown_outcome
                                or mutating_sent_flag[0]
                                or (diff_info["changed"] and seat_status != "completed")
                            )
                            else ("cancelled" if seat_status == "cancelled" else ("interrupted" if seat_status == "interrupted" else "failed"))
                        )
                    )
                    hold_for_recovery = att_stat == "outcome_unknown"
                    is_unknown_outcome = is_unknown_outcome or hold_for_recovery
                    updated_att = self.ledger.update_attempt(
                        seat_attempt_id,
                        status=att_stat,
                        external_thread_id=exc_tid or None,
                        interrupt_reason=err_text,
                        workspace_anchor_after=after_anchor,
                        external_effects=effects_rec,
                        tokens_delta=tot_toks, cost_usd_delta=turn_cost_usd,
                        duration_ms=elapsed_ms,
                        ended=True,
                        fence=(seat_lease["lease_key"], self._owner_id, seat_lease["generation"]),
                    )
                    if (cur_g and cur_g["status"] not in TERMINAL_GOAL_STATUSES
                            and (hold_for_recovery or cur_g["status"] not in ("pause_requested", "clear_requested", "paused"))):
                        next_g_stat = (
                            "needs_reconcile"
                            if att_stat == "outcome_unknown"
                            else (
                                "usage_limited"
                                if terminal_usage_limit
                                else ("interrupted" if seat_status in ("cancelled", "interrupted") else "failed")
                            )
                        )
                        updated_g = self.ledger.transition_goal(
                            seat_goal_id,
                            status=next_g_stat,
                            used_tokens_delta=tot_toks, used_usd_delta=turn_cost_usd,
                            used_seconds_delta=max(0, int(round(elapsed_ms / 1000.0))),
                            last_reconcile={
                                "stage": 4 if next_g_stat == "needs_reconcile" else 3,
                                "reason": err_text,
                                "workspace_diff": diff_info,
                                "reconciled_at": time.time(),
                            },
                            fence=(seat_lease["lease_key"], self._owner_id, seat_lease["generation"]),
                        )
                        if next_g_stat == "needs_reconcile":
                            self._ensure_reconcile_interaction(
                                room_id=w.room_id,
                                goal=updated_g,
                                attempt=updated_att,
                                diff=diff_info,
                                reason=err_text,
                            )
                except Exception as recovery_error:
                    logger.warning("recovery journal update failed for a failed seat; holding it for recovery", exc_info=True)
                    hold_for_recovery = True
                    is_unknown_outcome = True
                    err_text += " (Recovery journal: " + redact_text(str(recovery_error)) + ")"
                    self.log.coalescer.update_seat(w.run_id, handle, {"error": err_text})
            if is_unknown_outcome:
                self.log.coalescer.update_seat(w.run_id, handle, {"outcome_unknown": True})
            is_timeout_exc = isinstance(exc, TimeoutError)
            is_user_stop_exc = bool(_stop_requested()) and not is_timeout_exc
            with w.res_lock:
                w.results.append({
                    "handle": handle,
                    "ok": False,
                    "status": seat_status,
                    "error": err_text,
                    "text": "",
                    "outcome_unknown": is_unknown_outcome,
                    "timed_out": is_timeout_exc,
                    "user_stopped": is_user_stop_exc,
                })
        finally:
            with w.serial_lock:
                w.unstarted_seats.discard(handle)
                w.pending_guidance.pop(handle, None)
            try:
                with control_lock:
                    heartbeat_stop.set()
                    if "hb_slot_id" in locals():
                        self._unregister_hb_slot(hb_slot_id)
                    to_release = [] if hold_for_recovery else [
                        writer_fence,
                        (session_lease["lease_key"], self._owner_id, session_lease["generation"]) if session_lease is not None else None,
                        (seat_lease["lease_key"], self._owner_id, seat_lease["generation"]) if seat_lease is not None else None,
                    ]
                    try:  # lease release and the seat effect's outcome in one transaction (Anhang C.6)
                        seat_claim.settle(w.results, lambda g: self.ledger.release_leases(to_release, guard=g))
                    except Exception:
                        logger.warning("could not release the leases / settle the effect of a seat", exc_info=True)
                    with self._run_lock:
                        if self._active_seats.get(run_key, {}).get("run_id") == w.run_id:
                            self._active_seats.pop(run_key, None)
            finally:
                with self._run_lock:
                    if self._active_seats.get(run_key, {}).get("run_id") == w.run_id:
                        self._active_seats.pop(run_key, None)
                if seat_lock_acquired:
                    seat_lock.release()

    def _execute_workflow_turn(self, w: WaveContext, wf: Dict[str, Any], seat: str, packet: Dict[str, Any],
                               verifier: bool, step: Dict[str, Any]) -> Dict[str, Any]:
        """One workflow step on `seat` (the `workflows.drive` callback of a WORKFLOW wave)."""
        live_room = self.log.get_room(w.room_id)
        cfg = next((c for c in live_room["seat_configs"] if c["handle"] == seat and c["enabled"]), None)
        if not cfg or seat not in w.seat_scopes:
            raise WorkflowError("Workflow seat is missing or disabled.")
        if w.cancel_ev.is_set() or w.seat_cancel_evs[seat].is_set():
            raise InterruptedError("Workflow run stopped.")
        if self._compute_seat_policy_hash(w.room_id, seat) != w.dispatch_policy_hashes.get(seat):
            raise WorkflowError("Workflow seat policy changed; resume with the current policy.")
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
        if budget.get("max_tokens") is not None or (budget.get("max_usd") is not None and not self._seat_has(cfg, _USD_BUDGET)):
            raise WorkflowError("This transport cannot enforce the requested workflow budget.")
        usd = None if budget.get("max_usd") is None else budget["max_usd"] - budget["used_usd"]
        seconds = w.timeout_clamped if budget.get("max_seconds") is None else min(w.timeout_clamped, int(budget["max_seconds"] - budget["used_seconds"]))
        if usd is not None:
            usd = int(usd * 10000) / 10000
        if seconds < 1 or (usd is not None and usd < 0.0001):
            raise WorkflowError("Workflow budget exhausted.")
        if not verifier and seat == wf["builder_seat"] and wf["artifacts"].get("confirmed_handover_id"):
            policy = self._seat_access_policy(cfg, self._seat_execution_scope(live_room, cfg)[1])
            policy["policy_hash"] = self._compute_seat_policy_hash(w.room_id, seat)
            bundle = self.workflows.get_authorized_handover_bundle(
                wf["artifacts"]["confirmed_handover_id"], live_target_policy=policy)
            packet["confirmed_handover"] = bundle["workspace_payload"]
        instruction = ("Independently check the user's objective and criteria. Return your verdict." if verifier else
                       "Perform the current step for the user's objective. Cite workspace evidence as file:relative/path.")
        prompt = instruction + "\nReturn JSON matching " + json.dumps(schema) + "\n" + json.dumps(packet, ensure_ascii=False)
        native = None
        if wf["kind"] == "review" and step.get("name") == "review" and self._seat_has(cfg, lambda c: c.slash_payload):
            proposed = parse_slash_command(step["title"])
            if proposed and proposed.name == "review" and proposed.action != "invalid":
                native = proposed
        elif (not verifier and self._seat_has(cfg, _EXPANDS_SLASH)
              and wf["kind"] in ("teamwork", "swarm", "learn") and step.get("name") == wf["kind"]):
            proposed = parse_slash_command(step["title"])
            if proposed and proposed.name == wf["kind"] and proposed.action != "invalid":
                native = proposed
        before = len(w.results)
        deadline = threading.Timer(seconds, self.stop_room_run, args=(w.room_id,), kwargs={"run_id": w.run_id})
        deadline.daemon = True
        deadline.start()
        try:
            self._run_seat(w, cfg, workflow_prompt=None if (native and self._seat_has(cfg, _EXPANDS_SLASH)) else prompt,
                      workflow_schema=None if native else schema,
                      parsed_slash=native, slash_payload=native.to_dict() if native else None,
                      verifier=verifier, timeout_clamped=seconds, workflow_usd=usd)
        finally:
            deadline.cancel()
        latest = w.results[-1] if len(w.results) > before else {}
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
                and not self._seat_has(cfg, lambda c: c.structured_output)
                and bool(raw_reply)
            )
            if not native and not non_schema_single:
                raise WorkflowError("Provider did not return a structured workflow result.")
            obj = {"summary": raw_reply, "claims": [], "evidence": []}
        if (not isinstance(obj, dict) or not isinstance(obj.get("summary"), str) or not obj["summary"].strip()
                or (verifier and not isinstance(obj.get("counter_findings"), list))
                or (verifier and obj.get("verdict") not in ("approved", "rejected"))
                or (not verifier and any(not isinstance(obj.get(k), list) for k in ("claims", "evidence")))):
            raise WorkflowError("Provider returned an incomplete workflow result.")
        metadata = latest["event"]["metadata"]
        telemetry = metadata.get("usage") or {}
        obj["usage"] = {"tokens": telemetry.get("total_tokens", 0), "usd": telemetry.get("cost_usd", 0),
                        "seconds": metadata.get("duration_ms", 0) / 1000}
        return obj
