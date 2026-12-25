/**
 * A long chat opens on its newest turns (`/events?tail=1`): the feed starts at
 * a turn and runs to the end of the log. These rows must be the ones the full
 * replay ends with, for EVERY turn the server may start at, including logs in
 * which something started before the window finishes, or is undone, inside it.
 */

import { describe, it, expect } from 'vitest';
import { reduceAll, type V2SessionState, type WireEvent } from './reducer';
import { windowStarts, type StoredEvent } from './__fixtures__/replay-server';

/** Numbers and stamps events like the log does. */
function log(...parts: Array<Record<string, unknown> | Record<string, unknown>[]>): WireEvent[] {
	return parts.flat().map((event, i) => ({
		id: `e${i + 1}`, session_id: 's', seq: i + 1,
		created_at: new Date(Date.UTC(2026, 0, 1) + i * 1000).toISOString(), ...event,
	})) as unknown as WireEvent[];
}

type Ev = Record<string, unknown>;
const started = (turn_id: string, extra: Ev = {}): Ev => ({ type: 'turn.started', turn_id, ...extra });
const user = (turn_id: string, content = 'continue', extra: Ev = {}): Ev => ({ type: 'message.user', turn_id, content, ...extra });
const text = (turn_id: string, value: string): Ev => ({ type: 'assistant.text_delta', turn_id, text: value });
const use = (turn_id: string, id: string, name = 'Bash'): Ev => ({ type: 'tool.use', turn_id, tool_use_id: id, name, input: { command: id } });
const result = (turn_id: string, id: string): Ev => ({ type: 'tool.result', turn_id, tool_use_id: id, content_preview: `out ${id}` });
const done = (turn_id: string): Ev => ({ type: 'turn.completed', turn_id, usage: { tokens_out: 10 } });
const turn = (id: string, ...body: Ev[]): Ev[] => [started(id), user(id), ...body, text(id, `reply ${id}`), done(id)];

/** A plain long chat with tools, usage and a finished subagent in every turn. */
const plain = log(...Array.from({ length: 40 }, (_, i) => turn(`t${i}`,
	use(`t${i}`, `u${i}`), result(`t${i}`, `u${i}`),
	{ type: 'subagent.started', turn_id: `t${i}`, task_id: `a${i}`, tool_use_id: `launch${i}`, description: 'job' },
	{ type: 'subagent.progress', turn_id: `t${i}`, task_id: `a${i}`, kind: 'text', text: 'working' },
	{ type: 'subagent.completed', turn_id: `t${i}`, task_id: `a${i}`, status: 'completed', summary: 'ok' },
	{ type: 'turn.usage', turn_id: `t${i}`, usage: { input_tokens: 100 + i } })));

const agentStart = { type: 'subagent.started', turn_id: 't1', task_id: 'bg', tool_use_id: 'launch', description: 'job', background: true };
const agentEnd = { type: 'subagent.completed', turn_id: 't3', task_id: 'bg', status: 'completed', summary: 'found it' };

const awkward: Record<string, WireEvent[]> = {
	'a background subagent that ends in a later turn': log(
		turn('t0'), turn('t1', agentStart), turn('t2'),
		turn('t3', { type: 'subagent.progress', turn_id: 't3', task_id: 'bg', kind: 'text', text: 'late' }, agentEnd), turn('t4')),
	'a background task that ends in a later turn': log(
		turn('t0'),
		turn('t1', { type: 'task.updated', turn_id: 't1', task_id: 'k', state: 'running', kind: 'shell', description: 'watch' }),
		{ type: 'turn.parked', turn_id: 't1' }, turn('t2'),
		turn('t3', { type: 'task.updated', turn_id: 't3', task_id: 'k', state: 'completed' }), turn('t4')),
	'a tool result that lands in a later turn': log(
		turn('t0'), [started('t1'), user('t1'), use('t1', 'slow'), done('t1')],
		turn('t2', result('t2', 'slow')), turn('t3')),
	'a rewind late in the chat': log(
		turn('t0'), turn('t1'), turn('t2'), turn('t3'),
		// t2's prompt is seq 10: its turn.started (9) survives as a shell.
		{ type: 'transcript.rewound', from_seq: 10 }, turn('t4'), turn('t5')),
	'a rewind across the place a window would start': log(
		...Array.from({ length: 6 }, (_, i) => turn(`t${i}`)),
		{ type: 'transcript.rewound', from_seq: 6 }, turn('n1'), turn('n2')),
	'a parked turn carried on after another prompt was steered in': log(
		turn('t0'), [started('t1'), user('t1'), text('t1', 'waiting'), { type: 'turn.completed', turn_id: 't1' }, { type: 'turn.parked', turn_id: 't1' }],
		[started('t1', { continued: true }), user('t1', 'steer', { checkpoint_backed: false }), text('t1', 'resumed'), done('t1')], turn('t2')),
	'a message sent mid-turn, then one that "Send now" cut the reply for': log(
		turn('t0'), [started('t1'), user('t1'), use('t1', 'u1'), result('t1', 'u1'), user('t1', 'mid-turn', { checkpoint_backed: false }), text('t1', 'cut off')],
		[user('t1', 'send now', { checkpoint_backed: false, ends_reply: true }), text('t1', 'the answer'), done('t1')], turn('t2')),
	'a crash retry of a turn': log(
		turn('t0'), [started('t1'), user('t1'), text('t1', 'half')],
		[{ type: 'system.note', turn_id: 't1', subtype: 'provider_retry', data: { cause: 'connection_dropped', settled: true, app_stopped: true } }],
		[started('t1'), text('t1', 'whole'), done('t1')], turn('t2')),
	'a crash retry that repeats its prompt (older logs)': log(
		turn('t0'), [started('t1'), user('t1', 'go'), text('t1', 'half')],
		[started('t1'), user('t1', 'go'), text('t1', 'whole'), done('t1')], turn('t2')),
	'a voice exchange inside a turn': log(
		turn('t0'), [started('t1'), user('t1'), text('t1', 'a')],
		[started('voice-1'), user('voice-1', 'hi'), { type: 'message.assistant', turn_id: 'voice-1', content: 'hello' }, { type: 'turn.completed', turn_id: 'voice-1' }],
		[text('t1', 'b'), done('t1')], turn('t2')),
	'a chat that is still answering': log(turn('t0'), turn('t1'), [started('t2'), user('t2'), text('t2', 'part')]),
};

const starts = (events: WireEvent[]) => windowStarts(events as unknown as StoredEvent[]);

function expectSameEnd(events: WireEvent[], start: number) {
	const full = reduceAll(events);
	const window = reduceAll(events.filter(e => e.seq! >= start));
	const expected = full.messages.filter(m => full.messageOriginSeq.get(m.id)! >= start);
	expect(expected.length).toBeGreaterThan(0);
	expect(window.messages).toEqual(expected);
	// Exactly the rows the full transcript ends with, nothing skipped between.
	expect(full.messages.slice(-window.messages.length)).toEqual(window.messages);
	const live = (s: V2SessionState) => ({
		lastSeq: s.lastSeq, isStreaming: s.isStreaming, parked: s.parked, liveTurnId: s.liveTurnId,
		openTextId: s.openTextId, liveModel: s.liveModel,
	});
	expect(live(window)).toEqual(live(full));
	// Null until a turn in the window reports usage; `/live` fills it till then.
	if (window.usage) expect(window.usage).toEqual(full.usage);
}

describe('the newest turns on their own', () => {
	it('end like the full history from every turn of a plain chat', () => {
		expect(starts(plain)).toHaveLength(40);
		for (const start of starts(plain)) expectSameEnd(plain, start);
	});

	for (const [name, events] of Object.entries(awkward)) {
		it(`end like the full history with ${name}`, () => {
			expect(starts(events).length).toBeGreaterThan(1);
			for (const start of starts(events)) expectSameEnd(events, start);
		});
	}
});
