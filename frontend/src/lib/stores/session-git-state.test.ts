import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const mocks = vi.hoisted(() => ({
	getGitStatus: vi.fn(),
	getDiffStats: vi.fn(),
}));

vi.mock('$lib/api/git', () => ({
	getGitStatus: mocks.getGitStatus,
	getDiffStats: mocks.getDiffStats,
}));

import { sessionGitState } from './session-git-state.svelte';

function status(over: Record<string, unknown> = {}) {
	return {
		is_git_repo: true,
		current_branch: 'feat/thing',
		is_detached: false,
		head_commit: 'abc',
		remote_url: null,
		is_clean: false,
		has_changes: true,
		staged: 0,
		modified: 2,
		untracked: 0,
		conflicts: 0,
		ahead: 0,
		behind: 0,
		differs_from_base: true,
		unpushed: null,
		repository_id: null,
		default_branch: 'main',
		github_repo_name: null,
		files_fingerprint: 'x',
		...over,
	};
}

/** Let the store's in-flight promises settle without leaving fake time. */
const flush = () => vi.advanceTimersByTimeAsync(0);

beforeEach(() => {
	vi.useFakeTimers();
	vi.clearAllMocks();
	Object.defineProperty(document, 'hidden', { configurable: true, value: false });
	mocks.getGitStatus.mockResolvedValue(status());
	mocks.getDiffStats.mockResolvedValue({ additions: 12, deletions: 3, files_changed: 1 });
});

afterEach(() => {
	sessionGitState.reset();
	vi.useRealTimers();
});

describe('sessionGitState', () => {
	it('retries a failed read on the first return instead of waiting a period', async () => {
		mocks.getGitStatus.mockRejectedValueOnce(new Error('offline'));
		sessionGitState.watch('s1', 'proj-1');
		await flush();
		Object.defineProperty(document, 'hidden', { configurable: true, value: true });
		document.dispatchEvent(new Event('visibilitychange'));
		Object.defineProperty(document, 'hidden', { configurable: true, value: false });
		document.dispatchEvent(new Event('visibilitychange'));
		await flush();
		expect(mocks.getGitStatus).toHaveBeenCalledTimes(2);
	});
	it('retains hydrated main-panel state when returning to a background card', async () => {
		const clean = { status: status({ has_changes: false }), diffStats: null, loaded: true };
		sessionGitState.remember('s1', 'proj-1', 'wt-1', clean);
		mocks.getGitStatus.mockImplementation(() => new Promise(() => {}));
		sessionGitState.watch('s1', 'proj-1', 'wt-1');
		expect(sessionGitState.get('s1')).toEqual(clean);
		expect(sessionGitState.get('s1', 'proj-1', 'wt-1')).toEqual(clean);
		expect(sessionGitState.get('s1', 'proj-1', 'wt-2')).toBeNull();
		expect(sessionGitState.get('s1', 'other', 'wt-1')).toBeNull();
	});

	it('fetches the checkout once a card watches it', async () => {
		sessionGitState.watch('s1', 'proj-1', 'wt-1');
		await flush();

		expect(mocks.getGitStatus).toHaveBeenCalledTimes(1);
		expect(mocks.getGitStatus.mock.calls[0][0]).toBe('proj-1');
		expect(mocks.getGitStatus.mock.calls[0][1]).toBe('wt-1');
		expect(mocks.getGitStatus.mock.calls[0][3]).toBe('s1');
		expect(sessionGitState.get('s1')?.status?.has_changes).toBe(true);
		expect(sessionGitState.get('s1')?.diffStats?.additions).toBe(12);
	});

	it('dedupes: two cards on one session share a single poll', async () => {
		sessionGitState.watch('s1', 'proj-1');
		sessionGitState.watch('s1', 'proj-1');
		await flush();

		expect(mocks.getGitStatus).toHaveBeenCalledTimes(1);
	});

	it('never fetches for a session with no project', async () => {
		const release = sessionGitState.watch('chat-1', null);
		await flush();

		expect(mocks.getGitStatus).not.toHaveBeenCalled();
		expect(sessionGitState.get('chat-1')).toBeNull();
		expect(() => release()).not.toThrow();
	});

	it('aborts the in-flight request when the card unmounts', async () => {
		let signal: AbortSignal | undefined;
		mocks.getGitStatus.mockImplementation((_p, _w, options) => {
			signal = options?.signal;
			return new Promise(() => {});
		});

		const release = sessionGitState.watch('s1', 'proj-1');
		await flush();
		expect(signal?.aborted).toBe(false);

		release();
		expect(signal?.aborted).toBe(true);
	});

	it('skips the diffstat request on a clean tree', async () => {
		mocks.getGitStatus.mockResolvedValue(status({ is_clean: true, has_changes: false, modified: 0 }));

		sessionGitState.watch('s1', 'proj-1');
		await flush();

		expect(mocks.getDiffStats).not.toHaveBeenCalled();
		expect(sessionGitState.get('s1')?.diffStats).toBeNull();
	});

	it('settles quietly on an API error', async () => {
		mocks.getGitStatus.mockRejectedValue(new Error('offline'));

		sessionGitState.watch('s1', 'proj-1');
		await flush();

		expect(sessionGitState.get('s1')).toEqual({ status: null, diffStats: null, loaded: true });
	});

	it('drops the cached answer when the session moves to another checkout', async () => {
		const release = sessionGitState.watch('s1', 'proj-1', 'wt-1');
		await flush();
		release();

		sessionGitState.watch('s1', 'proj-1', 'wt-2');
		expect(sessionGitState.get('s1')).toBeNull();
		await flush();
		expect(mocks.getGitStatus).toHaveBeenLastCalledWith('proj-1', 'wt-2', expect.anything(), 's1');
	});

	describe('one poll for the whole sidebar', () => {
		/** Reads by session, answered only when the test says so. */
		const asked = () => mocks.getGitStatus.mock.calls.map((call) => call[3]);
		const own = (n: number, from = 0) => Array.from({ length: n }, (_, i) => `s${i + from}`);

		it('chats in the same project folder share one read, and one that joins later sees it at once', async () => {
			sessionGitState.watch('s1', 'proj-1', null, { shared: 'project:' });
			sessionGitState.watch('s2', 'proj-1', null, { shared: 'project:' });
			sessionGitState.watch('s3', 'proj-1');
			sessionGitState.watch('s4', 'proj-2', null, { shared: 'project:' });
			await flush();
			expect(asked()).toEqual(['s1', 's3', 's4']);
			expect(sessionGitState.get('s2')).toEqual(sessionGitState.get('s1'));
			sessionGitState.watch('s5', 'proj-1', null, { shared: 'project:' });
			expect(sessionGitState.get('s5')?.status?.has_changes).toBe(true);
			await flush();
			expect(asked()).toHaveLength(3);
		});

		it('keeps the shared read when the card it was asked through goes', async () => {
			let answer!: (value: unknown) => void;
			mocks.getGitStatus.mockImplementationOnce(() => new Promise((resolve) => (answer = resolve)));
			const release = sessionGitState.watch('s1', 'proj-1', null, { shared: 'project:' });
			sessionGitState.watch('s2', 'proj-1', null, { shared: 'project:' });
			await flush();
			release();
			expect(mocks.getGitStatus.mock.calls[0][2].signal.aborted).toBe(false);
			answer(status());
			await flush();
			expect(sessionGitState.get('s2')?.status?.has_changes).toBe(true);
		});

		it('asks through another chat after one of them is refused', async () => {
			mocks.getGitStatus.mockRejectedValueOnce(new Error('gone'));
			sessionGitState.watch('s1', 'proj-1', null, { shared: 'project:' });
			sessionGitState.watch('s2', 'proj-1', null, { shared: 'project:' });
			await vi.advanceTimersByTimeAsync(60_000);
			expect(asked()).toEqual(['s1', 's2']);
			expect(sessionGitState.get('s2')?.status?.has_changes).toBe(true);
		});

		it('starts a few reads at a time, and a slow worker does not hold up this one', async () => {
			const answers: (() => void)[] = [];
			mocks.getGitStatus.mockImplementation(() => new Promise((resolve) => answers.push(() => resolve(status({ has_changes: false })))));
			for (const id of own(5)) sessionGitState.watch(id, 'proj-1', null, { remote: true });
			for (const id of own(5, 5)) sessionGitState.watch(id, 'proj-1');
			await flush();
			expect(asked()).toEqual(['s0', 's1', 's2', 's5', 's6', 's7']);
			answers[3]();
			await flush();
			expect(asked()).toHaveLength(7);
			expect(asked().at(-1)).toBe('s8');
		});

		it('spreads the reads over the minute, and none waits longer than one', async () => {
			mocks.getGitStatus.mockResolvedValue(status({ has_changes: false }));
			const at: Record<string, number[]> = {};
			mocks.getGitStatus.mockImplementation(async (_p, _w, _o, id: string) => {
				(at[id] ??= []).push(Date.now());
				return status({ has_changes: false });
			});
			const start = Date.now();
			for (const id of own(30)) sessionGitState.watch(id, 'proj-1');
			await vi.advanceTimersByTimeAsync(300_000);
			expect(Object.keys(at)).toHaveLength(30);
			const perSecond = new Map<number, number>();
			for (const times of Object.values(at)) {
				for (let i = 1; i < times.length; i++) expect(times[i] - times[i - 1]).toBeLessThanOrEqual(60_000);
				expect(start + 300_000 - times.at(-1)!).toBeLessThanOrEqual(60_000);
				for (const time of times.slice(1)) {
					const second = Math.floor((time - start) / 1000);
					perSecond.set(second, (perSecond.get(second) ?? 0) + 1);
				}
			}
			expect(Math.max(...perSecond.values())).toBe(1);
			// No more reads than one timer per card made.
			expect(mocks.getGitStatus.mock.calls.length).toBeLessThanOrEqual(30 * 6);
		});

		it('re-reads what is due after a long time hidden, a few at a time', async () => {
			for (const id of own(10)) sessionGitState.watch(id, 'proj-1');
			await flush();
			await vi.advanceTimersByTimeAsync(10);
			mocks.getGitStatus.mockClear();
			Object.defineProperty(document, 'hidden', { configurable: true, value: true });
			document.dispatchEvent(new Event('visibilitychange'));
			await vi.advanceTimersByTimeAsync(600_000);
			expect(mocks.getGitStatus).not.toHaveBeenCalled();
			mocks.getGitStatus.mockImplementation(() => new Promise(() => {}));
			Object.defineProperty(document, 'hidden', { configurable: true, value: false });
			document.dispatchEvent(new Event('visibilitychange'));
			await flush();
			expect(mocks.getGitStatus).toHaveBeenCalledTimes(3);
		});
	});
});
