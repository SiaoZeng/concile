"""Manual database maintenance (plan task 2D): verified online backups, integrity/optimize/VACUUM, CLI."""

from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import threading
import time
from contextlib import closing
from pathlib import Path
from typing import Dict, Tuple

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
import concile_server
from concile import db_maintenance
from concile.db_maintenance import BackupVerificationError, MaintenanceRefusedError, backup, maintenance
from concile.db_schema import DatabaseNewerError, latest_schema_version, schema_signature
from concile.event_log import EventLog
from concile.i18n import t
from concile.migrations_007_search import SEARCH_TRIGGERS, fts5_supported
from concile.orchestrator import ConcileOrchestrator
from concile.redaction import redact_nested, redact_text
from concile.search import search_events
from concile.worker import WorkerServer, acquire_owner_lock

BACKUP_NAME = re.compile(r"^concile-\d{8}T\d{6}Z-v\d+(-\d+)?\.db$")


def _make_db(data_dir: Path, *, runs: int = 3, legacy: bool = False) -> Path:
    """A real Concile database (migrated schema) with a room and some runs.

    ``legacy=True`` converts it to `auto_vacuum=NONE`, the state of databases created before new
    databases started with `INCREMENTAL` (i.e. existing user databases).
    """
    data_dir.mkdir(parents=True, exist_ok=True)
    db = data_dir / "concile.db"
    with closing(EventLog(db)) as log:
        room_id = log.ensure_room(workspace_path=str(data_dir))["room_id"]
        for i in range(runs):
            log.create_run(room_id=room_id, round_id="", mode="chat", prompt_preview=f"fixture {i}", seat_configs=[])
    if legacy:
        with closing(sqlite3.connect(db, isolation_level=None)) as conn:
            conn.execute("PRAGMA auto_vacuum = NONE")
            conn.execute("VACUUM")
            assert conn.execute("PRAGMA auto_vacuum").fetchone()[0] == 0
    return db


def _rows(db_path: Path) -> dict:
    """Every row of every Concile table (SQLite's own `sqlite_stat*` tables excluded), canonically ordered."""
    out = {}
    with closing(sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        for (table,) in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table' "
                                     "AND name NOT LIKE 'sqlite_stat%'").fetchall():
            rows = [dict(r) for r in conn.execute(f'SELECT * FROM "{table}"')]
            out[table] = sorted(rows, key=lambda r: json.dumps(r, sort_keys=True, default=repr))
    return out


def _signature(db_path: Path) -> dict:
    with closing(sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True)) as conn:
        return schema_signature(conn)


def _mode(path: Path) -> int:
    return stat.S_IMODE(os.stat(path).st_mode)


def _add_free_pages(db: Path) -> None:
    """Grow the file with filler rows and drop them again, leaving free pages behind."""
    with closing(sqlite3.connect(db, isolation_level=None)) as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS test_filler (blob BLOB)")
        conn.executemany("INSERT INTO test_filler VALUES (?)", [(os.urandom(3000),) for _ in range(200)])
        conn.execute("DROP TABLE test_filler")
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        assert conn.execute("PRAGMA freelist_count").fetchone()[0] > 100


def _run_cli(*args: str) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items() if not k.startswith("CONCILE_")}
    return subprocess.run([sys.executable, str(REPO / "concile_server.py"), *args], capture_output=True, text=True,
                          timeout=120, env=env, cwd=str(REPO))


# --------------------------------------------------------------------------- backup


def test_backup_has_identical_schema_and_rows_private_modes_and_single_file(tmp_path):
    data_dir = tmp_path / "data"
    db = _make_db(data_dir)
    path = backup(data_dir)
    assert path.parent == (data_dir / "backups").resolve() and BACKUP_NAME.match(path.name)
    assert f"-v{latest_schema_version()}" in path.name
    assert _mode(path.parent) == 0o700 and _mode(path) == 0o600
    # A self-contained file: rollback journal mode in the header, no -wal/-shm next to it.
    assert path.read_bytes()[18] == 1
    assert sorted(p.name for p in path.parent.iterdir()) == [path.name]
    assert _signature(path) == _signature(db)
    rows = _rows(path)
    assert rows == _rows(db) and len(rows["runs"]) == 3
    with closing(sqlite3.connect(path)) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == latest_schema_version()
        assert conn.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
    # Backups accumulate; a second one never replaces or removes the first.
    second = backup(data_dir)
    assert second != path and path.exists() and len(list(path.parent.iterdir())) == 2


def test_backup_is_consistent_while_another_connection_writes(tmp_path):
    data_dir = tmp_path / "data"
    db = _make_db(data_dir)
    with closing(sqlite3.connect(db, isolation_level=None)) as conn:
        conn.execute("CREATE TABLE test_ticks (n INTEGER, pad BLOB)")
        conn.executemany("INSERT INTO test_ticks VALUES (?, ?)", [(i, os.urandom(2000)) for i in range(3000)])
    stop, errors, written = threading.Event(), [], []

    def writer():
        try:
            with closing(sqlite3.connect(db, timeout=15, isolation_level=None)) as conn:
                n = 10_000
                while not stop.is_set():
                    conn.execute("INSERT INTO test_ticks VALUES (?, x'00')", (n,))
                    written.append(time.monotonic())
                    n += 1
        except sqlite3.Error as exc:  # surfaced by the assertion below
            errors.append(exc)

    thread = threading.Thread(target=writer)
    thread.start()
    try:
        while not written:
            time.sleep(0.001)
        started = time.monotonic()
        path = backup(data_dir)  # verified against its own snapshot, or it raises
        finished = time.monotonic()
    finally:
        stop.set()
        thread.join(30)
    assert errors == []
    assert any(started <= ts <= finished for ts in written), "the writer was blocked during the backup"
    with closing(sqlite3.connect(path)) as copy, closing(sqlite3.connect(db)) as live:
        copied = copy.execute("SELECT count(*) FROM test_ticks").fetchone()[0]
        assert 3000 < copied < live.execute("SELECT count(*) FROM test_ticks").fetchone()[0]
        assert copy.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
    assert _signature(path) == _signature(db)


def test_backup_that_fails_verification_is_removed(tmp_path, monkeypatch):
    data_dir = tmp_path / "data"
    _make_db(data_dir)
    monkeypatch.setattr(db_maintenance, "_row_counts", lambda conn, _calls=iter(range(10**6)): {"x": next(_calls)})
    with pytest.raises(BackupVerificationError, match="row counts differ"):
        backup(data_dir)
    assert list((data_dir / "backups").iterdir()) == []


def test_missing_database_is_refused_and_never_created(tmp_path):
    data_dir = tmp_path / "empty"
    data_dir.mkdir()
    for call in (lambda: backup(data_dir), lambda: maintenance(data_dir), lambda: maintenance(data_dir, vacuum=True)):
        with pytest.raises(MaintenanceRefusedError, match="No Concile database"):
            call()
    assert sorted(p.name for p in data_dir.iterdir()) == []


# --------------------------------------------------------------------------- maintenance


def test_new_databases_start_with_incremental_auto_vacuum(tmp_path):
    db = _make_db(tmp_path / "data")
    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute("PRAGMA auto_vacuum").fetchone()[0] == 2
    report = maintenance(tmp_path / "data")
    assert report["ok"] is True and report["auto_vacuum"] == "incremental"
    assert report["auto_vacuum_switch"] == "not_needed"


def test_maintenance_report_and_auto_vacuum_switch_only_with_vacuum(tmp_path):
    data_dir = tmp_path / "data"
    db = _make_db(data_dir, legacy=True)
    backup(data_dir)
    backup(data_dir)
    _add_free_pages(db)
    rows = _rows(db)

    report = maintenance(data_dir)
    assert report["ok"] is True and report["integrity_ok"] is True and report["integrity_check"] == ["ok"]
    assert report["schema_version"] == report["latest_schema_version"] == latest_schema_version()
    assert report["foreign_key_violation_count"] == 0 and report["foreign_key_violations"] == []
    assert report["optimized"] is True and report["vacuumed"] is False
    # Without --vacuum the auto_vacuum switch is only reported as pending; no page is reclaimed.
    assert report["auto_vacuum"] == "none" and report["auto_vacuum_switch"] == "pending"
    assert any("--maintenance --vacuum" in m for m in report["messages"])
    free = report["before"]["free_pages"]
    # (`PRAGMA optimize` may reuse a free page or two for `sqlite_stat1`.)
    assert free > 100 and free - 5 <= report["after"]["free_pages"] <= free and report["incremental_vacuum_pages"] == 0
    for key in ("db_size_bytes", "wal_size_bytes", "page_size", "page_count", "free_pages"):
        assert isinstance(report["before"][key], int) and isinstance(report["after"][key], int)
    assert report["before"]["db_size_bytes"] == db.stat().st_size
    assert report["backups"]["count"] == 2
    assert report["backups"]["total_bytes"] == sum(p.stat().st_size for p in (data_dir / "backups").iterdir())
    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute("PRAGMA auto_vacuum").fetchone()[0] == 0

    report = maintenance(data_dir, vacuum=True)
    assert report["ok"] is True and report["vacuumed"] is True
    assert report["auto_vacuum"] == "incremental" and report["auto_vacuum_switch"] == "done"
    assert report["after"]["free_pages"] == 0 and report["after"]["db_size_bytes"] < report["before"]["db_size_bytes"]
    assert report["after"]["wal_size_bytes"] == 0
    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute("PRAGMA auto_vacuum").fetchone()[0] == 2
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"

    # Once INCREMENTAL, a plain run reclaims free pages with `incremental_vacuum` (no VACUUM).
    _add_free_pages(db)
    report = maintenance(data_dir)
    assert report["ok"] is True and report["vacuumed"] is False and report["auto_vacuum_switch"] == "not_needed"
    assert report["incremental_vacuum_pages"] == report["before"]["free_pages"] > 100
    assert report["after"]["free_pages"] == 0
    # Unlimited retention: no user row and no backup was removed.
    assert _rows(db) == rows
    assert maintenance(data_dir)["backups"]["count"] == 2


def test_foreign_key_violations_are_reported_not_changed(tmp_path):
    data_dir = tmp_path / "data"
    db = _make_db(data_dir)
    with closing(sqlite3.connect(db, isolation_level=None)) as conn:
        conn.execute("CREATE TABLE test_parent (id INTEGER PRIMARY KEY)")
        conn.execute("CREATE TABLE test_child (parent_id INTEGER REFERENCES test_parent(id))")
        conn.execute("INSERT INTO test_child VALUES (42)")  # foreign_keys is off on this connection
    report = maintenance(data_dir)
    assert report["ok"] is True and report["foreign_key_violation_count"] == 1
    assert report["foreign_key_violations"] == [{"table": "test_child", "rowid": 1, "parent": "test_parent", "fkid": 0}]
    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute("SELECT parent_id FROM test_child").fetchall() == [(42,)]


def _corrupt_copy(source_dir: Path, target_dir: Path) -> Path:
    """Copy the database and flip one key inside an index page so `integrity_check` fails."""
    target_dir.mkdir(parents=True)
    with closing(sqlite3.connect(source_dir / "concile.db", isolation_level=None)) as conn:
        conn.execute("CREATE TABLE test_probe (x TEXT)")
        conn.execute("CREATE INDEX test_probe_x ON test_probe(x)")
        conn.executemany("INSERT INTO test_probe VALUES (?)", [(f"marker-{i:06d}",) for i in range(20)])
        conn.execute("PRAGMA journal_mode = DELETE")  # everything in the main file, no WAL to patch around
        root, page_size = conn.execute("SELECT rootpage FROM sqlite_master WHERE name = 'test_probe_x'").fetchone()[0], \
            conn.execute("PRAGMA page_size").fetchone()[0]
    db = target_dir / "concile.db"
    shutil.copyfile(source_dir / "concile.db", db)
    raw = bytearray(db.read_bytes())
    start = (root - 1) * page_size
    offset = raw.index(b"marker-000007", start, start + page_size)
    raw[offset:offset + 13] = b"marker-999997"
    db.write_bytes(bytes(raw))
    return db


def test_integrity_failure_reports_exit_1_and_changes_nothing(tmp_path):
    good = tmp_path / "good"
    _make_db(good)
    db = _corrupt_copy(good, tmp_path / "bad")
    before = db.read_bytes()
    report = maintenance(db.parent, vacuum=True)
    assert report["ok"] is False and report["integrity_ok"] is False
    assert report["integrity_check"] != ["ok"] and any("test_probe_x" in line for line in report["integrity_check"])
    assert report["vacuumed"] is False and report["optimized"] is False and report["auto_vacuum_switch"] == "skipped"
    assert db.read_bytes() == before
    proc = _run_cli("--maintenance", "--vacuum", "--data-dir", str(db.parent))
    assert proc.returncode == 1, proc.stderr
    assert json.loads(proc.stdout)["integrity_ok"] is False
    assert db.read_bytes() == before
    assert maintenance(good)["ok"] is True  # the source copy is intact


# --------------------------------------------------------------------------- concurrency with the worker


def test_maintenance_refused_while_worker_owns_data_dir_but_backup_works(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("CONCILE_DATA_DIR", str(tmp_path))
    db = _make_db(tmp_path, legacy=True)
    log = EventLog(db)
    orch = ConcileOrchestrator(event_log=log)
    worker = WorkerServer(tmp_path, concile_server.ConcileServer(orch))
    worker.start_background()  # holds the data directory's owner flock
    try:
        signature, size = _signature(db), db.stat().st_size
        with pytest.raises(MaintenanceRefusedError, match="--shutdown"):
            maintenance(tmp_path, vacuum=True)
        assert concile_server.main(["--maintenance", "--data-dir", str(tmp_path)]) == 2
        assert "refused" in capsys.readouterr().err
        proc = _run_cli("--maintenance", "--vacuum", "--data-dir", str(tmp_path))  # another process, same flock
        assert proc.returncode == 2 and "running Concile process" in proc.stderr and proc.stdout == ""
        with closing(sqlite3.connect(db)) as conn:
            assert conn.execute("PRAGMA auto_vacuum").fetchone()[0] == 0
        assert _signature(db) == signature and db.stat().st_size == size

        room_id = log.ensure_room(workspace_path=str(tmp_path))["room_id"]
        log.create_run(room_id=room_id, round_id="", mode="chat", prompt_preview="while the worker runs", seat_configs=[])
        assert concile_server.main(["--backup", "--data-dir", str(tmp_path)]) == 0
        out = json.loads(capsys.readouterr().out)
        assert out["ok"] is True and out["size_bytes"] == Path(out["backup_path"]).stat().st_size
        assert len(_rows(Path(out["backup_path"]))["runs"]) == 4
    finally:
        worker.stop()
        orch.close()
        log.close()
    # Once the owner is gone, maintenance takes the flock itself and releases it afterwards.
    assert maintenance(tmp_path)["ok"] is True
    os.close(acquire_owner_lock(tmp_path, "after-maintenance"))


# --------------------------------------------------------------------------- downgrade guard


def _newer_db(data_dir: Path) -> Tuple[Path, int]:
    """A cleanly closed database whose schema a newer Concile already migrated (user_version = latest + 1)."""
    db, _content_seq, _metadata_seq = _legacy_events(data_dir)  # legacy rows: re-redaction would rewrite them
    newer = latest_schema_version() + 1
    with closing(sqlite3.connect(db, isolation_level=None)) as conn:
        conn.execute(f"PRAGMA user_version = {newer}")
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    for suffix in ("-wal", "-shm"):
        Path(f"{db}{suffix}").unlink(missing_ok=True)
    return db, newer


def _db_files(db: Path) -> Dict[str, Tuple[int, int, bytes]]:
    """Bytes, size and mtime of the database, its `-wal`/`-shm` files and every backup."""
    paths = [db, Path(f"{db}-wal"), Path(f"{db}-shm")]
    backups = db.parent / "backups"
    if backups.is_dir():
        paths += sorted(backups.iterdir())
    return {str(p): (p.stat().st_size, p.stat().st_mtime_ns, p.read_bytes()) for p in paths if p.exists()}


@pytest.mark.parametrize("options", [{}, {"vacuum": True}, {"reredact_events": True},
                                     {"vacuum": True, "reredact_events": True}])
def test_maintenance_refuses_a_newer_database_and_changes_nothing(tmp_path, options):
    data_dir = tmp_path / "data"
    db, newer = _newer_db(data_dir)
    state = _db_files(db)
    with pytest.raises(DatabaseNewerError) as info:
        maintenance(data_dir, **options)
    assert (info.value.db_version, info.value.supported_version) == (newer, latest_schema_version())
    assert _db_files(db) == state  # no write, no -wal/-shm, no backup
    assert not (data_dir / "backups").exists()
    os.close(acquire_owner_lock(data_dir, "after-refusal"))  # the owner flock was released


def test_cli_maintenance_refuses_a_newer_database_with_the_localized_message(tmp_path, monkeypatch, capsys):
    db, newer = _newer_db(tmp_path)
    state = _db_files(db)
    monkeypatch.setenv("CONCILE_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("CONCILE_LANG", "de")
    assert concile_server.main(["--maintenance", "--reredact-events", "--data-dir", str(tmp_path)]) == 2
    captured = capsys.readouterr()
    expected = t("db.newer_than_app", "de", db_path=str(db.resolve()), db_version=newer,
                 supported_version=latest_schema_version(), backup_dir=str(db.resolve().parent / "backups"))
    assert captured.out == "" and expected in captured.err
    assert _db_files(db) == state

    proc = _run_cli("--maintenance", "--vacuum", "--data-dir", str(tmp_path))  # English by default, own process
    assert proc.returncode == 2 and proc.stdout == ""
    assert "newer than this Concile version" in proc.stderr and "Nothing was changed" in proc.stderr
    assert _db_files(db) == state


def test_backup_of_a_newer_database_is_allowed_and_leaves_it_unchanged(tmp_path):
    """`--backup` is a read-only online copy: it writes no row or schema change, and copying a newer database
    before restoring an older backup is exactly what a downgrade needs."""
    data_dir = tmp_path / "data"
    db, newer = _newer_db(data_dir)
    rows, signature = _rows(db), _signature(db)
    path = backup(data_dir)
    assert path.name.endswith(f"-v{newer}.db")
    assert _rows(db) == rows and _signature(db) == signature
    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == newer
    assert _rows(path) == rows


# --------------------------------------------------------------------------- CLI


def test_cli_exit_codes_and_flag_validation(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("CONCILE_DATA_DIR", str(tmp_path))
    assert concile_server.main(["--vacuum", "--data-dir", str(tmp_path)]) == 2
    assert "--vacuum requires --maintenance" in capsys.readouterr().err
    assert concile_server.main(["--backup", "--maintenance", "--data-dir", str(tmp_path)]) == 2
    capsys.readouterr()
    assert concile_server.main(["--backup", "--data-dir", str(tmp_path)]) == 2
    assert "No Concile database" in capsys.readouterr().err
    assert not (tmp_path / "concile.db").exists()

    _make_db(tmp_path, legacy=True)
    assert concile_server.main(["--maintenance", "--data-dir", str(tmp_path)]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["ok"] is True and report["auto_vacuum_switch"] == "pending"
    assert concile_server.main(["--maintenance", "--vacuum", "--data-dir", str(tmp_path)]) == 0
    assert json.loads(capsys.readouterr().out)["auto_vacuum_switch"] == "done"


# --------------------------------------------------------------------------- re-redaction of legacy events (5G)

LEGACY_SECRET = "sk-ant-api03-" + "r8Q" * 16  # an Anthropic key shape that `redact_text` replaces
# Three keys: the redacted row is so much shorter that, without `secure_delete`, the first key would stay readable
# in the page's free space (SQLite places the new, smaller cell at the end of the freed one).
LEGACY_TEXT = f"old keys {LEGACY_SECRET}, {LEGACY_SECRET} and {LEGACY_SECRET} in a legacy row"
LEGACY_METADATA = {"token": "raw-legacy-value", "note": LEGACY_SECRET, "lang": "zh-TW 測試"}


def _legacy_events(data_dir: Path) -> Tuple[Path, int, int]:
    """A database with ordinary events and two rows a pre-redaction writer stored raw (one secret in the content,
    one in the metadata), written directly as they were; returns (db, content seq, metadata seq)."""
    db = _make_db(data_dir, runs=1)
    with closing(EventLog(db)) as log:
        rid = log.ensure_room(workspace_path=str(data_dir))["room_id"]
        log.append_event(rid, author_seat="user", kind="question", content="Wie steht die Migration?")
        with log._write() as conn:
            content_seq = conn.execute(
                "INSERT INTO events (event_id, room_id, author_seat, kind, content, metadata_json, created_at) "
                "VALUES ('evt_legacy5g01', ?, 'claude', 'proposal', ?, '{}', 1.0)", (rid, LEGACY_TEXT)).lastrowid
            metadata_seq = conn.execute(
                "INSERT INTO events (event_id, room_id, author_seat, kind, content, metadata_json, created_at) "
                "VALUES ('evt_legacy5g02', ?, 'codex', 'answer', 'plain legacy answer', ?, 2.0)",
                (rid, json.dumps(LEGACY_METADATA))).lastrowid  # ensure_ascii spelling, as old writers stored it
        log.append_event(rid, author_seat="user", kind="question", content="Und danach?",
                         metadata={"lang": "zh-TW 測試"})
    return db, int(content_seq), int(metadata_seq)


def _events_by_seq(db_path: Path) -> Dict[int, dict]:
    return {row["seq"]: row for row in _rows(db_path)["events"]}


def _non_index_tables(db_path: Path) -> dict:
    return {table: rows for table, rows in _rows(db_path).items() if not table.startswith("events_fts")}


def test_reredact_events_rewrites_only_legacy_rows_after_a_verified_backup(tmp_path):
    data_dir = tmp_path / "data"
    db, content_seq, metadata_seq = _legacy_events(data_dir)
    before_events, before_tables = _events_by_seq(db), _non_index_tables(db)
    if fts5_supported():
        with closing(EventLog(db)) as log:
            assert [hit["seq"] for hit in search_events(log, LEGACY_SECRET)["hits"]] == [content_seq]  # the raw row was indexed as stored

    report = maintenance(data_dir, reredact_events=True)
    assert report["ok"] is True
    result = report["reredact_events"]
    assert set(result) == {"backup_path", "done", "rows_scanned", "content_changed", "metadata_changed",
                           "search_index", "duration_ms"}  # counts only: no row content in the result
    assert result["done"] is True and result["rows_scanned"] == len(before_events)
    assert result["content_changed"] == 1 and result["metadata_changed"] == 1
    assert result["search_index"] == ("reindexed" if fts5_supported() else "absent")
    assert LEGACY_SECRET not in json.dumps(report) and "raw-legacy-value" not in json.dumps(report)

    # The backup is the verified pre-image: same rows as before, legacy text included.
    backup_path = Path(result["backup_path"])
    assert backup_path.parent == (data_dir / "backups").resolve() and BACKUP_NAME.match(backup_path.name)
    assert _events_by_seq(backup_path) == before_events
    with closing(sqlite3.connect(backup_path)) as conn:
        assert conn.execute("PRAGMA integrity_check").fetchall() == [("ok",)]

    after_events = _events_by_seq(db)
    assert after_events[content_seq] == dict(before_events[content_seq], content=redact_text(LEGACY_TEXT))
    assert LEGACY_SECRET not in after_events[content_seq]["content"]
    assert after_events[metadata_seq] == dict(
        before_events[metadata_seq], metadata_json=json.dumps(redact_nested(LEGACY_METADATA), ensure_ascii=False))
    assert "raw-legacy-value" not in after_events[metadata_seq]["metadata_json"]
    # Every other row of every table is byte-identical.
    assert {seq: row for seq, row in after_events.items() if seq not in (content_seq, metadata_seq)} == {
        seq: row for seq, row in before_events.items() if seq not in (content_seq, metadata_seq)}
    after_tables = _non_index_tables(db)
    assert {t: r for t, r in after_tables.items() if t != "events"} == {
        t: r for t, r in before_tables.items() if t != "events"}
    # The replaced text is overwritten in the file, not left in free space (WAL checkpointed by maintenance).
    assert LEGACY_SECRET.encode() not in db.read_bytes()
    assert not Path(f"{db}-wal").exists() or LEGACY_SECRET.encode() not in Path(f"{db}-wal").read_bytes()

    if fts5_supported():
        with closing(EventLog(db)) as log:
            assert search_events(log, LEGACY_SECRET)["hits"] == []
            hits = search_events(log, "in a legacy row")["hits"]  # re-indexed from the redacted text
            assert [hit["seq"] for hit in hits] == [content_seq]

    # Idempotent: a second run changes nothing (and writes its own backup).
    again = maintenance(data_dir, reredact_events=True)["reredact_events"]
    assert again["content_changed"] == again["metadata_changed"] == 0
    assert again["rows_scanned"] == len(before_events) and again["backup_path"] != result["backup_path"]
    assert _events_by_seq(db) == after_events


def test_reredact_events_without_search_index(tmp_path):
    """On SQLite without FTS5 migration 007 creates no index and no triggers; the rewrite still runs."""
    data_dir = tmp_path / "data"
    db, content_seq, _metadata_seq = _legacy_events(data_dir)
    with closing(sqlite3.connect(db, isolation_level=None)) as conn:
        for name, _ddl in SEARCH_TRIGGERS:
            conn.execute(f"DROP TRIGGER IF EXISTS {name}")
        conn.execute("DROP TABLE IF EXISTS events_fts")
    result = maintenance(data_dir, reredact_events=True)["reredact_events"]
    assert result["search_index"] == "absent"
    assert result["content_changed"] == result["metadata_changed"] == 1
    assert _events_by_seq(db)[content_seq]["content"] == redact_text(LEGACY_TEXT)


@pytest.mark.skipif(not fts5_supported(), reason="this SQLite build has no FTS5 contentless_delete")
def test_reredact_events_refused_when_the_index_update_trigger_is_missing(tmp_path):
    data_dir = tmp_path / "data"
    db, _content_seq, _metadata_seq = _legacy_events(data_dir)
    with closing(sqlite3.connect(db, isolation_level=None)) as conn:
        conn.execute("DROP TRIGGER events_fts_au")
    before = _events_by_seq(db)
    with pytest.raises(MaintenanceRefusedError, match="events_fts_au"):
        maintenance(data_dir, reredact_events=True)
    assert _events_by_seq(db) == before


def test_reredact_events_rolls_back_on_unparsable_metadata(tmp_path):
    data_dir = tmp_path / "data"
    db, _content_seq, _metadata_seq = _legacy_events(data_dir)
    with closing(sqlite3.connect(db, isolation_level=None)) as conn:
        conn.execute("UPDATE events SET metadata_json = 'not json' WHERE event_id = 'evt_legacy5g02'")
    before = _events_by_seq(db)
    with pytest.raises(sqlite3.DataError, match=r"seq \d+: metadata_json is not valid JSON") as caught:
        maintenance(data_dir, reredact_events=True)
    assert "not json" not in str(caught.value)
    assert _events_by_seq(db) == before  # one transaction: the content fix of the other row rolled back too


def test_reredact_events_refusals(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("CONCILE_DATA_DIR", str(tmp_path))
    db, _content_seq, _metadata_seq = _legacy_events(tmp_path)
    before = _events_by_seq(db)
    assert concile_server.main(["--reredact-events", "--data-dir", str(tmp_path)]) == 2
    assert "--reredact-events requires --maintenance" in capsys.readouterr().err

    owner_fd = acquire_owner_lock(tmp_path, "test-owner")  # a live worker, standalone or HTTP owner
    try:
        with pytest.raises(MaintenanceRefusedError, match="--shutdown"):
            maintenance(tmp_path, reredact_events=True)
        assert concile_server.main(["--maintenance", "--reredact-events", "--data-dir", str(tmp_path)]) == 2
        assert "refused" in capsys.readouterr().err
    finally:
        os.close(owner_fd)
    assert _events_by_seq(db) == before and not (tmp_path / "backups").exists()  # refused before any backup

    monkeypatch.setattr(db_maintenance, "_row_counts", lambda conn, _calls=iter(range(10**6)): {"x": next(_calls)})
    assert concile_server.main(["--maintenance", "--reredact-events", "--data-dir", str(tmp_path)]) == 1
    assert "failed verification" in capsys.readouterr().err
    assert _events_by_seq(db) == before and list((tmp_path / "backups").iterdir()) == []
    monkeypatch.undo()

    assert concile_server.main(["--maintenance", "--reredact-events", "--data-dir", str(tmp_path)]) == 0
    out = capsys.readouterr().out
    assert LEGACY_SECRET not in out and "raw-legacy-value" not in out
    assert json.loads(out)["reredact_events"]["content_changed"] == 1
