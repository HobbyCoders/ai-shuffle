"""The agent chat store's SQL on disposable PostgreSQL (#2261 phase 3, B2).

The behaviour is covered on the SQLite shim in ``tests/core/test_agent_chat.py``;
this runs the queries that only real PostgreSQL judges: the turn found again
by its command id, the give-up after the last try, the one-day expiry and the
30-day sweep.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import uuid4

from pytest import MonkeyPatch

from tests.db.postgres_harness import pg_schema as pg_schema, requires_real_pg

pytestmark = requires_real_pg

CHAT = "5550001"


def _agent() -> str:
    from tests.db.test_assistant_postgres import live_agent

    return live_agent("chat-pg-" + uuid4().hex)


def _link(agent_id: str) -> dict[str, Any]:
    from app.db import agent_chat as store

    row, created = store.link(agent_id, "tg-" + uuid4().hex, CHAT, CHAT)
    assert created
    return row


def _execute(sql: str, params: tuple[Any, ...]) -> None:
    from app.db.base import get_db

    with get_db() as conn:
        conn.cursor().execute(sql, params)


def _post(agent_id: str, text: str, posted_at: datetime) -> str:
    post_id = str(uuid4())
    _execute(
        "INSERT INTO agent_posts (id,agent_id,text,status,event_id,created_at,posted_at) "
        "VALUES (%s,%s,%s,'posted',%s,%s,%s)",
        (post_id, agent_id, text, str(uuid4()), posted_at, posted_at),
    )
    return post_id


def test_a_turn_submitted_but_not_recorded_is_found_by_its_command_id() -> None:
    from app.core import agent_chat
    from app.db import agent_chat as store

    link = _link(_agent())
    connector, session_id = link["connector_id"], "chat-" + uuid4().hex
    for message_id in ("1", "2", "3"):
        assert store.claim_message(connector, CHAT, message_id, link["id"])
        store.set_command(connector, CHAT, message_id, agent_chat.command_id(connector, CHAT, message_id))
    # Message 3 was claimed two days ago: past what a pass looks at.
    _execute("UPDATE agent_chat_inbound SET created_at=%s WHERE connector_id=%s AND message_id='3'",
             (datetime.now(timezone.utc) - timedelta(days=2), connector))
    turn_ids = {}
    for message_id in ("1", "3"):
        turn_ids[message_id] = str(uuid4())
        _execute("INSERT INTO turns (id,session_id,state,source,command_id) VALUES (%s,%s,'completed',%s,%s)",
                 (turn_ids[message_id], session_id, agent_chat.SOURCE,
                  agent_chat.command_id(connector, CHAT, message_id)))

    assert store.reconcile_turns(link, session_id) == 1
    assert store.get_inbound(connector, store.inbound_key(CHAT, "1"))["turn_id"] == turn_ids["1"]
    assert store.get_inbound(connector, store.inbound_key(CHAT, "2"))["turn_id"] is None  # No turn yet.
    assert store.get_inbound(connector, store.inbound_key(CHAT, "3"))["turn_id"] is None
    assert store.reconcile_turns(link, session_id) == 0
    # The recorded turn's reply is queued once.
    assert store.queue_replies(link) == 1
    assert store.queue_replies(link) == 0


class _Bot:
    """A connector whose sends are refused for one text."""

    def __init__(self, refuse: str) -> None:
        self.refuse = refuse
        self.sent: list[str] = []
        self.tries = 0

    async def send_message(self, message: Any) -> bool:
        if self.refuse in message.text:
            self.tries += 1
            return False
        self.sent.append(message.text)
        return True


def test_a_message_refused_on_every_try_is_given_up_and_the_next_one_goes(monkeypatch: MonkeyPatch) -> None:
    from app.core import agent_chat, connector_service, owner_agent
    from app.core.connectors.manager import connector_manager
    from app.db import agent_chat as store

    agent_id = _agent()
    link = _link(agent_id)
    now = datetime.now(timezone.utc)
    first = _post(agent_id, "first", now)
    second = _post(agent_id, "second", now + timedelta(seconds=1))
    bot = _Bot(refuse="first")
    monkeypatch.setattr(owner_agent, "local_active", lambda: {"id": agent_id})
    monkeypatch.setattr(agent_chat, "connector_place", lambda _cid: agent_chat.HERE)
    monkeypatch.setattr(connector_service, "sender_is_owner", lambda _cid, _user: True)
    monkeypatch.setattr(connector_manager, "get_running_instance", lambda _cid: bot)
    monkeypatch.setattr(agent_chat, "_text_for", lambda _link, row: row["ref_id"] + " "
                        + ("first" if row["ref_id"] == first else "second"))

    for _ in range(agent_chat.MAX_ATTEMPTS - 1):
        assert asyncio.run(agent_chat._run_once()) == 0
        _execute("UPDATE agent_chat_outbox SET next_attempt_at=NULL WHERE link_id=%s", (link["id"],))
    rows = {row["ref_id"]: row for row in store.outbox(link["id"])}
    assert rows[first]["status"] == store.PENDING and rows[first]["attempts"] == agent_chat.MAX_ATTEMPTS - 1
    assert rows[second]["status"] == store.PENDING  # Held behind the first, in order.

    assert asyncio.run(agent_chat._run_once()) == 1
    rows = {row["ref_id"]: row for row in store.outbox(link["id"])}
    assert rows[first]["status"] == store.FAILED and rows[first]["sent_at"] is not None
    assert rows[second]["status"] == store.SENT
    # Links other tests left behind belong to another agent: they are told it retired.
    mirrored = [text for text in bot.sent if text != agent_chat.RETIRED_NOTICE]
    assert bot.tries == agent_chat.MAX_ATTEMPTS and mirrored == [f"{second} second"]
    assert asyncio.run(agent_chat._run_once()) == 0  # Nothing is sent twice.


def test_stale_rows_expire_and_the_sweep_keeps_a_month() -> None:
    from app.db import agent_chat as store

    agent_id = _agent()
    link = _link(agent_id)
    old, recent = datetime.now(timezone.utc) - timedelta(days=2), datetime.now(timezone.utc)
    for ref, created in (("stale", old), ("fresh", recent)):
        _execute("INSERT INTO agent_chat_outbox (link_id,kind,ref_id,created_at) VALUES (%s,%s,%s,%s)",
                 (link["id"], store.KIND_POST, ref, created))
    assert store.expire(link["id"]) == 1
    assert store.expire(link["id"]) == 0
    status = {row["ref_id"]: row["status"] for row in store.outbox(link["id"])}
    assert status == {"stale": store.EXPIRED, "fresh": store.PENDING}

    month = datetime.now(timezone.utc) - store.RETENTION - timedelta(hours=1)
    _execute("UPDATE agent_chat_outbox SET sent_at=%s WHERE link_id=%s AND ref_id='stale'", (month, link["id"]))
    _execute("INSERT INTO agent_chat_outbox (link_id,kind,ref_id,status,created_at,sent_at) "
             "VALUES (%s,%s,'failed-last-week',%s,%s,%s)",
             (link["id"], store.KIND_POST, store.FAILED, recent, recent - timedelta(days=7)))
    connector = link["connector_id"]
    assert store.claim_message(connector, CHAT, "old", link["id"])
    assert store.claim_message(connector, CHAT, "new", link["id"])
    _execute("UPDATE agent_chat_inbound SET created_at=%s WHERE connector_id=%s AND message_id='old'",
             (month, connector))

    store.sweep()
    assert {row["ref_id"] for row in store.outbox(link["id"])} == {"fresh", "failed-last-week"}
    assert store.get_inbound(connector, store.inbound_key(CHAT, "old")) is None
    assert store.get_inbound(connector, store.inbound_key(CHAT, "new")) is not None
    # A repeat of the swept message would be claimed again; the kept one is still a repeat.
    assert not store.claim_message(connector, CHAT, "new", link["id"])
