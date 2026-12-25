"""A chat search ends on the server too when its client leaves, as each letter typed makes it do."""
import asyncio
import threading

import pytest
from fastapi import FastAPI

from app.api import sessions
from app.api.auth import require_auth


@pytest.fixture
def search(monkeypatch):
    """``await search(leaves=...)`` runs the route as the server does and returns the status it sent."""
    app = FastAPI()
    app.include_router(sessions.router)
    app.dependency_overrides[require_auth] = lambda: "test-token"
    monkeypatch.setattr(sessions, "get_api_user_from_request", lambda _request: None)
    monkeypatch.setattr(sessions, "fetch_and_enrich_search_results", lambda fetch, **kwargs: fetch(**kwargs))

    async def run(leaves: asyncio.Event) -> int:
        sent, body = [], iter([{"type": "http.request", "body": b"", "more_body": False}])

        async def receive():
            for message in body:
                return message
            await leaves.wait()
            return {"type": "http.disconnect"}

        async def send(message):
            sent.append(message)

        await app({"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "GET", "scheme": "http",
                   "path": "/api/v1/sessions/search/paginated", "raw_path": b"", "root_path": "", "headers": [],
                   "query_string": b"q=zebra", "client": ("127.0.0.1", 1), "server": ("127.0.0.1", 80)}, receive, send)
        return sent[0]["status"]

    return run


async def test_a_client_that_leaves_stops_its_search(search, monkeypatch):
    started, stopped, leaves = threading.Event(), threading.Event(), asyncio.Event()

    class Stop:
        stop = staticmethod(stopped.set)

    def slow(stop, **_filters):
        started.set()
        assert stopped.wait(10)
        raise RuntimeError("canceling statement due to user request")

    monkeypatch.setattr(sessions.database, "SearchStop", Stop)
    monkeypatch.setattr(sessions.database, "search_sessions_paginated", slow)
    asked = asyncio.create_task(search(leaves))
    await asyncio.to_thread(started.wait, 10)
    assert not stopped.is_set()
    leaves.set()
    assert await asyncio.wait_for(asked, 10) == 204
    assert stopped.is_set()


async def test_a_client_that_stays_gets_its_page_and_nothing_is_stopped(search, monkeypatch):
    asked = {}

    class Stop:
        def stop(self):
            pytest.fail("a finished search was stopped")

    monkeypatch.setattr(sessions.database, "SearchStop", Stop)
    monkeypatch.setattr(sessions.database, "search_sessions_paginated", lambda **kwargs: asked.update(kwargs) or ([], 0))
    assert await search(asyncio.Event()) == 200
    assert asked["query"] == "zebra" and isinstance(asked["stop"], Stop)


async def test_a_failing_search_is_still_an_error(search, monkeypatch):
    def broken(**_filters):
        raise RuntimeError("database is gone")

    monkeypatch.setattr(sessions.database, "search_sessions_paginated", broken)
    with pytest.raises(RuntimeError, match="database is gone"):
        await search(asyncio.Event())
