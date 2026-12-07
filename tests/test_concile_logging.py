"""Tests for Concile logging (`concile/log.py`): sinks, privacy, redaction and critical-path counters."""

from __future__ import annotations

import json
import logging
import os
import stat
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional

import pytest

import concile_server
from concile.dispatch_models import SendRequest
from concile import log as log_mod
from concile.codex_adapter import CodexAppServerClient
from concile.event_log import EventLog
from concile.log import (
    CRITICAL_CODEX_READER,
    CRITICAL_LEASE_HEARTBEAT,
    CRITICAL_PATHS,
    CRITICAL_SCHEDULER_TICK,
    LOG_BACKUP_COUNT,
    LOG_FILE_ENV,
    LOG_LEVEL_ENV,
    LOG_MAX_BYTES,
    ROOT_LOGGER_NAME,
    PrivateRotatingFileHandler,
    RedactingFormatter,
    configure_logging,
    critical_error_counts,
    get_logger,
    owner_log_file,
    resolve_log_level,
    setup_logging,
    shutdown_logging,
    warn_critical,
)
from concile.orchestrator import ConcileOrchestrator
from concile.providers.transport import rpc_connection
from concile.providers.transport.rpc_connection import RpcConnectionClosed
from concile.scheduler import ConcileScheduler
from concile.turns.waves import InflightRun
from concile.worker import WorkerError, WorkerServer, _rotate_worker_log
from replay.fake_popen import ReplayProcessFactory
from replay.harness import isolate_env, make_stub_bin
from replay.transcript import parse_transcript

# Built at runtime so no credential-shaped literal sits in the repository.
_FAKE_API_KEY = "sk-" + "a1B2c3D4" * 4
_FAKE_GH_TOKEN = "ghp_" + "Zx9Yw8Vu7T" * 3


class _ListHandler(logging.Handler):
    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self.records: List[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


class _FirstPerKeyLimiter:
    """Deterministic stand-in for `RateLimiter`: first record per key, then silence."""

    def __init__(self) -> None:
        self.seen: Dict[str, int] = {}

    def allow(self, key: str) -> bool:
        self.seen[key] = self.seen.get(key, 0) + 1
        return self.seen[key] == 1


def _primary_handler() -> Optional[logging.Handler]:
    for handler in logging.getLogger(ROOT_LOGGER_NAME).handlers:
        if getattr(handler, "_concile_role", None) == "primary":
            return handler
    return None


@pytest.fixture(autouse=True)
def _isolated_concile_logger(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Restore the process-wide primary sink and root level; drop any owner sink."""
    monkeypatch.delenv(LOG_LEVEL_ENV, raising=False)
    monkeypatch.delenv(LOG_FILE_ENV, raising=False)
    get_logger("concile")  # make sure the primary sink exists before we snapshot it
    root = logging.getLogger(ROOT_LOGGER_NAME)
    saved_level = root.level
    saved_primary = _primary_handler()
    shutdown_logging()
    try:
        yield
    finally:
        shutdown_logging()
        current = _primary_handler()
        if current is not saved_primary:
            if current is not None:
                root.removeHandler(current)
                current.close()
            if saved_primary is not None:
                root.addHandler(saved_primary)
        root.setLevel(saved_level)


@pytest.fixture
def capture_concile_log() -> Iterator[_ListHandler]:
    """Attach a handler directly to the `concile` logger (it does not propagate to root)."""
    logger = logging.getLogger(ROOT_LOGGER_NAME)
    handler = _ListHandler()
    old_level = logger.level
    logger.addHandler(handler)
    logger.setLevel(logging.DEBUG)
    try:
        yield handler
    finally:
        logger.removeHandler(handler)
        logger.setLevel(old_level)


def _owner_handlers() -> list:
    return [h for h in logging.getLogger(ROOT_LOGGER_NAME).handlers if getattr(h, "_concile_role", None) == "owner_file"]


def _mode(path: Path) -> int:
    return stat.S_IMODE(os.lstat(path).st_mode)


def _flush_all() -> None:
    for handler in logging.getLogger(ROOT_LOGGER_NAME).handlers:
        handler.flush()


# ------------------------------------------------------------------ API, sinks, levels


def test_get_logger_namespaces_under_concile_and_never_propagates() -> None:
    assert get_logger("concile.scheduler").name == "concile.scheduler"
    assert get_logger("concile").name == "concile"
    assert get_logger("tests.helper").name == "concile.tests.helper"
    assert get_logger("__main__").name == "concile"
    assert logging.getLogger(ROOT_LOGGER_NAME).propagate is False
    assert isinstance(_primary_handler().formatter, RedactingFormatter)  # type: ignore[union-attr]


def test_resolve_log_level_names_numbers_off_and_defaults() -> None:
    assert resolve_log_level("debug") == logging.DEBUG
    assert resolve_log_level("WARNING") == logging.WARNING
    assert resolve_log_level("15") == 15
    assert resolve_log_level("OFF") > logging.CRITICAL
    assert resolve_log_level("not-a-level") == logging.WARNING
    assert resolve_log_level("") == logging.WARNING
    assert resolve_log_level("", default=logging.INFO) == logging.INFO


def test_setup_is_idempotent_replaces_handler_for_new_data_dir_and_shutdown_removes_it(tmp_path: Path) -> None:
    first = setup_logging(tmp_path / "a")
    again = setup_logging(tmp_path / "a")
    assert first == again == (tmp_path / "a").resolve() / "logs" / "concile.log"
    assert len(_owner_handlers()) == 1
    assert owner_log_file() == str(first)

    moved = setup_logging(tmp_path / "b")
    handlers = _owner_handlers()
    assert len(handlers) == 1 and Path(handlers[0].baseFilename) == moved
    assert _primary_handler() is not None, "the owner sink is additional, never a replacement"

    shutdown_logging()
    shutdown_logging()
    assert _owner_handlers() == [] and owner_log_file() is None
    assert _primary_handler() is not None


def test_levels_primary_warning_owner_file_info_and_env_override(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    primary_file = tmp_path / "primary.log"
    configure_logging(level="", log_file=str(primary_file))  # "" -> unset -> default WARNING
    log_file = setup_logging(tmp_path / "data")
    root = logging.getLogger(ROOT_LOGGER_NAME)
    assert _primary_handler().level == logging.WARNING  # type: ignore[union-attr]
    assert _owner_handlers()[0].level == logging.INFO
    assert root.level == logging.INFO
    # Debug sites must stay disabled by default (no formatting cost on hot paths).
    assert not get_logger("concile.codex_adapter").isEnabledFor(logging.DEBUG)

    logger = get_logger("concile.test_levels")
    logger.info("info-only-in-owner-file")
    logger.warning("warning-in-both-sinks")
    _flush_all()
    owner_text = log_file.read_text(encoding="utf-8")
    primary_text = primary_file.read_text(encoding="utf-8")
    assert "info-only-in-owner-file" in owner_text and "warning-in-both-sinks" in owner_text
    assert "info-only-in-owner-file" not in primary_text and "warning-in-both-sinks" in primary_text

    shutdown_logging()
    assert root.level == logging.WARNING, "without the owner sink the root falls back to the primary level"

    monkeypatch.setenv(LOG_LEVEL_ENV, "debug")
    setup_logging(tmp_path / "data")
    assert _owner_handlers()[0].level == logging.DEBUG and root.level == logging.DEBUG
    assert len(_owner_handlers()) == 1


def test_level_off_silences_every_sink(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(LOG_LEVEL_ENV, "OFF")
    configure_logging(level="OFF", log_file=str(tmp_path / "primary.log"))
    log_file = setup_logging(tmp_path)
    get_logger("concile.test_off").critical("must-not-appear")
    _flush_all()
    assert "must-not-appear" not in log_file.read_text(encoding="utf-8")
    assert "must-not-appear" not in (tmp_path / "primary.log").read_text(encoding="utf-8")


# ------------------------------------------------------------------ private files, rotation, symlinks


def test_rotation_config_and_private_file_modes(tmp_path: Path) -> None:
    log_file = setup_logging(tmp_path)
    (handler,) = _owner_handlers()
    assert isinstance(handler, PrivateRotatingFileHandler)
    assert handler.maxBytes == LOG_MAX_BYTES == 5 * 1024 * 1024
    assert handler.backupCount == LOG_BACKUP_COUNT == 5
    assert _mode(log_file.parent) == 0o700
    assert _mode(log_file) == 0o600

    get_logger("concile.test").warning("before rollover")
    handler.doRollover()
    get_logger("concile.test").warning("after rollover")
    handler.flush()
    rotated = log_file.with_name(log_file.name + ".1")
    assert rotated.is_file()
    assert _mode(rotated) == 0o600 and _mode(log_file) == 0o600
    assert "before rollover" in rotated.read_text(encoding="utf-8")
    assert "after rollover" in log_file.read_text(encoding="utf-8")


def test_size_triggered_rotation_keeps_bounded_backups(tmp_path: Path) -> None:
    log_file = setup_logging(tmp_path)
    (handler,) = _owner_handlers()
    handler.maxBytes = 400
    handler.backupCount = 2
    logger = get_logger("concile.test_rotation")
    for i in range(40):
        logger.warning("line %03d %s", i, "x" * 60)
    handler.flush()
    names = sorted(p.name for p in log_file.parent.iterdir())
    assert names == ["concile.log", "concile.log.1", "concile.log.2"]
    assert all(_mode(log_file.parent / n) == 0o600 for n in names)


def test_existing_log_dir_and_file_are_tightened(tmp_path: Path) -> None:
    log_dir = tmp_path / "logs"
    log_dir.mkdir(mode=0o755)
    os.chmod(log_dir, 0o755)
    pre = log_dir / "concile.log"
    pre.write_text("", encoding="utf-8")
    os.chmod(pre, 0o644)
    setup_logging(tmp_path)
    assert _mode(log_dir) == 0o700
    assert _mode(pre) == 0o600


def test_symlinked_log_dir_is_refused(tmp_path: Path) -> None:
    target = tmp_path / "elsewhere"
    target.mkdir()
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    (data_dir / "logs").symlink_to(target, target_is_directory=True)
    with pytest.raises(OSError):
        setup_logging(data_dir)
    assert _owner_handlers() == []
    assert list(target.iterdir()) == []


def test_symlinked_log_file_is_refused_via_o_nofollow(tmp_path: Path) -> None:
    victim = tmp_path / "victim.txt"
    victim.write_text("untouched", encoding="utf-8")
    log_dir = tmp_path / "logs"
    log_dir.mkdir(mode=0o700)
    (log_dir / "concile.log").symlink_to(victim)
    with pytest.raises(OSError):
        setup_logging(tmp_path)
    assert _owner_handlers() == []
    assert victim.read_text(encoding="utf-8") == "untouched"


def test_concile_log_file_env_uses_private_handler_without_rotation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = tmp_path / "shared.log"
    monkeypatch.setenv(LOG_FILE_ENV, str(target))
    configure_logging(level="WARNING")
    handler = _primary_handler()
    assert isinstance(handler, PrivateRotatingFileHandler)
    assert handler.maxBytes == 0, "the env sink may be shared by several processes: never rotate it"
    get_logger("concile.test_env").warning("env sink line")
    handler.flush()
    assert _mode(target) == 0o600
    assert "env sink line" in target.read_text(encoding="utf-8")


def test_symlinked_concile_log_file_is_refused_and_falls_back_to_stderr(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capture_concile_log: _ListHandler
) -> None:
    victim = tmp_path / "victim.txt"
    victim.write_text("untouched", encoding="utf-8")
    link = tmp_path / "link.log"
    link.symlink_to(victim)
    monkeypatch.setenv(LOG_FILE_ENV, str(link))
    configure_logging(level="WARNING")  # must not raise into module imports
    handler = _primary_handler()
    assert isinstance(handler, logging.StreamHandler) and not isinstance(handler, logging.FileHandler)
    assert handler.stream is sys.stderr
    refusals = [r for r in capture_concile_log.records if LOG_FILE_ENV in r.getMessage() and "refused" in r.getMessage()]
    assert len(refusals) == 1 and refusals[0].levelno == logging.WARNING
    assert victim.read_text(encoding="utf-8") == "untouched"


# ------------------------------------------------------------------ redaction (T-3)


def test_secrets_are_redacted_in_message_args_traceback_and_stack(tmp_path: Path) -> None:
    log_file = setup_logging(tmp_path)
    logger = get_logger("concile.test_redaction")
    logger.warning("provider rejected api_key=%s", _FAKE_API_KEY)
    try:
        raise RuntimeError(f"upstream failure Authorization: Bearer {_FAKE_GH_TOKEN}")
    except RuntimeError:
        logger.warning("call failed", exc_info=True)
    logger.warning("stack probe %s", _FAKE_API_KEY, stack_info=True)
    _flush_all()
    text = log_file.read_text(encoding="utf-8")
    assert "provider rejected" in text and "Traceback" in text and "RuntimeError" in text and "Stack (most recent" in text
    assert _FAKE_API_KEY not in text
    assert _FAKE_GH_TOKEN not in text
    assert text.count("<REDACTED>") >= 3


def test_secret_only_in_traceback_is_redacted_on_primary_sink(tmp_path: Path) -> None:
    """Regression for T-3: the old filter redacted only `getMessage()`, not the traceback."""
    primary = tmp_path / "primary.log"
    configure_logging(level="WARNING", log_file=str(primary))
    try:
        raise ValueError(f"provider said api_key={_FAKE_API_KEY}")
    except ValueError:
        get_logger("concile.test_tb").warning("plain message without secrets", exc_info=True)
    _flush_all()
    text = primary.read_text(encoding="utf-8")
    assert "plain message without secrets" in text and "ValueError" in text
    assert _FAKE_API_KEY not in text


def test_redaction_failure_withholds_the_record(monkeypatch: pytest.MonkeyPatch) -> None:
    import concile.redaction as redaction_mod

    def _broken(_text: str) -> str:
        raise RuntimeError("redactor down")

    monkeypatch.setattr(redaction_mod, "redact_text", _broken)
    record = logging.LogRecord("concile.x", logging.WARNING, __file__, 1, "key %s", (_FAKE_API_KEY,), None)
    out = RedactingFormatter(log_mod.LOG_FORMAT).format(record)
    assert _FAKE_API_KEY not in out
    assert "redaction failed (RuntimeError)" in out


# ------------------------------------------------------------------ critical paths: log record + counter


def test_warn_critical_counts_every_failure_but_respects_the_limiter(capture_concile_log: _ListHandler) -> None:
    limiter = _FirstPerKeyLimiter()
    before = critical_error_counts()[CRITICAL_SCHEDULER_TICK]
    logger = get_logger("concile.test_warn_critical")
    for _ in range(3):
        try:
            raise OSError("injected")
        except OSError:
            warn_critical(logger, CRITICAL_SCHEDULER_TICK, "probe %s", "x", limiter=limiter, key="k")
    assert critical_error_counts()[CRITICAL_SCHEDULER_TICK] == before + 3
    records = [r for r in capture_concile_log.records if r.name == "concile.test_warn_critical"]
    assert len(records) == 1 and limiter.seen == {"k": 3}
    assert records[0].exc_info is not None
    assert "probe x (critical_path=scheduler_tick, failures=" in records[0].getMessage()


class _ExplodingCodexProc:
    """`subprocess.Popen` stand-in whose stdout fails once the client sent its first frame (`initialize`)."""

    pid = 5_999_999  # above every PID limit: `terminate_tree` falls back to terminate()/kill()

    def __init__(self, *_args: Any, **_kwargs: Any) -> None:
        self._sent = threading.Event()
        self._exited = threading.Event()
        self.args = _args[0] if _args else []
        self.returncode: Optional[int] = None
        self.stdin = self
        self.stdout = self
        self.stderr = None

    def write(self, data: bytes) -> int:
        self._sent.set()
        return len(data)

    def flush(self) -> None:
        return None

    def readline(self, *_args: Any) -> bytes:
        self._sent.wait(5)
        raise RuntimeError("injected codex stdout failure")

    def close(self) -> None:
        return None

    def poll(self) -> Optional[int]:
        return self.returncode

    def wait(self, timeout: Any = None) -> int:
        # Like `Popen.wait`: returns once the process was terminated (the connection's exit watcher blocks here).
        if not self._exited.wait(timeout):
            raise subprocess.TimeoutExpired(self.args, timeout)
        assert self.returncode is not None
        return self.returncode

    def terminate(self) -> None:
        self.returncode = -15
        self._exited.set()

    kill = terminate


def test_codex_reader_stream_failure_is_logged_counted_and_still_fails_pending(
    monkeypatch: pytest.MonkeyPatch, capture_concile_log: _ListHandler
) -> None:
    import concile.codex_adapter as codex_mod

    monkeypatch.setattr(codex_mod.subprocess, "Popen", _ExplodingCodexProc)
    client = CodexAppServerClient(codex_bin="/bin/true")
    before = critical_error_counts()[CRITICAL_CODEX_READER]

    with pytest.raises(RuntimeError) as failed:
        client.connect()

    records = [r for r in capture_concile_log.records
               if r.name == "concile.providers.transport.rpc_connection" and r.levelno == logging.WARNING]
    assert records and records[0].exc_info is not None
    assert "reader stopped unexpectedly" in records[0].getMessage()
    assert critical_error_counts()[CRITICAL_CODEX_READER] == before + 1
    # The in-flight `initialize` request fails with the connection's termination and the client drops it.
    assert "process exited" in str(failed.value)
    assert client._conn is None and not client.is_connected()


def test_codex_reader_isolates_bad_messages_counts_each_and_keeps_reading(
    monkeypatch: pytest.MonkeyPatch, capture_concile_log: _ListHandler
) -> None:
    import concile.codex_adapter as codex_mod
    from concile.providers.transport import Notification

    monkeypatch.setattr(codex_mod, "_READER_LOG_LIMIT", _FirstPerKeyLimiter())
    client = CodexAppServerClient(codex_bin="/bin/true")
    handled: List[str] = []

    def _handle(method: str, params: Any) -> None:
        if method.startswith("poison/"):
            raise KeyError("injected malformed frame")
        handled.append(method)

    monkeypatch.setattr(client, "_handle_notification", _handle)
    before = critical_error_counts()[CRITICAL_CODEX_READER]

    for method in ("poison/a", "poison/b", "turn/started"):
        client._on_notification(Notification(method, {"threadId": "t"}, "t"))  # what a dispatch lane runs

    assert handled == ["turn/started"], "per-message isolation (F06) must keep dispatching"
    assert critical_error_counts()[CRITICAL_CODEX_READER] == before + 2
    records = [r for r in capture_concile_log.records if r.name == "concile.codex_adapter" and "dropped malformed message" in r.getMessage()]
    assert len(records) == 1 and records[0].exc_info is not None, "logging stays rate-limited"


def test_scheduler_tick_failure_is_logged_and_counted(tmp_path: Path, capture_concile_log: _ListHandler) -> None:
    log = EventLog(tmp_path / "concile.db")
    sched = ConcileScheduler(log, lambda _s: None, owner_id="owner_log_test", poll_interval=0.01)
    calls = []

    def _poison_tick(now: Any = None) -> Any:
        calls.append(now)
        sched._stop_event.set()
        raise ValueError("injected poison row")

    sched.tick = _poison_tick  # type: ignore[method-assign]
    before = critical_error_counts()[CRITICAL_SCHEDULER_TICK]
    try:
        sched._run_loop()
    finally:
        log.close()

    assert len(calls) == 1
    records = [r for r in capture_concile_log.records if r.name == "concile.scheduler" and "tick failed" in r.getMessage()]
    assert records and records[0].exc_info is not None and records[0].levelno == logging.ERROR
    assert critical_error_counts()[CRITICAL_SCHEDULER_TICK] == before + 1


class _SingleRoundStop(threading.Event):
    """Lets the shared heartbeat loop run exactly one round without the 10 s production wait."""

    def __init__(self) -> None:
        super().__init__()
        self.rounds = 0

    def wait(self, timeout: Any = None) -> bool:
        self.rounds += 1
        return self.rounds > 1


def test_lease_heartbeat_failure_is_logged_counted_and_slot_kept(tmp_path: Path, capture_concile_log: _ListHandler) -> None:
    log = EventLog(tmp_path / "concile.db")
    orch = ConcileOrchestrator(log)

    def _failing_fences() -> Any:
        raise RuntimeError("injected heartbeat failure")

    try:
        orch.heartbeat.stop_event = _SingleRoundStop()
        orch.heartbeat.slots["slot-log-test"] = _failing_fences
        before = critical_error_counts()[CRITICAL_LEASE_HEARTBEAT]
        orch.heartbeat._loop()
        records = [r for r in capture_concile_log.records if r.name == "concile.services.runtime" and r.levelno == logging.WARNING]
        assert records and records[0].exc_info is not None
        assert "lease heartbeat failed for slot slot-log-test" in records[0].getMessage()
        assert critical_error_counts()[CRITICAL_LEASE_HEARTBEAT] == before + 1
        # `continue` semantics preserved: a generic failure does not unregister the slot.
        assert "slot-log-test" in orch.heartbeat.slots
    finally:
        orch.close()
        log.close()


def test_worker_status_exposes_critical_error_counts_and_owner_log_file(tmp_path: Path) -> None:
    log = EventLog(tmp_path / "concile.db")
    orch = ConcileOrchestrator(event_log=log)
    worker = WorkerServer(tmp_path, concile_server.ConcileServer(orch))
    try:
        status = worker._status_payload()
        counts = status["critical_error_counts"]
        assert set(counts) == set(CRITICAL_PATHS)
        assert all(isinstance(v, int) and v >= 0 for v in counts.values())
        assert status["log_file"] == ""
        log_file = setup_logging(tmp_path)
        assert worker._status_payload()["log_file"] == str(log_file)
    finally:
        orch.close()
        log.close()


# ------------------------------------------------------------------ run/worker.log (raw stderr capture)


def test_worker_log_rotates_only_when_oversized_and_refuses_symlinks(tmp_path: Path) -> None:
    run_dir = tmp_path / "run"
    run_dir.mkdir(mode=0o700)
    worker_log = run_dir / "worker.log"
    _rotate_worker_log(worker_log, max_bytes=10)  # absent: no-op
    worker_log.write_bytes(b"small")
    _rotate_worker_log(worker_log, max_bytes=10)
    assert worker_log.read_bytes() == b"small" and not (run_dir / "worker.log.1").exists()

    worker_log.write_bytes(b"x" * 11)
    os.chmod(worker_log, 0o600)
    _rotate_worker_log(worker_log, max_bytes=10)
    assert not worker_log.exists()
    assert (run_dir / "worker.log.1").read_bytes() == b"x" * 11
    assert _mode(run_dir / "worker.log.1") == 0o600

    victim = tmp_path / "victim.txt"
    victim.write_text("untouched", encoding="utf-8")
    worker_log.symlink_to(victim)
    with pytest.raises(WorkerError):
        _rotate_worker_log(worker_log, max_bytes=1)
    assert victim.read_text(encoding="utf-8") == "untouched"


# ------------------------------------------------------------------ owner wiring in concile_server.main


def test_owner_process_installs_and_removes_the_owner_sink(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    data_dir = tmp_path / "owner"
    seen: Dict[str, Any] = {}

    class _StopAfterBuild(Exception):
        pass

    def _fake_build(dd: Any) -> Any:
        seen["log_file"] = owner_log_file()
        raise _StopAfterBuild()

    monkeypatch.setattr(concile_server, "_build_local_server", _fake_build)
    monkeypatch.setattr(concile_server, "_install_sigterm_handler", lambda: None)
    monkeypatch.setenv("CONCILE_DATA_DIR", str(data_dir))
    with pytest.raises(_StopAfterBuild):
        concile_server.main(["--worker", "--data-dir", str(data_dir)])
    canon = concile_server.canonical_data_dir(str(data_dir))
    assert seen["log_file"] == str(Path(canon) / "logs" / "concile.log")
    assert owner_log_file() is None, "the owner sink is detached when the owner exits"
    assert _mode(Path(canon) / "logs") == 0o700


# ------------------------------------------------------------------ swallow sweep: fault injection on newly logged paths


# Successors of the hand-rolled reader tests: Pi and ACP run on `JsonRpcConnection` (3E/3F), so the guarantees
# come from the shared transport and are checked end to end on a replayed process (`tests/replay`).

_BREAK_STDOUT = "<<concile-test: stdout breaks here>>"


class _StdoutBreaksAtMarker:
    """Stdout of a replayed process that fails like a broken stream when the transcript emits `_BREAK_STDOUT`."""

    def __init__(self, inner: Any) -> None:
        self._inner = inner

    def readline(self, *args: Any) -> Any:
        line = self._inner.readline(*args)
        text = line.decode("utf-8", "replace") if isinstance(line, bytes) else line
        if text.strip() == _BREAK_STDOUT:
            raise OSError("injected stdout failure")
        return line

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


def _transcript(provider: str, protocol: str, argv: List[str], scenario: str, entries: List[Dict[str, Any]]) -> Any:
    header = {"type": "transcript_start", "format": 1, "provider": provider, "protocol": protocol,
              "scenario": scenario, "version": "hand-authored", "argv": argv}
    return parse_transcript("\n".join(json.dumps(e) for e in [header, *entries]), source=f"<{scenario}>")


def _pi_transcript(scenario: str, entries: List[Dict[str, Any]]) -> Any:
    return _transcript("pi", "pi-rpc", ["<bin>/pi", "--mode", "rpc"], scenario, entries)


@pytest.fixture
def replay(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    """`replay(module, *transcripts, break_stdout=False)`: a process factory installed into an adapter module."""
    isolate_env(monkeypatch, tmp_path)
    factories: List[ReplayProcessFactory] = []

    def _make(module: Any, *transcripts: Any, break_stdout: bool = False) -> ReplayProcessFactory:
        factory = ReplayProcessFactory(list(transcripts))
        if break_stdout:
            replayed = factory.popen_class

            class _BreakingPopen(replayed):  # type: ignore[misc, valid-type]
                def __init__(self, *args: Any, **kwargs: Any) -> None:
                    super().__init__(*args, **kwargs)
                    self.stdout = _StdoutBreaksAtMarker(self.stdout)

            factory.popen_class = _BreakingPopen
        factory.install(monkeypatch, module)
        factories.append(factory)
        return factory

    yield _make
    for factory in factories:
        factory.close()


@pytest.fixture
def settlements(monkeypatch: pytest.MonkeyPatch) -> List[Any]:
    """Every `PendingRequest._settle` call as `(pending, won, error)` (`won`: this call settled it)."""
    calls: List[Any] = []
    real_settle = rpc_connection.PendingRequest._settle

    def _settle(pending: Any, result: Any = None, error: Optional[BaseException] = None) -> bool:
        won = real_settle(pending, result, error)
        calls.append((pending, won, error))
        return won

    monkeypatch.setattr(rpc_connection.PendingRequest, "_settle", _settle)
    return calls


def _in_threads(*calls: Any) -> List[Any]:
    """Run each call in its own thread; returns what each returned or raised (in call order)."""
    outcomes: List[Any] = [None] * len(calls)

    def _run(index: int) -> None:
        try:
            outcomes[index] = calls[index]()
        except Exception as exc:  # noqa: BLE001 - the outcome under test is the raised error
            outcomes[index] = exc

    threads = [threading.Thread(target=_run, args=(i,), name=f"logging-test-call-{i}") for i in range(len(calls))]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)  # failure guard only; the transcript orders the calls
        assert not thread.is_alive(), f"{thread.name} did not finish"
    return outcomes


def _assert_each_pending_failed_exactly_once(settlements: List[Any], methods: List[str]) -> Any:
    """Every pending request of `methods` lost exactly one settlement: the connection's termination error."""
    pendings = [p for p, _won, _error in settlements if p.method in methods]
    assert sorted(p.method for p in {id(p): p for p in pendings}.values()) == sorted(methods)
    errors = []
    for pending in {id(p): p for p in pendings}.values():
        wins = [error for p, won, error in settlements if p is pending and won]
        assert len(wins) == 1, f"{pending!r} settled {len(wins)} times"
        errors.append(wins[0])
    assert all(isinstance(e, RpcConnectionClosed) for e in errors) and len({id(e) for e in errors}) == 1
    return errors[0]


def test_pi_reader_isolates_a_failing_record_with_a_warning_and_keeps_reading(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, replay: Any, capture_concile_log: _ListHandler
) -> None:
    import concile.pi_adapter as pi_mod

    monkeypatch.setattr(rpc_connection, "_LOG_LIMIT", _FirstPerKeyLimiter())
    factory = replay(pi_mod, _pi_transcript("poison_records", [
        {"type": "emit_inbound", "frame": {"type": "poison"}},
        {"type": "emit_inbound", "frame": {"type": "poison"}},
        {"type": "emit_inbound", "frame": {"type": "agent_start"}},
        {"type": "expect_outbound", "frame": {"id": {"$capture": "state"}, "type": "get_state"}},
        {"type": "emit_inbound", "frame": {"type": "response", "id": {"$ref": "state"}, "command": "get_state",
                                           "success": True, "data": {"sessionId": "ses_poison"}}},
        {"type": "runtime_exit", "trigger": "stdin_eof", "code": 0},
    ]))
    client = pi_mod.PiRpcClient(pi_bin=make_stub_bin(tmp_path / "bin", "pi"))
    tracker = pi_mod._PiTurnTracker(on_delta=None, on_thinking=None, on_status=None)
    handled: List[str] = []

    def _handle(rtype: str, rec: Dict[str, Any]) -> None:
        if rtype == "poison":
            raise KeyError("injected malformed record")
        handled.append(rtype)

    monkeypatch.setattr(tracker, "handle", _handle)
    client._active_tracker = tracker
    try:
        # Keyed to the event lane: answered only after the three earlier records went through the handler.
        assert client.get_state(timeout=10)["sessionId"] == "ses_poison"
    finally:
        client.close()
    factory.assert_complete()

    assert handled == ["agent_start"], "a failing record must not stop the reader"
    records = [r for r in capture_concile_log.records if "pi: handler for notification 'poison' failed" in r.getMessage()]
    assert len(records) == 1, "the per-record warning is rate-limited"
    assert records[0].levelno == logging.WARNING and records[0].exc_info is not None
    assert not [r for r in capture_concile_log.records if "stdout reader stopped unexpectedly" in r.getMessage()]
    assert not client.is_alive()


def test_pi_reader_stream_failure_is_a_warning_and_still_fails_pending_requests(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, replay: Any, settlements: List[Any],
    capture_concile_log: _ListHandler
) -> None:
    import concile.pi_adapter as pi_mod

    monkeypatch.setattr(rpc_connection, "_LOG_LIMIT", _FirstPerKeyLimiter())
    factory = replay(pi_mod, _pi_transcript("stdout_breaks_with_two_pending", [
        {"type": "expect_outbound", "frame": {"id": {"$any": True}, "type": "get_state"}},
        {"type": "expect_outbound", "frame": {"id": {"$any": True}, "type": "get_state"}},
        {"type": "emit_inbound", "raw": _BREAK_STDOUT},
        {"type": "runtime_exit", "trigger": "self", "code": 0},
    ]), break_stdout=True)
    client = pi_mod.PiRpcClient(pi_bin=make_stub_bin(tmp_path / "bin", "pi"))
    try:
        outcomes = _in_threads(lambda: client.get_state(timeout=10), lambda: client.get_state(timeout=10))
    finally:
        client.close()
    factory.assert_complete()

    records = [r for r in capture_concile_log.records
               if r.name == "concile.providers.transport.rpc_connection" and "pi: stdout reader stopped" in r.getMessage()]
    assert len(records) == 1 and records[0].levelno == logging.WARNING and records[0].exc_info is not None
    termination = _assert_each_pending_failed_exactly_once(settlements, ["get_state", "get_state"])
    assert outcomes == [termination, termination] and "process exited" in str(termination)
    assert not client.is_alive()


def test_acp_reader_stream_failure_is_a_warning_and_still_fails_pending_requests(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, replay: Any, settlements: List[Any],
    capture_concile_log: _ListHandler
) -> None:
    import concile.providers.acp.adapter as acp_mod

    monkeypatch.setattr(rpc_connection, "_LOG_LIMIT", _FirstPerKeyLimiter())
    session_new = {"type": "expect_outbound", "match": "subset",
                   "frame": {"jsonrpc": "2.0", "id": {"$any": True}, "method": "session/new"}}
    factory = replay(acp_mod, _transcript("opencode", "jsonrpc-stdio", ["<bin>/opencode", "acp"],
                                          "stdout_breaks_with_two_pending", [
        {"type": "expect_outbound", "match": "subset",
         "frame": {"jsonrpc": "2.0", "id": {"$capture": "init"}, "method": "initialize"}},
        {"type": "emit_inbound", "frame": {"jsonrpc": "2.0", "id": {"$ref": "init"},
                                           "result": {"protocolVersion": 1, "agentCapabilities": {},
                                                      "authMethods": [], "agentInfo": {"name": "OpenCode"}}}},
        {"type": "emit_inbound", "raw": "opencode: warming up (not JSON)"},
        session_new,
        session_new,
        {"type": "emit_inbound", "raw": _BREAK_STDOUT},
        {"type": "runtime_exit", "trigger": "self", "code": 0},
    ]), break_stdout=True)
    client = acp_mod.AcpClient(provider_id="opencode", command=[make_stub_bin(tmp_path / "bin", "opencode")])
    try:
        client.connect(access_mode="full-access", cwd=str(tmp_path), timeout=10)
        # The client's request path of every session method; both requests are in flight when stdout breaks.
        outcomes = _in_threads(lambda: client._request("session/new", {"cwd": str(tmp_path), "mcpServers": []}),
                               lambda: client._request("session/new", {"cwd": str(tmp_path), "mcpServers": []}))
    finally:
        client.close()
    factory.assert_complete()

    records = [r for r in capture_concile_log.records if r.name == "concile.providers.transport.rpc_connection"]
    failures = [r for r in records if "ACP (opencode): stdout reader stopped unexpectedly" in r.getMessage()]
    assert len(failures) == 1 and failures[0].levelno == logging.WARNING and failures[0].exc_info is not None
    assert [r for r in records if r.levelno == logging.DEBUG and "non-JSON stdout line" in r.getMessage()]
    termination = _assert_each_pending_failed_exactly_once(settlements, ["session/new", "session/new"])
    assert outcomes == [termination, termination] and "process exited" in str(termination)
    assert not client.is_connected()


def test_cancel_watcher_logs_a_failing_cancel_lookup_and_keeps_watching(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capture_concile_log: _ListHandler
) -> None:
    import concile.services.rooms as cancel_mod

    monkeypatch.setattr(cancel_mod, "_LOG_LIMITER", _FirstPerKeyLimiter())
    log = EventLog(tmp_path / "concile.db")
    orch = ConcileOrchestrator(log)
    calls: List[int] = []

    def _failing_lookup(run_ids: Any) -> Any:
        calls.append(len(run_ids))
        if len(calls) >= 3:
            with orch.runs.lock:
                orch.runs.inflight_runs.clear()  # let the watcher exit after a few failing rounds
        raise RuntimeError("injected cancel lookup failure")

    try:
        monkeypatch.setattr(orch.log, "cancel_requested_runs", _failing_lookup)
        monkeypatch.setattr(cancel_mod.time, "sleep", lambda _s: None)
        with orch.runs.lock:
            orch.runs.inflight_runs["run_watch_test"] = InflightRun(
                room_id="room_watch_test", cancel_ev=threading.Event(), seat_cancel_evs={}, locale="en")
        orch.rooms._cancel_watch_loop()
        assert len(calls) == 3, "a failing lookup must not stop the watcher"
        records = [r for r in capture_concile_log.records if "cancel watcher could not read cancel requests" in r.getMessage()]
        assert len(records) == 1 and records[0].levelno == logging.WARNING and records[0].exc_info is not None
        assert orch.rooms._cancel_watcher is None
    finally:
        orch.close()
        log.close()


def test_autopilot_anchor_capture_failure_is_a_warning_and_the_round_still_settles(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capture_concile_log: _ListHandler
) -> None:
    from concile.turns import coordinator as coordinator_mod

    ws = tmp_path / "ws"
    ws.mkdir()
    log = EventLog(tmp_path / "concile.db")
    orch = ConcileOrchestrator(log)
    orch.autopilot.rolling_grace_s = 0.05

    def _done(prompt: str, **kw: Any) -> Dict[str, Any]:
        return {"response": 'Done.\n[CONCILE_STATUS status=done reason="verified"]', "thread_id": "t1",
                "transport": "mock", "model": str(kw.get("model") or "")}

    def _failing_anchor(*_a: Any, **_kw: Any) -> Any:
        raise OSError("injected anchor failure")

    monkeypatch.setattr(orch.agy, "run_warm_turn", _done)
    monkeypatch.setattr(orch.agy, "run_turn", _done)
    monkeypatch.setattr(orch.agy, "run_acp_turn", _done)
    monkeypatch.setattr(orch.codex, "run_turn", _done)
    monkeypatch.setattr(coordinator_mod, "capture_workspace_anchor", _failing_anchor)
    seats = [
        {"handle": "antigravity", "label": "Antigravity", "provider": "antigravity", "model": "gemini-4-neon",
         "effort": "medium", "access_mode": "turbo", "enabled": True},
        {"handle": "codex", "label": "Codex", "provider": "codex", "model": "gpt-6.2-astra",
         "effort": "medium", "access_mode": "full-access", "enabled": True},
    ]
    try:
        room = log.create_room(title="AnchorFault", workspace_path=str(ws), seat_configs=seats,
                               default_access_mode="full-access", auto_mode="complete", auto_max_rounds=3)
        out = orch.send_message(SendRequest(room_id=room["room_id"], prompt="do it", wait_seconds=20))

        warnings = [r for r in capture_concile_log.records
                    if r.name == "concile.turns.coordinator" and r.levelno == logging.WARNING]
        messages = {r.getMessage() for r in warnings}
        assert "autopilot: initial workspace anchor capture failed" in messages
        assert "autopilot: workspace progress measurement failed" in messages
        assert all(r.exc_info is not None for r in warnings)
        # Control flow unchanged: the coordinator still settles the round and releases everything.
        assert out["autopilot"]["stop_reason"]
        assert log.list_active_runs(room_id=room["room_id"]) == []
        assert orch.ledger.list_leases(room_id=room["room_id"]) == []
    finally:
        orch.close()
        log.close()
