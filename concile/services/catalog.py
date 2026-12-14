"""Provider catalog discovery, the room's slash-command catalog, and snapshot assembly (`CatalogService`, plan
task 4D).

Every provider-specific decision comes from the provider registry (`concile.providers`) through the
`Instances` port; the instances' own catalog part (`providerInstances`, model listings, their revision) comes
from the same service through its `InstanceCatalog` port.
"""

from __future__ import annotations

import concurrent.futures
import hashlib
import json
import threading
import time
from typing import Any, Dict, List, Mapping, Optional

from concile.autopilot import legacy_pause_display
from concile.work_protocol import drafts
from concile.work_panel import read_panel
from concile.catalog_service import CatalogDiscoveryCache, discover_workspaces
from concile.event_log_rooms import RoomNotFoundError
from concile.i18n import resolve_locale, t
from concile.log import get_logger
from concile.orchestrator_common import CATALOG_TTL_SECONDS, _CATALOG_PROVIDER_TIMEOUT
from concile.providers import registry
from concile.providers.registry import Instance
from concile.providers.slash_modes import SESSION_COMMANDS_REVISION_KEY
from concile.redaction import normalize_workspace_path
from concile.services.ports import CatalogInstances, SeatScopes
from concile.services.runtime import Executors, ShutdownGate, effective_locale, safe_call
from concile.slash_commands import build_capability_catalog
from concile.workspace_evidence import detect_git_root

logger = get_logger(__name__)


def _revision_token(providers_version: str, fast_sigs: Mapping[str, str], instances_rev: str) -> str:
    """The catalog revision of its three parts; empty until a catalog was loaded."""
    if not providers_version and not fast_sigs:
        return ""
    raw = json.dumps({"v": providers_version, "s": dict(fast_sigs), "i": instances_rev},
                     sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def _opt(option: Any, key: str) -> str:
    """Field of an access-mode picker entry (`AccessModeOption` or its `{"id", "label_key"}` dict)."""
    return option[key] if isinstance(option, dict) else getattr(option, key)


def _list_skills(adapter: Any, workspace: str) -> Any:
    fn = getattr(adapter, "list_skills", None)
    return fn(workspace) if callable(fn) else []


def _list_agents(adapter: Any) -> Any:
    fn = getattr(adapter, "list_agents", None)
    return fn() if callable(fn) else []


class CatalogService:
    """Provider catalog (parallel load, stale-while-revalidate, background warm-up), slash catalog, snapshots."""

    def __init__(self, log: Any, *, ledger: Any, workflows: Any, worktrees: Any, attachments: Any, scheduler: Any,
                 gate: ShutdownGate, executors: Executors, instances: CatalogInstances, scopes: SeatScopes) -> None:
        self.log = log
        self.ledger = ledger
        self.workflows = workflows
        self.worktrees = worktrees
        self.attachments = attachments
        self.scheduler = scheduler
        self._gate = gate
        self._executors = executors
        self._instances = instances
        self._scopes = scopes
        self._catalog_lock = threading.Lock()
        self._catalog_load_lock = threading.Lock()
        self._catalog_providers: Optional[Dict[str, Any]] = None
        self._catalog_ts = 0.0
        self._catalog_version = ""
        self._catalog_fast_sigs: Dict[str, str] = {}
        self._catalog_refreshing = False
        self._discovery_cache = CatalogDiscoveryCache(ttl_seconds=60.0)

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
        for iid, fn in self._instances.catalog_signature_fns():
            val = safe_call(fn, "")
            if val and val != "0":
                sigs[iid] = str(val)
        return sigs

    def catalog_revision(self) -> str:
        """Compact revision token covering cached CLI models + live Hermes/Claude config + ACP model discovery
        + the provider instances (`list_provider_instances`), so snapshots carry instance changes as a 16-char
        token and the UI refetches the catalog only when something moved. Empty until a catalog was loaded."""
        with self._catalog_lock:
            base = self._catalog_version
        instances_rev = self._instances.instances_revision()
        return _revision_token(base, self._fast_catalog_signatures(), instances_rev)

    def _load_provider_entry(self, provider: str, force_refresh: bool) -> Dict[str, Any]:
        adapter = self._instances.adapter_for(provider)
        caps = registry.capabilities_for(provider)
        # A profile CLI without availability probe (or a failing one) is listed as available, as before 3B;
        # a disabled or broken instance never is.
        available = adapter is not None and bool(safe_call(getattr(adapter, "is_available", None),
                                                                 caps.seat_profiles))
        models = self._call_list_models(adapter, force_refresh)
        entry: Dict[str, Any] = {"label": registry.label_for(provider), "available": available, "models": models or []}
        if caps.seat_profiles:
            seats = safe_call(getattr(adapter, "list_seats", None), [])
            entry["profiles"] = [s["target"] for s in (seats or []) if isinstance(s, dict) and s.get("target")]
        entry["accessModes"] = registry.access_mode_options_for(provider)
        return entry

    def _load_providers(self, force_refresh: bool) -> Dict[str, Any]:
        """Load all provider catalogs in PARALLEL (slow CLI subprocesses no longer add up)."""
        order = registry.DEFAULT_INSTANCE_IDS
        out: Dict[str, Any] = {}
        # Model listings of the non-default instances run alongside, never waited for (`_store_instance_models`).
        self._instances.load_instance_models(force_refresh, missing_only=False)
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
                        "label": registry.label_for(p),
                        "available": False,
                        "models": [],
                        "accessModes": registry.access_mode_options_for(p),
                        **({"profiles": []} if registry.capabilities_for(p).seat_profiles else {}),
                    }
        finally:
            ex.shutdown(wait=False)
        return out

    @staticmethod
    def _providers_fingerprint(providers: Dict[str, Any]) -> str:
        # Exclude fast-signature file/runtime providers (`live_catalog`) from the slow-provider
        # fingerprint so file/runtime edits flip `catalog_revision()` once (never twice: once on sig
        # change and again after lazy reload).
        _FAST_ONLY = registry.instance_ids_where(lambda caps: caps.live_catalog)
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
                if age > CATALOG_TTL_SECONDS and not self._catalog_refreshing and not self._gate.closed:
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
            if self._gate.closed:
                return
            try:
                rooms = self.log.list_rooms(limit=20)
                extra_ws = tuple(sorted({str(r.get("workspace_path") or "") for r in rooms if r.get("workspace_path")}))
            except Exception:
                logger.debug("could not list recent room workspaces for catalog warm-up", exc_info=True)
                extra_ws = ()
            futs = []
            warmers = [lambda: safe_call(self._get_providers, None, False)]
            for inst in self._instances.default_instances_with(lambda caps: caps.agent_discovery):
                warmers.append(lambda inst=inst: self._discovery_cache.get_or_load(
                    ("agents", id(inst.adapter)), inst.adapter.list_agents, fallback=[], has_fallback=True))
            for inst in self._instances.default_instances_with(lambda caps: caps.structured_interview != "never"):
                warmers.append(lambda inst=inst: self._discovery_cache.get_or_load(
                    ("interview", id(inst.adapter)), lambda: registry.structured_interview_available(inst),
                    fallback=False, has_fallback=True))
            warmers.append(lambda: self._discovery_cache.get_or_load(
                ("workspaces", extra_ws),
                lambda: discover_workspaces(extra_ws),
                fallback=[],
                has_fallback=True,
            ))
            for fn in warmers:
                if self._gate.closed:
                    return
                try:
                    futs.append(self._executors.coord.submit(fn))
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

    def _localized_access_modes(self, provider: str, locale: str) -> List[Dict[str, Any]]:
        inst = self._instances.instance(provider)
        options = (inst.capabilities.access_mode_options if isinstance(inst, Instance)
                   else registry.access_mode_label_keys_for(provider))
        raw_modes = [{"id": _opt(o, "id"), "label": t(_opt(o, "label_key"), locale)} for o in options]
        out: List[Dict[str, Any]] = []
        for entry in raw_modes:
            pol = self._instances.resolve_seat_access_policy(provider, entry["id"], locale=locale)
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

    def _acp_commands(self, room_id, seats, sessions):
        dynamic = {}
        for cfg in seats:
            provider, handle = cfg["provider"], cfg["handle"]
            sid = (sessions.get(handle) or {}).get("external_thread_id")
            if not isinstance(inst := self._instances.seat_instance(cfg) if cfg["enabled"] and sid else None, Instance) or not inst.capabilities.session_commands:
                continue
            adapter = inst.adapter
            if hasattr(adapter, "seat_commands"):
                commands = adapter.seat_commands(f"{room_id}:{handle}", sid)
            else:
                commands = safe_call(getattr(adapter, "available_commands", None), [], sid)
            for command in commands:
                key = (provider, command["name"])
                item = dynamic.setdefault(key, {**command, "provider": provider, "seat_sessions": {}})
                item["seat_sessions"][handle] = sid
        return [dynamic[key] for key in sorted(dynamic)]

    def slash_catalog(self, room, workspace, locale, *, discover=True, probe_interview=False, force_refresh=False):
        seats = (room or {}).get("seat_configs") or []
        sessions = self.log.list_seat_sessions(room["room_id"]) if discover and room else {}
        dynamic = self._acp_commands((room or {}).get("room_id", ""), seats, sessions)
        policies = {c["handle"]: self._scopes.room_seat_policy(room, c, locale) for c in seats}
        seat_insts = [(cfg, self._instances.seat_instance(cfg)) for cfg in seats]

        def _first(predicate: Any) -> Any:
            return next((inst for cfg, inst in seat_insts if cfg.get("enabled") and isinstance(inst, Instance)
                         and predicate(inst.capabilities)), None)

        # Native discovery of the room's instances (skills, subagents, structured interview), in parallel when
        # more than one is cold; transient adapter failures are never cached for the full 60s TTL.
        skill_inst = _first(lambda caps: caps.skill_discovery)
        agent_inst = _first(lambda caps: caps.agent_discovery)
        interview_inst = _first(lambda caps: caps.structured_interview != "never")
        loads: Dict[str, Any] = {}
        if discover and skill_inst is not None:
            loads["skills"] = (("skills", id(skill_inst.adapter), workspace),
                               lambda: _list_skills(skill_inst.adapter, workspace), force_refresh, [])
        if discover and agent_inst is not None:
            loads["agents"] = (("agents", id(agent_inst.adapter)), lambda: _list_agents(agent_inst.adapter),
                               force_refresh, [])
        if interview_inst is not None and (discover or probe_interview) and self._instances.approvals_enabled:
            loads["interview"] = (("interview", id(interview_inst.adapter)),
                                  lambda: registry.structured_interview_available(interview_inst),
                                  force_refresh or probe_interview, False)
        found = self._discover_parallel(loads)
        entries = build_capability_catalog(
            locale=locale, seat_configs=seats, effective_policies=policies,
            workspace_path=workspace if discover else "",
            dynamic_commands=dynamic,
            codex_skills=found.get("skills") or [],
            agy_agents=found.get("agents") or [],
            worktrees_enabled=self.worktrees.is_enabled(),
            instance_caps={cfg["handle"]: inst.capabilities if isinstance(inst, Instance) else None
                       for cfg, inst in seat_insts},
        )
        self._annotate_seat_capabilities(entries, seat_insts, locale, interview_inst, bool(found.get("interview")),
                                         discover or probe_interview, policies)
        return entries

    def _discover_parallel(self, loads: Dict[str, Any]) -> Dict[str, Any]:
        """Run the discovery `loads` (name -> (cache key, loader, force_refresh, fallback)) through the cache."""
        def _load(spec: Any) -> Any:
            key, loader, force, fallback = spec
            return self._discovery_cache.get_or_load(key, loader, force_refresh=force, fallback=fallback,
                                                     has_fallback=True)

        if len(loads) > 1:
            futs = {name: self._executors.coord.submit(_load, spec) for name, spec in loads.items()}
            return {name: fut.result() for name, fut in futs.items()}
        return {name: _load(spec) for name, spec in loads.items()}

    def _annotate_seat_capabilities(self, entries, seat_insts, locale, interview_inst, interview_supported, probed, policies):
        """Per-seat availability that depends on live capabilities (interview, read-only, native steering)."""
        plan_on = next(entry for entry in entries if entry["name"] == "plan on")
        steer_entry = next((entry for entry in entries if entry["name"] == "steer"), None)
        if interview_inst is not None and probed and not (self._instances.approvals_enabled and interview_supported):
            grill = next(entry for entry in entries if entry["name"] == "grill-me")
            for cfg, inst in seat_insts:
                if isinstance(inst, Instance) and inst.capabilities.structured_interview != "never":
                    grill["seat_capabilities"][cfg["handle"]].update(
                        available=False, execution_kind="unavailable",
                        reason=t("slash.interview_unavailable", locale),
                    )
        for cfg, inst in seat_insts:
            if isinstance(inst, Instance):
                mode = "read-only" if cfg.get("plan_mode") else policies[cfg["handle"]]["effective_access_mode"]
                caps = registry.capabilities_for_access(inst, mode)
                if caps != inst.capabilities:
                    for entry in entries:
                        if ((entry["name"] == "compact" and not caps.native_compact)
                                or (entry["name"] == "steer" and caps.mid_turn_steering == "never")):
                            entry["seat_capabilities"][cfg["handle"]].update(
                                available=False, execution_kind="unavailable", reason=t(registry.READ_ONLY_STREAM, locale))
            restricted = self._instances.instance_access_policy(inst, "read-only", locale)
            if restricted["blocked"]:
                plan_on["seat_capabilities"][cfg["handle"]].update(available=False, reason=restricted["reason"])
            if steer_entry is not None and not (isinstance(inst, Instance) and registry.native_steering(inst)):
                steer_entry["seat_capabilities"][cfg["handle"]].update(
                    available=False,
                    execution_kind="unavailable",
                    reason=f"Not supported on {cfg['provider']}",
                )

    def get_catalog(
        self,
        *,
        force_refresh: bool = False,
        locale: Optional[str] = None,
        room_id: Optional[str] = None,
        workspace_path: Optional[str] = None,
    ) -> Dict[str, Any]:
        eff_loc = effective_locale(self.log, locale)
        if force_refresh:
            self._discovery_cache.invalidate()
        # The revision of this payload is derived from exactly what it carries, never read afterwards: a change
        # landing while the payload is assembled (a provider refresh, an instance model listing) must show up as
        # a different `catalog_revision()` in the next snapshot, or the UI (which adopts this token) never
        # refetches it. The file signatures are read before the providers they describe (a later edit only
        # costs one extra refetch).
        fast_sigs = self._fast_catalog_signatures()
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
        slash_catalog = self.slash_catalog(active_room, ws_for_skills, eff_loc, force_refresh=bool(force_refresh))
        ws_list = self._discovery_cache.get_or_load(
            ("workspaces", tuple(sorted(set(extra_ws)))),
            lambda: discover_workspaces(extra_ws),
            force_refresh=bool(force_refresh),
        )
        with self._catalog_lock:  # the stored fingerprint, unless a refresh replaced the providers meanwhile
            providers_version = self._catalog_version if self._catalog_providers is providers else None
        if providers_version is None:
            providers_version = self._providers_fingerprint(providers)
        instances, instances_rev = self._instances.instance_catalog_snapshot()
        revision = _revision_token(providers_version, fast_sigs, instances_rev)
        return {
            "locale": eff_loc,
            "providers": localized_providers,
            **instances,
            "workspaces": ws_list,
            "slashCommands": slash_catalog,
            "catalogRevision": revision,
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
            raise RoomNotFoundError(t("room.not_found", effective_locale(self.log), room=room_id))
        if room and (workspace is None or normalize_workspace_path(workspace) == room["workspace_path"]):
            return room
        with self.scheduler.admission.admit() as allowed:
            if not allowed:
                raise RuntimeError(t("dispatch.app.draining", effective_locale(self.log)))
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
                raise RoomNotFoundError(t("room.not_found", effective_locale(self.log), room=room_id))
        elif rooms:
            active_rooms = [r for r in rooms if not r.get("archived")]
            room = active_rooms[0] if active_rooms else rooms[0]
        else:
            room = self.open_room(None)
            rooms = self.log.list_rooms(limit=80)

        rid = room["room_id"]
        after = max(0, int(after_seq or 0))
        events = self.log.list_events(rid, after_seq=after, limit=event_limit)
        for index, event in enumerate(events):
            if event["metadata"].get("reason_code") != "need_human":
                continue
            # Incremental polls can split the reply and its note across two responses.
            previous = events[index - 1] if index else self.log.event_before(rid, event["seq"])
            if previous is None:
                continue
            display = legacy_pause_display(previous, event)
            if display:
                event["display_content"] = display
        runs = self.log.list_runs(rid, limit=10, include_all_running=True)
        sessions = self.log.list_seat_sessions(rid)
        running_runs = [r for r in reversed(runs) if r["status"] == "running"]
        get_loc = getattr(self.log, "get_locale", None)
        stored_locale = get_loc() if callable(get_loc) else ""
        eff_loc = resolve_locale(stored=stored_locale)
        effective_policies = {cfg["handle"]: self._scopes.room_seat_policy(room, cfg, eff_loc)
                              for cfg in room.get("seat_configs") or []}
        schedules = self.scheduler.list_schedules(room_id=rid)
        panel = read_panel(self.log, rid, 0, drafts(running_runs, room["active_seats"], []))
        self._work_checks(room, effective_policies, panel["work_items"])
        return {
            **panel,
            "incremental": after > 0,
            "after_seq": after,
            "locale": stored_locale,
            "room": room,
            "rooms": rooms,
            "seat_sessions": sessions,
            "effective_seat_policies": effective_policies,
            SESSION_COMMANDS_REVISION_KEY: hashlib.sha256(repr(self._acp_commands(rid, room["seat_configs"], sessions)).encode()).hexdigest()[:16],
            "catalog_revision": self.catalog_revision(),
            "goals": self.ledger.list_goals(rid, include_all_open=True),
            "pending_interactions": self.ledger.list_pending_interactions(rid),
            "workspace_recovery_interactions": self._workspace_recovery_interactions(room, rooms),
            "workflows": self.workflows.list_workflows(rid, limit=20),
            "worktrees": self.worktrees.list_worktrees(rid, lightweight=True),
            "attachments": self.attachments.list_attachments(rid),
            "schedules": schedules,
            "events": events,
            "runs": runs,
            "active_run": running_runs[-1] if running_runs else None,
            "active_runs": running_runs,
        }

    def work_page(self, rid: str, page: int) -> Dict[str, Any]:
        """Extra pages never replace a full room snapshot or its long-poll cursor."""
        room = self.log.get_room(rid)
        if room is None:
            raise RoomNotFoundError(t("room.not_found", effective_locale(self.log), room=rid))
        panel = read_panel(self.log, rid, page, [])
        locale = effective_locale(self.log)
        policies = {c["handle"]: self._scopes.room_seat_policy(room, c, locale) for c in room["seat_configs"]}
        self._work_checks(room, policies, panel["work_items"])
        return {"room_id": rid, "work_page": page, **panel}

    def _work_checks(self, room: Dict[str, Any], effective_policies: Mapping[str, Any],
                     work: List[Dict[str, Any]]) -> None:
        rid = room["room_id"]
        if work:
            from concile.work_checks import check_eligible, check_id, check_statuses

            statuses = check_statuses(self.log, rid, work)
            for item in work:
                sid = check_id(item)
                if sid in statuses:
                    item["check_status"] = statuses[sid]
                available = (
                    sid not in statuses and self.scheduler.is_enabled() and not room["archived"]
                    and item["target"] in room["active_seats"]
                )
                policy = effective_policies.get(item["target"], {})
                item["check_eligible"] = available and check_eligible(item, policy)
                if available and check_eligible(item, policy, immediate=True):
                    item["check_now_eligible"] = True
