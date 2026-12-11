"""Send an approved Gmail draft through Google's own servers, exactly once or not at all.

The executor for ``mail.send`` and ``mail.reply`` with provider
:data:`PROVIDER`, registered in the pending-actions registry
(``app.core.agent_actions``) when this module is imported. The provider
resolver picks it whenever ``google_workspace.mail_backend()`` says Google.

What the owner approves is Google's copy, never the model's words:

* :meth:`GoogleSendExecutor.prepare` takes only a ``draft_id``. The app reads
  that draft from Google (``get_draft``) and stores what Google holds: the To,
  Cc and Bcc recipients, the subject, the plain-text body, whether it also has
  an HTML version (and that version's digest), the attachment names, the
  draft's thread and message ids, and a digest over all of it. The card shows
  exactly that payload.
* On approval, :meth:`GoogleSendExecutor.execute` reads the draft again and
  compares digests. A draft that changed in Gmail is not sent: the row fails
  with a sentence, and the new version is prepared as a new action with its
  own code, so the owner sees and approves the new content. Otherwise the app
  sends that draft by id (``send_message {draftId}`` on Google's full
  endpoint, the only call that can send) and keeps the message id.
* Interrupted sends are never sent again. :meth:`GoogleSendExecutor.probe`
  answers ``sent`` only when the draft is gone from Gmail (Gmail removes a
  draft when it sends it); anything else, including a draft still there, is
  ``unknown``, which the registry records as ``unsure``.

Google's ``-32021`` (a confirmation the app cannot answer) means Google did
not send: the row fails and the owner is told to send it from Gmail.

``mail.reply``: Google's reference for ``create_draft`` has
``replyToMessageId`` ("The ID of the message to reply to") and a draft carries
the ``threadId`` it belongs to, and ``send_message`` with a ``draftId`` sends
the draft as is. So a reply is a draft created as one, approved and sent the
same way; the kind only changes the card's title.
"""
from __future__ import annotations

import base64
import hashlib
import json
import logging
import re
from email import policy as email_policy
from email.parser import BytesParser
from typing import Any, Literal

from app.core import agent_actions
from app.core import google_workspace as gw
from app.db.async_database import run_sync

logger = logging.getLogger(__name__)

PROVIDER = "google_mcp"
CONNECTOR_PROVIDER = "gmail_connector"
KINDS = ("mail.send", "mail.reply")
_DRAFT_ID = re.compile(r"[A-Za-z0-9_-]{1,256}")
#: What a stored payload holds besides ``digest`` (the digest covers all of it).
CONTENT_KEYS = ("draft_id", "message_id", "thread_id", "to", "cc", "bcc", "subject", "body",
                "html_sha256", "attachments")
CARD_NOTE = ("This is the draft as Gmail holds it now. If it changes before it is sent, nothing is "
             "sent and you are asked again.")


class DraftMissing(Exception):
    """Gmail has no draft with that id (sent, deleted, or never there)."""


def _missing(exc: gw.GoogleToolError) -> bool:
    return bool(re.search(r"not.?found|404|no such draft|does not exist", exc.detail, re.IGNORECASE))


def _recipients(value: Any) -> list[str]:
    return [str(item).strip() for item in value if str(item).strip()] if isinstance(value, list) else []


def _attachment_names(raw: Any) -> list[str] | None:
    """File names of the draft's attachments from Google's RAW copy; None when it sent none."""
    if not isinstance(raw, str) or not raw:
        return None
    try:
        data = base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4))
        message = BytesParser(policy=email_policy.default).parsebytes(data)
    except (ValueError, TypeError):
        return None
    names = []
    for part in message.walk():
        if part.is_multipart():
            continue
        name = part.get_filename()
        if name or part.get_content_disposition() == "attachment":
            names.append(str(name or "unnamed attachment")[:255])
    return names


def digest(payload: dict[str, Any]) -> str:
    """sha256 over a payload's content (:data:`CONTENT_KEYS`), recipients compared case-blind."""
    content = {key: payload.get(key) for key in CONTENT_KEYS}
    for key in ("to", "cc", "bcc"):
        content[key] = sorted(str(item).lower() for item in content[key] or [])
    canonical = json.dumps(content, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode()).hexdigest()


async def fetch(draft_id: str) -> dict[str, Any]:
    """The draft as Google holds it, normalised, with its digest.

    Raises :class:`DraftMissing` or a :class:`~app.core.google_workspace.GoogleError`.
    Read through ``/mcp/v1self``, which has every read tool.
    """
    async def get(fmt: str) -> dict[str, Any]:
        try:
            return await gw.call("gmail", "get_draft", {"draftId": draft_id, "messageFormat": fmt})
        except gw.GoogleToolError as exc:
            if _missing(exc):
                raise DraftMissing() from None
            raise

    full = await get("FULL_CONTENT")
    if str(full.get("id") or draft_id) != draft_id:
        raise gw.GoogleError("bad_response")
    raw = await get("RAW")
    html = full.get("htmlBody") if isinstance(full.get("htmlBody"), str) else ""
    body = full.get("plaintextBody") if isinstance(full.get("plaintextBody"), str) else ""
    payload = {
        "draft_id": draft_id,
        "message_id": str(full.get("messageId") or ""),
        "thread_id": str(full.get("threadId") or ""),
        "to": _recipients(full.get("toRecipients")),
        "cc": _recipients(full.get("ccRecipients")),
        "bcc": _recipients(full.get("bccRecipients")),
        "subject": str(full.get("subject") or ""),
        "body": body.replace("\r\n", "\n"),
        "html_sha256": hashlib.sha256(html.encode()).hexdigest() if html else None,
        "attachments": _attachment_names(raw.get("raw")),
    }
    payload["digest"] = digest(payload)
    return payload


def _sentence(exc: Exception) -> str:
    text = str(exc).strip()
    return text if text.endswith(".") else text + "."


class GoogleSendExecutor:
    """``mail.send`` / ``mail.reply`` through Google's Gmail MCP server."""

    #: Nothing on the card is editable: the owner changes the draft in Gmail,
    #: and a changed draft is shown again before anything is sent.
    editable: tuple[str, ...] = ()

    def __init__(self, kind: str) -> None:
        self.kind = kind

    async def prepare(self, payload: dict[str, Any]) -> dict[str, Any]:
        if set(payload) - {"draft_id"}:
            raise ValueError("For Gmail through Google, pass only draft_id: the card shows the draft "
                             "exactly as Gmail holds it.")
        draft_id = payload.get("draft_id")
        if not isinstance(draft_id, str) or not _DRAFT_ID.fullmatch(draft_id):
            raise ValueError("A Gmail send needs the draft_id that create_draft returned.")
        # The registry falls back to the only registered provider when the
        # resolver names one with no executor, so this check is ours to make.
        if await run_sync(resolve_provider, "", self.kind) != PROVIDER:
            raise ValueError("Mail on this worker isn't going through Google right now, so the agent "
                             "can't prepare a Gmail send. Check the Google sign-in in Settings.")
        try:
            draft = await fetch(draft_id)
        except DraftMissing:
            raise ValueError("Gmail has no draft with that id, so there is nothing to send.") from None
        except gw.GoogleError as exc:
            raise ValueError(_sentence(exc)) from None
        if not (draft["to"] or draft["cc"] or draft["bcc"]):
            raise ValueError("That draft has no recipients yet, so it can't be sent.")
        return draft

    def card(self, payload: dict[str, Any]) -> dict[str, Any]:
        if not payload.get("draft_id"):
            return {"type": "expired", "fields": {}}
        return {
            "type": "email",
            "title": "Send this reply" if self.kind == "mail.reply" else "Send this email",
            "source": "gmail_draft",
            "fields": {key: payload.get(key) for key in ("to", "cc", "bcc", "subject", "body", "attachments")},
            "has_html": bool(payload.get("html_sha256")),
            "attachments_known": payload.get("attachments") is not None,
            "note": CARD_NOTE,
        }

    async def _still_claimed(self, action: dict[str, Any], token: str) -> bool:
        from app.db import agent_actions as store

        row = await run_sync(store.get, action["id"])
        return bool(row) and row["status"] == store.EXECUTING and row.get("attempt_token") == token

    async def _ask_again(self, action: dict[str, Any], fresh: dict[str, Any]) -> str:
        """Prepare the changed draft as a new action; the sentence for the old row."""
        changed = "The draft changed in Gmail after it was approved, so nothing was sent."
        try:
            new = await agent_actions.prepare(
                action["agent_id"], action["kind"], {"draft_id": fresh["draft_id"]},
                summary=action["summary"], why=action.get("why"),
                idem_key=f"google-draft-changed:{action['id']}:{fresh['digest']}",
                watch_id=action.get("watch_id"), run_session_id=action.get("run_session_id"),
            )
        except ValueError as exc:
            logger.info("Changed draft of action %s could not be prepared again: %s", action["id"], exc)
            return f"{changed} Ask the agent to prepare it again."
        return f"{changed} The new version is waiting for you as card {new['code']}."

    async def execute(self, action: dict[str, Any], token: str) -> dict[str, Any]:
        payload = action.get("payload") or {}
        stored = digest(payload)
        if not payload.get("draft_id") or payload.get("digest") != stored:
            raise agent_actions.ActionFailed("This card's stored draft is incomplete, so nothing was sent.")
        try:
            fresh = await fetch(payload["draft_id"])
        except DraftMissing:
            raise agent_actions.ActionFailed("The draft is no longer in Gmail, so nothing was sent.") from None
        except gw.GoogleError as exc:
            raise agent_actions.ActionFailed(f"{_sentence(exc)} Nothing was sent.") from None
        if fresh["digest"] != stored:
            raise agent_actions.ActionFailed(await self._ask_again(action, fresh))
        if not await self._still_claimed(action, token):
            raise agent_actions.ActionFailed("This send was taken over elsewhere, so nothing was sent here.")
        try:
            sent = await gw.call("gmail", "send_message", {"draftId": payload["draft_id"]}, toolset="full")
        except gw.GoogleNeedsApproval:
            raise agent_actions.ActionFailed(
                "Google wanted a confirmation the app can't give, so nothing was sent. "
                "Send the draft from Gmail.") from None
        except gw.GoogleNeedsSignIn as exc:
            # Refused before Google acted: no token, or a 401 after the one refresh.
            raise agent_actions.ActionFailed(f"{_sentence(exc)} Nothing was sent.") from None
        except gw.GoogleToolError:
            # Google answered that the call failed. A draft still in Gmail proves
            # nothing went (Gmail removes a draft it sends); otherwise the
            # registry probes, which never resends.
            if await self._draft_present(payload["draft_id"]):
                raise agent_actions.ActionFailed("Google refused to send the draft, so nothing was sent.") from None
            raise
        logger.info("Action %s sent Gmail draft through Google", action["id"])
        return {"message_id": str(sent.get("id") or ""), "thread_id": str(sent.get("threadId") or ""),
                "draft_digest": stored}

    async def _draft_present(self, draft_id: str) -> bool:
        try:
            await gw.call("gmail", "get_draft", {"draftId": draft_id, "messageFormat": "MINIMAL"})
            return True
        except gw.GoogleError:
            return False

    async def probe(self, action: dict[str, Any]) -> Literal["sent", "absent", "unknown"]:
        """``sent`` when the draft is gone from Gmail; ``unknown`` otherwise. Never ``absent``:
        an interrupted send is never sent again automatically."""
        draft_id = (action.get("payload") or {}).get("draft_id")
        if not draft_id:
            return "unknown"
        try:
            await gw.call("gmail", "get_draft", {"draftId": draft_id, "messageFormat": "MINIMAL"})
        except gw.GoogleToolError as exc:
            return "sent" if _missing(exc) else "unknown"
        except gw.GoogleError:
            return "unknown"
        return "unknown"


def resolve_provider(agent_id: str, kind: str) -> str | None:
    """The provider for a mail send: Google when ``mail_backend()`` says so, else the connector.

    Called by ``agent_actions.resolve`` (sync; one settings read).
    """
    try:
        backend = gw.mail_backend()
    except Exception:  # noqa: BLE001 - an unreadable grant is the connector's case
        logger.warning("Could not tell which mail backend serves %s", kind, exc_info=True)
        backend = "connector"
    return PROVIDER if backend == "google" else CONNECTOR_PROVIDER


def install() -> None:
    """Register the executors and the resolver (idempotent; done on import)."""
    for kind in KINDS:
        agent_actions.register(kind, PROVIDER, GoogleSendExecutor(kind))
        agent_actions.set_provider_resolver(kind, resolve_provider)


install()
