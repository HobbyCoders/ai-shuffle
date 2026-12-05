"""Adjacent native family consent through the real StartSession admission path."""
import json

import pytest

from app.core import model_override as mo
from tests.core.test_model_override import ARGS, _native_call, _native_request, _start, _turn, chats, world  # noqa: F401
from tests.core.test_model_override_memory import M260, _save


@pytest.mark.parametrize("text", [
    "Use Opus 4 as the reviewer", "Use Opus four", "use old opus",
    "use the previous opus", "use older opus", "use prior opus", "use legacy opus",
    "use last opus", "use opus one", "use opus 1m",
    "use 4.7 opus", "use claude-3-opus", "use opus-4-7", "use opus[1m]",
])
async def test_adjacent_qualification_requires_agreement(chats, text):
    _turn("caller", "user", text, profile="agent")
    refused = await _start({**ARGS, "request_id": "pin", "model": "claude-opus-4-7"})
    assert refused.is_error and not chats[1] and not chats[2]
    retry = await _start({**ARGS, "request_id": "family", "model": "opus"})
    assert retry.is_error and len(chats[2]) == 1 and not chats[1], retry.text


@pytest.mark.parametrize("text", [
    "use opus for PR 1040", "use opus for step 2", "Use opus instead of Sol 6.1",
    "use 4 opus agents", "use opus for the 2026 report", "run opus on port 8000",
    "Use opus. 3 files changed", "Opus please - 4 agents", "use opus with 2 agents",
    "Run this on Opus, one agent per PR", "use opus at 5pm", "use opus #1040",
    "PR 1040: opus", "Use GPT 6.1 → Opus", "opus, 2 reviewers",
])
@pytest.mark.parametrize("routing_memory", [False, True])
async def test_numbers_elsewhere_allow_start_and_receipt_names_actual_model(chats, text, routing_memory):
    if routing_memory:
        _save("Risky/cross-cutting code and all UI work: Opus.")
    _turn("caller", "user", text, profile="agent")
    result = await _start({**ARGS, "model": "opus"})
    assert not result.is_error, result.text
    assert json.loads(result.text)["model"] == "opus"
    assert not chats[2]


@pytest.mark.parametrize("memory", [
    M260,
    "Risky/cross-cutting code and all UI work: Opus. GetUsage before Opus work; 5h under ~30% left: new coding to Sol.",
    "Use Opus for UI. Opus version 4 is legacy.",
    "Opus 4 for old work. Use Opus for reviews.",
])
async def test_plain_memory_sentence_authorizes_despite_another_qualified_sentence(chats, memory):
    _save(memory)
    _turn("caller", "user", "start the review", profile="agent")
    result = await _start({**ARGS, "model": "opus"})
    assert not result.is_error, result.text
    receipt = json.loads(result.text)
    assert receipt["model"] == "opus" and receipt["model_override"]["source"] == mo.REMEMBERED
    assert not chats[2]


async def test_a_question_alone_is_not_model_consent(chats):
    _turn("caller", "user", "why did the opus agent stop?", profile="agent")
    result = await _start({**ARGS, "model": "opus"})
    assert result.is_error and len(chats[2]) == 1 and not chats[1]


@pytest.mark.parametrize("text, stored", [
    ("Use opus\n\n2 things to check", "Use opus 2 things to check"),
    ("Reviews: Opus\n2 reviewers per PR", "Reviews: Opus 2 reviewers per PR"),
])
async def test_saved_memory_whitespace_normalization_makes_a_number_adjacent(chats, text, stored):
    memory = _save(text)
    assert memory.text == stored
    _turn("caller", "user", "start the review", profile="agent")
    result = await _start({**ARGS, "model": "opus"})
    assert result.is_error and len(chats[2]) == 1 and not chats[1]
    assert "saved memory mentioned Opus" in result.text and "plain wording" in result.text
    assert "the owner must reword" in result.text


async def test_question_does_not_replace_a_newer_qualified_owner_request(chats):
    _turn("caller", "user", "Use Opus for the refactor", profile="agent")
    assert not (await _start({**ARGS, "request_id": "earlier", "model": "opus"})).is_error
    chats[1].clear()
    _turn("caller", "user", "Use Opus 4.7 for the review", profile="agent")
    _turn("caller", "user", "why did the opus agent stop?", profile="agent")
    result = await _start({**ARGS, "request_id": "question", "model": "opus"})
    assert result.is_error and len(chats[2]) == 1 and not chats[1], result.text
    _turn("caller", "user", "Now use Opus", profile="agent")
    result = await _start({**ARGS, "request_id": "instruction", "model": "opus"})
    assert not result.is_error, result.text
    assert json.loads(result.text)["model"] == "opus" and len(chats[2]) == 1

@pytest.mark.parametrize("text", [
    "Use opus for this as it needs to be buyllet proof no gpt for this",
    "Use opus not sonnet", "use opus no gpt", "use opus and don't touch the db",
    "Use opus for this since it's not simple", "we use opus no gpt",
])
@pytest.mark.parametrize("memory", [False, True])
async def test_positive_instruction_survives_a_later_negation(chats, text, memory):
    if memory:
        _save("Risky/cross-cutting code and all UI work: Opus.")
    _turn("caller", "user", text, profile="agent")
    result = await _start({**ARGS, "model": "opus"})
    assert not result.is_error and not chats[2], result.text


@pytest.mark.parametrize("text", ["don't use opus", "opus not working", "use sonnet not opus"])
async def test_negated_family_does_not_count_as_a_positive_request(chats, text):
    _turn("caller", "user", text, profile="agent")
    result = await _start({**ARGS, "model": "opus"})
    assert result.is_error and len(chats[2]) == 1 and not chats[1]


@pytest.mark.parametrize("text", [
    "Use Opus version 4", "Use Opus version four", "Can you use Opus version 4?",
    "Opus model 4", "Opus build 4", "Opus, 4", "Use Opus (4)", "Use Opus: 4",
    "use opus4.7", "use opus4", "Opus, four",
])
async def test_labeled_or_clause_terminal_number_is_a_version(chats, text):
    _save("Risky/cross-cutting code and all UI work: Opus.")
    _turn("caller", "user", text, profile="agent")
    result = await _start({**ARGS, "model": "opus"})
    assert result.is_error and len(chats[2]) == 1 and not chats[1], result.text


@pytest.mark.parametrize("text, restores", [
    ("the opus agent stopped, try again", False),
    ("the opus run used up the default budget", False),
    ("just opus", True), ("opus please", True), ("go with opus", True),
    ("would you use opus for this?", False),
    ("can you explain why we use opus?", False),
    ("can you use opus?", True), ("could you run this on opus?", True),
])
async def test_only_a_directive_in_the_model_clause_restores_consent(chats, text, restores):
    _turn("caller", "user", "Use Opus 4.7 for the review", profile="agent")
    _turn("caller", "user", text, profile="agent")
    result = await _start({**ARGS, "model": "opus"})
    assert (not result.is_error) is restores, result.text
    assert len(chats[2]) == int(not restores)


@pytest.mark.parametrize("entry", ["start", "task"])
@pytest.mark.parametrize("authority", ["memory", "chat", "approval"])
@pytest.mark.parametrize("oversized", ["prompt", "payload"])
async def test_oversized_native_history_requires_fresh_agreement(chats, entry, authority, oversized):
    from app.core.agent_types import PermissionResultAllow, PermissionResultDeny

    sid = _native_request(chats, entry, "owner", "Start the review")
    _, seen, prompts, answer = chats
    if authority == "memory":
        _save("Use Opus for reviews.")
    else:
        if authority == "chat":
            _turn(sid, "user", "Use Opus for reviews")
        else:
            answer["result"] = PermissionResultAllow(updated_input={})
        assert (await _native_call(entry, "opus", "older"))[0]
        seen.clear()
        prompts.clear()
        answer["result"] = PermissionResultDeny(message="Denied")
    _turn(sid, "user", "Use Opus version 4" + (" " * 65536 if oversized == "prompt" else ""),
          payload={"attachment": "x" * 65536} if oversized == "payload" else None)
    ok, error = await _native_call(entry, "opus", "oversized")
    assert not ok and len(prompts) == 1 and not seen, error
    assert "history" in error


async def test_incomplete_search_cannot_reuse_or_persist_an_approval(chats, monkeypatch):
    from app.core.agent_types import PermissionResultAllow
    chats[3]["result"] = PermissionResultAllow(updated_input={})
    _turn("caller", "user", "start the review", profile="agent")
    assert not (await _start({**ARGS, "request_id": "earlier-yes", "model": "opus"})).is_error
    assert len(chats[2]) == 1
    _turn("caller", "user", "Use Opus 4.7", profile="agent")
    def failed_read(*args, **kwargs):
        raise RuntimeError("test incomplete history")
    monkeypatch.setattr(mo, "_typed", failed_read)
    for index in range(2):
        result = await _start({**ARGS, "request_id": f"incomplete-{index}", "model": "opus"})
        assert not result.is_error, result.text
        assert len(chats[2]) == index + 2
    assert not any("incomplete" in key for key in mo._APPROVED)
