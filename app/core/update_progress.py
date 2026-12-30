"""Local, durable observation of an install, never a queue of restart commands.

The worker an all-worker install was requested on owns its record. The other
workers keep a copy naming that worker in ``origin`` (``shared``, ``follow``), so
their screens show the same install.

Installs overlap: a worker may still be starting when a scheduled restart begins
on another. So a new record never replaces one. Each is kept until all have
settled, and ``_merged`` alone decides what they show together.
"""
import json
import re
import threading
import time
from typing import Literal

from pydantic import BaseModel, Field, ValidationError

from app.core.config import settings
from app.core.application_updates import atomic_json
from app.core.private_storage import service_files

_lock = threading.RLock()
STARTUP_TIMEOUT = 10 * 60
# What a peer reports takes up to a few seconds to arrive, and counts from then:
# installs begun this close together have no order.
SAME_MOMENT = 15
# Records saved before ``from_version`` existed cannot tell a failed start from
# a worker that moved on. After this long, a worker running another version
# than the target has moved on as far as this install is concerned.
LEGACY_SETTLE = 24 * 60 * 60
# Installs forgotten here: a reply a peer sent before it heard must not bring one back.
_discarded = set()


def _path():
    return settings.data_dir / "application-update-progress.json"


def _waits(record):
    return record.get("phase") != "complete"


def _records():
    """The installs that have not settled, this worker's own and then the newest first, and the last one that has."""
    # Under Docker agent isolation the service account owns what atomic_json wrote.
    with _lock, service_files():
        try:
            head = json.loads(_path().read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
    others = head.pop("others", None) if isinstance(head, dict) else None
    return [value for value in (head, *(others if isinstance(others, list) else ()))
            if isinstance(value, dict) and isinstance(value.get("id"), str)
            and isinstance(value.get("started_at"), (int, float)) and isinstance(value.get("workers"), list)]


def _save(records):
    # The first is written as the whole file used to be, for a worker put back on its previous version.
    settled = [record for record in records if not _waits(record)][-1:]
    records = sorted(filter(_waits, records), key=lambda r: (bool(r.get("origin")), -r["started_at"])) + settled
    if records:
        atomic_json(_path(), {**records[0], **({"others": records[1:]} if records[1:] else {})})
    else:
        with service_files():
            _path().unlink(missing_ok=True)


def _merged(records):
    """THE rule for overlapping installs: a worker that is still starting stays, whatever
    began since. Each worker counts by the newest install it did not refuse."""
    waiting = [record for record in records if _waits(record)]
    if len(waiting) < 2:
        return next(iter(waiting or records), None)
    head = waiting[0]
    rows = dict.fromkeys(row["device_id"] for row in head["workers"])
    for record in sorted(waiting, key=lambda r: r["started_at"]):
        for row in record["workers"]:
            if row.get("accepted") is False and (record is not head or rows[row["device_id"]]):
                continue
            rows[row["device_id"]] = {"started_at": record["started_at"], **row,
                                      "install": record["id"], "origin": record.get("origin")}
    return {**head, "workers": [row for row in rows.values() if row], "covers": [record["id"] for record in waiting],
            "all_workers": any(record.get("all_workers") for record in waiting)}


def ids(value):
    """Every install a merged one stands for."""
    return value.get("covers") or [value["id"]]


def load(*, copies=True):
    """The install to show: all that have not settled as one, else the last one. ``copies``: those of peers too."""
    return _merged([record for record in _records() if copies or not record.get("origin")])


def begin(request_id, rows, *, all_workers=False, past=()):
    """``all_workers``: an update of the whole account, even when only one worker needed it.
    ``past``: the workers whose earlier install failed, which the owner moves past with this one."""
    # from_version is present from the start (None until recorded), so a record
    # without the key is one saved before it existed (moved_on).
    value = {"id": request_id, "started_at": time.time(), "phase": "waiting", "all_workers": all_workers, "workers": [
        {"device_id": row["device_id"], "device_name": row["device_name"],
         "target_version": None, "from_version": None, "accepted": None} for row in rows
    ]}
    with _lock:
        waiting = [{**record, "workers": [row for row in record["workers"] if row["device_id"] not in past]}
                   for record in _records() if _waits(record)]
        _save([*(record for record in waiting if any(row.get("accepted") is not False for row in record["workers"])), value])


def discard(*request_ids):
    """Forget an operation that never started any install (every worker busy),
    or a failed one the owner moved past by asking for a new check."""
    with _lock:
        _discarded.update(request_ids)
        records = _records()
        kept = [record for record in records if not set(ids(record)) & set(request_ids)]
        if kept != records:
            _save(kept)


class SharedWorker(BaseModel):
    device_id: str = Field(min_length=1, max_length=200)
    device_name: str = Field(max_length=200)
    target_version: str | None = Field(default=None, max_length=100)
    from_version: str | None = Field(default=None, max_length=100)
    accepted: bool | None = None
    # When it began, if that was an earlier install than the one it is shared with.
    age: float | None = Field(default=None, ge=0, le=2**40, allow_inf_nan=False)
    reason: str = Field(default="", max_length=2000)
    status: Literal["waiting", "verified", "replaced", "skipped", "error"] | None = None
    message: str = Field(default="", max_length=2000)


class SharedInstall(BaseModel):
    """Ages, not times: the workers' clocks differ."""
    id: str = Field(min_length=1, max_length=100)
    age: float = Field(ge=0, le=2**40, allow_inf_nan=False)
    complete: bool = False
    completed_age: float | None = Field(default=None, ge=0, le=2**40, allow_inf_nan=False)
    workers: list[SharedWorker] = Field(min_length=1, max_length=256)


def shared():
    """This worker's own all-worker installs, as one, for its peers to show. None when
    it has none: a copy of a peer's is that peer's to share, and an install asked
    of this worker alone is nobody else's. One that only one worker needed is
    still shared: the others show who they wait for."""
    value = _merged([record for record in _records() if not record.get("origin") and record["workers"]
                     and record.get("all_workers", len(record["workers"]) > 1)])  # records saved before the key
    if not value:
        return None
    now = time.time()
    completed = value.get("completed_at")
    return {"id": value["id"], "age": max(0, now - value["started_at"]), "complete": not _waits(value),
            "completed_age": max(0, now - completed) if isinstance(completed, (int, float)) else None,
            "workers": [{**{key: row.get(key) for key in ("device_id", "target_version", "from_version", "accepted", "status")},
                         "age": max(0, now - row["started_at"]) if "started_at" in row else None,
                         "device_name": str(row.get("device_name") or "")[:200],
                         "reason": str(row.get("reason") or "")[:2000], "message": str(row.get("message") or "")[:2000]}
                        for row in value["workers"]]}


def _over(install, started_at, records):
    """Whether the install that settled here last already answers for all a peer's new one is about."""
    devices = {row.device_id for row in install.workers if row.accepted is not False}
    return any(not _waits(record) and started_at <= record["started_at"] + SAME_MOMENT
               and devices <= {row["device_id"] for row in record["workers"]} for record in records)


def follow(origin, offered, names, *, asked_at):
    """Keep this worker's copy in step with the install its ``origin`` reports.

    ``offered`` is that worker's ``shared()``, ``names`` what this worker calls
    each device, ``asked_at`` when the report was requested. A copy is dropped once
    its origin no longer has it, and one settled here stays settled.
    """
    with _lock:
        records = _records()
        held = next((record for record in records if record.get("origin") == origin and _waits(record)), None)
        if held and held.get("followed_at", 0) > asked_at:
            return  # asked for before that one was known here
        rest = [record for record in records if record is not held]
        if offered is None:
            if held:
                _save(rest)
            return
        try:
            install = SharedInstall.model_validate(offered)
        except ValidationError:
            return
        now = time.time()
        same = held if held and held["id"] == install.id else None
        started_at = same["started_at"] if same else now - install.age
        if install.id in _discarded or any(install.id in ids(record) for record in rest) or (not same and (
                install.complete or install.age >= STARTUP_TIMEOUT or _over(install, started_at, rest))):
            return  # history
        value = {"id": install.id, "started_at": started_at, "phase": "waiting", "origin": origin,
                 "followed_at": same.get("followed_at", now) if same else now, "workers": []}
        before = {row["device_id"]: row for row in same["workers"]} if same else {}
        for row in install.workers:
            target = row.model_dump(exclude={"age"} if install.complete else {"age", "status", "message"})
            target["device_name"] = names.get(row.device_id) or (
                "Another worker" if row.device_name == "Current worker" else row.device_name)
            earlier = before.get(row.device_id, {})
            if row.age is not None:
                target["started_at"] = earlier.get("started_at", now - row.age)
            if earlier.get("accepted") is False and row.accepted is not False:
                # Refused after its reply (a stop that failed): seen here first.
                target.update(accepted=False, reason=earlier.get("reason", ""))
            value["workers"].append(target)
        if install.complete:
            value["phase"] = "complete"
            if install.completed_age is not None:
                value["completed_at"] = now - install.completed_age
        if value != held:
            _save([*rest, value])


def record(request_id, device_id, *, target_version=None, from_version=None, result=None):
    # Persist the target BEFORE enqueueing. A lost reply must not lose the cohort.
    with _lock:
        records = _records()
        value = next((record for record in records if record["id"] == request_id), None)
        if not value:
            return
        for row in value["workers"]:
            if row["device_id"] != device_id:
                continue
            if target_version:
                row["target_version"] = target_version
            if from_version:
                row["from_version"] = from_version
            if result is not None:
                row["accepted"] = result.get("accepted") if isinstance(result.get("accepted"), bool) else None
                row["reason"] = result.get("reason", "")
                if result.get("version"):
                    row["target_version"] = result["version"]
        _save(records)


def _commit(value):
    return isinstance(value, str) and re.fullmatch(r"[a-f0-9]{7,64}", value) is not None


def same_version(running, target):
    # Desktop displays a 12-character commit, while containers use the full SHA.
    return (_commit(running) and _commit(target)
            and (running.startswith(target) or target.startswith(running)))


def replaced(current, target):
    """The worker now runs a third version: installed another way (an installer,
    a new image, a later update), so this install has nothing left to do.

    Needs the version it ran when the install began; without it a failed start
    (still on the old version) cannot be told apart, so the error stands.
    """
    running, before = current.get("running_version"), target.get("from_version")
    return (bool(current.get("online") and current.get("supported")) and _commit(running) and _commit(before)
            and not same_version(running, before) and not same_version(running, target.get("target_version")))


def superseded(current, target):
    """The worker offers, downloads or has staged a different update: a failed
    install of the old target has nothing left to do, and its error must not
    hide the newer update's own button state."""
    offered = current.get("version")
    return (bool(current.get("online") and current.get("supported"))
            and current.get("phase") in ("available", "downloading", "ready")
            and _commit(offered) and _commit(target.get("target_version"))
            and not same_version(offered, target.get("target_version")))


def moved_on(current, target, age):
    """A record saved before ``from_version`` existed, settled long ago, on a
    worker that runs another version than its target. A current record whose
    starting version was unknown keeps its error: that may be a failed start."""
    running = current.get("running_version")
    return (age >= LEGACY_SETTLE and "from_version" not in target
            and bool(current.get("online") and current.get("supported")) and _commit(running)
            and _commit(target.get("target_version")) and not same_version(running, target["target_version"]))


def put_back(current, target):
    """A desktop back on its previous version, offering this install's target
    again because its first start did not finish (``retry_start``). The
    install is over; waiting longer would only hold the next request back."""
    return (bool(current.get("online") and current.get("retry_start") is True)
            and same_version(current.get("version"), target.get("target_version"))
            and not same_version(current.get("running_version"), target.get("target_version")))


def _with_outcome(operation):
    """Add truthful display semantics without changing the legacy progress phase."""
    if not operation:
        return None
    workers = operation["workers"]
    refused = [{"device_id": row["device_id"], "device_name": row.get("device_name") or row["device_id"],
                "reason": row.get("message") or row.get("reason") or "Restart not queued"}
               for row in workers if row.get("status") == "skipped"]
    if workers and len(refused) == len(workers):
        outcome = "refused"
    elif operation["phase"] == "complete":
        outcome = "partial" if refused else "complete"
    else:
        outcome = "failed" if operation["phase"] == "error" else "waiting"
    return {**operation, "outcome": outcome, "refused_workers": refused}


def _runs_target(current, target):
    return (bool(current.get("online") and current.get("supported"))
            and same_version(current.get("running_version"), target.get("target_version")))


def _settle(value):
    """Keep it in place of the installs it stands for, unless they were discarded meanwhile."""
    with _lock:
        records = _records()
        kept = [record for record in records if record["id"] not in ids(value)]
        if len(kept) < len(records):
            _save([*kept, value])
    return value


def observe(operation, rows):
    if not operation:
        return None
    # Once complete, a later disconnect cannot restart the celebration.
    live = {row["device_id"]: row for row in rows}
    if operation["phase"] == "complete":
        # One that did not take part, or whose own restart was not heard of yet, may have it since.
        since = [{**row, "status": "verified", "message": "Updated and verified"}
                 if row.get("status") == "skipped" and _runs_target(live.get(row["device_id"], {}), row) else row
                 for row in operation["workers"]]
        return _with_outcome(operation if since == operation["workers"] else _settle({**operation, "workers": since}))
    workers = []
    for target in operation["workers"]:
        current = live.get(target["device_id"], {})
        worker = dict(target)
        age = time.time() - target.get("started_at", operation["started_at"])
        # A duplicate request can be refused while an earlier install succeeds.
        # Verify the running commit before considering that request's receipt;
        # accepting a command is not required to observe its target running.
        if _runs_target(current, target):
            worker.update(status="verified", message="Updated and verified")
        elif replaced(current, target) or moved_on(current, target, age):
            worker.update(status="replaced", message=f"Now runs {current['running_version'][:12]}; nothing left to install")
        elif put_back(current, target):
            worker.update(status="error", message="The update did not finish starting, so this worker went back to "
                                                  "its previous version with its data as it was. Download it to try again.")
        elif target["accepted"] is False:
            worker.update(status="skipped", message=target.get("reason") or "Not queued")
        elif (current.get("error") or age >= STARTUP_TIMEOUT) and superseded(current, target):
            # Only once this install has failed or timed out: while it runs, a
            # newer offer does not end the wait for its restart.
            worker.update(status="replaced", message=f"Update {current['version'][:12]} replaces this one")
        elif current.get("error"):
            worker.update(status="error", message=current["error"])
        elif age >= STARTUP_TIMEOUT:
            worker.update(status="error", message="Startup not confirmed. Check this worker before retrying.")
        else:
            worker.update(status="waiting", message=("Verifying updated version…" if current.get("supported")
                                                      else "Waiting for startup…"))
        workers.append(worker)
    included = [worker for worker in workers if worker["status"] != "skipped"]
    if included and all(worker["status"] in ("verified", "replaced") for worker in included):
        phase = "complete"
    elif not included or any(worker["status"] == "error" for worker in included):
        phase = "error"
    else:
        phase = "waiting"
    result = _with_outcome({**operation, "phase": phase, "workers": workers})
    if phase == "complete":
        # The UI only celebrates a recent completion, never one replayed from
        # history into a fresh browser, and never one this install did not make.
        if any(worker["status"] == "verified" for worker in included):
            result["completed_at"] = time.time()
        _settle(result)
    return result
