"""Claude Code CLI (`claude`) adapter with native stream-json streaming, thinking, and resume.

Supports Claude Code CLI 2.x (`--print --output-format stream-json --verbose
--include-partial-messages --model <model> --effort <effort> --resume <session_id>`):
- Models: `opus`, `sonnet`, `fable`, `haiku` (plus any custom Claude model ID).
- Reasoning efforts: `low`, `medium`, `high`, `xhigh`, `max`.
- Access modes:
    * `read-only`      -> `--permission-mode plan`
    * `workspace-edit` -> `--permission-mode acceptEdits`
    * `full-access`/`turbo` -> `--permission-mode bypassPermissions --dangerously-skip-permissions`
- Process harness (prompt on stdin, progress-deadline watchdog, bounded stderr tail, Stop) is the shared
  `providers.transport.oneshot.OneShotStreamRunner` (`idle_timeout=600`, `timeout=1800`).
- Never silently spawns a blank session on timeout or Stop (`SessionResumeError` only).
- A failed turn raises `ClaudeTurnError` with the CLI's structured usage-limit evidence (`rate_limit_event`
  rejected without overage cover, typed `assistant`/`result` refusals, `resetsAt`); the driver classifies it
  (`providers.oneshot_drivers.claude_failure`), the text-only fallback stays `providers.failure`.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from concile.providers import claude_models
from concile.i18n import current_locale, t
from concile.log import RateLimiter, get_logger
from concile.proc_utils import run_probe, validate_resume_id
from concile.providers.transport.oneshot import OneShotOutcome, OneShotStreamRunner, ProcessTable
from concile.redaction import (
    ProgressDeadline,
    SessionResumeError,
    TurnCancelledError,
    TurnExecutionError,
    TurnTimeoutError,
    is_session_not_found_error,
    redact_text,
    truncate_text,
    validate_cli_token,
)

logger = get_logger(__name__)
_LOG_LIMITER = RateLimiter(30.0)

_DRIVER = "claude"  # credential-table driver for child_seat_env()/run_probe()

DeltaCallback = Callable[[str, str], None]
StatusCallback = Callable[[str], None]

# Typed usage-limit refusals of the stream-json records (`assistant.api_error`, `result.api_error`): a plan limit
# (session, weekly, per model) or an exhausted spend cap / usage credits. The SDK's `assistant.error` reports
# such a refusal (and a plain 429) as `rate_limit`.
_USAGE_LIMIT_API_ERRORS = frozenset({"usage_limit_reached", "model_requires_usage_credits"})
_RATE_LIMIT_ERRORS = frozenset({"rate_limit"}) | _USAGE_LIMIT_API_ERRORS
# `rate_limit_info.overageStatus` values under which paid extra usage covers an exhausted window (no refusal).
_OVERAGE_COVERS = frozenset({"allowed", "allowed_warning"})


class ClaudeTurnError(TurnExecutionError):
    """A failed Claude Code turn; `limit_code` is set when the CLI reported a usage/rate limit as structured data.

    `limit_code` is the record's typed value (`usage_limit_reached`, `rate_limit`, or the `rateLimitType` of a
    rejected `rate_limit_event`), `reset_at` the limit's `resetsAt` (epoch seconds) when the CLI sent one.
    """

    def __init__(self, message: str, *, limit_code: str = "", reset_at: Optional[float] = None, **kwargs: Any) -> None:
        super().__init__(message, **kwargs)
        self.limit_code = str(limit_code or "")
        self.reset_at = reset_at


def _epoch_seconds(value: Any) -> Optional[float]:
    """A positive finite epoch-seconds value (`resetsAt`), else None."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    out = float(value)
    return out if math.isfinite(out) and out > 0 else None


def find_claude_bin() -> Optional[str]:
    override = (os.environ.get("CONCILE_CLAUDE_BIN") or "").strip()
    if override and Path(override).is_file():
        return override
    found = shutil.which("claude")
    if found:
        return found
    for candidate in (
        Path.home() / ".local" / "bin" / "claude",
        Path("/opt/homebrew/bin/claude"),
        Path("/usr/local/bin/claude"),
    ):
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return None


def _extract_content_blocks(blocks: Any) -> tuple[str, str]:
    """Return `(text, thinking)` extracted from Anthropic message content blocks."""
    text_chunks: List[str] = []
    think_chunks: List[str] = []
    if isinstance(blocks, str):
        return blocks, ""
    if isinstance(blocks, list):
        for blk in blocks:
            if not isinstance(blk, dict):
                continue
            btype = str(blk.get("type") or "")
            if btype == "text" and isinstance(blk.get("text"), str):
                text_chunks.append(blk["text"])
            elif btype in ("thinking", "redacted_thinking"):
                th = blk.get("thinking") or blk.get("text") or ""
                if isinstance(th, str) and th:
                    think_chunks.append(th)
    return "".join(text_chunks), "".join(think_chunks)


def resolve_claude_access_policy(access_mode: str, *, approval_bridge_enabled: bool = False) -> Dict[str, Any]:
    """Return configured vs. effective access policy for Claude Code CLI (`claude -p`)."""
    norm = (access_mode or "read-only").strip().lower()
    if norm == "read-only":
        return {
            "configured_access_mode": "read-only",
            "effective_access_mode": "read-only",
            "enforceable": True,
            "blocked": False,
            "enforcement": "claude_restricted_plan_strict_no_mcp",
            "blocks_file_writes": True,
            "blocks_shell": True,
            "blocks_mcp_mutations": True,
            "reason_key": "",
        }
    if norm in ("turbo", "full-access", "danger-full-access"):
        return {
            "configured_access_mode": norm,
            "effective_access_mode": "full-access",
            "enforceable": True,
            "blocked": False,
            "enforcement": "claude_bypass_permissions",
            "blocks_file_writes": False,
            "blocks_shell": False,
            "blocks_mcp_mutations": False,
            "reason_key": "",
        }
    if norm != "workspace-edit" or not approval_bridge_enabled:
        return {
            "configured_access_mode": norm,
            "effective_access_mode": "unavailable",
            "enforceable": False,
            "blocked": True,
            "enforcement": "none",
            "blocks_file_writes": False,
            "blocks_shell": False,
            "blocks_mcp_mutations": False,
            "reason_key": "policy.claude_workspace_edit_unavailable",
        }
    return {
        "configured_access_mode": "workspace-edit",
        "effective_access_mode": "workspace-edit",
        "enforceable": True,
        "blocked": False,
        "enforcement": "claude_restricted_edits_bridged",
        "blocks_file_writes": False,
        "blocks_shell": True,
        "blocks_mcp_mutations": True,
        "reason_key": "",
    }


class ClaudeCodeAdapter:
    """Drives Claude Code CLI (`claude`) as a first-class streaming participant in Concile."""

    def __init__(self, claude_bin: Optional[str] = None, *, approval_bridge_enabled: bool = False) -> None:
        self._claude_bin = claude_bin
        self._catalog_binary = claude_bin or find_claude_bin()
        self._model_snapshot: Tuple[str, str, Dict[str, Dict[str, Any]]] = ("", "", {})
        self._model_lock = threading.Lock()
        self._approval_bridge_enabled = bool(approval_bridge_enabled)
        self._active_procs = ProcessTable()

    def set_approval_bridge_enabled(self, enabled: bool) -> None:
        self._approval_bridge_enabled = bool(enabled)

    def resolve_access_policy(self, access_mode: str) -> Dict[str, Any]:
        return resolve_claude_access_policy(access_mode, approval_bridge_enabled=self._approval_bridge_enabled)

    def is_available(self) -> bool:
        return bool(self._claude_bin or find_claude_bin())

    def auth_status(self) -> Dict[str, Any]:
        binary = self._claude_bin or find_claude_bin()
        if not binary:
            return {"available": False, "loggedIn": False}
        proc = run_probe([binary, "auth", "status"], driver=_DRIVER, timeout=6, runner=subprocess.run)
        try:
            data = json.loads(proc.stdout or "{}") if proc is not None else None
        except ValueError:
            logger.debug("Claude auth status probe returned non-JSON output", exc_info=True)
            data = None
        if isinstance(data, dict):
            return {"available": True, "loggedIn": bool(data.get("loggedIn")), "authMethod": data.get("authMethod")}
        return {"available": True, "loggedIn": None}

    def health(self) -> Dict[str, Any]:
        binary = self._claude_bin or find_claude_bin()
        return {"available": bool(binary), "binary": binary}

    @staticmethod
    def _settings_path() -> Path:
        cfg_dir = (os.environ.get("CLAUDE_CONFIG_DIR") or "").strip()
        if cfg_dir:
            return Path(cfg_dir).expanduser().resolve() / "settings.json"
        return (Path.home() / ".claude" / "settings.json").resolve()

    def config_signature(self) -> str:
        """Only stat known paths on the poll path. Include in-place upgrades and model overrides."""
        def stamp(path: str) -> Tuple[int, int]:
            try:
                st = os.stat(path)
                return st.st_mtime_ns, st.st_size
            except OSError:
                return 0, 0

        path = str(self._settings_path())
        binary = self._catalog_binary or ""
        keys = ("ANTHROPIC_MODEL", "ANTHROPIC_DEFAULT_OPUS_MODEL", "ANTHROPIC_DEFAULT_SONNET_MODEL",
                "ANTHROPIC_DEFAULT_HAIKU_MODEL", "ANTHROPIC_DEFAULT_FABLE_MODEL")
        values = (path, stamp(path), binary, stamp(binary), *(os.environ.get(k, "") for k in keys))
        return hashlib.sha256(repr(values).encode("utf-8")).hexdigest()[:12]

    def _configured_model_id(self) -> str:
        env_model = (os.environ.get("ANTHROPIC_MODEL") or "").strip()
        if env_model:
            return env_model
        path = self._settings_path()
        if not path.is_file():
            return ""
        try:
            data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
        except (OSError, ValueError):
            logger.debug("could not read the configured Claude model", exc_info=True)
            return ""
        if isinstance(data, dict) and isinstance(data.get("model"), str):
            return data["model"].strip()
        return ""

    def list_models(self, *, force_refresh: bool = False) -> List[Dict[str, Any]]:
        # CatalogService owns TTL/background refresh. Serialize discovery and atomically publish
        # capabilities for subsequent turns. Never keep the account part of the SDK response.
        with self._model_lock:
            binary = self._claude_bin or find_claude_bin()
            self._catalog_binary = binary
            signature = self.config_signature()
            data = claude_models.discover(binary, subprocess.Popen) if binary else {}
            models, version = claude_models.catalog(data, self._configured_model_id(),
                                                     read_version=(lambda: self._cli_version(binary)) if binary else None)
            self._model_snapshot = signature, version, {m["id"]: m for m in models}
            return [dict(m, efforts=list(m["efforts"])) for m in models]

    @staticmethod
    def _cli_version(binary: str) -> str:
        proc = run_probe([binary, "--version"], driver=_DRIVER, timeout=2.0, runner=subprocess.run)
        return proc.stdout.strip() if proc and proc.returncode == 0 else ""

    def _model_effort(self, binary: str, model: str, effort: str, locale: str) -> str:
        signature, version, models = self._model_snapshot
        if binary != self._catalog_binary or signature != self.config_signature():
            version, models = "", {}
        entry = models.get(model, {})
        resolved = entry.get("resolvedModel") or model
        if not version and claude_models.needs_version_check(resolved):
            version = claude_models.cli_version(self._cli_version(binary))
        minimum = claude_models.required_upgrade(resolved, version)
        if minimum:
            raise ClaudeTurnError(t("provider.model_upgrade", locale, version=minimum, model=resolved,
                                    provider=claude_models.CLI_NAME))
        return effort if effort in entry.get("efforts", claude_models.CLAUDE_EFFORTS) else ""

    def cancel(self, key: str) -> bool:
        return self._active_procs.cancel(key)

    def close(self) -> None:
        """Terminate every in-flight provider process tree (server shutdown)."""
        self._active_procs.close()

    def _build_command(self, binary: str, *, model: str, effort: str, session_id: Optional[str], fork_session: bool,
                       max_budget_usd: Optional[float], json_schema: Optional[Dict[str, Any]],
                       add_dirs: Optional[List[str]], mode_norm: str, bridged: bool) -> List[str]:
        cmd: List[str] = [binary, "-p", "--output-format", "stream-json", "--verbose", "--include-partial-messages"]
        if bridged:
            cmd.extend(["--input-format", "stream-json"])
        if model:
            cmd.extend(["--model", model])
        if effort:
            cmd.extend(["--effort", effort])
        if session_id:
            cmd.extend(["--resume", session_id])
            if fork_session:
                cmd.append("--fork-session")
        if max_budget_usd is not None and float(max_budget_usd) > 0:
            cmd.extend(["--max-budget-usd", f"{float(max_budget_usd):.4f}"])
        if isinstance(json_schema, dict) and json_schema:
            cmd.extend(["--json-schema", json.dumps(json_schema, separators=(",", ":"), ensure_ascii=False)])
        for extra_dir in (add_dirs or []):
            if extra_dir and Path(extra_dir).is_dir():
                cmd.extend(["--add-dir", str(extra_dir)])
        if mode_norm == "read-only":
            # I11 / P0-A3: `--restricted` ignores user/project/local settings files and removes built-in
            # code/command tools + WebFetch; `--strict-mcp-config` (without `--mcp-config`) loads 0 MCP servers.
            cmd.extend(["--restricted", "--permission-mode", "plan", "--permission-prompts", "none",
                        "--tools", "Read,Glob,Grep", "--strict-mcp-config"])
        elif mode_norm in ("turbo", "full-access", "danger-full-access"):
            cmd.extend(["--permission-mode", "bypassPermissions", "--dangerously-skip-permissions"])
        elif bridged:
            cmd.extend(["--restricted", "--strict-mcp-config", "--tools", "Read,Glob,Grep,Edit,Write",
                        "--permission-mode", "default", "--permission-prompts", "host"])
        else:
            cmd.extend(["--permission-mode", "acceptEdits", "--permission-prompts", "none"])
        return cmd

    def _answer_permission(self, runner: OneShotStreamRunner, req_obj: Dict[str, Any], *, run_key: str,
                           thread_id: str, cwd: Optional[str], add_dirs: Optional[List[str]],
                           on_permission_request: Callable[[Dict[str, Any]], Dict[str, Any]]) -> None:
        """Answer one `control_request` of the bidirectional bridge (runs on its own thread)."""
        req_id = str(req_obj.get("request_id") or req_obj.get("id") or "")
        inner = req_obj.get("request") if isinstance(req_obj.get("request"), dict) else req_obj
        tool_name = str(inner.get("tool_name") or inner.get("tool") or "tool")
        tool_input = inner.get("input") if isinstance(inner.get("input"), dict) else {}
        req_info = {
            "provider": _DRIVER,
            "provider_request_id": req_id,
            "method": str(inner.get("subtype") or req_obj.get("type") or "permission_request"),
            "kind": "approval",
            "thread_id": thread_id,
            "turn_id": "",
            "params": {"tool_name": tool_name, "input": tool_input, "raw": inner},
            "allowed_decisions": ["approve", "deny", "cancel"],
        }
        try:
            if tool_name not in {"Read", "Glob", "Grep", "Edit", "Write"}:
                raise PermissionError("Tool is outside the workspace-edit policy")
            if tool_name in {"Write", "Edit"}:
                raw_path = tool_input.get("file_path")
                if not cwd or not isinstance(raw_path, str) or not raw_path.strip():
                    raise PermissionError("A file path is required for workspace edits")
                target = (Path(cwd) / raw_path).resolve()
                roots = [Path(cwd).resolve(), *(Path(d).resolve() for d in add_dirs or [] if d and Path(d).is_dir())]
                if not any(target.is_relative_to(root) for root in roots):
                    raise PermissionError("File is outside the authorized directories")
            runner.touch()
            resp = on_permission_request(req_info) or {}
            runner.touch()
        except Exception as exc:
            logger.debug("Claude permission handler failed; denying the request", exc_info=True)
            resp = {"decision": "deny", "error": redact_text(str(exc))}
        if self._active_procs.is_cancelled(run_key) or runner.timed_out or not self._approval_bridge_enabled:
            resp = {"decision": "deny"}
        allow = str(resp.get("decision") or "deny").strip().lower() in ("approve", "allow", "accept")
        if allow:
            answer: Dict[str, Any] = {"behavior": "allow", "updatedInput": tool_input}
        else:
            answer = {"behavior": "deny", "message": str(resp.get("reason") or "Denied by Concile user policy")}
        runner.write_line(json.dumps({"type": "control_response", "response": {
            "subtype": "success", "request_id": req_id, "response": answer}}, ensure_ascii=False))

    def run_turn(
        self,
        prompt: str,
        *,
        run_key: str = "",
        workspace_path: str = "",
        session_id: Optional[str] = None,
        model: Optional[str] = None,
        effort: Optional[str] = None,
        access_mode: str = "read-only",
        timeout: int = 1800,
        idle_timeout: int = 600,
        max_timeout: Optional[int] = None,
        on_delta: Optional[DeltaCallback] = None,
        on_thinking: Optional[DeltaCallback] = None,
        on_status: Optional[StatusCallback] = None,
        on_session_bound: Optional[Callable[[str, str], None]] = None,
        on_context_delivered: Optional[Callable[[], None]] = None,
        on_permission_request: Optional[Callable[[Dict[str, Any]], Dict[str, Any]]] = None,
        json_schema: Optional[Dict[str, Any]] = None,
        fork_session: bool = False,
        max_budget_usd: Optional[float] = None,
        add_dirs: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        turn_locale = current_locale()
        binary = self._claude_bin or find_claude_bin()
        if not binary:
            raise RuntimeError(t("claude.not_found", turn_locale))

        session_id = validate_resume_id(session_id, "Claude", locale=turn_locale) or None
        clean_prompt = redact_text(prompt)
        clean_model = validate_cli_token(model, "model") or "opus"
        clean_effort = self._model_effort(binary, clean_model, (effort or "").strip().lower(), turn_locale)

        cwd = workspace_path if workspace_path and Path(workspace_path).is_dir() else None
        mode_norm = (access_mode or "read-only").strip().lower()
        policy = self.resolve_access_policy(mode_norm)
        if policy.get("blocked"):
            raise PermissionError(t(policy.get("reason_key") or "policy.claude_workspace_edit_unavailable", turn_locale))
        eff_timeout = max(1, int(timeout))
        eff_idle = 0 if (idle_timeout is not None and int(idle_timeout) <= 0) else max(1, min(int(idle_timeout), eff_timeout))
        bridged = bool(
            self._approval_bridge_enabled
            and mode_norm not in ("read-only", "turbo", "full-access", "danger-full-access")
            and on_permission_request is not None
        )
        if mode_norm == "workspace-edit" and (not cwd or not bridged):
            raise PermissionError(t("policy.claude_workspace_edit_unavailable", turn_locale))

        cmd = self._build_command(binary, model=clean_model, effort=clean_effort, session_id=session_id,
                                  fork_session=fork_session, max_budget_usd=max_budget_usd, json_schema=json_schema,
                                  add_dirs=add_dirs, mode_norm=mode_norm, bridged=bridged)
        # Bridged turns speak stream-json on stdin (user frame, later permission answers); others pass plain text.
        payload = (json.dumps({"type": "user", "message": {"role": "user", "content": clean_prompt}}, ensure_ascii=False)
                   + "\n") if bridged else clean_prompt
        runner = OneShotStreamRunner(
            cmd, popen=subprocess.Popen, driver=_DRIVER, label="Claude", stdin_payload=payload,
            keep_stdin_open=bridged, cwd=cwd, procs=self._active_procs, run_key=run_key,
            deadline=ProgressDeadline(eff_timeout, eff_idle, max_timeout),
            timeout_message=lambda kind, lim: t(
                "claude.timeout_total" if kind == "total" else "claude.timeout_idle", turn_locale,
                **({"timeout": lim} if kind == "total" else {"idle": lim})),
            on_status=on_status,
        )
        stream = _ClaudeStream(session_id=session_id, fork_session=fork_session, model=clean_model,
                               json_schema=json_schema, on_delta=on_delta, on_thinking=on_thinking,
                               on_status=on_status, on_session_bound=on_session_bound,
                               on_context_delivered=on_context_delivered)
        with runner:
            for obj in runner.records():
                mtype = stream.handle(obj)
                if mtype in ("control_request", "permission_request") and bridged and on_permission_request is not None:
                    threading.Thread(
                        target=self._answer_permission, args=(runner, obj), daemon=True, name="concile-claude-perm",
                        kwargs={"run_key": run_key, "thread_id": stream.session_id, "cwd": cwd, "add_dirs": add_dirs,
                                "on_permission_request": on_permission_request},
                    ).start()
                elif mtype == "result" and bridged:
                    runner.close_stdin()
        return stream.finish(runner.outcome, locale=turn_locale, session_id=session_id, effort=clean_effort)


class _ClaudeStream:
    """Parse state of one `claude -p --output-format stream-json` turn."""

    def __init__(self, *, session_id: Optional[str], fork_session: bool, model: str,
                 json_schema: Optional[Dict[str, Any]], on_delta: Optional[DeltaCallback],
                 on_thinking: Optional[DeltaCallback], on_status: Optional[StatusCallback],
                 on_session_bound: Optional[Callable[[str, str], None]],
                 on_context_delivered: Optional[Callable[[], None]]) -> None:
        self._parent_sid = session_id
        self._fork = fork_session
        self._json_schema = json_schema
        self._on_delta = on_delta
        self._on_thinking = on_thinking
        self._on_status = on_status
        self._on_session_bound = on_session_bound
        self._on_context_delivered = on_context_delivered
        self.session_id = "" if fork_session else (session_id or "")
        self._bound_sid = ""
        self.model = model
        self.requested_model = model
        self._stream_message_id = ""
        self.reported_model = ""
        self._text: List[str] = []
        self._messages: List[str] = []
        self._thoughts: List[str] = []
        self._results: List[str] = []
        self._session_conflict = False
        self._error = ""
        self._started = False
        self._delivered = False
        self._last_delta = 0.0
        self._published = 0
        self._last_think = 0.0
        self._usage: Dict[str, Any] = {}
        self._cost: Optional[float] = None
        self._cost_scope = ""
        # Structured usage/rate-limit evidence: the typed refusal of an `assistant`/`result` record, and the
        # last `rate_limit_event` whose window was rejected without overage cover. Only read for a failed turn.
        self._limit_code = ""
        self._limit_reset: Optional[float] = None
        self._rejected_window: Optional[Dict[str, Any]] = None

    def _mark_delivered(self) -> None:
        self._started = True
        if not self._delivered:
            self._delivered = True
            if self._on_context_delivered is not None:
                self._on_context_delivered()

    def _call(self, fn: Optional[Callable[..., None]], what: str, *args: Any) -> None:
        if fn is None:
            return
        try:
            fn(*args)
        except Exception:
            if _LOG_LIMITER.allow(f"Claude {what} callback failed"):
                logger.debug("Claude %s callback failed", what, exc_info=True)

    def handle(self, obj: Dict[str, Any]) -> str:
        """Apply one stdout record; returns its `type`."""
        if obj.get("session_id"):
            if self._fork and str(obj["session_id"]).strip() == self._parent_sid:
                raise TurnExecutionError("Claude returned the parent identity during a fork.")
            sid = str(obj["session_id"]).strip()
            if self.session_id and sid != self.session_id:
                # Never deliver a foreign permission request or charge its usage to the bound session.
                self._session_conflict = True
                return ""
            self.session_id = sid
            if self.session_id and self.session_id != self._bound_sid:
                self._bound_sid = self.session_id
                if self._on_session_bound is not None:
                    self._on_session_bound(self.session_id, "claude_stream_json")
        mtype = str(obj.get("type") or "")
        if mtype == "system":
            if obj.get("model"):
                self.model = str(obj["model"])
        elif mtype == "stream_event":
            event = obj.get("event") if isinstance(obj.get("event"), dict) else {}
            if event.get("type") == "message_start" and not obj.get("parent_tool_use_id"):
                message = event.get("message")
                self._record_model(message if isinstance(message, dict) else {}, start=True)
            self._stream_event(event)
        elif mtype == "rate_limit_event":
            self._rate_limit_event(obj.get("rate_limit_info"))
        elif mtype == "assistant":
            self._mark_delivered()
            self._typed_refusal(obj)
            msg = obj.get("message") if isinstance(obj.get("message"), dict) else {}
            if not obj.get("parent_tool_use_id"):
                self._record_model(msg, start=False)
            if isinstance(msg.get("usage"), dict):
                self._usage = dict(msg["usage"])
            txt, th = _extract_content_blocks(msg.get("content"))
            if txt.strip():
                self._messages.append(txt.strip())
                if not self._text:
                    self._call(self._on_delta, "assistant-message on_delta", "\n\n".join(self._messages), txt)
            if th.strip() and not self._thoughts:
                self._thoughts.append(th.strip())
        elif mtype == "result":
            self._result(obj)
        return mtype

    def _record_model(self, message: Dict[str, Any], *, start: bool) -> None:
        # An assistant envelope may omit the model already sent in its message_start.
        # Never carry attribution across distinct messages or nested agent calls.
        mid = message.get("id")
        if start or message.get("model") or not mid or mid != self._stream_message_id:
            self.reported_model = claude_models.versioned_id(message.get("model"))
        self._stream_message_id = mid if start and isinstance(mid, str) else ""

    def _publish_text(self, chunk: str = "", *, force: bool = False) -> None:
        """Throttle snapshots, but never hold back a finished block. The tool call after it can run for minutes,
        and a live handoff in its last line would wait for the next text."""
        now = time.monotonic()
        if self._on_delta is None or self._published == len(self._text) or (not force and now - self._last_delta < 0.15):
            return
        self._last_delta = now
        self._published = len(self._text)
        self._call(self._on_delta, "on_delta", "".join(self._text), chunk)

    def _stream_event(self, ev: Dict[str, Any]) -> None:
        etype = str(ev.get("type") or "")
        if etype == "content_block_delta":
            self._mark_delivered()
            delta = ev.get("delta") if isinstance(ev.get("delta"), dict) else {}
            dtype = str(delta.get("type") or "")
            if dtype == "text_delta" and isinstance(delta.get("text"), str) and delta["text"]:
                self._text.append(delta["text"])
                self._publish_text(delta["text"])
            elif dtype == "thinking_delta" and isinstance(delta.get("thinking"), str) and delta["thinking"]:
                self._thoughts.append(delta["thinking"])
                now = time.monotonic()
                if self._on_thinking is not None and now - self._last_think >= 0.2:
                    self._last_think = now
                    self._call(self._on_thinking, "on_thinking", "".join(self._thoughts), delta["thinking"])
        elif etype == "content_block_start":
            self._mark_delivered()
            block = ev.get("content_block") if isinstance(ev.get("content_block"), dict) else {}
            if block.get("type") == "tool_use":
                self._call(self._on_status, "tool status", f"Claude: {block.get('name') or 'tool'}")
        elif etype == "content_block_stop":
            self._publish_text(force=True)
        elif etype == "message_stop" and self._text and not "".join(self._text[-2:]).endswith("\n\n"):
            self._text.append("\n\n")

    def _rate_limit_event(self, info: Any) -> None:
        """`rate_limit_event.rate_limit_info{status, resetsAt, rateLimitType, overageStatus}`: remember a window
        rejected at its limit (no overage cover); a later `allowed` window supersedes it."""
        if not isinstance(info, dict):
            return
        status = str(info.get("status") or "")
        if status == "rejected" and str(info.get("overageStatus") or "") not in _OVERAGE_COVERS:
            self._rejected_window = info
        elif status in ("allowed", "allowed_warning"):
            self._rejected_window = None

    def _typed_refusal(self, obj: Dict[str, Any]) -> None:
        """A usage/rate-limit refusal typed by the record (`assistant.error`, `api_error` + its `rate_limit_info`)."""
        api_error = str(obj.get("api_error") or "")
        error = str(obj.get("error") or "")
        code = api_error if api_error in _USAGE_LIMIT_API_ERRORS else (error if error in _RATE_LIMIT_ERRORS else "")
        if not code:
            return
        if not self._limit_code or code in _USAGE_LIMIT_API_ERRORS:
            self._limit_code = code  # the specific refusal wins over the generic `rate_limit`
        params = obj.get("api_error_params") if isinstance(obj.get("api_error_params"), dict) else {}
        info = params.get("rate_limit_info") if isinstance(params.get("rate_limit_info"), dict) else {}
        reset = _epoch_seconds(info.get("resetsAt"))
        if reset is not None:
            self._limit_reset = reset

    def limit_evidence(self) -> Tuple[str, Optional[float]]:
        """`(limit_code, reset_at)` of the structured usage-limit evidence; `("", None)` without any."""
        window = self._rejected_window
        window_reset = _epoch_seconds(window.get("resetsAt")) if window is not None else None
        if self._limit_code:
            return self._limit_code, self._limit_reset if self._limit_reset is not None else window_reset
        if window is not None:
            return str(window.get("rateLimitType") or "rate_limit_rejected"), window_reset
        return "", None

    def _result(self, obj: Dict[str, Any]) -> None:
        self._typed_refusal(obj)
        if isinstance(obj.get("usage"), dict):
            self._usage = dict(obj["usage"])
        self._cost = None
        self._cost_scope = ""
        for field, scope in (("total_cost_usd", "session"), ("cost_usd", "turn")):
            if field not in obj:
                continue
            amount = obj[field]
            self._cost_scope = scope
            if type(amount) in (int, float) and 0 <= amount <= sys.float_info.max:
                self._cost = float(amount)
            break
        text = obj.get("result")
        if obj.get("is_error"):
            self._error = str(text or obj.get("error") or "Claude Code error")
        elif self._json_schema and isinstance(obj.get("structured_output"), dict):
            text = json.dumps(obj["structured_output"], ensure_ascii=False)
        self._results.append(text.strip() if isinstance(text, str) else "")

    def _usage_snapshot(self) -> Dict[str, Any]:
        # Only the envelope specifies cost and its scope. Never add independent turn costs
        # from an ambiguous multi-result stream or trust a nested cost in the token sample.
        usage = {k: v for k, v in self._usage.items() if k not in ("cost_scope", "cost_usd", "session_cost_usd")}
        if len(self._results) > 1:
            usage["result_count"] = len(self._results)
        if self._cost_scope:
            usage["cost_scope"] = self._cost_scope
            if self._cost is None or (self._cost_scope == "turn" and len(self._results) > 1):
                usage["cost_uncertain"] = True
            else:
                usage["cost_usd"] = self._cost
        return usage

    def finish(self, outcome: OneShotOutcome, *, locale: str, session_id: Optional[str], effort: str) -> Dict[str, Any]:
        """Final flush and the turn result, or the exception of a stopped / timed-out / failed turn."""
        usage = self._usage_snapshot()
        final = "\n\n".join(filter(None, self._results)) if len(self._results) > 1 or not self._error else ""
        combined_text = final or "".join(self._text).strip() or "\n\n".join(self._messages).strip()
        combined_thinking = "".join(self._thoughts).strip()
        partial = redact_text(combined_text)
        thinking = truncate_text(redact_text(combined_thinking), 16_000) if combined_thinking else ""
        if combined_text:
            self._call(self._on_delta, "final on_delta", combined_text, "")
        if combined_thinking:
            self._call(self._on_thinking, "final on_thinking", combined_thinking, "")
        sid = self.session_id
        if outcome.status == "cancelled":
            raise TurnCancelledError(t("claude.cancelled", locale), partial_text=partial, partial_thinking=thinking,
                                     thread_id=sid, usage=usage)
        if outcome.status == "timeout":
            raise TurnTimeoutError(outcome.timeout_reason, partial_text=partial, partial_thinking=thinking,
                                   thread_id=sid, usage=usage)
        if (self._session_conflict or len(self._results) > 1
                or (not self._results and not self._error and outcome.returncode == 0)):
            invalid = TurnExecutionError(t("provider.invalid_result", locale, provider="Claude Code"),
                                         partial_text=partial, partial_thinking=thinking, thread_id=sid,
                                         outcome_unknown=True, usage=usage, exit_code=outcome.returncode)
            invalid.pause_autopilot = True
            raise invalid
        if outcome.returncode != 0 or self._error:
            err_str = redact_text((self._error or outcome.stderr_tail).strip())[:800]
            if (session_id and not self._started and not partial and not thinking
                    and is_session_not_found_error(err_str, expected_session_id=session_id)):
                raise SessionResumeError(t("error.session_not_found", locale, provider="Claude", id=session_id,
                                           detail=err_str))
            msg = (f"claude CLI exited {outcome.returncode}: {err_str or 'no output'}" if outcome.returncode != 0
                   else f"claude CLI error: {err_str}")
            limit_code, reset_at = self.limit_evidence()
            raise ClaudeTurnError(msg, limit_code=limit_code, reset_at=reset_at, partial_text=partial,
                                  partial_thinking=thinking, thread_id=sid, terminal_status="error",
                                  exit_code=outcome.returncode, usage=usage)
        if self._fork and (not sid or sid == session_id):
            raise TurnExecutionError("Claude did not confirm a forked session.", partial_text=partial,
                                     partial_thinking=thinking, usage=usage)
        return {
            "transport": "claude_stream_json",
            "thread_id": sid,
            "session_id": sid,
            "model": self.reported_model or self.model,
            "requested_model": self.requested_model,
            "reported_model": self.reported_model,
            "effort": effort,
            **({"confirmed_effort": ""} if not effort else {}),
            "thinking": thinking,
            "response": partial,
            "usage": usage,
            "cost_usd": self._cost,
        }
