"""Remote Task schema creation, upgrades and idle sweep costs."""
import sqlite3
import threading

from app.db import remote_tasks
from tests.pg_shim import ShimConnection


def test_fresh_schema_matches_startup(bare_db):
    def schema(db):
        # Includes constraints and indexes, not just the column names.
        return [tuple(row) for row in db.execute(
            "SELECT type, name, sql FROM sqlite_master WHERE tbl_name IN "
            "('remote_tasks','remote_task_children','remote_task_never_started') ORDER BY name"
        )]

    standalone = sqlite3.connect(":memory:")
    standalone.row_factory = sqlite3.Row
    try:
        remote_tasks.init_schema(ShimConnection(standalone))
        assert schema(standalone) == schema(bare_db)
    finally:
        standalone.close()


def test_idle_sweeps_only_read_their_rows(mock_db):
    remote_tasks.init_schema()
    statements = []
    mock_db.set_trace_callback(statements.append)
    try:
        assert remote_tasks.running_children() == []
        assert remote_tasks.due_reports() == []
        assert remote_tasks.tracked_dispatches() == []
        assert remote_tasks.unfinished_never_started() == []
        assert remote_tasks.pending_stops() == []
    finally:
        mock_db.set_trace_callback(None)
    assert len(statements) <= 5
    assert all(sql.startswith("SELECT") for sql in statements)


# remote_task_children as it shipped, before the S8 and scope columns.
_OLD_CHILDREN = """CREATE TABLE remote_task_children (
    worker_session_id TEXT PRIMARY KEY,
    parent_device_id TEXT NOT NULL,
    state TEXT NOT NULL,
    completion_id TEXT,
    report TEXT,
    attempts INTEGER NOT NULL DEFAULT 0,
    next_attempt_at TEXT,
    last_error TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL)"""


def test_concurrent_first_use_after_upgrade_adds_each_column_once(mock_db):
    mock_db.execute("DROP TABLE IF EXISTS remote_task_children")
    mock_db.execute(_OLD_CHILDREN)
    mock_db.commit()

    threads, errors = 16, []
    barrier = threading.Barrier(threads)

    def first_use():
        barrier.wait()
        try:
            remote_tasks.init_schema()
        except Exception as exc:  # noqa: BLE001 — collected and asserted below
            errors.append(exc)

    workers = [threading.Thread(target=first_use) for _ in range(threads)]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(timeout=60)

    assert errors == []
    columns = {row[1] for row in mock_db.execute("PRAGMA table_info(remote_task_children)")}
    assert set(remote_tasks._TARGET_ADDED) <= columns
