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


@pytest.mark.parametrize("deny,named,absent,verbs", [
    (["Write"], "Edit and NotebookEdit", ["Write"], "read, search or edit"),
    (["NotebookEdit"], "Edit and Write", ["NotebookEdit"], "read, search or edit"),
    (["Write", "NotebookEdit"], "and Edit", ["Write", "NotebookEdit"], "read, search or edit"),
    (["Edit", "Write", "NotebookEdit"], None, ["Edit", "Write", "NotebookEdit"], "read or search"),
    # A rule for some paths leaves the tool.
    (["Write(secrets/*)"], "Edit, Write and NotebookEdit", [], "read, search or edit"),
])
def test_the_file_rule_names_only_tools_the_session_can_call(deny, named, absent, verbs):
    text = _text(leg="claude", disallowed_tools=deny)
    rule = next(line for line in text.splitlines() if line.startswith(FILE_RULE))
    tools, _, rest = rule.partition(" Keep Bash for ")
    assert "Read" in tools and (named is None or named in tools)
    assert not [name for name in absent if name in rule]
    assert f"Do not {verbs} files through Bash (cat, " in rest


@pytest.mark.parametrize("deny", [["Read"], ["Read", "Edit", "Write"]])
def test_no_file_rule_without_the_file_tools(deny):
    assert FILE_RULE not in _text(leg="claude", disallowed_tools=deny)


@pytest.mark.parametrize("leg", ["native", "claude", "antigravity"])
@pytest.mark.parametrize("deny,monitor", [
    (None, True), (["Task", "Swarm"], True), (["Monitor"], False), (["Monitor", "Task", "Swarm"], False),
])
def test_exactly_one_ci_waiting_rule(leg, deny, monitor):
    """The owner's rendered prompt: CI waits go to Monitor where the session
    has it, and otherwise the GitHub section says not to wait. Never both."""
    text = _text(leg=leg, disallowed_tools=deny)
    rules = (text.count("CI waits belong in Monitor"), text.count("CI takes minutes; never wait for it in Bash"))
    assert rules == ((1, 0) if monitor else (0, 1))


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


def test_antigravity_turn_note_carries_the_time_rule(tmp_path):
    """#1764: the append has no environment section, so the per-turn note
    carries the clock and the rule. Connect never counts the profile's own
    text as sent: a resumed ACP session got no append."""
    adapter = _adapter(tmp_path, kind=ha._ANTIGRAVITY_KIND)
    note = adapter._env_note()
    assert "Current time:" in note and "America/New_York" in note
    assert RELATIVE_TIME_RULE in note
    ctx = SimpleNamespace(extra={})
    adapter._with_away_hook(ctx)
    assert ctx.extra["time_rule_in_prefix"] is False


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


def test_antigravity_skills_survive_a_failing_instruction_import(tmp_path, caplog):
    """One bad AGENTS.md import costs the instructions, not the skills, and is
    reported in the append's single degraded line."""
    options = SessionOptions(cwd=str(tmp_path), model="m")
    with patch.object(ha, "_delegated_instructions_block", side_effect=RuntimeError("no such user")), \
            patch.object(ha, "_delegated_fluid_skills_block", return_value="SKILLS-BLOCK"), \
            caplog.at_level(logging.WARNING, logger=ha.logger.name):
        text = ha._delegated_append_text(None, options, None)
    assert "SKILLS-BLOCK" in text
    warnings = [r.getMessage() for r in caplog.records if "no such user" in r.getMessage()]
    assert len(warnings) == 1 and "instructions (RuntimeError: no such user)" in warnings[0]


def test_claude_skills_index_lists_skills_when_plugin_discovery_fails(tmp_path):
    """As the compiler does: plugins fail, the other skills are still listed."""
    from fluid.context import plugins

    skill = tmp_path / ".fluid" / "skills" / "deploy"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("---\nname: deploy\ndescription: Ship it.\n---\nBody\n")
    options = SessionOptions(cwd=str(tmp_path), model="m", setting_sources=["project", "user"])
    with patch.object(plugins, "discover_plugins", side_effect=PermissionError("denied")):
        text = ha._delegated_skills_index(options)
    assert text and "deploy" in text


@pytest.mark.parametrize("rendered", [None, RuntimeError("discovery broke")])
def test_claude_path_never_keeps_the_native_skills_section(rendered):
    """Nothing rendered for Claude Code (or a failure) drops the section: the
    compiler's list names a Skill call Claude Code cannot serve."""
    from dataclasses import replace

    from fluid.context import compiler

    real = compiler.compile_prompt

    def with_native_skills(inputs):
        out = real(inputs)
        section = compiler.PromptSection(kind="skills", text="# Skills\n- native-only: use Skill")
        return replace(out, sections=(*out.sections, section))

    side = {"side_effect": rendered} if isinstance(rendered, Exception) else {"return_value": rendered}
    with patch.object(ha, "_delegated_skills_index", **side), \
            patch.object(compiler, "compile_prompt", with_native_skills):
        compiled, _full, _specs = compile_fixture(leg="claude")
        assert "native-only" not in compiled.text
    # Control: a rendered list replaces the native one.
    with patch.object(ha, "_delegated_skills_index", return_value="# Skills\n- deploy: Read it"), \
            patch.object(compiler, "compile_prompt", with_native_skills):
        compiled, _full, _specs = compile_fixture(leg="claude")
    assert "deploy: Read it" in compiled.text and "native-only" not in compiled.text
