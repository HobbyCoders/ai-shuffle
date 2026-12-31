"""Every route and socket message that names a chat keeps an API key from changing a
worker the owner started, or is listed here with the reason it may.

The lists come from the app itself, so a new route is checked the day it is added.
"""
from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from fastapi import WebSocket
from fastapi.routing import APIWebSocketRoute

from app.core import api_user_scope
from app.db import database, turns
from tests.core.test_api_key_lifetime import BY_KEY, OWNER
from tests.core.test_api_key_lifetime import _clean_state as _clean_state
from tests.core.test_api_key_lifetime import kicks as kicks
from tests.core.test_api_key_requester import http as http
from tests.core.test_api_key_work_launch import _no_lease as _no_lease
from tests.core.test_api_key_work_launch import chat as chat
from tests.core.test_api_key_workers import _started
from tests.core.test_voice_bridge import _stop_bridges as _stop_bridges
from tests.core.test_voice_bridge import fake_sockets as fake_sockets
from tests.core.test_voice_call_access_end import KEY, KEY_ID
from tests.core.test_voice_call_access_end import env as env
from tests.core.test_voice_call_access_end import waiting as waiting

pytestmark = pytest.mark.asyncio

NAMES_A_CHAT = {"session_id", "session_ids", "sender_id"}
KNOWN = {"profile": "helper", "project_id": "p-1"}  # What a request must name to get as far as its chat.

# Open to a key on a worker the owner started, and why.
ALLOWED_ROUTES = {
    "POST /api/v1/session/{session_id}/stop": "Stop covers the whole chat for both sides",
    "POST /api/v1/session/{session_id}/interrupt": "Stop",
    "POST /api/v1/sessions/{session_id}/tasks/{task_id}/stop": "Stop of one background task",
    "POST /api/sessions/{session_id}/swarms/{swarm_id}/cancel": "Stop of a Swarm",
    "POST /api/v1/sessions/{session_id}/wakeup/cancel": "Stop of one wake-up; the chat's Stop drops them all",
    "POST /api/v1/sessions/{session_id}/fork": "the copy is the key's own",
    "POST /api/v1/network/sessions/{session_id}/fork-here": "the copy is the key's own",
    "POST /api/v1/logs/client-error": "a report about the page; it changes no chat",
    "POST /api/v1/notifications": "a notice to the key itself, which may name a chat",
}
# Refused, but not with 401 or 403: what the answer says instead.
OTHER_REFUSALS = {
    "POST /api/v1/sessions/broadcast": '"sent":0',
    "POST /api/v1/sessions/batch-delete": '"deleted_count":0',
    "POST /api/v1/voice/sessions/{session_id}/attach": "not eligible for call attachment",
    "POST /api/v1/voice/sessions/{session_id}/secret": "Voice session not found",
    "POST /api/v1/voice/sessions/{session_id}/call": "Voice session not found",
    "POST /api/v1/voice/sessions/{session_id}/hangup": "Voice session not found",
    "PATCH /api/v1/voice/sessions/{session_id}/context": "Voice session not found",
}
ALLOWED_MESSAGES = {
    "stop": "Stop covers the whole chat for both sides",
    "interrupt_for_query": "Stop",
    "load_session": "a read", "watch_session": "a read", "close_session": "ends a read",
    "get_pending_permissions": "a read", "get_pending_questions": "a read",
    "tabs_update": "the client's own open tabs", "pong": "keeps the socket open",
}
ALLOWED_SOCKETS = {
    "/api/v1/ws/sessions/{session_id}": "a read: the feed takes no commands",
    "/api/v1/network/peer/browser/{session_id}": "for paired workers only; it asks who opened the panel",
    "/api/v1/voice/sessions/{session_id}/audio": "the audio of a call the key could not start there",
}
PANEL, PAIRED, OWNER_ONLY = "needs the panel token of the chat it names", "for paired workers only", "for the owner only"
# Routes that change something and are left out of the schema: the walk below cannot see them. Each refuses every key.
HIDDEN_ROUTES = {
    "POST /api/v1/browser/panel/register": PANEL,
    "POST /api/v1/browser/panel/control/{operation}": PANEL,
    "POST /api/v1/browser/panel/rpc": PANEL,
    "DELETE /api/v1/network/peer/workspace/files": PAIRED,
    "POST /api/v1/network/peer/workspace/files/folder": PAIRED,
    "POST /api/v1/network/peer/workspace/upload": PAIRED,
    "PUT /api/v1/network/peer/workspace/files/rename": PAIRED,
    "POST /api/v1/network/peer/usage-budget/claim/{key}": PAIRED,
    "POST /api/v1/network/peer/usage-budget/finish/{key}": PAIRED,
    "POST /api/v1/network/peer/usage-budget/resume/{key}": PAIRED,
    "POST /api/settings/import/claude/preview": OWNER_ONLY,
    "POST /api/settings/import/claude/apply": OWNER_ONLY,
    "PUT /api/v1/settings/limit-resume/{provider_key}": OWNER_ONLY,
}


def _schema(spec, node):
    """``node`` of the API schema with its references and unions resolved to one object."""
    while "$ref" in node:
        node = spec["components"]["schemas"][node["$ref"].split("/")[-1]]
    for part in node.get("allOf", []):
        return _schema(spec, part)
    options = [option for option in node.get("anyOf", node.get("oneOf", [])) if option.get("type") != "null"]
    return _schema(spec, options[0]) if options else node


def _value(spec, name, node, worker):
    """A valid value for one field, naming ``worker`` wherever a chat goes."""
    if name in NAMES_A_CHAT:
        return [worker] if name == "session_ids" else worker
    if name in KNOWN:
        return KNOWN[name]
    node = _schema(spec, node)
    if "default" in node:
        return node["default"]
    if node.get("enum") or "const" in node:
        return node["const"] if "const" in node else node["enum"][0]
    kind = node.get("type")
    if kind == "object":
        return _body(spec, node, worker)
    if kind == "array":
        return [_value(spec, "", node["items"], worker)] if node.get("minItems") else []
    return {"boolean": True, "integer": 1, "number": 1}.get(kind, "x" * max(1, node.get("minLength", 1)))


def _body(spec, node, worker):
    node = _schema(spec, node)
    required = set(node.get("required", [])) | ((NAMES_A_CHAT | KNOWN.keys()) & set(node.get("properties", {})))
    return {name: _value(spec, name, node["properties"][name], worker) for name in sorted(required)}


def _requests(spec, worker):
    """``(route, method, path, kwargs)`` for every route that is not a read and names a chat."""
    for path, operations in spec["paths"].items():
        for method, operation in operations.items():
            if method in ("get", "head", "options"):
                continue
            fields = {field["name"]: field for field in operation.get("parameters", [])}
            content = operation.get("requestBody", {}).get("content", {})
            media, body = next(((kind, _schema(spec, part["schema"])) for kind, part in content.items()), (None, {}))
            if not NAMES_A_CHAT & (set(fields) | set(body.get("properties", {}))):
                continue
            url, query = path, {}
            for name, field in fields.items():
                value = _value(spec, name, field["schema"], worker)
                if field["in"] == "path":
                    url = url.replace("{%s}" % name, str(value))
                elif field["in"] == "query" and (field.get("required") or name in NAMES_A_CHAT):
                    query[name] = value
            kwargs = {"params": query}
            if media == "application/json":
                kwargs["json"] = _body(spec, body, worker)
            elif media:
                files = {name for name, node in body.get("properties", {}).items()
                         if "binary" in str(node) or "octet-stream" in str(node)}
                kwargs["files"] = [(name, ("a.txt", b"x")) for name in files]
                kwargs["data"] = {name: value for name, value in _body(spec, body, worker).items() if name not in files}
            yield f"{method.upper()} {path}", method, url, kwargs


def _state(worker):
    return database.get_session(worker), turns.get_queued_turns(worker), database.get_session_messages(worker)


async def test_every_route_that_names_a_chat(chat, monkeypatch):
    from app.main import app

    worker, own = await _started(OWNER, "finished"), await _started(BY_KEY, "finished")
    turns.enqueue_turn(worker, "user", prompt="mine", profile_id="helper", payload=dict(OWNER))
    before, spec, seen, open_to_key = _state(worker), app.openapi(), set(), {}
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test", headers={
            "Authorization": f"Bearer {KEY}", "Origin": "http://test"}) as client:
        for route, method, url, kwargs in _requests(spec, worker):
            seen.add(route)
            if route in ALLOWED_ROUTES:
                continue
            response = await client.request(method, url, **kwargs)
            if response.status_code not in (401, 403) and OTHER_REFUSALS.get(route, "\0") not in response.text:
                open_to_key[route] = f"{response.status_code} {response.text[:120]}"
        # The refusals are about whose worker it is, not about the request.
        response = await client.patch(f"/api/v1/sessions/{own}", json={"title": "x"})
        assert response.status_code == 200, response.text
    assert not open_to_key, "refuse a key here (require_session does), or list the route with a reason:\n" + "\n".join(
        f"{route}: {answer}" for route, answer in open_to_key.items())
    assert _state(worker) == before
    listed = ALLOWED_ROUTES.keys() | OTHER_REFUSALS.keys()
    assert len(seen) > 60 and listed <= seen, listed - seen


async def test_every_message_of_the_chat_socket(chat):
    from app.api import chat_ws_handler

    worker = await _started(OWNER, "finished")
    waits = turns.enqueue_turn(worker, "user", prompt="mine", profile_id="helper", payload=dict(OWNER))
    before = _state(worker)
    handler = chat_ws_handler.ChatWebSocketHandler(MagicMock(), "dev-1", KEY_ID, KEY_ID, None)
    handler._authorize_mobile_session = AsyncMock(return_value=True)
    assert ALLOWED_MESSAGES.keys() <= handler._handlers.keys()
    for kind, handle in handler._handlers.items():
        if kind in ALLOWED_MESSAGES:
            continue
        handler.send_json = AsyncMock()
        await handle({"type": kind, "session_id": worker, "message_id": waits["id"], "prompt": "theirs", "content": "theirs",
                      "request_id": "r-1", "request_ids": ["r-1"], "decision": "allow", "answers": {}})
        assert api_user_scope.OWNERS_WORKER in str(handler.send_json.await_args_list), kind
        assert _state(worker) == before, kind


def _routes(router, prefix=""):
    """``(path, route)`` for every route of the app, also those its schema leaves out."""
    for route in router.routes:
        included = getattr(route, "original_router", None)
        if included is not None:
            yield from _routes(included, prefix + route.include_context.prefix)
        elif hasattr(route, "path"):
            yield prefix + route.path, route


async def _browser(sid, *, by_key, peer_sender=None):
    """Open the browser panel's socket; what it closed with, or None when it was served."""
    from app.api import browser_panel
    from app.network import browser_panel as remote

    socket = MagicMock(spec=WebSocket, headers={})
    socket.accept, socket.close = AsyncMock(), AsyncMock()
    served = AsyncMock()
    with pytest.MonkeyPatch.context() as patched:
        patched.setattr(browser_panel, "serve_browser_panel", served)
        if peer_sender is None:
            api_user = database.get_api_user(KEY_ID) if by_key else None
            patched.setattr(browser_panel, "authenticate_websocket", AsyncMock(return_value=(True, api_user)))
            await browser_panel.browser_panel_websocket(socket, sid, None)
        else:
            socket.headers = {remote.SENDER_HEADER: peer_sender} if peer_sender else {}
            patched.setattr(remote.tokens, "require_worker_device", lambda _socket: None)
            patched.setattr(remote.control, "_require_owned", database.get_session)
            await remote.serve_peer(socket, sid)
    assert served.await_count == (0 if socket.close.await_count else 1)
    return socket.close.await_args.kwargs["code"] if socket.close.await_count else None


async def test_the_browser_of_a_worker_the_owner_started(chat):
    owners, own = await _started(OWNER, "finished"), await _started(BY_KEY, "finished")
    assert await _browser(owners, by_key=True) == 4003
    assert await _browser(owners, by_key=False) is None
    assert await _browser(own, by_key=True) is None
    # Through another paired worker: it says who opened the panel, an older one does not.
    for stated, code in (('{"api_user_id": "%s"}' % KEY_ID, 4003), ("", 4003), ("not json", 4003),
                         ('{"user_id": "admin"}', None)):
        assert await _browser(owners, by_key=False, peer_sender=stated) == code, stated
    assert await _browser(own, by_key=False, peer_sender="") is None


async def test_every_socket_that_names_a_chat():
    from app.main import app

    routes = [(path, route) for path, route in _routes(app) if "{session_id}" in path]
    named = {path for path, route in routes if isinstance(route, APIWebSocketRoute)}
    checked = {"/api/v1/ws/browser/{session_id}"}  # Above.
    assert named == checked | ALLOWED_SOCKETS.keys()


async def test_every_route_the_schema_leaves_out(chat):
    from app.main import app

    worker = await _started(OWNER, "finished")
    hidden = {f"{method} {path}" for path, route in _routes(app) if not getattr(route, "include_in_schema", True)
              for method in (route.methods or set()) - {"GET", "HEAD", "OPTIONS"}}
    assert hidden == HIDDEN_ROUTES.keys(), sorted(hidden ^ HIDDEN_ROUTES.keys())
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test", headers={
            "Authorization": f"Bearer {KEY}", "Origin": "http://test"}) as client:
        for route in sorted(hidden):
            method, path = route.split()
            response = await client.request(method, path.format(operation="poll", key="k", provider_key="p"),
                                            json={"session_id": worker, "runtime_id": "r-1", "token": "theirs"})
            assert response.status_code in (401, 403), f"{route}: {response.status_code} {response.text[:120]}"
