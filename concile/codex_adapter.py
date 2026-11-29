"""Codex adapter: primary `codex app-server --stdio` JSON-RPC 2.0 client with `codex exec` fallback.

Verified against `codex-cli 0.171.0` v2 protocol schema:
- Live model & reasoning effort catalog via `model/list`.
- Native `model`, `effort` (`low|medium|high|xhigh|max|ultra`), `cwd`, and `sandbox`
  (`read-only`, `workspace-write`, `danger-full-access`) support.
- Live streaming via `item/agentMessage/delta` + `item/reasoning/*Delta` notifications.
- Mid-flight steering (`turn/steer`) and cancellation (`turn/interrupt`).
"""

from __future__ import annotations

import collections
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Callable, Deque, Dict, List, Optional, Tuple

from concile.codex_daemon import CodexDaemonSocket, socket_identity
from concile.i18n import current_locale, t
from concile.proc_utils import child_seat_env, popen_group_kwargs, terminate_tree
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

_VALID_SANDBOXES = frozenset({"read-only", "workspace-write", "danger-full-access"})
_VALID_EFFORTS = frozenset({"low", "medium", "high", "xhigh", "max", "ultra"})
_REAL_SUBPROCESS_RUN = subprocess.run
_MCP_SECTION_RE = re.compile(
    r'^\s*\[mcp_servers\.(?:"([^"\r\n]+)"|\'([^\'\r\n]+)\'|([A-Za-z0-9_-]+))\]\s*(?:#.*)?$',
    re.MULTILINE,
)
_BARE_TOML_KEY_RE = re.compile(r"^[A-Za-z0-9_-]+$")


def _codex_config_path(config_path: Optional[Path] = None) -> Path:
    if config_path is not None:
        return config_path
    codex_home = (os.environ.get("CODEX_HOME") or "").strip()
    base = Path(codex_home).expanduser() if codex_home else (Path.home() / ".codex")
    return base / "config.toml"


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
        pass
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
    raw_allow = (os.environ.get("CONCILE_CODEX_MCP_ALLOWLIST") or "").strip()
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


def map_access_to_sandbox(access_mode: str) -> str:
    norm = (access_mode or "read-only").strip().lower()
    if norm == "read-only":
        return "read-only"
    if norm in ("full-access", "turbo", "danger-full-access"):
        return "danger-full-access"
    return "workspace-write"


def resolve_codex_access_policy(access_mode: str, *, approval_bridge_enabled: bool = True) -> Dict[str, Any]:
    """Return configured vs. effective access policy for Codex (`codex app-server` / `exec`).

    Honest transport audit (`codex-cli 0.171.0`, I11 Recheck & C.1):
    - `sandbox="read-only"` enforces OS read-only filesystem sandboxing (`blocks_file_writes=True`),
      but STILL permits read-only sandboxed shell commands (`blocks_shell=False`) and does NOT
      disable external/plugin MCP servers loaded by `codex app-server` outside the OS sandbox
      (`blocks_mcp_mutations=False`). Per Spec v2 P0-A3 / D3, strict `read-only` MUST block file,
      shell, code-exec, and mutating MCP paths; because Codex cannot prove that today, `read-only`
      is honestly reported as `unavailable` and blocked before dispatch/resume/fallback.
    - `workspace-edit` cannot constrain external MCP tools loaded outside the workspace sandbox.
    """
    norm = (access_mode or "read-only").strip().lower()
    if norm == "read-only":
        return {
            "configured_access_mode": "read-only",
            "effective_access_mode": "unavailable",
            "enforceable": False,
            "blocked": True,
            "enforcement": "codex_sandbox_read_only_fs_only",
            "blocks_file_writes": True,
            "blocks_shell": False,
            "blocks_mcp_mutations": False,
            "approval_bridged": False,
            "reason_key": "policy.codex_read_only_unavailable",
        }
    if norm in ("full-access", "turbo", "danger-full-access"):
        return {
            "configured_access_mode": norm,
            "effective_access_mode": "full-access",
            "enforceable": True,
            "blocked": False,
            "enforcement": "codex_sandbox_danger_full_access",
            "blocks_file_writes": False,
            "blocks_shell": False,
            "blocks_mcp_mutations": False,
            "approval_bridged": False,
            "reason_key": "",
        }
    return {
        "configured_access_mode": norm,
        "effective_access_mode": "unavailable",
        "enforceable": False,
        "blocked": True,
        "enforcement": "codex_workspace_mcp_unconfined",
        "blocks_file_writes": False,
        "blocks_shell": False,
        "blocks_mcp_mutations": False,
        "approval_bridged": bool(approval_bridge_enabled),
        "reason_key": "policy.codex_workspace_unavailable",
    }


def find_codex_bin() -> Optional[str]:
    override = (os.environ.get("CONCILE_CODEX_BIN") or "").strip()
    if override and Path(override).is_file():
        return override
    found = shutil.which("codex")
    if found:
        return found
    for candidate in (Path("/opt/homebrew/bin/codex"), Path.home() / ".local" / "bin" / "codex"):
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return None


_HALTED_CODEX_GOAL_STATUSES = frozenset({
    "complete",
    "paused",
    "blocked",
    "usagelimited",
    "budgetlimited",
})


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
        self.on_delta = on_delta
        self.on_thinking = on_thinking
        self.on_status = on_status
        self.goal_mode = bool(goal_mode)
        self.budget_tokens = int(budget_tokens) if budget_tokens is not None else None
        self.on_goal_event = on_goal_event
        self.on_turn_started = on_turn_started
        self.on_server_request = on_server_request
        self.recovery_validate: Optional[Callable[[str], bool]] = None
        self.recovery_connection: Optional[CodexDaemonSocket] = None
        self.interview = interview
        self.input_lock = threading.Lock()
        self.question_batches = 0
        self.answered_batches = 0
        self.deltas: List[str] = []
        self.thinking_deltas: List[str] = []
        self.completed_item_text: str = ""
        self.error: str = ""
        self.terminal_status: str = ""
        self.done = threading.Event()
        self._last_item_id: str = ""
        self._last_cb = 0.0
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
        self.total_tokens: int = 0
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

    def begin_user_input(self) -> None:
        with self._cb_lock:
            self.awaiting_user_input += 1
        self.touch()

    def end_user_input(self) -> None:
        with self._cb_lock:
            self.awaiting_user_input = max(0, self.awaiting_user_input - 1)
        self.touch()

    def usage_snapshot(self) -> Dict[str, Any]:
        if self.total_tokens or self.token_usage:
            return {"total_tokens": self.total_tokens, **self.token_usage}
        return {}

    def append_delta(self, delta: str, item_id: str = "") -> None:
        if not delta:
            return
        # Separate distinct streamed agentMessage items (e.g. commentary vs final reply) cleanly.
        if item_id and self._last_item_id and item_id != self._last_item_id and self.deltas:
            tail = "".join(self.deltas[-3:])
            if not tail.endswith("\n\n"):
                sep = "\n" if tail.endswith("\n") else "\n\n"
                self.deltas.append(sep)
        if item_id:
            self._last_item_id = item_id
        self.deltas.append(delta)
        with self._cb_lock:
            cb = None if self._callbacks_detached else self.on_delta
        if cb is not None:
            now = time.monotonic()
            if now - self._last_cb >= 0.15:
                self._last_cb = now
                try:
                    cb("".join(self.deltas), delta)
                except Exception:
                    pass

    def append_thinking(self, delta: str) -> None:
        if not delta:
            return
        self.thinking_deltas.append(delta)
        with self._cb_lock:
            cb = None if self._callbacks_detached else self.on_thinking
        if cb is not None:
            now = time.monotonic()
            if now - self._last_think_cb >= 0.2:
                self._last_think_cb = now
                try:
                    cb("".join(self.thinking_deltas), delta)
                except Exception:
                    pass

    def final_text(self) -> str:
        joined = "".join(self.deltas).strip()
        return joined or self.completed_item_text.strip()

    def final_thinking(self) -> str:
        return "".join(self.thinking_deltas).strip()


class _CompactionTracker:
    """Correlated completion barrier for Codex `thread/compact/start` (P0-A4)."""

    def __init__(self, thread_id: str, previous_turns: set, on_started: Optional[Callable[[str, str], None]]) -> None:
        self.thread_id = thread_id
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


class CodexAppServerClient:
    """Persistent, thread-safe JSON-RPC 2.0 client over stdio JSONL."""

    def __init__(self, codex_bin: Optional[str] = None, *, approval_bridge_enabled: bool = True,
                 daemon_socket: Optional[Path] = None, mcp_profile: str = "lean") -> None:
        self._codex_bin = codex_bin or find_codex_bin()
        self._approval_bridge_enabled = bool(approval_bridge_enabled)
        self._mcp_profile = "full" if str(mcp_profile or "lean").strip().lower() == "full" else "lean"
        self.daemon_socket = daemon_socket
        self._daemon: Optional[CodexDaemonSocket] = None
        self._connect_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._interview_supported: Optional[bool] = None
        self._write_lock = threading.Lock()
        self._proc: Optional[subprocess.Popen[str]] = None
        self._transport_name: str = ""
        self._next_id = 1
        self._pending: Dict[int, Tuple[threading.Event, Dict[str, Any]]] = {}
        self._turns_by_thread: Dict[str, _TurnTracker] = {}
        self._turns_by_id: Dict[str, _TurnTracker] = {}
        self._compactions_by_thread: Dict[str, _CompactionTracker] = {}
        self._reader_thread: Optional[threading.Thread] = None
        self._stderr_tail: Deque[str] = collections.deque(maxlen=60)
        self._stop_grace_seconds: float = 6.0

    def is_connected(self) -> bool:
        with self._state_lock:
            return self._daemon is not None or (self._proc is not None and self._proc.poll() is None)

    def _teardown_proc(self) -> None:
        with self._state_lock:
            daemon = self._daemon
            self._daemon = None
            proc = self._proc
            self._proc = None
            self._transport_name = ""
            for ev, box in list(self._pending.values()):
                box["error"] = {"code": -32001, "message": "Codex app-server connection closed"}
                ev.set()
            self._pending.clear()
            for tracker in list(self._turns_by_thread.values()):
                if not tracker.done.is_set():
                    tracker.error = tracker.error or "Codex app-server connection closed"
                    tracker.done.set()
            self._turns_by_thread.clear()
            self._turns_by_id.clear()
            for comp in list(self._compactions_by_thread.values()):
                if not comp.done.is_set():
                    comp.error = comp.error or "Codex app-server connection closed"
                    comp.done.set()
            self._compactions_by_thread.clear()
        if daemon is not None:
            daemon.close()
        if proc is not None:
            try:
                if proc.stdin:
                    proc.stdin.close()
            except OSError:
                pass
            terminate_tree(proc, grace=2.0, wait=True)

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
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            env=child_seat_env(),
            **popen_group_kwargs(),
        )
        with self._state_lock:
            self._proc = proc
            self._transport_name = transport_name
            self._interview_supported = None
        self._reader_thread = threading.Thread(
            target=self._reader_loop,
            args=(proc,),
            daemon=True,
            name=f"concile-codex-reader-{transport_name}",
        )
        self._reader_thread.start()
        # Drain stderr continuously: an unread 64 KiB pipe buffer would block the app-server
        # (and with it every Codex turn) as soon as it logs enough diagnostics.
        threading.Thread(
            target=self._stderr_loop,
            args=(proc,),
            daemon=True,
            name=f"concile-codex-stderr-{transport_name}",
        ).start()
        self._initialize()

    def _initialize(self) -> None:
        try:
            self._request(
                "initialize",
                {"clientInfo": {"name": "concile", "version": "1.0.0"},
                 "capabilities": {"experimentalApi": True}},
                timeout=12.0,
            )
            self._notify("initialized", {})
        except Exception:
            self._teardown_proc()
            raise

    def connect(self) -> str:
        with self._connect_lock:
            with self._state_lock:
                if self._daemon is not None or (self._proc is not None and self._proc.poll() is None):
                    return self._transport_name
            if self.daemon_socket is not None:
                daemon = CodexDaemonSocket(self.daemon_socket)
                with self._state_lock:
                    self._daemon = daemon
                    self._transport_name = "codex_app_server_daemon"
                    self._interview_supported = None
                self._reader_thread = threading.Thread(target=self._reader_loop, args=(None, daemon), daemon=True,
                                                       name="concile-codex-daemon-reader")
                self._reader_thread.start()
                self._initialize()
                return "codex_app_server_daemon"
            errors: List[str] = []
            mcp_args = build_codex_mcp_override_args(self._mcp_profile)
            for args, name in ((["app-server", "--stdio", *mcp_args], "codex_app_server_stdio"),):
                try:
                    self._spawn(args, name)
                    return name
                except Exception as exc:
                    errors.append(f"{name}: {exc}")
            raise RuntimeError("Failed to connect to codex app-server: " + "; ".join(errors))

    def _write_json(self, payload: Dict[str, Any], *, recovered: Optional[_TurnTracker] = None) -> None:
        line = json.dumps(payload, ensure_ascii=False) + "\n"
        with self._write_lock:
            with self._state_lock:
                daemon = self._daemon
                proc = self._proc
                if recovered is not None and (daemon is None or daemon is not recovered.recovery_connection
                        or self._turns_by_thread.get(recovered.thread_id) is not recovered or recovered.done.is_set()):
                    raise ConnectionError("Recovered Codex request no longer has its original connection.")
            if daemon is not None:
                daemon.write_message(line.rstrip("\n"))
                return
            if proc is None or proc.stdin is None or proc.poll() is not None:
                raise RuntimeError("Codex app-server process is not running.")
            proc.stdin.write(line)
            proc.stdin.flush()

    def _notify(self, method: str, params: Optional[Dict[str, Any]] = None) -> None:
        msg: Dict[str, Any] = {"method": method}
        if params:
            msg["params"] = params
        self._write_json(msg)

    def _request(self, method: str, params: Dict[str, Any], timeout: float = 30.0) -> Dict[str, Any]:
        ev = threading.Event()
        box: Dict[str, Any] = {"method": method, "thread_id": params.get("threadId")}
        with self._state_lock:
            req_id = self._next_id
            self._next_id += 1
            self._pending[req_id] = (ev, box)
        try:
            self._write_json({"id": req_id, "method": method, "params": params})
        except Exception:
            with self._state_lock:
                self._pending.pop(req_id, None)
            raise
        if not ev.wait(timeout=timeout):
            with self._state_lock:
                self._pending.pop(req_id, None)
            raise TimeoutError(f"codex app-server `{method}` timed out after {timeout:.0f}s")
        if "error" in box:
            err = box["error"]
            msg = err.get("message") if isinstance(err, dict) else str(err)
            code = int(err.get("code") or -32000) if isinstance(err, dict) else -32000
            if box.get("from_server"):
                raise CodexRpcRejectedError(method, code, str(msg))
            raise RuntimeError(f"codex app-server `{method}` transport error: {redact_text(str(msg))}")
        res = box.get("result")
        return res if isinstance(res, dict) else {}

    def _reader_loop(self, proc: Optional[subprocess.Popen[str]], daemon: Optional[CodexDaemonSocket] = None) -> None:
        assert daemon is not None or (proc is not None and proc.stdout is not None)
        try:
            for raw in daemon.messages() if daemon is not None else proc.stdout:
                line = raw.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(msg, dict):
                    with self._state_lock:
                        if self._proc is not proc or self._daemon is not daemon:
                            break
                    self._handle_incoming(msg)
        except Exception:
            pass
        finally:
            with self._state_lock:
                if self._proc is proc and self._daemon is daemon:
                    self._daemon = None
                    self._proc = None
                    self._transport_name = ""
                    for ev, box in list(self._pending.values()):
                        box["error"] = {"code": -32001, "message": "Codex app-server stream ended"}
                        ev.set()
                    self._pending.clear()
                    for tracker in list(self._turns_by_thread.values()):
                        if not tracker.done.is_set():
                            tracker.error = tracker.error or "Codex app-server exited before turn completed"
                            tracker.done.set()
                    for comp in list(self._compactions_by_thread.values()):
                        if not comp.done.is_set():
                            comp.error = comp.error or "Codex app-server exited before compaction completed"
                            comp.done.set()

            if daemon is not None:
                daemon.close()
            if proc is not None and proc.poll() is None:
                terminate_tree(proc, grace=1.0, wait=False)

    def _stderr_loop(self, proc: "subprocess.Popen[str]") -> None:
        if proc.stderr is None:
            return
        try:
            for line in proc.stderr:
                self._stderr_tail.append(line)
        except Exception:
            pass

    def stderr_tail(self) -> str:
        return redact_text("".join(self._stderr_tail))[-2000:]

    def _handle_incoming(self, msg: Dict[str, Any]) -> None:
        has_id = "id" in msg and msg["id"] is not None
        has_method = "method" in msg and isinstance(msg["method"], str)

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
                    # The next frame may be a ServerRequest, before the sending thread wakes.
                    result = box["result"]
                    if box.get("method") in ("turn/start", "review/start") and isinstance(result, dict):
                        acknowledged_turn = (result.get("turn") or {}).get("id")
                        with self._state_lock:
                            tracker = self._turns_by_thread.get(box["thread_id"])
                            if tracker and acknowledged_turn and not tracker.turn_id:
                                tracker.turn_id = str(acknowledged_turn)
                                self._turns_by_id[tracker.turn_id] = tracker
                ev.set()
            return

        if has_id and has_method:
            req_id = msg["id"]
            req_method = str(msg["method"])
            req_params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
            req_tid = str(req_params.get("threadId") or "")
            req_turn = str(req_params.get("turnId") or "")
            with self._state_lock:
                tr = self._turns_by_id.get(req_turn) if req_turn else self._turns_by_thread.get(req_tid)
                if tr and (tr.done.is_set() or (req_tid and req_tid != tr.thread_id)
                           or (req_turn and req_turn != tr.turn_id)):
                    tr = None
                recovered = self._turns_by_thread.get(req_tid)
                if recovered is not None and recovered.recovery_validate is not None:
                    tr = recovered if req_turn and self._daemon is recovered.recovery_connection else None
                if tr and tr.interview and req_method == "item/tool/requestUserInput" and not (req_tid and req_turn):
                    tr = None
            supported = req_method in {
                "item/commandExecution/requestApproval", "item/fileChange/requestApproval",
                "item/permissions/requestApproval", "item/tool/requestUserInput", "mcpServer/elicitation/request",
            }
            if supported and self._approval_bridge_enabled and tr is not None and tr.on_server_request is not None:
                if tr.interview and req_method == "item/tool/requestUserInput":
                    with tr.input_lock:
                        tr.question_batches += 1
                threading.Thread(
                    target=self._handle_server_request_async,
                    args=(req_id, req_method, req_params, tr),
                    daemon=True,
                    name="concile-codex-srvreq",
                ).start()
                return
            try:
                self._write_json(
                    {
                        "id": req_id,
                        "error": {
                            "code": -32000 if supported else -32601,
                            "message": "No authorized handler for this server request.",
                        },
                    }
                )
            except Exception:
                pass
            return

        if not has_method:
            return
        method = str(msg["method"])
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
        thread_id = str(params.get("threadId") or "")
        turn_id = str(params.get("turnId") or "")
        if not turn_id and isinstance(params.get("turn"), dict):
            turn_id = str(params["turn"].get("id") or "")

        with self._state_lock:
            comp = self._compactions_by_thread.get(thread_id) if thread_id else None
        if comp is not None:
            comp.touch()
            if method == "turn/started" and not comp.turn_id:
                if turn_id and turn_id not in comp.previous_turns:
                    comp.turn_id = turn_id
                    if comp.on_started is not None:
                        try:
                            comp.on_started(thread_id, turn_id)
                        except Exception as exc:
                            comp.error = redact_text(str(exc))
                            comp.done.set()
                return
            if not comp.turn_id or turn_id != comp.turn_id:
                return
            if method == "item/completed":
                item = params.get("item")
                if isinstance(item, dict) and item.get("type") == "contextCompaction":
                    comp.compaction_item_completed = True
            elif method == "turn/completed":
                turn = params.get("turn") or {}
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
                comp.error = redact_text(str(params.get("message") or params.get("error") or "Compaction failed"))
            if comp.error or (comp.turn_completed and comp.compaction_item_completed):
                comp.done.set()
            return

        with self._state_lock:
            tracker = self._turns_by_id.get(turn_id) if turn_id else None
            if tracker is None and thread_id:
                tracker = self._turns_by_thread.get(thread_id)
            elif tracker is None and method == "account/rateLimits/updated" and len(self._turns_by_thread) == 1:
                tracker = next(iter(self._turns_by_thread.values()))

        if tracker is None or tracker.recovery_validate is not None:
            # The recovered observer reads native lineage and terminal states from the daemon.
            return
        if thread_id and thread_id != tracker.thread_id:
            return
        if tracker.interview and (
            (turn_id and turn_id != tracker.turn_id)
            or (method in ("turn/started", "turn/completed") and not (thread_id and turn_id))
        ):
            return
        tracker.touch()

        def _emit_goal_ev(ev_name: str, ev_payload: Dict[str, Any]) -> None:
            if tracker.on_goal_event is not None:
                try:
                    tracker.on_goal_event(ev_name, ev_payload)
                except Exception:
                    pass

        if method == "turn/started":
            turn = params.get("turn") if isinstance(params.get("turn"), dict) else {}
            new_tid = str(turn.get("id") or turn_id or "")
            tracker.turn_in_flight = True
            tracker.terminal_turn_id = ""
            tracker.terminal_status = ""
            if new_tid:
                tracker.turn_id = new_tid
                if new_tid not in tracker.turn_ids:
                    tracker.turn_ids.append(new_tid)
                with self._state_lock:
                    self._turns_by_id[new_tid] = tracker
                if tracker.on_turn_started is not None:
                    try:
                        tracker.on_turn_started(tracker.thread_id, new_tid)
                    except Exception:
                        pass
            _emit_goal_ev("turn/started", {"thread_id": tracker.thread_id, "turn_id": new_tid})
        elif method == "item/agentMessage/delta":
            tracker.append_delta(str(params.get("delta") or ""), str(params.get("itemId") or ""))
        elif method in ("item/reasoning/summaryTextDelta", "item/reasoning/textDelta"):
            tracker.append_thinking(str(params.get("delta") or ""))
        elif method == "item/started":
            item = params.get("item") if isinstance(params.get("item"), dict) else {}
            itype = str(item.get("type") or "")
            if itype in ("commandExecution", "mcpToolCall", "fileChange", "toolCall"):
                tracker.active_commands += 1
            with tracker._cb_lock:
                st_cb = None if tracker._callbacks_detached else tracker.on_status
            if st_cb is not None and itype and itype not in ("userMessage", "agentMessage"):
                try:
                    st_cb(f"Codex: {itype}")
                except Exception:
                    pass
        elif method == "item/completed":
            item = params.get("item")
            if isinstance(item, dict) and item.get("type") in ("commandExecution", "mcpToolCall", "fileChange", "toolCall"):
                tracker.active_commands = max(0, tracker.active_commands - 1)
            if (isinstance(item, dict) and item.get("type") == "commandExecution"
                    and tracker.turn_id and turn_id == tracker.turn_id and thread_id == tracker.thread_id
                    and item.get("status") in ("completed", "failed") and type(item.get("exitCode")) is int):
                _emit_goal_ev("commandExecution/completed", {
                    "command": item.get("command"), "cwd": item.get("cwd"), "exit_code": item["exitCode"],
                })
            if isinstance(item, dict) and item.get("type") in ("agentMessage", "assistantMessage"):
                extracted = _extract_item_text(item)
                if extracted:
                    tracker.completed_item_text = extracted
        elif method == "thread/goal/updated":
            gobj = params.get("goal") if isinstance(params.get("goal"), dict) else {}
            if gobj:
                tracker.goal_state = dict(gobj)
                used_tok = gobj.get("tokensUsed")
                if isinstance(used_tok, int) and used_tok > tracker.total_tokens:
                    tracker.total_tokens = used_tok
                _emit_goal_ev("thread/goal/updated", dict(gobj))
                gstat = str(gobj.get("status") or "").strip().lower()
                if tracker.goal_mode and gstat in _HALTED_CODEX_GOAL_STATUSES and not tracker.turn_in_flight:
                    tracker.done.set()
        elif method == "thread/goal/cleared":
            tracker.goal_cleared = True
            _emit_goal_ev("thread/goal/cleared", {"thread_id": tracker.thread_id})
            if tracker.goal_mode:
                tracker.done.set()
        elif method == "thread/status/changed":
            raw_st = params.get("status")
            if isinstance(raw_st, dict):
                tracker.thread_status = str(raw_st.get("type") or raw_st.get("status") or "")
            else:
                tracker.thread_status = str(raw_st or "")
            _emit_goal_ev("thread/status/changed", {"status": tracker.thread_status})
        elif method == "thread/tokenUsage/updated":
            tu = params.get("tokenUsage") if isinstance(params.get("tokenUsage"), dict) else params
            tracker.token_usage = dict(tu) if isinstance(tu, dict) else {}
            total_obj = tracker.token_usage.get("total") if isinstance(tracker.token_usage.get("total"), dict) else {}
            tot = total_obj.get("totalTokens") or tracker.token_usage.get("totalTokens") or tracker.token_usage.get("total_tokens")
            if isinstance(tot, int) and tot >= 0:
                tracker.total_tokens = max(tracker.total_tokens, tot)
            _emit_goal_ev("thread/tokenUsage/updated", {"total_tokens": tracker.total_tokens, "token_usage": tracker.token_usage})
            if (
                tracker.goal_mode
                and tracker.budget_tokens is not None
                and tracker.total_tokens >= tracker.budget_tokens
                and not tracker.budget_exceeded
            ):
                tracker.budget_exceeded = True
                if tracker.goal_state is None:
                    tracker.goal_state = {"threadId": tracker.thread_id, "status": "budgetLimited", "tokensUsed": tracker.total_tokens}
                else:
                    tracker.goal_state["status"] = "budgetLimited"
                    tracker.goal_state["tokensUsed"] = tracker.total_tokens
                if tracker.turn_id:
                    threading.Thread(
                        target=self.interrupt_turn,
                        args=(tracker.thread_id, tracker.turn_id),
                        daemon=True,
                    ).start()
                tracker.done.set()
        elif method == "turn/diff/updated":
            diff_val = str(params.get("diff") or "")
            tracker.latest_diff = diff_val
            _emit_goal_ev("turn/diff/updated", {"diff": diff_val[:8000]})
        elif method == "turn/plan/updated":
            tracker.latest_plan = params.get("plan")
            _emit_goal_ev("turn/plan/updated", {"plan": params.get("plan")})
        elif method == "account/rateLimits/updated":
            tracker.rate_limits = dict(params)
            _emit_goal_ev("account/rateLimits/updated", dict(params))
        elif method == "turn/completed":
            turn = params.get("turn") if isinstance(params.get("turn"), dict) else {}
            completed_tid = str(turn.get("id") or turn_id or "")
            if not completed_tid or (tracker.turn_id and completed_tid != tracker.turn_id):
                return
            tracker.turn_in_flight = False
            tracker.terminal_turn_id = completed_tid
            if completed_tid and completed_tid not in tracker.turn_ids:
                tracker.turn_ids.append(completed_tid)
            if not tracker.final_text():
                items = turn.get("items")
                if isinstance(items, list):
                    for it in reversed(items):
                        if isinstance(it, dict) and it.get("type") in ("agentMessage", "assistantMessage"):
                            extracted = _extract_item_text(it)
                            if extracted:
                                tracker.completed_item_text = extracted
                                break
            turn_status = str(turn.get("status") or "").strip().lower()
            if turn_status:
                tracker.terminal_status = turn_status
            err = turn.get("error")
            if err:
                tracker.error = redact_text(str(err.get("message") if isinstance(err, dict) else err))
            elif turn_status == "failed" and not tracker.error:
                tracker.error = "Codex turn failed"
            if not tracker.error and turn_status not in ("failed", "interrupted", "cancelled", "canceled"):
                with tracker._cb_lock:
                    d_cb = None if tracker._callbacks_detached else tracker.on_delta
                    t_cb = None if tracker._callbacks_detached else tracker.on_thinking
                if d_cb is not None and tracker.final_text():
                    try:
                        d_cb(tracker.final_text(), "")
                    except Exception:
                        pass
                if t_cb is not None and tracker.final_thinking():
                    try:
                        t_cb(tracker.final_thinking(), "")
                    except Exception:
                        pass
            tracker.turns_completed += 1
            _emit_goal_ev("turn/completed", {"turn_id": completed_tid, "status": turn_status or "completed", "turns_completed": tracker.turns_completed})
            if tracker.error or turn_status in ("failed", "interrupted", "cancelled", "canceled"):
                tracker.done.set()
            elif not tracker.goal_mode:
                tracker.done.set()
            else:
                gstat = str((tracker.goal_state or {}).get("status") or "").strip().lower()
                if tracker.goal_cleared or tracker.budget_exceeded or gstat in _HALTED_CODEX_GOAL_STATUSES:
                    tracker.done.set()
        elif method == "error":
            err_msg = str(params.get("message") or params.get("error") or "")
            if err_msg and not params.get("willRetry", False):
                tracker.error = redact_text(err_msg)

    def _handle_server_request_async(
        self,
        req_id: Any,
        method: str,
        params: Dict[str, Any],
        tracker: _TurnTracker,
    ) -> None:
        """Bridge a Codex `ServerRequest` to Concile's persistent `pending_interactions` (P1-C1)."""
        tracker.touch()
        is_user_input = method in ("item/tool/requestUserInput", "mcpServer/elicitation/request")
        kind = "user_input" if is_user_input else "approval"
        req_info = {
            "provider": "codex",
            "provider_request_id": str(req_id),
            "method": method,
            "kind": kind,
            "thread_id": str(params.get("threadId") or tracker.thread_id or ""),
            "turn_id": str(params.get("turnId") or tracker.turn_id or ""),
            "params": {**params, **({"approvalScope": "turn"} if method == "item/permissions/requestApproval" else {})},
            "allowed_decisions": ["submit", "cancel"] if is_user_input else ["approve", "deny", "cancel"],
        }
        tracker.begin_user_input()
        try:
            assert tracker.on_server_request is not None
            if tracker.recovery_validate is not None and not tracker.recovery_validate(req_info["turn_id"]):
                resp = {"decision": "deny"}
            else:
                resp = tracker.on_server_request(req_info) or {}
                if (tracker.recovery_validate is not None and resp.get("decision") in ("approve", "accept", "allow", "submit")
                        and not tracker.recovery_validate(req_info["turn_id"])):
                    resp = {"decision": "deny"}
        except Exception as exc:
            resp = {"decision": "deny", "error": redact_text(str(exc))}
        finally:
            tracker.end_user_input()
        with self._state_lock:
            if (self._turns_by_thread.get(tracker.thread_id) is not tracker or tracker.done.is_set()
                    or tracker.stop_requested_turn or not self._approval_bridge_enabled
                    or (not tracker.recovery_validate and params.get("turnId") and params["turnId"] != tracker.turn_id)):
                resp = {"decision": "deny"}
        dec = str(resp.get("decision") or "deny").strip().lower()
        if method == "item/tool/requestUserInput":
            answers = resp.get("answers") if isinstance(resp.get("answers"), dict) else {}
            if dec not in ("submit", "approve", "accept", "allow"):
                answers = {}
            rpc_result: Dict[str, Any] = {"answers": answers}
        elif method == "mcpServer/elicitation/request":
            action = "accept" if dec in ("submit", "approve", "accept", "allow") else ("cancel" if dec == "cancel" else "decline")
            rpc_result = {
                "action": action,
                "content": (resp.get("answers") or resp.get("content") or {}) if action == "accept" else None,
            }
        elif method == "item/permissions/requestApproval":
            requested = params.get("permissions") or {}
            grants = {key: requested[key] for key in ("network", "fileSystem") if requested.get(key)}
            rpc_result = {"permissions": grants if dec in ("approve", "accept", "allow") else {}, "scope": "turn"}
        else:
            codex_dec = "accept" if dec in ("approve", "accept", "allow") else ("cancel" if dec == "cancel" else "decline")
            rpc_result = {"decision": codex_dec}
        try:
            if tracker.interview and method == "item/tool/requestUserInput":
                questions = params.get("questions") or []
                ids = [q.get("id") for q in questions if isinstance(q, dict)]
                complete = (dec == "submit" and bool(ids) and len(ids) == len(questions)
                            and all(isinstance(qid, str) and qid for qid in ids)
                            and len(set(ids)) == len(ids) and set(answers) == set(ids)
                            and all(isinstance(v, dict) and isinstance(v.get("answers"), list)
                                    and v["answers"] and all(isinstance(a, str) and a.strip() for a in v["answers"])
                                    for v in answers.values()))
                with tracker.input_lock:
                    complete = complete and not tracker.done.is_set()
                    self._write_json({"id": req_id, "result": rpc_result if complete else {"answers": {}}})
                    if complete:
                        tracker.answered_batches += 1
            else:
                if tracker.recovery_validate is not None:
                    self._write_json({"id": req_id, "result": rpc_result}, recovered=tracker)
                else:
                    self._write_json({"id": req_id, "result": rpc_result})
        except Exception:
            pass

    def supports_structured_interview(self) -> bool:
        if not self._approval_bridge_enabled:
            return False
        self.connect()
        with self._state_lock:
            if self._interview_supported is not None:
                return self._interview_supported
            conn_ref = (self._proc, self._daemon)
        try:
            result = self._request("collaborationMode/list", {}, timeout=5.0)
        except CodexRpcRejectedError as exc:
            if exc.code != -32601:
                raise
            result = {}
        supported = any(isinstance(m, dict) and m.get("mode") == "plan" for m in result.get("data", []))
        with self._state_lock:
            if (self._proc, self._daemon) == conn_ref:
                self._interview_supported = supported
        return supported

    def list_models(self) -> List[Dict[str, Any]]:
        self.connect()
        res = self._request("model/list", {"includeHidden": False}, timeout=15.0)
        data = res.get("data") if isinstance(res.get("data"), list) else []
        models: List[Dict[str, Any]] = []
        for item in data:
            if not isinstance(item, dict):
                continue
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
        return self._request("thread/goal/set", params, timeout=15.0)

    def clear_goal(self, thread_id: str, *, origin: str = "user") -> Dict[str, Any]:
        self.connect()
        return self._request("thread/goal/clear", {"threadId": str(thread_id), "origin": origin}, timeout=15.0)

    def read_thread(self, thread_id: str, *, include_turns: bool = True) -> Dict[str, Any]:
        """Read-only `thread/read` probe used by crash reconciliation (P0-B4)."""
        self.connect()
        return self._request("thread/read", {"threadId": str(thread_id), "includeTurns": bool(include_turns)}, timeout=15.0)

    def list_turns(self, thread_id: str, *, cursor: Optional[str] = None) -> Dict[str, Any]:
        """Read-only `thread/turns/list` probe used by crash reconciliation (P0-B4)."""
        self.connect()
        params = {"threadId": str(thread_id)}
        if cursor is not None:
            params["cursor"] = cursor
        return self._request("thread/turns/list", params, timeout=15.0)

    def fork_thread(self, thread_id: str) -> Dict[str, Any]:
        """Native `thread/fork` for `/fork` session lineage (P1-C3)."""
        self.connect()
        return self._request("thread/fork", {"threadId": str(thread_id)}, timeout=20.0)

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
        turn_locale = current_locale()
        if sandbox != "danger-full-access":
            policy = resolve_codex_access_policy("read-only" if sandbox == "read-only" else "workspace-edit")
            raise PermissionError(t(policy["reason_key"], turn_locale))
        clean_effort = (effort or "").strip().lower()
        if clean_effort not in _VALID_EFFORTS:
            clean_effort = ""

        transport = self.connect()
        tid = (thread_id or "").strip()
        resolved_model = (model or "").strip()
        use_on_request = bool(
            self._approval_bridge_enabled
            and on_server_request is not None
        )
        slash_name = str((slash_command or {}).get("name") or "").strip().lower()
        interview = slash_name == "grill-me"
        if interview and not (use_on_request and self.supports_structured_interview()):
            raise ValueError(t("codex.interview_unavailable", turn_locale))
        resumed = bool(tid)

        def _base_thread_params() -> Dict[str, Any]:
            p: Dict[str, Any] = {
                "sandbox": sandbox,
                "approvalPolicy": "on-request" if use_on_request else "never",
            }
            if workspace_path:
                p["cwd"] = workspace_path
            if resolved_model:
                p["model"] = resolved_model
            return p

        if tid:
            try:
                res = self._request("thread/resume", {"threadId": tid, **_base_thread_params()}, timeout=25.0)
                resolved_model = str(res.get("model") or resolved_model)
                t_obj = res.get("thread")
                if isinstance(t_obj, dict) and t_obj.get("id"):
                    tid = str(t_obj["id"])
            except Exception as exc:
                if is_session_not_found_error(str(exc), expected_session_id=tid):
                    raise SessionResumeError(f"Codex-Thread {tid} nicht mehr auffindbar: {exc}") from exc
                raise

        if not tid:
            start_params = {**_base_thread_params(), "ephemeral": False}
            res = self._request("thread/start", start_params, timeout=25.0)
            t_obj = res.get("thread")
            if not isinstance(t_obj, dict) or not t_obj.get("id"):
                raise RuntimeError("codex app-server `thread/start` returned no thread.id")
            tid = str(t_obj["id"])
            resolved_model = str(res.get("model") or resolved_model)

        # P0-B1: Bind external_thread_id strictly BEFORE any goal or turn mutation!
        if tid and on_session_bound is not None:
            on_session_bound(tid, transport)

        def _mark_mutating(method_name: str) -> None:
            if on_mutating_send is not None:
                on_mutating_send(method_name)

        # Handle native Codex app-server slash RPCs (`thread/goal/set`, `thread/goal/clear`,
        # `thread/compact/start`, `review/start`) before or instead of `turn/start`.
        slash_sub = str((slash_command or {}).get("subcommand") or "").strip().lower()
        slash_arg = str((slash_command or {}).get("arg") or "").strip()
        slash_notes: List[str] = []
        interview_mode = None
        if interview:
            if not resolved_model:
                raise ValueError(t("codex.interview_model", turn_locale))
            # A fresh Concile thread has no rollout to resume. Establish its ordinary
            # mode explicitly. Existing threads must preserve their actual settings.
            prior_mode = res.get("collaborationMode") if resumed else {
                "mode": "default", "settings": {"model": resolved_model,
                                               "reasoning_effort": res.get("reasoningEffort"),
                                               "developer_instructions": None},
            }
            if not (isinstance(prior_mode, dict) and prior_mode.get("mode") in ("plan", "default")
                    and isinstance(prior_mode.get("settings"), dict) and prior_mode["settings"].get("model")):
                raise ValueError(t("codex.interview_prior", turn_locale))
            interview_mode = {"mode": "plan", "settings": {"model": resolved_model,
                              "reasoning_effort": clean_effort or prior_mode["settings"].get("reasoning_effort"),
                              "developer_instructions": None}}

            def set_prior_mode(*, restore_turn: Optional[str] = None) -> None:
                if restore_turn is None:
                    _mark_mutating("thread/settings/update")
                try:
                    if restore_turn is not None:
                        _mark_mutating("thread/settings/update:restore")
                    self._request("thread/settings/update", {"threadId": tid, "collaborationMode": prior_mode}, timeout=10.0)
                except Exception as exc:
                    key = "codex.interview_restore" if restore_turn is not None else "codex.interview_settings"
                    raise TurnExecutionError(
                        t(key, turn_locale, detail=exc), thread_id=tid, turn_id=restore_turn or "",
                        outcome_unknown=restore_turn is not None or not isinstance(exc, CodexRpcRejectedError),
                    ) from exc

            # Verify restoration is supported before sending a model turn.
            set_prior_mode()

        if slash_name == "goal":
            if slash_sub == "clear":
                _mark_mutating("thread/goal/clear")
                try:
                    self._request("thread/goal/clear", {"threadId": tid, "origin": "user"}, timeout=15.0)
                except CodexRpcRejectedError as exc:
                    raise TurnExecutionError(
                        f"Codex `thread/goal/clear` rejected: {exc}",
                        thread_id=tid,
                        outcome_unknown=False,
                    ) from exc
                except Exception as exc:
                    raise TurnExecutionError(
                        f"Codex `thread/goal/clear` outcome unknown: {exc}",
                        thread_id=tid,
                        outcome_unknown=True,
                    ) from exc
                note = t("codex.goal_cleared", turn_locale)
                if not slash_arg:
                    return {
                        "transport": transport,
                        "thread_id": tid,
                        "turn_id": "",
                        "model": resolved_model or "codex",
                        "effort": clean_effort,
                        "thinking": "",
                        "response": note,
                        "prompt_delivered": False,
                    }
                slash_notes.append(note)
            elif slash_arg:
                goal_set_params: Dict[str, Any] = {
                    "threadId": tid,
                    "status": "active",
                    "origin": "user",
                }
                if slash_sub != "resume" or not thread_id:
                    goal_set_params["objective"] = redact_text(slash_arg)
                if budget_tokens is not None:
                    goal_set_params["tokenBudget"] = int(budget_tokens)
                _mark_mutating("thread/goal/set")
                try:
                    result = self._request("thread/goal/set", goal_set_params, timeout=15.0)
                except CodexRpcRejectedError as exc:
                    # I5: Even a known provider rejection of native `/goal` NEVER opens a fallback regular turn.
                    raise TurnExecutionError(
                        f"Codex `thread/goal/set` rejected: {exc}",
                        thread_id=tid,
                        outcome_unknown=False,
                    ) from exc
                except Exception as exc:
                    # I5: ACK loss / transport drop after sending `thread/goal/set` MUST surface outcome_unknown!
                    raise TurnExecutionError(
                        f"Codex `thread/goal/set` ACK lost / transport error: {exc}",
                        thread_id=tid,
                        outcome_unknown=True,
                    ) from exc
                if on_goal_event is not None and isinstance(result, dict) and isinstance(result.get("goal"), dict):
                    on_goal_event("thread/goal/set", result["goal"])
                if on_status is not None:
                    try:
                        on_status(t("codex.goal_active", turn_locale))
                    except Exception:
                        pass
        elif slash_name == "compact":
            previous_turns = {str(turn["id"]) for turn in (t_obj.get("turns") or [])
                              if isinstance(turn, dict) and turn.get("id")}
            comp = _CompactionTracker(tid, previous_turns, on_turn_started)
            with self._state_lock:
                self._compactions_by_thread[tid] = comp
            try:
                if on_status is not None:
                    try:
                        on_status("Codex: /compact (thread/compact/start)")
                    except Exception:
                        pass
                _mark_mutating("thread/compact/start")
                try:
                    self._request("thread/compact/start", {"threadId": tid}, timeout=30.0)
                except CodexRpcRejectedError as exc:
                    raise TurnExecutionError(
                        f"Codex `thread/compact/start` rejected: {exc}",
                        thread_id=tid,
                        outcome_unknown=False,
                    ) from exc
                except Exception as exc:
                    raise TurnExecutionError(
                        f"Codex `thread/compact/start` ACK lost / transport error: {exc}",
                        thread_id=tid,
                        outcome_unknown=True,
                    ) from exc
                compact_wait = float(max(1, min(int(timeout), int(idle_timeout), 120)))
                comp_deadline = time.monotonic() + compact_wait
                comp_stop_started: Optional[float] = None
                comp_last_int = 0.0
                while not comp.done.wait(timeout=0.5):
                    now_c = time.monotonic()
                    if (cancellation_requested is not None and cancellation_requested()) or comp.stop_requested_turn:
                        if comp_stop_started is None:
                            comp_stop_started = now_c
                        if comp.turn_id and now_c - comp_last_int >= 2.0:
                            comp_last_int = now_c
                            threading.Thread(
                                target=self.interrupt_turn, args=(tid, comp.turn_id),
                                daemon=True, name="concile-codex-compact-stop",
                            ).start()
                        if now_c - comp_stop_started >= self._stop_grace_seconds:
                            raise TurnCancelledError(
                                "Codex compaction cancelled",
                                thread_id=tid,
                                turn_id=comp.turn_id,
                                outcome_unknown=True,
                            )
                    if now_c > comp_deadline:
                        raise TurnTimeoutError(
                            t("codex.timeout_idle", turn_locale, idle=int(compact_wait)),
                            thread_id=tid,
                            outcome_unknown=True,
                        )
                if ((comp.stop_requested_turn == comp.turn_id or (cancellation_requested is not None and cancellation_requested()))
                        and comp.turn_completed
                        and comp.terminal_status in ("interrupted", "cancelled", "canceled")):
                    raise TurnCancelledError("Codex compaction cancelled", thread_id=tid, turn_id=comp.turn_id)
                if comp.error or comp.terminal_status in ("failed", "interrupted"):
                    term = "interrupted" if comp.terminal_status == "interrupted" else "error"
                    raise TurnExecutionError(
                        f"Codex compaction failed: {comp.error or comp.terminal_status}",
                        thread_id=tid,
                        turn_id=comp.turn_id,
                        terminal_status=term,
                        outcome_unknown=not (comp.turn_completed and comp.terminal_status in ("failed", "interrupted")),
                    )
                if not comp.compaction_item_completed or not comp.turn_completed:
                    raise TurnExecutionError(
                        "Codex compaction completed without `contextCompaction` item confirmation.",
                        thread_id=tid,
                        turn_id=comp.turn_id,
                        terminal_status="error",
                        outcome_unknown=True,
                    )
                note = t("codex.compact_done", turn_locale)
            finally:
                with self._state_lock:
                    if self._compactions_by_thread.get(tid) is comp:
                        self._compactions_by_thread.pop(tid, None)
            if not slash_arg or comp.stop_requested_turn:
                return {
                    "transport": transport,
                    "thread_id": tid,
                    "turn_id": comp.turn_id,
                    "model": resolved_model or "codex",
                    "effort": clean_effort,
                    "thinking": "",
                    "response": note,
                    "prompt_delivered": False,
                }
            slash_notes.append(note)

        tracker = _TurnTracker(
            tid,
            on_delta=on_delta,
            on_thinking=on_thinking,
            on_status=on_status,
            goal_mode=bool(goal_mode),
            budget_tokens=budget_tokens,
            on_goal_event=on_goal_event,
            on_turn_started=on_turn_started,
            on_server_request=on_server_request,
            interview=interview,
        )
        restore_needed = False
        with self._state_lock:
            self._turns_by_thread[tid] = tracker

        try:
            turn_res: Dict[str, Any] = {}
            used_native_review = False
            if slash_name == "review":
                custom_target = (slash_command or {}).get("params", {}).get("review_target") if isinstance((slash_command or {}).get("params"), dict) else None
                if isinstance(custom_target, dict) and custom_target.get("type"):
                    review_target = dict(custom_target)
                else:
                    review_target = (
                        {"type": "custom", "instructions": redact_text(slash_arg)}
                        if slash_arg
                        else {"type": "uncommittedChanges"}
                    )
                if on_status is not None:
                    try:
                        on_status("Codex: /review (review/start)")
                    except Exception:
                        pass
                _mark_mutating("review/start")
                try:
                    turn_res = self._request(
                        "review/start",
                        {"threadId": tid, "delivery": "inline", "target": review_target},
                        timeout=30.0,
                    )
                    used_native_review = True
                except CodexRpcRejectedError as exc:
                    # Only fall back to regular turn if the older server explicitly says `review/start` does not exist (-32601).
                    if exc.code == -32601:
                        used_native_review = False
                    else:
                        raise TurnExecutionError(
                            f"Codex `review/start` rejected: {exc}",
                            thread_id=tid,
                            outcome_unknown=False,
                        ) from exc
                except Exception as exc:
                    # I5: ACK loss / timeout / transport drop after `review/start` MUST NOT issue a second `turn/start`!
                    raise TurnExecutionError(
                        f"Codex `review/start` ACK lost / transport error: {exc}",
                        thread_id=tid,
                        outcome_unknown=True,
                    ) from exc

            if not used_native_review:
                turn_params: Dict[str, Any] = {
                    "threadId": tid,
                    "input": [{"type": "text", "text": redact_text(prompt)}, *(attachment_inputs or [])],
                }
                if output_schema:
                    turn_params["outputSchema"] = output_schema
                if slash_command and slash_command.get("skill_path"):
                    turn_params["input"].append({"type": "skill", "name": slash_command["skill_name"],
                                                 "path": slash_command["skill_path"]})
                if resolved_model:
                    turn_params["model"] = resolved_model
                if clean_effort:
                    turn_params["effort"] = clean_effort
                if interview_mode:
                    turn_params["collaborationMode"] = interview_mode
                if workspace_path:
                    turn_params["cwd"] = workspace_path

                _mark_mutating("turn/start")
                restore_needed = interview
                try:
                    turn_res = self._request("turn/start", turn_params, timeout=30.0)
                except CodexRpcRejectedError as exc:
                    restore_needed = False
                    raise TurnExecutionError(
                        f"Codex `turn/start` rejected: {exc}",
                        thread_id=tid,
                        outcome_unknown=False,
                    ) from exc
                except Exception as exc:
                    raise TurnExecutionError(
                        f"Codex `turn/start` ACK lost / transport error: {exc}",
                        thread_id=tid,
                        outcome_unknown=True,
                    ) from exc

            turn_obj = turn_res.get("turn") if isinstance(turn_res.get("turn"), dict) else {}
            turn_id = str(turn_obj.get("id") or turn_res.get("turnId") or "")
            with self._state_lock:
                # The reader may already have observed the next native goal turn.
                # A late ACK belongs to the original send, not to the current child.
                superseded = bool(tracker.turn_id and tracker.turn_id != turn_id)
                if not superseded:
                    tracker.turn_id = turn_id
                if turn_id:
                    self._turns_by_id[turn_id] = tracker
                    if turn_id not in tracker.turn_ids:
                        tracker.turn_ids.append(turn_id)
            # I7: Acknowledge room-history projection ONLY when `turn/start` actually sent it!
            # Native `review/start` carries ONLY its review target (NOT the room history block),
            # so a `review/start` ACK MUST NOT acknowledge room history!
            if (not used_native_review) and on_context_delivered is not None:
                on_context_delivered()
            if on_turn_started is not None and not superseded:
                on_turn_started(tid, turn_id)
            if restore_needed:
                # This RPC sets subsequent turns' defaults without changing the active turn.
                # Restore before waiting for input, including interviews that take hours.
                restore_needed = False
                set_prior_mode(restore_turn=turn_id)

            eff_timeout = max(1, int(timeout))
            eff_idle = max(1, min(int(idle_timeout), eff_timeout))
            eff_max_timeout = max(eff_timeout, int(max_timeout)) if max_timeout is not None else eff_timeout
            start_wait_ts = time.monotonic()
            soft_deadline = start_wait_ts + float(eff_timeout)
            hard_deadline = start_wait_ts + float(eff_max_timeout)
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
                    hard_deadline += dt
                    tracker.touch()
                    continue
                stop_now = bool((cancellation_requested is not None and cancellation_requested()) or tracker.stop_requested_turn)
                if stop_now:
                    tracker.detach_callbacks()
                    if stop_grace_started is None:
                        stop_grace_started = now
                    active_turn = tracker.turn_id or turn_id
                    if active_turn and (last_interrupt_turn != active_turn or now - last_interrupt_sent >= 2.0):
                        last_interrupt_turn = active_turn
                        last_interrupt_sent = now
                        threading.Thread(
                            target=self.interrupt_turn,
                            args=(tid, active_turn),
                            daemon=True,
                            name="concile-codex-stop",
                        ).start()
                    if now - stop_grace_started >= self._stop_grace_seconds:
                        partial_t = truncate_text(redact_text(tracker.final_text()), 120_000) if tracker.final_text() else ""
                        partial_th = truncate_text(redact_text(tracker.final_thinking()), 16_000) if tracker.final_thinking() else ""
                        raise TurnCancelledError(
                            t("codex.cancelled", turn_locale),
                            partial_text=partial_t,
                            partial_thinking=partial_th,
                            thread_id=tid,
                            turn_id=active_turn,
                            outcome_unknown=True,
                            usage=tracker.usage_snapshot(),
                        )
                if now > soft_deadline and soft_deadline < hard_deadline:
                    recent_window = min(120.0, max(1.0, float(eff_idle)))
                    if (now - tracker.last_activity) <= recent_window or tracker.active_commands > 0:
                        step_ext = min(1800.0, max(float(eff_timeout) * 0.5, 1.0))
                        soft_deadline = min(hard_deadline, now + step_ext)
                        with tracker._cb_lock:
                            st_cb = None if tracker._callbacks_detached else tracker.on_status
                        if st_cb is not None:
                            try:
                                elapsed_m = max(1, int(round((now - start_wait_ts) / 60.0)))
                                max_m = max(1, int(round(eff_max_timeout / 60.0)))
                                st_cb(f"Codex: active · timeout extended ({elapsed_m}m / max {max_m}m)")
                            except Exception:
                                pass
                active_idle_limit = (
                    min(1800.0, float(eff_idle) * 2.0)
                    if (eff_max_timeout > eff_timeout and tracker.active_commands > 0)
                    else float(eff_idle)
                )
                timed_out_total = now > soft_deadline
                timed_out_idle = (now - tracker.last_activity) > active_idle_limit
                if timed_out_total or timed_out_idle:
                    tracker.detach_callbacks()
                    effective_limit_s = int(round(max(eff_timeout, now - start_wait_ts))) if timed_out_total else int(round(active_idle_limit))
                    reason = (
                        t("codex.timeout_total", turn_locale, timeout=effective_limit_s)
                        if timed_out_total
                        else t("codex.timeout_idle", turn_locale, idle=effective_limit_s)
                    )
                    timed_out_turn = tracker.turn_id or turn_id
                    try:
                        if timed_out_turn and tracker.turn_in_flight:
                            self._request("turn/interrupt", {"threadId": tid, "turnId": timed_out_turn}, timeout=5.0)
                            tracker.done.wait(timeout=2.0)
                    except Exception:
                        pass
                    if tracker.done.is_set() and tracker.terminal_status == "completed" and not tracker.error:
                        break
                    raise TurnTimeoutError(
                        reason,
                        partial_text=truncate_text(redact_text(tracker.final_text()), 120_000) if tracker.final_text() else "",
                        partial_thinking=truncate_text(redact_text(tracker.final_thinking()), 16_000) if tracker.final_thinking() else "",
                        thread_id=tid,
                        turn_id=timed_out_turn,
                        outcome_unknown=(tracker.terminal_turn_id != timed_out_turn
                                         or tracker.terminal_status not in ("failed", "interrupted", "cancelled", "canceled")),
                        usage=tracker.usage_snapshot(),
                    )

            text = tracker.final_text()
            if slash_notes:
                prefix = "\n".join(slash_notes)
                text = f"{prefix}\n\n{text}".strip() if text else prefix
            thinking = tracker.final_thinking()
            redacted_text = truncate_text(redact_text(text), 120_000) if text else ""
            redacted_thinking = truncate_text(redact_text(thinking), 16_000) if thinking else ""

            stopped = tracker.terminal_status in ("interrupted", "cancelled", "canceled")
            stop_confirmed = bool(
                (tracker.stop_requested_turn and (not tracker.terminal_turn_id or tracker.stop_requested_turn == tracker.terminal_turn_id))
                or (cancellation_requested is not None and cancellation_requested())
            )
            if stopped and stop_confirmed and not tracker.budget_exceeded:
                raise TurnCancelledError(
                    t("codex.cancelled", turn_locale),
                    partial_text=redacted_text,
                    partial_thinking=redacted_thinking,
                    thread_id=tid,
                    turn_id=tracker.turn_id or turn_id,
                )
            if stopped and not tracker.budget_exceeded:
                err_msg = tracker.error or "Codex turn interrupted"
                raise TurnExecutionError(
                    f"Codex turn interrupted: {err_msg}" if "interrupt" not in err_msg.lower() else err_msg,
                    partial_text=redacted_text,
                    partial_thinking=redacted_thinking,
                    thread_id=tid,
                    turn_id=tracker.turn_id or turn_id,
                    terminal_status="interrupted",
                )
            if (tracker.error or tracker.terminal_status == "failed") and not tracker.budget_exceeded:
                raise TurnExecutionError(
                    f"Codex turn failed: {tracker.error or 'failed'}",
                    partial_text=redacted_text,
                    partial_thinking=redacted_thinking,
                    thread_id=tid,
                    turn_id=tracker.turn_id or turn_id,
                    terminal_status="error",
                    outcome_unknown=(tracker.terminal_status not in ("failed", "completed")
                                     or (tracker.goal_mode and tracker.terminal_status == "completed"
                                         and not tracker.goal_cleared and str((tracker.goal_state or {}).get("status")
                                                                            or "").lower() not in _HALTED_CODEX_GOAL_STATUSES)),
                )
            if interview:
                with tracker.input_lock:
                    if (tracker.terminal_status != "completed" or not tracker.answered_batches
                            or tracker.answered_batches != tracker.question_batches):
                        raise TurnExecutionError(
                            t("codex.interview_incomplete", turn_locale),
                            partial_text=redacted_text, thread_id=tid, turn_id=tracker.turn_id or turn_id,
                        )
            return {
                "transport": transport,
                "thread_id": tid,
                "turn_id": tracker.turn_id or turn_id,
                "turns_completed": tracker.turns_completed or (1 if redacted_text else 0),
                "model": resolved_model or "codex",
                "effort": clean_effort,
                "thinking": redacted_thinking,
                "response": redacted_text,
                "goal_state": dict(tracker.goal_state) if tracker.goal_state else None,
                "goal_cleared": tracker.goal_cleared,
                "usage": {"total_tokens": tracker.total_tokens, **tracker.token_usage} if (tracker.total_tokens or tracker.token_usage) else {},
                "diff": tracker.latest_diff,
                "plan": tracker.latest_plan,
                "rate_limits": tracker.rate_limits,
                "prompt_delivered": (not used_native_review),
                **({"answered_question_batches": tracker.answered_batches} if interview else {}),
            }
        finally:
            tracker.detach_callbacks()
            with self._state_lock:
                if self._turns_by_thread.get(tid) is tracker:
                    self._turns_by_thread.pop(tid, None)
                for seen_tid in set([tracker.turn_id, *tracker.turn_ids]):
                    if seen_tid and self._turns_by_id.get(seen_tid) is tracker:
                        self._turns_by_id.pop(seen_tid, None)
            if restore_needed:
                set_prior_mode(restore_turn=tracker.turn_id)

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
            return False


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
) -> Dict[str, Any]:
    binary = codex_bin or find_codex_bin()
    if not binary:
        raise RuntimeError("Codex CLI (`codex`) not found on PATH.")
    if sandbox != "danger-full-access":
        policy = resolve_codex_access_policy("read-only" if sandbox == "read-only" else "workspace-edit")
        raise PermissionError(t(policy["reason_key"], current_locale()))
    if cancellation_requested is not None and cancellation_requested():
        raise TurnCancelledError(t("codex.cancelled", current_locale()), thread_id=thread_id or "")
    clean_prompt = redact_text(prompt)
    cwd = workspace_path if workspace_path and Path(workspace_path).is_dir() else None

    with tempfile.TemporaryDirectory(prefix="concile-codex-") as tmp_dir:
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
            if model:
                cmd.extend(["-m", model])
            if effort and effort.lower() in _VALID_EFFORTS:
                cmd.extend(["-c", f'model_reasoning_effort="{effort.lower()}"'])
            cmd.extend(build_codex_mcp_override_args(mcp_profile))
            cmd.extend([thread_id, "-"])
            transport = "codex_exec_resume"
        else:
            cmd = [binary, "exec", "--skip-git-repo-check", "--sandbox", sandbox, "-o", str(out_file)]
            if cwd:
                cmd.extend(["-C", cwd])
            if model:
                cmd.extend(["-m", model])
            if effort and effort.lower() in _VALID_EFFORTS:
                cmd.extend(["-c", f'model_reasoning_effort="{effort.lower()}"'])
            cmd.extend(build_codex_mcp_override_args(mcp_profile))
            cmd.append("-")
            transport = "codex_exec"

        if subprocess.run is not _REAL_SUBPROCESS_RUN:
            # Preserve test monkeypatching of `subprocess.run` while real runs use cancellable `Popen`.
            try:
                completed = subprocess.run(
                    cmd,
                    input=clean_prompt,
                    cwd=cwd,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=max(1, int(timeout)),
                )
            except subprocess.TimeoutExpired as exc:
                raise TurnTimeoutError(
                    t("codex.timeout_total", current_locale(), timeout=int(timeout)),
                    thread_id=thread_id or "",
                    outcome_unknown=True,
                ) from exc
            raw_stdout = completed.stdout or ""
            raw_stderr = completed.stderr or ""
            returncode = completed.returncode
        else:
            proc = subprocess.Popen(
                cmd,
                cwd=cwd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=child_seat_env(),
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
                    pass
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
                        pass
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
                if proc.poll() is None:
                    terminate_tree(proc, grace=1.0)
                t_out.join(timeout=1.0)
                t_err.join(timeout=1.0)
                if on_proc_finished is not None:
                    on_proc_finished(proc)
            raw_stdout = "".join(stdout_buf)
            raw_stderr = "".join(stderr_buf)
            if cancelled:
                raise TurnCancelledError(
                    t("codex.cancelled", current_locale()),
                    partial_text=truncate_text(redact_text(raw_stdout.strip()), 120_000) if raw_stdout.strip() else "",
                    thread_id=thread_id or "",
                )
            if timed_out:
                raise TurnTimeoutError(
                    t("codex.timeout_total", current_locale(), timeout=int(timeout)),
                    partial_text=truncate_text(redact_text(raw_stdout.strip()), 120_000) if raw_stdout.strip() else "",
                    thread_id=thread_id or "",
                    outcome_unknown=True,
                )
            returncode = proc.returncode
        text = ""
        if out_file.is_file():
            try:
                text = out_file.read_text(encoding="utf-8", errors="replace").strip()
            except OSError:
                text = ""
        if not text:
            text = raw_stdout.strip()
        if returncode != 0:
            err_msg = redact_text(raw_stderr)[:600]
            if thread_id and is_session_not_found_error(err_msg, expected_session_id=thread_id):
                raise SessionResumeError(f"Codex-Thread {thread_id} nicht mehr auffindbar: {err_msg}")
            raise TurnExecutionError(
                f"codex exec exited {returncode}: {err_msg or 'no output'}",
                partial_text=truncate_text(redact_text(text), 120_000) if text else "",
                thread_id=thread_id or "",
                terminal_status="error",
                exit_code=returncode,
            )
        return {
            "transport": transport,
            "thread_id": thread_id or "",
            "turn_id": "",
            "model": model or "codex",
            "effort": effort or "",
            "thinking": "",
            "response": truncate_text(redact_text(text), 120_000),
            "prompt_delivered": True,
        }


class CodexAdapter:
    """High-level Codex seat driver: `app-server` primary with `codex exec` fallback."""

    supports_warm_followup: bool = True
    supports_mid_turn_steering: bool = True
    supports_progress_timeout: bool = True
    supports_mcp_profile: bool = True

    def __init__(
        self,
        codex_bin: Optional[str] = None,
        prefer_app_server: bool = True,
        *,
        approval_bridge_enabled: bool = True,
        daemon_socket: Optional[Path] = None,
    ) -> None:
        configured_socket = daemon_socket or os.environ.get("CONCILE_CODEX_DAEMON_SOCKET")
        self._codex_bin = codex_bin
        self._prefer_app_server = prefer_app_server
        self._approval_bridge_enabled = bool(approval_bridge_enabled)
        self._client = CodexAppServerClient(
            codex_bin=codex_bin,
            approval_bridge_enabled=self._approval_bridge_enabled,
            daemon_socket=Path(configured_socket) if configured_socket else None,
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

    @property
    def supports_daemon_reattach(self) -> bool:
        return self._prefer_app_server and self._client.daemon_socket is not None

    def daemon_identity(self) -> str:
        if not self.supports_daemon_reattach:
            return ""
        identity = socket_identity(self._client.daemon_socket)
        with self._client._state_lock:
            connection = self._client._daemon
            if connection is not None and connection.identity != identity:
                raise ConnectionError("Configured Codex daemon changed while connected.")
        return identity

    def observe_attached_turn(self, thread_id: str, turn_id: str, *, daemon_identity: str, objective: str,
                              goal_created_at: int) -> Dict[str, Any]:
        """Observe a known turn and its goal without issuing a turn or changing execution policy."""
        if not thread_id or not turn_id or not daemon_identity or self.daemon_identity() != daemon_identity:
            raise ValueError("Codex daemon or recovery identity mismatch.")
        thread = self.read_thread(thread_id, include_turns=True).get("thread") or {}
        if thread.get("id") != thread_id:
            raise RuntimeError("Codex did not return the recorded thread.")
        from concile.codex_recovery import active_goal_turn, read_codex_turn_pages, validate_turn_history
        turns = validate_turn_history(thread.get("turns") or [])
        if not any(isinstance(item, dict) and item.get("id") == turn_id for item in turns):
            turns = read_codex_turn_pages(self.list_turns, thread_id)
        original = next((t for t in turns if isinstance(t, dict) and t.get("id") == turn_id), None)
        if not original:
            raise RuntimeError("Recorded Codex turn is unavailable on this daemon.")
        goal = self.get_goal(thread_id).get("goal")
        if (not isinstance(goal, dict) or goal.get("threadId") != thread_id or not objective
                or goal.get("objective") != objective or type(goal_created_at) is not int
                or goal_created_at <= 0 or goal.get("createdAt") != goal_created_at or not isinstance(goal.get("status"), str)):
            raise RuntimeError("Recorded Codex goal is unavailable on this daemon.")
        # Independent turns can share a thread. Only the native `rootTurnId` lineage
        # establishes authority to observe, display or interrupt a later turn.
        lineage = turns[turns.index(original):]
        if any(not isinstance(t, dict) or t.get("rootTurnId") != turn_id for t in lineage[1:]):
            raise RuntimeError("An independent Codex turn followed the journaled turn.")
        active = [t.get("id") for t in lineage if
                  str(t.get("status")).lower() in {"inprogress", "in_progress", "active", "running"}]
        if len(active) > 1 or (active and active_goal_turn(turns, turn_id) != active[0]):
            raise RuntimeError("Codex reported ambiguous active turns.")
        if self.daemon_identity() != daemon_identity:
            raise ConnectionError("Codex daemon changed during recovery.")
        completed_text = [_extract_item_text(item) for t in lineage for item in t.get("items", [])
                          if isinstance(item, dict) and item.get("type") == "agentMessage"]
        terminal_failure = next((str(t["status"]) for t in reversed(lineage)
                                 if str(t.get("status")).lower() in {"interrupted", "failed", "cancelled", "canceled"}), "")
        return {
            "thread_id": thread_id, "turn_id": turn_id, "active_turn_id": active[0] if active else "",
            "turn_status": terminal_failure or str(lineage[-1].get("status") or ""), "goal_status": goal["status"],
            "goal_tokens": goal.get("tokensUsed"), "response": truncate_text(redact_text("\n".join(completed_text)), 120_000),
        }

    def attach_turn(self, thread_id: str, turn_id: str, *, daemon_identity: str, objective: str,
                    goal_created_at: int, on_server_request: Optional[Callable[[Dict[str, Any]], Dict[str, Any]]] = None):
        """Subscribe to the original native execution and register its new interaction handler."""
        def snapshot():
            return self.observe_attached_turn(thread_id, turn_id, daemon_identity=daemon_identity,
                                              objective=objective, goal_created_at=goal_created_at)

        proof = snapshot()
        if not proof["active_turn_id"] or proof["goal_status"].lower() != "active":
            return False
        tracker = None
        if on_server_request is not None:
            tracker = _TurnTracker(thread_id, None, None, None, goal_mode=True, on_server_request=on_server_request)
            tracker.turn_id = proof["active_turn_id"]
            def validate_request(candidate: str) -> bool:
                current = snapshot()
                return current["active_turn_id"] == candidate and current["goal_status"].lower() == "active"
            tracker.recovery_validate = validate_request
            with self._client._state_lock:
                connection = self._client._daemon
                if (connection is None or connection.identity != daemon_identity
                        or thread_id in self._client._turns_by_thread):
                    raise RuntimeError("Codex recovery cannot bind a handler to this connection.")
                tracker.recovery_connection = connection
                # The daemon may emit a server request before the thread/resume ACK.
                self._client._turns_by_thread[thread_id] = tracker
        try:
            resumed = self._client._request("thread/resume", {"threadId": thread_id})
            if (resumed.get("thread") or {}).get("id") != thread_id or self.daemon_identity() != daemon_identity:
                raise RuntimeError("Codex failed to attach the requested thread.")
            after = snapshot()
            if after["active_turn_id"]:
                return after["active_turn_id"]
            if after["turn_status"].lower() not in ("completed", "failed", "interrupted", "cancelled", "canceled"):
                raise RuntimeError("Codex turn identity changed during subscription.")
            return proof["active_turn_id"]
        except BaseException:
            if tracker is not None:
                self.detach_turn(thread_id)
            raise

    def detach_turn(self, thread_id: str) -> None:
        with self._client._state_lock:
            tracker = self._client._turns_by_thread.get(thread_id)
            if tracker is not None and tracker.recovery_validate is not None:
                tracker.done.set()
                self._client._turns_by_thread.pop(thread_id)

    def _client_for_profile(self, mcp_profile: str = "lean") -> CodexAppServerClient:
        norm = "full" if str(mcp_profile or "lean").strip().lower() == "full" else "lean"
        if norm != "full" or self._client.daemon_socket is not None:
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

    def fork_thread(self, thread_id: str) -> Dict[str, Any]:
        return self._client_for_thread(thread_id).fork_thread(thread_id)

    def list_skills(self, workspace_path: str = "") -> List[Dict[str, Any]]:
        try:
            return self._client.list_skills(workspace_path)
        except Exception:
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
            raise PermissionError(t(policy.get("reason_key") or "policy.codex_read_only_unavailable", current_locale()))
        effective_sandbox = map_access_to_sandbox(mode_norm)
        eff_seat = str(seat_handle or "").strip()
        if not eff_seat and run_key and ":" in run_key:
            eff_seat = run_key.rsplit(":", 1)[1]
        eff_room = str(room_id or "").strip()
        if not eff_room and run_key and ":" in run_key:
            eff_room = run_key.rsplit(":", 1)[0]
        eff_run = str(run_id or run_key or "").strip()
        turn_started = [False]
        mutating_sent = [False]
        authority_failed = False
        bound_thread_id = thread_id
        slash_name = str((slash_command or {}).get("name") or "").strip().lower()
        forbid_exec_fallback = bool(self.supports_daemon_reattach or (slash_command or {}).get("skill_path") or output_schema or attachment_inputs or goal_mode or slash_name in ("goal", "compact", "review", "grill-me"))

        def _on_bound(tid: str, transport: str) -> None:
            nonlocal authority_failed, bound_thread_id
            if on_session_bound is not None:
                try:
                    on_session_bound(tid, transport)
                except Exception:
                    authority_failed = True
                    raise
            bound_thread_id = tid
            if tid:
                with self._profile_client_lock:
                    self._thread_profiles[tid] = norm_mcp

        def _on_mutating(method_name: str) -> None:
            nonlocal authority_failed
            # I6: Call pre-send journal/fence hook FIRST — if it raises, abort BEFORE any wire RPC!
            if on_mutating_send is not None:
                try:
                    on_mutating_send(method_name)
                except Exception:
                    authority_failed = True
                    raise
            mutating_sent[0] = True

        def _on_started(tid: str, turn_id: str) -> None:
            turn_started[0] = True
            mutating_sent[0] = True
            if tid and turn_id:
                self.register_active_turn(
                    room_id=eff_room,
                    seat_handle=eff_seat or "codex",
                    run_id=eff_run,
                    thread_id=tid,
                    turn_id=turn_id,
                    mcp_profile=norm_mcp,
                )
            if tid and turn_id and cancellation_requested is not None and cancellation_requested():
                # The stop may predate registration. Keep the reader free to handle the interrupt ACK.
                threading.Thread(target=active_client.interrupt_turn, args=(tid, turn_id),
                                 daemon=True, name="concile-codex-late-stop").start()
            if on_turn_started is not None:
                on_turn_started(tid, turn_id)

        def _run_exec() -> Dict[str, Any]:
            supervised = bool(eff_room or eff_run or on_session_bound or on_mutating_send)
            if supervised:
                if not bound_thread_id or not on_session_bound or not on_mutating_send:
                    raise RuntimeError(t("policy.codex_exec_session_required", current_locale()))
                _on_bound(bound_thread_id, "codex_exec_resume")
            _on_mutating("codex/exec")
            exec_key = f"{eff_room}:{eff_seat or 'codex'}" if eff_room else eff_run
            def _reg_exec(p: subprocess.Popen) -> None:
                if exec_key:
                    with self._active_lock:
                        self._cancelled_exec_keys.discard(exec_key)
                        self._active_exec_procs[exec_key] = p
            def _unreg_exec(p: subprocess.Popen) -> None:
                if exec_key:
                    with self._active_lock:
                        if self._active_exec_procs.get(exec_key) is p:
                            self._active_exec_procs.pop(exec_key, None)
                        self._cancelled_exec_keys.discard(exec_key)
            def _exec_cancelled() -> bool:
                if cancellation_requested is not None and cancellation_requested():
                    return True
                if exec_key:
                    with self._active_lock:
                        return exec_key in self._cancelled_exec_keys
                return False
            try:
                result = run_codex_exec_fallback(
                    prompt, workspace_path=workspace_path, thread_id=bound_thread_id, model=model,
                    effort=effort, sandbox=effective_sandbox, timeout=timeout, codex_bin=self._codex_bin,
                    cancellation_requested=_exec_cancelled,
                    on_proc_started=_reg_exec,
                    on_proc_finished=_unreg_exec,
                    mcp_profile=norm_mcp,
                )
                if on_context_delivered is not None:
                    on_context_delivered()
            except TurnCancelledError:
                raise
            except Exception as exc:
                if supervised:
                    # A nonzero CLI exit, timeout or missing response cannot prove that resume did no work.
                    raise TurnExecutionError(
                        str(exc), partial_text=getattr(exc, "partial_text", ""),
                        thread_id=bound_thread_id or "", outcome_unknown=True,
                    ) from exc
                raise
            return result

        if self._prefer_app_server:
            try:
                return active_client.run_turn(
                    prompt,
                    workspace_path=workspace_path,
                    thread_id=thread_id,
                    model=model,
                    effort=effort,
                    sandbox=effective_sandbox,
                    timeout=timeout,
                    idle_timeout=idle_timeout,
                    max_timeout=max_timeout,
                    **({"output_schema": output_schema} if output_schema else {}),
                    **({"attachment_inputs": attachment_inputs} if attachment_inputs else {}),
                    slash_command=slash_command,
                    goal_mode=goal_mode,
                    budget_tokens=budget_tokens,
                    on_delta=on_delta,
                    on_thinking=on_thinking,
                    on_status=on_status,
                    on_turn_started=_on_started,
                    on_session_bound=_on_bound,
                    on_mutating_send=_on_mutating,
                    on_goal_event=on_goal_event,
                    on_context_delivered=on_context_delivered,
                    on_server_request=on_server_request if self._approval_bridge_enabled else None,
                    cancellation_requested=cancellation_requested,
                )
            except (TimeoutError, SessionResumeError, TurnCancelledError) as ctrl_exc:
                if isinstance(ctrl_exc, TimeoutError) and not isinstance(ctrl_exc, TurnTimeoutError) and (mutating_sent[0] or turn_started[0]):
                    try:
                        setattr(ctrl_exc, "outcome_unknown", True)
                    except Exception:
                        pass
                raise
            except Exception as app_exc:
                from concile.execution_ledger import LeaseError

                if (
                    mutating_sent[0]
                    or turn_started[0]
                    or forbid_exec_fallback
                    or authority_failed
                    or isinstance(app_exc, (LeaseError, TurnExecutionError, CodexRpcRejectedError))
                ):
                    if mutating_sent[0] and not isinstance(app_exc, (LeaseError, CodexRpcRejectedError, TurnExecutionError)):
                        try:
                            setattr(app_exc, "outcome_unknown", True)
                        except Exception:
                            pass
                    raise
                res = _run_exec()
                res["fallback_reason"] = redact_text(str(app_exc))[:240]
                return res
            finally:
                self.unregister_active_turn(room_id=eff_room, seat_handle=eff_seat or "codex", run_id=eff_run)

        if attachment_inputs:
            raise ValueError(t("attachment.target", current_locale()))
        if slash_name == "grill-me":
            raise ValueError(t("codex.interview_unavailable", current_locale()))
        if forbid_exec_fallback:
            raise RuntimeError("Native Codex `/goal` and `/compact` require `codex app-server`; `codex exec` fallback is disabled.")
        return _run_exec()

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
