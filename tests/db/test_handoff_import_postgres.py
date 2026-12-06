"""Atomic hand-off import and opt-in 20k-row benchmark on disposable PostgreSQL."""
import json
import random
import time

import pytest

from app.db import base, database
from app.network import handoff
from tests.db.postgres_harness import pg_schema, requires_real_pg  # noqa: F401

pytestmark = requires_real_pg


def test_incremental_events_skip_unchanged_and_update_changed(chat):
    data = snapshot()
    first_sdk = handoff.install_history(chat, data, "/tmp/handoff-lab")
    with base.get_db() as conn:
        cur = conn.cursor()
        cur.execute("SELECT seq,xmin::text AS version FROM session_events WHERE session_id=%s ORDER BY seq", (chat,))
        before = {r["seq"]: r["version"] for r in cur.fetchall()}
    data["history"]["session_events"][0]["payload"] = {"text": "changed"}
    second_sdk = handoff.install_history(chat, data, "/tmp/handoff-lab")
    assert first_sdk != second_sdk  # Never reuse a provider's warm native cache.
    with base.get_db() as conn:
        cur = conn.cursor()
        cur.execute("SELECT seq,payload,xmin::text AS version FROM session_events WHERE session_id=%s ORDER BY seq", (chat,))
        rows = cur.fetchall()
        assert len(rows) == 10
        assert rows[0]["payload"] == {"text": "changed"}
        assert rows[0]["version"] != before[1]
        assert all(r["version"] == before[r["seq"]] for r in rows[1:])


def test_staged_chunks_leave_old_mirror_and_owner_until_final_commit(chat):
    old = snapshot()
    sdk = handoff.install_history(chat, old, "/tmp/handoff-lab")
    data = snapshot(events=15)
    data["token"] = "new-lease"
    data["_prepare_history"] = True
    new_sdk = handoff.install_history(chat, data, "/tmp/handoff-lab")
    with base.get_db() as conn:
        cur = conn.cursor()
        cur.execute("SELECT sdk_session_id,owner_device_id FROM sessions WHERE id=%s", (chat,))
        assert dict(cur.fetchone()) == {"sdk_session_id": sdk, "owner_device_id": "source"}
        cur.execute("SELECT count(*) AS n FROM session_events WHERE session_id=%s", (chat,))
        assert cur.fetchone()["n"] == 10
    handoff._accept_owner(chat, "target", token="new-lease")
    with base.get_db() as conn:
        cur = conn.cursor()
        cur.execute("SELECT sdk_session_id,owner_device_id FROM sessions WHERE id=%s", (chat,))
        assert dict(cur.fetchone()) == {"sdk_session_id": new_sdk, "owner_device_id": "target"}
        cur.execute("SELECT count(*) AS n FROM session_events WHERE session_id=%s", (chat,))
        assert cur.fetchone()["n"] == 15


def test_divergent_compaction_prunes_stale_ids_before_upsert(chat):
    data = snapshot()
    handoff.install_history(chat, data, "/tmp/handoff-lab")
    survivor = dict(data["history"]["session_events"][-1], id=data["history"]["session_events"][0]["id"])
    data["history"]["session_events"] = [survivor]
    handoff.install_history(chat, data, "/tmp/handoff-lab")
    with base.get_db() as conn:
        cur = conn.cursor()
        cur.execute("SELECT id,seq FROM session_events WHERE session_id=%s", (chat,))
        assert [dict(row) for row in cur.fetchall()] == [{"id": survivor["id"], "seq": survivor["seq"]}]


def test_legacy_message_reconciliation_is_batched_and_retains_unchanged_versions(chat, monkeypatch):
    from app.db import network

    data = snapshot(messages=601)
    batches = []
    insert = network._insert_rows

    def record(cur, table, columns, rows, *args, **kwargs):
        if table == "session_messages":
            batches.append(len(rows))
        return insert(cur, table, columns, rows, *args, **kwargs)

    monkeypatch.setattr(network, "_insert_rows", record)
    handoff.install_history(chat, data, "/tmp/handoff-lab")
    assert batches == [601]
    with base.get_db() as conn:
        cur = conn.cursor()
        cur.execute("SELECT id,xmin::text AS version,jsonl_uuid FROM session_messages WHERE session_id=%s", (chat,))
        before = {r["jsonl_uuid"]: (r["id"], r["version"]) for r in cur.fetchall()}
    data["history"]["session_messages"][0]["content"] = "edited message"
    data["history"]["session_messages"].pop()
    batches.clear()
    handoff.install_history(chat, data, "/tmp/handoff-lab")
    assert batches == [1]
    with base.get_db() as conn:
        cur = conn.cursor()
        cur.execute("SELECT id,xmin::text AS version,jsonl_uuid,content FROM session_messages WHERE session_id=%s", (chat,))
        rows = cur.fetchall()
        assert len(rows) == 600
        assert next(r for r in rows if r["jsonl_uuid"] == "lab-message-0")["content"] == "edited message"
        assert all((r["id"], r["version"]) == before[r["jsonl_uuid"]] for r in rows if r["jsonl_uuid"] != "lab-message-0")


def test_receipt_capable_staging_survives_lease_then_requires_explicit_receipt(chat, monkeypatch):
    from types import SimpleNamespace
    from psycopg2.extras import Json

    ctx = SimpleNamespace(device_id="target")
    monkeypatch.setattr(handoff.engine, "context", lambda: ctx)
    monkeypatch.setattr(handoff.engine, "require_context", lambda: ctx)
    data = snapshot()
    data["_prepare_history"] = True
    sdk = handoff.install_history(chat, data, "/tmp/handoff-lab")
    handoff._mark_commit_sent(chat, data["token"], "source")
    with base.get_db() as conn:
        conn.cursor().execute("UPDATE handoff_history_chunks SET created_at=%s WHERE session_id=%s",
                              ("2000-01-01T00:00:00+00:00", chat))
    assert handoff.recover_history_staging() == 0
    assert handoff.admission_held(chat)
    with base.get_db() as conn:
        conn.cursor().execute("UPDATE sessions SET owner_device_id='target',placement=%s WHERE id=%s",
                              (Json({"where": "runner:target"}), chat))
    assert handoff.recover_history_staging() == 0  # Missing token is not a receipt.
    assert database.get_session(chat)["sdk_session_id"] is None
    with base.get_db() as conn:
        conn.cursor().execute("UPDATE sessions SET placement=%s WHERE id=%s",
                              (Json({"where": "runner:target", "handoff": {"token": data["token"]}}), chat))
    assert handoff.recover_history_staging() == 1
    assert database.get_session(chat)["sdk_session_id"] == sdk
    assert not handoff.admission_held(chat)


def test_legacy_receipt_recovers_latest_context_and_retires_older_staging(chat, monkeypatch):
    from types import SimpleNamespace
    from psycopg2.extras import Json

    ctx = SimpleNamespace(device_id="target")
    monkeypatch.setattr(handoff.engine, "context", lambda: ctx)
    monkeypatch.setattr(handoff.engine, "require_context", lambda: ctx)
    data = snapshot()
    data.update(token="older-legacy", _prepare_history=True)
    old_sdk = handoff.install_history(chat, data, "/tmp/handoff-lab")
    handoff._mark_commit_sent(chat, data["token"], "source", receipt_required=False)
    data["token"] = "newer-legacy"
    sdk = handoff.install_history(chat, data, "/tmp/handoff-lab")
    handoff._mark_commit_sent(chat, data["token"], "source", receipt_required=False)
    with base.get_db() as conn:
        cur = conn.cursor()
        cur.execute("UPDATE sessions SET owner_device_id='target',placement=%s WHERE id=%s",
                    (Json({"where": "runner:target"}), chat))
    assert handoff.recover_history_staging() == 1
    assert database.get_session(chat)["sdk_session_id"] == sdk
    assert not handoff.admission_held(chat)
    with base.get_db() as conn:
        cur = conn.cursor()
        cur.execute("SELECT count(*) AS n FROM handoff_history_chunks WHERE session_id=%s", (chat,))
        assert cur.fetchone()["n"] == 0
        cur.execute("SELECT count(*) AS n FROM fluid_session_nodes WHERE session_id=%s", (old_sdk,))
        assert cur.fetchone()["n"] == 0


def test_receipt_rewind_removes_only_portable_rows(chat):
    with base.get_db() as conn:
        cur = conn.cursor()
        for receipt in ("retained", "rewound"):
            cur.execute("INSERT INTO pending_interactions (id,session_id,kind,state) "
                        "VALUES (%s,%s,'model_switch_approval','answered')", (receipt, chat))
        cur.execute("INSERT INTO pending_interactions (id,session_id,kind,state) "
                    "VALUES ('local-permission',%s,'permission','pending')", (chat,))
    data = {"sdk_session_id": None, "history": handoff._history(database.get_session(chat))}
    data["history"]["pending_interactions"] = [r for r in data["history"]["pending_interactions"] if r["id"] == "retained"]
    handoff.install_history(chat, data, "/tmp/handoff-lab")
    with base.get_db() as conn:
        cur = conn.cursor()
        cur.execute("SELECT id FROM pending_interactions WHERE session_id=%s ORDER BY id", (chat,))
        assert [r["id"] for r in cur.fetchall()] == ["local-permission", "retained"]
        cur.execute("DELETE FROM pending_interactions WHERE session_id=%s", (chat,))


@pytest.mark.parametrize("publisher", ["accept", "finalize"])
@pytest.mark.parametrize("legacy_source", [False, True])
@pytest.mark.parametrize("next_owner", ["target", "newer-owner"])
def test_slow_publish_does_not_hold_session_row_and_revalidates_owner(chat, monkeypatch, next_owner, publisher, legacy_source):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from app.db import network

    previous_sdk = handoff.install_history(chat, snapshot(), "/tmp/handoff-lab")
    data = snapshot(events=15)
    data.update(token="slow-publication", _prepare_history=True)
    new_sdk = handoff.install_history(chat, data, "/tmp/handoff-lab")
    handoff._mark_commit_sent(chat, data["token"], "source", receipt_required=not legacy_source)
    started, release = Event(), Event()
    insert = network._insert_rows

    def pause(cur, table, *args, **kwargs):
        if table == "session_events":
            started.set()
            assert release.wait(10), "publication was not released"
        return insert(cur, table, *args, **kwargs)

    monkeypatch.setattr(network, "_insert_rows", pause)
    if publisher == "finalize":
        from types import SimpleNamespace
        monkeypatch.setattr(handoff.engine, "require_context", lambda: SimpleNamespace(device_id="target"))
        handoff._stage_wakes(chat, "source", data, None)
    with ThreadPoolExecutor(max_workers=1) as executor:
        if publisher == "accept":
            future = executor.submit(handoff._accept_owner, chat, "target", token=data["token"])
        else:
            future = executor.submit(handoff._finalize_wakes, chat, "source", {"token": data["token"]})
        try:
            assert started.wait(10), "publication did not start"
            with base.get_db() as conn:
                cur = conn.cursor()
                cur.execute("SET LOCAL lock_timeout = '250ms'")
                # A real ownership sync can arrive while the cold delta is written.
                cur.execute("UPDATE sessions SET owner_device_id=%s,placement=%s,title='Concurrent write' WHERE id=%s",
                            (next_owner, json.dumps({} if legacy_source else {"handoff": {"token": data["token"]}}), chat))
        finally:
            release.set()
        if next_owner == "target":
            future.result(timeout=10)
        else:
            with pytest.raises(ValueError, match="ownership changed"):
                future.result(timeout=10)
    with base.get_db() as conn:
        cur = conn.cursor()
        cur.execute("SELECT sdk_session_id,owner_device_id,title FROM sessions WHERE id=%s", (chat,))
        row = cur.fetchone()
        assert row["owner_device_id"] == next_owner
        assert row["title"] == "Concurrent write"
        assert row["sdk_session_id"] == (new_sdk if next_owner == "target" else previous_sdk)
        cur.execute("SELECT count(*) AS n FROM session_events WHERE session_id=%s", (chat,))
        assert cur.fetchone()["n"] == (15 if next_owner == "target" else 10)


def snapshot(events=10, nodes=3, transcript=12, messages=0, width=100):
    from fluid.messages import Message, Text

    rng = random.Random(295)
    alphabet = "abcdefghijklmnopqrstuvwxyz0123456789 "
    text = lambda: "".join(rng.choices(alphabet, k=width))
    return {"token": "lab-token", "sdk_session_id": "ses_lab-source", "history": {
        "session_events": [{"id": f"lab-event-{i}", "seq": i + 1,
            "event_type": "message.assistant", "payload": {"content": text(), "kind": "text"},
            "created_at": "2026-10-19T00:00:00Z"} for i in range(events)],
        "fluid_sessions": [{"head_node_id": f"n{nodes-1}", "created_at": 1.0}],
        "fluid_session_nodes": [{"node_id": f"n{i}", "parent_id": f"n{i-1}" if i else None,
            "ts": float(i), "message": Message("assistant", [Text(text())]).to_dict()} for i in range(nodes)],
        "fluid_session_events": [{"seq": i, "event": {"type": "text", "text": text()}}
                                 for i in range(transcript)],
        "session_messages": [{"role": "user" if i % 2 == 0 else "assistant", "content": text(),
                              "metadata": {"lab": i}, "jsonl_uuid": f"lab-message-{i}",
                              "created_at": "2026-10-19T00:00:00Z"} for i in range(messages)],
    }}


@pytest.fixture(scope="module", autouse=True)
def upgraded_schema(pg_schema):
    # Reused disposable databases exercise the same additive column upgrades
    # as an installed worker, not just CREATE TABLE IF NOT EXISTS.
    database.init_database()


@pytest.fixture
def chat():
    sid = "handoff-lab"
    with base.get_db() as conn:
        cur = conn.cursor()
        cur.execute("DELETE FROM session_events WHERE session_id=%s", (sid,))
        cur.execute("DELETE FROM session_event_counters WHERE session_id=%s", (sid,))
        cur.execute("INSERT INTO sessions(id,title,owner_device_id) VALUES (%s,'Import lab','source')", (sid,))
    yield sid
    with base.get_db() as conn:
        cur = conn.cursor()
        cur.execute("SELECT sdk_session_id FROM sessions WHERE id=%s", (sid,))
        sdk = cur.fetchone()["sdk_session_id"]
        cur.execute("DELETE FROM sessions WHERE id=%s", (sid,))
        cur.execute("DELETE FROM session_events WHERE session_id=%s", (sid,))
        cur.execute("DELETE FROM session_event_counters WHERE session_id=%s", (sid,))
        for table in ("fluid_sessions", "fluid_session_nodes", "fluid_session_events", "session_store_entries"):
            cur.execute(f"DELETE FROM {table} WHERE session_id IN (%s,%s)", (sdk, "ses_lab-source"))


def _merge_between_turns(chat: str) -> dict[str, int]:
    """Startup's own pass and gate, with durable run rows opening and closing it."""
    import threading

    from app.core.startup import _no_foreground_turn
    from app.db import history_indexing

    stop = threading.Event()
    turns = 0

    def run_turns() -> None:
        nonlocal turns
        while not stop.wait(7.0):
            turns += 1
            run = f"history-lab-run-{turns}"
            with base.get_db() as conn:
                conn.cursor().execute(
                    "INSERT INTO runs(id,session_id,runner_id,fence_token,state,lease_expires_at) "
                    "VALUES (%s,%s,'lab',1,'active',NOW() + interval '1 minute')", (run, chat))
            stop.wait(3.0)
            with base.get_db() as conn:
                conn.cursor().execute("DELETE FROM runs WHERE id=%s", (run,))

    driver = threading.Thread(target=run_turns)
    driver.start()
    passes = 1
    try:
        deadline = time.monotonic() + 1800
        while not history_indexing.run_pass(can_work=_no_foreground_turn):
            assert time.monotonic() < deadline, "merge exceeded the lab time budget"
            passes += 1
            time.sleep(5)
    finally:
        stop.set()
        driver.join()
    return {"gated_passes": passes, "turns_started": turns}
