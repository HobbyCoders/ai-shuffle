"""What each engine path is told about its own capabilities (``PromptPlan``).

Presence tests over the real host compile (the offline fixture in
``scripts/measure_prompt_catalog.py``): which notes each path and profile
shape gets and which it must not, never the full text. Then the per-section
guard: a failing step costs its own section, not the whole prompt.
"""
from __future__ import annotations

import logging
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from fluid.context.time_awareness import RELATIVE_TIME_RULE

from app.core.provider import harness_adapter as ha
from app.core.provider.types import SessionOptions
from scripts.measure_prompt_catalog import compile_fixture

FILE_RULE = "Use Claude Code's dedicated tools for file work"
GITHUB = "# GitHub"
SEARCH_THROUGH_BASH = "through Bash"
BACKGROUND_BASH = "Bash cannot run in the background"


def _text(**kwargs) -> str:
    # Antigravity's GitHub block also needs a git checkout; /fixture is none.
    with patch("app.core.environment._is_git_repo", return_value=True):
        compiled, _full, _specs = compile_fixture(**kwargs)
    return compiled.text


@pytest.mark.parametrize("leg,full_system,deny,present,absent", [
    # Native: Fluid's own Bash; the claude-only file rule never rides it.
    ("native", False, None, [GITHUB], [FILE_RULE, BACKGROUND_BASH]),
    # Claude Code, preset-shape and whole-system profiles.
    ("claude", False, None, [FILE_RULE, GITHUB, BACKGROUND_BASH], []),
    ("claude", True, None, [FILE_RULE, GITHUB, BACKGROUND_BASH], []),
    # Walling PowerShell leaves the CLI's Bash.
    ("claude", False, ["PowerShell"], [FILE_RULE, GITHUB], []),
    # Bash walled: nothing tells the model to use it (#1811).
    ("claude", False, ["Bash"], [],
     [FILE_RULE, GITHUB, SEARCH_THROUGH_BASH, BACKGROUND_BASH]),
    ("claude", True, ["Bash(git push:*)"], [], [FILE_RULE, GITHUB, BACKGROUND_BASH]),
    # Antigravity: its ``execute`` kind is Bash, gated the same way (#1811).
    ("antigravity", False, None, [GITHUB], [FILE_RULE]),
    ("antigravity", True, None, [GITHUB], [FILE_RULE]),
    ("antigravity", False, ["Bash"], [], [GITHUB, FILE_RULE]),
    ("antigravity", False, ["Bash(git push:*)"], [], [GITHUB]),
])
def test_notes_follow_what_the_path_can_call(leg, full_system, deny, present, absent):
    text = _text(leg=leg, full_system=full_system, disallowed_tools=deny)
    for note in present:
        assert note in text, f"{leg}: missing {note!r}"
    for note in absent:
        assert note not in text, f"{leg}: unexpected {note!r}"


@pytest.mark.parametrize("leg,shell_line", [("native", True), ("claude", False)])
def test_only_the_native_path_names_fluids_shell(leg, shell_line):
    """The claude CLI's Bash is its own, and its own environment block names
    it; a Fluid ``Shell:`` line beside it could name another shell."""
    from fluid.context import compiler

    seen = []
    real = compiler.compile_prompt

    def spy(inputs):
        seen.append(inputs.describe_shell)
        return real(inputs)

    with patch.object(compiler, "compile_prompt", spy):
        compile_fixture(leg=leg)
    assert seen == [shell_line]


@pytest.mark.parametrize("describe_shell", [True, False])
def test_environment_section_shell_line_is_optional_and_time_rule_is_not(tmp_path, describe_shell):
    from fluid.context.compiler import PromptInputs, compile_prompt

    compiled = compile_prompt(PromptInputs(
        cwd=tmp_path, describe_shell=describe_shell, include_global_instructions=False,
        include_project_instructions=False, include_skills=False, include_agents=False,
        include_plugins=False,
    ))
    env = compiled.of_kind("environment")[0].text
    assert ("\nShell: " in env) is describe_shell
    assert RELATIVE_TIME_RULE in env


def test_plan_per_leg():
    assert ha.PromptPlan.for_leg("native") == ha.PromptPlan(
        leg="native", shell=True, shell_line=True, turn_env_note=False)
    for leg in ("claude", "antigravity"):
        plan = ha.PromptPlan.for_leg(leg)
        assert (plan.shell_line, plan.turn_env_note) == (False, True)
    native = ha.PromptPlan.for_leg(
        "native", SessionOptions(model="m"), None, frozenset({"Read"}))
    assert native.shell is False


def test_delegated_shell_needs_the_bare_name_on_the_surface():
    """The policy judges the agent's bare Bash: a bundled spelling alone
    leaves it refused, though the bridge predicate would accept it."""
    bundled = SessionOptions(model="m", tool_allowlist=["mcp__fluid_bundled__Bash", "Read"])
    bare = SessionOptions(model="m", tool_allowlist=["Bash", "Read"])
    assert ha._delegated_shell_callable(bare, None) is True
    assert ha._delegated_shell_callable(bundled, None) is False


def _adapter(tmp_path, *, kind=None, delegated=False, rule_in_prompt=False, one_shot=False):
    adapter = ha.HarnessAdapter()
    adapter._options = SessionOptions(
        cwd=str(tmp_path), model="fake-model", extra={"one_shot": True} if one_shot else {})
    adapter._is_delegated = delegated
    adapter._provider_kind = kind
    adapter._time_rule_in_prompt = rule_in_prompt
    adapter._time_context = lambda source="user": {"zone": "America/New_York"}
    return adapter


@pytest.mark.parametrize("rule_in_prompt", [False, True])
def test_antigravity_turn_note_carries_the_time_rule(tmp_path, rule_in_prompt):
    """#1764: the append has no environment section, so the per-turn note
    carries the clock and the rule unless the profile's text already does."""
    adapter = _adapter(tmp_path, kind=ha._ANTIGRAVITY_KIND, rule_in_prompt=rule_in_prompt)
    note = adapter._env_note()
    assert "Current time:" in note and "America/New_York" in note
    assert (RELATIVE_TIME_RULE in note) is not rule_in_prompt
    ctx = SimpleNamespace(extra={})
    adapter._with_away_hook(ctx)
    assert ctx.extra["time_rule_in_prefix"] is rule_in_prompt


def test_native_turn_note_is_the_loops_own(tmp_path):
    adapter = _adapter(tmp_path, kind="native")
    assert adapter._env_note() is None
    ctx = SimpleNamespace(extra={})
    adapter._with_away_hook(ctx)
    assert ctx.extra["time_rule_in_prefix"] is True


@pytest.mark.parametrize("kind,delegated", [(ha._ANTIGRAVITY_KIND, False), (None, True)])
def test_one_shot_gets_no_turn_note_on_either_external_path(tmp_path, kind, delegated):
    adapter = _adapter(tmp_path, kind=kind, delegated=delegated, one_shot=True)
    assert adapter._turn_context_note() is None


# --- per-section guard ------------------------------------------------------


def test_compiler_keeps_other_sections_when_one_step_fails(tmp_path):
    from fluid.context import compiler

    def broken(*_a, **_k):
        raise ValueError("bad AGENTS.md\n" + "x" * 500)

    with patch.object(compiler, "build_instruction_blocks", broken), \
            patch.object(compiler, "environment_block", side_effect=OSError("no uname")):
        compiled = compiler.compile_prompt(compiler.PromptInputs(
            base="BASE", cwd=tmp_path, include_skills=False, include_agents=False,
            include_plugins=False, worker="Worker: example"))
    kinds = [s.kind for s in compiled.sections]
    assert kinds == ["base", "environment"]
    env = compiled.of_kind("environment")[0].text
    assert RELATIVE_TIME_RULE in env and "Worker: example" in env
    names = [name for name, _ in compiled.degraded]
    assert names == ["instructions", "environment"]
    reason = dict(compiled.degraded)["instructions"]
    assert reason.startswith("ValueError: bad AGENTS.md") and "\n" not in reason
    assert len(reason) <= compiler.DEGRADED_REASON_CHARS


def test_degraded_list_is_bounded():
    from fluid.context.compiler import DEGRADED_MAX, degrade

    degraded: list = []
    for i in range(DEGRADED_MAX + 5):
        degrade(degraded, f"s{i}", RuntimeError("boom"))
    assert len(degraded) == DEGRADED_MAX


@pytest.mark.parametrize("leg", ["native", "claude", "antigravity"])
def test_a_failing_guidance_step_does_not_drop_the_prompt(leg, caplog):
    """Before, one raising step dropped every section for the raw profile."""
    with patch.object(ha, "_app_guidance_blocks", side_effect=RuntimeError("guidance broke")), \
            caplog.at_level(logging.WARNING, logger=ha.logger.name):
        compiled, _full, _specs = compile_fixture(leg=leg)
    text = compiled.text
    assert "You are a coding assistant." in text
    assert ha.PEER_MESSAGE_BLOCK in text
    assert GITHUB not in text
    if leg != "antigravity":
        assert "# Environment" in text
    if leg == "native":
        assert ("guidance", "RuntimeError: guidance broke") in compiled.degraded
    warnings = [r for r in caplog.records if "guidance broke" in r.getMessage()]
    assert len(warnings) == 1
