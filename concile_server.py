#!/usr/bin/env python3
"""Concile MCP Apps Server & CLI — Multi-Provider Agent Group Chat (SEP-1865)."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sqlite3
import sys
import threading
import time
import uuid
from collections import OrderedDict
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

_REPO_ROOT = Path(__file__).resolve().parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from concile.agy_adapter import AgyAdapter
from concile.catalog_service import compact_catalog_payload
from concile.claude_adapter import ClaudeCodeAdapter
from concile.compact_poll import QuestionBase
from concile.codex_adapter import CodexAdapter
from concile.db_maintenance import BackupVerificationError, MaintenanceRefusedError, backup, maintenance
from concile.db_schema import DatabaseNewerError, MigrationError, migrate_database
from concile.event_log import EventLog
from concile.execution_ledger import DedupConflictError, DedupScopeError, GLOBAL_REQUEST_SCOPE
from concile.hermes_adapter import HermesAdapter
from concile.i18n import error_text, t, use_locale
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
from concile.http_transport import (  # noqa: F401 (re-exported)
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
from concile import jsonrpc
from concile.log import get_logger, setup_logging, shutdown_logging
from concile.mcp_protocol import (
    APP_URI,
    MIME_MCP_APP,
    SUPPORTED_PROTOCOL_VERSIONS,
    TOOLS,
    UI_RESOURCE,
    initialize_result,
)
from concile.dispatch_models import DispatchInputError, DispatchRequest, WorkflowActionRequest, parse_request
from concile.server_dispatch import (  # noqa: F401 (re-exported)
    DISPATCH_ACTIONS,
    ServerDispatchMixin,
)

logger = get_logger("concile.server")

# Re-exported protocol surface (tests and external callers import these from `concile_server`).
_SUPPORTED_PROTOCOLS = tuple(SUPPORTED_PROTOCOL_VERSIONS)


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
        self._question_base: Optional[QuestionBase] = None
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
                logger.debug("background catalog warm-up failed", exc_info=True)

    def _log_change_token(self) -> str:
        token_fn = getattr(self.orch.log, "change_token", None)
        return str(token_fn()) if token_fn is not None else f"t{time.monotonic_ns()}"

    def _catalog_revision(self) -> str:
        rev_fn = getattr(self.orch, "catalog_revision", None)
        if callable(rev_fn):
            try:
                return str(rev_fn() or "")
            except Exception:
                logger.debug("catalog revision lookup failed", exc_info=True)
                return ""
        return ""

    def _state_token(self) -> str:
        log_token = self._log_change_token()
        cat_rev = self._catalog_revision()
        return f"{log_token}:{cat_rev}" if cat_rev else log_token

    def _tool_open(self, args: Dict[str, Any]) -> Dict[str, Any]:
        self.warm_catalog()
        raw_ws = args.get("workspace")
        ws = str(raw_ws).strip() if isinstance(raw_ws, str) and raw_ws.strip() else None
        req_room = str(args.get("room_id") or "").strip()
        # A project-only launch can create a room. A named room must already exist.
        room = self.orch.open_room(req_room or None, ws)
        snap = self.orch.get_snapshot(room["room_id"], event_limit=100)
        return {
            # Preserve the resolved target even on hosts that forward only text to the view.
            "text": json.dumps({"room_id": room["room_id"]}),
            "structured": snap,
        }

    def _tool_app_state(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """Live snapshot with optional change-token short-circuit and long-poll.

        Backwards compatible: callers that omit `known_version` always get a full/incremental
        snapshot exactly as before (plus an additive `state_version` field). Callers echoing the
        last `state_version` get a tiny `{"unchanged": true}` reply when nothing moved, and may
        pass `wait_ms` to block until something changes (long-poll).
        """
        req_room = str(args.get("room_id") or "")
        if "work_page" in args or "work_chunk" in args:
            panel = self.orch.catalog.work_page(req_room, args.get("work_page"), args.get("work_chunk", 0))
            # Archive records are redacted before slicing into independent transport fragments.
            return {"text": json.dumps({"work_page": panel["work_page"]}), "structured": panel, "pre_redacted": True}
        return self._room_snapshot(req_room, args)

    def _room_snapshot(self, req_room: str, args: Dict[str, Any]) -> Dict[str, Any]:
        raw_limit = args.get("event_limit")
        limit = 150 if raw_limit is None else max(10, min(int(raw_limit), 300))
        raw_after = args.get("after_seq")
        after_seq = 0 if raw_after is None else max(0, int(raw_after))
        known = str(args.get("known_version") or "")
        known_rooms_hash = str(args.get("known_rooms_hash") or "")
        known_runs_hash = str(args.get("known_runs_hash") or "")
        compact = bool(args.get("compact"))
        try:
            wait_ms = max(0, min(int(args.get("wait_ms") or 0), self._MAX_WAIT_MS))
        except (TypeError, ValueError):
            wait_ms = 0
        prefix = f"{req_room}|{limit}|{after_seq}|{'c' if compact else 'f'}|"

        log_token = self._log_change_token()
        cat_rev = self._catalog_revision()
        token = f"{log_token}:{cat_rev}" if cat_rev else log_token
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
                    log_token = self.orch.log.wait_for_change(log_token, max_wait)
                    cat_rev = self._catalog_revision()
                    token = f"{log_token}:{cat_rev}" if cat_rev else log_token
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
                base = self._question_base
                updated = None
                if compact and req_room and after_seq and known and base is not None:
                    updated = base.advance(self.orch, req_room, after_seq, token, prefix, known, self._compact_snapshot)
                # Revalidate after acquiring the lock AND checking live fields. A racing write
                # invalidates the projection, and a waiting tab can reuse a newer cache entry.
                latest = self._state_token()
                if latest != token:
                    updated = None
                    token = latest
                now_build = time.time()
                with self._state_cache_lock:
                    hit2 = self._state_cache.get(cache_key)
                    if hit2 is not None and hit2[0] == token and (hit2[2] is None or hit2[2] > now_build):
                        self._state_cache.move_to_end(cache_key)
                        structured = hit2[1]
                        hit_fresh = True
                if not hit_fresh:
                    if updated is not None:
                        structured = updated.snapshot
                        structured["state_version"] = f"{req_room}|{limit}|{structured['events'][0]['seq']}|c|{token}"
                        earliest_expiry = None
                    else:
                        # A poll for a deleted (or never created) room raises `RoomNotFoundError`; it never recreates it.
                        snap = self.orch.get_snapshot(req_room or None, event_limit=limit, after_seq=after_seq,
                                                      compact_rooms=compact)
                        events = snap.get("events") or []
                        # Version encodes the cursor the client will send next; a possibly truncated
                        # incremental page keeps the request cursor so the client fetches the remainder.
                        truncated = after_seq > 0 and len(events) >= limit
                        next_cursor = after_seq if truncated or not events else max(after_seq, int(events[-1]["seq"]))
                        if compact:
                            self._compact_snapshot(snap, events)
                        structured = redact_nested(snap)
                        # Versions are always scoped to the RESOLVED room so the follow-up poll (which names
                        # that room explicitly) can be answered with `unchanged` right away.
                        resolved_room = str((snap.get("room") or {}).get("room_id") or req_room)
                        structured["state_version"] = f"{resolved_room}|{limit}|{next_cursor}|{'c' if compact else 'f'}|{token}"
                        rooms_json = json.dumps(structured.get("rooms") or [], sort_keys=True, ensure_ascii=False).encode("utf-8")
                        structured["rooms_hash"] = hashlib.sha1(rooms_json).hexdigest()[:16]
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
                        updated = None
                        if compact and req_room and not truncated and isinstance(self.orch.log, EventLog):
                            updated = QuestionBase.seed(self.orch.log, token, snap, structured, rooms_json)
                    with self._state_cache_lock:
                        if compact and req_room:
                            self._question_base = updated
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

    @staticmethod
    def _compact_snapshot(snap: Dict[str, Any], events: list) -> None:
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

    def _tool_app_catalog(self, args: Dict[str, Any]) -> Dict[str, Any]:
        cat = self.orch.get_catalog(
            force_refresh=bool(args.get("force_refresh")),
            locale=args.get("locale") if isinstance(args.get("locale"), str) else None,
            room_id=args.get("room_id") if isinstance(args.get("room_id"), str) else None,
        )
        if bool(args.get("compact")):
            cat = compact_catalog_payload(cat)
        return {"text": t("dispatch.app.catalog", cat.get("locale")), "structured": cat}

    def _tool_app_dispatch(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """`concile_app_dispatch`: read the envelope, parse the payload once into its typed request, then journal
        and run it (a payload the validator refuses is journaled as `failed` under its request id)."""
        payload = dict(args)
        locale = self.orch.effective_locale()
        action = str(payload.get("action") or "").strip().lower()
        if not action:
            raise ValueError(t("dispatch.app.action_required", locale))
        try:
            scope = validate_id(payload.get("room_id"), "room_id") or GLOBAL_REQUEST_SCOPE
        except ValueError as error:
            raise ValueError(t("dispatch.app.id_invalid", locale, field="room_id")) from error
        try:
            request_id = validate_request_id(payload.pop("client_request_id", None))
        except ValueError as error:
            raise ValueError(t("dispatch.app.id_invalid", locale, field="client_request_id")) from error
        try:
            with use_locale(locale):
                request, refusal = self._parse_dispatch(action, args)
                if action == "request_status":
                    if refusal is not None:
                        raise refusal
                    record = self.orch.ledger.get_request(request_id, scope_room_id=scope)
                    if record is None:
                        raise ValueError(t("request.no_outcome", request_id=request_id))
                    return self._dispatch_receipt(record)
                with self._admission.admit(while_draining=self._allowed_during_drain(action, request)) as allowed:
                    if not allowed:
                        if request_id:
                            record = self.orch.ledger.get_request(request_id, scope_room_id=scope)
                            if record:
                                self.orch.ledger.reserve_request(request_id, scope_room_id=scope, action=action,
                                                                 payload=payload)
                                return self._dispatch_receipt(record)
                        raise RuntimeError(t("dispatch.app.draining"))
                    reply = self._journaled_dispatch(payload, request, refusal, request_id, scope, action)
                if isinstance(request, WorkflowActionRequest) and request.wait_seconds and not reply.get("is_error"):
                    self._wait_for_workflow_result(reply, request)
                return reply
        except DedupScopeError as error:
            raise DedupScopeError(t("dispatch.app.request_scope", locale, request_id=request_id, room=scope)) from error
        except DedupConflictError as error:
            raise DedupConflictError(t("dispatch.app.request_conflict", locale, request_id=request_id)) from error

    @staticmethod
    def _parse_dispatch(action: str, args: Dict[str, Any]) -> Tuple[Optional[DispatchRequest], Optional[DispatchInputError]]:
        """The typed request, or the validator's refusal (journaled as `failed` before any write)."""
        try:
            return parse_request(action, args), None
        except DispatchInputError as refusal:
            return None, refusal

    def handle_rpc(self, message: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """Handle one MCP JSON-RPC message (requests answered, notifications/responses ignored)."""
        if jsonrpc.is_response(message) or "id" not in message:
            # Client responses and notifications (`notifications/initialized`, `notifications/cancelled`, ...)
            # need no reply.
            return None
        method = message.get("method")
        msg_id = message.get("id")
        if not isinstance(method, str):
            return jsonrpc.err(msg_id, jsonrpc.INVALID_REQUEST, "Invalid Request")
        params = message.get("params") or {}
        if not isinstance(params, dict):
            params = {}

        if method == "initialize":
            return jsonrpc.ok(msg_id, initialize_result(params))
        if method == "ping":
            return jsonrpc.ok(msg_id, {})
        if method == "tools/list":
            return jsonrpc.ok(msg_id, {"tools": TOOLS})
        if method == "resources/list":
            return jsonrpc.ok(msg_id, {"resources": [UI_RESOURCE]})
        if method == "resources/templates/list":
            return jsonrpc.ok(msg_id, {"resourceTemplates": []})
        if method == "resources/read":
            self.warm_catalog()
            uri = str(params.get("uri") or "")
            if uri != APP_URI:
                return jsonrpc.err(msg_id, jsonrpc.RESOURCE_NOT_FOUND, f"Resource not found: {uri}", {"uri": uri})
            content = {
                "uri": APP_URI,
                "mimeType": MIME_MCP_APP,
                "text": load_app_html(),
                "_meta": UI_RESOURCE["_meta"],
            }
            return jsonrpc.ok(msg_id, {"contents": [content]})
        if method == "prompts/list":
            return jsonrpc.ok(msg_id, {"prompts": []})
        if method == "tools/call":
            return self._handle_tool_call(msg_id, params)
        return jsonrpc.err(msg_id, jsonrpc.METHOD_NOT_FOUND, f"Method not found: {method}")

    def _error_message(self, exc: Exception) -> str:
        """User-facing text of a failed tool call: a catalog error (`i18n.keyed_error`) in the stored locale."""
        if not getattr(exc, "i18n_key", ""):
            return str(exc)
        try:
            locale = self.orch.effective_locale()
        except Exception:
            logger.debug("could not read the locale for a tool error; using the environment's", exc_info=True)
            locale = None
        return error_text(exc, locale)

    def _handle_tool_call(self, msg_id: Any, params: Dict[str, Any]) -> Dict[str, Any]:
        name = str(params.get("name") or "")
        arguments = params.get("arguments") or {}
        if not isinstance(arguments, dict):
            arguments = {}
        handler = self._handlers.get(name)
        if handler is None:
            return jsonrpc.err(msg_id, jsonrpc.INVALID_PARAMS, f"Unknown tool: {name}")
        try:
            out = handler(arguments)
        except Exception as exc:
            # Tool execution failures are reported in-band (`isError`) so the caller can show them.
            logger.debug("tool %s failed", name, exc_info=True)
            err_msg = redact_text(self._error_message(exc))
            return jsonrpc.ok(msg_id, {
                "content": [{"type": "text", "text": json.dumps({"error": err_msg})}],
                "structuredContent": {"error": err_msg},
                "isError": True,
            })
        text = redact_text(str(out.get("text") or ""))
        structured = out.get("structured") or {}
        if not out.get("pre_redacted"):
            structured = redact_nested(structured)
        return jsonrpc.ok(msg_id, {
            "content": [{"type": "text", "text": text}],
            "structuredContent": structured,
            "isError": bool(out.get("is_error")),
        })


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
        logger.debug("could not install the SIGTERM handler", exc_info=True)


_STDIO_MAX_CONCURRENT_CALLS = 32
_STDIO_SHUTDOWN_GRACE_S = 3.0


def _run_stdio_loop(dispatch_fn: Callable[[Dict[str, Any]], Optional[Dict[str, Any]]]) -> int:
    """Newline-delimited JSON-RPC over stdio.

    * `tools/call` runs on a bounded thread pool (long polls / dispatches never block the reader).
    * Everything else is answered inline, preserving request order for lifecycle methods.
    * A closed stdout (host went away) stops the loop instead of crashing worker threads.
    """
    import concurrent.futures

    write_lock = threading.Lock()
    stdout_closed = threading.Event()
    pool = concurrent.futures.ThreadPoolExecutor(
        max_workers=_STDIO_MAX_CONCURRENT_CALLS, thread_name_prefix="concile-stdio"
    )

    def _emit(payload: Dict[str, Any]) -> None:
        if stdout_closed.is_set():
            return
        encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n"
        with write_lock:
            try:
                sys.stdout.write(encoded)
                sys.stdout.flush()
            except (BrokenPipeError, ValueError, OSError):
                stdout_closed.set()

    def _dispatch(msg: Dict[str, Any]) -> None:
        try:
            reply = dispatch_fn(msg)
        except Exception as exc:
            logger.warning("unhandled error while dispatching %s", msg.get("method"), exc_info=True)
            reply = (
                jsonrpc.err(msg.get("id"), jsonrpc.INTERNAL_ERROR, redact_text(str(exc))) if "id" in msg else None
            )
        if reply is not None:
            _emit(reply)

    try:
        for raw in sys.stdin:
            if stdout_closed.is_set():
                break
            line = raw.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError as exc:
                _emit(jsonrpc.err(None, jsonrpc.PARSE_ERROR, f"Parse error: {exc}"))
                continue
            if not isinstance(msg, dict):
                _emit(jsonrpc.err(None, jsonrpc.INVALID_REQUEST, "Invalid Request"))
                continue
            if msg.get("method") == "tools/call":
                try:
                    pool.submit(_dispatch, msg)
                except RuntimeError:  # pool already shut down
                    logger.debug("stdio dispatch pool already shut down; stopping the read loop", exc_info=True)
                    break
            else:
                _dispatch(msg)
    finally:
        pool.shutdown(wait=False)
        deadline = time.monotonic() + _STDIO_SHUTDOWN_GRACE_S
        for th in list(getattr(pool, "_threads", ())):
            th.join(timeout=max(0.0, deadline - time.monotonic()))
    return 0


def _with_request_id(reply: Optional[Dict[str, Any]], request: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Guarantee the host sees its own request id (never `null`) on every proxied reply."""
    if reply is not None and "id" in request and reply.get("id") != request["id"]:
        reply = {**reply, "id": request["id"]}
    return reply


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


def _database_command(parsed: argparse.Namespace, data_dir: Path) -> Optional[int]:
    """Run `--backup` / `--maintenance [--vacuum] [--reredact-events]`; the exit code, or None for other commands."""
    if parsed.vacuum and not parsed.maintenance:
        sys.stderr.write("Concile: --vacuum requires --maintenance\n")
        return 2
    if parsed.reredact_events and not parsed.maintenance:
        sys.stderr.write("Concile: --reredact-events requires --maintenance\n")
        return 2
    if parsed.backup and parsed.maintenance:
        sys.stderr.write("Concile: run --backup and --maintenance one after the other\n")
        return 2
    if not (parsed.backup or parsed.maintenance):
        return None
    # Exit codes: 0 ok, 1 failed (integrity failure, unverifiable backup), 2 refused (no database, owner busy,
    # database newer than this Concile version).
    command = "backup" if parsed.backup else "maintenance"
    try:
        if parsed.backup:
            path = backup(data_dir)
            result: Dict[str, Any] = {"ok": True, "backup_path": str(path), "size_bytes": path.stat().st_size}
        else:
            result = maintenance(data_dir, vacuum=parsed.vacuum, reredact_events=parsed.reredact_events)
    except MaintenanceRefusedError as exc:
        sys.stderr.write(f"Concile database {command} refused: {exc}\n")
        return 2
    except DatabaseNewerError as exc:
        logger.error("%s", exc)
        sys.stderr.write(f"Concile database {command} refused: {exc.localized()}\n")
        return 2
    except (BackupVerificationError, MigrationError, WorkerError, OSError, sqlite3.DatabaseError) as exc:
        logger.debug("database %s failed", command, exc_info=True)
        sys.stderr.write(f"Concile database {command} failed: {exc}\n")
        return 1
    sys.stdout.write(json.dumps(result, ensure_ascii=False, indent=2) + "\n")
    return 0 if result["ok"] else 1


def _worker_control_command(flag: str, data_dir: Any) -> int:
    """`--drain` / `--undrain` / `--shutdown`: 0 done, 1 worker unreachable, 2 shutdown refused (worker busy)."""
    try:
        st = WorkerClient(data_dir).call(f"worker/{flag}", {}, timeout=5.0)
    except WorkerError as exc:
        sys.stderr.write(f"Concile worker {flag} failed: {exc}\n")
        return 1
    sys.stdout.write(json.dumps(st, ensure_ascii=False, indent=2) + "\n")
    if flag == "shutdown" and not st.get("stopping"):
        sys.stderr.write(_shutdown_refused_message(st) + "\n")
        return 2
    return 0


def _shutdown_refused_message(status: Dict[str, Any]) -> str:
    """Why `--shutdown` left the worker running: it stays draining (refuses new runs) until stopped or undrained."""
    blockers = [f"{int(status.get('active_run_count') or 0)} active run(s)",
                f"{int(status.get('active_goal_count') or 0)} active goal(s)"]
    if status.get("scheduler_running"):
        blockers.append("scheduler still running")
    goals = ", ".join(f"{g.get('goal_id')} ({g.get('status')})" for g in status.get("active_goals") or [])
    return ("Concile worker did not stop: " + ", ".join(blockers) + (f" [{goals}]" if goals else "")
            + ". It stays draining and refuses new runs: repeat --shutdown once it is idle, or run --undrain to resume.")


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Concile Multi-Provider Chat MCP-App, Worker & HTTP Server")
    parser.add_argument("--data-dir", dest="data_dir", default="", help="Persistent data directory (default: ~/.concile)")
    parser.add_argument("--worker", action="store_true", help="Run the canonical single-owner UDS worker for data_dir")
    parser.add_argument("--standalone", action="store_true", help="Run in-process (refused if a live worker owns data_dir)")
    parser.add_argument("--status", action="store_true", help="Print live worker status over private UDS")
    parser.add_argument("--drain", action="store_true", help="Put the live worker into draining mode over private UDS")
    parser.add_argument("--undrain", action="store_true", help="Leave draining mode and accept mutations again")
    parser.add_argument("--shutdown", action="store_true", help=("Drain the live worker and stop it if it is idle; if busy it stays draining "
                              "(exit 2): repeat once idle, or --undrain"))
    parser.add_argument("--backup", action="store_true", help="Write a verified database backup (works while the worker runs)")
    parser.add_argument("--maintenance", action="store_true",
                        help="Check integrity and optimize the database (refused while a worker owns data_dir)")
    parser.add_argument("--vacuum", action="store_true", help="With --maintenance: VACUUM and switch to auto_vacuum=INCREMENTAL")
    parser.add_argument("--reredact-events", dest="reredact_events", action="store_true",
                        help="With --maintenance: back up, then apply today's redaction to stored events")
    parser.add_argument("--http", action="store_true", help="Serve local loopback HTTP bridge for Hermes Desktop / browser")
    parser.add_argument("--host", default="127.0.0.1", help="HTTP bind host (loopback only)")
    parser.add_argument("--port", type=int, default=8787, help="HTTP bind port (default: 8787)")
    parsed, unknown = parser.parse_known_args(argv)
    if unknown:
        # Hosts may append arguments we do not know; never ignore a mistyped flag silently.
        sys.stderr.write(f"Concile: ignoring unknown arguments: {' '.join(unknown)}\n")
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        # JSON-RPC over stdio must be UTF-8 regardless of the host's locale (umlauts, emoji).
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
        except Exception:
            logger.debug("could not reconfigure a standard stream to UTF-8", exc_info=True)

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

    for flag in ("drain", "undrain", "shutdown"):
        if getattr(parsed, flag):
            return _worker_control_command(flag, data_dir)

    db_exit = _database_command(parsed, data_dir)
    if db_exit is not None:
        return db_exit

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
            if "id" not in msg or jsonrpc.is_response(msg):
                return None
            req_id = msg.get("id")
            method = str(msg.get("method") or "")
            raw_params = msg.get("params")
            params = raw_params if isinstance(raw_params, dict) else {}
            if method == "initialize":
                return jsonrpc.ok(req_id, initialize_result(params, tools_enabled=False))
            if method == "ping":
                return jsonrpc.ok(req_id, {})
            empty = {"tools/list": "tools", "resources/list": "resources",
                     "resources/templates/list": "resourceTemplates", "prompts/list": "prompts"}
            if method in empty:
                return jsonrpc.ok(req_id, {empty[method]: []})
            return jsonrpc.err(req_id, jsonrpc.METHOD_NOT_FOUND, "Concile MCP disabled inside Concile child seat.")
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
            # Only the owner-lock holder writes `<data_dir>/logs/concile.log` (rotation is not
            # multi-process safe); stderr stays the primary sink and captures this refusal too.
            try:
                log_file = setup_logging(data_dir)
            except OSError as exc:
                logger.warning("owner log file disabled, stderr only: %s", exc)
            else:
                logger.info("Concile %s owner started (pid=%d, log=%s)",
                          "standalone" if parsed.standalone else "worker", os.getpid(), log_file)
            try:
                # Schema migrations (backup first) run here, under the owner flock this process holds;
                # every later `EventLog` on this data directory finds the current version and only reads it.
                migrate_database(data_dir / "concile.db", owner_lock_held=True)
            except DatabaseNewerError as exc:
                logger.error("%s", exc)
                sys.stderr.write(f"{exc.localized()}\n")
                return 2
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
            shutdown_logging()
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
            if str(args.get("action") or "").strip().lower() == "workflow_action":
                # Invalid input is forwarded unchanged so the worker journals its rejection.
                wait_request, _refusal = ConcileServer._parse_dispatch("workflow_action", args)
                if isinstance(wait_request, WorkflowActionRequest):
                    timeout += wait_request.wait_budget
            request_id = args.get("client_request_id")
            if request_id is None or (isinstance(request_id, str) and not request_id.strip()):
                args["client_request_id"] = uuid.uuid4().hex
            msg = {**msg, "params": {**params, "arguments": args}}
        try:
            return _with_request_id(client.forward_rpc(msg, timeout=timeout), msg)
        except WorkerError as lost:
            # The worker may have committed before its response was lost.
            # Recover the dispatch receipt without sending a second mutation.
            ensure_worker_running(data_dir)
            if is_dispatch:
                lookup = {
                    "action": "request_status", "client_request_id": args["client_request_id"],
                    "room_id": args.get("room_id"),
                }
                return _with_request_id(
                    client.forward_rpc({**msg, "params": {**params, "arguments": lookup}}, timeout=180.0), msg)
            if not is_readonly_tool and msg.get("method") not in {
                "ping", "initialize", "tools/list", "resources/list", "resources/templates/list", "resources/read", "prompts/list"
            }:
                raise WorkerError("The worker response was lost. The outcome is unknown.") from lost
            return _with_request_id(client.forward_rpc(msg, timeout=180.0), msg)

    return _run_stdio_loop(_proxy_rpc)


if __name__ == "__main__":
    raise SystemExit(main())
