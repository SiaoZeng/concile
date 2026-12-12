"""Provider instances on the orchestrator (plan tasks 3B / 3K): seats resolve `instance`, several instances of one
driver run side by side in a room, the `instance_action` dispatch (list / save / delete / enable), and (3K) the
instances in the catalog behind `catalog_revision`, reason codes, secret-looking literals and the drivers'
declarative config schemas (validator and schema must not drift).

Fake adapters stand in for every provider; the orchestrator builds the adapters of non-default instances
through `providers.registry.create_adapter`, which the tests replace to observe the env overlay.
"""

from __future__ import annotations

import json
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import concile_server
from concile.dispatch_models import SendRequest
from concile.services import instances as instances_service
from concile.event_log import EventLog
from concile.i18n import SHARED_KEYS, t
from concile.mcp_protocol import TOOLS
from concile.orchestrator import ConcileOrchestrator
from concile.services.runtime import InstanceBusyError
from concile.pi_adapter import PiAdapter
from concile.providers.drivers import CONFIG_FIELD_KINDS, DEFAULT_INSTANCES, DRIVER_SPECS, driver_catalog
from concile.providers.instances import REASON_CODES, SecretLiteralError, UnsafeEnvError, validate_instance
from concile.providers.registry import Instance, Unavailable, create_adapter

_SECRET = "sk-test-instance-0123456789abcdef"


class _FakePi:
    """Pi RPC stand-in: records each turn with the overlay of the instance that owns it."""

    supports_mid_turn_steering = True

    def __init__(self, name: str, overlay: Optional[Mapping[str, str]] = None) -> None:
        self.name = name
        self.overlay = dict(overlay or {})
        self.calls: List[Dict[str, Any]] = []
        self.steered: List[Dict[str, Any]] = []
        self.closed = False
        self._lock = threading.Lock()

    def is_available(self) -> bool:
        return True

    def list_models(self, force_refresh: bool = False) -> List[Dict[str, Any]]:
        return [{"id": f"{self.name}-model", "displayName": self.name}]

    def run_turn(self, prompt: str, **kw: Any) -> Dict[str, Any]:
        with self._lock:
            self.calls.append({"prompt": prompt, **kw})
        sid = f"{self.name}-session"
        kw["on_session_bound"](sid, "pi_rpc")
        kw["on_context_delivered"]()
        reply = f"{self.name} answers with {kw.get('model')} ({self.overlay.get('PI_TIER', '-')})"
        kw["on_delta"](reply, reply)
        return {"response": reply, "thread_id": sid, "transport": "pi_rpc", "model": kw.get("model"),
                "usage": {"input_tokens": 3, "output_tokens": 5}}

    def steer_turn(self, text: str, **kw: Any) -> Dict[str, Any]:
        self.steered.append({"text": text, **kw})
        return {"ok": True}

    def cancel(self, key: str) -> bool:
        return False

    def close(self) -> None:
        self.closed = True


class _Idle:
    """Any other default provider: available, never called in these tests."""

    def is_available(self) -> bool:
        return True

    def list_models(self, force_refresh: bool = False) -> List[Dict[str, Any]]:
        return []

    def cancel(self, key: str) -> bool:
        return False


@pytest.fixture
def rig(tmp_path, monkeypatch):
    created: Dict[str, _FakePi] = {}

    def fake_create_adapter(spec, inst, *, data_dir, approval_bridge_enabled, on_change, overlay=None):
        assert spec.kind == inst.driver and data_dir == tmp_path / "data"
        adapter = _FakePi(inst.instance_id, overlay)  # also stands in for ACP agents (never run here)
        created[inst.instance_id] = adapter
        return adapter

    monkeypatch.setattr(instances_service, "create_adapter", fake_create_adapter)
    monkeypatch.setenv("TEST_INSTANCE_OR_SECRET", _SECRET)
    log = EventLog(tmp_path / "data" / "concile.db")
    default_pi = _FakePi("pi")
    orch = ConcileOrchestrator(event_log=log, agy=_Idle(), codex=_Idle(), claude=_Idle(), hermes=_Idle(),
                               opencode=_Idle(), pi=default_pi, acp=_Idle(), hermes_acp=_Idle())
    srv = concile_server.ConcileServer(orch)
    workspace = tmp_path / "ws"
    workspace.mkdir()
    yield {"orch": orch, "srv": srv, "log": log, "created": created, "default_pi": default_pi,
           "workspace": workspace}
    orch.close()
    log.close()


def _dispatch(srv, **arguments: Any) -> Dict[str, Any]:
    res = srv.handle_rpc({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                          "params": {"name": "concile_app_dispatch", "arguments": arguments}})
    return res["result"]


def _pi_seat(handle: str, instance: str = "", model: str = "") -> Dict[str, Any]:
    return {"handle": handle, "label": handle, "provider": "pi", "model": model, "effort": "medium",
            "access_mode": "full-access", "enabled": True, **({"instance": instance} if instance else {})}


def _save_two_pi_instances(orch: ConcileOrchestrator) -> None:
    orch.save_provider_instance(instance_id="pi-fast", driver="pi", label="Pi fast",
                                env=[{"name": "PI_TIER", "value": "fast"}])
    orch.save_provider_instance(instance_id="pi-deep", driver="pi", label="Pi deep",
                                env=[{"name": "PI_TIER", "value": "deep"},
                                     {"name": "OPENROUTER_API_KEY", "ref": "env:TEST_INSTANCE_OR_SECRET"}])


def _wait_done(log: EventLog, run_id: str) -> Dict[str, Any]:
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        run = log.get_run(run_id)
        if run and run["status"] != "running":
            return run
        time.sleep(0.02)
    raise AssertionError("run did not finish")


# --------------------------------------------------------------------------- multi-instance end-to-end


def test_two_instances_of_one_driver_run_side_by_side_in_a_room(rig):
    orch, log, created = rig["orch"], rig["log"], rig["created"]
    _save_two_pi_instances(orch)
    assert set(created) == {"pi-fast", "pi-deep"}
    assert created["pi-fast"].overlay == {"PI_TIER": "fast"}
    # The secret reference is resolved into the adapter overlay, never into the stored row or the listing.
    assert created["pi-deep"].overlay == {"PI_TIER": "deep", "OPENROUTER_API_KEY": _SECRET}
    listing = {i["instance_id"]: i for i in orch.list_provider_instances()}
    assert listing["pi-deep"]["env"][1] == {"name": "OPENROUTER_API_KEY", "ref": "env:TEST_INSTANCE_OR_SECRET"}
    assert _SECRET not in repr(listing)

    seats = [_pi_seat("fast", "pi-fast", "m-fast"), _pi_seat("deep", "pi-deep", "m-deep"), _pi_seat("plain")]
    room = log.create_room(title="Pis", workspace_path=str(rig["workspace"]), seat_configs=seats)
    assert [c["instance"] for c in room["seat_configs"]] == ["pi-fast", "pi-deep", "pi"]  # missing -> provider

    res = orch.send_message(SendRequest(room_id=room["room_id"], prompt="hello pis", wait_seconds=10))
    run = _wait_done(log, res["run_id"])
    assert run["status"] == "completed"
    by_adapter = {name: adapter.calls for name, adapter in created.items()}
    by_adapter["pi"] = rig["default_pi"].calls
    assert {name: [c["model"] for c in calls] for name, calls in by_adapter.items()} == {
        "pi-fast": ["m-fast"], "pi-deep": ["m-deep"], "pi": [None]}
    assert by_adapter["pi-fast"][0]["run_key"] == f"{room['room_id']}:fast"
    assert by_adapter["pi-deep"][0]["run_key"] == f"{room['room_id']}:deep"
    replies = {e["author_seat"]: e for e in log.list_events(room["room_id"]) if e["kind"] == "proposal"}
    assert "(fast)" in replies["fast"]["content"] and "(deep)" in replies["deep"]["content"]
    assert replies["plain"]["content"].startswith("pi answers")
    sessions = log.list_seat_sessions(room["room_id"])
    assert sessions["fast"]["external_thread_id"] == "pi-fast-session"
    assert sessions["deep"]["external_thread_id"] == "pi-deep-session"

    # Live steering reaches the adapter of the seat's own instance.
    steered = orch.steer_seat(room["room_id"], "focus", seat_handle="deep")
    assert steered["seat_handle"] == "deep" and created["pi-deep"].steered[0]["text"] == "focus"
    assert created["pi-deep"].steered[0]["session_id"] == "pi-deep-session" and not created["pi-fast"].steered


def test_instance_of_another_driver_or_disabled_instance_fails_closed(rig):
    orch, log = rig["orch"], rig["log"]
    _save_two_pi_instances(orch)
    room = log.create_room(title="Mixed", workspace_path=str(rig["workspace"]), seat_configs=[
        {"handle": "wrong", "provider": "codex", "instance": "pi-fast", "access_mode": "full-access", "enabled": True},
        _pi_seat("fast", "pi-fast"),
    ])
    wrong, fast = room["seat_configs"]
    assert isinstance(orch.instances.seat_instance(wrong), Unavailable)
    pol = orch.instances.seat_access_policy(wrong, "full-access")
    assert pol["blocked"] and "pi-fast" in pol["reason"]
    assert not orch.instances.seat_access_policy(fast, "full-access")["blocked"]

    orch.set_provider_instance_enabled("pi-fast", False)
    assert isinstance(orch.instances.seat_instance(fast), Unavailable)
    pol = orch.instances.seat_access_policy(fast, "full-access", locale="de")
    assert pol["blocked"] and pol["reason"].startswith("Provider-Instanz `pi-fast` ist nicht verfügbar")
    with pytest.raises(ValueError):
        orch.send_message(SendRequest(room_id=room["room_id"], prompt="@fast hi", wait_seconds=5))
    assert rig["created"]["pi-fast"].closed  # disabling released the adapter

    orch.set_provider_instance_enabled("pi-fast", True)
    assert isinstance(orch.instances.seat_instance(fast), Instance)
    res = orch.send_message(SendRequest(room_id=room["room_id"], prompt="@fast hi", wait_seconds=10))
    assert _wait_done(log, res["run_id"])["status"] == "completed"
    assert len(rig["created"]["pi-fast"].calls) == 1


def test_instances_with_running_turns_cannot_change(rig):
    orch = rig["orch"]
    _save_two_pi_instances(orch)
    with orch.runs.lock:
        orch.runs.active_seats["r:fast"] = {"provider": "pi", "instance": "pi-fast", "run_id": "run1"}
    try:
        with pytest.raises(InstanceBusyError):
            orch.save_provider_instance(instance_id="pi-fast", driver="pi", label="renamed")
        with pytest.raises(InstanceBusyError):
            orch.delete_provider_instance("pi-fast")
        orch.save_provider_instance(instance_id="pi-deep", driver="pi", label="Deep 2")  # other instances can
    finally:
        with orch.runs.lock:
            orch.runs.active_seats.pop("r:fast", None)
    assert rig["created"]["pi-deep"].name == "pi-deep"


def test_default_instances_keep_their_builtin_config_and_adapter(rig):
    orch = rig["orch"]
    with pytest.raises(ValueError, match="pi"):
        orch.save_provider_instance(instance_id="pi", driver="pi", env=[{"name": "PI_TIER", "value": "x"}])
    saved = orch.save_provider_instance(instance_id="pi", driver="pi", label="My Pi")
    assert saved["label"] == "My Pi" and saved["default"] is True
    assert orch.instances.instance("pi").adapter is rig["default_pi"]
    with pytest.raises(ValueError):
        orch.delete_provider_instance("pi")


def test_pi_factory_applies_the_overlay_without_starting_a_process(tmp_path):
    spec = validate_instance(instance_id="pi-x", driver="pi", env=[{"name": "PI_TIER", "value": "x"}])
    adapter = create_adapter(DRIVER_SPECS["pi"], spec, data_dir=tmp_path, approval_bridge_enabled=True,
                             on_change=lambda: None, overlay={"PI_TIER": "x"})
    assert isinstance(adapter, PiAdapter) and adapter._env == {"PI_TIER": "x"}
    with pytest.raises(ValueError, match="no per-instance env overlay"):
        validate_instance(instance_id="codex", driver="codex", env=[{"name": "X", "value": "1"}])


# --------------------------------------------------------------------------- instance_action dispatch


def test_instance_action_crud_through_the_dispatch(rig):
    srv, orch = rig["srv"], rig["orch"]
    listed = _dispatch(srv, action="instance_action", subaction="list")
    ids = [i["instance_id"] for i in listed["structuredContent"]["instances"]]
    assert ids[:len(DEFAULT_INSTANCES)] == [d.instance_id for d in DEFAULT_INSTANCES] or set(ids) == {
        d.instance_id for d in DEFAULT_INSTANCES}

    saved = _dispatch(srv, action="instance_action", subaction="save", instance_id="oc-work", driver="acp",
                      label="OpenCode work", config={"flavor": "opencode"},
                      env=[{"name": "OPENROUTER_API_KEY", "ref": "env:TEST_INSTANCE_OR_SECRET"}],
                      client_request_id="inst-save-1")
    assert not saved.get("isError"), saved
    result = saved["structuredContent"]["result"]
    assert result["instance_id"] == "oc-work" and result["available"] is True
    assert result["env"] == [{"name": "OPENROUTER_API_KEY", "ref": "env:TEST_INSTANCE_OR_SECRET"}]
    assert _SECRET not in repr(saved)
    assert isinstance(orch.instances.instance("oc-work"), Instance)
    # Journaled: the same request id replays its receipt instead of saving twice.
    again = _dispatch(srv, action="instance_action", subaction="save", instance_id="oc-work", driver="acp",
                      label="OpenCode work", config={"flavor": "opencode"},
                      env=[{"name": "OPENROUTER_API_KEY", "ref": "env:TEST_INSTANCE_OR_SECRET"}],
                      client_request_id="inst-save-1")
    assert again["structuredContent"]["deduplicated"] is True

    disabled = _dispatch(srv, action="instance_action", subaction="enable", instance_id="oc-work", enabled=False)
    assert disabled["structuredContent"]["result"]["enabled"] is False
    assert isinstance(orch.instances.instance("oc-work"), Unavailable)

    deleted = _dispatch(srv, action="instance_action", subaction="delete", instance_id="oc-work")
    assert deleted["structuredContent"]["result"] == {"instance_id": "oc-work", "deleted": True}
    assert "oc-work" not in [i["instance_id"] for i in deleted["structuredContent"]["instances"]]
    assert isinstance(orch.instances.instance("oc-work"), Unavailable)


def test_instance_action_rejections_are_journaled_and_never_echo_secrets(rig):
    srv, log = rig["srv"], rig["log"]
    bad = _dispatch(srv, action="instance_action", subaction="save", instance_id="leaky", driver="acp",
                    config={"flavor": "opencode"}, env=[{"name": "MY_API_KEY", "value": _SECRET}],
                    client_request_id="inst-bad-1")
    assert bad["isError"] is True
    message = bad["structuredContent"]["error"]
    assert message.startswith(t("instance.invalid", detail="")[:20]) and "MY_API_KEY" in message
    assert _SECRET not in repr(bad)
    record = rig["orch"].ledger.get_request("inst-bad-1", scope_room_id=concile_server.GLOBAL_REQUEST_SCOPE)
    assert record["status"] == "failed" and _SECRET not in repr(record)

    for args in ({"subaction": "rename"}, {"subaction": "delete", "instance_id": "Bad Id"},
                 {"subaction": "save", "instance_id": "x1", "driver": "nope"},
                 {"subaction": "enable", "instance_id": "pi", "enabled": "yes"}):
        res = _dispatch(srv, action="instance_action", **args)
        assert res["isError"] is True, args

    room = log.create_room(title="Uses", workspace_path=str(rig["workspace"]),
                           seat_configs=[_pi_seat("fast", "pi-fast")])
    assert room["seat_configs"][0]["instance"] == "pi-fast"
    rig["orch"].save_provider_instance(instance_id="pi-fast", driver="pi")
    in_use = _dispatch(srv, action="instance_action", subaction="delete", instance_id="pi-fast",
                       client_request_id="inst-in-use")
    assert in_use["isError"] is True and "used by a seat" in in_use["structuredContent"]["error"]
    # A refusal before any write is a known outcome: journaled as `failed`, not `outcome_unknown`.
    record = rig["orch"].ledger.get_request("inst-in-use", scope_room_id=concile_server.GLOBAL_REQUEST_SCOPE)
    assert record["status"] == "failed"
    missing = _dispatch(srv, action="instance_action", subaction="delete", instance_id="ghost")
    assert missing["isError"] is True


def test_instance_action_input_schema():
    schema = next(tool for tool in TOOLS if tool["name"] == "concile_app_dispatch")["inputSchema"]
    props = schema["properties"]
    assert schema["additionalProperties"] is False and "instance_action" in props["action"]["enum"]
    assert props["driver"]["enum"] == sorted(DRIVER_SPECS)
    assert props["env"]["items"]["additionalProperties"] is False
    assert set(props["env"]["items"]["properties"]) == {"name", "value", "ref"}
    assert {"instance_id", "label", "config", "enabled"} <= set(props)


def test_instance_messages_exist_in_every_locale():
    for key in ("instance.unavailable", "instance.not_found", "instance.busy", "instance.default_locked",
                "instance.invalid", "dispatch.app.instance.list", "dispatch.app.instance.save",
                "dispatch.app.instance.delete", "dispatch.app.instance.enable", "dispatch.app.instance.subaction"):
        texts = {loc: t(key, loc, instance="x", reason="r", detail="d", subaction="s") for loc in ("en", "de", "zh-TW")}
        assert len(set(texts.values())) == 3 and all(key not in text for text in texts.values()), key



# --------------------------------------------------------------------------- 3K: catalog, reasons, literals, schemas

_REPO = Path(__file__).resolve().parents[1]
_LEGACY_SECRET = "sk-legacy-0123456789abcdefABCDEF0123"  # `redact_text` alters it


def _insert_row(log: EventLog, iid: str, driver: str, config: Any, env: Any, enabled: int = 1) -> None:
    """A row as an older Concile (or a manual edit) may have written it, bypassing today's validation."""
    with log._write() as conn:
        conn.execute("INSERT INTO provider_instances (instance_id, driver, label, config_json, env_json, enabled, "
                     "created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                     (iid, driver, iid, json.dumps(config), json.dumps(env), enabled, time.time(), time.time()))


def _state(srv, **arguments: Any) -> Dict[str, Any]:
    res = srv.handle_rpc({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                          "params": {"name": "concile_app_state", "arguments": arguments}})
    return res["result"]["structuredContent"]


def _journal_rows(log: EventLog) -> int:
    with log._read() as conn:
        return conn.execute("SELECT COUNT(*) FROM request_dedup").fetchone()[0]


def test_catalog_carries_every_instance_and_revision_moves_only_with_them(rig, monkeypatch, tmp_path):
    srv, orch, log = rig["srv"], rig["orch"], rig["log"]
    monkeypatch.setenv("HOME", str(tmp_path))  # workspace discovery reads ~/gh
    _save_two_pi_instances(orch)
    orch.save_provider_instance(instance_id="pi-off", driver="pi", label="Pi off", enabled=False,
                                env=[{"name": "PI_TIER", "value": "off"}])
    before = _journal_rows(log)
    cat = orch.get_catalog()
    by_id = {i["instance_id"]: i for i in cat["providerInstances"]}
    assert set(by_id) == {d.instance_id for d in DEFAULT_INSTANCES} | {"pi-fast", "pi-deep", "pi-off"}
    assert by_id["pi-deep"]["env"][1] == {"name": "OPENROUTER_API_KEY", "ref": "env:TEST_INSTANCE_OR_SECRET"}
    # Gap 3: a disabled instance comes with its config and env (editable while disabled).
    assert by_id["pi-off"] == {"instance_id": "pi-off", "driver": "pi", "label": "Pi off", "enabled": False,
                               "default": False, "available": False, "config": {}, "reason_code": "disabled",
                               "reason": "instance is disabled", "env": [{"name": "PI_TIER", "value": "off"}]}
    assert [d["driver"] for d in cat["providerDrivers"]] == list(DRIVER_SPECS)
    assert _SECRET not in json.dumps(cat)

    # Gap 1: reading instances (catalog, snapshot polls) journals nothing; the snapshot carries only the token.
    room = log.create_room(title="Rev", workspace_path=str(rig["workspace"]), seat_configs=[_pi_seat("plain")])
    first = _state(srv, room_id=room["room_id"], compact=True)
    rev = first["catalog_revision"]
    assert rev and "providerInstances" not in first and "instances" not in first
    again = _state(srv, room_id=room["room_id"], compact=True, known_version=first["state_version"])
    assert again.get("unchanged") is True  # nothing moved: the cheap unchanged reply
    orch.get_catalog()
    assert orch.catalog_revision() == rev and _journal_rows(log) == before
    orch.set_provider_instance_enabled("pi-off", True)
    assert orch.catalog_revision() != rev
    moved = _state(srv, room_id=room["room_id"], compact=True, known_version=first["state_version"])
    assert not moved.get("unchanged") and moved["catalog_revision"] == orch.catalog_revision()


def test_unavailable_reasons_are_codes_with_localized_messages(rig, monkeypatch):
    orch, log = rig["orch"], rig["log"]
    monkeypatch.delenv("TEST_INSTANCE_ABSENT", raising=False)
    orch.save_provider_instance(instance_id="pi-ref", driver="pi", env=[{"name": "PI_API_KEY", "ref": "env:TEST_INSTANCE_ABSENT"}])
    orch.save_provider_instance(instance_id="pi-off", driver="pi", enabled=False)
    _insert_row(log, "pi-bad", "pi", {"unknown": 1}, [])
    with log._write() as conn:  # a hand-edited default instance
        conn.execute("UPDATE provider_instances SET config_json = ? WHERE instance_id = 'antigravity'",
                     (json.dumps({"transport": "acp"}),))
    orch.instances.reload_provider_instances()
    by_id = {i["instance_id"]: i for i in orch.list_provider_instances()}
    assert {iid: by_id[iid].get("reason_code") for iid in ("pi-ref", "pi-off", "pi-bad", "antigravity", "codex")} == {
        "pi-ref": "secret_unresolved", "pi-off": "disabled", "pi-bad": "invalid_config",
        "antigravity": "default_modified", "codex": None}
    assert "TEST_INSTANCE_ABSENT" in by_id["pi-ref"]["reason"]  # English detail for logs and diagnosis
    assert by_id["pi-bad"]["config"] == {}  # unknown keys of an invalid row are not shown (nor saved back)
    # The registry sets the code where it decides; the catalog shows it unchanged (no message parsing).
    assert {iid: orch.instances.instance(iid).code for iid in ("pi-ref", "pi-off", "pi-bad", "antigravity")} == {
        "pi-ref": "secret_unresolved", "pi-off": "disabled", "pi-bad": "invalid_config",
        "antigravity": "default_modified"}
    assert orch.instances.instance("nope").code == "unknown_instance"
    assert orch.instances.seat_instance({"provider": "codex", "instance": "pi-ref"}).code == "secret_unresolved"

    # Seat policies render the code's message in the user's locale.
    seat = _pi_seat("r", "pi-ref")
    for loc, fragment in (("en", "cannot be resolved"), ("de", "lässt sich nicht auflösen"), ("zh-TW", "無法解析機密參照")):
        assert fragment in orch.instances.seat_access_policy(seat, "full-access", locale=loc)["reason"]
    wrong = {"handle": "w", "provider": "codex", "instance": "pi-off", "enabled": True}
    orch.set_provider_instance_enabled("pi-off", True)
    assert "another provider" in orch.instances.seat_access_policy(wrong, "full-access", locale="en")["reason"]


def test_reason_codes_and_new_messages_exist_in_every_locale():
    # Server-named keys live in the shared catalog (`concile/i18n_shared.json`), which both the server and the UI
    # bundle read; the UI renders a server-named key only if it is shared (`isSharedKey`).
    for code in REASON_CODES:
        key = f"instance.reason.{code}"
        texts = {loc: t(key, loc) for loc in ("en", "de", "zh-TW")}
        assert len(set(texts.values())) == 3 and all(key not in text for text in texts.values()), key
        assert key in SHARED_KEYS, key
    for spec in DRIVER_SPECS.values():
        for field in spec.config_schema:
            assert field.label_key, (spec.kind, field.name)  # no raw field name in the editor
            for key in filter(None, (field.label_key, field.help_key)):
                assert key in SHARED_KEYS, key


def test_secret_looking_literals_are_rejected_at_save_and_never_corrupted(rig):
    srv, orch, log = rig["srv"], rig["orch"], rig["log"]
    # Gap 4, save: a literal that egress redaction would alter is refused (journaled `failed`, no echo).
    res = _dispatch(srv, action="instance_action", subaction="save", instance_id="pi-lit", driver="pi",
                    env=[{"name": "PI_PROXY", "value": _LEGACY_SECRET}], client_request_id="inst-lit")
    assert res["isError"] is True and "PI_PROXY" in res["structuredContent"]["error"]
    assert _LEGACY_SECRET not in json.dumps(res)
    record = orch.ledger.get_request("inst-lit", scope_room_id=concile_server.GLOBAL_REQUEST_SCOPE)
    assert record["status"] == "failed"
    with pytest.raises(SecretLiteralError, match="config `args`"):  # config strings follow the same rule
        validate_instance(instance_id="acp-x", driver="acp",
                          config={"flavor": "generic", "command": "agent", "args": [f"--key={_LEGACY_SECRET}"]})

    # A plain literal round-trips verbatim: list -> save the listed payload -> identical stored row.
    orch.save_provider_instance(instance_id="pi-plain", driver="pi", env=[{"name": "PI_HOME", "value": "/opt/pi home"}])
    listed = next(i for i in orch.list_provider_instances() if i["instance_id"] == "pi-plain")
    row_before = next(r for r in orch.instances._instance_store.rows() if r["instance_id"] == "pi-plain")
    orch.save_provider_instance(instance_id="pi-plain", driver="pi", label=listed["label"], config=listed["config"],
                                env=listed["env"])
    row_after = next(r for r in orch.instances._instance_store.rows() if r["instance_id"] == "pi-plain")
    assert (row_after["config_json"], row_after["env_json"]) == (row_before["config_json"], row_before["env_json"])

    # Migration-free check of an existing row: unavailable with a clear reason, the value withheld.
    _insert_row(log, "pi-old", "pi", {}, [{"name": "PI_HOME", "value": "/opt/pi"},
                                          {"name": "PI_PROXY", "value": _LEGACY_SECRET}])
    orch.instances.reload_provider_instances()
    old = next(i for i in orch.list_provider_instances() if i["instance_id"] == "pi-old")
    assert old["available"] is False and old["reason_code"] == "secret_literal" and "PI_PROXY" in old["reason"]
    assert old["env"] == [{"name": "PI_HOME", "value": "/opt/pi"}, {"name": "PI_PROXY", "redacted": True}]
    assert _LEGACY_SECRET not in json.dumps(orch.list_provider_instances())
    # Saving it back with the withheld entry as listed is refused, never stored redacted.
    with pytest.raises(ValueError):
        orch.save_provider_instance(instance_id="pi-old", driver="pi", env=old["env"])
    # Toggling `enabled` works on the invalid row and leaves its env untouched.
    orch.set_provider_instance_enabled("pi-old", False)
    stored = next(r for r in orch.instances._instance_store.rows() if r["instance_id"] == "pi-old")
    assert stored["enabled"] == 0 and _LEGACY_SECRET in stored["env_json"]
    orch.save_provider_instance(instance_id="pi-old", driver="pi", enabled=True,
                                env=[{"name": "PI_HOME", "value": "/opt/pi"}, {"name": "PI_PROXY", "ref": "env:PI_PROXY_URL"}])
    stored = next(r for r in orch.instances._instance_store.rows() if r["instance_id"] == "pi-old")
    assert _LEGACY_SECRET not in stored["env_json"] and "<REDACTED>" not in json.dumps(orch.instances._instance_store.rows())


def test_loader_and_interpreter_injection_variables_are_refused_and_legacy_rows_reported(rig):
    srv, orch, log = rig["srv"], rig["orch"], rig["log"]
    for entry in ({"name": "DYLD_INSERT_LIBRARIES", "value": "/tmp/x.dylib"}, {"name": "LD_PRELOAD", "value": "/x.so"},
                  {"name": "NODE_OPTIONS", "value": "--require /tmp/x.js"}, {"name": "GIT_CONFIG_COUNT", "value": "1"},
                  {"name": "PYTHONPATH", "ref": "env:SOME_HOST_VAR"}, {"name": "BASH_ENV", "value": "/tmp/rc"}):
        with pytest.raises(UnsafeEnvError, match=entry["name"]):  # a reference is refused like a literal
            validate_instance(instance_id="pi-inj", driver="pi", env=[entry])
    # Legitimate overlays stay allowed.
    validate_instance(instance_id="pi-ok", driver="pi", env=[{"name": "PATH", "value": "/opt/pi/bin:/usr/bin"},
                                                            {"name": "GIT_AUTHOR_NAME", "value": "Pi Seat"}])
    # Save through the dispatch: refused before the first write, journaled `failed`, the value never echoed.
    res = _dispatch(srv, action="instance_action", subaction="save", instance_id="pi-inj", driver="pi",
                    env=[{"name": "NODE_OPTIONS", "value": "--require /tmp/marker-value.js"}],
                    client_request_id="inst-inj")
    assert res["isError"] is True and "NODE_OPTIONS" in res["structuredContent"]["error"]
    assert "marker-value" not in json.dumps(res)
    assert orch.ledger.get_request("inst-inj", scope_room_id=concile_server.GLOBAL_REQUEST_SCOPE)["status"] == "failed"
    assert all(i["instance_id"] != "pi-inj" for i in orch.list_provider_instances())
    # A stored legacy row is reported with its own code and never rewritten.
    _insert_row(log, "pi-legacy-inj", "pi", {}, [{"name": "DYLD_INSERT_LIBRARIES", "value": "/tmp/x.dylib"}])
    orch.instances.reload_provider_instances()
    listed = next(i for i in orch.list_provider_instances() if i["instance_id"] == "pi-legacy-inj")
    assert listed["available"] is False and listed["reason_code"] == "unsafe_env"
    assert "DYLD_INSERT_LIBRARIES" in listed["reason"]
    assert orch.instances.instance("pi-legacy-inj").code == "unsafe_env"
    stored = next(r for r in orch.instances._instance_store.rows() if r["instance_id"] == "pi-legacy-inj")
    assert "DYLD_INSERT_LIBRARIES" in stored["env_json"]


# Sample values per kind: a valid one and one of the wrong type.
_GOOD = {"context": {"*": {"compact_percent": 75}}, "text": "x", "url": "http://127.0.0.1:8013/v1", "ref": "env:SOME_REF", "lines": ["a"],
         "headers": {"X-Org": "acme"}, "bool": True, "int": 5}
# Fields whose valid values are narrower than their kind (the generic `retry` override: `key=value` lines).
_GOOD_FIELD = {"retry": ["max_attempts=2"]}
_WRONG = {"context": [], "text": 1, "url": 1, "ref": 1, "select": 1, "lines": "a", "headers": ["a"], "bool": "yes", "int": "5"}
# A minimal valid config per driver (conditional rules such as the generic ACP flavor's command).
_MINIMAL = {"acp": {"flavor": "generic", "command": "/usr/local/bin/agent"},
            "openai_http": {"base_url": "http://127.0.0.1:8013/v1"}}


@pytest.mark.parametrize("kind", sorted(DRIVER_SPECS))
def test_driver_config_schema_and_validator_do_not_drift(kind):
    spec = DRIVER_SPECS[kind]
    names = [f.name for f in spec.config_schema]
    assert spec.config_keys == tuple(names) and len(set(names)) == len(names)
    assert all(f.kind in CONFIG_FIELD_KINDS for f in spec.config_schema)
    base = dict(_MINIMAL.get(kind, {}))
    # The normalized config has exactly the non-optional schema keys, and the catalog defaults validate.
    assert set(spec.validate_config(base)) == {f.name for f in spec.config_schema if not f.optional}
    described = next(d for d in driver_catalog() if d["driver"] == kind)
    assert [f["name"] for f in described["fields"]] == names
    assert described["multi_instance"] is spec.multi_instance and described["env_overlay"] is spec.env_overlay
    spec.validate_config({**{f["name"]: f["default"] for f in described["fields"] if "default" in f}, **base})
    with pytest.raises(ValueError, match="unknown config keys"):
        spec.validate_config({**base, "not_in_schema": "x"})
    for field in spec.config_schema:
        # Every declared option / kind is accepted, everything else refused: the validator enforces the schema.
        for value in field.enum or (_GOOD_FIELD.get(field.name, _GOOD[field.kind]),):
            spec.validate_config({**base, field.name: value})
        if field.enum:
            with pytest.raises(ValueError):
                spec.validate_config({**base, field.name: "not-an-option"})
        if field.required:
            with pytest.raises(ValueError):
                spec.validate_config({**base, field.name: ""})
        with pytest.raises(ValueError):
            spec.validate_config({**base, field.name: _WRONG[field.kind]})
