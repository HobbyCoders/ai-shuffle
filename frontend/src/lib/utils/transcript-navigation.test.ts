import { describe, expect, it } from 'vitest';
import type { ChatMessage } from '$lib/stores/types';
import {
	needsYouTurnIds,
	turnsOwningTools,
	deriveUserTurnNavigationItems,
	isNavigableUserTurn,
	resolveCurrentTurnIndex,
	resolveLiveTurnStartedAt,
	turnAnchorId
} from './transcript-navigation';

function message(over: Partial<ChatMessage>): ChatMessage {
	return { id: 'message', role: 'assistant', content: '', ...over } as ChatMessage;
}

describe('transcript navigation derivation', () => {
	it('derives one item per unique user prompt and skips commands', () => {
		const first = message({ id: 'user/one', role: 'user', content: '  First\n\n prompt  ' });
		const items = deriveUserTurnNavigationItems([
			first,
			message({ id: 'answer', content: 'answer' }),
			first,
			message({ id: 'command', role: 'user', type: 'command', content: '/commit' }),
			message({ id: 'user-two', role: 'user', content: 'Second prompt' })
		]);
		expect(items.map(({ id, label, title, preview }) => ({ id, label, title, preview }))).toEqual([
			{ id: 'user/one', label: 'First prompt', title: 'First', preview: 'prompt' },
			{ id: 'user-two', label: 'Second prompt', title: 'Second prompt', preview: '' }
		]);
		expect(turnAnchorId(items[0].id)).toBe('user-turn-user%2Fone');
	});

	it('gives a not-sent row no navigation stop, since it never ran', () => {
		const notSent = message({ id: 'unsent', role: 'user', content: 'queued', turnId: 't2', metadata: { not_sent: true } });
		expect(isNavigableUserTurn(notSent)).toBe(false);
		expect(deriveUserTurnNavigationItems([
			message({ id: 'sent', role: 'user', content: 'Sent prompt', turnId: 't1' }),
			notSent,
			// The row does not end the turn around it: a later steer stays part of t1.
			message({ id: 'steer', role: 'user', content: 'Steer', turnId: 't1' }),
			message({ id: 'next', role: 'user', content: 'Next prompt', turnId: 't3' })
		]).map(({ id }) => id)).toEqual(['sent', 'next']);
	});
});

describe('turn navigation stops (#2268)', () => {
	const prompt = (id: string, turnId?: string) => message({ id, role: 'user', content: `Prompt ${id}`, turnId });
	const reply = (id: string) => message({ id, content: 'ok' });

	it('counts a steered turn once, on the prompt that opened it', () => {
		const items = deriveUserTurnNavigationItems([
			prompt('u1', 't1'), reply('a1'), prompt('u2', 't1'), reply('a2'), reply('a3')
		]);
		expect(items.map((item) => item.id)).toEqual(['u1']);
	});

	it('gives two ordinary turns a stop each', () => {
		const items = deriveUserTurnNavigationItems([
			prompt('u1', 't1'), reply('a1'), prompt('u2', 't2'), reply('a2')
		]);
		expect(items.map((item) => item.id)).toEqual(['u1', 'u2']);
	});

	it('keeps one stop per prompt when there is no real turn id', () => {
		const items = deriveUserTurnNavigationItems([
			prompt('u1'), reply('a1'), prompt('u2'), prompt('u3', 'backfill'), prompt('u4', 'backfill')
		]);
		expect(items.map((item) => item.id)).toEqual(['u1', 'u2', 'u3', 'u4']);
	});
});

describe('transcript navigation position', () => {
	it('selects the last turn above the reading line', () => {
		expect(resolveCurrentTurnIndex([], 100)).toBe(0);
		expect(resolveCurrentTurnIndex([20, 180, 400], 100)).toBe(0);
		expect(resolveCurrentTurnIndex([-200, 20, 400], 100)).toBe(1);
		expect(resolveCurrentTurnIndex([-400, -200, -10], 100)).toBe(2);
	});
});

describe('live turn anchor', () => {
	// The live "Working for Ns" readout hangs off this. A prompt steered into a
	// running turn lands in the transcript mid-turn and carries the running
	// turn's id — anchoring on it restarted the clock (45s of work shown as 32s).

	const started = '2026-08-23T12:00:00.000Z';
	const steered = '2026-08-23T12:00:13.000Z';

	it('stays on the prompt that opened the turn when a message is steered into it', () => {
		const messages = [
			message({ id: 'u1', role: 'user', content: 'go', turnId: 'turn-1', timestamp: started }),
			message({ id: 'a1', content: 'working' }),
			message({ id: 'u2', role: 'user', content: 'also this', turnId: 'turn-1', timestamp: steered })
		];
		expect(resolveLiveTurnStartedAt(messages, 'turn-1')).toBe(started);
		// Same answer without the live turn id — the trailing prompt's own id groups it.
		expect(resolveLiveTurnStartedAt(messages)).toBe(started);
	});

	it('moves to a genuinely new turn', () => {
		const nextTurn = '2026-08-23T12:01:00.000Z';
		const messages = [
			message({ id: 'u1', role: 'user', content: 'go', turnId: 'turn-1', timestamp: started }),
			message({ id: 'u2', role: 'user', content: 'also this', turnId: 'turn-1', timestamp: steered }),
			message({ id: 'u3', role: 'user', content: 'next', turnId: 'turn-2', timestamp: nextTurn })
		];
		expect(resolveLiveTurnStartedAt(messages, 'turn-2')).toBe(nextTurn);
	});

	it('anchors on the newest prompt when it belongs to no turn yet', () => {
		// Optimistic send, not yet reconciled onto its wire event.
		const messages = [
			message({ id: 'u1', role: 'user', content: 'go', turnId: 'turn-1', timestamp: started }),
			message({ id: 'u2', role: 'user', content: 'optimistic', timestamp: steered })
		];
		expect(resolveLiveTurnStartedAt(messages)).toBe(steered);
	});
});

describe('needsYouTurnIds (spec §5 rail dot)', () => {
	const older: ChatMessage[] = [
		{ id: 'u1', role: 'user', content: 'Plan the release' },
		{ id: 't1', role: 'assistant', type: 'tool_use', toolName: 'AskUserQuestion', toolId: 'ask-1', content: '' },
		{ id: 'a1', role: 'assistant', type: 'text', content: 'Asked; carrying on meanwhile.' },
		{ id: 'u2', role: 'user', content: 'Also bump the version' },
		{ id: 'a2', role: 'assistant', type: 'text', content: 'Bumped.' }
	];

	it('keeps a surviving question on the turn that asked it after another user message', () => {
		expect(turnsOwningTools(older, ['ask-1'])).toEqual(new Map([['ask-1', 'u1']]));
		expect(needsYouTurnIds(1, older, ['ask-1'], 'u2')).toEqual(['u1']);
	});

	it('puts what no tool call explains on the newest turn, beside the older question', () => {
		// The question plus a permission prompt in the newest turn.
		expect(needsYouTurnIds(2, older, ['ask-1'], 'u2')).toEqual(['u1', 'u2']);
		// A question whose call is not in the transcript (queue loaded first).
		expect(needsYouTurnIds(1, older, ['ask-missing'], 'u2')).toEqual(['u2']);
	});
});
