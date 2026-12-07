"""NDJSON replay transcript format (version 1), loader, validator, matcher, and writer.

One JSON object per line. The first record is the header, every later record is an entry that the
fake process (`fake_popen.FakePopen`) executes strictly in order:

``transcript_start`` (header, exactly once, first line)
    ``format`` (int, = 1), ``provider`` (str), ``protocol`` (``jsonrpc-stdio`` | ``pi-rpc`` |
    ``stream-json``), ``scenario`` (str), ``version`` (CLI version string or ``hand-authored``).
    Optional: ``argv`` (recorded launch argv, redacted; informational), ``stdin_framing``
    (``lines`` = one outbound frame per stdin line [default]; ``eof`` = the whole stdin content up to
    EOF is ONE raw frame, e.g. a prompt written with ``stdin.write(prompt); stdin.close()``;
    ``none`` = stdin is not a pipe), ``ignore_outbound`` (list of frame patterns, matched in
    ``subset`` mode, that are consumed silently wherever they appear unless the frame matches the
    ``expect_outbound`` entry the process is waiting for: tolerated redundant frames such as a
    re-sent interrupt), ``metadata`` (free-form dict), ``note``, ``summary`` (outcome
    of the scenario driver in ``scripts/record_replay.py``: an object with exactly ``ok`` (bool),
    ``error`` (str) and ``action`` (bool or null); replaying the fixture through the same driver
    must reproduce it).

``expect_outbound``
    The adapter must write this to the process' stdin next. Exactly one of ``frame`` (JSON pattern,
    compared to the parsed stdin line), ``raw`` (string pattern for a non-JSON line or an ``eof``
    framed payload), or ``eof: true`` (the adapter closes stdin). ``match`` is ``exact`` (default:
    object key sets must be equal) or ``subset`` (keys absent from the pattern are ignored at every
    depth). Optional ``label``.

``emit_inbound``
    The fake process writes ``frame`` (serialized as one JSON line) or ``raw`` (verbatim text plus a
    newline) to ``stream`` (``stdout`` [default] | ``stderr``). Optional ``label``; when the test
    registered a gate with that label, emission blocks until the test releases it.

``expect_signal``
    The adapter must signal the process (``terminate`` / ``kill`` / ``send_signal``) next; the
    process survives it and the transcript continues (e.g. a one-shot CLI that prints its final
    result after SIGTERM and exits by itself). Optional ``signal`` (e.g. ``"SIGTERM"``) restricts
    which signal is accepted. Outbound stdin data arriving first is a mismatch unless
    ``ignore_outbound`` covers it.

``runtime_exit`` (exactly once, last entry)
    ``trigger``: ``self`` [default] (exit immediately), ``stdin_eof`` (exit when the adapter closes
    stdin OR signals the process), ``signal`` (exit only when the adapter signals the process; stdin
    EOF is ignored). ``code`` (int, default 0) is the exit status for ``self``/``stdin_eof``;
    ``signal`` (e.g. ``"SIGTERM"``) makes a ``self`` exit look like death-by-signal, and for
    ``trigger: signal`` restricts which signal is accepted. A signal always yields
    ``returncode == -signum`` like `subprocess.Popen`. With ``trigger: signal``, the
    ``emit_inbound`` entries directly before it were read by Concile before it sent that signal (the
    recorder writes ``expect_signal`` otherwise): an earlier signal is applied only after they were
    emitted, like output that was already in the pipe.

Every record may carry ``note`` (human-readable comment; ignored by the driver).

Pattern tokens (a JSON object whose single key starts with ``$``) inside ``frame``/``raw`` patterns:
``{"$any": true}`` any value; ``{"$capture": "name"}`` any value, remembered as ``name``;
``{"$ref": "name"}`` equals a previously captured value (in ``emit_inbound`` frames it is
substituted instead); ``{"$contains": "text"}`` string containing text; ``{"$regex": "re"}``
``re.search`` on a string; ``{"$type": "string|integer|number|boolean|object|array|null"}``.
Placeholders such as ``<workspace>`` or ``<home>`` inside any string are substituted with the values
the test passes to the process factory, which keeps recorded fixtures free of local paths.

Python 3.9 standard library only.
"""

from __future__ import annotations

import copy
import json
import re
import signal
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple, Union

FORMAT_VERSION = 1
FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"
RECORDED_DIR = Path(__file__).resolve().parent / "recorded"
# Real recordings that do NOT replay against the current adapters (recorded on a later adapter
# state); kept for re-enabling/re-recording, leak-audited but not replayed. See
# `tests/test_concile_replay_recorded.py::PENDING_RECORDINGS` for the reason per recording.
RECORDED_PENDING_DIR = Path(__file__).resolve().parent / "recorded_pending"

PROTOCOLS = ("jsonrpc-stdio", "pi-rpc", "stream-json")
STDIN_FRAMINGS = ("lines", "eof", "none")
EXIT_TRIGGERS = ("self", "stdin_eof", "signal")
MATCH_MODES = ("exact", "subset")
STREAMS = ("stdout", "stderr")

_ALLOWED_KEYS: Dict[str, frozenset] = {
    "transcript_start": frozenset({
        "type", "format", "provider", "protocol", "scenario", "version", "argv", "stdin_framing",
        "ignore_outbound", "metadata", "note", "summary",
    }),
    "expect_outbound": frozenset({"type", "label", "frame", "raw", "eof", "match", "note"}),
    "emit_inbound": frozenset({"type", "label", "frame", "raw", "stream", "note"}),
    "expect_signal": frozenset({"type", "label", "signal", "note"}),
    "runtime_exit": frozenset({"type", "label", "trigger", "code", "signal", "note"}),
}
SUMMARY_KEYS = frozenset({"ok", "error", "action"})
_PATTERN_TOKENS = ("$any", "$capture", "$ref", "$contains", "$regex", "$type")
_TYPE_CHECKS = {
    "string": lambda v: isinstance(v, str),
    "integer": lambda v: isinstance(v, int) and not isinstance(v, bool),
    "number": lambda v: isinstance(v, (int, float)) and not isinstance(v, bool),
    "boolean": lambda v: isinstance(v, bool),
    "object": lambda v: isinstance(v, dict),
    "array": lambda v: isinstance(v, list),
    "null": lambda v: v is None,
}


class TranscriptError(ValueError):
    """Raised for malformed transcripts; the message names the source and line."""


@dataclass
class Transcript:
    header: Dict[str, Any]
    entries: List[Dict[str, Any]]
    source: str = "<memory>"

    @property
    def provider(self) -> str:
        return str(self.header["provider"])

    @property
    def protocol(self) -> str:
        return str(self.header["protocol"])

    @property
    def scenario(self) -> str:
        return str(self.header["scenario"])

    @property
    def stdin_framing(self) -> str:
        return str(self.header.get("stdin_framing") or "lines")

    @property
    def summary(self) -> Optional[Dict[str, Any]]:
        value = self.header.get("summary")
        return dict(value) if isinstance(value, dict) else None

    @property
    def ignore_outbound(self) -> List[Any]:
        return list(self.header.get("ignore_outbound") or [])

    def labels(self) -> List[str]:
        return [str(e["label"]) for e in self.entries if e.get("label")]

    def describe(self, index: int) -> str:
        entry = self.entries[index]
        label = f" label={entry['label']!r}" if entry.get("label") else ""
        return f"{self.source} entry #{index + 1} ({entry['type']}{label})"


# --------------------------------------------------------------------------- token helpers


def _token_of(value: Any) -> Optional[str]:
    if isinstance(value, dict) and len(value) == 1:
        key = next(iter(value))
        if isinstance(key, str) and key.startswith("$"):
            return key
    return None


def _validate_pattern(value: Any, where: str, *, emit: bool, path: str = "$") -> None:
    if isinstance(value, dict):
        dollar_keys = [k for k in value if isinstance(k, str) and k.startswith("$")]
        if dollar_keys:
            if len(value) != 1:
                raise TranscriptError(f"{where}: token object at {path} must have exactly one key, got {sorted(value)}")
            tok = dollar_keys[0]
            arg = value[tok]
            if tok not in _PATTERN_TOKENS:
                raise TranscriptError(f"{where}: unknown pattern token {tok!r} at {path}")
            if emit and tok != "$ref":
                raise TranscriptError(f"{where}: only $ref is allowed in emit_inbound frames ({tok!r} at {path})")
            if tok == "$any" and arg is not True:
                raise TranscriptError(f"{where}: $any must be true at {path}")
            if tok in ("$capture", "$ref", "$contains", "$regex") and (not isinstance(arg, str) or not arg):
                raise TranscriptError(f"{where}: {tok} needs a non-empty string at {path}")
            if tok == "$regex":
                try:
                    re.compile(arg)
                except re.error as exc:
                    raise TranscriptError(f"{where}: invalid $regex at {path}: {exc}") from exc
            if tok == "$type" and arg not in _TYPE_CHECKS:
                raise TranscriptError(f"{where}: $type must be one of {sorted(_TYPE_CHECKS)} at {path}")
            return
        for key, sub in value.items():
            _validate_pattern(sub, where, emit=emit, path=f"{path}.{key}")
    elif isinstance(value, list):
        for idx, sub in enumerate(value):
            _validate_pattern(sub, where, emit=emit, path=f"{path}[{idx}]")


def _collect_tokens(value: Any, token: str) -> List[str]:
    out: List[str] = []
    if _token_of(value) == token:
        out.append(str(value[token]))
    elif isinstance(value, dict):
        for sub in value.values():
            out.extend(_collect_tokens(sub, token))
    elif isinstance(value, list):
        for sub in value:
            out.extend(_collect_tokens(sub, token))
    return out


def _signal_number(name: str) -> int:
    try:
        return int(signal.Signals[name])
    except KeyError as exc:
        raise TranscriptError(f"unknown signal name {name!r}") from exc


def signal_number(name: str) -> int:
    """Return the numeric value of a signal name such as ``SIGTERM``."""
    return _signal_number(name)


# --------------------------------------------------------------------------- validation


def _validate_header(rec: Dict[str, Any], where: str) -> None:
    for key in ("format", "provider", "protocol", "scenario", "version"):
        if key not in rec:
            raise TranscriptError(f"{where}: transcript_start is missing {key!r}")
    if rec["format"] != FORMAT_VERSION:
        raise TranscriptError(f"{where}: unsupported format {rec['format']!r}; expected {FORMAT_VERSION}")
    for key in ("provider", "scenario", "version"):
        if not isinstance(rec[key], str) or not rec[key].strip():
            raise TranscriptError(f"{where}: {key!r} must be a non-empty string")
    if rec["protocol"] not in PROTOCOLS:
        raise TranscriptError(f"{where}: protocol must be one of {PROTOCOLS}, got {rec['protocol']!r}")
    if "argv" in rec and (not isinstance(rec["argv"], list) or not all(isinstance(a, str) for a in rec["argv"])):
        raise TranscriptError(f"{where}: argv must be a list of strings")
    if rec.get("stdin_framing", "lines") not in STDIN_FRAMINGS:
        raise TranscriptError(f"{where}: stdin_framing must be one of {STDIN_FRAMINGS}")
    if "metadata" in rec and not isinstance(rec["metadata"], dict):
        raise TranscriptError(f"{where}: metadata must be an object")
    if "summary" in rec:
        _validate_summary(rec["summary"], where)
    ignore = rec.get("ignore_outbound", [])
    if not isinstance(ignore, list):
        raise TranscriptError(f"{where}: ignore_outbound must be a list of frame patterns")
    for idx, pat in enumerate(ignore):
        _validate_pattern(pat, f"{where} ignore_outbound[{idx}]", emit=False)
        if _collect_tokens(pat, "$capture") or _collect_tokens(pat, "$ref"):
            raise TranscriptError(f"{where}: ignore_outbound patterns cannot use $capture/$ref")


def _validate_summary(summary: Any, where: str) -> None:
    if not isinstance(summary, dict) or set(summary) != SUMMARY_KEYS:
        got = sorted(summary) if isinstance(summary, dict) else type(summary).__name__
        raise TranscriptError(f"{where}: summary must be an object with exactly {sorted(SUMMARY_KEYS)}, got {got}")
    if not isinstance(summary["ok"], bool):
        raise TranscriptError(f"{where}: summary.ok must be a boolean")
    if not isinstance(summary["error"], str):
        raise TranscriptError(f"{where}: summary.error must be a string")
    if summary["action"] is not None and not isinstance(summary["action"], bool):
        raise TranscriptError(f"{where}: summary.action must be a boolean or null")


def _validate_signal_name(rec: Dict[str, Any], where: str) -> None:
    if not isinstance(rec["signal"], str):
        raise TranscriptError(f"{where}: signal must be a name such as 'SIGTERM'")
    try:
        _signal_number(rec["signal"])
    except TranscriptError as exc:
        raise TranscriptError(f"{where}: {exc}") from exc


def _validate_entry(rec: Dict[str, Any], where: str, framing: str) -> None:
    rtype = rec["type"]
    if "label" in rec and (not isinstance(rec["label"], str) or not rec["label"].strip()):
        raise TranscriptError(f"{where}: label must be a non-empty string")
    if rtype == "expect_outbound":
        present = [k for k in ("frame", "raw", "eof") if k in rec]
        if len(present) != 1:
            raise TranscriptError(f"{where}: expect_outbound needs exactly one of frame/raw/eof, got {present}")
        if framing == "none":
            raise TranscriptError(f"{where}: expect_outbound is impossible with stdin_framing 'none'")
        if "eof" in rec and rec["eof"] is not True:
            raise TranscriptError(f"{where}: eof must be true")
        if "frame" in rec:
            if framing == "eof":
                raise TranscriptError(f"{where}: stdin_framing 'eof' only produces raw frames")
            _validate_pattern(rec["frame"], where, emit=False)
        if "raw" in rec:
            if not isinstance(rec["raw"], str) and _token_of(rec["raw"]) is None:
                raise TranscriptError(f"{where}: raw must be a string or a pattern token")
            _validate_pattern(rec["raw"], where, emit=False)
        if rec.get("match", "exact") not in MATCH_MODES:
            raise TranscriptError(f"{where}: match must be one of {MATCH_MODES}")
    elif rtype == "emit_inbound":
        present = [k for k in ("frame", "raw") if k in rec]
        if len(present) != 1:
            raise TranscriptError(f"{where}: emit_inbound needs exactly one of frame/raw, got {present}")
        if "raw" in rec and not isinstance(rec["raw"], str):
            raise TranscriptError(f"{where}: raw must be a string")
        if "frame" in rec:
            _validate_pattern(rec["frame"], where, emit=True)
        if rec.get("stream", "stdout") not in STREAMS:
            raise TranscriptError(f"{where}: stream must be one of {STREAMS}")
    elif rtype == "expect_signal":
        if "signal" in rec:
            _validate_signal_name(rec, where)
    elif rtype == "runtime_exit":
        if rec.get("trigger", "self") not in EXIT_TRIGGERS:
            raise TranscriptError(f"{where}: trigger must be one of {EXIT_TRIGGERS}")
        code = rec.get("code", 0)
        if not isinstance(code, int) or isinstance(code, bool):
            raise TranscriptError(f"{where}: code must be an integer")
        if "signal" in rec:
            _validate_signal_name(rec, where)
            if rec.get("trigger", "self") == "stdin_eof":
                raise TranscriptError(f"{where}: signal cannot be combined with trigger 'stdin_eof'")


def parse_transcript(text: str, source: str = "<memory>") -> Transcript:
    """Parse and validate NDJSON transcript text; raises `TranscriptError` with source:line context."""
    header: Optional[Dict[str, Any]] = None
    entries: List[Dict[str, Any]] = []
    entry_lines: List[int] = []
    for lineno, raw_line in enumerate(text.splitlines(), 1):
        line = raw_line.strip()
        if not line:
            continue
        where = f"{source}:{lineno}"
        try:
            rec = json.loads(line)
        except json.JSONDecodeError as exc:
            raise TranscriptError(f"{where}: invalid JSON ({exc.msg} at column {exc.colno})") from exc
        if not isinstance(rec, dict):
            raise TranscriptError(f"{where}: record must be a JSON object")
        rtype = rec.get("type")
        if rtype not in _ALLOWED_KEYS:
            raise TranscriptError(f"{where}: unknown record type {rtype!r}; expected one of {sorted(_ALLOWED_KEYS)}")
        unknown = sorted(set(rec) - _ALLOWED_KEYS[rtype])
        if unknown:
            raise TranscriptError(f"{where}: unknown keys for {rtype}: {unknown}")
        if rtype == "transcript_start":
            if header is not None or entries:
                raise TranscriptError(f"{where}: transcript_start is only valid as the first record")
            _validate_header(rec, where)
            header = rec
            continue
        if header is None:
            raise TranscriptError(f"{where}: the first record must be transcript_start")
        if entries and entries[-1]["type"] == "runtime_exit":
            raise TranscriptError(f"{where}: no record may follow runtime_exit")
        _validate_entry(rec, where, str(header.get("stdin_framing") or "lines"))
        entries.append(rec)
        entry_lines.append(lineno)
    if header is None:
        raise TranscriptError(f"{source}: empty transcript (missing transcript_start)")
    if not entries or entries[-1]["type"] != "runtime_exit":
        raise TranscriptError(f"{source}: the last record must be runtime_exit")

    seen_labels: Dict[str, int] = {}
    captured: List[str] = []
    for rec, lineno in zip(entries, entry_lines):
        where = f"{source}:{lineno}"
        label = rec.get("label")
        if label:
            if label in seen_labels:
                raise TranscriptError(f"{where}: duplicate label {label!r} (first used on line {seen_labels[label]})")
            seen_labels[label] = lineno
        pattern = rec.get("frame", rec.get("raw"))
        for ref in _collect_tokens(pattern, "$ref"):
            if ref not in captured:
                raise TranscriptError(f"{where}: $ref {ref!r} used before any $capture of that name")
        if rec["type"] == "expect_outbound":
            for cap in _collect_tokens(pattern, "$capture"):
                if cap in captured:
                    raise TranscriptError(f"{where}: $capture {cap!r} is captured twice")
                captured.append(cap)
    return Transcript(header=dict(header), entries=entries, source=source)


def load_transcript(path: Union[str, Path]) -> Transcript:
    p = Path(path)
    try:
        text = p.read_text(encoding="utf-8")
    except OSError as exc:
        raise TranscriptError(f"{p}: cannot read transcript: {exc}") from exc
    return parse_transcript(text, source=str(p))


def load_fixture(provider: str, scenario: str) -> Transcript:
    """Load `tests/replay/fixtures/<provider>/<scenario>.ndjson`."""
    return load_transcript(FIXTURES_DIR / provider / f"{scenario}.ndjson")


def list_fixtures() -> List[Path]:
    return sorted(FIXTURES_DIR.glob("*/*.ndjson"))


_COMPANION_RE = re.compile(r"-\d+$")


def list_recorded(root: Path = RECORDED_DIR) -> List[Path]:
    """Primary real recordings `<root>/<provider>/<scenario>.ndjson` (``-2``/``-3`` companions excluded)."""
    return sorted(p for p in root.glob("*/*.ndjson") if not _COMPANION_RE.search(p.stem))


def load_recorded_group(primary: Union[str, Path]) -> List[Transcript]:
    """Load a recording plus its companions (``<scenario>-2.ndjson``, ...) in spawn order."""
    path = Path(primary)
    group = [load_transcript(path)]
    idx = 2
    while True:
        companion = path.with_name(f"{path.stem}-{idx}{path.suffix}")
        if not companion.is_file():
            return group
        group.append(load_transcript(companion))
        idx += 1


# --------------------------------------------------------------------------- writer


def dump_transcript(header: Mapping[str, Any], entries: Sequence[Mapping[str, Any]]) -> str:
    """Serialize a transcript to NDJSON text; validates the result so writers never emit bad files."""
    head = {"type": "transcript_start", "format": FORMAT_VERSION, **{k: v for k, v in header.items() if k != "type"}}
    lines = [json.dumps(head, ensure_ascii=False)]
    lines.extend(json.dumps(dict(e), ensure_ascii=False) for e in entries)
    text = "\n".join(lines) + "\n"
    parse_transcript(text, source="<dump>")
    return text


def write_transcript(path: Union[str, Path], header: Mapping[str, Any], entries: Sequence[Mapping[str, Any]]) -> Path:
    p = Path(path)
    text = dump_transcript(header, entries)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")
    return p


# --------------------------------------------------------------------------- materialize & match


def substitute_placeholders(text: str, placeholders: Optional[Mapping[str, str]]) -> str:
    if not placeholders:
        return text
    out = text
    for key, val in placeholders.items():
        if key in out:
            out = out.replace(key, val)
    return out


def materialize(value: Any, *, placeholders: Optional[Mapping[str, str]] = None,
                captures: Optional[Mapping[str, Any]] = None) -> Any:
    """Return a deep copy of an emit frame with `$ref` tokens and placeholders substituted."""
    tok = _token_of(value)
    if tok == "$ref":
        name = str(value["$ref"])
        if captures is None or name not in captures:
            raise TranscriptError(f"$ref {name!r} has no captured value")
        return copy.deepcopy(captures[name])
    if isinstance(value, dict):
        return {k: materialize(v, placeholders=placeholders, captures=captures) for k, v in value.items()}
    if isinstance(value, list):
        return [materialize(v, placeholders=placeholders, captures=captures) for v in value]
    if isinstance(value, str):
        return substitute_placeholders(value, placeholders)
    return value


def _short(value: Any, limit: int = 160) -> str:
    try:
        text = json.dumps(value, ensure_ascii=False, sort_keys=True)
    except (TypeError, ValueError):
        text = repr(value)
    return text if len(text) <= limit else text[: limit - 3] + "..."


def _scalar_equal(expected: Any, actual: Any) -> bool:
    if isinstance(expected, bool) or isinstance(actual, bool):
        return type(expected) is type(actual) and expected == actual
    if isinstance(expected, (int, float)) and isinstance(actual, (int, float)):
        return expected == actual
    return type(expected) is type(actual) and expected == actual


def _match(expected: Any, actual: Any, path: str, mode: str, placeholders: Optional[Mapping[str, str]],
           captures: Mapping[str, Any], new_caps: Dict[str, Any]) -> Optional[str]:
    tok = _token_of(expected)
    if tok is not None:
        arg = expected[tok]
        if tok == "$any":
            return None
        if tok == "$capture":
            new_caps[str(arg)] = copy.deepcopy(actual)
            return None
        if tok == "$ref":
            name = str(arg)
            ref_val = new_caps[name] if name in new_caps else captures.get(name, _MISSING)
            if ref_val is _MISSING:
                return f"{path}: $ref {name!r} has no captured value"
            if ref_val == actual:
                return None
            return f"{path}: expected captured {name}={_short(ref_val)}, got {_short(actual)}"
        if tok == "$contains":
            needle = substitute_placeholders(str(arg), placeholders)
            if not isinstance(actual, str):
                return f"{path}: expected a string containing {needle!r}, got {_short(actual)}"
            return None if needle in actual else f"{path}: {_short(actual)} does not contain {needle!r}"
        if tok == "$regex":
            pattern = str(arg)
            for key, val in (placeholders or {}).items():
                pattern = pattern.replace(key, re.escape(val))
            if not isinstance(actual, str):
                return f"{path}: expected a string matching /{pattern}/, got {_short(actual)}"
            return None if re.search(pattern, actual) else f"{path}: {_short(actual)} does not match /{pattern}/"
        if tok == "$type":
            return None if _TYPE_CHECKS[str(arg)](actual) else f"{path}: expected type {arg}, got {_short(actual)}"
    if isinstance(expected, dict):
        if not isinstance(actual, dict):
            return f"{path}: expected an object, got {_short(actual)}"
        missing = [k for k in expected if k not in actual]
        if missing:
            return f"{path}: missing keys {missing} in {_short(actual)}"
        if mode == "exact":
            extra = sorted(k for k in actual if k not in expected)
            if extra:
                return f"{path}: unexpected keys {extra} (use match=subset or extend the pattern)"
        for key, sub in expected.items():
            err = _match(sub, actual[key], f"{path}.{key}", mode, placeholders, captures, new_caps)
            if err:
                return err
        return None
    if isinstance(expected, list):
        if not isinstance(actual, list):
            return f"{path}: expected an array, got {_short(actual)}"
        if len(expected) != len(actual):
            return f"{path}: expected {len(expected)} items, got {len(actual)}: {_short(actual)}"
        for idx, (sub_e, sub_a) in enumerate(zip(expected, actual)):
            err = _match(sub_e, sub_a, f"{path}[{idx}]", mode, placeholders, captures, new_caps)
            if err:
                return err
        return None
    if isinstance(expected, str):
        expected = substitute_placeholders(expected, placeholders)
    if not _scalar_equal(expected, actual):
        return f"{path}: expected {_short(expected)}, got {_short(actual)}"
    return None


class _Missing:
    pass


_MISSING = _Missing()


def match_frame(expected: Any, actual: Any, *, mode: str = "exact",
                placeholders: Optional[Mapping[str, str]] = None,
                captures: Optional[Mapping[str, Any]] = None) -> Tuple[Optional[str], Dict[str, Any]]:
    """Match `actual` against the pattern `expected`.

    Returns ``(None, new_captures)`` on success or ``(reason, {})`` on mismatch.
    """
    new_caps: Dict[str, Any] = {}
    err = _match(expected, actual, "$", mode, placeholders, captures or {}, new_caps)
    return (err, {}) if err else (None, new_caps)
