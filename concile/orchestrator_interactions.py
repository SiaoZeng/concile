"""Interactive approval/user-input bridge, rewind confirmation, and workflow handover resolution."""

from __future__ import annotations

import hashlib
import json
import sys
import threading
import time
from typing import Any, Dict, List, Optional

from concile.execution_ledger import LeaseConflictError, StaleInteractionError
from concile.i18n import t
from concile.redaction import normalize_seat_handle, redact_text
from concile.workspace_evidence import (
    apply_rewind_patch,
    capture_workspace_anchor,
    compare_anchors,
    rewind_patch,
)
from concile.worktree_manager import WorktreeError

class OrchestratorInteractionMixin:
    """Interactive approval/user-input bridge, rewind confirmation, and workflow handover resolution."""

    def set_interactive_approvals_enabled(self, enabled: bool) -> Dict[str, Any]:
        """Enable or fail-closed roll back interactive approval/input bridges across adapters (C.1)."""
        flag = bool(enabled)
        self._interactive_approvals_enabled = flag
        for adapter in (self.codex, self.claude, self.agy, self.opencode, self.acp, self.hermes_acp):
            setter = getattr(adapter, "set_approval_bridge_enabled", None)
            if callable(setter):
                try:
                    setter(flag)
                except Exception:
                    pass
        cancelled_ids: List[str] = []
        if not flag:
            cancelled_ids = self.ledger.cancel_interactive_interactions()
            with self._interaction_waiters_lock:
                for iid, (ev, box) in list(self._interaction_waiters.items()):
                    box["response"] = {"decision": "deny", "cancelled": True, "reason": "Interactive bridge disabled"}
                    ev.set()
        return {"enabled": flag, "cancelled_interactions": cancelled_ids}

    def _compute_seat_policy_hash(self, room_id: str, seat_handle: str, *, room=None) -> str:
        """Stable SHA-256 fingerprint of a seat's effective access policy + workspace (detects policy drift)."""
        room = self.log.get_room(room_id) if room is None else room
        if room is None:
            return ""
        handle_norm = normalize_seat_handle(seat_handle)
        cfg = next((c for c in (room.get("seat_configs") or []) if c.get("handle") == handle_norm), None)
        if cfg is None or not cfg.get("enabled"):
            return ""
        cfg_mode = str(cfg.get("access_mode") or room.get("default_access_mode") or "read-only")
        try:
            cwd, effective_mode = self._seat_execution_scope(room, cfg)
        except (ValueError, WorktreeError, OSError):
            return ""
        pol = self.resolve_seat_access_policy(str(cfg.get("provider") or ""), effective_mode)
        material = {
            "provider": str(cfg.get("provider") or ""),
            "profile": str(cfg.get("profile") or ""),
            "configured": cfg_mode,
            "plan_mode": bool(cfg.get("plan_mode")),
            "extra_dirs": sorted(room.get("extra_dirs") or []),
            "worktree_enabled": bool(room.get("worktree_enabled")),
            "policy": {key: value for key, value in pol.items() if key != "reason"},
            "effective": str(pol.get("effective_access_mode") or ""),
            "enforceable": bool(pol.get("enforceable")),
            "blocked": bool(pol.get("blocked")),
            "workspace": cwd,
            "primary_writer": room.get("primary_writer") or "",
        }
        return hashlib.sha256(json.dumps(material, sort_keys=True).encode("utf-8")).hexdigest()[:24]

    def _request_provider_interaction(
        self,
        *,
        room_id: str,
        run_id: str,
        goal_id: str,
        seat_handle: str,
        req_info: Dict[str, Any],
        dispatch_policy_hash: Optional[str] = None,
        cancel_ev: Optional[threading.Event] = None,
        seat_cancel_ev: Optional[threading.Event] = None,
        ttl_seconds: Optional[float] = None,
        journal_guard=None,
    ) -> Dict[str, Any]:
        """Persist a provider approval/user-input request and block until resolved, cancelled, or expired (P1-C1)."""
        if not self._interactive_approvals_enabled:
            return {"decision": "deny", "reason": "Interactive approval bridge is disabled."}
        kind = str(req_info.get("kind") or "approval").strip().lower()
        if kind not in ("approval", "user_input"):
            kind = "approval"
        allowed = list(req_info.get("allowed_decisions") or (["submit", "cancel"] if kind == "user_input" else ["approve", "deny", "cancel"]))
        policy_hash = self._compute_seat_policy_hash(room_id, seat_handle)
        if not policy_hash or (dispatch_policy_hash is not None and dispatch_policy_hash != policy_hash):
            return {"decision": "deny", "policy_drift": True}
        eff_ttl = max(0.05, float(ttl_seconds if ttl_seconds is not None else self._interaction_ttl_seconds))
        prov_req_id = str(req_info.get("provider_request_id") or "")
        ext_turn = str(req_info.get("turn_id") or "")
        params = req_info.get("params") if isinstance(req_info.get("params"), dict) else {}
        payload = {
            "provider": str(req_info.get("provider") or ""),
            "method": str(req_info.get("method") or ""),
            "seat_handle": seat_handle,
            "thread_id": str(req_info.get("thread_id") or ""),
            "turn_id": ext_turn,
            "params": params,
            "options": allowed,
        }
        scope = {
            "seat_handle": seat_handle,
            "provider": str(req_info.get("provider") or ""),
            "provider_request_id": prov_req_id,
            "policy_hash": policy_hash,
            "allowed_decisions": allowed,
        }
        wait_ev = threading.Event()
        wait_box: Dict[str, Any] = {}
        with self._interaction_waiters_lock:
            inter = self.ledger.create_interaction(
                room_id=room_id,
                seat_handle=seat_handle,
                kind=kind,
                payload=payload,
                scope=scope,
                run_id=run_id,
                goal_id=goal_id,
                external_turn_id=ext_turn,
                provider_request_id=prov_req_id,
                ttl_seconds=eff_ttl,
                apply_in_transaction=journal_guard,
            )
            iid = inter["interaction_id"]
            self._interaction_waiters[iid] = (wait_ev, wait_box)

        prev_goal_status = ""
        if goal_id:
            try:
                cur_g = self.ledger.get_goal(goal_id)
                if cur_g and cur_g["status"] == "active":
                    prev_goal_status = "active"
                    self.ledger.transition_goal(
                        goal_id,
                        status=("waiting_input" if kind == "user_input" else "waiting_approval"),
                    )
            except Exception:
                pass
        self.log.update_run_seat(
            run_id,
            seat_handle,
            {"activity": f"waiting for {kind} ({iid})"},
        )
        deadline = time.monotonic() + eff_ttl
        try:
            while not wait_ev.is_set():
                if not self._interactive_approvals_enabled or self._closed:
                    self.ledger.cancel_interactive_interactions(room_id=room_id)
                    return {"decision": "deny", "cancelled": True, "reason": "Interactive bridge closed"}
                if (cancel_ev is not None and cancel_ev.is_set()) or (seat_cancel_ev is not None and seat_cancel_ev.is_set()):
                    self.ledger.cancel_pending_interactions(interaction_id=iid)
                    return {"decision": "cancel", "cancelled": True, "reason": "Cancelled by Stop"}
                rem = deadline - time.monotonic()
                if rem <= 0:
                    self.ledger.expire_interaction(iid)
                    return {"decision": "deny", "expired": True, "reason": "Interaction timed out (fail-closed)"}
                wait_ev.wait(timeout=min(0.15, rem))
            resp = dict(wait_box.get("response") or {"decision": "deny"})
            # Re-verify policy hash before forwarding approval to the provider (prevents TOCTOU drift!)
            if str(resp.get("decision") or "").lower() in ("approve", "allow", "accept", "submit"):
                live_hash = self._compute_seat_policy_hash(room_id, seat_handle)
                if not live_hash or live_hash != policy_hash:
                    return {"decision": "deny", "policy_drift": True, "reason": "Seat policy changed before delivery"}
            return resp
        finally:
            with self._interaction_waiters_lock:
                self._interaction_waiters.pop(iid, None)
            if goal_id and prev_goal_status == "active":
                try:
                    cur_g = self.ledger.get_goal(goal_id)
                    if cur_g and cur_g["status"] in ("waiting_approval", "waiting_input"):
                        self.ledger.transition_goal(goal_id, status="active")
                except Exception:
                    pass

    def resolve_interaction(
        self,
        room_id: str,
        interaction_id: str,
        *,
        decision: str,
        resume_now: bool = False,
        answers: Optional[Dict[str, Any]] = None,
        text: Optional[str] = None,
        seat_handle: Optional[str] = None,
        expected_goal_revision: Optional[int] = None,
        expected_attempt_id: Optional[str] = None,
        expected_workspace_anchor_hash: Optional[str] = None,
        expected_policy_hash: Optional[str] = None,
        expected_provider_request_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Resolve a pending interaction (`reconcile_confirm`, `approval`, `user_input`, `rewind_confirm`, `handover_confirm`)."""
        inter = self.ledger.get_interaction(interaction_id)
        if inter is None:
            raise ValueError(f"Unknown interaction_id: {interaction_id}")
        if inter["room_id"] != room_id:
            raise PermissionError(f"Interaction {interaction_id!r} does not belong to room {room_id!r}.")
        if seat_handle is not None and str(inter.get("seat_handle") or "") != normalize_seat_handle(seat_handle):
            raise PermissionError(
                f"Interaction {interaction_id!r} belongs to seat @{inter.get('seat_handle')}, not @{seat_handle}."
            )
        kind = inter["kind"]
        if inter.get("status") != "pending":
            raise ValueError(f"Interaction {interaction_id!r} is already {inter.get('status')!r} (not pending).")

        clean_decision = str(decision or "").strip().lower()
        if resume_now and (kind != "reconcile_confirm" or clean_decision != "resume_from_checkpoint"):
            raise ValueError("Only a confirmed checkpoint can start a recovery run.")
        scope = inter.get("scope") or {}
        run_locale = self._effective_locale()

        # P1-C1: Interactive approvals and structured user input requests
        if kind in ("approval", "user_input"):
            if not self._interactive_approvals_enabled:
                self.ledger.cancel_interactive_interactions(room_id=room_id)
                raise RuntimeError("Interactive approval/input bridge is disabled (fail-closed).")
            bound_policy_hash = str(scope.get("policy_hash") or "")
            live_policy_hash = self._compute_seat_policy_hash(room_id, str(inter.get("seat_handle") or ""))
            if not bound_policy_hash or live_policy_hash != bound_policy_hash:
                # Policy changed after pause/resume or room edit -> fail-closed cancel & force re-check!
                with self._interaction_waiters_lock:
                    waiter = self._interaction_waiters.get(interaction_id)
                    if waiter is not None:
                        waiter[1]["response"] = {"decision": "deny", "policy_drift": True}
                        waiter[0].set()
                self.ledger.cancel_pending_interactions(interaction_id=interaction_id)
                raise StaleInteractionError(
                    "Seat permissions changed since this approval/input request was created; re-check required."
                )
            if kind == "approval" and clean_decision not in ("approve", "allow", "accept", "deny", "reject", "cancel"):
                raise ValueError(f"Unsupported approval decision: {decision!r}")
            if kind == "user_input" and clean_decision not in ("submit", "approve", "cancel", "deny"):
                raise ValueError(f"Unsupported user_input decision: {decision!r}")
            norm_dec = (
                "approve"
                if (kind == "approval" and clean_decision in ("approve", "allow", "accept"))
                else (
                    "deny"
                    if (kind == "approval" and clean_decision in ("deny", "reject"))
                    else ("submit" if (kind == "user_input" and clean_decision in ("submit", "approve")) else clean_decision)
                )
            )
            resp_payload: Dict[str, Any] = {
                "decision": norm_dec,
                "resolved_at": time.time(),
            }
            if norm_dec == "submit" and (inter.get("payload") or {}).get("method") == "item/tool/requestUserInput":
                questions = ((inter["payload"].get("params") or {}).get("questions") or [])
                ids = [q["id"] for q in questions if isinstance(q, dict) and q.get("id")]
                if not ids or len(ids) != len(set(ids)) or any(q.get("isSecret") for q in questions):
                    raise ValueError("Unsupported question schema")
                if text is not None and answers is None and len(ids) == 1:
                    answers = {ids[0]: text}
                if not isinstance(answers, dict) or set(answers) != set(ids):
                    raise ValueError("Answers must match the requested question IDs")
                normalized = {}
                for q in questions:
                    value = answers[q["id"]]
                    values = [value] if isinstance(value, str) else value.get("answers") if isinstance(value, dict) else None
                    if not isinstance(values, list) or not values or any(not isinstance(v, str) or not v.strip() for v in values):
                        raise ValueError("Expected a nonempty string answer for each question")
                    choices = [opt.get("label") for opt in q.get("options") or []]
                    if choices and not q.get("isOther") and any(v not in choices for v in values):
                        raise ValueError("Answer is outside the requested options")
                    normalized[q["id"]] = {"answers": values}
                answers = normalized
            if norm_dec == "submit" and (inter.get("payload") or {}).get("method") == "mcpServer/elicitation/request":
                params = inter["payload"].get("params") or {}
                schema = params.get("requestedSchema") or {}
                props = schema.get("properties") or {}
                if (params.get("mode") not in ("form", "openai/form", "openaiForm")
                        or not isinstance(answers, dict) or not props
                        or not set(schema.get("required") or []).issubset(answers) or set(answers) - set(props)):
                    raise ValueError("Answer must match the requested elicitation form")
                primitive_types = {"string": (str,), "boolean": (bool,), "integer": (int,), "number": (int, float)}
                for key, value in answers.items():
                    field = props[key]
                    if (type(value) not in primitive_types.get(field.get("type"), ())
                            or ("enum" in field and value not in field["enum"])):
                        raise ValueError("Invalid field value in elicitation form")
            if isinstance(answers, dict):
                resp_payload["answers"] = dict(answers)
            if text is not None:
                resp_payload["text"] = redact_text(str(text))
                if "answers" not in resp_payload:
                    resp_payload["answers"] = {"text": redact_text(str(text))}
            with self._interaction_waiters_lock:
                waiter = self._interaction_waiters.get(interaction_id)
                if waiter is None:
                    self.ledger.cancel_pending_interactions(interaction_id=interaction_id)
                    raise StaleInteractionError("Provider request is no longer connected")
                resolved_inter = self.ledger.resolve_interaction(
                    interaction_id,
                    room_id=room_id,
                    response=resp_payload,
                    expected_seat_handle=seat_handle,
                    expected_policy_hash=expected_policy_hash or bound_policy_hash or None,
                    expected_provider_request_id=expected_provider_request_id,
                )
                waiter[1]["response"] = resp_payload
                waiter[0].set()
            ev = self.log.append_event(
                room_id,
                author_seat="user",
                kind="system_note",
                content=t(
                    "interaction.resolved_note",
                    run_locale,
                    kind=kind,
                    seat=f"@{inter['seat_handle']}",
                    decision=norm_dec,
                ),
                target_seats=[str(inter["seat_handle"])],
                metadata={
                    "interaction_id": interaction_id,
                    "interaction_kind": kind,
                    "decision": norm_dec,
                },
            )
            return {"interaction": resolved_inter, "event": ev}

        if kind == "rewind_confirm":
            return self._resolve_rewind_interaction(
                room_id=room_id,
                inter=inter,
                decision=clean_decision,
                expected_workspace_anchor_hash=expected_workspace_anchor_hash,
            )

        if kind == "handover_confirm":
            return self._resolve_handover_interaction(
                room_id=room_id,
                inter=inter,
                decision=clean_decision,
                expected_goal_revision=expected_goal_revision,
                expected_policy_hash=expected_policy_hash,
            )

        if kind != "reconcile_confirm":
            raise ValueError(f"Unsupported interaction kind: {kind!r}")
        if clean_decision == "restore_files":
            raise ValueError("`restore_files` is not available in P0-B; file restore requires P1 rewind preview.")
        if clean_decision not in ("resume_from_checkpoint", "discard_goal"):
            raise ValueError(f"Unsupported recovery decision: {decision!r} (expected 'resume_from_checkpoint' or 'discard_goal').")

        gid = str(inter.get("goal_id") or (inter.get("scope") or {}).get("goal_id") or "")
        goal = self.ledger.get_goal(gid) if gid else None
        if goal is None:
            raise ValueError(f"Associated goal not found for interaction {interaction_id!r}.")

        scope = inter.get("scope") or {}
        if int(goal["revision"]) != int(scope.get("goal_revision") or -1):
            raise StaleInteractionError(
                f"Goal revision drifted ({scope.get('goal_revision')} -> {goal['revision']}); refresh preview."
            )
        if expected_goal_revision is not None and int(expected_goal_revision) != int(goal["revision"]):
            raise StaleInteractionError(
                f"Stale goal_revision: expected {goal['revision']}, caller sent {expected_goal_revision}."
            )

        # Verify live workspace anchor has NOT drifted since the preview was generated!
        room = self.log.get_room(room_id)
        workspace = str((room or {}).get("workspace_path") or "")
        att_id = str(scope.get("attempt_id") or "")
        att = self.ledger.get_attempt(att_id) if att_id else self.ledger.latest_attempt(gid)
        before_anchor = (att or {}).get("workspace_anchor_before") or {}
        live_anchor = capture_workspace_anchor(str(before_anchor.get("workspace_path") or workspace), prior_anchor=before_anchor or None)
        bound_hash = str(scope.get("workspace_anchor_hash") or "")
        live_hash = str(live_anchor.get("anchor_hash") or "")
        if bound_hash and live_hash != bound_hash:
            # Workspace changed after preview -> refresh preview & require fresh user confirmation!
            fresh_diff = compare_anchors(before_anchor, live_anchor, external_effects=(att or {}).get("external_effects") or {})
            if att is not None:
                att = self.ledger.update_attempt(att["attempt_id"], workspace_anchor_after=live_anchor)
            self._ensure_reconcile_interaction(
                room_id=room_id,
                goal=goal,
                attempt=att,
                diff=fresh_diff,
                reason="Workspace changed after previous recovery preview; confirm updated state.",
            )
            raise StaleInteractionError(
                "Workspace evidence changed after recovery preview; a fresh preview has been created."
            )

        tid = str(goal.get("external_thread_id") or (att or {}).get("external_thread_id") or "")
        provider_stopped = not tid and not (att or {}).get("external_effects", {}).get("mutating_sent")
        if tid and goal["provider"] == "codex":
            provider_stopped = self._prior_turn_stopped(self._probe_codex_readonly(tid, att), att)
        if clean_decision == "resume_from_checkpoint" and not provider_stopped:
            raise LeaseConflictError(t("goal.prior_turn_unconfirmed", run_locale))
        effective_resume_now = bool(resume_now and goal.get("provider") in ("codex", "claude"))
        resume_request_id = "recovery/" + interaction_id if effective_resume_now else ""
        if effective_resume_now:
            current_seat = next((seat for seat in room["seat_configs"] if seat["handle"] == goal["seat_handle"]), None)
            if (not current_seat or not current_seat["enabled"] or current_seat["provider"] != goal["provider"]):
                raise StaleInteractionError("Goal owner changed since its recovery preview.")
        resolved_inter = self.ledger.resolve_interaction(
            interaction_id,
            room_id=room_id,
            response={
                "decision": clean_decision, "resume_now": effective_resume_now,
                "goal_revision": goal["revision"],
                "workspace_anchor_hash": live_hash,
                "resolved_at": time.time(),
            },
            apply_in_transaction=lambda conn: self.ledger.apply_recovery_decision(
                conn, goal=goal, attempt_id=att_id, decision=clean_decision, anchor_hash=live_hash,
                resume_request_id=resume_request_id,
            ),
            expected_goal_revision=expected_goal_revision if expected_goal_revision is not None else goal["revision"],
            expected_attempt_id=expected_attempt_id,
            expected_workspace_anchor_hash=expected_workspace_anchor_hash or bound_hash or None,
        )

        run_locale = self._effective_locale()
        if clean_decision == "resume_from_checkpoint":
            updated_goal = self.ledger.get_goal(gid)
            ev = self.log.append_event(
                room_id,
                author_seat="user",
                kind="system_note",
                content=t("goal.reconcile_continue_note" if effective_resume_now else "goal.reconcile_resumed_note",
                          run_locale, seat=f"@{goal['seat_handle']}", goal_id=gid),
                target_seats=[goal["seat_handle"]],
                metadata={"goal_id": gid, "reconcile_decision": clean_decision, "interaction_id": interaction_id},
            )
            reply = {"interaction": resolved_inter, "goal": updated_goal, "event": ev}
            if effective_resume_now:
                dispatched = self.send_message(
                    room_id=room_id, prompt=f"/goal resume {gid}", explicit_targets=[goal["seat_handle"]],
                    client_request_id=resume_request_id, confirmed_resume_revision=goal["revision"] + 1,
                )
                reply.update(dispatch=dispatched, run_id=dispatched["run_id"])
            return reply

        # `discard_goal`: NEVER modify or delete workspace files, and NEVER mark `cancelled` without confirmed
        # provider clear + stopped execution (I10)!
        tid = str(goal.get("external_thread_id") or "")
        handle = str(goal["seat_handle"])
        self.stop_room_run(room_id, seat_handles=[handle])
        stopped_ok = self._wait_for_seat_idle(room_id, handle, timeout=1.5)
        if not stopped_ok or not provider_stopped:
            req_goal = self.ledger.transition_goal(
                gid,
                status="clear_requested",
                last_reconcile={
                    "control": "discard_waiting_stop",
                    "workspace_files_modified": False,
                    "reconciled_at": time.time(),
                },
            )
            ev = self.log.append_event(
                room_id,
                author_seat="user",
                kind="system_note",
                content=t("goal.cleared_note", run_locale, seat=f"@{handle}", goal_id=gid, status="clear_requested"),
                target_seats=[handle],
                metadata={"goal_id": gid, "reconcile_decision": clean_decision, "interaction_id": interaction_id, "provider_clear_confirmed": False},
            )
            return {"interaction": resolved_inter, "goal": req_goal, "event": ev}

        clear_confirmed = True
        clear_err = ""
        if goal.get("provider") == "codex" and tid:
            # Record clear intent atomically before calling provider RPC.
            clear_goal_fn = getattr(self.codex, "clear_goal", None)
            if not callable(clear_goal_fn):
                clear_confirmed = False
                clear_err = "Provider lacks `clear_goal` capability."
            else:
                try:
                    seat = next(c for c in room["seat_configs"] if c["handle"] == handle and c["enabled"])
                    with self._goal_control_fences(goal, seat, tid):
                        clear_goal_fn(tid)
                except Exception as exc:
                    clear_confirmed = False
                    clear_err = redact_text(str(exc))[:400]

        if not clear_confirmed:
            pending_goal = self.ledger.transition_goal(
                gid,
                status="clear_requested",
                checkpoint={
                    "decision": "discard_goal",
                    "attempt_id": att_id,
                    "workspace_anchor_hash": live_hash,
                    "workspace_files_modified": False,
                    "provider_clear_confirmed": False,
                    "error": clear_err,
                    "confirmed_at": time.time(),
                },
                last_reconcile={
                    "control": "discard_clear_unconfirmed",
                    "error": clear_err,
                    "workspace_files_modified": False,
                    "reconciled_at": time.time(),
                },
            )
            ev = self.log.append_event(
                room_id,
                author_seat="user",
                kind="system_note",
                content=t("goal.cleared_note", run_locale, seat=f"@{handle}", goal_id=gid, status="clear_requested"),
                target_seats=[handle],
                metadata={"goal_id": gid, "reconcile_decision": clean_decision, "interaction_id": interaction_id, "provider_clear_confirmed": False, "error": clear_err},
            )
            return {"interaction": resolved_inter, "goal": pending_goal, "event": ev}

        updated_goal = self.ledger.transition_goal(
            gid,
            status="cancelled",
            checkpoint={
                "decision": "discard_goal",
                "attempt_id": att_id,
                "workspace_anchor_hash": live_hash,
                "workspace_files_modified": False,
                "provider_clear_confirmed": True,
                "confirmed_at": time.time(),
            },
        )
        ev = self.log.append_event(
            room_id,
            author_seat="user",
            kind="system_note",
            content=t("goal.reconcile_discarded_note", run_locale, seat=f"@{handle}", goal_id=gid),
            target_seats=[handle],
            metadata={"goal_id": gid, "reconcile_decision": clean_decision, "interaction_id": interaction_id, "provider_clear_confirmed": True},
        )
        return {"interaction": resolved_inter, "goal": updated_goal, "event": ev}

    def _resolve_rewind_interaction(
        self,
        *,
        room_id: str,
        inter: Dict[str, Any],
        decision: str,
        expected_workspace_anchor_hash: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Resolve a `/rewind` confirmation (`confirm_chat_only`, `confirm_chat_and_files`, or `cancel`)."""
        scope = inter.get("scope") or {}
        payload = inter.get("payload") or {}
        if decision not in ("confirm_chat_only", "confirm_chat_and_files", "cancel"):
            raise ValueError(
                f"Unsupported rewind decision: {decision!r} (expected confirm_chat_only, confirm_chat_and_files, or cancel)."
            )
        room = self.log.get_room(room_id)
        workspace = str((room or {}).get("workspace_path") or "")
        bound_hash = str(scope.get("workspace_anchor_hash") or "")
        target_seq = int(payload.get("target_seq") or 0)
        rw_res = {}
        files_restored = decision == "confirm_chat_and_files"
        if files_restored and (not payload.get("git_verified") or not bound_hash or "latest_seq" not in scope):
            raise ValueError(t("rewind.base", self._effective_locale()))

        def apply_rewind(conn):
            if decision == "cancel":
                return
            # Older previews cannot authorize a destructive operation. All rows
            # after the preview must be its own notice, including on retry.
            latest = scope.get("latest_seq")
            if latest is None or self.log._has_running(conn, room_id):
                raise StaleInteractionError(t("rewind.busy", self._effective_locale()))
            extra = conn.execute("SELECT metadata_json FROM events WHERE room_id=? AND seq>?",
                                 (room_id, latest)).fetchall()
            if any(json.loads(row[0]).get("interaction_id") != inter["interaction_id"] for row in extra):
                raise StaleInteractionError(t("rewind.history", self._effective_locale()))
            if files_restored:
                base = conn.execute("SELECT base_head FROM rewind_bases WHERE seq=? AND workspace_path=?",
                                    (target_seq, workspace)).fetchone()
                patch = rewind_patch(workspace, base[0]) if base else None
                if (patch is None or base[0] != payload.get("base_head")
                        or hashlib.sha256(patch[2]).hexdigest() != bound_hash):
                    raise StaleInteractionError(t("rewind.workspace", self._effective_locale()))
                apply_fn = getattr(sys.modules.get("concile.orchestrator"), "apply_rewind_patch", apply_rewind_patch)
                apply_fn(patch[0], patch[2])
            rw_res.update(self.log.rewind_room_events_in_transaction(conn, room_id, target_seq))

        resolved_inter = self.ledger.resolve_interaction(
            inter["interaction_id"],
            room_id=room_id,
            response={"decision": decision, "resolved_at": time.time()},
            expected_workspace_anchor_hash=expected_workspace_anchor_hash or bound_hash or None,
            apply_in_transaction=apply_rewind,
        )
        run_locale = self._effective_locale()
        if decision == "cancel":
            ev = self.log.append_event(
                room_id,
                author_seat="user",
                kind="system_note",
                content=t("dispatch.rewind_cancel", run_locale),
                metadata={"rewind": True, "decision": "cancel"},
            )
            return {"interaction": resolved_inter, "event": ev, "files_restored": False}

        ev = self.log.append_event(
            room_id,
            author_seat="user",
            kind="system_note",
            content=(
                t("dispatch.rewind_done", run_locale, seq=target_seq, count=rw_res["removed_events"], files=t("value.yes" if files_restored else "value.no", run_locale))
            ),
            metadata={"rewind": True, "decision": decision, "target_seq": target_seq, "files_restored": files_restored},
        )
        return {"interaction": resolved_inter, "event": ev, "rewind": rw_res, "files_restored": files_restored}

    def _resolve_handover_interaction(
        self,
        *,
        room_id: str,
        inter: Dict[str, Any],
        decision: str,
        expected_goal_revision: Optional[int] = None,
        expected_policy_hash: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Resolve a `handover_confirm` interaction with live target-seat policy verification (P2-E2)."""
        scope = inter.get("scope") or {}
        target_seat = str(scope.get("target_seat") or inter.get("seat_handle") or "")
        def target_policy():
            room = self.log.get_room(room_id)
            cfg = next((c for c in (room or {}).get("seat_configs", []) if c["enabled"] and
                        c["handle"] == target_seat and c["provider"] == scope.get("target_provider")), None)
            if not cfg:
                return {"blocked": True, "reason": "Target seat unavailable."}
            try:
                mode = self._seat_execution_scope(room, cfg)[1]
            except Exception as exc:
                return {"blocked": True, "reason": redact_text(str(exc))}
            policy = self.resolve_seat_access_policy(cfg["provider"], mode)
            policy["policy_hash"] = self._compute_seat_policy_hash(room_id, target_seat)
            return policy

        res = self.workflows.confirm_handover(
            inter["interaction_id"],
            room_id=room_id,
            decision=decision,
            expected_goal_revision=expected_goal_revision,
            expected_policy_hash=expected_policy_hash,
            live_target_policy=target_policy(),
            refresh_policy=target_policy,
        )
        ev = self.log.append_event(
            room_id,
            author_seat="user",
            kind="system_note",
            content=t("dispatch.handover", self._effective_locale(), seat=target_seat, decision=decision),
            target_seats=[target_seat] if target_seat else None,
            metadata={"handover": True, "interaction_id": inter["interaction_id"], "decision": decision},
        )
        return {**res, "event": ev}
