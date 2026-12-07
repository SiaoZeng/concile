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

Recordings that cannot replay against the CURRENT adapters are not edited to fit (that would fake
a provider session); they wait in `tests/replay/recorded_pending/` with the reason recorded in
`PENDING_RECORDINGS`, stay leak-audited, and are re-recorded (or moved back once the adapter change
they were recorded against is ported).

The recorder's native AGY ACP path (`agy_acp` = `AgyAdapter(prefer_acp=True).run_acp_turn` with the
lean GEMINI_HOME) has real recordings under `recorded/agy_acp/`; the hand-authored `fixtures/agy_acp/`
transcripts additionally cover continuations and steering, including a record -> write -> replay round trip.

The second half unit-tests the recorder's privacy pipeline (minimization table, leak audit) and
the `expect_signal` / `summary` format extensions it relies on.
"""

from __future__ import annotations

import importlib
import importlib.util
import json
import signal
import sys
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

import pytest

ROOT = Path(__file__).resolve().parents[1]
for _p in (ROOT, ROOT / "tests"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from concile.redaction import normalize_workspace_path

from replay.fake_popen import ReplayProcessFactory
from replay.gates import GateTimeout, ReplayGates
from replay.harness import isolate_env, make_stub_bin
from replay.transcript import (
    RECORDED_PENDING_DIR,
    Transcript,
    TranscriptError,
    list_recorded,
    load_fixture,
    load_recorded_group,
    parse_transcript,
)

MAX_FIXTURE_SECONDS = 2.0
# Failure guard only (a broken replay fails instead of hanging); never orders events.
GUARD_TIMEOUT = 20
SETTLE_LABEL = "replay:last_inbound"
RECORDED = list_recorded()
PENDING = list_recorded(RECORDED_PENDING_DIR)
EXPECTED_RECORDINGS = {
    "codex": {"simple_turn", "cancel_during_streaming", "steer"},
    # Re-recorded 2026-12-07 with the prompt as an NDJSON frame on stdin (task 3G, agy 1.5.25).
    "agy": {"simple_turn", "cancel_during_streaming"},
    # Un-parked by port task 1Ha (initialize advertises `clientCapabilities.elicitation`, opencode
    # steers via `_session/steering`). The two cancelled recordings carry the sota-1.2 summary text:
    # the recorder derives `summary.error` from Concile's own `TurnCancelledError`, which sota-1.2
    # localizes (`provider.cancelled`, "turn cancelled.") instead of the v1.x hard-coded
    # "turn cancelled (cancelled)"; their provider frames are unchanged (see each header `note`).
    "opencode": {"simple_turn", "cancel_during_streaming", "steer", "opencode_question"},
    # Re-recorded 2026-12-06 through the native path (AgyAdapter(prefer_acp=True), lean GEMINI_HOME).
    "agy_acp": {"simple_turn", "cancel_during_streaming", "hermes_continuation"},
    # Recorded 2026-12-06 after fresh CLI logins (pi/hermes via openai-codex gpt-6.2-sol).
    "pi": {"simple_turn", "cancel_during_streaming", "steer"},
    "claude": {"simple_turn", "cancel_during_streaming"},
    "hermes": {"simple_turn", "cancel_during_streaming"},
    # Recorded 2026-12-06 with the configured Hermes default model (model id aliased by the recorder).
    "hermes_acp": {"simple_turn", "cancel_during_streaming", "hermes_continuation"},
}
# Real recordings that do not represent a current Concile path are parked in recorded_pending/
# instead of being edited (see module doc), each with its reason here.
PENDING_RECORDINGS: Dict[str, str] = {}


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


StopPin = Callable[[Callable[[str], bool], ReplayProcessFactory], Callable[[str], bool]]


def _replay(path: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, hold_after: Optional[int] = None,
            pin_stop: Optional[StopPin] = None) -> Dict[str, Any]:
    """Replay one recording through the scenario driver.

    `hold_after` (1-based entry number) holds the first ``emit_inbound`` after that entry until the
    scenario's Stop returned; `pin_stop(cancel, factory)` returns the Stop the scenario driver calls.
    """
    isolate_env(monkeypatch, tmp_path)
    ws = tmp_path / "ws"
    ws.mkdir()
    workspace = normalize_workspace_path(str(ws))
    group = load_recorded_group(path)
    primary = group[0]
    label = _label_last_inbound(primary)
    gates = ReplayGates()
    held = None
    if hold_after is not None:
        entry = next(e for e in primary.entries[hold_after:] if e["type"] == "emit_inbound")
        held = entry.setdefault("label", "replay:held_until_stop")
        gates.add_gate(held)
    factory = ReplayProcessFactory(group, gates=gates, placeholders={"<workspace>": workspace})
    factory.install(monkeypatch, importlib.import_module(rr.MODULE_BY_PROVIDER[primary.provider]))
    binary = make_stub_bin(tmp_path / "bin", rr.BINARY_BY_PROVIDER[primary.provider])
    driver = primary.header["metadata"]["driver"]
    started = time.monotonic()
    try:
        adapter = rr.build_adapter(primary.provider, binary, data_dir=tmp_path / "data")
        if pin_stop is not None:
            adapter.cancel = pin_stop(adapter.cancel, factory)
        if held is not None:
            stop = adapter.cancel

            def _stop_then_release(key: str, _stop: Callable[[str], bool] = stop, _held: str = held) -> bool:
                try:
                    return _stop(key)
                finally:
                    gates.release(_held)

            adapter.cancel = _stop_then_release
        summary = rr.run_scenario(
            adapter, primary.provider, primary.scenario,
            prompt=driver["prompt"].replace("<workspace>", workspace), workspace=workspace,
            model=driver["model"], access_mode=driver["access_mode"], timeout=GUARD_TIMEOUT,
            steer_text=driver["steer_text"], provider_options=driver.get("provider_options") or {},
            settle=(lambda: _settle(factory, label)) if label else None,
        )
        factory.assert_complete()
        elapsed = time.monotonic() - started
    finally:
        factory.close()
    return {"summary": rr.summary_with_placeholders(summary, {"<workspace>": workspace}),
            "expected": primary.summary, "elapsed": elapsed, "processes": len(factory.processes),
            "argv": [[a.replace(workspace, "<workspace>") for a in proc.argv[1:]] for proc in factory.processes]}


# --------------------------------------------------------------------------- recorded fixtures


def test_recorded_fixture_inventory_and_metadata():
    found: Dict[str, set] = {}
    for path in RECORDED:
        tr = load_recorded_group(path)[0]
        assert tr.provider == path.parent.name and tr.scenario == path.stem, path
        assert tr.summary is not None, f"{path}: header summary missing"
        meta = tr.header["metadata"]
        base = {"prompt", "model", "access_mode", "steer_text"}
        # `provider_options` (e.g. Hermes `hermes_provider`) exists only in recordings made after it was added.
        assert set(meta["driver"]) in (base, base | {"provider_options"}), path
        assert isinstance(meta["driver"].get("provider_options", {}), dict), path
        # The recorder always writes `minimized` (rule -> count); it is empty when nothing needed replacing.
        assert isinstance(meta.get("minimized"), dict), f"{path}: not processed by the recorder's minimization"
        found.setdefault(tr.provider, set()).add(tr.scenario)
    for provider, scenarios in EXPECTED_RECORDINGS.items():
        assert scenarios <= found.get(provider, set()), (provider, found.get(provider))


def test_pending_recordings_are_inventoried_with_a_reason():
    found = {f"{p.parent.name}/{p.stem}" for p in PENDING}
    assert found == set(PENDING_RECORDINGS), "every parked recording needs a documented reason (and vice versa)"
    assert not found & {f"{p.parent.name}/{p.stem}" for p in RECORDED}


@pytest.mark.parametrize("path", RECORDED + PENDING, ids=[f"{p.parent.parent.name}/{p.parent.name}/{p.stem}"
                                                          for p in RECORDED + PENDING])
def test_recorded_fixture_passes_leak_audit(path: Path):
    # Machine-independent rules only: host/user names are checked on the recording machine at
    # record/reprocess time; on a CI host they would match ordinary words (e.g. a user "runner").
    audit = rr.LeakAudit(host_names=[], user_names=[])
    for transcript_path in sorted(path.parent.glob(f"{path.stem}*.ndjson")):
        text = transcript_path.read_text(encoding="utf-8")
        assert audit.scan_text(text, str(transcript_path.relative_to(path.parent.parent))) == []


@pytest.mark.parametrize("path", RECORDED, ids=[f"{p.parent.name}/{p.stem}" for p in RECORDED])
def test_recorded_fixture_replays_through_scenario_driver(path: Path, tmp_path: Path,
                                                          monkeypatch: pytest.MonkeyPatch):
    out = _replay(path, tmp_path, monkeypatch)
    group = load_recorded_group(path)
    assert out["summary"] == out["expected"]
    assert out["processes"] == len(group)
    if group[0].protocol == "stream-json":
        # A one-shot CLI's whole request is its argv: the recording is only valid for the current
        # adapter if it launches the CLI exactly as recorded (flags, model, permissions, prompt).
        assert out["argv"] == [tr.header["argv"][1:] for tr in group]
    assert out["elapsed"] < MAX_FIXTURE_SECONDS, f"{path.name}: replay took {out['elapsed']:.2f}s"


# --------------------------------------------------------------------------- Stop interleavings (one-shot CLIs)

# One process per turn, stopped by a signal (`ProcessTable.cancel`): the 1-based entry of the first
# streamed text delta, after which the scenario driver sends Stop.
ONE_SHOT_STOP_AFTER_ENTRY = {"agy": 5, "claude": 7, "hermes": 7}


def _cancel_recording(provider: str) -> Path:
    return next(p for p in RECORDED if p.parent.name == provider and p.stem == "cancel_during_streaming")


def test_one_shot_stop_trigger_table_matches_the_recordings():
    for provider, number in ONE_SHOT_STOP_AFTER_ENTRY.items():
        primary = load_recorded_group(_cancel_recording(provider))[0]
        assert primary.protocol == "stream-json", provider
        entry = primary.entries[number - 1]
        assert entry["type"] == "emit_inbound" and '"text' in json.dumps(entry.get("frame")), (provider, entry)


@pytest.mark.parametrize("provider", sorted(ONE_SHOT_STOP_AFTER_ENTRY))
def test_one_shot_stop_after_the_cli_went_quiet_is_a_cancellation(provider: str, tmp_path: Path,
                                                                    monkeypatch: pytest.MonkeyPatch):
    # Pinned "slow Stop" (the load-dependent flake): Stop reaches the adapter only once the fake CLI can do
    # nothing more by itself. A recording whose CLI printed its interrupted result without having
    # received the Stop (no `expect_signal`) exits first here, and Stop then finds no process.
    def _late(cancel: Callable[[str], bool], factory: ReplayProcessFactory) -> Callable[[str], bool]:
        def _cancel(key: str) -> bool:
            factory.wait_spawned(1, timeout=GUARD_TIMEOUT).wait_quiescent(GUARD_TIMEOUT)
            return cancel(key)
        return _cancel

    out = _replay(_cancel_recording(provider), tmp_path, monkeypatch, pin_stop=_late)
    assert out["summary"] == out["expected"]


@pytest.mark.parametrize("provider", sorted(ONE_SHOT_STOP_AFTER_ENTRY))
def test_one_shot_stop_before_the_cli_wrote_its_next_frame_is_a_cancellation(provider: str, tmp_path: Path,
                                                                             monkeypatch: pytest.MonkeyPatch):
    # Pinned "fast Stop": the CLI's next inbound frame is held until the Stop returned.
    out = _replay(_cancel_recording(provider), tmp_path, monkeypatch,
                  hold_after=ONE_SHOT_STOP_AFTER_ENTRY[provider])
    assert out["summary"] == out["expected"]


def test_recorder_captures_the_stop_signal_of_a_one_shot_cli(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    # The Stop of every stream-json CLI is `ProcessTable.cancel` -> `terminate_tree` in the shared one-shot
    # transport (task 3G), and os.killpg bypasses `Popen.send_signal`. Unless the recorder hooks that module,
    # a Stop the CLI survives is missing from the transcript, whose replay then lets the CLI print its
    # interrupted result before the Stop arrives (the agy re-recording that made cancel replays flaky).
    from concile.providers.transport import oneshot

    isolate_env(monkeypatch, tmp_path)
    ws = tmp_path / "ws"
    ws.mkdir()
    workspace = normalize_workspace_path(str(ws))
    source = load_recorded_group(_cancel_recording("claude"))  # the CLI survives SIGTERM (`expect_signal`)
    factory = ReplayProcessFactory(source, placeholders={"<workspace>": workspace})
    module = importlib.import_module(rr.MODULE_BY_PROVIDER["claude"])

    def _killpg(proc: Any, *_args: Any, **_kwargs: Any) -> bool:
        type(proc).send_signal(proc, signal.SIGTERM)  # like os.killpg: past the Popen object's send_signal
        return True

    # Registered before `install()` replaces them, so monkeypatch restores the real attributes afterwards.
    monkeypatch.setattr(oneshot, "terminate_tree", _killpg)
    monkeypatch.setattr(module, "subprocess", module.subprocess)
    binary = make_stub_bin(tmp_path / "bin", "claude")
    recorder = rr.Recorder(provider="claude", scenario="cancel_during_streaming", workspace=workspace,
                           home=str(tmp_path / "home"), binaries=[binary], popen_impl=factory.popen_class)
    recorder.install(module)
    driver = source[0].header["metadata"]["driver"]
    try:
        summary = rr.run_scenario(rr.build_adapter("claude", binary, data_dir=tmp_path / "data"), "claude",
                                  "cancel_during_streaming", prompt=driver["prompt"], workspace=workspace,
                                  model=driver["model"], access_mode=driver["access_mode"], timeout=GUARD_TIMEOUT,
                                  steer_text=driver["steer_text"])
        recorder.wait_all()
        factory.assert_complete()
    finally:
        factory.close()
    assert summary == source[0].summary
    _header, entries = recorder.build(recorder.recordings[0])
    types = [e["type"] for e in entries]
    assert types.count("expect_signal") == 1
    assert entries[types.index("expect_signal")] == {"type": "expect_signal", "signal": "SIGTERM"}
    assert "emit_inbound" in types[types.index("expect_signal"):]


# --------------------------------------------------------------------------- native AGY ACP recorder path


def _agy_acp_driver(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, transcripts: List[Transcript], scenario: str,
                    *, prompt: str, steer_text: str = rr.STEER_TEXT, recorder: Any = None) -> Dict[str, Any]:
    """Run the recorder's `agy_acp` scenario driver against transcript-driven fake `agy acp` processes."""
    isolate_env(monkeypatch, tmp_path)
    ws = tmp_path / "ws"
    ws.mkdir(exist_ok=True)
    workspace = normalize_workspace_path(str(ws))
    factory = ReplayProcessFactory(transcripts, placeholders={"<workspace>": workspace})
    module = importlib.import_module(rr.MODULE_BY_PROVIDER["agy_acp"])
    if recorder is None:
        factory.install(monkeypatch, module)
    else:
        recorder._popen_impl = factory.popen_class
        monkeypatch.setattr(module, "subprocess", rr.RecordingSubprocessModule(recorder))
    binary = make_stub_bin(tmp_path / "bin", rr.BINARY_BY_PROVIDER["agy_acp"])
    try:
        adapter = rr.build_adapter("agy_acp", binary, data_dir=tmp_path / "data")
        summary = rr.run_scenario(adapter, "agy_acp", scenario, prompt=prompt, workspace=workspace, model=None,
                                  access_mode="full-access", timeout=GUARD_TIMEOUT, steer_text=steer_text)
        factory.assert_complete()
    finally:
        factory.close()
    return {"summary": summary, "factory": factory, "workspace": workspace}


def test_recorder_builds_the_native_agy_acp_adapter(tmp_path: Path):
    from concile.agy_adapter import AgyAdapter

    adapter = rr.build_adapter("agy_acp", make_stub_bin(tmp_path / "bin", "agy"), data_dir=tmp_path / "data")
    assert isinstance(adapter, AgyAdapter) and adapter.supports_acp_transport
    assert rr.MODULE_BY_PROVIDER["agy_acp"] == "concile.providers.acp.adapter"  # AcpClient spawns there
    with pytest.raises(ValueError, match="data_dir"):
        rr.build_adapter("agy_acp", "agy")


@pytest.mark.parametrize("scenario, fixture, steer_text, action", [
    ("simple_turn", "simple_turn", rr.STEER_TEXT, None),
    ("steer", "steer_with_prompt", "Focus on tests", True),
])
def test_agy_acp_scenario_driver_runs_the_native_acp_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                          scenario: str, fixture: str, steer_text: str,
                                                          action: Optional[bool]):
    tr = load_fixture("agy_acp", fixture)
    prompt = next(e["frame"]["params"]["prompt"][0]["text"] for e in tr.entries
                  if e["type"] == "expect_outbound" and e.get("label") == "session_prompt")
    out = _agy_acp_driver(tmp_path, monkeypatch, [tr], scenario, prompt=prompt, steer_text=steer_text)
    assert out["summary"] == {"ok": True, "error": "", "action": action}
    assert out["factory"].processes[0].env_markers["GEMINI_HOME"] == str(tmp_path / "data" / "agy-lean-gemini")


def test_agy_acp_recording_round_trip_is_scrubbed_and_replayable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    recorder = rr.Recorder(provider="agy_acp", scenario="simple_turn", workspace=None, home=str(tmp_path / "h"),
                           binaries=[str(tmp_path / "bin" / "agy")], cli_version="agy 1.5.2-test")
    recorder.scrub = rr.Scrubber(workspace=str(tmp_path / "ws"), home=str(tmp_path / "h"),
                                 binaries=[str(tmp_path / "bin" / "agy")], tmp_dirs=[str(tmp_path)], host_names=[])
    first = _agy_acp_driver(tmp_path, monkeypatch, [load_fixture("agy_acp", "simple_turn")], "simple_turn",
                            prompt="Say hello", recorder=recorder)
    assert first["summary"] == {"ok": True, "error": "", "action": None}
    recorder.wait_all(GUARD_TIMEOUT)
    driver = rr.driver_params("simple_turn", prompt="Say hello")
    out = recorder.write(tmp_path / "rec" / "agy_acp" / "simple_turn.ndjson", summary=first["summary"], driver=driver,
                         audit=rr.LeakAudit(host_names=[], user_names=[]))[0]
    text = out.read_text(encoding="utf-8")
    assert str(tmp_path) not in text
    recorded = parse_transcript(text, source=str(out))
    assert recorded.header["argv"] == ["<bin>/agy", "acp", "--gemini-dir", "<tmp>/data/agy-lean-gemini",
                                       "--app-data-dir", "antigravity-cli"]
    assert recorded.entries[-1] == {"type": "runtime_exit", "trigger": "stdin_eof", "code": 0}
    # The written recording replays through the same driver with the same outcome.
    replay_tmp = tmp_path / "replay"
    replay_tmp.mkdir()
    again = _agy_acp_driver(replay_tmp, monkeypatch, [recorded], "simple_turn", prompt="Say hello")
    assert again["summary"] == recorded.summary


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


def test_minimization_acp_keeps_parsed_shape_and_aliases_current_model():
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
    # The catalog is reduced to the current model, whose id can name a private endpoint/router: it is
    # aliased consistently (same raw id -> same alias in every frame), so replay semantics stay intact.
    assert res["models"] == {"currentModelId": "model-1", "availableModels": [{"modelId": "model-1"}]}
    assert res["modes"]["availableModes"] == [{"id": "build"}]
    assert res["configOptions"][0]["currentValue"] == "model-1"
    assert res["configOptions"][0]["options"] == [{"value": "model-1"}]
    assert res["configOptions"][1]["options"] == [{"value": "low"}, {"value": "high"}]  # not a catalog
    assert res["configOptions"][1]["currentValue"] == "high"  # only the model option is aliased
    assert res["modes"]["currentModeId"] == "build"
    assert res["_meta"]["antigravity"]["tier"] == {"name": "Synthetic Tier", "id": "synthetic-tier",
                                                   "upgradeUri": ""}
    commands = out[2]["frame"]["params"]["update"]["availableCommands"]
    assert [c["name"] for c in commands] == ["compact", "review"] and commands[1]["input"]
    assert "private" not in json.dumps(out) and "my-skill" not in json.dumps(out)
    assert applied["acp.available_commands"] == 1 and applied["config.mcp_servers.outbound"] == 1
    assert applied["acp.model_identity"] >= 2
    assert "m-b" not in json.dumps(res)
    # The adapter's own parsers see the same semantics on the minimized frame.
    from concile.providers.acp.adapter import AcpClient
    from concile.providers.acp.wire import normalize_available_commands

    assert AcpClient._model_option(res) == ("model", "model-1")
    assert [c["name"] for c in normalize_available_commands(commands)] == ["compact", "review"]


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
