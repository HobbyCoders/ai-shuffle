import { describe, expect, it } from 'vitest';
import { deriveStatus, type OpenSessionNeeds } from '../session-card-data';
import { agentNeedsYou, agentRowState } from './agent-row';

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

describe('agentNeedsYou', () => {
	const flags = [false, true];
	const open = (needs: Partial<OpenSessionNeeds>): OpenSessionNeeds => ({ permissions: 0, questions: 0, proseQuestion: false, ...needs });

	it('is the row\'s own answer, whatever else the conversation is doing', () => {
		const remotes = [null, 'idle', 'working', 'parked', 'permission', 'question', 'offline', 'unknown'] as const;
		const attentions = [null, { count: 1, kind: 'question' as const }, { count: 2, kind: 'permission' as const }];
		const opens = [null, open({}), open({ permissions: 1 }), open({ questions: 1 })];
		const agents = [{ status: 'idle' }, { status: 'working', waiting_count: 2 }, { status: 'quiet', needs_reply: true }];
		// Everything the sidebar also reads for a row's status.
		const rest = flags.flatMap((busy) => flags.flatMap((ended) => ([null, 'open', 'merged'] as const).map((prState) => ({
			streaming: busy, startQueued: busy, optimisticStreaming: busy, backgroundWork: busy, parked: busy,
			failed: ended, stopped: ended, isActive: !ended, openPr: ended, prState
		}))));
		const seen = new Set<boolean>();
		for (const agent of agents) for (const remote of remotes) for (const attention of attentions) {
			for (const vault of flags) for (const needs of opens) {
				const session = { is_remote: remote !== null, remote_runtime_state: remote };
				const title = agentNeedsYou(agent, { session, attention, vault, open: needs });
				seen.add(title);
				for (const more of rest) {
					const row = deriveStatus({ ...more, remoteRuntimeState: remote, attention, vault, open: needs });
					expect(title, JSON.stringify({ agent, remote, attention, vault, needs, more })).toBe(agentRowState(agent, row).kind === 'needs');
				}
			}
		}
		expect(seen).toEqual(new Set([true, false]));
	});

	it('goes by the agent alone while its conversation is not in the list', () => {
		expect(agentNeedsYou({ status: 'idle', waiting_count: 1 }, null)).toBe(true);
		expect(agentNeedsYou({ status: 'idle', needs_reply: true }, null)).toBe(true);
		expect(agentNeedsYou({ status: 'working', waiting_count: 0 }, null)).toBe(false);
	});
});
