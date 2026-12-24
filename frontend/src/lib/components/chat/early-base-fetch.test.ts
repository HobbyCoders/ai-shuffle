import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { createEarlyBaseFetch, newBranchBase } from './early-base-fetch';

const compose = {
	sessionId: null, project: 'p1', projectV2Id: null, worktreeIntent: 'worktree', worktreeMode: 'new',
	worktreeBranch: '', worktreeCreateNewBranch: false, worktreeBaseBranch: '', deviceIntent: null,
} as unknown as Parameters<typeof newBranchBase>[0];

describe('newBranchBase', () => {
	it('names the project, the picked base and the picked worker', () => {
		expect(newBranchBase(compose)).toEqual({ project_id: 'p1' });
		expect(newBranchBase({
			...compose, project: '', projectV2Id: 'v2', worktreeBaseBranch: 'dev',
			worktreeBranch: 'feat/mine', worktreeCreateNewBranch: true,
			deviceIntent: { id: 'w2' } as typeof compose.deviceIntent,
		})).toEqual({ project_v2_id: 'v2', base_branch: 'dev', target_instance_id: 'w2' });
	});

	it('is null when sending creates no new branch', () => {
		expect(newBranchBase({ ...compose, sessionId: 's1' })).toBeNull();
		expect(newBranchBase({ ...compose, worktreeIntent: 'local' })).toBeNull();
		expect(newBranchBase({ ...compose, worktreeMode: 'existing' })).toBeNull();
		expect(newBranchBase({ ...compose, worktreeBranch: 'feat/old' })).toBeNull();
		expect(newBranchBase({ ...compose, project: '' })).toBeNull();
	});
});

describe('createEarlyBaseFetch', () => {
	beforeEach(() => { vi.useFakeTimers(); });
	afterEach(() => { vi.useRealTimers(); });

	it('asks once for a burst of typing, then again only after half a minute', async () => {
		const post = vi.fn(async () => ({}));
		const early = createEarlyBaseFetch(post);
		for (let key = 0; key < 5; key++) { early.typed({ project_id: 'p1' }); await vi.advanceTimersByTimeAsync(100); }
		expect(post).not.toHaveBeenCalled();
		await vi.advanceTimersByTimeAsync(300);
		early.typed({ project_id: 'p1' });
		await vi.advanceTimersByTimeAsync(300);
		expect(post).toHaveBeenCalledTimes(1);
		await vi.advanceTimersByTimeAsync(30_000);
		early.typed({ project_id: 'p1' });
		await vi.advanceTimersByTimeAsync(300);
		expect(post).toHaveBeenCalledTimes(2);
	});

	it('runs one request per project at a time and swallows failures', async () => {
		let fail!: (reason: Error) => void;
		const post = vi.fn(() => new Promise((_, reject) => { fail = reject; }));
		const early = createEarlyBaseFetch(post);
		early.typed({ project_id: 'p1' });
		await vi.advanceTimersByTimeAsync(300);
		early.typed({ project_id: 'p1', base_branch: 'dev' });
		await vi.advanceTimersByTimeAsync(300);
		expect(post).toHaveBeenCalledTimes(1);
		fail(new Error('offline'));
		await vi.advanceTimersByTimeAsync(0);
		early.typed({ project_id: 'p1', base_branch: 'dev' });
		await vi.advanceTimersByTimeAsync(300);
		expect(post).toHaveBeenCalledTimes(2);
	});

	it('does nothing once the draft no longer creates a branch', async () => {
		const post = vi.fn(async () => ({}));
		const early = createEarlyBaseFetch(post);
		early.typed({ project_id: 'p1' });
		early.typed(null);
		await vi.advanceTimersByTimeAsync(1000);
		expect(post).not.toHaveBeenCalled();
	});
});
