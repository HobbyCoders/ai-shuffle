"""A tool (MCP) server that is slow or not running holds up nothing but itself."""
import asyncio
import json
import random
import sys

import httpx
import psutil
import pytest

import app.core.provider.harness_adapter as ha
from app.core.agent_types import AgentOptions
from app.core.provider import mcp_reachability as reach
from app.core.provider.types import SessionOptions
from app.core.session_pool import SessionState, reconnect_option_names
from fluid.tools.mcp.client import ToolDescriptor
from fluid.tools.registry import ToolRegistry, api_tool_name, servers_may_share_names

from tests.core.helpers import FIXTURES

URL = {"type": "http", "url": "http://127.0.0.1:9/mcp"}
KEY = reach.server_key(ha._normalize_mcp_config_for_fluid("x", URL))
REFUSED = httpx.ConnectError("All connection attempts failed")
TOKEN = "made-up-token-7391"


class Clock:
    now = 1000.0

    def __call__(self):
        return self.now


@pytest.fixture
def clock(monkeypatch):
    clock = Clock()
    memory = reach.UnreachableServers(clock)
    monkeypatch.setattr(ha, "unreachable_servers", memory)
    return clock


@pytest.fixture
def servers(monkeypatch):
    """``{name: answer}``: an exception, a tool-name list or an async callable."""
    answers, asked = {}, []

    async def open_mcp(self, name, config, within=None):
        asked.append(name)
        answer = answers[name]
        if callable(answer):
            answer = await answer()
        if isinstance(answer, BaseException):
            raise answer
        return [ToolDescriptor(n, n, {"type": "object"}) for n in answer]

    monkeypatch.setattr(ToolRegistry, "open_mcp", open_mcp)
    return answers, asked


async def _chat(configs, *, native=True, **restrictions):
    adapter = ha.HarnessAdapter()
    registry = await adapter._build_registry(
        SessionOptions(model="gpt-4o", mcp_servers=configs, **restrictions),
        native=native, host_mcp=not native)
    return adapter, registry


async def _one_after_another(configs):
    """How every chat connected before some connected their servers together."""
    registry = ToolRegistry()
    for name in sorted(configs):
        try:
            await registry.connect_mcp(name, ha._normalize_mcp_config_for_fluid(name, configs[name]))
        except Exception:
            pass
    return registry


def _mcp_tools(registry):
    return [s.name for s in registry.list_tools(loaded_only=False) if s.source == "mcp"]


def _bound(registry):
    """``[(tool name, its server, the server's own name for it)]``, in order."""
    return [(name, e.server, e.remote_name) for name, e in registry._entries.items()
            if e.spec.source == "mcp"]


async def test_servers_connect_together_and_register_in_settings_order(servers, clock):
    answers, asked = servers
    everyone, last_done = asyncio.Event(), asyncio.Event()

    def answer(tools, wait_for, done=None):
        async def run():
            if len(asked) == 3:
                everyone.set()
            await asyncio.wait_for(everyone.wait(), 5)  # one after another never gets here
            if wait_for is not None:
                await wait_for.wait()
            if done is not None:
                done.set()
            return tools
        return run

    # "a.b" and "a_b" both become a_b: the name depends on who registers first.
    answers.update({"a": answer(["x.y", "x_y"], last_done), "b": answer(RuntimeError("broken"), None),
                    "c": answer(["z"], None, last_done)})
    adapter, registry = await _chat({n: {"command": n} for n in "cba"})
    together = _mcp_tools(registry)
    assert together[0] == "mcp__a__x_y" and together[-1] == "mcp__c__z" and len(together) == 3

    one_by_one = ToolRegistry()
    answers.update({"a": ["x.y", "x_y"], "c": ["z"]})
    for name in "ac":
        await one_by_one.connect_mcp(name, {})
    assert together == _mcp_tools(one_by_one)
    await adapter.disconnect_transport()


async def test_a_refusing_server_is_skipped_until_its_time_is_up(servers, clock, caplog):
    answers, asked = servers
    answers.update(down=REFUSED, up=["x"])
    configs = {"down": URL, "up": {"command": "up"}}
    for _ in range(2):
        adapter, registry = await _chat(configs)
        assert _mcp_tools(registry) == ["mcp__up__x"]
        await adapter.disconnect_transport()
    assert asked == ["down", "up", "up"]
    assert "MCP server down skipped for now: it refused the connection" in caplog.text
    assert "asked again by a new connection in 60 s" in caplog.text

    # Changed settings (here a header) are another connection: tried at once.
    adapter, _ = await _chat({"down": {**URL, "headers": {"X-Key": "new"}}})
    await adapter.disconnect_transport()
    assert asked.count("down") == 2
    clock.now += 61
    answers["down"] = ["back"]
    adapter, registry = await _chat(configs)
    assert _mcp_tools(registry) == ["mcp__down__back", "mcp__up__x"]
    await adapter.disconnect_transport()


@pytest.mark.parametrize("exc", [httpx.HTTPStatusError("401", request=None, response=httpx.Response(401)),
                                 FileNotFoundError("no such program")])
async def test_an_error_that_is_not_silence_is_never_remembered(servers, clock, exc):
    answers, asked = servers
    answers["s"] = exc
    for _ in range(2):
        adapter, registry = await _chat({"s": URL})
        await adapter.disconnect_transport()
    assert asked == ["s", "s"]


async def test_a_local_command_that_never_answers_is_not_skipped(servers, clock):
    answers, asked = servers
    answers["s"] = TimeoutError()
    for _ in range(2):
        adapter, _ = await _chat({"s": {"command": "s"}})
    assert asked == ["s", "s"]


async def test_a_chat_that_skipped_a_server_stays_as_it_is(servers, clock):
    """It is not rebuilt for the server; the next connect has it."""
    answers, asked = servers
    answers["down"] = REFUSED
    await _chat({"down": URL})
    skipped_it, registry = await _chat({"down": URL})
    answers["down"] = ["back"]
    ha.unreachable_servers.forget_all()
    options = AgentOptions(mcp_servers={"down": URL})
    state = SessionState(adapter=skipped_it, connect_options=options)
    assert reconnect_option_names(state, options) == [] and _mcp_tools(registry) == []
    assert "down: it refused" in registry.unavailable_note()
    # Changed server settings do reach an open chat, whatever was skipped.
    changed = AgentOptions(mcp_servers={"down": {**URL, "headers": {"X-Key": "new"}}})
    assert reconnect_option_names(state, changed) == ["mcp_servers"]
    _, registry = await _chat({"down": URL})
    assert _mcp_tools(registry) == ["mcp__down__back"] and registry.unavailable_note() == ""


LONG = "s" * 60
SHARED_NAMES = [  # (server that is down, its tool, server that is up, its tool): one name for both
    ("team.east", "lookup", "team_east", "lookup"),
    ("team_east", "lookup", "team~east", "lookup"),
    ("team", "east__lookup", "team__east", "lookup"),
    ("team__east", "lookup", "team", "east__lookup"),
    ("team_", "lookup", "team", "_lookup"),
    (LONG + "1", "lookup", LONG + "2", "lookup"),
]


@pytest.mark.parametrize("down, its_tool, up, tool", SHARED_NAMES)
async def test_a_server_another_could_stand_in_for_is_never_skipped(
    servers, clock, down, its_tool, up, tool,
):
    answers, asked = servers
    answers.update({down: REFUSED, up: [tool]})
    for _ in range(2):
        _, registry = await _chat({down: URL, up: {"command": "up"}})
    assert asked.count(down) == 2
    assert _mcp_tools(registry) == [api_tool_name(down, its_tool, lambda name: False)]
    # Beside a server that cannot take its names it is skipped, once such a
    # chat has asked it: the chats above recorded nothing.
    answers["other"] = ["x"]
    for _ in range(2):
        await _chat({down: URL, "other": {"command": "other"}})
    assert asked.count(down) == 3


async def test_an_antigravity_chat_never_skips_a_server(servers, clock):
    """Its agent would connect the server itself, past the app's deny list."""
    answers, asked = servers
    answers["down"] = REFUSED
    await _chat({"down": URL})
    adapter, registry = await _chat({"down": URL}, native=False)
    assert asked == ["down", "down"] and not adapter._host_mcp_servers
    assert registry.unavailable_note() == ""


@pytest.mark.parametrize("override", [{}, {"connect_timeout": 0.7, "call_timeout": 20}])
async def test_a_slow_list_keeps_a_name_another_server_would_take(
    http_server, clock, monkeypatch, override,
):
    """The names an allow list or a saved grant holds stay bound to one server."""
    monkeypatch.setattr(ha, "MCP_ADDRESS_LIMIT_S", 0.7)
    slow, _ = await http_server(pages=2, of=2, names=["other", "lookup"], delay=1.5)
    fast, _ = await http_server(names=["lookup"])
    configs = {"team.east": {**slow, **override}, "team_east": fast}
    before = await _one_after_another(configs)
    adapter, registry = await _chat(configs, tool_allowlist=["mcp__team_east__lookup"])
    assert _bound(registry) == _bound(before)
    assert ("mcp__team_east__lookup", "team.east", "lookup") in _bound(registry)
    await adapter.disconnect_transport()
    await before._manager.aclose()


async def test_every_name_means_the_same_server_as_one_after_another(monkeypatch):
    rng = random.Random(11)
    names = ["team", "team.east", "team_east", "team~east", "team__east", "team_", "a", "b", "z",
             LONG + "1", LONG + "2"]
    tools = ["lookup", "east__lookup", "_lookup", "x.y", "x_y", "t" * 70]
    answers, limits = {}, []

    async def open_mcp(self, name, config, within=None):
        limits.append(within)
        await asyncio.sleep(rng.random() / 500)
        if answers[name] is None:
            raise RuntimeError("down")
        return [ToolDescriptor(n, n, {"type": "object"}) for n in answers[name]]

    monkeypatch.setattr(ToolRegistry, "open_mcp", open_mcp)
    unique_sets = 0
    for _ in range(80):
        chosen = rng.sample(names, rng.randint(2, 4))
        configs = {name: {"command": name} for name in chosen}
        answers = {name: rng.sample(tools, rng.randint(1, len(tools))) for name in chosen}
        unique = not any(servers_may_share_names(a, b) for a in chosen for b in chosen if a != b)
        unique_sets += unique
        everything = _bound(await _one_after_another(configs))
        limits.clear()
        assert _bound((await _chat(configs))[1]) == everything
        assert limits == [ha.MCP_COMMAND_LIMIT_S if unique else None] * len(chosen)
        # One is down: the same as before, and where names are unique, the
        # other servers' names do not change at all.
        gone = rng.choice(chosen)
        answers[gone] = None
        rest = _bound((await _chat(configs))[1])
        assert rest == _bound(await _one_after_another(configs))
        if unique:
            assert rest == [entry for entry in everything if entry[1] != gone]
    assert 20 < unique_sets < 60


RESTRICTIONS = [
    ({}, True),
    ({"tool_allowlist": ["Read", "mcp__team_service__x"]}, True),
    ({"tool_allowlist": ["mcp__team_service__*"]}, True),
    ({"disallowed_tools": ["Bash", "mcp__other__*"]}, True),
    ({"tool_allowlist": ["mcp__team_service__*", "mcp__team_service__x"],
      "disallowed_tools": ["mcp__team_service__y"]}, True),
    ({"tool_allowlist": ["Read"]}, False),
    ({"disallowed_tools": ["mcp__team_service__*"]}, False),
    ({"disallowed_tools": ["mcp__team*"]}, False),
    ({"tool_allowlist": ["mcp__team_service__x"], "disallowed_tools": ["mcp__team_service__x"]}, False),
    # The rest of the server may not exist, so nothing usable can be named.
    ({"disallowed_tools": ["mcp__team_service__x"]}, False),
    ({"tool_allowlist": ["mcp__team.service__*"]}, False),
]


@pytest.mark.parametrize("restrictions, named", RESTRICTIONS)
async def test_the_missing_server_is_named_only_to_a_session_that_may_use_it(
    servers, clock, restrictions, named,
):
    answers, _ = servers
    answers["team.service"] = REFUSED
    adapter, registry = await _chat({"team.service": URL}, **restrictions)
    note = registry.unavailable_note(ha._tool_predicate(SessionOptions(model="m", **restrictions)))
    assert note == ("" if not named else (
        "\nThese MCP servers are not connected, so their tools are missing: "
        "team.service: it refused the connection or could not be reached."))
    await adapter.disconnect_transport()


@pytest.mark.parametrize("down, up, allowed, named", [
    # The grant is a tool of the server that is up, or one of "team" called east__lookup.
    ("team", "team__east", ["ToolSearch", "mcp__team__east__lookup"], False),
    ("team__east", "team", ["mcp__team__east__lookup"], False),
    ("team__east", "team", ["mcp__team__*"], False),
    ("team", "team_", ["mcp__team___lookup"], False),
    ("a.b", "a_b", ["mcp__a_b__lookup"], False),
    ("a.b", "a_b", ["mcp__a_b__*"], False),
    ("team", "team__east", ["mcp__team__lookup", "mcp__team__east__lookup"], True),
    ("team", "team__east", ["mcp__team__*"], True),
    ("team__east", "team", None, True),
])
async def test_a_grant_that_could_be_another_servers_names_nobody(
    servers, clock, down, up, allowed, named,
):
    answers, _ = servers
    answers.update({down: REFUSED, up: ["lookup"]})
    restrictions = {} if allowed is None else {"tool_allowlist": allowed}
    adapter, registry = await _chat({down: URL, up: {"command": "up"}}, **restrictions)
    permitted = ha._tool_predicate(SessionOptions(model="m", **restrictions))
    assert (f"{down}: it refused" in registry.unavailable_note(permitted)) is named
    if not named:
        assert registry.unavailable_note() == ""
    await adapter.disconnect_transport()


# ── against a real HTTP server ──


@pytest.fixture
def short_limit(monkeypatch):
    monkeypatch.setattr(ha, "MCP_ADDRESS_LIMIT_S", 2.0)


@pytest.fixture
async def http_server():
    """``serve(...)`` starts a small MCP server; returns its config and an event
    set by each tools/list (or by the handshake it leaves unanswered). ``pages``:
    how many pages of the list it answers, or -1 to stay silent from the
    handshake on. ``delay``: seconds before each page after the first."""
    started = []

    async def serve(status=200, pages=1, of=1, names="xyz", delay=0):
        async def handle(reader, writer):
            try:
                while head := await reader.readuntil(b"\r\n\r\n"):
                    size = next((int(line.split(b":")[1]) for line in head.lower().split(b"\r\n")
                                 if line.startswith(b"content-length")), 0)
                    ask = json.loads(await reader.readexactly(size)) if size else {}
                    code, reply = status, None
                    if status == 200 and not head.startswith(b"POST"):
                        code = 405
                    elif status == 200 and "id" not in ask:
                        code = 202
                    elif pages < 0:
                        seen.set()
                        await reader.read()
                        return
                    elif status == 200:
                        if ask["method"] == "tools/list":
                            seen.set()
                            page = int((ask.get("params") or {}).get("cursor") or 0)
                            if page >= pages:
                                await reader.read()
                                return
                            await asyncio.sleep(delay if page else 0)
                            result = {"tools": [{"name": names[page], "inputSchema": {"type": "object"}}]}
                            if page + 1 < of:
                                result["nextCursor"] = str(page + 1)
                        else:
                            result = {"protocolVersion": "2025-06-18", "capabilities": {"tools": {}},
                                      "serverInfo": {"name": "t", "version": "1"}}
                        reply = {"jsonrpc": "2.0", "id": ask["id"], "result": result}
                    body = json.dumps(reply).encode() if reply else b""
                    writer.write(b"HTTP/1.1 %d X\r\ncontent-type: application/json\r\n"
                                 b"content-length: %d\r\n\r\n" % (code, len(body)) + body)
                    await writer.drain()
            except (asyncio.IncompleteReadError, ConnectionError):
                pass
            finally:
                writer.close()

        seen = asyncio.Event()
        server = await asyncio.start_server(handle, "127.0.0.1", 0)
        started.append(server)
        port = server.sockets[0].getsockname()[1]
        return {"type": "http", "url": f"http://127.0.0.1:{port}/mcp?token={TOKEN}"}, seen

    yield serve
    for server in started:
        server.close()


async def test_a_refused_sign_in_is_reported_without_the_url(http_server, clock, caplog):
    caplog.set_level("INFO")
    caplog.set_level("WARNING", logger="httpx")  # as app.main sets them
    config, _ = await http_server(status=401)
    adapter, registry = await _chat({"s": config})
    why = "s: it wants a sign-in or refused the one it has (HTTP 401)"
    assert f"MCP server {why.replace(': ', ' not connected: ', 1)}" in caplog.text
    assert why in registry.unavailable_note()
    assert TOKEN not in caplog.text + registry.unavailable_note()
    await adapter.disconnect_transport()


async def test_a_server_that_never_lists_its_tools_times_out_and_is_skipped(
    http_server, clock, short_limit,
):
    silent, asked = await http_server(pages=0)
    healthy, _ = await http_server()
    async with asyncio.timeout(10):
        adapter, registry = await _chat({"silent": silent, "healthy": healthy})
    assert asked.is_set()
    assert _mcp_tools(registry) == ["mcp__healthy__x"]
    assert registry._manager.client("silent") is None  # not left half open
    assert not [t for t in asyncio.all_tasks() if t.get_name() == "mcp-silent"]
    await adapter.disconnect_transport()

    asked.clear()
    adapter, registry = await _chat({"silent": silent, "healthy": healthy})
    assert not asked.is_set()
    assert "silent: it did not answer in time" in registry.unavailable_note()
    await adapter.disconnect_transport()


async def test_a_list_that_stalls_part_way_delays_one_chat_only(http_server, clock, short_limit):
    stalled, asked = await http_server(pages=1, of=2)
    whole, _ = await http_server(pages=2, of=2)
    configs = {"stalled": stalled, "whole": whole}
    async with asyncio.timeout(10):
        adapter, registry = await _chat(configs)
    # The chat that waited keeps what arrived, and is told of no missing server.
    assert _mcp_tools(registry) == ["mcp__stalled__x", "mcp__whole__x", "mcp__whole__y"]
    assert registry.unavailable_note() == ""
    await adapter.disconnect_transport()

    asked.clear()
    adapter, registry = await _chat(configs)
    assert not asked.is_set() and _mcp_tools(registry) == ["mcp__whole__x", "mcp__whole__y"]
    assert "stalled: it did not answer in time" in registry.unavailable_note()
    await adapter.disconnect_transport()


async def test_a_server_silent_past_its_own_call_timeout_is_skipped(http_server, clock):
    silent, asked = await http_server(pages=-1)
    silent["call_timeout"] = 0.3  # the SDK gives up first, with an error of its own
    for tried in (True, False):
        asked.clear()
        adapter, _ = await _chat({"silent": silent})
        assert asked.is_set() is tried
        await adapter.disconnect_transport()


def test_servers_connected_together_are_given_up_inside_the_chat_connect_limit():
    for config, limit in (
        ({"command": "x"}, 30), ({"transport": "http", "url": "u"}, 20),
        ({"command": "x", "connect_timeout": 5}, 5), ({"command": "x", "connect_timeout": "300"}, 40),
    ):
        assert ha._mcp_limit(config) == limit


@pytest.mark.parametrize("exc, said", [
    (httpx.HTTPStatusError(TOKEN, request=None, response=httpx.Response(503)),
     "it answered with an error (HTTP 503)"),
    (ExceptionGroup(TOKEN, [RuntimeError(TOKEN), ExceptionGroup(TOKEN, [REFUSED])]), reach.REFUSED),
    (ExceptionGroup(TOKEN, [FileNotFoundError(TOKEN)]), "it failed to connect (FileNotFoundError)"),
])
def test_a_failure_is_told_in_fixed_words(exc, said):
    assert reach.failure_reason(exc) == said


async def test_closing_a_chat_while_servers_connect_leaves_no_process(tmp_path):
    def running():
        return [p for p in psutil.Process().children(recursive=True) if p.status() != psutil.STATUS_ZOMBIE]

    before = {p.pid for p in running()}
    silent = {"command": sys.executable, "args": [str(FIXTURES / "fake_mcp_server.py")],
              "env": {"FLUID_FAKE_HANG_HANDSHAKE": "1"}}
    answering = {"command": sys.executable, "args": [str(FIXTURES / "fake_mcp_server.py")]}
    adapter = ha.HarnessAdapter()

    async def connect(options):
        await adapter._build_registry(options, native=True)

    adapter._connect = connect
    task = asyncio.create_task(adapter.connect(SessionOptions(
        model="gpt-4o", cwd=str(tmp_path), mcp_servers={"a": silent, "b": answering, "c": silent})))
    async with asyncio.timeout(20):
        while len({p.pid for p in running()} - before) < 3:
            assert not task.done()
            await asyncio.sleep(0.05)
        await asyncio.sleep(0.5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert {p.pid for p in running()} <= before


# ── the memory itself ──


def test_the_wait_grows_to_two_minutes_and_starts_over_after_a_success():
    clock = Clock()
    memory = reach.UnreachableServers(clock)
    waits = []
    for _ in range(5):
        memory.failed("k", reach.REFUSED, clock.now)
        waits.append(memory.skip("k").until - clock.now)
        clock.now = memory.skip("k").until
        assert memory.skip("k") is None
    assert waits == [60, 120, 120, 120, 120]
    memory.reached("k")
    clock.now += 1
    memory.failed("k", reach.REFUSED, clock.now)
    assert memory.skip("k").until - clock.now == 60


def test_failures_side_by_side_count_once():
    clock = Clock()
    memory = reach.UnreachableServers(clock)
    started = clock.now
    clock.now += 2
    memory.failed("k", reach.REFUSED, started)
    memory.failed("k", reach.REFUSED, started)
    assert memory.skip("k").failures == 1


@pytest.mark.parametrize("reset", [lambda m: m.reached("k"), lambda m: m.forget_all()])
def test_an_attempt_older_than_a_success_or_a_reset_says_nothing(reset):
    clock = Clock()
    memory = reach.UnreachableServers(clock)
    started = clock.now
    clock.now += 10
    reset(memory)
    clock.now += 20
    memory.failed("k", reach.NO_ANSWER, started)
    assert memory.skip("k") is None


def test_old_entries_are_dropped():
    clock = Clock()
    memory = reach.UnreachableServers(clock)
    memory.failed("down", reach.REFUSED, clock.now)
    memory.reached("up")
    clock.now += reach.FIRST_SKIP_S + reach.FORGET_AFTER_S + 1
    memory.reached("other")
    assert not memory._skips and list(memory._reached) == ["other"]


def test_only_servers_at_an_address_have_a_key():
    assert KEY and "127.0.0.1" not in KEY
    assert reach.server_key({"command": "x"}) is None


async def test_saving_a_server_or_refreshing_the_tools_forgets(tmp_path, monkeypatch):
    from app.core import tool_catalog
    from app.core.mcp_service import McpService

    memory = reach.unreachable_servers

    def fail():
        memory.failed("k", reach.REFUSED, memory.clock() + 1)
        assert memory.skip("k")

    fail()
    assert McpService(tmp_path)._write_json_file(tmp_path / "servers.json", {})
    assert memory.skip("k") is None

    monkeypatch.setattr(tool_catalog, "_configured_mcp_servers", lambda errors: (None, {}))
    fail()
    await tool_catalog.build_tool_surface()
    assert memory.skip("k")
    await tool_catalog.build_tool_surface(refresh=True)
    assert memory.skip("k") is None
