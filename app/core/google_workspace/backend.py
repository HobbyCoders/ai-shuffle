"""Which family serves the agent's mail: Google's or the old Gmail connector's.

One rule (:func:`mail_backend`): the STORED grant chooses, never a probe.

* A grant row exists on this worker, in any state: ``google``. That holds
  while the first probe after a start or a new sign-in is still running, when
  a probe failed, when Google dropped a tool, when Google no longer accepts the
  grant, and when the grant lacks the mail scopes. If Google cannot serve mail
  right now, the Google tools say why (:func:`mail_problem`: still checking,
  Google unreachable, sign in again); the Gmail connector is never put in
  their place, so a run cannot read through the Gmail API what Google's
  servers withheld. A duty that drafts mail next to Drive or Calendar drafts
  through Google too, never into the connector's mailbox.
* No grant row (never signed in, or signed out): ``connector``, as in phase 1.

Only one family is ever registered for a session (``tools.select``).

The probe is a ``search_threads`` for inbound mail (:data:`PROBE_QUERY`). It
only tells whether Google answers for this grant (and what it withheld); any
completed search, including an empty inbox or withheld mail, means it does.
Its result lives in memory on this worker: the app probes a stored grant at
start (:func:`start`), and until a probe for the current grant has completed,
Google's mail tools answer "still checking".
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
#: After a probe that could not reach Google, wait this long before retrying
#: (mail is unavailable meanwhile, so this is short).
RETRY_AFTER = 120

#: Why Google cannot serve mail right now (the tool result; the agent repeats it).
CHECKING = ("Gmail is not available yet: the app is still checking your Google sign-in (just after a restart or "
            "a new sign-in). Try again in a minute.")
UNREACHABLE = ("Gmail is unavailable right now: Google's servers could not be reached. The app keeps trying; "
               "try again in a few minutes.")
NO_MAIL_SCOPE = ("Gmail is unavailable: your Google sign-in does not allow {what}. Sign in to Google again at "
                 "{link} and allow Gmail.")

# What the last probe found, for one grant fingerprint. ``fingerprint`` names
# the grant the last COMPLETED probe was for; ``failed`` the grant whose last
# attempt could not reach Google.
_state: dict[str, Any] = {"fingerprint": None, "ok": False, "readable": False, "withheld": 0, "reasons": {},
                          "checked_at": 0.0, "attempted_at": 0.0, "failed": None}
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
    """Whether a probe can run: working access with Gmail read (the probe searches)."""
    return bool(state.get("signed_in")) and "mail.read" in (state.get("capabilities") or [])


def mail_backend() -> str:
    """``google`` when a grant row exists on this worker (any state),
    ``connector`` when none does. Sync (database read).

    Also schedules a background probe when the grant is usable for mail and
    has not been probed (or the probe is stale) and an event loop is known.
    """
    from app.core.google_workspace import grant

    state = grant.status()
    if not state.get("stored"):
        return CONNECTOR
    if _mail_ready(state):
        fingerprint = grant.fingerprint(state)
        now = time.time()
        if _state["fingerprint"] != fingerprint or now - _state["checked_at"] > PROBE_TTL:
            _schedule(now)
    return GOOGLE


def mail_problem(capability: str = "mail.read") -> str | None:
    """Why Google cannot serve ``capability`` right now, in one sentence the
    agent can repeat, or ``None`` when it can. Sync (database read)."""
    from app.core.google_workspace import SIGN_IN_PATH, grant

    state = grant.status()
    if not state.get("stored"):
        return state.get("message") or "You are not signed in to Google."
    if not state.get("signed_in"):
        return state.get("message") or CHECKING
    if capability not in (state.get("capabilities") or []):
        what = "writing drafts" if capability == "mail.draft" else "reading mail"
        return NO_MAIL_SCOPE.format(what=what, link=SIGN_IN_PATH)
    if not _mail_ready(state):
        return None  # drafts only: there is nothing to search, so nothing to probe
    fingerprint = grant.fingerprint(state)
    if _state["fingerprint"] == fingerprint and _state["ok"]:
        return None
    _schedule(time.time())
    return UNREACHABLE if _state["failed"] == fingerprint else CHECKING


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
        # Listing the tools already needed the grant: Google answers.
        count, reasons, readable = 0, {}, False
        if "search_threads" not in dropped:
            try:
                result = await mcp_client.call_tool(
                    "gmail", "search_threads",
                    {"query": PROBE_QUERY, "pageSize": 5, "view": "THREAD_VIEW_IDS_ONLY"}, toolset="self")
                from app.core.google_workspace import withheld

                count, reasons = withheld(result)
                # An empty inbox, or an empty first page with a next-page
                # token, is still a working grant.
                readable = bool(result.get("threads"))
            except GoogleWithheld as exc:
                count, reasons, readable = exc.count, exc.reasons, False
    except GoogleError as exc:
        # A grant that worked before keeps working; one never confirmed is
        # "unreachable" until a probe completes. Never the connector.
        logger.info("Google mail probe did not complete (%s)", exc.reason)
        _state["failed"] = fingerprint
        return last_probe()
    _state.update(fingerprint=fingerprint, ok=True, readable=readable, withheld=count, reasons=reasons,
                  checked_at=time.time(), failed=None)
    logger.info("Google mail probe: grant works, inbound readable=%s, withheld=%d", readable, count)
    return last_probe()


def start() -> None:
    """At app start (on the loop): remember the loop, so a decision made in a
    worker thread can start a probe, and probe a stored grant now, so Google's
    mail tools stop answering "still checking" as soon as possible."""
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
                  attempted_at=0.0, failed=None)
    _task = None
