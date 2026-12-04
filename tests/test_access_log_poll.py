"""Expected browser long polls are quiet; real slow requests/errors are not."""
import logging
from unittest.mock import AsyncMock, patch

import pytest
from starlette.requests import Request
from starlette.responses import Response

from app.main import AccessLogMiddleware


async def _dispatch(method, path, status, seconds, caplog):
    request = Request({"type": "http", "method": method, "path": path,
                       "headers": [], "client": ("127.0.0.1", 4321)})
    middleware = AccessLogMiddleware(AsyncMock())
    response = Response(status_code=status)
    clock = iter([0.0, seconds])
    caplog.clear()
    with caplog.at_level(logging.DEBUG, logger="app.main"), \
            patch("app.main.time.monotonic", side_effect=lambda: next(clock)):
        actual = await middleware.dispatch(request, AsyncMock(return_value=response))
    assert actual is response
    return [r for r in caplog.records if r.name == "app.main"]


@pytest.mark.asyncio
@pytest.mark.parametrize("method,path,status,warning", [
    ("POST", "/api/v1/browser/panel/control/poll", 200, False),
    ("POST", "/api/v1/browser/panel/control/poll", 403, True),
    ("POST", "/api/v1/browser/panel/control/poll", 500, True),
    ("GET", "/api/v1/browser/panel/control/poll", 200, True),
    ("POST", "/api/v1/browser/panel/control/register", 200, True),
    # The agent's own browser tool calls are slow by design; their failures are not.
    ("POST", "/api/v1/browser/panel/rpc", 200, False),
    ("POST", "/api/v1/browser/panel/rpc", 503, True),
    ("POST", "/api/v1/browser/panel/rpc", 422, True),
    ("GET", "/api/v1/sessions", 200, True),
])
async def test_expected_long_poll_only(method, path, status, warning, caplog):
    records = await _dispatch(method, path, status, 20.0, caplog)
    assert any(r.levelno == logging.WARNING for r in records) is warning


@pytest.mark.asyncio
@pytest.mark.parametrize("status,level", [
    (401, logging.INFO), (403, logging.INFO), (404, logging.INFO), (409, logging.INFO),
    (500, logging.WARNING), (503, logging.WARNING),
])
async def test_fast_error_statuses_warn_only_for_5xx(status, level, caplog):
    """A 4xx is an answer the client handles (expired token, missing artifact,
    refused action): INFO. A 5xx is a server fault: WARNING."""
    records = await _dispatch("GET", "/api/v1/artifacts/a1", status, 0.01, caplog)
    assert [(r.levelno, f'"GET /api/v1/artifacts/a1" {status}' in r.getMessage()) for r in records] == [
        (level, True)]


@pytest.mark.asyncio
async def test_slow_4xx_still_warns_as_slow(caplog):
    """A fast 4xx is INFO, but a slow one is still a stall: one SLOW warning."""
    records = await _dispatch("GET", "/api/v1/sessions", 404, 9.0, caplog)
    assert [(r.levelno, r.getMessage()) for r in records] == [
        (logging.WARNING, 'SLOW 127.0.0.1 - "GET /api/v1/sessions" 404 (9000ms)')]
