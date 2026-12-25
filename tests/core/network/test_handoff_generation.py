"""A chat waits here for its fal.ai jobs: they never leave the worker that runs them."""
import time

import pytest

from app.core import session_handoff
from app.db import database, generation_jobs, wakeups
from app.network import handoff
from tests.core.network.test_handoff import pair  # noqa: F401
from tests.core.network.test_handoff_outcome import move, wire
from tests.core.network.test_handoff_receipts import SID, plain
from tests.core.test_checkout_transfer import repositories  # noqa: F401

RUNNING, UNSHOWN = "still running", "not been shown"
ENDED = {"status": "completed", "delivered": True, "told": True}


def job(**values):
    return {"id": "job", "instance_id": "one", "session_id": SID, "tool": "textTo3D", "kind": "3d", "endpoint": "meshy/v7.5/text-to-3d",
            "spec": {}, "result": {"success": True}, "created_at": 1.0, "finished_at": 2.0, **values}


@pytest.fixture
def chat(pair, monkeypatch):  # noqa: F811
    a, b, _, _ = pair
    plain(a, b)
    wire(monkeypatch, a, b)
    return a, b


def owner():
    return database.get_session(SID)["owner_device_id"]


@pytest.mark.asyncio
@pytest.mark.parametrize("values, refusal", [
    ({"status": "submitting"}, RUNNING),
    ({"status": "running", "told": True}, RUNNING),
    ({"status": "completed"}, UNSHOWN),  # its call was cut off
    (ENDED, UNSHOWN),  # detached: the chat knows of it, and a wake or a Stop note says to ask for the result
])
async def test_an_open_or_unshown_job_holds_the_chat_until_it_is_shown(chat, values, refusal):
    a, b = chat
    with a.active():
        generation_jobs.create(job(**values))
        with database.get_db() as conn, pytest.raises(ValueError, match=rf"\(job job\).*{refusal}"):
            handoff._idle(conn.cursor(), SID)  # at once, before anything is pushed or copied
    with pytest.raises(ValueError, match=refusal):
        await move(a, b)
    with a.active():
        assert owner() in (None, a.device_id)
        generation_jobs.update("job", status="completed")
        generation_jobs.show("job")
    await move(a, b)


@pytest.mark.asyncio
@pytest.mark.parametrize("values", [
    {**ENDED, "shown": True}, {"status": "failed"}, {"status": "gave_up"}, {"status": "unknown"},
    {"status": "running", "requested_by": "worker-c"},  # another worker's chat, on this worker's account
])
async def test_any_other_job_stays_behind_and_does_not_hold_the_chat(chat, values):
    a, b = chat
    with a.active():
        generation_jobs.create(job(**values))
    await move(a, b)
    with a.active():
        assert generation_jobs.get("job")["status"] == values["status"]
    with b.active():
        assert generation_jobs.for_session(SID) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("values, refusal", [({"status": "running"}, RUNNING), ({"status": "completed"}, UNSHOWN)])
@pytest.mark.parametrize("late", ["before the commit", "while it commits"])
async def test_a_job_that_starts_or_ends_during_the_move_keeps_the_chat_here(chat, monkeypatch, values, refusal, late):
    a, b = chat
    if late == "before the commit":
        real = handoff._commit

        def commit(*args):
            generation_jobs.create(job(**values))
            return real(*args)

        monkeypatch.setattr(handoff, "_commit", commit)
    else:
        def between(conn, sid):  # after the first check, with the chat's row locked
            conn.cursor().execute("INSERT INTO generation_jobs (id, instance_id, session_id, tool, kind, endpoint, status, created_at) "
                                  "VALUES ('job', 'one', %s, 't', '3d', 'm', %s, 1)", (sid, values["status"]))

        monkeypatch.setattr(handoff, "_forget_vault_captures", between)
    with pytest.raises(ValueError, match=refusal):
        await move(a, b)
    with a.active():
        assert owner() in (None, a.device_id)


def test_a_queued_move_waits_only_for_a_job_that_comes_by_itself(chat):
    """The person's messages are held while a move waits, so waiting for them to ask would never end."""
    a, _ = chat
    waits = ["A media generation"]
    with a.active():
        generation_jobs.create(job(status="running"))
        assert session_handoff.busy_state(SID)["tasks"] == waits
        generation_jobs.update("job", status="completed")
        assert session_handoff.busy_state(SID)["tasks"] == waits, "about to be told"
        generation_jobs.update("job", delivered=True)
        wakeups.create_wakeup(id="wake", session_id=SID, prompt="show it", fire_at=time.time(), source=wakeups.GENERATION_SOURCE + "job")
        assert session_handoff.busy_state(SID)["tasks"] == waits, "its wake is still to run"
        wakeups.claim_wakeup("wake")
        assert not session_handoff._busy(SID), "only a Stop note: the move runs, and is refused with the reason"
        generation_jobs.show("job")
        assert not session_handoff._busy(SID)
