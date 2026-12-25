"""Every fal.ai job this worker pays for: submit once, store it, collect it.

A fal job can run longer than any tool call may wait, and fal charges for it
whether or not anybody is still listening. So no job belongs to the call that
started it:

* :func:`run` stores a row, submits in an app-level task and stores fal's
  request ID as soon as it is known. The call then waits a bounded time; past
  it, it answers ``submitted`` with the job's details.
* :func:`_follow`, one app-level task per open job, polls with short reads
  until the job ends and its files are saved. Only fal's own answer that the
  job failed ends it as failed; anything else is retried, then left fetchable.
* The end reaches the chat once (``generation_jobs.delivered``): as the result
  of a call that is still waiting, or as a wake that asks the agent to show it
  with ``getGeneration``. A chat the person stopped is not woken; it gets a
  note, and the file is saved all the same. If the chat has moved, its new
  worker gets the ended job (:func:`_forward`, :func:`receive`) and tells it.
  A job that ended before the move goes along in it (:func:`travelling`).
* :func:`resume` picks up after a restart.
* :func:`cut_off` answers a repeated request with the job its first call paid
  for, when that call ended before the chat heard of it. Accepted gap: a stopped
  chat that moves while its job is open and repeats the request on a worker that
  does not run the job buys it again, past the usual price check.
* Accepted gap: an image or audio job through a worker too old to store its jobs
  (:func:`~app.network.generation.keeps_jobs`) may be bought again after a Stop,
  until that worker is updated.

Nothing here ever submits a job again. A job another worker's account ran
(``run_by``) has a row on both: that worker follows fal, this one follows that
worker (``app.network.generation``, operation ``collect``).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from itertools import count
from typing import Optional
from uuid import uuid4
from weakref import WeakValueDictionary

from app.db import generation_jobs as store
from app.db.async_database import run_sync
from fluid.tools.mcp.bundled_server import client_gone, ends_with_client

logger = logging.getLogger(__name__)

#: How long a tool call waits once fal has the job.
WAIT_SECONDS = 240.0
#: How long ``getGeneration`` waits for a job that may be about to end.
FETCH_SECONDS = 20.0
#: Longer than the Node side's own submit limit (tools/providers/shared/fal-queue.ts).
SUBMIT_SECONDS = 170.0
#: Following stops, and the job stays fetchable: a job that never ends or a
#: worker without a usable key, and a finished job that will not come over.
GIVE_UP_SECONDS = 48 * 3600.0
RESULT_GIVE_UP_SECONDS = 3600.0
#: Another worker with no record of a job by then never got it.
NOT_THERE_SECONDS = 600.0
#: Rows of ended jobs are kept this long, or until their chat is deleted.
KEEP_SECONDS = 90 * 86400.0

#: Answers about this worker, the network or fal's load, not about the job.
_NOT_ABOUT_THE_JOB = frozenset({0, 401, 403, 404, 408, 425, 429})
_NEVER_AGAIN = "Do not submit it again: that would be a second paid job."

_tasks: set[asyncio.Task] = set()
_submitting: set[str] = set()
_following: dict[str, asyncio.Task] = {}
_waiting: dict[str, set[asyncio.Future]] = {}
_buying: set[str] = set()  # jobs whose own paid call still waits; ``_waiting`` has free lookups too
_look_now: dict[str, asyncio.Event] = {}
_showing: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()
_node = None


def _spawn(coro, name: str) -> asyncio.Task:
    task = asyncio.create_task(coro, name=name)
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)
    return task


@contextmanager
def _waiter(job_id: str):
    """A call waiting for the job's end. While one is registered the end is
    its to report; if it leaves without doing so, the chat is told instead."""
    end = asyncio.get_running_loop().create_future()
    _waiting.setdefault(job_id, set()).add(end)
    try:
        with ends_with_client():  # a stopped Claude Code CLI: nobody would read the answer
            yield end
    finally:
        _waiting[job_id].discard(end)
        if not _waiting[job_id]:
            del _waiting[job_id]
        if end.done():
            _spawn(_deliver(job_id), f"generation-deliver-{job_id}")  # nothing to do once claimed


def _instance() -> str:
    from app.core.config import settings

    return settings.effective_instance_id


# ─── What the chat reads about a job ─────────────────────────────────────────


def _price_text(row: dict) -> str:
    from app.core.generation_resolver import money_text

    price = row["spec"].get("price") or {}
    if price.get("total") is not None:
        return f"${money_text(price['total'])}"
    rate = price.get("rate") if isinstance(price.get("rate"), dict) else None
    return f"${money_text(rate['amount'])} per {rate.get('unit') or 'unit'}" if rate and rate.get("amount") else "price unknown"


def _links(row: dict) -> list[str]:
    return list((row.get("result") or {}).get("source_urls") or [])


def describe(row: dict) -> dict:
    """The facts about one job, for a tool result."""
    started = row.get("submitted_at") or row["created_at"]
    return {
        "job_id": row["id"], "request_id": row.get("request_id"), "model": row["endpoint"], "kind": row["kind"],
        "tool": row["tool"], "state": row["status"], "price": _price_text(row),
        "submitted_at": datetime.fromtimestamp(started, timezone.utc).isoformat(timespec="seconds"),
        "seconds_so_far": round((row.get("finished_at") or time.time()) - started),
        **({"last_problem": row["error"]} if row["status"] == "running" and row.get("error") else {}),
        **({"file_links": _links(row)} if _links(row) and row["status"] != "completed" else {}),
    }


def message(row: dict) -> str:
    """What is known about a job that has no finished result to show."""
    kind = "3D" if row["kind"] == "3d" else row["kind"]
    facts = f"model {row['endpoint']}, request ID {row.get('request_id') or 'not known yet'}, {_price_text(row)}"
    links = " fal's own links to the finished files: " + ", ".join(_links(row)) if _links(row) else ""
    look = f"getGeneration with job_id \"{row['id']}\" looks again; it is free."
    if row["status"] in store.OPEN and row.get("run_by") and not row.get("request_id"):
        return (f"This {kind} job was sent to the worker holding the account, which has not confirmed it yet ({facts}). It may "
                f"be running and paid for; this app keeps asking and tells this chat what became of it. {look} {_NEVER_AGAIN}")
    if row["status"] in store.OPEN:
        state = (f"fal.ai finished this {kind} job ({facts}), but its file could not be saved here yet "
                 f"({row.get('error')}). The download is being retried.{links}" if links else
                 f"fal.ai accepted this {kind} job and is still working on it ({facts}).")
        return (f"{state} It is already paid for and keeps being collected, also after this turn ends or the app "
                f"restarts. The result comes to this chat by itself when it is done, so tell the user it is running "
                f"and end the turn or do other work; do not poll. {look} {_NEVER_AGAIN}")
    if row["status"] == "gave_up":
        return (f"This {kind} job was submitted and paid for ({facts}), but its result could not be collected: "
                f"{row.get('error')}.{links} {look} {_NEVER_AGAIN}")
    if row["status"] == "unknown":
        from app.core.generation_resolver import DO_NOT_RETRY

        return (f"The {kind} job was sent, but no confirmation came back ({row.get('error')}), so it is not known "
                f"whether it is running or charged ({facts}). It cannot be collected without a request ID; the user "
                f"can look for it at https://fal.ai/dashboard/requests. {DO_NOT_RETRY}")
    return f"fal.ai reported that this {kind} job failed ({facts}): {row.get('error')}"


def message_without_collect(job: dict) -> str:
    """For a worker whose version has no way to collect ``job`` (:func:`describe`)."""
    return (f"fal.ai accepted this job and is still working on it (model {job['model']}, request ID "
            f"{job['request_id'] or 'not known yet'}, {job['price']}). It is already paid for, and the worker holding the account "
            f"saves the file when it is done. Update this worker to have such results come to the chat. {_NEVER_AGAIN}")


#: What the chat shows. The transcript keeps only the start of a long result
#: (``turn_recorder``) and the stored row keeps no order, so these go first.
_SHOWN = ("success", "output_url", "image_url", "video_url", "audio_url", "filename", "mime_type", "file_path")


def _shown_first(output: dict) -> dict:
    return {**{key: output[key] for key in _SHOWN if key in output}, **{k: v for k, v in output.items() if k != "source_urls"}}


def output_of(row: dict) -> dict:
    """A job as the output of the tool that started it."""
    if row["status"] == "completed":
        return _shown_first(row["result"])
    if row["status"] in ("submitting", "running", "gave_up"):
        return {"success": False, "status": "submitted", "job": describe(row), "message": message(row)}
    return {"success": False, "status": row["status"], "job": describe(row), "error": message(row)}


# ─── Submitting ──────────────────────────────────────────────────────────────


def _asked(candidate, prompt: str) -> str:
    """What was asked for, to recognise the same request made again. Its account's
    worker is compared apart (:func:`_account_worker`)."""
    asked = [candidate.kind, {**candidate.choice(), "worker": None}, prompt]
    return hashlib.sha256(json.dumps(asked, sort_keys=True).encode()).hexdigest()


def _account_worker(worker: Optional[str]) -> Optional[str]:
    """The worker that holds a choice's account; None is this one, which is
    "local" until it has a device ID, and a restart may bring that."""
    from app.network import runners

    return None if worker in (None, "", "local") or worker == runners.own_device_id() else worker


async def cut_off(candidate, prompt: str, context) -> Optional[dict]:
    """The answer to a request whose earlier, identical call was paid for but
    cut off (a restart, Stop) before this chat heard of the job: that job. The
    interrupted turn is run again after a restart, and would buy it twice."""
    # Two identical calls at once are both bought: several variations may be wanted, and each was priced and approved.
    if not context.session_id:
        return None
    asked, account = _asked(candidate, prompt), await run_sync(_account_worker, candidate.worker)
    for row in await run_sync(store.untold, context.session_id, asked, context.api_user_id):
        if (row["id"] not in _buying
                and await run_sync(_account_worker, (row["spec"].get("choice") or {}).get("worker")) == account):
            # Asked for again now, by this turn: if that is run again too, the job is still its own (turn_runs_again).
            await run_sync(store.update, row["id"], created_at=time.time())
            answer = await fetch(context, row["id"])
            answer["message"] = " ".join(filter(None, (
                "Nothing new was submitted: this chat already made this exact request, but that call was cut off before it "
                "could answer. This is its job.", answer.get("message"),
                "Make the call again only if the user wants another one.")))
            return answer
    return None


async def _new_row(tool: str, candidate, prompt: str, context, *, raw: bool, job_id=None, requested_by=None,
                   run_by=None) -> dict:
    """The job's row, stored before anything is sent. A call that is over by then
    (cancelled, or its client left) leaves no row and submits nothing."""
    from app.db.wakeups import current_stop_seq

    if client_gone():
        raise asyncio.CancelledError
    job = {
        "id": job_id or str(uuid4()), "instance_id": _instance(), "session_id": context.session_id,
        "api_user_id": context.api_user_id, "chat_mode": context.chat_mode, "requested_by": requested_by, "run_by": run_by,
        "tool": tool, "kind": candidate.kind, "endpoint": candidate.model, "status": "submitting",
        "spec": {"choice": candidate.choice(), "price": candidate.price, "raw": raw, "asked": _asked(candidate, prompt)},
        "stop_seq": await run_sync(current_stop_seq, context.session_id) if context.session_id else 0,
        "created_at": time.time(),
    }
    stored = _spawn(run_sync(store.create, job), f"generation-record-{job['id']}")
    try:
        return await asyncio.shield(stored)
    except asyncio.CancelledError:
        _spawn(_unrecord(stored, job["id"]), f"generation-unrecord-{job['id']}")
        raise


async def _unrecord(stored: asyncio.Task, job_id: str) -> None:
    try:
        await stored
        await run_sync(store.delete, job_id)
    except Exception:  # noqa: BLE001 - a row that stayed is settled as unknown by the next start (resume)
        logger.warning("Generation job %s was not submitted, but its row may remain", job_id, exc_info=True)


async def _keep(job_id: str, **values) -> None:
    """Store a paid job's request ID, through a short database outage too."""
    for pause in (1, 2, 5, 15, 30, 60, 0):
        try:
            await run_sync(store.update, job_id, **values)
            return
        except Exception:  # noqa: BLE001 - losing the ID loses a paid job; it is in the log as well
            if not pause:
                raise
            logger.warning("Generation job %s could not be stored yet", job_id, exc_info=True)
            await asyncio.sleep(pause)


async def _submit(row: dict, submission, node_to_close=None) -> Optional[dict]:
    """Send one job and store what came of it. Runs to its end whatever
    happens to the call. Returns the tool's own answer when nothing was
    submitted, None when the row now tells the rest."""
    job_id = row["id"]
    _submitting.add(job_id)
    try:
        try:
            outcome = await submission()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - the process never started, so nothing left it
            logger.warning("Generation job %s was not submitted: %s", job_id, exc)
            outcome = {"result": {"success": False, "error": f"Nothing was submitted: {exc}"}}
        sent = outcome.get("submitted")
        if sent:
            logger.info("Generation job %s submitted: %s request %s", job_id, sent["endpoint"], sent.get("request_id"))
            # A row settled as unknown in the meantime is open again, with nothing told of its real end.
            await _keep(job_id, status="running", endpoint=sent["endpoint"], request_id=sent.get("request_id"),
                        target=sent.get("target") or {}, submitted_at=time.time(), delivered=False, told=False,
                        finished_at=None, error=None)
            follow(job_id)
            return None
        if outcome.get("submit_unknown"):
            await _settle(job_id, "unknown", error=str(outcome.get("error") or "no answer"))
            return None
        if outcome.get("done"):  # the tool ended with its files in hand
            await _settle(job_id, "completed", result=await _presentable(outcome["done"], row))
            return None
        await run_sync(store.delete, job_id)
        return outcome.get("result") or {"success": False, "error": "Nothing was submitted."}
    finally:
        _submitting.discard(job_id)
        if node_to_close is not None:
            await node_to_close.shutdown()


async def run(node, tool: str, args: dict, *, candidate, prompt: str, context, raw: bool = False, wait: float = WAIT_SECONDS,
              job_id: Optional[str] = None, requested_by: Optional[str] = None, until: Optional[float] = None,
              close_node: bool = False) -> dict:
    """Run one priced and admitted fal job through ``node`` and answer for it.

    ``raw`` keeps the Node tool's own result (the edit tools); otherwise the
    files become chat artifacts. The rest is for a job run for another worker,
    ``requested_by``: its job ID, and the ``time.monotonic()`` to answer by.
    """
    try:
        row = await _new_row(tool, candidate, prompt, context, raw=raw, job_id=job_id, requested_by=requested_by)
    except Exception:  # noqa: BLE001 - a job that cannot be recorded could be lost, so it is not started
        logger.exception("A generation job could not be recorded")
        return {"success": False, "error": "Not started: this job could not be recorded. Nothing was submitted."}

    async def submission():
        outcome = await node.submit(tool, args, SUBMIT_SECONDS)
        ended = outcome.get("result")
        return {"done": ended} if ended and ended.get("success") else outcome

    return await _wait(row, submission, wait, until, node if close_node else None)


async def run_remote(candidate, prompt: str, context) -> dict:
    """The same for a fal account on another worker, which submits and follows it."""
    from app.network import generation as peer

    row = await _new_row("runFalModel", candidate, prompt, context, raw=False, run_by=candidate.worker)

    async def submission():
        try:
            answer = await peer.execute(candidate, prompt, context, job_id=row["id"])
        except peer.Unconfirmed:
            # That worker may have it: it is asked by job ID from here on.
            return {"submitted": {"endpoint": candidate.model}}
        except ValueError as exc:
            return {"result": {"success": False, "error": str(exc)}}
        job = answer.get("job") if isinstance(answer.get("job"), dict) else {}
        if job.get("job_id") == row["id"]:  # stored there, ended or not: it is collected, and checked, from there
            return {"submitted": {"endpoint": candidate.model, "request_id": _text(job.get("request_id"))}}
        return {"result": portable_answer(answer)}

    return await _wait(row, submission, WAIT_SECONDS if context.wait_for_result else 0)


async def _wait(row: dict, submission, wait: float, until: Optional[float] = None, node_to_close=None) -> dict:
    job_id = row["id"]
    _buying.add(job_id)
    try:
        return await _wait_for(job_id, row, submission, wait, until, node_to_close)
    finally:
        _buying.discard(job_id)


async def _wait_for(job_id: str, row: dict, submission, wait: float, until: Optional[float], node_to_close) -> dict:
    with _waiter(job_id) as end:
        refused = await asyncio.shield(_spawn(_submit(row, submission, node_to_close), f"generation-submit-{job_id}"))
        if refused is not None:
            return refused
        if until is not None:
            wait = min(wait, until - time.monotonic())
        if wait > 0:
            await asyncio.wait([end], timeout=wait)
        now = await _show(job_id)
        if now is None:
            return {"success": False, "error": "The chat this job belonged to was deleted."}
        return output_of(now)


async def _show(job_id: str) -> Optional[dict]:
    """The job as the answer of the call that asks, marked as told (and, once
    ended, delivered). A call cancelled here shows nothing: the mark is taken
    back and the end is delivered the other way. One call at a time, so what is
    taken back is never another call's mark."""
    if client_gone():
        raise asyncio.CancelledError  # the ID or the file would be shown to nobody
    lock = _showing.setdefault(job_id, asyncio.Lock())
    await lock.acquire()
    mark = _spawn(run_sync(store.show, job_id), f"generation-show-{job_id}")
    try:
        row = await asyncio.shield(mark)
    except asyncio.CancelledError:
        _spawn(_unshow(mark, job_id, lock), f"generation-unshow-{job_id}")
        raise
    except Exception:
        lock.release()
        raise
    lock.release()
    return row


async def _unshow(mark: asyncio.Task, job_id: str, lock: asyncio.Lock) -> None:
    try:
        before = await mark
        undo = {"told": False} if before and not before["told"] else {}
        if before and not before["delivered"] and before["status"] not in store.OPEN:
            undo["delivered"] = False
        if undo:
            await _keep(job_id, **undo)
    finally:
        lock.release()
    if before and job_id not in _waiting:
        await _deliver(job_id)


# ─── Collecting ──────────────────────────────────────────────────────────────


def follow(job_id: str) -> None:
    """Collect an open job to its end; one follower per job."""
    task = _following.get(job_id)
    if task is None or task.done():
        _look_now[job_id] = asyncio.Event()
        _following[job_id] = _spawn(_follow(job_id), f"generation-collect-{job_id}")


class _Retry(Exception):
    """This look found nothing final. ``limit``: how long such answers may go
    on, if not ``GIVE_UP_SECONDS``."""

    def __init__(self, problem: str, limit: Optional[float] = None):
        super().__init__(problem)
        self.limit = limit


def _pause(row: dict, failures: int) -> float:
    if failures:
        return min(5.0 * 2 ** min(failures - 1, 6), 300.0)
    age = time.time() - (row.get("submitted_at") or row["created_at"])
    return 2.0 if age < 60 else 5.0 if age < 600 else 15.0 if age < 3600 else 60.0


class _Trouble:
    """The failed looks in a row of one follower."""

    def __init__(self):
        self.failures, self.since, self.started = 0, 0.0, time.time()


async def _follow(job_id: str) -> None:
    trouble = _Trouble()
    try:
        while True:
            try:
                pause = await _follow_once(job_id, trouble)
            except Exception:  # noqa: BLE001 - this app's own database: an open row always has a follower
                logger.warning("Generation job %s could not be read or stored; trying again", job_id, exc_info=True)
                pause = _pause({}, 1)
            if pause is None:
                return
            look = _look_now[job_id]
            try:
                await asyncio.wait_for(look.wait(), pause)
            except asyncio.TimeoutError:
                pass
            look.clear()
    finally:
        if _following.get(job_id) is asyncio.current_task():
            _following.pop(job_id, None)
            _look_now.pop(job_id, None)
        if not _following:
            await _close_node()


async def _follow_once(job_id: str, trouble: _Trouble) -> Optional[float]:
    """One look, stored. The seconds until the next, or None when there is none."""
    row = await run_sync(store.get, job_id)
    if row is None or row["status"] != "running":
        return None
    problem = None
    try:
        if await (_look_at_peer(row) if row.get("run_by") else _look_at_fal(row)):
            return None
        trouble.failures = 0
        limit, since = GIVE_UP_SECONDS, trouble.started
        if row.get("error"):
            await run_sync(store.update, job_id, only_from=("running",), error=None)
    except Exception as exc:  # noqa: BLE001 - paid for: only fal's own verdict ends it
        problem = str(exc) or type(exc).__name__
        limit = getattr(exc, "limit", None) or GIVE_UP_SECONDS
        trouble.failures += 1
        if trouble.failures == 1:
            trouble.since = time.time()
        since = trouble.since
        logger.info("Generation job %s: %s (attempt %d)", job_id, problem, trouble.failures)
        await run_sync(store.update, job_id, only_from=("running",), error=problem)
    if time.time() - since > limit:
        await _settle(job_id, "gave_up", error=problem or "fal.ai has not finished it", keep_result=True)
        return None
    return _pause(row, trouble.failures)


def _collector():
    """The Node process that reads jobs. It holds no key: each read carries one."""
    global _node
    if _node is None:
        from app.core.config import settings
        from app.mcp.node_worker import NodeWorker

        _node = NodeWorker(str(settings.effective_tools_dir / "dist" / "worker.js"), env={"FAL_KEY": "", "FAL_API_KEY": ""},
                           cwd=str(settings.effective_workspace_dir))
    return _node


async def _close_node() -> None:
    global _node
    node, _node = _node, None
    if node is not None:
        await node.shutdown()


def _credential(api_user_id: Optional[str]) -> Optional[str]:
    if api_user_id:
        from app.core import fal_credential

        return fal_credential.api_key(api_user_id)
    from app.mcp.ai_tools_sdk import _get_fal_api_key

    return _get_fal_api_key()


async def _read(tool: str, args: dict, timeout: float) -> dict:
    answer = await _collector().call(tool, args, timeout)
    if "ok" not in answer:
        raise _Retry(str(answer.get("error") or "The media worker did not answer."))
    return answer


async def _look_at_fal(row: dict) -> bool:
    """One look at fal's queue. True once the job is settled."""
    key = await run_sync(_credential, row.get("api_user_id"))
    if not key:
        raise _Retry("fal.ai is off or its key is missing on this worker")
    job = {"endpoint": row["endpoint"], "request_id": row["request_id"], "credential": key}
    status = await _read("falJobStatus", job, 80)
    if not status["ok"]:
        raise _Retry(status["error"], RESULT_GIVE_UP_SECONDS if status["http_status"] == 404 else None)
    if status["status"] != "COMPLETED":
        return False
    answer = await _read("falJobResult", {**job, "target": row["target"]}, 720)
    if not answer["ok"]:
        code = answer["http_status"]
        if status.get("error") or 400 <= code < 500 and code not in _NOT_ABOUT_THE_JOB:
            await _settle(row["id"], "failed", error=answer["error"])
            return True
        raise _Retry(answer["error"], RESULT_GIVE_UP_SECONDS)
    output = answer["output"]
    if output.get("download_failed"):
        await run_sync(store.update, row["id"], only_from=("running",), result=output)
        raise _Retry("saving the file failed" if _is_guest(row) else output["error"], RESULT_GIVE_UP_SECONDS)
    if not output.get("success"):  # fal did its part: this app does not understand the result
        fields = ", ".join(map(str, output.get("raw_keys") or [])) or "none"
        await _settle(row["id"], "gave_up", result=output, error=(
            f"fal.ai finished it, but this app found no {row['kind']} file in the result (its fields: {fields})"))
        return True
    await _settle(row["id"], "completed", result=await _presentable(output, row))
    return True


async def _look_at_peer(row: dict) -> bool:
    """One look at the worker that runs the job. True once it is settled."""
    from app.network import generation as peer

    try:
        answer = await peer.collect(row["run_by"], row["id"], row.get("session_id"))
    except ValueError as exc:
        raise _Retry(str(exc)) from None
    state, request_id = answer.get("state"), _text(answer.get("request_id"))
    result, error = _portable(answer.get("result")), _text(answer.get("error"))
    if request_id and request_id != row.get("request_id"):
        await run_sync(store.update, row["id"], only_from=("running",), request_id=request_id)
    if state in store.OPEN:
        if result:  # links to files that worker could not save yet
            await run_sync(store.update, row["id"], only_from=("running",), result=result)
            raise _Retry(error or "that worker could not save the file yet")
        return False
    if state == "completed" and result:
        await _settle(row["id"], "completed", result=result)
    elif state in ("failed", "gave_up", "unknown"):
        await _settle(row["id"], state, error=error, result=result, keep_result=True)
    elif not row.get("request_id") and time.time() - row["created_at"] < NOT_THERE_SECONDS:
        return False  # it may still be pricing the job
    else:
        await _settle(row["id"], "gave_up" if row.get("request_id") else "unknown",
                      error="the worker holding the account has no record of it")
    return True


def _is_guest(row: dict) -> bool:
    return bool(row.get("chat_mode") or row.get("requested_by"))


async def _presentable(output: dict, row: dict) -> dict:
    """The tool's result for this chat. A chat-lane or another worker's chat
    gets artifacts only, never a path on this worker."""
    from app.services.generation_sources import Sources

    if row.get("session_id") and (_is_guest(row) or not row["spec"].get("raw")):
        links = output.get("source_urls")
        output = await run_sync(Sources._artifact_result, output, row["kind"], row["session_id"], not _is_guest(row))
        return {**output, **({"source_urls": links} if links else {})}
    output = dict(output)
    if row["spec"].get("raw"):
        # An edit names the worker whose fal account it billed, as a choice does.
        from app.core.generation_choices import _local_worker

        try:
            output.setdefault("worker", await run_sync(_local_worker))
        except Exception as exc:  # noqa: BLE001 - attribution never fails a paid job
            logger.debug("Generation job %s left unattributed: %s", row["id"], exc)
    return output


async def _settle(job_id: str, status: str, *, error: Optional[str] = None, result: Optional[dict] = None,
                  keep_result: bool = False) -> None:
    """Store how a job ended, once, then hand it to whoever waits for it."""
    values = {"status": status, "error": error, "finished_at": time.time()}
    if result is not None or not keep_result:
        values["result"] = result
    if not await run_sync(store.update, job_id, only_from=store.OPEN, **values):
        return
    logger.info("Generation job %s ended: %s%s", job_id, status, f" ({error})" if error else "")
    for end in _waiting.get(job_id, ()):
        if not end.done():
            end.set_result(None)
    if job_id not in _waiting:
        _spawn(_deliver(job_id), f"generation-deliver-{job_id}")


# ─── Telling the chat ────────────────────────────────────────────────────────


def _wake_prompt(row: dict) -> str:
    kind = "3D" if row["kind"] == "3d" else row["kind"]
    if row["status"] == "completed":
        link = next((row["result"][key] for key in ("output_url", "image_url", "video_url", "audio_url")
                     if row["result"].get(key)), None)
        return (f"[Automatic message: a generation finished] The {kind} job you submitted earlier ({row['endpoint']}) is done "
                f"and saved. Call getGeneration with job_id \"{row['id']}\" to show it here, then tell the user. That is free; "
                "do not generate it again." + (f" Without that tool, show this link: {link}" if link else ""))
    return f"[Automatic message: a generation ended without a result] {message(row)} Tell the user."


async def _deliver(job_id: str) -> None:
    """Bring an ended job to its chat when no call is waiting for it. Once,
    and through any error: nothing else would tell the chat before a restart."""
    for failures in count(1):
        try:
            return await _deliver_once(job_id)
        except Exception:  # noqa: BLE001 - this app's own database, or a locked session row
            logger.warning("Generation job %s could not be brought to its chat; trying again", job_id, exc_info=True)
            await asyncio.sleep(_pause({}, failures))


async def _deliver_once(job_id: str) -> None:
    from app.core import wakeup_service
    from app.core.session_handoff import _owner_now
    from app.core.turn_recorder import _translate_shared
    from app.db import database, session_events, turns, wakeups

    row = await run_sync(store.get, job_id)
    if row is None or row["delivered"] or row["status"] in store.OPEN:
        return
    sid = row.get("session_id")
    session = await run_sync(database.get_session, sid) if sid else None
    if row.get("requested_by") and (session is None or await run_sync(_owner_now, sid)
                                    or not await run_sync(store.take_over, job_id, row["requested_by"])):
        return  # run for another worker, which collects it; unless the chat has moved here
    if session is None:
        if sid:
            await run_sync(store.delete, job_id)  # its chat was deleted; the file stays saved
        return
    if await run_sync(_owner_now, sid):
        await _forward(row)
        return
    if await wakeup_service._stays_stopped(sid) or await run_sync(store.stopped_at, sid, row["stop_seq"]):
        kind = "3D" if row["kind"] == "3d" else row["kind"]
        note = _translate_shared(wakeup_service.note_event(
            f"The {kind} generation you stopped waiting for has finished and is saved. Ask for it to see it."
            if row["status"] == "completed" else
            f"The {kind} generation you stopped waiting for ended without a result: {row.get('error')}",
            reason="generation finished after Stop", source=wakeups.GENERATION_SOURCE + job_id), sid)
        if await run_sync(store.claim_delivery, job_id, None, (sid, note)):
            session_events.notify_session_write(sid, "session_events")
        return
    turn = await run_sync(turns.get_latest_started_turn, sid)
    wake = {
        "id": turns.GENERATION_WAKE + uuid4().hex, "session_id": sid, "prompt": _wake_prompt(row), "fire_at": time.time(),
        "profile_id": session.get("profile_id"), "project_id": session.get("project_id"),
        "reason": "generation finished", "model": ((turn or {}).get("overrides") or {}).get("model"),
        "source": wakeups.GENERATION_SOURCE + job_id, "instance_id": _instance(),
    }
    armed = await run_sync(store.claim_delivery, job_id, wake)
    if armed:
        if row["status"] == "failed":  # nothing was bought; the wake itself says all there is
            await run_sync(store.update, job_id, told=True)
        wakeup_service.arm_persisted(armed)


#: What a job takes along when its chat has moved.
_MOVES = ("id", "session_id", "api_user_id", "chat_mode", "tool", "kind", "endpoint", "request_id", "spec", "status",
          "result", "error", "told", "created_at", "submitted_at", "finished_at")
_ENDED = ("completed", "failed", "gave_up", "unknown")
#: A link that means the same on every worker, unlike ``/api/files/by-path?path=``.
_LINK = re.compile(r"https://\S+|/api/v1/artifacts/\w+(/video\.mp4)?(\?[\w=&%.-]*)?")


def _text(value) -> Optional[str]:
    return value[:2000] if isinstance(value, str) and value else None


def _portable(result) -> Optional[dict]:
    """The part of a job's result that is good on another worker: known fields,
    fal's links and chat artifacts. Never a path. For a result that leaves this
    worker and for one that arrives, which is another worker's word."""
    def link(value):
        return value if isinstance(value, str) and _LINK.fullmatch(value) else None

    def file(item):
        name, mime = _text(item.get("filename")), _text(item.get("mime_type"))
        return {**({"filename": re.split(r"[/\\]", name)[-1]} if name else {}), **({"mime_type": mime} if mime else {})}

    if not isinstance(result, dict):
        return None
    clean = {key: result[key] for key in ("output_url", "image_url", "video_url", "audio_url", "model_url", "thumbnail_url")
             if link(result.get(key))} | file(result)
    if isinstance(result.get("outputs"), list):
        clean["outputs"] = [{"url": link(item.get("url")), **file(item)} for item in result["outputs"] if isinstance(item, dict)]
    if isinstance(result.get("model_urls"), dict):
        clean["model_urls"] = {str(name): url for name, url in result["model_urls"].items() if link(url)}
    if isinstance(result.get("source_urls"), list):
        clean["source_urls"] = [url for url in result["source_urls"] if link(url)]
    if note := _text(result.get("note")):
        clean["note"] = note
    return {**({"success": True} if result.get("success") is True else {}), **clean} or None


def portable_answer(answer):
    """A finished result as another worker answered it at once: data, like a collected one."""
    return _portable(answer) if isinstance(answer, dict) and answer.get("success") else answer


def _portable_spec(spec: dict) -> dict:
    """``spec`` without this worker's paths: an edit's options name its source file."""
    def has_path(value):
        return any(isinstance(part, str) and re.search(r"[/\\]|sha256:", part) and not _LINK.fullmatch(part)
                   for part in (value if isinstance(value, list) else [value]))

    choice = spec.get("choice") if isinstance(spec.get("choice"), dict) else {}
    options = choice.get("options") if isinstance(choice.get("options"), dict) else {}
    price = spec.get("price")
    return {"choice": {**{key: _text(choice.get(key)) for key in ("source", "account", "worker", "model")},
                       "options": {key: value for key, value in options.items() if not has_path(value)}},
            "price": price if isinstance(price, dict) else None, "asked": _text(spec.get("asked"))}


def _moving(row: dict) -> dict:
    """An ended job as it leaves with its chat."""
    job = {**{key: row[key] for key in _MOVES}, "spec": _portable_spec(row["spec"]), "result": _portable(row["result"])}
    if (row["result"] or {}).get("download_failed"):
        job["error"] = "saving the file failed"  # the full text names a folder here
    if row["status"] == "completed" and row["result"].get("file_path") and not row.get("run_by"):
        from app.services.generation_sources import Sources

        try:  # its files travel as the chat's artifacts, not as paths here
            job["result"] = Sources._artifact_result(row["result"], row["kind"], row["session_id"], False)
        except (OSError, KeyError) as exc:
            logger.warning("Generation job %s moves without its file: %s", row["id"], exc)
            job["result"]["note"] = "The saved file is no longer on the worker that made it."
            if _links(row):
                job["result"].setdefault("output_url", _links(row)[0])
    return job


def travelling(session_id: str) -> list[dict]:
    """The ended jobs a chat takes along in its move to another worker."""
    from app.db.base import get_db

    with get_db() as conn:
        rows = store.movable(conn.cursor(), session_id)
    return [_moving(row) for row in rows]


async def _forward(row: dict) -> None:
    """The chat moved to another worker: hand the ended job over to it, however
    long that worker is away, and to the next one if the chat moves on."""
    from app.core.session_handoff import _owner_now
    from app.network import generation as peer

    job, failures = None, 0
    while time.time() - row["finished_at"] < GIVE_UP_SECONDS:
        try:
            job = job or await run_sync(_moving, row)
            owner = await run_sync(_owner_now, row["session_id"])
            if owner is None:  # it came back, or was deleted
                return await _deliver(row["id"])
            await peer.deliver(owner, job)
            # From here on it is that worker's, which may still ask for it.
            await run_sync(store.update, row["id"], delivered=True, requested_by=owner)
            return
        except Exception as exc:  # noqa: BLE001 - that worker, the network or this app's database
            logger.info("Generation job %s could not follow its chat yet: %s", row["id"], exc)
            await asyncio.sleep(min(10.0 * 2 ** min(failures, 5), 300.0))
            failures += 1
    logger.warning("Generation job %s was not handed over: its chat's worker did not take it", row["id"])


def _arrived(job, from_device: str) -> dict:
    """The row of an ended job that comes with its chat from ``from_device``. What
    that worker says is data: only known fields are kept, and never a path."""
    from app.core.generation_resolver import KINDS

    status = job.get("status") if isinstance(job, dict) else None
    if (status not in _ENDED or job.get("kind") not in KINDS or not isinstance(job.get("spec"), dict)
            or not all(isinstance(job.get(key), str) and job[key] for key in ("id", "session_id", "tool", "endpoint"))
            or not all(isinstance(job.get(key), (int, float)) for key in ("created_at", "finished_at"))):
        raise ValueError("Only an ended generation job can be handed over.")
    result, spec, submitted = _portable(job.get("result")), _portable_spec(job["spec"]), job.get("submitted_at")
    if spec["choice"]["worker"] in (None, "", "local"):  # that worker's own account, not this one's
        spec["choice"]["worker"] = from_device
    if status == "completed" and not result:
        raise ValueError("This generation job came without its result.")
    return {
        **{key: job[key] for key in ("id", "session_id", "tool", "kind", "endpoint", "created_at", "finished_at")},
        "status": status, "result": result, "error": _text(job.get("error")), "request_id": _text(job.get("request_id")),
        "spec": spec, "submitted_at": submitted if isinstance(submitted, (int, float)) else None,
        "api_user_id": _text(job.get("api_user_id")), "chat_mode": job.get("chat_mode") is True,
        "told": job.get("told") is True, "instance_id": _instance(), "run_by": from_device}


async def receive(job: dict, from_device: str) -> None:
    """Take over a job that ended after its chat moved here from ``from_device``, and tell the chat."""
    from app.core.session_handoff import _owner_now
    from app.db import database

    row = _arrived(job, from_device)
    if not await run_sync(database.get_session, row["session_id"]) or await run_sync(_owner_now, row["session_id"]):
        raise ValueError("The chat of this generation job is not on this worker.")
    if not await run_sync(lambda: store.adopt(row, from_device, delivered=False)):
        raise ValueError("This generation job belongs to another chat or worker.")
    _spawn(_deliver(row["id"]), f"generation-deliver-{row['id']}")


def arrive(cursor, session_id: str, moved, from_device: str) -> None:
    """In the transaction that accepts a moved chat: store the ended jobs it
    brought (:func:`travelling`). Its last worker already told it of them."""
    for job in moved or []:
        try:
            row = _arrived(job, from_device)
            if row["session_id"] != session_id or not store.adopt(row, from_device, delivered=True, cursor=cursor):
                raise ValueError("This generation job belongs to another chat or worker.")
        except ValueError as exc:  # the chat has moved: one bad job must not keep it from arriving
            logger.warning("A generation job of chat %s did not move with it: %s", session_id, exc)


async def collected(job_id: str, session_id: Optional[str], from_device: str) -> dict:
    """What the worker a job was run for may know about it (operation ``collect``)."""
    from app.core.session_handoff import _owner_now
    from app.db import database

    row = await run_sync(store.get, job_id)
    if row is None or row.get("requested_by") != from_device or row.get("session_id") != session_id:
        return {"state": "absent"}
    if row["status"] == "gave_up" and time.time() - row["finished_at"] > 30:
        row = await look(row, 0)  # it was asked for again
    ended = row["status"] not in store.OPEN
    if ended and await run_sync(database.get_session, session_id) and not await run_sync(_owner_now, session_id):
        _spawn(_deliver(job_id), f"generation-deliver-{job_id}")  # the chat has moved here: it is told here
    elif ended:
        await run_sync(store.claim_delivery, job_id)
    result = row["result"] if row["status"] == "completed" else {"source_urls": _links(row)} if _links(row) else None
    return {"state": row["status"], "request_id": row.get("request_id"), "error": row.get("error"), "result": result}


async def resume() -> None:
    """After a restart: follow this worker's open jobs again and hand over ended ones."""
    try:
        rows = await run_sync(store.unsettled, _instance())
        for row in rows:
            job_id = row["id"]
            if job_id in _submitting or job_id in _following or job_id in _waiting:
                continue
            if row["status"] == "submitting" and not row.get("run_by"):
                await _settle(job_id, "unknown", error="the app stopped while the job was being sent")
            elif row["status"] in store.OPEN:
                await run_sync(store.update, job_id, status="running")
                follow(job_id)
            else:
                _spawn(_deliver(job_id), f"generation-deliver-{job_id}")
        if rows:
            logger.info("Generation jobs after restart: %d to settle", len(rows))
        await run_sync(store.prune, time.time() - KEEP_SECONDS)
    except Exception:  # noqa: BLE001 - never block boot; the rows stay for the next one
        logger.exception("Generation jobs could not be resumed")


# ─── getGeneration ───────────────────────────────────────────────────────────


async def look(row: dict, wait: float) -> dict:
    """The job as it is now, asking fal (or its worker) at once if it is open.
    It counts as shown (:func:`_show`); the marks returned are those before."""
    job_id = row["id"]
    if row["status"] == "gave_up":
        await run_sync(store.update, job_id, only_from=("gave_up",), status="running", delivered=False, finished_at=None)
    elif row["status"] != "running":
        return await _show(job_id) or row
    with _waiter(job_id) as end:
        follow(job_id)
        _look_now[job_id].set()
        await asyncio.wait([end], timeout=wait)
        return await _show(job_id) or row


async def fetch(context, ident: Optional[str] = None, limit: int = 10) -> dict:
    """``getGeneration``: one of this chat's jobs, or its recent ones. Spends nothing."""
    from app.core.generation_resolver import result

    sid = context.session_id
    if not sid:
        return result("refused", error="No chat is attached to this call, so there are no jobs to look up.")

    def mine(row):
        return row is not None and (context.owner or row.get("api_user_id") == context.api_user_id)

    if not ident:
        rows = [row for row in await run_sync(store.for_session, sid, limit) if mine(row)]
        return {"status": "list", "success": True, "jobs": [describe(row) for row in rows],
                "message": ("Newest first. Call again with a job_id to get one's result." if rows
                            else "This chat has no fal.ai jobs.")}
    row = await run_sync(store.find, sid, ident)
    if not mine(row):
        return result("refused", error="This chat has no generation job with that ID. Call getGeneration without an ID to list its "
                      "jobs. A job started before this chat moved here from another worker arrives when it ends.")
    if row["requested_by"]:  # the chat asks here, so it has moved here
        await run_sync(store.take_over, row["id"], row["requested_by"])
    row = await look(row, FETCH_SECONDS)
    # `collected`: an earlier result already showed this chat the charge.
    envelope = {"price": row["spec"].get("price"), "collected": row["told"], "choice": row["spec"].get("choice")}
    job = describe(row)
    if row["delivered"]:
        await _cancel_wake(row)
    if row["status"] == "completed":
        return result("completed", **envelope, result=_shown_first(row["result"]), job=job)
    if row["status"] in (*store.OPEN, "gave_up"):
        return result("submitted", **envelope, message=message(row), job=job)
    return result("failed", **envelope, error=message(row), job=job)


async def _cancel_wake(row: dict) -> None:
    """It was just shown: a wake for it that has not fired yet has nothing to add."""
    from app.core import wakeup_service
    from app.db.wakeups import GENERATION_SOURCE

    await wakeup_service.cancel_session_wakeups_async(row["session_id"], GENERATION_SOURCE + row["id"])
