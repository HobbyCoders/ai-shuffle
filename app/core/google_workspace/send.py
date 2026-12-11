"""Send an approved Gmail draft through Google's own servers, exactly once or not at all.

The executor for ``mail.send`` and ``mail.reply`` with provider
:data:`PROVIDER`, registered in the pending-actions registry
(``app.core.agent_actions``) when this module is imported. The provider
resolver picks it whenever ``google_workspace.mail_backend()`` says Google.

What the owner approves is Google's copy, never the model's words, and the
card shows all of it:

* :meth:`GoogleSendExecutor.prepare` takes only a ``draft_id``. The app reads
  that draft from Google (``get_draft``) and stores what Google holds. One
  strict parse of Google's ``RAW`` copy (:func:`_parse_raw`) gives the
  sender, To, Cc, Bcc, subject and plain-text body; the card and the digest
  come from it, with the draft's thread. Only a draft the card can show in
  full is accepted (:func:`snapshot`), anything else is refused with a
  sentence that hands the draft to Gmail: Google serves ``RAW`` only for
  body-only drafts (an attachment or another MIME part is refused there); the
  message must be one ``text/plain`` part with no parameter but ``charset``,
  decoded strictly; only the headers in :data:`ALLOWED_HEADERS`, each once
  (any other is refused by name); From's one address must be the signed-in
  account, and the From header as written (display name and all) is shown on
  the card; no control characters but tab and line ends; no HTML version; and
  ``FULL_CONTENT`` must agree with ``RAW`` on recipients, subject and body.
* On approval, :meth:`GoogleSendExecutor.execute` reads the draft again with
  the same check and compares digests. A draft that changed in Gmail is not
  sent: the row fails with a sentence and the new version is prepared as a new
  action with its own code. Otherwise the app sends that draft by id
  (``send_message {draftId}`` on Google's full endpoint, the only call that can
  send), with no other await between the re-read and the send. Gmail sends a
  draft at most once: the draft id is gone after it is sent.
* Once ``send_message`` is issued, the app never issues it again by itself:
  anything but a definite refusal (``-32021`` or a refused sign-in) or a
  reply carrying the sent message's id (a tool error, a timeout, a dropped
  connection, an empty or text-only reply) is :class:`SendUncertain`, which
  the registry settles as ``unsure``.
* Interrupted sends (a restart while ``executing``):
  :meth:`GoogleSendExecutor.probe` answers ``absent`` while the draft is
  still in Gmail (nothing consumed it; ``execute`` sends it if unchanged and
  re-asks if it changed), and ``unknown`` for a draft that is gone (sent, or
  discarded by the owner; nothing tells which), which the registry records as
  ``unsure`` for the owner to settle.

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
import codecs
import hashlib
import json
import logging
import re
import unicodedata
from email import policy as email_policy
from email.errors import MessageError
from email.message import EmailMessage
from email.parser import BytesParser
from email.utils import parseaddr
from typing import Any, Literal

from app.core import agent_actions
from app.core import google_workspace as gw
from app.db.async_database import run_sync

logger = logging.getLogger(__name__)

PROVIDER = "google_mcp"
CONNECTOR_PROVIDER = "gmail_connector"
KINDS = ("mail.send", "mail.reply")
_DRAFT_ID = re.compile(r"[A-Za-z0-9_-]{1,256}")
#: A Gmail message id, the receipt ``send_message`` returns for a sent draft.
_MESSAGE_ID = _DRAFT_ID
#: What a stored payload holds besides ``digest`` (the digest covers all of it).
CONTENT_KEYS = ("draft_id", "thread_id", "sender", "to", "cc", "bcc", "subject", "body")
CARD_NOTE = ("This is the whole draft as Gmail holds it now. If it changes before it is sent, nothing "
             "is sent and you are asked again.")
HAND_TO_GMAIL = ("This draft has formatting or attachments the card can't show; send it from Gmail.")
#: The only headers a draft's RAW copy may carry, each at most once: what the
#: card shows or binds (From, To, Cc, Bcc, Subject), the body's MIME framing,
#: and headers that change nothing a recipient sees or where replies go (Date,
#: Message-ID, and a reply's In-Reply-To and References, which only thread it).
#: Any other header, or a repeat, refuses the draft and is named.
ALLOWED_HEADERS = frozenset({
    "from", "to", "cc", "bcc", "subject", "date", "message-id", "mime-version",
    "content-type", "content-transfer-encoding", "in-reply-to", "references",
})
_ENCODINGS = ("7bit", "8bit", "quoted-printable", "base64")
_STRICT = email_policy.default.clone(raise_on_defect=True)


class DraftMissing(Exception):
    """Gmail has no draft with that id (sent, deleted, or never there)."""


class NotShowable(ValueError):
    """The draft has content the card can't show in full (:data:`HAND_TO_GMAIL`, or a sentence)."""

    def __init__(self, sentence: str = HAND_TO_GMAIL) -> None:
        super().__init__(sentence)


def _named(name: str) -> str:
    """A header name fit to quote back: header-name characters only, at most 60."""
    return re.sub(r"[^A-Za-z0-9-]", "?", name)[:60] or "?"


def _plain(text: str) -> str:
    """``text`` when it holds no control character but tab, CR and LF; else refused."""
    if any(unicodedata.category(ch) == "Cc" and ch not in "\t\r\n" for ch in text):
        raise NotShowable("This draft has a control character the card can't show; send it from Gmail.")
    return text


class SendUncertain(TimeoutError):
    """``send_message`` was issued and Google's answer is not a refusal: it may have gone.

    A :class:`TimeoutError` so the registry settles it as its timeout case: it
    probes, never believes "absent" (the request may still complete at
    Google), and the row ends ``unsure``. Nothing is sent again.
    """


def _missing(exc: gw.GoogleToolError) -> bool:
    return bool(re.search(r"not.?found|404|no such draft|does not exist", exc.detail, re.IGNORECASE))


def _recipients(value: Any) -> list[str]:
    return [str(item).strip() for item in value if str(item).strip()] if isinstance(value, list) else []


def _lines(value: Any) -> str:
    """Text with MIME's CRLF line ends as ``\\n``; nothing else changed."""
    return (value if isinstance(value, str) else "").replace("\r\n", "\n")


def _header(message: EmailMessage, name: str) -> Any:
    """A header Python parsed without a defect, or ``None`` when absent."""
    value = message[name]
    if value is not None and getattr(value, "defects", None):
        raise NotShowable()
    return value


def _addresses(message: EmailMessage, name: str) -> list[str]:
    header = _header(message, name)
    return [str(address) for address in header.addresses] if header is not None else []


def _specs(values: list[str]) -> list[str]:
    """Bare addresses, lower-cased and sorted, to compare RAW with ``FULL_CONTENT``."""
    return sorted(parseaddr(value)[1].lower() for value in values)


def _body(message: EmailMessage) -> str:
    """The single text part, decoded strictly (no lenient base64, no replaced characters)."""
    content_type = _header(message, "content-type")
    if content_type is not None and set(k.lower() for k in content_type.params) - {"charset"}:
        raise NotShowable()  # format=flowed, delsp, name, ...: not shown as the card shows it.
    encoding = str(message.get("content-transfer-encoding") or "7bit").strip().lower()
    if encoding not in _ENCODINGS:
        raise NotShowable()
    if encoding == "base64":
        data = base64.b64decode("".join(str(message.get_payload()).split()), validate=True)
    else:
        data = message.get_payload(decode=True)
    if message.defects or not isinstance(data, bytes):
        raise NotShowable()  # Python decoded leniently past a defect.
    charset = message.get_content_charset() or "us-ascii"
    codecs.lookup(charset)
    return data.decode(charset, errors="strict")


def _parse_raw(raw: Any, account: str) -> dict[str, Any]:
    """Sender, To, Cc, Bcc, subject and body from Google's RAW copy; :class:`NotShowable` otherwise.

    Refused: RAW that does not parse without a defect or has no blank line
    between headers and body; a header outside :data:`ALLOWED_HEADERS` or a
    repeated one (named in the sentence); a multipart message or one not
    ``text/plain``; a ``Content-Type`` parameter other than ``charset``; a
    transfer encoding or charset that does not decode strictly; a control
    character other than tab, CR and LF in the sender, subject or body; and a
    From whose one address is not the signed-in ``account``.

    ``sender`` is the From header's decoded value as written (display name,
    group label, quotes): the card shows it and the digest binds it.
    """
    if not isinstance(raw, str) or not raw or not account:
        raise NotShowable()
    try:
        data = base64.b64decode(raw + "=" * (-len(raw) % 4), altchars=b"-_", validate=True)
        if not re.search(rb"\r?\n\r?\n", data):
            raise NotShowable()  # No header/body separator.
        message = BytesParser(policy=_STRICT).parsebytes(data)
        if not isinstance(message, EmailMessage) or message.defects or message.is_multipart():
            raise NotShowable()
        names = [name.lower() for name in message.keys()]
        for name in message.keys():
            if name.lower() not in ALLOWED_HEADERS:
                raise NotShowable(f"This draft has a header the card can't show ({_named(name)}); send it from Gmail.")
            if names.count(name.lower()) > 1:
                raise NotShowable(f"This draft has more than one {_named(name)} header; send it from Gmail.")
        if message.get_content_type() != "text/plain":
            raise NotShowable()
        sender = _header(message, "from")
        if (sender is None or len(sender.addresses) != 1
                or sender.addresses[0].addr_spec.lower() != account.lower()):
            raise NotShowable()  # A Send As alias, or no From: the card shows the account's own mail.
        subject = _header(message, "subject")
        return {"sender": _plain(str(sender)), "to": _addresses(message, "to"), "cc": _addresses(message, "cc"),
                "bcc": _addresses(message, "bcc"), "subject": _plain(str(subject) if subject is not None else ""),
                "body": _plain(_lines(_body(message)))}
    except NotShowable:
        raise
    except (ValueError, TypeError, LookupError, AttributeError, binascii.Error, MessageError):
        raise NotShowable() from None


def digest(payload: dict[str, Any]) -> str:
    """sha256 over a payload's content (:data:`CONTENT_KEYS`), exactly as stored and shown."""
    content = {key: payload.get(key) for key in CONTENT_KEYS}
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

    from app.core.google_workspace import grant

    account = getattr(await run_sync(grant.load), "email", "") or ""
    full = await get("FULL_CONTENT")
    if str(full.get("id") or draft_id) != draft_id:
        raise gw.GoogleError("bad_response")
    if isinstance(full.get("htmlBody"), str) and full["htmlBody"].strip():
        raise NotShowable()
    mail = _parse_raw((await get("RAW")).get("raw"), account)
    # FULL_CONTENT must tell the same story as RAW. The body is compared as
    # written, apart from one final line end RAW may add (MIME ends a part
    # with one); trailing spaces or blank lines are never stripped.
    body = _lines(full.get("plaintextBody"))
    if mail["body"] not in (body, body + "\n"):
        raise NotShowable()
    if (any(_specs(mail[key]) != _specs(_recipients(full.get(field)))
            for key, field in (("to", "toRecipients"), ("cc", "ccRecipients"), ("bcc", "bccRecipients")))
            or mail["subject"] != str(full.get("subject") or "")):
        raise NotShowable()
    payload = {"draft_id": draft_id, "thread_id": str(full.get("threadId") or ""), **mail, "body": body}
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
        # The cards UI's email shape (top-level keys). ``from`` is the From
        # header as Google holds it, display name and all: the digest binds it.
        return {"type": "email", "kind": self.kind, "from": payload.get("sender"),
                **{key: payload.get(key) for key in ("to", "cc", "bcc", "subject", "body")}, "note": CARD_NOTE}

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
            # Gone since approval: discarded, or sent from Gmail. Raised so the
            # registry probes, which answers ``unknown``: the row ends unsure.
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
        except Exception:  # noqa: BLE001 - issued: any other error (a tool error, timeout, dropped connection)
            logger.warning("Action %s: Gmail send issued, answer unclear; it ends unsure", action["id"])
            raise SendUncertain() from None
        message_id = sent.get("id") if isinstance(sent, dict) else None
        if not isinstance(message_id, str) or not _MESSAGE_ID.fullmatch(message_id):
            # No send receipt (an empty or text-only reply): nothing proves it went.
            logger.warning("Action %s: Gmail send issued, no message id came back; it ends unsure", action["id"])
            raise SendUncertain()
        logger.info("Action %s sent Gmail draft through Google", action["id"])
        return {"message_id": message_id, "thread_id": str(sent.get("threadId") or ""), "draft_digest": stored}

    async def probe(self, action: dict[str, Any]) -> Literal["sent", "absent", "unknown"]:
        """Whether an interrupted send went: never ``sent``.

        * The draft is still in Gmail: ``absent``. Nothing consumed it (Gmail
          removes a draft it sends), so after a restart the registry may send
          it: :meth:`execute` re-reads it first, so a changed draft is
          re-asked, never sent. After a send that timed out the registry does
          not believe ``absent`` (the send may still complete) and the row
          ends ``unsure``.
        * The draft is gone, or anything else: ``unknown``. It was sent or the
          owner discarded it, and nothing tells which, so the row ends
          ``unsure`` and the owner settles it. A message in sent mail that
          looks like it is not evidence.
        """
        draft_id = (action.get("payload") or {}).get("draft_id")
        if not draft_id:
            return "unknown"
        try:
            await snapshot(draft_id)
            return "absent"
        except NotShowable:
            return "absent"  # Still there, changed: execute refuses it with a sentence.
        except (DraftMissing, gw.GoogleError):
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
