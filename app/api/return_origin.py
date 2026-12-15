"""The origin the owner's browser used to reach this worker, for OAuth and
bank-link return addresses.

TLS for the managed HTTPS connection ends at the tunnel, and ``serve.py``
keeps the request's real ``http`` scheme, marking only its protected loopback
listener with ``shuffle.forwarded_https``. ``request.base_url`` is therefore
``http://`` there, while the browser is on ``https://``. These helpers give
the hub-verified ``https`` origin for those requests instead; a forwarded host
header is never taken as the origin.
"""
from __future__ import annotations

from urllib.parse import urlsplit

from fastapi import Request


def tunnel_origin(request: Request) -> str | None:
    """The managed connection's hub-verified origin when this request carries
    exactly its Host, else ``None``. Only meaningful for a request that
    arrived through the tunnel listener (``shuffle.forwarded_https``)."""
    from app.core import managed_connection

    origin = managed_connection.public_origin()
    if origin is None:
        return None
    host = request.headers.get("host", "").lower()
    expected = urlsplit(origin).hostname or ""
    return origin if host in (expected, expected + ":443") else None


def request_origin(request: Request) -> str | None:
    """``scheme://host[:port]`` the browser used for this request, or ``None``
    (refuse) for a tunnel request whose Host is not the verified address.

    Anywhere else this is the request's own base URL, unchanged: callers keep
    their own rule for which schemes and hosts they accept."""
    if request.scope.get("shuffle.forwarded_https") is True:
        return tunnel_origin(request)
    return str(request.base_url).rstrip("/")
