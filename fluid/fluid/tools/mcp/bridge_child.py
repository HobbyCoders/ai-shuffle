"""The bundled bridge's child: MCP over stdio on one side, the app's socket on the other.

A delegated CLI starts one of these per agent (``bundled_server.bundled_server_config``)
and it lives as long as the agent, so it is a script on the standard library alone,
run with ``python -I -S``: about 10 MB, where the MCP SDK costs 42 MB. It holds no
tools and decides nothing. Filters, argument checks, hooks and permissions all
run in the app (``bundled_server.serve_registry_socket``).

``Bridge`` and ``serve`` are the protocol alone. The host's other small children
bring their own server object (app/core/browser_relay.py).

Import nothing here that is not in the standard library, and mind what that
import loads: tests/unit/test_bridge_child.py fails on the heavy ones.
"""

from __future__ import annotations

import json
import os
import socket
import sys
import threading

TYPE_CHECKING = False  # ``typing`` itself costs 3 MB
if TYPE_CHECKING:
    from typing import Any

# Kept in sync with bundled_server.py (the same test checks it).
SERVER_NAME = "fluid_bundled"
TOKEN_ENV = "FLUID_BUNDLED_TOKEN"
TOOL_USE_ID_META_KEY = "claudecode/toolUseId"

# Tools only, so nothing the client may do differs between these.
PROTOCOL_VERSIONS = ("2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25")
NO_REPLY = ("The tool server closed the connection before it answered. The call may have "
            "run: check its effect before calling it again.")
NO_LIST = "The tool server closed the connection before it listed its tools."
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602


def dial(address: str) -> socket.socket:
    """Connect to the app: ``tcp:<host>:<port>`` or a unix socket path."""
    if address.startswith("tcp:"):
        host, _, port = address[4:].rpartition(":")
        return socket.create_connection((host, int(port)))
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        sock.connect(address)
    except OSError:
        sock.close()
        raise
    return sock


def exchange(sock: socket.socket, request: dict[str, Any], token: str | None) -> dict[str, Any]:
    """One request line out, one reply line back; ``{}`` if the app closed first.

    No time limit: a tool may run for as long as it likes.
    """
    if token is not None:
        request = {**request, "token": token}
    sock.sendall(json.dumps(request).encode() + b"\n")
    with sock.makefile("rb") as replies:
        line = replies.readline()
    return json.loads(line) if line.endswith(b"\n") else {}


def tool_entry(spec: dict[str, Any]) -> dict[str, Any]:
    """The client's view of one listed tool; ``meta`` carries the deferral marker."""
    entry = {"name": spec["name"], "description": spec.get("description", ""),
             "inputSchema": spec.get("input_schema") or {"type": "object"}}
    if spec.get("meta"):
        entry["_meta"] = spec["meta"]
    if spec.get("annotations"):
        entry["annotations"] = spec["annotations"]
    return entry


def call_result(reply: dict[str, Any]) -> dict[str, Any]:
    """The app's reply as a tools/call result: one text block, then any images.

    No reply is an error, never an empty success: the call may have had its effect.
    """
    if not reply:
        reply = {"text": NO_REPLY, "is_error": True}
    elif "error" in reply:  # refused before it reached a tool
        reply = {"text": str(reply["error"]), "is_error": True}
    text = str(reply.get("text", ""))
    images = [{"type": "image", "data": image["data"],
               "mimeType": image.get("media_type") or "image/png"}
              for image in reply.get("images") or () if image.get("data")]
    texts = [{"type": "text", "text": text}] if text or not images else []
    return {"content": texts + images, "isError": bool(reply.get("is_error"))}


class AppTools:
    """The bundled server: every request is one exchange with the app's socket.

    ``claim`` takes the connection a request waits on, so that cancelling the
    request closes it. False means it was cancelled already.
    """

    info = {"serverInfo": {"name": SERVER_NAME, "version": "0.1.0"}}

    def __init__(self, address: str, token: str | None) -> None:
        self.address = address
        self.token = token

    def list(self, claim: Any) -> Any:
        listed = self.ask({"op": "list"}, claim)
        if "tools" not in listed:  # refused, or closed first: never "no tools"
            raise ConnectionError(listed.get("error") or NO_LIST)
        return [tool_entry(spec) for spec in listed["tools"]]

    def call(self, name: str, arguments: dict[str, Any], meta: Any, claim: Any) -> dict[str, Any]:
        request = {"op": "call", "name": name, "arguments": arguments}
        tool_use_id = meta.get(TOOL_USE_ID_META_KEY) if isinstance(meta, dict) else None
        if tool_use_id and isinstance(tool_use_id, str):
            request["tool_use_id"] = tool_use_id
        return call_result(self.ask(request, claim))

    def ask(self, request: dict[str, Any], claim: Any) -> dict[str, Any]:
        with dial(self.address) as sock:
            return exchange(sock, request, self.token) if claim(sock) else {}


def is_id(value: Any) -> bool:
    return type(value) in (str, int)  # not a bool, which equals 0 or 1


def an_object(value: Any) -> Any:
    """``value``, or an empty object where the client left it out."""
    return {} if value is None else value


class Bridge:
    """Answers the client's messages from ``server``; every list or call has a thread."""

    def __init__(self, server: Any, write: Any) -> None:
        self.server = server
        self.write = write  # one line of bytes to the client
        # Requests nobody has answered yet, with their connection once there is one.
        # Whoever removes an id owns its answer.
        self.open: dict[Any, socket.socket | None] = {}
        self.lock = threading.Lock()
        self.writing = threading.Lock()

    def receive(self, line: bytes) -> None:
        try:
            message = json.loads(line)
        except (ValueError, RecursionError):
            return
        if not isinstance(message, dict) or "method" not in message:
            return
        method, params = message["method"], an_object(message.get("params"))
        fits = isinstance(params, dict) and (method != "tools/call" or (
            isinstance(params.get("name"), str)
            and isinstance(an_object(params.get("arguments")), dict)))
        if "id" not in message:
            if method == "notifications/cancelled" and fits and is_id(params.get("requestId")):
                self.cancel(params["requestId"])
            return
        asked = message["id"]
        if not is_id(asked):
            return  # nothing to address an answer to
        if not fits:
            self.send(asked, error={"code": INVALID_PARAMS, "message": "Invalid request parameters"})
        elif method == "initialize":
            version = params.get("protocolVersion")
            self.send(asked, result={
                "protocolVersion": version if version in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[-1],
                "capabilities": {"tools": {"listChanged": False}},
                **self.server.info,
            })
        elif method == "ping":
            self.send(asked, result={})
        elif method in ("tools/list", "tools/call"):
            with self.lock:
                self.open[asked] = None
            threading.Thread(target=self.answer, args=(asked, method, params), daemon=True).start()
        else:
            self.send(asked, error={"code": METHOD_NOT_FOUND, "message": "Method not found"})

    def answer(self, asked: Any, method: str, params: dict[str, Any]) -> None:
        def claim(sock: socket.socket) -> bool:
            with self.lock:
                if asked not in self.open:
                    return False
                self.open[asked] = sock
                return True

        reply: dict[str, Any]
        try:
            if method == "tools/list":
                reply = {"result": {"tools": self.server.list(claim)}}
            else:
                reply = {"result": self.server.call(
                    params["name"], an_object(params.get("arguments")), params.get("_meta"), claim)}
        except Exception as error:  # noqa: BLE001 - the client gets an answer to every request
            if method == "tools/list":
                reply = {"error": {"code": 0, "message": str(error)}}
            else:
                reply = {"result": call_result({"text": str(error), "is_error": True})}
        if self.close(asked):
            self.send(asked, **reply)

    def close(self, asked: Any) -> bool:
        """Take the request; False if it was answered already."""
        with self.lock:
            return self.open.pop(asked, self) is not self  # type: ignore[comparison-overlap]

    def cancel(self, asked: Any) -> None:
        with self.lock:
            if asked not in self.open:
                return
            sock = self.open.pop(asked)
            if sock is not None:
                try:
                    sock.shutdown(socket.SHUT_RDWR)  # its thread reads the end and stops
                except OSError:
                    pass
        self.send(asked, error={"code": 0, "message": "Request cancelled"})

    def send(self, asked: Any, **outcome: Any) -> None:
        line = json.dumps({"jsonrpc": "2.0", "id": asked, **outcome}).encode() + b"\n"
        with self.writing:
            self.write(line)


def serve(server: Any) -> None:
    """Answer the client on stdin and stdout until it goes, then end the process."""
    out = sys.stdout.buffer

    def write(line: bytes) -> None:
        try:
            out.write(line)
            out.flush()
        except OSError:  # the client is gone
            os._exit(0)

    bridge = Bridge(server, write)
    for line in sys.stdin.buffer:
        bridge.receive(line)
    # The client is gone: a call still running has nobody to answer, so do not wait for it.
    os._exit(0)


def main(argv: list[str]) -> None:
    if len(argv) != 2 or argv[0] != "--socket":
        sys.exit("usage: bridge_child.py --socket <unix socket path or tcp:host:port>")
    serve(AppTools(argv[1], os.environ.get(TOKEN_ENV) or None))


if __name__ == "__main__":
    main(sys.argv[1:])
