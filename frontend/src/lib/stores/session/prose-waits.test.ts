import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { get } from 'svelte/store';

const api = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn(), delete: vi.fn() }));
vi.mock('$lib/api/client', () => ({ api }));

import { ownerAgent } from '$lib/stores/agent.svelte';
import { openSessionNeeds } from '$lib/components/layout/session-card-data';
import {
	_resetProseQuestions, dismissProseQuestions, observeLastUserMessage, proseQuestionDismissals, proseQuestionKeys,
	proseQuestionSessions
} from './prose-questions';
import { openProseSetAside, waitingProseSessions } from './prose-waits';

const agent = {
	id: 'a1', name: 'Juno', conversation_session_id: 'agent-chat', home_device_id: 'dev-1', status: 'idle', waiting_count: 0
};
const asked = [
	{ id: 'u1', role: 'user' as const, content: 'File the list', seq: 1, epoch: 'e' },
	{ id: 'm1', role: 'assistant' as const, type: 'text' as const, content: 'All filed. Shall I sort them too?', seq: 2, epoch: 'e' }
];
/** The question as the server's row delivers it, for a chat this tab never opened. */
const rowAsks = (id: string) => observeLastUserMessage(id, {
	last_user_message_seq: 1, last_user_message_epoch: 'e', last_assistant_question_seq: 2, last_assistant_question_epoch: 'e'
});
const waits = () => [...waitingProseSessions(get(proseQuestionSessions))];
const openWaits = (id: string) => openSessionNeeds(
	{ messages: asked }, true, waits().includes(id), openProseSetAside(get(proseQuestionDismissals), id, asked)
).proseQuestion;

beforeEach(() => {
	_resetProseQuestions();
	ownerAgent.reset();
	api.get.mockReset();
	api.delete.mockReset();
});
afterEach(() => _resetProseQuestions());

describe('prose questions that wait on the user (#2261)', () => {
	it('leaves out the agent conversation already marked, and takes it back after a retire', async () => {
		rowAsks('agent-chat');
		rowAsks('work');
		expect(waits()).toEqual(['agent-chat', 'work']); // No agent known: ordinary chats.
		api.get.mockResolvedValue({ ...agent, remote: true }); // Mirrored here or not, the same rule.
		await ownerAgent.refresh();
		expect(waits()).toEqual(['work']);
		expect([openWaits('agent-chat'), openWaits('work')]).toEqual([false, true]);
		api.delete.mockResolvedValue({ retired: true });
		await ownerAgent.retire();
		expect(waits()).toEqual(['agent-chat', 'work']);
		expect(openWaits('agent-chat')).toBe(true);
	});

	it('still leaves out a question a settle dismissed', () => {
		dismissProseQuestions('work', proseQuestionKeys('work', asked));
		expect(openWaits('work')).toBe(false);
		expect(openWaits('other')).toBe(true);
	});
});
