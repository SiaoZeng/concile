"""Small helpers shared by replay tests: stub binaries and thread-safe adapter callback recorders."""

from __future__ import annotations

import stat
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .gates import DEFAULT_TIMEOUT, GateTimeout

_STUB_BODY = """#!/bin/sh
# Concile replay stub: adapters only resolve this path; the replay harness intercepts Popen.
echo "concile replay stub must never be executed" >&2
exit 97
"""


def make_stub_bin(directory: Path, name: str) -> str:
    """Create an executable placeholder so adapters' binary discovery succeeds without real CLIs."""
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    path.write_text(_STUB_BODY, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return str(path)


class CallbackRecorder:
    """Records adapter callbacks (`on_delta`, `on_session_bound`, ...) and lets tests wait on them."""

    def __init__(self) -> None:
        self._cond = threading.Condition()
        self.calls: List[Tuple[str, Tuple[Any, ...]]] = []

    def _record(self, name: str, *args: Any) -> None:
        with self._cond:
            self.calls.append((name, args))
            self._cond.notify_all()

    # Adapter callback signatures --------------------------------------------------------------
    def on_delta(self, full_text: str, chunk: str) -> None:
        self._record("delta", full_text, chunk)

    def on_thinking(self, full_text: str, chunk: str) -> None:
        self._record("thinking", full_text, chunk)

    def on_status(self, text: str) -> None:
        self._record("status", text)

    def on_session_bound(self, session_id: str, transport: str) -> None:
        self._record("session_bound", session_id, transport)

    def on_context_delivered(self) -> None:
        self._record("context_delivered")

    def on_turn_started(self, thread_id: str, turn_id: str) -> None:
        self._record("turn_started", thread_id, turn_id)

    def on_commands_updated(self, commands: List[Dict[str, Any]]) -> None:
        self._record("commands_updated", [c.get("name") for c in commands])

    # Queries -----------------------------------------------------------------------------------
    def names(self) -> List[str]:
        with self._cond:
            return [n for n, _ in self.calls]

    def of(self, name: str) -> List[Tuple[Any, ...]]:
        with self._cond:
            return [args for n, args in self.calls if n == name]

    def last(self, name: str) -> Optional[Tuple[Any, ...]]:
        found = self.of(name)
        return found[-1] if found else None

    def wait_for(self, name: str, predicate: Any = None, timeout: float = DEFAULT_TIMEOUT) -> Tuple[Any, ...]:
        def _hit() -> Optional[Tuple[Any, ...]]:
            for n, args in self.calls:
                if n == name and (predicate is None or predicate(*args)):
                    return args
            return None

        with self._cond:
            if not self._cond.wait_for(lambda: _hit() is not None, timeout):
                raise GateTimeout(f"callback {name!r} not observed; calls={[n for n, _ in self.calls]}")
            found = _hit()
            assert found is not None
            return found


def isolate_env(monkeypatch: Any, tmp_path: Path) -> None:
    """Point provider config lookups at empty temp dirs (never the user's ~/.codex etc.).

    HOME is redirected too: the AGY lean profile (`prepare_agy_lean_gemini_dir`) links entries of
    ``~/.gemini`` into the per-test data dir and must not see the real home directory.
    """
    # Distinctive name: the recorder's leak audit treats the home directory's name as a user name.
    home = tmp_path / "replayhome"
    home.mkdir(exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    codex_home = tmp_path / "codex_home"
    codex_home.mkdir(exist_ok=True)
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    monkeypatch.delenv("CONCILE_CODEX_MCP_ALLOWLIST", raising=False)
    brain = tmp_path / "agy_brain"
    brain.mkdir(exist_ok=True)
    monkeypatch.setenv("CONCILE_AGY_BRAIN_ROOT", str(brain))
    monkeypatch.setenv("CONCILE_LANG", "en")
    for var in ("CONCILE_PI_BIN", "CONCILE_AGY_BIN", "CONCILE_OPENCODE_BIN", "CONCILE_HERMES_BIN",
                # AGY transport/profile overrides would silently switch the adapter path under test.
                "CONCILE_AGY_TRANSPORT", "CONCILE_AGY_LEAN_HOME"):
        monkeypatch.delenv(var, raising=False)
