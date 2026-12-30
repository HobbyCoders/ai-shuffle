"""Local, durable observation of an install, never a queue of restart commands.

The worker an all-worker install was requested on owns its record. The other
workers keep a copy naming that worker in ``origin`` (``shared``, ``follow``), so
their screens show the same install.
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
# Installs begun this close together have no order: what a peer reports takes up
# to a few seconds to arrive, and counts from then.
SAME_MOMENT = 15
# Records saved before ``from_version`` existed cannot tell a failed start from
# a worker that moved on. After this long, a worker running another version
# than the target has moved on as far as this install is concerned.
LEGACY_SETTLE = 24 * 60 * 60
# Installs forgotten here: a reply a peer sent before it heard must not bring one back.
_discarded = set()


def _path():
    return settings.data_dir / "application-update-progress.json"


def load():
    # Under Docker agent isolation the service account owns what atomic_json wrote.
    with _lock, service_files():
        try:
            value = json.loads(_path().read_text(encoding="utf-8"))
            if (isinstance(value, dict) and isinstance(value.get("id"), str)
                    and isinstance(value.get("started_at"), (int, float))
                    and isinstance(value.get("workers"), list)):
                return value
        except (OSError, ValueError):
            pass
    return None


def begin(request_id, rows, *, all_workers=False):
    """``all_workers``: an update of the whole account, even when only one worker needed it."""
    # from_version is present from the start (None until recorded), so a record
    # without the key is one saved before it existed (moved_on).
    value = {"id": request_id, "started_at": time.time(), "phase": "waiting", "all_workers": all_workers, "workers": [
        {"device_id": row["device_id"], "device_name": row["device_name"],
         "target_version": None, "from_version": None, "accepted": None} for row in rows
    ]}
    with _lock:
        atomic_json(_path(), value)


def _forget():
    with service_files():
        _path().unlink(missing_ok=True)


def discard(request_id, before=None):
    """Forget an operation that never started any install (every worker busy),
    or a failed one the owner moved past by asking for a new check. ``before``:
    the record it had replaced, put back."""
    with _lock:
        _discarded.add(request_id)
        value = load()
        if value and value["id"] == request_id:
            if before:
                atomic_json(_path(), before)
            else:
                _forget()


class SharedWorker(BaseModel):
    device_id: str = Field(min_length=1, max_length=200)
    device_name: str = Field(max_length=200)
    target_version: str | None = Field(default=None, max_length=100)
    from_version: str | None = Field(default=None, max_length=100)
    accepted: bool | None = None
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


def shared(value):
    """This worker's own all-worker install, for its peers to show. None when it
    has none: a copy of a peer's is that peer's to share, and an install asked
    of this worker alone is nobody else's. One that only one worker needed is
    still shared: the others show who they wait for."""
    if not value or value.get("origin") or not value["workers"]:
        return None
    if not value.get("all_workers", len(value["workers"]) > 1):  # records saved before the key
        return None
    now = time.time()
    completed = value.get("completed_at")
    return {"id": value["id"], "age": max(0, now - value["started_at"]), "complete": value.get("phase") == "complete",
            "completed_age": max(0, now - completed) if isinstance(completed, (int, float)) else None,
            "workers": [{**{key: row.get(key) for key in ("device_id", "target_version", "from_version", "accepted", "status")},
                         "device_name": str(row.get("device_name") or "")[:200],
                         "reason": str(row.get("reason") or "")[:2000], "message": str(row.get("message") or "")[:2000]}
                        for row in value["workers"]]}


def _stays(held, install, started_at):
    """Whether the install known here is kept over a peer's: the newest wins. Of two
    begun in the same moment each worker keeps its own, or both would take the
    other's and lose both. Once its own is complete it shows the other one,
    if that still waits for a worker its own did not have."""
    slack = 0 if held.get("origin") else SAME_MOMENT
    if slack and held.get("phase") == "complete" and (
            {row.device_id for row in install.workers} - {row["device_id"] for row in held["workers"]}):
        slack = -SAME_MOMENT
    return held["started_at"] + slack >= started_at


def follow(origin, offered, names, *, asked_at):
    """Keep this worker's copy in step with the install its ``origin`` reports.

    ``offered`` is that worker's ``shared()``, ``names`` what this worker calls
    each device, ``asked_at`` when the report was requested. The newest install
    wins (``_stays``). A copy is dropped once its origin no longer has it, and one settled
    here stays settled.
    """
    with _lock:
        held = load()
        if offered is None:
            if (held and held.get("origin") == origin and held.get("phase") != "complete"
                    and held.get("followed_at", 0) <= asked_at):
                _forget()
            return
        try:
            install = SharedInstall.model_validate(offered)
        except ValidationError:
            return
        if install.id in _discarded:
            return
        now = time.time()
        value = {"id": install.id, "started_at": now - install.age, "phase": "waiting", "origin": origin,
                 "followed_at": now, "workers": []}
        before = {}
        if held and held["id"] == install.id:
            if held.get("origin") != origin or held.get("phase") == "complete":
                return
            value.update(started_at=held["started_at"], followed_at=held.get("followed_at", now))
            before = {row["device_id"]: row for row in held["workers"]}
        elif install.complete or install.age >= STARTUP_TIMEOUT or (held and _stays(held, install, value["started_at"])):
            return  # history, or older than the install known here
        for row in install.workers:
            target = row.model_dump(exclude=None if install.complete else {"status", "message"})
            target["device_name"] = names.get(row.device_id) or (
                "Another worker" if row.device_name == "Current worker" else row.device_name)
            known = before.get(row.device_id, {})
            if known.get("accepted") is False and row.accepted is not False:
                # Refused after its reply (a stop that failed): seen here first.
                target.update(accepted=False, reason=known.get("reason", ""))
            value["workers"].append(target)
        if install.complete:
            value["phase"] = "complete"
            if install.completed_age is not None:
                value["completed_at"] = now - install.completed_age
        if value != held:
            atomic_json(_path(), value)


def record(request_id, device_id, *, target_version=None, from_version=None, result=None):
    # Persist the target BEFORE enqueueing. A lost reply must not lose the cohort.
    with _lock:
        value = load()
        if not value or value["id"] != request_id:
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
        atomic_json(_path(), value)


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


def observe(operation, rows):
    if not operation:
        return None
    # Once complete, a later disconnect cannot restart the celebration.
    if operation["phase"] == "complete":
        return _with_outcome(operation)
    live = {row["device_id"]: row for row in rows}
    age = time.time() - operation["started_at"]
    workers = []
    for target in operation["workers"]:
        current = live.get(target["device_id"], {})
        worker = dict(target)
        # A duplicate request can be refused while an earlier install succeeds.
        # Verify the running commit before considering that request's receipt;
        # accepting a command is not required to observe its target running.
        if (current.get("online") and current.get("supported")
                and same_version(current.get("running_version"), target.get("target_version"))):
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
        else:
            worker.update(status="waiting", message=("Verifying updated version…" if current.get("supported")
                                                      else "Waiting for startup…"))
        workers.append(worker)
    included = [worker for worker in workers if worker["status"] != "skipped"]
    if included and all(worker["status"] in ("verified", "replaced") for worker in included):
        phase = "complete"
    elif not included or any(worker["status"] == "error" for worker in included):
        phase = "error"
    elif age >= STARTUP_TIMEOUT:
        phase = "error"
        for worker in included:
            if worker["status"] == "waiting":
                worker.update(status="error", message="Startup not confirmed. Check this worker before retrying.")
    else:
        phase = "waiting"
    result = _with_outcome({**operation, "phase": phase, "workers": workers})
    if phase == "complete":
        # The UI only celebrates a recent completion, never one replayed from
        # history into a fresh browser, and never one this install did not make.
        if any(worker["status"] == "verified" for worker in included):
            result["completed_at"] = time.time()
        with _lock:
            current = load()
            if current and current["id"] == operation["id"]:
                atomic_json(_path(), result)
    return result
