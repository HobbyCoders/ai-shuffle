"""A settle receipt reaches every copy of the chat, also for an old chat (#1921).

The owner publishes transcript events only for chats active in the last
``catalog.HISTORY_DAYS``, by ``sessions.updated_at``. Settling deliberately
leaves ``updated_at`` alone (membership is not recency), so the receipt it
appends to an older chat used to stay unpublished: the copy waited forever,
"Syncing… N updates remaining". Both workers here are real in-process workers
with their own databases; the settle runs through the app's own API on the
owner, or on the copy and then through replication to the owner's dismiss step.
"""
from datetime import datetime, timedelta, timezone

import pytest

from app.db import database, session_events
from app.db import network as store
from app.db.base import get_db
from app.network import catalog, engine, policy
from tests.core.network.harness import converge, exchange, join, settle_effects
from tests.core.network.test_control import _new_session
from tests.core.network.test_session_active_control import settle


def _age(worker, session_id: str, days: int) -> None:
    """Make the chat's last activity ``days`` old on its owner."""
    old = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    with worker.active():
        with get_db() as conn:
            conn.cursor().execute("UPDATE sessions SET updated_at = %s WHERE id = %s", (old, session_id))


def _receipts(worker, session_id: str) -> list:
    with worker.active():
        return [e for e in session_events.get_events(session_id)
                if e["event_type"] == "system.note" and (e.get("payload") or {}).get("subtype") == "session_settled"]


def _assert_copy_at_owner_head(owner, copy, session_id: str) -> None:
    with owner.active():
        head = session_events.get_watermark(session_id)
    with copy.active():
        local = session_events.get_watermark(session_id)
    assert local is not None and head is not None
    assert (local["seq"], local["epoch"], local["tail_id"]) == (head["seq"], head["epoch"], head["tail_id"])


def _pair(workers, monkeypatch):
    a, b = workers("owner"), workers("copy")
    with a.active():
        engine.create_network("Home")
    join(a, b)
    from unittest.mock import AsyncMock
    from app.core.sync_engine import sync_engine
    monkeypatch.setattr(sync_engine, "broadcast_user_session_updated", AsyncMock())
    with b.active():
        # The copy has no address for the owner: no control fast path, so a
        # copy-made settle reaches the owner by replication only.
        store.touch_member(a.device_id, endpoints=[])
    return a, b


@pytest.mark.parametrize("waits", ["idle", "prompt"])
@pytest.mark.parametrize("settled_on", ["owner", "copy"])
async def test_settle_receipt_reaches_the_copy(workers, monkeypatch, settled_on, waits):
    from app.db import interactions
    a, b = _pair(workers, monkeypatch)
    _new_session(a, "chat", "Older chat")
    converge([a, b])
    _age(a, "chat", catalog.HISTORY_DAYS + 5)
    if waits == "prompt":
        with a.active():
            prompt = interactions.create_interaction("chat", "permission", {"request_id": "r1"}, 300)
    with settle_effects() as effects:
        if settled_on == "owner":
            with a.active():
                await settle("chat", False)
        else:
            with b.active():
                await settle("chat", False)
            with a.active():
                exchange(b, a)
                await effects.drain()  # the owner's dismiss step for a replicated settle
    assert len(_receipts(a, "chat")) == 1
    with a.active():
        assert bool(database.get_session("chat")["is_active"]) is False
        if waits == "prompt":
            # The settle dismissed the prompt and published its own receipt.
            assert interactions.get_interaction(prompt["id"])["state"] == "answered"
        else:
            # An idle chat's receipt goes out with the scanner's narrow pass
            # for the written session, not only its once-a-minute whole pass.
            engine.scan_all(collections=policy.CATALOG_COLLECTIONS, strict=True, session_ids=["chat"])
    exchange(a, b)
    assert len(_receipts(b, "chat")) == 1
    _assert_copy_at_owner_head(a, b, "chat")


async def test_old_chat_short_copy_catches_up_on_the_periodic_pass(workers, monkeypatch):
    """A copy already short (an owner that ran the old rule) catches up without a re-copy."""
    a, b = _pair(workers, monkeypatch)
    _new_session(a, "stuck", "Settled before the fix")
    _new_session(a, "other", "A recent chat")
    converge([a, b])
    _age(a, "stuck", catalog.HISTORY_DAYS + 5)
    with a.active():
        # The owner's tail as an older build left it: appended, never published.
        session_events.append_events("stuck", [{
            "id": "settled-old", "type": "system.note",
            "payload": {"subtype": "session_settled", "content": "Session settled.",
                        "through_seq": 0, "epoch": None, "empty_snapshot": True},
        }])
        # The frequent all-session probe stays cheap: it does not visit old chats.
        engine.scan_all(collections=policy.CATALOG_COLLECTIONS, strict=True, session_ids=["other"])
        with get_db() as conn:
            assert store.catalog_cursor(conn.cursor(), "stuck") == 2
        engine.scan_all()  # the scanner's periodic whole-catalog pass
        with get_db() as conn:
            assert store.catalog_cursor(conn.cursor(), "stuck") == 3
    exchange(a, b)
    assert [e["id"] for e in _receipts(b, "stuck")] == ["settled-old"]
    _assert_copy_at_owner_head(a, b, "stuck")


async def test_old_never_published_transcript_still_waits_for_hydrate(workers, monkeypatch):
    """Old chats nobody has a copy of stay on-demand: the rule covers only published tails."""
    a, b = _pair(workers, monkeypatch)
    with a.active():
        database.create_session(session_id="archive", profile_id="default", project_id=None,
                                title="Old", is_active=True)
    with a.active():
        session_events.append_events("archive", [{"type": "message.user", "payload": {"content": "hi"}}])
    _age(a, "archive", catalog.HISTORY_DAYS + 5)
    with a.active():
        engine.scan_all()
        assert not catalog.has_events_backlog()
        with get_db() as conn:
            assert store.catalog_cursor(conn.cursor(), "archive") == 0
        assert catalog.hydrate("archive") == 1
