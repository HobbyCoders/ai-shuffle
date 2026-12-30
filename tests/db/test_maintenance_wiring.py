"""``run_database_maintenance`` wiring.

The maintenance routine is where the periodic, table-shrinking passes are
actually invoked from; a pass that exists but is never called does nothing at
runtime. These tests assert the call happens and SUCCEEDS (an exception inside
the routine is swallowed into an ``"error: ..."`` string, so "the key is
present" is not enough — it has to be a count).
"""

from __future__ import annotations

import pytest

from app.db import database


def test_maintenance_runs_session_event_delta_compaction(mock_db):
    """Finding B6: session_events delta compaction is driven from maintenance."""
    results = database.run_database_maintenance(skip_vacuum=True)

    assert "compacted_session_event_deltas" in results
    value = results["compacted_session_event_deltas"]
    assert isinstance(value, int), f"compaction pass failed: {value!r}"


def test_maintenance_still_runs_the_neighbouring_passes(mock_db):
    """Guard against a new pass raising out of the shared transaction and
    taking the rest of the routine down with it."""
    results = database.run_database_maintenance(skip_vacuum=True)

    assert results.get("analyze") == "ok"
    assert not isinstance(results.get("cleaned_fluid_delta_events"), str) or results[
        "cleaned_fluid_delta_events"
    ] in ("disabled",)


@pytest.mark.parametrize("skip_vacuum", [False, True])
def test_maintenance_takes_statistics_once_even_when_vacuum_fails(mock_db, skip_vacuum):
    """SQLite knows no such VACUUM, so it fails here in both modes."""
    ran = []
    mock_db.set_trace_callback(ran.append)
    results = database.run_database_maintenance(skip_vacuum=skip_vacuum)
    mock_db.set_trace_callback(None)
    assert results["vacuum"].startswith("error:") and results["analyze"] == "ok"
    assert ran.count("ANALYZE") == 1
