"""An image-only tool result is not reported as an empty one.

Claude Code's Read returns a picture as a single image block. The chat shows it
as the tool's screenshot, but the text display of the result is empty, so the
stream used to log "ToolResultBlock EMPTY output" at WARNING for every image
read. Only a result with neither text nor an image is worth that warning.
"""
import logging
from contextlib import ExitStack

import pytest

import app.core.query_engine as qe
from app.core.provider.events import (
    AssistantMessage,
    ToolResultBlock,
    ToolUseBlock,
    UserMessage,
)
from tests.core.test_subagent_inner_output import (
    _ack_chat_patches,
    _ack_state,
    _AckStubPool,
)

PNG = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk"
IMAGE = [{"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": PNG}}]


async def _tool_results(result_message, caplog):
    messages = [
        AssistantMessage(content=[ToolUseBlock(id="toolu_read", name="Read", input={"file_path": "a.png"})],
                         model="claude"),
        result_message,
    ]
    pool = _AckStubPool(_ack_state(messages))
    results = []
    caplog.set_level(logging.DEBUG, logger=qe.logger.name)
    with ExitStack() as stack:
        _ack_chat_patches(stack, pool)
        async for event in qe._stream_to_websocket_impl("prompt", "sess-image-read", "claude-code"):
            if isinstance(event, dict) and event.get("type") == "tool_result":
                results.append(event)
    warnings = [r.getMessage() for r in caplog.records
                if r.levelno >= logging.WARNING and "EMPTY output" in r.getMessage()]
    return results, warnings


@pytest.mark.asyncio
@pytest.mark.parametrize("wrap", [UserMessage, lambda content: AssistantMessage(content=content, model="claude")],
                         ids=["user-message", "assistant-message"])
async def test_an_image_read_is_shown_as_a_screenshot_without_an_empty_warning(wrap, caplog):
    results, warnings = await _tool_results(
        wrap(content=[ToolResultBlock(tool_use_id="toolu_read", content=IMAGE, is_error=False)]), caplog)

    assert [r["tool_use_id"] for r in results] == ["toolu_read"]
    assert results[0]["screenshot"] == f"data:image/png;base64,{PNG}"
    assert warnings == []


@pytest.mark.asyncio
async def test_a_result_with_neither_text_nor_an_image_is_still_warned(caplog):
    results, warnings = await _tool_results(
        UserMessage(content=[ToolResultBlock(tool_use_id="toolu_read", content=[], is_error=False)]), caplog)

    assert [r["tool_use_id"] for r in results] == ["toolu_read"]
    assert "screenshot" not in results[0]
    assert len(warnings) == 1 and "tool=Read" in warnings[0]
