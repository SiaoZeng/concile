"""Concile-managed slash commands answered without a provider turn, and workflow resume (`SlashService`, plan
task 4D). The commands' handlers live in the slash registry (`concile/slash/`, plan task 4F); this service wires
their collaborators (`SlashDeps`). A resumed workflow dispatches through the `TurnDispatcher` port, never through
the turn service."""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Sequence

from concile.dispatch_models import SendRequest
from concile.i18n import keyed_error
from concile.redaction import normalize_seat_handle
from concile.services.ports import Instances, SeatScopes, Steering, TurnDispatcher
from concile.slash import registry as slash_registry
from concile.slash.spec import SlashContext, SlashDeps
from concile.workflow.store import WorkflowError


class SlashService:
    """Concile-native control, inspection and discovery slash commands, and workflow resume."""

    def __init__(self, log: Any, *, ledger: Any, worktrees: Any, workflows: Any, scheduler: Any, attachments: Any,
                 instances: Instances, scopes: SeatScopes, steering: Steering, dispatcher: TurnDispatcher) -> None:
        self.log = log
        self.ledger = ledger
        self.worktrees = worktrees
        self.workflows = workflows
        self.scheduler = scheduler
        self.attachments = attachments
        self._instances = instances
        self._scopes = scopes
        self._steering = steering
        self._dispatcher = dispatcher
        self._deps = SlashDeps(log=log, ledger=ledger, worktrees=worktrees, workflows=workflows, scheduler=scheduler,
                               attachments=attachments, instances=instances, scopes=scopes, steering=steering)

    def handle_concile_slash(
        self,
        *,
        room: Dict[str, Any],
        targets: List[Dict[str, Any]],
        parsed_slash: Any,
        run_locale: str,
        explicit_targets: Optional[Sequence[str]] = None,
    ) -> Optional[Dict[str, Any]]:
        """Execute Concile-native control, inspection, and discovery slash commands without invoking an LLM turn.

        The command's handler comes from the slash registry (`concile.slash.registry`); None when the command runs
        as a provider turn.
        """
        return slash_registry.dispatch(SlashContext(room=room, targets=targets, parsed=parsed_slash,
                                                    locale=run_locale, deps=self._deps,
                                                    explicit_targets=explicit_targets))

    def resume_workflow(self, room_id, workflow_id, *, verifier_seat="", wait_seconds=0, verify_only=False, reserved_request=None):
        wf = self.workflows.get_workflow(workflow_id)
        if not wf or wf["room_id"] != room_id:
            raise keyed_error(ValueError, "workflow.err.unknown")
        verifier = normalize_seat_handle(verifier_seat) if str(verifier_seat or "").strip() else wf["verifier_seat"]
        builders = {step["seat"] or wf["builder_seat"] for step in wf["steps"]}
        if verifier and verifier in builders:
            raise keyed_error(WorkflowError, "workflow.err.verifier_independent")
        if verify_only and not verifier:
            raise keyed_error(WorkflowError, "workflow.err.verifier_independent")
        remaining = {step["seat"] or wf["builder_seat"] for step in wf["steps"] if step["status"] != "completed"}
        if not verify_only and wf["status"] == "rejected":
            failed_indices = (wf.get("verifier_result") or {}).get("evidence_audit", {}).get("failed_step_indices") or []
            if failed_indices:
                for idx in failed_indices:
                    if isinstance(idx, int) and 0 <= idx < len(wf["steps"]):
                        remaining.add(wf["steps"][idx].get("seat") or wf["builder_seat"])
            else:
                remaining.add(wf["builder_seat"])
        handles = remaining | ({verifier} if verifier else set())
        room = self.log.get_room(room_id)
        if not handles or not handles.issubset({cfg["handle"] for cfg in room["seat_configs"] if cfg["enabled"]}):
            raise keyed_error(WorkflowError, "workflow.err.roles_unfilled")
        return self._dispatcher.send_message(SendRequest(
            room_id=room_id, prompt="", explicit_targets=sorted(handles), workflow_id=workflow_id,
            workflow_verifier=verifier, workflow_verify_only=verify_only, wait_seconds=wait_seconds,
            reserved_request=reserved_request,
        ))
