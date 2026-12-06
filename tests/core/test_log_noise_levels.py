"""Expected chatter logs at INFO; real faults keep WARNING or ERROR.

On an always-on worker 6,515 warnings were logged in 7 days against 4 errors:
4xx answers, slow-by-design routes, busy-but-healthy sessions and an offline
peer's queue, all at WARNING. Each demotion here keeps the real fault loud.
"""

from __future__ import annotations

import asyncio
import logging

import pytest


# --- D2: "No response returned." after the client left ------------------------

def _stacked_app(endpoint):
    """The real AccessLog middleware and exception handler between two other
    BaseHTTPMiddleware layers (CSRF outside, LimitRequestBody inside)."""
    from fastapi import FastAPI
    from starlette.middleware.base import BaseHTTPMiddleware
    from starlette.routing import Route

    from app.main import AccessLogMiddleware, unhandled_exception_handler

    class Passthrough(BaseHTTPMiddleware):
        async def dispatch(self, request, call_next):
            return await call_next(request)

    class Asgi:
        async def __call__(self, scope, receive, send):
            await endpoint(scope, receive, send)

    app = FastAPI()
    app.add_exception_handler(Exception, unhandled_exception_handler)
    app.router.routes.append(Route("/api/v1/browser/panel/rpc", Asgi(), methods=["POST"]))
    app.add_middleware(Passthrough)
    app.add_middleware(AccessLogMiddleware)
    app.add_middleware(Passthrough)
    return app


async def _drive(app, *, client_leaves: bool):
    """One POST through the ASGI stack. A client that leaves sends its body,
    then disconnects; one that stays sends its body and waits."""
    body_sent = False

    async def receive():
        nonlocal body_sent
        if not body_sent:
            body_sent = True
            return {"type": "http.request", "body": b"{}", "more_body": False}
        if client_leaves:
            return {"type": "http.disconnect"}
        await asyncio.Event().wait()

    sent = []

    async def send(message):
        sent.append(message)

    scope = {
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "POST",
        "scheme": "http", "path": "/api/v1/browser/panel/rpc", "raw_path": b"/api/v1/browser/panel/rpc",
        "query_string": b"", "root_path": "", "client": ("127.0.0.1", 5000), "server": ("testserver", 80),
        "headers": [(b"host", b"testserver"), (b"content-length", b"2")],
    }
    if client_leaves:
        # Nothing escapes to the server: uvicorn logs any exception that
        # leaves the app as an ERROR traceback, whatever the handler logged.
        await asyncio.wait_for(app(scope, receive, send), 10)
    else:
        # ServerErrorMiddleware re-raises after the handler answered.
        with pytest.raises(RuntimeError, match="No response returned"):
            await asyncio.wait_for(app(scope, receive, send), 10)
    return [m["status"] for m in sent if m["type"] == "http.response.start"]


@pytest.mark.asyncio
async def test_no_response_while_the_client_waits_stays_an_error(caplog):
    """The same exception with the client still connected is a real bug in
    the app below (it returned without answering): ERROR, with a traceback."""
    async def ends_silently(scope, receive, send):
        return None

    with caplog.at_level(logging.DEBUG, logger="app.main"):
        statuses = await _drive(_stacked_app(ends_silently), client_leaves=False)
    errors = [r for r in caplog.records if r.name == "app.main" and r.levelno >= logging.ERROR]
    assert [r.getMessage() for r in errors] == ["Unhandled exception on POST /api/v1/browser/panel/rpc"]
    assert errors[0].exc_info is not None
    assert statuses == [500]


# --- SLOW lines on the LAN envelope name the call it carried -------------------


# --- ResourceMonitor: long streaming warns only when the turn went quiet -------


# --- [Queue] load failures: INFO only while the owner is known offline ----------


# --- Ordinary volume -----------------------------------------------------------
