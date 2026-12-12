"""Common base of every registry driver (`registry.DRIVERS`, plan v1.1 Anhang A.1/A.3).

The registry reaches a driver only through these methods, never by its kind:

* spec plumbing: `default_config`, `validate_config`, `capabilities` (the declarative `DriverSpec`);
* binding: `bind_runtime` (the object bound as `Instance.adapter`), `bound_capabilities` (capabilities with
  that object bound);
* turn engine operations: `access_policy`, `turn_extras`, `steer`, `can_fork_session`, `fork_session`;
* instances: `probe`, `open_session`, `list_models`.

Every driver kind has its native subclass in `registry._NATIVE_DRIVERS` (codex, claude, pi, antigravity, hermes,
acp, openai_http). The defaults are those over the adapter its kind gets from the adapter factory
(`registry.create_adapter`): declared capabilities (never adapter-flag overrides), the adapter's own
access-policy resolver before the driver's (`default_access_policy`), no turn extras, live steering through the
adapter's `steer_turn`, no immediate fork, the passive `--version` probe of `binary()` and the adapter's model
listing.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional

from concile.proc_utils import run_probe
from concile.providers.base import Capabilities, InstanceSpec, ModelInfo, ProbeResult, SeatRef, SeatSession
from concile.providers.compat import CompatTable, rate
from concile.providers.drivers import DriverSpec
from concile.providers.env import KeychainRunner
from concile.redaction import redact_text

PROBE_TIMEOUT_S = 4.0


class DriverBase:
    """`ProviderDriver` over a declarative `DriverSpec` (see the module docstring for the defaults)."""

    def __init__(self, spec: DriverSpec) -> None:
        self.spec = spec
        self.kind: str = spec.kind
        self.label: str = spec.label
        self.multi_instance: bool = spec.multi_instance
        self.credential_env = spec.credential_env

    # ------------------------------------------------------------------ spec

    def default_config(self) -> Dict[str, Any]:
        return self.spec.default_config()

    def validate_config(self, config: Mapping[str, Any]) -> Dict[str, Any]:
        return self.spec.validate_config(config)

    def capabilities(self, inst: InstanceSpec) -> Capabilities:
        return self.spec.capabilities(inst.config)

    # ------------------------------------------------------------------ binding

    def bind_runtime(
        self,
        inst: InstanceSpec,
        *,
        create_adapter: Callable[..., Any],
        data_dir: Path,
        approval_bridge_enabled: bool,
        on_change: Callable[[], None],
        overlay: Mapping[str, str],
        environ: Optional[Mapping[str, str]] = None,
        keychain_runner: Optional[KeychainRunner] = None,
    ) -> Any:
        """A new runtime for a stored (non-default) instance: the adapter `create_adapter` builds for it.

        `overlay` is the instance's resolved env overlay; `environ` / `keychain_runner` resolve further secret
        references of drivers that build their own runtime.
        """
        return create_adapter(self.spec, inst, data_dir=data_dir, approval_bridge_enabled=approval_bridge_enabled,
                              on_change=on_change, overlay=overlay)

    def bound_capabilities(self, inst: InstanceSpec, adapter: Any) -> Capabilities:
        """Capabilities of `inst` with `adapter` bound: a native driver declares them, adapter flags never override."""
        return self.spec.capabilities(inst.config)

    # ------------------------------------------------------------------ turn engine operations

    def access_policy(self, inst: InstanceSpec, adapter: Any, access_mode: str, *,
                      approval_bridge_enabled: bool) -> Dict[str, Any]:
        """Raw access policy of `access_mode`: the bound adapter enforces it, so its resolver answers first."""
        resolver = getattr(adapter, "resolve_access_policy", None)
        if callable(resolver):
            return dict(resolver(access_mode))
        return self.default_access_policy(inst, access_mode, approval_bridge_enabled=approval_bridge_enabled)

    def default_access_policy(self, inst: InstanceSpec, access_mode: str, *,
                              approval_bridge_enabled: bool) -> Dict[str, Any]:
        """The driver's own resolver (`resolve_*_access_policy`) when the bound adapter has none."""
        raise NotImplementedError(f"driver `{self.kind}` must resolve its access policy")

    def turn_extras(self, caps: Capabilities, facts: Mapping[str, Any]) -> Dict[str, Any]:
        """Driver-specific `TurnInput.extras` from the turn engine's provider-neutral facts (none by default)."""
        return {}

    def steer(self, adapter: Any, text: str, *, room_id: str, seat: str, run_id: str, run_key: str,
              session_id: str, expected_turn_id: str = "") -> Dict[str, Any]:
        """Native live steering of the seat's turn through the adapter (`run_key` + native session)."""
        return adapter.steer_turn(text, run_key=run_key, session_id=session_id)

    def can_fork_session(self, adapter: Any) -> bool:
        return False  # only drivers with `room_fork == "immediate"` fork a native session right away

    def fork_session(self, adapter: Any, native_session_id: str, *, window_tokens: Optional[int] = None) -> str:
        raise ValueError(f"driver `{self.kind}` cannot fork a session immediately")

    # ------------------------------------------------------------------ instances

    def binary(self, inst: InstanceSpec) -> Optional[str]:
        """Path of the instance's CLI for the passive probe (None = not found)."""
        raise NotImplementedError(f"driver `{self.kind}` must locate its CLI or override `probe`")

    def probe(self, inst: InstanceSpec, *, compat_table: Optional[CompatTable] = None) -> ProbeResult:
        """Passive probe: locate the binary and rate `--version` (at most `PROBE_TIMEOUT_S`, never a session)."""
        binary = self.binary(inst)
        if not binary:
            return ProbeResult("unavailable", None, f"`{self.kind}` CLI not found")
        key = self.spec.compat_key(inst.config)
        if not key:
            return ProbeResult("ready", None)  # custom ACP agents are not rated and may not know `--version`
        proc = run_probe([binary, "--version"], driver=self.spec.credential_family(inst.config),
                         timeout=PROBE_TIMEOUT_S)
        if proc is None:
            return ProbeResult("unavailable", None, f"`{self.kind}` CLI did not answer `--version`")
        output = proc.stdout if (proc.stdout or "").strip() else proc.stderr
        rating = rate(key, output, compat_table)
        if not rating.startable:
            return ProbeResult("unsupported_version", rating.version, redact_text(rating.reason))
        return ProbeResult("ready", rating.version, redact_text(rating.reason))

    def open_session(self, inst: Any, seat: SeatRef) -> SeatSession:
        raise NotImplementedError(f"driver `{self.kind}` must open its seat sessions")

    @staticmethod
    def bound_adapter(inst: Any) -> Any:
        """The adapter bound to a built registry `Instance` (raises when there is none)."""
        adapter = getattr(inst, "adapter", None)
        if adapter is None:
            raise RuntimeError(f"instance `{inst.spec.instance_id}` has no bound adapter")
        return adapter

    def list_models(self, inst: Any, *, refresh: bool = False) -> List[ModelInfo]:
        """The bound adapter's model listing (entries without an id are skipped)."""
        out: List[ModelInfo] = []
        for entry in self.bound_adapter(inst).list_models(force_refresh=refresh) or []:
            if isinstance(entry, Mapping) and str(entry.get("id") or "").strip():
                mid = str(entry["id"]).strip()
                out.append(ModelInfo(mid, str(entry.get("label") or entry.get("name") or mid), dict(entry)))
        return out
