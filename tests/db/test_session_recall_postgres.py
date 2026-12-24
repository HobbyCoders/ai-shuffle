"""SessionSearch's maintained text projection, on opt-in disposable PostgreSQL.

Covers the triggers that keep ``session_recall_text`` exact (and never fail a
write, nor cost much on a huge one), their short per-table install, the
resumable batched backfill and its readiness gate, and the indexed search
path: ranked parity with the legacy query on a small history, literal LIKE
wildcards, the newest-first reads and word groups of a large one, partial
answers at the time limit, rows too long to index, and scoped readers.
"""
import random
import time
from dataclasses import asdict

import pytest
from psycopg2.extras import Json, execute_values

from tests.db.postgres_harness import pg_schema, requires_real_pg  # noqa: F401
import psycopg2

pytestmark = requires_real_pg

PREFIX = "rp-"


def _wipe(cur):
    for table in ("fluid_session_nodes", "fluid_sessions", "session_store_entries",
                  "session_events", "session_event_counters"):
        cur.execute(f"DELETE FROM {table} WHERE session_id LIKE %s", (PREFIX + "%",))
    cur.execute("DELETE FROM sessions WHERE id LIKE %s", (PREFIX + "%",))
    cur.execute("DELETE FROM api_users WHERE id LIKE %s", (PREFIX + "%",))
    cur.execute("DELETE FROM session_recall_text WHERE session_id LIKE %s", (PREFIX + "%",))
    # Other suites share this database and must keep the legacy path.
    cur.execute("DELETE FROM session_recall_backfill")


@pytest.fixture(autouse=True)
def clean():
    from app.db import base, session_recall

    with base.get_db() as conn:
        assert session_recall.install_objects(conn.cursor())
    assert session_recall.install_triggers()
    with base.get_db() as conn:
        _wipe(conn.cursor())
    yield
    with base.get_db() as conn:
        _wipe(conn.cursor())


@pytest.fixture
def recall(monkeypatch):
    from app.core.provider import fluid_pg_store

    monkeypatch.setattr(fluid_pg_store, "_my_device_id", lambda: "test-local")
    monkeypatch.setattr(fluid_pg_store, "_worker_name", lambda _: "Test mirror")
    return fluid_pg_store


def _node(role, blocks):
    return Json({"role": role, "content": blocks})


def _projection(cur, source, session_id):
    cur.execute("SELECT row_key, body FROM session_recall_text WHERE source = %s AND session_id = %s "
                "ORDER BY row_key", (source, session_id))
    return {r["row_key"]: r["body"] for r in cur.fetchall()}


def _backfill_all(batch=None):
    from app.db import base, session_recall

    for source in session_recall.SOURCES:
        while True:
            with base.get_db() as conn:
                if session_recall.backfill_step(conn.cursor(), source, batch):
                    break
    with base.get_db() as conn:
        assert session_recall.ready(conn.cursor())


def test_bootstrap_creates_only_objects_and_triggers_install_per_table():
    from app.db import base, session_recall

    session_recall.uninstall()
    with base.get_db() as conn:
        cur = conn.cursor()
        # The removal path (python -m app.maintenance.session_recall_projection --remove).
        cur.execute("SELECT COUNT(*) AS n FROM pg_trigger WHERE tgname LIKE 'trg_session_recall%%'")
        assert cur.fetchone()["n"] == 0
        cur.execute("SELECT to_regclass('session_recall_text') AS t, to_regproc('recall_pieces') AS f")
        assert dict(cur.fetchone()) == {"t": None, "f": None}
        from app.db.schema_postgres import create_postgres_schema

        create_postgres_schema(cur)
        # Bootstrap never locks a transcript table: no trigger yet.
        assert not session_recall.installed(cur)
        assert not session_recall.ready(cur)
    assert session_recall.install_triggers()
    with base.get_db() as conn:
        cur = conn.cursor()
        assert session_recall.installed(cur)
        assert not session_recall.ready(cur)
        assert session_recall.install_objects(cur)  # idempotent
    assert session_recall.install_triggers()


def test_triggers_keep_projection_to_scored_text_on_every_write():
    from app.db import base, session_recall

    sid = PREFIX + "native"
    _backfill_all()
    with base.get_db() as conn:
        cur = conn.cursor()
        cur.execute("INSERT INTO fluid_session_nodes(session_id,node_id,ts,message) VALUES (%s,%s,%s,%s)", (
            sid, "a", 1.0, _node("assistant", [
                {"kind": "reasoning", "encrypted": "QUOKKA" * 50},
                {"kind": "text", "text": "Visible ANSWER"},
                {"kind": "tooluseblock", "name": "Bash", "input": {"command": "toolinputonly"}},
            ])))
        cur.execute("INSERT INTO fluid_session_nodes(session_id,node_id,ts,message) VALUES (%s,%s,%s,%s)", (
            sid, "b", 2.0, _node("user", [
                {"kind": "toolresultblock", "content": [{"kind": "text", "text": "Result LINE"},
                                                        {"kind": "image", "data": "imageonly"}]},
            ])))
        cur.execute("INSERT INTO fluid_session_nodes(session_id,node_id,ts,message) VALUES (%s,%s,%s,%s)", (
            sid, "c", 3.0, _node("assistant", [{"kind": "tooluseblock", "name": "Read", "input": {}}])))
        assert _projection(cur, "n", sid) == {"a": "visible answer", "b": "result line"}
        cur.execute("UPDATE fluid_session_nodes SET message = %s WHERE session_id = %s AND node_id = 'a'",
                    (_node("assistant", [{"kind": "text", "text": "Rewritten"}]), sid))
        cur.execute("DELETE FROM fluid_session_nodes WHERE session_id = %s AND node_id = 'b'", (sid,))
        assert _projection(cur, "n", sid) == {"a": "rewritten"}

        sdk = PREFIX + "sdk"
        execute_values(cur, "INSERT INTO session_store_entries(project_key,session_id,subpath,entry) VALUES %s", [
            ("p", sdk, None, Json({"type": "user", "message": {"content": "Main TEXT"}})),
            ("p", sdk, "agent.jsonl", Json({"type": "user", "message": {"content": "sidechain"}})),
            ("p", sdk, None, Json({"type": "user", "isMeta": True, "message": {"content": "meta"}})),
            ("p", sdk, None, Json({"type": "assistant", "message": {"content": [
                {"type": "text", "text": "Block one"}, {"type": "tool_use", "input": {"x": "toolinput"}}]}})),
        ])
        assert sorted(_projection(cur, "s", sdk).values()) == ["block one", "main text"]

        remote = PREFIX + "remote"
        execute_values(cur, "INSERT INTO session_events(id,session_id,seq,event_type,payload) VALUES %s", [
            (PREFIX + "e1", remote, 1, "message.user", Json({"content": "Hello WORLD"})),
            (PREFIX + "e2", remote, 2, "assistant.text_delta", Json({"text": ""})),
            (PREFIX + "e3", remote, 3, "assistant.text_delta", Json({"text": "Delta"})),
            (PREFIX + "e4", remote, 4, "message.assistant", Json({"content": "secret", "kind": "thinking"})),
            (PREFIX + "e5", remote, 5, "tool.use", Json({"name": "Bash", "input": {"command": "ls"}})),
        ])
        assert _projection(cur, "e", remote) == {
            PREFIX + "e1": "hello world", PREFIX + "e2": "", PREFIX + "e3": "delta"}
        # Delta compaction deletes a run and moves the head's id onto the last
        # row (app.db.session_events.compact_session_deltas).
        cur.execute("DELETE FROM session_events WHERE session_id = %s AND seq >= 2 AND seq < 3", (remote,))
        cur.execute("UPDATE session_events SET id = %s, payload = %s WHERE session_id = %s AND seq = 3",
                    (PREFIX + "e2", Json({"text": "Merged"}), remote))
        assert _projection(cur, "e", remote) == {PREFIX + "e1": "hello world", PREFIX + "e2": "merged"}
        cur.execute("DELETE FROM session_store_entries WHERE session_id = %s", (sdk,))
        assert _projection(cur, "s", sdk) == {}
        # No write above went through the triggers' error handler.
        assert session_recall.ready(cur)


def test_backfill_is_batched_resumable_and_gates_readiness():
    from app.db import base, session_recall

    with base.get_db() as conn:
        cur = conn.cursor()
        execute_values(cur, "INSERT INTO fluid_session_nodes(session_id,node_id,ts,message) VALUES %s", [
            (f"{PREFIX}bf{i % 3}", f"n{i}", float(i), _node("user", [{"kind": "text", "text": f"Row {i}"}]))
            for i in range(7)
        ])
        execute_values(cur, "INSERT INTO session_store_entries(project_key,session_id,entry) VALUES %s", [
            ("p", f"{PREFIX}bfsdk", Json({"type": "user", "message": {"content": f"Entry {i}"}})) for i in range(3)
        ])
        execute_values(cur, "INSERT INTO session_events(id,session_id,seq,event_type,payload) VALUES %s", [
            (f"{PREFIX}bfe{i}", f"{PREFIX}bfr", i, "message.user" if i % 2 else "tool.output",
             Json({"content": f"Event {i}"})) for i in range(6)
        ])
        cur.execute("SELECT source, session_id, row_key, ts, body FROM session_recall_text "
                    "WHERE session_id LIKE %s ORDER BY 1, 2, 3", (PREFIX + "%",))
        written_by_triggers = [dict(r) for r in cur.fetchall()]
        # Rows that predate the triggers: only the backfill can supply them.
        cur.execute("DELETE FROM session_recall_text WHERE session_id LIKE %s", (PREFIX + "%",))
    assert len(written_by_triggers) == 7 + 3 + 3

    steps = 0
    while True:
        with base.get_db() as conn:
            cur = conn.cursor()
            pending = [s for s in session_recall.SOURCES if not session_recall.backfill_step(cur, s, 2)]
            steps += 1
            if not pending:
                break
            assert not session_recall.ready(cur)
    assert steps > 3
    with base.get_db() as conn:
        cur = conn.cursor()
        assert session_recall.ready(cur)
        cur.execute("SELECT source, session_id, row_key, ts, body FROM session_recall_text "
                    "WHERE session_id LIKE %s ORDER BY 1, 2, 3", (PREFIX + "%",))
        assert [dict(r) for r in cur.fetchall()] == written_by_triggers


@pytest.mark.parametrize("drop", ["TABLE session_recall_text", "FUNCTION recall_node_text(jsonb)",
                                  "FUNCTION recall_event_raw(text, jsonb)"])
def test_a_missing_projection_object_never_fails_the_write_and_is_rebuilt(drop):
    from app.db import base, session_recall

    sid = PREFIX + "fail"
    _backfill_all()
    with base.get_db() as conn:
        conn.cursor().execute(f"DROP {drop}")
    with base.get_db() as conn:
        cur = conn.cursor()
        cur.execute("INSERT INTO fluid_session_nodes(session_id,node_id,ts,message) VALUES (%s,%s,%s,%s)",
                    (sid, "a", 1.0, _node("user", [{"kind": "text", "text": "Survives"}])))
        cur.execute("INSERT INTO session_events(id,session_id,seq,event_type,payload) VALUES (%s,%s,%s,%s,%s)",
                    (PREFIX + "fe", sid, 1, "message.user", Json({"content": "Survives too"})))
        # Search keeps the legacy queries meanwhile.
        assert not session_recall.installed(cur)
        assert not session_recall.ready(cur)
    assert session_recall.run_backfill(pause_seconds=0)
    with base.get_db() as conn:
        cur = conn.cursor()
        assert _projection(cur, "n", sid) == {"a": "survives"}
        assert _projection(cur, "e", sid) == {PREFIX + "fe": "survives too"}


def test_a_writer_without_the_schema_on_its_search_path_is_still_projected():
    """``pg_restore --data-only`` writes with an empty search_path: the
    triggers must neither fail that write nor skip it while search reads the
    projection."""
    from app.db import base, session_recall

    sid = PREFIX + "nopath"
    _backfill_all()
    with base.get_db() as conn:
        cur = conn.cursor()
        cur.execute("SELECT quote_ident(current_schema()) AS s")
        schema = cur.fetchone()["s"]
        cur.execute("SET LOCAL search_path = ''")
        cur.execute(f"INSERT INTO {schema}.fluid_session_nodes(session_id,node_id,ts,message) VALUES (%s,%s,%s,%s)",
                    (sid, "a", 1.0, _node("user", [{"kind": "text", "text": "Restored NODE"}])))
        cur.execute(f"INSERT INTO {schema}.session_store_entries(project_key,session_id,entry) VALUES (%s,%s,%s)",
                    ("p", sid, Json({"type": "user", "message": {"content": "Restored ENTRY"}})))
        cur.execute(f"INSERT INTO {schema}.session_events(id,session_id,seq,event_type,payload) "
                    "VALUES (%s,%s,%s,%s,%s)", (PREFIX + "np", sid, 1, "message.user", Json({"content": "Restored EVENT"})))
        cur.execute(f"DELETE FROM {schema}.session_events WHERE id = %s", (PREFIX + "np",))
        cur.execute(f"INSERT INTO {schema}.session_events(id,session_id,seq,event_type,payload) "
                    "VALUES (%s,%s,%s,%s,%s)", (PREFIX + "np2", sid, 2, "message.user", Json({"content": "Again"})))
    with base.get_db() as conn:
        cur = conn.cursor()
        assert session_recall.ready(cur)
        assert _projection(cur, "n", sid) == {"a": "restored node"}
        assert list(_projection(cur, "s", sid).values()) == ["restored entry"]
        assert _projection(cur, "e", sid) == {PREFIX + "np2": "again"}


def test_an_older_version_is_rebuilt_and_its_triggers_replaced():
    """An install from an earlier shape (here: no ``chars`` column, older
    trigger names) must never meet the current functions."""
    from app.db import base, session_recall

    sid = PREFIX + "upgrade"
    _backfill_all()
    current = session_recall._trigger_name("nodes")
    with base.get_db() as conn:
        cur = conn.cursor()
        cur.execute("ALTER TABLE session_recall_text DROP COLUMN chars")
        cur.execute("COMMENT ON TABLE session_recall_text IS 'session_recall v1'")
        cur.execute(f"ALTER TRIGGER {current} ON fluid_session_nodes RENAME TO trg_session_recall_v1_nodes")
        assert not session_recall.installed(cur)
    with base.get_db() as conn:
        assert session_recall.install_objects(conn.cursor())
    with base.get_db() as conn:
        cur = conn.cursor()
        # The old trigger calls the current function, which fits the new table.
        cur.execute("INSERT INTO fluid_session_nodes(session_id,node_id,ts,message) VALUES (%s,%s,%s,%s)",
                    (sid, "a", 1.0, _node("user", [{"kind": "text", "text": "x" * 300_000}])))
    assert session_recall.run_backfill(pause_seconds=0)
    with base.get_db() as conn:
        cur = conn.cursor()
        assert session_recall._source_triggers(cur, "fluid_session_nodes") == {current}
        cur.execute("SELECT COUNT(*) AS n FROM session_recall_text WHERE session_id = %s AND part >= 0", (sid,))
        assert cur.fetchone()["n"] > 300


@pytest.mark.parametrize("source", ["n", "s", "e"])
def test_per_row_lookups_use_the_primary_key_when_a_source_looks_rare(source):
    """The triggers' cached plans: with a newest-first index the per-row delete
    could use, statistics showing no rows of a source made the planner pick it
    over the primary key, so a bulk delete scanned all of it for every row
    (8 s for 10k rows)."""
    from app.db import base

    with base.get_db() as conn:
        cur = conn.cursor()
        execute_values(cur, "INSERT INTO session_recall_text(source,session_id,row_key,part,ts,body) VALUES %s", [
            (other, f"{PREFIX}stats{i % 50}", f"r{i}", 0, float(i), f"text {i}")
            for other in "nse" if other != source for i in range(3000)])
        cur.execute("ANALYZE session_recall_text")
        cur.execute("SET LOCAL plan_cache_mode = force_generic_plan")
        cur.execute("PREPARE recall_row(text, text) AS DELETE FROM session_recall_text "
                    f"WHERE source = '{source}' AND session_id = $1 AND row_key = $2")
        cur.execute("EXPLAIN EXECUTE recall_row('a', 'b')")
        plan = "\n".join(next(iter(r.values())) for r in cur.fetchall())
        cur.execute("DEALLOCATE recall_row")
    assert "session_recall_text_pkey" in plan, plan


def test_rows_too_long_to_index_are_found_then_cut_up_in_the_background(recall):
    from app.db import base, session_recall

    tail = "x" * (session_recall.MAX_ROW_CHARS + 10) + " overflowneedle tail"
    huge = "y" * (session_recall.INDEX_MAX_CHARS + 10) + " hugeneedle"
    _backfill_all()  # these are live writes: only the triggers see them
    with base.get_db() as conn:
        cur = conn.cursor()
        cur.execute("INSERT INTO sessions(id,sdk_session_id,title,owner_device_id) VALUES (%s,%s,%s,%s)",
                    (PREFIX + "ovr", None, "Remote", "test-remote"))
        cur.execute("INSERT INTO fluid_session_nodes(session_id,node_id,ts,message) VALUES (%s,%s,%s,%s)",
                    (PREFIX + "ovn", "0", 1.0, _node("user", [{"kind": "text", "text": tail}])))
        cur.execute("INSERT INTO fluid_session_nodes(session_id,node_id,ts,message) VALUES (%s,%s,%s,%s)",
                    (PREFIX + "ovh", "0", 0.5, _node("user", [{"kind": "text", "text": huge}])))
        cur.execute("INSERT INTO session_store_entries(project_key,session_id,entry) VALUES (%s,%s,%s)",
                    ("p", PREFIX + "ovs", Json({"type": "user", "message": {"content": tail}})))
        execute_values(cur, "INSERT INTO session_events(id,session_id,seq,event_type,payload) VALUES %s", [
            (PREFIX + "ove1", PREFIX + "ovr", 1, "message.user", Json({"content": "short question"})),
            (PREFIX + "ove2", PREFIX + "ovr", 2, "message.assistant", Json({"content": tail})),
        ])

    def markers():
        with base.get_db() as conn:
            cur = conn.cursor()
            cur.execute("SELECT source, session_id, part FROM session_recall_text "
                        "WHERE session_id LIKE %s AND part < 0 ORDER BY 1, 2", (PREFIX + "ov%",))
            return [(r["source"], r["session_id"][len(PREFIX):], r["part"]) for r in cur.fetchall()]

    def found():
        return {term: sorted(h.session_id[len(PREFIX):] for h in recall._search_sync([term], 5, None))
                for term in ("overflowneedle", "hugeneedle", "short question")}

    expected = {"overflowneedle": ["ovn", "ovr", "ovs"], "hugeneedle": ["ovh"], "short question": ["ovr"]}
    assert markers() == [("e", "ovr", -1), ("n", "ovh", -1), ("n", "ovn", -1), ("s", "ovs", -1)]
    assert found() == expected  # read from the source tables meanwhile
    assert session_recall.promote_overflow(pause_seconds=0) == 4
    assert markers() == []
    # Now from the pieces (and the overflowed event still folds); only the
    # first INDEX_MAX_CHARS characters of a message are indexed.
    assert found() == dict(expected, hugeneedle=[])


def test_backfill_never_waits_on_a_row_being_written():
    import psycopg2.errors

    from app.db import base, session_recall

    with base.get_db() as conn:
        cur = conn.cursor()
        execute_values(cur, "INSERT INTO fluid_session_nodes(session_id,node_id,ts,message) VALUES %s", [
            (f"{PREFIX}lk", f"n{i}", float(i), _node("user", [{"kind": "text", "text": f"Row {i}"}]))
            for i in range(3)
        ])
        cur.execute("DELETE FROM session_recall_text WHERE session_id LIKE %s", (PREFIX + "%",))
        cur.execute("DELETE FROM session_recall_backfill")
    with base.get_db() as writer:
        writer.cursor().execute("SELECT 1 FROM fluid_session_nodes WHERE session_id = %s AND node_id = 'n1' "
                                "FOR UPDATE", (PREFIX + "lk",))
        started = time.perf_counter()
        with pytest.raises(psycopg2.errors.LockNotAvailable), base.get_db() as conn:
            session_recall.backfill_step(conn.cursor(), "n", 200)
        assert time.perf_counter() - started < 1
    _backfill_all()
    with base.get_db() as conn:
        assert _projection(conn.cursor(), "n", PREFIX + "lk") == {"n0": "row 0", "n1": "row 1", "n2": "row 2"}


def _corpus():
    from app.db import base, mobile_tool_identity

    mobile_tool_identity.init_schema()
    special = "recallneedle quokkaneedle capybaraneedle 東京 50%_complete"
    with base.get_db() as conn:
        cur = conn.cursor()
        sessions, native, delegated, remote = [], [], [], []
        for i in range(40):
            sessions += [(f"{PREFIX}n{i}", f"{PREFIX}ses-n{i}", f"Native {i}", "test-local"),
                         (f"{PREFIX}d{i}", f"{PREFIX}ses-d{i}", f"Delegated {i}", "test-local"),
                         (f"{PREFIX}r{i}", None, f"Remote {i}", "test-remote")]
            for j in range(5):
                words = ["recallneedle", "quokkaneedle", "capybaraneedle"][: (i + j) % 4]
                body = (special if i < 3 and j == 0
                        else f"Filler {i}-{j} " + " ".join(words) + " 50xxcomplete")
                ts = float(i * 100 + j)
                native.append((f"{PREFIX}ses-n{i}", f"{j}", ts, _node("user", [{"kind": "text", "text": body}])))
                delegated.append(("p", f"{PREFIX}ses-d{i}", Json({"type": "user", "message": {"content": body}}), ts))
                remote.append((f"{PREFIX}r{i}-{j}", f"{PREFIX}r{i}", j, "message.user", Json({"content": body}), ts))
        execute_values(cur, "INSERT INTO sessions(id,sdk_session_id,title,owner_device_id) VALUES %s", sessions)
        execute_values(cur, "INSERT INTO fluid_session_nodes(session_id,node_id,ts,message) VALUES %s", native)
        execute_values(cur, "INSERT INTO session_store_entries(project_key,session_id,entry,created_at) VALUES %s",
                       delegated, template="(%s,%s,%s,to_timestamp(%s))")
        execute_values(cur, "INSERT INTO session_events(id,session_id,seq,event_type,payload,created_at) VALUES %s",
                       remote, template="(%s,%s,%s,%s,%s,to_timestamp(%s))")
        cur.execute("ANALYZE session_recall_text")


@pytest.mark.parametrize("terms", [
    ["recallneedle"],
    ["recallneedle", "quokkaneedle", "capybaraneedle"],
    ["東京"],
    ["50%_complete"],
    ["absentneedle"],
])
def test_indexed_search_ranks_exactly_like_the_legacy_query(recall, terms):
    from app.db import base, session_recall

    _corpus()
    with base.get_db() as conn:
        assert not session_recall.ready(conn.cursor())
    legacy = [asdict(h) for h in recall._search_sync(terms, 5, f"{PREFIX}r0")]
    _backfill_all()
    indexed = [asdict(h) for h in recall._search_sync(terms, 5, f"{PREFIX}r0")]
    assert indexed == legacy
    if terms != ["absentneedle"]:
        assert indexed


def _newest_since(monkeypatch, since):
    """As on a large table: read whole only what is newer than ``since``."""
    from app.db import session_recall

    monkeypatch.setattr(session_recall, "newest_slice", lambda cur: (since, 0.02))


def test_common_term_reads_newest_rows_but_keeps_rare_matches(recall, monkeypatch):
    from app.db import base

    with base.get_db() as conn:
        cur = conn.cursor()
        rows = [(f"{PREFIX}old", "0", 1.0, _node("user", [{"kind": "text", "text": "commonword rareword"}]))]
        rows += [(f"{PREFIX}new{i}", str(j), 100.0 + i * 10 + j,
                  _node("user", [{"kind": "text", "text": "commonword"}]))
                 for i in range(10) for j in range(3)]
        execute_values(cur, "INSERT INTO fluid_session_nodes(session_id,node_id,ts,message) VALUES %s", rows)
        cur.execute("ANALYZE session_recall_text")
    _backfill_all()
    _newest_since(monkeypatch, 190.0)
    monkeypatch.setattr(recall, "_SEARCH_ARM_ROWS", 4)
    # Only the 4 newest of the 31 rows holding the common term are read...
    common = recall._search_sync(["commonword"], 5, None)
    assert {h.session_id for h in common} == {f"{PREFIX}new9", f"{PREFIX}new8"}
    # ...but a rarer term is still looked up through the whole history, so an
    # old session matching both terms ranks first.
    both = recall._search_sync(["commonword", "rareword"], 5, None)
    assert both[0].session_id == f"{PREFIX}old" and both[0].best == 2


def test_terms_across_piece_boundaries_and_longer_than_the_overlap(recall):
    from app.db import base, session_recall

    stride = session_recall.CHUNK_CHARS - session_recall.CHUNK_OVERLAP
    straddler = "boundaryquokka"
    long_term = "longterm" + "abc" * 60  # far longer than the overlap, no whitespace
    text = ("a" * (session_recall.CHUNK_CHARS - 5) + straddler + " "
            + "b" * (2 * stride - session_recall.CHUNK_CHARS - len(straddler) - 30) + long_term + " tail")
    sid = PREFIX + "long"
    with base.get_db() as conn:
        cur = conn.cursor()
        cur.execute("INSERT INTO fluid_session_nodes(session_id,node_id,ts,message) VALUES (%s,%s,%s,%s)",
                    (sid, "0", 1.0, _node("user", [{"kind": "text", "text": text}])))
        cur.execute("SELECT part, length(body) AS n FROM session_recall_text WHERE session_id = %s ORDER BY part",
                    (sid,))
        parts = [dict(r) for r in cur.fetchall()]
        assert len(parts) >= 3 and max(p["n"] for p in parts) <= session_recall.CHUNK_CHARS
    _backfill_all()
    for terms in ([straddler], [long_term], [straddler, long_term]):
        hits = recall._search_sync(terms, 5, None)
        assert [(h.session_id, h.best) for h in hits] == [(sid, len(terms))]


def test_sql_session_cut_keeps_the_python_top_sessions(recall, monkeypatch):
    """Only the arm's best sessions by the scorer's own keys are fetched."""
    terms = ["recallneedle", "quokkaneedle", "capybaraneedle"]
    _corpus()
    legacy = [asdict(h) for h in recall._search_sync(terms, 5, None)]
    _backfill_all()
    monkeypatch.setattr(recall, "_SEARCH_FETCH_SESSIONS", 4)
    indexed = [asdict(h) for h in recall._search_sync(terms, 5, None)]
    # Each arm contributes its top 4; the merged ranking's head is unchanged.
    assert indexed[:4] == legacy[:4]
    assert len({h["session_id"] for h in indexed if h["session_id"].startswith(PREFIX + "ses-n")}) == 4


def test_scoped_reader_keeps_its_older_sessions_under_the_common_term_cap(recall, monkeypatch):
    """The newest-first cap applies to what the reader may see, not to the
    owner's newer sessions it would drop afterwards."""
    from app.db import base

    with base.get_db() as conn:
        cur = conn.cursor()
        sessions = [(f"{PREFIX}own{i}", f"{PREFIX}ownses{i}", None, None, None) for i in range(10)]
        sessions += [(f"{PREFIX}key{i}", f"{PREFIX}keyses{i}", "rp-user", None, None) for i in range(2)]
        sessions += [(f"{PREFIX}keychat", f"{PREFIX}keychatses", "rp-user", None, None),
                     (f"{PREFIX}keywork", f"{PREFIX}keyworkses", None, True, f"{PREFIX}key0")]
        cur.execute("INSERT INTO api_users(id,name,api_key_hash) VALUES ('rp-user','Key','x')")
        execute_values(cur, "INSERT INTO sessions(id,sdk_session_id,api_user_id,is_worker,parent_session_id) "
                       "VALUES %s", sessions)
        rows = [(f"{PREFIX}ownses{i}", str(j), 100.0 + i * 10 + j, _node("user", [{"kind": "text", "text": "commonword"}]))
                for i in range(10) for j in range(3)]
        rows += [(f"{PREFIX}keyses{i}", "0", 1.0 + i, _node("user", [{"kind": "text", "text": "commonword"}]))
                 for i in range(2)]
        rows.append((f"{PREFIX}keyworkses", "0", 5.0, _node("user", [{"kind": "text", "text": "commonword"}])))
        execute_values(cur, "INSERT INTO fluid_session_nodes(session_id,node_id,ts,message) VALUES %s", rows)
    _backfill_all()
    _newest_since(monkeypatch, 190.0)
    monkeypatch.setattr(recall, "_SEARCH_ARM_ROWS", 4)
    scoped = recall._search_sync(["commonword"], 5, f"{PREFIX}keychat")
    assert {h.session_id for h in scoped} == {f"{PREFIX}keyses0", f"{PREFIX}keyses1", f"{PREFIX}keyworkses"}
    owner = recall._search_sync(["commonword"], 5, None)
    assert {h.session_id for h in owner} == {f"{PREFIX}ownses9", f"{PREFIX}ownses8"}


def _vacuum(*tables):
    """Fresh visibility map and statistics: dead rows other suites left in the
    shared database would otherwise inflate the buffer counts."""
    import os

    conn = psycopg2.connect(os.environ["TEST_POSTGRES_DSN"])
    try:
        conn.autocommit = True
        for table in tables:
            conn.cursor().execute(f"VACUUM ANALYZE {table}")
    finally:
        conn.close()


def _buffers(cur, sql, params):
    cur.execute("EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) " + sql, params)
    plan = cur.fetchone()["QUERY PLAN"][0]["Plan"]
    return plan["Shared Hit Blocks"] + plan["Shared Read Blocks"], plan["Actual Rows"]


def test_common_term_over_long_transcripts_reads_bounded_buffers(recall, monkeypatch):
    """The #2084 shape: a common word in many long tool outputs. Legacy recall
    detoasted every matching transcript; the projection reads the newest
    pieces only."""
    from hashlib import md5

    from app.db import base

    with base.get_db() as conn:
        cur = conn.cursor()
        rows = []
        for i in range(400):
            filler = " ".join(md5(f"{i}-{k}".encode()).hexdigest() for k in range(600))  # ~20 KB
            rows.append((f"{PREFIX}big{i % 40}", str(i), float(i), _node("user", [
                {"kind": "reasoning", "encrypted": md5(str(i).encode()).hexdigest() * 200},
                {"kind": "toolresultblock", "content": [{"kind": "text", "text": f"commonword {filler}"}]},
            ])))
        execute_values(cur, "INSERT INTO fluid_session_nodes(session_id,node_id,ts,message) VALUES %s", rows)
    _backfill_all()
    _vacuum("fluid_session_nodes", "session_recall_text")
    with base.get_db() as conn:
        cur = conn.cursor()
        legacy, legacy_rows = _buffers(
            cur, "SELECT session_id FROM fluid_session_nodes WHERE session_id LIKE %s AND message::text ILIKE %s",
            [PREFIX + "big%", "%commonword%"])
        sql, params = recall._recall_matches("n", "session_id LIKE %s", [PREFIX + "big%"],
                                             [recall._like_pattern("commonword")], groups=[(0,)], limit=50)
        indexed, indexed_rows = _buffers(cur, f"SELECT * FROM ({sql}) m", params)
    assert legacy_rows == 400 and indexed_rows == 50
    assert indexed * 5 < legacy, (indexed, legacy)
    hits = recall._search_sync(["commonword"], 5, None)
    assert hits and all(h.session_id.startswith(PREFIX + "big") for h in hits)


def test_stopped_words_are_no_ones_history_on_either_search_path(recall):
    from app.db import base

    sid = PREFIX + "stopped"
    with base.get_db() as conn:
        cur = conn.cursor()
        cur.execute("INSERT INTO sessions(id,sdk_session_id,title,owner_device_id) VALUES (%s,%s,%s,%s)",
                    (sid, None, "t", "test-remote"))
        cur.execute(
            "INSERT INTO session_events(id,session_id,seq,event_type,payload) VALUES (%s,%s,%s,%s,%s),(%s,%s,%s,%s,%s)",
            (PREFIX + "real", sid, 1, "message.user", Json({"content": "deliveredneedle"}),
             PREFIX + "kept", sid, 2, "message.user", Json({"content": "stoppedneedle", "not_sent": True})),
        )
    legacy = [(recall._search_sync([term], 5, None), term) for term in ("deliveredneedle", "stoppedneedle")]
    _backfill_all()
    indexed = [(recall._search_sync([term], 5, None), term) for term in ("deliveredneedle", "stoppedneedle")]
    for found in (legacy, indexed):
        assert [h.session_id for h in found[0][0]] == [sid]
        assert found[1][0] == []


def test_a_reply_cut_short_is_not_joined_to_its_retry_on_either_search_path(recall):
    from app.db import base

    sid = PREFIX + "crashed"
    with base.get_db() as conn:
        cur = conn.cursor()
        cur.execute("INSERT INTO sessions(id,sdk_session_id,title,owner_device_id) VALUES (%s,%s,%s,%s)",
                    (sid, None, "t", "test-remote"))
        execute_values(cur, "INSERT INTO session_events(id,session_id,seq,event_type,payload) VALUES %s", [
            (f"{PREFIX}c{seq}", sid, seq, kind, Json(payload)) for seq, (kind, payload) in enumerate([
                ("turn.started", {}), ("message.user", {"content": "gluedneedle"}),
                ("assistant.text_delta", {"text": "gluedneedle cut"}),
                ("system.note", {"subtype": "provider_retry", "data": {"cause": "connection_dropped"}}),
                ("turn.started", {}), ("assistant.text_delta", {"text": "short gluedneedle"}),
            ], 1)])

    def words():
        hit, = recall._search_sync(["gluedneedle"], 5, None)
        return sorted(hit.texts)

    apart = [("assistant", "gluedneedle cut"), ("assistant", "short gluedneedle"), ("user", "gluedneedle")]
    assert words() == apart
    _backfill_all()
    assert words() == apart
    with base.get_db() as conn:
        cur = conn.cursor()
        assert [(m.role, m.text) for m in recall._event_recall_rows(cur, sid)] == [
            ("user", "gluedneedle"), ("assistant", "gluedneedle cut"), ("assistant", "short gluedneedle")]
        assert recall._event_preview_sync(cur, sid) == ("short gluedneedle", 3)


@pytest.mark.parametrize("together", [0.0, 10.0])
@pytest.mark.parametrize("rising", [False, True])
def test_word_groups_cover_every_piece_that_could_beat_the_best_chats(recall, monkeypatch, together, rising):
    monkeypatch.setattr(recall, "_SEARCH_ARM_ROWS", 10 ** 9)
    monkeypatch.setattr(recall, "_SEARCH_LOOKUP_ROWS", 5_000)
    rng = random.Random(3)
    for words in (1, 4, 7):
        for beat in range(1, words + 1):
            arm = recall._SearchArm("n", "t", "TRUE", [], together=together)
            arm.newest.update(sum((rng.random() < 0.7 / (w + 1)) << w for w in range(words)) for _ in range(500))
            arm.share = 0.02
            # The bar rises to ``beat`` while the lookups run.
            now, read = 1 if rising else beat, []
            while groups := arm.next_lookup(words, now):
                read += [(group, now) for group in groups]
                now = min(beat, now + 1)
            assert len(read) == len({group for group, _ in read})
            missed = [hits for hits in range(1 << words) if hits.bit_count() >= beat and not any(
                hits.bit_count() >= at_least and all(hits >> i & 1 for i in group) for group, at_least in read)]
            # The bar only rises when there was a lookup to raise it.
            assert read and (now < beat or not missed), (words, beat, read)


def test_common_and_short_words_score_a_chat_but_never_choose_one(recall, monkeypatch):
    from app.db import base

    assert recall._finding_terms("why is the pr quokkaneedle v2 #41 #4127 ?".split()) == ["quokkaneedle", "#4127"]
    with base.get_db() as conn:
        execute_values(conn.cursor(), "INSERT INTO fluid_session_nodes(session_id,node_id,ts,message) VALUES %s", [
            (PREFIX + sid, "0", ts, _node("user", [{"kind": "text", "text": text}])) for sid, ts, text in (
                ("chat-old", 1.0, "why the thing"), ("chat-both", 2.0, "why the quokkaneedle"),
                ("chat-one", 300.0, "a quokkaneedle"), ("chat-new", 301.0, "why the thing"))])
    _backfill_all()
    _newest_since(monkeypatch, 200.0)
    hits = recall._search_sync(["why", "the", "quokkaneedle"], 5, None)
    assert [(h.session_id, h.best) for h in hits] == [(PREFIX + "chat-both", 3), (PREFIX + "chat-one", 1)]
    # Nothing but common words: the newest rows only.
    assert [h.session_id for h in recall._search_sync(["why", "the"], 5, None)] == [PREFIX + "chat-new"]


def test_newest_slice_comes_from_statistics_and_only_on_a_large_table(recall, monkeypatch):
    from app.db import base, session_recall

    with base.get_db() as conn:
        execute_values(conn.cursor(), "INSERT INTO fluid_session_nodes(session_id,node_id,ts,message) VALUES %s",
                       [(PREFIX + "ses", str(i), 1e12 + i, _node("user", [{"kind": "text", "text": "row"}]))
                        for i in range(1000)])
    _vacuum("session_recall_text")
    with base.get_db() as conn:
        assert session_recall.newest_slice(conn.cursor()) == (None, 1.0)
        monkeypatch.setattr(session_recall, "NEWEST_MIN_ROWS", 500)
        since, share = session_recall.newest_slice(conn.cursor())
    assert share == session_recall.NEWEST_SHARE and 1e12 + 900 < since < 1e12 + 1000


@pytest.mark.parametrize("found", [True, False])
def test_a_search_out_of_time_returns_what_it_found(recall, monkeypatch, found):
    from app.db import base

    with base.get_db() as conn:
        execute_values(conn.cursor(), "INSERT INTO fluid_session_nodes(session_id,node_id,ts,message) VALUES %s", [
            (PREFIX + sid, "0", ts, _node("user", [{"kind": "text", "text": "quokkaneedle"}]))
            for sid, ts in (("old", 1.0), ("new", 300.0 if found else 2.0))])
    _backfill_all()
    _newest_since(monkeypatch, 200.0)
    monkeypatch.setattr(recall, "_SEARCH_FIND_SECONDS", 1.0)
    matches = recall._recall_matches

    def slow_lookup(*args, groups=None, **kwargs):
        if groups:
            return "SELECT 's', 'k', 0.0, 0 FROM pg_sleep(30)", []
        return matches(*args, **kwargs)

    monkeypatch.setattr(recall, "_recall_matches", slow_lookup)
    if found:
        hits = recall._search_sync(["quokkaneedle"], 5, None)
        assert isinstance(hits, recall.PartialSessionSearchHits)
        assert [h.session_id for h in hits] == [PREFIX + "new"]
    else:
        with pytest.raises(recall.SessionSearchTimedOut, match="took too long.*fewer or rarer words"):
            recall._search_sync(["quokkaneedle"], 5, None)


def test_a_remote_reply_is_joined_around_its_match_without_the_rest_of_the_chat(recall, monkeypatch):
    from app.db import base

    sid = PREFIX + "streamed"
    reply = "the capybaraneedle eats quokkaneedle leaves"
    parts = [reply[i:i + 6] for i in range(0, len(reply), 6)]
    texts = [f"filler {i} " for i in range(400)] + parts + [f" more {i}" for i in range(400)]
    with base.get_db() as conn:
        cur = conn.cursor()
        cur.execute("INSERT INTO sessions(id,sdk_session_id,title,owner_device_id) VALUES (%s,%s,%s,%s)",
                    (sid, None, "t", "test-remote"))
        rows = [("turn.started", {}), ("message.user", {"content": "eats leaves"})]
        rows += [("assistant.text_delta", {"text": text}) for text in texts]
        execute_values(cur, "INSERT INTO session_events(id,session_id,seq,event_type,payload) VALUES %s",
                       [(f"{PREFIX}s{seq}", sid, seq, kind, Json(payload)) for seq, (kind, payload) in enumerate(rows)])
    _backfill_all()
    folded = []
    fold = recall._fold_events
    monkeypatch.setattr(recall, "_fold_events", lambda rows: folded.append(len(rows)) or fold(rows))
    hit, = recall._search_sync(["eats", "leaves", "quokkaneedle"], 5, None)
    assert hit.best == 3 and any(reply in text for _role, text in hit.texts)
    assert sum(folded) < 200


def test_raw_transcript_search_out_of_time_keeps_the_finished_part(recall, monkeypatch):
    from app.db import base

    with base.get_db() as conn:
        execute_values(conn.cursor(), "INSERT INTO fluid_session_nodes(session_id,node_id,ts,message) VALUES %s",
                       [(PREFIX + "raw", "0", 1.0, _node("user", [{"kind": "text", "text": "quokkaneedle"}]))])
    top_rows = recall._top_rows

    def slow_second_arm(cur, table, *args):
        if table == "session_store_entries":
            cur.execute("SET LOCAL statement_timeout = 50")
            cur.execute("SELECT pg_sleep(30)")
        return top_rows(cur, table, *args)

    monkeypatch.setattr(recall, "_top_rows", slow_second_arm)
    hits = recall._search_sync(["quokkaneedle"], 5, None)
    assert isinstance(hits, recall.PartialSessionSearchHits)
    assert [h.session_id for h in hits] == [PREFIX + "raw"]
    with pytest.raises(recall.SessionSearchTimedOut, match="index is still being built"):
        recall._search_sync(["absentneedle"], 5, None)


def test_best_passage_counts_words_close_together():
    from app.db.session_recall import PASSAGE_CHARS, best_passage

    far = " " * PASSAGE_CHARS
    assert best_passage("nothing here", ["quokka"]) == (0, 0)
    assert best_passage("a quokka eats", ["quokka", "eats", "quokka", ""]) == (2, len("quokka eats"))
    assert best_passage("quokka" + far + "eats", ["quokka", "eats"])[0] == 1
    # The tightest place wins, wherever the words also turn up.
    assert best_passage("quokka leaf " + far + "eats quokka quokka leaf" + far + "eats",
                        ["quokka", "eats", "leaf"]) == (3, len("eats quokka quokka leaf"))

    # Against the definition: the best run between any two word places.
    rng = random.Random(5)
    for _ in range(200):
        terms = rng.sample(["ab", "bc", "abc", "d", "ca"], 3)
        text = "".join(rng.choice("abcd ") for _ in range(40))
        spans = [(sum(t in text[a:b] for t in terms), a - b) for a in range(40) for b in range(a + 1, 41)]
        want, chars = max(spans)
        assert best_passage(text, terms)[0] == want
        assert not want or best_passage(text, terms)[1] >= -chars


def test_a_paragraph_beats_a_long_output_with_the_words_strewn_through_it(recall):
    from app.db import base

    words = ["quokkaneedle", "capybaraneedle", "recallneedle"]
    strewn = " ".join(word + " filler" * 300 for word in words * 3)
    with base.get_db() as conn:
        execute_values(conn.cursor(), "INSERT INTO fluid_session_nodes(session_id,node_id,ts,message) VALUES %s", [
            (PREFIX + sid, "0", ts, _node("user", [{"kind": "text", "text": text}])) for sid, ts, text in (
                ("near", 1.0, "the quokkaneedle met a capybaraneedle near the recallneedle"),
                ("tight", 0.0, " ".join(words)), ("log", 9.0, strewn))])
    legacy = [h.session_id for h in recall._search_sync(words, 5, None)]
    _backfill_all()
    indexed = [h.session_id for h in recall._search_sync(words, 5, None)]
    assert indexed == legacy == [PREFIX + "tight", PREFIX + "near", PREFIX + "log"]
