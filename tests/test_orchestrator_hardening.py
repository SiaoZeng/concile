"""Regression tests for orchestrator fail-closed and run-lifecycle hardening (SOTA refactor 1.2)."""

from __future__ import annotations

import threading
import time
from typing import Any, Dict, List

from concile.event_log import EventLog
from concile.orchestrator import ConcileOrchestrator


class _FakeAgyNoEnforcedReadOnly:
    """AGY-like fake whose read-only mode is NOT enforceable (like ACP/Hermes seats)."""

    supports_acp_transport = True
    supports_warm_followup = True
    supports_mid_turn_steering = False
    supports_progress_timeout = True
    supports_mcp_profile = True

    def __init__(self) -> None:
        self.main_started = threading.Event()
        self.release_main = threading.Event()
        self.acp_calls: List[Dict[str, Any]] = []
        self.sidecar_calls: List[Dict[str, Any]] = []

    def is_available(self) -> bool:
        return True

    def capabilities(self) -> Dict[str, Any]:
        return {"provider": "antigravity", "supports_acp_transport": True, "supports_warm_followup": True}

    def resolve_access_policy(self, mode: str) -> Dict[str, Any]:
        norm = (mode or "read-only").strip().lower()
        if norm in ("turbo", "full-access", "danger-full-access"):
            return {
                "configured_access_mode": norm, "effective_access_mode": "turbo", "enforceable": True,
                "blocked": False, "blocks_file_writes": False, "blocks_shell": False, "blocks_mcp_mutations": False,
            }
        return {
            "configured_access_mode": norm, "effective_access_mode": "unavailable", "enforceable": False,
            "blocked": True, "blocks_file_writes": False, "reason_key": "policy.unverified_tool_boundary",
        }

    def list_models(self, **_kwargs: Any) -> List[Dict[str, Any]]:
        return [{"id": "gemini-4-neon", "displayName": "Gemini 4 Neon", "efforts": ["low", "medium", "high"]}]

    def run_acp_turn(self, prompt: str, **kwargs: Any) -> Dict[str, Any]:
        self.acp_calls.append({"prompt": prompt, **kwargs})
        if kwargs.get("on_session_bound"):
            kwargs["on_session_bound"]("conv_main_1", "agy_acp_stdio")
        if "LONG_RUN" in prompt:
            self.main_started.set()
            self.release_main.wait(timeout=10.0)
        return {
            "transport": "agy_acp_stdio", "thread_id": "conv_main_1", "model": "gemini-4-neon",
            "effort": kwargs.get("effort") or "", "thinking": "", "response": "DONE:" + prompt[-12:],
            "usage": {"input_tokens": 10, "output_tokens": 2, "total_tokens": 12},
        }

    def run_acp_stateless_sidecar(self, prompt: str, **kwargs: Any) -> Dict[str, Any]:  # pragma: no cover - must not run
        self.sidecar_calls.append({"prompt": prompt, **kwargs})
        return {"transport": "agy_acp_sidecar", "thread_id": "", "model": "gemini-4-neon", "response": "SIDECAR"}

    def close(self) -> None:
        pass


def test_btw_never_runs_unfenced_sidecar_when_read_only_is_not_enforceable(tmp_path):
    """P0: `/btw` on a busy seat may only use the concurrent sidecar if read-only is enforced.

    Otherwise it must queue behind the running turn (seat lock + workspace writer fence)
    instead of starting a second, unfenced, writable process in the same workspace.
    """
    log = EventLog(tmp_path / "concile.db")
    fake = _FakeAgyNoEnforcedReadOnly()
    orch = ConcileOrchestrator(event_log=log, agy=fake)
    main_thread = None
    try:
        room = log.create_room(
            title="BTW fail-closed",
            workspace_path=str(tmp_path),
            seat_configs=[{
                "handle": "neon", "provider": "antigravity", "model": "gemini-4-neon",
                "effort": "high", "access_mode": "turbo", "enabled": True,
            }],
        )
        rid = room["room_id"]
        main_thread = threading.Thread(
            target=lambda: orch.send_message(room_id=rid, prompt="@neon LONG_RUN", wait_seconds=15), daemon=True,
        )
        main_thread.start()
        assert fake.main_started.wait(timeout=5.0)

        btw = orch.send_message(room_id=rid, prompt="@neon /btw quick question", wait_seconds=0)
        time.sleep(0.6)
        assert fake.sidecar_calls == [], "unenforced read-only seat must never get a concurrent sidecar"
        btw_run = log.get_run(btw["run_id"]) or {}
        seat_state = (btw_run.get("seat_states") or {}).get("neon") or {}
        assert seat_state.get("status") in ("queued", "running", "pending", None)

        fake.release_main.set()
        main_thread.join(timeout=8.0)
        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline:
            run = log.get_run(btw["run_id"]) or {}
            if run.get("status") not in (None, "running"):
                break
            time.sleep(0.05)
        assert (log.get_run(btw["run_id"]) or {}).get("status") == "completed"
        assert fake.sidecar_calls == []
        # The queued `/btw` ran as a normal (fenced) turn after the main turn finished.
        assert any("quick question" in c["prompt"] for c in fake.acp_calls)
    finally:
        fake.release_main.set()
        if main_thread is not None:
            main_thread.join(timeout=5.0)
        orch.close()
        log.close()


def test_parallel_seat_exception_is_reported_as_error_not_completed(tmp_path, monkeypatch):
    """A seat crashing outside its provider handler must not let the run finish as `completed`."""
    log = EventLog(tmp_path / "concile.db")
    fake = _FakeAgyNoEnforcedReadOnly()
    fake.release_main.set()
    orch = ConcileOrchestrator(event_log=log, agy=fake)
    try:
        room = log.create_room(
            title="Parallel crash",
            workspace_path=str(tmp_path),
            seat_configs=[
                {"handle": "neon", "provider": "antigravity", "model": "gemini-4-neon", "access_mode": "turbo", "enabled": True},
                {"handle": "argon", "provider": "antigravity", "model": "gemini-4-neon", "access_mode": "turbo", "enabled": True},
            ],
        )
        rid = room["room_id"]
        real_get_seat_lock = orch._get_seat_lock

        def _boom(room_id: str, handle: str):
            if handle == "argon":
                raise RuntimeError("synthetic seat crash")
            return real_get_seat_lock(room_id, handle)

        monkeypatch.setattr(orch, "_get_seat_lock", _boom)
        out = orch.send_message(room_id=rid, prompt="hello both", wait_seconds=10)
        run = out.get("run") or log.get_run(out["run_id"]) or {}
        assert run.get("status") != "completed"
        argon = (run.get("seat_states") or {}).get("argon") or {}
        assert argon.get("status") == "error"
        assert argon.get("outcome_unknown") is True
    finally:
        orch.close()
        log.close()
