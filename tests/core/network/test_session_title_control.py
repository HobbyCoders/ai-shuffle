"""Renaming a chat another worker runs: the name must outlive that worker's next update."""
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from app.api import sessions as api
from app.db import database
from app.db import network as store
from app.network import control, engine, session_title
from tests.core.network.harness import converge, join
from tests.core.network.test_control import _new_session
from tests.core.network.test_session_active_control import connect_owner


async def rename(session_id, title, status=None):
    return await api.update_session(
        Request({"type": "http", "headers": []}), session_id, title=title, session_status=status, token="admin")


def title_on(worker, session_id):
    with worker.active():
        return database.get_session(session_id)["title"]


@pytest.fixture
def pair(workers):
    a, b = workers("a"), workers("b")
    with a.active():
        engine.create_network("Home", device_name="A")
    join(a, b)
    _new_session(a, "chat", "Old name")
    converge([a, b])
    return a, b


async def test_rename_from_another_worker_survives_the_owners_next_update(pair, monkeypatch):
    a, b = pair
    served = connect_owner(monkeypatch, a)
    with b.active():
        store.touch_member(a.device_id, endpoints=[served.base_url])
        assert (await rename("chat", "New name"))["title"] == "New name"
    assert title_on(a, "chat") == title_on(b, "chat") == "New name"
    with a.active():
        # What every turn does: the owner's whole row is published again.
        database.update_session("chat", turn_increment=1)
        engine.scan_all()
    converge([a, b])
    assert title_on(a, "chat") == title_on(b, "chat") == "New name"


@pytest.mark.parametrize("failure, status, says", [
    (control.RunnerUnreachable("Couldn't reach A"), 503, "A, the worker that runs this session, can't be reached"),
    (control.MaybeApplied("A did not answer in time"), 503, "A did not confirm the new name. It may still have been saved"),
    (control.ControlRefused("This worker does not own the session"), 409, "does not own the session"),
])
async def test_failed_rename_keeps_the_old_name_and_says_why(pair, monkeypatch, failure, status, says):
    _, b = pair
    monkeypatch.setattr(control, "call", AsyncMock(side_effect=failure))
    with b.active():
        with pytest.raises(HTTPException) as error:
            await rename("chat", "New name", status="archived")
        assert database.get_session("chat")["is_active"]  # the refused request did not settle it either
    assert error.value.status_code == status
    assert says in error.value.detail
    assert title_on(b, "chat") == "Old name"


async def test_owner_without_the_action_is_named_as_needing_an_update(pair, monkeypatch):
    _, b = pair
    refusal = control.ControlRefused("Unknown control action")
    refusal.unknown_action = True
    monkeypatch.setattr(control, "call", AsyncMock(side_effect=refusal))
    with b.active():
        with pytest.raises(HTTPException) as error:
            await rename("chat", "New name")
    assert error.value.status_code == 409
    assert error.value.detail.startswith("A needs an AI Shuffle update")
    assert title_on(b, "chat") == "Old name"


async def test_a_chat_this_worker_runs_is_renamed_without_a_call(pair, monkeypatch):
    a, _ = pair
    call = AsyncMock()
    monkeypatch.setattr(control, "call", call)
    with a.active():
        await rename("chat", "New name")
    call.assert_not_called()
    assert title_on(a, "chat") == "New name"


async def test_a_copy_left_by_a_removed_worker_can_still_be_renamed(pair, monkeypatch):
    a, b = pair
    call = AsyncMock()
    monkeypatch.setattr(control, "call", call)
    with b.active():
        engine.revoke_device(a.device_id, reason="gone")
        await rename("chat", "New name")
    call.assert_not_called()
    assert title_on(b, "chat") == "New name"


async def test_only_the_owner_applies_a_forwarded_rename(pair):
    a, b = pair
    assert control.known_action(session_title.ACTION)
    with b.active():
        with pytest.raises(PermissionError, match="does not own"):
            await session_title.handle({"session_id": "chat", "title": "New name"}, a.device_id)
    with a.active():
        for body in ({"session_id": "chat"}, {"title": "New name"}, {"session_id": "chat", "title": 3}):
            with pytest.raises(ValueError):
                await session_title.handle(body, b.device_id)
    assert title_on(a, "chat") == title_on(b, "chat") == "Old name"
