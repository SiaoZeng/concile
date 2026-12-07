"""Provider instances: seat -> instance resolution, capabilities, adapters, access policies (plan task 4D).

Every provider-specific decision comes from the provider registry (`concile.providers`): a seat resolves its
`instance` (missing -> its provider's default instance), and the instance's capabilities, labels, access-mode
picker and bound adapter answer the rest. `InstanceService` owns the bound instances, the adapters of the
default instances (`default_adapters`, the facade's `agy`/`codex`/... attributes), the instance CRUD of the
`instance_action` dispatch, the model listings of non-default instances and the interactive approval bridge
flag. Every adapter it binds is owned by the session pool (adopted on bind, retired on change).
"""

from __future__ import annotations

import concurrent.futures
import contextlib
import hashlib
import json
import threading
from pathlib import Path
from typing import Any, Dict, Iterator, List, Mapping, Optional, Tuple

from concile.i18n import t
from concile.log import get_logger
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
from concile.providers.pool import SessionPool
from concile.providers.registry import Instance, Unavailable, create_adapter
from concile.services.ports import ContinuationSink
from concile.services.runtime import (
    InstanceBusyError,
    InstanceRejected,
    RunRegistry,
    ShutdownGate,
    effective_locale,
)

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


class InstanceService:
    """Provider instances, their adapters and the seat access policies they enforce."""

    def __init__(self, log: Any, *, runs: RunRegistry, gate: ShutdownGate, session_pool: SessionPool,
                 continuations: ContinuationSink, data_dir: Path, injected: Mapping[str, Any],
                 approvals_enabled: bool) -> None:
        self.log = log
        self._runs = runs
        self._gate = gate
        self._session_pool = session_pool
        self._continuations = continuations
        self._approvals_enabled = bool(approvals_enabled)
        self._data_dir = data_dir
        self._instances_lock = threading.RLock()
        self._instances: Dict[str, Any] = {}
        self._instance_adapters: Dict[str, Any] = {}  # adapters this service created for other instances
        # Display state of the stored instances (catalog `providerInstances`), rebuilt with every (re)bind: the
        # public rows (with the reason code of the unavailable ones), the model listings of the non-default
        # instances (`{"models": [...]}` or `{"error": InstanceReason}`) and a revision token mixed into
        # `catalog_revision`.
        self._instance_views: List[Dict[str, Any]] = []
        self._instance_models: Dict[str, Dict[str, Any]] = {}
        self._instance_models_pending: set = set()
        self._instances_rev = ""
        self._catalog_signature_fns: List[Any] = []
        # Adapters of the default instances (injected or built), by their legacy attribute name (`agy`, ...).
        self.default_adapters: Dict[str, Any] = {}
        for iid, attr in LEGACY_ADAPTER_ATTRS.items():
            self.default_adapters[attr] = injected.get(attr) or self._create_instance_adapter(default_instance_spec(iid))
        self._instance_store = InstanceStore(self.log)
        self._instance_store.ensure_defaults()
        self.reload_provider_instances()

    # ------------------------------------------------------------------ interactive approval bridge

    @property
    def approvals_enabled(self) -> bool:
        """Whether provider approval/user-input requests are bridged to the UI (else denied, fail-closed)."""
        return self._approvals_enabled

    def set_approval_bridge(self, enabled: bool) -> None:
        """Switch the approval bridge flag and every adapter's bridge mode (`set_interactive_approvals_enabled`)."""
        self._approvals_enabled = bool(enabled)
        for adapter in self.all_adapters():
            setter = getattr(adapter, "set_approval_bridge_enabled", None)
            if callable(setter):
                try:
                    setter(self._approvals_enabled)
                except Exception:
                    logger.debug("adapter approval-mode setter failed", exc_info=True)

    # ------------------------------------------------------------------ adapter ownership (session pool)

    def _register_adapter_hooks(self, adapter: Any) -> None:
        """Every instance adapter this service binds is owned by the session pool (sessions, close)."""
        self._session_pool.adopt(adapter)
        # Post-settle ACP replies -> seat (P1-8); AgyAdapter forwards to its internal ACP client.
        register = getattr(adapter, "set_continuation_handler", None)  # duck-typed stand-ins may lack it
        if register is not None:
            register(self._continuations.handle_provider_continuation)

    def _close_adapter(self, adapter: Any) -> None:
        """An adapter of a changed or removed instance: the pool closes its sessions and the adapter."""
        self._session_pool.retire(adapter)

    # ------------------------------------------------------------------ provider instances

    def _create_instance_adapter(self, spec: Any, overlay: Optional[Mapping[str, str]] = None) -> Any:
        return create_adapter(DRIVER_SPECS[spec.driver], spec, data_dir=self._data_dir,
                              approval_bridge_enabled=self._approvals_enabled,
                              on_change=lambda: self.log._notify_change(), overlay=overlay)

    def reload_provider_instances(self) -> None:
        """(Re)bind every stored instance; adapters of changed or removed instances are retired through the
        session pool (`_register_adapter_hooks` adopts, `_close_adapter` retires)."""
        defaults = {iid: self.default_adapters[attr] for iid, attr in LEGACY_ADAPTER_ATTRS.items()}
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
                    approval_bridge_enabled=self._approvals_enabled,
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

    def all_adapters(self) -> List[Any]:
        """Default-instance adapters in construction order, then the adapters of the other instances."""
        with self._instances_lock:
            extra = list(self._instance_adapters.values())
        return [self.default_adapters[attr] for attr in LEGACY_ADAPTER_ATTRS.values()] + extra

    def instance(self, name: str) -> Any:
        """The built instance `name` (alias-aware): `Instance`, or `Unavailable` for unknown/unusable ids."""
        iid = resolve_instance_id(name)
        result = self._instances.get(iid)  # replaced as a whole under `_instances_lock`: lock-free reads
        return result if result is not None else Unavailable(iid, REASON_UNKNOWN_INSTANCE, "unknown provider instance")

    @staticmethod
    def seat_instance_id(cfg: Mapping[str, Any]) -> str:
        """Seat config `instance`, falling back to its provider (the provider's default instance)."""
        return str(cfg.get("instance") or cfg.get("provider") or "").strip().lower()

    def seat_instance(self, cfg: Mapping[str, Any]) -> Any:
        """The instance a seat runs on; an instance of another driver than the seat's provider is unavailable.

        `provider` is a default instance id (its driver must match) or a driver without default instance.
        """
        result = self.instance(self.seat_instance_id(cfg))
        provider = str(cfg.get("provider") or "").strip().lower()
        if isinstance(result, Instance):
            default = DEFAULT_INSTANCE_BY_ID.get(provider)
            if (default.driver if default is not None else provider) != result.spec.driver:
                return Unavailable(result.spec.instance_id, REASON_DRIVER_MISMATCH,
                                   f"instance does not run provider `{provider}`", result.spec.driver)
        return result

    def seat_caps(self, cfg: Mapping[str, Any]) -> Any:
        """Capabilities of the seat's instance (None when it is unavailable)."""
        inst = self.seat_instance(cfg)
        return inst.capabilities if isinstance(inst, Instance) else None

    def seat_room_fork(self, cfg: Mapping[str, Any]) -> str:
        """How `/fork` carries the seat's session (`Capabilities.room_fork`; `none` when unavailable)."""
        caps = self.seat_caps(cfg)
        return caps.room_fork if caps is not None else "none"

    def default_adapter_with(self, predicate: Any) -> Any:
        """Adapter of the first bound default instance whose capabilities satisfy `predicate`, else None."""
        inst = next(iter(self.default_instances_with(predicate)), None)
        return inst.adapter if inst is not None else None

    def seat_has(self, cfg: Mapping[str, Any], predicate: Any) -> bool:
        """Whether the seat's instance is available and its capabilities satisfy `predicate`."""
        caps = self.seat_caps(cfg)
        return caps is not None and bool(predicate(caps))

    def adapter_for(self, name: str) -> Any:
        """Bound adapter of the instance `name` (a provider id names its default instance), else None."""
        inst = self.instance(name)
        return inst.adapter if isinstance(inst, Instance) else None

    def _instances_with(self, predicate: Any) -> List[Any]:
        with self._instances_lock:
            items = list(self._instances.values())
        return [i for i in items if isinstance(i, Instance) and predicate(i.capabilities)]

    def default_instances_with(self, predicate: Any) -> List[Any]:
        """Bound default instances (catalog order) whose capabilities satisfy `predicate`."""
        out = []
        for iid in registry.DEFAULT_INSTANCE_IDS:
            inst = self.instance(iid)
            if isinstance(inst, Instance) and predicate(inst.capabilities):
                out.append(inst)
        return out

    def _instance_is_busy(self, iid: str) -> bool:
        with self._runs.lock:
            return any(info.get("instance") == iid for info in self._runs.active_seats.values())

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
        return self.instance_catalog_snapshot()[0]

    def instance_catalog_snapshot(self) -> Tuple[Dict[str, Any], str]:
        """`instance_catalog()` with the instances' revision it was read at."""
        self.load_instance_models(False, missing_only=True)
        instances, rev = self._instances_snapshot()
        return {"providerInstances": instances, "providerDrivers": driver_catalog()}, rev

    def _refresh_instances_revision(self) -> None:
        """Revision of `list_provider_instances()`; it changes `catalog_revision` (call under `_instances_lock`)."""
        self._instances_rev = _revision(self._instances_snapshot()[0])

    def load_instance_models(self, force_refresh: bool, *, missing_only: bool) -> None:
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
        if self._gate.closed:
            return
        if stale:  # rebound while listing: list the new binding (its own start was skipped as pending)
            self.load_instance_models(False, missing_only=True)
        elif changed:
            self.log._notify_change()

    def save_provider_instance(self, *, instance_id: str, driver: str, label: str = "",
                               config: Optional[Mapping[str, Any]] = None, env: Optional[List[Any]] = None,
                               enabled: bool = True) -> Dict[str, Any]:
        """Create or update an instance (validated before any write; default instances: label/enabled only)."""
        spec = validate_instance(instance_id=instance_id, driver=driver, label=label, config=config, env=env,
                                 enabled=enabled)
        if spec.instance_id in DEFAULT_INSTANCE_BY_ID and not is_builtin_default(spec):
            raise InstanceRejected(t("instance.default_locked", effective_locale(self.log), instance=spec.instance_id))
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
            raise InstanceRejected(t("instance.not_found", effective_locale(self.log), instance=iid))
        self.reload_provider_instances()
        return self._instance_summary(iid)

    def delete_provider_instance(self, instance_id: str) -> bool:
        iid = str(instance_id or "").strip().lower()
        self._reject_busy_instance(iid)
        with _rejections():
            deleted = self._instance_store.delete(iid)
        if not deleted:
            raise InstanceRejected(t("instance.not_found", effective_locale(self.log), instance=iid))
        self.reload_provider_instances()
        return True

    def _reject_busy_instance(self, iid: str) -> None:
        if self._instance_is_busy(iid):
            raise InstanceBusyError(t("instance.busy", effective_locale(self.log), instance=iid))

    def _instance_summary(self, iid: str) -> Dict[str, Any]:
        return next((i for i in self.list_provider_instances() if i["instance_id"] == iid), {"instance_id": iid})

    def resolve_seat_access_policy(
        self,
        provider: str,
        access_mode: str,
        *,
        locale: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Resolve configured vs. effective access policy of an instance (a provider id names its default)."""
        return self.instance_access_policy(self.instance(str(provider or "")), access_mode, locale)

    def seat_access_policy(self, cfg: Mapping[str, Any], access_mode: str, *,
                            locale: Optional[str] = None) -> Dict[str, Any]:
        """`resolve_seat_access_policy` for the instance the seat `cfg` runs on."""
        return self.instance_access_policy(self.seat_instance(cfg), access_mode, locale)

    def instance_access_policy(self, inst: Any, access_mode: str, locale: Optional[str]) -> Dict[str, Any]:
        mode = str(access_mode or "read-only").strip().lower()
        if isinstance(inst, Instance):
            raw = registry.access_policy(inst, mode, approval_bridge_enabled=self._approvals_enabled)
        else:
            # Fail closed: an unknown or unavailable instance runs nothing.
            raw = {"configured_access_mode": mode, **_BLOCKED_POLICY}
            if inst.code != REASON_UNKNOWN_INSTANCE:
                raw["reason"] = t("instance.unavailable", locale, instance=inst.instance_id,
                                  reason=t(inst.explanation.key, locale))
        reason_key = str(raw.get("reason_key") or "")
        raw["reason"] = t(reason_key, locale) if reason_key else str(raw.get("reason") or "")
        return raw

    # ------------------------------------------------------------------ catalog part (`InstanceCatalog` port)

    def instances_revision(self) -> str:
        """Revision of `list_provider_instances()` (mixed into `catalog_revision`)."""
        with self._instances_lock:
            return self._instances_rev

    def catalog_signature_fns(self) -> List[Any]:
        """(default instance id, catalog signature hook) of the bound default instances, in catalog order."""
        return self._catalog_signature_fns  # replaced as a whole under `_instances_lock`: lock-free read
