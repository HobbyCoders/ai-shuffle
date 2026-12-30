"""Child process that dies in the middle of a table rebuild (not collected by pytest).

    python table_rebuild_child.py <table> <stage>

Runs the real rebuild of ``<table>`` on the disposable TEST_POSTGRES_DSN and
kills its own process (SIGKILL, no cleanup of any kind) when it reaches
``<stage>``: a name ``app.db.table_rebuild._reached`` is called with, or
``swapping``, inside the last transaction just before it commits.
"""
import os
from pathlib import Path
import signal
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))


def main(table: str, stage: str) -> None:
    from app.db import base, history_indexing, table_rebuild

    connection = base.parse_database_url(os.environ["TEST_POSTGRES_DSN"])
    assert connection["host"] == "127.0.0.1"
    object.__setattr__(base.settings, "get_database_connection", lambda: dict(connection))
    # The disposable cluster is not laid out like a worker's managed database.
    history_indexing._volumes = lambda cur, size: []
    table_rebuild.TABLES = (table,)
    table_rebuild.MIN_RECLAIM_BYTES = 0
    table_rebuild.MIN_RECLAIM_SHARE = -100.0
    table_rebuild.BATCH_ROWS = 20
    table_rebuild.VERIFY_ROWS = 20
    table_rebuild.DELETE_SECONDS = 0

    def die() -> None:
        os.kill(os.getpid(), signal.SIGKILL)

    if stage == "swapping":
        restore = table_rebuild._Rebuild._restore_names

        def restore_and_die(self) -> None:
            restore(self)
            die()

        table_rebuild._Rebuild._restore_names = restore_and_die

    def reached(name: str) -> None:
        if name == stage:
            die()
        if name == "copied" and stage == "some deletes applied":
            # Three rows that the copy brought back; the kill comes after the first.
            with base.get_db() as conn:
                cur = conn.cursor()
                shadow, columns = table + table_rebuild.SHADOW, table_rebuild._columns(cur, table)
                values = ", ".join("'back-' || n" if name == "id" else name for name in columns)
                cur.execute(f"INSERT INTO {shadow} ({', '.join(columns)}) SELECT {values} FROM "
                            f"(SELECT * FROM {shadow} LIMIT 1) t, generate_series(1, 3) n")
                cur.execute(f"INSERT INTO {table}{table_rebuild.DELETED} SELECT 'back-' || n FROM generate_series(1, 3) n")

    table_rebuild._reached = reached
    base.init_pool(min_conn=1, max_conn=6)
    print(table_rebuild.run_pass(), flush=True)


if __name__ == "__main__":
    main(*sys.argv[1:])
