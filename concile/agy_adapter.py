"""Antigravity CLI (`agy`) provider adapter with live NDJSON streaming, model catalog, and thinking effort."""

from __future__ import annotations

import collections
import json
import os
import queue
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Callable, Deque, Dict, List, Optional, Set, Tuple

from concile.acp_adapter import AcpClient, ContinuationCallback
from concile.agy_profile import prepare_agy_lean_gemini_dir, split_agy_model_effort
from concile.i18n import current_locale, t
from concile.log import RateLimiter, get_logger
from concile.proc_utils import (
    child_seat_env,
    is_safe_external_id,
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

_DRIVER = "antigravity"  # credential-table driver for child_seat_env()/run_probe()

DeltaCallback = Callable[[str, str], None]
StatusCallback = Callable[[str], None]

_EFFORT_ORDER = ("low", "medium", "high", "xhigh", "max")
# One-shot `agy --print=<prompt>` carries the prompt on argv; Linux limits one argument to 128 KiB.
_AGY_ARGV_PROMPT_LIMIT_BYTES = 100 * 1024
_EFFORT_SUFFIX_RE = re.compile(r"^(.*?)-(low|medium|high|xhigh|max)$")
_DISPLAY_EFFORT_RE = re.compile(r"\s*\((Low|Medium|High|XHigh|Max)\)\s*$", re.IGNORECASE)
_SUBAGENT_CID_RE = re.compile(r'"conversationId"\s*:\s*"([0-9a-fA-F-]{8,64})"')
_TASK_ID_RE = re.compile(r"task id:\s*[A-Za-z0-9_-]+/(task-\d+)")
_TASK_DONE_RE = re.compile(
    r"(?i)task\s+id[:\s\"']+[A-Za-z0-9_-]+/(task-\d+)[\"']?\s+(?:finished|completed|exited|cancelled|canceled|killed|failed)"
)


AGY_READ_ONLY_DENY_RULES = (
    "write_file(*)",
    "command(*)",
    "mcp(*)",
    "execute_url(*)",
    "download_url(*)",
)


def build_agy_read_only_settings() -> Dict[str, Any]:
    """Session-only `--settings` policy enforcing AGY read-only even over permissive local/shared profiles.

    Antigravity CLI evaluates `permissions` strictly as `Deny > Ask > Allow` across all scopes
    (Global, Project, Shared) and all modes (`auto`, `accept-edits`, `always-proceed`, `request-review`).
    Passing explicit wildcard deny rules via `--settings` blocks file writes (`write_file`/`edit_file`),
    shell execution (`run_command`), MCP tools (eager and lazy), and browser navigation/downloads
    without relying on `--mode plan` (which is ignored under `--disable-slash-commands`).
    """
    return {
        "agentMode": "",
        "toolPermission": "request-review",
        "enableTerminalSandbox": True,
        "allowNonWorkspaceAccess": False,
        "permissions": {
            "allow": [],
            "ask": [],
            "deny": list(AGY_READ_ONLY_DENY_RULES),
        },
    }


def _unquote_agy_arg(val: Any) -> str:
    """Best-effort unwrap of JSON-quoted scalar argument values in AGY transcript tool calls."""
    if val is None:
        return ""
    if isinstance(val, str):
        s = val.strip()
        if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
            try:
                decoded = json.loads(s)
                if isinstance(decoded, str):
                    return decoded.strip()
            except ValueError:
                logger.debug("AGY argument is not a JSON string literal; keeping it verbatim", exc_info=True)
        return s
    return str(val).strip()


def _summarize_agy_tool_call(tc: Dict[str, Any]) -> str:
    """Build a concise, redacted, path-safe summary for one AGY transcript tool call."""
    name = str(tc.get("name") or "").strip()
    if not name:
        return ""
    args = tc.get("args") if isinstance(tc.get("args"), dict) else (
        tc.get("arguments") if isinstance(tc.get("arguments"), dict) else {}
    )
    hint = ""
    if name == "update_focus":
        hint = _unquote_agy_arg(args.get("focus"))
        if hint:
            return truncate_text(redact_text(f"focus: {hint}"), 72)
    elif name == "update_steps":
        raw_steps = args.get("steps")
        steps_list = raw_steps
        if isinstance(raw_steps, str):
            try:
                steps_list = json.loads(raw_steps)
            except ValueError:
                steps_list = None
        if isinstance(steps_list, list):
            active_step = next(
                (
                    str(item.get("title") or "").strip()
                    for item in steps_list
                    if isinstance(item, dict) and str(item.get("status") or "") == "in_progress" and item.get("title")
                ),
                "",
            )
            if active_step:
                return truncate_text(redact_text(f"step: {active_step}"), 72)
    elif name == "run_command":
        hint = _unquote_agy_arg(args.get("toolSummary"))
    elif name in ("read_file", "edit_file", "write_file"):
        raw_path = _unquote_agy_arg(args.get("Path") or args.get("path"))
        if raw_path:
            hint = os.path.basename(raw_path.replace("\\", "/").rstrip("/"))
    elif name == "invoke_subagent":
        hint = _unquote_agy_arg(args.get("Role") or args.get("TypeName"))
    elif name == "manage_task":
        act = _unquote_agy_arg(args.get("Action"))
        tid = _unquote_agy_arg(args.get("TaskId"))
        hint = f"{act} {tid}".strip()
    elif name == "search_web":
        hint = _unquote_agy_arg(args.get("query"))
    if hint:
        return truncate_text(redact_text(f"{name} ({hint})"), 72)
    return redact_text(name)[:48]


def _tail_bound_thinking(text: str, limit: int = 16_000) -> str:
    """Keep the newest thinking tail when multi-hour runs exceed the live thinking cap."""
    clean = redact_text(text).strip()
    if len(clean) <= limit:
        return clean
    prefix = "… (earlier thinking trimmed)\n\n"
    keep = max(256, limit - len(prefix))
    tail = clean[-keep:]
    # Snap forward to a nearby newline/whitespace boundary so trimmed thinking never begins mid-word.
    snap_window = tail[:80]
    nl = snap_window.find("\n")
    if nl >= 0 and nl < len(tail) - 64:
        tail = tail[nl + 1:]
    else:
        sp = snap_window.find(" ")
        if sp >= 0 and sp < len(tail) - 64:
            tail = tail[sp + 1:]
    return prefix + tail.lstrip()


def _extract_step_thinking_and_status(su: Dict[str, Any]) -> Tuple[List[str], str]:
    """Extract thinking deltas and optional step-indexed tool/step status label from one AGY `step_update` frame."""
    thoughts = [
        str(su[tk])
        for tk in ("thought_delta", "thinking_delta", "reasoning_delta")
        if isinstance(su.get(tk), str) and su.get(tk)
    ]
    step_type = str(su.get("step_type") or "").strip()
    status_msg = ""
    if step_type and step_type.lower() not in ("user_input", "system_message", "agent_response"):
        tname = str(su.get("tool_name") or "").strip()
        label = f"{step_type}: {tname}" if tname else step_type
        st_val = str(su.get("state") or "").strip()
        base = f"{label} ({st_val})" if st_val else label
        step_idx = su.get("step_index")
        status_msg = f"#{step_idx} · {base}" if isinstance(step_idx, int) and step_idx >= 0 else base
    return thoughts, status_msg


def build_agy_mcp_settings(mcp_profile: str = "lean") -> Dict[str, Any]:
    """Session-only `--settings` policy for child AGY seats.

    - `lean` (default): blocks all MCP tool calls (`mcp(*)`) so child seats stay focused on native
      file/shell tools without recursive Concile or heavyweight Cloud/Browser MCP distraction.
    - `full`: permits external harness MCPs while strictly denying recursive `concile_*` tools.
    """
    norm = str(mcp_profile or "lean").strip().lower()
    deny = ["mcp(concile_*)"] if norm == "full" else ["mcp(*)"]
    return {
        "permissions": {
            "allow": [],
            "ask": [],
            "deny": deny,
        },
    }


def resolve_agy_access_policy(access_mode: str, *, approval_bridge_enabled: bool = False) -> Dict[str, Any]:
    """Only advertise modes whose enforcement is empirically verified across provider tools.

    `approval_bridge_enabled` is accepted for uniform adapter resolver parity; headless `agy --print`
    has no stdio approval bridge, so `workspace-edit` remains blocked regardless of that flag.
    """
    _ = approval_bridge_enabled
    norm = (access_mode or "read-only").strip().lower()
    if norm == "read-only":
        return {
            "configured_access_mode": norm,
            "effective_access_mode": "read-only",
            "enforceable": True,
            "blocked": False,
            "enforcement": "agy_sandbox_settings_deny",
            "blocks_file_writes": True,
            "blocks_shell": True,
            "blocks_mcp_mutations": True,
            "reason_key": "",
        }
    if norm in ("turbo", "full-access", "danger-full-access"):
        return {
            "configured_access_mode": norm,
            "effective_access_mode": "turbo",
            "enforceable": True,
            "blocked": False,
            "enforcement": "agy_auto_bypass",
            "blocks_file_writes": False,
            "blocks_shell": False,
            "blocks_mcp_mutations": False,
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


def default_agy_brain_root() -> Path:
    override = (os.environ.get("CONCILE_AGY_BRAIN_ROOT") or "").strip()
    if override:
        return Path(override).expanduser()
    return Path.home() / ".gemini" / "antigravity-cli" / "brain"


class _AgyBrainMonitor:
    """Tracks live `agy` filesystem activity (`transcript.jsonl`, `tasks/*.log`, subagents).

    `agy --output-format stream-json` strictly orders `step_update` emissions by `step_index`
    (head-of-line blocking): while an async `run_command` or `schedule` step stays `RUNNING`,
    all subsequent `step_update` events (including `PLANNER_RESPONSE` updates and reactive
    wakeups) are held back on `stdout`, and `stderr` only logs `root agent idle` once.
    Tailing the conversation's `.system_generated/` artifacts provides exact liveness and
    interim progress without false positives on genuinely hung turns.
    """

    def __init__(self, brain_root: Path, initial_cid: str = "", *, locale: Optional[str] = None) -> None:
        self._brain_root = brain_root
        self._initial_cid = (initial_cid or "").strip()
        self._locale = locale
        self._active_cid = ""
        self._transcript_offset = 0
        self._transcript_partial = b""
        self._prior_max_step_index = -1
        self._task_snaps: Dict[str, Tuple[int, int]] = {}
        self._running_tasks: Set[str] = set()
        self._subagent_cids: Set[str] = set()
        self._subagent_snaps: Dict[str, Tuple[int, int]] = {}
        self._poll_lock = threading.Lock()
        if self._initial_cid:
            self._init_cid(self._initial_cid, from_end=True)

    @property
    def has_running_work(self) -> bool:
        with self._poll_lock:
            return bool(self._running_tasks)

    def prior_max_step_index(self) -> int:
        return self._prior_max_step_index

    def read_user_input_content(self, cid: str, step_index: int) -> Optional[str]:
        """Inspect transcript.jsonl for a USER_INPUT record at `step_index` (tail-first fast path)."""
        cid_clean = (cid or "").strip()
        if not cid_clean:
            return None
        tp = self._sysgen_dir(cid_clean) / "logs" / "transcript.jsonl"
        try:
            if not tp.is_file():
                return None
            file_size = tp.stat().st_size

            def _scan_from(offset: int) -> Optional[str]:
                with tp.open("rb") as fh:
                    if offset > 0:
                        fh.seek(offset)
                        fh.readline()  # discard partial leading line
                    for raw in fh:
                        ln = raw.decode("utf-8", errors="replace").strip()
                        if not ln or not ln.startswith("{"):
                            continue
                        try:
                            obj = json.loads(ln)
                        except json.JSONDecodeError:
                            if _LOG_LIMITER.allow("AGY transcript line is not JSON; skipping it"):
                                logger.debug("AGY transcript line is not JSON; skipping it", exc_info=True)
                            continue
                        if not isinstance(obj, dict):
                            continue
                        if obj.get("step_index") == step_index and str(obj.get("type") or "").upper() in ("USER_INPUT", "USER"):
                            return str(obj.get("content") or obj.get("text") or "")
                return None

            if file_size > 65_536:
                hit = _scan_from(file_size - 65_536)
                if hit is not None:
                    return hit
            return _scan_from(0)
        except OSError:
            logger.debug("could not read the AGY user-input transcript", exc_info=True)
            return None

    def _sysgen_dir(self, cid: str) -> Path:
        if not is_safe_external_id(cid):
            # F33: never join an untrusted stream `conversation_id` into a filesystem path.
            return self._brain_root / ".concile-invalid-cid" / ".system_generated"
        return self._brain_root / cid / ".system_generated"

    def _snapshot_tasks(self, tasks_dir: Path, target: Dict[str, Tuple[int, int]]) -> None:
        if not tasks_dir.is_dir():
            return
        try:
            for entry in tasks_dir.iterdir():
                if entry.suffix != ".log":
                    continue
                try:
                    st = entry.stat()
                    target[str(entry)] = (st.st_mtime_ns, st.st_size)
                except OSError:
                    if _LOG_LIMITER.allow("could not stat an AGY task entry; skipping it"):
                        logger.debug("could not stat an AGY task entry; skipping it", exc_info=True)
                    continue
        except OSError:
            logger.debug("could not list the AGY tasks directory", exc_info=True)

    def _init_cid(self, cid: str, *, from_end: bool) -> None:
        self._active_cid = cid
        self._transcript_offset = 0
        self._transcript_partial = b""
        self._prior_max_step_index = -1
        self._task_snaps.clear()
        self._running_tasks.clear()
        sysgen = self._sysgen_dir(cid)
        if from_end:
            tp = sysgen / "logs" / "transcript.jsonl"
            try:
                if tp.is_file():
                    file_size = tp.stat().st_size

                    def _max_step_from(offset: int) -> int:
                        best = -1
                        with tp.open("rb") as fh:
                            if offset > 0:
                                fh.seek(offset)
                                fh.readline()  # discard partial leading line
                            for raw in fh:
                                ln = raw.decode("utf-8", errors="replace").strip()
                                if not ln or not ln.startswith("{"):
                                    continue
                                try:
                                    obj = json.loads(ln)
                                except json.JSONDecodeError:
                                    if _LOG_LIMITER.allow("AGY task log line is not JSON; skipping it"):
                                        logger.debug("AGY task log line is not JSON; skipping it", exc_info=True)
                                    continue
                                if isinstance(obj, dict) and isinstance(obj.get("step_index"), int):
                                    if obj["step_index"] > best:
                                        best = obj["step_index"]
                        return best

                    best_step = _max_step_from(file_size - 65_536) if file_size > 65_536 else -1
                    if best_step < 0:
                        best_step = _max_step_from(0)
                    self._prior_max_step_index = best_step
                    self._transcript_offset = file_size
            except OSError:
                self._transcript_offset = 0
                self._prior_max_step_index = -1
            self._snapshot_tasks(sysgen / "tasks", self._task_snaps)

    def poll(self, cid: str) -> Dict[str, Any]:
        with self._poll_lock:
            return self._poll_locked(cid)

    def _poll_locked(self, cid: str) -> Dict[str, Any]:
        cid_clean = (cid or "").strip()
        if not cid_clean:
            return {"active": False, "texts": [], "thinking": [], "status": "", "status_step": -1, "status_is_tool": False, "truncated": False, "has_running_tasks": False}
        if cid_clean != self._active_cid:
            # Brand-new conversation (no resume_id): read from offset 0 so all steps are seen.
            self._init_cid(cid_clean, from_end=(cid_clean == self._initial_cid and bool(self._initial_cid)))

        sysgen = self._sysgen_dir(cid_clean)
        if not sysgen.is_dir():
            return {"active": False, "texts": [], "thinking": [], "status": "", "status_step": -1, "status_is_tool": False, "truncated": False, "has_running_tasks": bool(self._running_tasks)}

        active = False
        texts: List[Tuple[int, str]] = []
        thinking: List[Tuple[int, str]] = []
        status = ""
        status_step = -1
        status_is_tool = False
        truncated = False

        # 1. Tail `logs/transcript.jsonl` incrementally by byte offset.
        tp = sysgen / "logs" / "transcript.jsonl"
        try:
            if tp.is_file():
                st = tp.stat()
                if st.st_size < self._transcript_offset:
                    self._transcript_offset = 0
                    self._transcript_partial = b""
                    self._running_tasks.clear()
                    truncated = True
                if st.st_size > self._transcript_offset:
                    with tp.open("rb") as fh:
                        fh.seek(self._transcript_offset)
                        chunk = fh.read(st.st_size - self._transcript_offset)
                    self._transcript_offset += len(chunk)
                    if chunk:
                        active = True
                        buf = self._transcript_partial + chunk
                        if buf.endswith(b"\n"):
                            raw_lines = buf.splitlines()
                            self._transcript_partial = b""
                        else:
                            parts = buf.splitlines()
                            raw_lines = parts[:-1]
                            self._transcript_partial = parts[-1] if parts else b""
                        for raw in raw_lines:
                            line_str = raw.decode("utf-8", errors="replace").strip()
                            if not line_str or not line_str.startswith("{"):
                                continue
                            try:
                                obj = json.loads(line_str)
                            except json.JSONDecodeError:
                                if _LOG_LIMITER.allow("AGY task log line is not JSON; skipping it"):
                                    logger.debug("AGY task log line is not JSON; skipping it", exc_info=True)
                                continue
                            if not isinstance(obj, dict):
                                continue
                            stype = str(obj.get("type") or "")
                            step_idx = obj.get("step_index")
                            if (
                                isinstance(step_idx, int)
                                and self._prior_max_step_index >= 0
                                and step_idx <= self._prior_max_step_index
                            ):
                                continue
                            content = str(obj.get("content") or "")
                            for scid in _SUBAGENT_CID_RE.findall(content):
                                if scid != cid_clean and scid not in self._subagent_cids:
                                    self._subagent_cids.add(scid)
                                    sub_sysgen = self._sysgen_dir(scid)
                                    self._snapshot_tasks(sub_sysgen / "tasks", self._subagent_snaps)
                            if stype == "PLANNER_RESPONSE":
                                trimmed = content.strip()
                                if trimmed and isinstance(step_idx, int):
                                    texts.append((step_idx, trimmed))
                                raw_think = str(obj.get("thinking") or "").strip()
                                if raw_think and isinstance(step_idx, int):
                                    thinking.append((step_idx, redact_text(raw_think)))
                                tcs = obj.get("tool_calls")
                                if isinstance(tcs, list) and tcs:
                                    summaries = [
                                        s for s in (_summarize_agy_tool_call(tc) for tc in tcs if isinstance(tc, dict))
                                        if s
                                    ]
                                    if summaries:
                                        prefix = f"Step #{step_idx} · " if isinstance(step_idx, int) and step_idx >= 0 else "agy: "
                                        extra_cnt = f" (+{len(summaries) - 2})" if len(summaries) > 2 else ""
                                        status = f"{prefix}{', '.join(summaries[:2])}{extra_cnt}"
                                        status_step = step_idx if isinstance(step_idx, int) else -1
                                        status_is_tool = True
                                elif raw_think and isinstance(step_idx, int) and step_idx >= 0:
                                    status = f"Step #{step_idx} · thinking"
                                    status_step = step_idx
                                    status_is_tool = False
                            elif stype == "GENERIC":
                                st_upper = str(obj.get("status") or "").upper()
                                m_task = _TASK_ID_RE.search(content)
                                if st_upper == "RUNNING" and m_task:
                                    self._running_tasks.add(m_task.group(1))
                                    status = t("agy.bg_task_active", self._locale, task=m_task.group(1))
                                    status_step = -1
                                    status_is_tool = False
                                elif st_upper in ("DONE", "ERROR", "CANCELLED", "CANCELED") and m_task:
                                    self._running_tasks.discard(m_task.group(1))
                            elif stype == "SYSTEM_MESSAGE":
                                m_done = _TASK_DONE_RE.search(content)
                                if m_done:
                                    self._running_tasks.discard(m_done.group(1))
                                    status = t("agy.bg_task_done", self._locale)
                                    status_step = -1
                                    status_is_tool = False
                                elif "Task id" in content:
                                    status = t("agy.bg_task_done", self._locale)
                                    status_step = -1
                                    status_is_tool = False
        except OSError:
            logger.debug("could not check the AGY transcript file", exc_info=True)

        # 2. Check `tasks/*.log` growth / mtime updates (e.g. MLX training stdout).
        tasks_dir = sysgen / "tasks"
        if tasks_dir.is_dir():
            try:
                for entry in tasks_dir.iterdir():
                    if entry.suffix != ".log":
                        continue
                    try:
                        st = entry.stat()
                    except OSError:
                        if _LOG_LIMITER.allow("could not stat an AGY task entry; skipping it"):
                            logger.debug("could not stat an AGY task entry; skipping it", exc_info=True)
                        continue
                    key = str(entry)
                    snap = (st.st_mtime_ns, st.st_size)
                    prev = self._task_snaps.get(key)
                    if prev != snap:
                        self._task_snaps[key] = snap
                        active = True
                        if not status:
                            kb = st.st_size / 1024.0
                            status = t("agy.bg_task_active_kb", self._locale, task=entry.stem, kb=kb)
                            status_step = -1
                            status_is_tool = False
            except OSError:
                logger.debug("could not list the AGY tasks directory", exc_info=True)

        # 3. Check spawned subagent transcripts & task logs.
        for scid in list(self._subagent_cids):
            sub_sysgen = self._sysgen_dir(scid)
            if not sub_sysgen.is_dir():
                continue
            candidates: List[Path] = [sub_sysgen / "logs" / "transcript.jsonl"]
            sub_tasks = sub_sysgen / "tasks"
            if sub_tasks.is_dir():
                try:
                    candidates.extend(p for p in sub_tasks.iterdir() if p.suffix == ".log")
                except OSError:
                    if _LOG_LIMITER.allow("could not list an AGY sub-task directory"):
                        logger.debug("could not list an AGY sub-task directory", exc_info=True)
            for p in candidates:
                try:
                    if not p.is_file():
                        continue
                    st = p.stat()
                except OSError:
                    if _LOG_LIMITER.allow("could not stat an AGY task log; skipping it"):
                        logger.debug("could not stat an AGY task log; skipping it", exc_info=True)
                    continue
                key = str(p)
                snap = (st.st_mtime_ns, st.st_size)
                if self._subagent_snaps.get(key) != snap:
                    self._subagent_snaps[key] = snap
                    active = True
                    if not status:
                        status = t("agy.subagent_working", self._locale, sid=scid[:8])
                        status_step = -1
                        status_is_tool = False

        return {
            "active": active,
            "texts": texts,
            "thinking": thinking,
            "status": status,
            "status_step": status_step,
            "status_is_tool": status_is_tool,
            "truncated": truncated,
            "has_running_tasks": bool(self._running_tasks),
        }

_FALLBACK_MODELS: List[Dict[str, Any]] = [
    {
        "id": "gemini-4-neon",
        "displayName": "Gemini 4 Neon",
        "defaultEffort": "high",
        "efforts": ["low", "medium", "high", "xhigh"],
        "effortModelMap": {
            "low": "gemini-4-neon-low",
            "medium": "gemini-4-neon-medium",
            "high": "gemini-4-neon-high",
            "xhigh": "gemini-4-neon-xhigh",
        },
    },
    {
        "id": "gemini-4-carbon",
        "displayName": "Gemini 4 Carbon",
        "defaultEffort": "high",
        "efforts": ["low", "medium", "high"],
        "effortModelMap": {
            "low": "gemini-4-carbon-low",
            "medium": "gemini-4-carbon-medium",
            "high": "gemini-4-carbon-high",
        },
    },
    {
        "id": "gemini-3.8-flash",
        "displayName": "Gemini 3.8 Flash",
        "defaultEffort": "medium",
        "efforts": ["low", "medium", "high"],
        "effortModelMap": {
            "low": "gemini-3.8-flash-low",
            "medium": "gemini-3.8-flash-medium",
            "high": "gemini-3.8-flash-high",
        },
    },
    {
        "id": "claude-opus-5-5",
        "displayName": "Claude Opus 5.5",
        "defaultEffort": "high",
        "efforts": ["low", "medium", "high"],
        "effortModelMap": {
            "low": "claude-opus-5-5-low",
            "medium": "claude-opus-5-5-medium",
            "high": "claude-opus-5-5-high",
        },
    },
    {
        "id": "claude-sonnet-5-5",
        "displayName": "Claude Sonnet 5.5",
        "defaultEffort": "medium",
        "efforts": ["low", "medium", "high"],
        "effortModelMap": {
            "low": "claude-sonnet-5-5-low",
            "medium": "claude-sonnet-5-5-medium",
            "high": "claude-sonnet-5-5-high",
        },
    },
]


def find_agy_bin() -> Optional[str]:
    override = (os.environ.get("CONCILE_AGY_BIN") or "").strip()
    if override and Path(override).is_file():
        return override
    found = shutil.which("agy")
    if found:
        return found
    for candidate in (Path.home() / ".local" / "bin" / "agy", Path("/opt/homebrew/bin/agy")):
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return None


def parse_agy_models_output(raw: str) -> List[Dict[str, Any]]:
    """Group `agy models` rows like `gemini-4-neon-xhigh\\tGemini 4 Neon (XHigh)` by base model."""
    grouped: Dict[str, Dict[str, Any]] = {}
    order: List[str] = []

    for line in (raw or "").splitlines():
        line = line.strip()
        if not line or "\t" not in line:
            continue
        raw_id, raw_name = [p.strip() for p in line.split("\t", 1)]
        if not raw_id:
            continue
        m = _EFFORT_SUFFIX_RE.match(raw_id)
        if m:
            base_id = m.group(1)
            effort = m.group(2).lower()
            clean_name = _DISPLAY_EFFORT_RE.sub("", raw_name).strip() or base_id
        else:
            base_id = raw_id
            effort = ""
            clean_name = raw_name or raw_id

        if base_id not in grouped:
            grouped[base_id] = {
                "id": base_id,
                "displayName": clean_name,
                "defaultEffort": "high",
                "efforts": [],
                "effortModelMap": {},
            }
            order.append(base_id)

        entry = grouped[base_id]
        if effort:
            if effort not in entry["efforts"]:
                entry["efforts"].append(effort)
            entry["effortModelMap"][effort] = raw_id
        else:
            entry["effortModelMap"]["default"] = raw_id

    out: List[Dict[str, Any]] = []
    for base_id in order:
        entry = grouped[base_id]
        if entry["efforts"]:
            entry["efforts"].sort(key=lambda e: _EFFORT_ORDER.index(e) if e in _EFFORT_ORDER else 99)
            entry["defaultEffort"] = "high" if "high" in entry["efforts"] else entry["efforts"][-1]
        else:
            entry["efforts"] = ["low", "medium", "high"]
            entry["defaultEffort"] = "medium"
        out.append(entry)
    return out


class AgyAdapter:
    """Drives Google Antigravity CLI (`agy`) as a first-class streaming chat participant."""

    # P1-C4 explicit capability flags: warm follow-ups via `--input-format stream-json` strictly
    # after `result` are distinct from true mid-turn steering; native `agy acp` (>= 1.5.0) adds
    # non-blocking `steersWithPrompt` mid-turn steering and Zero-MCP lean isolation.
    supports_warm_followup: bool = True
    supports_progress_timeout: bool = True
    supports_mcp_profile: bool = True

    def __init__(
        self,
        agy_bin: Optional[str] = None,
        brain_root: Optional[Path] = None,
        *,
        approval_bridge_enabled: bool = False,
        prefer_acp: Optional[bool] = None,
        data_dir: Optional[Path] = None,
    ) -> None:
        self._agy_bin = agy_bin
        self._brain_root = Path(brain_root) if brain_root is not None else None
        self._approval_bridge_enabled = bool(approval_bridge_enabled)
        self._data_dir = Path(data_dir).expanduser() if data_dir is not None else None
        env_transport = (os.environ.get("CONCILE_AGY_TRANSPORT") or "").strip().lower()
        if prefer_acp is not None:
            self._prefer_acp = bool(prefer_acp)
        elif env_transport in ("stream-json", "stream_json", "legacy", "print"):
            self._prefer_acp = False
        elif env_transport == "acp":
            self._prefer_acp = True
        else:
            # Prefer native `agy acp` for real Antigravity CLI installs; keep explicit
            # fake `agy_bin` harnesses on `stream-json` unless they opt into `prefer_acp=True`.
            self._prefer_acp = agy_bin is None
        self._models_cache: Optional[Tuple[float, List[Dict[str, Any]]]] = None
        self._models_cache_ok = False
        self._cache_lock = threading.Lock()
        self._models_fetch_lock = threading.Lock()
        self._models_refreshing = False
        self._procs_lock = threading.Lock()
        self._active_procs: Dict[str, subprocess.Popen[str]] = {}
        self._cancelled_keys: set[str] = set()
        self._warm_lock = threading.Lock()
        self._warm_procs: "collections.OrderedDict[str, Dict[str, Any]]" = collections.OrderedDict()
        self._max_warm_procs = 16
        self._warm_idle_ttl_s = 600.0
        self._acp_lock = threading.Lock()
        self._acp_clients: "collections.OrderedDict[str, Tuple[AcpClient, str]]" = collections.OrderedDict()
        self._acp_active_sessions: Dict[str, str] = {}
        self._acp_sidecar_clients: Dict[str, AcpClient] = {}
        self._max_acp_clients = 16
        self._on_continuation: Optional[ContinuationCallback] = None

    @property
    def supports_acp_transport(self) -> bool:
        if not self._prefer_acp:
            return False
        # Respect explicit instance-level overrides of `run_turn` / `run_warm_turn` (e.g. test mocks)
        # when `run_acp_turn` was not overridden alongside them.
        inst = self.__dict__
        if ("run_turn" in inst or "run_warm_turn" in inst) and "run_acp_turn" not in inst:
            return False
        return True

    @property
    def supports_mid_turn_steering(self) -> bool:
        return self.supports_acp_transport

    def _evict_warm_procs(self, *, exclude_key: str = "") -> None:
        """Terminate idle or excess warm `agy` stream-json subprocesses outside `_warm_lock`."""
        now = time.monotonic()
        to_terminate: List[Any] = []
        with self._warm_lock:
            for key, slot in list(self._warm_procs.items()):
                if key == exclude_key:
                    continue
                if int(slot.get("in_use") or 0) > 0 or slot["lock"].locked():
                    continue
                proc = slot.get("proc")
                last_used = float(slot.get("last_used") or 0.0)
                if proc is None or proc.poll() is not None or (now - last_used) >= self._warm_idle_ttl_s:
                    self._warm_procs.pop(key, None)
                    if proc is not None and proc.poll() is None:
                        to_terminate.append(proc)
            while len(self._warm_procs) > self._max_warm_procs:
                evicted = False
                for key, slot in list(self._warm_procs.items()):
                    if key == exclude_key or int(slot.get("in_use") or 0) > 0 or slot["lock"].locked():
                        continue
                    self._warm_procs.pop(key, None)
                    proc = slot.get("proc")
                    if proc is not None and proc.poll() is None:
                        to_terminate.append(proc)
                    evicted = True
                    break
                if not evicted:
                    break
        for proc in to_terminate:
            try:
                terminate_tree(proc, grace=0.5, wait=True)
            except Exception:
                logger.debug("AGY warm process termination failed during eviction", exc_info=True)

    def set_approval_bridge_enabled(self, enabled: bool) -> None:
        self._approval_bridge_enabled = bool(enabled)
        with self._acp_lock:
            acp_clients = [pair[0] for pair in self._acp_clients.values()]
        for client in acp_clients:
            client.set_approval_bridge_enabled(self._approval_bridge_enabled)

    def capabilities(self) -> Dict[str, Any]:
        return {
            "provider": "antigravity",
            "supports_acp_transport": self.supports_acp_transport,
            "supports_warm_followup": self.supports_warm_followup,
            "supports_mid_turn_steering": self.supports_mid_turn_steering,
            "supports_native_goal": True,
            "supports_cli_internal_print": ["model", "usage"],
        }

    def _lean_gemini_env(
        self,
        mcp_profile: str,
        *,
        isolated_app_data: bool = False,
    ) -> Tuple[Optional[Path], Dict[str, str]]:
        """Prepare a private Zero-MCP lean `GEMINI_HOME` when `mcp_profile == 'lean'`."""
        norm = "full" if str(mcp_profile or "lean").strip().lower() == "full" else "lean"
        if norm == "lean" and (self._agy_bin is None or self._data_dir is not None):
            return prepare_agy_lean_gemini_dir(self._data_dir, link_cli_sessions=not isolated_app_data)
        return None, {}

    def set_continuation_handler(self, handler: Optional[ContinuationCallback]) -> None:
        """Register the receiver of post-settle continuation turns of native `agy acp` seat sessions.

        `agy acp` keeps answering on a session after its prompt settled (a background command it
        started finishes); the embedded `AcpClient(provider_id="agy_acp")` turns that output into a
        continuation event, which this adapter tags with the seat `run_key` and the seat transport
        (`agy_acp_stdio`) before handing it to `handler`.
        """
        with self._acp_lock:
            self._on_continuation = handler

    def _continuation_sink(self, run_key: str) -> ContinuationCallback:
        """Per-seat sink of a seat's `AcpClient`: tag continuations with the seat binding they belong to."""
        def _sink(event: Dict[str, Any]) -> None:
            with self._acp_lock:
                handler = self._on_continuation
            if handler is None:
                logger.warning(
                    "Antigravity ACP continuation for %s on session %s was not delivered: no handler registered",
                    run_key, event.get("session_id") or "?",
                )
                return
            handler({**event, "run_key": run_key, "transport": "agy_acp_stdio"})
        return _sink

    def _build_acp_client(
        self,
        binary: str,
        mcp_profile: str,
        *,
        isolated_app_data: bool = False,
        on_continuation: Optional[ContinuationCallback] = None,
    ) -> AcpClient:
        norm_mcp = "full" if str(mcp_profile or "lean").strip().lower() == "full" else "lean"
        lean_dir, env_overrides = self._lean_gemini_env(norm_mcp, isolated_app_data=isolated_app_data)
        cmd = [binary, "acp"]
        if lean_dir is not None:
            app_data = "antigravity-sidecar" if isolated_app_data else "antigravity-cli"
            cmd.extend(["--gemini-dir", str(lean_dir), "--app-data-dir", app_data])
        else:
            cmd.append("--stdio")
        return AcpClient(
            provider_id="agy_acp",
            command=cmd,
            env=env_overrides or None,
            approval_bridge_enabled=self._approval_bridge_enabled,
            use_live_permissions=True,
            on_continuation=on_continuation,
        )

    def run_acp_turn(
        self,
        prompt: str,
        *,
        run_key: str = "",
        workspace_path: str = "",
        conversation_id: Optional[str] = None,
        strict_resume: bool = False,
        fork_session: bool = False,
        model: Optional[str] = None,
        effort: Optional[str] = None,
        access_mode: str = "read-only",
        timeout: int = 1800,
        idle_timeout: int = 0,
        max_timeout: Optional[int] = None,
        mcp_profile: str = "lean",
        allow_slash_commands: bool = False,
        on_delta: Optional[DeltaCallback] = None,
        on_thinking: Optional[DeltaCallback] = None,
        on_status: Optional[StatusCallback] = None,
        on_session_bound: Optional[Callable[[str, str], None]] = None,
        on_context_delivered: Optional[Callable[[], None]] = None,
        on_permission_request: Optional[Callable[[Dict[str, Any]], Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        """Run an Antigravity turn over native `agy acp` stdio with Zero-MCP lean isolation."""
        turn_locale = current_locale()
        binary = self._agy_bin or find_agy_bin()
        if not binary:
            raise RuntimeError("Antigravity CLI (`agy`) not found on PATH.")
        mode_norm = (access_mode or "read-only").strip().lower()
        policy = self.resolve_access_policy(mode_norm)
        if policy.get("blocked"):
            raise PermissionError(t(policy.get("reason_key") or "policy.unverified_tool_boundary", turn_locale))

        norm_mcp = "full" if str(mcp_profile or "lean").strip().lower() == "full" else "lean"
        clean_key = str(run_key or "").strip() or f"ephemeral:{time.monotonic_ns()}"
        ephemeral = not bool(str(run_key or "").strip())
        cwd = str(Path(workspace_path).resolve()) if workspace_path and Path(workspace_path).is_dir() else None

        evicted: List[AcpClient] = []
        with self._acp_lock:
            # F24: a second concurrent turn on the same seat key would share the client and lose
            # track of the first turn's session (steer/cancel). Reject like `AcpAdapter.run_turn`.
            if not ephemeral and clean_key in self._acp_active_sessions:
                raise RuntimeError(t("provider.turn_already_active", turn_locale, provider="Antigravity"))
            existing = self._acp_clients.get(clean_key) if not ephemeral else None
            if existing is not None and existing[1] != norm_mcp:
                self._acp_clients.pop(clean_key, None)
                evicted.append(existing[0])
                existing = None
            if existing is not None:
                client = existing[0]
                self._acp_clients.move_to_end(clean_key)
            else:
                if not ephemeral and len(self._acp_clients) >= self._max_acp_clients:
                    idle_key = next((k for k in self._acp_clients if k not in self._acp_active_sessions), None)
                    if idle_key is not None:
                        evicted.append(self._acp_clients.pop(idle_key)[0])
                # Only seat-keyed clients outlive the turn, so only they can carry a continuation;
                # an ephemeral client is closed as soon as its turn returns.
                client = self._build_acp_client(
                    binary, norm_mcp, isolated_app_data=False,
                    on_continuation=None if ephemeral else self._continuation_sink(clean_key),
                )
                if not ephemeral:
                    self._acp_clients[clean_key] = (client, norm_mcp)
            with client._state_lock:
                client._startup_cancelled = False
            self._acp_active_sessions[clean_key] = ""
        for old_client in evicted:
            try:
                old_client.close()
            except Exception:
                logger.debug("could not close the replaced AGY ACP client", exc_info=True)

        # Pre-flight connect so older `agy` binaries lacking `acp` fall back cleanly before prompt send.
        try:
            client.connect(access_mode=mode_norm, cwd=cwd, timeout=min(30.0, float(max(5, int(timeout)))))
        except Exception as connect_exc:
            with self._acp_lock:
                self._acp_active_sessions.pop(clean_key, None)
                if not ephemeral and self._acp_clients.get(clean_key, (None, ""))[0] is client:
                    self._acp_clients.pop(clean_key, None)
            was_startup_cancel = bool(getattr(client, "_startup_cancelled", False))
            try:
                client.close()
            except Exception:
                logger.debug("could not close the AGY ACP client after a failed connect", exc_info=True)
            if was_startup_cancel or isinstance(connect_exc, TurnCancelledError):
                raise TurnCancelledError(t("agy.cancelled", turn_locale)) from connect_exc
            if fork_session:
                raise
            # Graceful pre-prompt fallback to legacy stream-json if `agy acp` fails to start.
            if mode_norm in ("turbo", "full-access", "danger-full-access") and not allow_slash_commands:
                return self.run_warm_turn(
                    prompt,
                    session_key=clean_key,
                    run_key=run_key,
                    workspace_path=workspace_path,
                    model=model,
                    effort=effort,
                    access_mode=mode_norm,
                    timeout=timeout,
                    idle_timeout=idle_timeout,
                    max_timeout=max_timeout,
                    conversation_id=conversation_id,
                    fresh_session=(not conversation_id),
                    mcp_profile=norm_mcp,
                    on_delta=on_delta,
                    on_thinking=on_thinking,
                    on_status=on_status,
                    on_session_bound=on_session_bound,
                    on_context_delivered=on_context_delivered,
                )
            return self.run_turn(
                prompt,
                run_key=run_key,
                workspace_path=workspace_path,
                conversation_id=conversation_id,
                model=model,
                effort=effort,
                access_mode=mode_norm,
                timeout=timeout,
                idle_timeout=idle_timeout,
                max_timeout=max_timeout,
                on_delta=on_delta,
                on_thinking=on_thinking,
                on_status=on_status,
                on_session_bound=on_session_bound,
                on_context_delivered=on_context_delivered,
                allow_slash_commands=allow_slash_commands,
                mcp_profile=norm_mcp,
            )

        base_model, norm_effort = split_agy_model_effort(model, effort)

        def _bound(sid: str, _transport: str) -> None:
            if sid:
                with self._acp_lock:
                    if clean_key in self._acp_active_sessions:
                        self._acp_active_sessions[clean_key] = sid
            if on_session_bound is not None:
                on_session_bound(sid, "agy_acp_stdio")

        try:
            res = client.run_turn(
                prompt,
                workspace_path=workspace_path,
                session_id=conversation_id,
                strict_resume=strict_resume,
                fork_session=fork_session,
                model=base_model or model,
                effort=norm_effort or effort,
                access_mode=mode_norm,
                timeout=timeout,
                idle_timeout=idle_timeout,
                max_timeout=max_timeout,
                on_delta=on_delta,
                on_thinking=on_thinking,
                on_status=on_status,
                on_session_bound=_bound,
                on_context_delivered=on_context_delivered,
                on_permission_request=on_permission_request,
            )
            return {
                "transport": "agy_acp_stdio",
                "thread_id": str(res.get("thread_id") or res.get("session_id") or conversation_id or ""),
                "model": str(res.get("model") or base_model or model or ""),
                "effort": norm_effort or str(effort or ""),
                "thinking": str(res.get("thinking") or ""),
                "response": str(res.get("response") or ""),
                "usage": dict(res.get("usage") or {}),
                "tool_calls": list(res.get("tool_calls") or []),
                "plan": res.get("plan"),
                "prompt_delivered": bool(res.get("prompt_delivered", True)),
            }
        finally:
            with self._acp_lock:
                self._acp_active_sessions.pop(clean_key, None)
            if ephemeral:
                try:
                    client.close()
                except Exception:
                    logger.debug("could not close the AGY ACP client", exc_info=True)

    def run_acp_stateless_sidecar(
        self,
        prompt: str,
        *,
        run_key: str = "",
        workspace_path: str = "",
        model: Optional[str] = None,
        effort: Optional[str] = "medium",
        timeout: int = 300,
        idle_timeout: int = 0,
        max_timeout: Optional[int] = None,
        on_delta: Optional[DeltaCallback] = None,
        on_thinking: Optional[DeltaCallback] = None,
        on_status: Optional[StatusCallback] = None,
    ) -> Dict[str, Any]:
        """Run an isolated, Zero-MCP read-only `agy acp` sidecar for non-blocking `/btw` while a seat is busy."""
        binary = self._agy_bin or find_agy_bin()
        if not binary:
            raise RuntimeError("Antigravity CLI (`agy`) not found on PATH.")
        clean_key = str(run_key or "").strip() or f"sidecar:{time.monotonic_ns()}"
        client = self._build_acp_client(binary, "lean", isolated_app_data=True)
        base_model, norm_effort = split_agy_model_effort(model, effort or "medium")
        with self._acp_lock:
            self._acp_sidecar_clients[clean_key] = client
        try:
            res = client.run_turn(
                prompt,
                workspace_path=workspace_path,
                session_id=None,
                model=base_model or model,
                effort=norm_effort or "medium",
                access_mode="read-only",
                timeout=timeout,
                idle_timeout=idle_timeout,
                max_timeout=max_timeout,
                on_delta=on_delta,
                on_thinking=on_thinking,
                on_status=on_status,
            )
            return {
                "transport": "agy_acp_sidecar",
                "thread_id": "",
                "model": str(res.get("model") or base_model or model or ""),
                "effort": norm_effort or "medium",
                "thinking": str(res.get("thinking") or ""),
                "response": str(res.get("response") or ""),
                "usage": dict(res.get("usage") or {}),
                "prompt_delivered": False,
            }
        finally:
            with self._acp_lock:
                self._acp_sidecar_clients.pop(clean_key, None)
            try:
                client.close()
            except Exception:
                logger.debug("could not close the AGY stateless sidecar client", exc_info=True)

    def steer_turn(self, text: str, *, run_key: str = "", session_id: str = "") -> Dict[str, Any]:
        """Mid-turn steering for an active Antigravity ACP turn (`steersWithPrompt`, zero `session/cancel`)."""
        if not self._prefer_acp:
            raise RuntimeError("Antigravity mid-turn steering requires native ACP transport.")
        clean_key = str(run_key or "").strip()
        clean_sid = str(session_id or "").strip()
        client: Optional[AcpClient] = None
        target_sid = ""
        with self._acp_lock:
            if clean_key:
                pair = self._acp_clients.get(clean_key)
                active_sid = self._acp_active_sessions.get(clean_key, "")
                if pair is not None and active_sid:
                    client = pair[0]
                    target_sid = active_sid
            elif clean_sid:
                for k, active_sid in self._acp_active_sessions.items():
                    if active_sid == clean_sid and k in self._acp_clients:
                        client = self._acp_clients[k][0]
                        target_sid = active_sid
                        break
        if client is None or not target_sid or (clean_sid and clean_sid != target_sid):
            raise RuntimeError("No active Antigravity ACP turn matching target to steer.")
        return client.steer_session(target_sid, text)

    def list_agents(self) -> List[Dict[str, Any]]:
        """Discover available Antigravity agents via `agy agents` (P1-C2)."""
        binary = self._agy_bin or find_agy_bin()
        if not binary:
            return []
        proc = run_probe([binary, "agents"], driver=_DRIVER, timeout=8, runner=subprocess.run)
        if proc is None or proc.returncode != 0:
            return []
        agents: List[Dict[str, Any]] = []
        for raw in (proc.stdout or "").splitlines():
            line = raw.strip()
            if not line or line.lower().startswith("available") or line.startswith("-"):
                continue
            if "\t" in line:
                aname, adesc = [p.strip() for p in line.split("\t", 1)]
            else:
                parts = line.split(None, 1)
                aname = parts[0].strip()
                adesc = parts[1].strip() if len(parts) > 1 else "Antigravity agent"
            if aname:
                agents.append({"name": aname, "description": adesc})
        return agents

    def run_cli_internal_command(
        self,
        command: str,
        *,
        workspace_path: str = "",
        conversation_id: Optional[str] = None,
        transport: str = "print",
        timeout: int = 30,
    ) -> Dict[str, Any]:
        """Run CLI-internal AGY commands (`/model`, `/usage`) strictly via single `--print` (P1-C4 / S3)."""
        cmd_norm = str(command or "").strip().lower().lstrip("/")
        if cmd_norm not in ("model", "usage"):
            raise ValueError(f"Unsupported CLI-internal AGY command: {command!r} (expected `model` or `usage`).")
        if transport != "print":
            raise ValueError(
                f"CLI-internal AGY command `/{cmd_norm}` MUST run on single `--print` transport, not {transport!r}."
            )
        binary = self._agy_bin or find_agy_bin()
        if not binary:
            raise RuntimeError("Antigravity CLI (`agy`) not found on PATH.")
        cwd = workspace_path if workspace_path and Path(workspace_path).is_dir() else None
        argv = [binary, "--output-format", "stream-json", "--sandbox", "--settings", json.dumps(build_agy_read_only_settings(), separators=(",", ":"))]
        conversation_id = validate_resume_id(conversation_id, "Antigravity", locale=current_locale()) or None
        if conversation_id:
            argv.extend(["--resume", conversation_id])
        argv.append(f"--print=/{cmd_norm}")
        proc = subprocess.run(
            argv,
            cwd=cwd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=child_seat_env(_DRIVER),
            timeout=max(5, int(timeout)),
        )
        out_text = ""
        for raw in (proc.stdout or "").splitlines():
            ln = raw.strip()
            if not ln.startswith("{"):
                continue
            try:
                obj = json.loads(ln)
            except json.JSONDecodeError:
                if _LOG_LIMITER.allow("AGY internal command emitted a non-JSON line; skipping it"):
                    logger.debug("AGY internal command emitted a non-JSON line; skipping it", exc_info=True)
                continue
            if obj.get("event") == "result" and isinstance(obj.get("result"), dict):
                out_text = str(obj["result"].get("response") or "")
        if not out_text:
            out_text = (proc.stdout or proc.stderr or "").strip()
        if proc.returncode != 0:
            raise TurnExecutionError(f"agy /{cmd_norm} exited {proc.returncode}: {redact_text(proc.stderr or out_text)[:400]}")
        return {"command": cmd_norm, "transport": "agy_cli_internal_print", "response": redact_text(out_text)}

    def reset_warm_session(self, session_key: str) -> None:
        """Terminate and remove cached warm/ACP `agy` subprocesses (e.g. on `/clear` or session reset)."""
        if not session_key:
            return
        with self._acp_lock:
            acp_pair = self._acp_clients.pop(session_key, None)
            self._acp_active_sessions.pop(session_key, None)
        if acp_pair is not None:
            try:
                acp_pair[0].close()
            except Exception:
                logger.debug("could not close the AGY warm ACP client on reset", exc_info=True)
        with self._warm_lock:
            slot = self._warm_procs.pop(session_key, None)
        if slot is not None:
            with slot["lock"]:
                proc = slot.get("proc")
                slot["proc"] = None
                if proc is not None:
                    terminate_tree(proc, grace=0.5, wait=True)
                    for stream in (proc.stdin, proc.stdout, proc.stderr):
                        if stream is not None:
                            try:
                                stream.close()
                            except Exception:
                                logger.debug("could not close an AGY warm session stream on reset", exc_info=True)

    def run_warm_turn(
        self,
        prompt: str,
        *,
        session_key: str,
        workspace_path: str = "",
        model: Optional[str] = None,
        effort: Optional[str] = None,
        access_mode: str = "read-only",
        allow_slash_commands: bool = False,
        timeout: int = 300,
        idle_timeout: Optional[int] = None,
        max_timeout: Optional[int] = None,
        conversation_id: Optional[str] = None,
        fresh_session: bool = False,
        run_key: str = "",
        mcp_profile: str = "lean",
        on_session_bound: Optional[Callable[[str, str], None]] = None,
        on_context_delivered: Optional[Callable[[], None]] = None,
        on_delta: Optional[DeltaCallback] = None,
        on_thinking: Optional[DeltaCallback] = None,
        on_status: Optional[StatusCallback] = None,
    ) -> Dict[str, Any]:
        """Serialize frames on a process bound to one session, workspace, model and policy."""
        binary = self._agy_bin or find_agy_bin()
        if not binary:
            raise RuntimeError("Antigravity CLI unavailable.")
        mode_norm = (access_mode or "read-only").strip().lower()
        policy = self.resolve_access_policy(mode_norm)
        if policy.get("blocked"):
            raise PermissionError(t(policy["reason_key"], current_locale()))
        # Only this unrestricted mode has a verified stream transport contract.
        if mode_norm not in ("turbo", "full-access", "danger-full-access") or allow_slash_commands:
            raise ValueError("Unsupported AGY warm transport policy.")
        conversation_id = validate_resume_id(conversation_id, "Antigravity", locale=current_locale()) or None
        cwd = str(Path(workspace_path).resolve()) if workspace_path and Path(workspace_path).is_dir() else None
        model_id = self.resolve_model_id(model, effort)
        norm_mcp = "full" if str(mcp_profile or "lean").strip().lower() == "full" else "lean"
        identity = (cwd, model_id, effort, mode_norm, norm_mcp)
        with self._warm_lock:
            slot = self._warm_procs.get(session_key)
            if slot is None:
                slot = {"lock": threading.Lock(), "proc": None, "last_used": time.monotonic(), "in_use": 0}
                self._warm_procs[session_key] = slot
            else:
                slot["last_used"] = time.monotonic()
                self._warm_procs.move_to_end(session_key)
            slot["in_use"] = int(slot.get("in_use") or 0) + 1
        self._evict_warm_procs(exclude_key=session_key)
        try:
            return self._run_warm_slot_turn(
                slot,
                binary=binary,
                prompt=prompt,
                cwd=cwd,
                model_id=model_id,
                effort=effort,
                conversation_id=conversation_id,
                fresh_session=fresh_session,
                identity=identity,
                run_key=run_key,
                mcp_profile=norm_mcp,
                timeout=timeout,
                idle_timeout=idle_timeout,
                max_timeout=max_timeout,
                on_delta=on_delta,
                on_thinking=on_thinking,
                on_status=on_status,
                on_session_bound=on_session_bound,
                on_context_delivered=on_context_delivered,
            )
        finally:
            with self._warm_lock:
                slot["in_use"] = max(0, int(slot.get("in_use") or 1) - 1)
                slot["last_used"] = time.monotonic()

    def _run_warm_slot_turn(
        self,
        slot: Dict[str, Any],
        *,
        binary: str,
        prompt: str,
        cwd: Optional[str],
        model_id: str,
        effort: Optional[str],
        conversation_id: Optional[str],
        fresh_session: bool,
        identity: Tuple[Any, ...],
        run_key: str,
        mcp_profile: str,
        timeout: int,
        idle_timeout: Optional[int],
        max_timeout: Optional[int] = None,
        on_delta: Optional[DeltaCallback],
        on_thinking: Optional[DeltaCallback],
        on_status: Optional[StatusCallback],
        on_session_bound: Optional[Callable[[str, str], None]],
        on_context_delivered: Optional[Callable[[], None]],
    ) -> Dict[str, Any]:
        with slot["lock"]:
            def _close_pipes(p: Optional[subprocess.Popen[str]]) -> None:
                if p is None:
                    return
                for stream in (p.stdin, p.stdout, p.stderr):
                    if stream is not None:
                        try:
                            stream.close()
                        except Exception:
                            logger.debug("could not close an AGY warm pipe", exc_info=True)

            proc = slot["proc"]
            expected_cid = str(conversation_id or "")
            if proc is not None and (
                proc.poll() is not None
                or slot.get("identity") != identity
                or (fresh_session and bool(slot.get("cid")))
                or (expected_cid and slot.get("cid", "") != expected_cid)
            ):
                terminate_tree(proc, grace=0.5, wait=True)
                _close_pipes(proc)
                proc = None
                slot["proc"] = None
            if proc is not None:
                # Drain any late frames from a prior turn; if EOF (`None`) was already queued, respawn!
                eof_seen = False
                while True:
                    try:
                        drained = slot["lines"].get_nowait()
                        if drained is None:
                            eof_seen = True
                            break
                    except queue.Empty:
                        break
                if eof_seen or proc.poll() is not None:
                    terminate_tree(proc, grace=0.5, wait=True)
                    _close_pipes(proc)
                    proc = None
                    slot["proc"] = None
            if proc is None:
                cmd = [
                    binary, "--input-format", "stream-json", "--output-format", "stream-json",
                    "--disable-slash-commands", "--mode", "auto", "--dangerously-skip-permissions",
                    "--settings", json.dumps(build_agy_mcp_settings(mcp_profile), separators=(",", ":")),
                ]
                if model_id:
                    cmd.extend(["--model", model_id])
                if effort in _EFFORT_ORDER:
                    cmd.extend(["--effort", effort])
                if conversation_id:
                    cmd.extend(["--resume", conversation_id])
                _, lean_env = self._lean_gemini_env(mcp_profile)
                proc = subprocess.Popen(cmd, cwd=cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        stderr=subprocess.PIPE, encoding="utf-8", errors="replace",
                                        bufsize=1, env=child_seat_env(_DRIVER, overlay=lean_env or None),
                                        **popen_group_kwargs())
                lines = queue.Queue()
                stderr_tail: Deque[str] = collections.deque(maxlen=40)
                def read_lines(stream, dest):
                    try:
                        for line in stream:
                            dest.put(line)
                    finally:
                        try:
                            stream.close()
                        except Exception:
                            logger.debug("could not close the AGY warm stdout stream", exc_info=True)
                        dest.put(None)
                def drain_err(stream, dest):
                    try:
                        for line in stream:
                            dest.append(line)
                    except Exception:
                        logger.debug("AGY warm stderr drain stopped on error", exc_info=True)
                    finally:
                        try:
                            stream.close()
                        except Exception:
                            logger.debug("could not close the AGY warm stderr stream", exc_info=True)
                reader_t = threading.Thread(target=read_lines, args=(proc.stdout, lines), daemon=True)
                reader_t.start()
                threading.Thread(target=drain_err, args=(proc.stderr, stderr_tail), daemon=True).start()
                slot.update(proc=proc, cid=expected_cid, identity=identity, lines=lines, stderr_tail=stderr_tail, max_step_idx=-1, reader=reader_t)
            if run_key:
                with self._procs_lock:
                    self._active_procs[run_key] = proc
                    self._cancelled_keys.discard(run_key)
            chunks: List[str] = []
            stdout_text_steps: Set[int] = set()
            transcript_texts: Dict[int, str] = {}
            thought_parts: List[str] = []
            stdout_think_steps: Set[int] = set()
            transcript_thinking: Dict[int, str] = {}
            pending_deltas: List[str] = []
            pending_thinking: List[str] = []
            last_delta_cb = 0.0
            last_think_cb = 0.0
            last_brain_poll = 0.0
            last_status_text = ""
            rich_status_step = -1
            last_text_step: Optional[int] = None
            delivered_emitted = False
            prior_max_step_idx = int(slot.get("max_step_idx", -1))
            expected_prompt_stripped = redact_text(prompt).strip()
            brain_monitor = _AgyBrainMonitor(
                self._resolve_brain_root(),
                initial_cid=str(slot.get("cid") or expected_cid or ""),
                locale=current_locale(),
            )

            def _build_warm_text() -> str:
                base = "".join(chunks)
                extras: List[str] = []
                for s_idx in sorted(transcript_texts):
                    if s_idx in stdout_text_steps:
                        continue
                    snippet = transcript_texts[s_idx].strip()
                    if snippet and snippet not in base:
                        extras.append(snippet)
                if not extras:
                    return base
                extra_block = "\n\n".join(extras)
                if not base.strip():
                    return extra_block
                sep = "\n" if base.endswith("\n") else "\n\n"
                return f"{base}{sep}{extra_block}"

            def _build_warm_thinking() -> str:
                base = "".join(thought_parts).strip()
                extras: List[str] = []
                for s_idx in sorted(transcript_thinking):
                    if s_idx in stdout_think_steps:
                        continue
                    snippet = transcript_thinking[s_idx].strip()
                    if snippet and snippet not in base:
                        extras.append(snippet)
                if not extras:
                    combined = base
                else:
                    extra_block = "\n\n".join(extras)
                    combined = f"{base}\n\n{extra_block}" if base else extra_block
                return _tail_bound_thinking(combined, 16_000) if combined else ""

            def _emit_warm_status(text: str) -> None:
                nonlocal last_status_text
                if on_status and text and text != last_status_text:
                    last_status_text = text
                    try:
                        on_status(text)
                    except Exception:
                        if _LOG_LIMITER.allow("AGY warm status callback failed"):
                            logger.debug("AGY warm status callback failed", exc_info=True)

            def _poll_warm_brain(force: bool = False) -> None:
                nonlocal last_brain_poll, last_activity_ts, last_delta_cb, last_think_cb, rich_status_step
                cur_cid = str(slot.get("cid") or "").strip()
                if not cur_cid:
                    return
                now_p = time.monotonic()
                if not force and (now_p - last_brain_poll) < 0.5:
                    return
                last_brain_poll = now_p
                poll_res = brain_monitor.poll(cur_cid)
                if poll_res["active"]:
                    last_activity_ts = now_p
                added_text = ""
                for s_idx, txt in poll_res.get("texts") or ():
                    if transcript_texts.get(s_idx) != txt:
                        transcript_texts[s_idx] = txt
                        added_text = txt
                if added_text and on_delta:
                    last_delta_cb = now_p
                    try:
                        on_delta(_build_warm_text(), added_text)
                    except Exception:
                        if _LOG_LIMITER.allow("AGY warm on_delta callback failed"):
                            logger.debug("AGY warm on_delta callback failed", exc_info=True)
                added_think = ""
                for s_idx, th_txt in poll_res.get("thinking") or ():
                    if transcript_thinking.get(s_idx) != th_txt:
                        transcript_thinking[s_idx] = th_txt
                        added_think = th_txt
                if added_think and on_thinking:
                    last_think_cb = now_p
                    try:
                        on_thinking(_build_warm_thinking(), added_think)
                    except Exception:
                        if _LOG_LIMITER.allow("AGY warm on_thinking callback failed"):
                            logger.debug("AGY warm on_thinking callback failed", exc_info=True)
                if poll_res.get("truncated"):
                    rich_status_step = -1
                if poll_res.get("status"):
                    p_step = int(poll_res.get("status_step", -1))
                    if p_step >= 0 and poll_res.get("status_is_tool"):
                        rich_status_step = max(rich_status_step, p_step)
                    _emit_warm_status(poll_res["status"])

            def _flush_pending_deltas() -> None:
                nonlocal last_delta_cb
                if on_delta and pending_deltas:
                    joined_delta = "".join(pending_deltas)
                    pending_deltas.clear()
                    last_delta_cb = time.monotonic()
                    on_delta(_build_warm_text(), joined_delta)

            def _flush_pending_thinking() -> None:
                nonlocal last_think_cb
                if on_thinking and pending_thinking:
                    joined_th = "".join(pending_thinking)
                    pending_thinking.clear()
                    last_think_cb = time.monotonic()
                    try:
                        on_thinking(_build_warm_thinking(), joined_th)
                    except Exception:
                        if _LOG_LIMITER.allow("AGY pending thinking flush callback failed"):
                            logger.debug("AGY pending thinking flush callback failed", exc_info=True)

            turn_locale = current_locale()
            pd = ProgressDeadline(timeout, idle_timeout, max_timeout)
            bound = False
            try:
                frame = {"event": "user", "message": {"role": "user", "content": redact_text(prompt)}}
                proc.stdin.write(json.dumps(frame, ensure_ascii=False) + "\n")
                proc.stdin.flush()
                last_activity_ts = time.monotonic()
                while True:
                    with self._procs_lock:
                        cancelled_now = bool(run_key and run_key in self._cancelled_keys)
                    if cancelled_now:
                        live_txt = _build_warm_text()
                        partial_clean = truncate_text(redact_text(live_txt), 120_000) if live_txt else ""
                        partial_th = _build_warm_thinking()
                        raise TurnCancelledError("AGY warm turn stopped", partial_text=partial_clean,
                                                 partial_thinking=partial_th, thread_id=slot["cid"])
                    now_ts = time.monotonic()
                    if now_ts >= pd.soft_deadline - 2.0:
                        _poll_warm_brain(force=True)
                        now_ts = time.monotonic()
                    has_active_work = brain_monitor.has_running_work
                    t_kind, t_lim, ext_info = pd.check(now_ts, last_activity_ts, active_work=has_active_work)
                    if ext_info is not None:
                        _emit_warm_status(ProgressDeadline.format_extension("agy", ext_info))
                    if t_kind:
                        live_txt = _build_warm_text()
                        partial_clean = truncate_text(redact_text(live_txt), 120_000) if live_txt else ""
                        partial_th = _build_warm_thinking()
                        msg_key = "agy.timeout_total" if t_kind == "total" else "agy.timeout_idle"
                        msg_kw = {"timeout": t_lim} if t_kind == "total" else {"idle": t_lim}
                        raise TurnTimeoutError(
                            t(msg_key, turn_locale, **msg_kw),
                            partial_text=partial_clean,
                            partial_thinking=partial_th,
                            thread_id=slot["cid"],
                            outcome_unknown=True,
                        )
                    remaining = pd.remaining(now_ts, last_activity_ts, active_work=has_active_work)
                    try:
                        raw = slot["lines"].get(timeout=max(0.05, min(remaining, 0.2 if (pending_deltas or pending_thinking) else 0.5)))
                    except queue.Empty:
                        # Trailing-delta flush: if stream pauses (e.g. during tool execution), deliver buffered tokens.
                        now_q = time.monotonic()
                        if pending_deltas and (now_q - last_delta_cb) >= 0.15:
                            _flush_pending_deltas()
                        if pending_thinking and (now_q - last_think_cb) >= 0.2:
                            _flush_pending_thinking()
                        _poll_warm_brain()
                        reader_t = slot.get("reader")
                        if proc.poll() is not None and (reader_t is None or not reader_t.is_alive()) and slot["lines"].empty():
                            raw = None
                        else:
                            continue
                    last_activity_ts = time.monotonic()
                    if raw is None:
                        _flush_pending_deltas()
                        _flush_pending_thinking()
                        _poll_warm_brain(force=True)
                        with self._procs_lock:
                            cancelled = run_key and run_key in self._cancelled_keys
                        live_txt = _build_warm_text()
                        partial_clean = truncate_text(redact_text(live_txt), 120_000) if live_txt else ""
                        partial_th = _build_warm_thinking()
                        if cancelled:
                            raise TurnCancelledError("AGY warm turn stopped", partial_text=partial_clean,
                                                     partial_thinking=partial_th, thread_id=slot["cid"])
                        err_diag = redact_text("".join(slot.get("stderr_tail") or ()))[-600:]
                        if conversation_id and not bound and is_session_not_found_error(err_diag, expected_session_id=conversation_id):
                            raise SessionResumeError(t("error.session_not_found", turn_locale, provider="Antigravity", id=conversation_id, detail=err_diag))
                        raise TurnExecutionError("AGY warm stream ended before result", partial_text=partial_clean,
                                                 partial_thinking=partial_th, thread_id=slot["cid"], outcome_unknown=True)
                    try:
                        event = json.loads(raw)
                    except ValueError:
                        if _LOG_LIMITER.allow("AGY warm slot emitted a non-JSON event; skipping it"):
                            logger.debug("AGY warm slot emitted a non-JSON event; skipping it", exc_info=True)
                        continue
                    if not isinstance(event, dict):
                        continue
                    ev_type = str(event.get("event") or "")
                    result = event.get("result") if isinstance(event.get("result"), dict) else {}
                    if ev_type != "step_update":
                        cid = str(event.get("conversation_id") or result.get("conversation_id") or "").strip()
                        if cid and slot["cid"] and cid != slot["cid"]:
                            raise TurnExecutionError("AGY warm session changed identity", outcome_unknown=True)
                        if cid and not bound:
                            slot["cid"] = cid
                            if on_session_bound:
                                on_session_bound(cid, "agy_warm_stream_json")
                            bound = True
                    if ev_type == "step_update":
                        su = event.get("step_update") if isinstance(event.get("step_update"), dict) else {}
                        su_cid = str(su.get("conversation_id") or event.get("conversation_id") or "").strip()
                        if su_cid and not slot["cid"]:
                            slot["cid"] = su_cid
                            if on_session_bound:
                                on_session_bound(su_cid, "agy_warm_stream_json")
                            bound = True
                        elif su_cid and slot["cid"] and su_cid == slot["cid"] and not bound:
                            if on_session_bound:
                                on_session_bound(su_cid, "agy_warm_stream_json")
                            bound = True
                        # Subagents emit step_updates with their own conversation_id: ignore cleanly.
                        same_conv = (not su_cid) or (not slot["cid"]) or (su_cid == slot["cid"])
                        if not same_conv:
                            continue
                        step_idx = su.get("step_index")
                        is_stale_step = isinstance(step_idx, int) and prior_max_step_idx >= 0 and step_idx <= prior_max_step_idx
                        if isinstance(step_idx, int) and step_idx > int(slot.get("max_step_idx", -1)):
                            slot["max_step_idx"] = step_idx
                        step_type = str(su.get("step_type") or "").strip()
                        step_type_low = step_type.lower()
                        step_state_up = str(su.get("state") or "").strip().upper()
                        if (
                            not delivered_emitted
                            and not is_stale_step
                            and step_type_low == "user_input"
                            and step_state_up not in ("ERROR", "FAILED", "CANCELLED")
                        ):
                            ev_text = str(su.get("text") or su.get("content") or "").strip()
                            if not ev_text or not expected_prompt_stripped or ev_text == expected_prompt_stripped:
                                delivered_emitted = True
                                if on_context_delivered:
                                    on_context_delivered()
                        delta = su.get("text_delta")
                        if isinstance(delta, str) and delta:
                            if isinstance(step_idx, int) and last_text_step is not None and step_idx != last_text_step and chunks:
                                tail = "".join(chunks[-3:])
                                if not tail.endswith("\n\n"):
                                    sep = "\n" if tail.endswith("\n") else "\n\n"
                                    chunks.append(sep)
                                    if on_delta:
                                        pending_deltas.append(sep)
                            if isinstance(step_idx, int):
                                last_text_step = step_idx
                                stdout_text_steps.add(step_idx)
                            chunks.append(delta)
                            if on_delta:
                                pending_deltas.append(delta)
                        thoughts, status_msg = _extract_step_thinking_and_status(su)
                        for th in thoughts:
                            if isinstance(step_idx, int):
                                stdout_think_steps.add(step_idx)
                            thought_parts.append(th)
                            if on_thinking:
                                pending_thinking.append(th)
                        _poll_warm_brain()
                        if status_msg and not (isinstance(step_idx, int) and step_idx <= rich_status_step):
                            _emit_warm_status(status_msg)
                    now_ev = time.monotonic()
                    if pending_deltas and (now_ev - last_delta_cb) >= 0.15:
                        _flush_pending_deltas()
                    if pending_thinking and (now_ev - last_think_cb) >= 0.2:
                        _flush_pending_thinking()
                    if ev_type != "result":
                        continue
                    _flush_pending_deltas()
                    _flush_pending_thinking()
                    _poll_warm_brain(force=True)
                    live_warm_text = _build_warm_text().strip()
                    response = str(result.get("response") or live_warm_text)
                    redacted_thinking = _build_warm_thinking()
                    if (result.get("error") or result.get("is_error") or
                        str(result.get("status") or "").upper() in ("ERROR", "FAILED", "CANCELLED", "INTERRUPTED")):
                        err_msg = redact_text(str(result.get("error") or "AGY warm turn failed"))
                        if conversation_id and not chunks and is_session_not_found_error(err_msg, expected_session_id=conversation_id):
                            raise SessionResumeError(t("error.session_not_found", turn_locale, provider="Antigravity", id=conversation_id, detail=err_msg))
                        raise TurnExecutionError(err_msg,
                                                 partial_text=truncate_text(redact_text(response), 120_000) if response else "",
                                                 partial_thinking=redacted_thinking,
                                                 thread_id=slot["cid"])
                    if not delivered_emitted and on_context_delivered:
                        delivered_emitted = True
                        on_context_delivered()
                    slot["last_used"] = time.monotonic()
                    return {"transport": "agy_warm_stream_json", "thread_id": slot["cid"], "model": model_id,
                            "effort": effort or "", "thinking": redacted_thinking,
                            "response": truncate_text(redact_text(response), 120_000), "usage": result.get("usage") or {}}
            except BaseException:
                # A late result from an interrupted request must never acknowledge the next frame.
                terminate_tree(proc, grace=0.5, wait=True)
                _close_pipes(proc)
                slot["proc"] = None
                raise
            finally:
                if run_key:
                    with self._procs_lock:
                        if self._active_procs.get(run_key) is proc:
                            self._active_procs.pop(run_key, None)
                        self._cancelled_keys.discard(run_key)

    def _resolve_brain_root(self) -> Path:
        return self._brain_root if self._brain_root is not None else default_agy_brain_root()

    def is_available(self) -> bool:
        return bool(self._agy_bin or find_agy_bin())

    def resolve_access_policy(self, access_mode: str) -> Dict[str, Any]:
        return resolve_agy_access_policy(access_mode, approval_bridge_enabled=self._approval_bridge_enabled)

    def health(self) -> Dict[str, Any]:
        binary = self._agy_bin or find_agy_bin()
        return {"available": bool(binary), "binary": binary}

    _MODELS_TTL_OK = 300.0
    _MODELS_TTL_FALLBACK = 30.0

    def _cache_fresh_locked(self) -> bool:
        if self._models_cache is None:
            return False
        ttl = self._MODELS_TTL_OK if self._models_cache_ok else self._MODELS_TTL_FALLBACK
        return time.monotonic() - self._models_cache[0] < ttl

    def _fetch_models(self) -> List[Dict[str, Any]]:
        binary = self._agy_bin or find_agy_bin()
        parsed: List[Dict[str, Any]] = []
        if binary:
            proc = run_probe([binary, "models"], driver=_DRIVER, timeout=12, runner=subprocess.run)
            if proc is not None:
                parsed = parse_agy_models_output(proc.stdout or "")
        result = parsed or list(_FALLBACK_MODELS)
        with self._cache_lock:
            self._models_cache = (time.monotonic(), result)
            self._models_cache_ok = bool(parsed)
        return result

    def _refresh_models_background(self) -> None:
        try:
            with self._models_fetch_lock:
                self._fetch_models()
        finally:
            with self._cache_lock:
                self._models_refreshing = False

    def list_models(self, *, force_refresh: bool = False, allow_stale: bool = False) -> List[Dict[str, Any]]:
        with self._cache_lock:
            if not force_refresh and self._models_cache is not None:
                if self._cache_fresh_locked():
                    return self._models_cache[1]
                if allow_stale:
                    # Never block a chat turn on `agy models`: serve stale, refresh in background.
                    if not self._models_refreshing:
                        self._models_refreshing = True
                        threading.Thread(target=self._refresh_models_background, daemon=True).start()
                    return self._models_cache[1]
        started = time.monotonic()
        with self._models_fetch_lock:  # single-flight: concurrent callers share one subprocess
            with self._cache_lock:
                if self._models_cache is not None and self._models_cache[0] >= started:
                    return self._models_cache[1]
                if not force_refresh and self._cache_fresh_locked():
                    return self._models_cache[1]  # type: ignore[index]
            return self._fetch_models()

    def resolve_model_id(self, model: Optional[str], effort: Optional[str]) -> str:
        raw_model = (model or "").strip()
        clean_effort = (effort or "").strip().lower()
        catalog = self.list_models(allow_stale=True)
        if not raw_model:
            if catalog:
                raw_model = catalog[0]["id"]
            else:
                return "gemini-4-neon-high"

        for entry in catalog:
            if entry["id"] == raw_model:
                emap = entry.get("effortModelMap") or {}
                if clean_effort and clean_effort in emap:
                    return str(emap[clean_effort])
                default_eff = str(entry.get("defaultEffort") or "")
                if default_eff in emap:
                    return str(emap[default_eff])
                if "default" in emap:
                    return str(emap["default"])
                if emap:
                    return str(next(iter(emap.values())))
                return raw_model
        return raw_model

    def cancel(self, key: str) -> bool:
        outcomes: List[bool] = []
        if key:
            acp_matches: List[Tuple[AcpClient, str]] = []
            sidecar_matches: List[AcpClient] = []
            with self._acp_lock:
                for k, sid in list(self._acp_active_sessions.items()):
                    if k in self._acp_clients and (k == key or k.startswith(key + ":")):
                        acp_matches.append((self._acp_clients[k][0], sid))
                for k, client in list(self._acp_sidecar_clients.items()):
                    if k == key or k.startswith(key + ":"):
                        sidecar_matches.append(client)
            for client, sid in acp_matches:
                try:
                    outcomes.append(client.cancel_session(sid) if sid else client.abort_connect())
                except Exception:
                    logger.debug("AGY cancel of a live ACP session failed", exc_info=True)
            for client in sidecar_matches:
                try:
                    outcomes.append(client.abort_connect())
                except Exception:
                    logger.debug("AGY abort of a connecting ACP client failed", exc_info=True)
        with self._procs_lock:
            proc = self._active_procs.get(key)
            if proc is not None and proc.poll() is None:
                self._cancelled_keys.add(key)
            else:
                proc = None
        if proc is not None:
            outcomes.append(terminate_tree(proc, grace=1.5))
        return any(outcomes)

    def close(self) -> None:
        """Terminate every in-flight `agy` process tree and ACP client (server shutdown)."""
        with self._acp_lock:
            self._acp_active_sessions.clear()
            acp_clients = [pair[0] for pair in self._acp_clients.values()]
            self._acp_clients.clear()
            sidecars = list(self._acp_sidecar_clients.values())
            self._acp_sidecar_clients.clear()
        for client in (*acp_clients, *sidecars):
            try:
                client.close()
            except Exception:
                logger.debug("could not close an AGY ACP client during close", exc_info=True)
        with self._procs_lock:
            procs = list(self._active_procs.items())
            for key, _proc in procs:
                self._cancelled_keys.add(key)
        # Synchronous escalation: a daemon reaper thread would die with the interpreter at shutdown.
        for _key, proc in procs:
            terminate_tree(proc, grace=1.5, wait=True)
        with self._warm_lock:
            warm_slots = list(self._warm_procs.values())
            self._warm_procs.clear()
        for slot in warm_slots:
            try:
                terminate_tree(slot["proc"], grace=1.0, wait=True)
            except Exception:
                logger.debug("AGY warm slot termination failed during close", exc_info=True)

    def run_turn(
        self,
        prompt: str,
        *,
        run_key: str = "",
        workspace_path: str = "",
        conversation_id: Optional[str] = None,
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
        allow_slash_commands: bool = False,
        agent: str = "",
        mcp_profile: str = "lean",
    ) -> Dict[str, Any]:
        turn_locale = current_locale()
        binary = self._agy_bin or find_agy_bin()
        if not binary:
            raise RuntimeError("Antigravity CLI (`agy`) not found on PATH.")

        mode_norm = (access_mode or "read-only").strip().lower()
        policy = self.resolve_access_policy(mode_norm)
        if policy.get("blocked"):
            raise PermissionError(t(policy.get("reason_key") or "policy.unverified_tool_boundary", turn_locale))

        # A one-shot command may append to the same conversation outside the
        # warm process. Its next follow-up must reload that updated conversation.
        if run_key:
            with self._warm_lock:
                warm = self._warm_procs.pop(run_key, None)
            if warm:
                with warm["lock"]:
                    proc = warm.get("proc")
                    warm["proc"] = None
                    if proc is not None:
                        terminate_tree(proc, grace=0.5, wait=True)
                        for stream in (proc.stdin, proc.stdout, proc.stderr):
                            if stream is not None:
                                try:
                                    stream.close()
                                except Exception:
                                    logger.debug("could not close an AGY process stream", exc_info=True)

        conversation_id = validate_resume_id(conversation_id, "Antigravity", locale=turn_locale) or None
        clean_prompt = redact_text(prompt)
        # F07: the one-shot transport passes the prompt on argv (`--print=`). Linux caps a single
        # argument at 128 KiB (E2BIG) and argv is visible to local users via `ps`; refuse oversized
        # prompts before spawning instead of failing opaquely (warm/ACP seats use stdin).
        prompt_bytes = len(clean_prompt.encode("utf-8", "replace"))
        if prompt_bytes > _AGY_ARGV_PROMPT_LIMIT_BYTES:
            raise TurnExecutionError(
                t("agy.prompt_too_large", turn_locale,
                  size=(prompt_bytes + 1023) // 1024, limit=_AGY_ARGV_PROMPT_LIMIT_BYTES // 1024),
                thread_id=str(conversation_id or ""),
                outcome_unknown=False,
            )
        resolved_model = self.resolve_model_id(model, effort)
        clean_effort = (effort or "").strip().lower()
        if clean_effort not in _EFFORT_ORDER:
            clean_effort = ""

        cwd = workspace_path if workspace_path and Path(workspace_path).is_dir() else None
        eff_timeout = max(1, int(timeout))
        eff_idle = 0 if (idle_timeout is not None and int(idle_timeout) <= 0) else max(1, min(int(idle_timeout), eff_timeout))

        def _invoke(resume_id: Optional[str]) -> Dict[str, Any]:
            cmd = [binary, "--output-format", "stream-json"]
            clean_agent = str(agent or "").strip()
            if clean_agent:
                cmd.extend(["--agent", validate_cli_token(clean_agent, "agent")])
            if resolved_model:
                cmd.extend(["--model", resolved_model])
            if clean_effort:
                cmd.extend(["--effort", clean_effort])
            if resume_id:
                cmd.extend(["--resume", resume_id])

            if mode_norm == "read-only":
                # I11 / P0-A3 / D3: Enforce read-only via session-only `--settings` deny rules
                # (`Deny > Ask > Allow` across Global/Project/Shared scopes and modes) + `--sandbox`,
                # without `--mode plan` (which warns and has no effect under `--disable-slash-commands`).
                cmd.extend([
                    "--sandbox",
                    "--settings",
                    json.dumps(build_agy_read_only_settings(), separators=(",", ":")),
                ])
            elif mode_norm in ("turbo", "full-access", "danger-full-access"):
                cmd.extend([
                    "--mode", "auto", "--dangerously-skip-permissions",
                    "--settings", json.dumps(build_agy_mcp_settings(mcp_profile), separators=(",", ":")),
                ])
            else:
                raise PermissionError(t("policy.unverified_tool_boundary", turn_locale))

            # I8 / D4: Disable AGY's unanchored slash-command body scanner unless an explicitly
            # authorized native AGY slash command is being executed without raw peer history.
            if not allow_slash_commands:
                cmd.append("--disable-slash-commands")

            cmd.append(f"--print={clean_prompt}")

            brain_monitor = _AgyBrainMonitor(self._resolve_brain_root(), initial_cid=resume_id or "", locale=turn_locale)

            _, lean_env = self._lean_gemini_env(mcp_profile)
            proc = subprocess.Popen(
                cmd,
                cwd=cwd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                env=child_seat_env(_DRIVER, overlay=lean_env or None),
                **popen_group_kwargs(),
            )
            if run_key:
                with self._procs_lock:
                    self._cancelled_keys.discard(run_key)
                    self._active_procs[run_key] = proc

            state_lock = threading.Lock()
            text_parts: List[str] = []
            stdout_text_steps: Set[int] = set()
            transcript_texts: Dict[int, str] = {}
            thought_parts: List[str] = []
            stdout_think_steps: Set[int] = set()
            transcript_thinking: Dict[int, str] = {}
            rich_status_step = [-1]
            last_text_step: Optional[int] = None
            final_text = ""
            result_error = ""
            result_status = ""
            detected_cid_box = [resume_id or ""]
            bound_emitted = [""]

            def _maybe_bind_session(cid_val: str) -> None:
                clean_cid = str(cid_val or "").strip()
                if not clean_cid:
                    return
                should_emit = False
                with state_lock:
                    detected_cid_box[0] = clean_cid
                    if bound_emitted[0] != clean_cid:
                        bound_emitted[0] = clean_cid
                        should_emit = True
                if should_emit and on_session_bound is not None:
                    on_session_bound(clean_cid, "agy_stream_json")
            detected_model = resolved_model
            usage: Dict[str, Any] = {}
            last_delta_cb = [0.0]
            last_think_cb = [0.0]
            last_status_text = [""]
            start_ts = time.monotonic()
            pd = ProgressDeadline(eff_timeout, eff_idle, max_timeout, now=start_ts)
            last_activity = [start_ts]
            timeout_reason = [""]
            stop_watchdog = threading.Event()

            stderr_chunks: Deque[str] = collections.deque(maxlen=80)

            def _build_live_text_locked() -> str:
                base = "".join(text_parts)
                extras: List[str] = []
                for step_idx in sorted(transcript_texts):
                    if step_idx in stdout_text_steps:
                        continue
                    snippet = transcript_texts[step_idx].strip()
                    if snippet and snippet not in base:
                        extras.append(snippet)
                if not extras:
                    return base
                extra_block = "\n\n".join(extras)
                if not base.strip():
                    return extra_block
                sep = "\n" if base.endswith("\n") else "\n\n"
                return f"{base}{sep}{extra_block}"

            def _snapshot_thinking_locked() -> Tuple[str, List[str]]:
                """Fast in-lock snapshot (bounded in memory) so redaction & formatting happen lock-free."""
                if len(thought_parts) > 128:
                    joined = "".join(thought_parts)
                    if len(joined) > 32_000:
                        thought_parts[:] = [joined[-32_000:]]
                    else:
                        thought_parts[:] = [joined]
                base = "".join(thought_parts).strip()
                extras = [
                    transcript_thinking[step_idx].strip()
                    for step_idx in sorted(transcript_thinking)
                    if step_idx not in stdout_think_steps and transcript_thinking[step_idx].strip()
                ]
                return base, extras

            def _format_thinking_snapshot(base: str, extras: List[str]) -> str:
                red_base = redact_text(base).strip() if base else ""
                dedup_extras = [s for s in extras if s not in red_base]
                if not dedup_extras:
                    combined = red_base
                else:
                    extra_block = "\n\n".join(dedup_extras)
                    combined = f"{red_base}\n\n{extra_block}" if red_base else extra_block
                return _tail_bound_thinking(combined, 16_000) if combined else ""

            def _emit_status(text: str) -> None:
                if on_status is None or not text:
                    return
                with state_lock:
                    if text == last_status_text[0]:
                        return
                    last_status_text[0] = text
                try:
                    on_status(text)
                except Exception:
                    if _LOG_LIMITER.allow("AGY status callback failed"):
                        logger.debug("AGY status callback failed", exc_info=True)

            def _drain_stderr() -> None:
                if proc.stderr is None:
                    return
                try:
                    for ln in proc.stderr:
                        with state_lock:
                            last_activity[0] = time.monotonic()
                        stderr_chunks.append(ln)
                except Exception:
                    logger.debug("AGY stderr drain stopped on error", exc_info=True)

            def _watchdog() -> None:
                while not stop_watchdog.wait(0.5):
                    if proc.poll() is not None:
                        return
                    now = time.monotonic()
                    with state_lock:
                        cur_cid = detected_cid_box[0]
                    poll_res = brain_monitor.poll(cur_cid)
                    live_delta_payload: Optional[Tuple[str, str]] = None
                    live_think_snap: Optional[Tuple[str, List[str], str]] = None
                    status_to_emit = ""
                    with state_lock:
                        if poll_res["active"]:
                            last_activity[0] = now
                        if poll_res.get("truncated"):
                            rich_status_step[0] = -1
                        if poll_res["texts"]:
                            added_chunk = ""
                            for s_idx, txt in poll_res["texts"]:
                                if transcript_texts.get(s_idx) != txt:
                                    transcript_texts[s_idx] = txt
                                    added_chunk = txt
                            if added_chunk and on_delta is not None:
                                last_delta_cb[0] = now
                                live_delta_payload = (_build_live_text_locked(), added_chunk)
                        if poll_res.get("thinking"):
                            added_think = ""
                            for s_idx, th_txt in poll_res["thinking"]:
                                if transcript_thinking.get(s_idx) != th_txt:
                                    transcript_thinking[s_idx] = th_txt
                                    added_think = th_txt
                            if added_think and on_thinking is not None:
                                last_think_cb[0] = now
                                b_th, ex_th = _snapshot_thinking_locked()
                                live_think_snap = (b_th, ex_th, added_think)
                        if poll_res["status"]:
                            p_step = int(poll_res.get("status_step", -1))
                            if p_step >= 0 and poll_res.get("status_is_tool"):
                                rich_status_step[0] = max(rich_status_step[0], p_step)
                            status_to_emit = poll_res["status"]

                    if live_delta_payload is not None and on_delta is not None:
                        try:
                            on_delta(live_delta_payload[0], live_delta_payload[1])
                        except Exception:
                            if _LOG_LIMITER.allow("AGY watchdog live on_delta callback failed"):
                                logger.debug("AGY watchdog live on_delta callback failed", exc_info=True)
                    if live_think_snap is not None and on_thinking is not None:
                        formatted_think = _format_thinking_snapshot(live_think_snap[0], live_think_snap[1])
                        if formatted_think:
                            try:
                                on_thinking(formatted_think, live_think_snap[2])
                            except Exception:
                                if _LOG_LIMITER.allow("AGY watchdog live on_thinking callback failed"):
                                    logger.debug("AGY watchdog live on_thinking callback failed", exc_info=True)
                    if status_to_emit:
                        _emit_status(status_to_emit)

                    with state_lock:
                        last_act_snap = last_activity[0]
                    t_kind, t_lim, ext_info = pd.check(
                        now,
                        last_act_snap,
                        active_work=bool(poll_res.get("active") or poll_res.get("has_running_tasks")),
                    )
                    if ext_info is not None:
                        _emit_status(ProgressDeadline.format_extension("agy", ext_info))
                    if t_kind == "total":
                        timeout_reason[0] = t("agy.timeout_total", turn_locale, timeout=t_lim)
                        terminate_tree(proc)
                        return
                    if t_kind == "idle":
                        timeout_reason[0] = t("agy.timeout_idle", turn_locale, idle=t_lim)
                        terminate_tree(proc)
                        return

            err_thread = threading.Thread(target=_drain_stderr, daemon=True)
            err_thread.start()
            wd_thread = threading.Thread(target=_watchdog, daemon=True, name="concile-agy-watchdog")
            wd_thread.start()

            execution_started = False
            delivered_emitted = False
            prior_max_step_idx = brain_monitor.prior_max_step_index()
            expected_prompt_stripped = clean_prompt.strip()
            try:
                assert proc.stdout is not None
                for raw_line in proc.stdout:
                    now_out = time.monotonic()
                    with state_lock:
                        last_activity[0] = now_out
                    if timeout_reason[0]:
                        break
                    line = raw_line.strip()
                    if not line or not line.startswith("{"):
                        continue
                    try:
                        obj = json.loads(line)
                    except json.JSONDecodeError:
                        if _LOG_LIMITER.allow("AGY emitted a non-JSON line; skipping it"):
                            logger.debug("AGY emitted a non-JSON line; skipping it", exc_info=True)
                        continue
                    if not isinstance(obj, dict):
                        continue

                    ev_type = str(obj.get("event") or "")
                    if ev_type != "step_update" and obj.get("conversation_id"):
                        _maybe_bind_session(str(obj["conversation_id"]))

                    if ev_type == "init":
                        init_info = obj.get("init") if isinstance(obj.get("init"), dict) else {}
                        if init_info.get("model"):
                            detected_model = str(init_info["model"])
                    elif ev_type == "step_update":
                        su = obj.get("step_update") if isinstance(obj.get("step_update"), dict) else {}
                        su_cid = str(su.get("conversation_id") or obj.get("conversation_id") or "").strip()
                        with state_lock:
                            cur_active_cid = detected_cid_box[0]
                        if su_cid and not cur_active_cid:
                            _maybe_bind_session(su_cid)
                            cur_active_cid = su_cid
                        same_conv = (not su_cid) or (not cur_active_cid) or (su_cid == cur_active_cid)
                        step_type = str(su.get("step_type") or "").strip()
                        step_type_low = step_type.lower()
                        step_state_up = str(su.get("state") or "").strip().upper()
                        step_idx = su.get("step_index")
                        is_stale_step = isinstance(step_idx, int) and prior_max_step_idx >= 0 and step_idx <= prior_max_step_idx
                        if same_conv and not is_stale_step:
                            execution_started = True
                        # I7: Confirm prompt delivery ONLY on a correlated `user_input` step for THIS dispatch!
                        # Stray background/tool/agent/stale/subagent `step_update`s MUST NOT confirm delivery.
                        if (
                            not delivered_emitted
                            and same_conv
                            and not is_stale_step
                            and step_type_low == "user_input"
                            and step_state_up not in ("ERROR", "FAILED", "CANCELLED")
                        ):
                            prompt_match_ok = True
                            ev_text = str(su.get("text") or su.get("content") or "").strip()
                            if ev_text and expected_prompt_stripped and ev_text != expected_prompt_stripped:
                                prompt_match_ok = False
                            if prompt_match_ok and isinstance(step_idx, int) and cur_active_cid:
                                tp_text = brain_monitor.read_user_input_content(cur_active_cid, step_idx)
                                if tp_text is not None and tp_text.strip() and expected_prompt_stripped:
                                    if tp_text.strip() != expected_prompt_stripped:
                                        prompt_match_ok = False
                            if prompt_match_ok:
                                delivered_emitted = True
                                if on_context_delivered is not None:
                                    on_context_delivered()
                        if not same_conv:
                            continue
                        td = su.get("text_delta")
                        if isinstance(td, str) and td:
                            cur_step = su.get("step_index")
                            delta_to_emit: Optional[str] = None
                            with state_lock:
                                if isinstance(cur_step, int) and last_text_step is not None and cur_step != last_text_step and text_parts:
                                    tail = "".join(text_parts[-3:])
                                    if not tail.endswith("\n\n"):
                                        text_parts.append("\n" if tail.endswith("\n") else "\n\n")
                                if isinstance(cur_step, int):
                                    last_text_step = cur_step
                                    stdout_text_steps.add(cur_step)
                                text_parts.append(td)
                                now = time.monotonic()
                                if on_delta is not None and (now - last_delta_cb[0] >= 0.15):
                                    last_delta_cb[0] = now
                                    delta_to_emit = _build_live_text_locked()
                            if delta_to_emit is not None and on_delta is not None:
                                try:
                                    on_delta(delta_to_emit, td)
                                except Exception:
                                    if _LOG_LIMITER.allow("AGY on_delta callback failed"):
                                        logger.debug("AGY on_delta callback failed", exc_info=True)
                        thoughts, status_msg = _extract_step_thinking_and_status(su)
                        for th in thoughts:
                            think_snap: Optional[Tuple[str, List[str]]] = None
                            with state_lock:
                                if isinstance(step_idx, int):
                                    stdout_think_steps.add(step_idx)
                                thought_parts.append(th)
                                now = time.monotonic()
                                if on_thinking is not None and (now - last_think_cb[0] >= 0.2):
                                    last_think_cb[0] = now
                                    think_snap = _snapshot_thinking_locked()
                            if think_snap is not None and on_thinking is not None:
                                formatted_th = _format_thinking_snapshot(think_snap[0], think_snap[1])
                                if formatted_th:
                                    try:
                                        on_thinking(formatted_th, th)
                                    except Exception:
                                        if _LOG_LIMITER.allow("AGY on_thinking callback failed"):
                                            logger.debug("AGY on_thinking callback failed", exc_info=True)
                        if status_msg:
                            with state_lock:
                                superseded = isinstance(step_idx, int) and step_idx <= rich_status_step[0]
                            if not superseded:
                                _emit_status(status_msg)
                    elif ev_type == "result":
                        res_obj = obj.get("result") if isinstance(obj.get("result"), dict) else {}
                        if res_obj.get("conversation_id"):
                            with state_lock:
                                detected_cid_box[0] = str(res_obj["conversation_id"])
                        raw_status = str(res_obj.get("status") or "").strip().upper()
                        if raw_status:
                            result_status = raw_status
                        if res_obj.get("is_error") or res_obj.get("error") or raw_status in ("ERROR", "FAILED", "CANCELLED", "INTERRUPTED"):
                            err_detail = res_obj.get("error") or res_obj.get("message") or raw_status or "Antigravity error"
                            result_error = str(err_detail)
                        if isinstance(res_obj.get("response"), str) and res_obj["response"].strip():
                            final_text = res_obj["response"].strip()
                        if isinstance(res_obj.get("usage"), dict):
                            usage = res_obj["usage"]

                reap_after_stream(proc, timeout=10)
            finally:
                stop_watchdog.set()
                # Exceptions while streaming must never leave an orphaned `agy` tree behind; this
                # also reaps leftover group members after a normal exit (F01).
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

            with state_lock:
                final_cid_for_poll = detected_cid_box[0]
            if final_cid_for_poll:
                final_poll = brain_monitor.poll(final_cid_for_poll)
                with state_lock:
                    for s_idx, txt in final_poll.get("texts") or ():
                        if transcript_texts.get(s_idx) != txt:
                            transcript_texts[s_idx] = txt
                    for s_idx, th_txt in final_poll.get("thinking") or ():
                        if transcript_thinking.get(s_idx) != th_txt:
                            transcript_thinking[s_idx] = th_txt

            with state_lock:
                detected_cid = detected_cid_box[0]
                fallback_transcript = "\n\n".join(
                    transcript_texts[k] for k in sorted(transcript_texts) if transcript_texts[k].strip()
                ).strip()
                combined_text = (final_text or "".join(text_parts).strip() or fallback_transcript).strip()
                final_think_base, final_think_extras = _snapshot_thinking_locked()
            redacted_thinking = _format_thinking_snapshot(final_think_base, final_think_extras)
            redacted_partial = truncate_text(redact_text(combined_text), 120_000) if combined_text else ""
            if on_delta is not None and combined_text:
                try:
                    on_delta(combined_text, "")
                except Exception:
                    if _LOG_LIMITER.allow("AGY final on_delta callback failed"):
                        logger.debug("AGY final on_delta callback failed", exc_info=True)
            if on_thinking is not None and redacted_thinking:
                try:
                    on_thinking(redacted_thinking, "")
                except Exception:
                    if _LOG_LIMITER.allow("AGY final on_thinking callback failed"):
                        logger.debug("AGY final on_thinking callback failed", exc_info=True)

            if was_cancelled:
                raise TurnCancelledError(
                    t("agy.cancelled", turn_locale),
                    partial_text=redacted_partial,
                    partial_thinking=redacted_thinking,
                    thread_id=detected_cid,
                )
            if timeout_reason[0]:
                raise TurnTimeoutError(
                    timeout_reason[0],
                    partial_text=redacted_partial,
                    partial_thinking=redacted_thinking,
                    thread_id=detected_cid,
                )

            if proc.returncode != 0 or result_error:
                err_str = redact_text((result_error or "".join(stderr_chunks)).strip())[:800]
                if (
                    resume_id
                    and not execution_started
                    and not redacted_partial
                    and not redacted_thinking
                    and is_session_not_found_error(err_str, expected_session_id=resume_id)
                ):
                    raise SessionResumeError(t("error.session_not_found", turn_locale, provider="Antigravity", id=resume_id, detail=err_str))
                term_status = "interrupted" if result_status in ("CANCELLED", "INTERRUPTED") else "error"
                msg = (
                    f"agy exited {proc.returncode}: {err_str or 'no output'}"
                    if proc.returncode != 0
                    else f"agy result error: {err_str}"
                )
                raise TurnExecutionError(
                    msg,
                    partial_text=redacted_partial,
                    partial_thinking=redacted_thinking,
                    thread_id=detected_cid,
                    terminal_status=term_status,
                    exit_code=proc.returncode,
                )

            return {
                "transport": "agy_stream_json",
                "thread_id": detected_cid,
                "model": detected_model or resolved_model,
                "effort": clean_effort,
                "thinking": redacted_thinking,
                "response": redacted_partial,
                "usage": usage,
            }

        # Never silently fall back to a blank session on timeout/cancel/error:
        # SessionResumeError is handled by ConcileOrchestrator, which rebuilds full chat history.
        return _invoke(conversation_id)
