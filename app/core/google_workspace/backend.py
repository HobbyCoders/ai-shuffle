"""Which family serves a run's ``mail.read`` / ``mail.draft``: Google's or the old connector's.

:func:`mail_backend` is the one decision. It answers ``google`` when the
stored grant carries the mail scopes, this worker can use it, and a probe
search through Google's servers has completed for that same grant, whatever
the search found: readable mail, an empty inbox, an empty first page with a
next-page token, or mail Google withheld. Withheld mail is reported to the
run as withheld (``tools``); it never sends the run to the old connector,
which could read through the Gmail API what Google's servers withheld.

``connector`` (the old Gmail connector pair, as in phase 1) is the answer only
when there is no usable grant (none, missing mail scopes, a client this worker
cannot renew with, or a sign-in Google has confirmed it no longer accepts),
or while the first probe for the grant has not completed. Only one family is
ever registered for a run (``tools.select``).

The probe is a ``search_threads`` for inbound mail (:data:`PROBE_QUERY`).
Its result lives in memory on this worker: the app probes a stored grant at
start (:func:`start`), and until a probe for the current grant has completed
(just after a restart, or a new grant) the decision is ``connector``. A probe
that cannot reach Google changes nothing.
"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

logger = logging.getLogger(__name__)

GOOGLE, CONNECTOR = "google", "connector"
PROBE_QUERY = "in:inbox -from:me"
#: Re-probe a grant this long after the last probe.
PROBE_TTL = 6 * 3600
#: After a probe that could not reach Google, wait this long before retrying.
RETRY_AFTER = 15 * 60

# What the last probe found, for one grant fingerprint.
_state: dict[str, Any] = {"fingerprint": None, "ok": False, "readable": False, "withheld": 0, "reasons": {},
                          "checked_at": 0.0, "attempted_at": 0.0}
_task: Any = None  # asyncio.Task or concurrent.futures.Future of the running probe
# The app's event loop, remembered whenever this module runs on it, so a
# decision made in a worker thread (``run_sync``) can still start the probe.
_loop: asyncio.AbstractEventLoop | None = None


def remember_loop() -> None:
    """Note the running loop (call from async code)."""
    global _loop
    try:
        _loop = asyncio.get_running_loop()
    except RuntimeError:
        pass


def _mail_ready(state: dict[str, Any]) -> bool:
    return (bool(state.get("signed_in")) and bool(state.get("usable"))
            and {"mail.read", "mail.draft"}.issubset(state.get("capabilities") or []))


def mail_backend() -> str:
    """``google`` or ``connector`` for this run's mail. Sync (database read).

    Schedules a background probe when the grant has not been probed (or the
    probe is stale) and an event loop is running in this thread.
    """
    from app.core.google_workspace import grant

    state = grant.status()
    if not _mail_ready(state):
        return CONNECTOR
    fingerprint = grant.fingerprint(state)
    now = time.time()
    same = _state["fingerprint"] == fingerprint
    if not same or now - _state["checked_at"] > PROBE_TTL:
        _schedule(now)
    return GOOGLE if same and _state["ok"] else CONNECTOR


def last_probe() -> dict[str, Any]:
    """What the last probe found (no secrets, no mail text)."""
    return {key: _state[key] for key in ("ok", "readable", "withheld", "reasons", "checked_at")}


def _schedule(now: float) -> None:
    global _task, _loop
    if _task is not None and not _task.done():
        return
    if now - _state["attempted_at"] < RETRY_AFTER and _state["checked_at"] < _state["attempted_at"]:
        return  # the last attempt failed recently
    try:
        _loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = _loop
        if loop is None or loop.is_closed():
            return  # no loop known yet; the next caller on the loop probes
        _task = asyncio.run_coroutine_threadsafe(probe(), loop)
        return
    _task = _loop.create_task(probe())


async def probe() -> dict[str, Any]:
    """Search inbound mail through Google and record that the grant works
    (and what the search found). Also refreshes the live tool check for
    Gmail. Never raises."""
    from app.core.google_workspace import GoogleError, GoogleWithheld, grant, mcp_client, tools
    from app.db.async_database import run_sync

    remember_loop()
    _state["attempted_at"] = time.time()
    state = await run_sync(grant.status)
    if not _mail_ready(state):
        return last_probe()
    fingerprint = grant.fingerprint(state)
    try:
        dropped = await tools.check_live("gmail")
        if "search_threads" in dropped:
            raise GoogleError("bad_response")
        try:
            result = await mcp_client.call_tool(
                "gmail", "search_threads",
                {"query": PROBE_QUERY, "pageSize": 5, "view": "THREAD_VIEW_IDS_ONLY"}, toolset="self")
            from app.core.google_workspace import withheld

            count, reasons = withheld(result)
            # An empty inbox, or an empty first page with a next-page token,
            # is still a working grant.
            readable = bool(result.get("threads"))
        except GoogleWithheld as exc:
            count, reasons, readable = exc.count, exc.reasons, False
    except GoogleError as exc:
        logger.info("Google mail probe did not complete (%s); mail stays on the connector", exc.reason)
        return last_probe()
    _state.update(fingerprint=fingerprint, ok=True, readable=readable, withheld=count, reasons=reasons,
                  checked_at=time.time())
    logger.info("Google mail probe: grant works, inbound readable=%s, withheld=%d", readable, count)
    return last_probe()


def start() -> None:
    """At app start (on the loop): remember the loop, so a decision made in a
    worker thread can start a probe, and probe a stored grant now rather than
    leaving the first runs after a restart on the connector."""
    global _task
    remember_loop()
    if _loop is None or (_task is not None and not _task.done()):
        return

    async def _boot_probe() -> None:
        try:
            await probe()
        except Exception:  # noqa: BLE001 - a failed probe never blocks start
            logger.debug("Google mail probe at start failed", exc_info=True)

    _task = _loop.create_task(_boot_probe(), name="google-mail-probe")


def reset() -> None:
    """Forget the probe (sign-in, sign-out, tests)."""
    global _task
    _state.update(fingerprint=None, ok=False, readable=False, withheld=0, reasons={}, checked_at=0.0,
                  attempted_at=0.0)
    _task = None
