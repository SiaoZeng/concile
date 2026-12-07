"""Transcript-driven, `subprocess.Popen`-compatible fake provider process.

Patch point (no production change): every Concile adapter module does ``import subprocess`` and
spawns with ``subprocess.Popen(...)`` (codex_adapter, pi_adapter, acp_adapter, claude_adapter,
agy_adapter, hermes_adapter). `install()` replaces the module attribute ``<adapter>.subprocess``
with `ReplaySubprocessModule`, a module proxy whose ``Popen`` is bound to a
`ReplayProcessFactory` and whose ``run`` is recorded/scripted; every other attribute (``PIPE``,
``DEVNULL``, ``TimeoutExpired``, ...) is the real `subprocess` one. The global `subprocess` module
and other modules stay untouched, so concurrent tests are unaffected.

The fake uses real OS pipes, so the adapters' reader threads, text/binary modes, line buffering and
EOF semantics behave exactly as with a real child. Each fake process runs two daemon threads:
a stdin reader (frames outbound lines into a queue) and a driver (executes the transcript in order).
`ReplayProcessFactory.close()` stops and JOINS both threads of every process (the stdin reader is
woken through a private pipe even when the adapter never closes stdin), so no harness thread
outlives its test (pytest runs with ``error::PytestUnhandledThreadExceptionWarning``).

`proc_utils.terminate_tree()` works unchanged: fake PIDs start above every platform's PID limit, so
``os.getpgid`` raises ``ProcessLookupError`` and the helper falls back to ``proc.terminate()`` /
``proc.kill()``, which the fake turns into ``returncode = -signum``.
"""

from __future__ import annotations

import io
import itertools
import json
import os
import queue
import select
import signal
import subprocess
import threading
import types
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

from .gates import DEFAULT_TIMEOUT, ReplayGates
from .transcript import Transcript, TranscriptError, match_frame, materialize, signal_number

_REAL_SUBPROCESS = subprocess
# Above PID_MAX on macOS (99999) and Linux (<= 4194304): never collides with a real process.
_PID_BASE = 5_000_000
# Non-secret environment overlays adapters add per launch (AGY lean profile); see `FakePopen.env_markers`.
ENV_MARKERS = ("GEMINI_HOME", "AGY_CLI_DISABLE_AUTO_UPDATE")
_pid_counter = itertools.count(1)
_pid_lock = threading.Lock()


class ReplayProcessError(RuntimeError):
    """Raised at spawn time when the fake process cannot honour the adapter's request."""


def _next_pid() -> int:
    with _pid_lock:
        return _PID_BASE + next(_pid_counter)


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        n = os.write(fd, view)
        view = view[n:]


def _fatal_signal_tail(entries: Sequence[Dict[str, Any]]) -> int:
    """Index of the first entry of the trailing `emit_inbound` run before `runtime_exit(trigger=signal)`.

    `len(entries)` when the transcript does not end by a signal.
    """
    if not entries or entries[-1]["type"] != "runtime_exit" or entries[-1].get("trigger") != "signal":
        return len(entries)
    start = len(entries) - 1
    while start > 0 and entries[start - 1]["type"] == "emit_inbound":
        start -= 1
    return start


class FakePopen:
    """Popen-compatible fake; instantiate through `ReplayProcessFactory.popen_class`."""

    _factory: "ReplayProcessFactory"

    def __class_getitem__(cls, item: Any) -> Any:  # `subprocess.Popen[str]` in annotations
        return cls

    def __init__(self, args: Any, bufsize: int = -1, executable: Any = None, stdin: Any = None,
                 stdout: Any = None, stderr: Any = None, preexec_fn: Any = None, close_fds: bool = True,
                 shell: bool = False, cwd: Any = None, env: Optional[Dict[str, str]] = None,
                 universal_newlines: Optional[bool] = None, startupinfo: Any = None, creationflags: int = 0,
                 restore_signals: bool = True, start_new_session: bool = False, pass_fds: Sequence[int] = (),
                 *, encoding: Optional[str] = None, errors: Optional[str] = None, text: Optional[bool] = None,
                 **kwargs: Any) -> None:
        factory = type(self)._factory
        self.args = args
        self.argv: List[str] = [str(a) for a in (args if isinstance(args, (list, tuple)) else [args])]
        self.cwd = str(cwd) if cwd is not None else None
        self.start_new_session = bool(start_new_session)
        # Never keep the environment (it may hold credentials); only the seat marker and the
        # allow-listed, non-secret launch overlays in `ENV_MARKERS` are kept for assertions.
        self.child_seat_env = bool(env and env.get("CONCILE_CHILD_SEAT") == "1")
        self.env_markers: Dict[str, str] = {k: str(env[k]) for k in ENV_MARKERS if env and k in env}
        self.pid = _next_pid()
        self.returncode: Optional[int] = None
        self.signals: List[int] = []
        # Signals consumed by `expect_signal` entries: the process survived them.
        self._survived_signals = 0
        self.outbound: List[Tuple[str, Any]] = []
        self.late_outbound: List[Tuple[str, Any]] = []
        self.errors: List[str] = []
        self.cursor = 0
        self.completed = False

        self._lock = threading.Lock()
        self._exited = threading.Event()
        self._signalled = threading.Event()
        # Set while the transcript can only go on after a signal (`expect_signal`,
        # `runtime_exit(trigger=signal)`) and once the process exited: nothing more happens on its own.
        self.quiescent = threading.Event()
        self._outq: "queue.Queue[Tuple[str, Any, str]]" = queue.Queue()
        self._teardown = False
        self._threads: List[threading.Thread] = []
        # Self-pipe that wakes the stdin reader on teardown (see `stop_threads`).
        self._wake_r: Optional[int] = None
        self._wake_w: Optional[int] = None

        transcript = factory._take_transcript(self.argv)
        self.transcript = transcript
        self._fatal_tail = _fatal_signal_tail(transcript.entries)
        self._gates = factory.gates
        self._placeholders = factory.placeholders
        self._expect_timeout = factory.expect_timeout
        self._captures: Dict[str, Any] = {}

        framing = transcript.stdin_framing
        if framing == "none" and stdin == subprocess.PIPE:
            raise ReplayProcessError(f"{transcript.source}: stdin_framing 'none' but the adapter requested stdin=PIPE")
        if framing != "none" and stdin != subprocess.PIPE:
            raise ReplayProcessError(f"{transcript.source}: stdin_framing {framing!r} but stdin is not a pipe")

        self.text_mode = bool(text or universal_newlines or encoding or errors)
        enc = encoding or "utf-8"
        errs = errors or "strict"
        line_buffering = False
        if self.text_mode and bufsize == 1:
            line_buffering = True
            bufsize = -1

        self.stdin: Any = None
        self.stdout: Any = None
        self.stderr: Any = None
        self._child_stdin_r: Optional[int] = None
        self._child_stdout_w: Optional[int] = None
        self._child_stderr_w: Optional[int] = None
        self._stderr_to_stdout = False

        if stdin == subprocess.PIPE:
            r, w = os.pipe()
            self._child_stdin_r = r
            self.stdin = io.open(w, "wb", bufsize)
            if self.text_mode:
                self.stdin = io.TextIOWrapper(self.stdin, write_through=True, line_buffering=line_buffering,
                                              encoding=enc, errors=errs)
        if stdout == subprocess.PIPE:
            r, w = os.pipe()
            self._child_stdout_w = w
            self.stdout = io.open(r, "rb", bufsize)
            if self.text_mode:
                self.stdout = io.TextIOWrapper(self.stdout, encoding=enc, errors=errs)
        if stderr == subprocess.PIPE:
            r, w = os.pipe()
            self._child_stderr_w = w
            self.stderr = io.open(r, "rb", bufsize)
            if self.text_mode:
                self.stderr = io.TextIOWrapper(self.stderr, encoding=enc, errors=errs)
        elif stderr == subprocess.STDOUT:
            self._stderr_to_stdout = True

        factory._register(self)
        if self._child_stdin_r is not None:
            self._wake_r, self._wake_w = os.pipe()
            self._threads.append(threading.Thread(target=self._stdin_reader, daemon=True,
                                                  name=f"replay-stdin-{transcript.provider}-{self.pid}"))
        self._threads.append(threading.Thread(target=self._drive, daemon=True,
                                              name=f"replay-driver-{transcript.provider}-{self.pid}"))
        for thread in self._threads:
            thread.start()

    # ------------------------------------------------------------------ Popen API
    def poll(self) -> Optional[int]:
        return self.returncode

    def wait(self, timeout: Optional[float] = None) -> int:
        if not self._exited.wait(timeout):
            raise subprocess.TimeoutExpired(self.args, timeout)
        assert self.returncode is not None
        return self.returncode

    def send_signal(self, sig: int) -> None:
        with self._lock:
            if self.returncode is not None:
                return
            self.signals.append(int(sig))
        self._signalled.set()
        self._outq.put(("signal", int(sig), ""))
        self._gates.wake()

    def terminate(self) -> None:
        self.send_signal(signal.SIGTERM)

    def kill(self) -> None:
        self.send_signal(getattr(signal, "SIGKILL", signal.SIGTERM))

    def communicate(self, input: Any = None, timeout: Optional[float] = None) -> Tuple[Any, Any]:
        if input is not None and self.stdin is not None:
            self.stdin.write(input)
        if self.stdin is not None:
            self.stdin.close()
        chunks: Dict[str, Any] = {}

        def _read(name: str, stream: Any) -> None:
            chunks[name] = stream.read() if stream is not None else None

        readers = [threading.Thread(target=_read, args=(n, s), daemon=True)
                   for n, s in (("stdout", self.stdout), ("stderr", self.stderr))]
        for t in readers:
            t.start()
        self.wait(timeout)
        for t in readers:
            t.join(timeout)
        return chunks.get("stdout"), chunks.get("stderr")

    def __enter__(self) -> "FakePopen":
        return self

    def __exit__(self, *exc: Any) -> None:
        for stream in (self.stdout, self.stderr, self.stdin):
            try:
                if stream is not None:
                    stream.close()
            except OSError:
                pass
        self.wait()

    def __repr__(self) -> str:
        return (
            f"<FakePopen pid={self.pid} provider={self.transcript.provider} "
            f"scenario={self.transcript.scenario} rc={self.returncode}>"
        )

    # ------------------------------------------------------------------ child side
    def _push(self, kind: str, value: Any, text: str) -> None:
        with self._lock:
            target = self.late_outbound if self.returncode is not None else self.outbound
            target.append((kind, value))
        self._outq.put((kind, value, text))

    def _push_line(self, raw: bytes) -> None:
        text = raw.decode("utf-8", errors="replace").rstrip("\r")
        if not text.strip():
            return
        try:
            value = json.loads(text)
        except json.JSONDecodeError:
            self._push("raw", text, text)
            return
        self._push("frame", value, text)

    def _stdin_reader(self) -> None:
        fd = self._child_stdin_r
        wake = self._wake_r
        assert fd is not None and wake is not None
        framing = self.transcript.stdin_framing
        buf = b""
        try:
            while True:
                try:
                    ready, _, _ = select.select([fd, wake], [], [])
                    if wake in ready:
                        break  # teardown: stop reading even though the adapter kept stdin open
                    chunk = os.read(fd, 65536)
                except OSError:
                    break
                if not chunk:
                    break
                buf += chunk
                if framing == "lines":
                    while b"\n" in buf:
                        line, buf = buf.split(b"\n", 1)
                        self._push_line(line)
        finally:
            if framing == "lines" and buf:
                self._push_line(buf)
            elif framing == "eof":
                payload = buf.decode("utf-8", errors="replace")
                self._push("raw", payload, payload)
            self._push("eof", None, "")
            try:
                os.close(fd)
            except OSError:
                pass

    def _emit_bytes(self, stream: str, data: bytes) -> None:
        fd = self._child_stderr_w if stream == "stderr" and not self._stderr_to_stdout else self._child_stdout_w
        if stream == "stderr" and self._child_stderr_w is None and not self._stderr_to_stdout:
            return  # stderr not captured by the adapter (DEVNULL / inherited)
        if fd is None:
            raise ReplayProcessError(f"adapter did not open a {stream} pipe")
        _write_all(fd, data)

    def _fail(self, message: str, *, returncode: int = 1) -> None:
        self.errors.append(message)
        self._finish(returncode)

    def _finish(self, returncode: int) -> None:
        with self._lock:
            if self.returncode is not None:
                return
            self.returncode = int(returncode)
            fds = [self._child_stdout_w, self._child_stderr_w]
            self._child_stdout_w = None
            self._child_stderr_w = None
        for fd in fds:
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
        self._exited.set()
        self.quiescent.set()
        self._gates.wake()

    def wait_quiescent(self, timeout: float = DEFAULT_TIMEOUT) -> None:
        """Block until the process waits only for a signal or exited (failure guard: `timeout`)."""
        if not self.quiescent.wait(timeout):
            stuck = self.transcript.describe(min(self.cursor, len(self.transcript.entries) - 1))
            raise AssertionError(f"{self!r} never became quiescent; at entry #{self.cursor + 1} ({stuck})")

    def _signal_error(self, sig: int, index: int) -> None:
        if self._teardown:
            self._finish(-sig)
            return
        try:
            name = signal.Signals(sig).name
        except ValueError:
            name = str(sig)
        self._fail(f"{self.transcript.describe(index)}: process received {name} before the transcript reached "
                   f"runtime_exit(trigger=signal)", returncode=-sig)

    def _matches_ignored(self, kind: str, value: Any) -> bool:
        if kind != "frame":
            return False
        for pattern in self.transcript.ignore_outbound:
            err, _ = match_frame(pattern, value, mode="subset", placeholders=self._placeholders)
            if err is None:
                return True
        return False

    def _match_expected(self, entry: Dict[str, Any], kind: str, value: Any,
                        text: str) -> Tuple[Optional[str], Dict[str, Any]]:
        """Match one outbound item against an ``expect_outbound`` entry; no side effects."""
        if "eof" in entry:
            return (None, {}) if kind == "eof" else (f"expected the adapter to close stdin, got {kind} {text!r}", {})
        if kind == "eof":
            return f"adapter closed stdin; expected {json.dumps(entry.get('frame', entry.get('raw')))}", {}
        if "frame" in entry:
            if kind != "frame":
                return f"expected a JSON frame, got raw text {text!r}", {}
            err, caps = match_frame(entry["frame"], value, mode=str(entry.get("match") or "exact"),
                                    placeholders=self._placeholders, captures=self._captures)
        else:
            err, caps = match_frame(entry["raw"], text, mode="exact",
                                    placeholders=self._placeholders, captures=self._captures)
        return (f"outbound mismatch: {err}", {}) if err else (None, caps)

    def _expect(self, index: int, entry: Dict[str, Any]) -> bool:
        where = self.transcript.describe(index)
        while True:
            try:
                kind, value, text = self._outq.get(timeout=self._expect_timeout)
            except queue.Empty:
                self._fail(f"{where}: adapter never sent the expected outbound frame within {self._expect_timeout}s")
                return False
            if kind == "signal":
                self._signal_error(int(value), index)
                return False
            err, caps = self._match_expected(entry, kind, value, text)
            if err is None:
                self._captures.update(caps)
                return True
            # The expected entry wins over `ignore_outbound`; only non-matching frames are skipped.
            if self._matches_ignored(kind, value):
                continue
            self._fail(f"{where}: {err}")
            return False

    def _emit(self, index: int, entry: Dict[str, Any]) -> bool:
        where = self.transcript.describe(index)
        # The recorder only writes inbound entries before `runtime_exit(trigger=signal)` without an
        # `expect_signal` between them when Concile had READ them before it sent that fatal signal. A
        # Stop that reaches the fake earlier only raced the replay's scheduling: the recorded output
        # comes first, as it did in the recording (it was already in the pipe), then the signal ends the
        # process. Anywhere else an early signal is a replay error.
        fatal_tail = index >= self._fatal_tail and not self._teardown
        if not self._gates.before(entry.get("label"), abort=None if fatal_tail else self._signalled):
            sig = self.signals[-1] if self.signals else signal.SIGTERM
            self._signal_error(int(sig), index)
            return False
        if self._signalled.is_set() and not fatal_tail:
            self._signal_error(int(self.signals[-1]), index)
            return False
        try:
            if "frame" in entry:
                frame = materialize(entry["frame"], placeholders=self._placeholders, captures=self._captures)
                data = json.dumps(frame, ensure_ascii=False) + "\n"
            else:
                data = str(entry["raw"])
                data = data if data.endswith("\n") else data + "\n"
                data = materialize(data, placeholders=self._placeholders)
            self._emit_bytes(str(entry.get("stream") or "stdout"), data.encode("utf-8"))
        except (OSError, ReplayProcessError, TranscriptError) as exc:
            self._fail(f"{where}: could not emit inbound frame: {exc}")
            return False
        return True

    def _expect_signal(self, index: int, entry: Dict[str, Any]) -> bool:
        """Wait until the adapter signals the process; the process survives and the transcript continues."""
        where = self.transcript.describe(index)
        wanted_sig = signal_number(entry["signal"]) if entry.get("signal") else None
        self.quiescent.set()
        while True:
            try:
                kind, value, text = self._outq.get(timeout=self._expect_timeout)
            except queue.Empty:
                self._fail(f"{where}: adapter never signalled the process within {self._expect_timeout}s")
                return False
            if kind == "signal":
                break
            if self._matches_ignored(kind, value):
                continue
            self._fail(f"{where}: expected the adapter to signal the process, got outbound {kind} {text!r}")
            return False
        self.quiescent.clear()
        sig = int(value)
        if wanted_sig is not None and sig != wanted_sig and not self._teardown:
            self._fail(f"{where}: expected {entry['signal']}, received signal {sig}", returncode=-sig)
            return False
        with self._lock:
            self._survived_signals += 1
            if len(self.signals) == self._survived_signals:
                # No newer signal is pending: later emits must not treat this one as fatal.
                self._signalled.clear()
        return True

    def _exit(self, index: int, entry: Dict[str, Any]) -> None:
        where = self.transcript.describe(index)
        trigger = str(entry.get("trigger") or "self")
        code = int(entry.get("code", 0))
        wanted_sig = signal_number(entry["signal"]) if entry.get("signal") else None
        if trigger == "self":
            self._finish(-wanted_sig if wanted_sig else code)
            return
        if trigger == "signal":
            self.quiescent.set()
        stdin_closed = False
        while True:
            kind, value, text = self._outq.get()
            if kind == "signal":
                sig = int(value)
                if trigger == "signal" and wanted_sig is not None and sig != wanted_sig and not self._teardown:
                    self._fail(f"{where}: expected {entry['signal']}, received signal {sig}", returncode=-sig)
                    return
                self._finish(-sig)
                return
            if kind == "eof":
                stdin_closed = True
                if trigger == "stdin_eof":
                    self._finish(code)
                    return
                continue
            if self._matches_ignored(kind, value):
                continue
            if not stdin_closed:
                self.errors.append(f"{where}: unexpected outbound {kind} while waiting for exit: {text!r}")

    def _drive(self) -> None:
        entries = self.transcript.entries
        try:
            for index, entry in enumerate(entries):
                self.cursor = index
                etype = entry["type"]
                if etype == "expect_outbound":
                    ok = self._expect(index, entry)
                elif etype == "emit_inbound":
                    ok = self._emit(index, entry)
                elif etype == "expect_signal":
                    ok = self._expect_signal(index, entry)
                else:
                    self._exit(index, entry)
                    ok = self.returncode is not None and not self.errors
                if not ok:
                    return
                self._gates.mark(entry.get("label"))
            self.cursor = len(entries)
            self.completed = True
        except Exception as exc:  # noqa: BLE001 - harness bug: surface it instead of hanging the adapter
            self._fail(f"{self.transcript.source}: replay driver crashed: {exc!r}")
        finally:
            if self.returncode is None:
                self._finish(1)

    def teardown_kill(self) -> None:
        self._teardown = True
        self.kill()

    def stop_threads(self, timeout: float = DEFAULT_TIMEOUT) -> List[str]:
        """Wake and join this process' harness threads; returns the names of threads still alive.

        Call after the process exited or was killed (the driver then has nothing left to wait for).
        """
        if self._wake_w is not None:
            try:
                os.write(self._wake_w, b"x")
            except OSError:
                pass
        stuck = []
        for thread in self._threads:
            thread.join(timeout)
            if thread.is_alive():
                stuck.append(thread.name)
        if not stuck:
            for fd in (self._wake_r, self._wake_w):
                if fd is not None:
                    try:
                        os.close(fd)
                    except OSError:
                        pass
            self._wake_r = self._wake_w = None
        return stuck


class ReplaySubprocessModule(types.ModuleType):
    """Stand-in for the `subprocess` module inside ONE adapter module."""

    def __init__(self, factory: "ReplayProcessFactory") -> None:
        super().__init__("subprocess")
        self.Popen = factory.popen_class
        self.run = factory.run

    def __getattr__(self, name: str) -> Any:
        return getattr(_REAL_SUBPROCESS, name)


RunHandler = Callable[[List[str], Dict[str, Any]], "subprocess.CompletedProcess[Any]"]


class ReplayProcessFactory:
    """Hands out one transcript per spawned process, in order, and collects diagnostics."""

    def __init__(self, transcripts: Iterable[Transcript], *, gates: Optional[ReplayGates] = None,
                 placeholders: Optional[Dict[str, str]] = None, expect_timeout: float = DEFAULT_TIMEOUT,
                 run_handler: Optional[RunHandler] = None) -> None:
        self._pending: List[Transcript] = list(transcripts)
        self.gates = gates or ReplayGates()
        self.placeholders: Dict[str, str] = dict(placeholders or {})
        self.expect_timeout = float(expect_timeout)
        self.run_handler = run_handler
        self.processes: List[FakePopen] = []
        self.spawn_errors: List[str] = []
        self.run_calls: List[List[str]] = []
        self._lock = threading.Lock()
        self._spawned = threading.Condition(self._lock)
        self.popen_class = type("ReplayPopen", (FakePopen,), {"_factory": self})

    # ------------------------------------------------------------------ hooks used by FakePopen
    def _take_transcript(self, argv: List[str]) -> Transcript:
        with self._lock:
            if not self._pending:
                msg = f"unexpected spawn (no transcript left): {argv[:3]}"
                self.spawn_errors.append(msg)
                raise ReplayProcessError(msg)
            return self._pending.pop(0)

    def _register(self, proc: FakePopen) -> None:
        with self._spawned:
            self.processes.append(proc)
            self._spawned.notify_all()

    # ------------------------------------------------------------------ subprocess.run stand-in
    def run(self, *popenargs: Any, **kwargs: Any) -> "subprocess.CompletedProcess[Any]":
        args = popenargs[0] if popenargs else kwargs.get("args")
        argv = [str(a) for a in (args if isinstance(args, (list, tuple)) else [args])]
        with self._lock:
            self.run_calls.append(argv)
        if self.run_handler is not None:
            return self.run_handler(argv, kwargs)
        text_mode = bool(kwargs.get("text") or kwargs.get("universal_newlines") or kwargs.get("encoding"))
        empty: Any = "" if text_mode else b""
        err: Any = "replay: subprocess.run is not scripted" if text_mode else b"replay: subprocess.run is not scripted"
        return _REAL_SUBPROCESS.CompletedProcess(args, 127, stdout=empty, stderr=err)

    # ------------------------------------------------------------------ test helpers
    def install(self, monkeypatch: Any, *modules: types.ModuleType) -> "ReplayProcessFactory":
        for module in modules:
            monkeypatch.setattr(module, "subprocess", ReplaySubprocessModule(self))
        return self

    def wait_spawned(self, count: int = 1, timeout: float = DEFAULT_TIMEOUT) -> FakePopen:
        with self._spawned:
            if not self._spawned.wait_for(lambda: len(self.processes) >= count, timeout):
                raise AssertionError(f"expected {count} spawned process(es), got {len(self.processes)}")
            return self.processes[count - 1]

    def problems(self) -> List[str]:
        out = list(self.spawn_errors)
        for proc in self.processes:
            out.extend(proc.errors)
            if not proc.completed and not proc.errors:
                out.append(f"{proc.transcript.source}: stopped at entry #{proc.cursor + 1} of "
                           f"{len(proc.transcript.entries)} (rc={proc.returncode})")
        with self._lock:
            out.extend(
                f"{t.source}: transcript was never used (adapter spawned fewer processes)" for t in self._pending
            )
        return out

    def assert_complete(self, timeout: float = DEFAULT_TIMEOUT) -> None:
        """Every transcript was used and replayed to its end without mismatches."""
        for proc in list(self.processes):
            if not proc._exited.wait(timeout):
                stuck = proc.transcript.describe(min(proc.cursor, len(proc.transcript.entries) - 1))
                raise AssertionError(f"{proc!r} did not exit; stuck at entry #{proc.cursor + 1} ({stuck})")
        problems = self.problems()
        if problems:
            raise AssertionError("replay incomplete:\n- " + "\n- ".join(problems))

    def close(self) -> None:
        """Teardown: kill fake processes that are still alive, unblock every gate, join all threads."""
        procs = list(self.processes)
        for proc in procs:
            if proc.returncode is None:
                proc.teardown_kill()
        self.gates.abort()
        stuck = [name for proc in procs for name in proc.stop_threads()]
        if stuck:
            raise AssertionError(f"replay harness threads did not stop: {stuck}")


def install(monkeypatch: Any, factory: ReplayProcessFactory, *modules: types.ModuleType) -> ReplayProcessFactory:
    return factory.install(monkeypatch, *modules)
