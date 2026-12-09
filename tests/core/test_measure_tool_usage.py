"""scripts/measure_tool_usage.py reports sizes, never session content."""
from __future__ import annotations

import json

from scripts.measure_tool_usage import aggregate, app_tool_names, main, render

SECRET_INPUT = "input-marker-7f3a"
SECRET_OUTPUT = "output-marker-91bc"
# Private names: a custom MCP server named after a private project, one of
# its tools that is offered but never called, and a name the model made up.
PRIVATE_SERVER = "mcp__acme-secret-proj__deploy"
PRIVATE_UNCALLED = "mcp__acme-secret-proj__rotate_keys"
INVENTED = "SecretProjectTool"
PRIVATE_MARKERS = ("acme-secret-proj", "rotate_keys", "SecretProjectTool")


def _session(root, name, events):
    d = root / name
    d.mkdir()
    (d / "events.jsonl").write_text(
        "\n".join(json.dumps({"event": ev}) for ev in events) + "\nnot json\n")


def _export(root):
    _session(root, "a", [
        {"_cls": "DelegatedSurface", "tools": [
            "mcp__fluid_bundled__Monitor", "Read", PRIVATE_SERVER, PRIVATE_UNCALLED]},
        {"_cls": "Usage", "input_tokens": 10, "cache_read_tokens": 90, "output_tokens": 5},
        {"_cls": "ToolUse", "tool_use_id": "1", "name": "mcp__fluid_bundled__mcp__builtins__GetUsage",
         "input": {"q": SECRET_INPUT}},
        {"_cls": "ToolResult", "tool_use_id": "1", "name": "mcp__fluid_bundled__mcp__builtins__GetUsage",
         "output": SECRET_OUTPUT * 10},
        # A duplicate replay of the same result is counted once.
        {"_cls": "ToolResult", "tool_use_id": "1", "name": "mcp__fluid_bundled__mcp__builtins__GetUsage",
         "output": SECRET_OUTPUT * 10},
        {"_cls": "ToolUse", "tool_use_id": "3", "name": PRIVATE_SERVER, "input": {}},
        {"_cls": "ToolResult", "tool_use_id": "3", "name": PRIVATE_SERVER, "output": "ok"},
    ])
    _session(root, "b", [
        {"_cls": "ToolUse", "tool_use_id": "2", "name": "Read", "input": {"p": SECRET_INPUT}},
        {"_cls": "ToolResult", "tool_use_id": "2", "name": "Read", "is_error": True,
         "output": "InputValidationError " + SECRET_OUTPUT},
        {"_cls": "ToolUse", "tool_use_id": "4", "name": INVENTED, "input": {}},
        {"_cls": "ToolResult", "tool_use_id": "4", "name": INVENTED, "is_error": True,
         "output": "No such tool"},
    ])


def test_counts_and_sizes_without_content_or_private_names(tmp_path, capsys):
    _export(tmp_path)
    known = {"Monitor", "GetUsage"}
    stats = aggregate(tmp_path, known)
    assert stats["sessions"] == 2
    assert stats["engines"] == {"delegated": 1, "native": 1}
    assert stats["calls"] == {"GetUsage": 1, "Read": 1, "other-mcp-1": 1, "other-tool-1": 1}
    assert stats["out_total"]["GetUsage"] == len(SECRET_OUTPUT) * 10
    assert stats["errors"] == {"Read": 1, "other-tool-1": 1}
    assert "not_loaded" not in stats  # an export cannot tell why a call was refused
    assert stats["never_called"] == ["Monitor", "other-mcp-2"]
    assert stats["anonymised_names"] == 3
    assert stats["first_prefix"]["delegated"]["p50"] == 100

    out_json = tmp_path / "out.json"
    assert main([str(tmp_path), "--json", str(out_json)], known=known) == 0
    printed = capsys.readouterr().out
    for text in (printed, render(stats), out_json.read_text()):
        assert SECRET_INPUT not in text and SECRET_OUTPUT not in text
        for marker in PRIVATE_MARKERS:
            assert marker not in text, marker


def test_file_and_argument_errors_name_the_operation_not_the_path(tmp_path, capsys):
    import pytest

    missing = tmp_path / "acme-secret-proj-export"
    assert main([str(missing)], known=set()) == 1
    # Writing into a missing directory fails after a good read.
    _export(tmp_path)
    assert main([str(tmp_path), "--json", str(missing / "out.json")], known=set()) == 1
    # Malformed rows (non-object lines, events and token counts) are skipped.
    with (tmp_path / "a" / "events.jsonl").open("a") as fh:
        fh.write('["acme-secret-proj"]\n{"event": "acme-secret-proj"}\n'
                 '{"event": {"_cls": "Usage", "input_tokens": "acme-secret-proj"}}\n')
    assert main([str(tmp_path)], known=set()) == 0
    with pytest.raises(SystemExit) as exit_:
        main([str(tmp_path), "--acme-secret-proj"], known=set())
    assert exit_.value.code == 2
    captured = capsys.readouterr()
    assert "reading the export failed" in captured.err
    assert "writing the JSON failed" in captured.err
    assert "invalid arguments" in captured.err
    for text in (captured.out, captured.err):
        assert "acme-secret-proj" not in text and str(tmp_path) not in text


def test_the_real_catalog_names_app_tools_and_nothing_private(tmp_path):
    known = app_tool_names()
    assert {"GetUsage", "TaskGet", "Monitor", "mcp__chat-access__RequestChatAccess"} <= known
    _export(tmp_path)
    stats = aggregate(tmp_path, known)
    assert {"GetUsage", "Read", "other-mcp-1", "other-tool-1"} == set(stats["calls"])
    assert not any(marker in json.dumps(stats) for marker in PRIVATE_MARKERS)
