"""Typing in a shell on another worker must not queue behind the network round trip."""
import asyncio
import base64
from types import SimpleNamespace

import httpx
import pytest

from app.api import terminals as api
from app.core import terminal_targets as targets, terminals as service
from app.network import control
from tests.core.test_terminal_targets import peers as peers, signed_target

pytestmark = pytest.mark.skipif(not service.supported(), reason="needs a PTY")


class Relay:
    """Records relay calls and holds chosen operations until they are released."""

    def __init__(self, monkeypatch, forward):
        self.calls, self.clients, self.held, self.fail = [], [], {}, set()
        self.forward = forward
        monkeypatch.setattr(control, "call", self.call)

    def hold(self, op):
        self.held[op] = asyncio.Event()

    def release(self, op):
        self.held.pop(op).set()

    def ops(self, op):
        return [body for body in self.calls if body.get("op") == op]

    def typed(self):
        return [base64.b64decode(body["data"]) for body in self.ops("write")]

    async def call(self, device, action, body, **kwargs):
        if action == "terminal":
            self.calls.append(body)
            if body["op"] != "probe":  # Discovery runs before there is a shell.
                self.clients.append(kwargs.get("client"))
            if body["op"] in self.held:
                await self.held[body["op"]].wait()
            if body["op"] in self.fail:
                raise ConnectionError("offline")
        return await self.forward(device, action, body, **kwargs)


@pytest.fixture
async def shell(peers, monkeypatch):
    relay = Relay(monkeypatch, control.call)
    source = service.TerminalRegistry()
    terminal = await targets.create(source, api.CreateTerminal(target=await signed_target()), "owner",
                                    SimpleNamespace(valid=True))
    yield SimpleNamespace(relay=relay, terminal=terminal, remote=peers[0].list()[0], source=source)
    for event in relay.held.values():
        event.set()
    await source.shutdown()
    await peers[0].shutdown()


async def until(condition):
    async with asyncio.timeout(5):
        while not condition():
            await asyncio.sleep(.01)


def errors(viewer):
    return [payload for kind, payload in viewer.drain() if kind == "state" and payload["type"] == "error"]


async def test_keys_typed_during_a_round_trip_travel_together_and_in_order(shell, monkeypatch):
    received = []

    async def write(data):
        received.append(data)

    monkeypatch.setattr(shell.remote, "write", write)
    shell.relay.hold("write")
    keys = [bytes([code]) for code in b"the quick brown fox jumps over the lazy dog\r"]
    async with asyncio.timeout(1):  # Typing never waits for the network.
        for key in keys:
            await shell.terminal.write(key)
            await asyncio.sleep(0)
    shell.relay.release("write")
    await until(lambda: b"".join(received) == b"".join(keys))
    assert len(shell.relay.ops("write")) == 2


async def test_failed_input_is_reported_and_what_waited_behind_it_is_dropped(shell):
    viewer, _ = shell.terminal.attach()
    shell.relay.hold("write")
    await shell.terminal.write(b"rm -rf build")
    await until(lambda: shell.relay.ops("write"))
    await shell.terminal.write(b"/old\r")
    shell.relay.fail.add("write")
    shell.relay.release("write")
    reported = []
    await until(lambda: reported.extend(errors(viewer)) or reported)
    assert [error["code"] for error in reported] == ["peer_unavailable"]
    # The tail of a command whose start was lost must never reach the shell.
    assert shell.relay.typed() == [b"rm -rf build"]
    shell.relay.fail.clear()
    await shell.terminal.write(b"printf 'BACK_%s' OK\r")
    await until(lambda: b"BACK_OK" in shell.terminal.scrollback.snapshot())


async def test_input_is_refused_once_too_much_waits(shell):
    shell.relay.hold("write")
    await shell.terminal.write(b"a")
    await until(lambda: shell.relay.ops("write"))
    await shell.terminal.write(b"x" * targets.INPUT_MAX_PENDING_BYTES)
    with pytest.raises(service.TerminalError) as refused:
        await shell.terminal.write(b"y")
    assert refused.value.code == "terminal_unresponsive"


async def test_paste_follows_input_typed_before_it(shell):
    shell.relay.hold("write")
    await shell.terminal.write(b"echo ")
    paste = asyncio.create_task(shell.source.paste(shell.terminal.id, "pasted"))
    await until(lambda: shell.relay.ops("write"))
    await asyncio.sleep(.05)
    assert not shell.relay.ops("paste")
    shell.relay.release("write")
    assert await asyncio.wait_for(paste, 10) in {"bracketed", "plain"}
    sent = [body["op"] for body in shell.relay.calls if body["op"] in {"write", "paste"}]
    assert sent == ["write", "paste"]


async def test_resize_does_not_wait_for_the_output_poll(shell):
    shell.relay.hold("read")
    reads = len(shell.relay.ops("read"))
    await until(lambda: len(shell.relay.ops("read")) > reads)  # The reader is now stuck in a poll.
    shell.terminal.resize(91, 31)
    shell.terminal.resize(101, 33)
    await until(lambda: (shell.remote.cols, shell.remote.rows) == (101, 33))


async def test_one_connection_pool_serves_the_shell_and_closes_with_it(shell):
    await shell.terminal.write(b"true\r")
    await until(lambda: shell.relay.ops("write"))
    client = shell.relay.clients[0]
    assert isinstance(client, httpx.AsyncClient) and not client.is_closed
    await shell.source.close(shell.terminal.id, by="owner")
    assert all(used is client for used in shell.relay.clients)
    assert shell.relay.calls[-1]["op"] == "revoke" and client.is_closed


async def test_a_refused_open_closes_its_connection_pool(peers, monkeypatch, tmp_path):
    relay = Relay(monkeypatch, control.call)
    target = await signed_target(cwd=str(tmp_path / "missing"))
    with pytest.raises(service.TerminalError):
        await targets.create(service.TerminalRegistry(), api.CreateTerminal(target=target), "owner",
                             SimpleNamespace(valid=True))
    assert relay.clients and all(client.is_closed for client in relay.clients)


async def test_viewers_learn_when_a_remote_command_starts_and_ends(shell):
    viewer, _ = shell.terminal.attach()
    seen = []

    def busy():
        seen.extend(payload["terminal"]["busy"] for kind, payload in viewer.drain()
                    if kind == "state" and payload["type"] == "state")
        return seen

    shell.remote.refresh_busy = lambda: False  # The flag below is the only source.
    shell.remote.busy = True
    await until(lambda: True in busy())
    shell.remote.busy = False
    await until(lambda: busy()[-1] is False)
