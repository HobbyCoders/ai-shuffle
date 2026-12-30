"""Removing an unfinished table rebuild while the disk stalls, and across a crash.

Both need a private cluster: one commit hangs with its locks held, as on a disk
that does not answer (see ``test_event_write_lock_timeout_postgres``), and the
server loses the log it had not written yet.
"""
import os
import signal
import threading
import time

import psycopg2
import pytest

from app.db import base, history_indexing
from app.db import table_rebuild as rebuild
from tests.db import test_table_rebuild_postgres as suite
from tests.db.postgres_harness import requires_real_pg
from tests.db.test_event_write_lock_timeout_postgres import cluster  # noqa: F401

pytestmark = requires_real_pg
TABLE = "sync_records"


@pytest.fixture(autouse=True)
def small_table(monkeypatch):
    monkeypatch.setattr(rebuild, "TABLES", (TABLE,))
    monkeypatch.setattr(rebuild, "MIN_RECLAIM_BYTES", -2 ** 40)
    monkeypatch.setattr(rebuild, "MIN_RECLAIM_SHARE", -100.0)
    monkeypatch.setattr(history_indexing, "_volumes", lambda cur, size: [])
    suite.run(f"TRUNCATE {TABLE}")
    suite.run("DELETE FROM system_settings WHERE key = %s", (rebuild.STATE_KEY,))
    suite.seed(TABLE, 20)


def test_a_disk_stall_during_clean_up_holds_no_writer(monkeypatch):
    done, stalls = threading.Event(), []

    def disk():
        """The first commit that waits for the disk does so for longer than a writer waits."""
        with suite.connection() as conn, conn.cursor() as cur:
            conn.autocommit = True
            while not done.wait(0.02):
                cur.execute("SELECT pid FROM pg_stat_activity WHERE wait_event = 'SyncRep'")
                for row in cur.fetchall():
                    if not stalls:
                        done.wait(6.5)
                    stalls.append(row["pid"])
                    cur.execute("SELECT pg_cancel_backend(%s)", (row["pid"],))  # only ends the wait

    def refused(self):
        self.cur.execute("SET synchronous_commit = on")
        # A writer in the middle of its transaction: clean-up has to wait for it.
        writer = psycopg2.connect(**base.settings.get_database_connection())
        suite.insert(writer.cursor(), TABLE, "rebuild-open", 1)
        threading.Timer(1.0, writer.close).start()
        raise rebuild._Refused("no space")

    monkeypatch.setattr(rebuild._Rebuild, "_copy", refused)
    stalling = threading.Thread(target=disk)
    stalling.start()
    try:
        with suite.busy_writer(TABLE) as waits:
            result = rebuild.run_pass()
    finally:
        done.set()
        stalling.join(10)
    assert result["result"] == "kept the original" and stalls, result
    assert max(waits) < 2, max(waits)
    assert 800 < result["longest_lock_ms"] < 2000, "clean-up counts too"
    assert suite.leftovers() == []


def test_a_crash_that_undoes_the_trigger_drop_is_cleaned_up_at_the_next_start(monkeypatch):
    """Its commit does not wait for the disk, so a crash right after it can lose it."""
    with history_indexing._online_cursor(rebuild.LOCK_NAME, schema_lock=False) as cur:
        rebuild._session_settings(cur)
        unfinished = rebuild._Rebuild(cur, TABLE, 0, None)
        unfinished._with_lock(unfinished._create)
    whole, rows = suite.leftovers(), suite.fingerprint(TABLE)
    trigger = {"name": TABLE + rebuild.MIRROR}
    assert whole.count(trigger) == 2  # the trigger and its function
    writers = [row["pid"] for row in suite.run(
        "SELECT pid FROM pg_stat_activity WHERE backend_type IN ('walwriter', 'background writer', 'checkpointer')")]
    assert len(writers) == 3
    transaction, before_crash = rebuild._transaction, []

    def crash_before_the_second(cur):
        if not before_crash:
            for pid in writers:  # nothing else may write the log now
                os.kill(pid, signal.SIGSTOP)
            before_crash.append(None)
            return transaction(cur)
        before_crash[0] = suite.leftovers()
        for pid in writers:  # PostgreSQL then ends everyone and recovers from the log
            os.kill(pid, signal.SIGKILL)
        raise psycopg2.OperationalError("crashed")

    with monkeypatch.context() as patched:
        patched.setattr(rebuild, "_transaction", crash_before_the_second)
        assert not rebuild.clean_up()
    base.close_pool()
    deadline = time.monotonic() + 30
    while True:
        try:
            after = suite.leftovers()
            break
        except psycopg2.OperationalError:  # still recovering
            assert time.monotonic() < deadline
            time.sleep(0.1)
    base.init_pool(min_conn=1, max_conn=8)
    assert before_crash[0].count(trigger) == 1, "the trigger was dropped, its function not yet"
    assert after == whole, "the crash lost nothing, so this test proves nothing"
    with suite.connection() as conn, conn, conn.cursor() as cur:
        suite.insert(cur, TABLE, "rebuild-after", 1)  # the app writes before the clean-up
        cur.execute(f"DELETE FROM {TABLE} WHERE origin_device_id = 'rebuild-after'")
    assert rebuild.clean_up()
    assert suite.leftovers() == [] and suite.fingerprint(TABLE) == rows
