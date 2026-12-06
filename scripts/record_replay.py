#!/usr/bin/env python3
"""Record a real provider session into a Concile replay transcript (NDJSON, format 1).

The recorder drives the REAL Concile adapter class (so argv, handshake and framing are exactly what
Concile sends) and wraps the spawned provider process: every line Concile writes to the process'
stdin becomes an ``expect_outbound`` entry, every line Concile reads from stdout/stderr becomes an
``emit_inbound`` entry, and the exit becomes ``runtime_exit``. Supported transports: JSON-RPC over
stdio (Codex app-server, Pi RPC, ACP: opencode / hermes_acp / agy_acp / acp) and one-shot stream-json
(Claude, AGY, Hermes). See ``tests/replay/transcript.py`` for the format.

Every recorded string is passed through ``concile.redaction.redact_text`` and then scrubbed of local
paths: the workspace (and its resolved form) becomes ``<workspace>``, the home directory ``<home>``
(and its path slug ``<home-slug>``), temp dirs ``<tmp>``, the machine's host name ``<host>``, every
``--scrub`` term ``<redacted>``, the provider binary ``<bin>/<name>``. Request ids Concile sends are
rewritten to ``$capture`` tokens and the provider's responses to ``$ref`` tokens, so the fixture
replays with any id counter.
ALWAYS review the output manually for secrets/paths before committing it.

Usage (run with a throwaway workspace; the adapters run in full-access mode there):

    python3 scripts/record_replay.py --provider codex --scenario simple_turn \
        --workspace /tmp/concile-rec-ws --out tests/replay/fixtures/codex/simple_turn.ndjson

Scenarios: ``simple_turn`` (default prompt), ``cancel_during_streaming`` (Stop after the first
streamed delta), ``steer`` (live steer after the first delta: codex, pi, ACP with steering),
``hermes_continuation`` (hermes_acp: keep the session open ``--linger`` seconds after the turn to
capture post-settlement updates), ``opencode_question`` (opencode: prompt that makes the agent ask
the user). Any other ``--scenario`` name records a plain turn with ``--prompt``.

Python 3.9 standard library only.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import types
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

ROOT = Path(__file__).resolve().parents[1]
for _p in (ROOT, ROOT / "tests"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from concile.redaction import redact_text  # noqa: E402
from replay.transcript import write_transcript  # noqa: E402

_REAL_SUBPROCESS = subprocess
ACP_PROVIDERS = ("opencode", "hermes_acp", "agy_acp", "acp")
PROVIDERS = ("codex", "pi", "claude", "agy", "hermes", *ACP_PROVIDERS)
PROTOCOL_BY_PROVIDER = {
    "codex": "jsonrpc-stdio", "pi": "pi-rpc", "claude": "stream-json", "agy": "stream-json",
    "hermes": "stream-json", **{p: "jsonrpc-stdio" for p in ACP_PROVIDERS},
}
SCENARIO_PROMPTS = {
    "simple_turn": "Reply with exactly one short sentence: hello from the replay recorder.",
    "cancel_during_streaming": "Count slowly from 1 to 200, one number per line.",
    "steer": "Write a numbered list of 30 ideas for naming a cat, one per line.",
    "hermes_continuation": ("Start `sleep 5 && echo indexing-done` as a background process, tell me you started it, "
                            "and report the result when it finishes."),
    "opencode_question": "Before doing anything, ask me which database (postgres or sqlite) I want, then stop.",
}
STEER_TEXT = "Stop the list now and answer with the single word: steered."
MODULE_BY_PROVIDER = {
    "codex": "concile.codex_adapter", "pi": "concile.pi_adapter", "claude": "concile.claude_adapter",
    "agy": "concile.agy_adapter", "hermes": "concile.hermes_adapter",
    **{p: "concile.acp_adapter" for p in ACP_PROVIDERS},
}


# --------------------------------------------------------------------------- scrubbing


class Scrubber:
    """`redact_text` plus replacement of local paths with transcript placeholders."""

    def __init__(
        self,
        *,
        workspace: Optional[str],
        home: Optional[str],
        binaries: Sequence[str] = (),
        extra_terms: Sequence[str] = (),
        host_names: Optional[Sequence[str]] = None,
        tmp_dirs: Optional[Sequence[str]] = None,
    ) -> None:
        pairs: List[Tuple[str, str]] = []
        for raw in binaries:
            if raw:
                pairs.append((raw, f"<bin>/{Path(raw).name}"))
                real = os.path.realpath(raw)
                if real != raw:
                    pairs.append((real, f"<bin>/{Path(raw).name}"))
        for raw, token in ((workspace, "<workspace>"), (home, "<home>")):
            if raw:
                pairs.append((os.path.realpath(raw), token))
                pairs.append((str(raw).rstrip("/") or "/", token))
        if home:
            # Tools encode paths as slugs (e.g. `/Users/x/proj` -> `-Users-x-proj`); scrub those too.
            for base in {os.path.realpath(home), str(home).rstrip("/")}:
                slug = base.replace("/", "-")
                if len(slug) > 2:
                    pairs.append((slug, "<home-slug>"))
        if tmp_dirs is None:
            tmp_dirs = [tempfile.gettempdir(), "/private/tmp", "/private/var/folders"]
        for raw in tmp_dirs:
            if raw:
                for variant in {os.path.realpath(raw), str(raw).rstrip("/")}:
                    if variant and variant != "/":
                        pairs.append((variant, "<tmp>"))
        if host_names is None:
            full = socket.gethostname()
            host_names = [full, full.split(".")[0], socket.getfqdn()]
        for name in host_names:
            # Very short names would corrupt ordinary words; real host names are longer.
            if name and len(name) >= 4 and name.lower() != "localhost":
                pairs.append((name, "<host>"))
        for term in extra_terms:
            if term and len(term) >= 4:
                pairs.append((term, "<redacted>"))
        # Longest first so nested paths (workspace under home, bin under home) win.
        seen = set()
        self._pairs = []
        for src, dst in sorted(pairs, key=lambda p: len(p[0]), reverse=True):
            if src and src != "/" and src not in seen:
                seen.add(src)
                self._pairs.append((src, dst))

    def text(self, value: str) -> str:
        out = redact_text(value)
        for src, dst in self._pairs:
            if src in out:
                out = out.replace(src, dst)
        return out

    def value(self, obj: Any) -> Any:
        if isinstance(obj, str):
            return self.text(obj)
        if isinstance(obj, list):
            return [self.value(v) for v in obj]
        if isinstance(obj, dict):
            return {self.text(str(k)): self.value(v) for k, v in obj.items()}
        return obj


# --------------------------------------------------------------------------- stream tees


class _ProcessRecording:
    """Ordered event log of one provider process."""

    def __init__(self, argv: List[str], stdin_piped: bool) -> None:
        self.argv = argv
        self.stdin_piped = stdin_piped
        self.events: List[Tuple[str, Any]] = []  # ("out", text) | ("out_eof", None) | ("in", (stream, line))
        self.returncode: Optional[int] = None
        self._lock = threading.Lock()

    def add(self, kind: str, payload: Any) -> None:
        with self._lock:
            self.events.append((kind, payload))


def _as_text(data: Any) -> str:
    if isinstance(data, (bytes, bytearray, memoryview)):
        return bytes(data).decode("utf-8", errors="replace")
    return str(data)


class TeeWriter:
    """Wraps the child's stdin; records everything the adapter writes."""

    def __init__(self, inner: Any, rec: _ProcessRecording) -> None:
        self._inner = inner
        self._rec = rec
        self._closed_recorded = False

    def write(self, data: Any) -> Any:
        n = self._inner.write(data)
        self._rec.add("out", _as_text(data))
        return n

    def close(self) -> None:
        try:
            self._inner.close()
        finally:
            if not self._closed_recorded:
                self._closed_recorded = True
                self._rec.add("out_eof", None)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


class TeeReader:
    """Wraps the child's stdout/stderr; records every line the adapter reads."""

    def __init__(self, inner: Any, rec: _ProcessRecording, stream: str) -> None:
        self._inner = inner
        self._rec = rec
        self._stream = stream
        self._partial = ""

    def _note(self, data: Any) -> None:
        text = self._partial + _as_text(data)
        lines = text.split("\n")
        self._partial = lines.pop()
        for line in lines:
            self._rec.add("in", (self._stream, line.rstrip("\r")))

    def _note_eof(self) -> None:
        if self._partial:
            self._rec.add("in", (self._stream, self._partial.rstrip("\r")))
            self._partial = ""

    def readline(self, *args: Any) -> Any:
        line = self._inner.readline(*args)
        if line:
            self._note(line)
        else:
            self._note_eof()
        return line

    def read(self, *args: Any) -> Any:
        data = self._inner.read(*args)
        if data:
            self._note(data)
        else:
            self._note_eof()
        return data

    def __iter__(self) -> "TeeReader":
        return self

    def __next__(self) -> Any:
        line = self.readline()
        if not line:
            raise StopIteration
        return line

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


class RecordingSubprocessModule(types.ModuleType):
    """Stand-in for `subprocess` inside one adapter module; `Popen` spawns and tees the real process."""

    def __init__(self, recorder: "Recorder") -> None:
        super().__init__("subprocess")
        self._recorder = recorder
        self.Popen = recorder.popen

    def __getattr__(self, name: str) -> Any:
        return getattr(_REAL_SUBPROCESS, name)


# --------------------------------------------------------------------------- recorder


class Recorder:
    def __init__(self, *, provider: str, scenario: str, workspace: Optional[str], home: Optional[str] = None,
                 binaries: Sequence[str] = (), cli_version: str = "unknown",
                 popen_impl: Optional[Callable[..., Any]] = None, scrub_terms: Sequence[str] = ()) -> None:
        self.provider = provider
        self.scenario = scenario
        self.cli_version = cli_version
        self.scrub = Scrubber(workspace=workspace, home=home if home is not None else str(Path.home()),
                              binaries=binaries, extra_terms=scrub_terms)
        self._popen_impl = popen_impl or _REAL_SUBPROCESS.Popen
        self.recordings: List[_ProcessRecording] = []
        self.processes: List[Any] = []
        self._lock = threading.Lock()

    def popen(self, args: Any, *pargs: Any, **kwargs: Any) -> Any:
        proc = self._popen_impl(args, *pargs, **kwargs)
        argv = [str(a) for a in (args if isinstance(args, (list, tuple)) else [args])]
        rec = _ProcessRecording(argv, stdin_piped=kwargs.get("stdin") == _REAL_SUBPROCESS.PIPE)
        if proc.stdin is not None:
            proc.stdin = TeeWriter(proc.stdin, rec)
        if proc.stdout is not None:
            proc.stdout = TeeReader(proc.stdout, rec, "stdout")
        if proc.stderr is not None:
            proc.stderr = TeeReader(proc.stderr, rec, "stderr")
        with self._lock:
            self.recordings.append(rec)
            self.processes.append(proc)
        return proc

    def install(self, module: types.ModuleType) -> None:
        module.subprocess = RecordingSubprocessModule(self)  # type: ignore[attr-defined]

    def wait_all(self, timeout: float = 30.0) -> None:
        for proc, rec in zip(self.processes, self.recordings):
            try:
                rec.returncode = proc.wait(timeout=timeout)
            except _REAL_SUBPROCESS.TimeoutExpired:
                proc.kill()
                rec.returncode = proc.wait(timeout=5)

    # ------------------------------------------------------------------ transcript building
    def build(self, rec: _ProcessRecording) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
        out_text = "".join(p for k, p in rec.events if k == "out")
        if not rec.stdin_piped:
            framing = "none"
        else:
            lines = [ln for ln in out_text.split("\n") if ln.strip()]
            framing = "lines" if out_text.endswith("\n") and all(_is_json(ln) for ln in lines) else "eof"
            if not out_text:
                framing = "lines"
        entries: List[Dict[str, Any]] = []
        captured: Dict[str, str] = {}
        inbound_ids: set = set()
        out_buf = ""
        eof_payload: List[str] = []
        for kind, payload in rec.events:
            if kind == "out":
                if framing == "eof":
                    eof_payload.append(payload)
                    continue
                out_buf += payload
                while "\n" in out_buf:
                    line, out_buf = out_buf.split("\n", 1)
                    if line.strip():
                        entries.append(self._outbound(line, captured, inbound_ids))
            elif kind == "out_eof":
                if framing == "eof":
                    entries.append({"type": "expect_outbound", "raw": self.scrub.text("".join(eof_payload))})
                elif out_buf.strip():
                    entries.append(self._outbound(out_buf, captured, inbound_ids))
                out_buf = ""
                entries.append({"type": "expect_outbound", "eof": True})
            else:
                stream, line = payload
                if line.strip():
                    entries.append(self._inbound(stream, line, captured, inbound_ids))
        rc = rec.returncode if rec.returncode is not None else 0
        if framing == "lines" and entries and entries[-1] == {"type": "expect_outbound", "eof": True}:
            # Warm JSON-RPC servers end when Concile closes stdin; Concile then also signals the tree,
            # so EOF and SIGTERM race. `stdin_eof` accepts either, exactly like the real process.
            entries.pop()
            entries.append({"type": "runtime_exit", "trigger": "stdin_eof", "code": max(0, int(rc))})
        elif rc < 0:
            try:
                sig_name = signal.Signals(-rc).name
            except ValueError:
                sig_name = "SIGTERM"
            entries.append({"type": "runtime_exit", "trigger": "signal", "signal": sig_name})
        else:
            entries.append({"type": "runtime_exit", "trigger": "self", "code": int(rc)})
        argv = list(rec.argv)
        if argv:
            argv[0] = f"<bin>/{Path(argv[0]).name}"
        header = {
            "provider": self.provider,
            "protocol": PROTOCOL_BY_PROVIDER.get(self.provider, "stream-json"),
            "scenario": self.scenario,
            "version": self.scrub.text(self.cli_version) or "unknown",
            "argv": [self.scrub.text(a) for a in argv],
            "stdin_framing": framing,
            "metadata": {"recorded_by": "scripts/record_replay.py",
                         "recorded_at": time.strftime("%Y-%m-%d", time.gmtime())},
        }
        return header, entries

    def _outbound(self, line: str, captured: Dict[str, str], inbound_ids: set) -> Dict[str, Any]:
        try:
            frame = json.loads(line)
        except json.JSONDecodeError:
            return {"type": "expect_outbound", "raw": self.scrub.text(line)}
        frame = self.scrub.value(frame)
        if isinstance(frame, dict):
            if "id" in frame and frame["id"] is not None:
                key = json.dumps(frame["id"], sort_keys=True)
                if key not in inbound_ids and key not in captured:
                    name = f"req_{len(captured) + 1}"
                    captured[key] = name
                    frame["id"] = {"$capture": name}
            params = frame.get("params")
            info = params.get("clientInfo") if isinstance(params, dict) else None
            if isinstance(info, dict) and "version" in info:
                info["version"] = {"$type": "string"}
        return {"type": "expect_outbound", "frame": frame}

    def _inbound(self, stream: str, line: str, captured: Dict[str, str], inbound_ids: set) -> Dict[str, Any]:
        entry: Dict[str, Any] = {"type": "emit_inbound"}
        if stream == "stderr":
            entry["stream"] = "stderr"
            entry["raw"] = self.scrub.text(line)
            return entry
        try:
            frame = json.loads(line)
        except json.JSONDecodeError:
            entry["raw"] = self.scrub.text(line)
            return entry
        frame = self.scrub.value(frame)
        if isinstance(frame, dict) and frame.get("id") is not None:
            key = json.dumps(frame["id"], sort_keys=True)
            if key in captured and "method" not in frame:
                frame["id"] = {"$ref": captured[key]}
            else:
                inbound_ids.add(key)
        entry["frame"] = frame
        return entry

    def write(self, out: Path) -> List[Path]:
        written: List[Path] = []
        for idx, rec in enumerate(self.recordings):
            header, entries = self.build(rec)
            target = out if idx == 0 else out.with_name(f"{out.stem}-{idx + 1}{out.suffix}")
            written.append(write_transcript(target, header, entries))
        return written


def _is_json(text: str) -> bool:
    try:
        json.loads(text)
        return True
    except json.JSONDecodeError:
        return False


# --------------------------------------------------------------------------- provider drivers


def _resolve_bin(provider: str, explicit: Optional[str]) -> Optional[str]:
    if explicit:
        return explicit
    name = {"opencode": "opencode", "hermes_acp": "hermes", "agy_acp": "agy", "agy": "agy",
            "hermes": "hermes", "codex": "codex", "pi": "pi", "claude": "claude"}.get(provider)
    return shutil.which(name) if name else None


def probe_version(binary: Optional[str]) -> str:
    if not binary:
        return "unknown"
    try:
        res = _REAL_SUBPROCESS.run([binary, "--version"], capture_output=True, text=True, timeout=15,
                                   stdin=_REAL_SUBPROCESS.DEVNULL)
        line = (res.stdout or res.stderr or "").strip().splitlines()
        return line[0][:120] if line else "unknown"
    except (OSError, _REAL_SUBPROCESS.TimeoutExpired):
        return "unknown"


def build_adapter(provider: str, binary: Optional[str]) -> Any:
    if provider == "codex":
        from concile.codex_adapter import CodexAdapter
        return CodexAdapter(codex_bin=binary, approval_bridge_enabled=False)
    if provider == "pi":
        from concile.pi_adapter import PiAdapter
        return PiAdapter(pi_bin=binary)
    if provider == "claude":
        from concile.claude_adapter import ClaudeCodeAdapter
        return ClaudeCodeAdapter(claude_bin=binary)
    if provider == "agy":
        from concile.agy_adapter import AgyAdapter
        return AgyAdapter(agy_bin=binary)
    if provider == "hermes":
        from concile.hermes_adapter import HermesAdapter
        return HermesAdapter(hermes_bin=binary)
    from concile.acp_adapter import AcpAdapter
    return AcpAdapter(provider, command=[binary, *_acp_args(provider)] if binary else None)


def _acp_args(provider: str) -> List[str]:
    from concile.acp_adapter import ACP_PROVIDER_PRESETS
    preset = ACP_PROVIDER_PRESETS.get(provider) or {}
    return list(preset.get("command") or [])[1:]


def run_scenario(adapter: Any, provider: str, scenario: str, *, prompt: str, workspace: str, model: Optional[str],
                 access_mode: str, timeout: int, linger: float, steer_text: str) -> Dict[str, Any]:
    """Drive one turn (plus cancel/steer/linger) through the adapter; returns a short summary."""
    run_key = f"room_record:{provider}"
    first_delta = threading.Event()
    turn_ids: Dict[str, str] = {}
    cancel_flag = threading.Event()

    def on_delta(full: str, _chunk: str) -> None:
        if full:
            first_delta.set()

    def on_turn_started(thread_id: str, turn_id: str) -> None:
        turn_ids.update(thread_id=thread_id, turn_id=turn_id)

    kwargs: Dict[str, Any] = dict(workspace_path=workspace, timeout=timeout, idle_timeout=timeout, on_delta=on_delta)
    if model:
        kwargs["model"] = model
    if provider == "codex":
        kwargs.update(room_id="room_record", seat_handle="codex", run_id="run_record", access_mode=access_mode,
                      on_turn_started=on_turn_started, cancellation_requested=cancel_flag.is_set)
    else:
        kwargs.update(run_key=run_key, access_mode=access_mode)
    box: Dict[str, Any] = {}

    def _turn() -> None:
        try:
            box["result"] = adapter.run_turn(prompt, **kwargs)
        except Exception as exc:  # noqa: BLE001 - recorded sessions may legitimately end in cancel/errors
            box["error"] = f"{type(exc).__name__}: {redact_text(str(exc))[:300]}"

    worker = threading.Thread(target=_turn, daemon=True)
    worker.start()
    if scenario in ("cancel_during_streaming", "steer"):
        if not first_delta.wait(timeout):
            raise SystemExit("no streamed delta arrived; cannot perform the scenario action")
        if scenario == "cancel_during_streaming":
            cancel_flag.set()
            cancel_key = run_key if provider != "codex" else "room_record:codex"
            box["action"] = bool(adapter.cancel(cancel_key))
        elif provider == "codex":
            box["action"] = adapter.steer_turn(room_id="room_record", text=steer_text, seat_handle="codex",
                                               run_id="run_record").get("ok")
        else:
            box["action"] = adapter.steer_turn(steer_text, run_key=run_key).get("ok")
    worker.join(timeout + 30)
    if linger > 0:
        time.sleep(linger)  # real session: wait for post-settlement provider output
    close = getattr(adapter, "close", None)
    if callable(close):
        close()
    return {"ok": "result" in box, "error": box.get("error", ""), "action": box.get("action")}


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--provider", required=True, choices=PROVIDERS)
    parser.add_argument("--scenario", required=True)
    parser.add_argument("--workspace", required=True, help="throwaway workspace directory (created if missing)")
    parser.add_argument("--out", required=True, help="output .ndjson path (extra processes get -2, -3 suffixes)")
    parser.add_argument("--prompt", default=None, help="prompt text (defaults per scenario)")
    parser.add_argument("--bin", default=None, help="provider binary (default: PATH lookup)")
    parser.add_argument("--model", default=None)
    parser.add_argument("--access-mode", default="full-access")
    parser.add_argument("--timeout", type=int, default=300)
    parser.add_argument("--linger", type=float, default=None,
                        help="seconds to keep the session open after the turn (default 20 for hermes_continuation)")
    parser.add_argument("--steer-text", default=STEER_TEXT)
    parser.add_argument("--scrub", action="append", default=[], metavar="TERM",
                        help="extra literal to replace with <redacted> (e.g. internal host or provider names); "
                             "repeatable. Host name, temp dirs and home-path slugs are scrubbed automatically")
    args = parser.parse_args(argv)

    workspace = Path(args.workspace).expanduser()
    workspace.mkdir(parents=True, exist_ok=True)
    workspace_str = str(workspace.resolve())
    binary = _resolve_bin(args.provider, args.bin)
    if not binary:
        print(f"provider binary for {args.provider!r} not found", file=sys.stderr)
        return 2
    prompt = args.prompt or SCENARIO_PROMPTS.get(args.scenario) or SCENARIO_PROMPTS["simple_turn"]
    linger = args.linger if args.linger is not None else (20.0 if args.scenario == "hermes_continuation" else 0.0)

    import importlib

    module = importlib.import_module(MODULE_BY_PROVIDER[args.provider])
    recorder = Recorder(provider=args.provider, scenario=args.scenario, workspace=workspace_str,
                        binaries=[binary], cli_version=probe_version(binary), scrub_terms=args.scrub)
    recorder.install(module)
    adapter = build_adapter(args.provider, binary)
    summary = run_scenario(adapter, args.provider, args.scenario, prompt=prompt, workspace=workspace_str,
                           model=args.model, access_mode=args.access_mode, timeout=args.timeout,
                           linger=linger, steer_text=args.steer_text)
    recorder.wait_all()
    written = recorder.write(Path(args.out))
    print(json.dumps({"summary": summary, "written": [str(p) for p in written]}, ensure_ascii=False))
    print("Review the transcript(s) for secrets and local paths before committing.", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
