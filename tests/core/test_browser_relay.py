"""The browser relay an agent's own MCP client starts, as the real process."""

import asyncio
import copy
import json
import subprocess
import sys
from contextlib import asynccontextmanager

import pytest
from fluid.tools.child_env import child_env_with_overlay
from tests.core.test_native_browser_proxy import CATALOG, ENV
from tests.core.test_native_browser_proxy import managed as managed

from app.core import browser_relay, native_browser_proxy

pytestmark = pytest.mark.asyncio
CALLED = {"content": [{"type": "text", "text": "ü"}], "structuredContent": {"exact": [1, 2]}, "_meta": {"v": 1}}


class Route:
    """The app's RPC route: records what arrives and sends ``answer`` as raw bytes."""

    def __init__(self) -> None:
        self.requests: list[tuple[str, dict[str, str], dict]] = []
        self.release: asyncio.Event | None = None
        self.reply(200, CALLED)

    def reply(self, status: int, body, headers: str = "") -> None:
        raw = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.answer = (f"HTTP/1.1 {status} X\r\ncontent-length: {len(raw)}\r\n"
                       f"{headers}connection: close\r\n\r\n").encode() + raw

    async def serve(self, reader, writer) -> None:
        head = (await reader.readuntil(b"\r\n\r\n")).decode().split("\r\n")
        headers = dict(line.lower().split(": ", 1) for line in head[1:] if line)
        body = await reader.readexactly(int(headers["content-length"]))
        self.requests.append((head[0], headers, json.loads(body.decode("utf-8"))))
        if self.release:
            await self.release.wait()
        writer.write(self.answer)
        writer.close()


class Client:
    def __init__(self, process) -> None:
        self.process = process
        self.asked = 0

    def send(self, message: dict) -> None:
        self.process.stdin.write(json.dumps({"jsonrpc": "2.0", **message}).encode() + b"\n")

    async def read(self) -> dict:
        return json.loads(await asyncio.wait_for(self.process.stdout.readline(), 15))

    async def ask(self, method: str, params: dict) -> dict:
        self.asked += 1
        self.send({"id": self.asked, "method": method, "params": params})
        reply = await self.read()
        assert reply["id"] == self.asked
        return reply["result"]

    async def call(self, name: str, arguments: dict) -> dict:
        return await self.ask("tools/call", {"name": name, "arguments": arguments})


@asynccontextmanager
async def relay(config: dict, route: Route):
    server = await asyncio.start_server(route.serve, "127.0.0.1", 0)
    url = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}/api/v1/browser/panel/register"
    config = native_browser_proxy.relay_config({**config, "env": {**ENV, "AIS_PANEL_REGISTER_URL": url}})
    process = await asyncio.create_subprocess_exec(
        config["command"], *config["args"], env=child_env_with_overlay(config["env"]),
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, limit=32 * 1024 * 1024)
    try:
        yield Client(process)
    finally:
        if process.returncode is None:
            process.kill()
        await process.wait()
        server.close()


async def test_the_managed_browser_is_started_as_the_relay_with_routing_only(managed) -> None:
    config, _ = managed
    config = {**config, "type": "stdio", "env": {**ENV, "ANTHROPIC_API_KEY": "not for the relay"}}
    before = copy.deepcopy(config)
    started = native_browser_proxy.relay_config(config)
    assert config == before  # the native engine and the runtime read the same map
    assert started["type"] == "stdio" and started["command"] == sys.executable
    assert started["args"][:3] == ["-I", "-S", browser_relay.__file__]
    assert started["env"] == {key: ENV[key] for key in
                              ("AIS_SESSION_ID", "AIS_PANEL_TOKEN", "AIS_PANEL_REGISTER_URL")}
    assert ENV["AIS_PANEL_TOKEN"] not in " ".join(started["args"])


async def test_another_server_or_a_missing_catalog_keeps_its_own_process(managed) -> None:
    config, catalog = managed
    for other in ({**config, "args": ["mine.js"]}, {"type": "http", "url": "https://example.com"}):
        assert native_browser_proxy.relay_config(other) is other
    catalog.unlink()
    assert native_browser_proxy.relay_config(config) is config


async def test_both_kinds_of_agent_get_the_relay_and_the_native_engine_does_not(managed) -> None:
    from app.core.provider import harness_adapter as adapter
    from app.core.provider.types import SessionOptions

    config, _ = managed
    options = SessionOptions(model="claude", mcp_servers={"browser": config, "other": {"command": "x"}})
    for servers in (adapter._delegated_external_mcp_servers(options),
                    adapter._agent_mcp_servers(options.mcp_servers)):
        assert servers["browser"]["args"][2] == browser_relay.__file__
        assert servers["other"] == {"command": "x"}
    assert adapter._native_external_mcp_servers(options)["browser"] == config


async def test_it_serves_the_catalog_and_passes_calls_and_results_on_unchanged(managed) -> None:
    config, catalog = managed
    catalog.write_text(json.dumps({**CATALOG, "instructions": "Refs go stale."}))
    route = Route()
    async with relay(config, route) as client:
        hello = await client.ask("initialize", {"protocolVersion": "2025-06-18"})
        assert (hello["serverInfo"]["name"], hello["instructions"]) == ("browser", "Refs go stale.")
        assert await client.ask("tools/list", {}) == {"tools": CATALOG["tools"]}
        arguments = {"url": "https://example.com/é", "odd": "\ud800"}
        assert await client.call("browser_navigate", arguments) == CALLED
    (line, headers, body), = route.requests
    assert line == "POST /api/v1/browser/panel/rpc HTTP/1.1"
    assert headers["origin"] == f"http://{headers['host']}"
    assert body == {"session_id": "session", "token": "private-test-token",
                    "tool": "browser_navigate", "arguments": arguments}


async def test_a_refused_call_shows_the_status_or_a_known_reason_and_is_sent_once(managed) -> None:
    config, _ = managed
    route = Route()
    plain = "Browser runtime unavailable (HTTP {}); outcome unknown, not replayed"
    known = browser_relay.UNAVAILABLE_MESSAGES["runtime_busy"] + " (HTTP 503); outcome unknown, not replayed"
    cases = [
        (302, b"secret", browser_relay.UNAVAILABLE), (403, b"secret", plain.format(403)),
        (503, {"reason": "runtime_busy", "detail": "secret"}, known),
        (503, {"reason": "secret"}, plain.format(503)), (503, {"reason": ["runtime_busy"]}, plain.format(503)),
        (503, {"reason": "runtime_busy", "pad": "x" * 4096}, plain.format(503)),
        (200, b"secret, not json", browser_relay.UNAVAILABLE), (200, b"[]", browser_relay.UNAVAILABLE),
        (200, b"x" * (browser_relay.MAX_RESPONSE + 1), browser_relay.UNAVAILABLE),
    ]
    async with relay(config, route) as client:
        for number, (status, body, text) in enumerate(cases, 1):
            route.reply(status, body, "location: /secret\r\n")
            assert await client.call("browser_navigate", {}) == browser_relay.error(text)
            assert len(route.requests) == number
        assert await client.call("browser_eval", {"code": "x" * 270_000}) == browser_relay.error(
            "Browser payload too large")
        assert len(route.requests) == len(cases)
        # Answers that stop halfway, though what came is valid JSON; a chunked one; one at the limit.
        for cut in (b"content-length: 500\r\n\r\n{}", b"transfer-encoding: chunked\r\n\r\n2\r\n{}\r\n5\r\n"):
            route.answer = b"HTTP/1.1 200 OK\r\n" + cut
            assert await client.call("browser_status", {}) == browser_relay.error(browser_relay.UNAVAILABLE)
        route.answer = b"HTTP/1.1 503 X\r\ncontent-length: 500\r\n\r\n{\"reason\": \"runtime_busy\"}"
        assert await client.call("browser_status", {}) == browser_relay.error(plain.format(503))
        route.answer = (b"HTTP/1.1 200 OK\r\ntransfer-encoding: chunked\r\n\r\n"
                        b"c\r\n{\"content\": \r\n3\r\n[]}\r\n0\r\n\r\n")
        assert await client.call("browser_status", {}) == {"content": []}
        whole = {"content": [{"type": "text", "text": "x" * (browser_relay.MAX_RESPONSE - 100)}]}
        route.reply(200, whole)
        assert await client.call("browser_status", {}) == whole


async def test_a_cancelled_call_is_answered_at_once_and_never_again(managed) -> None:
    config, _ = managed
    route = Route()
    route.release = asyncio.Event()
    async with relay(config, route) as client:
        client.send({"id": "slow", "method": "tools/call", "params": {"name": "browser_status"}})
        while not route.requests:
            await asyncio.sleep(0.01)
        client.send({"method": "notifications/cancelled", "params": {"requestId": "slow"}})
        assert (await client.read())["error"]["message"] == "Request cancelled"
        route.release.set()
        assert await client.call("browser_status", {}) == CALLED


async def test_a_refusal_does_not_wait_for_a_body_nobody_reads(monkeypatch) -> None:
    monkeypatch.setattr(browser_relay, "TIMEOUT_SECONDS", 5)
    done = asyncio.Event()

    async def stall(reader, writer) -> None:
        await reader.readuntil(b"\r\n\r\n")
        writer.write(b"HTTP/1.1 403 X\r\ncontent-length: 5\r\n\r\n")
        await done.wait()
        writer.close()

    server = await asyncio.start_server(stall, "127.0.0.1", 0)
    async with server:
        env = {**ENV, "AIS_PANEL_REGISTER_URL": f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}/register"}
        result = await asyncio.wait_for(
            asyncio.to_thread(browser_relay.forward, "browser_status", {}, env), 3)
        done.set()
    assert result == browser_relay.error("Browser runtime unavailable (HTTP 403); outcome unknown, not replayed")


async def test_a_failure_has_the_shape_the_browser_instructions_name() -> None:
    result = browser_relay.error("Browser runtime busy")
    assert result["isError"]
    assert json.loads(result["content"][0]["text"]) == {"ok": False, "error": "Browser runtime busy"}


@pytest.mark.parametrize("staged", [
    [b"HTTP/1.1 200 OK\r\n", b"content-length: 2\r\n\r\n", b"{}"],  # slow headers
    [b"HTTP/1.1 200 OK\r\ncontent-length: 2\r\n\r\n", b"{", b"}"],  # slow body
    [b"HTTP/1.1 200 OK\r\nconnection: close\r\n\r\n{}", b" ", b" "],  # ends with the connection
])
async def test_the_time_limit_covers_the_whole_answer(monkeypatch, staged: list[bytes]) -> None:
    monkeypatch.setattr(browser_relay, "TIMEOUT_SECONDS", 0.5)

    async def drip(reader, writer) -> None:
        await reader.readuntil(b"\r\n\r\n")
        for part in staged:  # every wait is shorter than the limit
            writer.write(part)
            await asyncio.sleep(0.3)
        writer.close()

    server = await asyncio.start_server(drip, "127.0.0.1", 0)
    async with server:
        env = {**ENV, "AIS_PANEL_REGISTER_URL": f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}/register"}
        began = asyncio.get_running_loop().time()
        result = await asyncio.to_thread(browser_relay.forward, "browser_status", {}, env)
        assert result == browser_relay.error(browser_relay.UNAVAILABLE)
        assert asyncio.get_running_loop().time() - began < 0.8


@pytest.mark.parametrize("url,origin,port", [
    ("http://localhost:8000/x/register/?a=1#b", "http://localhost:8000", 8000),
    ("https://worker.example:443/x/register", "https://worker.example", 443),
    ("http://[::1]:8000/x/register", "http://[::1]:8000", 8000),
])
async def test_the_route_beside_the_register_address(url: str, origin: str, port: int) -> None:
    target = browser_relay.rpc_target(url)
    assert (target[2], target[3], target[4]) == (port, "/x/rpc", origin)


async def test_the_relay_loads_only_what_it_needs() -> None:
    probe = ("import sys; exec(compile(open(sys.argv[1], encoding='utf-8').read(), 'relay', 'exec'), "
             "{'__name__': 'probe'}); print(*{name.partition('.')[0] for name in sys.modules})")
    done = subprocess.run([sys.executable, "-I", "-S", "-c", probe, browser_relay.__file__],
                          capture_output=True, text=True, timeout=30, check=True)
    assert not {"mcp", "httpx", "pydantic", "anyio", "asyncio", "app", "fluid"} & set(done.stdout.split())
