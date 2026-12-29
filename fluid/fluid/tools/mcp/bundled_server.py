"""Bundled stdio MCP server — expose a fluid ToolRegistry to the delegated CLI.

Under the delegated (``claude`` CLI) backend the CLI, not the harness, runs the
agent loop and dispatches tools. To let the CLI reach the harness's *in-process*
tools (a host app's own modules, builtins), we front the same
``ToolRegistry`` behind an MCP server the CLI connects to like any other.

Two halves, because tool handlers are live Python closures that cannot be
serialized across a process boundary:

  * **Parent side (in-process):** ``serve_registry_socket(registry, addr, ctx)``
    runs a socket server speaking newline-delimited JSON. It answers
    ``{"op":"list"}`` and ``{"op":"call","name":...,"arguments":...}`` by
    consulting / dispatching the *live* registry — the single source of truth.
    A call may carry the CLI's ``tool_use_id``; a reply carries ``text``,
    ``is_error`` and, when the tool returned any, ``images`` (base64).

  * **Child side (subprocess):** ``bridge_child.py --socket <addr>`` speaks MCP
    over stdio and proxies list and call over that socket to the parent. This is
    the process the CLI actually launches (declared by ``write_bundled_config``
    in an ``.mcp.json``-style file passed as ``--mcp-config``). It forwards the
    id Claude Code puts in a call's ``_meta`` and turns the parent's images into
    ``ImageContent``. Every agent has one, so it uses the standard library alone.

Both halves accept two address forms so the bridge works off-unix (Windows has
no ``AF_UNIX``):

  * a filesystem path — a unix domain socket (the default where available);
  * ``"tcp:<host>:<port>"`` — a TCP socket, which the caller is expected to bind
    to loopback only (see ``_parse_address``).

``write_bundled_config`` also passes through any user-provided MCP servers so a
single ``--mcp-config`` carries both the bundled server and the user's servers.

Trust boundary: the parent side is the harness's own tool dispatch, so it is
gated the way ``NativeLoop`` gates a call — the session tool filter on both
``list`` and ``call``, then the PreToolUse hook, the permission engine and the
PostToolUse hook when the loop has them. Every request must carry the
per-session bridge token; the child receives it through the
``FLUID_BUNDLED_TOKEN`` environment entry of its MCP config, never on the
command line. A request without the right token gets one error line and a
closed connection.

The same socket can also answer a few plain HTTP/1.1 ``POST`` routes
(``http_routes``), for callers that speak only HTTP: AI Shuffle's Claude Code
mod posts its usage reports this way through ``$.http.fetch``. A connection
whose first line is an HTTP request line is served as one request and closed.
HTTP routes take their own token (``http_token``, sent as ``Authorization:
Bearer``), never the bridge token, so a holder of one cannot call tools;
bodies are JSON, capped at ``HTTP_MAX_BODY_BYTES`` for notifications or the
explicit ``JsonHttpRoute`` limit for replies, and a TCP peer must be loopback.
"""

from __future__ import annotations

import asyncio
import base64
import hmac
import ipaddress
import json
import logging
import re
import sys
import time
from collections.abc import Awaitable, Callable, Iterator, MutableMapping
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from fluid.tools.hardening import defang_harness_markers, escape_harness_markers
from fluid.tools.mcp import bridge_child
from fluid.tools.mrtr import resolve_input_required, unresolved_notice
from fluid.tools.registry import InputRequired, ToolCtx, ToolOutcome, ToolRegistry, current_step_view

if TYPE_CHECKING:
    from fluid.hooks.bus import HookBus
    from fluid.permissions.engine import PermissionEngine

logger = logging.getLogger(__name__)

_BUNDLED_SERVER_NAME = "fluid_bundled"
_TCP_PREFIX = "tcp:"
# Longest line accepted on the bridge sockets. A bridge call carries whole
# arguments and results, so asyncio's 64 KiB default is exceeded by ordinary
# turns; a line over this cap raises out of ``readline`` and ends the turn.
# The parent takes longer ones from the CLI's stdout (``CLI_LINE_LIMIT``).
STREAM_LINE_LIMIT = 16 * 1024 * 1024
# A hook answered ``continue: false`` on a bridge-served call; the loop that
# owns the CLI decides what ending the turn means.
OnStop = Callable[[str], Awaitable[None]]
# Asks the user an input_required tool's questions: (tool name, marker) ->
# {server request id: answer}, or None when interrupted or unanswered.
OnInputRequired = Callable[[str, InputRequired], Awaitable[dict[str, Any] | None]]
# Environment entry the child reads its bridge token from.
TOKEN_ENV = "FLUID_BUNDLED_TOKEN"
_UNAUTHORIZED = {"error": "unauthorized: bridge token missing or wrong"}
# Most base64 image data one call result carries across the bridge. Half of
# STREAM_LINE_LIMIT, so the JSON line with its text still fits; an image that
# would pass it is dropped and the result text says so.
IMAGE_BUDGET_CHARS = 8 * 1024 * 1024
# A listed tool's ``_meta`` key that overrides its server's ``alwaysLoad``.
# Claude Code (2.1.285+) keeps a tool that sets it to false deferred behind
# ToolSearch even though its ``--mcp-config`` server is ``alwaysLoad``; older
# CLIs ignore the key and load the tool, the behaviour before tiering.
ALWAYS_LOAD_META_KEY = "anthropic/alwaysLoad"
# Where Claude Code puts the calling tool_use id in a tools/call request's
# ``_meta`` (seen in 2.1.285). The child forwards it so the parent's hooks and
# host tools can key on the same id the CLI's transcript uses.
TOOL_USE_ID_META_KEY = "claudecode/toolUseId"
# Lookups, listed to Claude Code with MCP's ``readOnlyHint``. Claude Code runs a batch in
# order and runs calls side by side only while each is known to be read-only
# (2.1.358): without the hint every lookup waits for the one before it. Not
# derived from ``risk``: "safe" there means no prompt, and covers tools that
# change something (Plan, a chat-access command). Recall notes what it returned,
# in a transaction, so it is safe side by side. The hint grants nothing: the
# CLI still asks its permission rules, and the gate below still decides.
READ_ONLY_TOOLS = frozenset({
    "HistoryExpand", "HistorySearch", "Glob", "Grep",
    *(f"mcp__builtins__{name}" for name in (
        "Recall", "SessionSearch", "SessionView", "ListSessions", "ListAgents",
        "TaskGet", "TaskList", "GetAppErrors", "GetAppLogs", "GetUsage",
    )),
})
# An HTTP route's handler: the decoded JSON body in, nothing out. A
# ``ValueError`` means the body was refused (400).
HttpRoute = Callable[[Any], Awaitable[None]]


@dataclass(frozen=True)
class JsonHttpRoute:
    """A request/reply route; other HTTP routes retain their usage semantics."""

    handler: Callable[[Any], Awaitable[dict[str, Any]]]
    max_body_bytes: int


class BridgeWork:
    """The requests a bridge server is answering right now.

    A request counts from its first line until its answer is written (or the
    caller is found gone), so a tool call, a hook or a compaction POST still
    running in the parent is visible to whoever decides that the session is
    idle; the connection the CLI's tool server keeps open between calls does
    not count. Every entry is removed in a ``finally``: it clears when the
    request's own work ends, whether the caller is still there or not.
    """

    def __init__(self) -> None:
        self._started: dict[int, float] = {}
        self._next = 0

    @contextmanager
    def track(self) -> Iterator[None]:
        key = self._next
        self._next += 1
        self._started[key] = time.monotonic()
        try:
            yield
        finally:
            self._started.pop(key, None)

    def oldest_age(self) -> float | None:
        """Seconds the oldest request has been running, or None when idle."""
        if not self._started:
            return None
        return time.monotonic() - min(self._started.values())


# Largest HTTP body and header block an HTTP route reads, and how long one
# request may take to arrive.
HTTP_MAX_BODY_BYTES = 16 * 1024
_HTTP_MAX_HEADER_BYTES = 8 * 1024
_HTTP_READ_TIMEOUT = 5.0
_HTTP_REQUEST_LINE = re.compile(rb"^([A-Z]{3,7}) (/[!-~]*) HTTP/1\.[01]\r?\n$")
_HTTP_REASONS = {
    200: "OK", 500: "Internal Server Error",
    204: "No Content", 400: "Bad Request", 401: "Unauthorized", 403: "Forbidden",
    404: "Not Found", 405: "Method Not Allowed", 411: "Length Required",
    413: "Content Too Large", 415: "Unsupported Media Type",
    431: "Request Header Fields Too Large",
}


# Whether the client of the bridge call now being answered has left (a stopped
# CLI only closes its connection). Calls run on without it, unless they ask.
_client_gone: ContextVar[Callable[[], bool] | None] = ContextVar("bridge_client_gone", default=None)
_GONE_POLL_SECONDS = 0.25


def client_gone() -> bool:
    """True inside a bridge call whose client has left; False anywhere else."""
    return client_check()()


def client_check() -> Callable[[], bool]:
    """:func:`client_gone` for the call running now, to ask from any thread: one
    the call did not start itself does not have its context."""
    return _client_gone.get() or (lambda: False)


@contextmanager
def _answering(left: Callable[[], bool]) -> Iterator[None]:
    """While one request is answered, :func:`client_gone` asks ``left``. Not
    after: work it started (a new chat) keeps a copy of this context for as long
    as it lives, and the client leaving then is how every request ends."""
    answering = True
    token = _client_gone.set(lambda: answering and left())
    try:
        yield
    finally:
        answering = False
        _client_gone.reset(token)


@contextmanager
def ends_with_client() -> Iterator[None]:
    """Cancel the current task if this bridge call's client leaves in this block,
    as a Stop does on the native loop. For work that must know nobody is left to
    read its answer."""
    task = asyncio.current_task()
    if _client_gone.get() is None or task is None:
        yield
        return

    async def watch() -> None:
        while not client_gone():
            await asyncio.sleep(_GONE_POLL_SECONDS)
        task.cancel()

    watcher = asyncio.create_task(watch())
    try:
        yield
    finally:
        watcher.cancel()


# ─── Address scheme ──────────────────────────────────────────────────────────


def _parse_address(address: str) -> tuple[str, int] | None:
    """Split a bridge address: ``(host, port)`` for TCP, ``None`` for a path.

    ``"tcp:127.0.0.1:8123"`` → ``("127.0.0.1", 8123)``; anything not prefixed
    with ``tcp:`` is treated as a unix domain socket path.

    Security: callers must only ever bind/dial **loopback** here. The TCP form
    exists solely because Windows has no ``AF_UNIX``; unlike a unix socket
    (which filesystem permissions scope to the current user) a loopback port is
    reachable by any process on the host. That is why every request carries
    the per-session token (``serve_registry_socket(token=...)``): the port
    alone identifies nothing.
    """
    if not address.startswith(_TCP_PREFIX):
        return None
    host, _, port = address[len(_TCP_PREFIX):].rpartition(":")
    if not host or not port.isdigit():
        raise ValueError(f"malformed tcp bridge address: {address!r}")
    return host, int(port)


# ─── Parent side: serve the live registry over a socket ──────────────────────


async def serve_registry_socket(
    registry: ToolRegistry, socket_path: str, ctx: ToolCtx | None = None,
    *,
    token: str | None = None,
    tool_filter: Callable[[str], bool] | None = None,
    permissions: PermissionEngine | None = None,
    hooks: HookBus | None = None,
    on_stop: OnStop | None = None,
    http_token: str | None = None,
    http_routes: dict[str, HttpRoute | JsonHttpRoute] | None = None,
    deferred: Callable[[str], bool] | None = None,
    read_only_hints: bool = False,
    agent_id_for_tool: Callable[[str | None], str | None] | None = None,
    call_through: Callable[[str], bool] | None = None,
    on_input_required: OnInputRequired | None = None,
    work: BridgeWork | None = None,
) -> asyncio.AbstractServer:
    """Serve ``list``/``call`` requests against ``registry`` over a socket.

    ``socket_path`` is either a unix socket path or ``"tcp:<host>:<port>"``
    (port ``0`` binds an ephemeral port — read it back off
    ``server.sockets[0].getsockname()[1]``).

    ``token``: when set, every request must carry it as ``"token"`` or the
    connection is answered with an error and closed. ``DelegatedLoop`` always
    sets one; ``None`` exists for in-process tests of the wire format.
    ``tool_filter``, ``permissions`` and ``hooks`` gate the registry the way
    the native loop's dispatch path does (see ``_answer``); ``on_stop`` is
    told when a hook ends the turn. ``agent_id_for_tool`` resolves caller identity
    from parent-owned CLI frames/hooks, never tool arguments or bridge requests.
    Its per-call ctx overlay is isolated from concurrent calls and session state.

    ``deferred`` names the tools the CLI should keep behind its ToolSearch:
    each is still listed and callable, with ``_meta`` ``anthropic/alwaysLoad``
    false so only its name reaches the prompt until the model loads it.

    ``read_only_hints`` marks ``READ_ONLY_TOOLS`` as read-only on the list. Off
    unless asked for: what another client does with the hint is its own rule.

    ``call_through`` is for a client with no deferral of its own (an ACP
    agent): the tools it names are left off the list, announced by
    ``LoadTools`` and run through ``CallTool`` (see ``_answer`` and
    ``fluid.tools.mcp.call_through``).

    ``on_input_required`` is for a client with a user behind it (an ACP
    agent): a tool that pauses on ``input_required`` has its questions asked
    through it and is re-run with the answers. Without it the client is told
    the user was not asked (the delegated CLI owns its own loop).

    ``http_routes`` (with ``http_token``, required for them) maps a path to
    the handler of a JSON ``POST`` there; see ``_serve_http``.

    ``work`` records each request while it is being answered (see
    :class:`BridgeWork`).

    Lines on this socket carry whole tool arguments and whole results, so
    both sides read with ``STREAM_LINE_LIMIT``.

    Returns the started ``asyncio`` server; the caller owns its lifetime
    (``server.close()`` + ``await server.wait_closed()``).
    """
    if permissions is not None:
        # The session's tools start being served here, before any call: the
        # place the worker's git is asked its version (see
        # ``child_env.learn_git_version``). The gate only looks it up.
        from fluid.tools.child_env import learn_git_version

        await asyncio.to_thread(learn_git_version)

    ctx = ctx or ToolCtx()
    routes = http_routes if http_token else None
    if work is None:
        work = BridgeWork()

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            first = True
            while True:
                line = await reader.readline()
                if not line:
                    return
                with work.track():
                    if first and routes and _HTTP_REQUEST_LINE.match(line):
                        assert http_token is not None
                        await _serve_http(line, reader, writer, http_token, routes)
                        return
                    first = False
                    with _answering(lambda: reader.at_eof() or writer.is_closing()):
                        if not await _serve_line(line, writer):
                            return
        finally:
            writer.close()

    async def _serve_line(line: bytes, writer: asyncio.StreamWriter) -> bool:
        """Answer one request line; False when the connection is done."""
        try:
            req = json.loads(line)
        except json.JSONDecodeError:
            return True
        if not isinstance(req, dict):
            return True
        if token is not None and not _token_ok(token, req.get("token")):
            if not await _send(writer, (json.dumps(_UNAUTHORIZED) + "\n").encode()):
                logger.info("bridge client left before its unauthorized reply")
            return False
        call_ctx = ctx
        misfit = (_misfit(registry, req, tool_filter, proxied=call_through is not None)
                  if req.get("op") == "call" else None)
        if req.get("op") == "call" and agent_id_for_tool is not None:
            tid = req.get("tool_use_id")
            agent_id = agent_id_for_tool(tid if isinstance(tid, str) else None)
            extra = _CallExtra(ctx.extra, {"agent_id": agent_id})
            call_ctx = replace(ctx, extra=extra)  # type: ignore[arg-type]
        resp = misfit or await _answer(
            registry, call_ctx, req,
            tool_filter=tool_filter, permissions=permissions, hooks=hooks,
            on_stop=on_stop, deferred=deferred, read_only_hints=read_only_hints,
            call_through=call_through,
            on_input_required=on_input_required,
        )
        if not await _send(writer, (json.dumps(resp) + "\n").encode()):
            # The CLI (or its tool server) went while the call ran, e.g.
            # a stopped session. A call has had its effect: only the
            # answer is lost, and nothing here runs it again.
            logger.info("bridge client left before the answer to %s %s",
                        req.get("op"), req.get("name") or "")
            return False
        return True

    tcp = _parse_address(socket_path)
    if tcp is not None:
        host, port = tcp
        return await asyncio.start_server(
            handle, host=host, port=port, limit=STREAM_LINE_LIMIT,
        )
    return await asyncio.start_unix_server(
        handle, path=socket_path, limit=STREAM_LINE_LIMIT,
    )


def _peer_is_local(writer: asyncio.StreamWriter) -> bool:
    """True for a unix-socket peer or a loopback TCP peer."""
    peer = writer.get_extra_info("peername")
    if not isinstance(peer, tuple) or not peer:
        return True  # a unix domain socket: the filesystem scopes it
    try:
        return ipaddress.ip_address(str(peer[0]).split("%", 1)[0]).is_loopback
    except ValueError:
        return False


async def _send(writer: asyncio.StreamWriter, data: bytes) -> bool:
    """Write ``data`` and drain it; False when the client has already gone.

    A client can close its end at any point (a stopped CLI). The stdlib loop
    then raises ``ConnectionError`` from ``drain``; uvloop also refuses a write
    to the transport that closed, with ``RuntimeError``, hence the check first.
    """
    if writer.is_closing():
        return False
    # With the default high-water mark, drain returns at once for a short
    # reply, before uvloop learns the write failed: wait for the buffer to
    # empty instead, so a client that went is always seen here.
    writer.transport.set_write_buffer_limits(high=0)
    writer.write(data)
    try:
        await writer.drain()
    except ConnectionError:
        return False
    return True


async def _respond_http(
    writer: asyncio.StreamWriter, status: int, body: bytes | None = None,
) -> None:
    """Answer ``status`` with ``body`` (JSON already encoded), then return.

    A client that has gone gets one INFO line, never an exception.
    """
    reason = _HTTP_REASONS.get(status, "")
    raw = body if body is not None else b""
    content_type = "Content-Type: application/json\r\n" if body is not None else ""
    if not await _send(writer, (
        f"HTTP/1.1 {status} {reason}\r\nContent-Length: {len(raw)}\r\n"
        f"{content_type}Connection: close\r\n\r\n"
    ).encode() + raw):
        logger.info("bridge client left before its HTTP %d answer", status)


async def _serve_http(
    request_line: bytes,
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    token: str,
    routes: dict[str, HttpRoute | JsonHttpRoute],
) -> None:
    """Answer one HTTP/1.1 request on a bridge connection, then return.

    Only ``POST`` of a JSON body to a path in ``routes``, from a local peer,
    with ``Authorization: Bearer <token>``. The handler gets the decoded body;
    its ``ValueError`` is a 400. Usage notifications retain their 204 response
    even if their sink fails. JsonHttpRoute returns JSON or a 500 on failure,
    so a compaction caller can fall back rather than accepting an empty reply.
    """
    match = _HTTP_REQUEST_LINE.match(request_line)
    assert match is not None
    method, target = match.group(1).decode(), match.group(2).decode()
    headers: dict[str, str] = {}
    size = 0
    try:
        while True:
            line = await asyncio.wait_for(reader.readline(), _HTTP_READ_TIMEOUT)
            size += len(line)
            if size > _HTTP_MAX_HEADER_BYTES:
                await _respond_http(writer, 431)
                return
            if line in (b"\r\n", b"\n"):
                break
            if not line:
                return
            name, sep, value = line.decode("latin-1").partition(":")
            if sep:
                headers[name.strip().lower()] = value.strip()
        if not _peer_is_local(writer):
            await _respond_http(writer, 403)
            return
        auth = headers.get("authorization", "")
        presented = auth[7:] if auth[:7].lower() == "bearer " else None
        if not _token_ok(token, presented):
            await _respond_http(writer, 401)
            return
        handler = routes.get(target.split("?", 1)[0])
        if handler is None:
            await _respond_http(writer, 404)
            return
        if method != "POST":
            await _respond_http(writer, 405)
            return
        if headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/json":
            await _respond_http(writer, 415)
            return
        length_text = headers.get("content-length", "")
        if not length_text.isdigit():
            await _respond_http(writer, 411)
            return
        length = int(length_text)
        limit = handler.max_body_bytes if isinstance(handler, JsonHttpRoute) else HTTP_MAX_BODY_BYTES
        if length > limit:
            await _respond_http(writer, 413)
            return
        raw = await asyncio.wait_for(reader.readexactly(length), _HTTP_READ_TIMEOUT)
    except (asyncio.TimeoutError, asyncio.IncompleteReadError, ConnectionError):
        return
    try:
        body = json.loads(raw)
    except (ValueError, UnicodeDecodeError):
        await _respond_http(writer, 400)
        return
    answer: bytes | None = None
    try:
        if isinstance(handler, JsonHttpRoute):
            answer = json.dumps(
                await handler.handler(body), ensure_ascii=False, allow_nan=False,
            ).encode()
        else:
            await handler(body)
    except ValueError as exc:
        # By type: the text of a ValueError from a store or a parser can quote data.
        logger.debug("bridge refused a %s body: %s", target, type(exc).__name__)
        await _respond_http(writer, 400)
        return
    except Exception:  # noqa: BLE001 — a host failure is the host's, not the caller's
        if isinstance(handler, JsonHttpRoute):
            # Never log the transcript or exception text from a compaction.
            logger.warning("bridge request/reply route failed")
            await _respond_http(writer, 500)
            return
        logger.warning("bridge route %s failed", target, exc_info=True)
    # Written outside the handler's try: a client that left while the handler
    # ran is not the handler's failure (no 500 to a closed connection).
    if answer is not None:
        await _respond_http(writer, 200, answer)
        return
    await _respond_http(writer, 204)


def _token_ok(expected: str, presented: Any) -> bool:
    return isinstance(presented, str) and hmac.compare_digest(
        expected.encode(), presented.encode()
    )


def _permitted(filt: Callable[[str], bool] | None, name: str) -> bool:
    return filt(name) if filt is not None else True


def _misfit(
    registry: ToolRegistry, req: dict[str, Any], tool_filter: Callable[[str], bool] | None,
    proxied: bool,
) -> dict[str, Any] | None:
    """The answer to a call whose arguments do not fit the tool's schema, else None.

    Checked before hooks and permissions, so nobody is asked about a call that
    cannot run. ``jsonschema`` comes with the ``mcp`` extra; without it, or for a
    schema it cannot read, the tool judges its own arguments.
    """
    try:
        import jsonschema
    except ImportError:
        return None
    from fluid.tools.mcp import call_through as proxy

    name = req.get("name")
    if proxied and name in proxy.PROXY_TOOLS:
        schema = next(t["input_schema"] for t in proxy.proxy_tools(()) if t["name"] == name)
    else:
        spec = registry.get(name) if isinstance(name, str) else None
        if spec is None or not _permitted(tool_filter, spec.name):
            return None  # _answer says why
        schema = spec.input_schema
    arguments = req.get("arguments")
    try:
        jsonschema.validate(instance={} if arguments is None else arguments, schema=schema)
    except jsonschema.ValidationError as error:
        # The message quotes the schema's own values: escaped, so they stay exact.
        return _refusal(escape_harness_markers(f"Input validation error: {error.message}"))
    except jsonschema.SchemaError:
        logger.warning("tool %s has an invalid input schema; arguments not checked", name)
    return None


def _refusal(text: str) -> dict[str, Any]:
    """The reply to a call that ran nothing. It can quote a name a page or a
    server wrote, so markers in it are neutralised as in a result."""
    return {"text": defang_harness_markers(text), "is_error": True}


class _CallExtra(MutableMapping[str, Any]):
    """``ctx.extra`` as one bridge call sees it.

    Reads find the call's own keys (its ``tool_use_id``) first, then the
    session's. Writes of any other key go to the session's dict, so state a
    handler keeps there outlives the call as it does on the native loop. The
    bridge serves concurrent calls on one shared ctx, which is why the call's
    keys cannot be written into that dict.
    """

    def __init__(self, base: dict[str, Any], own: dict[str, Any]) -> None:
        self._base = base
        self._own = own

    def __getitem__(self, key: str) -> Any:
        if key in self._own:
            return self._own[key]
        return self._base[key]

    def __setitem__(self, key: str, value: Any) -> None:
        if key in self._own:
            self._own[key] = value
        else:
            self._base[key] = value

    def __delitem__(self, key: str) -> None:
        if key in self._own:
            del self._own[key]
        else:
            del self._base[key]

    def __iter__(self) -> Iterator[str]:
        yield from self._own
        yield from (k for k in self._base if k not in self._own)

    def __len__(self) -> int:
        return len(self._own) + sum(1 for k in self._base if k not in self._own)


def _call_ctx(ctx: ToolCtx, tool_use_id: str | None, hook_ask: str | None = None) -> ToolCtx:
    """A shallow copy of ``ctx`` whose ``extra`` carries this call's id, and
    ``hook_ask`` when a hook asked for a confirmation this bridge can't get.

    The copy shares every per-session registry (read_files, read_seen, ...)
    with ``ctx``. ``ToolRegistry.dispatch`` publishes the id as
    ``current_tool_use_id`` for handlers that take no ctx.
    """
    own = {key: value for key, value in (("tool_use_id", tool_use_id or None), ("hook_ask", hook_ask))
           if value is not None}
    if not own:
        return ctx
    extra = _CallExtra(ctx.extra, own)
    return replace(ctx, extra=extra)  # type: ignore[arg-type]


async def _gate_call(
    registry: ToolRegistry, ctx: ToolCtx, name: str, args: dict[str, Any],
    *,
    permissions: PermissionEngine | None,
    hooks: HookBus | None,
    on_stop: OnStop | None = None,
    tool_use_id: str | None = None,
    on_input_required: OnInputRequired | None = None,
) -> ToolOutcome:
    """PreToolUse hook → PermissionEngine → dispatch → PostToolUse, the order
    ``NativeLoop._gated_call`` uses, for a caller with no user on the far
    end: an ``ask`` verdict has nobody to ask and becomes the non-interactive
    denial.

    The hook contract is the native loop's: a PreToolUse ``deny`` or
    ``stop`` refuses the call (``stop`` also ends the turn through
    ``on_stop``), a ``permissionDecision`` of ``allow`` skips the permission
    prompt (a rule or mode deny still refuses the call) and ``ask`` forces
    one, ``updatedInput`` replaces the arguments; a
    PostToolUse ``deny`` or ``additionalContext`` rides back to the model
    appended to the result, and a PostToolUse ``stop`` ends the turn after
    it.

    ``tool_use_id`` is the CLI's id for the call when its request carried
    one. It goes into every hook payload and into the handler's
    ``ctx.extra["tool_use_id"]``.

    ``on_input_required``: an ``input_required`` pause is resolved here, before
    PostToolUse, by re-running the same tool with the answers (fluid.tools.mrtr).
    """
    from fluid.hooks.bus import POST_TOOL_USE, PRE_TOOL_USE, hook_reminder, place_attachments
    from fluid.permissions.engine import non_interactive_denial

    # A pooled host can replace its Plan backend on the next turn. Snapshot
    # this call's generation before a hook/permission wait; the socket and its
    # shared ctx outlive turns, but an old request must never borrow a new lease.
    if name == "Plan" and "session_plan" in ctx.extra:
        ctx = replace(ctx, extra=_CallExtra(ctx.extra, {
            "session_plan": ctx.extra["session_plan"],
        }))  # type: ignore[arg-type]

    # Keep the existing main-thread hook/observer payload contract. Only a
    # non-main caller adds the optional field; its ctx overlay is unchanged.
    agent_id = ctx.extra.get("agent_id")
    identity = {"agent_id": agent_id} if agent_id is not None else {}
    hook_permission: str | None = None
    hook_reason: str | None = None
    if hooks is not None:
        decision = await hooks.emit(
            PRE_TOOL_USE, {"name": name, "input": args, "tool_use_id": tool_use_id, **identity},
        )
        if decision.action == "deny" or decision.stop:
            reason = decision.note or ("stopped by hook" if decision.stop else "denied")
            if decision.stop and on_stop is not None:
                await on_stop(reason)
            return ToolOutcome(
                text=defang_harness_markers(f"blocked by hook: {reason}"), is_error=True)
        if decision.action == "modify" and decision.replacement_input is not None:
            args = decision.replacement_input
        hook_permission = decision.permission_decision
        hook_reason = decision.note
    spec = registry.get(name)
    if permissions is not None and spec is not None:
        decided = permissions.decide(
            spec, args, cwd=ctx.cwd, env=ctx.extra.get("settings_env"))
        verdict = decided.decision
        deny_message: str | None = decided.deny_message()
        if hook_permission == "allow" and verdict != "deny":
            # The hook answered the prompt; a configured deny still wins.
            verdict = "allow"
        elif verdict == "allow" and permissions.note_execution(name, args):
            verdict = "deny"
            deny_message = non_interactive_denial(
                name, "doom-loop guard: this exact tool call was repeated "
                "several times in a row",
            )
        elif verdict == "allow" and hook_permission == "ask":
            verdict = "deny"
            deny_message = non_interactive_denial(
                name, hook_reason or "a PreToolUse hook asked for confirmation",
            )
        elif verdict == "ask":
            verdict = "deny"
            deny_message = non_interactive_denial(name)
        if verdict == "deny":
            return ToolOutcome(
                text=defang_harness_markers(deny_message or "permission denied"), is_error=True)
    if hooks is not None:
        # The CLI only calls a tool it allowed (its own rules, hooks and
        # prompts) and this gate let it through: observers hear of it
        # before it runs, as on the native loop.
        await hooks.tool_allowed({
            "session_id": ctx.session_id, "name": name, "input": args,
            "tool_use_id": tool_use_id, **identity,
        })
    # With no permission engine here, a hook's ``ask`` is the host's to put to
    # its user: its dispatch reads the reason from ``ctx.extra["hook_ask"]``.
    asked = (hook_reason or "a PreToolUse hook asked for confirmation"
             if permissions is None and hook_permission == "ask" else None)
    call_ctx = _call_ctx(ctx, tool_use_id, asked)
    outcome = await registry.dispatch(name, args, call_ctx)
    if on_input_required is not None:
        outcome = await resolve_input_required(
            outcome, name=name,
            collect=lambda marker: on_input_required(name, marker),
            redispatch=lambda answers, request_state: registry.dispatch(
                name, args, call_ctx, input_responses=answers, request_state=request_state,
            ),
        )
    # As the native loop's ``_finish_tool`` does: what a tool or its server
    # wrote is data. Genuine reminders are added below, after this.
    text = defang_harness_markers(outcome.text)
    if text != outcome.text:
        outcome = replace(outcome, text=text)
    if hooks is not None:
        decision = await hooks.emit(
            POST_TOOL_USE,
            {"name": name, "tool_use_id": tool_use_id, "input": args, **identity,
             "output": outcome.text, "is_error": outcome.is_error},
        )
        additions: list[str] = []
        if decision.stop:
            reason = decision.note or "stopped by hook"
            if on_stop is not None:
                await on_stop(reason)
        elif decision.action == "deny":
            additions.append(hook_reminder(
                "PostToolUse hook feedback", decision.note or "blocked by hook",
            ))
        if decision.additional_context:
            additions.append(hook_reminder(
                "PostToolUse hook context", decision.additional_context,
            ))
        # Harness context (just-in-time memory) rides this result to the CLI's
        # model, settled as placed.
        additions.extend(place_attachments(decision.attachments))
        if additions:
            outcome = replace(
                outcome, text="\n\n".join([outcome.text, *additions]).strip(),
                content_id=None, window_of=None,
            )
    return outcome


def served_specs(
    registry: ToolRegistry, ctx: ToolCtx,
    tool_filter: Callable[[str], bool] | None = None,
    *,
    call_through: bool = False,
) -> list[Any]:
    """The registry tools this bridge serves to its client.

    Without ``call_through``: the loaded in-proc and builtin tools. With it,
    also the deferred tier and the host-connected MCP servers' tools, which
    the client reaches through the call-through proxy (``call_through``).
    """
    sources = ("inproc", "builtin", "mcp") if call_through else ("inproc", "builtin")
    return [
        s for s in registry.list_tools(loaded_only=not call_through)
        if s.source in sources
        # Same rule as the native request schemas: a tool whose host
        # capability is not wired on this ctx is invisible, not
        # advertised-and-erroring.
        and all(key in ctx.extra for key in (s.requires_extra or ()))
        # The session tool restriction: a filtered tool is not listed,
        # not merely refused when called.
        and _permitted(tool_filter, s.name)
    ]


async def _answer(
    registry: ToolRegistry, ctx: ToolCtx, req: dict[str, Any],
    *,
    tool_filter: Callable[[str], bool] | None = None,
    permissions: PermissionEngine | None = None,
    hooks: HookBus | None = None,
    on_stop: OnStop | None = None,
    deferred: Callable[[str], bool] | None = None,
    read_only_hints: bool = False,
    call_through: Callable[[str], bool] | None = None,
    on_input_required: OnInputRequired | None = None,
) -> dict[str, Any]:
    """One socket request.

    ``call_through`` (for a client with no deferral of its own, see
    ``fluid.tools.mcp.call_through``) names the served tools to keep off the
    tool list: they are announced by ``LoadTools`` and run through
    ``CallTool``, which is unwrapped here so the filter, hooks and
    permissions below see the real tool.
    """
    from fluid.tools.mcp import call_through as proxy

    op = req.get("op")
    if op == "list":
        specs = served_specs(registry, ctx, tool_filter, call_through=call_through is not None)
        tools: list[dict[str, Any]] = []
        hidden: list[str] = []
        for s in specs:
            if call_through is not None and call_through(s.name):
                hidden.append(s.name)
                continue
            entry: dict[str, Any] = s.to_api()
            if deferred is not None and deferred(s.name):
                entry["meta"] = {ALWAYS_LOAD_META_KEY: False}
            if read_only_hints and s.name in READ_ONLY_TOOLS:
                entry["annotations"] = {"readOnlyHint": True}
            tools.append(entry)
        if hidden:
            tools.extend(proxy.proxy_tools(hidden))
        return {"tools": tools}
    if op == "call":
        name = req.get("name", "")
        args = req.get("arguments") or {}
        if call_through is not None and name in proxy.PROXY_TOOLS:
            served = {
                s.name: s for s in served_specs(registry, ctx, tool_filter, call_through=True)
            }
            if name == proxy.LOAD_TOOL:
                return _load_answer(registry, served, args)
            name, args = proxy.unwrap_call(args)
            if name not in served:
                return _refusal(
                    f"tool not available in this session: {name or '(no name)'}. "
                    f"{proxy.LOAD_TOOL} lists the tools you can run.")
        if not _permitted(tool_filter, name):
            return _refusal(f"tool not available in this session: {name}")
        tool_use_id = req.get("tool_use_id")
        # A server may start inside a native dispatch, but its caller is a
        # separate CLI process. No request belongs to the starter's step.
        token = current_step_view.set(None)
        # The host's transient tool surface (the native loop's
        # ``surface.accepts``). It judges the call before any hook or prompt
        # and stays entered while the call runs.
        surface = ctx.extra.get("primary_turn_surface")
        enter = getattr(surface, "bridge_call", None)
        scope = (enter(name, args, ctx.extra.get("agent_id")) if enter is not None
                 else nullcontext())
        try:
            with scope as refusal:
                if refusal:
                    return _refusal(refusal)
                outcome = await _gate_call(
                    registry, ctx, name, args,
                    permissions=permissions, hooks=hooks, on_stop=on_stop,
                    tool_use_id=tool_use_id if isinstance(tool_use_id, str) and tool_use_id else None,
                    on_input_required=on_input_required,
                )
        finally:
            current_step_view.reset(token)
        # MRTR: the tool paused on input_required (an MCP server or a
        # builtin/in-proc tool) and no ``on_input_required`` resolved it. This
        # bridge is a request/response socket with no event bus and no user on
        # the far end — the delegated CLI owns the loop — so the round-trip
        # cannot happen here. Its first leg is an EMPTY result
        # carrying the marker; forwarding that text would tell the CLI's model
        # the question was answered with silence. Say what happened instead.
        if outcome.input_required is not None:
            return {
                "text": unresolved_notice(
                    name,
                    "Ask the user directly in your reply and wait for them, or "
                    "proceed without the answer and say what you assumed.",
                ),
                "is_error": True,
            }
        return _call_answer(outcome)
    return {"error": f"unknown op: {op!r}"}


def _load_answer(registry: ToolRegistry, served: dict[str, Any], args: Any) -> dict[str, Any]:
    """``LoadTools``: the schemas of named or matching served tools, as text.

    Only tools this session is served (filtered and wired) are found; any
    other name reads as one that does not exist.
    """
    from fluid.tools.mcp import call_through as proxy

    args = args if isinstance(args, dict) else {}
    raw = args.get("names")
    names = [raw] if isinstance(raw, str) else [n for n in raw or () if isinstance(n, str)]
    found: list[Any] = []
    missing: list[str] = []
    for asked in names:
        name = proxy.real_name(asked)
        spec = served.get(name)
        if spec is None:
            # A bare tool name without its server, when exactly one matches.
            tails = [s for n, s in served.items() if n.rsplit("__", 1)[-1] == name]
            spec = tails[0] if len(tails) == 1 else None
        if spec is None:
            missing.append(asked)
        elif spec not in found:
            found.append(spec)
    query = args.get("query")
    if isinstance(query, str) and query.strip():
        matches = [s for s in registry.search_tools(query) if s.name in served]
        found.extend(s for s in matches[:5] if s not in found)
    if not names and not (isinstance(query, str) and query.strip()):
        return {"text": "Pass `names` or `query`.", "is_error": True}
    return {"text": defang_harness_markers(proxy.load_text(found, missing)), "is_error": not found}

def _call_answer(outcome: ToolOutcome) -> dict[str, Any]:
    """The socket reply for one call: text, error flag and any images.

    Images ride as ``{"media_type", "data"}`` with ``data`` base64, at most
    ``IMAGE_BUDGET_CHARS`` of it per result. An image past the budget is
    dropped and a line in the text says so, so the model knows it is missing
    rather than seeing a result that silently lacks it. A result without
    images keeps the two-key shape.
    """
    # The delegated CLI bridge has no audio input capability.
    text = outcome.text
    if outcome.audio:
        text += "\n[Audio omitted: this tool bridge does not support audio input.]"
    resp: dict[str, Any] = {"text": text, "is_error": outcome.is_error}
    if not outcome.images:
        return resp
    images: list[dict[str, str]] = []
    omitted: list[str] = []
    used = 0
    for image in outcome.images:
        data = image.data
        if isinstance(data, (bytes, bytearray)):
            data = base64.b64encode(data).decode("ascii")
        if not isinstance(data, str) or not data:
            continue
        if used + len(data) > IMAGE_BUDGET_CHARS:
            omitted.append(
                f"[image omitted: {defang_harness_markers(str(image.media_type))}, about "
                f"{len(data) * 3 // 4} bytes, too large to return through the "
                "tool bridge]"
            )
            continue
        used += len(data)
        images.append({"media_type": image.media_type, "data": data})
    if images:
        resp["images"] = images
    if omitted:
        resp["text"] = "\n".join([text, *omitted]) if text else "\n".join(omitted)
    return resp


# ─── Config generation ───────────────────────────────────────────────────────


def bundled_server_config(socket_path: str, token: str | None = None) -> dict[str, Any]:
    """The ``.mcp.json`` entry that launches the child bridge for this address.

    ``socket_path`` must be the *resolved* address — for the TCP form that means
    the real bound port, not ``tcp:127.0.0.1:0``. ``token`` rides in the
    entry's ``env`` (not ``args``: a process list is world-readable).

    ``alwaysLoad`` keeps the bridge's tools in every request. Without it a
    claude CLI that has ToolSearch defers every MCP tool behind it (the
    default since 2.1.x, not threshold based), so the model would have to
    search before calling the tools its prompt names. Older CLIs drop the key.
    It stays on even when the host defers some tools: those carry their own
    ``_meta`` ``anthropic/alwaysLoad`` false in the tool list (see
    ``serve_registry_socket``), which 2.1.285+ honours per tool, so a CLI too
    old for the per-tool key still loads everything rather than nothing.
    """
    # Isolated (-I -S): neither the worker's interpreter settings nor a module
    # in the bridge's working directory, which a background run can write to
    # (its scratch folder), can load into it.
    return {
        "type": "stdio",
        "env": {} if token is None else {TOKEN_ENV: token},
        "command": sys.executable,
        "args": ["-I", "-S", bridge_child.__file__, "--socket", socket_path],
        "alwaysLoad": True,
    }


def write_bundled_config(
    registry: ToolRegistry,
    path: str,
    *,
    socket_path: str,
    user_servers: dict[str, Any] | None = None,
    token: str | None = None,
    tool_filter: Callable[[str], bool] | None = None,
    cli_env: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Write an ``.mcp.json``-style config and return it.

    Includes the bundled server (only when the registry actually exposes
    inproc/builtin tools that pass ``tool_filter``) plus any ``user_servers``,
    each rewritten from fluid's config shape into the CLI's.
    """
    servers: dict[str, Any] = {}
    specs = [
        s for s in registry.list_tools(loaded_only=True)
        if s.source in ("inproc", "builtin") and _permitted(tool_filter, s.name)
    ]
    if specs:
        servers[_BUNDLED_SERVER_NAME] = bundled_server_config(socket_path, token)
    for name, server in (user_servers or {}).items():
        servers[name] = cli_server_entry(server)
    if cli_env is not None:
        servers = {name: isolated_cli_server_entry(server, cli_env)
                   for name, server in servers.items()}
    config = {"mcpServers": servers}
    Path(path).write_text(json.dumps(config, indent=2))
    return config


def isolated_cli_server_entry(server: dict[str, Any], cli_env: dict[str, str]) -> dict[str, Any]:
    """Keep Claude-only credentials out of even CLI-spawned stdio MCPs.

    The CLI overlays MCP env rather than replacing its inherited environment.
    Mask the auth values before the trampoline starts, then remove the empty
    names in the trampoline. No secret is written into the MCP config.
    """
    from fluid.tools import child_env
    from fluid.tools.child_env import is_claude_auth, scrub_claude_auth_env

    entry = dict(server)
    overlay = dict(entry.get("env") or {})
    names = {n for n in cli_env.keys() | overlay.keys() if is_claude_auth(n)}
    if names and cli_env.get("ANTHROPIC_API_KEY"):
        names.add("ANTHROPIC_API_KEY")
    if entry.get("type", "stdio") != "stdio" or not names:
        return entry
    entry["env"] = {**scrub_claude_auth_env(overlay), **dict.fromkeys(names, "")}
    # A stdlib-only script: it must start without the worker's PYTHONPATH,
    # and must not hand that path to a user-configured server just to import us.
    entry["args"] = [child_env.__file__, entry["command"], *entry.get("args", [])]
    entry["command"] = sys.executable
    return entry


def cli_server_entry(server: dict[str, Any]) -> dict[str, Any]:
    """A fluid ``[mcp.<name>]`` entry in the CLI's ``.mcp.json`` shape.

    fluid names the transport ``transport`` (``stdio``, ``http``,
    ``streamable_http``); the CLI names it ``type`` and calls the streamable
    transport plain ``http``. An entry that already carries ``type`` is left
    as written.
    """
    entry = dict(server)
    transport = entry.pop("transport", None)
    if "type" not in entry:
        if transport in (None, "stdio"):
            entry["type"] = "stdio"
        elif transport == "streamable_http":
            entry["type"] = "http"
        else:
            entry["type"] = str(transport)
    return entry
