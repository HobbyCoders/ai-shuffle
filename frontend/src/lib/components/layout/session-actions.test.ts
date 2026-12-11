import { beforeEach, describe, expect, it, vi } from 'vitest';

const mocks = vi.hoisted(() => ({
	retire: vi.fn(),
	notify: vi.fn(),
	reset: vi.fn(),
	refresh: vi.fn()
}));
vi.mock('$lib/api/client', () => ({ forkSession: vi.fn(), getErrorMessage: (_e: unknown, fallback: string) => fallback }));
vi.mock('$lib/stores/app-data.svelte', () => ({ appData: {} }));
vi.mock('$lib/stores/active-session', () => ({ activeSession: {} }));
vi.mock('$lib/stores/agent.svelte', () => ({ ownerAgent: { retire: mocks.retire, isConversation: () => false } }));
vi.mock('$lib/stores/agentActions.svelte', () => ({ agentActions: { reset: mocks.reset, refresh: mocks.refresh } }));
vi.mock('$lib/stores/notifications', () => ({ notify: mocks.notify }));
vi.mock('$lib/utils/clipboard', () => ({ copyText: vi.fn(), COPY_ERROR_MESSAGE: 'x' }));

import { retireAgent } from './session-actions';

beforeEach(() => {
	for (const fn of Object.values(mocks)) fn.mockReset();
});

describe('retireAgent (#2261)', () => {
	it('forgets the retired agent’s actions and asks again for the cards still drawn', async () => {
		mocks.retire.mockResolvedValueOnce(undefined);
		await retireAgent();
		expect(mocks.reset).toHaveBeenCalledOnce();
		expect(mocks.refresh).toHaveBeenCalledOnce();
		expect(mocks.reset.mock.invocationCallOrder[0]).toBeLessThan(mocks.refresh.mock.invocationCallOrder[0]);
	});

	it('keeps them when the retire was refused', async () => {
		mocks.retire.mockRejectedValueOnce(new Error('offline'));
		await retireAgent();
		expect(mocks.reset).not.toHaveBeenCalled();
		expect(mocks.notify).toHaveBeenCalledWith('Failed to retire the agent', { severity: 'error' });
	});
});
