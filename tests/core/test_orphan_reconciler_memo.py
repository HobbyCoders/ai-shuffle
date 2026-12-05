"""Orphan reconciler: one aggregation per sweep + the inconclusive memo (F6).

The reconciler used to run a GROUP-BY over the whole ``session_store_entries``
table ONCE PER NULL-LINK SESSION, every five minutes, for fourteen days — and an
ordinary session that was opened and never used stays NULL-link forever, so it
re-triggered that aggregation on every single sweep.

Two changes are pinned here:

  * one aggregation per sweep for ALL examined sessions (their per-session
    windows are applied in Python afterwards), and
  * a per-process memo of ids that came back inconclusive, so those sessions are
    not re-examined until it ages out — while a session that later BECOMES
    healable is still healed.

The database is faked at the ``get_db``/``get_cursor`` seam so the queries the
reconciler issues can be counted exactly.
"""

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

import pytest

from app.core import orphan_reconciler as orphan


class FakeCursor:
    """Cursor that answers the reconciler's two query shapes from fixtures."""

    def __init__(self, sessions, transcripts):
        self.sessions = sessions          # list of session row dicts
        self.transcripts = transcripts    # list of transcript aggregate dicts
        self.session_queries = 0
        self.aggregations = 0
        self._rows = []

    def execute(self, sql, params=None):
        if "FROM sessions" in sql and "sdk_session_id IS NULL" in sql:
            self.session_queries += 1
            self._rows = list(self.sessions)
        elif "FROM session_store_entries" in sql:
            self.aggregations += 1
            self._rows = list(self.transcripts)
        else:  # the UPDATE
            self._rows = []
        self.rowcount = 1

    def fetchall(self):
        return self._rows

    def fetchone(self):
        return self._rows[0] if self._rows else None


@pytest.fixture(autouse=True)
def clean_memo():
    orphan.reset_memo()
    yield
    orphan.reset_memo()


def _install(monkeypatch, sessions, transcripts):
    cur = FakeCursor(sessions, transcripts)

    @contextmanager
    def _get_db():
        yield object()

    monkeypatch.setattr(orphan, "get_db", _get_db)
    monkeypatch.setattr(orphan, "get_cursor", lambda _conn: cur)
    return cur


def _session(sid, created):
    return {
        "id": sid, "created_at": created, "status": "active",
        "turn_count": 0, "project_id": None, "worktree_id": None,
    }


def _transcript(sdk_id, first_at, n=5):
    return {
        "session_id": sdk_id, "n": n,
        "first_at": first_at, "last_at": first_at,
    }


NOW = datetime.now(timezone.utc)


# ─── One aggregation, not N ───────────────────────────────────────────────


def test_per_session_window_still_selects_the_right_transcript(monkeypatch):
    """The Python window filter must reproduce the old per-session HAVING."""
    a_created = NOW - timedelta(minutes=30)
    b_created = NOW - timedelta(minutes=10)
    sessions = [_session("a", a_created), _session("b", b_created)]
    transcripts = [
        _transcript("sdk-a", a_created + timedelta(seconds=1)),
        _transcript("sdk-b", b_created + timedelta(seconds=2)),
    ]
    _install(monkeypatch, sessions, transcripts)

    records = {r["session_id"]: r for r in orphan.find_orphan_candidates()}

    assert records["a"]["confidence"] == "confident"
    assert records["a"]["candidates"][0]["session_id"] == "sdk-a"
    assert records["b"]["confidence"] == "confident"
    assert records["b"]["candidates"][0]["session_id"] == "sdk-b"


def test_transcript_outside_the_window_is_not_a_candidate(monkeypatch):
    created = NOW - timedelta(minutes=30)
    sessions = [_session("a", created)]
    # 10 minutes after creation — far outside the 120s window.
    transcripts = [_transcript("sdk-late", created + timedelta(minutes=10))]
    _install(monkeypatch, sessions, transcripts)

    record = orphan.find_orphan_candidates()[0]

    assert record["confidence"] == "none"
    assert record["candidates"] == []


def test_two_transcripts_in_one_window_stay_ambiguous(monkeypatch):
    created = NOW - timedelta(minutes=30)
    sessions = [_session("a", created)]
    transcripts = [
        _transcript("sdk-1", created + timedelta(seconds=1)),
        _transcript("sdk-2", created + timedelta(seconds=3)),
    ]
    _install(monkeypatch, sessions, transcripts)

    assert orphan.find_orphan_candidates()[0]["confidence"] == "ambiguous"


# ─── The memo ─────────────────────────────────────────────────────────────


def test_memo_does_not_suppress_a_session_that_gains_entries(monkeypatch):
    """The memo may DELAY a heal; it must never prevent one."""
    created = NOW - timedelta(hours=2)
    sessions = [_session("orphan", created)]
    cur = _install(monkeypatch, sessions, [])

    # Sweep 1: no transcripts exist yet -> inconclusive, memoized.
    assert orphan.reconcile_orphaned_sessions() == []
    assert cur.aggregations == 1

    # The session's transcript shows up (a crash left the link NULL).
    cur.transcripts = [_transcript("sdk-orphan", created + timedelta(seconds=1))]

    # Still inside the TTL: skipped, as designed.
    assert orphan.reconcile_orphaned_sessions() == []
    assert cur.aggregations == 1

    # TTL elapses (advance the reconciler's clock rather than sleeping).
    base = orphan._now()
    monkeypatch.setattr(
        orphan, "_now", lambda: base + orphan.MEMO_TTL_SECONDS + 1
    )

    healed = orphan.reconcile_orphaned_sessions()

    assert cur.aggregations == 2
    assert [h["sdk_session_id"] for h in healed] == ["sdk-orphan"]


# ─── Monitor cadence ──────────────────────────────────────────────────────
