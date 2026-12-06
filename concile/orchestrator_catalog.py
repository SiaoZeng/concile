"""Provider catalog discovery, seat access policy resolution, and snapshot assembly."""

from __future__ import annotations

import concurrent.futures
import hashlib
import json
import threading
import time
from typing import Any, Dict, List, Optional

from concile.acp_adapter import resolve_acp_access_policy
from concile.agy_adapter import resolve_agy_access_policy
from concile.catalog_service import discover_workspaces
from concile.claude_adapter import resolve_claude_access_policy
from concile.codex_adapter import resolve_codex_access_policy
from concile.event_log_rooms import RoomNotFoundError
from concile.hermes_adapter import resolve_hermes_access_policy
from concile.i18n import resolve_locale, t
from concile.orchestrator_common import (
    CATALOG_TTL_SECONDS,
    _ACCESS_MODES,
    _ACP_PROVIDERS,
    _CATALOG_PROVIDER_TIMEOUT,
    _PROVIDER_LABELS,
)
from concile.pi_adapter import resolve_pi_access_policy
from concile.redaction import normalize_workspace_path
from concile.slash_commands import build_capability_catalog
from concile.workspace_evidence import detect_git_root
from concile.log import get_logger

logger = get_logger(__name__)

class OrchestratorCatalogMixin:
    """Provider catalog discovery, seat access policy resolution, and snapshot assembly."""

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
            logger.debug("catalog provider call failed; using the default", exc_info=True)
            return default

    @staticmethod
    def _call_list_models(adapter: Any, force_refresh: bool) -> List[Dict[str, Any]]:
        fn = getattr(adapter, "list_models", None)
        if fn is None:
            return []
        try:
            res = fn(force_refresh=force_refresh)
        except TypeError:
            try:
                res = fn()
            except Exception:
                logger.debug("provider model listing failed; reporting no models", exc_info=True)
                return []
        except Exception:
            logger.debug("provider model refresh failed; reporting no models", exc_info=True)
            return []
        return res if isinstance(res, list) else []

    def _fast_catalog_signatures(self) -> Dict[str, str]:
        """Collect lightweight (< 1 ms, no subprocess) change signatures for local-file / runtime providers."""
        sigs: Dict[str, str] = {}
        hermes_sig = getattr(self.hermes, "catalog_signature", None)
        if callable(hermes_sig):
            val = self._safe_call(hermes_sig, "")
            if val:
                sigs["hermes"] = str(val)
        claude_sig = getattr(self.claude, "config_signature", None)
        if callable(claude_sig):
            val = self._safe_call(claude_sig, "")
            if val:
                sigs["claude"] = str(val)
        for prov in ("opencode", "acp", "hermes_acp"):
            adapter = self._adapter_for(prov)
            rev_fn = getattr(adapter, "models_revision", None)
            if callable(rev_fn):
                val = self._safe_call(rev_fn, "")
                if val and val != "0":
                    sigs[prov] = str(val)
        return sigs

    def catalog_revision(self) -> str:
        """Compact revision token covering cached CLI models + live Hermes/Claude config + ACP model discovery."""
        with self._catalog_lock:
            base = self._catalog_version
        sigs = self._fast_catalog_signatures()
        if not base and not sigs:
            return ""
        raw = json.dumps({"v": base, "s": sigs}, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]

    def _load_provider_entry(self, provider: str, force_refresh: bool) -> Dict[str, Any]:
        adapter = self._adapter_for(provider)
        available = bool(self._safe_call(getattr(adapter, "is_available", None), provider == "hermes"))
        if provider == "hermes":
            models = self._call_list_models(adapter, force_refresh)
            seats = self._safe_call(getattr(adapter, "list_seats", None), [])
            entry: Dict[str, Any] = {
                "label": _PROVIDER_LABELS[provider],
                "available": available,
                "models": models or [],
                "profiles": [s["target"] for s in (seats or []) if isinstance(s, dict) and s.get("target")],
                "accessModes": [dict(a) for a in _ACCESS_MODES[provider]],
            }
            return entry
        models = self._call_list_models(adapter, force_refresh)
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
                    logger.debug("provider catalog load failed or timed out; keeping the previous entry", exc_info=True)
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

    @staticmethod
    def _providers_fingerprint(providers: Dict[str, Any]) -> str:
        # Exclude fast-signature file/runtime providers (`hermes`, `claude`, `acp`, `hermes_acp`)
        # from the slow-provider fingerprint so file/runtime edits flip `catalog_revision()` once
        # (never twice: once on sig change and again after lazy reload).
        _FAST_ONLY = frozenset({"hermes", "claude", "acp", "hermes_acp"})
        slim = {
            k: {
                "a": bool(v.get("available")),
                "m": v.get("models") or [],
                "p": v.get("profiles") or [],
            }
            for k, v in providers.items()
            if isinstance(v, dict) and k not in _FAST_ONLY
        }
        return hashlib.sha256(
            json.dumps(slim, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        ).hexdigest()[:16]

    def _store_providers(
        self,
        providers: Dict[str, Any],
        *,
        fast_sigs: Optional[Dict[str, str]] = None,
        update_ts: bool = True,
    ) -> bool:
        fp = self._providers_fingerprint(providers)
        sigs = dict(fast_sigs) if fast_sigs is not None else self._fast_catalog_signatures()
        with self._catalog_lock:
            changed = fp != self._catalog_version or sigs != self._catalog_fast_sigs
            self._catalog_providers = providers
            if update_ts:
                self._catalog_ts = time.monotonic()
            self._catalog_version = fp
            self._catalog_fast_sigs = sigs
        return changed

    def _background_refresh(self) -> None:
        try:
            with self._catalog_load_lock:
                fast_sigs = self._fast_catalog_signatures()
                changed = self._store_providers(self._load_providers(force_refresh=True), fast_sigs=fast_sigs)
            if changed:
                notify = getattr(self.log, "_notify_change", None)
                if callable(notify):
                    notify()
        except Exception:
            logger.warning("background catalog refresh failed", exc_info=True)
        finally:
            with self._catalog_lock:
                self._catalog_refreshing = False

    def _get_providers(self, force_refresh: bool) -> Dict[str, Any]:
        requested_at = time.monotonic()
        with self._catalog_lock:
            cached = self._catalog_providers
            prev_sigs = dict(self._catalog_fast_sigs)
        if cached is not None and not force_refresh:
            cur_sigs = self._fast_catalog_signatures()
            dirty_fast = [p for p in set(cur_sigs) | set(prev_sigs) if cur_sigs.get(p) != prev_sigs.get(p)]
            if dirty_fast:
                refreshed_entries: Dict[str, Any] = {}
                for p in dirty_fast:
                    try:
                        refreshed_entries[p] = self._load_provider_entry(p, force_refresh=False)
                    except Exception:
                        logger.debug("provider catalog entry reload failed", exc_info=True)
                if refreshed_entries:
                    with self._catalog_lock:
                        base = dict(self._catalog_providers or cached)
                        base.update(refreshed_entries)
                        self._catalog_providers = base
                        self._catalog_version = self._providers_fingerprint(base)
                        for p in refreshed_entries:
                            if p in cur_sigs:
                                self._catalog_fast_sigs[p] = cur_sigs[p]
                            else:
                                self._catalog_fast_sigs.pop(p, None)
                        cached = base
            with self._catalog_lock:
                age = time.monotonic() - self._catalog_ts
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
            fast_sigs = self._fast_catalog_signatures()
            providers = self._load_providers(force_refresh)
            self._store_providers(providers, fast_sigs=fast_sigs)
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
                logger.debug("could not list recent room workspaces for catalog warm-up", exc_info=True)
                extra_ws = ()
            futs = []
            for fn in (
                lambda: self._safe_call(self._get_providers, None, False),
                lambda: self._discovery_cache.get_or_load(
                    ("agy_agents", id(self.agy)),
                    lambda: self.agy.list_agents(),
                    fallback=[],
                    has_fallback=True,
                ),
                lambda: self._discovery_cache.get_or_load(
                    ("codex_interview", id(self.codex)),
                    lambda: bool(self.codex.supports_structured_interview()),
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
                    logger.debug("catalog warm-up pool already shut down", exc_info=True)
                    return
            for f in futs:
                try:
                    f.result(timeout=20.0)
                except Exception:
                    logger.debug("catalog warm-up task failed", exc_info=True)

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
            if steer_entry is not None and cfg["provider"] in ("opencode", "acp", "hermes_acp", "antigravity"):
                adapter = self._adapter_for(cfg["provider"])
                caps = self._safe_call(getattr(adapter, "capabilities", None), None) if adapter is not None else None
                if cfg["provider"] == "opencode":
                    steer_unsupported = isinstance(caps, dict) and "supports_mid_turn_steering" in caps and not caps.get("supports_mid_turn_steering")
                else:
                    steer_unsupported = not isinstance(caps, dict) or not caps.get("supports_mid_turn_steering")
                if steer_unsupported:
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
            "catalogRevision": self.catalog_revision(),
            "catalogAgeSeconds": round(age, 1),
            "refreshing": refreshing,
        }

    def open_room(self, room_id: Optional[str], workspace: Optional[str] = None) -> Dict[str, Any]:
        """Return the room `room_id` (switching its workspace when `workspace` differs).

        An unknown `room_id` raises `RoomNotFoundError`: opening never creates a room under a given id,
        so nothing that arrives after `delete_room` can resurrect the room. Only the first-run bootstrap
        without a room id creates one; `create_room` is the explicit create path.
        """
        room = self.log.get_room(room_id) if room_id else self.log.latest_room()
        if room_id and room is None:
            raise RoomNotFoundError(t("room.not_found", self._effective_locale(), room=room_id))
        if room and (workspace is None or normalize_workspace_path(workspace) == room["workspace_path"]):
            return room
        with self.scheduler.admission.admit() as allowed:
            if not allowed:
                raise RuntimeError(t("dispatch.app.draining", self._effective_locale()))
            return self.log.ensure_room(room_id=room_id, workspace_path=workspace, must_exist=bool(room_id))

    def _workspace_recovery_interactions(
        self,
        room: Dict[str, Any],
        rooms: List[Dict[str, Any]],
    ) -> List[Dict[str, Any]]:
        """Return pending `reconcile_confirm` interactions from other rooms sharing this workspace root."""
        cur_ws = normalize_workspace_path(str(room.get("workspace_path") or "")) if room.get("workspace_path") else ""
        if not cur_ws:
            return []
        candidates = self.ledger.list_pending_recovery_interactions(exclude_room_id=room["room_id"])
        if not candidates:
            return []
        cur_git = detect_git_root(cur_ws)
        target_root = str(cur_git) if cur_git is not None else cur_ws
        room_map = {r["room_id"]: r for r in rooms if isinstance(r, dict) and r.get("room_id")}
        root_cache: Dict[tuple[str, str], str] = {}
        matched: List[Dict[str, Any]] = []
        for inter in candidates:
            other_rid = str(inter.get("room_id") or "")
            if not other_rid:
                continue
            other_room = room_map.get(other_rid)
            if other_room is None:
                other_room = self.log.get_room(other_rid)
                if other_room is not None:
                    room_map[other_rid] = other_room
            if not other_room or not other_room.get("workspace_path"):
                continue
            other_seat = str(inter.get("seat_handle") or "")
            cache_k = (other_rid, other_seat if (other_room.get("worktree_enabled") and not other_room.get("primary_writer")) else "")
            if cache_k not in root_cache:
                raw_ws = str(other_room["workspace_path"])
                if cache_k[1]:
                    wt_ws = self.log.worktree_binding(other_rid, cache_k[1])
                    if wt_ws:
                        raw_ws = wt_ws
                other_ws = normalize_workspace_path(raw_ws)
                other_git = detect_git_root(other_ws) if other_ws else None
                root_cache[cache_k] = str(other_git) if other_git is not None else other_ws
            if root_cache[cache_k] != target_root:
                continue
            item = dict(inter)
            payload = dict(inter.get("payload") or {})
            payload["source_room_title"] = str(other_room.get("title") or other_rid)
            item["payload"] = payload
            matched.append(item)
        return matched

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
                raise RoomNotFoundError(t("room.not_found", self._effective_locale(), room=room_id))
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
            "catalog_revision": self.catalog_revision(),
            "goals": self.ledger.list_goals(rid, include_all_open=True),
            "pending_interactions": self.ledger.list_pending_interactions(rid),
            "workspace_recovery_interactions": self._workspace_recovery_interactions(room, rooms),
            "workflows": self.workflows.list_workflows(rid, limit=20),
            "worktrees": self.worktrees.list_worktrees(rid, lightweight=True),
            "attachments": self.attachments.list_attachments(rid),
            "schedules": self.scheduler.list_schedules(room_id=rid),
            "events": events,
            "runs": runs,
            "active_run": running_runs[-1] if running_runs else None,
            "active_runs": running_runs,
        }
