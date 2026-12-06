"""Registry driver of the OpenAI-compatible HTTP endpoints (`providers.registry.DRIVERS`).

Native driver (no legacy adapter): `create_runtime` builds the `OpenAIHttpRuntime` that the registry binds as
the instance's adapter (resolving the `api_key_ref` reference; an unresolvable one raises `SecretRefError`, which
makes the instance unavailable), `open_session` returns an `OpenAIHttpSeatSession`, and `list_models` reads
`GET <base_url>/models` through the bound runtime's cache.
"""

from __future__ import annotations

from typing import Any, Dict, FrozenSet, List, Mapping, Optional

from concile.providers.base import Capabilities, InstanceSpec, ModelInfo, ProbeResult, SeatRef
from concile.providers.env import KeychainRunner, resolve_ref
from concile.providers.openai_http.client import HttpStatusError, ProtocolError, TransportError
from concile.providers.openai_http.runtime import OpenAIHttpRuntime
from concile.providers.openai_http.session import OpenAIHttpSeatSession
from concile.redaction import redact_text

PROBE_TIMEOUT_S = 4.0


class OpenAIHttpDriver:
    """`ProviderDriver` over the declarative `drivers.OpenAIHttpDriverSpec`."""

    def __init__(self, spec: Any) -> None:
        self.spec = spec
        self.kind: str = spec.kind
        self.label: str = spec.label
        self.multi_instance: bool = spec.multi_instance
        self.credential_env: FrozenSet[str] = spec.credential_env

    def default_config(self) -> Dict[str, Any]:
        return self.spec.default_config()

    def validate_config(self, config: Mapping[str, Any]) -> Dict[str, Any]:
        return self.spec.validate_config(config)

    def capabilities(self, inst: InstanceSpec) -> Capabilities:
        return self.spec.capabilities(inst.config)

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

    # Driver operations of the registry (task 3D mechanism): HTTP endpoints take no extras, steer or fork.

    def turn_extras(self, caps: Capabilities, facts: Mapping[str, Any]) -> Dict[str, Any]:
        return {}

    def access_policy(self, inst: InstanceSpec, adapter: Any, access_mode: str, *,
                      approval_bridge_enabled: bool) -> Dict[str, Any]:
        return OpenAIHttpRuntime.resolve_access_policy(access_mode)

    def steer(self, adapter: Any, text: str, **_turn: Any) -> Dict[str, Any]:
        raise ValueError(f"driver `{self.kind}` cannot steer a running turn")

    def can_fork_session(self, adapter: Any) -> bool:
        return False

    def fork_session(self, adapter: Any, native_session_id: str) -> str:
        raise ValueError(f"driver `{self.kind}` cannot fork a session immediately")
