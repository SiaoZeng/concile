"""Deterministic provider replay harness for Concile adapter tests.

The harness replays NDJSON transcripts (format described in `transcript.py`) through the REAL
adapter classes by replacing the `subprocess` module reference inside one adapter module with a
proxy whose `Popen` is a transcript-driven fake process (`fake_popen.py`). Interleavings across
threads are sequenced with `threading.Event` gates (`gates.py`) instead of sleeps.

Modules:
- `transcript`  NDJSON format, loader, validator, matcher, writer.
- `fake_popen`  Popen-compatible fake process, process factory, `install()` patch helper.
- `gates`       Event-based gates/checkpoints keyed by transcript entry labels.
- `harness`        Stub provider binaries, callback recorder, environment isolation.
- `fake_provider`  Gate-driven fake adapter for `send_message` characterization tests.
- `normalize`      Normalization of persisted events/runs and golden comparison (`golden/`).

Fixtures live in `fixtures/<provider>/<scenario>.ndjson`; real recordings are produced with
`scripts/record_replay.py`.
"""
