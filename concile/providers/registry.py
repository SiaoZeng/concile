"""Driver registry and instance building (plan v1.1 Anhang A.1/A.3, pattern M1).

* `DRIVERS`: exactly one driver per kind (`codex`, `claude`, `pi`, `antigravity`, `hermes`, `acp`); the
  OpenAI-compatible HTTP driver is registered by task 3H.
* `build_instance()` never raises (rule A.3/1): a disabled instance, an invalid stored row, an unresolvable
  secret reference, an unsupported CLI version or an internal error yields `Unavailable(reason)` and a log line
  (reasons never contain secret values).
* Read-only accessors for the orchestrator switch (3B): `capabilities_for`, `label_for`, `adapter_id_for`,
  `instance_ids_where`, `access_mode_options_for`. They answer for the default instances (= the legacy provider
  ids of `seat.provider`) without touching the database, and for stored specs.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Union

from concile.log import get_logger
from concile.providers.base import Capabilities, InstanceSpec, ProbeResult, SeatRef
from concile.providers.compat import CompatTable
from concile.providers.drivers import DEFAULT_INSTANCES, DRIVER_SPECS, resolve_instance_id
from concile.providers.env import KeychainRunner, SecretRefError, instance_env
from concile.providers.instances import default_instance_spec, spec_from_row, validate_instance
from concile.providers.legacy_wrappers import LegacyDriver, LegacySeatSession, adapter_capabilities

logger = get_logger(__name__)

DRIVERS: Mapping[str, LegacyDriver] = {kind: LegacyDriver(spec) for kind, spec in DRIVER_SPECS.items()}

DEFAULT_INSTANCE_IDS = tuple(d.instance_id for d in DEFAULT_INSTANCES)


@dataclass(frozen=True)
class Instance:
    """A startable instance: validated spec, driver, capabilities, child environment, bound adapter."""

    spec: InstanceSpec
    driver: LegacyDriver = field(compare=False, repr=False)
    capabilities: Capabilities = field(compare=False)
    probe: Optional[ProbeResult] = None
    env: Mapping[str, str] = field(default_factory=dict, compare=False, repr=False)  # resolved secrets inside
    adapter: Any = field(default=None, compare=False, repr=False)

    @property
    def instance_id(self) -> str:
        return self.spec.instance_id

    def open_session(self, seat: SeatRef) -> LegacySeatSession:
        return self.driver.open_session(self, seat)


@dataclass(frozen=True)
class Unavailable:
    instance_id: str
    reason: str
    driver: str = ""


BuildResult = Union[Instance, Unavailable]


def _unavailable(instance_id: Any, reason: str, driver: Any = "", *, warn: bool = True) -> Unavailable:
    iid, drv = str(instance_id or "")[:64], str(driver or "")[:64]
    if warn:
        logger.warning("Provider instance %r is unavailable: %s", iid, reason)
    else:
        logger.info("Provider instance %r is unavailable: %s", iid, reason)
    return Unavailable(iid, reason, drv)


def build_instance(
    spec: Union[InstanceSpec, Mapping[str, Any]],
    *,
    adapter: Any = None,
    probe: bool = False,
    compat_table: Optional[CompatTable] = None,
    environ: Optional[Mapping[str, str]] = None,
    keychain_runner: Optional[KeychainRunner] = None,
) -> BuildResult:
    """Build one instance from a spec or a raw `provider_instances` row. Never raises.

    `adapter` binds the legacy adapter object that sessions of this instance drive (the orchestrator's,
    until 3B constructs them per instance). `probe=True` runs the passive version probe (<= 4 s subprocess)
    and makes `broken` / `unsupported` CLI versions unavailable (compat.json, `<data_dir>/compat.local.json`).
    """
    instance_id: Any = getattr(spec, "instance_id", None) or (spec.get("instance_id") if isinstance(spec, Mapping) else "")
    driver_kind: Any = getattr(spec, "driver", None) or (spec.get("driver") if isinstance(spec, Mapping) else "")
    try:
        if isinstance(spec, InstanceSpec):
            valid = validate_instance(instance_id=spec.instance_id, driver=spec.driver, label=spec.label,
                                      config=dict(spec.config), env=list(spec.env), enabled=spec.enabled,
                                      created_at=spec.created_at, updated_at=spec.updated_at)
        elif isinstance(spec, Mapping):
            valid = spec_from_row(spec)
        else:
            raise TypeError(f"expected an InstanceSpec or a provider_instances row, got {type(spec).__name__}")
        if not valid.enabled:
            return _unavailable(valid.instance_id, "instance is disabled", valid.driver, warn=False)
        driver = DRIVERS[valid.driver]
        caps = adapter_capabilities(driver.spec, valid, adapter) if adapter is not None else driver.capabilities(valid)
        family = driver.spec.credential_family(valid.config)
        env = instance_env(family, valid.env, environ=environ, keychain_runner=keychain_runner)
        result: Optional[ProbeResult] = None
        if probe:
            result = driver.probe(valid, compat_table=compat_table)
            if result.status != "ready":
                return _unavailable(valid.instance_id, result.reason or result.status, valid.driver)
        return Instance(valid, driver, caps, result, env, adapter)
    except SecretRefError as exc:
        return _unavailable(instance_id, f"secret reference not resolvable: {exc}", driver_kind)
    except (ValueError, KeyError, TypeError) as exc:
        return _unavailable(instance_id, f"invalid instance: {exc}", driver_kind)
    except Exception as exc:
        logger.warning("Building provider instance %r failed", str(instance_id)[:64], exc_info=True)
        return Unavailable(str(instance_id or "")[:64], f"internal error ({type(exc).__name__})", str(driver_kind or "")[:64])


def build_instances(rows: Sequence[Mapping[str, Any]], **kwargs: Any) -> Dict[str, BuildResult]:
    """`build_instance` for every stored row, keyed by instance id (adapters are bound per instance later)."""
    out: Dict[str, BuildResult] = {}
    for row in rows:
        result = build_instance(row, **kwargs)
        out[result.instance_id if isinstance(result, Unavailable) else result.spec.instance_id] = result
    return out


# --------------------------------------------------------------------------- read-only accessors (3B)


def _spec(instance: Union[str, InstanceSpec]) -> InstanceSpec:
    return instance if isinstance(instance, InstanceSpec) else default_instance_spec(instance)


def capabilities_for(instance: Union[str, InstanceSpec]) -> Capabilities:
    """Capabilities of a default instance (by id / legacy provider id / alias) or of a stored spec.

    Raises KeyError for an id that is not a default instance (stored instances: pass their spec).
    """
    spec = _spec(instance)
    return DRIVERS[spec.driver].capabilities(spec)


def label_for(instance: Union[str, InstanceSpec]) -> str:
    return _spec(instance).label


def driver_for(instance: Union[str, InstanceSpec]) -> str:
    return _spec(instance).driver


def adapter_id_for(instance: Union[str, InstanceSpec]) -> str:
    """The provider id the legacy adapter / access-policy resolver of the instance uses (`acp` -> `agy_acp`)."""
    spec = _spec(instance)
    return DRIVER_SPECS[spec.driver].adapter_id(spec.config, spec.instance_id)


def credential_family_for(instance: Union[str, InstanceSpec]) -> str:
    spec = _spec(instance)
    return DRIVER_SPECS[spec.driver].credential_family(spec.config)


def access_mode_options_for(instance: Union[str, InstanceSpec]) -> List[Dict[str, str]]:
    """The access-mode picker entries in the catalog's `{"id", "label"}` shape."""
    return [{"id": opt.id, "label": opt.label} for opt in capabilities_for(instance).access_mode_options]


def instance_ids_where(predicate: Callable[[Capabilities], bool]) -> frozenset:
    """Default instance ids whose capabilities satisfy `predicate` (replaces the provider-name sets)."""
    return frozenset(iid for iid in DEFAULT_INSTANCE_IDS if predicate(capabilities_for(iid)))


def is_default_instance(name: str) -> bool:
    return resolve_instance_id(name) in DEFAULT_INSTANCE_IDS
