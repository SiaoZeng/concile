"""Provider instances, catalog discovery, seat access policy resolution, and snapshot assembly.

Every provider-specific decision comes from the provider registry (`concile.providers`): a seat resolves its
`instance` (missing -> its provider's default instance), and the instance's capabilities, labels, access-mode
picker and bound adapter answer the rest.
"""

from __future__ import annotations

import concurrent.futures
import contextlib
import hashlib
import json
import threading
import time
from pathlib import Path
from typing import Any, Dict, Iterator, List, Mapping, Optional, Tuple

from concile.catalog_service import discover_workspaces
from concile.event_log_rooms import RoomNotFoundError
from concile.i18n import resolve_locale, t
from concile.orchestrator_common import CATALOG_TTL_SECONDS, _CATALOG_PROVIDER_TIMEOUT
from concile.providers import registry
from concile.providers.drivers import (
    DEFAULT_INSTANCE_BY_ID,
    DRIVER_SPECS,
    LEGACY_ADAPTER_ATTRS,
    driver_catalog,
    resolve_instance_id,
)
from concile.providers.instances import (
    REASON_DRIVER_MISMATCH,
    REASON_MODELS_UNAVAILABLE,
    REASON_UNKNOWN_INSTANCE,
    InstanceReason,
    InstanceStore,
    default_instance_spec,
    is_builtin_default,
    public_instance,
    validate_instance,
)
from concile.providers.registry import Instance, Unavailable, create_adapter
from concile.providers.slash_modes import SESSION_COMMANDS_REVISION_KEY
from concile.redaction import normalize_workspace_path
from concile.slash_commands import build_capability_catalog
from concile.workspace_evidence import detect_git_root
from concile.log import get_logger

logger = get_logger(__name__)

# Optional adapter hooks that sign a cheap file/runtime catalog state (first one an adapter has wins).
_CATALOG_SIGNATURE_HOOKS = ("catalog_signature", "config_signature", "models_revision")
_BLOCKED_POLICY = {
    "effective_access_mode": "unavailable",
    "enforceable": False,
    "blocked": True,
    "enforcement": "none",
    "blocks_file_writes": False,
    "blocks_shell": False,
    "blocks_mcp_mutations": False,
    "reason_key": "",
}


@contextlib.contextmanager
def _rejections() -> Iterator[None]:
    """Store refusals (driver change, default or used instance) are known outcomes: `InstanceRejected`."""
    try:
        yield
    except InstanceRejected:
        raise
    except ValueError as exc:
        raise InstanceRejected(str(exc)) from exc


def _row_matches(row: Mapping[str, Any], spec: Any) -> bool:
    """Whether a stored row still describes the bound spec (then its adapter is kept)."""
    try:
        return registry.spec_from_row(row) == spec
    except ValueError:
        logger.debug("stored provider instance row is invalid; rebinding it", exc_info=True)
        return False


def _model_entries(infos: Any) -> List[Dict[str, Any]]:
    """`DriverBase.list_models` results as catalog model entries (`{"id", "displayName", ...details}`)."""
    out: List[Dict[str, Any]] = []
    for info in infos or []:
        entry = dict(info.details)
        entry["id"] = info.id
        entry.setdefault("displayName", info.label)
        out.append(entry)
    return out


def _revision(payload: Any) -> str:
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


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


class InstanceRejected(ValueError):
    """An instance change refused before any write (busy, unknown, locked default, still used by a seat)."""


class InstanceBusyError(InstanceRejected):
    """A provider instance cannot change while one of its seats runs a turn."""


class OrchestratorCatalogMixin:
    """Provider instances, catalog discovery, seat access policy resolution, and snapshot assembly."""

    # ------------------------------------------------------------------ provider instances

    def _init_provider_instances(self, injected: Mapping[str, Any], data_dir: Path) -> None:
        """Default-instance adapters (injected or built), stored instances bound to their adapters."""
        self._data_dir = data_dir
        self._instances_lock = threading.RLock()
        self._instances: Dict[str, Any] = {}
        self._instance_adapters: Dict[str, Any] = {}  # adapters this orchestrator created for other instances
        # Display state of the stored instances (catalog `providerInstances`), rebuilt with every (re)bind: the
        # public rows (with the reason code of the unavailable ones), the model listings of the non-default
        # instances (`{"models": [...]}` or `{"error": InstanceReason}`) and a revision token mixed into
        # `catalog_revision`.
        self._instance_views: List[Dict[str, Any]] = []
        self._instance_models: Dict[str, Dict[str, Any]] = {}
        self._instance_models_pending: set = set()
        self._instances_rev = ""
        for iid, attr in LEGACY_ADAPTER_ATTRS.items():
            adapter = injected.get(attr) or self._create_instance_adapter(default_instance_spec(iid))
            setattr(self, attr, adapter)
        self._instance_store = InstanceStore(self.log)
        self._instance_store.ensure_defaults()
        self.reload_provider_instances()

    def _create_instance_adapter(self, spec: Any, overlay: Optional[Mapping[str, str]] = None) -> Any:
        return create_adapter(DRIVER_SPECS[spec.driver], spec, data_dir=self._data_dir,
                              approval_bridge_enabled=self._interactive_approvals_enabled,
                              on_change=lambda: self.log._notify_change(), overlay=overlay)

    def _register_adapter_hooks(self, adapter: Any) -> None:
        # Post-settle ACP replies -> seat (P1-8); AgyAdapter forwards to its internal ACP client.
        register = getattr(adapter, "set_continuation_handler", None)  # duck-typed stand-ins may lack it
        if register is not None:
            register(self.handle_provider_continuation)

    def reload_provider_instances(self) -> None:
        """(Re)bind every stored instance; adapters of changed or removed instances are retired through the
        session pool (`OrchestratorLifecycleMixin._register_adapter_hooks` adopts, `_close_adapter` retires)."""
        defaults = {iid: getattr(self, attr) for iid, attr in LEGACY_ADAPTER_ATTRS.items()}
        rows = self._instance_store.rows()
        with self._instances_lock:
            first = not self._instances
            previous, old_adapters = dict(self._instances), dict(self._instance_adapters)
            built: Dict[str, Any] = {}
            created: Dict[str, Any] = {}
            views: List[Dict[str, Any]] = []
            for row in rows:
                iid = str(row.get("instance_id") or "")
                old = previous.get(iid)
                if (isinstance(old, Instance) and iid in old_adapters
                        and _row_matches(row, old.spec)):
                    built[iid], created[iid] = old, old_adapters[iid]
                    views.append({**public_instance(row), "available": True})
                    continue
                result, adapter = registry.bind_instance(
                    row, default_adapters=defaults, data_dir=self._data_dir,
                    approval_bridge_enabled=self._interactive_approvals_enabled,
                    on_change=lambda: self.log._notify_change(), create_adapter=create_adapter)
                built[result.instance_id if isinstance(result, Unavailable) else result.spec.instance_id] = result
                if adapter is not None:
                    created[iid] = adapter
                    self._register_adapter_hooks(adapter)
                view = {**public_instance(row), "available": isinstance(result, Instance)}
                if isinstance(result, Unavailable):
                    reason = result.explanation
                    view.update(reason_code=reason.code, reason=reason.detail)
                views.append(view)
            for iid in DEFAULT_INSTANCE_BY_ID:  # never without a default instance (rows are ensured at start)
                if iid not in built:
                    built[iid] = registry.build_instance(default_instance_spec(iid), adapter=defaults[iid])
            self._instances, self._instance_adapters = built, created
            self._instance_views = views
            # A rebound or removed instance lists its models again (`_load_instance_models`).
            for iid in [i for i in self._instance_models if built.get(i) is not previous.get(i)]:
                del self._instance_models[iid]
            self._catalog_signature_fns = self._signature_hooks(built)
            self._refresh_instances_revision()
        if first:
            for adapter in defaults.values():
                self._register_adapter_hooks(adapter)
        for iid, adapter in old_adapters.items():
            if created.get(iid) is not adapter:
                self._close_adapter(adapter)

    @staticmethod
    def _signature_hooks(built: Mapping[str, Any]) -> List[Any]:
        """(default instance id, first catalog signature hook of its adapter), in catalog order."""
        hooks = []
        for iid in registry.DEFAULT_INSTANCE_IDS:
            inst = built.get(iid)
            adapter = inst.adapter if isinstance(inst, Instance) else None
            fn = next((getattr(adapter, h) for h in _CATALOG_SIGNATURE_HOOKS if callable(getattr(adapter, h, None))), None)
            if fn is not None:
                hooks.append((iid, fn))
        return hooks

    def _all_adapters(self) -> List[Any]:
        """Default-instance adapters in construction order, then the adapters of the other instances."""
        with self._instances_lock:
            extra = list(self._instance_adapters.values())
        return [getattr(self, attr) for attr in LEGACY_ADAPTER_ATTRS.values()] + extra

    def _instance(self, name: str) -> Any:
        """The built instance `name` (alias-aware): `Instance`, or `Unavailable` for unknown/unusable ids."""
        iid = resolve_instance_id(name)
        result = self._instances.get(iid)  # replaced as a whole under `_instances_lock`: lock-free reads
        return result if result is not None else Unavailable(iid, REASON_UNKNOWN_INSTANCE, "unknown provider instance")

    @staticmethod
    def _seat_instance_id(cfg: Mapping[str, Any]) -> str:
        """Seat config `instance`, falling back to its provider (the provider's default instance)."""
        return str(cfg.get("instance") or cfg.get("provider") or "").strip().lower()

    def _seat_instance(self, cfg: Mapping[str, Any]) -> Any:
        """The instance a seat runs on; an instance of another driver than the seat's provider is unavailable.

        `provider` is a default instance id (its driver must match) or a driver without default instance.
        """
        result = self._instance(self._seat_instance_id(cfg))
        provider = str(cfg.get("provider") or "").strip().lower()
        if isinstance(result, Instance):
            default = DEFAULT_INSTANCE_BY_ID.get(provider)
            if (default.driver if default is not None else provider) != result.spec.driver:
                return Unavailable(result.spec.instance_id, REASON_DRIVER_MISMATCH,
                                   f"instance does not run provider `{provider}`", result.spec.driver)
        return result

    def _seat_caps(self, cfg: Mapping[str, Any]) -> Any:
        """Capabilities of the seat's instance (None when it is unavailable)."""
        inst = self._seat_instance(cfg)
        return inst.capabilities if isinstance(inst, Instance) else None

    def _seat_room_fork(self, cfg: Mapping[str, Any]) -> str:
        """How `/fork` carries the seat's session (`Capabilities.room_fork`; `none` when unavailable)."""
        caps = self._seat_caps(cfg)
        return caps.room_fork if caps is not None else "none"

    def _default_adapter_with(self, predicate: Any) -> Any:
        """Adapter of the first bound default instance whose capabilities satisfy `predicate`, else None."""
        inst = next(iter(self._default_instances_with(predicate)), None)
        return inst.adapter if inst is not None else None

    def _seat_has(self, cfg: Mapping[str, Any], predicate: Any) -> bool:
        """Whether the seat's instance is available and its capabilities satisfy `predicate`."""
        caps = self._seat_caps(cfg)
        return caps is not None and bool(predicate(caps))

    def _adapter_for(self, name: str) -> Any:
        """Bound adapter of the instance `name` (a provider id names its default instance), else None."""
        inst = self._instance(name)
        return inst.adapter if isinstance(inst, Instance) else None

    def _instances_with(self, predicate: Any) -> List[Any]:
        with self._instances_lock:
            items = list(self._instances.values())
        return [i for i in items if isinstance(i, Instance) and predicate(i.capabilities)]

    def _default_instances_with(self, predicate: Any) -> List[Any]:
        """Bound default instances (catalog order) whose capabilities satisfy `predicate`."""
        out = []
        for iid in registry.DEFAULT_INSTANCE_IDS:
            inst = self._instance(iid)
            if isinstance(inst, Instance) and predicate(inst.capabilities):
                out.append(inst)
        return out

    def _instance_is_busy(self, iid: str) -> bool:
        with self._run_lock:
            return any(info.get("instance") == iid for info in self._active_seats.values())

    def list_provider_instances(self) -> List[Dict[str, Any]]:
        """Stored instances in every state, as of the last (re)bind: status, reason code + English detail,
        config and env (references, and literals that are never secret-looking), and the model listing of
        non-default instances. Served by the catalog (`providerInstances`) and `instance_action`; no I/O."""
        return self._instances_snapshot()[0]

    def _instances_snapshot(self) -> Tuple[List[Dict[str, Any]], str]:
        """`list_provider_instances()` with its revision, read together (the revision is refreshed under the
        same lock whenever the views or model listings change, so the pair is always consistent)."""
        with self._instances_lock:
            views, models, rev = self._instance_views, dict(self._instance_models), self._instances_rev
        out: List[Dict[str, Any]] = []
        for view in views:
            item = dict(view)
            listing = models.get(item["instance_id"])
            if listing is not None and "error" in listing:
                item.update(models=[], models_reason_code=listing["error"].code, models_reason=listing["error"].detail)
            elif listing is not None:
                item["models"] = listing["models"]
            out.append(item)
        return out, rev

    def instance_catalog(self) -> Dict[str, Any]:
        """Catalog part of the provider instances: every instance (`providerInstances`) and the drivers' config
        schemas (`providerDrivers`, the UI renders the instance editor from them). `catalog_revision` changes with
        the instances, so snapshots stay unchanged otherwise. Starts (never waits for) the model listing of newly
        bound non-default instances; their results arrive with a later revision."""
        return self._instance_catalog_snapshot()[0]

    def _instance_catalog_snapshot(self) -> Tuple[Dict[str, Any], str]:
        """`instance_catalog()` with the instances' revision it was read at."""
        self._load_instance_models(False, missing_only=True)
        instances, rev = self._instances_snapshot()
        return {"providerInstances": instances, "providerDrivers": driver_catalog()}, rev

    def _refresh_instances_revision(self) -> None:
        """Revision of `list_provider_instances()`; it changes `catalog_revision` (call under `_instances_lock`)."""
        self._instances_rev = _revision(self._instances_snapshot()[0])

    # ------------------------------------------------------------------ model listings of non-default instances

    def _load_instance_models(self, force_refresh: bool, *, missing_only: bool) -> None:
        """Start the model listing of every bound non-default instance (one thread each, not waited for).

        Results land in `_instance_models` through `_store_instance_models` whenever they arrive (a new
        `catalog_revision` and a change notification), so a slow or failing endpoint never blocks the catalog:
        a failure becomes the instance's `models_reason_code`. `missing_only` skips instances already listed.
        """
        with self._instances_lock:
            todo = [inst for iid, inst in self._instances.items()
                    if iid not in DEFAULT_INSTANCE_BY_ID and isinstance(inst, Instance)
                    and iid not in self._instance_models_pending
                    and not (missing_only and iid in self._instance_models)]
            self._instance_models_pending.update(inst.instance_id for inst in todo)
        if not todo:
            return
        ex = concurrent.futures.ThreadPoolExecutor(max_workers=len(todo), thread_name_prefix="concile-instance-models")
        try:
            for inst in todo:
                fut = ex.submit(lambda inst=inst: _model_entries(inst.driver.list_models(inst, refresh=force_refresh)))
                fut.add_done_callback(lambda f, inst=inst: self._store_instance_models(inst, f))
        finally:
            ex.shutdown(wait=False)

    def _store_instance_models(self, inst: Any, fut: Any) -> None:
        iid = inst.instance_id
        try:
            entry: Dict[str, Any] = {"models": fut.result()}
        except Exception as exc:
            logger.debug("model listing of provider instance %r failed", iid, exc_info=True)
            entry = {"error": InstanceReason.of(REASON_MODELS_UNAVAILABLE, f"{type(exc).__name__}: {exc}")}
        with self._instances_lock:
            self._instance_models_pending.discard(iid)
            stale = self._instances.get(iid) is not inst
            if stale or self._instance_models.get(iid) == entry:
                changed = False
            else:
                self._instance_models[iid] = entry
                self._refresh_instances_revision()
                changed = True
        if self._closed:
            return
        if stale:  # rebound while listing: list the new binding (its own start was skipped as pending)
            self._load_instance_models(False, missing_only=True)
        elif changed:
            self.log._notify_change()

    def save_provider_instance(self, *, instance_id: str, driver: str, label: str = "",
                               config: Optional[Mapping[str, Any]] = None, env: Optional[List[Any]] = None,
                               enabled: bool = True) -> Dict[str, Any]:
        """Create or update an instance (validated before any write; default instances: label/enabled only)."""
        spec = validate_instance(instance_id=instance_id, driver=driver, label=label, config=config, env=env,
                                 enabled=enabled)
        if spec.instance_id in DEFAULT_INSTANCE_BY_ID and not is_builtin_default(spec):
            raise InstanceRejected(t("instance.default_locked", self._effective_locale(), instance=spec.instance_id))
        self._reject_busy_instance(spec.instance_id)
        with _rejections():
            saved = self._instance_store.save(instance_id=spec.instance_id, driver=spec.driver, label=spec.label,
                                              config=dict(spec.config), env=[e.to_json() for e in spec.env],
                                              enabled=spec.enabled)
        self.reload_provider_instances()
        return self._instance_summary(saved.instance_id)

    def set_provider_instance_enabled(self, instance_id: str, enabled: bool) -> Dict[str, Any]:
        """Toggle only `enabled`: an invalid stored row can still be disabled (its config is not rewritten)."""
        iid = resolve_instance_id(instance_id)
        self._reject_busy_instance(iid)
        if not self._instance_store.set_enabled(iid, bool(enabled)):
            raise InstanceRejected(t("instance.not_found", self._effective_locale(), instance=iid))
        self.reload_provider_instances()
        return self._instance_summary(iid)

    def delete_provider_instance(self, instance_id: str) -> bool:
        iid = str(instance_id or "").strip().lower()
        self._reject_busy_instance(iid)
        with _rejections():
            deleted = self._instance_store.delete(iid)
        if not deleted:
            raise InstanceRejected(t("instance.not_found", self._effective_locale(), instance=iid))
        self.reload_provider_instances()
        return True

    def _reject_busy_instance(self, iid: str) -> None:
        if self._instance_is_busy(iid):
            raise InstanceBusyError(t("instance.busy", self._effective_locale(), instance=iid))

    def _instance_summary(self, iid: str) -> Dict[str, Any]:
        return next((i for i in self.list_provider_instances() if i["instance_id"] == iid), {"instance_id": iid})

    # ------------------------------------------------------------------ catalog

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
        for iid, fn in self._catalog_signature_fns:
            val = self._safe_call(fn, "")
            if val and val != "0":
                sigs[iid] = str(val)
        return sigs

    def catalog_revision(self) -> str:
        """Compact revision token covering cached CLI models + live Hermes/Claude config + ACP model discovery
        + the provider instances (`list_provider_instances`), so snapshots carry instance changes as a 16-char
        token and the UI refetches the catalog only when something moved. Empty until a catalog was loaded."""
        with self._catalog_lock:
            base = self._catalog_version
        with self._instances_lock:
            instances_rev = self._instances_rev
        return _revision_token(base, self._fast_catalog_signatures(), instances_rev)

    def _load_provider_entry(self, provider: str, force_refresh: bool) -> Dict[str, Any]:
        adapter = self._adapter_for(provider)
        caps = registry.capabilities_for(provider)
        # A profile CLI without availability probe (or a failing one) is listed as available, as before 3B;
        # a disabled or broken instance never is.
        available = adapter is not None and bool(self._safe_call(getattr(adapter, "is_available", None),
                                                                 caps.seat_profiles))
        models = self._call_list_models(adapter, force_refresh)
        entry: Dict[str, Any] = {"label": registry.label_for(provider), "available": available, "models": models or []}
        if caps.seat_profiles:
            seats = self._safe_call(getattr(adapter, "list_seats", None), [])
            entry["profiles"] = [s["target"] for s in (seats or []) if isinstance(s, dict) and s.get("target")]
        entry["accessModes"] = registry.access_mode_options_for(provider)
        return entry

    def _load_providers(self, force_refresh: bool) -> Dict[str, Any]:
        """Load all provider catalogs in PARALLEL (slow CLI subprocesses no longer add up)."""
        order = registry.DEFAULT_INSTANCE_IDS
        out: Dict[str, Any] = {}
        # Model listings of the non-default instances run alongside, never waited for (`_store_instance_models`).
        self._load_instance_models(force_refresh, missing_only=False)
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
            warmers = [lambda: self._safe_call(self._get_providers, None, False)]
            for inst in self._default_instances_with(lambda caps: caps.agent_discovery):
                warmers.append(lambda inst=inst: self._discovery_cache.get_or_load(
                    ("agents", id(inst.adapter)), inst.adapter.list_agents, fallback=[], has_fallback=True))
            for inst in self._default_instances_with(lambda caps: caps.structured_interview != "never"):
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
        """Resolve configured vs. effective access policy of an instance (a provider id names its default)."""
        return self._instance_access_policy(self._instance(str(provider or "")), access_mode, locale)

    def _seat_access_policy(self, cfg: Mapping[str, Any], access_mode: str, *,
                            locale: Optional[str] = None) -> Dict[str, Any]:
        """`resolve_seat_access_policy` for the instance the seat `cfg` runs on."""
        return self._instance_access_policy(self._seat_instance(cfg), access_mode, locale)

    def _instance_access_policy(self, inst: Any, access_mode: str, locale: Optional[str]) -> Dict[str, Any]:
        mode = str(access_mode or "read-only").strip().lower()
        if isinstance(inst, Instance):
            raw = registry.access_policy(inst, mode, approval_bridge_enabled=self._interactive_approvals_enabled)
        else:
            # Fail closed: an unknown or unavailable instance runs nothing.
            raw = {"configured_access_mode": mode, **_BLOCKED_POLICY}
            if inst.code != REASON_UNKNOWN_INSTANCE:
                raw["reason"] = t("instance.unavailable", locale, instance=inst.instance_id,
                                  reason=t(inst.explanation.key, locale))
        reason_key = str(raw.get("reason_key") or "")
        raw["reason"] = t(reason_key, locale) if reason_key else str(raw.get("reason") or "")
        return raw

    def _localized_access_modes(self, provider: str, locale: str) -> List[Dict[str, Any]]:
        inst = self._instance(provider)
        options = (inst.capabilities.access_mode_options if isinstance(inst, Instance)
                   else registry.access_mode_label_keys_for(provider))
        raw_modes = [{"id": _opt(o, "id"), "label": t(_opt(o, "label_key"), locale)} for o in options]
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
            if not isinstance(inst := self._seat_instance(cfg) if cfg["enabled"] and sid else None, Instance) or not inst.capabilities.session_commands:
                continue
            adapter = inst.adapter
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
        sessions = self.log.list_seat_sessions(room["room_id"]) if discover and room else {}
        dynamic = self._acp_commands((room or {}).get("room_id", ""), seats, sessions)
        policies = {c["handle"]: self._room_seat_policy(room, c, locale) for c in seats}
        seat_insts = [(cfg, self._seat_instance(cfg)) for cfg in seats]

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
        if interview_inst is not None and (discover or probe_interview) and self._interactive_approvals_enabled:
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
                                         discover or probe_interview)
        return entries

    def _discover_parallel(self, loads: Dict[str, Any]) -> Dict[str, Any]:
        """Run the discovery `loads` (name -> (cache key, loader, force_refresh, fallback)) through the cache."""
        def _load(spec: Any) -> Any:
            key, loader, force, fallback = spec
            return self._discovery_cache.get_or_load(key, loader, force_refresh=force, fallback=fallback,
                                                     has_fallback=True)

        if len(loads) > 1:
            futs = {name: self._coord_pool.submit(_load, spec) for name, spec in loads.items()}
            return {name: fut.result() for name, fut in futs.items()}
        return {name: _load(spec) for name, spec in loads.items()}

    def _annotate_seat_capabilities(self, entries, seat_insts, locale, interview_inst, interview_supported, probed):
        """Per-seat availability that depends on live capabilities (interview, read-only, native steering)."""
        plan_on = next(entry for entry in entries if entry["name"] == "plan on")
        steer_entry = next((entry for entry in entries if entry["name"] == "steer"), None)
        if interview_inst is not None and probed and not (self._interactive_approvals_enabled and interview_supported):
            grill = next(entry for entry in entries if entry["name"] == "grill-me")
            for cfg, inst in seat_insts:
                if isinstance(inst, Instance) and inst.capabilities.structured_interview != "never":
                    grill["seat_capabilities"][cfg["handle"]].update(
                        available=False, execution_kind="unavailable",
                        reason=t("slash.interview_unavailable", locale),
                    )
        for cfg, inst in seat_insts:
            restricted = self._instance_access_policy(inst, "read-only", locale)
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
        eff_loc = self._effective_locale(locale)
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
        slash_catalog = self._slash_catalog(active_room, ws_for_skills, eff_loc, force_refresh=bool(force_refresh))
        ws_list = self._discovery_cache.get_or_load(
            ("workspaces", tuple(sorted(set(extra_ws)))),
            lambda: discover_workspaces(extra_ws),
            force_refresh=bool(force_refresh),
        )
        with self._catalog_lock:  # the stored fingerprint, unless a refresh replaced the providers meanwhile
            providers_version = self._catalog_version if self._catalog_providers is providers else None
        if providers_version is None:
            providers_version = self._providers_fingerprint(providers)
        instances, instances_rev = self._instance_catalog_snapshot()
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
            SESSION_COMMANDS_REVISION_KEY: hashlib.sha256(repr(self._acp_commands(rid, room["seat_configs"], sessions)).encode()).hexdigest()[:16],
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
