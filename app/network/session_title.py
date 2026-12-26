"""Renaming a chat on the worker that runs it.

The session catalog is owner-ordered: only the owner publishes a chat's row.
A title written to a mirrored copy alone therefore lasts until the owner's
next update of that row, which puts the old name back.
"""
from __future__ import annotations

from app.db.async_database import run_sync
from app.network import control, engine, membership
from app.network.session_active import _offline_message

ACTION = "session-title"


async def rename_on_owner(existing: dict, title: str) -> None:
    """Rename a chat another worker runs, there. A chat this worker runs is left to the caller.

    Raises ``ControlRefused`` or ``RunnerUnreachable`` with a message for the
    user: the name is unchanged, except after ``MaybeApplied`` (the owner's
    answer was lost), when replication brings the new one if it was saved.
    """
    owner = await run_sync(control.owner_of, existing)
    if owner is None:
        return
    member = engine.require_context().member(owner)
    if member is not None and member.status != membership.STATUS_ACTIVE:
        return  # removed from the network: nothing publishes this row any more, so the copy's title stays
    name = (getattr(member, "name", None) or "").strip() or "The worker that runs this chat"
    try:
        await control.call(owner, ACTION, {"session_id": existing["id"], "title": title})
    except control.ControlRefused as exc:
        if exc.unknown_action:
            raise control.ControlRefused(
                f"{name} needs an AI Shuffle update before its chats can be renamed from here.") from exc
        raise
    except control.MaybeApplied as exc:
        raise control.MaybeApplied(
            f"{name} did not confirm the new name. It may still have been saved: "
            "check the name in a moment, and rename the chat again if it is the old one.") from exc
    except control.RunnerUnreachable as exc:  # nothing was sent: the lost answers are handled above
        raise control.RunnerUnreachable(_offline_message(owner, str(exc)) or str(exc)) from exc


async def handle(body: dict, from_device: str) -> dict:
    """Rename a chat this worker runs, for the worker whose user asked."""
    session_id, title = body.get("session_id"), body.get("title")
    if not isinstance(session_id, str) or not session_id or not isinstance(title, str):
        raise ValueError("session_id and title are required")
    row = await run_sync(control._require_owned, session_id)
    from app.api.sessions import write_title_and_status

    await write_title_and_status(row, title)
    return {"title": title}
