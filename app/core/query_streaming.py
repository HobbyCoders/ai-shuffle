"""
Streaming utilities for query execution.

Contains functions for processing and truncating SDK event payloads
before sending them to the frontend via WebSocket.
"""

import json
import logging
from typing import Any, Optional

from fluid.codemode.truncate import safe_end

from app.core.config import settings
from app.core.generation_operations import MEDIA_TOOLS

logger = logging.getLogger(__name__)

# Use centralized constants from config (can be overridden via env vars)
MAX_TOOL_OUTPUT_SIZE = settings.max_tool_output_chars
MAX_DISPLAY_OUTPUT_SIZE = settings.max_display_output_chars

# The chat parses the result of these tools as JSON and draws a choice,
# confirmation or saved-choice card from it (frontend generationToolKind), so a
# 2,000-character display cut leaves invalid JSON and no card (#1603). The
# edit tools return the same envelope, which the chat reads their media from.
# The unified generation tools bound their own result (CHOOSE_RESULT_CHARS in
# app/mcp/ai_tools_sdk.py); this cap matches the event log's 64 KiB.
CARD_RESULT_TOOLS = frozenset({
    *MEDIA_TOOLS,
    "runFalModel", "getGeneration",
    "GenerateNativeImage", "GenerateNativeVideo",  # guarded native aliases, registered bare
})
CARD_RESULT_DISPLAY_SIZE = 65_536


def bound_card_result(text: str) -> str:
    """A generation result as the chat gets it. The chat reads the generated
    files from this JSON, so it stays JSON and keeps them: beside files, a
    reply's own ``data`` is shortened to the size any other tool shows. Without
    any, that data is what was paid for, and only the size of the whole result
    limits it. What else is dropped from an oversized result is the request it
    repeats, then the last of a very long list of files."""
    if len(text) <= MAX_DISPLAY_OUTPUT_SIZE:
        return text
    if not text.startswith("{") and (start := text.find("{")) > 0 and (end := text.rfind("}") + 1) > start:
        # The JSON inside the fence that marks outside content for the model.
        return text[:start] + bound_card_result(text[start:end]) + text[end:]
    try:
        value = json.loads(text)
    except ValueError:
        return text[:safe_end(text, CARD_RESULT_DISPLAY_SIZE)]
    run = value.get("result") if isinstance(value, dict) else None
    run = run if isinstance(run, dict) else value
    if not isinstance(run, dict):
        return text[:safe_end(text, CARD_RESULT_DISPLAY_SIZE)]
    made_files = any(run.get(name) for name in ("outputs", "output_url", "image_url", "video_url", "audio_url"))

    def shorten_data(most: int) -> None:
        data = run["data"] if isinstance(run["data"], str) else json.dumps(run["data"], ensure_ascii=False)
        if len(data) <= most and len(json.dumps(data, ensure_ascii=False)) - 2 <= most:
            return
        end = most
        while len(json.dumps(data[:end], ensure_ascii=False)) - 2 > most:  # quotes and line breaks take two characters
            end = end * 9 // 10
        run.update(data=data[:safe_end(data, end)], data_truncated=True)

    if made_files and "data" in run:
        shorten_data(MAX_DISPLAY_OUTPUT_SIZE)
        text = json.dumps(value, ensure_ascii=False)
    elif len(text) > CARD_RESULT_DISPLAY_SIZE:
        text = json.dumps(value, ensure_ascii=False)  # without spare spaces and escapes it may fit
    if len(text) > CARD_RESULT_DISPLAY_SIZE and isinstance(value.get("choice"), dict):
        value["choice"].pop("options", None)
        text = json.dumps(value, ensure_ascii=False)
    if len(text) > CARD_RESULT_DISPLAY_SIZE and "data" in run and not made_files:
        around = len(json.dumps({**value, **({"result": {**run, "data": ""}} if run is not value else {"data": ""})}, ensure_ascii=False))
        shorten_data(max(MAX_DISPLAY_OUTPUT_SIZE, CARD_RESULT_DISPLAY_SIZE - around - 40))  # 40: ``data_truncated``
        text = json.dumps(value, ensure_ascii=False)
    for name in ("files", "outputs"):
        while len(text) > CARD_RESULT_DISPLAY_SIZE and isinstance(run.get(name), list) and len(run[name]) > 1:
            run[name] = run[name][:len(run[name]) * 3 // 4]
            text = json.dumps(value, ensure_ascii=False)
    return text[:safe_end(text, CARD_RESULT_DISPLAY_SIZE)]


def is_card_result_tool(tool_name: Optional[str]) -> bool:
    """A generation tool whose result the chat draws as a card.

    The native aliases count only bare. The unified tools count bare (native
    loop) or served by the bundled ai-tools MCP server, never a user MCP
    server that happens to name a tool the same.
    """
    if not tool_name:
        return False
    if tool_name in CARD_RESULT_TOOLS:
        return True
    prefix, sep, bare = tool_name.rpartition("__")
    return (
        bool(sep) and bare in CARD_RESULT_TOOLS and not bare.startswith("GenerateNative")
        and (prefix == "mcp__ai-tools" or prefix.endswith("__ai-tools"))
    )


_USAGE_TOKEN_KEYS = (
    "input_tokens",
    "output_tokens",
    "cache_read_input_tokens",
    "cache_creation_input_tokens",
)


def is_context_snapshot_only(usage: Any) -> bool:
    """True for a usage record that reports ONLY a context breakdown.

    Fluid's delegated leg answers a mid-turn context-usage request with a
    second ``Usage`` for the same node: it carries the breakdown and leaves
    every token field at zero, because the call's tokens were already billed
    by the first record and counting them twice would inflate the turn. Such a
    record must not overwrite the last-call token metadata — its zeroes are an
    absence of new billing, not a context that shrank to nothing.
    """
    if not isinstance(usage, dict) or not usage.get("context_usage"):
        return False
    return not any(usage.get(key) for key in _USAGE_TOKEN_KEYS)


def extract_mcp_image(content: Any) -> Optional[str]:
    """
    Extract the first image from a tool-result content block list as a data URI.

    Image tool results (e.g. the Claude-in-Chrome browser tool / computer-use)
    arrive in one of two block shapes, depending on the path:

    1. Anthropic API format (what the Agent SDK actually delivers at runtime and
       what is written to the JSONL transcript)::

           {"type": "image",
            "source": {"type": "base64", "media_type": "image/jpeg",
                       "data": "<base64>"}}

    2. MCP wire format (raw MCP server output, kept as a fallback)::

           {"type": "image", "data": "<base64>", "mimeType": "image/png"}

    Blocks may be plain dicts (parsed JSONL / MCP wire) or Pydantic content
    objects (SDK ImageContent), so both forms are handled for each shape.

    Returns a ready-to-render ``data:<mime>;base64,<data>`` URI for the first
    image block, or None if the content has no image. The mime type defaults to
    ``image/png`` when the block omits it.
    """
    if not isinstance(content, list):
        return None
    for block in content:
        # dict-based blocks (Anthropic API format / MCP wire / parsed JSONL)
        if isinstance(block, dict):
            if block.get("type") != "image":
                continue
            # Anthropic API format: data nested under "source".
            source = block.get("source")
            if isinstance(source, dict) and source.get("data"):
                mime = source.get("media_type") or source.get("mimeType") or "image/png"
                return f"data:{mime};base64,{source['data']}"
            # MCP wire format: flat "data" on the block.
            if block.get("data"):
                mime = block.get("mimeType") or block.get("mime_type") or "image/png"
                return f"data:{mime};base64,{block['data']}"
        # Pydantic content-block objects (e.g. ImageContent from the SDK)
        elif getattr(block, "type", None) == "image":
            # Anthropic API format: data nested under ``.source``.
            source = getattr(block, "source", None)
            if source is not None:
                data = (
                    source.get("data") if isinstance(source, dict)
                    else getattr(source, "data", None)
                )
                if data:
                    mime = (
                        source.get("media_type") if isinstance(source, dict)
                        else getattr(source, "media_type", None)
                    ) or "image/png"
                    return f"data:{mime};base64,{data}"
            # MCP wire format: flat ``.data``.
            data = getattr(block, "data", None)
            if data:
                mime = getattr(block, "mimeType", None) or "image/png"
                return f"data:{mime};base64,{data}"
    return None


def truncate_large_payload(
    content: Any, max_size: int = MAX_TOOL_OUTPUT_SIZE, *, tool_name: Optional[str] = None
) -> str:
    """
    Intelligently truncate large tool output payloads.

    Handles:
    - Base64 encoded images/files (detected by pattern)
    - Very long text outputs
    - List/dict content that serializes to large strings
    - MCP content block lists (extract text, skip images)

    Args:
        content: The raw content from a ToolResultBlock
        max_size: Maximum allowed size in characters
        tool_name: The tool that produced it. A generation tool whose result
            the chat draws as a card keeps its files (``bound_card_result``).

    Returns:
        Truncated string with informative message if content was too large
    """
    if content is None:
        return ""
    # Handle content block lists: [{"type": "text", "text": "..."}, {"type": "image", ...}]
    # Supports both dict-based (MCP) and Pydantic model-based (SDK) content blocks.
    # Extract text content so downstream consumers get usable strings instead of Python repr
    if isinstance(content, list):
        text_parts = []
        has_image = False
        for block in content:
            if isinstance(block, dict) and block.get("type") == "text":
                text_parts.append(block.get("text", ""))
            elif hasattr(block, "type") and hasattr(block, "text") and getattr(block, "type") == "text":
                # Pydantic TextBlock objects from the Anthropic SDK
                text_parts.append(getattr(block, "text", ""))
            elif (isinstance(block, dict) and block.get("type") == "image") \
                    or getattr(block, "type", None) == "image":
                has_image = True
        if text_parts:
            content = "\n".join(text_parts)
        elif has_image:
            # Image-only result (e.g. a Chrome/computer screenshot or a Read of
            # an image file). The image itself is surfaced separately via
            # extract_mcp_image -> tool_screenshot, so the text output is empty.
            # NEVER str() the block here: that dumps the raw base64 image dict as
            # literal tool-output text — the {"type":"image","source":{...}} leak
            # that showed up as the tool result on history reload.
            return ""
        # else: fall through to str() for non-standard lists

    # Convert to string for size checking
    content_str = str(content) if not isinstance(content, str) else content
    if is_card_result_tool(tool_name):
        return bound_card_result(content_str)
    content_len = len(content_str)
    display_size = safe_end(content_str, MAX_DISPLAY_OUTPUT_SIZE)

    # If it's small enough, return as-is (truncated for display)
    if content_len <= max_size:
        return content_str[:display_size]

    # Check if it looks like base64 image data using quick prefix checks
    # Common patterns: data:image/..., iVBOR (PNG), /9j/ (JPEG), R0lGOD (GIF)
    prefix = content_str[:100]
    is_likely_base64 = (
        'data:image/' in prefix or
        prefix.startswith('iVBOR') or   # PNG base64 signature
        prefix.startswith('/9j/') or    # JPEG base64 signature
        prefix.startswith('R0lGOD') or  # GIF base64 signature
        # For very large content, sample a small window for base64 character ratio
        (content_len > 10000 and sum(c.isalnum() or c in '+/=' for c in prefix) > 95)
    )

    if is_likely_base64:
        # Calculate approximate original size
        original_size_kb = int(content_len * 0.75 / 1024)  # base64 is ~33% larger
        return f"[Image/binary content - {original_size_kb}KB - content processed by Claude but truncated for display]"

    # For other large content, truncate with indicator
    size_kb = content_len // 1024
    truncated = content_str[:display_size]
    return f"{truncated}\n\n[... truncated - total size: {size_kb}KB]"
