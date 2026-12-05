"""The prompt text an unattended one-shot run gets, and what an attended
session keeps exactly as before."""
import io
import sys

import pytest

from fluid.cli import __main__ as cli_main
from fluid.cli.__main__ import run_once
from fluid.cli.prompt import (
    _FULL_TOOLSET,
    DEFAULT_BASE_PROMPT,
    UNATTENDED_DEFERRED_TOOLS,
    PromptProfile,
    compose_base_prompt,
)
from fluid.context.steering import NOTICE_OPEN, STEER_OPEN
from fluid.store.base import MemoryStore
from fluid.tools.builtins import monitor
from tests.unit.test_tool_loop import ScriptedProvider, _text
from tests.unit.test_unattended_surface import _config

VERIFY = "test with inputs other than the example given"
BUDGET = "There is no token or time budget beyond what the task itself states"
FOREGROUND = "Run builds, downloads, installs and test suites as foreground Bash"
RUN_SURFACE = _FULL_TOOLSET - UNATTENDED_DEFERRED_TOOLS
RUN_DEFERRED = _FULL_TOOLSET & UNATTENDED_DEFERRED_TOOLS


def _unattended(model: str, tools=RUN_SURFACE, deferred=RUN_DEFERRED) -> str:
    """The base prompt a stock unattended run composes (tools minus deferred)."""
    return compose_base_prompt(PromptProfile(
        tools=tools, deferred=deferred, model=model, attended=False))


def test_attended_prompt_carries_none_of_the_unattended_text() -> None:
    assert compose_base_prompt(PromptProfile(model="claude")) == DEFAULT_BASE_PROMPT
    for line in (VERIFY, BUDGET, FOREGROUND):
        assert line not in DEFAULT_BASE_PROMPT
    assert STEER_OPEN in DEFAULT_BASE_PROMPT
    assert "## Mid-turn interjections" in DEFAULT_BASE_PROMPT


# Claude-family models get no ACT/DISCIPLINE guidance blocks; the verification
# rule sits in a section every family gets.
@pytest.mark.parametrize("model", ["claude-haiku-4-5", "gpt-6-luna"])
def test_unattended_prompt_verifies_keeps_going_and_runs_builds_in_the_foreground(model) -> None:
    text = _unattended(model)
    for line in (VERIFY, BUDGET, FOREGROUND):
        assert text.count(line) == 1
    assert "use Monitor and keep working while it runs" not in text
    # Nobody can interject; background completions still arrive as notices.
    assert STEER_OPEN not in text
    assert NOTICE_OPEN in text
    # Parking stays possible for work that does outlast a Bash call.
    from fluid.tools.fragments import END_TURN_ON_BACKGROUND

    assert END_TURN_ON_BACKGROUND in text
    # The four existing unattended sentences survive.
    for kept in ("take the more reversible one", "never ask in prose instead",
                 "install it inside the checkout or a temporary directory first",
                 "never end a turn to wait for a decision"):
        assert kept in text


def test_unattended_prompt_drops_text_that_answers_a_person() -> None:
    text = _unattended("claude", tools=_FULL_TOOLSET, deferred=frozenset())
    for gone in ("Division of labor", "Forget a saved fact only when the user",
                 "before asking them to repeat themselves"):
        assert gone in DEFAULT_BASE_PROMPT
        assert gone not in text


def test_unattended_prompt_is_no_larger_than_attended() -> None:
    full = _unattended("claude", tools=_FULL_TOOLSET, deferred=frozenset())
    assert len(full) <= len(DEFAULT_BASE_PROMPT)
    assert len(_unattended("claude")) < len(DEFAULT_BASE_PROMPT)


def _section(text: str, header: str) -> str:
    start = text.index(header)
    end = text.find("\n## ", start + 1)
    return text[start:] if end == -1 else text[start:end]


async def test_unattended_run_keeps_the_peer_message_authority_rule(tmp_path, monkeypatch):
    """SendMessage starts deferred, but a worker the run starts can still
    message it; the rule that such a message is not the owner's stays."""
    monkeypatch.setattr(sys, "stdin", io.StringIO())
    request = await _first_request(tmp_path)
    assert "SendMessage" not in {t["name"] for t in request.tools}
    system = request.system if isinstance(request.system, str) else "\n".join(
        str(b.get("text", "")) for b in request.system)
    header = "## Messages from other agents"
    assert _section(system, header) == _section(DEFAULT_BASE_PROMPT, header)


def test_no_peer_section_when_no_channel_exists() -> None:
    assert "## Messages from other agents" not in _unattended(
        "claude", deferred=RUN_DEFERRED - {"SendMessage"})


def test_delegated_unattended_prompt_and_monitor_description_agree() -> None:
    """`fluid run --provider claude` off a terminal keeps Task and Monitor
    loaded (no ToolSearch on that leg); both texts say builds run in the
    foreground, and delegation advice still appears."""
    from types import SimpleNamespace

    from fluid.cli.config import mark_unattended
    from fluid.cli.prompt import delegated_builtin_tools, unattended_deferrals
    from fluid.tools.builtins import refine_builtin_descriptions, register_builtins
    from fluid.tools.registry import ToolRegistry

    tools = delegated_builtin_tools(_FULL_TOOLSET)
    assert {"Task", "Monitor"} <= tools and "ToolSearch" not in tools
    assert unattended_deferrals(tools, attended=False) == frozenset()
    text = compose_base_prompt(PromptProfile(
        tools=tools, delegated=True, model="claude", attended=False))
    assert text.count(FOREGROUND) == 1
    assert "Use Monitor for slow shell work" not in text
    assert "Use Task to delegate" in text

    registry = ToolRegistry()
    register_builtins(registry)
    refine_builtin_descriptions(registry, allowed=sorted(tools))
    mark_unattended(SimpleNamespace(ctx=SimpleNamespace(extra={}), registry=registry))
    description = registry.get("Monitor").description
    assert monitor.USE_FOR_UNATTENDED in description
    assert monitor.USE_FOR_ATTENDED not in description


def test_without_bash_the_unattended_run_keeps_the_monitor_advice() -> None:
    """`[tools] disallowed = ["Bash"]`: there is no foreground to run a build
    in, so neither the prompt nor Monitor's description points at Bash."""
    from types import SimpleNamespace

    from fluid.cli.config import mark_unattended
    from fluid.cli.prompt import delegated_builtin_tools, effective_builtin_tools
    from fluid.tools.builtins import refine_builtin_descriptions, register_builtins
    from fluid.tools.registry import ToolRegistry

    tools = delegated_builtin_tools(effective_builtin_tools(None, ["Bash"]))
    assert "Monitor" in tools and "Bash" not in tools
    text = compose_base_prompt(PromptProfile(
        tools=tools, delegated=True, model="claude", attended=False))
    assert FOREGROUND not in text
    assert "Use Monitor for slow shell work" in text

    registry = ToolRegistry()
    register_builtins(registry)
    refine_builtin_descriptions(registry, allowed=None, disallowed=["Bash"])
    mark_unattended(SimpleNamespace(
        ctx=SimpleNamespace(extra={}), registry=registry,
        allowed_tools=None, disallowed_tools=["Bash"],
    ))
    description = registry.get("Monitor").description
    assert monitor.USE_FOR_ATTENDED in description
    assert monitor.USE_FOR_UNATTENDED not in description


def _monitor_description(request) -> str:
    return next(t["description"] for t in request.tools if t["name"] == "Monitor")


async def _first_request(tmp_path):
    provider = ScriptedProvider([_text("done")])
    rc = await run_once(_config(tmp_path), MemoryStore(), "fix the build",
                        provider=provider, out=io.StringIO())
    assert rc == 0
    return provider.requests[0]


async def test_monitor_description_keeps_attended_advice_on_a_terminal(tmp_path, monkeypatch):
    async def answer(event):
        return "yes"

    monkeypatch.setattr(cli_main, "tty_question_responder", lambda: answer)
    description = _monitor_description(await _first_request(tmp_path))
    assert monitor.USE_FOR_ATTENDED in description
    assert monitor.USE_FOR_UNATTENDED not in description


async def test_monitor_description_follows_the_prompt_when_unattended(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "stdin", io.StringIO())  # piped: nobody attached
    description = _monitor_description(await _first_request(tmp_path))
    assert monitor.USE_FOR_UNATTENDED in description
    assert monitor.USE_FOR_ATTENDED not in description
