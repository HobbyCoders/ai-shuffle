"""The browser tools for a CLI: MCP over stdio on one side, the app's RPC route on the other.

An agent with its own MCP client starts one of these and keeps it for as long as it
lives, so it is a script on the standard library, run with ``python -I -S``: about
13 MB where the Node proxy (browser-mcp/src/proxy.ts) costs 38. ``relay_config`` in
native_browser_proxy.py puts it in the Node proxy's place. The protocol is
``fluid.tools.mcp.bridge_child``, whose folder and the tool catalog are the arguments.

A call uses the same token-authenticated route as the native engine's, and the messages
below are the only text about a failure that reaches an agent.
"""

from __future__ import annotations

import json
import os
import sys
import time
from http.client import HTTPConnection, HTTPSConnection
from urllib.parse import urlsplit

TYPE_CHECKING = False  # ``typing`` itself costs memory in every agent
if TYPE_CHECKING:
    from typing import Any

MAX_PAYLOAD = 262144
MAX_RESPONSE = 16 * 1024 * 1024
MAX_REFUSAL = 4096
TIMEOUT_SECONDS = 90
UNAVAILABLE = "Browser runtime unavailable; outcome unknown, not replayed"

# Kept in sync with browser-mcp/src/proxy.ts. Only proxy-owned text is shown.
UNAVAILABLE_MESSAGES = {
    "checkout_branch_mismatch": (
        "Browser unavailable: this session's checkout is not on its branch (detached "
        "or switched HEAD). Switch the worktree back to the session's branch."
    ),
    'session_unavailable': 'Session unavailable',
    'profile_unavailable': 'Session profile unavailable',
    'project_not_checked_out': 'Session project is not checked out on this device',
    'runtime_unavailable': 'Browser runtime unavailable',
    'runtime_owned': 'An existing browser runtime already owns this session',
    'runtime_closed': 'Browser runtime closed',
    'runtime_identity_mismatch': 'Browser runtime did not report its expected identity',
    'initial_tab_failed': 'Browser could not open its initial tab',
    'runtime_expired': 'Browser runtime expired',
    'runtime_disconnected': 'Browser runtime disconnected',
    'runtime_busy': 'Browser runtime busy',
    'outcome_unknown': 'Browser runtime disconnected; outcome unknown',
    'start_failed': 'Browser runtime could not start',
    "stale_build": (
        "The browser tool build is out of date. Rebuild browser-mcp or redeploy "
        "the app image, then try again."
    ),
}


def unavailable(status: int, raw: bytes = b"") -> str:
    if status == 503:
        try:
            body = json.loads(raw)
            reason = body.get("reason") if isinstance(body, dict) else None
            message = UNAVAILABLE_MESSAGES.get(reason) if isinstance(reason, str) else None
            if message:
                return f"{message} (HTTP 503); outcome unknown, not replayed"
        except (ValueError, UnicodeError, RecursionError):
            pass
    return f"Browser runtime unavailable (HTTP {int(status)}); outcome unknown, not replayed"


def error(message: str) -> dict[str, Any]:
    """A failure in the shape the browser tools give theirs, which their instructions name."""
    text = json.dumps({"ok": False, "error": message}, ensure_ascii=False, separators=(",", ":"))
    return {"content": [{"type": "text", "text": text}], "isError": True}


def rpc_target(register_url: str) -> tuple[str, str, int | None, str, str]:
    """``(scheme, host, port, path, origin)`` of the RPC route beside the register route."""
    url = urlsplit(register_url)
    if url.scheme not in ("http", "https") or not url.hostname:
        raise ValueError("Invalid browser RPC URL")
    path = url.path.removesuffix("/")
    if path.endswith("/register"):
        path = path.removesuffix("register") + "rpc"
    host = f"[{url.hostname}]" if ":" in url.hostname else url.hostname
    default = url.port in (None, 443 if url.scheme == "https" else 80)
    origin = f"{url.scheme}://{host}" + ("" if default else f":{url.port}")
    return url.scheme, url.hostname, url.port, path, origin


def forward(name: str, arguments: dict[str, Any], env: Any) -> dict[str, Any]:
    """One call to the app, sent once: a call that failed may still have run."""
    try:
        scheme, host, port, path, origin = rpc_target(env["AIS_PANEL_REGISTER_URL"])
        body = json.dumps(
            {"session_id": env["AIS_SESSION_ID"], "token": env["AIS_PANEL_TOKEN"],
             "tool": name, "arguments": arguments},
            ensure_ascii=False, separators=(",", ":"),
        ).encode("utf-8", "surrogatepass")
        if len(body) > MAX_PAYLOAD:
            return error("Browser payload too large")
        deadline = time.monotonic() + TIMEOUT_SECONDS
        connect = HTTPSConnection if scheme == "https" else HTTPConnection
        connection = connect(host, port, timeout=TIMEOUT_SECONDS)
        try:
            connection.connect()
            sock = connection.sock  # http.client drops its own reference early

            def read(limit: int) -> bytes:
                raw = bytearray()
                while not response.isclosed():  # closed once read whole, its socket too
                    sock.settimeout(max(0.001, deadline - time.monotonic()))
                    chunk = response.read1(65536)
                    raw += chunk
                    if len(raw) > limit:
                        raise ValueError("Response too large")
                    if not chunk and response.length:
                        raise EOFError("Response cut short")
                return bytes(raw)

            connection.request("POST", path, body, {"content-type": "application/json", "origin": origin})
            response = connection.getresponse()
            if not 200 <= response.status < 300:  # redirects too: never followed
                try:
                    raw = read(MAX_REFUSAL) if response.status == 503 else b""
                except Exception:  # noqa: BLE001 - the status is still worth having
                    raw = b""
                return error(unavailable(response.status, raw))
            result = json.loads(read(MAX_RESPONSE))
            if not isinstance(result, dict):
                raise TypeError("Invalid MCP response")
            return result
        finally:
            connection.close()
    except Exception:  # noqa: BLE001 - never show addresses, tokens or response bodies
        return error(UNAVAILABLE)


class Browser:
    def __init__(self, catalog: dict[str, Any], env: Any) -> None:
        self.tools = [{key: tool[key] for key in ("name", "description", "inputSchema")}
                      for tool in catalog["tools"]]
        self.info: dict[str, Any] = {"serverInfo": {"name": "browser", "version": "0.1.0"}}
        if catalog.get("instructions"):
            self.info["instructions"] = catalog["instructions"]
        self.env = env

    def list(self, claim: Any) -> Any:
        return self.tools

    def call(self, name: str, arguments: dict[str, Any], meta: Any, claim: Any) -> dict[str, Any]:
        # Not claimed: a cancelled call is answered at once, and runs to its end in
        # the app, which has no way to take back a click.
        return forward(name, arguments, self.env)


def main(argv: list[str]) -> None:
    protocol, catalog = argv
    sys.path.append(protocol)  # last, so nothing there can stand in for the standard library
    from bridge_child import serve  # type: ignore[import-not-found]

    with open(catalog, encoding="utf-8") as file:
        serve(Browser(json.load(file), os.environ))


if __name__ == "__main__":
    main(sys.argv[1:])
