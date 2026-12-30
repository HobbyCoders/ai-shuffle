"""The two small indexes that keep a chat search from reading whole tables.

``JOINED_INDEX`` knows the prompts that search joins from several text blocks
(``sessions._search_joined_prompts``). A search of several words asks for them each
time. There are next to none, but only the message itself tells, so without an index
it reads the messages of every chat: gigabytes on a long history.

``SESSION_INDEX`` finds the search table's rows of a few chats. PostgreSQL combines it
with a word index, so a search looks its words up in the newest chats only. The table's
other indexes cannot do that: PostgreSQL does not combine two indexes that both rest on
``source = 'n'``.

They are only access paths. Search gives the same answer without them, so nothing
waits for the build, and an older build ignores them.
"""
from __future__ import annotations

import logging

import psycopg2

from app.db import history_indexing
from app.db.base import get_db

logger = logging.getLogger(__name__)
JOINED_INDEX = "idx_fluid_nodes_joined_prompts"
SESSION_INDEX = "idx_session_recall_text_session"

# A message whose typed prompt ends after its first text block. PostgreSQL uses the
# index only for a query that has these very conditions. Every write of a message
# evaluates them, so they must not fail on any JSON.
_BOUNDARY = "jsonb_typeof(message->'submitted_prompt') = 'number'"
JOINED_PROMPT = (
    f"{_BOUNDARY} AND CASE WHEN {_BOUNDARY} THEN (message->>'submitted_prompt')::numeric > COALESCE(length("
    "jsonb_path_query_first(message, '$.content[*] ? (@.kind == \"text\")')->>'text'), 0) END")
_INDEXES = {
    JOINED_INDEX: ("fluid_session_nodes", f"(session_id) WHERE {JOINED_PROMPT}"),
    SESSION_INDEX: ("session_recall_text", "(session_id)"),
}


def _ddl(name: str) -> str:
    table, definition = _INDEXES[name]
    return f"CREATE INDEX CONCURRENTLY {name} ON {table} {definition}"


def _missing(cursor) -> list[str]:
    return [name for name in _INDEXES if not history_indexing._valid(cursor, name)]


def _can_build(cursor, name: str) -> bool:
    """Its table is there and is not being rebuilt. A rebuild copies the table to
    ``<table>__rebuild`` with the indexes it found, and starts over when a new one appears."""
    table = _INDEXES[name][0]
    cursor.execute("SELECT to_regclass(%s) IS NOT NULL AND to_regclass(%s) IS NULL AS ok", (table, table + "__rebuild"))
    return bool(cursor.fetchone()["ok"])


def ready() -> bool:
    with get_db() as conn:
        return not _missing(conn.cursor())


def run_pass() -> bool:
    """Build online what is missing. False means retry on a later pass.

    Shares history indexing's and startup's schema advisory locks, so no two online
    DDL jobs meet. An interrupted build leaves an invalid index, which the next pass
    drops and builds again.
    """
    try:
        with get_db() as conn:
            cursor = conn.cursor()
            missing = _missing(cursor)
            if not any(_can_build(cursor, name) for name in missing):
                return not missing
        with history_indexing._online_cursor() as cur:
            if cur is None:
                return False
            cur.execute("SET lock_timeout = '250ms'")
            for name in _missing(cur):
                if _can_build(cur, name):  # asked again under the lock: a rebuild may have begun
                    table = _INDEXES[name][0]
                    history_indexing._concurrent_ddl(cur, table, f"DROP INDEX CONCURRENTLY IF EXISTS {name}")
                    history_indexing._concurrent_ddl(cur, table, _ddl(name))
                    logger.info("Built %s", name)
            return not _missing(cur)
    except psycopg2.Error:
        logger.info("Search index pass deferred; will retry", exc_info=True)
        return False
