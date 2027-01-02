"""Run local and managed-remote ingress with one application lifespan.

The remote socket is always loopback-only and never grants local authority.
HTTP headers cannot select an ingress: the ASGI server supplies the actual
listening socket address, and proxy-header rewriting is disabled.
"""
from __future__ import annotations

import asyncio
import ipaddress
import logging
import os
import socket
import sys
from contextlib import ExitStack


def configured_remote_port(env):
    """Only an explicit isolated desktop may move the protected listener."""
    if env.get('SHUFFLE_DESKTOP_ISOLATED') != '1':
        return 8001
    try:
        port = int(env['SHUFFLE_PROTECTED_PORT'])
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError('An isolated desktop requires a valid protected port') from exc
    if not 1024 <= port <= 65535 or port in (8000, 8001):
        raise ValueError('An isolated protected port cannot use the normal worker ports')
    return port


REMOTE_PORT = configured_remote_port(os.environ)


def _loopback_endpoint(endpoint):
    try:
        return bool(endpoint) and ipaddress.ip_address(endpoint[0]).is_loopback
    except (ValueError, TypeError, IndexError):
        return False


def is_loopback_host(host) -> bool:
    """Whether a listener bound to ``host`` answers on this machine only."""
    text = str(host or "").strip().strip("[]")
    return text.lower() == "localhost" or _loopback_endpoint((text,))


# The LAN-sync listener answers on every interface: peers dial its LAN address.
LAN_HOST = "0.0.0.0"


def configured_lan_port(env, host, local_port: int, remote_port: int, preview_port=None):
    """The LAN-sync listener's port, or None when this worker needs none.

    A worker bound only to loopback (the desktop app's) cannot be reached from
    the LAN, so workers on the same network could only sync with it through
    its tunnel. It gets one more listener, on all interfaces, that serves the
    sealed LAN-sync handshake and calls and nothing else (``app.network.lan``).
    A worker already listening on the network needs none. Opt-in:
    ``SHUFFLE_LAN_PORT`` names the port (the desktop app passes its local port
    + 3); unset, ``0`` or ``off`` means no listener.
    """
    if not is_loopback_host(host):
        return None
    raw = str(env.get("SHUFFLE_LAN_PORT", "")).strip().lower()
    if raw in ("", "0", "off", "false", "no"):
        return None
    try:
        port = int(raw)
    except ValueError as exc:
        raise ValueError("SHUFFLE_LAN_PORT must be a port number, 0 or off") from exc
    if not 1 <= port <= 65535 or port in (local_port, remote_port, preview_port):
        raise ValueError("The LAN sync listener needs a valid port of its own")
    return port


def configured_preview_port(env, local_port: int, remote_port: int):
    """The agent-preview listener's port, or None when it is switched off.

    ``SHUFFLE_PREVIEW_PORT`` names it; ``0`` or ``off`` disables the listener.
    The default sits two above the local port (8002 beside 8000/8001, 18082
    beside an isolated desktop's 18080/18081) so parallel installs do not meet.
    """
    raw = str(env.get("SHUFFLE_PREVIEW_PORT", "")).strip().lower()
    if raw in ("0", "off", "false", "no"):
        return None
    if raw:
        try:
            port = int(raw)
        except ValueError as exc:
            raise ValueError("SHUFFLE_PREVIEW_PORT must be a port number, 0 or off") from exc
    else:
        port = local_port + 2
        if port == remote_port:
            port += 1
    if not 1 <= port <= 65535 or port in (local_port, remote_port):
        raise ValueError("The preview listener needs a valid port of its own")
    return port


PREVIEW_REFUSAL = b'{"detail":"This port only serves an agent preview opened with its session link."}'
LAN_REFUSAL = b'{"detail":"This port only serves sealed sync between workers on this LAN."}'


class IngressApplication:
    """Marks each request with the listener it arrived on.

    ``local`` is the owner's LAN listener, ``remote`` the protected one behind
    the tunnel, and ``preview`` the agent browser's own door: it never confers
    local-owner trust, and nothing passes it without the session's preview
    grant (:mod:`app.core.preview_access`). The agent browser is refused the
    other two ports outright, so this is the only way it sees the running UI.
    ``lan`` is the LAN-sync listener of a loopback-bound worker
    (:func:`configured_lan_port`): it passes only the sealed LAN-sync paths,
    which authenticate the peer themselves, and confers no local trust.
    """

    def __init__(self, app, local_port: int, remote_port: int = REMOTE_PORT, preview_port=None,
                 *, lan_port=None, shutdown_event=None):
        if local_port == remote_port:
            raise ValueError("Local and remote listener ports must be different")
        if preview_port is not None and preview_port in (local_port, remote_port):
            raise ValueError("The preview listener needs a port of its own")
        if lan_port is not None and lan_port in (local_port, remote_port, preview_port):
            raise ValueError("The LAN sync listener needs a port of its own")
        self.app = app
        self.local_port = local_port
        self.remote_port = remote_port
        self.preview_port = preview_port
        self.lan_port = lan_port
        self.shutdown_event = shutdown_event

    async def _preview_admitted(self, scope) -> bool:
        """Only the token redirect and requests carrying a live grant pass."""
        from app.core import preview_access

        if scope["type"] == "http" and scope.get("path") == preview_access.REDIRECT_PATH \
                and scope.get("method") == "GET":
            return True
        try:
            from app.db.async_database import run_sync

            return await run_sync(preview_access.admit_ingress, scope)
        except Exception as exc:  # noqa: BLE001 - an unreadable grant is a denial
            preview_access.note_ingress_not_started(scope, exc)
            return False

    @staticmethod
    def _lan_admitted(scope) -> bool:
        """Only the sealed LAN-sync handshake and calls (``app.network.lan``)."""
        from app.network import lan

        return scope["type"] == "http" and scope.get("method") == "POST" and scope.get("path") in lan.PATHS

    @staticmethod
    async def _refuse(scope, send, body=PREVIEW_REFUSAL):
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 4403})
            return
        await send({"type": "http.response.start", "status": 403,
                    "headers": [(b"content-type", b"application/json"),
                                (b"content-length", str(len(body)).encode()),
                                (b"cache-control", b"no-store")]})
        await send({"type": "http.response.body", "body": body})

    async def __call__(self, scope, receive, send):
        if scope["type"] in {"http", "websocket"}:
            scope = dict(scope)
            scope["shuffle.http_shutdown"] = self.shutdown_event
            scope["shuffle.trusted_proxy_https"] = False
            server = scope.get("server")
            port = server[1] if server else None
            # Unknown sockets are deliberately treated as remote.
            if self.preview_port is not None and port == self.preview_port:
                scope["shuffle.ingress"] = "preview"
                scope["shuffle.forwarded_https"] = False
                if not await self._preview_admitted(scope):
                    await self._refuse(scope, send)
                    return
                await self.app(scope, receive, send)
                return
            if self.lan_port is not None and port == self.lan_port:
                scope["shuffle.ingress"] = "lan"
                scope["shuffle.forwarded_https"] = False
                if not self._lan_admitted(scope):
                    await self._refuse(scope, send, LAN_REFUSAL)
                    return
                await self.app(scope, receive, send)
                return
            scope["shuffle.ingress"] = "local" if port == self.local_port else "remote"
            # Require one unambiguous scheme assertion from the nearest proxy.
            # Never rewrite the actual scheme or client, or grant owner authority.
            forwarded_https = [value for name, value in scope.get("headers", [])
                               if name.lower() == b"x-forwarded-proto"] == [b"https"]
            # Keep the managed tunnel's dedicated attestation separate: its
            # account sign-in and return-origin rules depend on this exact flag.
            scope["shuffle.forwarded_https"] = (
                port == self.remote_port
                and _loopback_endpoint(server)
                and _loopback_endpoint(scope.get("client"))
                and forwarded_https
            )
            # An operator may terminate TLS at another proxy on the local
            # listener. Only explicitly configured direct peers can attest it;
            # never infer trust from X-Forwarded-For or implicit loopback trust.
            peer = scope.get("client")
            if port == self.local_port and forwarded_https and peer:
                from app.core.request_identity import is_configured_proxy

                scope["shuffle.trusted_proxy_https"] = is_configured_proxy(peer[0])
        await self.app(scope, receive, send)


def bind_listener(host: str, port: int) -> socket.socket:
    sock = socket.socket(socket.AF_INET6 if ":" in host else socket.AF_INET, socket.SOCK_STREAM)
    try:
        if sys.platform == "win32":
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        else:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        if sock.family == socket.AF_INET6:
            sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
        sock.bind((host, port))
        # Close-on-exec, always: uvicorn serves these in this one process, and a
        # child started through uvloop's own spawn (macOS) ignores close_fds. An
        # inheritable listener reached every child (cloudflared, CLI
        # harnesses, MCP servers, agent shell commands), any of which could
        # then accept() owner traffic on the protected port (#2145).
        sock.set_inheritable(False)
        return sock
    except BaseException:
        sock.close()
        raise


def run(app, settings) -> None:
    import uvicorn

    remote_port = int(os.environ.get("SHUFFLE_DESKTOP_PROTECTED_PORT", str(REMOTE_PORT)))
    if not 1 <= settings.port <= 65535 or not 1 <= remote_port <= 65535 or settings.port == remote_port:
        raise ValueError("Local and protected listener ports must be valid and different")
    # Bind both sockets before starting services. A collision cannot leave a
    # half-started worker exposing just one of the required ingress boundaries.
    with ExitStack() as stack:
        local = stack.enter_context(bind_listener(settings.host, settings.port))
        remote = stack.enter_context(bind_listener("127.0.0.1", remote_port))
        sockets = [local, remote]
        preview_port = None
        # The preview door is optional: a taken port costs agents their view of
        # the running UI, never the worker its two required boundaries.
        try:
            wanted = configured_preview_port(os.environ, settings.port, remote_port)
            if wanted is not None:
                preview_host = os.environ.get("SHUFFLE_PREVIEW_HOST", settings.host)
                preview = stack.enter_context(bind_listener(preview_host, wanted))
                preview_port = preview.getsockname()[1]
                sockets.append(preview)
        except (OSError, ValueError) as exc:
            logging.getLogger(__name__).warning(
                "Agent preview listener is off: %s. Agents cannot open this worker's UI in their browser.", exc)
        from app.core import preview_access

        preview_access.set_listener_port(preview_port, preview_host if preview_port else None)
        lan_port = None
        # Optional as well: without it peers on the LAN reach this worker
        # through its tunnel, and no LAN address is advertised for it.
        try:
            wanted = configured_lan_port(os.environ, settings.host, settings.port, remote_port, preview_port)
            if wanted is not None:
                lan_listener = bind_listener(LAN_HOST, wanted)
                try:
                    # Listen here, inside the guard: on POSIX another process
                    # can share the bind and win the listen, which would
                    # otherwise fail the whole server start. Uvicorn's own
                    # listen() on this socket then only adjusts the backlog.
                    lan_listener.listen()
                except OSError:
                    lan_listener.close()
                    raise
                stack.enter_context(lan_listener)
                lan_port = lan_listener.getsockname()[1]
                sockets.append(lan_listener)
        except (OSError, ValueError) as exc:
            logging.getLogger(__name__).warning(
                "LAN sync listener is off: %s. Workers on this LAN sync with this one through its tunnel.", exc)
        from app.network import lan

        lan.set_listener_port(lan_port)
        shutdown_event = asyncio.Event()
        config = uvicorn.Config(
            IngressApplication(app, local.getsockname()[1], remote.getsockname()[1], preview_port,
                               lan_port=lan_port, shutdown_event=shutdown_event),
            host=settings.host,
            port=settings.port,
            proxy_headers=False,
            log_level=settings.log_level.lower(),
            access_log=False,
            ws_max_size=10 * 1024 * 1024,
            ws_ping_interval=None,
            ws_ping_timeout=None,
            # Query settlement already drained HTTP. Give Uvicorn one bounded
            # scheduling tick inside the cleanup reserve: wait_for(timeout=0)
            # never runs even an empty drain and falsely reports an ERROR.
            timeout_graceful_shutdown=0.1,
        )
        class StreamDrainingServer(uvicorn.Server):
            def handle_exit(self, sig, frame):
                from app.core import query_shutdown
                query_shutdown.begin_shutdown()
                shutdown_event.set()
                return super().handle_exit(sig, frame)

            async def shutdown(self, sockets=None):
                from app.core import query_shutdown

                shutdown_event.set()  # Passive subscriptions close immediately.
                settled = await query_shutdown.settle(http_tasks=set(self.server_state.tasks))
                if not settled:
                    logging.getLogger(__name__).warning(
                        "Query finalization continues beyond HTTP drain; durable recovery retained")
                await super().shutdown(sockets=sockets)
                # Also covers embedders whose lifespan does not use app.main.
                if not await query_shutdown.finish():
                    logging.getLogger(__name__).warning(
                        "Query finalization reached stop deadline; terminal receipts retained")

        if sys.platform.startswith("linux"):
            from app.core import event_loop

            # uvicorn calls this just before it creates the loop it serves on.
            config.setup_event_loop = event_loop.install
        StreamDrainingServer(config).run(sockets=sockets)
