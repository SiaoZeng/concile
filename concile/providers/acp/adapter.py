"""ACP v1 client and seat adapter on the shared `JsonRpcConnection` (plan v1.1 task 3F, patterns M4/M5).

`AcpClient` drives one ACP agent process over stdio JSON-RPC 2.0; `AcpAdapter` is the per-instance adapter
that keeps one client per seat (`run_key`) until the SessionPool of task 3J. Every per-agent difference comes
from the client's flavor (`providers.acp.flavors`), refined once by the agent's `initialize` response.

Transport mapping (`providers.transport.rpc_connection`):

* `key_fn` = `sessionId`: the updates, permission requests and elicitations of one session run in order on
  that session's lane, different sessions in parallel; the reader never runs a handler.
* `session/prompt` (and `session/load` / `session/resume`, whose replayed history must be handled before the
  caller continues) are keyed requests: the response is delivered after every earlier frame of the session.
  The prompt's settle hook runs right before the waiter wakes, so it observes the exact boundary between turn
  output and post-settle output (continuation turns).
* `session/request_permission` and `elicitation/create` return `DEFERRED` and are answered from a bridge thread
  (the user may take minutes; the session's lane must keep streaming). Every other server request (`fs/*`,
  `terminal/*`, unknown) is answered `METHOD_NOT_FOUND` from the lane, fail closed and in session order.
* `session/cancel` is a notification (FIFO behind the prompt it cancels).
* One connection per process: a reply can only reach the process that asked, so no "expected process"
  checks are needed. A connection that ends (crash, Stop, timeout, close) is retired once: its lanes are
  drained, open continuations end with `connection_closed`, the next turn spawns a fresh process.
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple

from concile import __version__, jsonrpc
from concile.i18n import current_locale, keyed_error, t
from concile.log import RateLimiter, get_logger
from concile.proc_utils import child_seat_env, popen_group_kwargs, run_probe, terminate_tree
from concile.providers.acp import wire
from concile.providers.acp.flavors import (
    AcpFlavor,
    flavor_for_adapter_id,
    negotiate_steering,
    runtime_flavor,
    split_model_effort,
)
from concile.providers.acp.policy import (
    PermissionDecision,
    bridge_outcome,
    decide_without_bridge,
    elicitation_result_from_response,
    extract_candidate_paths,
    is_path_within_workspace,
    resolve_acp_access_policy,
    tool_call_of,
)
from concile.providers.acp.wire import ACP_PROTOCOL_VERSION
from concile.providers.base import QuietActivity
from concile.providers.drivers import ACP_FLAVORS
from concile.providers.pool import GROUP_ACP, Lease, PoolBinding, SessionBusyError, SessionPool
from concile.providers.transport.rpc_connection import (
    DEFERRED,
    JsonRpcConnection,
    Notification,
    PendingRequest,
    RpcConnectionClosed,
    RpcHandlerError,
    RpcRemoteError,
    ServerRequest,
)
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
from concile.reply_text import bounded_reply

__all__ = [
    "ACP_CLIENT_INFO",
    "ACP_ELICITATION_METHOD",
    "ACP_PROTOCOL_VERSION",
    "ACP_STEERING_METHOD",
    "AcpAdapter",
    "AcpClient",
    "AcpRpcError",
    "CommandsCallback",
    "ContinuationCallback",
    "DeltaCallback",
    "PermissionCallback",
    "StatusCallback",
    "elicitation_result_from_response",
    "find_acp_command",
    "is_path_within_workspace",
    "resolve_acp_access_policy",
]

DeltaCallback = Callable[[str, str], None]
StatusCallback = Callable[[str], None]
PermissionCallback = Callable[[Dict[str, Any]], Dict[str, Any]]
CommandsCallback = Callable[[List[Dict[str, Any]]], None]
ContinuationCallback = Callable[[Dict[str, Any]], None]

logger = get_logger(__name__)
_LOG_LIMITER = RateLimiter(30.0)

ACP_ELICITATION_METHOD = "elicitation/create"
ACP_PERMISSION_METHOD = "session/request_permission"
# opencode's steering extension (advertised as `_meta.steering.supported` in the initialize result).
ACP_STEERING_METHOD = "_session/steering"
ACP_CLIENT_INFO: Dict[str, str] = {"name": "concile", "version": __version__}
# ACP's name for an error object the agent answered a request with.
AcpRpcError = RpcRemoteError

_CLOSE_GRACE = 1.0  # stdin EOF -> SIGTERM -> SIGKILL steps when a connection is retired
_SESSION_TIMEOUT = 25.0
_THINKING_CHARS = 16_000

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
    for candidate in (Path.home() / ".local" / "bin" / name, Path("/opt/homebrew/bin") / name, Path("/usr/local/bin") / name):
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return None


def find_acp_command(provider_id: str, *, command: Optional[List[str]] = None,
                     flavor: Optional[AcpFlavor] = None) -> Optional[List[str]]:
    """Resolve an executable ACP command: the custom `command`, else the flavor's default command."""
    if command:
        parts = [str(part) for part in command if str(part)]
        exe = _find_binary(parts[0]) if parts else None
        return [exe, *parts[1:]] if exe else None
    use = flavor or flavor_for_adapter_id(ACP_FLAVORS, provider_id)
    if not use.command:
        return None
    exe = _find_binary(use.command[0], use.binary_env)
    return [exe, *use.command[1:]] if exe else None


def _session_key(_method: str, params: Any) -> Optional[str]:
    return wire.session_id_of(params) or None


_QUIET_WARNING_S = 300
_QUIET_PROMPT_LIMIT_S = 900


class _PromptSlot:
    """One `session/prompt` of a turn. Only the turn's *active* slot settles the turn (a steering prompt
    replaces the active slot; the steered-away prompt then settles without ending the turn)."""

    __slots__ = ("pending", "sent")

    def __init__(self) -> None:
        self.pending: Optional[PendingRequest] = None
        self.sent = threading.Event()  # set once the frame was enqueued (or failed to be)


class _SnapshotStream:
    """One ordered stream. An unchanged tick costs O(1), even with a long history."""

    def __init__(self, callback: Optional[DeltaCallback], interval: float, name: str) -> None:
        self.callback = callback
        self.interval = interval
        self.name = name
        self.parts: List[str] = []
        self.published = 0
        self.next_at = 0.0

    def publish(self, now: float, *, force: bool = False) -> None:
        if self.callback is None or self.published == len(self.parts) or (not force and now < self.next_at):
            return
        chunk = "".join(self.parts[self.published:])
        self.published = len(self.parts)
        self.next_at = now + self.interval
        try:
            self.callback("".join(self.parts), chunk)
        except Exception:
            if _LOG_LIMITER.allow(f"ACP {self.name} callback failed"):
                logger.debug("ACP %s callback failed", self.name, exc_info=True)


class _AcpTurnTracker:
    """Output, activity and bridge state of one turn (or of one post-settle continuation)."""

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
        self._progress_lock = threading.RLock()
        self._answer = _SnapshotStream(on_delta, 0.1, "on_delta")
        self._reasoning = _SnapshotStream(on_thinking, 0.15, "on_thinking")
        self._quiet = False
        self.on_status = on_status
        self.on_context_delivered = on_context_delivered
        self.on_permission_request = on_permission_request
        self.on_commands_updated = on_commands_updated
        self.tool_calls: List[Dict[str, Any]] = []
        self.permission_events: List[Dict[str, Any]] = []
        self.elicitation_events: List[Dict[str, Any]] = []
        self.latest_plan: Any = None
        self.usage: Dict[str, Any] = {}
        self.stop_reason: str = ""
        self.confirmed_effort: str = ""
        self.error: str = ""
        self.cancelled: bool = False
        self.cancel_event = threading.Event()
        self.delivered_emitted: bool = False
        self.last_activity: float = time.monotonic()
        self.origin: Optional[JsonRpcConnection] = None  # the connection the turn / continuation runs on
        self._slot_lock = threading.Lock()
        self._slot: Optional[_PromptSlot] = None

    def active_slot(self) -> Optional[_PromptSlot]:
        with self._slot_lock:
            return self._slot

    def swap_slot(self, slot: _PromptSlot) -> Optional[_PromptSlot]:
        with self._slot_lock:
            previous, self._slot = self._slot, slot
            return previous

    def restore_slot(self, slot: _PromptSlot, previous: Optional[_PromptSlot]) -> None:
        with self._slot_lock:
            if self._slot is slot and previous is not None:
                self._slot = previous

    def touch(self) -> None:
        with self._progress_lock:
            self.last_activity = time.monotonic()
            self._clear_quiet()

    def _clear_quiet(self) -> None:
        if self._quiet:
            self._quiet = False
            self.status(QuietActivity(""))

    def warn_quiet(self, label: str, last: float, tools: bool) -> None:
        with self._progress_lock:
            # Progress may have arrived since the waiter sampled the deadline.
            if self.last_activity != last or self._quiet:
                return
            self._quiet = True
            since = time.time() - (time.monotonic() - last)
            self.status(QuietActivity(label, since=since, tool=tools))

    def has_active_tools(self) -> bool:
        return any(str(tc.get("status") or "").strip().lower() not in wire.TERMINAL_TOOL_STATUSES for tc in list(self.tool_calls))

    def mark_delivered(self) -> None:
        if self.delivered_emitted:
            return
        self.delivered_emitted = True
        if self.on_context_delivered is not None:
            self.on_context_delivered()

    def append_delta(self, delta: str) -> None:
        if delta:
            with self._progress_lock:
                self._answer.parts.append(delta)
                self._answer.publish(time.monotonic())

    def append_thinking(self, delta: str) -> None:
        if delta:
            with self._progress_lock:
                self._reasoning.parts.append(delta)
                self._reasoning.publish(time.monotonic())

    def flush_callbacks(self, *, final: bool = True) -> None:
        # The existing prompt waiter supplies the trailing tick, including while a
        # tool is silent. No timer can survive a cancelled or superseded turn.
        with self._progress_lock:
            now = time.monotonic()
            self._answer.publish(now, force=final)
            self._reasoning.publish(now, force=final)
            if final:
                self._clear_quiet()

    def status(self, text: str) -> None:
        if self.on_status is None:
            return
        try:
            self.on_status(text)
        except Exception:
            if _LOG_LIMITER.allow("ACP status callback failed"):
                logger.debug("ACP status callback failed", exc_info=True)

    def final_text(self) -> str:
        return "".join(self._answer.parts).strip()

    def final_thinking(self) -> str:
        return "".join(self._reasoning.parts).strip()

    def redacted_reply(self) -> Tuple[Dict[str, Any], str]:
        thinking = self.final_thinking()
        return (bounded_reply(self.final_text()),
                truncate_text(redact_text(thinking), _THINKING_CHARS) if thinking else "")

    def redacted_output(self) -> Tuple[str, str]:
        reply, thinking = self.redacted_reply()
        return reply["response"], thinking


def _apply_usage_update(tracker: _AcpTurnTracker, update: Mapping[str, Any]) -> None:
    """ACP `usage_update`: `used` is the active context occupancy, `size` the context window (spec)."""
    usage_obj = update.get("usage") if isinstance(update.get("usage"), dict) else update
    if not isinstance(usage_obj, dict):
        return
    tracker.usage.update(usage_obj)
    used_val, size_val = usage_obj.get("used"), usage_obj.get("size")
    if isinstance(size_val, (int, float)) and int(size_val) > 0:
        tracker.usage["modelContextWindow"] = int(size_val)
    if type(used_val) in (int, float) and used_val >= 0:
        last_box = dict(tracker.usage["last"]) if isinstance(tracker.usage.get("last"), dict) else {}
        last_box["totalTokens"] = int(used_val)
        tracker.usage["last"] = last_box


def _apply_prompt_usage(tracker: _AcpTurnTracker, raw_u: Mapping[str, Any]) -> None:
    """Usage of a `session/prompt` result, normalized to Concile's snake_case keys (cumulative counts)."""
    tracker.usage.update(raw_u)
    for src_k, dst_k in wire.PROMPT_USAGE_KEYS:
        if isinstance(raw_u.get(src_k), (int, float)):
            tracker.usage[dst_k] = int(raw_u[src_k])
    # Only usage_update.used measures active context. Prompt counters are cumulative.


class AcpClient:
    """One ACP v1 agent process (stdio JSON-RPC 2.0 on `JsonRpcConnection`), thread-safe, many sessions."""

    _model_option = staticmethod(wire.model_option)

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
        on_continuation_activity: Optional[Callable[[], None]] = None,
        flavor: Optional[str] = None,
    ) -> None:
        self._provider_id = (provider_id or "acp").strip().lower()
        self._configured = ACP_FLAVORS[flavor] if flavor else flavor_for_adapter_id(ACP_FLAVORS, self._provider_id)
        self._custom_command = list(command) if command else None
        self._env = dict(env) if env else None
        self._approval_bridge_enabled = bool(approval_bridge_enabled)
        self._permission_timeout = max(0.05, float(permission_timeout))
        self._use_live_permissions = bool(use_live_permissions)
        self._on_commands_updated = on_commands_updated
        self._on_models_updated = on_models_updated
        self._on_continuation = on_continuation
        # Called (never under `_state_lock`) for every update a post-settle continuation receives: the owner keeps
        # the client's pool entry fresh while it works without a lease.
        self._on_continuation_activity = on_continuation_activity

        self._connect_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._conn: Optional[JsonRpcConnection] = None
        self._last_conn: Optional[JsonRpcConnection] = None  # stderr tail of the latest process
        self._spawned_cmd: List[str] = []
        self._spawned_sandbox: bool = False
        self._startup_cancelled: bool = False
        self._turns_by_session: Dict[str, _AcpTurnTracker] = {}
        # Sessions whose last prompt settled cleanly (post-settle flavors only; sid -> its connection) and the
        # continuation turns their late output opened; both guarded by `_state_lock`.
        self._continuable_sessions: Dict[str, JsonRpcConnection] = {}
        self._continuations: Dict[str, _AcpTurnTracker] = {}
        # Sessions whose turn is bound (`on_session_bound`) but whose prompt is not registered yet (model selection
        # runs in between), and the Stops that arrived in that window; both guarded by `_state_lock`.
        self._binding_sessions: set = set()
        self._pending_cancels: set = set()

        # Handshake state (`initialize`), reset with the connection.
        self._flavor: AcpFlavor = self._configured
        self._protocol_version: Optional[int] = None
        self._agent_info: Dict[str, Any] = {}
        self._auth_methods: List[Dict[str, Any]] = []
        self._agent_capabilities: Dict[str, Any] = {}
        self._prompt_capabilities: Dict[str, Any] = {}
        self._session_capabilities: Dict[str, Any] = {}
        self._supports_load_session: bool = False
        self._supports_resume_session: bool = False
        self._supports_fork_session: bool = False
        self._steering: str = ""  # '' | extension | prompt
        self._available_commands: List[Dict[str, Any]] = []
        self._commands_by_session: Dict[str, List[Dict[str, Any]]] = {}
        self._session_settings: Dict[str, Dict[str, Any]] = {}
        self._open_sessions: set = set()
        self._discovered_models: List[Dict[str, Any]] = []
        self._discovered_models_rev: int = 0

    # ------------------------------------------------------------------ state

    @property
    def provider_id(self) -> str:
        return self._provider_id

    @property
    def flavor(self) -> AcpFlavor:
        """The flavor whose runtime hooks apply: the configured one, refined by the agent's `initialize`."""
        with self._state_lock:
            return self._flavor

    @property
    def _proc(self) -> Any:
        """The live agent process (diagnostics: `scripts/live_restart_acp.py`, tests); None when not connected."""
        with self._state_lock:
            conn = self._conn
        return conn.process if conn is not None else None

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
            conn = self._conn
        return conn is not None and conn.is_alive()

    def has_open_continuation(self) -> bool:
        """Whether a post-settle continuation is still receiving output (the pool's `busy` hook: such a client
        works without a lease and must not be idled out, LRU- or budget-evicted)."""
        with self._state_lock:
            return bool(self._continuations)

    def available_commands(self, session_id: Optional[str] = None) -> List[Dict[str, Any]]:
        with self._state_lock:
            commands = self._available_commands if session_id is None else self._commands_by_session.get(session_id, [])
            return [dict(c) for c in commands]

    def capabilities(self) -> Dict[str, Any]:
        connected = self.is_connected()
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
                "supports_mid_turn_steering": bool(self._steering),
                "available_commands": [dict(c) for c in self._available_commands],
                "connected": connected,
            }

    def stderr_tail(self) -> str:
        with self._state_lock:
            conn = self._last_conn
        return conn.stderr_tail()[-2000:] if conn is not None else ""

    def _current_conn(self) -> JsonRpcConnection:
        with self._state_lock:
            conn = self._conn
        if conn is None or conn.closed:
            raise RuntimeError(f"ACP ({self._provider_id}) process is not running.")
        return conn

    # ------------------------------------------------------------------ process lifecycle

    def _build_spawn_command(self, access_mode: str) -> Tuple[List[str], bool]:
        resolved = find_acp_command(self._provider_id, command=self._custom_command, flavor=self._configured)
        if not resolved:
            raise RuntimeError(f"ACP command for provider `{self._provider_id}` not found on PATH.")
        norm = (access_mode or "read-only").strip().lower()
        sandbox_flag = self._configured.sandbox_flag
        wants_sandbox = bool(sandbox_flag) and not self._use_live_permissions and norm in ("read-only", "workspace-edit")
        cmd = list(resolved)
        if wants_sandbox and sandbox_flag not in cmd:
            cmd.append(sandbox_flag)
        return cmd, wants_sandbox

    def _spawn(self, cmd: List[str], *, wants_sandbox: bool, cwd: Optional[str] = None) -> JsonRpcConnection:
        proc = subprocess.Popen(
            cmd,
            cwd=cwd if cwd and Path(cwd).is_dir() else None,
            env=child_seat_env(self._provider_id, self._env),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            **popen_group_kwargs(),
        )
        conn = JsonRpcConnection(proc, name=f"ACP ({self._provider_id})", key_fn=_session_key, close_grace=_CLOSE_GRACE)
        conn.on_notification("session/update", lambda note: self._on_session_update(conn, note))
        conn.on_request(ACP_PERMISSION_METHOD, self._on_permission_request)
        conn.on_request(ACP_ELICITATION_METHOD, self._on_elicitation_request)
        conn.on_request(None, self._on_unsupported_request)
        conn.on_close(lambda error: self._on_connection_closed(conn, error))
        with self._state_lock:
            self._conn = self._last_conn = conn
            self._spawned_cmd = list(cmd)
            self._spawned_sandbox = wants_sandbox
        return conn.start()

    def _reset_handshake_locked(self) -> None:
        self._protocol_version = None
        self._flavor = self._configured
        self._steering = ""
        self._available_commands = []
        self._commands_by_session.clear()
        self._session_settings.clear()
        self._open_sessions.clear()
        self._spawned_cmd = []
        self._spawned_sandbox = False

    def _retire(self, conn: JsonRpcConnection, message: str) -> None:
        """End `conn` exactly once for the client: detach it, drain its lanes (output read before the end still
        reaches its turns and continuations), reap the process, then fail its unfinished turns and close the
        continuations it carried (`connection_closed`). State of a newer connection is left alone."""
        with self._state_lock:
            if self._conn is conn:
                self._conn = None
        conn.close(grace=_CLOSE_GRACE)
        finished = []
        with self._state_lock:
            if self._conn is None:  # the handshake (runtime flavor) applied while the lanes drained
                self._reset_handshake_locked()
            for sid in [sid for sid, owner in self._continuable_sessions.items() if owner is conn]:
                del self._continuable_sessions[sid]
            for sid in [sid for sid, cont in self._continuations.items() if cont.origin is conn]:
                finished.append(self._continuations.pop(sid))
            for tracker in self._turns_by_session.values():
                if tracker.origin is conn:
                    tracker.cancel_event.set()
                    if not tracker.error and not tracker.cancelled:
                        tracker.error = message
        for cont in finished:
            self._deliver_continuation(cont, "connection_closed")

    def _on_connection_closed(self, conn: JsonRpcConnection, error: RpcConnectionClosed) -> None:
        """Close callback (reader thread): a process that ended on its own is retired off the reader."""
        with self._state_lock:
            current = self._conn is conn
        if current:
            threading.Thread(target=self._retire, args=(conn, redact_text(str(error))), daemon=True,
                             name=f"concile-acp-retire-{self._provider_id}").start()

    def _teardown(self) -> None:
        with self._state_lock:
            conn = self._conn
        if conn is not None:
            self._retire(conn, f"ACP ({self._provider_id}) connection closed")

    def close(self) -> None:
        with self._connect_lock:
            self._teardown()

    def abort_connect(self) -> bool:
        """Interrupt an in-flight startup (`initialize` / `session/new`) without blocking on `_connect_lock`."""
        with self._state_lock:
            self._startup_cancelled = True
        self._teardown()
        return True

    def _initialize_params(self) -> Dict[str, Any]:
        client_caps: Dict[str, Any] = {"fs": {"readTextFile": False, "writeTextFile": False}, "terminal": False}
        if self._configured.elicitation:
            client_caps["elicitation"] = {"form": {}}  # bridged to `user_input` interactions
        return {"protocolVersion": ACP_PROTOCOL_VERSION, "clientCapabilities": client_caps, "clientInfo": dict(ACP_CLIENT_INFO)}

    def connect(self, *, access_mode: str = "read-only", cwd: Optional[str] = None, timeout: float = 30.0) -> Dict[str, Any]:
        """Connect to the agent (restarting when the sandbox mode or command changed) and run `initialize`."""
        with self._connect_lock:
            cmd, wants_sandbox = self._build_spawn_command(access_mode)
            with self._state_lock:
                conn = self._conn
                ready = (conn is not None and conn.is_alive() and self._protocol_version is not None
                         and self._spawned_sandbox == wants_sandbox and self._spawned_cmd == cmd)
            if ready:
                return self.capabilities()
            if conn is not None:
                self._teardown()
            conn = self._spawn(cmd, wants_sandbox=wants_sandbox, cwd=cwd)
            try:
                # Stop can arrive while Popen is running, before abort_connect can see a connection.
                # Once published, a later Stop tears it down and interrupts the request directly.
                with self._state_lock:
                    if self._startup_cancelled:
                        raise TurnCancelledError(t("provider.cancelled", current_locale(), provider=f"ACP ({self._provider_id})"))
                res = conn.request("initialize", self._initialize_params(), timeout=max(0.1, float(timeout)))
                self._apply_initialize_result(res if isinstance(res, dict) else {})
                return self.capabilities()
            except Exception:
                self._teardown()
                raise

    def _apply_initialize_result(self, res: Dict[str, Any]) -> None:
        raw_ver = res.get("protocolVersion") if "protocolVersion" in res else res.get("protocol_version")
        if type(raw_ver) is not int or raw_ver != ACP_PROTOCOL_VERSION:
            raise ValueError(f"Unsupported ACP protocol version {raw_ver!r}; expected {ACP_PROTOCOL_VERSION}.")
        agent_info = wire.either(res, "agentInfo", "agent_info", dict)
        agent_caps = wire.either(res, "agentCapabilities", "agent_capabilities", dict)
        session_caps = wire.either(agent_caps, "sessionCapabilities", "session_capabilities", dict)
        flavor = runtime_flavor(ACP_FLAVORS, self._configured, agent_info)
        with self._state_lock:
            self._protocol_version = raw_ver
            self._flavor = flavor
            self._agent_info = dict(agent_info)
            self._auth_methods = list(wire.either(res, "authMethods", "auth_methods", list))
            self._agent_capabilities = dict(agent_caps)
            self._prompt_capabilities = dict(wire.either(agent_caps, "promptCapabilities", "prompt_capabilities", dict))
            self._session_capabilities = dict(session_caps)
            self._supports_load_session = wire.cap_enabled(agent_caps, "loadSession", "load_session") or wire.cap_enabled(session_caps, "load")
            self._supports_resume_session = wire.cap_enabled(session_caps, "resume")
            self._supports_fork_session = wire.cap_enabled(session_caps, "fork")
            self._steering = negotiate_steering(flavor, res, agent_caps)
            self._available_commands = []
            self._commands_by_session.clear()
        if flavor is not self._configured:
            logger.debug("ACP (%s) agent %r runs with the %s flavor hooks", self._provider_id,
                         str(agent_info.get("name") or "")[:80], flavor.name)

    def _request(self, method: str, params: Dict[str, Any], *, timeout: float = 30.0, key: Optional[str] = None) -> Dict[str, Any]:
        """Request on the live connection (`AcpRpcError` for an agent error, `TimeoutError`, `RuntimeError`)."""
        res = self._current_conn().request(method, params, timeout=max(0.1, float(timeout)), key=key)
        return res if isinstance(res, dict) else {"value": res}

    def _send_notification(self, method: str, params: Dict[str, Any]) -> None:
        self._current_conn().notify(method, params)

    # ------------------------------------------------------------------ inbound (session lanes)

    def _on_session_update(self, conn: JsonRpcConnection, note: Notification) -> None:
        self._handle_session_update(note.params if isinstance(note.params, dict) else {}, conn)

    def _on_unsupported_request(self, req: ServerRequest) -> Any:
        # Fail closed for disabled client capabilities (fs/*, terminal/*, unknown), in session order.
        raise RpcHandlerError(jsonrpc.METHOD_NOT_FOUND, f"Client method not supported/enabled: {req.method}")

    def _find_tracker(self, session_id: str) -> Optional[_AcpTurnTracker]:
        with self._state_lock:
            tracker = self._turns_by_session.get(session_id) if session_id else None
            if not session_id and len(self._turns_by_session) == 1:
                tracker = next(iter(self._turns_by_session.values()))
            return tracker

    def _handle_session_update(self, params: Dict[str, Any], conn: Optional[JsonRpcConnection] = None) -> None:
        sid = wire.session_id_of(params)
        update = params["update"] if isinstance(params.get("update"), dict) else params
        utype = wire.update_type(update)
        utype_norm = utype.lower()
        if utype_norm in wire.COMMANDS_UPDATES:
            # Dynamic command discovery can arrive right after session/new or during a turn.
            if sid:
                self._commands_updated(sid, wire.commands_of_update(update))
            return
        tracker = self._find_tracker(sid)
        if tracker is None:
            self._handle_settled_session_update(sid, utype, utype_norm, update, conn)
            return
        if sid and tracker.session_id and sid != tracker.session_id:
            return
        if utype_norm in wire.OUTPUT_UPDATES and (
                utype_norm not in wire.MESSAGE_CHUNK_UPDATES | wire.THOUGHT_CHUNK_UPDATES or wire.chunk_text(update)):
            tracker.touch()
            tracker.mark_delivered()
        self._apply_turn_update(tracker, utype_norm, update)

    def _commands_updated(self, sid: str, commands: List[Dict[str, Any]]) -> None:
        with self._state_lock:
            self._commands_by_session[sid] = list(commands)
            self._available_commands = list(commands)
        tracker = self._find_tracker(sid)
        callbacks = [self._on_commands_updated]
        if tracker is not None:
            callbacks.insert(0, tracker.on_commands_updated)
        for callback in callbacks:
            if callback is None:
                continue
            try:
                callback([dict(c) for c in commands])
            except Exception:
                if _LOG_LIMITER.allow("ACP commands-updated callback failed"):
                    logger.debug("ACP commands-updated callback failed", exc_info=True)

    def _handle_settled_session_update(self, sid: str, utype: str, utype_norm: str, update: Dict[str, Any],
                                       conn: Optional[JsonRpcConnection]) -> None:
        """Route an update that arrived while no prompt is active on its session (P1-8).

        For post-settle flavors whose last prompt on `sid` settled cleanly, output opens (or extends) a
        continuation turn. It ends on the flavor's reply-end signal (`usage_update`), when a new prompt
        supersedes it, or when the connection closes, and is then delivered through `on_continuation`.
        Everything else is dropped, but logged.
        """
        finished: Optional[_AcpTurnTracker] = None
        with self._state_lock:
            flavor = self._flavor
            cont = self._continuations.get(sid) if sid else None
            if (cont is None and sid and flavor.post_settle_continuation and conn is not None
                    and self._continuable_sessions.get(sid) is conn and wire.update_opens_continuation(utype_norm, update)):
                cont = _AcpTurnTracker(sid, access_mode="read-only", workspace_path="", permission_timeout=self._permission_timeout,
                                       on_delta=None, on_thinking=None, on_status=None, on_context_delivered=None,
                                       on_permission_request=None, on_commands_updated=None)
                cont.origin = conn
                self._continuations[sid] = cont
                logger.debug("ACP (%s) continuation turn opened on session %s by %s", self._provider_id, sid, utype)
            if cont is not None:
                # Continuation trackers have no callbacks: applying under the lock keeps a concurrent supersede
                # from delivering a half-applied update.
                cont.touch()
                self._apply_turn_update(cont, utype_norm, update)
                if utype_norm in flavor.reply_end_updates and self._continuations.get(sid) is cont:
                    finished = self._continuations.pop(sid)
        if cont is None:
            logger.debug("ACP (%s) dropped session/update %r for session %s without an active turn",
                         self._provider_id, utype or "?", sid or "?")
            return
        self._continuation_activity()
        if finished is not None:
            self._deliver_continuation(finished, "usage_update")

    def _continuation_activity(self) -> None:
        """Report continuation output to the owner (`on_continuation_activity`; never under `_state_lock`)."""
        callback = self._on_continuation_activity
        if callback is None:
            return
        try:
            callback()
        except Exception:
            if _LOG_LIMITER.allow("ACP continuation activity callback failed"):
                logger.warning("ACP (%s) continuation activity callback failed", self._provider_id, exc_info=True)

    def _deliver_continuation(self, cont: _AcpTurnTracker, reason: str) -> None:
        """Hand a finished continuation turn to `on_continuation` (never under `_state_lock`)."""
        response, thinking = cont.redacted_output()
        event = {
            "provider": self._provider_id,
            "transport": f"acp_stdio:{self._provider_id}",
            "session_id": cont.session_id,
            "response": response,
            "thinking": thinking,
            "tool_calls": list(cont.tool_calls),
            "plan": cont.latest_plan,
            "usage": dict(cont.usage),
            "end_reason": reason,
        }
        handler = self._on_continuation
        if handler is None:
            logger.warning("ACP (%s) continuation on session %s ended (%s) but no continuation handler is registered; "
                           "%d chars of agent output were not delivered", self._provider_id, cont.session_id, reason,
                           len(cont.final_text()))
            return
        try:
            handler(event)
        except Exception:
            logger.warning("ACP (%s) continuation handler failed for session %s", self._provider_id, cont.session_id,
                           exc_info=True)

    def _apply_turn_update(self, tracker: _AcpTurnTracker, utype_norm: str, update: Dict[str, Any]) -> None:
        if utype_norm in wire.MESSAGE_CHUNK_UPDATES:
            tracker.append_delta(wire.chunk_text(update))
        elif utype_norm in wire.THOUGHT_CHUNK_UPDATES:
            tracker.append_thinking(wire.chunk_text(update))
        elif utype_norm in wire.TOOL_CALL_UPDATES:
            entry = {"tool_call_id": str(update.get("toolCallId") or update.get("tool_call_id") or ""),
                     "title": redact_text(str(update.get("title") or "")), "kind": str(update.get("kind") or ""),
                     "status": str(update.get("status") or "pending")}
            tracker.tool_calls.append(entry)
            tracker.status(f"{self._provider_id}: {entry['title'] or entry['kind'] or 'tool'}")
        elif utype_norm in wire.TOOL_CALL_PROGRESS_UPDATES:
            self._apply_tool_progress(tracker, update)
        elif utype_norm == wire.PLAN_UPDATE:
            entries = update.get("entries") if "entries" in update else update.get("plan")
            tracker.latest_plan = entries
            tracker.status(f"{self._provider_id}: plan updated ({len(entries) if isinstance(entries, list) else 0} steps)")
        elif utype_norm in wire.USAGE_UPDATES:
            _apply_usage_update(tracker, update)

    def _apply_tool_progress(self, tracker: _AcpTurnTracker, update: Dict[str, Any]) -> None:
        tc_id = str(update.get("toolCallId") or update.get("tool_call_id") or "")
        status = str(update.get("status") or "")
        title = redact_text(str(update.get("title") or ""))
        matched = next((tc for tc in reversed(tracker.tool_calls) if tc_id and tc.get("tool_call_id") == tc_id), None)
        if matched is not None:
            if status:
                matched["status"] = status
            if title:
                matched["title"] = title
        else:
            tracker.tool_calls.append({"tool_call_id": tc_id, "title": title, "kind": str(update.get("kind") or ""),
                                       "status": status or "updated"})
        if title or status:
            tracker.status(f"{self._provider_id}: {f'{title} ({status})' if title and status else (title or status)}")

    # ------------------------------------------------------------------ interaction bridge (bridge threads)

    def _on_permission_request(self, req: ServerRequest) -> Any:
        threading.Thread(target=self._handle_permission_request, args=(req,), daemon=True,
                         name=f"concile-acp-perm-{self._provider_id}").start()
        return DEFERRED

    def _on_elicitation_request(self, req: ServerRequest) -> Any:
        threading.Thread(target=self._handle_elicitation_request, args=(req,), daemon=True,
                         name=f"concile-acp-elicit-{self._provider_id}").start()
        return DEFERRED

    def _answer(self, req: ServerRequest, result: Dict[str, Any]) -> None:
        if not req.respond(result):
            logger.debug("ACP (%s) answer to %s could not be written (connection closed)", self._provider_id, req.method)

    def _touch_bridge_tracker(self, tracker: Optional[_AcpTurnTracker]) -> None:
        """A server request proves the prompt reached the agent: refresh idleness and mark it delivered."""
        if tracker is None:
            return
        tracker.touch()
        try:
            tracker.mark_delivered()
        except Exception:
            # `on_context_delivered` is the caller's callback; its failure must not leave the request unanswered.
            logger.warning("ACP (%s) context-delivered callback failed", self._provider_id, exc_info=True)

    def _handle_permission_request(self, req: ServerRequest) -> None:
        """`session/request_permission`, fail closed (`policy.decide_without_bridge`, then the bridge)."""
        params = req.params if isinstance(req.params, dict) else {}
        sid = wire.session_id_of(params)
        tracker = self._find_tracker(sid)
        with self._state_lock:
            bridge_enabled = self._approval_bridge_enabled
            answerable = self._flavor.answerable_permission_kinds
        tool_call = tool_call_of(params)
        options = params.get("options") if isinstance(params.get("options"), list) else []
        access_mode = (tracker.access_mode if tracker is not None else "read-only").strip().lower()
        workspace_path = tracker.workspace_path if tracker is not None else ""
        self._touch_bridge_tracker(tracker)

        def finish(decision: PermissionDecision) -> None:
            if tracker is not None:
                tracker.permission_events.append({
                    "request_id": str(req.id), "kind": str(tool_call.get("kind") or ""),
                    "title": redact_text(str(tool_call.get("title") or "")), "status": decision.status,
                    "reason": decision.reason, "option_id": decision.option_id})
            self._answer(req, {"outcome": dict(decision.outcome)})

        cb = tracker.on_permission_request if tracker is not None else None
        early = decide_without_bridge(params, access_mode=access_mode, workspace_path=workspace_path,
                                      live_permissions=self._use_live_permissions, bridge_enabled=bridge_enabled,
                                      has_callback=cb is not None)
        if early is not None:
            finish(early)
            return
        assert tracker is not None and cb is not None  # decide_without_bridge denies without a callback
        req_info: Dict[str, Any] = {
            "provider": self._provider_id, "provider_request_id": str(req.id), "method": ACP_PERMISSION_METHOD,
            "kind": "approval", "session_id": sid or tracker.session_id, "thread_id": sid or tracker.session_id,
            "turn_id": "", "access_mode": access_mode, "workspace_path": workspace_path, "tool_call": dict(tool_call),
            "paths": extract_candidate_paths(params), "options": list(options), "params": dict(params),
            "allowed_decisions": ["approve", "deny", "cancel"],
        }
        status, resp = self._await_bridge_callback(tracker, cb, req_info, name="perm")
        if status != "ok":
            finish(PermissionDecision({"outcome": "cancelled"}, "cancelled", status))
        elif not self._bridge_still_current(tracker):
            self._answer(req, {"outcome": {"outcome": "cancelled"}})
        else:
            tracker.touch()
            finish(bridge_outcome(options, resp, answerable))

    def _await_bridge_callback(self, tracker: Optional[_AcpTurnTracker], cb: Callable[[Dict[str, Any]], Any],
                               req_info: Dict[str, Any], *, name: str) -> Tuple[str, Dict[str, Any]]:
        """Run an interaction-bridge callback off the lane, guarded by turn cancel and timeout.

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

        threading.Thread(target=_invoke_cb, daemon=True, name=f"concile-acp-{name}-cb-{self._provider_id}").start()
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
        with self._state_lock:
            bridge_enabled = self._approval_bridge_enabled
        return not (tracker is None or self._find_tracker(tracker.session_id) is not tracker or tracker.cancelled
                    or tracker.cancel_event.is_set() or not bridge_enabled)

    def _handle_elicitation_request(self, req: ServerRequest) -> None:
        """Bridge `elicitation/create` (form mode) to a Concile `user_input` interaction.

        Fail closed: unsupported modes/schemas, a flavor without elicitation, a disabled bridge or a request
        outside an active turn are answered `decline`; Stop, expiry and bridge errors `cancel`.
        """
        params = req.params if isinstance(req.params, dict) else {}
        sid = wire.session_id_of(params)
        tracker = self._find_tracker(sid)
        with self._state_lock:
            bridge_enabled = self._approval_bridge_enabled
            supported = self._flavor.elicitation
        mode = str(params.get("mode") or "").strip()
        schema = params.get("requestedSchema")

        def finish(result: Dict[str, Any], reason: str) -> None:
            if tracker is not None:
                tracker.elicitation_events.append({"request_id": str(req.id), "mode": mode,
                                                   "action": str(result.get("action") or ""), "reason": reason})
            self._answer(req, result)

        self._touch_bridge_tracker(tracker)
        if not supported:
            finish({"action": "decline"}, "unsupported_by_flavor")
            return
        if mode != "form" or not isinstance(schema, dict) or not isinstance(schema.get("properties", {}), dict):
            finish({"action": "decline"}, "unsupported_mode" if mode != "form" else "invalid_schema")
            return
        cb = tracker.on_permission_request if tracker is not None else None
        if not bridge_enabled or cb is None or tracker is None:
            logger.debug("ACP (%s) elicitation %s declined: no interactive bridge for session %s",
                         self._provider_id, req.id, sid or "?")
            finish({"action": "decline"}, "approval_bridge_disabled")
            return
        req_info: Dict[str, Any] = {
            "provider": self._provider_id, "provider_request_id": str(req.id), "method": ACP_ELICITATION_METHOD,
            "kind": "user_input", "session_id": sid or tracker.session_id, "thread_id": sid or tracker.session_id,
            "turn_id": "", "params": dict(params), "allowed_decisions": ["submit", "decline", "cancel"],
        }
        status, resp = self._await_bridge_callback(tracker, cb, req_info, name="elicit")
        if status != "ok":
            finish({"action": "cancel"}, status)
        elif not self._bridge_still_current(tracker):
            finish({"action": "cancel"}, "turn_not_active")
        else:
            tracker.touch()
            finish(elicitation_result_from_response(resp), str(resp.get("decision") or ""))

    # ------------------------------------------------------------------ sessions

    def _remember_session(self, sid: str, settings: Dict[str, Any]) -> None:
        with self._state_lock:
            self._open_sessions.add(sid)
            if isinstance(settings, dict):
                self._session_settings[sid] = dict(settings)

    def _new_session(self, base_params: Dict[str, Any], *, recreated: bool) -> Tuple[str, bool, Dict[str, Any]]:
        res = self._request("session/new", base_params, timeout=_SESSION_TIMEOUT)
        sid = str(res.get("sessionId") or res.get("session_id") or "").strip()
        if not sid:
            raise RuntimeError("ACP `session/new` returned no sessionId")
        self._remember_session(sid, res)
        return sid, recreated, res

    def _session_lost(self, exc: RpcRemoteError, want_sid: str) -> Optional[SessionResumeError]:
        if is_session_not_found_error(exc.rpc_message, expected_session_id=want_sid) or exc.code == -32002:
            return SessionResumeError(t("error.session_not_found", None, provider=f"ACP ({self._provider_id})",
                                        id=want_sid, detail=redact_text(str(exc.rpc_message))))
        return None

    def _fork_session(self, base_params: Dict[str, Any], want_sid: str) -> Tuple[str, bool, Dict[str, Any]]:
        # A failed side question is not a lost parent. Never trigger ordinary resume recovery for it.
        try:
            res = self._request("session/fork", {**base_params, "sessionId": want_sid}, timeout=_SESSION_TIMEOUT)
        except RpcRemoteError as exc:
            raise RuntimeError(t("session.fork_unconfirmed", None)) from exc
        new_sid = str(res.get("sessionId") or res.get("session_id") or "").strip()
        with self._state_lock:
            if not new_sid or new_sid == want_sid or new_sid in self._open_sessions:
                raise RuntimeError(t("session.fork_unconfirmed", None))
        self._remember_session(new_sid, res)
        return new_sid, False, res

    def _resume_session(self, base_params: Dict[str, Any], want_sid: str, methods: List[str], *,
                        strict_resume: bool) -> Tuple[str, bool, Dict[str, Any]]:
        """`session/resume` / `session/load` in the flavor's order; a method-not-found falls through to
        the next one and finally to `session/new` (unless `strict_resume`)."""
        for idx, method_name in enumerate(methods):
            try:
                # Keyed: a `session/load` replays the history as updates, which must be handled first.
                res = self._request(method_name, {**base_params, "sessionId": want_sid}, timeout=_SESSION_TIMEOUT, key=want_sid)
            except RpcRemoteError as exc:
                lost = self._session_lost(exc, want_sid)
                if lost is not None:
                    raise lost from exc
                if exc.code != jsonrpc.METHOD_NOT_FOUND:
                    raise
                if idx + 1 < len(methods):
                    continue
                if strict_resume:
                    raise SessionResumeError(
                        f"ACP provider `{self._provider_id}` returned method-not-found for `{method_name}`.") from exc
                return self._new_session(base_params, recreated=True)
            bound_sid = str(res.get("sessionId") or res.get("session_id") or want_sid).strip()
            if strict_resume and bound_sid != want_sid:
                raise SessionResumeError(f"ACP `{method_name}` returned an unexpected session id.")
            self._remember_session(bound_sid, res)
            return bound_sid, False, res
        raise AssertionError("unreachable: _resume_session needs at least one method")

    def _open_or_resume_session(self, *, cwd: str, session_id: Optional[str], strict_resume: bool,
                                fork_session: bool) -> Tuple[str, bool, Dict[str, Any]]:
        """Open (`session/new`), resume/load or fork the session; returns `(sid, recreated, settings)`."""
        want_sid = (session_id or "").strip()
        base_params: Dict[str, Any] = {"cwd": cwd, "mcpServers": []}
        if not want_sid:
            if fork_session:
                raise RuntimeError(t("session.fork_unconfirmed", None))
            if strict_resume:
                raise SessionResumeError("Strict ACP resume requires a session id.")
            return self._new_session(base_params, recreated=False)
        with self._state_lock:
            if not fork_session and want_sid in self._open_sessions:
                return want_sid, False, dict(self._session_settings.get(want_sid) or {"sessionId": want_sid})
            advertised = {"session/load": self._supports_load_session, "session/resume": self._supports_resume_session}
            can_fork = self._supports_fork_session
            order = self._flavor.resume_methods
        if fork_session:
            if not can_fork:
                raise RuntimeError(t("session.fork_unconfirmed", None))
            return self._fork_session(base_params, want_sid)
        methods = [m for m in order if advertised[m]]
        if methods:
            return self._resume_session(base_params, want_sid, methods, strict_resume=strict_resume)
        if strict_resume:
            raise SessionResumeError(f"ACP provider `{self._provider_id}` does not advertise `loadSession` or `session/resume`.")
        return self._new_session(base_params, recreated=True)

    def _record_discovered_models(self, settings: Dict[str, Any]) -> None:
        discovered = wire.session_models(settings)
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

    def _merge_settings(self, sid: str, settings: Dict[str, Any], update: Dict[str, Any]) -> Dict[str, Any]:
        with self._state_lock:
            merged = dict(self._session_settings.get(sid) or settings)
            merged.update(update)
            self._session_settings[sid] = merged
        return merged

    def _select_model(self, sid: str, settings: Dict[str, Any], requested: Optional[str], *,
                      effort: Optional[str] = None, tracker: Optional[_AcpTurnTracker] = None) -> str:
        """Select the requested model (`session/set_config_option`, else `session/set_model`) and thought level.

        The catalog's default-model selector is the provider id itself; a model the agent does not confirm
        raises before the prompt is sent.
        """
        option_id, current = self._model_option(settings)
        flavor = self.flavor
        raw_desired = desired = (requested or "").strip()
        eff_req = str(effort or "").strip().lower()
        eff_req = "xhigh" if eff_req == "max" else eff_req
        tl_id, tl_cur, tl_allowed = wire.thought_level_option(settings)
        if tl_id and desired:
            # The agent separates the model family from its `thought_level` (Antigravity: `gemini-4-neon` + `xhigh`).
            base_model, inferred_effort = split_model_effort(flavor, desired, eff_req or None)
            desired = base_model or desired
            eff_req = eff_req or inferred_effort
        selected_model = current
        if desired and desired not in (current, self._provider_id, "acp"):
            if option_id:
                updated = self._request("session/set_config_option", {"sessionId": sid, "configId": option_id, "value": desired},
                                        timeout=30.0)
                _, selected = self._model_option(updated)
                if selected != desired and split_model_effort(flavor, raw_desired, None)[0] != selected:
                    raise RuntimeError("ACP provider did not confirm the selected model.")
                selected_model = selected or desired
                settings = self._merge_settings(sid, settings, updated)
                tl_id, tl_cur, tl_allowed = wire.thought_level_option(settings)
            else:
                # Older ACP servers acknowledge session/set_model with an empty result.
                self._request("session/set_model", {"sessionId": sid, "modelId": desired}, timeout=30.0)
                selected_model = desired
                with self._state_lock:
                    merged = dict(self._session_settings.get(sid) or settings)
                    merged["models"] = {**(merged["models"] if isinstance(merged.get("models"), dict) else {}),
                                        "currentModelId": desired}
                    self._session_settings[sid] = merged
        if tl_id and eff_req and eff_req != tl_cur and (not tl_allowed or eff_req in tl_allowed):
            try:
                updated = self._request("session/set_config_option",
                                        {"sessionId": sid, "configId": tl_id, "value": eff_req}, timeout=20.0)
                self._merge_settings(sid, settings, updated)
                # A successful RPC alone does not acknowledge the value, nor does our cached selection.
                _, tl_cur, _ = wire.thought_level_option(updated)
            except Exception:
                tl_cur = ""
                logger.debug("ACP thought_level selection failed; current level unknown", exc_info=True)
        if tracker is not None:
            tracker.confirmed_effort = tl_cur
        return selected_model or desired

    # ------------------------------------------------------------------ control

    def cancel_session(self, session_id: str, *, terminate_grace: float = 1.5) -> bool:
        """Send `session/cancel` for the session's running turn; terminate a process that keeps hanging."""
        clean_sid = str(session_id or "").strip()
        if not clean_sid:
            return False
        with self._state_lock:
            tracker = self._turns_by_session.get(clean_sid)
            conn = self._conn
            if tracker is None:
                if clean_sid not in self._binding_sessions:
                    return False
                # Bound, prompt not registered yet (model selection): `_register_turn` refuses to send it.
                self._pending_cancels.add(clean_sid)
                return True
            tracker.cancelled = True
            tracker.cancel_event.set()
        grace = max(0.2, float(terminate_grace))
        try:
            self._send_notification("session/cancel", {"sessionId": clean_sid})
            slot = tracker.active_slot()
            if slot and slot.pending:
                logger.info("ACP cancel queued trace=%d received=%s", slot.pending.trace_id, slot.pending.response_received)
        except Exception:
            logger.debug("ACP session/cancel notification failed", exc_info=True)
            if conn is not None and conn.is_alive():
                terminate_tree(conn.process, grace=grace)
            return True

        def _reap_if_hung() -> None:
            deadline = time.monotonic() + grace
            while time.monotonic() < deadline:
                with self._state_lock:
                    if self._turns_by_session.get(clean_sid) is not tracker:
                        return
                time.sleep(0.05)
            with self._state_lock:
                still_active = self._turns_by_session.get(clean_sid) is tracker
                cur = self._conn
            if still_active and cur is not None and cur.is_alive():
                terminate_tree(cur.process, grace=1.0, wait=False)

        threading.Thread(target=_reap_if_hung, daemon=True, name=f"concile-acp-cancel-{self._provider_id}").start()
        return True

    def steer_session(self, session_id: str, text: str) -> Dict[str, Any]:
        """Steer the running turn; only when the agent negotiated steering in `initialize`.

        - `extension` (opencode `_meta.steering.supported`): the `_session/steering` request, NOT a second
          `session/prompt` (opencode rejects one while a prompt is active). The agent answers
          `{"outcome": "injected"}`, or `{"outcome": "promptRequired", "reason": "noRunningTurn"}` when the turn
          already ended; anything but `injected` raises, so no steer is reported that the agent never read.
        - `prompt` (Antigravity ACP >= 1.5.0, `steersWithPrompt`): a fresh `session/prompt` that becomes the
          turn's active prompt; the running prompt settles at once (`end_turn`) while the agent carries on
          under the new prompt without killing background commands or subagents.
        """
        clean_sid = str(session_id or "").strip()
        with self._state_lock:
            steering = self._steering
            tracker = self._turns_by_session.get(clean_sid)
            post_settle = self._flavor.post_settle_continuation
        if not steering:
            raise RuntimeError(f"ACP provider `{self._provider_id}` does not support mid-turn steering "
                               "(`_meta.steering.supported` is False).")
        if not self.is_connected():
            raise RuntimeError(f"ACP provider `{self._provider_id}` is not connected.")
        if not clean_sid:
            raise ValueError("session_id is required for ACP steering.")
        if tracker is None and (steering == "prompt" or post_settle):
            # A steering prompt only belongs to a running turn: sent after settlement it would be a detached new
            # prompt whose reply no turn owns (and, for post-settle flavors, would read as a continuation).
            raise RuntimeError(f"No active ACP ({self._provider_id}) turn on session `{clean_sid}` to steer.")
        if steering == "prompt" and tracker is not None:
            self._send_prompt(clean_sid, tracker, text)
            tracker.touch()
            # send_request enqueues a frame. The active prompt may be cancelled before a remote reply.
            return {"ok": True, "session_id": clean_sid, "steered": True, "steering_evidence": "queued"}
        res = self._request(ACP_STEERING_METHOD, {"sessionId": clean_sid, "prompt": [{"type": "text", "text": redact_text(text)}]},
                            timeout=20.0)
        outcome = str(res.get("outcome") or "")
        if outcome != "injected":
            reason = str(res.get("reason") or "")
            raise RuntimeError(f"ACP provider `{self._provider_id}` did not inject the steering message "
                               f"(outcome={outcome or '?'}{', reason=' + reason if reason else ''}); the turn is no longer running.")
        return {"ok": True, "session_id": clean_sid, "outcome": outcome, "result": res}

    # ------------------------------------------------------------------ turns

    def _send_prompt(self, sid: str, tracker: _AcpTurnTracker, text: str) -> None:
        """Make a new `session/prompt` the turn's active prompt, then write it (keyed to the session).

        The slot is active before the frame is written, so the settle hook can never see a response for a
        prompt it does not know; if writing fails the previous prompt becomes active again.
        """
        slot = _PromptSlot()
        with self._state_lock:
            if self._turns_by_session.get(sid) is not tracker:
                raise RuntimeError(f"ACP ({self._provider_id}) turn on session `{sid}` settled before it could be steered.")
            previous = tracker.swap_slot(slot)
            conn = self._conn
        try:
            if conn is None:
                raise RuntimeError(f"ACP ({self._provider_id}) process is not running.")
            slot.pending = conn.send_request("session/prompt", {"sessionId": sid, "prompt": [{"type": "text", "text": redact_text(text)}]},
                                             key=sid, on_response=self._prompt_settle_hook(sid, tracker, slot, conn))
            logger.info("ACP prompt queued trace=%d", slot.pending.trace_id)
        except BaseException:
            with self._state_lock:
                tracker.restore_slot(slot, previous)
            raise
        finally:
            slot.sent.set()

    def _prompt_settle_hook(self, sid: str, tracker: _AcpTurnTracker, slot: _PromptSlot,
                            conn: JsonRpcConnection) -> Callable[[Any, Optional[RpcRemoteError]], None]:
        """Response hook of a turn's `session/prompt` (session lane, right before the waiter wakes).

        Only the turn's *active* prompt settles it: a prompt that a steering prompt replaced settles at once
        while the turn carries on, so it neither ends the turn nor makes the session continuable. Once the
        active prompt settled, further updates for `sid` are post-settle output (continuation turns).
        """
        def _settle(result: Any, error: Optional[RpcRemoteError]) -> None:
            stop = wire.prompt_stop_reason(result)
            with self._state_lock:
                if tracker.active_slot() is not slot or self._turns_by_session.get(sid) is not tracker:
                    return
                self._turns_by_session.pop(sid, None)
                clean = (error is None and not tracker.cancelled and not tracker.error
                         and stop == "end_turn")
                if self._flavor.post_settle_continuation and clean:
                    self._continuable_sessions[sid] = conn
        return _settle

    def _start_session(self, *, mode: str, cwd: str, session_id: Optional[str], strict_resume: bool,
                       fork_session: bool, timeout: int, cancel_msg: str) -> Tuple[str, bool, Dict[str, Any]]:
        try:
            if self._startup_cancelled:
                raise TurnCancelledError(cancel_msg)
            self.connect(access_mode=mode, cwd=cwd, timeout=min(30.0, float(max(5, int(timeout)))))
            if self._startup_cancelled:
                raise TurnCancelledError(cancel_msg)
            sid, recreated, settings = self._open_or_resume_session(cwd=cwd, session_id=session_id,
                                                                    strict_resume=strict_resume, fork_session=fork_session)
            if self._startup_cancelled:
                raise TurnCancelledError(cancel_msg, thread_id=sid)
            return sid, recreated, settings
        except TurnCancelledError:
            raise
        except Exception as exc:
            if self._startup_cancelled:
                raise TurnCancelledError(cancel_msg) from exc
            raise

    def _cancel_pending_locked(self, sid: str) -> bool:
        return self._startup_cancelled or sid in self._pending_cancels

    def _register_turn(self, sid: str, tracker: _AcpTurnTracker, cancel_msg: str) -> Optional[JsonRpcConnection]:
        """Make `tracker` the session's turn, unless a Stop arrived since the session was bound
        (`TurnCancelledError`: the prompt is never sent). A new prompt supersedes an open continuation on its
        session: deliver it first (it precedes the reply)."""
        with self._state_lock:
            self._binding_sessions.discard(sid)
            if self._cancel_pending_locked(sid):
                self._pending_cancels.discard(sid)
                raise TurnCancelledError(cancel_msg, thread_id=sid)
            superseded = self._continuations.pop(sid, None)
            self._continuable_sessions.pop(sid, None)
            self._turns_by_session[sid] = tracker
            conn = tracker.origin = self._conn
        if superseded is not None:
            self._deliver_continuation(superseded, "superseded")
        return conn

    def _await_prompt(self, tracker: _AcpTurnTracker, deadline: ProgressDeadline, *,
                      on_timeout: Callable[[str, Any], None], guard_quiet_prompt: bool, locale: str) -> PendingRequest:
        """Wait for the active prompt (following steering swaps) under the progress deadline."""
        tracker.touch()
        warned_at = None
        while True:
            slot = tracker.active_slot()
            if slot is None:
                raise RuntimeError("ACP turn has no prompt to wait for")
            pending = slot.pending
            if pending is None:
                slot.sent.wait(0.1)  # a steering prompt is being written
            elif pending.wait(0.1):
                if tracker.active_slot() is slot:
                    logger.info("ACP prompt settled trace=%d received=%s error=%s", pending.trace_id,
                                pending.response_received, pending.exception() is not None)
                    return pending
                continue  # a steering prompt replaced this one before it settled: wait on the new one
            tracker.flush_callbacks(final=False)
            now, last = time.monotonic(), tracker.last_activity
            tools = tracker.has_active_tools()
            t_kind, t_lim, ext_info = deadline.check(now, last, active_work=tools)
            # The approval bridge refreshes activity while a human is deciding. A tool may
            # legitimately run silently. Its completion starts a new quiet period.
            quiet = now - last >= _QUIET_WARNING_S
            if guard_quiet_prompt and not tools and not t_kind and now - last >= _QUIET_PROMPT_LIMIT_S:
                t_kind, t_lim = "idle", _QUIET_PROMPT_LIMIT_S
            if t_kind:
                if tracker.active_slot() is not slot:
                    continue
                if pending is not None:
                    if not pending.cancel():  # a response won the race
                        continue
                    logger.warning("ACP prompt timeout trace=%d received=%s kind=%s idle=%ds tools=%s",
                                   pending.trace_id, pending.response_received, t_kind, int(now - last), tools)
                on_timeout(t_kind, t_lim)
            if quiet and warned_at != last and pending is not None:
                warned_at = last
                logger.info("ACP prompt quiet trace=%d received=%s idle=%ds tools=%s",
                            pending.trace_id, pending.response_received, int(now - last), tools)
                label = t("provider.quiet_tool" if tools else "provider.quiet", locale,
                          provider=f"ACP ({self._provider_id})", minutes=max(1, int((now - last) / 60)))
                tracker.warn_quiet(label, last, tools)
            elif not quiet and ext_info is not None:
                tracker.status(ProgressDeadline.format_extension(f"ACP ({self._provider_id})", ext_info))

    def _abort_timed_out_turn(self, sid: str, tracker: _AcpTurnTracker, turn_conn: Optional[JsonRpcConnection]) -> None:
        tracker.cancel_event.set()
        try:
            self._send_notification("session/cancel", {"sessionId": sid})
        except Exception:
            logger.debug("ACP session/cancel on timeout failed", exc_info=True)
        # F23: serialize with `connect()` and only retire the process this turn actually ran on.
        with self._connect_lock:
            with self._state_lock:
                same = turn_conn is not None and self._conn is turn_conn
            if same:
                self._teardown()

    def _finish_turn(self, pending: PendingRequest, tracker: _AcpTurnTracker, sid: str,
                     turn_conn: Optional[JsonRpcConnection], cancel_msg: str, locale: str) -> Dict[str, Any]:
        error = pending.exception()
        if isinstance(error, RpcConnectionClosed) and turn_conn is not None:
            turn_conn.close(grace=_CLOSE_GRACE)  # drains the session lane: output read before the end counts
        tracker.flush_callbacks()
        reply, thinking = tracker.redacted_reply()
        text = reply["response"]
        if error is not None:
            if tracker.cancelled:
                raise TurnCancelledError(cancel_msg, partial_text=text, partial_thinking=thinking, thread_id=sid)
            lost = isinstance(error, RpcConnectionClosed)
            # The agent ended after it had the prompt (it answered with output, a tool call or a bridge request):
            # what it did before is unknown, so the failure is neither a clean (usage-limit) end nor resendable,
            # whatever its stderr says. A remote error is the agent's own report and keeps its known outcome.
            unknown = lost and (tracker.delivered_emitted or bool(tracker.tool_calls))
            detail = wire.remote_error_text(error.rpc_message, error.data) if isinstance(error, RpcRemoteError) else str(error)
            failure = TurnExecutionError(f"ACP ({self._provider_id}) turn failed: {redact_text(detail)}",
                                         partial_text=text, partial_thinking=thinking, thread_id=sid,
                                         exit_code=error.exit_code if lost else None, outcome_unknown=unknown,
                                         usage=tracker.usage)
            failure.pause_autopilot = unknown
            raise failure
        res = pending.result(0)
        res = res if isinstance(res, dict) else {}
        stop_reason = wire.prompt_stop_reason(res)
        if stop_reason:
            tracker.mark_delivered()
        logger.info("ACP terminal trace=%d reason=%s", pending.trace_id, stop_reason or "invalid")
        tracker.stop_reason = stop_reason
        if isinstance(res.get("usage"), dict):
            _apply_prompt_usage(tracker, res["usage"])
        if tracker.cancelled or stop_reason in wire.CANCELLED_STOP_REASONS:
            raise TurnCancelledError(cancel_msg, partial_text=text, partial_thinking=thinking, thread_id=sid)
        if tracker.error or stop_reason in wire.FAILED_STOP_REASONS:
            raise TurnExecutionError(f"ACP ({self._provider_id}) turn failed: {tracker.error or stop_reason}", partial_text=text,
                                     partial_thinking=thinking, thread_id=sid, terminal_status="error")
        label = f"ACP ({self._provider_id})"
        if not stop_reason:
            invalid = keyed_error(TurnExecutionError, "provider.invalid_stop", provider=label)
            invalid.partial_text, invalid.partial_thinking, invalid.thread_id = text, thinking, sid
            invalid.outcome_unknown = True
            invalid.pause_autopilot = True
            invalid.usage = dict(tracker.usage)
            raise invalid
        if stop_reason in wire.REFUSAL_STOP_REASONS:
            refused = keyed_error(TurnExecutionError, "provider.refusal", provider=label)
            refused.partial_text, refused.partial_thinking, refused.thread_id = text, thinking, sid
            raise refused
        out: Dict[str, Any] = {**reply, "thinking": thinking, "stop_reason": stop_reason}
        if stop_reason in wire.INCOMPLETE_STOP_REASONS:
            # A completed turn whose answer stopped early: the reply says so (the note is part of the stored answer,
            # in the turn's locale) and the result carries the flag for the seat's metadata.
            note = t(f"provider.incomplete.{stop_reason}", locale, provider=label)
            out.update(response=f"{text}\n\n{note}" if text else note, incomplete=True)
        return out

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
        guard_quiet_prompt: bool = False,
    ) -> Dict[str, Any]:
        mode_norm = (access_mode or "read-only").strip().lower()
        turn_locale = current_locale()
        provider_label = f"ACP ({self._provider_id})"
        cancel_msg = t("provider.cancelled", turn_locale, provider=provider_label)
        # A local pregrant can bypass session/request_permission entirely.
        if self._use_live_permissions and mode_norm not in ("turbo", "full-access", "danger-full-access"):
            raise PermissionError(t("policy.unverified_tool_boundary", turn_locale))
        if not self._use_live_permissions:
            with self._state_lock:
                bridge_enabled = self._approval_bridge_enabled
            policy = resolve_acp_access_policy(self._provider_id, mode_norm, approval_bridge_enabled=bridge_enabled)
            if policy.get("blocked"):
                reason_key = str(policy.get("reason_key") or "")
                raise PermissionError(t("policy.blocked_mode", turn_locale, provider=provider_label, mode=mode_norm,
                                        reason=t(reason_key, turn_locale) if reason_key else "unavailable"))
        norm_ws = normalize_workspace_path(workspace_path)
        effective_cwd = norm_ws or (workspace_path if workspace_path and Path(workspace_path).is_dir() else os.getcwd())
        transport = f"acp_stdio:{self._provider_id}"
        sid, session_recreated, settings = self._start_session(
            mode=mode_norm, cwd=effective_cwd, session_id=session_id, strict_resume=strict_resume,
            fork_session=fork_session, timeout=timeout, cancel_msg=cancel_msg)
        tracker = _AcpTurnTracker(
            sid, access_mode=mode_norm, workspace_path=norm_ws or effective_cwd,
            permission_timeout=self._permission_timeout if permission_timeout is None else permission_timeout,
            on_delta=on_delta, on_thinking=on_thinking, on_status=on_status, on_context_delivered=on_context_delivered,
            on_permission_request=on_permission_request, on_commands_updated=on_commands_updated)
        with self._state_lock:
            self._binding_sessions.add(sid)  # a Stop from here on is kept until `_register_turn`
        try:
            if required_command and (sid != session_id or not any(c["name"] == required_command for c in self.available_commands(sid))):
                raise ValueError(f"ACP command /{required_command} is no longer available on this session.")
            if sid and on_session_bound is not None:
                on_session_bound(sid, transport)  # bound before `session/prompt` is sent
            self._record_discovered_models(settings)
            try:
                resolved_model = self._select_model(sid, settings, model, effort=effort, tracker=tracker)
            except Exception as exc:
                with self._state_lock:
                    stopped = self._cancel_pending_locked(sid)
                if stopped:  # a Stop tore the process down under the model selection
                    raise TurnCancelledError(cancel_msg, thread_id=sid) from exc
                raise
            turn_conn = self._register_turn(sid, tracker, cancel_msg)
            self._send_prompt(sid, tracker, prompt)

            def _timed_out(kind: str, limit: Any) -> None:
                self._abort_timed_out_turn(sid, tracker, turn_conn)
                tracker.flush_callbacks()
                text, thinking = tracker.redacted_output()
                reason = (t("provider.timeout_total", turn_locale, provider=provider_label, timeout=limit) if kind == "total"
                          else t("provider.timeout_idle", turn_locale, provider=provider_label, idle=limit))
                timeout_error = TurnTimeoutError(reason, partial_text=text, partial_thinking=thinking, thread_id=sid,
                                                 outcome_unknown=True, usage=tracker.usage)
                timeout_error.pause_autopilot = True
                raise timeout_error

            pending = self._await_prompt(tracker, ProgressDeadline(timeout, idle_timeout, max_timeout),
                                         on_timeout=_timed_out, guard_quiet_prompt=guard_quiet_prompt, locale=turn_locale)
            out = self._finish_turn(pending, tracker, sid, turn_conn, cancel_msg, turn_locale)
            return {
                "transport": transport, "provider_id": self._provider_id, "session_id": sid, "thread_id": sid,
                "turn_id": "", "model": resolved_model or self._provider_id, **out, "usage": dict(tracker.usage),
                "tool_calls": list(tracker.tool_calls), "permission_events": list(tracker.permission_events),
                "elicitation_events": list(tracker.elicitation_events), "plan": tracker.latest_plan,
                "available_commands": self.available_commands(), "capabilities": self.capabilities(),
                "session_recreated": session_recreated, "prompt_delivered": tracker.delivered_emitted,
                "confirmed_effort": tracker.confirmed_effort,
            }
        finally:
            with self._state_lock:
                self._binding_sessions.discard(sid)
                self._pending_cancels.discard(sid)
                if self._turns_by_session.get(sid) is tracker:
                    self._turns_by_session.pop(sid, None)


class AcpAdapter:
    """Per-instance ACP seat adapter: one pooled `AcpClient` per seat (`run_key`), a shared one for keyless turns.

    The seat clients live in the `SessionPool` (group `acp`: LRU cap per instance, idle TTL, global budget); the
    shared keyless client lives as long as the adapter, which the pool owns.
    """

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
        flavor: Optional[str] = None,
    ) -> None:
        self._provider_id = (provider_id or "acp").strip().lower()
        self._flavor = ACP_FLAVORS[flavor] if flavor else flavor_for_adapter_id(ACP_FLAVORS, self._provider_id)
        self._custom_command = list(command) if command else None
        self._approval_bridge_enabled = bool(approval_bridge_enabled)
        self._active_lock = threading.Lock()
        self._on_continuation = on_continuation
        self._client_options: Dict[str, Any] = dict(
            provider_id=self._provider_id, command=self._custom_command, env=env, permission_timeout=permission_timeout,
            on_commands_updated=on_commands_updated, on_models_updated=on_models_updated, flavor=self._flavor.name)
        self._client = AcpClient(**self._client_options, approval_bridge_enabled=self._approval_bridge_enabled,
                                 on_continuation=self._continuation_sink(""))
        self._active_sessions: Dict[str, str] = {}
        self._pool_binding = PoolBinding()
        # A seat client whose post-settle continuation is still streaming works without a lease: `busy` keeps it
        # from being idled out or evicted mid-work, and every continuation update touches its entry.
        self._seat_clients = self._pool_binding.scope(
            GROUP_ACP, close=AcpClient.close, process=lambda client: client._proc,
            busy=AcpClient.has_open_continuation,
            label=self._flavor.label if self._flavor.adapter_id else f"ACP ({self._provider_id})")
        self._cli_models_lock = threading.Lock()
        self._cli_models_fetch_lock = threading.Lock()
        self._cli_models_cache: Optional[List[Dict[str, Any]]] = None
        self._cli_models_ts: float = 0.0
        self._cli_models_ttl: float = 120.0

    @property
    def provider_id(self) -> str:
        return self._provider_id

    @property
    def flavor(self) -> AcpFlavor:
        """The configured flavor (each client refines it from its agent's `initialize`)."""
        return self._flavor

    def bind_session_pool(self, pool: SessionPool) -> None:
        """Move the seat clients into the owner's pool (`SessionPool.adopt`)."""
        self._pool_binding.bind(pool)

    def set_continuation_handler(self, handler: Optional[ContinuationCallback]) -> None:
        """Register the receiver of post-settle continuation turns (event dict incl. `run_key`)."""
        with self._active_lock:
            self._on_continuation = handler

    def _continuation_sink(self, run_key: str) -> ContinuationCallback:
        """Per-client sink that tags a client's continuation with the seat `run_key` it serves.

        Continuation output is activity of the seat client: its idle deadline in the pool restarts.
        """
        def _sink(event: Dict[str, Any]) -> None:
            if run_key:
                self._seat_clients.touch(run_key)
            with self._active_lock:
                handler = self._on_continuation
            if handler is None:
                logger.warning("ACP (%s) continuation for %s on session %s was not delivered: no handler registered",
                               self._provider_id, run_key or "<shared>", event.get("session_id") or "?")
                return
            handler({**event, "run_key": run_key})
        return _sink

    def is_available(self) -> bool:
        return bool(find_acp_command(self._provider_id, command=self._custom_command, flavor=self._flavor))

    def set_approval_bridge_enabled(self, enabled: bool) -> None:
        with self._active_lock:
            self._approval_bridge_enabled = bool(enabled)
        for client in [self._client, *self._seat_clients.resources()]:
            client.set_approval_bridge_enabled(enabled)

    def resolve_access_policy(self, access_mode: str) -> Dict[str, Any]:
        return resolve_acp_access_policy(self._provider_id, access_mode, approval_bridge_enabled=self._approval_bridge_enabled)

    def connect(self, *, access_mode: str = "read-only", cwd: Optional[str] = None, timeout: float = 30.0) -> Dict[str, Any]:
        return self._client.connect(access_mode=access_mode, cwd=cwd, timeout=timeout)

    def _primary_client(self) -> AcpClient:
        if self._client.is_connected():
            return self._client
        for client in self._seat_clients.resources():
            if client.is_connected():
                return client
        return self._client

    def capabilities(self) -> Dict[str, Any]:
        return self._primary_client().capabilities()

    def available_commands(self, session_id: Optional[str] = None) -> List[Dict[str, Any]]:
        return self._primary_client().available_commands(session_id)

    def seat_commands(self, run_key: str, session_id: str) -> List[Dict[str, Any]]:
        client = self._seat_clients.peek(run_key)
        return client.available_commands(session_id) if client else []

    def health(self) -> Dict[str, Any]:
        cmd = find_acp_command(self._provider_id, command=self._custom_command, flavor=self._flavor)
        primary = self._primary_client()
        return {"available": bool(cmd), "provider_id": self._provider_id, "command": cmd,
                "connected": primary.is_connected(), "capabilities": primary.capabilities()}

    def _runtime_discovered_models(self) -> List[Dict[str, Any]]:
        seen: set = set()
        out: List[Dict[str, Any]] = []
        for client in [self._client, *self._seat_clients.resources()]:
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

    def _cached_cli_models(self, force_refresh: bool) -> Optional[List[Dict[str, Any]]]:
        with self._cli_models_lock:
            if not force_refresh and self._cli_models_cache is not None and (time.monotonic() - self._cli_models_ts) < self._cli_models_ttl:
                return [dict(m, efforts=list(m["efforts"])) for m in self._cli_models_cache]
        return None

    def _discover_opencode_cli_models(self, *, force_refresh: bool = False) -> List[Dict[str, Any]]:
        """Custom models through the flavor's CLI listing (opencode `models`: one `provider/model` per line).

        Only for the flavor's own binary (a custom command is another agent), cached for 120 s (20 s when empty).
        """
        argv_tail = self._flavor.cli_models_argv
        if not argv_tail or self._custom_command is not None:
            return []
        cached = self._cached_cli_models(force_refresh)
        if cached is not None:
            return cached
        with self._cli_models_fetch_lock:
            cached = self._cached_cli_models(force_refresh)
            if cached is not None:
                return cached
            cmd = find_acp_command(self._flavor.adapter_id)
            if not cmd or Path(cmd[0]).name.lower() not in (self._flavor.command[0], f"{self._flavor.command[0]}.exe"):
                return []
            models: List[Dict[str, Any]] = []
            try:
                proc = run_probe([cmd[0], *argv_tail], driver=self._provider_id, timeout=10, runner=subprocess.run)
                if proc is not None and proc.returncode == 0:
                    models = _parse_cli_models(proc.stdout or "")
            except Exception:
                logger.debug("ACP `%s` model listing could not be parsed", " ".join(argv_tail), exc_info=True)
            with self._cli_models_lock:
                self._cli_models_cache = [dict(m, efforts=list(m["efforts"])) for m in models]
                self._cli_models_ts = time.monotonic()
                self._cli_models_ttl = 120.0 if models else 20.0
            return models

    def list_models(self, *, force_refresh: bool = False) -> List[Dict[str, Any]]:
        discovered: List[Dict[str, Any]] = []
        seen: set = set()
        for item in self._discover_opencode_cli_models(force_refresh=force_refresh) + self._runtime_discovered_models():
            mid = str(item.get("id") or "").strip()
            if mid and mid not in seen:
                seen.add(mid)
                discovered.append(item)
        if discovered:
            return discovered
        label = self._flavor.label if self._flavor.adapter_id else f"ACP ({self._provider_id})"
        return [{"id": self._provider_id, "displayName": label, "defaultEffort": "medium", "efforts": ["medium"]}]

    def _new_seat_client(self, clean_key: str) -> AcpClient:
        return AcpClient(**self._client_options, approval_bridge_enabled=self._approval_bridge_enabled,
                         on_continuation=self._continuation_sink(clean_key),
                         on_continuation_activity=lambda: self._seat_clients.touch(clean_key))

    def reset_warm_session(self, run_key: str) -> None:
        """Retire the seat's pooled client (a `broken` turn): closed now when idle, else when its lease ends; the
        seat's next turn spawns a fresh agent process and reattaches its session."""
        clean_key = str(run_key or "").strip()
        if clean_key:
            self._seat_clients.discard(clean_key)

    def _lease_seat_client(self, clean_key: str) -> Lease[AcpClient]:
        """Lease the seat's pooled client (created on first use) and mark the seat's turn active.

        The lease is exclusive: a second concurrent turn on the same seat key is refused. It is taken outside
        `_active_lock` because closing an evicted client delivers its continuations through `_continuation_sink`.
        """
        try:
            lease = self._seat_clients.acquire(clean_key, lambda: self._new_seat_client(clean_key), exclusive=True)
        except SessionBusyError as exc:
            raise RuntimeError(t("provider.turn_already_active", None, provider="ACP")) from exc
        client = lease.resource
        with client._state_lock:
            client._startup_cancelled = False
        with self._active_lock:
            self._active_sessions[clean_key] = ""
        return lease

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
        guard_quiet_prompt: bool = False,
    ) -> Dict[str, Any]:
        clean_key = str(run_key or "").strip()
        lease = self._lease_seat_client(clean_key) if clean_key else None
        client = lease.resource if lease is not None else self._client

        def _bound(sid: str, transport: str) -> None:
            if clean_key and sid:
                with self._active_lock:
                    self._active_sessions[clean_key] = sid
            if on_session_bound is not None:
                on_session_bound(sid, transport)

        try:
            return client.run_turn(
                prompt, workspace_path=workspace_path, session_id=session_id, strict_resume=strict_resume,
                fork_session=fork_session, model=model, access_mode=access_mode, timeout=timeout,
                idle_timeout=idle_timeout, max_timeout=max_timeout, permission_timeout=permission_timeout,
                on_delta=on_delta, on_thinking=on_thinking, on_status=on_status, on_session_bound=_bound,
                on_context_delivered=on_context_delivered, on_permission_request=on_permission_request,
                on_commands_updated=on_commands_updated, required_command=required_command,
                guard_quiet_prompt=guard_quiet_prompt,
            )
        finally:
            if lease is not None:
                with self._active_lock:
                    self._active_sessions.pop(clean_key, None)
                lease.release()

    def steer_turn(self, text: str, *, run_key: str = "", session_id: str = "") -> Dict[str, Any]:
        if run_key:
            with self._active_lock:
                sid = self._active_sessions.get(run_key)
            client = self._seat_clients.peek(run_key)
            if not sid or client is None or (session_id and session_id != sid):
                raise RuntimeError("No active ACP session matching target to steer.")
        else:
            sid, client = session_id, self._client
        return client.steer_session(sid, text)

    def cancel(self, run_key: str) -> bool:
        if not run_key:
            return False
        with self._active_lock:
            active = [(k, sid) for k, sid in self._active_sessions.items() if k == run_key or k.startswith(run_key + ":")]
        matches = [(client, sid) for client, sid in ((self._seat_clients.peek(k), sid) for k, sid in active)
                   if client is not None]
        if not matches:
            return self._client.cancel_session(run_key)
        return any([client.cancel_session(sid) if sid else client.abort_connect() for client, sid in matches])

    def close(self) -> None:
        """Close the seat clients (in parallel, bounded) and the shared keyless client."""
        with self._active_lock:
            self._active_sessions.clear()
        self._pool_binding.close()
        self._client.close()


_ANSI_RE = re.compile(r"\x1b(?:\[[0-9;?]*[A-Za-z]|\][^\x07\x1b]*(?:\x07|\x1b\\))")
_CLI_MODEL_LINE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._:@/-]*$")


def _parse_cli_models(stdout: str) -> List[Dict[str, Any]]:
    """`provider/model` lines of a CLI model listing -> model cards (ANSI stripped, deduplicated)."""
    models: List[Dict[str, Any]] = []
    seen: set = set()
    for raw in stdout.splitlines():
        clean = _ANSI_RE.sub("", raw).strip()
        if not clean or not _CLI_MODEL_LINE_RE.fullmatch(clean) or clean in seen:
            continue
        seen.add(clean)
        grp, short = clean.split("/", 1)
        models.append({"id": clean, "displayName": short or clean, "group": grp, "defaultEffort": "medium", "efforts": ["medium"]})
    return models
