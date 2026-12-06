"""Fail-closed access policy of ACP seats and the decisions of the `session/request_permission` bridge.

Pure functions: the adapter asks `decide_without_bridge()` first (live auto-approval of the embedded AGY
client, read-only and workspace-boundary denials) and only forwards what is left to the interactive bridge;
`bridge_outcome()` maps the bridge's answer onto the agent's permission options.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence

from concile.log import get_logger

logger = get_logger(__name__)

FULL_ACCESS_MODES = frozenset({"full-access", "turbo", "danger-full-access"})
_READ_ONLY_SAFE_KINDS = frozenset({"read", "search", "think"})
_MUTATING_FILE_KINDS = frozenset({"edit", "write", "delete", "move"})
_WRITE_OR_EXEC_TITLE_RE = re.compile(
    r"\b(?:write|edit|patch|delete|remove|unlink|rmdir|mkdir|rename|move|replace|create|save|"
    r"exec|execute|bash|shell|terminal|command|run_command|powershell|subprocess|mcp|"
    r"curl|wget|fetch|download|chmod|chown)\b",
    re.IGNORECASE,
)
_PATH_INPUT_KEYS = frozenset({
    "path", "file", "filepath", "file_path", "target", "target_path", "targetpath", "dest", "destination",
    "destination_path", "src", "source", "source_path", "old_path", "new_path", "uri", "cwd", "dir",
    "directory", "workdir", "working_directory", "files", "paths",
})
_ABS_OR_TRAVERSAL_PATH_RE = re.compile(
    r"(?:^|[\s'\"(\[`=])((?:file://)?/(?!/)[A-Za-z0-9._~/@+-]+|[^\s'\",;:`()\[\]{}]*\.\./[^\s'\",;:`()\[\]{}]+)"
)
# Recursive Concile MCP tool calls a live full-access agent must never be allowed to make.
_RECURSIVE_CONCILE_MARKERS = ("concile_open", "concile_concile", "mcp_concile_")
# Options the embedded live-permission client may pick on its own (full access, read-only safe reads).
_LIVE_ALLOW_KINDS = ("allow_once", "allow_always")
_REJECT_KINDS = ("reject_once", "reject_always")
APPROVE_DECISIONS = frozenset({"approve", "allow", "accept", "allow_once", "allow_always", "approve_always", "selected"})


def resolve_acp_access_policy(provider_id: str, access_mode: str, *, approval_bridge_enabled: bool = True) -> Dict[str, Any]:
    """Only advertise modes whose enforcement also covers provider-side tools (ACP: full access only)."""
    norm = (access_mode or "read-only").strip().lower()
    if norm in FULL_ACCESS_MODES:
        return {
            "configured_access_mode": norm, "effective_access_mode": "full-access", "enforceable": True,
            "blocked": False, "enforcement": "acp_full_access", "blocks_file_writes": False, "blocks_shell": False,
            "blocks_mcp_mutations": False, "approval_bridged": bool(approval_bridge_enabled), "reason_key": "",
        }
    return {
        "configured_access_mode": norm, "effective_access_mode": "unavailable", "enforceable": False, "blocked": True,
        "enforcement": "provider_tool_boundary_unverified", "blocks_file_writes": False, "blocks_shell": False,
        "blocks_mcp_mutations": False, "reason_key": "policy.unverified_tool_boundary",
    }


def is_path_within_workspace(candidate_path: str, workspace_path: str) -> bool:
    """Return True strictly when `candidate_path` resolves inside `workspace_path` (symlink & `..` safe)."""
    if not candidate_path or not workspace_path:
        return False
    raw_cand = str(candidate_path).strip()
    if not raw_cand or "\x00" in raw_cand:
        return False
    if raw_cand.startswith("file://"):
        raw_cand = raw_cand[7:]
    raw_ws = str(workspace_path).strip()
    if raw_ws.startswith("file://"):
        raw_ws = raw_ws[7:]
    try:
        ws_root = Path(raw_ws).expanduser().resolve()
        cand_path = Path(raw_cand).expanduser()
        if not cand_path.is_absolute():
            cand_path = ws_root / cand_path
        resolved = cand_path.resolve()
        return os.path.commonpath([str(ws_root), str(resolved)]) == str(ws_root)
    except (OSError, ValueError):
        logger.debug("workspace containment check failed; treating the path as outside", exc_info=True)
        return False


def tool_call_of(params: Mapping[str, Any]) -> Mapping[str, Any]:
    for key in ("toolCall", "tool_call"):
        if isinstance(params.get(key), Mapping):
            return params[key]
    return {}


def _walk_paths(obj: Any, add: Any, *, key_hint: str = "", depth: int = 0) -> None:
    if depth > 6:
        return
    if isinstance(obj, Mapping):
        for k, v in obj.items():
            kl = str(k).strip().lower()
            if kl in _PATH_INPUT_KEYS and isinstance(v, str):
                add(v)
            elif isinstance(v, (Mapping, list)):
                _walk_paths(v, add, key_hint=kl, depth=depth + 1)
    elif isinstance(obj, list):
        for elem in obj:
            if isinstance(elem, str) and key_hint in _PATH_INPUT_KEYS:
                add(elem)
            elif isinstance(elem, (Mapping, list)):
                _walk_paths(elem, add, key_hint=key_hint, depth=depth + 1)


def extract_candidate_paths(params: Mapping[str, Any]) -> List[str]:
    """Collect file/directory paths referenced by an ACP `session/request_permission` payload."""
    found: List[str] = []

    def add(val: Any) -> None:
        if isinstance(val, str) and val.strip() and val.strip() not in found:
            found.append(val.strip())

    tool_call = tool_call_of(params)
    for loc_source in (tool_call.get("locations"), params.get("locations")):
        for loc in loc_source if isinstance(loc_source, list) else ():
            add(loc.get("path") or loc.get("uri") if isinstance(loc, Mapping) else loc)
    for raw_in in (tool_call.get("rawInput"), tool_call.get("raw_input"), params.get("rawInput"), params.get("raw_input")):
        if isinstance(raw_in, (Mapping, list)):
            _walk_paths(raw_in, add)
    title = str(tool_call.get("title") or params.get("title") or "")
    for match in _ABS_OR_TRAVERSAL_PATH_RE.finditer(title):
        add(match.group(1))
    return found


def is_read_only_safe_permission(params: Mapping[str, Any]) -> bool:
    """Return True ONLY when an ACP permission request is unambiguously a read-only inspection."""
    tool_call = tool_call_of(params)
    kind = str(tool_call.get("kind") or params.get("kind") or "").strip().lower()
    if kind not in _READ_ONLY_SAFE_KINDS:
        return False
    title = str(tool_call.get("title") or params.get("title") or "").strip()
    tool_name = str(tool_call.get("name") or tool_call.get("toolName") or "").strip()
    combined = f"{title} {tool_name}".strip()
    return not (combined and _WRITE_OR_EXEC_TITLE_RE.search(combined))


def is_file_mutation_permission(params: Mapping[str, Any]) -> bool:
    tool_call = tool_call_of(params)
    if str(tool_call.get("kind") or params.get("kind") or "").strip().lower() in _MUTATING_FILE_KINDS:
        return True
    title = str(tool_call.get("title") or params.get("title") or "").lower()
    return any(tok in title for tok in ("edit", "write", "patch", "delete", "remove", "move", "rename", "create file"))


def pick_option_id(options: Sequence[Any], *kinds: str) -> Optional[str]:
    """The first permission optionId of the preferred option kinds."""
    for kind in kinds:
        for option in options:
            if isinstance(option, Mapping) and str(option.get("kind") or "") == kind:
                opt_id = option.get("optionId") or option.get("option_id")
                if opt_id:
                    return str(opt_id)
    return None


def _selected(option_id: Optional[str]) -> Dict[str, Any]:
    return {"outcome": "selected", "optionId": option_id} if option_id else {"outcome": "cancelled"}


@dataclass(frozen=True)
class PermissionDecision:
    """The outcome sent to the agent plus the `permission_events` record of the turn."""

    outcome: Mapping[str, Any]
    status: str  # auto_approved | auto_denied | approved | denied | cancelled
    reason: str = ""
    option_id: str = ""


_CANCELLED: Mapping[str, Any] = {"outcome": "cancelled"}


def _outside_workspace(paths: Sequence[str], workspace_path: str) -> bool:
    return any(not is_path_within_workspace(cand, workspace_path) for cand in paths)


def decide_without_bridge(params: Mapping[str, Any], *, access_mode: str, workspace_path: str,
                          live_permissions: bool, bridge_enabled: bool,
                          has_callback: bool) -> Optional[PermissionDecision]:
    """Everything decided before (or instead of) the interactive bridge; None = ask the bridge.

    Fail closed: read-only auto-denies anything that is not an unambiguous read, workspace-edit denies paths
    outside the workspace, a disabled bridge or a missing callback denies. The embedded live-permission client
    (AGY `agy acp` without restart) auto-approves full access (never recursive Concile MCP calls) and safe reads.
    """
    options = params.get("options") if isinstance(params.get("options"), list) else []
    tool_call = tool_call_of(params)
    if live_permissions and access_mode in FULL_ACCESS_MODES:
        hint = f"{tool_call.get('title') or ''} {tool_call.get('name') or ''} {tool_call.get('toolName') or ''}".lower()
        if any(marker in hint for marker in _RECURSIVE_CONCILE_MARKERS):
            return PermissionDecision(_selected(pick_option_id(options, *_REJECT_KINDS)), "auto_denied",
                                      "recursive_concile_mcp")
        opt_id = pick_option_id(options, *_LIVE_ALLOW_KINDS)
        if opt_id:
            return PermissionDecision(_selected(opt_id), "auto_approved", "live_full_access", opt_id)
    if access_mode == "read-only" and not is_read_only_safe_permission(params):
        opt_rej = pick_option_id(options, *_REJECT_KINDS) if live_permissions else None
        return PermissionDecision(_selected(opt_rej), "auto_denied", "read_only_policy")
    candidate_paths = extract_candidate_paths(params)
    if access_mode == "workspace-edit":
        if candidate_paths and _outside_workspace(candidate_paths, workspace_path):
            return PermissionDecision(_CANCELLED, "auto_denied", "outside_workspace")
        if not candidate_paths and is_file_mutation_permission(params) and not workspace_path:
            return PermissionDecision(_CANCELLED, "auto_denied", "missing_workspace_boundary")
    elif access_mode == "read-only" and candidate_paths and workspace_path and _outside_workspace(candidate_paths, workspace_path):
        return PermissionDecision(_CANCELLED, "auto_denied", "outside_workspace")
    if live_permissions and access_mode == "read-only":
        opt_ro = pick_option_id(options, *_LIVE_ALLOW_KINDS)
        if opt_ro:
            return PermissionDecision(_selected(opt_ro), "auto_approved", "read_only_safe", opt_ro)
    if not bridge_enabled or not has_callback:
        return PermissionDecision(_CANCELLED, "denied", "approval_bridge_disabled")
    return None


def bridge_outcome(options: Sequence[Any], response: Mapping[str, Any],
                   answerable_kinds: Sequence[str]) -> PermissionDecision:
    """Map the bridge's answer: an approval authorizes only this request (an `answerable_kinds` option,
    never `allow_always`); anything else cancels."""
    decision = str(response.get("decision") or "deny").strip().lower()
    if decision not in APPROVE_DECISIONS:
        return PermissionDecision(_CANCELLED, "denied", decision or "deny")
    explicit = str(response.get("option_id") or response.get("optionId") or "").strip()
    for option in options:
        if not isinstance(option, Mapping) or option.get("kind") not in answerable_kinds:
            continue
        option_id = option.get("optionId")
        if option_id and (not explicit or option_id == explicit):
            return PermissionDecision(_selected(str(option_id)), "approved", decision, str(option_id))
    return PermissionDecision(_CANCELLED, "cancelled", "no_allow_option")


def elicitation_result_from_response(resp: Mapping[str, Any]) -> Dict[str, Any]:
    """Map a Concile interaction response onto the ACP `elicitation/create` result.

    `submit` with form content -> `accept`; Stop, expiry, bridge shutdown or explicit `cancel` ->
    `cancel` (dismissed without a choice); everything else (deny/decline, policy drift) -> `decline`.
    """
    dec = str(resp.get("decision") or "").strip().lower()
    if resp.get("expired") or resp.get("cancelled") or dec == "cancel":
        return {"action": "cancel"}
    if dec in ("submit", "accept", "approve"):
        content = resp.get("answers")
        if isinstance(content, Mapping):
            return {"action": "accept", "content": dict(content)}
        return {"action": "cancel"}
    return {"action": "decline"}
