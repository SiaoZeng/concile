"""Regression tests for persistence/domain-service hardening (review findings F01-F39)."""

from __future__ import annotations

import ast
import json
import logging
import os
import sqlite3
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Dict, List

import pytest

from concile import attachments as attachments_mod
from concile import git_utils
from concile import workspace_evidence
from concile.attachments import AttachmentSecurityError, AttachmentStore
from concile.db_schema import sanitize_seat_configs
from concile.event_log import EventLog
from concile.scheduler import ConcileScheduler

REPO_ROOT = Path(__file__).resolve().parents[1]


class _ListHandler(logging.Handler):
    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self.records: List[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


class _FirstPerKeyLimiter:
    """Deterministic stand-in for `concile.log.RateLimiter`: first record per key, then silence."""

    def __init__(self) -> None:
        self.seen: Dict[str, int] = {}

    def allow(self, key: str) -> bool:
        self.seen[key] = self.seen.get(key, 0) + 1
        return self.seen[key] == 1


@pytest.fixture
def capture_concile_log():
    """Attach a handler directly to the `concile` logger (it does not propagate to root)."""
    logger = logging.getLogger("concile")
    handler = _ListHandler()
    old_level = logger.level
    logger.addHandler(handler)
    logger.setLevel(logging.DEBUG)
    try:
        yield handler
    finally:
        logger.removeHandler(handler)
        logger.setLevel(old_level)


# ---------------------------------------------------------------------------- F01


def test_open_nofollow_read_closes_non_regular_fd_exactly_once(tmp_path, monkeypatch):
    target = tmp_path / "a_directory"
    target.mkdir()
    real_close = os.close
    closed: List[int] = []

    def counting_close(fd: int) -> None:
        closed.append(fd)
        real_close(fd)

    monkeypatch.setattr(attachments_mod.os, "close", counting_close)
    with pytest.raises(AttachmentSecurityError):
        attachments_mod._open_nofollow_read(target, label="probe")
    monkeypatch.setattr(attachments_mod.os, "close", real_close)
    assert len(closed) == 1, f"fd must be closed exactly once, got {closed}"


# ---------------------------------------------------------------------------- F02


def test_corrupt_attachment_index_fails_closed_and_is_never_overwritten(tmp_path):
    store = AttachmentStore(tmp_path / "data")
    first = store.add_bytes("room_idx", b"first payload", filename="first.txt")
    index_path = tmp_path / "data" / "attachments" / "room_idx" / "index.json"
    assert index_path.is_file()

    corrupt = b'{"version": 1, "attachments": [ {"truncated'
    index_path.write_bytes(corrupt)

    with pytest.raises(AttachmentSecurityError):
        store.add_bytes("room_idx", b"second payload", filename="second.txt")
    with pytest.raises(AttachmentSecurityError):
        store.list_attachments("room_idx")
    # The corrupt index must be left untouched (never silently replaced by a 1-entry index).
    assert index_path.read_bytes() == corrupt
    # The existing blob is not orphaned/deleted by the failed write.
    assert Path(first["storage_path"]).is_file()

    # Valid JSON with the wrong shape is corruption too.
    index_path.write_text(json.dumps(["not", "an", "index"]), encoding="utf-8")
    with pytest.raises(AttachmentSecurityError):
        store.add_bytes("room_idx", b"third payload", filename="third.txt")

    # The operator recovery path (cascade delete of the room) still works on a corrupt index.
    store.cleanup_room_attachments("room_idx")
    assert not index_path.parent.exists()


# ---------------------------------------------------------------------------- F03


def _make_scheduler(tmp_path: Path, dispatched: List[Dict[str, Any]]):
    log = EventLog(db_path=tmp_path / "concile.db")
    room = log.ensure_room(title="Sched Room", workspace_path=str(tmp_path))
    sched = ConcileScheduler(log, lambda s: (dispatched.append(s), f"run_{len(dispatched)}")[1])
    return log, room, sched


def _force_row(log: EventLog, schedule_id: str, *, status: str, budget_json: str) -> None:
    with log._write() as conn:
        conn.execute(
            "UPDATE schedules SET status = ?, budget_json = ?, last_run_id = ? WHERE schedule_id = ?",
            (status, budget_json, f"srun_{schedule_id}", schedule_id),
        )


@pytest.mark.parametrize(
    "status,budget_json",
    [
        ("claimed", "{}"),
        ("claimed", '{"_claim": "garbage"}'),
        ("claimed", "not json at all"),
        ("dispatching", '{"_claim": {"slot": 1.0, "missed": 0}}'),  # missing pid
        ("dispatching", "{}"),
    ],
)
def test_malformed_scheduler_claim_is_quarantined_and_loop_continues(tmp_path, status, budget_json):
    dispatched: List[Dict[str, Any]] = []
    log, room, sched = _make_scheduler(tmp_path, dispatched)
    try:
        base = time.time()
        bad = sched.create_schedule(room_id=room["room_id"], seat_handle="codex", kind="once", expr="1h",
                                    prompt="bad row", now=base)
        good = sched.create_schedule(room_id=room["room_id"], seat_handle="codex", kind="once", expr="5s",
                                     prompt="good row", now=base)
        _force_row(log, bad["schedule_id"], status=status, budget_json=budget_json)

        # Must not raise, and must not block the healthy schedule.
        results = sched.tick(now=base + 6.0)
        assert [r["schedule_id"] for r in results if r.get("dispatched")] == [good["schedule_id"]]

        after = sched.get_schedule(bad["schedule_id"])
        assert after is not None
        assert after["status"] == "needs_reconcile"
        assert "_claim" not in after["budget"]
        assert after["budget"].get("last_error")

        # Subsequent ticks stay healthy (the bad row no longer poisons every tick).
        assert sched.tick(now=base + 7.0) == []
    finally:
        log.close()


def test_scheduler_run_loop_logs_failures_instead_of_dying_silently(tmp_path, monkeypatch, capture_concile_log):
    from concile import scheduler as scheduler_mod

    limiter = _FirstPerKeyLimiter()
    monkeypatch.setattr(scheduler_mod, "_LIMITER", limiter)
    log = EventLog(db_path=tmp_path / "concile.db")
    sched = ConcileScheduler(log, lambda s: None, poll_interval=0.05)
    calls: List[int] = []

    def boom(now=None):
        calls.append(1)
        raise RuntimeError("tick exploded")

    sched.tick = boom  # type: ignore[assignment]
    try:
        sched.start()
        deadline = time.monotonic() + 3.0
        while len(calls) < 3 and time.monotonic() < deadline:
            time.sleep(0.02)
        assert len(calls) >= 3, "loop must keep running after a failing tick"
        assert sched.is_running()
    finally:
        sched.stop()
        log.close()
    errors = [r for r in capture_concile_log.records if r.name == "concile.scheduler" and "tick failed" in r.getMessage()]
    assert len(errors) == 1, "failures must be logged, and rate-limited"
    assert limiter.seen.get("run_loop", 0) >= 3
    assert errors[0].exc_info is not None


# ---------------------------------------------------------------------------- F07


def test_non_git_anchor_stops_walking_at_max_files(tmp_path, monkeypatch):
    ws = tmp_path / "plain"
    ws.mkdir()
    for i in range(5):
        (ws / f"root_{i}.txt").write_text(str(i), encoding="utf-8")
    for d in ("a", "b", "c"):
        sub = ws / d
        sub.mkdir()
        for i in range(4):
            (sub / f"f{i}.txt").write_text(d + str(i), encoding="utf-8")

    real_walk = os.walk
    yielded: List[str] = []

    def counting_walk(*args, **kwargs):
        for item in real_walk(*args, **kwargs):
            yielded.append(item[0])
            yield item

    monkeypatch.setattr(workspace_evidence.os, "walk", counting_walk)
    anchor = workspace_evidence._capture_non_git_anchor(ws, max_files=2, max_file_bytes=1024)
    assert anchor["truncated"] is True
    assert anchor["scan_cap_hit"] is True
    assert len(anchor["file_hashes"]) == 2
    assert yielded == [str(ws)], f"walk must stop once the cap is hit, visited {yielded}"

    # Deterministic: a second capture yields the same hash.
    again = workspace_evidence._capture_non_git_anchor(ws, max_files=2, max_file_bytes=1024)
    assert again["anchor_hash"] == anchor["anchor_hash"]

    # Under the cap the full tree is still covered.
    full = workspace_evidence._capture_non_git_anchor(ws, max_files=100, max_file_bytes=1024)
    assert full["truncated"] is False and len(full["file_hashes"]) == 17


# ---------------------------------------------------------------------------- F08


def test_run_git_hardens_subprocess_environment(tmp_path, monkeypatch):
    captured: Dict[str, Any] = {}

    def fake_run(argv, **kwargs):
        captured["argv"] = list(argv)
        captured.update(kwargs)
        return subprocess.CompletedProcess(argv, 0, b"ok", b"")

    monkeypatch.setenv("GIT_DIR", str(tmp_path / "evil.git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(tmp_path / "evil"))
    monkeypatch.setenv("GIT_INDEX_FILE", str(tmp_path / "evil.index"))
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    monkeypatch.setattr(git_utils.subprocess, "run", fake_run)

    rc, out, _err = git_utils.run_git(tmp_path, ["status", "--porcelain=v1", "-z"])
    assert (rc, out) == (0, b"ok")
    argv = captured["argv"]
    assert argv[0] == "git"
    # Hooks are off by default (decision E-1); fsmonitor and submodule recursion are always off.
    # `tmp_path` is no repository, so there is no work-tree pin and no filter enumeration.
    assert argv[1:7] == [
        "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false", "-c", "submodule.recurse=false",
    ]
    assert argv[7:] == ["status", "--ignore-submodules=dirty", "--porcelain=v1", "-z"]
    assert captured["stdin"] is subprocess.DEVNULL
    env = captured["env"]
    for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"):
        assert key not in env
    assert env["GIT_OPTIONAL_LOCKS"] == "0"
    assert env["GIT_TERMINAL_PROMPT"] == "0"
    assert env["GIT_NO_LAZY_FETCH"] == "1"
    assert env["GIT_CEILING_DIRECTORIES"] == str(tmp_path)  # discovery limits are preserved

    # With input bytes, stdin must not be forced (subprocess.run forbids input+stdin).
    git_utils.run_git(tmp_path, ["apply", "--check", "-"], input_bytes=b"patch")
    assert captured["stdin"] is None and captured["input"] == b"patch"


def test_run_git_ignores_inherited_git_dir_redirect(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=str(repo), check=True)
    other = tmp_path / "other"
    other.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=str(other), check=True)
    monkeypatch.setenv("GIT_DIR", str(other / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(other))
    rc, out, _err = git_utils.run_git(repo, ["rev-parse", "--show-toplevel"])
    assert rc == 0
    assert Path(out.decode().strip()).resolve() == repo.resolve()


def test_no_direct_git_subprocess_calls_in_evidence_module():
    src = (REPO_ROOT / "concile" / "workspace_evidence.py").read_text(encoding="utf-8")
    assert "subprocess.run(" not in src


# ---------------------------------------------------------------------------- F29


def test_degraded_change_token_is_stable_and_long_poll_sleeps(tmp_path, monkeypatch):
    log = EventLog(db_path=tmp_path / "concile.db")
    try:
        monkeypatch.setattr(log, "_data_version", lambda *, max_age=0.0: -1)
        tok = log.change_token()
        assert tok == log.change_token(), "degraded token must be stable"
        calls: List[int] = []
        real_change_token = log.change_token

        def counting_change_token(**kwargs):
            calls.append(1)
            return real_change_token(**kwargs)

        monkeypatch.setattr(log, "change_token", counting_change_token)
        started = time.monotonic()
        assert log.wait_for_change(tok, 0.5, poll_interval=0.1) == tok
        elapsed = time.monotonic() - started
        assert elapsed >= 0.4, "degraded long-poll must not return immediately"
        assert len(calls) < 20, f"degraded long-poll hot-looped ({len(calls)} polls)"

        # A local change still wakes the waiter in degraded mode.
        log._notify_change()
        assert log.change_token() != tok
    finally:
        log.close()


# ---------------------------------------------------------------------------- F10


def test_close_joins_live_state_flusher(tmp_path):
    log = EventLog(db_path=tmp_path / "concile.db")
    room = log.ensure_room(title="Flush Room", workspace_path=str(tmp_path))
    run = log.create_run(room_id=room["room_id"], round_id="rnd", mode="chat", prompt_preview="p",
                         seat_configs=room["seat_configs"][:1])
    handle = room["seat_configs"][0]["handle"]
    log.coalescer.update_seat(run["run_id"], handle, {"status": "streaming", "partial_text": "hello"})
    flusher = log.coalescer.flusher_thread()
    assert flusher is not None and flusher.is_alive()
    log.close()
    assert not flusher.is_alive(), "close() must join the flusher thread"


def test_flusher_failures_are_logged_rate_limited(tmp_path, monkeypatch, capture_concile_log):
    from concile.turns import coalescer

    monkeypatch.setattr(coalescer, "_FLUSH_LIMITER", _FirstPerKeyLimiter())
    log = EventLog(db_path=tmp_path / "concile.db")
    try:
        room = log.ensure_room(title="Flush Fail", workspace_path=str(tmp_path))
        run = log.create_run(room_id=room["room_id"], round_id="rnd", mode="chat", prompt_preview="p",
                             seat_configs=room["seat_configs"][:1])
        handle = room["seat_configs"][0]["handle"]
        attempts: List[int] = []
        done = threading.Event()

        def failing_write(conn, snapshot):
            attempts.append(1)
            if len(attempts) >= 3:
                done.set()
            raise sqlite3.OperationalError("database is locked")

        monkeypatch.setattr(log.coalescer, "_write_snapshot", failing_write)
        log.coalescer.update_seat(run["run_id"], handle, {"status": "streaming", "partial_text": "x"})
        assert done.wait(5.0), "flusher must keep retrying"
        monkeypatch.delattr(log.coalescer, "_write_snapshot")
    finally:
        log.close()
    warnings = [r for r in capture_concile_log.records
                if r.name == "concile.turns.coalescer" and "flush for run" in r.getMessage()]
    assert len(warnings) == 1


# ---------------------------------------------------------------------------- F39


def test_worktree_temp_metadata_prefix_does_not_match_meta_glob():
    from concile import worktree_manager as wm

    assert not wm._META_TMP_PREFIX.startswith(wm._META_PREFIX)
    src = (REPO_ROOT / "concile" / "worktree_manager.py").read_text(encoding="utf-8")
    assert 'prefix=".meta_tmp_"' not in src


# ---------------------------------------------------------------------------- F36


def test_no_function_shadows_i18n_t_in_persistence_modules():
    for name in ("event_log_rooms", "event_log_runs", "scheduler", "scheduler_admission", "attachments"):
        tree = ast.parse((REPO_ROOT / "concile" / f"{name}.py").read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for sub in ast.walk(node):
                    if isinstance(sub, ast.Name) and sub.id == "t" and isinstance(sub.ctx, ast.Store):
                        pytest.fail(f"{name}.{node.name} binds local `t`, shadowing i18n t()")


# ---------------------------------------------------------------------------- F19


def test_workflow_d4_invariant_is_not_an_assert():
    modules = sorted((REPO_ROOT / "concile" / "workflow").glob("*.py"))
    assert modules, "concile/workflow/ package not found"
    for module in modules:
        tree = ast.parse(module.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Assert) and "D4" in ast.dump(node):
                pytest.fail(f"{module.name}: D4 invariant must raise WorkflowError, not rely on `assert` (stripped by -O)")


# ---------------------------------------------------------------------------- F30


def test_unknown_seat_provider_fails_closed_instead_of_becoming_hermes():
    cleaned = sanitize_seat_configs([
        {"handle": "typo", "provider": "claud", "access_mode": "full-access", "enabled": True},
        {"handle": "codex", "access_mode": "workspace-edit", "enabled": True},  # legacy: no provider
        {"handle": "helper", "provider": "", "enabled": True},  # legacy default
    ])
    typo = cleaned[0]
    assert typo["enabled"] is False
    assert typo["access_mode"] == "read-only"
    assert typo["config_error"] == "unknown_provider"
    assert typo["requested_provider"] == "claud"

    assert cleaned[1]["provider"] == "codex" and cleaned[1]["enabled"] is True
    assert cleaned[1]["access_mode"] == "workspace-edit"
    assert "config_error" not in cleaned[1]
    assert cleaned[2]["provider"] == "hermes" and "config_error" not in cleaned[2]

    # Re-sanitizing a stored (quarantined) seat keeps the diagnostic while it stays disabled.
    again = sanitize_seat_configs(cleaned)
    assert again[0]["config_error"] == "unknown_provider" and again[0]["enabled"] is False
    # Re-enabling an explicitly valid provider clears it.
    fixed = sanitize_seat_configs([{**again[0], "provider": "claude", "enabled": True}])
    assert "config_error" not in fixed[0] and fixed[0]["enabled"] is True
