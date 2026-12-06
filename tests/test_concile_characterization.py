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

import sys
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

ROOT = Path(__file__).resolve().parents[1]
for _p in (ROOT, ROOT / "tests"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from concile.event_log import EventLog  # noqa: E402
from concile.orchestrator import ConcileOrchestrator  # noqa: E402
from concile.redaction import normalize_workspace_path  # noqa: E402

from replay.fake_provider import ScriptedProvider, scripted_providers  # noqa: E402
from replay.gates import ReplayGates, join_thread  # noqa: E402
from replay.normalize import Normalizer, compare_golden, snapshot_events, snapshot_run  # noqa: E402

SEND_WAIT = 60  # send_message(wait_seconds=...) blocks on the run's done event; this is only a guard


def _seat(handle: str, provider: str, model: str, access: str = "full-access") -> Dict[str, Any]:
    return {"handle": handle, "provider": provider, "label": handle.capitalize(), "model": model,
            "effort": "medium", "access_mode": access, "enabled": True}


class Harness:
    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, gates: Optional[List[str]] = None,
                 serial_writers: bool = False, seats: Optional[List[Dict[str, Any]]] = None) -> None:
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
        self._interaction_ev = threading.Event()
        room = self.log.create_room(
            title="Characterization",
            workspace_path=self.workspace,
            seat_configs=seats
            or [_seat("codex", "codex", "gpt-6.2-sol"), _seat("pi", "pi", "anthropic/claude-sonnet-4-5")],
            default_access_mode="read-only",
            serial_writers=serial_writers,
        )
        self.room_id = room["room_id"]
        self.norm = Normalizer(paths={self.workspace: "<workspace>", str(tmp_path): "<tmp>"})

        # Instrument persistence hooks (instance attributes only) so tests can wait on them.
        orig_append = self.log.append_event

        def _append_event(*args: Any, **kwargs: Any) -> Dict[str, Any]:
            ev = orig_append(*args, **kwargs)
            self.gates.mark(f"event:{ev.get('author_seat')}:{ev.get('kind')}")
            self.gates.mark(f"event:{ev.get('author_seat')}")
            return ev

        monkeypatch.setattr(self.log, "append_event", _append_event)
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
                box["result"] = self.orch.send_message(room_id=self.room_id, prompt=prompt, wait_seconds=SEND_WAIT,
                                                       **kwargs)
            except BaseException as exc:  # noqa: BLE001 - re-raised in the test thread
                box["error"] = exc

        box["thread"] = threading.Thread(target=_run, daemon=True, name="characterization-send")
        box["thread"].start()
        return box

    @staticmethod
    def finish(box: Dict[str, Any]) -> Dict[str, Any]:
        join_thread(box["thread"], "send_message")
        if "error" in box:
            raise box["error"]
        return box["result"]

    def snapshot(self, dispatched: List[Dict[str, Any]]) -> Dict[str, Any]:
        runs = [self.log.get_run(d["run_id"]) for d in dispatched if d.get("run_id")]
        for run in runs:
            assert run is not None and run["status"] != "running", f"run still running: {run}"
        interactions = self.orch.ledger.list_pending_interactions(self.room_id, include_terminal=True)
        return {
            "dispatch": [self.norm.value({k: d.get(k) for k in ("run_id", "round_id", "targets", "question_event_id")})
                         for d in dispatched],
            "events": snapshot_events(self.norm, self.log.list_events(self.room_id)),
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

    def close(self) -> None:
        self.gates.abort()
        for p in self.providers.values():
            p.close()
        self.orch.close()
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
    out = h.orch.send_message(room_id=h.room_id, prompt="@codex Say hello", wait_seconds=SEND_WAIT)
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
