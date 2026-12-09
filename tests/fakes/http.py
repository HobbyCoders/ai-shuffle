"""HTTP doubles: an httpx client served by a handler, and a canned response."""
import json
from unittest.mock import MagicMock

import httpx

_RealAsyncClient = httpx.AsyncClient


def mock_transport_client(handler):
    """An AsyncClient whose requests are served by ``handler`` (no network)."""
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def mock_transport_factory(handler, recorded=None):
    """Patch target: AsyncClient that talks to MockTransport, never the network."""
    def _factory(*args, **kwargs):
        if recorded is not None:
            recorded.append(dict(kwargs))
        kwargs = dict(kwargs)
        kwargs["transport"] = httpx.MockTransport(handler)
        kwargs.setdefault("follow_redirects", False)
        return _RealAsyncClient(*args, **kwargs)
    return _factory


def fake_response(status=200, body=None, text=""):
    """A MagicMock response with ``status_code``, ``json()`` and ``text``."""
    r = MagicMock()
    r.status_code = status
    r.json = MagicMock(return_value=body if body is not None else {})
    r.text = text or json.dumps(body or {})
    return r
