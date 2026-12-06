import { beforeEach, describe, expect, it, vi } from 'vitest';

const get = vi.fn();
const getShared = vi.fn();
const put = vi.fn();
vi.mock('$lib/api/client', () => ({ api: {
	get: (...a: unknown[]) => get(...a), getShared: (...a: unknown[]) => getShared(...a), put: (...a: unknown[]) => put(...a)
} }));

import { awayMode } from './away-mode.svelte';

describe('away mode store', () => {
	beforeEach(() => {
		get.mockReset();
		getShared.mockReset();
		put.mockReset();
		vi.unstubAllEnvs();
	});

	it('falls back to the session row when the worker does not report the flag', async () => {
		getShared.mockResolvedValue({ session_meta: { mode: 'code' } });
		get.mockResolvedValue({ away_mode: true });
		await awayMode.load('s-old-worker');
		expect(get).toHaveBeenCalledWith('/sessions/s-old-worker');
		expect(awayMode.isChatAway('s-old-worker')).toBe(true);
	});

	it('flips the flag through the owning worker and reports released questions', async () => {
		put.mockResolvedValue({ away: true, released_questions: 2 });
		const result = await awayMode.set('s-set', true);
		expect(put).toHaveBeenCalledWith('/sessions/s-set/away-mode', { away: true });
		expect(result.released_questions).toBe(2);
		expect(awayMode.isChatAway('s-set')).toBe(true);
		expect(awayMode.busy['s-set']).toBe(false);
	});

	it('follows the session row when another device or worker changes it', () => {
		awayMode.observe('s-row', true);
		expect(awayMode.isChatAway('s-row')).toBe(true);
		awayMode.observe('s-row', false);
		expect(awayMode.isChatAway('s-row')).toBe(false);
		// A flag never set is off; a row without the field (older server) changes nothing.
		awayMode.observe('s-row', true);
		awayMode.observe('s-row', undefined);
		expect(awayMode.isChatAway('s-row')).toBe(true);
		awayMode.observe('s-row', null);
		expect(awayMode.isChatAway('s-row')).toBe(false);
	});

	it('keeps the old value when the change fails', async () => {
		put.mockRejectedValue(new Error('unreachable'));
		await expect(awayMode.set('s-fail', true)).rejects.toThrow('unreachable');
		expect(awayMode.isChatAway('s-fail')).toBe(false);
		expect(awayMode.busy['s-fail']).toBe(false);
	});
});

describe('Away for all chats', () => {
	beforeEach(() => {
		awayMode.setGlobalAccess(false);
		get.mockReset();
		getShared.mockReset();
		put.mockReset();
	});

	const flush = () => new Promise<void>((resolve) => setTimeout(resolve, 0));

	it('sends nothing for someone who is not an admin', async () => {
		await awayMode.refreshGlobal();
		await expect(awayMode.setGlobal(true)).rejects.toThrow();
		expect(get).not.toHaveBeenCalled();
		expect(put).not.toHaveBeenCalled();
		expect(awayMode.globalLoaded).toBe(false);
	});

	it('is not known until the worker has answered', async () => {
		let answer!: (value: unknown) => void;
		get.mockReturnValue(new Promise((resolve) => { answer = resolve; }));
		awayMode.setGlobalAccess(true);
		expect(get).toHaveBeenCalledWith('/away-mode');
		expect(awayMode.globalLoaded).toBe(false);
		answer({ away: true });
		await flush();
		expect(awayMode.globalLoaded).toBe(true);
		expect(awayMode.globalAway).toBe(true);
	});

	it('forgets the value when admin access goes away', async () => {
		get.mockResolvedValue({ away: true });
		awayMode.setGlobalAccess(true);
		await flush();
		awayMode.setGlobalAccess(false);
		expect(awayMode.globalAway).toBe(false);
		expect(awayMode.globalLoaded).toBe(false);
	});

	it('keeps a chat\'s own flag apart from what the chat obeys', async () => {
		getShared.mockResolvedValue({ session_meta: { away_mode: false, is_worker: false } });
		await awayMode.load('s-held');
		get.mockResolvedValue({ away: true });
		awayMode.setGlobalAccess(true);
		await flush();
		expect(awayMode.isChatAway('s-held')).toBe(false);
		expect(awayMode.isEffectivelyAway('s-held')).toBe(true);
		expect(awayMode.isEffectivelyAway(null)).toBe(true);
		get.mockResolvedValue({ away: false });
		await awayMode.refreshGlobal();
		expect(awayMode.isEffectivelyAway('s-held')).toBe(false);
		expect(put).not.toHaveBeenCalled();
	});

	it('shows the worker\'s answer and returns its counts', async () => {
		get.mockResolvedValue({ away: false });
		awayMode.setGlobalAccess(true);
		await flush();
		put.mockResolvedValue({ away: true, released_questions: 2, deferred_approvals: 1 });
		const change = awayMode.setGlobal(true);
		expect(awayMode.globalBusy).toBe(true);
		expect(awayMode.globalAway).toBe(false);
		await expect(change).resolves.toEqual({ away: true, released_questions: 2, deferred_approvals: 1 });
		expect(put).toHaveBeenCalledWith('/away-mode', { away: true });
		expect(awayMode.globalAway).toBe(true);
		expect(awayMode.globalBusy).toBe(false);
	});

	it('stays truthful when the change fails, and reads again in case it landed', async () => {
		get.mockResolvedValue({ away: false });
		awayMode.setGlobalAccess(true);
		await flush();
		get.mockClear();
		put.mockRejectedValue(new Error('unreachable'));
		await expect(awayMode.setGlobal(true)).rejects.toThrow('unreachable');
		expect(awayMode.globalAway).toBe(false);
		expect(awayMode.globalBusy).toBe(false);
		expect(get).toHaveBeenCalledTimes(1);
	});
});
