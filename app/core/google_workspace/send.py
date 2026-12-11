"""Send an approved Gmail draft through Google's own servers, exactly once or not at all.

The executor for ``mail.send`` and ``mail.reply`` with provider
:data:`PROVIDER`, registered in the pending-actions registry
(``app.core.agent_actions``) when this module is imported. The provider
resolver picks it whenever ``google_workspace.mail_backend()`` says Google.

What the owner approves is Google's copy, never the model's words, and the
card shows all of it:

* :meth:`GoogleSendExecutor.prepare` takes only a ``draft_id``. The app reads
  that draft from Google (``get_draft``) and stores what Google holds: To, Cc,
  Bcc, subject and the plain-text body, the draft's thread, and a digest over
  them. Only a draft the card can show in full is accepted
  (:func:`snapshot`): no HTML version, and Google's ``RAW`` copy one
  ``text/plain`` part equal to the plain-text body Google reports. Google
  serves ``RAW`` only for body-only drafts, so an attachment or another MIME
  part is refused there. Anything else is refused with a sentence that hands
  the draft to Gmail.
* On approval, :meth:`GoogleSendExecutor.execute` reads the draft again with
  the same check and compares digests. A draft that changed in Gmail is not
  sent: the row fails with a sentence and the new version is prepared as a new
  action with its own code. Otherwise the app sends that draft by id
  (``send_message {draftId}`` on Google's full endpoint, the only call that can
  send), with no other await between the re-read and the send. Gmail sends a
  draft at most once: the draft id is gone after it is sent.
* Interrupted sends: :meth:`GoogleSendExecutor.probe` answers ``absent`` while
  the draft is still in Gmail (nothing was sent; sending it again is safe,
  and a changed draft is re-asked by ``execute``), ``sent`` for a missing
  draft only on positive evidence (a message in the account's sent mail since
  the approval with the same recipients, subject and body), and ``unknown``
  otherwise, which the registry records as ``unsure``.

Google's ``-32021`` (a confirmation the app cannot answer) and a refused
sign-in mean Google did not send: the row fails and the owner is told why.

``mail.reply``: Google's reference for ``create_draft`` has
``replyToMessageId`` ("The ID of the message to reply to"), a draft carries
the ``threadId`` it belongs to, and ``send_message`` with a ``draftId`` sends
the draft as is. So a reply is a draft created as one, approved and sent the
same way; the kind only changes the card's title.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import json
import logging
import re
from datetime import datetime, timezone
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
CONTENT_KEYS = ("draft_id", "thread_id", "to", "cc", "bcc", "subject", "body")
CARD_NOTE = ("This is the whole draft as Gmail holds it now. If it changes before it is sent, nothing "
             "is sent and you are asked again.")
HAND_TO_GMAIL = ("This draft has formatting or attachments the card can't show; send it from Gmail.")
#: How many of the account's sent threads since the approval the probe reads.
PROBE_THREADS = 20
#: Slack on the approval time when looking for the sent message (clock skew).
PROBE_SLACK_SECONDS = 300


class DraftMissing(Exception):
    """Gmail has no draft with that id (sent, deleted, or never there)."""


class NotShowable(ValueError):
    """The draft has content the card can't show in full (:data:`HAND_TO_GMAIL`)."""

    def __init__(self) -> None:
        super().__init__(HAND_TO_GMAIL)


def _missing(exc: gw.GoogleToolError) -> bool:
    return bool(re.search(r"not.?found|404|no such draft|does not exist", exc.detail, re.IGNORECASE))


def _recipients(value: Any) -> list[str]:
    return [str(item).strip() for item in value if str(item).strip()] if isinstance(value, list) else []


def _text(value: Any) -> str:
    """Body text compared with Unix line ends and trailing blank space dropped."""
    return (value if isinstance(value, str) else "").replace("\r\n", "\n").replace("\r", "\n").rstrip()


def _raw_text(raw: Any) -> str | None:
    """The body of Google's RAW copy when it is one plain-text part; ``None`` otherwise.

    ``None`` for anything the card could not show in full: a multipart
    message (an HTML version, an attachment, an inline image), a part that is
    not ``text/plain``, a file name or attachment disposition, or RAW that
    does not parse.
    """
    if not isinstance(raw, str) or not raw:
        return None
    try:
        data = base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4))
        message = BytesParser(policy=email_policy.default).parsebytes(data)
        if message.is_multipart() or message.get_content_type() != "text/plain":
            return None
        if message.get_filename() or message.get_content_disposition() == "attachment":
            return None
        return _text(message.get_content())
    except (ValueError, TypeError, LookupError, binascii.Error):
        return None


def digest(payload: dict[str, Any]) -> str:
    """sha256 over a payload's content (:data:`CONTENT_KEYS`), recipients compared case-blind."""
    content = {key: payload.get(key) for key in CONTENT_KEYS}
    for key in ("to", "cc", "bcc"):
        content[key] = sorted(str(item).lower() for item in content[key] or [])
    canonical = json.dumps(content, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode()).hexdigest()


async def snapshot(draft_id: str) -> dict[str, Any]:
    """The draft as Google holds it, normalised, with its digest.

    Raises :class:`DraftMissing`, :class:`NotShowable` for a draft the card
    can't show in full, or a :class:`~app.core.google_workspace.GoogleError`.
    Read through ``/mcp/v1self``, which has every read tool.
    """
    async def get(fmt: str) -> dict[str, Any]:
        try:
            return await gw.call("gmail", "get_draft", {"draftId": draft_id, "messageFormat": fmt})
        except gw.GoogleToolError as exc:
            if _missing(exc):
                raise DraftMissing() from None
            if fmt == "RAW":
                # Google serves RAW only for body-only drafts: an attachment
                # or another MIME part is refused here.
                raise NotShowable() from None
            raise

    full = await get("FULL_CONTENT")
    if str(full.get("id") or draft_id) != draft_id:
        raise gw.GoogleError("bad_response")
    if isinstance(full.get("htmlBody"), str) and full["htmlBody"].strip():
        raise NotShowable()
    body = _text(full.get("plaintextBody"))
    raw_body = _raw_text((await get("RAW")).get("raw"))
    if raw_body is None or raw_body != body:
        raise NotShowable()
    payload = {
        "draft_id": draft_id,
        "thread_id": str(full.get("threadId") or ""),
        "to": _recipients(full.get("toRecipients")),
        "cc": _recipients(full.get("ccRecipients")),
        "bcc": _recipients(full.get("bccRecipients")),
        "subject": str(full.get("subject") or ""),
        "body": body,
    }
    payload["digest"] = digest(payload)
    return payload


def _sentence(exc: Exception) -> str:
    text = str(exc).strip()
    return text if text.endswith(".") else text + "."


def _same_people(left: Any, right: Any) -> bool:
    return sorted(item.lower() for item in _recipients(left)) == sorted(item.lower() for item in _recipients(right))


def _epoch(value: Any) -> float | None:
    if isinstance(value, datetime):
        moment = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
        return moment.timestamp()
    if isinstance(value, str) and value:
        try:
            return _epoch(datetime.fromisoformat(value))
        except ValueError:
            return None
    return None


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
            draft = await snapshot(draft_id)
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
            "fields": {key: payload.get(key) for key in ("to", "cc", "bcc", "subject", "body")},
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
        if not await self._still_claimed(action, token):
            raise agent_actions.ActionFailed("This send was taken over elsewhere, so nothing was sent here.")
        try:
            fresh = await snapshot(payload["draft_id"])
        except DraftMissing:
            # Gone since approval: discarded, sent from Gmail, or sent by an
            # earlier attempt whose answer was lost. Raised so the registry
            # probes: ``sent`` only on evidence, else ``unsure``; never resent.
            raise
        except NotShowable:
            raise agent_actions.ActionFailed(
                "The draft changed in Gmail after it was approved and now has formatting or attachments "
                "the card can't show, so nothing was sent. Send it from Gmail.") from None
        except gw.GoogleError as exc:
            raise agent_actions.ActionFailed(f"{_sentence(exc)} Nothing was sent.") from None
        if fresh["digest"] != stored:
            raise agent_actions.ActionFailed(await self._ask_again(action, fresh))
        # Nothing awaits between the re-read above and this send.
        try:
            sent = await gw.call("gmail", "send_message", {"draftId": payload["draft_id"]}, toolset="full")
        except gw.GoogleNeedsApproval:
            raise agent_actions.ActionFailed(
                "Google wanted a confirmation the app can't give, so nothing was sent. "
                "Send the draft from Gmail.") from None
        except gw.GoogleNeedsSignIn as exc:
            # Refused before Google acted: no token, or a 401 after the one refresh.
            raise agent_actions.ActionFailed(f"{_sentence(exc)} Nothing was sent.") from None
        except gw.GoogleToolError as exc:
            if _missing(exc):
                raise  # The draft is gone: the registry probes, which never resends blindly.
            # Google answered that the call failed. A draft still in Gmail
            # proves nothing went (Gmail removes a draft it sends).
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
        """Whether an interrupted send went.

        * The draft is still in Gmail: ``absent``. Nothing was sent (Gmail
          removes a draft it sends), and the registry may send again: a draft
          sends at most once, and :meth:`execute` re-reads it first, so a
          changed draft is re-asked, never sent.
        * The draft is gone: ``sent`` only on positive evidence, a message in
          the account's sent mail since the approval with the same
          recipients, subject and body. The owner may have discarded it.
        * Anything else: ``unknown`` (the row becomes ``unsure``).
        """
        payload = action.get("payload") or {}
        draft_id = payload.get("draft_id")
        if not draft_id:
            return "unknown"
        try:
            await snapshot(draft_id)
            return "absent"
        except NotShowable:
            return "absent"  # Still there, changed: execute refuses it with a sentence.
        except DraftMissing:
            pass
        except gw.GoogleError:
            return "unknown"
        return "sent" if await self._sent_since_approval(action, payload) else "unknown"

    async def _sent_since_approval(self, action: dict[str, Any], payload: dict[str, Any]) -> bool:
        approved = _epoch(action.get("decided_at")) or _epoch(action.get("updated_at"))
        if approved is None:
            return False
        since = int(approved - PROBE_SLACK_SECONDS)
        try:
            found = await gw.call("gmail", "search_threads", {
                "query": f"in:sent after:{since}", "pageSize": PROBE_THREADS, "view": "THREAD_VIEW_IDS_ONLY"})
            for thread in (found.get("threads") or [])[:PROBE_THREADS]:
                if not isinstance(thread, dict) or not thread.get("id"):
                    continue
                full = await gw.call("gmail", "get_thread", {"threadId": str(thread["id"]),
                                                             "messageFormat": "PLAIN_TEXT"})
                if any(_is_this(message, payload, since) for message in full.get("messages") or []):
                    return True
        except gw.GoogleError:
            return False
        return False


def _is_this(message: Any, payload: dict[str, Any], since: int) -> bool:
    """Whether a sent-mail message is this action's email (recipients, subject, body)."""
    if not isinstance(message, dict) or "SENT" not in (message.get("labelIds") or []):
        return False
    try:
        if int(message.get("internalDate") or 0) / 1000 < since:
            return False
    except (TypeError, ValueError):
        return False
    return (_same_people(message.get("toRecipients"), payload.get("to"))
            and str(message.get("subject") or "") == payload.get("subject")
            and _text(message.get("plaintextBody")) == _text(payload.get("body")))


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
