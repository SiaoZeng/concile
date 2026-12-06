"""Claude Code CLI (`claude`) adapter with native stream-json streaming, thinking, and resume.

Supports Claude Code CLI 2.x (`--print --output-format stream-json --verbose
--include-partial-messages --model <model> --effort <effort> --resume <session_id>`):
- Models: `opus`, `sonnet`, `fable`, `haiku` (plus any custom Claude model ID).
- Reasoning efforts: `low`, `medium`, `high`, `xhigh`, `max`.
- Access modes:
    * `read-only`      -> `--permission-mode plan`
    * `workspace-edit` -> `--permission-mode acceptEdits`
    * `full-access`/`turbo` -> `--permission-mode bypassPermissions --dangerously-skip-permissions`
- Activity-aware idle watchdog (`idle_timeout=600`) + long max timeout (`timeout=1800`).
- Never silently spawns a blank session on timeout or Stop (`SessionResumeError` only).
"""

from __future__ import annotations

import collections
import hashlib
import json
import os
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Callable, Deque, Dict, List, Optional

from concile.i18n import current_locale, t
from concile.log import RateLimiter, get_logger
from concile.proc_utils import (
    child_seat_env,
    popen_group_kwargs,
    reap_after_stream,
    run_probe,
    terminate_tree,
    validate_resume_id,
)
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

CLAUDE_EFFORTS = ["low", "medium", "high", "xhigh", "max"]

CLAUDE_MODELS: List[Dict[str, Any]] = [
    {
        "id": "opus",
        "displayName": "Claude Opus (Latest)",
        "defaultEffort": "high",
        "efforts": list(CLAUDE_EFFORTS),
    },
    {
        "id": "sonnet",
        "displayName": "Claude Sonnet (Latest)",
        "defaultEffort": "high",
        "efforts": list(CLAUDE_EFFORTS),
    },
    {
        "id": "fable",
        "displayName": "Claude Fable (Latest)",
        "defaultEffort": "high",
        "efforts": list(CLAUDE_EFFORTS),
    },
    {
        "id": "haiku",
        "displayName": "Claude Haiku (Latest)",
        "defaultEffort": "medium",
        "efforts": ["low", "medium", "high"],
    },
]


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

    supports_progress_timeout: bool = True

    def __init__(self, claude_bin: Optional[str] = None, *, approval_bridge_enabled: bool = False) -> None:
        self._claude_bin = claude_bin
        self._approval_bridge_enabled = bool(approval_bridge_enabled)
        self._procs_lock = threading.Lock()
        self._active_procs: Dict[str, subprocess.Popen[str]] = {}
        self._cancelled_keys: set[str] = set()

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
        """Fast mtime+env signature for Claude Code's configured default model."""
        env_model = (os.environ.get("ANTHROPIC_MODEL") or "").strip()
        path = self._settings_path()
        try:
            st = path.stat()
            stat_part = f"{st.st_mtime_ns}:{st.st_size}"
        except OSError:
            stat_part = "none"
        return hashlib.sha256(f"{path}|{stat_part}|{env_model}".encode("utf-8")).hexdigest()[:12]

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
        _ = force_refresh
        models = [dict(m, efforts=list(m["efforts"])) for m in CLAUDE_MODELS]
        configured = self._configured_model_id()
        if configured:
            known_ids = {m["id"].lower() for m in models}
            try:
                safe_id = validate_cli_token(configured, "model")
            except ValueError:
                safe_id = ""
            if safe_id and safe_id.lower() not in known_ids:
                models.insert(
                    0,
                    {
                        "id": safe_id,
                        "displayName": f"{safe_id} (Configured)",
                        "defaultEffort": "high",
                        "efforts": list(CLAUDE_EFFORTS),
                    },
                )
        return models

    def cancel(self, key: str) -> bool:
        with self._procs_lock:
            proc = self._active_procs.get(key)
            if proc is None or proc.poll() is not None:
                return False
            self._cancelled_keys.add(key)
        return terminate_tree(proc, grace=1.5)

    def close(self) -> None:
        """Terminate every in-flight provider process tree (server shutdown)."""
        with self._procs_lock:
            procs = list(self._active_procs.items())
            for key, _proc in procs:
                self._cancelled_keys.add(key)
        # Synchronous escalation: a daemon reaper thread would die with the interpreter at shutdown.
        for _key, proc in procs:
            terminate_tree(proc, grace=1.5, wait=True)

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
        clean_model = validate_cli_token(model, "model") if model else "opus"
        clean_effort = (effort or "").strip().lower()
        if clean_effort not in CLAUDE_EFFORTS:
            clean_effort = ""

        cwd = workspace_path if workspace_path and Path(workspace_path).is_dir() else None
        mode_norm = (access_mode or "read-only").strip().lower()
        policy = self.resolve_access_policy(mode_norm)
        if policy.get("blocked"):
            raise PermissionError(t(policy.get("reason_key") or "policy.claude_workspace_edit_unavailable", turn_locale))
        eff_timeout = max(1, int(timeout))
        eff_idle = 0 if (idle_timeout is not None and int(idle_timeout) <= 0) else max(1, min(int(idle_timeout), eff_timeout))
        use_bidir_bridge = bool(
            self._approval_bridge_enabled
            and mode_norm not in ("read-only", "turbo", "full-access", "danger-full-access")
            and on_permission_request is not None
        )

        if mode_norm == "workspace-edit" and (not cwd or not use_bidir_bridge):
            raise PermissionError(t("policy.claude_workspace_edit_unavailable", turn_locale))

        cmd: List[str] = [
            binary,
            "-p",
            "--output-format",
            "stream-json",
            "--verbose",
            "--include-partial-messages",
        ]
        if use_bidir_bridge:
            cmd.extend(["--input-format", "stream-json"])
        if clean_model:
            cmd.extend(["--model", clean_model])
        if clean_effort:
            cmd.extend(["--effort", clean_effort])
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
            cmd.extend([
                "--restricted",
                "--permission-mode",
                "plan",
                "--permission-prompts",
                "none",
                "--tools",
                "Read,Glob,Grep",
                "--strict-mcp-config",
            ])
        elif mode_norm in ("turbo", "full-access", "danger-full-access"):
            cmd.extend(["--permission-mode", "bypassPermissions", "--dangerously-skip-permissions"])
        elif use_bidir_bridge:
            cmd.extend(["--restricted", "--strict-mcp-config", "--tools", "Read,Glob,Grep,Edit,Write",
                        "--permission-mode", "default", "--permission-prompts", "host"])
        else:
            cmd.extend(["--permission-mode", "acceptEdits", "--permission-prompts", "none"])

        proc = subprocess.Popen(
            cmd,
            cwd=cwd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            env=child_seat_env(_DRIVER),
            **popen_group_kwargs(),
        )
        if run_key:
            with self._procs_lock:
                self._cancelled_keys.discard(run_key)
                self._active_procs[run_key] = proc

        start_ts = time.monotonic()
        pd = ProgressDeadline(eff_timeout, eff_idle, max_timeout, now=start_ts)
        last_activity = [start_ts]
        timeout_reason = [""]
        stop_watchdog = threading.Event()
        stderr_chunks: Deque[str] = collections.deque(maxlen=80)

        def _drain_stderr() -> None:
            if proc.stderr is None:
                return
            try:
                for ln in proc.stderr:
                    last_activity[0] = time.monotonic()
                    stderr_chunks.append(ln)
            except Exception:
                logger.debug("Claude stderr drain stopped on error", exc_info=True)

        def _watchdog() -> None:
            while not stop_watchdog.wait(0.5):
                if proc.poll() is not None:
                    return
                now = time.monotonic()
                t_kind, t_lim, ext_info = pd.check(now, last_activity[0])
                if ext_info is not None and on_status is not None:
                    try:
                        on_status(ProgressDeadline.format_extension("Claude", ext_info))
                    except Exception:
                        if _LOG_LIMITER.allow("Claude deadline status callback failed"):
                            logger.debug("Claude deadline status callback failed", exc_info=True)
                if t_kind == "total":
                    timeout_reason[0] = t("claude.timeout_total", turn_locale, timeout=t_lim)
                    terminate_tree(proc)
                    return
                if t_kind == "idle":
                    timeout_reason[0] = t("claude.timeout_idle", turn_locale, idle=t_lim)
                    terminate_tree(proc)
                    return

        err_thread = threading.Thread(target=_drain_stderr, daemon=True)
        err_thread.start()
        wd_thread = threading.Thread(target=_watchdog, daemon=True, name="concile-claude-watchdog")
        wd_thread.start()

        stream_text_parts: List[str] = []
        assistant_messages: List[str] = []
        thought_parts: List[str] = []
        final_result_text = ""
        detected_sid = "" if fork_session else (session_id or "")
        bound_sid = ""
        detected_model = clean_model
        last_delta_cb = 0.0
        last_think_cb = 0.0
        result_error = ""
        execution_started = False
        delivered_emitted = False
        usage_info: Dict[str, Any] = {}
        cost_usd: Optional[float] = None
        stdin_lock = threading.Lock()

        def _mark_delivered() -> None:
            nonlocal execution_started, delivered_emitted
            execution_started = True
            if not delivered_emitted:
                delivered_emitted = True
                if on_context_delivered is not None:
                    on_context_delivered()

        def _respond_permission_async(req_obj: Dict[str, Any]) -> None:
            req_id = str(req_obj.get("request_id") or req_obj.get("id") or "")
            inner = req_obj.get("request") if isinstance(req_obj.get("request"), dict) else req_obj
            tool_name = str(inner.get("tool_name") or inner.get("tool") or "tool")
            tool_input = inner.get("input") if isinstance(inner.get("input"), dict) else {}
            req_info = {
                "provider": "claude",
                "provider_request_id": req_id,
                "method": str(inner.get("subtype") or req_obj.get("type") or "permission_request"),
                "kind": "approval",
                "thread_id": detected_sid,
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
                assert on_permission_request is not None
                last_activity[0] = time.monotonic()
                resp = on_permission_request(req_info) or {}
                last_activity[0] = time.monotonic()
            except Exception as exc:
                logger.debug("Claude permission handler failed; denying the request", exc_info=True)
                resp = {"decision": "deny", "error": redact_text(str(exc))}
            with self._procs_lock:
                cancelled_now = bool(run_key and run_key in self._cancelled_keys)
            if cancelled_now or timeout_reason[0] or not self._approval_bridge_enabled:
                resp = {"decision": "deny"}
            dec = str(resp.get("decision") or "deny").strip().lower()
            allow = dec in ("approve", "allow", "accept")
            if allow:
                ctrl_resp: Dict[str, Any] = {
                    "type": "control_response",
                    "response": {
                        "subtype": "success",
                        "request_id": req_id,
                        "response": {"behavior": "allow", "updatedInput": tool_input},
                    },
                }
            else:
                ctrl_resp = {
                    "type": "control_response",
                    "response": {
                        "subtype": "success",
                        "request_id": req_id,
                        "response": {
                            "behavior": "deny",
                            "message": str(resp.get("reason") or "Denied by Concile user policy"),
                        },
                    },
                }
            with stdin_lock:
                try:
                    if proc.stdin and proc.poll() is None:
                        proc.stdin.write(json.dumps(ctrl_resp, ensure_ascii=False) + "\n")
                        proc.stdin.flush()
                except (BrokenPipeError, OSError):
                    logger.debug("could not write the permission response to Claude", exc_info=True)

        try:
            assert proc.stdin is not None
            try:
                if use_bidir_bridge:
                    user_frame = {
                        "type": "user",
                        "message": {"role": "user", "content": clean_prompt},
                    }
                    with stdin_lock:
                        proc.stdin.write(json.dumps(user_frame, ensure_ascii=False) + "\n")
                        proc.stdin.flush()
                else:
                    proc.stdin.write(clean_prompt)
                    proc.stdin.close()
            except (BrokenPipeError, OSError):
                # CLI exited early (bad flag, auth error): fall through and surface its stderr.
                logger.debug("could not write the prompt to Claude stdin", exc_info=True)

            assert proc.stdout is not None
            for raw_line in proc.stdout:
                last_activity[0] = time.monotonic()
                if timeout_reason[0]:
                    break
                line = raw_line.strip()
                if not line or not line.startswith("{"):
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    if _LOG_LIMITER.allow("Claude emitted a non-JSON line; skipping it"):
                        logger.debug("Claude emitted a non-JSON line; skipping it", exc_info=True)
                    continue
                if not isinstance(obj, dict):
                    continue

                if obj.get("session_id"):
                    if fork_session and str(obj["session_id"]).strip() == session_id:
                        raise TurnExecutionError("Claude returned the parent identity during a fork.")
                    detected_sid = str(obj["session_id"]).strip()
                    if detected_sid and detected_sid != bound_sid:
                        bound_sid = detected_sid
                        if on_session_bound is not None:
                            on_session_bound(detected_sid, "claude_stream_json")

                mtype = str(obj.get("type") or "")
                if mtype in ("control_request", "permission_request") and use_bidir_bridge and on_permission_request is not None:
                    threading.Thread(
                        target=_respond_permission_async,
                        args=(obj,),
                        daemon=True,
                        name="concile-claude-perm",
                    ).start()
                    continue
                if mtype == "system":
                    if obj.get("model"):
                        detected_model = str(obj["model"])
                elif mtype == "stream_event":
                    ev = obj.get("event") if isinstance(obj.get("event"), dict) else {}
                    etype = str(ev.get("type") or "")
                    if etype == "content_block_delta":
                        _mark_delivered()
                        delta = ev.get("delta") if isinstance(ev.get("delta"), dict) else {}
                        dtype = str(delta.get("type") or "")
                        if dtype == "text_delta" and isinstance(delta.get("text"), str) and delta["text"]:
                            chunk = delta["text"]
                            stream_text_parts.append(chunk)
                            now = time.monotonic()
                            if on_delta is not None and (now - last_delta_cb >= 0.15):
                                last_delta_cb = now
                                try:
                                    on_delta("".join(stream_text_parts), chunk)
                                except Exception:
                                    if _LOG_LIMITER.allow("Claude on_delta callback failed"):
                                        logger.debug("Claude on_delta callback failed", exc_info=True)
                        elif dtype == "thinking_delta" and isinstance(delta.get("thinking"), str) and delta["thinking"]:
                            th = delta["thinking"]
                            thought_parts.append(th)
                            now = time.monotonic()
                            if on_thinking is not None and (now - last_think_cb >= 0.2):
                                last_think_cb = now
                                try:
                                    on_thinking("".join(thought_parts), th)
                                except Exception:
                                    if _LOG_LIMITER.allow("Claude on_thinking callback failed"):
                                        logger.debug("Claude on_thinking callback failed", exc_info=True)
                    elif etype == "content_block_start":
                        _mark_delivered()
                        cb = ev.get("content_block") if isinstance(ev.get("content_block"), dict) else {}
                        if cb.get("type") == "tool_use" and on_status is not None:
                            tname = str(cb.get("name") or "tool")
                            try:
                                on_status(f"Claude: {tname}")
                            except Exception:
                                if _LOG_LIMITER.allow("Claude tool status callback failed"):
                                    logger.debug("Claude tool status callback failed", exc_info=True)
                    elif etype == "message_stop" and stream_text_parts:
                        if not "".join(stream_text_parts[-2:]).endswith("\n\n"):
                            stream_text_parts.append("\n\n")
                elif mtype == "assistant":
                    _mark_delivered()
                    msg = obj.get("message") if isinstance(obj.get("message"), dict) else {}
                    if msg.get("model"):
                        detected_model = str(msg["model"])
                    if isinstance(msg.get("usage"), dict):
                        usage_info = dict(msg["usage"])
                    txt, th = _extract_content_blocks(msg.get("content"))
                    if txt.strip():
                        assistant_messages.append(txt.strip())
                        if not stream_text_parts and on_delta is not None:
                            try:
                                on_delta("\n\n".join(assistant_messages), txt)
                            except Exception:
                                if _LOG_LIMITER.allow("Claude assistant-message on_delta callback failed"):
                                    logger.debug("Claude assistant-message on_delta callback failed", exc_info=True)
                    if th.strip() and not thought_parts:
                        thought_parts.append(th.strip())
                elif mtype == "result":
                    if isinstance(obj.get("usage"), dict):
                        usage_info = dict(obj["usage"])
                    if isinstance(obj.get("total_cost_usd"), (int, float)):
                        cost_usd = float(obj["total_cost_usd"])
                    elif isinstance(obj.get("cost_usd"), (int, float)):
                        cost_usd = float(obj["cost_usd"])
                    if obj.get("is_error"):
                        result_error = str(obj.get("result") or obj.get("error") or "Claude Code error")
                    elif json_schema and isinstance(obj.get("structured_output"), dict):
                        final_result_text = json.dumps(obj["structured_output"], ensure_ascii=False)
                    elif isinstance(obj.get("result"), str) and obj["result"].strip():
                        final_result_text = obj["result"].strip()
                    if use_bidir_bridge:
                        with stdin_lock:
                            try:
                                if proc.stdin:
                                    proc.stdin.close()
                            except OSError:
                                logger.debug("could not close Claude stdin", exc_info=True)

            reap_after_stream(proc, timeout=10)
        finally:
            stop_watchdog.set()
            # Also reaps leftover process-group members after the leader exited (F01).
            terminate_tree(proc, grace=2.0)
            was_cancelled = False
            if run_key:
                with self._procs_lock:
                    if self._active_procs.get(run_key) is proc:
                        self._active_procs.pop(run_key, None)
                    was_cancelled = run_key in self._cancelled_keys
                    self._cancelled_keys.discard(run_key)
            err_thread.join(timeout=1.0)
            wd_thread.join(timeout=1.0)

        combined_text = (
            final_result_text
            or "".join(stream_text_parts).strip()
            or "\n\n".join(assistant_messages).strip()
        )
        combined_thinking = "".join(thought_parts).strip()
        redacted_partial = truncate_text(redact_text(combined_text), 120_000) if combined_text else ""
        redacted_thinking = truncate_text(redact_text(combined_thinking), 16_000) if combined_thinking else ""

        if on_delta is not None and combined_text:
            try:
                on_delta(combined_text, "")
            except Exception:
                if _LOG_LIMITER.allow("Claude final on_delta flush failed"):
                    logger.debug("Claude final on_delta flush failed", exc_info=True)
        if on_thinking is not None and combined_thinking:
            try:
                on_thinking(combined_thinking, "")
            except Exception:
                if _LOG_LIMITER.allow("Claude final on_thinking flush failed"):
                    logger.debug("Claude final on_thinking flush failed", exc_info=True)

        if was_cancelled:
            raise TurnCancelledError(
                t("claude.cancelled", turn_locale),
                partial_text=redacted_partial,
                partial_thinking=redacted_thinking,
                thread_id=detected_sid,
            )
        if timeout_reason[0]:
            raise TurnTimeoutError(
                timeout_reason[0],
                partial_text=redacted_partial,
                partial_thinking=redacted_thinking,
                thread_id=detected_sid,
            )

        if proc.returncode != 0 or result_error:
            err_str = redact_text((result_error or "".join(stderr_chunks)).strip())[:800]
            if (
                session_id
                and not execution_started
                and not redacted_partial
                and not redacted_thinking
                and is_session_not_found_error(err_str, expected_session_id=session_id)
            ):
                raise SessionResumeError(t("error.session_not_found", turn_locale, provider="Claude", id=session_id, detail=err_str))
            msg = (
                f"claude CLI exited {proc.returncode}: {err_str or 'no output'}"
                if proc.returncode != 0
                else f"claude CLI error: {err_str}"
            )
            raise TurnExecutionError(
                msg,
                partial_text=redacted_partial,
                partial_thinking=redacted_thinking,
                thread_id=detected_sid,
                terminal_status="error",
                exit_code=proc.returncode,
            )

        if fork_session and (not detected_sid or detected_sid == session_id):
            raise TurnExecutionError("Claude did not confirm a forked session.")

        return {
            "transport": "claude_stream_json",
            "thread_id": detected_sid,
            "session_id": detected_sid,
            "model": detected_model or clean_model,
            "effort": clean_effort,
            "thinking": redacted_thinking,
            "response": redacted_partial,
            "usage": usage_info,
            "cost_usd": cost_usd,
        }
