"""Expected chatter logs at INFO; real faults keep WARNING or ERROR.

On an always-on worker 6,515 warnings were logged in 7 days against 4 errors:
4xx answers, slow-by-design routes, busy-but-healthy sessions and an offline
peer's queue, all at WARNING. Each demotion here keeps the real fault loud.
"""

from __future__ import annotations

import asyncio
import logging
import time
from types import SimpleNamespace

import httpx
import pytest
from fastapi import Request  # module level: the endpoint's annotation is a string here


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
async def test_no_response_after_the_client_left_is_an_info_line(caplog):
    """The browser tool timed out and its client went away: the app below
    ended without answering. That is a disconnect, not a server fault."""
    async def ends_after_disconnect(scope, receive, send):
        while (await receive())["type"] != "http.disconnect":
            pass

    with caplog.at_level(logging.DEBUG, logger="app.main"):
        statuses = await _drive(_stacked_app(ends_after_disconnect), client_leaves=True)
    records = [r for r in caplog.records if r.name == "app.main"]
    assert not [r for r in records if r.levelno >= logging.ERROR]
    gone = [r for r in records if r.getMessage().startswith("Client disconnected before")]
    assert [(r.levelno, "POST /api/v1/browser/panel/rpc" in r.getMessage()) for r in gone] == [
        (logging.INFO, True)]
    assert statuses == [400]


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


@pytest.mark.asyncio
async def test_a_disconnect_mid_body_is_one_info_line_and_nothing_escapes(caplog):
    """An upload whose client leaves halfway raises ClientDisconnect in the
    endpoint. Answered only by the Exception handler, it still escaped to
    the server (ServerErrorMiddleware re-raises), and uvicorn logged an ERROR
    traceback for an ordinary disconnect."""
    from fastapi import FastAPI
    from starlette.middleware.base import BaseHTTPMiddleware
    from starlette.requests import ClientDisconnect

    from app import main
    from app.main import AccessLogMiddleware

    assert main.app.exception_handlers[ClientDisconnect] is main.client_disconnect_handler

    class Passthrough(BaseHTTPMiddleware):
        async def dispatch(self, request, call_next):
            return await call_next(request)

    app = FastAPI()
    app.add_exception_handler(Exception, main.unhandled_exception_handler)
    app.add_exception_handler(ClientDisconnect, main.client_disconnect_handler)

    @app.post("/api/v1/browser/panel/control/report")
    async def report(request: Request):
        await request.body()
        return {"ok": True}

    app.add_middleware(Passthrough)
    app.add_middleware(AccessLogMiddleware)
    app.add_middleware(Passthrough)

    chunks = [{"type": "http.request", "body": b"{", "more_body": True}]

    async def receive():
        return chunks.pop(0) if chunks else {"type": "http.disconnect"}

    sent = []

    async def send(message):
        sent.append(message)

    path = "/api/v1/browser/panel/control/report"
    scope = {
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "POST",
        "scheme": "http", "path": path, "raw_path": path.encode(),
        "query_string": b"", "root_path": "", "client": ("127.0.0.1", 5000), "server": ("testserver", 80),
        "headers": [(b"host", b"testserver"), (b"content-length", b"64")],
    }
    caplog.clear()
    with caplog.at_level(logging.DEBUG, logger="app.main"):
        # Nothing escapes to the server: uvicorn logs any exception that
        # leaves the app as an ERROR traceback, whatever the handler logged.
        await asyncio.wait_for(app(scope, receive, send), 10)
    # One line, and no access-log "400" beside it.
    records = [r for r in caplog.records if r.name == "app.main"]
    assert [(r.levelno, r.getMessage()) for r in records] == [
        (logging.INFO, f"Client disconnected during POST {path}")]
    assert not records[0].exc_info
    assert [m["status"] for m in sent if m["type"] == "http.response.start"] == [400]


# --- SLOW lines on the LAN envelope name the call it carried -------------------

def test_slow_lan_envelope_line_names_the_inner_call(caplog, monkeypatch):
    """The receiving worker's only record of a slow peer call is the envelope's
    SLOW line; it says which call was slow and groups per inner call. The
    endpoint sets the name (tests/core/network/test_request_metrics.py)."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from starlette.middleware.base import BaseHTTPMiddleware

    from app import main

    class Passthrough(BaseHTTPMiddleware):
        async def dispatch(self, request, call_next):
            return await call_next(request)

    app = FastAPI()
    app.add_middleware(Passthrough)
    app.add_middleware(main.AccessLogMiddleware)
    app.add_middleware(Passthrough)

    @app.post("/api/v1/network/peer/lan/call")
    async def lan_call(request: Request):
        request.state.access_log_inner = "POST /peer/state?prepare=false"
        return {}

    monkeypatch.setattr(main.AccessLogMiddleware, "SLOW_REQUEST_THRESHOLD_MS", 0)
    with caplog.at_level(logging.WARNING, logger="app.main"):
        assert TestClient(app).post("/api/v1/network/peer/lan/call").status_code == 200
    slow = [r for r in caplog.records if r.name == "app.main" and r.getMessage().startswith("SLOW")]
    assert len(slow) == 1
    assert '"POST /api/v1/network/peer/lan/call [POST /peer/state?prepare=false]" 200' in slow[0].getMessage()
    assert slow[0].error_log_group == (
        "POST /api/v1/network/peer/lan/call [POST /peer/state?prepare=false] 200")


# --- ResourceMonitor: long streaming warns only when the turn went quiet -------

@pytest.mark.asyncio
@pytest.mark.parametrize("silent_for,awaiting,level", [
    (30.0, False, logging.INFO),        # busy orchestration, output 30 s ago
    (900.0, False, logging.WARNING),    # no output for 15 minutes: likely wedged
    (900.0, True, logging.INFO),        # quiet because it waits on the person
    (None, False, logging.WARNING),     # no live turn here can say: keep the warning
])
async def test_long_streaming_line_warns_only_when_the_turn_is_quiet(
        monkeypatch, caplog, mock_db, silent_for, awaiting, level):
    from app.core import resource_monitor as rm
    from app.core import session_pool, session_runtime

    class Pool:
        async def evict_idle(self):
            return []

        def report_long_streaming(self, warn_after_seconds):
            return [("s1", 4000.0)]

        def __getattr__(self, name):
            raise AttributeError(name)

    pool = Pool()
    monkeypatch.setattr(session_pool, "_session_pool", pool)
    monkeypatch.setattr(session_pool, "get_session_pool", lambda: pool)
    runtimes = {} if silent_for is None else {
        "s1": SimpleNamespace(_last_progress_at=time.perf_counter() - silent_for)}
    monkeypatch.setattr(session_runtime, "_live_runtimes", runtimes)
    monkeypatch.setattr(session_runtime, "_awaiting_user_input", lambda sid: awaiting)
    with caplog.at_level(logging.DEBUG, logger=rm.__name__):
        await rm._periodic_cleanup()
    records = [r for r in caplog.records if "streaming for" in r.getMessage()]
    assert [r.levelno for r in records] == [level]
    assert records[0].session_id == "s1"


def test_longest_streaming_summary_warns_only_with_a_quiet_session():
    from app.core import resource_monitor as rm

    busy = {"pool_max_streaming_seconds": 5400.0}
    assert not [t for t, _ in rm._check_warning_records(busy) if "Longest streaming" in t]
    assert [t % a for t, a in rm._check_info_records(busy)] == [
        "Longest streaming session: 5400s (still producing output)"]

    quiet = {"pool_max_streaming_seconds": 5400.0, "pool_stalled_streaming": 1}
    assert [t % a for t, a in rm._check_warning_records(quiet) if "Longest streaming" in t] == [
        "Longest streaming session: 5400s; 1 streaming session(s) with no output for 600s "
        "(observe-only — not evicted)"]
    assert rm._check_info_records(quiet) == []


def test_many_asyncio_tasks_warn_only_while_the_loop_lags():
    from app.core import resource_monitor as rm

    calm = {"asyncio_tasks": 400, "event_loop_lag_ms": 12}
    assert not [t for t, _ in rm._check_warning_records(calm) if "asyncio tasks" in t]
    assert [t % a for t, a in rm._check_info_records(calm)] == [
        "400 asyncio tasks active (event loop responsive)"]

    lagging = {"asyncio_tasks": 400, "event_loop_lag_ms": 350}
    assert [t % a for t, a in rm._check_warning_records(lagging) if "asyncio tasks" in t] == [
        "400 asyncio tasks active with 350ms event loop lag - possible task leak"]
    assert rm._check_info_records(lagging) == []


@pytest.mark.asyncio
async def test_resource_snapshot_line_is_debug(monkeypatch, caplog):
    """About 8 KB every five minutes; GET /api/v1/diagnostics has it on demand."""
    from app.core import resource_monitor as rm

    ticks = iter([{"rss_mb": 300.0, "asyncio_tasks": 40}])
    real_sleep = asyncio.sleep

    async def fake_sleep(seconds, *args, **kwargs):
        return None if seconds == 300 else await real_sleep(0)

    async def metrics():
        try:
            return next(ticks)
        except StopIteration:
            raise asyncio.CancelledError

    async def nothing():
        return {}

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(rm, "_collect_metrics", metrics)
    monkeypatch.setattr(rm, "_periodic_cleanup", nothing)
    monkeypatch.setattr(rm, "_orphan_reconcile_due", lambda: False)
    with caplog.at_level(logging.DEBUG, logger=rm.__name__):
        with pytest.raises(asyncio.CancelledError):
            await rm._monitor_loop(300)
    snapshots = [r for r in caplog.records if "snapshot=" in r.getMessage()]
    assert [r.levelno for r in snapshots] == [logging.DEBUG]


# --- [Queue] load failures: INFO only while the owner is known offline ----------

def _unreachable(*failures):
    """Shaped like control.call's own (tests/core/network/test_control_routes.py
    drives the real one): every route's failure, the last one chained."""
    from app.network import control

    try:
        exc = control.RunnerUnreachable("Couldn't reach Owner from Me (on all 2 routes).")
        exc.route_failures = failures
        raise exc from failures[-1]
    except control.RunnerUnreachable as exc:
        return exc


@pytest.mark.asyncio
@pytest.mark.parametrize("failure,online,level", [
    ("refused", False, logging.INFO),        # nothing answered: the worker is off
    ("tunnel-530", False, logging.INFO),     # the tunnel answered for a worker that is down
    ("refused", True, logging.WARNING),      # sync still reaches it: something else is wrong
    ("auth-403", False, logging.WARNING),    # a live worker refusing us
    ("tls-then-refused", False, logging.WARNING),  # one route's TLS fault is not "offline"
    ("maybe-applied", False, logging.WARNING),  # the request reached it and failed
    ("no-address", False, logging.WARNING),  # nothing to try: a configuration problem
])
async def test_queue_load_failure_is_info_only_while_the_owner_is_offline(
        monkeypatch, caplog, failure, online, level):
    from app.api import chat_ws_handler as handler
    from app.network import control, transport

    exc = {
        "refused": lambda: _unreachable(httpx.ConnectError("[Errno 111] Connection refused")),
        "tunnel-530": lambda: _unreachable(transport.PeerError("HTTP 530 origin unreachable")),
        "auth-403": lambda: _unreachable(transport.PeerError("HTTP 403 forbidden")),
        "tls-then-refused": lambda: _unreachable(
            httpx.ConnectError("[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed"),
            httpx.ConnectError("[Errno 111] Connection refused")),
        "maybe-applied": lambda: control.MaybeApplied("Owner did not answer in time"),
        "no-address": lambda: control.RunnerUnreachable("The owning worker has no reachable address"),
    }[failure]()

    async def call(*args, **kwargs):
        raise exc

    monkeypatch.setattr(handler.database, "get_session", lambda sid: {"id": sid})
    monkeypatch.setattr(control, "owner_of", lambda row: "dev_owner")
    monkeypatch.setattr(control, "call", call)
    monkeypatch.setattr(transport, "online_devices", lambda: {"dev_owner": 3.0} if online else {})
    with caplog.at_level(logging.DEBUG, logger=handler.logger.name):
        snapshot = await handler.ChatWebSocketHandler._read_watch_queue(None, "s1")
    assert snapshot == {"queue_status": "unavailable", "queue_owner_device_id": "dev_owner"}
    records = [r for r in caplog.records if "Failed to load queued messages" in r.getMessage()]
    assert [r.levelno for r in records] == [level]


# --- Ordinary volume -----------------------------------------------------------

def test_httpx_request_lines_are_not_logged_at_info():
    """Two thirds of app.log was httpx's per-request INFO line."""
    import app.main  # noqa: F401 - logging setup runs on import
    from app.core.config import settings

    if settings.log_level.upper() == "DEBUG":
        pytest.skip("LOG_LEVEL=DEBUG keeps httpx request lines on purpose")
    assert logging.getLogger("httpx").getEffectiveLevel() == logging.WARNING
