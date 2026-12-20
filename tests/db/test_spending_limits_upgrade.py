"""Existing kept-spend and job-mark tables gain the pending attribution
columns on upgrade (R9 S5).

``init_database`` reruns the column pass only when the stored migration
fingerprint differs from this build's, so ``app/db/spending_limits.py`` must
be part of the fingerprint: an edit there alone has to reach a database that
already carries the previous build's value. Exercised through the real
``init_database()`` against the SQLite shim, like the neighbouring tests;
``tests/db/test_assistant_postgres.py`` does the same on real PostgreSQL.
"""

from __future__ import annotations

from typing import Any

from pytest import MonkeyPatch

from app.core import spending_limits as accounting
from app.db import database
from app.db import spending_limits as limits_db
from tests.db.migration_helpers import column_names

NEW_CARRY_COLUMNS = {"pending_owner_device", "pending_if_ours"}


def previous_build_fingerprint(monkeypatch: MonkeyPatch) -> str:
    """The fingerprint of the build before the pending columns: this build's
    sources, with ``spending_limits.py`` read as it was then."""
    original = database.Path.read_bytes
    mine = database.Path(limits_db.__file__)

    def as_before(path: Any) -> bytes:
        content = original(path)
        if path != mine:
            return content
        return b"\n".join(line for line in content.split(b"\n") if b"pending_" not in line)

    with monkeypatch.context() as patched:
        patched.setattr(database.Path, "read_bytes", as_before)
        return database.migrations_fingerprint()


def _previous_build_tables(conn: Any, fingerprint: str) -> None:
    """The kept-spend and job-mark tables as the previous build made them,
    with one kept row and one mark, and that build's fingerprint stored."""
    conn.execute("DROP TABLE assistant_limit_carry")
    conn.execute("""CREATE TABLE assistant_limit_carry (
        key TEXT PRIMARY KEY, assistant_id TEXT NOT NULL, session_id TEXT NOT NULL,
        cost_usd DOUBLE PRECISION NOT NULL, booked_at TIMESTAMPTZ NOT NULL,
        created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP)""")
    conn.execute("INSERT INTO assistant_limit_carry (key, assistant_id, session_id, cost_usd, booked_at)"
                 " VALUES ('old-1', ?, 's-old', 0.7, CURRENT_TIMESTAMP)", (accounting.assistant_id(),))
    conn.execute("DROP TABLE assistant_job_marks")
    conn.execute("""CREATE TABLE assistant_job_marks (
        session_id TEXT PRIMARY KEY, assistant_id TEXT NOT NULL,
        created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP)""")
    conn.execute("INSERT INTO assistant_job_marks (session_id, assistant_id) VALUES ('child-old', 'me')")
    conn.execute("UPDATE system_settings SET value=? WHERE key=?",
                 (fingerprint, database.MIGRATIONS_FINGERPRINT_KEY))
    conn.commit()


def test_an_existing_install_gains_the_pending_columns_and_keeps_its_rows(
    mock_db: Any, monkeypatch: MonkeyPatch,
) -> None:
    conn = mock_db
    database.init_database()
    _previous_build_tables(conn, previous_build_fingerprint(monkeypatch))
    assert not NEW_CARRY_COLUMNS & column_names(conn, "assistant_limit_carry")

    database.init_database()  # The upgrade boot.

    assert NEW_CARRY_COLUMNS <= column_names(conn, "assistant_limit_carry")
    assert "pending_owner_device" in column_names(conn, "assistant_job_marks")
    row = conn.execute("SELECT cost_usd, pending_owner_device, pending_if_ours FROM assistant_limit_carry"
                       " WHERE key='old-1'").fetchone()
    assert (row[0], row[1], bool(row[2])) == (0.7, None, True)
    assert conn.execute("SELECT pending_owner_device FROM assistant_job_marks"
                        " WHERE session_id='child-old'").fetchone()[0] is None
    with database.get_db() as db:
        assert accounting._carried(db.cursor(), accounting._EPOCH) == 0.7  # Still counts.
    database.init_database()  # A second boot is a no-op.
    assert conn.execute("SELECT COUNT(*) FROM assistant_limit_carry").fetchone()[0] == 1


def test_the_spending_limits_source_is_part_of_the_migration_fingerprint(monkeypatch: MonkeyPatch) -> None:
    assert previous_build_fingerprint(monkeypatch) != database.migrations_fingerprint()
