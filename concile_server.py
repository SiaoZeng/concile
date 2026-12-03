#!/usr/bin/env python3
"""Concile MCP Apps Server & CLI — Multi-Provider Agent Group Chat (SEP-1865)."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import threading
import time
import uuid
from collections import OrderedDict
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

_REPO_ROOT = Path(__file__).resolve().parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from concile.agy_adapter import AgyAdapter
from concile.claude_adapter import ClaudeCodeAdapter
from concile.codex_adapter import CodexAdapter
from concile.event_log import EventLog
from concile.execution_ledger import DedupConflictError, DedupScopeError, GLOBAL_REQUEST_SCOPE
from concile.hermes_adapter import HermesAdapter
from concile.i18n import t, use_locale
from concile.orchestrator import ConcileOrchestrator
from concile.redaction import redact_nested, redact_text, validate_id, validate_request_id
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
from concile.http_transport import (  # noqa: E402, F401 (re-exported)
    SERVER_NAME,
    SERVER_VERSION,
    _HTML_CACHE,
    _HTML_CACHE_LOCK,
    _HTTP_CSP,
    _LOOPBACK_HOSTS,
    _MAX_HTML_BYTES,
    _default_html_path,
    _dumps_compact,
    _is_loopback_host_header,
    _is_loopback_origin,
    _load_app_html_cached,
    _missing_bundle_html,
    load_app_html,
    make_http_server,
    serve_http,
)
from concile.server_dispatch import (  # noqa: E402, F401 (re-exported)
    DISPATCH_ACTIONS,
    ServerDispatchMixin,
    _MAX_WORKFLOW_WAIT_SECONDS,
    _workflow_wait_seconds,
)

APP_URI = "ui://concile/app.html"
MIME_MCP_APP = "text/html;profile=mcp-app"
_SUPPORTED_PROTOCOLS = ("2025-03-26", "2024-11-05")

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
                "serial_writers": {"type": "boolean"},
                "mcp_profile": {"type": "string", "enum": ["lean", "full"]},
                "auto_mode": {"type": "string", "enum": ["off", "consensus", "complete"]},
                "auto_max_rounds": {"type": "integer", "minimum": 1, "maximum": 50},
                "auto_compact": {"type": "boolean"},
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




class ConcileServer(ServerDispatchMixin):
    """MCP Apps JSON-RPC server & app state/catalog/dispatch facade."""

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
                        for it in (
                            (structured.get("pending_interactions") or [])
                            + (structured.get("workspace_recovery_interactions") or [])
                        )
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

    # Anti-recursion guard: when Concile spawns a child seat CLI (`agy`, `codex`, `claude`, ...),
    # that child inherits `CONCILE_CHILD_SEAT=1`. If the child CLI still starts this MCP server
    # (default proxy OR `--standalone` stdio), serve an empty passive MCP stub with zero worker/DB connection.
    if (
        not parsed.worker
        and not parsed.http
        and not parsed.status
        and not parsed.drain
        and (os.environ.get("CONCILE_CHILD_SEAT") or "").strip().lower() in ("1", "true", "yes")
    ):
        def _child_noop_rpc(msg: Dict[str, Any]) -> Optional[Dict[str, Any]]:
            if "id" not in msg:
                return None
            req_id = msg.get("id")
            method = str(msg.get("method") or "")
            if method == "initialize":
                raw_params = msg.get("params")
                params = raw_params if isinstance(raw_params, dict) else {}
                req_proto = str(params.get("protocolVersion") or _SUPPORTED_PROTOCOLS[0])
                proto = req_proto if req_proto in _SUPPORTED_PROTOCOLS else _SUPPORTED_PROTOCOLS[0]
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "protocolVersion": proto,
                        "capabilities": {"tools": {}},
                        "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
                    },
                }
            if method == "ping":
                return {"jsonrpc": "2.0", "id": req_id, "result": {}}
            if method == "tools/list":
                return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": []}}
            if method == "resources/list":
                return {"jsonrpc": "2.0", "id": req_id, "result": {"resources": []}}
            if method == "resources/templates/list":
                return {"jsonrpc": "2.0", "id": req_id, "result": {"resourceTemplates": []}}
            if method == "prompts/list":
                return {"jsonrpc": "2.0", "id": req_id, "result": {"prompts": []}}
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32601, "message": "Concile MCP disabled inside Concile child seat."},
            }
        return _run_stdio_loop(_child_noop_rpc)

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
