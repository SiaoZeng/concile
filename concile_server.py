#!/usr/bin/env python3
"""Concile Standalone Multi-Provider Chat Server (MCP-App + Local HTTP Webview).

Works identically across:
  - Google Antigravity Desktop (Sidebar Global Tab via SEP-1865 MCP-App)
  - ChatGPT / Codex Desktop    (Interactive MCP-App Widget via `.codex-plugin` / `.mcp.json`)
  - Claude Desktop             (Native SEP-1865 MCP-App via `claude_desktop_config.json` / `.mcpb`)
  - Hermes Desktop & Browser   (Local HTTP bridge `--http` rendered in Hermes preview webview / browser)

Drives up to 4 symmetric AI coding participants on a shared workspace & SQLite WAL store:
  - Antigravity (`agy` CLI)
  - ChatGPT / Codex (`codex app-server`)
  - Claude Code (`claude` CLI)
  - Hermes Agent (`hermes chat`, optional)

Pure Python 3.9+ stdlib at runtime.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import http.cookies
import http.server
import json
import os
import sys
import threading
import time
import uuid
from collections import OrderedDict
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional
from urllib.parse import urlparse

_REPO_ROOT = Path(__file__).resolve().parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from concile.agy_adapter import AgyAdapter
from concile.attachments import DEFAULT_MAX_FILE_BYTES
from concile.claude_adapter import ClaudeCodeAdapter
from concile.codex_adapter import CodexAdapter
from concile.event_log import EventLog, VALID_ACCESS_MODES, default_seat_configs, normalize_workspace_path
from concile.execution_ledger import DedupConflictError, DedupScopeError, GLOBAL_REQUEST_SCOPE
from concile.hermes_adapter import HermesAdapter
from concile.i18n import normalize_locale, t, use_locale
from concile.orchestrator import ConcileOrchestrator
from concile.redaction import (
    normalize_seat_handle,
    redact_nested,
    redact_text,
    validate_id,
    validate_request_id,
)
from concile.worker import (
    WebSessionManager,
    WorkerAlreadyRunningError,
    WorkerClient,
    WorkerError,
    WorkerIncompatibleError,
    WorkerServer,
    acquire_owner_lock,
    canonical_data_dir,
    ensure_worker_running,
)
from concile.slash_commands import parse_slash_command

SERVER_NAME = "concile"
SERVER_VERSION = "0.4.1"
APP_URI = "ui://concile/app.html"
MIME_MCP_APP = "text/html;profile=mcp-app"
_SUPPORTED_PROTOCOLS = ("2025-03-26", "2024-11-05")
_MAX_HTML_BYTES = 9_500_000
_MAX_WORKFLOW_WAIT_SECONDS = 1810


def _workflow_wait_seconds(args: Dict[str, Any]) -> int:
    if (str(args.get("action") or "").strip().lower() != "workflow_action" or
            str(args.get("subaction") or "").strip().lower() not in {"start", "resume", "verify"}):
        return 0
    try:
        return max(0, min(_MAX_WORKFLOW_WAIT_SECONDS, int(args.get("wait_seconds") or 0)))
    except (ValueError, TypeError, OverflowError) as error:
        raise ValueError(t("dispatch.app.integer", field="wait_seconds")) from error


def _default_html_path() -> Path:
    override = (os.environ.get("CONCILE_APP_HTML") or "").strip()
    if override:
        return Path(override).expanduser()
    return _REPO_ROOT / "ui" / "dist" / "concile.html"


def _missing_bundle_html() -> str:
    ui_dir = str(_REPO_ROOT / "ui").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    return (
        "<!doctype html><html><head><meta charset='utf-8'><title>Concile</title></head>"
        "<body style='font-family:system-ui;padding:24px'><h3>Concile UI bundle missing</h3>"
        f"<p>Run <code>npm run build</code> in <code>{ui_dir}</code>.</p>"
        "</body></html>"
    )


# (path, mtime_ns, size) -> (text, utf-8 bytes, etag). The ~700 KB single-file bundle used to be
# re-read and re-encoded on every resources/read and every HTTP page load.
_HTML_CACHE_LOCK = threading.Lock()
_HTML_CACHE: Dict[str, Any] = {"key": None, "text": "", "raw": b"", "etag": ""}


def _load_app_html_cached() -> Dict[str, Any]:
    path = _default_html_path()
    try:
        st = path.stat()
        key = (str(path), st.st_mtime_ns, st.st_size)
    except OSError:
        key = None
    with _HTML_CACHE_LOCK:
        if key is not None and _HTML_CACHE["key"] == key:
            return dict(_HTML_CACHE)
    text = ""
    if key is not None and key[2] <= _MAX_HTML_BYTES:
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            text = ""
    raw = text.encode("utf-8") if text.strip() else b""
    if not raw or len(raw) > _MAX_HTML_BYTES:
        text = _missing_bundle_html()
        raw = text.encode("utf-8")
        key = None  # never cache the fallback page; pick up a fresh build immediately
    entry = {"key": key, "text": text, "raw": raw, "etag": '"' + hashlib.sha1(raw).hexdigest()[:20] + '"'}
    if key is not None:
        with _HTML_CACHE_LOCK:
            _HTML_CACHE.update(entry)
    return entry


def load_app_html() -> str:
    return str(_load_app_html_cached()["text"])


DISPATCH_ACTIONS = [
    "send", "request_status", "discuss", "create_room", "delete_room", "update_room", "set_room_flags",
    "fork_room", "copy_room", "update_seats", "set_access_all", "record_decision", "steer_codex", "steer_seat",
    "stop_run", "reset_sessions", "set_locale", "resolve_interaction", "reconcile_goals",
    "upload_attachment", "delete_attachment", "worktree_action", "workflow_action", "schedule_action",
]

TOOLS: List[Dict[str, Any]] = [
    {
        "name": "concile_open",
        "title": "Concile",
        "description": "Open the Concile Multi-Provider Chat in the Antigravity sidebar.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "room_id": {"type": "string"},
                "workspace": {"type": "string"},
            },
            "additionalProperties": False,
        },
        "_meta": {
            "ui": {"resourceUri": APP_URI},
            "openai/outputTemplate": APP_URI,
            "openai/widgetAccessible": True,
            "com.google.antigravity/ui": {
                "entrypoints": [
                    {"type": "global", "title": "Concile"},
                    {"type": "aux_pane", "title": "Concile"},
                ]
            },
        },
    },
    {
        "name": "concile_app_state",
        "title": "Concile UI State",
        "description": "App-only live snapshot (full or incremental via after_seq) of rooms, provider configs, events, and streaming runs.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "room_id": {"type": "string"},
                "event_limit": {"type": "integer"},
                "after_seq": {"type": "integer"},
                "known_version": {"type": "string"},
                "wait_ms": {"type": "integer"},
                "known_rooms_hash": {"type": "string"},
                "known_runs_hash": {"type": "string"},
                "compact": {"type": "boolean"},
            },
            "additionalProperties": False,
        },
        "_meta": {"ui": {"visibility": ["app"]}},
    },
    {
        "name": "concile_app_catalog",
        "title": "Concile Provider Catalog",
        "description": "App-only catalog of live models, thinking efforts, access modes, and local project workspaces.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "force_refresh": {"type": "boolean"},
                "locale": {"type": "string"},
                "room_id": {"type": "string"},
                "compact": {"type": "boolean"},
            },
            "additionalProperties": False,
        },
        "_meta": {"ui": {"visibility": ["app"]}},
    },
    {
        "name": "concile_app_dispatch",
        "title": "Concile UI Action",
        "description": "App-only endpoint for sending group/@mention chat messages, updating provider/model/thinking/workspace settings, and room management.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": DISPATCH_ACTIONS,
                },
                "room_id": {"type": "string"},
                "title": {"type": "string"},
                "workspace": {"type": "string"},
                "layout": {"type": "string", "enum": ["stream", "split"]},
                "access_mode": {"type": "string", "enum": ["read-only", "workspace-edit", "full-access", "turbo"]},
                "locale": {"type": "string"},
                "pinned": {"type": "boolean"},
                "unread": {"type": "boolean"},
                "archived": {"type": "boolean"},
                "copy_mode": {"type": "string", "enum": ["markdown", "last_round", "room_id", "workspace"]},
                "prompt": {"type": "string"},
                "targets": {"type": "array", "items": {"type": "string"}},
                "seat_handle": {"type": "string"},
                "run_id": {"type": "string"},
                "expected_turn_id": {"type": "string"},
                "client_request_id": {"type": "string"},
                "interaction_id": {"type": "string"},
                "decision": {"type": "string"},
                "resume_now": {"type": "boolean"},
                "answers": {"type": "object"},
                "text": {"type": "string"},
                "expected_goal_revision": {"type": "integer"},
                "expected_attempt_id": {"type": "string"},
                "expected_workspace_anchor_hash": {"type": "string"},
                "expected_policy_hash": {"type": "string"},
                "expected_provider_request_id": {"type": "string"},
                "seat_configs": {"type": "array", "items": {"type": "object"}},
                "filename": {"type": "string"},
                "mime_type": {"type": "string"},
                "base64_data": {"type": "string"},
                "file_path": {"type": "string"},
                "attachment_id": {"type": "string"},
                "attachment_ids": {"type": "array", "items": {"type": "string"}},
                "subaction": {"type": "string"},
                "payload": {"type": "object"},
                "wait_seconds": {"type": "integer", "description":
                    f"Wait up to {_MAX_WORKFLOW_WAIT_SECONDS} seconds for a started, resumed or verifying workflow."},
            },
            "required": ["action"],
            "additionalProperties": False,
        },
        "_meta": {"ui": {"visibility": ["app"]}},
    },
]


class ConcileServer:
    """Stateful MCP + SEP-1865 handler for the Concile sidebar chat."""

    _STATE_CACHE_MAX = 32
    _MAX_WAIT_MS = 25_000

    def __init__(self, orchestrator: Optional[ConcileOrchestrator] = None) -> None:
        self.orch = orchestrator or ConcileOrchestrator()
        self.session_manager = WebSessionManager()
        self._admission = self.orch.scheduler.admission
        self._state_cache: "OrderedDict[Any, Any]" = OrderedDict()
        self._state_cache_lock = threading.Lock()
        self._state_build_locks: Dict[Any, threading.Lock] = {}
        self._warmed = False
        self._handlers: Dict[str, Callable[[Dict[str, Any]], Dict[str, Any]]] = {
            "concile_open": self._tool_open,
            "concile_app_state": self._tool_app_state,
            "concile_app_catalog": self._tool_app_catalog,
            "concile_app_dispatch": self._tool_app_dispatch,
        }

    def set_draining(self, enabled: bool) -> None:
        self._admission.set_draining(bool(enabled))

    def is_draining(self) -> bool:
        return self._admission.is_draining()

    def warm_catalog(self) -> None:
        """Kick off a one-time background catalog preload (UI is about to ask for it)."""
        if self._warmed:
            return
        self._warmed = True
        warm = getattr(self.orch, "warm_catalog_async", None)
        if warm is not None:
            try:
                warm()
            except Exception:
                pass

    def _state_token(self) -> str:
        token_fn = getattr(self.orch.log, "change_token", None)
        return str(token_fn()) if token_fn is not None else f"t{time.monotonic_ns()}"

    def _tool_open(self, args: Dict[str, Any]) -> Dict[str, Any]:
        self.warm_catalog()
        raw_ws = args.get("workspace")
        ws = str(raw_ws).strip() if isinstance(raw_ws, str) and raw_ws.strip() else None
        room = self.orch.open_room(args.get("room_id"), ws)
        snap = self.orch.get_snapshot(room["room_id"], event_limit=100)
        return {
            "text": f"Concile opened ({room['title']}).",
            "structured": snap,
        }

    def _tool_app_state(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """Live snapshot with optional change-token short-circuit and long-poll.

        Backwards compatible: callers that omit `known_version` always get a full/incremental
        snapshot exactly as before (plus an additive `state_version` field). Callers echoing the
        last `state_version` get a tiny `{"unchanged": true}` reply when nothing moved, and may
        pass `wait_ms` to block until something changes (long-poll).
        """
        raw_limit = args.get("event_limit")
        limit = 150 if raw_limit is None else max(10, min(int(raw_limit), 300))
        raw_after = args.get("after_seq")
        after_seq = 0 if raw_after is None else max(0, int(raw_after))
        req_room = str(args.get("room_id") or "")
        known = str(args.get("known_version") or "")
        known_rooms_hash = str(args.get("known_rooms_hash") or "")
        known_runs_hash = str(args.get("known_runs_hash") or "")
        compact = bool(args.get("compact"))
        try:
            wait_ms = max(0, min(int(args.get("wait_ms") or 0), self._MAX_WAIT_MS))
        except (TypeError, ValueError):
            wait_ms = 0
        prefix = f"{req_room}|{limit}|{after_seq}|{'c' if compact else 'f'}|"

        token = self._state_token()
        cache_key = (req_room, limit, after_seq, compact)
        now_ts = time.time()
        with self._state_cache_lock:
            hit = self._state_cache.get(cache_key)
            if hit is not None:
                self._state_cache.move_to_end(cache_key)
        hit_fresh = hit is not None and hit[0] == token and (hit[2] is None or hit[2] > now_ts)
        has_expired_pending = hit is not None and hit[2] is not None and hit[2] <= now_ts
        # Only room-scoped polls can short-circuit (an empty room_id resolves server-side).
        if req_room and known and known == prefix + token and not has_expired_pending:
            if wait_ms > 0:
                max_wait = wait_ms / 1000.0
                if hit is not None and hit[2] is not None:
                    max_wait = max(0.0, min(max_wait, hit[2] - time.time()))
                if max_wait > 0:
                    token = self.orch.log.wait_for_change(token, max_wait)
            expired_after_wait = hit is not None and hit[2] is not None and hit[2] <= time.time()
            if known == prefix + token and not expired_after_wait:
                unchanged = {
                    "unchanged": True,
                    "state_version": known,
                    "incremental": True,
                    "after_seq": after_seq,
                    "room": {"room_id": req_room},
                    "events": [],
                }
                return {"text": json.dumps({"unchanged": True}), "structured": unchanged, "pre_redacted": True}
            # Re-evaluate cache freshness against the NEW post-wait token so waking long-polls
            # NEVER serve the stale pre-wait cached snapshot!
            now_after = time.time()
            with self._state_cache_lock:
                hit = self._state_cache.get(cache_key)
                if hit is not None:
                    self._state_cache.move_to_end(cache_key)
            hit_fresh = hit is not None and hit[0] == token and (hit[2] is None or hit[2] > now_after)

        if hit_fresh:
            structured = hit[1]
        else:
            # Single-flight lock per `cache_key` prevents K waking tabs from rebuilding the same snapshot in parallel.
            with self._state_cache_lock:
                build_lock = self._state_build_locks.get(cache_key)
                if build_lock is None:
                    if len(self._state_build_locks) > self._STATE_CACHE_MAX * 2:
                        for old_k, old_lk in list(self._state_build_locks.items()):
                            if old_k not in self._state_cache and not old_lk.locked():
                                self._state_build_locks.pop(old_k, None)
                    build_lock = threading.Lock()
                    self._state_build_locks[cache_key] = build_lock
            with build_lock:
                # Re-read authoritative post-lock token so a waiting thread never overwrites a
                # newer cached snapshot (T2) with an older pre-lock token (T1).
                token = self._state_token()
                now_build = time.time()
                with self._state_cache_lock:
                    hit2 = self._state_cache.get(cache_key)
                    if hit2 is not None and hit2[0] == token and (hit2[2] is None or hit2[2] > now_build):
                        self._state_cache.move_to_end(cache_key)
                        structured = hit2[1]
                        hit_fresh = True
                if not hit_fresh:
                    snap = self.orch.get_snapshot(req_room or None, event_limit=limit, after_seq=after_seq)
                    events = snap.get("events") or []
                    # Version encodes the cursor the client will send next; a possibly truncated
                    # incremental page keeps the request cursor so the client fetches the remainder.
                    truncated = after_seq > 0 and len(events) >= limit
                    next_cursor = after_seq if truncated or not events else max(after_seq, int(events[-1]["seq"]))
                    if compact:
                        # Strip duplicated partials from historical `runs`:
                        # - completed/persisted seats already live in `events`
                        # - running runs already stream their live partials via `active_runs`/`active_run`
                        # Shallow-copy run/seat_state dicts so `active_runs`/`active_run` are never mutated.
                        compact_runs = []
                        for run in snap.get("runs") or []:
                            if not isinstance(run, dict):
                                compact_runs.append(run)
                                continue
                            is_running = run.get("status") == "running"
                            raw_states = run.get("seat_states") or {}
                            new_states: Dict[str, Any] = {}
                            changed_any = False
                            for seat_id, st in raw_states.items():
                                if isinstance(st, dict) and (
                                    is_running
                                    or st.get("status") == "completed"
                                    or st.get("event_id")
                                    or st.get("partial_event_id")
                                ):
                                    if st.get("partial_text") or st.get("partial_thinking"):
                                        st_copy = dict(st)
                                        st_copy["partial_text"] = ""
                                        st_copy["partial_thinking"] = ""
                                        new_states[seat_id] = st_copy
                                        changed_any = True
                                    else:
                                        new_states[seat_id] = st
                                else:
                                    new_states[seat_id] = st
                            if changed_any:
                                run_copy = dict(run)
                                run_copy["seat_states"] = new_states
                                compact_runs.append(run_copy)
                            else:
                                compact_runs.append(run)
                        snap["runs"] = compact_runs
                        # Slim event metadata in compact UI snapshots: replace raw `diff` blobs with
                        # `has_diff: True` (preserving `diff_summary`) and drop UI-unused `file_refs`.
                        slim_events = []
                        for ev in events:
                            if not isinstance(ev, dict):
                                slim_events.append(ev)
                                continue
                            meta = ev.get("metadata")
                            if isinstance(meta, dict) and ("diff" in meta or "file_refs" in meta):
                                new_meta = {k: v for k, v in meta.items() if k not in ("diff", "file_refs")}
                                if meta.get("diff"):
                                    new_meta["has_diff"] = True
                                ev_copy = dict(ev)
                                ev_copy["metadata"] = new_meta
                                slim_events.append(ev_copy)
                            else:
                                slim_events.append(ev)
                        snap["events"] = slim_events
                        snap.pop("schedules", None)
                    structured = redact_nested(snap)
                    # Versions are always scoped to the RESOLVED room so the follow-up poll (which names
                    # that room explicitly) can be answered with `unchanged` right away.
                    resolved_room = str((snap.get("room") or {}).get("room_id") or req_room)
                    structured["state_version"] = f"{resolved_room}|{limit}|{next_cursor}|{'c' if compact else 'f'}|{token}"
                    structured["rooms_hash"] = hashlib.sha1(
                        json.dumps(structured.get("rooms") or [], sort_keys=True, ensure_ascii=False).encode("utf-8")
                    ).hexdigest()[:16]
                    structured["runs_hash"] = hashlib.sha1(
                        json.dumps(structured.get("runs") or [], sort_keys=True, ensure_ascii=False).encode("utf-8")
                    ).hexdigest()[:16]
                    expiries = [
                        float(it["expires_at"])
                        for it in (structured.get("pending_interactions") or [])
                        if isinstance(it, dict) and isinstance(it.get("expires_at"), (int, float))
                    ]
                    earliest_expiry = min(expiries) if expiries else None
                    with self._state_cache_lock:
                        self._state_cache[cache_key] = (token, structured, earliest_expiry)
                        self._state_cache.move_to_end(cache_key)
                        while len(self._state_cache) > self._STATE_CACHE_MAX:
                            self._state_cache.popitem(last=False)
        omit_keys = set()
        if known_rooms_hash and known_rooms_hash == structured.get("rooms_hash"):
            omit_keys.add("rooms")
        if known_runs_hash and known_runs_hash == structured.get("runs_hash"):
            omit_keys.add("runs")
        if omit_keys:
            # Client already holds these exact unchanged lists: omit them from wire payload.
            structured = {k: v for k, v in structured.items() if k not in omit_keys}
        return {
            "text": json.dumps({"room_id": structured["room"]["room_id"], "events": len(structured["events"]), "after_seq": after_seq}),
            "structured": structured,
            "pre_redacted": True,
        }

    def _tool_app_catalog(self, args: Dict[str, Any]) -> Dict[str, Any]:
        cat = self.orch.get_catalog(
            force_refresh=bool(args.get("force_refresh")),
            locale=args.get("locale") if isinstance(args.get("locale"), str) else None,
            room_id=args.get("room_id") if isinstance(args.get("room_id"), str) else None,
        )
        if bool(args.get("compact")):
            # Slim UI wire catalog: hoist repeated `min_versions` once to top-level, drop fields
            # never read by the UI (`provider_modes`, per-seat `min_version`, `path`, `wire_name`,
            # `family`, `is_control`, `required_access`, `seat_sessions`), and cap skill descriptions.
            raw_cmds = cat.get("slashCommands") or []
            hoisted_min_versions: Dict[str, Any] = {}
            slim_cmds: List[Dict[str, Any]] = []
            _DROP_CMD_KEYS = {
                "provider_modes",
                "min_versions",
                "path",
                "wire_name",
                "family",
                "is_control",
                "required_access",
                "seat_sessions",
            }
            for cmd in raw_cmds:
                if not isinstance(cmd, dict):
                    slim_cmds.append(cmd)
                    continue
                if not hoisted_min_versions and isinstance(cmd.get("min_versions"), dict):
                    hoisted_min_versions = dict(cmd["min_versions"])
                slim = {k: v for k, v in cmd.items() if k not in _DROP_CMD_KEYS}
                desc = slim.get("description")
                if isinstance(desc, str) and len(desc) > 200:
                    slim["description"] = desc[:197].rstrip() + "…"
                scaps = slim.get("seat_capabilities")
                if isinstance(scaps, dict):
                    slim["seat_capabilities"] = {
                        h: ({ck: cv for ck, cv in cap.items() if ck != "min_version"} if isinstance(cap, dict) else cap)
                        for h, cap in scaps.items()
                    }
                slim_cmds.append(slim)
            cat = dict(cat)
            cat["slashCommands"] = slim_cmds
            if hoisted_min_versions:
                cat["min_versions"] = hoisted_min_versions
        return {"text": t("dispatch.app.catalog", cat.get("locale")), "structured": cat}

    def _tool_app_dispatch(self, args: Dict[str, Any]) -> Dict[str, Any]:
        args = dict(args)
        locale = self.orch._effective_locale()
        action = str(args.get("action") or "").strip().lower()
        if not action:
            raise ValueError(t("dispatch.app.action_required", locale))
        try:
            scope = validate_id(args.get("room_id"), "room_id") or GLOBAL_REQUEST_SCOPE
        except ValueError as error:
            raise ValueError(t("dispatch.app.id_invalid", locale, field="room_id")) from error
        try:
            request_id = validate_request_id(args.pop("client_request_id", None))
        except ValueError as error:
            raise ValueError(t("dispatch.app.id_invalid", locale, field="client_request_id")) from error
        try:
            with use_locale(locale):
                if action == "request_status":
                    record = self.orch.ledger.get_request(request_id, scope_room_id=scope)
                    if record is None:
                        raise ValueError(t("request.no_outcome", request_id=request_id))
                    return self._dispatch_receipt(record)
                with self._admission.admit(while_draining=self._allowed_during_drain(action, args)) as allowed:
                    if not allowed:
                        if request_id:
                            record = self.orch.ledger.get_request(request_id, scope_room_id=scope)
                            if record:
                                self.orch.ledger.reserve_request(request_id, scope_room_id=scope, action=action, payload=args)
                                return self._dispatch_receipt(record)
                        raise RuntimeError(t("dispatch.app.draining"))
                    reply = self._journaled_dispatch(args, request_id, scope, action)
                if action == "workflow_action" and args.get("wait_seconds") and not reply.get("is_error"):
                    self._wait_for_workflow_result(reply, args)
                return reply
        except DedupScopeError as error:
            raise DedupScopeError(t("dispatch.app.request_scope", locale, request_id=request_id, room=scope)) from error
        except DedupConflictError as error:
            raise DedupConflictError(t("dispatch.app.request_conflict", locale, request_id=request_id)) from error

    def _wait_for_workflow_result(self, reply: Dict[str, Any], args: Dict[str, Any]) -> None:
        data = reply["structured"]
        result = data.get("result") if isinstance(data.get("result"), dict) else {}
        subaction = str(data.get("subaction") or args.get("subaction") or "").strip().lower()
        run_id = str(result.get("run_id") or data.get("run_id") or "")
        if subaction not in ("start", "resume", "verify") or not run_id:
            return
        deadline = time.monotonic() + _workflow_wait_seconds(args)
        token = self.orch.log.change_token()
        run = self.orch.log.get_run(run_id)
        while run and run["status"] == "running" and deadline > time.monotonic():
            token = self.orch.log.wait_for_change(token, deadline - time.monotonic())
            run = self.orch.log.get_run(run_id)
        wf_id = str(result.get("workflow_id") or data.get("workflow_id") or "")
        if subaction == "start" and wf_id:
            wf = self.orch.workflows.get_workflow(wf_id)
            if wf is not None:
                data["result"] = {**wf, "run_id": run_id}
        elif isinstance(result, dict):
            result["run"] = run
        rid = str((data.get("room") or {}).get("room_id") or data.get("room_id") or "")
        if rid and self.orch.log.get_room(rid):
            data.update(self.orch.get_snapshot(rid))

    def _allowed_during_drain(self, action: str, args: Dict[str, Any]) -> bool:
        if not self.is_draining():
            return True
        if action == "resolve_interaction":
            if args.get("resume_now") is True:
                return False
            try:
                interaction = self.orch.ledger.get_interaction(args.get("interaction_id"))
            except ValueError:
                return False
            if interaction and interaction["kind"] in {"rewind_confirm", "handover_confirm"}:
                return str(args.get("decision") or "").strip().lower() in {"deny", "reject", "cancel"}
            return True
        if action == "send":
            command = parse_slash_command(str(args.get("prompt") or ""))
            return bool(command and (command.name == "stop" or (
                command.name == "goal" and command.action in {"status", "pause", "clear"})))
        permitted = {"schedule_action": {"list"}, "workflow_action": {"list", "get", "export", "pause", "cancel"},
                     "worktree_action": {"list", "inspect", "preview_patch"}}
        if action in permitted:
            return str(args.get("subaction") or "list").strip().lower() in permitted[action]
        return action in {"stop_run", "copy_room"}

    def _journaled_dispatch(self, args: Dict[str, Any], request_id: Optional[str], scope: str, action: str) -> Dict[str, Any]:
        request_id = request_id or uuid.uuid4().hex
        reservation = self.orch.ledger.reserve_request(
            request_id, scope_room_id=scope, action=action, payload=args,
        )
        if not reservation["created"]:
            return self._dispatch_receipt(reservation["record"])
        try:
            self._validate_dispatch_input(action, args)
        except ValueError as exc:
            record = self.orch.ledger.update_request(
                request_id, scope_room_id=scope, status="failed", result={"error": redact_text(str(exc))[:400]},
            )
            return self._dispatch_receipt(record)
        try:
            reply = self._execute_app_dispatch(args, (request_id, scope))
        except Exception as exc:
            record = self.orch.ledger.update_request(
                request_id, scope_room_id=scope, status="outcome_unknown",
                result={"error": redact_text(str(exc))[:400]},
            )
            if record["status"] == "failed":
                return self._dispatch_receipt(record)
            raise
        data = reply["structured"]
        data["client_request_id"] = request_id
        effective_run_id = data.get("run_id") or (
            data["result"].get("run_id") if isinstance(data.get("result"), dict) else None
        )
        if action in ("send", "discuss", "workflow_action") and effective_run_id:
            journal = self.orch.ledger.get_request(request_id, scope_room_id=scope)
            if journal and journal["run_id"] == effective_run_id:
                return reply
        # Keep only identifiers. Snapshots, attachments and private handover data
        # must not be copied into a request journal that outlives the room.
        receipt = {"room_id": str((data.get("room") or {}).get("room_id") or data.get("room_id") or "")}
        for field in ("goal_id", "interaction_id", "attachment_id", "workflow_id", "schedule_id", "copy_mode"):
            for item in (data, data.get("result"), data.get("attachment"), data.get("interaction")):
                if isinstance(item, dict) and isinstance(item.get(field), str):
                    receipt[field] = item[field]
                    break
        self.orch.ledger.update_request(
            request_id, scope_room_id=scope, status="completed",
            run_id=effective_run_id, result=receipt,
        )
        return reply

    def _dispatch_receipt(self, record: Dict[str, Any]) -> Dict[str, Any]:
        status = record["status"]
        result = record["result"]
        run = self.orch.log.get_run(record["run_id"]) if record["run_id"] else None
        if status != "completed" and run is None:
            detail = result.get("error") or status
            if status == "failed" and result.get("reason") == "legacy_writer_rejection":
                detail = t("request.chat_not_sent", self.orch._effective_locale())
            message = detail if status == "failed" else t(
                "request.unconfirmed", self.orch._effective_locale(), request_id=record["client_request_id"], detail=detail)
            return {
                "text": message, "is_error": True,
                "structured": {"error": message, "client_request_id": record["client_request_id"],
                               "request_status": status},
            }
        room_id = (run or {}).get("room_id") or result.get("room_id") or ""
        snapshot = self.orch.get_snapshot(room_id) if room_id and self.orch.log.get_room(room_id) else {}
        extra_copy: Dict[str, Any] = {}
        if record["action"] == "copy_room" and room_id and self.orch.log.get_room(room_id):
            cmode = str(result.get("copy_mode") or "markdown").strip().lower()
            room_obj = self.orch.log.get_room(room_id) or {}
            if cmode == "room_id":
                extra_copy["copied_text"] = room_id
            elif cmode == "workspace":
                extra_copy["copied_text"] = room_obj.get("workspace_path") or ""
            elif cmode == "last_round":
                extra_copy["copied_text"] = self.orch.log.export_room_markdown(room_id, last_round_only=True)
            else:
                extra_copy["copied_text"] = self.orch.log.export_room_markdown(room_id, last_round_only=False)
        return {
            "text": t("request.accepted" if run else "request.completed",
                      self.orch._effective_locale(), request_id=record["client_request_id"]),
            "structured": {
                **result, **snapshot, **extra_copy, "action": record["action"], "deduplicated": True,
                "client_request_id": record["client_request_id"], "request_status": status,
                "run_id": record["run_id"], **({"run": run} if run else {}),
            },
        }

    @staticmethod
    def _validate_dispatch_input(action: str, args: Dict[str, Any]) -> None:
        """Pure checks run after reservation and before any business operation."""
        if action not in DISPATCH_ACTIONS:
            raise ValueError(t("dispatch.app.action_invalid", action=repr(action)))
        if action == "workflow_action":
            _workflow_wait_seconds(args)
        if action == "set_locale" and not normalize_locale(str(args.get("locale") or "").strip()):
            raise ValueError(t("dispatch.app.locale_invalid", value=repr(args.get("locale") or "")))
        if action in ("send", "record_decision") and not str(args.get("prompt") or "").strip():
            raise ValueError(t("dispatch.app.prompt"))
        if action == "update_seats" and (not isinstance(args.get("seat_configs"), list) or not args["seat_configs"]):
            raise ValueError(t("dispatch.app.seats_input"))
        if action == "set_access_all" and str(args.get("access_mode") or "").strip().lower() not in VALID_ACCESS_MODES:
            raise ValueError(t("dispatch.app.access_invalid", mode=repr(args.get("access_mode") or "")))
        if action == "resolve_interaction" and not all(str(args.get(k) or "").strip() for k in ("interaction_id", "decision")):
            raise ValueError(t("dispatch.app.interaction_input"))

    def _execute_app_dispatch(self, args: Dict[str, Any], reserved_request: tuple[str, str]) -> Dict[str, Any]:
        action = str(args.get("action") or "").strip().lower()

        if action == "set_locale":
            raw_loc = str(args.get("locale") or "").strip()
            norm = normalize_locale(raw_loc)
            saved = self.orch.log.set_locale(norm)
            with self._state_cache_lock:
                self._state_cache.clear()
            snap = self.orch.get_snapshot(args.get("room_id") or None)
            return {"text": t("dispatch.app.locale_saved", saved, language=saved), "structured": {"action": action, "locale": saved, **snap}}

        if action == "create_room":
            get_loc = getattr(self.orch.log, "get_locale", None)
            default_title = t("room.default_title", (get_loc() if callable(get_loc) else "") or None)
            configs = args.get("seat_configs")
            if not isinstance(configs, list):
                configs = default_seat_configs()
                norm_ws = normalize_workspace_path(str(args.get("workspace") or ""))
                if norm_ws and Path(norm_ws).is_dir():
                    for cfg in configs:
                        policy = self.orch.resolve_seat_access_policy(cfg["provider"], "workspace-edit")
                        if policy.get("enforceable") and not policy.get("blocked"):
                            cfg["access_mode"] = "workspace-edit"
            room = self.orch.log.create_room(
                title=args.get("title") or default_title,
                workspace_path=args.get("workspace") or "",
                seat_configs=configs,
                layout=str(args.get("layout") or "stream"),
                default_access_mode=str(args.get("access_mode") or "read-only"),
            )
            snap = self.orch.get_snapshot(room["room_id"])
            return {"text": t("dispatch.app.room_created", room=room["room_id"]), "structured": {"action": action, **snap}}

        if action == "delete_room":
            rid = str(args.get("room_id") or "").strip()
            if not rid or not self.orch.log.get_room(rid):
                raise ValueError(t("dispatch.app.id_invalid", field="room_id"))
            self.orch.stop_room_run(rid)
            try:
                self.orch.worktrees.prune_worktrees(rid)
            except Exception:
                pass
            self.orch.log.delete_room(rid)
            self.orch.evict_room_locks(rid)
            try:
                self.orch.attachments.cleanup_room_attachments(rid)
            except Exception:
                pass
            snap = self.orch.get_snapshot()
            return {"text": t("dispatch.app.room_deleted", room=rid), "structured": {"action": action, **snap}}

        room = self.orch.open_room(args.get("room_id"))
        rid = room["room_id"]

        if action == "update_room":
            self.orch.log.ensure_room(
                room_id=rid,
                title=args.get("title"),
                workspace_path=args.get("workspace"),
                layout=args.get("layout"),
                default_access_mode=args.get("access_mode"),
            )
            snap = self.orch.get_snapshot(rid)
            return {"text": t("dispatch.app.room_updated", room=rid), "structured": {"action": action, **snap}}

        if action == "set_room_flags":
            self.orch.log.set_room_flags(
                rid,
                pinned=args.get("pinned") if isinstance(args.get("pinned"), bool) else None,
                unread=args.get("unread") if isinstance(args.get("unread"), bool) else None,
                archived=args.get("archived") if isinstance(args.get("archived"), bool) else None,
            )
            # If archiving the currently opened room, switch cleanly to the next non-archived room if available.
            next_rid = rid
            if args.get("archived") is True:
                remaining = [r for r in self.orch.log.list_rooms(limit=80) if not r.get("archived") and r["room_id"] != rid]
                if remaining:
                    next_rid = remaining[0]["room_id"]
            snap = self.orch.get_snapshot(next_rid)
            return {"text": t("dispatch.app.flags", room=rid), "structured": {"action": action, **snap}}

        if action == "fork_room":
            forked = self.orch.log.fork_room(
                rid,
                title=args.get("title"),
                layout=args.get("layout"),
            )
            snap = self.orch.get_snapshot(forked["room_id"])
            return {"text": t("dispatch.app.fork", source=rid, target=forked["room_id"]), "structured": {"action": action, **snap}}

        if action == "copy_room":
            copy_mode = str(args.get("copy_mode") or "markdown").strip().lower()
            if copy_mode == "room_id":
                copied = rid
            elif copy_mode == "workspace":
                copied = room.get("workspace_path") or ""
            elif copy_mode == "last_round":
                copied = self.orch.log.export_room_markdown(rid, last_round_only=True)
            else:
                copied = self.orch.log.export_room_markdown(rid, last_round_only=False)
            return {"text": t("dispatch.app.copy"), "structured": {"action": action, "room_id": rid, "copy_mode": copy_mode, "copied_text": copied}}

        if action == "update_seats":
            cfgs = args.get("seat_configs")
            self.orch.log.ensure_room(room_id=rid, seat_configs=cfgs)
            snap = self.orch.get_snapshot(rid)
            return {"text": t("dispatch.app.seats_updated", room=rid), "structured": {"action": action, **snap}}

        if action == "set_access_all":
            am = str(args.get("access_mode") or "").strip().lower()
            updated = []
            for c in room["seat_configs"]:
                copy = dict(c)
                if am in ("full-access", "turbo"):
                    copy["access_mode"] = "turbo" if copy["provider"] == "antigravity" else "full-access"
                else:
                    copy["access_mode"] = am
                updated.append(copy)
            self.orch.log.ensure_room(room_id=rid, seat_configs=updated, default_access_mode=am)
            snap = self.orch.get_snapshot(rid)
            return {"text": t("dispatch.app.access_changed", mode=am), "structured": {"action": action, **snap}}

        if action == "record_decision":
            ev = self.orch.log.append_event(
                rid,
                author_seat="user",
                kind="decision",
                content=str(args.get("prompt") or ""),
            )
            snap = self.orch.get_snapshot(rid)
            return {"text": t("dispatch.app.decision", event=ev["event_id"]), "structured": {"action": action, "event": ev, **snap}}

        if action in ("steer_codex", "steer_seat"):
            res = self.orch.steer_seat(
                rid,
                str(args.get("prompt") or ""),
                seat_handle=str(args.get("seat_handle") or ""),
                run_id=str(args.get("run_id") or ""),
                expected_turn_id=str(args.get("expected_turn_id") or ""),
            )
            snap = self.orch.get_snapshot(rid)
            return {"text": t("dispatch.app.steer", room=rid), "structured": {"action": action, "steer": res, **snap}}

        if action == "stop_run":
            seat_handles_arg: Optional[List[str]] = None
            if isinstance(args.get("targets"), list) and args.get("targets"):
                seat_handles_arg = [str(x).strip() for x in args["targets"] if str(x or "").strip()]
                if not seat_handles_arg:
                    raise ValueError(t("dispatch.app.id_invalid", field="targets"))
            elif isinstance(args.get("seat_handle"), str) and args["seat_handle"].strip():
                seat_handles_arg = [args["seat_handle"].strip()]
            clean_run_id = str(args.get("run_id") or "").strip() or None
            stopped = self.orch.stop_room_run(rid, run_id=clean_run_id, seat_handles=seat_handles_arg)
            snap = self.orch.get_snapshot(rid)
            return {"text": t("dispatch.app.stop", count=len(stopped.get("stopped") or [])), "structured": {"action": action, **stopped, **snap}}

        if action == "reset_sessions":
            self.orch.log.clear_seat_sessions(rid)
            snap = self.orch.get_snapshot(rid)
            return {"text": t("dispatch.app.reset", room=rid), "structured": {"action": action, **snap}}

        if action == "reconcile_goals":
            report = self.orch.reconcile_goals(room_id=rid)
            snap = self.orch.get_snapshot(rid)
            return {"text": t("dispatch.app.reconcile", room=rid), "structured": {"action": action, "reconcile": report, **snap}}

        if action == "resolve_interaction":
            iid = str(args.get("interaction_id") or "").strip()
            decision = str(args.get("decision") or "").strip()
            exp_rev = args.get("expected_goal_revision")
            try:
                exp_rev = int(exp_rev) if exp_rev is not None else None
            except (ValueError, TypeError) as error:
                raise ValueError(t("dispatch.app.integer", field="expected_goal_revision")) from error
            resolved = self.orch.resolve_interaction(
                rid,
                iid,
                decision=decision, resume_now=args.get("resume_now") is True,
                answers=args.get("answers") if isinstance(args.get("answers"), dict) else None,
                text=str(args.get("text")) if args.get("text") is not None else None,
                seat_handle=str(args.get("seat_handle")) if args.get("seat_handle") else None,
                expected_goal_revision=exp_rev,
                expected_attempt_id=str(args.get("expected_attempt_id")) if args.get("expected_attempt_id") else None,
                expected_workspace_anchor_hash=(
                    str(args.get("expected_workspace_anchor_hash")) if args.get("expected_workspace_anchor_hash") else None
                ),
                expected_policy_hash=(
                    str(args.get("expected_policy_hash")) if args.get("expected_policy_hash") else None
                ),
                expected_provider_request_id=(
                    str(args.get("expected_provider_request_id")) if args.get("expected_provider_request_id") else None
                ),
            )
            snap = self.orch.get_snapshot(rid)
            return {"text": t("dispatch.app.interaction_done", interaction=iid), "structured": {"action": action, **resolved, **snap}}

        if action == "discuss":
            dispatched = self.orch.send_message(
                room_id=rid,
                prompt=str(args.get("prompt") or ""),
                mode="discuss", reserved_request=reserved_request,
                wait_seconds=0,
            )
            snap = self.orch.get_snapshot(rid)
            return {"text": t("dispatch.app.discuss", run=dispatched["run_id"]), "structured": {"action": action, **dispatched, **snap}}

        if action == "upload_attachment":
            fname = str(args.get("filename") or "").strip()
            mime = str(args.get("mime_type") or "").strip() or None
            seat_h = str(args.get("seat_handle") or "").strip() or None
            if args.get("file_path"):
                rec = self.orch.attachments.add_from_path(
                    rid,
                    str(args["file_path"]),
                    workspace_path=room.get("workspace_path") or None,
                    allowed_dirs=room.get("extra_dirs") or None,
                    mime_type=mime,
                    filename=fname or None,
                    seat_handle=seat_h,
                )
            elif args.get("base64_data") is not None:
                try:
                    raw_bytes = base64.b64decode(str(args["base64_data"]).encode("ascii"), validate=True)
                except ValueError as error:
                    raise ValueError(t("dispatch.app.attachment_encoding")) from error
                mime_ext = {
                    "text/plain": ".txt", "text/markdown": ".md", "application/json": ".json",
                    "text/csv": ".csv", "text/html": ".html", "text/xml": ".xml", "application/xml": ".xml",
                    "application/pdf": ".pdf", "image/png": ".png", "image/jpeg": ".jpg",
                    "image/webp": ".webp", "image/gif": ".gif",
                }
                default_name = "attachment" + mime_ext.get((mime or "").split(";", 1)[0].strip().lower(), ".txt")
                rec = self.orch.attachments.add_bytes(
                    rid,
                    raw_bytes,
                    filename=fname or default_name,
                    mime_type=mime,
                    seat_handle=seat_h,
                )
            elif args.get("text") is not None:
                raw_bytes = str(args["text"]).encode("utf-8")
                rec = self.orch.attachments.add_bytes(
                    rid,
                    raw_bytes,
                    filename=fname or "note.txt",
                    mime_type=mime or "text/plain",
                    seat_handle=seat_h,
                )
            else:
                raise ValueError(t("dispatch.app.attachment_input"))
            snap = self.orch.get_snapshot(rid)
            return {"text": t("dispatch.app.attachment_saved", attachment=rec["attachment_id"]), "structured": {"action": action, "attachment": rec, **snap}}

        if action == "delete_attachment":
            att_id = str(args.get("attachment_id") or "").strip()
            if not att_id:
                raise ValueError(t("dispatch.app.attachment_id"))
            seat_h = str(args.get("seat_handle") or "").strip() or None
            deleted = self.orch.attachments.delete_attachment(rid, att_id, seat_handle=seat_h)
            snap = self.orch.get_snapshot(rid)
            return {"text": t("dispatch.app.attachment_deleted" if deleted else "dispatch.app.attachment_absent", attachment=att_id), "structured": {"action": action, "deleted": deleted, "attachment_id": att_id, **snap}}

        if action == "worktree_action":
            sub = str(args.get("subaction") or "list").strip().lower()
            pl = args.get("payload") if isinstance(args.get("payload"), dict) else {}
            seat_h = str(args.get("seat_handle") or pl.get("seat_handle") or "").strip()
            ws = str(room.get("workspace_path") or "")
            if sub == "list":
                res: Any = self.orch.worktrees.list_worktrees(rid)
            elif sub == "plan":
                seats = list(pl.get("writer_seats") or [c["handle"] for c in room["seat_configs"] if c.get("enabled")])
                if pl.get("provision"):
                    res = self.orch.activate_isolation(room, seats, provision=True, primary_writer=pl.get("primary_writer"))
                else:
                    res = self.orch.worktrees.plan_writer_isolation(ws, seats, provision=False, primary_writer=pl.get("primary_writer"))
            elif sub == "create":
                if not seat_h:
                    raise ValueError(t("dispatch.app.worktree_seat", operation=sub))
                with self.orch.log.worktree_change(rid) as conn:
                    res = self.orch.worktrees.provision_worktree(rid, seat_h, ws, base_commit=pl.get("base_commit"))
                    bound_seat = str(res.get("seat_handle") or normalize_seat_handle(seat_h))
                    self.orch.log.set_room_worktree_enabled(rid, True, bindings={bound_seat: res["worktree_path"]},
                                                            connection=conn)
            elif sub == "inspect":
                if not seat_h:
                    raise ValueError(t("dispatch.app.worktree_seat", operation=sub))
                res = self.orch.worktrees.inspect_worktree(rid, seat_h)
            elif sub == "preview_patch":
                if not seat_h:
                    raise ValueError(t("dispatch.app.worktree_seat", operation=sub))
                res = self.orch.worktrees.preview_patch(rid, seat_h, workspace=ws)
            elif sub == "apply_patch":
                if not seat_h:
                    raise ValueError(t("dispatch.app.worktree_seat", operation=sub))
                res = self.orch.worktrees.apply_patch(
                    rid,
                    seat_h,
                    expected_base_commit=str(pl.get("expected_base_commit") or ""),
                    expected_patch_sha256=str(pl.get("expected_patch_sha256") or ""), workspace=ws,
                )
            elif sub == "prune":
                with self.orch.log.worktree_change(rid) as conn:
                    res = self.orch.worktrees.prune_worktrees(rid)
                    pruned_handles = [p["seat_handle"] for p in (res.get("pruned") or []) if p.get("seat_handle")]
                    if pruned_handles:
                        conn.executemany(
                            "DELETE FROM room_worktree_bindings WHERE room_id = ? AND seat_handle = ?",
                            [(rid, h) for h in pruned_handles],
                        )
                        rem = conn.execute(
                            "SELECT 1 FROM room_worktree_bindings WHERE room_id = ? LIMIT 1", (rid,)
                        ).fetchone()
                        if rem is None and not room.get("primary_writer"):
                            self.orch.log.set_room_worktree_enabled(rid, False, connection=conn)
            elif sub == "set_enabled":
                res = self.orch.worktrees.set_enabled(bool(pl.get("enabled", True)))
            else:
                raise ValueError(t("dispatch.app.worktree_invalid", operation=repr(sub)))
            snap = self.orch.get_snapshot(rid)
            if sub == "apply_patch":
                receipt = "apply_patch" if res["applied"] else "empty_patch"
                text = t(f"dispatch.app.worktree.{receipt}", seat=seat_h, count=len(res["changed_files"]))
            else:
                text = t(f"dispatch.app.worktree.{sub}")
            return {"text": text, "structured": {"action": action, "subaction": sub, "result": res, **snap}}

        if action == "workflow_action":
            sub = str(args.get("subaction") or "list").strip().lower()
            valid_wf_subs = {"list", "start", "create", "resume", "verify", "get", "pause", "cancel", "export", "create_handover", "set_enabled"}
            if sub not in valid_wf_subs:
                raise ValueError(t("dispatch.app.workflow_invalid", operation=repr(sub)))
            pl = args.get("payload") if isinstance(args.get("payload"), dict) else {}
            workflow_id = str(pl.get("workflow_id") or "")
            bound = None
            if sub not in ("list", "start", "create", "set_enabled"):
                bound = self.orch.workflows.get_workflow(workflow_id)
                if not bound or bound["room_id"] != rid:
                    raise ValueError(t("dispatch.app.workflow_missing"))
            if sub == "list":
                res = self.orch.workflows.list_workflows(rid)
            elif sub in ("start", "create"):
                enabled = [c["handle"] for c in room["seat_configs"] if c["enabled"]]
                raw_builder = str(pl.get("builder_seat") or args.get("seat_handle") or next(iter(enabled), "")).strip()
                raw_verifier = str(pl.get("verifier_seat") or "").strip()
                builder = normalize_seat_handle(raw_builder) if raw_builder else ""
                verifier = normalize_seat_handle(raw_verifier) if raw_verifier else ""
                if builder not in enabled or (verifier and verifier not in enabled):
                    raise ValueError(t("dispatch.app.workflow_roles"))
                res = self.orch.workflows.start_workflow(
                    room_id=rid,
                    kind=str(pl.get("kind") or "teamwork"),
                    objective=str(pl.get("objective") or args.get("prompt") or ""),
                    acceptance_criteria=str(pl.get("acceptance_criteria") or ""),
                    builder_seat=builder,
                    verifier_seat=verifier,
                    goal_id=str(pl.get("goal_id") or ""),
                    budget=pl.get("budget") if isinstance(pl.get("budget"), dict) else None,
                    verifier_budget=pl.get("verifier_budget") if isinstance(pl.get("verifier_budget"), dict) else None,
                    steps=pl.get("steps") if isinstance(pl.get("steps"), list) else None,
                )
                if sub == "start":
                    execution = self.orch.resume_workflow(rid, res["workflow_id"], reserved_request=reserved_request)
                    res = {**self.orch.workflows.get_workflow(res["workflow_id"]), "run_id": execution["run_id"]}
            elif sub in ("resume", "verify"):
                if sub == "verify" and not all(step["status"] == "completed" for step in bound["steps"]):
                    raise ValueError(t("dispatch.app.workflow_verify"))
                raw_v = str(pl.get("verifier_seat") or "").strip()
                res = self.orch.resume_workflow(
                    rid, workflow_id,
                    verifier_seat=normalize_seat_handle(raw_v) if raw_v else "",
                    verify_only=sub == "verify",
                    reserved_request=reserved_request,
                )
            elif sub == "get":
                res = self.orch.workflows.get_workflow(str(pl.get("workflow_id") or ""))
            elif sub == "pause":
                res = self.orch.workflows.pause_workflow(str(pl.get("workflow_id") or ""), reason=str(pl.get("reason") or ""))
            elif sub == "cancel":
                res = self.orch.workflows.cancel_workflow(str(pl.get("workflow_id") or ""), reason=str(pl.get("reason") or ""))
            elif sub == "export":
                res = self.orch.workflows.export_workflow(str(pl.get("workflow_id") or ""))
            elif sub == "create_handover":
                tgt_seat = str(pl.get("target_seat") or args.get("seat_handle") or "")
                tgt_cfg = next((c for c in room["seat_configs"] if c["handle"] == normalize_seat_handle(tgt_seat)), None) if tgt_seat else None
                if not tgt_cfg or not tgt_cfg.get("enabled"):
                    raise PermissionError(t("dispatch.app.handover_seat"))
                tgt_prov = tgt_cfg["provider"]
                if tgt_prov not in ("codex", "claude"):
                    raise ValueError(t("dispatch.app.handover_provider"))
                if pl.get("target_provider") and str(pl["target_provider"]).strip().lower() != tgt_prov:
                    raise PermissionError(t("dispatch.app.handover_mismatch"))
                tgt_mode = self.orch._seat_execution_scope(room, tgt_cfg)[1]
                tgt_pol = self.orch.resolve_seat_access_policy(tgt_prov, tgt_mode)
                tgt_pol["policy_hash"] = self.orch._compute_seat_policy_hash(rid, tgt_cfg["handle"])
                res = self.orch.workflows.create_handover_interaction(
                    str(pl.get("workflow_id") or ""),
                    goal_id=str(pl.get("goal_id") or ""),
                    source_seat=str(pl.get("source_seat") or ""),
                    target_seat=tgt_cfg["handle"],
                    target_provider=tgt_prov,
                    target_policy=tgt_pol,
                    diff_ref=pl.get("diff_ref"),
                    test_evidence=pl.get("test_evidence"),
                    workspace_payload=pl.get("workspace_payload"),
                )
            elif sub == "set_enabled":
                res = self.orch.workflows.set_enabled(bool(pl.get("enabled", True)))
            if sub in ("pause", "cancel") and bound and bound.get("driver_run_id"):
                self.orch.stop_room_run(rid, run_id=bound["driver_run_id"])
            snap = self.orch.get_snapshot(rid)
            return {"text": t(f"dispatch.app.workflow.{sub}"), "structured": {"action": action, "subaction": sub, "result": res, **snap}}

        if action == "schedule_action":
            sub = str(args.get("subaction") or "list").strip().lower()
            pl = args.get("payload") if isinstance(args.get("payload"), dict) else {}
            if sub == "list":
                res = self.orch.scheduler.list_schedules(room_id=rid)
            elif sub == "create":
                raw_expr = pl.get("expr")
                res = self.orch.scheduler.create_schedule(
                    room_id=rid,
                    seat_handle=str(pl.get("seat_handle") or args.get("seat_handle") or room["seat_configs"][0]["handle"]),
                    kind=str(pl.get("kind") or "once"),
                    expr=raw_expr if raw_expr is not None else "",
                    prompt=str(pl.get("prompt") or args.get("prompt") or ""),
                    budget=pl.get("budget") if isinstance(pl.get("budget"), dict) else None,
                    missed_policy=str(pl.get("missed_policy") or "coalesce_one"),
                )
            elif sub == "pause":
                sid = str(pl.get("schedule_id") or "")
                res = self.orch.scheduler.pause_schedule(sid, room_id=rid)
                if res is None:
                    raise ValueError(t("dispatch.unknown_schedule", sid=sid))
            elif sub == "resume":
                sid = str(pl.get("schedule_id") or "")
                res = self.orch.scheduler.resume_schedule(sid, room_id=rid)
                if res is None:
                    raise ValueError(t("dispatch.unknown_schedule", sid=sid))
            elif sub == "delete":
                res = {"deleted": self.orch.scheduler.delete_schedule(str(pl.get("schedule_id") or ""), room_id=rid)}
            elif sub == "set_enabled":
                res = {"enabled": self.orch.scheduler.set_enabled(bool(pl.get("enabled", True)))}
            else:
                raise ValueError(t("dispatch.app.schedule_invalid", operation=repr(sub)))
            snap = self.orch.get_snapshot(rid)
            receipt = "delete_skipped" if sub == "delete" and not res["deleted"] else sub
            return {"text": t(f"dispatch.app.schedule.{receipt}"), "structured": {"action": action, "subaction": sub, "result": res, **snap}}

        if action == "send":
            prompt = str(args.get("prompt") or "").strip()
            explicit = args.get("targets") if isinstance(args.get("targets"), list) and args.get("targets") else None
            dispatched = self.orch.send_message(
                room_id=rid,
                prompt=prompt,
                mode="chat",
                explicit_targets=explicit,
                attachment_ids=args.get("attachment_ids"), reserved_request=reserved_request,
                wait_seconds=0,
            )
            snap_rid = str(dispatched.get("room_id") or rid) if dispatched.get("forked_room") else rid
            snap = self.orch.get_snapshot(snap_rid)
            return {"text": t("dispatch.app.sent", run=dispatched["run_id"]), "structured": {"action": action, **dispatched, **snap}}

        raise ValueError(t("dispatch.app.action_invalid", action=repr(action)))

    def handle_rpc(self, message: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        method = message.get("method")
        if "id" not in message:
            return None
        msg_id = message.get("id")
        params = message.get("params") or {}
        if not isinstance(params, dict):
            params = {}

        if method == "initialize":
            requested = str(params.get("protocolVersion") or "")
            proto = requested if requested in _SUPPORTED_PROTOCOLS else _SUPPORTED_PROTOCOLS[0]
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": {
                    "protocolVersion": proto,
                    "capabilities": {"tools": {}, "resources": {}},
                    "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
                },
            }
        if method == "ping":
            return {"jsonrpc": "2.0", "id": msg_id, "result": {}}
        if method == "tools/list":
            return {"jsonrpc": "2.0", "id": msg_id, "result": {"tools": TOOLS}}
        if method == "resources/list":
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": {
                    "resources": [
                        {
                            "uri": APP_URI,
                            "name": "Concile Multi-Provider Chat",
                            "description": "Full-page multi-provider group chat in Antigravity sidebar.",
                            "mimeType": MIME_MCP_APP,
                            "_meta": {"ui": {"prefersBorder": False}},
                        }
                    ]
                },
            }
        if method == "resources/templates/list":
            return {"jsonrpc": "2.0", "id": msg_id, "result": {"resourceTemplates": []}}
        if method == "resources/read":
            self.warm_catalog()
            uri = str(params.get("uri") or "")
            if uri != APP_URI:
                return {
                    "jsonrpc": "2.0",
                    "id": msg_id,
                    "error": {"code": -32602, "message": f"Unknown resource URI: {uri}"},
                }
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": {
                    "contents": [
                        {
                            "uri": APP_URI,
                            "mimeType": MIME_MCP_APP,
                            "text": load_app_html(),
                            "_meta": {"ui": {"prefersBorder": False}},
                        }
                    ]
                },
            }
        if method == "prompts/list":
            return {"jsonrpc": "2.0", "id": msg_id, "result": {"prompts": []}}
        if method == "tools/call":
            name = str(params.get("name") or "")
            arguments = params.get("arguments") or {}
            if not isinstance(arguments, dict):
                arguments = {}
            handler = self._handlers.get(name)
            if handler is None:
                return {
                    "jsonrpc": "2.0",
                    "id": msg_id,
                    "error": {"code": -32602, "message": f"Unknown tool: {name}"},
                }
            try:
                out = handler(arguments)
                text = redact_text(str(out.get("text") or ""))
                structured = out.get("structured") or {}
                if not out.get("pre_redacted"):
                    structured = redact_nested(structured)
                return {
                    "jsonrpc": "2.0",
                    "id": msg_id,
                    "result": {
                        "content": [{"type": "text", "text": text}],
                        "structuredContent": structured,
                        "isError": bool(out.get("is_error")),
                    },
                }
            except Exception as exc:
                err_msg = redact_text(str(exc))
                return {
                    "jsonrpc": "2.0",
                    "id": msg_id,
                    "result": {
                        "content": [{"type": "text", "text": json.dumps({"error": err_msg})}],
                        "structuredContent": {"error": err_msg},
                        "isError": True,
                    },
                }
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "error": {"code": -32601, "message": f"Method not found: {method}"},
        }


_LOOPBACK_HOSTS = ("127.0.0.1", "localhost", "::1")


def _is_loopback_origin(origin: str, *, bound_port: Optional[int] = None) -> bool:
    if not origin:
        return False
    try:
        parsed = urlparse(origin.strip())
        if parsed.scheme != "http" or parsed.hostname not in _LOOPBACK_HOSTS:
            return False
        if parsed.username is not None or parsed.password is not None:
            return False
        if parsed.path not in ("", "/") or parsed.query or parsed.fragment:
            return False
        if bound_port is not None:
            eff_port = parsed.port if parsed.port is not None else 80
            if eff_port != int(bound_port):
                return False
        return True
    except Exception:
        return False


def _is_loopback_host_header(host_header: str, *, bound_port: Optional[int] = None) -> bool:
    """DNS-rebinding & port-binding guard: Host must name the exact loopback endpoint."""
    if not host_header:
        return False
    try:
        parsed = urlparse(f"http://{host_header.strip()}")
        if parsed.hostname not in _LOOPBACK_HOSTS:
            return False
        if parsed.username is not None or parsed.password is not None:
            return False
        if parsed.path not in ("", "/") or parsed.query or parsed.fragment:
            return False
        if bound_port is not None:
            eff_port = parsed.port if parsed.port is not None else 80
            if eff_port != int(bound_port):
                return False
        return True
    except Exception:
        return False


_HTTP_CSP = (
    "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
    "img-src data: blob:; font-src data:; connect-src 'self'; base-uri 'none'; form-action 'none'"
)


def _dumps_compact(payload: Any) -> bytes:
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def make_http_server(srv: ConcileServer, *, host: str = "127.0.0.1", port: int = 8787) -> http.server.ThreadingHTTPServer:
    """Build (but do not start) the loopback HTTP bridge server with D6 auth guards."""
    if host not in _LOOPBACK_HOSTS:
        raise ValueError(f"Refusing non-loopback HTTP bind host: {host!r}")

    class _ConcileHTTPHandler(http.server.BaseHTTPRequestHandler):
        # HTTP/1.1 keep-alive: the UI polls several times per second; reusing the TCP connection
        # avoids a connect + new handler thread per request. Every response sets Content-Length.
        protocol_version = "HTTP/1.1"
        timeout = 45  # idle keep-alive sockets release their thread (long-polls are <= 25 s)
        server_version = f"Concile/{SERVER_VERSION}"

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _bound_port(self) -> int:
            try:
                return int(self.server.server_address[1])
            except Exception:
                return int(port)

        def _send_bytes(self, code: int, raw: bytes, content_type: str, extra: Optional[Dict[str, str]] = None) -> None:
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("X-Content-Type-Options", "nosniff")
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            if self.close_connection:
                self.send_header("Connection", "close")
            self.end_headers()
            if raw and self.command != "HEAD":
                self.wfile.write(raw)

        def _send_json(
            self,
            code: int,
            payload: Dict[str, Any],
            *,
            close: bool = False,
            extra: Optional[Dict[str, str]] = None,
        ) -> None:
            if close:
                self.close_connection = True
            headers = {"Cache-Control": "no-store"}
            if extra:
                headers.update(extra)
            self._send_bytes(code, _dumps_compact(payload), "application/json; charset=utf-8", headers)

        def _host_ok(self) -> bool:
            if _is_loopback_host_header(self.headers.get("Host", ""), bound_port=self._bound_port()):
                return True
            self._send_json(403, {"error": "Forbidden host."}, close=True)
            return False

        def _extract_session_token(self) -> str:
            raw_cookie = self.headers.get("Cookie", "")
            if raw_cookie:
                target_name = f"concile_session_{self._bound_port()}"
                for pair in raw_cookie.split(";"):
                    if "=" not in pair:
                        continue
                    cname, cval = pair.split("=", 1)
                    if cname.strip() == target_name:
                        cleaned = cval.strip().strip('"')
                        if cleaned:
                            return cleaned
            hdr_tok = (self.headers.get("X-Concile-Session") or "").strip()
            return hdr_tok

        def _drain_small_body(self) -> bool:
            """Consume small unread POST bodies so HTTP/1.1 keep-alive connections stay aligned."""
            try:
                length = int(self.headers.get("Content-Length") or "0")
            except ValueError:
                return False
            if length <= 0:
                return True
            if length > 2_000_000:
                return False
            try:
                self.rfile.read(length)
                return True
            except Exception:
                return False

        def _read_json_body(self, max_bytes: int = 2_000_000) -> Optional[Dict[str, Any]]:
            try:
                length = int(self.headers.get("Content-Length") or "0")
            except ValueError:
                length = -1
            if length <= 0 or length > max_bytes:
                self._send_json(400, {"error": "Invalid request body size."}, close=True)
                return None
            try:
                body = json.loads(self.rfile.read(length).decode("utf-8", errors="replace"))
            except Exception as exc:
                self._send_json(400, {"error": f"Invalid JSON: {exc}"})
                return None
            if not isinstance(body, dict):
                self._send_json(400, {"error": "Request body must be a JSON object."})
                return None
            return body

        def do_HEAD(self) -> None:  # noqa: N802
            self.do_GET()

        def do_GET(self) -> None:  # noqa: N802
            if not self._host_ok():
                return
            path = urlparse(self.path).path
            if path in ("/", "/index.html"):
                entry = _load_app_html_cached()
                etag = str(entry["etag"])
                headers = {
                    "Cache-Control": "no-cache",
                    "ETag": etag,
                    "Referrer-Policy": "no-referrer",
                    # Defense in depth for the browser/Hermes webview: the single-file bundle needs
                    # only inline script/style and same-origin fetch; nothing may load or beacon out.
                    "Content-Security-Policy": _HTTP_CSP,
                }
                inm = self.headers.get("If-None-Match", "")
                if inm and etag in [t.strip() for t in inm.split(",")]:
                    self.send_response(304)
                    for k, v in headers.items():
                        self.send_header(k, v)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                self._send_bytes(200, entry["raw"], "text/html; charset=utf-8", headers)
                return
            if path == "/health":
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "server": SERVER_NAME,
                        "version": SERVER_VERSION,
                        "draining": srv.is_draining(),
                    },
                )
                return
            self._send_json(404, {"error": "Not found"})

        def do_POST(self) -> None:  # noqa: N802
            if not self._host_ok():
                return
            origin = self.headers.get("Origin", "")
            if (not _is_loopback_origin(origin, bound_port=self._bound_port())
                    or origin.lower() != "http://" + self.headers.get("Host", "").lower()):
                self._send_json(403, {"error": "Cross-origin requests are forbidden."}, close=True)
                return
            path = urlparse(self.path).path
            if path not in ("/api/tool", "/api/session/exchange"):
                self._send_json(404, {"error": "Not found"}, close=True)
                return
            ctype = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
            if ctype != "application/json":
                # HTML forms cannot send application/json -> blocks CSRF-style simple requests.
                self._send_json(415, {"error": "Content-Type must be application/json."}, close=True)
                return

            if path == "/api/session/exchange":
                body = self._read_json_body()
                if body is None:
                    return
                cap = body.get("capability")
                exchanged = srv.session_manager.exchange_capability(str(cap or ""), existing_session=self._extract_session_token())
                if exchanged is None:
                    self._send_json(401, {"error": "Invalid, expired, or already used capability."})
                    return
                cookie_val = f"concile_session_{self._bound_port()}={exchanged['session_token']}; HttpOnly; SameSite=Strict; Path=/api/"
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "boot_id": exchanged["boot_id"],
                        "expires_at": exchanged["expires_at"],
                        "session_proof": exchanged["session_proof"],
                    },
                    extra={"Set-Cookie": cookie_val},
                )
                return

            # `/api/tool` requires a valid worker-boot-bound web session (Spec v2 D6).
            token = self._extract_session_token()
            if not srv.session_manager.validate_session(token, self.headers.get("X-Concile-Proof", "")):
                keep_ok = self._drain_small_body()
                self._send_json(
                    401,
                    {
                        "error": "Authentication required. Open Concile via a local host capability link.",
                        "auth_required": True,
                    },
                    close=not keep_ok,
                )
                return

            upload_limit = 4 * ((DEFAULT_MAX_FILE_BYTES + 2) // 3) + 65_536
            body = self._read_json_body(max_bytes=upload_limit)
            if body is None:
                return
            name = str(body.get("name") or "")
            arguments = body.get("arguments") if isinstance(body.get("arguments"), dict) else {}
            rpc_reply = srv.handle_rpc(
                {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": arguments}}
            ) or {}
            if "error" in rpc_reply:
                self._send_json(400, {"isError": True, "error": rpc_reply["error"].get("message", "RPC error")})
                return
            self._send_json(200, rpc_reply.get("result") or {})

    class _Server(http.server.ThreadingHTTPServer):
        daemon_threads = True
        allow_reuse_address = True
        request_queue_size = 64
        _conn_sem = threading.BoundedSemaphore(64)

        def process_request_thread(self, request, client_address):
            try:
                super().process_request_thread(request, client_address)
            finally:
                self._conn_sem.release()

        def process_request(self, request, client_address):
            if not self._conn_sem.acquire(timeout=5.0):
                self.shutdown_request(request)
                return
            try:
                super().process_request(request, client_address)
            except BaseException:
                self._conn_sem.release()
                raise

    if host == "::1":
        _Server.address_family = __import__("socket").AF_INET6
    return _Server((host, int(port)), _ConcileHTTPHandler)


def serve_http(srv: ConcileServer, *, host: str = "127.0.0.1", port: int = 8787) -> int:
    """Serve the exact same Concile UI & tool API over local loopback HTTP (for Hermes Desktop / browser)."""
    httpd = make_http_server(srv, host=host, port=port)
    srv.warm_catalog()
    bound_port = int(httpd.server_address[1])
    url_host = f"[{host}]" if ":" in host and not host.startswith("[") else host
    sys.stderr.write(f"Concile HTTP server listening on http://{url_host}:{bound_port}/\n")
    sys.stderr.flush()
    try:
        httpd.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
    return 0


def _install_sigterm_handler() -> None:
    """Turn SIGTERM into SystemExit so `finally` blocks run and provider process trees are reaped."""
    import signal

    if threading.current_thread() is not threading.main_thread():
        return

    def _on_term(_signum: int, _frame: Any) -> None:
        raise SystemExit(0)

    try:
        signal.signal(signal.SIGTERM, _on_term)
    except (ValueError, OSError):
        pass


def _run_stdio_loop(dispatch_fn: Callable[[Dict[str, Any]], Optional[Dict[str, Any]]]) -> int:
    write_lock = threading.Lock()
    inflight: List[threading.Thread] = []

    def _emit(payload: Dict[str, Any]) -> None:
        encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n"
        with write_lock:
            sys.stdout.write(encoded)
            sys.stdout.flush()

    def _dispatch(msg: Dict[str, Any]) -> None:
        try:
            reply = dispatch_fn(msg)
            if reply is not None:
                _emit(reply)
        except Exception as exc:
            if "id" in msg:
                _emit(
                    {
                        "jsonrpc": "2.0",
                        "id": msg.get("id"),
                        "error": {"code": -32603, "message": redact_text(str(exc))},
                    }
                )

    try:
        for raw in sys.stdin:
            line = raw.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError as exc:
                _emit({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": f"Parse error: {exc}"}})
                continue
            if not isinstance(msg, dict):
                _emit({"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request"}})
                continue
            if msg.get("method") == "tools/call":
                t = threading.Thread(target=_dispatch, args=(msg,), daemon=True)
                t.start()
                inflight = [th for th in inflight if th.is_alive()]
                inflight.append(t)
            else:
                _dispatch(msg)
    finally:
        for th in inflight:
            th.join(timeout=1.5)
    return 0


def _build_local_server(data_dir: Path) -> tuple[ConcileOrchestrator, ConcileServer]:
    db_path = data_dir / "concile.db"
    event_log = EventLog(db_path=db_path)
    orch = ConcileOrchestrator(
        event_log=event_log,
        agy=AgyAdapter(),
        codex=CodexAdapter(approval_bridge_enabled=True),
        claude=ClaudeCodeAdapter(approval_bridge_enabled=True),
        hermes=HermesAdapter(),
    )
    return orch, ConcileServer(orch)


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Concile Multi-Provider Chat MCP-App, Worker & HTTP Server")
    parser.add_argument("--data-dir", dest="data_dir", default="", help="Persistent data directory (default: ~/.concile)")
    parser.add_argument("--worker", action="store_true", help="Run the canonical single-owner UDS worker for data_dir")
    parser.add_argument("--standalone", action="store_true", help="Run in-process (refused if a live worker owns data_dir)")
    parser.add_argument("--status", action="store_true", help="Print live worker status over private UDS")
    parser.add_argument("--drain", action="store_true", help="Put the live worker into draining mode over private UDS")
    parser.add_argument("--http", action="store_true", help="Serve local loopback HTTP bridge for Hermes Desktop / browser")
    parser.add_argument("--host", default="127.0.0.1", help="HTTP bind host (loopback only)")
    parser.add_argument("--port", type=int, default=8787, help="HTTP bind port (default: 8787)")
    parsed, _ = parser.parse_known_args(argv)
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        # JSON-RPC over stdio must be UTF-8 regardless of the host's locale (umlauts, emoji).
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
        except Exception:
            pass

    raw_data_dir = parsed.data_dir or os.environ.get("CONCILE_DATA_DIR") or str(Path.home() / ".concile")
    data_dir = canonical_data_dir(raw_data_dir)
    os.environ["CONCILE_DATA_DIR"] = str(data_dir)
    _install_sigterm_handler()

    if parsed.status:
        try:
            st = WorkerClient(data_dir).call("worker/status", {}, timeout=5.0)
            sys.stdout.write(json.dumps(st, ensure_ascii=False, indent=2) + "\n")
            return 0
        except WorkerError as exc:
            sys.stderr.write(f"Concile worker status failed: {exc}\n")
            return 1

    if parsed.drain:
        try:
            st = WorkerClient(data_dir).call("worker/drain", {}, timeout=5.0)
            sys.stdout.write(json.dumps(st, ensure_ascii=False, indent=2) + "\n")
            return 0
        except WorkerError as exc:
            sys.stderr.write(f"Concile worker drain failed: {exc}\n")
            return 1

    if parsed.worker or parsed.standalone or parsed.http:
        try:
            owner_fd = acquire_owner_lock(data_dir, "standalone" if parsed.standalone else "worker")
        except WorkerAlreadyRunningError as busy:
            if parsed.http and not parsed.worker and not parsed.standalone:
                try:
                    client = WorkerClient(data_dir)
                    res = client.call("worker/ensure_http", {"host": parsed.host, "port": parsed.port}, timeout=10.0)
                    sys.stderr.write(f"Concile worker HTTP active on {res['http_url']}\n")
                    return 0
                except WorkerError as exc:
                    sys.stderr.write(f"{exc}\n")
            else:
                sys.stderr.write(f"{busy}\n")
            return 2
        try:
            orch, srv = _build_local_server(data_dir)
            try:
                if parsed.standalone:
                    orch.recover_before_dispatch()
                    orch.scheduler.start()
                    if parsed.http:
                        minted = srv.session_manager.mint_capability(ttl_seconds=300.0)
                        url_host = f"[{parsed.host}]" if ":" in parsed.host and not parsed.host.startswith("[") else parsed.host
                        sys.stderr.write(f"Concile standalone bootstrap URL: http://{url_host}:{parsed.port}/#cap={minted['capability']}\n")
                        sys.stderr.flush()
                        return serve_http(srv, host=parsed.host, port=parsed.port)
                    return _run_stdio_loop(srv.handle_rpc)
                worker = WorkerServer(
                    data_dir, srv, owner_fd=owner_fd,
                    http_host=parsed.host if parsed.http else None,
                    http_port=parsed.port if parsed.http else None,
                )
                return worker.serve_forever()
            finally:
                orch.close()
        finally:
            os.close(owner_fd)

    # Default MCP-stdio mode (`concile_server.py --data-dir <dir>`):
    # Transparent thin proxy over the canonical detached UDS worker (Spec v2 D1).
    try:
        ensure_worker_running(data_dir)
    except (WorkerIncompatibleError, WorkerError) as exc:
        sys.stderr.write(f"Concile worker unavailable: {exc}\n")
        return 2

    client = WorkerClient(data_dir)

    def _proxy_rpc(msg: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        if str(msg.get("method") or "").startswith(("worker/", "auth/")):
            if "id" not in msg:
                return None
            return {"jsonrpc": "2.0", "id": msg["id"], "error": {
                "code": -32601, "message": "This method is private to the worker."}}
        raw_params = msg.get("params")
        params = raw_params if isinstance(raw_params, dict) else {}
        tool_name = str(params.get("name") or "")
        is_dispatch = msg.get("method") == "tools/call" and tool_name == "concile_app_dispatch"
        is_readonly_tool = msg.get("method") == "tools/call" and tool_name in {"concile_app_state", "concile_app_catalog"}
        timeout = 180.0
        args: Dict[str, Any] = {}
        if is_dispatch:
            raw_args = params.get("arguments")
            args = dict(raw_args) if isinstance(raw_args, dict) else {}
            try:
                timeout += _workflow_wait_seconds(args)
            except ValueError:
                # Forward invalid input so the worker can journal its rejection.
                pass
            request_id = args.get("client_request_id")
            if request_id is None or (isinstance(request_id, str) and not request_id.strip()):
                args["client_request_id"] = uuid.uuid4().hex
            msg = {**msg, "params": {**params, "arguments": args}}
        try:
            return client.forward_rpc(msg, timeout=timeout)
        except WorkerError:
            # The worker may have committed before its response was lost.
            # Recover the dispatch receipt without sending a second mutation.
            ensure_worker_running(data_dir)
            if is_dispatch:
                lookup = {
                    "action": "request_status", "client_request_id": args["client_request_id"],
                    "room_id": args.get("room_id"),
                }
                return client.forward_rpc({**msg, "params": {**params, "arguments": lookup}}, timeout=180.0)
            if not is_readonly_tool and msg.get("method") not in {
                "ping", "initialize", "tools/list", "resources/list", "resources/templates/list", "resources/read", "prompts/list"
            }:
                raise WorkerError("The worker response was lost. The outcome is unknown.")
            return client.forward_rpc(msg, timeout=180.0)

    return _run_stdio_loop(_proxy_rpc)


if __name__ == "__main__":
    raise SystemExit(main())
