"""A small stateless client for Google's Workspace MCP servers.

Google's servers (Gmail, Calendar, Drive) speak MCP protocol ``2025-11-25``
over streamable HTTP, describe themselves as stateless, return no
``Mcp-Session-Id`` and answer in plain JSON (recorded in the 2026-12-09 live
test). So each request is one JSON-RPC POST with the bearer token: no
``initialize``, no session, no stream. A 401 forces exactly one token refresh
and one retry.

Endpoints: ``/mcp/v1self`` is Google's toolset for hosts that cannot answer
approval prompts ("Headless agents that can't reach users should use
/mcp/v1self", Google's elicitation guide); every run uses it. ``/mcp/v1`` is
reachable only through ``toolset="full"``, for the app's own send. An
approval Google wants answered comes back as error ``-32021``
(:class:`GoogleNeedsApproval`).

Nothing here logs a token, a request or a response body; a failure logs the
service, the HTTP status or the JSON-RPC error code only.
"""
from __future__ import annotations

import itertools
import json
import logging
from typing import Any

import httpx

from app.core.google_workspace import (
    GoogleError,
    GoogleNeedsApproval,
    GoogleNeedsSignIn,
    GoogleToolError,
    GoogleWithheld,
    withheld,
)
from app.core.google_workspace import grant

logger = logging.getLogger(__name__)

PROTOCOL_VERSION = "2025-11-25"
HOSTS = {
    "gmail": "https://gmailmcp.googleapis.com",
    "calendar": "https://calendarmcp.googleapis.com",
    "drive": "https://drivemcp.googleapis.com",
}
TOOLSETS = {"self": "/mcp/v1self", "full": "/mcp/v1"}
MAX_RESPONSE_BYTES = 4 * 1024 * 1024
MAX_LIST_PAGES = 10

# JSON-RPC errors Google documents for its MCP servers.
MISSING_CLIENT_CAPABILITY = -32021

_ids = itertools.count(1)


def endpoint(service: str, toolset: str = "self") -> str:
    if service not in HOSTS:
        raise GoogleError("unknown_service")
    if toolset not in TOOLSETS:
        raise GoogleError("bad_response")
    base = grant.dev_base()
    if base:
        return f"{base}/{service}{TOOLSETS[toolset]}"
    return HOSTS[service] + TOOLSETS[toolset]


async def _post(url: str, body: dict[str, Any], token: str) -> httpx.Response:
    headers = {
        "Authorization": "Bearer " + token,
        "Content-Type": "application/json",
        # The streamable-HTTP transport requires a client to accept both.
        "Accept": "application/json, text/event-stream",
        "MCP-Protocol-Version": PROTOCOL_VERSION,
    }
    try:
        async with grant.http_client() as http:
            return await http.post(url, content=json.dumps(body), headers=headers)
    except httpx.HTTPError:
        # Never chain: an httpx error carries the request and its headers.
        raise GoogleError("unavailable") from None


async def rpc(service: str, method: str, params: dict[str, Any], *, toolset: str = "self") -> dict[str, Any]:
    """One JSON-RPC request; the ``result`` object. Raises :class:`GoogleError`."""
    url = endpoint(service, toolset)
    body = {"jsonrpc": "2.0", "id": next(_ids), "method": method, "params": params}
    token = await grant.access_token()
    response = await _post(url, body, token)
    if response.status_code == 401:
        token = await grant.access_token(stale=token)
        response = await _post(url, body, token)
        if response.status_code == 401:
            raise GoogleNeedsSignIn("refused")
    if response.status_code == 403:
        logger.warning("Google %s MCP answered 403", service)
        raise GoogleError("forbidden")
    if response.status_code != 200:
        logger.warning("Google %s MCP answered HTTP %s", service, response.status_code)
        raise GoogleError("unavailable" if response.status_code >= 500 or response.status_code == 429
                          else "bad_response")
    ctype = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if ctype != "application/json" or len(response.content) > MAX_RESPONSE_BYTES:
        logger.warning("Google %s MCP sent %s (%d bytes); expected plain JSON",
                       service, ctype or "no content type", len(response.content))
        raise GoogleError("bad_response")
    try:
        data = json.loads(response.content)
    except ValueError:
        raise GoogleError("bad_response") from None
    if not isinstance(data, dict):
        raise GoogleError("bad_response")
    error = data.get("error")
    if error is not None:
        code = error.get("code") if isinstance(error, dict) else None
        logger.info("Google %s MCP %s returned JSON-RPC error %s", service, method, code)
        if code == MISSING_CLIENT_CAPABILITY:
            raise GoogleNeedsApproval()
        message = str(error.get("message") or "") if isinstance(error, dict) else ""
        if "AdminPolicyBlock" in message or "policy" in message.lower():
            raise GoogleError("policy")
        raise GoogleError("bad_response")
    result = data.get("result")
    if not isinstance(result, dict):
        raise GoogleError("bad_response")
    return result


async def list_tools(service: str, *, toolset: str = "self") -> list[dict[str, Any]]:
    """Every tool the server lists (``name``, ``inputSchema``, ``annotations``)."""
    tools: list[dict[str, Any]] = []
    cursor: str | None = None
    for _ in range(MAX_LIST_PAGES):
        result = await rpc(service, "tools/list", {"cursor": cursor} if cursor else {}, toolset=toolset)
        page = result.get("tools")
        if not isinstance(page, list):
            raise GoogleError("bad_response")
        tools.extend(t for t in page if isinstance(t, dict) and isinstance(t.get("name"), str))
        cursor = result.get("nextCursor")
        if not isinstance(cursor, str) or not cursor:
            break
    return tools


def _payload(result: dict[str, Any]) -> dict[str, Any]:
    structured = result.get("structuredContent")
    if isinstance(structured, dict):
        return structured
    texts = [c.get("text") for c in result.get("content") or []
             if isinstance(c, dict) and c.get("type") == "text" and isinstance(c.get("text"), str)]
    text = "\n".join(texts)
    try:
        parsed = json.loads(text) if text else {}
    except ValueError:
        return {"text": text}
    return parsed if isinstance(parsed, dict) else {"result": parsed}


def readable(payload: dict[str, Any]) -> bool:
    """Whether a result carries anything besides the withheld summary: a
    non-empty list (threads, drafts, events, files...) or any other field
    for a single-object result."""
    lists = [value for key, value in payload.items() if isinstance(value, list) and key != "omittedContent"]
    if lists:
        return any(lists)
    return any(key not in ("omittedContent", "nextPageToken") for key in payload)


async def call_tool(service: str, tool: str, args: dict[str, Any], *, toolset: str = "self") -> dict[str, Any]:
    """Call ``tool`` and return its JSON payload. Raises
    :class:`GoogleWithheld` when nothing on the page is readable and Google
    withheld items (and no further page exists)."""
    result = await rpc(service, "tools/call", {"name": tool, "arguments": args}, toolset=toolset)
    if result.get("isError") is True:
        texts = [c.get("text") for c in result.get("content") or []
                 if isinstance(c, dict) and isinstance(c.get("text"), str)]
        raise GoogleToolError("\n".join(texts))
    payload = _payload(result)
    count, reasons = withheld(payload)
    if count and not readable(payload) and not payload.get("nextPageToken"):
        raise GoogleWithheld(count, reasons, payload)
    return payload
