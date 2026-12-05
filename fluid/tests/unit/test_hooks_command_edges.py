"""Command-hook edges: events/matchers that do not apply, spawn failures,
non-zero exits, JSON parsing fallbacks and the process-tree kill."""

from __future__ import annotations



from fluid.hooks.bus import PRE_COMPACT, PRE_TOOL_USE, SESSION_START, TURN_START
from fluid.hooks.command import CommandHook, _parse_json_object


def _hook(tmp_path, event=PRE_TOOL_USE, **kw) -> CommandHook:
    return CommandHook(event=event, command=kw.pop("command", "true"), cwd=str(tmp_path), **kw)


async def test_other_event_and_unmatched_tool_are_ignored(tmp_path) -> None:
    hook = _hook(tmp_path, matcher="Bash")
    assert await hook(TURN_START, {}) is None
    assert await hook(PRE_TOOL_USE, {"name": "Read"}) is None


def test_nonzero_exit_warns_with_output_tail(tmp_path) -> None:
    hook = _hook(tmp_path)
    decision = hook.interpret(PRE_TOOL_USE, 1, "", "e" * 500)
    assert decision.warnings[0].endswith(f": {'e' * 300}; continuing")
    bare = hook.interpret(PRE_TOOL_USE, 3, "", "")
    assert bare.warnings[0].endswith("exited with code 3; continuing")


def test_block_on_unblockable_event_is_a_warning(tmp_path) -> None:
    hook = _hook(tmp_path, event=PRE_COMPACT)
    decision = hook.interpret(PRE_COMPACT, 2, "", "no")
    assert decision.action != "deny" and "cannot be blocked" in decision.warnings[0]


def test_plain_stdout_is_context_only_on_context_events(tmp_path) -> None:
    hook = _hook(tmp_path, event=SESSION_START)
    assert hook.interpret(SESSION_START, 0, "hello\n", "").additional_context == "hello"
    assert hook.interpret(PRE_TOOL_USE, 0, "hello\n", "").additional_context is None


def test_continue_false_and_ask_and_updated_input(tmp_path) -> None:
    hook = _hook(tmp_path)
    stop = hook.interpret(PRE_TOOL_USE, 0, '{"continue": false, "reason": "r"}', "")
    assert stop.stop and stop.note == "r"
    ask = hook.interpret(
        PRE_TOOL_USE, 0,
        '{"hookSpecificOutput": {"permissionDecision": "ask", '
        '"permissionDecisionReason": "check", "updatedInput": {"a": 1}}}', "",
    )
    assert ask.action == "modify" and ask.replacement_input == {"a": 1}
    assert ask.permission_decision == "ask" and ask.note == "check"
    legacy = hook.interpret(PRE_TOOL_USE, 0, '{"decision": "approve", "updated_input": {"b": 2}}', "")
    assert legacy.permission_decision == "allow" and legacy.replacement_input == {"b": 2}
    odd = hook.interpret(PRE_TOOL_USE, 0, '{"hookSpecificOutput": "not-a-dict", "systemMessage": " "}', "")
    assert odd.system_message is None and odd.action != "deny"


def test_parse_json_object_takes_last_decodable_object_line() -> None:
    text = 'log line\n{"a": 1}\n{not json\n  {"b": 2} trailing\n[1, 2]\n'
    assert _parse_json_object(text) == {"b": 2}
    assert _parse_json_object('{"x": [1,\n') is None
    assert _parse_json_object("no objects") is None
