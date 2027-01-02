"""Driver registry and instance building (plan v1.1 Anhang A.1/A.3, pattern M1).

* `DRIVERS`: exactly one driver per kind (`codex`, `claude`, `pi`, `antigravity`, `hermes`, `acp`,
  `openai_http`), each a native `driver_base.DriverBase` subclass of `_NATIVE_DRIVERS` (Codex 3D, Pi 3E, ACP 3F,
  Claude / Hermes / Antigravity 3G, `openai_http` 3H, whose runtime is bound in place of an adapter).
* `create_adapter`: the one adapter factory of every adapter-backed driver (`DriverBase.bind_runtime`).
* `build_instance()` never raises (rule A.3/1): a disabled instance, an invalid stored row, an unresolvable
  secret reference, an unsupported CLI version or an internal error yields `Unavailable(code, reason)` and a log
  line. `code` is one of `instances.REASON_CODES` (the UI localizes it), `reason` an English detail for logs
  (never a secret value).
* Read-only accessors: `capabilities_for`, `label_for`, `adapter_id_for`, `instance_ids_where`,
  `access_mode_options_for`. They answer for the default instances (= the legacy provider ids of
  `seat.provider`) without touching the database, and for stored specs.
* Binding (3B): `bind_instance()` builds a stored row with its adapter (the orchestrator's injected adapter
  for a default instance, a new one per other instance) and never raises either. `access_policy`, `steer`,
  `fork_session`, `native_steering`, ... answer for a built instance through its driver and adapter.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple, Union

from concile.agy_adapter import AgyAdapter
from concile.claude_adapter import ClaudeCodeAdapter
from concile.codex_adapter import CodexAdapter
from concile.hermes_adapter import HermesAdapter
from concile.log import get_logger
from concile.providers.acp.session import AcpProviderDriver, create_acp_adapter
from concile.providers.base import Capabilities, InstanceSpec, ProbeResult, SeatRef, SeatSession, resolve_negotiable
from concile.providers.compat import CompatTable
from concile.providers.context_policy import context_profile
from concile.providers.drivers import (
    AGY_TRANSPORT_ENV,
    DEFAULT_INSTANCE_BY_ID,
    DEFAULT_INSTANCES,
    DRIVER_SPECS,
    PICKER_UNENFORCED,
    AcpDriver,
    DriverSpec,
    compaction_strategy,
    resolve_instance_id,
)
from concile.providers.env import KeychainRunner, SecretRefError, instance_env, resolve_overlay
from concile.providers.instances import (
    REASON_BIND_FAILED,
    REASON_CODES,
    REASON_DEFAULT_MODIFIED,
    REASON_DISABLED,
    REASON_INVALID_CONFIG,
    REASON_SECRET_LITERAL,
    REASON_SECRET_UNRESOLVED,
    REASON_UNSAFE_ENV,
    InstanceReason,
    SecretLiteralError,
    UnsafeEnvError,
    default_instance_spec,
    is_builtin_default,
    spec_from_row,
    validate_instance,
)
from concile.providers.codex.driver import CodexProviderDriver
from concile.providers.driver_base import DriverBase
from concile.providers.oneshot_drivers import AntigravityProviderDriver, ClaudeProviderDriver, HermesProviderDriver
from concile.providers.openai_http.config import DRIVER_KIND as OPENAI_HTTP_KIND
from concile.providers.openai_http.driver import OpenAIHttpDriver
from concile.providers.pi.driver import PiProviderDriver
from concile.providers.pi.driver import create_adapter as create_pi_adapter

logger = get_logger(__name__)

COMPACT_UNCONFIRMED = "compact.native_unconfirmed"
READ_ONLY_STREAM = "policy.read_only_stream"
_STEER_KEY = "supports_mid_turn_steering"
_INTERVIEW_KEY = "supports_structured_interview"

# Every driver kind -> its native driver class (own seat sessions on `DriverBase`). The registry calls the
# same driver methods for each, never a kind.
_NATIVE_DRIVERS: Mapping[str, Callable[[DriverSpec], DriverBase]] = {
    "codex": CodexProviderDriver,
    "claude": ClaudeProviderDriver,
    "pi": PiProviderDriver,
    "antigravity": AntigravityProviderDriver,
    "hermes": HermesProviderDriver,
    "acp": AcpProviderDriver,
    OPENAI_HTTP_KIND: OpenAIHttpDriver,
}

DRIVERS: Mapping[str, DriverBase] = {kind: _NATIVE_DRIVERS[kind](spec) for kind, spec in DRIVER_SPECS.items()}

DEFAULT_INSTANCE_IDS = tuple(d.instance_id for d in DEFAULT_INSTANCES)


@dataclass(frozen=True)
class Instance:
    """A startable instance: validated spec, driver, capabilities, child environment, bound adapter."""

    spec: InstanceSpec
    driver: DriverBase = field(compare=False, repr=False)  # the kind's native driver (`_NATIVE_DRIVERS`)
    capabilities: Capabilities = field(compare=False)
    probe: Optional[ProbeResult] = None
    env: Mapping[str, str] = field(default_factory=dict, compare=False, repr=False)  # resolved secrets inside
    adapter: Any = field(default=None, compare=False, repr=False)

    @property
    def instance_id(self) -> str:
        return self.spec.instance_id

    @property
    def compaction_strategy(self) -> str:
        return compaction_strategy(self.spec)

    def open_session(self, seat: SeatRef) -> SeatSession:
        """The native driver's `SeatSession` for `seat`."""
        return self.driver.open_session(self, seat)


@dataclass(frozen=True)
class Unavailable:
    """An instance that cannot run: a machine-readable `code` (`instances.REASON_CODES`) and an English detail."""

    instance_id: str
    code: str
    reason: str
    driver: str = ""

    def __post_init__(self) -> None:
        if self.code not in REASON_CODES:
            raise ValueError(f"unknown instance reason code {self.code!r}")

    @property
    def explanation(self) -> InstanceReason:
        """The code with its redacted, length-capped detail (catalog `reason_code` / `reason`, seat policies)."""
        return InstanceReason.of(self.code, self.reason)


BuildResult = Union[Instance, Unavailable]


def _unavailable(instance_id: Any, code: str, reason: str, driver: Any = "", *, warn: bool = True) -> Unavailable:
    iid, drv = str(instance_id or "")[:64], str(driver or "")[:64]
    if warn:
        logger.warning("Provider instance %r is unavailable (%s): %s", iid, code, reason)
    else:
        logger.info("Provider instance %r is unavailable (%s): %s", iid, code, reason)
    return Unavailable(iid, code, reason, drv)


def _validated(spec: Union[InstanceSpec, Mapping[str, Any]]) -> InstanceSpec:
    """The validated spec of an `InstanceSpec` or a raw `provider_instances` row (raises ValueError/TypeError)."""
    if isinstance(spec, InstanceSpec):
        return validate_instance(instance_id=spec.instance_id, driver=spec.driver, label=spec.label,
                                 config=dict(spec.config), env=list(spec.env), enabled=spec.enabled,
                                 created_at=spec.created_at, updated_at=spec.updated_at)
    if isinstance(spec, Mapping):
        return spec_from_row(spec)
    raise TypeError(f"expected an InstanceSpec or a provider_instances row, got {type(spec).__name__}")


def _invalid(instance_id: Any, exc: Exception, driver: Any) -> Unavailable:
    """A spec that fails validation: a secret-looking literal, an injection env name, else an invalid config."""
    code = (REASON_SECRET_LITERAL if isinstance(exc, SecretLiteralError)
            else REASON_UNSAFE_ENV if isinstance(exc, UnsafeEnvError) else REASON_INVALID_CONFIG)
    return _unavailable(instance_id, code, f"invalid instance: {exc}", driver)


def _internal_error(instance_id: Any, exc: Exception, driver: Any) -> Unavailable:
    """An unexpected failure (the caller logged it with its traceback): the driver could not bind the instance."""
    return Unavailable(str(instance_id or "")[:64], REASON_BIND_FAILED, f"internal error ({type(exc).__name__})",
                       str(driver or "")[:64])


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

    `adapter` binds the adapter object (or runtime) that sessions of this instance drive. `probe=True` runs the passive version probe (<= 4 s subprocess)
    and makes `broken` / `unsupported` CLI versions unavailable (compat.json, `<data_dir>/compat.local.json`).
    """
    instance_id: Any = getattr(spec, "instance_id", None) or (spec.get("instance_id") if isinstance(spec, Mapping) else "")
    driver_kind: Any = getattr(spec, "driver", None) or (spec.get("driver") if isinstance(spec, Mapping) else "")
    try:
        valid = _validated(spec)
    except (ValueError, TypeError) as exc:
        return _invalid(instance_id, exc, driver_kind)
    except Exception as exc:
        logger.warning("Building provider instance %r failed", str(instance_id)[:64], exc_info=True)
        return _internal_error(instance_id, exc, driver_kind)
    if not valid.enabled:
        return _unavailable(valid.instance_id, REASON_DISABLED, "instance is disabled", valid.driver, warn=False)
    try:
        driver = DRIVERS[valid.driver]
        caps = driver.bound_capabilities(valid, adapter) if adapter is not None else driver.capabilities(valid)
        family = driver.spec.credential_family(valid.config)
        env = instance_env(family, valid.env, environ=environ, keychain_runner=keychain_runner)
        result: Optional[ProbeResult] = None
        if probe:
            result = driver.probe(valid, compat_table=compat_table)
            if result.status != "ready":
                return _unavailable(valid.instance_id, REASON_BIND_FAILED, result.reason or result.status, valid.driver)
        return Instance(valid, driver, caps, result, env, adapter)
    except SecretRefError as exc:
        return _unavailable(valid.instance_id, REASON_SECRET_UNRESOLVED, f"secret reference not resolvable: {exc}",
                            valid.driver)
    except (ValueError, KeyError, TypeError) as exc:
        return _unavailable(valid.instance_id, REASON_BIND_FAILED, f"cannot build instance: {exc}", valid.driver)
    except Exception as exc:
        logger.warning("Building provider instance %r failed", str(valid.instance_id)[:64], exc_info=True)
        return _internal_error(valid.instance_id, exc, valid.driver)


def build_instances(rows: Sequence[Mapping[str, Any]], **kwargs: Any) -> Dict[str, BuildResult]:
    """`build_instance` for every stored row, keyed by instance id (adapters are bound per instance later)."""
    out: Dict[str, BuildResult] = {}
    for row in rows:
        result = build_instance(row, **kwargs)
        out[result.instance_id if isinstance(result, Unavailable) else result.spec.instance_id] = result
    return out


# --------------------------------------------------------------------------- read-only accessors (3B)


# Default specs are pure data; their capabilities only depend on the antigravity transport env as well.
_DEFAULT_SPECS: Dict[str, InstanceSpec] = {}
_DEFAULT_CAPS: Dict[Tuple[str, str], Capabilities] = {}


def _spec(instance: Union[str, InstanceSpec]) -> InstanceSpec:
    if isinstance(instance, InstanceSpec):
        return instance
    iid = resolve_instance_id(instance)
    spec = _DEFAULT_SPECS.get(iid)
    if spec is None:
        spec = _DEFAULT_SPECS[iid] = default_instance_spec(iid)  # KeyError for other ids
    return spec


def capabilities_for(instance: Union[str, InstanceSpec]) -> Capabilities:
    """Capabilities of a default instance (by id / legacy provider id / alias) or of a stored spec.

    Raises KeyError for an id that is not a default instance (stored instances: pass their spec).
    """
    if isinstance(instance, InstanceSpec):
        return DRIVERS[instance.driver].capabilities(instance)
    spec = _spec(instance)
    key = (spec.instance_id, os.environ.get(AGY_TRANSPORT_ENV, ""))
    caps = _DEFAULT_CAPS.get(key)
    if caps is None:
        caps = _DEFAULT_CAPS[key] = DRIVERS[spec.driver].capabilities(spec)
    return caps


def label_for(instance: Union[str, InstanceSpec]) -> str:
    return _spec(instance).label


def driver_for(instance: Union[str, InstanceSpec]) -> str:
    return _spec(instance).driver


def adapter_id_for(instance: Union[str, InstanceSpec]) -> str:
    """The provider id the adapter / access-policy resolver of the instance uses (`acp` -> `agy_acp`)."""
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


def access_mode_label_keys_for(instance: Union[str, InstanceSpec, None]) -> List[Dict[str, str]]:
    """Picker entries `{"id", "label_key"}` (i18n keys); an unknown id gets the unenforced fallback picker."""
    try:
        options = capabilities_for(instance).access_mode_options if instance is not None else PICKER_UNENFORCED
    except KeyError:
        options = PICKER_UNENFORCED
    return [{"id": opt.id, "label_key": opt.label_key} for opt in options]


def full_access_mode_for(instance: Union[str, InstanceSpec]) -> str:
    """The unrestricted mode of the instance's picker (`turbo` where the picker names it, else `full-access`)."""
    try:
        ids = {opt.id for opt in capabilities_for(instance).access_mode_options}
    except KeyError:
        ids = set()
    return "turbo" if "turbo" in ids else "full-access"


# --------------------------------------------------------------------------- bound instances (3B)


def create_adapter(
    spec: DriverSpec,
    inst: InstanceSpec,
    *,
    data_dir: Path,
    approval_bridge_enabled: bool,
    on_change: Callable[[], None],
    overlay: Optional[Mapping[str, str]] = None,
) -> Any:
    """A new adapter for `inst` (the orchestrator owns and closes it): the one adapter factory.

    `overlay` is the instance's resolved env overlay (`providers.env.resolve_overlay`); only drivers with
    `env_overlay` take one (validation rejects `env` entries elsewhere).
    """
    env = dict(overlay) if overlay else None
    if env and not spec.env_overlay:
        raise ValueError(f"driver `{spec.kind}` applies no per-instance env overlay")
    if spec.kind == "antigravity":
        return AgyAdapter(data_dir=data_dir)
    if spec.kind == "codex":
        return CodexAdapter(approval_bridge_enabled=approval_bridge_enabled)
    if spec.kind == "claude":
        return ClaudeCodeAdapter(approval_bridge_enabled=approval_bridge_enabled)
    if spec.kind == "hermes":
        return HermesAdapter()
    if spec.kind == PiProviderDriver.kind:
        return create_pi_adapter(inst, data_dir=data_dir, overlay=env)
    if isinstance(spec, AcpDriver):
        return create_acp_adapter(spec, inst, approval_bridge_enabled=approval_bridge_enabled, on_change=on_change, env=env)
    raise ValueError(f"no adapter for driver `{spec.kind}`")


def bind_instance(
    row: Union[InstanceSpec, Mapping[str, Any]],
    *,
    default_adapters: Mapping[str, Any],
    data_dir: Path,
    approval_bridge_enabled: bool,
    on_change: Callable[[], None],
    create_adapter: Callable[..., Any] = create_adapter,
    environ: Optional[Mapping[str, str]] = None,
    keychain_runner: Optional[KeychainRunner] = None,
) -> Tuple[BuildResult, Any]:
    """Build a stored instance with its adapter. Never raises.

    Returns `(result, created_adapter)`: a default instance binds the orchestrator's adapter from
    `default_adapters` (keyed by instance id; it must keep its built-in config and take no env overlay, so a
    hand-edited row cannot be silently ignored), every other instance gets a new adapter with its resolved
    overlay, which the caller owns (`created_adapter`, None for default instances or on failure).
    The driver builds the new runtime (`DriverBase.bind_runtime`): the adapter of `create_adapter` (default:
    this module's factory), or its own runtime (openai_http, resolving its secret references with
    `environ` / `keychain_runner`).
    """
    instance_id: Any = getattr(row, "instance_id", None) or (row.get("instance_id") if isinstance(row, Mapping) else "")
    driver_kind: Any = getattr(row, "driver", None) or (row.get("driver") if isinstance(row, Mapping) else "")
    try:
        spec = _validated(row)
    except (ValueError, TypeError) as exc:
        return _invalid(instance_id, exc, driver_kind), None
    except Exception as exc:
        logger.warning("Binding provider instance %r failed", str(instance_id)[:64], exc_info=True)
        return _internal_error(instance_id, exc, driver_kind), None
    if not spec.enabled:
        return _unavailable(spec.instance_id, REASON_DISABLED, "instance is disabled", spec.driver, warn=False), None
    if spec.instance_id in DEFAULT_INSTANCE_BY_ID and not is_builtin_default(spec):
        return _unavailable(spec.instance_id, REASON_DEFAULT_MODIFIED, "a default instance keeps its built-in "
                            "config and env; create another instance for overlays", spec.driver), None
    try:
        if spec.instance_id in DEFAULT_INSTANCE_BY_ID:
            return build_instance(spec, adapter=default_adapters[spec.instance_id], environ=environ,
                                  keychain_runner=keychain_runner), None
        overlay = resolve_overlay(spec.env, environ=environ, keychain_runner=keychain_runner)
        adapter = DRIVERS[spec.driver].bind_runtime(
            spec, create_adapter=create_adapter, data_dir=data_dir,
            approval_bridge_enabled=approval_bridge_enabled, on_change=on_change, overlay=overlay, environ=environ,
            keychain_runner=keychain_runner)
    except SecretRefError as exc:
        return _unavailable(spec.instance_id, REASON_SECRET_UNRESOLVED, f"secret reference not resolvable: {exc}",
                            spec.driver), None
    except (ValueError, KeyError, TypeError) as exc:
        return _unavailable(spec.instance_id, REASON_BIND_FAILED, f"cannot bind instance: {exc}", spec.driver), None
    except Exception as exc:
        logger.warning("Binding provider instance %r failed", str(spec.instance_id)[:64], exc_info=True)
        return _internal_error(spec.instance_id, exc, spec.driver), None
    result = build_instance(spec, adapter=adapter, environ=environ, keychain_runner=keychain_runner)
    return result, adapter


def access_policy(inst: Instance, access_mode: str, *, approval_bridge_enabled: bool) -> Dict[str, Any]:
    """Raw access policy (`resolve_*_access_policy` shape) of `access_mode` on a bound instance."""
    return inst.driver.access_policy(inst.spec, inst.adapter, access_mode, approval_bridge_enabled=approval_bridge_enabled)


def requires_stateless_sidecar(inst: Union[Instance, Unavailable]) -> bool:
    """The AGY read-only transport cannot make an isolated session fork, even on an idle seat."""
    return isinstance(inst, Instance) and inst.spec.driver == "antigravity"


def capabilities_for_access(inst: Instance, access_mode: str) -> Capabilities:
    """Capabilities of this seat's actual transport, including the protected read-only route."""
    if (inst.spec.driver == "antigravity" and inst.capabilities.transport == "acp"
            and (access_mode or "read-only").strip().lower() == "read-only"):
        return inst.driver.spec.capabilities({**dict(inst.spec.config), "transport": "stream-json"})
    return inst.capabilities


def compact_confirmed(inst: Instance, out: Mapping[str, Any]) -> bool:
    """AGY must acknowledge the native command. A text reply with the right id is insufficient."""
    if inst.spec.driver != "antigravity":
        return True
    return (out.get("compact_confirmed") is True and out.get("transport") == "agy_acp_stdio"
            and bool(out.get("thread_id")) and not out.get("incomplete"))


def _advertised_capabilities(adapter: Any) -> Optional[Mapping[str, Any]]:
    """The adapter's runtime capability map (`capabilities()`), or None when it has none or it fails."""
    fn = getattr(adapter, "capabilities", None)
    if not callable(fn):
        return None
    try:
        caps = fn()
    except Exception:
        logger.debug("adapter capabilities() failed; treating capabilities as unknown", exc_info=True)
        return None
    return caps if isinstance(caps, Mapping) else None


def requires_local_steering_target(inst: Instance) -> bool:
    """The native session is owned by a local turn and cannot be addressed from history."""
    return inst.spec.driver == "antigravity"


def native_steering(inst: Instance) -> bool:
    """The negotiated `mid_turn_steering` of a bound instance, right now."""
    caps = inst.capabilities
    if caps.mid_turn_steering in ("always", "never"):  # nothing to negotiate: no runtime capability lookup
        return caps.mid_turn_steering == "always"
    return resolve_negotiable(caps.mid_turn_steering, _advertised_capabilities(inst.adapter), _STEER_KEY)


def structured_interview_available(inst: Instance) -> bool:
    """Whether the negotiated structured-interview capability is available on the bound adapter right now."""
    if inst.capabilities.structured_interview == "never":
        return False
    probe = getattr(inst.adapter, _INTERVIEW_KEY, None)
    advertised = {_INTERVIEW_KEY: bool(probe())} if callable(probe) else None
    return resolve_negotiable(inst.capabilities.structured_interview, advertised, _INTERVIEW_KEY)


def steer(inst: Instance, text: str, *, room_id: str, seat: str, run_id: str, run_key: str, session_id: str,
          expected_turn_id: str = "") -> Dict[str, Any]:
    """Steer the instance's running turn natively (room-steer instances resolve the seat themselves)."""
    return inst.driver.steer(inst.adapter, text, room_id=room_id, seat=seat, run_id=run_id, run_key=run_key,
                             session_id=session_id, expected_turn_id=expected_turn_id)


def can_fork_session(inst: Instance) -> bool:
    """`room_fork == "immediate"` and the bound adapter can fork right now."""
    return inst.capabilities.room_fork == "immediate" and inst.driver.can_fork_session(inst.adapter)


def fork_session(inst: Instance, native_session_id: str, *, model: Optional[str] = None) -> str:
    """Fork a native session immediately; returns the new session id (raises on failure)."""
    profile = context_profile(inst.spec.config, model)
    return inst.driver.fork_session(inst.adapter, native_session_id, window_tokens=profile.window_tokens)


def schedule_instance_for(inst: Instance) -> str:
    """Instance id whose adapter lists `inst`'s native schedules (its own id unless the flavor delegates)."""
    return inst.driver.spec.schedule_instance(inst.spec.config) or inst.spec.instance_id


def turn_extras(inst: Instance, caps: Capabilities, facts: Mapping[str, Any]) -> Dict[str, Any]:
    """Driver-specific `TurnInput.extras` of a seat turn from the turn engine's provider-neutral facts."""
    return inst.driver.turn_extras(caps, facts)
