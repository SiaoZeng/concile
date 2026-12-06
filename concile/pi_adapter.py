"""Pi Coding Agent (`pi --mode rpc`) stdio JSONL adapter for Concile.

Verified against `pi 1.6.0` RPC protocol (`docs/rpc.md`, `docs/rpc-commands.md`, `docs/json.md`):
- True verified `read-only` mode via `--tools read,grep,find,ls --no-mcp --no-extensions`.
- `workspace-edit` is unavailable because tool selection cannot confine writes to the workspace.
- Persistent stdio JSONL framing (binary LF-only splitting so Unicode U+2028/U+2029 inside
  JSON strings never break records).
- Native mid-turn steering, cancellation (`abort`), session persistence
  (`--session-dir`, `--session`, `--fork`), thinking level (`--thinking` / `set_thinking_level`),
  and live model catalog (`get_available_models`).
- Honest error propagation preserving partial output on error/cancel/timeout.

Turn settlement (`docs/rpc.md` "Run lifecycle", `docs/json.md`): `agent_end` only closes one
low-level run; auto-retry, overflow recovery, compaction and queued steering/follow-up messages can
still follow. A turn therefore ends only when Pi emits `agent_settled` AND a `get_state` probe
confirms `!isStreaming && !isCompacting && pendingMessageCount == 0`. Every agent activity
(`agent_start`, `auto_retry_start`, `compaction_start`, `agent_settled`, an outgoing steer) bumps a
per-turn generation counter, so a probe answered for an older generation is ignored. At most
`_SETTLE_PROBE_MAX_ATTEMPTS` probes are spent per generation; when they cannot confirm settlement
the process is replaced (terminated and evicted from the warm pool, so the next turn resumes the
session in a fresh process) and the turn fails with an explicit `outcome_unknown` terminal status.

Steering uses `prompt` with `streamingBehavior: "steer"` (`docs/rpc-commands.md` "prompt"): it
expands skill commands and prompt templates, reports a `disposition`, and starts a run when Pi is
already idle instead of erroring like a bare `prompt` during streaming.

No version gating: Concile's supported minimum is pi 1.6.0 (`slash_commands._PROVIDER_MIN_VERSIONS`).
Every RPC feature used here predates it (pi 1.6.0 `CHANGELOG.md`): `prompt.streamingBehavior` 0.32.2,
`agent_settled` 0.80.4, `prompt` `disposition` 0.99.0, `agent_settled.aborted` 1.1.0. An older Pi
without `agent_settled` never settles a turn here; it fails closed via the idle/total deadline.

Settlement design adapted from t3code (MIT License, Copyright (c) 2026 T3 Tools Inc.),
`packages/provider-pi/src/server/adapter.ts` (`scheduleSettleProbe`, `settleProbeGeneration`).

Pure Python 3.9+ standard library — zero external runtime dependencies.
"""

from __future__ import annotations

import collections
import json
import os
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Callable, Deque, Dict, List, Optional, Tuple

from concile.i18n import current_locale, t
from concile.log import RateLimiter, get_logger
from concile.proc_utils import child_seat_env, popen_group_kwargs, terminate_tree, validate_resume_id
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
_DRIVER = "pi"  # credential-table driver for child_seat_env()

PI_READ_ONLY_TOOLS = "read,grep,find,ls"
PI_WORKSPACE_EDIT_TOOLS = "read,edit,write,grep,find,ls"
PI_THINKING_LEVELS: Tuple[str, ...] = ("off", "minimal", "low", "medium", "high", "xhigh", "max")

# Settlement probe budget per generation (t3code: SETTLE_PROBE_MAX_ATTEMPTS / SETTLE_PROBE_RETRY_DELAY).
_SETTLE_PROBE_MAX_ATTEMPTS = 3
_SETTLE_PROBE_TIMEOUT_S = 5.0
_SETTLE_PROBE_RETRY_DELAY_S = 0.1

_FALLBACK_PI_MODELS: List[Dict[str, Any]] = [
    {
        "id": "anthropic/claude-sonnet-4-5",
        "modelId": "claude-sonnet-4-5",
        "provider": "anthropic",
        "displayName": "Claude Sonnet 4.5 (Pi fallback)",
        "defaultEffort": "medium",
        "efforts": ["off", "low", "medium", "high"],
        "reasoning": True,
    },
    {
        "id": "openai/gpt-5",
        "modelId": "gpt-5",
        "provider": "openai",
        "displayName": "GPT-5 (Pi fallback)",
        "defaultEffort": "medium",
        "efforts": ["off", "low", "medium", "high", "xhigh"],
        "reasoning": True,
    },
]


class PiRpcError(RuntimeError):
    """Raised when `pi --mode rpc` explicitly rejects a command with `success: false`."""

    def __init__(self, command: str, message: str) -> None:
        clean = redact_text(str(message))
        super().__init__(f"Pi RPC `{command}` failed: {clean}")
        self.command = str(command)
        self.rpc_message = clean


def _pi_state_is_idle(data: Dict[str, Any]) -> bool:
    pending = data.get("pendingMessageCount")
    try:
        pending_count = int(pending) if pending is not None else 0
    except (TypeError, ValueError):
        pending_count = 0
    return data.get("isStreaming") is not True and data.get("isCompacting") is not True and pending_count == 0


def find_pi_bin() -> Optional[str]:
    override = (os.environ.get("CONCILE_PI_BIN") or "").strip()
    if override and Path(override).is_file():
        return override
    found = shutil.which("pi")
    if found:
        return found
    for candidate in (
        Path("/opt/homebrew/bin/pi"),
        Path("/usr/local/bin/pi"),
        Path.home() / ".local" / "bin" / "pi",
    ):
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return None


def resolve_pi_access_policy(access_mode: str) -> Dict[str, Any]:
    """Return configured vs. effective access policy for Pi (`pi --mode rpc`).

    - `read-only`: Verified via `--tools read,grep,find,ls --no-mcp --no-extensions`
      (`blocks_file_writes=True`, `blocks_shell=True`, `blocks_mcp_mutations=True`).
    - `workspace-edit`: unavailable until Pi can enforce the workspace boundary.
    - `full-access` / `turbo`: Default full Pi toolset.
    """
    norm = (access_mode or "read-only").strip().lower()
    if norm == "read-only":
        return {
            "configured_access_mode": "read-only",
            "effective_access_mode": "read-only",
            "enforceable": True,
            "blocked": False,
            "enforcement": "pi_tools_read_only_no_mcp_no_ext",
            "blocks_file_writes": True,
            "blocks_shell": True,
            "blocks_mcp_mutations": True,
            "reason_key": "",
            "cli_flags": ["--tools", PI_READ_ONLY_TOOLS, "--no-mcp", "--no-extensions"],
        }
    if norm in ("full-access", "turbo", "danger-full-access"):
        return {
            "configured_access_mode": norm,
            "effective_access_mode": "full-access",
            "enforceable": True,
            "blocked": False,
            "enforcement": "pi_full_tools",
            "blocks_file_writes": False,
            "blocks_shell": False,
            "blocks_mcp_mutations": False,
            "reason_key": "",
            "cli_flags": [],
        }
    return {
        "configured_access_mode": norm,
        "effective_access_mode": "unavailable",
        "enforceable": False,
        "blocked": True,
        "enforcement": "pi_workspace_boundary_unverified",
        "blocks_file_writes": False,
        "blocks_shell": False,
        "blocks_mcp_mutations": False,
        "reason_key": "policy.unverified_tool_boundary",
        "cli_flags": [],
    }


def _normalize_thinking_level(raw: Optional[str]) -> str:
    val = (raw or "").strip().lower()
    if val in PI_THINKING_LEVELS:
        return val
    return ""


def _extract_message_blocks(message: Any) -> Tuple[str, str]:
    """Return `(text, thinking)` extracted from a Pi assistant message object."""
    if not isinstance(message, dict):
        return "", ""
    content = message.get("content")
    if isinstance(content, str):
        return content, ""
    if not isinstance(content, list):
        return "", ""
    text_parts: List[str] = []
    think_parts: List[str] = []
    for block in content:
        if not isinstance(block, dict):
            continue
        btype = str(block.get("type") or "").strip().lower()
        if btype == "text" and isinstance(block.get("text"), str):
            text_parts.append(block["text"])
        elif btype in ("thinking", "reasoning"):
            val = block.get("thinking") if isinstance(block.get("thinking"), str) else block.get("text")
            if isinstance(val, str) and val:
                think_parts.append(val)
    return "".join(text_parts), "".join(think_parts)


def _normalize_pi_models(raw_models: Any) -> List[Dict[str, Any]]:
    if not isinstance(raw_models, list):
        return []
    out: List[Dict[str, Any]] = []
    seen = set()
    for item in raw_models:
        if not isinstance(item, dict):
            continue
        mid = str(item.get("id") or "").strip()
        if not mid:
            continue
        provider = str(item.get("provider") or "").strip()
        full_id = f"{provider}/{mid}" if provider else mid
        if full_id in seen:
            continue
        seen.add(full_id)
        reasoning = bool(item.get("reasoning", False))
        tmap = item.get("thinkingLevelMap") if isinstance(item.get("thinkingLevelMap"), dict) else {}
        if reasoning:
            efforts = [lvl for lvl in PI_THINKING_LEVELS if (not tmap) or (lvl in tmap)]
            if not efforts:
                efforts = ["off", "low", "medium", "high"]
        else:
            efforts = ["off"]
        out.append(
            {
                "id": full_id,
                "modelId": mid,
                "provider": provider,
                "displayName": str(item.get("name") or full_id),
                "defaultEffort": "medium" if "medium" in efforts else efforts[0],
                "efforts": efforts,
                "reasoning": reasoning,
                "contextWindow": item.get("contextWindow"),
            }
        )
    return out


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
        self.usage: Dict[str, Any] = {}
        self.cost: Dict[str, Any] = {}
        self.error: str = ""
        self.aborted: bool = False
        self.cancelled: bool = False
        self.stop_reason: str = ""
        self.turns_completed: int = 0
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
            if self.compacting or not _pi_state_is_idle(data):
                return "busy"
            self.settle_wanted = False
            self.idle_confirmed = True
            return "idle"

    def finish(self) -> None:
        self.settled.set()
        self.wake.set()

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

    def append_text_delta(self, content_index: int, delta: str) -> None:
        if not delta:
            return
        self.text_blocks.setdefault(content_index, []).append(delta)
        if self.on_delta is not None:
            now = time.monotonic()
            if now - self._last_delta_cb >= 0.1:
                self._last_delta_cb = now
                full = self.current_text()
                self._last_emitted_text = full
                try:
                    self.on_delta(full, delta)
                except Exception:
                    if _LOG_LIMITER.allow("Pi on_delta callback failed"):
                        logger.debug("Pi on_delta callback failed", exc_info=True)

    def set_text_block(self, content_index: int, content: str) -> None:
        if content:
            self.text_blocks[content_index] = [content]

    def append_thinking_delta(self, content_index: int, delta: str) -> None:
        if not delta:
            return
        self.think_blocks.setdefault(content_index, []).append(delta)
        if self.on_thinking is not None:
            now = time.monotonic()
            if now - self._last_think_cb >= 0.15:
                self._last_think_cb = now
                full = self.current_thinking()
                self._last_emitted_thinking = full
                try:
                    self.on_thinking(full, delta)
                except Exception:
                    if _LOG_LIMITER.allow("Pi on_thinking callback failed"):
                        logger.debug("Pi on_thinking callback failed", exc_info=True)

    def set_thinking_block(self, content_index: int, content: str) -> None:
        if content:
            self.think_blocks[content_index] = [content]

    def record_usage(self, usage: Any) -> None:
        if not isinstance(usage, dict) or not usage:
            return
        self.usage.update(usage)
        if "input" in usage and "input_tokens" not in self.usage:
            self.usage["input_tokens"] = usage["input"]
        if "output" in usage and "output_tokens" not in self.usage:
            self.usage["output_tokens"] = usage["output"]
        cost_obj = usage.get("cost")
        if isinstance(cost_obj, dict):
            self.cost.update(cost_obj)

    def flush_callbacks(self) -> None:
        full_text = self.current_text()
        if self.on_delta is not None and full_text and full_text != self._last_emitted_text:
            self._last_emitted_text = full_text
            try:
                self.on_delta(full_text, "")
            except Exception:
                if _LOG_LIMITER.allow("Pi final on_delta flush failed"):
                    logger.debug("Pi final on_delta flush failed", exc_info=True)
        full_think = self.current_thinking()
        if self.on_thinking is not None and full_think and full_think != self._last_emitted_thinking:
            self._last_emitted_thinking = full_think
            try:
                self.on_thinking(full_think, "")
            except Exception:
                if _LOG_LIMITER.allow("Pi final on_thinking flush failed"):
                    logger.debug("Pi final on_thinking flush failed", exc_info=True)

    def final_text(self) -> str:
        return (self.final_message_text or self.current_text()).strip()

    def final_thinking(self) -> str:
        return (self.final_message_thinking or self.current_thinking()).strip()


class PiRpcClient:
    """Thread-safe stdio JSONL client for a single `pi --mode rpc` subprocess."""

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
        self._initial_thinking = _normalize_thinking_level(thinking)
        self._env = dict(env) if env else None

        self._state_lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._proc: Optional[subprocess.Popen[bytes]] = None
        self._spawned_cmd: List[str] = []
        self._next_id = 1
        self._pending: Dict[str, Tuple[threading.Event, Dict[str, Any]]] = {}
        self._active_tracker: Optional[_PiTurnTracker] = None
        self._stderr_tail: Deque[str] = collections.deque(maxlen=80)
        self._session_id: str = self._initial_session_id
        self._session_file: str = ""
        self._current_model: str = self._initial_model
        self._current_provider: str = ""
        self._current_thinking: str = self._initial_thinking
        self._abort_grace_seconds: float = 5.0
        self._cancel_requested: bool = False
        self._models_snapshot: Optional[Tuple[float, List[Dict[str, Any]]]] = None
        self._last_used: float = time.monotonic()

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
            return self._proc is not None and self._proc.poll() is None

    def stderr_tail(self) -> str:
        return redact_text("".join(self._stderr_tail))[-2000:]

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

    def start(self) -> None:
        with self._state_lock:
            if self._proc is not None and self._proc.poll() is None:
                return
        cmd = self.build_command()
        cwd = self._workspace_path if self._workspace_path and Path(self._workspace_path).is_dir() else None
        proc_env = child_seat_env(_DRIVER, self._env)
        proc = subprocess.Popen(
            cmd,
            cwd=cwd,
            env=proc_env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            **popen_group_kwargs(),
        )
        with self._state_lock:
            self._proc = proc
            self._spawned_cmd = list(cmd)
        threading.Thread(
            target=self._reader_loop,
            args=(proc,),
            daemon=True,
            name="concile-pi-rpc-reader",
        ).start()
        threading.Thread(
            target=self._stderr_loop,
            args=(proc,),
            daemon=True,
            name="concile-pi-rpc-stderr",
        ).start()

    def close(self) -> None:
        with self._state_lock:
            proc = self._proc
            self._proc = None
            for ev, box in list(self._pending.values()):
                box["transport_error"] = "Pi RPC connection closed"
                ev.set()
            self._pending.clear()
            tracker = self._active_tracker
            if tracker is not None and not tracker.settled.is_set():
                if not tracker.error and not tracker.cancelled:
                    tracker.error = "Pi RPC connection closed"
                tracker.finish()
        if proc is not None:
            try:
                if proc.stdin:
                    proc.stdin.close()
            except OSError:
                logger.debug("could not close Pi stdin", exc_info=True)
            terminate_tree(proc, grace=1.5, wait=True)

    def _write_json(self, obj: Dict[str, Any]) -> None:
        payload = (json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        with self._write_lock:
            with self._state_lock:
                proc = self._proc
            if proc is None or proc.stdin is None or proc.poll() is not None:
                raise RuntimeError("Pi RPC process is not running.")
            try:
                proc.stdin.write(payload)
                proc.stdin.flush()
            except (BrokenPipeError, OSError) as exc:
                raise RuntimeError(f"Pi RPC write failed: {exc}") from exc

    def _command(self, cmd_type: str, extra: Optional[Dict[str, Any]] = None, *, timeout: float = 20.0) -> Dict[str, Any]:
        ev = threading.Event()
        box: Dict[str, Any] = {}
        with self._state_lock:
            req_id = f"pi-{self._next_id}"
            self._next_id += 1
            self._pending[req_id] = (ev, box)
        payload: Dict[str, Any] = {"id": req_id, "type": cmd_type}
        if extra:
            payload.update(extra)
        try:
            self._write_json(payload)
        except Exception:
            with self._state_lock:
                self._pending.pop(req_id, None)
            raise
        if not ev.wait(timeout=max(0.1, float(timeout))):
            with self._state_lock:
                self._pending.pop(req_id, None)
            raise TimeoutError(f"Pi RPC `{cmd_type}` timed out after {timeout}s")
        if "transport_error" in box:
            raise RuntimeError(str(box["transport_error"]))
        resp = box.get("response") or {}
        if not resp.get("success", False):
            err_msg = str(resp.get("error") or f"command `{cmd_type}` failed")
            raise PiRpcError(cmd_type, err_msg)
        data = resp.get("data")
        return data if isinstance(data, dict) else {"value": data}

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
            logger.debug("Pi stderr reader stopped on error", exc_info=True)

    def _reader_loop(self, proc: "subprocess.Popen[bytes]") -> None:
        try:
            assert proc.stdout is not None
            while True:
                # Strict LF-only framing per Pi `docs/rpc.md` (never split on U+2028/U+2029).
                raw = proc.stdout.readline()
                if not raw:
                    break
                line = raw.decode("utf-8", errors="replace").rstrip("\r\n").strip()
                if not line or not line.startswith("{"):
                    continue
                try:
                    record = json.loads(line)
                except json.JSONDecodeError:
                    if _LOG_LIMITER.allow("Pi emitted a non-JSON line; skipping it"):
                        logger.debug("Pi emitted a non-JSON line; skipping it", exc_info=True)
                    continue
                if isinstance(record, dict):
                    try:
                        self._handle_record(record)
                    except Exception:
                        if _LOG_LIMITER.allow("Pi failed to handle an RPC record"):
                            logger.warning("Pi failed to handle an RPC record", exc_info=True)
        except Exception:
            logger.warning("Pi stdout reader loop failed", exc_info=True)
        finally:
            if proc.poll() is None:
                terminate_tree(proc, grace=0.5, wait=False)
            try:
                exit_code = proc.wait(timeout=0.5)
            except subprocess.TimeoutExpired:
                exit_code = proc.poll()
            with self._state_lock:
                if self._proc is proc:
                    self._proc = None
                    tail = self.stderr_tail().strip()
                    err_msg = f"Pi RPC process exited unexpectedly (code {exit_code})" if exit_code is not None else "Pi RPC process exited unexpectedly"
                    if tail:
                        err_msg = f"{err_msg}: {tail[-300:]}"
                    for ev, box in list(self._pending.values()):
                        box["transport_error"] = err_msg
                        box["exit_code"] = exit_code
                        ev.set()
                    self._pending.clear()
                    tracker = self._active_tracker
                    if tracker is not None and not tracker.settled.is_set():
                        tracker.exit_code = exit_code
                        if not tracker.cancelled and not tracker.aborted:
                            if exit_code not in (0, None) or not tracker.agent_ended:
                                tracker.error = tracker.error or err_msg
                        tracker.finish()

    def _handle_record(self, rec: Dict[str, Any]) -> None:
        rtype = str(rec.get("type") or "").strip()

        if rtype == "response":
            req_id = rec.get("id")
            if req_id is not None:
                with self._state_lock:
                    pair = self._pending.pop(str(req_id), None)
                if pair is not None:
                    ev, box = pair
                    box["response"] = rec
                    ev.set()
            return

        # Fail-closed response to any extension UI prompt so Pi never deadlocks headlessly
        if rtype == "extension_ui_request":
            req_id = rec.get("id")
            if req_id is not None:
                try:
                    self._write_json({"type": "extension_ui_response", "id": req_id, "cancelled": True})
                except Exception:
                    logger.debug("could not send the extension-UI cancel reply to Pi", exc_info=True)
            return

        with self._state_lock:
            tracker = self._active_tracker
        if tracker is None:
            return
        tracker.touch()

        if rtype == "agent_start":
            tracker.agent_ended = False
            tracker.note_activity()
        elif rtype == "message_update":
            tracker.record_usage(rec.get("usage"))
            ev = rec.get("assistantMessageEvent")
            if isinstance(ev, dict):
                ev_type = str(ev.get("type") or "").strip()
                try:
                    cidx = int(ev.get("contentIndex") or 0)
                except (TypeError, ValueError):
                    cidx = 0
                if ev_type == "text_delta":
                    tracker.append_text_delta(cidx, str(ev.get("delta") or ""))
                elif ev_type == "text_end":
                    tracker.set_text_block(cidx, str(ev.get("content") or ""))
                elif ev_type == "thinking_delta":
                    tracker.append_thinking_delta(cidx, str(ev.get("delta") or ""))
                elif ev_type == "thinking_end":
                    tracker.set_thinking_block(cidx, str(ev.get("content") or ""))
                elif ev_type == "toolcall_start":
                    tname = str(ev.get("toolName") or ev.get("name") or "tool")
                    if tracker.on_status is not None:
                        try:
                            tracker.on_status(f"Pi: calling {tname}")
                        except Exception:
                            if _LOG_LIMITER.allow("Pi tool status callback failed"):
                                logger.debug("Pi tool status callback failed", exc_info=True)
                elif ev_type == "error":
                    reason = str(ev.get("reason") or "").strip().lower()
                    err_obj = ev.get("error")
                    if reason == "aborted":
                        tracker.aborted = True
                    else:
                        msg = (
                            err_obj.get("errorMessage") or err_obj.get("message")
                            if isinstance(err_obj, dict)
                            else str(err_obj or reason or "provider stream error")
                        )
                        tracker.error = redact_text(str(msg))
        elif rtype == "tool_execution_start":
            tc = {
                "tool_call_id": str(rec.get("toolCallId") or ""),
                "tool_name": str(rec.get("toolName") or "tool"),
                "status": "running",
            }
            tracker.tool_calls.append(tc)
            if tracker.on_status is not None:
                try:
                    tracker.on_status(f"Pi: {tc['tool_name']}")
                except Exception:
                    if _LOG_LIMITER.allow("Pi tool status callback failed"):
                        logger.debug("Pi tool status callback failed", exc_info=True)
        elif rtype == "tool_execution_end":
            tc_id = str(rec.get("toolCallId") or "")
            is_err = bool(rec.get("isError", False))
            duration_ms = rec.get("durationMs")
            for tc in reversed(tracker.tool_calls):
                if tc_id and tc.get("tool_call_id") == tc_id:
                    tc["status"] = "error" if is_err else "completed"
                    if duration_ms is not None:
                        tc["duration_ms"] = duration_ms
                    break
        elif rtype in ("message_end", "turn_end"):
            msg = rec.get("message")
            if isinstance(msg, dict) and str(msg.get("role") or "") == "assistant":
                text_out, think_out = _extract_message_blocks(msg)
                if text_out:
                    tracker.final_message_text = text_out
                if think_out:
                    tracker.final_message_thinking = think_out
                tracker.record_usage(msg.get("usage"))
                stop_reason = str(msg.get("stopReason") or "").strip().lower()
                if stop_reason:
                    tracker.stop_reason = stop_reason
                if stop_reason == "aborted":
                    tracker.aborted = True
                elif stop_reason == "error" or msg.get("errorMessage"):
                    tracker.error = redact_text(str(msg.get("errorMessage") or "Pi turn error"))
            if rtype == "turn_end":
                tracker.turns_completed += 1
        elif rtype == "auto_retry_start":
            tracker.agent_ended = False
            tracker.note_activity()
            # The failed attempt is superseded; its streamed blocks must not prefix the retried answer.
            tracker.text_blocks.clear()
            tracker.think_blocks.clear()
            tracker.final_message_text = ""
            tracker.final_message_thinking = ""
            if tracker.on_status is not None:
                try:
                    tracker.on_status(f"Pi: retrying (attempt {rec.get('attempt', '?')})")
                except Exception:
                    if _LOG_LIMITER.allow("Pi retry status callback failed"):
                        logger.debug("Pi retry status callback failed", exc_info=True)
        elif rtype == "auto_retry_end":
            if rec.get("success") is False:
                tracker.error = redact_text(str(rec.get("finalError") or "Pi auto-retry failed"))
            elif rec.get("success") is True:
                # A successful retry supersedes the failure recorded for the earlier attempt.
                tracker.error = ""
            tracker.rearm_probe()
        elif rtype == "compaction_start":
            tracker.agent_ended = False
            with tracker.settle_lock:
                tracker.compacting = True
            # Compaction can follow `agent_settled` (extension-started); keep the pending settlement.
            tracker.note_activity(clears_settle=False)
        elif rtype == "compaction_end":
            with tracker.settle_lock:
                tracker.compacting = False
            tracker.rearm_probe()
        elif rtype == "agent_end":
            msgs = rec.get("messages")
            if isinstance(msgs, list):
                for m in reversed(msgs):
                    if isinstance(m, dict) and str(m.get("role") or "") == "assistant":
                        text_out, think_out = _extract_message_blocks(m)
                        if text_out and not tracker.final_message_text:
                            tracker.final_message_text = text_out
                        if think_out and not tracker.final_message_thinking:
                            tracker.final_message_thinking = think_out
                        tracker.record_usage(m.get("usage"))
                        sr = str(m.get("stopReason") or "").strip().lower()
                        if sr:
                            tracker.stop_reason = sr
                        if sr == "aborted":
                            tracker.aborted = True
                        elif sr == "error" or m.get("errorMessage"):
                            tracker.error = redact_text(str(m.get("errorMessage") or "Pi agent error"))
                        break
            if rec.get("willRetry") is not True:
                tracker.agent_ended = True
        elif rtype == "agent_settled":
            if rec.get("aborted") is True:
                tracker.aborted = True
            tracker.request_settle()
        elif rtype == "extension_error":
            err_msg = redact_text(str(rec.get("error") or "Pi extension error"))
            if tracker.on_status is not None:
                try:
                    tracker.on_status(f"Pi extension error: {err_msg[:120]}")
                except Exception:
                    if _LOG_LIMITER.allow("Pi extension-error status callback failed"):
                        logger.debug("Pi extension-error status callback failed", exc_info=True)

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
        models = _normalize_pi_models(data.get("models"))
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
        norm = _normalize_thinking_level(level)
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
        cancel_msg = t("provider.cancelled", turn_locale, provider="Pi")
        try:
            if self._cancel_requested:
                raise TurnCancelledError(cancel_msg)
            self.start()
            state = self.get_state(timeout=min(20.0, float(max(5, int(timeout)))))
            if self._cancel_requested:
                raise TurnCancelledError(cancel_msg, thread_id=self.session_id)
        except TurnCancelledError:
            raise
        except Exception as exc:
            if self._cancel_requested:
                raise TurnCancelledError(cancel_msg, thread_id=self.session_id) from exc
            tail = self.stderr_tail()
            if self._initial_session_id and is_session_not_found_error(f"{exc} {tail}", expected_session_id=self._initial_session_id):
                raise SessionResumeError(t(
                    "error.session_not_found", turn_locale,
                    provider="Pi", id=self._initial_session_id, detail=redact_text(str(exc)),
                )) from exc
            raise

        sid = self.session_id or str(state.get("sessionId") or "")
        sfile = self.session_file or str(state.get("sessionFile") or "")
        transport = "pi_rpc_stdio"

        if sid and on_session_bound is not None:
            on_session_bound(sid, transport)

        want_model = (model or "").strip()
        if want_model and want_model != self._current_model:
            self.set_model(want_model, timeout=15.0)

        want_thinking = _normalize_thinking_level(thinking)
        if want_thinking and want_thinking != self._current_thinking:
            try:
                self.set_thinking_level(want_thinking, timeout=15.0)
            except PiRpcError:
                logger.debug("Pi rejected the thinking level; keeping its default", exc_info=True)

        tracker = _PiTurnTracker(on_delta=on_delta, on_thinking=on_thinking, on_status=on_status)
        with self._state_lock:
            self._active_tracker = tracker

        delivered = False
        try:
            prompt_res = self._command(
                "prompt",
                {"message": redact_text(prompt)},
                timeout=min(30.0, float(max(5, int(timeout)))),
            )
            delivered = True
            if on_context_delivered is not None:
                on_context_delivered()

            disposition = str(prompt_res.get("disposition") or "started").strip().lower()
            if disposition != "handled":
                pd = ProgressDeadline(timeout, idle_timeout, max_timeout)
                cancel_grace_started: Optional[float] = None
                tracker.touch()
                while True:
                    # Clear before inspecting state so a wake-up raised meanwhile is never lost.
                    tracker.wake.clear()
                    if tracker.settled.is_set():
                        break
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
                            break
                    # The turn now spans Pi's silent compaction (it waits for settlement): count it as active work.
                    active_work = tracker.has_active_tools() or tracker.compacting
                    t_kind, t_lim, ext_info = pd.check(now, tracker.last_activity, active_work=active_work)
                    if ext_info is not None and on_status is not None:
                        try:
                            on_status(ProgressDeadline.format_extension("Pi", ext_info))
                        except Exception:
                            if _LOG_LIMITER.allow("Pi deadline status callback failed"):
                                logger.debug("Pi deadline status callback failed", exc_info=True)
                    if t_kind:
                        self.abort(timeout=2.0)
                        tracker.flush_callbacks()
                        partial_text = truncate_text(redact_text(tracker.final_text()), 120_000) if tracker.final_text() else ""
                        partial_think = truncate_text(redact_text(tracker.final_thinking()), 16_000) if tracker.final_thinking() else ""
                        reason = (
                            t("provider.timeout_total", turn_locale, provider="Pi", timeout=t_lim)
                            if t_kind == "total"
                            else t("provider.timeout_idle", turn_locale, provider="Pi", idle=t_lim)
                        )
                        raise TurnTimeoutError(
                            reason,
                            partial_text=partial_text,
                            partial_thinking=partial_think,
                            thread_id=sid,
                            outcome_unknown=True,
                        )
                    # Wakes early on settlement signals; the bound only paces the timeout/cancel checks.
                    tracker.wake.wait(timeout=0.05)

            tracker.flush_callbacks()
            raw_text = tracker.final_text()
            raw_thinking = tracker.final_thinking()
            redacted_text = truncate_text(redact_text(raw_text), 120_000) if raw_text else ""
            redacted_thinking = truncate_text(redact_text(raw_thinking), 16_000) if raw_thinking else ""

            if tracker.cancelled or tracker.aborted:
                raise TurnCancelledError(
                    cancel_msg,
                    partial_text=redacted_text,
                    partial_thinking=redacted_thinking,
                    thread_id=sid,
                )
            if tracker.settle_unconfirmed:
                raise TurnExecutionError(
                    f"Pi turn settlement not confirmed after {_SETTLE_PROBE_MAX_ATTEMPTS} get_state probes; "
                    "the Pi RPC process was replaced",
                    partial_text=redacted_text,
                    partial_thinking=redacted_thinking,
                    thread_id=sid,
                    terminal_status="error",
                    outcome_unknown=True,
                )
            if tracker.error:
                with self._state_lock:
                    proc = self._proc
                    exit_code = proc.poll() if proc is not None else getattr(tracker, "exit_code", None)
                raise TurnExecutionError(
                    f"Pi turn failed: {tracker.error}",
                    partial_text=redacted_text,
                    partial_thinking=redacted_thinking,
                    thread_id=sid,
                    terminal_status="error",
                    exit_code=exit_code,
                )

            return {
                "transport": transport,
                "session_id": sid,
                "session_file": self.session_file or sfile,
                "thread_id": sid,
                "turn_id": "",
                "turns_completed": tracker.turns_completed or (1 if redacted_text else 0),
                "model": self._current_model or want_model or "pi",
                "effort": self._current_thinking,
                "thinking_level": self._current_thinking,
                "thinking": redacted_thinking,
                "response": redacted_text,
                "stop_reason": tracker.stop_reason or "stop",
                "usage": dict(tracker.usage),
                "cost": dict(tracker.cost),
                "tool_calls": list(tracker.tool_calls),
                "prompt_delivered": delivered,
            }
        except PiRpcError as exc:
            tracker.flush_callbacks()
            partial_text = truncate_text(redact_text(tracker.final_text()), 120_000) if tracker.final_text() else ""
            partial_think = truncate_text(redact_text(tracker.final_thinking()), 16_000) if tracker.final_thinking() else ""
            raise TurnExecutionError(
                str(exc),
                partial_text=partial_text,
                partial_thinking=partial_think,
                thread_id=sid,
                terminal_status="error",
            ) from exc
        finally:
            with self._state_lock:
                if self._active_tracker is tracker:
                    self._active_tracker = None


class PiAdapter:
    """High-level Concile adapter for Pi Coding Agent (`pi --mode rpc`)."""

    supports_daemon_reattach: bool = False
    supports_warm_followup: bool = True
    supports_mid_turn_steering: bool = True
    supports_progress_timeout: bool = True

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
        # Bounded LRU warm RPC clients keyed by `(session_id, access_mode, workspace_path, session_dir)`
        self._warm_clients: "collections.OrderedDict[Tuple[str, str, str, str], PiRpcClient]" = collections.OrderedDict()
        self._max_warm_clients = 16
        self._warm_idle_ttl_s = 600.0
        # Refcounts of clients currently executing a turn (protects even `run_key == ""` from eviction).
        self._in_use_counts: Dict[int, int] = {}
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

    def capabilities(self) -> Dict[str, Any]:
        return {
            "provider_id": "pi",
            "supports_warm_followup": True,
            "supports_mid_turn_steering": True,
            "supports_session_resume": True,
            "supports_session_fork": True,
            "thinking_levels": list(PI_THINKING_LEVELS),
            "available": self.is_available(),
        }

    def health(self) -> Dict[str, Any]:
        binary = self._pi_bin or find_pi_bin()
        with self._clients_lock:
            warm_count = sum(1 for c in self._warm_clients.values() if c.is_alive())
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
            result = models or [dict(m, efforts=list(m["efforts"])) for m in _FALLBACK_PI_MODELS]
            with self._cache_lock:
                self._models_cache = (time.monotonic(), result)
                self._models_cache_ok = bool(models)
            return [dict(m) for m in result]

    def _evict_warm_clients(self, *, exclude: Optional[PiRpcClient] = None) -> None:
        """Close idle or excess warm `pi --mode rpc` subprocesses outside `_clients_lock`."""
        now = time.monotonic()
        to_close: List[PiRpcClient] = []
        with self._clients_lock:
            active_ids = (
                {id(c) for c in self._active_by_run_key.values()}
                | {id(c) for c in self._active_by_session.values()}
                | {cid for cid, cnt in self._in_use_counts.items() if cnt > 0}
            )
            if exclude is not None:
                active_ids.add(id(exclude))
            for wk, cand in list(self._warm_clients.items()):
                if id(cand) in active_ids:
                    continue
                if not cand.is_alive() or (now - cand._last_used) >= self._warm_idle_ttl_s:
                    self._warm_clients.pop(wk, None)
                    to_close.append(cand)
            while len(self._warm_clients) > self._max_warm_clients:
                evicted = False
                for wk, cand in list(self._warm_clients.items()):
                    if id(cand) not in active_ids:
                        self._warm_clients.pop(wk, None)
                        to_close.append(cand)
                        evicted = True
                        break
                if not evicted:
                    break
        for cand in to_close:
            try:
                cand.close()
            except Exception:
                logger.debug("could not close an evicted Pi warm client", exc_info=True)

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
                "policy.blocked_mode", turn_locale, provider="Pi", mode=mode_norm,
                reason=t(reason_key, turn_locale) if reason_key else "unavailable",
            ))

        norm_ws = normalize_workspace_path(workspace_path) or workspace_path
        eff_session_dir = str(session_dir if session_dir is not None else self._default_session_dir).strip()
        eff_thinking = _normalize_thinking_level(thinking or effort)
        want_sid = validate_resume_id(session_id, "Pi", locale=turn_locale)
        clean_key = str(run_key or "").strip()

        client: Optional[PiRpcClient] = None
        if want_sid and not fork_session:
            warm_key = (want_sid, mode_norm, norm_ws, eff_session_dir)
            with self._clients_lock:
                # F05: `PiRpcClient` has a single active-tracker slot; a second concurrent turn on
                # the same session would steal the first turn's tracker. Reject like ACP does.
                busy = self._active_by_session.get(want_sid)
                if busy is not None and busy.is_alive() and self._in_use_counts.get(id(busy), 0) > 0:
                    raise RuntimeError(t("provider.turn_already_active", turn_locale, provider="Pi"))
                cand = self._warm_clients.get(warm_key)
                if cand is not None and cand.is_alive():
                    if self._in_use_counts.get(id(cand), 0) > 0:
                        raise RuntimeError(t("provider.turn_already_active", turn_locale, provider="Pi"))
                    cand._last_used = time.monotonic()
                    self._warm_clients.move_to_end(warm_key)
                    self._in_use_counts[id(cand)] = self._in_use_counts.get(id(cand), 0) + 1
                    client = cand
                elif cand is not None:
                    self._warm_clients.pop(warm_key, None)

        if client is None:
            client = PiRpcClient(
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
            with self._clients_lock:
                self._in_use_counts[id(client)] = self._in_use_counts.get(id(client), 0) + 1
        self._evict_warm_clients(exclude=client)

        bound_sid_box = [""]

        def _bound(sid: str, transport: str) -> None:
            bound_sid_box[0] = sid
            if sid:
                with self._clients_lock:
                    self._active_by_session[sid] = client
                    if not no_session:
                        wk = (sid, mode_norm, norm_ws, eff_session_dir)
                        client._last_used = time.monotonic()
                        self._warm_clients[wk] = client
                        self._warm_clients.move_to_end(wk)
                self._evict_warm_clients(exclude=client)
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
        finally:
            client._last_used = time.monotonic()
            close_client = False
            with self._clients_lock:
                cid_int = id(client)
                rem = self._in_use_counts.get(cid_int, 1) - 1
                if rem <= 0:
                    self._in_use_counts.pop(cid_int, None)
                else:
                    self._in_use_counts[cid_int] = rem
                if clean_key and self._active_by_run_key.get(clean_key) is client:
                    self._active_by_run_key.pop(clean_key, None)
                if bound_sid_box[0] and self._active_by_session.get(bound_sid_box[0]) is client:
                    self._active_by_session.pop(bound_sid_box[0], None)
                if no_session or not client.is_alive():
                    for wk, wc in list(self._warm_clients.items()):
                        if wc is client:
                            self._warm_clients.pop(wk, None)
                # F04: a client that never got bound into the warm registry (startup/get_state
                # failure, no `sessionId`, `no_session`) is unreachable by `close()`; reap it now.
                if rem <= 0 and not any(wc is client for wc in self._warm_clients.values()):
                    close_client = True
            if close_client:
                try:
                    client.close()
                except Exception:
                    logger.warning("pi: closing an unbound RPC client failed", exc_info=True)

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
        with self._clients_lock:
            all_clients = set(self._warm_clients.values()) | set(self._active_by_run_key.values()) | set(self._active_by_session.values())
            self._warm_clients.clear()
            self._active_by_run_key.clear()
            self._active_by_session.clear()
        for client in all_clients:
            client.close()
