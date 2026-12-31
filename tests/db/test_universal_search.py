import re
from unittest.mock import MagicMock, patch

import pytest

from app.db import history_indexing, session_recall, sessions


def _statements(search, *, deferred: bool, indexed: bool) -> list[tuple[str, object]]:
    """The statements ``search`` sends before ``search_index`` has built anything, without
    the look at the schema and the settings of the transaction."""
    cursor = MagicMock()
    # The search of messages always answers with a row: this one says that it saw all chats.
    cursor.fetchall.side_effect = lambda: [{"id": None, "ended_early": False}] if "ended_early" in captured[-1][0] else []
    captured: list[tuple[str, object]] = []
    cursor.execute.side_effect = lambda sql, params=(): captured.append((sql, params))

    def fetchone() -> dict | None:
        if captured[-1][0].startswith("SELECT column_name "):
            return {"column_name": "history_index_state"} if deferred else None
        return {"cnt": 0, "query": "50%_complete"}

    cursor.fetchone.side_effect = fetchone
    with patch.object(sessions, "get_db"), \
         patch.object(session_recall, "native_search_ready", return_value=indexed), \
         patch.object(session_recall, "stored_forms", return_value=({}, True)), \
         patch.object(history_indexing, "_valid", return_value=False), \
         patch.object(sessions, "get_cursor", return_value=cursor), \
         patch.object(sessions, "_instance_filter",
                      side_effect=lambda placeholder, _prefix: (f" AND s.instance_id = {placeholder}", ["install"])):
        search('50%_complete', project_id='project', api_user_id='owner')
    if captured[0][0].startswith("SET TRANSACTION "):  # allowed only before the first query
        assert captured.pop(0)[0] == "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"
    settings = [sql for sql, _ in captured if sql.startswith("SELECT set_config('jit', 'off', true) AS jit, ")]
    assert len(settings) == 1
    sent = []
    for sql, params in captured:
        if sql.startswith("SELECT column_name "):
            assert "information_schema.columns" in sql
            assert params[0] in ("fluid_session_nodes", "session_messages", "session_store_entries", "session_recall_text")
            assert params[1] == "history_index_state"
        elif sql not in settings:
            sent.append((sql, params))
    return sent


def _check_full_scan(sql: str, params: list, *, deferred: bool, indexed: bool) -> None:
    assert sql.count('%s') == len(params)
    assert sql.lstrip().startswith("WITH title_matches AS (")
    assert 's.sdk_session_id = n.session_id' in sql
    assert "n.message->>'role' IN ('user', 'assistant')" in sql
    assert "block->>'kind' = 'text'" in sql
    assert 'texts.content ILIKE %s' in sql
    assert ("r.body ILIKE %s" in sql) == indexed
    assert (f"r.part >= {session_recall.NATIVE_CAPPED_PART}" in sql) == indexed
    assert sql.count('AND s.instance_id = %s') == 4
    assert r'%50\%\_complete%' in params
    assert 'SELECT * FROM native_matches' in sql
    for state in (0, 2):
        assert (f"history_index_state = {state}" in sql) == deferred
    assert "history_index_state = 1" not in sql


@pytest.mark.parametrize("deferred", [False, True])
@pytest.mark.parametrize("indexed", [False, True])
def test_native_search_query_contract(deferred: bool, indexed: bool) -> None:
    (sql, params), = _statements(sessions.search_sessions, deferred=deferred, indexed=indexed)
    _check_full_scan(sql, params, deferred=deferred, indexed=indexed)
    assert 'AND project_id = %s' in sql
    assert 'AND api_user_id = %s' in sql


@pytest.mark.parametrize("deferred", [False, True])
def test_paginated_search_without_the_projection_reads_every_transcript(deferred: bool) -> None:
    (title_sql, _), (sql, params) = _statements(
        sessions.search_sessions_paginated, deferred=deferred, indexed=False)
    assert "FROM sessions s WHERE s.title ILIKE %(literal)s" in title_sql
    _check_full_scan(sql, params, deferred=deferred, indexed=False)
    assert sql.count('AND s.project_id = %s') == sql.count('AND s.api_user_id = %s') == 4


@pytest.mark.parametrize("deferred", [False, True])
def test_paginated_search_query_contract(deferred: bool) -> None:
    (title_sql, title_params), (lower_sql, _), (sql, params) = _statements(
        sessions.search_sessions_paginated, deferred=deferred, indexed=True)
    assert lower_sql == "SELECT lower(%s) AS query"
    for text, given in ((title_sql, title_params), (sql, params)):
        assert set(re.findall(r"%\((\w+)\)s", text)) <= set(given)
        assert "%s" not in text
        for column in ("instance_id", "project_id", "api_user_id"):
            assert text.count(f"AND s.{column} = ") == 1
        assert "COALESCE(s.status, 'active') <> 'failed'" in text
    assert params["literal"] == r'%50\%\_complete%'
    assert "n.message->>'role' IN ('user', 'assistant')" in sql
    for state in (0, 2):
        assert (f"history_index_state = {state}" in sql) == deferred
    # Only the pieces of Claude Code entries: an entry can be promoted before its pieces.
    waiting = re.findall(r"FROM (\w+) WHERE history_index_state = 1", sql)
    assert set(waiting) == ({"session_recall_text"} if deferred else set())


def test_literal_pattern_escapes_wildcards() -> None:
    assert sessions._search_literal_pattern(r'a_b%\c') == r'%a\_b\%\\c%'
