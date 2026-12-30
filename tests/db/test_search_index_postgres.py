"""What a chat search reads, and the online build of the two indexes that keep it low.

A search of several words also looks for prompts joined from several text blocks.
There are next to none, yet it read every message of every chat to learn that. And it
listed pieces of all chats, most of them of no use to the page. The answers themselves
are compared in ``test_chat_search_oracle_postgres``.
"""
# ruff: noqa: F811 - the imported fixtures are used by name
import json
from contextlib import closing

import psycopg2
import pytest
from psycopg2.extras import Json, RealDictCursor

from app.core.harness_reminders import _CLOSE_LINE, _OPEN_LINE
from app.db import base, history_indexing, search_index, sessions
from tests.db.postgres_harness import pg_schema, requires_real_pg  # noqa: F401
from tests.db.test_session_recall_postgres import PREFIX, _backfill_all, clean  # noqa: F401

pytestmark = requires_real_pg

CHATS, MESSAGES = 60, 20
REBUILD_TABLE = "fluid_session_nodes__rebuild"
NOTE = "\n" + _OPEN_LINE + "# Memory\nremembered" + _CLOSE_LINE


@pytest.fixture(autouse=True)
def without_indexes(clean):
    from app.db import recall_index_retirement

    def drop():
        with base.get_db() as conn:
            conn.cursor().execute(f"DROP INDEX IF EXISTS {', '.join(search_index._INDEXES)}")
            conn.cursor().execute(f"DROP TABLE IF EXISTS {REBUILD_TABLE}")

    drop()
    _backfill_all()
    assert recall_index_retirement.run_pass(seconds=10)
    yield
    drop()


def _autocommit():
    from app.core.config import settings

    conn = psycopg2.connect(**settings.get_database_connection(), cursor_factory=RealDictCursor)
    conn.autocommit = True
    return conn


def _write(*rows):
    """Native messages, each ``(chat, message)``."""
    with base.get_db() as conn:
        cur = conn.cursor()
        for number, (chat, message) in enumerate(rows):
            cur.execute("INSERT INTO sessions(id, sdk_session_id, title, status) VALUES (%s, %s, 'Untitled', 'active') "
                        "ON CONFLICT DO NOTHING", (PREFIX + chat,) * 2)
            cur.execute("INSERT INTO fluid_session_nodes(session_id, node_id, ts, message) VALUES (%s, %s, %s, %s)",
                        (PREFIX + chat, f"{chat}-{number}", number, Json(message)))


def _joined_prompt(*texts):
    return {"role": "user", "submitted_prompt": len("".join(texts)),
            "content": [{"kind": "text", "text": text} for text in (*texts, NOTE)]}


def _pages_read(query):
    """``{table: pages}`` of all statements of one search, stored-aside long values included."""
    pages = {}

    def add(node):
        children = node.get("Plans", [])
        table = node.get("Relation Name")
        if table:
            pages[table] = pages.get(table, 0) + node["Shared Hit Blocks"] + node["Shared Read Blocks"]
        for child in children:
            add(child)

    class Explaining(RealDictCursor):
        def execute(self, sql, params=None):
            if sql.lstrip().startswith(("SELECT", "WITH")) and "set_config" not in sql:
                super().execute("EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) " + sql, params)
                add(self.fetchone()["QUERY PLAN"][0]["Plan"])
            super().execute(sql, params)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(sessions, "get_cursor", lambda conn: conn._conn.cursor(cursor_factory=Explaining))
        rows, _ = sessions.search_sessions_paginated(query)
    return [row["id"] for row in rows], pages


def test_several_words_do_not_read_the_messages():
    # Each message is stored aside, as long ones are, and every prompt has a note behind it.
    noise = json.dumps([hash((n, "noise")) for n in range(900)])
    message = {"role": "user", "submitted_prompt": 11, "content": [{"kind": "text", "text": "a zebra ran" + NOTE}]}
    _write(*((f"chat{chat}", {**message, "provider_meta": {"blob": f"{chat}-{n}-{noise}"}})
             for chat in range(CHATS) for n in range(MESSAGES)))
    with closing(_autocommit()) as conn:
        conn.cursor().execute("VACUUM ANALYZE fluid_session_nodes")
        conn.cursor().execute("VACUUM ANALYZE session_recall_text")

    found, before = _pages_read("zebra qxwvk")
    assert found == [] and before["fluid_session_nodes"] > 10 * CHATS * MESSAGES  # correct while the index is missing

    assert search_index.run_pass() and search_index.ready()
    found, several = _pages_read("zebra qxwvk")
    assert found == [] and several.get("fluid_session_nodes", 0) <= 3 * CHATS, several  # looked up per chat
    found, one = _pages_read("qxwvk")
    assert found == [] and sum(several.values()) < sum(one.values()) + 5 * CHATS, (one, several)

    # One such prompt is found, and costs its own pages.
    _write(("joined", _joined_prompt("zebra qx", "wvk")))
    found, several = _pages_read("zebra qxwvk")
    assert found == [PREFIX + "joined"] and several["fluid_session_nodes"] <= 3 * CHATS, several


@pytest.mark.parametrize("query", ["zebra", "zebra crossing"])
def test_only_the_newest_chats_are_looked_up_when_they_fill_the_page(query):
    """The words are in every chat, and the two words are in every piece but not always together."""
    texts = ["crossing a zebra " + "x" * 700, "a zebra crossing " + "x" * 700]
    chats = 300
    _write(*((f"chat{chat:03}", {"role": "assistant", "content": [{"kind": "text", "text": texts[n % 2]}]})
             for chat in range(chats) for n in range(MESSAGES)))
    with closing(_autocommit()) as conn:
        cur = conn.cursor()
        cur.execute("UPDATE sessions SET updated_at = to_timestamp(right(id, 3)::int) WHERE id LIKE %s", (PREFIX + "%",))
        cur.execute("VACUUM ANALYZE session_recall_text")
        cur.execute("SELECT relpages FROM pg_class WHERE oid = 'session_recall_text'::regclass")
        table = cur.fetchone()["relpages"]

    newest = [f"{PREFIX}chat{chat:03}" for chat in reversed(range(chats))][:20]
    found, before = _pages_read(query)
    assert found == newest and before["session_recall_text"] > table * 0.9
    assert search_index.run_pass()
    found, after = _pages_read(query)
    assert found == newest and after["session_recall_text"] < table * 0.4, (table, before, after)


ODD = [None, 1, "text", [], [1], {}, {"content": None}, {"content": 5}, {"content": [None, 3, "x", [], {}]},
       {"content": {"kind": "text", "text": "one"}}, {"content": [[{"kind": "text", "text": "one"}]]},
       {"content": [{"kind": "text"}]}, {"content": [{"kind": "text", "text": None}]},
       {"content": [{"kind": "text", "text": {"a": 1}}]}, {"content": [{"kind": ["text"], "text": 7}]}]


def test_any_message_can_be_written_and_the_index_knows_the_right_ones():
    ends = [None, True, "4", [], {}, -1, 0, 0.5, 3, 4, 10 ** 30, -10 ** 30]
    assert search_index.run_pass()
    messages = [*ODD, *({"role": "user", "submitted_prompt": end, **(odd if isinstance(odd, dict) else {})}
                        for end in ends for odd in [*ODD, {"content": [{"kind": "text", "text": "one"}, {"kind": "text", "text": "two"}]}])]
    _write(*(("odd", message) for message in messages))
    with base.get_db() as conn:
        cur = conn.cursor()
        listed = {}
        for scan, other in (("seqscan", "indexscan"), ("indexscan", "seqscan")):
            cur.execute(f"SET LOCAL enable_{scan} = on; SET LOCAL enable_{other} = off; SET LOCAL enable_bitmapscan = off")
            sql = f"SELECT node_id FROM fluid_session_nodes WHERE {search_index.JOINED_PROMPT}"
            cur.execute("EXPLAIN " + sql)
            assert (search_index.JOINED_INDEX in str(cur.fetchall())) == (scan == "indexscan")
            cur.execute(sql)
            listed[scan] = {int(row["node_id"].split("-")[1]) for row in cur.fetchall()}
    assert listed["indexscan"] == listed["seqscan"]
    both = [n for n, m in enumerate(messages) if isinstance(m, dict) and str(m.get("content")).count("'two'")]
    assert [messages[n]["submitted_prompt"] for n in both if n in listed["indexscan"]] == [4, 10 ** 30]


def test_the_build_waits_while_the_table_is_rebuilt():
    """The rebuild copies the indexes it found at its start: a new one makes it start over."""
    def built():
        with base.get_db() as conn:
            return [name for name in search_index._INDEXES if history_indexing._valid(conn.cursor(), name)]

    def rebuild(begins):
        with base.get_db() as conn:
            conn.cursor().execute(f"CREATE TABLE {REBUILD_TABLE} (n int)" if begins
                                  else f"DROP TABLE {REBUILD_TABLE}")

    # One that begins between the first look and the lock counts too.
    online = history_indexing._online_cursor
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(history_indexing, "_online_cursor", lambda: rebuild(True) or online())
        assert search_index.run_pass() is False and built() == [search_index.SESSION_INDEX]  # another table's
        # With nothing else to build it does not even ask for the lock.
        patch.setattr(history_indexing, "_online_cursor", lambda: pytest.fail("no build is possible"))
        assert search_index.run_pass() is False and not search_index.ready()
    rebuild(False)
    assert search_index.run_pass() and search_index.ready()

    rebuild(True)  # nothing to build, so nothing to wait for
    assert search_index.run_pass()


def test_the_build_waits_its_turn_and_repairs_an_interrupted_one():
    from app.db.database import SCHEMA_INIT_LOCK_KEY

    _write(("joined", _joined_prompt("zebra ", "crossing")))
    with closing(_autocommit()) as conn, closing(_autocommit()) as writer:
        cur = conn.cursor()
        cur.execute("SELECT pg_advisory_lock(%s)", (SCHEMA_INIT_LOCK_KEY,))  # startup's own schema pass
        assert search_index.run_pass() is False
        cur.execute("SELECT pg_advisory_unlock(%s)", (SCHEMA_INIT_LOCK_KEY,))

        # A build that ends while it waits for an open transaction leaves an invalid index behind.
        writer.autocommit = False
        writer.cursor().execute("INSERT INTO fluid_session_nodes(session_id, node_id, ts, message) "
                                "VALUES (%s, 'open', 0, '{}')", (PREFIX + "open",))
        cur.execute("SET statement_timeout = '500ms'")
        with pytest.raises(psycopg2.errors.QueryCanceled):
            cur.execute(search_index._ddl(search_index.JOINED_INDEX))
        writer.commit()
    assert not search_index.ready()
    assert [row["id"] for row in sessions.search_sessions_paginated("zebra crossing")[0]] == [PREFIX + "joined"]
    assert search_index.run_pass() and search_index.ready()
    assert [row["id"] for row in sessions.search_sessions_paginated("zebra crossing")[0]] == [PREFIX + "joined"]
