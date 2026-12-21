"""Interactive approval/user-input bridge, provider continuations, rewind confirmation, and workflow handover
resolution (`InteractionService`, plan task 4D). Resuming a goal after an interaction dispatches its turn through
the `TurnDispatcher` port, never through the turn service itself."""

from __future__ import annotations

import copy
import hashlib
import json
import math
import re
import sys
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

from concile.autopilot import strip_control_footer
from concile.dispatch_models import SendRequest
from concile.execution_ledger import LeaseConflictError, StaleInteractionError
from concile.i18n import t
from concile.log import get_logger
from concile.providers.registry import Instance
from concile.redaction import normalize_seat_handle, redact_text
from concile.services.ports import AutopilotSessions, Goals, Instances, RoomStopper, SeatScopes, TurnDispatcher
from concile.services.runtime import ShutdownGate, effective_locale
from concile.workspace_evidence import (
    apply_rewind_patch,
    capture_workspace_anchor,
    compare_anchors,
    rewind_patch,
)

logger = get_logger(__name__)

# Provider methods that carry an MCP/ACP-style elicitation form (`requestedSchema` with primitive
# properties), mapped to the form modes each protocol accepts. Both persist as `user_input`
# interactions; the method distinguishes the wire protocol for rendering, validation and reply.
ELICITATION_FORM_MODES: Dict[str, frozenset] = {
    "elicitation/create": frozenset({"form"}),  # ACP v1 (opencode, hermes_acp, agy_acp)
    "mcpServer/elicitation/request": frozenset({"form", "openai/form", "openaiForm"}),  # Codex MCP bridge
}
_FORM_MISMATCH = "Answer must match the requested elicitation form"
_INVALID_FIELD = "Invalid field value in elicitation form"


def _elicitation_choices(field: Dict[str, Any]) -> Optional[List[Any]]:
    """Allowed values of an enum-like field: `enum`, or the consts of titled `oneOf`/`anyOf` options."""
    if isinstance(field.get("enum"), list):
        return list(field["enum"])
    for key in ("oneOf", "anyOf"):
        options = field.get(key)
        if isinstance(options, list):
            return [opt.get("const") for opt in options if isinstance(opt, dict) and "const" in opt]
    return None


def render_elicitation_params(params: Dict[str, Any]) -> Dict[str, Any]:
    """Request rendering: a copy of the provider params the generic `user_input` form can render.

    The UI renders `requestedSchema.properties[*].enum` as a choice list; titled single-select
    options (`oneOf: [{const, title}]`) get the equivalent `enum` of their consts. Nothing else of
    the provider's schema is changed, so validation sees exactly what the user was shown.
    """
    rendered = copy.deepcopy(params)
    schema = rendered.get("requestedSchema")
    props = schema.get("properties") if isinstance(schema, dict) else None
    if isinstance(props, dict):
        for field in props.values():
            if isinstance(field, dict) and field.get("type") == "string" and "enum" not in field:
                choices = _elicitation_choices(field)
                if choices:
                    field["enum"] = choices
    return rendered


def _elicitation_field_value(field: Any, value: Any) -> Any:
    """Validate one answer against its primitive property schema (string/number/integer/boolean/array)."""
    if not isinstance(field, dict):
        raise ValueError(_INVALID_FIELD)
    ftype = field.get("type")
    if ftype == "string":
        if type(value) is not str:
            raise ValueError(_INVALID_FIELD)
        choices = _elicitation_choices(field)
        if choices is not None and value not in choices:
            raise ValueError(_INVALID_FIELD)
        min_len, max_len = field.get("minLength"), field.get("maxLength")
        if (isinstance(min_len, int) and len(value) < min_len) or (isinstance(max_len, int) and len(value) > max_len):
            raise ValueError(_INVALID_FIELD)
        pattern = field.get("pattern")
        if isinstance(pattern, str) and pattern:
            try:
                matched = re.search(pattern, value) is not None
            except re.error as exc:
                raise ValueError("Unsupported pattern in elicitation form") from exc
            if not matched:
                raise ValueError(_INVALID_FIELD)
        return value
    if ftype == "boolean":
        if type(value) is not bool:
            raise ValueError(_INVALID_FIELD)
        return value
    if ftype in ("number", "integer"):
        allowed = (int,) if ftype == "integer" else (int, float)
        if type(value) not in allowed or not math.isfinite(value):
            raise ValueError(_INVALID_FIELD)
        low, high = field.get("minimum"), field.get("maximum")
        if (isinstance(low, (int, float)) and value < low) or (isinstance(high, (int, float)) and value > high):
            raise ValueError(_INVALID_FIELD)
        return value
    if ftype == "array":
        items = field.get("items") if isinstance(field.get("items"), dict) else {}
        choices = _elicitation_choices(items)
        if (not isinstance(value, list) or choices is None
                or any(type(v) is not str or v not in choices for v in value) or len(set(value)) != len(value)):
            raise ValueError(_INVALID_FIELD)
        min_items, max_items = field.get("minItems"), field.get("maxItems")
        if ((isinstance(min_items, int) and len(value) < min_items)
                or (isinstance(max_items, int) and len(value) > max_items)):
            raise ValueError(_INVALID_FIELD)
        return list(value)
    raise ValueError("Unsupported field type in elicitation form")


def elicitation_form_content(
    method: str,
    params: Dict[str, Any],
    answers: Any,
    *,
    text: Optional[str] = None,
) -> Dict[str, Any]:
    """Response conversion + validation: the user's answers as the form `content` the provider gets.

    `text` alone answers a form with exactly one string field (free-text convenience). Raises
    `ValueError` when the answers do not match the requested form.
    """
    modes = ELICITATION_FORM_MODES.get(method) or frozenset()
    schema = params.get("requestedSchema")
    props = schema.get("properties", {}) if isinstance(schema, dict) else None
    required = (schema.get("required") or []) if isinstance(schema, dict) else []
    if params.get("mode") not in modes or not isinstance(props, dict) or not isinstance(required, list):
        raise ValueError(_FORM_MISMATCH)
    if answers is None and text is not None and len(props) == 1:
        (only_key, only_field), = props.items()
        if isinstance(only_field, dict) and only_field.get("type") == "string":
            answers = {only_key: text}
    if not isinstance(answers, dict) or not set(required).issubset(answers) or set(answers) - set(props):
        raise ValueError(_FORM_MISMATCH)
    return {key: _elicitation_field_value(props[key], value) for key, value in answers.items()}


def _provider_response(
    inter: Dict[str, Any], decision: str, *, answers: Optional[Dict[str, Any]], text: Optional[str],
) -> Dict[str, Any]:
    """Normalize the provider's decision vocabulary and validate any submitted answers before committing."""
    kind = inter["kind"]
    choice = str(decision or "").strip().lower()
    if kind == "approval":
        if choice in ("approve", "allow", "accept"):
            choice = "approve"
        elif choice in ("deny", "reject"):
            choice = "deny"
        elif choice != "cancel":
            raise ValueError(f"Unsupported approval decision: {decision!r}")
    elif kind == "user_input":
        if choice in ("submit", "approve"):
            choice = "submit"
        elif choice not in ("cancel", "deny", "decline"):
            raise ValueError(f"Unsupported user_input decision: {decision!r}")
    else:
        raise ValueError(kind)
    scope = inter.get("scope") or {}
    allowed = [str(x).strip().lower() for x in (scope.get("allowed_decisions") or [])]
    if kind == "user_input" and choice in ("deny", "decline"):
        # ACP elicitation distinguishes an explicit refusal from cancellation.
        choice = "decline" if "decline" in allowed else "deny"
    resp_payload: Dict[str, Any] = {
        "decision": choice,
        "resolved_at": time.time(),
    }
    if choice == "submit" and (inter.get("payload") or {}).get("method") == "item/tool/requestUserInput":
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
    inter_method = str((inter.get("payload") or {}).get("method") or "")
    if choice == "submit" and inter_method in ELICITATION_FORM_MODES:
        answers = elicitation_form_content(
            inter_method, inter["payload"].get("params") or {}, answers,
            text=redact_text(str(text)) if text is not None else None,
        )
    if isinstance(answers, dict):
        resp_payload["answers"] = dict(answers)
    if text is not None:
        resp_payload["text"] = redact_text(str(text))
        if "answers" not in resp_payload:
            resp_payload["answers"] = {"text": redact_text(str(text))}
    return resp_payload


class InteractionService:
    """Interactive approval/user-input bridge, provider continuations, rewind and handover resolution."""

    def __init__(self, log: Any, *, ledger: Any, workflows: Any, gate: ShutdownGate, instances: Instances,
                 scopes: SeatScopes, goals: Goals, rooms: RoomStopper, autopilot: AutopilotSessions,
                 dispatcher: TurnDispatcher, ttl_seconds: float) -> None:
        self.log = log
        self.ledger = ledger
        self.workflows = workflows
        self._gate = gate
        self._instances = instances
        self._scopes = scopes
        self._goals = goals
        self._rooms = rooms
        self._autopilot = autopilot
        self._dispatcher = dispatcher
        self.ttl_seconds = max(0.05, float(ttl_seconds))
        # Seat turns blocked on a pending interaction: interaction_id -> (wake event, response box).
        self._waiters_lock = threading.Lock()
        self._waiters: Dict[str, Tuple[threading.Event, Dict[str, Any]]] = {}

    def deny_pending(self) -> None:
        """Shutdown: cancel every pending interaction a local seat turn waits for and wake it with a denial."""
        with self._waiters_lock:
            waiters = list(self._waiters.items())
        for iid, (ev, box) in waiters:
            try:
                self.ledger.cancel_pending_interactions(interaction_id=iid)
            except Exception:
                logger.warning("Interaction cancel failed during orchestrator close", exc_info=True)
            box.setdefault("response", {"decision": "deny", "cancelled": True})
            ev.set()

    def set_interactive_approvals_enabled(self, enabled: bool) -> Dict[str, Any]:
        """Enable or fail-closed roll back interactive approval/input bridges across adapters (C.1)."""
        flag = bool(enabled)
        self._instances.set_approval_bridge(flag)
        cancelled_ids: List[str] = []
        if not flag:
            cancelled_ids = self.ledger.cancel_interactive_interactions()
            with self._waiters_lock:
                for ev, box in list(self._waiters.values()):
                    box["response"] = {"decision": "deny", "cancelled": True, "reason": "Interactive bridge disabled"}
                    ev.set()
        return {"enabled": flag, "cancelled_interactions": cancelled_ids}

    def request_provider_interaction(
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
        if not self._instances.approvals_enabled:
            return {"decision": "deny", "reason": "Interactive approval bridge is disabled."}
        kind = str(req_info.get("kind") or "approval").strip().lower()
        if kind not in ("approval", "user_input"):
            kind = "approval"
        allowed = list(req_info.get("allowed_decisions") or (["submit", "cancel"] if kind == "user_input" else ["approve", "deny", "cancel"]))
        policy_hash = self._scopes.compute_seat_policy_hash(room_id, seat_handle)
        if not policy_hash or (dispatch_policy_hash is not None and dispatch_policy_hash != policy_hash):
            return {"decision": "deny", "policy_drift": True}
        eff_ttl = max(0.05, float(ttl_seconds if ttl_seconds is not None else self.ttl_seconds))
        prov_req_id = str(req_info.get("provider_request_id") or "")
        ext_turn = str(req_info.get("turn_id") or "")
        params = req_info.get("params") if isinstance(req_info.get("params"), dict) else {}
        if kind == "user_input" and str(req_info.get("method") or "") in ELICITATION_FORM_MODES:
            params = render_elicitation_params(params)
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
        with self._waiters_lock:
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
            self._waiters[iid] = (wait_ev, wait_box)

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
                logger.debug("could not mark the goal waiting for the provider interaction", exc_info=True)
        self.log.coalescer.update_seat(
            run_id,
            seat_handle,
            {"activity": f"waiting for {kind} ({iid})"},
        )
        deadline = time.monotonic() + eff_ttl
        try:
            while not wait_ev.is_set():
                if not self._instances.approvals_enabled or self._gate.closed:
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
                live_hash = self._scopes.compute_seat_policy_hash(room_id, seat_handle)
                if not live_hash or live_hash != policy_hash:
                    return {"decision": "deny", "policy_drift": True, "reason": "Seat policy changed before delivery"}
            return resp
        finally:
            with self._waiters_lock:
                self._waiters.pop(iid, None)
            if goal_id and prev_goal_status == "active":
                try:
                    cur_g = self.ledger.get_goal(goal_id)
                    if cur_g and cur_g["status"] in ("waiting_approval", "waiting_input"):
                        self.ledger.transition_goal(goal_id, status="active")
                except Exception:
                    logger.debug("could not reactivate the goal after the provider interaction", exc_info=True)

    def handle_provider_continuation(self, event: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """Persist a provider's post-settle continuation turn as a follow-up reply of its seat (P1-8).

        `event` comes from an adapter's continuation handler (`AcpAdapter` / `AgyAdapter`
        `set_continuation_handler`): an agent answered on a session after its prompt settled (e.g. a
        background process ended). The reply is appended only while the seat is still bound to that
        exact provider session/transport, and acknowledged as delivered to the seat so it is never
        projected back into its own next prompt. A reply without content besides the Autopilot status
        footer is housekeeping and dropped.

        While an Autopilot session runs in the room the reply is a late result of that session: it is
        tied to the session's run (`run_id`, `autopilot_late_result`) and every other participant's next
        Autopilot turn lists the seat in `late_result_handles` ("background result arrived"), the same
        signal a rolled-past seat's late answer produces. Returns the event or None.
        """
        run_key = str(event.get("run_key") or "")
        room_id, _, handle = run_key.partition(":")
        sid = str(event.get("session_id") or "")
        transport = str(event.get("transport") or "")
        text = str(event.get("response") or "").strip()
        if not room_id or not handle or not sid:
            logger.warning("Provider continuation without seat binding dropped (run_key=%r)", run_key)
            return None
        if not strip_control_footer(text).strip():
            logger.debug("Provider continuation on %s/%s carried no reply text (end=%s)", room_id, handle,
                       event.get("end_reason"))
            return None
        room = self.log.get_room(room_id)
        seats = (room or {}).get("seat_configs") or []
        cfg = next((c for c in seats if c.get("handle") == handle and c.get("enabled")), None)
        if cfg is None:
            logger.info("Provider continuation for unknown/disabled seat %s/%s dropped", room_id, handle)
            return None

        def _still_bound(conn) -> None:
            row = conn.execute(
                "SELECT external_thread_id, transport FROM seat_sessions WHERE room_id = ? AND seat_handle = ?",
                (room_id, handle),
            ).fetchone()
            if row is None or str(row["external_thread_id"] or "") != sid or str(row["transport"] or "") != transport:
                raise StaleInteractionError("Seat is no longer bound to the continuing provider session.")

        ap_session, ap_run_id = self._autopilot.running_session(room_id)
        thinking = str(event.get("thinking") or "")
        usage = event.get("usage") if isinstance(event.get("usage"), dict) else {}
        try:
            ev = self.log.append_event(
                room_id,
                guard=_still_bound,
                author_seat=handle,
                kind="proposal",
                content=text,
                metadata={
                    "provider": str(cfg.get("provider") or ""),
                    "label": cfg.get("label", handle),
                    "transport": transport,
                    "continuation": True,
                    "continuation_end": str(event.get("end_reason") or ""),
                    **({"run_id": ap_run_id, "autopilot_late_result": True} if ap_session is not None else {}),
                    **({"thinking": thinking} if thinking else {}),
                    **({"usage": usage} if usage else {}),
                },
            )
        except StaleInteractionError:
            logger.info("Provider continuation for %s/%s dropped: seat session changed", room_id, handle)
            return None
        try:
            # The provider session already holds this reply; a rebound seat (new session) does not,
            # so the acknowledgement is only recorded while the binding is unchanged.
            self.log.acknowledge_delivered_events(room_id, handle, [int(ev["seq"])], guard=_still_bound)
        except StaleInteractionError:
            logger.info("Provider continuation %s left unacknowledged: seat %s was rebound", ev["event_id"], handle)
        if ap_session is not None:
            self._autopilot.note_late_continuation(ap_session, handle)
            logger.info("Provider continuation of @%s in %s fed into Autopilot run %s as a late result",
                      handle, room_id, ap_run_id or "?")
        return ev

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
        if kind in ("approval", "user_input"):
            return self._resolve_provider_interaction(
                room_id=room_id, interaction_id=interaction_id, inter=inter, decision=decision,
                answers=answers, text=text, seat_handle=seat_handle, expected_policy_hash=expected_policy_hash,
                expected_provider_request_id=expected_provider_request_id,
            )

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

        return self._resolve_reconcile_interaction(
            room_id=room_id, interaction_id=interaction_id, inter=inter, decision=clean_decision,
            resume_now=resume_now, expected_goal_revision=expected_goal_revision,
            expected_attempt_id=expected_attempt_id, expected_workspace_anchor_hash=expected_workspace_anchor_hash,
        )

    def _resolve_provider_interaction(
        self, *, room_id: str, interaction_id: str, inter: Dict[str, Any], decision: str,
        answers: Optional[Dict[str, Any]], text: Optional[str], seat_handle: Optional[str],
        expected_policy_hash: Optional[str], expected_provider_request_id: Optional[str],
    ) -> Dict[str, Any]:
        """Check the live policy, commit the bound reply, then wake the connected provider."""
        run_locale = effective_locale(self.log)
        scope = inter.get("scope") or {}
        kind = inter["kind"]
        if not self._instances.approvals_enabled:
            self.ledger.cancel_interactive_interactions(room_id=room_id)
            raise RuntimeError("Interactive approval/input bridge is disabled (fail-closed).")
        bound_policy_hash = str(scope.get("policy_hash") or "")
        live_policy_hash = self._scopes.compute_seat_policy_hash(room_id, str(inter.get("seat_handle") or ""))
        if not bound_policy_hash or live_policy_hash != bound_policy_hash:
            # Policy changed after pause/resume or room edit -> fail-closed cancel & force re-check!
            with self._waiters_lock:
                waiter = self._waiters.get(interaction_id)
                if waiter is not None:
                    waiter[1]["response"] = {"decision": "deny", "policy_drift": True}
                    waiter[0].set()
            self.ledger.cancel_pending_interactions(interaction_id=interaction_id)
            raise StaleInteractionError(
                "Seat permissions changed since this approval/input request was created; re-check required."
            )
        resp_payload = _provider_response(inter, decision, answers=answers, text=text)
        norm_dec = resp_payload["decision"]
        with self._waiters_lock:
            waiter = self._waiters.get(interaction_id)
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

    def _local_stop_transport(self, room, goal):
        """Only a local, non-resumable goal with the same enabled owner can use Stop evidence."""
        handle = goal["seat_handle"]
        seat = next((s for s in room["seat_configs"] if s["handle"] == handle and s["enabled"]), None)
        if not seat or seat["provider"] != goal["provider"]:
            return ""
        inst = self._instances.seat_instance(seat)
        if not isinstance(inst, Instance) or inst.instance_id != goal["provider"] or inst.capabilities.native_goal != "none":
            return ""
        check = getattr(inst.adapter, "stopped_goal_transport", None)
        if not callable(check) or not self._goals.wait_for_seat_idle(room["room_id"], handle, timeout=0):
            return ""
        return check(f"{room['room_id']}:{handle}")

    def _resolve_reconcile_interaction(
        self, *, room_id: str, interaction_id: str, inter: Dict[str, Any], decision: str, resume_now: bool,
        expected_goal_revision: Optional[int], expected_attempt_id: Optional[str],
        expected_workspace_anchor_hash: Optional[str],
    ) -> Dict[str, Any]:
        """Revalidate the preview and consume the confirmation and recovery barrier in one transaction."""
        run_locale = effective_locale(self.log)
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

        # Revalidate the workspace before committing either recovery decision.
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
            self._goals.ensure_reconcile_interaction(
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
        if tid and (goal_api := self._goals.thread_goal_api(goal["provider"])) is not None:
            provider_stopped = self._goals.prior_turn_stopped(self._goals.probe_codex_readonly(tid, att, goal_api=goal_api), att)
        local_transport = ""
        if decision == "resume_from_checkpoint" and not provider_stopped:
            local_transport = self._local_stop_transport(room, goal) if tid and room and att else ""
            if not local_transport:
                raise LeaseConflictError(t("goal.prior_turn_unconfirmed", run_locale))
        effective_resume_now = bool(resume_now and self._goals.goal_resumes_natively(str(goal.get("provider") or "")))
        resume_request_id = "recovery/" + interaction_id if effective_resume_now else ""
        if effective_resume_now:
            current_seat = next((seat for seat in room["seat_configs"] if seat["handle"] == goal["seat_handle"]), None)
            if (not current_seat or not current_seat["enabled"] or current_seat["provider"] != goal["provider"]):
                raise StaleInteractionError("Goal owner changed since its recovery preview.")
        resolved_inter = self.ledger.resolve_interaction(
            interaction_id,
            room_id=room_id,
            response={
                "decision": decision, "resume_now": effective_resume_now,
                "goal_revision": goal["revision"],
                "workspace_anchor_hash": live_hash,
                "resolved_at": time.time(),
            },
            apply_in_transaction=lambda conn: self.ledger.apply_recovery_decision(
                conn, goal=goal, attempt_id=att_id, decision=decision, anchor_hash=live_hash,
                resume_request_id=resume_request_id, local_transport=local_transport,
            ),
            expected_goal_revision=expected_goal_revision if expected_goal_revision is not None else goal["revision"],
            expected_attempt_id=expected_attempt_id,
            expected_workspace_anchor_hash=expected_workspace_anchor_hash or bound_hash or None,
        )

        run_locale = effective_locale(self.log)
        if decision == "resume_from_checkpoint":
            updated_goal = self.ledger.get_goal(gid)
            note = "goal.reconcile_continue_note" if effective_resume_now else "goal.reconcile_resumed_note"
            if not self._goals.goal_resumes_natively(str(goal.get("provider") or "")):
                note = "goal.reconcile_chat_note"
            ev = self.log.append_event(
                room_id,
                author_seat="user",
                kind="system_note",
                content=t(note, run_locale, seat=f"@{goal['seat_handle']}", goal_id=gid),
                target_seats=[goal["seat_handle"]],
                metadata={"goal_id": gid, "reconcile_decision": decision, "interaction_id": interaction_id},
            )
            reply = {"interaction": resolved_inter, "goal": updated_goal, "event": ev}
            if effective_resume_now:
                dispatched = self._dispatcher.send_message(SendRequest(
                    room_id=room_id, prompt=f"/goal resume {gid}", explicit_targets=[goal["seat_handle"]],
                    client_request_id=resume_request_id, confirmed_resume_revision=goal["revision"] + 1,
                ))
                reply.update(dispatch=dispatched, run_id=dispatched["run_id"])
            return reply

        return self._discard_reconciled_goal(
            room_id=room_id, room=room, goal=goal, interaction_id=interaction_id, resolved_inter=resolved_inter,
            att_id=att_id, live_hash=live_hash, provider_stopped=provider_stopped, run_locale=run_locale,
        )

    def _discard_reconciled_goal(
        self, *, room_id: str, room: Dict[str, Any], goal: Dict[str, Any], interaction_id: str,
        resolved_inter: Dict[str, Any], att_id: str, live_hash: str, provider_stopped: bool, run_locale: str,
    ) -> Dict[str, Any]:
        """After the clear intent commits, require a stopped provider and confirmed clear before cancellation."""
        gid = goal["goal_id"]
        tid = str(goal.get("external_thread_id") or "")
        handle = str(goal["seat_handle"])
        self._rooms.stop_room_run(room_id, seat_handles=[handle])
        stopped_ok = self._goals.wait_for_seat_idle(room_id, handle, timeout=1.5)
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
                metadata={"goal_id": gid, "reconcile_decision": "discard_goal", "interaction_id": interaction_id, "provider_clear_confirmed": False},
            )
            return {"interaction": resolved_inter, "goal": req_goal, "event": ev}

        clear_confirmed = True
        clear_err = ""
        if (clear_api := self._goals.thread_goal_api(str(goal.get("provider") or ""))) is not None and tid:
            # The ledger already recorded clear_requested in the confirmation transaction.
            clear_goal_fn = getattr(clear_api, "clear_goal", None)
            if not callable(clear_goal_fn):
                clear_confirmed = False
                clear_err = "Provider lacks `clear_goal` capability."
            else:
                try:
                    seat = next(c for c in room["seat_configs"] if c["handle"] == handle and c["enabled"])
                    with self._goals.goal_control_fences(goal, seat, tid):
                        clear_goal_fn(tid)
                except Exception as exc:
                    logger.debug("interaction resolution failed; surfacing the error", exc_info=True)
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
                metadata={"goal_id": gid, "reconcile_decision": "discard_goal", "interaction_id": interaction_id, "provider_clear_confirmed": False, "error": clear_err},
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
            metadata={"goal_id": gid, "reconcile_decision": "discard_goal", "interaction_id": interaction_id, "provider_clear_confirmed": True},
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
            raise ValueError(t("rewind.base", effective_locale(self.log)))

        def apply_rewind(conn):
            if decision == "cancel":
                return
            # Older previews cannot authorize a destructive operation. All rows
            # after the preview must be its own notice, including on retry.
            latest = scope.get("latest_seq")
            if latest is None or self.log._has_running(conn, room_id):
                raise StaleInteractionError(t("rewind.busy", effective_locale(self.log)))
            extra = conn.execute("SELECT metadata_json FROM events WHERE room_id=? AND seq>?",
                                 (room_id, latest)).fetchall()
            if any(json.loads(row[0]).get("interaction_id") != inter["interaction_id"] for row in extra):
                raise StaleInteractionError(t("rewind.history", effective_locale(self.log)))
            if files_restored:
                base = conn.execute("SELECT base_head FROM rewind_bases WHERE seq=? AND workspace_path=?",
                                    (target_seq, workspace)).fetchone()
                patch = rewind_patch(workspace, base[0]) if base else None
                if (patch is None or base[0] != payload.get("base_head")
                        or hashlib.sha256(patch[2]).hexdigest() != bound_hash):
                    raise StaleInteractionError(t("rewind.workspace", effective_locale(self.log)))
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
        run_locale = effective_locale(self.log)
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
                mode = self._scopes.seat_execution_scope(room, cfg)[1]
            except Exception as exc:
                logger.debug("could not resolve the seat execution scope; blocking the target", exc_info=True)
                return {"blocked": True, "reason": redact_text(str(exc))}
            policy = self._instances.seat_access_policy(cfg, mode)
            policy["policy_hash"] = self._scopes.compute_seat_policy_hash(room_id, target_seat)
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
            content=t("dispatch.handover", effective_locale(self.log), seat=target_seat, decision=decision),
            target_seats=[target_seat] if target_seat else None,
            metadata={"handover": True, "interaction_id": inter["interaction_id"], "decision": decision},
        )
        return {**res, "event": ev}
