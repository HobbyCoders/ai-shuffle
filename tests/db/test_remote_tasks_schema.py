"""remote_tasks.init_schema runs on every use, from concurrent threads.

An upgraded worker's first burst of remote Task starts all find the newer
columns missing at once; each must still succeed, and the columns are added
exactly once.
"""
import threading

from app.db import remote_tasks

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
