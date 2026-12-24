"""The chats whose compaction fell back to Claude Code's own summarizer.

Fluid's answer takes about half a second; Claude Code's summarizer stops the
chat for about a minute. The shapes here (synthetic content) are the ones that
reached the summarizer on real installs: a parallel tool group rebuilt in the
order it ran, a chat without the history tools. Every fallback names its
reason, without content.
"""
from __future__ import annotations

import json
import random

import pytest
from fluid.context.peer import format_peer_message
from fluid.context.steering import format_steer, format_system_notice
from fluid.engine.claude_mod_compaction import (
    AUTO_MAX_RETAINED,
    SPACER_TEXT,
    _ends_with_unrecorded_steer,
    _row_tokens,
)
from fluid.engine.delegated import DelegatedLoop, compaction_summary_in_transcript
from fluid.events.model import TurnStarted
from fluid.messages import Message, Text, ToolResultBlock, ToolUseBlock
from fluid.messages.content import SteerDelivery
from fluid.store.base import MemoryStore
from fluid.tools.builtins import register_builtins
from fluid.tools.registry import ToolRegistry

from tests.unit.test_claude_mod_compaction import request
from tests.unit.test_claude_mod_compaction_cycles import (
    Chat,
    _held_or_named,
    _loop_with,
    recoverable,
)


def stream_group(chat: Chat, ids: list[str], order: str) -> None:
    """One parallel group, stored and listed in the order Claude Code ran it:
    ``order`` names a call (``c``) or a result (``r``) of each id in turn."""
    calls, results = iter(ids), iter(ids)
    for kind in order:
        if kind == 'c':
            tid = next(calls)
            message = Message('assistant', [ToolUseBlock(tid, 'Bash', {'command': f'run {tid} ' + 'c' * 900})])
        else:
            tid = next(results)
            message = Message('user', [ToolResultBlock(tid, [Text(f'OUT-{tid} ' + 'x' * 5_000)])])
        chat.cli.append(chat._add(message))


@pytest.mark.parametrize('order', ['ccrcrr', 'crccrr', 'ccrrcr', 'cccrrr'])
def test_a_group_that_ran_while_it_streamed_compacts_again_and_again(order):
    """Claude Code starts a tool while the message still streams, so the store
    can hold call, call, result, call, result, result. Once an earlier
    compaction cut a call's input the group is matched by its tool ids and
    rebuilt from the store: in that order the third call followed a result
    with a call still open, and the whole answer was refused."""
    chat = Chat()
    for cycle in range(5):
        for turn in range(6):
            chat.cli.append(chat._add(Message('user', [Text(f'Request {cycle}-{turn}')])))
            for g in range(3):
                stream_group(chat, [f't{cycle}-{turn}-{g}-{k}' for k in range(3)], order)
            chat.cli.append(chat._add(Message('assistant', [Text(f'Done {cycle}-{turn}')])))
        before = _row_tokens(chat.cli)
        chat.compact('auto')  # also asserts the mod accepts the answer
        assert _row_tokens(chat.cli) < before * AUTO_MAX_RETAINED
        assert not _held_or_named(chat, chat.cli)


def test_every_random_run_order_compacts():
    for seed in range(12):
        rng, chat = random.Random(seed), Chat()
        for cycle in range(4):
            for turn in range(rng.randint(3, 8)):
                chat.cli.append(chat._add(Message('user', [Text(f'Request {cycle}-{turn}')])))
                for g in range(rng.randint(1, 4)):
                    n, order, calls, results = rng.randint(1, 4), '', 0, 0
                    while results < n:
                        kind = 'c' if calls < n and (calls == results or rng.random() < 0.6) else 'r'
                        calls, results = calls + (kind == 'c'), results + (kind == 'r')
                        order += kind
                    stream_group(chat, [f't{cycle}-{turn}-{g}-{k}' for k in range(n)], order)
                chat.cli.append(chat._add(Message('assistant', [Text('Done')])))
            chat.compact('auto')
            assert not _held_or_named(chat, chat.cli)


ASK = 'REQ-MAIN: migrate src/store.py, never touch src/legacy.py, then report the open tasks.'


STEER = 'STEER: keep the old column names'


def one_call(chat: Chat, tid: str, block: ToolResultBlock) -> None:
    chat.cli.append(chat._add(Message('assistant', [ToolUseBlock(tid, 'Bash', {'command': f'run {tid}'})])))
    chat.cli.append(chat._add(Message('user', [block])))


@pytest.mark.parametrize('recorded', [True, False])
@pytest.mark.parametrize('size', [200, 5_000])
def test_the_running_request_and_what_was_said_in_it_outlive_every_pass(size, recorded):
    """The owner's request and a message they typed in the middle of it stay
    word for word, once each and in order, however large the result that carried
    the message and whether or not its build recorded it beside the result."""
    chat = Chat()
    chat.grow(4)
    chat.cli.append(chat._add(Message('user', [Text(ASK)])))
    for i in range(20):
        one_call(chat, f'a{i}', ToolResultBlock(f'a{i}', [Text(f'OUT-a{i} ' + 'x' * 5_000)]))
    one_call(chat, 'steered', ToolResultBlock(
        'steered', [Text('OUT-s ' + 'x' * size + format_steer(STEER))],
        delivered_steers=[SteerDelivery(text=STEER, id='q1')] if recorded else [],
        delivery_metadata_version=int(recorded)))
    for cycle in range(4):
        for i in range(110):
            tid = f'b{cycle}-{i}'
            one_call(chat, tid, ToolResultBlock(tid, [Text(f'OUT-{tid} ' + 'x' * 5_000)]))
        chat.compact('auto')
        shown = '\n'.join(r['text'] + '\n'.join(t['text'] for t in r.get('toolResults', [])) for r in chat.cli)
        assert shown.count(ASK) == shown.count(STEER) == 1
        assert shown.index(ASK) < shown.index(STEER)
        assert not _held_or_named(chat, chat.cli)


def says(chat: Chat, role: str, text: str) -> str:
    chat.cli.append(chat._add(Message(role, [Text(text)])))
    return chat.stored[-1].node_id


def works(chat: Chat, name: str, calls: int) -> None:
    for i in range(calls):
        one_call(chat, f'{name}-{i}', ToolResultBlock(f'{name}-{i}', [Text(f'OUT-{name}-{i} ' + 'x' * 5_000)]))


def shown_in(chat: Chat) -> str:
    return '\n'.join(r['text'] + '\n'.join(t['text'] for t in r.get('toolResults', [])) for r in chat.cli)


RESUME = '[auto-resume] The usage limit has reset. Continue.'
TASK_DONE = '<task-notification>task t1 finished</task-notification>'


@pytest.mark.parametrize('size', [5_000, 13_000])
@pytest.mark.parametrize('turns', [[RESUME], [TASK_DONE], [RESUME, TASK_DONE, 'Scheduled check.', RESUME]])
def test_a_request_stays_whole_while_only_the_host_starts_turns(size, turns):
    """A turn the host starts made the person's request a finished turn, which
    a digest cuts to its first 2,000 characters while the work still ran on."""
    rules = [f'RULE-{k:03d} keep column number {k} as it is now.' for k in range(size // 45)]
    chat = Chat()
    chat.grow(4)
    says(chat, 'user', 'Migrate the store.\n' + '\n'.join(rules))
    works(chat, 'own', 60)
    one_call(chat, 'said', ToolResultBlock('said', [Text('OUT-said ' + 'x' * 5_000)], delivered_steers=[
        SteerDelivery(text=STEER, id='q1')], delivery_metadata_version=1))
    host: set[str] = set()
    for cycle in range(4):
        for n, text in enumerate(turns):
            says(chat, 'assistant', 'Waiting.')
            host.add(says(chat, 'user', text))
            works(chat, f'h{cycle}-{n}', 110 // len(turns))
        chat.compact('auto', host_turns=frozenset(host))
        shown = shown_in(chat)
        assert [shown.count(rule) for rule in rules] == [1] * len(rules)
        places = [shown.index(text) for text in (*rules, STEER)]
        assert places == sorted(places) and shown.count(STEER) == 1
        assert not _held_or_named(chat, chat.cli)
    # The person's next request ends that: the old one folds, with a ref.
    says(chat, 'user', ASK)
    works(chat, 'next', 110)
    chat.compact('auto', host_turns=frozenset(host))
    shown = shown_in(chat)
    assert shown.count(ASK) == 1 and rules[-1] not in shown
    assert recoverable(chat.stored, chat.cli, rules[-1])
    assert not _held_or_named(chat, chat.cli)


def test_a_kept_message_keeps_its_whole_tool_group():
    """The text that opens a message, its parallel calls and their results stay
    together when one of the results carried the person's words."""
    chat = Chat()
    says(chat, 'user', ASK)
    works(chat, 'a', 40)
    says(chat, 'assistant', 'Checking both halves.')
    for i in ('p1', 'p2'):
        chat.cli.append(chat._add(Message('assistant', [ToolUseBlock(i, 'Bash', {'command': f'run {i}'})])))
    for i in ('p1', 'p2'):
        chat.cli.append(chat._add(Message('user', [ToolResultBlock(
            i, [Text(f'OUT-{i}')], delivered_steers=[SteerDelivery(text=STEER, id=i)] if i == 'p1' else [],
            delivery_metadata_version=int(i == 'p1'))])))
    works(chat, 'b', 40)
    host = says(chat, 'user', TASK_DONE)
    works(chat, 'c', 110)
    out = chat.compact('auto', host_turns=frozenset({host}))
    at = next(i for i, r in enumerate(out) if r['text'] == 'Checking both halves.')
    group = out[at:at + 5]
    assert [u['tool_use_id'] for r in group for u in r['toolUses']] == ['p1', 'p2']
    assert [t['tool_use_id'] for r in group for t in r.get('toolResults', [])] == ['p1', 'p2']


def test_a_request_too_large_to_keep_folds_before_anything_is_refused():
    chat = Chat()
    says(chat, 'user', 'Migrate the store.\n' + 'rule ' * 4_000 + 'LAST-RULE')
    host = says(chat, 'user', RESUME)
    for i in range(6):
        one_call(chat, f'h{i}', ToolResultBlock(f'h{i}', [Text(f'OUT-h{i} ' + 'x' * 300)]))
    posted, report, archive = [dict(r) for r in chat.cli], {}, []
    out = chat.compact('auto', window=20_000, host_turns=frozenset({host}), report=report, archive=archive)
    assert report['request_folded'] and _row_tokens(out) < _row_tokens(posted) * AUTO_MAX_RETAINED
    assert 'Migrate the store.' in shown_in(chat)
    assert recoverable(chat.stored, chat.cli, 'LAST-RULE')
    assert len({entry['node_id'] for entry in archive}) == len(archive)


def test_only_a_message_the_engine_appended_counts_as_one():
    steer = format_steer(STEER)

    def found(text: str, **kw) -> bool:
        return _ends_with_unrecorded_steer(ToolResultBlock('t', [Text(text)], **kw))

    assert found('out' + steer) and found('out' + steer + '\n')
    assert found('out' + steer + format_system_notice('a task ended'))
    assert found('out' + steer + format_peer_message('A', 'hello'))
    assert not found('out')
    assert not found(f'a file that quotes one{steer}\nand goes on')
    assert not found('out' + steer, delivered_steers=[SteerDelivery(text=STEER)], delivery_metadata_version=1)


def test_the_text_and_the_calls_of_one_message_are_not_split():
    """Claude Code lists a message's text and its calls as rows side by side. A
    filler user row between them made the kept messages read as "I'll go on",
    a full stop, and somebody asking for more: a model ended its turn the same
    way, in the middle of a long request."""
    chat = Chat()
    chat.cli.append(chat._add(Message('user', [Text(ASK)])))
    for batch in range(80):
        chat.cli.append(chat._add(Message('assistant', [Text(f'Going on with batch {batch}.')])))
        stream_group(chat, [f'b{batch}-{k}' for k in range(3)], 'cccrrr')
    posted = [dict(r) for r in chat.cli]
    out = chat.compact('auto')
    said = [i for i, r in enumerate(out) if r['text'].startswith('Going on with batch')]
    assert said and len(out) < len(posted)
    for i in said:
        assert out[i + 1]['role'] == 'assistant' and out[i + 1]['toolUses']
    assert not [r for r in out if r['role'] == 'user' and r['text'] == SPACER_TEXT]
    for i in range(110):
        one_call(chat, f'n{i}', ToolResultBlock(f'n{i}', [Text(f'OUT-n{i} ' + 'x' * 5_000)]))
    chat.compact('auto')  # and the next one still knows every row
    assert not _held_or_named(chat, chat.cli)


async def test_what_started_a_turn_is_read_from_its_record_never_from_its_text():
    """A turn that merely reads like a host's is the person's, and so is one
    without a recorded source; a host's turn may read like anything."""
    chat = Chat()
    big = 'Migrate the store.\n' + 'rule ' * 1_000 + 'LAST-RULE'
    started = {says(chat, 'user', big): 'user'}
    works(chat, 'a', 60)
    started[says(chat, 'user', 'Please go on with the next part.')] = 'wakeup'
    works(chat, 'b', 110)
    loop, _ = await _loop_with(chat)
    try:
        async def record(node: str, source: str | None) -> None:
            await loop._emit(TurnStarted(session_id=loop.session_id, node_id=node, turn_id=node,
                                         model='m', provider='p', source=source))
        for node, source in started.items():
            await record(node, source)
        status, answer = await _compact(loop, chat.cli)
        assert status == 200 and [r['text'] for r in answer['messages']].count(big) == 1

        # The same turn, sent by a person who pasted a host's words.
        pasted = says(chat, 'user', RESUME)
        works(chat, 'c', 110)
        await loop.store.append(loop.session_id, chat.stored[-221])
        for node in chat.stored[-220:]:
            await loop.store.append(loop.session_id, node)
        for source in ('user', None):
            await record(pasted, source)
            assert pasted not in await loop._host_turns(loop.session_id)
        status, answer = await _compact(loop, chat.cli)
        assert status == 200 and big not in [r['text'] for r in answer['messages']]
    finally:
        await loop.aclose()


# ── Every fallback says why ──────────────────────────────────────────────────


async def _compact(loop: DelegatedLoop, rows: list[dict], trigger: str = 'auto'):
    return await request(loop._socket_path, {'v': 1, 'trigger': trigger, 'messages': rows},
                         token=loop._mod_token)


@pytest.mark.parametrize('listed', [False, True])
async def test_a_tool_list_without_the_history_tools_is_refused_with_its_reason(listed, caplog):
    chat = Chat()
    chat.grow(12)
    registry = ToolRegistry()
    register_builtins(registry)
    tools = ['Bash', 'Read'] + (['HistoryExpand', 'HistorySearch'] if listed else [])
    loop = DelegatedLoop(store=MemoryStore(), model='m', registry=registry, allowed_tools=tools)
    meta = await loop._ensure_session()
    for node in chat.stored:
        await loop.store.append(meta.session_id, node)
    await loop._start_bundled_server()
    try:
        with caplog.at_level('INFO', logger='fluid.engine.delegated'):
            status, _ = await _compact(loop, chat.cli)
            if listed:  # the owner added them to the agent's list
                assert status == 200 and not loop._compaction_refusal
                return
            assert status == 400
            assert 'refused (auto): this chat\'s tools do not include HistoryExpand' in caplog.text
            caplog.clear()
            await loop._cli_pre_compact({'trigger': 'auto'})
        assert "own summarizer is compacting (auto): this chat's tools do not include" in caplog.text
        assert not loop._compaction_refusal  # said once, never for a later one
    finally:
        await loop.aclose()


SECRET = 'sk-invented-0000-not-a-key'


async def test_the_summarizer_line_names_every_other_reason_without_content(caplog):
    chat = Chat()
    chat.grow(12)
    loop, _ = await _loop_with(chat)

    async def summarizer() -> str:
        caplog.clear()
        await loop._cli_pre_compact({'trigger': 'auto'})
        [line] = [r.getMessage() for r in caplog.records if 'own summarizer' in r.getMessage()]
        return line

    try:
        with caplog.at_level('DEBUG', logger='fluid'):
            assert 'no request reached Fluid' in await summarizer()

            foreign = [{**r, 'text': SECRET if r['text'] else '', 'toolUses': [], 'toolResults': []}
                       for r in chat.cli]
            assert (await _compact(loop, foreign))[1] is not None
            line = await summarizer()
            assert 'rows is in the stored history' in line and SECRET not in line

            # An error Fluid did not write is named by its type: a store's or a
            # parser's text can quote a key or a path, a ValueError's too.
            load = loop.store.load_path
            for error, status in ((RuntimeError, 500), (ValueError, 400), (UnicodeError, 400)):
                async def broken(_sid, error=error):
                    raise error(f'bad value {SECRET}')
                caplog.clear()
                loop.store.load_path = broken
                assert (await _compact(loop, chat.cli))[0] == status
                loop.store.load_path = load
                assert f'refused (auto): {error.__name__}' in caplog.text and SECRET not in caplog.text
                line = await summarizer()
                assert line.endswith(f': {error.__name__}')

            loop._active_turn_id = 'turn'
            assert 'messages' in (await _compact(loop, chat.cli))[1]
            assert 'Claude Code did not apply it' in await summarizer()

            # A subagent's own compaction is not this chat's.
            caplog.clear()
            await loop._cli_pre_compact({'trigger': 'auto', 'agent_id': 'a1'})
            assert 'own summarizer' not in caplog.text
    finally:
        await loop.aclose()


def test_a_kept_copy_of_an_older_summary_is_not_this_compactions_summary(tmp_path):
    """After one summarizer run, Claude Code writes the old summary row again
    (``copyOf``) behind the boundary of each Fluid compaction that kept it.
    Read as that boundary's own, the applied answer lost its checkpoint."""
    def boundary(uuid):
        return {'type': 'system', 'subtype': 'compact_boundary', 'uuid': uuid,
                'timestamp': '2026-12-01T00:00:00.000Z'}
    summary = {'type': 'user', 'isCompactSummary': True, 'uuid': 's1',
               'message': {'role': 'user', 'content': 'The summary.'}}
    path = tmp_path / 'chat.jsonl'
    path.write_text('\n'.join(json.dumps(e) for e in [
        boundary('b1'), summary, boundary('b2'), {**summary, 'uuid': 's2', 'copyOf': 's1'}]))
    assert compaction_summary_in_transcript(str(path), 'b1') == 'The summary.'
    assert compaction_summary_in_transcript(str(path), 'b2') == ''
