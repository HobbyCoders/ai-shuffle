"""Unit tests for app/db/artifacts.py — content-addressed artifact registry."""

from app.db import artifacts as ar


def test_upsert_idempotent_first_metadata_wins(mock_db):
    first = ar.upsert_artifact("h1", 100, "text/plain", "a.txt", "s1")
    assert first["hash"] == "h1"
    assert first["size"] == 100
    # Same hash, different metadata — no new row, original metadata preserved.
    second = ar.upsert_artifact("h1", 999, "image/png", "b.png", "s2")
    assert second["size"] == 100
    assert second["mime"] == "text/plain"
    assert second["filename"] == "a.txt"
    assert second["created_by_session"] == "s1"
