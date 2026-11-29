"""Multi-provider Concile group-chat orchestrator (Antigravity `agy` + Codex `app-server` + Hermes)."""

from __future__ import annotations

import concurrent.futures
import contextlib
import json
import hashlib
import math
import os
import re
import shlex
import subprocess
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set

from concile.acp_adapter import AcpAdapter, resolve_acp_access_policy
from concile.agy_adapter import AgyAdapter, resolve_agy_access_policy
from concile.attachments import AttachmentStore
from concile.catalog_service import CatalogDiscoveryCache, discover_workspaces
from concile.claude_adapter import ClaudeCodeAdapter, resolve_claude_access_policy
from concile.codex_adapter import CodexAdapter, resolve_codex_access_policy
from concile.codex_recovery import ACTIVE_TURN_STATES, active_goal_turn, goal_turn_lineage, read_codex_turn_pages, validate_turn_history
from concile.event_log import EventLog, VALID_ACCESS_MODES
from concile.execution_ledger import (
    DRAIN_BLOCKING_GOAL_STATUSES,
    ExecutionLedger,
    LeaseConflictError,
    LeaseError,
    LeaseExpiredNeedsRecoveryError,
    StaleInteractionError,
    StaleLeaseOwnerError,
    TERMINAL_GOAL_STATUSES,
    goal_objective_matches,
    seat_lease_key,
    session_lease_key,
)
from concile.hermes_adapter import HermesAdapter, resolve_hermes_access_policy
from concile.i18n import resolve_locale, t, use_locale
from concile.pi_adapter import PiAdapter, resolve_pi_access_policy
from concile.redaction import (
    SessionResumeError,
    TurnCancelledError,
    TurnExecutionError,
    normalize_seat_handle,
    normalize_workspace_path,
    redact_nested,
    redact_text,
)
from concile.scheduler import ConcileScheduler
from concile.slash_commands import (
    AGY_NATIVE_SLASH,
    COMMAND_SPECS_BY_NAME,
    LONG_HORIZON_SLASH,
    SLASH_COMMANDS,
    build_capability_catalog,
    discover_workspace_skills,
    find_embedded_agy_slash,
    format_prompt_for_provider,
    get_slash_commands,
    parse_slash_command,
    read_workspace_skill,
    validate_slash_dispatch,
)
from concile.workflows import WORKFLOW_KINDS, WorkflowEngine, WorkflowError
from concile.workspace_evidence import apply_rewind_patch, capture_workspace_anchor, compare_anchors, detect_git_root, rewind_patch
from concile.worktree_manager import WorktreeError, WorktreeManager

_MENTION_RE = re.compile(r"(?<![A-Za-z0-9_])@([A-Za-z0-9\u4e00-\u9fff][A-Za-z0-9\u4e00-\u9fff._-]{0,63})")

_POS_RE = re.compile(
    r"\b(?:approve|approved|agree|lgtm|safe|yes|recommend(?:ed)?|pass(?:ed|es)?|proceed|zustimm|einverstanden|sinnvoll)\b",
    re.IGNORECASE,
)
_NEG_RE = re.compile(
    r"\b(?:reject|rejected|disagree|block(?:ed|ing)?|unsafe|no|do not|don't|fail(?:s|ed|ure)?|critical bug|vulnerability|widerspruch|riskant|ablehn|dagegen)\b",
    re.IGNORECASE,
)


_ALL_SEATS = frozenset(("all", "alle", "everyone", "全部", "所有"))
_PROVIDER_ALIASES = {"agy": "antigravity", "gemini": "antigravity", "gpt": "codex", "chatgpt": "codex", "openai": "codex"}


def parse_mentions(
    text: str, seat_configs: Sequence[Dict[str, Any]], *, locale: Optional[str] = None, include_disabled: bool = False,
) -> List[Dict[str, Any]]:
    """Resolve each explicit recipient before permitting any dispatch."""
    enabled = [cfg for cfg in seat_configs if cfg.get("enabled")]
    tokens = [match.group(1).lower().rstrip(".") for match in _MENTION_RE.finditer(text or "")]
    if not tokens:
        return enabled
    selected = {}
    by_handle = {cfg["handle"].lower(): cfg for cfg in seat_configs}
    for tok in tokens:
        if tok in _ALL_SEATS:
            selected.update((cfg["handle"], cfg) for cfg in enabled)
            continue
        if tok in by_handle:
            matches = [by_handle[tok]]
        else:
            provider = _PROVIDER_ALIASES.get(tok, tok)
            matches = [cfg for cfg in seat_configs if cfg.get("provider") == provider]
            if not matches:
                for cfg in seat_configs:
                    fields = " ".join(str(cfg.get(k) or "") for k in ("model", "label", "profile")).lower()
                    if tok in re.split(r"[^a-z0-9.]+", fields) or (len(tok) >= 3 and tok in fields):
                        matches.append(cfg)
        if not include_disabled:
            matches = [cfg for cfg in matches if cfg.get("enabled")]
        if len(matches) != 1:
            raise ValueError(t("dispatch.recipient", locale, seat=tok))
        selected[matches[0]["handle"]] = matches[0]
    return list(selected.values())


def detect_dissent(entries: Sequence[Dict[str, Any]], *, locale: Optional[str] = None) -> Dict[str, Any]:
    notes: List[str] = []
    failed = [e["handle"] for e in entries if not e.get("ok", True)]
    succeeded = [e for e in entries if e.get("ok", True) and str(e.get("text") or "").strip()]
    if failed and succeeded:
        notes.append(t("dissent.partial_failure", locale, handles=", ".join(f"@{h}" for h in failed)))
    pos_handles: List[str] = []
    neg_handles: List[str] = []
    for item in succeeded:
        head = str(item.get("text") or "")[:1500]
        pos = len(_POS_RE.findall(head))
        neg = len(_NEG_RE.findall(head))
        if pos > neg and pos >= 1:
            pos_handles.append(item["handle"])
        elif neg > pos and neg >= 1:
            neg_handles.append(item["handle"])
    if pos_handles and neg_handles:
        notes.append(
            t(
                "dissent.divergent",
                locale,
                pos=", ".join(f"@{h}" for h in pos_handles),
                neg=", ".join(f"@{h}" for h in neg_handles),
            )
        )
    return {"detected": bool(notes), "notes": notes}


CATALOG_TTL_SECONDS = 300.0
_CATALOG_PROVIDER_TIMEOUT = 30.0

_ACCESS_MODES: Dict[str, List[Dict[str, str]]] = {
    "antigravity": [
        {"id": "read-only", "label": "Read-Only"},
        {"id": "workspace-edit", "label": "Accept Edits"},
        {"id": "turbo", "label": "Turbo Mode"},
    ],
    "codex": [
        {"id": "read-only", "label": "Read-Only"},
        {"id": "workspace-edit", "label": "Workspace Write"},
        {"id": "full-access", "label": "Full Access"},
    ],
    "claude": [
        {"id": "read-only", "label": "Plan (Read-Only)"},
        {"id": "workspace-edit", "label": "Accept Edits"},
        {"id": "full-access", "label": "Full Access"},
    ],
    "hermes": [
        {"id": "read-only", "label": "Read-Only (Unavailable)"},
        {"id": "workspace-edit", "label": "Workspace Edit (Unavailable)"},
        {"id": "full-access", "label": "Full Access (Yolo)"},
    ],
    "opencode": [
        {"id": "read-only", "label": "Read-Only"},
        {"id": "workspace-edit", "label": "Accept Edits"},
        {"id": "full-access", "label": "Full Access"},
    ],
    "pi": [
        {"id": "read-only", "label": "Read-Only"},
        {"id": "workspace-edit", "label": "Workspace Write"},
        {"id": "full-access", "label": "Full Access"},
    ],
    "acp": [
        {"id": "read-only", "label": "Read-Only"},
        {"id": "workspace-edit", "label": "Accept Edits"},
        {"id": "full-access", "label": "Full Access"},
    ],
}
_PROVIDER_LABELS = {
    "antigravity": "Antigravity (Gemini / Claude)",
    "codex": "ChatGPT / Codex",
    "claude": "Claude Code",
    "hermes": "Hermes Agent",
    "opencode": "OpenCode (ACP)",
    "pi": "Pi Coding Agent (RPC)",
    "acp": "ACP Agent",
}
_ACP_PROVIDERS = ("opencode", "acp", "hermes_acp")
_ACCESS_MODES["hermes_acp"] = _ACCESS_MODES["acp"]
_PROVIDER_LABELS["hermes_acp"] = "Hermes (ACP)"
_DURABLE_GOAL_PROVIDERS = frozenset({"codex", "antigravity", "claude"})


class ConcileOrchestrator:
    """Drives Antigravity, Codex, Claude, Hermes, OpenCode (ACP), Pi (RPC), and ACP agents symmetrically."""

    def __init__(
        self,
        event_log: Optional[EventLog] = None,
        agy: Optional[AgyAdapter] = None,
        codex: Optional[CodexAdapter] = None,
        claude: Optional[ClaudeCodeAdapter] = None,
        hermes: Optional[HermesAdapter] = None,
        *,
        opencode: Optional[AcpAdapter] = None,
        pi: Optional[PiAdapter] = None,
        acp: Optional[AcpAdapter] = None,
        hermes_acp: Optional[AcpAdapter] = None,
        ledger: Optional[ExecutionLedger] = None,
        scheduler: Optional[ConcileScheduler] = None,
        attachments: Optional[AttachmentStore] = None,
        owner_id: Optional[str] = None,
        goal_lifecycle_enabled: bool = True,
        interactive_approvals_enabled: bool = True,
        interaction_ttl_seconds: float = 120.0,
    ) -> None:
        self.log = event_log or EventLog()
        self.ledger = ledger or ExecutionLedger(self.log)
        self._owner_id = owner_id or f"proc_{os.getpid()}_{uuid.uuid4().hex[:8]}"
        self._goal_lifecycle_enabled = bool(goal_lifecycle_enabled)
        self._interactive_approvals_enabled = bool(interactive_approvals_enabled)
        self._interaction_ttl_seconds = max(0.05, float(interaction_ttl_seconds))
        self.agy = agy or AgyAdapter()
        self.codex = codex or CodexAdapter(approval_bridge_enabled=self._interactive_approvals_enabled)
        self.claude = claude or ClaudeCodeAdapter(approval_bridge_enabled=self._interactive_approvals_enabled)
        self.hermes = hermes or HermesAdapter()
        data_dir = self.log.db_path.parent
        notify_commands = lambda _commands: self.log._notify_change()
        self.opencode = opencode or AcpAdapter(
            "opencode",
            on_commands_updated=notify_commands,
            approval_bridge_enabled=self._interactive_approvals_enabled,
        )
        self.pi = pi or PiAdapter(session_dir=str(data_dir / "pi_sessions"))
        self.acp = acp or AcpAdapter(
            "agy_acp",
            on_commands_updated=notify_commands,
            approval_bridge_enabled=self._interactive_approvals_enabled,
        )
        self.hermes_acp = hermes_acp or AcpAdapter("hermes_acp", on_commands_updated=notify_commands, approval_bridge_enabled=self._interactive_approvals_enabled)
        self.worktrees = WorktreeManager(data_dir)
        self.workflows = WorkflowEngine(self.log, self.ledger, resolve_workspace=self._seat_execution_scope)
        self.attachments = attachments or AttachmentStore(data_dir)
        self.scheduler = scheduler or ConcileScheduler(
            self.log,
            self._dispatch_scheduled_job,
            owner_id=self._owner_id,
            check_policy_fn=self._check_schedule_policy,
            check_budget_fn=self._check_schedule_budget,
            provider_schedules_fn=self._provider_schedules,
            journaled_dispatch=True,
        )
        self._interaction_waiters_lock = threading.Lock()
        self._interaction_waiters: Dict[str, tuple[threading.Event, Dict[str, Any]]] = {}
        self._coord_pool = concurrent.futures.ThreadPoolExecutor(max_workers=16, thread_name_prefix="concile-coord")
        self._pool = concurrent.futures.ThreadPoolExecutor(max_workers=24, thread_name_prefix="concile-chat")
        self._run_events: Dict[str, threading.Event] = {}
        self._run_lock = threading.Lock()
        self._seat_locks: Dict[str, threading.Lock] = {}
        self._seat_locks_guard = threading.Lock()
        self._room_cancel_events: Dict[str, List[threading.Event]] = {}
        # In-flight bookkeeping for fast, race-free Stop (local + cross-process).
        self._inflight_runs: Dict[str, Dict[str, Any]] = {}
        self._active_seats: Dict[str, Dict[str, Any]] = {}
        self._cancelled_runs: Set[str] = set()
        self._reconcile_lock = threading.RLock()
        self._observer_stop = threading.Event()
        self._observer_done: Set[threading.Event] = set()
        self._cancel_watcher: Optional[threading.Thread] = None
        self._closed = False
        # Provider catalog cache (parallel load + stale-while-revalidate + background warmup).
        self._catalog_lock = threading.Lock()
        self._catalog_load_lock = threading.Lock()
        self._catalog_providers: Optional[Dict[str, Any]] = None
        self._catalog_ts = 0.0
        self._catalog_refreshing = False
        self._discovery_cache = CatalogDiscoveryCache(ttl_seconds=60.0)

    def _check_schedule_policy(self, sched: Dict[str, Any]) -> tuple[bool, str]:
        room = self.log.get_room(str(sched.get("room_id") or ""))
        if room is None:
            return False, t("scheduler.policy")
        handle = normalize_seat_handle(str(sched.get("seat_handle") or ""))
        cfg = next((c for c in (room.get("seat_configs") or []) if c.get("handle") == handle), None)
        if cfg is None:
            return False, t("scheduler.seat", seat=handle)
        if not cfg.get("enabled"):
            return False, t("scheduler.seat", seat=handle)
        if parse_slash_command(str(sched.get("prompt") or "")):
            return False, t("scheduler.commands")
        cfg_mode = str(cfg.get("access_mode") or room.get("default_access_mode") or "read-only")
        pol = self.resolve_seat_access_policy(str(cfg.get("provider") or ""), cfg_mode)
        if pol.get("blocked"):
            return False, str(pol.get("reason") or t("scheduler.policy"))
        return True, ""

    def _provider_schedules(self, room_id: str, handle: str) -> Sequence[Dict[str, Any]]:
        room = self.log.get_room(room_id) or {}
        cfg = next((c for c in room.get("seat_configs", []) if c["handle"] == handle), {})
        adapter = self.hermes if cfg.get("provider") == "hermes_acp" else self._adapter_for(cfg.get("provider", ""))
        discover = getattr(adapter, "list_native_schedules", None)
        if discover is not None:
            return discover(room_id=room_id, seat_handle=handle, profile=cfg.get("profile") or "")
        if getattr(adapter, "supports_native_scheduler", False):
            raise ValueError(t("scheduler.inventory", self._effective_locale()))
        return []

    def _check_schedule_budget(self, sched: Dict[str, Any]) -> tuple[bool, str]:
        rid = str(sched.get("room_id") or "")
        handle = str(sched.get("seat_handle") or "")
        if rid and handle:
            open_g = self.ledger.get_active_seat_goal(rid, handle)
            if open_g is not None:
                exhausted, detail = self._check_goal_budget_exhausted(open_g)
                if exhausted:
                    return False, t("goal.budget_exhausted", goal_id=open_g["goal_id"], detail=detail)
        budget = sched.get("budget") or {}
        if budget.get("budget_tokens") is not None:
            return False, t("scheduler.tokens")
        if budget.get("budget_usd") is not None:
            room = self.log.get_room(rid) or {}
            provider = next((c["provider"] for c in room.get("seat_configs", []) if c["handle"] == handle), "")
            if provider != "claude":
                return False, t("scheduler.usd")
            if float(budget["budget_usd"]) - float(budget.get("used_usd", 0)) < 0.0001:
                return False, t("scheduler.usd_precision")
        return True, ""

    def _dispatch_scheduled_job(self, sched: Dict[str, Any]) -> Dict[str, Any]:
        budget = sched.get("budget") or {}
        remaining = {key: float(budget["budget_" + key]) - float(budget.get("used_" + key, 0))
                     for key in ("seconds", "usd") if budget.get("budget_" + key) is not None}
        res = self.send_message(
            room_id=str(sched["room_id"]),
            prompt=str(sched["prompt"]),
            explicit_targets=[str(sched["seat_handle"])],
            client_request_id=sched["claim_run_id"],
            scheduled_limits=remaining,
            wait_seconds=0,
        )
        return {"run_id": res["run_id"], "pending_run": True}

    def set_interactive_approvals_enabled(self, enabled: bool) -> Dict[str, Any]:
        """Enable or fail-closed roll back interactive approval/input bridges across adapters (C.1)."""
        flag = bool(enabled)
        self._interactive_approvals_enabled = flag
        for adapter in (self.codex, self.claude, self.agy, self.opencode, self.acp, self.hermes_acp):
            setter = getattr(adapter, "set_approval_bridge_enabled", None)
            if callable(setter):
                try:
                    setter(flag)
                except Exception:
                    pass
        cancelled_ids: List[str] = []
        if not flag:
            cancelled_ids = self.ledger.cancel_interactive_interactions()
            with self._interaction_waiters_lock:
                for iid, (ev, box) in list(self._interaction_waiters.items()):
                    box["response"] = {"decision": "deny", "cancelled": True, "reason": "Interactive bridge disabled"}
                    ev.set()
        return {"enabled": flag, "cancelled_interactions": cancelled_ids}

    def _compute_seat_policy_hash(self, room_id: str, seat_handle: str, *, room=None) -> str:
        """Stable SHA-256 fingerprint of a seat's effective access policy + workspace (detects policy drift)."""
        room = self.log.get_room(room_id) if room is None else room
        if room is None:
            return ""
        handle_norm = normalize_seat_handle(seat_handle)
        cfg = next((c for c in (room.get("seat_configs") or []) if c.get("handle") == handle_norm), None)
        if cfg is None or not cfg.get("enabled"):
            return ""
        cfg_mode = str(cfg.get("access_mode") or room.get("default_access_mode") or "read-only")
        try:
            cwd, effective_mode = self._seat_execution_scope(room, cfg)
        except (ValueError, WorktreeError, OSError):
            return ""
        pol = self.resolve_seat_access_policy(str(cfg.get("provider") or ""), effective_mode)
        material = {
            "provider": str(cfg.get("provider") or ""),
            "profile": str(cfg.get("profile") or ""),
            "configured": cfg_mode,
            "plan_mode": bool(cfg.get("plan_mode")),
            "extra_dirs": sorted(room.get("extra_dirs") or []),
            "worktree_enabled": bool(room.get("worktree_enabled")),
            "policy": {key: value for key, value in pol.items() if key != "reason"},
            "effective": str(pol.get("effective_access_mode") or ""),
            "enforceable": bool(pol.get("enforceable")),
            "blocked": bool(pol.get("blocked")),
            "workspace": cwd,
            "primary_writer": room.get("primary_writer") or "",
        }
        return hashlib.sha256(json.dumps(material, sort_keys=True).encode("utf-8")).hexdigest()[:24]

    def _request_provider_interaction(
        self,
        *,
        room_id: str,
        run_id: str,
        goal_id: str,
        seat_handle: str,
        req_info: Dict[str, Any],
        dispatch_policy_hash: Optional[str] = None,
        cancel_ev: Optional[threading.Event] = None,
        seat_cancel_ev: Optional[threading.Event] = None,
        ttl_seconds: Optional[float] = None,
        journal_guard=None,
    ) -> Dict[str, Any]:
        """Persist a provider approval/user-input request and block until resolved, cancelled, or expired (P1-C1)."""
        if not self._interactive_approvals_enabled:
            return {"decision": "deny", "reason": "Interactive approval bridge is disabled."}
        kind = str(req_info.get("kind") or "approval").strip().lower()
        if kind not in ("approval", "user_input"):
            kind = "approval"
        allowed = list(req_info.get("allowed_decisions") or (["submit", "cancel"] if kind == "user_input" else ["approve", "deny", "cancel"]))
        policy_hash = self._compute_seat_policy_hash(room_id, seat_handle)
        if not policy_hash or (dispatch_policy_hash is not None and dispatch_policy_hash != policy_hash):
            return {"decision": "deny", "policy_drift": True}
        eff_ttl = max(0.05, float(ttl_seconds if ttl_seconds is not None else self._interaction_ttl_seconds))
        prov_req_id = str(req_info.get("provider_request_id") or "")
        ext_turn = str(req_info.get("turn_id") or "")
        params = req_info.get("params") if isinstance(req_info.get("params"), dict) else {}
        payload = {
            "provider": str(req_info.get("provider") or ""),
            "method": str(req_info.get("method") or ""),
            "seat_handle": seat_handle,
            "thread_id": str(req_info.get("thread_id") or ""),
            "turn_id": ext_turn,
            "params": params,
            "options": allowed,
        }
        scope = {
            "seat_handle": seat_handle,
            "provider": str(req_info.get("provider") or ""),
            "provider_request_id": prov_req_id,
            "policy_hash": policy_hash,
            "allowed_decisions": allowed,
        }
        wait_ev = threading.Event()
        wait_box: Dict[str, Any] = {}
        with self._interaction_waiters_lock:
            inter = self.ledger.create_interaction(
                room_id=room_id,
                seat_handle=seat_handle,
                kind=kind,
                payload=payload,
                scope=scope,
                run_id=run_id,
                goal_id=goal_id,
                external_turn_id=ext_turn,
                provider_request_id=prov_req_id,
                ttl_seconds=eff_ttl,
                apply_in_transaction=journal_guard,
            )
            iid = inter["interaction_id"]
            self._interaction_waiters[iid] = (wait_ev, wait_box)

        prev_goal_status = ""
        if goal_id:
            try:
                cur_g = self.ledger.get_goal(goal_id)
                if cur_g and cur_g["status"] == "active":
                    prev_goal_status = "active"
                    self.ledger.transition_goal(
                        goal_id,
                        status=("waiting_input" if kind == "user_input" else "waiting_approval"),
                    )
            except Exception:
                pass
        self.log.update_run_seat(
            run_id,
            seat_handle,
            {"activity": f"waiting for {kind} ({iid})"},
        )
        deadline = time.monotonic() + eff_ttl
        try:
            while not wait_ev.is_set():
                if not self._interactive_approvals_enabled or self._closed:
                    self.ledger.cancel_interactive_interactions(room_id=room_id)
                    return {"decision": "deny", "cancelled": True, "reason": "Interactive bridge closed"}
                if (cancel_ev is not None and cancel_ev.is_set()) or (seat_cancel_ev is not None and seat_cancel_ev.is_set()):
                    self.ledger.cancel_pending_interactions(interaction_id=iid)
                    return {"decision": "cancel", "cancelled": True, "reason": "Cancelled by Stop"}
                rem = deadline - time.monotonic()
                if rem <= 0:
                    self.ledger.expire_interaction(iid)
                    return {"decision": "deny", "expired": True, "reason": "Interaction timed out (fail-closed)"}
                wait_ev.wait(timeout=min(0.15, rem))
            resp = dict(wait_box.get("response") or {"decision": "deny"})
            # Re-verify policy hash before forwarding approval to the provider (prevents TOCTOU drift!)
            if str(resp.get("decision") or "").lower() in ("approve", "allow", "accept", "submit"):
                live_hash = self._compute_seat_policy_hash(room_id, seat_handle)
                if not live_hash or live_hash != policy_hash:
                    return {"decision": "deny", "policy_drift": True, "reason": "Seat policy changed before delivery"}
            return resp
        finally:
            with self._interaction_waiters_lock:
                self._interaction_waiters.pop(iid, None)
            if goal_id and prev_goal_status == "active":
                try:
                    cur_g = self.ledger.get_goal(goal_id)
                    if cur_g and cur_g["status"] in ("waiting_approval", "waiting_input"):
                        self.ledger.transition_goal(goal_id, status="active")
                except Exception:
                    pass

    def _get_seat_lock(self, room_id: str, handle: str) -> threading.Lock:
        key = f"{room_id}:{handle}"
        with self._seat_locks_guard:
            lk = self._seat_locks.get(key)
            if lk is None:
                lk = threading.Lock()
                self._seat_locks[key] = lk
            return lk

    def evict_room_locks(self, room_id: str) -> None:
        prefix = f"{room_id}:"
        with self._seat_locks_guard:
            for k in [k for k in self._seat_locks if k.startswith(prefix)]:
                self._seat_locks.pop(k, None)

    # ------------------------------------------------------------------ provider catalog

    def _adapter_for(self, provider: str) -> Any:
        return {
            "antigravity": self.agy,
            "codex": self.codex,
            "claude": self.claude,
            "hermes": self.hermes,
            "opencode": self.opencode,
            "pi": self.pi,
            "acp": self.acp,
            "hermes_acp": self.hermes_acp,
        }.get(provider)

    @staticmethod
    def _safe_call(fn: Any, default: Any, *args: Any, **kwargs: Any) -> Any:
        if fn is None:
            return default
        try:
            return fn(*args, **kwargs)
        except Exception:
            return default

    def _load_provider_entry(self, provider: str, force_refresh: bool) -> Dict[str, Any]:
        adapter = self._adapter_for(provider)
        available = bool(self._safe_call(getattr(adapter, "is_available", None), provider == "hermes"))
        if provider == "hermes":
            models = self._safe_call(getattr(adapter, "list_models", None), [])
            seats = self._safe_call(getattr(adapter, "list_seats", None), [])
            entry: Dict[str, Any] = {
                "label": _PROVIDER_LABELS[provider],
                "available": available,
                "models": models or [],
                "profiles": [s["target"] for s in (seats or []) if isinstance(s, dict) and s.get("target")],
                "accessModes": [dict(a) for a in _ACCESS_MODES[provider]],
            }
            return entry
        models = self._safe_call(getattr(adapter, "list_models", None), [], force_refresh=force_refresh)
        return {
            "label": _PROVIDER_LABELS[provider],
            "available": available,
            "models": models or [],
            "accessModes": [dict(a) for a in _ACCESS_MODES[provider]],
        }

    def _load_providers(self, force_refresh: bool) -> Dict[str, Any]:
        """Load all provider catalogs in PARALLEL (slow CLI subprocesses no longer add up)."""
        order = ("antigravity", "codex", "claude", "hermes", "opencode", "pi", "acp", "hermes_acp")
        out: Dict[str, Any] = {}
        ex = concurrent.futures.ThreadPoolExecutor(max_workers=len(order), thread_name_prefix="concile-catalog")
        try:
            futs = {p: ex.submit(self._load_provider_entry, p, force_refresh) for p in order}
            deadline = time.monotonic() + _CATALOG_PROVIDER_TIMEOUT
            for p in order:
                try:
                    out[p] = futs[p].result(timeout=max(0.1, deadline - time.monotonic()))
                except Exception:
                    previous = (self._catalog_providers or {}).get(p)
                    out[p] = previous or {
                        "label": _PROVIDER_LABELS[p],
                        "available": False,
                        "models": [],
                        "accessModes": [dict(a) for a in _ACCESS_MODES[p]],
                        **({"profiles": []} if p == "hermes" else {}),
                    }
        finally:
            ex.shutdown(wait=False)
        return out

    def _store_providers(self, providers: Dict[str, Any]) -> None:
        with self._catalog_lock:
            self._catalog_providers = providers
            self._catalog_ts = time.monotonic()

    def _background_refresh(self) -> None:
        try:
            with self._catalog_load_lock:
                self._store_providers(self._load_providers(force_refresh=True))
        except Exception:
            pass
        finally:
            with self._catalog_lock:
                self._catalog_refreshing = False

    def _get_providers(self, force_refresh: bool) -> Dict[str, Any]:
        requested_at = time.monotonic()
        with self._catalog_lock:
            cached = self._catalog_providers
            age = requested_at - self._catalog_ts
            if cached is not None and not force_refresh:
                if age > CATALOG_TTL_SECONDS and not self._catalog_refreshing and not self._closed:
                    # Stale-while-revalidate: answer instantly, refresh in the background.
                    self._catalog_refreshing = True
                    threading.Thread(target=self._background_refresh, daemon=True, name="concile-catalog-refresh").start()
                return cached
        with self._catalog_load_lock:  # single-flight: concurrent callers share one load
            with self._catalog_lock:
                if self._catalog_providers is not None and (
                    not force_refresh or self._catalog_ts >= requested_at
                ):
                    return self._catalog_providers
            providers = self._load_providers(force_refresh)
            self._store_providers(providers)
            return providers

    def warm_catalog_async(self) -> threading.Thread:
        """Pre-load providers + slow discovery caches (`agy agents`, `codex skills`, workspaces) in parallel."""
        def _warm() -> None:
            if self._closed:
                return
            try:
                rooms = self.log.list_rooms(limit=20)
                extra_ws = tuple(sorted({str(r.get("workspace_path") or "") for r in rooms if r.get("workspace_path")}))
            except Exception:
                extra_ws = ()
            futs = []
            for fn in (
                lambda: self._safe_call(self._get_providers, None, False),
                lambda: self._discovery_cache.get_or_load(
                    ("agy_agents", id(self.agy)),
                    lambda: getattr(self.agy, "list_agents")(),
                    fallback=[],
                    has_fallback=True,
                ),
                lambda: self._discovery_cache.get_or_load(
                    ("codex_interview", id(self.codex)),
                    lambda: bool(getattr(self.codex, "supports_structured_interview")()),
                    fallback=False,
                    has_fallback=True,
                ),
                lambda: self._discovery_cache.get_or_load(
                    ("workspaces", extra_ws),
                    lambda: discover_workspaces(extra_ws),
                    fallback=[],
                    has_fallback=True,
                ),
            ):
                if self._closed:
                    return
                try:
                    futs.append(self._coord_pool.submit(fn))
                except RuntimeError:
                    return
            for f in futs:
                try:
                    f.result(timeout=20.0)
                except Exception:
                    pass

        t = threading.Thread(target=_warm, daemon=True, name="concile-catalog-warmup")
        t.start()
        return t

    def resolve_seat_access_policy(
        self,
        provider: str,
        access_mode: str,
        *,
        locale: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Resolve configured vs. effective access policy from the authoritative provider contract."""
        prov = str(provider or "").strip().lower()
        mode = str(access_mode or "read-only").strip().lower()
        adapter = self._adapter_for(prov)
        resolver = getattr(adapter, "resolve_access_policy", None)
        if callable(resolver):
            raw = dict(resolver(mode))
        elif prov == "antigravity":
            raw = resolve_agy_access_policy(mode)
        elif prov == "codex":
            raw = resolve_codex_access_policy(mode)
        elif prov == "claude":
            raw = resolve_claude_access_policy(mode, approval_bridge_enabled=self._interactive_approvals_enabled)
        elif prov == "hermes":
            raw = resolve_hermes_access_policy(mode)
        elif prov in _ACP_PROVIDERS:
            raw = resolve_acp_access_policy(
                "agy_acp" if prov == "acp" else prov,
                mode,
                approval_bridge_enabled=self._interactive_approvals_enabled,
            )
        elif prov == "pi":
            raw = resolve_pi_access_policy(mode)
        else:
            raw = {
                "configured_access_mode": mode,
                "effective_access_mode": "unavailable",
                "enforceable": False,
                "blocked": True,
                "enforcement": "none",
                "blocks_file_writes": False,
                "blocks_shell": False,
                "blocks_mcp_mutations": False,
                "reason_key": "",
            }
        reason_key = str(raw.get("reason_key") or "")
        raw["reason"] = t(reason_key, locale) if reason_key else str(raw.get("reason") or "")
        return raw

    def _localized_access_modes(self, provider: str, locale: str) -> List[Dict[str, Any]]:
        if provider == "antigravity":
            raw_modes = [
                {"id": "read-only", "label": t("access.ro", locale)},
                {"id": "workspace-edit", "label": t("access.accept_edits", locale)},
                {"id": "turbo", "label": t("access.turbo", locale)},
            ]
        elif provider == "codex":
            raw_modes = [
                {"id": "read-only", "label": t("access.ro", locale)},
                {"id": "workspace-edit", "label": t("access.ws_write", locale)},
                {"id": "full-access", "label": t("access.full", locale)},
            ]
        elif provider == "claude":
            raw_modes = [
                {"id": "read-only", "label": t("access.plan_ro", locale)},
                {"id": "workspace-edit", "label": t("access.accept_edits", locale)},
                {"id": "full-access", "label": t("access.full", locale)},
            ]
        elif provider in _ACP_PROVIDERS:
            raw_modes = [
                {"id": "read-only", "label": t("access.ro", locale)},
                {"id": "workspace-edit", "label": t("access.accept_edits", locale)},
                {"id": "full-access", "label": t("access.full", locale)},
            ]
        elif provider == "pi":
            raw_modes = [
                {"id": "read-only", "label": t("access.ro", locale)},
                {"id": "workspace-edit", "label": t("access.ws_write", locale)},
                {"id": "full-access", "label": t("access.full", locale)},
            ]
        else:
            raw_modes = [
                {"id": "read-only", "label": t("access.safe_ro", locale)},
                {"id": "workspace-edit", "label": t("access.ws_edit", locale)},
                {"id": "full-access", "label": t("access.full_yolo", locale)},
            ]
        out: List[Dict[str, Any]] = []
        for entry in raw_modes:
            pol = self.resolve_seat_access_policy(provider, entry["id"], locale=locale)
            out.append(
                {
                    **entry,
                    "effective": pol["effective_access_mode"],
                    "enforceable": bool(pol["enforceable"]),
                    "blocked": bool(pol["blocked"]),
                    "enforcement": str(pol.get("enforcement") or ""),
                    "blocks_file_writes": bool(pol.get("blocks_file_writes")),
                    "blocks_shell": bool(pol.get("blocks_shell")),
                    "blocks_mcp_mutations": bool(pol.get("blocks_mcp_mutations")),
                    "reason": pol["reason"],
                }
            )
        return out

    def _effective_locale(self, explicit: Optional[str] = None) -> str:
        get_loc = getattr(self.log, "get_locale", None)
        stored = get_loc() if callable(get_loc) else ""
        return resolve_locale(explicit=explicit, stored=stored)

    def _acp_commands(self, room_id, seats, sessions):
        dynamic = {}
        for cfg in seats:
            provider, handle = cfg["provider"], cfg["handle"]
            sid = (sessions.get(handle) or {}).get("external_thread_id")
            if not cfg["enabled"] or provider not in _ACP_PROVIDERS or not sid:
                continue
            adapter = self._adapter_for(provider)
            if hasattr(adapter, "seat_commands"):
                commands = adapter.seat_commands(f"{room_id}:{handle}", sid)
            else:
                commands = self._safe_call(getattr(adapter, "available_commands", None), [], sid)
            for command in commands:
                key = (provider, command["name"])
                item = dynamic.setdefault(key, {**command, "provider": provider, "seat_sessions": {}})
                item["seat_sessions"][handle] = sid
        return [dynamic[key] for key in sorted(dynamic)]

    def _slash_catalog(self, room, workspace, locale, *, discover=True, probe_interview=False, force_refresh=False):
        seats = (room or {}).get("seat_configs") or []
        providers = {c["provider"] for c in seats if c["enabled"]}
        sessions = self.log.list_seat_sessions(room["room_id"]) if discover and room else {}
        dynamic = self._acp_commands((room or {}).get("room_id", ""), seats, sessions)
        policies = {c["handle"]: self._room_seat_policy(room, c, locale) for c in seats}
        # Parallelize cold discovery calls (`codex skills/list`, `agy agents`, `codex interview`)
        # and never cache transient adapter failures for the full 60s TTL.
        def _load_codex_skills() -> Any:
            fn = getattr(self.codex, "list_skills", None)
            return fn(workspace) if callable(fn) else []

        def _load_agy_agents() -> Any:
            fn = getattr(self.agy, "list_agents", None)
            return fn() if callable(fn) else []

        def _load_codex_interview() -> bool:
            fn = getattr(self.codex, "supports_structured_interview", None)
            return bool(fn()) if callable(fn) else False

        want_codex_skills = bool(discover and "codex" in providers)
        want_agy_agents = bool(discover and "antigravity" in providers)
        want_interview = bool("codex" in providers and (discover or probe_interview) and self._interactive_approvals_enabled)

        codex_skills: List[Any] = []
        agy_agents: List[Any] = []
        codex_interview_supported = False
        if sum((want_codex_skills, want_agy_agents, want_interview)) > 1:
            f_skills = (
                self._coord_pool.submit(
                    self._discovery_cache.get_or_load,
                    ("codex_skills", id(self.codex), workspace),
                    _load_codex_skills,
                    force_refresh=force_refresh,
                    fallback=[],
                    has_fallback=True,
                )
                if want_codex_skills
                else None
            )
            f_agents = (
                self._coord_pool.submit(
                    self._discovery_cache.get_or_load,
                    ("agy_agents", id(self.agy)),
                    _load_agy_agents,
                    force_refresh=force_refresh,
                    fallback=[],
                    has_fallback=True,
                )
                if want_agy_agents
                else None
            )
            f_interview = (
                self._coord_pool.submit(
                    self._discovery_cache.get_or_load,
                    ("codex_interview", id(self.codex)),
                    _load_codex_interview,
                    force_refresh=force_refresh or probe_interview,
                    fallback=False,
                    has_fallback=True,
                )
                if want_interview
                else None
            )
            if f_skills is not None:
                codex_skills = f_skills.result()
            if f_agents is not None:
                agy_agents = f_agents.result()
            if f_interview is not None:
                codex_interview_supported = bool(f_interview.result())
        else:
            if want_codex_skills:
                codex_skills = self._discovery_cache.get_or_load(
                    ("codex_skills", id(self.codex), workspace),
                    _load_codex_skills,
                    force_refresh=force_refresh,
                    fallback=[],
                    has_fallback=True,
                )
            if want_agy_agents:
                agy_agents = self._discovery_cache.get_or_load(
                    ("agy_agents", id(self.agy)),
                    _load_agy_agents,
                    force_refresh=force_refresh,
                    fallback=[],
                    has_fallback=True,
                )
            if want_interview:
                codex_interview_supported = bool(
                    self._discovery_cache.get_or_load(
                        ("codex_interview", id(self.codex)),
                        _load_codex_interview,
                        force_refresh=force_refresh or probe_interview,
                        fallback=False,
                        has_fallback=True,
                    )
                )

        entries = build_capability_catalog(
            locale=locale, seat_configs=seats, effective_policies=policies,
            workspace_path=workspace if discover else "",
            dynamic_commands=dynamic,
            codex_skills=codex_skills,
            agy_agents=agy_agents,
            worktrees_enabled=self.worktrees.is_enabled(),
        )
        plan_on = next(entry for entry in entries if entry["name"] == "plan on")
        steer_entry = next((entry for entry in entries if entry["name"] == "steer"), None)
        if "codex" in providers and (discover or probe_interview):
            supported = self._interactive_approvals_enabled and codex_interview_supported
            if not supported:
                grill = next(entry for entry in entries if entry["name"] == "grill-me")
                for cfg in seats:
                    if cfg["provider"] == "codex":
                        grill["seat_capabilities"][cfg["handle"]].update(
                            available=False, execution_kind="unavailable",
                            reason=t("codex.interview_unavailable", locale),
                        )
        for cfg in seats:
            restricted = self.resolve_seat_access_policy(cfg["provider"], "read-only", locale=locale)
            if restricted["blocked"]:
                plan_on["seat_capabilities"][cfg["handle"]].update(available=False, reason=restricted["reason"])
            if steer_entry is not None and cfg["provider"] in ("acp", "hermes_acp"):
                adapter = self._adapter_for(cfg["provider"])
                caps = self._safe_call(getattr(adapter, "capabilities", None), {}) if adapter is not None else {}
                if not isinstance(caps, dict) or not caps.get("supports_mid_turn_steering"):
                    steer_entry["seat_capabilities"][cfg["handle"]].update(
                        available=False,
                        execution_kind="unavailable",
                        reason=f"Not supported on {cfg['provider']}",
                    )
        return entries

    def get_catalog(
        self,
        *,
        force_refresh: bool = False,
        locale: Optional[str] = None,
        room_id: Optional[str] = None,
        workspace_path: Optional[str] = None,
    ) -> Dict[str, Any]:
        eff_loc = self._effective_locale(locale)
        if force_refresh:
            self._discovery_cache.invalidate()
        providers = self._get_providers(bool(force_refresh))
        rooms = self.log.list_rooms(limit=30)
        extra_ws = [r["workspace_path"] for r in rooms if r.get("workspace_path")]
        active_room = (
            next((r for r in rooms if r["room_id"] == room_id), None) or self.log.get_room(room_id)
            if room_id
            else (rooms[0] if rooms else None)
        )
        ws_for_skills = str(workspace_path if workspace_path is not None else ((active_room or {}).get("workspace_path") or ""))
        with self._catalog_lock:
            refreshing = self._catalog_refreshing
            age = max(0.0, time.monotonic() - self._catalog_ts) if self._catalog_ts else 0.0
        localized_providers: Dict[str, Any] = {}
        for k, v in providers.items():
            entry = dict(v)
            entry["label"] = t(f"provider.{k}", eff_loc)
            entry["accessModes"] = self._localized_access_modes(k, eff_loc)
            localized_providers[k] = entry
        slash_catalog = self._slash_catalog(active_room, ws_for_skills, eff_loc, force_refresh=bool(force_refresh))
        ws_list = self._discovery_cache.get_or_load(
            ("workspaces", tuple(sorted(set(extra_ws)))),
            lambda: discover_workspaces(extra_ws),
            force_refresh=bool(force_refresh),
        )
        return {
            "locale": eff_loc,
            "providers": localized_providers,
            "workspaces": ws_list,
            "slashCommands": slash_catalog,
            "catalogAgeSeconds": round(age, 1),
            "refreshing": refreshing,
        }

    def open_room(self, room_id: Optional[str], workspace: Optional[str] = None) -> Dict[str, Any]:
        room = self.log.get_room(room_id) if room_id else self.log.latest_room()
        if room and (workspace is None or normalize_workspace_path(workspace) == room["workspace_path"]):
            return room
        with self.scheduler.admission.admit() as allowed:
            if not allowed:
                raise RuntimeError(t("dispatch.app.draining", self._effective_locale()))
            return self.log.ensure_room(room_id=room_id, workspace_path=workspace)

    def get_snapshot(
        self,
        room_id: Optional[str] = None,
        *,
        event_limit: int = 150,
        after_seq: int = 0,
    ) -> Dict[str, Any]:
        rooms = self.log.list_rooms(limit=80)
        if room_id:
            room = next((r for r in rooms if r["room_id"] == room_id), None) or self.log.get_room(room_id)
            if room is None:
                room = self.open_room(room_id)
                rooms = self.log.list_rooms(limit=80)
        elif rooms:
            active_rooms = [r for r in rooms if not r.get("archived")]
            room = active_rooms[0] if active_rooms else rooms[0]
        else:
            room = self.open_room(None)
            rooms = self.log.list_rooms(limit=80)

        rid = room["room_id"]
        after = max(0, int(after_seq or 0))
        events = self.log.list_events(rid, after_seq=after, limit=event_limit)
        runs = self.log.list_runs(rid, limit=10, include_all_running=True)
        sessions = self.log.list_seat_sessions(rid)
        running_runs = [r for r in reversed(runs) if r["status"] == "running"]
        get_loc = getattr(self.log, "get_locale", None)
        stored_locale = get_loc() if callable(get_loc) else ""
        eff_loc = resolve_locale(stored=stored_locale)
        effective_policies = {cfg["handle"]: self._room_seat_policy(room, cfg, eff_loc)
                              for cfg in room.get("seat_configs") or []}
        return {
            "incremental": after > 0,
            "after_seq": after,
            "locale": stored_locale,
            "room": room,
            "rooms": rooms,
            "seat_sessions": sessions,
            "effective_seat_policies": effective_policies,
            "acp_command_revision": hashlib.sha256(repr(self._acp_commands(rid, room["seat_configs"], sessions)).encode()).hexdigest()[:16],
            "goals": self.ledger.list_goals(rid, include_all_open=True),
            "pending_interactions": self.ledger.list_pending_interactions(rid),
            "workflows": self.workflows.list_workflows(rid, limit=20),
            "worktrees": self.worktrees.list_worktrees(rid, lightweight=True),
            "attachments": self.attachments.list_attachments(rid),
            "schedules": self.scheduler.list_schedules(room_id=rid),
            "events": events,
            "runs": runs,
            "active_run": running_runs[-1] if running_runs else None,
            "active_runs": running_runs,
        }

    @staticmethod
    def _map_codex_goal_status(raw_status: str) -> str:
        norm = str(raw_status or "").strip().lower()
        mapping = {
            "active": "active",
            "paused": "paused",
            "blocked": "blocked",
            "usagelimited": "usage_limited",
            "usage_limited": "usage_limited",
            "budgetlimited": "budget_limited",
            "budget_limited": "budget_limited",
            "complete": "completed",
            "completed": "completed",
        }
        return mapping.get(norm, "")

    @staticmethod
    def _check_goal_budget_exhausted(goal: Dict[str, Any]) -> tuple[bool, str]:
        bt = goal.get("budget_tokens")
        if bt is not None and int(goal.get("used_tokens") or 0) >= int(bt):
            return True, f"tokens {int(goal.get('used_tokens') or 0)}/{int(bt)}"
        bu = goal.get("budget_usd")
        if bu is not None and float(goal.get("used_usd") or 0.0) >= float(bu):
            return True, f"usd {float(goal.get('used_usd') or 0.0):.2f}/{float(bu):.2f}"
        bs = goal.get("budget_seconds")
        if bs is not None and int(goal.get("used_seconds") or 0) >= int(bs):
            return True, f"time {int(goal.get('used_seconds') or 0)}s/{int(bs)}s"
        return False, ""

    def _wait_for_seat_idle(self, room_id: str, seat_handle: str, *, timeout: float = 1.5) -> bool:
        """Wait briefly for an active local seat turn to reach terminal state after Stop (I10)."""
        run_key = f"{room_id}:{normalize_seat_handle(seat_handle)}"
        deadline = time.monotonic() + max(0.05, float(timeout))
        while True:
            with self._run_lock:
                active = self._active_seats.get(run_key)
            if active is None:
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.04)

    def _can_safely_reclaim_expired_lease(self, key: str) -> bool:
        """Allow reclaiming an expired non-goal lease ONLY when prior owner PID is dead and no open run/attempt exists (I6)."""
        cur = self.ledger.get_lease(key)
        if cur is None or float(cur["expires_at"]) > time.time():
            return False
        if cur.get("attempt_id"):
            att = self.ledger.get_attempt(str(cur["attempt_id"]))
            if att is None or att.get("status") in ("reserved", "running", "outcome_unknown"):
                return False
        owner_pid = int(cur.get("owner_pid") or 0)
        if owner_pid > 0 and owner_pid != os.getpid() and self.log._pid_alive(owner_pid):
            return False
        run_id = str(cur.get("run_id") or "")
        if run_id:
            with self._run_lock:
                if run_id in self._inflight_runs:
                    return False
            run_row = self.log.get_run(run_id)
            if run_row is not None and run_row.get("status") == "running":
                return False
        return True

    @staticmethod
    def _session_instance(seat):
        # Only the Hermes CLI dispatches into a seat-selected profile. Other
        # adapters share one backend instance even when a legacy config contains
        # a display/profile value.
        return (seat.get("profile") or "default") if seat.get("provider") == "hermes" else "default"

    @contextlib.contextmanager
    def _goal_control_fences(self, goal, seat, thread_id, *, allow_active=False):
        if allow_active:
            with self._run_lock:
                active = self._active_seats.get(f"{goal['room_id']}:{seat['handle']}")
            if active is not None and active.get("control_lock") is not None:
                with active["control_lock"]:
                    seat_key = seat_lease_key(goal["room_id"], seat["handle"])
                    seat_lease = self.ledger.get_lease(seat_key)
                    if seat_lease and seat_lease["run_id"] == active["run_id"] and seat_lease["owner_id"] == self._owner_id:
                        attempt = self.ledger.get_attempt(seat_lease["attempt_id"]) if seat_lease["attempt_id"] else None
                        session_key = session_lease_key(goal["provider"], self._session_instance(seat), thread_id) if thread_id else ""
                        session = self.ledger.get_lease(session_key) if session_key else None
                        if (not attempt or attempt["goal_id"] != goal["goal_id"] or not session
                                or session["run_id"] != active["run_id"] or session["owner_id"] != self._owner_id):
                            raise LeaseConflictError("The active turn does not own both goal control leases.")
                        fence = (seat_key, self._owner_id, seat_lease["generation"])
                        self.ledger.assert_fence(fence)
                        self.ledger.assert_fence((session_key, self._owner_id, session["generation"]))
                        yield fence
                        return
        # A unique operation identity keeps concurrent controls in one worker
        # from being treated as renewals of each other.
        owner = "ctrl_" + uuid.uuid4().hex
        scope = dict(room_id=goal["room_id"], seat_handle=seat["handle"], owner_id=owner,
                     owner_pid=os.getpid(), ttl_seconds=45.0, control_goal_id=goal["goal_id"])
        reservations = []
        try:
            reservations.append(self.ledger.acquire_seat_lease(**scope))
            if thread_id:
                reservations.append(self.ledger.bind_session_lease(
                    provider=goal["provider"], profile_or_instance=self._session_instance(seat),
                    external_thread_id=thread_id, **scope,
                ))
            yield (reservations[0]["lease_key"], owner, reservations[0]["generation"])
        finally:
            for lease in reversed(reservations):
                self.ledger.release_lease(lease["lease_key"], owner, lease["generation"])

    def _same_codex_goal(self, goal, native):
        tid = goal["external_thread_id"]
        same_scope = (native.get("threadId", tid) == tid
                      and ("objective" not in native or goal_objective_matches(goal, native["objective"])))
        if goal["provider_goal_id"]:
            same_goal = same_scope and (native.get("id") or native.get("goalId")) == goal["provider_goal_id"]
            if goal["provider_goal_created_at"] is not None:
                same_goal = same_goal and native.get("createdAt") == goal["provider_goal_created_at"]
        else:
            # Codex app-server v2 has no separate goal ID. Compare its generation
            # from the acknowledged goal/set, or a previously journaled daemon attempt.
            generation = goal["provider_goal_created_at"]
            if generation is None:
                attempt = self.ledger.latest_attempt(goal["goal_id"]) or {}
                if attempt.get("external_thread_id") == tid:
                    generation = attempt["external_effects"].get("daemon_goal_created_at")
            same_goal = (native.get("threadId") == tid and goal_objective_matches(goal, native.get("objective"))
                         and type(generation) is int and generation > 0
                         and type(native.get("createdAt")) is int and native["createdAt"] == generation)
        return same_goal

    def _observe_codex_goal_status(self, goal: Dict[str, Any]) -> Dict[str, Any]:
        """Apply a read-only provider sample to its bound goal and ledger revision."""
        tid = goal["external_thread_id"]
        if (goal["provider"] != "codex" or not tid or goal["status"] in TERMINAL_GOAL_STATUSES
                or goal["status"] in {"clear_requested", "pause_requested", "needs_reconcile"}):
            return goal
        try:
            native = self.codex.get_goal(tid).get("goal")
        except Exception:
            return self.ledger.get_goal(goal["goal_id"]) or goal
        if not isinstance(native, dict):
            return self.ledger.get_goal(goal["goal_id"]) or goal
        mapped = self._map_codex_goal_status(str(native.get("status") or ""))
        if mapped and self._same_codex_goal(goal, native):
            used_tokens, used_seconds = native.get("tokensUsed"), native.get("timeUsedSeconds")
            tok_delta = max(0, used_tokens - goal["used_tokens"]) if type(used_tokens) is int else 0
            sec_delta = max(0, used_seconds - goal["used_seconds"]) if type(used_seconds) is int else 0
            if mapped != goal["status"] or tok_delta or sec_delta:
                try:
                    sampled = self.ledger.transition_goal(
                        goal["goal_id"], status=mapped, used_tokens_delta=tok_delta, used_seconds_delta=sec_delta,
                        expected_revision=goal["revision"], status_probe=True,
                    )
                    if sampled["revision"] == goal["revision"]:
                        # The running attempt owns the commit. Show live progress without
                        # booking the same usage in its eventual completion transaction.
                        sampled["native_observation"] = {
                            "status": mapped, "used_tokens": goal["used_tokens"] + tok_delta,
                            "used_seconds": goal["used_seconds"] + sec_delta,
                        }
                    return sampled
                except StaleInteractionError:
                    pass  # A concurrent writer owns the newer revision.
        return self.ledger.get_goal(goal["goal_id"]) or goal

    def _handle_goal_control(
        self,
        *,
        room_id: str,
        target_seat: Dict[str, Any],
        parsed_slash: Any,
        run_locale: str,
        client_request_id: str = "",
    ) -> Dict[str, Any]:
        handle = target_seat["handle"]
        target_provider = str(target_seat.get("provider") or "")
        action = parsed_slash.action
        sess = self.log.get_seat_session(room_id, handle) or {}
        open_goal = self.ledger.get_active_seat_goal(room_id, handle)
        if open_goal is None and action == "status":
            all_goals = self.ledger.list_goals(room_id, seat_handle=handle, open_only=False, limit=1)
            open_goal = all_goals[0] if all_goals else None

        if open_goal is None:
            raise ValueError(t("goal.none_found", run_locale, seat=f"@{handle}"))

        gid = open_goal["goal_id"]
        tid = str(open_goal.get("external_thread_id") or sess.get("external_thread_id") or "")

        if action == "status":
            if target_provider == "codex":
                open_goal = self._observe_codex_goal_status(open_goal)
            observed = open_goal.get("native_observation") or open_goal
            note = t(
                "goal.status_note",
                run_locale,
                seat=f"@{handle}",
                goal_id=gid,
                status=observed["status"],
                objective=open_goal["objective"],
                tokens=observed["used_tokens"],
                seconds=observed["used_seconds"],
            )
            ev = self.log.append_event(
                room_id,
                author_seat="user",
                kind="system_note",
                content=note,
                target_seats=[handle],
                metadata={"goal_id": gid, "goal_control": "status", "goal_status": open_goal["status"],
                          **({"native_observation": observed} if "native_observation" in open_goal else {})},
            )
            return {
                "run_id": "",
                "round_id": "",
                "room_id": room_id,
                "targets": [handle],
                "goal_id": gid,
                "goal": open_goal,
                "question_event_id": ev["event_id"],
                "run": None,
            }

        if open_goal["status"] == "needs_reconcile":
            raise ValueError(t("goal.needs_reconcile", run_locale, goal_id=gid))
        if tid:
            bound = self.ledger.get_lease(session_lease_key(target_provider, self._session_instance(target_seat), tid))
            if bound and (bound["room_id"], bound["seat_handle"]) != (room_id, handle):
                raise LeaseConflictError("Goal control conflicts with another seat's session lease.")

        if action == "budget":
            if target_provider == "antigravity" and open_goal["status"] == "active":
                raise ValueError(t("goal.unsupported_provider", run_locale, subcommand="budget", seat=f"@{handle}",
                                   provider=target_provider))
            bud = dict(parsed_slash.budget or {})
            bt = bud.get("tokens")
            bu = bud.get("usd")
            bs = bud.get("seconds")
            set_goal_fn = getattr(self.codex, "set_goal", None) if target_provider == "codex" else None
            with self._goal_control_fences(open_goal, target_seat, tid, allow_active=target_provider == "codex") as fence:
                if target_provider == "codex" and tid and bt is not None:
                    if not callable(set_goal_fn):
                        raise ValueError("Provider does not support token budget updates.")
                    set_goal_fn(tid, token_budget=int(bt), origin="user")
                updated = self.ledger.transition_goal(
                    gid, budget_tokens=bt, budget_usd=bu, budget_seconds=bs, fence=fence,
                )
            if updated["status"] == "budget_limited":
                exhausted, _ = self._check_goal_budget_exhausted(updated)
                if not exhausted:
                    updated = self.ledger.transition_goal(gid, status="paused")
            detail = ", ".join(f"{k}={v}" for k, v in bud.items())
            ev = self.log.append_event(
                room_id,
                author_seat="user",
                kind="system_note",
                content=t("goal.budget_note", run_locale, seat=f"@{handle}", goal_id=gid, detail=detail),
                target_seats=[handle],
                metadata={"goal_id": gid, "goal_control": "budget", "budget": bud},
            )
            return {
                "run_id": "",
                "round_id": "",
                "room_id": room_id,
                "targets": [handle],
                "goal_id": gid,
                "goal": updated,
                "question_event_id": ev["event_id"],
                "run": None,
            }

        if action == "pause":
            self.ledger.transition_goal(gid, status="pause_requested", expected_revision=open_goal["revision"])
            self.stop_room_run(room_id, seat_handles=[handle])
            stopped_ok = self._wait_for_seat_idle(room_id, handle, timeout=1.5)
            if not stopped_ok:
                raise RuntimeError(
                    f"Goal `{gid}` pause requested, but active turn for @{handle} has not stopped yet (status remains `pause_requested`)."
                )
            with self._goal_control_fences(open_goal, target_seat, tid) as fence:
                if target_provider == "codex" and tid:
                    set_goal_fn = getattr(self.codex, "set_goal", None)
                    if not callable(set_goal_fn):
                        raise RuntimeError(f"Provider lacks `set_goal` capability for @{handle}; goal remains `pause_requested`.")
                    set_goal_fn(tid, status="paused", origin="user")
                paused = self.ledger.transition_goal(gid, status="paused", fence=fence)
            ev = self.log.append_event(
                room_id,
                author_seat="user",
                kind="system_note",
                content=t("goal.paused_note", run_locale, seat=f"@{handle}", goal_id=gid, status=paused["status"]),
                target_seats=[handle],
                metadata={"goal_id": gid, "goal_control": "pause", "goal_status": paused["status"]},
            )
            return {
                "run_id": "",
                "round_id": "",
                "room_id": room_id,
                "targets": [handle],
                "goal_id": gid,
                "goal": paused,
                "question_event_id": ev["event_id"],
                "run": None,
            }

        if action == "clear":
            self.ledger.transition_goal(gid, status="clear_requested", expected_revision=open_goal["revision"])
            self.stop_room_run(room_id, seat_handles=[handle])
            stopped_ok = self._wait_for_seat_idle(room_id, handle, timeout=1.5)
            if not stopped_ok:
                # I10: Never mark `cancelled` while active turn termination is unconfirmed!
                raise RuntimeError(
                    f"Goal `{gid}` clear requested, but active turn for @{handle} is still running (status remains `clear_requested`)."
                )
            with self._goal_control_fences(open_goal, target_seat, tid) as fence:
                if target_provider == "codex" and tid:
                    clear_goal_fn = getattr(self.codex, "clear_goal", None)
                    if not callable(clear_goal_fn):
                        # I10: Missing provider `clear_goal` capability keeps goal visibly `clear_requested`!
                        raise RuntimeError(
                            f"Provider lacks `clear_goal` capability for @{handle}; goal `{gid}` remains `clear_requested`."
                        )
                    prior = self.ledger.latest_attempt(gid)
                    if (prior and prior["status"] == "outcome_unknown"
                            and not self._prior_turn_stopped(self._probe_codex_readonly(tid, prior), prior)):
                        raise LeaseConflictError("Cannot clear before the previous provider turn has stopped.")
                    # If clear RPC fails or loses ACK, goal stays visibly `clear_requested` (P0-A1 / I10)!
                    clear_goal_fn(tid)
                self.ledger.cancel_pending_interactions(goal_id=gid)
                cleared = self.ledger.transition_goal(gid, status="cancelled", fence=fence)
            ev = self.log.append_event(
                room_id,
                author_seat="user",
                kind="system_note",
                content=t("goal.cleared_note", run_locale, seat=f"@{handle}", goal_id=gid, status=cleared["status"]),
                target_seats=[handle],
                metadata={"goal_id": gid, "goal_control": "clear", "goal_status": cleared["status"]},
            )
            return {
                "run_id": "",
                "round_id": "",
                "room_id": room_id,
                "targets": [handle],
                "goal_id": gid,
                "goal": cleared,
                "question_event_id": ev["event_id"],
                "run": None,
            }

        raise ValueError(f"Unsupported goal control action: {action!r}")

    def activate_isolation(self, room: Dict[str, Any], seats: Sequence[str], *,
                           provision: bool, primary_writer: Optional[str] = None) -> Dict[str, Any]:
        rid = room["room_id"]
        if not room.get("workspace_path"):
            raise ValueError(t("worktree.reconfigure", self._effective_locale()))
        with self.log.worktree_change(rid) as conn:
            plan = self.worktrees.plan_writer_isolation(room["workspace_path"], seats, room_id=rid,
                                                        provision=provision, primary_writer=primary_writer)
            if plan["mode"] == "non_git_single_writer" and not primary_writer and len(seats) != 1:
                raise ValueError(t("worktree.choose_writer", self._effective_locale()))
            self.log.set_room_worktree_enabled(
                rid, True, primary_writer=plan["primary_writer"] or "", connection=conn,
                bindings={h: info["worktree_path"] for h, info in plan["worktrees"].items()},
            )
            return plan

    def _seat_execution_scope(self, room: Dict[str, Any], seat: Dict[str, Any]):
        workspace = str(room.get("workspace_path") or "")
        mode = "read-only" if seat.get("plan_mode") else (seat.get("access_mode") or room.get("default_access_mode") or "read-only")
        if not room.get("worktree_enabled"):
            return workspace, mode
        primary = room.get("primary_writer")
        if primary:
            if not Path(workspace).is_dir() or self.worktrees.has_commits(workspace):
                raise ValueError(t("worktree.reconfigure", self._effective_locale()))
            return workspace, mode if seat["handle"] == primary else "read-only"
        binding = self.log.worktree_binding(room["room_id"], seat["handle"])
        cwd = self.worktrees.dispatch_workspace(room["room_id"], seat["handle"], workspace, binding)
        return cwd, "read-only" if mode == "read-only" else "workspace-edit"

    def _room_seat_policy(self, room: Dict[str, Any], seat: Dict[str, Any], locale: str) -> Dict[str, Any]:
        configured = seat.get("access_mode") or room.get("default_access_mode") or "read-only"
        try:
            _, mode = self._seat_execution_scope(room, seat)
        except (ValueError, WorktreeError, OSError):
            return {"configured_access_mode": configured, "effective_access_mode": "unavailable",
                    "enforceable": False, "blocked": True, "enforcement": "none",
                    "blocks_file_writes": False, "blocks_shell": False, "blocks_mcp_mutations": False,
                    "reason": t("worktree.reconfigure", locale)}
        policy = self.resolve_seat_access_policy(seat["provider"], mode, locale=locale)
        policy["configured_access_mode"] = configured
        return policy

    def _handle_concile_slash(
        self,
        *,
        room: Dict[str, Any],
        targets: List[Dict[str, Any]],
        parsed_slash: Any,
        run_locale: str,
        explicit_targets: Optional[Sequence[str]] = None,
    ) -> Optional[Dict[str, Any]]:
        """Execute Concile-native control, inspection, and discovery slash commands without invoking an LLM turn."""
        name = parsed_slash.name
        action = parsed_slash.action
        arg = str(parsed_slash.arg or "").strip()
        room_id = room["room_id"]
        workspace = str(room.get("workspace_path") or "")
        target_handles = [c["handle"] for c in targets]

        def _note_reply(content: str, *, meta: Optional[Dict[str, Any]] = None, extra: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
            ev = self.log.append_event(
                room_id,
                author_seat="user",
                kind="system_note",
                content=content,
                target_seats=target_handles,
                metadata={"slash": name, **(meta or {})},
            )
            return {
                "run_id": "",
                "round_id": "",
                "room_id": room_id,
                "targets": target_handles,
                "question_event_id": ev["event_id"],
                "run": None,
                **(extra or {}),
            }

        if name == "steer":
            clean_steer = _MENTION_RE.sub("", arg).strip()
            if not clean_steer:
                raise ValueError(t("dispatch.syntax", run_locale, command='/steer <guidance>'))
            res = self.steer_seat(room_id, clean_steer, seat_handle=targets[0]["handle"])
            return {
                "run_id": str(res.get("run_id") or ""),
                "round_id": "",
                "room_id": room_id,
                "targets": [str(res.get("seat_handle") or targets[0]["handle"])],
                "question_event_id": str(res.get("event_id") or ""),
                "steer": res,
                "run": None,
            }

        if name == "fork":
            selected_sessions = [(cfg, self.log.get_seat_session(room_id, cfg["handle"]) or {}) for cfg in targets]
            for cfg, session in selected_sessions:
                if (cfg["provider"] == "codex" and session.get("external_thread_id")
                        and not callable(getattr(self.codex, "fork_thread", None))):
                    raise ValueError(t("slash.fork_unavailable", run_locale, seat=cfg["handle"]))
            clean_fork_title = _MENTION_RE.sub("", arg).strip() or None
            forked = self.log.fork_room(room_id, title=clean_fork_title)
            forked_threads, fork_status = {}, {}
            for cfg, session in selected_sessions:
                handle, provider = cfg["handle"], cfg["provider"]
                parent_tid = session.get("external_thread_id") or ""
                fork_status[handle] = "history_only"
                if not parent_tid:
                    continue
                if provider == "claude":
                    self.log.upsert_seat_session(forked["room_id"], handle, transport="claude_fork_pending")
                    self.log.update_seat_session_meta(forked["room_id"], handle, parent_thread_id=parent_tid)
                    fork_status[handle] = "pending_first_turn"
                elif provider == "codex":
                    try:
                        result = self.codex.fork_thread(parent_tid)
                        thread = result.get("thread") or result
                        new_tid = str(thread.get("id") or result.get("thread_id") or "").strip()
                        if not new_tid or new_tid == parent_tid:
                            raise ValueError("Provider did not return a new thread ID.")
                        self.log.upsert_seat_session(forked["room_id"], handle, external_thread_id=new_tid,
                                                     transport=session.get("transport") or provider)
                        self.log.update_seat_session_meta(forked["room_id"], handle, parent_thread_id=parent_tid)
                        forked_threads[handle] = new_tid
                        fork_status[handle] = "forked"
                    except Exception as exc:
                        fork_status[handle] = "failed"
                        self.log.append_event(forked["room_id"], author_seat="user", kind="system_note",
                                              content=t("slash.fork_failed", run_locale, seat=handle,
                                                        detail=redact_text(str(exc))[:300]))
            ev = self.log.append_event(
                forked["room_id"],
                author_seat="user",
                kind="system_note",
                content=t("slash.fork_created", run_locale, parent=room_id, seq=forked.get("parent_event_seq", 0), child=forked["room_id"]) + "\n" + "\n".join(f"@{h}: {t('slash.fork_status_' + status, run_locale)}" for h, status in fork_status.items()),
                metadata={"fork": True, "parent_room_id": room_id, "forked_threads": forked_threads, "fork_status": fork_status},
            )
            return {
                "run_id": "",
                "round_id": "",
                "room_id": forked["room_id"],
                "targets": target_handles,
                "forked_room": forked,
                "forked_threads": forked_threads,
                "fork_status": fork_status,
                "question_event_id": ev["event_id"],
                "run": None,
            }

        if name == "rewind":
            req_seq = parsed_slash.params.get("target_seq")
            scope = str(parsed_slash.params.get("rewind_scope") or "chat_only")
            events = self.log.list_events(room_id, limit=500)
            if isinstance(req_seq, int):
                target_seq = max(0, req_seq)
            else:
                q_seqs = [int(e["seq"]) for e in events if e.get("kind") == "question"]
                anchor_seq = q_seqs[-1] if q_seqs else (int(events[-1]["seq"]) if events else 0)
                prev_room_seqs = [int(e["seq"]) for e in events if int(e["seq"]) < anchor_seq]
                target_seq = prev_room_seqs[-1] if prev_room_seqs else 0
            preview = self.log.rewind_preview(room_id, target_seq, workspace)
            to_remove = preview["count"]
            patch = rewind_patch(workspace, preview["base_head"])
            git_verified = patch is not None
            patch_hash = hashlib.sha256(patch[2]).hexdigest() if patch else ""
            options = ["confirm_chat_only", "confirm_chat_and_files", "cancel"] if git_verified else ["confirm_chat_only", "cancel"]
            inter = self.ledger.create_interaction(
                room_id=room_id,
                seat_handle="user",
                kind="rewind_confirm",
                payload={
                    "target_seq": target_seq,
                    "events_to_remove": to_remove,
                    "rewind_scope": scope,
                    "git_verified": git_verified,
                    "base_head": preview["base_head"],
                    "changed_files": patch[1] if patch else [],
                    "options": options,
                },
                scope={
                    "target_seq": target_seq,
                    "workspace_anchor_hash": patch_hash,
                    "latest_seq": max(target_seq, preview["latest"]),
                    "allowed_decisions": options,
                },
                ttl_seconds=1800.0,
            )
            note = (
                t("dispatch.rewind_preview", run_locale, seq=target_seq, count=to_remove, files=t("value.yes" if git_verified else "value.no", run_locale), interaction=inter["interaction_id"])
            )
            return _note_reply(note, meta={"rewind_preview": True, "interaction_id": inter["interaction_id"]}, extra={"interaction": inter})

        if name == "clear":
            if parsed_slash.leading_mentions or explicit_targets or _MENTION_RE.search(str(parsed_slash.raw_prompt or "")):
                for h in target_handles:
                    self.log.clear_seat_session(room_id, h)
                cleared_desc = ", ".join(f"@{h}" for h in target_handles)
            else:
                self.log.clear_seat_sessions(room_id)
                cleared_desc = t("dispatch.all", run_locale)
            return _note_reply(t("dispatch.clear", run_locale, seats=cleared_desc), meta={"cleared": cleared_desc})

        if name == "plan" and action in ("plan_on", "plan_off"):
            enabled = action == "plan_on"
            self.log.set_plan_mode(room_id, target_handles, enabled)
            return _note_reply(t("slash.plan_changed", run_locale, action=action,
                                 seats=", ".join("@" + h for h in target_handles)),
                               meta={"plan_mode": enabled})

        if name == "schedule":
            sub = parsed_slash.subcommand or "list"
            if sub == "list":
                rows = self.scheduler.list_schedules(room_id=room_id)
                if not rows:
                    summary = t("dispatch.schedule_empty", run_locale)
                else:
                    lines = [f"- `{r['schedule_id']}` ({r['status']}) @{r['seat_handle']} [{r['kind']} `{r['expr']}`]: {r['prompt'][:80]}" for r in rows[:20]]
                    summary = t("dispatch.schedules", run_locale) + "\n".join(lines)
                return _note_reply(summary, meta={"schedule_action": "list"}, extra={"schedules": rows})
            if sub == "once":
                parts = arg.split(None, 1)
                if len(parts) < 2 or not parts[1].strip():
                    raise ValueError(t("dispatch.syntax", run_locale, command='/schedule once <delay_or_iso> <prompt>'))
                created_recs = [
                    self.scheduler.create_schedule(
                        room_id=room_id,
                        seat_handle=cfg["handle"],
                        kind="once",
                        expr=parts[0],
                        prompt=parts[1].strip(),
                    )
                    for cfg in targets
                ]
                if len(created_recs) == 1:
                    rec = created_recs[0]
                    return _note_reply(
                        t("dispatch.schedule_created", run_locale, sid=rec["schedule_id"], expr=rec["expr"], seat=rec["seat_handle"], prompt=rec["prompt"][:100]),
                        meta={"schedule_id": rec["schedule_id"], "schedule_action": "once"},
                        extra={"schedule": rec},
                    )
                lines = [
                    t("dispatch.schedule_created", run_locale, sid=r["schedule_id"], expr=r["expr"], seat=r["seat_handle"], prompt=r["prompt"][:100])
                    for r in created_recs
                ]
                return _note_reply(
                    "\n".join(lines),
                    meta={"schedule_ids": [r["schedule_id"] for r in created_recs], "schedule_action": "once"},
                    extra={"schedule": created_recs[0], "schedules": created_recs},
                )
            if sub == "cron":
                try:
                    toks = shlex.split(arg)
                except ValueError:
                    toks = arg.split()
                if len(toks) >= 2 and len(toks[0].split()) == 5:
                    cron_expr = toks[0]
                    body = " ".join(toks[1:]).strip()
                elif len(toks) >= 6:
                    cron_expr = " ".join(toks[:5])
                    body = " ".join(toks[5:]).strip()
                else:
                    raise ValueError(t("dispatch.syntax", run_locale, command='/schedule cron "<UTC cron>" <prompt>'))
                created_recs = [
                    self.scheduler.create_schedule(
                        room_id=room_id,
                        seat_handle=cfg["handle"],
                        kind="cron",
                        expr=cron_expr,
                        prompt=body,
                    )
                    for cfg in targets
                ]
                if len(created_recs) == 1:
                    rec = created_recs[0]
                    return _note_reply(
                        t("dispatch.schedule_created", run_locale, sid=rec["schedule_id"], expr=rec["expr"], seat=rec["seat_handle"], prompt=rec["prompt"][:100]),
                        meta={"schedule_id": rec["schedule_id"], "schedule_action": "cron"},
                        extra={"schedule": rec},
                    )
                lines = [
                    t("dispatch.schedule_created", run_locale, sid=r["schedule_id"], expr=r["expr"], seat=r["seat_handle"], prompt=r["prompt"][:100])
                    for r in created_recs
                ]
                return _note_reply(
                    "\n".join(lines),
                    meta={"schedule_ids": [r["schedule_id"] for r in created_recs], "schedule_action": "cron"},
                    extra={"schedule": created_recs[0], "schedules": created_recs},
                )
            if sub == "pause":
                if not arg:
                    raise ValueError(t("dispatch.syntax", run_locale, command='/schedule pause <schedule_id>'))
                rec = self.scheduler.pause_schedule(arg.split()[0], room_id=room_id)
                if rec is None:
                    raise ValueError(t("dispatch.unknown_schedule", run_locale, sid=arg))
                return _note_reply(t("dispatch.schedule_pause", run_locale, sid=rec["schedule_id"]), extra={"schedule": rec})
            if sub == "resume":
                if not arg:
                    raise ValueError(t("dispatch.syntax", run_locale, command='/schedule resume <schedule_id>'))
                rec = self.scheduler.resume_schedule(arg.split()[0], room_id=room_id)
                if rec is None:
                    raise ValueError(t("dispatch.unknown_schedule", run_locale, sid=arg))
                return _note_reply(t("dispatch.schedule_resume", run_locale, sid=rec["schedule_id"]), extra={"schedule": rec})
            if sub == "delete":
                if not arg:
                    raise ValueError(t("dispatch.syntax", run_locale, command='/schedule delete <schedule_id>'))
                sid = arg.split()[0]
                ok = self.scheduler.delete_schedule(sid, room_id=room_id)
                if not ok:
                    raise ValueError(t("dispatch.unknown_schedule", run_locale, sid=sid))
                return _note_reply(t("dispatch.schedule_deleted", run_locale, sid=sid), extra={"deleted": True, "schedule_id": sid})

        if name == "diff":
            parts_out: List[str] = []
            diff_data: Dict[str, Any] = {"workspace": workspace, "git_status": "", "diff_stat": "", "worktrees": []}
            if workspace and Path(workspace).is_dir():
                repo = self.worktrees.inspect_repo(workspace)
                if repo.get("is_git") and repo.get("git_root"):
                    gr = str(repo["git_root"])
                    p_st = subprocess.run(["git", "status", "--short"], cwd=gr, capture_output=True, text=True, timeout=15)
                    p_df = subprocess.run(["git", "diff", "--stat"], cwd=gr, capture_output=True, text=True, timeout=15)
                    diff_data["git_status"] = redact_text((p_st.stdout or "").strip())
                    diff_data["diff_stat"] = redact_text((p_df.stdout or "").strip())
                    parts_out.append(t("dispatch.diff_header", run_locale, workspace=gr, status=diff_data["git_status"] or t("value.clean", run_locale)))
                    if diff_data["diff_stat"]:
                        parts_out.append(diff_data["diff_stat"])
                else:
                    parts_out.append(t("dispatch.diff_nongit", run_locale, workspace=workspace))
            else:
                parts_out.append(t("dispatch.diff_empty", run_locale))
            wts = self.worktrees.list_worktrees(room_id)
            diff_data["worktrees"] = wts
            for wt in wts:
                parts_out.append(
                    t("dispatch.diff_wt", run_locale, seat=wt["seat_handle"], state=t("value.clean" if wt["clean"] else "value.dirty", run_locale), count=len(wt.get("changed_files") or []))
                )
            return _note_reply("\n".join(parts_out), meta={"diff": diff_data}, extra={"diff": diff_data})

        if name == "context":
            events = self.log.list_events(room_id, limit=500)
            sessions = list(self.log.list_seat_sessions(room_id).values())
            goals = self.ledger.list_goals(room_id, open_only=True)
            atts = self.attachments.list_attachments(room_id)
            extra_dirs = list(room.get("extra_dirs") or [])
            ctx = {
                "events_count": len(events),
                "latest_seq": int(events[-1]["seq"]) if events else 0,
                "workspace": workspace,
                "extra_dirs": extra_dirs,
                "sessions": [
                    {
                        "seat": s["seat_handle"],
                        "thread_id": s.get("external_thread_id", ""),
                        "last_projected_seq": s.get("last_projected_seq", 0),
                        "worktree_path": s.get("worktree_path", ""),
                    }
                    for s in sessions
                ],
                "open_goals": len(goals),
                "attachments": len(atts),
            }
            lines = [
                t("dispatch.context", run_locale, **ctx),
                t("dispatch.workspace", run_locale, workspace=workspace or "—") + (t("dispatch.extra_dirs", run_locale, paths=", ".join(extra_dirs)) if extra_dirs else ""),
            ]
            for s in ctx["sessions"]:
                lines.append(f"- @{s['seat']}: seq={s['last_projected_seq']} thread=`{s['thread_id'] or 'new'}`")
            return _note_reply("\n".join(lines), meta={"context": ctx}, extra={"context": ctx})

        if name == "usage":
            sessions = list(self.log.list_seat_sessions(room_id).values())
            goals = self.ledger.list_goals(room_id, open_only=False, limit=20)
            usage_summary: Dict[str, Any] = {
                "seats": {s["seat_handle"]: s.get("last_usage") or {} for s in sessions},
                "goals": [
                    {
                        "goal_id": g["goal_id"],
                        "seat": g["seat_handle"],
                        "status": g["status"],
                        "used_tokens": g["used_tokens"],
                        "used_usd": g["used_usd"],
                        "used_seconds": g["used_seconds"],
                    }
                    for g in goals
                ],
            }
            lines = [t("dispatch.usage", run_locale)]
            for s in sessions:
                lu = s.get("last_usage") or {}
                if lu:
                    cost = f"${lu['cost_usd']:.4f}" if isinstance(lu.get("cost_usd"), (int, float)) else "—"
                    lines.append(t("dispatch.seat_usage", run_locale, seat=s["seat_handle"], tokens=lu.get("total_tokens", "—"), cost=cost))
            for g in usage_summary["goals"][:5]:
                lines.append(
                    f"- Goal `{g['goal_id']}` (@{g['seat']}, {g['status']}): "
                    f"{g['used_tokens']} tokens · ${float(g['used_usd']):.4f} · {g['used_seconds']}s"
                )
            if len(lines) == 1:
                lines.append(t("dispatch.usage_empty", run_locale))
            return _note_reply("\n".join(lines), meta={"usage": usage_summary}, extra={"usage": usage_summary})

        if name == "tasks":
            runs = self.log.list_active_runs(room_id=room_id, limit=None)
            goals = self.ledger.list_open_goals(room_id=room_id)
            wfs = self.workflows.list_workflows(room_id, open_only=True, limit=None)
            scheds = self.scheduler.list_schedules(room_id=room_id, status="active", limit=None)
            tasks_data = {"active_runs": runs, "open_goals": goals, "active_workflows": wfs, "active_schedules": scheds}
            lines = [
                t("dispatch.tasks", run_locale, runs=len(runs), goals=len(goals), workflows=len(wfs), schedules=len(scheds))
            ]
            for g in goals:
                lines.append(f"- Goal `{g['goal_id']}` (@{g['seat_handle']}): {g['status']} — {g['objective'][:80]}")
            for w in wfs:
                lines.append(f"- Workflow `{w['workflow_id']}` ({w['kind']}): {w['status']} step {w['current_step_index']}/{len(w['steps'])}")
            for sc in scheds:
                lines.append(f"- Schedule `{sc['schedule_id']}` (@{sc['seat_handle']}): {sc['kind']} `{sc['expr']}`")
            return _note_reply("\n".join(lines), meta={"tasks": True}, extra={"tasks": tasks_data})

        if name == "add-dir":
            clean_dir = _MENTION_RE.sub("", arg).strip()
            if not clean_dir:
                raise ValueError(t("dispatch.syntax", run_locale, command='/add-dir <path>'))
            updated_room = self.log.add_room_dir(room_id, clean_dir)
            return _note_reply(
                t("dispatch.add_dir", run_locale, path=clean_dir, count=len(updated_room.get("extra_dirs") or [])),
                meta={"extra_dirs": updated_room.get("extra_dirs") or []},
                extra={"extra_dirs": updated_room.get("extra_dirs") or []},
            )

        if name == "worktree":
            sub = parsed_slash.subcommand or "status"
            if sub == "enable":
                repo_info = self.worktrees.inspect_repo(workspace) if workspace else {}
                can_provision = bool(self.worktrees.is_enabled() and repo_info.get("is_git") and repo_info.get("has_commits"))
                self.activate_isolation(room, target_handles, provision=can_provision)
                return _note_reply(t("dispatch.wt_enabled", run_locale), extra={"worktree_enabled": True})
            if sub == "disable":
                self.log.set_room_worktree_enabled(room_id, False)
                return _note_reply(t("dispatch.wt_disabled", run_locale), extra={"worktree_enabled": False})
            if sub == "status":
                wts = self.worktrees.list_worktrees(room_id)
                plan = self.worktrees.plan_writer_isolation(workspace, target_handles, provision=False) if workspace else {"mode": "no_workspace"}
                lines = [t("dispatch.wt_status", run_locale, mode=plan.get("mode"), count=len(wts))]
                for wt in wts:
                    lines.append(t("dispatch.wt_state", run_locale, seat=wt["seat_handle"], path=wt["worktree_path"], state=t("value.clean" if wt["clean"] else "value.dirty", run_locale), count=len(wt["changed_files"])))
                return _note_reply("\n".join(lines), extra={"worktrees": wts, "plan": plan})
            if sub == "create":
                if not workspace:
                    raise ValueError(t("dispatch.wt_need_ws", run_locale))
                plan = self.activate_isolation(room, target_handles, provision=True)
                return _note_reply(
                    t("dispatch.wt_create", run_locale, mode=plan["mode"], seats=", ".join("@"+h for h in target_handles)),
                    extra={"plan": plan},
                )
            if sub == "diff":
                if len(targets) == 1:
                    seat = targets[0]["handle"]
                    prev = self.worktrees.preview_patch(room_id, seat, workspace=workspace)
                    return _note_reply(
                        t("dispatch.wt_diff", run_locale, seat=seat, base=prev["base_commit"][:12], digest=prev["patch_sha256"][:12], apply=t("value.yes" if prev["can_apply"] else "value.no", run_locale), diff=prev["diff_stat"] or "—"),
                        extra={"preview": prev},
                    )
                existing_wts = {wt["seat_handle"] for wt in self.worktrees.list_worktrees(room_id, lightweight=True)}
                diff_seats = [h for h in target_handles if h in existing_wts]
                if not diff_seats:
                    return _note_reply(t("dispatch.wt_status", run_locale, mode="none", count=0), extra={"previews": {}})
                previews: Dict[str, Any] = {}
                lines = []
                for seat in diff_seats:
                    prev = self.worktrees.preview_patch(room_id, seat, workspace=workspace)
                    previews[seat] = prev
                    lines.append(
                        t("dispatch.wt_diff", run_locale, seat=seat, base=prev["base_commit"][:12], digest=prev["patch_sha256"][:12], apply=t("value.yes" if prev["can_apply"] else "value.no", run_locale), diff=prev["diff_stat"] or "—")
                    )
                first_prev = previews[diff_seats[0]]
                return _note_reply("\n\n".join(lines), extra={"preview": first_prev, "previews": previews})
            if sub == "apply":
                if len(targets) == 1:
                    seat = targets[0]["handle"]
                else:
                    existing_wts = [wt["seat_handle"] for wt in self.worktrees.list_worktrees(room_id, lightweight=True) if wt["seat_handle"] in target_handles]
                    if len(existing_wts) == 1:
                        seat = existing_wts[0]
                    else:
                        raise ValueError(
                            f"`/worktree apply` needs a seat when multiple worktrees are active "
                            f"({', '.join('@' + h for h in (existing_wts or target_handles))}). Example: `/worktree apply @codex <base> <sha>`."
                        )
                clean_arg = _MENTION_RE.sub("", arg).strip()
                toks = clean_arg.split()
                if len(toks) < 2:
                    prev = self.worktrees.preview_patch(room_id, seat, workspace=workspace)
                    raise ValueError(
                        t("dispatch.wt_need_hash", run_locale, base=prev["base_commit"], digest=prev["patch_sha256"])
                    )
                res = self.worktrees.apply_patch(room_id, seat, expected_base_commit=toks[0], expected_patch_sha256=toks[1], workspace=workspace)
                return _note_reply(
                    t("dispatch.wt_apply", run_locale, seat=seat, count=len(res["changed_files"]), applied=t("value.yes" if res["applied"] else "value.no", run_locale)),
                    extra={"apply": res},
                )
            if sub == "prune":
                with self.log.worktree_change(room_id) as conn:
                    res = self.worktrees.prune_worktrees(room_id)
                    pruned_handles = [p["seat_handle"] for p in (res.get("pruned") or []) if p.get("seat_handle")]
                    if pruned_handles:
                        conn.executemany(
                            "DELETE FROM room_worktree_bindings WHERE room_id = ? AND seat_handle = ?",
                            [(room_id, h) for h in pruned_handles],
                        )
                        rem = conn.execute(
                            "SELECT 1 FROM room_worktree_bindings WHERE room_id = ? LIMIT 1", (room_id,)
                        ).fetchone()
                        if rem is None and not room.get("primary_writer"):
                            self.log.set_room_worktree_enabled(room_id, False, connection=conn)
                return _note_reply(
                    t("dispatch.wt_prune", run_locale, pruned=len(res["pruned"]), skipped=len(res["skipped_dirty"])),
                    extra={"prune": res},
                )

        if name in ("model", "effort", "mode"):
            clean_arg = _MENTION_RE.sub("", arg).strip()
            if not clean_arg:
                if name == "model":
                    cur = ", ".join(f"@{c['handle']}={c.get('model') or 'default'}" for c in targets)
                    return _note_reply(cur, meta={"model": cur}, extra={"model": cur})
                raise ValueError(t("dispatch.syntax", run_locale, command=f"/{name} <value>"))
            val = clean_arg.split()[0].strip()
            if name == "mode":
                val = val.lower()
                if val not in VALID_ACCESS_MODES:
                    raise ValueError(t("dispatch.invalid_mode", run_locale, mode=val, valid=", ".join(sorted(VALID_ACCESS_MODES))))
            elif name == "effort":
                val = val.lower()
                if val not in ("off", "minimal", "low", "medium", "high", "xhigh", "max", "ultra"):
                    raise ValueError(t("dispatch.syntax", run_locale, command="/effort <off|low|medium|high|xhigh|max|ultra>"))
            tset = set(target_handles)
            updated_cfgs = []
            field_key = "access_mode" if name == "mode" else name
            for cfg in room.get("seat_configs") or []:
                copy = dict(cfg)
                if copy["handle"] in tset:
                    copy[field_key] = val
                updated_cfgs.append(copy)
            self.log.ensure_room(room_id=room_id, seat_configs=updated_cfgs)
            extra_notes = []
            if name == "mode":
                for c in targets:
                    pol = self.resolve_seat_access_policy(c.get("provider", ""), val, locale=run_locale)
                    if pol.get("blocked"):
                        extra_notes.append(t("dispatch.seat_unavailable", run_locale, seat=c["handle"], reason=pol.get("reason")))
            suffix = (" — " + "; ".join(extra_notes)) if extra_notes else ""
            return _note_reply(
                t("dispatch.set_value", run_locale, setting=name, seats=", ".join("@"+h for h in target_handles), value=val, suffix=suffix),
                meta={field_key: val},
                extra={field_key: val},
            )

        if name == "skills":
            ws_skills = discover_workspace_skills(workspace)
            lines = [t("dispatch.skills", run_locale, count=len(ws_skills))] + [
                f"- `/{sk['name']}` ({sk['origin']}): {sk['description']}" for sk in ws_skills[:30]
            ]
            return _note_reply("\n".join(lines), extra={"skills": ws_skills})

        if name == "agents":
            agy_agents = self._safe_call(getattr(self.agy, "list_agents", None), [])
            seats_desc = [f"- @{c['handle']} ({c.get('provider')}, model={c.get('model')}, enabled={c.get('enabled')})" for c in room.get("seat_configs") or []]
            ag_desc = [f"- agy agent `{a['name']}`: {a.get('description', '')}" for a in (agy_agents or [])[:20]]
            lines = [t("dispatch.agents", run_locale)] + seats_desc + ([t("dispatch.agy_agents", run_locale)] + ag_desc if ag_desc else [])
            return _note_reply("\n".join(lines), extra={"seats": room.get("seat_configs") or [], "agy_agents": agy_agents})

        if name == "mcp":
            lines = [t("dispatch.mcp", run_locale)]
            mcp_map: Dict[str, Any] = {}
            for cfg in room.get("seat_configs") or []:
                pol = self.resolve_seat_access_policy(
                    cfg.get("provider", ""),
                    cfg.get("access_mode") or room.get("default_access_mode") or "read-only",
                    locale=run_locale,
                )
                mcp_map[cfg["handle"]] = {
                    "provider": cfg.get("provider"),
                    "effective_access_mode": pol["effective_access_mode"],
                    "blocks_mcp_mutations": pol["blocks_mcp_mutations"],
                    "enforcement": pol["enforcement"],
                }
                lines.append(
                    f"- @{cfg['handle']} ({cfg.get('provider')}): mode=`{pol['effective_access_mode']}` "
                    f"blocks_mcp_mutations={pol['blocks_mcp_mutations']} ({pol['enforcement']})"
                )
            return _note_reply("\n".join(lines), extra={"mcp": mcp_map})

        if name == "hooks":
            hooks_found: List[str] = []
            if workspace:
                ws = Path(workspace)
                for rel in (".claude/settings.json", ".agents/hooks", ".git/hooks"):
                    cand = ws / rel
                    if cand.exists():
                        hooks_found.append(str(cand))
            lines = [
                t("dispatch.hooks", run_locale, bridge=t("value.yes" if self._interactive_approvals_enabled else "value.no", run_locale), worktrees=t("value.yes" if self.worktrees.is_enabled() else "value.no", run_locale), paths=", ".join(hooks_found) or "—")
            ]
            return _note_reply("\n".join(lines), extra={"hooks": hooks_found})

        return None

    def resume_workflow(self, room_id, workflow_id, *, verifier_seat="", wait_seconds=0, verify_only=False, reserved_request=None):
        wf = self.workflows.get_workflow(workflow_id)
        if not wf or wf["room_id"] != room_id:
            raise ValueError("Unknown workflow in room.")
        verifier = normalize_seat_handle(verifier_seat) if str(verifier_seat or "").strip() else wf["verifier_seat"]
        builders = {step["seat"] or wf["builder_seat"] for step in wf["steps"]}
        if verifier and verifier in builders:
            raise WorkflowError("Verification requires an independent seat.")
        if verify_only and not verifier:
            raise WorkflowError("Verification requires an independent seat.")
        remaining = {step["seat"] or wf["builder_seat"] for step in wf["steps"] if step["status"] != "completed"}
        if not verify_only and wf["status"] == "rejected":
            failed_indices = (wf.get("verifier_result") or {}).get("evidence_audit", {}).get("failed_step_indices") or []
            if failed_indices:
                for idx in failed_indices:
                    if isinstance(idx, int) and 0 <= idx < len(wf["steps"]):
                        remaining.add(wf["steps"][idx].get("seat") or wf["builder_seat"])
            else:
                remaining.add(wf["builder_seat"])
        handles = remaining | ({verifier} if verifier else set())
        room = self.log.get_room(room_id)
        if not handles or not handles.issubset({cfg["handle"] for cfg in room["seat_configs"] if cfg["enabled"]}):
            raise WorkflowError("Workflow requires enabled seats for its remaining roles.")
        return self.send_message(room_id=room_id, prompt="", explicit_targets=sorted(handles),
                                 workflow_id=workflow_id, workflow_verifier=verifier, workflow_verify_only=verify_only,
                                 wait_seconds=wait_seconds, reserved_request=reserved_request)

    def send_message(
        self,
        *,
        room_id: str,
        prompt: str,
        mode: str = "chat",
        explicit_targets: Optional[Sequence[str]] = None,
        attachment_ids: Optional[Sequence[str]] = None,
        timeout: Optional[int] = None,
        wait_seconds: int = 0,
        client_request_id: Optional[str] = None,
        scheduled_limits: Optional[Dict[str, float]] = None,
        confirmed_resume_revision: Optional[int] = None,
        reserved_request: Optional[tuple[str, str]] = None,
        workflow_id: str = "",
        workflow_verifier: str = "",
        workflow_verify_only: bool = False,
    ) -> Dict[str, Any]:
        room = self.log.get_room(room_id)
        if room is None:
            raise ValueError(f"Unknown room_id: {room_id}")

        if attachment_ids is not None and (
            not isinstance(attachment_ids, (list, tuple)) or any(not isinstance(aid, str) for aid in attachment_ids)
        ):
            raise ValueError(t("attachment.invalid_ids", self._effective_locale()))
        dedup_req_id = str(client_request_id or "").strip()
        if dedup_req_id:
            res_dedup = self.ledger.reserve_request(
                dedup_req_id,
                scope_room_id=room_id,
                action="send",
                payload={
                    "prompt": str(prompt or ""),
                    "mode": str(mode or "chat"),
                    "explicit_targets": list(explicit_targets or []),
                    **({"attachment_ids": list(attachment_ids)} if attachment_ids else {}),
                    **({"confirmed_resume_revision": confirmed_resume_revision} if confirmed_resume_revision is not None else {}),
                },
            )
            if not res_dedup["created"]:
                rec = res_dedup["record"]
                cached_res = dict(rec.get("result") or {})
                if rec.get("run_id") and "run" not in cached_res:
                    cached_res["run"] = self.log.get_run(rec["run_id"])
                return {
                    "deduplicated": True,
                    "request_status": rec["status"],
                    "run_id": rec.get("run_id", ""),
                    "room_id": room_id,
                    **cached_res,
                }

        seat_configs: List[Dict[str, Any]] = room["seat_configs"]
        clean_prompt = redact_text(str(prompt or "").strip())
        parsed_slash = parse_slash_command(clean_prompt) if clean_prompt else None

        if scheduled_limits is not None:
            if parsed_slash or len(explicit_targets or []) != 1:
                raise ValueError(t("scheduler.commands", self._effective_locale()))
            cfg = next((c for c in seat_configs if c["handle"] == explicit_targets[0]), {})
            if not cfg.get("enabled") or ("usd" in scheduled_limits and cfg.get("provider") != "claude"):
                raise ValueError(t("scheduler.policy", self._effective_locale()))

        if attachment_ids and (parsed_slash is not None or mode != "chat"):
            raise ValueError(t("attachment.chat_only", self._effective_locale()))

        # Concile-native meta slash commands (`/stop [@seat]`, `/discuss`).
        if parsed_slash and parsed_slash.name == "stop":
            stop_seat_handles: Optional[List[str]] = None
            if _MENTION_RE.search(clean_prompt):
                stop_seat_handles = [c["handle"] for c in parse_mentions(
                    clean_prompt, seat_configs, locale=self._effective_locale(), include_disabled=True,
                )]
            elif explicit_targets:
                stop_seat_handles = [c["handle"] for c in parse_mentions(
                    " ".join("@" + normalize_seat_handle(h) for h in explicit_targets),
                    seat_configs, locale=self._effective_locale(), include_disabled=True,
                )]
            stopped = self.stop_room_run(room_id, seat_handles=stop_seat_handles)
            stop_req, stop_scope = reserved_request or (dedup_req_id, room_id)
            if stop_req:
                self.ledger.update_request(
                    stop_req, scope_room_id=stop_scope, status="completed",
                    result={"room_id": room_id, "stopped": stopped.get("stopped", [])},
                )
            return {
                "run_id": "",
                "round_id": "",
                "room_id": room_id,
                "targets": list(stop_seat_handles or []),
                "question_event_id": "",
                "stopped": stopped.get("stopped", []),
                "run": None,
            }
        if parsed_slash and parsed_slash.name == "discuss":
            mode = "discuss"
            clean_prompt = parsed_slash.arg
            parsed_slash = None

        if mode == "discuss":
            targets = [c for c in seat_configs if c.get("enabled")]
        elif explicit_targets:
            addresses = " ".join("@" + normalize_seat_handle(h) for h in explicit_targets)
            targets = parse_mentions(addresses, seat_configs, locale=self._effective_locale())
        elif parsed_slash and parsed_slash.name == "goal":
            # I1: For `/goal`, only leading `@mentions` select target seats; `@mentions` inside the
            # objective text remain plain data and never steer seat selection.
            if parsed_slash.leading_mentions:
                targets = parse_mentions(" ".join(f"@{m}" for m in parsed_slash.leading_mentions), seat_configs, locale=self._effective_locale())
            else:
                targets = [c for c in seat_configs if c.get("enabled")]
        else:
            targets = parse_mentions(clean_prompt, seat_configs, locale=self._effective_locale())

        run_locale = self._effective_locale()

        def _reject_pre_dispatch(exc: Exception) -> None:
            req_id, req_scope = reserved_request or (dedup_req_id, room_id)
            if req_id:
                try:
                    self.ledger.update_request(
                        req_id,
                        scope_room_id=req_scope,
                        status="failed",
                        result={"error": redact_text(str(exc))[:400]},
                    )
                except Exception:
                    pass
            raise exc

        if not targets:
            _reject_pre_dispatch(ValueError(t("error.no_active_seats", run_locale)))

        attachment_inputs = []
        if attachment_ids:
            if any(cfg["provider"] != "codex" or not cfg.get("enabled") for cfg in targets):
                _reject_pre_dispatch(ValueError(t("attachment.target", run_locale)))
            try:
                with use_locale(run_locale):
                    attachment_inputs = self.attachments.codex_inputs(room_id, attachment_ids, [cfg["handle"] for cfg in targets])
            except (ValueError, PermissionError) as att_exc:
                _reject_pre_dispatch(att_exc)

        # P1-C2 / P1-C3: Pre-dispatch capability validation & Concile control/inspection slash commands
        # BEFORE appending any chat event or mutating any provider!
        command_entry = None
        skill_text = ""
        if parsed_slash is not None and parsed_slash.name != "goal":
            catalog = self._slash_catalog(room, room.get("workspace_path") or "", run_locale,
                                          discover=parsed_slash.name not in COMMAND_SPECS_BY_NAME,
                                          probe_interview=parsed_slash.name == "grill-me")
            try:
                command_entry = validate_slash_dispatch(parsed_slash, targets, catalog=catalog,
                                                        worktrees_enabled=self.worktrees.is_enabled())
            except (ValueError, PermissionError) as slash_exc:
                _reject_pre_dispatch(slash_exc)
            if command_entry and command_entry.get("path") and command_entry["execution_kind"] == "prompt_template":
                skill_text = redact_text(read_workspace_skill(command_entry, room.get("workspace_path") or ""))
            concile_slash_out = self._handle_concile_slash(
                room=room,
                targets=targets,
                parsed_slash=parsed_slash,
                run_locale=run_locale,
                explicit_targets=explicit_targets,
            )
            if concile_slash_out is not None:
                if dedup_req_id:
                    self.ledger.update_request(
                        dedup_req_id,
                        scope_room_id=room_id,
                        status="completed",
                        result=concile_slash_out,
                    )
                return concile_slash_out

        # P0-A1, P0-B3 & Multi-Seat Consensus: Validate `/goal` syntax, control actions,
        # and durable goal lifecycle BEFORE appending any event or invoking any provider.
        seat_goals: Dict[str, Dict[str, Any]] = {}
        active_goal: Optional[Dict[str, Any]] = None
        is_durable_goal_run = False
        if parsed_slash and parsed_slash.name == "goal":
            if parsed_slash.action == "invalid":
                _reject_pre_dispatch(ValueError(t("goal.invalid_syntax", run_locale, detail=parsed_slash.error)))
            goal_entries = self._slash_catalog(room, room.get("workspace_path") or "", run_locale, discover=False)
            if parsed_slash.action in ("status", "pause", "resume", "clear", "budget"):
                if not getattr(self, "_goal_lifecycle_enabled", False):
                    _reject_pre_dispatch(ValueError(
                        t(
                            "goal.control_unavailable",
                            run_locale,
                            subcommand=parsed_slash.subcommand,
                            seat=", ".join(f"@{c['handle']}" for c in targets),
                        )
                    ))
                if len(targets) == 1:
                    try:
                        validate_slash_dispatch(parsed_slash, targets, catalog=goal_entries)
                    except (ValueError, PermissionError) as goal_val_exc:
                        _reject_pre_dispatch(goal_val_exc)
                if parsed_slash.action in ("status", "pause", "clear", "budget"):
                    ctrl_req, ctrl_scope = reserved_request or (dedup_req_id, room_id)
                    if len(targets) == 1:
                        try:
                            ctrl_out = self._handle_goal_control(
                                room_id=room_id,
                                target_seat=targets[0],
                                parsed_slash=parsed_slash,
                                run_locale=run_locale,
                                client_request_id=ctrl_req,
                            )
                        except Exception as ctrl_exc:
                            if ctrl_req:
                                from concile.codex_adapter import CodexRpcRejectedError

                                is_known_reject = isinstance(ctrl_exc, (ValueError, PermissionError, CodexRpcRejectedError))
                                self.ledger.update_request(
                                    ctrl_req,
                                    scope_room_id=ctrl_scope,
                                    status=("failed" if is_known_reject else "outcome_unknown"),
                                    result={"error": redact_text(str(ctrl_exc))[:400]},
                                )
                            raise
                        if dedup_req_id:
                            self.ledger.update_request(
                                dedup_req_id,
                                scope_room_id=room_id,
                                status="completed",
                                result=ctrl_out,
                            )
                        return ctrl_out
                    # Multi-seat `/goal status|pause|clear|budget`: operate across all targeted seats with goals.
                    if parsed_slash.action == "status":
                        status_lines: List[str] = []
                        goals_by_seat: Dict[str, Dict[str, Any]] = {}
                        for cfg in targets:
                            h = cfg["handle"]
                            og = self.ledger.get_active_seat_goal(room_id, h)
                            if og is None:
                                all_g = self.ledger.list_goals(room_id, seat_handle=h, open_only=False, limit=1)
                                og = all_g[0] if all_g else None
                            if og is None:
                                continue
                            if str(cfg.get("provider") or "") == "codex":
                                og = self._observe_codex_goal_status(og)
                            observed = og.get("native_observation") or og
                            goals_by_seat[h] = og
                            status_lines.append(
                                t(
                                    "goal.status_note",
                                    run_locale,
                                    seat=f"@{h}",
                                    goal_id=og["goal_id"],
                                    status=observed["status"],
                                    objective=og["objective"],
                                    tokens=observed["used_tokens"],
                                    seconds=observed["used_seconds"],
                                )
                            )
                        if not goals_by_seat:
                            _reject_pre_dispatch(ValueError(
                                t("goal.none_found", run_locale, seat=", ".join(f"@{c['handle']}" for c in targets))
                            ))
                        first_g = next(iter(goals_by_seat.values()))
                        ev = self.log.append_event(
                            room_id,
                            author_seat="user",
                            kind="system_note",
                            content="\n".join(status_lines),
                            target_seats=list(goals_by_seat.keys()),
                            metadata={"goal_control": "status", "goal_ids": {h: g["goal_id"] for h, g in goals_by_seat.items()}},
                        )
                        multi_out = {
                            "run_id": "",
                            "round_id": "",
                            "room_id": room_id,
                            "targets": list(goals_by_seat.keys()),
                            "goal_id": first_g["goal_id"],
                            "goal": first_g,
                            "goals": goals_by_seat,
                            "question_event_id": ev["event_id"],
                            "run": None,
                        }
                        if dedup_req_id:
                            self.ledger.update_request(dedup_req_id, scope_room_id=room_id, status="completed", result=multi_out)
                        return multi_out
                    # Multi-seat pause / clear / budget
                    seats_with_goals = [
                        cfg for cfg in targets
                        if self.ledger.get_active_seat_goal(room_id, cfg["handle"]) is not None
                    ]
                    if not seats_with_goals:
                        _reject_pre_dispatch(ValueError(
                            t("goal.none_found", run_locale, seat=", ".join(f"@{c['handle']}" for c in targets))
                        ))
                    controlled_goals: Dict[str, Dict[str, Any]] = {}
                    ctrl_errors: Dict[str, str] = {}
                    first_err: Optional[Exception] = None
                    last_ev_id = ""
                    for cfg in seats_with_goals:
                        h = cfg["handle"]
                        try:
                            validate_slash_dispatch(parsed_slash, [cfg], catalog=goal_entries)
                            c_out = self._handle_goal_control(
                                room_id=room_id,
                                target_seat=cfg,
                                parsed_slash=parsed_slash,
                                run_locale=run_locale,
                                client_request_id=ctrl_req,
                            )
                            controlled_goals[h] = c_out["goal"]
                            last_ev_id = str(c_out.get("question_event_id") or last_ev_id)
                        except Exception as ctrl_exc:
                            if first_err is None:
                                first_err = ctrl_exc
                            ctrl_errors[h] = redact_text(str(ctrl_exc))[:300]
                    if not controlled_goals:
                        assert first_err is not None
                        if ctrl_req:
                            from concile.codex_adapter import CodexRpcRejectedError

                            is_known_reject = isinstance(first_err, (ValueError, PermissionError, CodexRpcRejectedError))
                            self.ledger.update_request(
                                ctrl_req,
                                scope_room_id=ctrl_scope,
                                status=("failed" if is_known_reject else "outcome_unknown"),
                                result={"error": redact_text(str(first_err))[:400]},
                            )
                        raise first_err
                    first_g = next(iter(controlled_goals.values()))
                    multi_out = {
                        "run_id": "",
                        "round_id": "",
                        "room_id": room_id,
                        "targets": list(controlled_goals.keys()),
                        "goal_id": first_g["goal_id"],
                        "goal": first_g,
                        "goals": controlled_goals,
                        **({"skipped": ctrl_errors} if ctrl_errors else {}),
                        "question_event_id": last_ev_id,
                        "run": None,
                    }
                    if dedup_req_id:
                        self.ledger.update_request(dedup_req_id, scope_room_id=room_id, status="completed", result=multi_out)
                    return multi_out
                # `/goal resume [goal_id]`
                req_gid = parsed_slash.arg.strip()
                if req_gid:
                    cand = self.ledger.get_goal(req_gid)
                    owner_cfg = next((c for c in targets if cand and c["handle"] == cand["seat_handle"]), None)
                    if cand is None or cand["room_id"] != room_id or owner_cfg is None:
                        _reject_pre_dispatch(ValueError(t("goal.none_found", run_locale, seat=", ".join(f"@{c['handle']}" for c in targets))))
                    try:
                        validate_slash_dispatch(parsed_slash, [owner_cfg], catalog=goal_entries)
                    except (ValueError, PermissionError) as goal_val_exc:
                        _reject_pre_dispatch(goal_val_exc)
                    targets = [owner_cfg]
                    resume_pairs = [(owner_cfg, cand)]
                else:
                    resume_pairs = []
                    first_skip_err: Optional[Exception] = None
                    for cfg in targets:
                        cand = self.ledger.get_active_seat_goal(room_id, cfg["handle"])
                        if cand is None:
                            continue
                        try:
                            validate_slash_dispatch(parsed_slash, [cfg], catalog=goal_entries)
                        except (ValueError, PermissionError) as goal_val_exc:
                            if len(targets) == 1:
                                _reject_pre_dispatch(goal_val_exc)
                            if first_skip_err is None:
                                first_skip_err = goal_val_exc
                            continue
                        resume_pairs.append((cfg, cand))
                    if not resume_pairs:
                        if first_skip_err is not None:
                            _reject_pre_dispatch(first_skip_err)
                        _reject_pre_dispatch(ValueError(t("goal.none_found", run_locale, seat=", ".join(f"@{c['handle']}" for c in targets))))
                    targets = [cfg for cfg, _ in resume_pairs]
                for cfg, cand in resume_pairs:
                    t_handle = cfg["handle"]
                    t_provider = str(cfg.get("provider") or "")
                    if cand["status"] in TERMINAL_GOAL_STATUSES:
                        _reject_pre_dispatch(ValueError(
                            t("goal.terminal_cannot_resume", run_locale, goal_id=cand["goal_id"], status=cand["status"])
                        ))
                    if confirmed_resume_revision is not None:
                        if (cand["status"] != "created" or cand["revision"] != confirmed_resume_revision
                                or cand["checkpoint"].get("resume_request_id") != dedup_req_id):
                            _reject_pre_dispatch(StaleInteractionError(t("goal.resume_stale", run_locale)))
                    elif cand["status"] in ("created", "active", "waiting_approval", "waiting_input"):
                        _reject_pre_dispatch(ValueError(
                            t("goal.already_running", run_locale, goal_id=cand["goal_id"], seat=f"@{t_handle}")
                        ))
                    if cand["status"] == "needs_reconcile":
                        _reject_pre_dispatch(ValueError(t("goal.needs_reconcile", run_locale, goal_id=cand["goal_id"])))
                    if cand["status"] in ("clear_requested", "pause_requested"):
                        _reject_pre_dispatch(ValueError(
                            f"Goal `{cand['goal_id']}` has an unconfirmed control request (`{cand['status']}`); "
                            f"reconcile or finish `/goal clear` / `/goal pause` before resuming."
                        ))
                    exhausted, detail = self._check_goal_budget_exhausted(cand)
                    if exhausted:
                        if cand["status"] != "budget_limited":
                            self.ledger.transition_goal(cand["goal_id"], status="budget_limited")
                        _reject_pre_dispatch(ValueError(t("goal.budget_exhausted", run_locale, goal_id=cand["goal_id"], detail=detail)))
                    if cand.get("external_thread_id"):
                        key = session_lease_key(t_provider, self._session_instance(cfg), cand["external_thread_id"])
                        if self.ledger.get_lease(key):
                            _reject_pre_dispatch(LeaseConflictError("Cannot resume while the provider session is leased."))
                    seat_goals[t_handle] = cand
                active_goal = seat_goals.get(targets[0]["handle"])
                is_durable_goal_run = bool(seat_goals)
            else:
                try:
                    validate_slash_dispatch(parsed_slash, targets, catalog=goal_entries)
                except (ValueError, PermissionError) as goal_val_exc:
                    _reject_pre_dispatch(goal_val_exc)
                durable_targets: List[Dict[str, Any]] = []
                for cfg in targets:
                    t_handle = cfg["handle"]
                    t_provider = str(cfg.get("provider") or "")
                    if self._adapter_for(t_provider) is None:
                        _reject_pre_dispatch(ValueError(
                            t(
                                "goal.unsupported_provider",
                                run_locale,
                                seat=f"@{t_handle}",
                                provider=t_provider or "unknown",
                                subcommand="start",
                            )
                        ))
                    if t_provider == "antigravity" and parsed_slash.escaped:
                        _reject_pre_dispatch(ValueError(
                            t(
                                "goal.unsupported_provider",
                                run_locale,
                                seat=f"@{t_handle}",
                                provider=t_provider,
                                subcommand="--",
                            )
                        ))
                    if t_provider in _DURABLE_GOAL_PROVIDERS and getattr(self, "_goal_lifecycle_enabled", False):
                        existing_open = self.ledger.get_active_seat_goal(room_id, t_handle)
                        if existing_open is not None:
                            _reject_pre_dispatch(ValueError(
                                t(
                                    "goal.already_active",
                                    run_locale,
                                    seat=f"@{t_handle}",
                                    goal_id=existing_open["goal_id"],
                                    status=existing_open["status"],
                                )
                            ))
                        durable_targets.append(cfg)
                is_durable_goal_run = bool(durable_targets)

        # I8 / D4: Reject embedded AGY slash command tokens inside native AGY slash arguments pre-event!
        if parsed_slash and parsed_slash.name in AGY_NATIVE_SLASH and parsed_slash.action in ("run", "start"):
            agy_targets = [c for c in targets if c.get("provider") == "antigravity"]
            if agy_targets:
                embedded_tok = find_embedded_agy_slash(parsed_slash.arg)
                if embedded_tok:
                    _reject_pre_dispatch(ValueError(
                        f"Embedded slash token `{embedded_tok}` inside native Antigravity `/{parsed_slash.name}` "
                        f"cannot be safely sent on `agy --print` (unanchored body scanner; no separate literal field)."
                    ))

        # P0-A3 & D3: Fail-closed dispatch guard when EVERY targeted seat has an unavailable/blocked access policy.
        seat_scopes = {cfg["handle"]: self._seat_execution_scope(room, cfg) for cfg in targets}
        dispatch_policy_hashes = {cfg["handle"]: self._compute_seat_policy_hash(room_id, cfg["handle"], room=room) for cfg in targets}
        target_policies: Dict[str, Dict[str, Any]] = {}
        for cfg in targets:
            cfg_mode = seat_scopes[cfg["handle"]][1]
            target_policies[cfg["handle"]] = self.resolve_seat_access_policy(
                cfg.get("provider", ""),
                cfg_mode,
                locale=run_locale,
            )
        verifier_handle = workflow_verifier if workflow_id else ""
        if parsed_slash and parsed_slash.name in WORKFLOW_KINDS and len(targets) > 1:
            ro_candidates = [
                c["handle"]
                for c in targets
                if not self.resolve_seat_access_policy(c.get("provider", ""), "read-only", locale=run_locale).get("blocked")
            ]
            # Use an independent strict read-only verifier when available (e.g. @claude / @pi);
            # otherwise run all targeted seats collaboratively step-by-step for multi-seat consensus.
            if ro_candidates:
                verifier_handle = ro_candidates[-1]
        writers = [handle for handle, policy in target_policies.items()
                   if handle != verifier_handle and not policy.get("blocked") and not policy.get("blocks_file_writes")]
        shared_writers = not room.get("worktree_enabled") and len(writers) > 1
        serial_chat = (
            shared_writers
            and not workflow_id
            and not (parsed_slash and parsed_slash.name in WORKFLOW_KINDS)
            and mode in ("chat", "discuss")
        )
        workflow_serial = bool(parsed_slash and parsed_slash.name in WORKFLOW_KINDS and not workflow_id)
        if shared_writers and not serial_chat and not workflow_serial:
            _reject_pre_dispatch(ValueError(t("worktree.parallel_writers", run_locale, seats=", ".join("@" + h for h in writers))))
        if all(target_policies[c["handle"]].get("blocked") for c in targets):
            first = targets[0]
            pol = target_policies[first["handle"]]
            _reject_pre_dispatch(ValueError(
                t(
                    "policy.mode_blocked",
                    run_locale,
                    seat=f"@{first['handle']}",
                    mode=pol["configured_access_mode"],
                    reason=pol.get("reason") or pol["effective_access_mode"],
                )
            ))

        if is_durable_goal_run and not seat_goals and parsed_slash is not None:
            # D4: Objective is strictly the user's explicit `/goal` argument (never peer history).
            for cfg in targets:
                if str(cfg.get("provider") or "") in _DURABLE_GOAL_PROVIDERS and getattr(self, "_goal_lifecycle_enabled", False):
                    seat_goals[cfg["handle"]] = self.ledger.create_goal(
                        room_id=room_id,
                        seat_handle=cfg["handle"],
                        provider=str(cfg.get("provider") or "codex"),
                        objective=parsed_slash.arg,
                        status="created",
                        require_free_owner=True,
                        expected_workspace=room["workspace_path"],
                    )
            active_goal = seat_goals.get(targets[0]["handle"]) or (next(iter(seat_goals.values())) if seat_goals else None)
        elif is_durable_goal_run and seat_goals:
            # Competing resumes must not enqueue two attempts from a single revision.
            for h, g_rec in list(seat_goals.items()):
                seat_goals[h] = self.ledger.transition_goal(
                    g_rec["goal_id"], status="active", expected_revision=g_rec["revision"],
                )
            active_goal = seat_goals.get(targets[0]["handle"]) or next(iter(seat_goals.values()))
        active_goal_id = active_goal["goal_id"] if active_goal else ""
        multi_seat_goal = bool(parsed_slash and parsed_slash.name == "goal" and len(targets) > 1)

        active_workflow_id = workflow_id
        if parsed_slash and parsed_slash.name in WORKFLOW_KINDS:
            native_review = parsed_slash.name == "review"
            native_agy_wf = (
                len(targets) == 1
                and targets[0].get("provider") == "antigravity"
                and parsed_slash.name in ("teamwork", "swarm", "learn")
            )
            default_obj = "uncommitted" if native_review else ("Capture key lessons from this conversation" if parsed_slash.name == "learn" else "")
            workers = [c["handle"] for c in targets if c["handle"] != verifier_handle] or [targets[0]["handle"]]
            single_native_steps = (
                [{"name": parsed_slash.name, "title": clean_prompt, "seat": workers[0]}]
                if (native_review and len(workers) == 1) or native_agy_wf
                else None
            )
            wf = self.workflows.start_workflow(
                room_id, parsed_slash.name, parsed_slash.arg or default_obj,
                builder_seat=workers[0], worker_seats=workers,
                verifier_seat=verifier_handle,
                verifier_budget={"max_seconds": min(int(timeout) if timeout is not None else 3600, 300)},
                steps=single_native_steps,
            )
            active_workflow_id = wf["workflow_id"]

        round_id = f"rnd_{uuid.uuid4().hex[:8]}"
        question_ev: Optional[Dict[str, Any]] = None
        if clean_prompt:
            q_meta: Dict[str, Any] = {"mode": mode}
            if attachment_ids:
                q_meta["attachment_ids"] = list(dict.fromkeys(attachment_ids))
            if parsed_slash:
                q_meta["slash"] = parsed_slash.to_dict()
            if active_goal_id:
                q_meta["goal_id"] = active_goal_id
            if active_workflow_id:
                q_meta["workflow_id"] = active_workflow_id
            question_ev = self.log.append_event(
                room_id,
                author_seat="user",
                kind="question",
                content=clean_prompt,
                round_id=round_id,
                target_seats=[c["handle"] for c in targets],
                metadata=q_meta,
            )
        elif mode == "discuss":
            question_ev = self.log.append_event(
                room_id,
                author_seat="user",
                kind="system_note",
                content=t("dispatch.discuss", run_locale),
                round_id=round_id,
                target_seats=[c["handle"] for c in targets],
                metadata={"mode": "discuss"},
            )

        run = self.log.create_run(
            room_id=room_id,
            run_id=dedup_req_id if scheduled_limits is not None else None,
            round_id=round_id,
            mode=mode,
            prompt_preview=clean_prompt or t("dispatch.discuss_preview", run_locale),
            seat_configs=targets,
            goal_id=active_goal_id,
            expected_workspace=room["workspace_path"],
        )
        run_id = run["run_id"]
        if active_workflow_id:
            try:
                self.workflows.claim_driver(active_workflow_id, run_id)
            except WorkflowError:
                self.log.finish_run(run_id, status="cancelled")
                raise
        workspace = room.get("workspace_path") or ""
        seat_before_anchors: Dict[str, Dict[str, Any]] = {}
        seat_attempts: Dict[str, Dict[str, Any]] = {}
        ws_anchor_cache: Dict[str, Dict[str, Any]] = {}
        for cfg in targets:
            h = cfg["handle"]
            g_rec = seat_goals.get(h)
            if g_rec is None:
                continue
            if confirmed_resume_revision is not None and g_rec.get("checkpoint", {}).get("attempt_id"):
                previous = self.ledger.get_attempt(g_rec["checkpoint"]["attempt_id"]) or {}
                b_anchor = previous.get("workspace_anchor_after") or {}
            else:
                scope_ws = seat_scopes[h][0]
                if scope_ws not in ws_anchor_cache:
                    ws_anchor_cache[scope_ws] = capture_workspace_anchor(scope_ws)
                b_anchor = ws_anchor_cache[scope_ws]
            seat_before_anchors[h] = b_anchor
            seat_mode_init = str(
                cfg.get("access_mode") or room.get("default_access_mode") or "read-only"
            )
            seat_pol_init = target_policies.get(h) or self.resolve_seat_access_policy(
                cfg.get("provider", ""),
                seat_mode_init,
                locale=run_locale,
            )
            seat_attempts[h] = self.ledger.create_attempt(
                goal_id=g_rec["goal_id"],
                run_id=run_id,
                seat_handle=h,
                external_thread_id=str(g_rec.get("external_thread_id") or ""),
                status="reserved",
                workspace_anchor_before=b_anchor,
                external_effects={
                    "access_mode": str(seat_pol_init.get("effective_access_mode") or seat_mode_init),
                    "configured_access_mode": seat_mode_init,
                    "effective_access_mode": str(seat_pol_init.get("effective_access_mode") or seat_mode_init),
                    "policy_enforceable": bool(seat_pol_init.get("enforceable")),
                    "blocks_file_writes": bool(seat_pol_init.get("blocks_file_writes")),
                    "blocks_shell": bool(seat_pol_init.get("blocks_shell")),
                    "blocks_mcp_mutations": bool(seat_pol_init.get("blocks_mcp_mutations")),
                    "enforcement": str(seat_pol_init.get("enforcement") or ""),
                    "mutating_sent": False,
                },
            )
        active_attempt: Optional[Dict[str, Any]] = (
            seat_attempts.get(targets[0]["handle"]) or (next(iter(seat_attempts.values())) if seat_attempts else None)
        )
        if active_attempt is not None:
            with self.log._write() as conn:
                conn.execute("UPDATE runs SET attempt_id = ? WHERE run_id = ?", (active_attempt["attempt_id"], run_id))
        run_request, request_scope = reserved_request or (dedup_req_id, room_id)
        if run_request:
            self.ledger.update_request(
                run_request, scope_room_id=request_scope,
                status="in_flight", result={"room_id": room_id, "goal_id": active_goal_id},
                run_id=run_id,
                attempt_id=(active_attempt["attempt_id"] if active_attempt else ""),
            )
        done_ev = threading.Event()
        cancel_ev = threading.Event()
        seat_cancel_evs: Dict[str, threading.Event] = {c["handle"]: threading.Event() for c in targets}
        serial_lock = threading.Lock()
        pending_serial_seats: Set[str] = {c["handle"] for c in targets} if serial_chat else set()
        serial_cancelled_seats: Set[str] = set()
        with self._run_lock:
            self._run_events[run_id] = done_ev
            self._room_cancel_events.setdefault(room_id, []).append(cancel_ev)
            self._inflight_runs[run_id] = {
                "room_id": room_id,
                "cancel_ev": cancel_ev,
                "seat_cancel_evs": seat_cancel_evs,
                "cancelled_seats": set(),
                "serial_lock": serial_lock,
                "pending_serial_seats": pending_serial_seats,
                "serial_cancelled_seats": serial_cancelled_seats,
                "locale": run_locale,
            }
        if serial_chat and len(targets) > 1:
            wait_msg = t("status.queued_serial_peer", run_locale, seat="@" + targets[0]["handle"])
            with serial_lock:
                for waiting_cfg in targets[1:]:
                    if waiting_cfg["handle"] in pending_serial_seats:
                        self.log.update_run_seat(run_id, waiting_cfg["handle"], {"activity": wait_msg})
        self._ensure_cancel_watcher()

        effective_parallel = 1 if serial_chat else max(1, len(writers))
        is_long_horizon = bool(parsed_slash and parsed_slash.name in LONG_HORIZON_SLASH and parsed_slash.subcommand != "clear")
        try:
            goal_max_timeout = max(3600, int(os.environ.get("CONCILE_GOAL_TIMEOUT") or 28800))
        except ValueError:
            goal_max_timeout = 28800
        try:
            turn_default_timeout = max(60, int(os.environ.get("CONCILE_TURN_TIMEOUT") or 3600))
        except ValueError:
            turn_default_timeout = 3600
        try:
            turn_max_timeout = max(turn_default_timeout, int(os.environ.get("CONCILE_TURN_MAX_TIMEOUT") or 14400))
        except ValueError:
            turn_max_timeout = max(turn_default_timeout, 14400)
        try:
            turn_default_idle = max(30, int(os.environ.get("CONCILE_IDLE_TIMEOUT") or 900))
        except ValueError:
            turn_default_idle = 900
        explicit_timeout_passed = timeout is not None
        eff_req_timeout = int(timeout) if explicit_timeout_passed else turn_default_timeout
        if is_long_horizon:
            timeout_clamped = max(15, min(max(eff_req_timeout, goal_max_timeout), goal_max_timeout))
            idle_clamped = min(1800, timeout_clamped)
            turn_auto_max_timeout = timeout_clamped
        else:
            ceiling = max(3600, turn_max_timeout) if explicit_timeout_passed else max(3600, turn_default_timeout)
            timeout_clamped = max(15, min(eff_req_timeout, ceiling))
            idle_clamped = min(turn_default_idle, timeout_clamped)
            allow_auto_extend = (not explicit_timeout_passed) and (not scheduled_limits) and (not active_workflow_id)
            turn_auto_max_timeout = max(timeout_clamped, turn_max_timeout) if allow_auto_extend else timeout_clamped
        # RCA Addendum #4: Bound long-running goal timeout strictly by remaining durable `budget_seconds`!
        if active_goal is not None and active_goal.get("budget_seconds") is not None:
            rem_secs = max(1, int(active_goal["budget_seconds"]) - int(active_goal.get("used_seconds") or 0))
            timeout_clamped = min(timeout_clamped, rem_secs)
            idle_clamped = min(idle_clamped, timeout_clamped)
            turn_auto_max_timeout = min(turn_auto_max_timeout, timeout_clamped)
        deadline_timer = None
        if scheduled_limits and "seconds" in scheduled_limits:
            seconds = scheduled_limits["seconds"]
            timeout_clamped = min(timeout_clamped, max(1, int(seconds)))
            idle_clamped = min(idle_clamped, timeout_clamped)
            turn_auto_max_timeout = timeout_clamped
            deadline_timer = threading.Timer(seconds, self.stop_room_run, args=(room_id,), kwargs={"run_id": run_id})
            deadline_timer.daemon = True
            deadline_timer.start()
        slash_payload = parsed_slash.to_dict() if parsed_slash else None

        def _execute() -> None:
            results: List[Dict[str, Any]] = []
            res_lock = threading.Lock()

            def _run_seat(cfg: Dict[str, Any], *, workflow_prompt=None, workflow_schema=None,
                          parsed_slash=parsed_slash, slash_payload=slash_payload, timeout_clamped=timeout_clamped,
                          verifier=False, workflow_usd=None) -> None:
                handle = cfg["handle"]
                provider = cfg["provider"]
                model = cfg.get("model") or None
                effort = cfg.get("effort") or None
                seat_ws, access_mode = seat_scopes[handle]
                seat_policy = target_policies.get(handle) or self.resolve_seat_access_policy(
                    provider, access_mode, locale=run_locale
                )
                effective_access_mode = str(seat_policy.get("effective_access_mode") or access_mode)
                if verifier:
                    access_mode = "read-only"
                    seat_policy = self.resolve_seat_access_policy(provider, access_mode, locale=run_locale)
                    effective_access_mode = seat_policy["effective_access_mode"]
                profile = cfg.get("profile") or None
                run_key = f"{room_id}:{handle}"
                seat_goal = seat_goals.get(handle)
                seat_goal_id = seat_goal["goal_id"] if seat_goal else ""
                seat_attempt = seat_attempts.get(handle)
                seat_attempt_id = seat_attempt["attempt_id"] if seat_attempt else ""
                seat_before_anchor = seat_before_anchors.get(handle)
                seat_timeout_clamped = timeout_clamped
                seat_idle_clamped = idle_clamped
                seat_max_timeout = (
                    seat_timeout_clamped
                    if (workflow_prompt is not None or verifier or scheduled_limits)
                    else turn_auto_max_timeout
                )
                if seat_goal is not None and seat_goal.get("budget_seconds") is not None:
                    rem_secs_seat = max(1, int(seat_goal["budget_seconds"]) - int(seat_goal.get("used_seconds") or 0))
                    seat_timeout_clamped = min(seat_timeout_clamped, rem_secs_seat)
                    seat_idle_clamped = min(seat_idle_clamped, seat_timeout_clamped)
                    seat_max_timeout = seat_timeout_clamped

                def _finish_unstarted(cancelled):
                    if seat_attempt_id:
                        self.ledger.finish_unstarted_attempt(
                            seat_attempt_id, run_id=run_id, cancelled=cancelled,
                            resume=bool(parsed_slash and parsed_slash.action == "resume"),
                        )

                if seat_policy.get("blocked"):
                    _finish_unstarted(False)
                    block_msg = t(
                        "policy.mode_blocked",
                        run_locale,
                        seat=f"@{handle}",
                        mode=seat_policy.get("configured_access_mode") or access_mode,
                        reason=seat_policy.get("reason") or effective_access_mode,
                    )
                    self.log.update_run_seat(
                        run_id,
                        handle,
                        {
                            "status": "error",
                            "error": block_msg,
                            "activity": "",
                            "configured_access_mode": access_mode,
                            "effective_access_mode": effective_access_mode,
                            "duration_ms": 0,
                        },
                    )
                    with res_lock:
                        results.append({"handle": handle, "ok": False, "status": "error", "error": block_msg, "text": ""})
                    return
                seat_lock = self._get_seat_lock(room_id, handle)
                seat_cancel_ev = seat_cancel_evs.get(handle) or cancel_ev

                def _is_seat_cancelled() -> bool:
                    return cancel_ev.is_set() or seat_cancel_ev.is_set()

                def _stop_requested() -> bool:
                    return any(
                        directive["room_id"] == room_id
                        and (directive["cancel_all"] or handle in directive["cancel_seats"])
                        for directive in self.log.cancel_requested_runs([run_id])
                    )

                # Serialize concurrent turns per seat so a running session is NEVER corrupted
                # or raced by a second `--resume` process.
                acquired = seat_lock.acquire(blocking=False)
                if not acquired:
                    self.log.update_run_seat(
                        run_id,
                        handle,
                        {
                            "status": "queued",
                            "activity": t("status.queued_waiting", run_locale),
                        },
                    )
                    while not seat_lock.acquire(timeout=0.2):
                        if _is_seat_cancelled():
                            stopped = _stop_requested()
                            status = "cancelled" if stopped else "interrupted"
                            _finish_unstarted(stopped)
                            err_text = t("error.cancelled_queued", run_locale)
                            self.log.update_run_seat(
                                run_id,
                                handle,
                                {"status": status, "error": err_text, "activity": "", "duration_ms": 0},
                            )
                            with res_lock:
                                results.append({"handle": handle, "ok": False, "status": status, "error": err_text, "text": ""})
                            return

                started = time.monotonic()
                writer_fence = None
                seat_lease: Optional[Dict[str, Any]] = None
                session_lease: Optional[Dict[str, Any]] = None
                heartbeat_stop = threading.Event()
                seat_finished = threading.Event()
                mutating_sent_flag = [False]
                hold_for_recovery = False
                control_lock = threading.Lock()
                with self._run_lock:
                    self._active_seats[run_key] = {"provider": provider, "run_id": run_id, "room_id": room_id, "seat_handle": handle, "control_lock": control_lock}
                tot_toks = 0
                turn_cost_usd = 0.0
                try:
                    if _is_seat_cancelled():
                        stopped = _stop_requested()
                        status = "cancelled" if stopped else "interrupted"
                        _finish_unstarted(stopped)
                        err_text = t("error.cancelled_stop", run_locale)
                        self.log.update_run_seat(
                            run_id,
                            handle,
                            {"status": status, "error": err_text, "activity": "", "duration_ms": 0},
                        )
                        with res_lock:
                            results.append({"handle": handle, "ok": False, "status": status, "error": err_text, "text": ""})
                        return

                    # Acquire stage-1 cross-process fencing lease (`seat:<room>:<seat>`).
                    # I6: Never blindly reclaim an expired lease; require verified dead PID + no open attempt!
                    s_key = seat_lease_key(room_id, handle)
                    can_reclaim_seat = (not bool(seat_goal_id)) and self._can_safely_reclaim_expired_lease(s_key)
                    try:
                        seat_lease = self.ledger.acquire_seat_lease(
                            room_id=room_id,
                            seat_handle=handle,
                            owner_id=self._owner_id,
                            owner_pid=os.getpid(),
                            ttl_seconds=45.0,
                            run_id=run_id,
                            attempt_id=seat_attempt_id,
                            reclaim_expired=can_reclaim_seat,
                        )
                    except (LeaseConflictError, LeaseExpiredNeedsRecoveryError):
                        _finish_unstarted(False)
                        raise

                    seat_fence = (seat_lease["lease_key"], self._owner_id, seat_lease["generation"])
                    if not seat_policy.get("blocks_file_writes"):
                        cwd = seat_ws or os.getcwd()
                        root = str(detect_git_root(cwd) or Path(cwd).resolve())
                        writer_key = "workspace:" + hashlib.sha256(os.fsencode(root)).hexdigest()
                        writer_lease = self.ledger.acquire_workspace_lease(
                            writer_key, room_id=room_id, seat_handle=handle, owner_id=self._owner_id,
                            owner_pid=os.getpid(), run_id=run_id, attempt_id=seat_attempt_id,
                            reclaim_expired=self._can_safely_reclaim_expired_lease(writer_key),
                        )
                        writer_fence = (writer_key, self._owner_id, writer_lease["generation"])
                    session_fence_box: List[Optional[tuple]] = [None]

                    def _assert_active_fences(conn=None) -> None:
                        fences = (seat_fence, writer_fence, session_fence_box[0])
                        if conn is None:
                            self.ledger.assert_fences(fences)
                        else:
                            for fence in fences:
                                self.ledger._assert_fence_locked(conn, fence)

                    def _heartbeat_loop() -> None:
                        while not heartbeat_stop.wait(10.0):
                            try:
                                hb_fences: List[Any] = []
                                if seat_lease is not None:
                                    hb_fences.append((seat_lease["lease_key"], self._owner_id, seat_lease["generation"]))
                                if writer_fence:
                                    hb_fences.append(writer_fence)
                                cur_sess = session_lease
                                if cur_sess is not None:
                                    hb_fences.append((cur_sess["lease_key"], self._owner_id, cur_sess["generation"]))
                                if hb_fences:
                                    self.ledger.heartbeat_leases(hb_fences, ttl_seconds=45.0)
                            except StaleLeaseOwnerError:
                                return
                            except Exception:
                                continue

                    threading.Thread(target=_heartbeat_loop, daemon=True, name="concile-lease-hb").start()

                    # Build projection AFTER acquiring the seat lock so we always see the
                    # latest external_thread_id, last_projected_seq, and peer replies.
                    proj = self.log.build_projection(
                        room_id,
                        target_seat=handle,
                        mode=mode,
                        current_round_id=round_id,
                        parallel_writers=effective_parallel,
                    )
                    agy_native_slash_active = bool(
                        provider == "antigravity"
                        and parsed_slash is not None
                        and parsed_slash.name in AGY_NATIVE_SLASH
                        and parsed_slash.action in ("run", "start")
                        and not parsed_slash.escaped
                    )
                    # I7 & I8: Track ONLY the exact event seqs actually sent in this turn's prompt!
                    isolated_command = (agy_native_slash_active or
                                        (provider == "claude" and parsed_slash and parsed_slash.name == "goal") or
                                        (command_entry and command_entry["origin"] == "acp_dynamic"))
                    if isolated_command:
                        turn_projected_seqs: List[int] = [int(question_ev["seq"])] if question_ev else []
                    else:
                        turn_projected_seqs = list(proj.get("projected_seqs") or [])
                    if workflow_prompt is not None:
                        turn_projected_seqs = []
                    context_delivered_flag = [False]

                    sess = self.log.get_seat_session(room_id, handle) or {}
                    ext_tid = str((seat_goal or {}).get("external_thread_id") or sess.get("external_thread_id") or "")
                    if (seat_goal and seat_goal["checkpoint"].get("handover_interaction_id")
                            and not seat_goal.get("external_thread_id")):
                        ext_tid = ""
                    if _is_seat_cancelled():
                        raise TurnCancelledError(t("error.cancelled_stop", run_locale))

                    if seat_goal_id and seat_attempt_id:
                        if serial_chat and confirmed_resume_revision is None:
                            seat_before_anchor = capture_workspace_anchor(seat_ws)
                            self.ledger.update_attempt(
                                seat_attempt_id,
                                workspace_anchor_before=seat_before_anchor,
                                fence=seat_fence,
                            )
                        self.ledger.transition_goal(seat_goal_id, status="active", fence=seat_fence)
                        self.ledger.update_attempt(seat_attempt_id, status="running", external_thread_id=ext_tid, fence=seat_fence)

                    self.log.update_run_seat(
                        run_id,
                        handle,
                        {"status": "running", "partial_text": "", "partial_thinking": "", "activity": "", "event_id": ""},
                    )

                    last_stream_fence_ts = [0.0]
                    last_status_ts = [0.0]
                    last_status_text = [""]

                    def _assert_streaming_fences() -> None:
                        now_f = time.monotonic()
                        if (now_f - last_stream_fence_ts[0]) >= 1.0:
                            _assert_active_fences()
                            last_stream_fence_ts[0] = now_f

                    def _on_delta(full_text: str, _chunk: str) -> None:
                        if seat_finished.is_set():
                            return
                        _assert_streaming_fences()
                        if seat_finished.is_set():
                            return
                        self.log.update_run_seat(run_id, handle, {"status": "streaming", "partial_text": full_text})

                    def _on_thinking(full_think: str, _chunk: str) -> None:
                        if seat_finished.is_set():
                            return
                        _assert_streaming_fences()
                        if seat_finished.is_set():
                            return
                        self.log.update_run_seat(run_id, handle, {"status": "streaming", "partial_thinking": full_think})

                    def _on_status(activity: str) -> None:
                        if seat_finished.is_set():
                            return
                        now_s = time.monotonic()
                        if activity == last_status_text[0] and (now_s - last_status_ts[0]) < 1.0:
                            return
                        if (now_s - last_status_ts[0]) < 0.25 and activity and last_status_text[0]:
                            return
                        _assert_streaming_fences()
                        if seat_finished.is_set():
                            return
                        last_status_text[0] = activity
                        last_status_ts[0] = now_s
                        self.log.update_run_seat(run_id, handle, {"activity": activity})

                    def _bind_run_session(clean_tid: str) -> None:
                        nonlocal session_lease
                        self.ledger.assert_fence(seat_fence)
                        if session_lease is not None and session_lease["external_thread_id"] != clean_tid:
                            raise LeaseConflictError("Adapter returned a different session from the fenced run.")
                        sess_key = session_lease_key(provider, self._session_instance(cfg), clean_tid)
                        can_reclaim_sess = (not bool(seat_goal_id)) and self._can_safely_reclaim_expired_lease(sess_key)
                        session_lease = self.ledger.bind_session_lease(
                            room_id=room_id,
                            seat_handle=handle,
                            provider=provider,
                            profile_or_instance=self._session_instance(cfg),
                            external_thread_id=clean_tid,
                            owner_id=self._owner_id,
                            owner_pid=os.getpid(),
                            ttl_seconds=45.0,
                            run_id=run_id,
                            attempt_id=seat_attempt_id,
                            reclaim_expired=can_reclaim_sess,
                        )
                        session_fence_box[0] = (session_lease["lease_key"], self._owner_id, session_lease["generation"])

                    def _on_session_bound(bound_tid: str, bound_transport: str) -> None:
                        clean_tid = str(bound_tid or "").strip()
                        if not clean_tid:
                            raise ValueError("Provider returned an empty session identity.")
                        if sess.get("transport") == "claude_fork_pending" and clean_tid == sess.get("parent_thread_id"):
                            raise ValueError("Claude fork returned the original session identity.")
                        _bind_run_session(clean_tid)
                        # P0-B1: Persist external_thread_id immediately WITHOUT advancing last_projected_seq!
                        self.log.upsert_seat_session(
                            room_id,
                            handle,
                            external_thread_id=clean_tid,
                            transport=bound_transport, guard=_assert_active_fences,
                        )
                        self.log.update_run_seat(run_id, handle, {"thread_id": clean_tid, "transport": bound_transport})
                        if seat_goal_id:
                            self.ledger.transition_goal(seat_goal_id, external_thread_id=clean_tid, fence=seat_fence)
                        if seat_attempt_id:
                            self.ledger.update_attempt(seat_attempt_id, external_thread_id=clean_tid, fence=seat_fence)

                    def _on_context_delivered() -> None:
                        # I7: Acknowledge ONLY the exact events projected into this turn AFTER provider confirms input receipt!
                        if context_delivered_flag[0]:
                            return
                        _assert_active_fences()
                        context_delivered_flag[0] = True
                        if turn_projected_seqs:
                            self.log.acknowledge_delivered_events(room_id, handle, turn_projected_seqs, guard=_assert_active_fences)

                    daemon_attempt = False
                    saved_daemon_evidence: Dict[str, Any] = {}
                    saved_mutating_method = ""

                    def _on_mutating_send(_method: str) -> None:
                        nonlocal daemon_attempt, saved_daemon_evidence, saved_mutating_method
                        if _is_seat_cancelled() and _method != "thread/settings/update:restore":
                            raise TurnCancelledError(t("error.cancelled_queued", run_locale))
                        # I6: Pre-send fenced journal & lease check MUST NOT swallow errors!
                        # Any lost lease or SQLite error aborts BEFORE the external provider RPC is sent.
                        _assert_active_fences()
                        saved_mutating_method = str(_method or "")
                        if _method == "codex/exec":
                            if session_lease is None:
                                raise LeaseError("Codex CLI resume requires an established session lease")
                            self.log.record_provider_send(
                                run_id, handle, _method, session_lease["external_thread_id"], _assert_active_fences)
                        if seat_attempt_id:
                            identity = getattr(self.codex, "daemon_identity", None) if provider == "codex" else None
                            daemon_id = identity() if callable(identity) else ""
                            fences = (seat_fence, writer_fence, session_fence_box[0])
                            daemon_evidence = {}
                            if daemon_id and _method == "turn/start":
                                if not session_lease:
                                    raise LeaseError("The Codex daemon turn has no bound session.")
                                bound_tid = session_lease["external_thread_id"]
                                native = self.codex.get_goal(bound_tid).get("goal") or {}
                                created = native.get("createdAt")
                                if (native.get("threadId") != bound_tid or not goal_objective_matches(seat_goal, native.get("objective"))
                                        or type(created) is not int or created <= 0):
                                    raise TurnExecutionError("The Codex daemon goal binding could not be verified.",
                                                             outcome_unknown=True)
                                daemon_attempt = True
                                daemon_evidence = {"codex_daemon": daemon_id, "daemon_goal_created_at": created,
                                                   "daemon_policy_hash": dispatch_policy_hashes[handle],
                                                   "daemon_lease_keys": [f[0] for f in fences if f]}
                                saved_daemon_evidence = dict(daemon_evidence)
                            self.ledger.update_attempt(
                                seat_attempt_id,
                                external_effects={
                                    **daemon_evidence,
                                    "access_mode": effective_access_mode,
                                    "configured_access_mode": access_mode,
                                    "effective_access_mode": effective_access_mode,
                                    "policy_enforceable": bool(seat_policy.get("enforceable")),
                                    "blocks_file_writes": bool(seat_policy.get("blocks_file_writes")),
                                    "blocks_shell": bool(seat_policy.get("blocks_shell")),
                                    "blocks_mcp_mutations": bool(seat_policy.get("blocks_mcp_mutations")),
                                    "enforcement": str(seat_policy.get("enforcement") or ""),
                                    "mutating_sent": True,
                                    "mutating_method": str(_method or ""),
                                },
                                fence=seat_fence,
                            )
                        mutating_sent_flag[0] = True

                    def _on_turn_started(t_id: str, trn_id: str) -> None:
                        _assert_active_fences()
                        self.log.update_run_seat(run_id, handle, {"thread_id": t_id, "turn_id": trn_id})
                        if seat_attempt_id and trn_id:
                            if daemon_attempt:
                                # Keep the first acknowledgement as the root of the recoverable chain.
                                with self.log._write(_assert_active_fences) as conn:
                                    conn.execute("UPDATE goal_attempts SET external_turn_id=? WHERE attempt_id=? "
                                                 "AND external_turn_id=''", (trn_id, seat_attempt_id))
                            else:
                                self.ledger.update_attempt(seat_attempt_id, external_turn_id=trn_id, fence=seat_fence)

                    def _on_provider_interaction(req_info: Dict[str, Any]) -> Dict[str, Any]:
                        return self._request_provider_interaction(
                            room_id=room_id,
                            run_id=run_id,
                            goal_id=seat_goal_id,
                            seat_handle=handle,
                            req_info=req_info,
                            dispatch_policy_hash=dispatch_policy_hashes[handle],
                            cancel_ev=cancel_ev,
                            seat_cancel_ev=seat_cancel_ev,
                        )

                    def _on_codex_event(name: str, details: Dict[str, Any]) -> None:
                        if name == "commandExecution/completed" and room.get("worktree_enabled") and not room.get("primary_writer"):
                            self.worktrees.observe_test_command(room_id, handle, seat_ws, details)
                        if name == "thread/goal/set" and seat_goal_id:
                            goal = self.ledger.get_goal(seat_goal_id)
                            if (not goal or details.get("threadId") != goal["external_thread_id"]
                                    or not goal_objective_matches(goal, details.get("objective"))):
                                raise TurnExecutionError("Codex acknowledged a different goal.", outcome_unknown=True)
                            native_id = details.get("id") or details.get("goalId")
                            created_at = details.get("createdAt")
                            if ((goal["provider_goal_id"] and native_id != goal["provider_goal_id"])
                                    or (goal["provider_goal_created_at"] is not None
                                        and goal["provider_goal_created_at"] != created_at)):
                                raise TurnExecutionError("Codex changed the bound goal identity.", outcome_unknown=True)
                            generation = created_at if type(created_at) is int and created_at > 0 else None
                            if generation != goal["provider_goal_created_at"] or (native_id and not goal["provider_goal_id"]):
                                self.ledger.transition_goal(
                                    seat_goal_id, provider_goal_created_at=generation, provider_goal_id=native_id,
                                    expected_revision=goal["revision"], fence=seat_fence,
                                )

                    def _invoke_provider(prompt_text: str, tid: Optional[str]) -> Dict[str, Any]:
                        if scheduled_limits is not None:
                            expected_policy = dispatch_policy_hashes[handle]
                            if not expected_policy or self._compute_seat_policy_hash(room_id, handle) != expected_policy:
                                raise ValueError(t("scheduler.policy", run_locale))
                        current_hash = self._compute_seat_policy_hash(room_id, handle)
                        if not current_hash or current_hash != dispatch_policy_hashes[handle]:
                            raise ValueError(t("policy.dispatch_changed", run_locale, seat=handle))
                        adapted_prompt = format_prompt_for_provider(
                            workflow_prompt if workflow_prompt is not None else prompt_text,
                            provider=provider,
                            slash=parsed_slash,
                        )
                        if command_entry and command_entry["origin"] == "acp_dynamic":
                            if (command_entry["seat_sessions"].get(handle) != tid):
                                raise ValueError("ACP session changed after command selection.")
                            adapted_prompt = f"/{command_entry['wire_name']} {parsed_slash.arg}".rstrip()
                        elif command_entry and command_entry["family"] == "skill" and command_entry["execution_kind"] == "prompt_template":
                            adapted_prompt = f"Use the {command_entry['wire_name']} skill"
                            if skill_text:
                                adapted_prompt += f".\n\n{skill_text}\n\n"
                            adapted_prompt += f"\n{prompt_text}"
                        if provider == "claude" and parsed_slash and parsed_slash.name == "goal" and parsed_slash.action == "resume" and seat_goal is not None:
                            adapted_prompt = "/goal " + seat_goal["objective"]
                        if provider == "antigravity":
                            if (tid and not parsed_slash and not seat_goal_id and workflow_prompt is None and
                                    access_mode in ("turbo", "full-access", "danger-full-access") and
                                    getattr(self.agy, "supports_warm_followup", False)):
                                return self.agy.run_warm_turn(
                                    adapted_prompt, session_key=run_key, run_key=run_key, conversation_id=tid,
                                    workspace_path=seat_ws, model=model, effort=effort, access_mode=access_mode,
                                    timeout=seat_timeout_clamped, idle_timeout=seat_idle_clamped, on_delta=_on_delta,
                                    on_session_bound=_on_session_bound, on_context_delivered=_on_context_delivered,
                                )
                            return self.agy.run_turn(
                                adapted_prompt,
                                run_key=run_key,
                                workspace_path=seat_ws,
                                conversation_id=tid,
                                model=model,
                                effort=effort,
                                access_mode=access_mode,
                                timeout=seat_timeout_clamped,
                                idle_timeout=seat_idle_clamped,
                                on_delta=_on_delta,
                                on_thinking=_on_thinking,
                                on_status=_on_status,
                                on_session_bound=_on_session_bound,
                                on_context_delivered=_on_context_delivered,
                                allow_slash_commands=agy_native_slash_active,
                                **({"agent": command_entry["agent"]} if command_entry and command_entry.get("agent") else {}),
                            )
                        if provider == "codex":
                            eff_slash = dict(slash_payload) if isinstance(slash_payload, dict) else None
                            if command_entry and command_entry["origin"] == "codex_skill" and command_entry.get("path"):
                                eff_slash.update(skill_name=command_entry["wire_name"], skill_path=command_entry["path"])
                            if seat_goal_id and parsed_slash and parsed_slash.action == "resume" and seat_goal is not None:
                                eff_slash = {
                                    "name": "goal",
                                    "action": "resume",
                                    "subcommand": "resume",
                                    "arg": seat_goal["objective"],
                                }
                            rem_budget_tokens: Optional[int] = None
                            if seat_goal is not None and seat_goal.get("budget_tokens") is not None:
                                rem_budget_tokens = max(
                                    1,
                                    int(seat_goal["budget_tokens"]) - int(seat_goal.get("used_tokens") or 0),
                                )
                            return self.codex.run_turn(
                                adapted_prompt,
                                **({"attachment_inputs": attachment_inputs} if attachment_inputs else {}),
                                room_id=room_id,
                                seat_handle=handle,
                                run_id=run_id,
                                run_key=run_key,
                                workspace_path=seat_ws,
                                thread_id=tid,
                                model=model,
                                effort=effort,
                                access_mode=access_mode,
                                timeout=seat_timeout_clamped,
                                idle_timeout=seat_idle_clamped,
                                **({"max_timeout": seat_max_timeout} if seat_max_timeout > seat_timeout_clamped and getattr(self.codex, "supports_progress_timeout", False) else {}),
                                slash_command=eff_slash,
                                **({"output_schema": workflow_schema} if workflow_schema else {}),
                                goal_mode=bool(seat_goal_id),
                                budget_tokens=rem_budget_tokens,
                                on_delta=_on_delta,
                                on_thinking=_on_thinking,
                                on_status=_on_status,
                                on_turn_started=_on_turn_started,
                                cancellation_requested=_is_seat_cancelled,
                                on_session_bound=_on_session_bound,
                                on_mutating_send=_on_mutating_send,
                                on_context_delivered=_on_context_delivered,
                                on_server_request=_on_provider_interaction if self._interactive_approvals_enabled else None,
                                **({"on_goal_event": _on_codex_event} if seat_goal_id or
                                   (room.get("worktree_enabled") and not room.get("primary_writer")) else {}),
                            )
                        if provider == "claude":
                            rem_budget_usd: Optional[float] = None
                            if seat_goal is not None and seat_goal.get("budget_usd") is not None:
                                rem_budget_usd = max(
                                    0.01,
                                    float(seat_goal["budget_usd"]) - float(seat_goal.get("used_usd") or 0.0),
                                )
                            if scheduled_limits and "usd" in scheduled_limits:
                                # The CLI accepts four decimals. Round down to honor the requested cap.
                                sched_usd = int(scheduled_limits["usd"] * 10000) / 10000
                                rem_budget_usd = min(rem_budget_usd or sched_usd, sched_usd)
                            return self.claude.run_turn(
                                adapted_prompt,
                                run_key=run_key,
                                workspace_path=seat_ws,
                                session_id=tid or (sess.get("parent_thread_id") if sess.get("transport") == "claude_fork_pending" else None),
                                **({"fork_session": True} if not tid and sess.get("transport") == "claude_fork_pending" else {}),
                                model=model,
                                effort=effort,
                                access_mode=access_mode,
                                timeout=seat_timeout_clamped,
                                idle_timeout=seat_idle_clamped,
                                on_delta=_on_delta,
                                on_thinking=_on_thinking,
                                on_status=_on_status,
                                on_session_bound=_on_session_bound,
                                on_context_delivered=_on_context_delivered,
                                on_permission_request=_on_provider_interaction if self._interactive_approvals_enabled else None,
                                max_budget_usd=min(rem_budget_usd or workflow_usd, workflow_usd) if workflow_usd else rem_budget_usd,
                                **({"json_schema": workflow_schema} if workflow_schema else {}),
                                add_dirs=None if room.get("worktree_enabled") else list(room.get("extra_dirs") or []) or None,
                            )
                        if provider == "hermes":
                            return self.hermes.run_turn(
                                adapted_prompt,
                                run_key=run_key,
                                workspace_path=seat_ws,
                                profile=profile,
                                model=model,
                                effort=effort,
                                access_mode=access_mode,
                                session_id=tid,
                                timeout=timeout_clamped,
                                idle_timeout=idle_clamped,
                                on_delta=_on_delta,
                                on_thinking=_on_thinking,
                                on_status=_on_status,
                                on_session_bound=_on_session_bound,
                                on_context_delivered=_on_context_delivered,
                            )
                        if provider in _ACP_PROVIDERS:
                            acp_adapter = self._adapter_for(provider)
                            return acp_adapter.run_turn(
                                adapted_prompt,
                                run_key=run_key,
                                workspace_path=seat_ws,
                                session_id=tid,
                                model=model,
                                access_mode=access_mode,
                                timeout=timeout_clamped,
                                idle_timeout=idle_clamped,
                                on_delta=_on_delta,
                                on_thinking=_on_thinking,
                                on_status=_on_status,
                                on_session_bound=_on_session_bound,
                                on_context_delivered=_on_context_delivered,
                                on_permission_request=_on_provider_interaction if self._interactive_approvals_enabled else None,
                                **({"required_command": command_entry["wire_name"], "strict_resume": True}
                                   if command_entry and command_entry["origin"] == "acp_dynamic" else {}),
                            )
                        if provider == "pi":
                            return self.pi.run_turn(
                                adapted_prompt,
                                run_key=run_key,
                                workspace_path=seat_ws,
                                session_id=tid,
                                model=model,
                                effort=effort,
                                access_mode=access_mode,
                                timeout=timeout_clamped,
                                idle_timeout=idle_clamped,
                                on_delta=_on_delta,
                                on_thinking=_on_thinking,
                                on_status=_on_status,
                                on_session_bound=_on_session_bound,
                                on_context_delivered=_on_context_delivered,
                            )
                        raise RuntimeError(f"Unsupported provider: {provider}")

                    if ext_tid:
                        _bind_run_session(ext_tid)
                    if confirmed_resume_revision is not None and seat_goal is not None:
                        fresh = capture_workspace_anchor(seat_ws, prior_anchor=seat_before_anchor)
                        if fresh["anchor_hash"] != seat_goal["checkpoint"]["workspace_anchor_hash"]:
                            raise StaleInteractionError(t("goal.resume_workspace_drift", run_locale))
                    with use_locale(run_locale):
                        try:
                            out = _invoke_provider(proj["text"], ext_tid or None)
                        except SessionResumeError:
                            if mutating_sent_flag[0] or seat_goal_id or isolated_command or sess.get("transport") == "claude_fork_pending":
                                raise
                            if session_lease is not None:
                                old_sess_fence = session_fence_box[0]
                                session_lease = None
                                session_fence_box[0] = None
                                if old_sess_fence is not None:
                                    self.ledger.release_lease(*old_sess_fence)
                            # Only when the provider explicitly confirms the old thread is gone pre-execution:
                            # clear that seat's dead session and rebuild FULL chat history before retrying.
                            self.log.clear_seat_session(room_id, handle, guard=_assert_active_fences)
                            self.log.update_run_seat(
                                run_id,
                                handle,
                                {"activity": t("status.session_reloading", run_locale)},
                            )
                            full_proj = self.log.build_projection(
                                room_id,
                                target_seat=handle,
                                mode=mode,
                                current_round_id=round_id,
                                parallel_writers=effective_parallel,
                                force_full_history=True,
                            )
                            if not agy_native_slash_active and workflow_prompt is None:
                                turn_projected_seqs = list(full_proj.get("projected_seqs") or [])
                            ext_tid = ""
                            out = _invoke_provider(full_proj["text"], None)

                    _assert_active_fences()
                    elapsed_ms = int((time.monotonic() - started) * 1000)
                    new_tid = str(out.get("thread_id") or ext_tid)
                    if new_tid and (session_lease is None or session_lease["external_thread_id"] != new_tid):
                        _bind_run_session(new_tid)
                    transport = str(out.get("transport") or provider)
                    resp_model = str(out.get("model") or model or provider)
                    resp_text = str(out.get("response") or "")
                    thinking_text = str(out.get("thinking") or "")
                    usage_raw = out.get("usage") if isinstance(out.get("usage"), dict) else {}
                    cost_raw = out.get("cost_usd")
                    if cost_raw is None and isinstance(out.get("cost"), dict):
                        cost_raw = out["cost"].get("total")
                    try:
                        turn_cost_usd = float(cost_raw) if cost_raw is not None else 0.0
                    except (TypeError, ValueError, OverflowError):
                        cost_raw, turn_cost_usd = None, 0.0
                    if not math.isfinite(turn_cost_usd) or turn_cost_usd < 0:
                        cost_raw, turn_cost_usd = None, 0.0
                    in_toks = int(usage_raw.get("input_tokens") or usage_raw.get("inputTokens") or 0)
                    out_toks = int(usage_raw.get("output_tokens") or usage_raw.get("outputTokens") or 0)
                    tot_toks = int(usage_raw.get("total_tokens") or usage_raw.get("totalTokens") or (in_toks + out_toks))
                    telemetry_usage = redact_nested(
                        {
                            **usage_raw,
                            "input_tokens": in_toks,
                            "output_tokens": out_toks,
                            "total_tokens": tot_toks,
                            **({"cost_usd": round(turn_cost_usd, 6)} if cost_raw is not None else {}),
                        }
                    )
                    plan_payload = out.get("plan") if out.get("plan") else None
                    diff_payload = out.get("diff") if out.get("diff") else None
                    rate_limits_payload = out.get("rate_limits") if isinstance(out.get("rate_limits"), dict) else None

                    ev_kind = "critique" if mode == "discuss" else "proposal"
                    ev = self.log.append_event(
                        room_id,
                        author_seat=handle, guard=_assert_active_fences,
                        kind=ev_kind,
                        content=resp_text or t("msg.empty_reply", run_locale),
                        round_id=round_id,
                        metadata={
                            "run_id": run_id,
                            "provider": provider,
                            "label": cfg.get("label", handle),
                            "model": resp_model,
                            "effort": effort or out.get("effort") or "",
                            "access_mode": effective_access_mode,
                            "configured_access_mode": access_mode,
                            "effective_access_mode": effective_access_mode,
                            "transport": transport,
                            "duration_ms": elapsed_ms,
                            **({"goal_id": seat_goal_id} if seat_goal_id else {}),
                            **({"workflow_id": active_workflow_id} if active_workflow_id else {}),
                            **({"answered_question_batches": out["answered_question_batches"]}
                               if provider == "codex" and "answered_question_batches" in out else {}),
                            **({"usage": telemetry_usage} if (tot_toks or cost_raw is not None or usage_raw) else {}),
                            "cost_reported": cost_raw is not None,
                            **({"cost_usd": round(turn_cost_usd, 6)} if cost_raw is not None else {}),
                            **({"plan": plan_payload} if plan_payload else {}),
                            **({"diff": diff_payload} if diff_payload else {}),
                            **({"rate_limits": rate_limits_payload} if rate_limits_payload else {}),
                            **({"thinking": thinking_text} if thinking_text else {}),
                            **({"fallback_reason": out["fallback_reason"]} if out.get("fallback_reason") else {}),
                        },
                    )
                    # I7: Acknowledge ONLY the exact events actually transmitted into this turn PLUS this seat's own reply seq!
                    # Never jump `last_projected_seq` past parallel peer events or unprojected history
                    # (e.g. Codex `review/start`, standalone `/compact`/`/goal clear`, or native AGY slash without history).
                    if out.get("prompt_delivered", True):
                        ack_seqs = [*turn_projected_seqs, int(ev["seq"])]
                    else:
                        ack_seqs = ([int(question_ev["seq"])] if question_ev else []) + [int(ev["seq"])]
                    self.log.acknowledge_delivered_events(
                        room_id,
                        handle,
                        ack_seqs, guard=_assert_active_fences,
                        external_thread_id=new_tid,
                        transport=transport,
                    )
                    if tot_toks or cost_raw is not None or usage_raw:
                        try:
                            self.log.update_seat_session_meta(room_id, handle, last_usage=telemetry_usage, guard=_assert_active_fences)
                        except Exception:
                            pass
                    if seat_goal_id and seat_attempt_id:
                        tok_delta = tot_toks
                        state = out.get("goal_state") if isinstance(out.get("goal_state"), dict) else {}
                        final_g_status = "cancelled" if out.get("goal_cleared") else self._map_codex_goal_status(str(state.get("status") or ""))
                        if not final_g_status or final_g_status == "active":
                            if multi_seat_goal and resp_text.strip():
                                final_g_status = "completed"
                            else:
                                raise TurnExecutionError(t("goal.end_unobserved", run_locale), partial_text=resp_text,
                                                         thread_id=new_tid, outcome_unknown=True)
                        sec_delta = max(0, int(round(elapsed_ms / 1000.0)))
                        after_anchor = capture_workspace_anchor(seat_ws, prior_anchor=seat_before_anchor)
                        self.ledger.update_attempt(
                            seat_attempt_id,
                            status="completed",
                            external_thread_id=new_tid,
                            external_turn_id=str(out.get("turn_id") or ""),
                            workspace_anchor_after=after_anchor,
                            tokens_delta=tok_delta,
                            cost_usd_delta=turn_cost_usd,
                            duration_ms=elapsed_ms,
                            ended=True,
                            fence=seat_fence,
                        )
                        updated_g = self.ledger.transition_goal(
                            seat_goal_id,
                            status=final_g_status,
                            external_thread_id=new_tid,
                            used_tokens_delta=tok_delta,
                            used_usd_delta=turn_cost_usd,
                            used_seconds_delta=sec_delta,
                            fence=seat_fence,
                        )
                        exhausted, _ = self._check_goal_budget_exhausted(updated_g)
                        if exhausted and updated_g["status"] not in TERMINAL_GOAL_STATUSES:
                            self.ledger.transition_goal(seat_goal_id, status="budget_limited", fence=seat_fence)

                    seat_finished.set()
                    self.log.update_run_seat(
                        run_id,
                        handle,
                        {
                            "status": "completed",
                            "partial_text": resp_text,
                            "partial_thinking": thinking_text,
                            "activity": "",
                            "transport": transport,
                            "model": resp_model,
                            "thread_id": new_tid,
                            "event_id": ev["event_id"],
                            "duration_ms": elapsed_ms,
                            **({"usage": telemetry_usage} if (tot_toks or cost_raw is not None or usage_raw) else {}),
                            "cost_reported": cost_raw is not None,
                            **({"cost_usd": round(turn_cost_usd, 6)} if cost_raw is not None else {}),
                        },
                    )
                    with res_lock:
                        results.append({"handle": handle, "ok": True, "status": "completed", "text": resp_text, "event": ev})
                except (TimeoutError, TurnCancelledError, Exception) as exc:
                    seat_finished.set()
                    elapsed_ms = int((time.monotonic() - started) * 1000)
                    err_text = redact_text(str(exc))
                    raw_term = str(getattr(exc, "terminal_status", "") or "").strip().lower()
                    is_unknown_outcome = bool(getattr(exc, "outcome_unknown", False) or (
                        confirmed_resume_revision is not None and isinstance(exc, StaleInteractionError)
                    ))
                    if isinstance(exc, TurnCancelledError) or raw_term in ("cancelled", "interrupted"):
                        confirmed = not isinstance(exc, TimeoutError) and not is_unknown_outcome
                        seat_status = "cancelled" if confirmed and _stop_requested() else "interrupted"
                    else:
                        seat_status = "error"
                    exc_partial = str(getattr(exc, "partial_text", "") or "").strip()
                    exc_thinking = str(getattr(exc, "partial_thinking", "") or "").strip()
                    exc_tid = str(getattr(exc, "thread_id", "") or "").strip()
                    exc_usage = getattr(exc, "usage", None)
                    if isinstance(exc_usage, dict) and exc_usage:
                        try:
                            tot_toks = max(tot_toks, int(exc_usage.get("total_tokens") or 0))
                        except (TypeError, ValueError):
                            pass
                    # An error can carry an untrusted or stale thread ID. Only a
                    # successful fenced binding may replace the canonical session.
                    seat_patch: Dict[str, Any] = {
                        "status": seat_status,
                        "error": err_text,
                        "activity": "",
                        "duration_ms": elapsed_ms,
                    }
                    if exc_partial:
                        seat_patch["partial_text"] = exc_partial
                    if exc_thinking:
                        seat_patch["partial_thinking"] = exc_thinking
                    if exc_tid:
                        seat_patch["thread_id"] = exc_tid
                    if isinstance(exc_usage, dict) and exc_usage:
                        seat_patch["usage"] = redact_nested(exc_usage)
                    self.log.update_run_seat(run_id, handle, seat_patch)
                    if seat_goal_id and seat_attempt_id and seat_lease is not None:
                        hold_for_recovery = bool(is_unknown_outcome or mutating_sent_flag[0])
                        try:
                            cur_g = self.ledger.get_goal(seat_goal_id)
                            after_anchor = capture_workspace_anchor(seat_ws, prior_anchor=seat_before_anchor)
                            effects_rec = {
                                **saved_daemon_evidence,
                                "access_mode": effective_access_mode,
                                "configured_access_mode": access_mode,
                                "effective_access_mode": effective_access_mode,
                                "policy_enforceable": bool(seat_policy.get("enforceable")),
                                "blocks_file_writes": bool(seat_policy.get("blocks_file_writes")),
                                "blocks_shell": bool(seat_policy.get("blocks_shell")),
                                "blocks_mcp_mutations": bool(seat_policy.get("blocks_mcp_mutations")),
                                "enforcement": str(seat_policy.get("enforcement") or ""),
                                "mutating_sent": bool(mutating_sent_flag[0]),
                                **({"mutating_method": saved_mutating_method} if saved_mutating_method else {}),
                            }
                            diff_info = compare_anchors(seat_before_anchor, after_anchor, external_effects=effects_rec)
                            att_stat = (
                                "outcome_unknown"
                                if (
                                    is_unknown_outcome
                                    or mutating_sent_flag[0]
                                    or (diff_info["changed"] and seat_status != "completed")
                                )
                                else ("cancelled" if seat_status == "cancelled" else ("interrupted" if seat_status == "interrupted" else "failed"))
                            )
                            hold_for_recovery = att_stat == "outcome_unknown"
                            is_unknown_outcome = is_unknown_outcome or hold_for_recovery
                            updated_att = self.ledger.update_attempt(
                                seat_attempt_id,
                                status=att_stat,
                                external_thread_id=exc_tid or None,
                                interrupt_reason=err_text,
                                workspace_anchor_after=after_anchor,
                                external_effects=effects_rec,
                                tokens_delta=tot_toks, cost_usd_delta=turn_cost_usd,
                                duration_ms=elapsed_ms,
                                ended=True,
                                fence=(seat_lease["lease_key"], self._owner_id, seat_lease["generation"]),
                            )
                            if (cur_g and cur_g["status"] not in TERMINAL_GOAL_STATUSES
                                    and (hold_for_recovery or cur_g["status"] not in ("pause_requested", "clear_requested", "paused"))):
                                next_g_stat = (
                                    "needs_reconcile"
                                    if att_stat == "outcome_unknown"
                                    else ("interrupted" if seat_status in ("cancelled", "interrupted") else "failed")
                                )
                                updated_g = self.ledger.transition_goal(
                                    seat_goal_id,
                                    status=next_g_stat,
                                    used_tokens_delta=tot_toks, used_usd_delta=turn_cost_usd,
                                    used_seconds_delta=max(0, int(round(elapsed_ms / 1000.0))),
                                    last_reconcile={
                                        "stage": 4 if next_g_stat == "needs_reconcile" else 3,
                                        "reason": err_text,
                                        "workspace_diff": diff_info,
                                        "reconciled_at": time.time(),
                                    },
                                    fence=(seat_lease["lease_key"], self._owner_id, seat_lease["generation"]),
                                )
                                if next_g_stat == "needs_reconcile":
                                    self._ensure_reconcile_interaction(
                                        room_id=room_id,
                                        goal=updated_g,
                                        attempt=updated_att,
                                        diff=diff_info,
                                        reason=err_text,
                                    )
                        except Exception as recovery_error:
                            hold_for_recovery = True
                            is_unknown_outcome = True
                            err_text += " (Recovery journal: " + redact_text(str(recovery_error)) + ")"
                            self.log.update_run_seat(run_id, handle, {"error": err_text})
                    if is_unknown_outcome:
                        self.log.update_run_seat(run_id, handle, {"outcome_unknown": True})
                    with res_lock:
                        results.append({"handle": handle, "ok": False, "status": seat_status, "error": err_text, "text": "", "outcome_unknown": is_unknown_outcome})
                finally:
                    try:
                        with control_lock:
                            heartbeat_stop.set()
                            if writer_fence and not hold_for_recovery:
                                try:
                                    self.ledger.release_lease(*writer_fence)
                                except Exception:
                                    pass
                            if session_lease is not None and not hold_for_recovery:
                                try:
                                    self.ledger.release_lease(session_lease["lease_key"], self._owner_id, session_lease["generation"])
                                except Exception:
                                    pass
                            if seat_lease is not None and not hold_for_recovery:
                                try:
                                    self.ledger.release_lease(seat_lease["lease_key"], self._owner_id, seat_lease["generation"])
                                except Exception:
                                    pass
                            with self._run_lock:
                                if self._active_seats.get(run_key, {}).get("run_id") == run_id:
                                    self._active_seats.pop(run_key, None)
                    finally:
                        with self._run_lock:
                            if self._active_seats.get(run_key, {}).get("run_id") == run_id:
                                self._active_seats.pop(run_key, None)
                        seat_lock.release()

            def execute_workflow_turn(wf, seat, packet, verifier, step):
                live_room = self.log.get_room(room_id)
                cfg = next((c for c in live_room["seat_configs"] if c["handle"] == seat and c["enabled"]), None)
                if not cfg or seat not in seat_scopes:
                    raise WorkflowError("Workflow seat is missing or disabled.")
                if cancel_ev.is_set() or seat_cancel_evs[seat].is_set():
                    raise InterruptedError("Workflow run stopped.")
                if self._compute_seat_policy_hash(room_id, seat) != dispatch_policy_hashes.get(seat):
                    raise WorkflowError("Workflow seat policy changed; resume with the current policy.")
                props = {"summary": {"type": "string"}}
                if verifier:
                    props.update({"verdict": {"type": "string", "enum": ["approved", "rejected"]},
                                  "counter_findings": {"type": "array", "items": {
                                      "type": "object", "properties": {
                                          "code": {"type": "string"}, "message": {"type": "string"},
                                          "severity": {"type": "string", "enum": ["blocking", "advisory"]},
                                          "evidence_refs": {"type": "array", "items": {"type": "string"}}},
                                      "required": ["code", "message", "severity", "evidence_refs"],
                                      "additionalProperties": False}}})
                else:
                    props.update({"evidence": {"type": "array", "items": {"type": "string"}},
                                  "claims": {"type": "array", "items": {"type": "string"}}})
                schema = {"type": "object", "properties": props, "required": list(props), "additionalProperties": False}
                budget = wf["verifier_budget"] if verifier else wf["artifacts"]["budget"]
                # Native token caps for non-goal turns are unavailable. Do not dispatch
                # an unbounded turn when the caller explicitly requires one.
                if budget.get("max_tokens") is not None or (budget.get("max_usd") is not None and cfg["provider"] != "claude"):
                    raise WorkflowError("This transport cannot enforce the requested workflow budget.")
                usd = None if budget.get("max_usd") is None else budget["max_usd"] - budget["used_usd"]
                seconds = timeout_clamped if budget.get("max_seconds") is None else min(timeout_clamped, int(budget["max_seconds"] - budget["used_seconds"]))
                if usd is not None:
                    usd = int(usd * 10000) / 10000
                if seconds < 1 or (usd is not None and usd < 0.0001):
                    raise WorkflowError("Workflow budget exhausted.")
                if not verifier and seat == wf["builder_seat"] and wf["artifacts"].get("confirmed_handover_id"):
                    policy = self.resolve_seat_access_policy(cfg["provider"], self._seat_execution_scope(live_room, cfg)[1])
                    policy["policy_hash"] = self._compute_seat_policy_hash(room_id, seat)
                    bundle = self.workflows.get_authorized_handover_bundle(
                        wf["artifacts"]["confirmed_handover_id"], live_target_policy=policy)
                    packet["confirmed_handover"] = bundle["workspace_payload"]
                instruction = ("Independently check the user's objective and criteria. Return your verdict." if verifier else
                               "Perform the current step for the user's objective. Cite workspace evidence as file:relative/path.")
                prompt = instruction + "\nReturn JSON matching " + json.dumps(schema) + "\n" + json.dumps(packet, ensure_ascii=False)
                native = None
                if wf["kind"] == "review" and step.get("name") == "review" and cfg["provider"] == "codex":
                    proposed = parse_slash_command(step["title"])
                    if proposed and proposed.name == "review" and proposed.action != "invalid":
                        native = proposed
                elif (not verifier and cfg["provider"] == "antigravity"
                      and wf["kind"] in ("teamwork", "swarm", "learn") and step.get("name") == wf["kind"]):
                    proposed = parse_slash_command(step["title"])
                    if proposed and proposed.name == wf["kind"] and proposed.action != "invalid":
                        native = proposed
                before = len(results)
                deadline = threading.Timer(seconds, self.stop_room_run, args=(room_id,), kwargs={"run_id": run_id})
                deadline.daemon = True
                deadline.start()
                try:
                    _run_seat(cfg, workflow_prompt=None if (native and cfg["provider"] == "antigravity") else prompt,
                              workflow_schema=None if native else schema,
                              parsed_slash=native, slash_payload=native.to_dict() if native else None,
                              verifier=verifier, timeout_clamped=seconds, workflow_usd=usd)
                finally:
                    deadline.cancel()
                latest = results[-1] if len(results) > before else {}
                if not latest.get("ok"):
                    if latest.get("status") in ("cancelled", "interrupted"):
                        raise InterruptedError(latest.get("error") or "Workflow turn interrupted.")
                    raise WorkflowError(latest.get("error") or "Workflow turn failed.")
                raw_reply = str(latest.get("text") or "").strip()
                obj = None
                try:
                    obj = json.loads(raw_reply)
                except ValueError:
                    fence_m = re.search(r"```(?:json)?\s*(\{[\s\S]*?\})\s*```", raw_reply, re.IGNORECASE)
                    if fence_m:
                        try:
                            obj = json.loads(fence_m.group(1))
                        except ValueError:
                            obj = None
                if obj is None:
                    non_schema_single = (
                        not verifier
                        and not wf.get("verifier_seat")
                        and cfg["provider"] not in ("codex", "claude")
                        and bool(raw_reply)
                    )
                    if not native and not non_schema_single:
                        raise WorkflowError("Provider did not return a structured workflow result.")
                    obj = {"summary": raw_reply, "claims": [], "evidence": []}
                if (not isinstance(obj, dict) or not isinstance(obj.get("summary"), str) or not obj["summary"].strip()
                        or (verifier and not isinstance(obj.get("counter_findings"), list))
                        or (verifier and obj.get("verdict") not in ("approved", "rejected"))
                        or (not verifier and any(not isinstance(obj.get(k), list) for k in ("claims", "evidence")))):
                    raise WorkflowError("Provider returned an incomplete workflow result.")
                metadata = latest["event"]["metadata"]
                telemetry = metadata.get("usage") or {}
                obj["usage"] = {"tokens": telemetry.get("total_tokens", 0), "usd": telemetry.get("cost_usd", 0),
                                "seconds": metadata.get("duration_ms", 0) / 1000}
                return obj

            try:
                workflow_status = ""
                workflow_error = None
                if active_workflow_id:
                    try:
                        wf = self.workflows.drive(active_workflow_id, run_id, execute_workflow_turn, verifier_seat=workflow_verifier, verify_only=workflow_verify_only)
                        workflow_status = wf["status"]
                    except Exception as exc:
                        persisted = self.workflows.get_workflow(active_workflow_id)
                        workflow_status = persisted["status"] if persisted else "failed"
                        workflow_error = redact_text(str(exc))[:600]
                        if workflow_error and workflow_status != "cancelled":
                            try:
                                self.log.append_event(
                                    room_id,
                                    author_seat="user",
                                    kind="system_note",
                                    content=f"[Workflow `{(persisted or {}).get('kind', 'workflow')}` · {workflow_status}] {workflow_error}",
                                    round_id=round_id,
                                    metadata={"workflow_id": active_workflow_id, "workflow_status": workflow_status, "error": workflow_error},
                                )
                            except Exception:
                                pass
                elif serial_chat:
                    uncertain_writer = ""
                    for idx, cfg in enumerate(targets):
                        handle = cfg["handle"]
                        with serial_lock:
                            pre_cancelled = handle in serial_cancelled_seats
                            pending_serial_seats.discard(handle)
                        if pre_cancelled:
                            err_text = t("error.cancelled_queued", run_locale)
                            self.log.update_run_seat(
                                run_id, handle, {"status": "cancelled", "error": err_text, "activity": "", "duration_ms": 0}
                            )
                            results.append({"handle": handle, "ok": False, "status": "cancelled", "error": err_text, "text": ""})
                            continue
                        if uncertain_writer and handle in writers:
                            message = t("worktree.writer_unconfirmed", run_locale, seat="@" + uncertain_writer)
                            self.log.update_run_seat(run_id, handle, {"status": "error", "error": message, "activity": ""})
                            results.append({"handle": handle, "ok": False, "status": "error", "error": message, "text": ""})
                            continue
                        if idx + 1 < len(targets):
                            wait_msg = t("status.queued_serial_peer", run_locale, seat="@" + handle)
                            with serial_lock:
                                for waiting_cfg in targets[idx + 1:]:
                                    w_handle = waiting_cfg["handle"]
                                    if w_handle in pending_serial_seats:
                                        self.log.update_run_seat(run_id, w_handle, {"activity": wait_msg})
                        try:
                            _run_seat(cfg)
                        except Exception as exc:
                            # A seat may fail outside its provider handler during lease cleanup.
                            # Close this round without starting a second writer on an uncertain outcome.
                            message = redact_text(str(exc))
                            self.log.update_run_seat(run_id, handle, {
                                "status": "error", "error": message, "activity": "", "outcome_unknown": True})
                            results[:] = [result for result in results if result["handle"] != handle]
                            results.append({"handle": handle, "ok": False, "status": "error", "error": message,
                                            "text": "", "outcome_unknown": True})
                        if handle in writers and results[-1].get("outcome_unknown"):
                            uncertain_writer = handle
                else:
                    futs = [self._pool.submit(_run_seat, c) for c in targets]
                    for f in futs:
                        try:
                            f.result()
                        except Exception:
                            pass

                dissent = detect_dissent(results, locale=run_locale)
                run_status = self.log._summarize_seat_states_status(results)
                if workflow_status == "cancelled":
                    run_status = "cancelled"
                elif workflow_error is not None or workflow_status in ("rejected", "failed", "paused") or (workflow_status and any(not r.get("ok") for r in results)):
                    run_status = "error"
                self.log.finish_run(run_id, status=run_status, dissent=dissent)
                if run_request:
                    any_unknown = any(r.get("outcome_unknown") for r in results)
                    req_stat = "outcome_unknown" if any_unknown else ("completed" if run_status == "completed" else "failed")
                    try:
                        self.ledger.update_request(
                            run_request, scope_room_id=request_scope,
                            status=req_stat,
                            run_id=run_id,
                            result={"room_id": room_id, "run_id": run_id, "round_id": round_id, "goal_id": active_goal_id,
                                    "status": run_status, **({"error": workflow_error} if workflow_error else {})},
                        )
                    except Exception:
                        pass
            finally:
                if deadline_timer is not None:
                    deadline_timer.cancel()
                with self._run_lock:
                    evs = self._room_cancel_events.get(room_id)
                    if evs and cancel_ev in evs:
                        evs.remove(cancel_ev)
                    if evs is not None and not evs:
                        self._room_cancel_events.pop(room_id, None)
                    self._inflight_runs.pop(run_id, None)
                    self._run_events.pop(run_id, None)
                    self._cancelled_runs.discard(run_id)
                done_ev.set()

        self._coord_pool.submit(_execute)

        wait = max(0, min(int(wait_seconds), timeout_clamped + 10))
        if wait > 0:
            done_ev.wait(timeout=float(wait))

        return {
            "run_id": run_id,
            "round_id": round_id,
            "room_id": room_id,
            "goal_id": active_goal_id,
            **({"goal_ids": {h: g["goal_id"] for h, g in seat_goals.items()}} if len(seat_goals) > 1 else {}),
            **({"workflow_id": active_workflow_id} if active_workflow_id else {}),
            "targets": [c["handle"] for c in targets],
            "question_event_id": question_ev["event_id"] if question_ev else "",
            "run": self.log.get_run(run_id),
        }

    def steer_seat(
        self,
        room_id: str,
        text: str,
        *,
        seat_handle: str = "",
        run_id: str = "",
        expected_turn_id: str = "",
    ) -> Dict[str, Any]:
        """Native mid-turn live steering across Codex, Pi, and OpenCode (never falls back to prompt template)."""
        clean = redact_text(str(text or "").strip())
        if not clean:
            raise ValueError("`text` must be non-empty.")
        room = self.log.get_room(room_id)
        if room is None:
            raise ValueError(f"Unknown room_id: {room_id}")
        norm_h = normalize_seat_handle(seat_handle) if seat_handle else ""
        cfg = next((c for c in (room.get("seat_configs") or []) if c.get("handle") == norm_h), None) if norm_h else None
        provider = str((cfg or {}).get("provider") or "codex")
        if provider == "codex":
            return self.steer_codex(
                room_id,
                clean,
                seat_handle=norm_h,
                run_id=run_id,
                expected_turn_id=expected_turn_id,
            )
        sess = self.log.get_seat_session(room_id, norm_h) or {} if norm_h else {}
        ext_tid = str(sess.get("external_thread_id") or "")
        run_key = f"{room_id}:{norm_h}" if norm_h else ""
        if provider == "pi":
            res = self.pi.steer_turn(clean, run_key=run_key, session_id=ext_tid)
        elif provider == "opencode":
            res = self.opencode.steer_turn(clean, run_key=run_key, session_id=ext_tid)
        elif provider == "acp":
            res = self.acp.steer_turn(clean, run_key=run_key, session_id=ext_tid)
        elif provider == "hermes_acp":
            res = self.hermes_acp.steer_turn(clean, run_key=run_key, session_id=ext_tid)
        else:
            raise ValueError(f"Provider `{provider}` does not support native mid-turn steering.")
        ev = self.log.append_event(
            room_id,
            author_seat="user",
            kind="system_note",
            content=f"[Live-Steer → @{norm_h}] {clean}",
            target_seats=[norm_h] if norm_h else None,
            metadata={"steer": True, "seat_handle": norm_h, "provider": provider, "run_id": run_id},
        )
        return {**res, "seat_handle": norm_h, "provider": provider, "run_id": run_id, "event_id": ev["event_id"]}

    def steer_codex(
        self,
        room_id: str,
        text: str,
        *,
        seat_handle: str = "",
        run_id: str = "",
        expected_turn_id: str = "",
    ) -> Dict[str, Any]:
        clean = redact_text(str(text or "").strip())
        if not clean:
            raise ValueError("`text` must be non-empty.")
        norm_seat = normalize_seat_handle(seat_handle) if str(seat_handle or "").strip() else ""
        steer_fn = getattr(self.codex, "steer_turn", None)
        if callable(steer_fn):
            res = steer_fn(
                room_id=room_id,
                text=clean,
                seat_handle=norm_seat,
                run_id=run_id,
                expected_turn_id=expected_turn_id,
            )
        else:
            res = self.codex.steer_room(room_id, clean)
        resolved_seat = str(res.get("seat_handle") or norm_seat or "codex")
        resolved_run = str(res.get("run_id") or run_id or "")
        ev = self.log.append_event(
            room_id,
            author_seat="user",
            kind="system_note",
            content=f"[Live-Steer → @{resolved_seat}] {clean}",
            target_seats=[resolved_seat],
            metadata={
                "steer": True,
                "seat_handle": resolved_seat,
                "run_id": resolved_run,
                "turn_id": res.get("turn_id", ""),
            },
        )
        return {**res, "seat_handle": resolved_seat, "run_id": resolved_run, "event_id": ev["event_id"]}

    # ------------------------------------------------------------------ stop / cancellation

    def _adapter_cancel(self, key: str, active: Dict[str, Any]) -> bool:
        # Provider cancel keys are reused by successive turns on the same seat.
        with active["control_lock"]:
            with self._run_lock:
                if self._active_seats.get(key) is not active:
                    return False
            cancel = getattr(self._adapter_for(active["provider"]), "cancel", None)
            try:
                return bool(cancel and cancel(key))
            except Exception:
                return False

    def _cancel_local(
        self,
        room_id: str,
        run_ids: Set[str],
        seat_handles: Optional[Set[str]] = None,
    ) -> List[str]:
        """Cancel this process's in-flight turns of a room (all runs/seats, or scoped to `run_ids`/`seat_handles`)."""
        norm_seats = {normalize_seat_handle(h) for h in (seat_handles or set())} if seat_handles else None
        with self._run_lock:
            targets = {
                rid: info for rid, info in self._inflight_runs.items()
                if info["room_id"] == room_id and rid in run_ids
            }
            for rid, info in targets.items():
                if norm_seats is None:
                    info["cancel_ev"].set()
                    for ev in (info.get("seat_cancel_evs") or {}).values():
                        ev.set()
                    self._cancelled_runs.add(rid)
                else:
                    seat_evs = info.get("seat_cancel_evs") or {}
                    for h in norm_seats:
                        if h in seat_evs:
                            seat_evs[h].set()
                    info.setdefault("cancelled_seats", set()).update(norm_seats)
            active = {
                key: info for key, info in self._active_seats.items()
                if info.get("room_id") == room_id
                and info.get("run_id") in targets
                and (norm_seats is None or info["seat_handle"] in norm_seats)
            }
            serial_targets = [
                (rid, info["serial_lock"], info["pending_serial_seats"], info["serial_cancelled_seats"], info["locale"])
                for rid, info in targets.items()
                if info.get("serial_lock") is not None and info.get("pending_serial_seats")
            ]
        stopped: List[str] = []
        for rid, s_lock, pending_set, cancelled_set, loc in serial_targets:
            with s_lock:
                to_cancel = sorted(pending_set if norm_seats is None else (pending_set & norm_seats))
                for h in to_cancel:
                    pending_set.discard(h)
                    cancelled_set.add(h)
                    self.log.update_run_seat(
                        rid,
                        h,
                        {
                            "status": "cancelled",
                            "error": t("error.cancelled_queued", loc),
                            "activity": "",
                            "duration_ms": 0,
                        },
                    )
                    stopped.append(h)
        done = set()
        for key, info in active.items():
            if self._adapter_cancel(key, info):
                done.add((info["run_id"], key))
                stopped.append(info["seat_handle"])
        pending_runs = set(targets.keys())
        if pending_runs and not self._closed:
            threading.Thread(
                target=self._retry_cancel,
                args=(room_id, pending_runs, done, norm_seats),
                daemon=True,
                name="concile-stop-retry",
            ).start()
        return stopped

    def _retry_cancel(
        self,
        room_id: str,
        run_ids: Set[str],
        done: Set[tuple[str, str]],
        seat_handles: Optional[Set[str]] = None,
        window: float = 15.0,
    ) -> None:
        """Close the Stop race: a turn may register its process/turn-id just after Stop was pressed."""
        end = time.monotonic() + window
        while time.monotonic() < end and not self._closed:
            with self._run_lock:
                pending = {
                    key: info for key, info in self._active_seats.items()
                    if info.get("room_id") == room_id and info.get("run_id") in run_ids
                    and (info["run_id"], key) not in done
                    and (seat_handles is None or info["seat_handle"] in seat_handles)
                }
                alive = any(rid in self._inflight_runs for rid in run_ids)
            if not alive:
                return
            for key, info in pending.items():
                if self._adapter_cancel(key, info):
                    done.add((info["run_id"], key))
            time.sleep(0.2)

    def _ensure_cancel_watcher(self) -> None:
        with self._run_lock:
            if self._closed or (self._cancel_watcher is not None and self._cancel_watcher.is_alive()):
                return
            self._cancel_watcher = threading.Thread(target=self._cancel_watch_loop, daemon=True, name="concile-cancel-watch")
            self._cancel_watcher.start()

    def _cancel_watch_loop(self) -> None:
        """Honour room-wide and seat-targeted Stop requests issued by OTHER host processes sharing concile.db."""
        while not self._closed:
            with self._run_lock:
                inflight = {
                    rid: set(info.get("cancelled_seats") or set())
                    for rid, info in self._inflight_runs.items()
                    if rid not in self._cancelled_runs
                }
                if not self._inflight_runs:
                    self._cancel_watcher = None
                    return
            if inflight:
                try:
                    flagged = self.log.cancel_requested_runs(list(inflight.keys()))
                except Exception:
                    flagged = []
                for item in flagged:
                    try:
                        rid = item["run_id"]
                        if item.get("cancel_all"):
                            self._cancel_local(item["room_id"], run_ids={rid})
                        else:
                            new_seats = set(item.get("cancel_seats") or []) - inflight.get(rid, set())
                            if new_seats:
                                self._cancel_local(item["room_id"], run_ids={rid}, seat_handles=new_seats)
                    except Exception:
                        pass
            time.sleep(0.2)

    def stop_room_run(self, room_id: str, *, seat_handles: Optional[Sequence[str]] = None,
                      run_id: Optional[str] = None) -> Dict[str, Any]:
        room = self.log.get_room(room_id)
        if not room:
            return {"stopped": []}
        norm_seats = [normalize_seat_handle(h) for h in (seat_handles or []) if str(h or "").strip()]
        runs = self.log.request_cancel(room["room_id"], seat_handles=norm_seats or None, run_id=run_id)
        stopped = self._cancel_local(
            room["room_id"],
            run_ids=set(runs),
            seat_handles=set(norm_seats) if norm_seats else None,
        )
        # Reap any orphaned/wedged running DB rows that have no live local thread and no living peer owner.
        run_locale = self._effective_locale()
        for rid_cand in runs:
            with self._run_lock:
                is_local = rid_cand in self._inflight_runs
            if is_local:
                continue
            row = self.log.get_run(rid_cand)
            if not row or row.get("status") != "running":
                continue
            owner_pid = int(row.get("owner_pid") or 0)
            if owner_pid != os.getpid() and self.log._pid_alive(owner_pid):
                continue
            states = row.get("seat_states") or {}
            target_set = set(norm_seats) if norm_seats else set(states.keys())
            err_msg = t("error.cancelled_stop", run_locale)
            for h, st in states.items():
                if h in target_set and isinstance(st, dict) and st.get("status") in ("queued", "running", "streaming"):
                    self.log.update_run_seat(rid_cand, h, {"status": "cancelled", "error": err_msg, "activity": ""})
                    stopped.append(h)
            updated = self.log.get_run(rid_cand) or {}
            rem_active = [
                h for h, st in (updated.get("seat_states") or {}).items()
                if isinstance(st, dict) and st.get("status") in ("queued", "running", "streaming")
            ]
            if not rem_active:
                self.log.finish_run(
                    rid_cand,
                    status=self.log._summarize_seat_states_status((updated.get("seat_states") or {}).values()),
                )
        return {"stopped": sorted(set(stopped))}

    # ------------------------------------------------------------------ Crash Reconcile & Recovery (P0-B4 / P0-B5)

    def _ensure_reconcile_interaction(
        self,
        *,
        room_id: str,
        goal: Dict[str, Any],
        attempt: Optional[Dict[str, Any]],
        diff: Dict[str, Any],
        reason: str,
    ) -> Dict[str, Any]:
        """Create or deduplicate a versioned `reconcile_confirm` pending interaction (P0-B5)."""
        gid = goal["goal_id"]
        att_id = str((attempt or {}).get("attempt_id") or "")
        run_id = str((attempt or {}).get("run_id") or "")
        anchor_hash = str(diff.get("after_hash") or "")
        goal_rev = int(goal["revision"])

        existing = [
            it
            for it in self.ledger.list_pending_interactions(room_id, goal_id=gid)
            if it.get("kind") == "reconcile_confirm"
        ]
        for it in existing:
            sc = it.get("scope") or {}
            if (
                int(sc.get("goal_revision") or -1) == goal_rev
                and str(sc.get("attempt_id") or "") == att_id
                and str(sc.get("workspace_anchor_hash") or "") == anchor_hash
            ):
                return it
        if existing:
            self.ledger.cancel_pending_interactions(room_id=room_id, goal_id=gid)

        payload = {
            "goal_id": gid,
            "seat_handle": goal["seat_handle"],
            "objective": goal["objective"],
            "attempt_id": att_id,
            "reason": redact_text(str(reason or diff.get("summary") or "Outcome unknown after interruption")),
            "summary": str(diff.get("summary") or ""),
            "changed_files": list(diff.get("changed_files") or [])[:50],
            "untracked_changed": list(diff.get("untracked_changed") or [])[:50],
            "head_changed": bool(diff.get("head_changed")),
            "coverage_incomplete": bool(diff.get("coverage_incomplete")),
            "external_effects_present": bool(diff.get("external_effects_present")),
            "before_anchor_hash": str(diff.get("before_hash") or ""),
            "after_anchor_hash": anchor_hash,
            "options": ["resume_from_checkpoint", "discard_goal"],
        }
        scope = {
            "goal_id": gid,
            "goal_revision": goal_rev,
            "attempt_id": att_id,
            "workspace_anchor_hash": anchor_hash,
        }
        return self.ledger.create_interaction(
            room_id=room_id,
            seat_handle=goal["seat_handle"],
            kind="reconcile_confirm",
            payload=payload,
            scope=scope,
            run_id=run_id,
            goal_id=gid,
            ttl_seconds=86_400.0,
        )

    def _probe_codex_readonly(self, thread_id: str, attempt=None) -> Dict[str, Any]:
        """Stage-1 read-only Codex probes (`thread/read`, `thread/goal/get`, `thread/turns/list`)."""
        out: Dict[str, Any] = {
            "probed": False,
            "turns_observed": False,
            "goal_observed": False,
            "thread": None,
            "goal": None,
            "turns": [],
            "active_turn_id": "",
            "latest_turn_status": "",
            "error": "",
        }
        if not thread_id:
            return out
        pinned = ((attempt or {}).get("external_effects") or {}).get("codex_daemon")
        if pinned:
            try:
                if getattr(self.codex, "daemon_identity", lambda: "")() != pinned:
                    raise ValueError("The original Codex daemon is unavailable.")
            except (OSError, RuntimeError, ValueError) as exc:
                out["error"] = redact_text(str(exc))
                return out
        read_fn = getattr(self.codex, "read_thread", None)
        get_goal_fn = getattr(self.codex, "get_goal", None)
        list_turns_fn = getattr(self.codex, "list_turns", None)
        if not (callable(read_fn) or callable(get_goal_fn)):
            return out
        out["probed"] = True
        try:
            embedded = None
            if callable(read_fn):
                res = read_fn(thread_id, include_turns=True)
                thread = res.get("thread", res) if isinstance(res, dict) else None
                if not isinstance(thread, dict) or thread.get("id") != thread_id:
                    raise ValueError("Codex thread identity did not match the requested history.")
                out["thread"] = thread
                embedded = thread.get("turns")
                if embedded is not None and not isinstance(embedded, list):
                    raise ValueError("Invalid embedded Codex turn list.")
            if callable(read_fn) or callable(list_turns_fn):
                turns = validate_turn_history(embedded) if embedded else []
                anchor = (attempt or {}).get("external_turn_id")
                if not turns or (anchor and all(t["id"] != anchor for t in turns)):
                    listed = read_codex_turn_pages(list_turns_fn, thread_id)
                    if turns:
                        def identities(items):
                            return [(t["id"], str(t["status"]).lower(), t.get("rootTurnId")) for t in items]

                        if identities(listed[-len(turns):]) != identities(turns):
                            raise ValueError("Embedded and listed Codex turns disagree.")
                    turns = listed
                if anchor and all(t["id"] != anchor for t in turns):
                    raise ValueError("Codex history does not contain the journaled turn.")
                out["turns"], out["turns_observed"] = turns, True
                if turns:
                    latest = turns[-1]
                    out["latest_turn_status"] = str(latest["status"]).lower()
                    if out["latest_turn_status"] in ACTIVE_TURN_STATES:
                        out["active_turn_id"] = latest["id"]
        except Exception as exc:
            out["error"] = redact_text(str(exc)) or "Codex turn history could not be verified."
        try:
            if callable(get_goal_fn):
                gres = get_goal_fn(thread_id)
                if not isinstance(gres, dict) or "goal" not in gres:
                    raise ValueError("Invalid Codex goal observation.")
                remote_goal = gres["goal"]
                if remote_goal is not None and (not isinstance(remote_goal, dict)
                                                or remote_goal.get("threadId", thread_id) != thread_id):
                    raise ValueError("The observed Codex goal belongs to another thread.")
                out["goal_observed"], out["goal"] = True, remote_goal
        except Exception as exc:
            out["error"] = out["error"] or redact_text(str(exc)) or "Codex goal could not be observed."
        return out

    @staticmethod
    def _prior_turn_stopped(probe, attempt):
        if not probe.get("turns_observed") or probe.get("error"):
            return False
        turns = probe.get("turns") or []
        if not turns and (attempt or {}).get("external_effects", {}).get("mutating_sent"):
            return False
        terminal = {"completed", "failed", "interrupted", "cancelled", "canceled"}
        if any(not isinstance(turn, dict) or str(turn.get("status") or "").lower() not in terminal for turn in turns):
            return False
        prior_turn = str((attempt or {}).get("external_turn_id") or "")
        return not prior_turn or any(turn.get("id") == prior_turn for turn in turns)

    def _reattach_daemon(self, goal, attempt, probe):
        if (self._closed or not attempt or goal["status"] not in ("active", "waiting_input", "waiting_approval")
                or attempt["status"] != "running"
                or not getattr(self.codex, "supports_daemon_reattach", False)):
            return False
        effects = attempt["external_effects"]
        identity, goal_created = effects.get("codex_daemon"), effects.get("daemon_goal_created_at")
        tid, turn = goal["external_thread_id"], attempt["external_turn_id"]
        objective = (probe.get("goal") or {}).get("objective", goal["objective"])
        if (not identity or type(goal_created) is not int or goal_created <= 0 or not tid or not turn
                or tid != attempt["external_thread_id"]
                or probe.get("error") or not probe.get("goal_observed") or not probe.get("turns_observed")
                or not goal_objective_matches(goal, objective)
                or not active_goal_turn(probe["turns"], turn)):
            return False
        handle, rid, run_id = goal["seat_handle"], goal["room_id"], attempt["run_id"]
        seat_lock = self._get_seat_lock(rid, handle)
        if not seat_lock.acquire(blocking=False):
            return False
        fences = []
        attached = ""
        allocated = threading.Event()
        stop_requests = threading.Event()
        cancel, done = threading.Event(), threading.Event()
        policy = effects.get("daemon_policy_hash") or ""

        def on_request(req):
            # The adapter calls this on a request thread. Never forward a decision
            # before the replacement worker owns the run and every resource fence.
            denied = {"decision": "deny", "cancelled": True}
            if (not allocated.wait(timeout=10) or stop_requests.is_set() or cancel.is_set() or self._closed or not fences or not policy
                    or req.get("provider") != "codex" or req.get("thread_id") != tid
                    or not req.get("turn_id") or not req.get("method") or not req.get("provider_request_id")):
                return denied

            def guard(conn, iid):
                for fence in fences:
                    self.ledger._assert_fence_locked(conn, fence)
                old = conn.execute(
                    "SELECT payload_json FROM pending_interactions WHERE run_id=? AND seat_handle=? "
                    "AND external_turn_id=? AND provider_request_id=? AND interaction_id<>?",
                    (run_id, handle, req["turn_id"], req["provider_request_id"], iid),
                ).fetchall()
                for row in old:
                    payload = json.loads(row[0])
                    if payload.get("thread_id") == tid and payload.get("method") == req["method"]:
                        raise StaleInteractionError("Duplicate Codex daemon request.")

            try:
                if self.codex.daemon_identity() != identity:
                    return denied
                answer = self._request_provider_interaction(
                    room_id=rid, run_id=run_id, goal_id=goal["goal_id"], seat_handle=handle,
                    req_info=req, dispatch_policy_hash=policy, cancel_ev=cancel, seat_cancel_ev=stop_requests,
                    journal_guard=guard,
                )
                if stop_requests.is_set() or cancel.is_set() or self._closed or self.codex.daemon_identity() != identity:
                    return denied
                for fence in fences:
                    self.ledger.assert_fence(fence)
                return answer
            except (RuntimeError, OSError, ValueError):
                return denied

        try:
            if self.codex.daemon_identity() != identity:
                return False
            attached = self.codex.attach_turn(tid, turn, daemon_identity=identity, objective=objective,
                                              goal_created_at=goal_created, on_server_request=on_request)
            if not isinstance(attached, str) or not attached:
                return False
            fences = self.ledger.claim_daemon_observation(goal, attempt, identity, self._owner_id)
            if not fences:
                return False
        except (RuntimeError, OSError, ValueError, TimeoutError):
            return False
        finally:
            if not fences:
                stop_requests.set()
                allocated.set()
                if attached:
                    self.codex.detach_turn(tid)
                seat_lock.release()

        key = f"{rid}:{handle}"
        control_lock = threading.Lock()
        with self._run_lock:
            self._observer_done.add(done)
            self._run_events[run_id] = done
            self._room_cancel_events.setdefault(rid, []).append(cancel)
            self._inflight_runs[run_id] = {"room_id": rid, "cancel_ev": cancel, "seat_cancel_evs": {handle: cancel},
                                           "cancelled_seats": set()}
            self._active_seats[key] = {"provider": "codex", "room_id": rid, "run_id": run_id,
                                       "seat_handle": handle, "control_lock": control_lock}
        self.codex.register_active_turn(room_id=rid, seat_handle=handle, run_id=run_id, thread_id=tid, turn_id=attached)
        allocated.set()
        self._ensure_cancel_watcher()

        def observe():
            failure = ""
            terminal = None
            snapshot = {}
            anchor_before = attempt["workspace_anchor_before"]
            end_time = attempt["started_at"] + max(1, (goal["budget_seconds"] - goal["used_seconds"])
                                                    if goal.get("budget_seconds") is not None else 28800)
            next_heartbeat = time.monotonic() + 10
            try:
                try:
                    while not self._observer_stop.is_set():
                        if time.monotonic() >= next_heartbeat:
                            for fence in fences:
                                self.ledger.heartbeat_lease(*fence, ttl_seconds=45)
                            next_heartbeat = time.monotonic() + 10
                        snapshot = self.codex.observe_attached_turn(tid, turn, daemon_identity=identity,
                                                                   objective=objective, goal_created_at=goal_created)
                        if snapshot.get("thread_id") != tid or snapshot.get("turn_id") != turn:
                            raise RuntimeError("The observed daemon turn no longer matches the journal.")
                        active = snapshot.get("active_turn_id")
                        if active:
                            self.codex.register_active_turn(room_id=rid, seat_handle=handle, run_id=run_id,
                                                            thread_id=tid, turn_id=active)
                        else:
                            self.codex.unregister_active_turn(room_id=rid, seat_handle=handle, run_id=run_id)
                        turn_status = str(snapshot.get("turn_status") or "").lower()
                        if turn_status in ("failed", "interrupted", "cancelled", "canceled"):
                            raise RuntimeError("The observed daemon turn was interrupted or failed.")
                        status = self._map_codex_goal_status(snapshot.get("goal_status"))
                        if not active and turn_status == "completed" and status and status != "active":
                            terminal = status
                            break
                        if time.time() >= end_time:
                            if active:
                                self.codex.cancel(key)
                            raise TimeoutError("The recovered goal reached its observation deadline.")
                        self._observer_stop.wait(0.4)
                except Exception as exc:
                    failure = redact_text(str(exc))[:400] or "Codex daemon observation failed."
                if self._observer_stop.is_set():
                    return
                try:
                    anchor = capture_workspace_anchor(str(anchor_before.get("workspace_path") or ""), prior_anchor=anchor_before)
                except (OSError, RuntimeError, ValueError):
                    anchor, terminal, failure = {}, None, "The recovered workspace could not be observed."
                with control_lock:
                    final = self.ledger.settle_daemon_observation(
                        goal, attempt, fences, goal_status=terminal, response=snapshot.get("response") or "",
                        reason=failure, tokens=snapshot.get("goal_tokens"), anchor=anchor,
                    )
                    with self._run_lock:
                        self._active_seats.pop(key, None)
                if final == "needs_reconcile":
                    current = self.ledger.get_goal(goal["goal_id"])
                    diff = compare_anchors(anchor_before, anchor, external_effects=attempt["external_effects"])
                    self._ensure_reconcile_interaction(room_id=rid, goal=current, attempt=attempt, diff=diff, reason=failure)
            finally:
                stop_requests.set()
                try:
                    with control_lock:
                        try:
                            self.codex.detach_turn(tid)
                        except Exception:
                            pass
                        try:
                            self.codex.unregister_active_turn(room_id=rid, seat_handle=handle, run_id=run_id)
                        except Exception:
                            pass
                        with self._run_lock:
                            self._observer_done.discard(done)
                            self._active_seats.pop(key, None)
                            self._inflight_runs.pop(run_id, None)
                            self._run_events.pop(run_id, None)
                            self._cancelled_runs.discard(run_id)
                            events = self._room_cancel_events.get(rid, [])
                            if cancel in events:
                                events.remove(cancel)
                            if not events:
                                self._room_cancel_events.pop(rid, None)
                finally:
                    seat_lock.release()
                    done.set()

        self._coord_pool.submit(observe)
        return True

    def recover_before_dispatch(self) -> None:
        """An owner must finish startup recovery before exposing mutating entry points."""
        self.ledger.cancel_interactive_interactions()
        self.ledger.cleanup_expired_dedup()
        self.reconcile_goals()

    def reconcile_goals(self, room_id: Optional[str] = None, *, auto_reap: bool = True) -> Dict[str, Any]:
        """Run 4-stage crash reconciliation for orphaned/interrupted goals (Spec v2 P0-B4, P0-B5, R4, R5).

        Never blindly replays mutating turns, falls back to `codex exec`, or switches providers.
        """
        with self._reconcile_lock:
            return self._reconcile_goals(room_id, auto_reap)

    def _reconcile_goals(self, room_id, auto_reap):
        reaped_runs = self.log.reap_orphaned_runs() if auto_reap else 0
        open_goals = self.ledger.list_open_goals(room_id=room_id, statuses=DRAIN_BLOCKING_GOAL_STATUSES)
        reconciled: List[Dict[str, Any]] = []
        run_locale = self._effective_locale()

        for goal in open_goals:
            gid = goal["goal_id"]
            rid = goal["room_id"]
            status = goal["status"]
            att = self.ledger.latest_attempt(gid)
            att_run_id = str((att or {}).get("run_id") or "")

            # Skip goals currently running in THIS live worker process.
            with self._run_lock:
                if att_run_id and att_run_id in self._inflight_runs:
                    continue

            # If a peer live PID still owns the run row, do not interfere!
            if att_run_id:
                run_row = self.log.get_run(att_run_id)
                if run_row and run_row.get("status") == "running":
                    continue

            room = self.log.get_room(rid)
            workspace = str((room or {}).get("workspace_path") or "")
            tid = str(goal.get("external_thread_id") or (att or {}).get("external_thread_id") or "")

            # 1) Interrupted control requests (`clear_requested` / `pause_requested`)
            if status == "clear_requested":
                probe = self._probe_codex_readonly(tid, att) if goal.get("provider") == "codex" and tid else {"probed": False}
                if (probe.get("goal_observed") and not probe.get("error") and probe.get("goal") is None
                        and (not att or self._prior_turn_stopped(probe, att))):
                    if self.ledger.record_orphan_observation(
                            goal, att, status="cancelled", report={"stage": 3, "control": "clear_confirmed",
                                                                  "reconciled_at": time.time()}):
                        reconciled.append({"goal_id": gid, "stage": 3, "status": "cancelled", "reason": "clear_confirmed"})
                else:
                    # Preserve visible `clear_requested` — never silently drop an unconfirmed clear!
                    reconciled.append({"goal_id": gid, "stage": 4, "status": "clear_requested", "reason": "clear_unconfirmed"})
                continue

            if status == "pause_requested":
                probe = self._probe_codex_readonly(tid, att) if goal.get("provider") == "codex" and tid else {"probed": False}
                p_goal = probe.get("goal") if isinstance(probe.get("goal"), dict) else None
                if (p_goal and str(p_goal.get("status") or "").strip().lower() == "paused"
                        and not probe.get("error") and self._same_codex_goal(goal, p_goal)
                        and (not att or self._prior_turn_stopped(probe, att))):
                    if self.ledger.record_orphan_observation(
                            goal, att, status="paused", report={"stage": 3, "control": "pause_confirmed",
                                                               "reconciled_at": time.time()}):
                        reconciled.append({"goal_id": gid, "stage": 3, "status": "paused", "reason": "pause_confirmed"})
                else:
                    reconciled.append({"goal_id": gid, "stage": 4, "status": status, "reason": "pause_unconfirmed"})
                continue

            # Only reconcile goals with interrupted/active/needs_reconcile/reserved attempts.
            if status in ("paused", "blocked", "usage_limited", "budget_limited"):
                continue

            # Stage 1: Read-only provider probe + Workspace Truth Anchor comparison
            before_anchor = (att or {}).get("workspace_anchor_before") or {}
            after_anchor = capture_workspace_anchor(str(before_anchor.get("workspace_path") or workspace), prior_anchor=before_anchor or None)
            effects = (att or {}).get("external_effects") or {}
            diff = compare_anchors(before_anchor, after_anchor, external_effects=effects)
            probe = self._probe_codex_readonly(tid, att) if goal.get("provider") == "codex" and tid else {"probed": False}

            # Stage 2: Observable active turn re-attach ONLY if adapter has verified daemon reattach
            if self._reattach_daemon(goal, att, probe):
                reconciled.append({"goal_id": gid, "stage": 2, "status": "active", "reason": "reattached"})
                continue

            # Stage 3: Proven clean pre-mutation stop / proven strict read-only completion.
            # I11 Recheck: NEVER infer read-only protection from the room's configured `access_mode` or
            # from an attempt lacking explicit persisted enforcement proof across file/shell/MCP paths!
            no_turns_started = bool(
                probe.get("probed")
                and not probe.get("error")
                and probe.get("turns_observed")
                and not probe.get("turns")
                and not effects.get("mutating_sent")
            )
            strict_ro_proven_on_attempt = bool(
                att is not None
                and effects.get("effective_access_mode") == "read-only"
                and effects.get("policy_enforceable") is True
                and effects.get("blocks_file_writes") is True
                and effects.get("blocks_shell") is True
                and effects.get("blocks_mcp_mutations") is True
            )
            clean_readonly_done = bool(
                strict_ro_proven_on_attempt
                and probe.get("probed")
                and probe.get("turns_observed")
                and not probe.get("error")
                and not probe.get("active_turn_id")
                and probe.get("latest_turn_status") == "completed"
                and goal_turn_lineage(probe.get("turns") or [], (att or {}).get("external_turn_id"))
            )
            clean_stage3 = (
                status != "needs_reconcile"
                and (att is None or att.get("status") != "outcome_unknown")
                and not diff["changed"]
                and not diff["coverage_incomplete"]
                and not diff["external_effects_present"]
                and not probe.get("active_turn_id")
                and (no_turns_started or clean_readonly_done)
            )
            if clean_stage3:
                paused = self.ledger.record_orphan_observation(
                    goal, att, status="paused", anchor=after_anchor, report={
                        "stage": 3,
                        "workspace_diff": diff,
                        "provider_probe": {"probed": probe.get("probed"), "latest_turn_status": probe.get("latest_turn_status", "")},
                        "reconciled_at": time.time(),
                    },
                )
                if paused:
                    reconciled.append({"goal_id": gid, "stage": 3, "status": "paused", "reason": "clean_reconcile"})
                continue

            # Stage 4: Unknown write outcome -> fail-closed `needs_reconcile` + versioned `reconcile_confirm`
            # Idempotency guard: if the goal is already `needs_reconcile` with the exact same
            # workspace anchor and an active `reconcile_confirm` preview, do NOT bump `goal.revision`!
            if status == "needs_reconcile" and att is not None:
                prev_after_hash = str((att.get("workspace_anchor_after") or {}).get("anchor_hash") or "")
                cur_after_hash = str(after_anchor.get("anchor_hash") or "")
                if prev_after_hash == cur_after_hash:
                    existing_rec = [
                        it
                        for it in self.ledger.list_pending_interactions(rid, goal_id=gid)
                        if it.get("kind") == "reconcile_confirm"
                        and int((it.get("scope") or {}).get("goal_revision") or -1) == int(goal["revision"])
                        and str((it.get("scope") or {}).get("workspace_anchor_hash") or "") == cur_after_hash
                    ]
                    if existing_rec:
                        reconciled.append(
                            {
                                "goal_id": gid,
                                "stage": 4,
                                "status": "needs_reconcile",
                                "interaction_id": existing_rec[0]["interaction_id"],
                                "reason": "already_needs_reconcile",
                            }
                        )
                        continue

            reason_parts: List[str] = []
            if diff["changed"]:
                reason_parts.append(diff["summary"])
            if diff["coverage_incomplete"]:
                reason_parts.append("Workspace coverage incomplete")
            if diff["external_effects_present"] or effects.get("mutating_sent"):
                reason_parts.append("Write/mutating execution interrupted before verified acknowledgement")
            if probe.get("active_turn_id") and not getattr(self.codex, "supports_daemon_reattach", False):
                reason_parts.append("Provider turn active without verified daemon reattach")
            if not reason_parts:
                reason_parts.append("Interrupted attempt outcome could not be verified as side-effect-free")
            reason_text = "; ".join(reason_parts)

            updated_goal = self.ledger.record_orphan_observation(
                goal, att, status="needs_reconcile", anchor=after_anchor, report={
                    "stage": 4,
                    "reason": reason_text,
                    "workspace_diff": diff,
                    "provider_probe": {
                        "probed": probe.get("probed"),
                        "latest_turn_status": probe.get("latest_turn_status", ""),
                        "active_turn_id": probe.get("active_turn_id", ""),
                        "error": probe.get("error", ""),
                    },
                    "reconciled_at": time.time(),
                },
            )
            if not updated_goal:
                continue
            inter = self._ensure_reconcile_interaction(
                room_id=rid,
                goal=updated_goal,
                attempt=att,
                diff=diff,
                reason=reason_text,
            )
            if status != "needs_reconcile":
                self.log.append_event(
                    rid,
                    author_seat="user",
                    kind="system_note",
                    content=t(
                        "goal.reconcile_needed_note",
                        run_locale,
                        seat=f"@{updated_goal['seat_handle']}",
                        goal_id=gid,
                        summary=diff["summary"],
                    ),
                    target_seats=[updated_goal["seat_handle"]],
                    metadata={
                        "goal_id": gid,
                        "reconcile_confirm": True,
                        "interaction_id": inter["interaction_id"],
                    },
                )
            reconciled.append(
                {
                    "goal_id": gid,
                    "stage": 4,
                    "status": "needs_reconcile",
                    "interaction_id": inter["interaction_id"],
                    "reason": reason_text,
                }
            )

        return {"reaped_runs": reaped_runs, "reconciled": reconciled}

    def resolve_interaction(
        self,
        room_id: str,
        interaction_id: str,
        *,
        decision: str,
        resume_now: bool = False,
        answers: Optional[Dict[str, Any]] = None,
        text: Optional[str] = None,
        seat_handle: Optional[str] = None,
        expected_goal_revision: Optional[int] = None,
        expected_attempt_id: Optional[str] = None,
        expected_workspace_anchor_hash: Optional[str] = None,
        expected_policy_hash: Optional[str] = None,
        expected_provider_request_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Resolve a pending interaction (`reconcile_confirm`, `approval`, `user_input`, `rewind_confirm`, `handover_confirm`)."""
        inter = self.ledger.get_interaction(interaction_id)
        if inter is None:
            raise ValueError(f"Unknown interaction_id: {interaction_id}")
        if inter["room_id"] != room_id:
            raise PermissionError(f"Interaction {interaction_id!r} does not belong to room {room_id!r}.")
        if seat_handle is not None and str(inter.get("seat_handle") or "") != normalize_seat_handle(seat_handle):
            raise PermissionError(
                f"Interaction {interaction_id!r} belongs to seat @{inter.get('seat_handle')}, not @{seat_handle}."
            )
        kind = inter["kind"]
        if inter.get("status") != "pending":
            raise ValueError(f"Interaction {interaction_id!r} is already {inter.get('status')!r} (not pending).")

        clean_decision = str(decision or "").strip().lower()
        if resume_now and (kind != "reconcile_confirm" or clean_decision != "resume_from_checkpoint"):
            raise ValueError("Only a confirmed checkpoint can start a recovery run.")
        scope = inter.get("scope") or {}
        run_locale = self._effective_locale()

        # P1-C1: Interactive approvals and structured user input requests
        if kind in ("approval", "user_input"):
            if not self._interactive_approvals_enabled:
                self.ledger.cancel_interactive_interactions(room_id=room_id)
                raise RuntimeError("Interactive approval/input bridge is disabled (fail-closed).")
            bound_policy_hash = str(scope.get("policy_hash") or "")
            live_policy_hash = self._compute_seat_policy_hash(room_id, str(inter.get("seat_handle") or ""))
            if not bound_policy_hash or live_policy_hash != bound_policy_hash:
                # Policy changed after pause/resume or room edit -> fail-closed cancel & force re-check!
                with self._interaction_waiters_lock:
                    waiter = self._interaction_waiters.get(interaction_id)
                    if waiter is not None:
                        waiter[1]["response"] = {"decision": "deny", "policy_drift": True}
                        waiter[0].set()
                self.ledger.cancel_pending_interactions(interaction_id=interaction_id)
                raise StaleInteractionError(
                    "Seat permissions changed since this approval/input request was created; re-check required."
                )
            if kind == "approval" and clean_decision not in ("approve", "allow", "accept", "deny", "reject", "cancel"):
                raise ValueError(f"Unsupported approval decision: {decision!r}")
            if kind == "user_input" and clean_decision not in ("submit", "approve", "cancel", "deny"):
                raise ValueError(f"Unsupported user_input decision: {decision!r}")
            norm_dec = (
                "approve"
                if (kind == "approval" and clean_decision in ("approve", "allow", "accept"))
                else (
                    "deny"
                    if (kind == "approval" and clean_decision in ("deny", "reject"))
                    else ("submit" if (kind == "user_input" and clean_decision in ("submit", "approve")) else clean_decision)
                )
            )
            resp_payload: Dict[str, Any] = {
                "decision": norm_dec,
                "resolved_at": time.time(),
            }
            if norm_dec == "submit" and (inter.get("payload") or {}).get("method") == "item/tool/requestUserInput":
                questions = ((inter["payload"].get("params") or {}).get("questions") or [])
                ids = [q["id"] for q in questions if isinstance(q, dict) and q.get("id")]
                if not ids or len(ids) != len(set(ids)) or any(q.get("isSecret") for q in questions):
                    raise ValueError("Unsupported question schema")
                if text is not None and answers is None and len(ids) == 1:
                    answers = {ids[0]: text}
                if not isinstance(answers, dict) or set(answers) != set(ids):
                    raise ValueError("Answers must match the requested question IDs")
                normalized = {}
                for q in questions:
                    value = answers[q["id"]]
                    values = [value] if isinstance(value, str) else value.get("answers") if isinstance(value, dict) else None
                    if not isinstance(values, list) or not values or any(not isinstance(v, str) or not v.strip() for v in values):
                        raise ValueError("Expected a nonempty string answer for each question")
                    choices = [opt.get("label") for opt in q.get("options") or []]
                    if choices and not q.get("isOther") and any(v not in choices for v in values):
                        raise ValueError("Answer is outside the requested options")
                    normalized[q["id"]] = {"answers": values}
                answers = normalized
            if norm_dec == "submit" and (inter.get("payload") or {}).get("method") == "mcpServer/elicitation/request":
                params = inter["payload"].get("params") or {}
                schema = params.get("requestedSchema") or {}
                props = schema.get("properties") or {}
                if (params.get("mode") not in ("form", "openai/form", "openaiForm")
                        or not isinstance(answers, dict) or not props
                        or not set(schema.get("required") or []).issubset(answers) or set(answers) - set(props)):
                    raise ValueError("Answer must match the requested elicitation form")
                primitive_types = {"string": (str,), "boolean": (bool,), "integer": (int,), "number": (int, float)}
                for key, value in answers.items():
                    field = props[key]
                    if (type(value) not in primitive_types.get(field.get("type"), ())
                            or ("enum" in field and value not in field["enum"])):
                        raise ValueError("Invalid field value in elicitation form")
            if isinstance(answers, dict):
                resp_payload["answers"] = dict(answers)
            if text is not None:
                resp_payload["text"] = redact_text(str(text))
                if "answers" not in resp_payload:
                    resp_payload["answers"] = {"text": redact_text(str(text))}
            with self._interaction_waiters_lock:
                waiter = self._interaction_waiters.get(interaction_id)
                if waiter is None:
                    self.ledger.cancel_pending_interactions(interaction_id=interaction_id)
                    raise StaleInteractionError("Provider request is no longer connected")
                resolved_inter = self.ledger.resolve_interaction(
                    interaction_id,
                    room_id=room_id,
                    response=resp_payload,
                    expected_seat_handle=seat_handle,
                    expected_policy_hash=expected_policy_hash or bound_policy_hash or None,
                    expected_provider_request_id=expected_provider_request_id,
                )
                waiter[1]["response"] = resp_payload
                waiter[0].set()
            ev = self.log.append_event(
                room_id,
                author_seat="user",
                kind="system_note",
                content=t(
                    "interaction.resolved_note",
                    run_locale,
                    kind=kind,
                    seat=f"@{inter['seat_handle']}",
                    decision=norm_dec,
                ),
                target_seats=[str(inter["seat_handle"])],
                metadata={
                    "interaction_id": interaction_id,
                    "interaction_kind": kind,
                    "decision": norm_dec,
                },
            )
            return {"interaction": resolved_inter, "event": ev}

        if kind == "rewind_confirm":
            return self._resolve_rewind_interaction(
                room_id=room_id,
                inter=inter,
                decision=clean_decision,
                expected_workspace_anchor_hash=expected_workspace_anchor_hash,
            )

        if kind == "handover_confirm":
            return self._resolve_handover_interaction(
                room_id=room_id,
                inter=inter,
                decision=clean_decision,
                expected_goal_revision=expected_goal_revision,
                expected_policy_hash=expected_policy_hash,
            )

        if kind != "reconcile_confirm":
            raise ValueError(f"Unsupported interaction kind: {kind!r}")
        if clean_decision == "restore_files":
            raise ValueError("`restore_files` is not available in P0-B; file restore requires P1 rewind preview.")
        if clean_decision not in ("resume_from_checkpoint", "discard_goal"):
            raise ValueError(f"Unsupported recovery decision: {decision!r} (expected 'resume_from_checkpoint' or 'discard_goal').")

        gid = str(inter.get("goal_id") or (inter.get("scope") or {}).get("goal_id") or "")
        goal = self.ledger.get_goal(gid) if gid else None
        if goal is None:
            raise ValueError(f"Associated goal not found for interaction {interaction_id!r}.")

        scope = inter.get("scope") or {}
        if int(goal["revision"]) != int(scope.get("goal_revision") or -1):
            raise StaleInteractionError(
                f"Goal revision drifted ({scope.get('goal_revision')} -> {goal['revision']}); refresh preview."
            )
        if expected_goal_revision is not None and int(expected_goal_revision) != int(goal["revision"]):
            raise StaleInteractionError(
                f"Stale goal_revision: expected {goal['revision']}, caller sent {expected_goal_revision}."
            )

        # Verify live workspace anchor has NOT drifted since the preview was generated!
        room = self.log.get_room(room_id)
        workspace = str((room or {}).get("workspace_path") or "")
        att_id = str(scope.get("attempt_id") or "")
        att = self.ledger.get_attempt(att_id) if att_id else self.ledger.latest_attempt(gid)
        before_anchor = (att or {}).get("workspace_anchor_before") or {}
        live_anchor = capture_workspace_anchor(str(before_anchor.get("workspace_path") or workspace), prior_anchor=before_anchor or None)
        bound_hash = str(scope.get("workspace_anchor_hash") or "")
        live_hash = str(live_anchor.get("anchor_hash") or "")
        if bound_hash and live_hash != bound_hash:
            # Workspace changed after preview -> refresh preview & require fresh user confirmation!
            fresh_diff = compare_anchors(before_anchor, live_anchor, external_effects=(att or {}).get("external_effects") or {})
            if att is not None:
                att = self.ledger.update_attempt(att["attempt_id"], workspace_anchor_after=live_anchor)
            self._ensure_reconcile_interaction(
                room_id=room_id,
                goal=goal,
                attempt=att,
                diff=fresh_diff,
                reason="Workspace changed after previous recovery preview; confirm updated state.",
            )
            raise StaleInteractionError(
                "Workspace evidence changed after recovery preview; a fresh preview has been created."
            )

        tid = str(goal.get("external_thread_id") or (att or {}).get("external_thread_id") or "")
        provider_stopped = not tid and not (att or {}).get("external_effects", {}).get("mutating_sent")
        if tid and goal["provider"] == "codex":
            provider_stopped = self._prior_turn_stopped(self._probe_codex_readonly(tid, att), att)
        if clean_decision == "resume_from_checkpoint" and not provider_stopped:
            raise LeaseConflictError(t("goal.prior_turn_unconfirmed", run_locale))
        effective_resume_now = bool(resume_now and goal.get("provider") in ("codex", "claude"))
        resume_request_id = "recovery/" + interaction_id if effective_resume_now else ""
        if effective_resume_now:
            current_seat = next((seat for seat in room["seat_configs"] if seat["handle"] == goal["seat_handle"]), None)
            if (not current_seat or not current_seat["enabled"] or current_seat["provider"] != goal["provider"]):
                raise StaleInteractionError("Goal owner changed since its recovery preview.")
        resolved_inter = self.ledger.resolve_interaction(
            interaction_id,
            room_id=room_id,
            response={
                "decision": clean_decision, "resume_now": effective_resume_now,
                "goal_revision": goal["revision"],
                "workspace_anchor_hash": live_hash,
                "resolved_at": time.time(),
            },
            apply_in_transaction=lambda conn: self.ledger.apply_recovery_decision(
                conn, goal=goal, attempt_id=att_id, decision=clean_decision, anchor_hash=live_hash,
                resume_request_id=resume_request_id,
            ),
            expected_goal_revision=expected_goal_revision if expected_goal_revision is not None else goal["revision"],
            expected_attempt_id=expected_attempt_id,
            expected_workspace_anchor_hash=expected_workspace_anchor_hash or bound_hash or None,
        )

        run_locale = self._effective_locale()
        if clean_decision == "resume_from_checkpoint":
            updated_goal = self.ledger.get_goal(gid)
            ev = self.log.append_event(
                room_id,
                author_seat="user",
                kind="system_note",
                content=t("goal.reconcile_continue_note" if effective_resume_now else "goal.reconcile_resumed_note",
                          run_locale, seat=f"@{goal['seat_handle']}", goal_id=gid),
                target_seats=[goal["seat_handle"]],
                metadata={"goal_id": gid, "reconcile_decision": clean_decision, "interaction_id": interaction_id},
            )
            reply = {"interaction": resolved_inter, "goal": updated_goal, "event": ev}
            if effective_resume_now:
                dispatched = self.send_message(
                    room_id=room_id, prompt=f"/goal resume {gid}", explicit_targets=[goal["seat_handle"]],
                    client_request_id=resume_request_id, confirmed_resume_revision=goal["revision"] + 1,
                )
                reply.update(dispatch=dispatched, run_id=dispatched["run_id"])
            return reply

        # `discard_goal`: NEVER modify or delete workspace files, and NEVER mark `cancelled` without confirmed
        # provider clear + stopped execution (I10)!
        tid = str(goal.get("external_thread_id") or "")
        handle = str(goal["seat_handle"])
        self.stop_room_run(room_id, seat_handles=[handle])
        stopped_ok = self._wait_for_seat_idle(room_id, handle, timeout=1.5)
        if not stopped_ok or not provider_stopped:
            req_goal = self.ledger.transition_goal(
                gid,
                status="clear_requested",
                last_reconcile={
                    "control": "discard_waiting_stop",
                    "workspace_files_modified": False,
                    "reconciled_at": time.time(),
                },
            )
            ev = self.log.append_event(
                room_id,
                author_seat="user",
                kind="system_note",
                content=t("goal.cleared_note", run_locale, seat=f"@{handle}", goal_id=gid, status="clear_requested"),
                target_seats=[handle],
                metadata={"goal_id": gid, "reconcile_decision": clean_decision, "interaction_id": interaction_id, "provider_clear_confirmed": False},
            )
            return {"interaction": resolved_inter, "goal": req_goal, "event": ev}

        clear_confirmed = True
        clear_err = ""
        if goal.get("provider") == "codex" and tid:
            # Record clear intent atomically before calling provider RPC.
            clear_goal_fn = getattr(self.codex, "clear_goal", None)
            if not callable(clear_goal_fn):
                clear_confirmed = False
                clear_err = "Provider lacks `clear_goal` capability."
            else:
                try:
                    seat = next(c for c in room["seat_configs"] if c["handle"] == handle and c["enabled"])
                    with self._goal_control_fences(goal, seat, tid):
                        clear_goal_fn(tid)
                except Exception as exc:
                    clear_confirmed = False
                    clear_err = redact_text(str(exc))[:400]

        if not clear_confirmed:
            pending_goal = self.ledger.transition_goal(
                gid,
                status="clear_requested",
                checkpoint={
                    "decision": "discard_goal",
                    "attempt_id": att_id,
                    "workspace_anchor_hash": live_hash,
                    "workspace_files_modified": False,
                    "provider_clear_confirmed": False,
                    "error": clear_err,
                    "confirmed_at": time.time(),
                },
                last_reconcile={
                    "control": "discard_clear_unconfirmed",
                    "error": clear_err,
                    "workspace_files_modified": False,
                    "reconciled_at": time.time(),
                },
            )
            ev = self.log.append_event(
                room_id,
                author_seat="user",
                kind="system_note",
                content=t("goal.cleared_note", run_locale, seat=f"@{handle}", goal_id=gid, status="clear_requested"),
                target_seats=[handle],
                metadata={"goal_id": gid, "reconcile_decision": clean_decision, "interaction_id": interaction_id, "provider_clear_confirmed": False, "error": clear_err},
            )
            return {"interaction": resolved_inter, "goal": pending_goal, "event": ev}

        updated_goal = self.ledger.transition_goal(
            gid,
            status="cancelled",
            checkpoint={
                "decision": "discard_goal",
                "attempt_id": att_id,
                "workspace_anchor_hash": live_hash,
                "workspace_files_modified": False,
                "provider_clear_confirmed": True,
                "confirmed_at": time.time(),
            },
        )
        ev = self.log.append_event(
            room_id,
            author_seat="user",
            kind="system_note",
            content=t("goal.reconcile_discarded_note", run_locale, seat=f"@{handle}", goal_id=gid),
            target_seats=[handle],
            metadata={"goal_id": gid, "reconcile_decision": clean_decision, "interaction_id": interaction_id, "provider_clear_confirmed": True},
        )
        return {"interaction": resolved_inter, "goal": updated_goal, "event": ev}

    def _resolve_rewind_interaction(
        self,
        *,
        room_id: str,
        inter: Dict[str, Any],
        decision: str,
        expected_workspace_anchor_hash: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Resolve a `/rewind` confirmation (`confirm_chat_only`, `confirm_chat_and_files`, or `cancel`)."""
        scope = inter.get("scope") or {}
        payload = inter.get("payload") or {}
        if decision not in ("confirm_chat_only", "confirm_chat_and_files", "cancel"):
            raise ValueError(
                f"Unsupported rewind decision: {decision!r} (expected confirm_chat_only, confirm_chat_and_files, or cancel)."
            )
        room = self.log.get_room(room_id)
        workspace = str((room or {}).get("workspace_path") or "")
        bound_hash = str(scope.get("workspace_anchor_hash") or "")
        target_seq = int(payload.get("target_seq") or 0)
        rw_res = {}
        files_restored = decision == "confirm_chat_and_files"
        if files_restored and (not payload.get("git_verified") or not bound_hash or "latest_seq" not in scope):
            raise ValueError(t("rewind.base", self._effective_locale()))

        def apply_rewind(conn):
            if decision == "cancel":
                return
            # Older previews cannot authorize a destructive operation. All rows
            # after the preview must be its own notice, including on retry.
            latest = scope.get("latest_seq")
            if latest is None or self.log._has_running(conn, room_id):
                raise StaleInteractionError(t("rewind.busy", self._effective_locale()))
            extra = conn.execute("SELECT metadata_json FROM events WHERE room_id=? AND seq>?",
                                 (room_id, latest)).fetchall()
            if any(json.loads(row[0]).get("interaction_id") != inter["interaction_id"] for row in extra):
                raise StaleInteractionError(t("rewind.history", self._effective_locale()))
            if files_restored:
                base = conn.execute("SELECT base_head FROM rewind_bases WHERE seq=? AND workspace_path=?",
                                    (target_seq, workspace)).fetchone()
                patch = rewind_patch(workspace, base[0]) if base else None
                if (patch is None or base[0] != payload.get("base_head")
                        or hashlib.sha256(patch[2]).hexdigest() != bound_hash):
                    raise StaleInteractionError(t("rewind.workspace", self._effective_locale()))
                apply_rewind_patch(patch[0], patch[2])
            rw_res.update(self.log.rewind_room_events_in_transaction(conn, room_id, target_seq))

        resolved_inter = self.ledger.resolve_interaction(
            inter["interaction_id"],
            room_id=room_id,
            response={"decision": decision, "resolved_at": time.time()},
            expected_workspace_anchor_hash=expected_workspace_anchor_hash or bound_hash or None,
            apply_in_transaction=apply_rewind,
        )
        run_locale = self._effective_locale()
        if decision == "cancel":
            ev = self.log.append_event(
                room_id,
                author_seat="user",
                kind="system_note",
                content=t("dispatch.rewind_cancel", run_locale),
                metadata={"rewind": True, "decision": "cancel"},
            )
            return {"interaction": resolved_inter, "event": ev, "files_restored": False}

        ev = self.log.append_event(
            room_id,
            author_seat="user",
            kind="system_note",
            content=(
                t("dispatch.rewind_done", run_locale, seq=target_seq, count=rw_res["removed_events"], files=t("value.yes" if files_restored else "value.no", run_locale))
            ),
            metadata={"rewind": True, "decision": decision, "target_seq": target_seq, "files_restored": files_restored},
        )
        return {"interaction": resolved_inter, "event": ev, "rewind": rw_res, "files_restored": files_restored}

    def _resolve_handover_interaction(
        self,
        *,
        room_id: str,
        inter: Dict[str, Any],
        decision: str,
        expected_goal_revision: Optional[int] = None,
        expected_policy_hash: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Resolve a `handover_confirm` interaction with live target-seat policy verification (P2-E2)."""
        scope = inter.get("scope") or {}
        target_seat = str(scope.get("target_seat") or inter.get("seat_handle") or "")
        def target_policy():
            room = self.log.get_room(room_id)
            cfg = next((c for c in (room or {}).get("seat_configs", []) if c["enabled"] and
                        c["handle"] == target_seat and c["provider"] == scope.get("target_provider")), None)
            if not cfg:
                return {"blocked": True, "reason": "Target seat unavailable."}
            try:
                mode = self._seat_execution_scope(room, cfg)[1]
            except Exception as exc:
                return {"blocked": True, "reason": redact_text(str(exc))}
            policy = self.resolve_seat_access_policy(cfg["provider"], mode)
            policy["policy_hash"] = self._compute_seat_policy_hash(room_id, target_seat)
            return policy

        res = self.workflows.confirm_handover(
            inter["interaction_id"],
            room_id=room_id,
            decision=decision,
            expected_goal_revision=expected_goal_revision,
            expected_policy_hash=expected_policy_hash,
            live_target_policy=target_policy(),
            refresh_policy=target_policy,
        )
        ev = self.log.append_event(
            room_id,
            author_seat="user",
            kind="system_note",
            content=t("dispatch.handover", self._effective_locale(), seat=target_seat, decision=decision),
            target_seats=[target_seat] if target_seat else None,
            metadata={"handover": True, "interaction_id": inter["interaction_id"], "decision": decision},
        )
        return {**res, "event": ev}

    def close(self) -> None:
        with self._reconcile_lock:
            self._closed = True
            self._observer_stop.set()
        try:
            self.scheduler.stop(timeout=2.0)
        except Exception:
            pass
        with self._run_lock:
            for info in self._inflight_runs.values():
                info["cancel_ev"].set()
        with self._interaction_waiters_lock:
            for _iid, (ev, box) in list(self._interaction_waiters.items()):
                self.ledger.cancel_pending_interactions(interaction_id=_iid)
                box.setdefault("response", {"decision": "deny", "cancelled": True})
                ev.set()
        for adapter in (self.agy, self.codex, self.claude, self.hermes, self.opencode, self.pi, self.acp, self.hermes_acp):
            closer = getattr(adapter, "close", None)
            if closer is not None:
                try:
                    closer()
                except Exception:
                    pass
        with self._run_lock:
            observers = tuple(self._observer_done)
        for done in observers:
            done.wait(timeout=4)
        try:
            self.log.flush_live_states()
        except Exception:
            pass
        self._coord_pool.shutdown(wait=False)
        self._pool.shutdown(wait=False)
