/** Looking up whether a watch's creating chat still exists (stores/watch-chats.ts). */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { get } from 'svelte/store';

const apiGet = vi.hoisted(() => vi.fn());
vi.mock('$lib/api/client', () => ({ api: { get: apiGet } }));

import { CHAT_ANSWER_TTL_MS, __resetWatchChats, chatAnswer, watchChats } from './watch-chats';

const answer = (id: string) => chatAnswer(get(watchChats), id);
const settle = () => new Promise((r) => setTimeout(r, 0));

beforeEach(() => {
	__resetWatchChats();
	apiGet.mockReset();
});
afterEach(() => vi.useRealTimers());

describe('watchChats', () => {
	it('an answer means the chat exists; a 404 or a failure means not confirmed', async () => {
		apiGet.mockImplementation(async (path: string) => {
			if (path === '/sessions/here/state') return { session_id: 'here' };
			if (path === '/sessions/gone/state') throw { status: 404, detail: 'Session not found: gone' };
			throw new Error('offline');
		});
		expect(answer('here')).toBeNull();
		watchChats.confirm(['here', 'gone', 'unreachable']);
		await settle();
		expect(answer('here')).toBe(true);
		expect(answer('gone')).toBe(false);
		expect(answer('unreachable')).toBe(false);
	});

	it('looks a chat up once, again only after the answer is old, keeping it meanwhile', async () => {
		vi.useFakeTimers({ toFake: ['Date'] });
		apiGet.mockResolvedValue({});
		watchChats.confirm(['c1']);
		watchChats.confirm(['c1']);
		await settle();
		watchChats.confirm(['c1']);
		expect(apiGet).toHaveBeenCalledTimes(1);

		vi.setSystemTime(Date.now() + CHAT_ANSWER_TTL_MS + 1);
		apiGet.mockRejectedValueOnce({ status: 404 });
		watchChats.confirm(['c1']);
		// The old answer stands until the new one comes.
		expect(answer('c1')).toBe(true);
		await settle();
		expect(apiGet).toHaveBeenCalledTimes(2);
		expect(answer('c1')).toBe(false);

		// A 404 (no such chat here) is not asked again; a failure is, later.
		vi.setSystemTime(Date.now() + 10 * CHAT_ANSWER_TTL_MS);
		watchChats.confirm(['c1']);
		expect(apiGet).toHaveBeenCalledTimes(2);
		apiGet.mockRejectedValueOnce(new Error('offline'));
		watchChats.confirm(['c2']);
		await settle();
		expect(answer('c2')).toBe(false);
		vi.setSystemTime(Date.now() + CHAT_ANSWER_TTL_MS + 1);
		watchChats.confirm(['c2']);
		expect(apiGet).toHaveBeenCalledTimes(4);
	});

	it('encodes the chat id in the path', async () => {
		apiGet.mockResolvedValue({});
		watchChats.confirm(['a/b']);
		await settle();
		expect(apiGet).toHaveBeenCalledWith('/sessions/a%2Fb/state', expect.objectContaining({ signal: expect.any(AbortSignal) }));
	});
});
