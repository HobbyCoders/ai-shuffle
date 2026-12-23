import { describe, expect, it } from 'vitest';
import { agentRowState } from './agent-row';

describe('agentRowState', () => {
	it('shows the server status when the conversation row says nothing more', () => {
		expect(agentRowState({ status: 'idle', waiting_count: 0 }, 'idle')).toEqual({ kind: 'idle', label: 'Idle', waiting: null });
		expect(agentRowState({ status: 'quiet', waiting_count: 0 }, undefined)).toEqual({ kind: 'quiet', label: 'Quiet hours', waiting: null });
		expect(agentRowState({ status: 'working', waiting_count: 0 }, 'done').kind).toBe('working');
	});

	it('lets the live conversation row win', () => {
		expect(agentRowState({ status: 'idle' }, 'working').kind).toBe('working');
		expect(agentRowState({ status: 'quiet' }, 'has_question')).toMatchObject({ kind: 'needs', label: 'Needs you' });
		expect(agentRowState({ status: 'idle' }, 'offline')).toMatchObject({ kind: 'offline', label: 'Offline' });
	});

	it('needs the owner while an action or an unanswered post waits, whatever else goes on', () => {
		for (const status of ['idle', 'working', 'quiet']) {
			expect(agentRowState({ status, waiting_count: 2 }, 'working')).toEqual({ kind: 'needs', label: 'Needs you', waiting: 2 });
			// The count stays the actions: a post waiting for an answer adds none.
			expect(agentRowState({ status, waiting_count: 0, needs_reply: true }, 'done')).toEqual({ kind: 'needs', label: 'Needs you', waiting: null });
		}
		expect(agentRowState({ status: 'idle', waiting_count: 2, needs_reply: true }, 'offline')).toMatchObject({ kind: 'offline', waiting: 2 });
	});

	it('does not need the owner for a typed question, nor on an older worker that says nothing of posts', () => {
		expect(agentRowState({ status: 'idle', waiting_count: 0 }, 'await').kind).toBe('idle');
		expect(agentRowState({ status: 'idle', waiting_count: 0, needs_reply: undefined }, 'done').kind).toBe('idle');
	});

	it('counts what is waiting, and shows no count while nothing waits', () => {
		expect(agentRowState({ status: 'quiet', waiting_count: 3 }, null).waiting).toBe(3);
		expect(agentRowState({ status: 'idle', waiting_count: 0 }, null).waiting).toBeNull();
		expect(agentRowState({ status: 'idle', waiting_count: null }, null).waiting).toBeNull();
		expect(agentRowState({ status: 'idle', waiting_count: -1 }, null).waiting).toBeNull();
	});

	it('reads an unknown status as idle', () => {
		expect(agentRowState({ status: 'paused' }, null).kind).toBe('idle');
	});
});
