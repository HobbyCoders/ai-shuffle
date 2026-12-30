"""Local, durable observation of restarts, never a queue of restart commands.

One entry per worker: its latest restart into an update, asked for here or heard
of from another worker (``follow``). Everything a screen shows is derived from the
entries (``_view``), and every worker passes on what it knows (``shared``).

Two entries for one worker are compared by ``_order`` alone, so what is kept does
not depend on which came first, how often, or by whom. ``number`` counts that
worker's restarts and is its own to give (``begin`` there); no clock is compared
with another worker's. An entry goes from waiting to settled to cleared and is
never deleted: a late report would bring it back.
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
# Records saved before ``from_version`` existed cannot tell a failed start from
# a worker that moved on. After this long, a worker running another version
# than the target has moved on as far as this install is concerned.
LEGACY_SETTLE = 24 * 60 * 60
# Saved outcomes, later ones final. Waiting and failed are not saved: they are read off the worker each time.
_RANK = {"skipped": 1, "replaced": 2, "verified": 3, "cleared": 4}
DONE = ("verified", "replaced")


def _path():
    return settings.data_dir / "application-update-progress.json"


def _order(row):
    return row["number"], row["install"], _RANK.get(row.get("status"), 0)


def _saved_status(status, accepted):
    return status if status in _RANK else "skipped" if accepted is False else None


def _entries():
    """{device_id: entry}. A file from before there were entries holds one install: its rows are their workers' number 0.
    A copy (``origin``) in that format is left out: the worker that was asked knows more, and tells."""
    # Under Docker agent isolation the service account owns what atomic_json wrote.
    with _lock, service_files():
        try:
            saved = json.loads(_path().read_text(encoding="utf-8"))
            entries = {}
            for row in [*saved.get("workers", ()), *saved.get("cleared", ())]:
                if "install" not in row:
                    if saved.get("origin"):
                        continue
                    row = {**({"completed_at": saved["completed_at"]} if "completed_at" in saved else {}), **row,
                           "install": str(saved["id"]), "number": 0, "started_at": saved["started_at"] + 0,
                           "all_workers": len(saved["workers"]) > 1}
                    row["status"] = _saved_status(row.get("status"), row.get("accepted"))
                entries[row["device_id"]] = row
            return entries
        except (OSError, ValueError, LookupError, TypeError, AttributeError):
            return {}


def _save(entries):
    # The view is what a worker put back on an earlier version reads.
    cleared = [row for row in entries.values() if row.get("status") == "cleared"]
    atomic_json(_path(), {**(_view(_shown(entries)) or {}), "cleared": cleared})


def _shown(entries):
    return [row for row in entries.values() if row.get("status") != "cleared"]


def prune(known):
    """Forget the workers that are not ``known`` (None: cannot say), or one paired again would bring its old restart back."""
    with _lock:
        entries = _entries()
        kept = {device: row for device, row in entries.items() if known is None or device in known}
        if kept != entries:
            _save(kept)


def _view(rows):
    """Several entries as the one install a screen shows, named after the last one begun."""
    if not rows:
        return None
    last = max(rows, key=lambda row: (row["started_at"], row["install"]))
    rows = sorted(rows, key=lambda row: row["install"] != last["install"])
    refused = [{"device_id": row["device_id"], "device_name": row.get("device_name") or row["device_id"],
                "reason": row.get("message") or row.get("reason") or "Restart not queued"}
               for row in rows if row.get("status") == "skipped"]
    included = [row.get("status") for row in rows if row.get("status") != "skipped"]
    if not included or "error" in included:
        phase, outcome = "error", "failed" if included else "refused"
    elif all(status in DONE for status in included):
        phase, outcome = "complete", "partial" if refused else "complete"
    else:
        phase = outcome = "waiting"
    completed = [row["completed_at"] for row in rows if row.get("completed_at")] if phase == "complete" else []
    return {"id": last.get("shown_as") or last["install"], "started_at": last["started_at"], "phase": phase, "workers": rows,
            "outcome": outcome, "refused_workers": refused, **({"origin": last["origin"]} if last.get("origin") else {}),
            **({"completed_at": max(completed)} if completed else {})}


def _again(row, held):
    """One restart asked for twice, as when pressed on two workers at once, stays the one that was shown: not news twice."""
    if (held and held.get("status") not in ("skipped", "cleared") and row["started_at"] < held.get("completed_at", float("inf"))
            and same_version(held.get("target_version"), row["target_version"])
            and same_version(held.get("from_version"), row["from_version"])):
        row["shown_as"] = held.get("shown_as") or held["install"]
    return row


def load(*, copies=True):
    """``copies``: also what was only heard of from other workers."""
    return _view([row for row in _shown(_entries()) if copies or not row.get("origin")])


def begin(install, rows, *, all_workers=False, number=0, asking=False):
    """Returns each worker's number. ``number``: the lowest it may be, from the worker that asks.
    ``asking``: until the answer is recorded this is kept here only, and a refusal undoes it."""
    with _lock:
        entries, now = _entries(), time.time()
        for row in rows:
            held = entries.get(row["device_id"])
            if held and held["install"] == install:
                continue
            # from_version is present from the start (None until recorded), so an entry
            # without the key is one saved before it existed (moved_on).
            entries[row["device_id"]] = _again({
                "device_id": row["device_id"], "device_name": row["device_name"], "install": install,
                "number": max(held["number"] + 1 if held else 1, number), "started_at": now, "all_workers": all_workers,
                "target_version": row.get("target_version"), "from_version": row.get("from_version"), "accepted": None,
                **({"asking": True, "before": held.get("before") if held and held.get("asking") else held} if asking else {})}, held)
        _save(entries)
        return {row["device_id"]: entries[row["device_id"]]["number"] for row in rows}


def record(install, device_id, *, target_version=None, from_version=None, result=None):
    # Persist the target BEFORE enqueueing. A lost reply must not lose the cohort.
    with _lock:
        entries = _entries()
        row = entries.get(device_id)
        if not row or row["install"] != install:
            return
        row.update({key: value for key, value in (("target_version", target_version), ("from_version", from_version)) if value})
        if result is not None:
            asking, before = row.pop("asking", False), row.pop("before", None)
            refused = result.get("accepted") is False or bool(result.get("deferred"))
            row.update(accepted=result.get("accepted") if isinstance(result.get("accepted"), bool) else None,
                       reason=result.get("reason", ""), number=max(row["number"], result.get("number") or 0),
                       target_version=result.get("version") or row["target_version"])
            if refused and asking:  # nothing starts there: no restart to follow
                entries.pop(device_id)
                entries.update({device_id: before} if before else {})
            elif refused and row.get("status") not in _RANK:
                row["status"] = "skipped"
        _save(entries)


def discard(*installs, workers=()):
    """Nobody is shown these again: an install that never started, or ``workers`` of one that settled.
    Returns the installs of which nothing is left to show."""
    chosen = {(row["device_id"], row["install"]) for row in workers}
    with _lock:
        entries = _entries()
        for device, row in entries.items():
            if row["install"] in installs or (device, row["install"]) in chosen:
                entries[device] = {**{key: row[key] for key in ("device_id", "install", "number", "started_at", "all_workers")},
                                   "status": "cleared"}
        _save(entries)
        return {install for _, install in chosen} - {row["install"] for row in _shown(entries)}


class SharedWorker(BaseModel):
    device_id: str = Field(min_length=1, max_length=200)
    device_name: str = Field(default="", max_length=200)
    # Its entry. A version from before there were entries sends neither.
    install: str | None = Field(default=None, min_length=1, max_length=100)
    number: int | None = Field(default=None, ge=0, le=2**53)
    age: float | None = Field(default=None, ge=0, le=2**40, allow_inf_nan=False)
    completed_age: float | None = Field(default=None, ge=0, le=2**40, allow_inf_nan=False)
    target_version: str | None = Field(default=None, max_length=100)
    from_version: str | None = Field(default=None, max_length=100)
    accepted: bool | None = None
    reason: str = Field(default="", max_length=2000)
    status: Literal["waiting", "verified", "replaced", "skipped", "error", "cleared"] | None = None
    message: str = Field(default="", max_length=2000)


class SharedInstall(BaseModel):
    """Ages, not times: the workers' clocks differ."""
    id: str = Field(min_length=1, max_length=100)
    age: float = Field(ge=0, le=2**40, allow_inf_nan=False)
    complete: bool = False
    workers: list[SharedWorker] = Field(min_length=1, max_length=256)


def shared():
    """What this worker shows, for its peers. A restart asked of one worker alone is
    nobody else's, and one that was not answered yet may never start."""
    now = time.time()
    value = _view([row for row in _shown(_entries()) if row["all_workers"] and (row.get("status") or not row.get("asking"))])

    def age(row, key):
        return max(0, now - row[key]) if row.get(key) else None
    return value and {
        "id": value["id"], "age": age(value, "started_at"), "complete": value["phase"] == "complete",
        "completed_age": age(value, "completed_at"),
        "workers": [{**{key: row.get(key) for key in (
            "device_id", "install", "number", "target_version", "from_version", "accepted", "status")},
                     "age": age(row, "started_at"), "completed_age": age(row, "completed_at"),
                     "device_name": str(row.get("device_name") or "")[:200],
                     "reason": str(row.get("reason") or "")[:2000], "message": str(row.get("message") or "")[:2000]}
                    for row in value["workers"]]}


def cleared():
    """What this worker shows no more, for its peers."""
    return [{key: row[key] for key in ("device_id", "install", "number")} for row in _entries().values()
            if row.get("status") == "cleared" and row["all_workers"]]


def follow(origin, offered, names, *, asked_at, cleared=None, me=None):
    """Take over what ``origin`` shares. ``names`` is what this worker, ``me``, calls each worker there is.

    A version from before there were entries sends no ``cleared`` and no numbers. Its install counts as a
    worker's next restart if it began after the one known here, by its age when it arrives; and when it has
    none any more, what it had said goes, unless that began after it was asked (``asked_at``).
    """
    try:
        install = SharedInstall.model_validate(offered) if offered is not None else None
        heard = [*(install.workers if install else ()),
                 *(SharedWorker.model_validate({**row, "status": "cleared"}) for row in cleared or ())]
    except (ValidationError, TypeError):
        return
    with _lock:
        now, before = time.time(), _entries()
        entries = {device: dict(row) for device, row in before.items() if not names or device in names}
        if offered is None and cleared is None:
            entries = {device: row for device, row in entries.items()
                       if row.get("origin") != origin or row.get("status") in _RANK or row["started_at"] > asked_at}
        for worker in heard:
            held = entries.get(worker.device_id)
            if names and worker.device_id not in names:
                continue
            row = {**worker.model_dump(exclude={"age", "completed_age"}), "all_workers": True, "origin": origin,
                   "started_at": now - (install.age if worker.age is None and install else worker.age or 0),
                   "status": _saved_status(worker.status, worker.accepted),
                   "device_name": names.get(worker.device_id) or (
                       "Another worker" if worker.device_name == "Current worker" else worker.device_name)}
            if worker.completed_age is not None:
                row["completed_at"] = now - worker.completed_age
            if row["number"] is None or not row["install"]:
                row["install"] = install.id if install else ""
                same = held and held["install"] == row["install"]
                if not same and (not install or install.complete or install.age >= STARTUP_TIMEOUT or row["status"]
                                 or not row["target_version"] or (held and (
                                     worker.device_id == me or held["started_at"] >= row["started_at"]))):
                    continue  # history, or older than the restart known here
                row["number"] = held["number"] + (not same) if held else 0
            if held and held["install"] == row["install"]:
                row.update({key: held.get(key) for key in ("started_at", "origin", "shown_as")})
            elif held and worker.device_id == me:
                # This worker knows its own last restart. A higher number is from before its file was lost.
                held["number"] = max(held["number"], row["number"] + 1)
                continue
            if not held or _order(row) > _order(held):
                entries[worker.device_id] = row if held and held["install"] == row["install"] else _again(row, held)
        if entries != before:
            _save(entries)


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


def _judge(target, current):
    """Where a worker that is not done stands, by its live row."""
    age = time.time() - target["started_at"]
    # A duplicate request can be refused while an earlier install succeeds.
    # Verify the running commit before considering that request's receipt;
    # accepting a command is not required to observe its target running.
    if (current.get("online") and current.get("supported")
            and same_version(current.get("running_version"), target.get("target_version"))):
        return {"status": "verified", "message": "Updated and verified", "completed_at": time.time()}
    if replaced(current, target) or moved_on(current, target, age):
        return {"status": "replaced", "message": f"Now runs {current['running_version'][:12]}; nothing left to install"}
    if target.get("accepted") is False:
        return {"status": "skipped", "message": target.get("reason") or "Not queued"}
    if put_back(current, target):
        return {"status": "error", "message": "The update did not finish starting, so this worker went back to "
                                              "its previous version with its data as it was. Download it to try again."}
    if (current.get("error") or age >= STARTUP_TIMEOUT) and superseded(current, target):
        # Only once this install has failed or timed out: while it runs, a
        # newer offer does not end the wait for its restart.
        return {"status": "replaced", "message": f"Update {current['version'][:12]} replaces this one"}
    if current.get("error"):
        return {"status": "error", "message": current["error"]}
    if age >= STARTUP_TIMEOUT:
        return {"status": "error", "message": "Startup not confirmed. Check this worker before retrying."}
    return {"status": "waiting", "message": "Verifying updated version…" if current.get("supported") else "Waiting for startup…"}


def observe(operation, rows):
    if not operation:
        return None
    live = {row["device_id"]: row for row in rows}
    # Once done, a later disconnect cannot restart the celebration.
    workers = [row if row.get("status") in DONE else {**row, **_judge(row, live.get(row["device_id"], {}))}
               for row in operation["workers"]]
    with _lock:
        entries = _entries()
        settled = {row["device_id"]: row for row in workers if row["status"] in DONE and row["device_id"] in entries
                   and row["install"] == entries[row["device_id"]]["install"] and _order(row) > _order(entries[row["device_id"]])}
        if settled:
            _save({**entries, **settled})
    return _view(workers)
