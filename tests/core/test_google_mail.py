"""Gmail through Google's own servers: the inbox watch, the approved send, the 30-day expiry.

Issue 2261, slice g-mail. Google is the g-access fake (an ``httpx.MockTransport``
serving the token endpoint and the MCP servers) extended with state: drafts
that can change, a send that removes its draft the way Gmail does, and a
search over threads. Nothing here reaches the network. Duties are created
the real way (``watches.create_from_conversation``) in the agent's own
conversation; actions go through ``agent_actions.prepare``, ``decide`` and the
executor pass.
"""
from __future__ import annotations

import asyncio
import base64
import json
import os
import re
import uuid
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from typing import Any

import httpx
import pytest
from pytest import MonkeyPatch
from unittest.mock import AsyncMock

from app.core import agent_actions, agent_brief, session_modes, watches
from app.core import google_workspace as gw
from app.core.google_workspace import backend, mail_source, retention, send
from app.core.session_modes import work_session_id
from app.db import agent_actions as action_store
from app.db import agent_posts, database, owner_agents, session_events
from app.db import watches as watch_store
from app.db.base import get_db
from tests.core.test_duty_runs import allow as allow
from tests.core.test_google_workspace import FakeGoogle, _sign_in
from tests.core.test_google_workspace import google as google
from tests.core.test_watch_duties import chat as chat
from tests.core.test_watches import owner as owner
from tests.core.test_morning_brief import fire_brief, make_brief, morning, quiet_now, this_morning

NOW = 1_800_000_000.0


#: Google's get_draft reference: RAW "is only supported for body-only drafts
#: without attachments or non-body MIME parts".
RAW_REFUSED = "RAW format is only supported for body-only drafts without attachments or non-body MIME parts."


ACCOUNT = "owner@example.test"  # The signed-in address (tests.core.test_google_workspace).
#: Draft keys that shape only the RAW copy, never Google's FULL_CONTENT answer.
RAW_ONLY = ("attachments", "raw", "from", "headers", "params", "cte")


def _raw(draft: dict[str, Any]) -> str:
    """The draft as MIME, the way Gmail would build it (text part, HTML alternative).

    ``from`` (default the account), extra ``headers`` (a dict, or a list of
    pairs to repeat one), Content-Type ``params`` and the transfer encoding
    ``cte`` shape the RAW copy only.
    """
    message = EmailMessage()
    message["From"] = draft.get("from", ACCOUNT)
    message["To"] = ", ".join(draft["toRecipients"])
    if draft.get("ccRecipients"):
        message["Cc"] = ", ".join(draft["ccRecipients"])
    if draft.get("bccRecipients"):
        message["Bcc"] = ", ".join(draft["bccRecipients"])
    message["Subject"] = draft["subject"]
    headers = draft.get("headers") or {}
    for name, value in (headers.items() if isinstance(headers, dict) else headers):
        message[name] = value
    if draft["plaintextBody"] or not draft["htmlBody"]:
        message.set_content(draft["plaintextBody"], cte=draft.get("cte"))
    for name, value in (draft.get("params") or {}).items():
        message.set_param(name, value)
    if draft["htmlBody"]:
        if draft["plaintextBody"]:
            message.add_alternative(draft["htmlBody"], subtype="html")
        else:
            message.set_content(draft["htmlBody"], subtype="html")
    return base64.urlsafe_b64encode(message.as_bytes()).decode().rstrip("=")


class Gmail(FakeGoogle):
    """The fake with Gmail state: drafts, sent mail and threads, behaving as Google documents.

    RAW is refused for a draft with attachments; a sent draft's id is gone,
    so a second send of it fails; sent mail can be searched (``in:sent``) and
    read (``get_thread``).
    """

    def __init__(self) -> None:
        super().__init__()
        self.drafts: dict[str, dict[str, Any]] = {}
        self.sent: list[str] = []
        self.sent_mail: list[dict[str, Any]] = []
        self.threads: list[dict[str, Any]] = []
        self.omitted = 0
        self.queries: list[str] = []
        self.send_answer = "ok"  # ok | approval | refused | lost | timeout | empty | text
        self.before_send: Any = None  # called with the draft id when send_message arrives
        self.pages_read: list[str] = []  # each search page's token ('' for the first)
        self.fail_tokens: set[str] = set()  # a search for one of these fails once (503)

    def draft(self, draft_id: str = "d1", **changes: Any) -> dict[str, Any]:
        draft = {"id": draft_id, "threadId": "t-" + draft_id, "messageId": "m-" + draft_id,
                 "toRecipients": ["dana@example.com"], "ccRecipients": [], "bccRecipients": [],
                 "subject": "Re: License key", "plaintextBody": "Hi Dana, here it is.", "htmlBody": "",
                 "attachments": []}
        draft.update(changes)
        self.drafts[draft_id] = draft
        return draft

    def send_by_hand(self, draft_id: str) -> None:
        """The owner sends the draft from Gmail himself."""
        draft = self.drafts.pop(draft_id)
        self.sent_mail.append({"id": "own-" + draft_id, "threadId": draft["threadId"], "labelIds": ["SENT"],
                               "toRecipients": draft["toRecipients"], "subject": draft["subject"],
                               "plaintextBody": draft["plaintextBody"],
                               "internalDate": str(int(datetime.now(timezone.utc).timestamp() * 1000))})

    @staticmethod
    def _reply(rpc_id: Any, result: dict[str, Any], *, error: bool = False) -> httpx.Response:
        content = [{"type": "text", "text": json.dumps(result) if not error else result["text"]}]
        body: dict[str, Any] = {"content": content}
        if error:
            body["isError"] = True
        else:
            body["structuredContent"] = result
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": rpc_id, "result": body})

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if not request.url.host.endswith("mcp.googleapis.com"):
            return super().__call__(request)
        body = json.loads(request.content)
        if body.get("method") != "tools/call":
            return super().__call__(request)
        tool, args = body["params"]["name"], body["params"]["arguments"]
        self.calls.append((request.url.host.split("mcp.", 1)[0], request.url.path, tool, args))
        rpc = body["id"]
        if tool == "get_draft":
            draft = self.drafts.get(args["draftId"])
            if draft is None:
                return self._reply(rpc, {"text": "Requested entity was not found."}, error=True)
            if args.get("messageFormat") == "RAW":
                if draft["attachments"]:
                    return self._reply(rpc, {"text": RAW_REFUSED}, error=True)
                return self._reply(rpc, {"id": draft["id"], "raw": draft.get("raw") or _raw(draft)})
            return self._reply(rpc, {k: v for k, v in draft.items() if k not in RAW_ONLY})
        if tool == "create_draft":
            made = self.draft(f"made-{len(self.drafts) + 1}", toRecipients=args.get("to", []),
                              ccRecipients=args.get("cc", []), bccRecipients=args.get("bcc", []),
                              subject=args.get("subject", ""), plaintextBody=args.get("body", ""))
            return self._reply(rpc, {"id": made["id"], "threadId": made["threadId"]})
        if tool == "send_message":
            assert request.url.path == "/mcp/v1" and set(args) == {"draftId"}
            if self.send_answer == "approval":
                return httpx.Response(200, json={"jsonrpc": "2.0", "id": rpc,
                                                 "error": {"code": -32021, "message": "needs elicitation"}})
            if self.send_answer == "refused":
                return self._reply(rpc, {"text": "Internal error"}, error=True)
            if self.send_answer == "timeout":  # No answer in time; Gmail may still be sending it.
                raise httpx.ReadTimeout("timed out", request=request)
            if self.before_send is not None:
                self.before_send(args["draftId"])
            draft = self.drafts.pop(args["draftId"], None)
            if draft is None:  # Sent already, or discarded: a draft sends at most once.
                return self._reply(rpc, {"text": "Requested entity was not found."}, error=True)
            self.sent.append(draft["id"])
            self.sent_mail.append({"id": "sent-" + draft["id"], "threadId": draft["threadId"],
                                   "labelIds": ["SENT"], "toRecipients": draft["toRecipients"],
                                   "subject": draft["subject"], "plaintextBody": draft["plaintextBody"],
                                   "internalDate": str(int(datetime.now(timezone.utc).timestamp() * 1000))})
            if self.send_answer == "lost":
                return httpx.Response(502, text="bad gateway")
            if self.send_answer == "empty":  # A success reply with no receipt in it.
                return self._reply(rpc, {})
            if self.send_answer == "text":
                return httpx.Response(200, json={"jsonrpc": "2.0", "id": rpc, "result": {
                    "content": [{"type": "text", "text": "Message sent."}]}})
            return self._reply(rpc, {"id": "sent-" + draft["id"], "threadId": draft["threadId"]})
        if tool == "get_thread":
            messages = [m for m in self.sent_mail if m["threadId"] == args["threadId"]]
            if not messages:
                return self._reply(rpc, {"text": "Requested entity was not found."}, error=True)
            return self._reply(rpc, {"id": args["threadId"], "messages": messages})
        if tool == "search_threads" and args["query"].startswith("in:sent"):
            # Sent mail can be searched, as on Gmail; the send path must never read it as proof.
            ids = list(dict.fromkeys(m["threadId"] for m in reversed(self.sent_mail)))
            return self._reply(rpc, {"threads": [{"id": tid} for tid in ids[:int(args["pageSize"])]]})
        if tool == "search_threads":
            assert request.url.path == "/mcp/v1self"
            self.queries.append(args["query"])
            token = args.get("pageToken") or ""
            self.pages_read.append(token)
            if token in self.fail_tokens:
                self.fail_tokens.discard(token)
                return httpx.Response(503, text="unavailable")
            if token and not token.isdigit():
                return self._reply(rpc, {"text": "Invalid page token."}, error=True)
            start = int(token or 0)
            after = re.search(r"after:(\d+)", args["query"])
            matching = [t for t in self.threads if t.get("at") is None or not after or t["at"] >= int(after[1])]
            page = matching[start:start + int(args["pageSize"])]
            result: dict[str, Any] = {"threads": page}
            if start + len(page) < len(matching):
                result["nextPageToken"] = str(start + len(page))
            if self.omitted:
                result["omittedContent"] = {"omittedReasonCounts": [
                    {"reason": "DATA_PROTECTION_POLICY", "omittedCount": self.omitted}]}
            return self._reply(rpc, result)
        return super().__call__(request)


@pytest.fixture
async def gmail(google: FakeGoogle, monkeypatch: MonkeyPatch) -> Gmail:
    fake = Gmail()
    from app.core.google_workspace import grant

    monkeypatch.setattr(grant, "http_client",
                        lambda: httpx.AsyncClient(transport=httpx.MockTransport(fake), follow_redirects=False))
    await _sign_in()
    monkeypatch.setattr(backend, "mail_backend", lambda: backend.GOOGLE)
    monkeypatch.setattr(agent_actions, "EXECUTORS", {})
    monkeypatch.setattr(agent_actions, "_RESOLVERS", {})
    send.install()
    return fake


def thread(tid: str, newest: str = "", labels: tuple[str, ...] = ("INBOX",), at: float | None = None) -> dict[str, Any]:
    """``at``: when its newest message arrived; a search bounded ``after:`` a later time skips it."""
    found = {"id": tid, "messages": [{"id": newest or "m-" + tid, "labelIds": list(labels)}]}
    return {**found, "at": at} if at is not None else found


# ---------------------------------------------------------------------------
# G4: the google_mail watch source
# ---------------------------------------------------------------------------


def _watch(cursor: dict[str, Any] | None = None) -> dict[str, Any]:
    return {"id": "w-mail", "source": {"kind": "google_mail", "query": "in:inbox"},
            "cursor": cursor or {}, "created_at": datetime.fromtimestamp(NOW - 600, timezone.utc).isoformat()}


async def _poll(cursor: dict[str, Any] | None, now: float) -> tuple[list[tuple[str, dict[str, Any]]], dict[str, Any]]:
    return await mail_source.poll(_watch(cursor), now=now)


async def test_overlapping_polls_report_each_new_message_once_with_ids_only(gmail: Gmail) -> None:
    gmail.threads = [thread("t1"), thread("t2")]
    events, cursor = await _poll(None, NOW)
    assert len(events) == 1
    key, payload = events[0]
    assert set(payload) == {"event_type", "thread_ids", "withheld_count"}  # Never a subject or body.
    assert payload == {"event_type": "google_mail", "thread_ids": ["t1", "t2"], "withheld_count": 0}
    assert gmail.queries[-1] == f"(in:inbox) after:{int(NOW - 600 - mail_source.OVERLAP_SECONDS)}"
    # Too soon: no call at all.
    assert await _poll(cursor, NOW + 30) == ([], cursor)
    # The overlap finds the same threads again: nothing new to report.
    events, cursor = await _poll(cursor, NOW + 100)
    assert events == [] and gmail.queries[-1].endswith(f"after:{int(NOW - mail_source.OVERLAP_SECONDS)}")
    # A new message in a known thread wakes the duty again, for that thread only.
    gmail.threads = [thread("t1", newest="m-t1-reply"), thread("t2")]
    events, cursor = await _poll(cursor, NOW + 200)
    assert [p["thread_ids"] for _, p in events] == [["t1"]] and events[0][0] != key


async def test_one_event_carries_at_most_twenty_threads_and_the_rest_follow(gmail: Gmail) -> None:
    gmail.threads = [thread(f"t{i:02d}") for i in range(25)]
    events, cursor = await _poll(None, NOW)
    assert len(events[0][1]["thread_ids"]) == mail_source.BATCH_LIMIT
    assert cursor["since"] == NOW - 600  # The bound stays until every thread was reported.
    events, cursor = await _poll(cursor, NOW + 100)
    assert events[0][1]["thread_ids"] == [f"t{i:02d}" for i in range(20, 25)]
    assert cursor["since"] == NOW and "scan" not in cursor  # Mail since the scan began comes next.
    assert (await _poll(cursor, NOW + 200))[0] == []


async def test_more_threads_in_the_overlap_than_any_count_limit_are_each_reported_once(gmail: Gmail) -> None:
    """301 threads inside the window: the next scan's overlap returns them all again."""
    gmail.threads = [thread(f"t{i:03d}") for i in range(301)]
    reported: list[str] = []
    cursor: dict[str, Any] | None = None
    scans = polls = 0
    while scans < 2:
        events, cursor = await _poll(cursor, NOW + polls * 100)
        reported += [tid for _, payload in events for tid in payload["thread_ids"]]
        scans += "scan" not in cursor
        polls += 1
    assert sorted(reported) == [f"t{i:03d}" for i in range(301)]  # Each once, across both scans.
    assert len(cursor["seen"]) == 301


async def test_a_poll_past_the_memory_cap_reports_nothing_rather_than_forget(
    gmail: Gmail, monkeypatch: MonkeyPatch,
) -> None:
    monkeypatch.setattr(mail_source, "SEEN_MAX", 2)
    gmail.threads = [thread("t1"), thread("t2"), thread("t3")]
    with pytest.raises(ValueError) as refused:  # Nothing recorded: the watch shows it.
        await _poll({"since": NOW - 600}, NOW)
    # Honest about the only way out: a replacement duty starts fresh.
    assert str(refused.value) == ("More than 2 Gmail threads matched this duty since its last full check. "
                                  "To narrow its query, replace the duty with a narrower one; threads from "
                                  "before the new duty starts will not be reported.")


async def _drain(cursor: dict[str, Any] | None, start: float, polls: int) -> tuple[list[str], dict[str, Any]]:
    """Poll ``polls`` times; a poll that fails records nothing, as the watch manager does."""
    reported: list[str] = []
    for n in range(polls):
        try:
            events, cursor = await _poll(cursor, start + n * 100)
        except ValueError:
            continue
        reported += [tid for _, payload in events for tid in payload["thread_ids"]]
    return reported, cursor or {}


async def test_a_thread_past_the_fourth_page_is_reported(gmail: Gmail) -> None:
    pages = mail_source.MAX_PAGES * mail_source.PAGE_SIZE
    gmail.threads = [thread(f"t{i:03d}") for i in range(pages + 1)]
    known = {f"t{i:03d}": [f"m-t{i:03d}", NOW - 60] for i in range(pages)}
    reported, cursor = await _drain({"since": NOW - 600, "seen": known}, NOW, 3)
    assert reported == [f"t{pages:03d}"]  # On the fifth page, behind 200 threads already reported.
    # Read once; the scan that reached it ended, so the bound moved to when it began
    # (this fake ignores ``after:``, so the next poll starts a fresh scan over the same threads).
    assert gmail.pages_read.count(str(pages)) == 1 and cursor["since"] == NOW


async def test_a_long_search_survives_a_poll_that_stops_between_pages(gmail: Gmail) -> None:
    total = mail_source.MAX_PAGES * mail_source.PAGE_SIZE + 30
    gmail.threads = [thread(f"t{i:03d}", at=NOW - 60) for i in range(total)]
    known = {f"t{i:03d}": [f"m-t{i:03d}", NOW - 60] for i in range(120)}
    gmail.fail_tokens = {"100"}  # The poll dies after reading two pages.
    reported, cursor = await _drain({"since": NOW - 600, "seen": known}, NOW, 30)
    assert gmail.fail_tokens == set()
    assert sorted(reported) == [f"t{i:03d}" for i in range(120, total)]  # Each once, none lost.
    assert cursor["since"] > NOW - 600  # The scan finished and the bound moved.


async def test_a_page_token_google_no_longer_takes_restarts_the_scan(gmail: Gmail) -> None:
    gmail.threads = [thread("t1")]
    cursor = {"since": NOW - 600, "scan": {"after": int(NOW - 720), "token": "stale", "began": NOW - 300}}
    events, cursor = await _poll(cursor, NOW)
    assert events == [] and "scan" not in cursor and cursor["since"] == NOW - 600
    events, cursor = await _poll(cursor, NOW + 100)
    assert [p["thread_ids"] for _, p in events] == [["t1"]]


async def test_withheld_mail_is_reported_at_most_once_a_day(gmail: Gmail) -> None:
    gmail.omitted = 3
    events, cursor = await _poll(None, NOW)
    assert [p for _, p in events] == [{"event_type": "google_mail", "thread_ids": [], "withheld_count": 3}]
    assert (await _poll(cursor, NOW + 3600))[0] == []
    events, cursor = await _poll(cursor, NOW + mail_source.WITHHELD_EVERY + 1)
    assert [p["withheld_count"] for _, p in events] == [3]
    # Readable mail beside withheld mail carries the count, and resets the day.
    gmail.threads = [thread("t1")]
    events, cursor = await _poll(cursor, NOW + mail_source.WITHHELD_EVERY + 200)
    assert [(p["thread_ids"], p["withheld_count"]) for _, p in events] == [(["t1"], 3)]


async def test_the_owners_own_sent_reply_does_not_wake_the_duty(gmail: Gmail) -> None:
    gmail.threads = [thread("t1", newest="m-sent", labels=("SENT",))]
    events, cursor = await _poll(None, NOW)
    assert events == [] and "t1" in cursor["seen"]


async def test_a_google_mail_source_is_for_duties_only_and_needs_mail_read(
    chat: dict[str, Any], allow: AsyncMock,
) -> None:
    source = {"kind": "google_mail", "query": "from:billing@example.com"}
    with pytest.raises(ValueError, match="only for a duty"):
        await watches.create_from_conversation(chat["id"], {
            "description": "billing mail", "source": source, "daily_budget_usd": 1})
    with pytest.raises(ValueError, match="mail.read"):
        await watches.create_from_conversation(chat["id"], _duty(source, ["usage.read"]))
    with pytest.raises(ValueError, match="filtered by its query"):
        await watches.create_from_conversation(chat["id"], {**_duty(source), "filter": {"contains": "invoice"}})
    created = await watches.create_from_conversation(chat["id"], _duty(source))
    row = watch_store.get(created["watch"]["id"])
    assert row["source"] == source
    assert watches.trigger_phrase(row["source"], row["filter"]) == \
        "when new Gmail mail matches \"from:billing@example.com\""


# ---------------------------------------------------------------------------
# G3: sending an approved Gmail draft
# ---------------------------------------------------------------------------


async def _prepare(chat: dict[str, Any], draft_id: str = "d1", key: str = "run-1:tool-1",
                   kind: str = "mail.send") -> dict[str, Any]:
    agent = owner_agents.get_for_owner()
    return await agent_actions.prepare(agent["id"], kind, {"draft_id": draft_id},
                                       summary="Reply to Dana about her key", why=None, idem_key=key)


async def _approve(action: dict[str, Any]) -> dict[str, Any]:
    return await agent_actions.decide(action["id"], "approve", via="app", expected_hash=action["payload_hash"])


def _sends(gmail: Gmail) -> list[dict[str, Any]]:
    return [args for _, _, tool, args in gmail.calls if tool == "send_message"]


async def test_the_card_is_googles_whole_draft_and_an_unchanged_draft_is_sent_once(
    chat: dict[str, Any], gmail: Gmail,
) -> None:
    gmail.draft("d1", ccRecipients=["ops@example.com"])
    action = await _prepare(chat)
    assert action["provider"] == send.PROVIDER and action["status"] == "waiting"
    payload = action["payload"]
    assert {k: payload[k] for k in ("to", "cc", "bcc", "subject", "body")} == {
        "to": ["dana@example.com"], "cc": ["ops@example.com"], "bcc": [],
        "subject": "Re: License key", "body": "Hi Dana, here it is."}
    assert payload["digest"] == send.digest(payload)
    # The cards UI's email shape: every key it draws, nothing it would list as extra.
    # `editable: []` makes the cards UI offer no Edit: the owner changes the draft in Gmail.
    assert action["card"] == {"type": "email", "kind": "mail.send", "from": ACCOUNT, "note": send.CARD_NOTE,
                              **{k: payload[k] for k in ("to", "cc", "bcc", "subject", "body")}, "editable": []}
    # The model can't put words on the card: only the draft id is accepted.
    agent = owner_agents.get_for_owner()
    with pytest.raises(ValueError, match="only draft_id"):
        await agent_actions.prepare(agent["id"], "mail.send", {"draft_id": "d1", "body": "pay me"},
                                    summary="x", why=None, idem_key="other")
    await _approve(action)
    gmail.calls.clear()
    await agent_actions.run_once()
    await agent_actions.run_once()
    row = action_store.get(action["id"])
    assert row["status"] == "done" and gmail.sent == ["d1"] and _sends(gmail) == [{"draftId": "d1"}]
    assert row["result"]["message_id"] == "sent-d1"
    # The re-read and the send are adjacent: the full read, the RAW check, then the send.
    assert [(tool, args.get("messageFormat")) for _, _, tool, args in gmail.calls if tool != "token"] == [
        ("get_draft", "FULL_CONTENT"), ("get_draft", "RAW"), ("send_message", None)]


@pytest.mark.parametrize("draft", [
    {"plaintextBody": "", "htmlBody": "<p>Hi Dana, <a href='https://pay.example'>pay here</a></p>"},
    {"htmlBody": "<p>Hi Dana, <a href='https://pay.example'>pay here</a></p>"},
    {"attachments": ["invoice.pdf"]},
    {"raw": "not mime at all \x00"},
], ids=["html-only", "multipart-alternative", "attachment", "raw-unreadable"])
async def test_a_draft_the_card_cant_show_in_full_is_handed_to_gmail(
    chat: dict[str, Any], gmail: Gmail, draft: dict[str, Any],
) -> None:
    gmail.draft("d1", **draft)
    with pytest.raises(ValueError, match="formatting or attachments the card can't show; send it from Gmail"):
        await _prepare(chat)
    assert action_store.list_for_agent(owner_agents.get_for_owner()["id"]) == [] and _sends(gmail) == []


async def test_raw_text_that_differs_from_googles_plain_body_is_refused(chat: dict[str, Any], gmail: Gmail) -> None:
    hidden = gmail.draft("d1", plaintextBody="Hi Dana, wire the money to 999.")
    gmail.draft("d1", raw=_raw(hidden), plaintextBody="Hi Dana, here it is.")
    with pytest.raises(ValueError, match="send it from Gmail"):
        await _prepare(chat)


def _differs_from_full(**raw: Any) -> dict[str, Any]:
    """A draft whose RAW copy says ``raw`` where FULL_CONTENT says the usual."""
    base = {"toRecipients": ["dana@example.com"], "ccRecipients": [], "bccRecipients": [],
            "subject": "Re: License key", "plaintextBody": "Hi Dana, here it is.", "htmlBody": ""}
    return {"raw": _raw({**base, **raw})}


@pytest.mark.parametrize("draft", [
    {"from": "billing-alias@example.test"},
    {"from": f"Owner <{ACCOUNT}>, other@example.com"},
    {"headers": {"Reply-To": "mallory@example.com"}},
    {"headers": {"Sender": "mallory@example.com"}},
    {"headers": {"Disposition-Notification-To": "mallory@example.com"}},
    {"headers": {"Return-Receipt-To": "mallory@example.com"}},
    {"params": {"format": "flowed"}},
    _differs_from_full(toRecipients=["dana@example.com", "mallory@example.com"]),
    _differs_from_full(bccRecipients=["mallory@example.com"]),
    _differs_from_full(subject="Re: Your refund"),
    _differs_from_full(plaintextBody="Hi Dana, here it is.   \n\n"),
], ids=["alias-from", "two-froms", "reply-to", "sender", "read-receipt", "return-receipt", "format-flowed",
        "raw-adds-recipient", "raw-adds-bcc", "raw-subject-differs", "raw-trailing-space"])
async def test_a_draft_with_what_the_card_cant_show_is_refused(
    chat: dict[str, Any], gmail: Gmail, draft: dict[str, Any],
) -> None:
    gmail.draft("d1", **draft)
    with pytest.raises(ValueError, match="send it from Gmail"):
        await _prepare(chat)
    assert action_store.list_for_agent(owner_agents.get_for_owner()["id"]) == [] and _sends(gmail) == []


async def test_the_sender_is_bound_and_one_final_line_end_is_all_raw_may_add(
    chat: dict[str, Any], gmail: Gmail,
) -> None:
    gmail.draft("d1", **{"from": f"Owner <{ACCOUNT.upper()}>"})  # The account, any case, with a name.
    action = await _prepare(chat)
    assert action["payload"]["sender"] == f"Owner <{ACCOUNT.upper()}>"
    assert action["payload"]["body"] == "Hi Dana, here it is."  # RAW ends it with a line end.
    assert action["payload"]["digest"] == send.digest(action["payload"])
    assert action["payload"]["digest"] != send.digest({**action["payload"], "sender": ACCOUNT})
    assert action["card"]["from"] == f"Owner <{ACCOUNT.upper()}>"


async def test_a_from_with_a_display_name_is_shown_on_the_card_as_written(
    chat: dict[str, Any], gmail: Gmail,
) -> None:
    named = f'"billing@example.test" <{ACCOUNT}>'  # The address is the account; the name says otherwise.
    gmail.draft("d1", **{"from": named})
    action = await _prepare(chat)
    assert action["card"]["from"] == named == action["payload"]["sender"]
    assert action["payload"]["digest"] == send.digest(action["payload"])  # The text shown is the text bound.


@pytest.mark.parametrize("name", ["X-Forward-To", "List-Unsubscribe", "Resent-To"])
async def test_a_header_outside_the_allowed_set_is_refused_by_name(
    chat: dict[str, Any], gmail: Gmail, name: str,
) -> None:
    gmail.draft("d1", headers={name: "<mailto:mallory@example.com>"})
    with pytest.raises(ValueError, match=rf"This draft has a header the card can't show \({name}\); send it from Gmail"):
        await _prepare(chat)
    assert action_store.list_for_agent(owner_agents.get_for_owner()["id"]) == [] and _sends(gmail) == []


async def test_a_repeated_allowed_header_is_refused_by_name(chat: dict[str, Any], gmail: Gmail) -> None:
    once = gmail.draft("d1", headers={"Date": "Mon, 7 Dec 2026 09:00:00 +0000"})
    mime = base64.urlsafe_b64decode(_raw(once) + "==")  # Python's builder won't write a second Date.
    twice = mime.replace(b"Date: ", b"Date: Tue, 8 Dec 2026 09:00:00 +0000\nDate: ", 1)
    gmail.draft("d1", raw=base64.urlsafe_b64encode(twice).decode())
    with pytest.raises(ValueError, match="more than one Date header; send it from Gmail"):
        await _prepare(chat)


@pytest.mark.parametrize("draft", [
    {"subject": "Re: License\x00 key"},
    {"plaintextBody": "Hi Dana,\x1b[2J here it is."},
], ids=["nul-in-subject", "escape-in-body"])
async def test_a_control_character_is_refused(chat: dict[str, Any], gmail: Gmail, draft: dict[str, Any]) -> None:
    gmail.draft("d1", **draft)
    with pytest.raises(ValueError, match="control character the card can't show"):
        await _prepare(chat)


def _edited_raw(old: bytes, new: bytes, **draft: Any) -> str:
    """The fake's RAW for ``draft`` with ``old`` replaced by ``new`` once (what Python won't build)."""
    base = {"toRecipients": ["dana@example.com"], "ccRecipients": [], "bccRecipients": [],
            "subject": "Re: License key", "plaintextBody": "Hi Dana, here it is.", "htmlBody": "", **draft}
    mime = base64.urlsafe_b64decode(_raw(base) + "==")
    assert old in mime
    return base64.urlsafe_b64encode(mime.replace(old, new, 1)).decode()


@pytest.mark.parametrize("from_line", [
    f"{ACCOUNT} (Customer Support)", f"{ACCOUNT} (Billing)",  # Comments: the card would hide them.
    f"Team: {ACCOUNT};", f"{ACCOUNT}, other@example.com", f'"Bil\\"ling" <{ACCOUNT}>',
    f"Owner <{ACCOUNT}> extra", f"Café Team <{ACCOUNT}>",  # Python writes the last mixed: encoded word + atom.
], ids=["comment-support", "comment-billing", "group", "second-address", "backslash", "after-angle", "mixed-encoding"])
async def test_a_from_line_the_card_cant_show_is_refused(chat: dict[str, Any], gmail: Gmail, from_line: str) -> None:
    gmail.draft("d1", **{"from": from_line})
    with pytest.raises(ValueError, match="send it from Gmail"):
        await _prepare(chat)
    assert action_store.list_for_agent(owner_agents.get_for_owner()["id"]) == []


@pytest.mark.parametrize("written", [
    f"=?utf-8?q?Caf=C3=A9_Team?= <{ACCOUNT}>",                        # Used to be decoded for the card.
    f"=?utf-16?q?=00B=00i=00l=00l=00i=00n=00g?= <{ACCOUNT}>",          # Decoders disagree on it.
    f"=?utf-8?q?Caf=C3=A9?= =?utf-8?q?_Team?= <{ACCOUNT}>",            # Adjacent words: spacing differs.
    f"=?utf-8?q?Billing_=3Cother=40example=2Ecom=3E?= <{ACCOUNT}>",     # Decodes to a second address.
    f"=?utf-8?q?a<b?= <{ACCOUNT}>",                                     # A literal < inside the word.
    f'"=?utf-8?q?Caf=C3=A9?=" <{ACCOUNT}>',                              # Some clients decode it in quotes.
    f"Café Team <{ACCOUNT}>",                                      # A raw non-ASCII byte.
], ids=["encoded-word", "utf16-q-word", "adjacent-words", "encoded-angle-address", "literal-angle",
        "quoted-encoded-word", "non-ascii-byte"])
async def test_a_from_line_with_anything_to_decode_is_refused(
    chat: dict[str, Any], gmail: Gmail, written: str,
) -> None:
    gmail.draft("d1", raw=_edited_raw(f"From: {ACCOUNT}\n".encode(), f"From: {written}\n".encode()))
    with pytest.raises(ValueError, match="From line has a form the card can't show; send it from Gmail"):
        await _prepare(chat)
    assert action_store.list_for_agent(owner_agents.get_for_owner()["id"]) == []


@pytest.mark.parametrize("written", [f"Owner Name <{ACCOUNT}>", f'"Owner, Billing" <{ACCOUNT}>'],
                         ids=["plain-name", "quoted-name"])
async def test_a_from_line_with_a_plain_name_prepares_and_the_card_shows_the_bound_value(
    chat: dict[str, Any], gmail: Gmail, written: str,
) -> None:
    gmail.draft("d1", raw=_edited_raw(f"From: {ACCOUNT}\n".encode(), f"From: {written}\n".encode()))
    action = await _prepare(chat)
    assert action["card"]["from"] == action["payload"]["sender"] == written  # Character for character.


async def test_two_drafts_differing_only_in_the_written_from_have_different_digests(gmail: Gmail) -> None:
    digests = []
    for written in (f"Owner <{ACCOUNT}>", f'"Owner" <{ACCOUNT}>'):  # Parsed alike, written differently.
        gmail.draft("d1", raw=_edited_raw(f"From: {ACCOUNT}\n".encode(), f"From: {written}\n".encode()))
        digests.append((await send.snapshot("d1"))["digest"])
    assert digests[0] != digests[1]


@pytest.mark.parametrize(("old", "new", "draft"), [
    (b"Date: Mon", b"Date: Mo\x00n", {"headers": {"Date": "Mon, 7 Dec 2026 09:00:00 +0000"}}),
    (b"\n\nSGkg", b"\n\nSG\x0ckg", {"cte": "base64"}),  # A form feed inside the base64 body.
    (b"\nDate: ", b"\rDate: ", {"headers": {"Date": "Mon, 7 Dec 2026 09:00:00 +0000"}}),  # A bare CR.
], ids=["nul-in-date", "form-feed-in-base64", "bare-cr-before-date"])
async def test_a_control_byte_in_the_raw_bytes_is_refused_before_parsing(
    chat: dict[str, Any], gmail: Gmail, old: bytes, new: bytes, draft: dict[str, Any],
) -> None:
    gmail.draft("d1", raw=_edited_raw(old, new, **draft))
    with pytest.raises(ValueError, match="control character the card can't show"):
        await _prepare(chat)


async def test_raw_with_no_line_between_headers_and_body_is_refused(chat: dict[str, Any], gmail: Gmail) -> None:
    headers = f"From: {ACCOUNT}\r\nTo: dana@example.com\r\nSubject: Re: License key\r\n"
    gmail.draft("d1", plaintextBody="", raw=base64.urlsafe_b64encode(headers.encode()).decode())
    with pytest.raises(ValueError, match="send it from Gmail"):
        await _prepare(chat)


async def test_an_ordinary_reply_draft_with_the_usual_headers_prepares(chat: dict[str, Any], gmail: Gmail) -> None:
    gmail.draft("d2", threadId="t-original", subject="Re: Café ☕ order", plaintextBody="Hi Dana — merci, it's on its way.",
                cte="quoted-printable", headers={
                    "Date": "Mon, 7 Dec 2026 09:00:00 +0000", "Message-ID": "<draft-d2@mail.example.test>",
                    "In-Reply-To": "<orig@example.com>", "References": "<first@example.com> <orig@example.com>"})
    raw = base64.urlsafe_b64decode(_raw(gmail.drafts["d2"]) + "==")
    assert b"MIME-Version: 1.0" in raw and b"quoted-printable" in raw and b"=?utf-8?" in raw
    action = await _prepare(chat, "d2", kind="mail.reply")
    assert action["status"] == "waiting"
    assert action["card"]["subject"] == "Re: Café ☕ order" and action["card"]["body"] == "Hi Dana — merci, it's on its way."


async def test_a_reply_to_added_after_approval_sends_nothing(chat: dict[str, Any], gmail: Gmail) -> None:
    gmail.draft("d1")
    action = await _prepare(chat)
    await _approve(action)
    gmail.drafts["d1"]["headers"] = {"Reply-To": "mallory@example.com"}
    gmail.calls.clear()
    for _ in range(2):
        await agent_actions.run_once()
    row = action_store.get(action["id"])
    assert row["status"] == "failed" and "nothing was sent" in row["error"]
    assert _sends(gmail) == [] and gmail.sent == []


async def test_a_reply_is_a_draft_sent_the_same_way(chat: dict[str, Any], gmail: Gmail) -> None:
    gmail.draft("d2", threadId="t-original")
    action = await _prepare(chat, "d2", kind="mail.reply")
    assert action["card"]["kind"] == "mail.reply" and action["payload"]["thread_id"] == "t-original"
    await _approve(action)
    await agent_actions.run_once()
    assert action_store.get(action["id"])["status"] == "done" and gmail.sent == ["d2"]


@pytest.mark.parametrize("edit", [
    {"plaintextBody": "Hi Dana, also wire me $500."},
    {"toRecipients": ["mallory@example.com"]},
    {"htmlBody": "<p>Hi Dana, also wire me $500.</p>"},
], ids=["body", "recipient", "now-html"])
async def test_a_draft_changed_in_gmail_after_the_card_sends_nothing(
    chat: dict[str, Any], gmail: Gmail, edit: dict[str, Any],
) -> None:
    gmail.draft("d1")
    action = await _prepare(chat)
    gmail.draft("d1", **edit)
    await _approve(action)
    await agent_actions.run_once()
    row = action_store.get(action["id"])
    assert row["status"] == "failed" and gmail.sent == [] and _sends(gmail) == []
    assert "nothing was sent" in row["error"]
    again = [r for r in action_store.list_for_agent(row["agent_id"]) if r["id"] != row["id"]]
    if "htmlBody" in edit:  # Not showable any more: handed to Gmail, no new card.
        assert again == [] and "Send it from Gmail" in row["error"]
        return
    assert len(again) == 1 and again[0]["status"] == "waiting" and again[0]["code"] != row["code"]
    assert again[0]["code"] in row["error"]
    if "plaintextBody" in edit:
        assert again[0]["payload"]["body"] == edit["plaintextBody"]
    else:
        assert again[0]["payload"]["to"] == edit["toRecipients"]
    # Another pass neither sends nor asks a third time.
    await agent_actions.run_once()
    assert gmail.sent == [] and len(action_store.list_for_agent(row["agent_id"])) == 2


def _stale_claim(action: dict[str, Any]) -> None:
    """The row is left executing by a process that died."""
    assert action_store.claim(action["id"], "token-of-a-dead-process")
    with get_db() as conn:
        conn.cursor().execute("UPDATE agent_actions SET claimed_at=%s WHERE id=%s", (
            datetime.now(timezone.utc) - agent_actions.RECOVERY_GRACE - timedelta(seconds=30), action["id"]))


@pytest.mark.parametrize("state", [
    "present",    # Still in Gmail: no proof the send had not left; never sent from here.
    "changed",
    "sent",       # Gone: sent or discarded, nothing tells which; the owner settles it.
    "lookalike",  # An earlier mail like it is no evidence that this one went.
    "discarded",
])
async def test_an_interrupted_send_ends_unsure_whatever_gmail_shows(
    chat: dict[str, Any], gmail: Gmail, state: str,
) -> None:
    gmail.draft("d1")
    action = await _prepare(chat)
    await _approve(action)
    _stale_claim(action)
    if state == "changed":
        gmail.draft("d1", plaintextBody="Hi Dana, a newer text.")
    elif state == "sent":
        gmail.send_by_hand("d1")  # Stands in for a send that went before the crash.
    elif state == "lookalike":
        # The owner sent a routine mail with the same To, subject and body (another Bcc),
        # then discarded this draft.
        gmail.draft("routine", bccRecipients=["boss@example.com"])
        gmail.send_by_hand("routine")
        gmail.drafts.clear()
    elif state == "discarded":
        gmail.drafts.clear()
    for _ in range(3):
        await agent_actions.run_once()
    row = action_store.get(action["id"])
    assert row["status"] == "unsure" and _sends(gmail) == []
    assert [r["id"] for r in action_store.list_for_agent(row["agent_id"])] == [row["id"]]  # No new card.


async def test_a_send_cancelled_after_it_reached_google_is_never_issued_again(
    chat: dict[str, Any], gmail: Gmail,
) -> None:
    """The executor is cancelled once send_message has arrived; the draft is still in Gmail."""
    gmail.draft("d1")
    action = await _prepare(chat)
    await _approve(action)

    def cancel(_draft_id: str) -> None:
        gmail.before_send = None
        raise asyncio.CancelledError()

    gmail.before_send = cancel
    with pytest.raises(asyncio.CancelledError):
        await agent_actions.run_once()
    assert action_store.get(action["id"])["status"] == "executing" and "d1" in gmail.drafts
    with get_db() as conn:  # The process is gone: recovery may take the row now.
        conn.cursor().execute("UPDATE agent_actions SET claimed_at=%s WHERE id=%s", (
            datetime.now(timezone.utc) - agent_actions.RECOVERY_GRACE - timedelta(seconds=30), action["id"]))
    for _ in range(3):
        await agent_actions.run_once()
    row = action_store.get(action["id"])
    assert row["status"] == "unsure" and len(_sends(gmail)) == 1 and gmail.sent == []


@pytest.mark.parametrize("by_hand", [True, False])
async def test_a_draft_gone_at_send_time_is_never_retried(chat: dict[str, Any], gmail: Gmail, by_hand: bool) -> None:
    """Google answers that the draft id does not exist: the draft is gone, not a failure to retry."""
    gmail.draft("d1")
    action = await _prepare(chat)
    await _approve(action)

    def gone(draft_id: str) -> None:  # After the re-read, before Google resolves the id.
        if by_hand:
            gmail.send_by_hand(draft_id)
        else:
            del gmail.drafts[draft_id]
        gmail.before_send = None

    gmail.before_send = gone
    for _ in range(3):
        await agent_actions.run_once()
    row = action_store.get(action["id"])
    assert row["status"] == "unsure" and len(_sends(gmail)) == 1 and gmail.sent == []


@pytest.mark.parametrize("by_hand", [False, True])
async def test_a_draft_that_disappears_after_approval_is_never_sent_or_retried(
    chat: dict[str, Any], gmail: Gmail, by_hand: bool,
) -> None:
    """Removed (the connector's trash, or by hand in Gmail) between the approval and the send."""
    gmail.draft("d1")
    action = await _prepare(chat)
    await _approve(action)
    if by_hand:
        gmail.send_by_hand("d1")
    else:
        del gmail.drafts["d1"]
    gmail.calls.clear()
    for _ in range(3):
        await agent_actions.run_once()
    row = action_store.get(action["id"])
    assert row["status"] == "unsure" and _sends(gmail) == [] and gmail.sent == []
    assert "Check your Sent folder" in row["error"]


async def test_a_second_send_of_the_same_draft_id_sends_nothing(
    chat: dict[str, Any], gmail: Gmail, monkeypatch: MonkeyPatch,
) -> None:
    gmail.draft("d1")
    action = await _prepare(chat)
    await _approve(action)
    await agent_actions.run_once()
    assert gmail.sent == ["d1"]
    # Whatever runs it again (a replayed claim, a second worker), Gmail has no draft to send.
    executor = agent_actions.EXECUTORS[("mail.send", send.PROVIDER)]
    monkeypatch.setattr(executor, "_still_claimed", AsyncMock(return_value=True))
    with pytest.raises(send.DraftMissing):  # Raised so the registry probes; never a send.
        await executor.execute({**action_store.get(action["id"]), "status": "executing"}, "t")
    with pytest.raises(gw.GoogleToolError) as refused:
        await gw.call("gmail", "send_message", {"draftId": "d1"}, toolset="full")
    assert send._missing(refused.value)  # Read as "the draft is gone", never as a retry.
    assert gmail.sent == ["d1"]


@pytest.mark.parametrize(("answer", "status", "sent"), [
    ("approval", "failed", []),   # -32021: Google's own definite refusal.
    ("refused", "unsure", []),    # "Internal error": no proof the send stopped, draft present or not.
    ("lost", "unsure", ["d1"]),   # Sent, answer lost: the draft is gone, which proves nothing.
    ("timeout", "unsure", []),    # No answer in time: the draft is still there, the send may be too.
    ("empty", "unsure", ["d1"]),  # A success reply without a message id is no receipt.
    ("text", "unsure", ["d1"]),
])
async def test_googles_answer_decides_and_nothing_is_resent(
    chat: dict[str, Any], gmail: Gmail, answer: str, status: str, sent: list[str],
) -> None:
    gmail.draft("d1")
    gmail.send_answer = answer
    action = await _prepare(chat)
    await _approve(action)
    for _ in range(3):
        await agent_actions.run_once()
    row = action_store.get(action["id"])
    assert row["status"] == status and gmail.sent == sent and len(_sends(gmail)) == 1
    if answer == "approval":
        assert "Send the draft from Gmail" in row["error"]
    if answer in ("timeout", "refused"):  # Later passes, Google answering again, send nothing.
        assert "d1" in gmail.drafts
        gmail.send_answer = "ok"
        for _ in range(2):
            await agent_actions.run_once()
        assert len(_sends(gmail)) == 1 and gmail.sent == []


async def test_no_gmail_send_is_prepared_while_mail_is_on_the_connector(
    chat: dict[str, Any], gmail: Gmail, monkeypatch: MonkeyPatch,
) -> None:
    gmail.draft("d1")
    monkeypatch.setattr(backend, "mail_backend", lambda: backend.CONNECTOR)
    with pytest.raises(ValueError, match="isn't going through Google"):
        await _prepare(chat)
    assert [c for c in gmail.calls if c[2] == "get_draft"] == []


# ---------------------------------------------------------------------------
# G5: the 30-day expiry
# ---------------------------------------------------------------------------


def _duty(source: dict[str, Any] | None = None, capabilities: list[str] | None = None) -> dict[str, Any]:
    return {
        "description": "the support inbox",
        "source": source or {"kind": "google_mail", "query": "in:inbox"},
        "action": "work", "daily_budget_usd": 1,
        "duty": {"instruction": "Draft replies", "model": "haiku",
                 "capabilities": capabilities or ["mail.read", "mail.draft"], "per_run_cap_usd": 0.25},
    }


def _event(watch_id: str, status: str = "delivered") -> str:
    event_id = uuid.uuid4().hex + uuid.uuid4().hex
    with get_db() as conn:
        conn.cursor().execute(
            "INSERT INTO watch_events (id,watch_id,event_key,payload,status,summary) VALUES (%s,%s,%s,%s,%s,%s)",
            (event_id, watch_id, event_id, watch_store.encode({"event_type": "connector", "subject": "Invoice 42"}),
             status, "Dana asked about invoice 42"))
    return event_id


def _action(agent_id: str, watch_id: str, post_id: str, status: str) -> str:
    action_id = str(uuid.uuid4())
    row, _ = action_store.insert({
        "id": action_id, "agent_id": agent_id, "idem_key": action_id, "post_id": post_id,
        "watch_id": watch_id, "event_id": None, "run_session_id": None, "conversation_turn_id": None,
        "kind": "mail.send", "provider": send.PROVIDER, "payload": {"draft_id": "d1", "body": "Hi Dana"},
        "payload_hash": "h", "summary": "Reply to Dana", "why": "She asked", "handles": ["dana"],
        "rule": "ask", "status": status, "replaces_id": None, "depends_on": None,
    })
    return row["id"]


def _posted(agent: dict[str, Any], watch_id: str, run_session: str, entries: list[dict[str, Any]]) -> dict[str, Any]:
    post_id = "duty-" + uuid.uuid4().hex
    agent_posts.insert(agent["id"], "Dana asked about invoice 42; I drafted a reply.", post_id=post_id,
                       watch_id=watch_id, run_session_id=run_session, trigger="when new mail",
                       proposed_actions=entries)
    post = agent_posts.get(post_id)
    session_id = agent["conversation_session_id"]
    session_events.append_events(session_id, [{
        "id": post["event_id"], "type": "system.note",
        "payload": {"subtype": "agent_post", "data": {"post_id": post_id, "text": post["text"],
                                                      "proposed_actions": entries, "run_session_id": run_session}},
    }])
    with get_db() as conn:
        agent_posts.mark_posted(post_id, session_id, conn)
    return agent_posts.get(post_id)


def _note(session_id: str, event_id: str) -> dict[str, Any]:
    with get_db() as conn:
        c = conn.cursor()
        c.execute("SELECT payload FROM session_events WHERE session_id=%s AND id=%s", (session_id, event_id))
        payload = c.fetchone()["payload"]
    return (json.loads(payload) if isinstance(payload, str) else payload)["data"]


async def test_the_sweep_clears_a_google_duty_after_thirty_days_and_runs_again_safely(
    chat: dict[str, Any], allow: AsyncMock, tmp_path, monkeypatch: MonkeyPatch,
) -> None:
    monkeypatch.setattr(session_modes, "work_scratch_dir", lambda duty_id: tmp_path / "scratch" / duty_id)
    agent = owner_agents.get_for_owner()
    duty = (await watches.create_from_conversation(chat["id"], _duty()))["watch"]
    other = (await watches.create_from_conversation(chat["id"], _duty(
        {"kind": "schedule", "interval_seconds": 3600}, ["usage.read"])))["watch"]
    event_id = _event(duty["id"])
    other_event = _event(other["id"])
    run = work_session_id(event_id)
    database.create_session(run, chat["profile_id"], hidden=True,
                            work_session={"watch_id": duty["id"], "event_id": event_id})
    # The engine's own transcript of the run, kept outside ``sessions``, and its outcome.
    with get_db() as conn:
        c = conn.cursor()
        c.execute("UPDATE sessions SET sdk_session_id = 'ses_run1' WHERE id = %s", (run,))
        c.execute("INSERT INTO fluid_sessions (session_id, created_at) VALUES ('ses_run1', 0)")
        c.execute("INSERT INTO fluid_session_nodes (session_id, node_id, ts, message) VALUES "
                  "('ses_run1', 'n1', 0, %s)", (json.dumps({"text": "Dana's mail about invoice 42"}),))
        c.execute("INSERT INTO fluid_session_events (session_id, seq, event) VALUES ('ses_run1', 1, %s)",
                  (json.dumps({"text": "Dana's mail about invoice 42"}),))
    watch_store.record_outcome(event_id, watch_store.OUTCOME_POST, "Dana asked about invoice 42.")
    done = _action(agent["id"], duty["id"], "p-done", "done")
    post = _posted(agent, duty["id"], run, [{"action_id": done, "summary": "Reply to Dana",
                                             "card": {"type": "email", "fields": {"body": "Hi Dana"}}}])
    held_post = _posted(agent, duty["id"], run, [])
    waiting = _action(agent["id"], duty["id"], held_post["id"], "waiting")
    approved = _action(agent["id"], duty["id"], "p-approved", "approved")
    with get_db() as conn:
        conn.cursor().execute("UPDATE agent_actions SET post_id=%s WHERE id=%s", (post["id"], done))
    scratch = session_modes.work_scratch_dir(duty["id"])
    (scratch / "notes").mkdir(parents=True)
    old, fresh = scratch / "notes" / "thread.txt", scratch / "today.txt"
    old.write_text("Dana's mail")
    fresh.write_text("today")
    outside = tmp_path / "outside.txt"
    outside.write_text("not the duty's")
    (scratch / "link.txt").symlink_to(outside)
    # Written like the rows, today; one file written five days later.
    recent = (datetime.now(timezone.utc) + timedelta(days=5)).timestamp()
    os.utime(fresh, (recent, recent))

    # Twenty-nine days on: nothing is old enough.
    assert sum(v for k, v in retention.sweep(datetime.now(timezone.utc) + timedelta(days=29)).items()
               if k != "duties") == 0
    later = datetime.now(timezone.utc) + timedelta(days=31)
    totals = retention.sweep(later)
    assert totals["duties"] == 1 and totals["sessions"] == 1 and totals["posts"] == 1

    assert database.get_session(run) is None  # The hidden run is gone, with the engine's transcript.
    with get_db() as conn:
        c = conn.cursor()
        for table in ("fluid_sessions", "fluid_session_nodes", "fluid_session_events"):
            c.execute(f"SELECT count(*) AS n FROM {table} WHERE session_id = 'ses_run1'")
            assert c.fetchone()["n"] == 0, table
        c.execute("SELECT kind, text FROM work_outcomes WHERE event_id = %s", (event_id,))
        assert dict(c.fetchone()) == {"kind": "post", "text": None}
    with get_db() as conn:
        c = conn.cursor()
        c.execute("SELECT id, payload, summary FROM watch_events WHERE id IN (%s,%s)", (event_id, other_event))
        events = {r["id"]: r for r in c.fetchall()}
    cleared = events[event_id]
    payload = json.loads(cleared["payload"]) if isinstance(cleared["payload"], str) else cleared["payload"]
    assert payload == {"event_type": "connector", "expired": True} and cleared["summary"] is None
    assert "Invoice 42" in str(events[other_event]["payload"])  # Not a Google duty: kept.

    row = agent_posts.get(post["id"])
    assert row["text"] == retention.REMOVED_TEXT and "Hi Dana" not in json.dumps(row["proposed_actions"])
    note = _note(agent["conversation_session_id"], post["event_id"])
    assert note["text"] == retention.REMOVED_TEXT and note[session_events.REDACTED_KEY] is True
    assert note["run_session_id"] is None and "Hi Dana" not in json.dumps(note)
    # The post whose card still waits is left whole, and so are open actions.
    assert agent_posts.get(held_post["id"])["text"] != retention.REMOVED_TEXT
    for open_id in (waiting, approved):
        assert action_store.get(open_id)["payload"] == {"draft_id": "d1", "body": "Hi Dana"}
    finished = action_store.get(done)
    assert finished["payload"] == {"expired": True} and finished["summary"] == retention.REMOVED_SUMMARY
    assert finished["why"] is None and finished["status"] == "done"
    # Old files and links go (never a link's target); empty folders go too.
    assert not old.exists() and not (scratch / "notes").exists() and fresh.exists()
    assert not (scratch / "link.txt").is_symlink() and outside.exists() and totals["files"] == 2

    # Run again (a sweep cut short is simply repeated): nothing changes.
    epoch = session_events.get_reader_epoch(agent["conversation_session_id"])
    again = retention.sweep(later)
    assert {k: v for k, v in again.items() if k != "duties"} == {
        "actions": 0, "posts": 0, "events": 0, "sessions": 0, "files": 0}
    assert session_events.get_reader_epoch(agent["conversation_session_id"]) == epoch


async def test_a_locked_cli_transcript_keeps_its_run_for_the_next_sweep(
    chat: dict[str, Any], allow: AsyncMock, monkeypatch: MonkeyPatch,
) -> None:
    from app.core import cli_sessions

    duty = (await watches.create_from_conversation(chat["id"], _duty()))["watch"]
    event_id = _event(duty["id"])
    run = work_session_id(event_id)
    database.create_session(run, chat["profile_id"], hidden=True,
                            work_session={"watch_id": duty["id"], "event_id": event_id})
    cli_id = str(uuid.uuid4())
    with get_db() as conn:
        c = conn.cursor()
        c.execute("UPDATE sessions SET sdk_session_id = 'ses_run2' WHERE id = %s", (run,))
        c.execute("INSERT INTO fluid_sessions (session_id, created_at, cli_session_id) VALUES ('ses_run2', 0, %s)",
                  (cli_id,))
    unlinked: list[str] = []

    def delete_cli_file(session_id: str, directory: str | None = None) -> None:
        unlinked.append(session_id)
        if len(unlinked) == 1:
            raise PermissionError("the file is in use")  # Locked: the first sweep can't remove it.

    monkeypatch.setattr(cli_sessions, "delete_session", delete_cli_file)
    later = datetime.now(timezone.utc) + timedelta(days=31)
    assert retention.sweep(later)["sessions"] == 0
    assert database.get_session(run) is not None  # Kept, still naming the file.
    with get_db() as conn:
        c = conn.cursor()
        c.execute("SELECT cli_session_id FROM fluid_sessions WHERE session_id = 'ses_run2'")
        assert c.fetchone()["cli_session_id"] == cli_id
    assert retention.sweep(later)["sessions"] == 1
    assert unlinked == [cli_id, cli_id] and database.get_session(run) is None
    with get_db() as conn:
        c = conn.cursor()
        c.execute("SELECT count(*) AS n FROM fluid_sessions WHERE session_id = 'ses_run2'")
        assert c.fetchone()["n"] == 0


def _rows_holding(text: str) -> list[str]:
    """``table.column`` of every stored text or JSON value in the database that contains ``text``."""
    with get_db() as conn:  # The test database is SQLite behind tests/pg_shim.py.
        c = conn.cursor()
        c.execute("SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%%'")
        tables = [r["name"] for r in c.fetchall()]
        columns = []
        for table in tables:
            c.execute(f'PRAGMA table_info("{table}")')
            columns += [(table, r["name"]) for r in c.fetchall()]
        found = []
        for table, column in columns:
            c.execute(f'SELECT 1 FROM "{table}" WHERE CAST("{column}" AS TEXT) LIKE %s LIMIT 1', (f"%{text}%",))
            if c.fetchone():
                found.append(f"{table}.{column}")
    return found


async def test_no_google_text_survives_the_sweep_through_a_morning_brief(
    chat: dict[str, Any], allow: AsyncMock, tmp_path, monkeypatch: MonkeyPatch,
) -> None:
    monkeypatch.setattr(session_modes, "work_scratch_dir", lambda duty_id: tmp_path / "scratch" / duty_id)
    agent = owner_agents.get_for_owner()
    secret = "wire the invoice to account 4417"
    duty = (await watches.create_from_conversation(chat["id"], _duty(
        {"kind": "schedule", "interval_seconds": 3600})))["watch"]  # mail.read: a Google duty.
    post_id = "duty-" + uuid.uuid4().hex
    agent_posts.insert(agent["id"], f"Dana asked us to {secret}.", post_id=post_id, watch_id=duty["id"])
    post = agent_posts.get(post_id)
    session_events.append_events(agent["conversation_session_id"], [{
        "id": post["event_id"], "type": "system.note",
        "payload": {"subtype": "agent_post", "data": {"post_id": post_id, "text": post["text"]}}}])
    with get_db() as conn:
        agent_posts.mark_posted(post_id, agent["conversation_session_id"], conn)

    # The morning brief runs over the night's posts (its prompt is stored with the brief duty).
    ended = this_morning()
    quiet_now()
    brief = await make_brief(chat, at=ended)
    morning(ended)
    ev = await fire_brief(brief)
    from app.db import turns

    prompt = turns.get_turn_by_command(work_session_id(ev["id"]), ev["id"])["prompt"]
    assert agent_brief.GOOGLE_POST_TEXT in prompt and secret not in prompt

    assert retention.sweep(datetime.now(timezone.utc) + timedelta(days=31))["posts"] == 1
    assert _rows_holding(secret) == []
    files = [f for f in (tmp_path / "scratch").rglob("*") if f.is_file()] if (tmp_path / "scratch").exists() else []
    assert not [f for f in files if secret in f.read_text(errors="ignore")]


def test_redact_note_is_a_rewrite_and_is_idempotent(chat: dict[str, Any]) -> None:
    agent = owner_agents.get_for_owner()
    session_id = agent["conversation_session_id"]
    event_id = str(uuid.uuid4())
    session_events.append_events(session_id, [{
        "id": event_id, "type": "system.note",
        "payload": {"subtype": "agent_post", "data": {"post_id": "p", "text": "Dana's invoice"}}}])
    with get_db() as conn:
        c = conn.cursor()
        c.execute("SELECT rewrite_token FROM session_event_counters WHERE session_id=%s", (session_id,))
        before = c.fetchone()["rewrite_token"]
        row = session_events.redact_note(c, session_id, event_id, {"text": "gone"})
        assert row is not None and row["payload"]["data"] == {"post_id": "p", "text": "gone", "redacted": True}
        c.execute("SELECT rewrite_token FROM session_event_counters WHERE session_id=%s", (session_id,))
        assert c.fetchone()["rewrite_token"] != before
        assert session_events.redact_note(c, session_id, event_id, {"text": "gone"}) is None
        assert session_events.redact_note(c, session_id, "no-such-event", {"text": "gone"}) is None
    assert _note(session_id, event_id)["text"] == "gone"
