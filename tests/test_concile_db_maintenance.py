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

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
import concile_server
from concile import db_maintenance
from concile.db_maintenance import BackupVerificationError, MaintenanceRefusedError, backup, maintenance
from concile.db_schema import latest_schema_version, schema_signature
from concile.event_log import EventLog
from concile.orchestrator import ConcileOrchestrator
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
