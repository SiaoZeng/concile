"""Full-text search over room events (plan task 5A): query sanitizing, the `events_fts` query and snippets.

The index (`events_fts`, migration 007) is a contentless trigram FTS5 table over the redacted event text, the
author's seat handle and the event kind. This module turns a user's query into an FTS5 expression that cannot
carry operators (every term becomes a quoted string, so `OR`, `NOT`, `NEAR`, `*`, `^` and `column:` are literal
text), runs it under the room rules and builds highlighted snippets from the stored, redacted event text.

Rules:

* **Terms:** whitespace-separated words or `"quoted phrases"`; every term must occur (AND) as a case-insensitive
  substring of the text, the author handle or the kind. Terms of at least three characters use the trigram index;
  one- and two-character terms (e.g. a two-character Chinese word) are matched by a scan filter (case-insensitive
  for ASCII only).
* **Rooms:** hits of deleted rooms are gone with their events (the delete trigger), and hits of a room under its
  `room.delete` barrier are never returned; a search restricted to such a room is refused.
* **Redaction:** the index holds the text as it was redacted when it was stored, and every snippet is re-redacted
  with today's rules before it leaves the process, so the *text* a search returns never surfaces a secret. Which
  events are hits is decided by the index and, for one- and two-character terms, by a scan of the stored
  `events.content`: a row stored before a redaction rule existed still matches its raw value (a yes/no oracle
  for a guessed secret, never its text). After a redaction-rule change the operator runs
  `concile_server.py --maintenance --reredact-events`, which rewrites such rows (`events_fts_au` re-indexes
  them), so index, scan filter and snippets agree again.
* **Without FTS5** search raises `SearchUnavailable`; the index is created on the first search on a SQLite build
  that has FTS5 (`ensure_search_index`), and rebuilt there when a runtime without it left it incomplete.
"""

from __future__ import annotations

import re
import sqlite3
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple

from concile.i18n import t
from concile.log import get_logger
from concile.migrations_007_search import create_search_index, drop_search_index, fts5_supported, search_index_state
from concile.redaction import redact_text
from concile.turns.effects import check_room_barrier_locked

logger = get_logger(__name__)

MAX_QUERY_CHARS = 256
MAX_QUERY_TERMS = 16
MIN_INDEXED_TERM_CHARS = 3  # the trigram tokenizer indexes three-character windows
DEFAULT_LIMIT = 20
MAX_LIMIT = 100
MAX_OFFSET = 10_000
SNIPPET_CHARS = 200
SNIPPET_LEAD_CHARS = 60
HIGHLIGHT_OPEN = "\u0002"
HIGHLIGHT_CLOSE = "\u0003"
ELLIPSIS = "…"

_TERM_RE = re.compile(r'"([^"]*)"?|(\S+)')
# Edge characters of a bare word that are FTS5 query syntax (prefix `*`, initial-token `^`, groups) or quotes.
_BARE_EDGE = "*^()\"'"
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
# Barrier rule of `turns/effects.py` (`check_room_barrier_locked`) for every room a global search touches.
_NO_BARRIER = ("NOT EXISTS (SELECT 1 FROM effects f WHERE f.room_id = e.room_id AND f.seat_handle IS NULL "
               "AND f.status IN ('pending', 'running'))")


class SearchUnavailable(RuntimeError):
    """This SQLite build has no FTS5 (with `contentless_delete`); the message is localized."""


class SearchQueryError(ValueError):
    """The query has no searchable term or exceeds the limits; the message is localized."""


def parse_query(raw: str) -> Tuple[str, ...]:
    """The distinct search terms of `raw` (phrases keep their inner spaces); raises `SearchQueryError`."""
    text = str(raw or "")
    if len(text) > MAX_QUERY_CHARS:
        raise SearchQueryError(t("search.query_too_long", max_chars=MAX_QUERY_CHARS, max_terms=MAX_QUERY_TERMS))
    terms: List[str] = []
    for phrase, word in _TERM_RE.findall(_CONTROL_RE.sub(" ", text)):
        term = " ".join(phrase.split()) if phrase else word.strip(_BARE_EDGE)
        if term and term.lower() not in {x.lower() for x in terms}:
            terms.append(term)
    if not terms:
        raise SearchQueryError(t("search.query_empty"))
    if len(terms) > MAX_QUERY_TERMS:
        raise SearchQueryError(t("search.query_too_long", max_chars=MAX_QUERY_CHARS, max_terms=MAX_QUERY_TERMS))
    return tuple(terms)


def fts_expression(terms: Sequence[str]) -> str:
    """An FTS5 MATCH expression requiring every term as a literal string (no operator can be injected)."""
    return " ".join('"' + term.replace('"', '""') + '"' for term in terms)


def ensure_search_index(log: Any) -> None:
    """Make sure the complete index exists; raise `SearchUnavailable` on a SQLite build that cannot load it.

    Creates the index on first use when migration 007 ran without FTS5, and rebuilds an incomplete one (the table
    left behind by a runtime that could not load it and dropped its triggers, `disable_unloadable_search_index`):
    dropped and recreated with a full backfill in one write transaction.
    """
    if not fts5_supported():
        raise SearchUnavailable(t("search.unavailable", version=sqlite3.sqlite_version))
    with log._read() as conn:
        if search_index_state(conn) == "complete":
            return
    started = time.monotonic()
    with log._write() as conn:
        state = search_index_state(conn)
        if state == "complete":
            return
        if state == "partial":
            drop_search_index(conn)
        indexed = create_search_index(conn)
    logger.info("Search index %s: %d events indexed (%.0f ms).",
                "rebuilt (it was incomplete)" if state == "partial" else "created on first use", indexed,
                (time.monotonic() - started) * 1000.0)


def _snippet(content: str, terms: Sequence[str]) -> str:
    """A window of the redacted `content` around the first match, every match wrapped in the highlight markers."""
    text = redact_text(content).replace(HIGHLIGHT_OPEN, "").replace(HIGHLIGHT_CLOSE, "")
    pattern = re.compile("|".join(re.escape(x) for x in sorted(terms, key=len, reverse=True)), re.IGNORECASE)
    first = pattern.search(text)
    start = max(0, first.start() - SNIPPET_LEAD_CHARS) if first else 0
    end = min(len(text), start + SNIPPET_CHARS)
    if first and first.end() > end:
        end = min(len(text), first.end())
    window = pattern.sub(lambda m: HIGHLIGHT_OPEN + m.group(0) + HIGHLIGHT_CLOSE, text[start:end])
    return (ELLIPSIS if start > 0 else "") + window + (ELLIPSIS if end < len(text) else "")


def _query_sql(terms: Sequence[str], room_id: str, kinds: Sequence[str]) -> Tuple[str, List[Any]]:
    indexed = [x for x in terms if len(x) >= MIN_INDEXED_TERM_CHARS]
    short = [x.lower() for x in terms if len(x) < MIN_INDEXED_TERM_CHARS]
    params: List[Any] = []
    where: List[str] = [_NO_BARRIER]
    if indexed:
        source = "events_fts JOIN events e ON e.seq = events_fts.rowid"
        where.insert(0, "events_fts MATCH ?")
        params.append(fts_expression(indexed))
        order = "events_fts.rank, e.seq DESC"
    else:
        source, order = "events e", "e.seq DESC"
    for term in short:
        where.append("(instr(lower(e.content), ?) > 0 OR instr(lower(e.author_seat), ?) > 0 "
                     "OR instr(e.kind, ?) > 0)")
        params.extend((term, term, term))
    if room_id:
        where.append("e.room_id = ?")
        params.append(room_id)
    if kinds:
        where.append("e.kind IN (%s)" % ", ".join("?" for _ in kinds))
        params.extend(kinds)
    sql = ("SELECT e.seq, e.event_id, e.room_id, r.title, e.round_id, e.author_seat, e.kind, e.content, "
           f"e.created_at FROM {source} JOIN rooms r ON r.room_id = e.room_id WHERE {' AND '.join(where)} "
           f"ORDER BY {order} LIMIT ? OFFSET ?")
    return sql, params


def search_events(log: Any, query: str, *, room_id: str = "", kinds: Sequence[str] = (), limit: int = DEFAULT_LIMIT,
                  offset: int = 0, locale: Optional[str] = None) -> Dict[str, Any]:
    """One page of hits for `query` (best match first, then newest); `room_id`/`kinds` restrict the search.

    Raises `SearchQueryError`, `SearchUnavailable`, or `RoomDeletionRejected` for a room under its barrier.
    """
    terms = parse_query(query)
    limit = max(1, min(int(limit), MAX_LIMIT))
    offset = max(0, min(int(offset), MAX_OFFSET))
    ensure_search_index(log)
    sql, params = _query_sql(terms, room_id, kinds)
    with log._read() as conn:
        conn.execute("BEGIN")  # one snapshot for the barrier check and the hits
        if room_id:
            check_room_barrier_locked(conn, room_id, locale)
        rows = conn.execute(sql, (*params, limit + 1, offset)).fetchall()
        conn.execute("COMMIT")
    hits = [{
        "room_id": row[2], "room_title": row[3], "seq": int(row[0]), "event_id": row[1], "round_id": row[4],
        "author_seat": row[5], "kind": row[6], "created_at": row[8], "snippet": _snippet(str(row[7] or ""), terms),
    } for row in rows[:limit]]
    return {"query_terms": list(terms), "hits": hits, "has_more": len(rows) > limit, "limit": limit,
            "offset": offset, "highlight": {"open": HIGHLIGHT_OPEN, "close": HIGHLIGHT_CLOSE}}
