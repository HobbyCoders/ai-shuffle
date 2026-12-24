"""A paid fal job is submitted once and never lost.

The real job store, resolver envelope, wake table and collector run; only the
Node process (which talks to fal) is a fake, one that counts submissions.
"""
import asyncio
import json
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
from app.db import wakeups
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
    for state in (jobs._following, jobs._waiting, jobs._look_now, jobs._submitting):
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


async def test_stop_keeps_the_file_and_leaves_the_chat_alone(fal, monkeypatch):
    note = AsyncMock()
    monkeypatch.setattr(wakeup_service, "announce_note", note)
    output = await start(fal)
    with database.get_db() as conn:
        conn.cursor().execute("INSERT INTO session_stops (session_id, stop_seq, stopped_at) VALUES (%s, 1, NOW())", (SID,))
    fal.finish()
    row = await until(lambda: (r := store.get(output["job"]["job_id"]))["delivered"] and r)
    assert row["status"] == "completed" and wakes() == []
    await until(lambda: note.await_count == 1)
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


# ---- An account on another worker ----

async def test_a_job_on_another_worker_is_collected_from_it(fal, monkeypatch):
    from app.network import generation as peer

    answers = [{"state": "running", "request_id": "req-r"}, ValueError("offline"),
               {"state": "completed", "request_id": "req-r", "result": {"success": True, "output_url": "/api/v1/artifacts/a"}}]
    execute = AsyncMock(return_value={"success": False, "status": "submitted", "job": {"request_id": "req-r"}})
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


# ---- Time limits ----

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
