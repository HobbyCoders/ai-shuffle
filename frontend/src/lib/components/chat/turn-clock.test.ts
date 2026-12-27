import { describe, expect, it } from 'vitest';
import type { Session } from '$lib/api/client';
import type { ChatMessage } from '$lib/stores/types';
import { sessionWorkMs } from '$lib/components/layout/session-card-data';
import { createTurnClock } from './turn-clock';

const T0 = Date.parse('2026-12-26T12:00:00.000Z');
const at = (seconds: number) => new Date(T0 + seconds * 1000).toISOString();
const ms = (seconds: number) => T0 + seconds * 1000;

const row = (over: Partial<Session>) => ({ id: 's1', ...over }) as Session;
const user = (id: string, seconds: number, over: Partial<ChatMessage> = {}): ChatMessage =>
	({ id, role: 'user', content: id, turnId: 'turn-1', timestamp: at(seconds), ...over });
/** An echo the server has not confirmed, and the same row once it has. */
const echo = (seconds: number, over: Partial<ChatMessage> = {}) =>
	user('user-1', seconds, { commandId: 'c1', ...over });
const confirmed = (seconds: number, over: Partial<ChatMessage> = {}) =>
	echo(seconds, { serverId: 'evt-9', ...over });

describe('the chat timer counts working time since the last message', () => {
	it('is the side panel total minus the baseline, so both clocks share one definition', () => {
		const clock = createTurnClock();
		const session = row({ work_ms: 600_000, work_started_at: at(0), work_baseline_ms: 540_000 });
		const elapsed = clock([user('u1', -900)], session, 'turn-1');
		expect(elapsed(ms(10))).toBe(sessionWorkMs(session, ms(10), true) - 540_000);
		expect(elapsed(ms(10))).toBe(70_000);
	});

	it('does not restart when a wake opens a new turn or a new stretch', () => {
		const clock = createTurnClock();
		const messages = [user('u1', 0)];
		const before = clock(messages, row({ work_ms: 0, work_started_at: at(0), work_baseline_ms: 0 }), 'turn-1');
		// A scheduled wake-up: its own turn id and its own user-role prompt.
		const woken = [...messages, user('w1', 60, { turnId: 'turn-2' })];
		const after = clock(woken, row({ work_ms: 60_000, work_started_at: at(60), work_baseline_ms: 0 }), 'turn-2');
		expect(before(ms(60))).toBe(60_000);
		expect(after(ms(60))).toBe(60_000);
	});

	it('stands still while the chat waits on an answer', () => {
		const elapsed = createTurnClock()(
			[user('u1', 0)], row({ work_ms: 8_000, work_started_at: null, work_baseline_ms: 0 }), 'turn-1');
		expect(elapsed(ms(8))).toBe(8_000);
		expect(elapsed(ms(500))).toBe(8_000);
	});

	it('does not depend on which messages are loaded', () => {
		const session = row({ work_ms: 5_000, work_started_at: at(0), work_baseline_ms: 1_000 });
		expect(createTurnClock()([{ id: 'a1', role: 'assistant', content: 'mid-turn' }], session, 'turn-1')(ms(6))).toBe(10_000);
	});
});

describe('a message this page just sent', () => {
	const parked = row({ work_ms: 300_000, work_started_at: at(0), work_baseline_ms: 0 });

	it('shows 0s at once, holds it, and carries on from the server row without a jump', () => {
		const clock = createTurnClock();
		// Parked for five minutes: the row still counts from the older message.
		const older = user('u1', -300);
		const held = clock([older, echo(20)], parked, 'turn-1');
		expect(held(ms(20))).toBe(0);
		expect(held(ms(21.5))).toBe(0);
		const opened = row({ work_ms: 321_500, work_started_at: at(21.5), work_baseline_ms: 321_500 });
		expect(clock([older, echo(20)], opened, 'turn-1')(ms(21.5))).toBe(0);
		expect(clock([older, confirmed(21.6)], opened, 'turn-1')(ms(24.5))).toBe(3_000);
	});

	it('never flashes the old total when the confirmation beats the row update', () => {
		const clock = createTurnClock();
		const older = user('u1', -300);
		clock([older, echo(20)], parked, 'turn-1');
		expect(clock([older, confirmed(21)], parked, 'turn-1')(ms(22))).toBe(1_000);
		const opened = row({ work_ms: 321_000, work_started_at: at(21), work_baseline_ms: 321_000 });
		expect(clock([older, confirmed(21)], opened, 'turn-1')(ms(23))).toBe(2_000);
	});

	it('follows the running turn once, when a wake got there first', () => {
		const clock = createTurnClock();
		const older = user('u1', -300);
		expect(clock([older, echo(20)], parked, 'turn-1')(ms(20))).toBe(0);
		// A new stretch on the same baseline: the turn that took the slot is not
		// this message's, so the row is the clock while the message waits.
		const wake = row({ work_ms: 320_000, work_started_at: at(20), work_baseline_ms: 0 });
		expect(clock([older, echo(20)], wake, 'turn-1')(ms(22))).toBe(322_000);
		// The server folds the message into the wake: same clock, no step.
		const folded = [older, confirmed(25, { checkpointBacked: false })];
		expect(clock(folded, wake, 'turn-1')(ms(25))).toBe(325_000);
		expect(clock(folded, wake, 'turn-1')(ms(26))).toBe(326_000);
	});

	it('starts at zero when it outlives that wake and opens its own turn', () => {
		const clock = createTurnClock();
		clock([echo(20)], parked, 'turn-1');
		clock([echo(20)], row({ work_ms: 320_000, work_started_at: at(20), work_baseline_ms: 0 }), 'turn-1');
		const opened = row({ work_ms: 330_000, work_started_at: at(30), work_baseline_ms: 330_000 });
		expect(clock([confirmed(30)], opened, 'turn-2')(ms(32))).toBe(2_000);
	});

	it('starts a new chat at 0s before its row exists', () => {
		const clock = createTurnClock();
		expect(clock([echo(0)], null, null)(ms(1))).toBe(0);
		const opened = row({ work_ms: 0, work_started_at: at(1), work_baseline_ms: 0 });
		expect(clock([confirmed(1)], opened, 'turn-1')(ms(4))).toBe(3_000);
	});
});

describe('a row with no baseline', () => {
	const messages = [user('u1', 0), user('u2', 30)];

	it.each([
		['an existing row', null],
		['a row from an older worker', undefined]
	])('%s falls back to the time since the prompt, never the whole total', (_name, baseline) => {
		const session = row({ work_ms: 9_000_000, work_started_at: at(0), work_baseline_ms: baseline });
		expect(createTurnClock()(messages, session, 'turn-1')(ms(45))).toBe(45_000);
	});

	it('has no reading with nothing to count from', () => {
		expect(createTurnClock()([], null, null)(ms(1))).toBeNull();
	});

	it('counts from a message this page sent, also on an older worker', () => {
		const clock = createTurnClock();
		const session = row({ work_ms: 9_000_000, work_started_at: at(0) });
		clock([user('u1', 0), echo(30)], session, 'turn-1');
		expect(clock([user('u1', 0), confirmed(31)], session, 'turn-1')(ms(35))).toBe(4_000);
	});
});
