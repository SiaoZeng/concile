"""`providers.transport.oneshot`: the shared one-process-per-turn runner of Claude, Hermes and AGY stream-json.

Real child processes (the system Python running small scripts): watchdog idle/total expiry and progress
extension, the bounded and redacted stderr tail, Stop through the `ProcessTable`, exactly one terminal
outcome, the process group / scrubbed child environment, and a prompt far beyond the argv limit over stdin.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, List

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from concile.agy_adapter import AgyAdapter
from concile.providers.timeouts import ProgressDeadline
from concile.providers.transport import oneshot
from concile.providers.transport.oneshot import (
    MAX_STDERR_LINE_CHARS,
    OneShotStreamRunner,
    ProcessTable,
    close_process_pipes,
)

_SECRET = "ghp_" + "A" * 36


def _script(tmp_path: Path, name: str, body: str) -> List[str]:
    path = tmp_path / name
    path.write_text(body, encoding="utf-8")
    return [sys.executable, str(path)]


def _runner(argv: List[str], **kw: Any) -> OneShotStreamRunner:
    deadline = kw.pop("deadline", None) or ProgressDeadline(30, 30)
    opts: Dict[str, Any] = dict(popen=subprocess.Popen, driver="claude", label="Test", stdin_payload="",
                                deadline=deadline, procs=kw.pop("procs", None) or ProcessTable(),
                                timeout_message=lambda kind, lim: f"{kind} after {lim}s", poll_interval=0.05)
    opts.update(kw)
    return OneShotStreamRunner(argv, **opts)


def test_records_plain_lines_and_exactly_one_outcome(tmp_path):
    argv = _script(tmp_path, "child.py", "\n".join([
        "import json, sys",
        "data = sys.stdin.read()",
        "print('Session: s1', flush=True)",
        "print('{broken', flush=True)",
        "print(json.dumps({'echo': data}), flush=True)",
        "print(json.dumps([1, 2]), flush=True)",  # not an object: a plain line
    ]))
    plain: List[str] = []
    runner = _runner(argv, stdin_payload="hello")
    with pytest.raises(RuntimeError, match="not finished"):
        _ = runner.outcome
    with runner:
        records = list(runner.records(on_plain=plain.append))
    assert records == [{"echo": "hello"}] and plain == ["Session: s1", "[1, 2]"]
    first = runner.outcome
    assert (first.status, first.returncode, first.timeout_reason) == ("exited", 0, "")
    assert runner.finish() is first and runner.finish(reap=False) is first


def test_idle_watchdog_terminates_and_stops_the_stream(tmp_path):
    argv = _script(tmp_path, "hang.py", "import time\nprint('{\"a\": 1}', flush=True)\ntime.sleep(30)\n")
    runner = _runner(argv, deadline=ProgressDeadline(30, 1))
    started = time.monotonic()
    with runner:
        assert list(runner.records()) == [{"a": 1}]
    outcome = runner.outcome
    assert outcome.status == "timeout" and outcome.timeout_reason == "idle after 1s"
    assert time.monotonic() - started < 10
    assert runner.proc is not None and runner.proc.poll() is not None


def test_progress_extension_and_failing_tick_keep_the_deadline(tmp_path):
    # Activity every 0.2 s extends the 1 s soft deadline (max 4 s); the child finishes after ~1.6 s.
    argv = _script(tmp_path, "busy.py", "import time\nfor i in range(8):\n    print(i, flush=True)\n    time.sleep(0.2)\n")
    statuses: List[str] = []
    ticks: List[int] = []

    def tick() -> bool:
        ticks.append(1)
        raise RuntimeError("probe broke")

    runner = _runner(argv, deadline=ProgressDeadline(1, 1, 4), on_status=statuses.append, on_tick=tick)
    with runner:
        list(runner.records())
    assert runner.outcome.status == "exited" and runner.outcome.returncode == 0
    assert ticks, "the watchdog keeps running although the progress probe raises"
    assert any(s.startswith("Test: active · timeout extended") for s in statuses), statuses


def test_stderr_tail_is_bounded_and_redacted(tmp_path):
    body = "\n".join([
        "import sys",
        f"sys.stderr.write('token {_SECRET}\\n')",
        "for i in range(500):",
        "    sys.stderr.write(str(i) + 'x' * 10000 + '\\n')",
        f"sys.stderr.write('last {_SECRET}\\n')",
        "sys.exit(3)",
    ])
    runner = _runner(_script(tmp_path, "noisy.py", body))
    with runner:
        list(runner.records())
    tail = runner.outcome.stderr_tail
    lines = tail.splitlines()
    assert runner.outcome.returncode == 3
    assert len(lines) <= 80 and max(len(ln) for ln in lines) <= MAX_STDERR_LINE_CHARS
    assert _SECRET not in tail and lines[-1] == "last <REDACTED>"


def test_cancel_through_the_process_table(tmp_path):
    procs = ProcessTable()
    argv = _script(tmp_path, "slow.py", "import time\nprint('{\"go\": 1}', flush=True)\ntime.sleep(30)\n")
    runner = _runner(argv, procs=procs, run_key="room:seat")
    box: Dict[str, Any] = {}

    def consume() -> None:
        with runner:
            for rec in runner.records():
                box["first"] = rec

    worker = threading.Thread(target=consume)
    worker.start()
    deadline = time.monotonic() + 5
    while "first" not in box and time.monotonic() < deadline:
        time.sleep(0.02)
    assert "room:seat" in procs
    assert procs.cancel("room:seat") is True
    worker.join(10)
    assert not worker.is_alive()
    assert runner.outcome.status == "cancelled"
    assert "room:seat" not in procs and not procs.is_cancelled("room:seat")
    assert procs.cancel("room:seat") is False  # nothing running any more


def test_exception_in_the_parse_loop_still_tears_down_once(tmp_path):
    procs = ProcessTable()
    argv = _script(tmp_path, "loop.py", "import time\nwhile True:\n    print('{\"x\": 1}', flush=True)\n    time.sleep(0.05)\n")
    runner = _runner(argv, procs=procs, run_key="k")
    with pytest.raises(ValueError, match="parser"):
        with runner:
            for _rec in runner.records():
                raise ValueError("parser rejected the record")
    assert runner.outcome.status == "exited" and "k" not in procs
    deadline = time.monotonic() + 5
    while runner.proc.poll() is None and time.monotonic() < deadline:
        time.sleep(0.05)
    assert runner.proc.poll() is not None, "an aborted parse never leaves the child running"
    assert runner.write_line("{}") is False


def test_child_runs_in_its_own_group_with_the_scrubbed_seat_env(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-should-not-leak")  # another driver's credential
    monkeypatch.setenv("CONCILE_DATA_DIR", "/tmp/internal")
    body = "\n".join([
        "import json, os",
        "print(json.dumps({'seat': os.environ.get('CONCILE_CHILD_SEAT'), 'openai': 'OPENAI_API_KEY' in os.environ,",
        "                  'internal': 'CONCILE_DATA_DIR' in os.environ, 'overlay': os.environ.get('X_OVERLAY'),",
        "                  'leader': os.getpgid(0) == os.getpid()}), flush=True)",
    ])
    runner = _runner(_script(tmp_path, "env.py", body), overlay={"X_OVERLAY": "1"})
    with runner:
        (rec,) = list(runner.records())
    assert rec == {"seat": "1", "openai": False, "internal": False, "overlay": "1", "leader": True}


def test_bidirectional_stdin_frames_and_close(tmp_path):
    body = "\n".join([
        "import json, sys",
        "for raw in sys.stdin:",
        "    frame = json.loads(raw)",
        "    print(json.dumps({'got': frame}), flush=True)",
        "print(json.dumps({'eof': True}), flush=True)",
    ])
    runner = _runner(_script(tmp_path, "bidi.py", body), stdin_payload='{"n": 1}\n', keep_stdin_open=True)
    seen: List[Dict[str, Any]] = []
    with runner:
        for rec in runner.records():
            seen.append(rec)
            if rec.get("got") == {"n": 1}:
                assert runner.write_line('{"n": 2}') is True
            elif rec.get("got") == {"n": 2}:
                runner.close_stdin()
    assert seen == [{"got": {"n": 1}}, {"got": {"n": 2}}, {"eof": True}]
    close_process_pipes(runner.proc)


def test_prompt_far_beyond_the_argv_limit_goes_over_stdin(tmp_path):
    prompt = "p" * (3 * 1024 * 1024)
    body = "import hashlib, json, sys\ndata = sys.stdin.read()\nprint(json.dumps({'n': len(data), 'h': hashlib.sha256(data.encode()).hexdigest()}), flush=True)\n"
    runner = _runner(_script(tmp_path, "big.py", body), stdin_payload=prompt)
    with runner:
        (rec,) = list(runner.records())
    assert rec == {"n": len(prompt), "h": hashlib.sha256(prompt.encode()).hexdigest()}
    assert all(len(arg) < 4096 for arg in runner.proc.args)


def test_agy_large_prompt_travels_as_a_stdin_frame_not_argv(tmp_path):
    """P2-10: a 2 MiB AGY prompt (E2BIG on argv) arrives intact and never appears in the command line."""
    argv_log = tmp_path / "argv.json"
    fake = tmp_path / "fake_agy"
    fake.write_text("\n".join([
        f"#!{sys.executable}",
        "import json, sys",
        "if sys.argv[1:2] == ['models']:",
        "    sys.exit(0)",
        f"open({str(argv_log)!r}, 'w').write(json.dumps(sys.argv[1:]))",
        "frame = json.loads(sys.stdin.readline())",
        "text = frame['message']['content']",
        "print(json.dumps({'event': 'init', 'conversation_id': 'c_big', 'init': {'model': 'm'}}), flush=True)",
        "print(json.dumps({'event': 'result', 'result': {'conversation_id': 'c_big', 'status': 'SUCCESS',",
        "                  'response': 'len=%d' % len(text)}}), flush=True)",
        "assert sys.stdin.read() == ''  # the adapter closes stdin after `result`",
    ]), encoding="utf-8")
    fake.chmod(0o755)
    adapter = AgyAdapter(agy_bin=str(fake), brain_root=tmp_path / "brain")
    prompt = "Q" * (2 * 1024 * 1024)
    try:
        res = adapter.run_turn(prompt, run_key="r:agy", workspace_path=str(tmp_path), access_mode="turbo", timeout=30)
    finally:
        adapter.close()
    assert res["response"] == f"len={len(prompt)}" and res["thread_id"] == "c_big"
    argv = json.loads(argv_log.read_text(encoding="utf-8"))
    assert argv[:4] == ["--input-format", "stream-json", "--output-format", "stream-json"]
    assert not any("QQQQ" in arg or arg.startswith("--print") for arg in argv)
    assert os.path.getsize(argv_log) < 4096


_BG_HOLDER = "\n".join([
    "import json, subprocess, sys",
    "sys.stdin.read()",
    # A tool's background job: inherits stdout (and the process group) and outlives the CLI.
    "job = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])",
    "open(sys.argv[1], 'w').write(str(job.pid))",
    "print(json.dumps({'type': 'result', 'result': 'done'}), flush=True)",
])


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def _wait_gone(pid: int, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not _pid_alive(pid):
            return True
        time.sleep(0.05)
    return False


def test_leader_exit_while_a_background_job_holds_stdout_ends_the_turn(tmp_path):
    """The CLI exited normally but a group member kept stdout open: the group is reaped after the orphan
    grace instead of the turn waiting for the job (or the deadline)."""
    pid_file = tmp_path / "job.pid"
    runner = _runner(_script(tmp_path, "bg.py", _BG_HOLDER) + [str(pid_file)], deadline=ProgressDeadline(60, 60))
    started = time.monotonic()
    with runner:
        records = list(runner.records())
    elapsed = time.monotonic() - started
    assert records == [{"type": "result", "result": "done"}]
    assert (runner.outcome.status, runner.outcome.returncode) == ("exited", 0)
    assert elapsed < 8, f"the turn waited {elapsed:.1f}s for a background job"
    assert _wait_gone(int(pid_file.read_text(encoding="utf-8")))


def test_deadline_and_stop_stay_in_force_after_the_leader_exited(tmp_path, monkeypatch):
    """While a group member holds stdout after the CLI exited, the watchdog keeps enforcing the deadline and a
    Stop still reaches the group (`ProcessTable.cancel` used to return False for a dead leader)."""
    monkeypatch.setattr(oneshot, "ORPHAN_GRACE_S", 60.0)  # keep the holder alive: only deadline/Stop may end it
    pid_file = tmp_path / "job.pid"
    argv = _script(tmp_path, "bg.py", _BG_HOLDER) + [str(pid_file)]

    timed = _runner(argv, deadline=ProgressDeadline(60, 1))
    started = time.monotonic()
    with timed:
        list(timed.records())
    assert timed.outcome.status == "timeout" and timed.outcome.timeout_reason == "idle after 1s"
    assert time.monotonic() - started < 8
    assert _wait_gone(int(pid_file.read_text(encoding="utf-8")))

    procs = ProcessTable()
    stopped = _runner(argv, procs=procs, run_key="room:seat")
    box: Dict[str, Any] = {}

    def consume() -> None:
        with stopped:
            box["records"] = list(stopped.records())

    worker = threading.Thread(target=consume)
    worker.start()
    deadline = time.monotonic() + 5
    while (stopped.proc is None or stopped.proc.poll() is None) and time.monotonic() < deadline:
        time.sleep(0.02)
    assert stopped.proc is not None and stopped.proc.poll() is not None, "the CLI should have exited"
    assert procs.cancel("room:seat") is True
    worker.join(10)
    assert not worker.is_alive() and box["records"] == [{"type": "result", "result": "done"}]
    assert stopped.outcome.status == "cancelled"
    assert _wait_gone(int(pid_file.read_text(encoding="utf-8")))
    assert procs.cancel("room:seat") is False


class _ExitedLeader:
    """A Popen stand-in whose leader already exited (a group member may still hold stdout)."""

    def poll(self) -> int:
        return 0


def test_stop_of_a_dead_leader_turn_is_marked_before_the_group_is_signalled(monkeypatch):
    """The signal ends the group, the reader sees EOF and `release`s the key right away. The Stop mark used to be
    set only after `terminate_tree` returned, so a stopped turn could finish as `exited` (macOS CI flake of
    `test_deadline_and_stop_stay_in_force_after_the_leader_exited`)."""
    procs = ProcessTable()
    proc = _ExitedLeader()
    procs.register("room:seat", proc)  # type: ignore[arg-type]
    seen: Dict[str, bool] = {}

    def signal_and_reader_releases(p: Any, grace: float) -> bool:
        seen["released_as_cancelled"] = procs.release("room:seat", p)
        return True

    monkeypatch.setattr(oneshot, "terminate_tree", signal_and_reader_releases)
    assert procs.cancel("room:seat") is True
    assert seen["released_as_cancelled"] is True

    # Nothing of the group left: the turn finishes on its own and is not reported as stopped.
    procs.register("room:seat", proc)  # type: ignore[arg-type]
    monkeypatch.setattr(oneshot, "terminate_tree", lambda p, grace: False)
    assert procs.cancel("room:seat") is False
    assert procs.release("room:seat", proc) is False  # type: ignore[arg-type]
