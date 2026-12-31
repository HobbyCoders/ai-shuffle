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
from app.db import base, history_indexing, search_index, session_recall, sessions
from tests.db.postgres_harness import build_search_indexes, pg_schema, requires_real_pg  # noqa: F401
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


def _executed(query, **filters):
    """The chats one search finds, and every node of the plans of all its statements."""
    nodes = []

    def add(node):
        nodes.append(node)
        for child in node.get("Plans", []):
            add(child)

    class Explaining(RealDictCursor):
        def execute(self, sql, params=None):
            if sql.lstrip(" \n(").startswith(("SELECT", "WITH")) and "set_config" not in sql:
                super().execute("EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) " + sql, params)
                add(self.fetchone()["QUERY PLAN"][0]["Plan"])
            super().execute(sql, params)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(sessions, "get_cursor", lambda conn: conn._conn.cursor(cursor_factory=Explaining))
        rows, _ = sessions.search_sessions_paginated(query, **filters)
    return [row["id"] for row in rows], nodes


def _pages_read(query, **filters):
    """``{table: pages}`` of all statements of one search, stored-aside long values and the
    indexes read for the table included."""
    found, nodes = _executed(query, **filters)
    pages = {}
    for node in nodes:
        table = node.get("Relation Name")
        if table:
            pages[table] = pages.get(table, 0) + node["Shared Hit Blocks"] + node["Shared Read Blocks"]
    return found, pages


def _settings_of(cur):
    cur.execute("SELECT pg_backend_pid() AS pid, current_setting('jit') AS jit, "
                "current_setting('effective_io_concurrency')::int AS read_ahead")
    row = cur.fetchone()
    return row["pid"], (row["jit"], row["read_ahead"])


@pytest.mark.parametrize("usual, during", [(1, 128), (0, 128), (300, 300)])
@pytest.mark.parametrize("search", [sessions.search_sessions, sessions.search_sessions_paginated])
def test_a_search_reads_ahead_and_its_connection_does_not_keep_that(monkeypatch, search, usual, during):
    _write(("one", {"role": "user", "content": [{"kind": "text", "text": "a zebra crossing"}]}))
    _backfill_all()
    with base.get_db() as conn:
        cur = base.get_cursor(conn)
        cur.execute("SELECT boot_val FROM pg_settings WHERE name = 'effective_io_concurrency'")
        if cur.fetchone()["boot_val"] == "0":
            pytest.skip("this PostgreSQL cannot read ahead")
    real, seen = sessions._search_settings, []

    def spy(cursor):
        cursor.execute("SELECT set_config('effective_io_concurrency', %s, false), set_config('jit', 'on', false)", (str(usual),))
        cursor.connection.commit()  # The connection's own values from here on.
        real(cursor)
        seen.append(_settings_of(cursor))

    monkeypatch.setattr(sessions, "_search_settings", spy)
    found = search("zebra crossing")
    assert [row["id"] for row in (found[0] if isinstance(found, tuple) else found)] == [PREFIX + "one"]
    (pid, settings), = seen
    assert settings == ("off", during)
    with base.get_db() as conn:
        cur = base.get_cursor(conn)
        assert _settings_of(cur) == (pid, ("on", usual))
        cur.execute("RESET effective_io_concurrency")
        cur.execute("RESET jit")


def test_a_system_that_cannot_read_ahead_is_not_asked_to():
    with base.get_db() as conn:
        cur = base.get_cursor(conn)
        # As PostgreSQL 16 reports it on Windows and macOS, where it refuses the 1000 it names.
        # A temporary table comes before the real view.
        cur.execute("CREATE TEMP TABLE pg_settings ON COMMIT DROP AS SELECT "
                    "'effective_io_concurrency' AS name, '0' AS setting, '0' AS boot_val, '1000' AS max_val")
        cur.execute("SET LOCAL effective_io_concurrency = 0")
        sessions._search_settings(cur)
        assert _settings_of(cur)[1] == ("off", 0)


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

    build_search_indexes()
    found, several = _pages_read("zebra qxwvk")
    assert found == [] and several.get("fluid_session_nodes", 0) <= 3 * CHATS, several  # looked up per chat
    found, one = _pages_read("qxwvk")
    assert found == []
    # Not ``sessions``: its pages are what earlier suites left in this database, read once more.
    for table in ("fluid_session_nodes", "session_store_entries", "session_messages", "session_recall_text"):
        assert several.get(table, 0) < one.get(table, 0) + 5 * CHATS, (table, one, several)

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
    build_search_indexes()
    found, after = _pages_read(query)
    assert found == newest and after["session_recall_text"] < table * 0.4, (table, before, after)


def test_a_page_that_fills_later_does_not_list_all_older_chats(monkeypatch):
    """Every fifth chat holds the phrase, so a hundred chats fill the page, and the newest five say
    so. Counted in chats: in a table this small the index is most of the pages."""
    chats, listed = 300, []
    _write(*((f"chat{chat:03}", {"role": "assistant", "content": [
                {"kind": "text", "text": "crossing a zebra" if chat % 5 else "a zebra crossing"}]})
             for chat in range(chats) for _ in range(3)))
    with closing(_autocommit()) as conn:
        cur = conn.cursor()
        cur.execute("UPDATE sessions SET updated_at = to_timestamp(right(id, 3)::int) WHERE id LIKE %s", (PREFIX + "%",))
        cur.execute("VACUUM ANALYZE session_recall_text")
    build_search_indexes()

    class Listing(RealDictCursor):
        def execute(self, sql, params=None):
            if "%(transcripts)s" in sql:
                listed.append([chat for chat in params["transcripts"] if chat])
            super().execute(sql, params)

    monkeypatch.setattr(sessions, "_SEARCH_BATCH_CHATS", (5, 400))
    monkeypatch.setattr(sessions, "get_cursor", lambda conn: conn._conn.cursor(cursor_factory=Listing))
    rows, _ = sessions.search_sessions_paginated("zebra crossing")
    assert [row["id"] for row in rows] == [f"{PREFIX}chat{chat:03}" for chat in reversed(range(0, chats, 5))][:20]
    assert 2 <= len(listed) <= 4 and sum(map(len, listed)) < chats * 0.7, [len(part) for part in listed]


@pytest.mark.parametrize("query", ["zebra", "zebra crossing"])
def test_more_batches_do_not_repeat_the_reads(monkeypatch, query):
    """Another project's Claude Code entries, messages and unfinished pieces are candidates. The
    searched project has none, so every batch is looked at, and none may list those again."""
    ours, theirs, project = 40, 30, PREFIX + "project"
    text = "a zebra crossing " + "x" * 700
    entry = {"type": "assistant", "message": {"content": [{"type": "text", "text": text}]}}
    with base.get_db() as conn:
        cur = conn.cursor()
        cur.execute("INSERT INTO projects(id, name, path) VALUES (%s, 'p', %s) ON CONFLICT DO NOTHING", (project,) * 2)
        cur.execute("INSERT INTO sessions(id, sdk_session_id, title, status, project_id) "
                    "SELECT %s || n, %s || n, 'Untitled', 'active', CASE WHEN n <= %s THEN %s END FROM generate_series(1, %s) n",
                    (PREFIX, PREFIX, ours, project, ours + theirs))
        cur.execute("INSERT INTO session_store_entries(project_key, session_id, entry) "
                    "SELECT 'p', %s || (%s + 1 + n %% %s), %s FROM generate_series(1, 3000) n",
                    (PREFIX, ours, theirs, Json(entry)))
        cur.execute("INSERT INTO session_messages(session_id, role, content) "
                    "SELECT %s || (%s + 1 + n %% %s), 'assistant', %s FROM generate_series(1, 3000) n",
                    (PREFIX, ours, theirs, text))
        # Still to be cut into pieces: a candidate of its chat, whatever it holds.
        cur.execute("INSERT INTO session_recall_text(source, session_id, row_key, part, ts, body) "
                    "SELECT 's', %s || (%s + 1 + n %% %s), 'unfinished' || n, %s, 0, %s FROM generate_series(1, 3000) n",
                    (PREFIX, ours, theirs, session_recall.PENDING, "y" * 700))
    try:
        build_search_indexes()
        with closing(_autocommit()) as conn:
            for table in ("session_store_entries", "session_messages", "session_recall_text"):
                conn.cursor().execute(f"VACUUM ANALYZE {table}")
        read = {}
        for size in (ours, 4):  # one batch, and ten
            monkeypatch.setattr(sessions, "_SEARCH_BATCH_CHATS", (size, size))
            found, read[size] = _pages_read(query, project_id=project)
            assert found == []
        for table in ("session_store_entries", "session_messages", "session_recall_text"):
            assert 0 < read[4][table] < 2 * read[ours][table], (table, read)
        assert len(_pages_read(query)[0]) == 20
    finally:
        with base.get_db() as conn:
            conn.cursor().execute("DELETE FROM sessions WHERE project_id = %s", (project,))
            conn.cursor().execute("DELETE FROM projects WHERE id = %s", (project,))


@pytest.mark.parametrize("holders", [0, 3])
@pytest.mark.parametrize("share", [2, 25])
def test_words_that_are_not_together_are_looked_up_a_few_times_only(monkeypatch, share, holders):
    """Every chat has both words and hardly one the phrase, so the page never fills: all batches
    are searched. The words are in half of the pieces, or in few."""
    chats, each = 200, 50
    texts = {0: "a zebra ran ", 1: "by the crossing "}
    _write(*((f"chat{chat:03}", {"role": "assistant", "content": [
                {"kind": "text", "text": texts.get((chat + n) % share, "nothing here ") + f"{chat} {n} " + "x" * 300}]})
             for chat in range(chats) for n in range(each)),
           *((f"chat{chat:03}", {"role": "assistant", "content": [{"kind": "text", "text": "a zebra crossing"}]})
             for chat in range(holders)))
    with closing(_autocommit()) as conn:
        cur = conn.cursor()
        cur.execute("UPDATE sessions SET updated_at = to_timestamp(right(id, 3)::int) WHERE id LIKE %s", (PREFIX + "%",))
        # Pieces that wait in the list of new ones would be read by every use of the index.
        cur.execute("VACUUM ANALYZE session_recall_text")
    build_search_indexes()

    read = {}
    for size in (chats, 5):  # one batch, and forty
        monkeypatch.setattr(sessions, "_SEARCH_BATCH_CHATS", (size, size))
        found, pages = _pages_read("zebra crossing")
        assert found == [f"{PREFIX}chat{chat:03}" for chat in reversed(range(holders))]
        read[size] = pages["session_recall_text"]
    assert 0 < read[5] <= 3 * read[chats], read


@pytest.mark.parametrize("message", [
    {"role": "user", "content": [{"kind": "toolresultblock", "content": [{"kind": "text", "text": "a zebra crossing"}]}]},
    _joined_prompt("zebra cross", "ed"),
], ids=["tool output", "joined prompts"])
def test_candidates_are_not_gone_through_again_for_every_chat(message):
    """Every chat has messages worth testing and none matches, so the page never fills."""
    chats, each = 300, 5
    _write(*((f"chat{chat:03}", message) for chat in range(chats) for _ in range(each)))
    with closing(_autocommit()) as conn:
        for table in ("fluid_session_nodes", "session_recall_text"):
            conn.cursor().execute(f"VACUUM ANALYZE {table}")
    build_search_indexes()

    found, nodes = _executed("zebra crossing")
    assert found == []
    # Not by alias: once a message was imported, the table is read in two halves.
    tested = sum(node["Actual Rows"] * node["Actual Loops"] for node in nodes
                 if node.get("Index Name") == "fluid_session_nodes_pkey")
    assert tested >= chats * each  # all are candidates
    scans = {}
    for node in nodes:
        if node["Node Type"] in ("CTE Scan", "Function Scan"):
            name = node.get("CTE Name") or node["Alias"]
            rows = (node["Actual Rows"] + node.get("Rows Removed by Filter", 0)) * node["Actual Loops"]
            scans[name] = scans.get(name, 0) + rows
    assert max(scans.values()) <= 10 * chats * each, scans


ODD = [None, 1, "text", [], [1], {}, {"content": None}, {"content": 5}, {"content": [None, 3, "x", [], {}]},
       {"content": {"kind": "text", "text": "one"}}, {"content": [[{"kind": "text", "text": "one"}]]},
       {"content": [{"kind": "text"}]}, {"content": [{"kind": "text", "text": None}]},
       {"content": [{"kind": "text", "text": {"a": 1}}]}, {"content": [{"kind": ["text"], "text": 7}]}]


def test_any_message_can_be_written_and_the_index_knows_the_right_ones():
    ends = [None, True, "4", [], {}, -1, 0, 0.5, 3, 4, 10 ** 30, -10 ** 30]
    build_search_indexes()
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


def test_a_set_up_outlasts_a_table_that_is_busy(monkeypatch):
    """``build_search_indexes`` goes on where the one pass of a set-up would have failed the test."""
    one_pass, passes = search_index.run_pass, []
    with closing(_autocommit()) as other:
        other.autocommit = False
        other.cursor().execute("LOCK TABLE session_recall_text IN SHARE UPDATE EXCLUSIVE MODE")  # as autovacuum does

        def run_pass():
            passes.append(one_pass())
            other.rollback()
            return passes[-1]

        monkeypatch.setattr(search_index, "run_pass", run_pass)
        build_search_indexes()
    assert passes[0] is False and passes[-1] is True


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
