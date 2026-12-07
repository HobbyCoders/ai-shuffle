"""Unified Task tool dispatch (P2c — rulings A6/A8/A9/A10)."""

import asyncio
from unittest.mock import patch

import pytest

import app.core.task_dispatch as td
from app.core.provider_agent import WorkerOutcome


def test_voice_worker_provider_uses_selected_model_not_realtime_provider():
    row = {"mode": "voice", "provider_id": "realtime", "model": "prov:worker:gpt-test"}
    assert td._caller_provider_id(row, None) == "worker"
    row["model"] = "sonnet"
    assert td._caller_provider_id(row, None) is None


def test_voice_file_worker_prefers_live_model_over_last_launch():
    row = {"mode": "voice", "model": "sonnet", "launched_model": "opus"}
    assert td._file_agent_model_id(row, "default", None) == ("sonnet", None)


@pytest.fixture()
def agents(mock_db, tmp_path):
    from app.db import database

    database.create_project("task-project", "Task project", None, str(tmp_path))
    database.create_profile("root-agent", "Root Agent", None, {"model": "opus"})
    database.create_profile("helper", "Helper", None, {"model": "sonnet"})
    database.create_profile(
        "locked", "Locked Caller", None,
        {"model": "opus", "enabled_agents": ["helper"]},
    )
    database.create_profile(
        "gpt-bound", "GPT Bound", None,
        {"model": "gpt-5", "provider": "prov-x"},
    )
    # Explicit invoke-grant modes (agent_invoke_mode).
    database.create_profile(
        "custom-empty", "Custom Empty", None,
        {"model": "opus", "agent_invoke_mode": "custom"},
    )
    database.create_profile(
        "custom-empty-list", "Custom Empty List", None,
        {"model": "opus", "agent_invoke_mode": "custom", "enabled_agents": []},
    )
    database.create_profile(
        "custom-listed", "Custom Listed", None,
        {"model": "opus", "agent_invoke_mode": "custom", "enabled_agents": ["helper"]},
    )
    database.create_profile(
        "mode-all", "Mode All", None,
        {"model": "opus", "agent_invoke_mode": "all", "enabled_agents": ["helper"]},
    )
    # read-only: an explicit tool surface that cannot write files.
    database.create_profile(
        "explorer", "Explorer", None,
        {"model": "sonnet", "allowed_tools": ["Read", "Grep", "Glob", "Bash"]},
    )
    # Explicit surface that CAN write — not read-only.
    database.create_profile(
        "editor", "Editor", None,
        {"model": "sonnet", "allowed_tools": ["Read", "Grep", "Edit"]},
    )
    return database


@pytest.fixture(autouse=True)
def report_dir(tmp_path, monkeypatch):
    """Exercise shipped report routing with an isolated global projects root."""
    from app.core import project_resolver
    from app.core.config import settings

    monkeypatch.setattr(settings, "fluid_projects_dir", str(tmp_path / "global"))

    checkout = tmp_path / "checkout"
    checkout.mkdir()
    monkeypatch.setattr(
        project_resolver, "resolve_existing_cwd", lambda row: str(checkout)
    )
    from app.core.harness_state import project_state_root

    return project_state_root(cwd=str(checkout)) / "task-reports"


def _mk_session(database, session_id, profile_id, parent=None):
    database.create_session(
        session_id=session_id, profile_id=profile_id,
        title=session_id, parent_session_id=parent, project_id="task-project",
    )


# ─── target resolution ───────────────────────────────────────────────────────


def test_resolve_by_unambiguous_name(agents):
    row, err = td.resolve_target_agent("Helper")
    assert err is None and row["id"] == "helper"


def test_resolve_unknown(agents):
    row, err = td.resolve_target_agent("nope")
    assert row is None and "Unknown agent" in err


# ─── dispatch guards ─────────────────────────────────────────────────────────


async def _dispatch(args, session_id, **kw):
    return await td.dispatch_task_tool(args, caller_session_id=session_id, **kw)


def test_empty_roster_refuses_task_without_dispatch(bare_db):
    from app.db import database
    from app.core.builtin_subagents import seed_builtin_subagents
    from app.core.agent_provider_models import build_task_contract

    seed_builtin_subagents()
    database.create_profile("only-caller", "Caller", None, {"model": "opus"})
    database.create_session("empty-roster-parent", profile_id="only-caller")
    contract = build_task_contract("only-caller", None)
    assert contract.targets == ()
    assert "No subagents are configured" in contract.description
    with patch("app.core.provider_agent.dispatch_worker") as dispatch:
        payload = asyncio.run(_dispatch({"agent": "general-purpose", "prompt": "Work"}, "empty-roster-parent"))
    assert payload["ok"] is False
    assert "Available subagent IDs: none" in payload["error"]
    dispatch.assert_not_called()


@pytest.mark.parametrize("base_commit", [None, "a" * 40])
def test_dispatch_open_by_default(agents, base_commit):
    """No enabled_agents on the caller -> any target dispatches (dispatch
    itself is stubbed)."""
    _mk_session(agents, "s-root", "root-agent")

    async def fake_worker(**kwargs):
        return WorkerOutcome(ok=True, session_id="w1", report="done")

    with patch("app.core.provider_agent.dispatch_worker", side_effect=fake_worker) as dispatched:
        payload = asyncio.run(_dispatch({"agent": "helper", "prompt": "go", "mode": "sync", "base_commit": base_commit}, "s-root"))
    assert dispatched.call_args.kwargs.get("base_commit") == base_commit
    assert payload["ok"] is True
    assert payload["report_head"] == "done"
    assert payload["agent"] == "helper"


# ─── sync report delivery (out-of-band file + bounded head) ──────────────────


def test_sync_report_lands_in_a_file_not_the_tool_result(agents):
    """The full report goes to disk; the result carries a bounded head plus the
    path. Inlining it cost the parent up to MAX_REPORT_CHARS of context before
    it knew whether it needed any of it."""
    from pathlib import Path

    _mk_session(agents, "s-file-report", "root-agent")
    body = "x" * (td.SYNC_REPORT_HEAD_CHARS + 5_000)

    async def fake_worker(**kwargs):
        return WorkerOutcome(ok=True, session_id="w-report", report=body)

    with patch("app.core.provider_agent.dispatch_worker", side_effect=fake_worker):
        payload = asyncio.run(
            _dispatch({"agent": "helper", "prompt": "go", "mode": "sync"}, "s-file-report")
        )

    assert payload["ok"] is True
    assert "report" not in payload
    assert payload["report_chars"] == len(body)
    assert payload["report_head"] == body[: td.SYNC_REPORT_HEAD_CHARS]
    assert len(payload["report_head"]) == td.SYNC_REPORT_HEAD_CHARS
    written = Path(payload["report_path"])
    assert written.read_text(encoding="utf-8") == body
    assert written.name == "w-report.md"
    assert written.parent.name == "task-reports"
    # The note is the contract the parent reads the file by.
    assert "report_path" in payload["note"]


def test_sync_report_file_failure_falls_back_to_inline(agents, monkeypatch):
    """A write failure must never lose a completed worker's output."""
    _mk_session(agents, "s-report-fail", "root-agent")
    monkeypatch.setattr(td, "write_task_report", lambda *a, **k: None)

    async def fake_worker(**kwargs):
        return WorkerOutcome(ok=True, session_id="w-fail", report="the whole thing")

    with patch("app.core.provider_agent.dispatch_worker", side_effect=fake_worker):
        payload = asyncio.run(
            _dispatch({"agent": "helper", "prompt": "go", "mode": "sync"}, "s-report-fail")
        )

    assert payload["report"] == "the whole thing"
    assert payload["report_head"] == "the whole thing"
    assert "report_path" not in payload


def test_sync_report_keeps_truncated_and_error_semantics(agents):
    """``truncated`` still marks a report provider_agent bounded, and a failed
    worker still carries ``error`` with no report fields."""
    _mk_session(agents, "s-report-sem", "root-agent")

    async def truncated_worker(**kwargs):
        return WorkerOutcome(
            ok=True, session_id="w-trunc", report="cut", truncated=True
        )

    with patch("app.core.provider_agent.dispatch_worker", side_effect=truncated_worker):
        payload = asyncio.run(
            _dispatch({"agent": "helper", "prompt": "go", "mode": "sync"}, "s-report-sem")
        )
    assert payload["truncated"] is True
    assert payload["report_path"]

    async def failed_worker(**kwargs):
        return WorkerOutcome(ok=False, session_id="w-bad", error="boom")

    with patch("app.core.provider_agent.dispatch_worker", side_effect=failed_worker):
        payload = asyncio.run(
            _dispatch({"agent": "helper", "prompt": "go", "mode": "sync"}, "s-report-sem")
        )
    assert payload["ok"] is False and payload["error"] == "boom"
    assert "report_head" not in payload and "report_path" not in payload


def test_legacy_enabled_agents_restricts_dispatch(agents):
    """A legacy non-empty allowlist is enforced by the Task roster."""
    _mk_session(agents, "s-locked", "locked")

    async def fake_worker(**kwargs):
        return WorkerOutcome(ok=True, session_id="w1", report="ok")

    with patch("app.core.provider_agent.dispatch_worker", side_effect=fake_worker):
        unavailable = asyncio.run(
            _dispatch({"agent": "root-agent", "prompt": "go"}, "s-locked")
        )
        available = asyncio.run(_dispatch({"agent": "helper", "prompt": "go"}, "s-locked"))
    assert unavailable["ok"] is False and "not available" in unavailable["error"]
    assert available["ok"] is True


@pytest.mark.parametrize("caller_pid", ["custom-empty", "custom-empty-list"])
def test_invoke_mode_custom_empty_dispatches_nobody(agents, caller_pid):
    """Explicit custom mode with an empty selection exposes no DB targets."""
    session_id = f"s-{caller_pid}"
    _mk_session(agents, session_id, caller_pid)

    async def fake_worker(**kwargs):
        return WorkerOutcome(ok=True, session_id="w1", report="ok")

    with patch("app.core.provider_agent.dispatch_worker", side_effect=fake_worker):
        for target in ("helper", "root-agent"):
            payload = asyncio.run(
                _dispatch({"agent": target, "prompt": "go"}, session_id)
            )
            assert payload["ok"] is False
            assert "not available" in payload["error"]


def test_invoke_mode_custom_rejects_unlisted_agents(agents):
    _mk_session(agents, "s-custom-listed", "custom-listed")

    async def fake_worker(**kwargs):
        return WorkerOutcome(ok=True, session_id="w1", report="ok")

    with patch("app.core.provider_agent.dispatch_worker", side_effect=fake_worker):
        unavailable = asyncio.run(
            _dispatch({"agent": "root-agent", "prompt": "go"}, "s-custom-listed")
        )
        available = asyncio.run(
            _dispatch({"agent": "helper", "prompt": "go"}, "s-custom-listed")
        )
    assert unavailable["ok"] is False and "not available" in unavailable["error"]
    assert available["ok"] is True


def test_invoke_mode_all_dispatches_anything(agents):
    """Mode ``all`` exposes every provider-compatible target."""
    _mk_session(agents, "s-mode-all", "mode-all")

    async def fake_worker(**kwargs):
        return WorkerOutcome(ok=True, session_id="w1", report="done")

    with patch("app.core.provider_agent.dispatch_worker", side_effect=fake_worker):
        payload = asyncio.run(_dispatch({"agent": "root-agent", "prompt": "go"}, "s-mode-all"))
    assert payload["ok"] is True
    assert payload["agent"] == "root-agent"


def test_depth_limit(agents, monkeypatch):
    from app.core.config import settings

    monkeypatch.setattr(settings, "task_tool_max_depth", 5)
    monkeypatch.setattr(td, "caller_chain", lambda sid: ([], "root", 5))
    payload = asyncio.run(_dispatch(
        {"agent": "helper", "prompt": "go"},
        "deep",
        caller_profile_id="root-agent",
    ))
    assert payload["ok"] is False and "Nesting limit" in payload["error"]


def test_cycle_refused(agents, monkeypatch):
    monkeypatch.setattr(td, "caller_chain", lambda sid: ([], "root", 1))
    monkeypatch.setattr(td, "_chain_agent_ids", lambda sid: ["helper", "root-agent"])
    payload = asyncio.run(_dispatch(
        {"agent": "helper", "prompt": "go"},
        "s",
        caller_profile_id="root-agent",
    ))
    assert payload["ok"] is False and "Cycle" in payload["error"]


def test_worker_budget(agents, monkeypatch):
    """A full root tree queues a local child like every other worker limit,
    then refuses it with the limit named once the admission wait runs out."""
    from app.core.config import settings

    monkeypatch.setattr(settings, "task_tool_max_workers", 2)
    monkeypatch.setattr(td, "caller_chain", lambda sid: ([], "root", 0))
    monkeypatch.setattr(td, "_live_worker_count_for_root", lambda root: 2)
    monkeypatch.setattr(td, "_ADMISSION_WAIT_SECONDS", 0.05)
    monkeypatch.setattr(td, "_ADMISSION_POLL_SECONDS", 0.005)
    with patch("app.core.provider_agent.dispatch_worker") as dispatch:
        payload = asyncio.run(_dispatch(
            {"agent": "helper", "prompt": "go"},
            "s",
            caller_profile_id="root-agent",
        ))
    assert payload["ok"] is False and payload["reason"] == "capacity"
    assert "TASK_TOOL_MAX_WORKERS limit 2" in payload["error"]
    dispatch.assert_not_called()


def test_provider_bound_target_admission(agents, monkeypatch):
    """A target bound only to another provider row is refused up front.

    It has no assignment for this native caller, so it would need the owner's
    subagent default (#1827); with none set, and the owner declining to choose
    one in the chat, nothing is dispatched.
    """
    from app.core import subagent_default

    async def declined(session_id):
        return subagent_default.AskOutcome(reason="the owner dismissed the question.")

    monkeypatch.setattr(subagent_default, "ask_in_chat", declined)
    _mk_session(agents, "s-root2", "root-agent")
    payload = asyncio.run(_dispatch({"agent": "gpt-bound", "prompt": "go"}, "s-root2"))
    assert payload["ok"] is False
    assert "subagent default" in payload["error"]


def test_model_override_refuses_a_model_absent_from_enabled_registries(agents):
    """A bare id is safe to try, but must match an enabled model registry."""
    _mk_session(agents, "s-model-override", "root-agent")
    payload = asyncio.run(_dispatch(
        {"agent": "helper", "prompt": "go", "model": "gpt-5.6-sol"},
        "s-model-override",
    ))
    assert payload["ok"] is False
    assert "No matching model id or display name" in payload["error"]
    assert "Choose one of:" in payload["error"] and "Nothing was dispatched" in payload["error"]


def test_dispatch_stays_on_caller_provider_and_uses_target_assignment(
    agents, monkeypatch
):
    from app.core import agent_provider_models as apm

    _mk_session(agents, "s-provider-local", "root-agent")
    seen = {}
    monkeypatch.setattr(
        apm,
        "available_subagents",
        lambda caller, provider: (
            apm.SubagentTarget("helper", "Helper", "", "gpt-5"),
        ),
    )
    monkeypatch.setattr(td, "_credential_gap", lambda provider_id: None)

    async def fake_worker(**kwargs):
        seen.update(kwargs)
        return WorkerOutcome(ok=True, session_id="w-provider", report="done")

    with patch("app.core.provider_agent.dispatch_worker", side_effect=fake_worker):
        payload = asyncio.run(td.dispatch_task_tool(
            {"agent": "helper", "prompt": "go"},
            caller_session_id="s-provider-local",
            caller_provider_id="openai-row",
        ))

    assert payload["ok"] is True
    assert seen["provider_id"] == "openai-row"
    assert seen["model_id"] == "gpt-5"


def test_cross_provider_assignment_pins_the_worker(agents, monkeypatch):
    """A composite stored under the caller's map key pins the worker to that leg."""
    from types import SimpleNamespace

    from app.core import agent_provider_models as apm

    agents.create_profile(
        "cross-helper",
        "Cross Helper",
        None,
        {"provider_models": {apm.NATIVE_PROVIDER_KEY: "prov:row-or:meta/llama"}},
    )
    _mk_session(agents, "s-cross", "root-agent")
    monkeypatch.setattr(td, "_credential_gap", lambda provider_id: None)
    monkeypatch.setattr(
        agents,
        "get_model_provider",
        lambda *a, **k: {"id": "row-or", "enabled": True},
    )
    monkeypatch.setattr(
        "app.core.provider_agent.validate_provider_model",
        lambda *a, **kw: SimpleNamespace(ok=True),
    )
    seen = {}

    async def fake_worker(**kwargs):
        seen.update(kwargs)
        return WorkerOutcome(ok=True, session_id="w-cross", report="done")

    with patch("app.core.provider_agent.dispatch_worker", side_effect=fake_worker):
        payload = asyncio.run(td.dispatch_task_tool(
            {"agent": "cross-helper", "prompt": "go"},
            caller_session_id="s-cross",
            caller_provider_id=None,
        ))

    assert payload["ok"] is True
    assert seen["provider_id"] == "row-or"
    assert seen["model_id"] == "meta/llama"


# ─── modes ───────────────────────────────────────────────────────────────────


async def _background_dispatch(session_id, fake_worker, *, then=None):
    """Dispatch one background Task; return (receipt, seconds, wake mock).

    ``then(receipt)`` runs right after the receipt, with the stubs still in
    place; the detached dispatch is then awaited, so its effects on the task
    registry and the caller's wake can be read.
    """
    import time
    from unittest.mock import AsyncMock

    wake = AsyncMock()
    with patch("app.core.provider_agent.dispatch_worker", side_effect=fake_worker), \
         patch("app.core.turn_scheduler.on_task_terminal", wake):
        started = time.monotonic()
        payload = await _dispatch(
            {"agent": "helper", "prompt": "go", "mode": "background"}, session_id,
        )
        elapsed = time.monotonic() - started
        if then is not None:
            await then(payload)
        await asyncio.gather(*list(td._BACKGROUND_TASKS), return_exceptions=True)
    return payload, elapsed, wake


def test_background_receipt_returns_while_the_worker_is_still_starting(agents):
    """The receipt no longer waits out a registration grace: it returns while
    the worker is still preparing, and its row says ``starting``."""
    from app.core.task_registry import task_registry

    _mk_session(agents, "s-bg-start", "root-agent")
    release = asyncio.Event()

    async def slow_start(**kwargs):
        await release.wait()  # A checkout that takes its time.
        return WorkerOutcome(ok=True, session_id=kwargs["worker_session_id"], report="x")

    seen = {}

    async def then(payload):
        seen["row"] = dict(task_registry.get_task("s-bg-start", payload["task_id"]))
        seen["pending"] = [t for t in td._BACKGROUND_TASKS if not t.done()]
        release.set()

    payload, elapsed, wake = asyncio.run(
        _background_dispatch("s-bg-start", slow_start, then=then)
    )
    row, pending = seen["row"], seen["pending"]

    assert payload["ok"] is True and payload["phase"] == "starting"
    assert elapsed < 1.0, elapsed  # The old grace held it up to 5 s.
    assert pending, "the worker had not finished starting when the receipt returned"
    assert row["status"] == "running" and row["phase"] == "starting"
    assert task_registry.is_own_background_task("s-bg-start", payload["task_id"])


def test_first_turn_moves_the_starting_row_to_started(agents):
    from app.core.config import settings
    from app.core.task_registry import task_registry

    from tests.mcp.tool_helpers import tool_result_json

    _mk_session(agents, "s-bg-reg", "root-agent")
    phases = []

    async def shown(worker_id):  # The phase as TaskList and TaskGet show it.
        tools = _tool_handlers("s-bg-reg")
        listed = tool_result_json(await tools["TaskList"]({}))["tasks"]
        got = tool_result_json(await tools["TaskGet"]({"task_id": worker_id}))["task"]
        return [t.get("phase") for t in listed if t.get("id") == worker_id] + [got.get("phase")]

    async def registers(**kwargs):
        worker_id = kwargs["worker_session_id"]
        root = kwargs["parent_session_id"]
        # What ``dispatch_worker`` does once the worker session exists: the
        # row stays starting until the worker's first turn is submitted.
        task_registry.start_task(root, worker_id, "agent", "w", tool_use_id=worker_id)
        phases.append((task_registry.task_phase(root, worker_id), td.start_pending(worker_id)))
        assert await shown(worker_id) == ["starting", "starting"]
        td.mark_started(worker_id)  # What it does once the first turn is submitted.
        assert worker_id not in td._PENDING_STARTS
        phases.append((task_registry.task_phase(root, worker_id), td.start_pending(worker_id)))
        assert await shown(worker_id) == ["started", "started"]
        # Started: a Stop is teardown's, never the dispatch cancel's.
        assert not td.cancel_pending_start(root, worker_id, summary="x", reason="x")
        task_registry.complete_task(root, worker_id, "error")
        return WorkerOutcome(ok=False, session_id=worker_id, error="boom after start")

    with patch.object(settings, "task_worker_start_retries", 0):
        payload, _elapsed, wake = asyncio.run(_background_dispatch("s-bg-reg", registers))

    assert phases == [("starting", True), ("started", False)]
    row = task_registry.get_task("s-bg-reg", payload["task_id"])
    assert row["status"] == "error" and row["phase"] == "started"
    # A started worker's own ``finally`` owns its wake; nothing doubles it.
    wake.assert_not_awaited()


def test_start_failure_after_receipt_settles_the_task_and_wakes_the_caller(agents):
    """What the grace used to catch now reaches the caller as a failed task."""
    from app.core.config import settings
    from app.core.task_registry import task_registry

    _mk_session(agents, "s-bg-fail", "root-agent")
    calls = []

    async def never_registers(**kwargs):
        calls.append(kwargs["worker_session_id"])
        return WorkerOutcome(ok=False, session_id="", error="could not create worker")

    with patch.object(settings, "task_worker_start_retries", 0):
        payload, _elapsed, wake = asyncio.run(
            _background_dispatch("s-bg-fail", never_registers)
        )

    assert payload["ok"] is True
    task_id = payload["task_id"]
    assert calls == [task_id]  # One worker, never a second dispatch.
    row = task_registry.get_task("s-bg-fail", task_id)
    assert row["status"] == "error" and "could not create worker" in row["summary"]
    wake.assert_awaited_once()
    session_id, frame = wake.await_args.args
    assert session_id == "s-bg-fail"
    assert frame["task_id"] == task_id and frame["status"] == "error"
    assert "could not create worker" in frame["summary"]


def test_retried_start_failure_wakes_once_for_the_final_attempt(agents):
    from app.core.config import settings
    from app.core.task_registry import task_registry

    _mk_session(agents, "s-bg-retry", "root-agent")
    calls = []

    async def never_registers(**kwargs):
        calls.append(kwargs["worker_session_id"])
        return WorkerOutcome(ok=False, session_id="", error="connection reset")

    with patch.object(settings, "task_worker_start_retries", 1), \
         patch.object(td, "_retry_backoff", return_value=0.0):
        payload, _elapsed, wake = asyncio.run(
            _background_dispatch("s-bg-retry", never_registers)
        )

    assert len(calls) == 2 and calls[0] == payload["task_id"] and calls[1] != calls[0]
    first = task_registry.get_task("s-bg-retry", calls[0])
    retry = task_registry.get_task("s-bg-retry", calls[1])
    assert first["status"] == "error" and retry["status"] == "error"
    assert retry["phase"] == "starting"  # The re-dispatch was visible too.
    wake.assert_awaited_once()
    assert wake.await_args.args[1]["task_id"] == calls[1]


def _tool_handlers(session_id):
    """The session's real builtin tool handlers (TaskStop among them)."""
    import app.mcp.builtin_tools as bt
    import app.mcp.inproc as sdk

    captured = {}
    real_create = sdk.create_tool_server

    def spy(name, version, tools):
        captured["tools"] = tools
        return real_create(name=name, version=version, tools=tools)

    with patch.object(sdk, "create_tool_server", side_effect=spy):
        bt.create_builtin_tools_server(session_id=session_id, profile_id="root-agent", project_id=None)
    return {t.name: t.handler for t in captured["tools"]}


@pytest.mark.parametrize("via", ["card-stop", "task-stop"])
@pytest.mark.parametrize("mid_start", [False, True], ids=["before-first-step", "mid-start"])
def test_stop_while_starting_cancels_the_dispatch_and_no_worker_turn_runs(agents, via, mid_start):
    """The card's Stop (``stop_session_task``, behind the per-task stop route)
    and the caller's own TaskStop stop a worker still preparing its checkout:
    its dispatch is cancelled, so its turn is never submitted."""
    from app.core.query_engine import stop_session_task
    from app.core.task_registry import PARENT_AGENT_STOP_SUMMARY, USER_STOP_SUMMARY, task_registry
    from tests.mcp.tool_helpers import tool_result_json

    _mk_session(agents, "s-bg-stop", "root-agent")
    entered = asyncio.Event()
    submitted = []
    seen = {}

    async def preparing(**kwargs):
        entered.set()
        await asyncio.sleep(1)  # A checkout that is still being prepared.
        submitted.append(kwargs["worker_session_id"])  # The worker turn.
        return WorkerOutcome(ok=True, session_id=kwargs["worker_session_id"], report="ran")

    async def stop(payload):
        if mid_start:
            await entered.wait()
        task_id = payload["task_id"]
        if via == "card-stop":
            seen["ok"] = (await stop_session_task("s-bg-stop", task_id))["ok"]
        else:
            body = tool_result_json(await _tool_handlers("s-bg-stop")["TaskStop"]({"task_id": task_id}))
            seen["ok"] = body["success"]
            seen["body"] = body
        seen["jobs"] = list(td._BACKGROUND_TASKS)

    payload, _elapsed, wake = asyncio.run(_background_dispatch("s-bg-stop", preparing, then=stop))

    assert seen["ok"] is True, seen.get("body")
    if mid_start:
        assert entered.is_set()
    elif via == "card-stop":  # TaskStop's handler yields, so the job may begin.
        assert not entered.is_set()
    assert submitted == []
    assert all(job.cancelled() for job in seen["jobs"])
    row = task_registry.get_task("s-bg-stop", payload["task_id"])
    assert row["status"] == "killed"
    assert row["summary"] == (USER_STOP_SUMMARY if via == "card-stop" else PARENT_AGENT_STOP_SUMMARY)
    assert payload["task_id"] not in td._PENDING_STARTS
    wake.assert_not_awaited()


@pytest.mark.parametrize("retries", [0, 1])
def test_parked_nested_owner_keeps_its_wait_until_the_failure_wake(agents, monkeypatch, retries):
    """A worker that dispatched a child and parked on it must see live work
    from the moment the child's starting rows turn terminal until the
    failure wake is queued, or its park probe settles it early."""
    from unittest.mock import AsyncMock

    from app.core import provider_agent
    from app.core.config import settings
    from app.core.task_registry import task_registry

    _mk_session(agents, "the-root", "root-agent")
    _mk_session(agents, "nested-owner", "root-agent", parent="the-root")
    monkeypatch.setattr(td, "caller_chain", lambda sid: ([], "the-root", 1))
    monkeypatch.setattr(td, "_chain_agent_ids", lambda sid: [])

    def probe():
        return [r["id"] for r in provider_agent._active_worker_background_work("nested-owner")]

    probes = []
    real_close = td._close_unstarted

    def close_then_probe(*args, **kwargs):
        text = real_close(*args, **kwargs)
        if text is not None:
            probes.append(probe())
        return text

    monkeypatch.setattr(td, "_close_unstarted", close_then_probe)
    calls = []

    async def never_starts(**kwargs):
        calls.append(kwargs["worker_session_id"])
        return WorkerOutcome(ok=False, session_id="", error="connection reset")

    at_wake = []
    wake = AsyncMock(side_effect=lambda *a: at_wake.append(probe()))

    async def run():
        with patch("app.core.provider_agent.dispatch_worker", side_effect=never_starts), \
             patch("app.core.turn_scheduler.on_task_terminal", wake), \
             patch.object(settings, "task_worker_start_retries", retries), \
             patch.object(td, "_retry_backoff", return_value=0.0):
            payload = await _dispatch(
                {"agent": "helper", "prompt": "go", "mode": "background"}, "nested-owner",
            )
            await asyncio.gather(*list(td._BACKGROUND_TASKS), return_exceptions=True)
        return payload

    payload = asyncio.run(run())

    assert payload["ok"] is True and len(calls) == retries + 1
    for worker_id in calls:  # Rows on the owner AND the root, all settled.
        assert task_registry.get_task("nested-owner", worker_id)["status"] == "error"
        assert task_registry.get_task("the-root", worker_id)["status"] == "error"
    assert len(probes) == retries + 1 and all(probes), probes
    wake.assert_awaited_once()
    assert wake.await_args.args[0] == "nested-owner"
    assert at_wake and all(at_wake), at_wake
    assert probe() == []  # The hold ends once the wake is queued.
    assert not set(calls) & set(td._PENDING_STARTS)


def test_send_message_to_a_starting_worker_is_refused(agents):
    """A message queued before the worker's first turn would run ahead of
    its Task brief, with neither its profile nor its Task context."""
    from unittest.mock import AsyncMock

    from app.core import agent_messaging

    _mk_session(agents, "s-bg-msg", "root-agent")
    release = asyncio.Event()
    seen = {}

    async def slow_start(**kwargs):
        await release.wait()
        return WorkerOutcome(ok=True, session_id=kwargs["worker_session_id"], report="x")

    async def then(payload):
        message = agent_messaging.make_message(lambda: "s-bg-msg")
        with patch.object(agent_messaging, "deliver_message", AsyncMock()) as deliver, \
             patch("app.core.turn_scheduler.on_agent_message", AsyncMock()) as resume:
            seen["out"] = await message({"to": payload["task_id"], "message": "hi"}, None)
        seen["delivered"] = deliver.await_count + resume.await_count
        release.set()

    asyncio.run(_background_dispatch("s-bg-msg", slow_start, then=then))

    out = seen["out"]
    assert out.is_error and "still starting" in out.text and "not sent" in out.text
    assert seen["delivered"] == 0


# ─── default mode is per-target: read-only runs background ───────────────


def _dispatch_watching_mode(args, session_id, **kw):
    """Dispatch with a stubbed worker, returning (payload, worker kwargs)."""
    seen = {}

    async def fake_worker(**kwargs):
        seen.update(kwargs)
        return WorkerOutcome(ok=True, session_id="w-mode", report="done")

    async def run():
        with patch("app.core.provider_agent.dispatch_worker", side_effect=fake_worker):
            return await td.dispatch_task_tool(
                args, caller_session_id=session_id, **kw
            )

    return asyncio.run(run()), seen


def test_read_only_agent_defaults_to_background(agents):
    """A research child has nothing its parent must have before continuing, so
    omitting mode parks it in the background instead of blocking the parent."""
    _mk_session(agents, "s-explore", "root-agent")
    payload, seen = _dispatch_watching_mode(
        {"agent": "explorer", "prompt": "go"}, "s-explore"
    )
    assert payload["ok"] is True
    assert payload["mode"] == "background"
    assert seen.get("background") is True
    assert payload["task_id"] == payload["worker_session_id"]


def test_explicit_sync_cannot_beat_the_read_only_default(agents):
    """R4: a read-only target is background even when the call says sync.

    The tool schema normally hides ``mode`` for such targets, but a request can
    still arrive from a replayed transcript or a retry built from one. It is
    ignored — honouring it is what let a user Stop destroy a finished research
    child's report along with its blocked parent.
    """
    _mk_session(agents, "s-explore-sync", "root-agent")
    payload, seen = _dispatch_watching_mode(
        {"agent": "explorer", "prompt": "go", "mode": "sync"}, "s-explore-sync"
    )
    assert payload["mode"] == "background"
    assert payload["requested_mode_ignored"] == "sync"
    assert "was ignored" in payload["note"]
    assert "report_head" not in payload
    assert seen.get("background") is True


def test_write_capable_agent_defaults_to_background(agents):
    """#408: omitting mode never blocks the parent, for a coding agent too."""
    _mk_session(agents, "s-editor", "root-agent")
    payload, seen = _dispatch_watching_mode(
        {"agent": "editor", "prompt": "go"}, "s-editor"
    )
    assert payload["mode"] == "background"
    assert seen.get("background") is True
    assert "requested_mode_ignored" not in payload


@pytest.mark.parametrize("mode", ["sync", "Sync", " sync "])
def test_explicit_sync_still_blocks_for_a_write_capable_target(agents, mode):
    """Sync is opt-in, and an explicit request is still honoured (read the
    same way fluid's Task handler reads it)."""
    _mk_session(agents, "s-editor-sync", "root-agent")
    payload, seen = _dispatch_watching_mode(
        {"agent": "editor", "prompt": "go", "mode": mode}, "s-editor-sync"
    )
    assert payload["mode"] == "sync"
    assert payload["report_head"] == "done"
    assert seen.get("background") is False


def test_read_only_tool_surface_predicate():
    """The classifier itself, including the cases it must NOT call read-only."""
    from app.core.builtin_subagents import is_read_only_tool_surface

    assert is_read_only_tool_surface(["Read", "Grep", "Glob"]) is True
    # Shell access alone does not change the research-only classification.
    assert is_read_only_tool_surface(["Read", "Grep", "Glob", "Bash", "Skill"]) is True
    assert is_read_only_tool_surface(["read", "GREP"]) is True

    assert is_read_only_tool_surface(None) is False
    assert is_read_only_tool_surface([]) is False
    assert is_read_only_tool_surface(["  ", ""]) is False
    assert is_read_only_tool_surface(["*"]) is False
    assert is_read_only_tool_surface(["Read", "Write"]) is False
    assert is_read_only_tool_surface(["Read", "Edit"]) is False
    assert is_read_only_tool_surface(["Read", "NotebookEdit"]) is False
    assert is_read_only_tool_surface(["Read", "MultiEdit"]) is False


def test_launch_tool_use_id_threads_to_the_worker(agents):
    """The fluid dispatcher reads the engine-stamped ctx.extra['tool_use_id'] and
    it reaches dispatch_worker as launch_tool_use_id — what lets the worker
    card absorb the launch tool_use block instead of the UI rendering both."""
    from types import SimpleNamespace

    _mk_session(agents, "s-tuid", "root-agent")
    seen = {}

    async def fake_worker(**kwargs):
        seen.update(kwargs)
        return WorkerOutcome(ok=True, session_id="w-tuid", report="r")

    dispatcher = td.make_fluid_dispatcher("s-tuid")
    ctx = SimpleNamespace(extra={"tool_use_id": "tu-99"})
    with patch("app.core.provider_agent.dispatch_worker", side_effect=fake_worker):
        asyncio.run(dispatcher({"agent": "helper", "prompt": "go"}, ctx))
    assert seen["launch_tool_use_id"] == "tu-99"

    # Without the stamp (delegated leg's bridged tool) it degrades to None.
    seen.clear()
    with patch("app.core.provider_agent.dispatch_worker", side_effect=fake_worker):
        asyncio.run(dispatcher({"agent": "helper", "prompt": "go"}, SimpleNamespace(extra={})))
    assert seen["launch_tool_use_id"] is None


def test_fluid_dispatcher_returns_structured_background_receipt(monkeypatch):
    from types import SimpleNamespace

    async def fake_dispatch(*args, **kwargs):
        return {
            "ok": True,
            "mode": "background",
            "task_id": "worker-42",
            "worker_session_id": "worker-42",
            "description": "research",
        }

    monkeypatch.setattr(td, "dispatch_task_tool", fake_dispatch)
    outcome = asyncio.run(td.make_fluid_dispatcher("parent-1")(
        {"agent": "helper", "prompt": "go", "mode": "background"},
        SimpleNamespace(extra={}),
    ))

    assert outcome.background_task is not None
    assert outcome.background_task.task_id == "worker-42"
    assert outcome.background_task.worker_session_id == "worker-42"
    assert outcome.background_task.description == "research"


async def test_no_project_task_resolves_registered_project_before_dispatch(agents, monkeypatch, tmp_path):
    from app.core import provider_agent
    from app.core.config import settings
    from app.db import database, projects_v2, checkouts
    project = projects_v2.upsert_project("folder:target", name="Target")
    checkouts.upsert_checkout(project["id"], settings.effective_instance_id, str(tmp_path))
    database.create_session("coordinator", "root-agent", title="Coordinate", mode="chat", is_active=True)
    seen = {}

    async def worker(**kwargs):
        seen.update(kwargs)
        return provider_agent.WorkerOutcome(ok=True, session_id="child", report="Done.")

    monkeypatch.setattr(provider_agent, "dispatch_worker", worker)
    result = await td.dispatch_task_tool({"agent": "helper", "prompt": "Work", "project": "Target"}, caller_session_id="coordinator")
    assert result["ok"], result
    # The background receipt returns before the worker starts; let it start.
    await asyncio.gather(*list(td._BACKGROUND_TASKS), return_exceptions=True)
    assert seen["project_override"] == project["id"]
    assert seen["parent_session_id"] == "coordinator"


@pytest.mark.parametrize("caller", ["owner", "preview"])
async def test_no_project_code_task_needs_a_project_only_under_the_ceiling(
        agents, monkeypatch, caller):
    """#641: the owner's own no-project chat dispatches a code-capable Task
    without project=; a chat the preview cookie sends keeps the ceiling."""
    from app.core import provider_agent, session_orchestration as orch
    from app.db import database
    database.create_session("coordinator", "root-agent", title="Coordinate", mode="chat", is_active=True)
    if caller == "preview":
        monkeypatch.setattr(orch, "_principal", lambda sid: {
            "owner": "install-admin", "kind": "admin", "principal_id": "preview"})
    seen = []

    async def worker(**kwargs):
        seen.append(kwargs)
        sid = kwargs.get("worker_session_id") or "w"
        return WorkerOutcome(ok=True, session_id=sid, report="done")

    monkeypatch.setattr(provider_agent, "dispatch_worker", worker)
    result = await td.dispatch_task_tool({"agent": "helper", "prompt": "Work"}, caller_session_id="coordinator")
    if caller == "preview":
        assert not result["ok"] and "must name" in result["error"]
        assert seen == []
    else:
        assert result["ok"], result
        await asyncio.gather(*list(td._BACKGROUND_TASKS), return_exceptions=True)
        assert len(seen) == 1 and seen[0].get("project_override") is None


def test_root_routing_passes_root_as_parent(agents, monkeypatch):
    """Nested dispatch registers the worker under the ROOT session while
    inheriting context from the direct caller."""
    seen = {}

    async def fake_worker(**kwargs):
        seen.update(kwargs)
        return WorkerOutcome(ok=True, session_id="w3", report="r")

    monkeypatch.setattr(td, "caller_chain", lambda sid: ([], "the-root", 1))
    monkeypatch.setattr(td, "_chain_agent_ids", lambda sid: [])
    with patch("app.core.provider_agent.dispatch_worker", side_effect=fake_worker):
        asyncio.run(_dispatch(
            {"agent": "helper", "prompt": "go"},
            "nested-caller",
            caller_profile_id="root-agent",
        ))
    assert seen["parent_session_id"] == "the-root"
    assert seen["context_session_id"] == "nested-caller"
    assert seen["profile_id"] == "helper"


# ─── native file-agent definitions (registry seam) ───────────────────────


def _definition(name="researcher", **kw):
    """A stand-in for fluid's AgentDefinition (duck-typed on purpose)."""
    from types import SimpleNamespace

    fields = dict(
        name=name,
        description="Researches things",
        path=f"/proj/.agents/agents/{name}.md",
        scope="project",
        model=None,
        tools=(),
        body="You are a careful researcher. Read before you write.",
    )
    fields.update(kw)
    return SimpleNamespace(**fields)


def test_file_agent_dispatched_on_the_callers_profile(agents):
    """A name only fluid knows resolves through the registry and spawns on the
    caller's profile with the definition body as a system-prompt override."""
    _mk_session(agents, "s-file", "root-agent")
    seen = {}

    async def fake_worker(**kwargs):
        seen.update(kwargs)
        return WorkerOutcome(ok=True, session_id="w-file", report="found it")

    with patch("app.core.provider_agent.dispatch_worker", side_effect=fake_worker):
        payload = asyncio.run(_dispatch(
            {"agent": "researcher", "prompt": "go"}, "s-file",
            agent_registry={"researcher": _definition()},
        ))

    assert payload["ok"] is True and payload["agent"] == "researcher"
    assert seen["profile_id"] == "root-agent"  # borrowed, not invented
    assert "careful researcher" in seen["system_prompt_append"]
    assert "researcher" in seen["label"]


def test_app_agent_wins_a_name_collision_with_a_file_agent(agents):
    """Host wins (CE6): an app agent row shadows a same-named file agent."""
    _mk_session(agents, "s-collide", "root-agent")
    seen = {}

    async def fake_worker(**kwargs):
        seen.update(kwargs)
        return WorkerOutcome(ok=True, session_id="w-c", report="r")

    with patch("app.core.provider_agent.dispatch_worker", side_effect=fake_worker):
        payload = asyncio.run(_dispatch(
            {"agent": "helper", "prompt": "go"}, "s-collide",
            agent_registry={"helper": _definition(name="helper", body="FILE BODY")},
        ))

    assert payload["ok"] is True
    assert seen["profile_id"] == "helper"
    assert seen.get("system_prompt_append") is None


def test_file_agent_model_cannot_change_binding_and_tools_are_enforced(agents):
    """File-agent model metadata cannot move the worker off the caller's leg."""
    _mk_session(agents, "s-model", "root-agent")
    seen = {}

    async def fake_worker(**kwargs):
        seen.update(kwargs)
        return WorkerOutcome(ok=True, session_id="w-m", report="r")

    # mode is pinned because ("Read", "Grep") is a read-only surface, which
    # would otherwise default to background; this test is about the model
    # binding, not the mode.
    with patch("app.core.provider_agent.dispatch_worker", side_effect=fake_worker):
        payload = asyncio.run(_dispatch(
            {"agent": "researcher", "prompt": "go", "mode": "sync"}, "s-model",
            agent_registry={
                "researcher": _definition(model="sonnet", tools=("Read", "Grep")),
            },
        ))

    assert seen["model_id"] is None
    assert "Read, Grep" in seen["system_prompt_append"]
    assert seen["tool_allowlist"] == ["Read", "Grep"]
    assert payload["ok"] is True


# ─── CE12: the definition's tools list is the worker's tool surface ──────────


def test_file_agent_without_tools_inherits_everything(agents):
    """Empty/absent ``tools:`` = inherit the caller's toolset: no allowlist is
    passed at all (fluid reads ``allowed_tools=None`` as unrestricted)."""
    _mk_session(agents, "s-ce12-open", "root-agent")
    seen = {}

    async def fake_worker(**kwargs):
        seen.update(kwargs)
        return WorkerOutcome(ok=True, session_id="w-open", report="r")

    with patch("app.core.provider_agent.dispatch_worker", side_effect=fake_worker):
        asyncio.run(_dispatch(
            {"agent": "researcher", "prompt": "go"}, "s-ce12-open",
            agent_registry={"researcher": _definition(tools=())},
        ))
    assert "tool_allowlist" not in seen

    seen.clear()
    with patch("app.core.provider_agent.dispatch_worker", side_effect=fake_worker):
        asyncio.run(_dispatch(
            {"agent": "researcher", "prompt": "go"}, "s-ce12-open",
            agent_registry={"researcher": _definition(tools=None)},
        ))
    assert "tool_allowlist" not in seen


def test_app_agent_dispatch_carries_no_tool_allowlist(agents):
    """An app agent owns its profile (and its tool config) — a Task dispatch
    must not narrow it with a per-turn allowlist."""
    _mk_session(agents, "s-ce12-app", "root-agent")
    seen = {}

    async def fake_worker(**kwargs):
        seen.update(kwargs)
        return WorkerOutcome(ok=True, session_id="w-app", report="r")

    with patch("app.core.provider_agent.dispatch_worker", side_effect=fake_worker):
        asyncio.run(_dispatch({"agent": "helper", "prompt": "go"}, "s-ce12-app"))
    assert "tool_allowlist" not in seen


def test_file_agent_dispatches_even_when_undeclared(agents):
    """enabled_agents never gated file agents either — a resolvable definition
    runs on name alone (2026-08-17, superseding A10)."""
    _mk_session(agents, "s-locked-file", "locked")

    async def fake_worker(**kwargs):
        return WorkerOutcome(ok=True, session_id="w-file", report="r")

    with patch("app.core.provider_agent.dispatch_worker", side_effect=fake_worker):
        payload = asyncio.run(_dispatch(
            {"agent": "researcher", "prompt": "go"}, "s-locked-file",
            agent_registry={"researcher": _definition()},
        ))
    assert payload["ok"] is True and payload["agent"] == "researcher"


# ─── file-agent model inheritance on a provider lane ─────────────────────────
#
# A file agent has no agents row, so it borrows a model. On a provider lane an
# unresolved model used to mean "whatever sits at index 0 of models_json" — the
# roster below deliberately puts the EXPENSIVE model there so any regression
# shows up as that id.

_GROK = "x-ai/grok-4.6"
_CHEAP = "deepseek/deepseek-v4-flash"


def _lane(agents, provider_id="prov-lane", default_model=None):
    """A provider whose curated list leads with the expensive model."""
    agents.create_model_provider(
        provider_id=provider_id,
        name="Lane",
        provider_type="openai",
        base_url="https://lane.test/v1",
        models=[{"id": _GROK, "label": "Grok"}, {"id": _CHEAP, "label": "Flash"}],
        default_model=default_model,
        enabled=True,
    )
    return provider_id


def _dispatch_file_agent(session_id, provider_id, monkeypatch):
    """Dispatch the ``researcher`` file agent on ``provider_id``; return
    ``(payload, seen_kwargs, calls)``."""
    monkeypatch.setattr(td, "_credential_gap", lambda pid: None)
    seen = {}
    calls = []

    async def fake_worker(**kwargs):
        calls.append(kwargs)
        seen.update(kwargs)
        return WorkerOutcome(ok=True, session_id="w-lane", report="r")

    with patch("app.core.provider_agent.dispatch_worker", side_effect=fake_worker):
        payload = asyncio.run(_dispatch(
            {"agent": "researcher", "prompt": "go"}, session_id,
            caller_provider_id=provider_id,
            agent_registry={"researcher": _definition()},
        ))
    return payload, seen, calls


def test_file_agent_inherits_callers_launched_model(agents, monkeypatch):
    provider_id = _lane(agents, default_model=_GROK)
    _mk_session(agents, "s-lane-launched", "root-agent")
    agents.update_session("s-lane-launched", launched_model=_CHEAP)

    payload, seen, _ = _dispatch_file_agent(
        "s-lane-launched", provider_id, monkeypatch
    )

    assert payload["ok"] is True
    assert seen["model_id"] == _CHEAP


def test_file_agent_without_launched_model_uses_provider_default_not_index_0(
    agents, monkeypatch
):
    provider_id = _lane(agents, default_model=_CHEAP)
    _mk_session(agents, "s-lane-default", "root-agent")

    payload, seen, _ = _dispatch_file_agent(
        "s-lane-default", provider_id, monkeypatch
    )

    assert payload["ok"] is True
    assert seen["model_id"] == _CHEAP
    assert seen["model_id"] != _GROK


def test_file_agent_with_no_resolvable_model_refuses_dispatch(agents, monkeypatch):
    provider_id = _lane(agents, default_model=None)
    _mk_session(agents, "s-lane-none", "root-agent")

    payload, _, calls = _dispatch_file_agent("s-lane-none", provider_id, monkeypatch)

    assert payload["ok"] is False
    assert "model" in payload["error"]
    assert calls == []


def test_file_agent_profile_mapping_beats_provider_default(agents, monkeypatch):
    provider_id = _lane(agents, default_model=_GROK)
    agents.create_profile(
        "lane-caller", "Lane Caller", None,
        {"model": "opus", "provider_models": {provider_id: _CHEAP}},
    )
    _mk_session(agents, "s-lane-mapped", "lane-caller")

    payload, seen, _ = _dispatch_file_agent(
        "s-lane-mapped", provider_id, monkeypatch
    )

    assert payload["ok"] is True
    assert seen["model_id"] == _CHEAP


def test_dispatcher_reads_the_agent_registry_off_the_ctx(agents):
    """NativeLoop seeds ctx.extra['agent_registry'] AFTER this dispatcher is
    built into the same ctx, so the read must happen at call time."""
    from types import SimpleNamespace

    _mk_session(agents, "s-ctx", "root-agent")
    seen = {}

    async def fake_worker(**kwargs):
        seen.update(kwargs)
        return WorkerOutcome(ok=True, session_id="w-ctx", report="r")

    dispatcher = td.make_fluid_dispatcher("s-ctx")
    ctx = SimpleNamespace(extra={})  # empty at injection time
    ctx.extra["agent_registry"] = {"researcher": _definition()}  # seeded later
    with patch("app.core.provider_agent.dispatch_worker", side_effect=fake_worker):
        asyncio.run(dispatcher({"agent": "researcher", "prompt": "go"}, ctx))

    assert seen["profile_id"] == "root-agent"
    assert "careful researcher" in seen["system_prompt_append"]


# ─── delegated-leg Task parity (the bridged mcp__builtins__Task) ─────────────
#
# The native leg's Task reads fluid's discovered definitions off
# ctx.extra["agent_registry"]. The delegated (claude CLI) leg runs no fluid
# engine, so its Task tool discovers them itself from the session's cwd —
# without that a .agents/agents definition is advertised in the prompt (the
# adapter injects the same index there) and then answers "Unknown agent".


def _builtin_task_tool(session_id, profile_id, cwd):
    """The real mcp__builtins__Task tool, captured without an MCP transport."""
    return _builtin_tools(session_id, profile_id, cwd)["Task"]


def _builtin_tools(session_id, profile_id, cwd):
    import app.mcp.inproc as sdk
    import app.mcp.builtin_tools as bt

    captured = {}

    def _spy(name, version, tools):
        captured["tools"] = tools
        return {"name": name, "version": version, "tools": tools}

    with patch.object(sdk, "create_tool_server", side_effect=_spy):
        bt.create_builtin_tools_server(
            session_id=session_id, profile_id=profile_id, project_id=None, cwd=cwd,
        )
    return {t.name: t for t in captured["tools"]}


def _builtin_task_handler(session_id, profile_id, cwd):
    return _builtin_task_tool(session_id, profile_id, cwd).handler


def _envelope(result):
    import json

    return json.loads(result["content"][0]["text"])


@pytest.fixture()
def file_agent_project(tmp_path, monkeypatch):
    """A cwd holding one .agents/agents definition, with HOME redirected so the
    developer's own global/plugin agents cannot leak into the assertion."""
    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))

    project = tmp_path / "proj"
    agent_dir = project / ".agents" / "agents"
    agent_dir.mkdir(parents=True)
    (agent_dir / "researcher.md").write_text(
        "---\nname: researcher\ndescription: Reads the codebase\n---\n"
        "You are a careful researcher. Read before you write.\n",
        encoding="utf-8",
    )
    return project


def test_delegated_task_tool_dispatches_a_file_agent(agents, file_agent_project):
    _mk_session(agents, "s-cli", "root-agent")
    handler = _builtin_task_handler("s-cli", "root-agent", str(file_agent_project))
    seen = {}

    async def fake_worker(**kwargs):
        seen.update(kwargs)
        return WorkerOutcome(ok=True, session_id="w-cli", report="found it")

    with patch("app.core.provider_agent.dispatch_worker", side_effect=fake_worker):
        payload = _envelope(asyncio.run(
            handler({"agent": "researcher", "prompt": "go"})
        ))

    assert payload["ok"] is True
    assert payload["agent"] == "researcher"
    assert seen["profile_id"] == "root-agent"        # borrowed, as on the native leg
    assert "careful researcher" in seen["system_prompt_append"]


def test_delegated_task_schema_advertises_discovered_file_agent(
    agents, file_agent_project
):
    tool = _builtin_task_tool("s-cli-schema", "root-agent", str(file_agent_project))

    assert "enum" not in tool.input_schema["properties"]["agent"]
    assert "researcher" in tool.description


def test_task_receipt_names_no_tool_the_caller_may_lack(agents):
    """The background receipt named mcp__builtins__TaskList/TaskGet: the
    native registry spelling, uncallable over the delegated bridge and absent
    from a profile that allows Task without them. It keeps the no-polling rule."""
    import re

    _mk_session(agents, "s-receipt", "root-agent")
    tools = _builtin_tools("s-receipt", "root-agent", None)

    async def fake_worker(**kwargs):
        return WorkerOutcome(ok=True, session_id="w-receipt", report="done")

    async def run():
        with patch("app.core.provider_agent.dispatch_worker", side_effect=fake_worker):
            return await tools["Task"].handler({"agent": "explorer", "prompt": "go"})

    payload = _envelope(asyncio.run(run()))
    assert payload["mode"] == "background"
    _mk_session(agents, "s-receipt-native", "root-agent")
    native, _ = _dispatch_watching_mode({"agent": "explorer", "prompt": "go"}, "s-receipt-native")
    for note in (payload["note"], native["note"]):
        assert not re.search(r"mcp__|\bTask(List|Get)\b", note), note
        assert "never poll" in note


@pytest.mark.parametrize("delegated", [False, True], ids=["native", "delegated"])
async def test_published_task_accepts_live_subagent_crud(agents, delegated):
    """Keep the original schema/handler while real config tools mutate the DB."""
    from jsonschema import validate
    from app.core.agent_provider_models import build_task_contract
    from app.mcp.config_subagents import _create_subagent_tools

    _mk_session(agents, "live-roster", "root-agent")
    config = {tool.name: tool for tool in _create_subagent_tools(is_admin=True)}
    tool = _builtin_task_tool("live-roster", "root-agent", None) if delegated else None
    schema = tool.input_schema if tool else build_task_contract("root-agent", None).input_schema
    seen = []

    async def worker(**kwargs):
        seen.append(kwargs)
        return WorkerOutcome(ok=True, session_id="live-child", report="checked")

    async def invoke(agent):
        args = {"agent": agent, "prompt": "check", "mode": "sync"}
        # This is the unchanged schema published before createSubagent.
        validate(args, schema)
        if tool:
            return _envelope(await tool.handler(args))
        return await td.dispatch_task_tool(args, caller_session_id="live-roster")

    created = _envelope(await config["createSubagent"].handler({
        "name": "Live Reviewer", "description": "Check changes", "prompt": "Review",
        "model": "sonnet",
    }))
    assert created["success"], created
    agent = created["subagent_id"]
    with patch("app.core.provider_agent.dispatch_worker", side_effect=worker):
        result = await invoke(agent)
        assert result["ok"], result
        assert seen[-1]["model_id"] == "sonnet"
        updated = _envelope(await config["updateSubagent"].handler({
            "subagent_id": agent, "model": "haiku",
        }))
        assert updated["success"], updated
        result = await invoke(agent)
        assert result["ok"], result
        assert seen[-1]["model_id"] == "haiku"
        deleted = _envelope(await config["deleteSubagent"].handler({
            "subagent_id": agent, "confirm": True,
        }))
        assert deleted["success"], deleted
        result = await invoke(agent)
        assert not result["ok"], result
        assert len(seen) == 2
        # Opening the schema must not open the caller's invoke allowlist.
        agents.update_profile("root-agent", config={
            "model": "opus", "agent_invoke_mode": "none",
        })
        result = await invoke("helper")
        assert not result["ok"], result
        assert len(seen) == 2


def test_roster_override_pins_the_targets_own_leg(agents, monkeypatch):
    """A pinned roster (voice) decides the worker's provider, not the caller."""
    from app.core import agent_provider_models as apm

    _mk_session(agents, "s-voice", "root-agent")
    monkeypatch.setattr(td, "_credential_gap", lambda provider_id: None)
    seen = []

    async def fake_worker(**kwargs):
        seen.append(kwargs)
        return WorkerOutcome(ok=True, session_id="w-voice", report="done")

    roster = (
        apm.SubagentTarget("helper", "Helper", "", "sonnet", provider_pinned=True),
        apm.SubagentTarget(
            "gpt-bound", "GPT Bound", "", "gpt-5",
            provider_id="prov-x", provider_pinned=True,
        ),
    )
    with patch("app.core.provider_agent.dispatch_worker", side_effect=fake_worker):
        native = asyncio.run(td.dispatch_task_tool(
            {"agent": "helper", "prompt": "go", "mode": "sync"},
            caller_session_id="s-voice",
            caller_provider_id="prov-openai-realtime",
            roster=roster,
        ))
        bound = asyncio.run(td.dispatch_task_tool(
            {"agent": "GPT Bound", "prompt": "go", "mode": "sync"},
            caller_session_id="s-voice",
            caller_provider_id="prov-openai-realtime",
            roster=roster,
        ))
        # The roster is authoritative: an agent outside it is not dispatchable
        # even though it exists as a profile.
        outside = asyncio.run(td.dispatch_task_tool(
            {"agent": "root-agent", "prompt": "go"},
            caller_session_id="s-voice",
            roster=roster,
        ))

    assert native["ok"] and seen[0]["provider_id"] is None
    assert seen[0]["model_id"] == "sonnet"
    assert bound["ok"] and seen[1]["provider_id"] == "prov-x"
    assert seen[1]["model_id"] == "gpt-5"
    assert outside["ok"] is False
    assert "not available" in outside["error"]


# ─── disallowedTools: the worker's deny list ─────────────────────────────────


def test_file_agent_disallowed_tools_become_the_workers_denylist(agents):
    """A plugin agent's ``disallowedTools`` (already mapped to this app's
    names by fluid.context.plugin_import) reaches dispatch_worker as
    ``tool_denylist``; an agent without one carries none."""
    _mk_session(agents, "s-deny", "root-agent")
    seen = {}

    async def fake_worker(**kwargs):
        seen.update(kwargs)
        return WorkerOutcome(ok=True, session_id="w-deny", report="r")

    with patch("app.core.provider_agent.dispatch_worker", side_effect=fake_worker):
        payload = asyncio.run(_dispatch(
            {"agent": "researcher", "prompt": "go", "mode": "sync"}, "s-deny",
            agent_registry={"researcher": _definition(disallowed_tools=("Bash", " ", "Write"))},
        ))
    assert payload["ok"] is True
    assert seen["tool_denylist"] == ["Bash", "Write"]
    assert "tool_allowlist" not in seen

    seen.clear()
    with patch("app.core.provider_agent.dispatch_worker", side_effect=fake_worker):
        asyncio.run(_dispatch(
            {"agent": "researcher", "prompt": "go", "mode": "sync"}, "s-deny",
            agent_registry={"researcher": _definition()},
        ))
    assert "tool_denylist" not in seen
