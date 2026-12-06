"""The prompt/description regression harness (Phase 4.2).

Guards the two drift classes the codebase has actually hit:
* prose referencing tools that do not exist in the session's surface
  (hallucinated-call bait), and
* the base prompt and tool descriptions drifting apart (the Bash
  "Git discipline" incident, PR #5).
"""

from __future__ import annotations

import re

from fluid.cli.prompt import BUILTIN_TOOL_NAMES, PromptProfile, compose_base_prompt, mentioned_tool_names
from fluid.config.loader import BUILTIN_DEFAULTS, deep_merge
from fluid.config.model import HarnessConfig
from fluid.tools.builtins import register_builtins
from fluid.tools.registry import ToolRegistry


def test_gated_profiles_never_leak_absent_tools() -> None:
    surfaces = [
        frozenset(),
        frozenset({"Read"}),
        frozenset({"Bash", "Read", "Grep"}),
        frozenset({"Edit", "Write", "Read"}),
        frozenset({"Task"}),
        frozenset({"Note"}),
        frozenset({"Ledger"}),
        frozenset({"WebFetch"}),
        frozenset({"WebSearch", "WebFetch"}),
        frozenset({"HistoryExpand", "HistorySearch", "ToolSearch"}),
        frozenset(BUILTIN_TOOL_NAMES) - {"Monitor"},
        frozenset(BUILTIN_TOOL_NAMES) - {"Ledger", "Note"},
    ]
    for surface in surfaces:
        for code_mode in (False, True):
            text = compose_base_prompt(
                PromptProfile(tools=surface, code_mode=code_mode, model="claude")
            )
            leaked = mentioned_tool_names(text) - surface
            assert not leaked, f"surface {sorted(surface)} leaked {sorted(leaked)}"


def test_gated_descriptions_never_leak_absent_tools() -> None:
    # The description refinement pass mirrors the base prompt's invariant:
    # a tool's description may reference another tool only when that tool is
    # in the session's permitted surface.
    from fluid.tools.builtins import _DESCRIBERS, refine_builtin_descriptions

    surfaces = [
        frozenset({"Read"}),
        frozenset({"Bash"}),
        frozenset({"Bash", "Read", "Grep"}),
        frozenset({"Edit", "Write"}),
        frozenset({"Grep", "Glob"}),
        frozenset({"WebSearch"}),
        frozenset({"WebFetch"}),
        frozenset({"HistorySearch"}),
        frozenset({"SessionSearch"}),
        frozenset({"Monitor"}),
        frozenset({"Task"}),
        frozenset({"Swarm"}),
        frozenset({"Task", "Swarm"}),
        frozenset(BUILTIN_TOOL_NAMES) - {"Swarm"},
        frozenset(BUILTIN_TOOL_NAMES) - {"Read"},
        frozenset(BUILTIN_TOOL_NAMES) - {"Bash", "Monitor"},
        frozenset(BUILTIN_TOOL_NAMES),
    ]
    for surface in surfaces:
        registry = ToolRegistry()
        register_builtins(registry)
        refine_builtin_descriptions(registry, allowed=sorted(surface))
        for spec in registry.list_tools(loaded_only=False):
            if spec.name not in _DESCRIBERS or spec.name not in surface:
                continue
            leaked = mentioned_tool_names(spec.description) - surface
            assert not leaked, (
                f"{spec.name} with surface {sorted(surface)} "
                f"leaked {sorted(leaked)}"
            )


# Recommendation phrasings that would turn a configured maximum into a goal.
_TARGET_PHRASES = re.compile(
    r"\b(?:up to|aim for|as many as|use|spin up|launch|start|run|recommended?)"
    r"\s+(?:up to\s+)?\d",
    re.IGNORECASE,
)


def test_delegation_limits_read_as_ceilings_not_targets() -> None:
    """Issue #1606: stating the real limits must not invite 64-worker plans.

    Sizing comes from the work, the maxima are ceilings, and the typical
    ranges stay far below them so no number near the ceiling becomes an
    anchor.
    """
    from fluid.tools.builtins import swarm, task
    from fluid.tools.fragments import DELEGATION_SIZING, SWARM_ROUTING

    sizing_rules = (
        "one worker per genuinely independent unit of work",
        "Prefer fewer, larger assignments over many tiny ones",
        "shares files or needs sequential decisions in one assignment",
        "do it yourself or use one worker",
        "Typical sizes:",
        "safety ceilings, not targets",
        "never add workers to approach them",
    )
    for rule in sizing_rules:
        assert rule in DELEGATION_SIZING
    assert DELEGATION_SIZING in SWARM_ROUTING
    assert "Coverage comes from what each task includes" in SWARM_ROUTING
    # Every Task surface carries the sizing rules, with or without Swarm.
    for surface in (frozenset({"Task"}), frozenset({"Task", "Swarm"})):
        assert DELEGATION_SIZING in task.describe(surface)
    swarm_text = swarm.describe(frozenset({"Task", "Swarm"}))
    assert DELEGATION_SIZING not in swarm_text
    assert "delegation rules in the system prompt (or Task" in swarm_text
    assert (swarm_text + task.describe(frozenset({"Task", "Swarm"}))).count(DELEGATION_SIZING) == 1
    assert "at most 64 tasks; that is a ceiling, not a target" in swarm_text

    # Ranges are spelled out and stay far below every maximum: no digits
    # in the shared routing text beyond the "3+" Swarm threshold.
    assert re.findall(r"\d+", SWARM_ROUTING) == ["3"]
    assert re.search(r"\b(?:twenty|thirty|forty|fifty|sixty)", SWARM_ROUTING, re.I) is None
    for text in (SWARM_ROUTING, swarm_text, task.describe(frozenset({"Task"}))):
        assert _TARGET_PHRASES.search(text) is None, _TARGET_PHRASES.search(text)
    # The only "64" a model sees in Swarm's prose is the ceiling sentence.
    assert swarm_text.count("64") == 1


def test_code_mode_addendum_never_leaks_absent_tools() -> None:
    """The addendum names concrete tools now, so it is gated like every other
    prompt section — a name only appears when the session can call it."""
    from fluid.cli.prompt import CODE_MODE_TOOL_NAMES, compose_code_mode_addendum

    code_mode_surface = set(CODE_MODE_TOOL_NAMES)
    surfaces = [
        frozenset(),
        frozenset({"Read"}),
        frozenset({"Bash", "Read", "Grep"}),
        frozenset({"Edit", "Write", "Read"}),
        frozenset({"Glob"}),
        frozenset(BUILTIN_TOOL_NAMES),
    ]
    for surface in surfaces:
        text = compose_code_mode_addendum(surface)
        leaked = mentioned_tool_names(text) - surface - code_mode_surface
        assert not leaked, f"surface {sorted(surface)} leaked {sorted(leaked)}"


# ─── the delegated ``claude`` leg ────────────────────────────────────────────


def _delegated_config(tmp_path, **overrides):
    return HarnessConfig.from_dict(
        deep_merge(BUILTIN_DEFAULTS, {
            "cwd": str(tmp_path),
            "default_provider": "claude",
            "continual": True,
            "code_mode": True,
            "skills_dir": str(tmp_path / "skills"),
            **overrides,
        })
    )


async def _bridge_listing(engine) -> set[str]:
    """The tool names the bundled bridge would announce for ``engine``."""
    from fluid.tools.mcp.bundled_server import _answer

    listed = await _answer(
        engine.registry, engine.ctx, {"op": "list"},
        tool_filter=engine._bridge_tool_permitted,
    )
    return {t["name"] for t in listed["tools"]}


async def test_delegated_prompt_names_only_tools_the_cli_can_reach(tmp_path):
    """PRM-1: the prompt the ``claude`` leg ships names no tool the bundled
    bridge does not list, and tells the model about the MCP prefix."""
    from fluid.cli.config import make_engine, resolved_prompt
    from fluid.cli.prompt import DELEGATED_TOOL_PREFIX, NATIVE_ONLY_TOOL_NAMES
    from fluid.store.jsonl import JsonlStore

    config = _delegated_config(tmp_path)
    engine = make_engine(config, JsonlStore(tmp_path / "store"), provider_name="claude")
    try:
        listed = await _bridge_listing(engine)
        text = engine.system
    finally:
        await engine.aclose()
    assert text == resolved_prompt(config, provider_name="claude").text
    mentioned = mentioned_tool_names(text)
    assert mentioned <= listed, sorted(mentioned - listed)
    assert not mentioned & set(NATIVE_ONLY_TOOL_NAMES)
    assert DELEGATED_TOOL_PREFIX in text
    # The native prompt for the same config still names the recall tools.
    native = resolved_prompt(config, provider_name="anthropic").text
    assert "HistoryExpand" in native and DELEGATED_TOOL_PREFIX not in native


def test_delegated_prompt_drops_the_code_mode_addendum(tmp_path, capsys):
    """PRM-2: ``--continual`` implies code mode, but the delegated engine has
    no run_python; the addendum stays out and the user is told."""
    from fluid.cli.config import code_mode_unavailable, resolved_prompt
    from fluid.cli.prompt import code_mode_addendum

    config = _delegated_config(tmp_path)
    assert code_mode_addendum(config, provider_name="anthropic") is not None
    assert code_mode_addendum(config, provider_name="claude") is None
    text = resolved_prompt(config, provider_name="claude").text
    assert "run_python" not in text and "# Code mode" not in text
    assert "run_python" in resolved_prompt(config, provider_name="anthropic").text
    assert code_mode_unavailable(config, "claude")
    assert code_mode_unavailable(config, "anthropic") is None
    off = _delegated_config(tmp_path, code_mode=False, continual=False)
    assert code_mode_unavailable(off, "claude") is None


# ─── Batch 8: the prompt says what the code enforces ─────────────────────────


def test_unwired_capabilities_drop_their_prose(tmp_path) -> None:
    """PRM-9: a session whose store cannot search drops SessionSearch from
    the schema; the prompt drops the paragraph the same way. Same for the
    Task and Monitor dispatchers when no host is attached."""
    from fluid.cli.config import make_engine, resolved_prompt, wired_capabilities
    from fluid.cli.prompt import TOOL_CAPABILITIES
    from fluid.store.base import MemoryStore
    from fluid.store.jsonl import JsonlStore

    config = HarnessConfig.from_dict(deep_merge(BUILTIN_DEFAULTS, {"cwd": str(tmp_path)}))
    none = resolved_prompt(config, wired=frozenset()).text
    assert not mentioned_tool_names(none) & set(TOOL_CAPABILITIES)
    full = resolved_prompt(config).text
    assert {"SessionSearch", "Task", "Monitor", "HistoryExpand"} <= mentioned_tool_names(full)

    memory_only = wired_capabilities(config, MemoryStore(), background_host=False)
    assert "session_search" not in memory_only and "task_dispatch" not in memory_only
    searchable = wired_capabilities(config, JsonlStore(tmp_path / "store"))
    assert {"session_search", "session_view", "task_dispatch", "monitor_spawn"} <= searchable

    engine = make_engine(config, MemoryStore(), provider=object(), background_host=False)
    mentioned = mentioned_tool_names(engine.system)
    assert not mentioned & {"SessionSearch", "SessionView", "Task", "Monitor"}
    assert "HistoryExpand" in mentioned  # the native loop wires recall itself
    # The delegated leg never gets the native-wired set.
    assert "history_recall" not in wired_capabilities(config, MemoryStore(), provider_name="claude")


def test_mounted_builtin_tools_reads_a_tool_context_extras_mapping() -> None:
    """One derivation of "what this leg mounts", so the prompt block and the
    context breakdown cannot disagree. They did: a host that never injected
    ``agent_message`` still advertised SendMessage and ListAgents in the
    prompt and billed 546 + 245 tokens for them, while the engine withheld
    both from every surface the model could call."""
    from fluid.cli.prompt import BUILTIN_TOOL_NAMES, mounted_builtin_tools

    extras = {"monitor_spawn": object()}
    mounted = mounted_builtin_tools(BUILTIN_TOOL_NAMES, extras)
    assert "SendMessage" not in mounted and "ListAgents" not in mounted
    assert {"Monitor"} <= mounted
    # Capability-free builtins are always mounted.
    assert {"Read", "Grep", "Glob"} <= mounted
    # Bare keys work too, and no extras at all leaves only the free ones.
    assert mounted == mounted_builtin_tools(BUILTIN_TOOL_NAMES, set(extras))
    assert not mounted_builtin_tools(BUILTIN_TOOL_NAMES, None) & {"Monitor", "Task"}


def test_the_peer_message_block_follows_the_mounted_surface(tmp_path) -> None:
    """gpt-6-astra imported SendMessage in 3 of 3 sessions on a host that had
    no agent messaging, because the prompt described how peer messages arrive.
    The block rides on the tool being mounted, not on the tool existing."""
    from fluid.cli.config import resolved_prompt
    from fluid.cli.prompt import BUILTIN_TOOL_NAMES, mounted_builtin_tools

    config = HarnessConfig.from_dict(
        deep_merge(BUILTIN_DEFAULTS, {"cwd": str(tmp_path)})
    )
    wired = frozenset(
        mounted_builtin_tools(BUILTIN_TOOL_NAMES, ())  # nothing injected
    )
    assert "SendMessage" not in wired
    without = resolved_prompt(config, wired=frozenset()).text
    assert "SendMessage" not in without and "ListAgents" not in without
    with_messaging = resolved_prompt(
        config, wired=frozenset({"agent_message", "agent_roster"})
    ).text
    assert "SendMessage" in with_messaging
