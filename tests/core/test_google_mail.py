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

import base64
import json
import os
import uuid
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from typing import Any

import httpx
import pytest
from pytest import MonkeyPatch
from unittest.mock import AsyncMock

from app.core import agent_actions, session_modes, watches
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

NOW = 1_800_000_000.0


def _raw(attachments: list[str]) -> str:
    message = EmailMessage()
    message["To"] = "dana@example.com"
    message["Subject"] = "Re: License key"
    message.set_content("Hi Dana, here it is.")
    for name in attachments:
        message.add_attachment(b"%PDF-1.4 fake", maintype="application", subtype="pdf", filename=name)
    return base64.urlsafe_b64encode(message.as_bytes()).decode().rstrip("=")


class Gmail(FakeGoogle):
    """The fake with Gmail state: drafts, sends and threads."""

    def __init__(self) -> None:
        super().__init__()
        self.drafts: dict[str, dict[str, Any]] = {}
        self.sent: list[str] = []
        self.threads: list[dict[str, Any]] = []
        self.omitted = 0
        self.queries: list[str] = []
        self.send_answer = "ok"  # ok | approval | refused | lost

    def draft(self, draft_id: str = "d1", **changes: Any) -> dict[str, Any]:
        draft = {"id": draft_id, "threadId": "t-" + draft_id, "messageId": "m-" + draft_id,
                 "toRecipients": ["dana@example.com"], "ccRecipients": [], "bccRecipients": [],
                 "subject": "Re: License key", "plaintextBody": "Hi Dana, here it is.", "htmlBody": "",
                 "attachments": ["invoice.pdf"]}
        draft.update(changes)
        self.drafts[draft_id] = draft
        return draft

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
                return self._reply(rpc, {"id": draft["id"], "raw": _raw(draft["attachments"])})
            return self._reply(rpc, {k: v for k, v in draft.items() if k != "attachments"})
        if tool == "send_message":
            assert request.url.path == "/mcp/v1" and set(args) == {"draftId"}
            if self.send_answer == "approval":
                return httpx.Response(200, json={"jsonrpc": "2.0", "id": rpc,
                                                 "error": {"code": -32021, "message": "needs elicitation"}})
            if self.send_answer == "refused":
                return self._reply(rpc, {"text": "Internal error"}, error=True)
            draft = self.drafts.pop(args["draftId"])
            self.sent.append(draft["id"])
            if self.send_answer == "lost":
                return httpx.Response(502, text="bad gateway")
            return self._reply(rpc, {"id": "sent-" + draft["id"], "threadId": draft["threadId"]})
        if tool == "search_threads":
            assert request.url.path == "/mcp/v1self"
            self.queries.append(args["query"])
            start = int(args.get("pageToken") or 0)
            page = self.threads[start:start + int(args["pageSize"])]
            result: dict[str, Any] = {"threads": page}
            if start + len(page) < len(self.threads):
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


def thread(tid: str, newest: str = "", labels: tuple[str, ...] = ("INBOX",)) -> dict[str, Any]:
    return {"id": tid, "messages": [{"id": newest or "m-" + tid, "labelIds": list(labels)}]}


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
    assert cursor["since"] == NOW + 100
    assert (await _poll(cursor, NOW + 200))[0] == []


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


async def test_the_card_is_googles_copy_and_an_unchanged_draft_is_sent_once(chat: dict[str, Any], gmail: Gmail) -> None:
    gmail.draft("d1")
    action = await _prepare(chat)
    assert action["provider"] == send.PROVIDER and action["status"] == "waiting"
    payload = action["payload"]
    assert (payload["to"], payload["subject"], payload["body"], payload["attachments"]) == (
        ["dana@example.com"], "Re: License key", "Hi Dana, here it is.", ["invoice.pdf"])
    assert payload["digest"] == send.digest(payload)
    card = action["card"]
    assert card["type"] == "email" and card["fields"]["body"] == "Hi Dana, here it is."
    # The model can't put words on the card: only the draft id is accepted.
    agent = owner_agents.get_for_owner()
    with pytest.raises(ValueError, match="only draft_id"):
        await agent_actions.prepare(agent["id"], "mail.send", {"draft_id": "d1", "body": "pay me"},
                                    summary="x", why=None, idem_key="other")
    await _approve(action)
    await agent_actions.run_once()
    await agent_actions.run_once()
    row = action_store.get(action["id"])
    assert row["status"] == "done" and gmail.sent == ["d1"] and _sends(gmail) == [{"draftId": "d1"}]
    assert row["result"]["message_id"] == "sent-d1"


async def test_a_reply_is_a_draft_sent_the_same_way(chat: dict[str, Any], gmail: Gmail) -> None:
    gmail.draft("d2", threadId="t-original")
    action = await _prepare(chat, "d2", kind="mail.reply")
    assert action["card"]["title"] == "Send this reply" and action["payload"]["thread_id"] == "t-original"
    await _approve(action)
    await agent_actions.run_once()
    assert action_store.get(action["id"])["status"] == "done" and gmail.sent == ["d2"]


async def test_a_draft_changed_in_gmail_sends_nothing_and_asks_again(chat: dict[str, Any], gmail: Gmail) -> None:
    gmail.draft("d1")
    action = await _prepare(chat)
    gmail.draft("d1", plaintextBody="Hi Dana, also wire me $500.")
    await _approve(action)
    await agent_actions.run_once()
    row = action_store.get(action["id"])
    assert row["status"] == "failed" and gmail.sent == [] and _sends(gmail) == []
    again = [r for r in action_store.list_for_agent(row["agent_id"]) if r["id"] != row["id"]]
    assert len(again) == 1 and again[0]["status"] == "waiting" and again[0]["code"] != row["code"]
    assert again[0]["payload"]["body"] == "Hi Dana, also wire me $500."
    assert again[0]["code"] in row["error"] and "nothing was sent" in row["error"]
    # Another pass neither sends nor asks a third time.
    await agent_actions.run_once()
    assert gmail.sent == [] and len(action_store.list_for_agent(row["agent_id"])) == 2


@pytest.mark.parametrize(("draft_still_there", "status"), [(True, "unsure"), (False, "done")])
async def test_a_restart_while_executing_never_sends_again(
    chat: dict[str, Any], gmail: Gmail, draft_still_there: bool, status: str,
) -> None:
    gmail.draft("d1")
    action = await _prepare(chat)
    await _approve(action)
    assert action_store.claim(action["id"], "token-of-a-dead-process")
    with get_db() as conn:
        conn.cursor().execute("UPDATE agent_actions SET claimed_at=%s WHERE id=%s", (
            datetime.now(timezone.utc) - agent_actions.RECOVERY_GRACE - timedelta(seconds=30), action["id"]))
    if not draft_still_there:
        gmail.drafts.clear()  # Gmail removed it: the send went before the restart.
    for _ in range(3):
        await agent_actions.run_once()
    assert action_store.get(action["id"])["status"] == status and _sends(gmail) == []


@pytest.mark.parametrize(("answer", "status", "sent"), [
    ("approval", "failed", []), ("refused", "failed", []), ("lost", "done", ["d1"]),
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

    assert database.get_session(run) is None  # The hidden run is gone.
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
