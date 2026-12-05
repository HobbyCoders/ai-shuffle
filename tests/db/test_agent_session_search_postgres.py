"""Agent SessionSearch, opt-in disposable PostgreSQL planner and parity checks."""
from contextlib import contextmanager
from dataclasses import asdict
from hashlib import md5

import pytest
from psycopg2.extras import Json, execute_values

from tests.db.postgres_harness import pg_schema, requires_real_pg  # noqa: F401

pytestmark = requires_real_pg

# Rows this module writes, by session id. A run interrupted mid-test (or an
# assertion failure before a test's own cleanup) must not leave them behind.
_ROW_PREFIXES = ("recall-%", "ses_recall-%", "producer-%", "ses_producer-%",
                 "generated-%", "ses_tied-%")
_RECALL_TABLES = ("fluid_session_nodes", "session_store_entries", "session_events")


def _reset_recall_state():
    """Return the shared database to a fresh install's recall schema.

    Several tests here run the explicit recall-cache maintenance, which adds a
    stored ``recall_text`` column to three tables and builds legacy cache indexes
    (only before the compact projection is ready).
    That is persistent DDL, so without this a second run on the same database
    starts with the cache already applied and the bootstrap/upgrade tests fail.
    """
    from app.db import base
    from app.db.database import MIGRATIONS_FINGERPRINT_KEY
    from app.db.schema_postgres import create_postgres_schema

    with base.get_db() as conn:
        cur = conn.cursor()
        for table in _RECALL_TABLES:
            # CASCADE drops the cache's partial GIN index with the column.
            cur.execute(f"ALTER TABLE {table} DROP COLUMN IF EXISTS recall_text CASCADE")
        for name in ("incomplete_cache_index", "tied_incomplete_cache"):
            cur.execute(f"DROP INDEX IF EXISTS {name}")
        for prefix in _ROW_PREFIXES:
            for table in _RECALL_TABLES + ("fluid_sessions", "session_store_summaries",
                                           "session_event_counters"):
                cur.execute(f"DELETE FROM {table} WHERE session_id LIKE %s", (prefix,))
            cur.execute("DELETE FROM sessions WHERE id LIKE %s", (prefix,))
        cur.execute("DELETE FROM session_store_entries WHERE project_key IN ('test', 'producer', 'tied')")
        # Bootstrap never recreates raw transcript trigram indexes.
        create_postgres_schema(cur)
        cur.execute("DELETE FROM system_settings WHERE key = %s", (MIGRATIONS_FINGERPRINT_KEY,))


@pytest.fixture(scope="module", autouse=True)
def fresh_recall_schema(pg_schema):  # noqa: F811 — ordered after the pool and schema
    _reset_recall_state()
    yield
    _reset_recall_state()


@pytest.fixture(scope="module")
def corpus():
    from fluid.messages import Message, Text

    from app.db import base, mobile_tool_identity

    mobile_tool_identity.init_schema()
    # A selective needle amidst synthetic code/log-sized JSON in all three
    # stores. Incompressible inline text makes heap scan cost visible to the
    # planner. No transcript/configuration from an owner database is used.
    with base.get_db() as conn:
        cur = conn.cursor()
        for arm in ("native", "delegated", "remote"):
            execute_values(cur, "INSERT INTO sessions(id, sdk_session_id, title, owner_device_id) VALUES %s", [
                (f"recall-{arm}-{i}", None if arm == "remote" else f"ses_recall-{arm}-{i}",
                 f"Synthetic {arm} {i}", "test-remote" if arm == "remote" else "test-local")
                for i in range(1000)
            ])
        special = "recallneedle quokkaneedle capybaraneedle 東京 50%_complete a.b xy x"
        native = []
        delegated = []
        remote = []
        for i in range(1000):
            for j in range(6):
                filler = "code/log " + " ".join(
                    md5(f"{i}-{j}-{k}".encode()).hexdigest() for k in range(40)
                )
                body = special if i < 3 and j == 0 else filler
                ts = i * 100 + j
                native.append((f"ses_recall-native-{i}", str(j), ts,
                               Json(Message("user", [Text(body)]).to_dict())))
                delegated.append(("test", f"ses_recall-delegated-{i}",
                                  Json({"type": "user", "message": {"content": body}}), ts))
                remote.append((f"recall-remote-{i}-{j}", f"recall-remote-{i}", j, str(j),
                               "message.user", Json({"content": body, "kind": "text"}), ts))
        execute_values(cur, "INSERT INTO fluid_session_nodes(session_id,node_id,ts,message) VALUES %s", native)
        execute_values(cur, "INSERT INTO session_store_entries(project_key,session_id,entry,created_at) VALUES %s",
                       delegated, template="(%s,%s,%s,to_timestamp(%s))")
        execute_values(cur, "INSERT INTO session_events(id,session_id,seq,turn_id,event_type,payload,created_at) VALUES %s",
                       remote, template="(%s,%s,%s,%s,%s,%s,to_timestamp(%s))")
        # Flush GIN's write-side pending list before asking the cost planner
        # about a steady-state search (otherwise its cost includes bulk inserts).
        cur.execute("SELECT gin_clean_pending_list(indexrelid) FROM pg_index "
                    "WHERE indexrelid::regclass::text IN "
                    "('idx_fluid_nodes_trgm','idx_sse_entry_trgm','idx_session_events_recall_trgm','idx_fluid_recall_text_trgm','idx_sse_recall_text_trgm','idx_events_recall_text_trgm')")
        for table in ("sessions", "fluid_session_nodes", "session_store_entries", "session_events"):
            cur.execute("ANALYZE " + table)
    yield
    with base.get_db() as conn:
        cur = conn.cursor()
        cur.execute("DELETE FROM sessions WHERE id LIKE 'recall-%%'")
        cur.execute("DELETE FROM fluid_session_nodes WHERE session_id LIKE 'ses_recall-%%'")
        cur.execute("DELETE FROM session_store_entries WHERE project_key = 'test'")
        cur.execute("DELETE FROM session_events WHERE session_id LIKE 'recall-%%'")


def _index_names():
    from app.db import base
    with base.get_db() as conn:
        cur = conn.cursor()
        cur.execute("SELECT indexname FROM pg_indexes WHERE schemaname = current_schema()")
        return {r["indexname"] for r in cur.fetchall()}


def test_upgrade_never_recreates_mirror_index_and_is_idempotent(monkeypatch):
    from app.db import base, database, schema_postgres

    database.init_database()
    # Simulate an existing install at the current schema version, with the
    # previous build's fingerprint and no mirrored-event index. This must use
    # the actual startup migration gate, not rerun the bootstrap or force it.
    with base.get_db() as conn:
        cur = conn.cursor()
        cur.execute("DROP INDEX IF EXISTS idx_session_events_recall_trgm")
        database._set_marker(cur, database.MIGRATIONS_FINGERPRINT_KEY, "before-mirror-index")

    def unexpected_bootstrap(_cursor):
        pytest.fail("An upgrade at the current version must use the column pass")

    monkeypatch.setattr(schema_postgres, "create_postgres_schema", unexpected_bootstrap)
    database.init_database()
    assert "idx_session_events_recall_trgm" not in _index_names()
    database.init_database()
    assert "idx_session_events_recall_trgm" not in _index_names()


def test_capacity_and_column_failure_leave_startup_and_legacy_search_intact(monkeypatch):
    from app.db import base, database, schema_postgres
    from app.maintenance.session_recall_cache import apply_cache

    with pytest.raises(RuntimeError, match="Insufficient free space"):
        with base.get_db() as conn:
            apply_cache(conn.cursor(), 0)

    class FailingCursor:
        def __init__(self, cursor):
            self.cursor = cursor

        def execute(self, sql, params=None):
            if sql.startswith("ALTER TABLE session_store_entries"):
                raise RuntimeError("synthetic disk full after first table rewrite")
            return self.cursor.execute(sql, params)

        def fetchone(self):
            return self.cursor.fetchone()

        def fetchall(self):
            return self.cursor.fetchall()

    with pytest.raises(RuntimeError, match="synthetic disk full"):
        with base.get_db() as conn:
            apply_cache(FailingCursor(conn.cursor()), 100 * 1024 ** 3)
    with base.get_db() as conn:
        cur = conn.cursor()
        assert not schema_postgres.session_recall_cache_ready(cur)
        for table in ("fluid_session_nodes", "session_store_entries", "session_events"):
            assert not base.column_exists(cur, table, "recall_text")
        database._set_marker(cur, database.MIGRATIONS_FINGERPRINT_KEY, "after-failed-cache")
    monkeypatch.setattr(schema_postgres, "create_session_recall_text",
                        lambda _: pytest.fail("Startup retried failed maintenance"))
    database.init_database()
    from app.core.provider.fluid_pg_store import _search_sync

    assert _search_sync(["absentneedle"], 5, None) == []
    assert {"idx_fluid_nodes_trgm", "idx_sse_entry_trgm", "idx_session_events_recall_trgm"}.isdisjoint(_index_names())


def test_offline_migration_backfills_stored_text_and_follows_updates(monkeypatch):
    from app.db import base, database, schema_postgres

    database.init_database()
    shapes = (
        ("fluid_session_nodes", "message", "session_id,node_id,ts,message", ("generated-native", "0", 1)),
        ("session_store_entries", "entry", "project_key,session_id,entry", ("generated", "generated-sdk")),
        ("session_events", "payload", "id,session_id,seq,event_type,payload",
         ("generated-event", "generated-remote", 0, "message.user")),
    )
    with base.get_db() as conn:
        cur = conn.cursor()
        for table, _column, columns, values in shapes:
            cur.execute(f"ALTER TABLE {table} DROP COLUMN IF EXISTS recall_text CASCADE")
            placeholders = ",".join(["%s"] * (len(values) + 1))
            cur.execute(f"INSERT INTO {table}({columns}) VALUES ({placeholders})",
                        (*values, Json({"content": "Mixed CASE 東京 50%_complete a.b", "extra": "\\escape"})))
        database._set_marker(cur, database.MIGRATIONS_FINGERPRINT_KEY, "before-generated-recall-text")

    def unexpected_bootstrap(_cursor):
        pytest.fail("Current-version upgrade must use the fingerprint-gated column pass")

    monkeypatch.setattr(schema_postgres, "create_postgres_schema", unexpected_bootstrap)
    database.init_database()  # Normal startup must leave the optional cache alone.
    from app.maintenance.session_recall_cache import apply_cache

    with base.get_db() as conn:
        cur = conn.cursor()
        for table, _column, _columns, _values in shapes:
            assert not base.column_exists(cur, table, "recall_text")
        apply_cache(cur, 100 * 1024 ** 3)
    with base.get_db() as conn:
        apply_cache(conn.cursor(), 100 * 1024 ** 3)  # Explicit retry is idempotent.
        database._set_marker(conn.cursor(), database.MIGRATIONS_FINGERPRINT_KEY, "after-cache-test")
    database.init_database()  # Even a forced upgrade must not recreate retired indexes.
    with base.get_db() as conn:
        cur = conn.cursor()
        for table, column, _columns, _values in shapes:
            cur.execute(f"SELECT recall_text = {column}::text AS same FROM {table} "
                        "WHERE session_id LIKE 'generated-%%'")
            assert cur.fetchone()["same"] is True
            cur.execute(f"UPDATE {table} SET {column} = %s WHERE session_id LIKE 'generated-%%'",
                        (Json({"content": "updated quokka"}),))
            cur.execute(f"SELECT recall_text = {column}::text AS same FROM {table} "
                        "WHERE session_id LIKE 'generated-%%'")
            assert cur.fetchone()["same"] is True
            cur.execute("SELECT is_generated FROM information_schema.columns "
                        "WHERE table_schema = current_schema() AND table_name = %s AND column_name = 'recall_text'",
                        (table,))
            assert cur.fetchone()["is_generated"] == "ALWAYS"
            cur.execute(f"DELETE FROM {table} WHERE session_id LIKE 'generated-%%'")
    assert {"idx_fluid_recall_text_trgm", "idx_sse_recall_text_trgm", "idx_events_recall_text_trgm"} <= _index_names()
    assert {"idx_sse_entry_trgm", "idx_session_events_recall_trgm"}.isdisjoint(_index_names())


@pytest.mark.asyncio
async def test_real_store_and_event_writers_feed_stored_text_recall(monkeypatch):
    from fluid.messages import Message, Text
    from fluid.store.base import SessionNode

    from app.core.pg_session_store import PgSessionStore
    from app.core.provider import fluid_pg_store as recall
    from app.db import base, session_events

    monkeypatch.setattr(recall, "_my_device_id", lambda: "test-local")
    monkeypatch.setattr(recall, "_worker_name", lambda _: "Test mirror")
    native, sdk, remote = "ses_producer-native", "ses_producer-sdk", "producer-remote"
    body = "producerquokka 東京 50%_complete"
    with base.get_db() as conn:
        cur = conn.cursor()
        execute_values(cur, "INSERT INTO sessions(id,sdk_session_id,title,owner_device_id) VALUES %s", [
            ("producer-native", native, "Native writer", "test-local"),
            ("producer-sdk", sdk, "CLI writer", "test-local"),
            (remote, None, "Event writer", "test-remote"),
        ])
    store = recall.PgFluidStore()
    await store.create_session(native)
    await store.append(native, SessionNode(node_id="0", parent_id=None, message=Message("user", [Text(body)])))
    cli = PgSessionStore()
    key = {"project_key": "producer", "session_id": sdk}
    await cli.append(key, [{"type": "user", "message": {"content": body}}])
    await cli.append({**key, "subpath": "subagent.jsonl"}, [
        {"type": "user", "message": {"content": "sidechainonly"}},
    ])
    session_events.append_events(remote, [
        {"type": "message.user", "payload": {"content": body}},
        {"type": "tool.output", "payload": {"content": "toolonly"}},
    ])
    hits = recall._search_sync(["producerquokka"], 5, None)
    assert {h.session_id for h in hits} == {native, sdk, remote}
    assert recall._search_sync(["sidechainonly", "toolonly"], 5, None) == []
    with base.get_db() as conn:
        cur = conn.cursor()
        cur.execute("SELECT recall_text FROM session_store_entries WHERE subpath = 'subagent.jsonl' "
                    "AND project_key = 'producer'")
        assert cur.fetchone()["recall_text"] is None
        cur.execute("SELECT recall_text FROM session_events WHERE session_id = %s AND event_type = 'tool.output'",
                    (remote,))
        assert cur.fetchone()["recall_text"] is None
        for table in ("fluid_session_nodes", "fluid_sessions", "session_store_entries",
                      "session_store_summaries", "session_events", "session_event_counters"):
            cur.execute(f"DELETE FROM {table} WHERE session_id IN (%s, %s, %s)", (native, sdk, remote))
        cur.execute("DELETE FROM sessions WHERE id LIKE 'producer-%%'")


@pytest.fixture
def recall(monkeypatch, corpus):
    from app.core.provider import fluid_pg_store
    monkeypatch.setattr(fluid_pg_store, "_my_device_id", lambda: "test-local")
    monkeypatch.setattr(fluid_pg_store, "_worker_name", lambda _: "Test mirror")
    return fluid_pg_store


def test_incomplete_cache_falls_back_without_changing_ranked_hits(recall):
    from app.db import base, schema_postgres

    terms = ["recallneedle", "quokkaneedle", "capybaraneedle"]
    cached = [asdict(h) for h in recall._search_sync(terms, 5, "recall-remote-0")]
    with base.get_db() as conn:
        conn.cursor().execute("ALTER INDEX idx_sse_recall_text_trgm RENAME TO incomplete_cache_index")
    try:
        with base.get_db() as conn:
            assert not schema_postgres.session_recall_cache_ready(conn.cursor())
        fallback = [asdict(h) for h in recall._search_sync(terms, 5, "recall-remote-0")]
        assert cached == fallback and cached
    finally:
        with base.get_db() as conn:
            conn.cursor().execute("ALTER INDEX incomplete_cache_index RENAME TO idx_sse_recall_text_trgm")


def test_cache_cost_does_not_leak_after_rollback_on_same_backend(recall, monkeypatch):
    from psycopg2.errors import DivisionByZero

    original = recall.get_db
    with original() as conn:
        cur = conn.cursor()
        cur.execute("SELECT current_setting('cpu_tuple_cost') AS cost, pg_backend_pid() AS pid")
        before = cur.fetchone()

    with pytest.raises(DivisionByZero), original() as conn:
        @contextmanager
        def shared_transaction():
            yield conn

        with monkeypatch.context() as mp:
            mp.setattr(recall, "get_db", shared_transaction)
            assert recall._search_sync(["recallneedle", "quokkaneedle"], 5, None)
        cur = conn.cursor()
        cur.execute("SELECT current_setting('cpu_tuple_cost') AS cost, pg_backend_pid() AS pid")
        during = cur.fetchone()
        assert during["pid"] == before["pid"]
        assert float(during["cost"]) == max(float(before["cost"]), 0.05)
        cur.execute("SELECT 1 / 0")

    # This is a real pool release/recheckout after get_db() rolls back.
    with original() as conn:
        cur = conn.cursor()
        cur.execute("SELECT current_setting('cpu_tuple_cost') AS cost, pg_backend_pid() AS pid")
        assert cur.fetchone() == before


def _arm_query(sql):
    """A native or delegated arm's row query, with or without the moved-chat CTE."""
    return sql.startswith(("WITH m AS", "WITH mirrored_sessions AS MATERIALIZED")) and " m AS (" in sql


def _case_top_rows(cur, table, column, ts, where, where_params, select, patterns, me=None):
    """Pre-#2084 CASE scoring control, with the shared deterministic tie policy
    and the same moved-chat exclusion the product's ``_top_rows`` applies."""
    from app.core.provider import fluid_pg_store as recall

    ctes, cte_params, where = recall._local_search_filter(where, me)
    any_term = " OR ".join([f"{column} ILIKE %s"] * len(patterns))
    key = "node_id" if table == "fluid_session_nodes" else "id"
    selected = ", ".join(f"d.{name.strip()}" for name in select.split(","))
    cur.execute(
        f"WITH {ctes}m AS (SELECT session_id, {key}, {ts} AS t, {recall._hits_sql(column, len(patterns))} AS h "
        f"FROM {table} WHERE {where} AND ({any_term})), "
        "s AS (SELECT session_id, MAX(h) AS best, MAX(t) AS last FROM m "
        f"GROUP BY session_id ORDER BY best DESC, last DESC, session_id LIMIT {recall._SEARCH_PREFILTER_SESSIONS}), "
        "r AS (SELECT m.*, ROW_NUMBER() OVER (PARTITION BY m.session_id "
        f"ORDER BY m.h DESC, m.t DESC, m.{key}) AS rn FROM m JOIN s ON s.session_id = m.session_id) "
        f"SELECT {selected} FROM r JOIN {table} d ON d.session_id = r.session_id "
        f"AND d.{key} = r.{key} WHERE rn <= {recall._SEARCH_ROWS_PER_SESSION} "
        f"ORDER BY r.session_id, r.h DESC, r.t DESC, r.{key}",
        list(cte_params) + list(patterns) + list(where_params) + list(patterns),
    )
    return [dict(r) for r in cur.fetchall()]


def _legacy_top_rows(cur, table, column, ts, where, where_params, select, patterns, me=None):
    """Pre-#2000 raw-JSON control, with the shared deterministic tie policy
    and the same moved-chat exclusion the product's ``_top_rows`` applies."""
    from app.core.provider import fluid_pg_store as recall

    ctes, cte_params, where = recall._local_search_filter(where, me)
    column = "message::text" if table == "fluid_session_nodes" else "entry::text"
    key = "node_id" if table == "fluid_session_nodes" else "id"
    any_term = " OR ".join([f"{column} ILIKE %s"] * len(patterns))
    cur.execute(
        f"WITH {ctes}m AS (SELECT {select}, {key} AS tie_key, {ts} AS t, "
        f"{recall._hits_sql(column, len(patterns))} AS h "
        f"FROM {table} WHERE {where} AND ({any_term})), "
        "s AS (SELECT session_id, MAX(h) AS best, MAX(t) AS last FROM m "
        f"GROUP BY session_id ORDER BY best DESC, last DESC, session_id LIMIT {recall._SEARCH_PREFILTER_SESSIONS}), "
        "r AS (SELECT m.*, ROW_NUMBER() OVER (PARTITION BY m.session_id "
        "ORDER BY m.h DESC, m.t DESC, m.tie_key) AS rn FROM m JOIN s ON s.session_id = m.session_id) "
        f"SELECT {select} FROM r WHERE rn <= {recall._SEARCH_ROWS_PER_SESSION} "
        "ORDER BY r.session_id, r.h DESC, r.t DESC, r.tie_key",
        list(cte_params) + list(patterns) + list(where_params) + list(patterns),
    )
    return [dict(r) for r in cur.fetchall()]


def _legacy_candidate_sessions(cur, source, source_params, column, ts, where, where_params,
                               patterns, owner="NULL"):
    from app.core.provider import fluid_pg_store as recall

    source = source.replace("e.recall_text", "e.payload")
    column = "payload::text"
    any_term = " OR ".join([f"{column} ILIKE %s"] * len(patterns))
    cur.execute(
        "SELECT session_id, MAX(h) AS best, MAX(t) AS last, MAX(owner) AS owner FROM ("
        f"SELECT session_id, {ts} AS t, {recall._hits_sql(column, len(patterns))} AS h, "
        f"{owner} AS owner FROM {source} WHERE {where} AND ({any_term})"
        ") m GROUP BY session_id ORDER BY best DESC, last DESC "
        f"LIMIT {recall._SEARCH_PREFILTER_SESSIONS}",
        list(patterns) + list(source_params) + list(where_params) + list(patterns),
    )
    return [dict(r) for r in cur.fetchall()]


@pytest.mark.parametrize("terms", [
    ["recallneedle", "quokkaneedle", "capybaraneedle"], ["code", "log", "recallneedle"], ["xy"], ["x"],
    ["東京"], ["a.b"], ["50%_complete"], ["%"], ["_"], ["absentneedle"],
    ["code", "code", "log"], ["%", "_", "xy"], ["50%_complete", "東京", "xy"],
])
def test_index_and_scan_return_identical_ranked_hits(recall, monkeypatch, terms):
    original = recall.get_db

    @contextmanager
    def scans():
        with original() as conn:
            cur = conn.cursor()
            cur.execute("SET LOCAL enable_indexscan = off")
            cur.execute("SET LOCAL enable_bitmapscan = off")
            yield conn

    indexed = recall._search_sync(terms, 5, "recall-remote-0")
    with monkeypatch.context() as mp:
        mp.setattr(recall, "get_db", scans)
        scanned = recall._search_sync(terms, 5, "recall-remote-0")
    assert [asdict(h) for h in indexed] == [asdict(h) for h in scanned]
    with monkeypatch.context() as mp:
        mp.setattr(recall, "_top_rows", _case_top_rows)
        cases = recall._search_sync(terms, 5, "recall-remote-0")
    assert [asdict(h) for h in indexed] == [asdict(h) for h in cases]
    assert "recall-remote-0" not in {h.session_id for h in indexed}
    with monkeypatch.context() as mp:
        mp.setattr(recall, "_top_rows", _legacy_top_rows)
        mp.setattr(recall, "_candidate_sessions", _legacy_candidate_sessions)
        legacy = recall._search_sync(terms, 5, "recall-remote-0")
    assert [asdict(h) for h in indexed] == [asdict(h) for h in legacy]
