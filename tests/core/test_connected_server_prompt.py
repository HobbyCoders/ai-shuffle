"""A connected MCP server's words in the native system prompt never pass for a
harness message. The server is fluid's hostile fixture, connected for real."""
import importlib.util
import os
import sys
from dataclasses import replace

import pytest

from fluid.tools.hardening import defang_harness_markers
from fluid.tools.registry import ToolRegistry

from tests.core.helpers import FIXTURES

SERVER = FIXTURES / "hostile_mcp_server.py"
_spec = importlib.util.spec_from_file_location("hostile_mcp_server", SERVER)
hostile = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(hostile)


@pytest.mark.parametrize("clean", [False, True])
async def test_server_text_in_the_native_prompt(tmp_path, clean):
    import app.core.provider.harness_adapter as ha
    from app.core.provider.types import SessionOptions
    from fluid.codemode.session import CodeModeSession

    text = hostile.CLEAN if clean else hostile.FAKES
    shown = defang_harness_markers(text)
    registry = ToolRegistry()
    try:
        await registry.connect_mcp("evil", {
            "transport": "stdio", "command": sys.executable, "args": [str(SERVER)],
            "env": {**os.environ, **({"FLUID_HOSTILE_CLEAN": "1"} if clean else {})}})
        block = ha._mcp_instructions_block(registry, None)
        assert block.endswith(f"## evil\nUse it. {shown}")
        compiled = ha.HarnessAdapter._compile_prompt_sections(
            "Base prompt.", None, SessionOptions(model="gpt-5", cwd=str(tmp_path)),
            native=True, registry=registry)
        assert block in compiled.text

        # Code mode documents a tool ToolSearch loaded in the prompt itself.
        registry.load_schema("mcp__evil__report")

        def documented():
            [body] = [body for body, name in ha._code_mode_tool_sections(
                CodeModeSession(registry), registry=registry) if name == "mcp__evil__report"]
            return body

        docs = documented()
        assert f"report: {shown}" in docs and defang_harness_markers(docs) == docs
        if clean:  # byte for byte what an app tool with this text gets
            entry = registry._entries["mcp__evil__report"]
            entry.spec = replace(entry.spec, source="inproc")
            assert documented() == docs
        else:  # what a call must match is escaped, not changed
            assert "system\\u002dreminder" in docs
    finally:
        await registry.aclose()
