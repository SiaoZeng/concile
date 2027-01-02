"""Pi Coding Agent (`pi --mode rpc`) adapter for Concile.

Verified against `pi 1.6.0` RPC protocol (`docs/rpc.md`, `docs/rpc-commands.md`, `docs/json.md`):
- True verified `read-only` mode via `--tools read,grep,find,ls --no-mcp --no-extensions`.
- `workspace-edit` is unavailable because tool selection cannot confine writes to the workspace.
- Transport: the shared `providers.transport.JsonRpcConnection` with the Pi codec
  (`providers.pi.protocol.PiRpcCodec`): binary LF-only framing (U+2028/U+2029 inside JSON strings never
  break records), one FIFO writer, a bounded redacted stderr tail, exactly-once termination. Every agent
  event runs in ONE dispatch lane, and every command is sent keyed to that lane, so a command's answer
  (e.g. a settlement probe) is only delivered after every event Pi wrote before it has been handled.
- Native mid-turn steering, cancellation (`abort`), session persistence
  (`--session-dir`, `--session`, `--fork`), thinking level (`--thinking` / `set_thinking_level`),
  and live model catalog (`get_available_models`).
- Honest error propagation preserving partial output and usage on error/cancel/timeout.
- Usage: the sum over every assistant message of the turn (`providers.pi.protocol.PiTurnUsage`).

Turn settlement (`docs/rpc.md` "Run lifecycle", `docs/json.md`): `agent_end` only closes one
low-level run; auto-retry, overflow recovery, compaction and queued steering/follow-up messages can
still follow. A turn therefore ends only when Pi emits `agent_settled` AND a `get_state` probe
confirms `!isStreaming && !isCompacting && pendingMessageCount == 0`. Every agent activity
(`agent_start`, `auto_retry_start`, `compaction_start`, `agent_settled`, an outgoing steer) bumps a
per-turn generation counter, so a probe answered for an older generation is ignored. At most
`_SETTLE_PROBE_MAX_ATTEMPTS` probes are spent per generation; when they cannot confirm settlement
the process is replaced (terminated and evicted from the warm pool, so the next turn resumes the
session in a fresh process) and the turn fails with an explicit `outcome_unknown` terminal status.
The same holds for a `prompt` Pi never answers (timeout, connection lost after the send): Pi may
already run it, so the run is aborted (the process closed if the abort is not confirmed), the turn
fails `outcome_unknown` and every outcome-unknown turn retires its warm process. A Stop before the
prompt was sent (while the model or thinking level is set) ends the turn as cancelled and never
starts a new process for it.

Steering uses `prompt` with `streamingBehavior: "steer"` (`docs/rpc-commands.md` "prompt"): it
expands skill commands and prompt templates, reports a `disposition`, and starts a run when Pi is
already idle instead of erroring like a bare `prompt` during streaming.

No version gating: Concile's supported minimum is pi 1.6.0 (`providers/compat.json`).
Every RPC feature used here predates it (pi 1.6.0 `CHANGELOG.md`): `prompt.streamingBehavior` 0.32.2,
`agent_settled` 0.80.4, `prompt` `disposition` 0.99.0, `agent_settled.aborted` 1.1.0. An older Pi
without `agent_settled` never settles a turn here; it fails closed via the idle/total deadline.

Settlement design adapted from t3code (MIT License, Copyright (c) 2026 T3 Tools Inc.),
`packages/provider-pi/src/server/adapter.ts` (`scheduleSettleProbe`, `settleProbeGeneration`).

Pure Python 3.9+ standard library — zero external runtime dependencies.
"""

from __future__ import annotations

import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from concile.i18n import current_locale, t
from concile.log import RateLimiter, get_logger
from concile.proc_utils import child_seat_env, popen_group_kwargs, validate_resume_id
from concile.providers.pool import GROUP_PI, Lease, PoolBinding, SessionBusyError, SessionPool
from concile.providers.pi.protocol import (
    DRIVER,
    EXTENSION_UI_REQUEST,
    LABEL,
    PI_THINKING_LEVELS,
    TRANSPORT,
    PiRpcCodec,
    PiTurnUsage,
    extract_message_blocks,
    fallback_models,
    find_pi_bin,
    normalize_pi_models,
    normalize_thinking_level,
    pi_state_is_idle,
    resolve_pi_access_policy,
)
from concile.providers.transport.rpc_connection import (
    DEFAULT_LANE,
    JsonRpcConnection,
    Notification,
    RpcConnectionClosed,
    RpcError,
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
    validate_cli_token,
)

DeltaCallback = Callable[[str, str], None]
StatusCallback = Callable[[str], None]
logger = get_logger(__name__)
_LOG_LIMITER = RateLimiter(30.0)

# Settlement probe budget per generation (t3code: SETTLE_PROBE_MAX_ATTEMPTS / SETTLE_PROBE_RETRY_DELAY).
_SETTLE_PROBE_MAX_ATTEMPTS = 3
_SETTLE_PROBE_TIMEOUT_S = 5.0
_SETTLE_PROBE_RETRY_DELAY_S = 0.1
# Grace for `pi` to exit on stdin EOF before the process group is terminated.
_CLOSE_GRACE_S = 1.5
# Bound for handling the events read before a connection terminated (they still belong into the turn).
_DRAIN_TIMEOUT_S = 2.0
# Bounds (seconds) for Pi's answer to `prompt` (it answers after preflight, once the run started or was queued).
_PROMPT_ACK_TIMEOUT_BOUNDS = (5.0, 30.0)
_MAX_TEXT_CHARS = 120_000
_MAX_THINKING_CHARS = 16_000


class PiRpcError(RuntimeError):
    """Raised when `pi --mode rpc` explicitly rejects a command with `success: false`."""

    def __init__(self, command: str, message: str) -> None:
        clean = redact_text(str(message))
        super().__init__(f"Pi RPC `{command}` failed: {clean}")
        self.command = str(command)
        self.rpc_message = clean


class _InboundBarrier:
    """Counts the events of one connection read (codec, reader thread) vs. handled (dispatch lane)."""

    def __init__(self) -> None:
        self._cond = threading.Condition()
        self._decoded = 0
        self._handled = 0

    def decoded(self) -> None:
        with self._cond:
            self._decoded += 1

    def handled(self) -> None:
        with self._cond:
            self._handled += 1
            self._cond.notify_all()

    def wait_drained(self, timeout: float) -> bool:
        """Wait until every event read so far was handled (the connection's lane keeps dispatching them)."""
        with self._cond:
            return self._cond.wait_for(lambda: self._handled >= self._decoded, timeout)


class _PiTurnTracker:
    def __init__(
        self,
        *,
        on_delta: Optional[DeltaCallback],
        on_thinking: Optional[DeltaCallback],
        on_status: Optional[StatusCallback],
    ) -> None:
        self.on_delta = on_delta
        self.on_thinking = on_thinking
        self.on_status = on_status
        self.text_blocks: Dict[int, List[str]] = {}
        self.think_blocks: Dict[int, List[str]] = {}
        self.final_message_text: str = ""
        self.final_message_thinking: str = ""
        self.tool_calls: List[Dict[str, Any]] = []
        self.usage = PiTurnUsage()
        self.error: str = ""
        self.aborted: bool = False
        self.cancelled: bool = False
        self.stop_reason: str = ""
        self.turns_completed: int = 0
        self.exit_code: Optional[int] = None
        # `agent_end(willRetry != true)` seen and no later run/retry/compaction started.
        self.agent_ended: bool = False
        # Settlement state (see module docstring). `settled` is set only once the turn is over:
        # confirmed by a probe, or ended by close/cancel/process exit.
        self.settle_lock = threading.Lock()
        self.generation: int = 0
        self.settle_wanted: bool = False
        self.compacting: bool = False
        self.probe_request: Optional[int] = None
        self.probe_attempts: int = 0
        self.settle_unconfirmed: bool = False
        # Set under `settle_lock` by the probe that confirms idleness; from then on no steer may join this turn.
        self.idle_confirmed: bool = False
        self.wake = threading.Event()
        self.settled = threading.Event()
        self.last_activity: float = time.monotonic()
        self._last_delta_cb: float = 0.0
        self._last_think_cb: float = 0.0
        self._last_emitted_text: str = ""
        self._last_emitted_thinking: str = ""

    def touch(self) -> None:
        self.last_activity = time.monotonic()

    def has_active_tools(self) -> bool:
        return any(
            str(tc.get("status") or "").strip().lower() == "running"
            for tc in list(self.tool_calls)
        )

    # ---------------------------------------------------------------- settlement
    def _bump_locked(self) -> None:
        self.generation += 1
        self.probe_attempts = 0
        self.probe_request = None

    def note_activity(self, *, clears_settle: bool = True) -> None:
        """Agent activity: probes answered for an older generation become stale."""
        with self.settle_lock:
            self._bump_locked()
            if clears_settle:
                self.settle_wanted = False

    def request_settle(self) -> None:
        """Settlement signal (`agent_settled`): Pi reports no remaining automatic work; a probe must confirm."""
        with self.settle_lock:
            self._bump_locked()
            self.settle_wanted = True
            self.probe_request = self.generation
        self.wake.set()

    def claim_steer(self) -> bool:
        """Admit a steer into this turn unless settlement is already confirmed.

        Atomic with `probe_verdict`: either the steer bumps the generation first (an in-flight probe
        turns stale and the turn waits for the steered work) or the probe confirmed idleness first
        (the steer is refused instead of starting an orphan Pi run outside any Concile turn).
        """
        with self.settle_lock:
            if self.idle_confirmed or self.settled.is_set():
                return False
            self._bump_locked()
            return True

    def rearm_probe(self) -> None:
        """Re-probe the current generation when settlement is pending (compaction/retry/steer done)."""
        with self.settle_lock:
            if not self.settle_wanted or self.compacting:
                return
            self.probe_request = self.generation
        self.wake.set()

    def take_probe_request(self) -> Optional[int]:
        with self.settle_lock:
            gen = self.probe_request
            self.probe_request = None
            return gen

    def begin_probe(self, generation: int) -> int:
        """Count one probe for `generation`; returns its attempt number, or 0 when the generation is stale."""
        with self.settle_lock:
            if generation != self.generation:
                return 0
            self.probe_attempts += 1
            return self.probe_attempts

    def probe_verdict(self, generation: int, data: Dict[str, Any]) -> str:
        """`stale` (newer activity since the probe), `busy` (Pi still works) or `idle` (turn settled)."""
        with self.settle_lock:
            if generation != self.generation:
                return "stale"
            if self.compacting or not pi_state_is_idle(data):
                return "busy"
            self.settle_wanted = False
            self.idle_confirmed = True
            return "idle"

    def finish(self) -> None:
        self.settled.set()
        self.wake.set()

    def transport_closed(self, error: RpcConnectionClosed) -> None:
        """The `pi` process exited (or its pipes broke) while this turn was open."""
        if self.settled.is_set():
            return
        self.exit_code = error.exit_code
        if not self.cancelled and not self.aborted and (error.exit_code not in (0, None) or not self.agent_ended):
            message = "Pi RPC process exited unexpectedly"
            if error.exit_code is not None:
                message = f"{message} (code {error.exit_code})"
            tail = error.stderr_tail.strip()
            if tail:
                message = f"{message}: {tail[-300:]}"
            self.error = self.error or message
        self.finish()

    # ---------------------------------------------------------------- text
    def current_text(self) -> str:
        if self.text_blocks:
            ordered = ["".join(self.text_blocks[idx]) for idx in sorted(self.text_blocks)]
            joined = "".join(ordered)
            if joined:
                return joined
        return self.final_message_text

    def current_thinking(self) -> str:
        if self.think_blocks:
            ordered = ["".join(self.think_blocks[idx]) for idx in sorted(self.think_blocks)]
            joined = "".join(ordered)
            if joined:
                return joined
        return self.final_message_thinking

    def _callback(self, fn: Optional[Callable[..., None]], what: str, *args: Any) -> None:
        if fn is None:
            return
        try:
            fn(*args)
        except Exception:
            if _LOG_LIMITER.allow(f"Pi {what} callback failed"):
                logger.debug("Pi %s callback failed", what, exc_info=True)

    def status(self, text: str) -> None:
        self._callback(self.on_status, "status", text)

    def append_text_delta(self, content_index: int, delta: str) -> None:
        if not delta:
            return
        self.text_blocks.setdefault(content_index, []).append(delta)
        now = time.monotonic()
        if self.on_delta is not None and now - self._last_delta_cb >= 0.1:
            self._last_delta_cb = now
            full = self.current_text()
            self._last_emitted_text = full
            self._callback(self.on_delta, "on_delta", full, delta)

    def set_text_block(self, content_index: int, content: str) -> None:
        if content:
            self.text_blocks[content_index] = [content]

    def append_thinking_delta(self, content_index: int, delta: str) -> None:
        if not delta:
            return
        self.think_blocks.setdefault(content_index, []).append(delta)
        now = time.monotonic()
        if self.on_thinking is not None and now - self._last_think_cb >= 0.15:
            self._last_think_cb = now
            full = self.current_thinking()
            self._last_emitted_thinking = full
            self._callback(self.on_thinking, "on_thinking", full, delta)

    def set_thinking_block(self, content_index: int, content: str) -> None:
        if content:
            self.think_blocks[content_index] = [content]

    def flush_text(self) -> None:
        full_text = self.current_text()
        if self.on_delta is not None and full_text and full_text != self._last_emitted_text:
            self._last_emitted_text = full_text
            self._callback(self.on_delta, "final on_delta", full_text, "")

    def flush_callbacks(self) -> None:
        self.flush_text()
        full_think = self.current_thinking()
        if self.on_thinking is not None and full_think and full_think != self._last_emitted_thinking:
            self._last_emitted_thinking = full_think
            self._callback(self.on_thinking, "final on_thinking", full_think, "")

    def final_text(self) -> str:
        return (self.final_message_text or self.current_text()).strip()

    def final_thinking(self) -> str:
        return (self.final_message_thinking or self.current_thinking()).strip()

    def partials(self) -> Dict[str, str]:
        """Flushed, redacted and truncated `partial_text` / `partial_thinking` of the turn so far."""
        self.flush_callbacks()
        text, thinking = self.final_text(), self.final_thinking()
        return {
            "partial_text": truncate_text(redact_text(text), _MAX_TEXT_CHARS) if text else "",
            "partial_thinking": truncate_text(redact_text(thinking), _MAX_THINKING_CHARS) if thinking else "",
        }

    # ---------------------------------------------------------------- agent events
    def handle(self, rtype: str, rec: Dict[str, Any]) -> None:
        """Apply one Pi agent event (`docs/json.md`); unknown event types only count as activity."""
        handler = _RECORD_HANDLERS.get(rtype)
        if handler is not None:
            handler(self, rec)

    def _on_agent_start(self, rec: Dict[str, Any]) -> None:
        self.agent_ended = False
        self.usage.run_started()
        self.note_activity()

    def _on_message_update(self, rec: Dict[str, Any]) -> None:
        self.usage.snapshot(rec.get("usage"))
        ev = rec.get("assistantMessageEvent")
        if not isinstance(ev, dict):
            return
        ev_type = str(ev.get("type") or "").strip()
        try:
            cidx = int(ev.get("contentIndex") or 0)
        except (TypeError, ValueError):
            cidx = 0
        if ev_type == "text_delta":
            self.append_text_delta(cidx, str(ev.get("delta") or ""))
        elif ev_type == "text_end":
            self.set_text_block(cidx, str(ev.get("content") or ""))
            self.flush_text()  # the tool call after this block can run for minutes without new text
        elif ev_type == "thinking_delta":
            self.append_thinking_delta(cidx, str(ev.get("delta") or ""))
        elif ev_type == "thinking_end":
            self.set_thinking_block(cidx, str(ev.get("content") or ""))
        elif ev_type == "toolcall_start":
            self.status(f"Pi: calling {ev.get('toolName') or ev.get('name') or 'tool'}")
        elif ev_type == "error":
            reason = str(ev.get("reason") or "").strip().lower()
            err_obj = ev.get("error")
            if reason == "aborted":
                self.aborted = True
            else:
                msg = (
                    err_obj.get("errorMessage") or err_obj.get("message")
                    if isinstance(err_obj, dict)
                    else str(err_obj or reason or "provider stream error")
                )
                self.error = redact_text(str(msg))

    def _on_tool_start(self, rec: Dict[str, Any]) -> None:
        tc = {
            "tool_call_id": str(rec.get("toolCallId") or ""),
            "tool_name": str(rec.get("toolName") or "tool"),
            "status": "running",
        }
        self.tool_calls.append(tc)
        self.status(f"Pi: {tc['tool_name']}")

    def _on_tool_end(self, rec: Dict[str, Any]) -> None:
        tc_id = str(rec.get("toolCallId") or "")
        duration_ms = rec.get("durationMs")
        for tc in reversed(self.tool_calls):
            if tc_id and tc.get("tool_call_id") == tc_id:
                tc["status"] = "error" if bool(rec.get("isError", False)) else "completed"
                if duration_ms is not None:
                    tc["duration_ms"] = duration_ms
                break

    def _note_stop(self, msg: Dict[str, Any], default_error: str) -> None:
        stop_reason = str(msg.get("stopReason") or "").strip().lower()
        if stop_reason:
            self.stop_reason = stop_reason
        if stop_reason == "aborted":
            self.aborted = True
        elif stop_reason == "error" or msg.get("errorMessage"):
            self.error = redact_text(str(msg.get("errorMessage") or default_error))

    def _on_message(self, rec: Dict[str, Any], *, turn_end: bool) -> None:
        msg = rec.get("message")
        if isinstance(msg, dict) and str(msg.get("role") or "") == "assistant":
            text_out, think_out = extract_message_blocks(msg)
            if text_out:
                self.final_message_text = text_out
            if think_out:
                self.final_message_thinking = think_out
            (self.usage.turn_end if turn_end else self.usage.message_end)(msg.get("usage"))
            self._note_stop(msg, "Pi turn error")

    def _on_message_end(self, rec: Dict[str, Any]) -> None:
        self._on_message(rec, turn_end=False)

    def _on_turn_end(self, rec: Dict[str, Any]) -> None:
        self._on_message(rec, turn_end=True)
        self.turns_completed += 1

    def _on_auto_retry_start(self, rec: Dict[str, Any]) -> None:
        self.agent_ended = False
        self.note_activity()
        # The failed attempt is superseded; its streamed blocks must not prefix the retried answer.
        self.text_blocks.clear()
        self.think_blocks.clear()
        self.final_message_text = ""
        self.final_message_thinking = ""
        self.status(f"Pi: retrying (attempt {rec.get('attempt', '?')})")

    def _on_auto_retry_end(self, rec: Dict[str, Any]) -> None:
        if rec.get("success") is False:
            self.error = redact_text(str(rec.get("finalError") or "Pi auto-retry failed"))
        elif rec.get("success") is True:
            # A successful retry supersedes the failure recorded for the earlier attempt.
            self.error = ""
        self.rearm_probe()

    def _on_compaction_start(self, rec: Dict[str, Any]) -> None:
        self.agent_ended = False
        with self.settle_lock:
            self.compacting = True
        # Compaction can follow `agent_settled` (extension-started); keep the pending settlement.
        self.note_activity(clears_settle=False)

    def _on_compaction_end(self, rec: Dict[str, Any]) -> None:
        with self.settle_lock:
            self.compacting = False
        self.rearm_probe()

    def _on_agent_end(self, rec: Dict[str, Any]) -> None:
        msgs = rec.get("messages")
        last = next((m for m in reversed(msgs) if isinstance(m, dict) and str(m.get("role") or "") == "assistant"),
                    None) if isinstance(msgs, list) else None
        if last is not None:
            text_out, think_out = extract_message_blocks(last)
            if text_out and not self.final_message_text:
                self.final_message_text = text_out
            if think_out and not self.final_message_thinking:
                self.final_message_thinking = think_out
            self._note_stop(last, "Pi agent error")
        self.usage.agent_end(last.get("usage") if last is not None else None)
        if rec.get("willRetry") is not True:
            self.agent_ended = True

    def _on_agent_settled(self, rec: Dict[str, Any]) -> None:
        if rec.get("aborted") is True:
            self.aborted = True
        self.request_settle()

    def _on_extension_error(self, rec: Dict[str, Any]) -> None:
        self.status(f"Pi extension error: {redact_text(str(rec.get('error') or 'Pi extension error'))[:120]}")


_RECORD_HANDLERS: Dict[str, Callable[[_PiTurnTracker, Dict[str, Any]], None]] = {
    "agent_start": _PiTurnTracker._on_agent_start,
    "message_update": _PiTurnTracker._on_message_update,
    "tool_execution_start": _PiTurnTracker._on_tool_start,
    "tool_execution_end": _PiTurnTracker._on_tool_end,
    "message_end": _PiTurnTracker._on_message_end,
    "turn_end": _PiTurnTracker._on_turn_end,
    "auto_retry_start": _PiTurnTracker._on_auto_retry_start,
    "auto_retry_end": _PiTurnTracker._on_auto_retry_end,
    "compaction_start": _PiTurnTracker._on_compaction_start,
    "compaction_end": _PiTurnTracker._on_compaction_end,
    "agent_end": _PiTurnTracker._on_agent_end,
    "agent_settled": _PiTurnTracker._on_agent_settled,
    "extension_error": _PiTurnTracker._on_extension_error,
}


class PiRpcClient:
    """One `pi --mode rpc` subprocess on a `JsonRpcConnection` with the Pi codec (one turn at a time)."""

    def __init__(
        self,
        *,
        pi_bin: Optional[str] = None,
        workspace_path: str = "",
        access_mode: str = "read-only",
        session_dir: Optional[str] = None,
        session_id: Optional[str] = None,
        fork_session: bool = False,
        no_session: bool = False,
        model: Optional[str] = None,
        thinking: Optional[str] = None,
        env: Optional[Dict[str, str]] = None,
    ) -> None:
        self._pi_bin = pi_bin or find_pi_bin()
        self._workspace_path = normalize_workspace_path(workspace_path) or workspace_path
        self._access_mode = (access_mode or "read-only").strip().lower()
        self._session_dir = str(session_dir).strip() if session_dir else ""
        self._initial_session_id = str(session_id).strip() if session_id else ""
        self._fork_session = bool(fork_session)
        self._no_session = bool(no_session)
        self._initial_model = str(model).strip() if model else ""
        self._initial_thinking = normalize_thinking_level(thinking)
        self._env = dict(env) if env else None

        self._state_lock = threading.Lock()
        self._start_lock = threading.Lock()
        self._conn: Optional[JsonRpcConnection] = None  # the live connection; None once closed or exited
        self._last_conn: Optional[JsonRpcConnection] = None  # keeps the stderr tail after an exit
        self._spawned_cmd: List[str] = []
        self._active_tracker: Optional[_PiTurnTracker] = None
        self._session_id: str = self._initial_session_id
        self._session_file: str = ""
        self._current_model: str = self._initial_model
        self._current_provider: str = ""
        self._current_thinking: str = self._initial_thinking
        self._abort_grace_seconds: float = 5.0
        self._cancel_requested: bool = False
        self._models_snapshot: Optional[Tuple[float, List[Dict[str, Any]]]] = None

    @property
    def session_id(self) -> str:
        with self._state_lock:
            return self._session_id

    @property
    def session_file(self) -> str:
        with self._state_lock:
            return self._session_file

    @property
    def spawned_cmd(self) -> List[str]:
        with self._state_lock:
            return list(self._spawned_cmd)

    def is_alive(self) -> bool:
        with self._state_lock:
            conn = self._conn
        return conn is not None and conn.is_alive()

    @property
    def process(self) -> Any:
        """The live `pi --mode rpc` process (the pool's shutdown escalation), None when not running."""
        with self._state_lock:
            conn = self._conn
        return conn.process if conn is not None else None

    def stderr_tail(self) -> str:
        with self._state_lock:
            conn = self._last_conn
        return conn.stderr_tail()[-2000:] if conn is not None else ""

    def build_command(self) -> List[str]:
        binary = self._pi_bin or find_pi_bin()
        if not binary:
            raise RuntimeError("Pi CLI (`pi`) not found on PATH.")
        policy = resolve_pi_access_policy(self._access_mode)
        if policy["blocked"]:
            raise PermissionError(t(policy["reason_key"], current_locale()))
        cmd: List[str] = [binary, "--mode", "rpc", *policy["cli_flags"]]
        if self._session_dir:
            cmd.extend(["--session-dir", self._session_dir])
        if self._no_session and not self._initial_session_id:
            cmd.append("--no-session")
        elif self._initial_session_id:
            if self._fork_session:
                cmd.extend(["--fork", self._initial_session_id])
            else:
                cmd.extend(["--session", self._initial_session_id])
        if self._initial_model:
            clean_model = validate_cli_token(self._initial_model, "model")
            if clean_model:
                cmd.extend(["--model", clean_model])
        if self._initial_thinking:
            cmd.extend(["--thinking", self._initial_thinking])
        return cmd

    # ------------------------------------------------------------------ connection
    def start(self) -> None:
        with self._start_lock:
            if self.is_alive():
                return
            if self._cancel_requested:
                # A Stop closed the process (or is closing it): never spawn a new one for the stopped turn.
                raise TurnCancelledError("Pi turn was stopped; the RPC process is not restarted.")
            cmd = self.build_command()
            cwd = self._workspace_path if self._workspace_path and Path(self._workspace_path).is_dir() else None
            proc = subprocess.Popen(
                cmd,
                cwd=cwd,
                env=child_seat_env(DRIVER, self._env),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                **popen_group_kwargs(),
            )
            barrier = _InboundBarrier()
            conn = JsonRpcConnection(proc, name=DRIVER, codec=PiRpcCodec(on_notification=barrier.decoded),
                                     close_grace=_CLOSE_GRACE_S)
            conn.on_notification(None, lambda note: self._on_event(note, barrier))
            conn.on_request(EXTENSION_UI_REQUEST, self._on_extension_ui)
            conn.on_close(lambda error: self._on_closed(conn, barrier, error))
            with self._state_lock:
                self._conn, self._last_conn, self._spawned_cmd = conn, conn, list(cmd)
            conn.start()

    def close(self) -> None:
        with self._state_lock:
            conn, self._conn = self._conn, None
            tracker = self._active_tracker
            if tracker is not None and not tracker.settled.is_set():
                if not tracker.error and not tracker.cancelled:
                    tracker.error = "Pi RPC connection closed"
                tracker.finish()
        if conn is not None:
            conn.close()

    def _on_event(self, note: Notification, barrier: _InboundBarrier) -> None:
        """Every Pi agent event, in order, on the connection's single dispatch lane."""
        try:
            with self._state_lock:
                tracker = self._active_tracker
            if tracker is not None and isinstance(note.params, dict):
                tracker.touch()
                tracker.handle(note.method, note.params)
        finally:
            barrier.handled()

    @staticmethod
    def _on_extension_ui(request: ServerRequest) -> Dict[str, Any]:
        # Fail closed: a headless seat answers every extension dialog with `cancelled` so Pi never deadlocks.
        return {"cancelled": True}

    def _on_closed(self, conn: JsonRpcConnection, barrier: _InboundBarrier, error: RpcConnectionClosed) -> None:
        with self._state_lock:
            unexpected = self._conn is conn  # `close()` detaches the connection before closing it
            if unexpected:
                self._conn = None
            tracker = self._active_tracker
        if not unexpected or tracker is None:
            return
        # Events read before the exit (final text, `agent_end`) still belong into the turn.
        if not barrier.wait_drained(_DRAIN_TIMEOUT_S):
            logger.warning("Pi RPC events were still being handled %.1fs after the process exited", _DRAIN_TIMEOUT_S)
        tracker.transport_closed(error)

    def _command(self, cmd_type: str, extra: Optional[Dict[str, Any]] = None, *, timeout: float = 20.0) -> Dict[str, Any]:
        """Send one command and wait for its `response` (keyed to the event lane, see module docstring)."""
        with self._state_lock:
            conn = self._conn
        if conn is None or not conn.is_alive():
            raise RuntimeError("Pi RPC process is not running.")
        try:
            data = conn.request(cmd_type, extra or None, timeout=max(0.1, float(timeout)), key=DEFAULT_LANE)
        except RpcRemoteError as exc:
            raise PiRpcError(cmd_type, exc.rpc_message) from exc
        return data if isinstance(data, dict) else {"value": data}

    # ------------------------------------------------------------------ commands
    def get_state(self, *, timeout: float = 15.0) -> Dict[str, Any]:
        self.start()
        data = self._command("get_state", timeout=timeout)
        self._adopt_state(data)
        return data

    def _adopt_state(self, data: Dict[str, Any]) -> None:
        with self._state_lock:
            sid = str(data.get("sessionId") or "").strip()
            sfile = str(data.get("sessionFile") or "").strip()
            if sid:
                self._session_id = sid
            if sfile:
                self._session_file = sfile
            model_obj = data.get("model")
            if isinstance(model_obj, dict):
                mid = str(model_obj.get("id") or "").strip()
                prov = str(model_obj.get("provider") or "").strip()
                if mid:
                    self._current_model = f"{prov}/{mid}" if prov else mid
                    self._current_provider = prov
            tl = str(data.get("thinkingLevel") or "").strip().lower()
            if tl:
                self._current_thinking = tl

    def get_available_models(self, *, timeout: float = 15.0, force_refresh: bool = False) -> List[Dict[str, Any]]:
        self.start()
        now = time.monotonic()
        with self._state_lock:
            snap = self._models_snapshot
            if not force_refresh and snap is not None and (now - snap[0]) < 300.0:
                return [dict(m) for m in snap[1]]
        data = self._command("get_available_models", timeout=timeout)
        models = normalize_pi_models(data.get("models"))
        with self._state_lock:
            self._models_snapshot = (time.monotonic(), models)
        return [dict(m) for m in models]

    def set_model(self, model: str, *, provider: str = "", timeout: float = 15.0) -> Dict[str, Any]:
        self.start()
        clean = str(model or "").strip()
        prov = str(provider or "").strip()
        model_id = clean
        if not prov:
            catalog = self.get_available_models(timeout=timeout)
            exact = next((item for item in catalog if item["id"] == clean), None)
            candidates = [exact] if exact else [item for item in catalog if item["modelId"] == clean]
            if len(candidates) > 1:
                raise ValueError(f"Ambiguous Pi model {clean!r}. Select a provider-qualified model.")
            if candidates:
                prov = candidates[0]["provider"]
                model_id = candidates[0]["modelId"]
            elif "/" in clean:
                prov, model_id = clean.split("/", 1)
            else:
                with self._state_lock:
                    prov = self._current_provider
        payload: Dict[str, Any] = {"modelId": model_id}
        if prov:
            payload["provider"] = prov
        data = self._command("set_model", payload, timeout=timeout)
        with self._state_lock:
            self._current_model = f"{prov}/{model_id}" if prov else model_id
            if prov:
                self._current_provider = prov
        return data

    def set_thinking_level(self, level: str, *, timeout: float = 15.0) -> Dict[str, Any]:
        self.start()
        norm = normalize_thinking_level(level)
        if not norm:
            raise ValueError(f"Unsupported Pi thinking level: {level!r}")
        data = self._command("set_thinking_level", {"level": norm}, timeout=timeout)
        with self._state_lock:
            self._current_thinking = norm
        return data

    def steer(self, message: str, *, timeout: float = 15.0) -> Dict[str, Any]:
        """Steer the running turn via `prompt` + `streamingBehavior: "steer"` (see module docstring)."""
        if not self.is_alive():
            raise RuntimeError("Pi RPC process is not running.")
        with self._state_lock:
            tracker = self._active_tracker
        # Claiming makes a probe already in flight stale: it answered for the state before this steer.
        if tracker is None or not tracker.claim_steer():
            # RuntimeError is the orchestrator's "turn ended" signal: it starts a regular turn instead.
            raise RuntimeError("Pi turn already settled; nothing to steer.")
        data = self._command(
            "prompt",
            {"message": redact_text(message), "streamingBehavior": "steer"},
            timeout=timeout,
        )
        # Pi may have settled meanwhile and handled the steer without a new run: confirm again.
        tracker.rearm_probe()
        return {"ok": True, "session_id": self.session_id, "data": data}

    def _settle_probe(self, tracker: _PiTurnTracker, generation: int) -> None:
        """Confirm settlement of `generation` with `get_state`; ends the turn when Pi is idle."""
        while not tracker.settled.is_set():
            attempt = tracker.begin_probe(generation)
            if attempt == 0:
                logger.debug("Pi settle probe for generation %d skipped: newer activity", generation)
                return
            if attempt > _SETTLE_PROBE_MAX_ATTEMPTS:
                self._replace_unsettled_process(tracker)
                return
            try:
                data = self._command("get_state", timeout=_SETTLE_PROBE_TIMEOUT_S)
            except (TimeoutError, PiRpcError, RuntimeError) as exc:
                if tracker.settled.is_set():
                    return
                logger.info("Pi settle probe %d/%d failed: %s", attempt, _SETTLE_PROBE_MAX_ATTEMPTS, exc)
                # Interruptible back-off; new activity makes the generation stale and stops the retries.
                tracker.settled.wait(_SETTLE_PROBE_RETRY_DELAY_S)
                continue
            verdict = tracker.probe_verdict(generation, data)
            if verdict == "idle":
                self._adopt_state(data)
                tracker.finish()
                return
            # `busy`: Pi keeps working; its next settlement signal (or compaction/retry end) re-arms a probe.
            # `stale`: newer activity superseded this probe.
            # A re-armed probe for the same generation counts against the same budget.
            logger.debug("Pi settle probe %d for generation %d: %s", attempt, generation, verdict)
            return

    def _replace_unsettled_process(self, tracker: _PiTurnTracker) -> None:
        logger.warning(
            "Pi settlement for session %s not confirmed after %d get_state probes; replacing the Pi RPC process",
            self.session_id or "-",
            _SETTLE_PROBE_MAX_ATTEMPTS,
        )
        tracker.settle_unconfirmed = True
        # Terminates the process and ends the turn; the dead client leaves the warm pool and the next
        # turn resumes the session in a fresh `pi --mode rpc` process.
        self.close()

    def abort(self, *, timeout: float = 5.0) -> bool:
        with self._state_lock:
            self._cancel_requested = True
            tracker = self._active_tracker
            if tracker is not None:
                tracker.cancelled = True
        if tracker is None:
            self.close()
            return True
        if not self.is_alive():
            return False
        try:
            self._command("abort", timeout=timeout)
            return True
        except Exception:
            logger.debug("Pi abort command failed; closing the client instead", exc_info=True)
            self.close()
            return True

    # ------------------------------------------------------------------ turns
    def _open_turn(self, timeout: int, turn_locale: str, cancel_msg: str) -> Dict[str, Any]:
        """Start the process and read its state; maps a missing resumed session to `SessionResumeError`."""
        try:
            if self._cancel_requested:
                raise TurnCancelledError(cancel_msg)
            self.start()
            state = self.get_state(timeout=min(20.0, float(max(5, int(timeout)))))
            if self._cancel_requested:
                raise TurnCancelledError(cancel_msg, thread_id=self.session_id)
            return state
        except TurnCancelledError:
            raise
        except Exception as exc:
            if self._cancel_requested:
                raise TurnCancelledError(cancel_msg, thread_id=self.session_id) from exc
            detail = f"{exc} {self.stderr_tail()}"
            if self._initial_session_id and is_session_not_found_error(detail, expected_session_id=self._initial_session_id):
                raise SessionResumeError(t(
                    "error.session_not_found", turn_locale,
                    provider=LABEL, id=self._initial_session_id, detail=redact_text(str(exc)),
                )) from exc
            raise

    def _apply_turn_settings(self, model: Optional[str], thinking: Optional[str], *, cancel_msg: str,
                             sid: str) -> str:
        """Switch model / thinking level for the turn; a Stop meanwhile ends the turn as cancelled."""
        try:
            self._raise_if_cancelled(cancel_msg, sid)
            want_model = (model or "").strip()
            if want_model and want_model != self._current_model:
                self.set_model(want_model, timeout=15.0)
            want_thinking = normalize_thinking_level(thinking)
            if want_thinking and want_thinking != self._current_thinking:
                self._raise_if_cancelled(cancel_msg, sid)
                try:
                    self.set_thinking_level(want_thinking, timeout=15.0)
                except PiRpcError:
                    logger.debug("Pi rejected the thinking level; keeping its default", exc_info=True)
            self._raise_if_cancelled(cancel_msg, sid)
            return want_model
        except TurnCancelledError:
            raise
        except Exception as exc:
            if self._cancel_requested:  # the Stop closed the process under the in-flight command
                raise TurnCancelledError(cancel_msg, thread_id=sid) from exc
            raise

    def _raise_if_cancelled(self, cancel_msg: str, sid: str) -> None:
        if self._cancel_requested:
            raise TurnCancelledError(cancel_msg, thread_id=sid)

    def _unacknowledged_prompt(self, exc: RpcError, tracker: _PiTurnTracker, *, cancel_msg: str,
                               sid: str) -> BaseException:
        """The error of a `prompt` that Pi never answered (timeout, connection lost after the send).

        Pi may already run the prompt: abort it (close the process if the abort is not confirmed) so no run
        outlives the turn, and report the outcome as unknown (the caller retires the warm process).
        """
        stopped = tracker.cancelled or self._cancel_requested
        if not self.abort(timeout=2.0):
            self.close()
        partials, usage = tracker.partials(), tracker.usage.as_dict()
        if stopped:
            return TurnCancelledError(cancel_msg, **partials, thread_id=sid, outcome_unknown=True, usage=usage)
        return TurnExecutionError(f"Pi did not acknowledge the prompt: {exc}", **partials, thread_id=sid,
                                  terminal_status="error", outcome_unknown=True, usage=usage)

    def _await_settlement(self, tracker: _PiTurnTracker, deadline: ProgressDeadline, *, turn_locale: str,
                          sid: str) -> None:
        """Run settle probes until the turn settles; enforce cancel grace and the progress deadline."""
        cancel_grace_started: Optional[float] = None
        tracker.touch()
        while True:
            # Clear before inspecting state so a wake-up raised meanwhile is never lost.
            tracker.wake.clear()
            if tracker.settled.is_set():
                return
            probe_generation = tracker.take_probe_request()
            if probe_generation is not None:
                self._settle_probe(tracker, probe_generation)
                continue
            now = time.monotonic()
            if tracker.cancelled or self._cancel_requested:
                tracker.cancelled = True
                if cancel_grace_started is None:
                    cancel_grace_started = now
                elif (now - cancel_grace_started) >= self._abort_grace_seconds:
                    self.close()
                    return
            # The turn now spans Pi's silent compaction (it waits for settlement): count it as active work.
            active_work = tracker.has_active_tools() or tracker.compacting
            t_kind, t_lim, ext_info = deadline.check(now, tracker.last_activity, active_work=active_work)
            if ext_info is not None:
                tracker.status(ProgressDeadline.format_extension(LABEL, ext_info))
            if t_kind:
                self.abort(timeout=2.0)
                reason = (
                    t("provider.timeout_total", turn_locale, provider=LABEL, timeout=t_lim)
                    if t_kind == "total"
                    else t("provider.timeout_idle", turn_locale, provider=LABEL, idle=t_lim)
                )
                raise TurnTimeoutError(reason, **tracker.partials(), thread_id=sid, outcome_unknown=True,
                                       usage=tracker.usage.as_dict())
            # Wakes early on settlement signals; the bound only paces the timeout/cancel checks.
            tracker.wake.wait(timeout=0.05)

    def _settled_outcome(self, tracker: _PiTurnTracker, *, cancel_msg: str, sid: str) -> Dict[str, str]:
        """The partial output of a settled turn; raises when it was cancelled, unconfirmed or failed."""
        partials = tracker.partials()
        usage = tracker.usage.as_dict()
        if tracker.cancelled or tracker.aborted:
            raise TurnCancelledError(cancel_msg, **partials, thread_id=sid, usage=usage)
        if tracker.settle_unconfirmed:
            raise TurnExecutionError(
                f"Pi turn settlement not confirmed after {_SETTLE_PROBE_MAX_ATTEMPTS} get_state probes; "
                "the Pi RPC process was replaced",
                **partials, thread_id=sid, terminal_status="error", outcome_unknown=True, usage=usage,
            )
        if tracker.error:
            with self._state_lock:
                conn = self._conn
            proc_code = conn.process.poll() if conn is not None else None
            raise TurnExecutionError(
                f"Pi turn failed: {tracker.error}",
                **partials, thread_id=sid, terminal_status="error",
                exit_code=proc_code if proc_code is not None else tracker.exit_code, usage=usage,
            )
        return partials

    def run_turn(
        self,
        prompt: str,
        *,
        model: Optional[str] = None,
        thinking: Optional[str] = None,
        timeout: int = 1800,
        idle_timeout: int = 600,
        max_timeout: Optional[int] = None,
        on_delta: Optional[DeltaCallback] = None,
        on_thinking: Optional[DeltaCallback] = None,
        on_status: Optional[StatusCallback] = None,
        on_session_bound: Optional[Callable[[str, str], None]] = None,
        on_context_delivered: Optional[Callable[[], None]] = None,
    ) -> Dict[str, Any]:
        turn_locale = current_locale()
        cancel_msg = t("provider.cancelled", turn_locale, provider=LABEL)
        state = self._open_turn(timeout, turn_locale, cancel_msg)
        sid = self.session_id or str(state.get("sessionId") or "")
        sfile = self.session_file or str(state.get("sessionFile") or "")
        if sid and on_session_bound is not None:
            on_session_bound(sid, TRANSPORT)
        want_model = self._apply_turn_settings(model, thinking, cancel_msg=cancel_msg, sid=sid)

        tracker = _PiTurnTracker(on_delta=on_delta, on_thinking=on_thinking, on_status=on_status)
        with self._state_lock:
            stopped = self._cancel_requested
            if not stopped:
                self._active_tracker = tracker
        if stopped:  # Stop between the settings and the prompt: nothing was sent
            raise TurnCancelledError(cancel_msg, thread_id=sid)
        low, high = _PROMPT_ACK_TIMEOUT_BOUNDS
        try:
            try:
                prompt_res = self._command("prompt", {"message": redact_text(prompt)},
                                           timeout=min(high, max(low, float(timeout))))
            except RpcError as exc:  # sent, but never answered: Pi may be running it
                raise self._unacknowledged_prompt(exc, tracker, cancel_msg=cancel_msg, sid=sid) from exc
            except RuntimeError as exc:  # the process was gone before the send
                if tracker.cancelled or self._cancel_requested:
                    raise TurnCancelledError(cancel_msg, thread_id=sid) from exc
                raise
            if on_context_delivered is not None:
                on_context_delivered()
            if str(prompt_res.get("disposition") or "started").strip().lower() != "handled":
                self._await_settlement(tracker, ProgressDeadline(timeout, idle_timeout, max_timeout),
                                       turn_locale=turn_locale, sid=sid)
            partials = self._settled_outcome(tracker, cancel_msg=cancel_msg, sid=sid)
            return {
                "transport": TRANSPORT,
                "session_id": sid,
                "session_file": self.session_file or sfile,
                "thread_id": sid,
                "turn_id": "",
                "turns_completed": tracker.turns_completed or (1 if partials["partial_text"] else 0),
                "model": self._current_model or want_model or DRIVER,
                "effort": self._current_thinking,
                "thinking_level": self._current_thinking,
                "thinking": partials["partial_thinking"],
                "response": redact_text(tracker.final_text()),
                "stop_reason": tracker.stop_reason or "stop",
                "usage": tracker.usage.as_dict(),
                "cost": tracker.usage.cost(),
                "tool_calls": list(tracker.tool_calls),
                "prompt_delivered": True,
            }
        except PiRpcError as exc:
            raise TurnExecutionError(str(exc), **tracker.partials(), thread_id=sid, terminal_status="error",
                                     usage=tracker.usage.as_dict()) from exc
        finally:
            with self._state_lock:
                if self._active_tracker is tracker:
                    self._active_tracker = None


class PiAdapter:
    """High-level Concile adapter for Pi Coding Agent (`pi --mode rpc`)."""

    def __init__(
        self,
        pi_bin: Optional[str] = None,
        *,
        session_dir: Optional[str] = None,
        env: Optional[Dict[str, str]] = None,
    ) -> None:
        self._pi_bin = pi_bin
        self._default_session_dir = str(session_dir).strip() if session_dir else ""
        self._env = dict(env) if env else None

        self._clients_lock = threading.Lock()
        # Warm `pi --mode rpc` processes live in the session pool (group `pi`): keyed by Pi session id, with the
        # launch configuration (access mode, workspace, session dir) as fingerprint; turns without a resumable
        # session run on ephemeral leases that are keyed once Pi reports the session id.
        self._pool_binding = PoolBinding()
        self._warm = self._pool_binding.scope(GROUP_PI, close=PiRpcClient.close, process=lambda c: c.process,
                                              alive=PiRpcClient.is_alive, label=LABEL)
        # Currently executing clients keyed by `run_key`
        self._active_by_run_key: Dict[str, PiRpcClient] = {}
        self._active_by_session: Dict[str, PiRpcClient] = {}

        self._models_cache: Optional[Tuple[float, List[Dict[str, Any]]]] = None
        self._models_cache_ok = False
        self._cache_lock = threading.Lock()
        self._models_fetch_lock = threading.Lock()

    def is_available(self) -> bool:
        return bool(self._pi_bin or find_pi_bin())

    def resolve_access_policy(self, access_mode: str) -> Dict[str, Any]:
        return resolve_pi_access_policy(access_mode)

    def bind_session_pool(self, pool: SessionPool) -> None:
        """Move the warm RPC processes into the owner's pool (`SessionPool.adopt`)."""
        self._pool_binding.bind(pool)

    def capabilities(self) -> Dict[str, Any]:
        return {
            "provider_id": DRIVER,
            "supports_mid_turn_steering": True,
            "thinking_levels": list(PI_THINKING_LEVELS),
            "available": self.is_available(),
        }

    def health(self) -> Dict[str, Any]:
        binary = self._pi_bin or find_pi_bin()
        warm_count = sum(1 for c in self._warm.resources(keyed_only=True) if c.is_alive())
        with self._clients_lock:
            active_count = len(self._active_by_run_key)
        return {
            "available": bool(binary),
            "binary": binary,
            "warm_sessions": warm_count,
            "active_turns": active_count,
            "capabilities": self.capabilities(),
        }

    def get_state(
        self,
        *,
        workspace_path: str = "",
        access_mode: str = "read-only",
        session_id: Optional[str] = None,
        no_session: bool = True,
        timeout: float = 15.0,
    ) -> Dict[str, Any]:
        client = PiRpcClient(
            pi_bin=self._pi_bin,
            workspace_path=workspace_path,
            access_mode=access_mode,
            session_dir=self._default_session_dir or None,
            session_id=session_id,
            no_session=no_session,
            env=self._env,
        )
        try:
            return client.get_state(timeout=timeout)
        finally:
            client.close()

    def _cache_fresh_locked(self) -> bool:
        if self._models_cache is None:
            return False
        ttl = 300.0 if self._models_cache_ok else 30.0
        return time.monotonic() - self._models_cache[0] < ttl

    def list_models(self, *, force_refresh: bool = False) -> List[Dict[str, Any]]:
        with self._cache_lock:
            if not force_refresh and self._cache_fresh_locked():
                return [dict(m) for m in self._models_cache[1]]  # type: ignore[index]
        started = time.monotonic()
        with self._models_fetch_lock:
            with self._cache_lock:
                if self._models_cache is not None and self._models_cache[0] >= started:
                    return [dict(m) for m in self._models_cache[1]]
                if not force_refresh and self._cache_fresh_locked():
                    return [dict(m) for m in self._models_cache[1]]  # type: ignore[index]
            models: List[Dict[str, Any]] = []
            if self.is_available():
                probe = PiRpcClient(
                    pi_bin=self._pi_bin,
                    access_mode="read-only",
                    no_session=True,
                    env=self._env,
                )
                try:
                    models = probe.get_available_models(timeout=15.0)
                except Exception:
                    logger.debug("Pi model listing failed; reporting no models", exc_info=True)
                    models = []
                finally:
                    probe.close()
            result = models or fallback_models()
            with self._cache_lock:
                self._models_cache = (time.monotonic(), result)
                self._models_cache_ok = bool(models)
            return [dict(m) for m in result]

    def run_turn(
        self,
        prompt: str,
        *,
        run_key: str = "",
        workspace_path: str = "",
        session_id: Optional[str] = None,
        session_dir: Optional[str] = None,
        fork_session: bool = False,
        no_session: bool = False,
        model: Optional[str] = None,
        effort: Optional[str] = None,
        thinking: Optional[str] = None,
        access_mode: str = "read-only",
        timeout: int = 1800,
        idle_timeout: int = 600,
        max_timeout: Optional[int] = None,
        on_delta: Optional[DeltaCallback] = None,
        on_thinking: Optional[DeltaCallback] = None,
        on_status: Optional[StatusCallback] = None,
        on_session_bound: Optional[Callable[[str, str], None]] = None,
        on_context_delivered: Optional[Callable[[], None]] = None,
    ) -> Dict[str, Any]:
        mode_norm = (access_mode or "read-only").strip().lower()
        turn_locale = current_locale()
        policy = self.resolve_access_policy(mode_norm)
        if policy.get("blocked"):
            reason_key = str(policy.get("reason_key") or "")
            raise PermissionError(t(
                "policy.blocked_mode", turn_locale, provider=LABEL, mode=mode_norm,
                reason=t(reason_key, turn_locale) if reason_key else "unavailable",
            ))

        norm_ws = normalize_workspace_path(workspace_path) or workspace_path
        eff_session_dir = str(session_dir if session_dir is not None else self._default_session_dir).strip()
        eff_thinking = normalize_thinking_level(thinking or effort)
        want_sid = validate_resume_id(session_id, LABEL, locale=turn_locale)
        clean_key = str(run_key or "").strip()

        def _new_client() -> PiRpcClient:
            return PiRpcClient(
                pi_bin=self._pi_bin,
                workspace_path=norm_ws,
                access_mode=mode_norm,
                session_dir=eff_session_dir or None,
                session_id=want_sid or None,
                fork_session=fork_session,
                no_session=no_session,
                # Resolve stored selectors against the native catalog before the first prompt.
                thinking=eff_thinking or None,
                env=self._env,
            )

        lease: Lease[PiRpcClient]
        fingerprint = f"{mode_norm}\n{norm_ws}\n{eff_session_dir}"
        if want_sid and not fork_session:
            with self._clients_lock:
                # F05: `PiRpcClient` has a single active-tracker slot; a second concurrent turn on the same
                # session would steal the first turn's tracker. Reject like ACP does (the exclusive lease below
                # covers the warm process, this check a client another lease bound to the session).
                busy = self._active_by_session.get(want_sid)
                if busy is not None and busy.is_alive():
                    raise RuntimeError(t("provider.turn_already_active", turn_locale, provider=LABEL))
            try:
                lease = self._warm.acquire(want_sid, _new_client, fingerprint=fingerprint, exclusive=True)
            except SessionBusyError as exc:
                raise RuntimeError(t("provider.turn_already_active", turn_locale, provider=LABEL)) from exc
        else:
            lease = self._warm.ephemeral(_new_client, fingerprint=fingerprint)
        client = lease.resource

        bound_sid_box = [""]

        def _bound(sid: str, transport: str) -> None:
            bound_sid_box[0] = sid
            if sid:
                with self._clients_lock:
                    self._active_by_session[sid] = client
                if not no_session:
                    lease.bind(sid)  # the warm process now answers for this Pi session
            if on_session_bound is not None:
                on_session_bound(sid, transport)

        if clean_key:
            with self._clients_lock:
                with client._state_lock:
                    client._cancel_requested = False
                self._active_by_run_key[clean_key] = client
        else:
            with client._state_lock:
                client._cancel_requested = False

        try:
            res = client.run_turn(
                prompt,
                model=model,
                thinking=eff_thinking or None,
                timeout=timeout,
                idle_timeout=idle_timeout,
                max_timeout=max_timeout,
                on_delta=on_delta,
                on_thinking=on_thinking,
                on_status=on_status,
                on_session_bound=_bound,
                on_context_delivered=on_context_delivered,
            )
            res["cli_flags"] = list(policy["cli_flags"])
            return res
        except BaseException as exc:
            if getattr(exc, "outcome_unknown", False):
                # The warm process may still run (or be in an unknown state after) this turn: retire it, the next
                # turn resumes the session in a fresh process instead of meeting a running agent.
                lease.discard()
            raise
        finally:
            with self._clients_lock:
                if clean_key and self._active_by_run_key.get(clean_key) is client:
                    self._active_by_run_key.pop(clean_key, None)
                if bound_sid_box[0] and self._active_by_session.get(bound_sid_box[0]) is client:
                    self._active_by_session.pop(bound_sid_box[0], None)
            if no_session:
                lease.discard()
            # F04: the pool closes an unbound (ephemeral), retired or exited client when its lease ends.
            lease.release()

    def reset_warm_session(self, session_id: str) -> None:
        """Retire the warm `pi --mode rpc` process of `session_id` (closed now when idle, else when released)."""
        clean_sid = str(session_id or "").strip()
        if clean_sid:
            self._warm.discard(clean_sid)

    def steer(self, message: str, *, run_key: str = "", session_id: str = "") -> Dict[str, Any]:
        """Send a live mid-turn steering message via Pi RPC `prompt` + `streamingBehavior: "steer"`."""
        clean_key = str(run_key or "").strip()
        clean_sid = str(session_id or "").strip()
        client: Optional[PiRpcClient] = None
        with self._clients_lock:
            if clean_key:
                client = self._active_by_run_key.get(clean_key)
            if client is None and clean_sid:
                client = self._active_by_session.get(clean_sid)
            if client is None and not clean_key and not clean_sid and len(self._active_by_run_key) == 1:
                client = next(iter(self._active_by_run_key.values()))
        if client is None or not client.is_alive():
            raise RuntimeError("No active Pi RPC session matching target to steer.")
        return client.steer(message)

    def steer_turn(self, message: str, *, run_key: str = "", session_id: str = "") -> Dict[str, Any]:
        return self.steer(message, run_key=run_key, session_id=session_id)

    def cancel(self, run_key: str) -> bool:
        clean_key = str(run_key or "").strip()
        if not clean_key:
            return False
        targets: List[PiRpcClient] = []
        with self._clients_lock:
            direct = self._active_by_run_key.get(clean_key) or self._active_by_session.get(clean_key)
            if direct is not None:
                targets.append(direct)
            else:
                prefix = f"{clean_key}:"
                for k, c in self._active_by_run_key.items():
                    if k.startswith(prefix) and c not in targets:
                        targets.append(c)
        if not targets:
            return False
        ok = False
        for c in targets:
            if c.abort():
                ok = True
        return ok

    def close(self) -> None:
        """Close every Pi RPC process of this adapter (warm and running ones), in parallel and bounded."""
        with self._clients_lock:
            self._active_by_run_key.clear()
            self._active_by_session.clear()
        self._pool_binding.close()
