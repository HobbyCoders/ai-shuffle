"""A live chat feed opened with an API key ends when the key does.

Feeds are opened through the real route with a real key, and the key is changed
through its admin routes.
"""
from __future__ import annotations

import asyncio
import hashlib
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
from fastapi import FastAPI

from app.api import auth, events, ws_key_watch
from app.db import database, session_events
from tests.core.test_voice_bridge import _stop_bridges as _stop_bridges
from tests.core.test_voice_bridge import fake_sockets as fake_sockets
from tests.core.test_voice_call_access_end import KEY, KEY_CHANGES, KEY_ID, SID, _until
from tests.core.test_voice_call_access_end import env as env

pytestmark = pytest.mark.asyncio

OTHER_KEY = "aih_other_key"


def _say(text, sid=SID):
    session_events.append_events(sid, [{"type": "message.user", "payload": {"type": "message.user", "content": text}}])
    events.get_gateway()._dispatch(sid, session_events.get_max_seq(sid))


@asynccontextmanager
async def _feed(sid=SID, *, key=None):
    """An open feed: ``text()`` is what it has sent, ``task`` ends with it."""
    app = FastAPI()
    app.include_router(events.router)
    if key is None:
        app.dependency_overrides[auth.require_auth] = lambda: "owner"
    messages = []

    async def receive():
        await asyncio.Event().wait()

    async def send(message):
        messages.append(message)

    route = next(r.path for r in events.router.routes if r.path.endswith("/{session_id}/events"))
    path = route.replace("{session_id}", sid)
    scope = {"type": "http", "asgi": {"version": "3.0", "spec_version": "2.4"}, "http_version": "1.1",
             "method": "GET", "path": path, "raw_path": path.encode(), "query_string": b"", "scheme": "http",
             "headers": [(b"authorization", f"Bearer {key}".encode())] if key else [],
             "server": ("test", 80), "client": ("203.0.113.9", 1), "root_path": ""}
    task = asyncio.create_task(app(scope, receive, send))
    feed = SimpleNamespace(task=task, messages=messages, text=lambda: b"".join(
        m.get("body", b"") for m in messages if m["type"] == "http.response.body").decode())
    try:
        assert await _until(lambda: "caught_up" in feed.text() or task.done())
        assert messages[0]["status"] == 200 and not task.done()
        yield feed
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.fixture
def chat(env, gw):
    database.create_session(SID, "caller", api_user_id=KEY_ID, mode="chat", model="opus")
    _say("before")
    return env


@pytest.mark.parametrize("how", KEY_CHANGES)
async def test_a_keys_feed_ends_with_the_key_and_sends_nothing_after(chat, how):
    async with _feed(key=KEY) as feed:
        _say("while it works")
        assert await _until(lambda: "while it works" in feed.text())
        await chat.change(how)
        assert await _until(feed.task.done)  # Not wait_for: its cancel would end the feed.
        _say("afterwards")
        await asyncio.sleep(0.1)
        assert "afterwards" not in feed.text()
        # A complete response, so a client reconnects and is refused, not hung.
        assert feed.messages[-1] == {"type": "http.response.body", "body": b"", "more_body": False}


@pytest.mark.parametrize("how", KEY_CHANGES)
async def test_the_other_feeds_stay_open_and_lose_nothing(chat, how):
    database.create_api_user("key-2", "Other", hashlib.sha256(OTHER_KEY.encode()).hexdigest(),
                             profile_ids=["caller"])
    database.create_session("other", "caller", api_user_id="key-2", mode="chat", model="opus")
    async with _feed() as owner, _feed("other", key=OTHER_KEY) as other:
        await chat.change(how)
        for sid, feed in ((SID, owner), ("other", other)):
            for text in ("one", "two"):
                _say(f"{sid} {text}", sid)
            assert await _until(lambda: f"{sid} two" in feed.text())
            assert feed.text().count(f"{sid} one") == 1 and not feed.task.done()


async def test_a_key_that_stays_valid_keeps_its_feed(chat):
    async with _feed(key=KEY) as feed:
        await chat.change({"description": "renamed"})
        assert ws_key_watch.recheck(KEY_ID) == 1
        _say("still here")
        assert await _until(lambda: "still here" in feed.text())
        assert not feed.task.done()
