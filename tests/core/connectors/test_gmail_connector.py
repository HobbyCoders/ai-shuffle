"""GmailConnector against a fake Gmail API service object.

The connector talks to googleapiclient's ``Resource`` (``service.users()
.messages().send(...).execute()``), so the fake here reproduces that call
chain, records every request and returns realistic Gmail v1 payloads.
Upstream failures are real ``googleapiclient.errors.HttpError`` instances.
No network, no OAuth. The gateway handlers in gmail_actions.py are covered
elsewhere; this file covers gmail.py itself.
"""

import base64
import email
from unittest.mock import AsyncMock, MagicMock

import httplib2
import pytest
from googleapiclient import discovery
from googleapiclient.errors import HttpError

from app.core.connectors import gmail as gmail_module
from app.core.connectors import gmail_actions
from app.core.connectors.base import SIGN_IN_AGAIN_MESSAGE, ConnectorStatus, OutgoingMessage
from app.core.connectors.gmail import GmailConnector

CONFIG = {"client_id": "cid.apps.googleusercontent.com", "client_secret": "sec", "refresh_token": "1//rt"}


def http_error(status, message="error"):
    return HttpError(httplib2.Response({"status": str(status)}),
                     ('{"error": {"code": %d, "message": "%s"}}' % (status, message)).encode())


def b64(text):
    return base64.urlsafe_b64encode(text.encode()).decode()


def full_message(mid, sender="Alice Example <alice@example.com>", subject="Quarterly numbers",
                 body="Hi there", labels=("INBOX", "UNREAD")):
    return {
        "id": mid, "threadId": f"thr-{mid}", "labelIds": list(labels), "snippet": body[:40],
        "payload": {
            "mimeType": "multipart/alternative",
            "headers": [
                {"name": "From", "value": sender},
                {"name": "Subject", "value": subject},
                {"name": "Message-ID", "value": f"<{mid}@mail.example.com>"},
            ],
            "parts": [
                {"mimeType": "text/plain", "body": {"data": b64(body)}},
                {"mimeType": "text/html", "body": {"data": b64(f"<p>{body}</p>")}},
            ],
        },
    }


class _Call:
    def __init__(self, fn):
        self._fn = fn

    def execute(self):
        return self._fn()


class FakeGmail:
    """Minimal stand-in for ``build("gmail", "v1", ...)``."""

    def __init__(self, messages=None, email_address="me@example.com"):
        self.store = {m["id"]: m for m in (messages or [])}
        self.email_address = email_address
        self.unread = [m["id"] for m in (messages or [])]
        self.sent = []
        self.modified = []
        self.list_calls = []
        self.get_calls = []
        self.fail = {}  # op -> exception (or list of exceptions, consumed in order)

    def _maybe_fail(self, op):
        err = self.fail.get(op)
        if isinstance(err, list):
            if err:
                raise err.pop(0)
            return
        if err is not None:
            raise err

    # Resource chain -----------------------------------------------------
    def users(self):
        return self

    def messages(self):
        return self

    def getProfile(self, userId):
        def run():
            self._maybe_fail("profile")
            return {"emailAddress": self.email_address, "messagesTotal": 42, "historyId": "1"}
        return _Call(run)

    def list(self, **kwargs):
        def run():
            self.list_calls.append(kwargs)
            self._maybe_fail("list")
            ids = self.unread[: kwargs.get("maxResults", 100)]
            return {"messages": [{"id": i, "threadId": f"thr-{i}"} for i in ids], "resultSizeEstimate": len(ids)}
        return _Call(run)

    def get(self, userId, id, **kwargs):
        def run():
            self.get_calls.append((id, kwargs))
            self._maybe_fail("get")
            if id not in self.store:
                raise http_error(404, "Requested entity was not found.")
            return self.store[id]
        return _Call(run)

    def send(self, userId, body):
        def run():
            self._maybe_fail("send")
            self.sent.append(body)
            return {"id": f"sent-{len(self.sent)}", "threadId": body.get("threadId", "new-thread"), "labelIds": ["SENT"]}
        return _Call(run)

    def modify(self, userId, id, body):
        def run():
            self._maybe_fail("modify")
            self.modified.append((id, body))
            return {"id": id}
        return _Call(run)

    # helpers ------------------------------------------------------------
    def sent_mime(self, i=-1):
        return email.message_from_bytes(base64.urlsafe_b64decode(self.sent[i]["raw"]))


def make_gmail(service=None, *, config=None, on_trigger=None):
    conn = GmailConnector(
        connector_id="gm-1", connector_type="gmail", config={**CONFIG, **(config or {})},
        on_incoming_message=AsyncMock(), on_permission_response=AsyncMock(), on_trigger=on_trigger,
    )
    conn._service = service
    conn._email_address = "me@example.com"
    return conn


async def send(conn, text, chat="thr-1", reply_to=None):
    return await conn.send_message(OutgoingMessage(platform_chat_id=chat, text=text, reply_to_message_id=reply_to))


# ---------------------------------------------------------------------------
# Parsing helpers
# ---------------------------------------------------------------------------

class TestParsing:
    def test_extract_body_simple_and_multipart(self):
        assert GmailConnector._extract_body({"mimeType": "text/plain", "body": {"data": b64("plain")}}) == "plain"
        assert GmailConnector._extract_body({"mimeType": "text/plain", "body": {}}) == ""
        assert GmailConnector._extract_body(full_message("m")["payload"]) == "Hi there"

    def test_extract_body_nested_and_html_only(self):
        nested = {"mimeType": "multipart/mixed", "parts": [
            {"mimeType": "multipart/alternative", "parts": [
                {"mimeType": "text/html", "body": {"data": b64("<b>x</b>")}},
                {"mimeType": "text/plain", "body": {"data": b64("nested plain")}},
            ]},
            {"mimeType": "application/pdf", "body": {"attachmentId": "a1"}},
        ]}
        assert GmailConnector._extract_body(nested) == "nested plain"
        html_only = {"mimeType": "multipart/alternative", "parts": [
            {"mimeType": "text/html", "body": {"data": b64("<b>x</b>")}},
        ]}
        assert GmailConnector._extract_body(html_only) == ""


    @staticmethod
    async def _read(payload, snippet="Thank you for applying…", **params):
        service = MagicMock()
        service.users.return_value.messages.return_value.get.return_value.execute.return_value = {
            "id": "m1", "threadId": "t1", "snippet": snippet, "payload": payload,
        }
        result = await make_gmail(service).execute_action("read_message", {"message_id": "m1", **params}, {})
        assert result["success"], result
        return result["message"]

    @pytest.mark.asyncio
    async def test_read_message_returns_the_whole_html_only_email(self):
        """An email with no plain-text part came back as Gmail's short preview."""
        page = """<html><head><title>T</title><style>p{color:red}</style></head><body>
            <div style="display:none">preheader</div>
            <p>Thank you for applying.</p><p>Next&nbsp;step:<br>link your account
            <a href="https://jobs.example.com/link?a=1&amp;b=2">here</a>.</p>
            <ul><li>First</li><li>Second</li></ul>
            <table><tr><td>Role</td><td>Analyst</td></tr></table><script>x()</script></body></html>"""
        message = await self._read({"mimeType": "multipart/alternative", "parts": [
            {"mimeType": "text/html", "body": {"data": b64(page)}}]})
        assert message["body"] == (
            "Thank you for applying.\n\nNext step:\n"
            "link your account here (https://jobs.example.com/link?a=1&b=2).\n\n"
            "- First\n- Second\n\nRole Analyst")
        assert "body_is_preview" not in message

    @pytest.mark.asyncio
    async def test_read_message_prefers_plain_text_but_not_an_empty_or_attached_one(self):
        html = {"mimeType": "text/html", "body": {"data": b64("<p>From HTML</p>")}}
        plain = {"mimeType": "text/plain", "body": {"data": b64("From plain")}}
        blank = {"mimeType": "text/plain", "body": {"data": b64(" \r\n ")}}
        attached = {"mimeType": "text/plain", "filename": "log.txt", "body": {"data": b64("log")}}

        async def body(*parts):
            return (await self._read({"mimeType": "multipart/mixed", "parts": list(parts)}))["body"]

        assert await body(html, plain) == "From plain"
        assert await body(blank, html) == "From HTML"
        assert await body(attached, html) == "From HTML"

    @pytest.mark.asyncio
    async def test_read_message_uses_the_parts_own_charset(self):
        data = base64.urlsafe_b64encode("Grüße".encode("iso-8859-1")).decode()
        message = await self._read({
            "mimeType": "text/html", "body": {"data": data},
            "headers": [{"name": "Content-Type", "value": 'text/html; charset="ISO-8859-1"'}]})
        assert message["body"] == "Grüße"

    @pytest.mark.asyncio
    async def test_read_message_says_when_it_is_only_a_preview(self):
        message = await self._read({"mimeType": "multipart/mixed", "parts": [
            {"mimeType": "application/pdf", "filename": "a.pdf", "body": {"attachmentId": "a1"}}]})
        assert message["body"] == "Thank you for applying…" and message["body_is_preview"] is True

    @pytest.mark.asyncio
    async def test_read_message_pages_through_a_long_email(self):
        text = "".join(str(i % 10) for i in range(23_000))
        payload = {"mimeType": "text/plain", "body": {"data": b64(text)}}
        first = await self._read(payload)
        assert (len(first["body"]), first["body_chars"], first["next_offset"]) == (10_000, 23_000, 10_000)
        second = await self._read(payload, offset=first["next_offset"])
        last = await self._read(payload, offset=second["next_offset"])
        assert first["body"] + second["body"] + last["body"] == text
        assert "next_offset" not in last

    def test_unclosed_and_misnested_html_keeps_the_text(self):
        html = "<p hidden>no<div>one<b>two</div>three<br/><p>four<style>x</style>five"
        assert "".join(gmail_actions.html_to_text(html).split()) == "onetwothreefourfive"
        assert gmail_actions.html_to_text("<table><tr><td>a<td>b<tr><td>c</table>d") == "a b\nc\n\nd"

    @pytest.mark.parametrize("html, text", [
        # </head> and <body> are optional tags.
        ("<html><head><title>T</title><p>Your interview is Tuesday.</p></html>", "Your interview is Tuesday."),
        ("<head><title>T</title>Hello", "Hello"),
        # A button that is only a picture; a tracking pixel says nothing.
        ('Go: <a href="https://e.example/c"><img alt="Confirm" src="b.png"></a>', "Go: Confirm (https://e.example/c)"),
        ('Go: <a href="https://e.example/c"><img src="b.png"></a>', "Go: (https://e.example/c)"),
        ('Go<a href="https://e.example/c"><img style="display:none" alt="x"></a><img src="t.gif" alt="">', "Go"),
        # Only the real properties hide.
        ('<div style="backface-visibility:hidden">Receipt</div>', "Receipt"),
        ('<div style="display:none/* preheader */;">x</div>Receipt', "Receipt"),
        ('<div style="/* display:none; */color:red">Receipt</div>', "Receipt"),
        ('<i style="color:red; Visibility : hidden !important">x</i>Receipt', "Receipt"),
    ])
    def test_html_a_reader_sees(self, html, text):
        assert gmail_actions.html_to_text(html) == text

    @pytest.mark.parametrize("hidden", [
        "<script>secret()</script>", "<span hidden>secret</span>", "<div hidden><div>a</div>secret</div>",
        "<p hidden>secret<div>",
    ])
    def test_hidden_text_stays_hidden_past_the_nesting_limit(self, hidden):
        limit = gmail_actions._MAX_OPEN_TAGS
        text = gmail_actions.html_to_text("<div>" * (limit + 5) + hidden + "seen" + "</div>" * 9 + "after")
        assert text.split() == ["seen", "after"]
        # The hidden item is the last one tracked; the list inside it is past the limit.
        nested = "<ul><li hidden><ul><li>secret</li></ul></li></ul>seen"
        for depth in range(limit - 4, limit + 2):
            assert gmail_actions.html_to_text("<div>" * depth + nested + "</div>" * depth) == "seen"
        # An unclosed deep paragraph does not change how the rest is read.
        rest = "<div>" * limit + "<p>a" + "</div>" * limit + "<p hidden>secret<p>seen"
        assert gmail_actions.html_to_text(rest).split() == ["a", "seen"]
        inside = "<div hidden>" + "<div>" * (limit + 5) + "</div>" * (limit + 5) + "secret</div>seen"
        assert gmail_actions.html_to_text(inside) == "seen"

    @pytest.mark.asyncio
    async def test_read_message_skips_a_nameless_attached_text_part(self):
        attached = {"mimeType": "text/plain", "filename": "", "body": {"data": b64("log")},
                    "headers": [{"name": "Content-Disposition", "value": "Attachment"}]}
        html = {"mimeType": "text/html", "body": {"data": b64("<p>From HTML</p>")}}
        message = await self._read({"mimeType": "multipart/mixed", "parts": [attached, html]})
        assert message["body"] == "From HTML"

    def test_tag_nesting_is_followed_only_so_deep(self):
        """A mail of unclosed tags must not take minutes to read."""
        parser = gmail_actions._HtmlText()
        parser.feed("<div><b>w" * 5_000)
        parser.close()
        assert len(parser._open) == gmail_actions._MAX_OPEN_TAGS
        assert "".join(parser.out).count("w") == 5_000

    def test_build_reply_threading_headers(self):
        conn = make_gmail()
        body = conn._build_reply("thr-9", "<abc@mail>", "alice@example.com", "Re: Lunch", "Sure")
        assert body["threadId"] == "thr-9"
        mime = email.message_from_bytes(base64.urlsafe_b64decode(body["raw"]))
        assert mime["Subject"] == "Re: Lunch"  # not doubled
        assert mime["In-Reply-To"] == "<abc@mail>" and mime["References"] == "<abc@mail>"
        assert mime["From"] == "me@example.com" and mime["To"] == "alice@example.com"
        other = conn._build_reply("t", "<x>", "a@b", "Lunch", "Sure")
        assert email.message_from_bytes(base64.urlsafe_b64decode(other["raw"]))["Subject"] == "Re: Lunch"


# ---------------------------------------------------------------------------
# connect / disconnect
# ---------------------------------------------------------------------------

class TestConnect:
    async def test_connect_without_watch_does_not_poll(self, monkeypatch):
        svc = FakeGmail([full_message("m1")])
        monkeypatch.setattr(discovery, "build", MagicMock(return_value=svc))
        conn = make_gmail()
        conn._email_address = ""
        assert await conn.connect() is True
        assert conn._email_address == "me@example.com"
        assert conn._poll_task is None and svc.list_calls == []
        discovery.build.assert_called_once()
        assert discovery.build.call_args.args == ("gmail", "v1")
        creds = discovery.build.call_args.kwargs["credentials"]
        assert creds.refresh_token == "1//rt" and creds.client_id == CONFIG["client_id"]

    async def test_connect_with_watch_seeds_and_polls(self, monkeypatch):
        svc = FakeGmail([full_message("m1"), full_message("m2")])
        monkeypatch.setattr(discovery, "build", MagicMock(return_value=svc))
        conn = make_gmail(config={"watch_inbox": "True", "labels": "INBOX, IMPORTANT ,", "max_results": "5",
                                  "poll_interval_seconds": "3600"})
        assert await conn.connect() is True
        assert conn._seen_message_ids == {"m1", "m2"}
        assert svc.list_calls[0] == {"userId": "me", "q": "is:unread", "labelIds": ["INBOX", "IMPORTANT"], "maxResults": 5}
        assert conn._poll_task is not None
        await conn.disconnect()
        assert conn._service is None and conn.status == ConnectorStatus.DISCONNECTED
        assert conn._poll_task.done()

    async def test_seed_failure_is_tolerated(self, monkeypatch):
        svc = FakeGmail()
        svc.fail["list"] = http_error(503, "Backend Error")
        monkeypatch.setattr(discovery, "build", MagicMock(return_value=svc))
        conn = make_gmail(config={"watch_inbox": "true", "poll_interval_seconds": "3600"})
        assert await conn.connect() is True
        assert conn._seen_message_ids == set()
        await conn.disconnect()

    async def test_revoked_refresh_token_fails_connect(self, monkeypatch):
        svc = FakeGmail()
        svc.fail["profile"] = http_error(401, "Request had invalid authentication credentials.")
        monkeypatch.setattr(discovery, "build", MagicMock(return_value=svc))
        conn = make_gmail()
        assert await conn.connect() is False
        assert conn.status == ConnectorStatus.ERROR
        assert "401" in conn.status_message

    async def test_revoked_sign_in_asks_to_sign_in_again(self, monkeypatch):
        from google.auth.exceptions import RefreshError

        svc = FakeGmail()
        svc.fail["profile"] = RefreshError(
            "invalid_grant: Token has been expired or revoked.",
            {"error": "invalid_grant", "error_description": "Token has been expired or revoked."})
        monkeypatch.setattr(discovery, "build", MagicMock(return_value=svc))
        conn = make_gmail()
        assert await conn.connect() is False
        assert conn.status_message == SIGN_IN_AGAIN_MESSAGE


# ---------------------------------------------------------------------------
# send_message
# ---------------------------------------------------------------------------

class TestSendMessage:

    async def test_reply_mode_threads_to_original_sender(self):
        svc = FakeGmail([full_message("m1")])
        conn = make_gmail(svc)
        assert await send(conn, "Thanks!", chat="thr-m1", reply_to="m1") is True
        assert svc.get_calls == [("m1", {"format": "metadata", "metadataHeaders": ["From", "Subject", "Message-ID"]})]
        assert svc.sent[0]["threadId"] == "thr-m1"
        mime = svc.sent_mime()
        assert mime["To"] == "alice@example.com"
        assert mime["Subject"] == "Re: Quarterly numbers"
        assert mime["In-Reply-To"] == "<m1@mail.example.com>"
        assert mime.get_payload(decode=True).decode() == "Thanks!"


    async def test_reply_fallback_does_not_use_email_as_thread_id(self):
        svc = FakeGmail()
        conn = make_gmail(svc)
        await send(conn, "ok", chat="bob@example.com", reply_to="gone")
        assert "threadId" not in svc.sent[0]

    async def test_reply_long_text_is_chunked(self):
        svc = FakeGmail([full_message("m1")])
        conn = make_gmail(svc)
        assert await send(conn, "word " * 2000, chat="thr-m1", reply_to="m1") is True
        assert len(svc.sent) == 3
        assert all(b["threadId"] == "thr-m1" for b in svc.sent)

    async def test_new_message_with_headers_in_text(self):
        svc = FakeGmail()
        conn = make_gmail(svc)
        assert await send(conn, "To: carol@example.com\nSubject: Status\n\nAll green.", chat="thr-7") is True
        mime = svc.sent_mime()
        assert (mime["To"], mime["Subject"], mime["From"]) == ("carol@example.com", "Status", "me@example.com")
        assert mime.get_payload(decode=True).decode() == "All green."
        assert svc.sent[0]["threadId"] == "thr-7"


    async def test_no_recipient_is_refused(self):
        svc = FakeGmail()
        assert await send(make_gmail(svc), "hello", chat="thr-1") is False
        assert svc.sent == []

    async def test_header_injection_is_not_sent(self):
        svc = FakeGmail()
        text = "To: carol@example.com\nBcc: attacker@evil.test\nSubject: hi\n\nbody"
        assert await send(make_gmail(svc), text) is False
        assert svc.sent == []

    @pytest.mark.parametrize("status", [400, 403, 429, 500])
    async def test_upstream_error_returns_false(self, status):
        svc = FakeGmail()
        svc.fail["send"] = http_error(status)
        assert await send(make_gmail(svc), "hi", chat="erin@example.com") is False


# ---------------------------------------------------------------------------
# Notifications / mark_as_read
# ---------------------------------------------------------------------------

class TestNotifications:


    async def test_mark_as_read(self):
        svc = FakeGmail()
        conn = make_gmail(svc)
        await conn.mark_as_read("thr", "m9")
        assert svc.modified == [("m9", {"removeLabelIds": ["UNREAD"]})]
        svc.fail["modify"] = http_error(404)
        await conn.mark_as_read("thr", "m10")  # swallowed
        await make_gmail(None).mark_as_read("thr", "m11")  # no service: no-op


# ---------------------------------------------------------------------------
# Polling
# ---------------------------------------------------------------------------

class TestPolling:
    async def test_new_unread_emits_trigger_once(self):
        on_trigger = AsyncMock()
        svc = FakeGmail([full_message("m1"), full_message("m2", sender="bob@example.com", subject="Hey")])
        conn = make_gmail(svc, config={"labels": "INBOX", "max_results": "10"}, on_trigger=on_trigger)
        conn._seen_message_ids = {"m1"}
        await conn._check_for_new_messages()
        await conn._check_for_new_messages()  # m2 now seen: no duplicate
        on_trigger.assert_awaited_once()
        _, trigger_id, payload = on_trigger.await_args.args
        assert trigger_id == "email_received"
        assert payload == {"from": "bob@example.com", "subject": "Hey", "snippet": "Hi there",
                           "message_id": "m2", "labels": ["INBOX", "UNREAD"]}
        # Mail content is data: it never becomes an incoming chat message.
        conn._on_incoming_message.assert_not_awaited()

    async def test_one_bad_message_does_not_block_the_rest(self):
        on_trigger = AsyncMock()
        svc = FakeGmail([full_message("m1"), full_message("m2")])
        svc.fail["get"] = [http_error(500)]
        conn = make_gmail(svc, on_trigger=on_trigger)
        await conn._check_for_new_messages()
        assert [c.args[2]["message_id"] for c in on_trigger.await_args_list] == ["m2"]
        assert conn._seen_message_ids == {"m1", "m2"}


# ---------------------------------------------------------------------------
# Tool shim / test_connection
# ---------------------------------------------------------------------------

class TestMisc:

    async def test_test_connection(self, monkeypatch):
        monkeypatch.setattr(discovery, "build", MagicMock(return_value=FakeGmail(email_address="owner@example.com")))
        assert await make_gmail().test_connection() == {"success": True, "message": "Authenticated as owner@example.com"}

        bad = FakeGmail()
        bad.fail["profile"] = http_error(403, "insufficient scopes")
        monkeypatch.setattr(discovery, "build", MagicMock(return_value=bad))
        res = await make_gmail().test_connection()
        assert res["success"] is False and "403" in res["message"]

        monkeypatch.setattr(gmail_module, "GMAIL_AVAILABLE", False)
        res = await make_gmail().test_connection()
        assert res["success"] is False and "not installed" in res["message"]
