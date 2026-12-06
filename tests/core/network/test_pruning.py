"""Retention cannot stall heartbeats, and preserves snapshot heads in batches."""
import re
from contextlib import contextmanager


from app.db import database, network as store, retention
from app.network import engine
from tests.core.network.harness import Worker


def test_prune_batches_preserve_latest_and_recent_ops(tmp_path, monkeypatch):
    worker = Worker("pruning", tmp_path)
    monkeypatch.setattr(retention, "BATCH_SIZE", 2)
    transactions = []
    get_db = retention.get_db

    @contextmanager
    def tracked_db():
        transactions.append("acquire")
        with get_db() as conn:
            yield conn
        transactions.append("release")

    try:
        with worker.active():
            engine.create_network("Pruning")
            # Drive the real producer, not just rows shaped like its output.
            for version in range(6):
                database.set_system_setting("tts_model", str(version))
                engine.scan_collection("system_settings")
            with get_db() as conn:
                cur = conn.cursor()
                cur.execute("UPDATE sync_ops SET created_at = %s", ("2000-01-01T00:00:00+00:00",))
                cur.execute("SELECT ingest_id, collection, record_id FROM sync_ops ORDER BY ingest_id")
                rows = cur.fetchall()
                latest = {(r["collection"], r["record_id"]): r["ingest_id"] for r in rows}
                # A recent, superseded op must survive too.
                recent = rows[-2]["ingest_id"]
                cur.execute("UPDATE sync_ops SET created_at = %s WHERE ingest_id = %s",
                            ("2999-01-01T00:00:00+00:00", recent))
            keep = set(latest.values()) | {recent}
            monkeypatch.setattr(retention, "get_db", tracked_db)
            expected = len(rows) - len(keep)
            assert expected >= 4
            queries = []
            worker.raw.set_trace_callback(queries.append)
            try:
                assert store.prune_ops() == expected
            finally:
                worker.raw.set_trace_callback(None)
            boundaries = [int(m.group(1)) for q in queries
                          if (m := re.search(r"o.ingest_id > (\d+)", q))]
            assert len(boundaries) >= 3
            assert boundaries[0] == 0
            assert all(a < b for a, b in zip(boundaries, boundaries[1:]))
            assert transactions == ["acquire", "release"] * (expected // 2 + 1)
            remaining = worker.sql("SELECT ingest_id FROM sync_ops")
            assert {r["ingest_id"] for r in remaining} == keep
            assert store.prune_ops() == 0
    finally:
        worker.close()
        engine.reset_for_tests()
