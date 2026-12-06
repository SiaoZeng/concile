"""Universal Agent Client Protocol (ACP v1) stdio JSON-RPC 2.0 adapter for Concile.

Supports preset ACP providers (`agy_acp`, `opencode`, `hermes_acp`) and arbitrary
custom stdio ACP commands with:
- Protocol v1 `initialize` handshake & explicit capability inspection
  (`loadSession`, `sessionCapabilities.resume`/`fork`, `_meta.steering` -> `_session/steering`).
- Dynamic slash-command discovery via `session/update` (`available_commands_update`).
- Safe session resume with capability gating (never blindly crashes on missing
  optional `loadSession`, supports `strict_resume=True` -> `SessionResumeError`).
- Fail-closed `session/request_permission` bridge on a non-blocking worker thread
  with strict `read-only` auto-denial and `workspace-edit` workspace-boundary check.
- `elicitation/create` (form mode) bridged to a Concile `user_input` interaction and answered
  with the ACP result (`accept` + content / `decline` / `cancel`).
- Post-settle continuation turns for agents that keep answering on a session after its
  `session/prompt` settled (background work finishing), delivered via `on_continuation`.
- `session/cancel` cancellation with hung-process tree termination.
- Honest error propagation preserving partial output without masking errors.

Pure Python 3.9+ standard library — zero external runtime dependencies.
"""

from __future__ import annotations

import collections
import hashlib
import json
import os
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Callable, Deque, Dict, List, Optional, Tuple

from concile import __version__, jsonrpc
from concile.agy_profile import (
    agy_version_supports_prompt_steering,
    split_agy_model_effort,
)
from concile.i18n import current_locale, t
from concile.log import RateLimiter, get_logger
from concile.proc_utils import child_seat_env, popen_group_kwargs, run_probe, terminate_tree
from concile.redaction import (
    ProgressDeadline,
    SessionResumeError,
    TurnCancelledError,
    TurnExecutionError,
    TurnTimeoutError,
    is_session_not_found_error,
    normalize_workspace_path,
    redact_text,
    truncate_text,
)

DeltaCallback = Callable[[str, str], None]
StatusCallback = Callable[[str], None]
PermissionCallback = Callable[[Dict[str, Any]], Dict[str, Any]]
logger = get_logger(__name__)
_LOG_LIMITER = RateLimiter(30.0)
CommandsCallback = Callable[[List[Dict[str, Any]]], None]
ContinuationCallback = Callable[[Dict[str, Any]], None]

ACP_PROTOCOL_VERSION = 1
ACP_ELICITATION_METHOD = "elicitation/create"
# opencode's steering extension (advertised as `_meta.steering.supported` in the initialize result).
ACP_STEERING_METHOD = "_session/steering"

# Temporary per-provider flag table (wave-1 task 1F, assessment P1-8). Task 3F moves this flag
# into the ACP provider flavors (docs/T3CODE_PROVIDER_PATTERNS.md §5a, t3code's
# `enablePostSettleContinuation` + `replyEndsWithUsageUpdate`). Agents listed here answer again on a
# session after its `session/prompt` settled, without a new prompt (e.g. when a background process
# they started exits). Their late output opens a continuation turn instead of being dropped.
POST_SETTLE_CONTINUATION_PROVIDERS = frozenset({"agy_acp", "hermes_acp"})

# Updates that carry agent output and therefore may open a continuation turn (usage, mode and
# command updates alone are bookkeeping, not output).
_CONTINUATION_OPENING_UPDATES = frozenset({
    "agent_message_chunk", "agentmessagechunk",
    "agent_thought_chunk", "agentthoughtchunk",
    "tool_call", "toolcall",
    "tool_call_update", "toolcallupdate",
    "plan",
})
# Every reply of the flagged agents ends with `usage_update`, also replies started without a
# prompt (hermes `prompt()` and agy both emit it last), so it is the continuation's end signal.
_REPLY_END_UPDATES = frozenset({"usage_update", "usageupdate"})
ACP_CLIENT_INFO: Dict[str, str] = {"name": "concile", "version": __version__}

ACP_PROVIDER_PRESETS: Dict[str, Dict[str, Any]] = {
    "agy_acp": {
        "id": "agy_acp",
        "display_name": "Antigravity (ACP)",
        "command": ["agy", "acp", "--stdio"],
        "binary": "agy",
        "env_override": "CONCILE_AGY_BIN",
        "supports_sandbox": True,
        "sandbox_flag": "--sandbox",
    },
    "opencode": {
        "id": "opencode",
        "display_name": "OpenCode (ACP)",
        "command": ["opencode", "acp"],
        "binary": "opencode",
        "env_override": "CONCILE_OPENCODE_BIN",
        "supports_sandbox": False,
        "sandbox_flag": "",
    },
    "hermes_acp": {
        "id": "hermes_acp",
        "display_name": "Hermes Agent (ACP)",
        "command": ["hermes", "acp"],
        "binary": "hermes",
        "env_override": "CONCILE_HERMES_BIN",
        "supports_sandbox": False,
        "sandbox_flag": "",
    },
}

_READ_ONLY_SAFE_KINDS = frozenset({"read", "search", "think"})
_MUTATING_FILE_KINDS = frozenset({"edit", "write", "delete", "move"})
_MUTATING_OR_EXEC_KINDS = frozenset({"edit", "write", "delete", "move", "execute", "fetch", "switch_mode"})
_WRITE_OR_EXEC_TITLE_RE = re.compile(
    r"\b(?:write|edit|patch|delete|remove|unlink|rmdir|mkdir|rename|move|replace|create|save|"
    r"exec|execute|bash|shell|terminal|command|run_command|powershell|subprocess|mcp|"
    r"curl|wget|fetch|download|chmod|chown)\b",
    re.IGNORECASE,
)
_PATH_INPUT_KEYS = frozenset({
    "path",
    "file",
    "filepath",
    "file_path",
    "target",
    "target_path",
    "targetpath",
    "dest",
    "destination",
    "destination_path",
    "src",
    "source",
    "source_path",
    "old_path",
    "new_path",
    "uri",
    "cwd",
    "dir",
    "directory",
    "workdir",
    "working_directory",
    "files",
    "paths",
})
_ABS_OR_TRAVERSAL_PATH_RE = re.compile(
    r"(?:^|[\s'\"(\[`=])((?:file://)?/(?!/)[A-Za-z0-9._~/@+-]+|[^\s'\",;:`()\[\]{}]*\.\./[^\s'\",;:`()\[\]{}]+)"
)


class AcpRpcError(RuntimeError):
    """Raised when an ACP JSON-RPC 2.0 server replies with an explicit `error` object."""

    def __init__(self, method: str, code: int, message: str, data: Any = None) -> None:
        clean_msg = redact_text(str(message))
        super().__init__(f"ACP `{method}` error ({code}): {clean_msg}")
        self.method = str(method)
        self.code = int(code)
        self.rpc_message = clean_msg
        self.data = data


def _find_binary(name: str, env_override: str = "") -> Optional[str]:
    if env_override:
        override = (os.environ.get(env_override) or "").strip()
        if override and Path(override).is_file():
            return override
    if not name:
        return None
    if os.path.sep in name:
        p = Path(name).expanduser()
        return str(p) if p.is_file() and os.access(p, os.X_OK) else None
    found = shutil.which(name)
    if found:
        return found
    for candidate in (
        Path.home() / ".local" / "bin" / name,
        Path("/opt/homebrew/bin") / name,
        Path("/usr/local/bin") / name,
    ):
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return None


def find_acp_command(
    provider_id: str,
    *,
    command: Optional[List[str]] = None,
) -> Optional[List[str]]:
    """Resolve an executable stdio ACP command for a preset `provider_id` or custom `command`."""
    if command:
        parts = [str(part) for part in command if str(part)]
        if not parts:
            return None
        exe = _find_binary(parts[0])
        if not exe:
            return None
        return [exe, *parts[1:]]
    preset = ACP_PROVIDER_PRESETS.get((provider_id or "").strip().lower())
    if not preset:
        return None
    base_cmd = list(preset["command"])
    exe = _find_binary(str(preset.get("binary") or base_cmd[0]), str(preset.get("env_override") or ""))
    if not exe:
        return None
    return [exe, *base_cmd[1:]]


def resolve_acp_access_policy(
    provider_id: str,
    access_mode: str,
    *,
    approval_bridge_enabled: bool = True,
) -> Dict[str, Any]:
    """Only advertise modes whose enforcement also covers provider-side tools."""
    norm = (access_mode or "read-only").strip().lower()
    if norm in ("full-access", "turbo", "danger-full-access"):
        return {
            "configured_access_mode": norm,
            "effective_access_mode": "full-access",
            "enforceable": True,
            "blocked": False,
            "enforcement": "acp_full_access",
            "blocks_file_writes": False,
            "blocks_shell": False,
            "blocks_mcp_mutations": False,
            "approval_bridged": bool(approval_bridge_enabled),
            "reason_key": "",
        }
    return {
        "configured_access_mode": norm,
        "effective_access_mode": "unavailable",
        "enforceable": False,
        "blocked": True,
        "enforcement": "provider_tool_boundary_unverified",
        "blocks_file_writes": False,
        "blocks_shell": False,
        "blocks_mcp_mutations": False,
        "reason_key": "policy.unverified_tool_boundary",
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


def _cap_enabled(mapping: Any, *keys: str) -> bool:
    if not isinstance(mapping, dict):
        return False
    for key in keys:
        if key in mapping:
            val = mapping[key]
            if isinstance(val, bool):
                return val
            if isinstance(val, dict):
                if "supported" in val and isinstance(val["supported"], bool):
                    return val["supported"]
                return True
            if val is not None:
                return bool(val)
    return False


def _parse_steering_supported(init_result: Dict[str, Any], agent_caps: Dict[str, Any]) -> bool:
    """Return True when `_meta.steering.supported` is True OR Antigravity ACP >= 1.5.0 (`steersWithPrompt`)."""
    for container in (init_result, agent_caps):
        if not isinstance(container, dict):
            continue
        meta = container.get("_meta")
        if not isinstance(meta, dict):
            continue
        steering = meta.get("steering")
        if isinstance(steering, dict) and steering.get("supported") is True:
            return True
    agent_info = init_result.get("agentInfo") if isinstance(init_result, dict) else None
    if not isinstance(agent_info, dict) and isinstance(init_result, dict):
        agent_info = init_result.get("agent_info")
    return agy_version_supports_prompt_steering(agent_info if isinstance(agent_info, dict) else None)


def _extract_content_text(content: Any) -> str:
    """Extract text from ACP content payload (single block, list of blocks, or plain string)."""
    if isinstance(content, str):
        return content
    if isinstance(content, dict):
        ctype = str(content.get("type") or "").strip().lower()
        if ctype in ("", "text", "thought", "thinking"):
            val = content.get("text")
            if isinstance(val, str):
                return val
            val2 = content.get("thinking")
            if isinstance(val2, str):
                return val2
        if isinstance(content.get("content"), (dict, list, str)):
            return _extract_content_text(content["content"])
        return ""
    if isinstance(content, list):
        return "".join(_extract_content_text(item) for item in content)
    return ""


def _normalize_available_commands(raw_commands: Any) -> List[Dict[str, Any]]:
    if not isinstance(raw_commands, list):
        return []
    out: List[Dict[str, Any]] = []
    seen = set()
    for item in raw_commands:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip().lstrip("/")
        if not name or name in seen:
            continue
        seen.add(name)
        entry: Dict[str, Any] = {
            "name": name,
            "description": redact_text(str(item.get("description") or "").strip()),
        }
        if "input" in item and item["input"] is not None:
            entry["input"] = item["input"]
        out.append(entry)
    return out


def _extract_candidate_paths(params: Dict[str, Any]) -> List[str]:
    """Collect file/directory paths referenced by an ACP `session/request_permission` payload."""
    found: List[str] = []
    seen = set()

    def _add(val: Any) -> None:
        if isinstance(val, str):
            s = val.strip()
            if s and s not in seen:
                seen.add(s)
                found.append(s)

    def _walk(obj: Any, *, key_hint: str = "", depth: int = 0) -> None:
        if depth > 6:
            return
        if isinstance(obj, dict):
            for k, v in obj.items():
                kl = str(k).strip().lower()
                if kl in _PATH_INPUT_KEYS:
                    if isinstance(v, str):
                        _add(v)
                    elif isinstance(v, list):
                        for elem in v:
                            if isinstance(elem, str):
                                _add(elem)
                            elif isinstance(elem, dict):
                                _walk(elem, key_hint=kl, depth=depth + 1)
                    elif isinstance(v, dict):
                        _walk(v, key_hint=kl, depth=depth + 1)
                elif isinstance(v, (dict, list)):
                    _walk(v, key_hint=kl, depth=depth + 1)
        elif isinstance(obj, list):
            for elem in obj:
                if isinstance(elem, str) and key_hint in _PATH_INPUT_KEYS:
                    _add(elem)
                elif isinstance(elem, (dict, list)):
                    _walk(elem, key_hint=key_hint, depth=depth + 1)

    tool_call = params.get("toolCall") if isinstance(params.get("toolCall"), dict) else (
        params.get("tool_call") if isinstance(params.get("tool_call"), dict) else {}
    )
    for loc_source in (tool_call.get("locations"), params.get("locations")):
        if isinstance(loc_source, list):
            for loc in loc_source:
                if isinstance(loc, dict):
                    _add(loc.get("path") or loc.get("uri"))
                elif isinstance(loc, str):
                    _add(loc)

    for raw_in in (
        tool_call.get("rawInput"),
        tool_call.get("raw_input"),
        params.get("rawInput"),
        params.get("raw_input"),
    ):
        if isinstance(raw_in, (dict, list)):
            _walk(raw_in)

    title = str(tool_call.get("title") or params.get("title") or "")
    for m in _ABS_OR_TRAVERSAL_PATH_RE.finditer(title):
        _add(m.group(1))
    return found


def _is_read_only_safe_permission(params: Dict[str, Any]) -> bool:
    """Return True ONLY when an ACP permission request is unambiguously a read-only inspection."""
    tool_call = params.get("toolCall") if isinstance(params.get("toolCall"), dict) else (
        params.get("tool_call") if isinstance(params.get("tool_call"), dict) else {}
    )
    kind = str(tool_call.get("kind") or params.get("kind") or "").strip().lower()
    title = str(tool_call.get("title") or params.get("title") or "").strip()
    tool_name = str(tool_call.get("name") or tool_call.get("toolName") or "").strip()

    if kind not in _READ_ONLY_SAFE_KINDS:
        return False
    combined = f"{title} {tool_name}".strip()
    if combined and _WRITE_OR_EXEC_TITLE_RE.search(combined):
        return False
    return True


def _is_file_mutation_permission(params: Dict[str, Any]) -> bool:
    tool_call = params.get("toolCall") if isinstance(params.get("toolCall"), dict) else (
        params.get("tool_call") if isinstance(params.get("tool_call"), dict) else {}
    )
    kind = str(tool_call.get("kind") or params.get("kind") or "").strip().lower()
    if kind in _MUTATING_FILE_KINDS:
        return True
    title = str(tool_call.get("title") or params.get("title") or "").lower()
    return any(tok in title for tok in ("edit", "write", "patch", "delete", "remove", "move", "rename", "create file"))


def _select_allow_option_id(options: List[Any], explicit_option_id: str = "") -> Optional[str]:
    """A Concile approval authorizes only this request."""
    for option in options:
        if not isinstance(option, dict) or option.get("kind") != "allow_once":
            continue
        option_id = option.get("optionId")
        if option_id and (not explicit_option_id or option_id == explicit_option_id):
            return str(option_id)
    return None


def _pick_option_id(options: List[Any], *kinds: str) -> Optional[str]:
    """Select the first ACP permission optionId matching one of the preferred option kinds."""
    for kind in kinds:
        for option in options:
            if not isinstance(option, dict):
                continue
            if str(option.get("kind") or "") == kind:
                opt_id = option.get("optionId") or option.get("option_id")
                if opt_id:
                    return str(opt_id)
    return None


def _update_opens_continuation(utype_norm: str, update: Dict[str, Any]) -> bool:
    """True when a settled-session update carries agent output (non-blank text, tool or plan activity)."""
    if utype_norm not in _CONTINUATION_OPENING_UPDATES:
        return False
    if utype_norm in ("agent_message_chunk", "agentmessagechunk", "agent_thought_chunk", "agentthoughtchunk"):
        text = _extract_content_text(update.get("content") if "content" in update else update.get("text"))
        return bool(text.strip())
    return True


def elicitation_result_from_response(resp: Dict[str, Any]) -> Dict[str, Any]:
    """Map a Concile interaction response onto the ACP `elicitation/create` result.

    `submit` with form content -> `accept`; Stop, expiry, bridge shutdown or explicit `cancel` ->
    `cancel` (dismissed without a choice); everything else (deny/decline, policy drift) -> `decline`.
    """
    dec = str(resp.get("decision") or "").strip().lower()
    if resp.get("expired") or resp.get("cancelled") or dec == "cancel":
        return {"action": "cancel"}
    if dec in ("submit", "accept", "approve"):
        content = resp.get("answers")
        if isinstance(content, dict):
            return {"action": "accept", "content": dict(content)}
        return {"action": "cancel"}
    return {"action": "decline"}


class _AcpTurnTracker:
    def __init__(
        self,
        session_id: str,
        *,
        access_mode: str,
        workspace_path: str,
        permission_timeout: float,
        on_delta: Optional[DeltaCallback],
        on_thinking: Optional[DeltaCallback],
        on_status: Optional[StatusCallback],
        on_context_delivered: Optional[Callable[[], None]],
        on_permission_request: Optional[PermissionCallback],
        on_commands_updated: Optional[CommandsCallback],
    ) -> None:
        self.session_id = session_id
        self.access_mode = access_mode
        self.workspace_path = workspace_path
        self.permission_timeout = max(0.05, float(permission_timeout))
        self.on_delta = on_delta
        self.on_thinking = on_thinking
        self.on_status = on_status
        self.on_context_delivered = on_context_delivered
        self.on_permission_request = on_permission_request
        self.on_commands_updated = on_commands_updated
        self.deltas: List[str] = []
        self.thinking_deltas: List[str] = []
        self.tool_calls: List[Dict[str, Any]] = []
        self.permission_events: List[Dict[str, Any]] = []
        self.elicitation_events: List[Dict[str, Any]] = []
        self.latest_plan: Any = None
        self.usage: Dict[str, Any] = {}
        self.stop_reason: str = ""
        self.error: str = ""
        self.cancelled: bool = False
        self.cancel_event = threading.Event()
        self.delivered_emitted: bool = False
        self._last_delta_cb: float = 0.0
        self._last_think_cb: float = 0.0
        self._last_emitted_text: str = ""
        self._last_emitted_thinking: str = ""
        self.last_activity: float = time.monotonic()
        self.prompt_lock = threading.Lock()
        self.prompt_req_id: Optional[int] = None
        self.prompt_ev: Optional[threading.Event] = None
        self.prompt_box: Optional[Dict[str, Any]] = None

    def set_active_prompt(self, req_id: int, ev: threading.Event, box: Dict[str, Any]) -> None:
        with self.prompt_lock:
            self.prompt_req_id = req_id
            self.prompt_ev = ev
            self.prompt_box = box

    def get_active_prompt(self) -> Tuple[Optional[int], Optional[threading.Event], Optional[Dict[str, Any]]]:
        with self.prompt_lock:
            return self.prompt_req_id, self.prompt_ev, self.prompt_box

    def touch(self) -> None:
        self.last_activity = time.monotonic()

    def has_active_tools(self) -> bool:
        terminal = ("completed", "done", "failed", "error", "cancelled", "canceled", "rejected", "denied")
        return any(
            str(tc.get("status") or "").strip().lower() not in terminal
            for tc in list(self.tool_calls)
        )

    def mark_delivered(self) -> None:
        if self.delivered_emitted:
            return
        self.delivered_emitted = True
        if self.on_context_delivered is not None:
            self.on_context_delivered()

    def append_delta(self, delta: str) -> None:
        if not delta:
            return
        self.deltas.append(delta)
        if self.on_delta is not None:
            now = time.monotonic()
            if now - self._last_delta_cb >= 0.1:
                self._last_delta_cb = now
                full = "".join(self.deltas)
                self._last_emitted_text = full
                try:
                    self.on_delta(full, delta)
                except Exception:
                    if _LOG_LIMITER.allow("ACP on_delta callback failed"):
                        logger.debug("ACP on_delta callback failed", exc_info=True)

    def append_thinking(self, delta: str) -> None:
        if not delta:
            return
        self.thinking_deltas.append(delta)
        if self.on_thinking is not None:
            now = time.monotonic()
            if now - self._last_think_cb >= 0.15:
                self._last_think_cb = now
                full = "".join(self.thinking_deltas)
                self._last_emitted_thinking = full
                try:
                    self.on_thinking(full, delta)
                except Exception:
                    if _LOG_LIMITER.allow("ACP on_thinking callback failed"):
                        logger.debug("ACP on_thinking callback failed", exc_info=True)

    def flush_callbacks(self) -> None:
        full_text = "".join(self.deltas)
        if self.on_delta is not None and full_text and full_text != self._last_emitted_text:
            self._last_emitted_text = full_text
            try:
                self.on_delta(full_text, "")
            except Exception:
                if _LOG_LIMITER.allow("ACP final on_delta flush failed"):
                    logger.debug("ACP final on_delta flush failed", exc_info=True)
        full_think = "".join(self.thinking_deltas)
        if self.on_thinking is not None and full_think and full_think != self._last_emitted_thinking:
            self._last_emitted_thinking = full_think
            try:
                self.on_thinking(full_think, "")
            except Exception:
                if _LOG_LIMITER.allow("ACP final on_thinking flush failed"):
                    logger.debug("ACP final on_thinking flush failed", exc_info=True)

    def final_text(self) -> str:
        return "".join(self.deltas).strip()

    def final_thinking(self) -> str:
        return "".join(self.thinking_deltas).strip()


class AcpClient:
    """Persistent, thread-safe Universal ACP v1 JSON-RPC 2.0 client over stdio JSONL."""

    def __init__(
        self,
        *,
        provider_id: str = "acp",
        command: Optional[List[str]] = None,
        env: Optional[Dict[str, str]] = None,
        approval_bridge_enabled: bool = True,
        permission_timeout: float = 300.0,
        use_live_permissions: bool = False,
        on_commands_updated: Optional[CommandsCallback] = None,
        on_models_updated: Optional[Callable[[List[Dict[str, Any]]], None]] = None,
        on_continuation: Optional[ContinuationCallback] = None,
    ) -> None:
        self._provider_id = (provider_id or "acp").strip().lower()
        self._custom_command = list(command) if command else None
        self._env = dict(env) if env else None
        self._approval_bridge_enabled = bool(approval_bridge_enabled)
        self._permission_timeout = max(0.05, float(permission_timeout))
        self._use_live_permissions = bool(use_live_permissions)
        self._on_commands_updated = on_commands_updated
        self._on_models_updated = on_models_updated
        self._on_continuation = on_continuation
        self._post_settle_continuation = self._provider_id in POST_SETTLE_CONTINUATION_PROVIDERS
        # Sessions whose last prompt settled cleanly (flagged providers only) and the continuation
        # turns their late output opened; both are guarded by `_state_lock`.
        self._continuable_sessions: set = set()
        self._continuations: Dict[str, _AcpTurnTracker] = {}

        self._connect_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._proc: Optional[subprocess.Popen[bytes]] = None
        self._spawned_cmd: List[str] = []
        self._spawned_sandbox: bool = False
        self._next_id = 1
        self._pending: Dict[int, Tuple[threading.Event, Dict[str, Any]]] = {}
        self._turns_by_session: Dict[str, _AcpTurnTracker] = {}
        self._stderr_tail: Deque[str] = collections.deque(maxlen=80)
        self._startup_cancelled: bool = False

        # Handshake state populated during `initialize`
        self._protocol_version: Optional[int] = None
        self._agent_info: Dict[str, Any] = {}
        self._auth_methods: List[Dict[str, Any]] = []
        self._agent_capabilities: Dict[str, Any] = {}
        self._prompt_capabilities: Dict[str, Any] = {}
        self._session_capabilities: Dict[str, Any] = {}
        self._supports_load_session: bool = False
        self._supports_resume_session: bool = False
        self._supports_fork_session: bool = False
        self._supports_mid_turn_steering: bool = False
        self._steers_with_prompt: bool = False
        self._available_commands: List[Dict[str, Any]] = []
        self._commands_by_session: Dict[str, List[Dict[str, Any]]] = {}
        self._session_settings: Dict[str, Dict[str, Any]] = {}
        self._discovered_models: List[Dict[str, Any]] = []
        self._discovered_models_rev: int = 0

    @property
    def provider_id(self) -> str:
        return self._provider_id

    def discovered_models(self) -> List[Dict[str, Any]]:
        with self._state_lock:
            return [dict(m, efforts=list(m.get("efforts") or ["medium"])) for m in self._discovered_models]

    def discovered_models_revision(self) -> int:
        with self._state_lock:
            return self._discovered_models_rev

    def set_approval_bridge_enabled(self, enabled: bool) -> None:
        with self._state_lock:
            self._approval_bridge_enabled = bool(enabled)

    def is_connected(self) -> bool:
        with self._state_lock:
            return self._proc is not None and self._proc.poll() is None

    def available_commands(self, session_id: Optional[str] = None) -> List[Dict[str, Any]]:
        with self._state_lock:
            commands = self._available_commands if session_id is None else self._commands_by_session.get(session_id, [])
            return [dict(c) for c in commands]

    def capabilities(self) -> Dict[str, Any]:
        with self._state_lock:
            return {
                "protocol_version": self._protocol_version,
                "provider_id": self._provider_id,
                "agent_info": dict(self._agent_info),
                "auth_methods": [dict(m) for m in self._auth_methods if isinstance(m, dict)],
                "agent_capabilities": dict(self._agent_capabilities),
                "prompt_capabilities": dict(self._prompt_capabilities),
                "session_capabilities": dict(self._session_capabilities),
                "supports_load_session": self._supports_load_session,
                "supports_resume_session": self._supports_resume_session,
                "supports_fork_session": self._supports_fork_session,
                "supports_warm_followup": True,
                "supports_mid_turn_steering": self._supports_mid_turn_steering,
                "available_commands": [dict(c) for c in self._available_commands],
                "connected": self._proc is not None and self._proc.poll() is None,
            }

    def stderr_tail(self) -> str:
        return redact_text("".join(self._stderr_tail))[-2000:]

    def _build_spawn_command(self, access_mode: str) -> Tuple[List[str], bool]:
        resolved = find_acp_command(self._provider_id, command=self._custom_command)
        if not resolved:
            raise RuntimeError(f"ACP command for provider `{self._provider_id}` not found on PATH.")
        preset = ACP_PROVIDER_PRESETS.get(self._provider_id) or {}
        norm = (access_mode or "read-only").strip().lower()
        wants_sandbox = (
            False
            if self._use_live_permissions
            else bool(preset.get("supports_sandbox") and norm in ("read-only", "workspace-edit"))
        )
        sandbox_flag = str(preset.get("sandbox_flag") or "--sandbox")
        cmd = list(resolved)
        if wants_sandbox and sandbox_flag and sandbox_flag not in cmd:
            cmd.append(sandbox_flag)
        return cmd, wants_sandbox

    def _teardown_proc(self) -> None:
        with self._state_lock:
            proc = self._proc
            self._proc = None
            self._protocol_version = None
            self._available_commands = []
            self._commands_by_session.clear()
            self._session_settings.clear()
            if hasattr(self, "_open_sessions"):
                self._open_sessions.clear()
            self._spawned_cmd = []
            self._spawned_sandbox = False
            for ev, box in list(self._pending.values()):
                box["error"] = {"code": -32001, "message": f"ACP ({self._provider_id}) connection closed"}
                ev.set()
            self._pending.clear()
            for tracker in list(self._turns_by_session.values()):
                tracker.cancel_event.set()
                if not tracker.error and not tracker.cancelled:
                    tracker.error = f"ACP ({self._provider_id}) connection closed"
            self._turns_by_session.clear()
            open_continuations = self._take_continuations_locked()
        self._deliver_continuations(open_continuations, "connection_closed")
        if proc is not None:
            try:
                if proc.stdin:
                    proc.stdin.close()
            except OSError:
                logger.debug("could not close ACP agent stdin", exc_info=True)
            terminate_tree(proc, grace=1.5, wait=True)

    def close(self) -> None:
        with self._connect_lock:
            self._teardown_proc()

    def abort_connect(self) -> bool:
        """Interrupt an in-flight startup (`initialize` / `session/new`) without blocking on `_connect_lock`."""
        with self._state_lock:
            self._startup_cancelled = True
        self._teardown_proc()
        return True

    def _spawn(self, cmd: List[str], *, wants_sandbox: bool, cwd: Optional[str] = None) -> None:
        proc_env = child_seat_env(self._provider_id, self._env)
        use_cwd = cwd if cwd and Path(cwd).is_dir() else None
        proc = subprocess.Popen(
            cmd,
            cwd=use_cwd,
            env=proc_env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            **popen_group_kwargs(),
        )
        with self._state_lock:
            self._proc = proc
            self._spawned_cmd = list(cmd)
            self._spawned_sandbox = wants_sandbox
        threading.Thread(
            target=self._reader_loop,
            args=(proc,),
            daemon=True,
            name=f"concile-acp-reader-{self._provider_id}",
        ).start()
        threading.Thread(
            target=self._stderr_loop,
            args=(proc,),
            daemon=True,
            name=f"concile-acp-stderr-{self._provider_id}",
        ).start()

    def _write_json(self, obj: Dict[str, Any], *, expected_proc=None) -> None:
        payload = (json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        with self._write_lock:
            with self._state_lock:
                proc = self._proc
            if expected_proc is not None and proc is not expected_proc:
                raise RuntimeError("ACP transport changed before response.")
            if proc is None or proc.stdin is None or proc.poll() is not None:
                raise RuntimeError(f"ACP ({self._provider_id}) process is not running.")
            try:
                proc.stdin.write(payload)
                proc.stdin.flush()
            except (BrokenPipeError, OSError) as exc:
                raise RuntimeError(f"ACP ({self._provider_id}) write failed: {exc}") from exc

    def _send_notification(self, method: str, params: Dict[str, Any]) -> None:
        self._write_json({"jsonrpc": "2.0", "method": method, "params": params})

    def _start_request(
        self,
        method: str,
        params: Dict[str, Any],
        *,
        on_response: Optional[Callable[[Dict[str, Any]], None]] = None,
        on_registered: Optional[Callable[[int, threading.Event, Dict[str, Any]], None]] = None,
    ) -> Tuple[int, threading.Event, Dict[str, Any]]:
        """Register and write a request.

        `on_response(box)` runs on the reader thread right after the response is stored (before any
        later frame is read). `on_registered(req_id, ev, box)` runs before the frame is written, so
        bookkeeping it sets up is in place before the agent can answer; raising aborts the request.
        """
        ev = threading.Event()
        box: Dict[str, Any] = {}
        if on_response is not None:
            box["on_response"] = on_response
        with self._state_lock:
            req_id = self._next_id
            self._next_id += 1
            self._pending[req_id] = (ev, box)
        try:
            if on_registered is not None:
                on_registered(req_id, ev, box)
            self._write_json({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params})
        except Exception:
            with self._state_lock:
                self._pending.pop(req_id, None)
            raise
        return req_id, ev, box

    def _request(self, method: str, params: Dict[str, Any], *, timeout: float = 30.0) -> Dict[str, Any]:
        req_id, ev, box = self._start_request(method, params)
        if not ev.wait(timeout=max(0.1, float(timeout))):
            with self._state_lock:
                self._pending.pop(req_id, None)
            raise TimeoutError(f"ACP `{method}` timed out after {timeout}s")
        if "error" in box:
            err = box["error"]
            if isinstance(err, dict):
                code = int(err.get("code", -32000))
                msg = str(err.get("message") or err)
                data = err.get("data")
            else:
                code = -32000
                msg = str(err)
                data = None
            if box.get("from_server"):
                raise AcpRpcError(method, code, msg, data=data)
            raise RuntimeError(f"ACP `{method}` transport error: {redact_text(msg)}")
        res = box.get("result")
        return res if isinstance(res, dict) else {"value": res}

    def connect(
        self,
        *,
        access_mode: str = "read-only",
        cwd: Optional[str] = None,
        timeout: float = 30.0,
    ) -> Dict[str, Any]:
        """Connect to the ACP stdio server (restarting if sandbox mode changed) and run `initialize`."""
        with self._connect_lock:
            cmd, wants_sandbox = self._build_spawn_command(access_mode)
            with self._state_lock:
                alive = self._proc is not None and self._proc.poll() is None
                same_mode = alive and (self._spawned_sandbox == wants_sandbox) and (self._spawned_cmd == cmd)
            if same_mode and self._protocol_version is not None:
                return self.capabilities()
            if alive:
                self._teardown_proc()
            self._spawn(cmd, wants_sandbox=wants_sandbox, cwd=cwd)
            try:
                init_params = {
                    "protocolVersion": ACP_PROTOCOL_VERSION,
                    "clientCapabilities": {
                        "fs": {"readTextFile": False, "writeTextFile": False},
                        "terminal": False,
                        # `elicitation/create` form mode is bridged to `user_input` interactions.
                        "elicitation": {"form": {}},
                    },
                    "clientInfo": dict(ACP_CLIENT_INFO),
                }
                res = self._request("initialize", init_params, timeout=timeout)
                self._apply_initialize_result(res)
                return self.capabilities()
            except Exception:
                self._teardown_proc()
                raise

    def _apply_initialize_result(self, res: Dict[str, Any]) -> None:
        raw_ver = res.get("protocolVersion") if "protocolVersion" in res else res.get("protocol_version")
        if type(raw_ver) is not int or raw_ver != ACP_PROTOCOL_VERSION:
            raise ValueError(f"Unsupported ACP protocol version {raw_ver!r}; expected {ACP_PROTOCOL_VERSION}.")
        proto_ver = raw_ver
        agent_info = res.get("agentInfo") if isinstance(res.get("agentInfo"), dict) else (
            res.get("agent_info") if isinstance(res.get("agent_info"), dict) else {}
        )
        auth_methods = res.get("authMethods") if isinstance(res.get("authMethods"), list) else (
            res.get("auth_methods") if isinstance(res.get("auth_methods"), list) else []
        )
        agent_caps = res.get("agentCapabilities") if isinstance(res.get("agentCapabilities"), dict) else (
            res.get("agent_capabilities") if isinstance(res.get("agent_capabilities"), dict) else {}
        )
        prompt_caps = agent_caps.get("promptCapabilities") if isinstance(agent_caps.get("promptCapabilities"), dict) else (
            agent_caps.get("prompt_capabilities") if isinstance(agent_caps.get("prompt_capabilities"), dict) else {}
        )
        session_caps = agent_caps.get("sessionCapabilities") if isinstance(agent_caps.get("sessionCapabilities"), dict) else (
            agent_caps.get("session_capabilities") if isinstance(agent_caps.get("session_capabilities"), dict) else {}
        )

        supports_load = _cap_enabled(agent_caps, "loadSession", "load_session") or _cap_enabled(session_caps, "load")
        supports_resume = _cap_enabled(session_caps, "resume")
        supports_fork = _cap_enabled(session_caps, "fork")
        supports_steering = _parse_steering_supported(res, agent_caps)
        steers_with_prompt = agy_version_supports_prompt_steering(agent_info)

        with self._state_lock:
            self._protocol_version = proto_ver
            self._agent_info = dict(agent_info)
            self._auth_methods = list(auth_methods)
            self._agent_capabilities = dict(agent_caps)
            self._prompt_capabilities = dict(prompt_caps)
            self._session_capabilities = dict(session_caps)
            self._supports_load_session = bool(supports_load)
            self._supports_resume_session = bool(supports_resume)
            self._supports_fork_session = bool(supports_fork)
            self._supports_mid_turn_steering = bool(supports_steering)
            self._steers_with_prompt = bool(steers_with_prompt)
            self._available_commands = []
            self._commands_by_session.clear()

    def _stderr_loop(self, proc: "subprocess.Popen[bytes]") -> None:
        if proc.stderr is None:
            return
        try:
            while True:
                raw = proc.stderr.readline()
                if not raw:
                    break
                self._stderr_tail.append(raw.decode("utf-8", errors="replace"))
        except Exception:
            logger.debug("ACP stderr reader stopped on error", exc_info=True)

    def _reader_loop(self, proc: "subprocess.Popen[bytes]") -> None:
        try:
            assert proc.stdout is not None
            while True:
                raw = proc.stdout.readline()
                if not raw:
                    break
                line = raw.decode("utf-8", errors="replace").rstrip("\r\n").strip()
                if not line or not line.startswith("{"):
                    continue
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    if _LOG_LIMITER.allow("ACP agent emitted a non-JSON line; skipping it"):
                        logger.debug("ACP agent emitted a non-JSON line; skipping it", exc_info=True)
                    continue
                if isinstance(msg, dict):
                    with self._state_lock:
                        if self._proc is not proc:
                            return
                    try:
                        self._handle_incoming(msg, source_proc=proc)
                    except Exception:
                        logger.warning("ACP (%s) failed to handle an incoming frame", self._provider_id, exc_info=True)
        except Exception:
            logger.warning("ACP stdout reader loop failed", exc_info=True)
        finally:
            if proc.poll() is None:
                terminate_tree(proc, grace=0.5, wait=False)
            try:
                exit_code = proc.wait(timeout=0.5)
            except subprocess.TimeoutExpired:
                exit_code = proc.poll()
            open_continuations: List[_AcpTurnTracker] = []
            with self._state_lock:
                if self._proc is proc:
                    open_continuations = self._take_continuations_locked()
                    self._proc = None
                    self._protocol_version = None
                    if hasattr(self, "_open_sessions"):
                        self._open_sessions.clear()
                    self._commands_by_session.clear()
                    self._available_commands = []
                    err_msg = f"ACP ({self._provider_id}) process exited unexpectedly"
                    if exit_code is not None:
                        err_msg = f"ACP ({self._provider_id}) process exited with code {exit_code}"
                    tail = self.stderr_tail().strip()
                    if tail:
                        err_msg = f"{err_msg}: {tail[-300:]}"
                    for ev, box in list(self._pending.values()):
                        box["error"] = {"code": -32001, "message": err_msg}
                        box["exit_code"] = exit_code
                        ev.set()
                    self._pending.clear()
                    for tracker in list(self._turns_by_session.values()):
                        tracker.cancel_event.set()
                        if not tracker.error and not tracker.cancelled:
                            tracker.error = err_msg
            self._deliver_continuations(open_continuations, "connection_closed")

    def _handle_incoming(self, msg: Dict[str, Any], *, source_proc=None) -> None:
        has_id = "id" in msg and msg["id"] is not None
        has_method = "method" in msg and isinstance(msg["method"], str)

        # 1. JSON-RPC Response to our outgoing request
        if has_id and not has_method:
            req_id = msg["id"]
            with self._state_lock:
                pair = self._pending.pop(req_id, None)
            if pair is not None:
                ev, box = pair
                if "error" in msg and msg["error"] is not None:
                    box["error"] = msg["error"]
                    box["from_server"] = True
                else:
                    box["result"] = msg.get("result")
                # Runs on the reader thread before any later frame is read, so a settle hook
                # observes the exact boundary between turn output and post-settle output. The waiter
                # is released even if the hook fails (the reader loop logs that failure).
                on_response = box.get("on_response")
                try:
                    if on_response is not None:
                        on_response(box)
                finally:
                    ev.set()
            return

        # 2. Incoming Server Request (requires a JSON-RPC Response)
        if has_id and has_method:
            req_id = msg["id"]
            req_method = str(msg["method"])
            req_params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
            if req_method == "session/request_permission":
                threading.Thread(
                    target=self._handle_permission_request_async,
                    args=(req_id, req_params, source_proc),
                    daemon=True,
                    name=f"concile-acp-perm-{self._provider_id}",
                ).start()
                return
            if req_method == ACP_ELICITATION_METHOD:
                threading.Thread(
                    target=self._handle_elicitation_request_async,
                    args=(req_id, req_params, source_proc),
                    daemon=True,
                    name=f"concile-acp-elicit-{self._provider_id}",
                ).start()
                return
            # Fail-closed for disabled client capabilities (fs/terminal/unknown)
            try:
                self._write_json(
                    jsonrpc.err(req_id, jsonrpc.METHOD_NOT_FOUND, f"Client method not supported/enabled: {req_method}"),
                    expected_proc=source_proc,
                )
            except RuntimeError:
                logger.debug("ACP (%s) -32601 reply to %s could not be written", self._provider_id, req_method,
                           exc_info=True)
            return

        # 3. Server Notification
        if not has_method:
            return
        method = str(msg["method"])
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
        if method == "session/update":
            self._handle_session_update(params)

    def _find_tracker(self, session_id: str) -> Optional[_AcpTurnTracker]:
        with self._state_lock:
            tracker = self._turns_by_session.get(session_id) if session_id else None
            if not session_id and len(self._turns_by_session) == 1:
                tracker = next(iter(self._turns_by_session.values()))
            return tracker

    def _handle_session_update(self, params: Dict[str, Any]) -> None:
        sid = str(params.get("sessionId") or params.get("session_id") or "")
        update = params.get("update") if isinstance(params.get("update"), dict) else params
        utype = str(
            update.get("sessionUpdate")
            or update.get("session_update")
            or update.get("type")
            or ""
        ).strip()
        utype_norm = utype.lower()

        # Dynamic command discovery can arrive immediately after session/new or during a turn.
        if utype_norm in ("available_commands_update", "availablecommandsupdate"):
            raw_cmds = (
                update.get("availableCommands")
                if "availableCommands" in update
                else update.get("available_commands", update.get("commands"))
            )
            commands = _normalize_available_commands(raw_cmds)
            if not sid:
                return
            with self._state_lock:
                self._commands_by_session[sid] = list(commands)
                self._available_commands = list(commands)
            tracker = self._find_tracker(sid)
            if tracker is not None:
                tracker.touch()
                if tracker.on_commands_updated is not None:
                    try:
                        tracker.on_commands_updated([dict(c) for c in commands])
                    except Exception:
                        if _LOG_LIMITER.allow("ACP turn commands-updated callback failed"):
                            logger.debug("ACP turn commands-updated callback failed", exc_info=True)
            if self._on_commands_updated is not None:
                try:
                    self._on_commands_updated([dict(c) for c in commands])
                except Exception:
                    if _LOG_LIMITER.allow("ACP adapter commands-updated callback failed"):
                        logger.debug("ACP adapter commands-updated callback failed", exc_info=True)
            return

        tracker = self._find_tracker(sid)
        if tracker is None:
            self._handle_settled_session_update(sid, utype, utype_norm, update)
            return
        if sid and tracker.session_id and sid != tracker.session_id:
            return

        tracker.touch()
        tracker.mark_delivered()
        self._apply_turn_update(tracker, utype_norm, update)

    def _handle_settled_session_update(self, sid: str, utype: str, utype_norm: str, update: Dict[str, Any]) -> None:
        """Route an update that arrived while no prompt is active on its session (P1-8).

        For providers in `POST_SETTLE_CONTINUATION_PROVIDERS` whose last prompt on `sid` settled
        cleanly, output opens (or extends) a continuation turn. The continuation ends on the
        agent's reply-end signal (`usage_update`), when a new prompt supersedes it, or when the
        connection closes; it is then delivered through `on_continuation`. Everything else is
        dropped as before, but logged.
        """
        finished: Optional[_AcpTurnTracker] = None
        with self._state_lock:
            cont = self._continuations.get(sid) if sid else None
            if (cont is None and sid and self._post_settle_continuation and sid in self._continuable_sessions
                    and _update_opens_continuation(utype_norm, update)):
                cont = _AcpTurnTracker(
                    sid,
                    access_mode="read-only",
                    workspace_path="",
                    permission_timeout=self._permission_timeout,
                    on_delta=None,
                    on_thinking=None,
                    on_status=None,
                    on_context_delivered=None,
                    on_permission_request=None,
                    on_commands_updated=None,
                )
                self._continuations[sid] = cont
                logger.debug("ACP (%s) continuation turn opened on session %s by %s", self._provider_id, sid, utype)
            if cont is not None:
                # Continuation trackers have no callbacks, so applying under the lock is safe and
                # keeps a concurrent supersede from delivering a half-applied update.
                cont.touch()
                self._apply_turn_update(cont, utype_norm, update)
                if utype_norm in _REPLY_END_UPDATES and self._continuations.get(sid) is cont:
                    finished = self._continuations.pop(sid)
        if cont is None:
            logger.debug(
                "ACP (%s) dropped session/update %r for session %s without an active turn",
                self._provider_id, utype or "?", sid or "?",
            )
            return
        if finished is not None:
            self._deliver_continuation(finished, "usage_update")

    def _take_continuations_locked(self) -> List[_AcpTurnTracker]:
        """Detach every open continuation and forget settled sessions (caller holds `_state_lock`)."""
        taken = list(self._continuations.values())
        self._continuations.clear()
        self._continuable_sessions.clear()
        return taken

    def _deliver_continuations(self, continuations: List[_AcpTurnTracker], reason: str) -> None:
        for cont in continuations:
            self._deliver_continuation(cont, reason)

    def _deliver_continuation(self, cont: _AcpTurnTracker, reason: str) -> None:
        """Hand a finished continuation turn to `on_continuation` (never under `_state_lock`)."""
        raw_text = cont.final_text()
        raw_thinking = cont.final_thinking()
        event = {
            "provider": self._provider_id,
            "transport": f"acp_stdio:{self._provider_id}",
            "session_id": cont.session_id,
            "response": truncate_text(redact_text(raw_text), 120_000) if raw_text else "",
            "thinking": truncate_text(redact_text(raw_thinking), 16_000) if raw_thinking else "",
            "tool_calls": list(cont.tool_calls),
            "plan": cont.latest_plan,
            "usage": dict(cont.usage),
            "end_reason": reason,
        }
        handler = self._on_continuation
        if handler is None:
            logger.warning(
                "ACP (%s) continuation on session %s ended (%s) but no continuation handler is registered; "
                "%d chars of agent output were not delivered",
                self._provider_id, cont.session_id, reason, len(raw_text),
            )
            return
        try:
            handler(event)
        except Exception:
            logger.warning("ACP (%s) continuation handler failed for session %s", self._provider_id,
                         cont.session_id, exc_info=True)

    def _apply_turn_update(self, tracker: _AcpTurnTracker, utype_norm: str, update: Dict[str, Any]) -> None:
        if utype_norm in ("agent_message_chunk", "agentmessagechunk"):
            chunk = _extract_content_text(update.get("content") if "content" in update else update.get("text"))
            if chunk:
                tracker.append_delta(chunk)
        elif utype_norm in ("agent_thought_chunk", "agentthoughtchunk"):
            chunk = _extract_content_text(update.get("content") if "content" in update else update.get("text"))
            if chunk:
                tracker.append_thinking(chunk)
        elif utype_norm in ("tool_call", "toolcall"):
            entry = {
                "tool_call_id": str(update.get("toolCallId") or update.get("tool_call_id") or ""),
                "title": redact_text(str(update.get("title") or "")),
                "kind": str(update.get("kind") or ""),
                "status": str(update.get("status") or "pending"),
            }
            tracker.tool_calls.append(entry)
            if tracker.on_status is not None:
                label = entry["title"] or entry["kind"] or "tool"
                try:
                    tracker.on_status(f"{self._provider_id}: {label}")
                except Exception:
                    if _LOG_LIMITER.allow("ACP tool status callback failed"):
                        logger.debug("ACP tool status callback failed", exc_info=True)
        elif utype_norm in ("tool_call_update", "toolcallupdate"):
            tc_id = str(update.get("toolCallId") or update.get("tool_call_id") or "")
            status = str(update.get("status") or "")
            title = redact_text(str(update.get("title") or ""))
            matched = None
            if tc_id:
                for tc in reversed(tracker.tool_calls):
                    if tc.get("tool_call_id") == tc_id:
                        matched = tc
                        break
            if matched is not None:
                if status:
                    matched["status"] = status
                if title:
                    matched["title"] = title
            else:
                tracker.tool_calls.append(
                    {
                        "tool_call_id": tc_id,
                        "title": title,
                        "kind": str(update.get("kind") or ""),
                        "status": status or "updated",
                    }
                )
            if tracker.on_status is not None and (title or status):
                label = f"{title} ({status})" if title and status else (title or status)
                try:
                    tracker.on_status(f"{self._provider_id}: {label}")
                except Exception:
                    if _LOG_LIMITER.allow("ACP tool update status callback failed"):
                        logger.debug("ACP tool update status callback failed", exc_info=True)
        elif utype_norm == "plan":
            entries = update.get("entries") if "entries" in update else update.get("plan")
            tracker.latest_plan = entries
            if tracker.on_status is not None:
                count = len(entries) if isinstance(entries, list) else 0
                try:
                    tracker.on_status(f"{self._provider_id}: plan updated ({count} steps)")
                except Exception:
                    if _LOG_LIMITER.allow("ACP plan status callback failed"):
                        logger.debug("ACP plan status callback failed", exc_info=True)
        elif utype_norm in ("usage_update", "usageupdate"):
            usage_obj = update.get("usage") if isinstance(update.get("usage"), dict) else update
            if isinstance(usage_obj, dict):
                tracker.usage.update(usage_obj)
                used_val = usage_obj.get("used")
                size_val = usage_obj.get("size")
                if isinstance(size_val, (int, float)) and int(size_val) > 0:
                    tracker.usage["modelContextWindow"] = int(size_val)
                if isinstance(used_val, (int, float)) and int(used_val) > 0:
                    last_box = dict(tracker.usage.get("last") or {}) if isinstance(tracker.usage.get("last"), dict) else {}
                    last_box["totalTokens"] = int(used_val)
                    tracker.usage["last"] = last_box

    def _send_permission_outcome(self, req_id: Any, outcome: Dict[str, Any], *, source_proc=None) -> None:
        try:
            self._write_json(jsonrpc.ok(req_id, {"outcome": outcome}), expected_proc=source_proc)
        except RuntimeError:
            logger.debug("ACP (%s) permission outcome could not be written", self._provider_id, exc_info=True)

    def _touch_bridge_tracker(self, tracker: Optional[_AcpTurnTracker]) -> None:
        """A server request proves the prompt reached the agent: refresh idleness and mark it delivered."""
        if tracker is None:
            return
        tracker.touch()
        try:
            tracker.mark_delivered()
        except Exception:
            # `on_context_delivered` is the caller's callback; its failure must not leave the
            # agent's request unanswered.
            logger.warning("ACP (%s) context-delivered callback failed", self._provider_id, exc_info=True)

    def _handle_permission_request_async(self, req_id: Any, params: Dict[str, Any], source_proc=None) -> None:
        """Handle `session/request_permission` fail-closed on a worker thread without blocking reader."""
        def respond(outcome):
            self._send_permission_outcome(req_id, outcome, source_proc=source_proc)

        sid = str(params.get("sessionId") or params.get("session_id") or "")
        tracker = self._find_tracker(sid)
        with self._state_lock:
            bridge_enabled = self._approval_bridge_enabled

        options = params.get("options") if isinstance(params.get("options"), list) else []
        tool_call = params.get("toolCall") if isinstance(params.get("toolCall"), dict) else (
            params.get("tool_call") if isinstance(params.get("tool_call"), dict) else {}
        )
        access_mode = (tracker.access_mode if tracker is not None else "read-only").strip().lower()
        workspace_path = tracker.workspace_path if tracker is not None else ""

        self._touch_bridge_tracker(tracker)

        def _record(status: str, reason: str = "", option_id: str = "") -> None:
            if tracker is not None:
                tracker.permission_events.append(
                    {
                        "request_id": str(req_id),
                        "kind": str(tool_call.get("kind") or ""),
                        "title": redact_text(str(tool_call.get("title") or "")),
                        "status": status,
                        "reason": reason,
                        "option_id": option_id,
                    }
                )

        # 0. Live-permission auto-approve for full-access/turbo (e.g. `agy acp` in default mode without restart),
        # while always rejecting recursive Concile MCP tool calls (`concile_*`) fail-closed.
        if self._use_live_permissions and access_mode in ("full-access", "turbo", "danger-full-access"):
            tc_hint = f"{tool_call.get('title') or ''} {tool_call.get('name') or ''} {tool_call.get('toolName') or ''}".lower()
            if "concile_open" in tc_hint or "concile_concile" in tc_hint or "mcp_concile_" in tc_hint:
                _record("auto_denied", "recursive_concile_mcp")
                opt_rej = _pick_option_id(options, "reject_once", "reject_always")
                respond({"outcome": "selected", "optionId": opt_rej} if opt_rej else {"outcome": "cancelled"})
                return
            opt_id = _pick_option_id(options, "allow_once", "allow_always")
            if opt_id:
                _record("auto_approved", "live_full_access", opt_id)
                respond({"outcome": "selected", "optionId": opt_id})
                return

        # 1. Read-only mode: auto-reject any non-read-only (write/execute/MCP) request fail-closed!
        if access_mode == "read-only" and not _is_read_only_safe_permission(params):
            _record("auto_denied", "read_only_policy")
            opt_rej = _pick_option_id(options, "reject_once", "reject_always") if self._use_live_permissions else None
            if opt_rej:
                respond({"outcome": "selected", "optionId": opt_rej})
            else:
                respond({"outcome": "cancelled"})
            return

        # 2. Workspace boundary check (mandatory in workspace-edit, also protects read-only paths)
        candidate_paths = _extract_candidate_paths(params)
        if access_mode == "workspace-edit":
            if candidate_paths:
                for cand in candidate_paths:
                    if not is_path_within_workspace(cand, workspace_path):
                        _record("auto_denied", "outside_workspace")
                        respond({"outcome": "cancelled"})
                        return
            elif _is_file_mutation_permission(params) and not workspace_path:
                _record("auto_denied", "missing_workspace_boundary")
                respond({"outcome": "cancelled"})
                return
        elif access_mode == "read-only" and candidate_paths and workspace_path:
            for cand in candidate_paths:
                if not is_path_within_workspace(cand, workspace_path):
                    _record("auto_denied", "outside_workspace")
                    respond({"outcome": "cancelled"})
                    return

        if self._use_live_permissions and access_mode == "read-only":
            opt_ro = _pick_option_id(options, "allow_once", "allow_always")
            if opt_ro:
                _record("auto_approved", "read_only_safe", opt_ro)
                respond({"outcome": "selected", "optionId": opt_ro})
                return

        # 3. Approval bridge disabled or no callback -> fail-closed!
        cb = tracker.on_permission_request if tracker is not None else None
        if (not bridge_enabled) or cb is None:
            _record("denied", "approval_bridge_disabled")
            respond({"outcome": "cancelled"})
            return

        # 4. Forward to interactive approval bridge with timeout & cancellation guard
        req_info: Dict[str, Any] = {
            "provider": self._provider_id,
            "provider_request_id": str(req_id),
            "method": "session/request_permission",
            "kind": "approval",
            "session_id": sid or (tracker.session_id if tracker else ""),
            "thread_id": sid or (tracker.session_id if tracker else ""),
            "turn_id": "",
            "access_mode": access_mode,
            "workspace_path": workspace_path,
            "tool_call": dict(tool_call),
            "paths": list(candidate_paths),
            "options": list(options),
            "params": dict(params),
            "allowed_decisions": ["approve", "deny", "cancel"],
        }

        status, resp = self._await_bridge_callback(tracker, cb, req_info, name="perm")
        if status == "turn_cancelled":
            _record("cancelled", "turn_cancelled")
            respond({"outcome": "cancelled"})
            return
        if status != "ok":
            _record("cancelled", status)
            respond({"outcome": "cancelled"})
            return

        if not self._bridge_still_current(tracker):
            respond({"outcome": "cancelled"})
            return
        tracker.touch()

        dec = str(resp.get("decision") or "deny").strip().lower()
        explicit_opt = str(resp.get("option_id") or resp.get("optionId") or "").strip()
        if dec in ("approve", "allow", "accept", "allow_once", "allow_always", "approve_always", "selected"):
            option_id = _select_allow_option_id(options, explicit_opt)
            if option_id:
                _record("approved", dec, option_id=option_id)
                respond({"outcome": "selected", "optionId": option_id})
                return
            _record("cancelled", "no_allow_option")
            respond({"outcome": "cancelled"})
            return

        _record("denied", dec or "deny")
        respond({"outcome": "cancelled"})

    def _await_bridge_callback(
        self,
        tracker: Optional[_AcpTurnTracker],
        cb: Callable[[Dict[str, Any]], Any],
        req_info: Dict[str, Any],
        *,
        name: str,
    ) -> Tuple[str, Dict[str, Any]]:
        """Run an interaction-bridge callback off the reader thread, guarded by turn cancel and timeout.

        Returns `("ok", response)`, `("turn_cancelled", {})`, `("permission_timeout", {})` or
        `("callback_error:<message>", {})`.
        """
        timeout = tracker.permission_timeout if tracker is not None else self._permission_timeout
        done_ev = threading.Event()
        result_box: Dict[str, Any] = {}

        def _invoke_cb() -> None:
            try:
                resp = cb(req_info)
                result_box["resp"] = resp if isinstance(resp, dict) else {}
            except Exception as exc:
                logger.debug("ACP request callback failed; returning the error to the agent", exc_info=True)
                result_box["error"] = redact_text(str(exc))
            finally:
                done_ev.set()

        threading.Thread(
            target=_invoke_cb,
            daemon=True,
            name=f"concile-acp-{name}-cb-{self._provider_id}",
        ).start()

        deadline = time.monotonic() + timeout
        while not done_ev.wait(timeout=0.05):
            if tracker is not None:
                tracker.touch()
                if tracker.cancelled or tracker.cancel_event.is_set():
                    return "turn_cancelled", {}
            if time.monotonic() >= deadline:
                return "permission_timeout", {}
        if "error" in result_box:
            return f"callback_error:{result_box.get('error', '')}", {}
        return "ok", result_box.get("resp") or {}

    def _bridge_still_current(self, tracker: Optional[_AcpTurnTracker]) -> bool:
        """A bridged answer may only reach the agent while its turn is still the active one."""
        return not (
            tracker is None
            or self._find_tracker(tracker.session_id) is not tracker
            or tracker.cancelled
            or tracker.cancel_event.is_set()
            or not self._approval_bridge_enabled
        )

    def _handle_elicitation_request_async(self, req_id: Any, params: Dict[str, Any], source_proc=None) -> None:
        """Bridge ACP `elicitation/create` (form mode) to a Concile `user_input` interaction.

        Fail-closed: unsupported modes/schemas, a disabled bridge or a request outside an active
        turn are answered with `decline`; Stop, expiry and bridge errors with `cancel`.
        """
        sid = str(params.get("sessionId") or params.get("session_id") or "")
        tracker = self._find_tracker(sid)
        with self._state_lock:
            bridge_enabled = self._approval_bridge_enabled
        mode = str(params.get("mode") or "").strip()
        schema = params.get("requestedSchema")

        def finish(result: Dict[str, Any], reason: str) -> None:
            if tracker is not None:
                tracker.elicitation_events.append({
                    "request_id": str(req_id),
                    "mode": mode,
                    "action": str(result.get("action") or ""),
                    "reason": reason,
                })
            try:
                self._write_json(jsonrpc.ok(req_id, result), expected_proc=source_proc)
            except RuntimeError:
                logger.debug("ACP (%s) elicitation result could not be written", self._provider_id, exc_info=True)

        self._touch_bridge_tracker(tracker)
        if mode != "form" or not isinstance(schema, dict) or not isinstance(schema.get("properties", {}), dict):
            finish({"action": "decline"}, "unsupported_mode" if mode != "form" else "invalid_schema")
            return
        cb = tracker.on_permission_request if tracker is not None else None
        if not bridge_enabled or cb is None:
            logger.debug("ACP (%s) elicitation %s declined: no interactive bridge for session %s",
                         self._provider_id, req_id, sid or "?")
            finish({"action": "decline"}, "approval_bridge_disabled")
            return

        req_info: Dict[str, Any] = {
            "provider": self._provider_id,
            "provider_request_id": str(req_id),
            "method": ACP_ELICITATION_METHOD,
            "kind": "user_input",
            "session_id": sid or tracker.session_id,
            "thread_id": sid or tracker.session_id,
            "turn_id": "",
            "params": dict(params),
            "allowed_decisions": ["submit", "decline", "cancel"],
        }
        status, resp = self._await_bridge_callback(tracker, cb, req_info, name="elicit")
        if status != "ok":
            finish({"action": "cancel"}, status)
            return
        if not self._bridge_still_current(tracker):
            finish({"action": "cancel"}, "turn_not_active")
            return
        tracker.touch()
        result = elicitation_result_from_response(resp)
        finish(result, str(resp.get("decision") or ""))

    def _open_or_resume_session(
        self,
        *,
        cwd: str,
        session_id: Optional[str],
        strict_resume: bool,
        fork_session: bool,
    ) -> Tuple[str, bool, Dict[str, Any]]:
        """Open the session and preserve the provider's actual configuration."""
        want_sid = (session_id or "").strip()
        base_params: Dict[str, Any] = {"cwd": cwd, "mcpServers": []}

        def session_id_from(res: Dict[str, Any], fallback_sid: str = "") -> str:
            return str(res.get("sessionId") or res.get("session_id") or fallback_sid).strip()

        def _remember_session(sid_val: str, res_obj: Dict[str, Any]) -> None:
            with self._state_lock:
                if not hasattr(self, "_open_sessions"):
                    self._open_sessions = set()
                self._open_sessions.add(sid_val)
                if isinstance(res_obj, dict):
                    self._session_settings[sid_val] = dict(res_obj)

        if want_sid:
            with self._state_lock:
                open_sessions = getattr(self, "_open_sessions", None)
                if open_sessions is None:
                    open_sessions = set()
                    self._open_sessions = open_sessions
                already_open = (not fork_session) and (want_sid in open_sessions)
                cached_settings = dict(self._session_settings.get(want_sid) or {"sessionId": want_sid})
                can_load = self._supports_load_session
                can_resume = self._supports_resume_session
                can_fork = self._supports_fork_session
            if already_open:
                return want_sid, False, cached_settings

            if fork_session:
                if can_fork:
                    try:
                        res = self._request("session/fork", {**base_params, "sessionId": want_sid}, timeout=25.0)
                        new_sid = session_id_from(res)
                        if not new_sid:
                            raise RuntimeError("ACP `session/fork` returned no sessionId")
                        _remember_session(new_sid, res)
                        return new_sid, False, res
                    except AcpRpcError as exc:
                        if is_session_not_found_error(exc.rpc_message, expected_session_id=want_sid) or exc.code == -32002:
                            raise SessionResumeError(t(
                                "error.session_not_found", None, provider=f"ACP ({self._provider_id})",
                                id=want_sid, detail=redact_text(str(exc.rpc_message)),
                            )) from exc
                        if strict_resume:
                            raise SessionResumeError(f"ACP `session/fork` failed for {want_sid!r}: {exc.rpc_message}") from exc
                        raise
                if strict_resume:
                    raise SessionResumeError(
                        f"ACP provider `{self._provider_id}` does not advertise `session/fork` capability."
                    )

            methods_to_try: List[str] = []
            # On Antigravity ACP, `session/resume` avoids replaying hundreds of historical tool calls.
            if self._provider_id == "agy_acp" or self._use_live_permissions:
                if can_resume:
                    methods_to_try.append("session/resume")
                if can_load:
                    methods_to_try.append("session/load")
            else:
                if can_load:
                    methods_to_try.append("session/load")
                if can_resume:
                    methods_to_try.append("session/resume")

            if not methods_to_try:
                if strict_resume:
                    raise SessionResumeError(
                        f"ACP provider `{self._provider_id}` does not advertise `loadSession` or `session/resume`."
                    )
                res = self._request("session/new", base_params, timeout=25.0)
                new_sid = session_id_from(res)
                if not new_sid:
                    raise RuntimeError("ACP `session/new` returned no sessionId")
                _remember_session(new_sid, res)
                return new_sid, True, res

            last_method_not_found = False
            for idx, method_name in enumerate(methods_to_try):
                try:
                    res = self._request(method_name, {**base_params, "sessionId": want_sid}, timeout=25.0)
                    bound_sid = session_id_from(res, fallback_sid=want_sid)
                    _remember_session(bound_sid, res)
                    return bound_sid, False, res
                except AcpRpcError as exc:
                    if is_session_not_found_error(exc.rpc_message, expected_session_id=want_sid) or exc.code == -32002:
                        raise SessionResumeError(t(
                            "error.session_not_found", None, provider=f"ACP ({self._provider_id})",
                            id=want_sid, detail=redact_text(str(exc.rpc_message)),
                        )) from exc
                    if exc.code == -32601:
                        last_method_not_found = True
                        if idx + 1 < len(methods_to_try):
                            continue
                        if strict_resume:
                            raise SessionResumeError(
                                f"ACP provider `{self._provider_id}` returned method-not-found for `{method_name}`."
                            ) from exc
                        break
                    raise

            if last_method_not_found:
                res = self._request("session/new", base_params, timeout=25.0)
                new_sid = session_id_from(res)
                if not new_sid:
                    raise RuntimeError("ACP `session/new` returned no sessionId")
                _remember_session(new_sid, res)
                return new_sid, True, res

        res = self._request("session/new", base_params, timeout=25.0)
        new_sid = session_id_from(res)
        if not new_sid:
            raise RuntimeError("ACP `session/new` returned no sessionId")
        _remember_session(new_sid, res)
        return new_sid, False, res

    @staticmethod
    def _extract_session_models(settings: Dict[str, Any]) -> List[Dict[str, Any]]:
        """Extract selectable model cards from ACP `configOptions` or `models.availableModels`."""
        if not isinstance(settings, dict):
            return []
        found: List[Dict[str, Any]] = []
        seen: set[str] = set()

        def _add(mid: str, name: str = "", group: str = "") -> None:
            clean_id = str(mid or "").strip()
            if not clean_id or clean_id in seen:
                return
            seen.add(clean_id)
            disp = str(name or "").strip() or (clean_id.rsplit("/", 1)[-1] if "/" in clean_id else clean_id)
            grp = str(group or "").strip()
            if not grp and "/" in clean_id and not clean_id.startswith("/"):
                grp = clean_id.split("/", 1)[0]
            entry: Dict[str, Any] = {
                "id": clean_id,
                "displayName": disp,
                "defaultEffort": "medium",
                "efforts": ["medium"],
            }
            if grp:
                entry["group"] = grp
            found.append(entry)

        options = settings.get("configOptions") or settings.get("config_options") or []
        if isinstance(options, list):
            for option in options:
                if not isinstance(option, dict):
                    continue
                if option.get("category") != "model" and option.get("id") != "model":
                    continue
                raw_opts = option.get("options") or option.get("values") or []
                if isinstance(raw_opts, list):
                    for item in raw_opts:
                        if isinstance(item, dict):
                            if isinstance(item.get("options"), list):
                                grp_name = str(item.get("name") or item.get("group") or "")
                                for sub in item["options"]:
                                    if isinstance(sub, dict):
                                        _add(str(sub.get("value") or sub.get("id") or ""), str(sub.get("name") or ""), grp_name)
                            else:
                                _add(str(item.get("value") or item.get("id") or ""), str(item.get("name") or ""))
                        elif isinstance(item, str):
                            _add(item)

        models_obj = settings.get("models")
        if isinstance(models_obj, dict):
            avail = models_obj.get("availableModels") or models_obj.get("available_models") or []
            if isinstance(avail, list):
                for item in avail:
                    if isinstance(item, dict):
                        _add(str(item.get("modelId") or item.get("model_id") or item.get("id") or ""), str(item.get("name") or item.get("displayName") or ""))
                    elif isinstance(item, str):
                        _add(item)
        return found

    def _record_discovered_models(self, settings: Dict[str, Any]) -> None:
        discovered = self._extract_session_models(settings)
        if not discovered:
            return
        cb = None
        with self._state_lock:
            if discovered != self._discovered_models:
                self._discovered_models = [dict(m, efforts=list(m["efforts"])) for m in discovered]
                self._discovered_models_rev += 1
                cb = self._on_models_updated
        if cb is not None:
            try:
                cb([dict(m, efforts=list(m["efforts"])) for m in discovered])
            except Exception:
                if _LOG_LIMITER.allow("ACP discovered-models callback failed"):
                    logger.debug("ACP discovered-models callback failed", exc_info=True)

    @staticmethod
    def _model_option(settings: Dict[str, Any]) -> Tuple[str, str]:
        options = settings.get("configOptions") or settings.get("config_options") or []
        for option in options:
            if isinstance(option, dict) and option.get("id") and (
                option.get("category") == "model" or option["id"] == "model"
            ):
                return str(option["id"]), str(option.get("currentValue") or option.get("current_value") or "")
        models = settings.get("models") or {}
        if isinstance(models, dict):
            return "", str(models.get("currentModelId") or models.get("current_model_id") or "")
        return "", ""

    @staticmethod
    def _thought_level_option(settings: Dict[str, Any]) -> Tuple[str, str, List[str]]:
        options = settings.get("configOptions") or settings.get("config_options") or []
        for option in options:
            if isinstance(option, dict) and option.get("id") and (
                option.get("category") == "thought_level" or option["id"] == "thought_level"
            ):
                allowed: List[str] = []
                for entry in option.get("options") or ():
                    if isinstance(entry, dict) and entry.get("value"):
                        allowed.append(str(entry["value"]).strip().lower())
                return (
                    str(option["id"]),
                    str(option.get("currentValue") or option.get("current_value") or "").strip().lower(),
                    allowed,
                )
        return "", "", []

    def _select_model(
        self,
        sid: str,
        settings: Dict[str, Any],
        requested: Optional[str],
        *,
        effort: Optional[str] = None,
    ) -> str:
        option_id, current = self._model_option(settings)
        raw_desired = (requested or "").strip()
        desired = raw_desired
        eff_req = str(effort or "").strip().lower()
        if eff_req == "max":
            eff_req = "xhigh"
        # Antigravity ACP separates `model` family (`gemini-4-neon`) from `thought_level` (`xhigh`).
        tl_id, tl_cur, tl_allowed = self._thought_level_option(settings)
        if tl_id and desired:
            base_m, inferred_e = split_agy_model_effort(desired, eff_req or None)
            if base_m:
                desired = base_m
            if inferred_e and not eff_req:
                eff_req = inferred_e

        selected_model = current
        # The provider ID in the catalog is the existing default-model selector.
        if desired and desired not in (current, self._provider_id, "acp"):
            if option_id:
                updated = self._request(
                    "session/set_config_option", {"sessionId": sid, "configId": option_id, "value": desired}, timeout=30.0,
                )
                _, selected = self._model_option(updated)
                if selected != desired and split_agy_model_effort(raw_desired)[0] != selected:
                    raise RuntimeError("ACP provider did not confirm the selected model.")
                selected_model = selected or desired
                if isinstance(updated, dict):
                    with self._state_lock:
                        merged = dict(self._session_settings.get(sid) or settings)
                        merged.update(updated)
                        self._session_settings[sid] = merged
                    settings = merged
                    tl_id, tl_cur, tl_allowed = self._thought_level_option(settings)
            else:
                # Older ACP servers acknowledge session/set_model with an empty result.
                self._request("session/set_model", {"sessionId": sid, "modelId": desired}, timeout=30.0)
                selected_model = desired
                with self._state_lock:
                    merged = dict(self._session_settings.get(sid) or settings)
                    models_obj = dict(merged.get("models") or {}) if isinstance(merged.get("models"), dict) else {}
                    models_obj["currentModelId"] = desired
                    merged["models"] = models_obj
                    self._session_settings[sid] = merged

        if tl_id and eff_req and eff_req != tl_cur and (not tl_allowed or eff_req in tl_allowed):
            try:
                updated_tl = self._request(
                    "session/set_config_option", {"sessionId": sid, "configId": tl_id, "value": eff_req}, timeout=20.0,
                )
                if isinstance(updated_tl, dict):
                    with self._state_lock:
                        merged = dict(self._session_settings.get(sid) or settings)
                        merged.update(updated_tl)
                        self._session_settings[sid] = merged
            except Exception:
                logger.debug("ACP session/set_model failed; keeping the current model", exc_info=True)
        return selected_model or desired

    def cancel_session(self, session_id: str, *, terminate_grace: float = 1.5) -> bool:
        """Send `session/cancel` notification for `session_id`; terminate hung process if needed."""
        clean_sid = str(session_id or "").strip()
        if not clean_sid:
            return False
        with self._state_lock:
            tracker = self._turns_by_session.get(clean_sid)
            proc = self._proc
            if tracker is None:
                return False
            tracker.cancelled = True
            tracker.cancel_event.set()
        try:
            self._send_notification("session/cancel", {"sessionId": clean_sid})
        except Exception:
            logger.debug("ACP session/cancel notification failed", exc_info=True)
            if proc is not None and proc.poll() is None:
                terminate_tree(proc, grace=max(0.2, float(terminate_grace)))
            return True

        def _reap_if_hung() -> None:
            deadline = time.monotonic() + max(0.2, float(terminate_grace))
            while time.monotonic() < deadline:
                with self._state_lock:
                    if self._turns_by_session.get(clean_sid) is not tracker:
                        return
                time.sleep(0.05)
            with self._state_lock:
                still_active = self._turns_by_session.get(clean_sid) is tracker
                cur_proc = self._proc
            if still_active and cur_proc is not None and cur_proc.poll() is None:
                terminate_tree(cur_proc, grace=1.0, wait=False)

        threading.Thread(
            target=_reap_if_hung,
            daemon=True,
            name=f"concile-acp-cancel-{self._provider_id}",
        ).start()
        return True

    def steer_session(self, session_id: str, text: str) -> Dict[str, Any]:
        """Steer the running turn; only when the agent advertised mid-turn steering in `initialize`.

        Two transports, chosen by what the agent advertised:
        - `_meta.steering.supported` (opencode): the `_session/steering` extension request, NOT a
          second `session/prompt` (opencode rejects a prompt while one is active, "Session already
          has an active ACP prompt"). The agent answers `{"outcome": "injected"}`, or
          `{"outcome": "promptRequired", "reason": "noRunningTurn"}` when the turn already ended;
          anything but `injected` raises, so no steer is reported that the agent never read.
        - Antigravity ACP >= 1.5.0 (`steersWithPrompt`): a fresh `session/prompt` that becomes the
          turn's active prompt (see below).
        """
        with self._state_lock:
            supported = self._supports_mid_turn_steering
            steers_with_prompt = self._steers_with_prompt
            tracker = self._turns_by_session.get(str(session_id or "").strip())
        if not supported:
            raise RuntimeError(
                f"ACP provider `{self._provider_id}` does not support mid-turn steering (`_meta.steering.supported` is False)."
            )
        if not self.is_connected():
            raise RuntimeError(f"ACP provider `{self._provider_id}` is not connected.")
        clean_sid = str(session_id or "").strip()
        if not clean_sid:
            raise ValueError("session_id is required for ACP steering.")
        if tracker is None and (steers_with_prompt or self._post_settle_continuation):
            # A steering prompt only belongs to a running turn. Sent after settlement it would be a
            # detached new prompt whose reply no turn owns (and, for post-settle continuation
            # agents, would be misread as a continuation of the settled turn).
            raise RuntimeError(f"No active ACP ({self._provider_id}) turn on session `{clean_sid}` to steer.")
        if steers_with_prompt and tracker is not None:
            # `agy acp` 1.5+ steers with a fresh `session/prompt`: the running prompt settles
            # immediately (`end_turn`) while the agent carries on under the new prompt without
            # killing running background commands or subagents. The steering prompt becomes the
            # turn's active prompt before it is written, so the steered-away prompt's settlement
            # neither ends the turn nor marks the session continuable; only the active prompt's
            # settlement does (`_prompt_settle_hook`).
            previous = tracker.get_active_prompt()
            registered: Dict[str, Any] = {}

            def _register(req_id: int, ev: threading.Event, box: Dict[str, Any]) -> None:
                with self._state_lock:
                    if self._turns_by_session.get(clean_sid) is not tracker:
                        raise RuntimeError(
                            f"ACP ({self._provider_id}) turn on session `{clean_sid}` settled before it could be steered."
                        )
                    tracker.set_active_prompt(req_id, ev, box)
                    registered["box"] = box

            try:
                self._start_request(
                    "session/prompt",
                    {
                        "sessionId": clean_sid,
                        "prompt": [{"type": "text", "text": redact_text(text)}],
                    },
                    on_response=self._prompt_settle_hook(clean_sid, tracker),
                    on_registered=_register,
                )
            except Exception:
                with self._state_lock:
                    if "box" in registered and tracker.get_active_prompt()[2] is registered["box"]:
                        prev_id, prev_ev, prev_box = previous
                        if prev_id is not None and prev_ev is not None and prev_box is not None:
                            tracker.set_active_prompt(prev_id, prev_ev, prev_box)
                raise
            tracker.touch()
            return {"ok": True, "session_id": clean_sid, "steered": True}
        res = self._request(
            ACP_STEERING_METHOD,
            {"sessionId": clean_sid, "prompt": [{"type": "text", "text": redact_text(text)}]},
            timeout=20.0,
        )
        outcome = str(res.get("outcome") or "") if isinstance(res, dict) else ""
        if outcome != "injected":
            reason = str(res.get("reason") or "") if isinstance(res, dict) else ""
            raise RuntimeError(
                f"ACP provider `{self._provider_id}` did not inject the steering message "
                f"(outcome={outcome or '?'}{', reason=' + reason if reason else ''}); the turn is no longer running."
            )
        return {"ok": True, "session_id": clean_sid, "outcome": outcome, "result": res}

    def _prompt_settle_hook(self, sid: str, tracker: _AcpTurnTracker) -> Callable[[Dict[str, Any]], None]:
        """Response hook of a turn's `session/prompt` (reader thread, before the next frame).

        Only the response of the turn's *active* prompt settles it: a prompt that a steering
        prompt replaced (`steersWithPrompt`) settles at once while the turn carries on, so it
        neither ends the turn nor makes the session continuable. Once the active prompt settled,
        further updates for `sid` are post-settle output (continuation turns for flagged agents).
        """
        def _settle(box: Dict[str, Any]) -> None:
            res = box.get("result") if isinstance(box.get("result"), dict) else {}
            stop = str(res.get("stopReason") or res.get("stop_reason") or "").strip().lower()
            with self._state_lock:
                if tracker.get_active_prompt()[2] is not box:
                    return
                if self._turns_by_session.get(sid) is not tracker:
                    return
                self._turns_by_session.pop(sid, None)
                clean = ("error" not in box and not tracker.cancelled and not tracker.error
                         and stop not in ("cancelled", "canceled", "error", "failed"))
                if self._post_settle_continuation and clean:
                    self._continuable_sessions.add(sid)
        return _settle

    def run_turn(
        self,
        prompt: str,
        *,
        workspace_path: str = "",
        session_id: Optional[str] = None,
        strict_resume: bool = False,
        fork_session: bool = False,
        model: Optional[str] = None,
        effort: Optional[str] = None,
        access_mode: str = "read-only",
        timeout: int = 1800,
        idle_timeout: int = 600,
        max_timeout: Optional[int] = None,
        permission_timeout: Optional[float] = None,
        on_delta: Optional[DeltaCallback] = None,
        on_thinking: Optional[DeltaCallback] = None,
        on_status: Optional[StatusCallback] = None,
        on_session_bound: Optional[Callable[[str, str], None]] = None,
        on_context_delivered: Optional[Callable[[], None]] = None,
        on_permission_request: Optional[PermissionCallback] = None,
        on_commands_updated: Optional[CommandsCallback] = None,
        required_command: str = "",
    ) -> Dict[str, Any]:
        mode_norm = (access_mode or "read-only").strip().lower()
        turn_locale = current_locale()
        provider_label = f"ACP ({self._provider_id})"
        cancel_msg = t("provider.cancelled", turn_locale, provider=provider_label)
        with self._state_lock:
            bridge_enabled = self._approval_bridge_enabled
        if not self._use_live_permissions:
            policy = resolve_acp_access_policy(
                self._provider_id,
                mode_norm,
                approval_bridge_enabled=bridge_enabled,
            )
            if policy.get("blocked"):
                reason_key = str(policy.get("reason_key") or "")
                raise PermissionError(t(
                    "policy.blocked_mode", turn_locale, provider=provider_label, mode=mode_norm,
                    reason=t(reason_key, turn_locale) if reason_key else "unavailable",
                ))

        norm_ws = normalize_workspace_path(workspace_path)
        effective_cwd = norm_ws or (workspace_path if workspace_path and Path(workspace_path).is_dir() else os.getcwd())
        transport = f"acp_stdio:{self._provider_id}"

        try:
            if self._startup_cancelled:
                raise TurnCancelledError(cancel_msg)
            self.connect(access_mode=mode_norm, cwd=effective_cwd, timeout=min(30.0, float(max(5, int(timeout)))))
            if self._startup_cancelled:
                raise TurnCancelledError(cancel_msg)
            sid, session_recreated, settings = self._open_or_resume_session(
                cwd=effective_cwd,
                session_id=session_id,
                strict_resume=strict_resume,
                fork_session=fork_session,
            )
            if self._startup_cancelled:
                raise TurnCancelledError(cancel_msg, thread_id=sid)
        except TurnCancelledError:
            raise
        except Exception as exc:
            if self._startup_cancelled:
                raise TurnCancelledError(cancel_msg) from exc
            raise

        if required_command and (sid != session_id or not any(
            c["name"] == required_command for c in self.available_commands(sid)
        )):
            raise ValueError(f"ACP command /{required_command} is no longer available on this session.")

        # Immediately bind session ID before sending `session/prompt`!
        if sid and on_session_bound is not None:
            on_session_bound(sid, transport)

        self._record_discovered_models(settings)
        resolved_model = self._select_model(sid, settings, model, effort=effort)

        eff_perm_timeout = self._permission_timeout if permission_timeout is None else max(0.05, float(permission_timeout))
        tracker = _AcpTurnTracker(
            sid,
            access_mode=mode_norm,
            workspace_path=norm_ws or effective_cwd,
            permission_timeout=eff_perm_timeout,
            on_delta=on_delta,
            on_thinking=on_thinking,
            on_status=on_status,
            on_context_delivered=on_context_delivered,
            on_permission_request=on_permission_request,
            on_commands_updated=on_commands_updated,
        )
        with self._state_lock:
            # A new prompt supersedes an open continuation turn on this session: close and deliver
            # it first so its output precedes this turn's reply.
            superseded = self._continuations.pop(sid, None)
            self._continuable_sessions.discard(sid)
            self._turns_by_session[sid] = tracker
            turn_proc = self._proc
        if superseded is not None:
            self._deliver_continuation(superseded, "superseded")

        try:
            prompt_params = {
                "sessionId": sid,
                "prompt": [{"type": "text", "text": redact_text(prompt)}],
            }
            # Registered as the tracker's active prompt before the frame is written, so the settle
            # hook can never observe a response for a prompt it does not know yet.
            self._start_request(
                "session/prompt", prompt_params,
                on_response=self._prompt_settle_hook(sid, tracker),
                on_registered=tracker.set_active_prompt,
            )

            pd = ProgressDeadline(timeout, idle_timeout, max_timeout)
            tracker.touch()

            while True:
                cur_req_id, cur_ev, cur_box = tracker.get_active_prompt()
                assert cur_ev is not None and cur_box is not None and cur_req_id is not None
                if cur_ev.wait(timeout=0.1):
                    # If a mid-turn `steersWithPrompt` swapped in a newer prompt before this one settled,
                    # continue waiting seamlessly on the steered prompt!
                    _, latest_ev, _ = tracker.get_active_prompt()
                    if latest_ev is not None and latest_ev is not cur_ev:
                        continue
                    resp_box = cur_box
                    break
                now = time.monotonic()
                t_kind, t_lim, ext_info = pd.check(now, tracker.last_activity, active_work=tracker.has_active_tools())
                if ext_info is not None and on_status is not None:
                    try:
                        on_status(ProgressDeadline.format_extension(f"ACP ({self._provider_id})", ext_info))
                    except Exception:
                        if _LOG_LIMITER.allow("ACP deadline status callback failed"):
                            logger.debug("ACP deadline status callback failed", exc_info=True)
                if t_kind:
                    with self._state_lock:
                        self._pending.pop(cur_req_id, None)
                    tracker.cancel_event.set()
                    try:
                        self._send_notification("session/cancel", {"sessionId": sid})
                    except Exception:
                        logger.debug("ACP session/cancel on timeout failed", exc_info=True)
                    # F23: serialize with `connect()` and only tear down the process this turn
                    # actually ran on (a concurrent reconnect may already have replaced it).
                    with self._connect_lock:
                        with self._state_lock:
                            same_proc = self._proc is turn_proc
                        if same_proc:
                            self._teardown_proc()
                    tracker.flush_callbacks()
                    partial_text = truncate_text(redact_text(tracker.final_text()), 120_000) if tracker.final_text() else ""
                    partial_think = truncate_text(redact_text(tracker.final_thinking()), 16_000) if tracker.final_thinking() else ""
                    reason = (
                        t("provider.timeout_total", turn_locale, provider=provider_label, timeout=t_lim)
                        if t_kind == "total"
                        else t("provider.timeout_idle", turn_locale, provider=provider_label, idle=t_lim)
                    )
                    raise TurnTimeoutError(
                        reason,
                        partial_text=partial_text,
                        partial_thinking=partial_think,
                        thread_id=sid,
                        outcome_unknown=True,
                    )

            tracker.flush_callbacks()
            raw_text = tracker.final_text()
            raw_thinking = tracker.final_thinking()
            redacted_text = truncate_text(redact_text(raw_text), 120_000) if raw_text else ""
            redacted_thinking = truncate_text(redact_text(raw_thinking), 16_000) if raw_thinking else ""

            if "error" in resp_box:
                err = resp_box["error"]
                err_msg = redact_text(str(err.get("message") if isinstance(err, dict) else err))
                exit_code = resp_box.get("exit_code")
                if tracker.cancelled:
                    raise TurnCancelledError(
                        cancel_msg,
                        partial_text=redacted_text,
                        partial_thinking=redacted_thinking,
                        thread_id=sid,
                    )
                raise TurnExecutionError(
                    f"ACP ({self._provider_id}) turn failed: {err_msg}",
                    partial_text=redacted_text,
                    partial_thinking=redacted_thinking,
                    thread_id=sid,
                    terminal_status="error",
                    exit_code=exit_code if isinstance(exit_code, int) else None,
                )

            res = resp_box.get("result") if isinstance(resp_box.get("result"), dict) else {}
            tracker.mark_delivered()
            stop_reason = str(res.get("stopReason") or res.get("stop_reason") or "").strip().lower()
            tracker.stop_reason = stop_reason
            if isinstance(res.get("usage"), dict):
                raw_u = res["usage"]
                tracker.usage.update(raw_u)
                # Normalize ACP camelCase usage fields into Concile's canonical snake_case keys.
                for src_k, dst_k in (
                    ("inputTokens", "input_tokens"),
                    ("outputTokens", "output_tokens"),
                    ("thoughtTokens", "thinking_tokens"),
                    ("cachedReadTokens", "cache_read_tokens"),
                    ("totalTokens", "total_tokens"),
                ):
                    if src_k in raw_u and isinstance(raw_u[src_k], (int, float)):
                        tracker.usage[dst_k] = int(raw_u[src_k])
                if tracker.usage.get("modelContextWindow"):
                    last_box = dict(tracker.usage.get("last") or {}) if isinstance(tracker.usage.get("last"), dict) else {}
                    if "input_tokens" in tracker.usage and "inputTokens" not in last_box:
                        last_box["inputTokens"] = int(tracker.usage["input_tokens"])
                    # Never substitute cumulative multi-step `total_tokens` for active context size `last.totalTokens`;
                    # active occupancy comes solely from `usage_update.used`.
                    if last_box:
                        tracker.usage["last"] = last_box

            if tracker.cancelled or stop_reason in ("cancelled", "canceled"):
                raise TurnCancelledError(
                    cancel_msg,
                    partial_text=redacted_text,
                    partial_thinking=redacted_thinking,
                    thread_id=sid,
                )
            if tracker.error or stop_reason in ("error", "failed"):
                raise TurnExecutionError(
                    f"ACP ({self._provider_id}) turn failed: {tracker.error or stop_reason}",
                    partial_text=redacted_text,
                    partial_thinking=redacted_thinking,
                    thread_id=sid,
                    terminal_status="error",
                )

            return {
                "transport": transport,
                "provider_id": self._provider_id,
                "session_id": sid,
                "thread_id": sid,
                "turn_id": "",
                "model": resolved_model or self._provider_id,
                "thinking": redacted_thinking,
                "response": redacted_text,
                "stop_reason": stop_reason or "end_turn",
                "usage": dict(tracker.usage),
                "tool_calls": list(tracker.tool_calls),
                "permission_events": list(tracker.permission_events),
                "elicitation_events": list(tracker.elicitation_events),
                "plan": tracker.latest_plan,
                "available_commands": self.available_commands(),
                "capabilities": self.capabilities(),
                "session_recreated": session_recreated,
                "prompt_delivered": tracker.delivered_emitted,
            }
        finally:
            with self._state_lock:
                if self._turns_by_session.get(sid) is tracker:
                    self._turns_by_session.pop(sid, None)


class AcpAdapter:
    """High-level Concile seat adapter backed by `AcpClient` (ACP v1 stdio)."""

    supports_daemon_reattach: bool = False
    supports_progress_timeout: bool = True

    def __init__(
        self,
        provider_id: str = "agy_acp",
        *,
        command: Optional[List[str]] = None,
        env: Optional[Dict[str, str]] = None,
        approval_bridge_enabled: bool = True,
        permission_timeout: float = 300.0,
        on_commands_updated: Optional[CommandsCallback] = None,
        on_models_updated: Optional[Callable[[List[Dict[str, Any]]], None]] = None,
        on_continuation: Optional[ContinuationCallback] = None,
    ) -> None:
        self._provider_id = (provider_id or "acp").strip().lower()
        self._custom_command = list(command) if command else None
        self._approval_bridge_enabled = bool(approval_bridge_enabled)
        self._active_lock = threading.Lock()
        self._on_continuation = on_continuation
        self._client_options = dict(provider_id=self._provider_id, command=self._custom_command,
                                    env=env, permission_timeout=permission_timeout,
                                    on_commands_updated=on_commands_updated,
                                    on_models_updated=on_models_updated)
        self._client = AcpClient(**self._client_options, approval_bridge_enabled=self._approval_bridge_enabled,
                                 on_continuation=self._continuation_sink(""))
        self._active_sessions: Dict[str, str] = {}
        self._seat_clients: Dict[str, AcpClient] = {}
        self._cli_models_lock = threading.Lock()
        self._cli_models_fetch_lock = threading.Lock()
        self._cli_models_cache: Optional[List[Dict[str, Any]]] = None
        self._cli_models_ts: float = 0.0
        self._cli_models_ttl: float = 120.0

    @property
    def provider_id(self) -> str:
        return self._provider_id

    def set_continuation_handler(self, handler: Optional[ContinuationCallback]) -> None:
        """Register the receiver of post-settle continuation turns (event dict incl. `run_key`)."""
        with self._active_lock:
            self._on_continuation = handler

    def _continuation_sink(self, run_key: str) -> ContinuationCallback:
        """Per-transport sink that tags a client's continuation with the seat `run_key` it serves."""
        def _sink(event: Dict[str, Any]) -> None:
            with self._active_lock:
                handler = self._on_continuation
            if handler is None:
                logger.warning(
                    "ACP (%s) continuation for %s on session %s was not delivered: no handler registered",
                    self._provider_id, run_key or "<shared>", event.get("session_id") or "?",
                )
                return
            handler({**event, "run_key": run_key})
        return _sink

    def is_available(self) -> bool:
        return bool(find_acp_command(self._provider_id, command=self._custom_command))

    def set_approval_bridge_enabled(self, enabled: bool) -> None:
        with self._active_lock:
            self._approval_bridge_enabled = bool(enabled)
            clients = [self._client, *self._seat_clients.values()]
        for client in clients:
            client.set_approval_bridge_enabled(enabled)

    def resolve_access_policy(self, access_mode: str) -> Dict[str, Any]:
        return resolve_acp_access_policy(
            self._provider_id,
            access_mode,
            approval_bridge_enabled=self._approval_bridge_enabled,
        )

    def connect(
        self,
        *,
        access_mode: str = "read-only",
        cwd: Optional[str] = None,
        timeout: float = 30.0,
    ) -> Dict[str, Any]:
        return self._client.connect(access_mode=access_mode, cwd=cwd, timeout=timeout)

    def _primary_client(self) -> AcpClient:
        if self._client.is_connected():
            return self._client
        with self._active_lock:
            for client in self._seat_clients.values():
                if client.is_connected():
                    return client
        return self._client

    def capabilities(self) -> Dict[str, Any]:
        return self._primary_client().capabilities()

    def available_commands(self, session_id: Optional[str] = None) -> List[Dict[str, Any]]:
        return self._primary_client().available_commands(session_id)

    def seat_commands(self, run_key: str, session_id: str) -> List[Dict[str, Any]]:
        with self._active_lock:
            client = self._seat_clients.get(run_key)
        return client.available_commands(session_id) if client else []

    def health(self) -> Dict[str, Any]:
        cmd = find_acp_command(self._provider_id, command=self._custom_command)
        primary = self._primary_client()
        return {
            "available": bool(cmd),
            "provider_id": self._provider_id,
            "command": cmd,
            "connected": primary.is_connected(),
            "capabilities": primary.capabilities(),
        }

    def _runtime_discovered_models(self) -> List[Dict[str, Any]]:
        with self._active_lock:
            clients = [self._client, *self._seat_clients.values()]
        seen: set[str] = set()
        out: List[Dict[str, Any]] = []
        for client in clients:
            for item in client.discovered_models():
                mid = str(item.get("id") or "").strip()
                if mid and mid not in seen:
                    seen.add(mid)
                    out.append(item)
        return out

    def models_revision(self) -> str:
        ids = [str(m.get("id") or "") for m in self._runtime_discovered_models() if m.get("id")]
        if not ids:
            return "0"
        return hashlib.sha256("\n".join(sorted(ids)).encode("utf-8")).hexdigest()[:10]

    def _discover_opencode_cli_models(self, *, force_refresh: bool = False) -> List[Dict[str, Any]]:
        if self._provider_id != "opencode" or self._custom_command is not None:
            return []
        now = time.monotonic()
        with self._cli_models_lock:
            if not force_refresh and self._cli_models_cache is not None and (now - self._cli_models_ts) < self._cli_models_ttl:
                return [dict(m, efforts=list(m["efforts"])) for m in self._cli_models_cache]
        with self._cli_models_fetch_lock:
            now = time.monotonic()
            with self._cli_models_lock:
                if not force_refresh and self._cli_models_cache is not None and (now - self._cli_models_ts) < self._cli_models_ttl:
                    return [dict(m, efforts=list(m["efforts"])) for m in self._cli_models_cache]
            cmd = find_acp_command("opencode")
            if not cmd:
                return []
            binary = cmd[0]
            if Path(binary).name.lower() not in ("opencode", "opencode.exe"):
                return []
            models: List[Dict[str, Any]] = []
            seen: set[str] = set()
            try:
                proc = run_probe([binary, "models"], driver=self._provider_id, timeout=10, runner=subprocess.run)
                if proc is not None and proc.returncode == 0:
                    ansi_re = re.compile(r"\x1b(?:\[[0-9;?]*[A-Za-z]|\][^\x07\x1b]*(?:\x07|\x1b\\))")
                    line_re = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._:@/-]*$")
                    for raw in (proc.stdout or "").splitlines():
                        clean = ansi_re.sub("", raw).strip()
                        if not clean or not line_re.fullmatch(clean) or clean in seen:
                            continue
                        seen.add(clean)
                        grp, short = clean.split("/", 1)
                        models.append(
                            {
                                "id": clean,
                                "displayName": short or clean,
                                "group": grp,
                                "defaultEffort": "medium",
                                "efforts": ["medium"],
                            }
                        )
            except Exception:
                logger.debug("opencode `models` output could not be parsed", exc_info=True)
            with self._cli_models_lock:
                self._cli_models_cache = [dict(m, efforts=list(m["efforts"])) for m in models]
                self._cli_models_ts = time.monotonic()
                self._cli_models_ttl = 120.0 if models else 20.0
            return models

    def list_models(self, *, force_refresh: bool = False) -> List[Dict[str, Any]]:
        discovered: List[Dict[str, Any]] = []
        seen: set[str] = set()
        for item in self._discover_opencode_cli_models(force_refresh=force_refresh) + self._runtime_discovered_models():
            mid = str(item.get("id") or "").strip()
            if mid and mid not in seen:
                seen.add(mid)
                discovered.append(item)
        if discovered:
            return discovered
        preset = ACP_PROVIDER_PRESETS.get(self._provider_id) or {}
        label = str(preset.get("display_name") or f"ACP ({self._provider_id})")
        return [{"id": self._provider_id, "displayName": label, "defaultEffort": "medium", "efforts": ["medium"]}]

    def run_turn(
        self,
        prompt: str,
        *,
        run_key: str = "",
        workspace_path: str = "",
        session_id: Optional[str] = None,
        strict_resume: bool = False,
        fork_session: bool = False,
        model: Optional[str] = None,
        access_mode: str = "read-only",
        timeout: int = 1800,
        idle_timeout: int = 600,
        max_timeout: Optional[int] = None,
        permission_timeout: Optional[float] = None,
        on_delta: Optional[DeltaCallback] = None,
        on_thinking: Optional[DeltaCallback] = None,
        on_status: Optional[StatusCallback] = None,
        on_session_bound: Optional[Callable[[str, str], None]] = None,
        on_context_delivered: Optional[Callable[[], None]] = None,
        on_permission_request: Optional[PermissionCallback] = None,
        on_commands_updated: Optional[CommandsCallback] = None,
        required_command: str = "",
    ) -> Dict[str, Any]:
        clean_key = str(run_key or "").strip()
        client = self._client
        evicted = None
        if clean_key:
            with self._active_lock:
                if clean_key in self._active_sessions:
                    raise RuntimeError(t("provider.turn_already_active", None, provider="ACP"))
                client = self._seat_clients.get(clean_key)
                if client is None:
                    if len(self._seat_clients) >= 32:
                        idle = next((k for k in self._seat_clients if k not in self._active_sessions), None)
                        if idle is None:
                            raise RuntimeError(t("provider.transports_busy", None, provider="ACP"))
                        evicted = self._seat_clients.pop(idle)
                    client = AcpClient(**self._client_options, approval_bridge_enabled=self._approval_bridge_enabled,
                                       on_continuation=self._continuation_sink(clean_key))
                    self._seat_clients[clean_key] = client
                with client._state_lock:
                    client._startup_cancelled = False
                self._active_sessions[clean_key] = ""
        if evicted:
            evicted.close()

        def _bound(sid: str, transport: str) -> None:
            if clean_key and sid:
                with self._active_lock:
                    self._active_sessions[clean_key] = sid
            if on_session_bound is not None:
                on_session_bound(sid, transport)

        try:
            return client.run_turn(
                prompt,
                workspace_path=workspace_path,
                session_id=session_id,
                strict_resume=strict_resume,
                fork_session=fork_session,
                model=model,
                access_mode=access_mode,
                timeout=timeout,
                idle_timeout=idle_timeout,
                max_timeout=max_timeout,
                permission_timeout=permission_timeout,
                on_delta=on_delta,
                on_thinking=on_thinking,
                on_status=on_status,
                on_session_bound=_bound,
                on_context_delivered=on_context_delivered,
                on_permission_request=on_permission_request,
                on_commands_updated=on_commands_updated,
                required_command=required_command,
            )
        finally:
            if clean_key:
                with self._active_lock:
                    self._active_sessions.pop(clean_key, None)

    def steer_turn(self, text: str, *, run_key: str = "", session_id: str = "") -> Dict[str, Any]:
        if run_key:
            with self._active_lock:
                sid = self._active_sessions.get(run_key)
                client = self._seat_clients.get(run_key)
            if not sid or client is None or (session_id and session_id != sid):
                raise RuntimeError("No active ACP session matching target to steer.")
        else:
            sid, client = session_id, self._client
        return client.steer_session(sid, text)

    def cancel(self, run_key: str) -> bool:
        if not run_key:
            return False
        with self._active_lock:
            matches = [
                (self._seat_clients[k], sid)
                for k, sid in self._active_sessions.items()
                if k in self._seat_clients and (k == run_key or k.startswith(run_key + ":"))
            ]
        if not matches:
            return self._client.cancel_session(run_key)
        outcomes = []
        for client, sid in matches:
            if sid:
                outcomes.append(client.cancel_session(sid))
            else:
                outcomes.append(client.abort_connect())
        return any(outcomes)

    def close(self) -> None:
        with self._active_lock:
            self._active_sessions.clear()
            clients = [self._client, *self._seat_clients.values()]
            self._seat_clients.clear()
        for client in clients:
            client.close()
