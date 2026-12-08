"""Process lifecycle and child environment (refactoring v1.1 task 1D, ported to the sota-1.2 line).

- `child_seat_env`: host env minus other drivers' credentials and internal `CONCILE_*`, plus overlay
  (incl. the Antigravity lean `GEMINI_HOME` overlay); adapter probes go through `run_probe`.
- `run_probe`: probes never inherit stdin and get the scrubbed environment.
- `terminate_tree`: a child that ignores SIGTERM is gone after `wait=True`, also from a daemon
  thread and after the leader exited (F01); pending background escalations are finished at
  interpreter exit; ESRCH/EPERM handling incl. zombie-only groups.
- `ConcileOrchestrator.close()`: admission closed, queued seats never reach a provider, shutdown
  order, and close during an Autopilot session with a rolling wave (dropped work is reaped on restart);
  a rolling-wave seat dropped from the queue completes as `interrupted`, the coordinator stops with
  reason `shutdown`, and the process exits.
"""

from __future__ import annotations

import concurrent.futures
import errno
import logging
import os
import signal
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

ROOT = Path(__file__).resolve().parents[1]
for _p in (ROOT, ROOT / "tests"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from concile.dispatch_models import SendRequest
from concile import agy_adapter, claude_adapter, hermes_adapter, proc_utils
from concile.event_log import EventLog
from concile.log import ROOT_LOGGER_NAME
from concile.orchestrator import ConcileOrchestrator, OrchestratorClosedError
from concile.proc_utils import (
    CREDENTIAL_ENV,
    child_seat_env,
    denied_credential_env,
    popen_group_kwargs,
    run_probe,
    terminate_tree,
)
from concile.redaction import TurnCancelledError, normalize_workspace_path

from replay.fake_provider import ScriptedProvider, scripted_providers
from replay.gates import ReplayGates, join_thread, wait_event

posix_only = pytest.mark.skipif(os.name != "posix", reason="process groups are POSIX-only")

_FAKE_SECRET = "fake-value-not-a-secret"


# --------------------------------------------------------------------------- child_seat_env


# Every location a driver's user configuration is read from (`config_referenced_env`).
CONFIG_LOCATION_VARS = ("CODEX_HOME", "CLAUDE_CONFIG_DIR", "XDG_CONFIG_HOME", "OPENCODE_CONFIG_DIR", "OPENCODE_CONFIG",
                        "OPENCODE_CONFIG_CONTENT", "PI_CODING_AGENT_DIR", "HERMES_HOME", "HERMES_MANAGED_DIR")


def isolate_provider_configs(monkeypatch: pytest.MonkeyPatch, home: Path) -> None:
    """Point every provider config location at an empty temp HOME (the real user's configs must not leak in)."""
    monkeypatch.setenv("HOME", str(home))
    for name in CONFIG_LOCATION_VARS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(proc_utils, "_OPENCODE_MANAGED_DIRS", (str(home / "managed-opencode"),))
    monkeypatch.setattr(proc_utils, "_HERMES_MANAGED_DEFAULT", str(home / "managed-hermes"))


@pytest.fixture
def host_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    isolate_provider_configs(monkeypatch, tmp_path / "home")
    for name in sorted({n for names in CREDENTIAL_ENV.values() for n in names}):
        monkeypatch.delenv(name, raising=False)
    for name in [n for n in os.environ if n.startswith("CONCILE_")]:
        monkeypatch.delenv(name, raising=False)
    for name in ("OPENAI_API_KEY", "CODEX_API_KEY", "ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN", "GEMINI_API_KEY",
                 "OPENROUTER_API_KEY", "NOUS_API_KEY", "ANTHROPIC_OAUTH_TOKEN", "GH_TOKEN", "HF_TOKEN",
                 "GOOGLE_APPLICATION_CREDENTIALS"):
        monkeypatch.setenv(name, _FAKE_SECRET)
    monkeypatch.setenv("CONCILE_DATA_DIR", "/tmp/concile-data")
    monkeypatch.setenv("CONCILE_LIVE_BACKEND_BEARER", _FAKE_SECRET)
    monkeypatch.setenv("CONCILE_CHILD_SEAT", "0")
    monkeypatch.setenv("UNRELATED_TOOL_SETTING", "keep")


def test_single_provider_drivers_only_keep_their_own_credentials(host_env):
    claude = child_seat_env("claude")
    assert {"ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN"} <= claude.keys()
    denied = {"OPENAI_API_KEY", "CODEX_API_KEY", "GEMINI_API_KEY", "OPENROUTER_API_KEY", "NOUS_API_KEY"}
    assert not denied & claude.keys()

    codex = child_seat_env("codex")
    assert {"OPENAI_API_KEY", "CODEX_API_KEY"} <= codex.keys()
    assert not {"ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN", "GEMINI_API_KEY", "OPENROUTER_API_KEY"} & codex.keys()

    agy = child_seat_env("antigravity")
    assert "GEMINI_API_KEY" in agy
    assert not {"OPENAI_API_KEY", "ANTHROPIC_API_KEY", "CODEX_API_KEY", "OPENROUTER_API_KEY"} & agy.keys()


def test_multi_provider_drivers_keep_every_model_key_they_read(host_env):
    pi = child_seat_env("pi")
    assert {"OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GEMINI_API_KEY", "OPENROUTER_API_KEY",
            "ANTHROPIC_OAUTH_TOKEN"} <= pi.keys()
    # Driver-specific logins of other CLIs are still denied.
    assert not {"CODEX_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN", "NOUS_API_KEY"} & pi.keys()

    hermes = child_seat_env("hermes")
    assert {"OPENAI_API_KEY", "OPENROUTER_API_KEY", "NOUS_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN"} <= hermes.keys()
    assert "CODEX_API_KEY" not in hermes and "ANTHROPIC_OAUTH_TOKEN" not in hermes


def test_generic_tool_credentials_and_host_env_are_inherited(host_env):
    for driver in list(CREDENTIAL_ENV) + ["unknown-driver"]:
        env = child_seat_env(driver)
        assert env["GH_TOKEN"] == env["HF_TOKEN"] == env["GOOGLE_APPLICATION_CREDENTIALS"] == _FAKE_SECRET
        assert env["UNRELATED_TOOL_SETTING"] == "keep" and env["PATH"] == os.environ["PATH"]


def test_internal_concile_vars_are_scrubbed_and_child_seat_forced(host_env):
    for driver in ("claude", "custom-agent"):
        env = child_seat_env(driver)
        assert [n for n in env if n.startswith("CONCILE_")] == ["CONCILE_CHILD_SEAT"]
        assert env["CONCILE_CHILD_SEAT"] == "1"
    assert os.environ["CONCILE_DATA_DIR"] == "/tmp/concile-data", "os.environ must not be mutated"
    assert os.environ["CONCILE_CHILD_SEAT"] == "0"


def test_aliases_and_unknown_drivers(host_env):
    assert child_seat_env("hermes_acp") == child_seat_env("hermes")
    assert child_seat_env("agy_acp") == child_seat_env("antigravity") == child_seat_env("acp")
    unknown = child_seat_env("custom-agent")
    assert not {n for names in CREDENTIAL_ENV.values() for n in names} & unknown.keys()
    # A name declared by two drivers stays visible to both.
    assert "OPENAI_API_KEY" not in denied_credential_env("codex")
    assert "OPENAI_API_KEY" not in denied_credential_env("pi")
    assert "OPENAI_API_KEY" in denied_credential_env("claude")


def test_overlay_is_applied_after_scrubbing(host_env):
    env = child_seat_env("claude", {"OPENAI_API_KEY": "instance-value", "CONCILE_CHILD_SEAT": "0", "X_MODE": "a"})
    assert env["OPENAI_API_KEY"] == "instance-value" and env["X_MODE"] == "a"
    assert env["CONCILE_CHILD_SEAT"] == "1", "an overlay must not clear the child-seat marker"
    with pytest.raises(TypeError):
        child_seat_env("claude", {"BAD": 1})  # type: ignore[dict-item]


def test_driver_is_mandatory(host_env):
    # The driver-less legacy forms (`child_seat_env()`, `child_seat_env(overlay)`) skipped the credential
    # denylist; every spawn site now names its driver, so they are rejected instead of silently unscrubbed.
    with pytest.raises(TypeError):
        child_seat_env()  # type: ignore[call-arg]
    with pytest.raises(TypeError):
        child_seat_env({"EXTRA": "1"})  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        child_seat_env(None)  # type: ignore[arg-type]


# --------------------------------------------------------------------------- run_probe


def test_run_probe_detaches_stdin_and_scrubs_env(host_env):
    seen: Dict[str, Any] = {}

    def _runner(argv: List[str], **kwargs: Any) -> "subprocess.CompletedProcess[str]":
        seen.update(kwargs, argv=argv)
        return subprocess.CompletedProcess(argv, 0, stdout="ok", stderr="")

    res = run_probe(["/bin/agy", "models"], driver="antigravity", timeout=3, runner=_runner)
    assert res is not None and res.stdout == "ok"
    assert seen["argv"] == ["/bin/agy", "models"] and seen["stdin"] is subprocess.DEVNULL
    assert seen["timeout"] == 3 and seen["capture_output"] and seen["text"] and seen["errors"] == "replace"
    assert seen["env"]["CONCILE_CHILD_SEAT"] == "1" and "OPENAI_API_KEY" not in seen["env"]
    for key, value in popen_group_kwargs().items():
        assert seen[key] == value


@pytest.mark.parametrize("exc", [FileNotFoundError(2, "missing"), subprocess.TimeoutExpired(["x"], 1)])
def test_run_probe_returns_none_when_probe_cannot_finish(host_env, exc):
    def _runner(argv: List[str], **kwargs: Any) -> "subprocess.CompletedProcess[str]":
        raise exc

    assert run_probe(["/bin/x", "--version"], driver="codex", timeout=1, runner=_runner) is None


@posix_only
def test_run_probe_real_process_gets_no_stdin(host_env):
    res = run_probe(["/bin/sh", "-c", "cat; echo \"seat=$CONCILE_CHILD_SEAT\""], driver="pi", timeout=10)
    assert res is not None and res.returncode == 0 and res.stdout.strip() == "seat=1"


def _probe_recorder(monkeypatch: pytest.MonkeyPatch, module: Any, stdout: str, seen: List[Dict[str, Any]]) -> None:
    def _run(argv: List[str], **kwargs: Any) -> "subprocess.CompletedProcess[str]":
        seen.append({"argv": list(argv), **kwargs})
        return subprocess.CompletedProcess(argv, 0, stdout=stdout, stderr="")

    monkeypatch.setattr(module.subprocess, "run", _run)


def test_adapter_probes_use_run_probe_with_their_driver_env(host_env, monkeypatch):
    seen: List[Dict[str, Any]] = []
    _probe_recorder(monkeypatch, claude_adapter, '{"loggedIn": true, "authMethod": "oauth"}', seen)
    status = claude_adapter.ClaudeCodeAdapter(claude_bin="/fake/claude").auth_status()
    assert status["loggedIn"] is True
    _probe_recorder(monkeypatch, hermes_adapter, "--output-format stream-json", seen)
    hermes_adapter.HermesAdapter(hermes_bin="/fake/hermes").probe_capabilities()
    _probe_recorder(monkeypatch, agy_adapter, "", seen)
    agy_adapter.AgyAdapter(agy_bin="/fake/agy").list_agents()
    assert [c["argv"][1:] for c in seen] == [["auth", "status"], ["chat", "--help"], ["acp", "--check"], ["agents"]]
    for call in seen:
        assert call["stdin"] is subprocess.DEVNULL and call["env"]["CONCILE_CHILD_SEAT"] == "1"
        assert "CONCILE_DATA_DIR" not in call["env"]
    claude_env, hermes_env, agy_env = seen[0]["env"], seen[1]["env"], seen[3]["env"]
    assert "ANTHROPIC_API_KEY" in claude_env and "OPENAI_API_KEY" not in claude_env
    assert "NOUS_API_KEY" in hermes_env and "CODEX_API_KEY" not in hermes_env
    assert "GEMINI_API_KEY" in agy_env and "ANTHROPIC_API_KEY" not in agy_env


def test_agy_seat_env_is_driver_scrubbed_with_lean_overlay(host_env, monkeypatch, tmp_path):
    # Antigravity overlays its private lean GEMINI_HOME on the driver-scrubbed seat environment.
    adapter = agy_adapter.AgyAdapter(agy_bin="/fake/agy", data_dir=tmp_path)
    lean_home = str(tmp_path / "lean-gemini")
    monkeypatch.setattr(adapter, "_lean_gemini_env",
                        lambda *_a, **_kw: (Path(lean_home), {"GEMINI_HOME": lean_home}))
    captured: Dict[str, Any] = {}

    def _popen(cmd: List[str], **kwargs: Any) -> Any:
        captured.update(kwargs, cmd=cmd)
        raise OSError(errno.ENOENT, "fake agy binary is not executable")

    monkeypatch.setattr(agy_adapter.subprocess, "Popen", _popen)
    with pytest.raises(OSError):
        adapter.run_turn("hello", access_mode="read-only", mcp_profile="lean")
    env = captured["env"]
    assert env["GEMINI_HOME"] == lean_home and env["CONCILE_CHILD_SEAT"] == "1"
    assert "GEMINI_API_KEY" in env
    assert not {"OPENAI_API_KEY", "ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN", "CONCILE_DATA_DIR"} & env.keys()


# --------------------------------------------------------------------------- terminate_tree (real processes)


def _spawn_term_ignoring() -> "subprocess.Popen[str]":
    """Leader and grandchild both ignore SIGTERM (ignored dispositions survive exec)."""
    proc = subprocess.Popen(
        ["/bin/sh", "-c", "trap '' TERM; sleep 60 & echo $!; echo ready; wait"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        text=True,
        **popen_group_kwargs(),
    )
    assert proc.stdout is not None
    grandchild = int(proc.stdout.readline().strip())
    assert proc.stdout.readline().strip() == "ready"
    proc._test_grandchild = grandchild  # type: ignore[attr-defined]
    return proc


def _group_gone(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return True
    except PermissionError:
        return False
    return False


def _cleanup(proc: "subprocess.Popen[str]") -> None:
    if not _group_gone(proc.pid):
        os.killpg(proc.pid, signal.SIGKILL)
    proc.wait(timeout=5)
    if proc.stdout is not None:
        proc.stdout.close()


@posix_only
def test_terminate_tree_wait_kills_child_ignoring_sigterm():
    proc = _spawn_term_ignoring()
    try:
        started = time.monotonic()
        assert terminate_tree(proc, grace=0.3, wait=True, kill_timeout=2.0) is True
        elapsed = time.monotonic() - started
        assert proc.returncode == -signal.SIGKILL
        assert _group_gone(proc.pid), "grandchild ignoring SIGTERM survived"
        assert elapsed < 0.3 + 2.0 + 1.0
    finally:
        _cleanup(proc)


@posix_only
def test_terminate_tree_wait_from_daemon_thread():
    proc = _spawn_term_ignoring()
    box: Dict[str, Any] = {}
    try:
        worker = threading.Thread(target=lambda: box.update(sent=terminate_tree(proc, grace=0.2, wait=True)),
                                  daemon=True, name="shutdown-daemon")
        worker.start()
        join_thread(worker, "terminate_tree in daemon thread", timeout=10)
        assert box["sent"] is True and proc.returncode is not None and _group_gone(proc.pid)
    finally:
        _cleanup(proc)


@posix_only
def test_pending_background_escalation_is_finished_at_exit():
    proc = _spawn_term_ignoring()
    try:
        # A long grace keeps the daemon reaper waiting, as at interpreter shutdown.
        assert terminate_tree(proc, grace=30.0, wait=False) is True
        time.sleep(0.2)
        assert not _group_gone(proc.pid), "SIGTERM is ignored, the group must still be alive"
        proc_utils._kill_pending_at_exit()
        deadline = time.monotonic() + 5
        while not _group_gone(proc.pid) and time.monotonic() < deadline:
            proc.poll()
            time.sleep(0.02)
        assert _group_gone(proc.pid)
    finally:
        _cleanup(proc)


@posix_only
def test_terminate_tree_on_exited_process_is_noop():
    proc = subprocess.Popen(["/bin/sh", "-c", "exit 0"], **popen_group_kwargs())
    proc.wait(timeout=5)
    assert terminate_tree(proc, grace=0.1, wait=True) is False


@posix_only
def test_orphaned_group_member_ignoring_sigterm_is_killed_after_leader_exit():
    # F01 + escalation: the leader exits at once, its SIGTERM-ignoring background job must not survive.
    proc = subprocess.Popen(["/bin/sh", "-c", "trap '' TERM; sleep 60 >/dev/null 2>&1 & echo $!"],
                            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, text=True, **popen_group_kwargs())
    assert proc.stdout is not None
    grandchild = int(proc.stdout.readline().strip())
    proc.wait(timeout=5)
    proc.stdout.close()
    try:
        assert not _group_gone(proc.pid)
        assert terminate_tree(proc, grace=0.2, wait=True, kill_timeout=2.0) is True
        assert _group_gone(proc.pid), "orphaned member ignoring SIGTERM survived"
        assert terminate_tree(proc, grace=0.1, wait=True) is False
    finally:
        if not _group_gone(proc.pid):
            os.killpg(proc.pid, signal.SIGKILL)
        try:
            os.kill(grandchild, signal.SIGKILL)
        except ProcessLookupError:
            pass


_AT_EXIT_SCRIPT = """
import subprocess, sys, threading
sys.path.insert(0, sys.argv[1])
from concile.proc_utils import popen_group_kwargs, terminate_tree
proc = subprocess.Popen(["/bin/sh", "-c", "trap '' TERM; sleep 60 & echo ready; wait"],
                        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, text=True, **popen_group_kwargs())
assert proc.stdout.readline().strip() == "ready"
print(proc.pid, flush=True)
box = {}
t = threading.Thread(target=lambda: box.update(sent=terminate_tree(proc, grace=30.0)), daemon=True)
t.start()
t.join(10)
assert box.get("sent") is True
# Interpreter exit while the daemon escalation still waits out its 30 s grace: atexit must SIGKILL.
"""


@posix_only
def test_background_escalation_from_daemon_thread_finishes_at_real_interpreter_exit():
    res = subprocess.run([sys.executable, "-c", _AT_EXIT_SCRIPT, str(ROOT)], stdin=subprocess.DEVNULL,
                         capture_output=True, text=True, timeout=30)
    assert res.returncode == 0, res.stderr
    pgid = int(res.stdout.strip().splitlines()[-1])
    deadline = time.monotonic() + 5
    while not _group_gone(pgid) and time.monotonic() < deadline:
        time.sleep(0.02)
    try:
        assert _group_gone(pgid), "SIGTERM-ignoring group outlived the interpreter that supervised it"
    finally:
        if not _group_gone(pgid):
            os.killpg(pgid, signal.SIGKILL)


# --------------------------------------------------------------------------- ESRCH / EPERM (mocked)


class _FakeProc:
    pid = 987_654

    def __init__(self) -> None:
        self.returncode: Optional[int] = None
        self.direct: List[str] = []

    def poll(self) -> Optional[int]:
        return self.returncode

    def wait(self, timeout: Optional[float] = None) -> int:
        if self.returncode is None:
            raise subprocess.TimeoutExpired("fake", timeout or 0)
        return self.returncode

    def terminate(self) -> None:
        self.direct.append("terminate")

    def kill(self) -> None:
        self.direct.append("kill")


@pytest.fixture
def fake_group(monkeypatch: pytest.MonkeyPatch):
    proc = _FakeProc()
    calls: List[int] = []
    behaviour: Dict[Any, Any] = {}

    def _killpg(pgid: int, sig: int) -> None:
        assert pgid == proc.pid
        calls.append(sig)
        action = behaviour.get(sig)
        if callable(action):
            action()
        elif isinstance(action, BaseException):
            raise action

    monkeypatch.setattr(proc_utils.os, "getpgid", lambda pid: pid)
    monkeypatch.setattr(proc_utils.os, "getpgrp", lambda: 1)
    monkeypatch.setattr(proc_utils.os, "killpg", _killpg)
    monkeypatch.setattr(proc_utils, "_IS_POSIX", True)
    # `ps` view of the fake group on EPERM: by default one live member that is not ours.
    behaviour["members"] = ["S"]
    monkeypatch.setattr(proc_utils, "_group_member_states",
                        lambda pgid: (pgid == proc.pid or None) and behaviour["members"])
    return proc, calls, behaviour


@pytest.fixture
def concile_caplog(caplog: pytest.LogCaptureFixture):
    """`caplog` for the `concile` logger tree, which does not propagate to the root logger."""
    root = logging.getLogger(ROOT_LOGGER_NAME)
    root.addHandler(caplog.handler)
    try:
        yield caplog
    finally:
        root.removeHandler(caplog.handler)


def test_esrch_means_gone_and_never_escalates(fake_group):
    proc, calls, behaviour = fake_group

    def _exit_on_term() -> None:
        proc.returncode = -15

    behaviour[signal.SIGTERM] = _exit_on_term
    behaviour[0] = ProcessLookupError(errno.ESRCH, "No such process")
    assert terminate_tree(proc, grace=0.2, wait=True) is True
    assert calls[0] == signal.SIGTERM and signal.SIGKILL not in calls and not proc.direct


def test_esrch_as_plain_oserror_is_gone(fake_group):
    proc, calls, behaviour = fake_group
    behaviour[signal.SIGTERM] = lambda: setattr(proc, "returncode", -15)
    behaviour[0] = OSError(errno.ESRCH, "No such process")
    assert terminate_tree(proc, grace=0.2, wait=True) is True
    assert signal.SIGKILL not in calls


def test_eperm_on_existing_foreign_group_is_logged_not_escalated(fake_group, concile_caplog):
    proc, calls, behaviour = fake_group
    # Our leader exited and was reaped, yet a group with its id answers EPERM: not ours any more.
    behaviour[signal.SIGTERM] = lambda: setattr(proc, "returncode", -15)
    behaviour[0] = PermissionError(errno.EPERM, "Operation not permitted")
    with concile_caplog.at_level(logging.WARNING, logger=ROOT_LOGGER_NAME):
        assert terminate_tree(proc, grace=0.2, wait=True) is True
    assert signal.SIGKILL not in calls and "kill" not in proc.direct
    assert any("no longer ours" in r.getMessage() for r in concile_caplog.records if r.name == "concile.proc_utils")


@pytest.mark.parametrize("members", [["Z"], ["Z+", "Zs"], []])
def test_eperm_on_zombie_only_group_counts_as_gone_without_warning(fake_group, concile_caplog, members):
    # macOS answers EPERM (not ESRCH) for a group whose remaining members are all zombies; nothing can
    # run there any more, so this is a normal end of the tree, not a foreign group.
    proc, calls, behaviour = fake_group
    behaviour[signal.SIGTERM] = lambda: setattr(proc, "returncode", -15)
    behaviour[0] = PermissionError(errno.EPERM, "Operation not permitted")
    behaviour["members"] = members
    with concile_caplog.at_level(logging.DEBUG, logger=ROOT_LOGGER_NAME):
        assert terminate_tree(proc, grace=0.2, wait=True) is True
    assert signal.SIGKILL not in calls and "kill" not in proc.direct
    assert not [r for r in concile_caplog.records if r.name == "concile.proc_utils" and r.levelno >= logging.WARNING]
    assert proc_utils._killpg(proc.pid, 0) == proc_utils._GONE


@pytest.mark.parametrize("members", [["Z", "S"], None])
def test_eperm_with_live_or_unknown_members_stays_denied(fake_group, members):
    proc, calls, behaviour = fake_group
    behaviour[0] = PermissionError(errno.EPERM, "Operation not permitted")
    behaviour["members"] = members
    assert proc_utils._killpg(proc.pid, 0) == proc_utils._DENIED


@posix_only
def test_real_zombie_only_group_is_not_reported_as_foreign():
    """Real kernel check: a group whose only member is an unreaped zombie (parent = our child)."""
    script = (
        "import os, sys\n"
        "home = os.getpgrp()\n"
        "os.setpgid(0, 0)\n"  # lead a new group X ...
        "x = os.getpgrp()\n"
        "g = os.fork()\n"
        "if g == 0:\n"
        "    sys.stdin.readline()\n"  # G (member of X) exits once told to
        "    os._exit(0)\n"
        "os.setpgid(0, home)\n"  # ... and leave it: X now only holds G, which we never reap
        "print(x, g, flush=True)\n"
        "sys.stdin.readline()\n"
    )
    parent = subprocess.Popen([sys.executable, "-c", script], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              text=True)
    assert parent.stdout is not None and parent.stdin is not None
    try:
        x, g = (int(v) for v in parent.stdout.readline().split())
        assert proc_utils._killpg(x, 0) == proc_utils._SENT  # G alive
        os.kill(g, signal.SIGTERM)
        deadline = time.monotonic() + 10
        # `ps` may add flags to the state (macOS reports `Z<` for a raised-priority zombie); production
        # classifies by the leading `Z` (`_classify_eperm`), so the test does too.
        def zombie_only() -> bool:
            states = proc_utils._group_member_states(x) or []
            return len(states) == 1 and states[0].startswith("Z")

        while not zombie_only() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert zombie_only(), f"G must be an unreaped zombie in group X: {proc_utils._group_member_states(x)}"
        # macOS: EPERM -> classified as gone; Linux signals zombies successfully -> sent. Never "denied".
        assert proc_utils._killpg(x, 0) in (proc_utils._GONE, proc_utils._SENT)
    finally:
        parent.stdin.close()
        parent.wait(timeout=10)
        parent.stdout.close()


def test_eperm_on_sigterm_falls_back_to_leader_with_warning(fake_group, concile_caplog):
    proc, calls, behaviour = fake_group
    behaviour[signal.SIGTERM] = PermissionError(errno.EPERM, "Operation not permitted")
    with concile_caplog.at_level(logging.WARNING, logger=ROOT_LOGGER_NAME):
        proc_utils._send(proc, proc.pid, signal.SIGTERM)
    assert proc.direct == ["terminate"]
    assert any("EPERM" in r.getMessage() for r in concile_caplog.records if r.name == "concile.proc_utils")


def test_group_still_alive_after_grace_gets_sigkill_after_existence_check(fake_group):
    proc, calls, behaviour = fake_group
    behaviour[signal.SIGKILL] = lambda: setattr(proc, "returncode", -9)

    def _probe() -> None:
        if proc.returncode is not None:
            raise ProcessLookupError(errno.ESRCH, "No such process")

    behaviour[0] = _probe
    assert terminate_tree(proc, grace=0.1, wait=True) is True
    kill_at = calls.index(signal.SIGKILL)
    assert calls[0] == signal.SIGTERM and calls[kill_at - 1] == 0, "SIGKILL must follow an existence probe"
    assert calls.count(signal.SIGKILL) == 1


# --------------------------------------------------------------------------- orchestrator close()


def _seat(handle: str, provider: str, model: str) -> Dict[str, Any]:
    return {"handle": handle, "provider": provider, "label": handle.capitalize(), "model": model,
            "effort": "medium", "access_mode": "full-access", "enabled": True}


class _CloseHarness:
    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("CONCILE_DATA_DIR", str(tmp_path / "data"))
        monkeypatch.setenv("CONCILE_LANG", "en")
        ws = tmp_path / "ws"
        ws.mkdir()
        self.gates = ReplayGates()
        self.providers = scripted_providers(self.gates)
        self.log = EventLog(db_path=tmp_path / "concile.db")
        self.orch = ConcileOrchestrator(event_log=self.log, **self.providers)
        room = self.log.create_room(
            title="Close order",
            workspace_path=normalize_workspace_path(str(ws)),
            seat_configs=[_seat("codex", "codex", "gpt-6.2-sol"), _seat("pi", "pi", "anthropic/claude-sonnet-4-5")],
            default_access_mode="read-only",
        )
        self.room_id = room["room_id"]
        self.order: List[str] = []

    def record(self, monkeypatch: pytest.MonkeyPatch, obj: Any, attr: str, label: str) -> None:
        orig = getattr(obj, attr)

        def _wrapped(*args: Any, **kwargs: Any) -> Any:
            self.order.append(label)
            return orig(*args, **kwargs)

        monkeypatch.setattr(obj, attr, _wrapped)

    def close(self) -> None:
        self.gates.abort()
        for p in self.providers.values():
            p.close()
        self.orch.close()
        self.log.close()


@pytest.fixture
def close_harness(tmp_path, monkeypatch):
    h = _CloseHarness(tmp_path, monkeypatch)
    yield h
    h.close()


def test_close_rejects_new_work_and_is_idempotent(close_harness, monkeypatch):
    h = close_harness
    h.record(monkeypatch, h.orch.scheduler, "stop", "scheduler.stop")
    h.orch.close()
    h.orch.close()
    assert h.order == ["scheduler.stop"], "second close() must be a no-op"
    with pytest.raises(OrchestratorClosedError, match="draining"):
        h.orch.send_message(SendRequest(room_id=h.room_id, prompt="@codex hello"))
    with pytest.raises(OrchestratorClosedError):
        h.orch.steer_seat(h.room_id, "focus", seat_handle="codex")
    assert not h.providers["codex"].calls
    # An injected event log belongs to the caller and stays usable.
    assert h.log.get_room(h.room_id) is not None


def test_close_interrupts_running_seat_and_queued_seat_never_starts(close_harness, monkeypatch):
    h = close_harness
    # One seat worker: @codex streams, @pi waits in the executor queue behind it.
    h.orch.executors.seat.shutdown(wait=True)
    h.orch.executors.seat = concurrent.futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix="concile-chat-test")
    h.providers["codex"].script("stream_until_cancel")
    h.record(monkeypatch, h.orch.scheduler, "stop", "scheduler.stop")
    h.record(monkeypatch, h.providers["codex"], "cancel", "interrupt:codex")
    h.record(monkeypatch, h.orch.executors.seat, "shutdown", "pool.shutdown")
    h.record(monkeypatch, h.orch.executors.coord, "shutdown", "coord_pool.shutdown")
    h.record(monkeypatch, h.log.coalescer, "flush_all", "flush")
    h.record(monkeypatch, h.providers["codex"], "close", "adapter.close:codex")
    h.record(monkeypatch, h.orch.ledger, "release_owner_leases", "release_leases")

    out = h.orch.send_message(SendRequest(room_id=h.room_id, prompt="@codex @pi Write a long report", wait_seconds=0))
    h.gates.wait_passed("codex:streaming")
    assert not h.gates.passed("pi:entered")
    started = time.monotonic()
    h.orch.close(timeout=10.0, pool_timeout=2.0)
    assert time.monotonic() - started < 10.0

    assert h.providers["pi"].calls == [], "a seat queued at close() must never reach its provider"
    run = h.log.get_run(out["run_id"])
    assert run is not None and run["status"] != "running"
    assert run["seat_states"]["pi"]["status"] in ("interrupted", "cancelled")
    order = h.order
    assert order[0] == "scheduler.stop"
    expected = ["interrupt:codex", "coord_pool.shutdown", "pool.shutdown", "flush", "adapter.close:codex",
                "release_leases"]
    assert [step for step in order if step in expected] == expected, order


def test_close_closes_owned_event_log(tmp_path, monkeypatch):
    monkeypatch.setenv("CONCILE_DATA_DIR", str(tmp_path / "data"))
    providers = scripted_providers(ReplayGates())
    orch = ConcileOrchestrator(**providers)
    orch.close()
    with pytest.raises(RuntimeError, match="closed"):
        orch.log.get_room("missing")


# --------------------------------------------------------------------------- close() during Autopilot


class _FnProvider(ScriptedProvider):
    """ScriptedProvider whose turn body is a function of the turn number; records every turn start."""

    def __init__(self, name: str, gates: ReplayGates, order: List[str], body: Any) -> None:
        super().__init__(name, gates)
        self._order = order
        self._body = body

    def run_turn(self, prompt: str, **kw: Any) -> Dict[str, Any]:
        with self._lock:
            self._turn_counter += 1
            turn_no = self._turn_counter
            self.calls.append({"prompt": prompt, "run_key": kw.get("run_key")})
        self._order.append(f"turn:{self.name}#{turn_no}")
        tid = f"{self.name}_thread_1"
        if kw.get("on_session_bound"):
            kw["on_session_bound"](tid, f"{self.name}_fake")
        if kw.get("on_turn_started"):
            kw["on_turn_started"](tid, f"{self.name}_turn_{turn_no}")
        if kw.get("on_context_delivered"):
            kw["on_context_delivered"]()
        self.gates.mark(f"{self.name}:entered#{turn_no}")
        text = self._body(self, turn_no, tid)
        return {"transport": f"{self.name}_fake", "thread_id": tid, "session_id": tid,
                "turn_id": f"{self.name}_turn_{turn_no}", "model": kw.get("model") or f"{self.name}-m1",
                "effort": "medium", "thinking": "", "response": text, "prompt_delivered": True,
                "usage": {"input_tokens": 10, "output_tokens": 5}}


def _dead_pid() -> int:
    proc = subprocess.Popen([sys.executable, "-c", "pass"], stdin=subprocess.DEVNULL)
    proc.wait(timeout=10)
    return proc.pid


def test_close_during_autopilot_rolling_wave_starts_no_wave_after_adapter_close(tmp_path, monkeypatch):
    """close() while an Autopilot session runs a rolling wave (delta sota-1.2 T-1).

    @codex rolls into wave 2 while @pi (unresponsive to interrupts) still runs wave 1. A second
    room's run is queued behind a busy coordinator pool (an Autopilot session no longer occupies a
    coordinator worker, T-6: a blocker job does). close() must cancel the session, drop the queued run
    (`cancel_futures`), close the adapters, and no provider turn may start afterwards, not even when
    @pi finally returns and the coordinator wakes up. The dropped run stays `running` until startup
    reaping after a restart turns its seat into `interrupted`.
    """
    monkeypatch.setenv("CONCILE_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("CONCILE_LANG", "en")
    ws = tmp_path / "ws"
    ws.mkdir()
    db_path = tmp_path / "concile.db"
    gates = ReplayGates()
    order: List[str] = []
    release_pi = threading.Event()
    release_blocker = threading.Event()

    def _codex(provider: ScriptedProvider, turn_no: int, tid: str) -> str:
        if turn_no == 1:
            (ws / "codex_step1.txt").write_text("1\n", encoding="utf-8")
            return 'Step 1 done.\n[CONCILE_STATUS status=continue reason="step 2 next"]'
        provider._wait(provider._cancel_ev, "cancel()")  # wave 2 runs until close() interrupts it
        raise TurnCancelledError("codex turn cancelled", partial_text="", thread_id=tid)

    def _pi(_provider: ScriptedProvider, _turn_no: int, _tid: str) -> str:
        wait_event(release_pi, "release of the unresponsive @pi turn")  # ignores interrupts
        return 'Long job done.\n[CONCILE_STATUS status=done reason="finished"]'

    providers: Dict[str, ScriptedProvider] = dict(scripted_providers(gates))
    providers["codex"] = _FnProvider("codex", gates, order, _codex)
    providers["pi"] = _FnProvider("pi", gates, order, _pi)
    providers["claude"] = _FnProvider("claude", gates, order, lambda *_a: "late answer")
    for name, prov in providers.items():
        orig_close = prov.close

        def _close(_name: str = name, _orig: Any = orig_close) -> None:
            order.append(f"adapter.close:{_name}")
            _orig()

        monkeypatch.setattr(prov, "close", _close)

    log = EventLog(db_path=db_path)
    orch = ConcileOrchestrator(event_log=log, **providers)
    orch.autopilot.rolling_grace_s = 0.05
    # One coordinator worker: a blocker job occupies it, the second room's run queues behind it.
    orch.executors.coord.shutdown(wait=True)
    orch.executors.coord = concurrent.futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix="concile-coord-test")
    try:
        room_a = log.create_room(
            title="Rolling close", workspace_path=normalize_workspace_path(str(ws)),
            seat_configs=[_seat("codex", "codex", "gpt-6.2-sol"), _seat("pi", "pi", "anthropic/claude-sonnet-4-5")],
            default_access_mode="full-access", auto_mode="complete", auto_max_rounds=5,
        )["room_id"]
        room_b = log.create_room(
            title="Queued", workspace_path=normalize_workspace_path(str(ws)),
            seat_configs=[_seat("claude", "claude", "claude-opus-5")], default_access_mode="read-only",
        )["room_id"]
        orch.send_message(SendRequest(room_id=room_a, prompt="Build it in parallel", wait_seconds=0))
        gates.wait_passed("pi:entered#1")
        gates.wait_passed("codex:entered#2")  # rolling wave 2 started while @pi still runs wave 1
        assert orch.autopilot._sessions.get(room_a)
        orch.executors.coord.submit(wait_event, release_blocker, "release of the coordinator-pool blocker")
        queued = orch.send_message(SendRequest(room_id=room_b, prompt="@claude hello", wait_seconds=0))
        assert not gates.passed("claude:entered#1")

        orch.close(timeout=0.5, pool_timeout=0.5)

        close_at = next(i for i, step in enumerate(order) if step.startswith("adapter.close:"))
        assert "codex" in "".join(providers["codex"].cancel_keys), "the live wave-2 turn was not interrupted"
        with pytest.raises(OrchestratorClosedError):
            orch.send_message(SendRequest(room_id=room_a, prompt="more", wait_seconds=0))

        # The unresponsive turn returns only now; the coordinator wakes up and must stop, not roll on.
        release_pi.set()
        deadline = time.monotonic() + 10
        while orch.autopilot._sessions.get(room_a) and time.monotonic() < deadline:
            time.sleep(0.02)
        assert not orch.autopilot._sessions.get(room_a), "Autopilot coordinator did not stop after close()"
        assert not [step for step in order[close_at:] if step.startswith("turn:")], order
        assert len(providers["codex"].calls) == 2 and len(providers["pi"].calls) == 1
        assert providers["claude"].calls == [], "a run queued at close() must never reach its provider"
        assert log.list_active_runs(room_id=room_a) == []
        dropped = log.get_run(queued["run_id"])
        assert dropped is not None and dropped["status"] == "running"
    finally:
        release_pi.set()
        release_blocker.set()
        gates.abort()
        orch.close()
        log.close()

    # Restart: the dropped run's owner process is gone, startup reaping interrupts its seat.
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute("UPDATE runs SET owner_pid = ? WHERE status = 'running'", (_dead_pid(),))
    conn.close()
    restarted = EventLog(db_path=db_path)
    try:
        assert restarted.list_active_runs() == []
        reaped = restarted.get_run(queued["run_id"])
        assert reaped is not None and reaped["status"] != "running"
        assert reaped["seat_states"]["claude"]["status"] == "interrupted"
    finally:
        restarted.close()


# --------------------------------------------------------------------------- close() with a queued rolling wave


class _SubmitTrackingPool(concurrent.futures.ThreadPoolExecutor):
    """Seat pool that records every submitted future, so a test can wait for a rolling wave to queue."""

    def __init__(self, max_workers: int) -> None:
        super().__init__(max_workers=max_workers, thread_name_prefix="concile-chat-test")
        self.futures: List["concurrent.futures.Future[Any]"] = []
        self._submitted = threading.Condition()

    def submit(self, fn: Any, *args: Any, **kwargs: Any) -> "concurrent.futures.Future[Any]":
        fut = super().submit(fn, *args, **kwargs)
        with self._submitted:
            self.futures.append(fut)
            self._submitted.notify_all()
        return fut

    def wait_submitted(self, count: int, timeout: float = 20.0) -> None:
        with self._submitted:
            if not self._submitted.wait_for(lambda: len(self.futures) >= count, timeout):
                raise AssertionError(f"only {len(self.futures)} of {count} seat futures were submitted")


class _QueuedWaveScenario:
    """Autopilot rolling session whose wave-2 seat future is still queued when `close()` drops it.

    One seat worker: wave 1 runs @codex, then the unresponsive @pi (it ignores interrupts) occupies
    the worker; @codex's rolling wave 2 therefore waits in the executor queue. The caller sets
    `CONCILE_DATA_DIR` before constructing it (monkeypatch in-process, `env` in a subprocess).
    """

    def __init__(self, tmp_path: Path) -> None:
        ws = tmp_path / "ws"
        ws.mkdir()
        self.gates = ReplayGates()
        self.order: List[str] = []
        self.release_pi = threading.Event()

        def _codex(_provider: ScriptedProvider, turn_no: int, _tid: str) -> str:
            (ws / f"codex_step{turn_no}.txt").write_text(f"{turn_no}\n", encoding="utf-8")
            return f'Step {turn_no} done.\n[CONCILE_STATUS status=continue reason="step {turn_no + 1} next"]'

        def _pi(_provider: ScriptedProvider, _turn_no: int, _tid: str) -> str:
            wait_event(self.release_pi, "release of the unresponsive @pi turn")
            return 'Long job done.\n[CONCILE_STATUS status=done reason="finished"]'

        self.providers: Dict[str, ScriptedProvider] = dict(scripted_providers(self.gates))
        self.providers["codex"] = _FnProvider("codex", self.gates, self.order, _codex)
        self.providers["pi"] = _FnProvider("pi", self.gates, self.order, _pi)
        self.log = EventLog(db_path=tmp_path / "concile.db")
        self.orch = ConcileOrchestrator(event_log=self.log, **self.providers)
        self.orch.autopilot.rolling_grace_s = 0.05
        self.orch.executors.seat.shutdown(wait=True)
        self.pool = _SubmitTrackingPool(max_workers=1)
        self.orch.executors.seat = self.pool
        self.room_id = self.log.create_room(
            title="Queued rolling wave", workspace_path=normalize_workspace_path(str(ws)),
            seat_configs=[_seat("codex", "codex", "gpt-6.2-sol"), _seat("pi", "pi", "anthropic/claude-sonnet-4-5")],
            default_access_mode="full-access", auto_mode="complete", auto_max_rounds=5,
        )["room_id"]
        self.root_run_id = ""
        self.coordinator_done: Optional[threading.Event] = None

    def close_with_queued_wave(self) -> "concurrent.futures.Future[Any]":
        """Start the session, wait until @codex's wave 2 is queued, close; return the dropped future."""
        out = self.orch.send_message(SendRequest(room_id=self.room_id, prompt="Build it in parallel", wait_seconds=0))
        self.root_run_id = out["run_id"]
        # Set only when the coordinator loop returns (the root run is not a detached wave).
        self.coordinator_done = self.orch.runs.run_events[self.root_run_id]
        self.gates.wait_passed("pi:entered#1")  # @pi now holds the only seat worker
        self.pool.wait_submitted(3)  # wave 1 (@codex, @pi) + rolling wave 2 (@codex)
        wave2 = self.pool.futures[2]
        assert not wave2.done() and not wave2.running(), "wave 2 must still be queued behind @pi"
        self.orch.close(timeout=0.2, pool_timeout=0.2)
        assert wave2.cancelled(), "close() must drop the queued wave-2 seat future"
        return wave2

    def teardown(self) -> None:
        self.release_pi.set()
        self.gates.abort()
        self.orch.close()
        self.log.close()


def test_close_completes_dropped_rolling_wave_and_coordinator_stops_with_shutdown(tmp_path, monkeypatch):
    """A rolling-wave seat future dropped by `cancel_futures` must still complete its bookkeeping.

    Regression: the dropped seat stayed in `active_seat_waves`, so the Autopilot coordinator waited
    for it forever and the interpreter could not exit. Now the seat ends `interrupted`, the
    coordinator stops with reason `shutdown` (not `user_stop`) and its thread terminates.
    """
    monkeypatch.setenv("CONCILE_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("CONCILE_LANG", "en")
    sc = _QueuedWaveScenario(tmp_path)
    try:
        sc.close_with_queued_wave()
        sc.release_pi.set()  # the unresponsive wave-1 turn returns only after close()
        assert sc.coordinator_done is not None
        wait_event(sc.coordinator_done, "Autopilot coordinator exit after close()")
        stopper = threading.Thread(target=sc.orch.executors.coord.shutdown, kwargs={"wait": True})
        stopper.start()
        join_thread(stopper, "coordinator pool threads")

        assert len(sc.providers["codex"].calls) == 1, "the dropped wave must never reach its provider"
        assert not sc.orch.autopilot._sessions.get(sc.room_id)
        assert sc.log.list_active_runs(room_id=sc.room_id) == []
        runs = {r["run_id"]: r for r in sc.log.list_runs(sc.room_id)}
        waves = [r for rid, r in runs.items() if rid != sc.root_run_id]
        assert len(waves) == 1, runs
        dropped = sc.log.get_run(waves[0]["run_id"])
        assert dropped is not None and dropped["status"] != "running"
        seat = dropped["seat_states"]["codex"]
        assert seat["status"] == "interrupted"
        assert seat["error"] == "Not started: Concile shut down before this turn began."
        assert sc.log.get_run(sc.root_run_id)["status"] != "running"

        stops = [(e.get("metadata") or {}) for e in sc.log.list_events(sc.room_id)
                 if (e.get("metadata") or {}).get("autopilot_event") in ("stop_andon", "stop_done")]
        assert [m.get("reason_code") for m in stops] == ["shutdown"], stops
        assert stops[0]["resumable"] is True
    finally:
        sc.teardown()


_EXIT_SCRIPT = """
import sys
from pathlib import Path
sys.path[:0] = [sys.argv[1], sys.argv[1] + "/tests"]
import test_concile_proc_lifecycle as T
sc = T._QueuedWaveScenario(Path(sys.argv[2]))
sc.close_with_queued_wave()
sc.release_pi.set()
print("closed", flush=True)
"""


def test_process_exits_after_close_drops_a_queued_rolling_wave(tmp_path):
    """The real interpreter exit must not hang on the Autopilot coordinator thread after `close()`."""
    env = dict(os.environ, CONCILE_DATA_DIR=str(tmp_path / "data"), CONCILE_LANG="en")
    try:
        proc = subprocess.run(
            [sys.executable, "-c", _EXIT_SCRIPT, str(ROOT), str(tmp_path)],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            universal_newlines=True, env=env, timeout=60, check=False,
        )
    except subprocess.TimeoutExpired as exc:
        err = exc.stderr.decode("utf-8", "replace") if isinstance(exc.stderr, bytes) else (exc.stderr or "")
        pytest.fail(f"process did not exit after close(): {err[-2000:]}")
    assert proc.returncode == 0, proc.stderr[-2000:]
    assert proc.stdout.strip().splitlines()[-1] == "closed"
