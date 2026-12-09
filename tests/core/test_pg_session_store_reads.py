"""Regression tests for the PR C.1 project_key-tolerant read path.

These run WITHOUT Postgres. ``get_db()`` is replaced by a fake connection
returning a fake cursor that RECORDS the executed SQL + params and returns
canned rows. The point is to prove the migration's load-bearing decision: the
app/detail/resume reads match on ``session_id`` (+``subpath``) ALONE and never
filter by ``project_key`` — so a row whose stored ``project_key`` is WRONG
(diverged from the cwd-derived key) is still returned.

This is the guard against the divergence bug that motivated PR C.1.
"""

from __future__ import annotations

from contextlib import contextmanager
from typing import List


import app.core.pg_session_store as pss
from tests.fakes.db import RecordingConn, RecordingCursor


@contextmanager
def _fake_get_db(cursor: RecordingCursor):
    yield RecordingConn(cursor)


def _patch_db(monkeypatch, rows: List[dict]) -> RecordingCursor:
    cur = RecordingCursor(rows)
    monkeypatch.setattr(pss, "get_db", lambda: _fake_get_db(cur))
    return cur


# ---------------------------------------------------------------------------
# _load_entries_by_session_id_sync — no project_key predicate
# ---------------------------------------------------------------------------


def test_load_entries_returns_rows_despite_wrong_stored_project_key(monkeypatch):
    """The CORE regression guard: rows are returned by session_id even though
    the stored project_key would NOT match any cwd-derived key.

    The fake cursor ignores the WHERE clause and returns canned rows, but the
    assertion that matters is that the issued SQL carries NO project_key filter,
    so in real Postgres these rows (stored under a divergent project_key) would
    still be selected.
    """
    rows = [{"entry": {"uuid": "x0"}}, {"entry": {"uuid": "x1"}}]
    cur = _patch_db(monkeypatch, rows)

    result = pss._load_entries_by_session_id_sync("sess-divergent", None)

    assert [e["uuid"] for e in result] == ["x0", "x1"]
    sql, _params = cur.executed[-1]
    assert "project_key" not in sql
