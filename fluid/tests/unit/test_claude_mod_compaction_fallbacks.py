"""The chats whose compaction fell back to Claude Code's own summarizer.

Fluid's answer takes about half a second; Claude Code's summarizer stops the
chat for about a minute. The shapes here (synthetic content) are the ones that
reached the summarizer on real installs: a parallel tool group rebuilt in the
order it ran, one long request of small calls, a chat without the history
tools. Every fallback names its reason, without content.
"""
from __future__ import annotations

import json
import random

import pytest
from fluid.context.steering import format_steer
from fluid.engine.claude_mod_compaction import (
    AUTO_MAX_RETAINED,
    SPACER_TEXT,
    NothingToCompact,
    _retained,
    _row_tokens,
    compact_messages,
)
from fluid.engine.delegated import DelegatedLoop, compaction_summary_in_transcript
from fluid.messages import Message, Text, ToolResultBlock, ToolUseBlock
from fluid.store.base import MemoryStore
from fluid.tools.builtins import register_builtins
from fluid.tools.registry import ToolRegistry

from tests.unit.test_claude_mod_compaction import assert_mod_accepts, request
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


def steps(chat: Chat, first: int, last: int, *, steer_at: int | None = None) -> None:
    """Small calls of one running request: too small to trim one by one."""
    for n in range(first, last):
        text = f'OUT-{n} src/part_{n}.py ' + 'x' * 180
        if n == steer_at:
            text += format_steer('STEER: keep the old column names')
        chat.cli.append(chat._add(Message('assistant', [
            ToolUseBlock(f's{n}', 'Bash', {'command': f'check src/part_{n}.py ' + 'c' * 180})])))
        chat.cli.append(chat._add(Message('user', [ToolResultBlock(f's{n}', [Text(text)])])))


def long_request(calls: int, **kw) -> Chat:
    chat = Chat()
    chat.cli.append(chat._add(Message('user', [Text(ASK)])))
    steps(chat, 0, calls, **kw)
    return chat


def test_one_long_request_of_small_calls_is_compacted_by_a_second_pass():
    chat = long_request(900)
    posted = [dict(r) for r in chat.cli]
    with pytest.raises(NothingToCompact) as caught:  # what fell back until now
        compact_messages(posted, chat.stored, trigger='auto', last_resort=False)
    assert 'kept, at most 75% allowed' in str(caught.value) and 'OUT-' not in str(caught.value)

    report, checkpoint, archive = {}, {}, []
    out = compact_messages(posted, chat.stored, trigger='auto', report=report,
                           checkpoint=checkpoint, archive=archive)
    assert_mod_accepts(out, posted)
    assert report['second_pass']
    # Real room, not a token cut: the next compaction is far away.
    assert _row_tokens(posted) > 100_000
    assert _retained(posted, out) < 0.5
    # What must survive: the request in its own words, the newest work as it
    # was, and every older message by a ref that reads back.
    assert any(r['text'] == ASK for r in out)
    assert out[-20:] == posted[-20:]
    assert not _held_or_named(chat, out)
    assert recoverable(chat.stored, out, 'OUT-5 src/part_5.py')
    assert checkpoint['rows'] and len({e['node_id'] for e in archive}) == len(archive)
    # The stored messages are not marked by it.
    assert all(b.delivery_metadata_version == 0 for n in chat.stored for b in n.message.content
               if isinstance(b, ToolResultBlock))


def test_a_long_request_does_not_end_in_a_run_of_tiny_compactions():
    chat, n, kept = long_request(900), 900, []
    for _ in range(3):
        chat.compact('auto')
        kept.append(_row_tokens(chat.cli))
        steps(chat, n, n + 600)
        n += 600
        assert any(r['text'] == ASK for r in chat.cli)
        assert not _held_or_named(chat, chat.cli)
    assert max(kept) < 1.5 * kept[0]


def test_an_owner_message_inside_an_old_result_keeps_its_place():
    """A result of an older build can carry the owner's mid-turn message with
    no record of it: its calls are never digested by the second pass."""
    chat = long_request(900, steer_at=300)
    out = compact_messages([dict(r) for r in chat.cli], chat.stored, trigger='auto')
    shown = [t['text'] for r in out for t in r.get('toolResults', []) if t['tool_use_id'] == 's300']
    assert shown and 'STEER: keep the old column names' in shown[0]


def test_the_running_request_stays_between_older_folds_and_its_own_digests():
    """Older turns fold into an epoch before the request, its finished calls
    into epochs after it. Merging those would fold the request too."""
    chat = Chat()
    chat.grow(20)
    chat.cli.append(chat._add(Message('user', [Text(ASK)])))
    n = 0
    for _ in range(2):
        steps(chat, n, n + 700)
        n += 700
        out = chat.compact('auto')
        assert [r['text'] for r in out].count(ASK) == 1
        assert not _held_or_named(chat, chat.cli)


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
    steps(chat, 0, 400)
    chat.compact('auto')  # and the next one still knows every row
    assert not _held_or_named(chat, chat.cli)


def test_only_a_compaction_that_would_be_summarized_takes_the_second_pass():
    chat = long_request(900)
    posted = [dict(r) for r in chat.cli]
    for kwargs in ({'trigger': 'manual'}, {'trigger': 'plugin'}):
        report: dict = {}
        try:
            compact_messages(posted, chat.stored, report=report, **kwargs)
        except NothingToCompact:
            pass
        assert 'second_pass' not in report
    # An ordinary automatic one is answered by the usual pass alone.
    chat, report = Chat(), {}
    chat.grow(12)
    compact_messages([dict(r) for r in chat.cli], chat.stored, trigger='auto', report=report)
    assert 'second_pass' not in report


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
        with caplog.at_level('INFO', logger='fluid.engine.delegated'):
            assert 'no request reached Fluid' in await summarizer()

            foreign = [{**r, 'text': 'SECRET words' if r['text'] else '', 'toolUses': [], 'toolResults': []}
                       for r in chat.cli]
            assert (await _compact(loop, foreign))[1] is not None
            line = await summarizer()
            assert 'rows is in the stored history' in line and 'SECRET' not in line

            async def broken(_sid):
                raise RuntimeError('SECRET path')
            load, loop.store.load_path = loop.store.load_path, broken
            assert (await _compact(loop, chat.cli))[0] == 500
            loop.store.load_path = load
            line = await summarizer()
            assert 'RuntimeError' in line and 'SECRET' not in line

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
