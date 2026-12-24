"""Browser tools without one Node discovery/proxy process per session.

Only the app-managed proxy config is eligible. The build exports its metadata
catalog; absent/invalid catalogs fall back to STDIO, so source-only installs do
not lose browser tools. Calls still use the exact token-authenticated RPC route
(the same origin guard, session validation, actor ownership and SSRF policy),
not a direct runtime shortcut. Runtime startup remains demand-driven.
"""

from __future__ import annotations

import asyncio
import copy
import json
import re
import sys
from functools import lru_cache
from pathlib import Path

import httpx
from fluid.tools.inproc import InprocTool, create_inproc_server
from fluid.tools.mcp import bridge_child

from app.core import browser_relay
from app.core.browser_relay import (
    MAX_PAYLOAD,
    MAX_REFUSAL,
    MAX_RESPONSE,
    TIMEOUT_SECONDS,
    UNAVAILABLE,
    unavailable,
)


def _error(message):
    return {"content": [{"type": "text", "text": message}], "isError": True}


@lru_cache(maxsize=8)
def _catalog(path: str, modified: int, size: int):
    # mtime/size are cache keys, so an in-place development build is not stale.
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    tools = data.get("tools")
    if (
        data.get("version") != 1
        or not isinstance(tools, list)
        or not 1 <= len(tools) <= 64
    ):
        raise ValueError("Invalid browser catalog")
    names = set()
    for tool in tools:
        name = tool.get("name")
        if (
            not isinstance(name, str)
            or not re.fullmatch(r"browser_[a-z_]+", name)
            or name in names
            or not isinstance(tool.get("description"), str)
            or not isinstance(tool.get("inputSchema"), dict)
            or tool["inputSchema"].get("type") != "object"
        ):
            raise ValueError("Invalid browser tool metadata")
        names.add(name)
    # The server's MCP ``instructions`` (its operating rules: refs, stale
    # screenshots, human control). The STDIO server sends them at initialize;
    # this path has no handshake, so the build exports them here.
    instructions = data.get("instructions")
    if not isinstance(instructions, str) or not instructions.strip():
        instructions = None
    return tools, instructions


async def forward_tool(name: str, arguments: dict, env: dict):
    """Bounded, non-replaying forwarding, equivalent to browser-mcp proxy.ts."""
    try:
        session_id = env["AIS_SESSION_ID"]
        token = env["AIS_PANEL_TOKEN"]
        url = httpx.URL(env["AIS_PANEL_REGISTER_URL"])
        if url.scheme not in {"http", "https"} or not url.host:
            raise ValueError("Invalid browser RPC URL")
        url = url.copy_with(
            path=re.sub(r"/register/?$", "/rpc", url.path), query=None, fragment=None
        )
        origin = str(url.copy_with(path="/", query=None, fragment=None)).rstrip("/")
        body = json.dumps(
            {
                "session_id": session_id,
                "token": token,
                "tool": name,
                "arguments": arguments,
            },
            ensure_ascii=False,
            allow_nan=False,
            separators=(",", ":"),
        ).encode("utf-8")
        if len(body) > MAX_PAYLOAD:
            return _error("Browser payload too large")
        # No retries or redirects: an admitted browser mutation may have run.
        async with (
            asyncio.timeout(TIMEOUT_SECONDS),
            httpx.AsyncClient(
                timeout=TIMEOUT_SECONDS, follow_redirects=False, trust_env=False
            ) as client,
            client.stream(
                "POST",
                url,
                content=body,
                headers={"content-type": "application/json", "origin": origin},
            ) as response,
        ):
            if not response.is_success:
                # Only 503's closed reason code is trusted, never arbitrary text.
                # Bound error bodies separately; do not buffer a large error page.
                raw = bytearray()
                if response.status_code == 503:
                    try:
                        async for chunk in response.aiter_bytes():
                            if len(raw) + len(chunk) > MAX_REFUSAL:
                                return _error(unavailable(response.status_code))
                            raw.extend(chunk)
                    except Exception:  # noqa: BLE001 -- retain status, never leak body errors
                        return _error(unavailable(response.status_code))
                return _error(unavailable(response.status_code, raw))
            raw = bytearray()
            async for chunk in response.aiter_bytes():
                if len(raw) + len(chunk) > MAX_RESPONSE:
                    return _error(UNAVAILABLE)
                raw.extend(chunk)
            result = json.loads(raw)
            if not isinstance(result, dict):
                raise TypeError("Invalid MCP response")
            return result
    except Exception:  # noqa: BLE001 -- never leak routing/token details or replay a mutation
        # Never expose worker URLs, tokens, or response bodies in an error.
        return _error(UNAVAILABLE)


def _managed(config) -> tuple[Path, list, str | None, dict] | None:
    """The app's own browser proxy entry: catalog file, tools, instructions, routing.

    None for anything else (a user's or external server) and for a build without a
    usable catalog.
    """
    from app.core.builtin_mcp_servers import _browser_mcp_entry

    if (
        not isinstance(config, dict)
        or config.get("command") != "node"
        or config.get("type", "stdio") != "stdio"
        or config.get("transport", "stdio") != "stdio"
    ):
        return None
    env = config.get("env") or {}
    args = config.get("args") or []
    if not isinstance(env, dict) or not isinstance(args, list):
        return None
    if (
        env.get("AIS_BROWSER_MODE") != "proxy"
        or len(args) != 1
        or not all(
            env.get(key)
            for key in ("AIS_SESSION_ID", "AIS_PANEL_TOKEN", "AIS_PANEL_REGISTER_URL")
        )
    ):
        return None
    try:
        entry = Path(_browser_mcp_entry()).resolve()
        if Path(args[0]).resolve() != entry:
            return None  # Never replace a user/external MCP server.
        path = entry.with_name("catalog.json")
        stat = path.stat()
        if stat.st_size > MAX_PAYLOAD:
            return None
        catalog, instructions = _catalog(str(path), stat.st_mtime_ns, stat.st_size)
    except (OSError, ValueError, TypeError, AttributeError):
        return None

    # Retain only routing fields, not provider credentials from the child env.
    routing = {
        key: env[key]
        for key in ("AIS_SESSION_ID", "AIS_PANEL_TOKEN", "AIS_PANEL_REGISTER_URL")
    }

    return path, catalog, instructions, routing


def relay_config(config):
    """``config`` as an agent's own MCP client should start it.

    The managed browser proxy becomes the small relay (browser_relay.py), with the
    same tools and route; every other config comes back unchanged.
    """
    managed = _managed(config)
    if managed is None:
        return config
    path, _, _, routing = managed
    return {
        **config,
        "command": sys.executable,
        "args": ["-I", "-S", browser_relay.__file__, str(Path(bridge_child.__file__).parent), str(path)],
        "env": routing,
    }


def uses_native_browser_proxy(config) -> bool:
    """Whether ``register_native_browser_proxy`` would take this server."""
    return _managed(config) is not None


def register_native_browser_proxy(registry, config) -> bool:
    """Return True only when the managed STDIO helper has been replaced."""
    managed = _managed(config)
    if managed is None:
        return False
    _, catalog, instructions, routing = managed

    def handler(name):
        async def call(arguments):
            from dataclasses import replace

            from fluid.tools.hardening import (
                elision_notice,
                fence_untrusted,
                scrub_error_text,
            )
            from fluid.tools.registry import _normalize

            outcome = _normalize(await forward_tool(name, arguments, routing))
            if name == "browser_watch":
                # Media travels in the model's typed content, not a second
                # base64 copy in the raw MCP envelope sent to UI clients.
                outcome = replace(outcome, ui=None)
            # Transport is local; page content is not. Preserve dispatch's MCP
            # hardening instead of treating browser output as trusted host text.
            if outcome.is_error:
                return replace(outcome, text=scrub_error_text(outcome.text))
            if outcome.text:
                text = outcome.text
                notice = elision_notice(text)
                if notice:
                    text = f"{text}\n\n{notice}"
                return replace(
                    outcome, text=fence_untrusted(text, f"mcp__browser__{name}")
                )
            return outcome

        return call

    # Match connect_mcp's collision rule: an external server cannot replace an
    # existing builtin or in-process tool and inherit its loaded/safe status.
    reserved = {
        tool.name
        for tool in registry.list_tools(loaded_only=False)
        if tool.source != "mcp"
    }
    tools = [
        InprocTool(
            name=tool["name"],
            description=tool["description"],
            input_schema=copy.deepcopy(tool["inputSchema"]),
            handler=handler(tool["name"]),
            risk="write",
        )
        for tool in catalog
        if f"mcp__browser__{tool['name']}" not in reserved
    ]
    registry.register_inproc(create_inproc_server("browser", tools), defer=True)
    setter = getattr(registry, "set_server_instructions", None)
    if setter is not None:
        setter("browser", instructions)
    return True
