"""Seat execution scopes (plan task 4D): where a seat runs (workspace, its worktree or the primary writer's
workspace), with which effective access mode, the resulting access policy and its drift hash, and the
activation of worktree isolation for a room."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Dict, Optional, Sequence, Tuple

from concile.i18n import t
from concile.log import get_logger
from concile.redaction import normalize_seat_handle
from concile.services.ports import Instances
from concile.services.runtime import effective_locale
from concile.worktree_manager import WorktreeError

logger = get_logger(__name__)


class SeatScopeService:
    """Seat execution scope, room seat policy, policy hash and worktree isolation activation."""

    def __init__(self, log: Any, *, worktrees: Any, instances: Instances) -> None:
        self.log = log
        self.worktrees = worktrees
        self._instances = instances

    def activate_isolation(self, room: Dict[str, Any], seats: Sequence[str], *,
                           provision: bool, primary_writer: Optional[str] = None) -> Dict[str, Any]:
        rid = room["room_id"]
        if not room.get("workspace_path"):
            raise ValueError(t("worktree.reconfigure", effective_locale(self.log)))
        with self.log.worktree_change(rid) as conn:
            plan = self.worktrees.plan_writer_isolation(room["workspace_path"], seats, room_id=rid,
                                                        provision=provision, primary_writer=primary_writer)
            if plan["mode"] == "non_git_single_writer" and not primary_writer and len(seats) != 1:
                raise ValueError(t("worktree.choose_writer", effective_locale(self.log)))
            self.log.set_room_worktree_enabled(
                rid, True, primary_writer=plan["primary_writer"] or "", connection=conn,
                bindings={h: info["worktree_path"] for h, info in plan["worktrees"].items()},
            )
            return plan

    def seat_execution_scope(self, room: Dict[str, Any], seat: Dict[str, Any]) -> Tuple[str, str]:
        workspace = str(room.get("workspace_path") or "")
        mode = "read-only" if seat.get("plan_mode") else (seat.get("access_mode") or room.get("default_access_mode") or "read-only")
        if not room.get("worktree_enabled"):
            return workspace, mode
        primary = room.get("primary_writer")
        if primary:
            if not Path(workspace).is_dir() or self.worktrees.has_commits(workspace):
                raise ValueError(t("worktree.reconfigure", effective_locale(self.log)))
            return workspace, mode if seat["handle"] == primary else "read-only"
        binding = self.log.worktree_binding(room["room_id"], seat["handle"])
        cwd = self.worktrees.dispatch_workspace(room["room_id"], seat["handle"], workspace, binding)
        # A linked checkout separates edits. The provider still enforces the selected access mode.
        return cwd, mode

    def room_seat_policy(self, room: Dict[str, Any], seat: Dict[str, Any], locale: str) -> Dict[str, Any]:
        configured = seat.get("access_mode") or room.get("default_access_mode") or "read-only"
        try:
            _, mode = self.seat_execution_scope(room, seat)
        except (ValueError, WorktreeError, OSError):
            return {"configured_access_mode": configured, "effective_access_mode": "unavailable",
                    "enforceable": False, "blocked": True, "enforcement": "none",
                    "blocks_file_writes": False, "blocks_shell": False, "blocks_mcp_mutations": False,
                    "access_mode_locked": True, "reason": t("worktree.reconfigure", locale)}
        policy = self._instances.seat_access_policy(seat, mode, locale=locale)
        policy["configured_access_mode"] = configured
        # Switching modes cannot fix a blocked reader behind a non-Git primary writer.
        if room.get("worktree_enabled") and room.get("primary_writer") and seat["handle"] != room["primary_writer"]:
            policy["access_mode_locked"] = True
        return policy

    def compute_seat_policy_hash(self, room_id: str, seat_handle: str, *, room=None) -> str:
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
            cwd, effective_mode = self.seat_execution_scope(room, cfg)
        except (ValueError, WorktreeError, OSError):
            logger.debug("could not resolve the seat execution scope for the policy hash", exc_info=True)
            return ""
        pol = self._instances.seat_access_policy(cfg, effective_mode)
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
