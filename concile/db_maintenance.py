"""Manual database maintenance: verified online backups and offline integrity / optimize / VACUUM runs.

Retention is unlimited (plan §1): nothing here deletes events, runs, goals, interactions, workflows or
backups. `backup()` is online-safe and works while the worker runs; `maintenance()` needs exclusive
ownership of the data directory and refuses while a worker, standalone or HTTP owner holds its flock.
"""

from __future__ import annotations

import os
import sqlite3
import stat
from pathlib import Path
from typing import Any, Dict, List, Tuple, Union

from concile.db_schema import _quote, backup_database, latest_schema_version, schema_signature
from concile.log import get_logger
from concile.worker import WorkerAlreadyRunningError, acquire_owner_lock, canonical_data_dir

logger = get_logger(__name__)

DB_FILENAME = "concile.db"
BACKUP_DIRNAME = "backups"
_BUSY_TIMEOUT_S = 15.0
_MAX_REPORTED_PROBLEMS = 100
_AUTO_VACUUM_MODES = {0: "none", 1: "full", 2: "incremental"}


class MaintenanceRefusedError(RuntimeError):
    """The command cannot run on this data directory (no database, or another process owns it)."""


class BackupVerificationError(RuntimeError):
    """The written backup does not match the database snapshot it was copied from."""


def _database_path(data_dir: Union[str, Path]) -> Tuple[Path, Path]:
    canon = canonical_data_dir(data_dir)
    db_path = canon / DB_FILENAME
    if db_path.is_symlink():
        raise MaintenanceRefusedError(f"Refusing symlinked Concile database: {db_path}")
    if not db_path.is_file():
        raise MaintenanceRefusedError(f"No Concile database at {db_path}; nothing was changed.")
    return canon, db_path


def _connect(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path), timeout=_BUSY_TIMEOUT_S, isolation_level=None)
    conn.execute(f"PRAGMA busy_timeout = {int(_BUSY_TIMEOUT_S * 1000)}")
    return conn


def _row_counts(conn: sqlite3.Connection) -> Dict[str, int]:
    names = [row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name")]
    return {name: int(conn.execute(f"SELECT count(*) FROM {_quote(name)}").fetchone()[0]) for name in names}


def _file_size(path: Path) -> int:
    try:
        return path.stat().st_size
    except FileNotFoundError:
        return 0


def backup_inventory(data_dir: Union[str, Path]) -> Dict[str, Any]:
    """Count and size of the regular `*.db` files in `<data_dir>/backups/` (read-only; never deletes)."""
    backup_dir = canonical_data_dir(data_dir) / BACKUP_DIRNAME
    count = total = 0
    if backup_dir.is_dir() and not backup_dir.is_symlink():
        for entry in backup_dir.iterdir():
            st = entry.lstat()
            if entry.suffix == ".db" and stat.S_ISREG(st.st_mode):
                count += 1
                total += st.st_size
    return {"dir": str(backup_dir), "count": count, "total_bytes": total}


def _verify_backup(path: Path, signature: Dict[str, Any], counts: Dict[str, int], version: int) -> None:
    conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        journal_mode = str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower()
        problems: List[str] = []
        if journal_mode != "delete":
            problems.append(f"journal mode {journal_mode!r} instead of 'delete'")
        if int(conn.execute("PRAGMA user_version").fetchone()[0]) != version:
            problems.append("schema version differs")
        if schema_signature(conn) != signature:
            problems.append("schema differs")
        copied = _row_counts(conn)
        if copied != counts:
            problems.append("row counts differ: " + ", ".join(
                f"{name} {counts.get(name)} -> {copied.get(name)}"
                for name in sorted(set(counts) | set(copied)) if counts.get(name) != copied.get(name)
            ))
    finally:
        conn.close()
    if problems:
        raise BackupVerificationError(f"Backup {path} failed verification: {'; '.join(problems)}")


def backup(data_dir: Union[str, Path]) -> Path:
    """Write a verified single-file copy of the database to `<data_dir>/backups/` and return its path.

    Online-safe: the copy, the schema signature and the row counts all come from one read transaction
    (one WAL snapshot), so concurrent writers neither block nor tear the backup. The file is opened
    read-only afterwards and must match that snapshot; a copy that does not is removed and the call fails.
    """
    canon, db_path = _database_path(data_dir)
    conn = _connect(db_path)
    try:
        conn.execute("BEGIN")
        conn.execute("SELECT count(*) FROM sqlite_master").fetchone()  # pins the read snapshot
        version = int(conn.execute("PRAGMA user_version").fetchone()[0])
        signature = schema_signature(conn)
        counts = _row_counts(conn)
        path = backup_database(conn, canon, version)
        conn.execute("COMMIT")
    finally:
        conn.close()
    try:
        _verify_backup(path, signature, counts, version)
    except BaseException:
        # A copy that does not match its source is not a backup; leave nothing that could be restored by mistake.
        logger.error("Backup %s failed verification; removing it", path, exc_info=True)
        try:
            path.unlink()
        except OSError:
            logger.warning("Could not remove the unverified backup %s", path, exc_info=True)
        raise
    logger.info("Verified backup %s (%d tables, %d rows)", path, len(counts), sum(counts.values()))
    return path


def _storage(conn: sqlite3.Connection, db_path: Path) -> Dict[str, Any]:
    page_size = int(conn.execute("PRAGMA page_size").fetchone()[0])
    return {
        "db_size_bytes": _file_size(db_path),
        "wal_size_bytes": _file_size(Path(f"{db_path}-wal")),
        "page_size": page_size,
        "page_count": int(conn.execute("PRAGMA page_count").fetchone()[0]),
        "free_pages": int(conn.execute("PRAGMA freelist_count").fetchone()[0]),
    }


def _integrity(conn: sqlite3.Connection) -> List[str]:
    try:
        return [str(row[0]) for row in conn.execute(f"PRAGMA integrity_check({_MAX_REPORTED_PROBLEMS})")]
    except sqlite3.DatabaseError as exc:
        # A database too damaged to check is an integrity failure, reported (not raised) like any other.
        logger.error("PRAGMA integrity_check failed", exc_info=True)
        return [f"integrity_check failed: {exc}"]


def _foreign_key_violations(conn: sqlite3.Connection) -> List[Dict[str, Any]]:
    return [
        {"table": row[0], "rowid": row[1], "parent": row[2], "fkid": row[3]}
        for row in conn.execute("PRAGMA foreign_key_check")
    ]


def _maintain(conn: sqlite3.Connection, db_path: Path, vacuum: bool, report: Dict[str, Any]) -> None:
    report["before"] = _storage(conn, db_path)
    integrity = _integrity(conn)
    report["integrity_ok"] = integrity == ["ok"]
    report["integrity_check"] = integrity
    if not report["integrity_ok"]:
        # Never write to a damaged database: VACUUM or optimize could spread or hide the damage.
        report["messages"].append("Integrity check failed; nothing was changed. Restore a verified backup.")
        report["auto_vacuum_switch"] = "skipped"
        report["after"] = report["before"]
        return
    violations = _foreign_key_violations(conn)
    report["foreign_key_violation_count"] = len(violations)
    report["foreign_key_violations"] = violations[:_MAX_REPORTED_PROBLEMS]
    if violations:
        # Pre-existing dangling references (left unchanged by migration 001) are logical, not structural, damage.
        report["messages"].append(f"{len(violations)} foreign key violations found; they are reported, not changed.")
    mode = int(conn.execute("PRAGMA auto_vacuum").fetchone()[0])
    if mode == 2:
        conn.execute("PRAGMA incremental_vacuum").fetchall()  # every step frees one page: run it to completion
        report["incremental_vacuum_pages"] = report["before"]["free_pages"] - int(
            conn.execute("PRAGMA freelist_count").fetchone()[0])
        report["auto_vacuum_switch"] = "not_needed"
    if vacuum:
        if mode != 2:
            # The only way to change auto_vacuum on a database that has tables: set it, then rebuild it.
            conn.execute("PRAGMA auto_vacuum = INCREMENTAL")
        conn.execute("VACUUM")
        report["vacuumed"] = True
        if mode != 2:
            mode = int(conn.execute("PRAGMA auto_vacuum").fetchone()[0])
            report["auto_vacuum_switch"] = "done" if mode == 2 else "failed"
            if mode != 2:
                report["messages"].append("VACUUM ran, but auto_vacuum did not switch to INCREMENTAL.")
    elif mode != 2:
        report["auto_vacuum_switch"] = "pending"
        report["messages"].append("auto_vacuum is not INCREMENTAL yet; run --maintenance --vacuum once to switch it.")
    report["auto_vacuum"] = _AUTO_VACUUM_MODES.get(mode, str(mode))
    conn.execute("PRAGMA optimize")
    report["optimized"] = True
    busy, wal_pages, checkpointed = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
    report["wal_checkpoint"] = {"busy": bool(busy), "wal_pages": int(wal_pages), "checkpointed_pages": int(checkpointed)}
    report["after"] = _storage(conn, db_path)


def maintenance(data_dir: Union[str, Path], *, vacuum: bool = False) -> Dict[str, Any]:
    """Check and tidy the database while holding the data directory's owner flock.

    Runs `PRAGMA integrity_check` and `foreign_key_check`; on a healthy database also `incremental_vacuum`
    (when auto_vacuum is INCREMENTAL), the one-time switch to INCREMENTAL plus `VACUUM` (only with
    `vacuum=True`), `PRAGMA optimize` and a WAL checkpoint. A damaged database is only reported.
    Raises `MaintenanceRefusedError` if there is no database or another Concile process owns the directory.
    """
    canon, db_path = _database_path(data_dir)
    try:
        owner_fd = acquire_owner_lock(canon, "maintenance")
    except WorkerAlreadyRunningError as busy:
        raise MaintenanceRefusedError(
            f"A running Concile process (worker, standalone/HTTP server or another maintenance run) owns {canon}, "
            "so database maintenance was refused and nothing was changed. Stop the worker first "
            f"(`concile_server.py --shutdown --data-dir {canon}`, wait until `--status` fails), then run "
            "--maintenance again. --backup works while the worker runs."
        ) from busy
    try:
        report: Dict[str, Any] = {
            "ok": False, "data_dir": str(canon), "db_path": str(db_path),
            "latest_schema_version": latest_schema_version(), "vacuum_requested": bool(vacuum),
            "vacuumed": False, "optimized": False, "auto_vacuum_switch": "pending",
            "incremental_vacuum_pages": 0, "foreign_key_violation_count": 0, "foreign_key_violations": [],
            "messages": [],
        }
        conn = _connect(db_path)
        try:
            report["schema_version"] = int(conn.execute("PRAGMA user_version").fetchone()[0])
            report["journal_mode"] = str(conn.execute("PRAGMA journal_mode").fetchone()[0])
            _maintain(conn, db_path, vacuum, report)
        finally:
            conn.close()
        report["backups"] = backup_inventory(canon)
        report["ok"] = bool(report["integrity_ok"])
        log = logger.info if report["ok"] else logger.error
        log("Database maintenance of %s: integrity %s, vacuumed=%s, auto_vacuum=%s, free pages %d -> %d",
            db_path, "ok" if report["ok"] else "FAILED", report["vacuumed"], report.get("auto_vacuum", "?"),
            report["before"]["free_pages"], report["after"]["free_pages"])
        return report
    finally:
        os.close(owner_fd)
