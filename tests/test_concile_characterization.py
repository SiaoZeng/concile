"""Golden characterization of `ConcileOrchestrator.send_message` (wave 0 safety net for wave 4).

Each scenario drives the real orchestrator, event log and ledger (temp SQLite) with gate-driven
fake adapters (`tests/replay/fake_provider.py`) and compares a normalized snapshot of everything
that was persisted (events, run + seat states, interactions) plus what each adapter received
(prompt, model, access mode, callbacks) with `tests/replay/golden/<scenario>.json`.

A diff means observable behavior changed. If the change is intended, regenerate with
``CONCILE_UPDATE_GOLDEN=1 uv run --with pytest pytest tests/test_concile_characterization.py``
and review the golden diff in the commit. Interleavings are forced with `ReplayGates`; no sleeps.
"""

from __future__ import annotations

import json
import os
import select
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

ROOT = Path(__file__).resolve().parents[1]
for _p in (ROOT, ROOT / "tests"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from concile.dispatch_models import SendRequest
from concile.event_log import EventLog
from concile.orchestrator import ConcileOrchestrator
from concile.redaction import normalize_workspace_path

from replay.fake_provider import ScriptedProvider, scripted_providers
from replay.gates import ReplayGates, join_thread
from replay.normalize import Normalizer, compare_golden, snapshot_events, snapshot_run

SEND_WAIT = 60  # send_message(wait_seconds=...) blocks on the run's done event; this is only a guard
_DISPATCH_EXTRAS = ("live_steered", "queued_guidance", "autopilot")


def _seat(handle: str, provider: str, model: str, access: str = "full-access") -> Dict[str, Any]:
    return {"handle": handle, "provider": provider, "label": handle.capitalize(), "model": model,
            "effort": "medium", "access_mode": access, "enabled": True}


class Harness:
    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, gates: Optional[List[str]] = None,
                 serial_writers: bool = False, seats: Optional[List[Dict[str, Any]]] = None,
                 auto_mode: str = "off", auto_max_rounds: int = 12) -> None:
        monkeypatch.setenv("CONCILE_DATA_DIR", str(tmp_path / "data"))
        monkeypatch.setenv("CONCILE_LANG", "en")  # goldens contain localized notes
        for var in ("CONCILE_TURN_TIMEOUT", "CONCILE_TURN_MAX_TIMEOUT", "CONCILE_IDLE_TIMEOUT", "CONCILE_GOAL_TIMEOUT"):
            monkeypatch.delenv(var, raising=False)
        ws = tmp_path / "ws"
        ws.mkdir()
        self.workspace = normalize_workspace_path(str(ws))
        self.gates = ReplayGates(gates or [])
        self.providers: Dict[str, ScriptedProvider] = scripted_providers(self.gates)
        self.log = EventLog(db_path=tmp_path / "concile.db")
        self.orch = ConcileOrchestrator(event_log=self.log, **self.providers)
        self.interactions: List[str] = []
        self._send_threads: List[threading.Thread] = []
        room = self.log.create_room(
            title="Characterization",
            workspace_path=self.workspace,
            seat_configs=seats
            or [_seat("codex", "codex", "gpt-6.2-sol"), _seat("pi", "pi", "anthropic/claude-sonnet-4-5")],
            default_access_mode="read-only",
            serial_writers=serial_writers,
            auto_mode=auto_mode,
            auto_max_rounds=auto_max_rounds,
        )
        self.room_id = room["room_id"]
        self.norm = Normalizer(paths={self.workspace: "<workspace>", str(tmp_path): "<tmp>"})

        # Instrument persistence hooks (instance attributes only) so tests can wait on them.
        orig_append = self.log.append_event
        counts: Dict[str, int] = {}
        counts_lock = threading.Lock()

        def _mark_counted(label: str) -> None:
            # `<label>` once, plus `<label>#<n>` for the n-th occurrence (multi-round scenarios).
            with counts_lock:
                counts[label] = counts.get(label, 0) + 1
                n = counts[label]
            self.gates.mark(label)
            self.gates.mark(f"{label}#{n}")

        def _append_event(*args: Any, **kwargs: Any) -> Dict[str, Any]:
            ev = orig_append(*args, **kwargs)
            _mark_counted(f"event:{ev.get('author_seat')}:{ev.get('kind')}")
            _mark_counted(f"event:{ev.get('author_seat')}")
            meta = ev.get("metadata") if isinstance(ev.get("metadata"), dict) else {}
            if meta.get("reason_code"):
                # Autopilot notes (`waiting_inflight`, `rolling_work`, `quorum_done`, ...).
                _mark_counted(f"note:{meta['reason_code']}")
            return ev

        monkeypatch.setattr(self.log, "append_event", _append_event)
        orig_finish = self.log.finish_run

        def _finish_run(*args: Any, **kwargs: Any) -> Any:
            out = orig_finish(*args, **kwargs)
            _mark_counted("run_finished")
            return out

        monkeypatch.setattr(self.log, "finish_run", _finish_run)
        orig_project = self.log.build_projection
        projections: Dict[str, int] = {}

        def _build_projection(*args: Any, **kwargs: Any) -> Dict[str, Any]:
            # Gate `project:<seat>#<n>` (the seat's n-th prompt projection) pins WHEN a seat's prompt is built
            # relative to its peers' replies; it blocks only if a scenario registered it.
            seat = str(kwargs.get("target_seat") or "")
            with counts_lock:
                projections[seat] = projections.get(seat, 0) + 1
                n = projections[seat]
            self.gates.before(f"project:{seat}#{n}")
            return orig_project(*args, **kwargs)

        monkeypatch.setattr(self.log, "build_projection", _build_projection)
        orig_create = self.orch.ledger.create_interaction

        def _create_interaction(*args: Any, **kwargs: Any) -> Dict[str, Any]:
            inter = orig_create(*args, **kwargs)
            self.interactions.append(inter["interaction_id"])
            self.gates.mark("interaction_created")
            return inter

        monkeypatch.setattr(self.orch.ledger, "create_interaction", _create_interaction)

    def send_async(self, prompt: str, **kwargs: Any) -> Dict[str, Any]:
        box: Dict[str, Any] = {}

        def _run() -> None:
            try:
                box["result"] = self.orch.send_message(SendRequest(room_id=self.room_id, prompt=prompt,
                                                                   wait_seconds=SEND_WAIT, **kwargs))
            except BaseException as exc:  # noqa: BLE001 - re-raised in the test thread
                box["error"] = exc

        box["thread"] = threading.Thread(target=_run, daemon=True, name="characterization-send")
        self._send_threads.append(box["thread"])
        box["thread"].start()
        return box

    @staticmethod
    def finish(box: Dict[str, Any]) -> Dict[str, Any]:
        join_thread(box["thread"], "send_message")
        if "error" in box:
            raise box["error"]
        return box["result"]

    def _run_ids(self, dispatched: List[Dict[str, Any]], events: List[Dict[str, Any]], all_runs: bool) -> List[str]:
        """Dispatched runs, plus (all_runs) every run an event references, in first-reference order."""
        ids = [str(d["run_id"]) for d in dispatched if d.get("run_id")]
        if all_runs:
            ids += [str(e["metadata"]["run_id"]) for e in events
                    if isinstance(e.get("metadata"), dict) and e["metadata"].get("run_id")]
        return list(dict.fromkeys(ids))

    def control_plane(self) -> Dict[str, Any]:
        """Settled control plane after the scenario: every effect (sorted, order-free) and the leases still held."""
        with self.log._read() as conn:
            effects = [[str(r[0]), str(r[1] or ""), str(r[2]), str(r[3] or "")] for r in conn.execute(
                "SELECT kind, seat_handle, status, error FROM effects WHERE room_id = ? ORDER BY created_at",
                (self.room_id,))]
            # A released lease keeps its row with an empty owner; the process's `owner:` lease lives until close().
            leases = sorted(str(r[0]).split(":", 1)[0] for r in conn.execute(
                "SELECT lease_key FROM seat_leases WHERE owner_id != ''"))
        # Normalized after the rest of the snapshot (alias numbering follows the events), then sorted: the
        # creation order of parallel seats' effects is not part of the contract.
        return {"effects": sorted(self.norm.value(effects)), "leases_held": leases}

    def snapshot(self, dispatched: List[Dict[str, Any]], *, all_runs: bool = False,
                 control_plane: bool = False) -> Dict[str, Any]:
        events = self.log.list_events(self.room_id)
        runs = [self.log.get_run(rid) for rid in self._run_ids(dispatched, events, all_runs)]
        for run in runs:
            assert run is not None and run["status"] != "running", f"run still running: {run}"
        interactions = self.orch.ledger.list_pending_interactions(self.room_id, include_terminal=True)
        snap = {
            "dispatch": [self.norm.value({
                **{k: d.get(k) for k in ("run_id", "round_id", "targets", "question_event_id")},
                # Pre-dispatch routing outcomes (live-steer, queued guidance) and the Autopilot summary.
                **{k: d[k] for k in _DISPATCH_EXTRAS if d.get(k) is not None},
            }) for d in dispatched],
            "events": snapshot_events(self.norm, events),
            "runs": [snapshot_run(self.norm, r) for r in runs],
            "interactions": [self.norm.value({
                "interaction_id": it.get("interaction_id"),
                "kind": it.get("kind"),
                "status": it.get("status"),
                "seat_handle": it.get("seat_handle"),
                "provider_request_id": it.get("provider_request_id"),
                "method": (it.get("payload") or {}).get("method"),
                "params": (it.get("payload") or {}).get("params"),
                "decision": (it.get("response") or {}).get("decision"),
            }) for it in interactions],
            "adapter_calls": {name: self.norm.value(p.calls) for name, p in sorted(self.providers.items()) if p.calls},
            "adapter_side_effects": {name: self.norm.value({"cancel_keys": p.cancel_keys, "steers": p.steers,
                                                            "decisions": p.decisions})
                                     for name, p in sorted(self.providers.items())
                                     if p.cancel_keys or p.steers or p.decisions},
        }
        if control_plane:
            snap["control_plane"] = self.control_plane()
        return snap

    def close(self) -> None:
        self.gates.abort()
        for p in self.providers.values():
            p.close()
        self.orch.close()
        # A failed scenario may leave send_message running; join it so no thread outlives the test.
        for thread in self._send_threads:
            join_thread(thread, "send_message (teardown)")
        self.log.close()


@pytest.fixture
def harness_factory(tmp_path, monkeypatch):
    made: List[Harness] = []

    def _make(**kwargs: Any) -> Harness:
        h = Harness(tmp_path, monkeypatch, **kwargs)
        made.append(h)
        return h

    yield _make
    for h in made:
        h.close()


# --------------------------------------------------------------------------- scenarios


def test_send_message_one_seat(harness_factory):
    h = harness_factory()
    out = h.orch.send_message(SendRequest(room_id=h.room_id, prompt="@codex Say hello", wait_seconds=SEND_WAIT))
    assert out["run"]["status"] == "completed"
    compare_golden("send_message_one_seat", h.snapshot([out]))


def test_send_message_two_seats_parallel(harness_factory):
    h = harness_factory(gates=["codex:before_return", "pi:before_return"])
    box = h.send_async("@codex @pi Compare both approaches")
    # Both adapters are inside run_turn at the same time => the run is parallel.
    h.gates.wait_reached("codex:before_return")
    h.gates.wait_reached("pi:before_return")
    # Fix the persistence order (codex first) so the golden event sequence is deterministic.
    h.gates.release("codex:before_return")
    h.gates.wait_passed("event:codex:proposal")
    h.gates.release("pi:before_return")
    out = h.finish(box)
    assert out["run"]["status"] == "completed"
    compare_golden("send_message_two_seats_parallel", h.snapshot([out]))


def test_send_message_serial_writers(harness_factory):
    h = harness_factory(serial_writers=True, gates=["codex:before_return"])
    box = h.send_async("@codex @pi Implement the parser")
    h.gates.wait_reached("codex:before_return")
    assert not h.gates.passed("pi:entered"), "serial writers must not start @pi while @codex runs"
    h.gates.release("codex:before_return")
    out = h.finish(box)
    assert out["run"]["status"] == "completed"
    # Serial: @pi starts only after @codex returned. (Its prompt content is pinned by the golden;
    # currently the same-round @codex reply is NOT projected into @pi's prompt.)
    hist = h.gates.history
    assert hist.index("passed:codex:returning") < hist.index("passed:pi:entered")
    compare_golden("send_message_serial_writers", h.snapshot([out]))


def test_send_message_cancel_during_streaming(harness_factory):
    h = harness_factory()
    h.providers["codex"].script("stream_until_cancel")
    box = h.send_async("@codex Write a long report")
    h.gates.wait_passed("codex:streaming")
    stopped = h.orch.stop_room_run(h.room_id)
    out = h.finish(box)
    assert stopped["stopped"] == ["codex"]
    assert out["run"]["status"] == "cancelled"
    compare_golden("send_message_cancel_during_streaming", h.snapshot([out]))


def test_send_message_steer(harness_factory):
    h = harness_factory(gates=["codex:before_return"])
    h.providers["codex"].script("wait_steer")
    box = h.send_async("@codex Refactor the module")
    h.gates.wait_passed("codex:streaming")
    steer = h.orch.steer_seat(h.room_id, "Focus on the parser", seat_handle="codex")
    assert steer["ok"] is True
    h.gates.release("codex:before_return")  # steer note is persisted before the reply
    out = h.finish(box)
    assert out["run"]["status"] == "completed"
    compare_golden("send_message_steer", h.snapshot([out]))


def test_send_message_approval(harness_factory):
    h = harness_factory(gates=["codex:before_return"])
    h.providers["codex"].script("approval")
    box = h.send_async("@codex Run the test suite")
    h.gates.wait_passed("interaction_created")
    pending = h.orch.ledger.list_pending_interactions(h.room_id)
    assert [p["interaction_id"] for p in pending] == h.interactions
    h.orch.resolve_interaction(h.room_id, h.interactions[0], decision="approve")
    # resolve_interaction wakes the provider before it appends its note; hold the reply until then.
    h.gates.release("codex:before_return")
    out = h.finish(box)
    assert out["run"]["status"] == "completed"
    assert h.providers["codex"].decisions == [{"decision": "approve"}]
    compare_golden("send_message_approval", h.snapshot([out]))


def test_send_message_discuss(harness_factory):
    h = harness_factory(gates=["codex:before_return", "pi:before_return"])
    box = h.send_async("/discuss Which storage engine should we use?")
    h.gates.wait_reached("codex:before_return")
    h.gates.wait_reached("pi:before_return")
    h.gates.release("codex:before_return")
    h.gates.wait_passed("event:codex")  # discuss replies are persisted as `critique`
    h.gates.release("pi:before_return")
    out = h.finish(box)
    assert out["run"]["mode"] == "discuss"
    compare_golden("send_message_discuss", h.snapshot([out]))


def test_send_message_live_steer_one_busy_seat(harness_factory):
    """A targeted chat message to the ONE seat that is busy is routed to `steer_seat` (no second run)."""
    h = harness_factory(gates=["codex:before_return"])
    h.providers["codex"].script("wait_steer")
    box = h.send_async("@codex Refactor the module")
    h.gates.wait_passed("codex:streaming")
    steered = h.orch.send_message(SendRequest(room_id=h.room_id, prompt="@codex Focus on the parser", wait_seconds=SEND_WAIT))
    assert steered.get("live_steered") is True
    h.gates.release("codex:before_return")
    out = h.finish(box)
    assert out["run"]["status"] == "completed"
    assert steered["run_id"] == out["run_id"]
    assert len(h.providers["codex"].calls) == 1
    compare_golden("send_message_live_steer_one_busy_seat", h.snapshot([out, steered]))


def test_send_message_btw_sidecar_while_seat_busy(harness_factory):
    """`/btw` to a busy seat whose read-only mode is enforced runs as a stateless sidecar turn."""
    h = harness_factory(gates=["codex:hold"],
                        seats=[_seat("codex", "codex", "gpt-6.2-sol", access="read-only"),
                               _seat("pi", "pi", "anthropic/claude-sonnet-4-5")])
    codex = h.providers["codex"]
    codex.script("reply", text="Main review answer", gate="codex:hold")
    codex.script("reply", text="parse() returns an AST")
    box = h.send_async("@codex Review the module")
    h.gates.wait_reached("codex:hold")
    side = h.orch.send_message(SendRequest(room_id=h.room_id, prompt="@codex /btw What does parse() return?",
                               wait_seconds=SEND_WAIT))
    # The sidecar finished while the main turn is still held at its gate.
    assert h.gates.passed("codex:returning#2") and not h.gates.passed("codex:returning#1")
    h.gates.release("codex:hold")
    out = h.finish(box)
    assert out["run"]["status"] == "completed" and side["run"]["status"] == "completed"
    assert [c["mode"] for c in codex.calls] == ["reply", "reply"]
    compare_golden("send_message_btw_sidecar", h.snapshot([out, side]))


def test_send_message_autopilot_rolling_wave_two_seats(harness_factory):
    """Autopilot `complete` with two seats: @codex rolls into wave 2 while @pi is still in flight.

    Sequence forced by gates: wave 1 @codex `continue` (rolling_work → wave 2 for @codex only),
    wave 2 @codex `done` (waiting_inflight on @pi), then @pi returns `done` and the late result is
    synced before quorum. The coalescing grace window is disabled so no wall-clock timing decides
    which completions share a batch.
    """
    h = harness_factory(gates=["pi:hold"], auto_mode="complete", auto_max_rounds=5)
    h.orch.autopilot.rolling_grace_s = 0.0
    codex, pi = h.providers["codex"], h.providers["pi"]
    done = '[CONCILE_STATUS status=done reason="{}"]'
    codex.default_text = "Synced.\n" + done.format("late result integrated")
    pi.default_text = "Synced.\n" + done.format("late result integrated")
    codex.script("reply", text='Parser drafted.\n[CONCILE_STATUS status=continue reason="write the parser tests next"]')
    codex.script("reply", text="Tests written.\n" + done.format("parser and tests complete"))
    pi.script("reply", text="Docs updated.\n" + done.format("documentation complete"), gate="pi:hold")
    box = h.send_async("Build the parser and document it")
    h.gates.wait_reached("pi:hold")
    h.gates.wait_passed("note:waiting_inflight")
    assert h.gates.passed("codex:returning#2") and not h.gates.passed("pi:returning")
    h.gates.release("pi:hold")
    out = h.finish(box)
    assert out["autopilot"]["stop_reason"] == "quorum_done"
    compare_golden("send_message_autopilot_rolling_two_seats", h.snapshot([out], all_runs=True))


# A crashed owner: the child process streams a seat turn, persists its partial checkpoint and is SIGKILLed.
_CRASH_CHILD = r"""
import json, sys, threading
root, db, workspace, seats = sys.argv[1:5]
sys.path[:0] = [root, root + "/tests"]
from concile.dispatch_models import SendRequest
from concile.event_log import EventLog
from concile.orchestrator import ConcileOrchestrator
from replay.fake_provider import scripted_providers
from replay.gates import ReplayGates

gates = ReplayGates([])
providers = scripted_providers(gates)
providers["codex"].script("stream_until_cancel")
log = EventLog(db_path=db)
orch = ConcileOrchestrator(event_log=log, **providers)
room = log.create_room(title="Characterization", workspace_path=workspace, seat_configs=json.loads(seats), auto_mode=sys.argv[5],
                       default_access_mode="read-only")
out = orch.send_message(SendRequest(room_id=room["room_id"], prompt="@codex Write a long report", wait_seconds=0))
gates.wait_passed("codex:streaming")
log.coalescer.flush_all()  # the partial checkpoint a flusher tick would have written before the crash
print(json.dumps({"room_id": room["room_id"], "run_id": out["run_id"]}), flush=True)
threading.Event().wait()
"""


def _crashed_owner(tmp_path: Path, workspace: str, db: Path, seats: List[Dict[str, Any]], mode: str = "off") -> Dict[str, str]:
    env = {**os.environ, "CONCILE_DATA_DIR": str(tmp_path / "data"), "CONCILE_LANG": "en"}
    child = subprocess.Popen([sys.executable, "-c", _CRASH_CHILD, str(ROOT), str(db), workspace, json.dumps(seats), mode],
                             stdout=subprocess.PIPE, env=env)
    try:
        ready, _, _ = select.select([child.stdout], [], [], 60)
        line = child.stdout.readline() if ready else b""
        assert line, f"crash child never reached streaming (exit code {child.poll()})"
        return json.loads(line)
    finally:
        child.kill()  # SIGKILL mid-turn: no shutdown settlement, no lease release
        child.wait(30)
        child.stdout.close()


def test_send_message_crash_mid_turn_recovered_on_restart(tmp_path, monkeypatch):
    """Kill the owner during a streaming seat turn, restart, recover (Anhang C.4): effect and run are
    classified, no claim or lease of the dead owner survives, and the room takes the next turn."""
    monkeypatch.setenv("CONCILE_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("CONCILE_LANG", "en")
    for var in ("CONCILE_TURN_TIMEOUT", "CONCILE_TURN_MAX_TIMEOUT", "CONCILE_IDLE_TIMEOUT", "CONCILE_GOAL_TIMEOUT"):
        monkeypatch.delenv(var, raising=False)
    ws = tmp_path / "ws"
    ws.mkdir()
    workspace = normalize_workspace_path(str(ws))
    db = tmp_path / "concile.db"
    crashed = _crashed_owner(tmp_path, workspace, db, [_seat("codex", "codex", "gpt-6.2-sol")])
    room_id, run_id = crashed["room_id"], crashed["run_id"]

    gates = ReplayGates([])
    providers = scripted_providers(gates)
    log = EventLog(db_path=db)
    orch = ConcileOrchestrator(event_log=log, **providers)
    try:
        def _effects() -> List[Dict[str, Any]]:
            with log._read() as conn:
                return [dict(r) for r in conn.execute(
                    "SELECT kind, seat_handle, status, process_bound, owner_id, error FROM effects WHERE room_id = ? "
                    "ORDER BY created_at", (room_id,))]

        (before,) = _effects()
        dead_owner = before["owner_id"]
        assert (before["kind"], before["status"], before["process_bound"]) == ("seat.turn.start", "running", 1)
        # Opening the event log already reaped the run of the dead PID (C.4 step 1); its claims are still open.
        assert log.get_run(run_id)["status"] == "error"
        assert orch.ledger.get_lease(f"owner:{dead_owner}")["owner_id"] == dead_owner

        with log._read() as conn:
            held = sorted(r[0].split(":", 1)[0] for r in conn.execute(
                "SELECT lease_key FROM seat_leases WHERE owner_id = ?", (dead_owner,)))
        assert held == ["owner", "seat", "session", "workspace"]
        recovered: Dict[str, Any] = {}
        real_recover = orch.effects.recover
        monkeypatch.setattr(orch.effects, "recover", lambda: recovered.setdefault("counts", real_recover()))
        orch.recover_before_dispatch()
        assert recovered["counts"] == {"cancelled": 1, "replay": 0, "runs_interrupted": 0, "leases_released": 4}
        (after,) = _effects()
        assert (after["status"], after["error"], after["owner_id"]) == ("cancelled", "owner_gone", dead_owner)
        with log._read() as conn:
            assert conn.execute("SELECT COUNT(*) FROM effects WHERE status IN ('pending', 'running')").fetchone()[0] == 0
            assert conn.execute("SELECT COUNT(*) FROM seat_leases WHERE owner_id = ?", (dead_owner,)).fetchone()[0] == 0
        run = log.get_run(run_id)
        assert run["status"] == "error"
        assert run["seat_states"]["codex"]["status"] == "interrupted"
        assert run["seat_states"]["codex"]["partial_text"] == "Partial answer"  # the checkpoint survives

        # The room is usable at once: the next turn of the same seat claims it and completes.
        out = orch.send_message(SendRequest(room_id=room_id, prompt="@codex Try again", wait_seconds=SEND_WAIT))
        assert out["run"]["status"] == "completed"
        assert [(e["status"], e["seat_handle"]) for e in _effects()] == [("cancelled", "codex"), ("done", "codex")]

        norm = Normalizer(paths={workspace: "<workspace>", str(tmp_path): "<tmp>"})
        compare_golden("send_message_crash_mid_turn", {
            "events": snapshot_events(norm, log.list_events(room_id)),
            "runs": [snapshot_run(norm, log.get_run(rid)) for rid in (run_id, out["run_id"])],
            "adapter_calls": norm.value(providers["codex"].calls),
        })
    finally:
        gates.abort()
        for p in providers.values():
            p.close()
        orch.close()
        log.close()


# --------------------------------------------------------------------------- Autopilot and wave scenarios (4C)
#
# Pinned before `send_message` is decomposed (plan task 4C): the Autopilot coordinator (rolling waves with
# `_rolling_detach`, the synchronous round loop that recurses through `send_message(_inline_execute=True)`),
# its stop reasons and the pre-dispatch paths that run while an Autopilot session is active. Every scenario
# also pins the settled control plane (effects and leases). Seat replies end in the machine status footer the
# coordinator parses; interleavings are forced with gates and counted checkpoints (`<label>#<n>`).

_STATUS = '[CONCILE_STATUS status={} reason="{}"]'


def _reply(text: str, status: str, reason: str, to: str = "") -> str:
    footer = _STATUS.format(status, reason)
    if to:
        footer = footer.replace(f"status={status} ", f"status={status} to={to} ")
    return f"{text}\n{footer}"


def _autopilot_snapshot(h: Harness, dispatched: List[Dict[str, Any]]) -> Dict[str, Any]:
    return h.snapshot(dispatched, all_runs=True, control_plane=True)


def test_autopilot_consensus_rolling_three_rounds(harness_factory):
    """Consensus, two seats, rolling waves: round 1 chat, rounds 2-3 discuss, ends by `quorum_consensus`.

    Each round @pi is held until the coordinator has evaluated @codex alone (`waiting_inflight`), so every
    batch holds exactly one seat. Round 2 @pi raises `discuss`, which clears the quorum for round 3.
    In the parallel discuss rounds 2 and 3, @pi's prompt is built only after @codex's reply of the same round
    landed (`project:pi#n`): a same-round peer answer is never projected, so @pi's prompt carries only the
    settled earlier rounds, exactly as when it is built first.
    """
    h = harness_factory(gates=["pi:r1", "pi:r2", "pi:r3", "project:pi#2", "project:pi#3"], auto_mode="consensus",
                        auto_max_rounds=5)
    h.orch.autopilot.rolling_grace_s = 0.0
    codex, pi = h.providers["codex"], h.providers["pi"]
    codex.script("reply", text=_reply("Option A: SQLite.", "done", "sqlite fits the single-writer model"))
    codex.script("reply", text=_reply("Still option A.", "done", "sqlite still fits after review"))
    codex.script("reply", text=_reply("WAL answers the edge case.", "done", "wal mode covers concurrent reads"))
    pi.script("reply", text=_reply("Option A as well.", "done", "sqlite is enough here"), gate="pi:r1")
    pi.script("reply", text=_reply("Concurrent readers?", "discuss", "concurrent readers need a check"), gate="pi:r2")
    pi.script("reply", text=_reply("Agreed.", "done", "wal mode settles it"), gate="pi:r3")
    box = h.send_async("Which storage engine should we use?")
    for rnd in (1, 2, 3):
        if rnd > 1:
            h.gates.wait_reached(f"project:pi#{rnd}")
            h.gates.wait_passed(f"event:codex:critique#{rnd - 1}")
            h.gates.release(f"project:pi#{rnd}")
        h.gates.wait_passed(f"note:waiting_inflight#{rnd}")
        h.gates.release(f"pi:r{rnd}")
    out = h.finish(box)
    assert out["autopilot"]["stop_reason"] == "quorum_consensus"
    assert out["autopilot"]["rounds"] == 3
    compare_golden("send_message_autopilot_consensus_three_rounds", _autopilot_snapshot(h, [out]))


def test_autopilot_rolling_detach_four_waves(harness_factory):
    """Complete, two seats: @codex rolls through waves 2 and 3 (`_rolling_detach`) while @pi is in flight,
    then a late-result sync wave 4 integrates @pi before `quorum_done`."""
    h = harness_factory(gates=["pi:hold"], auto_mode="complete", auto_max_rounds=6)
    h.orch.autopilot.rolling_grace_s = 0.0
    codex, pi = h.providers["codex"], h.providers["pi"]
    codex.default_text = _reply("Synced.", "done", "late result integrated")
    codex.script("reply", text=_reply("Module skeleton.", "continue", "draft the parser module first"))
    codex.script("reply", text=_reply("Parser drafted.", "continue", "write unit tests for the parser next"))
    codex.script("reply", text=_reply("Tests written.", "done", "parser and tests complete"))
    pi.script("reply", text=_reply("Docs updated.", "done", "documentation complete"), gate="pi:hold")
    box = h.send_async("Build the parser and document it")
    h.gates.wait_reached("pi:hold")
    h.gates.wait_passed("note:waiting_inflight")
    assert h.gates.passed("codex:returning#3") and not h.gates.passed("pi:returning")
    h.gates.release("pi:hold")
    out = h.finish(box)
    assert out["autopilot"]["stop_reason"] == "quorum_done"
    assert out["autopilot"]["rounds"] == 4
    compare_golden("send_message_autopilot_rolling_detach_four_waves", _autopilot_snapshot(h, [out]))


def test_autopilot_max_rounds_sync_recursion(harness_factory):
    """One seat: the synchronous round loop recurses through `send_message(_inline_execute=True)` until
    `max_rounds` (3) stops it; every round is its own run."""
    h = harness_factory(auto_mode="complete", auto_max_rounds=3)
    codex = h.providers["codex"]
    codex.script("reply", text=_reply("Tokenizer.", "continue", "implement the tokenizer stage now"))
    codex.script("reply", text=_reply("Parser.", "continue", "implement the parser stage after that"))
    codex.script("reply", text=_reply("Printer.", "continue", "implement the printer stage last"))
    out = h.orch.send_message(SendRequest(room_id=h.room_id, prompt="@codex Build the compiler", wait_seconds=SEND_WAIT))
    assert out["autopilot"]["stop_reason"] == "max_rounds"
    assert len(codex.calls) == 3
    compare_golden("send_message_autopilot_max_rounds", _autopilot_snapshot(h, [out]))


def test_autopilot_unlimited_rounds_runs_until_done(harness_factory):
    """`auto_max_rounds=0`: no round cap; the session runs until the seat reports `done`, and every round's
    prompt shows the cap as `∞`."""
    h = harness_factory(auto_mode="complete", auto_max_rounds=0)
    codex = h.providers["codex"]
    codex.script("reply", text=_reply("Tokenizer.", "continue", "implement the tokenizer stage now"))
    codex.script("reply", text=_reply("Parser.", "continue", "implement the parser stage after that"))
    codex.script("reply", text=_reply("Printer and tests.", "done", "compiler verified end to end"))
    out = h.orch.send_message(SendRequest(room_id=h.room_id, prompt="@codex Build the compiler", wait_seconds=SEND_WAIT))
    assert out["autopilot"]["stop_reason"] == "quorum_done"
    assert len(codex.calls) == 3
    assert "Autopilot Round 2/\u221e" in codex.calls[1]["prompt"]


@pytest.mark.parametrize("mode", ["consensus", "complete"])
def test_unlimited_autopilot_alternating_signals_stagnate(harness_factory, mode):
    """Changing the phase or stance without progress cannot bypass the unlimited-run stop."""
    h = harness_factory(auto_mode=mode, auto_max_rounds=0)
    codex = h.providers["codex"]
    for _ in range(5):
        codex.script("reply", text=_reply("Discuss.", "discuss", "need another look at the parser contract"))
        codex.script("reply", text=_reply("Work.", "continue", "checking the same contract once more"))
    codex.default_text = _reply("Safety exit.", "need_human", "test exhausted")
    out = h.orch.send_message(SendRequest(room_id=h.room_id, prompt="@codex Check contract", wait_seconds=SEND_WAIT))
    assert out["autopilot"]["stop_reason"] == "stagnation"
    assert len(codex.calls) <= 5


def test_autopilot_stagnation(harness_factory):
    """One seat repeats the same non-substantive `continue`: the second round trips `stagnation`."""
    h = harness_factory(auto_mode="complete", auto_max_rounds=5)
    h.providers["codex"].default_text = _reply("Working.", "continue", "same")
    out = h.orch.send_message(SendRequest(room_id=h.room_id, prompt="@codex Keep going", wait_seconds=SEND_WAIT))
    assert out["autopilot"]["stop_reason"] == "stagnation"
    compare_golden("send_message_autopilot_stagnation", _autopilot_snapshot(h, [out]))


def test_autopilot_need_human(harness_factory):
    """Round 2 asks for a human decision: `need_human` stops the session (not resumable)."""
    h = harness_factory(auto_mode="complete", auto_max_rounds=5)
    codex = h.providers["codex"]
    codex.script("reply", text=_reply("Schema drafted.", "continue", "implement the migration scripts next"))
    codex.script("reply", text=_reply("Two targets possible.", "need_human", "which database should we target"))
    out = h.orch.send_message(SendRequest(room_id=h.room_id, prompt="@codex Migrate the schema", wait_seconds=SEND_WAIT))
    assert out["autopilot"]["stop_reason"] == "need_human"
    compare_golden("send_message_autopilot_need_human", _autopilot_snapshot(h, [out]))


def test_autopilot_usage_limit(harness_factory):
    """A provider failure that reads as a usage limit stops the session with `usage_limit` in round 1."""
    h = harness_factory(auto_mode="complete", auto_max_rounds=5)
    h.providers["codex"].script("error", text="You've hit your usage limit. Try again at 5pm.")
    out = h.orch.send_message(SendRequest(room_id=h.room_id, prompt="@codex Build the parser", wait_seconds=SEND_WAIT))
    assert out["autopilot"]["stop_reason"] == "usage_limit"
    compare_golden("send_message_autopilot_usage_limit", _autopilot_snapshot(h, [out]))


def test_autopilot_seat_error_serial_writers(harness_factory):
    """Serial writers inside every wave (synchronous loop, two seats). Round 1: @pi fails alone, the session
    continues; round 2: both fail, `seat_error` stops it."""
    h = harness_factory(serial_writers=True, auto_mode="complete", auto_max_rounds=5)
    codex, pi = h.providers["codex"], h.providers["pi"]
    codex.script("reply", text=_reply("Parser drafted.", "continue", "write unit tests for the parser next"))
    codex.script("error", text="codex exited with status 1")
    pi.script("error", text="pi exited with status 2")
    pi.script("error", text="pi exited with status 2 again")
    out = h.orch.send_message(SendRequest(room_id=h.room_id, prompt="Build the parser and document it", wait_seconds=SEND_WAIT))
    assert out["autopilot"]["stop_reason"] == "seat_error"
    hist = h.gates.history
    # Serial: within each wave @pi starts only after @codex finished.
    assert hist.index("passed:codex:returning#1") < hist.index("passed:pi:entered#1")
    assert hist.index("passed:codex:failing") < hist.index("passed:pi:entered#2")
    compare_golden("send_message_autopilot_seat_error_serial", _autopilot_snapshot(h, [out]))


def test_autopilot_handoff_then_discuss_serial(harness_factory):
    """Signals: @codex hands off to @pi (`peer_handoff`, wave of @pi alone), @pi raises a blocker
    (`blocker_discuss`, a parallel discuss wave of both), both agree: `quorum_done` after 3 rounds.
    In the discuss wave @pi's prompt is built only after @codex's reply of that round landed (`project:pi#3`):
    a same-round peer answer is never projected."""
    h = harness_factory(serial_writers=True, gates=["pi:r3", "project:pi#3"], auto_mode="complete",
                        auto_max_rounds=6)
    codex, pi = h.providers["codex"], h.providers["pi"]
    codex.script("reply", text=_reply("Tokenizer done.", "handoff", "please review the tokenizer edge cases",
                                      to="@pi"))
    codex.script("reply", text=_reply("Escapes fixed.", "done", "unicode escape fix is complete"))
    pi.script("reply", text=_reply("Docs outline.", "continue", "drafting the documentation outline now"))
    pi.script("reply", text=_reply("Found a bug.", "discuss", "tokenizer drops unicode escapes", to="@codex"))
    pi.script("reply", text=_reply("Verified.", "done", "verified the unicode escape fix"), gate="pi:r3")
    box = h.send_async("Build the tokenizer and document it")
    h.gates.wait_reached("project:pi#3")
    h.gates.wait_passed("event:codex:critique")  # the discuss wave runs both seats in parallel
    h.gates.release("project:pi#3")
    h.gates.release("pi:r3")
    out = h.finish(box)
    assert out["autopilot"]["stop_reason"] == "quorum_done"
    assert out["autopilot"]["rounds"] == 3
    compare_golden("send_message_autopilot_handoff_discuss", _autopilot_snapshot(h, [out]))


def test_autopilot_user_stop_mid_rolling_wave(harness_factory):
    """Stop while wave 2 (@codex, streaming) runs and wave 1 @pi is still in flight: the coordinator drains
    both waves, then ends with `user_stop`. @pi still delivers its answer after the Stop: it stays `completed`
    and the stop report lists it apart from the stopped @codex (decision E-6)."""
    h = harness_factory(gates=["pi:hold"], auto_mode="complete", auto_max_rounds=5)
    h.orch.autopilot.rolling_grace_s = 0.0
    codex, pi = h.providers["codex"], h.providers["pi"]
    codex.script("reply", text=_reply("Module skeleton.", "continue", "draft the parser module first"))
    codex.script("stream_until_cancel")
    pi.script("reply", text=_reply("Docs updated.", "done", "documentation complete"), gate="pi:hold")
    box = h.send_async("Build the parser and document it")
    h.gates.wait_passed("codex:streaming")
    stopped = h.orch.stop_room_run(h.room_id)
    h.gates.wait_passed("run_finished#1")  # wave 2 (@codex alone) is finalized before @pi returns
    h.gates.release("pi:hold")
    out = h.finish(box)
    assert sorted(stopped["stopped"]) == ["codex", "pi"]
    assert out["autopilot"]["stop_reason"] == "user_stop"
    assert out["autopilot"]["stop_report"] == {"stopped": ["codex"], "finished": ["pi"]}
    compare_golden("send_message_autopilot_user_stop_mid_wave", _autopilot_snapshot(h, [out]))


def test_autopilot_cancel_during_sync_round(harness_factory):
    """One seat, synchronous loop: a Stop while round 2 streams cancels the nested run and ends `user_stop`."""
    h = harness_factory(auto_mode="complete", auto_max_rounds=5)
    codex = h.providers["codex"]
    codex.script("reply", text=_reply("Tokenizer.", "continue", "implement the tokenizer stage now"))
    codex.script("stream_until_cancel")
    box = h.send_async("@codex Build the compiler")
    h.gates.wait_passed("codex:streaming")
    stopped = h.orch.stop_room_run(h.room_id)
    out = h.finish(box)
    assert stopped["stopped"] == ["codex"]
    assert out["autopilot"]["stop_reason"] == "user_stop"
    compare_golden("send_message_autopilot_cancel_sync_round", _autopilot_snapshot(h, [out]))


def test_autopilot_live_steer_busy_seat(harness_factory):
    """A targeted message to the seat an Autopilot round is running is live-steered into that turn; the
    session then continues to `quorum_done`."""
    h = harness_factory(gates=["codex:r1"], auto_mode="complete", auto_max_rounds=5)
    codex = h.providers["codex"]
    codex.default_text = _reply("Parser focused.", "done", "parser refactor complete")
    codex.script("wait_steer", gate="codex:r1")
    box = h.send_async("@codex Refactor the module")
    h.gates.wait_passed("codex:streaming")
    steered = h.orch.send_message(SendRequest(room_id=h.room_id, prompt="@codex Focus on the parser", wait_seconds=SEND_WAIT))
    assert steered.get("live_steered") is True
    h.gates.release("codex:r1")
    out = h.finish(box)
    assert out["autopilot"]["stop_reason"] == "quorum_done"
    assert steered["run_id"] == out["run_id"]
    assert out["autopilot"]["rounds"] == len(codex.calls) == 1
    compare_golden("send_message_autopilot_live_steer", _autopilot_snapshot(h, [out, steered]))


def test_autopilot_btw_sidecar(harness_factory):
    """`/btw` to the read-only seat an Autopilot round is running: a stateless sidecar answers at once (the
    sidecar send never starts Autopilot itself); the session continues afterwards."""
    h = harness_factory(gates=["codex:hold"], auto_mode="complete", auto_max_rounds=5,
                        seats=[_seat("codex", "codex", "gpt-6.2-sol", access="read-only"),
                               _seat("pi", "pi", "anthropic/claude-sonnet-4-5")])
    codex = h.providers["codex"]
    codex.script("reply", text=_reply("Review started.", "continue", "check the error handling paths next"),
                 gate="codex:hold")
    codex.script("reply", text="parse() returns an AST")
    codex.script("reply", text=_reply("Review done.", "done", "error handling reviewed"))
    box = h.send_async("@codex Review the module")
    h.gates.wait_reached("codex:hold")
    side = h.orch.send_message(SendRequest(room_id=h.room_id, prompt="@codex /btw What does parse() return?",
                               wait_seconds=SEND_WAIT))
    assert h.gates.passed("codex:returning#2") and not h.gates.passed("codex:returning#1")
    assert "autopilot" not in side
    h.gates.release("codex:hold")
    out = h.finish(box)
    assert out["autopilot"]["stop_reason"] == "quorum_done"
    compare_golden("send_message_autopilot_btw_sidecar", _autopilot_snapshot(h, [out, side]))


def test_autopilot_serial_toggle_runs_next_wave_inline(harness_factory):
    """`serial_writers` switched on during a rolling session: the next two-seat chat wave runs serially and
    inline in the coordinator (`run_wave_serial_inline`, no detach), then `quorum_done`.

    A long coalescing grace window makes the coordinator wait for @pi, so wave 1 is evaluated as one batch.
    """
    h = harness_factory(gates=["codex:r1", "pi:r1"], auto_mode="complete", auto_max_rounds=5)
    h.orch.autopilot.rolling_grace_s = 60.0
    codex, pi = h.providers["codex"], h.providers["pi"]
    codex.script("reply", text=_reply("Parser drafted.", "continue", "write unit tests for the parser next"),
                 gate="codex:r1")
    codex.script("reply", text=_reply("Tests written.", "done", "parser and tests complete"))
    pi.script("reply", text=_reply("Outline drafted.", "continue", "write the usage section of the docs next"),
              gate="pi:r1")
    pi.script("reply", text=_reply("Docs written.", "done", "documentation complete"))
    box = h.send_async("Build the parser and document it")
    h.gates.wait_reached("codex:r1")
    h.gates.wait_reached("pi:r1")
    h.log.ensure_room(room_id=h.room_id, serial_writers=True)
    h.gates.release("codex:r1")
    h.gates.wait_passed("event:codex:proposal#1")
    h.gates.release("pi:r1")
    out = h.finish(box)
    assert out["autopilot"]["stop_reason"] == "quorum_done"
    hist = h.gates.history
    assert hist.index("passed:codex:returning#2") < hist.index("passed:pi:entered#2")
    compare_golden("send_message_autopilot_serial_toggle_inline", _autopilot_snapshot(h, [out]))


def test_autopilot_serial_drain_while_seats_run(harness_factory):
    """`serial_writers` switched on while @pi still runs wave 1 of a rolling session: the coordinator evaluates
    @codex alone, must not start a second writer beside @pi and drains first (`Transition.SERIAL_DRAIN`; @codex
    becomes a pending wake). Once @pi is back, the next two-seat chat wave runs serially; `quorum_done`.

    The transition hook marks the drain, so @pi returns only after it (no timing)."""
    from concile.turns.coordinator import Transition

    h = harness_factory(gates=["codex:r1", "pi:r1"], auto_mode="complete", auto_max_rounds=5)
    h.orch.autopilot.rolling_grace_s = 0.0
    transitions: List[Any] = []

    def _hook(_coord: Any, transition: Any, info: Dict[str, Any]) -> None:
        transitions.append((transition, info))
        if transition is Transition.SERIAL_DRAIN:
            h.gates.mark("coord:serial_drain")

    h.orch.autopilot.transition_hook = _hook
    codex, pi = h.providers["codex"], h.providers["pi"]
    codex.script("reply", text=_reply("Parser drafted.", "continue", "write unit tests for the parser next"),
                 gate="codex:r1")
    codex.script("reply", text=_reply("Tests written.", "done", "parser and tests complete"))
    pi.script("reply", text=_reply("Outline drafted.", "continue", "write the usage section of the docs next"),
              gate="pi:r1")
    pi.script("reply", text=_reply("Docs written.", "done", "documentation complete"))
    box = h.send_async("Build the parser and document it")
    h.gates.wait_reached("codex:r1")
    h.gates.wait_reached("pi:r1")
    h.log.ensure_room(room_id=h.room_id, serial_writers=True)
    h.gates.release("codex:r1")
    h.gates.wait_passed("coord:serial_drain")
    h.gates.release("pi:r1")
    out = h.finish(box)
    assert out["autopilot"]["stop_reason"] == "quorum_done"
    drains = [info for tr, info in transitions if tr is Transition.SERIAL_DRAIN]
    assert drains == [{"in_flight": ["pi"], "wakes": ["codex"]}]
    launches = [info for tr, info in transitions if tr is Transition.LAUNCH]
    assert [(launch["targets"], launch["kind"]) for launch in launches] == [(["codex", "pi"], "serial")]
    hist = h.gates.history
    assert hist.index("passed:codex:returning#2") < hist.index("passed:pi:entered#2")
    compare_golden("send_message_autopilot_serial_drain", _autopilot_snapshot(h, [out]))


def test_send_message_unknown_recipient_marks_request_failed(harness_factory):
    """An unresolvable `@mention` is refused before dispatch: the journaled request ends `failed` with the error
    (a retry with the same `client_request_id` gets that outcome back), and nothing is written into the room."""
    h = harness_factory()
    with pytest.raises(ValueError) as refused:
        h.orch.send_message(SendRequest(room_id=h.room_id, prompt="@nobody hello", client_request_id="req-4ca-unknown"))
    rec = h.orch.ledger.get_request("req-4ca-unknown", scope_room_id=h.room_id)
    assert rec is not None and rec["status"] == "failed", rec
    assert rec["result"]["error"] == str(refused.value)
    retry = h.orch.send_message(SendRequest(room_id=h.room_id, prompt="@nobody hello", client_request_id="req-4ca-unknown"))
    assert retry["deduplicated"] is True and retry["request_status"] == "failed"
    assert h.log.list_events(h.room_id) == []


def test_send_message_unresolvable_seat_scope_marks_request_failed(harness_factory, monkeypatch):
    """A target seat whose execution scope cannot be resolved (worktree or git failure) is refused before
    dispatch: the journaled request ends `failed`, and no run or event is created."""
    from concile.worktree_manager import WorktreeError

    h = harness_factory()

    def _no_scope(_room: Any, _seat: Any) -> Any:
        raise WorktreeError("worktree for @codex is broken")

    monkeypatch.setattr(h.orch.scopes, "seat_execution_scope", _no_scope)
    with pytest.raises(WorktreeError):
        h.orch.send_message(SendRequest(room_id=h.room_id, prompt="@codex hello", client_request_id="req-4cd-scope"))
    rec = h.orch.ledger.get_request("req-4cd-scope", scope_room_id=h.room_id)
    assert rec is not None and rec["status"] == "failed", rec
    assert rec["result"]["error"] == "worktree for @codex is broken"
    assert h.log.list_events(h.room_id) == [] and h.log.list_runs(h.room_id) == []


def test_slash_steer_finished_agy_while_peer_is_busy(harness_factory, monkeypatch):
    monkeypatch.setattr(ScriptedProvider, "supports_acp_transport", True, raising=False)
    monkeypatch.setattr(ScriptedProvider, "run_acp_turn", ScriptedProvider.run_turn, raising=False)
    h = harness_factory(gates=["peer"], seats=[_seat("beta", "antigravity", "gemini-4-neon", "turbo"),
                                               _seat("codex", "codex", "test")])
    h.finish(h.send_async("@beta Initial request"))
    h.providers["codex"].script("reply", text="second", gate="peer")
    box = h.send_async("@codex Follow up")
    h.gates.wait_reached("peer", timeout=5)
    request = SendRequest(room_id=h.room_id, prompt="@beta /steer Later", client_request_id="idle-steer")
    try:
        with pytest.raises(ValueError, match="@beta.*Nothing was sent"):
            h.orch.send_message(request)
        assert h.orch.ledger.get_request("idle-steer", scope_room_id=h.room_id)["status"] == "failed"
        assert h.orch.send_message(request)["request_status"] == "failed"
        assert not h.providers["agy"].steers
        assert not any(e["metadata"].get("steer") for e in h.log.list_events(h.room_id))
    finally:
        h.gates.release("peer")
        h.finish(box)


def test_manual_steer_rejects_previous_run_on_reused_session(harness_factory, monkeypatch):
    monkeypatch.setattr(ScriptedProvider, "supports_acp_transport", True, raising=False)
    monkeypatch.setattr(ScriptedProvider, "run_acp_turn", ScriptedProvider.run_turn, raising=False)
    h = harness_factory(gates=["active"], seats=[_seat("beta", "antigravity", "gemini-4-neon", "turbo")])
    adapter = h.providers["agy"]
    previous = h.finish(h.send_async("Initial request"))["run_id"]
    adapter.script("reply", text="second", gate="active")
    box = h.send_async("New request")
    h.gates.wait_reached("active", timeout=5)
    with h.orch.runs.lock:
        current = h.orch.runs.active_seats[h.room_id + ":beta"]["run_id"]
    assert current != previous
    with pytest.raises(ValueError, match="no longer active"):
        h.orch.steer_seat(h.room_id, "Delayed", seat_handle="beta", run_id=previous)
    assert not adapter.steers
    assert not any(e["metadata"].get("steer") for e in h.log.list_events(h.room_id))
    result = h.orch.steer_seat(h.room_id, "Current", seat_handle="beta", run_id=current)
    assert result["run_id"] == current
    manual = h.orch.send_message(SendRequest(room_id=h.room_id, prompt="@beta /steer Follow up"))
    assert manual["steer"]["run_id"] == current
    assert [s["text"] for s in adapter.steers] == ["Current", "Follow up"]
    h.gates.release("active")
    h.finish(box)


def test_steer_busy_agy_distinguishes_local_refusal_from_lost_ack(harness_factory, monkeypatch):
    from concile.providers.base import SteerUnavailable

    monkeypatch.setattr(ScriptedProvider, "supports_acp_transport", True, raising=False)
    monkeypatch.setattr(ScriptedProvider, "run_acp_turn", ScriptedProvider.run_turn, raising=False)
    h = harness_factory(gates=["active"], seats=[_seat("beta", "antigravity", "gemini-4-neon", "turbo")])
    adapter = h.providers["agy"]
    adapter.script("reply", text="running", gate="active")
    box = h.send_async("Initial")
    h.gates.wait_reached("active", timeout=5)
    errors = iter([SteerUnavailable("already settled"), RuntimeError("lost acknowledgement")])

    def reject(*args, **kwargs):
        raise next(errors)

    monkeypatch.setattr(adapter, "steer_turn", reject)
    try:
        with pytest.raises(ValueError, match="@beta.*Nothing was sent"):
            h.orch.send_message(SendRequest(room_id=h.room_id, prompt="@beta /steer Late", client_request_id="late"))
        assert h.orch.ledger.get_request("late", scope_room_id=h.room_id)["status"] == "failed"
        with pytest.raises(RuntimeError, match="lost acknowledgement"):
            h.orch.send_message(SendRequest(room_id=h.room_id, prompt="@beta Follow up", wait_seconds=0))
        assert not any(e["metadata"].get("steer") for e in h.log.list_events(h.room_id))
    finally:
        h.gates.release("active")
        h.finish(box)


def test_autopilot_honors_only_the_final_status_in_long_replies(harness_factory):
    h = harness_factory(auto_mode="complete", seats=[_seat("codex", "codex", "test")])
    adapter = h.providers["codex"]
    adapter.default_text = ("a" * 85000 + '\n[CONCILE_STATUS status=need_human reason="confirm scope"]\n'
                            + "b" * 85000 + "\n[CONCILE_STATUS status=done]")
    result = h.finish(h.send_async("Check scope"))
    assert result["autopilot"]["stop_reason"] == "quorum_done"
    assert any(e["content"] == adapter.default_text for e in h.log.list_events(h.room_id))
    assert len(adapter.calls) == 1
