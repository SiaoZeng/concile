"""Full-text search (plan task 5A): migration 007, the `events_fts` triggers, query sanitizing, redaction and the
room rules (deletion, the `room.delete` barrier), plus the `search` dispatch action."""

from __future__ import annotations

import sqlite3
import sys
import time
from contextlib import closing
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
import concile_server
from concile import db_schema, migrations_007_search, search
from concile.db_schema import migrate_database, schema_signature
from concile.event_log import EventLog
from concile.ledger_common import GLOBAL_REQUEST_SCOPE
from concile.migrations_007_search import SEARCH_TABLE_DDL, SEARCH_TRIGGERS, fts5_supported
from concile.migrations_010_work_lifecycle import WORK_CHECK_TRIGGERS
from concile.orchestrator import ConcileOrchestrator
from concile.search import (
    HIGHLIGHT_CLOSE,
    HIGHLIGHT_OPEN,
    MAX_QUERY_CHARS,
    SearchQueryError,
    SearchUnavailable,
    fts_expression,
    parse_query,
    search_events,
)
from concile.turns.effects import RoomDeletionRejected

pytestmark = pytest.mark.skipif(not fts5_supported(), reason="this SQLite build has no FTS5 contentless_delete")

SECRET = "ghp_" + "Zx9" * 12  # a GitHub token shape that `redact_text` replaces
LEGACY_SECRET = "sk-ant-api03-" + "q7W" * 16


@pytest.fixture
def log(tmp_path):
    with closing(EventLog(tmp_path / "concile.db")) as event_log:
        yield event_log


def _room(log: EventLog, tmp_path: Path, title: str = "Room") -> str:
    return log.create_room(title=title, workspace_path=str(tmp_path))["room_id"]


def _index_rowids(log: EventLog) -> set:
    with log._read() as conn:
        return {row[0] for row in conn.execute("SELECT rowid FROM events_fts")}


def _event_seqs(log: EventLog) -> set:
    with log._read() as conn:
        return {row[0] for row in conn.execute("SELECT seq FROM events")}


def _seqs(result: dict) -> list:
    return [hit["seq"] for hit in result["hits"]]


# --------------------------------------------------------------------------- migration 007


def test_fresh_database_has_the_index_and_its_triggers(log):
    with log._read() as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == db_schema.latest_schema_version()
        assert conn.execute("SELECT sql FROM sqlite_master WHERE name = 'events_fts'").fetchone()[0] == SEARCH_TABLE_DDL
        triggers = dict(conn.execute("SELECT name, sql FROM sqlite_master WHERE type = 'trigger'").fetchall())
    assert triggers == {**dict(SEARCH_TRIGGERS), **WORK_CHECK_TRIGGERS}


def _v006_database(tmp_path: Path, monkeypatch) -> Path:
    """A database at schema version 6 with a room and events, one of them holding a secret a pre-redaction writer
    stored raw."""
    db = tmp_path / "v006" / "concile.db"
    db.parent.mkdir(parents=True)
    with monkeypatch.context() as patch:
        patch.setattr(db_schema, "MIGRATIONS", db_schema.MIGRATIONS[:6])
        with closing(EventLog(db)) as old:
            rid = old.create_room(title="Legacy", workspace_path=str(tmp_path))["room_id"]
            old.append_event(rid, author_seat="user", kind="question", content="Wie steht die Migrationsprüfung?")
            old.append_event(rid, author_seat="codex", kind="proposal", content="部署測試完成，請確認。")
            with old._write() as conn:
                conn.execute("INSERT INTO events (event_id, room_id, author_seat, kind, content, created_at) "
                             "VALUES ('evt_legacy0001', ?, 'claude', 'proposal', ?, ?)",
                             (rid, f"old key {LEGACY_SECRET} in a legacy row", time.time()))
    return db


def test_migration_007_upgrades_a_v006_database_and_backfills_redacted_text(tmp_path, monkeypatch):
    db = _v006_database(tmp_path, monkeypatch)
    with closing(sqlite3.connect(db)) as conn:
        before = {table: conn.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0]
                  for (table,) in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 6
    result = migrate_database(db)
    latest = db_schema.latest_schema_version()
    assert (result.from_version, result.to_version, result.applied) == (6, latest, tuple(range(7, latest + 1)))
    assert result.backup_path is not None and result.backup_path.exists()
    with closing(sqlite3.connect(db)) as conn:
        after = {table: conn.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0]
                 for (table,) in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table' "
                                              "AND name NOT LIKE 'events_fts%'")}
        indexed = {row[0] for row in conn.execute("SELECT rowid FROM events_fts")}
        assert indexed == {row[0] for row in conn.execute("SELECT seq FROM events")} and len(indexed) == 3
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        signature = schema_signature(conn)
    assert after == {**before, "work_items": 0}  # schema 9 adds an empty table, no data rows
    fresh = tmp_path / "fresh" / "concile.db"
    with closing(EventLog(fresh)):
        pass
    with closing(sqlite3.connect(fresh)) as conn:
        assert signature == schema_signature(conn)
    with closing(EventLog(db)) as log:
        assert len(search_events(log, "Migrationsprüfung")["hits"]) == 1
        assert len(search_events(log, "測試完成")["hits"]) == 1
        # The legacy row is indexed redacted: its raw secret finds nothing, its other words do.
        assert search_events(log, LEGACY_SECRET)["hits"] == []
        assert search_events(log, LEGACY_SECRET[:24])["hits"] == []
        (hit,) = search_events(log, "legacy row")["hits"]
        assert LEGACY_SECRET not in hit["snippet"] and "<REDACTED>" in hit["snippet"]


def test_without_fts5_migration_completes_search_is_unavailable_and_the_index_follows_later(tmp_path, monkeypatch):
    db = _v006_database(tmp_path, monkeypatch)
    with monkeypatch.context() as patch:
        patch.setattr(migrations_007_search, "fts5_supported", lambda: False)
        patch.setattr(search, "fts5_supported", lambda: False)
        assert migrate_database(db).applied == tuple(range(7, db_schema.latest_schema_version() + 1))
        with closing(EventLog(db)) as log:
            with log._read() as conn:
                assert conn.execute("PRAGMA user_version").fetchone()[0] == db_schema.latest_schema_version()
                assert conn.execute("SELECT 1 FROM sqlite_master WHERE name LIKE 'events_fts%'").fetchone() is None
            with pytest.raises(SearchUnavailable, match="FTS5"):
                search_events(log, "Migrationsprüfung")
            # Writes keep working without the index.
            rid = log.list_rooms()[0]["room_id"]
            log.append_event(rid, author_seat="user", kind="decision", content="Nachtrag ohne Suchindex")
            srv = concile_server.ConcileServer(ConcileOrchestrator(event_log=log))
            reply = srv.handle_rpc({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
                "name": "concile_app_dispatch",
                "arguments": {"action": "search", "query": "Nachtrag", "client_request_id": "req_5a_nofts"}}})
            assert reply["result"]["isError"] is True
            assert "FTS5" in reply["result"]["structuredContent"]["error"]
            assert srv.orch.ledger.get_request("req_5a_nofts", scope_room_id=GLOBAL_REQUEST_SCOPE)["status"] == "failed"
    with closing(EventLog(db)) as log:  # FTS5 is back: the first search creates and backfills the index
        assert len(search_events(log, "Nachtrag")["hits"]) == 1
        assert len(search_events(log, "Migrationsprüfung")["hits"]) == 1
        assert _index_rowids(log) == _event_seqs(log)
    fresh = tmp_path / "fresh" / "concile.db"
    with closing(EventLog(fresh)):
        pass
    with closing(sqlite3.connect(db)) as a, closing(sqlite3.connect(fresh)) as b:
        assert schema_signature(a) == schema_signature(b)



def _set_index_ddl(db: Path, ddl: str) -> bool:
    """Rewrite the stored DDL of `events_fts` (simulates an index this runtime cannot load: an FTS5 option it does not
    know, as `contentless_delete` is unknown before SQLite 3.43). False where the build forbids `writable_schema`."""
    with closing(sqlite3.connect(db, isolation_level=None)) as conn:
        version = conn.execute("PRAGMA schema_version").fetchone()[0]
        conn.execute("PRAGMA writable_schema = ON")
        try:
            conn.execute("UPDATE sqlite_master SET sql = ? WHERE name = 'events_fts'", (ddl,))
        except sqlite3.OperationalError:
            return False  # e.g. a defensive build: "table sqlite_master may not be modified"
        finally:
            conn.execute("PRAGMA writable_schema = OFF")
        conn.execute(f"PRAGMA schema_version = {version + 1}")
    return True


def _search_objects(db: Path) -> set:
    """The index table and its triggers present in the schema (the FTS5 shadow tables are not listed)."""
    with closing(sqlite3.connect(db)) as conn:
        return {row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE name IN ('events_fts', 'events_fts_ai', 'events_fts_ad', "
            "'events_fts_au')")}


def test_a_runtime_that_cannot_load_the_index_keeps_writing_and_a_capable_one_rebuilds_it(tmp_path, monkeypatch):
    """A database migrated on a SQLite with FTS5 `contentless_delete` and opened by a runtime without it: the open
    drops the index triggers (every events insert/update/delete ran through them), writes work, search is
    unavailable; a capable runtime rebuilds and backfills the index on its first search."""
    db = tmp_path / "data" / "concile.db"
    with closing(EventLog(db)) as log:
        rid, other = _room(log, tmp_path), _room(log, tmp_path, "Other")
        first = log.append_event(rid, author_seat="user", kind="question", content="vorher indexiert")
        log.append_event(other, author_seat="user", kind="question", content="anderer Raum")
    unloadable = SEARCH_TABLE_DDL.replace("contentless_delete=1", "contentless_delete=1, concile_unknown_option=1")
    simulated = _set_index_ddl(db, unloadable)
    if simulated:  # the failure mode: every event write runs into the index trigger
        with closing(sqlite3.connect(db)) as conn, pytest.raises(sqlite3.OperationalError, match="unrecognized"):
            conn.execute("DELETE FROM events WHERE seq = ?", (first["seq"],))
    with monkeypatch.context() as patch:
        patch.setattr(migrations_007_search, "fts5_supported", lambda: False)
        patch.setattr(search, "fts5_supported", lambda: False)
        with closing(EventLog(db)) as log:
            assert _search_objects(db) == {"events_fts"}  # triggers dropped; the table needs its module to drop
            later = log.append_event(rid, author_seat="codex", kind="proposal", content="ohne Suchindex geschrieben")
            log.append_event(rid, author_seat="user", kind="question", content="wird zurückgespult")
            log.rewind_room_events(rid, later["seq"])
            log.delete_room(other)
            with pytest.raises(SearchUnavailable, match="FTS5"):
                search_events(log, "ohne Suchindex")
        with closing(EventLog(db)):  # a second open is a no-op
            assert _search_objects(db) == {"events_fts"}
    if simulated:
        assert _set_index_ddl(db, SEARCH_TABLE_DDL)  # back on a runtime that can load it
    with closing(EventLog(db)) as log:
        assert len(search_events(log, "ohne Suchindex")["hits"]) == 1
        assert len(search_events(log, "vorher indexiert")["hits"]) == 1
        assert search_events(log, "zurückgespult")["hits"] == [] and search_events(log, "anderer Raum")["hits"] == []
        assert _index_rowids(log) == _event_seqs(log)
        log.append_event(rid, author_seat="user", kind="question", content="wieder mit Trigger")
        assert len(search_events(log, "wieder mit Trigger")["hits"]) == 1
    fresh = tmp_path / "fresh" / "concile.db"
    with closing(EventLog(fresh)):
        pass
    with closing(sqlite3.connect(db)) as a, closing(sqlite3.connect(fresh)) as b:
        assert schema_signature(a) == schema_signature(b)


# --------------------------------------------------------------------------- triggers


def test_triggers_follow_insert_update_rewind_and_room_deletion(log, tmp_path):
    rid = _room(log, tmp_path)
    other = _room(log, tmp_path, "Other")
    first = log.append_event(rid, author_seat="user", kind="question", content="alpha quartz")
    second = log.append_event(rid, author_seat="codex", kind="proposal", content="beta quartz")
    log.append_event(other, author_seat="user", kind="question", content="gamma quartz")
    assert _index_rowids(log) == _event_seqs(log)
    assert len(search_events(log, "quartz")["hits"]) == 3
    with log._write() as conn:
        conn.execute("UPDATE events SET content = 'delta onyx' WHERE seq = ?", (first["seq"],))
    assert search_events(log, "alpha")["hits"] == []
    assert _seqs(search_events(log, "onyx")) == [first["seq"]]
    log.rewind_room_events(rid, first["seq"])  # deletes `second`
    assert search_events(log, "beta")["hits"] == [] and second["seq"] not in _index_rowids(log)
    log.delete_room(rid)  # cascades rooms -> events -> index
    assert _index_rowids(log) == _event_seqs(log)
    assert [h["room_id"] for h in search_events(log, "quartz")["hits"]] == [other]
    assert search_events(log, "onyx")["hits"] == []


def test_fork_copies_are_indexed(log, tmp_path):
    rid = _room(log, tmp_path)
    log.append_event(rid, author_seat="user", kind="question", content="forkable amethyst")
    forked = log.fork_room(rid)["room_id"]
    assert {h["room_id"] for h in search_events(log, "amethyst")["hits"]} == {rid, forked}


# --------------------------------------------------------------------------- query sanitizing


def test_query_terms_are_literal_strings():
    assert parse_query('  alpha "beta  gamma" alpha* (delta) ^eps ') == ("alpha", "beta gamma", "delta", "eps")
    assert parse_query('content:foo NEAR(a b) OR NOT') == ("content:foo", "NEAR(a", "b", "OR", "NOT")
    assert parse_query('"unterminated phrase') == ("unterminated phrase",)
    assert parse_query("Alpha alpha ALPHA") == ("Alpha",)
    assert fts_expression(['say "hi"', "OR"]) == '"say ""hi""" "OR"'
    for bad in ("", "   ", '""', "* ^ ()", "\x00\x01"):
        with pytest.raises(SearchQueryError):
            parse_query(bad)
    with pytest.raises(SearchQueryError):
        parse_query("x" * (MAX_QUERY_CHARS + 1))
    with pytest.raises(SearchQueryError):
        parse_query(" ".join(f"t{i}" for i in range(17)))


def test_operator_injection_finds_literals_and_never_errors(log, tmp_path):
    rid = _room(log, tmp_path)
    plain = log.append_event(rid, author_seat="user", kind="question", content="alpha and beta")
    literal = log.append_event(rid, author_seat="user", kind="question", content='use "alpha OR beta" verbatim')
    assert _seqs(search_events(log, "alpha OR beta")) == [literal["seq"]]  # OR is a required literal term
    assert sorted(_seqs(search_events(log, "alpha beta"))) == sorted([plain["seq"], literal["seq"]])
    assert _seqs(search_events(log, '"alpha OR beta"')) == [literal["seq"]]
    for hostile in ('content:alpha', 'NEAR(alpha beta)', 'alpha*', '") OR ("', "kind:question", "'; DROP TABLE events;--",
                    "{author_seat kind}: user", "alpha NOT beta", '"'):
        try:
            search_events(log, hostile)
        except SearchQueryError:
            pass  # nothing searchable left: refused before the index is queried
    assert len(_event_seqs(log)) == 2


def test_short_terms_kinds_authors_and_pages(log, tmp_path):
    rid = _room(log, tmp_path)
    zh = log.append_event(rid, author_seat="user", kind="question", content="部署好了嗎")
    reply = log.append_event(rid, author_seat="codex", kind="proposal", content="部署 ok, Migration läuft")
    note = log.append_event(rid, author_seat="user", kind="decision", content="Migration akzeptiert")
    assert sorted(_seqs(search_events(log, "部署"))) == sorted([zh["seq"], reply["seq"]])  # two characters
    assert _seqs(search_events(log, "部署 Migration")) == [reply["seq"]]  # short scan filter + index term
    assert _seqs(search_events(log, "codex")) == [reply["seq"]]  # author handle
    assert _seqs(search_events(log, "decision")) == [note["seq"]]  # kind
    assert _seqs(search_events(log, "migration", kinds=["decision"])) == [note["seq"]]  # case-insensitive
    first = search_events(log, "Migration", limit=1)
    second = search_events(log, "Migration", limit=1, offset=1)
    assert first["has_more"] is True and second["has_more"] is False
    assert sorted(_seqs(first) + _seqs(second)) == sorted([reply["seq"], note["seq"]])
    (hit,) = search_events(log, "läuft")["hits"]
    assert hit["snippet"] == f"部署 ok, Migration {HIGHLIGHT_OPEN}läuft{HIGHLIGHT_CLOSE}"
    assert {k: hit[k] for k in ("room_id", "room_title", "event_id", "kind", "author_seat")} == {
        "room_id": rid, "room_title": "Room", "event_id": reply["event_id"], "kind": "proposal", "author_seat": "codex"}
    assert isinstance(hit["created_at"], float)


def test_snippets_are_windows_with_every_match_highlighted(log, tmp_path):
    rid = _room(log, tmp_path)
    log.append_event(rid, author_seat="user", kind="question",
                     content="x" * 500 + " needle here and Needle there " + "y" * 500)
    (hit,) = search_events(log, "needle")["hits"]
    snippet = hit["snippet"]
    assert snippet.startswith("…") and snippet.endswith("…") and len(snippet) < 260
    assert snippet.count(HIGHLIGHT_OPEN) == 2 and f"{HIGHLIGHT_OPEN}Needle{HIGHLIGHT_CLOSE}" in snippet


# --------------------------------------------------------------------------- redaction and room rules


def test_a_secret_is_not_findable_by_its_raw_value(log, tmp_path):
    rid = _room(log, tmp_path)
    log.append_event(rid, author_seat="user", kind="question", content=f"my token is {SECRET} please rotate")
    assert search_events(log, SECRET)["hits"] == []
    assert search_events(log, SECRET[4:20])["hits"] == []
    (hit,) = search_events(log, "rotate")["hits"]
    assert SECRET not in hit["snippet"] and "<REDACTED>" in hit["snippet"]


def test_the_delete_barrier_hides_hits_and_refuses_a_room_search(log, tmp_path):
    rid = _room(log, tmp_path)
    other = _room(log, tmp_path, "Other")
    log.append_event(rid, author_seat="user", kind="question", content="barrier topaz")
    log.append_event(other, author_seat="user", kind="question", content="visible topaz")
    orch = ConcileOrchestrator(event_log=log)
    effect_id = orch.effects.open_barrier(rid)
    assert effect_id
    assert [h["room_id"] for h in search_events(log, "topaz")["hits"]] == [other]
    with pytest.raises(RoomDeletionRejected):
        search_events(log, "topaz", room_id=rid)
    assert orch.effects.lift_barrier(rid, effect_id)
    assert {h["room_id"] for h in search_events(log, "topaz")["hits"]} == {rid, other}
    assert [h["room_id"] for h in search_events(log, "topaz", room_id=other)["hits"]] == [other]


# --------------------------------------------------------------------------- dispatch


def _call(srv, arguments: dict) -> dict:
    reply = srv.handle_rpc({"jsonrpc": "2.0", "id": 7, "method": "tools/call",
                            "params": {"name": "concile_app_dispatch", "arguments": arguments}})
    return reply["result"]


def test_search_dispatch_action(log, tmp_path):
    rid = _room(log, tmp_path)
    log.append_event(rid, author_seat="user", kind="question", content="dispatchable garnet")
    srv = concile_server.ConcileServer(ConcileOrchestrator(event_log=log))
    result = _call(srv, {"action": "search", "query": "garnet"})
    data = result["structuredContent"]
    assert not result.get("isError") and data["action"] == "search" and len(data["hits"]) == 1
    assert data["highlight"] == {"open": HIGHLIGHT_OPEN, "close": HIGHLIGHT_CLOSE}
    assert len(_call(srv, {"action": "search", "query": "garnet", "room_id": rid})["structuredContent"]["hits"]) == 1
    refused = _call(srv, {"action": "search", "query": "garnet", "kinds": ["bogus"], "client_request_id": "req_5a_k"})
    assert refused["isError"] is True
    assert srv.orch.ledger.get_request("req_5a_k", scope_room_id=GLOBAL_REQUEST_SCOPE)["status"] == "failed"
    missing = _call(srv, {"action": "search", "query": "garnet", "room_id": "room_missing1"})
    assert missing["isError"] is True
    srv.set_draining(True)
    try:
        assert len(_call(srv, {"action": "search", "query": "garnet"})["structuredContent"]["hits"]) == 1
    finally:
        srv.set_draining(False)
