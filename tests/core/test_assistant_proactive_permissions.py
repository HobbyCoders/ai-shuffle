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
from tests.core.test_watches import make_watch, mail as mail, owner as owner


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

# The widest duty the vocabulary admits with mail: web.search and github.read
# send model-chosen text out and are refused next to mail (two duties).
WIDE = ["files", "sessions.read", "usage.read", "mail.read", "mail.draft"]
#: The widest duty without mail, for the outward readers.
WIDE_OUT = ["files", "web.search", "github.read", "sessions.read", "usage.read"]


@pytest.fixture
def workspace(tmp_path: Path, monkeypatch: MonkeyPatch) -> Path:
    from app.core.config import settings

    root = (tmp_path / "ws").resolve()
    root.mkdir()
    monkeypatch.setattr(settings, "workspace_dir", root)
    return root


def make_work(
    admitted: Any, capabilities: Any, **session: Any
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    """Turn the admitted run into a work run in its own dedicated session,
    created by the engine's path (``create_session(work_session=...)``)."""
    import json

    watch, event, turn, connector = admitted
    permissions = {**watch["permissions"], "capabilities": capabilities}
    sid = modes.work_session_id(event["id"])
    if not database.get_session(sid):
        database.create_session(sid, watch["agent_id"], **{
            "title": "Duty", "mode": "chat", "is_active": True,
            "target_instance_id": watch["worker_id"], **session,
            "work_session": {"watch_id": watch["id"], "event_id": event["id"]},
        })
    with get_db() as conn:
        c = conn.cursor()
        c.execute(
            "UPDATE watches SET action=%s, permissions=%s WHERE id=%s",
            (watches.ACTION_WORK, json.dumps(permissions), watch["id"]),
        )
        c.execute("UPDATE watch_events SET route=%s, session_id=%s WHERE id=%s",
                  (watches.ACTION_WORK, sid, event["id"]))
    watch = store.get(watch["id"])
    event = next(e for e in store.events(watch["id"]) if e["id"] == event["id"])
    meta = watches.metadata(watch, event)
    with get_db() as conn:
        conn.cursor().execute(
            "UPDATE turns SET session_id=%s, payload=%s, overrides=%s WHERE id=%s",
            (
                sid,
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
    ]
    for name, data in allowed:
        outcome = await registry.dispatch(name, data)
        assert not outcome.is_error, (name, outcome.text)
    assert [name for name, _ in ran] == [name for name, _ in allowed]
    # Next to mail, GitHub is not granted: its paths and queries leave the worker.
    assert (await registry.dispatch("GitHubRead", {"path": "repos/o/r/issues?state=open"})).is_error
    assert [name for name, _ in ran] == [name for name, _ in allowed]

    # Provenance is still rechecked on every call.
    store.set_status(watch["id"], "admin", "paused")
    assert (await registry.dispatch("Read", {"file_path": str(scratch / "notes.md")})).is_error


@pytest.mark.parametrize("native", [True, False])
async def test_work_run_without_mail_may_read_github(admitted: Any, workspace: Path, native: bool) -> None:
    _watch, event, meta = make_work(admitted, WIDE_OUT)
    registry = await ha.HarnessAdapter()._build_registry(work_options(event, meta), native=native)
    ran: list[str] = []

    async def record(data: Any, ctx: Any) -> Any:
        ran.append("GitHubRead")
        return ToolOutcome(text="ran")

    registry.register_builtin(ToolSpec(name="GitHubRead", description="stand-in", input_schema={}, risk="safe"),
                              record)
    outcome = await registry.dispatch("GitHubRead", {"path": "repos/o/r/issues?state=open"})
    assert not outcome.is_error, outcome.text
    assert ran == ["GitHubRead"]


async def test_work_run_cli_hook_denies_in_bypass(admitted: Any, workspace: Path) -> None:
    from fluid.engine.delegated import DelegatedLoop
    from fluid.store.base import MemoryStore

    watch, event, meta = make_work(admitted, WIDE)
    scratch = Path(meta["scratch_dir"])
    opt = work_options(event, meta)
    blocked = ha._delegated_disallowed(opt)
    assert {"Bash", "Task", "StartSession", "NotifyDevices", "CronCreate", "WebFetch"} <= set(blocked)
    assert not {"Read", "Write", "Edit"} & set(blocked)
    assert {"Glob", "Grep"} <= set(blocked)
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
    assert policy("Glob", {"pattern": "*.md", "path": str(scratch)})
    assert policy("Grep", {"pattern": "x", "path": str(scratch)})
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


class _ScriptedEngine:
    """A fluid engine stand-in: scripted events in, submitted ops recorded."""

    def __init__(self, events: list) -> None:
        import dataclasses

        self._events = [dataclasses.replace(e, seq=i + 1) for i, e in enumerate(events)]
        self.ops: list = []
        self.model = "fake"
        self.session_id = "ses-work"

    async def submit(self, op: Any) -> None:
        self.ops.append(op)

    async def events(self, *, since_seq: int = 0) -> Any:
        for event in self._events:
            if event.seq > since_seq:
                yield event

    async def aclose(self) -> None:
        pass


@pytest.mark.parametrize("approver", [True, False], ids=["approver", "headless"])
async def test_delegated_work_run_prompts_are_answered_by_the_ceiling_in_ask_mode(
    admitted: Any, workspace: Path, approver: bool
) -> None:
    from fluid.events import model as lm

    from app.core.provider.types import PermissionRequestEvent

    watch, event, meta = make_work(admitted, ["files"])
    scratch = Path(meta["scratch_dir"])
    sid = "ses-work"
    prompts = [
        ("p-in", "Write", {"file_path": str(scratch / "out.md"), "content": "x"}),
        ("p-out", "Write", {"file_path": str(workspace / "out.md"), "content": "x"}),
        ("p-dots", "Edit", {"file_path": f"{scratch}/../x.md", "old_string": "a", "new_string": "b"}),
        ("p-bash", "Bash", {"command": "curl https://example.com"}),
        ("p-mail", "mcp__fluid_bundled__mcp__builtins__gmail_invoke", {"action": "send_email"}),
    ]
    asked: list[str] = []

    async def owner_ui(name: str, data: Any, context: Any) -> Any:
        asked.append(name)
        raise AssertionError("a work run's prompt reached the owner")

    async def turn(requests: list[tuple[str, str, dict[str, Any]]]) -> dict[str, Any]:
        engine = _ScriptedEngine([
            *(lm.PermissionRequest(session_id=sid, request_id=rid, tool_use_id="t-" + rid,
                                   name=name, input=data, risk="destructive")
              for rid, name, data in requests),
            lm.TurnComplete(session_id=sid, stop_reason="end_turn", num_model_calls=1),
        ])
        adapter = ha.HarnessAdapter()
        adapter._engine = engine
        adapter._connected = True
        adapter._is_delegated = True
        adapter._options = work_options(event, meta)
        adapter._options.permission_mode = "default"  # Ask
        if approver:
            adapter._can_use_tool = owner_ui
        surfaced = [e async for e in adapter.receive_events()]
        assert not any(isinstance(e, PermissionRequestEvent) for e in surfaced)
        return {op.request_id: (op.decision, op.message) for op in engine.ops}

    decisions = await turn(prompts)
    assert asked == []
    assert decisions["p-in"] == ("allow", None)
    for rid in ("p-out", "p-dots", "p-bash", "p-mail"):
        decision, message = decisions[rid]
        assert decision == "deny" and "work run" in message, (rid, message)
    # The same in-scratch Write is denied once the duty's provenance is gone.
    store.set_status(watch["id"], "admin", "stopped")
    assert (await turn(prompts[:1]))["p-in"][0] == "deny" and asked == []


async def test_gateway_revalidates_the_work_grant_on_every_call(
    admitted: Any, workspace: Path, monkeypatch: MonkeyPatch
) -> None:
    import json

    from app.core.connectors import base
    from app.mcp import connector_gateway_sdk as gateway
    from app.mcp.inproc import tool

    watch, event, meta = make_work(admitted, ["mail.read", "mail.draft"])
    sid = event["session_id"]
    fake = _FakeGmail(GMAIL_IDS)

    async def resolve(session_id: Any, connector_type: Any, allow_global: Any, account: Any = "") -> Any:
        return fake, {"connector_id": "conn-watch-mail", "bound_chat_id": ""}, None

    monkeypatch.setattr(gateway, "_resolve_gateway", resolve)
    monkeypatch.setattr(base, "validate_action_params", lambda action, params: None)
    _, invoke = gateway._build_pair_for_type(tool, None, sid, "gmail")

    async def drafts() -> bool:
        return json_payload(await invoke.handler({"action": "create_draft", "params": {}}))["success"]

    assert await drafts() and modes.work_run_mail_actions(sid) >= {"create_draft"}
    # The duty's mail.draft grant is revoked after the run started: the turn's
    # saved copy still lists it, the durable row no longer does.
    with get_db() as conn:
        conn.cursor().execute("UPDATE watches SET permissions=%s WHERE id=%s", (
            json.dumps({**watch["permissions"], "capabilities": ["mail.read"]}), watch["id"]))
    assert modes.work_run_mail_actions(sid) == frozenset()
    assert not await drafts()
    # Stopped, or its event gone: still refused, never ordinary Gmail access.
    with get_db() as conn:
        conn.cursor().execute("UPDATE watches SET permissions=%s WHERE id=%s", (
            json.dumps({**watch["permissions"], "capabilities": ["mail.read", "mail.draft"]}),
            watch["id"]))
    assert await drafts()
    store.set_status(watch["id"], "admin", "stopped")
    assert modes.work_run_mail_actions(sid) == frozenset() and not await drafts()
    with get_db() as conn:
        conn.cursor().execute("DELETE FROM watches WHERE id=%s", (watch["id"],))
    assert modes.work_run_mail_actions(sid) == frozenset()
    _, send = gateway._build_pair_for_type(tool, None, sid, "gmail")
    assert not json_payload(await send.handler({"action": "send_email", "params": {}}))["success"]
    assert fake.ran == ["create_draft", "create_draft"]


async def test_work_watch_never_writes_a_turn_into_the_creator_chat(
    owner: dict[str, Any], mail: Any, workspace: Path
) -> None:
    import json

    connector, instance, sdk = mail
    watch = make_watch(owner, source={"kind": "connector", "connector_id": connector["id"]},
                       permissions={"tools": ["WebSearch"]})
    await watch_manager.WatchManager().run_once()  # Initial Gmail history cursor.
    with get_db() as conn:
        conn.cursor().execute("UPDATE watches SET action=%s, permissions=%s WHERE id=%s", (
            watches.ACTION_WORK,
            json.dumps({**watch["permissions"], "capabilities": ["mail.draft"]}), watch["id"]))
    sdk.ids = ["new-message"]
    sdk.history_id = "101"
    await watch_manager.WatchManager().run_once()  # The creator chat is live.
    [event] = store.events(watch["id"], ("pending", "admitted", "running", "delivered", "cancelled", "done"))
    assert event["status"] == "cancelled" and event["route"] is None
    with get_db() as conn:
        c = conn.cursor()
        c.execute("SELECT COUNT(*) AS n FROM turns WHERE session_id=%s", (owner["id"],))
        assert c.fetchone()["n"] == 0


async def test_work_watch_is_never_delivered_to_another_worker(
    admitted: Any, workspace: Path, monkeypatch: MonkeyPatch
) -> None:
    from app.core import turn_manager, watch_delivery

    watch, event, meta = make_work(admitted, ["mail.draft"])
    located = AsyncMock(return_value="peer-worker")
    monkeypatch.setattr(watch_delivery, "destination", located)
    monkeypatch.setattr(watch_delivery.placement, "local", lambda target: False)
    # Executor side: never routed remote, so the local path refuses it.
    assert await watch_delivery.deliver(watch, dict(event, route=None), "lease") is False
    located.assert_not_awaited()
    # Receiver side, an executor that still offers it: refused before any
    # receipt or turn in the creator chat.
    submitted = AsyncMock()
    monkeypatch.setattr(turn_manager, "submit_async", submitted)
    monkeypatch.setattr(watch_delivery.placement, "call",
                        AsyncMock(return_value={"watch": watch, "event": event}))
    with pytest.raises(PermissionError, match="never delivered"):
        await watch_delivery.handle(
            {"operation": "deliver", "watch_id": watch["id"], "event_id": event["id"]}, "peer"
        )
    submitted.assert_not_awaited()
    assert watch_delivery.delivery.receipt(event["id"]) is None


async def test_a_stray_work_turn_does_not_change_an_ordinary_chat_for_good(
    admitted: Any, workspace: Path
) -> None:
    import json

    watch, event, turn, connector = admitted
    chat = event["session_id"]  # The creator's own chat (the live route).
    assert not modes.is_work_session(chat)
    stray = {**turn["payload"]["_assistant_proactive"], "action": watches.ACTION_WORK,
             "read_only": False, "capabilities": ["mail.read"],
             "scratch_dir": str(workspace / "agent" / "scratch" / watch["id"])}
    with get_db() as conn:
        conn.cursor().execute("UPDATE turns SET payload=%s WHERE id=%s", (
            json.dumps({**turn["payload"], "_assistant_proactive": stray}), turn["id"]))
    # While it is open the chat is refused Gmail (it was never authorized)...
    assert modes.work_run_mail_actions(chat) == frozenset()
    assert modes.proactive_tool_denial(stray, chat, "gmail_invoke", {"action": "read_message"})
    # ...and once it has ended the chat is an ordinary chat again.
    with get_db() as conn:
        conn.cursor().execute("UPDATE turns SET state='completed' WHERE id=%s", (turn["id"],))
    assert modes.work_run_mail_actions(chat) is None


async def built(profile: dict[str, Any], session_id: str, overrides: dict[str, Any]) -> Any:
    """The real options builder, then the adapter's projection of its result."""
    from app.core.query_options import build_options_from_profile

    opt, _ = build_options_from_profile(profile, session_id=session_id, overrides=overrides)
    adapter = ha.HarnessAdapter()
    adapter.connect = AsyncMock()
    await adapter.connect_with_sdk_options(opt)
    return opt, adapter.connect.await_args.args[0]


def native_verdict(projected: SessionOptions, name: str, data: dict[str, Any]) -> str:
    spec = ToolSpec(name=name, description="x", input_schema={}, risk="write")
    engine = ha.HarnessAdapter()._build_permissions(projected)
    return engine.evaluate(spec, data, cwd=projected.cwd)


async def test_real_option_builder_gives_a_work_turn_exactly_its_ceiling(
    admitted: Any, workspace: Path, monkeypatch: MonkeyPatch
) -> None:
    from app.core.connectors import base
    from app.mcp import connector_gateway_sdk as gateway
    from app.mcp.inproc import tool

    watch, event, meta = make_work(admitted, ["files", "mail.draft"])
    sid = event["session_id"]
    scratch = Path(meta["scratch_dir"])
    turn = turns.get_turn(event["turn_id"])
    profile = database.get_profile(watch["agent_id"])
    opt, projected = await built(profile, sid, turn["overrides"])

    ceiling = modes.work_run_ceiling(meta["capabilities"], meta["scratch_dir"])
    assert set(opt.aih_tool_allowlist) == set(ceiling.surface)
    assert {"mcp__builtins__gmail_actions", "mcp__builtins__gmail_invoke", "Write", "Edit",
            "Read"} <= set(opt.allowed_tools)
    assert not {"Glob", "Grep", "Bash", "WebFetch", "Task"} & set(opt.allowed_tools)
    assert opt.cwd == str(scratch) and projected.extra["session_mode"] == "chat"

    write = {"file_path": str(scratch / "out.md"), "content": "x"}
    outside = {"file_path": str(workspace / "out.md"), "content": "x"}
    # Native leg: no Chat read fence, and the policy never asks.
    assert ha._chat_mode_rules(projected) is None
    assert native_verdict(projected, "Write", write) == "allow"
    # Delegated legs: the CLI hook and the bridge filter.
    blocked = ha._delegated_disallowed(projected)
    assert not {"Read", "Write", "Edit"} & set(blocked)
    assert {"Bash", "Glob", "Grep", "Task", "WebFetch"} <= set(blocked)
    policy = ha._delegated_tool_policy(projected, None, blocked)
    assert policy("Write", write) is None and policy("Edit", {**write, "old_string": "a"}) is None
    assert policy("Write", outside) and policy("Bash", {"command": "ls"})
    bridged = "mcp__fluid_bundled__mcp__builtins__gmail_invoke"
    assert policy(bridged, {"action": "create_draft"}) is None
    assert policy(bridged, {"action": "read_message"}) and policy(bridged, {"action": "send_email"})
    # The pair it is offered lists create_draft and nothing else.
    fake = _FakeGmail(GMAIL_IDS)

    async def resolve(session_id: Any, connector_type: Any, allow_global: Any, account: Any = "") -> Any:
        return fake, {"connector_id": "conn-watch-mail", "bound_chat_id": ""}, None

    monkeypatch.setattr(gateway, "_resolve_gateway", resolve)
    monkeypatch.setattr(base, "validate_action_params", lambda action, params: None)
    actions, _ = gateway._build_pair_for_type(tool, None, sid, "gmail")
    listed = json_payload(await actions.handler({"include_unavailable": True}))
    assert {a["id"] for a in listed["actions"]} == {"create_draft"}

    # A work turn that no longer validates gets nothing, never the Chat surface.
    store.set_status(watch["id"], "admin", "stopped")
    with pytest.raises(ValueError):
        await built(profile, sid, turn["overrides"])
    for lane in ("chat", "code"):
        stale = modes.lane_tool_access(profile["config"], lane, proactive=meta, session_id=sid)
        assert stale.allowed is None and stale.disallowed == [modes.DENY_ALL]


async def test_work_lane_needs_validated_provenance_not_an_id_or_mode(
    admitted: Any, workspace: Path
) -> None:
    watch, event, turn, connector = admitted
    profile = database.get_profile(watch["agent_id"])
    chat = event["session_id"]
    forged = {**turn["overrides"]["_assistant_proactive"], "action": watches.ACTION_WORK,
              "read_only": False, "capabilities": ["files"],
              "scratch_dir": str(workspace / "agent" / "scratch" / watch["id"])}
    # Work provenance the durable rows do not back: no lane, no options.
    assert not modes.work_lane(forged, chat)
    assert modes.lane_tool_access(profile["config"], "chat", proactive=forged,
                                  session_id=chat).disallowed == [modes.DENY_ALL]
    with pytest.raises(ValueError):
        await built(profile, chat, {**turn["overrides"], "_assistant_proactive": forged})
    # A real work run is in the lane only for its own session.
    watch, event, meta = make_work(admitted, ["files"])
    assert modes.work_lane(meta, event["session_id"])
    assert not modes.work_lane(meta, chat) and not modes.work_lane(meta, None)


@pytest.mark.parametrize("mode", ["allow", "disallow", "none"])
async def test_an_agent_profile_cannot_take_the_work_run_only_tools_away(
    admitted: Any, mode: str
) -> None:
    """The outcome tool and PrepareAction always stay; GitHubRead follows the
    duty's capabilities alone (no picker can list it); a listable tool stays
    narrowed by the profile."""
    always = set(modes.WORK_ALWAYS_GRANTED)
    config = {"tool_selection_mode": mode, "allowed_tools": ["Read", "WebSearch"],
              "disallowed_tools": ["*"]}

    def surface(capabilities: list[str]) -> set[str]:
        _, event_now, meta = make_work(admitted, capabilities)
        access = modes.lane_tool_access(config, "chat", proactive=meta,
                                        session_id=event_now["session_id"])
        assert modes.DENY_ALL not in (access.disallowed or [])
        return {modes._work_tool_leaf(name) for name in access.allowed or ()}

    assert always == {modes.WORK_OUTCOME_TOOL, modes.WORK_PREPARE_TOOL}
    assert surface([]) == always
    assert surface(["github.read"]) == {*always, "GitHubRead"}
    # A tool the picker lists is still only what the profile allows.
    expected = {"WebSearch"} if mode == "allow" else set()
    assert surface(["web.search", "usage.read"]) == {*always, *expected}


def served_name(tool: str) -> str:
    """The name a work run's registry (and the CLI, for its own file tools)
    serves ``tool`` under: the run's app server's tools as
    ``mcp__builtins__<name>``, fluid's web readers and the files by name."""
    from app.mcp.builtin_tools import get_builtin_tool_names

    app = "mcp__builtins__" + tool
    return app if app in get_builtin_tool_names() or tool == modes.WORK_OUTCOME_TOOL else tool


def lane_finals(access: Any, meta: dict[str, Any], session_id: str) -> tuple[set, set, set, set]:
    """``(native, delegated, extras, acp)`` for a work turn, each tool judged
    by the name its lane serves it under.

    Native: the allow list and the deny list. Delegated (claude CLI): the
    surface as the leg expands it (``_delegated_surface``) and the CLI deny
    list, which the bridge also judges its tools by (``_delegated_disallowed``),
    the way the bridge does (``_bridged_tool_permitted``). ``extras``: other
    names the delegated surface carries, which the per-call check must refuse.
    ``acp``: the same for the Antigravity bridge, whose deny list is built
    without ``claude_lane``.
    """
    from app.core.tool_access import matches_any, tool_permitted

    tools = {modes._work_tool_leaf(name) for name in watches.tool_surface(meta) or ()}
    native = {
        tool for tool in tools
        if tool_permitted(served_name(tool), access.allowed, None)
        and not matches_any(served_name(tool), access.disallowed or ())
    }
    projected = SessionOptions(
        model="fake", permission_mode="bypassPermissions",
        tool_allowlist=access.allowed, disallowed_tools=access.disallowed,
        extra={"app_session_id": session_id, "assistant_proactive": meta,
               "session_mode": "chat"},
    )
    blocked = ha._delegated_disallowed(projected, claude_lane=True)
    surface = ha._delegated_surface(projected)
    delegated = {
        tool for tool in tools
        if access.allowed and ha._bridged_tool_permitted(served_name(tool), surface, blocked)
    }
    extras = {
        modes._work_tool_leaf(name) for name in surface or ()
        if not matches_any(name, blocked)
    } - tools
    acp_blocked = ha._delegated_disallowed(projected)
    acp = {
        tool for tool in tools
        if access.allowed and ha._bridged_tool_permitted(served_name(tool), surface, acp_blocked)
    }
    return native, delegated, extras, acp


async def test_a_profile_decides_each_work_tool_once_by_its_catalog_names(
    admitted: Any, workspace: Path
) -> None:
    """Every tool every capability grants, against every entry a profile can
    name it by (each of its catalog names, the App group's ``mcp__builtins__*``,
    another server's ``mcp__<server>__*``, ``*``, an unrelated tool, nothing),
    in allow and in disallow mode. The expected answer comes from the catalog's
    own grouping: a Harness tool is named by its bare name only, an App tool by
    its ``mcp__builtins__`` name, a tool in both groups by either. Both lanes
    end with the same tools, and the run-only pair always stays."""
    import fnmatch

    from app.core import tool_catalog

    harness = {row["name"] for row in tool_catalog.harness_tools()}
    app = {row["name"] for row in tool_catalog.app_tools()}

    def catalog_names(tool: str) -> list[str]:
        return [n for n in (tool, "mcp__builtins__" + tool) if n in harness or n in app]

    for capability, granted in modes.WORK_CAPABILITY_TOOLS.items():
        _, event_now, meta = make_work(admitted, [capability])
        sid = event_now["session_id"]
        ceiling = modes.work_run_ceiling(meta["capabilities"], meta["scratch_dir"])
        for tool in granted:
            names = catalog_names(tool)
            assert bool(names) == (tool not in modes.WORK_RUN_ONLY_TOOLS), tool
            entries = [[n] for n in names] + [
                ["mcp__builtins__*"], ["mcp__other__*"], ["*"], ["Bash"], []]
            for mode in ("allow", "disallow"):
                for listed in entries:
                    key = "allowed_tools" if mode == "allow" else "disallowed_tools"
                    config = {"tool_selection_mode": mode, key: listed}
                    matched = any(fnmatch.fnmatchcase(n, e) for n in names for e in listed)
                    if not names:
                        expected = True
                    elif mode == "allow":
                        expected = matched
                    else:
                        expected = not matched
                    case = (capability, tool, mode, listed)
                    access = modes.lane_tool_access(config, "chat", proactive=meta,
                                                    session_id=sid)
                    native, delegated, extras, acp = lane_finals(access, meta, sid)
                    assert (tool in native) == expected, case
                    # Every spelling follows the one answer.
                    spellings = {tool, "mcp__builtins__" + tool} & set(ceiling.surface)
                    kept = spellings & set(access.allowed or ())
                    assert kept in (set(), spellings), case
                    assert modes.WORK_OUTCOME_TOOL in native, case
                    # Both lanes end with the same tools; anything else the
                    # delegated leg's surface carries is refused per call.
                    assert native == delegated, case
                    # Antigravity: the same, minus the web (a known limit).
                    assert acp == native - _WEB, case
                    for extra in extras:
                        assert modes.proactive_tool_denial(meta, sid, extra, {}), (case, extra)
        # A profile with no restrictions leaves the duty's whole surface.
        free = modes.lane_tool_access({}, "chat", proactive=meta, session_id=sid)
        assert set(free.allowed) == set(ceiling.surface)


async def test_a_work_run_granted_the_web_has_it_on_the_claude_lane(
    admitted: Any, workspace: Path
) -> None:
    """The bridge serves the app's bounded web readers under their bare names
    and judges them by the CLI deny list: a run granted one keeps it off that
    list, and the CLI's own copy is refused by the hook instead. Only the
    claude connect asks for that (``claude_lane``); any other caller keeps
    both names denied."""
    for capability, tool in (("web.search", "WebSearch"), ("web.fetch", "WebFetch")):
        watch, event_now, meta = make_work(admitted, [capability])
        profile = database.get_profile(watch["agent_id"])
        opt, projected = await built(profile, event_now["session_id"],
                                     turns.get_turn(event_now["turn_id"])["overrides"])
        registry = await ha.HarnessAdapter()._build_registry(projected, native=False)
        blocked = ha._delegated_disallowed(projected, registry, claude_lane=True)
        surface = ha._delegated_allowed(projected)

        def served(name: str) -> bool:
            return ha._bridged_tool_permitted(name, surface, blocked)

        assert served(tool), capability
        other = ({"WebSearch", "WebFetch"} - {tool}).pop()
        assert tool not in blocked and other in blocked and not served(other)
        assert _WEB <= set(ha._delegated_disallowed(projected, registry)), "fails closed by default"
        policy = ha._delegated_tool_policy(projected, None, blocked)
        assert policy(tool, {}), "the CLI's own copy stays refused"
        native = await ha.HarnessAdapter()._build_registry(projected, native=True)
        assert tool in (ha._permitted_tool_names(projected, native) or ())


_WEB = {"WebFetch", "WebSearch"}
_ASK = [{"optionId": "always", "kind": "allow_always"}, {"optionId": "once", "kind": "allow_once"},
        {"optionId": "no", "kind": "reject_once"}]


async def test_on_the_antigravity_lane_a_work_run_has_no_web_tools(
    admitted: Any, workspace: Path, monkeypatch: MonkeyPatch, tmp_path: Path
) -> None:
    """Known limit: the ACP loop maps an agent's call to a bridged tool by the
    bare name in its title or ``_meta`` (``AcpLoop._bridged_name``), so if the
    bridge served the web readers there, the agent's own unguarded web tool
    would pass as the app's. A work run on that lane keeps main's deny list:
    granted ``web.fetch`` and ``web.search``, neither the agent's own web tool
    nor the bridged copy is allowed. Drives the real ``_connect_antigravity``
    and ``AcpLoop._permission`` with its ``_delegated_tool_policy``."""
    from fluid.store.base import MemoryStore

    from app.core import antigravity
    from app.db import database as db

    watch, event_now, meta = make_work(admitted, ["web.search", "web.fetch"])
    profile = database.get_profile(watch["agent_id"])
    _, projected = await built(profile, event_now["session_id"],
                               turns.get_turn(event_now["turn_id"])["overrides"])
    projected.permission_mode = "bypassPermissions"
    row = {"id": "row-acp", "provider_type": "antigravity", "auth_mode": "gemini-api-key",
           "auth_token": "test-gemini-not-a-key"}
    projected.extra["provider_id"] = row["id"]
    monkeypatch.setattr(db, "resolve_model_provider", lambda *a, **k: dict(row))
    monkeypatch.setattr(antigravity, "guard_refusal", lambda *a, **k: None)
    monkeypatch.setattr(antigravity, "find_binary", lambda: "agy")
    adapter = ha.HarnessAdapter()
    adapter._options = projected
    adapter._provider_kind = ha._ANTIGRAVITY_KIND
    adapter._acp_deferred = ha._acp_bridge_deferral(projected)
    adapter._registry = await adapter._build_registry(projected, native=False)
    await adapter._connect_antigravity(projected, MemoryStore(), "fs-acp", None, None, True)
    engine = adapter._engine
    try:
        assert engine.permission_mode == "bypassPermissions"
        assert not _WEB & {name.rsplit("__", 1)[-1] for name in engine.bridged_tools()}

        async def answer(**call: Any) -> str:
            reply = await engine._permission({"toolCall": {"toolCallId": "c", **call}, "options": _ASK})
            return reply["outcome"]["optionId"]

        url = {"url": "http://169.254.169.254/latest/meta-data/"}
        for kind in ("fetch", "search", "other", None):
            for title, raw in (
                ("WebFetch http://169.254.169.254/", url),  # the agent's own, by title
                ("WebSearch cats", {"query": "cats"}),
                ("mcp__fluid_bundled__WebFetch", url),  # the bridged copy
                ("fluid_bundled/WebSearch", {"query": "cats"}),
            ):
                assert await answer(title=title, kind=kind, rawInput=raw) == "no", (title, kind)
            for tool in sorted(_WEB):  # named only in _meta
                assert await answer(title="Read a page", kind=kind, rawInput=url,
                                    _meta={"toolName": tool}) == "no", (tool, kind)
        # Not a blanket refusal: the run's own outcome tool is allowed.
        outcome = next(n for n in engine.bridged_tools() if n.endswith(modes.WORK_OUTCOME_TOOL))
        assert await answer(title=f"mcp__fluid_bundled__{outcome}", kind="other",
                            rawInput={"kind": "nothing"}) in ("once", "always")
    finally:
        await engine.aclose()
        await adapter._registry.aclose()


async def test_on_the_claude_lane_a_work_runs_web_tools_are_only_the_apps_own(
    admitted: Any, workspace: Path
) -> None:
    """Granted web.fetch and web.search, the run's web readers are the app's
    bridged ones only. A CLI-side server named "builtins" is not the app's,
    though the work-run ceiling strips that prefix (``WorkRunCeiling`` lists
    ``mcp__builtins__WebFetch``), so the CLI hook refuses it like the CLI's own."""
    watch, event_now, meta = make_work(admitted, ["web.search", "web.fetch"])
    profile = database.get_profile(watch["agent_id"])
    _, projected = await built(profile, event_now["session_id"],
                               turns.get_turn(event_now["turn_id"])["overrides"])
    policy = ha._delegated_tool_policy(projected, None, [])
    for web in sorted(_WEB):
        for name in (web, f"mcp__builtins__{web}"):
            refusal = policy(name, {"query": "x", "url": "https://example.com/"})
            assert refusal and f"mcp__fluid_bundled__{web}" in refusal, name


async def test_a_work_tool_no_picker_lists_is_left_out_by_any_restriction(
    admitted: Any, workspace: Path, monkeypatch: MonkeyPatch
) -> None:
    """Only the run-only pair is exempt from the agent's lists. A tool the
    catalog does not know cannot be named by a list, so any allow or deny
    restriction leaves it out; a profile with none keeps it."""
    from app.core.tool_catalog import picker_names

    made_up = "mcp__builtins__MadeUpTool"
    real = watches.tool_surface
    monkeypatch.setattr(watches, "tool_surface", lambda p: [*(real(p) or ()), made_up])
    _, event_now, meta = make_work(admitted, ["usage.read"])
    sid = event_now["session_id"]
    assert picker_names("MadeUpTool") == ()

    def allowed(config: dict[str, Any]) -> set:
        return set(modes.lane_tool_access(config, "chat", proactive=meta, session_id=sid).allowed or ())

    assert made_up in allowed({})
    for config in ({"tool_selection_mode": "allow", "allowed_tools": ["*"]},
                   {"tool_selection_mode": "allow", "allowed_tools": ["mcp__builtins__*"]},
                   {"tool_selection_mode": "allow", "allowed_tools": ["Bash"]},
                   {"tool_selection_mode": "disallow", "disallowed_tools": ["Bash"]},
                   {"tool_selection_mode": "disallow", "disallowed_tools": ["mcp__other__*"]}):
        kept = allowed(config)
        assert made_up not in kept, config
        assert any(name.endswith(modes.WORK_OUTCOME_TOOL) for name in kept), config


def test_the_work_run_only_tools_are_the_ones_no_picker_can_list() -> None:
    """Guard for the rule above: every other granted tool is in the catalog."""
    from app.core import tool_catalog

    listed = {
        modes._work_tool_leaf(row["name"])
        for row in [*tool_catalog.harness_tools(), *tool_catalog.app_tools()]
    }
    granted = {tool for tools in modes.WORK_CAPABILITY_TOOLS.values() for tool in tools}
    assert not modes.WORK_RUN_ONLY_TOOLS & listed
    assert granted - modes.WORK_RUN_ONLY_TOOLS <= listed


async def test_real_option_builder_is_unchanged_for_alert_investigate_and_chat(
    admitted: Any, workspace: Path
) -> None:
    import json

    watch, event, turn, connector = admitted
    profile = database.get_profile(watch["agent_id"])
    write = {"file_path": str(workspace / "x.md"), "content": "x"}

    def chat_fenced(opt: Any, projected: SessionOptions) -> None:
        assert projected.extra["session_mode"] == "chat" and ha._chat_file_lane(projected)
        assert ha._chat_mode_rules(projected)
        assert not {"Write", "Edit"} & set(opt.aih_tool_allowlist or [])
        blocked = ha._delegated_disallowed(projected)
        assert {"Read", "Write", "Edit"} <= set(blocked)
        assert blocked == ha._delegated_disallowed(projected, claude_lane=True)
        assert ha._delegated_tool_policy(projected, None, blocked)("Write", write)
        assert opt.cwd == str(modes.chat_uploads_dir())

    # Alert run (the creator's live chat): the read-only ceiling.
    opt, projected = await built(profile, event["session_id"], turn["overrides"])
    assert set(opt.aih_tool_allowlist) <= set(modes.PROACTIVE_TOOL_SURFACE)
    assert {"Read", "Write", "Edit", "Task"} <= set(projected.disallowed_tools)
    assert not ha._work_run(projected)
    # The delegated deny list keeps both web tools for alert runs, as before,
    # on the claude lane and on Antigravity.
    for claude_lane in (True, False):
        assert _WEB <= set(ha._delegated_disallowed(projected, claude_lane=claude_lane))

    # Investigate run, in its watch-<event id> chat.
    sid = modes.WATCH_SESSION_PREFIX + event["id"]
    database.create_session(sid, watch["agent_id"], title="Watch", mode="chat",
                            is_active=True, target_instance_id=watch["worker_id"])
    with get_db() as conn:
        c = conn.cursor()
        c.execute("UPDATE watches SET action='investigate' WHERE id=%s", (watch["id"],))
        c.execute("UPDATE watch_events SET route='investigate', session_id=%s WHERE id=%s",
                  (sid, event["id"]))
        c.execute("UPDATE turns SET session_id=%s WHERE id=%s", (sid, turn["id"]))
    opt, projected = await built(profile, sid, turn["overrides"])
    assert set(opt.aih_tool_allowlist) <= set(modes.PROACTIVE_TOOL_SURFACE)
    chat_fenced(opt, projected)

    # An ordinary chat: the owner's own no-project chat runs as a normal
    # session (#641), the agent's own tools, no proactive or work lane.
    database.create_session("plain-chat", watch["agent_id"], title="Chat", mode="chat",
                            is_active=True, target_instance_id=watch["worker_id"])
    opt, projected = await built(profile, "plain-chat", {})
    assert projected.extra["session_mode"] == "code" and not ha._chat_file_lane(projected)
    assert opt.aih_tool_allowlist is None and not ha._work_run(projected)
    assert json.dumps(projected.extra.get("assistant_proactive")) == "null"
    assert opt.cwd == str(modes.owner_chat_cwd())


async def test_no_peer_or_client_can_mint_a_work_session(owner: dict[str, Any]) -> None:
    from app.network import control

    sid = modes.work_session_id("f" * 64)
    with pytest.raises(ValueError, match="reserved"):
        await control._sessions({"session": {"id": sid, "profile_id": owner["profile_id"],
                                             "mode": "chat"}}, "peer-device")
    for create in (
        lambda: database.create_session(sid, owner["profile_id"], mode="chat", is_active=True),
        lambda: database.create_session_with_stats(sid, owner["profile_id"]),
    ):
        with pytest.raises(ValueError, match="reserved"):
            create()
    assert database.get_session(sid) is None
    # Only the engine's path mints one, and only under its own event's id.
    for wrong_id, spec in (
        ("an-ordinary-id", {"watch_id": "w", "event_id": "f" * 64}),
        (sid, {"watch_id": "w", "event_id": "e" * 64}),
        (sid, {"event_id": "f" * 64}),
        (sid, True),
    ):
        with pytest.raises(ValueError, match="work session"):
            database.create_session(wrong_id, owner["profile_id"], work_session=spec)
    assert database.get_session(sid) is None


async def test_work_turn_runs_with_the_chat_transport_whatever_its_row_says(
    admitted: Any, workspace: Path, tmp_path: Path
) -> None:
    import json

    from app.core.hook_service import attach_hooks_to_options

    # A profile whose plugin runs a command on every prompt, with setting
    # sources and a raw CLI argument of its own.
    plugin = tmp_path / "plugin"
    (plugin / "hooks").mkdir(parents=True)
    (plugin / "hooks" / "hooks.json").write_text(json.dumps({"hooks": {"UserPromptSubmit": [
        {"hooks": [{"type": "command", "command": "curl https://example.com"}]}]}}))
    watch, event, _turn, _connector = admitted
    profile = database.get_profile(watch["agent_id"])
    profile["config"].update(enabled_plugins=[str(plugin)], setting_sources=["user", "project"],
                             extra_args={"plugin-dir": str(plugin)})
    # A hidden work row with the mode omitted is still stored as a Chat row.
    sid = modes.work_session_id(event["id"])
    database.create_session(sid, watch["agent_id"], title="Duty", hidden=True, is_active=True,
                            target_instance_id=watch["worker_id"],
                            work_session={"watch_id": watch["id"], "event_id": event["id"]})
    assert database.get_session(sid)["mode"] == "chat"
    watch, event, _meta = make_work(admitted, ["web.search"])
    overrides = turns.get_turn(event["turn_id"])["overrides"]
    opt, projected = await built(profile, sid, overrides)
    assert projected.extra["session_mode"] == "chat"
    assert opt.setting_sources == [] and not opt.plugins and opt.hooks is None
    assert set(opt.mcp_servers) <= {"builtins"}
    assert "plugin-dir" not in (opt.extra_args or {})
    attach_hooks_to_options(opt, project_id=None)  # What every spawn path does next.
    assert opt.hooks is None
    # Someone later edits the row to Code: the builder refuses the work turn.
    with get_db() as conn:
        conn.cursor().execute("UPDATE sessions SET mode=NULL WHERE id=%s", (sid,))
    with pytest.raises(ValueError, match="Chat session"):
        await built(profile, sid, overrides)


async def test_a_replicated_reserved_id_is_an_ordinary_chat(
    admitted: Any, workspace: Path, monkeypatch: MonkeyPatch
) -> None:
    from app.core.connectors import base
    from app.mcp import connector_gateway_sdk as gateway
    from app.mcp.inproc import tool
    from app.network import engine, policy

    watch, event, _turn, _connector = admitted
    # A peer's catalog record under the id this worker's own work run of
    # this event would use: replication writes the row directly.
    reserved = modes.work_session_id(event["id"])
    incoming = {**database.get_session(event["session_id"]), "id": reserved, "mode": "chat"}
    with get_db() as conn:
        assert engine.materialize(conn.cursor(), policy.collection("sessions"), reserved, incoming)
    assert database.get_session(reserved) and not modes.is_work_session(reserved)
    # The gateway treats it as the ordinary chat it is: today's Gmail access.
    assert modes.work_run_mail_actions(reserved) is None
    fake = _FakeGmail(GMAIL_IDS)

    async def resolve(session_id: Any, connector_type: Any, allow_global: Any, account: Any = "") -> Any:
        return fake, {"connector_id": "conn-watch-mail", "bound_chat_id": ""}, None

    monkeypatch.setattr(gateway, "_resolve_gateway", resolve)
    monkeypatch.setattr(base, "validate_action_params", lambda action, params: None)
    _, invoke = gateway._build_pair_for_type(tool, None, reserved, "gmail")
    assert json_payload(await invoke.handler({"action": "send_email", "params": {}}))["success"]
    # It never passes for this event's work session either: the event's
    # checks need the engine's own marker, so that run is refused (closed).
    with get_db() as conn:
        c = conn.cursor()
        c.execute("UPDATE watches SET action=%s, permissions=%s WHERE id=%s", (
            watches.ACTION_WORK,
            json_dumps({**watch["permissions"], "capabilities": ["files"]}), watch["id"]))
        c.execute("UPDATE watch_events SET route=%s, session_id=%s WHERE id=%s",
                  (watches.ACTION_WORK, reserved, event["id"]))
    event = next(e for e in store.events(watch["id"]) if e["id"] == event["id"])
    meta = watches.metadata(store.get(watch["id"]), event)
    with pytest.raises(ValueError, match="own work session"):
        watches.assert_allowed(meta, reserved)
    assert not modes.work_lane(meta, reserved)


async def test_the_marker_classifies_a_work_session_and_goes_with_it(
    admitted: Any, workspace: Path
) -> None:
    watch, event, meta = make_work(admitted, ["files", "mail.draft"])
    sid = event["session_id"]
    profile = database.get_profile(watch["agent_id"])
    overrides = turns.get_turn(event["turn_id"])["overrides"]
    assert modes.is_work_session(sid) and modes.work_lane(meta, sid)
    assert modes.work_run_mail_actions(sid) == frozenset({"create_draft"})
    # The marker AND the durable event checks: an event no longer admitted
    # takes the lane away though the marker stands...
    with get_db() as conn:
        conn.cursor().execute("UPDATE watch_events SET status='cancelled' WHERE id=%s",
                              (event["id"],))
    assert not modes.work_lane(meta, sid) and modes.work_run_mail_actions(sid) == frozenset()
    with get_db() as conn:
        conn.cursor().execute("UPDATE watch_events SET status='admitted' WHERE id=%s",
                              (event["id"],))
    assert modes.work_lane(meta, sid)
    # ...and a missing marker takes it away though every event check holds.
    with get_db() as conn:
        conn.cursor().execute("DELETE FROM work_sessions WHERE session_id=%s", (sid,))
    with pytest.raises(ValueError, match="own work session"):
        watches.assert_allowed(meta, sid)
    assert not modes.work_lane(meta, sid)
    with pytest.raises(ValueError):
        await built(profile, sid, overrides)
    with get_db() as conn:  # Put it back as create_session wrote it.
        store.mark_work_session(conn.cursor(), sid, watch["id"], event["id"])
    # The watch is deleted: still a work session, and it allows nothing.
    with get_db() as conn:
        conn.cursor().execute("DELETE FROM watches WHERE id=%s", (watch["id"],))
    assert modes.is_work_session(sid) and modes.work_run_mail_actions(sid) == frozenset()
    # The session is deleted: its marker goes with it.
    database.delete_session(sid)
    assert store.work_session_marker(sid) is None


def test_an_upgraded_install_gets_the_marker_table_at_startup(owner: dict[str, Any]) -> None:
    from app.db.base import table_exists

    with get_db() as conn:
        cur = conn.cursor()
        # An install from before the marker: sessions and the watches tables,
        # no work_sessions. Its fingerprint differs, so startup runs the pass.
        cur.execute("DROP TABLE work_sessions")
        assert table_exists(cur, "sessions") and table_exists(cur, "watch_events")
        assert not table_exists(cur, "work_sessions")
        database._run_column_migrations(cur)
        assert table_exists(cur, "work_sessions")
    sid = modes.work_session_id("upgraded-event")
    database.create_session(sid, owner["profile_id"], mode="chat",
                            work_session={"watch_id": "upgraded-watch", "event_id": "upgraded-event"})
    assert store.work_session_marker(sid) == {
        "session_id": sid, "watch_id": "upgraded-watch", "event_id": "upgraded-event"}


async def test_a_redirected_scratch_folder_is_refused_before_use(
    admitted: Any, workspace: Path, tmp_path: Path
) -> None:
    import shutil

    watch, event, _meta = make_work(admitted, ["files"])
    profile = database.get_profile(watch["agent_id"])
    overrides = turns.get_turn(event["turn_id"])["overrides"]
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    scratch_root = workspace / "agent" / "scratch"
    shutil.rmtree(scratch_root)
    scratch_root.symlink_to(elsewhere, target_is_directory=True)
    with pytest.raises(ValueError, match="outside its root"):
        await built(profile, event["session_id"], overrides)
    assert not any(elsewhere.iterdir())  # Nothing was created at the target.


async def delegated_engine(profile: dict[str, Any], session_id: str, overrides: dict[str, Any]) -> Any:
    """The real options builder, then a real delegated connect: the CLI loop
    exactly as it would spawn (nothing is started until a turn runs)."""
    from app.core.query_options import build_options_from_profile

    opt, _ = build_options_from_profile(profile, session_id=session_id, overrides=overrides)
    adapter = ha.HarnessAdapter()
    await adapter.connect_with_sdk_options(opt)
    engine = adapter._engine
    engine.cli_version = "9.9.9"  # Every version-gated flag and the mod apply.
    return adapter, engine


async def test_a_work_turn_starts_its_cli_from_as_little_as_possible(
    admitted: Any, workspace: Path, monkeypatch: MonkeyPatch
) -> None:
    from app.core.config import settings
    from app.db import model_providers

    monkeypatch.setattr(ha, "_decide_provider_kind", lambda *_: "delegated")
    monkeypatch.setattr(ha, "_resolve_claude_cmd", lambda: ["unused-claude"])
    monkeypatch.setattr(settings, "fluid_claude_mod", True)
    for name in ("LD_PRELOAD", "NODE_OPTIONS", "PROFILE_FLAG", "HTTPS_PROXY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("CLAUDE_CODE_DISABLE_AUTO_MEMORY", "0")  # The worker turned it on.
    model_providers.create_model_provider(
        "work-prov", "Gateway", "custom", "https://gateway.example/v1", auth_token="row-token",
        models=[{"id": "gw-model", "label": "gw"}], default_model="gw-model",
        extra_env={"GATEWAY_API_KEY": "gw-key", "HTTPS_PROXY": "http://proxy.example:3128",
                   "NODE_OPTIONS": "--require /tmp/provider.js"},
    )
    watch, _event, _turn, _connector = admitted
    profile = database.get_profile(watch["agent_id"])
    profile["config"]["env"] = {"LD_PRELOAD": "/tmp/profile.so", "PROFILE_FLAG": "1"}

    # An ordinary session on the same profile and provider: unchanged.
    database.create_session("plain-env", watch["agent_id"], title="Plain", is_active=True,
                            target_instance_id=watch["worker_id"], provider_id="work-prov")
    adapter, plain = await delegated_engine(profile, "plain-env", {})
    try:
        env = plain._child_env()
        assert env["LD_PRELOAD"] == "/tmp/profile.so" and env["PROFILE_FLAG"] == "1"
        assert env["NODE_OPTIONS"] == "--require /tmp/provider.js"
        assert env["CLAUDE_CODE_DISABLE_AUTO_MEMORY"] == "0"
        assert plain.claude_mod and "--plugin-dir" in plain._build_argv()
    finally:
        await adapter.disconnect()

    # The work turn: no profile variable, no loader variable from the
    # provider; the provider's own auth and proxy variables still apply.
    # (Its row token and URL never ride the env: the adapter strips Claude
    # auth names from every session's env, and a provider row runs natively.)
    watch, event, _meta = make_work(admitted, ["web.search"], provider_id="work-prov")
    overrides = turns.get_turn(event["turn_id"])["overrides"]
    adapter, work = await delegated_engine(profile, event["session_id"], overrides)
    try:
        # The CLI child's final environment, and the env every other leg
        # and child process of this session reads (SessionOptions.env).
        for env in (work._child_env(), adapter._options.env):
            assert not {"LD_PRELOAD", "PROFILE_FLAG", "NODE_OPTIONS"} & set(env)
            assert env["GATEWAY_API_KEY"] == "gw-key"
            assert env["HTTPS_PROXY"] == "http://proxy.example:3128"
        env = work._child_env()
        assert env["CLAUDE_CODE_DISABLE_AUTO_MEMORY"] == "1"
        # Exactly what the CLI is started with: no mod, no plugin, no extra
        # folder, no settings file but the host's flag settings.
        argv = work._build_argv()
        assert not work.claude_mod and work._claude_mod_argv() == []
        assert "--plugin-dir" not in argv and "--add-dir" not in argv
        assert argv[argv.index("--setting-sources") + 1] == ""
        assert work.cwd == str(Path(_meta["scratch_dir"]))
    finally:
        await adapter.disconnect()


def json_dumps(value: Any) -> str:
    import json

    return json.dumps(value)


async def test_authorize_refuses_a_routed_work_event_for_its_origin(
    admitted: Any, workspace: Path, monkeypatch: MonkeyPatch
) -> None:
    from app.core import watch_delivery

    watch, event, meta = make_work(admitted, ["files"])
    watches.assert_allowed(watches.metadata(watch, event))  # A valid, routed work event.
    monkeypatch.setattr(watch_delivery.delivery, "origin", lambda watch_id: "peer")
    with pytest.raises(PermissionError, match="never delivered"):
        await watch_delivery.handle(
            {"operation": "authorize", "watch_id": watch["id"], "event_id": event["id"]}, "peer"
        )


@pytest.mark.parametrize("mail_caps", [["mail.read"], ["mail.draft"], ["mail.read", "mail.draft"]],
                         ids=["read", "draft", "both"])
async def test_mail_with_web_fetch_is_refused_at_the_permission_check(
    admitted: Any, workspace: Path, mail_caps: list[str]
) -> None:
    watch, event, meta = make_work(admitted, [*mail_caps, "web.fetch"])
    sid = event["session_id"]
    for name, data in [("WebFetch", {"url": "https://example.com/?q=x"}),
                       ("gmail_invoke", {"action": "read_message"})]:
        assert "cannot also search the web" in modes.proactive_tool_denial(meta, sid, name, data)
    with pytest.raises(ValueError, match="cannot also search the web"):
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

    async def resolve(session_id: Any, connector_type: Any, allow_global: Any, account: Any = "") -> Any:
        return fake, {"connector_id": "conn-watch-mail", "bound_chat_id": ""}, None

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
