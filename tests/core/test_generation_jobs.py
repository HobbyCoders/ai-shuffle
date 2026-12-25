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
from unittest.mock import AsyncMock

import pytest

from app.core import generation_jobs as jobs
from app.core import wakeup_service
from app.core.generation_resolver import Candidate, RunContext, outcome
from app.db import database
from app.db import generation_jobs as store
from app.db import turns, wakeups
from app.services.generation_sources import Sources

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

    async def submit(self, tool, args, timeout):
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
    yield fake
    for task in list(jobs._tasks):
        task.cancel()
    await asyncio.gather(*jobs._tasks, return_exceptions=True)
    jobs._showing.clear()
    for state in (jobs._buying, jobs._following, jobs._waiting, jobs._look_now, jobs._submitting):
        state.clear()


async def start(fal, *, wait=0.0, context=OWNER, raw=True, **job):
    return await jobs.run(fal, "imageTo3D", {"image_path": "in.png"}, candidate=PICK, prompt="a robot", context=context, raw=raw,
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

    async def slow(*args):
        await gate.wait()
        return await real(*args)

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
        return await jobs.run(fal, "imageTo3D", {}, candidate=candidate, prompt=prompt, context=context, wait=30)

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
    await jobs._submit(row, lambda: fal.submit("imageTo3D", {}, 1))
    for n in range(60):
        await jobs._new_row("imageTo3D", PICK, f"another {n}", OWNER, raw=True)
    assert (await jobs.cut_off(PICK, "a robot", OWNER))["job"]["request_id"] == "req-1"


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
    await jobs._submit(row, lambda: fal.submit("imageTo3D", {}, 1))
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


async def test_a_request_id_that_arrives_late_reopens_its_settled_row(fal):
    """Another start of the app settled the row while fal was still answering."""
    row = await jobs._new_row("imageTo3D", PICK, "a robot", OWNER, raw=True)

    async def submission():
        await jobs._settle(row["id"], "unknown", error="the app stopped while the job was being sent")
        await until(lambda: store.get(row["id"])["delivered"])
        store.update(row["id"], told=True)
        return await fal.submit("imageTo3D", {}, 1)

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
    notes = [e for e in session_events.get_events(SID, 0) if "stopped waiting for has finished" in json.dumps(e["payload"])]
    assert len(notes) == 1 and len(tries) == 3, "a note that failed to be written does not count as delivered"
    assert (await jobs.fetch(OWNER, row["id"]))["status"] == "completed"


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
    await until(lambda: "key is missing" in (store.get(job_id)["error"] or ""))
    monkeypatch.setattr(jobs, "GIVE_UP_SECONDS", 0.0)
    await until(lambda: store.get(job_id)["status"] == "gave_up")
    monkeypatch.setattr(jobs, "GIVE_UP_SECONDS", 3600.0)
    monkeypatch.setattr(jobs, "_credential", lambda user: "fal-key")
    fal.finish()
    assert (await jobs.fetch(OWNER, job_id))["status"] == "completed" and len(fal.submitted) == 1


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
    output = Sources._artifact_result({"file_path": str(path), "output_url": f"/api/files/by-path?path={path}", "source_urls": [LINK]},
                                      "3d", SID, with_paths)
    assert output["success"] and "larger than" in output["note"]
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
    execute = AsyncMock(side_effect=lambda *a, job_id: {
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


async def test_a_peers_immediate_answer_is_collected_like_any_other(fal, monkeypatch, tmp_path):
    """It is another worker's word, and a cancelled caller must not be the only one who heard it."""
    from app.network import generation as peer

    bad = {"success": True, "file_path": str(tmp_path / "secret"), "model_url": LINK, "output_url": "/api/v1/artifacts/a"}
    monkeypatch.setattr(peer, "execute", AsyncMock(side_effect=lambda *a, job_id: {**bad, "job": {"job_id": job_id}}))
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


# ---- A chat that moves ----

BASE = {"session_id": SID, "tool": "imageTo3D", "kind": "3d", "endpoint": MODEL, "created_at": 1.0}


@pytest.fixture
def moved(monkeypatch):
    """Where the chat runs now, and what was handed to other workers."""
    from app.core import session_handoff
    from app.network import generation as peer

    state = SimpleNamespace(owner=None, sent=[], offline=0)

    async def deliver(owner, job):
        if state.offline:
            state.offline -= 1
            raise ValueError("offline")
        state.sent.append((owner, json.loads(json.dumps(job))))

    real = asyncio.sleep
    monkeypatch.setattr(jobs.asyncio, "sleep", lambda seconds: real(min(seconds, 0.001)))
    monkeypatch.setattr(session_handoff, "_owner_now", lambda sid: state.owner)
    monkeypatch.setattr(peer, "deliver", deliver)
    return state


async def test_a_job_follows_its_chat_without_paths_and_keeps_what_was_told(fal, tmp_path, moved):
    source = str(tmp_path / "in.png")
    pick = replace(PICK, options={"topology": "quad", "image_path": f"{source} sha256:ab", "reference_images": [f"{source} sha256:cd"]})
    output = await jobs.run(fal, "imageTo3D", {}, candidate=pick, prompt="a robot", context=OWNER, raw=True, wait=0)
    moved.owner = "worker-b"
    fal.finish()
    owner, job = await until(lambda: moved.sent and moved.sent[0])
    assert owner == "worker-b" and job["told"] is True and job["result"]["output_url"].startswith("/api/v1/artifacts/")
    assert job["spec"]["choice"]["options"] == {"topology": "quad"} and job["spec"]["choice"]["model"] == MODEL
    assert str(tmp_path) not in json.dumps(job)
    row = await until(lambda: (r := store.get(output["job"]["job_id"]))["delivered"] and r)
    assert row["requested_by"] == "worker-b" and wakes() == []


async def test_a_moved_job_whose_file_is_gone_names_no_path(fal, tmp_path, moved):
    store.create({**BASE, "id": "gone", "instance_id": jobs._instance(), "status": "completed", "spec": {}, "finished_at": time.time(),
                  "result": {"success": True, "file_path": str(tmp_path / "gone.glb"), "filename": "gone.glb", "source_urls": [LINK],
                             "output_url": f"/api/files/by-path?path={tmp_path}/gone.glb"}})
    moved.owner = "worker-b"
    await jobs._deliver("gone")
    result = moved.sent[0][1]["result"]
    assert result["output_url"] == LINK and "no longer" in result["note"] and str(tmp_path) not in json.dumps(moved.sent)


async def test_an_offline_destination_is_tried_past_eight_times_and_the_owner_read_again(fal, moved):
    await start(fal)
    moved.owner, moved.offline = "worker-b", 12
    fal.finish()
    await until(lambda: moved.offline == 2)
    moved.owner = "worker-c"
    await until(lambda: moved.sent)
    assert [owner for owner, _ in moved.sent] == ["worker-c"] and wakes() == []


async def test_a_chat_that_comes_back_is_told_here(fal, moved):
    await start(fal)
    moved.owner, moved.offline = "worker-b", 10 ** 6
    fal.finish()
    await until(lambda: moved.offline < 10 ** 6 - 3)
    moved.owner = None
    assert len(await until(wakes)) == 1 and moved.sent == []


async def test_a_chat_that_moves_to_the_worker_that_ran_its_job_is_told_there(fal):
    fal.fast = True
    await start(fal, wait=5, raw=False, requested_by="worker-b", job_id="job-1")
    await jobs.collected("job-1", SID, "worker-b")
    sent = {**{key: store.get("job-1")[key] for key in jobs._MOVES}, "told": False}
    await jobs.receive(sent, "worker-b")
    assert "job-1" in (await until(wakes))[0]["prompt"]
    await jobs.receive(sent, "worker-b")  # its first reply was lost
    await asyncio.sleep(0.05)
    assert len(wakes()) == 1
    shown = await jobs.fetch(OWNER, "job-1")
    assert shown["status"] == "completed" and shown["collected"] is False and len(fal.submitted) == 1


async def test_a_chat_on_the_worker_that_runs_its_open_job_is_told_there_without_the_other(fal, moved):
    moved.owner = "worker-b"
    answer = await jobs.run(fal, "textTo3D", {}, candidate=PICK, prompt="a robot", context=OWNER, wait=0,
                            requested_by="worker-b", job_id="job-1")
    assert answer["status"] == "submitted" and store.get("job-1")["told"] is False, "that answered a worker, not the chat"
    moved.owner = None  # the chat moves here, and worker-b is never heard from again until much later
    fal.finish()
    assert "job-1" in (await until(wakes))[0]["prompt"] and moved.sent == []
    row = store.get("job-1")
    assert row["delivered"] and row["requested_by"] is None
    assert await jobs.collected("job-1", SID, "worker-b") == {"state": "absent"}
    assert store.take_over("job-1", "worker-b") is False, "decided once, even if it was read before"
    # That worker comes back and hands over what it knows.
    await jobs.receive({**{key: row[key] for key in jobs._MOVES}, "status": "gave_up", "result": None, "told": True}, "worker-b")
    await asyncio.sleep(0.05)
    assert len(wakes()) == 1 and store.get("job-1")["status"] == "completed"
    assert (await jobs.fetch(OWNER, "job-1"))["status"] == "completed" and store.get("job-1")["told"]


async def test_the_other_worker_asking_first_does_not_take_the_end_from_a_chat_that_is_here(fal, moved):
    fal.fast = True
    moved.owner = "worker-b"
    await start(fal, wait=0, raw=False, requested_by="worker-b", job_id="job-1")
    await until(lambda: store.get("job-1")["status"] == "completed")
    store.update("job-1", delivered=False)
    moved.owner = None
    assert (await jobs.collected("job-1", SID, "worker-b"))["state"] == "completed"
    assert len(await until(wakes)) == 1
    await jobs.receive({**{key: store.get("job-1")[key] for key in jobs._MOVES}}, "worker-b")
    await asyncio.sleep(0.05)
    assert len(wakes()) == 1


async def test_a_chat_that_comes_back_brings_the_result_its_first_worker_never_got(fal, moved):
    job = {**BASE, "id": "back", "finished_at": time.time(), "spec": {}}
    store.create({**job, "instance_id": jobs._instance(), "status": "gave_up", "requested_by": "worker-b", "run_by": "worker-b",
                  "delivered": True, "error": "no record"})
    await jobs.receive({**job, "status": "completed", "result": {"success": True, "model_url": LINK}, "told": True}, "worker-b")
    await until(wakes)
    row = store.get("back")
    assert row["status"] == "completed" and row["result"]["model_url"] == LINK and row["error"] is None


async def test_a_large_file_keeps_fals_link_for_a_move_and_never_shows_it(fal, monkeypatch, moved, tmp_path):
    monkeypatch.setattr("app.services.generation_sources.ARTIFACT_BYTES", 3)
    fal.fast = True
    output = await start(fal, wait=5, raw=False)
    assert output["file_path"].endswith("req-1.glb") and "source_urls" not in json.dumps(output)
    job_id = store.for_session(SID)[0]["id"]
    shown = await jobs.fetch(OWNER, job_id)
    assert "source_urls" not in json.dumps(shown) and "file_links" not in json.dumps(shown)
    store.update(job_id, delivered=False)
    moved.owner = "worker-b"
    await jobs._deliver(job_id)
    result = moved.sent[0][1]["result"]
    assert result["output_url"] == LINK and str(tmp_path) not in json.dumps(moved.sent)


@pytest.mark.parametrize("ran_here", [True, False])
@pytest.mark.parametrize("answered", [True, False])
async def test_a_chat_stopped_before_it_moved_here_is_left_alone_until_the_person_writes(fal, moved, ran_here, answered):
    from app.db import session_events

    moved.owner = "worker-b"
    if ran_here:
        await start(fal, raw=False, requested_by="worker-b", job_id="job-1")
    with database.get_db() as conn:
        store.carry_stop(conn.cursor(), SID, time.time() - 5)  # the move
    moved.owner = None
    if answered:
        turns.enqueue_turn(SID, "user", prompt="go on", payload={turns.PERSON_INPUT_KEY: True})
    if ran_here:
        fal.finish()
    else:
        await jobs.receive({**BASE, "id": "job-1", "status": "completed", "finished_at": time.time(), "spec": {},
                            "result": {"success": True, "model_url": LINK}}, "worker-b")
    await until(lambda: store.get("job-1")["delivered"])
    notes = [e for e in session_events.get_events(SID, 0) if "stopped waiting for has finished" in json.dumps(e["payload"])]
    assert (len(wakes()), len(notes)) == ((1, 0) if answered else (0, 1))


async def test_what_another_worker_says_about_a_job_is_only_data(fal, tmp_path, moved, monkeypatch):
    secret = tmp_path / "secret.txt"
    secret.write_text("private")
    copied = []
    monkeypatch.setattr(Sources, "_artifact_result", staticmethod(lambda *args: copied.append(args)))
    bad = {"success": True, "file_path": str(secret), "output_url": f"/api/files/by-path?path={secret}", "image_url": "javascript:x",
           "video_url": "/api/v1/artifacts/../files/by-path?path=x", "model_url": LINK, "filename": f"{tmp_path}/m.glb", "surprise": str(secret),
           "outputs": [{"url": f"/api/files/by-path?path={secret}", "file_path": str(secret), "filename": "m.glb"}]}
    job = {**BASE, "id": "theirs", "status": "completed", "finished_at": time.time(), "result": bad, "delivered": True,
           "spec": {"choice": {"options": {"image_path": str(secret)}}, "raw": True}}
    await jobs.receive(job, "worker-b")
    await until(wakes)
    row = store.get("theirs")
    clean = {"success": True, "model_url": LINK, "filename": "m.glb", "outputs": [{"url": None, "filename": "m.glb"}]}
    assert row["result"] == clean and row["run_by"] == "worker-b"
    assert str(tmp_path) not in json.dumps([row, wakes()], default=str)
    # The same for a job that worker ran for this one, and when the job moves on.
    store.create({**BASE, "id": "ran", "instance_id": jobs._instance(), "status": "running", "spec": {}, "run_by": "worker-b"})
    monkeypatch.setattr("app.network.generation.collect", AsyncMock(return_value={"state": "completed", "result": bad}))
    assert await jobs._look_at_peer(store.get("ran")) and store.get("ran")["result"] == clean
    moved.owner = "worker-c"
    await jobs._forward(store.get("theirs"))
    assert moved.sent[0][1]["result"] == clean and copied == []


async def test_a_job_is_taken_over_only_for_its_own_chat_and_worker(fal, moved):
    job = {**BASE, "id": "mine", "status": "completed", "finished_at": time.time(), "spec": {}, "result": {"success": True}}
    store.create({**job, "instance_id": jobs._instance(), "requested_by": "worker-b", "delivered": True})
    for change, sender in (({"session_id": "other"}, "worker-b"), ({}, "worker-c"), ({"session_id": "nowhere", "id": "new"}, "worker-b"),
                           ({"status": "running"}, "worker-b"), ({"kind": "/etc"}, "worker-b"), ({"result": "x"}, "worker-b")):
        with pytest.raises(ValueError):
            await jobs.receive({**job, **change}, sender)
    moved.owner = "worker-d"
    with pytest.raises(ValueError, match="not on this worker"):
        await jobs.receive({**job, "id": "new"}, "worker-b")
    assert store.get("new") is None and store.get("mine")["requested_by"] == "worker-b" and wakes() == []


# ---- Which account a job was bought with ----

async def test_the_same_request_for_another_workers_account_is_another_job(fal, moved, monkeypatch):
    from app.network import runners

    monkeypatch.setattr(runners, "own_device_id", lambda: None)
    row = await jobs._new_row("imageTo3D", PICK, "a robot", OWNER, raw=True)
    await jobs._submit(row, lambda: fal.submit("imageTo3D", {}, 1))
    other = replace(PICK, worker="worker-b")
    assert await jobs.cut_off(other, "a robot", OWNER) is None
    # A restart brings this worker its device ID: the row, stored as "local", is still its own.
    monkeypatch.setattr(runners, "own_device_id", lambda: "dev_1")
    assert await jobs.cut_off(other, "a robot", OWNER) is None
    assert (await jobs.cut_off(replace(PICK, worker="dev_1"), "a robot", OWNER))["job"]["request_id"] == "req-1"
    # "local" in a job that arrives is the worker it comes from.
    job = {**{key: store.get(row["id"])[key] for key in jobs._MOVES}, "id": "came", "status": "completed", "told": False,
           "finished_at": time.time(), "result": {"success": True, "model_url": LINK}}
    store.delete(row["id"])
    await jobs.receive(job, "worker-b")
    assert await jobs.cut_off(replace(PICK, worker="dev_1"), "a robot", OWNER) is None
    assert (await jobs.cut_off(other, "a robot", OWNER))["status"] == "completed"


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
    await jobs._submit(old, lambda: fal.submit("imageTo3D", {}, 1))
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
    outcome = await asyncio.wait_for(worker.submit("imageTo3D", {}, 0.05), 5)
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
