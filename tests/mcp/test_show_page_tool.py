"""ShowPage: a page kept by the app and shown inline in the chat."""
import asyncio
import json
import os
import time

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from app.core import artifact_store, show_page
from app.core.show_page import MAX_PAGE_BYTES, REGISTERED_NAME, PageFiles, page_problems
from tests.mcp.tool_helpers import builtin_tools_by_name

PAGE = "<h1>Weekly signups</h1><script>document.title = 'x'</script>"


@pytest.fixture
def chat(artifacts_dir, mock_db, tmp_path, monkeypatch):
    """A project chat ``s`` working in ``tmp_path/project``."""
    from app.db import api_users, sessions

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    project = tmp_path / "project"
    project.mkdir()
    (project / ".git").mkdir()
    api_users.create_api_user("user", "User", "hash")
    sessions.create_session("s", "default", api_user_id="user")
    return project


def show(project, *, session_id="s", pages=None, **args):
    tool = builtin_tools_by_name(session_id, cwd=str(project), pages=pages or PageFiles())["ShowPage"]
    result = asyncio.run(tool.handler({"title": "Signups", **args}))
    return bool(result.get("isError")), json.loads(result["content"][0]["text"])


def stored(body):
    return artifact_store.artifact_path(body["page_id"]).read_bytes()


def test_offered_everywhere_as_a_safe_loaded_tool_that_no_mode_asks_about():
    from app.core.background_permissions import TOOL_LEVELS, LOW
    from app.core.provider import fluid_tool_bridge as bridge
    from app.core.session_modes import (
        CHAT_MODE_BASIC_TOOL_SURFACE, CHAT_MODE_TOOL_SURFACE, mode_approves_without_prompt,
    )
    from app.mcp.builtin_tools import get_builtin_tool_names

    assert REGISTERED_NAME in get_builtin_tool_names()
    assert bridge.BUILTINS_RISK_MAP["ShowPage"] == "safe" and TOOL_LEVELS["ShowPage"] == LOW
    for tier in (bridge.NATIVE_EAGER_TOOLS, bridge.DELEGATED_LOADED_TOOLS, bridge.ACP_LOADED_TOOLS,
                 CHAT_MODE_BASIC_TOOL_SURFACE, CHAT_MODE_TOOL_SURFACE):
        assert REGISTERED_NAME in tier
    for mode in (None, "default", "plan", "acceptEdits", "auto", "bypassPermissions"):
        assert mode_approves_without_prompt(mode, REGISTERED_NAME, {"html": PAGE})
    assert not mode_approves_without_prompt("default", "mcp__other__ShowPage", {})


def test_a_task_worker_is_not_offered_it():
    assert "ShowPage" in builtin_tools_by_name("s")
    assert "ShowPage" not in builtin_tools_by_name("s", pages=None)


def test_inline_html_is_stored_and_the_agent_told_what_to_do_next(chat):
    failed, body = show(chat, html=PAGE, path="  ")
    assert not failed and body["success"]
    assert stored(body) == PAGE.encode()
    assert "Do not link it" in body["note"] and "again" in body["note"]
    assert "will_not_load" not in body
    assert "/" not in body["page_id"]  # Not a URL the agent could embed as well.
    assert [p for p in chat.iterdir() if p.name != ".git"] == []


def test_a_page_from_a_file_outlives_the_file(chat):
    file = chat / "chart.html"
    file.write_text(PAGE, encoding="utf-8")
    for path in ("chart.html", str(file)):
        failed, body = show(chat, path=path, html="\n")
        assert not failed, body
    file.unlink()
    assert stored(body) == PAGE.encode()


@pytest.mark.parametrize("args, says", [
    ({"title": " ", "html": PAGE}, "title is required"),
    ({}, "Pass its markup as html"),
    ({"html": "  \n"}, "Pass its markup as html"),
    ({"html": PAGE, "path": "a.html"}, "not both"),
    ({"html": "x" * (MAX_PAGE_BYTES + 1)}, "over 2 MiB"),
    ({"html": 5}, "html must be text"),
    ({"path": "missing.html"}, "No file at missing.html"),
    ({"path": "notes.txt"}, ".html or .htm"),
    ({"path": "empty.html"}, "That file is empty"),
    ({"path": "big.html"}, "over 2 MiB"),
    ({"path": "utf16.html"}, "UTF-8"),
    ({"path": "folder.html"}, "regular .html file"),
    ({"path": "linked.html"}, ".html or .htm"),
    ({"path": "out.html"}, "inside this chat's working folder"),
    ({"path": "../outside.html"}, "inside this chat's working folder"),
    ({"path": ".credential-keys/page.html"}, "permission rule"),
])
def test_refusals_say_what_to_do_and_store_nothing(chat, artifacts_dir, args, says):
    (chat / "notes.txt").write_text("secret")
    (chat / "empty.html").write_text(" ")
    (chat / "big.html").write_text("x" * (MAX_PAGE_BYTES + 1))
    (chat / "utf16.html").write_text("<p>hi</p>", encoding="utf-16")
    (chat / "folder.html").mkdir()
    (chat / ".credential-keys").mkdir()
    (chat / ".credential-keys" / "page.html").write_text(PAGE)
    outside = chat.parent / "outside.html"
    outside.write_text(PAGE)
    os.symlink(chat / "notes.txt", chat / "linked.html")
    os.symlink(outside, chat / "out.html")
    failed, body = show(chat, **args)
    assert failed and body["success"] is False
    assert says in body["error"]
    assert not artifacts_dir.exists()


def test_a_path_may_also_come_from_folders_the_chat_was_given(chat, tmp_path):
    extra = tmp_path / "extra"
    extra.mkdir()
    (extra / "page.html").write_text(PAGE)
    assert show(chat, path=str(extra / "page.html"))[0]
    failed, _ = show(chat, path=str(extra / "page.html"), pages=PageFiles(folders=lambda: [str(extra)]))
    assert not failed


@pytest.mark.parametrize("folder, rule", [
    (".fluid", "Read(private/**)"), (".claude", "Read(private/**)"), (".claude", "Read(/private/**)"),
    (".claude", "Read"),
])
@pytest.mark.parametrize("decision", ["deny", "ask"])
def test_a_settings_rule_on_read_covers_the_path(chat, folder, rule, decision):
    (chat / "private").mkdir()
    (chat / "private" / "page.html").write_text(PAGE)
    assert not show(chat, path="private/page.html")[0]
    (chat / folder).mkdir()
    (chat / folder / "settings.json").write_text(json.dumps({"permissions": {decision: [rule]}}))
    failed, body = show(chat, path="private/page.html")
    assert failed and "permission rule" in body["error"]


def test_a_saved_deny_on_read_covers_the_path(chat, monkeypatch):
    from app.core.provider import delegated_saved_rules

    (chat / "page.html").write_text(PAGE)
    asked = []
    monkeypatch.setattr(delegated_saved_rules, "saved_rule_decision",
                        lambda *call: asked.append(call) or "deny")
    failed, body = show(chat, path="page.html")
    assert failed and "permission rule" in body["error"]
    assert asked[0][0] == "s" and asked[0][2] == "Read"


def test_a_chat_that_may_not_read_can_still_pass_html(chat):
    (chat / "page.html").write_text(PAGE)
    blind = PageFiles(readable=False)
    failed, body = show(chat, path="page.html", pages=blind)
    assert failed and "cannot read files" in body["error"]
    assert not show(chat, html=PAGE, pages=blind)[0]


def test_a_no_project_chat_reads_only_its_attachments(chat, tmp_path, monkeypatch):
    from app.core import session_modes

    uploads = tmp_path / "chat-uploads"
    uploads.mkdir()
    (uploads / "page.html").write_text(PAGE)
    (chat / "page.html").write_text(PAGE)
    monkeypatch.setattr(session_modes, "chat_uploads_dir", lambda: uploads)
    lane = PageFiles(chat_lane=True)
    assert not show(chat, path="page.html", pages=lane)[0]
    failed, body = show(chat, path=str(chat / "page.html"), pages=lane)
    assert failed and "attached to it" in body["error"]


def test_the_owners_coordinating_chat_shows_only_what_it_may_read_without_asking(chat, tmp_path, monkeypatch):
    from app.core import coordinator_files, session_modes, session_orchestration

    uploads = tmp_path / "chat-uploads"
    uploads.mkdir()
    monkeypatch.setattr(session_modes, "chat_uploads_dir", lambda: uploads)
    monkeypatch.setattr(coordinator_files, "roots", lambda: [uploads, chat])
    monkeypatch.setattr(session_orchestration, "is_owner_session", lambda _sid: True)
    lane = PageFiles(chat_lane=True, owner_coordinator=True)
    (uploads / "page.html").write_text(PAGE)
    for name in ("page.html", "secrets.html"):
        (chat / name).write_text(PAGE)
    os.symlink(chat / "secrets.html", chat / "linked.html")
    for path in ("page.html", str(chat / "page.html")):
        assert not show(chat, path=path, pages=lane)[0]
    for name in ("secrets.html", "linked.html"):
        failed, body = show(chat, path=str(chat / name), pages=lane)
        assert failed and "permission rule" in body["error"]


@pytest.mark.parametrize("mode, config, readable", [
    ("code", {}, True),
    ("code", {"disallowed_tools": ["Read"]}, False),
    ("code", {"disallowed_tools": ["mcp__attachments__Read"]}, False),
    ("code", {"allowed_tools": ["mcp__builtins__ShowPage"]}, False),
    ("code", {"allowed_tools": ["mcp__builtins__ShowPage", "mcp__attachments__Read"]}, False),
    ("code", {"allowed_tools": ["mcp__builtins__ShowPage", "Read"]}, True),
    ("chat", {}, True),
    ("chat", {"disallowed_tools": ["Read"]}, False),
    ("chat", {"disallowed_tools": ["mcp__attachments__*"]}, False),
    ("chat", {"allowed_tools": ["mcp__builtins__ShowPage"]}, False),
    ("chat", {"allowed_tools": ["mcp__builtins__ShowPage", "Read"]}, True),
])
def test_a_path_needs_the_reader_the_chats_own_lane_uses(mock_db, monkeypatch, mode, config, readable):
    import app.core.query_options as qo
    from app.db import api_users, sessions
    from app.mcp import builtin_tools

    api_users.create_api_user("user", "User", "hash")
    sessions.create_session("lane", "default", mode=mode, api_user_id="user" if mode == "chat" else None)
    built = {}
    real = builtin_tools.create_builtin_tools_server
    monkeypatch.setattr(builtin_tools, "create_builtin_tools_server",
                        lambda *args, **kw: built.update(kw) or real(*args, **kw))
    qo.build_options_from_profile(
        profile={"id": "t", "config": {"model": "opus", "tools_preset": "claude_code", **config}},
        session_id="lane")
    assert (built["pages"].readable, built["pages"].chat_lane) == (readable, mode == "chat")


def test_blocked_references_are_named_and_the_page_is_still_shown(chat):
    failed, body = show(chat, html=(
        '<link rel="stylesheet" href="https://cdn.example/a.css"><script src="https://cdn.example/chart.js"></script>'
        '<style>@import "b.css"; p{background:url(bg.png)}</style><img src="logo.png"><img src="data:image/png;base64,AA">'
        '<svg><use href="#mark"/></svg><a href="https://example.com">a link still works</a>'
        '<script type="module">import x from "https://esm.example/x"; fetch("/api/data")</script>'))
    assert not failed
    assert set(body["will_not_load"]) == {
        "https://cdn.example/a.css", "https://cdn.example/chart.js", "b.css", "bg.png", "logo.png",
        "https://esm.example/x", "/api/data",
    }
    assert "inline them" in body["fix"]
    assert page_problems("<p>1 < 2</p><![broken") == ([], False)


@pytest.mark.parametrize("html, told", [
    *((f"<style>main{{height:{value}}}</style>", True) for value in (
        "100vh", "calc(100VH - 200px)", "50.5svh", ".5dvh", "100lvh", "min(90vb,400px)", "80vmax", "10svb", "1dvmax")),
    ('<div style="min-height:100vh">x</div>', True),
    ("<svg><style>/* it's */ g{y:-5vh}</style></svg>", True),
    ("<p>Set height:100vh; <code>50dvh</code></p><!-- <style>p{height:100vh}</style> -->", False),
    ("<script>const css = 'height:100vh'</script><p title='100vh' class='h-100vh'>x</p>", False),
    ("<style>/* not 100vh */ .h-100vh,#a1vh{width:50vw;height:300px;margin:2vmin} p::after{content:'100vh'}</style>", False),
    ("<style>p{height:100vh", True),
])
def test_viewport_height_units_are_named_and_the_page_is_still_shown(chat, html, told):
    failed, body = show(chat, html=html)
    assert not failed and body["page_id"] and "will_not_load" not in body
    assert ("px heights" in body.get("viewport_units", "")) is told


@pytest.mark.parametrize("before", ["<style>p{a:%s}", "<style>%s}", "<script>%s</script><style>"])
@pytest.mark.parametrize("run", ["1" * 100_000, "url(" * 25_000, "import" + " " * 100_000, "/*" * 50_000 + "*/", "url(" + " " * 100_000])
def test_a_long_run_that_matches_nothing_does_not_hold_up_the_check(before, run):
    started = time.monotonic()
    assert page_problems(before % run + "q{height:50vh}</style>")[1]
    assert time.monotonic() - started < 5  # Milliseconds; a pattern that rescans takes far longer.


def test_a_page_of_endless_tags_is_checked_only_so_far():
    head = '<img src="a.png"><style>p{height:50vh}</style>'
    assert page_problems(head + "<b></b>" * 300_000 + '<img src="b.png">') == (["a.png"], True)


def test_only_readers_of_the_chat_get_the_page_and_never_as_a_page(chat):
    """Opened as a URL, stored HTML downloads; it must never run on our origin."""
    from app.api.artifacts import _require_auth_or_signed, router
    from app.db import api_users, sessions
    from app.main import SecurityHeadersMiddleware

    api_users.create_api_user("other", "Other", "other-hash")
    sessions.create_session("theirs", "default", api_user_id="other")
    app = FastAPI()
    app.include_router(router)
    app.add_middleware(SecurityHeadersMiddleware)

    def authenticate(request: Request):
        request.state.api_user = {"id": request.headers["x-user"]}
        return "token"

    app.dependency_overrides[_require_auth_or_signed] = authenticate
    _, body = show(chat, html=PAGE)
    url = f"/api/v1/artifacts/{body['page_id']}"
    with TestClient(app) as client:
        mine = client.get(f"{url}?session_id=s", headers={"x-user": "user"})
        assert mine.status_code == 200 and mine.content == PAGE.encode()
        assert mine.headers["content-disposition"].startswith("attachment")
        assert mine.headers["x-content-type-options"] == "nosniff"
        theirs = {"x-user": "other"}
        for query in ("", "?session_id=s", "?session_id=theirs"):
            assert client.get(url + query, headers=theirs).status_code == 404
        assert client.get(f"{url}/video.mp4?session_id=s", headers={"x-user": "user"}).status_code == 404
        # The same page shown in their own chat is theirs to read there.
        assert not show(chat, session_id="theirs", html=PAGE)[0]
        assert client.get(f"{url}?session_id=theirs", headers=theirs).status_code == 200
        assert client.get(f"{url}?session_id=s", headers=theirs).status_code == 404


def test_showing_a_page_twice_records_it_once(chat, mock_db):
    show(chat, html=PAGE)
    show(chat, html=PAGE)
    rows = mock_db.execute("SELECT id FROM session_events WHERE session_id='s' "
                           "AND event_type='artifact.created'").fetchall()
    assert len(rows) == 1


def test_the_transcript_keeps_the_start_of_an_inline_page_only():
    from app.api.sessions_helpers import cap_tool_input
    from app.core.turn_recorder import _translate_shared

    html = "<p>" + "x" * 50_000
    for name in ("mcp__builtins__ShowPage", "mcp__fluid_bundled__mcp__builtins__ShowPage"):
        event, = _translate_shared({"type": "tool_use", "id": "t", "name": name,
                                    "input": {"title": "T", "html": html}}, "s")
        shown = event["payload"]["input"]
        assert shown["title"] == "T" and len(shown["html"]) < 2100
        # The history views' own cap leaves it alone rather than cutting twice.
        assert cap_tool_input(shown) == (shown, False)
    for name in ("Write", "mcp__other__ShowPage", "mcp__fluid_bundled__mcp__other__ShowPage"):
        other, = _translate_shared({"type": "tool_use", "id": "t", "name": name, "input": {"html": html}}, "s")
        assert other["payload"]["input"]["html"] == html
    assert show_page.display_input("mcp__builtins__ShowPage", {"html": PAGE}) == {"html": PAGE}
