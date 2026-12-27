import { beforeEach, describe, expect, it, vi } from 'vitest';

const mocks = vi.hoisted(() => ({
	retire: vi.fn(),
	notify: vi.fn(),
	reset: vi.fn(),
	refresh: vi.fn(),
	rename: vi.fn(),
	confirm: vi.fn(),
	isConversation: vi.fn(),
	banner: vi.fn(),
	renameSession: vi.fn(),
	setTitle: vi.fn()
}));
const agent = vi.hoisted(() => ({ loaded: true, current: { name: 'Juno' } }));
vi.mock('$lib/api/client', () => ({ forkSession: vi.fn(), getErrorMessage: (_e: unknown, fallback: string) => fallback }));
vi.mock('$lib/stores/app-data.svelte', () => ({ appData: { renameSession: mocks.renameSession } }));
vi.mock('$lib/stores/active-session', () => ({ activeSession: { setTitle: mocks.setTitle } }));
vi.mock('$lib/stores/agent.svelte', () => ({ ownerAgent: {
	get loaded() { return agent.loaded; }, get current() { return agent.current; },
	retire: mocks.retire, rename: mocks.rename, confirm: mocks.confirm, isConversation: mocks.isConversation
} }));
vi.mock('$lib/stores/agentActions.svelte', () => ({ agentActions: { reset: mocks.reset, refresh: mocks.refresh } }));
vi.mock('$lib/stores/notifications', () => ({ notify: Object.assign(mocks.notify, { banner: mocks.banner }) }));
vi.mock('$lib/utils/clipboard', () => ({ copyText: vi.fn(), COPY_ERROR_MESSAGE: 'x' }));

import { renameSessionTo, retireAgent } from './session-actions';

beforeEach(() => {
	for (const fn of Object.values(mocks)) fn.mockReset();
	agent.loaded = true;
	mocks.confirm.mockResolvedValue(true);
	mocks.isConversation.mockImplementation((id: string) => id === 'conv-1');
});

describe('retireAgent (#2261)', () => {
	it('forgets the retired agent’s actions and asks again for the cards still drawn', async () => {
		mocks.retire.mockResolvedValueOnce(undefined);
		await retireAgent('conv-1');
		expect(mocks.reset).toHaveBeenCalledOnce();
		expect(mocks.refresh).toHaveBeenCalledOnce();
		expect(mocks.reset.mock.invocationCallOrder[0]).toBeLessThan(mocks.refresh.mock.invocationCallOrder[0]);
	});

	it('keeps them when the retire was refused', async () => {
		mocks.retire.mockRejectedValueOnce(new Error('offline'));
		await retireAgent('conv-1');
		expect(mocks.reset).not.toHaveBeenCalled();
		expect(mocks.notify).toHaveBeenCalledWith('Failed to retire the agent', { severity: 'error' });
	});

	it('leaves the agent that took its place alone, and does nothing unconfirmed', async () => {
		mocks.confirm.mockResolvedValueOnce(false);
		await retireAgent('conv-1');
		await retireAgent('conv-old');
		expect(mocks.retire).not.toHaveBeenCalled();
		expect(mocks.notify).toHaveBeenCalledTimes(2);
	});
});

describe("renameSessionTo on the agent's conversation", () => {
	it('renames a remembered agent only once the server confirms it', async () => {
		agent.loaded = false;
		mocks.confirm.mockResolvedValueOnce(false);
		await renameSessionTo('conv-1', 'Scout', 'Juno');
		expect(mocks.rename).not.toHaveBeenCalled();
		expect(mocks.renameSession).not.toHaveBeenCalled();
		expect(mocks.banner).toHaveBeenCalledOnce();

		// Another agent took over: this is an ordinary chat again.
		mocks.isConversation.mockReturnValue(false);
		await renameSessionTo('conv-1', 'Scout', 'Juno');
		expect(mocks.rename).not.toHaveBeenCalled();
		expect(mocks.renameSession).toHaveBeenCalledWith('conv-1', 'Scout');
	});

	it('changes nothing while it cannot tell whether the chat is the agent’s', async () => {
		agent.loaded = false;
		mocks.confirm.mockResolvedValue(false);
		mocks.isConversation.mockReturnValue(false);
		await renameSessionTo('conv-1', 'Scout', 'Juno');
		expect(mocks.rename).not.toHaveBeenCalled();
		expect(mocks.renameSession).not.toHaveBeenCalled();
		expect(mocks.setTitle).not.toHaveBeenCalled();
		expect(mocks.banner).toHaveBeenCalledOnce();
		// Leaving the field with the title as it was asks for nothing.
		await renameSessionTo('conv-1', 'Juno', 'Juno');
		expect(mocks.banner).toHaveBeenCalledOnce();
	});

	it('renames an ordinary chat when there is no agent', async () => {
		mocks.isConversation.mockReturnValue(false);
		await renameSessionTo('chat-1', 'Loaded', 'Old');
		agent.loaded = false;
		await renameSessionTo('chat-1', 'Confirmed', 'Old');
		expect(mocks.renameSession.mock.calls).toEqual([['chat-1', 'Loaded'], ['chat-1', 'Confirmed']]);
		expect(mocks.banner).not.toHaveBeenCalled();
	});

	it('names the agent when only its chat already has the name', async () => {
		await renameSessionTo('conv-1', 'Scout', 'Scout');
		expect(mocks.rename).toHaveBeenCalledWith('Scout');
		await renameSessionTo('conv-1', 'Juno', 'Juno');
		expect(mocks.rename).toHaveBeenCalledOnce();
	});

	it('counts characters as the server does', async () => {
		await renameSessionTo('conv-1', '🚀' + 'a'.repeat(79), 'Juno');
		expect(mocks.rename).toHaveBeenCalledOnce();
		await renameSessionTo('conv-1', 'a'.repeat(81), 'Juno');
		expect(mocks.rename).toHaveBeenCalledOnce();
		expect(mocks.banner).toHaveBeenCalledOnce();
	});
});
