"""Tests for the per-install usage-snapshot DB helpers (app/db/usage_snapshots.py).

Covers the upsert (insert then replace on conflict), the ``windows`` JSON
round-trip through the pg_shim (stored as a JSON blob, read back as a list), and
delete. Runs on the in-memory SQLite shim via the autouse ``_auto_db_shim``
fixture (documented here by depending on ``mock_db``).
"""

from app.db import database as db


class TestUpsertUsageSnapshot:
    def test_account_key_round_trips_and_bad_values_read_as_none(self, mock_db):
        db.upsert_usage_snapshot("inst-K", [], True, 1, 1, account_key="a" * 32)
        db.upsert_usage_snapshot("inst-L", [], True, 1, 1, account_key="x" * 500)
        keys = {r["instance_id"]: r["account_key"] for r in db.get_all_usage_snapshots()}
        assert keys == {"inst-K": "a" * 32, "inst-L": None}
        # A later write without a key clears it (the CLI signed out).
        db.upsert_usage_snapshot("inst-K", [], True, 2, 2)
        keys = {r["instance_id"]: r["account_key"] for r in db.get_all_usage_snapshots()}
        assert keys["inst-K"] is None

    def test_insert_then_replace_on_conflict(self, mock_db):
        db.upsert_usage_snapshot(
            "inst-A",
            windows=[{"type": "five_hour", "utilization": 12.0, "resets_at": "x"}],
            available=True,
            generation=1000,
            fetched_at=1234567890000,
        )

        rows = db.get_all_usage_snapshots()
        assert len(rows) == 1
        row = rows[0]
        assert row["instance_id"] == "inst-A"
        assert row["available"] is True
        assert row["generation"] == 1000
        assert row["fetched_at"] == 1234567890000
        assert not {"account_id", "account_email", "account_name"} & set(row)
        assert row["account_key"] is None

        # A second upsert for the same instance_id REPLACES the row (no dup).
        db.upsert_usage_snapshot(
            "inst-A",
            windows=[{"type": "seven_day", "utilization": 55.0, "resets_at": "y"}],
            available=False,
            generation=2000,
            fetched_at=999,
        )
        rows = db.get_all_usage_snapshots()
        assert len(rows) == 1
        row = rows[0]
        assert row["generation"] == 2000
        assert row["available"] is False
        assert row["windows"][0]["type"] == "seven_day"


class TestDeleteUsageSnapshot:
    def test_delete_removes_row(self, mock_db):
        db.upsert_usage_snapshot("inst-X", windows=[], available=True, generation=1, fetched_at=1)
        assert db.delete_usage_snapshot("inst-X") is True
        assert db.get_all_usage_snapshots() == []
