"""Provider instances: validation, default instances and persistence in `provider_instances` (plan A.1/A.2).

An instance is a configured driver with its own id, label, config and env overlay. Every driver has a
default instance whose id is the legacy provider id of `seat.provider` (`drivers.DEFAULT_INSTANCES`); they
are inserted when missing (migration 004 and `InstanceStore.ensure_defaults()` at startup) and never
overwritten. Overlay entries whose name looks like a secret must reference it (`env:` / `keychain:`) instead
of storing a literal value, and no stored literal (env value or config string) may look like a secret by its
content (`redact_text` would alter it, `SecretLiteralError`): stored instance data is therefore never redacted on
egress and round-trips through the editor verbatim. A legacy row that breaks the rule is reported unavailable
(`REASON_SECRET_LITERAL`) instead of being silently rewritten with redacted text.

Unavailable instances carry a reason code (`REASON_CODES`, rendered by the UI as `instance.reason.<code>` in
EN/DE/zh-TW) plus an English detail for logs (`InstanceReason`).

Imported by migration 004 (and therefore by `db_schema`): it must not import `db_schema`, the registry or
any adapter.
"""

from __future__ import annotations

import dataclasses
import json
from dataclasses import dataclass
import sqlite3
import time
from typing import Any, Dict, Iterator, List, Mapping, Optional, Protocol, Sequence, Tuple

from concile.log import get_logger
from concile.providers.base import EnvEntry, InstanceSpec
from concile.providers.drivers import (
    DEFAULT_INSTANCE_BY_ID,
    DEFAULT_INSTANCES,
    DRIVER_SPECS,
    INSTANCE_ALIASES,
    is_valid_instance_id,
    resolve_instance_id,
)
from concile.providers.env import ENV_NAME_RE, SECRET_NAME_RE, parse_ref
from concile.redaction import redact_nested, redact_text

logger = get_logger(__name__)

MAX_LABEL_CHARS = 60
MAX_ENV_ENTRIES = 64
MAX_ENV_VALUE_CHARS = 8192
_INTERNAL_ENV_PREFIX = "CONCILE_"
_COLUMNS = ("instance_id", "driver", "label", "config_json", "env_json", "enabled", "created_at", "updated_at")

# --------------------------------------------------------------------------- reason codes (3K)

REASON_DISABLED = "disabled"
REASON_INVALID_CONFIG = "invalid_config"
REASON_SECRET_LITERAL = "secret_literal"
REASON_DEFAULT_MODIFIED = "default_modified"
REASON_SECRET_UNRESOLVED = "secret_unresolved"
REASON_DRIVER_MISMATCH = "driver_mismatch"
REASON_UNKNOWN_INSTANCE = "unknown_instance"
REASON_BIND_FAILED = "bind_failed"
REASON_MODELS_UNAVAILABLE = "models_unavailable"
REASON_CODES = (REASON_DISABLED, REASON_INVALID_CONFIG, REASON_SECRET_LITERAL, REASON_DEFAULT_MODIFIED,
                REASON_SECRET_UNRESOLVED, REASON_DRIVER_MISMATCH, REASON_UNKNOWN_INSTANCE, REASON_BIND_FAILED,
                REASON_MODELS_UNAVAILABLE)
# Prefix of the registry's `Unavailable.reason` for an unresolvable secret reference (`registry.bind_instance`,
# `registry.build_instance`). The registry carries no code yet, so a bind-time failure that the pure row checks
# (`row_problem`) do not explain is classified by this one documented prefix; a test pins it.
REGISTRY_SECRET_UNRESOLVED_PREFIX = "secret reference not resolvable"
MAX_REASON_DETAIL_CHARS = 300


@dataclass(frozen=True)
class InstanceReason:
    """Why an instance (or its model listing) is unavailable: a stable code and an English, redacted detail."""

    code: str
    detail: str

    @property
    def key(self) -> str:
        """i18n key of the localized message (`concile/i18n.py`, `ui/src/i18n.ts`)."""
        return f"instance.reason.{self.code}"

    @classmethod
    def of(cls, code: str, detail: Any) -> "InstanceReason":
        if code not in REASON_CODES:
            raise ValueError(f"unknown instance reason code {code!r}")
        return cls(code, redact_text(str(detail or code))[:MAX_REASON_DETAIL_CHARS])


class SecretLiteralError(ValueError):
    """A literal (env value or config string) looks like a secret by its content; the message names the field only."""


def _reject_secret_literal(what: str, value: Any) -> None:
    if redact_nested(value) != value:
        raise SecretLiteralError(f"{what} looks like a secret; store it as an `env:` / `keychain:` reference")


def validate_env_entries(raw: Any) -> Tuple[EnvEntry, ...]:
    """Validate an env overlay list `[{"name", "value"} | {"name", "ref"}]`; raises ValueError (names only)."""
    if raw is None:
        return ()
    if not isinstance(raw, (list, tuple)) or len(raw) > MAX_ENV_ENTRIES:
        raise ValueError(f"env must be a list of at most {MAX_ENV_ENTRIES} entries")
    entries: List[EnvEntry] = []
    seen = set()
    for item in raw:
        if isinstance(item, EnvEntry):
            item = item.to_json()
        if not isinstance(item, Mapping) or set(item) - {"name", "value", "ref"}:
            raise ValueError("env entries are objects with `name` and either `value` or `ref`")
        name = item.get("name")
        if not isinstance(name, str) or not ENV_NAME_RE.fullmatch(name):
            raise ValueError("env entry names must match [A-Za-z_][A-Za-z0-9_]*")
        if name.upper().startswith(_INTERNAL_ENV_PREFIX):
            raise ValueError(f"env entry `{name}`: internal CONCILE_* variables cannot be set per instance")
        if name in seen:
            raise ValueError(f"env entry `{name}` is defined twice")
        seen.add(name)
        has_value, has_ref = "value" in item, "ref" in item
        if has_value == has_ref:
            raise ValueError(f"env entry `{name}` needs exactly one of `value` and `ref`")
        if has_ref:
            parse_ref(item["ref"])  # SecretRefError is a ValueError
            entries.append(EnvEntry(name=name, ref=item["ref"]))
            continue
        if SECRET_NAME_RE.search(name):
            raise ValueError(f"env entry `{name}` looks like a secret: store a `ref` (env:/keychain:), not a value")
        value = item["value"]
        if not isinstance(value, str) or len(value) > MAX_ENV_VALUE_CHARS or "\x00" in value:
            raise ValueError(f"env entry `{name}`: value must be a string of at most {MAX_ENV_VALUE_CHARS} characters")
        _reject_secret_literal(f"env entry `{name}`", value)
        entries.append(EnvEntry(name=name, value=value))
    return tuple(entries)


def _check_identity(instance_id: str, driver: str, config: Mapping[str, Any]) -> None:
    default = DEFAULT_INSTANCE_BY_ID.get(instance_id)
    if default is not None:
        if driver != default.driver:
            raise ValueError(f"instance `{instance_id}` is the default instance of driver `{default.driver}`")
        if driver == "acp" and config.get("flavor") != default.config.get("flavor"):
            raise ValueError(f"instance `{instance_id}` keeps ACP flavor `{default.config.get('flavor')}`")
        return
    if instance_id in INSTANCE_ALIASES:
        raise ValueError(f"instance id `{instance_id}` is reserved as an alias of `{INSTANCE_ALIASES[instance_id]}`")
    if not DRIVER_SPECS[driver].multi_instance:
        raise ValueError(f"driver `{driver}` supports only its default instance")


def validate_instance(
    *,
    instance_id: Any,
    driver: Any,
    label: Any = "",
    config: Any = None,
    env: Any = None,
    enabled: Any = True,
    created_at: float = 0.0,
    updated_at: float = 0.0,
) -> InstanceSpec:
    """A validated `InstanceSpec`; raises ValueError with a curated message (never an env value)."""
    if not is_valid_instance_id(instance_id):
        raise ValueError("instance_id must match [a-z0-9][a-z0-9_-]{0,47}")
    spec = DRIVER_SPECS.get(driver) if isinstance(driver, str) else None
    if spec is None:
        raise ValueError(f"unknown driver for instance `{instance_id}`")
    clean_config = spec.validate_config({} if config is None else config)
    for key in sorted(clean_config):
        _reject_secret_literal(f"config `{key}`", clean_config[key])
    _check_identity(instance_id, spec.kind, clean_config)
    default = DEFAULT_INSTANCE_BY_ID.get(instance_id)
    clean_label = redact_text(str(label or "").strip())[:MAX_LABEL_CHARS] or (default.label if default else spec.label)
    if not isinstance(enabled, (bool, int)):
        raise ValueError(f"instance `{instance_id}`: enabled must be a boolean")
    entries = validate_env_entries(env)
    if entries and not spec.env_overlay:
        raise ValueError(f"driver `{spec.kind}` applies no per-instance env overlay; remove the `env` entries")
    return InstanceSpec(
        instance_id=instance_id,
        driver=spec.kind,
        label=clean_label,
        config=clean_config,
        env=entries,
        enabled=bool(enabled),
        created_at=float(created_at),
        updated_at=float(updated_at),
    )


def spec_from_row(row: Mapping[str, Any]) -> InstanceSpec:
    """Validate a stored `provider_instances` row (manual edits included); raises ValueError."""
    try:
        config = json.loads(row.get("config_json") or "{}")
        env = json.loads(row.get("env_json") or "[]")
    except (TypeError, ValueError) as exc:
        raise ValueError(f"instance `{row.get('instance_id')}` has malformed JSON: {type(exc).__name__}") from None
    return validate_instance(
        instance_id=row.get("instance_id"), driver=row.get("driver"), label=row.get("label"), config=config, env=env,
        enabled=row.get("enabled", 1), created_at=row.get("created_at") or 0.0, updated_at=row.get("updated_at") or 0.0,
    )


def is_builtin_default(spec: InstanceSpec) -> bool:
    """Whether `spec` is a default instance with its built-in config and no env overlay."""
    default = DEFAULT_INSTANCE_BY_ID.get(spec.instance_id)
    return (default is not None and not spec.env
            and dict(spec.config) == DRIVER_SPECS[default.driver].validate_config(default.config))


def row_problem(row: Mapping[str, Any]) -> Optional[InstanceReason]:
    """Why a stored row cannot be bound, from pure checks (no I/O): None when only binding can tell.

    Same order as `registry.bind_instance`: validation (secret-looking literals first-class), enabled flag,
    built-in default config.
    """
    try:
        spec = spec_from_row(row)
    except SecretLiteralError as exc:
        return InstanceReason.of(REASON_SECRET_LITERAL, exc)
    except ValueError as exc:
        return InstanceReason.of(REASON_INVALID_CONFIG, exc)
    if not spec.enabled:
        return InstanceReason.of(REASON_DISABLED, "instance is disabled")
    if spec.instance_id in DEFAULT_INSTANCE_BY_ID and not is_builtin_default(spec):
        return InstanceReason.of(REASON_DEFAULT_MODIFIED, "a default instance keeps its built-in config and env")
    return None


def bind_failure_reason(row: Mapping[str, Any], registry_reason: str) -> InstanceReason:
    """Reason of a row the registry could not bind: the pure row checks first, then the registry's reason."""
    problem = row_problem(row)
    if problem is not None:
        return problem
    text = str(registry_reason or "")
    code = REASON_SECRET_UNRESOLVED if text.startswith(REGISTRY_SECRET_UNRESOLVED_PREFIX) else REASON_BIND_FAILED
    return InstanceReason.of(code, text)


def _shown(value: Any) -> bool:
    """A stored value may be shown (and later saved back) only when egress redaction leaves it unchanged."""
    return redact_nested(value) == value


def public_instance(row: Mapping[str, Any]) -> Dict[str, Any]:
    """Display form of a stored row (any state, invalid rows included): config and env without secret material.

    A valid row is returned verbatim (`validate_instance` refuses secret-looking literals). Of an invalid row only
    the values egress redaction would leave unchanged are kept; an env entry whose value or reference would be
    altered keeps its name with `"redacted": true`, so the editor asks for a reference instead of saving the
    redacted text back.
    """
    iid = str(row.get("instance_id") or "")
    driver = str(row.get("driver") or "")
    out: Dict[str, Any] = {"instance_id": iid, "driver": driver, "label": redact_text(str(row.get("label") or "")),
                           "enabled": bool(row.get("enabled")), "default": iid in DEFAULT_INSTANCE_BY_ID}
    try:
        spec = spec_from_row(row)
    except ValueError:
        logger.debug("provider instance %r is invalid; showing its displayable fields only", iid[:64], exc_info=True)
    else:
        out["config"] = dict(spec.config)
        out["env"] = [e.to_json() for e in spec.env]
        return out
    try:
        raw_config = json.loads(row.get("config_json") or "{}")
        raw_env = json.loads(row.get("env_json") or "[]")
    except (TypeError, ValueError):
        logger.debug("provider instance %r has malformed JSON; no config shown", iid[:64], exc_info=True)
        raw_config, raw_env = {}, []
    spec_keys = DRIVER_SPECS[driver].config_keys if driver in DRIVER_SPECS else ()
    out["config"] = ({k: v for k, v in raw_config.items() if k in spec_keys and _shown(v)}
                     if isinstance(raw_config, Mapping) else {})
    env: List[Dict[str, Any]] = []
    for item in raw_env if isinstance(raw_env, list) else []:
        name = item.get("name") if isinstance(item, Mapping) else None
        if not isinstance(name, str) or not ENV_NAME_RE.fullmatch(name):
            continue
        field_name = "ref" if "ref" in item else "value"
        value = item.get(field_name)
        env.append({"name": name, field_name: value} if isinstance(value, str) and _shown(value)
                   else {"name": name, "redacted": True})
    out["env"] = env
    return out


def default_instance_specs(now: float = 0.0) -> List[InstanceSpec]:
    return [
        validate_instance(instance_id=d.instance_id, driver=d.driver, label=d.label, config=dict(d.config),
                          created_at=now, updated_at=now)
        for d in DEFAULT_INSTANCES
    ]


def default_instance_spec(instance_id: str) -> InstanceSpec:
    """The built-in spec of a default instance (alias-aware); raises KeyError for other ids."""
    iid = resolve_instance_id(instance_id)
    default = DEFAULT_INSTANCE_BY_ID[iid]
    return validate_instance(instance_id=iid, driver=default.driver, label=default.label, config=dict(default.config))


def _row_values(spec: InstanceSpec) -> Tuple[Any, ...]:
    return (
        spec.instance_id,
        spec.driver,
        spec.label,
        json.dumps(dict(spec.config), sort_keys=True, ensure_ascii=False),
        json.dumps([e.to_json() for e in spec.env], ensure_ascii=False),
        1 if spec.enabled else 0,
        spec.created_at,
        spec.updated_at,
    )


def insert_missing_defaults(conn: sqlite3.Connection, *, now: Optional[float] = None) -> List[str]:
    """Insert every default instance that is missing; existing rows are never touched. Returns inserted ids.

    Runs inside the caller's write transaction (migration 004 or `InstanceStore.ensure_defaults`).
    """
    ts = time.time() if now is None else float(now)
    inserted: List[str] = []
    placeholders = ", ".join("?" for _ in _COLUMNS)
    for spec in default_instance_specs(ts):
        cur = conn.execute(
            f"INSERT OR IGNORE INTO provider_instances ({', '.join(_COLUMNS)}) VALUES ({placeholders})",
            _row_values(spec),
        )
        if cur.rowcount:
            inserted.append(spec.instance_id)
    if inserted:
        logger.info("Inserted default provider instances: %s", ", ".join(inserted))
    return inserted


def seat_instance(raw_instance: Any, provider: str) -> str:
    """The `instance` of a seat config: a valid stored id (aliases resolved), else the seat's provider."""
    value = str(raw_instance or "").strip().lower()
    return resolve_instance_id(value) if is_valid_instance_id(value) else provider


class _Database(Protocol):
    """What the store needs from `EventLog`: pooled read and `BEGIN IMMEDIATE` write connections."""

    def _read(self) -> Any: ...

    def _write(self) -> Any: ...


class InstanceStore:
    """CRUD over `provider_instances` through an `EventLog` (no subprocess or network I/O in a transaction)."""

    def __init__(self, log: _Database) -> None:
        self._log = log

    def rows(self) -> List[Dict[str, Any]]:
        """All stored rows as raw dicts (the registry turns invalid ones into `Unavailable`)."""
        with self._log._read() as conn:
            cur = conn.execute(f"SELECT {', '.join(_COLUMNS)} FROM provider_instances ORDER BY created_at, instance_id")
            return [dict(zip(_COLUMNS, row)) for row in cur.fetchall()]

    def get(self, instance_id: str) -> Optional[InstanceSpec]:
        """The validated instance, None when missing; raises ValueError for an invalid stored row."""
        iid = resolve_instance_id(instance_id)
        with self._log._read() as conn:
            row = conn.execute(f"SELECT {', '.join(_COLUMNS)} FROM provider_instances WHERE instance_id = ?",
                               (iid,)).fetchone()
        return None if row is None else spec_from_row(dict(zip(_COLUMNS, row)))

    def save(
        self,
        *,
        instance_id: str,
        driver: str,
        label: str = "",
        config: Optional[Mapping[str, Any]] = None,
        env: Optional[Sequence[Any]] = None,
        enabled: bool = True,
    ) -> InstanceSpec:
        """Create or update one instance. The driver of an existing instance never changes."""
        now = time.time()
        spec = validate_instance(instance_id=instance_id, driver=driver, label=label, config=config, env=env,
                                 enabled=enabled, created_at=now, updated_at=now)
        with self._log._write() as conn:
            existing = conn.execute("SELECT driver, created_at FROM provider_instances WHERE instance_id = ?",
                                    (spec.instance_id,)).fetchone()
            if existing is not None:
                if existing[0] != spec.driver:
                    raise ValueError(f"instance `{spec.instance_id}` belongs to driver `{existing[0]}`")
                spec = dataclasses.replace(spec, created_at=float(existing[1]))
            conn.execute(
                f"INSERT INTO provider_instances ({', '.join(_COLUMNS)}) VALUES ({', '.join('?' for _ in _COLUMNS)}) "
                "ON CONFLICT(instance_id) DO UPDATE SET label = excluded.label, config_json = excluded.config_json, "
                "env_json = excluded.env_json, enabled = excluded.enabled, updated_at = excluded.updated_at",
                _row_values(spec),
            )
        return spec

    def set_enabled(self, instance_id: str, enabled: bool) -> bool:
        """Toggle `enabled` only (the stored config and env stay as they are, valid or not); False when missing."""
        iid = resolve_instance_id(instance_id)
        with self._log._write() as conn:
            cur = conn.execute("UPDATE provider_instances SET enabled = ?, updated_at = ? WHERE instance_id = ?",
                               (1 if enabled else 0, time.time(), iid))
            return cur.rowcount > 0

    def delete(self, instance_id: str) -> bool:
        """Delete a non-default instance no seat references; returns False when it did not exist."""
        iid = str(instance_id or "").strip().lower()
        if iid in DEFAULT_INSTANCE_BY_ID:
            raise ValueError(f"default instance `{iid}` cannot be deleted; disable it instead")
        with self._log._write() as conn:
            for room_id, raw in conn.execute("SELECT room_id, seat_configs_json FROM rooms"):
                if any(seat.get("instance") == iid for seat in _seat_list(raw)):
                    raise ValueError(f"instance `{iid}` is used by a seat in room `{room_id}`")
            return conn.execute("DELETE FROM provider_instances WHERE instance_id = ?", (iid,)).rowcount > 0

    def ensure_defaults(self) -> List[str]:
        """Insert missing default instances (startup); never overwrites a stored one."""
        with self._log._write() as conn:
            return insert_missing_defaults(conn)


def _seat_list(raw: Any) -> Iterator[Mapping[str, Any]]:
    try:
        seats = json.loads(raw or "[]")
    except (TypeError, ValueError):
        logger.debug("room seat configs are not valid JSON; no instance reference read", exc_info=True)
        return iter(())
    return iter([s for s in seats if isinstance(s, Mapping)] if isinstance(seats, list) else [])
