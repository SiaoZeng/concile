"""The single event writer (plan task 5F, part 1): every `events` row goes through `event_log_write.insert_event`,
which redacts content and metadata, so copies of legacy rows (room forks) are stored and indexed redacted."""

from __future__ import annotations

import ast
import json
import re
import sqlite3
import sys
import time
from contextlib import closing
from pathlib import Path
from typing import Iterator, List, Tuple

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
from concile import room_io
from concile.event_log import EventLog
from concile.event_log_write import MAX_EVENT_CHARS, clean_event_content, insert_event
from concile.migrations_007_search import fts5_supported
from concile.redaction import redact_text
from concile.search import search_events

LEGACY_SECRET = "sk-ant-api03-" + "r8Q" * 16  # an Anthropic key shape that `redact_text` replaces
LEGACY_TEXT = f"old key {LEGACY_SECRET} in a legacy row"

WRITER = REPO / "concile" / "event_log_write.py"
SOURCE_ROOTS = ("concile", "concile_server.py", "plugins", "scripts")

# A statement that writes `events` rows (not `events_fts`): INSERT/REPLACE INTO events, UPDATE events.
_EVENTS_WRITE_RE = re.compile(
    r"\b(?:INSERT\s+(?:OR\s+\w+\s+)?INTO|REPLACE\s+INTO|UPDATE(?:\s+OR\s+\w+)?)\s+[\"'`\[]?events\b(?!_)", re.I)
# An INSERT whose table name is computed (`f"INSERT INTO {table} ..."`) and so could target `events`.
_DYNAMIC_INSERT_RE = re.compile(r"\bINSERT\s+(?:OR\s+\w+\s+)?INTO\s+[\"'`\[]?\{\}", re.I)
# Every dynamic-table writer, with why it is no unredacted event writer. A new one must be reviewed and listed.
DYNAMIC_INSERTS = {
    # Room import: the `events` collection maps `content` to kind `text` and `metadata_json` to `json:object`,
    # both redacted by `_import_value` (checked below and in tests/test_concile_room_io.py).
    "concile/room_io.py",
    # The 12-step table rebuild of a migration copies already stored rows inside their own table; no new text.
    "concile/db_schema.py",
}


def _python_files() -> Iterator[Path]:
    for root in SOURCE_ROOTS:
        path = REPO / root
        if path.is_file():
            yield path
        else:
            yield from sorted(p for p in path.rglob("*.py") if "node_modules" not in p.parts)


def _docstring_ids(tree: ast.AST) -> set:
    ids = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) and node.body:
            first = node.body[0]
            if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant):
                ids.add(id(first.value))
    return ids


def _sql_strings(path: Path) -> List[Tuple[int, str]]:
    """Every string literal of `path` outside docstrings; an f-string's formatted parts become `{}`."""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    docstrings = _docstring_ids(tree)
    in_fstring = {id(v) for node in ast.walk(tree) if isinstance(node, ast.JoinedStr) for v in node.values}
    found: List[Tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.JoinedStr):
            text = "".join(v.value if isinstance(v, ast.Constant) and isinstance(v.value, str) else "{}"
                           for v in node.values)
            found.append((node.lineno, text))
        elif (isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docstrings
              and id(node) not in in_fstring):
            found.append((node.lineno, node.value))
    return found


# The functions of the writer allowed to write `events`, with the statements they own. `reredact_event_rows` is the
# one in-place rewrite: explicit, user-triggered maintenance (`--maintenance --reredact-events`) that applies
# today's redaction to legacy rows; stored history is rewritten only by that opt-in command, never by a write path.
WRITER_STATEMENTS = {"insert_event": ["INSERT"], "reredact_event_rows": ["UPDATE", "UPDATE"]}


def _writer_statement_owners(path: Path = WRITER) -> dict:
    """{function: [verb, ...]} for every events write in the writer; a module constant counts for its one user."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    docstrings = _docstring_ids(tree)
    functions = [stmt for stmt in tree.body if isinstance(stmt, ast.FunctionDef)]
    owners: dict = {}
    for stmt in tree.body:
        if isinstance(stmt, ast.FunctionDef):
            owner = stmt.name
        elif isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name):
            users = [fn.name for fn in functions if any(isinstance(node, ast.Name) and node.id == stmt.targets[0].id
                                                        for node in ast.walk(fn))]
            assert len(users) <= 1, f"{stmt.targets[0].id} is used by {users}"
            owner = users[0] if users else stmt.targets[0].id
        else:
            owner = f"<module line {stmt.lineno}>"
        for node in ast.walk(stmt):
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docstrings:
                match = _EVENTS_WRITE_RE.search(node.value)
                if match:
                    owners.setdefault(owner, []).append(match.group(0).split()[0].upper())
    return owners


def test_insert_event_is_the_only_events_writer():
    outside = []
    for path in _python_files():
        rel = path.relative_to(REPO).as_posix()
        for line, text in _sql_strings(path):
            if _EVENTS_WRITE_RE.search(text) and path != WRITER:
                outside.append(f"{rel}:{line}")
    assert outside == [], f"raw events writes outside concile/event_log_write.py: {outside}"
    assert _writer_statement_owners() == WRITER_STATEMENTS


def test_writer_guard_refuses_any_other_update_of_events(tmp_path):
    allowed = (
        '_INSERT = "INSERT INTO events (a) VALUES (?)"\n'
        "def insert_event(conn):\n    conn.execute(_INSERT)\n"
        "def reredact_event_rows(conn):\n"
        '    conn.execute("UPDATE events SET content = ? WHERE seq = ?")\n'
        '    conn.execute("UPDATE events SET metadata_json = ? WHERE seq = ?")\n'
    )
    module = tmp_path / "writer.py"
    module.write_text(allowed, encoding="utf-8")
    assert _writer_statement_owners(module) == WRITER_STATEMENTS
    for rogue in ('def touch(conn):\n    conn.execute("UPDATE events SET kind = ?")\n',
                  '_FIX = "UPDATE OR IGNORE events SET content = ?"\ndef fix(conn):\n    conn.execute(_FIX)\n',
                  'def insert_event2(conn):\n    conn.execute(_INSERT)\n'):
        module.write_text(allowed + rogue, encoding="utf-8")
        with pytest.raises(AssertionError):
            assert _writer_statement_owners(module) == WRITER_STATEMENTS


def test_reredact_event_rows_is_reached_only_from_the_maintenance_command():
    callers = set()
    for path in _python_files():
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and getattr(node.func, "id", getattr(node.func, "attr", "")) == \
                    "reredact_event_rows":
                callers.add(path.relative_to(REPO).as_posix())
    assert callers == {"concile/db_maintenance.py"}


def test_dynamic_table_inserts_are_reviewed():
    dynamic = {path.relative_to(REPO).as_posix() for path in _python_files()
               for _line, text in _sql_strings(path) if _DYNAMIC_INSERT_RE.search(text)}
    assert dynamic <= DYNAMIC_INSERTS, f"unreviewed dynamic-table INSERT in {sorted(dynamic - DYNAMIC_INSERTS)}"
    events = next(coll for coll in room_io.COLLECTIONS if coll.table == "events")
    kinds = {column: kind for _key, column, kind in events.fields}
    assert kinds["content"] == "text" and kinds["metadata_json"].startswith("json:")
    assert kinds["target_seats_json"].startswith("json:")


def test_guard_patterns_match_the_shapes_they_must_catch():
    for sql in ("INSERT INTO events (a) VALUES (?)", 'insert or replace into "events" (a)', "REPLACE INTO events",
                "UPDATE events SET content = ?", "update or ignore events set content = ?"):
        assert _EVENTS_WRITE_RE.search(sql), sql
    for sql in ("INSERT INTO events_fts(rowid) VALUES (?)", "DELETE FROM events WHERE seq = ?",
                "SELECT * FROM events", "UPDATE rooms SET updated_at = ?"):
        assert not _EVENTS_WRITE_RE.search(sql), sql
    assert _DYNAMIC_INSERT_RE.search("INSERT INTO {} (a) VALUES (?)")


# --------------------------------------------------------------------------- the writer


@pytest.fixture
def log(tmp_path):
    with closing(EventLog(tmp_path / "concile.db")) as event_log:
        yield event_log


def test_insert_event_redacts_content_and_metadata(log, tmp_path):
    rid = log.create_room(title="W", workspace_path=str(tmp_path))["room_id"]
    with log._write() as conn:
        seq, eid = insert_event(conn, room_id=rid, author_seat="user", kind="question", content=LEGACY_TEXT,
                                metadata={"api_key": "plain-value", "note": LEGACY_SECRET}, created_at=time.time())
        row = conn.execute("SELECT event_id, content, metadata_json FROM events WHERE seq = ?", (seq,)).fetchone()
    assert row[0] == eid and eid.startswith("evt_")
    assert LEGACY_SECRET not in row[1] and row[1] == redact_text(LEGACY_TEXT)
    assert LEGACY_SECRET not in row[2] and "plain-value" not in row[2]


def test_clean_event_content_is_idempotent_and_capped():
    long_text = f"{LEGACY_SECRET} " + "x" * (MAX_EVENT_CHARS + 10)
    once = clean_event_content(long_text)
    assert len(once) <= MAX_EVENT_CHARS and LEGACY_SECRET not in once
    assert clean_event_content(once) == once
    assert clean_event_content(LEGACY_TEXT) == clean_event_content(clean_event_content(LEGACY_TEXT))


# --------------------------------------------------------------------------- room fork of a legacy row


def _legacy_room(log: EventLog, tmp_path: Path) -> Tuple[str, int]:
    """A room with a normal event and a row a pre-redaction writer stored raw (written directly, as it was)."""
    rid = log.create_room(title="Legacy", workspace_path=str(tmp_path))["room_id"]
    log.append_event(rid, author_seat="user", kind="question", content="Wie steht der Fork-Test?")
    with log._write() as conn:
        cur = conn.execute(
            "INSERT INTO events (event_id, room_id, author_seat, kind, content, metadata_json, created_at) "
            "VALUES ('evt_legacy5f01', ?, 'claude', 'proposal', ?, ?, ?)",
            (rid, LEGACY_TEXT, json.dumps({"token": "raw-legacy-value", "note": LEGACY_SECRET}), time.time()))
    return rid, int(cur.lastrowid)


def test_fork_redacts_a_legacy_row_and_keeps_the_source(log, tmp_path):
    rid, legacy_seq = _legacy_room(log, tmp_path)
    forked = log.fork_room(rid)["room_id"]
    copies = log.list_events(forked)
    assert [ev["kind"] for ev in copies] == ["question", "proposal"]
    copy = copies[-1]
    assert LEGACY_SECRET not in copy["content"] and copy["content"] == redact_text(LEGACY_TEXT)
    assert "in a legacy row" in copy["content"]
    dumped = json.dumps(copy["metadata"])
    assert LEGACY_SECRET not in dumped and "raw-legacy-value" not in dumped
    with log._read() as conn:
        source = conn.execute("SELECT content, metadata_json FROM events WHERE seq = ?", (legacy_seq,)).fetchone()
    assert source[0] == LEGACY_TEXT  # the stored history is not rewritten
    assert json.loads(source[1]) == {"token": "raw-legacy-value", "note": LEGACY_SECRET}


@pytest.mark.skipif(not fts5_supported(), reason="this SQLite build has no FTS5 contentless_delete")
def test_fork_copy_of_a_legacy_row_is_not_findable_by_the_raw_secret(log, tmp_path):
    rid, _legacy_seq = _legacy_room(log, tmp_path)
    forked = log.fork_room(rid)["room_id"]
    with log._read() as conn:
        copy_seq = conn.execute("SELECT seq FROM events WHERE room_id = ? AND kind = 'proposal'",
                                (forked,)).fetchone()[0]
        raw_hits = {row[0] for row in conn.execute(
            "SELECT rowid FROM events_fts WHERE events_fts MATCH ?", (f'"{LEGACY_SECRET}"',))}
    assert copy_seq not in raw_hits  # the copy was indexed from its redacted content
    hits = search_events(log, LEGACY_SECRET)["hits"]
    assert forked not in {hit["room_id"] for hit in hits}
    assert {hit["room_id"] for hit in search_events(log, "legacy row")["hits"]} >= {forked}
    assert all(LEGACY_SECRET not in hit["snippet"] for hit in search_events(log, "legacy row")["hits"])


def test_migration_and_checkpoint_writers_store_through_insert_event():
    """The schedule-zone notice (migration 003) and the terminal checkpoint (coalescer) call `insert_event`."""
    for rel in ("concile/migrations_003_schedules.py", "concile/turns/coalescer.py", "concile/event_log_rooms.py"):
        tree = ast.parse((REPO / rel).read_text(encoding="utf-8"))
        calls = [node for node in ast.walk(tree) if isinstance(node, ast.Call)
                 and isinstance(node.func, ast.Name) and node.func.id == "insert_event"]
        assert calls, rel


def test_sqlite_connection_type_is_what_insert_event_expects(tmp_path):
    with closing(sqlite3.connect(tmp_path / "plain.db")) as conn:
        conn.execute("CREATE TABLE events (seq INTEGER PRIMARY KEY AUTOINCREMENT, event_id TEXT, room_id TEXT, "
                     "round_id TEXT, author_seat TEXT, kind TEXT, target_seats_json TEXT, content TEXT, "
                     "metadata_json TEXT, created_at REAL)")
        seq, _eid = insert_event(conn, room_id="room_x", author_seat="user", kind="question", content="hi",
                                 target_seats=("codex",), created_at=1.0)
        assert conn.execute("SELECT target_seats_json, content FROM events WHERE seq = ?", (seq,)).fetchone() == (
            '["codex"]', "hi")
