"""Read-only compaction metrics on synthetic event logs."""
import json
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest

from scripts.compaction_report import report


def _events(path, rows):
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("CREATE TABLE events (kind TEXT, created_at REAL, metadata_json TEXT, content TEXT)")
        conn.executemany("INSERT INTO events VALUES (?, ?, ?, 'private-content')",
                         [(kind, ts, json.dumps(meta)) for kind, ts, meta in rows])
        conn.commit()


def test_auto_compaction_timing_and_count_by_strategy(tmp_path):
    path = tmp_path / "metrics?#.db"
    meta = {"auto_compact": True, "provider": "codex", "compact_strategy": "hybrid"}
    _events(path, [
        ("system_note", 1, dict(meta, duration_ms=132979)),
        ("system_note", 2, dict(meta, duration_ms=117438)),
        ("system_note", 3, dict(meta, duration_ms=120000, auto_compact=False)),
        ("system_note", 4, dict(meta, duration_ms=0, compact_strategy="concile_managed")),
        ("system_note", 0, dict(meta, duration_ms=90)),
        ("system_note", 172801, dict(meta, duration_ms=900)),
        ("proposal", 4, meta), ("system_note", 4, {"native_compaction": True}),
    ])
    original = path.read_bytes()
    result = report(path, days=2, now=172801)
    assert result["days"] == 2
    managed, hybrid = result["groups"]
    assert managed["strategy"] == "concile_managed" and managed["p50_ms"] == 0
    assert hybrid == {
        "provider": "codex", "strategy": "hybrid", "attempts": 3, "confirmed": 2,
        "unconfirmed": 1, "attempts_per_day": 1.5, "timed": 3, "p50_ms": 120000, "p95_ms": 132979,
    }
    assert path.read_bytes() == original


def test_legacy_and_untrusted_metadata_never_leak_to_cli(tmp_path):
    path = tmp_path / "events.sqlite"
    _events(path, [
        ("system_note", 1, {"auto_compact": False, "error": "private-error"}),
        ("system_note", 2, {"auto_compact": True, "duration_ms": -1, "provider": "private-provider",
                            "compact_strategy": "private-strategy", "seat_handle": "private-handle"}),
        ("system_note", 3, {"auto_compact": True, "duration_ms": True, "provider": [], "compact_strategy": {}}),
        ("system_note", 4, {"auto_compact": "false"}),
        ("system_note", 5, []),
    ])
    cli = Path(__file__).resolve().parents[1] / "scripts" / "compaction_report.py"
    proc = subprocess.run([sys.executable, str(cli), str(path)], cwd=tmp_path,
                          capture_output=True, text=True, check=True)
    assert "private" not in proc.stdout and not proc.stderr
    assert json.loads(proc.stdout) == {"days": None, "groups": [{
        "provider": "unknown", "strategy": "unknown", "attempts": 3, "confirmed": 2,
        "unconfirmed": 1, "attempts_per_day": None, "timed": 0, "p50_ms": None, "p95_ms": None,
    }]}


def test_missing_database_is_never_created(tmp_path):
    path = tmp_path / "missing.db"

    with pytest.raises(sqlite3.OperationalError):
        report(path)
    assert not path.exists()


def test_live_wal_snapshot_excludes_uncommitted_attempts(tmp_path):
    path = tmp_path / "worker.db"
    _events(path, [])
    with closing(sqlite3.connect(path)) as writer:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("INSERT INTO events VALUES ('system_note', 1, ?, '')",
                       (json.dumps({"auto_compact": True}),))
        assert report(path)["groups"] == []
        writer.commit()
        assert report(path)["groups"][0]["confirmed"] == 1
