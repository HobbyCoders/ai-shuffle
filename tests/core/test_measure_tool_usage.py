"""scripts/measure_tool_usage.py reports sizes, never session content."""
from __future__ import annotations

import json

from scripts.measure_tool_usage import aggregate, main, render

SECRET_INPUT = "input-marker-7f3a"
SECRET_OUTPUT = "output-marker-91bc"


def _session(root, name, events):
    d = root / name
    d.mkdir()
    (d / "events.jsonl").write_text(
        "\n".join(json.dumps({"event": ev}) for ev in events) + "\nnot json\n")


def test_counts_and_sizes_without_content(tmp_path, capsys):
    _session(tmp_path, "a", [
        {"_cls": "DelegatedSurface", "tools": ["mcp__fluid_bundled__Monitor", "Read"]},
        {"_cls": "Usage", "input_tokens": 10, "cache_read_tokens": 90, "output_tokens": 5},
        {"_cls": "ToolUse", "tool_use_id": "1", "name": "mcp__fluid_bundled__mcp__builtins__GetUsage",
         "input": {"q": SECRET_INPUT}},
        {"_cls": "ToolResult", "tool_use_id": "1", "name": "mcp__fluid_bundled__mcp__builtins__GetUsage",
         "output": SECRET_OUTPUT * 10},
        # A duplicate replay of the same result is counted once.
        {"_cls": "ToolResult", "tool_use_id": "1", "name": "mcp__fluid_bundled__mcp__builtins__GetUsage",
         "output": SECRET_OUTPUT * 10},
    ])
    _session(tmp_path, "b", [
        {"_cls": "ToolUse", "tool_use_id": "2", "name": "Read", "input": {"p": SECRET_INPUT}},
        {"_cls": "ToolResult", "tool_use_id": "2", "name": "Read", "is_error": True,
         "output": "InputValidationError " + SECRET_OUTPUT},
    ])
    stats = aggregate(tmp_path)
    assert stats["sessions"] == 2
    assert stats["engines"] == {"delegated": 1, "native": 1}
    assert stats["calls"] == {"GetUsage": 1, "Read": 1}
    assert stats["out_total"]["GetUsage"] == len(SECRET_OUTPUT) * 10
    assert stats["errors"] == {"Read": 1} and stats["not_loaded"] == {"Read": 1}
    assert stats["never_called"] == ["Monitor"]
    assert stats["first_prefix"]["delegated"]["p50"] == 100

    out_json = tmp_path / "out.json"
    assert main([str(tmp_path), "--json", str(out_json)]) == 0
    printed = capsys.readouterr().out
    for text in (printed, render(stats), out_json.read_text()):
        assert SECRET_INPUT not in text and SECRET_OUTPUT not in text
