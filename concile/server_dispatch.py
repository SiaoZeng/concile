"""Journaled dispatch execution, input validation, and action routing for ConcileServer."""

from __future__ import annotations

import base64
import time
import uuid
from typing import Any, Dict, List, Optional

from concile.event_log import VALID_ACCESS_MODES
from concile.event_log_rooms import RoomNotFoundError
from concile.i18n import normalize_locale, t
from concile.log import get_logger
from concile.orchestrator_cancel import RoomDeletionRejected
from concile.orchestrator_catalog import InstanceRejected
from concile.providers.drivers import ROOM_STEER_DISPATCH_ACTION, is_valid_instance_id
from concile.providers.instances import validate_instance
from concile.providers.registry import full_access_mode_for
from concile.redaction import normalize_seat_handle, redact_text
from concile.slash_commands import parse_slash_command

logger = get_logger(__name__)

_MAX_WORKFLOW_WAIT_SECONDS = 1810
_ROOM_DELETE_IDLE_TIMEOUT_SECONDS = 20.0
# Room-scoped actions that stay available while the room is being deleted (they start no work).
_ROOM_ACTIONS_ALLOWED_WHILE_DELETING = frozenset({"stop_run"})


def _workflow_wait_seconds(args: Dict[str, Any]) -> int:
    if (str(args.get("action") or "").strip().lower() != "workflow_action" or
            str(args.get("subaction") or "").strip().lower() not in {"start", "resume", "verify"}):
        return 0
    try:
        return max(0, min(_MAX_WORKFLOW_WAIT_SECONDS, int(args.get("wait_seconds") or 0)))
    except (ValueError, TypeError, OverflowError) as error:
        raise ValueError(t("dispatch.app.integer", field="wait_seconds")) from error



DISPATCH_ACTIONS = [
    "send", "request_status", "discuss", "create_room", "delete_room", "update_room", "set_room_flags",
    "fork_room", "copy_room", "update_seats", "set_access_all", "record_decision", ROOM_STEER_DISPATCH_ACTION,
    "steer_seat",
    "stop_run", "reset_sessions", "set_locale", "resolve_interaction", "reconcile_goals",
    "upload_attachment", "delete_attachment", "worktree_action", "workflow_action", "schedule_action",
    "instance_action",
]
INSTANCE_SUBACTIONS = ("list", "save", "delete", "enable")



def _validate_instance_input(args: Dict[str, Any]) -> None:
    """Pure `instance_action` checks before any write (rejections are journaled as `failed`).

    Messages name fields and env entry names only, never a value (`providers.instances.validate_instance`).
    """
    sub = str(args.get("subaction") or "list").strip().lower()
    if sub not in INSTANCE_SUBACTIONS:
        raise ValueError(t("dispatch.app.instance.subaction", subaction=repr(redact_text(sub)[:40])))
    if sub == "list":
        return
    iid = args.get("instance_id")
    if not is_valid_instance_id(iid):
        raise ValueError(t("dispatch.app.id_invalid", field="instance_id"))
    if "enabled" in args and not isinstance(args["enabled"], bool):
        raise ValueError(t("instance.invalid", detail="`enabled` must be a boolean"))
    if sub != "save":
        return
    try:
        validate_instance(instance_id=iid, driver=args.get("driver"), label=args.get("label") or "",
                          config=args.get("config"), env=args.get("env"), enabled=args.get("enabled", True))
    except ValueError as exc:
        raise ValueError(t("instance.invalid", detail=redact_text(str(exc))[:300])) from None


# Action-specific pure input checks (run by `_validate_dispatch_input`).
_INPUT_CHECKS = {"workflow_action": _workflow_wait_seconds, "instance_action": _validate_instance_input}


class ServerDispatchMixin:
    """Journaled dispatch execution, input validation, and action routing for ConcileServer."""

    # Upper bound for a room's seats to become idle before `delete_room` gives up (tests inject less).
    room_delete_idle_timeout: float = _ROOM_DELETE_IDLE_TIMEOUT_SECONDS

    def _wait_for_workflow_result(self, reply: Dict[str, Any], args: Dict[str, Any]) -> None:
        data = reply["structured"]
        result = data.get("result") if isinstance(data.get("result"), dict) else {}
        subaction = str(data.get("subaction") or args.get("subaction") or "").strip().lower()
        run_id = str(result.get("run_id") or data.get("run_id") or "")
        if subaction not in ("start", "resume", "verify") or not run_id:
            return
        deadline = time.monotonic() + _workflow_wait_seconds(args)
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

    def _allowed_during_drain(self, action: str, args: Dict[str, Any]) -> bool:
        if not self.is_draining():
            return True
        if action == "resolve_interaction":
            if args.get("resume_now") is True:
                return False
            try:
                interaction = self.orch.ledger.get_interaction(args.get("interaction_id"))
            except ValueError:
                logger.debug("drain check: interaction lookup rejected the id", exc_info=True)
                return False
            if interaction and interaction["kind"] in {"rewind_confirm", "handover_confirm"}:
                return str(args.get("decision") or "").strip().lower() in {"deny", "reject", "cancel"}
            return True
        if action == "send":
            command = parse_slash_command(str(args.get("prompt") or ""))
            return bool(command and (command.name == "stop" or (
                command.name == "goal" and command.action in {"status", "pause", "clear"})))
        permitted = {"schedule_action": {"list"}, "workflow_action": {"list", "get", "export", "pause", "cancel"},
                     "worktree_action": {"list", "inspect", "preview_patch"}, "instance_action": {"list"}}
        if action in permitted:
            return str(args.get("subaction") or "list").strip().lower() in permitted[action]
        return action in {"stop_run", "copy_room"}

    def _journaled_dispatch(self, args: Dict[str, Any], request_id: Optional[str], scope: str, action: str) -> Dict[str, Any]:
        request_id = request_id or uuid.uuid4().hex
        reservation = self.orch.ledger.reserve_request(
            request_id, scope_room_id=scope, action=action, payload=args,
        )
        if not reservation["created"]:
            return self._dispatch_receipt(reservation["record"])
        try:
            self._validate_dispatch_input(action, args)
        except ValueError as exc:
            record = self.orch.ledger.update_request(
                request_id, scope_room_id=scope, status="failed", result={"error": redact_text(str(exc))[:400]},
            )
            return self._dispatch_receipt(record)
        try:
            reply = self._execute_app_dispatch(args, (request_id, scope))
        except (RoomDeletionRejected, RoomNotFoundError, InstanceRejected) as exc:
            # Refused before any state change: the outcome is known, so the journal records a failure.
            record = self.orch.ledger.update_request(
                request_id, scope_room_id=scope, status="failed", result={"error": redact_text(str(exc))[:400]},
            )
            return self._dispatch_receipt(record)
        except Exception as exc:
            record = self.orch.ledger.update_request(
                request_id, scope_room_id=scope, status="outcome_unknown",
                result={"error": redact_text(str(exc))[:400]},
            )
            if record["status"] == "failed":
                return self._dispatch_receipt(record)
            raise
        data = reply["structured"]
        data["client_request_id"] = request_id
        effective_run_id = data.get("run_id") or (
            data["result"].get("run_id") if isinstance(data.get("result"), dict) else None
        )
        if action in ("send", "discuss", "workflow_action") and effective_run_id:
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

    def _dispatch_receipt(self, record: Dict[str, Any]) -> Dict[str, Any]:
        status = record["status"]
        result = record["result"]
        run = self.orch.log.get_run(record["run_id"]) if record["run_id"] else None
        if status != "completed" and run is None:
            detail = result.get("error") or status
            if status == "failed" and result.get("reason") == "legacy_writer_rejection":
                detail = t("request.chat_not_sent", self.orch._effective_locale())
            message = detail if status == "failed" else t(
                "request.unconfirmed", self.orch._effective_locale(), request_id=record["client_request_id"], detail=detail)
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
            room_obj = self.orch.log.get_room(room_id) or {}
            if cmode == "room_id":
                extra_copy["copied_text"] = room_id
            elif cmode == "workspace":
                extra_copy["copied_text"] = room_obj.get("workspace_path") or ""
            elif cmode == "last_round":
                extra_copy["copied_text"] = self.orch.log.export_room_markdown(room_id, last_round_only=True)
            else:
                extra_copy["copied_text"] = self.orch.log.export_room_markdown(room_id, last_round_only=False)
        return {
            "text": t("request.accepted" if run else "request.completed",
                      self.orch._effective_locale(), request_id=record["client_request_id"]),
            "structured": {
                **result, **snapshot, **extra_copy, "action": record["action"], "deduplicated": True,
                "client_request_id": record["client_request_id"], "request_status": status,
                "run_id": record["run_id"], **({"run": run} if run else {}),
            },
        }

    @staticmethod
    def _validate_dispatch_input(action: str, args: Dict[str, Any]) -> None:
        """Pure checks run after reservation and before any business operation."""
        if action not in DISPATCH_ACTIONS:
            raise ValueError(t("dispatch.app.action_invalid", action=repr(action)))
        if action in _INPUT_CHECKS:
            _INPUT_CHECKS[action](args)
        if action == "set_locale" and not normalize_locale(str(args.get("locale") or "").strip()):
            raise ValueError(t("dispatch.app.locale_invalid", value=repr(args.get("locale") or "")))
        if action in ("send", "record_decision") and not str(args.get("prompt") or "").strip():
            raise ValueError(t("dispatch.app.prompt"))
        if action == "update_seats" and (not isinstance(args.get("seat_configs"), list) or not args["seat_configs"]):
            raise ValueError(t("dispatch.app.seats_input"))
        if action == "set_access_all" and str(args.get("access_mode") or "").strip().lower() not in VALID_ACCESS_MODES:
            raise ValueError(t("dispatch.app.access_invalid", mode=repr(args.get("access_mode") or "")))
        if action == "resolve_interaction" and not all(str(args.get(k) or "").strip() for k in ("interaction_id", "decision")):
            raise ValueError(t("dispatch.app.interaction_input"))

    def _instance_action(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """Provider-instance CRUD (global scope). Env overlays carry secrets only as references."""
        sub = str(args.get("subaction") or "list").strip().lower()
        iid = str(args.get("instance_id") or "").strip().lower()
        if sub == "save":
            res: Any = self.orch.save_provider_instance(
                instance_id=iid, driver=str(args.get("driver") or ""), label=str(args.get("label") or ""),
                config=args.get("config"), env=args.get("env"), enabled=bool(args.get("enabled", True)))
        elif sub == "delete":
            res = {"instance_id": iid, "deleted": self.orch.delete_provider_instance(iid)}
        elif sub == "enable":
            res = self.orch.set_provider_instance_enabled(iid, bool(args.get("enabled", True)))
        else:
            res = None
        instances = self.orch.list_provider_instances()
        with self._state_cache_lock:
            self._state_cache.clear()
        self.orch.log._notify_change()
        return {"text": t(f"dispatch.app.instance.{sub}", instance=iid),
                "structured": {"action": "instance_action", "subaction": sub, "result": res, "instances": instances}}

    def _require_existing_room(self, room_id: str) -> Dict[str, Any]:
        """The room `room_id`, or `RoomNotFoundError` (localized) when no such room exists."""
        room = self.orch.log.get_room(room_id)
        if room is None:
            raise RoomNotFoundError(t("room.not_found", self.orch._effective_locale(), room=room_id))
        return room

    def _execute_app_dispatch(self, args: Dict[str, Any], reserved_request: tuple[str, str]) -> Dict[str, Any]:
        action = str(args.get("action") or "").strip().lower()
        if action == "instance_action":  # global: no room
            return self._instance_action(args)

        if action == "set_locale":
            snap_rid = str(args.get("room_id") or "").strip()
            if snap_rid:
                self._require_existing_room(snap_rid)  # refuse before saving: never snapshot (create) a missing room
            saved = self.orch.log.set_locale(normalize_locale(str(args.get("locale") or "").strip()))
            with self._state_cache_lock:
                self._state_cache.clear()
            snap = self.orch.get_snapshot(snap_rid or None)
            return {"text": t("dispatch.app.locale_saved", saved, language=saved), "structured": {"action": action, "locale": saved, **snap}}

        if action == "create_room":
            get_loc = getattr(self.orch.log, "get_locale", None)
            default_title = t("room.default_title", (get_loc() if callable(get_loc) else "") or None)
            req_access = str(args.get("access_mode") or "full-access").strip().lower()
            if req_access not in VALID_ACCESS_MODES:
                req_access = "full-access"
            configs = args.get("seat_configs")
            room = self.orch.log.create_room(
                title=args.get("title") or default_title,
                workspace_path=args.get("workspace") or "",
                seat_configs=configs if isinstance(configs, list) else None,
                layout=str(args.get("layout") or "stream"),
                default_access_mode=req_access,
                serial_writers=bool(args.get("serial_writers", False)),
                mcp_profile=str(args.get("mcp_profile") or "lean"),
                auto_mode=str(args.get("auto_mode") or "off"),
                auto_max_rounds=args.get("auto_max_rounds") if "auto_max_rounds" in args else 12,
                auto_compact=bool(args.get("auto_compact", True)),
            )
            snap = self.orch.get_snapshot(room["room_id"])
            return {"text": t("dispatch.app.room_created", room=room["room_id"]), "structured": {"action": action, **snap}}

        if action == "delete_room":
            rid = str(args.get("room_id") or "").strip()
            if not rid or not self.orch.log.get_room(rid):
                raise ValueError(t("dispatch.app.id_invalid", field="room_id"))
            return self._delete_room(rid)

        # An unknown (never created or deleted) room id raises `RoomNotFoundError`: a dispatch arriving after
        # `delete_room` cannot resurrect the room. Without an id the most recent room is used (first-run
        # bootstrap creates one); `create_room` is the explicit create path.
        room = self.orch.open_room(str(args.get("room_id") or "").strip() or None)
        if action in _ROOM_ACTIONS_ALLOWED_WHILE_DELETING:
            return self._execute_room_action(action, args, room, reserved_request)
        with self.orch.room_work_admission(room["room_id"]):
            return self._execute_room_action(action, args, room, reserved_request)

    def _delete_room(self, rid: str) -> Dict[str, Any]:
        """Fence the room, stop its runs, and delete it only once no seat can still write into it."""
        if not self.orch.begin_room_deletion(rid):
            raise RoomDeletionRejected(t("dispatch.app.room_deleting", room=rid))
        try:
            timeout = float(self.room_delete_idle_timeout)
            # Once fenced, no new run, autopilot session or rolling wave can register for the room, so a
            # single stop reaches every run that will ever exist (it also cancels autopilot sessions).
            # Calls admitted before the fence either registered their run already or are refused at
            # registration; the idle wait covers them, the coordinators and the open wave futures.
            self.orch.stop_room_run(rid)
            if not self.orch.wait_room_idle(rid, timeout):
                logger.warning(
                    "Room deletion aborted: room %s did not become idle within %.1f s (pending: %s)",
                    rid, timeout, ", ".join(self.orch.room_idle_blockers(rid)) or "runs of live peer processes",
                )
                raise RoomDeletionRejected(t("dispatch.app.room_delete_busy", room=rid, seconds=f"{timeout:g}"))
            cleanup_errors: List[str] = []
            try:
                self.orch.worktrees.prune_worktrees(rid)
            except Exception as exc:
                logger.warning("Worktree prune failed during deletion of room %s", rid, exc_info=True)
                cleanup_errors.append(f"worktrees: {redact_text(str(exc))[:200]}")
            self.orch.log.delete_room(rid)
            for step, cleanup in (("seat_locks", self.orch.evict_room_locks),
                                  ("attachments", self.orch.attachments.cleanup_room_attachments)):
                try:
                    cleanup(rid)
                except Exception as exc:
                    logger.warning("Cleanup step %s failed after deletion of room %s", step, rid, exc_info=True)
                    cleanup_errors.append(f"{step}: {redact_text(str(exc))[:200]}")
        finally:
            self.orch.end_room_deletion(rid)
        snap = self.orch.get_snapshot()
        text = (t("dispatch.app.room_deleted_cleanup_failed", room=rid, steps="; ".join(cleanup_errors))
                if cleanup_errors else t("dispatch.app.room_deleted", room=rid))
        return {"text": text, "structured": {"action": "delete_room", "cleanup_errors": cleanup_errors, **snap}}

    def _execute_room_action(self, action: str, args: Dict[str, Any], room: Dict[str, Any],
                             reserved_request: tuple[str, str]) -> Dict[str, Any]:
        rid = room["room_id"]

        if action == "update_room":
            self.orch.log.ensure_room(
                room_id=rid,
                title=args.get("title"),
                workspace_path=args.get("workspace"),
                layout=args.get("layout"),
                default_access_mode=args.get("access_mode"),
                serial_writers=args.get("serial_writers") if "serial_writers" in args else None,
                mcp_profile=args.get("mcp_profile") if "mcp_profile" in args else None,
                auto_mode=args.get("auto_mode") if "auto_mode" in args else None,
                auto_max_rounds=args.get("auto_max_rounds") if "auto_max_rounds" in args else None,
                auto_compact=args.get("auto_compact") if "auto_compact" in args else None,
                must_exist=True,
            )
            snap = self.orch.get_snapshot(rid)
            return {"text": t("dispatch.app.room_updated", room=rid), "structured": {"action": action, **snap}}

        if action == "set_room_flags":
            self.orch.log.set_room_flags(
                rid,
                pinned=args.get("pinned") if isinstance(args.get("pinned"), bool) else None,
                unread=args.get("unread") if isinstance(args.get("unread"), bool) else None,
                archived=args.get("archived") if isinstance(args.get("archived"), bool) else None,
            )
            # If archiving the currently opened room, switch cleanly to the next non-archived room if available.
            next_rid = rid
            if args.get("archived") is True:
                remaining = [r for r in self.orch.log.list_rooms(limit=80) if not r.get("archived") and r["room_id"] != rid]
                if remaining:
                    next_rid = remaining[0]["room_id"]
            snap = self.orch.get_snapshot(next_rid)
            return {"text": t("dispatch.app.flags", room=rid), "structured": {"action": action, **snap}}

        if action == "fork_room":
            forked = self.orch.log.fork_room(
                rid,
                title=args.get("title"),
                layout=args.get("layout"),
            )
            snap = self.orch.get_snapshot(forked["room_id"])
            return {"text": t("dispatch.app.fork", source=rid, target=forked["room_id"]), "structured": {"action": action, **snap}}

        if action == "copy_room":
            copy_mode = str(args.get("copy_mode") or "markdown").strip().lower()
            if copy_mode == "room_id":
                copied = rid
            elif copy_mode == "workspace":
                copied = room.get("workspace_path") or ""
            elif copy_mode == "last_round":
                copied = self.orch.log.export_room_markdown(rid, last_round_only=True)
            else:
                copied = self.orch.log.export_room_markdown(rid, last_round_only=False)
            return {"text": t("dispatch.app.copy"), "structured": {"action": action, "room_id": rid, "copy_mode": copy_mode, "copied_text": copied}}

        if action == "update_seats":
            cfgs = args.get("seat_configs")
            self.orch.log.ensure_room(room_id=rid, seat_configs=cfgs, must_exist=True)
            snap = self.orch.get_snapshot(rid)
            return {"text": t("dispatch.app.seats_updated", room=rid), "structured": {"action": action, **snap}}

        if action == "set_access_all":
            am = str(args.get("access_mode") or "").strip().lower()
            updated = []
            for c in room["seat_configs"]:
                copy = dict(c)
                if am in ("full-access", "turbo"):
                    copy["access_mode"] = full_access_mode_for(copy["provider"])
                else:
                    copy["access_mode"] = am
                updated.append(copy)
            self.orch.log.ensure_room(room_id=rid, seat_configs=updated, default_access_mode=am, must_exist=True)
            snap = self.orch.get_snapshot(rid)
            return {"text": t("dispatch.app.access_changed", mode=am), "structured": {"action": action, **snap}}

        if action == "record_decision":
            ev = self.orch.log.append_event(
                rid,
                author_seat="user",
                kind="decision",
                content=str(args.get("prompt") or ""),
            )
            snap = self.orch.get_snapshot(rid)
            return {"text": t("dispatch.app.decision", event=ev["event_id"]), "structured": {"action": action, "event": ev, **snap}}

        if action in (ROOM_STEER_DISPATCH_ACTION, "steer_seat"):
            try:
                res = self.orch.steer_seat(
                    rid,
                    str(args.get("prompt") or ""),
                    seat_handle=str(args.get("seat_handle") or ""),
                    run_id=str(args.get("run_id") or ""),
                    expected_turn_id=str(args.get("expected_turn_id") or ""),
                )
            except (ValueError, RuntimeError) as exc:
                if reserved_request:
                    self.orch.ledger.update_request(
                        reserved_request[0],
                        scope_room_id=reserved_request[1],
                        status="failed",
                        result={"error": redact_text(str(exc))[:400]},
                    )
                raise
            snap = self.orch.get_snapshot(rid)
            return {"text": t("dispatch.app.steer", room=rid), "structured": {"action": action, "steer": res, **snap}}

        if action == "stop_run":
            seat_handles_arg: Optional[List[str]] = None
            if isinstance(args.get("targets"), list) and args.get("targets"):
                seat_handles_arg = [str(x).strip() for x in args["targets"] if str(x or "").strip()]
                if not seat_handles_arg:
                    raise ValueError(t("dispatch.app.id_invalid", field="targets"))
            elif isinstance(args.get("seat_handle"), str) and args["seat_handle"].strip():
                seat_handles_arg = [args["seat_handle"].strip()]
            clean_run_id = str(args.get("run_id") or "").strip() or None
            stopped = self.orch.stop_room_run(rid, run_id=clean_run_id, seat_handles=seat_handles_arg)
            snap = self.orch.get_snapshot(rid)
            return {"text": t("dispatch.app.stop", count=len(stopped.get("stopped") or [])), "structured": {"action": action, **stopped, **snap}}

        if action == "reset_sessions":
            self.orch.log.clear_seat_sessions(rid)
            snap = self.orch.get_snapshot(rid)
            return {"text": t("dispatch.app.reset", room=rid), "structured": {"action": action, **snap}}

        if action == "reconcile_goals":
            report = self.orch.reconcile_goals(room_id=rid)
            snap = self.orch.get_snapshot(rid)
            return {"text": t("dispatch.app.reconcile", room=rid), "structured": {"action": action, "reconcile": report, **snap}}

        if action == "resolve_interaction":
            iid = str(args.get("interaction_id") or "").strip()
            decision = str(args.get("decision") or "").strip()
            exp_rev = args.get("expected_goal_revision")
            try:
                exp_rev = int(exp_rev) if exp_rev is not None else None
            except (ValueError, TypeError) as error:
                raise ValueError(t("dispatch.app.integer", field="expected_goal_revision")) from error
            resolved = self.orch.resolve_interaction(
                rid,
                iid,
                decision=decision, resume_now=args.get("resume_now") is True,
                answers=args.get("answers") if isinstance(args.get("answers"), dict) else None,
                text=str(args.get("text")) if args.get("text") is not None else None,
                seat_handle=str(args.get("seat_handle")) if args.get("seat_handle") else None,
                expected_goal_revision=exp_rev,
                expected_attempt_id=str(args.get("expected_attempt_id")) if args.get("expected_attempt_id") else None,
                expected_workspace_anchor_hash=(
                    str(args.get("expected_workspace_anchor_hash")) if args.get("expected_workspace_anchor_hash") else None
                ),
                expected_policy_hash=(
                    str(args.get("expected_policy_hash")) if args.get("expected_policy_hash") else None
                ),
                expected_provider_request_id=(
                    str(args.get("expected_provider_request_id")) if args.get("expected_provider_request_id") else None
                ),
            )
            snap = self.orch.get_snapshot(rid)
            return {"text": t("dispatch.app.interaction_done", interaction=iid), "structured": {"action": action, **resolved, **snap}}

        if action == "discuss":
            dispatched = self.orch.send_message(
                room_id=rid,
                prompt=str(args.get("prompt") or ""),
                mode="discuss", reserved_request=reserved_request,
                wait_seconds=0,
            )
            snap = self.orch.get_snapshot(rid)
            return {"text": t("dispatch.app.discuss", run=dispatched["run_id"]), "structured": {"action": action, **dispatched, **snap}}

        if action == "upload_attachment":
            fname = str(args.get("filename") or "").strip()
            mime = str(args.get("mime_type") or "").strip() or None
            seat_h = str(args.get("seat_handle") or "").strip() or None
            if args.get("file_path"):
                rec = self.orch.attachments.add_from_path(
                    rid,
                    str(args["file_path"]),
                    workspace_path=room.get("workspace_path") or None,
                    allowed_dirs=room.get("extra_dirs") or None,
                    mime_type=mime,
                    filename=fname or None,
                    seat_handle=seat_h,
                )
            elif args.get("base64_data") is not None:
                try:
                    raw_bytes = base64.b64decode(str(args["base64_data"]).encode("ascii"), validate=True)
                except ValueError as error:
                    raise ValueError(t("dispatch.app.attachment_encoding")) from error
                mime_ext = {
                    "text/plain": ".txt", "text/markdown": ".md", "application/json": ".json",
                    "text/csv": ".csv", "text/html": ".html", "text/xml": ".xml", "application/xml": ".xml",
                    "application/pdf": ".pdf", "image/png": ".png", "image/jpeg": ".jpg",
                    "image/webp": ".webp", "image/gif": ".gif",
                }
                default_name = "attachment" + mime_ext.get((mime or "").split(";", 1)[0].strip().lower(), ".txt")
                rec = self.orch.attachments.add_bytes(
                    rid,
                    raw_bytes,
                    filename=fname or default_name,
                    mime_type=mime,
                    seat_handle=seat_h,
                )
            elif args.get("text") is not None:
                raw_bytes = str(args["text"]).encode("utf-8")
                rec = self.orch.attachments.add_bytes(
                    rid,
                    raw_bytes,
                    filename=fname or "note.txt",
                    mime_type=mime or "text/plain",
                    seat_handle=seat_h,
                )
            else:
                raise ValueError(t("dispatch.app.attachment_input"))
            snap = self.orch.get_snapshot(rid)
            return {"text": t("dispatch.app.attachment_saved", attachment=rec["attachment_id"]), "structured": {"action": action, "attachment": rec, **snap}}

        if action == "delete_attachment":
            att_id = str(args.get("attachment_id") or "").strip()
            if not att_id:
                raise ValueError(t("dispatch.app.attachment_id"))
            seat_h = str(args.get("seat_handle") or "").strip() or None
            deleted = self.orch.attachments.delete_attachment(rid, att_id, seat_handle=seat_h)
            snap = self.orch.get_snapshot(rid)
            return {"text": t("dispatch.app.attachment_deleted" if deleted else "dispatch.app.attachment_absent", attachment=att_id), "structured": {"action": action, "deleted": deleted, "attachment_id": att_id, **snap}}

        if action == "worktree_action":
            sub = str(args.get("subaction") or "list").strip().lower()
            pl = args.get("payload") if isinstance(args.get("payload"), dict) else {}
            seat_h = str(args.get("seat_handle") or pl.get("seat_handle") or "").strip()
            ws = str(room.get("workspace_path") or "")
            if sub == "list":
                res: Any = self.orch.worktrees.list_worktrees(rid)
            elif sub == "plan":
                seats = list(pl.get("writer_seats") or [c["handle"] for c in room["seat_configs"] if c.get("enabled")])
                if pl.get("provision"):
                    res = self.orch.activate_isolation(room, seats, provision=True, primary_writer=pl.get("primary_writer"))
                else:
                    res = self.orch.worktrees.plan_writer_isolation(ws, seats, provision=False, primary_writer=pl.get("primary_writer"))
            elif sub == "create":
                if not seat_h:
                    raise ValueError(t("dispatch.app.worktree_seat", operation=sub))
                with self.orch.log.worktree_change(rid) as conn:
                    res = self.orch.worktrees.provision_worktree(rid, seat_h, ws, base_commit=pl.get("base_commit"))
                    bound_seat = str(res.get("seat_handle") or normalize_seat_handle(seat_h))
                    self.orch.log.set_room_worktree_enabled(rid, True, bindings={bound_seat: res["worktree_path"]},
                                                            connection=conn)
            elif sub == "inspect":
                if not seat_h:
                    raise ValueError(t("dispatch.app.worktree_seat", operation=sub))
                res = self.orch.worktrees.inspect_worktree(rid, seat_h)
            elif sub == "preview_patch":
                if not seat_h:
                    raise ValueError(t("dispatch.app.worktree_seat", operation=sub))
                res = self.orch.worktrees.preview_patch(rid, seat_h, workspace=ws)
            elif sub == "apply_patch":
                if not seat_h:
                    raise ValueError(t("dispatch.app.worktree_seat", operation=sub))
                res = self.orch.worktrees.apply_patch(
                    rid,
                    seat_h,
                    expected_base_commit=str(pl.get("expected_base_commit") or ""),
                    expected_patch_sha256=str(pl.get("expected_patch_sha256") or ""), workspace=ws,
                )
            elif sub == "prune":
                with self.orch.log.worktree_change(rid) as conn:
                    res = self.orch.worktrees.prune_worktrees(rid)
                    pruned_handles = [p["seat_handle"] for p in (res.get("pruned") or []) if p.get("seat_handle")]
                    if pruned_handles:
                        conn.executemany(
                            "DELETE FROM room_worktree_bindings WHERE room_id = ? AND seat_handle = ?",
                            [(rid, h) for h in pruned_handles],
                        )
                        rem = conn.execute(
                            "SELECT 1 FROM room_worktree_bindings WHERE room_id = ? LIMIT 1", (rid,)
                        ).fetchone()
                        if rem is None and not room.get("primary_writer"):
                            self.orch.log.set_room_worktree_enabled(rid, False, connection=conn)
            elif sub == "set_enabled":
                res = self.orch.worktrees.set_enabled(bool(pl.get("enabled", True)))
            else:
                raise ValueError(t("dispatch.app.worktree_invalid", operation=repr(sub)))
            snap = self.orch.get_snapshot(rid)
            if sub == "apply_patch":
                receipt = "apply_patch" if res["applied"] else "empty_patch"
                text = t(f"dispatch.app.worktree.{receipt}", seat=seat_h, count=len(res["changed_files"]))
            else:
                text = t(f"dispatch.app.worktree.{sub}")
            return {"text": text, "structured": {"action": action, "subaction": sub, "result": res, **snap}}

        if action == "workflow_action":
            sub = str(args.get("subaction") or "list").strip().lower()
            valid_wf_subs = {"list", "start", "create", "resume", "verify", "get", "pause", "cancel", "export", "create_handover", "set_enabled"}
            if sub not in valid_wf_subs:
                raise ValueError(t("dispatch.app.workflow_invalid", operation=repr(sub)))
            pl = args.get("payload") if isinstance(args.get("payload"), dict) else {}
            workflow_id = str(pl.get("workflow_id") or "")
            bound = None
            if sub not in ("list", "start", "create", "set_enabled"):
                bound = self.orch.workflows.get_workflow(workflow_id)
                if not bound or bound["room_id"] != rid:
                    raise ValueError(t("dispatch.app.workflow_missing"))
            if sub == "list":
                res = self.orch.workflows.list_workflows(rid)
            elif sub in ("start", "create"):
                enabled = [c["handle"] for c in room["seat_configs"] if c["enabled"]]
                raw_builder = str(pl.get("builder_seat") or args.get("seat_handle") or next(iter(enabled), "")).strip()
                raw_verifier = str(pl.get("verifier_seat") or "").strip()
                builder = normalize_seat_handle(raw_builder) if raw_builder else ""
                verifier = normalize_seat_handle(raw_verifier) if raw_verifier else ""
                if builder not in enabled or (verifier and verifier not in enabled):
                    raise ValueError(t("dispatch.app.workflow_roles"))
                res = self.orch.workflows.start_workflow(
                    room_id=rid,
                    kind=str(pl.get("kind") or "teamwork"),
                    objective=str(pl.get("objective") or args.get("prompt") or ""),
                    acceptance_criteria=str(pl.get("acceptance_criteria") or ""),
                    builder_seat=builder,
                    verifier_seat=verifier,
                    goal_id=str(pl.get("goal_id") or ""),
                    budget=pl.get("budget") if isinstance(pl.get("budget"), dict) else None,
                    verifier_budget=pl.get("verifier_budget") if isinstance(pl.get("verifier_budget"), dict) else None,
                    steps=pl.get("steps") if isinstance(pl.get("steps"), list) else None,
                )
                if sub == "start":
                    execution = self.orch.resume_workflow(rid, res["workflow_id"], reserved_request=reserved_request)
                    res = {**self.orch.workflows.get_workflow(res["workflow_id"]), "run_id": execution["run_id"]}
            elif sub in ("resume", "verify"):
                if sub == "verify" and not all(step["status"] == "completed" for step in bound["steps"]):
                    raise ValueError(t("dispatch.app.workflow_verify"))
                raw_v = str(pl.get("verifier_seat") or "").strip()
                res = self.orch.resume_workflow(
                    rid, workflow_id,
                    verifier_seat=normalize_seat_handle(raw_v) if raw_v else "",
                    verify_only=sub == "verify",
                    reserved_request=reserved_request,
                )
            elif sub == "get":
                res = self.orch.workflows.get_workflow(str(pl.get("workflow_id") or ""))
            elif sub == "pause":
                res = self.orch.workflows.pause_workflow(str(pl.get("workflow_id") or ""), reason=str(pl.get("reason") or ""))
            elif sub == "cancel":
                res = self.orch.workflows.cancel_workflow(str(pl.get("workflow_id") or ""), reason=str(pl.get("reason") or ""))
            elif sub == "export":
                res = self.orch.workflows.export_workflow(str(pl.get("workflow_id") or ""))
            elif sub == "create_handover":
                tgt_seat = str(pl.get("target_seat") or args.get("seat_handle") or "")
                tgt_cfg = next((c for c in room["seat_configs"] if c["handle"] == normalize_seat_handle(tgt_seat)), None) if tgt_seat else None
                if not tgt_cfg or not tgt_cfg.get("enabled"):
                    raise PermissionError(t("dispatch.app.handover_seat"))
                tgt_prov = tgt_cfg["provider"]
                if (tgt_caps := self.orch._seat_caps(tgt_cfg)) is None or tgt_caps.native_goal == "none":  # resumes the goal natively
                    raise ValueError(t("dispatch.app.handover_provider"))
                if pl.get("target_provider") and str(pl["target_provider"]).strip().lower() != tgt_prov:
                    raise PermissionError(t("dispatch.app.handover_mismatch"))
                tgt_mode = self.orch._seat_execution_scope(room, tgt_cfg)[1]
                tgt_pol = self.orch._seat_access_policy(tgt_cfg, tgt_mode)
                tgt_pol["policy_hash"] = self.orch._compute_seat_policy_hash(rid, tgt_cfg["handle"])
                res = self.orch.workflows.create_handover_interaction(
                    str(pl.get("workflow_id") or ""),
                    goal_id=str(pl.get("goal_id") or ""),
                    source_seat=str(pl.get("source_seat") or ""),
                    target_seat=tgt_cfg["handle"],
                    target_provider=tgt_prov,
                    target_policy=tgt_pol,
                    diff_ref=pl.get("diff_ref"),
                    test_evidence=pl.get("test_evidence"),
                    workspace_payload=pl.get("workspace_payload"),
                )
            elif sub == "set_enabled":
                res = self.orch.workflows.set_enabled(bool(pl.get("enabled", True)))
            if sub in ("pause", "cancel") and bound and bound.get("driver_run_id"):
                self.orch.stop_room_run(rid, run_id=bound["driver_run_id"])
            snap = self.orch.get_snapshot(rid)
            return {"text": t(f"dispatch.app.workflow.{sub}"), "structured": {"action": action, "subaction": sub, "result": res, **snap}}

        if action == "schedule_action":
            sub = str(args.get("subaction") or "list").strip().lower()
            pl = args.get("payload") if isinstance(args.get("payload"), dict) else {}
            if sub == "list":
                res = self.orch.scheduler.list_schedules(room_id=rid)
            elif sub == "create":
                raw_expr = pl.get("expr")
                res = self.orch.scheduler.create_schedule(
                    room_id=rid,
                    seat_handle=str(pl.get("seat_handle") or args.get("seat_handle") or room["seat_configs"][0]["handle"]),
                    kind=str(pl.get("kind") or "once"),
                    expr=raw_expr if raw_expr is not None else "",
                    prompt=str(pl.get("prompt") or args.get("prompt") or ""),
                    budget=pl.get("budget") if isinstance(pl.get("budget"), dict) else None,
                    missed_policy=str(pl.get("missed_policy") or "coalesce_one"),
                )
            elif sub == "pause":
                sid = str(pl.get("schedule_id") or "")
                res = self.orch.scheduler.pause_schedule(sid, room_id=rid)
                if res is None:
                    raise ValueError(t("dispatch.unknown_schedule", sid=sid))
            elif sub == "resume":
                sid = str(pl.get("schedule_id") or "")
                res = self.orch.scheduler.resume_schedule(sid, room_id=rid)
                if res is None:
                    raise ValueError(t("dispatch.unknown_schedule", sid=sid))
            elif sub == "delete":
                res = {"deleted": self.orch.scheduler.delete_schedule(str(pl.get("schedule_id") or ""), room_id=rid)}
            elif sub == "set_enabled":
                res = {"enabled": self.orch.scheduler.set_enabled(bool(pl.get("enabled", True)))}
            else:
                raise ValueError(t("dispatch.app.schedule_invalid", operation=repr(sub)))
            snap = self.orch.get_snapshot(rid)
            receipt = "delete_skipped" if sub == "delete" and not res["deleted"] else sub
            return {"text": t(f"dispatch.app.schedule.{receipt}"), "structured": {"action": action, "subaction": sub, "result": res, **snap}}

        if action == "send":
            prompt = str(args.get("prompt") or "").strip()
            explicit = args.get("targets") if isinstance(args.get("targets"), list) and args.get("targets") else None
            dispatched = self.orch.send_message(
                room_id=rid,
                prompt=prompt,
                mode="chat",
                explicit_targets=explicit,
                attachment_ids=args.get("attachment_ids"), reserved_request=reserved_request,
                wait_seconds=0,
            )
            snap_rid = str(dispatched.get("room_id") or rid) if dispatched.get("forked_room") else rid
            snap = self.orch.get_snapshot(snap_rid)
            return {"text": t("dispatch.app.sent", run=dispatched["run_id"]), "structured": {"action": action, **dispatched, **snap}}

        raise ValueError(t("dispatch.app.action_invalid", action=repr(action)))
