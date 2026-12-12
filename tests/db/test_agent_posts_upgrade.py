"""Existing ``agent_posts`` and release tables gain their new columns on upgrade (#2261 T3, T4).

``init_database`` reruns the column pass only when the stored migration
fingerprint differs from this build's, so ``app/db/agent_posts.py`` must be
part of the fingerprint: an edit there alone has to reach a database that
already carries the previous build's value. Exercised through the real
``init_database()`` against the SQLite shim, like the neighbouring tests.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from app.db import agent_posts, database
from tests.db.migration_helpers import column_names

NEW_COLUMNS = {"revision", "done", "files", "updated_at", "alerted_at"}


def _previous_build_table(conn) -> None:
    """``agent_posts`` as the build before this one made it, with one delivered post."""
    conn.execute("DROP TABLE agent_posts")
    conn.execute("""CREATE TABLE agent_posts (
        id TEXT PRIMARY KEY, agent_id TEXT NOT NULL, watch_id TEXT, run_session_id TEXT,
        trigger TEXT, text TEXT NOT NULL, duration_ms BIGINT, cost_usd DOUBLE PRECISION,
        status TEXT NOT NULL DEFAULT 'pending', proposed_actions JSONB, task_id TEXT,
        event_id TEXT NOT NULL UNIQUE, session_id TEXT,
        created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP, posted_at TIMESTAMPTZ,
        kind TEXT NOT NULL DEFAULT 'post', release_id TEXT, released_at TIMESTAMPTZ
    )""")
    conn.execute(
        "INSERT INTO agent_posts (id,agent_id,text,status,event_id,session_id) "
        "VALUES ('old-1','agent-1','Delivered before the upgrade','posted','agent-post:old-1','chat-1')"
    )
    conn.execute("DROP TABLE agent_post_releases")
    conn.execute("""CREATE TABLE agent_post_releases (
        id TEXT PRIMARY KEY, agent_id TEXT NOT NULL,
        created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP, announced_at TIMESTAMPTZ
    )""")
    conn.execute("INSERT INTO agent_post_releases (id,agent_id,announced_at) "
                 "VALUES ('release-1','agent-1',CURRENT_TIMESTAMP)")
    conn.execute("UPDATE system_settings SET value='from-the-previous-build' WHERE key=?",
                 (database.MIGRATIONS_FINGERPRINT_KEY,))
    conn.commit()


def test_an_existing_table_gains_the_columns_and_keeps_its_posts(mock_db) -> None:
    conn = mock_db
    database.init_database()
    _previous_build_table(conn)
    assert not NEW_COLUMNS & column_names(conn, "agent_posts")
    assert "alerted" not in column_names(conn, "agent_post_releases")

    database.init_database()

    assert NEW_COLUMNS <= column_names(conn, "agent_posts")
    assert "alerted" in column_names(conn, "agent_post_releases")
    # A release announced before the column existed still counts as this morning's alert.
    assert agent_posts.announced_since("agent-1", datetime.now(timezone.utc) - timedelta(hours=1))
    old = agent_posts.get("old-1")
    assert (old["text"], old["status"], old["revision"], old["done"]) == (
        "Delivered before the upgrade", "posted", 0, False)
    assert old["files"] is None and old["alerted_at"] is None
    # The upgraded table takes a progress line and its updates.
    agent_posts.upsert_progress("agent-1", "task-progress:t", "Step 1", task_id="t")
    agent_posts.upsert_progress("agent-1", "task-progress:t", "Step 2", task_id="t")
    row = agent_posts.get("task-progress:t")
    assert (row["revision"], row["event_id"], row["text"]) == (2, "agent-post:task-progress:t:2", "Step 2")
    database.init_database()  # A second boot is a no-op.
    assert agent_posts.get("old-1")["revision"] == 0


def test_the_post_table_source_is_part_of_the_migration_fingerprint(monkeypatch) -> None:
    before = database.migrations_fingerprint()
    original = database.Path.read_bytes

    def changed(path):
        content = original(path)
        return content + b"\n# a new column" if path == database.Path(agent_posts.__file__) else content

    monkeypatch.setattr(database.Path, "read_bytes", changed)
    assert database.migrations_fingerprint() != before
