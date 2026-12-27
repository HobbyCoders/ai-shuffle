import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const get = vi.hoisted(() => vi.fn());
const post = vi.hoisted(() => vi.fn());
const del = vi.hoisted(() => vi.fn());
const patch = vi.hoisted(() => vi.fn());
vi.mock('$lib/api/client', () => ({ api: { get, post, patch, delete: del } }));

import { resourceSync } from '$lib/services/resource-sync';
import { ownerAgent } from './agent.svelte';

const agent = {
	id: 'a1', name: 'Juno', conversation_session_id: 'conv-1', home_device_id: 'dev-1', status: 'idle', waiting_count: 0
};

beforeEach(() => {
	get.mockReset();
	post.mockReset();
	del.mockReset();
	patch.mockReset();
	ownerAgent.reset();
});

afterEach(() => {
	vi.useRealTimers();
});

describe('ownerAgent store (#2261)', () => {
	it('is unknown before an answer, then holds the agent or null', async () => {
		expect(ownerAgent.loaded).toBe(false);
		get.mockResolvedValueOnce(null);
		await ownerAgent.refresh();
		expect(get).toHaveBeenCalledWith('/owner/agent', { cache: 'no-store' });
		expect(ownerAgent).toMatchObject({ loaded: true, current: null, conversationId: null });
		get.mockResolvedValueOnce(agent);
		await ownerAgent.refresh();
		expect(ownerAgent.current).toEqual(agent);
		expect(ownerAgent.isConversation('conv-1')).toBe(true);
		expect(ownerAgent.isConversation('other')).toBe(false);
		expect(ownerAgent.isConversation(null)).toBe(false);
	});

	it('knows the agent it saw last before the first answer, and drops one that is gone', async () => {
		localStorage.setItem('aishuffle:owner-agent', JSON.stringify({ account: 'admin:sam', id: 'a1', name: 'Juno', conversation_session_id: 'conv-1' }));
		let answer!: (value: unknown) => void;
		get.mockReturnValueOnce(new Promise((resolve) => (answer = resolve)));
		const stop = ownerAgent.watch('admin:sam');
		expect(ownerAgent).toMatchObject({ loaded: false, conversationId: 'conv-1' });
		expect(ownerAgent.current?.name).toBe('Juno');
		answer(null);
		await vi.waitFor(() => expect(ownerAgent.loaded).toBe(true));
		expect(ownerAgent.current).toBeNull();
		expect(localStorage.getItem('aishuffle:owner-agent')).toBeNull();
		stop();
	});

	it('remembers an answer for its account alone, and forgets it on sign-out', async () => {
		get.mockResolvedValueOnce(agent);
		const stop = ownerAgent.watch('admin:sam');
		await vi.waitFor(() => expect(ownerAgent.loaded).toBe(true));
		stop();
		const saved = localStorage.getItem('aishuffle:owner-agent')!;
		expect(JSON.parse(saved)).toEqual({ account: 'admin:sam', id: 'a1', name: 'Juno', conversation_session_id: 'conv-1' });
		ownerAgent.reset();
		expect(localStorage.getItem('aishuffle:owner-agent')).toBeNull();

		localStorage.setItem('aishuffle:owner-agent', saved);
		get.mockRejectedValueOnce(new Error('offline'));
		const stopOther = ownerAgent.watch('admin:alex');
		expect(ownerAgent.current).toBeNull();
		stopOther();
	});

	it('confirms a remembered agent with the server before anything is done to it', async () => {
		localStorage.setItem('aishuffle:owner-agent', JSON.stringify({ account: 'admin:sam', id: 'a1', name: 'Juno', conversation_session_id: 'conv-1' }));
		get.mockRejectedValueOnce(new Error('offline')).mockRejectedValueOnce(new Error('offline'))
			.mockResolvedValueOnce({ ...agent, id: 'a2', conversation_session_id: 'conv-2' });
		const stop = ownerAgent.watch('admin:sam');
		await ownerAgent.refresh();
		await expect(ownerAgent.confirm()).resolves.toBe(false);
		expect(ownerAgent.isConversation('conv-1')).toBe(true);
		await expect(ownerAgent.confirm()).resolves.toBe(true);
		expect(ownerAgent.isConversation('conv-1')).toBe(false);
		await ownerAgent.confirm();
		expect(get).toHaveBeenCalledTimes(3);
		stop();
	});

	it('keeps the last answer when a refresh fails', async () => {
		get.mockResolvedValueOnce(agent).mockRejectedValueOnce(new Error('offline'));
		await ownerAgent.refresh();
		await ownerAgent.refresh();
		expect(ownerAgent.current).toEqual(agent);
	});

	it('treats an answer that is not an agent as none', async () => {
		get.mockResolvedValueOnce({ detail: 'odd' });
		await ownerAgent.refresh();
		expect(ownerAgent).toMatchObject({ loaded: true, current: null });
	});

	it('starts the agent on the chosen worker and holds it', async () => {
		post.mockResolvedValueOnce(agent);
		await expect(ownerAgent.start('worker-2')).resolves.toEqual(agent);
		expect(post).toHaveBeenCalledWith('/owner/agent', { worker_id: 'worker-2' });
		expect(ownerAgent.current).toEqual(agent);
		post.mockResolvedValueOnce(agent);
		await ownerAgent.start(null);
		expect(post).toHaveBeenLastCalledWith('/owner/agent', {});
	});

	it('passes the server refusal on, and refuses a second start while one runs', async () => {
		const refusal = Object.assign(new Error('x'), { detail: "Can't confirm no agent exists yet: Laptop is offline." });
		let fail!: (e: unknown) => void;
		post.mockReturnValueOnce(new Promise((_, reject) => (fail = reject)));
		const first = ownerAgent.start(null);
		expect(ownerAgent.starting).toBe(true);
		await expect(ownerAgent.start(null)).rejects.toThrow('already being started');
		fail(refusal);
		await expect(first).rejects.toBe(refusal);
		expect(ownerAgent).toMatchObject({ starting: false, current: null });
	});

	it('retires the agent: the row goes at once and a refresh on its way cannot bring it back', async () => {
		get.mockResolvedValueOnce(agent);
		await ownerAgent.refresh();
		let late!: (body: unknown) => void;
		get.mockReturnValueOnce(new Promise((done) => (late = done)));
		const stale = ownerAgent.refresh();
		del.mockResolvedValueOnce({ retired: true });
		await ownerAgent.retire();
		expect(del).toHaveBeenCalledWith('/owner/agent');
		expect(ownerAgent).toMatchObject({ loaded: true, current: null, conversationId: null });
		late(agent);
		await stale;
		expect(ownerAgent.current).toBeNull();
		expect(ownerAgent.isConversation('conv-1')).toBe(false);
	});

	it('keeps the agent shown when retiring is refused', async () => {
		get.mockResolvedValueOnce(agent);
		await ownerAgent.refresh();
		const refusal = Object.assign(new Error('x'), { detail: "The agent's worker Server is offline." });
		del.mockRejectedValueOnce(refusal);
		await expect(ownerAgent.retire()).rejects.toBe(refusal);
		expect(ownerAgent.current).toEqual(agent);
	});

	it('renames the agent at once, and a refresh on its way cannot bring the old name back', async () => {
		get.mockResolvedValueOnce(agent);
		await ownerAgent.refresh();
		let late!: (body: unknown) => void;
		get.mockReturnValueOnce(new Promise((done) => (late = done)));
		const stale = ownerAgent.refresh();
		patch.mockResolvedValueOnce({ ...agent, name: 'Scout' });
		await ownerAgent.rename('Scout');
		expect(patch).toHaveBeenCalledWith('/owner/agent', { name: 'Scout' });
		late(agent);
		await stale;
		expect(ownerAgent.current).toEqual({ ...agent, name: 'Scout' });
	});

	it('keeps the name shown when renaming is refused', async () => {
		get.mockResolvedValueOnce(agent);
		await ownerAgent.refresh();
		const refusal = Object.assign(new Error('x'), { detail: "The agent's worker Server is offline." });
		patch.mockRejectedValueOnce(refusal);
		await expect(ownerAgent.rename('Scout')).rejects.toBe(refusal);
		expect(ownerAgent.current).toEqual(agent);
	});

	it('drops an answer that lands after a reset (sign-out)', async () => {
		let answer!: (body: unknown) => void;
		get.mockReturnValueOnce(new Promise((done) => (answer = done)));
		const pending = ownerAgent.refresh();
		ownerAgent.reset();
		answer(agent);
		await pending;
		expect(ownerAgent).toMatchObject({ loaded: false, current: null });
	});

	it('refreshes every minute while watched, and stops when the last watcher leaves', async () => {
		vi.useFakeTimers();
		get.mockResolvedValue(null);
		const stopA = ownerAgent.watch();
		const stopB = ownerAgent.watch();
		await vi.advanceTimersByTimeAsync(0);
		expect(get).toHaveBeenCalledTimes(1);
		await vi.advanceTimersByTimeAsync(60_000);
		expect(get).toHaveBeenCalledTimes(2);
		stopA();
		stopA();
		await vi.advanceTimersByTimeAsync(60_000);
		expect(get).toHaveBeenCalledTimes(3);
		stopB();
		await vi.advanceTimersByTimeAsync(120_000);
		expect(get).toHaveBeenCalledTimes(3);
	});

	it('reads the agent again when a worker says it changed, while watched', async () => {
		vi.useFakeTimers();
		get.mockResolvedValue(null);
		const stop = ownerAgent.watch();
		await vi.advanceTimersByTimeAsync(0);
		resourceSync.invalidate(['owner_agent']);
		await vi.advanceTimersByTimeAsync(200);
		expect(get).toHaveBeenCalledTimes(2);
		stop();
		resourceSync.invalidate(['owner_agent']);
		await vi.advanceTimersByTimeAsync(200);
		expect(get).toHaveBeenCalledTimes(2);
	});
});
