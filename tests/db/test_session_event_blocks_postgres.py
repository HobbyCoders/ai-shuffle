"""Packed display events on PostgreSQL: the corpus of ``session_event_cases``, the
guard trigger, search, an upgrade, a killed packer and concurrent writers."""
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import signal
import subprocess
import sys
import threading

import psycopg2
import pytest

from app.db import base, event_blocks, session_event_store as store, session_events, session_recall
from tests.db import session_event_cases as cases
from tests.db.postgres_harness import pg_schema, requires_real_pg  # noqa: F401
from tests.db.session_event_cases import CHAT

pytestmark = requires_real_pg
ROOT = Path(__file__).resolve().parents[2]


def sql(statement, params=()):
    with base.get_db() as conn:
        cur = conn.cursor()
        cur.execute(statement, params)
        return [dict(row) for row in cur.fetchall()] if cur.description else []


def _wipe():
    for table in ("session_event_blocks", "session_event_pack_marks", "session_events", "session_event_counters", "turns", "sync_records",
                  "sync_ops", "sessions", "projects", "session_recall_text", "session_recall_backfill"):
        sql(f"DELETE FROM {table} WHERE TRUE")


@pytest.fixture(autouse=True)
def chat(monkeypatch):
    with base.get_db() as conn:
        assert session_recall.install_objects(conn.cursor())
    assert session_recall.install_triggers()
    with base.get_db() as conn:
        store.create_schema(conn.cursor())
    _wipe()
    cases.small_blocks(monkeypatch)
    cases.seed()
    yield
    _wipe()


def ranges():
    with base.get_db() as conn:
        return store.ranges(conn.cursor(), CHAT)


# ─── Same answers ────────────────────────────────────────────────────────────

@pytest.mark.parametrize("zone", ["UTC", "America/New_York", "<+0330>-03:30"])
def test_every_reader_gives_the_same_for_rows_and_blocks(zone, monkeypatch):
    real = base.get_connection

    def connection():
        conn = real()
        conn.cursor().execute("SELECT set_config('TimeZone', %s, false)", (zone,))
        return conn

    monkeypatch.setattr(base, "get_connection", connection)
    before, rows = cases.snapshot(), cases.raw_rows()
    packed = cases.pack()
    live, in_blocks = cases.counts()
    assert packed["blocks"] > 3 and in_blocks > 100 and live + in_blocks == len(rows)
    after = cases.snapshot()
    for name in before:
        assert after[name] == before[name], name
    assert [str(row["created_at"]) for row in after["store.read"]] == [
        str(row["created_at"]) for row in before["store.read"]]
    with base.get_db() as conn:
        store.unpack(conn.cursor(), CHAT, ranges()[1][0])
    assert cases.snapshot() == before
    cases.unpack_all()
    assert cases.raw_rows() == rows and ranges() == []


def test_unusual_content_comes_back_exactly():
    odd = [{"n": 12345678901234567890123, "f": 1.10, "e": 1e300, "z": -0.0},
           {"text": "tab\t nul-escape \\u0000 quote\" ünï 🌱\u2028\u2029"}, {"text": ""}, [], "plain", 5, None, True,
           {"text": "x" * 200_000}, {"b": 1, "aa": 2, "a": {"z": [None, {}]}}]
    session_events.append_events(CHAT, [{"id": f"odd-{at}", "type": "system.note", "payload": {"v": value}}
                                        for at, value in enumerate(odd)])
    sql("UPDATE session_events SET payload = '1.500'::jsonb, created_at = '2026-03-01 00:00:00.000001+00' "
        "WHERE id = 'odd-3'")
    sql("UPDATE session_events SET turn_id = E'line\\nbreak', run_id = '' WHERE id = 'odd-4'")
    sql("UPDATE sessions SET updated_at = '2026-01-01' WHERE id = %s", (CHAT,))
    rows, read = cases.raw_rows(), session_events.get_events(CHAT, 0, 1000)
    assert cases.pack()["blocks"]
    assert session_events.get_events(CHAT, 0, 1000) == read
    cases.unpack_all()
    assert cases.raw_rows() == rows


# ─── The guard ───────────────────────────────────────────────────────────────

def test_a_write_inside_a_packed_range_is_refused():
    cases.pack()
    (first, last), live = ranges()[0], cases.raw_rows()[-1]
    for statement, params in (
            ("INSERT INTO session_events (id, session_id, seq, event_type) VALUES ('x', %s, %s, 'system.note')",
             (CHAT, first + 1)),
            ("INSERT INTO session_events (id, session_id, seq, event_type) VALUES ('x', %s, %s, 'system.note')",
             (CHAT, last)),
            ("UPDATE session_events SET seq = %s WHERE id = %s", (first, live["id"]))):
        with pytest.raises(psycopg2.Error, match="packed range") as refused:
            sql(statement, params)
        assert refused.value.pgcode == store.REFUSED
    # Outside the range, and in another chat with the same numbers, nothing changes.
    sql("INSERT INTO session_events (id, session_id, seq, event_type) VALUES ('x', 'other', %s, 'system.note')",
        (first,))
    sql("UPDATE session_events SET command_id = 'c' WHERE id = %s", (live["id"],))
    # The flag ends with the transaction that set it.
    with base.get_db() as conn:
        cur = conn.cursor()
        store.unpack(cur, CHAT, first)
        cur.execute("SELECT current_setting(%s, true) AS flag", (store.FLAG,))
        assert not cur.fetchone()["flag"]


# ─── Upgrade ─────────────────────────────────────────────────────────────────

def test_an_existing_install_gains_the_blocks_and_their_guard():
    from app.db import database

    before = cases.snapshot()
    with base.get_db() as conn:
        cur = conn.cursor()
        cur.execute(f"DROP TRIGGER {store.GUARD} ON session_events")
        cur.execute("DROP FUNCTION session_events_packed_guard()")
        cur.execute("DROP TABLE session_event_blocks")
        # The projection's trigger as the version before packing made it.
        cur.execute("SELECT pg_get_functiondef('session_recall_events_sync()'::regprocedure) AS body")
        body = cur.fetchone()["body"]
        start = body.index("IF TG_OP = 'DELETE' AND current_setting(")
        cur.execute(body[:start] + body[body.index("END IF;", start) + len("END IF;"):])
        assert not session_recall.keeps_text_of_packed_events(cur)
        cur.execute("DELETE FROM system_settings WHERE key = %s", (database.MIGRATIONS_FINGERPRINT_KEY,))
        cur.execute("SELECT version FROM schema_version")
        assert cur.fetchone()["version"] == database.SCHEMA_VERSION  # So the bootstrap is not replayed.
        assert not store.ready_to_pack(cur)
    texts = sql("SELECT * FROM session_recall_text ORDER BY row_key, part")
    database.init_database()
    with base.get_db() as conn:
        assert store.ready_to_pack(conn.cursor())
    assert cases.snapshot() == before
    assert cases.pack()["blocks"] and cases.snapshot() == before
    assert sql("SELECT * FROM session_recall_text ORDER BY row_key, part") == texts


def test_an_edit_of_the_guard_alone_reaches_an_existing_install(monkeypatch):
    """``init_database`` skips the pass while the stored fingerprint is this build's."""
    from app.db import database

    original, mine = database.Path.read_bytes, database.Path(store.__file__)
    with monkeypatch.context() as patched:
        patched.setattr(database.Path, "read_bytes",
                        lambda path: b"previous build" if path == mine else original(path))
        previous = database.migrations_fingerprint()
    database.init_database()
    guard = "SELECT prosrc FROM pg_proc WHERE oid = 'session_events_packed_guard()'::regprocedure"
    [current] = sql(guard)
    older = current["prosrc"].replace(store.REFUSED, "55000")
    assert older != current["prosrc"]
    with base.get_db() as conn:
        conn.cursor().execute("CREATE OR REPLACE FUNCTION session_events_packed_guard() RETURNS trigger "
                              f"LANGUAGE plpgsql AS $fn${older}$fn$")
    sql("UPDATE system_settings SET value = %s WHERE key = %s", (previous, database.MIGRATIONS_FINGERPRINT_KEY))
    database.init_database()  # The upgrade boot.
    assert sql(guard) == [current]


def test_a_new_database_has_the_blocks_and_their_guard():
    from app.db.schema_postgres import create_postgres_schema

    with base.get_db() as conn:
        cur = conn.cursor()
        cur.execute(f"DROP TRIGGER {store.GUARD} ON session_events")
        cur.execute("DROP TABLE session_event_blocks")
        create_postgres_schema(cur)
        assert store.ready_to_pack(cur)


def test_a_packed_chat_opens_through_the_whole_fold_with_the_same_pages():
    from app.api.sessions_helpers import load_event_message_window, load_event_messages

    sql("DELETE FROM session_events WHERE event_type = 'transcript.rewound'")

    def pages():
        whole, present = load_event_messages(CHAT)
        assert present
        found, before = [], None
        while True:
            window = load_event_message_window(CHAT, limit=7, before_seq=before)
            if window is None:
                return whole, None
            found = window[0] + found
            before = window[1]["next_before_seq"]
            if before is None:
                return whole, found

    whole, windowed = pages()
    assert [message["id"] for message in windowed] == [message["id"] for message in whole]
    cases.pack()
    assert pages() == (whole, None)


# ─── Through the public functions ────────────────────────────────────────────

def _left(session_id):
    return [sql(f"SELECT COUNT(*) AS n FROM {table} WHERE session_id = %s", (session_id,))[0]["n"]
            for table in ("session_events", "session_event_blocks", "session_recall_text")]


@pytest.mark.parametrize("way", ["delete", "clear", "project removal"])
@pytest.mark.parametrize("blocks", ["none", "whole", "damaged"])
async def test_a_chat_goes_here_whatever_its_blocks_are_like(way, blocks, tmp_path, monkeypatch):
    """These are registered mutations (``app.core.resource_sync``): the store
    gets their wrapped cursor."""
    from unittest.mock import AsyncMock

    from fastapi import BackgroundTasks

    from app.core import project_removal
    from app.db import database

    monkeypatch.setattr("app.core.browser_runtime.close_session", AsyncMock())
    after = "chat-unpacked"  # A removal takes the chats in the order of their ids.
    cases.add_chat(after, "ses_unpacked")
    session_events.append_events(after, [{"type": "message.user", "payload": {"content": "healthy"}}] * 3)
    if blocks != "none":
        assert cases.pack()["blocks"] > 1
    if blocks == "damaged":  # The last block claims the last event, which is a row.
        sql("UPDATE session_event_blocks SET last_seq = (SELECT MAX(seq) FROM session_events WHERE session_id = %s) "
            "WHERE session_id = %s AND first_seq = (SELECT MAX(first_seq) FROM session_event_blocks)", (CHAT, CHAT))
    held = _left(CHAT)
    assert held[0] and bool(held[1]) == (blocks != "none") and held[2] and _left(after)[2]
    if way == "project removal":
        database.create_project("proj", "Proj", None, str(tmp_path))
        sql("UPDATE sessions SET project_id = 'proj' WHERE id IN (%s, %s)", (CHAT, after))
        removed = await project_removal.remove_projects(["proj"], BackgroundTasks())
        assert removed == {"removed": ["proj"], "kept": [], "chats_removed": 2}
    else:
        for session_id in (CHAT, after):
            (database.delete_session if way == "delete" else database.clear_session_conversation)(session_id)
    assert _left(CHAT) == _left(after) == [0, 0, 0]
    assert bool(database.get_session(CHAT)) == bool(database.get_session(after)) == (way == "clear")


@pytest.mark.parametrize("zone", ["UTC", "America/New_York", "<+0330>-03:30"])
@pytest.mark.parametrize("what", ["read", "by id", "schema", "unpack", "versions", "order", "ids"])
def test_a_wrapped_cursor_gets_what_a_plain_one_does(what, zone):
    from app.core.resource_sync import _Cursor

    event = cases.raw_rows()[30]
    cases.pack()

    def ids_asked(cur):
        return store._with_hash(cur, [event["id"]])[0]

    def unpacked(cur):
        store.make_writable(cur, CHAT)
        cur.execute("SELECT id, seq, payload FROM session_events WHERE session_id = %s ORDER BY seq", (CHAT,))
        return [dict(row) for row in cur.fetchall()]

    def locked(cur):
        store.forget_versions(cur)
        cur.execute("SELECT COUNT(*) AS n FROM pg_locks WHERE relation = 'session_event_blocks'::regclass "
                    "AND mode = 'ExclusiveLock' AND pid = pg_backend_pid()")
        return cur.fetchone()["n"]

    act = {"read": lambda cur: store.read(cur, CHAT), "by id": lambda cur: store.by_id(cur, CHAT, [event["id"]]),
           "schema": lambda cur: (store.table_exists(cur, store.BLOCKS), store._stored_columns(cur),
                                  store.ready_to_pack(cur)),
           "unpack": unpacked, "versions": locked, "ids": ids_asked,
           "order": lambda cur: store._in_order(cur, ["b|2", "B|1", "a|10", "a|9"], None, 9)}[what]
    seen = []
    for wrap in (lambda cur: cur, lambda cur: _Cursor(cur, [False])):
        with pytest.raises(ZeroDivisionError), base.get_db() as conn:
            cur = conn.cursor()
            cur.execute("SELECT set_config('TimeZone', %s, true)", (zone,))
            seen.append(repr(act(wrap(cur))))  # An offset shows in it, though the moment is equal.
            1 / 0  # Rolled back.
    assert seen[0] == seen[1] and len(seen[0]) > 0


# ─── Search ──────────────────────────────────────────────────────────────────

@pytest.fixture
def search(monkeypatch):
    from app.core.provider import fluid_pg_store

    monkeypatch.setattr(fluid_pg_store, "_my_device_id", lambda: "this-device")
    monkeypatch.setattr(fluid_pg_store, "_worker_name", lambda _: "Peer")
    # Only a peer's chat is searched in its events; ours in the engine's own log.
    sql("UPDATE sessions SET owner_device_id = 'peer', sdk_session_id = NULL WHERE id = %s", (CHAT,))
    session_events.append_events(CHAT, [
        {"type": "message.user", "payload": {"content": "never sent zebra", "not_sent": True}},
        {"type": "assistant.text_delta", "payload": {"text": "zebra cut short"}},
        {"type": "system.note", "payload": {"subtype": "attempt_discarded", "data": {}}},
        {"type": "assistant.text_delta", "payload": {"text": "a zebra retried"}},
        *({"type": "message.user", "payload": {"content": f"padding {at}"}} for at in range(40))])
    sql("UPDATE sessions SET updated_at = '2026-01-01' WHERE id = %s", (CHAT,))

    def run():
        from dataclasses import asdict
        return [[asdict(hit) for hit in fluid_pg_store._search_sync(terms, 5, None)] for terms in (
            ["needletwo"], ["question", "needlefour"], ["zebra"], ["retried", "cut"], ["answer", "goes"],
            ["žluťoučký"], ["absentword"])]
    return run


def _backfill():
    for source in session_recall.SOURCES:
        while True:
            with base.get_db() as conn:
                if session_recall.backfill_step(conn.cursor(), source, 7):
                    break
    with base.get_db() as conn:
        assert session_recall.ready(conn.cursor())


def _texts():
    return sql("SELECT * FROM session_recall_text WHERE source = 'e' ORDER BY session_id, row_key, part")


def test_search_finds_the_same_before_and_after_packing_and_after_a_rebuild(search):
    raw = search()
    assert [bool(hits) for hits in raw] == [True] * 6 + [False]
    _backfill()
    indexed, texts = search(), _texts()
    assert [[hit["session_id"] for hit in hits] for hits in indexed] == [
        [hit["session_id"] for hit in hits] for hits in raw]
    cases.pack()
    assert cases.counts()[0] < 5 and _texts() == texts
    assert search() == indexed

    sql("DELETE FROM session_recall_backfill")  # Without the projection the messages are read from the blocks.
    assert search() == raw
    sql("DELETE FROM session_recall_text")
    _backfill()
    assert _texts() == texts and search() == indexed
    cases.unpack_all()
    assert _texts() == texts and search() == indexed


@pytest.mark.parametrize("moment", ["next_block", "_KEY_ROW", "hold_block"])
@pytest.mark.parametrize("moving", ["pack", "unpack"])
def test_a_range_moved_during_a_rebuild_is_not_skipped(search, monkeypatch, moment, moving):
    """The rebuild asks where the next block is, then reads the rows before it, then
    the block. A move in between, committed by another connection, hides events."""
    _backfill()
    texts = _texts()
    if moving == "unpack":
        cases.pack()
    sql("DELETE FROM session_recall_backfill")
    sql("DELETE FROM session_recall_text")
    moved = []

    def move():
        if not moved:
            moved.append(True)
            other = threading.Thread(target=cases.pack if moving == "pack" else cases.unpack_all)
            other.start()
            other.join(20)

    if moment == "_KEY_ROW":  # After the window was chosen, before its rows are copied.
        real_exists = base.column_exists

        def column_exists(*args):
            move()
            return real_exists(*args)
        monkeypatch.setattr(base, "column_exists", column_exists)
    else:
        real, before = getattr(store, moment), moment == "hold_block"

        def step(*args):
            if before:
                move()
            answer = real(*args)
            move()
            return answer
        monkeypatch.setattr(store, moment, step)
    _backfill()
    if (moving, moment) != ("pack", "hold_block"):  # There is no block to hold before the pack.
        assert moved
    monkeypatch.undo()
    assert _texts() == texts and len(texts) > 50


def test_a_rebuild_goes_on_past_a_damaged_block(search, caplog):
    _backfill()
    cases.pack()
    sql("DELETE FROM session_recall_backfill")
    sql("DELETE FROM session_recall_text")
    sql("UPDATE session_event_blocks SET data = set_byte(data, 9, get_byte(data, 9) # 1) "
        "WHERE first_seq = (SELECT MIN(first_seq) FROM session_event_blocks)")
    first, last = ranges()[0]
    _backfill()
    seqs = {row["seq"] for row in _texts()}
    assert not any(first <= seq <= last for seq in seqs) and any(seq > last for seq in seqs)
    assert f"Rebuilding search without chat {CHAT}" in caplog.text


@pytest.mark.parametrize("marks", ["12,x", "9" * 20, "1--2", "1,,2", ""])
def test_a_rebuilt_search_goes_on_past_damaged_marks(search, marks):
    """Search reads a block's marks and opens no block, so nothing checks them."""
    from app.core.provider import fluid_pg_store

    sql("INSERT INTO sessions (id, title, status, owner_device_id) VALUES ('whole', 'whole', 'completed', 'peer')")
    session_events.append_events("whole", [
        {"type": kind, "payload": {"content": "the needletwo here"}}
        for kind in ["message.user", "message.assistant"] * 20])
    sql("UPDATE sessions SET updated_at = '2026-01-01' WHERE id = 'whole'")
    cases.pack()
    cases.pack("whole")
    first = sql("SELECT MIN(first_seq) AS seq FROM session_event_blocks WHERE session_id = %s", (CHAT,))[0]["seq"]
    sql("UPDATE session_event_blocks SET message_marks = %s WHERE session_id = %s AND first_seq = %s",
        (marks, CHAT, first))
    sql("DELETE FROM session_recall_backfill")
    sql("DELETE FROM session_recall_text")
    _backfill()
    for terms in (["needletwo"], ["needletwo", "here"]):
        assert "whole" in {hit.session_id for hit in fluid_pg_store._search_sync(terms, 5, None)}
    # The damaged chat is found by what its other blocks hold.
    assert {hit.session_id for hit in fluid_pg_store._search_sync(["zebra"], 5, None)} == {CHAT}


def test_search_and_the_list_go_on_past_a_damaged_chat(search, caplog):
    from app.core.provider import fluid_pg_store

    cases.pack()
    sql("INSERT INTO sessions (id, title, status, owner_device_id) VALUES ('whole', 'whole', 'completed', 'peer')")
    session_events.append_events("whole", [
        {"id": f"whole-{event['id']}", **{key: event[key] for key in ("type", "payload", "turn_id")}}
        for name in cases.TURNS for event in cases.turn_events(name)])
    sql("UPDATE sessions SET updated_at = '2026-01-01' WHERE id = 'whole'")
    cases.pack("whole")
    sql("UPDATE session_event_blocks SET data = set_byte(data, 9, get_byte(data, 9) # 1) WHERE session_id = %s", (CHAT,))
    # Without the projection, so the words are looked for in the blocks.
    assert {hit.session_id for hit in fluid_pg_store._search_sync(["needletwo"], 5, None)} == {"whole"}
    assert f"Searching without chat {CHAT}" in caplog.text
    listed = {row.session_id: row for row in fluid_pg_store._recent_sync(10, None, None)}
    assert "final five" in listed["whole"].preview and "damaged" in listed[CHAT].preview


def test_the_history_state_of_a_row_is_packed_and_put_back():
    # The column that ``history_indexing`` adds after the first start. Its own
    # suites may have left a trigger in this database that resets the column.
    sql("DROP TRIGGER IF EXISTS trg_session_events_history_live_update ON session_events")
    sql("ALTER TABLE session_events ADD COLUMN IF NOT EXISTS history_index_state smallint NOT NULL DEFAULT 0")
    try:
        states = "SELECT seq, history_index_state AS state FROM session_events ORDER BY seq"
        sql("UPDATE session_events SET history_index_state = 2 WHERE seq < 50")
        before = sql(states)
        assert cases.pack()["blocks"] > 3
        cases.unpack_all()
        assert sql(states) == before
        # 1: the row still waits for its place in the search index.
        sql("UPDATE session_events SET history_index_state = 1 WHERE seq = 60")
        assert cases.pack()["blocks"] == 0
    finally:
        sql("ALTER TABLE session_events DROP COLUMN history_index_state")


def test_a_chat_whose_search_pieces_are_still_to_be_cut_is_left_alone(search):
    _backfill()
    sql("UPDATE session_recall_text SET part = -1 WHERE source = 'e' AND part = 0 "
        "AND row_key = (SELECT MIN(row_key) FROM session_recall_text WHERE source = 'e')")
    assert sql("SELECT 1 FROM session_recall_text WHERE part = -1")
    assert cases.pack()["blocks"] == 0
    sql("UPDATE session_recall_text SET part = 0 WHERE part = -1")
    assert cases.pack()["blocks"] > 3


def test_a_dropped_block_takes_its_search_text_with_it(search):
    session_events.append_events(CHAT, [
        {"type": "message.user", "payload": {"content": "long " * 3000}}, {"type": "message.user", "payload": {"content": "end"}}])
    sql("UPDATE sessions SET updated_at = '2026-01-01' WHERE id = %s", (CHAT,))
    _backfill()
    while session_recall.promote_overflow():
        pass
    cases.pack()
    long = sql("SELECT row_key FROM session_recall_text WHERE part > 0 AND source = 'e'")[0]["row_key"]
    kept = {event["id"] for event in session_events.get_events(CHAT, 0, limit=1000)}
    first, last = next((first, last) for first, last in ranges() if long in {
        event["id"] for event in session_events.get_events(CHAT, first - 1, limit=last - first + 1)})
    gone = {event["id"] for event in session_events.get_events(CHAT, 0, limit=1000) if first <= event["seq"] <= last}
    before = _texts()
    with base.get_db() as conn:
        store.drop_damaged(conn.cursor(), CHAT)
    assert _texts() == before  # Every block can be opened.
    sql("UPDATE session_event_blocks SET data = set_byte(data, 9, get_byte(data, 9) # 1) WHERE first_seq = %s", (first,))
    with base.get_db() as conn:
        store.drop_damaged(conn.cursor(), CHAT)
    assert (first, last) not in ranges() and {event["id"] for event in session_events.get_events(CHAT, 0, limit=1000)} == kept - gone
    assert _texts() == [row for row in before if row["row_key"] not in gone] and long in gone


def test_search_over_packed_chats_opens_no_block(search, monkeypatch):
    _backfill()
    cases.pack()
    found = search()
    monkeypatch.setattr(store, "_open", lambda *_: pytest.fail("a block was opened"))
    assert search() == found


def test_a_deleted_or_cleared_packed_chat_leaves_no_search_text(search):
    from app.db import sessions

    _backfill()
    cases.pack()
    sessions.clear_session_conversation(CHAT)
    assert _texts() == [] and cases.counts() == (0, 0)


def test_cross_chat_queries_open_no_block(monkeypatch):
    from app.core import spending_limits, streaming_status

    cases.pack()
    sql("UPDATE session_event_blocks SET packed_at = '2026-06-01'")
    session_events.append_events(CHAT, [{"type": "turn.started", "payload": {}, "turn_id": "turn-six"}])
    monkeypatch.setattr(store, "_open", lambda *_: pytest.fail("a block was opened"))
    assert streaming_status.compacting_session_ids([CHAT]) == set()
    with base.get_db() as conn:
        cur = conn.cursor()
        assert spending_limits._has_spend_records(cur, CHAT)
        assert store.chats_with(cur, [CHAT], ("turn.usage",)) == [CHAT]
        assert store.chats_with(cur, [CHAT], ("turn.usage",),
                                packed_since=datetime.now(timezone.utc) - timedelta(days=31)) == []


# ─── A killed packer, and writers meanwhile ──────────────────────────────────

KILLED = """
import os, signal
from psycopg2.extensions import parse_dsn
from app.core.config import settings
endpoint = parse_dsn(os.environ["TEST_POSTGRES_DSN"])
object.__setattr__(settings, "get_database_connection", lambda: dict(endpoint))
from app.db import base, event_blocks, session_event_store as store
event_blocks.BLOCK_BYTES, event_blocks.MIN_BLOCK_BYTES = 3000, 1
base.init_pool(min_conn=1, max_conn=2)
kill = lambda *a, **k: os.kill(os.getpid(), signal.SIGKILL)
if {when!r} == "before commit":
    real = store.move_into_block
    store.move_into_block = lambda *step: (real(*step), kill())
elif {when!r} == "before the move":
    store.make_block = kill
else:
    event_blocks.Pace.rest = kill
store.pack_chat({chat!r}, {cutoff!r}, event_blocks.Pace(), dict.fromkeys(
    ("sessions", "blocks", "rows", "bytes_before", "bytes_after", "failed"), 0))
"""


@pytest.mark.skipif(sys.platform == "win32", reason="SIGKILL")
@pytest.mark.parametrize("when", ["before the move", "before commit", "between two blocks"])
def test_a_killed_process_leaves_a_chat_that_reads_the_same(when):
    before = cases.snapshot()
    cases.set_gate(24)
    script = KILLED.format(when=when, chat=CHAT, cutoff=cases.cutoff())
    killed = subprocess.run([sys.executable, "-c", script], cwd=ROOT, timeout=60,
                            env={**os.environ, "PYTHONPATH": os.pathsep.join([str(ROOT), str(ROOT / "fluid")])},
                            capture_output=True, text=True, check=False)
    assert killed.returncode == -signal.SIGKILL, killed.stderr
    assert bool(cases.counts()[1]) == (when == "between two blocks")
    assert cases.snapshot() == before
    assert cases.pack()["blocks"] and cases.snapshot() == before


def _while_moving(monkeypatch, act):
    """Run ``act`` in the packer's first move, just before it commits."""
    real, done = store.move_into_block, []

    def move(*step):
        moved = real(*step)
        if not done:
            done.append(True)
            act()
        return moved

    monkeypatch.setattr(store, "move_into_block", move)


def test_an_append_waits_for_the_move_and_nothing_is_lost(monkeypatch):
    before, done = session_events.get_events(CHAT, 0, 1000), threading.Event()

    def append():
        session_events.append_events(CHAT, [{"id": "new", "type": "message.user", "payload": {"content": "new"}},
                                            cases.turn_events("one")[3]])  # and one that is being packed
        done.set()

    thread = threading.Thread(target=append)

    def act():
        thread.start()
        assert not done.wait(0.5)

    _while_moving(monkeypatch, act)
    assert cases.pack()["blocks"]
    thread.join(10)
    after = session_events.get_events(CHAT, 0, 1000)
    assert done.is_set() and after[:len(before)] == before and [e["id"] for e in after[len(before):]] == ["new"]


def test_a_reader_meanwhile_sees_the_whole_log(monkeypatch):
    before, seen = session_events.get_events(CHAT, 0, 1000), []
    _while_moving(monkeypatch, lambda: seen.append(session_events.get_events(CHAT, 0, 1000)))
    cases.pack()
    assert seen == [before]


def test_a_reader_whose_block_is_unpacked_between_its_statements_starts_again(monkeypatch):
    before = session_events.get_events(CHAT, 0, 1000)
    cases.pack()
    real, calls = store._block, []

    def block(*args):
        calls.append(args)
        if len(calls) == 2:
            cases.unpack_all()
        return real(*args)

    monkeypatch.setattr(store, "_block", block)
    assert session_events.get_events(CHAT, 0, 1000) == before and ranges() == []


@pytest.mark.parametrize("moving", ["pack", "unpack"])
def test_a_mirror_delete_without_the_counter_lock_waits_and_leaves_nothing(moving):
    done = threading.Event()
    cutoff = cases.cutoff()
    if moving == "unpack":
        cases.pack()

    def run():
        with base.get_db() as conn:
            store.delete(conn.cursor(), CHAT, keep_versions=False)
        done.set()

    thread = threading.Thread(target=run)
    with base.get_db() as conn:
        found = store.next_range(conn.cursor(), CHAT, cutoff)[0] if moving == "pack" else None
    made = store.make_block(found) if found else None
    with base.get_db() as conn:
        cur = conn.cursor()
        if found:
            store.move_into_block(cur, cutoff, found, made)
        else:
            assert store.make_writable(cur, CHAT)
        thread.start()
        assert not done.wait(0.5)
    thread.join(10)
    assert done.is_set() and cases.counts() == (0, 0)
    assert sql("SELECT 1 FROM session_recall_text WHERE source = 'e' AND session_id = %s", (CHAT,)) == []


def test_two_packers_do_not_pack_twice():
    cutoff = cases.cutoff()
    with base.get_db() as conn:
        found = store.next_range(conn.cursor(), CHAT, cutoff)[0]
    made = store.make_block(found)
    with base.get_db() as conn:
        store.move_into_block(conn.cursor(), cutoff, found, made)
        with pytest.raises(event_blocks.ChatInUse), base.get_db() as other:
            store.move_into_block(other.cursor(), cutoff, found, made)
    with pytest.raises((event_blocks.ChatInUse, psycopg2.errors.UniqueViolation)), base.get_db() as conn:
        store.move_into_block(conn.cursor(), cutoff, found, made)
    assert len(ranges()) == 1
