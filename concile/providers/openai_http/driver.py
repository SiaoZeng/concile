"""Registry driver of the OpenAI-compatible HTTP endpoints (`providers.registry.DRIVERS`).

Native driver (`DriverBase`, no legacy adapter): `bind_runtime` (`create_runtime`) builds the
`OpenAIHttpRuntime` that the registry binds as the instance's adapter (resolving the `api_key_ref` reference;
an unresolvable one raises `SecretRefError`, which makes the instance unavailable), `open_session` returns an
`OpenAIHttpSeatSession`, and `list_models` reads `GET <base_url>/models` through the bound runtime's cache.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional

from concile.providers.base import InstanceSpec, ModelInfo, ProbeResult, SeatRef
from concile.providers.driver_base import DriverBase
from concile.providers.env import KeychainRunner, resolve_ref
from concile.providers.openai_http.client import HttpStatusError, ProtocolError, TransportError
from concile.providers.openai_http.runtime import OpenAIHttpRuntime
from concile.providers.openai_http.session import OpenAIHttpSeatSession
from concile.redaction import redact_text

PROBE_TIMEOUT_S = 4.0


class OpenAIHttpDriver(DriverBase):
    """`ProviderDriver` over the declarative `drivers.OpenAIHttpDriverSpec`."""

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
    ) -> OpenAIHttpRuntime:
        """No legacy adapter: the instance binds its own `OpenAIHttpRuntime` (`create_runtime`)."""
        return self.create_runtime(inst, environ=environ, keychain_runner=keychain_runner)

    def create_runtime(
        self,
        inst: InstanceSpec,
        *,
        environ: Optional[Mapping[str, str]] = None,
        keychain_runner: Optional[KeychainRunner] = None,
    ) -> OpenAIHttpRuntime:
        """The runtime bound as the instance's adapter; raises `SecretRefError` for an unresolvable `api_key_ref`."""
        ref = str(inst.config.get("api_key_ref") or "")
        api_key = resolve_ref(ref, environ=environ, keychain_runner=keychain_runner) if ref else ""
        return OpenAIHttpRuntime(inst.instance_id, inst.label, inst.config, api_key=api_key)

    def probe(self, inst: InstanceSpec, *, compat_table: Any = None) -> ProbeResult:
        """Health probe: one `GET /models` bounded by `PROBE_TIMEOUT_S` (no completion, no session)."""
        config = {**dict(inst.config), "connect_timeout_s": min(PROBE_TIMEOUT_S, float(inst.config["connect_timeout_s"]))}
        probe_inst = InstanceSpec(inst.instance_id, inst.driver, inst.label, config, inst.env, inst.enabled)
        try:
            self.create_runtime(probe_inst).list_models(force_refresh=True)
        except (TransportError, HttpStatusError, ProtocolError, ValueError) as exc:  # SecretRefError is a ValueError
            return ProbeResult("unavailable", None, redact_text(f"{self.label}: {exc}")[:300])
        return ProbeResult("ready", None)

    def default_access_policy(self, inst: InstanceSpec, access_mode: str, *,
                              approval_bridge_enabled: bool) -> Dict[str, Any]:
        return OpenAIHttpRuntime.resolve_access_policy(access_mode)

    def open_session(self, inst: Any, seat: SeatRef) -> OpenAIHttpSeatSession:
        """A seat session over the runtime bound to the built instance (`registry.bind_instance`)."""
        runtime = getattr(inst, "adapter", None)
        if not isinstance(runtime, OpenAIHttpRuntime):
            raise RuntimeError(f"instance `{inst.spec.instance_id}` has no bound HTTP runtime")
        return OpenAIHttpSeatSession(inst.spec, seat, runtime, inst.capabilities)

    def list_models(self, inst: Any, *, refresh: bool = False) -> List[ModelInfo]:
        runtime = getattr(inst, "adapter", None)
        if not isinstance(runtime, OpenAIHttpRuntime):
            raise RuntimeError(f"instance `{inst.spec.instance_id}` has no bound HTTP runtime")
        return [ModelInfo(m["id"], m["label"], dict(m)) for m in runtime.list_models(force_refresh=refresh)]
