"""G-replay: replay REAL provider recordings through the recorder's own scenario driver.

Every fixture under `tests/replay/recorded/<provider>/<scenario>.ndjson` was recorded (or
`--reprocess`ed) by `scripts/record_replay.py` from a real CLI session and minimized + leak-audited
there. Each test builds the adapter exactly like the recorder (`build_adapter`), runs the same
`run_scenario` driver against the transcript-driven fake process (`tests/replay/fake_popen.py`)
and asserts that

- the transcript is consumed completely (no unexpected, missing or mismatched outbound frame,
  every inbound frame delivered, the recorded exit reached),
- the driver's summary equals the summary stored in the transcript header,
- the replay is deterministic (no sleeps; ordering comes from the transcript and `Event` gates)
  and finishes within `MAX_FIXTURE_SECONDS`.

The second half unit-tests the recorder's privacy pipeline (minimization table, leak audit) and
the `expect_signal` / `summary` format extensions it relies on.
"""

from __future__ import annotations

import importlib
import importlib.util
import json
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

ROOT = Path(__file__).resolve().parents[1]
for _p in (ROOT, ROOT / "tests"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from concile.redaction import normalize_workspace_path  # noqa: E402

from replay.fake_popen import ReplayProcessFactory  # noqa: E402
from replay.gates import GateTimeout  # noqa: E402
from replay.harness import isolate_env, make_stub_bin  # noqa: E402
from replay.transcript import (  # noqa: E402
    RECORDED_DIR,
    Transcript,
    TranscriptError,
    list_recorded,
    load_recorded_group,
    parse_transcript,
)

MAX_FIXTURE_SECONDS = 2.0
# Failure guard only (a broken replay fails instead of hanging); never orders events.
GUARD_TIMEOUT = 20
SETTLE_LABEL = "replay:last_inbound"
RECORDED = list_recorded()
EXPECTED_RECORDINGS = {
    "codex": {"simple_turn", "cancel_during_streaming", "steer"},
    "agy": {"simple_turn", "cancel_during_streaming"},
    "opencode": {"simple_turn", "cancel_during_streaming", "steer", "opencode_question"},
    "agy_acp": {"simple_turn", "cancel_during_streaming", "hermes_continuation"},
}


def _load_recorder() -> Any:
    spec = importlib.util.spec_from_file_location("concile_record_replay_recorded",
                                                  ROOT / "scripts" / "record_replay.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


rr = _load_recorder()


def _label_last_inbound(transcript: Transcript) -> Optional[str]:
    """Checkpoint on the last inbound entry: the driver's `settle` waits for it before `close()`."""
    inbound = [e for e in transcript.entries if e["type"] == "emit_inbound"]
    if not inbound:
        return None
    inbound[-1].setdefault("label", SETTLE_LABEL)
    return str(inbound[-1]["label"])


def _settle(factory: ReplayProcessFactory, label: str) -> None:
    try:
        factory.gates.wait_passed(label, timeout=GUARD_TIMEOUT)
    except GateTimeout as exc:
        problems = "\n- ".join(factory.problems()) or "(no replay problem recorded)"
        raise AssertionError(f"{exc}\nreplay problems:\n- {problems}") from exc


def _replay(path: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Dict[str, Any]:
    isolate_env(monkeypatch, tmp_path)
    ws = tmp_path / "ws"
    ws.mkdir()
    workspace = normalize_workspace_path(str(ws))
    group = load_recorded_group(path)
    primary = group[0]
    label = _label_last_inbound(primary)
    factory = ReplayProcessFactory(group, placeholders={"<workspace>": workspace})
    factory.install(monkeypatch, importlib.import_module(rr.MODULE_BY_PROVIDER[primary.provider]))
    binary = make_stub_bin(tmp_path / "bin", rr.BINARY_BY_PROVIDER[primary.provider])
    driver = primary.header["metadata"]["driver"]
    started = time.monotonic()
    try:
        adapter = rr.build_adapter(primary.provider, binary)
        summary = rr.run_scenario(
            adapter, primary.provider, primary.scenario,
            prompt=driver["prompt"].replace("<workspace>", workspace), workspace=workspace,
            model=driver["model"], access_mode=driver["access_mode"], timeout=GUARD_TIMEOUT,
            steer_text=driver["steer_text"],
            settle=(lambda: _settle(factory, label)) if label else None,
        )
        factory.assert_complete()
        elapsed = time.monotonic() - started
    finally:
        factory.close()
    return {"summary": rr.summary_with_placeholders(summary, {"<workspace>": workspace}),
            "expected": primary.summary, "elapsed": elapsed, "processes": len(factory.processes)}


# --------------------------------------------------------------------------- recorded fixtures


def test_recorded_fixture_inventory_and_metadata():
    found: Dict[str, set] = {}
    for path in RECORDED:
        tr = load_recorded_group(path)[0]
        assert tr.provider == path.parent.name and tr.scenario == path.stem, path
        assert tr.summary is not None, f"{path}: header summary missing"
        meta = tr.header["metadata"]
        assert set(meta["driver"]) == {"prompt", "model", "access_mode", "steer_text"}, path
        assert meta["minimized"], f"{path}: not processed by the recorder's minimization"
        found.setdefault(tr.provider, set()).add(tr.scenario)
    for provider, scenarios in EXPECTED_RECORDINGS.items():
        assert scenarios <= found.get(provider, set()), (provider, found.get(provider))


@pytest.mark.parametrize("path", RECORDED, ids=[f"{p.parent.name}/{p.stem}" for p in RECORDED])
def test_recorded_fixture_passes_leak_audit(path: Path):
    # Machine-independent rules only: host/user names are checked on the recording machine at
    # record/reprocess time; on a CI host they would match ordinary words (e.g. a user "runner").
    audit = rr.LeakAudit(host_names=[], user_names=[])
    for transcript_path in sorted(path.parent.glob(f"{path.stem}*.ndjson")):
        text = transcript_path.read_text(encoding="utf-8")
        assert audit.scan_text(text, str(transcript_path.relative_to(RECORDED_DIR))) == []


@pytest.mark.parametrize("path", RECORDED, ids=[f"{p.parent.name}/{p.stem}" for p in RECORDED])
def test_recorded_fixture_replays_through_scenario_driver(path: Path, tmp_path: Path,
                                                          monkeypatch: pytest.MonkeyPatch):
    out = _replay(path, tmp_path, monkeypatch)
    assert out["summary"] == out["expected"]
    assert out["processes"] == len(load_recorded_group(path))
    assert out["elapsed"] < MAX_FIXTURE_SECONDS, f"{path.name}: replay took {out['elapsed']:.2f}s"


# --------------------------------------------------------------------------- format extensions

_HEAD = {"type": "transcript_start", "format": 1, "provider": "agy", "protocol": "stream-json",
         "scenario": "s", "version": "v", "stdin_framing": "none"}


def _text(header: Dict[str, Any], entries: List[Dict[str, Any]]) -> str:
    return "\n".join(json.dumps(r) for r in [header, *entries]) + "\n"


@pytest.mark.parametrize("summary, fragment", [
    ({"ok": True, "error": ""}, "summary must be an object with exactly"),
    ({"ok": "yes", "error": "", "action": None}, "summary.ok must be a boolean"),
    ({"ok": True, "error": None, "action": None}, "summary.error must be a string"),
    ({"ok": True, "error": "", "action": 1}, "summary.action must be a boolean or null"),
])
def test_summary_header_is_validated(summary: Dict[str, Any], fragment: str):
    with pytest.raises(TranscriptError, match=fragment):
        parse_transcript(_text({**_HEAD, "summary": summary}, [{"type": "runtime_exit"}]), source="t")


def test_expect_signal_validates_signal_name():
    with pytest.raises(TranscriptError, match="unknown signal name"):
        parse_transcript(_text(_HEAD, [{"type": "expect_signal", "signal": "SIGNOPE"},
                                       {"type": "runtime_exit"}]), source="t")


def test_expect_signal_blocks_until_signalled_then_continues(tmp_path: Path):
    tr = parse_transcript(_text(_HEAD, [
        {"type": "emit_inbound", "frame": {"event": "delta"}},
        {"type": "expect_signal", "signal": "SIGTERM"},
        {"type": "emit_inbound", "frame": {"event": "result", "status": "interrupted"}},
        {"type": "runtime_exit", "code": 1},
    ]), source="signal")
    factory = ReplayProcessFactory([tr])
    try:
        proc = factory.popen_class(["agy"], stdout=-1, stderr=-1)
        assert json.loads(proc.stdout.readline()) == {"event": "delta"}
        assert proc.poll() is None  # blocked at expect_signal, still alive
        proc.terminate()
        assert json.loads(proc.stdout.readline())["status"] == "interrupted"
        assert proc.wait(GUARD_TIMEOUT) == 1  # survived SIGTERM, exited by itself
        factory.assert_complete()
    finally:
        factory.close()


def test_expect_signal_rejects_outbound_before_the_signal():
    head = {**_HEAD, "stdin_framing": "lines"}
    tr = parse_transcript(_text(head, [{"type": "expect_signal"}, {"type": "runtime_exit"}]), source="sig2")
    factory = ReplayProcessFactory([tr], expect_timeout=GUARD_TIMEOUT)
    try:
        proc = factory.popen_class(["x"], stdin=-1, stdout=-1, text=True)
        proc.stdin.write('{"method": "unexpected"}\n')
        proc.stdin.flush()
        proc.wait(GUARD_TIMEOUT)
        assert any("expected the adapter to signal" in p for p in factory.problems())
    finally:
        factory.close()


def test_expected_frame_wins_over_ignore_outbound_and_duplicates_are_tolerated():
    head = {**_HEAD, "stdin_framing": "lines", "ignore_outbound": [{"method": "turn/interrupt"}]}
    tr = parse_transcript(_text(head, [
        {"type": "expect_outbound", "frame": {"id": {"$capture": "rq"}, "method": "turn/interrupt"}},
        {"type": "emit_inbound", "frame": {"id": {"$ref": "rq"}, "result": {}}},
        {"type": "runtime_exit", "trigger": "stdin_eof"},
    ]), source="dup")
    factory = ReplayProcessFactory([tr], expect_timeout=GUARD_TIMEOUT)
    try:
        proc = factory.popen_class(["codex"], stdin=-1, stdout=-1, text=True)
        proc.stdin.write('{"id": 7, "method": "turn/interrupt"}\n')
        proc.stdin.flush()
        assert json.loads(proc.stdout.readline()) == {"id": 7, "result": {}}  # recorded copy answered
        proc.stdin.write('{"id": 8, "method": "turn/interrupt"}\n')  # poll-loop re-send: tolerated
        proc.stdin.close()
        assert proc.wait(GUARD_TIMEOUT) == 0
        factory.assert_complete()
    finally:
        factory.close()


def test_recorder_marks_codex_interrupt_as_redundant_outbound():
    entries = [{"type": "expect_outbound", "frame": {"id": {"$capture": "r"}, "method": "turn/interrupt"}}]
    header: Dict[str, Any] = {}
    rr.tolerate_redundant_outbound(header, entries, "codex")
    assert header["ignore_outbound"] == [{"method": "turn/interrupt"}]
    other: Dict[str, Any] = {}
    rr.tolerate_redundant_outbound(other, [], "codex")
    rr.tolerate_redundant_outbound(other, entries, "opencode")
    assert other == {}


# --------------------------------------------------------------------------- minimization


def _minimize(provider: str, entries: List[Dict[str, Any]], argv: Optional[List[str]] = None):
    header = {"provider": provider, "protocol": "jsonrpc-stdio", "scenario": "s", "version": "v",
              "argv": argv or ["<bin>/x"]}
    return rr.minimize_transcript(header, entries, provider=provider)


def test_minimization_acp_keeps_parsed_shape_and_current_model():
    entries = [
        {"type": "expect_outbound", "frame": {"id": {"$capture": "req_1"}, "method": "session/new",
                                              "params": {"cwd": "<workspace>", "mcpServers": [{"name": "private"}]}}},
        {"type": "emit_inbound", "frame": {"id": {"$ref": "req_1"}, "result": {
            "sessionId": "s1",
            "models": {"currentModelId": "m-b", "availableModels": [{"modelId": "m-a"}, {"modelId": "m-b"}]},
            "modes": {"currentModeId": "build", "availableModes": [{"id": "build"}, {"id": "my-private-agent"}]},
            "configOptions": [
                {"id": "model", "category": "model", "currentValue": "m-b",
                 "options": [{"value": "m-a"}, {"value": "m-b"}]},
                {"id": "effort", "category": "thought_level", "currentValue": "high",
                 "options": [{"value": "low"}, {"value": "high"}]}],
            "_meta": {"antigravity": {"tier": {"name": "Paid Plan X", "id": "tier-x", "upgradeUri": "u"}}}}}},
        {"type": "emit_inbound", "frame": {"method": "session/update", "params": {"sessionId": "s1", "update": {
            "sessionUpdate": "available_commands_update",
            "availableCommands": [{"name": "my-skill", "description": "private"},
                                  {"name": "other", "description": "d", "input": {"hint": "x"}}]}}}},
    ]
    _, out, applied = _minimize("opencode", entries)
    assert out[0]["frame"]["params"]["mcpServers"] == {"$type": "array"}
    res = out[1]["frame"]["result"]
    assert res["models"] == {"currentModelId": "m-b", "availableModels": [{"modelId": "m-b"}]}
    assert res["modes"]["availableModes"] == [{"id": "build"}]
    assert res["configOptions"][0]["options"] == [{"value": "m-b"}]
    assert res["configOptions"][1]["options"] == [{"value": "low"}, {"value": "high"}]  # not a catalog
    assert res["_meta"]["antigravity"]["tier"] == {"name": "Synthetic Tier", "id": "synthetic-tier",
                                                   "upgradeUri": ""}
    commands = out[2]["frame"]["params"]["update"]["availableCommands"]
    assert [c["name"] for c in commands] == ["compact", "review"] and commands[1]["input"]
    assert "private" not in json.dumps(out) and "my-skill" not in json.dumps(out)
    assert applied["acp.available_commands"] == 1 and applied["config.mcp_servers.outbound"] == 1
    # The adapter's own parsers see the same semantics on the minimized frame.
    from concile.acp_adapter import AcpClient, _normalize_available_commands

    assert AcpClient._model_option(res) == ("model", "m-b")
    assert [c["name"] for c in _normalize_available_commands(commands)] == ["compact", "review"]


def test_minimization_codex_account_mcp_and_config_echo():
    entries = [
        {"type": "emit_inbound", "stream": "stderr", "raw": "WARN user (<home>/.codex/config.toml): `x` ignored"},
        {"type": "emit_inbound", "frame": {"method": "mcpServer/startupStatus/updated",
                                           "params": {"name": "secret_server", "status": "ready"}}},
        {"type": "emit_inbound", "frame": {"method": "account/rateLimits/updated", "params": {"rateLimits": {
            "primary": {"usedPercent": 97, "windowDurationMins": 300, "resetsAt": 1796889312},
            "credits": {"balance": "42.50"}, "planType": "pro"}}}},
        {"type": "emit_inbound", "frame": {"method": "remoteControl/status/changed",
                                           "params": {"installationId": "89ac0014-aaaa", "status": "disabled"}}},
    ]
    header, out, applied = _minimize("codex", entries,
                                     argv=["<bin>/codex", "-c", "mcp_servers.secret_server.enabled=false"])
    assert out[0]["raw"] == rr.SYNTHETIC_DIAGNOSTIC
    assert out[1]["frame"]["params"]["name"] == "mcp-1"
    assert header["argv"][2] == "mcp_servers.mcp-1.enabled=false"  # same alias as the frame
    limits = out[2]["frame"]["params"]["rateLimits"]
    assert limits == {"primary": {"usedPercent": 12, "windowDurationMins": 300, "resetsAt": 1800000000},
                      "credits": {"balance": "0"}, "planType": "plus"}
    assert out[3]["frame"]["params"]["installationId"] == rr.SYNTHETIC_ID
    assert "secret_server" not in json.dumps([header, out])
    assert set(applied) >= {"codex.config_echo", "codex.mcp_server_name", "account.rate_limits", "identity.id"}


def test_minimization_rules_are_provider_scoped():
    entries = [{"type": "emit_inbound", "stream": "stderr", "raw": "keep me"}]
    _, out, applied = _minimize("opencode", entries)
    assert out[0]["raw"] == "keep me" and applied == {}


# --------------------------------------------------------------------------- leak audit


@pytest.mark.parametrize("value, kind", [
    ("see /Users/alice/project/a.py", "absolute-path"),
    ("cwd=/home/bob", "absolute-path"),
    ("C:\\Users\\carol\\x", "windows-path"),
    ("slug -Users-alice-project", "home-slug"),
    ("mail dave@example.org now", "email"),
    # Built at runtime so repository secret scanners never see a token-shaped literal.
    (".".join(("eyJhbGciOiJIUzI1NiJ9", "eyJzdWIiOiIxMjMifQ", "c2lnbmF0dXJl")), "jwt"),
    ("blob QWxhZGRpbjpvcGVuIHNlc2FtZQ7aBcDeFgHiJkLmNoPqRsTuV", "long-token"),
    ("on build-host-42 today", "host-name"),
    ("owner alice wrote", "user-name"),
    ("uses the ProjectNebula plugin", "deny-term"),
])
def test_leak_audit_flags(value: str, kind: str):
    audit = rr.LeakAudit(host_names=["build-host-42"], user_names=["alice"], deny_terms=["projectnebula"])
    hits = audit.check_string(value)
    assert any(h.startswith(kind) for h in hits), (value, hits)


@pytest.mark.parametrize("value", [
    "<home>/.codex/sessions/2026/12/06/rollout-2026-12-06T18-15-56-01a24ada-6361-7c13-8df8-619aea8f7a60.jsonl",
    "<workspace>/src/main.py", "msg_0b8faf507158f9dc016b1535e758a887d0a979c30dd111cb83",
    "ses_db52369b4ffe8g92vFQY1RSH7t", "item/agentMessage/delta", "<tmp>/x", "alicewonderland",
])
def test_leak_audit_allows_placeholders_and_ids(value: str):
    audit = rr.LeakAudit(host_names=["build-host-42"], user_names=["alice"], deny_terms=[])
    assert audit.check_string(value) == []


def test_reprocess_fails_closed_and_writes_nothing(tmp_path: Path):
    src = tmp_path / "in.ndjson"
    src.write_text(_text({**_HEAD, "provider": "agy"}, [
        {"type": "emit_inbound", "frame": {"event": "init", "init": {"model": "m", "tools": ["a"]}}},
        {"type": "emit_inbound", "frame": {"event": "result", "note": "ProjectNebula"}},
        {"type": "runtime_exit"},
    ]), encoding="utf-8")
    (tmp_path / "in.log").write_text('{"summary": {"ok": true, "error": "", "action": null}}\n', encoding="utf-8")
    deny = tmp_path / "deny.txt"
    deny.write_text("# private\nprojectnebula\n", encoding="utf-8")
    out = tmp_path / "out" / "s.ndjson"
    rc = rr.main(["--reprocess", str(src), "--out", str(out), "--deny-file", str(deny)])
    assert rc == rr.EXIT_LEAK_AUDIT and not out.exists()
    deny.write_text("unrelated-term\n", encoding="utf-8")
    assert rr.main(["--reprocess", str(src), "--out", str(out), "--deny-file", str(deny)]) == 0
    tr = parse_transcript(out.read_text(encoding="utf-8"), source=str(out))
    assert tr.summary == {"ok": True, "error": "", "action": None}
    assert tr.entries[0]["frame"]["init"]["tools"] == ["run_command", "view_file", "write_to_file"]
    assert tr.header["metadata"]["driver"]["prompt"] == rr.SCENARIO_PROMPTS["simple_turn"]
