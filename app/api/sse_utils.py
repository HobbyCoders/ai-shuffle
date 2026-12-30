"""Shared helpers for Server-Sent Events (SSE) streaming endpoints.

Currently home to the client-disconnect classifier used by every SSE generator
so a normal disconnect ends the stream cleanly instead of collapsing through the
``BaseHTTPMiddleware`` stack as an unhandled 500 (issue #627).
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import anyio
from starlette.requests import ClientDisconnect
from starlette.responses import StreamingResponse

from app.api.ws_key_watch import watch_api_key


class _Viewer:
    """Who reads an event stream, closable the way ``ws_key_watch`` closes a socket."""

    def __init__(self, principal):
        self.state = SimpleNamespace(mobile_tool_principal=principal)
        self.gone = asyncio.Event()

    async def close(self, code=1000, reason=""):
        self.gone.set()


class PassiveEventResponse(StreamingResponse):
    """A read-only event subscription, not a request that owns a query/turn.

    Close it when the server begins draining HTTP, before lifespan teardown.
    Ordinary StreamingResponse instances (including query SSE) do not opt in.

    ``principal`` is the paired device or API key that reads it
    (``auth.request_client_principal``): the stream ends once that device is
    revoked or signs out, or that key is disabled, rotated or deleted, as their
    sockets do.
    """

    def __init__(self, content, *args, principal=None, **kwargs):
        super().__init__(content, *args, **kwargs)
        self._principal = principal

    async def __call__(self, scope, receive, send):
        viewer = _Viewer(self._principal)
        self._stops = [viewer.gone] if self._principal else []
        if scope.get("shuffle.http_shutdown") is not None:
            self._stops.append(scope["shuffle.http_shutdown"])
        async with watch_api_key(viewer):
            await super().__call__(scope, receive, send)

    async def stream_response(self, send):
        if not self._stops:
            return await super().stream_response(send)
        # Send the response start outside the stop scope. A drain that
        # cancels before it has gone out (a reconnect while stopping, or a
        # checkpointing send such as BaseHTTPMiddleware's stream) would
        # otherwise leave the final body below with no start: Starlette's
        # middleware then fails `message["type"] == "http.response.start"` (#1532).
        await send({"type": "http.response.start", "status": self.status_code,
                    "headers": self.raw_headers})

        async def send_body(message):
            if message["type"] != "http.response.start":
                await send(message)

        completed = False
        async with anyio.create_task_group() as group:
            async def stop_on(event):
                await event.wait()
                group.cancel_scope.cancel()

            for event in self._stops:
                group.start_soon(stop_on, event)
            try:
                await super().stream_response(send_body)
                completed = True
            finally:
                group.cancel_scope.cancel()
        if not completed:
            # Cancellation is confined to this passive reader. Let its normal
            # generator finalizers detach the subscription, then end the body.
            # A non-reading peer must not hold shutdown on the final send.
            with anyio.move_on_after(1):
                await self.body_iterator.aclose()
                await send({"type": "http.response.body", "body": b"", "more_body": False})


def is_client_disconnect(exc: BaseException) -> bool:
    """True when ``exc`` represents a normal SSE client disconnect.

    On client disconnect (tab close, navigation, network blip) Starlette
    cancels the streaming task, throwing ``CancelledError`` into this generator
    at its current ``await``. Because the app wraps every request in a stack of
    ``BaseHTTPMiddleware`` (CSRF, access-log, ...), a cancellation
    that escapes the generator collapses into an anyio ``ExceptionGroup`` that
    surfaces as an unhandled 500 instead of a clean connection close (issue
    #627). This recognizes both the plain form and that group-wrapped form so
    the caller can swallow it — while any group carrying a *real* error is left
    to propagate.
    """
    if isinstance(exc, (asyncio.CancelledError, ClientDisconnect)):
        return True
    if isinstance(exc, BaseExceptionGroup):
        return bool(exc.exceptions) and all(
            is_client_disconnect(sub) for sub in exc.exceptions
        )
    return False
