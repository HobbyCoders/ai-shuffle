"""The app's own executors for the agent's approved actions (#2261 phase 2, A2).

``mail.send``, ``mail.reply`` and ``mail.trash`` through the Gmail connector
the owner already has (provider :data:`PROVIDER`). The app, never a model
turn, calls the running connector named by the stored ``connector_id``
directly, with the ``app.*`` helpers in ``gmail_actions`` that no model tool
can name. The connector gateway keeps refusing send, reply, forward and trash
to work runs; nothing here goes through it.

What is sent is only what is stored, and what is stored is what the card
shows: the mailbox, To, Cc, Bcc, subject and body. A reply's recipient is
worked out from the original message at preparation, never taken from the
model; at send time it is worked out again with the same rule and a
difference refuses the send. Every send carries the app's own Message-ID
(``<aishuffle-<action id>@<mailbox domain>>``) so an interrupted send can be
looked for in Sent (:meth:`_Mail.probe`).

Whether Gmail keeps a client-supplied Message-ID is not verified against a
real account; the probe falls back to a search by recipient, subject and
time with a body comparison, and says ``unknown`` whenever it is not certain.
"""

from __future__ import annotations

import asyncio
import logging
import re
from datetime import datetime, timedelta, timezone
from email.headerregistry import Address
from email.utils import getaddresses, parseaddr, parsedate_to_datetime
from typing import Any, Literal

from app.core import agent_actions
from app.core.agent_actions import ActionFailed, NotRunningHere
from app.core.connectors import gmail_actions
from app.db.async_database import run_sync

logger = logging.getLogger(__name__)

PROVIDER = "gmail_connector"
CONNECTOR_TYPE = "gmail"
MAIL_KINDS = ("mail.send", "mail.reply", "mail.trash")
MAX_RECIPIENTS = 50
MAX_SUBJECT_CHARS = 900
MAX_BODY_CHARS = 50_000
#: A search that finds nothing proves "absent" only once Gmail has had this
#: long since the claim to index a message that did go (unverified; kept short).
SEARCH_SETTLE = timedelta(seconds=60)
#: The fallback search starts this long before the claim (clock skew).
SEARCH_SLACK = timedelta(minutes=10)
#: A recovered match's Date may read this much before the claim (clock skew).
CLAIM_SKEW = timedelta(seconds=30)
#: How long a probe waits for the connector to come back after a restart.
CONNECT_WAIT_SECONDS = 45
_FALLBACK_LIMIT = 50
#: Control characters and the Unicode line separators the email package also breaks lines on.
_CONTROL = re.compile(r"[\x00-\x1f\x7f\x85  ]")
#: An RFC 2047 encoded word: a mail client would show it decoded, not as the card does.
_ENCODED_WORD = re.compile(r"=\?[^?\s]*\?[bBqQ]\?[^?\s]*\?=")
_DOMAIN = re.compile(r"[A-Za-z0-9.-]{1,253}")
_RE = re.compile(r"(?i)^re:")

Probe = Literal["sent", "absent", "unknown"]


# ---------------------------------------------------------------------------
# The connector
# ---------------------------------------------------------------------------

def _manager() -> Any:
    from app.core.connectors.manager import connector_manager

    return connector_manager


def _present(connector_id: str) -> Any | None:
    """The Gmail connector running in this process under that id, in any state, or None."""
    instance = _manager().get_running_instance(connector_id) if connector_id else None
    if instance is None or getattr(instance, "connector_type", None) != CONNECTOR_TYPE:
        return None
    return instance


def _live(connector_id: str) -> Any | None:
    """That Gmail connector when it is connected (not starting, failed or crashed), or None."""
    from app.core.connectors.base import ConnectorStatus

    instance = _present(connector_id)
    if instance is None or getattr(instance, "status", None) != ConnectorStatus.CONNECTED:
        return None
    return instance


def _outdated(instance: Any) -> bool:
    """An installed Gmail runtime older than this app has no ``app.*`` helpers."""
    spec = getattr(instance, "PACKAGE_SPEC", None)
    if not isinstance(spec, dict):
        return False  # The bundled class runs this app's own gmail_actions.
    from app.core.connector_packages import CATALOG

    current = CATALOG["packages"][CONNECTOR_TYPE]["files"]["gmail_actions.py"]
    return (spec.get("files") or {}).get("gmail_actions.py") != current


def availability_note(payload: dict[str, Any], *, then: str = "this waits until then") -> str | None:
    """Why the app can't perform this here right now, as a sentence; None when it can."""
    account = payload.get("account") or "Gmail"
    connector_id = str(payload.get("connector_id") or "")
    instance = _live(connector_id)
    if instance is None and _present(connector_id) is not None:
        return f"The Gmail connection “{account}” isn't connected on the agent's worker right now, so {then}."
    if instance is None:
        return f"The Gmail connection “{account}” isn't running on the agent's worker, so {then}."
    if _outdated(instance):
        return f"The Gmail connector needs an update in Plugins before the app can use it, so {then}."
    return None


def _runnable(payload: dict[str, Any]) -> Any:
    instance = _live(str(payload.get("connector_id") or ""))
    if instance is None or _outdated(instance):
        raise NotRunningHere(availability_note(payload) or "Not runnable here")
    return instance


async def _call(instance: Any, helper: str, params: dict[str, Any], action_id: str) -> dict[str, Any]:
    """One ``app.*`` helper (or catalog read) on the live connector, as the app."""
    result = await instance.execute_action(
        helper, params, context={gmail_actions.APP_CONTEXT_KEY: action_id or "prepare"},
    )
    return result if isinstance(result, dict) else {"success": False, "error": "Unreadable answer"}


class MayStillComplete(TimeoutError):
    """The call may have reached Gmail and may still complete there.

    A ``TimeoutError`` on purpose: the action pass probes it and believes only
    "sent" (done), never "absent", so the row becomes unsure rather than being
    sent again while Gmail might still be finishing the first send.
    """


def _settle(result: dict[str, Any], what: str) -> dict[str, Any]:
    """The helper's answer as the action pass needs it, or the matching exception."""
    if result.get("success") is True:
        return {k: v for k, v in result.items() if k != "success"}
    error = str(result.get("error") or "")
    outcome = result.get("outcome")
    if outcome == "not_sent":
        raise ActionFailed(f"{error} Nothing was {what}.".strip())
    if outcome == "retry" or error == "Gmail connector is not connected.":
        raise NotRunningHere(error)
    if error.startswith("Unknown action"):
        raise NotRunningHere("The Gmail connector runtime has no app helpers")  # Old runtime: nothing ran.
    # No outcome (an unexpected error) or "unknown": it may have gone, or Gmail
    # may still be finishing it, so an empty Sent search proves nothing yet.
    raise MayStillComplete(error or "No clear answer from Gmail")


async def _write(instance: Any, helper: str, params: dict[str, Any], action_id: str) -> dict[str, Any]:
    """An ``app.*`` write helper; a raised error (a packaged connector's worker
    stopping mid-call, say) may come after Gmail took the request, so it is
    never a reason to send again."""
    try:
        return await _call(instance, helper, params, action_id)
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - may have reached Gmail
        raise MayStillComplete(str(exc) or "No clear answer from Gmail") from exc


async def _wait_for(connector_id: str) -> Any | None:
    """The connected connector, waiting a little for one that is still starting; None if it never is."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + CONNECT_WAIT_SECONDS
    while True:
        instance = _live(connector_id)
        if instance is not None or loop.time() >= deadline:
            return instance
        await asyncio.sleep(1)


# ---------------------------------------------------------------------------
# Normalising what the agent proposed
# ---------------------------------------------------------------------------

def _gmail_rows() -> list[dict[str, Any]]:
    from app.db import database

    return [row for row in database.get_all_connectors() if row.get("type") == CONNECTOR_TYPE]


async def _connection(payload: dict[str, Any]) -> tuple[str, str, Any]:
    """``(connector_id, account label, live instance)``; ValueError (a sentence) when unusable."""
    rows = await run_sync(_gmail_rows)
    wanted = str(payload.get("connector_id") or "").strip()
    if wanted:
        row = next((r for r in rows if r["id"] == wanted), None)
        if row is None:
            raise ValueError("That Gmail connection doesn't exist.")
    else:
        running = [r for r in rows if _live(r["id"]) is not None]
        candidates = running or rows
        if not candidates:
            raise ValueError("No Gmail connection is set up, so the agent can't prepare this.")
        if len(candidates) > 1:
            names = ", ".join(sorted(str(r.get("name") or r["id"]) for r in candidates))
            raise ValueError(f"More than one Gmail connection is set up ({names}); say which one with connector_id.")
        row = candidates[0]
    account = str(row.get("name") or "Gmail").strip()[:120] or "Gmail"
    note = availability_note({"connector_id": row["id"], "account": account}, then="the agent can't prepare this")
    if note is not None:
        raise ValueError(note)
    return row["id"], account, _live(row["id"])


async def _mailbox(instance: Any) -> str:
    """The address the connection signs in as."""
    result = await _call(instance, "get_profile", {}, "")
    address = str(((result.get("profile") or {}) if result.get("success") else {}).get("email") or "")
    if address.count("@") != 1 or not _DOMAIN.fullmatch(address.rsplit("@", 1)[1]) or _CONTROL.search(address):
        raise ValueError("Couldn't read which address this Gmail connection signs in as; try again.")
    return address


def _same_mailbox(payload: dict[str, Any], sender: str) -> None:
    """Refuse when a card already showed another mailbox (an edit runs prepare again)."""
    shown = str(payload.get("from") or "").strip()
    if shown and shown.lower() != sender.lower():
        raise ValueError(f"This Gmail connection now signs in as {sender}, not {shown} as the card showed; "
                         "prepare it again.")


def _only(payload: dict[str, Any], allowed: frozenset[str]) -> None:
    extra = sorted(set(payload) - allowed)
    if extra:
        raise ValueError(f"This kind of action doesn't take: {', '.join(extra)}.")


def _addresses(value: Any, what: str) -> list[str]:
    """Addresses as the card shows them and the message carries them."""
    if value is None or value == "" or value == []:
        return []
    if isinstance(value, str):
        items = [value]
    elif isinstance(value, list) and all(isinstance(v, str) for v in value):
        items = value
    else:
        raise ValueError(f"{what} must be an address or a list of addresses.")
    if any(_CONTROL.search(item) for item in items):
        raise ValueError(f"{what} can't contain line breaks.")
    if any(_ENCODED_WORD.search(item) for item in items):
        raise ValueError(f"{what} can't contain encoded text (=?...?=); write names plainly.")
    out: list[str] = []
    seen: set[str] = set()
    for name, addr in getaddresses(items):
        try:
            if addr.count("@") != 1 or any(c.isspace() for c in addr):
                raise ValueError
            text = str(Address(display_name=name.strip(), addr_spec=addr))
        except (ValueError, IndexError, TypeError):
            raise ValueError(f"{what} has an address that isn't valid.") from None
        if addr.lower() not in seen:
            seen.add(addr.lower())
            out.append(text)
    return out


def _subject(value: Any) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValueError("The subject must be text.")
    if _CONTROL.search(value):
        raise ValueError("The subject can't contain line breaks.")
    if _ENCODED_WORD.search(value):
        raise ValueError("The subject can't contain encoded text (=?...?=); write it plainly.")
    if len(value) > MAX_SUBJECT_CHARS:
        raise ValueError("The subject is too long.")
    return value.strip()


def _body(value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("An email needs a body.")
    if len(value) > MAX_BODY_CHARS:
        raise ValueError("The body is too long for one email.")
    return value


def _gmail_id(value: Any) -> str:
    text = str(value or "").strip()
    if not gmail_actions._GMAIL_ID.fullmatch(text):
        raise ValueError("This needs the Gmail id of the message (message_id).")
    return text


def message_id_header(action_id: str, sender: str) -> str:
    """The app's own Message-ID for one action: the same on every attempt."""
    domain = sender.rsplit("@", 1)[-1]
    if not _DOMAIN.fullmatch(domain) or not re.fullmatch(r"[A-Za-z0-9-]{1,80}", action_id):
        raise ActionFailed("The stored sender can't carry the app's message id. Nothing was sent.")
    return f"<aishuffle-{action_id}@{domain}>"


def _writable(prepared: dict[str, Any]) -> dict[str, Any]:
    """The prepared email, once it has been written as the message the app would send.

    Anything the email package refuses then (after approval) is refused now,
    while the agent can still fix it.
    """
    try:
        gmail_actions.build_app_message(
            sender=prepared["from"], to=prepared["to"], cc=prepared["cc"], bcc=prepared["bcc"],
            subject=prepared["subject"], body=prepared["body"],
            message_id=message_id_header("prepare", prepared["from"]), date=gmail_actions._send_date(),
            in_reply_to=prepared.get("in_reply_to") or "", references=prepared.get("references") or "",
        )
    except (ValueError, TypeError, ActionFailed) as exc:
        raise ValueError(f"This can't be written as an email ({exc}).") from None
    return prepared


def _bare(address: str) -> str:
    return parseaddr(address)[1].lower()


def _address_set(headers: list[str]) -> set[str]:
    """The bare addresses in header values, lowercased."""
    return {addr.lower() for _name, addr in getaddresses([h for h in headers if h]) if addr}


# ---------------------------------------------------------------------------
# Probing an interrupted send
# ---------------------------------------------------------------------------

def _when(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if isinstance(value, str) and value:
        try:
            return _when(datetime.fromisoformat(value.replace("Z", "+00:00")))
        except ValueError:
            return None
    return None


def _same_text(a: str, b: str) -> bool:
    def norm(text: str) -> str:
        lines = (text or "").replace("\r\n", "\n").replace("\r", "\n").split("\n")
        return "\n".join(line.rstrip() for line in lines).strip()
    # read_message keeps the first 10,000 characters of a body.
    return norm(a)[:9000] == norm(b)[:9000]


def _header_time(value: Any) -> datetime | None:
    """A message's Date header as an aware time; None when missing or unreadable."""
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return _when(parsedate_to_datetime(value))
    except (TypeError, ValueError, IndexError):
        return None


async def _search(instance: Any, query: str, limit: int) -> dict[str, Any] | None:
    result = await _call(instance, "search_messages", {"query": query, "max_results": limit}, "")
    return result if result.get("success") is True and isinstance(result.get("messages"), list) else None


async def _probe_mail(action: dict[str, Any]) -> Probe:
    payload = action.get("payload") or {}
    instance = await _wait_for(str(payload.get("connector_id") or ""))
    if instance is None:
        return "unknown"
    own_id = message_id_header(action["id"], str(payload.get("from") or ""))
    found = await _search(instance, f"rfc822msgid:{own_id[1:-1]}", 5)
    if found is None:
        return "unknown"
    if any("SENT" in (m.get("labels") or []) for m in found["messages"]):
        return "sent"
    # Gmail may not keep a client Message-ID: look for the same mail by recipient, subject and time.
    # The send happens after the claim, so the claim (not the decision, which
    # can be days older) bounds the search.
    claimed = _when(action.get("claimed_at"))
    to = _bare((payload.get("to") or [""])[0])
    if claimed is None or not to:
        return "unknown"
    query = f"in:sent to:{to} after:{int((claimed - SEARCH_SLACK).timestamp())}"
    listed = await _search(instance, query, _FALLBACK_LIMIT)
    if listed is None:
        return "unknown"
    subject = str(payload.get("subject") or "").strip()
    same = [m for m in listed["messages"] if str(m.get("subject") or "").strip() == subject]
    # More pages (Gmail may stop a page short of the limit) could hold it.
    truncated = bool(listed.get("has_more")) or len(listed["messages"]) >= _FALLBACK_LIMIT
    want_to = _address_set(payload.get("to") or [])
    want_cc = _address_set(payload.get("cc") or [])
    identical: list[datetime | None] = []
    for message in same:
        read = await _call(instance, "read_message", {"message_id": message.get("id")}, "")
        got = read.get("message") if read.get("success") is True else None
        if not isinstance(got, dict):
            return "unknown"  # A candidate that cannot be compared could be the one.
        if not _same_text(str(got.get("body") or ""), str(payload.get("body") or "")):
            continue
        their_id = str(got.get("message_id") or "").strip()
        if gmail_actions._APP_MESSAGE_ID.fullmatch(their_id) and their_id.lower() != own_id.lower():
            continue  # Another action's identical email, never this one's.
        if (_address_set([str(got.get("to") or "")]) != want_to
                or _address_set([str(got.get("cc") or "")]) != want_cc):
            continue  # Went to other people than the card showed.
        identical.append(_header_time(got.get("date") or message.get("date")))
    # The same text to the same people proves this send only when it is the one
    # such message and dated after the claim: an identical earlier mail (the
    # owner's, or another action's) must never be taken for this one. A
    # same-subject candidate that is not identical still leaves it unknown.
    if (len(identical) == 1 and not truncated and identical[0] is not None
            and identical[0] >= claimed - CLAIM_SKEW):
        return "sent"
    if same or truncated:
        return "unknown"  # Something like it is there, or too much to be sure.
    if datetime.now(timezone.utc) - claimed < SEARCH_SETTLE:
        return "unknown"  # Too soon for an empty search to mean it never went.
    return "absent"


# ---------------------------------------------------------------------------
# Executors
# ---------------------------------------------------------------------------

_SEND_KEYS = frozenset({"connector_id", "account", "from", "to", "cc", "bcc", "subject", "body"})
_REPLY_KEYS = _SEND_KEYS | {"message_id", "thread_id", "in_reply_to", "references", "original"}
_TRASH_KEYS = frozenset({"connector_id", "account", "from", "message_id", "message"})


class _Mail:
    """mail.send: a new email from the owner's Gmail connection."""

    kind = "mail.send"
    editable = ("body",)

    async def prepare(self, payload: dict[str, Any]) -> dict[str, Any]:
        _only(payload, _SEND_KEYS)
        connector_id, account, instance = await _connection(payload)
        sender = await _mailbox(instance)
        _same_mailbox(payload, sender)
        to = _addresses(payload.get("to"), "To")
        if not to:
            raise ValueError("An email needs at least one recipient in To.")
        cc = _addresses(payload.get("cc"), "Cc")
        bcc = _addresses(payload.get("bcc"), "Bcc")
        if len(to) + len(cc) + len(bcc) > MAX_RECIPIENTS:
            raise ValueError(f"An email can go to at most {MAX_RECIPIENTS} people.")
        return _writable({"connector_id": connector_id, "account": account, "from": sender, "to": to, "cc": cc,
                          "bcc": bcc, "subject": _subject(payload.get("subject")), "body": _body(payload.get("body"))})

    def card(self, payload: dict[str, Any]) -> dict[str, Any]:
        return {
            "type": "email", "kind": self.kind, "account": payload.get("account"), "from": payload.get("from"),
            "to": list(payload.get("to") or []), "cc": list(payload.get("cc") or []),
            "bcc": list(payload.get("bcc") or []), "subject": payload.get("subject") or "",
            "body": payload.get("body") or "", "in_reply_to": payload.get("original"),
            "note": availability_note(payload),
        }

    def _params(self, action: dict[str, Any]) -> dict[str, Any]:
        payload = action["payload"]
        return {key: payload.get(key) for key in ("from", "to", "cc", "bcc", "subject", "body")} | {
            "message_id_header": message_id_header(action["id"], str(payload.get("from") or "")),
        }

    async def execute(self, action: dict[str, Any], token: str) -> dict[str, Any]:
        instance = _runnable(action["payload"])
        result = await _write(instance, "app.send", self._params(action), action["id"])
        sent = _settle(result, "sent")
        return {"message_id": sent.get("message_id"), "thread_id": sent.get("thread_id"),
                "rfc822_message_id": sent.get("rfc822_message_id")}

    async def probe(self, action: dict[str, Any]) -> Probe:
        return await _probe_mail(action)


class _Reply(_Mail):
    """mail.reply: a reply in the original thread, to the original sender only."""

    kind = "mail.reply"

    async def prepare(self, payload: dict[str, Any]) -> dict[str, Any]:
        _only(payload, _REPLY_KEYS)
        message_id = _gmail_id(payload.get("message_id"))
        connector_id, account, instance = await _connection(payload)
        sender = await _mailbox(instance)
        _same_mailbox(payload, sender)
        facts = await _call(instance, "app.reply_context", {"message_id": message_id}, "")
        if facts.get("success") is not True:
            raise ValueError(str(facts.get("error") or "Couldn't read the message to reply to.")
                             + " The reply was not prepared.")
        recipient = facts.get("recipient")
        if not recipient:
            raise ValueError("Can't tell who to reply to: the original message's sender isn't one clear address.")
        if str(recipient).lower() == sender.lower():  # Reply-To stays ignored: the sender is the recipient.
            raise ValueError("That message is one this mailbox sent, so a reply would go to the owner; "
                             "reply to the other party's message in the thread instead.")
        asked = [_bare(a) for a in _addresses(payload.get("to"), "To")]
        if asked and asked != [recipient.lower()]:
            raise ValueError(f"A reply goes only to the original message's sender, {recipient}. "
                             "To write to anyone else, prepare a new email (mail.send).")
        cc = _addresses(payload.get("cc"), "Cc")
        bcc = _addresses(payload.get("bcc"), "Bcc")
        if 1 + len(cc) + len(bcc) > MAX_RECIPIENTS:
            raise ValueError(f"An email can go to at most {MAX_RECIPIENTS} people.")
        original_subject = str(facts.get("subject") or "")
        subject = original_subject.strip() if _RE.match(original_subject.strip()) else f"Re: {original_subject.strip()}"
        for value in (facts.get("thread_id"), facts.get("rfc822_message_id"), facts.get("references"),
                      facts.get("from"), subject):
            if _CONTROL.search(str(value or "")):
                raise ValueError("The original message has a malformed header, so it can't be answered here.")
        # A card already showed these (an edit runs prepare again): never swap them silently.
        for key, now in (("thread_id", facts.get("thread_id")), ("in_reply_to", facts.get("rfc822_message_id"))):
            shown = str(payload.get(key) or "")
            if shown and shown != str(now or ""):
                raise ValueError("The message this replies to changed since the card was shown; "
                                 "prepare the reply again.")
        shown_subject = str(payload.get("subject") or "").strip()
        if shown_subject and shown_subject != subject[:MAX_SUBJECT_CHARS].strip():
            raise ValueError(f"A reply keeps the original's subject, “{subject}”; leave subject out.")
        return _writable({
            "connector_id": connector_id, "account": account, "from": sender, "to": [recipient],
            "cc": cc, "bcc": bcc, "subject": _subject(subject[:MAX_SUBJECT_CHARS]),
            "body": _body(payload.get("body")), "message_id": message_id,
            "thread_id": str(facts.get("thread_id") or ""),
            "in_reply_to": str(facts.get("rfc822_message_id") or ""),
            "references": str(facts.get("references") or ""),
            "original": {"from": str(facts.get("from") or "")[:300], "subject": original_subject[:300]},
        })

    def _params(self, action: dict[str, Any]) -> dict[str, Any]:
        payload = action["payload"]
        return super()._params(action) | {"reply": {
            "message_id": payload.get("message_id"), "thread_id": payload.get("thread_id"),
            "recipient": (payload.get("to") or [""])[0],
            "rfc822_message_id": payload.get("in_reply_to"), "references": payload.get("references"),
        }}


class _Trash:
    """mail.trash: move one message to Trash (reversible for about 30 days)."""

    kind = "mail.trash"

    async def prepare(self, payload: dict[str, Any]) -> dict[str, Any]:
        _only(payload, _TRASH_KEYS)
        message_id = _gmail_id(payload.get("message_id"))
        connector_id, account, instance = await _connection(payload)
        sender = await _mailbox(instance)
        read = await _call(instance, "read_message", {"message_id": message_id}, "")
        message = read.get("message") if read.get("success") is True else None
        if not isinstance(message, dict):
            raise ValueError("Couldn't read that message, so moving it to Trash was not prepared.")
        if "TRASH" in (message.get("labels") or []):
            raise ValueError("That message is already in Trash.")
        return {"connector_id": connector_id, "account": account, "from": sender, "message_id": message_id,
                "message": {key: str(message.get(key) or "")[:300] for key in ("from", "subject", "date")}}

    def card(self, payload: dict[str, Any]) -> dict[str, Any]:
        return {"type": "trash", "kind": self.kind, "account": payload.get("account"),
                "from": payload.get("from"), "message": dict(payload.get("message") or {}),
                "note": availability_note(payload)}

    async def execute(self, action: dict[str, Any], token: str) -> dict[str, Any]:
        instance = _runnable(action["payload"])
        params = {"message_id": action["payload"]["message_id"], "from": action["payload"].get("from")}
        result = await _write(instance, "app.trash", params, action["id"])
        done = _settle(result, "moved")
        return {"message_id": done.get("message_id"), "trashed": True}

    async def probe(self, action: dict[str, Any]) -> Probe:
        payload = action.get("payload") or {}
        instance = await _wait_for(str(payload.get("connector_id") or ""))
        if instance is None:
            return "unknown"
        read = await _call(instance, "read_message", {"message_id": payload.get("message_id")}, "")
        if read.get("success") is not True or not isinstance(read.get("message"), dict):
            return "unknown"
        return "sent" if "TRASH" in (read["message"].get("labels") or []) else "absent"


def register_all() -> None:
    """Register the Gmail executors (idempotent); called once at start-up."""
    agent_actions.register("mail.send", PROVIDER, _Mail())
    agent_actions.register("mail.reply", PROVIDER, _Reply())
    agent_actions.register("mail.trash", PROVIDER, _Trash())
