"""A paid fal job is submitted once and never lost.

The real job store, resolver envelope, wake table and collector run; only the
Node process (which talks to fal) is a fake, one that counts submissions.
"""
import asyncio
import json
import threading
import time
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.core import generation_jobs as jobs
from app.core import wakeup_service
from app.core.generation_resolver import Candidate, RunContext, outcome
from app.db import database
from app.db import generation_jobs as store
from app.db import turns, wakeups
from app.services.generation_sources import Sources
from tests.shared_fixtures import clean_task_registry, end_generation_jobs  # noqa: F401

SID = "chat"
MODEL = "meshy/v7.5/image-to-3d"
PRICE = {"currency": "USD", "unit": "item", "amount": "1.2", "total": "1.2", "status": "estimated"}
PICK = Candidate("fal", "fal-ai", "local", MODEL, "3d", True, options={}, price=PRICE)
OWNER = RunContext(session_id=SID, unattended=False, owner=True)
LINK = "https://v3b.fal.media/files/x/model.glb"


class Fal:
    """fal as the Node worker reports it."""

    def __init__(self, folder):
        self.folder, self.submitted, self.status, self.answers = folder, [], {}, []
        self.on_submit, self.fast = None, False

    async def submit(self, tool, args, timeout, leaving=lambda: None, *, credential):
        leaving()
        if self.on_submit is not None:
            return self.on_submit
        request_id = f"req-{len(self.submitted) + 1}"
        self.submitted.append((tool, args))
        self.status[request_id] = "COMPLETED" if self.fast else "IN_PROGRESS"
        return {"submitted": {"endpoint": MODEL, "request_id": request_id, "target": {"prefix": "fal-i2-3d"}}}

    async def call(self, tool, args, timeout=300):
        assert args["credential"] == "fal-key"
        if tool == "falJobStatus":
            status = self.status[args["request_id"]]
            return status if isinstance(status, dict) else {"ok": True, "status": status}
        if self.answers:
            return self.answers.pop(0)
        path = self.folder / f"{args['request_id']}.glb"
        path.write_bytes(b"glTF")
        return {"ok": True, "output": {
            "success": True, "file_path": str(path), "filename": path.name, "mime_type": "model/gltf-binary", "model_url": LINK,
            "model_urls": {"glb": LINK}, "output_url": f"/api/files/by-path?path={path}", "source_urls": [LINK]}}

    async def shutdown(self):
        pass

    def finish(self, *request_ids):
        for request_id in request_ids or self.status:
            self.status[request_id] = "COMPLETED"


@pytest.fixture
async def fal(mock_db, tmp_path, monkeypatch):
    fake = Fal(tmp_path)
    for sid in (SID, "other"):
        database.create_session(sid, "default")
    monkeypatch.setattr(jobs, "_collector", lambda: fake)
    monkeypatch.setattr(jobs, "_credential", lambda user: "fal-key")
    monkeypatch.setattr(jobs, "_pause", lambda row, failures: 0.01)
    monkeypatch.setattr(jobs, "FETCH_SECONDS", 0.2)
    monkeypatch.setattr(wakeup_service, "_arm", lambda row, delay: None)  # the row is the wake; nothing fires here
    monkeypatch.setattr("app.core.artifact_store.ARTIFACTS_DIR", tmp_path / "artifacts")
    monkeypatch.setattr(jobs, "NETWORK_SECONDS", 0.0)
    monkeypatch.setattr(store, "on_undelivered", None)
    jobs._listen()
    yield fake
    await end_generation_jobs()


async def start(fal, *, wait=0.0, context=OWNER, raw=True, **job):
    return await jobs.run(fal, "imageTo3D", {"image_path": "in.png"}, credential="fal-key", candidate=PICK, prompt="a robot", context=context, raw=raw,
                          wait=wait, **job)


async def until(check):
    for _ in range(300):
        if found := check():
            return found
        await asyncio.sleep(0.01)
    raise AssertionError("it never happened")


def wakes(sid=SID):
    return [w for w in wakeups.get_pending_wakeups(jobs._instance()) if w["session_id"] == sid]


async def test_a_fast_job_answers_the_call_itself(fal):
    fal.fast = True
    output = await start(fal, wait=5)
    assert output["success"] and output["model_url"] == LINK and output["file_path"].endswith("req-1.glb")
    await asyncio.sleep(0.05)
    assert len(fal.submitted) == 1 and wakes() == [], "the call reported it, so the chat is not woken"


async def test_a_long_job_answers_submitted_then_comes_to_the_chat_once(fal):
    output = outcome(await start(fal, wait=0.05), price=PRICE, choice=PICK.choice())
    assert output["status"] == "submitted" and output["success"] is None
    job = output["job"]
    for fact in (MODEL, "req-1", "$1.2", job["job_id"], "getGeneration", "Do not submit it again"):
        assert fact in output["message"]
    assert wakes() == []
    fal.finish()
    wake = (await until(wakes))[0]
    assert job["job_id"] in wake["prompt"] and "getGeneration" in wake["prompt"]
    shown = await jobs.fetch(OWNER, job["job_id"])
    assert shown["status"] == "completed" and shown["collected"] is True and shown["result"]["model_url"] == LINK
    assert shown["choice"] == PICK.choice() and "source_urls" not in shown["result"]
    # The transcript keeps the first 2000 characters: the charge and the file come first.
    text = json.dumps(shown)
    assert text.index("collected") < text.index("choice") < text.index("output_url") < text.index("model_url")
    assert wakes() == [], "it was just shown, so the wake has nothing to add"
    assert (await jobs.fetch(OWNER, "req-1"))["result"] == shown["result"], "found by fal's request ID too"
    assert len(fal.submitted) == 1


async def test_a_cancelled_call_does_not_lose_its_job(fal):
    call = asyncio.create_task(start(fal, wait=30))
    await until(lambda: fal.submitted)
    call.cancel()
    with pytest.raises(asyncio.CancelledError):
        await call
    fal.finish()
    assert len(await until(wakes)) == 1 and store.for_session(SID)[0]["status"] == "completed"


async def test_a_call_cancelled_while_submitting_keeps_the_request_id(fal):
    gate, real = asyncio.Event(), fal.submit

    async def slow(*args, **kw):
        answer = await real(*args, **kw)  # the request has left; fal takes its time
        await gate.wait()
        return answer

    fal.submit = slow
    call = asyncio.create_task(start(fal, wait=30))
    await until(lambda: jobs._submitting)
    call.cancel()
    await asyncio.sleep(0.02)
    gate.set()
    row = await until(lambda: (r := store.for_session(SID)[0]) and r["status"] == "running" and r)
    assert row["request_id"] == "req-1"


async def test_two_jobs_that_end_together_each_reach_the_chat(fal):
    await start(fal)
    await start(fal)
    fal.finish()
    found = await until(lambda: len(wakes()) == 2 and wakes())
    assert len({w["source"] for w in found}) == 2


async def test_a_restart_follows_open_jobs_and_never_submits_again(fal):
    base = {"instance_id": jobs._instance(), "session_id": SID, "tool": "imageTo3D", "kind": "3d", "endpoint": MODEL,
            "spec": {"choice": PICK.choice(), "price": PRICE, "raw": True}, "created_at": time.time()}
    store.create({**base, "id": "open", "request_id": "req-9", "status": "running", "submitted_at": time.time()})
    store.create({**base, "id": "sending", "status": "submitting"})
    fal.status["req-9"] = "COMPLETED"
    await jobs.resume()
    prompts = " ".join(w["prompt"] for w in await until(lambda: len(wakes()) == 2 and wakes()))
    assert store.get("open")["status"] == "completed" and store.get("sending")["status"] == "unknown"
    assert "not known whether it is running or charged" in prompts and fal.submitted == []
    await jobs.resume()
    await asyncio.sleep(0.05)
    assert len(wakes()) == 2, "told once, however often the app restarts"


async def test_a_call_cut_off_before_it_answered_is_not_paid_for_twice(fal):
    """The app runs an interrupted turn again, and its agent asks again."""
    from app.core.generation_resolver import Resolver

    asking = AsyncMock(return_value=None)
    context = replace(OWNER, spend_prompt=asking)

    async def execute(candidate, prompt, context):
        return await jobs.run(fal, "imageTo3D", {}, credential="fal-key", candidate=candidate, prompt=prompt, context=context, wait=30)

    backend = SimpleNamespace(
        catalog=AsyncMock(return_value=[PICK]), prepare=AsyncMock(return_value=PICK), reserve=AsyncMock(return_value=True),
        execute=execute)

    def ask(prompt="a robot"):
        return Resolver(backend).generate("3d", {"prompt": prompt, "source": "fal", "model": MODEL}, context)

    first = asyncio.create_task(ask())
    await until(lambda: (row := store.for_session(SID)) and row[0]["status"] == "running")
    first.cancel()
    await asyncio.gather(first, return_exceptions=True)
    fal.finish()
    guest = RunContext(session_id=SID, unattended=False, api_user_id="user-2")
    assert await jobs.cut_off(PICK, "a robot", guest) is None, "another API user's job is not theirs to see"
    again = await ask()
    assert again["status"] == "completed" and "Nothing new was submitted" in again["message"] and not again["collected"]
    assert len(fal.submitted) == asking.await_count == backend.reserve.await_count == 1
    # Now the chat knows that job, so asking once more is a wish for another one.
    fal.fast = True
    assert (await ask())["status"] == "completed" and len(fal.submitted) == 2


async def test_a_cut_off_job_is_found_however_many_came_after_it(fal):
    row = await jobs._new_row("imageTo3D", PICK, "a robot", OWNER, raw=True)
    await jobs._submit(row, lambda: fal.submit("imageTo3D", {}, 1, credential="fal-key"))
    for n in range(60):
        await jobs._new_row("imageTo3D", PICK, f"another {n}", OWNER, raw=True)
    now = replace(PICK)
    now.priced_by = "another-account"  # the key was changed since: it is paid for all the same
    assert (await jobs.cut_off(now, "a robot", OWNER))["job"]["request_id"] == "req-1"


async def recorded_before(fal, prompt="a robot", pick=PICK):
    """An interrupted job whose row has no version, as every row had before."""
    row = await jobs._new_row("imageTo3D", pick, prompt, OWNER, raw=True)
    await jobs._submit(row, lambda: fal.submit("imageTo3D", {}, 1, credential="fal-key"))
    with database.get_db() as conn:
        conn.cursor().execute("UPDATE generation_jobs SET spec = %s WHERE id = %s", (
            json.dumps({key: value for key, value in row["spec"].items() if key != "version"}), row["id"]))
    return row["id"]


async def test_a_turn_that_dies_after_it_was_shown_an_old_job_is_shown_it_again(fal):
    turn = turns.enqueue_turn(SID, "user", prompt="make a robot")
    with database.get_db() as conn:
        conn.cursor().execute("UPDATE turns SET created_at = %s WHERE id = %s", ("2026-01-01T00:00:00+00:00", turn["id"]))
    job_id = await recorded_before(fal)
    store.update(job_id, created_at=1.0)  # bought by an older turn
    assert (await jobs.cut_off(PICK, "a robot", OWNER))["reason"] == "interrupted_job"
    await jobs.fetch(OWNER, job_id)
    assert await jobs.cut_off(PICK, "a robot", OWNER) is None
    _crash(turn)
    assert (await jobs.cut_off(PICK, "a robot", OWNER))["reason"] == "interrupted_job"


async def test_two_calls_at_once_are_both_held_back_for_the_two_jobs_they_may_be(fal):
    for _ in range(2):
        await recorded_before(fal)
    held = await asyncio.gather(*(jobs.cut_off(PICK, "a robot", OWNER) for _ in range(2)))
    assert [answer["reason"] for answer in held] == ["interrupted_job"] * 2 and len(fal.submitted) == 2


@pytest.mark.parametrize("then,now,exact", [
    (jobs.REQUEST_VERSION, jobs.REQUEST_VERSION, True), (None, None, False),
    (jobs.REQUEST_VERSION + 1, jobs.REQUEST_VERSION + 1, False),
    (jobs.REQUEST_VERSION, None, False), (None, jobs.REQUEST_VERSION, False),  # that worker was rolled back, or updated
])
async def test_a_request_another_worker_prepared_is_compared_only_if_both_record_it_alike(fal, monkeypatch, then, now, exact):
    from app.network import generation as peer

    monkeypatch.setattr(peer, "execute", AsyncMock(side_effect=lambda *a, job_id, leaving: leaving() or {"job": {"job_id": job_id, "request_id": "req-r"}}))
    monkeypatch.setattr(peer, "collect", AsyncMock(return_value={"state": "running", "request_id": "req-r"}))
    remote = replace(PICK, worker="worker-b")
    remote.request_version = then
    call = asyncio.create_task(jobs.run_remote(remote, "tree", OWNER))
    await until(lambda: (row := store.for_session(SID)) and row[0]["request_id"])
    call.cancel()
    await asyncio.gather(call, return_exceptions=True)
    # Another version may write the same request down another way.
    remote = replace(remote, options=remote.options if then == now else {**remote.options, "steps": 4})
    remote.request_version = now
    found = await jobs.cut_off(remote, "tree", OWNER)
    assert (found["status"] == "submitted" and "exact request" in found["message"]) if exact else found["reason"] == "interrupted_job"


async def test_a_free_lookup_does_not_let_the_same_request_buy_again(fal, monkeypatch):
    call = asyncio.create_task(start(fal, wait=30))
    await until(lambda: (row := store.for_session(SID)) and row[0]["status"] == "running")
    assert await jobs.cut_off(PICK, "a robot", OWNER) is None, "its own call still waits: this is a wish for another one"
    call.cancel()
    await asyncio.gather(call, return_exceptions=True)
    job_id = store.for_session(SID)[0]["id"]
    monkeypatch.setattr(jobs, "FETCH_SECONDS", 5)
    lookup = asyncio.create_task(jobs.fetch(OWNER, job_id))
    await until(lambda: job_id in jobs._waiting)
    again = asyncio.create_task(jobs.cut_off(PICK, "a robot", OWNER))
    await until(lambda: len(jobs._waiting.get(job_id, ())) == 2)
    fal.finish()
    assert (await lookup)["status"] == "completed" and (await again)["job"]["job_id"] == job_id


async def test_a_wake_about_an_unknown_job_does_not_let_the_rerun_turn_buy_it_again(fal):
    fal.on_submit = {"submit_unknown": True, "error": "timed out"}
    row = await jobs._new_row("imageTo3D", PICK, "a robot", OWNER, raw=True)  # its call is cut off while submitting
    await jobs._submit(row, lambda: fal.submit("imageTo3D", {}, 1, credential="fal-key"))
    await until(wakes)
    assert store.get(row["id"])["told"] is False, "the wake waits behind the turn that is run again"
    again = await jobs.cut_off(PICK, "a robot", OWNER)
    assert again["status"] == "failed" and "not known whether it is running or charged" in again["error"]
    assert await jobs.cut_off(PICK, "a robot", OWNER) is None, "now the chat knows"


@pytest.mark.parametrize("asked_by", ["call", "getGeneration"])
async def test_a_call_cancelled_while_it_marks_its_answer_leaves_the_end_to_the_wake(fal, monkeypatch, asked_by):
    marked, go, show = asyncio.Event(), threading.Event(), store.show
    loop = asyncio.get_running_loop()

    def slow(job_id):
        before = show(job_id)
        loop.call_soon_threadsafe(marked.set)
        go.wait(5)
        return before

    if asked_by == "call":
        fal.fast = True
        monkeypatch.setattr(store, "show", slow)
        call = asyncio.create_task(start(fal, wait=30))
    else:
        job_id = (await start(fal))["job"]["job_id"]
        store.update(job_id, told=False)
        monkeypatch.setattr(store, "show", slow)
        fal.finish()
        call = asyncio.create_task(jobs.fetch(OWNER, job_id))
    await marked.wait()
    call.cancel()
    await asyncio.sleep(0.02)
    go.set()
    with pytest.raises(asyncio.CancelledError):
        await call
    assert len(await until(wakes)) == 1
    row = store.for_session(SID)[0]
    assert row["status"] == "completed" and row["delivered"] and not row["told"], "delivered by the wake, answered by nobody"
    assert not row["shown"], "so the chat may not move away from it yet"


async def test_a_request_id_that_arrives_late_reopens_its_settled_row(fal):
    """Another start of the app settled the row while fal was still answering."""
    row = await jobs._new_row("imageTo3D", PICK, "a robot", OWNER, raw=True)

    async def submission():
        await jobs._settle(row["id"], "unknown", error="the app stopped while the job was being sent")
        await until(lambda: store.get(row["id"])["delivered"])
        store.update(row["id"], told=True)
        return await fal.submit("imageTo3D", {}, 1, credential="fal-key")

    await jobs._submit(row, submission)
    now = store.get(row["id"])
    assert (now["status"], now["request_id"], now["delivered"], now["told"]) == ("running", "req-1", False, False)
    assert now["finished_at"] is None and now["error"] is None
    fal.finish()
    await until(lambda: any("is done and saved" in w["prompt"] for w in wakes()))


async def test_stop_keeps_the_file_and_leaves_the_chat_alone(fal, monkeypatch):
    from app.db import session_events

    append, tries = session_events.append_events, []

    def locked_twice(*args, **kw):
        tries.append(args)
        if len(tries) < 3:
            raise ConnectionError("the session row is locked")
        return append(*args, **kw)

    monkeypatch.setattr(session_events, "append_events", locked_twice)
    output = await start(fal)
    with database.get_db() as conn:
        conn.cursor().execute("INSERT INTO session_stops (session_id, stop_seq, stopped_at) VALUES (%s, 1, NOW())", (SID,))
    fal.finish()
    row = await until(lambda: (r := store.get(output["job"]["job_id"]))["delivered"] and r)
    assert row["status"] == "completed" and wakes() == []
    notes = [e for e in session_events.get_events(SID, 0) if "stopped waiting for is done and saved" in json.dumps(e["payload"])]
    assert len(notes) == 1 and len(tries) == 3, "a note that failed to be written does not count as delivered"
    assert (await jobs.fetch(OWNER, row["id"]))["status"] == "completed"


def stop_notes(sid=SID):
    from app.db import session_events

    return [e["payload"]["data"]["message"] for e in session_events.get_events(sid, 0)
            if e["event_type"] == "system.note" and "stopped waiting for" in json.dumps(e["payload"])]


async def _wake_turn(monkeypatch, *, started):
    """The wake of the chat's ended job as a turn."""
    from app.core import turn_manager

    monkeypatch.setattr(turn_manager, "_kick", lambda sid: None)
    await wakeup_service._fire((await until(wakes))[0])
    turn = next(t for t in turns.get_queued_turns(SID) if t["source"] == "wakeup")
    return turns.start_turn(turn["id"], run_id=None) if started else turn


@pytest.mark.parametrize("when", ["pending", "queued", "running", "died while stopping", "stopped as it fired"])
async def test_a_stop_that_drops_the_wake_leaves_one_note(fal, monkeypatch, clean_task_registry, when):  # noqa: F811
    from app.core.query_session_lifecycle import enter_user_stop

    job_id = (await start(fal))["job"]["job_id"]
    fal.finish()
    wake = (await until(wakes))[0]
    if when in ("queued", "running", "died while stopping"):
        turn = await _wake_turn(monkeypatch, started=when != "queued")
    if when == "stopped as it fired":  # the Stop is recorded, its own delete has not run yet
        with database.get_db() as conn:
            turns._stop_receipt(conn.cursor(), SID)
        await wakeup_service._fire(wake)
    for _ in range(2):
        await enter_user_stop(SID)
        if when == "running":
            turns.settle_turn(turn["id"], "aborted", "interrupted")
        elif when == "died while stopping":
            with database.get_db() as conn:
                conn.cursor().execute("UPDATE turns SET state = 'interrupting' WHERE id = %s AND state = 'running'", (turn["id"],))
            turns.reap_expired()
        await until(stop_notes)
        await asyncio.sleep(0.05)
    with database.get_db() as conn:  # one Stop can drop both the wake's kept row and its turn, with the note in between
        store.wake_stopped(conn, wake["id"])
    await asyncio.sleep(0.05)
    assert stop_notes() == ["The 3D generation you stopped waiting for is done and saved. Ask for it to see it."]
    assert wakes() == [] and store.get(job_id)["delivered"]
    assert (await jobs.fetch(OWNER, job_id))["status"] == "completed"
    await enter_user_stop(SID)
    await asyncio.sleep(0.05)
    assert len(stop_notes()) == 1 and len(fal.submitted) == 1


async def test_a_dropped_wake_is_not_announced_if_it_showed_the_job_or_no_stop_dropped_it(fal, monkeypatch, clean_task_registry):  # noqa: F811
    from app.core.query_session_lifecycle import enter_user_stop

    fal.fast = True
    job_id = (await start(fal))["job"]["job_id"]
    turn = await _wake_turn(monkeypatch, started=True)
    turns.settle_turn(turn["id"], "aborted", "error")  # the provider failed: waking it again could go on for ever
    assert store.get(job_id)["delivered"]
    await start(fal, job_id="shown")
    turn = await _wake_turn(monkeypatch, started=True)
    await jobs.fetch(OWNER, "shown")
    await enter_user_stop(SID)
    turns.settle_turn(turn["id"], "aborted", "interrupted")
    wakeups.create_wakeup(id="plain", session_id="other", prompt="look again", fire_at=time.time())
    await enter_user_stop("other")
    await asyncio.sleep(0.05)
    assert stop_notes() == stop_notes("other") == [] and wakes() == wakes("other") == []


async def test_a_wake_turn_ended_by_a_time_limit_is_not_woken_again(fal, monkeypatch):
    """An automation's time limit interrupts like a Stop, but no person stopped anything."""
    fal.fast = True
    job_id = (await start(fal))["job"]["job_id"]
    turn = await _wake_turn(monkeypatch, started=True)
    assert turns.interrupt_turn(SID, "stop", turn_id=turn["id"], source="automation")["interrupt_mode"] == "stop"
    turns.settle_turn(turn["id"], "aborted", "interrupted")
    await asyncio.sleep(0.05)
    assert wakes() == [] and stop_notes() == [] and store.get(job_id)["delivered"]
    with database.get_db() as conn:
        assert store.holding(conn.cursor(), SID) == ("unshown", job_id)
    assert (await jobs.fetch(OWNER))["jobs"][0]["job_id"] == job_id


async def test_a_restart_writes_the_note_a_stop_still_owed(fal, monkeypatch, clean_task_registry):  # noqa: F811
    from app.core.query_session_lifecycle import enter_user_stop

    fal.fast = True
    await start(fal)
    await until(wakes)
    monkeypatch.setattr(store, "on_undelivered", None)  # the app dies right after the Stop's commit
    await enter_user_stop(SID)
    await asyncio.sleep(0.05)
    assert stop_notes() == [] and wakes() == []
    await jobs.resume()
    assert len(await until(stop_notes)) == 1


async def test_a_lookup_cancelled_as_its_wake_was_stopped_still_leaves_the_note(fal, monkeypatch, clean_task_registry):  # noqa: F811
    """The turn ends while the result counts as shown, and only then that is taken back."""
    from app.core.query_session_lifecycle import enter_user_stop

    fal.fast = True
    job_id = (await start(fal))["job"]["job_id"]
    turn = await _wake_turn(monkeypatch, started=True)
    marked, go, show, loop = asyncio.Event(), threading.Event(), store.show, asyncio.get_running_loop()

    def slow(ident):
        before = show(ident)
        loop.call_soon_threadsafe(marked.set)
        go.wait(5)
        return before

    monkeypatch.setattr(store, "show", slow)
    call = asyncio.create_task(jobs.fetch(OWNER, job_id))
    await marked.wait()
    await enter_user_stop(SID)
    call.cancel()
    await asyncio.sleep(0)
    turns.settle_turn(turn["id"], "aborted", "interrupted")
    go.set()
    assert len(await until(stop_notes)) == 1 and not store.get(job_id)["shown"]


async def test_a_stop_the_person_has_answered_no_longer_keeps_the_chat_quiet(fal):
    await start(fal)
    with database.get_db() as conn:  # a while ago: SQLite keeps whole seconds
        conn.cursor().execute("INSERT INTO session_stops (session_id, stop_seq, stopped_at) VALUES (%s, 1, %s)",
                              (SID, "2026-01-01T00:00:00+00:00"))
    assert store.stopped(SID, 0) and not store.stopped(SID, 1)
    turns.enqueue_turn(SID, "user", prompt="go on", payload={turns.PERSON_INPUT_KEY: True})
    fal.finish()
    assert len(await until(wakes)) == 1


async def test_a_message_from_the_person_does_not_drop_the_wake(fal):
    await start(fal)
    fal.finish()
    await until(wakes)
    wakeups.pop_session_wakeups(SID, exclude_source="held_peer_promotion")
    assert len(wakes()) == 1


async def test_only_fals_own_verdict_fails_a_job(fal):
    job_id = (await start(fal))["job"]["job_id"]
    for trouble in ({"ok": False, "http_status": 0, "error": "fetch failed"}, {"ok": False, "http_status": 503, "error": "busy"},
                    {"ok": False, "http_status": 401, "error": "bad key"}, {"ok": False, "http_status": 429, "error": "slow down"}):
        fal.status["req-1"] = trouble
        await until(lambda: store.get(job_id)["error"] == trouble["error"])
        assert store.get(job_id)["status"] == "running"
    fal.answers = [{"ok": False, "http_status": 422, "error": "The image has no object."}]
    fal.finish()
    row = await until(lambda: (r := store.get(job_id))["status"] == "failed" and r)
    assert row["error"] == "The image has no object."
    shown = await jobs.fetch(OWNER, job_id)
    assert shown["status"] == "failed" and "no object" in shown["error"]


async def test_a_result_without_a_known_file_is_not_called_a_failure(fal):
    fal.answers = [{"ok": True, "output": {"success": False, "error": "Model ran successfully but no output could be extracted.",
                                           "raw_keys": ["mystery", "seed"], "source_urls": [LINK]}}]
    job_id = (await start(fal))["job"]["job_id"]
    fal.finish()
    row = await until(lambda: (r := store.get(job_id))["status"] == "gave_up" and r)
    said = jobs.message(row)
    assert all(fact in said for fact in ("req-1", LINK, "mystery, seed", "fal.ai finished it", "Do not submit it again"))
    assert "failed" not in said and jobs.output_of(row)["status"] == "submitted"
    assert (await jobs.fetch(OWNER, job_id))["status"] == "completed", "a later version of the app may read it"


# What a run of runFalModel may bring besides one file, as saveFalResult answers it.
REPLIES = {
    "text": ("text", {"success": True, "data": {"output": "A red fox.\x00"}, "model_used": MODEL}),
    "data only": ("audio", {"success": True, "data": {"voice_id": "v1"}, "model_used": MODEL}),
    "no file saved": ("3d", {"success": False, "download_failed": True, "error": "download failed: 503", "provider_url": LINK, "output_url": LINK,
                             "outputs": [{"key": "model_glb", "provider_url": LINK, "note": "Not saved: 503"}], "source_urls": [LINK]}),
}


@pytest.mark.parametrize("raw", [True, False])
@pytest.mark.parametrize("case", ["text", "data only"])
async def test_a_reply_without_a_file_finishes_its_job_and_comes_to_the_chat(fal, case, raw):
    kind, reply = REPLIES[case]
    fal.answers = [{"ok": True, "output": reply}]
    pick = replace(PICK, kind=kind)
    first = await jobs.run(fal, "runFalModel", {}, credential="fal-key", candidate=pick, prompt="", context=OWNER, raw=raw, wait=0.0)
    job_id = first["job"]["job_id"]
    fal.finish()
    row = await until(lambda: (r := store.get(job_id))["delivered"] and r)
    assert row["status"] == "completed" and job_id in wakes()[0]["prompt"]
    shown = await jobs.fetch(OWNER, job_id)
    text = {"text": "A red fox.", "data only": "v1"}[case]
    assert shown["status"] == "completed" and text in json.dumps(shown["result"]["data"])
    assert len(fal.submitted) == 1 and await jobs.cut_off(pick, "", OWNER) is None, "shown, so asking again buys another"


async def test_a_run_whose_call_was_cut_off_is_found_without_a_prompt(fal):
    kind, reply = REPLIES["text"]
    fal.answers, pick = [{"ok": True, "output": reply}], replace(PICK, kind=kind)
    call = asyncio.create_task(jobs.run(fal, "runFalModel", {}, credential="fal-key", candidate=pick, prompt="", context=OWNER, wait=30))
    await until(lambda: (r := store.for_session(SID)) and r[0]["status"] == "running")
    call.cancel()
    await asyncio.gather(call, return_exceptions=True)
    fal.finish()
    await until(lambda: store.for_session(SID)[0]["status"] == "completed")
    # Its price is no part of the request: unknown now, the paid job is still found.
    found = await jobs.cut_off(replace(pick, price={"status": "unknown", "total": None}), "", OWNER)
    assert found["result"]["data"] == {"output": "A red fox."} and len(fal.submitted) == 1


@pytest.mark.parametrize("now", ["file gone", "price unknown", "refused by fal"])
async def test_a_paid_request_is_found_though_it_could_not_run_now(fal, monkeypatch, tmp_path, now):
    from app.core.generation_resolver import UNKNOWN_PRICE, Resolver
    from app.services.fal_schema import ModelSchema, ParamField, schema_service

    photo = tmp_path / "in.png"
    photo.write_bytes(b"png")
    monkeypatch.setattr(schema_service, "get_schema", AsyncMock(return_value=ModelSchema(
        MODEL, [ParamField("prompt", is_primary_text=True), ParamField("image_url", type="file", is_file=True)], "prompt")))
    source = Sources(SimpleNamespace(submit=fal.submit, cwd=str(tmp_path)), OWNER, local_only=True)
    for name, value in {"catalog": [replace(PICK, worker=source.local_worker())], "fal_key": "fal-key", "fal_price": PRICE, "reserve": True}.items():
        monkeypatch.setattr(source, name, AsyncMock(return_value=value))
    ask = AsyncMock(return_value=None)

    def generate():
        return Resolver(source).generate("3d", {"prompt": "a robot", "source": "fal", "model": MODEL, "options": {"image_url": "in.png"}},
                                         replace(OWNER, spend_prompt=ask))

    call = asyncio.create_task(generate())
    await until(lambda: (r := store.for_session(SID)) and r[0]["status"] == "running")
    call.cancel()
    await asyncio.gather(call, return_exceptions=True)
    fal.finish()
    await until(lambda: store.for_session(SID)[0]["status"] == "completed")
    if now == "file gone":
        photo.unlink()
    elif now == "price unknown":
        source.fal_price.return_value = dict(UNKNOWN_PRICE)
    else:
        source.fal_price.side_effect = ValueError("fal.ai refuses image_url.")
    again = await generate()
    assert again["status"] == "completed" and "Nothing new was submitted" in again["message"], again
    assert len(fal.submitted) == 1 and source.reserve.await_count == ask.await_count == 1
    if now == "file gone":  # shown now: the next one would be a new run, and says what is missing
        assert "Local file not found" in (await generate())["error"]


async def test_every_file_of_a_job_arrives_labelled(fal, tmp_path):
    outputs = []
    for key, name in (("model_glb", "a.glb"), ("texture", "b.png")):
        (tmp_path / name).write_bytes(name.encode())
        outputs.append({"key": key, "file_path": str(tmp_path / name), "filename": name, "provider_url": f"https://v3.fal.media/{name}"})
    unsaved = {"key": "preview", "provider_url": "https://v3.fal.media/c.png", "note": "Not saved: 503"}
    fal.answers = [{"ok": True, "output": {"success": True, **outputs[0], "outputs": [*outputs, unsaved], "data": {"seed": 7}}}]
    job_id = (await start(fal, raw=False))["job"]["job_id"]
    fal.finish()
    await until(lambda: store.get(job_id)["status"] == "completed")
    shown = (await jobs.fetch(OWNER, job_id))["result"]
    assert [item["key"] for item in shown["outputs"]] == ["model_glb", "texture", "preview"]
    assert [item["url"].startswith("/api/v1/artifacts/") for item in shown["outputs"]] == [True, True, False]
    assert shown["outputs"][2]["url"] == unsaved["provider_url"] and shown["outputs"][2]["note"] == unsaved["note"]
    assert shown["data"] == {"seed": 7} and shown["output_url"] == shown["outputs"][0]["url"]


async def test_a_file_that_never_could_be_saved_ends_as_fals_link(fal, monkeypatch):
    fal.answers = [{"ok": True, "output": dict(REPLIES["no file saved"][1])} for _ in range(500)]
    monkeypatch.setattr(jobs, "RESULT_GIVE_UP_SECONDS", 0.05)
    job_id = (await start(fal, raw=False))["job"]["job_id"]
    fal.finish()
    row = await until(lambda: (r := store.get(job_id))["status"] not in store.OPEN and r)
    assert row["status"] == "completed" and row["result"]["output_url"] == LINK and "error" not in row["result"]
    assert row["result"]["outputs"][0]["note"] == "Not saved: 503" and len(fal.submitted) == 1
    assert "and saved" not in (await until(wakes))[0]["prompt"]


@pytest.mark.parametrize("stopped", [False, True])
@pytest.mark.parametrize("lost,said", [(0, "is done and saved"), (1, "is done, but 1 of its 2 files could not be saved here"),
                                       (2, "is done, but could not be saved here")])
async def test_what_the_chat_is_told_of_a_finished_job_says_which_files_were_saved(fal, tmp_path, monkeypatch, lost, said, stopped):
    (tmp_path / "a.png").write_bytes(b"a")
    files = [{"provider_url": LINK, "note": "Not saved: 503"} if index >= 2 - lost else {"file_path": str(tmp_path / "a.png"), "filename": "a.png"}
             for index in range(2)]
    fal.answers = [{"ok": True, "output": {"success": not lost, "outputs": files, "source_urls": [LINK],
                                           **({"download_failed": True, "error": "503", "output_url": LINK} if lost else {})}} for _ in range(500)]
    monkeypatch.setattr(jobs, "RESULT_GIVE_UP_SECONDS", 0.05)
    await start(fal, raw=False)
    if stopped:
        from app.core.query_session_lifecycle import enter_user_stop

        await enter_user_stop(SID)
    fal.finish()
    text = (await until(stop_notes))[0] if stopped else (await until(wakes))[0]["prompt"]
    assert said in text and ("and saved" in text) is (not lost) and ("stop working after a while" in text) is bool(lost), text


@pytest.mark.parametrize("extra,said", [
    ([{"key": "last_frame", "url": "https://v3b.fal.media/files/x/last.png"}], "1 of its 2 files could not be saved here"),
    ([{"key": "video", "url": LINK}], None),  # the saved file itself, at fal's own link
])
async def test_an_extra_file_left_at_fal_is_counted_and_the_main_file_only_once(fal, tmp_path, extra, said):
    (tmp_path / "a.mp4").write_bytes(b"a")
    fal.answers = [{"ok": True, "output": {"success": True, "video_url": "/api/x", "file_path": str(tmp_path / "a.mp4"),
                                           "provider_url": LINK, "files": extra, "source_urls": [LINK]}}]
    await start(fal)
    fal.finish()
    text = (await until(wakes))[0]["prompt"]
    assert (said in text and "and saved" not in text) if said else "is done and saved" in text, text


@pytest.mark.parametrize("code", [401, 403, 404])
async def test_a_job_the_new_key_cannot_see_says_that_the_key_was_changed(fal, monkeypatch, code):
    job_id = (await start(fal))["job"]["job_id"]
    row = store.get(job_id)
    assert row["spec"]["account"] == jobs._account("fal-key") and "fal-key" not in json.dumps(row)
    real = fal.call

    async def for_the_new_key(tool, args, timeout=300):
        if args["credential"] == "fal-key":
            return await real(tool, args, timeout)
        return {"ok": False, "http_status": code, "error": "Something went wrong."}

    monkeypatch.setattr(fal, "call", for_the_new_key)
    monkeypatch.setattr(jobs, "_credential", lambda user: "another-key")
    await until(lambda: "key was changed" in (store.get(job_id)["error"] or ""))
    shown = (await jobs.fetch(OWNER, job_id))["message"]
    assert "key was changed" in shown and "still working on it" not in shown, shown
    monkeypatch.setattr(jobs, "RESULT_GIVE_UP_SECONDS", 0.01)
    await until(lambda: store.get(job_id)["status"] == "gave_up")
    ended = (await until(wakes))[0]["prompt"]
    assert "paid for" in ended and "key was changed" in ended and "another-key" not in json.dumps(store.get(job_id))
    # With the first key back, it is still there to be fetched.
    monkeypatch.setattr(jobs, "_credential", lambda user: "fal-key")
    fal.finish()
    assert (await jobs.fetch(OWNER, job_id))["status"] == "completed" and len(fal.submitted) == 1


async def test_an_interrupted_job_deleted_while_it_is_looked_up_does_not_refuse_the_request(fal, monkeypatch):
    row = await jobs._new_row("imageTo3D", PICK, "a robot", OWNER, raw=True)
    await jobs._submit(row, lambda: fal.submit("imageTo3D", {}, 1, credential="fal-key"))
    untold = store.untold

    def then_deleted(*args):
        rows = untold(*args)
        store.delete(row["id"])
        return rows

    monkeypatch.setattr(store, "untold", then_deleted)
    assert await jobs.cut_off(PICK, "a robot", OWNER) is None


async def test_a_database_outage_does_not_end_the_collector(fal, monkeypatch):
    job_id = (await start(fal))["job"]["job_id"]
    broken = {"get": store.get, "update": store.update}

    def down(*args, **kw):
        raise ConnectionError("the database is restarting")

    for name in broken:
        monkeypatch.setattr(store, name, down)
    fal.finish()
    await asyncio.sleep(0.1)
    assert job_id in jobs._following
    for name, real in broken.items():
        monkeypatch.setattr(store, name, real)
    await until(lambda: store.get(job_id)["status"] == "completed")


async def test_a_missing_key_waits_and_a_given_up_job_can_still_be_fetched(fal, monkeypatch):
    monkeypatch.setattr(jobs, "_credential", lambda user: None)
    job_id = (await start(fal))["job"]["job_id"]
    await until(lambda: "no key" in (store.get(job_id)["error"] or ""))
    monkeypatch.setattr(jobs, "GIVE_UP_SECONDS", 0.0)
    await until(lambda: store.get(job_id)["status"] == "gave_up")
    monkeypatch.setattr(jobs, "GIVE_UP_SECONDS", 3600.0)
    monkeypatch.setattr(jobs, "_credential", lambda user: "fal-key")
    fal.finish()
    assert (await jobs.fetch(OWNER, job_id))["status"] == "completed" and len(fal.submitted) == 1


async def test_the_48_hours_are_the_jobs_own_and_each_follower_gets_ten_minutes(fal, monkeypatch):
    looks = []
    monkeypatch.setattr(jobs, "_credential", lambda user: looks.append(1))
    job_id = (await start(fal))["job"]["job_id"]
    store.update(job_id, submitted_at=time.time() - jobs.GIVE_UP_SECONDS - 1)
    monkeypatch.setattr(jobs, "NETWORK_SECONDS", 600.0)
    looks.clear()
    await until(lambda: len(looks) > 3)
    assert store.get(job_id)["status"] == "running", "right after a start its network may not be up yet"
    monkeypatch.setattr(jobs, "NETWORK_SECONDS", 0.0)
    await until(lambda: store.get(job_id)["status"] == "gave_up" and wakes())
    wakeups.pop_session_wakeups(SID)
    # Asked for on purpose it is followed for as long again, but the answer does not wait for that.
    monkeypatch.setattr(jobs, "NETWORK_SECONDS", 600.0)
    asked = time.monotonic()
    assert (await jobs.fetch(OWNER, job_id))["job"]["state"] == "running"
    assert time.monotonic() - asked < jobs.FETCH_SECONDS + 1 and wakes() == []
    monkeypatch.setattr(jobs, "_credential", lambda user: "fal-key")
    fal.finish()
    assert "is done" in (await until(wakes))[0]["prompt"] and len(fal.submitted) == 1


async def test_an_old_job_is_not_given_up_while_the_worker_that_runs_it_comes_back(fal, monkeypatch):
    from app.network import generation as peer

    old = time.time() - jobs.GIVE_UP_SECONDS - 1
    store.create({"id": "old", "session_id": SID, "tool": "imageTo3D", "kind": "3d", "endpoint": MODEL, "created_at": old,
                  "submitted_at": old, "instance_id": jobs._instance(), "status": "running", "spec": {}, "run_by": "worker-b"})
    monkeypatch.setattr(jobs, "NETWORK_SECONDS", 600.0)
    monkeypatch.setattr(peer, "collect", AsyncMock(side_effect=[
        {"state": "running"}, ValueError("offline"), {"state": "running"},
        {"state": "completed", "result": {"success": True, "output_url": "/api/v1/artifacts/a"}}]))
    await jobs.resume()
    assert "is done" in (await until(wakes))[0]["prompt"]


async def test_a_failed_download_is_retried_without_a_second_job(fal):
    lost = {"ok": True, "output": {"success": False, "download_failed": True, "error": "download failed: 503", "source_urls": [LINK]}}
    fal.answers, fal.fast = [lost] * 3, True
    output = await start(fal, wait=5)
    assert output["success"] and output["file_path"].endswith(".glb") and "error" not in output
    assert fal.answers == [] and len(fal.submitted) == 1


async def test_the_message_of_an_unsaved_file_has_the_link_and_no_second_run(fal, monkeypatch):
    lost = {"ok": True, "output": {"success": False, "download_failed": True, "error": "download failed: 503", "source_urls": [LINK]}}
    fal.answers = [lost] * 500
    job_id = (await start(fal))["job"]["job_id"]
    fal.finish()
    await until(lambda: store.get(job_id)["result"])
    shown = await jobs.fetch(OWNER, job_id)
    assert shown["status"] == "submitted" and shown["success"] is None, "neither a plain success nor a failure"
    assert all(fact in shown["message"] for fact in (LINK, "req-1", "being retried", "Do not submit it again"))


async def test_an_unconfirmed_submission_says_so_and_is_not_retried(fal):
    fal.on_submit = {"submit_unknown": True, "error": "timed out"}
    output = outcome(await start(fal, wait=5), price=PRICE, choice=PICK.choice())
    assert output["status"] == "failed"
    assert "not known whether it is running or charged" in output["result"]["error"] and "Do not call again" in output["result"]["error"]


async def test_a_refusal_before_submitting_leaves_no_job(fal):
    fal.on_submit = {"result": {"success": False, "error": "Image file not found"}}
    assert (await start(fal, wait=5))["error"] == "Image file not found" and store.for_session(SID) == []


async def test_a_chat_reads_only_its_own_jobs(fal):
    guest = replace(OWNER, owner=False, api_user_id="user-a")
    mine = (await start(fal, context=guest))["job"]["job_id"]
    for context in (replace(OWNER, session_id="other"), replace(guest, api_user_id="user-b"), replace(OWNER, session_id=None)):
        for ident in (mine, "req-1"):
            refused = await jobs.fetch(context, ident)
            assert refused["status"] == "refused" and "job" not in refused
        assert not (await jobs.fetch(context)).get("jobs")
    assert [j["job_id"] for j in (await jobs.fetch(guest))["jobs"]] == [mine]


async def test_the_list_starts_with_the_callers_jobs_that_hold_the_chat(fal):
    guest = replace(OWNER, owner=False, api_user_id="user-a")
    base = {"instance_id": jobs._instance(), "session_id": SID, "tool": "textTo3D", "kind": "3d", "endpoint": MODEL,
            "spec": {}, "result": {"success": True}, "delivered": True, "told": True, "api_user_id": "user-a"}
    for name, at, values in [("unshown", 1.0, {"status": "completed"}), ("open", 2.0, {"status": "running"}),
                             *((f"seen-{n}", 10.0 + n, {"status": "completed", "shown": True}) for n in range(11)),
                             *((f"else-{n}", 50.0 + n, {"status": "running", "api_user_id": "user-b"}) for n in range(11))]:
        store.create({**base, "id": name, "created_at": at, "finished_at": at, **values})
    listed = [j["job_id"] for j in (await jobs.fetch(guest))["jobs"]]
    assert listed == ["open", "unshown", *(f"seen-{n}" for n in range(10, 2, -1))]


@pytest.mark.parametrize("guest", [{"context": replace(OWNER, chat_mode=True)}, {"requested_by": "worker-b"}])
@pytest.mark.parametrize("raw", [True, False])
async def test_a_guests_result_has_links_but_no_path_of_this_worker(fal, tmp_path, guest, raw):
    fal.fast = True
    output = await start(fal, wait=5, raw=raw, **guest)
    assert output["success"] and output["output_url"].startswith("/api/v1/artifacts/")
    assert output["model_url"] == LINK and output["model_urls"] == {"glb": LINK} and output["filename"] == "req-1.glb"
    assert str(tmp_path) not in json.dumps(output)


@pytest.mark.parametrize("with_paths", [True, False])
def test_a_file_too_large_for_the_chat_is_still_a_result(tmp_path, monkeypatch, with_paths):
    monkeypatch.setattr("app.services.generation_sources.ARTIFACT_BYTES", 3)
    path = tmp_path / "big.glb"
    path.write_bytes(b"glTF")
    output = Sources._artifact_result({"file_path": str(path), "output_url": f"/api/files/by-path?path={path}", "provider_url": LINK},
                                      "3d", SID, with_paths)
    assert output["success"] and "Too large to keep" in output["note"]
    assert (str(path) in json.dumps(output)) is with_paths
    assert output["output_url"] == (f"/api/files/by-path?path={path}" if with_paths else LINK)


async def test_deleting_the_chat_drops_ended_jobs_and_finishes_open_ones(fal, tmp_path):
    ended = (await start(fal))["job"]["job_id"]
    fal.finish()
    await until(lambda: store.get(ended)["delivered"])
    still_open = (await start(fal))["job"]["job_id"]
    database.delete_session(SID)
    assert store.get(ended) is None and store.get(still_open)["status"] == "running"
    fal.finish()
    await until(lambda: store.get(still_open) is None)
    assert (tmp_path / "req-2.glb").is_file() and wakes() == []



# ---- A call that is over before its answer ----

async def test_a_call_cancelled_while_its_row_is_stored_submits_nothing_and_leaves_no_row(fal, monkeypatch):
    storing, go, create, loop = asyncio.Event(), threading.Event(), store.create, asyncio.get_running_loop()

    def slow(row):
        loop.call_soon_threadsafe(storing.set)
        go.wait(5)
        return create(row)

    monkeypatch.setattr(store, "create", slow)
    call = asyncio.create_task(start(fal, wait=30))
    await storing.wait()
    call.cancel()
    with pytest.raises(asyncio.CancelledError):
        await call
    stored = asyncio.gather(*jobs._tasks)
    go.set()
    await stored
    assert store.for_session(SID) == [] and fal.submitted == []
    assert await jobs.cut_off(PICK, "a robot", OWNER) is None, "no job is reported that was never sent"


@pytest.fixture
async def bridge(tmp_path):
    """Run a call over the socket a Claude Code CLI uses, and let that CLI leave."""
    from fluid.tools.mcp.bundled_server import serve_registry_socket
    from fluid.tools.registry import ToolCtx, ToolOutcome, ToolRegistry, ToolSpec

    calls, ended = [], []

    async def handler(args, _ctx):
        try:
            ended.append(await calls[args["n"]]())
        except asyncio.CancelledError:
            ended.append("cancelled")
            raise
        return ToolOutcome(text="done")

    registry = ToolRegistry()
    registry.register_builtin(ToolSpec(name="mcp__ai-tools__any", description="d", input_schema={"type": "object"}), handler)
    server = await serve_registry_socket(registry, "tcp:127.0.0.1:0", ToolCtx(), token="tok")

    async def begin(call):
        calls.append(call)
        _, writer = await asyncio.open_connection("127.0.0.1", server.sockets[0].getsockname()[1])
        writer.write((json.dumps({"op": "call", "name": "mcp__ai-tools__any", "arguments": {"n": len(calls) - 1}, "token": "tok"})
                      + "\n").encode())
        await writer.drain()
        return writer

    yield SimpleNamespace(begin=begin, ended=ended)
    server.close()


async def test_a_call_whose_client_left_leaves_its_job_to_be_found_or_submits_nothing(fal, bridge):
    client = await bridge.begin(lambda: start(fal, wait=30))
    await until(lambda: (row := store.for_session(SID)) and row[0]["status"] == "running")
    client.close()
    await until(lambda: bridge.ended == ["cancelled"])
    fal.finish()
    await until(lambda: store.for_session(SID)[0]["status"] == "completed")
    # The same request again, and its client leaves while the call is still being priced.
    priced = asyncio.Event()

    async def late(ask):
        await priced.wait()
        return await ask()

    for ask in (lambda: jobs.cut_off(PICK, "a robot", OWNER), lambda: start(fal, wait=30)):
        client = await bridge.begin(lambda ask=ask: late(ask))
        await asyncio.sleep(0.05)
        client.close()
    await asyncio.sleep(0.1)
    priced.set()
    await until(lambda: bridge.ended == ["cancelled"] * 3)
    assert len(fal.submitted) == len(store.for_session(SID)) == 1 and not store.for_session(SID)[0]["told"]
    assert (await jobs.cut_off(PICK, "a robot", OWNER))["status"] == "completed"


async def test_a_chat_started_by_a_call_that_ended_can_still_wait_for_a_job(fal, bridge):
    """StartSession wakes the new chat inside the request, so all of that chat's work inherits its context."""
    chats, go = [], asyncio.Event()

    async def works_later():
        await go.wait()
        return await start(fal, wait=30)

    async def start_session():
        chats.append(asyncio.create_task(works_later()))
        return "started"

    client = await bridge.begin(start_session)
    await until(lambda: bridge.ended == ["started"])
    client.close()  # answered: how every request ends
    await asyncio.sleep(0.1)
    go.set()
    await until(lambda: (row := store.for_session(SID)) and row[0]["status"] == "running")
    await asyncio.sleep(0.4)  # longer than the bridge waits between two looks for its client
    fal.finish()
    assert (await asyncio.wait_for(chats[0], 5))["success"]


@pytest.mark.timeout(10)
async def test_teardown_ends_when_a_job_task_has_only_just_finished(fal):
    just_done = jobs._spawn(asyncio.sleep(0, "x"), "just-done")
    while not just_done.done():
        await asyncio.sleep(0)
    assert just_done in jobs._tasks  # its done callback has not run yet
    await end_generation_jobs()


async def test_another_providers_image_is_still_saved_after_its_client_left(fal, bridge, monkeypatch):
    import base64

    from app.core.native_generation_settings import NativeImageSettings
    from app.core.provider import api_images
    from app.services import generation_sources

    gate, asked = asyncio.Event(), asyncio.Event()
    png = b"\x89PNG\r\n\x1a\n" + b"0" * 32
    options = {"size": "1024x1024", "quality": "low", "format": "png"}

    async def generate(*args):
        asked.set()
        await gate.wait()
        return [{"data": base64.b64encode(png).decode()}], None

    monkeypatch.setattr(api_images, "generate", generate)
    monkeypatch.setattr("app.core.provider.native_images._decode_image", lambda item: (png, item["data"]))
    monkeypatch.setattr(generation_sources, "stored_native_group", AsyncMock(return_value=NativeImageSettings(model="gpt-image", **options)))
    pick = Candidate("openai", "account", "local", "gpt-image", "image", True, options=options, price=PRICE)
    client = await bridge.begin(lambda: Sources(None, OWNER).execute_local(pick, "tree", OWNER))
    await asked.wait()
    client.close()
    await asyncio.sleep(0.6)
    assert bridge.ended == []
    gate.set()
    (output,) = await until(lambda: bridge.ended)
    from app.core.artifact_store import artifact_path

    assert artifact_path(output["image_url"].split("/")[4].split("?")[0]).read_bytes() == png


# ---- An account on another worker ----

async def test_a_job_on_another_worker_is_collected_from_it(fal, monkeypatch):
    from app.network import generation as peer

    answers = [{"state": "running", "request_id": "req-r"}, ValueError("offline"),
               {"state": "completed", "request_id": "req-r", "result": {"success": True, "output_url": "/api/v1/artifacts/a"}}]
    execute = AsyncMock(side_effect=lambda *a, job_id, leaving: {
        "success": False, "status": "submitted", "job": {"job_id": job_id, "request_id": "req-r"}})
    collect = AsyncMock(side_effect=answers)
    monkeypatch.setattr(peer, "execute", execute)
    monkeypatch.setattr(peer, "collect", collect)
    remote = replace(PICK, worker="worker-b")
    output = await jobs.run_remote(remote, "tree", OWNER)
    row = store.for_session(SID)[0]
    assert output["output_url"] == "/api/v1/artifacts/a" and row["request_id"] == "req-r" and row["run_by"] == "worker-b"
    execute.assert_awaited_once()
    assert execute.await_args.kwargs["job_id"] == row["id"] == collect.await_args.args[1]


async def test_what_keeps_the_holding_worker_from_a_job_is_told_until_it_looked_again(fal, monkeypatch):
    from app.network import generation as peer

    answer = {"state": "running", "request_id": "req-r", "error": "the fal.ai key was changed (/api/files/by-path?path=x)"}
    monkeypatch.setattr(peer, "execute", AsyncMock(side_effect=lambda *a, job_id, leaving: leaving() or {"job": {"job_id": job_id, "request_id": "req-r"}}))
    monkeypatch.setattr(peer, "collect", AsyncMock(side_effect=lambda *a: dict(answer)))
    await jobs.run_remote(replace(PICK, worker="worker-b"), "tree", replace(OWNER, wait_for_result=False))
    job_id = store.for_session(SID)[0]["id"]
    await until(lambda: store.get(job_id)["error"])
    shown = (await jobs.fetch(OWNER, job_id))["message"]
    assert "key was changed" in shown and "still working on it" not in shown and "by-path" not in shown, shown
    answer["error"] = None
    shown = (await jobs.fetch(OWNER, job_id))["message"]
    assert "key was changed" not in shown and "still working on it" in shown and store.get(job_id)["status"] == "running", shown


async def test_a_worker_asked_about_a_job_in_trouble_looks_again_before_it_answers(fal, monkeypatch):
    row = await jobs._new_row("imageTo3D", PICK, "a robot", OWNER, raw=True, requested_by="worker-a")
    await jobs._submit(row, lambda: fal.submit("imageTo3D", {}, 1, credential="fal-key"))
    fal.status["req-1"] = {"ok": False, "http_status": 401, "error": "bad key"}
    monkeypatch.setattr(jobs, "_pause", lambda row, failures: 300.0)  # its own next look is far away
    monkeypatch.setattr(jobs, "LOOK_AGAIN_SECONDS", 0.3)
    jobs.follow(row["id"])
    await until(lambda: store.get(row["id"])["error"])
    assert (await jobs.collected(row["id"], SID, "worker-a"))["error"]  # still so
    fal.status["req-1"] = "IN_PROGRESS"
    answer = await jobs.collected(row["id"], SID, "worker-a")
    assert (answer["state"], answer["error"]) == ("running", None)


async def test_an_unanswered_peer_is_asked_by_job_id_not_sent_the_job_again(fal, monkeypatch):
    from app.network import generation as peer

    execute = AsyncMock(side_effect=peer.Unconfirmed("no answer"))
    monkeypatch.setattr(peer, "execute", execute)
    monkeypatch.setattr(peer, "collect", AsyncMock(return_value={"state": "absent"}))
    output = await jobs.run_remote(replace(PICK, worker="worker-b"), "tree", replace(OWNER, wait_for_result=False))
    assert output["status"] == "submitted" and "has not confirmed it yet" in output["message"]
    monkeypatch.setattr(jobs, "NOT_THERE_SECONDS", 0.0)
    await until(lambda: store.for_session(SID)[0]["status"] == "unknown")
    execute.assert_awaited_once()


async def test_the_holding_worker_answers_only_the_worker_and_chat_it_ran_for(fal):
    fal.fast = True
    await start(fal, wait=5, raw=False, requested_by="worker-b", job_id="job-1")
    for session_id, device in ((SID, "worker-c"), ("other", "worker-b")):
        assert await jobs.collected("job-1", session_id, device) == {"state": "absent"}
    answer = await jobs.collected("job-1", SID, "worker-b")
    assert answer["state"] == "completed" and answer["result"]["output_url"].startswith("/api/v1/artifacts/")
    assert wakes() == [], "that worker tells its own chat"
    assert await jobs.cut_off(PICK, "a robot", OWNER) is None, "nor is it an interrupted call of a chat here"


async def test_a_peers_immediate_answer_is_collected_like_any_other(fal, monkeypatch, tmp_path):
    """It is another worker's word, and a cancelled caller must not be the only one who heard it."""
    from app.network import generation as peer

    bad = {"success": True, "file_path": str(tmp_path / "secret"), "model_url": LINK, "output_url": "/api/v1/artifacts/a"}
    monkeypatch.setattr(peer, "execute", AsyncMock(side_effect=lambda *a, job_id, leaving: {**bad, "job": {"job_id": job_id}}))
    collect = AsyncMock(return_value={"state": "completed", "request_id": "req-r", "result": bad})
    monkeypatch.setattr(peer, "collect", collect)
    output = await jobs.run_remote(replace(PICK, worker="worker-b"), "tree", OWNER)
    assert output == {"success": True, "output_url": "/api/v1/artifacts/a", "model_url": LINK}
    gate = asyncio.Event()

    async def later(*args):
        await gate.wait()
        return {"state": "completed", "result": bad}

    monkeypatch.setattr(peer, "collect", later)
    call = asyncio.create_task(jobs.run_remote(replace(PICK, worker="worker-b"), "bush", OWNER))
    await until(lambda: len(store.for_session(SID)) == 2 and jobs._following)
    call.cancel()
    await asyncio.gather(call, return_exceptions=True)
    gate.set()
    assert len(await until(wakes)) == 1, "the chat still gets it"


async def test_an_older_peers_answer_is_only_data_too(fal, monkeypatch, tmp_path):
    from app.network import generation as peer

    monkeypatch.setattr(peer, "keeps_jobs", AsyncMock(return_value=False))
    monkeypatch.setattr(peer, "execute", AsyncMock(return_value={
        "success": True, "file_path": str(tmp_path / "x.png"), "image_url": "/api/v1/artifacts/a", "output_url": f"/api/files/by-path?path={tmp_path}"}))
    output = await Sources(None, OWNER).execute(replace(PICK, kind="image", worker="worker-b"), "tree", OWNER)
    assert output == {"success": True, "image_url": "/api/v1/artifacts/a"}


async def test_a_file_the_tool_brought_at_once_survives_its_cancelled_call(fal, monkeypatch, tmp_path):
    path = tmp_path / "now.glb"
    path.write_bytes(b"glTF")
    fal.on_submit = {"result": {"success": True, "file_path": str(path), "filename": path.name}}
    show = store.show
    monkeypatch.setattr(store, "show", lambda job_id: time.sleep(0.1) or show(job_id))
    call = asyncio.create_task(start(fal, wait=5))
    await until(lambda: (row := store.for_session(SID)) and row[0]["status"] == "completed")
    call.cancel()
    await asyncio.gather(call, return_exceptions=True)
    assert len(await until(wakes)) == 1
    assert (await jobs.fetch(OWNER, store.for_session(SID)[0]["id"]))["result"]["file_path"] == str(path)


async def test_a_chat_another_worker_took_over_is_not_told_and_its_file_stays(fal, monkeypatch, tmp_path):
    from app.core import session_handoff

    job_id = (await start(fal))["job"]["job_id"]
    monkeypatch.setattr(session_handoff, "_owner_now", lambda sid: "worker-b")
    fal.finish()
    row = await until(lambda: (row := store.get(job_id))["delivered"] and row)
    assert row["status"] == "completed" and not row["shown"] and (tmp_path / "req-1.glb").is_file()
    assert wakes() == [] and store.unsettled(jobs._instance()) == [], "settled: a restart does not try again"


async def test_what_another_worker_says_about_a_job_is_only_data(fal, tmp_path, monkeypatch):
    secret = tmp_path / "secret.txt"
    bad = {"success": True, "file_path": str(secret), "output_url": f"/api/files/by-path?path={secret}", "image_url": "javascript:x",
           "video_url": "/api/v1/artifacts/../files/by-path?path=x", "model_url": LINK, "filename": f"{tmp_path}/m.glb", "surprise": str(secret),
           "outputs": [{"url": f"/api/files/by-path?path={secret}", "file_path": str(secret), "filename": "m.glb"}]}
    clean = {"success": True, "model_url": LINK, "filename": "m.glb", "outputs": [{"url": None, "filename": "m.glb"}]}
    store.create({"id": "ran", "session_id": SID, "tool": "imageTo3D", "kind": "3d", "endpoint": MODEL, "created_at": 1.0,
                  "instance_id": jobs._instance(), "status": "running", "spec": {}, "run_by": "worker-b"})
    monkeypatch.setattr("app.network.generation.collect", AsyncMock(return_value={"state": "completed", "result": bad}))
    assert await jobs._look_at_peer(store.get("ran")) and store.get("ran")["result"] == clean
    await until(wakes)
    assert str(tmp_path) not in json.dumps([store.get("ran"), wakes()], default=str)


async def test_what_a_peers_job_replied_arrives_whole_and_bounded(fal, tmp_path, monkeypatch):
    route = f"/api/files/by-path?path={tmp_path}/a.wav"
    said = {"success": True, "data": {"text": "hello", "audio": route}, "model_used": MODEL,
            "data_url": "/api/v1/artifacts/abc?session_id=chat",
            "files": [{"key": "texture", "url": LINK, "file_path": str(tmp_path)}, {"key": "x", "url": route}, "no"],
            "outputs": [{"key": "model_glb", "url": LINK, "note": "Not saved", "mime_type": "model/gltf-binary", "filename": f"{tmp_path}/m.glb"}]}
    collect = AsyncMock(return_value={"state": "completed", "request_id": "req-r", "result": said})
    monkeypatch.setattr("app.network.generation.execute", AsyncMock(side_effect=lambda *a, job_id, leaving: leaving() or {
        "success": False, "status": "submitted", "job": {"job_id": job_id}}))
    monkeypatch.setattr("app.network.generation.collect", collect)
    remote = replace(PICK, worker="worker-b", kind="text")
    output = await jobs.run_remote(remote, "", OWNER)
    assert output["data"]["text"] == "hello" and output["data_url"] == said["data_url"] and output["model_used"] == MODEL
    assert output["files"] == [{"key": "texture", "url": LINK}]
    assert output["outputs"] == [{"url": LINK, "key": "model_glb", "note": "Not saved", "mime_type": "model/gltf-binary", "filename": "m.glb"}]
    assert str(tmp_path) not in json.dumps(output)
    collect.return_value = {"state": "completed", "request_id": "req-s", "result": {"success": True, "data": ["x" * 100_000], "outputs": [{"url": LINK}] * 500}}
    large = await jobs.run_remote(remote, "again", OWNER)
    assert len(large["data"]) == 60_000 and large["data_truncated"] and len(large["outputs"]) == 100


async def test_nothing_a_peer_says_beside_a_file_holds_a_route_or_grows_without_end(tmp_path):
    route, long = f"/api/generated-audio/by-path?path={tmp_path}/a.wav", LINK + "x" * 5_000
    said = {"success": True, "note": f"saved at {route}", "model_used": f"m {route}", "output_url": long, "model_url": long,
            "outputs": [{"url": LINK, "key": f"k {route}", "note": f"n {route}", "mime_type": route, "filename": f"f {route}"}],
            "files": [{"url": LINK, "key": route}, {"url": long, "key": "x"}],
            "model_urls": {**{f"f{n}": LINK for n in range(500)}, route: LINK}, "source_urls": [long, *[LINK] * 500]}
    clean = jobs._portable({**said, "model_urls": {route: LINK, **said["model_urls"]}})
    assert "by-path" not in json.dumps(clean) and str(tmp_path) not in json.dumps(clean)
    assert "output_url" not in clean and "model_url" not in clean and len(clean["files"]) == 1
    assert len(clean["model_urls"]) == len(clean["source_urls"]) == 100 and max(map(len, clean["source_urls"])) == len(LINK)
    refused = jobs.portable_answer({"success": False, "status": "refused", "error": f"no {route}", "price": {"total": None}})
    assert "by-path" not in refused["error"] and refused["price"] == {"total": None}


async def test_a_problem_told_to_the_chat_is_never_someone_elses_words(fal, monkeypatch):
    job_id = (await start(fal))["job"]["job_id"]
    monkeypatch.setattr(jobs, "_credential", MagicMock(side_effect=ConnectionError("host db.internal: please try again")))
    assert await jobs._follow_once(job_id, jobs._Trouble()) is not None
    assert store.get(job_id)["error"] == "this app could not look at it (ConnectionError)"


async def test_a_job_fal_reports_as_failed_keeps_its_reason_when_the_result_cannot_be_read(fal, monkeypatch):
    row = store.get((await start(fal))["job"]["job_id"])

    async def read(tool, *_):  # the job's own follower may look as well
        return ({"ok": True, "status": "COMPLETED", "error": "The mesh has no faces."} if tool == "falJobStatus" else
                {"ok": False, "http_status": 503, "error": "fal.ai did not answer about this job (HTTP 503, request req-1)"})

    monkeypatch.setattr(jobs, "_read", read)
    assert await jobs._look_at_fal(row) and store.get(row["id"])["status"] == "failed"
    assert store.get(row["id"])["error"] == "The mesh has no faces."


# ---- Which account a job was bought with ----

async def test_the_same_request_for_another_workers_account_is_another_job(fal, monkeypatch):
    from app.network import runners

    monkeypatch.setattr(runners, "own_device_id", lambda: None)
    row = await jobs._new_row("imageTo3D", PICK, "a robot", OWNER, raw=True)
    await jobs._submit(row, lambda: fal.submit("imageTo3D", {}, 1, credential="fal-key"))
    other = replace(PICK, worker="worker-b")
    other.request_version = jobs.REQUEST_VERSION
    assert await jobs.cut_off(other, "a robot", OWNER) is None
    # A restart brings this worker its device ID: the row, stored as "local", is still its own.
    monkeypatch.setattr(runners, "own_device_id", lambda: "dev_1")
    assert await jobs.cut_off(other, "a robot", OWNER) is None
    assert (await jobs.cut_off(replace(PICK, worker="dev_1"), "a robot", OWNER))["job"]["request_id"] == "req-1"


# ---- The wake that tells the chat ----

async def test_an_error_on_the_way_to_the_chat_is_tried_again(fal, monkeypatch):
    job_id = (await start(fal))["job"]["job_id"]
    claim, tries = store.claim_delivery, []

    def broken(*args):
        tries.append(args)
        if len(tries) < 4:
            raise ConnectionError("the database is restarting")
        return claim(*args)

    monkeypatch.setattr(store, "claim_delivery", broken)
    fal.finish()
    assert job_id in (await until(wakes))[0]["prompt"] and len(tries) == 4


async def test_a_cancelled_call_does_not_take_back_what_another_call_showed(fal, monkeypatch):
    job_id = (await start(fal))["job"]["job_id"]
    store.update(job_id, told=False)
    fal.finish()
    await until(wakes)
    store.update(job_id, delivered=False)
    marked, go, show, loop = asyncio.Event(), threading.Event(), store.show, asyncio.get_running_loop()

    def slow(ident):
        before = show(ident)
        loop.call_soon_threadsafe(marked.set)
        go.wait(5)
        return before

    monkeypatch.setattr(store, "show", slow)
    first = asyncio.create_task(jobs._show(job_id))
    await marked.wait()
    monkeypatch.setattr(store, "show", show)
    second = asyncio.create_task(jobs._show(job_id))
    await asyncio.sleep(0.05)
    first.cancel()
    go.set()
    await asyncio.gather(first, return_exceptions=True)
    assert (await second)["told"] is False, "nobody had shown it before"
    await asyncio.sleep(0.05)
    row = store.get(job_id)
    assert row["told"] and row["delivered"] and len(wakes()) == 1


def _crash(turn, times=1):
    """The app dies while ``turn`` runs, and its lease is found dead."""
    from app.db import runs

    for _ in range(times):
        turns.start_turn(turn["id"], run_id=runs.claim_run(SID, "runner", -1)["id"])
        turns.reap_expired()


async def test_a_job_told_to_a_turn_that_died_is_not_paid_for_again(fal):
    """One response calls two tools: the first job is answered, then the app dies during the second."""
    old = await jobs._new_row("imageTo3D", PICK, "an old one", OWNER, raw=True)
    await jobs._submit(old, lambda: fal.submit("imageTo3D", {}, 1, credential="fal-key"))
    turn = turns.enqueue_turn(SID, "user", prompt="make a robot")
    with database.get_db() as conn:  # SQLite keeps whole seconds, PostgreSQL does not
        conn.cursor().execute("UPDATE turns SET created_at = %s WHERE id = %s", ("2026-01-01T00:00:00+00:00", turn["id"]))
    store.update(old["id"], created_at=1.0, told=True)
    fal.fast = True
    await start(fal, wait=5)
    assert await jobs.cut_off(PICK, "a robot", OWNER) is None
    for _ in range(2):  # and dies again before it answers
        _crash(turn)
        assert turns.get_turn(turn["id"])["state"] == "queued" and store.get(old["id"])["told"] is True
        again = await jobs.cut_off(PICK, "a robot", OWNER)
        assert again["status"] == "completed" and again["result"]["model_url"] == LINK
    # The same for an older job this turn asked for again (its own call was stopped).
    store.update(old["id"], told=False)
    assert await jobs.cut_off(PICK, "an old one", OWNER)
    _crash(turn)
    assert await jobs.cut_off(PICK, "an old one", OWNER)
    assert len(fal.submitted) == 2


def test_a_wake_stopped_before_its_turn_is_claimed_is_aborted(mock_db):
    """Any wake, with or without a generation job."""
    database.create_session(SID, "default")
    wake = turns.enqueue_turn(SID, "wakeup", prompt="look again", payload={turns.WAKE_STOP_SEQ_KEY: 0})
    with database.get_db() as conn:
        turns._stop_receipt(conn.cursor(), SID)
    assert turns.start_turn(wake["id"], run_id=None) is None
    assert turns.get_turn(wake["id"])["state"] == "aborted"


@pytest.mark.parametrize("state", ["running", "interrupting", "draining"])
def test_a_generation_wake_runs_again_after_a_crash_unless_it_was_stopped(mock_db, state):
    database.create_session(SID, "default")
    wake = turns.enqueue_turn(SID, "wakeup", prompt="it is done", command_id=turns.GENERATION_WAKE + "1")
    turns.start_turn(wake["id"], run_id=None)
    with database.get_db() as conn:
        conn.cursor().execute("UPDATE turns SET state = %s WHERE id = %s", (state, wake["id"]))
    plain = turns.enqueue_turn("plain", "wakeup", prompt="look again")
    turns.start_turn(plain["id"], run_id=None)
    turns.reap_expired()
    assert turns.get_turn(wake["id"])["state"] == ("queued" if state == "running" else "aborted")
    assert turns.get_turn(plain["id"])["state"] == "aborted"


@pytest.mark.parametrize("crash", ["before the turn exists", "before the row is gone"])
async def test_a_crash_around_the_wakes_turn_neither_loses_nor_repeats_it(fal, monkeypatch, crash):
    from app.core import turn_manager

    monkeypatch.setattr(turn_manager, "_kick", lambda sid: None)
    fal.fast = True
    await start(fal)
    wake = (await until(wakes))[0]
    with monkeypatch.context() as patch:
        dies = AsyncMock(side_effect=asyncio.CancelledError)
        if crash.startswith("before the turn"):
            patch.setattr(turn_manager, "submit_async", dies)
        else:
            patch.setattr(wakeups, "claim_wakeup", lambda wake_id: (_ for _ in ()).throw(asyncio.CancelledError()))
        with pytest.raises(asyncio.CancelledError):
            await wakeup_service._fire(wake)
    assert [w["id"] for w in wakes()] == [wake["id"]], "the only notice is still there after a restart"
    await wakeup_service._fire(wakes()[0])
    queued = [t for t in turns.get_queued_turns(SID) if t["source"] == "wakeup"]
    assert len(queued) == 1 and wakes() == []


# ---- Time limits ----

def test_a_long_outage_keeps_the_same_pause():
    assert [jobs._pause({}, n) for n in (1, 2, 7, 5000)] == [5.0, 10.0, 300.0, 300.0]


@pytest.mark.parametrize("stuck", ["drain", "answer"])
async def test_one_limit_covers_sending_the_request_and_its_answer(stuck):
    from app.mcp.node_worker import ANSWER_SECONDS, NodeWorker

    worker, written = NodeWorker("worker.js"), []

    async def drain():
        if stuck == "drain":
            await asyncio.sleep(30)

    worker._started = True
    worker._process = SimpleNamespace(returncode=None, stdin=SimpleNamespace(write=written.append, drain=drain))
    before = time.time()
    outcome = await asyncio.wait_for(worker.submit("imageTo3D", {}, 0.05, credential="fal-key"), 5)
    assert outcome["submit_unknown"] and worker._pending == {}
    left = json.loads(written[0])["deadline"] / 1000 - before
    assert abs(left - (0.05 - ANSWER_SECONDS)) < 1, "Node stops submitting before this side stops listening"



def test_only_a_paid_tool_has_no_host_limit(monkeypatch):
    from types import SimpleNamespace

    from app.core.provider import fluid_tool_bridge as bridge

    seen = {}
    monkeypatch.setattr("app.core.provider.sdk_tool_records.recorded_sdk_server_tools",
                        lambda cfg: [SimpleNamespace(name="imageTo3D")])
    monkeypatch.setattr(bridge, "register_sdk_tools", lambda *args, **kw: seen.update(kw.get("call_timeouts") or {}) or [])
    bridge.register_recorded_sdk_servers(SimpleNamespace(), {"ai-tools": {"type": "sdk"}})
    assert seen["imageTo3D"] is None and seen["runFalModel"] is None
    assert "searchModels" not in seen and "getGeneration" not in seen


# ---- A call that ends before its paid request leaves (#523's "Send now", Stop) ----

RATE = {"currency": "USD", "unit": "item", "amount": "0.02", "total": "0.02", "status": "estimated"}
UNPRICED = {"currency": "USD", "unit": "second", "amount": None, "total": None, "status": "unknown",
            "reason": "conditional", "rate": {"amount": "0.02", "unit": "second"}}


class Shop:
    """The real admission and submission of one $0.02 offer; ``cut`` names the step the call's client leaves in."""

    def __init__(self, fal, monkeypatch, lane, cut):
        import base64

        import httpx

        from app.core import generation_resolver
        from app.core.native_generation_settings import NativeImageSettings
        from app.core.provider import api_images, fluid_credentials, native_images
        from app.network import control, runners
        from app.network import generation as peer
        from app.services import fal_schema, generation_sources
        from app.services.fal_pricing import FalRates

        self.fal, self.left, self.posts, self.checks, fal.fast = fal, [], [], 0, True
        monkeypatch.setattr(generation_resolver, "UNPRICED_APPROVABLE_REASONS", {"conditional"})
        image = {"size": "1k", "quality": None, "format": "jpeg"}
        if lane.startswith("xai"):
            self.pick = Candidate("xai", "account", "worker-b" if "worker" in lane else "local", "grok-imagine-image", "image",
                                  True, options=image, price=RATE)
        else:
            self.pick = replace(PICK, price=UNPRICED if "unpriced" in lane else RATE, worker="worker-b" if "worker" in lane else "local")
            self.pick.priced_by = FalRates._scope("fal-key")

        def at(step, real):
            def wrapped(*args, **kwargs):
                if cut and cut == step:
                    self.left.append(step)
                return real(*args, **kwargs)
            return wrapped

        def post(request):
            self.posts.append(request)
            return httpx.Response(200, json={"data": [{"b64_json": base64.b64encode(b"jpeg").decode()}]})

        async def worker(device, action, body, timeout, on_dispatch):
            on_dispatch(True)
            self.posts.append(body)
            return {"version": peer.WIRE_VERSION, "result": {"success": True, "image_url": "/there"}}

        monkeypatch.setattr(peer, "reserve", at("reserve", peer.reserve))
        monkeypatch.setattr(store, "create", at("last step" if self.pick.worker == "local" else None, store.create))
        monkeypatch.setattr(control, "call", worker)
        # A fal job there: ``keeps_jobs`` before its row, then the version of its prices, then the request itself.
        lookups = ["keeps jobs", "its version", "last step"] if self.pick.source == "fal" else ["last step"]

        def find(device):
            if lookups and lookups.pop(0) == cut:
                self.left.append(cut)
            return {"online": True, "capabilities": {"generation": peer.WIRE_VERSION, "generation_jobs": True,
                                                     "fal_estimates": peer.FAL_ESTIMATES_VERSION}}

        monkeypatch.setattr(runners, "find", find)
        monkeypatch.setattr(database, "resolve_model_provider", at("last step", lambda *a, **kw: {
            "id": "account", "provider_type": "xai", "enabled": True, "base_url": "https://api.x.ai/v1"}))
        monkeypatch.setattr(fluid_credentials, "_decrypt_auth_token", lambda row: "key")
        monkeypatch.setattr(api_images, "http_client", lambda: httpx.AsyncClient(transport=httpx.MockTransport(post)))
        monkeypatch.setattr(native_images, "_save_artifacts", lambda sid, items: [("digest", None)])
        monkeypatch.setattr(generation_sources, "stored_native_group",
                            AsyncMock(return_value=NativeImageSettings(model="grok-imagine-image", **image)))
        monkeypatch.setattr(fal_schema.schema_service, "get_schema",
                            AsyncMock(return_value=SimpleNamespace(validate_options=lambda options, prompt: options, files=lambda: None)))
        shop = self

        class Backend(Sources):
            async def fal_key(self):
                return "fal-key"

            async def leave(self, step):
                await asyncio.sleep(0.01)
                if cut == step:
                    shop.left.append(cut)

            async def catalog(self, kind, **kwargs):
                await self.leave("catalog")
                return [shop.pick]

            async def prepare(self, candidate, options, prompt):
                await self.leave("prepare")
                return candidate

            async def submission_key(self, candidate):
                shop.checks += 1  # before the reservation, and for the submission
                await self.leave("key check" if shop.checks == 1 else "paying key")
                return await super().submission_key(candidate)

        self.backend = Backend(fal, OWNER)

    @property
    def bought(self):
        return len(self.posts) + len(self.fal.submitted)

    async def ask(self):
        from app.core.generation_resolver import Resolver

        return await Resolver(self.backend).generate(
            self.pick.kind, {"prompt": "a robot", "source": self.pick.source, "model": self.pick.model},
            replace(OWNER, spend_prompt=AsyncMock(return_value=None)))

    async def generate(self):
        from fluid.tools.mcp.bundled_server import _answering

        with _answering(lambda: bool(self.left)):
            return await self.ask()


def spent():
    from app.core import spending_limits

    return spending_limits.status()["spent_today_usd"]


@pytest.mark.parametrize("cut", ["catalog", "prepare", "key check", "reserve", "paying key", "its version", "last step", None])
@pytest.mark.parametrize("lane", ["xai", "fal", "fal unpriced", "xai on another worker", "fal on another worker"])
async def test_a_call_that_ended_before_its_request_left_buys_nothing(fal, monkeypatch, lane, cut):
    """$0.02 is below what anybody is asked about, so no question stands between the cut and the purchase."""
    shop = Shop(fal, monkeypatch, lane, cut)
    here = 0.0 if "another worker" in lane else 0.02
    if cut == "reserve" and not here:
        pytest.skip("the worker with the account reserves")
    if cut == "paying key" and lane not in ("fal", "fal unpriced") or cut == "its version" and lane != "fal on another worker":
        pytest.skip("not a step of this run")
    calling = asyncio.create_task(shop.generate())
    await asyncio.wait([calling], timeout=10)
    await asyncio.gather(*jobs._tasks)
    if cut is None:
        assert calling.result()["success"], calling.result()
        assert (shop.bought, spent()) == (1, here)
    else:
        assert calling.cancelled()
        # What was reserved stays charged until the day ends, as after any other call that ended early.
        assert (shop.bought, spent(), store.for_session(SID)) == (0, here, [])


NODE = """
const fs = require('node:fs'), at = (name) => require('node:path').join(__dirname, name);
const when = (name, then) => fs.existsSync(at(name)) ? then() : setTimeout(when, 10, name, then);
when('ready', () => {
  console.log(JSON.stringify({ready: true}));
  require('node:readline').createInterface({input: process.stdin}).on('line', (line) => {
    fs.appendFileSync(at('sent'), line + '\\n');
    when('answer', () => console.log(JSON.stringify({id: JSON.parse(line).id, result: {submitted: {
      endpoint: 'meshy/v7.5/image-to-3d', request_id: 'req-1', target: {}}}})));
  });
});
"""


@pytest.fixture
async def node(fal, tmp_path):
    """The app's own worker manager with a Node process that starts, and answers, when told to."""
    from app.mcp.node_worker import NodeWorker

    folder = tmp_path / "node"
    folder.mkdir()
    (folder / "worker.js").write_text(NODE)
    worker = NodeWorker(str(folder / "worker.js"), cwd=str(folder))
    worker.folder = folder
    worker.now = lambda *names: [(folder / name).touch() for name in names]
    worker.sent = lambda: (folder / "sent").read_text().splitlines() if (folder / "sent").exists() else []
    fal.status["req-1"] = "COMPLETED"
    yield worker
    await worker.shutdown()


@pytest.fixture
def end_call(bridge):
    """Begin a call as each engine does, and get what ends it: the native loop
    cancels it, a Claude Code CLI closes its connection."""
    async def begin(kind, call):
        if kind == "native":
            calling = asyncio.create_task(call())

            async def end():
                calling.cancel()
                await asyncio.wait([calling], timeout=5)
                assert calling.cancelled()
        else:
            client = await bridge.begin(call)

            async def end():
                client.close()
                await asyncio.sleep(0.4)  # longer than the bridge waits between two looks for its client
        return end

    return begin


@pytest.mark.parametrize("engine", ["native", "Claude Code"])
@pytest.mark.parametrize("cut", ["starting", "sent"])
async def test_a_call_cut_while_node_starts_buys_nothing_and_later_loses_nothing(fal, monkeypatch, node, end_call, engine, cut):
    shop = Shop(fal, monkeypatch, "fal", None)
    shop.backend.node = node
    end = await end_call(engine, shop.ask)
    if cut == "starting":
        await until(lambda: node._process)
        await end()
        node.now("ready", "answer")
        await until(lambda: not jobs._submitting)
        assert (node.sent(), store.for_session(SID), wakes(), jobs._unwanted) == ([], [], [], set())
    else:
        node.now("ready")
        await until(node.sent)
        await end()
        node.now("answer")
        await until(wakes)
        await asyncio.sleep(0.05)
        assert (len(node.sent()), len(wakes()), store.for_session(SID)[0]["status"]) == (1, 1, "completed")


@pytest.mark.parametrize("key", ["fal-key", "key-b"])
@pytest.mark.parametrize("engine", ["native", "Claude Code"])
async def test_a_repeat_after_a_key_change_buys_nothing_on_the_old_account(fal, monkeypatch, node, end_call, engine, key):
    """Cut while Node starts, then asked for again: the unsent job is taken back
    only by a request priced on the account that would pay for it."""
    from app.services.fal_pricing import FalRates

    shop = Shop(fal, monkeypatch, "fal", None)
    shop.backend.node = node
    end = await end_call(engine, shop.ask)
    await until(lambda: node._process)
    await end()
    shop.pick = replace(shop.pick)
    shop.pick.priced_by = FalRates._scope(key)
    shop.backend.fal_key = AsyncMock(return_value=key)
    again = asyncio.create_task(shop.ask())
    await until(lambda: again.done() or len(jobs._submitting) == 2)
    node.now("ready", "answer")
    answer = await asyncio.wait_for(again, 10)
    await until(lambda: not jobs._submitting)
    assert [json.loads(line)["credential"] for line in node.sent()] == [key]
    assert ("Nothing new was submitted" in (answer.get("message") or "")) == (key == "fal-key"), answer
    assert len(store.for_session(SID)) == 1 and jobs._unwanted == set()


@pytest.mark.parametrize("left", [False, True])
@pytest.mark.parametrize("account", ["account-a", "account-b"])
async def test_a_job_for_another_workers_account_is_taken_back_for_that_account_only(fal, monkeypatch, account, left):
    reached, go = asyncio.Event(), asyncio.Event()

    async def execute(*args, job_id, leaving):
        if left:
            leaving()
        reached.set()
        await go.wait()
        if not left:
            leaving()
        return {"success": False, "status": "submitted", "job": {"job_id": job_id}}

    monkeypatch.setattr("app.network.generation.execute", execute)
    monkeypatch.setattr("app.network.generation.collect", AsyncMock(return_value={"state": "running"}))
    first, second = replace(PICK, worker="worker-b"), replace(PICK, worker="worker-b")
    first.request_version = second.request_version = jobs.REQUEST_VERSION
    first.priced_by, second.priced_by = "account-a", account
    calling = asyncio.create_task(jobs.run_remote(first, "a robot", OWNER))
    await reached.wait()
    calling.cancel()
    await asyncio.wait([calling], timeout=5)
    found = await jobs.cut_off(second, "a robot", OWNER)
    kept = left or account == "account-a"  # one that left is paid for all the same
    assert bool(found) is kept
    go.set()
    await until(lambda: not jobs._submitting)
    assert [row["status"] for row in store.for_session(SID)] == ["running"] * kept


async def test_the_same_request_made_again_takes_the_unsent_job_or_is_a_new_one(fal, monkeypatch, node):
    async def cut_call():
        calling = asyncio.create_task(start(node, wait=5))
        await until(lambda: jobs._submitting and node._process)
        calling.cancel()
        await asyncio.wait([calling], timeout=5)

    now = replace(PICK)
    now.priced_by = jobs._account("fal-key")
    await cut_call()
    again = await jobs.cut_off(now, "a robot", OWNER)
    assert again["status"] == "submitted" and "Nothing new was submitted" in again["message"]
    node.now("ready", "answer")
    await until(wakes)
    assert len(node.sent()) == 1, "asked for again before it left, so it is sent after all, once"

    await jobs.fetch(OWNER, again["job"]["job_id"])
    deleting, go, real = threading.Event(), threading.Event(), store.delete
    monkeypatch.setattr(store, "delete", lambda job_id: (deleting.set(), go.wait(5), real(job_id)))
    await node.shutdown()
    (node.folder / "ready").unlink()
    await cut_call()
    node.now("ready")
    await until(deleting.is_set)
    assert await jobs.cut_off(now, "a robot", OWNER) is None, "a job that is dropped answers nobody"
    go.set()
    await until(lambda: not jobs._submitting and len(store.for_session(SID)) == 1)
    assert len(node.sent()) == 1


@pytest.mark.parametrize("engine", ["native", "Claude Code"])
@pytest.mark.parametrize("cut", ["pricing", "looking up", "answering", "none", "one of two"])
async def test_a_repeat_that_is_cut_too_leaves_the_job_unwanted(fal, monkeypatch, node, bridge, end_call, engine, cut):
    """Every call is cut before Node starts, so nothing is bought; a repeat that lives still gets its one job."""
    shop = Shop(fal, monkeypatch, "fal", None)
    shop.backend.node = node
    end = await end_call(engine, shop.ask)
    await until(lambda: node._process)
    await end()
    job_id, answers = store.for_session(SID)[0]["id"], []
    assert jobs._unwanted == {job_id}

    reached, go = asyncio.Event(), asyncio.Event()
    where = {"pricing": (shop.backend, "prepare"), "looking up": (jobs, "fetch")}.get(cut, (jobs, "_show"))
    real = getattr(*where)

    async def held(*args):
        if not reached.is_set():
            reached.set()
            await go.wait()
        return await real(*args)

    async def repeat():
        answers.append(await shop.ask())

    monkeypatch.setattr(*where, held)
    end = await end_call(engine, repeat)
    await reached.wait()
    if cut == "one of two":
        answers.append(await shop.ask())
    if cut != "none":
        await end()
    go.set()
    await until(lambda: answers or cut != "none")
    if engine == "Claude Code":
        await until(lambda: len(bridge.ended) == 2)
    assert jobs._unwanted == (set() if answers else {job_id})
    node.now("ready", "answer")
    if answers:
        assert [answer["job"]["job_id"] for answer in answers] == [job_id]
        await until(wakes)
        assert (len(node.sent()), len(store.for_session(SID))) == (1, 1)
    else:
        await until(lambda: not jobs._submitting)
        assert (node.sent(), store.for_session(SID), wakes()) == ([], [], [])
    await asyncio.gather(*(task for task in jobs._tasks if "submit" in task.get_name()), return_exceptions=True)
    assert jobs._unwanted == set()


@pytest.mark.parametrize("moment", ["found", "shown"])
async def test_a_repeat_whose_job_is_dropped_meanwhile_is_a_new_request(fal, monkeypatch, node, moment):
    calling = asyncio.create_task(start(node, wait=5))
    await until(lambda: node._process)
    calling.cancel()
    await asyncio.wait([calling], timeout=5)
    real_look, real_show = jobs.look, store.show

    async def look(row, wait):
        node.now("ready")
        await until(lambda: not jobs._submitting and not jobs._unwanted)
        return await real_look(row, wait)

    def show(job_id):  # on its thread: read, and not back in the call yet
        row = real_show(job_id)
        node.now("ready")
        for _ in range(500):
            if not jobs._submitting:
                break
            time.sleep(0.01)
        time.sleep(0.1)
        return row

    if moment == "found":
        monkeypatch.setattr(jobs, "look", look)
    else:
        monkeypatch.setattr(store, "show", show)
    assert await jobs.cut_off(PICK, "a robot", OWNER) is None
    await until(lambda: not jobs._unwanted)
    assert (node.sent(), store.for_session(SID)) == ([], [])


@pytest.mark.parametrize("engine", ["native", "Claude Code"])
@pytest.mark.parametrize("moment", ["marking", "marked"])
async def test_a_repeat_cut_as_its_paid_job_is_marked_shown_loses_nothing(fal, monkeypatch, node, end_call, engine, moment):
    """The job ends while the repeat waits for it: its result is told once, and it is not bought again."""
    shop = Shop(fal, monkeypatch, "fal", None)
    shop.backend.node, fal.status["req-1"] = node, "IN_PROGRESS"
    monkeypatch.setattr(jobs, "FETCH_SECONDS", 5)
    end = await end_call(engine, shop.ask)
    node.now("ready")
    await until(node.sent)
    await end()
    node.now("answer")
    await until(lambda: store.for_session(SID)[0]["status"] == "running" and not jobs._submitting)

    loop, ending, answers = asyncio.get_running_loop(), [], []
    real_show, real_fetch, real_get = store.show, jobs.fetch, store.get

    def cut():
        if not ending:
            ending.append(asyncio.create_task(end()))

    def show(job_id):
        row = real_show(job_id)
        loop.call_soon_threadsafe(cut)
        time.sleep(0.05)
        return row

    async def fetch(*args):
        answer = await real_fetch(*args)
        monkeypatch.setattr(store, "get", lambda job_id: time.sleep(0.5) or real_get(job_id))
        loop.call_soon(cut)
        return answer

    async def repeat():
        answers.append(await shop.ask())

    if moment == "marking":
        monkeypatch.setattr(store, "show", show)
    else:
        monkeypatch.setattr(jobs, "fetch", fetch)
    end = await end_call(engine, repeat)
    await until(lambda: jobs._waiting)
    fal.finish()
    await until(lambda: ending)
    await asyncio.gather(*ending, return_exceptions=True)
    monkeypatch.setattr(store, "show", real_show)
    monkeypatch.setattr(jobs, "fetch", real_fetch)
    if moment == "marked":  # nothing waits any more, so the cut came too late to take the answer away
        assert [answer["status"] for answer in answers] == ["completed"] and wakes() == []
    else:
        assert answers == [] and len(await until(wakes)) == 1
        again = await shop.ask()
        assert again["status"] == "completed" and "Nothing new was submitted" in again["message"]
    assert (len(node.sent()), len(store.for_session(SID))) == (1, 1)


@pytest.mark.parametrize("engine", ["native", "Claude Code"])
@pytest.mark.parametrize("lane", ["fal on another worker", "xai on another worker"])
@pytest.mark.parametrize("cut", ["signing in", "next address", "sent", None])
async def test_a_call_cut_on_the_way_to_another_worker_buys_nothing(fal, monkeypatch, end_call, bridge, engine, lane, cut):
    """The real peer request runs; only the sign-in's exchange and the other worker are played."""
    import httpx

    from app.network import control, engine as network, transport

    real_call = control.call
    shop = Shop(fal, monkeypatch, lane, None)
    monkeypatch.setattr(control, "call", real_call)
    monkeypatch.setattr(network, "require_context", lambda: SimpleNamespace(device_id="me", member=lambda device: None))
    link = transport.PeerLink("worker-b", ["http://one.local:8000", "http://two.local:8000"])
    monkeypatch.setitem(transport._links, "worker-b", link)
    reached, go, executed = asyncio.Event(), asyncio.Event(), []

    async def wait_here():
        reached.set()
        await go.wait()

    async def sign_in(client, ctx, address):
        if cut == "signing in" or cut == "next address" and "two" in address:
            await wait_here()
        return "token", time.time() + 3600

    async def answer(request):
        body = json.loads(request.content)
        if body["operation"] == "collect":
            return httpx.Response(200, json={"version": 2, "job": {
                "state": "completed", "request_id": "req-1", "result": {"model_url": LINK, "output_url": LINK}}})
        if cut == "next address" and "one" in request.url.host:
            raise httpx.ConnectError("refused")
        executed.append(body)
        if cut == "sent":
            await wait_here()
        return httpx.Response(200, json={"version": 2, "result": {"success": True, "image_url": "/there"} if lane.startswith("xai")
                                         else {"status": "submitted", "job": {"job_id": body["command_id"], "request_id": "req-1"}}})

    link._issue_token = sign_in
    client = httpx.AsyncClient
    monkeypatch.setattr(control.httpx, "AsyncClient", lambda **kw: client(**kw, transport=httpx.MockTransport(answer)))
    end = await end_call(engine, shop.ask)
    if cut is None:
        await until(lambda: executed and not jobs._buying and (lane.startswith("xai") or store.for_session(SID)[0]["told"]))
        assert len(executed) == 1 and wakes() == []
        return
    await reached.wait()
    await end()
    go.set()
    await until(lambda: not jobs._submitting and (bridge.ended or engine == "native"))
    if cut == "sent" and lane.startswith("fal"):
        await until(wakes)
        assert store.for_session(SID)[0]["status"] == "completed"
    else:
        assert (store.for_session(SID), wakes()) == ([], [])
    assert (len(executed), len(wakes())) == (int(cut == "sent"), int(cut == "sent" and lane.startswith("fal")))


@pytest.mark.parametrize("engine", ["native", "Claude Code"])
async def test_a_call_cut_as_it_is_told_to_look_first_still_leaves_the_next_one_told(fal, monkeypatch, node, bridge, end_call, engine):
    """The chat heard nothing, so it does not use up one of the times the request is held back."""
    await recorded_before(fal)
    shop = Shop(fal, monkeypatch, "fal", None)
    shop.backend.node, real, answers = node, store.update, []

    async def ask():
        answers.append(await shop.ask())

    for number in range(jobs.HOLD_BACK):
        reached, go = asyncio.Event(), threading.Event()
        loop = asyncio.get_running_loop()
        monkeypatch.setattr(store, "update", lambda *a, **kw: (loop.call_soon_threadsafe(reached.set), go.wait(5), real(*a, **kw)))
        end = await end_call(engine, ask)
        await reached.wait()
        ending = asyncio.create_task(end())
        await asyncio.sleep(0.4 if engine == "Claude Code" else 0)
        go.set()
        await ending
        if engine == "Claude Code":
            await until(lambda: len(bridge.ended) == number + 1)
    monkeypatch.setattr(store, "update", real)
    assert answers == [] and jobs._held_back.total() == 0
    node.now("ready", "answer")
    assert (await shop.ask())["reason"] == "interrupted_job" and node.sent() == []


async def test_a_job_that_will_not_be_sent_is_not_shown_to_another_request_first(fal, monkeypatch, node):
    """Its call was cut before Node started, so nothing was bought: there is nothing to look at."""
    async def cut_call():
        calling = asyncio.create_task(start(node, wait=5))
        await until(lambda: jobs._submitting and node._process)
        calling.cancel()
        await asyncio.wait([calling], timeout=5)

    other = replace(PICK, worker="worker-b")  # that worker records requests its own way
    await cut_call()
    assert await jobs.cut_off(other, "a robot", OWNER) is None
    node.now("ready", "answer")
    await until(lambda: not jobs._submitting)
    assert (node.sent(), store.for_session(SID), jobs._unwanted) == ([], [], set())

    # Once it has left it may be paid for, also while fal still answers.
    (node.folder / "answer").unlink()
    calling = asyncio.create_task(start(node, wait=5))
    await until(node.sent)
    calling.cancel()
    await asyncio.wait([calling], timeout=5)
    assert (await jobs.cut_off(other, "a robot", OWNER))["reason"] == "interrupted_job"
    node.now("answer")
    await until(wakes)
