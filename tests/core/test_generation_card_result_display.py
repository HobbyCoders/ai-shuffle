"""A generation tool's card result reaches the chat whole (#1603).

The chat draws the choice, confirmation and saved-choice cards by parsing the
unified generation tool's JSON result. Every tool result used to be cut to the
2,000-character display limit on the way to the chat and the event log, so a
``choose`` result with four options (about 17,000 characters) arrived as
invalid JSON and no choice card appeared.
"""
import json
from types import SimpleNamespace
from contextlib import ExitStack

import pytest

import app.core.query_engine as qe
from app.core.provider.events import (
    AssistantMessage,
    ToolResultBlock,
    ToolUseBlock,
    UserMessage,
)
from app.core.query_streaming import (
    CARD_RESULT_DISPLAY_SIZE,
    CARD_RESULT_TOOLS,
    MAX_DISPLAY_OUTPUT_SIZE,
    is_card_result_tool,
    truncate_large_payload,
)
from tests.core.test_subagent_inner_output import (
    _ack_chat_patches,
    _ack_state,
    _AckStubPool,
)

BUNDLED = "mcp__fluid_bundled__mcp__ai-tools__generateImage"


def _choose_result(options: int = 4) -> str:
    """A ``choose`` envelope shaped like the real one, each option with its card fields."""
    field = {
        "name": "aspect_ratio", "type": "string", "title": "Aspect Ratio",
        "description": "The aspect ratio of the generated image. " * 6,
        "required": False, "default": "1:1", "enum": ["1:1", "16:9", "9:16", "4:3", "3:4"],
        "minimum": None, "maximum": None, "format": None, "is_file": False, "is_primary_text": False,
    }
    return json.dumps({
        "status": "choose", "success": False,
        "price": {"currency": "USD", "unit": "item", "amount": None, "total": None, "status": "unknown"},
        "kind": "image",
        "options": [{
            "source": "fal", "account": "fal-ai", "worker": "dev_test", "model": f"fal-ai/model-{i}",
            "options": {"aspect_ratio": "1:1"}, "kind": "image", "verified": False,
            "price": {"currency": "USD", "unit": "item", "amount": "0.15", "total": "0.15", "status": "estimated"},
            "schema": {"endpoint_id": f"fal-ai/model-{i}", "primary_text_field": "prompt", "fields": [field] * 8},
            "available": True, "reason": None,
        } for i in range(options)],
        "message": "The user sees these options as a choice card and can remember a pick.",
    }, indent=2)


@pytest.mark.parametrize("name", [
    "generateImage", "generateVideo", "generateAudio", "textTo3D",
    "GenerateNativeImage", "GenerateNativeVideo", "runFalModel", "mcp__fluid_bundled__mcp__ai-tools__runFalModel",
    BUNDLED, "mcp__ai-tools__generateVideo",
])
def test_card_tools_keep_their_whole_json(name):
    text = _choose_result()
    out = truncate_large_payload([{"type": "text", "text": text}], tool_name=name)
    assert out == text
    assert json.loads(out)["status"] == "choose"


@pytest.mark.parametrize("name", [
    None, "unknown", "Bash", "mcp__fluid_bundled__mcp__ai-tools__searchModels",
    # A user MCP server that happens to name a tool the same is not ours, and
    # the native aliases are registered bare only.
    "mcp__someserver__generateImage", "mcp__ai-tools__GenerateNativeImage",
])
def test_other_tools_keep_the_display_limit(name):
    assert len(truncate_large_payload("x" * 10_000, tool_name=name)) == MAX_DISPLAY_OUTPUT_SIZE
    assert not is_card_result_tool(name)


def test_card_tools_match_the_unified_generation_tools():
    from app.mcp.ai_tools_sdk import UNIFIED_TOOL_KINDS

    assert set(UNIFIED_TOOL_KINDS) <= CARD_RESULT_TOOLS


def test_card_limit_holds_the_bounded_choose_result():
    from app.core.turn_recorder import RESULT_TRUNCATE_CHARS
    from app.mcp.ai_tools_sdk import CHOOSE_RESULT_CHARS

    assert CHOOSE_RESULT_CHARS < CARD_RESULT_DISPLAY_SIZE <= RESULT_TRUNCATE_CHARS


@pytest.mark.asyncio
async def test_chat_stream_carries_the_whole_choose_result():
    """The interactive chat lane (Agent SDK / Fluid harness) yields the full result."""
    text = _choose_result()
    messages = [
        AssistantMessage(content=[ToolUseBlock(id="toolu_gen", name=BUNDLED, input={"prompt": "an alley"})],
                         model="claude"),
        UserMessage(content=[ToolResultBlock(tool_use_id="toolu_gen", content=[{"type": "text", "text": text}],
                                             is_error=False)]),
    ]
    pool = _AckStubPool(_ack_state(messages))
    results = []
    with ExitStack() as stack:
        _ack_chat_patches(stack, pool)
        async for event in qe._stream_to_websocket_impl("prompt", "sess-gen-card", "claude-code"):
            if isinstance(event, dict) and event.get("type") == "tool_result":
                results.append(event)

    assert [r["tool_use_id"] for r in results] == ["toolu_gen"]
    assert results[0]["output"] == text


@pytest.mark.asyncio
async def test_headless_recording_carries_the_whole_choose_result():
    """HTTP and headless queries record the result under the tool's own name."""
    recorded = []

    class Recorder:
        async def on_event(self, event):
            recorded.append(event)

    text = _choose_result()
    names: dict = {}
    await qe._record_query_message(Recorder(), AssistantMessage(
        content=[ToolUseBlock(id="toolu_gen", name=BUNDLED, input={})], model="claude"), names)
    await qe._record_query_message(Recorder(), UserMessage(
        content=[ToolResultBlock(tool_use_id="toolu_gen", content=text, is_error=False)]), names)
    await qe._record_query_message(Recorder(), UserMessage(
        content=[ToolResultBlock(tool_use_id="toolu_other", content="y" * 5000, is_error=False)]), names)

    outputs = [e["output"] for e in recorded if e["type"] == "tool_result"]
    assert outputs == [text, "y" * MAX_DISPLAY_OUTPUT_SIZE]


RUN_FAL = "mcp__fluid_bundled__mcp__ai-tools__runFalModel"


def _paid_run(data=None, files=1, options=None) -> str:
    """A runFalModel result (generation_sources._artifact_result in the resolver's envelope)."""
    url = "/api/v1/artifacts/" + "a" * 64 + "?session_id=" + "s" * 36
    outputs = [{"url": f"{url}&n={i}", "key": f"stems.{i}.audio", "mime_type": "audio/wav", "file_path": "/w/" + "p" * 60}
               for i in range(files)]
    return json.dumps({
        "status": "completed", "success": True, "price": {"currency": "USD", "unit": "run", "amount": "0.3", "total": "0.3"},
        "choice": {"source": "fal", "model": "fal-ai/trellis-2", "options": options or {}},
        "result": {"success": True, "output_url": outputs[0]["url"], "outputs": outputs,
                   **({} if data is None else {"data": data})},
    }, indent=2)


@pytest.mark.parametrize("text,files", [
    (_paid_run({"timings": ["x" * 100] * 600}), 1),
    (_paid_run("words " * 10_000, files=6), 6),
    (_paid_run({"a": 1}, options={"text": "x" * 90_000}), 1),
])
def test_a_paid_run_shows_its_files_however_much_else_it_returned(text, files):
    shown = truncate_large_payload([{"type": "text", "text": text}], tool_name=RUN_FAL)
    result = json.loads(shown)["result"]
    assert result["outputs"] == json.loads(text)["result"]["outputs"] and len(result["outputs"]) == files
    assert len(shown) < 6_000  # nothing else bloats the stream


def _text_reply(data, tool, options=None):
    """A finished text model's answer, as the call that ran it and as getGeneration show it."""
    url = "/api/v1/artifacts/" + "a" * 64 + "?session_id=" + "s" * 36
    return json.dumps({"status": "completed", "success": True, "choice": {"model": "fal-ai/whisper", "options": options or {}},
                       "result": {"success": True, "data": data, "data_url": url}, **({"job": {"job_id": "j"}} if tool == "getGeneration" else {})},
                      indent=2)


@pytest.mark.parametrize("tool", ["runFalModel", "getGeneration"])
@pytest.mark.parametrize("data,options", [
    ({"text": "word " * 800}, None), ({"text": "word " * 11_000}, None), ({"text": "字" * 20_000}, None),
    ({"text": "word " * 11_000}, {"text": "x" * 50_000}),
], ids=["4,000 characters", "55,000 characters", "another script", "a long request"])
def test_a_reply_of_text_alone_is_shown_whole(tool, data, options):
    shown = truncate_large_payload(_text_reply(data, tool, options), tool_name=f"mcp__ai-tools__{tool}")
    result = json.loads(shown)["result"]
    assert result["data"] == data and "data_truncated" not in result and len(shown) <= CARD_RESULT_DISPLAY_SIZE


@pytest.mark.parametrize("data", ["word " * 12_000, "a \"b\"\n" * 9_000])
def test_a_text_too_long_for_the_row_fills_it_and_links_to_the_rest(data):
    text = _text_reply(data, "getGeneration", {"text": "x" * 9_000})
    text = text.replace('"data_url"', '"files": [{"key": "srt", "url": "https://v3.fal.media/' + "f" * 6_000 + '"}], "data_url"')
    shown = truncate_large_payload(text, tool_name="getGeneration")
    result = json.loads(shown)["result"]
    assert result["data_truncated"] and result["data_url"].startswith("/api/v1/artifacts/") and result["files"]
    assert data.startswith(result["data"]) and 50_000 < len(shown) <= CARD_RESULT_DISPLAY_SIZE


def test_a_paid_run_inside_the_untrusted_fence_keeps_its_files_too():
    from fluid.tools.hardening import fence_untrusted

    fenced = fence_untrusted(_paid_run("words " * 20_000, files=3), "ai-tools")
    shown = truncate_large_payload(fenced, tool_name=RUN_FAL)
    assert shown.endswith("</untrusted-tool-result>") and len(shown) < 6_000
    assert len(json.loads(shown[shown.index("{"):shown.rindex("}") + 1])["result"]["outputs"]) == 3


def test_a_very_long_list_of_files_stays_readable():
    shown = truncate_large_payload(_paid_run(files=2_000), tool_name=RUN_FAL)
    assert len(shown) <= CARD_RESULT_DISPLAY_SIZE and len(json.loads(shown)["result"]["outputs"]) > 50


def test_reopened_history_keeps_a_paid_runs_files(tmp_path, monkeypatch):
    from app.core import jsonl_parser

    text = _paid_run({"timings": "x" * 50_000}, files=4)
    path = tmp_path / "-workspace" / "chat.jsonl"
    path.parent.mkdir()
    monkeypatch.setattr(jsonl_parser, "settings", SimpleNamespace(get_claude_projects_dir=tmp_path))
    path.write_text("".join(json.dumps({"type": role, "uuid": role, "timestamp": "2026-01-01T00:00:00Z",
                                        "message": {"role": role, "content": [block]}}) + "\n" for role, block in (
        ("assistant", {"type": "tool_use", "id": "t1", "name": RUN_FAL, "input": {}}),
        ("user", {"type": "tool_result", "tool_use_id": "t1", "content": [{"type": "text", "text": text}]}))), encoding="utf-8")
    messages, _usage = jsonl_parser.parse_session_history("chat", "/workspace")
    for rows in (messages, jsonl_parser.parse_agent_history(path)):
        shown = next(r["toolResult"] for r in rows if r.get("toolResult"))
        assert len(json.loads(shown)["result"]["outputs"]) == 4 and len(shown) < 6_000
