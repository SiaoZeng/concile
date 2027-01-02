"""Provider contract, registry, instances, child env, failures, usage and compat (plan task 3A, Anhang A).

* Complete capabilities per driver and no drift against what the orchestrator derives today.
* Rules of A.3 that apply before 3B: `build_instance` never raises, secret references, access-mode fallback,
  env denylist through the drivers, one `TurnTerminal` per turn, cancel only after `TurnStarted`.
* Instance CRUD and validation, default instances, compat gating, module graph.
"""

from __future__ import annotations

import ast
import dataclasses
import inspect
import json
import logging
import os
import stat
import subprocess
import threading
from contextlib import closing
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

from concile import proc_utils, redaction, slash_commands
from concile.db_schema import VALID_ACCESS_MODES, VALID_PROVIDERS
from concile.event_log import EventLog
from concile.log import ROOT_LOGGER_NAME
from concile.orchestrator import ConcileOrchestrator
from concile.providers import compat, registry, timeouts
from concile.providers.acp.flavors import flavor_for_adapter_id
from concile.providers.base import (
    Capabilities,
    ContextDelivered,
    EnvEntry,
    InstanceSpec,
    RuntimeRequest,
    RuntimeRequestResolved,
    SeatRef,
    SessionBound,
    SteerUnsupported,
    SteerUpdated,
    TextSnapshot,
    ToolActivity,
    TurnInput,
    TurnStarted,
    TurnTerminal,
    UsageReport,
    resolve_negotiable,
)
from concile.providers.drivers import (
    ACP_FLAVORS,
    DEFAULT_INSTANCES,
    DRIVER_SPECS,
    credential_aliases,
    credential_table,
    resolve_agy_transport,
)
from concile.providers.env import SecretRefError, parse_ref, resolve_ref
from concile.providers.failure import MAX_FAILURE_MESSAGE, ProviderFailure, classify_failure
from concile.providers.instances import InstanceStore, default_instance_spec, validate_instance
from concile.providers.driver_base import DriverBase
from concile.providers.registry import Instance, Unavailable, build_instance
from concile.providers.usage import Usage, normalize_usage, turn_token_counts
from concile.redaction import SessionResumeError, TurnCancelledError, TurnExecutionError
from concile.slash import registry as slash_registry
from test_concile_proc_lifecycle import isolate_provider_configs

REPO = Path(__file__).resolve().parents[1]

# The provider tables task 3B deleted from `orchestrator_common` / `autopilot` (verbatim), kept here as the
# characterization the registry must reproduce.
_RO, _AE, _FULL = {"id": "read-only", "label": "Read-Only"}, {"id": "workspace-edit", "label": "Accept Edits"}, \
    {"id": "full-access", "label": "Full Access"}
_WS_WRITE = {"id": "workspace-edit", "label": "Workspace Write"}
_LEGACY_ACCESS_MODES: Dict[str, List[Dict[str, str]]] = {
    "antigravity": [_RO, _AE, {"id": "turbo", "label": "Turbo Mode"}],
    "codex": [_RO, _WS_WRITE, _FULL],
    "claude": [{"id": "read-only", "label": "Plan (Read-Only)"}, _AE, _FULL],
    "hermes": [{"id": "read-only", "label": "Read-Only (Unavailable)"},
               {"id": "workspace-edit", "label": "Workspace Edit (Unavailable)"},
               {"id": "full-access", "label": "Full Access (Yolo)"}],
    "opencode": [_RO, _AE, _FULL],
    "pi": [_RO, _WS_WRITE, _FULL],
    "acp": [_RO, _AE, _FULL],
    "hermes_acp": [_RO, _AE, _FULL],
}
_LEGACY_PROVIDER_LABELS = {
    "antigravity": "Antigravity (Gemini / Claude)", "codex": "ChatGPT / Codex", "claude": "Claude Code",
    "hermes": "Hermes Agent", "opencode": "OpenCode (ACP)", "pi": "Pi Coding Agent (RPC)", "acp": "ACP Agent",
    "hermes_acp": "Hermes (ACP)",
}
_LEGACY_ACP_PROVIDERS = ("opencode", "acp", "hermes_acp")
_LEGACY_DURABLE_GOAL_PROVIDERS = frozenset({"codex", "antigravity", "claude"})
# Default instances (antigravity on its default `acp` transport; stream-json has none, see the transport test).
_LEGACY_AUTO_COMPACT_NATIVE_PROVIDERS = frozenset({"codex", "antigravity"})
# Provider-name branches of the turn engine before 3B, now capabilities.
_LEGACY_CAPABILITY_SETS = {
    "attachments": {"codex"}, "usd_budget": {"claude"}, "room_steer": {"codex"}, "slash_payload": {"codex"},
    "structured_output": {"codex", "claude"}, "native_slash_expansion": {"antigravity"},
    "seat_profiles": {"hermes"}, "skill_discovery": {"codex"}, "agent_discovery": {"antigravity"},
    "active_context_compaction": {"antigravity"}, "live_catalog": {"hermes", "acp", "hermes_acp"},
}
_SECRET = "sk-test-0123456789abcdef0123456789"
_STEER = "supports_mid_turn_steering"
_CAP_VARIANTS = (None, {}, {_STEER: True}, {_STEER: False})


@pytest.fixture
def orch_factory(tmp_path, monkeypatch):
    """Real orchestrators with the default adapters (no provider process is started by construction)."""
    made: List[ConcileOrchestrator] = []
    logs: List[EventLog] = []

    def _make(*, bridge: bool = True, agy_transport: Optional[str] = None) -> ConcileOrchestrator:
        if agy_transport is None:
            monkeypatch.delenv("CONCILE_AGY_TRANSPORT", raising=False)
        else:
            monkeypatch.setenv("CONCILE_AGY_TRANSPORT", agy_transport)
        log = EventLog(tmp_path / f"orch{len(made)}" / "concile.db")
        orch = ConcileOrchestrator(event_log=log, interactive_approvals_enabled=bridge)
        made.append(orch)
        logs.append(log)
        return orch

    yield _make
    for orch in made:
        orch.close()
    for log in logs:
        log.close()


@pytest.fixture
def concile_caplog(caplog: pytest.LogCaptureFixture):
    """`caplog` for the `concile` logger tree, which does not propagate to the root logger."""
    root = logging.getLogger(ROOT_LOGGER_NAME)
    root.addHandler(caplog.handler)
    try:
        yield caplog
    finally:
        root.removeHandler(caplog.handler)


@pytest.fixture
def host_env(monkeypatch, tmp_path):
    isolate_provider_configs(monkeypatch, tmp_path / "home")
    for name in sorted({n for names in proc_utils.CREDENTIAL_ENV.values() for n in names}):
        monkeypatch.delenv(name, raising=False)
    for name in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GEMINI_API_KEY", "OPENROUTER_API_KEY"):
        monkeypatch.setenv(name, _SECRET)
    monkeypatch.setenv("CONCILE_DATA_DIR", "/tmp/concile-data")


# --------------------------------------------------------------------------- drivers and capabilities


def test_one_driver_per_kind_and_complete_capabilities():
    assert set(registry.DRIVERS) == {"codex", "claude", "pi", "antigravity", "hermes", "acp", "openai_http"}
    fields = {f.name for f in dataclasses.fields(Capabilities)}
    for iid in registry.DEFAULT_INSTANCE_IDS:
        caps = registry.capabilities_for(iid)
        values = dataclasses.asdict(caps)
        assert set(values) == fields and all(values[name] is not None for name in fields), iid
        assert caps.access_mode_options and caps.access_modes
        assert caps.approval_bridge_modes <= caps.access_modes
        assert "read-only" not in caps.access_modes or caps.read_only_enforced
    for flavor in ACP_FLAVORS:
        config = {"flavor": flavor, "command": "my-agent" if flavor == "generic" else "", "args": []}
        assert isinstance(DRIVER_SPECS["acp"].capabilities(DRIVER_SPECS["acp"].validate_config(config)), Capabilities)
    for transport in ("acp", "stream-json"):
        caps = DRIVER_SPECS["antigravity"].capabilities({"transport": transport})
        assert caps.transport == transport
        assert caps.mid_turn_steering == ("always" if transport == "acp" else "never")
        # Corrected value, not the legacy one (which claimed it for both transports): only `agy acp` handles
        # `/compact` as a command (empty reply, same session). On stream-json the prompt reaches the model as a
        # regular message, also with `allow_slash_commands` and the pre-3G `--print=` framing (agy 1.5.25, verified
        # with real turns), so neither native nor active-context compaction is declared there.
        acp = transport == "acp"
        assert (caps.native_compact, caps.active_context_compaction) == (acp, acp), transport


def test_every_driver_runs_on_the_one_driver_base_mechanism():
    """One native-driver mechanism (3D-3G): every kind runs on its own `DriverBase` subclass of `_NATIVE_DRIVERS`;
    no legacy (strangler) driver kinds remain."""
    assert all(isinstance(driver, DriverBase) for driver in registry.DRIVERS.values())
    native = set(registry._NATIVE_DRIVERS)
    assert all(type(registry.DRIVERS[kind]) is registry._NATIVE_DRIVERS[kind] for kind in native)
    assert set(registry.DRIVERS) - native == set()  # legacy kinds: none left after 3G


def test_default_instances_are_the_legacy_provider_ids():
    assert [d.instance_id for d in DEFAULT_INSTANCES] == list(registry.DEFAULT_INSTANCE_IDS)
    assert set(registry.DEFAULT_INSTANCE_IDS) == set(VALID_PROVIDERS)
    flavors = {d.instance_id: d.config.get("flavor") for d in DEFAULT_INSTANCES if d.driver == "acp"}
    assert flavors == {"opencode": "opencode", "acp": "agy", "hermes_acp": "hermes"}  # E-5: `acp` = agy flavor
    assert registry.capabilities_for("agy_acp") == registry.capabilities_for("acp")
    assert registry.capabilities_for("agy") == registry.capabilities_for("antigravity")
    assert registry.adapter_id_for("acp") == "agy_acp"
    for d in DEFAULT_INSTANCES:
        assert default_instance_spec(d.instance_id).config == DRIVER_SPECS[d.driver].validate_config(d.config)
    with pytest.raises(KeyError):
        registry.capabilities_for("not-a-default")


def test_resolve_negotiable_matches_the_orchestrator_checks():
    for advertised in _CAP_VARIANTS:
        assert resolve_negotiable("always", advertised, _STEER) is True
        assert resolve_negotiable("never", advertised, _STEER) is False
        assert resolve_negotiable("if_advertised", advertised, _STEER) is bool(isinstance(advertised, dict) and advertised.get(_STEER))
        # services/turns.py (opencode): no dict, no key, or a truthy key.
        expected = not isinstance(advertised, dict) or _STEER not in advertised or bool(advertised.get(_STEER))
        assert resolve_negotiable("unless_declined", advertised, _STEER) is expected
    with pytest.raises(ValueError):
        resolve_negotiable("sometimes", None, _STEER)


class _CapsAdapter:
    """Stand-in exposing only a runtime capability map, like the ACP adapters before/after `initialize`."""

    def __init__(self, caps: Any) -> None:
        self._caps = caps

    def capabilities(self) -> Any:
        if self._caps is None:
            raise RuntimeError("not connected")
        return self._caps


def _orchestrator_can_live_steer(prov: str, adapter: Any) -> bool:
    """services/turns.py (targeted follow-up -> live steer), verbatim."""
    oc_caps = (
        adapter.capabilities()
        if prov == "opencode" and adapter is not None and callable(getattr(adapter, "capabilities", None))
        else None
    )
    return prov in ("codex", "pi") or (
        prov == "opencode"
        and (not isinstance(oc_caps, dict) or _STEER not in oc_caps or bool(oc_caps.get(_STEER)))
    ) or (
        prov in ("antigravity", "acp", "hermes_acp")
        and adapter is not None
        and bool(
            getattr(adapter, _STEER, False)
            or (callable(getattr(adapter, "capabilities", None)) and (adapter.capabilities() or {}).get(_STEER))
        )
    )


def _catalog_steer_available(prov: str, caps: Any) -> bool:
    """services/catalog.py plus the `/steer` provider modes of the slash registry."""
    modes = slash_registry.get("steer").provider_modes
    if prov not in modes:
        return False
    if prov not in ("opencode", "acp", "hermes_acp", "antigravity"):
        return True
    if prov == "opencode":
        return not (isinstance(caps, dict) and _STEER in caps and not caps.get(_STEER))
    return isinstance(caps, dict) and bool(caps.get(_STEER))


@pytest.mark.parametrize("prov", sorted(VALID_PROVIDERS - {"antigravity"}))
def test_mid_turn_steering_has_no_drift(prov):
    caps = registry.capabilities_for(prov)
    for advertised in _CAP_VARIANTS:
        if advertised is None and prov == "opencode":
            continue  # capabilities() raising is caught by the catalog only (`_safe_call`), covered below
        adapter = _CapsAdapter(advertised if advertised is not None else {})
        expected = _orchestrator_can_live_steer(prov, adapter)
        assert resolve_negotiable(caps.mid_turn_steering, adapter.capabilities(), _STEER) is expected, (prov, advertised)
        assert _catalog_steer_available(prov, advertised) is resolve_negotiable(caps.mid_turn_steering, advertised, _STEER)


def test_static_tables_have_no_drift():
    for prov in VALID_PROVIDERS:
        assert registry.label_for(prov) == _LEGACY_PROVIDER_LABELS[prov]
        assert registry.access_mode_options_for(prov) == _LEGACY_ACCESS_MODES[prov]
    assert registry.instance_ids_where(lambda c: c.durable_goal) == _LEGACY_DURABLE_GOAL_PROVIDERS
    assert registry.instance_ids_where(lambda c: c.native_compact) == _LEGACY_AUTO_COMPACT_NATIVE_PROVIDERS
    assert registry.instance_ids_where(lambda c: c.session_commands) == frozenset(_LEGACY_ACP_PROVIDERS)
    for field, expected in _LEGACY_CAPABILITY_SETS.items():
        assert registry.instance_ids_where(lambda c, f=field: getattr(c, f)) == expected, field
    assert {iid: registry.capabilities_for(iid).native_goal for iid in ("codex", "claude", "antigravity", "pi")} == {
        "codex": "thread_api", "claude": "slash_prompt", "antigravity": "none", "pi": "none"}
    assert slash_commands._PROVIDER_MIN_VERSIONS == {
        "codex": "0.171.0", "antigravity": "1.5.19", "claude": "2.1.0", "hermes": "0.23.0", "opencode": "2.3.0",
        "pi": "1.6.0"}


def _params(fn: Any) -> set:
    return set(inspect.signature(fn).parameters)


@pytest.mark.parametrize("agy_transport", [None, "stream-json"])
def test_capabilities_match_what_the_orchestrator_derives_today(orch_factory, agy_transport):
    """Registry capabilities == the orchestrator's adapters, policies and provider sets, for every provider."""
    orchestrators = {bridge: orch_factory(bridge=bridge, agy_transport=agy_transport) for bridge in (True, False)}
    orch = orchestrators[True]
    agy_acp = bool(orch.agy.supports_acp_transport)
    assert agy_acp is (agy_transport is None)
    assert resolve_agy_transport({"transport": "auto"}) == ("acp" if agy_acp else "stream-json")
    for prov in sorted(VALID_PROVIDERS):
        caps = registry.capabilities_for(prov)
        adapter = orch.instances.adapter_for(prov)
        run_turn = orch.agy.run_acp_turn if prov == "antigravity" and agy_acp else adapter.run_turn
        params = _params(run_turn)
        # Access policies: every enforced (not blocked) configured mode, per approval-bridge state.
        for bridge, o in orchestrators.items():
            for mode in sorted(VALID_ACCESS_MODES):
                pol = o.instances.resolve_seat_access_policy(prov, mode)
                assert (not pol["blocked"]) is (mode in caps.enforced_access_modes(approval_bridge_enabled=bridge)), \
                    (prov, mode, bridge)
        ro = orch.instances.resolve_seat_access_policy(prov, "read-only")
        assert caps.read_only_enforced is (not ro["blocked"] and bool(ro["blocks_file_writes"])), prov
        assert caps.timeout_policy.idle_timeout is ("idle_timeout" in params), prov
        assert (caps.transport == "acp") is ((prov == "antigravity" and agy_acp) or prov in _LEGACY_ACP_PROVIDERS), prov
        assert caps.emits_turn_started is ("on_turn_started" in params), prov
        assert caps.runtime_requests is bool({"on_permission_request", "on_server_request"} & params), prov
        assert caps.usd_budget is ("max_budget_usd" in params), prov
        assert caps.attachments is ("attachment_inputs" in params), prov
        assert caps.interrupt is callable(getattr(adapter, "cancel", None)), prov
        assert (caps.structured_interview != "never") is callable(getattr(adapter, "supports_structured_interview", None))
        # `/btw` fork (services/turns.py) and `/fork` (services/slash.py).
        assert caps.fork_session is (prov == "antigravity" and agy_acp), prov
        expected_fork = ("immediate" if prov == "codex" and callable(getattr(adapter, "fork_thread", None))
                         else "on_next_turn" if prov == "claude" else "none")
        assert caps.room_fork == expected_fork, prov
        # Scheduler inventory (orchestrator.py:182-190: `hermes_acp` uses the hermes adapter).
        sched_adapter = orch.hermes if prov == "hermes_acp" else adapter
        assert caps.native_schedules is bool(callable(getattr(sched_adapter, "list_native_schedules", None))
                                             or getattr(sched_adapter, "supports_native_scheduler", False)), prov
        # Post-settle continuations: the ACP flavor of the instance, plus AgyAdapter's embedded `agy_acp` client.
        expected_post = (flavor_for_adapter_id(ACP_FLAVORS, registry.adapter_id_for(prov)).post_settle_continuation
                         if prov in _LEGACY_ACP_PROVIDERS else prov == "antigravity" and agy_acp)
        assert caps.post_settle_continuation is expected_post, prov
        assert caps.background_activity is (prov == "antigravity" and not agy_acp), prov
    # Live steering of antigravity follows its transport (services/rooms.py, catalog caps map).
    caps = registry.capabilities_for("antigravity")
    assert resolve_negotiable(caps.mid_turn_steering, orch.agy.capabilities(), _STEER) is agy_acp
    assert _orchestrator_can_live_steer("antigravity", orch.agy) is agy_acp
    assert caps.steer_via_prompt is agy_acp


def test_credential_table_moved_into_the_drivers():
    assert dict(proc_utils.CREDENTIAL_ENV) == credential_table()
    assert list(proc_utils.CREDENTIAL_ENV) == ["codex", "claude", "antigravity", "pi", "hermes", "opencode"]
    assert credential_aliases() == {"acp": "antigravity", "hermes_acp": "hermes", "agy": "antigravity",
                                    "agy_acp": "antigravity"}
    for kind, spec in DRIVER_SPECS.items():
        assert registry.DRIVERS[kind].credential_env == spec.credential_env
    assert proc_utils.CREDENTIAL_ENV["opencode"] == ACP_FLAVORS["opencode"].credential_env
    for prov in VALID_PROVIDERS:
        assert proc_utils.canonical_driver(prov) == (registry.credential_family_for(prov) or prov)


def test_timeouts_moved_out_of_redaction():
    assert redaction.ProgressDeadline is timeouts.ProgressDeadline
    assert redaction.TurnTimeoutError is timeouts.TurnTimeoutError
    from concile import agy_adapter, claude_adapter, codex_adapter

    assert claude_adapter.ProgressDeadline is agy_adapter.ProgressDeadline is timeouts.ProgressDeadline
    assert codex_adapter.TurnTimeoutError is timeouts.TurnTimeoutError


def test_module_graph_including_the_providers_package_is_acyclic():
    graph: Dict[str, set] = {}
    for path in sorted((REPO / "concile").rglob("*.py")):
        name = ".".join(path.relative_to(REPO).with_suffix("").parts).replace(".__init__", "")
        tree = ast.parse(path.read_text(encoding="utf-8"))
        graph[name] = {n.module for n in ast.walk(tree)
                       if isinstance(n, ast.ImportFrom) and n.module and n.module.startswith("concile.")}
    state: Dict[str, int] = {}

    def visit(node: str, path: List[str]) -> None:
        state[node] = 1
        for nxt in sorted(graph.get(node, ())):
            assert state.get(nxt) != 1, "import cycle: " + " -> ".join(path + [nxt])
            if nxt not in state:
                visit(nxt, path + [nxt])
        state[node] = 2

    for node in graph:
        if node not in state:
            visit(node, [node])
    # Low-level modules only reach the adapter-free leaves of the package.
    for low in ("concile.proc_utils", "concile.redaction", "concile.db_schema", "concile.slash_commands"):
        assert not {m for m in graph[low] if m.startswith("concile.providers.")} - {
            "concile.providers.drivers", "concile.providers.timeouts", "concile.providers.compat",
            "concile.providers.instances", "concile.providers.base", "concile.providers.slash_modes"}, low


# --------------------------------------------------------------------------- build_instance (rule A.3/1)


def test_build_instance_never_raises(monkeypatch, concile_caplog):
    caplog = concile_caplog
    caplog.set_level(logging.INFO, logger=ROOT_LOGGER_NAME)
    bad_inputs: List[Any] = [
        {}, {"instance_id": 5}, {"instance_id": "x", "driver": "nope"},
        {"instance_id": "codex", "driver": "codex", "label": "C", "config_json": "{broken", "env_json": "[]"},
        {"instance_id": "codex", "driver": "codex", "label": "C", "config_json": '{"unknown": 1}', "env_json": "[]"},
        {"instance_id": "Bad Id", "driver": "acp", "label": "x", "config_json": "{}", "env_json": "[]"},
        {"instance_id": "codex", "driver": "claude", "label": "x", "config_json": "{}", "env_json": "[]"},
        "not a mapping",
    ]
    for raw in bad_inputs:
        res = build_instance(raw)
        assert isinstance(res, Unavailable) and res.reason and "internal error" not in res.reason, raw
        assert res.code == "invalid_config", raw
    disabled = build_instance(dataclasses.replace(default_instance_spec("pi"), enabled=False))
    assert isinstance(disabled, Unavailable) and disabled.reason == "instance is disabled" and disabled.code == "disabled"
    # A legacy row with a secret-looking literal is reported by its own code (never redacted and re-saved).
    literal = build_instance({"instance_id": "my-oc", "driver": "acp", "label": "x", "enabled": 1,
                              "config_json": json.dumps({"flavor": "opencode"}),
                              "env_json": json.dumps([{"name": "OPENCODE_THEME", "value": "sk-" + "a" * 40}])})
    assert isinstance(literal, Unavailable) and literal.code == "secret_literal", literal
    with pytest.raises(ValueError, match="unknown instance reason code"):
        Unavailable("x", "no-such-code", "detail")

    def boom(self, inst):
        raise RuntimeError("driver bug")

    monkeypatch.setattr(type(registry.DRIVERS["codex"]), "capabilities", boom)
    res = build_instance(default_instance_spec("codex"))
    assert isinstance(res, Unavailable) and res.reason == "internal error (RuntimeError)" and res.code == "bind_failed"
    assert any("Building provider instance" in r.getMessage() and r.exc_info for r in caplog.records)


def test_default_instances_build_with_capabilities_and_env(host_env):
    for iid in registry.DEFAULT_INSTANCE_IDS:
        res = build_instance(default_instance_spec(iid))
        assert isinstance(res, Instance), res
        assert res.capabilities == registry.capabilities_for(iid)
        assert res.env["CONCILE_CHILD_SEAT"] == "1" and "CONCILE_DATA_DIR" not in res.env
        assert _SECRET not in repr(res)


def test_env_denylist_comes_from_the_drivers(host_env):
    claude = build_instance(default_instance_spec("claude"))
    assert claude.env["ANTHROPIC_API_KEY"] == _SECRET
    assert not {"OPENAI_API_KEY", "GEMINI_API_KEY", "OPENROUTER_API_KEY"} & claude.env.keys()
    agy_acp = build_instance(default_instance_spec("acp"))  # flavor agy keeps the antigravity family
    assert agy_acp.env["GEMINI_API_KEY"] == _SECRET and "OPENAI_API_KEY" not in agy_acp.env
    opencode = build_instance(default_instance_spec("opencode"))
    assert {"OPENAI_API_KEY", "ANTHROPIC_API_KEY", "OPENROUTER_API_KEY"} <= opencode.env.keys()
    generic = build_instance(validate_instance(instance_id="my-agent", driver="acp",
                                               config={"flavor": "generic", "command": "my-agent"}))
    assert not {n for names in proc_utils.CREDENTIAL_ENV.values() for n in names} & generic.env.keys()


def test_secret_references_resolve_or_make_the_instance_unavailable(host_env, monkeypatch, concile_caplog):
    caplog = concile_caplog
    caplog.set_level(logging.DEBUG, logger=ROOT_LOGGER_NAME)
    monkeypatch.setenv("MY_OPENROUTER", _SECRET)
    spec = validate_instance(instance_id="oc2", driver="acp", config={"flavor": "opencode"},
                             env=[{"name": "OPENROUTER_API_KEY", "ref": "env:MY_OPENROUTER"},
                                  {"name": "OPENCODE_THEME", "value": "dark"}])
    ok = build_instance(spec)
    assert isinstance(ok, Instance) and ok.env["OPENROUTER_API_KEY"] == _SECRET and ok.env["OPENCODE_THEME"] == "dark"
    assert _SECRET not in repr(ok) and _SECRET not in repr(spec)

    monkeypatch.delenv("MY_OPENROUTER")
    missing = build_instance(spec)
    assert isinstance(missing, Unavailable) and "MY_OPENROUTER" in missing.reason
    assert missing.code == "secret_unresolved"

    calls: List[List[str]] = []

    def keychain(argv, timeout):
        calls.append(list(argv))
        assert timeout == 5.0
        if argv[3] == "svc" and argv[5] == "acct":
            return subprocess.CompletedProcess(argv, 0, stdout=_SECRET + "\n", stderr="")
        return subprocess.CompletedProcess(argv, 44, stdout="", stderr="not found")

    kc = validate_instance(instance_id="oc3", driver="acp", config={"flavor": "opencode"},
                           env=[{"name": "OPENROUTER_API_KEY", "ref": "keychain:svc:acct"}])
    res = build_instance(kc, keychain_runner=keychain)
    assert isinstance(res, Instance) and res.env["OPENROUTER_API_KEY"] == _SECRET
    assert calls[0] == ["/usr/bin/security", "find-generic-password", "-s", "svc", "-a", "acct", "-w"]
    kc_bad = dataclasses.replace(kc, env=(EnvEntry("OPENROUTER_API_KEY", ref="keychain:svc:other"),))
    res = build_instance(kc_bad, keychain_runner=keychain)
    assert isinstance(res, Unavailable) and "keychain:svc:other" in res.reason

    def slow(argv, timeout):
        raise subprocess.TimeoutExpired(argv, timeout)

    assert "timed out" in build_instance(kc, keychain_runner=slow).reason
    assert all(_SECRET not in r.getMessage() for r in caplog.records)


def test_secret_refs_are_validated():
    assert parse_ref("env:OPENAI_API_KEY") == ("env", ("OPENAI_API_KEY",))
    assert parse_ref("keychain:my svc:me@host") == ("keychain", ("my svc", "me@host"))
    for bad in ("env:", "env:1X", "env:X\n", "keychain:svc", "keychain::acct", "vault:x", "keychain:a:b\n", 7):
        with pytest.raises(SecretRefError):
            parse_ref(bad)
    with pytest.raises(SecretRefError, match="not set"):
        resolve_ref("env:CONCILE_TEST_UNSET_VAR", environ={})


def test_access_mode_fallback_is_read_only():
    claude = registry.capabilities_for("claude")
    assert claude.access_mode_or_read_only("workspace-edit", approval_bridge_enabled=True) == "workspace-edit"
    assert claude.access_mode_or_read_only("workspace-edit", approval_bridge_enabled=False) == "read-only"
    agy = registry.capabilities_for("antigravity")
    assert agy.access_mode_or_read_only("full-access", approval_bridge_enabled=False) == "full-access"
    assert agy.access_mode_or_read_only("workspace-edit", approval_bridge_enabled=True) == "read-only"
    for iid in registry.DEFAULT_INSTANCE_IDS:
        caps = registry.capabilities_for(iid)
        assert caps.access_mode_or_read_only("danger-everything", approval_bridge_enabled=True) == "read-only"
        assert caps.access_mode_or_read_only("", approval_bridge_enabled=True) == "read-only"


# --------------------------------------------------------------------------- instances (validation, CRUD)


def test_instance_validation_rules():
    for bad_id in ("Bad", "codex\n", "-x", "a" * 49, 7):
        with pytest.raises(ValueError, match="instance_id"):
            validate_instance(instance_id=bad_id, driver="acp")
    with pytest.raises(ValueError, match="unknown driver"):
        validate_instance(instance_id="x", driver="no_such_driver")
    with pytest.raises(ValueError, match="only its default instance"):
        validate_instance(instance_id="codex2", driver="codex")
    with pytest.raises(ValueError, match="default instance of driver"):
        validate_instance(instance_id="codex", driver="acp", config={"flavor": "opencode"})
    with pytest.raises(ValueError, match="keeps ACP flavor"):
        validate_instance(instance_id="acp", driver="acp", config={"flavor": "opencode"})
    with pytest.raises(ValueError, match="reserved as an alias"):
        validate_instance(instance_id="agy_acp", driver="acp", config={"flavor": "agy"})
    with pytest.raises(ValueError, match="generic flavor needs a command"):
        validate_instance(instance_id="custom", driver="acp", config={"flavor": "generic"})
    with pytest.raises(ValueError, match="transport"):
        validate_instance(instance_id="antigravity", driver="antigravity", config={"transport": "grpc"})
    with pytest.raises(ValueError, match="looks like a secret"):
        validate_instance(instance_id="oc", driver="acp", config={"flavor": "opencode"},
                          env=[{"name": "MY_API_KEY", "value": _SECRET}])
    for name in ("GH_TOKEN", "db_password", "CLIENT_SECRET", "Passwd", "AWS_CREDENTIALS"):
        with pytest.raises(ValueError, match="looks like a secret") as exc:
            validate_instance(instance_id="oc", driver="acp", config={"flavor": "opencode"},
                              env=[{"name": name, "value": "literal"}])
        assert "literal" not in str(exc.value)
    for env in ([{"name": "X", "value": "a"}, {"name": "X", "value": "b"}], [{"name": "CONCILE_DATA_DIR", "value": "x"}],
                [{"name": "X", "value": "a", "ref": "env:Y"}], [{"name": "X-Y", "value": "a"}], "nope"):
        with pytest.raises(ValueError):
            validate_instance(instance_id="oc", driver="acp", config={"flavor": "opencode"}, env=env)
    spec = validate_instance(instance_id="my-oc", driver="acp", label="  " + _SECRET + "  ",
                             config={"flavor": "opencode", "command": "/opt/oc", "args": ["acp"]})
    assert _SECRET not in spec.label and len(spec.label) <= 60
    assert spec.config == {"flavor": "opencode", "command": "/opt/oc", "args": ["acp"]}


def test_instance_store_crud(tmp_path):
    with closing(EventLog(tmp_path / "concile.db")) as log:
        store = InstanceStore(log)
        assert sorted(r["instance_id"] for r in store.rows()) == sorted(VALID_PROVIDERS)
        assert store.get("agy_acp") == store.get("acp") and store.get("acp").config["flavor"] == "agy"
        created = store.save(instance_id="my-oc", driver="acp", label="My OpenCode", config={"flavor": "opencode"},
                             env=[{"name": "OPENROUTER_API_KEY", "ref": "env:MY_OR"}])
        assert store.get("my-oc") == created
        updated = store.save(instance_id="my-oc", driver="acp", label="Renamed", config={"flavor": "opencode"},
                             enabled=False)
        assert updated.created_at == created.created_at and updated.label == "Renamed" and not updated.enabled
        assert store.get("my-oc").env == ()
        with log._write() as conn:  # a row of another driver under a free id (e.g. written by a newer version)
            conn.execute("INSERT INTO provider_instances VALUES ('other', 'codex', 'x', '{}', '[]', 1, 1, 1)")
        with pytest.raises(ValueError, match="belongs to driver"):
            store.save(instance_id="other", driver="acp", config={"flavor": "opencode"})
        edited = store.save(instance_id="codex", driver="codex", label="Work Codex", enabled=False)
        assert store.get("codex") == edited
        assert store.ensure_defaults() == []
        assert store.get("codex").label == "Work Codex"  # never overwritten
        with pytest.raises(ValueError, match="cannot be deleted"):
            store.delete("codex")
        room = log.create_room(title="R", seat_configs=[{"handle": "oc", "provider": "opencode", "instance": "my-oc"}])
        with pytest.raises(ValueError, match="used by a seat"):
            store.delete("my-oc")
        log.ensure_room(room_id=room["room_id"], seat_configs=[{"handle": "oc", "provider": "opencode"}])
        assert store.delete("my-oc") is True and store.delete("my-oc") is False
        built = registry.build_instances(store.rows())
        assert set(built) == set(VALID_PROVIDERS) | {"other"}
        assert isinstance(built["other"], Unavailable) and "only its default instance" in built["other"].reason
        assert built["other"].code == "invalid_config"
        assert isinstance(built["codex"], Unavailable) and built["codex"].reason == "instance is disabled"


# --------------------------------------------------------------------------- compat gating


def _fake_cli(tmp_path: Path, name: str, version_line: str) -> Path:
    path = tmp_path / "bin" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"#!/bin/sh\necho '{version_line}'\n", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


@pytest.mark.parametrize(("key", "output", "version"), [
    ("antigravity", "1.6.1", "1.6.1"),
    ("codex", "codex-cli 0.177.3", "0.177.3"),
    ("claude", "2.1.330 (Claude Code)", "2.1.330"),
    ("pi", "1.10.0", "1.10.0"),
    ("opencode", "opencode v2.5.1", "2.5.1"),
    ("opencode", "2.3.0", "2.3.0"),
    ("opencode", "v2.3.0", "2.3.0"),
    ("hermes", "Hermes Agent v1.0.0+458.gc2d01ea (2026.9.24) · upstream c2d01eaf", "1.0.0"),
])
def test_compat_cli_version_output(key, output, version):
    rating = compat.rate(key, output)
    assert rating.status == "supported" and rating.version == version


def test_compat_opencode_prefixed_version_enforces_minimum(tmp_path, monkeypatch):
    cli = _fake_cli(tmp_path, "opencode", "opencode v2.2.9")
    monkeypatch.setenv("CONCILE_OPENCODE_BIN", str(cli))
    spec = default_instance_spec("opencode")
    old = build_instance(spec, probe=True)
    assert isinstance(old, Unavailable) and "unsupported" in old.reason and "2.3.0" in old.reason
    _fake_cli(tmp_path, "opencode", "opencode v2.3.0")
    current = build_instance(spec, probe=True)
    assert isinstance(current, Instance) and current.probe.version == "2.3.0"
    assert compat.rate("opencode", "other v2.5.1").status == "unknown"


def test_compat_rating_and_min_versions():
    assert compat.bundled_min_versions() == slash_commands._PROVIDER_MIN_VERSIONS
    assert compat.rate("codex", "codex-cli 0.171.0").status == "supported"
    assert compat.rate("hermes", "0.23.0+14676.gd8601da").status == "supported"
    low = compat.rate("codex", "codex-cli 0.150.0")
    assert low.status == "unsupported" and not low.startable and "0.171.0" in low.reason
    assert compat.rate("pi", "no version here").status == "unknown" and compat.rate("pi", "x").startable
    assert compat.rate("", "1.0.0").status == "unknown"


def test_compat_gating_makes_old_or_broken_versions_unavailable(tmp_path, monkeypatch, concile_caplog):
    caplog = concile_caplog
    cli = _fake_cli(tmp_path, "codex", "codex-cli 0.150.0")
    monkeypatch.setenv("CONCILE_CODEX_BIN", str(cli))
    spec = default_instance_spec("codex")
    res = build_instance(spec, probe=True)
    assert isinstance(res, Unavailable) and "unsupported" in res.reason and res.code == "bind_failed"
    _fake_cli(tmp_path, "codex", "codex-cli 0.172.0")
    res = build_instance(spec, probe=True)
    assert isinstance(res, Instance) and res.probe.status == "ready" and res.probe.version == "0.172.0"
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    (data_dir / compat.LOCAL_FILE_NAME).write_text(json.dumps({"codex": {
        "pattern": "codex-cli (\\d+\\.\\d+\\.\\d+)", "ranges": [{"gte": "0.172.0", "lt": "0.173.0", "status": "broken"}]}}))
    res = build_instance(spec, probe=True, compat_table=compat.load_compat(data_dir))
    assert isinstance(res, Unavailable) and "broken" in res.reason
    (data_dir / compat.LOCAL_FILE_NAME).write_text("{not json")
    caplog.set_level(logging.WARNING, logger=ROOT_LOGGER_NAME)
    assert compat.load_compat(data_dir) == compat.load_compat(None)
    assert any("Compat override" in r.getMessage() for r in caplog.records)
    monkeypatch.setenv("CONCILE_CODEX_BIN", str(tmp_path / "missing"))
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setattr("concile.providers.codex.driver.find_codex_bin", lambda: None)
    res = build_instance(spec, probe=True)
    assert isinstance(res, Unavailable) and "not found" in res.reason


# --------------------------------------------------------------------------- failures and usage


def test_failure_classification():
    assert classify_failure(TurnExecutionError("HTTP 429 Too Many Requests", exit_code=1)) == ProviderFailure(
        "usage_limit", "HTTP 429 Too Many Requests", code="1", retryable=True)
    assert classify_failure(TurnExecutionError("boom", outcome_unknown=True)).cls == "outcome_unknown"
    assert classify_failure(TurnExecutionError("boom")).cls == "provider_error"
    assert classify_failure(timeouts.TurnTimeoutError("late")).cls == "timeout"
    assert classify_failure(SessionResumeError("gone")).cls == "session_lost"
    assert classify_failure(PermissionError("blocked")).cls == "access_blocked"
    assert classify_failure("You've hit your usage limit. Try again at 5pm", reset_at=1.5e9).reset_at == 1.5e9
    long = classify_failure(RuntimeError(f"token={_SECRET} " + "x" * 10_000))
    assert len(long.message) == MAX_FAILURE_MESSAGE and _SECRET not in long.message
    with pytest.raises(ValueError):
        classify_failure(TurnCancelledError("stop"))
    with pytest.raises(ValueError):
        ProviderFailure("weird", "m")
    with pytest.raises(ValueError):
        ProviderFailure("provider_error", "x" * (MAX_FAILURE_MESSAGE + 1))


def test_usage_normalization_variants():
    codex = {"total_tokens": 120, "total": {"inputTokens": 100, "cachedInputTokens": 40, "outputTokens": 20,
                                            "reasoningOutputTokens": 5, "totalTokens": 120}, "modelContextWindow": 4096}
    assert normalize_usage(codex) == Usage(100, 20, 120, 40, 0, 5, 4096, None)
    claude = {"input_tokens": 10, "output_tokens": 5, "cache_read_input_tokens": 3, "cache_creation_input_tokens": 2}
    assert normalize_usage(claude, cost_usd=0.25) == Usage(10, 5, 15, 3, 2, 0, 0, 0.25)
    acp = {"inputTokens": 7, "outputTokens": 3, "thoughtTokens": 2, "cachedReadTokens": 1, "totalTokens": 12}
    assert normalize_usage(acp) == Usage(7, 3, 12, 1, 0, 2, 0, None)
    pi = {"input": 4, "output": 6, "cacheRead": 1, "cacheWrite": 2, "totalTokens": 13, "cost": {"total": 0.01}}
    assert normalize_usage(pi) == Usage(4, 6, 13, 1, 2, 0, 0, 0.01)
    assert normalize_usage({"input_tokens": True, "output_tokens": float("nan"), "cost_usd": -1}) == Usage()
    assert normalize_usage(None) == Usage()
    for raw in (codex, claude, acp, {"inputTokens": 2, "output_tokens": 3}, {}):
        assert turn_token_counts(raw) == (
            int(raw.get("input_tokens") or raw.get("inputTokens") or 0),
            int(raw.get("output_tokens") or raw.get("outputTokens") or 0),
            int(raw.get("total_tokens") or raw.get("totalTokens")
                or (int(raw.get("input_tokens") or raw.get("inputTokens") or 0)
                    + int(raw.get("output_tokens") or raw.get("outputTokens") or 0))))


# --------------------------------------------------------------------------- seat sessions


class _FakeAdapter:
    """Records `run_turn` kwargs and plays a scripted turn through the adapter callbacks."""

    def __init__(self, script=None, *, caps: Any = None, **attrs: Any) -> None:
        self.script = script or (lambda kw: {"response": "ok", "usage": {"input_tokens": 1, "output_tokens": 2}})
        self.calls: List[tuple] = []
        self.cancelled: List[str] = []
        self.steered: List[tuple] = []
        self._caps = caps
        for key, value in attrs.items():
            setattr(self, key, value)

    def capabilities(self) -> Any:
        return self._caps

    def _run(self, entry: str, prompt: str, kw: Dict[str, Any]) -> Any:
        self.calls.append((entry, prompt, kw))
        return self.script(kw)

    def run_turn(self, prompt: str, **kw: Any) -> Any:
        return self._run("run_turn", prompt, kw)

    def run_acp_turn(self, prompt: str, **kw: Any) -> Any:
        return self._run("run_acp_turn", prompt, kw)

    def run_warm_turn(self, prompt: str, **kw: Any) -> Any:
        return self._run("run_warm_turn", prompt, kw)

    def run_acp_stateless_sidecar(self, prompt: str, **kw: Any) -> Any:
        return self._run("run_acp_stateless_sidecar", prompt, kw)

    def cancel(self, key: str) -> bool:
        self.cancelled.append(key)
        return True

    def steer_turn(self, *args: Any, **kw: Any) -> Dict[str, Any]:
        self.steered.append((args, kw))
        return {"ok": True}


def _session(iid: str, adapter: Any, spec: Optional[InstanceSpec] = None):
    inst = build_instance(spec or default_instance_spec(iid), adapter=adapter)
    assert isinstance(inst, Instance), inst
    return inst.open_session(SeatRef("room1", "seat1"))


def _turn(**kw: Any) -> TurnInput:
    base = dict(room_id="room1", seat="seat1", run_id="run1", run_key="room1:seat1", prompt="hi",
                workspace_path="/tmp/ws", access_mode="full-access", model="m1", effort="high")
    base.update(kw)
    return TurnInput(**base)


def _run(session: Any, inp: TurnInput) -> List[Any]:
    events: List[Any] = []
    session.start_turn(inp, events.append)
    assert sum(isinstance(e, TurnTerminal) for e in events) == 1 and isinstance(events[-1], TurnTerminal)
    return events


def test_codex_turn_events_and_kwargs():
    def script(kw):
        kw["on_turn_started"]("thr1", "turn1")
        kw["on_session_bound"]("thr1", "codex_app_server")
        kw["on_context_delivered"]()
        kw["on_delta"]("Hel", "Hel")
        kw["on_delta"]("Hello", "lo")
        kw["on_thinking"]("hmm", "hmm")
        kw["on_status"]("Step #1")
        return {"response": "Hello", "thread_id": "thr1", "usage": {"inputTokens": 3, "outputTokens": 4}}

    adapter = _FakeAdapter(script)  # the native Codex session reads no adapter flags (declared capabilities)
    events = _run(_session("codex", adapter), _turn(max_timeout_s=0, extras={"goal_mode": True}))
    assert [type(e) for e in events] == [TurnStarted, SessionBound, ContextDelivered, TextSnapshot, TextSnapshot,
                                         TextSnapshot, ToolActivity, UsageReport, TurnTerminal]
    assert events[0] == TurnStarted("turn1", "thr1") and events[4] == TextSnapshot("assistant", "Hello")
    assert events[5] == TextSnapshot("reasoning", "hmm", reasoning=True)
    assert events[7].usage == Usage(3, 4, 7)
    assert events[-1].status == "completed" and events[-1].details["thread_id"] == "thr1"
    (_, prompt, kw), = adapter.calls
    assert prompt == "hi" and kw["thread_id"] is None and kw["max_timeout"] == 0 and "mcp_profile" not in kw  # lean
    assert kw["goal_mode"] is True and kw["on_server_request"] is None and kw["room_id"] == "room1"


def test_kwargs_follow_the_capabilities():
    for iid, absent in (("claude", {"mcp_profile", "thread_id"}), ("pi", {"mcp_profile", "on_permission_request"}),
                        ("hermes", {"mcp_profile", "on_permission_request"}), ("opencode", {"effort", "mcp_profile"})):
        adapter = _FakeAdapter()
        _run(_session(iid, adapter), _turn(native_session_id="s1"))
        (_, _, kw), = adapter.calls
        assert kw["session_id"] == "s1" and not absent & kw.keys(), iid
        assert "max_timeout" not in kw  # only with an explicit `max_timeout_s`
    with pytest.raises(ValueError, match="unsupported turn extras"):
        _session("pi", _FakeAdapter()).start_turn(_turn(extras={"slash_command": {}}), lambda e: None)


def test_antigravity_route_selection():
    acp = _FakeAdapter(supports_acp_transport=True)
    session = _session("antigravity", acp)
    assert session.caps.transport == "acp"
    _run(session, _turn(native_session_id="c1", extras={"fork_session": True}))
    _run(session, _turn(extras={"sidecar": True}))
    _run(session, _turn(extras={"agent": "reviewer", "allow_slash_commands": True}))
    assert [c[0] for c in acp.calls] == ["run_acp_turn", "run_acp_stateless_sidecar", "run_turn"]
    assert acp.calls[0][2]["conversation_id"] == "c1" and acp.calls[0][2]["fork_session"] is True
    assert {"access_mode", "mcp_profile", "on_session_bound"}.isdisjoint(acp.calls[1][2])
    assert acp.calls[2][2]["agent"] == "reviewer"
    with pytest.raises(ValueError, match="sidecar"):
        session.start_turn(_turn(extras={"sidecar": True, "warm": True}), lambda e: None)

    stream = _FakeAdapter(supports_acp_transport=False)
    session = _session("antigravity", stream)
    assert session.caps.transport == "stream-json" and session.caps.mid_turn_steering == "never"
    _run(session, _turn(extras={"warm": True}))
    _run(session, _turn())
    assert [c[0] for c in stream.calls] == ["run_warm_turn", "run_turn"]
    assert stream.calls[0][2]["session_key"] == "room1:seat1" and stream.calls[0][2]["fresh_session"] is True
    with pytest.raises(ValueError, match="ACP transport"):
        session.start_turn(_turn(extras={"fork_session": True}), lambda e: None)
    # No native compaction on stream-json (a `/compact` prompt would reach the model as a message): nothing is sent.
    sent: List[str] = []
    with pytest.raises(ValueError, match="no native context compaction"):
        session.compact(_turn(native_session_id="c1"), None, before_send=sent.append, slash_payload=None)
    assert sent == [] and [c[0] for c in stream.calls] == ["run_warm_turn", "run_turn"]


@pytest.mark.parametrize("exc, status, cls, disposition", [
    (TurnCancelledError("stop", usage={"input_tokens": 1}), "cancelled", None, "reusable"),
    (TurnCancelledError("stop", terminal_status="interrupted", outcome_unknown=True), "interrupted", None, "broken"),
    (timeouts.TurnTimeoutError("idle"), "interrupted", "timeout", "reusable"),
    (TurnExecutionError("429 Too Many Requests"), "failed", "usage_limit", "reusable"),
    (TurnExecutionError("lost", outcome_unknown=True), "failed", "outcome_unknown", "broken"),
    (SessionResumeError("no such session"), "failed", "session_lost", "broken"),
    (RuntimeError("crash"), "failed", "provider_error", "reusable"),
])
def test_every_terminal_path_emits_exactly_one_terminal(exc, status, cls, disposition):
    def script(kw):
        raise exc

    events = _run(_session("claude", _FakeAdapter(script)), _turn())
    terminal = events[-1]
    assert (terminal.status, terminal.failure.cls if terminal.failure else None, terminal.disposition) == (
        status, cls, disposition)
    assert terminal.error is exc
    assert isinstance(events[0], TurnStarted)


def test_runtime_requests_are_bridged_and_always_closed():
    responses: List[Dict[str, Any]] = []
    session_box: Dict[str, Any] = {}

    def script(kw):
        responses.append(kw["on_permission_request"]({"kind": "approval", "method": "tool"}))  # answered
        responses.append(kw["on_permission_request"]({"kind": "user_input"}))  # expires
        return {"response": "done"}

    def emit(event):
        events.append(event)
        if isinstance(event, RuntimeRequest) and event.kind == "approval":
            threading.Thread(target=session_box["s"].respond, args=(event.request_id, "approve", {"a": "b"})).start()

    events: List[Any] = []
    session = _session("claude", _FakeAdapter(script))
    session_box["s"] = session
    session.start_turn(_turn(interactive_requests=True, interaction_ttl_s=0.05), emit)
    assert responses == [{"decision": "approve", "answers": {"a": "b"}},
                         {"decision": "deny", "expired": True, "reason": "Interaction timed out (fail-closed)"}]
    resolved = [e for e in events if isinstance(e, RuntimeRequestResolved)]
    assert [(r.decision, r.reason) for r in resolved] == [("approve", "answered"), ("deny", "expired")]
    assert events[-1].status == "completed"

    # Without `interactive_requests` the adapter gets no bridge (fail closed, like a disabled approval bridge).
    plain = _FakeAdapter()
    _run(_session("claude", plain), _turn())
    assert plain.calls[0][2]["on_permission_request"] is None


def test_interrupt_and_cancel_only_after_turn_started():
    gate, release = threading.Event(), threading.Event()
    adapter_box: Dict[str, Any] = {}

    def script(kw):
        gate.set()
        release.wait(5)
        if kw["cancellation_requested"]():
            raise TurnCancelledError("stopped before start")
        kw["on_turn_started"]("t", "turn9")
        return {"response": "late"}

    adapter = _FakeAdapter(script)
    adapter_box["a"] = adapter
    session = _session("codex", adapter)
    events: List[Any] = []
    th = threading.Thread(target=session.start_turn, args=(_turn(), events.append))
    th.start()
    assert gate.wait(5)
    assert session.interrupt() is False  # no TurnStarted yet: only marked locally
    release.set()
    th.join(5)
    assert adapter.cancelled == [] and events[-1].status == "cancelled"
    assert not any(isinstance(e, TurnStarted) for e in events)

    gate2 = threading.Event()

    def running(kw):
        kw["on_turn_started"]("t", "turn10")
        gate2.set()
        release2.wait(5)
        raise TurnCancelledError("stopped")

    release2 = threading.Event()
    adapter2 = _FakeAdapter(running)
    session2 = _session("codex", adapter2)
    events2: List[Any] = []
    th = threading.Thread(target=session2.start_turn, args=(_turn(), events2.append))
    th.start()
    assert gate2.wait(5)
    assert session2.interrupt("other-turn") is False
    assert session2.interrupt("turn10") is True
    release2.set()
    th.join(5)
    assert adapter2.cancelled == ["room1:seat1"] and events2[-1].status == "cancelled"


def test_steering_follows_the_negotiated_capability():
    started, release = threading.Event(), threading.Event()

    def script(kw):
        kw["on_session_bound"]("sess1", "acp")
        started.set()
        release.wait(5)
        return {"response": "ok"}

    def steer_while_running(iid: str, caps: Any) -> Any:
        started.clear()
        release.clear()
        adapter = _FakeAdapter(script, caps=caps)
        session = _session(iid, adapter)
        events: List[Any] = []
        th = threading.Thread(target=session.start_turn, args=(_turn(), events.append))
        th.start()
        assert started.wait(5)
        try:
            return session.steer("", "focus"), adapter, events
        except SteerUnsupported as exc:
            return exc, adapter, events
        finally:
            release.set()
            th.join(5)

    res, adapter, events = steer_while_running("opencode", {_STEER: True})
    assert res == {"ok": True} and adapter.steered == [(("focus",), {"run_key": "room1:seat1", "session_id": "sess1"})]
    assert any(isinstance(e, SteerUpdated) for e in events)
    res, _, _ = steer_while_running("opencode", {_STEER: False})
    assert isinstance(res, SteerUnsupported)
    res, _, _ = steer_while_running("hermes_acp", {})
    assert isinstance(res, SteerUnsupported)
    res, _, _ = steer_while_running("claude", None)
    assert isinstance(res, SteerUnsupported)


def test_open_session_needs_a_bound_adapter():
    inst = build_instance(default_instance_spec("pi"))
    with pytest.raises(RuntimeError, match="no bound adapter"):
        inst.open_session(SeatRef("r", "s"))


def test_list_models_through_the_driver():
    class Models:
        def list_models(self, *, force_refresh: bool = False):
            assert force_refresh is True
            return [{"id": "m1", "label": "Model 1", "efforts": ["low"]}, {"id": ""}, "junk"]

    inst = build_instance(default_instance_spec("pi"), adapter=Models())
    models = inst.driver.list_models(inst, refresh=True)
    assert [(m.id, m.label, m.details.get("efforts")) for m in models] == [("m1", "Model 1", ["low"])]


def test_no_provider_process_is_needed_for_the_registry():
    # The registry and default instances are pure data plus validation: building them spawns nothing.
    assert os.environ.get("CONCILE_CHILD_SEAT") != "1"
    for iid in registry.DEFAULT_INSTANCE_IDS:
        assert isinstance(build_instance(default_instance_spec(iid)), Instance)


def test_legacy_usage_report_takes_the_cost_like_the_turn_engine():
    adapter = _FakeAdapter(lambda kw: {"response": "ok", "usage": {"input": 1, "output": 2}, "cost": {"total": 0.5}})
    events = _run(_session("pi", adapter), _turn())
    (report,) = [e for e in events if isinstance(e, UsageReport)]
    assert report.usage == Usage(1, 2, 3, cost_usd=0.5)
