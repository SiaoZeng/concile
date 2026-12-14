"""Journaled dispatch execution and the typed action handler table of ConcileServer (plan task 4E).

`ConcileServer._tool_app_dispatch` parses every `concile_app_dispatch` payload once into its request dataclass
(`concile/dispatch_models.py`); `DISPATCH_TABLE` maps each action to `(request type, handler)`, and the handlers
receive typed requests only. A payload the validator refuses is journaled as `failed` before any write.
"""

from __future__ import annotations

import base64
import time
import uuid
from typing import Any, Callable, Dict, FrozenSet, Optional, Tuple, Type

from concile.dispatch_models import (
    DISPATCH_ACTIONS,
    REQUEST_TYPES,
    ConfirmGoalRequest,
    RequestContextGapRequest,
    WorkCreateRequest,
    WorkScheduleRequest,
    WorkReviewRequest,
    WorkTeamRequest,
    WorkUpdateRequest,
    WorkLinkRequest,
    WorkForwardRequest,
    CopyRoomRequest,
    CreateRoomRequest,
    DeleteAttachmentRequest,
    DeleteRoomRequest,
    DiscussRequest,
    DispatchInputError,
    DispatchRequest,
    ExportRoomChunkRequest,
    ExportRoomRequest,
    ForkRoomRequest,
    ImportRoomRequest,
    InstanceActionRequest,
    ReconcileGoalsRequest,
    RecordDecisionRequest,
    RequestStatusRequest,
    ResetSessionsRequest,
    ResolveInteractionRequest,
    ScheduleActionRequest,
    SearchRequest,
    SendChatRequest,
    SendRequest,
    SetAccessAllRequest,
    SetLocaleRequest,
    SetRoomFlagsRequest,
    SteerRequest,
    StopRunRequest,
    UpdateRoomRequest,
    UpdateSeatsRequest,
    UploadAttachmentRequest,
    WorkflowActionRequest,
    WorktreeActionRequest,
)
from concile.db_schema import VALID_ACCESS_MODES
from concile.event_log_rooms import RoomNotFoundError
from concile.i18n import error_text, normalize_locale, t
from concile.ledger_work import WorkItemError
from concile.work_protocol import confirm_draft
from concile.log import get_logger
from concile.providers.registry import full_access_mode_for
from concile.redaction import normalize_seat_handle, redact_text
from concile.room_io import RoomDocumentError, export_room, export_room_chunk, import_room
from concile.search import SearchQueryError, SearchUnavailable, search_events
from concile.services.runtime import ROOM_DELETE_IDLE_TIMEOUT_S, InstanceRejected, RoomDeletionRejected
from concile.slash_commands import parse_slash_command

logger = get_logger(__name__)

__all__ = ["DISPATCH_ACTIONS", "DISPATCH_TABLE", "ServerDispatchMixin"]

# Actions without a room (`room_id` only scopes the request journal, or names the snapshot to return).
_GLOBAL_ACTIONS: FrozenSet[str] = frozenset({"instance_action", "set_locale", "create_room", "delete_room",
                                             "search", "import_room"})
# Room-scoped actions that stay available while the room is being deleted (they start no work).
_ROOM_ACTIONS_ALLOWED_WHILE_DELETING: FrozenSet[str] = frozenset({"stop_run"})
# Actions, and subactions, that stay available while the server drains (they start no work).
_ALWAYS_ADMITTED_WHILE_DRAINING: FrozenSet[str] = frozenset({"stop_run", "copy_room", "search", "export_room",
                                                               "export_room_chunk"})
_DRAIN_SUBACTIONS: Dict[str, FrozenSet[str]] = {
    "schedule_action": frozenset({"list"}),
    "workflow_action": frozenset({"list", "get", "export", "pause", "cancel"}),
    "worktree_action": frozenset({"list", "inspect", "preview_patch"}),
    "instance_action": frozenset({"list"}),
}
_SUBACTION_REQUESTS = (ScheduleActionRequest, WorkflowActionRequest, WorktreeActionRequest, InstanceActionRequest)
_MIME_EXTENSIONS = {
    "text/plain": ".txt", "text/markdown": ".md", "application/json": ".json",
    "text/csv": ".csv", "text/html": ".html", "text/xml": ".xml", "application/xml": ".xml",
    "application/pdf": ".pdf", "image/png": ".png", "image/jpeg": ".jpg",
    "image/webp": ".webp", "image/gif": ".gif",
}

Reply = Dict[str, Any]
Reserved = Tuple[str, str]  # (client_request_id, journal scope) of the reserved request


class ServerDispatchMixin:
    """Journaled dispatch execution and typed action handlers for ConcileServer."""

    # Upper bound for a room's seats to become idle before `delete_room` gives up (tests inject less).
    room_delete_idle_timeout: float = ROOM_DELETE_IDLE_TIMEOUT_S

    # ------------------------------------------------------------------ boundary

    def _wait_for_workflow_result(self, reply: Reply, request: WorkflowActionRequest) -> None:
        data = reply["structured"]
        result = data.get("result") if isinstance(data.get("result"), dict) else {}
        subaction = str(data.get("subaction") or request.op).strip().lower()
        run_id = str(result.get("run_id") or data.get("run_id") or "")
        if subaction not in ("start", "resume", "verify") or not run_id:
            return
        deadline = time.monotonic() + request.wait_budget
        token = self.orch.log.change_token()
        run = self.orch.log.get_run(run_id)
        while run and run["status"] == "running" and deadline > time.monotonic():
            token = self.orch.log.wait_for_change(token, deadline - time.monotonic())
            run = self.orch.log.get_run(run_id)
        wf_id = str(result.get("workflow_id") or data.get("workflow_id") or "")
        if subaction == "start" and wf_id:
            wf = self.orch.workflows.get_workflow(wf_id)
            if wf is not None:
                data["result"] = {**wf, "run_id": run_id}
        elif isinstance(result, dict):
            result["run"] = run
        rid = str((data.get("room") or {}).get("room_id") or data.get("room_id") or "")
        if rid and self.orch.log.get_room(rid):
            data.update(self.orch.get_snapshot(rid))

    def _allowed_during_drain(self, action: str, request: Optional[DispatchRequest]) -> bool:
        """Whether `action` may run while the server drains. A payload the validator refused (`request` None) is
        admitted only for the always-admitted actions, so a drain journals no new refusals either."""
        if not self.is_draining():
            return True
        if request is None:
            return action in _ALWAYS_ADMITTED_WHILE_DRAINING
        if isinstance(request, ResolveInteractionRequest):
            if request.resume_now:
                return False
            try:
                interaction = self.orch.ledger.get_interaction(request.interaction_id)
            except ValueError:
                logger.debug("drain check: interaction lookup rejected the id", exc_info=True)
                return False
            if interaction and interaction["kind"] in {"rewind_confirm", "handover_confirm"}:
                return request.decision.strip().lower() in {"deny", "reject", "cancel"}
            return True
        if isinstance(request, SendChatRequest):
            command = parse_slash_command(request.prompt)
            return bool(command and (command.name == "stop" or (
                command.name == "goal" and command.action in {"status", "pause", "clear"})))
        if isinstance(request, _SUBACTION_REQUESTS):
            return request.op in _DRAIN_SUBACTIONS[request.action]
        return request.action in _ALWAYS_ADMITTED_WHILE_DRAINING

    def _journaled_dispatch(self, payload: Dict[str, Any], request: Optional[DispatchRequest],
                            refusal: Optional[DispatchInputError], request_id: Optional[str], scope: str,
                            action: str) -> Reply:
        """Reserve `request_id` for `payload`, then run the parsed `request` or journal its `refusal` as `failed`."""
        request_id = request_id or uuid.uuid4().hex
        reservation = self.orch.ledger.reserve_request(
            request_id, scope_room_id=scope, action=action, payload=payload,
        )
        if not reservation["created"]:
            return self._dispatch_receipt(reservation["record"])
        if request is None:
            return self._fail_request(request_id, scope, refusal)
        try:
            reply = self._execute_app_dispatch(request, (request_id, scope))
        except (RoomDeletionRejected, RoomNotFoundError, InstanceRejected, RoomDocumentError, SearchQueryError,
                SearchUnavailable, WorkItemError) as exc:
            # Refused before any state change: the outcome is known, so the journal records a failure.
            return self._fail_request(request_id, scope, exc)
        except Exception as exc:
            record = self.orch.ledger.update_request(
                request_id, scope_room_id=scope, status="outcome_unknown",
                result={"error": redact_text(error_text(exc))[:400]},
            )
            if record["status"] == "failed":
                return self._dispatch_receipt(record)
            raise
        data = reply["structured"]
        data["client_request_id"] = request_id
        effective_run_id = data.get("run_id") or (
            data["result"].get("run_id") if isinstance(data.get("result"), dict) else None
        )
        if action in ("send", "discuss", "workflow_action", "work_update", "work_review", "work_team") and effective_run_id:
            journal = self.orch.ledger.get_request(request_id, scope_room_id=scope)
            if journal and journal["run_id"] == effective_run_id:
                return reply
        # Keep only identifiers. Snapshots, attachments and private handover data
        # must not be copied into a request journal that outlives the room.
        receipt = {"room_id": str((data.get("room") or {}).get("room_id") or data.get("room_id") or "")}
        for field in ("goal_id", "interaction_id", "attachment_id", "workflow_id", "schedule_id", "copy_mode"):
            for item in (data, data.get("result"), data.get("attachment"), data.get("interaction")):
                if isinstance(item, dict) and isinstance(item.get(field), str):
                    receipt[field] = item[field]
                    break
        self.orch.ledger.update_request(
            request_id, scope_room_id=scope, status="completed",
            run_id=effective_run_id, result=receipt,
        )
        return reply

    def _fail_request(self, request_id: str, scope: str, exc: Optional[Exception]) -> Reply:
        error = error_text(exc) if exc is not None else str(exc)
        record = self.orch.ledger.update_request(
            request_id, scope_room_id=scope, status="failed", result={"error": redact_text(error)[:400]},
        )
        return self._dispatch_receipt(record)

    def _dispatch_receipt(self, record: Dict[str, Any]) -> Reply:
        status = record["status"]
        result = record["result"]
        run = self.orch.log.get_run(record["run_id"]) if record["run_id"] else None
        if status != "completed" and run is None:
            detail = result.get("error") or status
            if status == "failed" and result.get("reason") == "legacy_writer_rejection":
                detail = t("request.chat_not_sent", self.orch.effective_locale())
            message = detail if status == "failed" else t(
                "request.unconfirmed", self.orch.effective_locale(), request_id=record["client_request_id"], detail=detail)
            return {
                "text": message, "is_error": True,
                "structured": {"error": message, "client_request_id": record["client_request_id"],
                               "request_status": status},
            }
        room_id = (run or {}).get("room_id") or result.get("room_id") or ""
        snapshot = self.orch.get_snapshot(room_id) if room_id and self.orch.log.get_room(room_id) else {}
        extra_copy: Dict[str, Any] = {}
        if record["action"] == "copy_room" and room_id and self.orch.log.get_room(room_id):
            cmode = str(result.get("copy_mode") or "markdown").strip().lower()
            extra_copy["copied_text"] = self._copied_text(room_id, self.orch.log.get_room(room_id) or {}, cmode)
        return {
            "text": t("request.accepted" if run else "request.completed",
                      self.orch.effective_locale(), request_id=record["client_request_id"]),
            "structured": {
                **result, **snapshot, **extra_copy, "action": record["action"], "deduplicated": True,
                "client_request_id": record["client_request_id"], "request_status": status,
                "run_id": record["run_id"], **({"run": run} if run else {}),
            },
        }

    def _copied_text(self, rid: str, room: Dict[str, Any], mode: str) -> str:
        if mode == "room_id":
            return rid
        if mode == "workspace":
            return room.get("workspace_path") or ""
        return self.orch.log.export_room_markdown(rid, last_round_only=mode == "last_round")

    def _require_existing_room(self, room_id: str) -> Dict[str, Any]:
        """The room `room_id`, or `RoomNotFoundError` (localized) when no such room exists."""
        room = self.orch.log.get_room(room_id)
        if room is None:
            raise RoomNotFoundError(t("room.not_found", self.orch.effective_locale(), room=room_id))
        return room

    def _execute_app_dispatch(self, request: DispatchRequest, reserved_request: Reserved) -> Reply:
        """Run the handler of `request.action` (global actions directly, room actions under room admission)."""
        _request_type, handler = DISPATCH_TABLE[request.action]
        if request.action in _GLOBAL_ACTIONS:
            return handler(self, request, None, reserved_request)
        # An unknown (never created or deleted) room id raises `RoomNotFoundError`: a dispatch arriving after
        # `delete_room` cannot resurrect the room. Without an id the most recent room is used (first-run
        # bootstrap creates one); `create_room` is the explicit create path.
        room = self.orch.open_room(request.room_id.strip() or None)
        if request.action in _ROOM_ACTIONS_ALLOWED_WHILE_DELETING:
            return handler(self, request, room, reserved_request)
        with self.orch.room_work_admission(room["room_id"]):
            return handler(self, request, room, reserved_request)

    def _snapshot_reply(self, text: str, action: str, rid: str, **extra: Any) -> Reply:
        return {"text": text, "structured": {"action": action, **extra, **self.orch.get_snapshot(rid)}}

    # ------------------------------------------------------------------ global actions

    def _on_instance_action(self, request: InstanceActionRequest, _room: None, _reserved: Reserved) -> Reply:
        """Provider-instance CRUD (global scope). Env overlays carry secrets only as references."""
        sub = request.op
        iid = request.instance_id.strip().lower()
        res: Any = None
        if sub == "save":
            res = self.orch.save_provider_instance(
                instance_id=iid, driver=request.driver, label=request.label,
                config=request.config, env=request.env, enabled=request.enabled)
        elif sub == "delete":
            res = {"instance_id": iid, "deleted": self.orch.delete_provider_instance(iid)}
        elif sub == "enable":
            res = self.orch.set_provider_instance_enabled(iid, request.enabled)
        instances = self.orch.list_provider_instances()
        with self._state_cache_lock:
            self._state_cache.clear()
        self.orch.log._notify_change()
        return {"text": t(f"dispatch.app.instance.{sub}", instance=iid),
                "structured": {"action": "instance_action", "subaction": sub, "result": res, "instances": instances}}

    def _on_set_locale(self, request: SetLocaleRequest, _room: None, _reserved: Reserved) -> Reply:
        snap_rid = request.room_id.strip()
        if snap_rid:
            self._require_existing_room(snap_rid)  # refuse before saving: never snapshot (create) a missing room
        saved = self.orch.log.set_locale(normalize_locale(request.locale.strip()))
        with self._state_cache_lock:
            self._state_cache.clear()
        snap = self.orch.get_snapshot(snap_rid or None)
        return {"text": t("dispatch.app.locale_saved", saved, language=saved),
                "structured": {"action": request.action, "locale": saved, **snap}}

    def _on_create_room(self, request: CreateRoomRequest, _room: None, _reserved: Reserved) -> Reply:
        get_loc = getattr(self.orch.log, "get_locale", None)
        default_title = t("room.default_title", (get_loc() if callable(get_loc) else "") or None)
        req_access = request.access_mode.strip().lower()
        room = self.orch.log.create_room(
            title=request.title or default_title,
            workspace_path=request.workspace,
            seat_configs=request.seat_configs,
            layout=request.layout or "stream",
            default_access_mode=req_access if req_access in VALID_ACCESS_MODES else "full-access",
            serial_writers=request.serial_writers,
            mcp_profile=request.mcp_profile or "lean",
            auto_mode=request.auto_mode or "off",
            auto_max_rounds=request.auto_max_rounds,
            auto_compact=request.auto_compact,
        )
        snap = self.orch.get_snapshot(room["room_id"])
        return {"text": t("dispatch.app.room_created", room=room["room_id"]),
                "structured": {"action": request.action, **snap}}

    def _on_delete_room(self, request: DeleteRoomRequest, _room: None, _reserved: Reserved) -> Reply:
        """Run the orchestrator's deletion plan over the room's `room.delete` barrier (plan Anhang C).

        A refusal (deletion already in progress, room not idle within `room_delete_idle_timeout`) raises
        `RoomDeletionRejected` before any state change, so the request is journaled as `failed`.
        """
        rid = request.room_id.strip()
        if not self.orch.log.get_room(rid):
            raise ValueError(t("dispatch.app.id_invalid", field="room_id"))
        cleanup_errors = self.orch.delete_room(rid, timeout=float(self.room_delete_idle_timeout))
        snap = self.orch.get_snapshot()
        text = (t("dispatch.app.room_deleted_cleanup_failed", room=rid, steps="; ".join(cleanup_errors))
                if cleanup_errors else t("dispatch.app.room_deleted", room=rid))
        return {"text": text, "structured": {"action": "delete_room", "cleanup_errors": cleanup_errors, **snap}}

    def _on_search(self, request: SearchRequest, _room: None, _reserved: Reserved) -> Reply:
        """Full-text search over every room, or over `room_id` (refused while that room is being deleted)."""
        rid = request.room_id.strip()
        if rid:
            self._require_existing_room(rid)
        locale = self.orch.effective_locale()
        result = search_events(self.orch.log, request.query, room_id=rid, kinds=request.kinds or (),
                               limit=request.limit, offset=request.offset, locale=locale)
        return {"text": t("dispatch.app.search", locale, count=len(result["hits"])),
                "structured": {"action": request.action, "room_id": rid, **result}}

    def _on_import_room(self, request: ImportRoomRequest, _room: None, _reserved: Reserved) -> Reply:
        """Create a NEW room from an export document (validated first; one transaction)."""
        imported = import_room(self.orch.log, request.document)
        rid = imported["room_id"]
        return self._snapshot_reply(t("dispatch.app.room_imported", room=rid), request.action, rid,
                                    imported=imported["counts"])

    # ------------------------------------------------------------------ room actions

    def _on_export_room(self, request: ExportRoomRequest, room: Dict[str, Any], _reserved: Reserved) -> Reply:
        """The room as a versioned JSON document (no snapshot: the document is the payload). `room_io` redacts every
        field where it builds the document, so the reply is `pre_redacted`: regex redaction over the serialized JSON
        could cut through its syntax, and the document stays byte-identical to the one `export_room_chunk` sends."""
        rid = room["room_id"]
        document, counts = export_room(self.orch.log, rid, locale=self.orch.effective_locale())
        return {"text": t("dispatch.app.room_exported", room=rid, size=counts["bytes"]),
                "pre_redacted": True,
                "structured": {"action": request.action, "room_id": rid, "document": document, "counts": counts,
                               "filename": f"concile-room-{rid}.json"}}

    def _on_export_room_chunk(self, request: ExportRoomChunkRequest, room: Dict[str, Any],
                              _reserved: Reserved) -> Reply:
        """One base64 byte range of the export document (`room_io.export_room_chunk`); every field of the document is
        redacted where it is built, and re-redacting base64 could corrupt it, so the reply is marked `pre_redacted`."""
        rid = room["room_id"]
        chunk = export_room_chunk(self.orch.log, rid, byte_offset=request.byte_offset, chunk_bytes=request.chunk_bytes,
                                  exported_at=request.exported_at, locale=self.orch.effective_locale())
        end = chunk["byte_offset"] + chunk["chunk_length"]
        return {"text": t("dispatch.app.room_export_chunk", room=rid, start=chunk["byte_offset"], end=end,
                          size=chunk["total_bytes"]),
                "pre_redacted": True,
                "structured": {"action": request.action, "room_id": rid, "filename": f"concile-room-{rid}.json",
                               **chunk}}

    def _on_update_room(self, request: UpdateRoomRequest, room: Dict[str, Any], _reserved: Reserved) -> Reply:
        rid = room["room_id"]
        self.orch.log.ensure_room(
            room_id=rid, title=request.title, workspace_path=request.workspace, layout=request.layout,
            default_access_mode=request.access_mode, serial_writers=request.serial_writers,
            mcp_profile=request.mcp_profile, auto_mode=request.auto_mode, auto_max_rounds=request.auto_max_rounds,
            auto_compact=request.auto_compact, must_exist=True,
        )
        return self._snapshot_reply(t("dispatch.app.room_updated", room=rid), request.action, rid)

    def _on_set_room_flags(self, request: SetRoomFlagsRequest, room: Dict[str, Any], _reserved: Reserved) -> Reply:
        rid = room["room_id"]
        self.orch.log.set_room_flags(rid, pinned=request.pinned, unread=request.unread, archived=request.archived)
        # If archiving the currently opened room, switch cleanly to the next non-archived room if available.
        next_rid = rid
        if request.archived is True:
            remaining = [r for r in self.orch.log.list_rooms(limit=80) if not r.get("archived") and r["room_id"] != rid]
            if remaining:
                next_rid = remaining[0]["room_id"]
        return self._snapshot_reply(t("dispatch.app.flags", room=rid), request.action, next_rid)

    def _on_fork_room(self, request: ForkRoomRequest, room: Dict[str, Any], _reserved: Reserved) -> Reply:
        rid = room["room_id"]
        forked = self.orch.log.fork_room(rid, title=request.title, layout=request.layout)
        return self._snapshot_reply(t("dispatch.app.fork", source=rid, target=forked["room_id"]), request.action,
                                    forked["room_id"])

    def _on_copy_room(self, request: CopyRoomRequest, room: Dict[str, Any], _reserved: Reserved) -> Reply:
        rid = room["room_id"]
        copied = self._copied_text(rid, room, request.mode)
        return {"text": t("dispatch.app.copy"), "structured": {
            "action": request.action, "room_id": rid, "copy_mode": request.mode, "copied_text": copied}}

    def _on_confirm_goal(self, request: ConfirmGoalRequest, room: Dict[str, Any], _reserved: Reserved) -> Reply:
        rid = room["room_id"]
        goal = self.orch.ledger.get_goal(request.goal_id)
        if (not goal or goal["room_id"] != rid or goal["revision"] != request.expected_goal_revision
                or goal["status"] not in ("blocked", "budget_limited", "paused")
                or not goal["checkpoint"].get("review_event_id")):
            raise ValueError(t("goal.resume_stale"))
        seat = next((s for s in room["seat_configs"] if s["handle"] == goal["seat_handle"]), None)
        if not seat or seat["provider"] != goal["provider"]:
            raise ValueError(t("goal.resume_stale"))
        with self.orch.goals.goal_control_fences(goal, seat, goal["external_thread_id"]) as fence:
            self.orch.ledger.transition_goal(
                goal["goal_id"], status="completed", expected_revision=request.expected_goal_revision, fence=fence,
                checkpoint={**goal["checkpoint"], "confirmed_by_user": True})
        return self._snapshot_reply(t("goal.review_confirmed", seat=goal["seat_handle"]), request.action, rid)

    def _on_work_create(self, request: WorkCreateRequest, room: Dict[str, Any], reserved: Reserved) -> Reply:
        rid = room["room_id"]
        self.orch.log.put_work_item(rid, source="user", kind=request.work_kind, origin="ui:" + reserved[0],
                                    target=request.work_target, summary=request.work_summary,
                                    reference=request.work_reference, due_at=request.work_due_at,
                                    resource=request.work_resource, depends_on=request.work_depends_on)
        return self._snapshot_reply(t("work.saved"), request.action, rid)

    def _on_work_team(self, request: WorkTeamRequest, room: Dict[str, Any], reserved: Reserved) -> Reply:
        from concile.work_resume import prepare_team

        rid = room["room_id"]
        prompt, targets = prepare_team(self.orch.log, rid, request)
        dispatched = self.orch.send_message(SendRequest(
            room_id=rid, prompt=prompt, explicit_targets=targets, reserved_request=reserved, work_resume=request,
        ))
        return self._snapshot_reply(t("dispatch.app.sent", run=dispatched["run_id"]), request.action, rid, **dispatched)

    def _on_work_review(self, request: WorkReviewRequest, room: Dict[str, Any], reserved: Reserved) -> Reply:
        from concile.work_resume import prepare_review

        rid = room["room_id"]
        prompt, targets = prepare_review(self.orch.log, rid, request)
        dispatched = self.orch.send_message(SendRequest(
            room_id=rid, prompt=prompt, explicit_targets=targets, reserved_request=reserved, work_resume=request,
            auto_mode="off",
        ))
        return self._snapshot_reply(t("dispatch.app.sent", run=dispatched["run_id"]), request.action, rid, **dispatched)

    def _on_work_update(self, request: WorkUpdateRequest, room: Dict[str, Any], _reserved: Reserved) -> Reply:
        rid = room["room_id"]
        if request.work_resume_digest:
            from concile.work_resume import prepare_resume

            prompt, targets = prepare_resume(self.orch.log, rid, request)
            dispatched = self.orch.send_message(SendRequest(
                room_id=rid, prompt=prompt, explicit_targets=targets, reserved_request=_reserved, work_resume=request,
            ))
            return self._snapshot_reply(t("dispatch.app.sent", run=dispatched["run_id"]), request.action, rid, **dispatched)
        self.orch.log.transition_work_item(rid, request.work_item_id, revision=request.work_revision,
                                           state=request.work_state, detail=request.work_detail)
        return self._snapshot_reply(t("work.saved"), request.action, rid)

    def _on_work_link(self, request: WorkLinkRequest, room: Dict[str, Any], _reserved: Reserved) -> Reply:
        from concile.work_panel import reconcile_job

        rid = room["room_id"]
        reconcile_job(self.orch.log, rid, request.work_item_id, request.work_revision,
                      request.work_duplicate_of, request.work_other_revision)
        return self._snapshot_reply(t("work.saved"), request.action, rid)

    def _on_work_forward(self, request: WorkForwardRequest, room: Dict[str, Any], _reserved: Reserved) -> Reply:
        confirm_draft(self.orch, room, request.work_draft_id)
        return self._snapshot_reply(t("work.saved"), request.action, room["room_id"])

    def _on_work_check(self, request: WorkScheduleRequest, room: Dict[str, Any], _reserved: Reserved) -> Reply:
        from concile.work_checks import schedule_check

        rid = room["room_id"]
        schedule_check(self.orch, rid, request.work_item_id, request.work_revision, immediate=request.work_check_now)
        return self._snapshot_reply(t("work.saved"), request.action, rid)

    def _on_request_context_gap(self, request: RequestContextGapRequest, room: Dict[str, Any], _reserved: Reserved) -> Reply:
        rid = room["room_id"]
        if not self.orch.log.request_context_gap(rid, request.seat_handle, request.seq, request.revision):
            raise ValueError(t("context.gap_changed"))
        return self._snapshot_reply(t("context.gap_queued", seat=request.seat_handle), request.action, rid)

    def _on_update_seats(self, request: UpdateSeatsRequest, room: Dict[str, Any], _reserved: Reserved) -> Reply:
        rid = room["room_id"]
        self.orch.log.ensure_room(room_id=rid, seat_configs=request.seat_configs, must_exist=True,
                                  separate_access_changes=True)
        return self._snapshot_reply(t("dispatch.app.seats_updated", room=rid), request.action, rid)

    def _on_set_access_all(self, request: SetAccessAllRequest, room: Dict[str, Any], _reserved: Reserved) -> Reply:
        rid, mode = room["room_id"], request.mode
        updated = []
        for cfg in room["seat_configs"]:
            copy = dict(cfg)
            copy["access_mode"] = full_access_mode_for(copy["provider"]) if mode in ("full-access", "turbo") else mode
            updated.append(copy)
        self.orch.log.ensure_room(room_id=rid, seat_configs=updated, default_access_mode=mode, must_exist=True)
        return self._snapshot_reply(t("dispatch.app.access_changed", mode=mode), request.action, rid)

    def _on_record_decision(self, request: RecordDecisionRequest, room: Dict[str, Any], _reserved: Reserved) -> Reply:
        rid = room["room_id"]
        ev = self.orch.log.append_event(rid, author_seat="user", kind="decision", content=request.prompt)
        return self._snapshot_reply(t("dispatch.app.decision", event=ev["event_id"]), request.action, rid, event=ev)

    def _on_steer(self, request: SteerRequest, room: Dict[str, Any], reserved: Reserved) -> Reply:
        rid = room["room_id"]
        try:
            res = self.orch.steer_seat(rid, request.prompt, seat_handle=request.seat_handle, run_id=request.run_id,
                                       expected_turn_id=request.expected_turn_id)
        except (ValueError, RuntimeError) as exc:
            self.orch.ledger.update_request(reserved[0], scope_room_id=reserved[1], status="failed",
                                            result={"error": redact_text(error_text(exc))[:400]})
            raise
        return self._snapshot_reply(t("dispatch.app.steer", room=rid), request.action, rid, steer=res)

    def _on_stop_run(self, request: StopRunRequest, room: Dict[str, Any], _reserved: Reserved) -> Reply:
        rid = room["room_id"]
        stopped = self.orch.stop_room_run(rid, run_id=(request.run_id or "").strip() or None,
                                          seat_handles=request.seat_handles)
        return self._snapshot_reply(t("dispatch.app.stop", count=len(stopped.get("stopped") or [])), request.action,
                                    rid, **stopped)

    def _on_reset_sessions(self, request: ResetSessionsRequest, room: Dict[str, Any], _reserved: Reserved) -> Reply:
        rid = room["room_id"]
        self.orch.log.clear_seat_sessions(rid)
        return self._snapshot_reply(t("dispatch.app.reset", room=rid), request.action, rid)

    def _on_reconcile_goals(self, request: ReconcileGoalsRequest, room: Dict[str, Any], _reserved: Reserved) -> Reply:
        rid = room["room_id"]
        report = self.orch.reconcile_goals(room_id=rid)
        return self._snapshot_reply(t("dispatch.app.reconcile", room=rid), request.action, rid, reconcile=report)

    def _on_resolve_interaction(self, request: ResolveInteractionRequest, room: Dict[str, Any],
                                _reserved: Reserved) -> Reply:
        rid, iid = room["room_id"], request.interaction_id.strip()
        resolved = self.orch.resolve_interaction(
            rid, iid, decision=request.decision.strip(), resume_now=request.resume_now, answers=request.answers,
            text=request.text, seat_handle=request.seat_handle or None,
            expected_goal_revision=request.expected_goal_revision,
            expected_attempt_id=request.expected_attempt_id or None,
            expected_workspace_anchor_hash=request.expected_workspace_anchor_hash or None,
            expected_policy_hash=request.expected_policy_hash or None,
            expected_provider_request_id=request.expected_provider_request_id or None,
        )
        return self._snapshot_reply(t("dispatch.app.interaction_done", interaction=iid), request.action, rid,
                                    **resolved)

    def _on_discuss(self, request: DiscussRequest, room: Dict[str, Any], reserved: Reserved) -> Reply:
        rid = room["room_id"]
        dispatched = self.orch.send_message(SendRequest(
            room_id=rid, prompt=request.prompt, mode="discuss", reserved_request=reserved, wait_seconds=0))
        return self._snapshot_reply(t("dispatch.app.discuss", run=dispatched["run_id"]), request.action, rid,
                                    **dispatched)

    def _on_send(self, request: SendChatRequest, room: Dict[str, Any], reserved: Reserved) -> Reply:
        rid = room["room_id"]
        dispatched = self.orch.send_message(SendRequest(
            room_id=rid, prompt=request.prompt.strip(), mode="chat", explicit_targets=request.targets or None,
            attachment_ids=request.attachment_ids, reserved_request=reserved, wait_seconds=0,
            expected_auto_mode=request.expected_auto_mode, expected_auto_max_rounds=request.expected_auto_max_rounds,
        ))
        snap_rid = str(dispatched.get("room_id") or rid) if dispatched.get("forked_room") else rid
        return self._snapshot_reply(t("dispatch.app.sent", run=dispatched["run_id"]), request.action, snap_rid,
                                    **dispatched)

    def _on_upload_attachment(self, request: UploadAttachmentRequest, room: Dict[str, Any],
                              _reserved: Reserved) -> Reply:
        rid = room["room_id"]
        fname = request.filename.strip()
        mime = request.mime_type.strip() or None
        seat_h = request.seat_handle.strip() or None
        if request.file_path:
            rec = self.orch.attachments.add_from_path(
                rid, request.file_path, workspace_path=room.get("workspace_path") or None,
                allowed_dirs=room.get("extra_dirs") or None, mime_type=mime, filename=fname or None, seat_handle=seat_h,
            )
        elif request.base64_data is not None:
            try:
                raw_bytes = base64.b64decode(request.base64_data.encode("ascii"), validate=True)
            except ValueError as error:
                raise ValueError(t("dispatch.app.attachment_encoding")) from error
            default_name = "attachment" + _MIME_EXTENSIONS.get((mime or "").split(";", 1)[0].strip().lower(), ".txt")
            rec = self.orch.attachments.add_bytes(rid, raw_bytes, filename=fname or default_name, mime_type=mime,
                                                  seat_handle=seat_h)
        else:
            rec = self.orch.attachments.add_bytes(rid, str(request.text).encode("utf-8"), filename=fname or "note.txt",
                                                  mime_type=mime or "text/plain", seat_handle=seat_h)
        return self._snapshot_reply(t("dispatch.app.attachment_saved", attachment=rec["attachment_id"]),
                                    request.action, rid, attachment=rec)

    def _on_delete_attachment(self, request: DeleteAttachmentRequest, room: Dict[str, Any],
                              _reserved: Reserved) -> Reply:
        rid, att_id = room["room_id"], request.attachment_id.strip()
        deleted = self.orch.attachments.delete_attachment(rid, att_id, seat_handle=request.seat_handle.strip() or None)
        text = t("dispatch.app.attachment_deleted" if deleted else "dispatch.app.attachment_absent", attachment=att_id)
        return self._snapshot_reply(text, request.action, rid, deleted=deleted, attachment_id=att_id)

    def _on_worktree_action(self, request: WorktreeActionRequest, room: Dict[str, Any],
                            _reserved: Reserved) -> Reply:
        rid, sub, seat_h, pl = room["room_id"], request.op, request.seat, request.payload
        ws = str(room.get("workspace_path") or "")
        if sub in ("create", "inspect", "preview_patch", "apply_patch") and not seat_h:
            raise ValueError(t("dispatch.app.worktree_seat", operation=sub))
        res: Any
        if sub == "list":
            res = self.orch.worktrees.list_worktrees(rid)
        elif sub == "plan":
            seats = list(pl.writer_seats or [c["handle"] for c in room["seat_configs"] if c.get("enabled")])
            if pl.provision:
                res = self.orch.activate_isolation(room, seats, provision=True, primary_writer=pl.primary_writer)
            else:
                res = self.orch.worktrees.plan_writer_isolation(ws, seats, provision=False,
                                                                primary_writer=pl.primary_writer)
        elif sub == "create":
            with self.orch.log.worktree_change(rid) as conn:
                res = self.orch.worktrees.provision_worktree(rid, seat_h, ws, base_commit=pl.base_commit)
                bound_seat = str(res.get("seat_handle") or normalize_seat_handle(seat_h))
                self.orch.log.set_room_worktree_enabled(rid, True, bindings={bound_seat: res["worktree_path"]},
                                                        connection=conn)
        elif sub == "inspect":
            res = self.orch.worktrees.inspect_worktree(rid, seat_h)
        elif sub == "preview_patch":
            res = self.orch.worktrees.preview_patch(rid, seat_h, workspace=ws)
        elif sub == "apply_patch":
            res = self.orch.worktrees.apply_patch(rid, seat_h, expected_base_commit=pl.expected_base_commit,
                                                  expected_patch_sha256=pl.expected_patch_sha256, workspace=ws)
        elif sub == "prune":
            res = self._prune_worktrees(room)
        else:  # set_enabled (`WorktreeActionRequest.check` admits no other subaction)
            res = self.orch.worktrees.set_enabled(pl.enabled)
        if sub == "apply_patch":
            receipt = "apply_patch" if res["applied"] else "empty_patch"
            text = t(f"dispatch.app.worktree.{receipt}", seat=seat_h, count=len(res["changed_files"]))
        else:
            text = t(f"dispatch.app.worktree.{sub}")
        return self._snapshot_reply(text, request.action, rid, subaction=sub, result=res)

    def _prune_worktrees(self, room: Dict[str, Any]) -> Dict[str, Any]:
        rid = room["room_id"]
        with self.orch.log.worktree_change(rid) as conn:
            res = self.orch.worktrees.prune_worktrees(rid)
            pruned_handles = [p["seat_handle"] for p in (res.get("pruned") or []) if p.get("seat_handle")]
            if pruned_handles:
                conn.executemany(
                    "DELETE FROM room_worktree_bindings WHERE room_id = ? AND seat_handle = ?",
                    [(rid, h) for h in pruned_handles],
                )
                rem = conn.execute("SELECT 1 FROM room_worktree_bindings WHERE room_id = ? LIMIT 1", (rid,)).fetchone()
                if rem is None and not room.get("primary_writer"):
                    self.orch.log.set_room_worktree_enabled(rid, False, connection=conn)
        return res

    def _on_workflow_action(self, request: WorkflowActionRequest, room: Dict[str, Any], reserved: Reserved) -> Reply:
        rid, sub, pl = room["room_id"], request.op, request.payload
        bound = None
        if sub not in ("list", "start", "create", "set_enabled"):
            bound = self.orch.workflows.get_workflow(pl.workflow_id)
            if not bound or bound["room_id"] != rid:
                raise ValueError(t("dispatch.app.workflow_missing"))
        res: Any
        if sub == "list":
            res = self.orch.workflows.list_workflows(rid)
        elif sub in ("start", "create"):
            res = self._start_workflow(request, room, reserved)
        elif sub in ("resume", "verify"):
            if sub == "verify" and not all(step["status"] == "completed" for step in bound["steps"]):
                raise ValueError(t("dispatch.app.workflow_verify"))
            raw_v = pl.verifier_seat.strip()
            res = self.orch.resume_workflow(rid, pl.workflow_id, verifier_seat=normalize_seat_handle(raw_v) if raw_v else "",
                                            verify_only=sub == "verify", reserved_request=reserved)
        elif sub == "get":
            res = self.orch.workflows.get_workflow(pl.workflow_id)
        elif sub == "pause":
            res = self.orch.workflows.pause_workflow(pl.workflow_id, reason=pl.reason)
        elif sub == "cancel":
            res = self.orch.workflows.cancel_workflow(pl.workflow_id, reason=pl.reason)
        elif sub == "export":
            res = self.orch.workflows.export_workflow(pl.workflow_id)
        elif sub == "create_handover":
            res = self._create_handover(request, room)
        else:  # set_enabled (`WorkflowActionRequest.check` admits no other subaction)
            res = self.orch.workflows.set_enabled(pl.enabled)
        if sub in ("pause", "cancel") and bound and bound.get("driver_run_id"):
            self.orch.stop_room_run(rid, run_id=bound["driver_run_id"])
        return self._snapshot_reply(t(f"dispatch.app.workflow.{sub}"), request.action, rid, subaction=sub, result=res)

    def _start_workflow(self, request: WorkflowActionRequest, room: Dict[str, Any], reserved: Reserved) -> Any:
        rid, pl = room["room_id"], request.payload
        enabled = [c["handle"] for c in room["seat_configs"] if c["enabled"]]
        raw_builder = (pl.builder_seat or request.seat_handle or next(iter(enabled), "")).strip()
        raw_verifier = pl.verifier_seat.strip()
        builder = normalize_seat_handle(raw_builder) if raw_builder else ""
        verifier = normalize_seat_handle(raw_verifier) if raw_verifier else ""
        if builder not in enabled or (verifier and verifier not in enabled):
            raise ValueError(t("dispatch.app.workflow_roles"))
        res = self.orch.workflows.start_workflow(
            room_id=rid, kind=pl.kind or "teamwork", objective=pl.objective or request.prompt,
            acceptance_criteria=pl.acceptance_criteria, builder_seat=builder, verifier_seat=verifier,
            goal_id=pl.goal_id, budget=pl.budget, verifier_budget=pl.verifier_budget, steps=pl.steps,
        )
        if request.op == "start":
            execution = self.orch.resume_workflow(rid, res["workflow_id"], reserved_request=reserved)
            res = {**self.orch.workflows.get_workflow(res["workflow_id"]), "run_id": execution["run_id"]}
        return res

    def _create_handover(self, request: WorkflowActionRequest, room: Dict[str, Any]) -> Any:
        rid, pl = room["room_id"], request.payload
        tgt_seat = pl.target_seat or request.seat_handle
        tgt_cfg = next((c for c in room["seat_configs"] if c["handle"] == normalize_seat_handle(tgt_seat)),
                       None) if tgt_seat else None
        if not tgt_cfg or not tgt_cfg.get("enabled"):
            raise PermissionError(t("dispatch.app.handover_seat"))
        tgt_prov = tgt_cfg["provider"]
        if (tgt_caps := self.orch.instances.seat_caps(tgt_cfg)) is None or tgt_caps.native_goal == "none":
            raise ValueError(t("dispatch.app.handover_provider"))  # the target resumes the goal natively
        if pl.target_provider and pl.target_provider.strip().lower() != tgt_prov:
            raise PermissionError(t("dispatch.app.handover_mismatch"))
        tgt_mode = self.orch.scopes.seat_execution_scope(room, tgt_cfg)[1]
        tgt_pol = self.orch.instances.seat_access_policy(tgt_cfg, tgt_mode)
        tgt_pol["policy_hash"] = self.orch.scopes.compute_seat_policy_hash(rid, tgt_cfg["handle"])
        return self.orch.workflows.create_handover_interaction(
            pl.workflow_id, goal_id=pl.goal_id, source_seat=pl.source_seat, target_seat=tgt_cfg["handle"],
            target_provider=tgt_prov, target_policy=tgt_pol, diff_ref=pl.diff_ref, test_evidence=pl.test_evidence,
            workspace_payload=pl.workspace_payload,
        )

    def _on_schedule_action(self, request: ScheduleActionRequest, room: Dict[str, Any], _reserved: Reserved) -> Reply:
        rid, sub, pl = room["room_id"], request.op, request.payload
        res: Any
        if sub == "list":
            res = self.orch.scheduler.list_schedules(room_id=rid)
        elif sub == "create":
            res = self.orch.scheduler.create_schedule(
                room_id=rid, seat_handle=pl.seat_handle or request.seat_handle or room["seat_configs"][0]["handle"],
                kind=pl.kind or "once", expr=pl.expr if pl.expr is not None else "",
                prompt=pl.prompt or request.prompt, budget=pl.budget, missed_policy=pl.missed_policy or "coalesce_one",
            )
        elif sub in ("pause", "resume"):
            toggle = self.orch.scheduler.pause_schedule if sub == "pause" else self.orch.scheduler.resume_schedule
            res = toggle(pl.schedule_id, room_id=rid)
            if res is None:
                raise ValueError(t("dispatch.unknown_schedule", sid=pl.schedule_id))
        elif sub == "delete":
            res = {"deleted": self.orch.scheduler.delete_schedule(pl.schedule_id, room_id=rid)}
        else:  # set_enabled (`ScheduleActionRequest.check` admits no other subaction)
            res = {"enabled": self.orch.scheduler.set_enabled(pl.enabled)}
        receipt = "delete_skipped" if sub == "delete" and not res["deleted"] else sub
        return self._snapshot_reply(t(f"dispatch.app.schedule.{receipt}"), request.action, rid, subaction=sub,
                                    result=res)


Handler = Callable[[ServerDispatchMixin, Any, Optional[Dict[str, Any]], Reserved], Reply]
_HANDLERS: Dict[Type[DispatchRequest], Handler] = {
    SendChatRequest: ServerDispatchMixin._on_send,
    DiscussRequest: ServerDispatchMixin._on_discuss,
    CreateRoomRequest: ServerDispatchMixin._on_create_room,
    DeleteRoomRequest: ServerDispatchMixin._on_delete_room,
    UpdateRoomRequest: ServerDispatchMixin._on_update_room,
    SetRoomFlagsRequest: ServerDispatchMixin._on_set_room_flags,
    ForkRoomRequest: ServerDispatchMixin._on_fork_room,
    CopyRoomRequest: ServerDispatchMixin._on_copy_room,
    ConfirmGoalRequest: ServerDispatchMixin._on_confirm_goal,
    WorkCreateRequest: ServerDispatchMixin._on_work_create,
    WorkReviewRequest: ServerDispatchMixin._on_work_review,
    WorkTeamRequest: ServerDispatchMixin._on_work_team,
    WorkUpdateRequest: ServerDispatchMixin._on_work_update,
    WorkLinkRequest: ServerDispatchMixin._on_work_link,
    WorkForwardRequest: ServerDispatchMixin._on_work_forward,
    WorkScheduleRequest: ServerDispatchMixin._on_work_check,
    RequestContextGapRequest: ServerDispatchMixin._on_request_context_gap,
    UpdateSeatsRequest: ServerDispatchMixin._on_update_seats,
    SetAccessAllRequest: ServerDispatchMixin._on_set_access_all,
    RecordDecisionRequest: ServerDispatchMixin._on_record_decision,
    SteerRequest: ServerDispatchMixin._on_steer,
    StopRunRequest: ServerDispatchMixin._on_stop_run,
    ResetSessionsRequest: ServerDispatchMixin._on_reset_sessions,
    SetLocaleRequest: ServerDispatchMixin._on_set_locale,
    ResolveInteractionRequest: ServerDispatchMixin._on_resolve_interaction,
    ReconcileGoalsRequest: ServerDispatchMixin._on_reconcile_goals,
    UploadAttachmentRequest: ServerDispatchMixin._on_upload_attachment,
    DeleteAttachmentRequest: ServerDispatchMixin._on_delete_attachment,
    WorktreeActionRequest: ServerDispatchMixin._on_worktree_action,
    WorkflowActionRequest: ServerDispatchMixin._on_workflow_action,
    ScheduleActionRequest: ServerDispatchMixin._on_schedule_action,
    InstanceActionRequest: ServerDispatchMixin._on_instance_action,
    SearchRequest: ServerDispatchMixin._on_search,
    ExportRoomRequest: ServerDispatchMixin._on_export_room,
    ExportRoomChunkRequest: ServerDispatchMixin._on_export_room_chunk,
    ImportRoomRequest: ServerDispatchMixin._on_import_room,
}
# `request_status` reads the journal and is answered before journaling (`ConcileServer._tool_app_dispatch`).
_UNJOURNALED: Dict[str, Type[DispatchRequest]] = {"request_status": RequestStatusRequest}

# The handler table: every journaled action -> (its request type, its handler). A request type without a
# handler fails at import time, so `REQUEST_TYPES`, the schema and this table cannot drift apart.
DISPATCH_TABLE: Dict[str, Tuple[Type[DispatchRequest], Handler]] = {
    action: (cls, _HANDLERS[cls]) for action, cls in REQUEST_TYPES.items() if action not in _UNJOURNALED
}
