"""One process per turn: the shared stream runner of the stream-json CLIs (plan v1.1 task 3G, assessment P2-4/P2-10).

Claude Code (`claude -p`), Hermes (`hermes chat`) and the Antigravity stream-json fallback (`agy`) each ran a
byte-identical copy of the same process harness: spawn, stderr drain, progress-deadline watchdog, Stop
bookkeeping and teardown. `OneShotStreamRunner` is that harness once; the adapters keep only their wire
parsing (the `records()` loop) and their result/exception mapping.

Guarantees of one runner:

* **Spawn** in its own process group (`proc_utils.popen_group_kwargs`) with the driver's scrubbed child
  environment (`proc_utils.child_seat_env(driver, overlay)`). The prompt goes over **stdin** (never argv: no
  `E2BIG`, not visible in `ps`), written by a writer thread so a large prompt can never deadlock against a
  child that is already writing stdout. `keep_stdin_open=True` keeps stdin open for bidirectional
  stream-json (later `write_line()` calls, `close_stdin()` once the CLI reported its result).
* **stderr** is drained continuously into a bounded tail (`StderrTail`: at most `max_lines` lines of at most
  `MAX_STDERR_LINE_CHARS` characters); `stderr_text()` is redacted.
* **Watchdog** (one thread, `poll_interval`, until the turn is torn down): the `ProgressDeadline` decides
  idle/total expiry; every stdout or stderr line counts as activity, and `on_tick()` (e.g. AGY's
  brain-transcript poller) may report active background work (it can extend the deadline,
  `ProgressDeadline.format_extension` goes to `on_status`). On expiry the process tree is terminated and
  `records()` stops. The turn ends at stdout EOF, and a background job of the CLI's tools that inherited stdout
  would hold it open after the CLI exited: once the leader has been gone for `ORPHAN_GRACE_S` without EOF, the
  watchdog terminates the rest of its process group (the same reaping `finish()` does after EOF), and the
  deadline and Stop stay in force meanwhile.
* **Cancellation:** the runner registers its process in the adapter's `ProcessTable` under the turn's run
  key; `ProcessTable.cancel(run_key)` marks the key and `terminate_tree`s the group (also when the leader
  already exited while its group still holds the turn open).
* **Exactly one terminal result:** leaving the `with` block (or `finish()`) reaps the process (after a normal
  end of stdout), terminates leftover group members, releases the run key and joins the helper threads once;
  `outcome` is the single `OneShotOutcome` (status `cancelled` > `timeout` > `exited`). Further `finish()`
  calls return the same object.
"""

from __future__ import annotations

import collections
import json
import subprocess
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, Deque, Dict, Iterator, List, Mapping, Optional, Set

from concile.log import RateLimiter, get_logger
from concile.proc_utils import child_seat_env, popen_group_kwargs, reap_after_stream, terminate_tree
from concile.providers.timeouts import ProgressDeadline
from concile.redaction import redact_text

logger = get_logger(__name__)
_LOG_LIMITER = RateLimiter(30.0)

__all__ = [
    "MAX_STDERR_LINE_CHARS",
    "ORPHAN_GRACE_S",
    "OneShotOutcome",
    "OneShotStreamRunner",
    "ProcessTable",
    "StderrTail",
    "close_process_pipes",
]

MAX_STDERR_LINE_CHARS = 4096
# How long stdout may stay open after the CLI (group leader) exited before the rest of its group is terminated.
ORPHAN_GRACE_S = 1.0
_STDERR_LINES = 80
_STDIN_LOCK_TIMEOUT = 1.0
_THREAD_JOIN_TIMEOUT = 1.0


def close_process_pipes(proc: Optional["subprocess.Popen[Any]"]) -> None:
    """Close the parent ends of a child's stdio pipes (after the child was terminated)."""
    if proc is None:
        return
    for stream in (proc.stdin, proc.stdout, proc.stderr):
        if stream is not None:
            try:
                stream.close()
            except (OSError, ValueError):
                logger.debug("could not close a provider process pipe", exc_info=True)


class ProcessTable:
    """Running provider processes by run key, plus the run keys Stop was requested for.

    One table per adapter replaces the adapters' `_procs_lock` / `_active_procs` / `_cancelled_keys` triple.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._procs: Dict[str, "subprocess.Popen[Any]"] = {}
        self._cancelled: Set[str] = set()

    def __contains__(self, key: object) -> bool:
        with self._lock:
            return key in self._procs

    def register(self, key: str, proc: "subprocess.Popen[Any]") -> None:
        """Track `proc` for `key`; a stale Stop mark of an earlier turn of the key is dropped."""
        if not key:
            return
        with self._lock:
            self._cancelled.discard(key)
            self._procs[key] = proc

    def release(self, key: str, proc: "subprocess.Popen[Any]") -> bool:
        """Forget `proc` (if it is still the key's process) and the key's Stop mark; True if Stop was requested."""
        if not key:
            return False
        with self._lock:
            if self._procs.get(key) is proc:
                self._procs.pop(key, None)
            cancelled = key in self._cancelled
            self._cancelled.discard(key)
        return cancelled

    def is_cancelled(self, key: str) -> bool:
        if not key:
            return False
        with self._lock:
            return key in self._cancelled

    def cancel(self, key: str) -> bool:
        """Stop the key's running process tree; True when a signal reached a running process.

        A registered key whose leader already exited is still a running turn while a member of its process
        group holds stdout open: the group is signalled then too (`terminate_tree` reaps a dead leader's group).
        """
        with self._lock:
            proc = self._procs.get(key)
            if proc is None:
                return False
            leader_alive = proc.poll() is None
            # Mark before signalling: the signal ends the group, the reader sees EOF and `release`s the key at
            # once, so a mark set only after `terminate_tree` raced it and a stopped turn finished as `exited`.
            self._cancelled.add(key)
        if leader_alive:
            return terminate_tree(proc, grace=1.5)
        if terminate_tree(proc, grace=1.5):
            return True
        with self._lock:
            # Nothing of the group was left: the turn is finishing on its own, so it was not stopped.
            if self._procs.get(key) is proc:
                self._cancelled.discard(key)
        return False

    def close(self) -> None:
        """Terminate every tracked process tree synchronously (server shutdown)."""
        with self._lock:
            procs = list(self._procs.items())
            self._cancelled.update(key for key, _proc in procs)
        # Synchronous escalation: a daemon reaper thread would die with the interpreter at shutdown.
        for _key, proc in procs:
            terminate_tree(proc, grace=1.5, wait=True)


class StderrTail:
    """Drain a child's stderr on a daemon thread into a bounded tail (lines and line length are capped)."""

    def __init__(self, stream: Any, *, name: str, max_lines: int = _STDERR_LINES,
                 on_line: Optional[Callable[[], None]] = None, close_on_eof: bool = False) -> None:
        self._stream = stream
        self._lines: Deque[str] = collections.deque(maxlen=max(1, int(max_lines)))
        self._on_line = on_line
        self._close_on_eof = close_on_eof
        self._thread = threading.Thread(target=self._drain, daemon=True, name=f"concile-{name}-stderr")

    def start(self) -> "StderrTail":
        if self._stream is not None:
            self._thread.start()
        return self

    def _drain(self) -> None:
        try:
            for line in self._stream:
                if self._on_line is not None:
                    self._on_line()
                self._lines.append(line if len(line) <= MAX_STDERR_LINE_CHARS else line[:MAX_STDERR_LINE_CHARS] + "\n")
        except (OSError, ValueError):
            logger.debug("provider stderr drain stopped on a closed pipe", exc_info=True)
        finally:
            if self._close_on_eof:
                try:
                    self._stream.close()
                except (OSError, ValueError):
                    logger.debug("could not close a provider stderr pipe", exc_info=True)

    def join(self, timeout: float = _THREAD_JOIN_TIMEOUT) -> None:
        if self._thread.is_alive():
            self._thread.join(timeout=timeout)

    def text(self) -> str:
        """The redacted tail (raw stderr can carry tokens from CLI diagnostics)."""
        return redact_text("".join(list(self._lines)))


@dataclass(frozen=True)
class OneShotOutcome:
    """The single terminal result of a one-shot process."""

    status: str  # cancelled | timeout | exited
    returncode: Optional[int]
    timeout_reason: str  # localized, empty unless status == "timeout"
    stderr_tail: str  # bounded and redacted


class OneShotStreamRunner:
    """Run one provider CLI turn: spawn, feed stdin, stream stdout records, enforce deadlines, tear down once.

    Usage::

        runner = OneShotStreamRunner(argv, popen=subprocess.Popen, driver=..., stdin_payload=prompt, ...)
        with runner:
            for record in runner.records():
                ...
        outcome = runner.outcome

    `popen` is the adapter module's `subprocess.Popen`, resolved at call time (tests replace the adapter
    module's `subprocess` attribute). `timeout_message(kind, limit_s)` builds the localized idle/total message.
    """

    def __init__(
        self,
        argv: List[str],
        *,
        popen: Callable[..., "subprocess.Popen[str]"],
        driver: str,
        label: str,
        stdin_payload: str,
        deadline: ProgressDeadline,
        timeout_message: Callable[[str, int], str],
        procs: ProcessTable,
        run_key: str = "",
        cwd: Optional[str] = None,
        overlay: Optional[Mapping[str, str]] = None,
        keep_stdin_open: bool = False,
        on_status: Optional[Callable[[str], None]] = None,
        on_tick: Optional[Callable[[], bool]] = None,
        poll_interval: float = 0.5,
    ) -> None:
        self._argv = list(argv)
        self._popen = popen
        self._driver = driver
        self._label = label
        self._payload = stdin_payload
        self._deadline = deadline
        self._timeout_message = timeout_message
        self._procs = procs
        self._run_key = run_key
        self._cwd = cwd
        self._overlay = dict(overlay) if overlay else None
        self._keep_stdin_open = keep_stdin_open
        self._on_status = on_status
        self._on_tick = on_tick
        self._poll_interval = max(0.01, float(poll_interval))
        self._stdin_lock = threading.Lock()
        self._stop = threading.Event()
        self._last_activity = time.monotonic()
        self._timeout_reason = ""
        self._threads: List[threading.Thread] = []
        self._stderr: Optional[StderrTail] = None
        self._outcome: Optional[OneShotOutcome] = None
        self.proc: Optional["subprocess.Popen[str]"] = None

    # ------------------------------------------------------------------ lifecycle

    def __enter__(self) -> "OneShotStreamRunner":
        self.start()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.finish(reap=exc_type is None)

    def start(self) -> None:
        """Spawn the process and start the stdin writer, stderr drain and watchdog threads."""
        if self.proc is not None:
            raise RuntimeError("one-shot runner already started")
        self.proc = self._popen(
            self._argv,
            cwd=self._cwd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            env=child_seat_env(self._driver, overlay=self._overlay),
            **popen_group_kwargs(),
        )
        self._procs.register(self._run_key, self.proc)
        self._last_activity = time.monotonic()
        self._stderr = StderrTail(self.proc.stderr, name=self._label.lower(), on_line=self.touch).start()
        watchdog = threading.Thread(target=self._watchdog, daemon=True, name=f"concile-{self._label.lower()}-watchdog")
        watchdog.start()
        self._threads.append(watchdog)
        # The writer releases the stdin lock once the prompt is written: `write_line` can never overtake it.
        self._stdin_lock.acquire()
        writer = threading.Thread(target=self._write_prompt, daemon=True, name=f"concile-{self._label.lower()}-stdin")
        writer.start()
        self._threads.append(writer)

    def finish(self, *, reap: bool = True) -> OneShotOutcome:
        """Tear down exactly once and return the terminal outcome (idempotent)."""
        if self._outcome is not None:
            return self._outcome
        proc = self.proc
        if proc is None:
            raise RuntimeError("one-shot runner was never started")
        try:
            if reap:
                reap_after_stream(proc, timeout=10)
        finally:
            self._stop.set()
            # Also reaps leftover process-group members after the leader exited (F01) and never leaves an
            # orphaned tree behind when the caller's stream parsing raised.
            terminate_tree(proc, grace=2.0)
            cancelled = self._procs.release(self._run_key, proc)
            self.close_stdin()
            for thread in self._threads:
                thread.join(timeout=_THREAD_JOIN_TIMEOUT)
            if self._stderr is not None:
                self._stderr.join()
        if cancelled:
            status = "cancelled"
        elif self._timeout_reason:
            status = "timeout"
        else:
            status = "exited"
        self._outcome = OneShotOutcome(status, proc.returncode, self._timeout_reason if status == "timeout" else "",
                                       self.stderr_text())
        return self._outcome

    @property
    def outcome(self) -> OneShotOutcome:
        if self._outcome is None:
            raise RuntimeError("one-shot runner has not finished")
        return self._outcome

    # ------------------------------------------------------------------ stdin

    def _write_prompt(self) -> None:
        try:
            stdin = self.proc.stdin if self.proc is not None else None
            if stdin is None:
                return
            stdin.write(self._payload)
            if self._keep_stdin_open:
                stdin.flush()
            else:
                stdin.close()
        except (BrokenPipeError, OSError, ValueError):
            # The CLI exited early (bad flag, auth error): the caller surfaces its stderr.
            logger.debug("could not write the prompt to the %s CLI stdin", self._label, exc_info=True)
        finally:
            self._stdin_lock.release()

    def write_line(self, line: str) -> bool:
        """Write one stdin line (bidirectional stream-json) after the prompt; False once the process is gone."""
        with self._stdin_lock:
            proc = self.proc
            if proc is None or proc.stdin is None or proc.poll() is not None or proc.stdin.closed:
                return False
            try:
                proc.stdin.write(line if line.endswith("\n") else line + "\n")
                proc.stdin.flush()
                return True
            except (BrokenPipeError, OSError, ValueError):
                logger.debug("could not write a frame to the %s CLI stdin", self._label, exc_info=True)
                return False

    def close_stdin(self) -> None:
        """Signal end of input (the CLI exits after its last turn)."""
        proc = self.proc
        if proc is None or proc.stdin is None:
            return
        if not self._stdin_lock.acquire(timeout=_STDIN_LOCK_TIMEOUT):
            logger.debug("%s CLI stdin is busy; leaving it to process teardown", self._label)
            return
        try:
            if not proc.stdin.closed:
                proc.stdin.close()
        except (BrokenPipeError, OSError, ValueError):
            logger.debug("could not close the %s CLI stdin", self._label, exc_info=True)
        finally:
            self._stdin_lock.release()

    # ------------------------------------------------------------------ stdout

    def records(self, *, on_plain: Optional[Callable[[str], None]] = None) -> Iterator[Dict[str, Any]]:
        """Yield every JSON object line of stdout; other non-empty lines go to `on_plain` (if given).

        Every line counts as activity; the iteration stops at EOF or when the watchdog fired.
        """
        proc = self.proc
        if proc is None or proc.stdout is None:
            raise RuntimeError("one-shot runner is not running")
        for raw_line in proc.stdout:
            self.touch()
            if self._timeout_reason:
                break
            line = raw_line.strip()
            if not line:
                continue
            if not line.startswith("{"):
                if on_plain is not None:
                    on_plain(line)
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                if _LOG_LIMITER.allow(f"{self._label} emitted a non-JSON line; skipping it"):
                    logger.debug("%s emitted a non-JSON line; skipping it", self._label, exc_info=True)
                continue
            if isinstance(obj, dict):
                yield obj

    # ------------------------------------------------------------------ deadlines

    def touch(self) -> None:
        """Record provider activity now (stdout/stderr lines do this themselves)."""
        self._last_activity = time.monotonic()

    @property
    def timed_out(self) -> bool:
        return bool(self._timeout_reason)

    def stderr_text(self) -> str:
        return self._stderr.text() if self._stderr is not None else ""

    def _status(self, text: str) -> None:
        if self._on_status is None:
            return
        try:
            self._on_status(text)
        except Exception:
            if _LOG_LIMITER.allow(f"{self._label} deadline status callback failed"):
                logger.debug("%s deadline status callback failed", self._label, exc_info=True)

    def _tick(self) -> bool:
        if self._on_tick is None:
            return False
        try:
            return bool(self._on_tick())
        except Exception:
            # A failing progress probe must never disable the deadline: count it as "no background work".
            if _LOG_LIMITER.allow(f"{self._label} watchdog progress probe failed"):
                logger.warning("%s watchdog progress probe failed", self._label, exc_info=True)
            return False

    def _watchdog(self) -> None:
        """Deadlines until teardown (`finish()` sets `_stop`), also after the leader exited; see the module doc."""
        proc = self.proc
        if proc is None:
            return
        leader_exit: Optional[float] = None
        orphans_reaped = False
        while not self._stop.wait(self._poll_interval):
            now = time.monotonic()
            if leader_exit is None and proc.poll() is not None:
                leader_exit = now
            if leader_exit is not None and not orphans_reaped and now - leader_exit >= ORPHAN_GRACE_S:
                orphans_reaped = True
                if terminate_tree(proc, grace=2.0):
                    logger.info("%s exited but its process group kept stdout open; terminated the group",
                                self._label)
            active_work = self._tick()
            kind, limit, ext_info = self._deadline.check(now, self._last_activity, active_work=active_work)
            if ext_info is not None:
                self._status(ProgressDeadline.format_extension(self._label, ext_info))
            if kind:
                self._timeout_reason = self._timeout_message(kind, limit)
                terminate_tree(proc)
                return
