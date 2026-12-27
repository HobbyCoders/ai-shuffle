"""SessionSearch and SessionView follow the REST transcript rule (#1897).

The agent tools read past chats through the session store. Until #1897 the
store scoped only API keys' chats, so a chat a member's phone (or a direct
controller) started could search and open every chat on the worker, around
the account rule the REST and WebSocket transcript routes apply (#1877,
#1889). A chat now reads past chats only as the device that started it may
read them over REST (``artifact_access.paired_client_may_read``); the
owner's chats read everything, as before.
"""
from __future__ import annotations

import json

import pytest

from app.core import artifact_access
from app.core import mobile_tool_identity as identity
from app.core import working_record
from app.core.provider.fluid_pg_store import PgFluidStore
from app.db import database, mobile_tool_identity
from fluid.engine.compact_restore import RestorationQueue, RestorationSection
from fluid.messages.content import HARNESS_NOTE_META_KEY, Message, Text, ToolResultBlock
from fluid.store.base import SessionNode
from fluid.tools.builtins import session_search, session_view
from fluid.tools.registry import ToolCtx

MEMBER = "account-member"
OWNER = "account-owner"

#: paired client id -> its account (None: paired directly, no account)
PHONES = {"member-phone": MEMBER, "direct-phone": None, "owner-phone": OWNER}

#: app id -> (store id, provenance owner, kind, principal id, account id)
CHATS = {
    "owner-chat": ("ses_owner", "install-admin", "admin", "install", None),
    "member-chat": ("ses_member", "account:" + MEMBER, "paired", "member-phone", MEMBER),
    "member-other": ("ses_member_other", "account:" + MEMBER, "paired", "member-phone", MEMBER),
    "direct-chat": ("ses_direct", "paired:direct-phone", "paired", "direct-phone", None),
    "owner-phone-chat": ("ses_owner_phone", "account:" + OWNER, "paired", "owner-phone", OWNER),
    "legacy-chat": ("ses_legacy", None, None, None, None),
}


def _node(node_id, text):
    return SessionNode(node_id=node_id, parent_id=None,
                       message=Message(role="user", content=[Text(text=text)]))


@pytest.fixture
async def store(mock_db, monkeypatch):
    store = PgFluidStore()
    for app_id, (sdk_id, owner, kind, principal_id, account_id) in CHATS.items():
        database.create_session(session_id=app_id, profile_id="default", title=app_id)
        mock_db.execute("UPDATE sessions SET sdk_session_id = ? WHERE id = ?", (sdk_id, app_id))
        mock_db.commit()
        if owner:
            mobile_tool_identity.bind(app_id, dict(
                owner=owner, kind=kind, principal_id=principal_id, account_id=account_id,
                credential_hash="fixture"), new=True)
        await store.create_session(sdk_id)
        await store.append(sdk_id, _node("n1", f"the secret zebrafish notes of {app_id}"))
    # A subagent of the member's chat: no record of its own.
    database.create_session(session_id="member-worker", profile_id="default", title="worker",
                            is_worker=True, parent_session_id="member-chat")
    mock_db.execute("UPDATE sessions SET sdk_session_id = 'ses_member_worker' WHERE id = 'member-worker'")
    mock_db.commit()

    def ownership(device_id=None, *, paired_client_id=None):
        account = PHONES.get(paired_client_id)
        return {"account_id": account} if account else None

    monkeypatch.setattr(artifact_access.mobile_hub, "ownership", ownership)
    monkeypatch.setattr(identity.mobile_hub, "ownership", ownership)
    monkeypatch.setattr(identity.pairing, "get_paired_client",
                        lambda cid: {"id": cid} if cid in PHONES else None)
    # Only the owner's own account phone holds this install's owner authority.
    monkeypatch.setattr(identity.account_hub, "check_paired_client", lambda c: c["id"] == "owner-phone")
    return store


#: What each chat's recall tools may read: the REST answers for its device.
READABLE = {
    "ses_owner": {"ses_owner", "ses_member", "ses_member_other", "ses_direct",
                  "ses_owner_phone", "ses_legacy"},
    "ses_legacy": {"ses_owner", "ses_member", "ses_member_other", "ses_direct",
                   "ses_owner_phone", "ses_legacy"},
    "ses_member": {"ses_member", "ses_member_other"},
    "ses_member_worker": {"ses_member", "ses_member_other"},
    "ses_direct": {"ses_direct"},
    "ses_owner_phone": {"ses_owner", "ses_owner_phone", "ses_legacy"},
}


@pytest.mark.asyncio
@pytest.mark.parametrize("viewer", sorted(READABLE))
async def test_search_returns_only_what_the_viewer_may_read(store, viewer):
    hits = await store.search(["zebrafish"], limit=25, exclude_session_id=viewer)
    assert {h.session_id for h in hits} == READABLE[viewer] - {viewer}


@pytest.mark.asyncio
@pytest.mark.parametrize("viewer", sorted(READABLE))
async def test_listing_returns_only_what_the_viewer_may_read(store, viewer):
    rows = await store.recent_sessions(limit=25, exclude_session_id=viewer)
    # The listing reads session rows: the member chat's subagent (no
    # transcript, so never a search hit) is listed wherever its parent is.
    expected = set(READABLE[viewer])
    if "ses_member" in expected:
        expected.add("ses_member_worker")
    assert {r.session_id for r in rows} == expected - {viewer}


@pytest.mark.asyncio
@pytest.mark.parametrize("viewer", sorted(READABLE))
async def test_view_opens_only_what_the_viewer_may_read(store, viewer):
    for target, *_rest in CHATS.values():
        window = await store.session_slice(target, viewer_session_id=viewer)
        if target in READABLE[viewer]:
            assert window is not None and window.total == 1, (viewer, target)
        else:
            assert window is None, (viewer, target)


@pytest.mark.asyncio
async def test_viewer_is_named_by_app_id_too(store):
    """A chat whose store id is not recorded yet passes its app id."""
    assert await store.session_slice("ses_owner", viewer_session_id="member-chat") is None
    assert await store.session_slice("ses_member_other", viewer_session_id="member-chat") is not None


def _ctx(store, viewer):
    ctx = ToolCtx(cwd=".", session_id=viewer)
    ctx.extra.update(session_search=store.search, session_recent=store.recent_sessions,
                     session_view=store.session_slice)
    return ctx


@pytest.mark.asyncio
async def test_member_chat_tools_cannot_read_the_owners_chat(store):
    """The tools themselves, unchanged: an owner chat id reads as not found."""
    ctx = _ctx(store, "ses_member")
    found = await session_search.handler({"query": "zebrafish", "scope": "all"}, ctx)
    assert "ses_member_other" in found.text
    assert "ses_owner" not in found.text and "ses_direct" not in found.text

    listed = await session_search.handler({"scope": "all"}, ctx)
    assert "ses_member_other" in listed.text and "ses_owner" not in listed.text

    viewed = await session_view.handler({"session_id": "ses_owner"}, ctx)
    assert viewed.is_error and "no stored session" in viewed.text
    assert "secret" not in viewed.text


@pytest.mark.asyncio
async def test_pinned_agent_is_private_even_to_another_owner_chat(store):
    from app.db import owner_agents
    from app.db.base import get_db

    agent = owner_agents.claim(profile_id="default", home_device_id="local")
    with get_db() as conn:
        assert owner_agents.finish_claim(agent["id"], "legacy-chat", "default", conn)
    ctx = _ctx(store, "ses_owner")
    for args in ({"scope": "all"}, {"scope": "all", "query": "zebrafish"}):
        found = await session_search.handler(args, ctx)
        assert "ses_member" in found.text and "ses_legacy" not in found.text
    for target in ("legacy-chat", "ses_legacy"):
        viewed = await session_view.handler({"session_id": target}, ctx)
        assert viewed.is_error and "no stored session" in viewed.text
    assert await store.session_slice("ses_legacy", viewer_session_id="legacy-chat")
    assert await store.session_slice("ses_legacy")


# ─── Working records sent before the owner's Agent was left out of them (#2339) ───

def _row(text, session="other-chat"):
    return working_record.dumps({"kind": "report", "id": "report:" + "0" * 64, "session": session, "text": text})


#: The Agent's row starts past the first 1,500 characters, where a split leaves it in the second part.
RECORD = (f"<system-reminder>\n{working_record.HEADER}" + "\n".join(
    [*(_row("x" * 100) for _ in range(6)), _row("agentsecret", "agent-chat-id"), *(_row("y" * 100) for _ in range(5))])
    + "\n</system-reminder>")
MEMORY_NOTE = "<system-reminder>\n# Memory\nsavedfact\n</system-reminder>"
HIDDEN = "(only the working record the app added to this message; not shown)"


def _stored(form):
    """A record as the compaction put-back writes it (``RestorationQueue``)."""
    if form == "whole":
        return RECORD
    queue = RestorationQueue("cmp_1", 24_000)
    queue.add([RestorationSection("working_record", RECORD, cuttable=True)])
    if form == "cut":
        return queue.finish(2_400)
    assert "agentsecret" not in queue.take(1_500)
    queue.acknowledge()
    return {"rest": lambda: queue.finish(24_000), "rest-cut": lambda: queue.finish(1_200),
            "middle": lambda: queue.take(1_200)}[form]()


FORMS = ["whole", "cut", "rest", "rest-cut", "middle"]


def test_the_put_back_writes_every_form_these_tests_store():
    opens, closes = RECORD.split("\n", 1)[0], RECORD.rsplit("\n", 1)[1]
    ends = {form: (_stored(form).startswith(opens), _stored(form).endswith(closes)) for form in FORMS}
    assert ends == {"whole": (True, True), "cut": (True, False), "rest": (False, True),
                    "rest-cut": (False, False), "middle": (False, False)}
    assert all("agentsecret" in _stored(form) for form in FORMS)


async def _received(store, mock_db, lane, *messages):
    """A chat of this lane, not the reader's, whose user sent these texts; returns its id."""
    if lane == "native":
        for index, text in enumerate(messages):
            await store.append("ses_direct", SessionNode(node_id=f"u{index}", parent_id=f"u{index - 1}" if index else "n1",
                                                         message=Message(role="user", content=[Text(text=text)])))
        await store.set_head("ses_direct", f"u{len(messages) - 1}")
        return "ses_direct"
    database.create_session(session_id="claude-chat", profile_id="default", title="claude-chat")
    mock_db.execute("UPDATE sessions SET sdk_session_id = 'claude-uuid' WHERE id = 'claude-chat'")
    for text in messages:
        mock_db.execute("INSERT INTO session_store_entries (project_key, session_id, entry) VALUES ('p', 'claude-uuid', ?)",
                        (json.dumps({"type": "user", "message": {"role": "user", "content": text}}),))
    mock_db.commit()
    return "claude-uuid"


async def _found(store, query):
    return (await session_search.handler({"query": query, "scope": "all"}, _ctx(store, "ses_owner"))).text


async def _viewed(store, target, **args):
    return (await session_view.handler({"session_id": target, **args}, _ctx(store, "ses_owner"))).text


@pytest.mark.asyncio
@pytest.mark.parametrize("lane", ["native", "claude"])
@pytest.mark.parametrize("form", FORMS)
async def test_a_stored_working_record_reaches_no_other_chat(store, mock_db, lane, form):
    target = await _received(store, mock_db, lane, f"compare pelicans\n\n{MEMORY_NOTE}\n\n{_stored(form)}")
    last = int(lane == "native")
    for text in (await _viewed(store, target), await _viewed(store, target, offset=last, text_offset=0),
                 await _found(store, "pelicans agentsecret")):
        # Only the record goes: the other notes stay as they were.
        assert "compare pelicans" in text and "savedfact" in text
        assert "other-chat" not in text and "agent-chat-id" not in text and "working_record" not in text
    # A word that is only in the record still finds the chat, and quotes nothing.
    [_header, hit, quote] = (await _found(store, "agentsecret")).splitlines()
    assert target in hit and quote.startswith("  [harness note] [sent ") and quote.endswith(HIDDEN)


@pytest.mark.asyncio
@pytest.mark.parametrize("lane", ["native", "claude"])
async def test_a_message_of_only_a_working_record_is_named_as_one(store, mock_db, lane):
    target = await _received(store, mock_db, lane, "compare pelicans", _stored("rest"))
    last = (await _viewed(store, target)).splitlines()[-1]
    assert "harness note] [sent " in last and last.endswith(HIDDEN)


@pytest.mark.asyncio
@pytest.mark.parametrize("opening, closing", [("```", "```"), ("~~~", "~~~"), ("````markdown\n```", "````")])
@pytest.mark.parametrize("form", ["whole", "rest"])
async def test_a_pasted_working_record_is_still_read(store, mock_db, opening, closing, form):
    """One inside a Markdown fence is what somebody typed, whatever follows it."""
    example = _stored(form).replace("agentsecret", "pastedexample")
    typed = f"Why this?\n{opening}\n{example}\n{closing}\nThanks"
    fenced_note = MEMORY_NOTE.replace("savedfact", "```\nsavedfact\n```")
    target = await _received(store, mock_db, "native", f"{typed}\n\n{fenced_note}\n\n{RECORD}\n\n{_stored('rest')}")
    text = await _viewed(store, target, offset=1, text_offset=0)
    assert "pastedexample" in text and "Thanks" in text and "agentsecret" not in text


@pytest.mark.asyncio
async def test_an_unclosed_fence_does_not_reveal_the_record_after_it(store, mock_db):
    fenced_note = MEMORY_NOTE.replace("savedfact", "```\nsavedfact\n```")
    target = await _received(store, mock_db, "native", (
        f"fix it\n```python\nprint(1)\n\n{RECORD}\n\n{fenced_note}\n\n[memory, continued]\n```\n\n{_stored('rest')}"))
    text = await _viewed(store, target, offset=1, text_offset=0)
    assert "print(1)" in text and "savedfact" in text and "agent" not in text


@pytest.mark.asyncio
async def test_other_harness_notes_are_shown_as_before(store):
    """Saved facts in a Retry's note or beside a tool's result, and a typed example, are not the Agent's words."""
    fact = "<system-reminder>\n# Memory for this step\n- savedfact\n</system-reminder>"
    messages = [
        Message(role="user", content=[Text(text=f"typed example\n{fact}")]),
        Message(role="user", content=[Text(text=MEMORY_NOTE)], provider_meta={HARNESS_NOTE_META_KEY: True}),
        Message(role="user", content=[ToolResultBlock(tool_use_id="t1", content=[Text(text=f"ok\n\n{fact}")])]),
    ]
    for index, message in enumerate(messages):
        await store.append("ses_direct", SessionNode(
            node_id=f"u{index}", parent_id=f"u{index - 1}" if index else "n1", message=message))
    await store.set_head("ses_direct", "u2")
    for text in (await _viewed(store, "ses_direct"), await _found(store, "savedfact")):
        assert text.count("savedfact") == 3 and "harness note] [sent" in text


@pytest.mark.asyncio
async def test_owner_chat_tools_still_read_every_chat(store):
    ctx = _ctx(store, "ses_owner")
    found = await session_search.handler({"query": "zebrafish", "scope": "all", "limit": 25}, ctx)
    for sid in ("ses_member", "ses_direct", "ses_owner_phone", "ses_legacy"):
        assert sid in found.text
    viewed = await session_view.handler({"session_id": "ses_member"}, ctx)
    assert not viewed.is_error and "secret zebrafish notes of member-chat" in viewed.text


@pytest.mark.asyncio
async def test_a_member_reader_without_any_account_lookup_fails_closed(store, monkeypatch):
    """An account check that errors gives the device no owner authority."""
    def broken(client):
        raise RuntimeError("hub down")

    monkeypatch.setattr(identity.account_hub, "check_paired_client", broken)
    rows = await store.recent_sessions(limit=25, exclude_session_id="ses_owner_phone")
    assert {r.session_id for r in rows} == set()


# ─── Sessions another worker runs (mirrored events, no store rows) ───────────

from app.core.provider import fluid_pg_store  # noqa: E402


def _mirror(mock_db, app_id, api_user_id=None):
    mock_db.execute(
        "INSERT INTO sessions (id, sdk_session_id, title, status, updated_at, owner_device_id, "
        "api_user_id) VALUES (?, NULL, ?, 'active', '2026-10-03 10:00:00', 'dev_remote', ?)",
        (app_id, app_id, api_user_id),
    )
    mock_db.execute(
        "INSERT INTO session_events (id, session_id, seq, event_type, payload, created_at) "
        "VALUES (?, ?, 1, 'message.user', ?, '2026-10-03 10:00:00')",
        (f"{app_id}-1", app_id, json.dumps({"content": f"zebrafish notes of {app_id}"})),
    )
    mock_db.commit()


@pytest.fixture
async def mirrored(store, mock_db, monkeypatch):
    monkeypatch.setattr(fluid_pg_store, "_my_device_id", lambda: "dev_local")
    monkeypatch.setattr(fluid_pg_store, "_worker_name", lambda device_id: "DesktopWorker")
    monkeypatch.setattr(artifact_access, "_network_mirror",
                        lambda s: (s or {}).get("owner_device_id") == "dev_remote")
    database.create_api_user("key-1", "Key", "hash-key-1")
    _mirror(mock_db, "remote-chat")
    _mirror(mock_db, "remote-key", api_user_id="key-1")
    database.create_session(session_id="key-chat", profile_id="default", title="key")
    mock_db.execute("UPDATE sessions SET sdk_session_id = 'ses_key', api_user_id = 'key-1' "
                    "WHERE id = 'key-chat'")
    mock_db.commit()
    return store


#: What each viewer may read of the mirrored chats (an owner-run mirror, and
#: one an API key's chat started on the other worker).
MIRROR_READABLE = {
    "ses_owner": {"remote-chat", "remote-key"},
    "ses_owner_phone": {"remote-chat"},
    "ses_member": set(),
    "ses_direct": set(),
    "ses_key": {"remote-key"},
}


@pytest.mark.asyncio
@pytest.mark.parametrize("viewer", sorted(MIRROR_READABLE))
async def test_mirrored_chats_follow_the_same_rules(mirrored, viewer):
    found = {h.session_id for h in await mirrored.search(
        ["zebrafish"], limit=25, exclude_session_id=viewer)}
    assert found & {"remote-chat", "remote-key"} == MIRROR_READABLE[viewer]
    listed = {r.session_id for r in await mirrored.recent_sessions(
        limit=25, exclude_session_id=viewer)}
    assert listed & {"remote-chat", "remote-key"} == MIRROR_READABLE[viewer]
    for target in ("remote-chat", "remote-key"):
        window = await mirrored.session_slice(target, viewer_session_id=viewer)
        assert (window is not None) == (target in MIRROR_READABLE[viewer]), target


@pytest.mark.asyncio
@pytest.mark.parametrize("form", FORMS)
async def test_a_mirrored_chat_shows_no_working_record(mirrored, mock_db, form):
    """A fork cut short of its head rebuilds its events from the transcript, split record and all."""
    mock_db.execute("UPDATE session_events SET payload = ? WHERE id = 'remote-chat-1'",
                    (json.dumps({"content": f"zebrafish\n\n{_stored(form)}"}),))
    mock_db.commit()
    for text in (await _viewed(mirrored, "remote-chat"), await _found(mirrored, "zebrafish agentsecret")):
        assert "zebrafish" in text and "agent-chat-id" not in text and "other-chat" not in text
