/**
 * The owner agent's post (`system.note` / `agent_post`, #2261) is not part of
 * any turn: it never splits or closes a reply that is streaming, it lands in
 * event order so a reload (and the server's projection, and the shipped
 * reducer.cjs) draws what the live page drew, and it goes ahead only of sends
 * the server has not confirmed yet.
 */
import { describe, expect, it } from 'vitest';
import { spawnSync } from 'node:child_process';
import path from 'node:path';
import { initialState, reduce, reduceAll, withLogEpoch, type WireEvent } from './reducer';
import { foldProjection, materializeProjection } from './transcript-projection';
import type { ChatMessage } from '../../types';

let seq = 0;
function ev(type: string, fields: Record<string, unknown> = {}): WireEvent {
	seq += 1;
	return {
		type,
		id: (fields.id as string) ?? `evt-${seq}`,
		seq: (fields.seq as number) ?? seq,
		session_id: 's1',
		created_at: '2026-12-09T07:00:00.000Z',
		...fields
	} as WireEvent;
}

const post = (id = 'agent-post:p1') =>
	ev('system.note', {
		id,
		subtype: 'agent_post',
		data: { post_id: 'p1', text: 'Two pull requests need review.', duty_name: 'Watch CI', run_session_id: 'run-1' }
	});

const kinds = (messages: ChatMessage[]) =>
	messages.map((m) => (m.systemSubtype === 'agent_post' ? 'post' : `${m.role}:${m.content}`));

const live = (events: WireEvent[]) => events.reduce((s, e) => reduce(s, e), initialState());

/** The server's projection, folded in one quantum and one event at a time. */
function projected(events: WireEvent[]) {
	const whole = materializeProjection(foldProjection(null, events).preview.carry, [], 'epoch');
	let carry: string | null = null;
	for (const event of events) carry = foldProjection(carry, [event]).preview.carry;
	return { whole, stepped: materializeProjection(carry!, [], 'epoch') };
}

/** The shipped reducer bundle the server runs (app/core/transcript_views/reducer.cjs). */
function shipped(events: WireEvent[]) {
	const root = path.resolve(process.cwd(), '..');
	const child = spawnSync(process.execPath, ['--max-old-space-size=192', path.join(root, 'app/core/transcript_views/reducer.cjs')], {
		cwd: root, env: {}, encoding: 'utf8', timeout: 10_000,
		input: JSON.stringify({ id: 1, method: 'fold', params: { carry: null, frames: events, records: [] } }) + '\n'
	});
	expect(child.status).toBe(0);
	const reply = JSON.parse(child.stdout.trim().split('\n')[1]);
	expect(reply).toMatchObject({ id: 1, ok: true });
	return materializeProjection(reply.result.preview.carry, [], 'epoch');
}

/** A post persisted in the middle of a turn: the poster raced a turn, or the turn never closed. */
const midTurn = () => [
	ev('turn.started', { turn_id: 't1' }),
	ev('message.user', { turn_id: 't1', content: 'hi' }),
	ev('assistant.text_delta', { turn_id: 't1', text: 'Hel' }),
	post(),
	ev('assistant.text_delta', { turn_id: 't1', text: 'lo' }),
	ev('turn.completed', { turn_id: 't1' })
];

/** A watch-triggered turn: no user message opens it. */
const wake = () => [
	ev('turn.started', { turn_id: 'w1' }),
	ev('assistant.text_delta', { turn_id: 'w1', text: 'Checking' }),
	post(),
	ev('assistant.text_delta', { turn_id: 'w1', text: ' CI' }),
	ev('turn.completed', { turn_id: 'w1' })
];

describe('agent_post', () => {
	it('lands as a system message carrying its data', () => {
		const state = reduceAll([post()]);
		expect(state.messages).toHaveLength(1);
		expect(state.messages[0]).toMatchObject({
			id: 'agent-post:p1',
			type: 'system',
			systemSubtype: 'agent_post',
			content: 'Two pull requests need review.',
			systemData: { duty_name: 'Watch CI', run_session_id: 'run-1' }
		});
	});

	it('after a finished turn, follows it', () => {
		const state = reduceAll([
			ev('turn.started', { turn_id: 't1' }),
			ev('message.user', { turn_id: 't1', content: 'hi' }),
			ev('assistant.text_delta', { turn_id: 't1', text: 'Hello' }),
			ev('turn.completed', { turn_id: 't1' }),
			post()
		]);
		expect(kinds(state.messages)).toEqual(['user:hi', 'assistant:Hello', 'post']);
	});

	it('applied twice (same event id), shows once', () => {
		const once = post();
		let state = reduceAll([once]);
		state = reduce(state, once);
		state = reduce(state, { ...once, seq: once.seq + 5 });
		expect(kinds(state.messages)).toEqual(['post']);
	});

	it('mid-stream, follows the partial reply and leaves it one open message', () => {
		const events = midTurn();
		let state = live(events.slice(0, 3));
		const openId = state.openTextId;
		expect(openId).toBeTruthy();
		state = reduce(state, events[3]);
		expect(state.openTextId).toBe(openId);
		state = reduce(state, events[4]);
		expect(kinds(state.messages)).toEqual(['user:hi', 'assistant:Hello', 'post']);
		expect(state.messages.filter((m) => m.role === 'assistant')).toHaveLength(1);
		state = reduce(state, events[5]);
		expect(kinds(state.messages)).toEqual(['user:hi', 'assistant:Hello', 'post']);
	});

	it('mid-turn, replays on reload, through the projection and through reducer.cjs exactly as it streamed', () => {
		const events = midTurn();
		const expected = withLogEpoch(live(events), 'epoch');
		expect(withLogEpoch(reduceAll(events), 'epoch')).toStrictEqual(expected);
		const { whole, stepped } = projected(events);
		expect(whole).toStrictEqual(expected);
		expect(stepped).toStrictEqual(expected);
		expect(shipped(events)).toStrictEqual(expected);
	});

	it('in a turn no user message opened (a watch wake), lands in event order, the same live and on replay', () => {
		const events = wake();
		const state = live(events);
		expect(kinds(state.messages)).toEqual(['assistant:Checking CI', 'post']);
		const expected = withLogEpoch(state, 'epoch');
		expect(projected(events).stepped).toStrictEqual(expected);
		expect(shipped(events)).toStrictEqual(expected);
	});

	it('keeps a steered message with its turn', () => {
		const state = reduceAll([
			ev('turn.started', { turn_id: 't1' }),
			ev('message.user', { turn_id: 't1', content: 'first' }),
			ev('message.user', { turn_id: 't1', content: 'also this' }),
			ev('assistant.text_delta', { turn_id: 't1', text: 'On it' }),
			post()
		]);
		expect(kinds(state.messages)).toEqual(['user:first', 'user:also this', 'assistant:On it', 'post']);
	});

	it('goes before a send the server has not confirmed, which then reconciles in place; a reload agrees', () => {
		const optimistic: ChatMessage = {
			id: 'local-1', role: 'user', type: 'text', content: 'send me a brief', commandId: 'cmd-1'
		};
		const before = [
			ev('turn.started', { turn_id: 't0' }),
			ev('message.user', { turn_id: 't0', content: 'earlier' }),
			ev('turn.completed', { turn_id: 't0' })
		];
		const delivered = post();
		const after = [
			ev('turn.started', { turn_id: 't1' }),
			ev('message.user', { turn_id: 't1', content: 'send me a brief', command_id: 'cmd-1' }),
			ev('assistant.text_delta', { turn_id: 't1', text: 'Will do' })
		];
		let state = reduceAll(before);
		state = { ...state, messages: [...state.messages, optimistic] };
		state = reduce(state, delivered);
		expect(kinds(state.messages)).toEqual(['user:earlier', 'post', 'user:send me a brief']);
		state = reduceAll(after, state);
		const order = ['user:earlier', 'post', 'user:send me a brief', 'assistant:Will do'];
		expect(kinds(state.messages)).toEqual(order);
		expect(state.messages[2].id).toBe('local-1');
		expect(kinds(reduceAll([...before, delivered, ...after]).messages)).toEqual(order);
	});

	it('after a parked turn (its foreground ended), follows it', () => {
		const state = reduceAll([
			ev('turn.started', { turn_id: 't1' }),
			ev('message.user', { turn_id: 't1', content: 'run the tests' }),
			ev('assistant.text_delta', { turn_id: 't1', text: 'Started' }),
			ev('turn.parked', { turn_id: 't1' }),
			post()
		]);
		expect(kinds(state.messages)).toEqual(['user:run the tests', 'assistant:Started', 'post']);
	});
});

/** A task's progress line (#2261 T3): one post, a new event per update, the same `post_id`. */
const progress = (revision: number, text: string, extra: Record<string, unknown> = {}) =>
	ev('system.note', {
		id: `agent-post:task-progress:t1:${revision}`,
		subtype: 'agent_post',
		data: {
			post_id: 'task-progress:t1', kind: 'progress', task_id: 't1', revision, done: false,
			updated_at: `2026-12-09T14:${String(revision).padStart(2, '0')}:00+00:00`, text, ...extra
		}
	});

describe('agent_post progress in place', () => {
	const turn = (id: string, text: string) => [
		ev('turn.started', { turn_id: id }),
		ev('message.user', { turn_id: id, content: text }),
		ev('assistant.text_delta', { turn_id: id, text: `re ${text}` }),
		ev('turn.completed', { turn_id: id })
	];
	const updates = () => [
		...turn('t0', 'before'),
		progress(1, 'Step 1 of 3'),
		...turn('t1', 'between'),
		progress(2, 'Step 2 of 3'),
		...turn('t2', 'after'),
		progress(3, 'Step 3 of 3', { done: true })
	];

	it('replaces the card where the first update put it, keeping its id', () => {
		const state = live(updates());
		expect(kinds(state.messages)).toEqual([
			'user:before', 'assistant:re before', 'post',
			'user:between', 'assistant:re between', 'user:after', 'assistant:re after'
		]);
		const card = state.messages[2];
		expect(card.id).toBe('agent-post:task-progress:t1:1');
		expect(card.content).toBe('Step 3 of 3');
		expect(card.systemData).toMatchObject({ revision: 3, done: true, updated_at: '2026-12-09T14:03:00+00:00' });
		expect(state.messages.filter((m) => m.systemSubtype === 'agent_post')).toHaveLength(1);
	});

	it('replays on reload, through the projection and through reducer.cjs exactly as it streamed', () => {
		const events = updates();
		const expected = withLogEpoch(live(events), 'epoch');
		expect(withLogEpoch(reduceAll(events), 'epoch')).toStrictEqual(expected);
		const { whole, stepped } = projected(events);
		expect(whole).toStrictEqual(expected);
		expect(stepped).toStrictEqual(expected);
		expect(shipped(events)).toStrictEqual(expected);
	});

	it('ignores a late or replayed revision no newer than the one shown', () => {
		const events = updates();
		let state = live(events);
		const shown = state.messages;
		for (const late of [progress(2, 'Step 2 of 3'), progress(3, 'Step 3 again, duplicated'), progress(1, 'Step 1 of 3')]) {
			state = reduce(state, { ...late, seq: late.seq + 100 });
		}
		expect(state.messages).toBe(shown);
		expect(state.messages[2].content).toBe('Step 3 of 3');
	});

	it('keeps revision 2 when revision 1 arrives after it, live and on replay', () => {
		const events = [...turn('t0', 'before'), progress(2, 'Step 2 of 3'), ...turn('t1', 'next'), progress(1, 'Step 1 of 3')];
		const state = live(events);
		expect(kinds(state.messages)).toEqual(['user:before', 'assistant:re before', 'post', 'user:next', 'assistant:re next']);
		expect(state.messages[2]).toMatchObject({ id: 'agent-post:task-progress:t1:2', content: 'Step 2 of 3' });
		const expected = withLogEpoch(state, 'epoch');
		expect(withLogEpoch(reduceAll(events), 'epoch')).toStrictEqual(expected);
		expect(projected(events).stepped).toStrictEqual(expected);
		expect(shipped(events)).toStrictEqual(expected);
	});

	it('updates the card in place after a compaction, not below the boundary', () => {
		const boundary = () => ev('system.compaction_boundary', {
			subtype: 'compact_boundary', data: { compact_metadata: { trigger: 'auto', pre_tokens: 1000 } }
		});
		const events = [progress(1, 'Step 1 of 3'), ...turn('t1', 'long chat'), boundary(), ...turn('t2', 'after'), progress(2, 'Step 2 of 3')];
		const state = live(events);
		expect(state.messages.map((m) => m.systemSubtype ?? `${m.role}:${m.content}`)).toEqual([
			'agent_post', 'user:long chat', 'assistant:re long chat', 'compact_boundary', 'user:after', 'assistant:re after'
		]);
		expect(state.messages[0].content).toBe('Step 2 of 3');
		const expected = withLogEpoch(state, 'epoch');
		expect(withLogEpoch(reduceAll(events), 'epoch')).toStrictEqual(expected);
		expect(shipped(events)).toStrictEqual(expected);
	});

	it('updates an ordinary post that gained files (revision 0, then 1) in place', () => {
		const files = [{ hash: 'a'.repeat(64), name: 'report.csv', size: 12, mime: 'text/csv' }];
		const state = live([
			post(),
			...turn('t1', 'next'),
			ev('system.note', {
				id: 'agent-post:p1:1', subtype: 'agent_post',
				data: { post_id: 'p1', text: 'Two pull requests need review.', revision: 1, files, session_id: 's1' }
			})
		]);
		expect(kinds(state.messages)).toEqual(['post', 'user:next', 'assistant:re next']);
		expect(state.messages[0]).toMatchObject({ id: 'agent-post:p1', systemData: { revision: 1, files } });
	});
});
