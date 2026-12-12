"""The work-run ceiling (session_modes.work_run_ceiling) and the GitHubRead tool.

Pure checks against real folders and symlinks: no database, no provider.
The fence wiring on both model paths is in test_assistant_proactive_permissions.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import pytest

from app.core import github_read
from app.core.google_workspace import tools as google_tools
from app.core.session_modes import (
    WORK_CAPABILITY_TOOLS,
    WORK_OUTCOME_TOOL,
    WORK_PREPARE_TOOL,
    work_run_ceiling,
)

# Mail, calendar and Drive may not be combined with web.fetch, web.search or
# github.read (they send model-chosen text out): the widest duty with them.
EVERY_CAPABILITY_BUT_OUTWARD = [c for c in WORK_CAPABILITY_TOOLS
                                if c not in ("web.fetch", "web.search", "github.read")]
EVERY_CAPABILITY_BUT_MAIL = [c for c in WORK_CAPABILITY_TOOLS
                             if not c.startswith(("mail.", "calendar.", "drive."))]
GOOGLE = google_tools.CAPABILITY_TOOLS


@pytest.fixture
def scratch(tmp_path: Path) -> Path:
    tmp_path = tmp_path.resolve()
    folder = tmp_path / "workspace" / "agent" / "scratch" / "duty-1"
    folder.mkdir(parents=True)
    (folder / "notes.md").write_text("inside")
    (tmp_path / "secret.txt").write_text("outside")
    return folder


def test_each_capability_grants_exactly_its_tools(scratch: Path) -> None:
    expected = {
        "files": {"Read", "Write", "Edit"},
        "web.search": {"WebSearch"},
        "web.fetch": {"WebFetch"},
        "github.read": {"GitHubRead"},
        "sessions.read": {"ListSessions", "SessionView", "SessionSearch"},
        "usage.read": {"GetUsage"},
        # The old connector pair and Google's own tools: a run registers only
        # one family (google_workspace.tools.select).
        "mail.read": {"gmail_actions", "gmail_invoke", *GOOGLE["mail.read"]},
        "mail.draft": {"gmail_actions", "gmail_invoke", *GOOGLE["mail.draft"]},
        "calendar.read": set(GOOGLE["calendar.read"]),
        "drive.read": set(GOOGLE["drive.read"]),
    }
    assert set(WORK_CAPABILITY_TOOLS) == set(expected)
    for capability, tools in expected.items():
        ceiling = work_run_ceiling([capability], scratch)
        # Every run also reports its outcome and can propose an action.
        tools = tools | {WORK_OUTCOME_TOOL, WORK_PREPARE_TOOL}
        assert ceiling.tools == tools, capability
        assert set(ceiling.surface) == tools | {f"mcp__builtins__{t}" for t in tools}
        assert not set(ceiling.denied) & tools
        # Deciding is the owner's alone: no capability grants it.
        assert {"DecideAction", "mcp__builtins__DecideAction"} <= set(ceiling.denied)
    empty = work_run_ceiling([], scratch)
    # A duty granted nothing can still only report its outcome and propose.
    assert empty.tools == {WORK_OUTCOME_TOOL, WORK_PREPARE_TOOL}
    assert set(empty.surface) == {
        WORK_OUTCOME_TOOL, f"mcp__builtins__{WORK_OUTCOME_TOOL}",
        WORK_PREPARE_TOOL, f"mcp__builtins__{WORK_PREPARE_TOOL}",
    }


@pytest.mark.parametrize(
    "capabilities, message",
    [
        (["files", "shell"], "Unknown duty capability: shell"),
        (["mail.send"], "Unknown duty capability"),
        ("files", "list of capability names"),
        ([["files"]], "list of capability names"),
        (None, "list of capability names"),
        (["mail.read", "web.fetch"], "cannot also search the web"),
        (["mail.draft", "web.fetch"], "cannot also search the web"),
        (["mail.read", "mail.draft", "web.fetch", "files"], "cannot also search the web"),
        (["calendar.read", "web.fetch"], "cannot also search the web"),
        (["drive.read", "web.fetch"], "cannot also search the web"),
        (["drive.read", "web.search"], "cannot also search the web"),
        (["mail.read", "github.read"], "cannot also search the web"),
    ],
)
def test_capability_lists_it_cannot_vouch_for_are_refused(
    scratch: Path, capabilities: Any, message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        work_run_ceiling(capabilities, scratch)


@pytest.mark.parametrize("folder", [None, "", "relative/scratch", "/tmp/../etc"])
def test_scratch_folder_must_be_absolute(folder: Any) -> None:
    with pytest.raises(ValueError, match="scratch folder"):
        work_run_ceiling(["files"], folder)


@pytest.mark.parametrize(
    "capabilities", [EVERY_CAPABILITY_BUT_OUTWARD, EVERY_CAPABILITY_BUT_MAIL]
)
def test_nothing_grants_shell_delegation_orchestration_vault_cron_or_third_party(
    scratch: Path, capabilities: list[str]
) -> None:
    ceiling = work_run_ceiling(capabilities, scratch)
    for name in (
        "Bash", "PowerShell", "Monitor", "run_python", "Task", "Agent", "Swarm",
        "StartSession", "MessageSession", "SendMessage", "HandOffSession", "SettleSession",
        "TaskStop", "RemoteTrigger", "NotifyDevices", "PushNotification", "Remember",
        "CronCreate", "CronList", "CronDelete", "ScheduleWakeup",
        "CreateWatch", "ListWatches", "PauseWatch", "StopWatch",
        "RequestChatAccess", "mcp__chat-access__ChatRunCommand",
        "mcp__chat-access__ChatHttpRequest", "mcp__chat-access__ChatResources",
        "mcp__fluid_bundled__mcp__builtins__Task", "mcp__builtins__NotifyDevices",
        "mcp__evil__read", "mcp__gmail__send", "mcp__browser__browser_eval",
        "slack_invoke", "discord_invoke", "mcp__builtins__telegram_invoke",
        "MultiEdit", "NotebookEdit", "LSP", "ToolSearch", "Skill", "FutureCLIWrite",
        # The owner agent's settings: only a message the owner types changes them.
        "AgentSettings", "mcp__builtins__AgentSettings",
    ):
        assert ceiling.check(name, {}), name
    for name in ("Bash", "Task", "StartSession", "NotifyDevices", "CronCreate", "CreateWatch"):
        assert name in ceiling.denied, name


def test_files_stay_inside_the_scratch_folder(scratch: Path, tmp_path: Path) -> None:
    ceiling = work_run_ceiling(["files"], scratch)
    inside = str(scratch / "notes.md")
    outside = str(tmp_path / "secret.txt")
    (scratch / "link-to-file").symlink_to(tmp_path / "secret.txt")
    (scratch / "link-to-dir").symlink_to(tmp_path)
    sibling = scratch.parent / (scratch.name + "-evil")
    sibling.mkdir()

    assert ceiling.check("Read", {"file_path": inside}) is None
    assert ceiling.check("Write", {"file_path": str(scratch / "new" / "out.md"), "content": "x"}) is None
    assert ceiling.check("Edit", {"file_path": inside, "old_string": "a", "new_string": "b"}) is None
    for spelling in ("Read", "mcp__fluid_bundled__Read", "mcp__builtins__Read"):
        assert ceiling.check(spelling, {"file_path": inside}) is None, spelling

    for name, data in [
        ("Read", {"file_path": outside}),
        ("Read", {"file_path": str(scratch / ".." / ".." / ".." / ".." / "secret.txt")}),
        ("Read", {"file_path": str(scratch / "link-to-file")}),
        ("Read", {"file_path": str(scratch / "link-to-dir" / "secret.txt")}),
        ("Read", {"file_path": str(sibling / "x")}),
        ("Read", {"file_path": "notes.md"}),
        ("Read", {"file_path": "~/secret.txt"}),
        ("Read", {"file_path": " " + inside}),
        ("Read", {"file_path": inside, "path": outside}),
        ("Read", {}),
        ("Read", None),
        ("Read", {"file_path": 7}),
        ("Write", {"file_path": outside, "content": "x"}),
        ("Write", {"file_path": str(scratch / ".." / "escape.md"), "content": "x"}),
        ("Write", {"file_path": str(scratch / "link-to-file"), "content": "x"}),
        ("Edit", {"file_path": str(scratch / "link-to-dir" / "secret.txt")}),
    ]:
        assert ceiling.check(name, data), (name, data)
    # Without the files capability nothing in the folder is reachable either.
    assert work_run_ceiling(["web.search"], scratch).check("Read", {"file_path": inside})


def test_search_tools_are_never_granted_even_rooted_in_scratch(scratch: Path, tmp_path: Path) -> None:
    # A search opens whatever its root holds: a symlink or junction planted in
    # scratch would reach outside it, so Glob and Grep are not offered at all.
    (scratch / "link-to-dir").symlink_to(tmp_path)
    ceiling = work_run_ceiling(EVERY_CAPABILITY_BUT_OUTWARD, scratch)
    offered = {spelling.rsplit("__", 1)[-1] for spelling in ceiling.surface}
    assert not {"Glob", "Grep", "LS"} & offered
    for name in ("Glob", "Grep", "mcp__fluid_bundled__Glob", "mcp__builtins__Grep",
                 "mcp__attachments__Glob", "mcp__attachments__Grep", "LS"):
        assert ceiling.check(name, {"pattern": "*", "path": str(scratch)}), name
    for name in ("Glob", "Grep", "mcp__attachments__Glob", "mcp__attachments__Grep"):
        assert name in ceiling.denied, name


def test_a_missing_scratch_component_replaced_by_a_symlink_denies_everything(
    tmp_path: Path,
) -> None:
    real = tmp_path / "elsewhere"
    real.mkdir()
    (real / "a.md").write_text("x")
    planted = tmp_path / "scratch"
    planted.symlink_to(real)
    ceiling = work_run_ceiling(["files"], planted)
    assert ceiling.check("Read", {"file_path": str(planted / "a.md")})


GMAIL_READS = ["search_messages", "list_messages", "read_message", "get_profile", "list_labels"]
NEVER = [
    "send_email", "reply_email", "forward_email", "trash_message", "untrash_message",
    "delete_message", "modify_labels", "create_label", "mark_read", "mark_unread",
    "archive_message", "send_draft", "brand_new_action", "SEND_EMAIL", "",
]


@pytest.mark.parametrize(
    "capabilities, allowed",
    [
        (["mail.read"], GMAIL_READS),
        (["mail.draft"], ["create_draft"]),
        (["mail.read", "mail.draft"], [*GMAIL_READS, "create_draft"]),
        (["files"], []),
    ],
)
def test_gmail_is_filtered_by_action(scratch: Path, capabilities: list[str], allowed: list[str]) -> None:
    ceiling = work_run_ceiling(capabilities, scratch)
    assert ceiling.mail_actions == frozenset(allowed)
    for name in ("gmail_invoke", "mcp__builtins__gmail_invoke",
                 "mcp__fluid_bundled__mcp__builtins__gmail_invoke"):
        for action in [*GMAIL_READS, "create_draft"]:
            denial = ceiling.check(name, {"action": action, "params": {}})
            assert (denial is None) == (action in allowed), (name, action)
        for action in NEVER:
            assert ceiling.check(name, {"action": action, "params": {}}), (name, action)
        assert ceiling.check(name, {"action": ["read_message"]})
        assert ceiling.check(name, {})


@pytest.mark.parametrize(
    "data",
    [
        {"path": "repos/octo/demo/issues?state=open&per_page=20"},
        {"path": "/repos/octo/demo/actions/runs?branch=main"},
        {"path": "user", "method": "GET"},
        {"path": "repos/octo/demo/pulls", "method": "get"},
    ],
)
def test_github_read_accepts_plain_get_paths(data: dict[str, Any]) -> None:
    assert github_read.problem(data) is None


@pytest.mark.parametrize(
    "data, reason",
    [
        ({"path": "repos/o/r/issues", "method": "POST"}, "only GET"),
        ({"path": "repos/o/r/issues", "method": "DELETE"}, "only GET"),
        ({"path": "repos/o/r/issues", "method": "HEAD"}, "only GET"),
        ({"path": "repos/o/r/issues", "body": "{}"}, "request bodies"),
        ({"path": "repos/o/r/issues", "fields": {"title": "x"}}, "request bodies"),
        ({"path": "repos/o/r/issues", "raw_field": ["title=x"]}, "request bodies"),
        ({"path": "repos/o/r/issues", "headers": {"X": "y"}}, "request bodies"),
        ({"path": "repos/o/r/issues", "flags": ["-X", "POST"]}, "request bodies"),
        ({"path": "repos/o/r/issues -X POST"}, "plain API path"),
        ({"path": "-XPOST"}, "plain API path"),
        ({"path": "--method=POST"}, "plain API path"),
        ({"path": "https://example.com/x"}, "plain API path"),
        ({"path": "//example.com/x"}, "plain API path"),
        ({"path": "repos/../user"}, "plain API path"),
        ({"path": "repos/{owner}/{repo}"}, "plain API path"),
        ({"path": "graphql"}, "graphql"),
        ({"path": "/graphql?query=x"}, "graphql"),
        ({"path": ""}, "path is required"),
        ({}, "path is required"),
        ("repos/o/r", "object"),
    ],
)
def test_github_read_refuses_writes_bodies_flags_and_urls(data: Any, reason: str) -> None:
    assert reason in (github_read.problem(data) or "")


def test_the_ceiling_applies_the_github_rules(scratch: Path) -> None:
    ceiling = work_run_ceiling(["github.read"], scratch)
    assert ceiling.check("mcp__builtins__GitHubRead", {"path": "repos/o/r/issues"}) is None
    assert "only GET" in ceiling.check("GitHubRead", {"path": "repos/o/r/issues", "method": "POST"})
    assert ceiling.check("GitHubRead", {"path": "repos/o/r/issues", "body": "x"})


async def test_github_read_tool_never_starts_gh_for_a_refused_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.core import watch_sources

    calls: list[str] = []

    async def gh_api(endpoint: str) -> Any:
        calls.append(endpoint)
        return [{"number": 1}]

    monkeypatch.setattr(watch_sources, "gh_api", gh_api)
    (tool,) = github_read.tools()
    assert tool.name == "GitHubRead"
    refused = await tool.handler({"path": "repos/o/r/issues", "method": "POST"})
    assert refused["is_error"] and "only GET" in refused["content"][0]["text"]
    refused = await tool.handler({"path": "repos/o/r/issues", "fields": {"a": "b"}})
    assert refused["is_error"]
    assert calls == []
    ok = await tool.handler({"path": "/repos/o/r/issues?state=open"})
    assert not ok.get("is_error") and '"number": 1' in ok["content"][0]["text"]
    assert calls == ["repos/o/r/issues?state=open"]


def test_scratch_folder_is_named_under_the_workspace(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from app.core.config import settings
    from app.core.session_modes import work_scratch_dir

    monkeypatch.setattr(settings, "workspace_dir", tmp_path)
    assert work_scratch_dir("3f2a-b") == tmp_path.resolve() / "agent" / "scratch" / "3f2a-b"
    for bad in ("../x", "a/b", "", ".hidden", "a b", None, os.sep):
        with pytest.raises(ValueError):
            work_scratch_dir(bad)  # type: ignore[arg-type]
