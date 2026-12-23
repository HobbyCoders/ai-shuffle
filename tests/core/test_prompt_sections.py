"""The app-authored prompt sections: size, one owner per rule, and no tool named
that the leg does not offer. Text comes from the real host compile
(``scripts/measure_prompt_catalog.py``)."""
from __future__ import annotations

import collections
import re

import pytest

from app.core.provider import harness_adapter as ha
from scripts.measure_prompt_catalog import compile_fixture, measure_worker_sections

# Characters on the fixed owner/code fixture, tightened in Dec 2026 from native
# 23,087 / delegated 20,913, worker role 2,712 and checkout receipt 1,240. Each
# ceiling is the new size plus a small allowance: a new rule earns its place by
# changing behaviour, and replaces or shortens another.
SYSTEM_CEILINGS = {"native": 17_000, "claude": 17_000, "antigravity": 13_550}
WORKER_CEILINGS = {"subagent_role": 2_050, "checkout_receipt": 710}


def _prefix(leg: str) -> str:
    """Everything the leg pays for on every request that this app writes: the
    system text plus the docs of its always-loaded tools."""
    compiled, _full, specs = compile_fixture(leg=leg)
    if leg == "native":  # the tool docs are sections of the compiled prompt
        return compiled.text
    from app.core.provider.fluid_tool_bridge import delegated_bridge_deferred

    deferred = delegated_bridge_deferred() or (lambda _name: False)
    docs = [
        text for spec in specs if not deferred(spec.name)
        for text in (spec.description, *(
            prop.get("description", "")
            for prop in (spec.input_schema.get("properties") or {}).values()))
    ]
    assert docs
    return "\n\n".join((compiled.text, *docs))


def _system(leg: str):
    compiled, _full, specs = compile_fixture(leg=leg)
    text = ("\n\n".join(s.text for s in compiled.sections if s.kind != "tools")
            if leg == "native" else compiled.text)
    return text, specs


@pytest.mark.parametrize("leg", ["native", "claude", "antigravity"])
def test_sections_stay_within_budget(leg):
    text, _ = _system(leg)
    assert len(text) <= SYSTEM_CEILINGS[leg]


def test_worker_sections_stay_within_budget():
    sizes = measure_worker_sections()
    for name, ceiling in WORKER_CEILINGS.items():
        assert sizes[name] <= ceiling, sizes


@pytest.mark.parametrize("leg", ["native", "claude", "antigravity"])
def test_each_rule_is_stated_once(leg):
    """A rule restated in a second section is paid for on every model call:
    no clause of 40+ characters repeats, and rules that used to live in
    several sections have one."""
    text, _ = _system(leg)
    clauses = collections.Counter(
        re.sub(r"\s+", " ", clause).strip()
        for clause in re.split(r"(?<=[.;:!?])\s+|\n", text)
    )
    assert [c for c, n in clauses.items() if n > 1 and len(c) >= 40] == []
    for rule in ("git worktree remove", "credential file", "CI waits", "do not sleep, poll"):
        assert text.count(rule) == 1, rule


@pytest.mark.parametrize("leg", ["native", "claude", "antigravity"])
def test_no_paragraph_appears_twice_in_the_rendered_prefix(leg):
    """System text and always-loaded tool docs together: a paragraph of over
    100 characters is sent once, whichever block or description owns it."""
    paragraphs = collections.Counter(
        re.sub(r"\s+", " ", part).strip() for part in re.split(r"\n\s*\n", _prefix(leg))
    )
    assert [p for p, n in paragraphs.items() if n > 1 and len(p) > 100] == []


@pytest.mark.parametrize("leg", ["native", "claude", "antigravity"])
def test_every_tool_the_prompt_names_is_offered(leg):
    text, specs = _system(leg)
    offered = {spec.name.rsplit("__", 1)[-1] for spec in specs}
    # The agents' own tools (Claude Code's file tools, Bash, Skill, ToolSearch),
    # code mode's four, and the CLI name the app says is not available.
    own = {"Read", "Edit", "Write", "NotebookEdit", "Bash", "ToolSearch", "PushNotification",
           "run_python", "list_tools", "search_tools", "read_tool_docs"}
    known = {spec.name.rsplit("__", 1)[-1] for each in ("native", "claude")
             for spec in _system(each)[1]}
    # Word-shaped names only count in CamelCase or as listed below, so ordinary
    # words such as "Read", "Note" or "Skill" at a sentence start do not.
    camel = {n for n in known if re.search(r"[a-z][A-Z]", n)}
    plain = {"Task", "Swarm", "Monitor", "Remember", "Recall", "Plan", "Glob", "Grep", "Ledger"}
    named = {n for n in camel | plain if re.search(rf"(?<!\w){n}\b", text)}
    # The peer block names every way another agent may write to this one.
    senders = {"SendMessage", "MessageSession", "StartSession", "HandOffSession"}
    assert named - own - senders <= offered, sorted(named - own - senders - offered)
    exact = set(re.findall(r"mcp__fluid_bundled__[\w-]+", text))
    assert exact <= {ha._BUNDLED_CLI_PREFIX + spec.name for spec in specs}
    if leg != "native":
        # A short name is only callable through the list of exact names.
        for tool in ("Task", "Monitor", "Plan", "Recall", "SessionSearch"):
            assert len(re.findall(rf"{ha._bundled_cli_name(tool)}\b", text)) == 1, tool


@pytest.mark.parametrize("leg", ["native", "claude", "antigravity"])
def test_sections_run_from_safety_to_tools_to_workflow(leg):
    text, _ = _system(leg)
    order = ["## Messages from other agents", "# Safety"]
    if leg != "native":  # native tool docs close the prompt ("# Code mode", "# Tools")
        order.append("# App tools on this session")
    order += ["# Subagent delegation", "# Background work", "# Durable memory", "# Verification"]
    if leg == "native":
        order.append("# Code mode")
    positions = [text.index(heading) for heading in order]
    assert positions == sorted(positions), dict(zip(order, positions))


def test_junction_rule_only_on_a_windows_worker(monkeypatch):
    for windows in (True, False):
        monkeypatch.setattr(ha, "_windows_worktree_junctions", lambda windows=windows: windows)
        for leg in ("native", "claude", "antigravity"):
            text, _ = _system(leg)
            assert text.count(ha.WINDOWS_WORKTREE_RULE) == int(windows), leg
            assert "never `git worktree remove` or `rm -rf` one" in text


def test_a_worker_reads_its_role_before_the_rules(monkeypatch):
    from app.core import task_dispatch

    monkeypatch.setattr(
        task_dispatch, "subagent_system_prompt",
        lambda session_id, *, task_available=True: "# Subagent context\nROLE",
    )
    for leg in ("native", "claude", "antigravity"):
        text, _ = _system(leg)
        assert text.count("# Subagent context\nROLE") == 1
        assert text.index("# Subagent context") < text.index("# Safety")
