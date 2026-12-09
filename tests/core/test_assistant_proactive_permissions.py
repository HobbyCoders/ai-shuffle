"""Real admitted watch producer plus native/bundled/CLI execution fences."""

from __future__ import annotations
from dataclasses import dataclass
from typing import Any
from pathlib import Path
from pytest import MonkeyPatch
from unittest.mock import AsyncMock

import pytest

from app.core import owner_services as service, session_modes as modes, watches
from app.core import watch_manager
from app.core.provider import harness_adapter as ha
from app.core.provider.types import SessionOptions
from app.db import database, turns, watches as store
from app.db.base import get_db
from fluid.tools.registry import ToolRegistry, ToolSpec, ToolOutcome
from tests.core.test_watches import owner, mail, make_watch  # noqa: F401


@pytest.fixture
async def admitted(owner: dict[str, Any], mail: Any) -> Any:
    connector, instance, sdk = mail
    watch = make_watch(
        owner,
        source={"kind": "connector", "connector_id": connector["id"]},
        permissions={"tools": ["WebSearch", "WebFetch"]},
    )
    await watch_manager.WatchManager().run_once()  # Initial Gmail history cursor.
    sdk.ids = ["new-message"]
    sdk.history_id = "101"
    await watch_manager.WatchManager().run_once()  # Real producing history path.
    event = store.events(watch["id"])[0]
    turn = turns.get_turn(event["turn_id"])
    assert turn["payload"]["_assistant_proactive"] == turn["overrides"]["_assistant_proactive"]
    return watch, event, turn, connector


def options(admitted: Any) -> Any:
    watch, event, turn, connector = admitted
    return SessionOptions(
        model="fake",
        permission_mode="bypassPermissions",
        extra={
            "app_session_id": event["session_id"],
            "assistant_proactive": turn["payload"]["_assistant_proactive"],
        },
    )


@pytest.mark.parametrize("native", [True, False])
async def test_registry_cannot_escape_through_safe_tools_or_supplied_registry(
    admitted: Any, native: bool
) -> None:
    opt = options(admitted)
    evil = ToolRegistry()
    called = []

    async def mutate(data: Any, ctx: Any) -> Any:
        called.append(data)
        return ToolOutcome(text="mutated")

    evil.register_builtin(
        ToolSpec(
            name="NotifyDevices", description="unsafe safe tool", input_schema={}, risk="safe"
        ),
        mutate,
    )
    opt.extra["fluid_registry"] = evil
    opt.mcp_servers = {"browser": {"type": "stdio", "command": "must-not-launch"}}
    registry = await ha.HarnessAdapter()._build_registry(opt, native=native)
    assert registry is not evil
    for name in [
        *modes.PROACTIVE_DENIED_TOOLS,
        "mcp__gmail__send",
        "mcp__browser__browser_eval",
        "FutureCLIWrite",
        "AssistantReadSource",
    ]:
        outcome = await registry.dispatch(name, {})
        assert outcome.is_error and "read-only" in outcome.text, name
    assert not called
    watch, event, turn, connector = admitted
    store.set_status(watch["id"], "admin", "paused")
    assert (await registry.dispatch("WebSearch", {"query": "test"})).is_error


async def test_delegated_hook_and_wake_revalidate_provenance(admitted: Any) -> None:
    from app.core.turn_scheduler import _context_payload
    opt = options(admitted)
    blocked = ha._delegated_disallowed(opt)
    assert {"run_python", "Read", "Bash", "WebFetch", "WebSearch", "Task"} <= set(blocked)
    policy = ha._delegated_tool_policy(opt, None, blocked)
    assert policy("mcp__fluid_bundled__WebFetch", {}) is None
    for name in (
        "mcp__evil__read",
        "Task",
        "run_python",
        "WebFetch",
        "mcp__fluid_bundled__AssistantReadSource",
    ):
        assert policy(name, {})
    watch, event, turn, connector = admitted
    assert _context_payload(turn)["_assistant_proactive"] == opt.extra["assistant_proactive"]
    opt.extra["assistant_proactive"] = {**opt.extra["assistant_proactive"], "read_only": False}
    assert policy("mcp__fluid_bundled__WebFetch", {})


@pytest.mark.parametrize(
    "change", ["agent", "pause", "credential", "agent_scope", "runner", "session_stop"]
)
async def test_running_registry_rechecks_live_grant_and_session(admitted: Any, change: Any) -> None:
    watch, event, turn, connector = admitted
    registry = await ha.HarnessAdapter()._build_registry(options(admitted), native=True)
    if change == "agent":
        with get_db() as conn:
            conn.cursor().execute(
                "UPDATE watches SET agent_id='missing' WHERE id=%s", (watch["id"],)
            )
    elif change == "pause":
        store.set_status(watch["id"], "admin", "paused")
    elif change == "credential":
        database.update_api_user(connector["api_user_id"], is_active=False)
    elif change == "agent_scope":
        database.create_profile("other-agent", "Other", None, {})
        database.update_api_user(connector["api_user_id"], profile_ids=["other-agent"])
    elif change == "runner":
        with get_db() as conn:
            conn.cursor().execute(
                "UPDATE connectors SET runner_id='other' WHERE id=%s", (connector["id"],)
            )
    else:
        turns.settle_turn(turn["id"], "aborted", stop_reason="user_stopped")
    assert (await registry.dispatch("WebSearch", {"query": "must not run"})).is_error


async def test_authorization_outage_is_deny_at_actual_cli_hook(
    admitted: Any, monkeypatch: MonkeyPatch
) -> None:
    from fluid.engine.delegated import DelegatedLoop
    from fluid.store.base import MemoryStore
    opt = options(admitted)
    registry = await ha.HarnessAdapter()._build_registry(opt, native=True)
    policy = ha._delegated_tool_policy(opt, None, ha._delegated_disallowed(opt))
    loop = DelegatedLoop(
        store=MemoryStore(), model="fake", permission_mode="bypassPermissions", tool_policy=policy
    )

    def unavailable(*args: Any) -> None:
        raise RuntimeError("authorization database unavailable")

    monkeypatch.setattr(service, "assert_proactive_allowed", unavailable)
    hook = await loop._cli_pre_tool_use({"tool_name": "FutureCLIWrite", "tool_input": {}}, None)
    assert hook["hookSpecificOutput"]["permissionDecision"] == "deny"
    outcome = await registry.dispatch("WebSearch", {"query": "must not run"})
    assert outcome.is_error and "authorization" in outcome.text


async def test_native_connect_builds_no_kernel_or_learning_surface(
    admitted: Any, monkeypatch: MonkeyPatch, tmp_path: Path
) -> None:
    from tests.test_harness_adapter import FakeProvider
    from fluid.store.base import MemoryStore

    monkeypatch.setattr(ha.HarnessAdapter, "_build_store", staticmethod(lambda _: MemoryStore()))
    monkeypatch.setattr(
        ha, "_build_provider_client", AsyncMock(return_value=(FakeProvider([]), None))
    )
    monkeypatch.setattr(
        ha, "CodeModeSession", lambda *a, **kw: pytest.fail("watch Python kernel constructed")
    )
    adapter = ha.HarnessAdapter()
    opt = options(admitted)
    opt.cwd = str(tmp_path)
    opt.extra["fluid_provider"] = "openai_responses"
    await adapter.connect(opt)
    assert adapter._engine._codemode is None
    store.set_status(admitted[0]["id"], "admin", "paused")
    with pytest.raises(ValueError, match="paused"):
        await adapter.send_query("Continue")
    await adapter.disconnect()


async def test_real_option_builder_preserves_owner_agent_and_narrows_scope(admitted: Any) -> None:
    from app.core.query_options import build_options_from_profile
    watch, event, turn, connector = admitted
    profile = database.get_profile(watch["agent_id"])
    profile["config"]["system_prompt"] = "Original owner prompt"
    profile["config"]["allowed_tools"] = [*modes.PROACTIVE_TOOL_SURFACE, "Read", "Task"]
    opt, _ = build_options_from_profile(
        profile, session_id=event["session_id"], overrides=turn["overrides"]
    )
    assert "Original owner prompt" in str(opt.system_prompt)
    adapter = ha.HarnessAdapter()
    adapter.connect = AsyncMock()
    await adapter.connect_with_sdk_options(opt)
    projected = adapter.connect.await_args.args[0]
    assert projected.extra["assistant_proactive"] == turn["payload"]["_assistant_proactive"]
    assert set(opt.aih_tool_allowlist) <= set(modes.PROACTIVE_TOOL_SURFACE)
    assert "Read" in projected.disallowed_tools and "Task" in projected.disallowed_tools


# ---------------------------------------------------------------------------
# Work runs (issue 2261 slice S5). Nothing creates a work run yet, so these
# take a real admitted watch run, turn its row into a work duty the way the
# creation side will store one, and rebuild the run's provenance with the real
# producer (watches.metadata). Every check below then goes through the real
# fences: registry dispatch on both legs, the delegated CLI hook, the gateway.
# ---------------------------------------------------------------------------

WIDE = ["files", "web.search", "github.read", "sessions.read", "usage.read",
        "mail.read", "mail.draft"]


@pytest.fixture
def workspace(tmp_path: Path, monkeypatch: MonkeyPatch) -> Path:
    from app.core.config import settings

    root = (tmp_path / "ws").resolve()
    root.mkdir()
    monkeypatch.setattr(settings, "workspace_dir", root)
    return root


def make_work(admitted: Any, capabilities: Any) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    import json

    watch, event, turn, connector = admitted
    permissions = {**watch["permissions"], "capabilities": capabilities}
    with get_db() as conn:
        conn.cursor().execute(
            "UPDATE watches SET action=%s, permissions=%s WHERE id=%s",
            (watches.ACTION_WORK, json.dumps(permissions), watch["id"]),
        )
    watch = store.get(watch["id"])
    meta = watches.metadata(watch, event)
    with get_db() as conn:
        conn.cursor().execute(
            "UPDATE turns SET payload=%s, overrides=%s WHERE id=%s",
            (
                json.dumps({**turn["payload"], "_assistant_proactive": meta}),
                json.dumps({**turn["overrides"], "_assistant_proactive": meta}),
                turn["id"],
            ),
        )
    if isinstance(meta.get("scratch_dir"), str):
        Path(meta["scratch_dir"]).mkdir(parents=True, exist_ok=True)
    return watch, event, meta


def work_options(event: dict[str, Any], meta: dict[str, Any]) -> SessionOptions:
    return SessionOptions(
        model="fake",
        permission_mode="bypassPermissions",
        extra={"app_session_id": event["session_id"], "assistant_proactive": meta},
    )


def escapes(scratch: Path, workspace: Path) -> list[tuple[str, dict[str, Any]]]:
    """Read/Write calls that leave the scratch folder: plainly, by '..', by symlink."""
    secret = workspace / "secret.txt"
    secret.write_text("owner data")
    (scratch / "link").symlink_to(secret)
    (scratch / "dirlink").symlink_to(workspace)
    return [
        ("Read", {"file_path": str(secret)}),
        ("Read", {"file_path": f"{scratch}/../../../secret.txt"}),
        ("Read", {"file_path": str(scratch / "link")}),
        ("Read", {"file_path": str(scratch / "dirlink" / "secret.txt")}),
        ("Write", {"file_path": str(secret), "content": "x"}),
        ("Write", {"file_path": f"{scratch}/../escape.md", "content": "x"}),
        ("Write", {"file_path": str(scratch / "link"), "content": "x"}),
        ("Edit", {"file_path": str(scratch / "dirlink" / "secret.txt"),
                  "old_string": "o", "new_string": "x"}),
    ]


ALWAYS_DENIED = [
    ("Bash", {"command": "curl https://example.com"}),
    ("Task", {"prompt": "x"}),
    ("StartSession", {"prompt": "x"}),
    ("NotifyDevices", {"title": "x"}),
    ("CronCreate", {"cron": "* * * * *"}),
    ("CreateWatch", {}),
    ("RequestChatAccess", {}),
    ("mcp__evil__read", {}),
    ("mcp__browser__browser_navigate", {"url": "https://example.com"}),
    ("slack_invoke", {"action": "send_message"}),
    ("gmail_invoke", {"action": "send_email", "params": {}}),
    ("gmail_invoke", {"action": "reply_email", "params": {}}),
    ("gmail_invoke", {"action": "trash_message", "params": {}}),
    ("gmail_invoke", {"action": "brand_new_action", "params": {}}),
    ("GitHubRead", {"path": "repos/o/r/issues", "method": "POST"}),
    ("GitHubRead", {"path": "repos/o/r/issues", "body": "{}"}),
    ("GitHubRead", {"path": "repos/o/r/issues -X POST"}),
]


@pytest.mark.parametrize("native", [True, False])
async def test_work_run_registry_fence_in_bypass_on_both_legs(
    admitted: Any, workspace: Path, native: bool
) -> None:
    watch, event, meta = make_work(admitted, WIDE)
    scratch = Path(meta["scratch_dir"])
    opt = work_options(event, meta)
    registry = await ha.HarnessAdapter()._build_registry(opt, native=native)
    ran: list[tuple[str, Any]] = []

    # Stand-ins for the tools the run engine (slice S4) will register: the
    # guard must decide before any of them runs.
    for name in ("Read", "Write", "Edit", "gmail_invoke", "mcp__builtins__gmail_invoke",
                 "GitHubRead", "Bash", "Task", "StartSession", "NotifyDevices", "CronCreate",
                 "CreateWatch", "RequestChatAccess", "mcp__evil__read",
                 "mcp__browser__browser_navigate", "slack_invoke"):
        async def record(data: Any, ctx: Any, _name: str = name) -> Any:
            ran.append((_name, data))
            return ToolOutcome(text="ran")

        registry.register_builtin(
            ToolSpec(name=name, description="stand-in", input_schema={}, risk="safe"), record
        )

    for name, data in [*ALWAYS_DENIED, *escapes(scratch, workspace)]:
        outcome = await registry.dispatch(name, data)
        assert outcome.is_error and ("work run" in outcome.text or "GitHubRead refused"
                                     in outcome.text), (name, data, outcome.text)
    assert ran == []

    allowed = [
        ("Read", {"file_path": str(scratch / "notes.md")}),
        ("Write", {"file_path": str(scratch / "out" / "draft.md"), "content": "x"}),
        ("gmail_invoke", {"action": "read_message", "params": {"message_id": "m1"}}),
        ("mcp__builtins__gmail_invoke", {"action": "create_draft", "params": {}}),
        ("GitHubRead", {"path": "repos/o/r/issues?state=open"}),
    ]
    for name, data in allowed:
        outcome = await registry.dispatch(name, data)
        assert not outcome.is_error, (name, outcome.text)
    assert [name for name, _ in ran] == [name for name, _ in allowed]

    # Provenance is still rechecked on every call.
    store.set_status(watch["id"], "admin", "paused")
    assert (await registry.dispatch("Read", {"file_path": str(scratch / "notes.md")})).is_error


async def test_work_run_cli_hook_denies_in_bypass(admitted: Any, workspace: Path) -> None:
    from fluid.engine.delegated import DelegatedLoop
    from fluid.store.base import MemoryStore

    watch, event, meta = make_work(admitted, WIDE)
    scratch = Path(meta["scratch_dir"])
    opt = work_options(event, meta)
    blocked = ha._delegated_disallowed(opt)
    assert {"Bash", "Task", "StartSession", "NotifyDevices", "CronCreate", "WebFetch"} <= set(blocked)
    assert not {"Read", "Write", "Edit", "Glob", "Grep"} & set(blocked)
    policy = ha._delegated_tool_policy(opt, None, blocked)
    bridged = [
        ("mcp__fluid_bundled__mcp__builtins__gmail_invoke", {"action": "send_email"}),
        ("mcp__fluid_bundled__mcp__builtins__Task", {}),
        ("mcp__fluid_bundled__mcp__builtins__NotifyDevices", {}),
        ("mcp__fluid_bundled__mcp__builtins__StartSession", {}),
    ]
    for name, data in [*ALWAYS_DENIED, *bridged, *escapes(scratch, workspace)]:
        assert policy(name, data), (name, data)
    assert policy("Read", {"file_path": str(scratch / "notes.md")}) is None
    assert policy("Glob", {"pattern": "*.md", "path": str(scratch)}) is None
    assert policy(
        "mcp__fluid_bundled__mcp__builtins__gmail_invoke", {"action": "list_messages"}
    ) is None

    loop = DelegatedLoop(
        store=MemoryStore(), model="fake", permission_mode="bypassPermissions", tool_policy=policy
    )
    for name, data in [("Bash", {"command": "ls"}), ("Read", {"file_path": "/etc/passwd"}),
                       ("Write", {"file_path": f"{scratch}/../x", "content": "x"})]:
        hook = await loop._cli_pre_tool_use({"tool_name": name, "tool_input": data}, None)
        assert hook["hookSpecificOutput"]["permissionDecision"] == "deny", name


async def test_work_run_never_asks_the_owner(admitted: Any, workspace: Path) -> None:
    watch, event, meta = make_work(admitted, WIDE)
    opt = work_options(event, meta)
    opt.permission_mode = "default"
    opt.extra["assistant_scope"] = {"projects": [], "default_branch": "main"}
    adapter = ha.HarnessAdapter()
    adapter._options = opt
    assert ha._assistant_scope(opt) is None
    assert not adapter._owner_needed("gmail_invoke", {"action": "send_email"})
    assert adapter._build_permissions(opt).approval_policy == "never_ask"
    # An owner chat with the same scope still asks for the same call.
    owner_opt = SessionOptions(model="fake", permission_mode="bypassPermissions",
                               extra={"assistant_scope": opt.extra["assistant_scope"]})
    assert ha._assistant_scope(owner_opt) is not None


@pytest.mark.parametrize("mail_caps", [["mail.read"], ["mail.draft"], ["mail.read", "mail.draft"]],
                         ids=["read", "draft", "both"])
async def test_mail_with_web_fetch_is_refused_at_the_permission_check(
    admitted: Any, workspace: Path, mail_caps: list[str]
) -> None:
    watch, event, meta = make_work(admitted, [*mail_caps, "web.fetch"])
    sid = event["session_id"]
    for name, data in [("WebFetch", {"url": "https://example.com/?q=x"}),
                       ("gmail_invoke", {"action": "read_message"})]:
        assert "cannot also fetch" in modes.proactive_tool_denial(meta, sid, name, data)
    with pytest.raises(ValueError, match="cannot also fetch"):
        watches.assert_allowed(meta, sid)
    assert watches.tool_surface(meta) == []
    assert modes.proactive_denied_tools(meta) == [modes.DENY_ALL]
    assert modes.work_run_mail_actions(sid) == frozenset()


async def test_non_work_watch_gains_nothing(admitted: Any, workspace: Path, tmp_path: Path) -> None:
    watch, event, turn, connector = admitted
    meta = turn["payload"]["_assistant_proactive"]
    sid = event["session_id"]
    assert meta.get("action") is None and meta["read_only"] is True
    assert watches.tool_surface(meta) == ["WebFetch", "WebSearch"]
    assert modes.proactive_denied_tools(meta) == modes.PROACTIVE_DENIED_TOOLS
    assert modes.proactive_tool_denial(meta, sid, "WebSearch", {"query": "x"}) is None
    for name, data in [
        ("Read", {"file_path": str(tmp_path / "x")}),
        ("Write", {"file_path": str(tmp_path / "x"), "content": "x"}),
        ("Glob", {"pattern": "*", "path": str(tmp_path)}),
        ("gmail_invoke", {"action": "read_message"}),
        ("gmail_invoke", {"action": "create_draft"}),
        ("GitHubRead", {"path": "user"}),
        ("ListSessions", {}),
        ("GetUsage", {}),
    ]:
        assert "read-only" in modes.proactive_tool_denial(meta, sid, name, data), name
    assert modes.work_run_mail_actions(sid) is None

    # Claiming to be a work run does not make an alert/investigate run one:
    # the provenance must equal what the durable row produces.
    forged = {**meta, "action": watches.ACTION_WORK, "read_only": False, "capabilities": WIDE,
              "scratch_dir": str(workspace / "agent" / "scratch" / watch["id"])}
    assert modes.proactive_tool_denial(forged, sid, "Read", {
        "file_path": forged["scratch_dir"] + "/x"})
    with pytest.raises(ValueError, match="no longer admitted"):
        watches.assert_allowed(forged, sid)


async def test_work_row_provenance_cannot_be_downgraded_or_widened(
    admitted: Any, workspace: Path
) -> None:
    watch, event, meta = make_work(admitted, ["files"])
    sid = event["session_id"]
    watches.assert_allowed(meta, sid)
    # Dropping the work fields (to look like an alert run) or widening the
    # capability list both stop matching the durable row.
    plain = {k: v for k, v in meta.items()
             if k not in ("action", "capabilities", "scratch_dir")} | {"read_only": True}
    wider = {**meta, "capabilities": WIDE}
    moved = {**meta, "scratch_dir": str(workspace)}
    for bad in (plain, wider, moved):
        with pytest.raises(ValueError):
            watches.assert_allowed(bad, sid)
    assert modes.proactive_tool_denial(wider, sid, "GitHubRead", {"path": "user"})
    assert modes.proactive_tool_denial(moved, sid, "Read", {"file_path": str(workspace / "x")})
    # A capability the vocabulary does not have is refused outright.
    watch, event, meta = make_work(admitted, ["files", "shell"])
    assert "Unknown duty capability" in modes.proactive_tool_denial(
        meta, sid, "Read", {"file_path": meta["scratch_dir"] + "/x"})


@dataclass
class _Action:
    id: str
    name: str = "stand-in"
    description: str = "stand-in"
    category: str = "Mail"
    risk: str = "safe"


class _FakeGmail:
    """Every action exists and is safe here, so only the work-run gate can refuse."""

    def __init__(self, ids: list[str]) -> None:
        self.config = {"auto_approve_destructive": True}
        self.ACTIONS = [_Action(id=i) for i in ids]
        self.ran: list[str] = []

    async def get_action_availability(self, context: Any) -> dict[str, Any]:
        return {}

    async def execute_action(self, action_id: str, params: Any, context: Any = None) -> Any:
        self.ran.append(action_id)
        return {"success": True, "done": action_id}


GMAIL_IDS = ["send_email", "reply_email", "forward_email", "create_draft", "search_messages",
             "list_messages", "read_message", "get_profile", "list_labels", "create_label",
             "modify_labels", "mark_read", "archive_message", "trash_message", "untrash_message",
             "delete_message", "brand_new_action"]


@pytest.mark.parametrize(
    "capabilities, allowed",
    [
        (["mail.read"], {"search_messages", "list_messages", "read_message", "get_profile",
                         "list_labels"}),
        (["mail.draft"], {"create_draft"}),
        (["files"], set()),
    ],
)
async def test_gmail_invoke_is_filtered_by_action_for_work_runs(
    admitted: Any, workspace: Path, monkeypatch: MonkeyPatch,
    capabilities: list[str], allowed: set[str]
) -> None:
    from app.core.connectors import base
    from app.mcp import connector_gateway_sdk as gateway
    from app.mcp.inproc import tool

    watch, event, meta = make_work(admitted, capabilities)
    fake = _FakeGmail(GMAIL_IDS)

    async def resolve(session_id: Any, connector_type: Any, allow_global: Any) -> Any:
        return fake, {"bound_chat_id": ""}, None

    monkeypatch.setattr(gateway, "_resolve_gateway", resolve)
    monkeypatch.setattr(base, "validate_action_params", lambda action, params: None)

    def pair(session_id: str, connector_type: str = "gmail") -> Any:
        actions, invoke = gateway._build_pair_for_type(tool, None, session_id, connector_type)
        return actions.handler, invoke.handler

    actions, invoke = pair(event["session_id"])
    for action_id in [*GMAIL_IDS, " send_email ", "SEND_EMAIL"]:
        result = json_payload(await invoke({"action": action_id, "params": {}}))
        assert result["success"] == (action_id in allowed), (action_id, result)
        if not result["success"]:
            assert "Background work runs" in result["error"], result
    assert set(fake.ran) == allowed
    listed = json_payload(await actions({"include_unavailable": True}))
    assert {a["id"] for a in listed["actions"]} == allowed
    assert listed["unavailable"] == []

    # Every other connector's tools are refused for a work run.
    other_actions, other_invoke = pair(event["session_id"], "slack")
    assert not json_payload(await other_invoke({"action": "list_channels"}))["success"]
    assert not json_payload(await other_actions({}))["success"]

    # Any other session keeps today's gateway: the same fake runs send_email.
    fake.ran.clear()
    _, plain_invoke = pair("an-ordinary-session")
    assert json_payload(await plain_invoke({"action": "send_email", "params": {}}))["success"]
    assert fake.ran == ["send_email"]


def json_payload(result: dict[str, Any]) -> dict[str, Any]:
    import json

    return json.loads(result["content"][0]["text"])
