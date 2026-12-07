"""Gate-driven fake provider adapter for orchestrator characterization tests.

Implements the adapter surface `ConcileOrchestrator.send_message` uses (`run_turn`, `cancel`,
`steer_turn`, `resolve_access_policy`, `list_models`, ...) for every provider slot. Behaviour per
turn is scripted with `ScriptedProvider.script(...)`; all synchronisation uses `ReplayGates`
checkpoints (`<name>:entered`, `<name>:streaming`, `<name>:returning`) and optional gates the test
registers (`<name>:before_return`), never sleeps.
"""

from __future__ import annotations

import threading
from typing import Any, Callable, Dict, List, Optional

from concile.redaction import TurnCancelledError, TurnExecutionError

from .gates import DEFAULT_TIMEOUT, GateTimeout, ReplayGates

# Keyword arguments whose values are callables or volatile; recorded only as presence flags.
_CALLBACK_KWARGS = frozenset({
    "on_delta", "on_thinking", "on_status", "on_session_bound", "on_context_delivered", "on_turn_started",
    "on_mutating_send", "on_goal_event", "on_server_request", "on_permission_request", "cancellation_requested",
    "on_commands_updated",
})
_RECORDED_KWARGS = ("model", "effort", "access_mode", "thread_id", "session_id", "conversation_id", "run_key",
                    "slash_command", "goal_mode", "mcp_profile", "allow_slash_commands", "profile")


class ScriptedProvider:
    supports_mid_turn_steering = True

    def __init__(self, name: str, gates: ReplayGates, *, text: Optional[str] = None) -> None:
        self.name = name
        self.gates = gates
        self.default_text = text if text is not None else f"{name} answer"
        self.calls: List[Dict[str, Any]] = []
        self.steers: List[Dict[str, Any]] = []
        self.cancel_keys: List[str] = []
        self.decisions: List[Dict[str, Any]] = []
        self._scripts: List[Dict[str, Any]] = []
        self._lock = threading.Lock()
        self._cancel_ev = threading.Event()
        self._steer_ev = threading.Event()
        self._turn_counter = 0

    # ------------------------------------------------------------------ scripting
    def script(self, mode: str = "reply", *, text: Optional[str] = None,
               gate: Optional[str] = None) -> "ScriptedProvider":
        """Queue the behaviour of the next turn: reply | stream_until_cancel | wait_steer | approval | error.

        `error` raises a provider failure (`TurnExecutionError`) whose message is `text`.
        `gate` replaces the shared `<name>:before_return` gate for this turn only, so one turn can be
        held while a later turn of the same adapter (a `/btw` sidecar, a rolling wave) returns.
        """
        if mode not in ("reply", "stream_until_cancel", "wait_steer", "approval", "error"):
            raise ValueError(mode)
        self._scripts.append({"mode": mode, "text": text, "gate": gate})
        return self

    # ------------------------------------------------------------------ adapter surface
    def is_available(self) -> bool:
        return True

    def health(self) -> Dict[str, Any]:
        return {"available": True, "provider": self.name}

    def list_models(self, **_kw: Any) -> List[Dict[str, Any]]:
        return [{"id": f"{self.name}-m1", "displayName": f"{self.name} M1", "efforts": ["low", "medium", "high"],
                 "defaultEffort": "medium"}]

    def list_seats(self) -> List[Dict[str, Any]]:
        return [{"handle": self.name, "target": "default", "model": "", "available": True}]

    def resolve_access_policy(self, mode: str) -> Dict[str, Any]:
        return {
            "configured_access_mode": mode,
            "effective_access_mode": mode,
            "enforceable": True,
            "blocked": False,
            "enforcement": f"{self.name}_fake",
            "blocks_file_writes": mode == "read-only",
            "blocks_shell": mode == "read-only",
            "blocks_mcp_mutations": mode == "read-only",
            "reason": "",
            "reason_key": "",
        }

    def cancel(self, key: str) -> bool:
        with self._lock:
            self.cancel_keys.append(str(key))
        self._cancel_ev.set()
        return True

    def steer_turn(self, *args: Any, **kwargs: Any) -> Dict[str, Any]:
        text = str(kwargs.get("text") or (args[0] if args else "") or kwargs.get("message") or "")
        with self._lock:
            self.steers.append({"text": text, **{k: v for k, v in kwargs.items() if k != "text"}})
        self._steer_ev.set()
        return {"ok": True, "turn_id": f"{self.name}_turn_{self._turn_counter}",
                "seat_handle": kwargs.get("seat_handle") or self.name, "run_id": kwargs.get("run_id", "")}

    steer = steer_turn

    def fork_thread(self, thread_id: str) -> Dict[str, Any]:
        return {"thread": {"id": f"{thread_id}_fork"}}

    def close(self) -> None:
        self._cancel_ev.set()
        self._steer_ev.set()

    # ------------------------------------------------------------------ turn
    def _wait(self, ev: threading.Event, what: str) -> None:
        if not ev.wait(DEFAULT_TIMEOUT):
            raise GateTimeout(f"{self.name}: {what} never happened")

    def run_turn(self, prompt: str, **kw: Any) -> Dict[str, Any]:
        with self._lock:
            self._turn_counter += 1
            turn_no = self._turn_counter
            script = self._scripts.pop(0) if self._scripts else {"mode": "reply", "text": None, "gate": None}
            self.calls.append({
                "prompt": prompt,
                "mode": script["mode"],
                **{k: kw[k] for k in _RECORDED_KWARGS if k in kw and kw[k] not in (None, "")},
                "callbacks": sorted(k for k in kw if k in _CALLBACK_KWARGS and kw[k] is not None),
            })
        tid = str(kw.get("thread_id") or kw.get("session_id") or kw.get("conversation_id") or f"{self.name}_thread_1")
        turn_id = f"{self.name}_turn_{turn_no}"
        cb = lambda name: kw.get(name)
        if cb("on_session_bound"):
            kw["on_session_bound"](tid, f"{self.name}_fake")
        if cb("on_turn_started"):
            kw["on_turn_started"](tid, turn_id)
        if cb("on_context_delivered"):
            kw["on_context_delivered"]()
        self.gates.mark(f"{self.name}:entered")
        self.gates.mark(f"{self.name}:entered#{turn_no}")
        text = script["text"] or self.default_text
        mode = script["mode"]
        if mode == "error":
            self.gates.mark(f"{self.name}:failing")
            raise TurnExecutionError(text, thread_id=tid, turn_id=turn_id)
        if mode == "stream_until_cancel":
            if cb("on_delta"):
                kw["on_delta"]("Partial answer", "Partial answer")
            self.gates.mark(f"{self.name}:streaming")
            self._wait(self._cancel_ev, "cancel()")
            self._cancel_ev.clear()
            raise TurnCancelledError(f"{self.name} turn cancelled", partial_text="Partial answer", thread_id=tid)
        if mode == "wait_steer":
            if cb("on_delta"):
                kw["on_delta"]("Draft", "Draft")
            self.gates.mark(f"{self.name}:streaming")
            self._wait(self._steer_ev, "steer_turn()")
            self._steer_ev.clear()
            text = f"Revised after steer: {self.steers[-1]['text']}"
        if mode == "approval":
            handler: Optional[Callable[[Dict[str, Any]], Dict[str, Any]]] = (
                kw.get("on_server_request") or kw.get("on_permission_request"))
            if handler is None:
                raise RuntimeError(f"{self.name}: approval scripted but no interaction callback was passed")
            decision = handler({
                "provider": self.name,
                "provider_request_id": f"{self.name}_req_1",
                "method": "item/commandExecution/requestApproval",
                "kind": "approval",
                "thread_id": tid,
                "turn_id": turn_id,
                "params": {"command": "pytest -q", "reason": "run the test suite"},
                "allowed_decisions": ["approve", "deny", "cancel"],
            }) or {}
            with self._lock:
                self.decisions.append({k: v for k, v in decision.items() if k in ("decision", "cancelled", "expired")})
            text = f"approval decision: {decision.get('decision')}"
        if cb("on_delta"):
            kw["on_delta"](text, text)
        self.gates.before(script.get("gate") or f"{self.name}:before_return")
        self.gates.mark(f"{self.name}:returning")
        self.gates.mark(f"{self.name}:returning#{turn_no}")
        return {
            "transport": f"{self.name}_fake",
            "thread_id": tid,
            "session_id": tid,
            "turn_id": turn_id,
            "model": kw.get("model") or f"{self.name}-m1",
            "effort": kw.get("effort") or "medium",
            "thinking": "",
            "response": text,
            "prompt_delivered": True,
            "usage": {"input_tokens": 10, "output_tokens": 5},
        }


def scripted_providers(gates: ReplayGates) -> Dict[str, ScriptedProvider]:
    """One fake per orchestrator adapter slot (keyword names of `ConcileOrchestrator.__init__`)."""
    return {slot: ScriptedProvider(slot, gates) for slot in
            ("agy", "codex", "claude", "hermes", "pi", "opencode", "acp", "hermes_acp")}
