"""Live uses the real coordinator, command validation, stop registry and router here."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import computer_use
from app.api import desktop_live as api
from app.api.auth import require_admin
from app.core import live_desktop as live
from app.mcp.computer_use import abort, activity
from app.network import control, engine, membership

URL = "/api/v1/computer-use/live"
WINDOW = SimpleNamespace(app="Editor")
CLICK = {"message": "Use this control.", "action": "click", "box": [10, 10, 50, 50]}


class Bar:
    def __init__(self, emit):
        self.emit = emit
        self.states = asyncio.Queue()
        self.closed = False

    def start(self):
        pass

    def render(self, state):
        self.states.put_nowait(state)

    def close(self):
        self.closed = True

    async def wait(self, phase):
        async with asyncio.timeout(2):
            while True:
                state = await self.states.get()
                if state["phase"] == phase:
                    return state


class Desktop:
    def __init__(self, sid, target):
        self.sid = sid
        self.actions = []
        self.version = 0
        self.observations = 0

    async def open(self):
        activity.record(1, session_id=self.sid)

    async def close(self):
        activity.finish(self.sid)

    def focused(self):
        return True

    async def inspect(self):
        self.observations += 1
        controls = [{"element": 1, "name": "Square root"}]
        return SimpleNamespace(elements=controls, version=self.version, rect=lambda _: (20, 40, 10, 10))

    async def encode(self, frame):
        return b"window"

    async def changed(self, frame, plan=None):
        return frame.version != self.version

    async def execute(self, plan, frame):
        self.actions.append(plan)
        self.version += 1


@pytest.fixture
async def session(monkeypatch):
    monkeypatch.setattr(live, "_bar", Bar)
    monkeypatch.setattr(live, "_desktop", Desktop)
    monkeypatch.setattr(live, "_enabled", AsyncMock(return_value=True))
    monkeypatch.setattr(live.safety, "ensure_started", lambda: True)
    monkeypatch.setattr(live.safety, "escape_available", lambda: True)
    monkeypatch.setattr(live, "_decide", AsyncMock(return_value=CLICK))
    current = live.Live("", "test")
    await current.start()
    try:
        current.bar.emit("pick", {"revision": current.revision, "window": WINDOW})
        await current.bar.wait("ready")
        yield current
    finally:
        await current.stop(close=True)


def ask(session, text="Show me", mode="guide"):
    return api.Command(action="ask", prompt=text, mode=mode, session=session.session, revision=session.revision)


@pytest.mark.asyncio
async def test_guide_never_sends_input_even_if_provider_requests_it(session):
    await session.command(ask(session))
    await session.job
    assert session.phase == "paused" and not session.desktop.actions
    live._decide.return_value = {**CLICK, "action": "arrow"}
    await session.command(ask(session))
    state = await session.bar.wait("answer")
    assert state["mark"]["rect"] == [20, 40, 10, 10]
    assert state["latency_ms"] is not None
    session.desktop.version += 1
    await session.job
    assert not session.mark and not session.desktop.actions
    assert live._decide.await_count == 2  # changed frames don't cost another inference


@pytest.mark.asyncio
async def test_exact_one_time_local_approval_and_new_observation(session):
    live._decide.side_effect = [CLICK, {"message": "Done", "action": "answer"}]
    await session.command(ask(session, mode="assist"))
    state = await session.bar.wait("approval")
    assert state["approval"] == "Click at (25, 45)"
    assert "approval" not in session.snapshot() and "mark" not in session.snapshot()
    await session._native("approve", {"revision": state["revision"] - 1})
    assert session.phase == "approval" and not session.desktop.actions
    session.bar.emit("approve", {"revision": state["revision"]})
    session.bar.emit("approve", {"revision": state["revision"]})
    await asyncio.wait_for(session.job, 2)
    assert len(session.desktop.actions) == 1
    assert session.message == "Done" and session.desktop.observations == 2
    assert "executed" in live._decide.await_args.kwargs["history"][-1]


@pytest.mark.asyncio
async def test_approval_is_invalid_after_change_or_steering(session):
    request = ask(session, mode="assist")
    await session.command(request)
    state = await session.bar.wait("approval")
    with pytest.raises(ValueError):
        await session.command(request)
    session.desktop.version += 1
    await session._native("approve", state)
    await session.job
    assert not session.desktop.actions and session.phase == "paused"
    await session.command(ask(session, mode="assist"))
    state = await session.bar.wait("approval")
    await session._native("editing", {})
    await session._native("approve", state)
    assert not session.desktop.actions and session.phase == "ready"


@pytest.mark.asyncio
async def test_stop_discards_late_model_result_and_releases_window(session):
    started = asyncio.Event()

    async def delayed(**kwargs):
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            return CLICK

    live._decide.side_effect = delayed
    await session.command(ask(session, mode="assist"))
    await asyncio.wait_for(started.wait(), 1)
    desktop = session.desktop
    abort.stop_active("escape")
    await session.bar.wait("pick")
    assert not session.target and not session.history and not session.mark and not session.prompt
    assert not desktop.actions and desktop.sid not in activity.active_sessions()


@pytest.mark.asyncio
async def test_correction_uses_new_goal_and_rejects_late_result(session):
    started = asyncio.Event()

    async def decide(prompt, **kwargs):
        if prompt == "old":
            started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                return CLICK
        return {"message": prompt, "action": "answer"}

    live._decide.side_effect = decide
    await session.command(ask(session, "old", "assist"))
    await asyncio.wait_for(started.wait(), 1)
    await session.command(ask(session, "correction"))
    await session.job
    assert session.message == "correction" and not session.desktop.actions


@pytest.mark.parametrize("data", [
    {"action": "delete"}, {"value": "a\nb", "action": "set_value", "element": 1},
    {"box": [-1, 0, 5, 8]}, {"box": [0, 0, 40, 1001]}, {"element": 7},
    {"element": True}, {"action": "scroll", "delta": 0}, {"unknown": "ignored?"},
])
def test_strict_plan(data):
    frame = SimpleNamespace(elements=[{"set_value": True}])
    with pytest.raises(ValueError):
        live.Decision.model_validate({**CLICK, **data}).checked("assist", frame)


@pytest.mark.asyncio
async def test_local_fast_path_neither_encodes_nor_uploads_and_keeps_approval(session):
    session.desktop.encode = AsyncMock(side_effect=AssertionError("encoded local request"))
    await session.command(ask(session, "Where is the Square root button?"))
    state = await session.bar.wait("answer")
    assert state["mark"]["kind"] == "highlight"
    session.model = live.LOCAL
    await session.command(ask(session, "Click Square root", "assist"))
    approval = await session.bar.wait("approval")
    assert not session.desktop.actions
    await session._native("approve", approval)
    await session.job
    assert len(session.desktop.actions) == 1
    assert not session.history and not session.prompt
    await session.command(ask(session, "Explain these numbers"))
    await session.job
    assert session.phase == "paused"
    live._decide.assert_not_called()
    session.desktop.encode.assert_not_called()


@pytest.mark.asyncio
async def test_companion_waits_for_window_without_observing_or_stealing_focus(session):
    session.desktop.focused = lambda: False
    await session.command(ask(session))
    assert "Return" in session.message
    await asyncio.sleep(0)
    assert not session.desktop.observations
    session.desktop.focused = lambda: True
    live._decide.return_value = {"message": "Ready", "action": "answer"}
    await asyncio.wait_for(session.job, 1)
    assert session.message == "Ready"


def test_exact_control_never_guesses_or_promotes_guide():
    item = {"name": "Seven", "element": 1}
    assert live.exact_control("click Seven", "guide", [item]).action == "highlight"
    assert live.exact_control("click Seven and Eight", "assist", [item]) is None
    with pytest.raises(ValueError, match="Several"):
        live.exact_control("click Seven", "assist", [item, item])


@pytest.mark.asyncio
async def test_cancel_during_approval_check_releases_the_window(session):
    started = asyncio.Event()

    async def blocking_check():
        started.set()
        await asyncio.Event().wait()

    await session.command(ask(session, mode="assist"))
    approval = await session.bar.wait("approval")
    live._enabled.side_effect = blocking_check
    desktop = session.desktop
    await session._native("approve", approval)
    await asyncio.wait_for(started.wait(), 1)
    await session._native("editing", {})
    assert session.phase == "pick" and not desktop.actions
    assert session.desktop is None and desktop.sid not in activity.active_sessions()


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [400, 409, 404, 500])
async def test_companion_shows_only_known_peer_refusals(monkeypatch, status):
    from fastapi import HTTPException

    from app.network import transport

    detail = "Live changed. Check the current window and try again."
    if status == 404:
        detail = transport.UNKNOWN_CONTROL_ACTION
    monkeypatch.setattr(api.preview_access, "grant", lambda _: None)
    monkeypatch.setattr(api, "_active_worker", lambda _: True)
    failed = control._refusal(transport._peer_error(status, detail))
    monkeypatch.setattr(control, "call", AsyncMock(side_effect=failed))
    with pytest.raises(HTTPException) as err:
        await api._dispatch(None, "remote", api.Command(action="open"))
    assert (detail in err.value.detail) == (status in (400, 409))
    assert control.call.await_args.kwargs["secure"] is True


def test_router_owner_preview_and_no_input_endpoint(monkeypatch):
    app = FastAPI()
    app.include_router(computer_use.router)
    with TestClient(app) as client:
        assert client.get(URL).status_code in (401, 403)
        assert client.post(URL, json={"action": "open"}).status_code in (401, 403)
        app.dependency_overrides[require_admin] = lambda: "owner"
        for action in ("approve", "pick", "click"):
            assert client.post(URL, json={"action": action}).status_code == 422
        monkeypatch.setattr(api.preview_access, "grant", lambda _: object())
        monkeypatch.setattr(live, "capability", AsyncMock(return_value=("", "Unavailable")))
        assert client.post(URL, json={"action": "open"}).status_code == 403
        assert client.get(URL).json()["available"] is False
        assert client.get(URL + "?device_id=remote").status_code == 403


@pytest.mark.asyncio
async def test_peer_gate_and_private_session(monkeypatch, session):
    monkeypatch.setattr(api, "_current", session)
    member = SimpleNamespace(kind=membership.KIND_WORKER, status=membership.STATUS_ACTIVE)
    monkeypatch.setattr(engine, "context", lambda: SimpleNamespace(member=lambda _: member, device_id="host"))

    async def peer(action="status"):
        return await control.handle("desktop-live", {"action": action}, from_device="remote")

    with pytest.raises(PermissionError):
        await peer()
    token = control.inbound_https.set(True)
    try:
        public = await peer()
        assert not public["active"] and not public["target"] and not public["session"]
        with pytest.raises(PermissionError):
            await peer("open")
        session.source = "remote"
        assert (await peer())["session"] == session.session
        with pytest.raises(ValueError):
            await peer("approve")
        member.kind = membership.KIND_CONSUMER
        with pytest.raises(PermissionError):
            await peer()
    finally:
        control.inbound_https.reset(token)
