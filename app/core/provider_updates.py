"""Claude Code and Antigravity updates as part of a worker's update status.

The update button updates everything a worker is behind on. This module turns
what the vendor checks found (cli_update_check.py) and the two install jobs
into one short list per worker, and starts those jobs. Each worker only ever
updates its own CLIs; peers are asked through update_workers.py.
"""
from __future__ import annotations

import asyncio
import logging
import os
import time
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field, ValidationError

from app.core import cli_update_check
from app.db.async_database import run_sync

logger = logging.getLogger(__name__)

# A CLI probe can take seconds on a busy machine; a worker's update status is
# read by peers with a 3 s budget and must not miss it because of one.
STATUS_WAIT_SECONDS = 1.0
# A finished update stays listed this long, so every open window can say so.
UPDATED_SECONDS = 10 * 60
MAX_ROWS = 8
# How long one ``agy --version`` answer stands while the status is polled.
VERSION_SECONDS = 60

_last: list[dict[str, Any]] = []
_reading: asyncio.Task[None] | None = None
_checking: asyncio.Task[None] | None = None
# cli_update_check.answers() as the reading in ``_last`` found it.
_read_answers = 0
# A start that was refused before any job began: {provider: (when, why)}.
_refused: dict[str, tuple[float, str]] = {}
_agy_version: tuple[tuple[str, int], float, str] | None = None


class ProviderUpdate(BaseModel):
    provider: Literal["claude", "antigravity"]
    installed_version: str | None = Field(default=None, max_length=100)
    latest_version: str | None = Field(default=None, max_length=100)
    # available: found, not started. failed: tried, and still behind.
    state: Literal["available", "updating", "updated", "failed"]
    message: str | None = Field(default=None, max_length=500)


def safe_rows(value: object) -> list[dict[str, Any]]:
    """A peer's list, reduced to known fields; malformed entries are dropped."""
    rows = []
    for item in value[:MAX_ROWS] if isinstance(value, list) else ():
        try:
            row = ProviderUpdate.model_validate(item)
        except ValidationError:
            continue
        rows.append({**row.model_dump(), "name": cli_update_check.NAMES[row.provider]})
    return rows


def outstanding(row: dict[str, Any], *states: str) -> list[dict[str, Any]]:
    """A worker row's provider updates in ``states`` (default: those a click would start)."""
    return [item for item in row.get("providers") or () if item["state"] in (states or ("available", "failed"))]


async def _installed_antigravity(binary: str) -> str | None:
    """``agy --version``, kept briefly per installed file: the status is polled."""
    global _agy_version
    from app.core import antigravity
    try:
        key = (binary, os.stat(binary).st_mtime_ns)
    except OSError:
        return await antigravity.binary_version(binary)
    if _agy_version and _agy_version[0] == key and time.monotonic() < _agy_version[1]:
        return _agy_version[2]
    version = await antigravity.binary_version(binary)
    if version:
        _agy_version = (key, time.monotonic() + VERSION_SECONDS, version)
    return version


async def found() -> list[dict[str, Any]]:
    """The newer versions the checks found, minus those installed since."""
    from app.core import antigravity
    updates = await run_sync(cli_update_check.available)
    if any(update["provider"] == cli_update_check.ANTIGRAVITY for update in updates):
        # agy may have been updated or removed outside the app since the check.
        binary, _ = await run_sync(antigravity.locate_binary)
        installed = await _installed_antigravity(binary) if binary else None
        if installed:
            await run_sync(cli_update_check.latest_version, cli_update_check.ANTIGRAVITY, installed)
        elif not binary:
            await run_sync(cli_update_check.forget, cli_update_check.ANTIGRAVITY)
        updates = await run_sync(cli_update_check.available)
    return updates


def _epoch(value: object) -> float:
    if isinstance(value, (int, float)):
        return float(value)
    try:
        return datetime.fromisoformat(str(value)).timestamp() if value else 0.0
    except ValueError:
        return 0.0


def _job(provider: str) -> dict[str, Any] | None:
    """The provider's last install or update job, as ``{state, kind, finished, message}``."""
    from app.core import antigravity, claude_cli_install
    job = claude_cli_install.last_job() if provider == cli_update_check.CLAUDE else antigravity.last_job()
    if not job or job["state"] not in ("running", "succeeded", "failed") or job["kind"] == "remove":
        return None
    return {**job, "finished": _epoch(job.get("finished_at"))}


async def _read() -> list[dict[str, Any]]:
    updates = {update["provider"]: update for update in await found()}
    rows = []
    for provider, name in cli_update_check.NAMES.items():
        update, job = updates.get(provider), _job(provider)
        state, message = "available", None
        if job and job["state"] == "running":
            state = "updating"
        elif update:
            # A check newer than the failure starts over: the owner asked again.
            checked = cli_update_check.checked_at(provider)
            refused_at, refusal = _refused.get(provider, (0.0, ""))
            if job and job["state"] == "failed" and job["finished"] >= checked:
                state, message = "failed", job.get("message")
            elif refusal and refused_at >= checked:
                state, message = "failed", refusal
        elif (job and job["state"] == "succeeded" and job["kind"] == "update"
              and time.time() - job["finished"] < UPDATED_SECONDS):
            state, message = "updated", job.get("message")
        else:
            continue
        rows.append({"provider": provider, "name": name, "state": state,
                     "installed_version": (update or {}).get("installed_version"),
                     "latest_version": (update or {}).get("latest_version"),
                     "message": str(message)[:500] if message else None})
    return rows


async def _publish() -> None:
    """Keep the reading whenever it lands, also after its caller stopped waiting."""
    global _last, _read_answers
    answers = cli_update_check.answers()
    try:
        _last = await _read()
    except Exception as exc:  # noqa: BLE001 — an unreadable CLI must not hide the app's own update.
        logger.warning("Provider updates: status unavailable (%s)", type(exc).__name__)
        _last = []
    _read_answers = answers


def running() -> list[str]:
    """Providers whose install, update or removal runs here now: a restart would cut it off."""
    from app.core import antigravity, claude_cli_install
    jobs = {cli_update_check.CLAUDE: claude_cli_install.last_job(), cli_update_check.ANTIGRAVITY: antigravity.last_job()}
    return [cli_update_check.NAMES[provider] for provider, job in jobs.items() if job and job["state"] == "running"]


def checking() -> bool:
    """Whether a vendor is still being asked, or its answer is not in ``_last`` yet:
    until then an empty list does not mean "no update"."""
    return ((_checking is not None and not _checking.done()) or cli_update_check.checking()
            or _read_answers != cli_update_check.answers())


def _idle() -> bool:
    return not cli_update_check.pending() and not any(map(_job, cli_update_check.NAMES))


async def status(*, for_peer: bool = False) -> list[dict[str, Any]]:
    """This worker's provider updates. Never raises and never waits long: a
    slow probe answers with the previous reading and lands in the next one."""
    return (await report(for_peer=for_peer))["providers"]


async def report(*, for_peer: bool = False) -> dict[str, Any]:
    """The status fields of a worker row: its provider updates, and whether
    they may still change because a check has not been read yet."""
    global _last, _reading, _read_answers
    answers = cli_update_check.answers()  # before looking: a check may end meanwhile
    if _idle():
        _last, _read_answers = [], answers
    else:
        if _reading is None or _reading.done():
            _reading = asyncio.ensure_future(_publish())
        await asyncio.wait({_reading}, timeout=STATUS_WAIT_SECONDS)
    # Taken together: a reading may land while the peer view is prepared.
    rows, unsettled = list(_last), checking()
    return {"providers": await _peer_view(rows) if for_peer else rows, "providers_checking": unsettled}


async def _peer_view(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """What another worker may see and start. A Claude Code install that AI
    Shuffle did not make is updated only from its own worker, as in Settings >
    Devices, and job messages can hold local paths."""
    from app.core import claude_cli_install
    shared = []
    for row in rows:
        if row["provider"] == cli_update_check.CLAUDE and not await run_sync(claude_cli_install.owned):
            continue
        message = row["message"]
        if row["state"] == "failed":
            message = f"{row['name']} could not be updated. Open Settings > Providers on that worker for the reason."
        shared.append({**row, "message": message})
    return shared


async def start(*, for_peer: bool = False) -> dict[str, Any]:
    """Start every outstanding provider update on this worker."""
    from app.core import antigravity, claude_cli_install
    started, refused = [], []
    rows = await _read()
    for row in outstanding({"providers": await _peer_view(rows) if for_peer else rows}):
        provider = row["provider"]
        _refused.pop(provider, None)
        try:
            if provider == cli_update_check.CLAUDE:
                await run_sync(claude_cli_install.start, "update")
            else:
                antigravity.start_update()
            started.append(row["name"])
        except ValueError as exc:
            _refused[provider] = (time.time(), str(exc))
            refused.append(f"{row['name']}: {exc}")
    reason = "; ".join([*([f"Updating {' and '.join(started)}"] if started else []), *refused])
    logger.info("Provider updates: %s", reason or "nothing to update")
    return {"accepted": bool(started) and not refused, "reason": reason or "No provider update to install"}


def check() -> None:
    """Ask the vendors again, as at startup, without holding up the caller."""
    global _checking
    if _checking is None or _checking.done():
        _checking = asyncio.ensure_future(_check())


async def _check() -> None:
    """Skips a provider whose check is switched off, and one being updated now."""
    from app.core import antigravity, claude_cli_install, claude_cli_status
    try:
        running = {name for name in cli_update_check.NAMES if (_job(name) or {}).get("state") == "running"}
        if cli_update_check.CLAUDE not in running:
            # Fresh: Claude Code may have updated itself since it was last read.
            cli = await run_sync(claude_cli_status.get_status, True)
            await run_sync(claude_cli_install.check_on_startup, cli)
        if cli_update_check.ANTIGRAVITY not in running:
            antigravity.check_on_startup()
    except Exception:  # noqa: BLE001 — a provider check never fails the app's own.
        logger.warning("Provider updates: could not start a check", exc_info=True)
