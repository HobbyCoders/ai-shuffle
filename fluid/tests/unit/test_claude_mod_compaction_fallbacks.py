"""The chats whose compaction fell back to Claude Code's own summarizer.

Fluid's answer takes about half a second; Claude Code's summarizer stops the
chat for about a minute. The shapes here (synthetic content) are the ones that
reached the summarizer on real installs: a parallel tool group rebuilt in the
order it ran, a chat without the history tools. Every fallback names its
reason, without content.
"""
from __future__ import annotations

import itertools
import json
import random

import pytest
from fluid.context.compaction import CompactionConfig, is_turn_start, render_span_digest
from fluid.context.peer import format_peer_message
from fluid.context.recall import _render_node, expand_ref, search_path, steer_body_offset
from fluid.context.steering import format_steer, format_system_notice
from fluid.engine import claude_mod_compaction
from fluid.engine.claude_mod_compaction import (
    AUTO_MAX_RETAINED,
    SPACER_TEXT,
    NothingToCompact,
    _ends_with_unrecorded_steer,
    _row_tokens,
    with_deliveries,
)
from fluid.engine.delegated import STEER_CONTINUE_NOTE, DelegatedLoop, compaction_summary_in_transcript
from fluid.events.model import TurnStarted
from fluid.messages import Message, Text, Thinking, ToolResultBlock, ToolUseBlock
from fluid.messages.content import MID_TURN_META_KEY, SteerDelivery
from fluid.store.base import MemoryStore, SessionNode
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


def steered(tid: str, text: str, *, size: int = 5_000, **steer) -> ToolResultBlock:
    return ToolResultBlock(tid, [Text(f'OUT-{tid} ' + 'x' * size)], delivery_metadata_version=1,
                           delivered_steers=[SteerDelivery(text=text, id=f's-{tid}', **steer)])


@pytest.mark.parametrize('carrier', [0, 1, 2])
@pytest.mark.parametrize('listed', ['calls_first', 'interleaved'])
def test_words_in_a_group_the_cli_lists_in_another_order_keep_the_whole_group(listed, carrier):
    """The store has call A, result A, call B, result B; Claude Code lists the
    calls first. Read from the store, the group of the result that brought the
    person's words was A's alone, and the fold beside it cut B's call away from
    between A's call and result: the answer was refused."""
    chat = Chat()
    chat.grow(4)
    says(chat, 'user', ASK)
    works(chat, 'a', 30)
    opening = chat._add(Message('assistant', [Thinking('Both halves.'), Text('Checking three parts.')]))
    calls, results = [], []
    for k in range(3):
        tid = f'p{k}'
        calls.append(chat._add(Message('assistant', [ToolUseBlock(tid, 'Bash', {'command': f'run {tid}'})])))
        results.append(chat._add(Message('user', [
            steered(tid, STEER) if k == carrier else ToolResultBlock(tid, [Text(f'OUT-{tid} ' + 'x' * 5_000)])])))
    chat.cli.append(opening)
    chat.cli += (calls + results if listed == 'calls_first'
                 else [calls[0], calls[1], results[0], calls[2], results[1], results[2]])
    works(chat, 'b', 30)
    host = {says(chat, 'user', TASK_DONE)}
    for cycle in range(4):
        works(chat, f'c{cycle}', 110)
        out = chat.compact('auto', host_turns=frozenset(host))  # also asserts the mod accepts it
        shown = shown_in(chat)
        assert shown.count(ASK) == shown.count(STEER) == 1 and shown.index(ASK) < shown.index(STEER)
        at = next(i for i, r in enumerate(out) if r['text'] == 'Checking three parts.')
        ids = [u['tool_use_id'] for r in out[at:at + 7] for u in r['toolUses']]
        assert ids == ['p0', 'p1', 'p2']
        assert not _held_or_named(chat, chat.cli)
        host.add(says(chat, 'user', 'Scheduled check.'))


def test_an_answer_away_mode_gave_is_not_the_persons_word():
    """As a turn of its own it does not end the person's request, and brought
    into a running turn it is no later word of theirs. A real answer is."""
    chat = Chat()
    big = 'Migrate the store.\n' + 'rule ' * 1_000 + 'LAST-RULE'
    says(chat, 'user', big)
    works(chat, 'a', 30)
    one_call(chat, 'auto', steered('auto', 'Answer to your question: the default', automatic=True))
    one_call(chat, 'real', steered('real', 'Answer to your question: keep both'))
    works(chat, 'b', 30)
    host = says(chat, 'user', 'Answer to your question:\nWhich one?\nThe default')
    works(chat, 'c', 110)
    out = chat.compact('auto', host_turns=frozenset({host}))
    ids = {u['tool_use_id'] for r in out for u in r['toolUses']}
    assert shown_in(chat).count(big) == 1
    assert 'real' in ids and 'auto' not in ids


@pytest.mark.parametrize('listed', ['as_stored', 'with_the_continue_note'])
def test_a_send_now_message_is_part_of_the_running_request(listed):
    """"Send now" cut a reply, so the message is a user message of its own inside
    the turn. It is no request that ends the one before it, and both stay whole."""
    said = format_steer('\n'.join(f'MID-{k:03d} use the new table.' for k in range(200))).strip()
    big = 'Migrate the store.\n' + 'rule ' * 1_000 + 'LAST-RULE'
    chat = Chat()
    chat.grow(4)
    says(chat, 'user', big)
    works(chat, 'a', 40)
    says(chat, 'assistant', 'I was about to')
    row = chat._add(Message('user', [Text(said)], provider_meta={MID_TURN_META_KEY: True}))
    if listed == 'with_the_continue_note':  # what the live CLI was sent
        row = {**row, 'text': said + STEER_CONTINUE_NOTE, 'handle': 'cli-own'}
    chat.cli.append(row)
    works(chat, 'b', 40)
    host: set[str] = set()
    for cycle in range(3):
        host.add(says(chat, 'user', TASK_DONE))
        works(chat, f'c{cycle}', 110)
        chat.compact('auto', host_turns=frozenset(host))
        shown = shown_in(chat)
        assert shown.count(big) == shown.count(said) == 1
        assert shown.index(big) < shown.index(said)


def test_a_steer_records_that_the_host_wrote_it_and_older_rows_read_as_before():
    plain = ToolResultBlock('t', [Text('out')], delivered_steers=[SteerDelivery(text='go')])
    assert 'automatic' not in plain.to_dict()['delivered_steers'][0]
    marked = Message('user', [steered('t', 'go', automatic=True)])
    [block] = Message.from_dict(json.loads(json.dumps(marked.to_dict()))).content
    assert block.delivered_steers[0].automatic is True


def test_a_small_result_rebuilt_beside_trimmed_ones_keeps_the_words_it_brought():
    """Two trimmed results become one row, so the next compaction rebuilds the
    whole group, and a rebuilt row has no attachment: the words came back only
    in a note cut at a fixed size."""
    chat = Chat()
    says(chat, 'user', ASK)
    calls = [chat._add(Message('assistant', [ToolUseBlock(t, 'Bash', {'command': t})])) for t in ('big1', 'big2', 'small')]
    small = steered('small', STEER, size=20)
    small.delivered_steers += [SteerDelivery(text='yes', id='y1'), SteerDelivery(text='yes', id='y2'),
                               SteerDelivery(text='a notice', id='n', origin='system')]
    chat.cli += calls + [chat._add(Message('user', [ToolResultBlock(t, [Text('x' * 9_000)])])) for t in ('big1', 'big2')]
    chat.cli.append(chat._add(Message('user', [small])))
    for cycle in range(3):
        works(chat, f'c{cycle}', 110)
        out = chat.compact('auto', host_turns=frozenset())
        [(row, text)] = [(r, t['text']) for r in out for t in r.get('toolResults', []) if t['tool_use_id'] == 'small']
        if cycle == 0:
            assert row.get('handle')  # still Claude Code's own row, with its attachment
            continue
        assert not row.get('handle')
        assert text == f"OUT-small {'x' * 20}{format_steer(STEER)}{format_steer('yes') * 2}"


def test_a_marker_quoted_in_tool_output_is_not_a_delivery():
    """A tool printed the very words that were then delivered. Counted as shown,
    the newest message was left out and the one it overruled came last."""
    first, last = format_steer('Deploy it.'), format_steer('Do not deploy.')
    said = [SteerDelivery(text='Deploy it.'), SteerDelivery(text='Do not deploy.')]

    def shown(*parts: str, steers=said) -> str:
        block = ToolResultBlock('t', [Text(part) for part in parts], delivered_steers=steers)
        text = with_deliveries(''.join(parts), block)
        assert with_deliveries(text, block) == text  # a later pass adds nothing
        return text

    assert shown(f'log:{last}\nmore output').endswith('more output' + first + last)
    assert shown(f'log:{first}{last}\nmore output').endswith('more output' + first + last)
    # Where Fluid put them, they are shown: at the end of the output, ahead of a
    # reminder of its own, and beside a trim with their times and a notice.
    for parts in (['out' + first + last], ['out' + first + last, '<system-reminder>\nx\n</system-reminder>'],
                  ['[old tool result trimmed]', f'[sent/delivered now]\n{first}', f'[sent/delivered now]\n{last}']):
        assert shown(*parts) == ''.join(parts)
    notice = SteerDelivery(text='a task ended', origin='system')
    assert shown('out' + first + format_system_notice('a task ended') + last, steers=[said[0], notice, said[1]]).count('Deploy it.') == 1
    twice = [SteerDelivery(text='yes'), SteerDelivery(text='yes')]
    assert shown('out', steers=twice) == 'out' + format_steer('yes') * 2


def test_recall_shows_a_message_only_the_record_holds():
    """Claude Code shows a delivered message beside the result, so the stored text
    lacks it, and a fold that had no room for it named a node that did not show it."""
    def node(text: str, steers) -> SessionNode:
        return SessionNode('node_a1', None, Message('user', [
            ToolResultBlock('t', [Text(text)], delivered_steers=steers), Text('AFTER')]))

    peer = SteerDelivery(text='Use staging.', origin='peer', sender='lead')
    notice = SteerDelivery(text='NOTICE-BODY', origin='system')
    beside = node('out', [SteerDelivery(text=STEER), peer, notice])
    text, error = expand_ref([beside], 'node_a1')
    assert not error and text.count(STEER) == text.count('Use staging.') == 1
    assert text.index('AFTER') < text.index(STEER)  # an offset in a stored receipt still fits
    assert search_path([beside], 'column names')
    assert 'NOTICE-BODY' not in text and steer_body_offset(beside, STEER) is None
    inline = node('out' + format_steer(STEER) + format_peer_message('lead', 'Use staging.') + ' more', [SteerDelivery(text=STEER), peer])
    assert _render_node(inline) == _render_node(inline, deliveries=False)
    # A tool quoted a message that ends in the words of the real one.
    for quoted in ('Do not deploy.', 'Do not\ndeploy.'):
        real = SteerDelivery(text='deploy.')
        text, _ = expand_ref([node('log:' + format_steer(quoted) + '\nmore output', [real])], 'node_a1')
        assert text.count(real.render().strip()) == 1


def test_who_wrote_a_turn_decides_which_skill_stays_never_its_text():
    """Two plain scheduled wakes after a skill, the first with a context row of
    its own: counted as requests they pushed the running skill's body out. A
    person's message that reads like a wake is still a request."""
    def skill(chat: Chat, text: str, body: str) -> tuple[str, dict]:
        node = says(chat, 'user', text)
        chat.cli.append({'role': 'user', 'toolUses': [], 'handle': f'row-{body}', 'text': f'{body} ' + 'S' * 3_000})
        return node, chat.cli[-1]

    chat = Chat()
    chat.grow(4)
    _, body = skill(chat, '/deploy run it', 'SKILL-BODY')
    works(chat, 'a', 30)
    first, _ = skill(chat, 'Check progress', 'WAKE-ROW')
    works(chat, 'b', 30)
    second = says(chat, 'user', 'Check progress')
    works(chat, 'c', 60)
    posted = [dict(r) for r in chat.cli]
    out = chat.compact('auto', host_turns=frozenset({first, second}), archive=[])
    assert body in out

    chat.cli = posted
    out = chat.compact('auto', host_turns=frozenset(), archive=[])
    assert body not in out  # the same two turns, typed by a person

    chat = Chat()
    _, old = skill(chat, '/first', 'FIRST-BODY')
    works(chat, 'a', 30)
    _, new = skill(chat, RESUME + ' (pasted) ' + TASK_DONE, 'PASTED-ROW')
    works(chat, 'b', 30)
    host = says(chat, 'user', 'Anything else')
    works(chat, 'c', 60)
    out = chat.compact('auto', host_turns=frozenset({host}), archive=[])
    assert new in out and old in out


def test_the_running_skill_stays_when_the_store_holds_more_than_the_cli_lists():
    """A re-seed leaves thinking-only messages out, so a request's place among
    the rows is before its place in the store. Read as the store's, the skill
    body right after the newest request was an earlier request's and left first."""
    chat = Chat()
    chat.grow(4)
    for _ in range(3):
        chat._add(Message('assistant', [Thinking('only thinking')]))
    says(chat, 'user', '/deploy run it')
    body = {'role': 'user', 'toolUses': [], 'handle': 'row-body', 'text': 'SKILL-BODY ' + 'S' * 9_000}
    chat.cli.append(body)
    works(chat, 'a', 2)
    later = [{'role': 'user', 'toolUses': [], 'handle': f'row-{i}', 'text': f'LATER-{i} ' + 'L' * 40_000} for i in range(6)]
    for i, row in enumerate(later):
        chat.cli.append(row)
        works(chat, f'b{i}', 2)
    archive: list[dict] = []
    out = chat.compact('auto', host_turns=frozenset(), archive=archive)
    assert body in out
    left = [entry['text'] for entry in archive]
    assert any(text.startswith('LATER-') for text in left) and not any(text.startswith('SKILL-BODY') for text in left)


def test_words_typed_in_a_running_turn_never_cost_it_its_compaction():
    """A message on every group of the only turn: kept whole, they left nothing
    to save, and the chat stopped for Claude Code's summarizer though the same
    turn without that rule compacts."""
    chat = Chat()
    says(chat, 'user', ASK)
    said = []
    for i in range(200):
        chat.cli.append(chat._add(Message('assistant', [Text(f'Step {i}. ' + 'prose ' * 300)])))
        said.append(f'<note {i}> mind the {i}th column.')
        one_call(chat, f's{i}', steered(f's{i}', said[-1], size=20))
    posted, report = [dict(r) for r in chat.cli], {}
    with pytest.raises(NothingToCompact):
        claude_mod_compaction._compact(posted, chat.stored, requests=[0], host_turns=frozenset(), trigger='auto')
    out = chat.compact('auto', host_turns=frozenset(), report=report)
    assert report['request_folded'] and _row_tokens(out) <= _row_tokens(posted) * AUTO_MAX_RETAINED
    assert shown_in(chat).count(ASK) == 1
    assert not _held_or_named(chat, chat.cli)


def test_a_skill_kept_through_host_turns_never_costs_the_chat_its_compaction():
    """The person's skill stays while only the host starts turns, unless it is
    most of the chat: then it leaves with a ref, as one of an older request."""
    chat = Chat()

    def adds(text: str) -> dict:
        chat.cli.append({'role': 'user', 'toolUses': [], 'handle': f'row-{len(chat.cli)}', 'text': text})
        return chat.cli[-1]

    says(chat, 'user', '/deploy run it')
    body = adds('SKILL-BODY ' + 'S' * 60_000)
    works(chat, 'a', 3)
    host = set()
    for k in range(2):
        host.add(says(chat, 'user', 'Check progress'))
        adds(f'WAKE-ROW {k}')
        works(chat, f'w{k}', 1)
    archive: list[dict] = []
    out = chat.compact('auto', host_turns=frozenset(host), archive=archive)
    assert body not in out and [e['text'] for e in archive] == [body['text']]


def test_the_ref_of_a_skill_that_had_to_leave_is_never_crowded_out():
    """Seven later rows left with it and used up the note's room, newest first:
    nothing in the answer said where the running skill could be read."""
    chat, host, archived = Chat(), set(), {}

    def adds(text: str) -> None:
        chat.cli.append({'role': 'user', 'toolUses': [], 'handle': f'row-{next(serial)}', 'text': text})

    serial = itertools.count()
    request = says(chat, 'user', '/deploy run it')
    body = 'SKILL-BODY ' + 'S' * 60_000
    adds(body)
    for cycle in range(3):
        for k in range(7):
            adds(f'EXTRA-{cycle}-{k} ' + 'e' * 300)
        works(chat, f'a{cycle}', 3 if not cycle else 110)
        for k in range(2):
            host.add(says(chat, 'user', 'Check progress'))
            adds(f'WAKE-ROW {cycle}-{k}')
            works(chat, f'w{cycle}-{k}', 1)
        archive: list[dict] = []
        chat.compact('auto', host_turns=frozenset(host), archive=archive)
        archived.update({entry['node_id']: entry['text'] for entry in archive})
        [line] = [line for line in shown_in(chat).splitlines() if 'SKILL-BODY' in line]
        assert f'the running request {request} opened with' in line
        assert archived[line.split('HistoryExpand("')[1].split('"')[0]] == body


def test_only_the_first_row_of_a_request_is_named_as_its_opening():
    """Each pass that archived the first row left named it too, ahead of the
    skill's own line, which then no longer fitted."""
    chat, archived = Chat(), {}
    request = says(chat, 'user', '/deploy run it')
    rows = ['SKILL-BODY ' + 'S' * 130_000, *(f'LATER-{k} ' + 'L' * 130_000 for k in range(4))]
    for cycle, text in enumerate(rows):
        chat.cli.append({'role': 'user', 'toolUses': [], 'handle': f'row-{cycle}', 'text': text})
        works(chat, f'a{cycle}', 6)
        archive: list[dict] = []
        chat.compact('auto', host_turns=frozenset(), archive=archive)
        assert text in [entry['text'] for entry in archive]  # this pass had to archive it
        archived.update({entry['node_id']: entry['text'] for entry in archive})
        excerpts = [line for line in shown_in(chat).splitlines() if line.startswith('- ')]
        assert [f'the running request {request} opened with' in line for line in excerpts] == [True] + [False] * cycle
        assert archived[excerpts[0].split('HistoryExpand("')[1].split('"')[0]] == rows[0]


@pytest.mark.parametrize('host_opened', [True, False])
def test_a_brief_the_host_wrote_is_kept_but_not_as_the_users(host_opened):
    """A watch or an automation can open a chat. Its brief stays; a fold called
    it the user's own request."""
    chat = Chat()
    brief = 'Look into the failed nightly build. ' + 'detail ' * 200 + 'END-OF-BRIEF'
    host = {says(chat, 'user', brief)} if host_opened else set()
    if not host_opened:
        says(chat, 'user', brief)
    works(chat, 'a', 40)
    says(chat, 'user', 'Person asks.')
    works(chat, 'b', 40)
    host.add(says(chat, 'user', 'Scheduled wake.'))
    works(chat, 'c', 40)
    says(chat, 'user', 'Person asks again.')
    works(chat, 'd', 60)
    for _ in range(2):
        chat.compact('auto', host_turns=frozenset(host))
        shown = shown_in(chat)
        assert shown.count('END-OF-BRIEF') == 1
        works(chat, f'e{_}', 60)
    assert ('opening brief (' in shown, 'not written by the user' in shown) == (host_opened, host_opened)
    assert ('original request (' in shown) is not host_opened


def test_a_digest_says_which_turns_were_automatic():
    nodes, parent = [], None
    for i, text in enumerate(('Person asks.', 'Scheduled wake.')):
        nodes.append(SessionNode(node_id=f'n{i}', parent_id=parent, message=Message('user', [Text(text)])))
        parent = f'n{i}'
    config = CompactionConfig()
    lines = {name: ''.join(b.text for b in render_span_digest(nodes[1:], config, host).content)
             for name, host in (('native', None), ('person', frozenset()), ('host', frozenset({'n1'})))}
    assert lines['native'] == lines['person'] and '\nuser (n1)' in lines['native']
    assert 'automatic, not the user (n1)' in lines['host']


def test_a_fold_quotes_only_the_persons_requests_as_theirs():
    chat = Chat()
    host = set()
    for i in range(12):
        says(chat, 'user', f'Person asks {i}.' + (f' {TASK_DONE}' if i == 3 else ''))
        works(chat, f'p{i}', 12)
        host.add(says(chat, 'user', f'Scheduled wake {i}.'))
        works(chat, f'w{i}', 12)
    chat.compact('auto', host_turns=frozenset(host))
    pins = [r['text'].split('Pinned intent', 1)[1] for r in chat.cli if 'Pinned intent' in r['text']]
    assert pins and any('Person asks 3.' in pin for pin in pins)
    assert not [pin for pin in pins if 'Scheduled wake' in pin]


@pytest.mark.parametrize('seed', range(8))
def test_random_chains_keep_the_persons_words_and_every_pair(seed):
    """Stored and listed orders, parallel groups, messages typed mid-turn, host
    turns, automatic and real answers, skills, both triggers, eight passes in a
    row. After each one the mod accepts the answer, no call is without its
    result, and the person's newest request and what they typed since are there
    word for word, once and in order."""
    rng, chat, serial = random.Random(seed), Chat(), itertools.count()
    host: set[str] = set()
    words: list[str] = []  # the newest request, then what was typed since
    # Claude Code shows a recorded message as an attachment of the result's own
    # row, not in its text: it goes when Fluid builds that row anew.
    attached: dict[str, str] = {}

    def visible() -> str:
        return '\n'.join('\n'.join([row['text'], *(t['text'] for t in row.get('toolResults', [])),
                                    attached.get(row['handle'], '')]) for row in chat.cli)

    skill: dict | None = None
    folded = False  # whether the newest request, the one the skill is for, folded
    passes = folds = 0

    def group() -> None:
        ids = [f'g{next(serial)}' for _ in range(rng.randint(1, 4))]
        rows: dict[str, list[dict]] = {'c': [], 'r': []}
        listed: list[dict] = []
        if rng.random() < 0.5:
            listed.append(chat._add(Message('assistant', [Thinking('hm'), Text(f'Going on {ids[0]}.')])))
        while len(rows['r']) < len(ids):
            c, r = len(rows['c']), len(rows['r'])
            if c < len(ids) and (c == r or rng.random() < 0.5):
                row = chat._add(Message('assistant', [ToolUseBlock(ids[c], 'Bash', {'command': 'c' * rng.choice([9, 900])})]))
                rows['c'].append(row)
            else:
                tid, size = ids[r], rng.choice([50, 2_500, 9_000])
                block = ToolResultBlock(tid, [Text(f'OUT-{tid} ' + 'x' * size)], is_error=rng.random() < 0.1,
                                        delivery_metadata_version=1)
                what = rng.random()
                if what < 0.05:
                    words.append(f'<typed {next(serial)}> keep this one too. ' + 'w' * rng.choice([5, 3_000]))
                    if rng.random() < 0.2:  # as an older build stored it
                        block.content[0].text += format_steer(words[-1])
                        block.delivery_metadata_version = 0
                    else:
                        block.delivered_steers = [SteerDelivery(text=words[-1], id=tid)]
                elif what < 0.12:
                    block.delivered_steers = [rng.choice([
                        SteerDelivery(text=f'automatic answer {tid}', id=tid, automatic=True),
                        SteerDelivery(text=f'notice {tid}', id=tid, origin='system'),
                        SteerDelivery(text=f'peer {tid}', id=tid, origin='peer', sender='A')])]
                row = chat._add(Message('user', [block]))
                rows['r'].append(row)
                attached[row['handle']] = '\n'.join(steer.text for steer in block.delivered_steers)
            listed.append(row)
        if rng.random() < 0.6:  # Claude Code lists a group's calls first
            tools = rows['c'] + rows['r']
            listed = [r for r in listed if r not in tools] + tools
        chat.cli.extend(listed)

    def turn(person: bool) -> None:
        nonlocal skill, folded
        n = next(serial)
        text = rng.choice(['Check progress', RESUME, TASK_DONE, 'Answer to your question:\nyes']) + f' <turn {n}>'
        if person:
            text += '\n' + '\n'.join(f'RULE-{n}-{k} stays.' for k in range(rng.choice([1, 20, 700])))
            words[:] = [text]
            folded = False
        node = says(chat, 'user', text)
        if not person:
            host.add(node)
        if rng.random() < 0.4:
            row = {'role': 'user', 'toolUses': [], 'handle': f'row{n}', 'text': f'CLI-ROW {n} ' + 'S' * 1_500}
            chat.cli.append(row)
            skill = row if person else skill
        elif person:
            skill = None
        for _ in range(rng.randint(1, 25)):
            group()
        says(chat, 'assistant', f'Done {n}.')

    turn(True)
    for _ in range(8):
        for _ in range(rng.randint(1, 5)):
            turn(rng.random() < 0.25)
        report: dict = {}
        archive: list[dict] = []
        trigger = rng.choice(['manual', 'auto'])
        posted = [dict(r) for r in chat.cli]
        try:
            out = chat.compact(trigger, host_turns=frozenset(host), report=report, archive=archive)
        except NothingToCompact:
            with pytest.raises(NothingToCompact):  # nor does it with nothing kept for the request
                claude_mod_compaction._compact(
                    posted, chat.stored, requests=[i for i, n in enumerate(chat.stored) if is_turn_start(n)],
                    host_turns=frozenset(host), trigger=trigger, keep_running=False)
            continue
        passes += 1
        if report.get('request_folded'):  # a chat already near its floor: folded, never refused
            folds, folded = folds + 1, True
        shown = visible()
        if folded:  # what no longer shows can be read back
            history = '\n'.join(_render_node(node) for node in chat.stored)
            assert all(text in history for text in words)
            words[:] = [text for text in words if text in shown]
        assert [shown.count(text) for text in words] == [1] * len(words)
        assert [shown.index(text) for text in words] == sorted(shown.index(text) for text in words)
        if skill is not None and not any(r.get('handle') == skill['handle'] for r in out):
            # Only once its request folded, and then it can be read back.
            assert folded and skill['text'] in [entry['text'] for entry in archive]
            skill = None
        used = [u['tool_use_id'] for r in out for u in r['toolUses']]
        assert sorted(used) == sorted(t['tool_use_id'] for r in out for t in r.get('toolResults', []))
        assert not _held_or_named(chat, chat.cli)
    assert passes >= 4 and folds <= max(1, passes // 4)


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
