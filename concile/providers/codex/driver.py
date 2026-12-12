"""Native Codex driver (plan v1.1 task 3D): `CodexSeatSession`s, declared capabilities, room steering, `/fork`.

The passive probe and the model listing are the generic ones of `DriverBase` (binary + `--version`, the
adapter's `model/list` cache); everything turn-related is Codex's own. Capabilities come only from
`drivers.CodexDriver` (no adapter-flag overrides): the bound adapter is a `CodexAdapter`.
"""

from __future__ import annotations

from typing import Any, Dict, Mapping, Optional

from concile.providers.base import Capabilities, InstanceSpec, SeatRef
from concile.providers.codex.cli import find_codex_bin
from concile.providers.codex.policy import resolve_codex_access_policy
from concile.providers.codex.session import CodexSeatSession, turn_extras
from concile.providers.driver_base import DriverBase


class CodexProviderDriver(DriverBase):
    """`ProviderDriver` of the `codex` driver kind."""

    def binary(self, inst: InstanceSpec) -> Optional[str]:
        return find_codex_bin()

    def open_session(self, inst: Any, seat: SeatRef) -> CodexSeatSession:
        """A seat session over the `CodexAdapter` bound to the built instance."""
        return CodexSeatSession(inst.spec, seat, self.bound_adapter(inst), inst.capabilities)

    def turn_extras(self, caps: Capabilities, facts: Mapping[str, Any]) -> Dict[str, Any]:
        return turn_extras(facts)

    def default_access_policy(self, inst: InstanceSpec, access_mode: str, *,
                              approval_bridge_enabled: bool) -> Dict[str, Any]:
        return resolve_codex_access_policy(access_mode, approval_bridge_enabled=approval_bridge_enabled)

    def steer(self, adapter: Any, text: str, *, room_id: str, seat: str, run_id: str, run_key: str,
              session_id: str, expected_turn_id: str = "") -> Dict[str, Any]:
        """Room steering: the adapter resolves the seat's active turn itself (`room_steer`)."""
        steer_turn = getattr(adapter, "steer_turn", None)
        if not callable(steer_turn):  # a room-only steering adapter (`steer_room`)
            return adapter.steer_room(room_id, text)
        return steer_turn(room_id=room_id, text=text, seat_handle=seat, run_id=run_id, expected_turn_id=expected_turn_id)

    def can_fork_session(self, adapter: Any) -> bool:
        return callable(getattr(adapter, "fork_thread", None))

    def fork_session(self, adapter: Any, native_session_id: str, *, window_tokens: Optional[int] = None) -> str:
        """Native `thread/fork` (`room_fork == "immediate"`); returns the new thread id."""
        overrides = {"model_context_window": window_tokens} if window_tokens is not None else {}
        result = adapter.fork_thread(native_session_id, **overrides)
        thread = result.get("thread") or result
        new_tid = str(thread.get("id") or result.get("thread_id") or "").strip()
        if not new_tid or new_tid == native_session_id:
            raise ValueError("Provider did not return a new thread ID.")
        return new_tid
