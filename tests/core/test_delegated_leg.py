"""The delegated Claude leg: the app's compiled prompt replaces Claude Code's
for every profile shape, with the same app blocks as the native leg."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

import app.core.provider.harness_adapter as ha
from app.core.provider.events import ResultMessage
from app.core.provider.types import SessionOptions
from fluid.engine.delegated import DelegatedLoop
from fluid.tools.registry import ToolOutcome, ToolRegistry, ToolSpec

FAKE = Path(__file__).resolve().parents[2] / "fluid" / "tests" / "fixtures" / "fake_claude.py"

_BRIDGED = ("Remember", "Recall", "Forget", "SessionSearch", "SessionView")


def _memory_registry() -> ToolRegistry:
    """A registry carrying the app-memory bridge the way a delegated connect
    registers it (``mcp__builtins__*`` names)."""

    async def handler(input, ctx):
        return ToolOutcome(text="ok")

    registry = ToolRegistry()
    for tool in _BRIDGED:
        registry.register_builtin(
            ToolSpec(name=f"mcp__builtins__{tool}", description=tool, input_schema={}),
            handler,
        )
    return registry


@pytest.fixture(autouse=True)
def _isolated_home(monkeypatch, tmp_path):
    """The appended text reads ~/.fluid (AGENTS.md, skills) and the learned
    guidance home: point both at an empty directory so the developer's own
    files never reach these tests."""
    home = tmp_path / "home"
    home.mkdir()
    # Bound the project walk: without a git root it climbs to the drive root
    # and finds whatever AGENTS.md files the machine has above the temp dir.
    (tmp_path / ".git").mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.setenv("FLUID_GUIDANCE_HOME", str(home))
    return home


def _preset_options(cwd, *, registry=None, **extra) -> SessionOptions:
    return SessionOptions(
        model="fable",
        system_prompt={"type": "preset", "preset": "claude_code", "append": "APPEND TEXT"},
        cwd=str(cwd),
        extra={"fluid_registry": registry if registry is not None else ToolRegistry(), **extra},
    )


def _plain_options(cwd, **extra) -> SessionOptions:
    """A plain-string (custom) prompt: it replaces Claude Code's preset."""
    return SessionOptions(
        model="fable",
        system_prompt="CUSTOM AGENT PROMPT",
        cwd=str(cwd),
        extra={"fluid_registry": ToolRegistry(), **extra},
    )


def _git_repo(tmp_path, branch: str) -> Path:
    import subprocess

    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", "-b", branch, str(repo)], check=True)
    return repo


class _ArgvLoop(DelegatedLoop):
    """The real delegated loop, recording the argv of every CLI spawn."""

    argvs: list = []

    def _build_argv(self):
        argv = super()._build_argv()
        type(self).argvs.append(argv)
        return argv


def _flag(argv: list, name: str):
    return argv[argv.index(name) + 1] if name in argv else None


async def _run_turn(adapter, text: str) -> ResultMessage:
    await adapter.send_query(text)
    async for message in adapter.receive_events():
        if isinstance(message, ResultMessage):
            return message
    raise AssertionError("turn ended without a result")


def _claude_prompt(options, registry) -> str:
    """The claude CLI's --system-prompt, from the real compile path."""
    system, append = ha._system_parts(options.system_prompt)
    return ha.HarnessAdapter._compile_prompt(system, append, options, registry=registry)


def test_delegated_prompt_carries_the_app_guidance(tmp_path):
    """Memory, recall and the gh note ride the compiled prompt, named the way
    the CLI sees the bridged tools; fluid's Note/Ledger sentence does not,
    because the delegated leg has neither tool."""
    text = _claude_prompt(
        _preset_options(tmp_path, github_connected=True), _memory_registry(),
    )
    assert "APPEND TEXT" in text
    # Forget is named by the per-turn memory reminder, not the prompt (same
    # as the native leg).
    for tool in ("Remember", "Recall", "SessionSearch", "SessionView"):
        assert f"mcp__fluid_bundled__mcp__builtins__{tool}" in text
    assert ha._spell_bundled(ha.RECALL_BLOCK, ha._DELEGATED_RECALL_TOOLS) in text
    assert ha._spell_bundled(ha._MEMORY_BLOCK_CORE, ha._DELEGATED_MEMORY_TOOLS) in text
    assert "Note and Ledger" not in text
    assert ha.GITHUB_BLOCK in text


def test_delegated_prompt_names_the_apps_task_and_background_tools(tmp_path):
    """The prompt's Task and Monitor are the app's bridged tools on this leg;
    the CLI's own tools of those names are banned there."""

    async def handler(input, ctx):
        return ToolOutcome(text="ok")

    registry = ToolRegistry()
    for tool in ("Task", "Monitor", "TaskStop"):
        registry.register_builtin(
            ToolSpec(name=f"mcp__builtins__{tool}", description=tool, input_schema={}),
            handler,
        )
    text = _claude_prompt(_preset_options(tmp_path), registry)
    assert "# App tools on this session" in text
    assert "__Task, __Monitor, __TaskStop" in text
    assert "__TaskOutput" not in text  # not registered, so not named
    assert all(name in ha.DELEGATED_BANNED_TOOLS for name in ("Task", "Monitor", "TaskStop"))


def test_delegated_prompt_drops_guidance_for_tools_off_the_surface(tmp_path):
    """Ruling T9 on this leg too: no block describes a tool the session
    cannot call."""
    from fluid.context.steering import PROMPT_BLOCK as STEERING

    options = _preset_options(tmp_path, github_connected=True)
    options.tool_allowlist = ["Read"]
    blocks = ha._app_guidance_blocks(options, leg="claude", registry=_memory_registry())
    # The batching rule names no tool, so it rides every surface; steering,
    # safety and the context rules name no tool the session lacks.
    batching = ha.DELEGATED_TOOL_USE_HEADER + ha.DELEGATED_BATCHING_RULE
    assert blocks == [STEERING, ha.SAFETY_BLOCK, ha.CONTEXT_BLOCK_NO_RECALL, batching]


def test_batching_rule_follows_the_file_tool_rule_on_a_code_session(tmp_path, monkeypatch):
    # A CLI known to carry its own Glob and Grep, which this surface leaves on.
    monkeypatch.setattr(ha, "_cli_ships_search_tools", lambda: True)
    options = _preset_options(tmp_path)
    blocks = ha._delegated_tool_blocks(options, _memory_registry())
    assert blocks[0] == f"{ha.DELEGATED_TOOL_USE_BLOCK}\n{ha.DELEGATED_BATCHING_RULE}"
    # The file-tool rule already says to search with Glob and Grep.
    assert "rather than find/grep through Bash" not in "\n".join(blocks)


@pytest.mark.asyncio
async def test_delegated_prompt_is_byte_identical_across_turns(monkeypatch, tmp_path):
    """The compiled prompt is the CLI's cached prefix, so it must not change
    between turns. Two turns, with a CLI restart between them so the second
    one builds its argv again, must send the same bytes. The text rides a
    file (``--system-prompt-file``), so each spawn's file contents are what
    must match. A preset profile no longer appends to Claude Code's prompt."""
    import fluid.engine.delegated as delegated_mod

    class _FileLoop(_ArgvLoop):
        """Keeps the prompt file's bytes as each spawn saw them."""

        prompt_bytes: list = []

        def _build_argv(self):
            argv = super()._build_argv()
            path = _flag(argv, "--system-prompt-file")
            type(self).prompt_bytes.append(Path(path).read_bytes() if path else None)
            return argv

    # The fake CLI reports version 2.0.0; the prompt file flag is sent from
    # 2.1.0 on, so lower the gate for this test instead of taking the
    # inline fallback.
    monkeypatch.setattr(delegated_mod, "_CLI_FLAGS_SINCE", "2.0.0")
    monkeypatch.setattr(ha, "DelegatedLoop", _FileLoop)
    monkeypatch.setattr(ha, "_resolve_claude_cmd", lambda: [sys.executable, str(FAKE)])
    _ArgvLoop.argvs = []
    _FileLoop.prompt_bytes = []

    adapter = ha.HarnessAdapter()
    await adapter.connect(
        _preset_options(tmp_path, registry=_memory_registry(), github_connected=True)
    )
    try:
        first = await _run_turn(adapter, "first turn")
        await adapter.engine._stop_process()
        second = await _run_turn(adapter, "second turn")
    finally:
        await adapter.disconnect()

    assert not first.is_error and not second.is_error
    assert len(_ArgvLoop.argvs) == 2
    assert all(_flag(argv, "--system-prompt") is None for argv in _ArgvLoop.argvs)
    appends = _FileLoop.prompt_bytes
    assert len(appends) == 2 and appends[0]
    assert appends[0] == appends[1]
    assert b"APPEND TEXT" in appends[0]
    assert all(
        _flag(argv, "--append-system-prompt") is None
        and _flag(argv, "--append-system-prompt-file") is None
        for argv in _ArgvLoop.argvs
    )
    # The second spawn resumed the same CLI conversation.
    assert _flag(_ArgvLoop.argvs[1], "--resume") is not None

    # A reconnect (pool eviction, worker restart) builds the text again from
    # the same connect-time inputs; it must come out the same bytes too.
    again = ha.HarnessAdapter()
    await again.connect(
        _preset_options(tmp_path, registry=_memory_registry(), github_connected=True)
    )
    try:
        rebuilt = again.engine.system
    finally:
        await again.disconnect()
    assert rebuilt.encode("utf-8") == appends[0]


# ─── Hooks: the delegated leg feeds the same HookBus the native leg does ────


class _KwargsLoop:
    """Records the kwargs an engine is built with."""

    captured: dict = {}

    def __init__(self, **kwargs):
        type(self).captured = dict(kwargs)
        self.agents = []

    async def _ensure_session(self):
        class _Meta:
            session_id = "ses_x"

        return _Meta()

    async def aclose(self):
        pass


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [None, "environment", "compiler"])
async def test_time_rule_arrives_exactly_once(monkeypatch, tmp_path, failure):
    """The relative-time rule reaches the model once per session: in the
    compiled prompt's environment section (its fallback text too, when the
    environment probe raised), or, when the whole compile fell back to the
    raw profile text, in the host turn note and the internal wake note."""
    from fluid.context.time_awareness import RELATIVE_TIME_RULE
    from fluid.messages import Text
    from fluid.tools.time_context import delegated_wake_time

    def broken(*_args, **_kwargs):
        raise RuntimeError(f"{failure} failed")

    if failure == "environment":
        # One section degrades; the rest of the prompt still compiles.
        monkeypatch.setattr("fluid.context.compiler.environment_block", broken)
    elif failure == "compiler":
        monkeypatch.setattr("fluid.context.compiler.compile_prompt", broken)
    fallback = failure == "compiler"
    monkeypatch.setattr(ha, "_resolve_claude_cmd", lambda: [sys.executable, str(FAKE)])
    clock = {"zone": "UTC"}
    adapter = ha.HarnessAdapter()
    await adapter.connect(_preset_options(tmp_path))
    try:
        system = adapter.engine.system
        assert adapter.engine.append_system_prompt is None
        assert ("# Environment" not in system) is fallback
        monkeypatch.setattr(adapter, "_time_context", lambda source=None: clock)
        adapter.engine.ctx.extra["time_context"] = lambda source: clock
        turn_note = adapter._env_note()
        woken = delegated_wake_time([Text("wake up")], adapter.engine.ctx.extra, "wakeup")
        wake_note = "".join(block.text for block in woken if isinstance(block, Text))
        assert "Current time:" in turn_note and "Current time:" in wake_note
        assert system.count(RELATIVE_TIME_RULE) == (0 if fallback else 1)
        assert turn_note.count(RELATIVE_TIME_RULE) == (1 if fallback else 0)
        assert wake_note.count(RELATIVE_TIME_RULE) == (1 if fallback else 0)
    finally:
        await adapter.disconnect()


@pytest.mark.asyncio
async def test_prompt_and_mcp_config_share_one_server_map(monkeypatch, tmp_path):
    """Connect reads the CLI's server map once: the browser guidance frozen in
    the prompt names the servers ``--mcp-config`` connects, even when a plugin
    server is toggled between two reads."""
    browser = {"browser": {"command": "browser-mcp"}}
    reads = []

    def _servers(options):
        reads.append(options)
        return dict(browser) if len(reads) == 1 else {}

    monkeypatch.setattr(ha, "_resolve_claude_cmd", lambda: [sys.executable, str(FAKE)])
    monkeypatch.setattr(ha, "DelegatedLoop", _KwargsLoop)
    monkeypatch.setattr(ha, "_delegated_external_mcp_servers", _servers)
    await ha.HarnessAdapter().connect(_preset_options(tmp_path))
    captured = _KwargsLoop.captured
    assert len(reads) == 1
    assert captured["mcp_servers"] == browser
    assert "mcp__browser__browser_navigate" in captured["system"]


@pytest.mark.asyncio
async def test_both_legs_get_the_adapters_hook_bus(monkeypatch, tmp_path):
    """One bus per adapter, handed to whichever loop the connect builds, so a
    callback on ``adapter.hooks`` observes either leg."""

    async def _client(kind, options):
        return object(), None

    # This test inspects engine wiring, not host CLI discovery. The SDK-free
    # resolver intentionally has no bundled fallback on a clean test runner.
    monkeypatch.setattr(ha, "_resolve_claude_cmd", lambda: [sys.executable, str(FAKE)])
    monkeypatch.setattr(ha, "DelegatedLoop", _KwargsLoop)
    delegated = ha.HarnessAdapter()
    await delegated.connect(_preset_options(tmp_path))
    assert _KwargsLoop.captured["hooks"] is delegated.hooks
    assert callable(_KwargsLoop.captured["tool_policy"])

    monkeypatch.setattr(ha, "NativeLoop", _KwargsLoop)
    monkeypatch.setattr(ha, "_build_provider_client", _client)
    native = ha.HarnessAdapter()
    await native.connect(SessionOptions(
        model="claude-sonnet-4-5", cwd=str(tmp_path),
        extra={"fluid_engine": "native", "fluid_provider": "anthropic"},
    ))
    assert _KwargsLoop.captured["hooks"] is native.hooks


@pytest.mark.asyncio
@pytest.mark.parametrize("compaction", [None, False, True])
async def test_delegated_leg_sends_mod_usage_to_the_claude_usage_store(monkeypatch, tmp_path, compaction):
    """The plan usage the Claude Code mod reports reaches the same store the
    stream's rate_limit events feed, and the loop gets the owner's Claude
    compaction setting explicitly (on when never saved)."""
    from app.core import claude_compaction
    from app.core.usage_limits import claude_mod_usage_sink

    if compaction is not None:
        claude_compaction.write(compaction)
    monkeypatch.setattr(ha, "_resolve_claude_cmd", lambda: [sys.executable, str(FAKE)])
    monkeypatch.setattr(ha, "DelegatedLoop", _KwargsLoop)
    await ha.HarnessAdapter().connect(_preset_options(tmp_path))
    assert _KwargsLoop.captured["plan_usage_sink"] is claude_mod_usage_sink
    assert _KwargsLoop.captured["claude_mod_compaction"] is (compaction is not False)


@pytest.mark.asyncio
@pytest.mark.parametrize("pinned", [None, 400_000])
async def test_delegated_leg_sizes_fluid_compaction_by_the_models_window(monkeypatch, tmp_path, pinned):
    """Fluid's compaction of a Claude chat aims at the chat's real window: a
    pinned window when one is saved, else the registry's for the model."""
    from app.core.model_registry import get_context_window

    monkeypatch.setattr(ha, "_resolve_claude_cmd", lambda: [sys.executable, str(FAKE)])
    monkeypatch.setattr(ha, "DelegatedLoop", _KwargsLoop)
    extra = {} if pinned is None else {"context_window": pinned}
    await ha.HarnessAdapter().connect(_preset_options(tmp_path, **extra))
    expected = pinned or get_context_window("fable", delegated=True)
    assert _KwargsLoop.captured["compaction_window"] == expected


async def _packed(loop) -> str:
    """The note the loop puts back for ``compact_context``'s sections."""
    from fluid.engine.compact_restore import pack_sections
    from fluid.engine.delegated import COMPACT_CONTEXT_MAX_CHARS

    note, _ = pack_sections(await loop.compact_context(), COMPACT_CONTEXT_MAX_CHARS)
    return note


@pytest.mark.asyncio
async def test_delegated_leg_puts_the_turn_note_back_after_a_compaction(monkeypatch, tmp_path):
    """The loop's ``compact_context`` renders the same note every user
    message carries (date and branch, memory, Away mode), fresh, and the
    main thread's compact SessionStart answer carries it."""
    from app.core import away_mode

    monkeypatch.setattr(ha, "_resolve_claude_cmd", lambda: [sys.executable, str(FAKE)])
    away = {"text": "<system-reminder>\nAWAY MODE: the owner is away\n</system-reminder>"}
    monkeypatch.setattr(away_mode, "turn_note", lambda _sid: away["text"])
    repo = _git_repo(tmp_path, "feature-note")
    adapter = ha.HarnessAdapter()
    await adapter.connect(_plain_options(repo))
    try:
        loop = adapter._engine
        assert isinstance(loop, DelegatedLoop)
        sections = await loop.compact_context()
        # Bounded, prioritized sections (#755); below the bound the note the
        # loop puts back is the turn note, in its order.
        assert [s.name for s in sections][:1] == ["environment"]
        assert {"environment", "away"} <= {s.name for s in sections}
        note = await _packed(loop)
        assert note == adapter._turn_context_note()
        assert "Current time" in note and "feature-note" in note and "AWAY MODE" in note
        # Rendered on every call: Away mode turned off mid-turn is not put back.
        away["text"] = None
        assert "AWAY MODE" not in await _packed(loop)

        away["text"] = "<system-reminder>\nAWAY MODE: still away\n</system-reminder>"
        loop._track_main_compaction({"type": "system", "subtype": "status", "status": "compacting"})
        output = await loop._cli_session_start({"source": "compact", "transcript_path": ""})
        context = output["hookSpecificOutput"]["additionalContext"]
        assert "AWAY MODE: still away" in context and "feature-note" in context
    finally:
        await adapter.disconnect()


@pytest.mark.asyncio
async def test_compaction_note_carries_date_and_branch_for_a_preset_profile(monkeypatch, tmp_path):
    """#1794: a preset profile has no date or branch in its turn note (the
    CLI's own prompt carries them), so after /compact the agent ran git to
    answer "what branch are we on". The put-back note now names both."""
    repo = _git_repo(tmp_path, "feature-x")
    monkeypatch.setattr(ha, "_resolve_claude_cmd", lambda: [sys.executable, str(FAKE)])
    adapter = ha.HarnessAdapter()
    await adapter.connect(_preset_options(repo))
    try:
        assert "Current time:" in adapter._env_note()
        note = await _packed(adapter._engine)
        assert "Current time: " in note and "Current branch: feature-x" in note
    finally:
        await adapter.disconnect()


@pytest.mark.asyncio
@pytest.mark.parametrize("preset", [False, True])
async def test_one_shot_delegated_producing_path_has_only_caller_prompt(monkeypatch, tmp_path, preset):
    from fluid.context.time_awareness import RELATIVE_TIME_RULE
    monkeypatch.setattr(ha, "_resolve_claude_cmd", lambda: [sys.executable, str(FAKE)])
    options = (_preset_options if preset else _plain_options)(tmp_path, one_shot=True)
    options.env = {"FAKE_CLAUDE_SCENARIO": "a"}
    adapter = ha.HarnessAdapter()
    await adapter.connect(options)
    try:
        assert "time_context" not in adapter._engine.ctx.extra
        result = await _run_turn(adapter, "Caller-owned utility prompt")
        assert not result.is_error
        nodes = await adapter._engine.store.load_path(adapter._engine.session_id)
        user = next(n.message.text() for n in nodes if n.message.role == "user")
        assert user == "Caller-owned utility prompt"
        assert "Current time:" not in user and RELATIVE_TIME_RULE not in user
    finally:
        await adapter.disconnect()


async def _sent_user_turn(adapter, monkeypatch, text="do the thing", *, source="user") -> str:
    """What ``send_query`` hands the real delegated loop for one user turn."""
    sent = []

    async def record(op):
        sent.append(op)

    monkeypatch.setattr(adapter._engine, "submit", record)
    adapter.set_turn_source(source)
    await adapter.send_query(text)
    assert len(sent) == 1
    assert sent[0].host_time_note and sent[0].source == ha.fluid_turn_source(source)
    assert sent[0].content.count("Current time:") == 1
    return sent[0].content if isinstance(sent[0].content, str) else str(sent[0].content)


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["user", "queue"])
async def test_custom_prompt_user_turn_carries_date_and_branch(monkeypatch, tmp_path, source):
    """A custom (plain-string) prompt replaces Claude Code's preset, and with
    it the CLI's own date and git facts; the compiled prompt holds only the
    session-stable environment. So every user turn carries today's date and
    the checkout's live branch, exactly once (formerly only for agents with
    the retired inject_env_details switch)."""
    import subprocess

    from app.core.environment import TURN_ENV_HEADER

    monkeypatch.setattr(ha, "_resolve_claude_cmd", lambda: [sys.executable, str(FAKE)])
    repo = _git_repo(tmp_path, "feature-turn")
    adapter = ha.HarnessAdapter()
    await adapter.connect(_plain_options(repo))
    try:
        content = await _sent_user_turn(adapter, monkeypatch, source=source)
        assert content.startswith("do the thing")
        assert content.count(TURN_ENV_HEADER) == 1
        assert "Current time: " in content
        assert "Current branch: feature-turn" in content
        # Live, not frozen at connect: a checkout switch shows on the next turn.
        subprocess.run(["git", "checkout", "-q", "-b", "feature-next"], cwd=repo, check=True)
        content = await _sent_user_turn(adapter, monkeypatch, "next", source=source)
        assert "Current branch: feature-next" in content
    finally:
        await adapter.disconnect()


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["user", "queue"])
async def test_preset_profile_user_turn_has_one_attested_app_clock(monkeypatch, tmp_path, source):
    """Both source paths carry one host-attested owner-local clock."""
    from app.core.environment import TURN_ENV_HEADER

    monkeypatch.setattr(ha, "_resolve_claude_cmd", lambda: [sys.executable, str(FAKE)])
    adapter = ha.HarnessAdapter()
    await adapter.connect(_preset_options(_git_repo(tmp_path, "feature-preset")))
    try:
        content = await _sent_user_turn(adapter, monkeypatch, source=source)
        assert TURN_ENV_HEADER in content
        assert "Current time:" in content and "feature-preset" in content
    finally:
        await adapter.disconnect()


def test_delegated_tool_policy_denies_what_the_app_denies(tmp_path):
    """The PreToolUse policy refuses the blocklist, anything off the surface
    and a permission-engine deny rule; everything else is left to the CLI."""
    from fluid.permissions.engine import PermissionEngine
    from fluid.permissions.rules import Rule

    options = _preset_options(tmp_path)
    options.tool_allowlist = ["Bash", "Read", "mcp__browser__*"]
    permissions = PermissionEngine(
        "on_write", rules=[Rule(tool="Read", decision="deny", input_globs={"file_path": "*.env"})],
    )
    policy = ha._delegated_tool_policy(options, permissions, ["Task", "Agent"])

    assert policy("Task", {}) == "Tool 'Task' is disabled in this profile"
    assert policy("WebFetch", {"url": "x"}) == "Tool 'WebFetch' is not enabled in this profile"
    assert "configured rule" in policy("Read", {"file_path": "prod.env"})
    assert policy("Read", {"file_path": "notes.txt"}) is None
    assert policy("Bash", {"command": "ls"}) is None
    assert policy("mcp__browser__navigate", {}) is None


@pytest.mark.asyncio
async def test_delegated_pre_tool_use_reaches_the_bus_and_the_policy_blocks(
    monkeypatch, tmp_path
):
    """End to end against the fake CLI: the CLI's PreToolUse for Bash lands
    on ``adapter.hooks`` as the native loop's PreToolUse event, and the
    profile blocklist denies the call there, so the model gets the denial as
    the tool's result."""
    from fluid.events.model import ToolResult
    from fluid.hooks.bus import PRE_TOOL_USE

    monkeypatch.setattr(ha, "_resolve_claude_cmd", lambda: [sys.executable, str(FAKE)])
    seen: list = []

    async def observe(event, payload):
        seen.append((event, payload["name"], payload["input"]))
        return None

    options = _preset_options(tmp_path)
    options.disallowed_tools = ["Bash"]
    options.env = {"FAKE_CLAUDE_SCENARIO": "u"}
    adapter = ha.HarnessAdapter()
    adapter.hooks.on(PRE_TOOL_USE, observe)
    await adapter.connect(options)
    try:
        result = await _run_turn(adapter, "run it")
        events = adapter.engine.bus.log(adapter.engine.session_id)
    finally:
        await adapter.disconnect()

    assert not result.is_error
    assert seen == [(PRE_TOOL_USE, "Bash", {"command": "echo hooked"})]
    results = [e for e in events if isinstance(e, ToolResult)]
    assert [(r.is_error, r.output) for r in results] == [
        (True, "Tool 'Bash' is disabled in this profile"),
    ]


# ─── Usage: the delegated leg fills the same per-call roll-up ───────────────


def test_delegated_usage_stream_rolls_up_with_its_cache_hit_ratio():
    """A synthetic CLI message stream with known usage, mapped by the
    delegated leg and translated by the adapter, fills the per-call roll-up
    the native leg fills: summed tokens, a cost for every call, one call per
    model message, and a cache-hit ratio that matches the totals."""
    from app.core.provider.events import AssistantMessage
    from fluid.engine.delegated_proto import StreamJsonMapper
    from fluid.events.model import Usage
    from fluid.providers.pricing import estimate_cost

    model = "claude-opus-4-6"
    calls = [
        {"input_tokens": 100, "output_tokens": 20,
         "cache_read_input_tokens": 9000, "cache_creation_input_tokens": 900},
        {"input_tokens": 50, "output_tokens": 40,
         "cache_read_input_tokens": 9900, "cache_creation_input_tokens": 50},
    ]

    def frame(msg_id, usage, block):
        return {"type": "assistant", "session_id": "cli", "message": {
            "id": msg_id, "model": model, "stop_reason": "end_turn",
            "content": [block], "usage": usage,
        }}

    frames = [
        # One model message split into two per-block frames, each repeating
        # the message's usage: it is still one call.
        frame("msg_1", calls[0], {"type": "thinking", "thinking": "plan", "signature": "s"}),
        frame("msg_1", calls[0], {"type": "text", "text": "Looking."}),
        frame("msg_2", calls[1], {"type": "text", "text": "Done."}),
    ]
    mapper = StreamJsonMapper(session_id="ses", turn_id="turn", model="fable", user_node_id="n0")
    events = [e for f in frames for e in mapper.feed(f).events]
    # No result frame: release the last call, which the mapper holds for its
    # final counts until the stream ends.
    events.extend(mapper.flush_usage())
    usages = [e for e in events if isinstance(e, Usage)]
    # The context breakdown the loop asks for after each call arrives as its
    # own record, tokens zero, carrying the index of the call it describes.
    events.append(Usage(
        session_id="ses", node_id=usages[-1].node_id, turn_id="turn",
        context_usage={"totalTokens": 20000, "maxTokens": 200000},
        raw={"model_call_index": 2},
    ))

    adapter = ha.HarnessAdapter()
    adapter._options = SessionOptions(model="fable")
    adapter._mark_turn_floor()
    per_call = [
        m.usage for e in events for m in adapter._translate(e)
        if isinstance(m, AssistantMessage) and m.usage
    ]

    totals = adapter._turn_usage_snapshot()
    assert adapter._turn_model_calls == 2
    assert totals["input_tokens"] == 150
    assert totals["output_tokens"] == 60
    assert totals["cache_read_input_tokens"] == 18900
    assert totals["cache_creation_input_tokens"] == 950
    assert totals["cost_usd"] == pytest.approx(
        estimate_cost(model, calls[0]) + estimate_cost(model, calls[1])
    )
    prompt = (
        totals["input_tokens"] + totals["cache_read_input_tokens"]
        + totals["cache_creation_input_tokens"]
    )
    assert totals["cache_read_input_tokens"] / prompt == pytest.approx(0.945)

    # Each call's record carries the provider-reported cache verdict and its
    # index, like a native record; the snapshot rides with the second call's.
    assert [u["model_call_index"] for u in per_call] == [1, 2, 2]
    assert per_call[0]["cache_read_report"]["cached_fraction"] == pytest.approx(0.9, abs=1e-3)
    assert per_call[1]["cache_read_report"]["cached_fraction"] == pytest.approx(0.99, abs=1e-3)
    assert per_call[2]["context_usage"]["totalTokens"] == 20000


def test_a_zero_usage_native_call_still_counts_as_a_call():
    """Only the delegated leg's snapshot record (a call index already counted
    this turn, every token field zero) is skipped. A native call whose
    provider reported no usage also has zero tokens and a context breakdown,
    but it is a real call with its own index, and the ErrorEvent backstop
    must still count it."""
    from fluid.events.model import Usage

    adapter = ha.HarnessAdapter()
    adapter._options = SessionOptions(model="local-model")
    adapter._mark_turn_floor()
    for index in (1, 2):
        adapter._translate(Usage(
            session_id="ses", node_id=f"n{index}", turn_id="turn",
            raw={"model_call_index": index},
            context_usage={"totalTokens": 1000 * index, "maxTokens": 32000},
        ))
    assert adapter._turn_model_calls == 2


def test_delegated_append_carries_fluid_instructions_skills_and_learned_guidance(
    tmp_path, _isolated_home,
):
    """Claude Code reads CLAUDE.md and .claude/skills only. fluid's
    AGENTS.md-family files and its skills, which the full-replace prompt
    carried, ride the appended text now, and so does the model's learned
    guidance."""
    project = tmp_path / "proj"
    (project / ".fluid" / "skills" / "deploy").mkdir(parents=True)
    (project / ".agents").mkdir()
    (project / "AGENTS.md").write_text("root agents rule", encoding="utf-8")
    (project / ".fluid" / "AGENTS.md").write_text("fluid agents rule", encoding="utf-8")
    (project / ".agents" / "AGENTS.md").write_text("dot-agents rule", encoding="utf-8")
    (project / ".fluid" / "skills" / "deploy" / "SKILL.md").write_text(
        "---\nname: deploy\ndescription: Ship a build\n---\nbody", encoding="utf-8",
    )
    (_isolated_home / ".fluid").mkdir()
    (_isolated_home / ".fluid" / "AGENTS.md").write_text("global fluid rule", encoding="utf-8")
    guidance = _isolated_home / ".fluid" / "guidance"
    guidance.mkdir()
    (guidance / "fable.md").write_text("learned: prefer small diffs", encoding="utf-8")

    text = ha._delegated_append_text(
        "APPEND TEXT", _preset_options(project), ToolRegistry(),
    )
    assert text.startswith("APPEND TEXT")
    assert ha.DELEGATED_INSTRUCTIONS_HEADER in text
    for rule in ("global fluid rule", "root agents rule", "fluid agents rule", "dot-agents rule"):
        assert rule in text
    assert ha.DELEGATED_SKILLS_HEADER in text
    assert "- deploy: Ship a build (" in text
    assert "learned: prefer small diffs" in text
    # Native-only: it points at a workspace card this leg does not have.
    assert ha.VERIFICATION_BLOCK not in text

    # setting_sources gates them as the compiler does.
    options = _preset_options(project)
    options.setting_sources = ["project"]
    project_only = ha._delegated_append_text("APPEND TEXT", options, ToolRegistry())
    assert "global fluid rule" not in project_only
    assert "root agents rule" in project_only
    options.setting_sources = []
    assert ha.DELEGATED_INSTRUCTIONS_HEADER not in ha._delegated_append_text(
        "APPEND TEXT", options, ToolRegistry(),
    )


def test_delegated_full_replace_skills_name_the_file_to_read(
    tmp_path, _isolated_home, monkeypatch,
):
    """#1793: Claude Code's Skill tool cannot load the app's built-in skills
    or a repository's .fluid/skills ("Unknown skill"). The delegated
    full-replace prompt names each SKILL.md to Read instead of pointing at the
    Skill tool; the native leg keeps fluid's own header (its Skill tool loads
    them)."""
    from fluid.context import instructions
    from fluid.context.compiler import SKILLS_HEADER

    builtin = Path(instructions.__file__).resolve().parent.parent / "builtin_skills"
    monkeypatch.setattr(instructions, "builtin_skills_dir", lambda: builtin)
    project = tmp_path / "proj"
    (project / ".fluid" / "skills" / "deploy").mkdir(parents=True)
    skill_md = project / ".fluid" / "skills" / "deploy" / "SKILL.md"
    skill_md.write_text("---\nname: deploy\ndescription: Ship a build\n---\nbody", encoding="utf-8")
    options = SessionOptions(model="fable", system_prompt="BASE", cwd=str(project))

    delegated = ha.HarnessAdapter._compile_prompt("BASE", None, options)
    assert SKILLS_HEADER not in delegated
    assert ha.DELEGATED_SKILLS_HEADER in delegated
    assert f"- deploy: Ship a build ({skill_md})" in delegated
    assert (builtin / "build-plugin" / "SKILL.md").is_file()
    assert f"({builtin / 'build-plugin' / 'SKILL.md'})" in delegated

    native = ha.HarnessAdapter._compile_prompt_sections("BASE", None, options).text
    assert SKILLS_HEADER in native and ha.DELEGATED_SKILLS_HEADER not in native


def test_delegated_skills_block_marks_plugin_skills_opt_in():
    """#2003: the delegated leg's "More skills" list carries fluid's plugin
    opt-in note only when it lists a plugin skill, and leaves out a skill
    whose frontmatter sets disable-model-invocation."""
    from fluid.context.compiler import PLUGIN_SKILLS_NOTE
    from fluid.context.instructions import Skill

    own = Skill(name="deploy", description="Ship a build", path="/p/deploy/SKILL.md", scope="project")
    plugin = Skill(name="unslop:unslop", description="Humanize prose", path="/u/SKILL.md", scope="plugin")
    hidden = Skill(name="manual", description="On request", path="/m/SKILL.md", model_invocable=False)

    plain = ha._delegated_skills_block([own, hidden])
    assert plain == f"{ha.DELEGATED_SKILLS_HEADER}\n- deploy: Ship a build (/p/deploy/SKILL.md)"

    mixed = ha._delegated_skills_block([own, plugin])
    assert mixed.startswith(f"{ha.DELEGATED_SKILLS_HEADER}\n{PLUGIN_SKILLS_NOTE}\n- ")
    assert "- unslop:unslop: Humanize prose (/u/SKILL.md)" in mixed

    assert ha._delegated_skills_block([hidden]) is None


def test_delegated_skills_block_is_one_short_line_per_skill():
    """Descriptions are cut near 100 characters, and skills sharing a folder
    are listed under one line naming it instead of repeating the path."""
    from fluid.context.instructions import Skill

    long = "word " * 60
    a = Skill(name="alpha", description=long, path="/s/alpha/SKILL.md", scope="global")
    b = Skill(name="beta", description="Short one", path="/s/beta/SKILL.md", scope="global")
    lone = Skill(name="gamma", description="Elsewhere", path="/o/gamma/SKILL.md", scope="project")
    text = ha._delegated_skills_block([a, b, lone])
    lines = text.splitlines()
    assert "- gamma: Elsewhere (/o/gamma/SKILL.md)" in lines
    at = lines.index("In /s/<name>/SKILL.md:")
    assert lines[at + 1].startswith("- alpha: word") and lines[at + 1].endswith("…")
    assert len(lines[at + 1]) <= len("- alpha: ") + ha.DELEGATED_SKILL_SUMMARY_CHARS
    assert lines[at + 2] == "- beta: Short one"
    assert "/s/alpha/SKILL.md" not in text


def test_delegated_append_lists_every_skill_the_same_way_each_turn(tmp_path, _isolated_home):
    """Every fluid skill stays in "More skills", even one Claude Code also
    lists from its own skills folder, and the appended text is byte-identical
    across builds when nothing on disk changed, so the prompt cache holds."""
    project = tmp_path / "proj"
    for folder in (project / ".fluid" / "skills", _isolated_home / ".claude" / "skills"):
        (folder / "deploy").mkdir(parents=True)
        (folder / "deploy" / "SKILL.md").write_text(
            "---\nname: deploy\ndescription: Ship a build\n---\nbody", encoding="utf-8",
        )

    first = ha._delegated_append_text("APPEND TEXT", _preset_options(project), ToolRegistry())
    assert "- deploy: Ship a build (" in first
    assert ha._delegated_append_text("APPEND TEXT", _preset_options(project), ToolRegistry()) == first


# ─── Claude Code compactions become the chat's compaction card ──────────────


@pytest.mark.parametrize(("reason", "trigger"), [
    ("cli_auto_compact", "auto"), ("cli_manual_compact", "manual"),
])
def test_a_cli_compaction_becomes_the_compact_boundary_card(reason, trigger):
    from fluid.events.model import ContextCompaction

    from app.core.provider.events import SystemMessage

    adapter = ha.HarnessAdapter()
    [card] = adapter._translate(ContextCompaction(
        session_id="ses", turn_id="turn", tier=3, reason=reason,
        before_tokens=166_397, after_tokens=34_856,
    ))
    assert isinstance(card, SystemMessage)
    assert card.subtype == "compact_boundary"
    # The CLI's own boundary shape, which the chat's card reads; no summary.
    # No /context snapshot was seen, so the "after" count is labelled as the
    # history only (#1907).
    assert card.data == {"compact_metadata": {
        "trigger": trigger, "pre_tokens": 166_397, "post_tokens": 34_856,
        "post_tokens_basis": "history",
    }}


def test_a_cli_compaction_without_counts_or_trigger_claims_neither():
    from fluid.events.model import ContextCompaction

    [card] = ha.HarnessAdapter()._translate(ContextCompaction(
        session_id="ses", tier=3, reason="cli_compact",
    ))
    assert card.subtype == "compact_boundary"
    assert card.data == {"compact_metadata": {}}


@pytest.mark.parametrize("reason", ["trigger", "overflow", "image_consumed", ""])
def test_a_native_promotion_has_a_durable_card(reason):
    """The synthetic replay marker cannot replace an actual compaction record."""
    from fluid.events.model import ContextCompaction

    [card] = ha.HarnessAdapter()._translate(ContextCompaction(
        session_id="ses", tier=2, reason=reason, spans=[["a", "b", "digest"]],
    ))
    assert card.subtype == "compact_boundary"
    assert card.data == {"compact_metadata": {"trigger": "auto"}}


def test_a_pinned_window_mismatch_is_shown_on_the_session():
    """#754: a Claude Code setting overrode the window this chat pinned. The
    loop's diagnostic becomes a card; an unpinned difference and the
    restoration record stay audit-only."""
    from fluid.events.model import DelegatedDiagnostic

    adapter = ha.HarnessAdapter()

    def diagnostic(kind, **data):
        return DelegatedDiagnostic(session_id="s", turn_id="t", kind=kind,
                                   message="Claude Code is using a 200,000-token window",
                                   data=data)

    [card] = adapter._translate(diagnostic(
        "context_window_mismatch", expected=400_000, effective=200_000, pinned=True,
        source="env", cli_version="2.1.312", raw_max_tokens=200_000,
    ))
    assert card.subtype == "context_window_mismatch"
    assert card.data == {
        "content": "Claude Code is using a 200,000-token window",
        "expected": 400_000, "effective": 200_000, "source": "env", "cli_version": "2.1.312",
    }
    assert adapter._translate(diagnostic(
        "context_window_mismatch", expected=1_000_000, effective=200_000, pinned=False,
    )) == []
    assert adapter._translate(diagnostic(
        "compaction_restoration", complete=False, sections=[],
    )) == []


def test_an_agent_that_starts_fresh_is_shown_on_the_session():
    """An ACP agent could not reopen its saved conversation: the chat says
    the agent lost its earlier context, as a visible warning card."""
    from fluid.events.model import DelegatedDiagnostic

    adapter = ha.HarnessAdapter()
    [card] = adapter._translate(DelegatedDiagnostic(
        session_id="s", turn_id="t", kind="agent_context_reset",
        message="The agent could not reopen its earlier conversation, so it starts fresh"))
    assert card.subtype == "informational"
    assert card.data == {"content": "The agent could not reopen its earlier conversation, so it starts fresh",
                         "level": "warning"}


# ─── Search guidance follows what the leg can actually call ─────────────────

# Allow-only surfaces with Bash, Read and Edit (so the file-tool rule is
# written) and one search tool, under the bundled spelling or the bare one.
SEARCH_SURFACES = [
    ["Bash", "Read", "Edit", "mcp__fluid_bundled__Glob"],
    ["Bash", "Read", "Edit", "Glob"],
]


def assert_search_guidance_matches(prompt: str, served: set) -> None:
    """The "# Tool use" rule names exactly the search tools ``served`` holds,
    forbids shell search only where one of them covers it, and the prompt
    names no bundled search tool the bridge withholds."""
    import re

    rule = prompt.split("# Tool use on this session\n", 1)[1].split("\n# ", 1)[0]
    dedicated, _, rest = rule.partition("Keep Bash")
    named = {tool for tool in ("Glob", "Grep") if re.search(rf"\b{tool}\b", dedicated)}
    assert named == served, rule
    forbidden = rest.split("Do not", 1)[1].split("This holds", 1)[0]
    assert bool(re.search(r"\bfind\b", forbidden)) == ("Glob" in served), rule
    assert bool(re.search(r"\bgrep\b", forbidden)) == ("Grep" in served), rule
    for tool in {"Glob", "Grep"} - served:
        assert f"mcp__fluid_bundled__{tool}" not in prompt


@pytest.mark.asyncio
@pytest.mark.parametrize("surface", SEARCH_SURFACES)
async def test_search_guidance_names_only_what_the_claude_leg_can_call(
    monkeypatch, tmp_path, surface,
):
    """The CLI's deny list walls the bare names an allow-only surface does not
    tick, and the bridge reads that list against its own Glob and Grep, so
    ticking ``mcp__fluid_bundled__Glob`` serves no search tool at all and
    ticking ``Glob`` serves Glob alone. The prompt says the same."""
    from app.core import cli_tool_surface

    cli_tool_surface.reset_cli_tools()
    # A CLI that may lack its own search: the bundled copies register.
    monkeypatch.setattr(ha, "_cli_ships_search_tools", lambda: False)
    monkeypatch.setattr(ha, "_resolve_claude_cmd", lambda: [sys.executable, str(FAKE)])
    options = SessionOptions(
        model="fable", system_prompt="CUSTOM AGENT PROMPT", cwd=str(tmp_path),
        tool_allowlist=list(surface), extra={"session_mode": "code"},
    )
    adapter = ha.HarnessAdapter()
    await adapter.connect(options)
    try:
        engine = adapter.engine
        assert {"Glob", "Grep"} <= {s.name for s in engine.registry.list_tools(loaded_only=False)}
        served = {tool for tool in ("Glob", "Grep") if engine._bridge_tool_permitted(tool)}
        # Neither the CLI's own copy nor the bundled one is callable unless
        # its bare name is ticked: the deny list walls both.
        cli_denied = {tool for tool in ("Glob", "Grep") if tool in engine.disallowed_tools}
        assert served == {"Glob", "Grep"} - cli_denied
        assert served == ({"Glob"} if "Glob" in surface else set())
        assert_search_guidance_matches(engine.system, served)
    finally:
        await adapter.disconnect()
        cli_tool_surface.reset_cli_tools()


async def _custom_connect(monkeypatch, tmp_path, *, allow=None, deny=None, **extra):
    """A custom Claude code profile, connected the way the app connects it,
    on Windows (the CLI ships its own Glob and Grep)."""
    from app.core import cli_tool_surface

    cli_tool_surface.reset_cli_tools()
    monkeypatch.setattr(ha, "_cli_ships_search_tools", lambda: True)
    monkeypatch.setattr(ha, "_resolve_claude_cmd", lambda: [sys.executable, str(FAKE)])
    options = SessionOptions(
        model="fable", system_prompt="CUSTOM AGENT PROMPT", cwd=str(tmp_path),
        tool_allowlist=allow, disallowed_tools=deny,
        extra={"session_mode": "code", **extra},
    )
    adapter = ha.HarnessAdapter()
    await adapter.connect(options)
    return adapter


def _bash_denied(engine) -> bool:
    from app.core.tool_access import matches_any

    return matches_any("Bash", engine.disallowed_tools)


@pytest.mark.asyncio
@pytest.mark.parametrize("allow, deny, ruled", [
    (["PowerShell", "Read", "Edit", "Glob"], None, False),
    (["mcp__fluid_bundled__PowerShell", "Read", "Edit", "Glob"], None, False),
    (None, ["Bash*"], False),
    (["Bash", "Read", "Edit", "Glob"], None, True),
    (None, None, True),
])
async def test_custom_profile_file_rule_needs_bash_past_the_deny_list(
    monkeypatch, tmp_path, allow, deny, ruled,
):
    """The file rule says to keep Bash for builds and git. A surface that
    ticks only PowerShell (in either spelling), or a ``Bash*`` block that
    leaves PowerShell, keeps the CLI's Bash on the deny list, so a custom
    profile's compiled prompt must not carry it."""
    from app.core import cli_tool_surface
    from tests.test_harness_adapter import FILE_RULE_OPENING

    adapter = await _custom_connect(monkeypatch, tmp_path, allow=allow, deny=deny)
    try:
        engine = adapter.engine
        assert engine.system.startswith("CUSTOM AGENT PROMPT")
        assert _bash_denied(engine) is not ruled
        assert (FILE_RULE_OPENING in engine.system) is ruled
        assert "# Tool use on this session" in engine.system
    finally:
        await adapter.disconnect()
        cli_tool_surface.reset_cli_tools()


@pytest.mark.asyncio
@pytest.mark.parametrize("shell, gh", [
    ("mcp__fluid_bundled__Bash", False),
    ("Bash", True),
])
async def test_custom_profile_github_block_needs_bash_past_the_deny_list(
    monkeypatch, tmp_path, shell, gh,
):
    """The GitHub block says to use gh in Bash. The bundled spelling passes
    the surface predicate, but the CLI's bare Bash stays on its deny list."""
    from app.core import cli_tool_surface

    adapter = await _custom_connect(
        monkeypatch, tmp_path, allow=[shell, "Read", "Edit", "Glob"], github_connected=True,
    )
    try:
        engine = adapter.engine
        assert _bash_denied(engine) is not gh
        assert ("use it in Bash" in engine.system) is gh
        assert (ha.GITHUB_BLOCK in engine.system) is gh
    finally:
        await adapter.disconnect()
        cli_tool_surface.reset_cli_tools()


@pytest.mark.parametrize("deny, callable_", [
    (None, True),
    (["PowerShell"], True),
    (["Bash"], False),
    (["Bash*"], False),
    (["B?sh"], False),
    (["Bash(git push:*)"], False),
    (["*"], False),
])
def test_delegated_shell_callable_reads_the_deny_list_conservatively(deny, callable_):
    """Any deny entry whose tool part could match Bash counts, a scoped
    ``Bash(...)`` rule included."""
    options = SessionOptions(model="fable", disallowed_tools=deny, extra={"session_mode": "code"})
    assert ha._delegated_shell_callable(options, None) is callable_
