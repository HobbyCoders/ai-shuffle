"""Gmail action catalog + handlers for the connector action gateway.

Gmail is a non-messaging connector, so its gateway pair (``gmail_actions`` /
``gmail_invoke``) is registered globally for every session while a Gmail
connector is running. The google-api-python-client is synchronous, so every
API call is pushed onto a worker thread.

Nothing here permanently deletes mail: ``trash_message`` moves to Trash
(auto-purged by Gmail after ~30 days, reversible via ``untrash_message``),
which is why it is risk tier "write" rather than "destructive".

The legacy ``send_email`` action id is preserved for existing automations.

The ``app.*`` handlers at the end are the app's own: they perform a send,
reply or trash the owner approved on a card (#2261). They are deliberately
outside ``GMAIL_ACTIONS`` and ``_HANDLERS``, so no model tool can name them.
"""

from __future__ import annotations

import asyncio
import base64
import logging
import re
from email import policy
from email.message import EmailMessage
from email.mime.text import MIMEText
from datetime import datetime, timezone
from email.utils import format_datetime, getaddresses
from html.parser import HTMLParser
from typing import Any, Awaitable, Callable, Dict, List, Optional

from app.core.connectors.base import ActionDef

logger = logging.getLogger(__name__)


def _schema(properties: Dict[str, Any], required: Optional[List[str]] = None) -> Dict[str, Any]:
    return {"type": "object", "properties": properties, "required": required or []}


_MSG_ID = {"type": "string", "description": "Gmail message ID."}


GMAIL_ACTIONS: List[ActionDef] = [
    # -- compose -----------------------------------------------------------
    ActionDef(
        id="send_email",
        name="Send Email",
        description="Send a new email.",
        input_schema=_schema({
            "to": {"type": "string"},
            "subject": {"type": "string"},
            "body": {"type": "string"},
            "cc": {"type": "string"},
            "bcc": {"type": "string"},
        }, ["to", "subject", "body"]),
        category="compose", risk="write",
    ),
    ActionDef(
        id="reply_email",
        name="Reply To Email",
        description="Reply to an existing email in its thread.",
        input_schema=_schema({
            "message_id": _MSG_ID,
            "body": {"type": "string"},
        }, ["message_id", "body"]),
        category="compose", risk="write",
    ),
    ActionDef(
        id="create_draft",
        name="Create Draft",
        description="Create a draft email without sending it.",
        input_schema=_schema({
            "to": {"type": "string"},
            "subject": {"type": "string"},
            "body": {"type": "string"},
        }, ["to", "subject", "body"]),
        category="compose", risk="write",
    ),
    # -- read --------------------------------------------------------------
    ActionDef(
        id="search_messages",
        name="Search Messages",
        description="Search mail with Gmail query syntax (e.g. 'from:alice is:unread newer_than:7d').",
        input_schema=_schema({
            "query": {"type": "string"},
            "max_results": {"type": "integer", "minimum": 1, "maximum": 50},
        }, ["query"]),
        category="read", risk="safe",
    ),
    ActionDef(
        id="list_messages",
        name="List Messages",
        description="List recent messages in a label (default INBOX).",
        input_schema=_schema({
            "label": {"type": "string", "description": "Label ID, e.g. 'INBOX', 'SENT'."},
            "max_results": {"type": "integer", "minimum": 1, "maximum": 50},
        }),
        category="read", risk="safe",
    ),
    ActionDef(
        id="read_message",
        name="Read Message",
        description=(
            "Fetch one message's headers and its body as text (HTML mail is converted, with link addresses). "
            "A long body comes in parts: next_offset means there is more, so call again with it as offset. "
            "body_is_preview means Gmail had no readable body and this is only its short preview."
        ),
        input_schema=_schema({
            "message_id": _MSG_ID,
            "offset": {"type": "integer", "minimum": 0, "description": "Start of the body part, from next_offset."},
        }, ["message_id"]),
        category="read", risk="safe",
    ),
    ActionDef(
        id="get_profile",
        name="Get Profile",
        description="The connected mailbox's address and message counts.",
        input_schema=_schema({}),
        category="read", risk="safe",
    ),
    # -- organize ----------------------------------------------------------
    ActionDef(
        id="list_labels",
        name="List Labels",
        description="List the mailbox's labels.",
        input_schema=_schema({}),
        category="organize", risk="safe",
    ),
    ActionDef(
        id="create_label",
        name="Create Label",
        description="Create a new label.",
        input_schema=_schema({"name": {"type": "string"}}, ["name"]),
        category="organize", risk="write",
    ),
    ActionDef(
        id="modify_labels",
        name="Modify Message Labels",
        description="Add and/or remove labels on a message.",
        input_schema=_schema({
            "message_id": _MSG_ID,
            "add_labels": {"type": "array", "description": "Label IDs to add."},
            "remove_labels": {"type": "array", "description": "Label IDs to remove."},
        }, ["message_id"]),
        category="organize", risk="write",
    ),
    ActionDef(
        id="mark_read",
        name="Mark As Read",
        description="Mark a message as read.",
        input_schema=_schema({"message_id": _MSG_ID}, ["message_id"]),
        category="organize", risk="write",
    ),
    ActionDef(
        id="mark_unread",
        name="Mark As Unread",
        description="Mark a message as unread.",
        input_schema=_schema({"message_id": _MSG_ID}, ["message_id"]),
        category="organize", risk="write",
    ),
    ActionDef(
        id="archive_message",
        name="Archive Message",
        description="Archive a message (remove it from the inbox).",
        input_schema=_schema({"message_id": _MSG_ID}, ["message_id"]),
        category="organize", risk="write",
    ),
    ActionDef(
        id="trash_message",
        name="Trash Message",
        description="Move a message to Trash (reversible with untrash_message; Gmail purges Trash after ~30 days).",
        input_schema=_schema({"message_id": _MSG_ID}, ["message_id"]),
        category="organize", risk="write",
    ),
    ActionDef(
        id="untrash_message",
        name="Untrash Message",
        description="Restore a message from Trash.",
        input_schema=_schema({"message_id": _MSG_ID}, ["message_id"]),
        category="organize", risk="write",
    ),
]

ACTIONS_BY_ID: Dict[str, ActionDef] = {a.id: a for a in GMAIL_ACTIONS}


def _err(message: str) -> Dict[str, Any]:
    return {"success": False, "error": message}


def _ok(**payload: Any) -> Dict[str, Any]:
    return {"success": True, **payload}


async def _call(request: Any, **kwargs: Any) -> Any:
    """Run a googleapiclient request's blocking .execute() on a worker thread."""
    return await asyncio.to_thread(request.execute, **kwargs)


def _build_mime(conn: Any, to: str, subject: str, body: str,
                cc: Optional[str] = None, bcc: Optional[str] = None) -> str:
    mime_msg = MIMEText(body)
    mime_msg["To"] = to
    mime_msg["From"] = getattr(conn, "_email_address", "") or "me"
    mime_msg["Subject"] = subject
    if cc:
        mime_msg["Cc"] = cc
    if bcc:
        mime_msg["Bcc"] = bcc
    return base64.urlsafe_b64encode(mime_msg.as_bytes()).decode("ascii")


_BODY_CHARS = 10_000
_SKIPPED_TAGS = frozenset({"script", "style", "template", "title"})
_VOID_TAGS = frozenset({"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "track", "wbr"})
_PARAGRAPH_TAGS = frozenset({"p", "ul", "ol", "table", "blockquote", "pre", "h1", "h2", "h3", "h4", "h5", "h6"})
_LINE_TAGS = frozenset({"div", "tr", "li", "section", "article", "header", "footer", "hr"})
_IMPLIED_END = {"li": ("li",), "td": ("td", "th"), "th": ("td", "th"), "tr": ("td", "th", "tr")}
#: Nesting followed; real mail stays far below, and every tag searches this list.
_MAX_OPEN_TAGS = 500
_HIDDEN_STYLE = re.compile(
    r"(?:^|;)\s*(?:display\s*:\s*none|visibility\s*:\s*hidden)\s*(?:!\s*important\s*)?(?:;|$)", re.I)
_CSS_COMMENT = re.compile(r"/\*.*?(?:\*/|\Z)", re.S)
#: Invisible padding newsletters put after their preview line.
_INVISIBLE = re.compile("[\u00ad\u034f\u200b-\u200f\u2060\ufeff]")


class _HtmlText(HTMLParser):
    """An email's HTML as the text a reader sees: no scripts, styles or hidden
    elements, one line per block, and each link's address after its text."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.out: List[str] = []
        self._breaks = 0  # line breaks owed before the next text
        self._images = 0  # visible images so far: a link may hold only one of those
        self._open: List[tuple] = []  # (tag, hidden here, link address, start of its text in out, images then)
        # Past _MAX_OPEN_TAGS only a count per tag, and the one hidden element that began there.
        # All of it is inside self._open[-1], so it ends when that does.
        self._deeper: Dict[str, int] = {}
        self._deeper_hidden: Optional[tuple] = None  # (tag, its count when it opened)

    def _hidden(self) -> bool:
        return self._deeper_hidden is not None or bool(self._open and self._open[-1][1])

    def _emit(self, text: str) -> None:
        if self._hidden() or (self._breaks and not text.strip()):
            return
        if self._breaks:
            self.out.append("\n" * self._breaks)
            self._breaks = 0
        self.out.append(text)

    def _break(self, tag: str) -> None:
        if not self._hidden():
            wanted = 2 if tag in _PARAGRAPH_TAGS else 1 if tag in _LINE_TAGS else 0
            self._breaks = max(self._breaks, wanted)

    def _close_implied(self, tag: str) -> None:
        """Close what a browser closes by itself, so an unclosed hidden element
        does not hide the rest of the message."""
        block = tag in _PARAGRAPH_TAGS or tag in _LINE_TAGS
        if self._deeper:
            if block and self._deeper_hidden and self._deeper_hidden[0] == "p":
                self._close_deeper("p")
            return
        if block:
            index = next((i for i, entry in enumerate(self._open) if entry[0] == "p"), None)
            if index is not None:
                del self._open[index:]
        while self._open and self._open[-1][0] in _IMPLIED_END.get(tag, ()):
            self._open.pop()

    def _close_deeper(self, tag: str) -> None:
        if self._deeper_hidden == (tag, self._deeper[tag]):
            self._deeper_hidden = None
        self._deeper[tag] -= 1
        if not self._deeper[tag]:
            del self._deeper[tag]

    def handle_starttag(self, tag: str, attrs: List[tuple]) -> None:
        self._close_implied(tag)
        if tag == "br" and not self._hidden():
            self._breaks = min(self._breaks + 1, 2)
        self._break(tag)
        given = dict(attrs)
        hidden = (self._hidden() or tag in _SKIPPED_TAGS or "hidden" in given
                  or bool(_HIDDEN_STYLE.search(_CSS_COMMENT.sub(" ", given.get("style") or ""))))
        if tag == "li" and not hidden:
            self._emit("- ")
        elif tag in ("td", "th"):
            self._emit(" ")
        if tag == "img" and not hidden:
            self._images += 1
            if (given.get("alt") or "").strip():
                self.handle_data(given["alt"])
        if tag in _VOID_TAGS:
            return
        if len(self._open) >= _MAX_OPEN_TAGS:
            self._deeper[tag] = self._deeper.get(tag, 0) + 1
            if hidden and not self._hidden():
                self._deeper_hidden = (tag, self._deeper[tag])
            return
        href = (given.get("href") or "").strip() if tag == "a" else ""
        self._open.append((tag, hidden, href, len(self.out), self._images))

    def handle_startendtag(self, tag: str, attrs: List[tuple]) -> None:
        self.handle_starttag(tag, attrs)  # HTML ignores the slash: <div/> stays open.

    def handle_endtag(self, tag: str) -> None:
        if tag in self._deeper:
            self._close_deeper(tag)
            self._break(tag)
            return
        for index in range(len(self._open) - 1, -1, -1):
            if self._open[index][0] == tag:
                _tag, hidden, href, start, images = self._open[index]
                del self._open[index:]
                self._deeper.clear()
                self._deeper_hidden = None
                text = "".join(self.out[start:]).strip()
                web_link = href.lower().startswith(("http://", "https://"))
                if web_link and not hidden and (text or self._images > images) and href != text:
                    self._emit(f" ({href})")
                break
        self._break(tag)

    def handle_data(self, data: str) -> None:
        self._emit(re.sub(r"\s+", " ", data))


def html_to_text(html: str) -> str:
    parser = _HtmlText()
    parser.feed(html)
    parser.close()
    text = _INVISIBLE.sub("", "".join(parser.out))
    lines = [re.sub(r"[ \t]+", " ", line).strip() for line in text.split("\n")]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def _part_header(part: Dict[str, Any], name: str) -> str:
    return next((str(h.get("value") or "") for h in part.get("headers") or []
                 if str(h.get("name") or "").lower() == name), "")


def _part_text(part: Dict[str, Any]) -> str:
    data = (part.get("body") or {}).get("data")
    if not data:
        return ""
    found = re.search(r"charset\s*=\s*[\"']?([\w.:-]+)", _part_header(part, "content-type"), re.I)
    raw = base64.urlsafe_b64decode(data)
    try:
        return raw.decode(found.group(1) if found else "utf-8", errors="replace")
    except LookupError:  # a charset Python does not know
        return raw.decode("utf-8", errors="replace")


def _body_texts(payload: Dict[str, Any], mime_type: str) -> List[str]:
    """Every text of that type in the message, attached files left out."""
    disposition = _part_header(payload, "content-disposition").strip().lower()
    if payload.get("filename") or disposition.startswith("attachment"):
        return []
    parts = payload.get("parts") or []
    if parts:
        return [text for part in parts for text in _body_texts(part, mime_type)]
    return [_part_text(payload)] if payload.get("mimeType") == mime_type else []


def readable_body(payload: Dict[str, Any]) -> str:
    """The message as text: its plain-text version, else its HTML converted; "" when it has neither."""
    plain = next((text for text in _body_texts(payload, "text/plain") if text.strip()), "")
    return plain or next(filter(None, map(html_to_text, _body_texts(payload, "text/html"))), "")


def _message_summary(conn: Any, msg_data: Dict[str, Any]) -> Dict[str, Any]:
    headers = msg_data.get("payload", {}).get("headers", [])
    return {
        "id": msg_data.get("id"),
        "thread_id": msg_data.get("threadId"),
        "from": conn._get_header(headers, "From"),
        "to": conn._get_header(headers, "To"),
        "subject": conn._get_header(headers, "Subject"),
        "date": conn._get_header(headers, "Date"),
        "message_id": conn._get_header(headers, "Message-ID"),
        "snippet": msg_data.get("snippet", ""),
        "labels": msg_data.get("labelIds", []),
    }


async def _fetch_summaries(conn: Any, stubs: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    out = []
    for stub in stubs:
        msg_data = await _call(conn._service.users().messages().get(
            userId="me", id=stub["id"], format="metadata",
            metadataHeaders=["From", "To", "Subject", "Date", "Message-ID"],
        ))
        out.append(_message_summary(conn, msg_data))
    return out


Handler = Callable[[Any, Dict[str, Any], Dict[str, Any]], Awaitable[Dict[str, Any]]]
_HANDLERS: Dict[str, Handler] = {}


def _handler(action_id: str) -> Callable[[Handler], Handler]:
    def deco(fn: Handler) -> Handler:
        _HANDLERS[action_id] = fn
        return fn
    return deco


# -- compose ----------------------------------------------------------------

async def _send(conn: Any, body: Dict[str, Any], **facts: Any) -> Dict[str, Any]:
    """Post one email, once. When the answer is lost the mail may have gone, and
    whoever asked is told so; a refusal, or a post that never began, is raised."""
    transport = _no_replay_transport(conn)
    try:
        result = await _call(conn._service.users().messages().send(userId="me", body=body), http=transport)
    except Exception as exc:  # noqa: BLE001 - classified for the caller
        failure = _write_failure(exc, "email", wait_on_429=False)
        # Without a status from Gmail, only the transport knows whether the post began.
        never_began = (_http_status(exc) is None and transport is not None
                       and not transport.http.mail_may_have_gone)
        if failure["outcome"] != "unknown" or never_began:
            raise
        logger.warning("Gmail gave no clear answer to a send: %s", type(exc).__name__)
        return {**failure, "error": f"{failure['error']} It may have been sent. Tell the user to check the Sent "
                                    "folder, and do not send it again unless they ask."}
    return _ok(message_id=result.get("id"), thread_id=result.get("threadId"), **facts)


@_handler("send_email")
async def _send_email(conn, params, ctx):
    to = str(params.get("to") or "").strip()
    subject = str(params.get("subject") or "")
    body = params.get("body")
    if not to or body is None:
        return _err("to, subject, and body are required.")
    raw = _build_mime(conn, to, subject, str(body),
                      cc=params.get("cc"), bcc=params.get("bcc"))
    return await _send(conn, {"raw": raw})


@_handler("reply_email")
async def _reply_email(conn, params, ctx):
    message_id = str(params.get("message_id") or "").strip()
    body = str(params.get("body") or "")
    if not message_id or not body:
        return _err("message_id and body are required.")
    original = await _call(conn._service.users().messages().get(
        userId="me", id=message_id, format="metadata",
        metadataHeaders=["From", "Subject", "Message-ID"],
    ))
    headers = original.get("payload", {}).get("headers", [])
    orig_from = conn._get_header(headers, "From")
    orig_subject = conn._get_header(headers, "Subject")
    orig_message_id = conn._get_header(headers, "Message-ID")
    _, to_email = conn._parse_sender(orig_from)
    send_body = conn._build_reply(
        thread_id=original.get("threadId", message_id),
        message_id=orig_message_id,
        to=to_email,
        subject=orig_subject,
        body=body,
    )
    return await _send(conn, send_body, to=to_email)


@_handler("create_draft")
async def _create_draft(conn, params, ctx):
    to = str(params.get("to") or "").strip()
    subject = str(params.get("subject") or "")
    body = params.get("body")
    if not to or body is None:
        return _err("to, subject, and body are required.")
    raw = _build_mime(conn, to, subject, str(body))
    result = await _call(conn._service.users().drafts().create(
        userId="me", body={"message": {"raw": raw}},
    ))
    return _ok(draft_id=result.get("id"))


# -- read -------------------------------------------------------------------

@_handler("search_messages")
async def _search_messages(conn, params, ctx):
    query = str(params.get("query") or "").strip()
    if not query:
        return _err("query is required.")
    try:
        max_results = max(1, min(50, int(params.get("max_results") or 10)))
    except (TypeError, ValueError):
        max_results = 10
    response = await _call(conn._service.users().messages().list(
        userId="me", q=query, maxResults=max_results,
    ))
    stubs = response.get("messages", []) or []
    return _ok(messages=await _fetch_summaries(conn, stubs), count=len(stubs), query=query)


@_handler("list_messages")
async def _list_messages(conn, params, ctx):
    label = str(params.get("label") or "INBOX").strip()
    try:
        max_results = max(1, min(50, int(params.get("max_results") or 10)))
    except (TypeError, ValueError):
        max_results = 10
    response = await _call(conn._service.users().messages().list(
        userId="me", labelIds=[label], maxResults=max_results,
    ))
    stubs = response.get("messages", []) or []
    return _ok(messages=await _fetch_summaries(conn, stubs), count=len(stubs), label=label)


@_handler("read_message")
async def _read_message(conn, params, ctx):
    message_id = str(params.get("message_id") or "").strip()
    if not message_id:
        return _err("message_id is required.")
    msg_data = await _call(conn._service.users().messages().get(
        userId="me", id=message_id, format="full",
    ))
    summary = _message_summary(conn, msg_data)
    body = await asyncio.to_thread(readable_body, msg_data.get("payload") or {})
    if not body:
        summary.update(body=msg_data.get("snippet", ""), body_is_preview=True)
        return _ok(message=summary)
    try:
        offset = max(0, int(params.get("offset") or 0))
    except (TypeError, ValueError):
        return _err("offset must be a whole number.")
    end = offset + _BODY_CHARS
    summary.update(body=body[offset:end], body_chars=len(body))
    if end < len(body):
        summary["next_offset"] = end
    return _ok(message=summary)


@_handler("get_profile")
async def _get_profile(conn, params, ctx):
    profile = await _call(conn._service.users().getProfile(userId="me"))
    return _ok(profile={
        "email": profile.get("emailAddress"),
        "messages_total": profile.get("messagesTotal"),
        "threads_total": profile.get("threadsTotal"),
    })


# -- organize ---------------------------------------------------------------

@_handler("list_labels")
async def _list_labels(conn, params, ctx):
    response = await _call(conn._service.users().labels().list(userId="me"))
    labels = [{
        "id": lbl.get("id"),
        "name": lbl.get("name"),
        "type": lbl.get("type"),
    } for lbl in response.get("labels", [])]
    return _ok(labels=labels, count=len(labels))


@_handler("create_label")
async def _create_label(conn, params, ctx):
    name = str(params.get("name") or "").strip()
    if not name:
        return _err("name is required.")
    result = await _call(conn._service.users().labels().create(
        userId="me", body={"name": name},
    ))
    return _ok(label_id=result.get("id"), name=result.get("name"))


async def _modify(conn, message_id: str, add: List[str], remove: List[str]) -> Dict[str, Any]:
    if not message_id:
        return _err("message_id is required.")
    body: Dict[str, Any] = {}
    if add:
        body["addLabelIds"] = add
    if remove:
        body["removeLabelIds"] = remove
    if not body:
        return _err("Nothing to change — pass add_labels and/or remove_labels.")
    result = await _call(conn._service.users().messages().modify(
        userId="me", id=message_id, body=body,
    ))
    return _ok(message_id=result.get("id"), labels=result.get("labelIds", []))


@_handler("modify_labels")
async def _modify_labels(conn, params, ctx):
    add = [str(x) for x in (params.get("add_labels") or [])]
    remove = [str(x) for x in (params.get("remove_labels") or [])]
    return await _modify(conn, str(params.get("message_id") or "").strip(), add, remove)


@_handler("mark_read")
async def _mark_read(conn, params, ctx):
    return await _modify(conn, str(params.get("message_id") or "").strip(), [], ["UNREAD"])


@_handler("mark_unread")
async def _mark_unread(conn, params, ctx):
    return await _modify(conn, str(params.get("message_id") or "").strip(), ["UNREAD"], [])


@_handler("archive_message")
async def _archive_message(conn, params, ctx):
    return await _modify(conn, str(params.get("message_id") or "").strip(), [], ["INBOX"])


@_handler("trash_message")
async def _trash_message(conn, params, ctx):
    message_id = str(params.get("message_id") or "").strip()
    if not message_id:
        return _err("message_id is required.")
    result = await _call(conn._service.users().messages().trash(userId="me", id=message_id))
    return _ok(message_id=result.get("id"), trashed=True)


@_handler("untrash_message")
async def _untrash_message(conn, params, ctx):
    message_id = str(params.get("message_id") or "").strip()
    if not message_id:
        return _err("message_id is required.")
    result = await _call(conn._service.users().messages().untrash(userId="me", id=message_id))
    return _ok(message_id=result.get("id"), trashed=False)


# ---------------------------------------------------------------------------
# App-only actions: what the owner approved, performed by the app (#2261)
# ---------------------------------------------------------------------------
#
# Not in GMAIL_ACTIONS and not in _HANDLERS. The gateway tools, the connectors
# API and automation steps only reach execute() with catalog ids (the first
# two check the catalog; automation steps pass no context), and execute()
# dispatches an ``app.`` id only when the context carries APP_CONTEXT_KEY,
# which only app/core/action_executors.py sets. Every failure says whether the
# message could have gone: ``not_sent`` (Gmail refused, or a check failed
# before the send), ``retry`` (nothing sent; try again later) or ``unknown``
# (the send call may have reached Gmail). Anything unexpected carries no
# outcome, which the app treats as ``unknown`` and never resends blindly.

APP_PREFIX = "app."
#: Context key carrying the approved action's id; nothing but the app sets it.
APP_CONTEXT_KEY = "approved_action_id"
_APP_HANDLERS: Dict[str, Handler] = {}
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_APP_MESSAGE_ID = re.compile(r"<aishuffle-[A-Za-z0-9-]{1,80}@[A-Za-z0-9.-]{1,253}>")
_GMAIL_ID = re.compile(r"[A-Za-z0-9_-]{1,128}")
#: Longest References header kept on a reply (oldest ids drop first).
_MAX_REFERENCES = 2000


def _app_handler(action_id: str) -> Callable[[Handler], Handler]:
    def deco(fn: Handler) -> Handler:
        _APP_HANDLERS[action_id] = fn
        return fn
    return deco


def _app_err(outcome: str, message: str, **extra: Any) -> Dict[str, Any]:
    return {"success": False, "outcome": outcome, "error": message, **extra}


def _http_status(exc: BaseException) -> Optional[int]:
    """The HTTP status of a googleapiclient ``HttpError``; None for anything else."""
    try:
        return int(getattr(getattr(exc, "resp", None), "status", None))
    except (TypeError, ValueError):
        return None


def _check_failure(exc: BaseException, what: str) -> Dict[str, Any]:
    """A read before the send failed: nothing was sent."""
    status = _http_status(exc)
    if status == 404:
        return _app_err("not_sent", f"{what} is no longer in the mailbox.", status=status)
    if status is not None and 400 <= status < 500 and status not in (408, 429):
        return _app_err("not_sent", f"Gmail refused to read {what.lower()} (status {status}).", status=status)
    return _app_err("retry", f"Gmail could not be reached to read {what.lower()}.", status=status)


def _write_failure(exc: BaseException, what: str, *, wait_on_429: bool) -> Dict[str, Any]:
    """The write call itself failed: refused, or it may have gone.

    Only a write that is harmless twice (Trash) may wait out a 429 and run
    again. Once a send's POST was written the app never posts it again by
    itself, so a 429 there is a refusal like any other.
    """
    status = _http_status(exc)
    if status == 429:
        if wait_on_429:
            return _app_err("retry", f"Gmail asked to slow down, so the {what} waits.", status=status)
        return _app_err("not_sent", f"Gmail refused the {what} for now because of too many requests.",
                        status=status)
    if status is not None and 400 <= status < 500 and status != 408:
        return _app_err("not_sent", f"Gmail refused the {what} (status {status}).", status=status)
    return _app_err("unknown", f"Gmail did not answer the {what} clearly.", status=status)


def reply_recipient(from_header: str) -> Optional[str]:
    """The one address a reply to a message with this From goes to, or None.

    The same rule at preparation and at send time, so a changed sender is
    noticed rather than followed.
    """
    if not isinstance(from_header, str) or _CONTROL.search(from_header):
        return None
    addresses = [addr for _name, addr in getaddresses([from_header]) if addr]
    if len(addresses) != 1 or addresses[0].count("@") != 1 or any(c.isspace() for c in addresses[0]):
        return None
    return addresses[0]


def _references(original_refs: str, original_id: str) -> str:
    ids = (original_refs or "").split() + ([original_id] if original_id else [])
    while ids and len(" ".join(ids)) > _MAX_REFERENCES:
        ids.pop(0)
    return " ".join(ids)


async def _original(conn: Any, message_id: str) -> Dict[str, Any]:
    """The facts a reply is built from (raises what Gmail raised)."""
    original = await _call(conn._service.users().messages().get(
        userId="me", id=message_id, format="metadata",
        metadataHeaders=["From", "Subject", "Date", "Message-ID", "References"],
    ))
    headers = original.get("payload", {}).get("headers", [])
    sender = conn._get_header(headers, "From")
    rfc822_id = conn._get_header(headers, "Message-ID").strip()
    return {
        "message_id": message_id,
        "thread_id": original.get("threadId") or "",
        "from": sender,
        "recipient": reply_recipient(sender),
        "subject": conn._get_header(headers, "Subject"),
        "date": conn._get_header(headers, "Date"),
        "rfc822_message_id": rfc822_id,
        "references": _references(conn._get_header(headers, "References"), rfc822_id),
    }


def build_app_message(
    *, sender: str, to: List[str], cc: List[str], bcc: List[str], subject: str, body: str,
    message_id: str, date: str, in_reply_to: str = "", references: str = "",
) -> bytes:
    """The exact bytes the app sends: only these headers, the body as UTF-8 base64.

    The ``SMTP`` policy refuses a header value with a line break, so a stored
    field can never add a header. ``Date`` is when it is sent, which is what
    lets a recovery search tell this message from an identical earlier one.
    """
    msg = EmailMessage(policy=policy.SMTP)
    msg["From"] = sender
    msg["To"] = ", ".join(to)
    if cc:
        msg["Cc"] = ", ".join(cc)
    if bcc:
        msg["Bcc"] = ", ".join(bcc)
    msg["Subject"] = subject
    msg["Date"] = date
    msg["Message-ID"] = message_id
    if in_reply_to:
        msg["In-Reply-To"] = in_reply_to
        msg["References"] = references or in_reply_to
    msg.set_content(body, charset="utf-8", cte="base64")
    return msg.as_bytes()


class UnansweredSend(Exception):
    """The connection closed after a request went out and before Gmail answered.

    Not an ``OSError`` or ``HTTPException``, so httplib2's retry loop lets it
    through instead of sending the request again.
    """


_NO_REPLAY_HTTP: Optional[type] = None


def _no_replay_http_class() -> type:
    """An ``httplib2.Http`` that never sends a request again after one went unanswered.

    httplib2 resends a request whose connection closed before the response
    (``BadStatusLine``/``RemoteDisconnected`` on the first try), POST included
    and regardless of ``RETRIES`` or googleapiclient's ``num_retries``: for a
    send that is a second email. Its connections refuse a new request while
    the last one has no response, so the resend raises :class:`UnansweredSend`
    instead. A request after a complete response (google-auth's retry after a
    401 token refresh) still goes, because Gmail answered the first.
    """
    global _NO_REPLAY_HTTP
    if _NO_REPLAY_HTTP is not None:
        return _NO_REPLAY_HTTP
    import urllib.parse

    import httplib2

    def once(base: type, http: Any) -> type:
        class _Once(base):  # type: ignore[misc, valid-type]
            _unanswered = False

            def request(self, method: str, url: str, *args: Any, **kwargs: Any) -> Any:
                if self._unanswered:
                    raise UnansweredSend("The connection to Gmail closed before it answered.")
                self._unanswered = True
                # Told by the request, not the connection: a token refresh may share it.
                if url.split("?")[0].endswith("/messages/send"):
                    http.mail_may_have_gone = True
                return super().request(method, url, *args, **kwargs)

            def getresponse(self, *args: Any, **kwargs: Any) -> Any:
                response = super().getresponse(*args, **kwargs)
                self._unanswered = False
                return response
        return _Once

    class _NoReplayHttp(httplib2.Http):
        #: A send's POST began, and Gmail has not refused it with a complete 401
        #: (the one answer google-auth goes on from, to refresh and post again).
        mail_may_have_gone = False

        def request(self, uri: str, method: str = "GET", body: Any = None, headers: Any = None,
                    redirections: int = httplib2.DEFAULT_MAX_REDIRECTS, connection_type: Any = None) -> Any:
            if connection_type is None:
                connection_type = once(httplib2.SCHEME_TO_CONNECTION[urllib.parse.urlsplit(uri).scheme.lower()], self)
            response, content = super().request(uri, method, body, headers, redirections, connection_type)
            if response.status == 401:
                self.mail_may_have_gone = False
            return response, content

    _NO_REPLAY_HTTP = _NoReplayHttp
    return _NoReplayHttp


def _no_replay_transport(conn: Any) -> Any:
    """A fresh authorized transport for one send, or None without credentials.

    Only sending mail uses it; every other call keeps the service's own
    transport. It shares the connected credentials (as ``build_thread_client``
    does), follows no redirects and never resends an unanswered request.
    """
    credentials = getattr(conn, "_credentials", None)
    if credentials is None:
        return None
    import socket

    import google_auth_httplib2
    from googleapiclient.http import DEFAULT_HTTP_TIMEOUT_SEC

    inner = _no_replay_http_class()(timeout=socket.getdefaulttimeout() or DEFAULT_HTTP_TIMEOUT_SEC)
    inner.follow_redirects = False
    # AuthorizedHttp keeps google-auth's refresh-and-retry on 401: a complete 401
    # answer is Gmail refusing the credentials before taking the mail, so the
    # retry is allowed, at most the library's own limit (two refreshes).
    return google_auth_httplib2.AuthorizedHttp(credentials, http=inner)


def _send_date() -> str:
    """Now, as the Date header the SMTP policy writes back unchanged."""
    return format_datetime(datetime.now(timezone.utc).replace(microsecond=0))


def _str_list(value: Any) -> Optional[List[str]]:
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        return None
    return value


def _mailbox_changed(conn: Any, shown: str) -> Optional[Dict[str, Any]]:
    """A refusal when the connection no longer signs in as the mailbox the card showed."""
    mailbox = str(getattr(conn, "_email_address", "") or "")
    if mailbox and shown and mailbox.lower() == shown.lower():
        return None
    return _app_err("not_sent", f"This Gmail connection now signs in as {mailbox or 'an unknown address'}, "
                    f"not {shown or 'the mailbox'} as the card showed.", code="account_changed")


@_app_handler("app.reply_context")
async def _app_reply_context(conn, params, ctx):
    """Read-only: who a reply to ``message_id`` goes to, and its threading headers."""
    message_id = str(params.get("message_id") or "").strip()
    if not _GMAIL_ID.fullmatch(message_id):
        return _app_err("not_sent", "That is not a Gmail message id.")
    try:
        facts = await _original(conn, message_id)
    except Exception as exc:  # noqa: BLE001 - classified for the caller
        return _check_failure(exc, "The message to reply to")
    return _ok(**facts)


@_app_handler("app.send")
async def _app_send(conn, params, ctx):
    """Send exactly the approved fields, with the app's own Message-ID.

    A reply is sent only while the original message's sender, thread and
    Message-ID are still the ones the card was prepared from.
    """
    sender = str(params.get("from") or "")
    to, cc, bcc = (_str_list(params.get(k)) for k in ("to", "cc", "bcc"))
    subject, body = params.get("subject"), params.get("body")
    message_id = str(params.get("message_id_header") or "")
    if (to is None or cc is None or bcc is None or not to or not isinstance(subject, str)
            or not isinstance(body, str) or not body.strip()
            or not _APP_MESSAGE_ID.fullmatch(message_id)):
        return _app_err("not_sent", "The stored email is incomplete, so it was not sent.")
    if any(_CONTROL.search(v) for v in [sender, subject, *to, *cc, *bcc]):
        return _app_err("not_sent", "The stored email has a line break in a header, so it was not sent.")
    refused = _mailbox_changed(conn, sender)
    if refused:
        return refused
    reply = params.get("reply")
    send_body: Dict[str, Any] = {}
    in_reply_to = references = ""
    if reply is not None:
        if not isinstance(reply, dict) or not _GMAIL_ID.fullmatch(str(reply.get("message_id") or "")):
            return _app_err("not_sent", "The stored reply is incomplete, so it was not sent.")
        try:
            facts = await _original(conn, str(reply["message_id"]))
        except Exception as exc:  # noqa: BLE001 - classified for the caller
            return _check_failure(exc, "The message this replies to")
        stored = str(reply.get("recipient") or "")
        now = facts["recipient"]
        if not now or now.lower() != stored.lower() or [a.lower() for a in to] != [stored.lower()]:
            return _app_err("not_sent", f"The message this replies to now comes from {now or 'no clear address'}, "
                            f"not {stored} as the card showed.", code="recipient_changed")
        if (facts["thread_id"] != str(reply.get("thread_id") or "")
                or facts["rfc822_message_id"] != str(reply.get("rfc822_message_id") or "")):
            return _app_err("not_sent", "The message this replies to changed since the card was shown.",
                            code="original_changed")
        in_reply_to = facts["rfc822_message_id"]
        references = str(reply.get("references") or "")
        if _CONTROL.search(in_reply_to) or _CONTROL.search(references):
            return _app_err("not_sent", "The original message has a malformed header, so no reply was sent.")
        send_body["threadId"] = facts["thread_id"]
    try:
        raw = build_app_message(sender=sender, to=to, cc=cc, bcc=bcc, subject=subject, body=body,
                                message_id=message_id, date=_send_date(),
                                in_reply_to=in_reply_to, references=references)
    except (ValueError, TypeError) as exc:
        return _app_err("not_sent", f"The stored email could not be written as a message ({exc}).")
    send_body["raw"] = base64.urlsafe_b64encode(raw).decode("ascii")
    transport = _no_replay_transport(conn)
    if transport is None:
        return _app_err("retry", "Gmail connector is not connected.")
    request = conn._service.users().messages().send(userId="me", body=send_body)
    try:
        # One POST at most: an unanswered send surfaces as "unknown", never a resend.
        result = await asyncio.to_thread(request.execute, http=transport, num_retries=0)
    except Exception as exc:  # noqa: BLE001 - classified for the caller
        return _write_failure(exc, "email", wait_on_429=False)
    return _ok(message_id=result.get("id"), thread_id=result.get("threadId"), rfc822_message_id=message_id)


@_app_handler("app.trash")
async def _app_trash(conn, params, ctx):
    """Move one message to Trash (reversible; Gmail purges Trash after ~30 days)."""
    message_id = str(params.get("message_id") or "").strip()
    if not _GMAIL_ID.fullmatch(message_id):
        return _app_err("not_sent", "That is not a Gmail message id.")
    refused = _mailbox_changed(conn, str(params.get("from") or ""))
    if refused:
        return refused
    try:
        result = await _call(conn._service.users().messages().trash(userId="me", id=message_id))
    except Exception as exc:  # noqa: BLE001 - classified for the caller
        if _http_status(exc) == 404:
            return _app_err("not_sent", "That message is no longer in the mailbox.", status=404)
        return _write_failure(exc, "move to Trash", wait_on_429=True)
    labels = result.get("labelIds")
    if isinstance(labels, list) and "TRASH" not in labels:
        return _app_err("unknown", "Gmail answered without putting the message in Trash.")
    return _ok(message_id=result.get("id") or message_id, trashed=True)


# ---------------------------------------------------------------------------
# Dispatch
# ---------------------------------------------------------------------------

async def execute(
    conn: Any,
    action_id: str,
    params: Optional[Dict[str, Any]],
    context: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Dispatch one catalog action (or, for the app only, an ``app.`` one) against a live GmailConnector."""
    if action_id.startswith(APP_PREFIX):
        # Only the app's own executors pass the marker; any other caller gets "unknown".
        marked = isinstance(context, dict) and bool(context.get(APP_CONTEXT_KEY))
        handler = _APP_HANDLERS.get(action_id) if marked else None
    else:
        handler = _HANDLERS.get(action_id)
    if handler is None:
        return _err(f"Unknown action: {action_id}")
    if getattr(conn, "_service", None) is None:
        return _err("Gmail connector is not connected.")
    try:
        return await handler(conn, params or {}, context or {})
    except Exception as e:
        logger.exception("Gmail action %s failed", action_id)
        return _err(f"Action '{action_id}' failed: {e}")


def missing_handlers() -> List[str]:
    return [a.id for a in GMAIL_ACTIONS if a.id not in _HANDLERS]
