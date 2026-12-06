"""Multi-seat turn dispatch, streaming execution, dissent checks, and workflow step handoffs."""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set

from concile.autopilot import (
    AUTO_COMPACT_NATIVE_PROVIDERS,
    DEFAULT_ROLLING_GRACE_S,
    build_autopilot_instruction,
    clamp_auto_max_rounds,
    evaluate_autopilot_round,
    explicit_stop_decision,
    is_usage_limit_error,
    normalize_auto_mode,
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
from concile.orchestrator_common import (
    _ACP_PROVIDERS,
    _DURABLE_GOAL_PROVIDERS,
    _MENTION_RE,
    detect_dissent,
    parse_mentions,
)
from concile.orchestrator_lifecycle import OrchestratorClosedError
from concile.redaction import (
    SessionResumeError,
    TurnCancelledError,
    TurnExecutionError,
    normalize_seat_handle,
    redact_nested,
    redact_text,
)
from concile.slash_commands import (
    AGY_NATIVE_SLASH,
    COMMAND_SPECS_BY_NAME,
    LONG_HORIZON_SLASH,
    find_embedded_agy_slash,
    format_prompt_for_provider,
    parse_slash_command,
    read_workspace_skill,
    validate_slash_dispatch,
)
from concile.workflows import WORKFLOW_KINDS, WorkflowError
from concile.workspace_evidence import (
    capture_artifact_fingerprint,
    capture_workspace_anchor,
    compare_anchors,
    detect_artifact_progress,
    detect_external_artifact_dirs,
    detect_git_root,
)
from concile.log import get_logger

logger = get_logger(__name__)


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
        provider = str(cfg.get("provider") or "").strip().lower()
        if provider not in AUTO_COMPACT_NATIVE_PROVIDERS:
            return
        handle = str(cfg.get("handle") or "")
        room_id = str(room.get("room_id") or "")
        prev_usage = sess.get("last_usage") if isinstance(sess.get("last_usage"), dict) else {}
        last_seq = int(sess.get("last_projected_seq") or 0)
        needs_compact, reason = should_auto_compact(provider, prev_usage, last_projected_seq=last_seq)
        if not needs_compact:
            return

        model = str(cfg.get("model") or "")
        effort = str(cfg.get("effort") or "medium")
        room_mcp_profile = str(room.get("mcp_profile") or "lean")
        compact_timeout = max(30, min(int(timeout_s or 180), 180))
        self.log.update_run_seat(run_id, handle, {"activity": t("status.auto_compacting", run_locale, reason=reason)})
        compact_slash = parse_slash_command("/compact")
        compact_slash_dict = compact_slash.to_dict() if compact_slash else {"name": "compact", "action": "run", "subcommand": "", "arg": ""}

        def _on_compact_send(_method: str) -> None:
            if cancellation_requested():
                raise TurnCancelledError(t("error.cancelled_queued", run_locale))
            guard()

        try:
            if provider == "codex":
                codex_extra: Dict[str, Any] = {}
                if getattr(self.codex, "supports_mcp_profile", False):
                    codex_extra["mcp_profile"] = room_mcp_profile
                comp_out = self.codex.run_turn(
                    "/compact",
                    room_id=room_id,
                    seat_handle=handle,
                    run_id=run_id,
                    run_key=run_key,
                    workspace_path=seat_ws,
                    thread_id=ext_tid,
                    model=model,
                    effort=effort,
                    access_mode=access_mode,
                    timeout=compact_timeout,
                    idle_timeout=compact_timeout,
                    slash_command=compact_slash_dict,
                    cancellation_requested=cancellation_requested,
                    on_mutating_send=_on_compact_send,
                    on_status=on_status,
                    **codex_extra,
                )
            elif provider == "antigravity":
                _on_compact_send("agy/compact")
                agy_extra: Dict[str, Any] = {}
                if getattr(self.agy, "supports_mcp_profile", False):
                    agy_extra["mcp_profile"] = room_mcp_profile
                if getattr(self.agy, "supports_acp_transport", False) and callable(getattr(self.agy, "run_acp_turn", None)):
                    comp_out = self.agy.run_acp_turn(
                        "/compact",
                        run_key=run_key,
                        workspace_path=seat_ws,
                        conversation_id=ext_tid,
                        strict_resume=True,
                        model=model,
                        effort=effort,
                        access_mode=access_mode,
                        timeout=compact_timeout,
                        idle_timeout=compact_timeout,
                        on_status=on_status,
                        allow_slash_commands=True,
                        **agy_extra,
                    )
                    comp_tid = str((comp_out or {}).get("thread_id") or "").strip() if isinstance(comp_out, dict) else ""
                    if comp_tid and comp_tid != ext_tid:
                        raise SessionResumeError(f"AGY auto-compact returned unexpected session {comp_tid!r} != {ext_tid!r}")
                else:
                    reset_warm = getattr(self.agy, "reset_warm_session", None)
                    if callable(reset_warm):
                        reset_warm(run_key)
                    comp_out = self.agy.run_turn(
                        "/compact",
                        run_key=run_key,
                        workspace_path=seat_ws,
                        conversation_id=ext_tid,
                        model=model,
                        effort=effort,
                        access_mode=access_mode,
                        timeout=compact_timeout,
                        idle_timeout=compact_timeout,
                        on_status=on_status,
                        allow_slash_commands=True,
                        **agy_extra,
                    )
                    if callable(reset_warm):
                        reset_warm(run_key)
            else:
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
                self.log.update_run_seat(run_id, handle, {"activity": ""})
            except Exception:
                logger.debug("auto-compact: could not clear the seat activity", exc_info=True)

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
        reserved_request: Optional[tuple[str, str]] = None,
        workflow_id: str = "",
        workflow_verifier: str = "",
        workflow_verify_only: bool = False,
        auto_mode: Optional[str] = None,
        _autopilot_round: int = 1,
        _autopilot_max_rounds: Optional[int] = None,
        _autopilot_prompt_override: str = "",
        _autopilot_session: Optional[Dict[str, Any]] = None,
        _autopilot_in_flight: Sequence[str] = (),
        _autopilot_late_results: Sequence[str] = (),
        _rolling_detach: Optional[Dict[str, Any]] = None,
        _round_id: str = "",
        _serial_writers_override: Optional[bool] = None,
        _inline_execute: bool = False,
        _results_sink: Optional[List[Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        room = self.log.get_room(room_id)
        if room is None:
            raise RoomNotFoundError(t("room.not_found", self._effective_locale(), room=room_id))

        if attachment_ids is not None and (
            not isinstance(attachment_ids, (list, tuple)) or any(not isinstance(aid, str) for aid in attachment_ids)
        ):
            raise ValueError(t("attachment.invalid_ids", self._effective_locale()))
        dedup_req_id = str(client_request_id or "").strip()
        if dedup_req_id:
            res_dedup = self.ledger.reserve_request(
                dedup_req_id,
                scope_room_id=room_id,
                action="send",
                payload={
                    "prompt": str(prompt or ""),
                    "mode": str(mode or "chat"),
                    "explicit_targets": list(explicit_targets or []),
                    **({"attachment_ids": list(attachment_ids)} if attachment_ids else {}),
                    **({"confirmed_resume_revision": confirmed_resume_revision} if confirmed_resume_revision is not None else {}),
                },
            )
            if not res_dedup["created"]:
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

        seat_configs: List[Dict[str, Any]] = room["seat_configs"]
        clean_prompt = redact_text(str(prompt or "").strip())
        parsed_slash = parse_slash_command(clean_prompt) if clean_prompt else None

        if scheduled_limits is not None:
            if parsed_slash or len(explicit_targets or []) != 1:
                raise ValueError(t("scheduler.commands", self._effective_locale()))
            cfg = next((c for c in seat_configs if c["handle"] == explicit_targets[0]), {})
            if not cfg.get("enabled") or ("usd" in scheduled_limits and cfg.get("provider") != "claude"):
                raise ValueError(t("scheduler.policy", self._effective_locale()))

        if attachment_ids and (parsed_slash is not None or mode != "chat"):
            raise ValueError(t("attachment.chat_only", self._effective_locale()))

        # Concile-native meta slash commands (`/stop [@seat]`, `/discuss`).
        if parsed_slash and parsed_slash.name == "stop":
            stop_seat_handles: Optional[List[str]] = None
            if _MENTION_RE.search(clean_prompt):
                stop_seat_handles = [c["handle"] for c in parse_mentions(
                    clean_prompt, seat_configs, locale=self._effective_locale(), include_disabled=True,
                )]
            elif explicit_targets:
                stop_seat_handles = [c["handle"] for c in parse_mentions(
                    " ".join("@" + normalize_seat_handle(h) for h in explicit_targets),
                    seat_configs, locale=self._effective_locale(), include_disabled=True,
                )]
            stopped = self.stop_room_run(room_id, seat_handles=stop_seat_handles)
            stop_req, stop_scope = reserved_request or (dedup_req_id, room_id)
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
        if parsed_slash and parsed_slash.name == "discuss":
            mode = "discuss"
            clean_prompt = parsed_slash.arg
            parsed_slash = None

        if explicit_targets:
            addresses = " ".join("@" + normalize_seat_handle(h) for h in explicit_targets)
            targets = parse_mentions(addresses, seat_configs, locale=self._effective_locale())
        elif mode == "discuss":
            targets = [c for c in seat_configs if c.get("enabled")]
        elif parsed_slash and parsed_slash.name in ("goal", "btw"):
            # I1: For `/goal` and `/btw`, only leading `@mentions` select target seats; `@mentions`
            # inside the body text remain plain data and never steer seat selection.
            if parsed_slash.leading_mentions:
                targets = parse_mentions(" ".join(f"@{m}" for m in parsed_slash.leading_mentions), seat_configs, locale=self._effective_locale())
            else:
                targets = [c for c in seat_configs if c.get("enabled")]
        else:
            targets = parse_mentions(clean_prompt, seat_configs, locale=self._effective_locale())

        run_locale = self._effective_locale()

        def _reject_pre_dispatch(exc: Exception) -> None:
            req_id, req_scope = reserved_request or (dedup_req_id, room_id)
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

        if not targets:
            _reject_pre_dispatch(ValueError(t("error.no_active_seats", run_locale)))
        # Queued guidance and the auto-live-steer below write into the room and return before run
        # registration, so the deletion fence is checked here too; the admission of this call
        # (`room_admitted`) makes the deletion wait for whatever passed this check before the fence.
        if self.is_room_deleting(room_id):
            _reject_pre_dispatch(RoomDeletionRejected(t("dispatch.app.room_deleting", run_locale, room=room_id)))

        # Targeted follow-up addressed solely to seat(s) currently queued in an active serial run
        # attaches cleanly as pre-turn guidance instead of colliding with the active workspace lease.
        if (
            mode == "chat"
            and parsed_slash is None
            and not attachment_ids
            and scheduled_limits is None
            and not workflow_id
            and clean_prompt
            and bool(explicit_targets or _MENTION_RE.search(clean_prompt))
        ):
            try:
                queued_res = self._attach_queued_seat_guidance(
                    room_id,
                    [c["handle"] for c in targets],
                    clean_prompt,
                    raw_prompt=clean_prompt,
                    locale=run_locale,
                )
            except ValueError as q_exc:
                _reject_pre_dispatch(q_exc)
                queued_res = None
            if queued_res is not None:
                q_req, q_scope = reserved_request or (dedup_req_id, room_id)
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
            # Targeted follow-up addressed to a SINGLE already-running seat with native mid-turn
            # steering routes cleanly to `steer_seat()` instead of starting a colliding concurrent run.
            if len(targets) == 1 and _autopilot_round == 1:
                tgt_cfg = targets[0]
                tgt_h = tgt_cfg["handle"]
                tgt_prov = str(tgt_cfg.get("provider") or "")
                active_key = f"{room_id}:{tgt_h}"
                with self._run_lock:
                    active_info = dict(self._active_seats.get(active_key) or {})
                if active_info.get("run_id"):
                    adapter = self._adapter_for(tgt_prov)
                    oc_caps = (
                        adapter.capabilities()
                        if tgt_prov == "opencode" and adapter is not None and callable(getattr(adapter, "capabilities", None))
                        else None
                    )
                    can_live_steer = tgt_prov in ("codex", "pi") or (
                        tgt_prov == "opencode"
                        and (not isinstance(oc_caps, dict) or "supports_mid_turn_steering" not in oc_caps or bool(oc_caps.get("supports_mid_turn_steering")))
                    ) or (
                        tgt_prov in ("antigravity", "acp", "hermes_acp")
                        and adapter is not None
                        and bool(
                            getattr(adapter, "supports_mid_turn_steering", False)
                            or (callable(getattr(adapter, "capabilities", None))
                                and (adapter.capabilities() or {}).get("supports_mid_turn_steering"))
                        )
                    )
                    if can_live_steer:
                        steer_text = _strip_leading_target_mentions(clean_prompt, [tgt_h]) or clean_prompt
                        try:
                            steer_res = self.steer_seat(
                                room_id,
                                steer_text,
                                seat_handle=tgt_h,
                                run_id=str(active_info.get("run_id") or ""),
                            )
                            s_req, s_scope = reserved_request or (dedup_req_id, room_id)
                            if s_req:
                                self.ledger.update_request(
                                    s_req,
                                    scope_room_id=s_scope,
                                    status="completed",
                                    run_id=str(steer_res.get("run_id") or active_info.get("run_id") or ""),
                                    result={
                                        "room_id": room_id,
                                        "live_steered": True,
                                        "steer": steer_res,
                                        "event_id": str(steer_res.get("event_id") or ""),
                                        "targets": [tgt_h],
                                    },
                                )
                            return {
                                "run_id": str(steer_res.get("run_id") or active_info.get("run_id") or ""),
                                "round_id": "",
                                "room_id": room_id,
                                "targets": [tgt_h],
                                "question_event_id": str(steer_res.get("event_id") or ""),
                                "live_steered": True,
                                "steer": steer_res,
                                "run": self.log.get_run(str(steer_res.get("run_id") or active_info.get("run_id") or "")),
                            }
                        except (RuntimeError, ValueError):
                            # Turn ended or not yet steerable (e.g., pre-turn_id Codex window): fall through cleanly.
                            logger.debug("live steer not possible; dispatching a regular turn instead", exc_info=True)

        attachment_inputs = []
        if attachment_ids:
            if any(cfg["provider"] != "codex" or not cfg.get("enabled") for cfg in targets):
                _reject_pre_dispatch(ValueError(t("attachment.target", run_locale)))
            try:
                with use_locale(run_locale):
                    attachment_inputs = self.attachments.codex_inputs(room_id, attachment_ids, [cfg["handle"] for cfg in targets])
            except (ValueError, PermissionError) as att_exc:
                _reject_pre_dispatch(att_exc)

        # P1-C2 / P1-C3: Pre-dispatch capability validation & Concile control/inspection slash commands
        # BEFORE appending any chat event or mutating any provider!
        command_entry = None
        skill_text = ""
        if parsed_slash is not None and parsed_slash.name != "goal":
            catalog = self._slash_catalog(room, room.get("workspace_path") or "", run_locale,
                                          discover=parsed_slash.name not in COMMAND_SPECS_BY_NAME,
                                          probe_interview=parsed_slash.name == "grill-me")
            try:
                command_entry = validate_slash_dispatch(parsed_slash, targets, catalog=catalog,
                                                        worktrees_enabled=self.worktrees.is_enabled())
            except (ValueError, PermissionError) as slash_exc:
                _reject_pre_dispatch(slash_exc)
            if command_entry and command_entry.get("path") and command_entry["execution_kind"] == "prompt_template":
                skill_text = redact_text(read_workspace_skill(command_entry, room.get("workspace_path") or ""))
            concile_slash_out = self._handle_concile_slash(
                room=room,
                targets=targets,
                parsed_slash=parsed_slash,
                run_locale=run_locale,
                explicit_targets=explicit_targets,
            )
            if concile_slash_out is not None:
                if dedup_req_id:
                    self.ledger.update_request(
                        dedup_req_id,
                        scope_room_id=room_id,
                        status="completed",
                        result=concile_slash_out,
                    )
                return concile_slash_out

        # P0-A1, P0-B3 & Multi-Seat Consensus: Validate `/goal` syntax, control actions,
        # and durable goal lifecycle BEFORE appending any event or invoking any provider.
        seat_goals: Dict[str, Dict[str, Any]] = {}
        active_goal: Optional[Dict[str, Any]] = None
        is_durable_goal_run = False
        if parsed_slash and parsed_slash.name == "goal":
            if parsed_slash.action == "invalid":
                _reject_pre_dispatch(ValueError(t("goal.invalid_syntax", run_locale, detail=parsed_slash.error)))
            goal_entries = self._slash_catalog(room, room.get("workspace_path") or "", run_locale, discover=False)
            if parsed_slash.action in ("status", "pause", "resume", "clear", "budget"):
                if not getattr(self, "_goal_lifecycle_enabled", False):
                    _reject_pre_dispatch(ValueError(
                        t(
                            "goal.control_unavailable",
                            run_locale,
                            subcommand=parsed_slash.subcommand,
                            seat=", ".join(f"@{c['handle']}" for c in targets),
                        )
                    ))
                if len(targets) == 1:
                    try:
                        validate_slash_dispatch(parsed_slash, targets, catalog=goal_entries)
                    except (ValueError, PermissionError) as goal_val_exc:
                        _reject_pre_dispatch(goal_val_exc)
                if parsed_slash.action in ("status", "pause", "clear", "budget"):
                    ctrl_req, ctrl_scope = reserved_request or (dedup_req_id, room_id)
                    if len(targets) == 1:
                        try:
                            ctrl_out = self._handle_goal_control(
                                room_id=room_id,
                                target_seat=targets[0],
                                parsed_slash=parsed_slash,
                                run_locale=run_locale,
                                client_request_id=ctrl_req,
                            )
                        except Exception as ctrl_exc:
                            if ctrl_req:
                                from concile.codex_adapter import CodexRpcRejectedError

                                is_known_reject = isinstance(ctrl_exc, (ValueError, PermissionError, CodexRpcRejectedError))
                                self.ledger.update_request(
                                    ctrl_req,
                                    scope_room_id=ctrl_scope,
                                    status=("failed" if is_known_reject else "outcome_unknown"),
                                    result={"error": redact_text(str(ctrl_exc))[:400]},
                                )
                            raise
                        if dedup_req_id:
                            self.ledger.update_request(
                                dedup_req_id,
                                scope_room_id=room_id,
                                status="completed",
                                result=ctrl_out,
                            )
                        return ctrl_out
                    # Multi-seat `/goal status|pause|clear|budget`: operate across all targeted seats with goals.
                    if parsed_slash.action == "status":
                        status_lines: List[str] = []
                        goals_by_seat: Dict[str, Dict[str, Any]] = {}
                        for cfg in targets:
                            h = cfg["handle"]
                            og = self.ledger.get_active_seat_goal(room_id, h)
                            if og is None:
                                all_g = self.ledger.list_goals(room_id, seat_handle=h, open_only=False, limit=1)
                                og = all_g[0] if all_g else None
                            if og is None:
                                continue
                            if str(cfg.get("provider") or "") == "codex":
                                og = self._observe_codex_goal_status(og)
                            observed = og.get("native_observation") or og
                            goals_by_seat[h] = og
                            status_lines.append(
                                t(
                                    "goal.status_note",
                                    run_locale,
                                    seat=f"@{h}",
                                    goal_id=og["goal_id"],
                                    status=observed["status"],
                                    objective=og["objective"],
                                    tokens=observed["used_tokens"],
                                    seconds=observed["used_seconds"],
                                )
                            )
                        if not goals_by_seat:
                            _reject_pre_dispatch(ValueError(
                                t("goal.none_found", run_locale, seat=", ".join(f"@{c['handle']}" for c in targets))
                            ))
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
                        if dedup_req_id:
                            self.ledger.update_request(dedup_req_id, scope_room_id=room_id, status="completed", result=multi_out)
                        return multi_out
                    # Multi-seat pause / clear / budget
                    seats_with_goals = [
                        cfg for cfg in targets
                        if self.ledger.get_active_seat_goal(room_id, cfg["handle"]) is not None
                    ]
                    if not seats_with_goals:
                        _reject_pre_dispatch(ValueError(
                            t("goal.none_found", run_locale, seat=", ".join(f"@{c['handle']}" for c in targets))
                        ))
                    controlled_goals: Dict[str, Dict[str, Any]] = {}
                    ctrl_errors: Dict[str, str] = {}
                    first_err: Optional[Exception] = None
                    last_ev_id = ""
                    for cfg in seats_with_goals:
                        h = cfg["handle"]
                        try:
                            validate_slash_dispatch(parsed_slash, [cfg], catalog=goal_entries)
                            c_out = self._handle_goal_control(
                                room_id=room_id,
                                target_seat=cfg,
                                parsed_slash=parsed_slash,
                                run_locale=run_locale,
                                client_request_id=ctrl_req,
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
                        if ctrl_req:
                            from concile.codex_adapter import CodexRpcRejectedError

                            is_known_reject = isinstance(first_err, (ValueError, PermissionError, CodexRpcRejectedError))
                            self.ledger.update_request(
                                ctrl_req,
                                scope_room_id=ctrl_scope,
                                status=("failed" if is_known_reject else "outcome_unknown"),
                                result={"error": redact_text(str(first_err))[:400]},
                            )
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
                    if dedup_req_id:
                        self.ledger.update_request(dedup_req_id, scope_room_id=room_id, status="completed", result=multi_out)
                    return multi_out
                # `/goal resume [goal_id]`
                req_gid = parsed_slash.arg.strip()
                if req_gid:
                    cand = self.ledger.get_goal(req_gid)
                    owner_cfg = next((c for c in targets if cand and c["handle"] == cand["seat_handle"]), None)
                    if cand is None or cand["room_id"] != room_id or owner_cfg is None:
                        _reject_pre_dispatch(ValueError(t("goal.none_found", run_locale, seat=", ".join(f"@{c['handle']}" for c in targets))))
                    try:
                        validate_slash_dispatch(parsed_slash, [owner_cfg], catalog=goal_entries)
                    except (ValueError, PermissionError) as goal_val_exc:
                        _reject_pre_dispatch(goal_val_exc)
                    targets = [owner_cfg]
                    resume_pairs = [(owner_cfg, cand)]
                else:
                    resume_pairs = []
                    first_skip_err: Optional[Exception] = None
                    for cfg in targets:
                        cand = self.ledger.get_active_seat_goal(room_id, cfg["handle"])
                        if cand is None:
                            continue
                        try:
                            validate_slash_dispatch(parsed_slash, [cfg], catalog=goal_entries)
                        except (ValueError, PermissionError) as goal_val_exc:
                            if len(targets) == 1:
                                _reject_pre_dispatch(goal_val_exc)
                            if first_skip_err is None:
                                first_skip_err = goal_val_exc
                            continue
                        resume_pairs.append((cfg, cand))
                    if not resume_pairs:
                        if first_skip_err is not None:
                            _reject_pre_dispatch(first_skip_err)
                        _reject_pre_dispatch(ValueError(t("goal.none_found", run_locale, seat=", ".join(f"@{c['handle']}" for c in targets))))
                    targets = [cfg for cfg, _ in resume_pairs]
                for cfg, cand in resume_pairs:
                    t_handle = cfg["handle"]
                    t_provider = str(cfg.get("provider") or "")
                    if cand["status"] in TERMINAL_GOAL_STATUSES:
                        _reject_pre_dispatch(ValueError(
                            t("goal.terminal_cannot_resume", run_locale, goal_id=cand["goal_id"], status=cand["status"])
                        ))
                    if confirmed_resume_revision is not None:
                        if (cand["status"] != "created" or cand["revision"] != confirmed_resume_revision
                                or cand["checkpoint"].get("resume_request_id") != dedup_req_id):
                            _reject_pre_dispatch(StaleInteractionError(t("goal.resume_stale", run_locale)))
                    elif cand["status"] in ("created", "active", "waiting_approval", "waiting_input"):
                        _reject_pre_dispatch(ValueError(
                            t("goal.already_running", run_locale, goal_id=cand["goal_id"], seat=f"@{t_handle}")
                        ))
                    if cand["status"] == "needs_reconcile":
                        _reject_pre_dispatch(ValueError(t("goal.needs_reconcile", run_locale, goal_id=cand["goal_id"])))
                    if cand["status"] in ("clear_requested", "pause_requested"):
                        _reject_pre_dispatch(ValueError(
                            f"Goal `{cand['goal_id']}` has an unconfirmed control request (`{cand['status']}`); "
                            f"reconcile or finish `/goal clear` / `/goal pause` before resuming."
                        ))
                    exhausted, detail = self._check_goal_budget_exhausted(cand)
                    if exhausted:
                        if cand["status"] != "budget_limited":
                            self.ledger.transition_goal(cand["goal_id"], status="budget_limited")
                        _reject_pre_dispatch(ValueError(t("goal.budget_exhausted", run_locale, goal_id=cand["goal_id"], detail=detail)))
                    if cand.get("external_thread_id"):
                        key = session_lease_key(t_provider, self._session_instance(cfg), cand["external_thread_id"])
                        if self.ledger.get_lease(key):
                            _reject_pre_dispatch(LeaseConflictError("Cannot resume while the provider session is leased."))
                    seat_goals[t_handle] = cand
                active_goal = seat_goals.get(targets[0]["handle"])
                is_durable_goal_run = bool(seat_goals)
            else:
                try:
                    validate_slash_dispatch(parsed_slash, targets, catalog=goal_entries)
                except (ValueError, PermissionError) as goal_val_exc:
                    _reject_pre_dispatch(goal_val_exc)
                durable_targets: List[Dict[str, Any]] = []
                for cfg in targets:
                    t_handle = cfg["handle"]
                    t_provider = str(cfg.get("provider") or "")
                    if self._adapter_for(t_provider) is None:
                        _reject_pre_dispatch(ValueError(
                            t(
                                "goal.unsupported_provider",
                                run_locale,
                                seat=f"@{t_handle}",
                                provider=t_provider or "unknown",
                                subcommand="start",
                            )
                        ))
                    if t_provider == "antigravity" and parsed_slash.escaped:
                        _reject_pre_dispatch(ValueError(
                            t(
                                "goal.unsupported_provider",
                                run_locale,
                                seat=f"@{t_handle}",
                                provider=t_provider,
                                subcommand="--",
                            )
                        ))
                    if t_provider in _DURABLE_GOAL_PROVIDERS and getattr(self, "_goal_lifecycle_enabled", False):
                        existing_open = self.ledger.get_active_seat_goal(room_id, t_handle)
                        if existing_open is not None:
                            _reject_pre_dispatch(ValueError(
                                t(
                                    "goal.already_active",
                                    run_locale,
                                    seat=f"@{t_handle}",
                                    goal_id=existing_open["goal_id"],
                                    status=existing_open["status"],
                                )
                            ))
                        durable_targets.append(cfg)
                is_durable_goal_run = bool(durable_targets)

        # I8 / D4: Reject embedded AGY slash command tokens inside native AGY slash arguments pre-event!
        if parsed_slash and parsed_slash.name in AGY_NATIVE_SLASH and parsed_slash.action in ("run", "start"):
            agy_targets = [c for c in targets if c.get("provider") == "antigravity"]
            if agy_targets:
                embedded_tok = find_embedded_agy_slash(parsed_slash.arg)
                if embedded_tok:
                    _reject_pre_dispatch(ValueError(
                        f"Embedded slash token `{embedded_tok}` inside native Antigravity `/{parsed_slash.name}` "
                        f"cannot be safely sent on `agy --print` (unanchored body scanner; no separate literal field)."
                    ))

        # P0-A3 & D3: Fail-closed dispatch guard when EVERY targeted seat has an unavailable/blocked access policy.
        seat_scopes = {cfg["handle"]: self._seat_execution_scope(room, cfg) for cfg in targets}
        dispatch_policy_hashes = {cfg["handle"]: self._compute_seat_policy_hash(room_id, cfg["handle"], room=room) for cfg in targets}
        target_policies: Dict[str, Dict[str, Any]] = {}
        for cfg in targets:
            cfg_mode = seat_scopes[cfg["handle"]][1]
            target_policies[cfg["handle"]] = self.resolve_seat_access_policy(
                cfg.get("provider", ""),
                cfg_mode,
                locale=run_locale,
            )
        verifier_handle = workflow_verifier if workflow_id else ""
        if parsed_slash and parsed_slash.name in WORKFLOW_KINDS and len(targets) > 1:
            def _leaves_unblocked_worker(cand_handle: str) -> bool:
                return any(
                    o["handle"] != cand_handle and not target_policies[o["handle"]].get("blocked")
                    for o in targets
                )

            explicit_ro = [
                c["handle"]
                for c in targets
                if seat_scopes[c["handle"]][1] == "read-only"
                and not self.resolve_seat_access_policy(c.get("provider", ""), "read-only", locale=run_locale).get("blocked")
                and _leaves_unblocked_worker(c["handle"])
            ]
            # Prefer schema-enforced `@claude` when multiple seats are explicitly read-only.
            explicit_ro.sort(
                key=lambda h: 1 if next((c.get("provider") for c in targets if c["handle"] == h), "") == "claude" else 0
            )
            schema_ro = [
                c["handle"]
                for c in targets
                if str(c.get("provider") or "").strip().lower() == "claude"
                and not self.resolve_seat_access_policy("claude", "read-only", locale=run_locale).get("blocked")
                and _leaves_unblocked_worker(c["handle"])
            ]
            ro_candidates = explicit_ro or schema_ro
            # Use an independent strict read-only verifier when a seat is explicitly configured
            # read-only (or supports native schema-enforced read-only verification like @claude)
            # AND at least one unblocked worker seat remains; otherwise run writer seats collaboratively.
            if ro_candidates:
                verifier_handle = ro_candidates[-1]
        is_btw_slash = bool(parsed_slash and parsed_slash.name == "btw")
        writers = [] if is_btw_slash else [
            handle for handle, policy in target_policies.items()
            if handle != verifier_handle and not policy.get("blocked") and not policy.get("blocks_file_writes")
        ]
        shared_writers = not room.get("worktree_enabled") and len(writers) > 1
        strict_serial = (
            bool(room.get("serial_writers", False))
            if _serial_writers_override is None
            else bool(_serial_writers_override)
        )
        is_goal_slash = bool(parsed_slash and parsed_slash.name == "goal")
        # Multi-seat `discuss` is ALWAYS parallel; `chat` is parallel by default and only
        # serializes when the room opted into `serial_writers=True` or on multi-seat durable `/goal`.
        serial_chat = (
            shared_writers
            and (strict_serial or is_goal_slash)
            and not workflow_id
            and not (parsed_slash and parsed_slash.name in WORKFLOW_KINDS)
            and mode == "chat"
        )
        parallel_shared_writers = (
            shared_writers
            and not serial_chat
            and not is_goal_slash
            and not workflow_id
            and not (parsed_slash and parsed_slash.name in WORKFLOW_KINDS)
            and mode in ("chat", "discuss")
        )
        workflow_serial = bool(parsed_slash and parsed_slash.name in WORKFLOW_KINDS and not workflow_id)
        if shared_writers and not serial_chat and not parallel_shared_writers and not workflow_serial:
            _reject_pre_dispatch(ValueError(t("worktree.parallel_writers", run_locale, seats=", ".join("@" + h for h in writers))))
        if all(target_policies[c["handle"]].get("blocked") for c in targets):
            first = targets[0]
            pol = target_policies[first["handle"]]
            _reject_pre_dispatch(ValueError(
                t(
                    "policy.mode_blocked",
                    run_locale,
                    seat=f"@{first['handle']}",
                    mode=pol["configured_access_mode"],
                    reason=pol.get("reason") or pol["effective_access_mode"],
                )
            ))

        if is_durable_goal_run and not seat_goals and parsed_slash is not None:
            # D4: Objective is strictly the user's explicit `/goal` argument (never peer history).
            for cfg in targets:
                if str(cfg.get("provider") or "") in _DURABLE_GOAL_PROVIDERS and getattr(self, "_goal_lifecycle_enabled", False):
                    seat_goals[cfg["handle"]] = self.ledger.create_goal(
                        room_id=room_id,
                        seat_handle=cfg["handle"],
                        provider=str(cfg.get("provider") or "codex"),
                        objective=parsed_slash.arg,
                        status="created",
                        require_free_owner=True,
                        expected_workspace=room["workspace_path"],
                    )
            active_goal = seat_goals.get(targets[0]["handle"]) or (next(iter(seat_goals.values())) if seat_goals else None)
        elif is_durable_goal_run and seat_goals:
            # Competing resumes must not enqueue two attempts from a single revision.
            for h, g_rec in list(seat_goals.items()):
                seat_goals[h] = self.ledger.transition_goal(
                    g_rec["goal_id"], status="active", expected_revision=g_rec["revision"],
                )
            active_goal = seat_goals.get(targets[0]["handle"]) or next(iter(seat_goals.values()))
        active_goal_id = active_goal["goal_id"] if active_goal else ""
        multi_seat_goal = bool(parsed_slash and parsed_slash.name == "goal" and len(targets) > 1)

        active_workflow_id = workflow_id
        if parsed_slash and parsed_slash.name in WORKFLOW_KINDS:
            native_review = parsed_slash.name == "review"
            native_agy_wf = (
                len(targets) == 1
                and targets[0].get("provider") == "antigravity"
                and parsed_slash.name in ("teamwork", "swarm", "learn")
            )
            default_obj = "uncommitted" if native_review else ("Capture key lessons from this conversation" if parsed_slash.name == "learn" else "")
            workers = [
                c["handle"]
                for c in targets
                if c["handle"] != verifier_handle and not target_policies[c["handle"]].get("blocked")
            ] or [targets[0]["handle"]]
            single_native_steps = (
                [{"name": parsed_slash.name, "title": clean_prompt, "seat": workers[0]}]
                if (native_review and len(workers) == 1) or native_agy_wf
                else None
            )
            wf = self.workflows.start_workflow(
                room_id, parsed_slash.name, parsed_slash.arg or default_obj,
                builder_seat=workers[0], worker_seats=workers,
                verifier_seat=verifier_handle,
                verifier_budget={"max_seconds": min(int(timeout) if timeout is not None else 3600, 300)},
                steps=single_native_steps,
            )
            active_workflow_id = wf["workflow_id"]

        round_id = str(_round_id or "").strip() or f"rnd_{uuid.uuid4().hex[:8]}"
        question_ev: Optional[Dict[str, Any]] = None
        if clean_prompt:
            q_meta: Dict[str, Any] = {"mode": mode}
            if attachment_ids:
                q_meta["attachment_ids"] = list(dict.fromkeys(attachment_ids))
            if parsed_slash:
                q_meta["slash"] = parsed_slash.to_dict()
            if active_goal_id:
                q_meta["goal_id"] = active_goal_id
            if active_workflow_id:
                q_meta["workflow_id"] = active_workflow_id
            question_ev = self.log.append_event(
                room_id,
                author_seat="user",
                kind="question",
                content=clean_prompt,
                round_id=round_id,
                target_seats=[c["handle"] for c in targets],
                metadata=q_meta,
            )
        elif mode == "discuss" and _autopilot_round == 1:
            question_ev = self.log.append_event(
                room_id,
                author_seat="user",
                kind="system_note",
                content=t("dispatch.discuss", run_locale),
                round_id=round_id,
                target_seats=[c["handle"] for c in targets],
                metadata={"mode": "discuss"},
            )

        effective_auto_mode = normalize_auto_mode(
            auto_mode if auto_mode is not None else room.get("auto_mode", "off")
        )
        autopilot_active = bool(
            effective_auto_mode in ("consensus", "complete")
            and not active_workflow_id
            and not is_durable_goal_run
            and not parsed_slash
            and scheduled_limits is None
        )
        ap_max_rounds = clamp_auto_max_rounds(
            _autopilot_max_rounds if _autopilot_max_rounds is not None else room.get("auto_max_rounds", 12)
        )
        all_enabled_handles = [c["handle"] for c in seat_configs if c.get("enabled")]
        if _autopilot_session is not None:
            ap_session: Optional[Dict[str, Any]] = _autopilot_session
            ap_cancel_ev: Optional[threading.Event] = _autopilot_session["cancel_ev"]
            ap_superseded_ev: Optional[threading.Event] = _autopilot_session.get("superseded_ev")
        elif autopilot_active and _autopilot_round == 1:
            # Never spawn a competing 1-seat Autopilot session while a multi-seat Autopilot is
            # actively running sibling seats in the same room (prevents split-brain `quorum_done`).
            with self._run_lock:
                tgt_set = {c["handle"] for c in targets}
                sibling_multi_ap = any(
                    len(prev.get("participants") or ()) > 1
                    and not prev["cancel_ev"].is_set()
                    and not (prev.get("superseded_ev") is not None and prev["superseded_ev"].is_set())
                    and any(
                        info.get("room_id") == room_id and info.get("seat_handle") not in tgt_set
                        for info in self._active_seats.values()
                    )
                    for prev in self._autopilot_sessions.get(room_id, ())
                )
            if len(targets) == 1 and sibling_multi_ap:
                autopilot_active = False
                ap_cancel_ev = None
                ap_superseded_ev = None
                ap_session = None
            else:
                ap_cancel_ev = threading.Event()
                ap_superseded_ev = threading.Event()
                ap_session = {
                    "cancel_ev": ap_cancel_ev,
                    "superseded_ev": ap_superseded_ev,
                    "run_id": "",
                    "run_ids": set(),
                    "participants": [c["handle"] for c in targets],
                }
        else:
            ap_cancel_ev = None
            ap_superseded_ev = None
            ap_session = None
        ap_summary: Dict[str, Any] = {
            "mode": effective_auto_mode,
            "active": autopilot_active,
            "rounds": _autopilot_round,
            "max_rounds": ap_max_rounds,
            "stop_reason": "",
            "final_run_id": "",
        }

        run = self.log.create_run(
            room_id=room_id,
            run_id=dedup_req_id if scheduled_limits is not None else None,
            round_id=round_id,
            mode=mode,
            prompt_preview=clean_prompt or _autopilot_prompt_override or t("dispatch.discuss_preview", run_locale),
            seat_configs=targets,
            goal_id=active_goal_id,
            expected_workspace=room["workspace_path"],
            slash_name=(parsed_slash.name if parsed_slash else ""),
        )
        run_id = run["run_id"]
        if active_workflow_id:
            try:
                self.workflows.claim_driver(active_workflow_id, run_id)
            except WorkflowError:
                self.log.finish_run(run_id, status="cancelled")
                raise
        workspace = room.get("workspace_path") or ""
        seat_before_anchors: Dict[str, Dict[str, Any]] = {}
        seat_attempts: Dict[str, Dict[str, Any]] = {}
        ws_anchor_cache: Dict[str, Dict[str, Any]] = {}
        for cfg in targets:
            h = cfg["handle"]
            g_rec = seat_goals.get(h)
            if g_rec is None:
                continue
            if confirmed_resume_revision is not None and g_rec.get("checkpoint", {}).get("attempt_id"):
                previous = self.ledger.get_attempt(g_rec["checkpoint"]["attempt_id"]) or {}
                b_anchor = previous.get("workspace_anchor_after") or {}
            else:
                scope_ws = seat_scopes[h][0]
                if scope_ws not in ws_anchor_cache:
                    ws_anchor_cache[scope_ws] = capture_workspace_anchor(scope_ws)
                b_anchor = ws_anchor_cache[scope_ws]
            seat_before_anchors[h] = b_anchor
            seat_mode_init = str(
                cfg.get("access_mode") or room.get("default_access_mode") or "read-only"
            )
            seat_pol_init = target_policies.get(h) or self.resolve_seat_access_policy(
                cfg.get("provider", ""),
                seat_mode_init,
                locale=run_locale,
            )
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
            seat_attempts.get(targets[0]["handle"]) or (next(iter(seat_attempts.values())) if seat_attempts else None)
        )
        if active_attempt is not None:
            with self.log._write() as conn:
                conn.execute("UPDATE runs SET attempt_id = ? WHERE run_id = ?", (active_attempt["attempt_id"], run_id))
        run_request, request_scope = reserved_request or (dedup_req_id, room_id)
        if run_request:
            self.ledger.update_request(
                run_request, scope_room_id=request_scope,
                status="in_flight", result={"room_id": room_id, "goal_id": active_goal_id},
                run_id=run_id,
                attempt_id=(active_attempt["attempt_id"] if active_attempt else ""),
            )
        done_ev = threading.Event()
        cancel_ev = threading.Event()
        seat_cancel_evs: Dict[str, threading.Event] = {c["handle"]: threading.Event() for c in targets}
        is_workflow_run = bool(active_workflow_id or workflow_serial)
        serial_lock = threading.Lock()
        pending_serial_seats: Set[str] = {c["handle"] for c in targets} if serial_chat else set()
        unstarted_seats: Set[str] = set() if is_workflow_run else {c["handle"] for c in targets}
        serial_cancelled_seats: Set[str] = set()
        pending_guidance: Dict[str, List[Dict[str, Any]]] = {}
        agy_native_slash_handles: Set[str] = (
            set()
            if is_workflow_run
            else {
                c["handle"]
                for c in targets
                if c.get("provider") == "antigravity"
                and parsed_slash is not None
                and parsed_slash.name in AGY_NATIVE_SLASH
                and parsed_slash.action in ("run", "start")
                and not parsed_slash.escaped
            }
        )
        inflight_entry: Dict[str, Any] = {
            "room_id": room_id,
            "cancel_ev": cancel_ev,
            "seat_cancel_evs": seat_cancel_evs,
            "cancelled_seats": set(),
            "serial_lock": serial_lock,
            "pending_serial_seats": pending_serial_seats,
            "unstarted_seats": unstarted_seats,
            "serial_cancelled_seats": serial_cancelled_seats,
            "pending_guidance": pending_guidance,
            "serial_current_seat": targets[0]["handle"] if (serial_chat and targets) else "",
            "agy_native_slash_handles": agy_native_slash_handles,
            "locale": run_locale,
        }
        superseded_wakers: List[Any] = []
        with self._run_lock:
            # Deletion admission for every caller (UI dispatch, scheduler jobs, slash resumption, autopilot
            # rounds and rolling waves): the check shares the critical section with the run and autopilot
            # session registration, so once `delete_room` fenced the room no new run can register, and every
            # run registered before the fence is seen (and stopped) by the deletion.
            room_deleting = room_id in self._room_fence_locked().deleting
            if not room_deleting:
                self._run_events[run_id] = done_ev
                self._room_cancel_events.setdefault(room_id, []).append(cancel_ev)
                if ap_session is not None:
                    if _autopilot_round == 1:
                        # Mark prior autopilot sessions as superseded (never `cancel_ev`!) so active
                        # turns finish cleanly without spurious `turn/interrupt` or false `user_stop`.
                        for prev_ap in self._autopilot_sessions.get(room_id, ()):
                            sup_ev = prev_ap.get("superseded_ev")
                            if sup_ev is not None:
                                sup_ev.set()
                            else:
                                prev_ap["cancel_ev"].set()
                            cb = prev_ap.get("wakeup_cb")
                            if callable(cb):
                                superseded_wakers.append(cb)
                        ap_session["run_id"] = run_id
                        ap_session.setdefault("run_ids", set()).add(run_id)
                        self._autopilot_sessions.setdefault(room_id, []).append(ap_session)
                    else:
                        ap_session["run_id"] = run_id
                        ap_session.setdefault("run_ids", set()).add(run_id)
                self._inflight_runs[run_id] = inflight_entry
        if room_deleting:
            # Nothing was started: close the persisted run and its reserved attempts so the deletion
            # does not wait for a writer that never existed.
            rejected_msg = t("dispatch.app.room_deleting", run_locale, room=room_id)
            for attempt in seat_attempts.values():
                self.ledger.update_attempt(attempt["attempt_id"], status="cancelled", ended=True)
            for cfg in targets:
                self.log.update_run_seat(
                    run_id, cfg["handle"], {"status": "cancelled", "error": rejected_msg, "activity": ""})
            self.log.finish_run(run_id, status="cancelled")
            _reject_pre_dispatch(RoomDeletionRejected(rejected_msg))
        for cb in superseded_wakers:
            try:
                cb()
            except Exception:
                logger.debug("superseded autopilot waker failed", exc_info=True)
        if serial_chat and len(targets) > 1:
            wait_msg = t("status.queued_serial_peer", run_locale, seat="@" + targets[0]["handle"])
            init_peer_updates: List[tuple] = []
            with serial_lock:
                for waiting_cfg in targets[1:]:
                    w_h = waiting_cfg["handle"]
                    if w_h in pending_serial_seats:
                        w_notes = len(pending_guidance.get(w_h) or ())
                        msg = (
                            t("status.queued_serial_peer_noted", run_locale, seat="@" + targets[0]["handle"], count=w_notes)
                            if w_notes > 0
                            else wait_msg
                        )
                        init_peer_updates.append((w_h, msg))
            for w_h, msg in init_peer_updates:
                self.log.update_run_seat(
                    run_id,
                    w_h,
                    {"activity": msg, "queued_note_mode": "both"},
                    only_if_status="queued",
                )
        self._ensure_cancel_watcher()

        effective_parallel = 1 if serial_chat else max(1, len(writers))
        is_long_horizon = bool(parsed_slash and parsed_slash.name in LONG_HORIZON_SLASH and parsed_slash.subcommand != "clear")
        raw_goal_env = str(os.environ.get("CONCILE_GOAL_TIMEOUT") or "").strip().lower()
        goal_unlimited = raw_goal_env in ("", "0", "inf", "unlimited", "none")
        if goal_unlimited:
            goal_base_timeout = 28800
        else:
            try:
                goal_base_timeout = max(3600, int(raw_goal_env))
            except ValueError:
                goal_base_timeout = 28800
                goal_unlimited = True
        try:
            turn_default_timeout = max(60, int(os.environ.get("CONCILE_TURN_TIMEOUT") or 3600))
        except ValueError:
            turn_default_timeout = 3600
        raw_max_env = str(os.environ.get("CONCILE_TURN_MAX_TIMEOUT") or "").strip().lower()
        if raw_max_env in ("", "0", "inf", "unlimited", "none"):
            turn_max_timeout = 0  # unlimited while actively progressing (idle_timeout still guards hangs)
        else:
            try:
                parsed_max = int(raw_max_env)
                turn_max_timeout = 0 if parsed_max <= 0 else max(turn_default_timeout, parsed_max)
            except ValueError:
                turn_max_timeout = 0
        raw_idle_env = str(os.environ.get("CONCILE_IDLE_TIMEOUT") or "").strip().lower()
        if raw_idle_env in ("", "0", "off", "none", "inf", "unlimited", "false"):
            turn_default_idle = 0  # idle freeze-guard disabled by default (multi-day silent training/GPU runs)
        else:
            try:
                parsed_idle = int(raw_idle_env)
                turn_default_idle = 0 if parsed_idle <= 0 else max(30, parsed_idle)
            except ValueError:
                turn_default_idle = 0
        explicit_timeout_passed = timeout is not None
        eff_req_timeout = int(timeout) if explicit_timeout_passed else turn_default_timeout
        allow_auto_extend = (not explicit_timeout_passed) and (not scheduled_limits) and (not active_workflow_id)
        if is_long_horizon:
            timeout_clamped = max(15, min(max(eff_req_timeout, goal_base_timeout), goal_base_timeout))
            if allow_auto_extend and goal_unlimited:
                idle_clamped = 0 if turn_default_idle == 0 else min(turn_default_idle, timeout_clamped)
                turn_auto_max_timeout: Optional[int] = 0
            else:
                idle_clamped = (
                    min(1800, timeout_clamped)
                    if turn_default_idle == 0
                    else min(turn_default_idle, timeout_clamped)
                )
                turn_auto_max_timeout = None
        else:
            if explicit_timeout_passed:
                ceiling = max(3600, eff_req_timeout) if turn_max_timeout == 0 else max(3600, turn_max_timeout)
            else:
                ceiling = max(3600, turn_default_timeout)
            timeout_clamped = max(15, min(eff_req_timeout, ceiling))
            if allow_auto_extend:
                idle_clamped = 0 if turn_default_idle == 0 else min(turn_default_idle, timeout_clamped)
                turn_auto_max_timeout = 0 if turn_max_timeout == 0 else max(timeout_clamped, turn_max_timeout)
            else:
                idle_clamped = timeout_clamped if turn_default_idle == 0 else min(turn_default_idle, timeout_clamped)
                turn_auto_max_timeout = None
        # RCA Addendum #4: Bound long-running goal timeout strictly by remaining durable `budget_seconds`!
        if active_goal is not None and active_goal.get("budget_seconds") is not None:
            rem_secs = max(1, int(active_goal["budget_seconds"]) - int(active_goal.get("used_seconds") or 0))
            timeout_clamped = min(timeout_clamped, rem_secs)
            idle_clamped = timeout_clamped if idle_clamped <= 0 else min(idle_clamped, timeout_clamped)
            turn_auto_max_timeout = None
        deadline_timer = None
        if scheduled_limits and "seconds" in scheduled_limits:
            seconds = scheduled_limits["seconds"]
            timeout_clamped = min(timeout_clamped, max(1, int(seconds)))
            idle_clamped = timeout_clamped if idle_clamped <= 0 else min(idle_clamped, timeout_clamped)
            turn_auto_max_timeout = None
            deadline_timer = threading.Timer(seconds, self.stop_room_run, args=(room_id,), kwargs={"run_id": run_id})
            deadline_timer.daemon = True
            deadline_timer.start()
        slash_payload = parsed_slash.to_dict() if parsed_slash else None

        def _execute() -> None:
            results: List[Dict[str, Any]] = []
            res_lock = threading.Lock()

            def _run_seat(cfg: Dict[str, Any], *, workflow_prompt=None, workflow_schema=None,
                          parsed_slash=parsed_slash, slash_payload=slash_payload, timeout_clamped=timeout_clamped,
                          verifier=False, workflow_usd=None, queued_notes=None) -> None:
                handle = cfg["handle"]
                provider = cfg["provider"]
                model = cfg.get("model") or None
                effort = cfg.get("effort") or None
                seat_ws, access_mode = seat_scopes[handle]
                seat_policy = target_policies.get(handle) or self.resolve_seat_access_policy(
                    provider, access_mode, locale=run_locale
                )
                effective_access_mode = str(seat_policy.get("effective_access_mode") or access_mode)
                if verifier:
                    access_mode = "read-only"
                    seat_policy = self.resolve_seat_access_policy(provider, access_mode, locale=run_locale)
                    effective_access_mode = seat_policy["effective_access_mode"]
                elif is_btw_slash:
                    # Cap `/btw` thinking effort to `medium` (fast side answers without mutating room config)
                    # and enforce read-only on every provider where read-only is supported.
                    if str(effort or "").strip().lower() in ("high", "xhigh", "max"):
                        effort = "medium"
                    if access_mode != "read-only":
                        ro_pol = self.resolve_seat_access_policy(provider, "read-only", locale=run_locale)
                        if not ro_pol.get("blocked"):
                            access_mode = "read-only"
                            seat_policy = ro_pol
                            effective_access_mode = str(ro_pol.get("effective_access_mode") or "read-only")
                profile = cfg.get("profile") or None
                run_key = f"{room_id}:{handle}"
                seat_goal = seat_goals.get(handle)
                seat_goal_id = seat_goal["goal_id"] if seat_goal else ""
                seat_attempt = seat_attempts.get(handle)
                seat_attempt_id = seat_attempt["attempt_id"] if seat_attempt else ""
                seat_before_anchor = seat_before_anchors.get(handle)
                seat_timeout_clamped = timeout_clamped
                seat_idle_clamped = idle_clamped
                seat_max_timeout: Optional[int] = (
                    None
                    if (workflow_prompt is not None or verifier or scheduled_limits)
                    else turn_auto_max_timeout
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
                            seat_attempt_id, run_id=run_id, cancelled=cancelled,
                            resume=bool(parsed_slash and parsed_slash.action == "resume"),
                        )
                        seat_attempt_id = ""

                if seat_policy.get("blocked"):
                    with serial_lock:
                        unstarted_seats.discard(handle)
                        pending_guidance.pop(handle, None)
                    _finish_unstarted(False)
                    block_msg = t(
                        "policy.mode_blocked",
                        run_locale,
                        seat=f"@{handle}",
                        mode=seat_policy.get("configured_access_mode") or access_mode,
                        reason=seat_policy.get("reason") or effective_access_mode,
                    )
                    self.log.update_run_seat(
                        run_id,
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
                    with res_lock:
                        results.append({"handle": handle, "ok": False, "status": "error", "error": block_msg, "text": ""})
                    return
                seat_lock = self._get_seat_lock(room_id, handle)
                seat_cancel_ev = seat_cancel_evs.get(handle) or cancel_ev

                def _is_seat_cancelled() -> bool:
                    return (
                        cancel_ev.is_set()
                        or seat_cancel_ev.is_set()
                        or (ap_cancel_ev is not None and ap_cancel_ev.is_set())
                    )

                def _stop_requested() -> bool:
                    return any(
                        directive["room_id"] == room_id
                        and (directive["cancel_all"] or handle in directive["cancel_seats"])
                        for directive in self.log.cancel_requested_runs([run_id])
                    )

                # Serialize concurrent turns per seat so a running session is NEVER corrupted
                # or raced by a second `--resume` process. Exception: `/btw` side questions run
                # immediately as a stateless read-only sidecar when the target seat is busy!
                btw_sidecar = False
                seat_lock_acquired = seat_lock.acquire(blocking=False)
                # Fail-closed (CONTRIBUTING #4): a concurrent sidecar is only safe when the provider
                # *enforces* read-only. Otherwise `/btw` queues behind the running turn like any writer.
                btw_read_only_enforced = bool(seat_policy.get("blocks_file_writes"))
                if (
                    not seat_lock_acquired
                    and is_btw_slash
                    and btw_read_only_enforced
                    and not seat_goal_id
                    and workflow_prompt is None
                ):
                    btw_sidecar = True
                    run_key = f"{room_id}:{handle}:btw:{run_id}"
                elif not seat_lock_acquired:
                    self.log.update_run_seat(
                        run_id,
                        handle,
                        {
                            "status": "queued",
                            "activity": t("status.queued_waiting", run_locale),
                            "queued_note_mode": "" if is_workflow_run else "inline",
                        },
                    )
                    while not seat_lock.acquire(timeout=0.2):
                        if _is_seat_cancelled():
                            with serial_lock:
                                unstarted_seats.discard(handle)
                                pending_guidance.pop(handle, None)
                            stopped = _stop_requested()
                            status = "cancelled" if stopped else "interrupted"
                            _finish_unstarted(stopped)
                            err_text = t("error.cancelled_queued", run_locale)
                            self.log.update_run_seat(
                                run_id,
                                handle,
                                {"status": status, "error": err_text, "activity": "", "queued_note_mode": "", "duration_ms": 0},
                            )
                            with res_lock:
                                results.append({"handle": handle, "ok": False, "status": status, "error": err_text, "text": ""})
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
                        "run_id": run_id,
                        "room_id": room_id,
                        "seat_handle": handle,
                        "control_lock": control_lock,
                        "is_writer": bool(
                            not seat_policy.get("blocks_file_writes")
                            and not is_btw_slash
                            and not btw_sidecar
                        ),
                    }
                tot_toks = 0
                turn_cost_usd = 0.0
                try:
                    if _is_seat_cancelled():
                        stopped = _stop_requested()
                        status = "cancelled" if stopped else "interrupted"
                        _finish_unstarted(stopped)
                        err_text = t("error.cancelled_stop", run_locale)
                        self.log.update_run_seat(
                            run_id,
                            handle,
                            {"status": status, "error": err_text, "activity": "", "duration_ms": 0},
                        )
                        with res_lock:
                            results.append({"handle": handle, "ok": False, "status": status, "error": err_text, "text": ""})
                        return

                    if not btw_sidecar:
                        # Acquire stage-1 cross-process fencing lease (`seat:<room>:<seat>`).
                        # I6: Never blindly reclaim an expired lease; require verified dead PID + no open attempt!
                        s_key = seat_lease_key(room_id, handle)
                        can_reclaim_seat = (lambda _cur, k=s_key: self._can_safely_reclaim_expired_lease(k)) if not seat_goal_id else False
                        try:
                            seat_lease = self.ledger.acquire_seat_lease(
                                room_id=room_id,
                                seat_handle=handle,
                                owner_id=self._owner_id,
                                owner_pid=os.getpid(),
                                ttl_seconds=45.0,
                                run_id=run_id,
                                attempt_id=seat_attempt_id,
                                reclaim_expired=can_reclaim_seat,
                            )
                        except (LeaseConflictError, LeaseExpiredNeedsRecoveryError):
                            _finish_unstarted(False)
                            raise

                        seat_fence = (seat_lease["lease_key"], self._owner_id, seat_lease["generation"])
                        # `/btw` on a seat whose read-only mode is NOT enforceable is a potential
                        # writer and therefore takes the workspace writer fence like any other turn.
                        if not seat_policy.get("blocks_file_writes"):
                            cwd = seat_ws or os.getcwd()
                            root = str(detect_git_root(cwd) or Path(cwd).resolve())
                            writer_key = "workspace:" + hashlib.sha256(os.fsencode(root)).hexdigest()
                            with self._run_lock:
                                sibling_peer_active = any(
                                    info.get("room_id") == room_id
                                    and info.get("seat_handle") != handle
                                    and bool(info.get("is_writer"))
                                    for info in self._active_seats.values()
                                )
                            rolling_multi_seat_ap = bool(
                                ap_session is not None
                                and ap_session.get("rolling_multi_writer") is True
                            )
                            share_workspace_with_room_peers = parallel_shared_writers or (
                                (sibling_peer_active or rolling_multi_seat_ap)
                                and not serial_chat
                                and not (strict_serial and mode == "chat")
                                and not is_goal_slash
                                and not workflow_id
                                and mode in ("chat", "discuss")
                                and not room.get("worktree_enabled")
                                and self.ledger.get_lease(writer_key) is None
                            )
                            if share_workspace_with_room_peers:
                                # Peers in the same parallel chat/discuss run share the workspace,
                                # but still respect an active exclusive fence or an unrecovered expired fence.
                                active_ws_lease = self.ledger.get_lease(writer_key)
                                if active_ws_lease is not None and str(active_ws_lease.get("run_id") or "") != run_id:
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
                                        writer_key, room_id=room_id, seat_handle=handle, owner_id=self._owner_id,
                                        owner_pid=os.getpid(), run_id=run_id, attempt_id=seat_attempt_id,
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

                    hb_slot_id = f"{run_id}:{handle}:{uuid.uuid4().hex[:6]}"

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
                    with serial_lock:
                        unstarted_seats.discard(handle)
                        extra_queued_notes = list(pending_guidance.pop(handle, ()))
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
                            effective_auto_mode,
                            round_num=_autopilot_round,
                            max_rounds=ap_max_rounds,
                            phase=mode,
                            peer_handles=[h for h in all_enabled_handles if h != handle],
                            in_flight_handles=[h for h in _autopilot_in_flight if h != handle],
                            late_result_handles=[
                                *(h for h in _autopilot_late_results if h != handle),
                                # Post-settle continuations of peers delivered during this session.
                                *self._take_autopilot_late_continuations(ap_session, handle),
                            ],
                        )
                        if autopilot_active
                        else ""
                    )
                    proj = self.log.build_projection(
                        room_id,
                        target_seat=handle,
                        mode=mode,
                        current_round_id=round_id,
                        prompt_override=_autopilot_prompt_override,
                        extra_instruction=ap_extra_instr,
                        parallel_writers=effective_parallel,
                        room=room,
                    )
                    agy_native_slash_active = bool(
                        provider == "antigravity"
                        and parsed_slash is not None
                        and parsed_slash.name in AGY_NATIVE_SLASH
                        and parsed_slash.action in ("run", "start")
                        and not parsed_slash.escaped
                    )
                    # I7 & I8: Track ONLY the exact event seqs actually sent in this turn's prompt!
                    isolated_command = (agy_native_slash_active or
                                        (provider == "claude" and parsed_slash and parsed_slash.name == "goal") or
                                        (command_entry and command_entry["origin"] == "acp_dynamic"))
                    if isolated_command:
                        turn_projected_seqs: List[int] = [int(question_ev["seq"])] if question_ev else []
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

                    sess = {} if btw_sidecar else (proj.get("session") if isinstance(proj.get("session"), dict) else (self.log.get_seat_session(room_id, handle) or {}))
                    ext_tid = "" if btw_sidecar else str((seat_goal or {}).get("external_thread_id") or sess.get("external_thread_id") or "")
                    btw_fork = bool(
                        is_btw_slash
                        and not btw_sidecar
                        and provider == "antigravity"
                        and ext_tid
                        and getattr(self.agy, "supports_acp_transport", False)
                        and callable(getattr(self.agy, "run_acp_turn", None))
                    )
                    if btw_sidecar:
                        # Build a compact Room Context Digest + live snapshot of the busy target seat
                        # so `/btw` answers immediately without touching the active seat's lock or session.
                        recent_evs = self.log.list_events(room_id, limit=200)
                        q_ev_id = str((question_ev or {}).get("event_id") or "")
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
                        for ar in self.log.list_runs(room_id, limit=6, include_all_running=True):
                            if str(ar.get("run_id") or "") == run_id:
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
                        q_body = redact_text(str((parsed_slash.arg if parsed_slash else "") or prompt or "").strip())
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
                        raise TurnCancelledError(t("error.cancelled_stop", run_locale))

                    if seat_goal_id and seat_attempt_id:
                        if serial_chat and confirmed_resume_revision is None:
                            seat_before_anchor = capture_workspace_anchor(seat_ws)
                            self.ledger.update_attempt(
                                seat_attempt_id,
                                workspace_anchor_before=seat_before_anchor,
                                fence=seat_fence,
                            )
                        self.ledger.transition_goal(seat_goal_id, status="active", fence=seat_fence)
                        self.ledger.update_attempt(seat_attempt_id, status="running", external_thread_id=ext_tid, fence=seat_fence)

                    self.log.update_run_seat(
                        run_id,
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
                        self.log.update_run_seat(run_id, handle, {"status": "streaming", "partial_text": full_text})

                    def _on_thinking(full_think: str, _chunk: str) -> None:
                        if seat_finished.is_set():
                            return
                        self.log.update_run_seat(run_id, handle, {"status": "streaming", "partial_thinking": full_think})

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
                        self.log.update_run_seat(run_id, handle, {"activity": activity})

                    def _bind_run_session(clean_tid: str) -> None:
                        nonlocal session_lease
                        _assert_active_fences()
                        if session_lease is not None and session_lease["external_thread_id"] != clean_tid:
                            raise LeaseConflictError("Adapter returned a different session from the fenced run.")
                        sess_key = session_lease_key(provider, self._session_instance(cfg), clean_tid)
                        can_reclaim_sess = (lambda _cur, k=sess_key: self._can_safely_reclaim_expired_lease(k)) if not seat_goal_id else False
                        session_lease = self.ledger.bind_session_lease(
                            room_id=room_id,
                            seat_handle=handle,
                            provider=provider,
                            profile_or_instance=self._session_instance(cfg),
                            external_thread_id=clean_tid,
                            owner_id=self._owner_id,
                            owner_pid=os.getpid(),
                            ttl_seconds=45.0,
                            run_id=run_id,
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
                            self.log.update_run_seat(run_id, handle, {"transport": bound_transport})
                            return
                        if sess.get("transport") == "claude_fork_pending" and clean_tid == sess.get("parent_thread_id"):
                            raise ValueError("Claude fork returned the original session identity.")
                        _bind_run_session(clean_tid)
                        # P0-B1: Persist external_thread_id immediately WITHOUT advancing last_projected_seq!
                        self.log.upsert_seat_session(
                            room_id,
                            handle,
                            external_thread_id=clean_tid,
                            transport=bound_transport, guard=_assert_active_fences,
                        )
                        self.log.update_run_seat(run_id, handle, {"thread_id": clean_tid, "transport": bound_transport})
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
                                room_id,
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
                            raise TurnCancelledError(t("error.cancelled_queued", run_locale))
                        # I6: Pre-send fenced journal & lease check MUST NOT swallow errors!
                        # Any lost lease or SQLite error aborts BEFORE the external provider RPC is sent.
                        _assert_active_fences()
                        saved_mutating_method = str(_method or "")
                        if _method == "codex/exec":
                            if session_lease is None:
                                raise LeaseError("Codex CLI resume requires an established session lease")
                            self.log.record_provider_send(
                                run_id, handle, _method, session_lease["external_thread_id"], _assert_active_fences)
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
                        self.log.update_run_seat(run_id, handle, {"thread_id": t_id, "turn_id": trn_id})
                        if seat_attempt_id and trn_id:
                            self.ledger.update_attempt(seat_attempt_id, external_turn_id=trn_id, fence=seat_fence)

                    def _on_provider_interaction(req_info: Dict[str, Any]) -> Dict[str, Any]:
                        return self._request_provider_interaction(
                            room_id=room_id,
                            run_id=run_id,
                            goal_id=seat_goal_id,
                            seat_handle=handle,
                            req_info=req_info,
                            dispatch_policy_hash=dispatch_policy_hashes[handle],
                            cancel_ev=cancel_ev,
                            seat_cancel_ev=seat_cancel_ev,
                        )

                    def _on_codex_event(name: str, details: Dict[str, Any]) -> None:
                        if name == "commandExecution/completed" and room.get("worktree_enabled") and not room.get("primary_writer"):
                            self.worktrees.observe_test_command(room_id, handle, seat_ws, details)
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

                    def _invoke_provider(prompt_text: str, tid: Optional[str]) -> Dict[str, Any]:
                        if scheduled_limits is not None:
                            expected_policy = dispatch_policy_hashes[handle]
                            if not expected_policy or self._compute_seat_policy_hash(room_id, handle) != expected_policy:
                                raise ValueError(t("scheduler.policy", run_locale))
                        current_hash = self._compute_seat_policy_hash(room_id, handle)
                        if not current_hash or current_hash != dispatch_policy_hashes[handle]:
                            raise ValueError(t("policy.dispatch_changed", run_locale, seat=handle))
                        adapted_prompt = (
                            prompt_text
                            if btw_sidecar
                            else format_prompt_for_provider(
                                workflow_prompt if workflow_prompt is not None else prompt_text,
                                provider=provider,
                                slash=parsed_slash,
                            )
                        )
                        if command_entry and command_entry["origin"] == "acp_dynamic":
                            if (command_entry["seat_sessions"].get(handle) != tid):
                                raise ValueError("ACP session changed after command selection.")
                            adapted_prompt = f"/{command_entry['wire_name']} {parsed_slash.arg}".rstrip()
                        elif command_entry and command_entry["family"] == "skill" and command_entry["execution_kind"] == "prompt_template":
                            adapted_prompt = f"Use the {command_entry['wire_name']} skill"
                            if skill_text:
                                adapted_prompt += f".\n\n{skill_text}\n\n"
                            adapted_prompt += f"\n{prompt_text}"
                        if provider == "claude" and parsed_slash and parsed_slash.name == "goal" and parsed_slash.action == "resume" and seat_goal is not None:
                            adapted_prompt = "/goal " + seat_goal["objective"]
                        if isolated_guidance_block:
                            adapted_prompt = adapted_prompt + isolated_guidance_block
                        room_mcp_profile = str(room.get("mcp_profile") or "lean")
                        if provider == "antigravity":
                            agy_extra: Dict[str, Any] = {}
                            if getattr(self.agy, "supports_mcp_profile", False):
                                agy_extra["mcp_profile"] = room_mcp_profile
                            if use_progress_timeout and getattr(self.agy, "supports_progress_timeout", False):
                                agy_extra["max_timeout"] = seat_max_timeout
                            custom_agent = command_entry.get("agent") if command_entry and command_entry.get("agent") else ""
                            if (
                                btw_sidecar
                                and getattr(self.agy, "supports_acp_transport", False)
                                and callable(getattr(self.agy, "run_acp_stateless_sidecar", None))
                            ):
                                return self.agy.run_acp_stateless_sidecar(
                                    adapted_prompt,
                                    run_key=run_key,
                                    workspace_path=seat_ws,
                                    model=model,
                                    effort=effort or "medium",
                                    timeout=seat_timeout_clamped,
                                    idle_timeout=seat_idle_clamped,
                                    **({"max_timeout": seat_max_timeout} if use_progress_timeout and getattr(self.agy, "supports_progress_timeout", False) else {}),
                                    on_delta=_on_delta,
                                    on_thinking=_on_thinking,
                                    on_status=_on_status,
                                )
                            if (
                                not custom_agent
                                and getattr(self.agy, "supports_acp_transport", False)
                                and callable(getattr(self.agy, "run_acp_turn", None))
                            ):
                                return self.agy.run_acp_turn(
                                    adapted_prompt,
                                    run_key=run_key,
                                    workspace_path=seat_ws,
                                    conversation_id=tid,
                                    fork_session=btw_fork,
                                    model=model,
                                    effort=effort,
                                    access_mode=access_mode,
                                    timeout=seat_timeout_clamped,
                                    idle_timeout=seat_idle_clamped,
                                    on_delta=_on_delta,
                                    on_thinking=_on_thinking,
                                    on_status=_on_status,
                                    on_session_bound=_on_session_bound,
                                    on_context_delivered=_on_context_delivered,
                                    on_permission_request=_on_provider_interaction if self._interactive_approvals_enabled else None,
                                    allow_slash_commands=agy_native_slash_active,
                                    **agy_extra,
                                )
                            if (not parsed_slash and not seat_goal_id and workflow_prompt is None and
                                    access_mode in ("turbo", "full-access", "danger-full-access") and
                                    getattr(self.agy, "supports_warm_followup", False)):
                                return self.agy.run_warm_turn(
                                    adapted_prompt, session_key=run_key, run_key=run_key, conversation_id=tid,
                                    fresh_session=(not tid),
                                    workspace_path=seat_ws, model=model, effort=effort, access_mode=access_mode,
                                    timeout=seat_timeout_clamped, idle_timeout=seat_idle_clamped, on_delta=_on_delta,
                                    on_thinking=_on_thinking, on_status=_on_status,
                                    on_session_bound=_on_session_bound, on_context_delivered=_on_context_delivered,
                                    **agy_extra,
                                )
                            return self.agy.run_turn(
                                adapted_prompt,
                                run_key=run_key,
                                workspace_path=seat_ws,
                                conversation_id=tid,
                                model=model,
                                effort=effort,
                                access_mode=access_mode,
                                timeout=seat_timeout_clamped,
                                idle_timeout=seat_idle_clamped,
                                on_delta=_on_delta,
                                on_thinking=_on_thinking,
                                on_status=_on_status,
                                on_session_bound=_on_session_bound,
                                on_context_delivered=_on_context_delivered,
                                allow_slash_commands=agy_native_slash_active,
                                **({"agent": custom_agent} if custom_agent else {}),
                                **agy_extra,
                            )
                        if provider == "codex":
                            codex_extra: Dict[str, Any] = {}
                            if getattr(self.codex, "supports_mcp_profile", False):
                                codex_extra["mcp_profile"] = room_mcp_profile
                            eff_slash = dict(slash_payload) if isinstance(slash_payload, dict) else None
                            if command_entry and command_entry["origin"] == "codex_skill" and command_entry.get("path"):
                                eff_slash.update(skill_name=command_entry["wire_name"], skill_path=command_entry["path"])
                            if seat_goal_id and parsed_slash and parsed_slash.action == "resume" and seat_goal is not None:
                                eff_slash = {
                                    "name": "goal",
                                    "action": "resume",
                                    "subcommand": "resume",
                                    "arg": seat_goal["objective"],
                                }
                            rem_budget_tokens: Optional[int] = None
                            if seat_goal is not None and seat_goal.get("budget_tokens") is not None:
                                rem_budget_tokens = max(
                                    1,
                                    int(seat_goal["budget_tokens"]) - int(seat_goal.get("used_tokens") or 0),
                                )
                            return self.codex.run_turn(
                                adapted_prompt,
                                **({"attachment_inputs": attachment_inputs} if attachment_inputs else {}),
                                **codex_extra,
                                room_id=room_id,
                                seat_handle=handle,
                                run_id=run_id,
                                run_key=run_key,
                                workspace_path=seat_ws,
                                thread_id=tid,
                                model=model,
                                effort=effort,
                                access_mode=access_mode,
                                timeout=seat_timeout_clamped,
                                idle_timeout=seat_idle_clamped,
                                **({"max_timeout": seat_max_timeout} if use_progress_timeout and getattr(self.codex, "supports_progress_timeout", False) else {}),
                                slash_command=eff_slash,
                                **({"output_schema": workflow_schema} if workflow_schema else {}),
                                goal_mode=bool(seat_goal_id),
                                budget_tokens=rem_budget_tokens,
                                on_delta=_on_delta,
                                on_thinking=_on_thinking,
                                on_status=_on_status,
                                on_turn_started=_on_turn_started,
                                cancellation_requested=_is_seat_cancelled,
                                on_session_bound=_on_session_bound,
                                on_mutating_send=_on_mutating_send,
                                on_context_delivered=_on_context_delivered,
                                on_server_request=_on_provider_interaction if self._interactive_approvals_enabled else None,
                                **({"on_goal_event": _on_codex_event} if seat_goal_id or
                                   (room.get("worktree_enabled") and not room.get("primary_writer")) else {}),
                            )
                        if provider == "claude":
                            rem_budget_usd: Optional[float] = None
                            if seat_goal is not None and seat_goal.get("budget_usd") is not None:
                                rem_budget_usd = max(
                                    0.01,
                                    float(seat_goal["budget_usd"]) - float(seat_goal.get("used_usd") or 0.0),
                                )
                            if scheduled_limits and "usd" in scheduled_limits:
                                # The CLI accepts four decimals. Round down to honor the requested cap.
                                sched_usd = int(scheduled_limits["usd"] * 10000) / 10000
                                rem_budget_usd = min(rem_budget_usd or sched_usd, sched_usd)
                            return self.claude.run_turn(
                                adapted_prompt,
                                run_key=run_key,
                                workspace_path=seat_ws,
                                session_id=tid or (sess.get("parent_thread_id") if sess.get("transport") == "claude_fork_pending" else None),
                                **({"fork_session": True} if not tid and sess.get("transport") == "claude_fork_pending" else {}),
                                model=model,
                                effort=effort,
                                access_mode=access_mode,
                                timeout=seat_timeout_clamped,
                                idle_timeout=seat_idle_clamped,
                                **({"max_timeout": seat_max_timeout} if use_progress_timeout and getattr(self.claude, "supports_progress_timeout", False) else {}),
                                on_delta=_on_delta,
                                on_thinking=_on_thinking,
                                on_status=_on_status,
                                on_session_bound=_on_session_bound,
                                on_context_delivered=_on_context_delivered,
                                on_permission_request=_on_provider_interaction if self._interactive_approvals_enabled else None,
                                max_budget_usd=min(rem_budget_usd or workflow_usd, workflow_usd) if workflow_usd else rem_budget_usd,
                                **({"json_schema": workflow_schema} if workflow_schema else {}),
                                add_dirs=None if room.get("worktree_enabled") else list(room.get("extra_dirs") or []) or None,
                            )
                        if provider == "hermes":
                            hermes_prov = str(cfg.get("hermes_provider") or "").strip()
                            return self.hermes.run_turn(
                                adapted_prompt,
                                run_key=run_key,
                                workspace_path=seat_ws,
                                profile=profile,
                                **({"hermes_provider": hermes_prov} if hermes_prov else {}),
                                model=model,
                                effort=effort,
                                access_mode=access_mode,
                                session_id=tid,
                                timeout=seat_timeout_clamped,
                                idle_timeout=seat_idle_clamped,
                                **({"max_timeout": seat_max_timeout} if use_progress_timeout and getattr(self.hermes, "supports_progress_timeout", False) else {}),
                                on_delta=_on_delta,
                                on_thinking=_on_thinking,
                                on_status=_on_status,
                                on_session_bound=_on_session_bound,
                                on_context_delivered=_on_context_delivered,
                            )
                        if provider in _ACP_PROVIDERS:
                            acp_adapter = self._adapter_for(provider)
                            return acp_adapter.run_turn(
                                adapted_prompt,
                                run_key=run_key,
                                workspace_path=seat_ws,
                                session_id=tid,
                                model=model,
                                access_mode=access_mode,
                                timeout=seat_timeout_clamped,
                                idle_timeout=seat_idle_clamped,
                                **({"max_timeout": seat_max_timeout} if use_progress_timeout and getattr(acp_adapter, "supports_progress_timeout", False) else {}),
                                on_delta=_on_delta,
                                on_thinking=_on_thinking,
                                on_status=_on_status,
                                on_session_bound=_on_session_bound,
                                on_context_delivered=_on_context_delivered,
                                on_permission_request=_on_provider_interaction if self._interactive_approvals_enabled else None,
                                **({"required_command": command_entry["wire_name"], "strict_resume": True}
                                   if command_entry and command_entry["origin"] == "acp_dynamic" else {}),
                            )
                        if provider == "pi":
                            return self.pi.run_turn(
                                adapted_prompt,
                                run_key=run_key,
                                workspace_path=seat_ws,
                                session_id=tid,
                                model=model,
                                effort=effort,
                                access_mode=access_mode,
                                timeout=seat_timeout_clamped,
                                idle_timeout=seat_idle_clamped,
                                **({"max_timeout": seat_max_timeout} if use_progress_timeout and getattr(self.pi, "supports_progress_timeout", False) else {}),
                                on_delta=_on_delta,
                                on_thinking=_on_thinking,
                                on_status=_on_status,
                                on_session_bound=_on_session_bound,
                                on_context_delivered=_on_context_delivered,
                            )
                        raise RuntimeError(f"Unsupported provider: {provider}")

                    if ext_tid and not btw_sidecar:
                        _bind_run_session(ext_tid)
                    if confirmed_resume_revision is not None and seat_goal is not None:
                        fresh = capture_workspace_anchor(seat_ws, prior_anchor=seat_before_anchor)
                        if fresh["anchor_hash"] != seat_goal["checkpoint"]["workspace_anchor_hash"]:
                            raise StaleInteractionError(t("goal.resume_workspace_drift", run_locale))
                    with use_locale(run_locale):
                        if (
                            ext_tid
                            and not btw_sidecar
                            and not btw_fork
                            and not seat_goal_id
                            and workflow_prompt is None
                            and not (parsed_slash and parsed_slash.name in ("compact", "clear", "rewind", "stop", "model", "usage"))
                        ):
                            self._maybe_auto_compact_seat(
                                room=room,
                                cfg=cfg,
                                sess=sess,
                                ext_tid=ext_tid,
                                run_id=run_id,
                                run_key=run_key,
                                seat_ws=seat_ws,
                                access_mode=access_mode,
                                timeout_s=seat_timeout_clamped,
                                run_locale=run_locale,
                                guard=_assert_active_fences,
                                on_status=_on_status,
                                cancellation_requested=_is_seat_cancelled,
                            )
                        try:
                            out = _invoke_provider(proj["text"], ext_tid or None)
                        except SessionResumeError:
                            if mutating_sent_flag[0] or seat_goal_id or isolated_command or sess.get("transport") == "claude_fork_pending":
                                raise
                            if session_lease is not None:
                                old_sess_fence = session_fence_box[0]
                                session_lease = None
                                session_fence_box[0] = None
                                if old_sess_fence is not None:
                                    self.ledger.release_lease(*old_sess_fence)
                            # Only when the provider explicitly confirms the old thread is gone pre-execution:
                            # clear that seat's dead session and rebuild FULL chat history before retrying.
                            self.log.clear_seat_session(room_id, handle, guard=_assert_active_fences)
                            sess = {}
                            self.log.update_run_seat(
                                run_id,
                                handle,
                                {"activity": t("status.session_reloading", run_locale)},
                            )
                            full_proj = self.log.build_projection(
                                room_id,
                                target_seat=handle,
                                mode=mode,
                                current_round_id=round_id,
                                prompt_override=_autopilot_prompt_override,
                                extra_instruction=ap_extra_instr,
                                parallel_writers=effective_parallel,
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
                            enabled_handles=all_enabled_handles,
                            mode=mode,
                            ok=True,
                        )
                        if autopilot_active
                        else None
                    )
                    ev_kind = "critique" if mode == "discuss" else "proposal"
                    ev = self.log.append_event(
                        room_id,
                        author_seat=handle, guard=_assert_active_fences,
                        kind=ev_kind,
                        content=resp_text or t("msg.empty_reply", run_locale),
                        round_id=round_id,
                        metadata={
                            "run_id": run_id,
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
                            **({"workflow_id": active_workflow_id} if active_workflow_id else {}),
                            **({"autopilot": {**seat_signal, "round": _autopilot_round, "max_rounds": ap_max_rounds}}
                               if seat_signal is not None else {}),
                            **({"answered_question_batches": out["answered_question_batches"]}
                               if provider == "codex" and "answered_question_batches" in out else {}),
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
                            ack_seqs = ([int(question_ev["seq"])] if question_ev else []) + [int(ev["seq"])]
                        has_usage = bool(tot_toks or cost_raw is not None or usage_raw)
                        is_manual_compact = bool(parsed_slash and parsed_slash.name == "compact")
                        if is_manual_compact:
                            persisted_usage: Optional[Dict[str, Any]] = with_compact_baseline(
                                sess.get("last_usage"),
                                telemetry_usage if has_usage else None,
                                seq=int(ev["seq"]),
                            )
                            if provider == "antigravity" and not getattr(self.agy, "supports_acp_transport", False):
                                reset_warm = getattr(self.agy, "reset_warm_session", None)
                                if callable(reset_warm):
                                    reset_warm(run_key)
                        elif has_usage:
                            if (
                                provider == "antigravity"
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
                            room_id,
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
                            if multi_seat_goal and resp_text.strip():
                                final_g_status = "completed"
                            else:
                                raise TurnExecutionError(t("goal.end_unobserved", run_locale), partial_text=resp_text,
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
                    self.log.update_run_seat(
                        run_id,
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
                    with res_lock:
                        results.append({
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
                        confirmed_resume_revision is not None and isinstance(exc, StaleInteractionError)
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
                    self.log.update_run_seat(run_id, handle, seat_patch)
                    try:
                        # Persist this failed/interrupted seat's checkpoint immediately at failure time
                        # instead of waiting for slow sibling peers in `finish_run()`.
                        self.log.persist_seat_partial_checkpoint(run_id, handle)
                    except Exception:
                        logger.debug("could not persist the partial checkpoint of a failed seat", exc_info=True)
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
                                        room_id=room_id,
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
                            self.log.update_run_seat(run_id, handle, {"error": err_text})
                    if is_unknown_outcome:
                        self.log.update_run_seat(run_id, handle, {"outcome_unknown": True})
                    is_timeout_exc = isinstance(exc, TimeoutError)
                    is_user_stop_exc = bool(_stop_requested()) and not is_timeout_exc
                    with res_lock:
                        results.append({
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
                    with serial_lock:
                        unstarted_seats.discard(handle)
                        pending_guidance.pop(handle, None)
                    try:
                        with control_lock:
                            heartbeat_stop.set()
                            if "hb_slot_id" in locals():
                                self._unregister_hb_slot(hb_slot_id)
                            if not hold_for_recovery:
                                to_release = [
                                    writer_fence,
                                    (session_lease["lease_key"], self._owner_id, session_lease["generation"]) if session_lease is not None else None,
                                    (seat_lease["lease_key"], self._owner_id, seat_lease["generation"]) if seat_lease is not None else None,
                                ]
                                try:
                                    self.ledger.release_leases(to_release)
                                except Exception:
                                    logger.debug("could not release the leases of a usage-limited seat", exc_info=True)
                            with self._run_lock:
                                if self._active_seats.get(run_key, {}).get("run_id") == run_id:
                                    self._active_seats.pop(run_key, None)
                                    self._notify_room_state_locked()
                    finally:
                        with self._run_lock:
                            if self._active_seats.get(run_key, {}).get("run_id") == run_id:
                                self._active_seats.pop(run_key, None)
                                self._notify_room_state_locked()
                        if seat_lock_acquired:
                            seat_lock.release()

            def execute_workflow_turn(wf, seat, packet, verifier, step):
                live_room = self.log.get_room(room_id)
                cfg = next((c for c in live_room["seat_configs"] if c["handle"] == seat and c["enabled"]), None)
                if not cfg or seat not in seat_scopes:
                    raise WorkflowError("Workflow seat is missing or disabled.")
                if cancel_ev.is_set() or seat_cancel_evs[seat].is_set():
                    raise InterruptedError("Workflow run stopped.")
                if self._compute_seat_policy_hash(room_id, seat) != dispatch_policy_hashes.get(seat):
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
                if budget.get("max_tokens") is not None or (budget.get("max_usd") is not None and cfg["provider"] != "claude"):
                    raise WorkflowError("This transport cannot enforce the requested workflow budget.")
                usd = None if budget.get("max_usd") is None else budget["max_usd"] - budget["used_usd"]
                seconds = timeout_clamped if budget.get("max_seconds") is None else min(timeout_clamped, int(budget["max_seconds"] - budget["used_seconds"]))
                if usd is not None:
                    usd = int(usd * 10000) / 10000
                if seconds < 1 or (usd is not None and usd < 0.0001):
                    raise WorkflowError("Workflow budget exhausted.")
                if not verifier and seat == wf["builder_seat"] and wf["artifacts"].get("confirmed_handover_id"):
                    policy = self.resolve_seat_access_policy(cfg["provider"], self._seat_execution_scope(live_room, cfg)[1])
                    policy["policy_hash"] = self._compute_seat_policy_hash(room_id, seat)
                    bundle = self.workflows.get_authorized_handover_bundle(
                        wf["artifacts"]["confirmed_handover_id"], live_target_policy=policy)
                    packet["confirmed_handover"] = bundle["workspace_payload"]
                instruction = ("Independently check the user's objective and criteria. Return your verdict." if verifier else
                               "Perform the current step for the user's objective. Cite workspace evidence as file:relative/path.")
                prompt = instruction + "\nReturn JSON matching " + json.dumps(schema) + "\n" + json.dumps(packet, ensure_ascii=False)
                native = None
                if wf["kind"] == "review" and step.get("name") == "review" and cfg["provider"] == "codex":
                    proposed = parse_slash_command(step["title"])
                    if proposed and proposed.name == "review" and proposed.action != "invalid":
                        native = proposed
                elif (not verifier and cfg["provider"] == "antigravity"
                      and wf["kind"] in ("teamwork", "swarm", "learn") and step.get("name") == wf["kind"]):
                    proposed = parse_slash_command(step["title"])
                    if proposed and proposed.name == wf["kind"] and proposed.action != "invalid":
                        native = proposed
                before = len(results)
                deadline = threading.Timer(seconds, self.stop_room_run, args=(room_id,), kwargs={"run_id": run_id})
                deadline.daemon = True
                deadline.start()
                try:
                    _run_seat(cfg, workflow_prompt=None if (native and cfg["provider"] == "antigravity") else prompt,
                              workflow_schema=None if native else schema,
                              parsed_slash=native, slash_payload=native.to_dict() if native else None,
                              verifier=verifier, timeout_clamped=seconds, workflow_usd=usd)
                finally:
                    deadline.cancel()
                latest = results[-1] if len(results) > before else {}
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
                        and cfg["provider"] not in ("codex", "claude")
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

            def _finalize_run_record(
                *,
                workflow_status: str = "",
                workflow_error: Optional[str] = None,
            ) -> Dict[str, Any]:
                local_dissent: Dict[str, Any] = {"detected": False, "notes": []}
                try:
                    with res_lock:
                        snap_results = list(results)
                    local_dissent = detect_dissent(snap_results, locale=run_locale)
                    run_status = self.log._summarize_seat_states_status(snap_results)
                    if workflow_status == "cancelled":
                        run_status = "cancelled"
                    elif (
                        workflow_error is not None
                        or workflow_status in ("rejected", "failed", "paused")
                        or (workflow_status and any(not r.get("ok") for r in snap_results))
                    ):
                        run_status = "error"
                    self.log.finish_run(run_id, status=run_status, dissent=local_dissent)
                    if run_request:
                        any_unknown = any(r.get("outcome_unknown") for r in snap_results)
                        req_stat = (
                            "outcome_unknown"
                            if any_unknown
                            else ("completed" if run_status == "completed" else "failed")
                        )
                        try:
                            self.ledger.update_request(
                                run_request,
                                scope_room_id=request_scope,
                                status=req_stat,
                                run_id=run_id,
                                result={
                                    "room_id": room_id,
                                    "run_id": run_id,
                                    "round_id": round_id,
                                    "goal_id": active_goal_id,
                                    "status": run_status,
                                    **({"error": workflow_error} if workflow_error else {}),
                                },
                            )
                        except Exception:
                            logger.debug("could not record the final request status of the run", exc_info=True)
                finally:
                    if deadline_timer is not None:
                        deadline_timer.cancel()
                    with self._run_lock:
                        evs = self._room_cancel_events.get(room_id)
                        if evs and cancel_ev in evs:
                            evs.remove(cancel_ev)
                        if evs is not None and not evs:
                            self._room_cancel_events.pop(room_id, None)
                        self._inflight_runs.pop(run_id, None)
                        self._run_events.pop(run_id, None)
                        self._cancelled_runs.discard(run_id)
                        self._notify_room_state_locked()
                        if ap_session is not None:
                            rids_set = ap_session.get("run_ids")
                            if isinstance(rids_set, set):
                                rids_set.discard(run_id)
                                if ap_session.get("run_id") == run_id:
                                    ap_session["run_id"] = next(iter(rids_set), "")
                    if _results_sink is not None:
                        with res_lock:
                            _results_sink.extend(results)
                    if _rolling_detach is not None:
                        done_ev.set()
                return local_dissent

            def _submit_rolling_wave(detach_ctx: Dict[str, Any]) -> Dict[str, Any]:
                wave_obj: Dict[str, Any] = {
                    "run_id": run_id,
                    "round_num": _autopilot_round,
                    "remaining": len(targets),
                    "finalized": False,
                    "finalize_fn": _finalize_run_record,
                    "futures": [],
                }
                state_cond = detach_ctx["cond"]
                active_seat_waves = detach_ctx["active_seat_waves"]
                completed_queue = detach_ctx["completed_queue"]
                waves_to_finalize = detach_ctx["waves_to_finalize"]
                booked_seats: Set[str] = set()

                def _book_seat_completion(seat_h: str, seat_res: Dict[str, Any]) -> None:
                    """Hand a finished seat to the coordinator: exactly once per seat of this wave."""
                    with state_cond:
                        if seat_h in booked_seats:
                            logger.warning("rolling wave %s: seat @%s completed twice; second result ignored",
                                         run_id, seat_h)
                            return
                        booked_seats.add(seat_h)
                        completed_queue.append((seat_h, seat_res, run_id, _autopilot_round))
                        if active_seat_waves.get(seat_h) == run_id:
                            active_seat_waves.pop(seat_h, None)
                        wave_obj["remaining"] = max(0, int(wave_obj["remaining"]) - 1)
                        if wave_obj["remaining"] == 0 and not wave_obj["finalized"]:
                            waves_to_finalize.append(wave_obj)
                        state_cond.notify_all()

                def _book_dropped_seat(cfg_item: Dict[str, Any]) -> None:
                    """Complete a seat whose future was cancelled before it started.

                    Only `close()` cancels queued pool work (`shutdown(cancel_futures=True)`), so the seat
                    never reached its provider: it ends `interrupted`, like a seat reaped after a restart.
                    Without this the seat would stay in `active_seat_waves` and its coordinator would
                    wait for it forever, blocking interpreter exit.
                    """
                    seat_h = cfg_item["handle"]
                    err_text = t("error.interrupted_shutdown", run_locale)
                    seat_res = {"handle": seat_h, "ok": False, "status": "interrupted", "error": err_text, "text": ""}
                    try:
                        with serial_lock:
                            unstarted_seats.discard(seat_h)
                            pending_guidance.pop(seat_h, None)
                        dropped_attempt = seat_attempts.get(seat_h)
                        if dropped_attempt:
                            self.ledger.finish_unstarted_attempt(
                                dropped_attempt["attempt_id"], run_id=run_id, cancelled=False,
                                resume=bool(parsed_slash and parsed_slash.action == "resume"),
                            )
                        self.log.update_run_seat(run_id, seat_h, {
                            "status": "interrupted", "error": err_text, "activity": "", "queued_note_mode": "",
                            "duration_ms": 0})
                    except Exception:
                        logger.warning("could not persist dropped rolling-wave seat @%s of run %s", seat_h, run_id,
                                     exc_info=True)
                    finally:
                        with res_lock:
                            results.append(seat_res)
                        _book_seat_completion(seat_h, seat_res)

                def _on_wave_future_done(fut: Any, cfg_item: Dict[str, Any]) -> None:
                    try:
                        if fut.cancelled():
                            _book_dropped_seat(cfg_item)
                    finally:
                        self._release_wave_futures(room_id)

                def _run_seat_rolling(cfg_item: Dict[str, Any]) -> None:
                    seat_h = cfg_item["handle"]
                    seat_res: Optional[Dict[str, Any]] = None
                    try:
                        _run_seat(cfg_item)
                        with res_lock:
                            for r_it in reversed(results):
                                if r_it.get("handle") == seat_h:
                                    seat_res = r_it
                                    break
                    except Exception as exc:
                        logger.warning("rolling-wave seat crashed outside its provider handler", exc_info=True)
                        message = redact_text(str(exc))
                        try:
                            self.log.update_run_seat(
                                run_id,
                                seat_h,
                                {"status": "error", "error": message, "activity": "", "outcome_unknown": True},
                            )
                        except Exception:
                            logger.warning("could not persist the error of a crashed rolling-wave seat", exc_info=True)
                        seat_res = {
                            "handle": seat_h,
                            "ok": False,
                            "status": "error",
                            "error": message,
                            "text": "",
                            "outcome_unknown": True,
                        }
                        with res_lock:
                            results[:] = [r for r in results if r.get("handle") != seat_h]
                            results.append(seat_res)
                    if seat_res is None:
                        seat_res = {
                            "handle": seat_h,
                            "ok": False,
                            "status": "error",
                            "error": "Seat finished without result.",
                            "text": "",
                            "outcome_unknown": True,
                        }
                        with res_lock:
                            results.append(seat_res)
                    _book_seat_completion(seat_h, seat_res)

                # Register wave & seat ownership BEFORE submitting futures so ultra-fast turns
                # and partial submit failures can never race `on_seat_done` or leak `run_id`.
                all_waves_list = detach_ctx.get("all_waves")
                if isinstance(all_waves_list, list):
                    all_waves_list.append(wave_obj)
                detach_ctx["wave_out"] = wave_obj
                if not self._admit_wave_futures(room_id, len(targets)):
                    # The room is being deleted: start no seat of this wave. Its seats complete as cancelled
                    # through the regular completion path, so the coordinator ends as on a user stop while
                    # the fenced room still exists (the deletion waits for the coordinator).
                    refused_msg = t("dispatch.app.room_deleting", run_locale, room=room_id)
                    refused: List[Dict[str, Any]] = []
                    for c_item in targets:
                        self.log.update_run_seat(
                            run_id, c_item["handle"], {"status": "cancelled", "error": refused_msg, "activity": ""})
                        refused.append({"handle": c_item["handle"], "ok": False, "status": "cancelled",
                                        "error": refused_msg, "text": ""})
                    with res_lock:
                        results.extend(refused)
                    with state_cond:
                        for res_it in refused:
                            completed_queue.append((res_it["handle"], res_it, run_id, _autopilot_round))
                        wave_obj["remaining"] = 0
                        waves_to_finalize.append(wave_obj)
                        state_cond.notify_all()
                    return wave_obj
                with state_cond:
                    for c_item in targets:
                        active_seat_waves[c_item["handle"]] = run_id
                submitted_count = 0
                try:
                    for c_item in targets:
                        fut = self._pool.submit(_run_seat_rolling, c_item)
                        submitted_count += 1
                        # Runs whether the seat ran, raised or was dropped from the queue by `close()`.
                        fut.add_done_callback(lambda done, item=c_item: _on_wave_future_done(done, item))
                        wave_obj["futures"].append(fut)
                except Exception as submit_exc:
                    self._release_wave_futures(room_id, len(targets) - submitted_count)
                    err_msg = redact_text(str(submit_exc))
                    for c_item in targets[submitted_count:]:
                        uh = c_item["handle"]
                        try:
                            self.log.update_run_seat(
                                run_id,
                                uh,
                                {"status": "error", "error": err_msg, "activity": "", "outcome_unknown": True},
                            )
                        except Exception:
                            logger.warning("could not persist the error of a rolling-wave seat that was never submitted", exc_info=True)
                        with res_lock:
                            results.append({
                                "handle": uh,
                                "ok": False,
                                "status": "error",
                                "error": err_msg,
                                "text": "",
                                "outcome_unknown": True,
                            })
                    with state_cond:
                        for c_item in targets[submitted_count:]:
                            if active_seat_waves.get(c_item["handle"]) == run_id:
                                active_seat_waves.pop(c_item["handle"], None)
                        wave_obj["remaining"] = max(0, wave_obj["remaining"] - (len(targets) - submitted_count))
                        if submitted_count == 0:
                            wave_obj["finalized"] = True
                        elif wave_obj["remaining"] == 0 and not wave_obj["finalized"]:
                            waves_to_finalize.append(wave_obj)
                        state_cond.notify_all()
                    if submitted_count == 0:
                        _finalize_run_record()
                    raise
                return wave_obj

            if _rolling_detach is not None and not serial_chat:
                _submit_rolling_wave(_rolling_detach)
                return

            rolling_autopilot = bool(
                autopilot_active
                and _autopilot_round == 1
                and not serial_chat
                and not active_workflow_id
                and len(targets) >= 2
            )

            dissent: Dict[str, Any] = {"detected": False, "notes": []}
            try:
                ap_prev_anchors: Dict[str, Dict[str, Any]] = {}
                ap_artifact_fps: Dict[str, Any] = {}
                ap_round_started_ns = time.time_ns()
                if autopilot_active and _autopilot_round == 1 and effective_auto_mode == "complete":
                    init_ws_paths = sorted({
                        str(seat_scopes[c["handle"]][0] or workspace)
                        for c in targets
                        if str(seat_scopes[c["handle"]][0] or workspace)
                    })
                    for ws_p in init_ws_paths:
                        try:
                            ap_prev_anchors[ws_p] = capture_workspace_anchor(ws_p)
                        except Exception:
                            logger.warning("autopilot: initial workspace anchor capture failed", exc_info=True)

                if rolling_autopilot:
                    state_cond = threading.Condition()
                    active_seat_waves: Dict[str, str] = {}
                    completed_queue: List[tuple[str, Dict[str, Any], str, int]] = []
                    waves_to_finalize: List[Dict[str, Any]] = []
                    all_waves: List[Dict[str, Any]] = []

                    def _wake_coord() -> None:
                        with state_cond:
                            state_cond.notify_all()

                    if ap_session is not None:
                        with self._run_lock:
                            ap_session["wakeup_cb"] = _wake_coord
                            ap_session["rolling_multi_writer"] = bool(len(writers) > 1 and not strict_serial)

                    detach_ctx: Dict[str, Any] = {
                        "cond": state_cond,
                        "active_seat_waves": active_seat_waves,
                        "completed_queue": completed_queue,
                        "waves_to_finalize": waves_to_finalize,
                        "all_waves": all_waves,
                    }

                    def _finalize_ready_waves() -> None:
                        while True:
                            with state_cond:
                                if not waves_to_finalize:
                                    return
                                wave = waves_to_finalize.pop(0)
                                if wave.get("finalized"):
                                    continue
                                wave["finalized"] = True
                            try:
                                wave["finalize_fn"]()
                            except Exception:
                                logger.warning("rolling wave finalization failed", exc_info=True)

                    def _measure_workspace_progress(batch_results: Sequence[Dict[str, Any]], live_rm: Optional[Dict[str, Any]], cur_r: int, participants: Sequence[str], hint_flag: List[bool]) -> tuple[bool, bool, bool]:
                        ws_ch = False
                        ws_cap = False
                        art_ch = False
                        if effective_auto_mode != "complete":
                            return ws_ch, ws_cap, art_ch
                        live_seat_map = {c["handle"]: c for c in ((live_rm or {}).get("seat_configs") or [])}
                        active_ws_paths: Set[str] = set(ap_prev_anchors.keys())
                        for h in participants:
                            cfg_h = live_seat_map.get(h)
                            if cfg_h is not None and live_rm is not None:
                                try:
                                    p_ws = str(self._seat_execution_scope(live_rm, cfg_h)[0] or workspace)
                                    if p_ws:
                                        active_ws_paths.add(p_ws)
                                except Exception:
                                    logger.warning("autopilot: could not resolve a participant workspace for progress tracking", exc_info=True)
                        if not active_ws_paths and workspace:
                            active_ws_paths.add(workspace)
                        for ws_p in sorted(active_ws_paths):
                            try:
                                prev_a = ap_prev_anchors.get(ws_p)
                                cur_a = capture_workspace_anchor(ws_p, prior_anchor=prev_a)
                                if prev_a is not None:
                                    cmp_res = compare_anchors(prev_a, cur_a)
                                    if cmp_res.get("changed"):
                                        ws_ch = True
                                    if cmp_res.get("scan_cap_hit"):
                                        ws_cap = True
                                elif cur_a.get("scan_cap_hit"):
                                    ws_cap = True
                                ap_prev_anchors[ws_p] = cur_a
                            except Exception:
                                logger.warning("autopilot: workspace progress measurement failed", exc_info=True)
                        round_refs: List[str] = []
                        for res_item in batch_results:
                            ev_obj = res_item.get("event") if isinstance(res_item.get("event"), dict) else {}
                            ev_meta = ev_obj.get("metadata") if isinstance(ev_obj.get("metadata"), dict) else {}
                            frefs = ev_meta.get("file_refs")
                            if isinstance(frefs, list):
                                round_refs.extend(str(p) for p in frefs if p)
                        if round_refs:
                            try:
                                extra_roots = [str(p) for p in ((live_rm or {}).get("extra_dirs") or ()) if p]
                                allowed_roots = sorted(active_ws_paths | set(extra_roots))
                                cur_art_fps = capture_artifact_fingerprint(
                                    round_refs,
                                    workspace_root=workspace,
                                    allowed_roots=allowed_roots,
                                )
                                if detect_artifact_progress(
                                    ap_artifact_fps,
                                    cur_art_fps,
                                    round_started_ns=ap_round_started_ns,
                                ):
                                    art_ch = True
                                ap_artifact_fps.update(cur_art_fps)
                                if not ws_ch and not art_ch and not hint_flag[0]:
                                    ext_dirs = detect_external_artifact_dirs(
                                        round_refs,
                                        workspace_root=workspace,
                                        allowed_roots=allowed_roots,
                                    )
                                    if ext_dirs:
                                        hint_flag[0] = True
                                        try:
                                            self.log.append_event(
                                                room_id,
                                                author_seat="user",
                                                kind="system_note",
                                                content=t(
                                                    "autopilot.hint.external_artifacts",
                                                    run_locale,
                                                    dirs=", ".join(ext_dirs),
                                                    first=ext_dirs[0],
                                                ),
                                                metadata={
                                                    "external_artifacts_hint": True,
                                                    "external_dirs": ext_dirs,
                                                    "auto_mode": effective_auto_mode,
                                                    "round": cur_r,
                                                },
                                            )
                                        except Exception:
                                            logger.debug("autopilot: could not record the external-artifacts hint", exc_info=True)
                            except Exception:
                                logger.warning("autopilot: artifact progress measurement failed", exc_info=True)
                        return ws_ch, ws_cap, art_ch

                    def _emit_terminal_note(dec: Dict[str, Any], cur_r: int, ws_cap: bool) -> None:
                        if not dec.get("reason_text"):
                            return
                        try:
                            self.log.append_event(
                                room_id,
                                author_seat="user",
                                kind="system_note",
                                content=dec["reason_text"],
                                metadata={
                                    "autopilot": True,
                                    "autopilot_event": dec["action"],
                                    "reason_code": dec["reason_code"],
                                    "auto_mode": effective_auto_mode,
                                    "round": cur_r,
                                    "workspace_scan_capped": ws_cap,
                                    "resumable": dec["action"] == "stop_andon"
                                    and dec["reason_code"] not in ("auto_off", "need_human"),
                                },
                            )
                        except Exception:
                            logger.debug("autopilot: could not record the terminal note", exc_info=True)

                    ap_participants = [c["handle"] for c in targets]
                    ap_room_enabled = list(all_enabled_handles)
                    cur_round = 1
                    cur_phase = mode
                    done_seats: Set[str] = set()
                    no_progress_streak = 0
                    stance_key = ""
                    progress_sig = ""
                    seen_progress_sigs: Set[str] = set()
                    external_hint_flag = [False]
                    final_run_id = run_id
                    pending_wakes: List[str] = []
                    pending_discuss = False
                    pending_handoff_notes: Dict[str, List[str]] = {}
                    rolled_past_turns: Set[tuple[str, str]] = set()
                    pending_sync_sources: Dict[str, List[str]] = {}
                    wave_had_ok: Dict[str, bool] = {}
                    pending_terminal: Optional[Dict[str, Any]] = None
                    pending_terminal_ws_cap = False
                    deferred_ws_changed = False
                    deferred_artifact_changed = False
                    deferred_ws_scan_capped = False
                    last_wait_key: tuple[str, ...] = ()
                    grace_s = self._resolve_rolling_grace_s()

                    try:
                        _submit_rolling_wave(detach_ctx)
                        while True:
                            _finalize_ready_waves()
                            is_draining = bool(
                                getattr(getattr(self, "scheduler", None), "admission", None)
                                and self.scheduler.admission.is_draining()
                            )
                            user_stopped = bool(
                                cancel_ev.is_set()
                                or (ap_cancel_ev is not None and ap_cancel_ev.is_set())
                                or self._closed
                                or is_draining
                            )
                            superseded = bool(
                                not user_stopped
                                and ap_superseded_ev is not None
                                and ap_superseded_ev.is_set()
                            )

                            with state_cond:
                                if pending_terminal is not None or user_stopped or superseded:
                                    if active_seat_waves or waves_to_finalize:
                                        state_cond.wait(timeout=0.2)
                                        continue
                                    drained = list(completed_queue)
                                    completed_queue.clear()
                                    if any(
                                        (r.get("status") == "cancelled") or bool(r.get("user_stopped"))
                                        for _, r, _, _ in drained
                                    ):
                                        user_stopped = True
                                        superseded = False
                                    ap_summary["rounds"] = cur_round
                                    ap_summary["final_run_id"] = final_run_id
                                    if superseded:
                                        ap_summary["stop_reason"] = "superseded"
                                        break
                                    if user_stopped:
                                        term_to_emit = explicit_stop_decision(
                                            shutting_down=self._shutting_down(), locale=run_locale)
                                        ap_summary["stop_reason"] = term_to_emit["reason_code"]
                                        ws_cap_emit = False
                                    else:
                                        assert pending_terminal is not None
                                        ap_summary["stop_reason"] = pending_terminal["reason_code"]
                                        term_to_emit = pending_terminal
                                        ws_cap_emit = pending_terminal_ws_cap
                                    # Emit outside state_cond right after break below.
                                else:
                                    term_to_emit = None
                                    if not completed_queue:
                                        if not active_seat_waves and not waves_to_finalize:
                                            ap_summary["rounds"] = cur_round
                                            ap_summary["final_run_id"] = final_run_id
                                            break
                                        state_cond.wait(timeout=0.2)
                                        continue
                                    if active_seat_waves and grace_s > 0.0:
                                        coalesce_end = time.monotonic() + grace_s
                                        while active_seat_waves:
                                            rem = coalesce_end - time.monotonic()
                                            if rem <= 0.0:
                                                break
                                            if (
                                                cancel_ev.is_set()
                                                or (ap_cancel_ev is not None and ap_cancel_ev.is_set())
                                                or (ap_superseded_ev is not None and ap_superseded_ev.is_set())
                                                or self._closed
                                            ):
                                                break
                                            state_cond.wait(timeout=min(rem, 0.2))
                                    batch = list(completed_queue)
                                    completed_queue.clear()
                                    inflight_turns = dict(active_seat_waves)
                                    inflight_now = list(inflight_turns.keys())

                            if term_to_emit is not None:
                                _finalize_ready_waves()
                                _emit_terminal_note(term_to_emit, cur_round, ws_cap_emit)
                                break

                            _finalize_ready_waves()
                            live_room = self.log.get_room(room_id)
                            # Honor mid-run `auto_mode="off"` before emitting rolling `waiting_inflight` or extra waves.
                            is_draining_early = bool(
                                getattr(getattr(self, "scheduler", None), "admission", None)
                                and self.scheduler.admission.is_draining()
                            )
                            explicit_stop_early = bool(
                                live_room is None
                                or cancel_ev.is_set()
                                or (ap_cancel_ev is not None and ap_cancel_ev.is_set())
                                or self._closed
                                or is_draining_early
                            )
                            auto_off_early = bool(
                                not explicit_stop_early
                                and live_room is not None
                                and auto_mode is None
                                and normalize_auto_mode(live_room.get("auto_mode")) == "off"
                            )
                            if live_room is None or auto_off_early:
                                early_stop_code = (
                                    "auto_off" if auto_off_early
                                    else explicit_stop_decision(shutting_down=self._shutting_down())["reason_code"]
                                )
                                with state_cond:
                                    still_running = bool(active_seat_waves or waves_to_finalize)
                                if still_running:
                                    pending_terminal = {
                                        "action": "stop_done" if auto_off_early else "stop_andon",
                                        "reason_code": early_stop_code,
                                        "reason_text": "",
                                    }
                                    pending_terminal_ws_cap = False
                                    continue
                                ap_summary["rounds"] = cur_round
                                ap_summary["stop_reason"] = early_stop_code
                                ap_summary["final_run_id"] = final_run_id
                                break

                            live_enabled_now = [c["handle"] for c in live_room["seat_configs"] if c.get("enabled")]
                            if live_enabled_now:
                                ap_room_enabled = live_enabled_now
                                ap_participants = [h for h in ap_participants if h in live_enabled_now]

                            late_arrivals_now: List[str] = []
                            batch_wave_rids: Set[str] = set()
                            for seat_h, seat_res, w_rid, _w_r in batch:
                                batch_wave_rids.add(w_rid)
                                if seat_res.get("ok"):
                                    wave_had_ok[w_rid] = True
                                    sig_b = parse_seat_signal(
                                        str(seat_res.get("text") or ""),
                                        handle=seat_h,
                                        enabled_handles=ap_room_enabled,
                                        mode=cur_phase,
                                        ok=True,
                                    )
                                    if (
                                        sig_b.get("status") == "handoff"
                                        or (sig_b.get("status") == "done" and sig_b.get("explicit"))
                                    ) and sig_b.get("reason"):
                                        for tgt_h in sig_b.get("to") or ():
                                            if tgt_h in inflight_turns:
                                                hlst = pending_handoff_notes.setdefault(tgt_h, [])
                                                note_s = f"@{seat_h}: {sig_b['reason']}"[:160]
                                                if note_s not in hlst:
                                                    hlst.append(note_s)
                                if (seat_h, w_rid) in rolled_past_turns:
                                    rolled_past_turns.discard((seat_h, w_rid))
                                    if seat_res.get("ok"):
                                        if seat_h not in late_arrivals_now:
                                            late_arrivals_now.append(seat_h)
                                        for peer_h in ap_participants:
                                            if peer_h != seat_h:
                                                lst = pending_sync_sources.setdefault(peer_h, [])
                                                if seat_h not in lst:
                                                    lst.append(seat_h)

                            cur_results = [r for _, r, _, _ in batch]
                            cur_dissent = detect_dissent(cur_results, locale=run_locale)
                            ws_changed, ws_scan_capped, artifact_changed = _measure_workspace_progress(
                                cur_results, live_room, cur_round, ap_participants, external_hint_flag
                            )
                            ws_changed = bool(ws_changed or deferred_ws_changed)
                            ws_scan_capped = bool(ws_scan_capped or deferred_ws_scan_capped)
                            artifact_changed = bool(artifact_changed or deferred_artifact_changed)

                            is_draining = bool(
                                getattr(getattr(self, "scheduler", None), "admission", None)
                                and self.scheduler.admission.is_draining()
                            )
                            user_stopped = bool(
                                cancel_ev.is_set()
                                or (ap_cancel_ev is not None and ap_cancel_ev.is_set())
                                or self._closed
                                or is_draining
                            )
                            if not user_stopped and ap_superseded_ev is not None and ap_superseded_ev.is_set():
                                if inflight_now:
                                    continue
                                ap_summary["rounds"] = cur_round
                                ap_summary["stop_reason"] = "superseded"
                                ap_summary["final_run_id"] = final_run_id
                                break

                            sync_peers_now = [p for p in ap_participants if pending_sync_sources.get(p)]
                            sync_sources_now: List[str] = list(late_arrivals_now)
                            for p in sync_peers_now:
                                for src in pending_sync_sources.get(p) or ():
                                    if src not in sync_sources_now:
                                        sync_sources_now.append(src)
                            allow_partial_retry = any(wave_had_ok.get(wr, False) for wr in batch_wave_rids)

                            prev_no_progress_streak = no_progress_streak
                            prev_stance_key_snap = stance_key
                            decision = evaluate_autopilot_round(
                                auto_mode=effective_auto_mode,
                                round_num=cur_round,
                                max_rounds=ap_max_rounds,
                                results=cur_results,
                                enabled_handles=ap_participants,
                                room_enabled_handles=ap_room_enabled,
                                done_seats=done_seats,
                                dissent=cur_dissent,
                                workspace_changed=ws_changed,
                                no_progress_streak=no_progress_streak,
                                prev_stance_key=stance_key,
                                phase=cur_phase,
                                user_cancelled=user_stopped,
                                shutting_down=self._shutting_down(),
                                locale=run_locale,
                                workspace_scan_capped=ws_scan_capped,
                                artifact_changed=artifact_changed,
                                prev_progress_sig=progress_sig,
                                seen_progress_sigs=seen_progress_sigs,
                                in_flight_handles=inflight_now,
                                pending_wakes=pending_wakes,
                                late_result_handles=sync_sources_now,
                                pending_sync_peers=sync_peers_now,
                                pending_discuss=pending_discuss,
                                allow_partial_failure_retry=allow_partial_retry,
                            )
                            done_seats = decision["done_seats"]
                            no_progress_streak = decision["no_progress_streak"]
                            stance_key = decision["stance_key"]
                            pending_wakes = list(decision.get("pending_wakes") or ())
                            pending_discuss = bool(decision.get("pending_discuss", False))
                            next_sig = str(decision.get("progress_sig") or "")
                            if no_progress_streak == 0:
                                seen_progress_sigs.clear()
                            if next_sig:
                                progress_sig = next_sig
                                seen_progress_sigs.add(next_sig)

                            if decision["action"] == "wait_inflight":
                                deferred_ws_changed = ws_changed
                                deferred_artifact_changed = artifact_changed
                                deferred_ws_scan_capped = ws_scan_capped
                                wait_key = tuple(sorted(inflight_now))
                                if wait_key and wait_key != last_wait_key and decision.get("reason_text"):
                                    last_wait_key = wait_key
                                    try:
                                        self.log.append_event(
                                            room_id,
                                            author_seat="user",
                                            kind="system_note",
                                            content=decision["reason_text"],
                                            metadata={
                                                "autopilot": True,
                                                "autopilot_event": "wait_inflight",
                                                "reason_code": "waiting_inflight",
                                                "in_flight": list(inflight_now),
                                                "auto_mode": effective_auto_mode,
                                                "round": cur_round,
                                            },
                                        )
                                    except Exception:
                                        logger.debug("autopilot: could not record the coordinator note", exc_info=True)
                                continue

                            if decision["action"] in ("stop_done", "stop_andon"):
                                with state_cond:
                                    still_running = bool(active_seat_waves or waves_to_finalize)
                                if still_running:
                                    pending_terminal = decision
                                    pending_terminal_ws_cap = ws_scan_capped
                                    continue
                                ap_summary["rounds"] = cur_round
                                ap_summary["stop_reason"] = decision["reason_code"]
                                ap_summary["final_run_id"] = final_run_id
                                _emit_terminal_note(decision, cur_round, ws_scan_capped)
                                break

                            live_room = self.log.get_room(room_id)
                            is_draining = bool(
                                getattr(getattr(self, "scheduler", None), "admission", None)
                                and self.scheduler.admission.is_draining()
                            )
                            explicit_stop_now = bool(
                                live_room is None
                                or self._closed
                                or is_draining
                                or cancel_ev.is_set()
                                or (ap_cancel_ev is not None and ap_cancel_ev.is_set())
                            )
                            auto_off_now = bool(
                                not explicit_stop_now
                                and live_room is not None
                                and auto_mode is None
                                and normalize_auto_mode(live_room.get("auto_mode")) == "off"
                            )
                            if explicit_stop_now or auto_off_now:
                                now_stop_code = (
                                    "auto_off" if auto_off_now
                                    else explicit_stop_decision(shutting_down=self._shutting_down())["reason_code"]
                                )
                                with state_cond:
                                    still_running = bool(active_seat_waves or waves_to_finalize)
                                if still_running:
                                    pending_terminal = {
                                        "action": "stop_done" if auto_off_now else "stop_andon",
                                        "reason_code": now_stop_code,
                                        "reason_text": "",
                                    }
                                    continue
                                ap_summary["rounds"] = cur_round
                                ap_summary["stop_reason"] = now_stop_code
                                ap_summary["final_run_id"] = final_run_id
                                break
                            if ap_superseded_ev is not None and ap_superseded_ev.is_set():
                                with state_cond:
                                    still_running = bool(active_seat_waves or waves_to_finalize)
                                if still_running:
                                    continue
                                ap_summary["rounds"] = cur_round
                                ap_summary["stop_reason"] = "superseded"
                                ap_summary["final_run_id"] = final_run_id
                                break

                            # Eliminate TOCTOU: if a background seat completed while we evaluated this batch,
                            # re-evaluate with the newly arrived result before launching a stale partial wave.
                            with state_cond:
                                live_inflight = dict(active_seat_waves)
                                newly_arrived = bool(completed_queue) or (set(live_inflight.keys()) != set(inflight_turns.keys()))
                            if newly_arrived:
                                no_progress_streak = min(prev_no_progress_streak, no_progress_streak)
                                stance_key = prev_stance_key_snap
                                deferred_ws_changed = ws_changed
                                deferred_artifact_changed = artifact_changed
                                deferred_ws_scan_capped = ws_scan_capped
                                if decision["next_mode"] == "discuss":
                                    pending_discuss = True
                                elif decision["reason_code"] in ("peer_handoff", "rolling_handoff"):
                                    for h in decision["next_targets"]:
                                        if h not in pending_wakes:
                                            pending_wakes.append(h)
                                continue

                            # If user toggled `serial_writers` ON mid-session, disable rolling sharing & drain in-flight first.
                            live_serial_now = bool(live_room.get("serial_writers", False))
                            if live_serial_now and ap_session is not None:
                                with self._run_lock:
                                    ap_session["rolling_multi_writer"] = False
                            if live_serial_now and live_inflight:
                                no_progress_streak = min(prev_no_progress_streak, no_progress_streak)
                                stance_key = prev_stance_key_snap
                                deferred_ws_changed = ws_changed
                                deferred_artifact_changed = artifact_changed
                                deferred_ws_scan_capped = ws_scan_capped
                                if decision["next_mode"] == "discuss":
                                    pending_discuss = True
                                else:
                                    for h in decision["next_targets"]:
                                        if h not in pending_wakes:
                                            pending_wakes.append(h)
                                continue

                            live_enabled = [c["handle"] for c in live_room["seat_configs"] if c.get("enabled")]
                            ap_room_enabled = live_enabled or ap_room_enabled
                            next_targets = [
                                h
                                for h in decision["next_targets"]
                                if h in live_enabled and h not in live_inflight
                            ]
                            if not next_targets:
                                if live_inflight:
                                    no_progress_streak = min(prev_no_progress_streak, no_progress_streak)
                                    stance_key = prev_stance_key_snap
                                    deferred_ws_changed = ws_changed
                                    deferred_artifact_changed = artifact_changed
                                    deferred_ws_scan_capped = ws_scan_capped
                                    continue
                                ap_summary["rounds"] = cur_round
                                ap_summary["stop_reason"] = "no_targets"
                                ap_summary["final_run_id"] = final_run_id
                                break

                            ap_participants = list(dict.fromkeys(ap_participants + next_targets))
                            if ap_session is not None:
                                ap_session["participants"] = list(ap_participants)
                            if effective_auto_mode == "complete":
                                live_seat_map = {c["handle"]: c for c in live_room["seat_configs"]}
                                for h in next_targets:
                                    cfg_h = live_seat_map.get(h)
                                    if cfg_h is not None:
                                        try:
                                            p_ws = str(self._seat_execution_scope(live_room, cfg_h)[0] or workspace)
                                            if p_ws and p_ws not in ap_prev_anchors:
                                                ap_prev_anchors[p_ws] = capture_workspace_anchor(p_ws)
                                        except Exception:
                                            logger.warning("autopilot: workspace anchor capture for a rolled-in seat failed", exc_info=True)

                            # Track rolled-past long-runners ONLY when independent rolling work advances past them
                            # (never on pure `late_result_sync` waves to prevent sync ping-pong!).
                            if live_inflight and decision["reason_code"] != "late_result_sync":
                                for busy_h, busy_rid in live_inflight.items():
                                    rolled_past_turns.add((busy_h, busy_rid))

                            wave_late_sources: List[str] = []
                            wave_handoff_hints: List[str] = []
                            for h in next_targets:
                                for src in pending_sync_sources.pop(h, ()):
                                    if src not in wave_late_sources:
                                        wave_late_sources.append(src)
                                for hn in pending_handoff_notes.pop(h, ()):
                                    if hn not in wave_handoff_hints:
                                        wave_handoff_hints.append(hn)
                            last_wait_key = ()
                            next_round_id = f"rnd_{uuid.uuid4().hex[:8]}"

                            if decision["reason_text"]:
                                try:
                                    self.log.append_event(
                                        room_id,
                                        author_seat="user",
                                        kind="system_note",
                                        content=decision["reason_text"],
                                        round_id=next_round_id,
                                        target_seats=next_targets,
                                        metadata={
                                            "autopilot": True,
                                            "autopilot_event": decision["action"],
                                            "reason_code": decision["reason_code"],
                                            "round": cur_round + 1,
                                            "max_rounds": ap_max_rounds,
                                            **({"in_flight": list(live_inflight.keys())} if live_inflight else {}),
                                            **({"late_sources": list(wave_late_sources)} if wave_late_sources else {}),
                                        },
                                    )
                                except Exception:
                                    logger.debug("autopilot: could not record the rolling-wave note", exc_info=True)

                            if decision["reason_code"] == "late_result_sync":
                                next_prompt_override = (
                                    f"Autopilot Round {cur_round + 1}/{ap_max_rounds}: New background results arrived above. "
                                    "Integrate and verify all team findings."
                                )
                            elif decision["action"] == "continue_discuss":
                                next_prompt_override = (
                                    f"Autopilot Round {cur_round + 1}/{ap_max_rounds}: Resolve the open peer question, blocker, or disagreement above."
                                )
                            else:
                                next_prompt_override = (
                                    f"Autopilot Round {cur_round + 1}/{ap_max_rounds}: Continue implementing, testing, and verifying the next concrete step."
                                )
                            if wave_handoff_hints:
                                next_prompt_override += " Deferred peer handoff: " + "; ".join(wave_handoff_hints[:3])

                            ap_round_started_ns = time.time_ns()
                            deferred_ws_changed = False
                            deferred_artifact_changed = False
                            deferred_ws_scan_capped = False
                            run_wave_serial_inline = bool(
                                live_serial_now
                                and decision["next_mode"] == "chat"
                                and len(next_targets) > 1
                                and not live_inflight
                            )
                            wave_detach: Optional[Dict[str, Any]] = None if run_wave_serial_inline else dict(detach_ctx)
                            inline_sink: List[Dict[str, Any]] = []
                            try:
                                next_out = self.send_message(
                                    room_id=room_id,
                                    prompt="",
                                    mode=decision["next_mode"],
                                    explicit_targets=next_targets,
                                    timeout=timeout,
                                    wait_seconds=0,
                                    auto_mode=effective_auto_mode,
                                    _autopilot_round=cur_round + 1,
                                    _autopilot_max_rounds=ap_max_rounds,
                                    _autopilot_prompt_override=next_prompt_override,
                                    _autopilot_session=ap_session,
                                    _autopilot_in_flight=list(live_inflight.keys()),
                                    _autopilot_late_results=wave_late_sources,
                                    _rolling_detach=wave_detach,
                                    _round_id=next_round_id,
                                    _serial_writers_override=live_serial_now,
                                    _inline_execute=True,
                                    _results_sink=inline_sink,
                                )
                            except Exception as ap_exc:
                                logger.warning("autopilot: launching the next rolling wave failed", exc_info=True)
                                err_label = ", ".join(f"@{h}" for h in next_targets) + f" ({redact_text(str(ap_exc))[:140]})"
                                err_dec = (
                                    # `close()` began between the stop check above and this launch.
                                    explicit_stop_decision(shutting_down=True, locale=run_locale)
                                    if isinstance(ap_exc, OrchestratorClosedError)
                                    else {
                                        "action": "stop_andon",
                                        "reason_code": "seat_error",
                                        "reason_text": t("autopilot.stop.error", run_locale, seats=err_label),
                                    }
                                )
                                with state_cond:
                                    still_running = bool(active_seat_waves or waves_to_finalize)
                                if still_running:
                                    pending_terminal = err_dec
                                    pending_terminal_ws_cap = False
                                    continue
                                ap_summary["rounds"] = cur_round
                                ap_summary["stop_reason"] = err_dec["reason_code"]
                                ap_summary["final_run_id"] = final_run_id
                                _emit_terminal_note(err_dec, cur_round, False)
                                break

                            launched_rid = str(next_out.get("run_id") or final_run_id)
                            if run_wave_serial_inline or (wave_detach is not None and wave_detach.get("wave_out") is None):
                                with state_cond:
                                    for res_it in inline_sink:
                                        completed_queue.append(
                                            (str(res_it.get("handle") or ""), res_it, launched_rid, cur_round + 1)
                                        )
                                    state_cond.notify_all()
                            cur_round += 1
                            cur_phase = decision["next_mode"]
                            final_run_id = launched_rid
                    finally:
                        # Guarantee every submitted seat future across all waves finishes & finalizes before returning.
                        for w_item in all_waves:
                            for fut in w_item.get("futures") or ():
                                try:
                                    fut.result()
                                except Exception:
                                    logger.debug("rolling-wave seat future ended with an error or was cancelled", exc_info=True)
                        _finalize_ready_waves()
                        for w_item in all_waves:
                            if not w_item.get("finalized"):
                                w_item["finalized"] = True
                                try:
                                    w_item["finalize_fn"]()
                                except Exception:
                                    logger.warning("rolling wave finalization failed at coordinator exit", exc_info=True)
                else:
                    try:
                        workflow_status = ""
                        workflow_error = None
                        if active_workflow_id:
                            try:
                                wf = self.workflows.drive(active_workflow_id, run_id, execute_workflow_turn, verifier_seat=workflow_verifier, verify_only=workflow_verify_only)
                                workflow_status = wf["status"]
                            except Exception as exc:
                                logger.debug("workflow drive failed", exc_info=True)
                                persisted = self.workflows.get_workflow(active_workflow_id)
                                workflow_status = persisted["status"] if persisted else "failed"
                                workflow_error = redact_text(str(exc))[:600]
                                if workflow_error and workflow_status != "cancelled":
                                    try:
                                        self.log.append_event(
                                            room_id,
                                            author_seat="user",
                                            kind="system_note",
                                            content=f"[Workflow `{(persisted or {}).get('kind', 'workflow')}` · {workflow_status}] {workflow_error}",
                                            round_id=round_id,
                                            metadata={"workflow_id": active_workflow_id, "workflow_status": workflow_status, "error": workflow_error},
                                        )
                                    except Exception:
                                        logger.debug("could not record the workflow error note", exc_info=True)
                        elif serial_chat:
                            uncertain_writer = ""
                            for idx, cfg in enumerate(targets):
                                handle = cfg["handle"]
                                with serial_lock:
                                    pre_cancelled = handle in serial_cancelled_seats
                                    pending_serial_seats.discard(handle)
                                    if pre_cancelled:
                                        unstarted_seats.discard(handle)
                                    seat_queued_notes = list(pending_guidance.pop(handle, ()))
                                    if not pre_cancelled:
                                        inflight_entry["serial_current_seat"] = handle
                                if pre_cancelled:
                                    err_text = t("error.cancelled_queued", run_locale)
                                    self.log.update_run_seat(
                                        run_id, handle, {"status": "cancelled", "error": err_text, "activity": "", "queued_note_mode": "", "duration_ms": 0}
                                    )
                                    results.append({"handle": handle, "ok": False, "status": "cancelled", "error": err_text, "text": ""})
                                    continue
                                if uncertain_writer and handle in writers:
                                    with serial_lock:
                                        unstarted_seats.discard(handle)
                                        pending_guidance.pop(handle, None)
                                    message = t("worktree.writer_unconfirmed", run_locale, seat="@" + uncertain_writer)
                                    self.log.update_run_seat(run_id, handle, {"status": "error", "error": message, "activity": "", "queued_note_mode": ""})
                                    results.append({"handle": handle, "ok": False, "status": "error", "error": message, "text": ""})
                                    continue
                                if idx + 1 < len(targets):
                                    wait_msg = t("status.queued_serial_peer", run_locale, seat="@" + handle)
                                    peer_updates: List[tuple] = []
                                    with serial_lock:
                                        for waiting_cfg in targets[idx + 1:]:
                                            w_handle = waiting_cfg["handle"]
                                            if w_handle in pending_serial_seats:
                                                w_notes = len(pending_guidance.get(w_handle) or ())
                                                peer_msg = (
                                                    t("status.queued_serial_peer_noted", run_locale, seat="@" + handle, count=w_notes)
                                                    if w_notes > 0
                                                    else wait_msg
                                                )
                                                peer_updates.append((w_handle, peer_msg))
                                    for w_handle, peer_msg in peer_updates:
                                        self.log.update_run_seat(
                                            run_id,
                                            w_handle,
                                            {"activity": peer_msg, "queued_note_mode": "both"},
                                            only_if_status="queued",
                                        )
                                try:
                                    _run_seat(cfg, queued_notes=seat_queued_notes)
                                except Exception as exc:
                                    # A seat may fail outside its provider handler during lease cleanup.
                                    # Close this round without starting a second writer on an uncertain outcome.
                                    logger.warning("serial seat failed outside its provider handler", exc_info=True)
                                    message = redact_text(str(exc))
                                    self.log.update_run_seat(run_id, handle, {
                                        "status": "error", "error": message, "activity": "", "outcome_unknown": True})
                                    results[:] = [result for result in results if result["handle"] != handle]
                                    results.append({"handle": handle, "ok": False, "status": "error", "error": message,
                                                    "text": "", "outcome_unknown": True})
                                if handle in writers and results[-1].get("outcome_unknown"):
                                    uncertain_writer = handle
                        else:
                            futs = [(c["handle"], self._pool.submit(_run_seat, c)) for c in targets]
                            for fut_handle, f in futs:
                                try:
                                    f.result()
                                except Exception as exc:
                                    # Parity with the serial path: a seat that fails outside its provider
                                    # handler must surface as `error` + `outcome_unknown`, never vanish and
                                    # let the run be summarized as `completed`.
                                    logger.warning("seat @%s failed outside provider handler", fut_handle, exc_info=True)
                                    message = redact_text(str(exc))
                                    try:
                                        self.log.update_run_seat(run_id, fut_handle, {
                                            "status": "error", "error": message, "activity": "", "outcome_unknown": True})
                                    except Exception:
                                        logger.warning("could not persist failure for seat @%s", fut_handle, exc_info=True)
                                    with res_lock:
                                        results[:] = [r for r in results if r["handle"] != fut_handle]
                                        results.append({"handle": fut_handle, "ok": False, "status": "error", "error": message,
                                                        "text": "", "outcome_unknown": True})
                    finally:
                        dissent = _finalize_run_record(workflow_status=workflow_status, workflow_error=workflow_error)

                    # Autonomous multi-round continuation loop (serial/single-seat root round 1 when Autopilot is active).
                    if autopilot_active and _autopilot_round == 1:
                        ap_participants = [c["handle"] for c in targets]
                        ap_room_enabled = list(all_enabled_handles)
                        cur_round = 1
                        cur_results = list(results)
                        cur_dissent = dissent
                        cur_phase = mode
                        done_seats = set()
                        no_progress_streak = 0
                        stance_key = ""
                        progress_sig = ""
                        seen_progress_sigs = set()
                        external_hint_emitted = False
                        final_run_id = run_id

                        while True:
                            live_room = self.log.get_room(room_id)
                            ws_changed = False
                            ws_scan_capped = False
                            artifact_changed = False
                            if effective_auto_mode == "complete":
                                live_seat_map = {
                                    c["handle"]: c for c in ((live_room or {}).get("seat_configs") or [])
                                }
                                active_ws_paths = set(ap_prev_anchors.keys())
                                for h in ap_participants:
                                    cfg_h = live_seat_map.get(h)
                                    if cfg_h is not None and live_room is not None:
                                        try:
                                            p_ws = str(self._seat_execution_scope(live_room, cfg_h)[0] or workspace)
                                            if p_ws:
                                                active_ws_paths.add(p_ws)
                                        except Exception:
                                            logger.warning("autopilot: could not resolve a participant workspace for progress tracking", exc_info=True)
                                if not active_ws_paths and workspace:
                                    active_ws_paths.add(workspace)
                                for ws_p in sorted(active_ws_paths):
                                    try:
                                        prev_a = ap_prev_anchors.get(ws_p)
                                        cur_a = capture_workspace_anchor(ws_p, prior_anchor=prev_a)
                                        if prev_a is not None:
                                            cmp_res = compare_anchors(prev_a, cur_a)
                                            if cmp_res.get("changed"):
                                                ws_changed = True
                                            if cmp_res.get("scan_cap_hit"):
                                                ws_scan_capped = True
                                        elif cur_a.get("scan_cap_hit"):
                                            ws_scan_capped = True
                                        ap_prev_anchors[ws_p] = cur_a
                                    except Exception:
                                        logger.warning("autopilot: workspace progress measurement failed", exc_info=True)
                                round_refs = []
                                for res_item in cur_results:
                                    ev_obj = res_item.get("event") if isinstance(res_item.get("event"), dict) else {}
                                    ev_meta = ev_obj.get("metadata") if isinstance(ev_obj.get("metadata"), dict) else {}
                                    frefs = ev_meta.get("file_refs")
                                    if isinstance(frefs, list):
                                        round_refs.extend(str(p) for p in frefs if p)
                                if round_refs:
                                    try:
                                        extra_roots = [
                                            str(p) for p in ((live_room or {}).get("extra_dirs") or ()) if p
                                        ]
                                        allowed_roots = sorted(active_ws_paths | set(extra_roots))
                                        cur_art_fps = capture_artifact_fingerprint(
                                            round_refs,
                                            workspace_root=workspace,
                                            allowed_roots=allowed_roots,
                                        )
                                        if detect_artifact_progress(
                                            ap_artifact_fps,
                                            cur_art_fps,
                                            round_started_ns=ap_round_started_ns,
                                        ):
                                            artifact_changed = True
                                        ap_artifact_fps.update(cur_art_fps)
                                        if not ws_changed and not artifact_changed and not external_hint_emitted:
                                            ext_dirs = detect_external_artifact_dirs(
                                                round_refs,
                                                workspace_root=workspace,
                                                allowed_roots=allowed_roots,
                                            )
                                            if ext_dirs:
                                                external_hint_emitted = True
                                                try:
                                                    self.log.append_event(
                                                        room_id,
                                                        author_seat="user",
                                                        kind="system_note",
                                                        content=t(
                                                            "autopilot.hint.external_artifacts",
                                                            run_locale,
                                                            dirs=", ".join(ext_dirs),
                                                            first=ext_dirs[0],
                                                        ),
                                                        metadata={
                                                            "external_artifacts_hint": True,
                                                            "external_dirs": ext_dirs,
                                                            "auto_mode": effective_auto_mode,
                                                            "round": cur_round,
                                                        },
                                                    )
                                                except Exception:
                                                    logger.debug("autopilot: could not record the external-artifacts hint", exc_info=True)
                                    except Exception:
                                        logger.warning("autopilot: artifact progress measurement failed", exc_info=True)

                            is_draining = bool(
                                getattr(getattr(self, "scheduler", None), "admission", None)
                                and self.scheduler.admission.is_draining()
                            )
                            user_stopped = bool(
                                cancel_ev.is_set()
                                or (ap_cancel_ev is not None and ap_cancel_ev.is_set())
                                or self._closed
                                or is_draining
                            )
                            if (
                                not user_stopped
                                and ap_superseded_ev is not None
                                and ap_superseded_ev.is_set()
                            ):
                                ap_summary["rounds"] = cur_round
                                ap_summary["stop_reason"] = "superseded"
                                ap_summary["final_run_id"] = final_run_id
                                break
                            if live_room is not None:
                                live_enabled_now = [c["handle"] for c in live_room["seat_configs"] if c.get("enabled")]
                                if live_enabled_now:
                                    ap_room_enabled = live_enabled_now
                                    ap_participants = [h for h in ap_participants if h in live_enabled_now]

                            decision = evaluate_autopilot_round(
                                auto_mode=effective_auto_mode,
                                round_num=cur_round,
                                max_rounds=ap_max_rounds,
                                results=cur_results,
                                enabled_handles=ap_participants,
                                room_enabled_handles=ap_room_enabled,
                                done_seats=done_seats,
                                dissent=cur_dissent,
                                workspace_changed=ws_changed,
                                no_progress_streak=no_progress_streak,
                                prev_stance_key=stance_key,
                                phase=cur_phase,
                                user_cancelled=user_stopped,
                                shutting_down=self._shutting_down(),
                                locale=run_locale,
                                workspace_scan_capped=ws_scan_capped,
                                artifact_changed=artifact_changed,
                                prev_progress_sig=progress_sig,
                                seen_progress_sigs=seen_progress_sigs,
                            )
                            done_seats = decision["done_seats"]
                            no_progress_streak = decision["no_progress_streak"]
                            stance_key = decision["stance_key"]
                            next_sig = str(decision.get("progress_sig") or "")
                            if no_progress_streak == 0:
                                seen_progress_sigs.clear()
                            if next_sig:
                                progress_sig = next_sig
                                seen_progress_sigs.add(next_sig)

                            if decision["action"] in ("stop_done", "stop_andon"):
                                ap_summary["rounds"] = cur_round
                                ap_summary["stop_reason"] = decision["reason_code"]
                                ap_summary["final_run_id"] = final_run_id
                                if decision["reason_text"]:
                                    try:
                                        self.log.append_event(
                                            room_id,
                                            author_seat="user",
                                            kind="system_note",
                                            content=decision["reason_text"],
                                            metadata={
                                                "autopilot": True,
                                                "autopilot_event": decision["action"],
                                                "reason_code": decision["reason_code"],
                                                "auto_mode": effective_auto_mode,
                                                "round": cur_round,
                                                "workspace_scan_capped": ws_scan_capped,
                                                "resumable": decision["action"] == "stop_andon"
                                                and decision["reason_code"] not in ("auto_off", "need_human"),
                                            },
                                        )
                                    except Exception:
                                        logger.debug("autopilot: could not record the terminal note", exc_info=True)
                                break

                            live_room = self.log.get_room(room_id)
                            is_draining = bool(
                                getattr(getattr(self, "scheduler", None), "admission", None)
                                and self.scheduler.admission.is_draining()
                            )
                            if ap_superseded_ev is not None and ap_superseded_ev.is_set():
                                ap_summary["rounds"] = cur_round
                                ap_summary["stop_reason"] = "superseded"
                                ap_summary["final_run_id"] = final_run_id
                                break
                            explicit_stop_sync = bool(
                                live_room is None
                                or self._closed
                                or is_draining
                                or cancel_ev.is_set()
                                or (ap_cancel_ev is not None and ap_cancel_ev.is_set())
                            )
                            auto_off_sync = bool(
                                not explicit_stop_sync
                                and live_room is not None
                                and auto_mode is None
                                and normalize_auto_mode(live_room.get("auto_mode")) == "off"
                            )
                            if explicit_stop_sync or auto_off_sync:
                                ap_summary["rounds"] = cur_round
                                ap_summary["stop_reason"] = (
                                    "auto_off" if auto_off_sync
                                    else explicit_stop_decision(shutting_down=self._shutting_down())["reason_code"]
                                )
                                ap_summary["final_run_id"] = final_run_id
                                break

                            live_enabled = [c["handle"] for c in live_room["seat_configs"] if c.get("enabled")]
                            ap_room_enabled = live_enabled or ap_room_enabled
                            next_targets = [h for h in decision["next_targets"] if h in live_enabled]
                            if not next_targets:
                                ap_summary["rounds"] = cur_round
                                ap_summary["stop_reason"] = "no_targets"
                                ap_summary["final_run_id"] = final_run_id
                                break

                            ap_participants = list(dict.fromkeys(ap_participants + next_targets))
                            if ap_session is not None:
                                ap_session["participants"] = list(ap_participants)
                            if effective_auto_mode == "complete":
                                live_seat_map = {c["handle"]: c for c in live_room["seat_configs"]}
                                for h in next_targets:
                                    cfg_h = live_seat_map.get(h)
                                    if cfg_h is not None:
                                        try:
                                            p_ws = str(self._seat_execution_scope(live_room, cfg_h)[0] or workspace)
                                            if p_ws and p_ws not in ap_prev_anchors:
                                                ap_prev_anchors[p_ws] = capture_workspace_anchor(p_ws)
                                        except Exception:
                                            logger.warning("autopilot: workspace anchor capture for the next round failed", exc_info=True)

                            next_round_id_sync = f"rnd_{uuid.uuid4().hex[:8]}"
                            if decision["reason_text"]:
                                try:
                                    self.log.append_event(
                                        room_id,
                                        author_seat="user",
                                        kind="system_note",
                                        content=decision["reason_text"],
                                        round_id=next_round_id_sync,
                                        target_seats=next_targets,
                                        metadata={
                                            "autopilot": True,
                                            "autopilot_event": decision["action"],
                                            "reason_code": decision["reason_code"],
                                            "round": cur_round + 1,
                                            "max_rounds": ap_max_rounds,
                                        },
                                    )
                                except Exception:
                                    logger.debug("autopilot: could not record the round note", exc_info=True)

                            next_prompt_override = (
                                f"Autopilot Round {cur_round + 1}/{ap_max_rounds}: Resolve the open peer question, blocker, or disagreement above."
                                if decision["action"] == "continue_discuss"
                                else f"Autopilot Round {cur_round + 1}/{ap_max_rounds}: Continue implementing, testing, and verifying the next concrete step."
                            )
                            next_results: List[Dict[str, Any]] = []
                            ap_round_started_ns = time.time_ns()
                            try:
                                next_out = self.send_message(
                                    room_id=room_id,
                                    prompt="",
                                    mode=decision["next_mode"],
                                    explicit_targets=next_targets,
                                    timeout=timeout,
                                    wait_seconds=0,
                                    auto_mode=effective_auto_mode,
                                    _autopilot_round=cur_round + 1,
                                    _autopilot_max_rounds=ap_max_rounds,
                                    _autopilot_prompt_override=next_prompt_override,
                                    _autopilot_session=ap_session,
                                    _round_id=next_round_id_sync,
                                    _inline_execute=True,
                                    _results_sink=next_results,
                                )
                            except Exception as ap_exc:
                                logger.warning("autopilot: launching the next round failed", exc_info=True)
                                err_label = ", ".join(f"@{h}" for h in next_targets) + f" ({redact_text(str(ap_exc))[:140]})"
                                sync_err_dec = (
                                    # `close()` began between the stop check above and this launch.
                                    explicit_stop_decision(shutting_down=True, locale=run_locale)
                                    if isinstance(ap_exc, OrchestratorClosedError)
                                    else {"action": "stop_andon", "reason_code": "seat_error",
                                          "reason_text": t("autopilot.stop.error", run_locale, seats=err_label)}
                                )
                                ap_summary["rounds"] = cur_round
                                ap_summary["stop_reason"] = sync_err_dec["reason_code"]
                                ap_summary["final_run_id"] = final_run_id
                                try:
                                    self.log.append_event(
                                        room_id,
                                        author_seat="user",
                                        kind="system_note",
                                        content=sync_err_dec["reason_text"],
                                        metadata={
                                            "autopilot": True,
                                            "autopilot_event": "stop_andon",
                                            "reason_code": sync_err_dec["reason_code"],
                                            "auto_mode": effective_auto_mode,
                                            "round": cur_round,
                                            "resumable": True,
                                        },
                                    )
                                except Exception:
                                    logger.debug("autopilot: could not record the launch-failure note", exc_info=True)
                                break

                            cur_round += 1
                            cur_results = next_results
                            cur_dissent = detect_dissent(cur_results, locale=run_locale)
                            cur_phase = decision["next_mode"]
                            final_run_id = str(next_out.get("run_id") or final_run_id)
            finally:
                if ap_session is not None and _autopilot_round == 1:
                    with self._run_lock:
                        ap_list = self._autopilot_sessions.get(room_id)
                        if ap_list and ap_session in ap_list:
                            ap_list.remove(ap_session)
                        if ap_list is not None and not ap_list:
                            self._autopilot_sessions.pop(room_id, None)
                        self._notify_room_state_locked()
                done_ev.set()

        def _execute_tracked() -> None:
            # The executor (and for autopilot the coordinator loop between rounds) can write into the room
            # until it returns, also after its run record was finalized; room deletion waits for it.
            try:
                _execute()
            finally:
                self._release_room_executor(room_id)

        self._track_room_executor(room_id)
        if _inline_execute:
            _execute_tracked()
        else:
            try:
                self._coord_pool.submit(_execute_tracked)
            except Exception:
                self._release_room_executor(room_id)
                with self._run_lock:
                    if ap_session is not None and _autopilot_round == 1:
                        ap_list = self._autopilot_sessions.get(room_id)
                        if ap_list and ap_session in ap_list:
                            ap_list.remove(ap_session)
                        if ap_list is not None and not ap_list:
                            self._autopilot_sessions.pop(room_id, None)
                    evs = self._room_cancel_events.get(room_id)
                    if evs and cancel_ev in evs:
                        evs.remove(cancel_ev)
                    if evs is not None and not evs:
                        self._room_cancel_events.pop(room_id, None)
                    self._inflight_runs.pop(run_id, None)
                    self._run_events.pop(run_id, None)
                    self._notify_room_state_locked()
                done_ev.set()
                raise

        wait = max(0, min(int(wait_seconds), timeout_clamped + 10))
        if wait > 0:
            done_ev.wait(timeout=float(wait))

        final_rid = ap_summary["final_run_id"] or run_id
        return {
            "run_id": run_id,
            "round_id": round_id,
            "room_id": room_id,
            "goal_id": active_goal_id,
            **({"goal_ids": {h: g["goal_id"] for h, g in seat_goals.items()}} if len(seat_goals) > 1 else {}),
            **({"workflow_id": active_workflow_id} if active_workflow_id else {}),
            **({"autopilot": dict(ap_summary)} if autopilot_active and _autopilot_round == 1 else {}),
            "targets": [c["handle"] for c in targets],
            "question_event_id": question_ev["event_id"] if question_ev else "",
            "run": self.log.get_run(final_rid),
        }
