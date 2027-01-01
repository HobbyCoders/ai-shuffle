"""A spoken "stop" on a live call ends the conversation's work at once.

A handed-off request normally joins the chat as a message: a running turn reads
it at its next step, and an engine that cannot be steered mid-turn (Antigravity)
only reads it once the work it was meant to stop has finished. So a handoff
whose newest words only ask to stop never becomes a message. The app does what
the chat's Stop button does: it ends the running turn, the background work and
the queued requests.

Only the caller's own words count, and only when stopping is all they say.
"Stop the dev server" or "stop, and run the linter instead" is a request for
the chat agent, as before.
"""
from __future__ import annotations

import asyncio
import logging
import re

from app.db import database
from app.db.async_database import run_sync

logger = logging.getLogger(__name__)

# Names all of the work, never one thing: "stop the build" may mean one job of
# several, and this ends every one of them.
_ALL_WORK = (r"(?:it|that|this|everything|all of it|all of that|all work|(?:all )?(?:the|your) work|"
             r"what(?:'s| is) running|(?:what(?:ever)?|everything) (?:you're|you are) (?:doing|working on|running))")
_STOP = (r"(?:(?:stop|cancel|abort|halt)(?: " + _ALL_WORK + r")?|stop (?:working|running|doing (?:it|that|this))"
         r"(?: on (?:it|that|this|everything))?)")
_LEAD = (r"(?:(?:hey|so|okay|ok|u[hm]+|h?m+|ah|oh|er|no|nope|wait|hold on|hang on|actually|sorry|well|and|alright|yeah|yes|"
         r"never ?mind|please|just|i said|(?:can|could|would|will) you|you can|you need to|"
         r"i (?:want|need) you to|i'd like you to|let's|go ahead and) )*")
_TAIL = r"(?: (?:please|now|right now|right away|immediately|at once|for now|okay|ok|thanks|thank you))*"
_STOP_REQUEST = re.compile(f"{_LEAD}{_STOP}{_TAIL}(?: {_LEAD}{_STOP}{_TAIL})*")
_MAX_WORDS = 16
# How long a stop waits for the call's earlier requests to reach the chat: one
# still on its way would start after the stop.
SUBMIT_WAIT_S = 5.0

STOPPED_NOTE = ("The caller asked to stop, and the app stopped the work in this chat, including background jobs "
                "and queued requests. Confirm that in a few words. Do not say the work finished.")
INCOMPLETE_NOTE = ("The caller asked to stop. The app stopped the work in this chat, but could not confirm that every "
                   "background job ended. Say so briefly and tell the caller to check the chat.")
UNCONFIRMED_NOTE = ("The caller asked to stop, and the worker that runs this chat did not answer, so the work may "
                    "or may not have stopped. Say so briefly and tell the caller to check the chat.")
EARLIER_REQUEST_NOTE = ("The caller asked to stop. The app stopped the work in this chat, but a request they made just "
                        "before was still being sent and may still start. Say so briefly and tell the caller to say "
                        "stop again if it does.")
FAILED_NOTE = ("The caller asked to stop, but the work could not be stopped and may still be running. Say so "
               "briefly and tell the caller to press Stop in the chat.")


def is_stop_request(text: str) -> bool:
    """True when ``text`` only asks to stop the work, whole."""
    normal = " ".join(re.sub(r"[^\w\s']", " ", str(text or "").lower().replace("’", "'")).split())
    return 0 < len(normal.split()) <= _MAX_WORDS and _STOP_REQUEST.fullmatch(normal) is not None


async def carry_out(session_id: str, submitting: dict, progress=None, *,
                    api_user_id: str | None = None) -> tuple[bool, str]:
    """A call's spoken stop, for either transport; returns as :func:`stop_work`.

    ``submitting`` is the call's tasks that hand requests to the chat, oldest
    first, this stop's own among them. Only older ones are waited for.
    """
    earlier = []
    for task in submitting:
        if task is asyncio.current_task():
            break
        earlier.append(task)
    late = (await asyncio.wait(earlier, timeout=SUBMIT_WAIT_S))[1] if earlier else ()
    if progress is not None:
        progress.stopping()
    stopped, note = await stop_work(session_id, api_user_id=api_user_id)
    if progress is not None:
        progress.stop_settled(stopped)
    if stopped and late:  # It may have reached the chat after the stop did.
        note = EARLIER_REQUEST_NOTE
    return stopped, note


async def stop_work(session_id: str, *, api_user_id: str | None = None) -> tuple[bool, str]:
    """Stop the conversation's work as its Stop button does, wherever it runs.

    ``api_user_id`` is the key that opened the call (None for the owner): it is
    refused once it has lost the conversation, as its requests are. Returns
    whether the work was stopped and the note the voice should hear. Never raises.
    """
    from app.core import api_user_scope, voice_remote
    from app.core.query_session_lifecycle import stop_chat
    from app.network import control
    try:
        row = await run_sync(database.get_session, session_id)
        refusal = await run_sync(api_user_scope.attached_refusal, api_user_id, row) if api_user_id else None
        if refusal:
            return False, f"Nothing was stopped: {refusal}"
        result = await stop_chat(session_id, voice_remote.owner_of(row))
    except control.MaybeApplied:
        return False, UNCONFIRMED_NOTE
    except Exception:  # noqa: BLE001 - a failed stop must be said, never end the call
        logger.warning("Voice: spoken stop failed for %s", session_id, exc_info=True)
        return False, FAILED_NOTE
    logger.info("Voice: spoken stop ended the work of %s (incomplete=%s)", session_id, bool(result.get("incomplete")))
    return True, INCOMPLETE_NOTE if result.get("incomplete") else STOPPED_NOTE
