"""Fork must inherit the parent's worktree binding and run binding.

Regression for "forking a worktree session forks to main / loads with wrong
model and no effort or permission": the fork endpoint used to create_session
with only profile/project/title, so the fork resolved its cwd to the project's
BASE checkout (mutating the main checkout instead of the parent's worktree) and
the composer showed registry defaults.
"""


import pytest
from psycopg2.extras import Json

from app.db import sessions as sessions_db
from tests.api.helpers import fork_client as fork_client  # noqa: F401  (fixture)
from tests.db import session_event_cases


PARENT_SID = "sess-fork-parent"
PARENT_SDK = "ses_forkparent01"


def _msg(role, text):
    return {"role": role, "content": [{"kind": "text", "text": text}], "provider_meta": {}}


def _seed_parent():
    from app.db.base import get_cursor, get_db
    from app.db import database

    database.create_project(
        project_id="proj-fork-test", name="fork test", description=None, path="/proj"
    )
    with get_db() as conn:
        cur = get_cursor(conn)
        cur.execute(
            "INSERT INTO git_repositories (id, project_id, default_branch) VALUES (%s,%s,%s)",
            ("repo-1", "proj-fork-test", "main"),
        )
        cur.execute(
            "INSERT INTO worktrees (id, repository_id, session_id, branch_name, "
            "worktree_path, base_branch, status, created_at) VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
            ("wt-1", "repo-1", None, "wt/fix-thing", "/wt/fix-thing", "main", "active", "2026-01-01T00:00:00Z"),
        )
    sessions_db.create_session(
        PARENT_SID,
        "default",
        title="parent",
        model="prov:provA:claude-x",
        effort="high",
        permission_mode="acceptEdits",
        context_window=100000,
        fast=True,
        provider_id="provA",
        derive_provider_from_profile=False,
        worktree_id="wt-1",
        worktree_branch="wt/fix-thing",
        worktree_path="/wt/fix-thing",
    )
    sessions_db.set_session_branch(PARENT_SID, "wt/fix-thing")
    sessions_db.update_session(PARENT_SID, sdk_session_id=PARENT_SDK)
    nodes = [
        ("n1", None, _msg("user", "hello")),
        ("n2", "n1", _msg("assistant", "hi")),
    ]
    from app.db.base import get_cursor, get_db

    with get_db() as conn:
        cur = get_cursor(conn)
        cur.execute(
            "INSERT INTO fluid_sessions (session_id, head_node_id, created_at) "
            "VALUES (%s,%s,%s)",
            (PARENT_SDK, "n2", 1000.0),
        )
        for i, (nid, pid, m) in enumerate(nodes):
            cur.execute(
                "INSERT INTO fluid_session_nodes "
                "(session_id,node_id,parent_id,ts,message) VALUES (%s,%s,%s,%s,%s)",
                (PARENT_SDK, nid, pid, 1000.0 + i, Json(m)),
            )


def test_fork_inherits_worktree_and_run_binding(fork_client):
    _seed_parent()

    resp = fork_client.post(f"/{PARENT_SID}/fork", json={})
    assert resp.status_code == 200, resp.text
    fork_sid = resp.json()["session_id"]

    row = sessions_db.get_session(fork_sid)
    assert row["parent_session_id"] == PARENT_SID

    # Worktree binding: cwd resolution follows these, not the base checkout.
    assert row["worktree_id"] == "wt-1"
    assert row["worktree_branch"] == "wt/fix-thing"
    assert row["worktree_path"] == "/wt/fix-thing"
    assert row["branch"] == "wt/fix-thing"

    # Run binding: composer restores what the parent ran.
    assert row["model"] == "prov:provA:claude-x"
    assert row["effort"] == "high"
    assert row["permission_mode"] == "acceptEdits"
    assert row["context_window"] == 100000
    assert bool(row["fast"]) is True
    assert row["provider_id"] == "provA"

    # The transcript itself came over (fluid node tree copy).
    from app.core.provider.fluid_transcript import fluid_live_messages

    msgs, _ = fluid_live_messages(row["sdk_session_id"], "/workspace")
    assert [m.get("content") for m in msgs] == ["hello", "hi"]


@pytest.mark.parametrize("preview", [False, True])
def test_no_project_fork_reseeds_its_own_runtime_cwd(fork_client, monkeypatch, tmp_path, preview):
    from app.core import config, query_options, session_orchestration
    from app.core.provider import fluid_transcript
    from app.db import database
    from app.db.base import get_cursor, get_db

    _seed_parent()
    database.create_profile("fork-cwd-agent", "Agent", None, {"model": "sonnet"})
    monkeypatch.setitem(config._runtime_overrides, "workspace_dir", tmp_path / "workspace")
    monkeypatch.setattr(config.settings, "claude_projects_dir", tmp_path / "cli-projects")
    monkeypatch.setattr(query_options, "get_security_instructions", lambda *a, **kw: "")
    principal = {"owner": "install-admin", "kind": "admin", "principal_id": "preview"}
    # The parent was the preview's chat; the fork's record is the real one
    # ``record_creator`` writes for the preview cookie the fork request carries.
    read_principal = session_orchestration._principal
    monkeypatch.setattr(
        session_orchestration, "_principal",
        lambda sid: principal if preview and sid == PARENT_SID else read_principal(sid),
    )
    if preview:
        from app.core import preview_access
        monkeypatch.setattr(preview_access, "grant", lambda request: {"token": "preview-cookie"})
    with get_db() as conn:
        get_cursor(conn).execute(
            "UPDATE sessions SET profile_id='fork-cwd-agent', mode='chat', branch=NULL, worktree_id=NULL, "
            "worktree_branch=NULL, worktree_path=NULL, model='sonnet', provider_id=NULL WHERE id=%s", (PARENT_SID,),
        )
    fluid_transcript._set_cli_session_id(PARENT_SDK, "parent-cli")
    parent_options, _ = query_options.build_options_from_profile(
        database.get_profile("fork-cwd-agent"), session_id=PARENT_SID,
    )
    response = fork_client.post(f"/{PARENT_SID}/fork", json={})
    assert response.status_code == 200, response.text
    fork_id = response.json()["session_id"]
    row = database.get_session(fork_id)
    options, _ = query_options.build_options_from_profile(
        database.get_profile("fork-cwd-agent"), session_id=fork_id,
    )
    # Exercise the runtime producer against the exact persisted fork fields,
    # including the inherited chat lane and the recorded parent session.
    assert row["mode"] == "chat" and row["parent_session_id"] == PARENT_SID
    from app.core.session_modes import CHAT_MODE_TOOL_SURFACE, chat_uploads_dir, owner_chat_dir, runtime_session_mode
    # The owner's fork runs as its parent does: the code tools, in the owner's
    # no-project folder. A preview chat's fork keeps the chat ceiling in the
    # chat lane's shared folder, like its parent.
    assert options.cwd == parent_options.cwd
    if preview:
        assert runtime_session_mode(row) == "chat" and options.cwd == str(chat_uploads_dir())
        # The chat ceiling names every tool it allows; the shell is not one.
        assert "Read" in options.allowed_tools and "Bash" not in options.allowed_tools
        assert "Bash" not in CHAT_MODE_TOOL_SURFACE and "run_python" in options.disallowed_tools
    else:
        assert runtime_session_mode(row) == "code" and options.cwd == str(owner_chat_dir())
        assert "Read" not in (options.allowed_tools or []) and not options.disallowed_tools
    handle = fluid_transcript.get_cli_session_id(row["sdk_session_id"])
    assert handle
    expected = fluid_transcript._cli_project_dir(tmp_path / "cli-projects", options.cwd) / f"{handle}.jsonl"
    assert expected.is_file(), f"fork reseed must be where its runtime resumes: {expected}"
    import json
    entries = [json.loads(line) for line in expected.read_text().splitlines()]
    assert {entry["cwd"] for entry in entries} == {options.cwd}
    assert [entry["message"]["content"] for entry in entries if entry["type"] == "user"] == ["hello"]


def test_fluid_fork_stays_hidden_until_its_history_is_copied(fork_client, monkeypatch):
    """A fork row visible mid-copy can take a turn whose event log then blocks
    the inherited one for good; the row appears only once the copy is done."""
    from app.core.provider import fluid_transcript

    _seed_parent()
    real_fork = fluid_transcript.fork_fluid_session
    rows_during_copy = []

    def paused_copy(*args, **kwargs):
        from app.db.base import get_cursor, get_db

        with get_db() as conn:
            cur = get_cursor(conn)
            cur.execute("SELECT id FROM sessions WHERE parent_session_id=%s", (PARENT_SID,))
            rows_during_copy.extend(r["id"] for r in cur.fetchall())
        return real_fork(*args, **kwargs)

    monkeypatch.setattr(fluid_transcript, "fork_fluid_session", paused_copy)
    response = fork_client.post(f"/{PARENT_SID}/fork", json={})
    assert response.status_code == 200, response.text
    assert rows_during_copy == []
    row = sessions_db.get_session(response.json()["session_id"])
    # Created already bound to its copied transcript.
    assert row["sdk_session_id"] and row["sdk_session_id"] != PARENT_SDK
    assert len(fluid_transcript.fluid_transcript_entries(row["sdk_session_id"])) == 2


def test_voice_fork_is_a_normal_conversation(fork_client):
    from app.db.base import get_cursor, get_db

    _seed_parent()
    with get_db() as conn:
        get_cursor(conn).execute("UPDATE sessions SET mode='voice' WHERE id=%s", (PARENT_SID,))
    response = fork_client.post(f"/{PARENT_SID}/fork", json={})
    assert response.status_code == 200, response.text
    assert sessions_db.get_session(response.json()["session_id"])["mode"] is None


def test_owner_fork_gets_the_owner_tools_but_not_orchestration(fork_client, monkeypatch):
    from app.core import session_orchestration
    from app.core.session_modes import owner_workspace_chat
    from app.db.base import get_cursor, get_db

    _seed_parent()
    monkeypatch.setattr(session_orchestration, "_principal", lambda sid: None)
    with get_db() as conn:
        get_cursor(conn).execute(
            "UPDATE sessions SET mode='chat', project_id=NULL, project_v2_id=NULL WHERE id=%s", (PARENT_SID,),
        )
    response = fork_client.post(f"/{PARENT_SID}/fork", json={})
    assert response.status_code == 200, response.text
    row = sessions_db.get_session(response.json()["session_id"])
    assert owner_workspace_chat(row)
    assert not session_orchestration.is_owner_session(row, principal=None)
    # A worker naming the same parent stays out of the owner's tools, and so
    # does a legacy fork stored without a lane (its folder holds its resume).
    assert not owner_workspace_chat({**row, "is_worker": True})
    assert not owner_workspace_chat({**row, "mode": None})


def test_fork_copies_app_event_log_with_turn_ids(fork_client):
    """Whole-session fork must replay the live session_events, not backfill.

    The V2 chat groups work by turn_id. Reconstructing from the node tree
    stamps every event turn_id='backfill' and collapses every work group
    into one.
    """
    from app.db import session_events as se

    _seed_parent()
    se.append_events(PARENT_SID, [
        {"type": "turn.started", "turn_id": "turn-1", "payload": {"profile_id": "p"}},
        {"type": "message.user", "turn_id": "turn-1", "payload": {"content": "hello"}},
        {"type": "tool.use", "turn_id": "turn-1", "payload": {"name": "Read"}},
        {"type": "tool.result", "turn_id": "turn-1", "payload": {"is_error": False}},
        {"type": "message.assistant", "turn_id": "turn-1", "payload": {"content": "hi"}},
        {"type": "turn.completed", "turn_id": "turn-1", "payload": {}},
        {"type": "turn.started", "turn_id": "turn-2", "payload": {"profile_id": "p"}},
        {"type": "message.user", "turn_id": "turn-2", "payload": {"content": "more"}},
        {"type": "turn.completed", "turn_id": "turn-2", "payload": {}},
    ])

    resp = fork_client.post(f"/{PARENT_SID}/fork", json={})
    assert resp.status_code == 200, resp.text
    fork_sid = resp.json()["session_id"]

    copied = se.get_events(fork_sid)
    assert [e["event_type"] for e in copied] == [
        "turn.started", "message.user", "tool.use", "tool.result",
        "message.assistant", "turn.completed",
        "turn.started", "message.user", "turn.completed",
    ]
    assert [e["turn_id"] for e in copied] == [
        "turn-1", "turn-1", "turn-1", "turn-1", "turn-1", "turn-1",
        "turn-2", "turn-2", "turn-2",
    ]
    assert "backfill" not in {e["turn_id"] for e in copied}
    # Parent log stays put.
    assert se.get_max_seq(PARENT_SID) == 9
    assert se.get_max_seq(fork_sid) == 9


def _readable(session_id, digest):
    """Whether the owner gets this page through ``session_id``."""
    from types import SimpleNamespace

    from fastapi import HTTPException

    from app.core.artifact_access import authorize_session_artifact
    from app.db.artifacts import get_artifact

    request = SimpleNamespace(state=SimpleNamespace(is_admin=True))
    try:
        authorize_session_artifact(request, get_artifact(digest), digest, session_id)
    except HTTPException:
        return False
    return True


def _pack(session_id, monkeypatch, last="queued_message.withdrawn"):
    """Move the chat's old events into blocks, behind one last event."""
    from app.db import session_events as se

    session_event_cases.small_blocks(monkeypatch, 1)
    se.append_events(session_id, [{"type": last, "payload": {"content": "last"}}])
    session_event_cases.age(session_id)
    assert session_event_cases.pack(session_id)["blocks"]


def _artifact_rows(session_id):
    from app.db.base import get_db

    with get_db() as conn:
        cur = conn.cursor()
        cur.execute("SELECT COUNT(*) AS n FROM session_events WHERE session_id=%s AND event_type='artifact.created'",
                    (session_id,))
        return cur.fetchone()["n"]


def _seed_pages():
    """A chat that showed a page from a tool call, one from code mode, a page
    another chat owns, a failed one, and then, two messages on, a last one."""
    import json

    from app.core.show_page import REGISTERED_NAME, store_page
    from app.db import session_events as se
    from app.db.base import get_cursor, get_db

    for sid in (PARENT_SID, "other-chat"):
        sessions_db.create_session(sid, "default", title=sid, model="sonnet")
    sessions_db.update_session(PARENT_SID, sdk_session_id=PARENT_SDK)
    se.append_events(PARENT_SID, [{"type": "message.user", "payload": {"content": "hello"}}])
    pages = {name: store_page("other-chat" if name == "foreign" else PARENT_SID, f"<p>{name}</p>".encode())
             for name in ("direct", "nested", "foreign", "failed", "later")}

    def call(tool_id, name=REGISTERED_NAME):
        return {"kind": "tooluseblock", "id": tool_id, "name": name, "input": {"title": tool_id}}

    def result(tool_id, text, error=False):
        return {"kind": "toolresultblock", "tool_use_id": tool_id, "is_error": error,
                "content": [{"kind": "text", "text": text}]}

    def shown(name):
        return json.dumps({"success": True, "page_id": pages[name]})

    messages = [
        ("user", [{"kind": "text", "text": "show me"}]),
        ("assistant", [call("direct"), call("foreign", f"mcp__fluid_bundled__{REGISTERED_NAME}"), call("failed"),
                       call("cell", "run_python")]),
        ("user", [result("direct", shown("direct")), result("foreign", shown("foreign")),
                  result("failed", shown("failed"), error=True), result("cell", "done")]),
        ("assistant", [{"kind": "text", "text": "first"}]),
        ("user", [{"kind": "text", "text": "another"}]),
        ("assistant", [call("later", f"mcp__fluid_bundled__{REGISTERED_NAME}")]),
        ("user", [result("later", shown("later"))]),
        ("assistant", [{"kind": "text", "text": "second"}]),
    ]
    events = [
        {"_cls": "ToolUse", "tool_use_id": "cell", "name": "run_python", "input": {}, "message_id": "n2"},
        {"_cls": "ToolUse", "tool_use_id": "inner", "name": REGISTERED_NAME, "input": {"title": "nested"}},
        {"_cls": "ToolResult", "tool_use_id": "inner", "output": shown("nested"), "is_error": False},
        {"_cls": "ToolResult", "tool_use_id": "cell", "output": "done", "is_error": False},
    ]
    with get_db() as conn:
        cur = get_cursor(conn)
        cur.execute("INSERT INTO fluid_sessions (session_id, head_node_id, created_at) VALUES (%s,%s,%s)",
                    (PARENT_SDK, f"n{len(messages)}", 1000.0))
        for i, (role, content) in enumerate(messages, start=1):
            cur.execute("INSERT INTO fluid_session_nodes (session_id,node_id,parent_id,ts,message) "
                        "VALUES (%s,%s,%s,%s,%s)",
                        (PARENT_SDK, f"n{i}", f"n{i - 1}" if i > 1 else None, 1000.0 + i,
                         Json({"role": role, "content": content, "provider_meta": {}})))
        for seq, event in enumerate(events, start=1):
            cur.execute("INSERT INTO fluid_session_events (session_id, seq, event) VALUES (%s,%s,%s)",
                        (PARENT_SDK, seq, Json({**event, "seq": seq, "session_id": PARENT_SDK})))
    return pages


@pytest.mark.parametrize("packed", [False, True], ids=["rows", "packed"])
def test_a_fork_keeps_the_pages_shown_before_its_cut(fork_client, artifacts_dir, monkeypatch, packed):
    import asyncio

    from app.core.history_backfill import ensure_backfilled
    from app.db import session_events as se

    pages = _seed_pages()
    fork = PARENT_SID
    if packed:
        _pack(PARENT_SID, monkeypatch)
        assert not _artifact_rows(PARENT_SID) and _readable(PARENT_SID, pages["later"])
    for cut in (3, 2):  # The second is a fork of the fork.
        resp = fork_client.post(f"/{fork}/fork", json={"message_index": cut})
        assert resp.status_code == 200, resp.text
        fork = resp.json()["session_id"]
        assert {name: _readable(fork, digest) for name, digest in pages.items()} == {
            "direct": True, "nested": True, "foreign": False, "failed": False, "later": False}
        # The references do not stand in for the conversation: history still fills in.
        asyncio.run(ensure_backfilled(fork))
        events = se.get_events(fork)
        assert "message.user" in {event["event_type"] for event in events}
        if packed:
            # The references open this log. Packed, it takes no history again.
            _pack(fork, monkeypatch)
            asyncio.run(ensure_backfilled(fork))
            assert [event["id"] for event in se.get_events(fork)[:-1]] == [event["id"] for event in events]


def test_a_claude_code_fork_keeps_the_pages_shown_before_its_cut(fork_client, artifacts_dir, tmp_path, monkeypatch):
    import json

    from app.core import jsonl_parser
    from app.core.config import settings
    from app.core.show_page import REGISTERED_NAME, store_page
    from app.db import session_events as se

    sessions_db.create_session(PARENT_SID, "default", title="cli", model="sonnet")
    sessions_db.update_session(PARENT_SID, sdk_session_id="cli-parent")
    before, after = (store_page(PARENT_SID, text) for text in (b"<p>before</p>", b"<p>after</p>"))
    entries = [{"type": "user", "uuid": "u0", "message": {"role": "user", "content": "show me"}}]
    for name, digest in (("before", before), ("after", after)):
        entries += [
            {"type": "assistant", "uuid": f"a-{name}", "message": {"role": "assistant", "content": [
                {"type": "tool_use", "id": name, "name": f"mcp__fluid_bundled__{REGISTERED_NAME}", "input": {}}]}},
            {"type": "user", "uuid": f"r-{name}", "message": {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": name,
                 "content": [{"type": "text", "text": json.dumps({"page_id": digest})}]}]}},
        ]
    source = tmp_path / "cli-parent.jsonl"
    source.write_text("\n".join(json.dumps(entry) for entry in entries))
    monkeypatch.setattr(settings, "claude_projects_dir", tmp_path / "projects")
    monkeypatch.setattr(settings, "workspace_dir", tmp_path)
    monkeypatch.setattr(jsonl_parser, "get_session_jsonl_path", lambda *_a, **_k: source)

    resp = fork_client.post(f"/{PARENT_SID}/fork", json={"message_index": 2})
    assert resp.status_code == 200, resp.text
    fork = resp.json()["session_id"]
    assert (_readable(fork, before), _readable(fork, after)) == (True, False)
    types = [event["event_type"] for event in se.get_events(fork)]
    assert types.count("artifact.created") == 1 and "tool.result" in types


@pytest.mark.parametrize("message_index", [3, None], ids=["cut", "whole"])
@pytest.mark.parametrize("path", ["here", "forwarded"])
@pytest.mark.parametrize("login, allowed", [("account-A", True), ("account-B", False), (None, False)])
@pytest.mark.parametrize("packed", [False, True], ids=["rows", "packed"])
def test_a_fork_is_no_way_round_the_chats_artifact_rule(
    fork_client, artifacts_dir, monkeypatch, message_index, path, login, allowed, packed,
):
    """A member's phone started the chat; the owner login may read and fork its
    transcript, but its artifacts only when that account is its own."""
    import asyncio

    from app.api import sessions_fork
    from app.core import preference_identity
    from app.db import mobile_tool_identity
    from app.db import session_events as se
    from app.network import catalog, control

    pages = _seed_pages()
    se.append_events(PARENT_SID, [{"type": "message.user", "payload": {"content": "show me"}}])
    mobile_tool_identity.init_schema()
    mobile_tool_identity.bind(PARENT_SID, dict(owner="account:account-A", kind="paired", principal_id="phone-A",
                                               account_id="account-A", credential_hash="fixture"), new=True)
    monkeypatch.setattr(preference_identity, "local_owner_account", lambda: login)
    if packed:
        _pack(PARENT_SID, monkeypatch)
        assert not _artifact_rows(PARENT_SID)
    assert _readable(PARENT_SID, pages["direct"]) is allowed

    if path == "forwarded":
        # The worker that shows the chat asks the one that runs it (this one, too).
        sent = []

        async def owner_answers(device, action, body=None, **_kw):
            sent.append(body)
            sessions_db.delete_session(body["new_session_id"])  # The asking worker's own copy.
            with monkeypatch.context() as there:
                there.setattr(control, "owner_of", lambda _row: None)
                return await sessions_fork.handle_fork(body, "dev-viewer")

        monkeypatch.setattr(control, "owner_of", lambda row: "dev-owner" if (row or {}).get("id") == PARENT_SID else None)
        monkeypatch.setattr(control, "call", owner_answers)
        monkeypatch.setattr(catalog, "publish_owned", lambda **_kw: 0)

    resp = fork_client.post(f"/{PARENT_SID}/fork", json={"message_index": message_index})
    assert resp.status_code == 200, resp.text
    fork = resp.json()["session_id"]
    shown = ("direct", "nested") if message_index else ("direct", "nested", "later")
    assert {name: _readable(fork, pages[name]) for name in shown} == dict.fromkeys(shown, allowed)

    from app.core.history_backfill import ensure_backfilled

    asyncio.run(ensure_backfilled(fork))
    types = [event["event_type"] for event in se.get_events(fork)]
    assert "message.user" in types and ("artifact.created" in types) is allowed

    if path == "forwarded" and allowed:
        # An older worker does not say who asked: the fork is made without them.
        silent = {k: v for k, v in sent[0].items() if k != "carry_artifacts"} | {"new_session_id": "ses-older0123456789"}
        monkeypatch.setattr(control, "owner_of", lambda _row: None)
        asyncio.run(sessions_fork.handle_fork(silent, "dev-viewer"))
        assert not _readable("ses-older0123456789", pages["direct"])


# ─── A fork that fails leaves nothing behind ─────────────────────────────────

def _everything(tmp_path):
    from app.db.base import get_db

    with get_db() as conn:
        cur = conn.cursor()
        tables = ("sessions", "fluid_sessions", "fluid_session_nodes", "fluid_session_events", "session_events",
                  "session_event_counters")
        counts = {}
        for table in tables:
            cur.execute(f"SELECT COUNT(*) AS n FROM {table}")
            counts[table] = cur.fetchone()["n"]
    return counts, sorted(path.name for path in tmp_path.rglob("*") if path.is_file())


def _claude_code_parent(tmp_path, monkeypatch):
    import json

    from app.core import jsonl_parser
    from app.core.config import settings

    sessions_db.create_session(PARENT_SID, "default", title="cli", model="sonnet")
    sessions_db.update_session(PARENT_SID, sdk_session_id="cli-parent")
    source = tmp_path / "cli-parent.jsonl"
    source.write_text("\n".join(json.dumps({"type": role, "uuid": role, "message": {"role": role, "content": "x"}})
                                for role in ("user", "assistant")))
    monkeypatch.setattr(settings, "claude_projects_dir", tmp_path / "projects")
    monkeypatch.setattr(settings, "workspace_dir", tmp_path)
    monkeypatch.setattr(jsonl_parser, "get_session_jsonl_path", lambda *_a, **_k: source)


@pytest.mark.parametrize("engine", ["fluid", "claude code"])
@pytest.mark.parametrize("failure", ["damaged block", "creator not recorded"])
def test_a_failed_fork_leaves_nothing_behind(fork_client, tmp_path, monkeypatch, engine, failure):
    from app.api import sessions_fork
    from app.db import session_events as se
    from app.db.base import get_db

    if engine == "fluid":
        _seed_parent()
    else:
        _claude_code_parent(tmp_path, monkeypatch)
    se.append_events(PARENT_SID, [{"type": "message.user", "payload": {"content": f"number {at}"}} for at in range(6)])
    if failure == "damaged block":
        _pack(PARENT_SID, monkeypatch)
        with get_db() as conn:
            conn.cursor().execute("UPDATE session_event_blocks SET checksum = 'x'")
    else:
        def broken(*_):
            raise OSError("no space left")

        monkeypatch.setattr(sessions_fork, "record_creator", broken)
    before = _everything(tmp_path)
    for _ in range(2):
        with pytest.raises((sessions_fork.DamagedBlockError, OSError)):
            fork_client.post(f"/{PARENT_SID}/fork", json={})
    assert _everything(tmp_path) == before
    # The cleanup is the failed fork's alone: one that works keeps all it made.
    with get_db() as conn:
        conn.cursor().execute("DELETE FROM session_event_blocks")
    monkeypatch.undo()
    if engine == "fluid":
        assert fork_client.post(f"/{PARENT_SID}/fork", json={}).status_code == 200
        assert _everything(tmp_path)[0]["fluid_sessions"] == before[0]["fluid_sessions"] + 1
