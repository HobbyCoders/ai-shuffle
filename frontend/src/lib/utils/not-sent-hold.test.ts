import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { ChatMessage, QueuedMessage } from '$lib/stores/types';
import {
	createNotSentHold,
	createNotSentRowsArrival,
	createStopBubbleHold,
	holdNotSentRows,
	nameStoppedTurn,
	nameStopRecovery,
	stopRecoveryAppliesToTurn,
	restingOnNotSentRows,
	restingOnNotSentTurn,
	STOP_TURN_NOT_NAMED,
	stopPressedOn,
	withHeldBubbles
} from './not-sent-hold';

const reply: ChatMessage = { id: 'a', role: 'assistant', type: 'text', content: 'reply' };
const row = (id: string, duringTurn?: string): ChatMessage => ({
	id,
	role: 'user',
	type: 'text',
	content: `words ${id}`,
	queuedTurnId: `turn-${id}`,
	metadata: { not_sent: true, not_sent_id: id, ...(duringTurn ? { not_sent_during_turn: duringTurn } : {}) },
});

describe('holdNotSentRows', () => {
	it('shows rows as bubbles while the turn Stop interrupted is still live', () => {
		const held = holdNotSentRows([reply, row('1', 'live'), row('2', 'live')], 'live');
		expect(held.messages).toEqual([reply]);
		expect(held.bubbles.map(b => [b.id, b.content, b.status])).toEqual([
			['turn-1', 'words 1', 'stopped'],
			['turn-2', 'words 2', 'stopped'],
		]);
	});

	it('does not hold a row for a later turn, or one written with no turn running', () => {
		const messages = [reply, row('1', 'old'), row('2')];
		expect(holdNotSentRows(messages, 'next').messages).toBe(messages);
	});
});

describe('createNotSentHold', () => {
	const waiting = (id: string) => ({ id, content: id, queuedAt: 0 });

	it('keeps the rows as bubbles past turn end while a later message waits below them', () => {
		const hold = createNotSentHold();
		const messages = [reply, row('1', 'live')];
		expect(hold(messages, 'live', [waiting('later')]).bubbles).toHaveLength(1);
		const carried = hold(messages, null, [waiting('later')]);
		expect(carried.bubbles).toHaveLength(1);
		expect(carried.messages).toEqual([reply]);
		expect(hold(messages, null, []).messages).toBe(messages);
	});

	it('keeps bubbles until Stop has also ended the running background work', () => {
		const hold = createNotSentHold();
		const messages = [reply, row('1', 'live'), row('2', 'live')];
		const queued: QueuedMessage[] = [];
		hold(messages, 'live', queued, true);
		// turn.aborted and terminal task.updated are separate feed events.
		const ending = hold(messages, null, queued, true);
		expect(ending.messages).toEqual([reply]);
		expect(ending.bubbles).toHaveLength(2);
		// Only the task flag changes: it must invalidate the memoized hold too.
		// This update removes RunningTasksList: only now may taller rows appear.
		const settled = hold(messages, null, queued, false);
		expect(settled.messages).toBe(messages);
		expect(settled.recoverAt).toBeUndefined();
	});

	it('releases the background-work hold for recovery or a successor turn', () => {
		const messages = [reply, row('1', 'live')];
		for (const next of [null, 'next']) {
			const hold = createNotSentHold();
			hold(messages, 'live', [], true);
			hold(messages, null, [], true);
			expect(hold(messages, next, [], false).messages).toBe(messages);
		}
	});

	it('does not count a late copy of a held message as one waiting', () => {
		const hold = createNotSentHold();
		const messages = [reply, row('1', 'live')];
		const { bubbles } = hold(messages, 'live', []);
		expect(hold(messages, null, [waiting(bubbles[0].id)]).messages).toBe(messages);
	});

	it('never turns rows already showing back into bubbles', () => {
		const hold = createNotSentHold();
		const messages = [reply, row('1', 'earlier')];
		expect(hold(messages, null, [waiting('later')]).messages).toBe(messages);
		const stopped = [reply, row('1', 'live')];
		hold(stopped, 'live', []);
		expect(hold(stopped, null, []).messages).toBe(stopped);
		expect(hold(stopped, null, [waiting('later')]).messages).toBe(stopped);
	});
});

describe('a Stop pressed before the feed named its turn', () => {
	it('binds to the turn the feed names, so the next turn was never stopped', () => {
		const named = nameStoppedTurn(STOP_TURN_NOT_NAMED, 'turn-1', true);
		expect(named).toBe('turn-1');
		expect(stopPressedOn(named, 'turn-1')).toBe(true);
		expect(stopPressedOn(named, 'turn-2')).toBe(false);
		expect(stopPressedOn(named, null)).toBe(false);
	});
});

describe('Stop timeout recovery', () => {
	it('releases held rows permanently even if a later queue message waits below them', () => {
		const hold = createNotSentHold();
		const messages = [reply, row('1', 'turn-1')];
		const queued = [{ id: 'later', content: 'later', queuedAt: 0 }];
		expect(hold(messages, 'turn-1', queued).bubbles).toHaveLength(1);
		const render = (recovery: string, live: string | null) => {
			const recovering = stopRecoveryAppliesToTurn(recovery, live);
			return hold(messages, recovering ? null : live, recovering ? [] : queued);
		};
		expect(render(STOP_TURN_NOT_NAMED, null).messages).toBe(messages);
		expect(render(nameStopRecovery(STOP_TURN_NOT_NAMED, 'turn-1')!, 'turn-1').messages).toBe(messages);
		expect(render('turn-1', null).messages).toBe(messages);
	});

	it('never applies the previous timeout to a started successor or its hold', () => {
		expect(stopRecoveryAppliesToTurn('turn-1', 'turn-2')).toBe(false);
		expect(nameStopRecovery('turn-1', 'turn-2')).toBeNull();
		const hold = createNotSentHold();
		const messages = [reply, row('2', 'turn-2')];
		const queued = [{ id: 'later', content: 'later', queuedAt: 0 }];
		expect(hold(messages, 'turn-2', queued).bubbles).toHaveLength(1);
		const recovery = nameStopRecovery('turn-1', 'turn-2');
		expect(hold(messages, null, stopRecoveryAppliesToTurn(recovery, null) ? [] : queued).bubbles).toHaveLength(1);
	});
});

describe('restingOnNotSentRows', () => {
	const prompt: ChatMessage = { id: 'p', role: 'user', type: 'text', content: 'next prompt' };

	it('is the chat ending on refused words', () => {
		expect(restingOnNotSentRows([reply, row('1')])).toBe(true);
		expect(restingOnNotSentRows([row('1'), reply])).toBe(true);
	});

	it('ends once a later prompt is the newest', () => {
		expect(restingOnNotSentRows([row('1'), prompt, reply])).toBe(false);
	});
});

describe('restingOnNotSentTurn', () => {
	beforeEach(() => vi.useFakeTimers());
	afterEach(() => vi.useRealTimers());

	const prompt: ChatMessage = { id: 'p', role: 'user', type: 'text', content: 'prompt', turnId: 'turn-p' };
	// A held peer promoted into a turn of its own (reducer: system-role receipt with agent_wake).
	const wake: ChatMessage = {
		id: 'w', role: 'system', type: 'system', content: 'peer note', systemSubtype: 'agent_message',
		systemData: { sender: 'peer', content: 'peer note', delivery: 'held' }, metadata: { agent_wake: true },
	};
	const wakeReply: ChatMessage = { id: 'wr', role: 'assistant', type: 'text', content: 'on it' };

	it('ends once an agent wake opens a newer turn below the rows', () => {
		expect(restingOnNotSentTurn([prompt, reply, row('1'), wake, wakeReply])).toBe(false);
		// A peer note that only lands in a running turn opens nothing.
		const steer = { ...wake, metadata: {} };
		expect(restingOnNotSentTurn([prompt, reply, row('1'), steer])).toBe(true);
	});
});

describe('createNotSentRowsArrival', () => {
	const prompt: ChatMessage = { id: 'p', role: 'user', type: 'text', content: 'prompt' };
	const ended = [prompt, reply, row('1', 'live')];

	it('fires once, on the update that hands the rows over', () => {
		const arrival = createNotSentRowsArrival();
		const during = holdNotSentRows(ended, 'live').messages;
		expect(arrival('s', during)).toBe(false);
		expect(arrival('s', during)).toBe(false);
		expect(arrival('s', holdNotSentRows(ended, null).messages)).toBe(true);
		expect(arrival('s', ended)).toBe(false);
	});

	it('does not fire when a chat opens resting on them', () => {
		const arrival = createNotSentRowsArrival();
		expect(arrival('s', [])).toBe(false);
		expect(arrival('s', ended)).toBe(false);
		const switched = createNotSentRowsArrival();
		expect(switched('other', [prompt])).toBe(false);
		expect(switched('s', ended)).toBe(false);
	});

	it('fires again for the next Stop', () => {
		const arrival = createNotSentRowsArrival();
		arrival('s', [prompt]);
		expect(arrival('s', ended)).toBe(true);
		const next: ChatMessage = { ...prompt, id: 'p2' };
		expect(arrival('s', [...ended, next])).toBe(false);
		expect(arrival('s', [...ended, next, row('2')])).toBe(true);
	});
});

describe('withHeldBubbles', () => {
	it('puts held bubbles first and never shows one twice', () => {
		const held = holdNotSentRows([row('1', 'live')], 'live').bubbles;
		const queued = [
			{ id: 'turn-1', content: 'words 1', queuedAt: 1 },
			{ id: 'q', content: 'waiting', queuedAt: 2 },
		];
		expect(withHeldBubbles(held, queued).map(m => [m.id, m.status])).toEqual([
			['turn-1', 'stopped'],
			['q', undefined],
		]);
	});
});

describe('createStopBubbleHold', () => {
	const waiting = { id: 'turn-1', content: 'words 1', queuedAt: 1 };
	const withdrawing = { id: 'turn-2', content: 'words 2', queuedAt: 2, status: 'cancelling' as const };
	const transcript: ChatMessage[] = [reply];
	const pressed = (hold: ReturnType<typeof createStopBubbleHold>, bubbles: Parameters<ReturnType<typeof createStopBubbleHold>>[1], messages = transcript) =>
		hold('s', bubbles, true, messages);

	it('keeps a bubble the queue snapshot took away until its row is held', () => {
		const hold = createStopBubbleHold();
		hold('s', [waiting], false, transcript);
		expect(pressed(hold, []).map(m => [m.id, m.status])).toEqual([['turn-1', 'stopped']]);
		expect(pressed(hold, []).map(m => m.id)).toEqual(['turn-1']);
		const rows = [row('1', 'live')];
		const held = holdNotSentRows(rows, 'live').bubbles;
		expect(pressed(hold, held, rows)).toEqual(held);
	});

	it('matches a send the server has not named by its words', () => {
		const hold = createStopBubbleHold();
		hold('s', [{ id: 'cmd', clientMessageId: 'cmd', content: 'words 1', queuedAt: 1 }], false, transcript);
		const held = holdNotSentRows([row('1', 'live')], 'live').bubbles;
		expect(pressed(hold, held).map(m => m.id)).toEqual(['turn-1']);
	});

	it('does not carry a bubble into another chat', () => {
		const hold = createStopBubbleHold();
		hold('other chat', [waiting], false, transcript);
		expect(pressed(hold, [])).toEqual([]);
	});

	it('lets go of a message withdrawn after Stop', () => {
		const hold = createStopBubbleHold();
		hold('s', [waiting], false, transcript);
		expect(pressed(hold, [{ ...waiting, status: 'cancelling' }])).toEqual([{ ...waiting, status: 'cancelling' }]);
		expect(pressed(hold, [])).toEqual([]);
	});

	it('keeps nothing without a Stop, or once the turn ends', () => {
		const hold = createStopBubbleHold();
		hold('s', [waiting], false, transcript);
		expect(hold('s', [], false, transcript)).toEqual([]);
		hold('s', [waiting], false, transcript);
		expect(pressed(hold, [])).toHaveLength(1);
		expect(hold('s', [], false, transcript)).toEqual([]);
	});

	it('never labels a message sent after Stop', () => {
		const fresh = { id: 'cmd-new', clientMessageId: 'cmd-new', content: 'after stop', queuedAt: 3 };
		const hold = createStopBubbleHold();
		hold('s', [waiting], false, transcript);
		expect(pressed(hold, [waiting, fresh])).toEqual([waiting, fresh]);
		// The server names it, then takes it to run: it is never "not sent".
		const named = { ...fresh, id: 'turn-new' };
		expect(pressed(hold, [waiting, named])).toEqual([waiting, named]);
		expect(pressed(hold, [waiting]).some(m => m.status === 'stopped')).toBe(false);
		expect(pressed(hold, []).map(m => m.id)).toEqual(['turn-1']);
	});

	it('stops keeping a message the transcript shows delivered', () => {
		const hold = createStopBubbleHold();
		const named = { ...waiting, clientMessageId: 'cmd-1' };
		const other = { id: 'turn-2', clientMessageId: 'cmd-2', content: 'words 2', queuedAt: 2 };
		hold('s', [named, other], false, transcript);
		// By the turn the queue named it, the way a steered message lands...
		const steered: ChatMessage = { id: 'm1', role: 'user', type: 'text', content: 'words 1', turnId: 'turn-1' };
		expect(pressed(hold, [other], [reply, steered])).toEqual([other]);
		// ...and by the command that sent it. Neither comes back with the queue empty.
		const byCommand: ChatMessage = { id: 'm2', role: 'user', type: 'text', content: 'words 2', commandId: 'cmd-2' };
		expect(pressed(hold, [], [reply, steered, byCommand])).toEqual([]);
		expect(pressed(hold, [], [reply, steered, byCommand])).toEqual([]);
	});
});
