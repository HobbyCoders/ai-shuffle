"""ToolSearch never re-sends a schema the request already carries."""
import json

from fluid.tools.builtins.tool_search import handler
from fluid.tools.registry import ToolCtx, ToolOutcome, ToolRegistry, ToolSpec


async def _noop(input, ctx):
    return ToolOutcome(text="")


def _registry() -> ToolRegistry:
    registry = ToolRegistry()
    for name, desc in (("Bash", "run a shell command"),
                       ("Grep", "search file contents with a shell-style pattern"),
                       ("Monitor", "run a shell command in the background")):
        registry.register_builtin(ToolSpec(name=name, description=desc, input_schema={}), _noop)
    registry.defer_schema("Monitor")
    return registry


def _ctx(registry, **extra) -> ToolCtx:
    return ToolCtx(cwd=".", extra={"tool_registry": registry, **extra})


def _schemas(text: str) -> list[str]:
    return [json.loads(line)["name"] for line in text.splitlines() if line.startswith("{")]


async def test_keyword_search_returns_only_deferred_tools():
    registry = _registry()
    out = await handler({"query": "shell command"}, _ctx(registry))
    assert _schemas(out.text) == ["Monitor"]
    assert "Already loaded and callable now (schema not repeated): Bash" in out.text


async def test_select_of_a_loaded_tool_repeats_no_schema():
    registry = _registry()
    out = await handler({"query": "select:Bash,Monitor"}, _ctx(registry))
    assert _schemas(out.text) == ["Monitor"]
    assert "Bash" in out.text and not out.is_error

    again = await handler({"query": "select:Bash,Monitor"}, _ctx(registry))
    assert _schemas(again.text) == [] and not again.is_error
    assert again.text.startswith("Nothing new to load.")
    assert "Bash, Monitor" in again.text


async def test_kernel_calls_still_list_loaded_tools_for_their_import_lines():
    registry = _registry()
    out = await handler({"query": "select:Bash"}, _ctx(registry, in_kernel_call=True))
    assert "from tools.Bash import Bash" in out.text
