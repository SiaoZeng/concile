"""Codex adapter: `codex app-server --stdio` client on the shared JSON-RPC transport, `codex exec` fallback.

Protocol: checked against the digest generated from the installed CLI (`providers/codex/_generated`, built by
`scripts/gen_codex_protocol.py` from `codex app-server generate-json-schema`):
- Live model & reasoning effort catalog via `model/list`.
- Native `model`, `effort` (`low|medium|high|xhigh|max|ultra`), `cwd`, and `sandbox`
  (`read-only`, `workspace-write`, `danger-full-access`) support.
- Live streaming via `item/agentMessage/delta` + `item/reasoning/*Delta` notifications.
- Mid-flight steering (`turn/steer`) and cancellation (`turn/interrupt`).

Transport (task 3D): `CodexAppServerClient` runs on `providers.transport.JsonRpcConnection` with the Codex
dialect (no `"jsonrpc"` member). Notifications and server requests are dispatched on one lane per `threadId`,
never on the reader, so a slow delta consumer of one seat holds up neither another seat nor any response.
`turn/start` / `review/start` acknowledgements bind the turn id in an `on_response` hook before the next frame
is read; approvals and user input are answered later (`DEFERRED`), and `serverRequest/resolved` releases a
request the server resolved itself. A failing message is dropped and counted on the `codex_reader` critical
path (F06). Streamed text lives in an append-only buffer whose snapshots are paced by size, so a long stream
costs linear time instead of one full join per delta.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
import threading
import time
from collections import deque
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple

from concile import __version__
from concile.i18n import current_locale, t
from concile.log import CRITICAL_CODEX_READER, RateLimiter, get_logger, warn_critical
from concile.proc_utils import (
    child_seat_env,
    codex_config_path,
    popen_group_kwargs,
    terminate_tree,
    validate_resume_id,
)
from concile.providers.codex.cli import (
    DEFAULT_SEAT,
    DRIVER,
    EXEC_SEND_METHOD,
    EXEC_TMP_PREFIX,
    LABEL,
    MCP_ALLOWLIST_ENV,
    MODEL_FALLBACK,
    RPC_NAME,
    THREAD_PREFIX,
    TRANSPORT_APP_SERVER,
    TRANSPORT_EXEC,
    TRANSPORT_EXEC_RESUME,
    Msg,
    find_codex_bin,
)
from concile.providers.base import SessionWriterConflict
from concile.providers.codex.coordination import (
    FailedHistory, failed_history, find_turn, has_item, occupancy, paginated_snapshot, system_error, working_turn,
)
from concile.providers.codex.policy import map_access_to_sandbox, resolve_codex_access_policy
from concile.providers.codex.protocol import (
    SPEND_LIMIT_ERROR_INFOS,
    THREAD_ITEM_TYPES,
    USAGE_LIMIT_ERROR_INFOS,
    check_inbound,
    check_request,
)
from concile.providers.transport import (
    DEFERRED,
    JsonRpcCodec,
    JsonRpcConnection,
    Notification,
    RpcConnectionClosed,
    RpcHandlerError,
    RpcRemoteError,
    RpcTimeout,
    ServerRequest,
)
from concile.redaction import (
    SessionResumeError,
    TurnCancelledError,
    TurnExecutionError,
    TurnTimeoutError,
    is_session_not_found_error,
    redact_text,
    truncate_text,
)


DeltaCallback = Callable[[str, str], None]
StatusCallback = Callable[[str], None]

_VALID_EFFORTS = frozenset({"low", "medium", "high", "xhigh", "max", "ultra"})
logger = get_logger(__name__)
_LOG_LIMITER = RateLimiter(30.0)
_READER_LOG_LIMIT = RateLimiter(30.0)
_MCP_SECTION_RE = re.compile(
    r'^\s*\[mcp_servers\.(?:"([^"\r\n]+)"|\'([^\'\r\n]+)\'|([A-Za-z0-9_-]+))\]\s*(?:#.*)?$',
    re.MULTILINE,
)
_BARE_TOML_KEY_RE = re.compile(r"^[A-Za-z0-9_-]+$")

# Server requests bridged to Concile's pending interactions; any other one is refused.
_BRIDGED_REQUESTS = frozenset({
    "item/commandExecution/requestApproval", "item/fileChange/requestApproval",
    "item/permissions/requestApproval", "item/tool/requestUserInput", "mcpServer/elicitation/request",
})
_NOT_AUTHORIZED = -32000  # JSON-RPC server error: a known server request nobody may answer for this turn
_METHOD_NOT_FOUND = -32601
# Thread items that run a tool; while one is active, a progress-aware turn may idle longer.
_TOOL_ITEM_TYPES = frozenset({"commandExecution", "mcpToolCall", "fileChange"})
_STOPPED_STATUSES = ("interrupted", "cancelled", "canceled")

# Snapshot pacing of streamed text: at most one snapshot per interval, and snapshots of long texts are spaced
# so that copying them stays within `_SNAPSHOT_CHARS_PER_S` (a long stream costs linear, not quadratic time).
_DELTA_INTERVAL_S = 0.15
_THINKING_INTERVAL_S = 0.2
_SNAPSHOT_CHARS_PER_S = 262_144


def _codex_config_path(config_path: Optional[Path] = None) -> Path:
    return config_path if config_path is not None else codex_config_path()


def _discover_codex_mcp_names(config_path: Optional[Path] = None) -> List[str]:
    """Return ONLY `[mcp_servers.<name>]` keys actually declared in Codex's config.toml.

    Never synthesize names absent from `config.toml`: passing `-c mcp_servers.<missing>.enabled=false`
    creates a transport-less table that causes `codex app-server` / `codex exec` to abort with
    `Error: invalid transport`.
    """
    cfg = _codex_config_path(config_path)
    try:
        if not cfg.is_file():
            return []
        raw = cfg.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    try:
        import tomllib  # Python 3.11+

        parsed = tomllib.loads(raw)
        mcps = parsed.get("mcp_servers")
        if isinstance(mcps, dict):
            return [str(k) for k, v in mcps.items() if isinstance(v, dict) and str(k).strip()]
    except Exception:
        logger.debug("could not parse MCP server names from the Codex config", exc_info=True)
    names: List[str] = []
    seen = set()
    for match in _MCP_SECTION_RE.finditer(raw):
        name = (match.group(1) or match.group(2) or match.group(3) or "").strip()
        if name and name not in seen:
            seen.add(name)
            names.append(name)
    return names


def _format_codex_mcp_disable(name: str) -> str:
    if _BARE_TOML_KEY_RE.fullmatch(name):
        return f"mcp_servers.{name}.enabled=false"
    escaped = name.replace("\\", "\\\\").replace('"', '\\"')
    return f'mcp_servers."{escaped}".enabled=false'


def build_codex_mcp_override_args(
    mcp_profile: str = "lean",
    *,
    config_path: Optional[Path] = None,
) -> List[str]:
    """Return `-c mcp_servers.<name>.enabled=false` flags for declared Codex MCP servers.

    - Only emits overrides for servers actually present under `[mcp_servers.*]` in `config.toml`
      (so Codex never aborts with `invalid transport` on undeclared keys).
    - `concile` (when declared) is ALWAYS disabled inside Concile child seats (anti-recursion;
      paired with `CONCILE_CHILD_SEAT=1` stub defense-in-depth).
    - `lean` (default): disables every declared `[mcp_servers.*]` entry except those listed in
      `CONCILE_CODEX_MCP_ALLOWLIST`.
    - `full`: disables ONLY `concile` (when declared), keeping all other user harness MCPs active.
    """
    configured = _discover_codex_mcp_names(config_path=config_path)
    if not configured:
        return []
    norm = "full" if str(mcp_profile or "lean").strip().lower() == "full" else "lean"
    args: List[str] = []
    if "concile" in configured:
        args.extend(["-c", _format_codex_mcp_disable("concile")])
    if norm == "full":
        return args
    raw_allow = (os.environ.get(MCP_ALLOWLIST_ENV) or "").strip()
    allowlist = {tok.strip() for tok in raw_allow.split(",") if tok.strip()}
    allowlist.discard("concile")
    for name in configured:
        if name == "concile" or name in allowlist:
            continue
        args.extend(["-c", _format_codex_mcp_disable(name)])
    return args

_FALLBACK_MODELS: List[Dict[str, Any]] = [
    {
        "id": "gpt-6.2-sol",
        "displayName": "GPT-6.2-Sol",
        "defaultEffort": "medium",
        "efforts": ["low", "medium", "high", "xhigh", "max", "ultra"],
    },
    {
        "id": "gpt-6.2-astra",
        "displayName": "GPT-6.2-Astra",
        "defaultEffort": "medium",
        "efforts": ["low", "medium", "high", "xhigh", "max", "ultra"],
    },
    {
        "id": "gpt-6.1-terra",
        "displayName": "GPT-6.1 Terra",
        "defaultEffort": "medium",
        "efforts": ["low", "medium", "high", "xhigh", "max", "ultra"],
    },
]


_HALTED_CODEX_GOAL_STATUSES = frozenset({
    "complete",
    "paused",
    "blocked",
    "usagelimited",
    "budgetlimited",
})


def _snapshot_due(now: float, last: float, interval: float, size: int) -> bool:
    return now - last >= max(interval, size / _SNAPSHOT_CHARS_PER_S)


class _TextBuffer:
    """Append-only text: O(1) appends; a snapshot joins only the chunks added since the previous one."""

    __slots__ = ("_chunks", "_text", "_size", "_tail")

    def __init__(self) -> None:
        self._chunks: List[str] = []
        self._text = ""
        self._size = 0
        self._tail = ""

    def __len__(self) -> int:
        return self._size

    def append(self, chunk: str) -> None:
        self._chunks.append(chunk)
        self._size += len(chunk)
        self._tail = (self._tail + chunk)[-2:]

    def tail(self) -> str:
        """The last two characters (item separators only need to know about trailing newlines)."""
        return self._tail

    def value(self) -> str:
        if self._chunks:
            self._text += "".join(self._chunks)
            self._chunks.clear()
        return self._text


class _TurnTracker:
    def __init__(
        self,
        thread_id: str,
        on_delta: Optional[DeltaCallback],
        on_thinking: Optional[DeltaCallback],
        on_status: Optional[StatusCallback],
        *,
        goal_mode: bool = False,
        budget_tokens: Optional[int] = None,
        on_goal_event: Optional[Callable[[str, Dict[str, Any]], None]] = None,
        on_turn_started: Optional[Callable[[str, str], None]] = None,
        on_server_request: Optional[Callable[[Dict[str, Any]], Dict[str, Any]]] = None,
        interview: bool = False,
    ) -> None:
        self.thread_id = thread_id
        self.turn_id: str = ""
        self.conn: Optional[JsonRpcConnection] = None  # connection the turn runs on (set at registration)
        self.on_delta = on_delta
        self.on_thinking = on_thinking
        self.on_status = on_status
        self.goal_mode = bool(goal_mode)
        self.budget_tokens = int(budget_tokens) if budget_tokens is not None else None
        self.on_goal_event = on_goal_event
        self.on_turn_started = on_turn_started
        self.on_server_request = on_server_request
        self.interview = interview
        self.checking_recovery = False
        self.recovery_changed = False
        self.input_lock = threading.Lock()
        self.question_batches = 0
        self.answered_batches = 0
        self.text = _TextBuffer()
        self.thinking = _TextBuffer()
        self.completed_item_text = ""
        self.review_text = ""
        self.review_conflict = False
        self.turn_offset = 0
        self.error: str = ""
        self.error_info: Any = None  # `codexErrorInfo` of the turn error, when Codex reported one
        self.item_epoch = time.monotonic()
        self.recent_items: deque = deque(maxlen=12)
        self.terminal_status: str = ""
        self.done = threading.Event()
        self._last_item_id: str = ""
        self._last_cb = 0.0
        self._published = 0
        self._last_think_cb = 0.0
        self.last_activity = time.monotonic()
        self.stop_requested_turn = ""
        self.turns_completed: int = 0
        self.turn_ids: List[str] = []
        self.terminal_turn_id = ""
        self.turn_in_flight: bool = True
        self.goal_state: Optional[Dict[str, Any]] = None
        self.goal_cleared: bool = False
        self.thread_status: str = ""
        self.token_usage: Dict[str, Any] = {}
        self.total_tokens: Optional[int] = None
        self.goal_tokens: Optional[int] = None
        self.rerouted_model = ""
        self.requested_model = ""
        self.reroute_reason = ""
        self.latest_diff: str = ""
        self.latest_plan: Any = None
        self.rate_limits: Dict[str, Any] = {}
        self.budget_exceeded: bool = False
        self._cb_lock = threading.Lock()
        self._callbacks_detached: bool = False
        self.awaiting_user_input: int = 0
        self.active_commands: int = 0

    def touch(self) -> None:
        self.last_activity = time.monotonic()

    def detach_callbacks(self) -> None:
        with self._cb_lock:
            self._callbacks_detached = True
            self.on_delta = None
            self.on_thinking = None
            self.on_status = None

    def status_callback(self) -> Optional[StatusCallback]:
        with self._cb_lock:
            return None if self._callbacks_detached else self.on_status

    def begin_user_input(self) -> None:
        with self._cb_lock:
            self.awaiting_user_input += 1
        self.touch()

    def end_user_input(self) -> None:
        with self._cb_lock:
            self.awaiting_user_input = max(0, self.awaiting_user_input - 1)
        self.touch()

    def usage_snapshot(self) -> Dict[str, Any]:
        usage = dict(self.token_usage)
        if usage:
            usage["token_scope"] = "thread"
            usage["total_tokens"] = self.total_tokens
        if self.goal_tokens is not None:
            usage["goal_tokens"] = self.goal_tokens
        return usage

    def emit_goal_event(self, name: str, payload: Dict[str, Any]) -> None:
        if self.on_goal_event is not None:
            try:
                self.on_goal_event(name, payload)
            except Exception:
                if _LOG_LIMITER.allow("Codex goal event callback failed"):
                    logger.debug("Codex goal event callback failed", exc_info=True)

    def append_delta(self, delta: str, item_id: str = "") -> None:
        if not delta:
            return
        # Separate distinct streamed agentMessage items (e.g. commentary vs final reply) cleanly.
        if item_id and self._last_item_id and item_id != self._last_item_id and len(self.text):
            tail = self.text.tail()
            if not tail.endswith("\n\n"):
                self.text.append("\n" if tail.endswith("\n") else "\n\n")
        if item_id:
            self._last_item_id = item_id
        self.text.append(delta)
        self._publish_text(delta)

    def _publish_text(self, delta: str = "", *, force: bool = False) -> None:
        with self._cb_lock:
            cb = None if self._callbacks_detached else self.on_delta
        now = time.monotonic()
        size = len(self.text)
        if cb is None or self._published == size or not (force or _snapshot_due(now, self._last_cb, _DELTA_INTERVAL_S, size)):
            return
        self._last_cb = now
        self._published = size
        try:
            cb(self.text.value(), delta)
        except Exception:
            if _LOG_LIMITER.allow("Codex on_delta callback failed"):
                logger.debug("Codex on_delta callback failed", exc_info=True)

    def append_thinking(self, delta: str) -> None:
        if not delta:
            return
        self.thinking.append(delta)
        with self._cb_lock:
            cb = None if self._callbacks_detached else self.on_thinking
        if cb is not None:
            now = time.monotonic()
            if _snapshot_due(now, self._last_think_cb, _THINKING_INTERVAL_S, len(self.thinking)):
                self._last_think_cb = now
                try:
                    cb(self.thinking.value(), delta)
                except Exception:
                    if _LOG_LIMITER.allow("Codex on_thinking callback failed"):
                        logger.debug("Codex on_thinking callback failed", exc_info=True)

    def complete_item(self, item: Dict[str, Any]) -> None:
        if item.get("type") == "agentMessage":
            self._publish_text(force=True)  # the next command can run for minutes without new text
        if item.get("type") == "exitedReviewMode":
            value = item.get("review")
            if isinstance(value, str) and value.strip():
                if self.review_text and self.review_text != value.strip():
                    self.review_conflict = True
                self.review_text = value.strip()
        elif item.get("type") == "agentMessage" and item.get("phase") != "commentary":
            self.completed_item_text = _extract_item_text(item) or self.completed_item_text

    def record_item(self, item: Dict[str, Any], phase: str) -> None:
        """Remember protocol events only. Never retain a command, output, path or item id."""
        kind = item.get("type")
        if kind in THREAD_ITEM_TYPES:
            self.recent_items.append({"event": f"{kind}/{phase}",
                                      "elapsed_ms": int((time.monotonic() - self.item_epoch) * 1000)})

    def begin_child(self) -> None:
        self.recent_items.clear()
        self.item_epoch = time.monotonic()
        self.error_info = None
        # Freeze the parent's authoritative answer before a native goal streams its next turn.
        prior = self.final_text()
        self.text = _TextBuffer()
        if prior:
            self.text.append(prior + "\n\n")
        self.turn_offset = self._published = len(self.text)
        self.completed_item_text = self.review_text = self._last_item_id = ""
        self.review_conflict = False

    def final_text(self) -> str:
        final = self.review_text or self.completed_item_text
        return (self.text.value()[:self.turn_offset] + final if final else self.text.value()).strip()

    def final_thinking(self) -> str:
        return self.thinking.value().strip()


class _CompactionTracker:
    """Correlated completion barrier for Codex `thread/compact/start` (P0-A4)."""

    def __init__(self, thread_id: str, previous_turns: set, on_started: Optional[Callable[[str, str], None]]) -> None:
        self.thread_id = thread_id
        self.conn: Optional[JsonRpcConnection] = None
        self.previous_turns = previous_turns
        self.on_started = on_started
        self.stop_requested_turn = ""
        self.turn_id: str = ""
        self.compaction_item_completed: bool = False
        self.turn_completed: bool = False
        self.terminal_status: str = ""
        self.error: str = ""
        self.done = threading.Event()
        self.last_activity = time.monotonic()

    def touch(self) -> None:
        self.last_activity = time.monotonic()


class CodexRpcRejectedError(RuntimeError):
    """Raised ONLY when `codex app-server` explicitly replied with a JSON-RPC `error` object."""

    def __init__(self, method: str, code: int, message: str) -> None:
        super().__init__(f"codex app-server `{method}` error ({code}): {redact_text(str(message))}")
        self.method = str(method)
        self.code = int(code)
        self.rpc_message = redact_text(str(message))


class CodexTurnError(TurnExecutionError):
    """A Codex turn that ended failed: carries Codex's `codexErrorInfo` and the account's rate-limit snapshot,
    so the seat session can classify usage limits and their reset time (`ProviderFailure.reset_at`)."""

    def __init__(self, message: str, *, error_info: Any = None, rate_limits: Optional[Dict[str, Any]] = None,
                 stage: str = "turn_failed", recent_items: Tuple[Dict[str, Any], ...] = (),
                 **kwargs: Any) -> None:
        super().__init__(message, **kwargs)
        self.error_info = error_info
        self.stage = stage
        self.recent_items = recent_items
        self.rate_limits: Dict[str, Any] = dict(rate_limits or {})


def _lane_key(_method: str, params: Any) -> Optional[str]:
    """Dispatch lane of an inbound frame: its thread (frames of one thread keep their order)."""
    if not isinstance(params, dict):
        return None
    tid = params.get("threadId")
    if not tid and isinstance(params.get("thread"), dict):
        tid = params["thread"].get("id")
    return tid if isinstance(tid, str) and tid else None


def _request_key(request_id: Any) -> str:
    return json.dumps(request_id, sort_keys=True, default=str)


def _error_message(error: Any) -> str:
    """Text of a Codex `TurnError` object (or of a bare error value)."""
    return str(error.get("message") if isinstance(error, dict) else error or "")


def _window_override(value: Optional[int]) -> Optional[int]:
    """Only positive token counts can override native defaults, on either transport."""
    return value if type(value) is int and value > 0 else None


def _note_result(transport: str, tid: str, turn_id: str, model: str, effort: str, note: str) -> Dict[str, Any]:
    """Result of a native slash RPC that answered without a model turn (no prompt delivered)."""
    return {"transport": transport, "thread_id": tid, "turn_id": turn_id, "model": model or MODEL_FALLBACK,
            "effort": effort, "thinking": "", "response": note, "prompt_delivered": False}


class CodexAppServerClient:
    """Persistent, thread-safe client of one `codex app-server --stdio` process (`JsonRpcConnection`)."""

    def __init__(self, codex_bin: Optional[str] = None, *, approval_bridge_enabled: bool = True,
                 mcp_profile: str = "lean") -> None:
        self._codex_bin = codex_bin or find_codex_bin()
        self._approval_bridge_enabled = bool(approval_bridge_enabled)
        self._mcp_profile = "full" if str(mcp_profile or "lean").strip().lower() == "full" else "lean"
        self._connect_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._interview_supported: Optional[bool] = None
        self._conn: Optional[JsonRpcConnection] = None
        self._transport_name: str = ""
        self._turns_by_thread: Dict[str, _TurnTracker] = {}
        self._turns_by_id: Dict[str, _TurnTracker] = {}
        self._compactions_by_thread: Dict[str, _CompactionTracker] = {}
        self._open_requests: Dict[str, ServerRequest] = {}  # bridged server requests awaiting an answer
        self._admissions: Dict[Tuple[str, bool], object] = {}
        self._rate_limits: Dict[str, Any] = {}  # account rate-limit snapshot (merged sparse updates)
        self._stop_grace_seconds: float = 6.0

    # ------------------------------------------------------------------ connection
    def is_connected(self) -> bool:
        with self._state_lock:
            conn = self._conn
        return conn is not None and conn.is_alive()

    def _teardown_proc(self) -> None:
        """Close the app-server connection; every open turn and compaction fails right away."""
        with self._state_lock:
            conn = self._conn
            self._conn = None
            self._transport_name = ""
        self._fail_open_turns(None, "Codex app-server connection closed", "Codex app-server connection closed",
                              clear=True)
        if conn is not None:
            conn.close()

    def close(self) -> None:
        with self._connect_lock:
            self._teardown_proc()

    def _spawn(self, args: List[str], transport_name: str) -> None:
        if not self._codex_bin:
            raise RuntimeError("Codex CLI (`codex`) not found on PATH.")
        proc = subprocess.Popen(
            [self._codex_bin, *args],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=child_seat_env(DRIVER),
            **popen_group_kwargs(),
        )
        conn = JsonRpcConnection(proc, name=RPC_NAME, codec=JsonRpcCodec(include_version=False), key_fn=_lane_key,
                                 critical_path=CRITICAL_CODEX_READER)
        conn.on_notification(None, self._on_notification)
        conn.on_request(None, self._on_server_request)
        conn.on_close(lambda _error: self._retire_connection(conn))
        with self._state_lock:
            self._conn = conn
            self._transport_name = transport_name
            self._interview_supported = None
        conn.start()
        self._initialize()

    def _initialize(self) -> None:
        try:
            self._request(
                "initialize",
                {"clientInfo": {"name": "concile", "version": __version__},
                 "capabilities": {"experimentalApi": True}},
                timeout=12.0,
            )
            self._live_connection().notify("initialized")
        except Exception:
            self._teardown_proc()
            raise

    def connect(self) -> str:
        with self._connect_lock:
            with self._state_lock:
                conn = self._conn
                if conn is not None and conn.is_alive():
                    return self._transport_name
            if conn is not None:
                self._retire_connection(conn)  # exited, its close callback may not have run yet
            errors: List[str] = []
            mcp_args = build_codex_mcp_override_args(self._mcp_profile)
            for args, name in ((["app-server", "--stdio", *mcp_args], TRANSPORT_APP_SERVER),):
                try:
                    self._spawn(args, name)
                    return name
                except Exception as exc:
                    logger.debug("Codex app-server spawn failed; trying the next candidate", exc_info=True)
                    errors.append(f"{name}: {exc}")
            raise RuntimeError("Failed to connect to codex app-server: " + "; ".join(errors))

    def _retire_connection(self, conn: JsonRpcConnection) -> None:
        """A connection terminated on its own: fail its open turns once its last frames were dispatched."""
        with self._state_lock:
            if self._conn is not conn:
                return  # replaced or torn down (`_teardown_proc` already failed the turns)
            self._conn = None
            self._transport_name = ""
        threading.Thread(target=self._drain_and_fail, args=(conn,), daemon=True,
                         name=f"{THREAD_PREFIX}-retire").start()

    def _drain_and_fail(self, conn: JsonRpcConnection) -> None:
        conn.close()  # joins the dispatch lanes: a final `turn/completed` of the exited process still counts
        self._fail_open_turns(conn, "Codex app-server exited before turn completed",
                              "Codex app-server exited before compaction completed")

    def _fail_open_turns(self, conn: Optional[JsonRpcConnection], turn_error: str, compaction_error: str, *,
                         clear: bool = False) -> None:
        with self._state_lock:
            trackers = [tr for tr in self._turns_by_thread.values() if conn is None or tr.conn is conn]
            comps = [c for c in self._compactions_by_thread.values() if conn is None or c.conn is conn]
            if clear:
                self._turns_by_thread.clear()
                self._turns_by_id.clear()
                self._compactions_by_thread.clear()
        for tracker in trackers:
            if not tracker.done.is_set():
                tracker.error = tracker.error or turn_error
                tracker.done.set()
        for comp in comps:
            if not comp.done.is_set():
                comp.error = comp.error or compaction_error
                comp.done.set()

    def _live_connection(self) -> JsonRpcConnection:
        with self._state_lock:
            conn = self._conn
        if conn is None or not conn.is_alive():
            raise RuntimeError("Codex app-server process is not running.")
        return conn

    def _request(self, method: str, params: Optional[Dict[str, Any]], timeout: float = 30.0, *,
                 expected_connection: Optional[JsonRpcConnection] = None) -> Dict[str, Any]:
        """Send a request (`params=None`: a method without params) and wait for its result object."""
        conn = self._live_connection()
        if expected_connection is not None and conn is not expected_connection:
            raise TurnExecutionError(t("error.thread_recovery_held", current_locale()), outcome_unknown=True)
        check_request(method, params)
        thread_id = str((params or {}).get("threadId") or "")
        hook = self._bind_ack_hook(thread_id) if method in ("turn/start", "review/start") else None
        try:
            # Drain prior notifications on the thread lane before accepting the final recovery probe.
            barrier = {"key": thread_id} if expected_connection is not None and method == "thread/goal/get" else {}
            res = conn.request(method, params, timeout=timeout, on_response=hook, **barrier)
        except RpcRemoteError as exc:
            raise CodexRpcRejectedError(method, exc.code, exc.rpc_message) from exc
        except RpcTimeout as exc:
            raise TimeoutError(f"codex app-server `{method}` timed out after {timeout:.0f}s") from exc
        except RpcConnectionClosed as exc:
            raise RuntimeError(f"codex app-server `{method}` transport error: {exc}") from exc
        return res if isinstance(res, dict) else {}

    def _bind_ack_hook(self, thread_id: str) -> Callable[[Any, Optional[RpcRemoteError]], None]:
        """`turn/start` ACK -> tracker turn id, on the reader before the next frame (it may be a server request)."""
        def hook(result: Any, error: Optional[RpcRemoteError]) -> None:
            if error is not None or not isinstance(result, dict):
                return
            turn = result.get("turn")
            acknowledged = turn.get("id") if isinstance(turn, dict) else None
            with self._state_lock:
                tracker = self._turns_by_thread.get(thread_id)
                if (tracker and isinstance(acknowledged, str) and acknowledged.strip() and not tracker.turn_id
                        and self._turns_by_id.get(acknowledged, tracker) is tracker):
                    tracker.turn_id = str(acknowledged)
                    self._turns_by_id[tracker.turn_id] = tracker
        return hook

    @contextmanager
    def _admission(self, thread_id: str, *, control: bool = False) -> Iterator[Callable[[], None]]:
        """Reserve starts through ACK. Exclude goal updates only during failed-turn recovery."""
        token = object()
        key = (thread_id, control)
        with self._state_lock:
            if key in self._admissions:
                raise TurnExecutionError(t("error.thread_unverified", current_locale()), thread_id=thread_id,
                                         outcome_unknown=True)
            if thread_id:
                self._admissions[key] = token

        def release() -> None:
            with self._state_lock:
                if self._admissions.get(key) is token:
                    del self._admissions[key]

        try:
            yield release
        finally:
            release()

    def _register(self, tracker: Any, table: Dict[str, Any]) -> None:
        with self._state_lock:
            if tracker.thread_id in self._turns_by_thread or tracker.thread_id in self._compactions_by_thread:
                raise TurnExecutionError(t("error.thread_unverified", current_locale()), thread_id=tracker.thread_id,
                                         outcome_unknown=True)
            tracker.conn = self._conn
            table[tracker.thread_id] = tracker

    def rate_limits(self) -> Dict[str, Any]:
        """The account's latest rate-limit snapshot (`account/rateLimits/updated`, sparse updates merged)."""
        with self._state_lock:
            return dict(self._rate_limits)

    def _read_rate_limits(self) -> Dict[str, Any]:
        """The current snapshot from `account/rateLimits/read`: a usage-limit failure needs its reset time now,
        while the threadless `account/rateLimits/updated` push may still wait on another dispatch lane."""
        try:
            self._merge_rate_limits(self._request("account/rateLimits/read", None, timeout=5.0))
        except Exception:
            logger.debug("codex `account/rateLimits/read` failed; using the last pushed snapshot", exc_info=True)
        return self.rate_limits()

    def _merge_rate_limits(self, params: Dict[str, Any]) -> None:
        snapshot = params.get("rateLimits")
        if isinstance(snapshot, dict):
            with self._state_lock:
                self._rate_limits.update({k: v for k, v in snapshot.items() if v is not None})

    # ------------------------------------------------------------------ inbound notifications
    def _on_notification(self, note: Notification) -> None:
        # One malformed frame must never stall the shared app-server connection (and with it every
        # concurrent Codex seat): isolate failures per message and count them (F06).
        try:
            check_inbound(note.method, request=False)
            self._handle_notification(note.method, note.params)
        except Exception:  # noqa: BLE001 - counted and logged with traceback by warn_critical
            warn_critical(logger, CRITICAL_CODEX_READER, "codex app-server: dropped malformed message (method=%r)",
                          str(note.method or "")[:80], limiter=_READER_LOG_LIMIT, key=f"{RPC_NAME}:incoming")

    def _handle_notification(self, method: str, params: Any) -> None:
        params = params if isinstance(params, dict) else {}
        thread_id = str(params.get("threadId") or "")
        turn_id = str(params.get("turnId") or "")
        if isinstance(params.get("turn"), dict):
            nested_id = str(params["turn"].get("id") or "")
            if turn_id and nested_id and turn_id != nested_id:
                return
            turn_id = turn_id or nested_id
        if method == "account/rateLimits/updated":
            self._merge_rate_limits(params)
        elif method == "serverRequest/resolved":
            self._release_server_request(params)
            return
        with self._state_lock:
            comp = self._compactions_by_thread.get(thread_id) if thread_id else None
            pending = self._turns_by_thread.get(thread_id)
            if pending and pending.checking_recovery:
                if (turn_id or method in ("thread/goal/updated", "thread/closed")
                        or (method == "thread/status/changed" and not system_error(params))):
                    pending.recovery_changed = True
                return
        if comp is not None:
            self._handle_compaction(comp, method, params, thread_id, turn_id)
            return
        tracker = self._tracker_for(method, thread_id, turn_id)
        if tracker is None:
            return
        handler = _NOTIFICATION_HANDLERS.get(method)
        if handler is not None:
            # Unrelated account traffic, thread heartbeats and unknown notifications do not
            # represent progress on this turn. Real tool activity and approvals still count.
            if method not in ("account/rateLimits/updated", "thread/status/changed"):
                tracker.touch()
            handler(self, tracker, params, thread_id, turn_id)

    def _tracker_for(self, method: str, thread_id: str, turn_id: str) -> Optional[_TurnTracker]:
        with self._state_lock:
            tracker = self._turns_by_id.get(turn_id) if turn_id else None
            if tracker is None and thread_id:
                tracker = self._turns_by_thread.get(thread_id)
            elif tracker is None and method == "account/rateLimits/updated" and len(self._turns_by_thread) == 1:
                tracker = next(iter(self._turns_by_thread.values()))
        if tracker is None or (thread_id and thread_id != tracker.thread_id):
            return None
        if turn_id and tracker.turn_id and turn_id != tracker.turn_id:
            child = (tracker.goal_mode and method == "turn/started" and not tracker.turn_in_flight
                     and not tracker.done.is_set() and turn_id not in tracker.turn_ids)
            if not child:
                return None
        if tracker.interview and (
            (turn_id and turn_id != tracker.turn_id)
            or (method in ("turn/started", "turn/completed") and not (thread_id and turn_id))
        ):
            return None
        return tracker

    def _handle_compaction(self, comp: _CompactionTracker, method: str, params: Dict[str, Any], thread_id: str,
                           turn_id: str) -> None:
        if method == "turn/started" and not comp.turn_id:
            if turn_id and turn_id not in comp.previous_turns:
                comp.touch()
                comp.turn_id = turn_id
                if comp.on_started is not None:
                    try:
                        comp.on_started(thread_id, turn_id)
                    except Exception as exc:
                        logger.debug("Codex turn on_started callback failed; failing the turn", exc_info=True)
                        comp.error = redact_text(str(exc))
                        comp.done.set()
            return
        if not comp.turn_id or turn_id != comp.turn_id:
            return
        if method in ("item/completed", "turn/completed", "error"):
            comp.touch()
        if method == "item/completed":
            item = params.get("item")
            if isinstance(item, dict) and item.get("type") == "contextCompaction":
                comp.compaction_item_completed = True
        elif method == "turn/completed":
            turn = params.get("turn") if isinstance(params.get("turn"), dict) else {}
            comp.terminal_status = str(turn.get("status") or "").lower()
            if comp.terminal_status != "completed" or turn.get("error"):
                error = turn.get("error")
                comp.error = redact_text(str(error.get("message") if isinstance(error, dict)
                                             else error or comp.terminal_status or "Missing turn status"))
            else:
                items = turn.get("items")
                if isinstance(items, list) and not comp.compaction_item_completed:
                    has_comp = any(isinstance(it, dict) and it.get("type") == "contextCompaction" for it in items)
                    if not has_comp:
                        comp.error = "Compaction turn completed without a contextCompaction item"
            comp.turn_completed = True
        elif method == "error" and not params.get("willRetry", False):
            comp.error = redact_text(_error_message(params.get("error")) or str(params.get("message") or "")
                                     or "Compaction failed")
        if comp.error or (comp.turn_completed and comp.compaction_item_completed):
            comp.done.set()

    def _on_turn_started(self, tracker: _TurnTracker, params: Dict[str, Any], _thread_id: str, turn_id: str) -> None:
        turn = params.get("turn") if isinstance(params.get("turn"), dict) else {}
        new_tid = str(turn.get("id") or turn_id or "")
        if tracker.turn_id and new_tid and new_tid != tracker.turn_id:
            tracker.begin_child()
        tracker.turn_in_flight = True
        tracker.terminal_turn_id = ""
        tracker.terminal_status = ""
        if new_tid:
            with self._state_lock:
                if self._turns_by_id.get(new_tid, tracker) is not tracker:
                    return
                self._turns_by_id[new_tid] = tracker
            tracker.turn_id = new_tid
            if new_tid not in tracker.turn_ids:
                tracker.turn_ids.append(new_tid)
            if tracker.on_turn_started is not None:
                try:
                    tracker.on_turn_started(tracker.thread_id, new_tid)
                except Exception:
                    if _LOG_LIMITER.allow("Codex turn-started callback failed"):
                        logger.debug("Codex turn-started callback failed", exc_info=True)
        tracker.emit_goal_event("turn/started", {"thread_id": tracker.thread_id, "turn_id": new_tid})

    def _on_agent_delta(self, tracker: _TurnTracker, params: Dict[str, Any], *_ids: str) -> None:
        tracker.append_delta(str(params.get("delta") or ""), str(params.get("itemId") or ""))

    def _on_reasoning_delta(self, tracker: _TurnTracker, params: Dict[str, Any], *_ids: str) -> None:
        tracker.append_thinking(str(params.get("delta") or ""))

    def _on_item_started(self, tracker: _TurnTracker, params: Dict[str, Any], thread_id: str, turn_id: str) -> None:
        item = params.get("item") if isinstance(params.get("item"), dict) else {}
        if turn_id and turn_id == tracker.turn_id and tracker.turn_in_flight:
            tracker.record_item(item, "started")
        itype = str(item.get("type") or "")
        if itype in _TOOL_ITEM_TYPES:
            tracker.active_commands += 1
        st_cb = tracker.status_callback()
        if st_cb is not None and itype and itype not in ("userMessage", "agentMessage"):
            try:
                st_cb(f"{LABEL}: {itype}")
            except Exception:
                if _LOG_LIMITER.allow("Codex item status callback failed"):
                    logger.debug("Codex item status callback failed", exc_info=True)

    def _on_item_completed(self, tracker: _TurnTracker, params: Dict[str, Any], thread_id: str, turn_id: str) -> None:
        item = params.get("item")
        if not isinstance(item, dict):
            return
        if item.get("type") in _TOOL_ITEM_TYPES:
            tracker.active_commands = max(0, tracker.active_commands - 1)
        if (item.get("type") == "commandExecution"
                and tracker.turn_id and turn_id == tracker.turn_id and thread_id == tracker.thread_id
                and item.get("status") in ("completed", "failed") and type(item.get("exitCode")) is int):
            tracker.emit_goal_event("commandExecution/completed", {
                "command": item.get("command"), "cwd": item.get("cwd"), "exit_code": item["exitCode"],
            })
        if turn_id and turn_id == tracker.turn_id and tracker.turn_in_flight:
            tracker.record_item(item, "completed")
            tracker.complete_item(item)

    def _on_goal_updated(self, tracker: _TurnTracker, params: Dict[str, Any], *_ids: str) -> None:
        gobj = params.get("goal") if isinstance(params.get("goal"), dict) else {}
        if not gobj:
            return
        if gobj.get("threadId") not in (None, tracker.thread_id):
            return
        tracker.goal_state = dict(gobj)
        used_tok = gobj.get("tokensUsed")
        if type(used_tok) is int and used_tok >= 0:
            tracker.goal_tokens = used_tok
        tracker.emit_goal_event("thread/goal/updated", dict(gobj))
        gstat = str(gobj.get("status") or "").strip().lower()
        if gstat == "active" and gobj.get("threadId") == tracker.thread_id:
            # A model can start its own goal inside an ordinary chat. Keep all existing leases
            # through the gap between its final message and the next native child turn.
            tracker.goal_mode = True
            tracker.goal_cleared = False
            if (tracker.budget_tokens is not None and type(used_tok) is int
                    and used_tok >= tracker.budget_tokens and not tracker.budget_exceeded):
                tracker.budget_exceeded = True
                tracker.goal_state["status"] = "budgetLimited"
                if tracker.turn_id and tracker.turn_in_flight:
                    # Keep the turn registered until the terminal event confirms the interrupt.
                    threading.Thread(target=self.interrupt_turn, args=(tracker.thread_id, tracker.turn_id),
                                     daemon=True, name=f"{THREAD_PREFIX}-budget-stop").start()
                elif not tracker.turn_in_flight:
                    tracker.done.set()
            elif tracker.budget_exceeded:
                tracker.goal_state["status"] = "budgetLimited"
        if tracker.goal_mode and gstat in _HALTED_CODEX_GOAL_STATUSES and not tracker.turn_in_flight:
            tracker.done.set()

    def _on_goal_cleared(self, tracker: _TurnTracker, *_args: Any) -> None:
        tracker.goal_cleared = True
        tracker.emit_goal_event("thread/goal/cleared", {"thread_id": tracker.thread_id})
        if tracker.goal_mode and not tracker.turn_in_flight:
            tracker.done.set()

    def _on_thread_status(self, tracker: _TurnTracker, params: Dict[str, Any], *_ids: str) -> None:
        raw_st = params.get("status")
        if isinstance(raw_st, dict):
            tracker.thread_status = str(raw_st.get("type") or raw_st.get("status") or "")
        else:
            tracker.thread_status = str(raw_st or "")
        tracker.emit_goal_event("thread/status/changed", {"status": tracker.thread_status})

    def _on_token_usage(self, tracker: _TurnTracker, params: Dict[str, Any], *_ids: str) -> None:
        tu = params.get("tokenUsage") if isinstance(params.get("tokenUsage"), dict) else params
        tracker.token_usage = dict(tu) if isinstance(tu, dict) else {}
        total_obj = tracker.token_usage.get("total") if isinstance(tracker.token_usage.get("total"), dict) else {}
        tot = total_obj.get("totalTokens", tu.get("totalTokens", tu.get("total_tokens")))
        # A reset is evidence. Do not replace it with a previous high-water mark.
        tracker.total_tokens = tot if type(tot) is int and tot >= 0 else None
        tracker.emit_goal_event("thread/tokenUsage/updated",
                                {"total_tokens": tracker.total_tokens, "token_usage": tracker.token_usage})

    def _on_model_rerouted(self, tracker: _TurnTracker, params: Dict[str, Any], thread_id: str, turn_id: str) -> None:
        target, source = params.get("toModel"), params.get("fromModel")
        if (not turn_id or tracker.turn_id != turn_id or tracker.thread_id != thread_id
                or not tracker.turn_in_flight or not isinstance(target, str) or not target.strip()
                or not isinstance(source, str) or not source.strip()):
            return
        tracker.requested_model = tracker.requested_model or redact_text(source.strip())[:204]
        tracker.rerouted_model = redact_text(target.strip())[:204]
        tracker.reroute_reason = redact_text(str(params.get("reason") or ""))[:128]

    def _on_turn_diff(self, tracker: _TurnTracker, params: Dict[str, Any], *_ids: str) -> None:
        diff_val = str(params.get("diff") or "")
        tracker.latest_diff = diff_val
        tracker.emit_goal_event("turn/diff/updated", {"diff": diff_val[:8000]})

    def _on_turn_plan(self, tracker: _TurnTracker, params: Dict[str, Any], *_ids: str) -> None:
        tracker.latest_plan = params.get("plan")
        tracker.emit_goal_event("turn/plan/updated", {"plan": params.get("plan")})

    def _on_rate_limits(self, tracker: _TurnTracker, params: Dict[str, Any], *_ids: str) -> None:
        tracker.rate_limits = dict(params)
        tracker.emit_goal_event("account/rateLimits/updated", dict(params))

    def _on_turn_completed(self, tracker: _TurnTracker, params: Dict[str, Any], _thread_id: str, turn_id: str) -> None:
        turn = params.get("turn") if isinstance(params.get("turn"), dict) else {}
        completed_tid = str(turn.get("id") or turn_id or "")
        if not completed_tid or (tracker.turn_id and completed_tid != tracker.turn_id):
            return
        tracker.turn_in_flight = False
        tracker.terminal_turn_id = completed_tid
        if completed_tid not in tracker.turn_ids:
            tracker.turn_ids.append(completed_tid)
        items = turn.get("items")
        for item in items if isinstance(items, list) else []:
            if isinstance(item, dict):
                tracker.complete_item(item)
        turn_status = str(turn.get("status") or "").strip().lower()
        if turn_status:
            tracker.terminal_status = turn_status
        err = turn.get("error")
        if err:
            tracker.error = redact_text(_error_message(err))
            # A final message-only envelope must not erase a preceding structured error.
            if isinstance(err, dict) and err.get("codexErrorInfo") is not None:
                tracker.error_info = err["codexErrorInfo"]
        elif turn_status == "failed" and not tracker.error:
            tracker.error = "Codex turn failed"
        if not tracker.error and turn_status not in ("failed", *_STOPPED_STATUSES):
            self._flush_final_snapshots(tracker)
        tracker.turns_completed += 1
        tracker.emit_goal_event("turn/completed", {"turn_id": completed_tid, "status": turn_status or "completed",
                                                   "turns_completed": tracker.turns_completed})
        if tracker.error or turn_status in ("failed", *_STOPPED_STATUSES) or not tracker.goal_mode:
            tracker.done.set()
        else:
            gstat = str((tracker.goal_state or {}).get("status") or "").strip().lower()
            if tracker.goal_cleared or tracker.budget_exceeded or gstat in _HALTED_CODEX_GOAL_STATUSES:
                tracker.done.set()

    @staticmethod
    def _flush_final_snapshots(tracker: _TurnTracker) -> None:
        with tracker._cb_lock:
            d_cb = None if tracker._callbacks_detached else tracker.on_delta
            t_cb = None if tracker._callbacks_detached else tracker.on_thinking
        for cb, text, what in ((d_cb, tracker.final_text(), "on_delta"), (t_cb, tracker.final_thinking(), "on_thinking")):
            if cb is not None and text:
                try:
                    cb(text, "")
                except Exception:
                    if _LOG_LIMITER.allow(f"Codex final {what} flush failed"):
                        logger.debug("Codex final %s flush failed", what, exc_info=True)

    def _on_error(self, tracker: _TurnTracker, params: Dict[str, Any], *_ids: str) -> None:
        err = params.get("error")
        err_msg = _error_message(err) if isinstance(err, dict) else str(params.get("message") or err or "")
        if err_msg and not params.get("willRetry", False):
            tracker.error = redact_text(err_msg)
        if not params.get("willRetry") and isinstance(err, dict) and err.get("codexErrorInfo") is not None:
            tracker.error_info = err["codexErrorInfo"]

    # ------------------------------------------------------------------ server requests
    def _on_server_request(self, sreq: ServerRequest) -> Any:
        """Bridge an approval / user-input request (answered later) or refuse it."""
        method = sreq.method
        params = sreq.params if isinstance(sreq.params, dict) else {}
        check_inbound(method, request=True)
        req_tid = str(params.get("threadId") or "")
        req_turn = str(params.get("turnId") or "")
        with self._state_lock:
            tr = self._turns_by_id.get(req_turn) if req_turn else self._turns_by_thread.get(req_tid)
            pending = self._turns_by_thread.get(req_tid)
            if pending and pending.checking_recovery:
                pending.recovery_changed = True
                tr = None
            if tr and (tr.done.is_set() or (req_tid and req_tid != tr.thread_id)
                       or (req_turn and req_turn != tr.turn_id)):
                tr = None
            if tr and tr.interview and method == "item/tool/requestUserInput" and not (req_tid and req_turn):
                tr = None
        supported = method in _BRIDGED_REQUESTS
        if not (supported and self._approval_bridge_enabled and tr is not None and tr.on_server_request is not None):
            raise RpcHandlerError(_NOT_AUTHORIZED if supported else _METHOD_NOT_FOUND,
                                  "No authorized handler for this server request.")
        if tr.interview and method == "item/tool/requestUserInput":
            with tr.input_lock:
                tr.question_batches += 1
        with self._state_lock:
            self._open_requests[_request_key(sreq.id)] = sreq
        # The bridge waits for a human (minutes or hours): never on the thread's dispatch lane.
        threading.Thread(target=self._bridge_server_request, args=(sreq, params, tr), daemon=True,
                         name=f"{THREAD_PREFIX}-srvreq").start()
        return DEFERRED

    def _release_server_request(self, params: Dict[str, Any]) -> None:
        """`serverRequest/resolved`: the server settled a request itself; a late answer must not be sent."""
        with self._state_lock:
            sreq = self._open_requests.pop(_request_key(params.get("requestId")), None)
        if sreq is not None and sreq.discard():
            logger.debug("codex app-server resolved server request %r itself; its answer is dropped", sreq.id)

    def _bridge_server_request(self, sreq: ServerRequest, params: Dict[str, Any], tracker: _TurnTracker) -> None:
        """Bridge a Codex `ServerRequest` to Concile's persistent `pending_interactions` (P1-C1)."""
        method = sreq.method
        tracker.touch()
        is_user_input = method in ("item/tool/requestUserInput", "mcpServer/elicitation/request")
        req_info = {
            "provider": DRIVER,
            "provider_request_id": str(sreq.id),
            "method": method,
            "kind": "user_input" if is_user_input else "approval",
            "thread_id": str(params.get("threadId") or tracker.thread_id or ""),
            "turn_id": str(params.get("turnId") or tracker.turn_id or ""),
            "params": {**params, **({"approvalScope": "turn"} if method == "item/permissions/requestApproval" else {})},
            "allowed_decisions": ["submit", "cancel"] if is_user_input else ["approve", "deny", "cancel"],
        }
        tracker.begin_user_input()
        try:
            assert tracker.on_server_request is not None
            resp = tracker.on_server_request(req_info) or {}
        except Exception as exc:
            logger.debug("Codex server-request handler failed; denying the request", exc_info=True)
            resp = {"decision": "deny", "error": redact_text(str(exc))}
        finally:
            tracker.end_user_input()
        with self._state_lock:
            self._open_requests.pop(_request_key(sreq.id), None)
            if (self._turns_by_thread.get(tracker.thread_id) is not tracker or tracker.done.is_set()
                    or tracker.stop_requested_turn or not self._approval_bridge_enabled
                    or (params.get("turnId") and params["turnId"] != tracker.turn_id)):
                resp = {"decision": "deny"}
        dec = str(resp.get("decision") or "deny").strip().lower()
        rpc_result = _server_request_result(method, params, dec, resp)
        try:
            if tracker.interview and method == "item/tool/requestUserInput":
                complete = dec == "submit" and _interview_answers_complete(params, rpc_result["answers"])
                with tracker.input_lock:
                    complete = complete and not tracker.done.is_set()
                    sreq.respond(rpc_result if complete else {"answers": {}})
                    if complete:
                        tracker.answered_batches += 1
            else:
                sreq.respond(rpc_result)
        except (TypeError, ValueError):
            logger.debug("could not send the server-request reply to Codex", exc_info=True)

    # ------------------------------------------------------------------ requests
    def supports_structured_interview(self) -> bool:
        if not self._approval_bridge_enabled:
            return False
        self.connect()
        with self._state_lock:
            if self._interview_supported is not None:
                return self._interview_supported
            conn_ref = self._conn
        try:
            result = self._request("collaborationMode/list", {}, timeout=5.0)
        except CodexRpcRejectedError as exc:
            if exc.code != _METHOD_NOT_FOUND:
                raise
            result = {}
        supported = any(isinstance(m, dict) and m.get("mode") == "plan" for m in result.get("data", []))
        with self._state_lock:
            if self._conn is conn_ref:
                self._interview_supported = supported
        return supported

    def _model_rows(self, *, include_hidden: bool) -> List[Dict[str, Any]]:
        """Read one bounded catalog from this server, independently of the UI's cache."""
        params: Dict[str, Any] = {"includeHidden": include_hidden}
        rows: List[Dict[str, Any]] = []
        seen = set()
        deadline = time.monotonic() + 15.0
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Codex model listing timed out")
            page = self._request("model/list", params, timeout=remaining)
            data = page.get("data")
            if not isinstance(data, list):
                raise ValueError("Invalid Codex model list")
            rows.extend(item for item in data if isinstance(item, dict))
            cursor = page.get("nextCursor")
            if cursor is None:
                return rows
            if not isinstance(cursor, str) or not cursor or cursor in seen or len(seen) >= 64:
                raise ValueError("Invalid or excessive Codex model pagination")
            seen.add(cursor)
            params = {**params, "cursor": cursor}

    def list_models(self) -> List[Dict[str, Any]]:
        self.connect()
        models: List[Dict[str, Any]] = []
        for item in self._model_rows(include_hidden=False):
            mid = str(item.get("id") or item.get("model") or "").strip()
            if not mid:
                continue
            raw_efforts = item.get("supportedReasoningEfforts") or []
            efforts = [
                str(e.get("reasoningEffort") if isinstance(e, dict) else e).strip().lower()
                for e in raw_efforts
                if e
            ]
            efforts = [e for e in efforts if e]
            models.append(
                {
                    "id": mid,
                    "displayName": str(item.get("displayName") or mid),
                    "defaultEffort": str(item.get("defaultReasoningEffort") or (efforts[0] if efforts else "medium")),
                    "efforts": efforts or ["low", "medium", "high", "xhigh"],
                }
            )
        return models

    def get_goal(self, thread_id: str) -> Dict[str, Any]:
        """Read-only Codex `thread/goal/get` probe (starts NO LLM turn)."""
        self.connect()
        return self._request("thread/goal/get", {"threadId": str(thread_id)}, timeout=15.0)

    def set_goal(
        self,
        thread_id: str,
        *,
        objective: Optional[str] = None,
        status: Optional[str] = None,
        token_budget: Optional[int] = None,
        origin: str = "user",
    ) -> Dict[str, Any]:
        """Explicit user-origin `thread/goal/set` mutation (D4)."""
        self.connect()
        params: Dict[str, Any] = {"threadId": str(thread_id), "origin": origin}
        if objective is not None:
            params["objective"] = redact_text(str(objective))
        if status is not None:
            params["status"] = str(status)
        if token_budget is not None:
            params["tokenBudget"] = int(token_budget)
        with self._admission(thread_id, control=True):
            return self._request("thread/goal/set", params, timeout=15.0)

    def clear_goal(self, thread_id: str, *, origin: str = "user") -> Dict[str, Any]:
        self.connect()
        with self._admission(thread_id, control=True):
            return self._request("thread/goal/clear", {"threadId": str(thread_id), "origin": origin}, timeout=15.0)

    def read_thread(self, thread_id: str, *, include_turns: bool = True, history_mode: str = "",
                    receipt: str = "", previous: Optional[set] = None) -> Dict[str, Any]:
        """Ask for metadata first on an unknown history contract. Legacy full reads remain available."""
        self.connect()
        legacy = include_turns and history_mode == "legacy"
        res = self._request("thread/read", {"threadId": thread_id, "includeTurns": legacy}, timeout=15.0)
        thread = res.get("thread")
        if not include_turns or not isinstance(thread, dict) or thread.get("id") != thread_id:
            return res
        mode = thread.get("historyMode", history_mode or "legacy")
        if mode == "paginated":
            return {**res, "thread": paginated_snapshot(self._request, thread, thread_id,
                                                        receipt=receipt, previous=previous)}
        if mode != "legacy" or history_mode == "paginated":
            raise ValueError("Unverified Codex history mode")
        if not legacy:
            res = self._request("thread/read", {"threadId": thread_id, "includeTurns": True}, timeout=15.0)
        return res

    def list_turns(self, thread_id: str, *, cursor: Optional[str] = None) -> Dict[str, Any]:
        """Read-only `thread/turns/list` probe used by crash reconciliation (P0-B4)."""
        self.connect()
        params = {"threadId": str(thread_id)}
        if cursor is not None:
            params["cursor"] = cursor
        return self._request("thread/turns/list", params, timeout=15.0)

    def fork_completed(self, source: str, turn: str, params: Dict[str, Any],
                       cancelled: Optional[Callable[[], bool]] = None) -> str:
        """Fork only the last recorded turn, never a second client's later input or active goal."""
        def verified_head(tid: str) -> bool:
            page = self._request("thread/turns/list", {"threadId": tid, "limit": 1,
                                 "sortDirection": "desc", "itemsView": "notLoaded"}, timeout=15.0)
            rows = page.get("data")
            return bool(page.get("threadId", tid) == tid and isinstance(rows, list) and len(rows) == 1
                        and isinstance(rows[0], dict)
                        and rows[0].get("id") == turn and rows[0].get("status") == "completed"
                        and self.get_goal(tid).get("goal", False) is None)

        error = t("error.session_writer", current_locale())
        meta = self.read_thread(source, include_turns=False).get("thread") or {}
        if (not turn or meta.get("id") != source or not params.get("cwd") or not meta.get("cwd")
                or not os.path.samefile(meta["cwd"], params["cwd"])
                or (meta.get("status") or {}).get("type") not in ("idle", "notLoaded")
                or not verified_head(source) or (cancelled and cancelled())):
            raise RuntimeError(error)
        result = self._request("thread/fork", {**params, "threadId": source, "lastTurnId": turn,
                               "excludeTurns": True}, timeout=25.0)
        thread = result.get("thread") or {}
        child = thread.get("id")
        if (not isinstance(child, str) or not child.strip() or child == source or thread.get("forkedFromId") != source
                or (thread.get("status") or {}).get("type") != "idle"
                or not verified_head(child) or not verified_head(source) or (cancelled and cancelled())):
            raise RuntimeError(error)
        return child

    def fork_thread(self, thread_id: str, *, model_context_window: Optional[int] = None) -> Dict[str, Any]:
        """Native `thread/fork` for `/fork` session lineage (P1-C3)."""
        self.connect()
        params: Dict[str, Any] = {"threadId": str(thread_id)}
        window = _window_override(model_context_window)
        if window is not None:
            params["config"] = {"model_context_window": window}
        return self._request("thread/fork", params, timeout=20.0)

    def list_skills(self, workspace_path: str = "") -> List[Dict[str, Any]]:
        """Discover Codex skills via `skills/list` (P1-C2)."""
        self.connect()
        params: Dict[str, Any] = {}
        if workspace_path:
            params["cwds"] = [workspace_path]
        res = self._request("skills/list", params, timeout=15.0)
        raw_items = res.get("data") if isinstance(res.get("data"), list) else (res.get("skills") if isinstance(res.get("skills"), list) else [])
        out: List[Dict[str, Any]] = []
        for entry in raw_items:
            if not isinstance(entry, dict):
                continue
            if isinstance(entry.get("skills"), list):
                for sk in entry["skills"]:
                    if isinstance(sk, dict) and sk.get("name"):
                        out.append({"name": str(sk["name"]), "description": str(sk.get("description") or ""), "path": str(sk.get("path") or "")})
            elif entry.get("name"):
                out.append({"name": str(entry["name"]), "description": str(entry.get("description") or ""), "path": str(entry.get("path") or "")})
        return out

    def run_turn(
        self,
        prompt: str,
        *,
        workspace_path: str = "",
        thread_id: Optional[str] = None,
        model: Optional[str] = None,
        effort: Optional[str] = None,
        sandbox: str = "workspace-write",
        timeout: int = 3600,
        idle_timeout: int = 900,
        max_timeout: Optional[int] = None,
        attachment_inputs: Optional[List[Dict[str, str]]] = None,
        output_schema: Optional[Dict[str, Any]] = None,
        slash_command: Optional[Dict[str, Any]] = None,
        goal_mode: bool = False,
        automatic_compact: bool = False,
        compaction_strategy: Optional[str] = None,
        model_context_window: Optional[int] = None,
        observe_continuation: bool = False,
        allow_error_recovery: bool = False,
        confirm_failed_turn: Optional[Callable[[str], bool]] = None,
        budget_tokens: Optional[int] = None,
        on_delta: Optional[DeltaCallback] = None,
        on_thinking: Optional[DeltaCallback] = None,
        on_status: Optional[StatusCallback] = None,
        on_turn_started: Optional[Callable[[str, str], None]] = None,
        on_session_bound: Optional[Callable[[str, str], None]] = None,
        on_mutating_send: Optional[Callable[[str], None]] = None,
        on_goal_event: Optional[Callable[[str, Dict[str, Any]], None]] = None,
        on_context_delivered: Optional[Callable[[], None]] = None,
        on_server_request: Optional[Callable[[Dict[str, Any]], Dict[str, Any]]] = None,
        cancellation_requested: Optional[Callable[[], bool]] = None,
    ) -> Dict[str, Any]:
        """One turn in a new or resumed thread: native slash RPCs (`/goal`, `/compact`, `/review`, `/grill-me`),
        `turn/start`, the progress-aware wait and the result (see `_TurnRun`)."""
        return _TurnRun(self, prompt, dict(
            workspace_path=workspace_path, thread_id=thread_id, model=model, effort=effort, sandbox=sandbox,
            timeout=timeout, idle_timeout=idle_timeout, max_timeout=max_timeout, attachment_inputs=attachment_inputs,
            output_schema=output_schema, slash_command=slash_command, goal_mode=goal_mode,
            automatic_compact=automatic_compact, compaction_strategy=compaction_strategy,
            model_context_window=model_context_window, observe_continuation=observe_continuation,
            allow_error_recovery=allow_error_recovery, confirm_failed_turn=confirm_failed_turn,
            budget_tokens=budget_tokens, on_delta=on_delta, on_thinking=on_thinking, on_status=on_status,
            on_turn_started=on_turn_started, on_session_bound=on_session_bound, on_mutating_send=on_mutating_send,
            on_goal_event=on_goal_event, on_context_delivered=on_context_delivered,
            on_server_request=on_server_request, cancellation_requested=cancellation_requested,
        )).run()

    def steer_turn(self, thread_id: str, expected_turn_id: str, text: str) -> Dict[str, Any]:
        if not self.is_connected():
            raise RuntimeError("Codex app-server is not currently connected.")
        res = self._request(
            "turn/steer",
            {
                "threadId": thread_id,
                "expectedTurnId": expected_turn_id,
                "input": [{"type": "text", "text": redact_text(text)}],
            },
            timeout=15.0,
        )
        return {"ok": True, "thread_id": thread_id, "turn_id": expected_turn_id, "result": res}

    def interrupt_turn(self, thread_id: str, turn_id: str) -> bool:
        if not self.is_connected() or not thread_id or not turn_id:
            return False
        with self._state_lock:
            comp = self._compactions_by_thread.get(thread_id)
            if comp is not None and comp.turn_id == turn_id:
                comp.stop_requested_turn = turn_id
            tracker = self._turns_by_id.get(turn_id)
            if tracker is not None and tracker.thread_id == thread_id:
                tracker.stop_requested_turn = turn_id
        try:
            self._request("turn/interrupt", {"threadId": thread_id, "turnId": turn_id}, timeout=5.0)
            return True
        except Exception:
            logger.debug("Codex turn/interrupt request failed", exc_info=True)
            return False


# Notification method -> `CodexAppServerClient` handler `(client, tracker, params, thread_id, turn_id)`.
_NOTIFICATION_HANDLERS: Dict[str, Callable[..., None]] = {
    "turn/started": CodexAppServerClient._on_turn_started,
    "model/rerouted": CodexAppServerClient._on_model_rerouted,
    "item/agentMessage/delta": CodexAppServerClient._on_agent_delta,
    "item/reasoning/summaryTextDelta": CodexAppServerClient._on_reasoning_delta,
    "item/reasoning/textDelta": CodexAppServerClient._on_reasoning_delta,
    "item/started": CodexAppServerClient._on_item_started,
    "item/completed": CodexAppServerClient._on_item_completed,
    "thread/goal/updated": CodexAppServerClient._on_goal_updated,
    "thread/goal/cleared": CodexAppServerClient._on_goal_cleared,
    "thread/status/changed": CodexAppServerClient._on_thread_status,
    "thread/tokenUsage/updated": CodexAppServerClient._on_token_usage,
    "turn/diff/updated": CodexAppServerClient._on_turn_diff,
    "turn/plan/updated": CodexAppServerClient._on_turn_plan,
    "account/rateLimits/updated": CodexAppServerClient._on_rate_limits,
    "turn/completed": CodexAppServerClient._on_turn_completed,
    "error": CodexAppServerClient._on_error,
}


def _server_request_result(method: str, params: Dict[str, Any], dec: str, resp: Dict[str, Any]) -> Dict[str, Any]:
    """The JSON-RPC result answering a bridged server request with Concile's decision `dec`."""
    accepted = dec in ("approve", "accept", "allow")
    if method == "item/tool/requestUserInput":
        answers = resp.get("answers") if isinstance(resp.get("answers"), dict) else {}
        return {"answers": answers if dec in ("submit", "approve", "accept", "allow") else {}}
    if method == "mcpServer/elicitation/request":
        action = "accept" if dec in ("submit", "approve", "accept", "allow") else ("cancel" if dec == "cancel" else "decline")
        return {"action": action,
                "content": (resp.get("answers") or resp.get("content") or {}) if action == "accept" else None}
    if method == "item/permissions/requestApproval":
        requested = params.get("permissions") or {}
        grants = {key: requested[key] for key in ("network", "fileSystem") if requested.get(key)}
        return {"permissions": grants if accepted else {}, "scope": "turn"}
    return {"decision": "accept" if accepted else ("cancel" if dec == "cancel" else "decline")}


def _interview_answers_complete(params: Dict[str, Any], answers: Dict[str, Any]) -> bool:
    """`/grill-me`: every question has a unique id and a non-empty list of non-blank answers."""
    questions = params.get("questions") or []
    ids = [q.get("id") for q in questions if isinstance(q, dict)]
    return (bool(ids) and len(ids) == len(questions)
            and all(isinstance(qid, str) and qid for qid in ids)
            and len(set(ids)) == len(ids) and set(answers) == set(ids)
            and all(isinstance(v, dict) and isinstance(v.get("answers"), list)
                    and v["answers"] and all(isinstance(a, str) and a.strip() for a in v["answers"])
                    for v in answers.values()))


class _TurnRun:
    """One `CodexAppServerClient.run_turn` call, split into its phases (formerly one 615-line function):

    `_bind_thread` (resume / start, then `on_session_bound` strictly before any mutation, P0-B1) ->
    `_prepare_interview` (`/grill-me`) -> `_goal_slash` / `_compact` (native slash RPCs, possibly the whole
    answer) -> `_run_tracked_turn` (`review/start` or `turn/start`, `_await_terminal`, `_result`).
    """

    def __init__(self, client: CodexAppServerClient, prompt: str, kw: Dict[str, Any]) -> None:
        self.client = client
        self.prompt = prompt
        self.kw = kw
        self.locale = current_locale()
        self.clean_effort = (kw["effort"] or "").strip().lower()
        if self.clean_effort not in _VALID_EFFORTS:
            self.clean_effort = ""
        slash = kw["slash_command"] or {}
        self.slash = slash
        self.slash_name = str(slash.get("name") or "").strip().lower()
        self.slash_sub = str(slash.get("subcommand") or "").strip().lower()
        self.slash_arg = str(slash.get("arg") or "").strip()
        self.interview = self.slash_name == "grill-me"
        self.use_on_request = bool(client._approval_bridge_enabled and kw["on_server_request"] is not None)
        self.transport = ""
        self.tid = (kw["thread_id"] or "").strip()
        self.resumed = bool(self.tid)
        self.resolved_model = (kw["model"] or "").strip()
        self.thread_res: Dict[str, Any] = {}
        self.thread_obj: Any = None
        self.prior_mode: Any = None
        self.interview_mode: Optional[Dict[str, Any]] = None
        self.slash_notes: List[str] = []
        self.restore_needed = False
        self.recovery: FailedHistory = ()
        self.bound_connection: Optional[JsonRpcConnection] = None
        self.release_admission: Callable[[], None]

    # ------------------------------------------------------------------ phases
    def run(self) -> Dict[str, Any]:
        sandbox = self.kw["sandbox"]
        if sandbox != "danger-full-access":
            policy = resolve_codex_access_policy("read-only" if sandbox == "read-only" else "workspace-edit")
            raise PermissionError(t(policy["reason_key"], self.locale))
        self.transport = self.client.connect()
        if self.interview and not (self.use_on_request and self.client.supports_structured_interview()):
            raise ValueError(t(Msg.INTERVIEW_UNAVAILABLE, self.locale))
        if (self.resolved_model and _window_override(self.kw["model_context_window"]) is not None
                and not (self.slash_name == "goal" and self.slash_sub == "clear" and not self.slash_arg)):
            self._verify_window_model()
        with self.client._admission(self.tid) as self.release_admission:
            return self._run_admitted()

    def _run_admitted(self) -> Dict[str, Any]:
        with self.client._state_lock:
            self.bound_connection = self.client._conn
        self._bind_thread()
        if (self.resumed and system_error(self.thread_obj) and self.slash and not self.kw["automatic_compact"]
                and not (self.slash_name == "goal" and self.slash_sub == "clear" and not self.slash_arg)):
            raise self._recovery_error("not_new_chat")
        if self.interview:
            self._prepare_interview()
        early: Optional[Dict[str, Any]] = None
        if self.slash_name == "goal":
            early = self._goal_slash()
        elif self.slash_name == "compact":
            early = self._compact()
        return early if early is not None else self._coordinate_turn()

    def _verify_window_model(self) -> None:
        """Codex clamps even explicit overrides to synthetic limits for unknown models."""
        self._check_stop()
        try:
            rows = self.client._model_rows(include_hidden=True)
        except Exception:
            logger.warning("Codex could not verify the context model", exc_info=True)
            rows = []
        self._check_stop()
        if any((row.get("model") or row.get("id")) == self.resolved_model for row in rows):
            return
        error = CodexTurnError(t("error.window_model_unverified", self.locale),
                               thread_id=self.tid, stage="model_catalog_unverified", outcome_unknown=False)
        error.pause_autopilot = True
        raise error

    def _thread_params(self) -> Dict[str, Any]:
        p: Dict[str, Any] = {"sandbox": self.kw["sandbox"], "approvalPolicy": "on-request" if self.use_on_request else "never"}
        if self.kw["workspace_path"]:
            p["cwd"] = self.kw["workspace_path"]
        if self.resolved_model:
            p["model"] = self.resolved_model
        # Loaded threads can retain their previous setting. Only tokenUsage reports the
        # effective window. Never recycle a shared connection to force another thread to reload.
        window = _window_override(self.kw["model_context_window"])
        if window is not None:
            p["config"] = {"model_context_window": window}
        return p

    def _bind_thread(self) -> None:
        client = self.client
        if self.tid:
            try:
                res = client._request("thread/resume", {"threadId": self.tid, **self._thread_params()}, timeout=25.0)
                self.thread_res = res
                self.resolved_model = str(res.get("model") or self.resolved_model)
                self.thread_obj = res.get("thread")
                if isinstance(self.thread_obj, dict) and self.thread_obj.get("id") not in (None, self.tid):
                    raise self._unverified("resume_mismatch")
            except CodexRpcRejectedError as exc:
                # A transport error may include unrelated stderr. Only a response to this
                # resume request can authorize rebuilding the room on a different thread.
                if (exc.method == "thread/resume" and exc.code == -32600
                        and exc.rpc_message == f"thread {self.tid} already has an active writer"):
                    raise SessionWriterConflict(
                        t("error.session_writer", self.locale), self.tid,
                        lambda turn: client.fork_completed(self.tid, turn, self._thread_params(),
                                                          self.kw.get("cancellation_requested")),
                    ) from exc
                if is_session_not_found_error(exc.rpc_message, expected_session_id=self.tid):
                    raise SessionResumeError(t("error.session_not_found", self.locale, provider=LABEL, id=self.tid,
                                               detail=redact_text(str(exc)))) from exc
                raise
            if isinstance(self.thread_obj, dict) and self.thread_obj.get("historyMode", "legacy") != "legacy":
                try:
                    self.thread_obj = paginated_snapshot(client._request, self.thread_obj, self.tid)
                except Exception as exc:
                    raise self._unverified("history_unverified") from exc
        if not self.tid:
            res = client._request("thread/start", {**self._thread_params(), "ephemeral": False}, timeout=25.0)
            self.thread_res = res
            self.thread_obj = res.get("thread")
            if not isinstance(self.thread_obj, dict) or not self.thread_obj.get("id"):
                raise RuntimeError("codex app-server `thread/start` returned no thread.id")
            self.tid = str(self.thread_obj["id"])
            self.resolved_model = str(res.get("model") or self.resolved_model)
        # P0-B1: Bind external_thread_id strictly BEFORE any goal or turn mutation!
        on_session_bound = self.kw["on_session_bound"]
        if self.tid and on_session_bound is not None:
            on_session_bound(self.tid, self.transport)

    def _mark_mutating(self, method_name: str) -> None:
        on_mutating_send = self.kw["on_mutating_send"]
        if on_mutating_send is not None:
            on_mutating_send(method_name)

    def _status(self, text: str, what: str) -> None:
        on_status = self.kw["on_status"]
        if on_status is not None:
            try:
                on_status(text)
            except Exception:
                if _LOG_LIMITER.allow(f"Codex {what} status callback failed"):
                    logger.debug("Codex %s status callback failed", what, exc_info=True)

    def _note(self, note: str, turn_id: str) -> Dict[str, Any]:
        return _note_result(self.transport, self.tid, turn_id, self.resolved_model, self.clean_effort, note)

    def _prepare_interview(self) -> None:
        if not self.resolved_model:
            raise ValueError(t(Msg.INTERVIEW_MODEL, self.locale))
        # A fresh Concile thread has no rollout to resume. Establish its ordinary
        # mode explicitly. Existing threads must preserve their actual settings.
        res = self.thread_res
        prior_mode = res.get("collaborationMode") if self.resumed else {
            "mode": "default", "settings": {"model": self.resolved_model,
                                           "reasoning_effort": res.get("reasoningEffort"),
                                           "developer_instructions": None},
        }
        if not (isinstance(prior_mode, dict) and prior_mode.get("mode") in ("plan", "default")
                and isinstance(prior_mode.get("settings"), dict) and prior_mode["settings"].get("model")):
            raise ValueError(t(Msg.INTERVIEW_PRIOR, self.locale))
        self.prior_mode = prior_mode
        self.interview_mode = {"mode": "plan", "settings": {
            "model": self.resolved_model,
            "reasoning_effort": self.clean_effort or prior_mode["settings"].get("reasoning_effort"),
            "developer_instructions": None}}
        # Verify restoration is supported before sending a model turn.
        self._set_prior_mode()

    def _set_prior_mode(self, *, restore_turn: Optional[str] = None) -> None:
        if restore_turn is None:
            self._mark_mutating("thread/settings/update")
        try:
            if restore_turn is not None:
                self._mark_mutating("thread/settings/update:restore")
            self.client._request("thread/settings/update", {"threadId": self.tid, "collaborationMode": self.prior_mode},
                                 timeout=10.0)
        except Exception as exc:
            key = Msg.INTERVIEW_RESTORE if restore_turn is not None else Msg.INTERVIEW_SETTINGS
            raise TurnExecutionError(
                t(key, self.locale, detail=exc), thread_id=self.tid, turn_id=restore_turn or "",
                outcome_unknown=restore_turn is not None or not isinstance(exc, CodexRpcRejectedError),
            ) from exc

    def _mutating_request(self, method: str, params: Dict[str, Any], timeout: float, *, lost: str) -> Dict[str, Any]:
        """A mutating native RPC: a rejection is definite, anything else leaves the outcome unknown (I5)."""
        self._mark_mutating(method)
        try:
            return self.client._request(method, params, timeout=timeout)
        except CodexRpcRejectedError as exc:
            raise TurnExecutionError(f"Codex `{method}` rejected: {exc}", thread_id=self.tid,
                                     outcome_unknown=False) from exc
        except Exception as exc:
            raise TurnExecutionError(f"Codex `{method}` {lost}: {exc}", thread_id=self.tid,
                                     outcome_unknown=True) from exc

    def _goal_slash(self) -> Optional[Dict[str, Any]]:
        if self.slash_sub == "clear":
            self._mutating_request("thread/goal/clear", {"threadId": self.tid, "origin": "user"}, 15.0,
                                   lost="outcome unknown")
            note = t(Msg.GOAL_CLEARED, self.locale)
            if not self.slash_arg:
                return self._note(note, "")
            self.slash_notes.append(note)
        elif self.slash_arg:
            goal_set_params: Dict[str, Any] = {"threadId": self.tid, "status": "active", "origin": "user"}
            if self.slash_sub != "resume" or not self.kw["thread_id"]:
                goal_set_params["objective"] = redact_text(self.slash_arg)
            if self.kw["budget_tokens"] is not None:
                goal_set_params["tokenBudget"] = int(self.kw["budget_tokens"])
            # I5: even a known rejection of native `/goal` NEVER opens a fallback regular turn, and an
            # ACK loss / transport drop after sending `thread/goal/set` MUST surface outcome_unknown.
            result = self._mutating_request("thread/goal/set", goal_set_params, 15.0,
                                            lost="ACK lost / transport error")
            on_goal_event = self.kw["on_goal_event"]
            if on_goal_event is not None and isinstance(result, dict) and isinstance(result.get("goal"), dict):
                on_goal_event("thread/goal/set", result["goal"])
            self._status(t(Msg.GOAL_ACTIVE, self.locale), "goal")
        return None

    def _unverified(self, stage: str) -> CodexTurnError:
        return CodexTurnError(t("error.thread_unverified", self.locale), thread_id=self.tid,
                              stage=stage, outcome_unknown=True)

    def _read_snapshot(self, comp: Optional[_CompactionTracker] = None) -> Dict[str, Any]:
        self._status(t("status.thread_check", self.locale), "thread")
        try:
            source = self.thread_obj if isinstance(self.thread_obj, dict) else {}
            thread = self.client.read_thread(self.tid, history_mode=source.get("historyMode", "legacy"),
                                             receipt=comp.turn_id if comp else "",
                                             previous=comp.previous_turns if comp else None).get("thread")
            if isinstance(thread, dict) and thread.get("id") == self.tid:
                return thread
        except Exception:
            logger.debug("Could not verify the current thread", exc_info=True)
        return {}

    def _native_goal(self) -> Optional[bool]:
        try:
            res = self.client.get_goal(self.tid)
            if "goal" in res and res["goal"] is None:
                return False
            goal = res.get("goal")
            if isinstance(goal, dict) and goal.get("threadId") == self.tid:
                if goal.get("status") == "active":
                    return True
                if str(goal.get("status")).lower() in _HALTED_CODEX_GOAL_STATUSES:
                    return False
        except Exception:
            logger.debug("Could not verify the native goal", exc_info=True)
        return None

    def _skip_auto_compact(self) -> bool:
        strategy = self.kw["compaction_strategy"] or "hybrid"
        if strategy == "provider_managed" or occupancy(self.thread_obj, self.tid) != "idle":
            return True
        return strategy == "hybrid" and self._native_goal() is not False

    def _recover_compaction(self, comp: _CompactionTracker) -> None:
        # A terminal receipt for this turn plus the compact item is equivalent to the two live
        # events. An idle snapshot, a different turn, or just the RPC ACK proves neither.
        thread = self._read_snapshot(comp)
        if comp.done.is_set():
            return
        turn = find_turn(thread, comp.turn_id)
        if not turn and not comp.turn_id and isinstance(self.thread_obj, dict) and isinstance(self.thread_obj.get("turns"), list):
            # Without turn/started only a single new, unambiguous compact receipt is usable.
            turns = thread.get("turns")
            new = [tr for tr in (turns if isinstance(turns, list) else [])
                   if isinstance(tr, dict) and tr.get("id") not in comp.previous_turns]
            if (len(new) == 1 and isinstance(new[0].get("id"), str) and new[0]["id"]
                    and has_item(new[0], "contextCompaction") and not comp.turn_id):
                comp.turn_id = new[0]["id"]
                turn = new[0]
        if turn and turn.get("status") in ("completed", "interrupted", "failed"):
            status = turn["status"]
            if status != "completed" or turn.get("error"):
                comp.error = str(status)
            elif has_item(turn, "contextCompaction") or comp.compaction_item_completed:
                comp.compaction_item_completed = True
            else:
                return
            comp.terminal_status = status
            comp.turn_completed = True
            comp.done.set()
        elif turn and turn.get("status") == "inProgress":
            self._status(t("status.compact_wait", self.locale), "compact")

    def _compact(self) -> Optional[Dict[str, Any]]:
        client, tid = self.client, self.tid
        if self.kw["automatic_compact"] and self._skip_auto_compact():
            return {"thread_id": tid, "prompt_delivered": False, "compact_skipped": True}
        # `thread/resume` may return no (or a malformed) `thread` object (F08).
        thread_obj = self.thread_obj if isinstance(self.thread_obj, dict) else {}
        raw_turns = thread_obj.get("turns")
        previous_turns = {str(turn["id"]) for turn in (raw_turns if isinstance(raw_turns, list) else [])
                          if isinstance(turn, dict) and turn.get("id")}
        comp = _CompactionTracker(tid, previous_turns, self.kw["on_turn_started"])
        client._register(comp, client._compactions_by_thread)
        try:
            self._status(t("status.compact_wait", self.locale), "compact")
            self._mutating_request("thread/compact/start", {"threadId": tid}, 30.0, lost="ACK lost / transport error")
            self._await_compaction(comp)
            note = t(Msg.COMPACT_DONE, self.locale)
        finally:
            with client._state_lock:
                if client._compactions_by_thread.get(tid) is comp:
                    client._compactions_by_thread.pop(tid, None)
        if not self.slash_arg or comp.stop_requested_turn or self._cancel_requested():
            return self._note(note, comp.turn_id)
        if isinstance(self.thread_obj, dict) and "status" in self.thread_obj:
            self.thread_obj = self._read_snapshot()
            if not self.thread_obj:
                raise self._unverified("post_compact_unverified")
        self.slash_notes.append(note)
        return None

    def _cancel_requested(self) -> bool:
        cancellation_requested = self.kw["cancellation_requested"]
        return cancellation_requested is not None and cancellation_requested()

    def _await_compaction(self, comp: _CompactionTracker) -> None:
        client, tid = self.client, self.tid
        timeout, idle_timeout = int(self.kw["timeout"]), int(self.kw["idle_timeout"])
        compact_idle = idle_timeout if idle_timeout > 0 else timeout
        compact_wait = float(max(1, min(timeout, compact_idle, 120)))
        start = time.monotonic()
        next_probe = start + compact_wait
        comp_deadline = start + max(1, timeout)
        comp_stop_started: Optional[float] = None
        comp_last_int = 0.0
        while not comp.done.wait(timeout=0.5):
            now_c = time.monotonic()
            if self._cancel_requested() or comp.stop_requested_turn:
                if comp_stop_started is None:
                    comp_stop_started = now_c
                if comp.turn_id and now_c - comp_last_int >= 2.0:
                    comp_last_int = now_c
                    threading.Thread(target=client.interrupt_turn, args=(tid, comp.turn_id), daemon=True,
                                     name=f"{THREAD_PREFIX}-compact-stop").start()
                if now_c - comp_stop_started >= client._stop_grace_seconds:
                    raise TurnCancelledError("Codex compaction cancelled", thread_id=tid, turn_id=comp.turn_id,
                                             outcome_unknown=True)
                continue
            if now_c >= comp_deadline:
                raise TurnTimeoutError(t("error.thread_unverified", self.locale), thread_id=tid,
                                       turn_id=comp.turn_id, outcome_unknown=True)
            if now_c >= next_probe:
                self._recover_compaction(comp)
                next_probe = time.monotonic() + 30.0
        if ((comp.stop_requested_turn == comp.turn_id or self._cancel_requested())
                and comp.turn_completed and comp.terminal_status in _STOPPED_STATUSES):
            raise TurnCancelledError(t(Msg.CANCELLED, self.locale), thread_id=tid, turn_id=comp.turn_id)
        if comp.error or comp.terminal_status in ("failed", "interrupted"):
            term = "interrupted" if comp.terminal_status == "interrupted" else "error"
            raise TurnExecutionError(
                f"Codex compaction failed: {comp.error or comp.terminal_status}", thread_id=tid, turn_id=comp.turn_id,
                terminal_status=term,
                outcome_unknown=not (comp.turn_completed and comp.terminal_status in ("failed", "interrupted")),
            )
        if not comp.compaction_item_completed or not comp.turn_completed:
            raise TurnExecutionError("Codex compaction completed without `contextCompaction` item confirmation.",
                                     thread_id=tid, turn_id=comp.turn_id, terminal_status="error", outcome_unknown=True)

    def _check_stop(self) -> None:
        if self._cancel_requested():
            raise TurnCancelledError(t(Msg.CANCELLED, self.locale), thread_id=self.tid)

    def _recovery_error(self, reason: str, *, sent: bool = False) -> CodexTurnError:
        # Only fixed categories are safe to log. Never include the native snapshot, goal or identifiers.
        logger.info("thread_recovery status=systemError result=held reason=%s history_verified=%s sent=%s",
                    reason, bool(self.recovery), sent)
        key = "error.thread_recovery_ack" if sent else "error.thread_recovery_held"
        error = CodexTurnError(t(key, self.locale), thread_id=self.tid, outcome_unknown=True)
        error.stage = "thread_recovery_" + reason
        error.mutating_sent = sent
        error.pause_autopilot = True
        return error

    def _begin_recovery(self, thread: Dict[str, Any]) -> None:
        kw = self.kw
        if (not kw["allow_error_recovery"] or not kw["on_mutating_send"] or not self.resumed
                or kw["compaction_strategy"] is None or self.slash or kw["goal_mode"] or kw["automatic_compact"]
                or kw["observe_continuation"] or kw["output_schema"] or kw["attachment_inputs"]):
            raise self._recovery_error("not_new_chat")
        self.recovery = failed_history(thread, self.tid)
        if not self.recovery:
            raise self._recovery_error("invalid_history")
        confirm = kw["confirm_failed_turn"]
        if not confirm or not confirm(self.recovery[-1][0]):
            raise self._recovery_error("delivery_unverified")
        self._status(t("status.thread_recovery", self.locale), "thread")

    def _verify_recovery(self, tracker: _TurnTracker) -> None:
        """Read again under the registered tracker, then drain this thread's notification lane."""
        self._check_stop()
        if self.bound_connection is None or tracker.conn is not self.bound_connection:
            raise self._recovery_error("connection_changed")
        latest = self._read_snapshot()
        if (latest.get("historyMode", "legacy") != self.thread_obj.get("historyMode", "legacy")
                or failed_history(latest, self.tid) != self.recovery):
            raise self._recovery_error("history_changed")
        try:
            goal = self.client._request("thread/goal/get", {"threadId": self.tid}, timeout=15.0,
                                        expected_connection=self.bound_connection)
        except Exception:
            logger.debug("Could not verify the goal for thread recovery", exc_info=True)
            raise self._recovery_error("goal_unknown") from None
        if (not isinstance(goal, dict) or goal.get("threadId", self.tid) != self.tid
                or "goal" not in goal or goal["goal"] is not None):
            raise self._recovery_error("goal_not_clear")
        self._check_recovery_owner(tracker)

    def _check_recovery_owner(self, tracker: _TurnTracker, *, sending: bool = False) -> None:
        self._check_stop()
        client = self.client
        with client._state_lock:
            conflict = (client._conn is not self.bound_connection or tracker.recovery_changed
                        or tracker.turn_id or tracker.done.is_set() or not tracker.checking_recovery
                        or client._turns_by_thread.get(self.tid) is not tracker
                        or self.tid in client._compactions_by_thread
                        or any(_lane_key(req.method, req.params) == self.tid for req in client._open_requests.values()))
            if not conflict and sending:
                tracker.checking_recovery = False
        if conflict:
            raise self._recovery_error("ownership_changed")

    def _admit_turn(self, thread: Any) -> str:
        """Wait outside the reader, with the existing seat, session and writer fences still held.

        Only an identified working turn with an active native goal can be adopted. In particular,
        a turn with no items could be a just-started compaction. Never steer it speculatively.
        """
        deadline = time.monotonic() + max(1, self.kw["timeout"])
        failures, delay = 0, 1
        while True:
            self._check_stop()
            if time.monotonic() >= deadline:
                raise self._unverified("admission_timeout")
            state = occupancy(thread, self.tid)
            activity = "status.thread_check"
            if state == "idle":
                # A continuation can race the tiny idle gap before an autonomous goal child.
                goal = self._native_goal() if self.kw["observe_continuation"] else False
                if goal is False:
                    return ""
                if goal is None:
                    state = "unknown"
                else:
                    activity = "status.goal_observing"
            elif state == "active":
                active = working_turn(thread)
                if (active and not self.slash and not self.kw["output_schema"] and not self.kw["attachment_inputs"]
                        and self._native_goal() is True):
                    return active
                compact = any(has_item(tr, "contextCompaction") for tr in thread["turns"]
                              if isinstance(tr, dict) and tr.get("status") == "inProgress")
                activity = "status.compact_wait" if compact else "status.queued_waiting"
            failures = failures + 1 if state == "unknown" else 0
            if failures >= 3:
                raise self._unverified("thread_state_unknown")
            self._status(t(activity, self.locale), "waiting")
            for _ in range(delay * 2):
                self._check_stop()
                if time.monotonic() >= deadline:
                    raise self._unverified("admission_timeout")
                time.sleep(0.5)
            delay = min(30, delay * 2)
            thread = self._read_snapshot()

    def _coordinate_turn(self) -> Dict[str, Any]:
        active = ""
        thread = self.thread_obj if isinstance(self.thread_obj, dict) else {}
        # All managed chat sends require a verified runtime state, including the first send
        # after a worker restart. Standalone slash RPCs can run on older servers without status.
        managed = self.kw["compaction_strategy"] is not None and not self.slash
        turns = thread.get("turns", [])
        busy_hint = not isinstance(turns, list) or any(
            isinstance(tr, dict) and tr.get("status") == "inProgress" for tr in turns)
        if self.resumed and system_error(thread):
            self._begin_recovery(thread)
        elif self.resumed and (managed or "status" in thread or self.kw["observe_continuation"] or busy_hint):
            active = self._admit_turn(thread)
        try:
            return self._run_tracked_turn(active)
        except TurnExecutionError as exc:
            cause = exc.__cause__
            if (self.recovery or exc.outcome_unknown or self.slash or not isinstance(cause, CodexRpcRejectedError)
                    or cause.method not in ("turn/start", "turn/steer")
                    or not re.search(r"ActiveTurnNotSteerable\s*\{\s*turn_kind:\s*Compact\s*\}", cause.rpc_message)):
                raise
        # Explicit negative ACK only. Discard the old tracker before probing to isolate unrelated
        # events. Re-admit once, including the lease/cancellation hook, without replaying a slash RPC.
        return self._run_tracked_turn(self._admit_turn(self._read_snapshot()))

    def _join_goal(self, tracker: _TurnTracker, active: str) -> Dict[str, Any]:
        # Close the snapshot/subscription gap before binding to an autonomous turn.
        thread = self._read_snapshot()
        if (occupancy(thread, self.tid) != "active" or working_turn(thread) != active
                or tracker.done.is_set() or (tracker.turn_id and tracker.turn_id != active)):
            raise self._unverified("goal_changed")
        self._check_stop()
        self._status(t("status.goal_observing", self.locale), "goal")
        if not self.kw["observe_continuation"]:
            result = self._mutating_request("turn/steer", {
                "threadId": self.tid, "expectedTurnId": active,
                "input": [{"type": "text", "text": redact_text(self.prompt)}],
            }, 15.0, lost="ACK lost / transport error")
            if result.get("turnId") != active:
                raise self._unverified("steer_ack_mismatch")
        return {"turnId": active}

    def _run_tracked_turn(self, active: str = "") -> Dict[str, Any]:
        client, kw, tid = self.client, self.kw, self.tid
        tracker = _TurnTracker(
            tid, on_delta=kw["on_delta"], on_thinking=kw["on_thinking"], on_status=kw["on_status"],
            goal_mode=bool(active or kw["goal_mode"]), budget_tokens=kw["budget_tokens"], on_goal_event=kw["on_goal_event"],
            on_turn_started=kw["on_turn_started"], on_server_request=kw["on_server_request"], interview=self.interview,
        )
        primary_exc: Optional[BaseException] = None
        if active:
            tracker.turn_id = active
        tracker.checking_recovery = bool(self.recovery)
        client._register(tracker, client._turns_by_thread)
        try:
            observing = bool(active and kw["observe_continuation"])
            if active:
                turn_res, used_native_review = self._join_goal(tracker, active), False
            elif self.recovery:
                with client._admission(tid, control=True):
                    self._verify_recovery(tracker)
                    turn_res, used_native_review = self._send_turn(tracker)
            else:
                turn_res, used_native_review = self._send_turn(tracker)
            turn_obj = turn_res.get("turn") if isinstance(turn_res.get("turn"), dict) else {}
            turn_id = str(turn_obj.get("id") or turn_res.get("turnId") or "")
            with client._state_lock:
                foreign = client._turns_by_id.get(turn_id, tracker) is not tracker
                if self.recovery and (
                        foreign or not isinstance(turn_obj.get("id"), str) or not turn_id.strip()
                        or turn_res.get("turnId", turn_id) != turn_id or turn_res.get("threadId", tid) != tid
                        or any(turn_id == prior for prior, _ in self.recovery)
                        or (tracker.turn_id and tracker.turn_id != turn_id)):
                    raise self._recovery_error("invalid_ack", sent=True)
                if foreign:
                    raise self._unverified()
                # The reader may already have observed the next native goal turn.
                # A late ACK belongs to the original send, not to the current child.
                superseded = bool(tracker.turn_id and tracker.turn_id != turn_id)
                if not superseded:
                    tracker.turn_id = turn_id
                if turn_id:
                    client._turns_by_id[turn_id] = tracker
                    if turn_id not in tracker.turn_ids:
                        tracker.turn_ids.append(turn_id)
            self.release_admission()
            if self.recovery:
                logger.info("thread_recovery status=systemError result=accepted last=failed goal=none sent=True")
            # I7: only a confirmed start or steer carried the projection. Passive observation
            # and native review carry no room history.
            if not (observing or used_native_review) and kw["on_context_delivered"] is not None:
                kw["on_context_delivered"]()
            if kw["on_turn_started"] is not None and not superseded:
                kw["on_turn_started"](tid, turn_id)
            if self.restore_needed:
                # This RPC sets subsequent turns' defaults without changing the active turn.
                # Restore before waiting for input, including interviews that take hours.
                self.restore_needed = False
                self._set_prior_mode(restore_turn=turn_id)
            self._await_terminal(tracker, turn_id)
            result = self._result(tracker, turn_id, used_native_review)
            if observing:
                result["prompt_delivered"] = False
            return result
        except BaseException as turn_exc:
            primary_exc = turn_exc
            raise
        finally:
            tracker.detach_callbacks()
            with client._state_lock:
                if client._turns_by_thread.get(tid) is tracker:
                    client._turns_by_thread.pop(tid, None)
                for seen_tid in set([tracker.turn_id, *tracker.turn_ids]):
                    if seen_tid and client._turns_by_id.get(seen_tid) is tracker:
                        client._turns_by_id.pop(seen_tid, None)
            if self.restore_needed:
                if primary_exc is None:
                    self._set_prior_mode(restore_turn=tracker.turn_id)
                else:
                    # F09: a failed restore must never replace the original (e.g. ACK-lost) error.
                    try:
                        self._set_prior_mode(restore_turn=tracker.turn_id)
                    except Exception:
                        logger.warning(
                            "codex: restoring the collaboration mode failed after %s; keeping the original error",
                            type(primary_exc).__name__,
                            exc_info=True,
                        )

    def _send_turn(self, tracker: _TurnTracker) -> Tuple[Dict[str, Any], bool]:
        """`review/start` (native `/review`) or `turn/start`; returns the ACK and whether review ran natively."""
        kw, tid = self.kw, self.tid
        if self.slash_name == "review":
            params = self.slash.get("params")
            custom_target = params.get("review_target") if isinstance(params, dict) else None
            if isinstance(custom_target, dict) and custom_target.get("type"):
                review_target = dict(custom_target)
            else:
                review_target = ({"type": "custom", "instructions": redact_text(self.slash_arg)} if self.slash_arg
                                 else {"type": "uncommittedChanges"})
            self._status("Codex: /review (review/start)", "review")
            self._mark_mutating("review/start")
            try:
                return self.client._request("review/start", {"threadId": tid, "delivery": "inline", "target": review_target},
                                            timeout=30.0), True
            except CodexRpcRejectedError as exc:
                # Only fall back to a regular turn if the older server explicitly lacks `review/start` (-32601).
                if exc.code != _METHOD_NOT_FOUND:
                    raise TurnExecutionError(f"Codex `review/start` rejected: {exc}", thread_id=tid,
                                             outcome_unknown=False) from exc
            except Exception as exc:
                # I5: ACK loss / timeout / transport drop after `review/start` MUST NOT issue a second `turn/start`!
                raise TurnExecutionError(f"Codex `review/start` ACK lost / transport error: {exc}", thread_id=tid,
                                         outcome_unknown=True) from exc
        turn_params: Dict[str, Any] = {
            "threadId": tid,
            "input": [{"type": "text", "text": redact_text(self.prompt)}, *(kw["attachment_inputs"] or [])],
        }
        if kw["output_schema"]:
            turn_params["outputSchema"] = kw["output_schema"]
        if self.slash.get("skill_path"):
            turn_params["input"].append({"type": "skill", "name": self.slash["skill_name"], "path": self.slash["skill_path"]})
        if self.resolved_model:
            turn_params["model"] = self.resolved_model
        if self.clean_effort:
            turn_params["effort"] = self.clean_effort
        if self.interview_mode:
            turn_params["collaborationMode"] = self.interview_mode
        if kw["workspace_path"]:
            turn_params["cwd"] = kw["workspace_path"]
        self._mark_mutating("turn/start")
        if self.recovery:
            self._check_recovery_owner(tracker, sending=True)
        self.restore_needed = self.interview
        try:
            pin = {"expected_connection": self.bound_connection} if self.recovery else {}
            return self.client._request("turn/start", turn_params, timeout=30.0, **pin), False
        except CodexRpcRejectedError as exc:
            self.restore_needed = False
            raise TurnExecutionError(f"Codex `turn/start` rejected: {exc}", thread_id=tid, outcome_unknown=False) from exc
        except Exception as exc:
            if self.recovery:
                raise self._recovery_error("ack_unknown", sent=True) from exc
            raise TurnExecutionError(f"Codex `turn/start` ACK lost / transport error: {exc}", thread_id=tid,
                                     outcome_unknown=True) from exc

    @staticmethod
    def _partial(text: str, limit: int) -> str:
        return truncate_text(redact_text(text), limit) if text else ""

    def _await_terminal(self, tracker: _TurnTracker, turn_id: str) -> None:
        """Wait for the turn's terminal frame: progress-aware deadlines, Stop with a grace window."""
        client, kw, tid = self.client, self.kw, self.tid
        timeout, idle_timeout, max_timeout = kw["timeout"], kw["idle_timeout"], kw["max_timeout"]
        eff_timeout = max(1, int(timeout))
        unlimited_idle = idle_timeout is not None and int(idle_timeout) <= 0
        eff_idle = 0 if unlimited_idle else max(1, min(int(idle_timeout), eff_timeout))
        unlimited_timeout = max_timeout is not None and int(max_timeout) == 0
        eff_max_timeout = 0 if unlimited_timeout else (max(eff_timeout, int(max_timeout)) if max_timeout is not None else eff_timeout)
        start_wait_ts = time.monotonic()
        soft_deadline = start_wait_ts + float(eff_timeout)
        hard_deadline = float("inf") if unlimited_timeout else start_wait_ts + float(eff_max_timeout)
        last_loop_ts = start_wait_ts
        tracker.touch()
        stop_grace_started: Optional[float] = None
        last_interrupt_turn = ""
        last_interrupt_sent = 0.0
        while not tracker.done.wait(timeout=0.5):
            now = time.monotonic()
            dt = max(0.0, now - last_loop_ts)
            last_loop_ts = now
            if tracker.awaiting_user_input > 0:
                # Waiting on user approval / `/grill-me` input MUST NOT consume turn deadline or idle budget.
                soft_deadline += dt
                if not unlimited_timeout:
                    hard_deadline += dt
                tracker.touch()
                continue
            if self._cancel_requested() or tracker.stop_requested_turn:
                tracker.detach_callbacks()
                if stop_grace_started is None:
                    stop_grace_started = now
                active_turn = tracker.turn_id or turn_id
                if active_turn and (last_interrupt_turn != active_turn or now - last_interrupt_sent >= 2.0):
                    last_interrupt_turn = active_turn
                    last_interrupt_sent = now
                    threading.Thread(target=client.interrupt_turn, args=(tid, active_turn), daemon=True,
                                     name=f"{THREAD_PREFIX}-stop").start()
                if now - stop_grace_started >= client._stop_grace_seconds:
                    raise TurnCancelledError(
                        t(Msg.CANCELLED, self.locale), partial_text=self._partial(tracker.final_text(), 120_000),
                        partial_thinking=self._partial(tracker.final_thinking(), 16_000), thread_id=tid,
                        turn_id=active_turn, outcome_unknown=True, usage=tracker.usage_snapshot(),
                    )
            active_idle_limit = (
                float("inf") if unlimited_idle
                else (min(1800.0, float(eff_idle) * 2.0)
                      if ((unlimited_timeout or eff_max_timeout > eff_timeout) and tracker.active_commands > 0)
                      else float(eff_idle))
            )
            if now > soft_deadline and (unlimited_timeout or soft_deadline < hard_deadline):
                if (now - tracker.last_activity) <= active_idle_limit:
                    step_ext = min(1800.0, max(float(eff_timeout) * 0.5, 1.0))
                    soft_deadline = (now + step_ext) if unlimited_timeout else min(hard_deadline, now + step_ext)
                    elapsed_m = max(1, int(round((now - start_wait_ts) / 60.0)))
                    cap_txt = "unlimited" if unlimited_timeout else f"max {max(1, int(round(eff_max_timeout / 60.0)))}m"
                    st_cb = tracker.status_callback()
                    if st_cb is not None:
                        try:
                            st_cb(f"Codex: active · timeout extended ({elapsed_m}m / {cap_txt})")
                        except Exception:
                            if _LOG_LIMITER.allow("Codex wait status callback failed"):
                                logger.debug("Codex wait status callback failed", exc_info=True)
            timed_out_idle = (now - tracker.last_activity) > active_idle_limit
            timed_out_total = (now > soft_deadline) and not (timed_out_idle and (unlimited_timeout or now <= hard_deadline))
            if timed_out_total or timed_out_idle:
                tracker.detach_callbacks()
                effective_limit_s = (int(round(max(eff_timeout, now - start_wait_ts))) if timed_out_total
                                     else int(round(active_idle_limit)))
                reason = (t(Msg.TIMEOUT_TOTAL, self.locale, timeout=effective_limit_s) if timed_out_total
                          else t(Msg.TIMEOUT_IDLE, self.locale, idle=effective_limit_s))
                timed_out_turn = tracker.turn_id or turn_id
                try:
                    if timed_out_turn and tracker.turn_in_flight:
                        client._request("turn/interrupt", {"threadId": tid, "turnId": timed_out_turn}, timeout=5.0)
                        tracker.done.wait(timeout=2.0)
                except Exception:
                    logger.debug("Codex turn/interrupt after timeout failed", exc_info=True)
                if tracker.done.is_set() and tracker.terminal_status == "completed" and not tracker.error:
                    return
                raise TurnTimeoutError(
                    reason, partial_text=self._partial(tracker.final_text(), 120_000),
                    partial_thinking=self._partial(tracker.final_thinking(), 16_000), thread_id=tid,
                    turn_id=timed_out_turn,
                    outcome_unknown=(tracker.terminal_turn_id != timed_out_turn
                                     or tracker.terminal_status not in ("failed", *_STOPPED_STATUSES)),
                    usage=tracker.usage_snapshot(),
                )

    def _result(self, tracker: _TurnTracker, turn_id: str, used_native_review: bool) -> Dict[str, Any]:
        tid = self.tid
        text = tracker.final_text()
        if self.slash_notes:
            prefix = "\n".join(self.slash_notes)
            text = f"{prefix}\n\n{text}".strip() if text else prefix
        redacted_text = redact_text(text)
        redacted_thinking = self._partial(tracker.final_thinking(), 16_000)
        final_turn = tracker.turn_id or turn_id
        stopped = tracker.terminal_status in _STOPPED_STATUSES
        stop_confirmed = bool(
            (tracker.stop_requested_turn and (not tracker.terminal_turn_id or tracker.stop_requested_turn == tracker.terminal_turn_id))
            or self._cancel_requested()
        )
        if stopped and stop_confirmed and not tracker.budget_exceeded:
            raise TurnCancelledError(t(Msg.CANCELLED, self.locale), partial_text=redacted_text,
                                     partial_thinking=redacted_thinking, thread_id=tid, turn_id=final_turn,
                                     usage=tracker.usage_snapshot())
        limited = (isinstance(tracker.error_info, str) and tracker.error_info in USAGE_LIMIT_ERROR_INFOS
                   and tracker.error_info not in SPEND_LIMIT_ERROR_INFOS)
        failure = {"partial_text": redacted_text, "partial_thinking": redacted_thinking, "thread_id": tid,
                   "recent_items": tuple(tracker.recent_items),
                   "turn_id": final_turn, "error_info": tracker.error_info, "usage": tracker.usage_snapshot(),
                   "rate_limits": self.client._read_rate_limits() if limited else self.client.rate_limits()}
        if stopped and not tracker.budget_exceeded:
            err_msg = tracker.error or "Codex turn interrupted"
            raise CodexTurnError(f"Codex turn interrupted: {err_msg}" if "interrupt" not in err_msg.lower() else err_msg,
                                 terminal_status="interrupted", **failure)
        if tracker.terminal_status == "failed" or (tracker.error and not (stopped and tracker.budget_exceeded)):
            raise CodexTurnError(
                f"Codex turn failed: {tracker.error or 'failed'}", terminal_status="error",
                outcome_unknown=(tracker.terminal_status not in ("failed", "completed")
                                 or (tracker.goal_mode and tracker.terminal_status == "completed"
                                     and not tracker.goal_cleared and str((tracker.goal_state or {}).get("status")
                                                                        or "").lower() not in _HALTED_CODEX_GOAL_STATUSES)),
                **failure,
            )
        if used_native_review and (tracker.terminal_status != "completed" or not tracker.review_text
                                   or tracker.review_conflict):
            invalid = TurnExecutionError(t("provider.invalid_result", self.locale, provider="Codex /review"),
                                         partial_text=redacted_text, partial_thinking=redacted_thinking,
                                         thread_id=tid, turn_id=final_turn, outcome_unknown=True,
                                         usage=tracker.usage_snapshot())
            invalid.pause_autopilot = True
            raise invalid
        if self.interview:
            with tracker.input_lock:
                if (tracker.terminal_status != "completed" or not tracker.answered_batches
                        or tracker.answered_batches != tracker.question_batches):
                    raise TurnExecutionError(t(Msg.INTERVIEW_INCOMPLETE, self.locale), partial_text=redacted_text,
                                             thread_id=tid, turn_id=final_turn)
        return {
            "transport": self.transport,
            "thread_id": tid,
            "turn_id": final_turn,
            "turns_completed": tracker.turns_completed or (1 if redacted_text else 0),
            "model": tracker.rerouted_model or self.resolved_model or MODEL_FALLBACK,
            **({"requested_model": tracker.requested_model, "model_reroute_reason": tracker.reroute_reason}
               if tracker.rerouted_model else {}),
            "effort": self.clean_effort,
            "thinking": redacted_thinking,
            "response": redacted_text,
            "goal_state": dict(tracker.goal_state) if tracker.goal_state else None,
            "goal_cleared": tracker.goal_cleared,
            "usage": tracker.usage_snapshot(),
            "diff": tracker.latest_diff,
            "plan": tracker.latest_plan,
            "rate_limits": tracker.rate_limits,
            "prompt_delivered": (not used_native_review),
            **({"answered_question_batches": tracker.answered_batches} if self.interview else {}),
        }


def _extract_item_text(item: Dict[str, Any]) -> str:
    if isinstance(item.get("text"), str) and item["text"].strip():
        return item["text"].strip()
    content = item.get("content")
    if isinstance(content, list):
        parts: List[str] = []
        for block in content:
            if isinstance(block, dict) and isinstance(block.get("text"), str):
                parts.append(block["text"])
        return "".join(parts).strip()
    return ""


def _run_exec_process(
    cmd: List[str], cwd: Optional[str], clean_prompt: str, timeout: int, thread_id: Optional[str],
    cancellation_requested: Optional[Callable[[], bool]],
    on_proc_started: Optional[Callable[[subprocess.Popen], None]],
    on_proc_finished: Optional[Callable[[subprocess.Popen], None]],
) -> Tuple[int, str, str]:
    """Drain both pipes while the process is running, and always reap its process group."""
    proc = subprocess.Popen(
        cmd,
        cwd=cwd,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=child_seat_env(DRIVER),
        **popen_group_kwargs(),
    )
    if on_proc_started is not None:
        on_proc_started(proc)
    stdout_buf: List[str] = []
    stderr_buf: List[str] = []
    def _drain(stream: Any, dest: List[str]) -> None:
        try:
            if stream is not None:
                dest.append(stream.read())
        except Exception:
            logger.debug("Codex exec stream drain stopped on error", exc_info=True)
    t_out = threading.Thread(target=_drain, args=(proc.stdout, stdout_buf), daemon=True)
    t_err = threading.Thread(target=_drain, args=(proc.stderr, stderr_buf), daemon=True)
    t_out.start()
    t_err.start()
    try:
        if proc.stdin is not None:
            try:
                proc.stdin.write(clean_prompt)
                proc.stdin.close()
            except OSError:
                logger.debug("could not write the prompt to codex exec stdin", exc_info=True)
        deadline = time.monotonic() + max(1.0, float(timeout))
        cancelled = False
        timed_out = False
        while proc.poll() is None:
            if cancellation_requested is not None and cancellation_requested():
                cancelled = True
                terminate_tree(proc, grace=1.5)
                break
            if time.monotonic() > deadline:
                timed_out = True
                terminate_tree(proc, grace=1.5)
                break
            time.sleep(0.15)
        if not cancelled and cancellation_requested is not None and cancellation_requested():
            cancelled = True
    finally:
        # Also reaps leftover process-group members after the leader exited (F01).
        terminate_tree(proc, grace=1.0)
        t_out.join(timeout=1.0)
        t_err.join(timeout=1.0)
        if on_proc_finished is not None:
            on_proc_finished(proc)
    raw_stdout = "".join(stdout_buf)
    raw_stderr = "".join(stderr_buf)
    if cancelled:
        raise TurnCancelledError(
            t(Msg.CANCELLED, current_locale()),
            partial_text=truncate_text(redact_text(raw_stdout.strip()), 120_000) if raw_stdout.strip() else "",
            thread_id=thread_id or "",
        )
    if timed_out:
        raise TurnTimeoutError(
            t(Msg.TIMEOUT_TOTAL, current_locale(), timeout=int(timeout)),
            partial_text=truncate_text(redact_text(raw_stdout.strip()), 120_000) if raw_stdout.strip() else "",
            thread_id=thread_id or "",
            outcome_unknown=True,
        )
    return proc.returncode, raw_stdout, raw_stderr


def run_codex_exec_fallback(
    prompt: str,
    *,
    workspace_path: str = "",
    thread_id: Optional[str] = None,
    model: Optional[str] = None,
    effort: Optional[str] = None,
    sandbox: str = "workspace-write",
    timeout: int = 300,
    codex_bin: Optional[str] = None,
    cancellation_requested: Optional[Callable[[], bool]] = None,
    on_proc_started: Optional[Callable[[subprocess.Popen], None]] = None,
    on_proc_finished: Optional[Callable[[subprocess.Popen], None]] = None,
    mcp_profile: str = "lean",
    model_context_window: Optional[int] = None,
) -> Dict[str, Any]:
    binary = codex_bin or find_codex_bin()
    if not binary:
        raise RuntimeError("Codex CLI (`codex`) not found on PATH.")
    if sandbox != "danger-full-access":
        policy = resolve_codex_access_policy("read-only" if sandbox == "read-only" else "workspace-edit")
        raise PermissionError(t(policy["reason_key"], current_locale()))
    if cancellation_requested is not None and cancellation_requested():
        raise TurnCancelledError(t(Msg.CANCELLED, current_locale()), thread_id=thread_id or "")
    thread_id = validate_resume_id(thread_id, LABEL) or None
    clean_prompt = redact_text(prompt)
    cwd = workspace_path if workspace_path and Path(workspace_path).is_dir() else None

    with tempfile.TemporaryDirectory(prefix=EXEC_TMP_PREFIX) as tmp_dir:
        out_file = Path(tmp_dir) / "last_message.txt"
        if thread_id:
            cmd = [
                binary,
                "exec",
                "resume",
                "--skip-git-repo-check",
                "-c",
                f'sandbox_mode="{sandbox}"',
                "-o",
                str(out_file),
            ]
            transport = TRANSPORT_EXEC_RESUME
        else:
            cmd = [binary, "exec", "--skip-git-repo-check", "--sandbox", sandbox, "-o", str(out_file)]
            if cwd:
                cmd.extend(["-C", cwd])
            transport = TRANSPORT_EXEC
        if model:
            cmd.extend(["-m", model])
        if effort and effort.lower() in _VALID_EFFORTS:
            cmd.extend(["-c", f'model_reasoning_effort="{effort.lower()}"'])
        window = _window_override(model_context_window)
        if window is not None:
            cmd.extend(["-c", f"model_context_window={window}"])
        cmd.extend(build_codex_mcp_override_args(mcp_profile))
        if thread_id:
            cmd.append(thread_id)
        cmd.append("-")

        returncode, raw_stdout, raw_stderr = _run_exec_process(
            cmd, cwd, clean_prompt, timeout, thread_id, cancellation_requested, on_proc_started, on_proc_finished,
        )
        text = ""
        if out_file.is_file():
            try:
                text = out_file.read_text(encoding="utf-8", errors="replace").strip()
            except OSError:
                logger.debug("Could not read the Codex exec last message", exc_info=True)
        if not text:
            text = raw_stdout.strip()
        if returncode != 0:
            err_msg = redact_text(raw_stderr)[:600]
            if thread_id and is_session_not_found_error(err_msg, expected_session_id=thread_id):
                raise SessionResumeError(t("error.session_not_found", None, provider=LABEL, id=thread_id, detail=err_msg))
            raise TurnExecutionError(
                f"codex exec exited {returncode}: {err_msg or 'no output'}",
                partial_text=truncate_text(redact_text(text), 120_000) if text else "",
                thread_id=thread_id or "",
                terminal_status="error",
                exit_code=returncode,
            )
        if not text:
            # Exit zero alone is not evidence of a completed reply. The provider may have acted.
            raise TurnExecutionError(t("error.exec_empty", current_locale()), thread_id=thread_id or "",
                                     exit_code=returncode, outcome_unknown=True)
        return {
            "transport": transport,
            "thread_id": thread_id or "",
            "turn_id": "",
            "model": model or MODEL_FALLBACK,
            "effort": effort or "",
            "thinking": "",
            "response": redact_text(text),
            "prompt_delivered": True,
        }


@dataclass
class _AdapterTurn:
    """One dispatch across both transports. Only new work may switch transports before a send."""

    adapter: CodexAdapter
    client: CodexAppServerClient
    prompt: str
    workspace_path: str
    model: Optional[str]
    effort: Optional[str]
    sandbox: str
    timeout: int
    mcp_profile: str
    model_context_window: Optional[int]
    room_id: str
    seat: str
    run_id: str
    bound_thread_id: Optional[str]
    on_session_bound: Optional[Callable[[str, str], None]]
    on_mutating_send: Optional[Callable[[str], None]]
    on_turn_started: Optional[Callable[[str, str], None]]
    on_context_delivered: Optional[Callable[[], None]]
    cancellation_requested: Optional[Callable[[], bool]]
    needs_admission: bool
    sent: bool = False
    authority_failed: bool = False

    def bind(self, thread_id: str, transport: str) -> None:
        if self.on_session_bound is not None:
            try:
                self.on_session_bound(thread_id, transport)
            except Exception:
                self.authority_failed = True
                raise
        self.bound_thread_id = thread_id
        if thread_id:
            with self.adapter._profile_client_lock:
                self.adapter._thread_profiles[thread_id] = self.mcp_profile

    def before_send(self, method: str) -> None:
        # The journal/fence hook must commit before a wire send on either transport.
        if self.on_mutating_send is not None:
            try:
                self.on_mutating_send(method)
            except Exception:
                self.authority_failed = True
                raise
        self.sent = True

    def started(self, thread_id: str, turn_id: str) -> None:
        self.sent = True
        if thread_id and turn_id:
            self.adapter.register_active_turn(
                room_id=self.room_id, seat_handle=self.seat or DEFAULT_SEAT, run_id=self.run_id,
                thread_id=thread_id, turn_id=turn_id, mcp_profile=self.mcp_profile,
            )
            if self.cancellation_requested is not None and self.cancellation_requested():
                # Stop may predate registration. Keep the reader free to handle the interrupt ACK.
                threading.Thread(target=self.client.interrupt_turn, args=(thread_id, turn_id),
                                 daemon=True, name=f"{THREAD_PREFIX}-late-stop").start()
        if self.on_turn_started is not None:
            self.on_turn_started(thread_id, turn_id)

    def can_fallback(self, exc: Exception) -> bool:
        """Keep authoritative failures intact. Never replay a possible or confirmed send."""
        from concile.execution_ledger import LeaseError

        if isinstance(exc, (LeaseError, TurnExecutionError, CodexRpcRejectedError, TurnTimeoutError,
                            SessionResumeError, SessionWriterConflict, TurnCancelledError)):
            return False
        if self.sent:
            try:
                exc.outcome_unknown = True  # type: ignore[attr-defined]  # preserve the original exception type
            except Exception:
                logger.debug("Could not mark the Codex app-server error as outcome-unknown", exc_info=True)
            return False
        return not (self.authority_failed or isinstance(exc, TimeoutError) or getattr(exc, "outcome_unknown", False))

    @property
    def exec_key(self) -> str:
        return f"{self.room_id}:{self.seat or DEFAULT_SEAT}" if self.room_id else self.run_id

    def register_exec(self, proc: subprocess.Popen) -> None:
        key = self.exec_key
        if key:
            with self.adapter._active_lock:
                self.adapter._cancelled_exec_keys.discard(key)
                self.adapter._active_exec_procs[key] = proc

    def unregister_exec(self, proc: subprocess.Popen) -> None:
        key = self.exec_key
        if key:
            with self.adapter._active_lock:
                if self.adapter._active_exec_procs.get(key) is proc:
                    self.adapter._active_exec_procs.pop(key, None)
                    self.adapter._cancelled_exec_keys.discard(key)

    def exec_cancelled(self) -> bool:
        if self.cancellation_requested is not None and self.cancellation_requested():
            return True
        with self.adapter._active_lock:
            return self.exec_key in self.adapter._cancelled_exec_keys

    def run_exec(self) -> Dict[str, Any]:
        # Exec has no way to verify a managed resume or passively observe a goal. Enforce
        # this before recording a binding, a provider send, or a delivered projection.
        if self.needs_admission:
            raise TurnExecutionError(t("error.thread_unverified", current_locale()),
                                     thread_id=self.bound_thread_id or "", outcome_unknown=True)
        supervised = bool(self.room_id or self.run_id or self.on_session_bound or self.on_mutating_send)
        if supervised:
            if not self.bound_thread_id or not self.on_session_bound or not self.on_mutating_send:
                raise RuntimeError(t(Msg.EXEC_SESSION_REQUIRED, current_locale()))
            self.bind(self.bound_thread_id, TRANSPORT_EXEC_RESUME)
        self.before_send(EXEC_SEND_METHOD)
        try:
            result = run_codex_exec_fallback(
                self.prompt, workspace_path=self.workspace_path, thread_id=self.bound_thread_id,
                model=self.model, effort=self.effort, sandbox=self.sandbox, timeout=self.timeout,
                codex_bin=self.adapter._codex_bin, cancellation_requested=self.exec_cancelled,
                on_proc_started=self.register_exec, on_proc_finished=self.unregister_exec,
                mcp_profile=self.mcp_profile, model_context_window=self.model_context_window,
            )
            if self.on_context_delivered is not None:
                self.on_context_delivered()
            return result
        except TurnCancelledError:
            raise
        except Exception as exc:
            if supervised and not (isinstance(exc, TurnExecutionError) and exc.outcome_unknown):
                # Even if the process exits with an error, resume may already have done work.
                raise TurnExecutionError(
                    str(exc), partial_text=getattr(exc, "partial_text", ""),
                    thread_id=self.bound_thread_id or "", outcome_unknown=True,
                ) from exc
            raise


class CodexAdapter:
    """High-level Codex seat driver: `app-server` primary with `codex exec` fallback.

    One adapter per Codex instance: it owns the app-server clients (lean / full MCP profile), the active-turn
    registry that steering and Stop resolve against, and the model cache. Seats reach it through the native
    `providers.codex.session.CodexSeatSession`; its capabilities are declared by the driver, not by flags here.
    """

    def __init__(
        self,
        codex_bin: Optional[str] = None,
        prefer_app_server: bool = True,
        *,
        approval_bridge_enabled: bool = True,
    ) -> None:
        self._codex_bin = codex_bin
        self._prefer_app_server = prefer_app_server
        self._approval_bridge_enabled = bool(approval_bridge_enabled)
        self._client = CodexAppServerClient(
            codex_bin=codex_bin,
            approval_bridge_enabled=self._approval_bridge_enabled,
            mcp_profile="lean",
        )
        self._full_client: Optional[CodexAppServerClient] = None
        self._profile_client_lock = threading.Lock()
        self._thread_profiles: Dict[str, str] = {}
        # Keyed by `(room_id, seat_handle, run_id)` so multiple Codex seats in one room never collide.
        self._active_entries: Dict[Tuple[str, str, str], Dict[str, str]] = {}
        self._active_exec_procs: Dict[str, subprocess.Popen] = {}
        self._cancelled_exec_keys: set[str] = set()
        self._active_lock = threading.Lock()
        self._models_cache: Optional[Tuple[float, List[Dict[str, Any]]]] = None
        self._models_cache_ok = False
        self._cache_lock = threading.Lock()
        self._models_fetch_lock = threading.Lock()

    def _client_for_profile(self, mcp_profile: str = "lean") -> CodexAppServerClient:
        norm = "full" if str(mcp_profile or "lean").strip().lower() == "full" else "lean"
        if norm != "full":
            return self._client
        with self._profile_client_lock:
            if self._full_client is None:
                self._full_client = CodexAppServerClient(
                    codex_bin=self._codex_bin,
                    approval_bridge_enabled=self._approval_bridge_enabled,
                    mcp_profile="full",
                )
            return self._full_client

    def register_active_turn(
        self,
        *,
        room_id: str,
        seat_handle: str,
        run_id: str,
        thread_id: str,
        turn_id: str,
        mcp_profile: str = "lean",
    ) -> None:
        key = (str(room_id or ""), str(seat_handle or ""), str(run_id or ""))
        with self._active_lock:
            self._active_entries[key] = {
                "room_id": key[0],
                "seat_handle": key[1],
                "run_id": key[2],
                "thread_id": str(thread_id or ""),
                "turn_id": str(turn_id or ""),
                "mcp_profile": "full" if str(mcp_profile or "lean").strip().lower() == "full" else "lean",
            }

    def unregister_active_turn(self, *, room_id: str, seat_handle: str, run_id: str) -> None:
        key = (str(room_id or ""), str(seat_handle or ""), str(run_id or ""))
        with self._active_lock:
            self._active_entries.pop(key, None)

    def is_available(self) -> bool:
        return bool(self._codex_bin or find_codex_bin())

    def supports_structured_interview(self) -> bool:
        return bool(self._prefer_app_server and self._client.supports_structured_interview())

    def _client_for_thread(self, thread_id: str) -> CodexAppServerClient:
        with self._profile_client_lock:
            prof = self._thread_profiles.get(str(thread_id or ""), "lean")
        return self._client_for_profile(prof)

    def is_thread_unloaded(self, thread_id: str, model: str, mcp_profile: str) -> bool:
        """Only an exact cold thread can apply a fresh window on the upcoming resume."""
        client = self._client_for_profile(mcp_profile)
        try:
            thread = client.read_thread(thread_id, include_turns=False).get("thread")
        except Exception:
            logger.debug("Codex cold thread check unavailable", exc_info=True)
            return False
        return bool(isinstance(thread, dict) and thread.get("id") == thread_id and thread.get("model") == model
                    and isinstance(thread.get("status"), dict) and thread["status"].get("type") == "notLoaded")

    def set_approval_bridge_enabled(self, enabled: bool) -> None:
        self._approval_bridge_enabled = bool(enabled)
        self._client._approval_bridge_enabled = bool(enabled)
        with self._profile_client_lock:
            full = self._full_client
        if full is not None:
            full._approval_bridge_enabled = bool(enabled)

    def resolve_access_policy(self, access_mode: str) -> Dict[str, Any]:
        return resolve_codex_access_policy(access_mode, approval_bridge_enabled=self._approval_bridge_enabled)

    def health(self) -> Dict[str, Any]:
        binary = self._codex_bin or find_codex_bin()
        return {
            "available": bool(binary),
            "binary": binary,
            "app_server_connected": self._client.is_connected(),
            "prefer_app_server": self._prefer_app_server,
        }

    def _cache_fresh_locked(self) -> bool:
        if self._models_cache is None:
            return False
        ttl = 300.0 if self._models_cache_ok else 30.0
        return time.monotonic() - self._models_cache[0] < ttl

    def list_models(self, *, force_refresh: bool = False) -> List[Dict[str, Any]]:
        with self._cache_lock:
            if not force_refresh and self._cache_fresh_locked():
                return self._models_cache[1]  # type: ignore[index]
        started = time.monotonic()
        with self._models_fetch_lock:  # single-flight: never spawn parallel app-server connects
            with self._cache_lock:
                if self._models_cache is not None and self._models_cache[0] >= started:
                    return self._models_cache[1]
                if not force_refresh and self._cache_fresh_locked():
                    return self._models_cache[1]  # type: ignore[index]
            models: List[Dict[str, Any]] = []
            if self._prefer_app_server and self.is_available():
                try:
                    models = self._client.list_models()
                except Exception:
                    logger.debug("Codex model listing failed; reporting no models", exc_info=True)
                    models = []
            result = models or list(_FALLBACK_MODELS)
            with self._cache_lock:
                self._models_cache = (time.monotonic(), result)
                self._models_cache_ok = bool(models)
            return result

    def get_goal(self, thread_id: str) -> Dict[str, Any]:
        return self._client_for_thread(thread_id).get_goal(thread_id)

    def set_goal(
        self,
        thread_id: str,
        *,
        objective: Optional[str] = None,
        status: Optional[str] = None,
        token_budget: Optional[int] = None,
        origin: str = "user",
    ) -> Dict[str, Any]:
        return self._client_for_thread(thread_id).set_goal(
            thread_id,
            objective=objective,
            status=status,
            token_budget=token_budget,
            origin=origin,
        )

    def clear_goal(self, thread_id: str, *, origin: str = "user") -> Dict[str, Any]:
        return self._client_for_thread(thread_id).clear_goal(thread_id, origin=origin)

    def read_thread(self, thread_id: str, *, include_turns: bool = True) -> Dict[str, Any]:
        return self._client_for_thread(thread_id).read_thread(thread_id, include_turns=include_turns)

    def list_turns(self, thread_id: str, *, cursor: Optional[str] = None) -> Dict[str, Any]:
        return self._client_for_thread(thread_id).list_turns(thread_id, cursor=cursor)

    def fork_thread(self, thread_id: str, *, model_context_window: Optional[int] = None) -> Dict[str, Any]:
        return self._client_for_thread(thread_id).fork_thread(thread_id, model_context_window=model_context_window)

    def list_skills(self, workspace_path: str = "") -> List[Dict[str, Any]]:
        try:
            return self._client.list_skills(workspace_path)
        except Exception:
            logger.debug("Codex skill listing failed; reporting no skills", exc_info=True)
            return []

    def run_turn(
        self,
        prompt: str,
        *,
        room_id: str = "",
        seat_handle: str = "",
        run_id: str = "",
        run_key: str = "",
        workspace_path: str = "",
        thread_id: Optional[str] = None,
        model: Optional[str] = None,
        effort: Optional[str] = None,
        sandbox: str = "workspace-write",
        access_mode: Optional[str] = None,
        timeout: int = 3600,
        idle_timeout: int = 900,
        max_timeout: Optional[int] = None,
        attachment_inputs: Optional[List[Dict[str, str]]] = None,
        output_schema: Optional[Dict[str, Any]] = None,
        slash_command: Optional[Dict[str, Any]] = None,
        goal_mode: bool = False,
        automatic_compact: bool = False,
        compaction_strategy: Optional[str] = None,
        model_context_window: Optional[int] = None,
        observe_continuation: bool = False,
        allow_error_recovery: bool = False,
        confirm_failed_turn: Optional[Callable[[str], bool]] = None,
        budget_tokens: Optional[int] = None,
        on_delta: Optional[DeltaCallback] = None,
        on_thinking: Optional[DeltaCallback] = None,
        on_status: Optional[StatusCallback] = None,
        on_turn_started: Optional[Callable[[str, str], None]] = None,
        cancellation_requested: Optional[Callable[[], bool]] = None,
        on_session_bound: Optional[Callable[[str, str], None]] = None,
        on_mutating_send: Optional[Callable[[str], None]] = None,
        on_goal_event: Optional[Callable[[str, Dict[str, Any]], None]] = None,
        on_context_delivered: Optional[Callable[[], None]] = None,
        on_server_request: Optional[Callable[[Dict[str, Any]], Dict[str, Any]]] = None,
        mcp_profile: str = "lean",
    ) -> Dict[str, Any]:
        norm_mcp = "full" if str(mcp_profile or "lean").strip().lower() == "full" else "lean"
        active_client = self._client_for_profile(norm_mcp)
        mode_norm = (
            access_mode.strip().lower()
            if access_mode
            else ("read-only" if sandbox == "read-only" else ("full-access" if sandbox == "danger-full-access" else "workspace-edit"))
        )
        policy = self.resolve_access_policy(mode_norm)
        if policy.get("blocked"):
            raise PermissionError(t(policy.get("reason_key") or Msg.READ_ONLY_UNAVAILABLE, current_locale()))
        effective_sandbox = map_access_to_sandbox(mode_norm)
        eff_seat = str(seat_handle or "").strip()
        if not eff_seat and run_key and ":" in run_key:
            eff_seat = run_key.rsplit(":", 1)[1]
        eff_room = str(room_id or "").strip()
        if not eff_room and run_key and ":" in run_key:
            eff_room = run_key.rsplit(":", 1)[0]
        eff_run = str(run_id or run_key or "").strip()
        attempt = _AdapterTurn(
            adapter=self, client=active_client, prompt=prompt, workspace_path=workspace_path, model=model, effort=effort,
            sandbox=effective_sandbox, timeout=timeout, mcp_profile=norm_mcp, room_id=eff_room, seat=eff_seat,
            run_id=eff_run, bound_thread_id=thread_id, on_session_bound=on_session_bound,
            model_context_window=model_context_window,
            on_mutating_send=on_mutating_send, on_turn_started=on_turn_started,
            on_context_delivered=on_context_delivered, cancellation_requested=cancellation_requested,
            # An ID supplied by the caller can have prior work in flight. A newly created thread
            # bound by this attempt has no previous operation to race.
            needs_admission=observe_continuation or (compaction_strategy is not None and bool(thread_id)),
        )
        slash_name = str((slash_command or {}).get("name") or "").strip().lower()
        native_only = bool((slash_command or {}).get("skill_path") or output_schema or attachment_inputs
                           or goal_mode or automatic_compact or slash_name in ("goal", "compact", "review", "grill-me"))
        if not self._prefer_app_server:
            if attachment_inputs:
                raise ValueError(t("attachment.target", current_locale()))
            if slash_name == "grill-me":
                raise ValueError(t(Msg.INTERVIEW_UNAVAILABLE, current_locale()))
            if native_only:
                raise RuntimeError(t("error.exec_unsupported", current_locale()))
            return attempt.run_exec()

        try:
            return active_client.run_turn(
                prompt, workspace_path=workspace_path, thread_id=thread_id, model=model, effort=effort,
                sandbox=effective_sandbox, timeout=timeout, idle_timeout=idle_timeout, max_timeout=max_timeout,
                automatic_compact=automatic_compact, compaction_strategy=compaction_strategy,
                model_context_window=model_context_window, observe_continuation=observe_continuation,
                **({"allow_error_recovery": True, "confirm_failed_turn": confirm_failed_turn}
                   if allow_error_recovery and on_mutating_send else {}),
                **({"output_schema": output_schema} if output_schema else {}),
                **({"attachment_inputs": attachment_inputs} if attachment_inputs else {}),
                slash_command=slash_command, goal_mode=goal_mode, budget_tokens=budget_tokens,
                on_delta=on_delta, on_thinking=on_thinking, on_status=on_status, on_turn_started=attempt.started,
                on_session_bound=attempt.bind, on_mutating_send=attempt.before_send, on_goal_event=on_goal_event,
                on_context_delivered=on_context_delivered,
                on_server_request=on_server_request if self._approval_bridge_enabled else None,
                cancellation_requested=cancellation_requested,
            )
        except Exception as exc:
            if not attempt.can_fallback(exc) or native_only or (model and _window_override(model_context_window) is not None):
                raise
            logger.debug("Codex app-server unavailable before send, checking exec admission", exc_info=True)
            result = attempt.run_exec()
            result["fallback_reason"] = redact_text(str(exc))[:240]
            return result
        finally:
            self.unregister_active_turn(room_id=eff_room, seat_handle=eff_seat or DEFAULT_SEAT, run_id=eff_run)

    def steer_turn(
        self,
        *,
        room_id: str,
        text: str,
        seat_handle: str = "",
        run_id: str = "",
        expected_turn_id: str = "",
    ) -> Dict[str, Any]:
        clean_room = str(room_id or "").strip()
        clean_seat = str(seat_handle or "").strip().lower()
        clean_run = str(run_id or "").strip()
        clean_expected = str(expected_turn_id or "").strip()
        with self._active_lock:
            matches = [
                dict(entry)
                for entry in self._active_entries.values()
                if entry["room_id"] == clean_room
                and (not clean_seat or entry["seat_handle"].lower() == clean_seat)
                and (not clean_run or entry["run_id"] == clean_run)
            ]
        if not matches:
            raise RuntimeError("No active in-flight Codex turn matching target to steer.")
        if len(matches) > 1:
            handles = ", ".join(sorted(f"@{m['seat_handle']}" for m in matches))
            raise ValueError(
                f"Ambiguous steer target: multiple active Codex turns in room ({handles}); specify seat_handle and run_id."
            )
        entry = matches[0]
        active_turn_id = entry.get("turn_id") or ""
        if not active_turn_id:
            raise ValueError("Active Codex turn has no confirmed turn_id yet (expectedTurnId required).")
        if clean_expected and clean_expected != active_turn_id:
            raise ValueError(
                f"Stale expectedTurnId: expected {clean_expected!r}, active turn is {active_turn_id!r}."
            )
        res = self._client_for_profile(entry.get("mcp_profile", "lean")).steer_turn(entry["thread_id"], active_turn_id, text)
        return {**res, "seat_handle": entry["seat_handle"], "run_id": entry["run_id"]}

    def steer_room(self, room_id: str, text: str) -> Dict[str, Any]:
        return self.steer_turn(room_id=room_id, text=text)

    def cancel(self, key: str) -> bool:
        clean_key = str(key or "").strip()
        if not clean_key:
            return False
        want_room, want_seat = (clean_key.rsplit(":", 1) if ":" in clean_key else (clean_key, ""))
        with self._active_lock:
            targets = [
                dict(entry)
                for entry in self._active_entries.values()
                if entry["room_id"] == want_room and (not want_seat or entry["seat_handle"].lower() == want_seat.lower())
            ]
            exec_procs = []
            for k, p in self._active_exec_procs.items():
                if (k == clean_key or (not want_seat and k.startswith(want_room + ":"))) and p.poll() is None:
                    self._cancelled_exec_keys.add(k)
                    exec_procs.append(p)
        ok = False
        for entry in targets:
            if self._client_for_profile(entry.get("mcp_profile", "lean")).interrupt_turn(entry["thread_id"], entry["turn_id"]):
                ok = True
        for proc in exec_procs:
            if terminate_tree(proc, grace=1.5):
                ok = True
        return ok

    def close(self) -> None:
        with self._active_lock:
            exec_procs = list(self._active_exec_procs.values())
            self._active_exec_procs.clear()
        for proc in exec_procs:
            if proc.poll() is None:
                terminate_tree(proc, grace=1.5)
        self._client.close()
        with self._profile_client_lock:
            full = self._full_client
            self._full_client = None
        if full is not None:
            full.close()
