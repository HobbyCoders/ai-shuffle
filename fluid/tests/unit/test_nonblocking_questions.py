"""Nonblocking questions through the real tool producer and durable engines."""
import asyncio
import io
import json

import pytest

from fluid.cli.repl import Repl, stream_turn
from fluid.engine.delegated import DelegatedLoop
from fluid.engine.native import NativeLoop
from fluid.events import (
    Interrupt, QuestionAnswered, QuestionRequest,
    RespondQuestion, ToolResult, TurnComplete, UserTurn,
)
from fluid.messages import ToolResultBlock
from fluid.permissions.engine import PermissionEngine
from fluid.store.base import MemoryStore
from fluid.store.jsonl import JsonlStore
from fluid.tools.builtins import ask_user
from fluid.tools.mcp.bundled_server import _answer
from fluid.tools.registry import ToolOutcome, ToolRegistry, ToolSpec
from tests.unit.test_tool_loop import ScriptedProvider, _text, _tool

QUESTIONS = [{"question": "Which region?", "options": [
    {"label": "eu-west"}, {"label": "us-east"},
]}]


def ask():
    return _tool("ask-call", "AskUser", json.dumps({"questions": QUESTIONS}))


def make_loop(provider, store=None, sid=None):
    registry = ToolRegistry()
    registry.register_builtin(ask_user.SPEC, ask_user.handler)
    return NativeLoop(provider=provider, store=store or MemoryStore(),
                      session_id=sid, model="test-model", registry=registry,
                      permissions=PermissionEngine("never_ask"))


async def test_post_continue_finish_then_answer_wakes_once():
    provider = ScriptedProvider([ask(), _tool("work", "Work", "{}"),
                                 _text("waiting for decision"), _text("answered")])
    loop = make_loop(provider)
    loop.question_timeout = 0  # Applies only to generic MRTR, never posted questions.
    worked = []

    async def work(input, ctx):
        worked.append(True)
        return ToolOutcome(text="independent work completed")

    loop.registry.register_builtin(ToolSpec(name="Work", description="work", input_schema={}), work)
    await loop.submit(UserTurn(content="start"))
    await asyncio.wait_for(loop.wait_turn(), 5)
    assert worked == [True]
    question, = await loop.pending_questions()
    assert question.nonblocking and question.tool_use_id == "ask-call"
    result = next(e for e in loop.bus.log(loop.session_id)
                  if isinstance(e, ToolResult) and e.name == "AskUser")
    assert json.loads(result.output)["request_ids"] == [question.request_id]
    assert provider.calls == 3
    await loop.submit(RespondQuestion(request_id=question.request_id, answer="1", user_answered=True))
    await asyncio.wait_for(loop.wait_turn(), 5)
    assert provider.calls == 4
    text = provider.requests[-1].messages[-1].text()
    assert "eu-west" in text and "[user interjection" in text
    await loop.submit(RespondQuestion(request_id=question.request_id, answer="2", user_answered=True))
    await loop.wait_turn()
    assert provider.calls == 4
    assert not await loop.pending_questions()
    assert not await loop.pending_question_answers()
    await loop.aclose()


async def test_batch_is_one_durable_request_and_one_answer_after_reopen(tmp_path):
    questions = QUESTIONS + [
        {"question": "Extras?", "multiSelect": True,
         "options": [{"label": "Logs"}, {"label": "Metrics"}]},
        {"question": "Notes?"},
    ]
    provider = ScriptedProvider([
        _tool("ask-call", "AskUser", json.dumps({"questions": questions})), _text("waiting"),
    ])
    store = JsonlStore(tmp_path)
    loop = make_loop(provider, store)
    await loop.submit(UserTurn(content="start"))
    await asyncio.wait_for(loop.wait_turn(), 5)
    question, = await loop.pending_questions()
    assert question.schema == {"questions": questions}
    assert all(q["question"] in question.message for q in questions)
    result = next(e for e in loop.bus.log(loop.session_id)
                  if isinstance(e, ToolResult) and e.name == "AskUser")
    assert json.loads(result.output)["request_ids"] == [question.request_id]
    sid = loop.session_id
    await loop.aclose()

    resumed = ScriptedProvider([_text("received")])
    reopened = make_loop(resumed, JsonlStore(tmp_path), sid)
    try:
        pending, = await reopened.pending_questions()
        assert pending.schema == {"questions": questions}
        await reopened.submit(RespondQuestion(
            request_id=pending.request_id,
            answer="Region: eu-west; Extras: Logs, Metrics; Notes: custom text",
            user_answered=True,
        ))
        await asyncio.wait_for(reopened.wait_turn(), 5)
        assert resumed.calls == 1
        assert "Region: eu-west; Extras: Logs, Metrics; Notes: custom text" in resumed.requests[-1].messages[-1].text()
        assert not await reopened.pending_questions()
        assert not await reopened.pending_question_answers()
    finally:
        await reopened.aclose()


async def test_midturn_delivery_uses_persisted_tool_result_not_an_extra_turn():
    entered, release = asyncio.Event(), asyncio.Event()
    provider = ScriptedProvider([ask(), _tool("work", "Work", "{}"), _text("done")])
    loop = make_loop(provider)

    async def work(input, ctx):
        entered.set()
        await release.wait()
        return ToolOutcome(text="worked")

    loop.registry.register_builtin(ToolSpec(name="Work", description="work", input_schema={}), work)
    await loop.submit(UserTurn(content="start"))
    await asyncio.wait_for(entered.wait(), 5)
    question, = await loop.pending_questions()
    await loop.submit(RespondQuestion(request_id=question.request_id, answer="2", user_answered=True))
    release.set()
    await asyncio.wait_for(loop.wait_turn(), 5)
    assert provider.calls == 3
    result_block = provider.requests[-1].messages[-1].content[-1]
    assert "us-east" in "".join(part.text for part in result_block.content)
    assert not await loop.pending_question_answers()
    history = await loop.store.load_path(loop.session_id)
    assert any("us-east" in part.text for n in history
               for block in n.message.content if hasattr(block, "content")
               for part in block.content if hasattr(part, "text"))
    await loop.aclose()


async def test_reopen_host_owned_answer_stop_and_explicit_next_turn(tmp_path):
    store = JsonlStore(tmp_path)
    loop = make_loop(ScriptedProvider([ask(), _text("done")]), store)
    await loop.submit(UserTurn(content="start"))
    await loop.wait_turn()
    question, = await loop.pending_questions()
    sid = loop.session_id
    await loop.submit(Interrupt())
    await loop.aclose()
    provider = ScriptedProvider([_text("answer used")])
    reopened = make_loop(provider, JsonlStore(tmp_path), sid)
    assert [q.request_id for q in await reopened.pending_questions()] == [question.request_id]
    await reopened.submit(RespondQuestion(request_id=question.request_id, answer="1",
                                         user_answered=True, wake=False))
    await reopened.wait_turn()
    assert provider.calls == 0
    await reopened.aclose()
    final = make_loop(provider, JsonlStore(tmp_path), sid)
    await final.submit(UserTurn(content="continue"))
    await final.wait_turn()
    assert "eu-west" in provider.requests[-1].messages[-1].text()
    assert not await final.pending_question_answers()
    await final.aclose()


@pytest.mark.parametrize("external", [False, True])
async def test_unattributed_and_externally_delivered_answers(external):
    provider = ScriptedProvider([ask(), _text("done"), _text("followup")])
    loop = make_loop(provider)
    await loop.submit(UserTurn(content="start"))
    await loop.wait_turn()
    q, = await loop.pending_questions()
    await loop.submit(RespondQuestion(request_id=q.request_id, answer="policy answer",
                                     external_delivery=external))
    await loop.wait_turn()
    assert provider.calls == (2 if external else 3)
    if not external:
        text = provider.requests[-1].messages[-1].text()
        assert "[harness notice" in text and "[user interjection" not in text
    assert not await loop.pending_question_answers()
    await loop.aclose()


async def test_answer_during_terminal_publication_is_not_lost():
    provider = ScriptedProvider([ask(), _text("done"), _text("followup")])
    loop = make_loop(provider)
    emit = loop._emit

    async def during_terminal(event):
        if isinstance(event, TurnComplete) and provider.calls == 2:
            q, = await loop.pending_questions()
            await loop.submit(RespondQuestion(request_id=q.request_id, answer="1", user_answered=True))
        return await emit(event)

    loop._emit = during_terminal
    await loop.submit(UserTurn(content="start"))
    await asyncio.wait_for(loop.wait_turn(), 5)
    assert provider.calls == 3
    assert not await loop.pending_question_answers()
    await loop.aclose()


async def test_stop_accepts_answer_without_restarting():
    provider = ScriptedProvider([ask(), _text("done"), _text("followup")])
    loop = make_loop(provider)
    await loop.submit(UserTurn(content="start"))
    await loop.wait_turn()
    q, = await loop.pending_questions()
    await loop.submit(Interrupt())
    await loop.submit(RespondQuestion(request_id=q.request_id, answer="1", user_answered=True))
    await loop.wait_turn()
    assert provider.calls == 2
    assert len(await loop.pending_question_answers()) == 1
    await loop.submit(UserTurn(content="continue"))
    await loop.wait_turn()
    assert provider.calls == 3
    await loop.aclose()


async def test_bundled_delegated_builtin_posts_without_mrtr():
    registry = ToolRegistry()
    registry.register_builtin(ask_user.SPEC, ask_user.handler)
    loop = DelegatedLoop(store=MemoryStore(), model="test", registry=registry)
    result = await _answer(registry, loop.ctx, {
        "op": "call", "name": "AskUser", "arguments": {"questions": QUESTIONS},
    })
    assert not result["is_error"]
    q, = await loop.pending_questions()
    assert json.loads(result["text"])["request_ids"] == [q.request_id]
    await loop.submit(RespondQuestion(request_id=q.request_id, answer="1", wake=False))
    assert len(await loop.pending_question_answers()) == 1
    await loop.aclose()


async def test_repl_does_not_auto_answer_persistent_questions():
    provider = ScriptedProvider([ask(), _text("done"), _text("followup")])
    loop = make_loop(provider)
    sid = (await loop._ensure_session()).session_id
    out = io.StringIO()

    async def forbidden(event):
        raise AssertionError("persistent questions must not block the renderer")

    await stream_turn(loop, sid, "start", out=out, on_question=forbidden)
    q, = await loop.pending_questions()
    assert "/answer " + q.request_id in out.getvalue()
    repl = Repl(loop, sid, out=out)
    await repl.dispatch_slash("/questions")
    await repl.dispatch_slash(f"/answer {q.request_id} 1")
    await loop.wait_turn()
    assert "eu-west" in provider.requests[-1].messages[-1].text()
    await loop.aclose()


async def test_one_shot_run_off_tty_answers_askuser_in_the_same_turn(monkeypatch):
    """`fluid run` piped (a benchmark container): nobody can answer, so the
    model learns that in the same turn and continues; nothing is left posted."""
    import sys

    from fluid.cli.__main__ import run_once
    from fluid.cli.prompt import default_base_prompt
    from fluid.config.loader import BUILTIN_DEFAULTS
    from fluid.config.model import HarnessConfig

    monkeypatch.setattr(sys, "stdin", io.StringIO())  # not a terminal
    config = HarnessConfig.from_dict(BUILTIN_DEFAULTS)
    provider = ScriptedProvider([ask(), _text("Went with eu-west (assumed).")])
    store = MemoryStore()
    sid = (await store.create_session()).session_id
    out = io.StringIO()

    rc = await run_once(config, store, "deploy it", provider=provider, out=out, session_id=sid)

    assert rc == 0
    assert provider.calls == 2  # the model continued in the same turn
    result_block = provider.requests[-1].messages[-1].content[-1]
    answer = "".join(part.text for part in result_block.content)
    assert answer == ask_user.NO_USER_ANSWER
    assert "recommended option" in answer and "queued" not in answer
    assert "Went with eu-west (assumed)." in out.getvalue()
    assert "/answer" not in out.getvalue()
    events = await store.events_since(sid, 0)
    assert not any(isinstance(e, QuestionRequest) for e in events)

    # What the model was shown never promises an answer.
    request = provider.requests[0]
    system = request.system if isinstance(request.system, str) else "\n".join(
        str(b.get("text", "")) for b in request.system)
    description = next(t["description"] for t in request.tools if t["name"] == "AskUser")
    for text in (system, description):
        assert ask_user.UNATTENDED_RULE in text
        assert "answers arrive" not in text.lower()
    # Nor does any other section tell it to stop for a human: asked in prose,
    # the question would end the run unanswered.
    stop_for_user = (
        "stop and ask", "Ask before acting", "need the user's go-ahead",
        "blocked on something only the user can provide",
    )
    assert not [s for s in stop_for_user if s in system]
    assert "never end a turn to wait for a decision" in system
    # A missing prerequisite is not authorization to change a shared machine.
    assert "install it inside the checkout or a temporary directory first" in system
    assert "is part of the task" not in system
    # ...and a shared change the task did authorize is not reported as a blocker.
    assert "When no local alternative works" not in system
    assert "neither a local install nor a shared change permitted this way" in system
    # An attended session (chat, a run on a terminal) keeps posting, and its
    # prompt keeps the stop-and-ask wording.
    attended = default_base_prompt(config)
    assert all(s in attended for s in stop_for_user)
    assert "Answers arrive automatically" in attended
    assert "Answers arrive automatically" in ask_user.SPEC.description


async def test_delegated_native_question_control_posts_and_idle_answer_wakes(tmp_path):
    from fluid.events import PermissionRequest
    from tests.unit.test_delegated import _make_loop

    loop = _make_loop("q", store=JsonlStore(tmp_path))
    await loop.submit(UserTurn(content="start"))
    await asyncio.wait_for(loop.wait_turn(), 5)
    q, = await loop.pending_questions()
    events = await loop.store.events_since(loop.session_id, 0)
    assert not any(isinstance(e, PermissionRequest) for e in events)
    queued = [e for e in events if isinstance(e, ToolResult) and '"status": "queued"' in e.output]
    assert len(queued) == 1 and not queued[0].is_error
    history = await loop.store.load_path(loop.session_id)
    blocks = [b for n in history for b in n.message.content
              if isinstance(b, ToolResultBlock) and b.tool_use_id == queued[0].tool_use_id]
    assert len(blocks) == 1 and not blocks[0].is_error
    await loop.submit(RespondQuestion(request_id=q.request_id, answer="eu-west", user_answered=True))
    await asyncio.wait_for(loop.wait_turn(), 5)
    history = await loop.store.load_path(loop.session_id)
    assert any("eu-west" in n.message.text() for n in history)
    assert not await loop.pending_question_answers()
    await loop.aclose()


@pytest.mark.parametrize("result", ["invalid", "different_id", "denied"])
async def test_delegated_question_normalization_preserves_real_errors(result):
    from tests.unit.test_delegated import _make_loop

    loop = _make_loop("q", extra_env={"FAKE_CLAUDE_QUESTION_RESULT": result})
    try:
        await loop.submit(UserTurn(content="start"))
        await asyncio.wait_for(loop.wait_turn(), 5)
        results = [e for e in await loop.store.events_since(loop.session_id, 0)
                   if isinstance(e, ToolResult)]
        assert len(results) == 1 and results[0].is_error
        history = await loop.store.load_path(loop.session_id)
        blocks = [b for n in history for b in n.message.content if isinstance(b, ToolResultBlock)]
        assert len(blocks) == 1 and blocks[0].is_error
        assert bool(await loop.pending_questions()) == (result != "invalid")
    finally:
        await loop.aclose()


async def test_question_persistence_failure_never_returns_queued():
    loop = make_loop(ScriptedProvider([ask(), _text("done")]))
    append = loop.store.append_event

    async def fail(sid, event):
        if isinstance(event, QuestionRequest):
            raise OSError("disk full")
        return await append(sid, event)

    loop.store.append_event = fail
    await loop.submit(UserTurn(content="start"))
    await loop.wait_turn()
    results = [e for e in loop.bus.log(loop.session_id) if isinstance(e, ToolResult)]
    assert results and results[0].is_error
    assert '"status": "queued"' not in results[0].output
    assert not await loop.pending_questions()
    await loop.aclose()


async def test_concurrent_duplicate_answers_are_accepted_once():
    loop = make_loop(ScriptedProvider([ask(), _text("done")]))
    await loop.submit(UserTurn(content="start"))
    await loop.wait_turn()
    q, = await loop.pending_questions()
    await asyncio.gather(*(loop.submit(RespondQuestion(
        request_id=q.request_id, answer=str(i), wake=False,
    )) for i in range(8)))
    answers = [e for e in loop.bus.log(loop.session_id) if isinstance(e, QuestionAnswered)]
    assert len(answers) == 1
    await loop.aclose()


async def test_reopen_queries_do_not_wake_until_host_resumes_delivery(tmp_path):
    loop = make_loop(ScriptedProvider([ask(), _text("done")]), JsonlStore(tmp_path))
    await loop.submit(UserTurn(content="start"))
    await loop.wait_turn()
    q, = await loop.pending_questions()
    sid = loop.session_id
    await loop.submit(Interrupt())
    await loop.submit(RespondQuestion(request_id=q.request_id, answer="1", user_answered=True))
    await loop.aclose()
    provider = ScriptedProvider([_text("answer consumed")])
    reopened = make_loop(provider, JsonlStore(tmp_path), sid)
    assert not await reopened.pending_questions()
    assert len(await reopened.pending_question_answers()) == 1
    await reopened.wait_turn()
    assert provider.calls == 0
    await reopened.resume_question_delivery()
    await asyncio.wait_for(reopened.wait_turn(), 5)
    assert provider.calls == 1
    assert "eu-west" in provider.requests[-1].messages[-1].text()
    await reopened.aclose()


async def test_external_retirement_after_automatic_wake_queued_starts_no_empty_turn():
    provider = ScriptedProvider([ask(), _text("done"), _text("unexpected")])
    loop = make_loop(provider)
    await loop.submit(UserTurn(content="start"))
    await loop.wait_turn()
    q, = await loop.pending_questions()
    await loop.submit(RespondQuestion(request_id=q.request_id, answer="1", user_answered=True))
    await loop.submit(RespondQuestion(request_id=q.request_id, answer="1", user_answered=True,
                                     external_delivery=True))
    await loop.wait_turn()
    assert provider.calls == 2
    await loop.aclose()
