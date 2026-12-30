/**
 * Tests for the git store's state-coherence guarantees.
 *
 * Covered here (docs/PERFORMANCE_REVIEW_2026-08.md §3.3):
 *
 * - **G4 / cleaned-up worktree**: when the backend reports the worktree is gone
 *   (404), the store fails closed — drops any stale `is_git_repo: true` and
 *   surfaces a definitive no-repo status so the header hides Ship It instead of
 *   acting on a folder that no longer has a repo.
 * - **G4 / checkout-keyed cache**: two sessions resolving to the same checkout
 *   share one cache entry, so a switch never shows an empty header; an unknown
 *   context keeps the last-known values as a stale placeholder rather than
 *   blanking.
 * - **G4 / request versioning**: a slow in-flight response for a key never
 *   overwrites a newer one for the same key.
 * - **G6**: inline mutation payloads are applied, with no redundant refetches.
 * - **G7**: an unchanged status poll genuinely notifies nobody.
 * - **G10c**: a single GitHub-auth failure does not flip GitHub availability,
 *   and it never touches local repository state.
 *
 * The repo's convention is to mock the API module (see gitCheckoutAction.test.ts).
 */

import { describe, it, expect, vi, beforeEach } from 'vitest';

const mocks = vi.hoisted(() => ({
	getGitStatus: vi.fn(),
	getPrState: vi.fn(),
	getBranches: vi.fn(),
	getCommitGraph: vi.fn(),
	getWorktrees: vi.fn(),
	getDiffStats: vi.fn(),
	getChangedFiles: vi.fn(),
	fetchRemote: vi.fn(),
	commitChanges: vi.fn(),
	pushCommits: vi.fn(),
	pullFromRemote: vi.fn(),
	stageFiles: vi.fn(),
	unstageFiles: vi.fn(),
	discardChanges: vi.fn()
}));

vi.mock('$lib/api/git', async (importOriginal) => {
	const actual = await importOriginal<typeof import('$lib/api/git')>();
	return { ...actual, ...mocks };
});

import { transformGitStatus, type GitStatus, type PrState } from '$lib/api/git';
import { get } from 'svelte/store';
import { git, gitSnapshot } from './git.svelte';

/** A canonical status, freshly constructed each call — reference equality can
 *  never accidentally make two of these "equal". */
function status(overrides: Record<string, unknown> = {}): GitStatus {
	return transformGitStatus({
		is_git_repo: true,
		current_branch: 'feat/x',
		default_branch: 'main',
		repository_id: 'repo-1',
		modified: ['a.ts', 'b.ts'],
		untracked: ['c.ts'],
		ahead: 1,
		differs_from_base: true,
		...overrides
	});
}

function prState(number: number | null = 7, extra: Partial<PrState> = {}): PrState {
	return {
		current_branch: 'feat/x',
		has_github: true,
		open_pr: number === null
			? null
			: { number, title: 'Do a thing', url: `https://x/pull/${number}`, draft: false, state: 'OPEN', mergeable: null },
		lookup_failed: false,
		served_stale: false,
		...extra
	};
}

function deferred<T>() {
	let resolve!: (v: T) => void;
	const promise = new Promise<T>((r) => { resolve = r; });
	return { promise, resolve };
}

beforeEach(() => {
	for (const m of Object.values(mocks)) m.mockReset();
	git.clear();
	vi.spyOn(console, 'warn').mockImplementation(() => {});
	vi.spyOn(console, 'error').mockImplementation(() => {});
	vi.spyOn(console, 'debug').mockImplementation(() => {});

	mocks.getGitStatus.mockResolvedValue(status());
	mocks.getBranches.mockResolvedValue([{ name: 'feat/x', current: true, remote: false }]);
	mocks.getCommitGraph.mockResolvedValue({ commits: [] });
	mocks.getWorktrees.mockResolvedValue([]);
	mocks.getDiffStats.mockResolvedValue({ additions: 3, deletions: 1, files_changed: 2 });
	mocks.getChangedFiles.mockResolvedValue({ files: [] });
	mocks.getPrState.mockResolvedValue(prState());
	// Background remote fetch is fire-and-forget; keep it inert.
	mocks.fetchRemote.mockRejectedValue(new Error('no remote'));
});

describe('git store — repository capability changes', () => {
	it('skips both diffs on a clean open and picks up external edits on a status poll', async () => {
		mocks.getGitStatus.mockResolvedValueOnce(status({ modified: [], untracked: [] }));
		await git.loadRepository('p', false, 's');
		expect(mocks.getDiffStats).not.toHaveBeenCalled();
		expect(mocks.getChangedFiles).not.toHaveBeenCalled();
		expect(git.current.diffStats?.files_changed).toBe(0);

		mocks.getChangedFiles.mockResolvedValue({ files: [{ file: 'a.ts' }, { file: 'b.ts' }, { file: 'c.ts' }] });
		await git.refreshStatus();
		await git.refreshStatus(); // Same files; no extra reads.
		expect(mocks.getDiffStats).toHaveBeenCalledTimes(1);
		expect(mocks.getChangedFiles).toHaveBeenCalledTimes(1);
		expect(git.current.diffStats?.files_changed).toBe(2);
		expect(git.current.changedFiles).toHaveLength(3);
	});

	it('publishes status and releases the next poll while a slow file list is in flight', async () => {
		await git.loadRepository('p', false, 's');
		const files = deferred<any>();
		mocks.getChangedFiles.mockReturnValueOnce(files.promise);
		mocks.getGitStatus.mockResolvedValue(status({ modified: ['d.ts'], ahead: 2 }));
		const poll = git.refreshStatus();
		await vi.waitFor(() => expect(mocks.getChangedFiles).toHaveBeenCalledTimes(2));
		expect(git.current.status?.ahead).toBe(2);
		await poll;
		mocks.getGitStatus.mockResolvedValue(status({ modified: ['d.ts'], ahead: 3 }));
		await git.refreshStatus();
		expect(git.current.status?.ahead).toBe(3);
		expect(mocks.getChangedFiles).toHaveBeenCalledTimes(2);
		files.resolve({ files: [{ file: 'd.ts' }] });
		await vi.waitFor(() => expect(git.current.changedFiles?.[0]?.file).toBe('d.ts'));
	});

	it.each(['getDiffStats', 'getChangedFiles'] as const)('keeps both details and retries a failed %s', async (method) => {
		await git.loadRepository('p', false, 's');
		mocks.getGitStatus.mockResolvedValue(status({ modified: ['d.ts'], ahead: 2 }));
		mocks.getChangedFiles.mockResolvedValue({ files: [{ file: 'd.ts' }] });
		mocks.getDiffStats.mockResolvedValue({ additions: 1, deletions: 0, files_changed: 1 });
		mocks[method].mockRejectedValueOnce(new Error('owner offline'));
		await git.refreshStatus();
		await new Promise((resolve) => setTimeout(resolve, 0));
		expect(mocks[method]).toHaveBeenCalledTimes(2);
		expect(git.current.status?.ahead).toBe(2);
		expect(git.current.changedFiles).toEqual([]);
		expect(git.current.diffStats?.files_changed).toBe(2);
		await git.refreshStatus();
		await vi.waitFor(() => expect(git.current.changedFiles?.[0]?.file).toBe('d.ts'));
		expect(git.current.diffStats?.files_changed).toBe(1);
		expect(mocks[method]).toHaveBeenCalledTimes(3);
	});

	it.each(['switch', 'clear', 'clean'])('drops late file details after %s', async (action) => {
		await git.loadRepository('p', false, 's');
		const files = deferred<any>();
		mocks.getChangedFiles.mockReturnValueOnce(files.promise);
		mocks.getGitStatus.mockResolvedValueOnce(status({ modified: ['old.ts'] }));
		await git.refreshStatus();
		mocks.getGitStatus.mockResolvedValue(status({ modified: [], untracked: [] }));
		if (action === 'switch') await git.loadRepository('q', false, 'other');
		else if (action === 'clear') git.clear();
		else await git.refreshStatus();
		files.resolve({ files: [{ file: 'old.ts' }] });
		await new Promise((resolve) => setTimeout(resolve, 0)); // Drain the detached response before checking.
		expect(git.current.changedFiles).toEqual(action === 'clear' ? null : []);
		expect(git.current.diffStats?.files_changed ?? 0).toBe(0);
	});

	it('hydrates a plain folder without calling repository-only endpoints, then reloads after git init', async () => {
		mocks.getGitStatus.mockResolvedValue(transformGitStatus({ is_git_repo: false }));
		git.setWorkerTarget({ workerId: 'local', branch: null });
		await git.loadRepository('plain-folder');
		expect(git.current).toMatchObject({ hydrated: true, error: null, status: { is_git_repo: false }, branches: [] });
		expect(mocks.getBranches).not.toHaveBeenCalled();
		expect(mocks.getWorktrees).not.toHaveBeenCalled();
		expect(mocks.getPrState).not.toHaveBeenCalled();
		mocks.getGitStatus.mockResolvedValue(status());
		await git.refreshStatus();
		expect(git.current).toMatchObject({ hydrated: true, error: null, status: { is_git_repo: true } });
		expect(git.current.branches).toHaveLength(1);
		expect(mocks.getPrState).toHaveBeenCalled();
	});
});

describe('git store — selected worker without a session', () => {
	it('names the checkout by project, worker and worktree, whatever branch it is on', async () => {
		const key = () => get(gitSnapshot).checkoutKey;
		mocks.getGitStatus.mockResolvedValue(status({ current_branch: 'main' }));
		git.setWorkerTarget(null);
		await git.loadRepository('project-a');
		const first = key();
		mocks.getGitStatus.mockResolvedValue(status({ current_branch: 'feat/new' }));
		await git.refreshStatus();
		expect(get(gitSnapshot).contextKey).toBe('project-a#br:feat/new');
		expect(key()).toBe(first);
		git.setWorkerTarget({ workerId: 'local', branch: null });
		expect(key()).toBe(first);

		const others = [];
		git.setWorkerTarget({ workerId: 'worker-b', branch: null });
		others.push(key());
		git.setWorkerTarget({ workerId: 'local', branch: 'feat/x' });
		others.push(key());
		git.setWorkerTarget(null);
		await git.loadForWorktree('project-a', 'wt-1');
		others.push(key());
		await git.loadRepository('project-b');
		others.push(key());
		expect(new Set([first, ...others]).size).toBe(5);
	});

	it('targets both status and pull, isolating same-branch caches by worker', async () => {
		const a = { workerId: 'worker-a', branch: 'main' };
		const b = { workerId: 'worker-b', branch: 'main' };
		git.setWorkerTarget(a);
		mocks.getGitStatus.mockResolvedValue(status({ current_branch: 'main', behind: 0 }));
		await git.loadRepository('canonical-project');
		git.setWorkerTarget(b);
		mocks.getGitStatus.mockResolvedValue(status({ current_branch: 'main', behind: 1 }));
		await git.loadRepository('canonical-project');
		expect(mocks.getGitStatus).toHaveBeenLastCalledWith('canonical-project', undefined, undefined, b);
		expect(git.current.status?.behind).toBe(1);
		const target = git.captureTarget();
		const pending = deferred<any>();
		mocks.pullFromRemote.mockReturnValue(pending.promise);
		const pull = git.pull('merge', false, target);
		expect(mocks.pullFromRemote).toHaveBeenCalledWith('canonical-project', { strategy: 'merge', auto_stash: false }, undefined, b);
		git.setWorkerTarget(a);
		git.restoreCacheImmediate('canonical-project');
		expect(git.current.status?.behind).toBe(0);
		mocks.getGitStatus.mockResolvedValue(status({ current_branch: 'main', behind: 0 }));
		await git.loadRepository('canonical-project');
		expect(git.current.status?.behind).toBe(0);
		pending.resolve({ status: status({ behind: 5 }), diff_stats: null });
		await pull;
		expect(git.current.status?.behind).toBe(0);
		expect(mocks.getWorktrees).not.toHaveBeenCalled();
	});
});

describe('git store — a failed panel action is not "Git unavailable"', () => {
	it('leaves the shared error alone when pull, push or commit is refused', async () => {
		mocks.getGitStatus.mockResolvedValue(status());
		await git.loadRepository('action-failures');
		expect(git.current.error).toBeNull();
		const refusal = { status: 409, detail: 'Cannot pull: you have uncommitted changes.' };
		mocks.pullFromRemote.mockRejectedValueOnce(refusal);
		await expect(git.pull('merge', false)).rejects.toBe(refusal);
		mocks.pushCommits.mockRejectedValueOnce({ status: 400, detail: '! [rejected] main -> main (fetch first)' });
		await expect(git.pushCommits(undefined, true, false)).rejects.toBeTruthy();
		mocks.commitChanges.mockRejectedValueOnce({ status: 400, detail: 'nothing to commit' });
		await expect(git.commitChanges('msg')).rejects.toBeTruthy();
		// The Git panel reports these itself; a shared error would swap the
		// whole panel for "Git unavailable · Retry" and hide that report.
		expect(git.current.error).toBeNull();
	});
});

describe('git store — project isolation and positive non-repo cache', () => {
	it.each([false, true])('never shows project A branches while B loads (restore=%s)', async (restore) => {
		await git.loadRepository('git-A');
		const pending = deferred<GitStatus>();
		mocks.getGitStatus.mockReturnValueOnce(pending.promise);
		if (restore) git.restoreCacheImmediate('plain-B');
		const load = git.loadRepository('plain-B');
		expect(git.current.status).toBeNull();
		expect(git.current.branches).toEqual([]);
		expect(git.current.diffStats).toBeNull();
		expect(git.current.prState).toBeNull();
		expect(git.current.loading).toBe(true);
		expect(git.current.hydrated).toBe(false);
		pending.resolve(status({ is_git_repo: false, current_branch: null }));
		await load;
		expect(git.current.status?.is_git_repo).toBe(false);
		expect(git.current.branches).toEqual([]);
	});

	it.each([false, true])('restores project non-repo memory for an unbound existing session (evict=%s)', async evict => {
		mocks.getGitStatus.mockResolvedValueOnce(status({ is_git_repo: false, current_branch: null }));
		await git.loadRepository('plain-B', false, 'original-plain-chat');
		for (let i = 0; i < (evict ? 11 : 1); i++) await git.loadRepository(`git-${i}`);
		git.restoreCacheImmediate('plain-B', null, 'project', 'returning-plain-chat');
		expect(git.current.status?.is_git_repo).toBe(false);
		expect(git.current.hydrated).toBe(true);
		expect(git.current.branches).toEqual([]);
		const pending = deferred<GitStatus>();
		mocks.getGitStatus.mockReturnValueOnce(pending.promise);
		const load = git.loadRepository('plain-B', false, 'returning-plain-chat');
		expect(git.current.status?.is_git_repo).toBe(false);
		pending.resolve(status({ is_git_repo: false, current_branch: null }));
		await load;
	});

	it('never lends project non-repo memory to a branch-bound session', async () => {
		mocks.getGitStatus.mockResolvedValueOnce(status({ is_git_repo: false, current_branch: null }));
		await git.loadRepository('plain-B');
		await git.loadRepository('git-A');
		git.restoreCacheImmediate('plain-B', null, 'project', 'bound-chat', 'feature/bound');
		expect(git.current.status).toBeNull();
		expect(git.current.hydrated).toBe(false);
		mocks.getGitStatus.mockResolvedValueOnce(status({ is_git_repo: false, current_branch: null }));
		await git.loadRepository('plain-B', false, 'bound-chat');
		expect(git.current.error).toContain('unavailable');
		expect(git.current.status?.is_git_repo).not.toBe(false);
	});

	it('clears all git collections on a positive non-repo poll and remembers it', async () => {
		await git.loadRepository('plain-B');
		mocks.getGitStatus.mockResolvedValueOnce(status({ is_git_repo: false, current_branch: null }));
		await git.refreshStatus();
		expect(git.current.branches).toEqual([]);
		expect(git.current.prState).toBeNull();
		expect(git.current.diffStats).toBeNull();
		await git.loadRepository('git-A');
		git.restoreCacheImmediate('plain-B');
		expect(git.current.status?.is_git_repo).toBe(false);
		expect(git.current.branches).toEqual([]);
	});
});

describe('git store — cleaned-up / reused worktree', () => {
	it('reports a definitive no-repo status when the worktree folder is gone (404)', async () => {
		mocks.getGitStatus.mockRejectedValue({ status: 404, detail: 'Worktree not found' });

		await git.loadForWorktree('proj-1', 'wt-gone');

		// Fail closed: is_git_repo must be false so Ship It / git controls hide,
		// not left at a stale true from a prior populated load.
		expect(git.current.status?.is_git_repo).toBe(false);
		expect(git.worktreeGone).toBe(true);
		// Stale collections cleared so nothing resurrects the old repo view.
		expect(git.current.branches).toEqual([]);
		expect(git.current.diffStats).toBeNull();
		expect(git.current.loading).toBe(false);
		// A POSITIVE finding, not a switch placeholder — the header must render it.
		expect(git.current.hydrated).toBe(true);
		expect(git.current.stale).toBe(false);
	});

	it('does NOT treat a project (non-worktree) load 404 as a gone worktree', async () => {
		// worktree-gone handling is scoped to worktree sessions; a project-level
		// failure keeps the normal error path (no false "no repo" signal).
		mocks.getGitStatus.mockRejectedValue({ status: 404, detail: 'boom' });

		await git.loadRepository('proj-1');

		expect(git.worktreeGone).toBe(false);
		expect(git.current.error).toBeTruthy();
	});
});

describe('git store — optional worktree list', () => {
	it.each([404, 500])('keeps resumed session Git usable when listing fails (%s)', async (code) => {
		mocks.getWorktrees.mockRejectedValue({ status: code, detail: 'Project not found' });
		await git.loadRepository('pv2-only', false, 'resumed-here');
		expect(git.current.error).toBeNull();
		expect(git.current.hydrated).toBe(true);
		expect(git.current.stale).toBe(false);
		expect(git.current.status?.is_git_repo).toBe(true);
		expect(git.current.prState?.open_pr?.number).toBe(7);
		expect(git.current.worktrees).toEqual([]);
		await git.loadWorktrees();
		expect(git.current.error).toBeNull();
		expect(git.current.status?.current_branch).toBe('feat/x');
	});
});

describe('git store — initial owner failure recovery', () => {
	it.each([null, 'wt-remote'])('hydrates the complete header on the next poll (%s)', async (worktreeId) => {
		git.setRemoteSession('remote-session', true);
		mocks.getGitStatus.mockRejectedValueOnce({ status: 503, detail: 'token rejected' });
		if (worktreeId) await git.loadForWorktree('p1', worktreeId, false, 'remote-session');
		else await git.loadRepository('p1', false, 'remote-session');
		expect(git.current.hydrated).toBe(false);

		await git.refreshStatus();

		expect(git.current.hydrated).toBe(true);
		expect(git.current.error).toBeNull();
		expect(git.current.prState?.open_pr?.number).toBe(7);
		expect(git.current.branches).toHaveLength(1);
		expect(git.current.sessionId).toBe('remote-session');
		expect(mocks.getPrState).toHaveBeenCalledWith('p1', worktreeId ?? undefined, 'remote-session');
		expect(mocks.getWorktrees).not.toHaveBeenCalled();
	});
});

describe('git store — owner stops answering a hydrated chat', () => {
	it.each([
		['the owner does not answer', { status: 503, detail: 'The owning worker did not answer this Git read.' }, 'The owning worker did not answer this Git read.'],
		['this worker cannot be reached', new TypeError('Failed to fetch'), 'Could not reach this worker.'],
	])('shows the retryable error on a failed poll, keeps backoff, and clears on the next good poll: %s', async (_why, failure, message) => {
		git.setRemoteSession('remote-session', true);
		await git.loadRepository('p1', false, 'remote-session');
		expect(git.current).toMatchObject({ hydrated: true, error: null });

		mocks.getGitStatus.mockRejectedValueOnce(failure);
		await git.refreshStatus();

		// The header swaps its write actions for "Git unavailable · Retry".
		expect(git.current.error).toBe(message);
		// A missing answer is not a verdict: the checkout stays a repository.
		expect(git.current.hydrated).toBe(true);
		expect(git.current.status?.is_git_repo).toBe(true);
		expect(git.current.status?.current_branch).toBe('feat/x');
		expect(git.current.branches).toHaveLength(1);

		// A Retry that fails the same way says the same.
		mocks.getGitStatus.mockRejectedValueOnce(failure);
		await git.retryLoad();
		expect(git.current.error).toBe(message);

		// The next cycle inside the backoff window does not ask again.
		mocks.getGitStatus.mockRejectedValueOnce(failure);
		await git.refreshStatus();
		const calls = mocks.getGitStatus.mock.calls.length;
		await git.refreshStatus();
		expect(mocks.getGitStatus).toHaveBeenCalledTimes(calls);

		const clock = vi.spyOn(Date, 'now').mockReturnValue(Date.now() + 60_000);
		try {
			await git.refreshStatus();
		} finally {
			clock.mockRestore();
		}
		expect(mocks.getGitStatus).toHaveBeenCalledTimes(calls + 1);
		expect(git.current.error).toBeNull();
		expect(git.current.status?.current_branch).toBe('feat/x');
	});

	describe.each([
		['a 503', { status: 503, detail: 'The owning worker did not answer this Git read.' }],
		['a rejected fetch', new TypeError('Failed to fetch')],
	])('a file list that a stage left behind, after %s', (_why, failure) => {
		const file = (category: string) => ({ files: [{ file: 'a.ts', category }] });
		const staged = () => status({ staged: ['a.ts'], modified: ['b.ts'] });
		const listed = () => git.current.changedFiles?.map((f) => (f as unknown as { category: string }).category);
		let now = 0;

		/** One status poll past any backoff, with the reads it starts. */
		async function poll() {
			const clock = vi.spyOn(Date, 'now').mockReturnValue(now += 120_000);
			try {
				await git.refreshStatus();
				await new Promise((resolve) => setTimeout(resolve));
			} finally {
				clock.mockRestore();
			}
		}

		beforeEach(async () => {
			now = Date.now();
			mocks.getChangedFiles.mockResolvedValue(file('modified'));
			await git.loadRepository('p1', false, 's');
			expect(listed()).toEqual(['modified']);
			// From here the checkout has the file staged, and every poll says the same.
			mocks.stageFiles.mockResolvedValue({ status: staged(), diff_stats: null });
			mocks.pushCommits.mockResolvedValue({ status: staged(), diff_stats: null });
			mocks.getGitStatus.mockImplementation(async () => staged());
			mocks.getChangedFiles.mockReset().mockResolvedValue(file('staged'));
		});

		it('is read again on the next good poll, once', async () => {
			mocks.getChangedFiles.mockRejectedValueOnce(failure);
			await git.stageFiles(['a.ts']);
			await git.refreshChangedFiles(); // the panel's own read: skipped by the backoff
			expect(mocks.getChangedFiles).toHaveBeenCalledTimes(1);
			expect(listed()).toEqual(['modified']);

			// Polls that get no answer do not ask for the list.
			mocks.getGitStatus.mockRejectedValueOnce(failure).mockRejectedValueOnce(failure);
			await poll();
			await poll();
			expect(mocks.getChangedFiles).toHaveBeenCalledTimes(1);

			await poll();
			expect(listed()).toEqual(['staged']);
			await poll();
			expect(mocks.getChangedFiles).toHaveBeenCalledTimes(2);
		});

		it('is read again when the backoff skipped its only read', async () => {
			mocks.getGitStatus.mockRejectedValueOnce(failure);
			await git.refreshStatus();
			await git.stageFiles(['a.ts']);
			expect(mocks.getChangedFiles).not.toHaveBeenCalled();

			await poll();
			expect(listed()).toEqual(['staged']);
		});

		it('is asked for once per good poll while the list itself keeps failing', async () => {
			mocks.getChangedFiles.mockReset().mockRejectedValue(failure);
			await git.stageFiles(['a.ts']);
			for (let polls = 1; polls <= 3; polls++) {
				await poll();
				expect(mocks.getChangedFiles).toHaveBeenCalledTimes(1 + polls);
			}
		});

		it('is still read again after a push, which brings a status but no list', async () => {
			mocks.getChangedFiles.mockRejectedValueOnce(failure);
			await git.stageFiles(['a.ts']);
			await git.pushCommits();

			await poll();
			expect(listed()).toEqual(['staged']);
		});
	});

	it('keeps the error, and so the write gate, through a Retry until a read succeeds', async () => {
		git.setRemoteSession('remote-session', true);
		await git.loadRepository('p1', false, 'remote-session');
		const healthy = git.current.status;
		mocks.getGitStatus.mockRejectedValueOnce({ status: 503, detail: 'The owning worker did not answer this Git read.' });
		await git.refreshStatus();
		expect(git.current.error).toBe('The owning worker did not answer this Git read.');

		let answer!: (value: unknown) => void;
		mocks.getGitStatus.mockReturnValueOnce(new Promise((resolve) => { answer = resolve; }));
		const retry = git.retryLoad();
		await Promise.resolve();
		// The owner is still silent: the cached snapshot must not offer writes.
		expect(git.current.error).toBe('The owning worker did not answer this Git read.');
		expect(git.current.status?.is_git_repo).toBe(true);

		answer(healthy);
		await retry;
		expect(git.current.error).toBeNull();
		expect(git.current).toMatchObject({ hydrated: true, stale: false });
	});

	it('keeps the error when the Retry also gets no answer', async () => {
		git.setRemoteSession('remote-session', true);
		await git.loadRepository('p1', false, 'remote-session');
		mocks.getGitStatus.mockRejectedValueOnce({ status: 503, detail: 'The owning worker did not answer this Git read.' });
		await git.refreshStatus();

		mocks.getGitStatus.mockRejectedValueOnce({ status: 503, detail: 'The owning worker did not answer this Git read.' });
		await git.retryLoad();
		expect(git.current.error).toBe('The owning worker did not answer this Git read.');
		expect(git.current.status?.current_branch).toBe('feat/x');
	});

	it('brings the outage back with the cached snapshot on a return, and only a good read clears it', async () => {
		const silent = { status: 503, detail: 'The owning worker did not answer this Git read.' };
		git.setRemoteSession('remote-session', true);
		await git.loadRepository('p1', false, 'remote-session');
		mocks.getGitStatus.mockRejectedValueOnce(silent);
		await git.refreshStatus();
		expect(git.current.error).toBe(silent.detail);

		// Away to a healthy local chat: it does not inherit the remote outage.
		git.restoreCacheImmediate('p2', null, 'project', 'local-session');
		await git.loadRepository('p2', false, 'local-session');
		expect(git.current.error).toBeNull();

		// Back, owner still silent: the cached snapshot returns WITH its outage.
		git.restoreCacheImmediate('p1', null, 'project', 'remote-session');
		expect(git.current).toMatchObject({ hydrated: true, error: silent.detail });
		let answer!: (value: unknown) => void;
		const healthy = { ...git.current.status };
		mocks.getGitStatus.mockReturnValueOnce(new Promise((resolve) => { answer = resolve; }));
		const reload = git.loadRepository('p1', false, 'remote-session');
		await Promise.resolve();
		expect(git.current.error).toBe(silent.detail);

		answer(healthy);
		await reload;
		expect(git.current.error).toBeNull();

		// Cleared for good: the next return is clean.
		git.restoreCacheImmediate('p2', null, 'project', 'local-session');
		git.restoreCacheImmediate('p1', null, 'project', 'remote-session');
		expect(git.current.error).toBeNull();
	});

	it('a checkout reported absent never comes back writable from the cache', async () => {
		const message = "This chat's checkout lives on worker-b. It isn't set up there right now.";
		const absent = { status: 409, detail: message, body: { detail: { error_code: 'checkout_absent', worker_name: 'worker-b', error: message } } };
		git.setRemoteSession('remote-session', true);
		await git.loadRepository('p1', false, 'remote-session');
		mocks.getGitStatus.mockRejectedValueOnce({ status: 503, detail: 'The owning worker did not answer this Git read.' });
		await git.refreshStatus();
		expect(git.current.error).toBeTruthy();
		// The owner answers again (the next read past the backoff): checkout absent.
		mocks.getGitStatus.mockRejectedValueOnce(absent);
		await git.retryLoad();
		expect(git.current.checkoutState?.code).toBe('checkout_absent');

		git.restoreCacheImmediate('p2', null, 'project', 'local-session');
		await git.loadRepository('p2', false, 'local-session');

		// Back while the owner's next answer is still pending: no writable snapshot.
		let answer!: (value: unknown) => void;
		mocks.getGitStatus.mockReturnValueOnce(new Promise((resolve) => { answer = resolve; }));
		git.restoreCacheImmediate('p1', null, 'project', 'remote-session');
		const reload = git.loadRepository('p1', false, 'remote-session');
		await Promise.resolve();
		expect(git.current.hydrated && git.current.status?.is_git_repo && !git.current.error && !git.current.checkoutState).toBeFalsy();
		expect(git.current.hydrated).toBe(false);

		answer(status());
		await reload;
		expect(git.current).toMatchObject({ hydrated: true, error: null, checkoutState: null });
	});

	it('keeps the last-known PR across checkout_absent when the next PR lookup fails', async () => {
		const message = "This chat's checkout lives on worker-b. It isn't set up there right now.";
		const absent = { status: 409, detail: message, body: { detail: { error_code: 'checkout_absent', worker_name: 'worker-b', error: message } } };
		git.setRemoteSession('remote-session', true);
		await git.loadRepository('p1', false, 'remote-session');
		expect(git.current.prState?.open_pr?.number).toBe(7);

		mocks.getGitStatus.mockRejectedValueOnce(absent);
		await git.refreshStatus();
		expect(git.current).toMatchObject({ hydrated: false, checkoutState: { code: 'checkout_absent' } });
		// A second absent answer (the backoff's next look) must not lose it either.
		mocks.getGitStatus.mockRejectedValueOnce(absent);
		await git.retryLoad();
		expect(git.current.hydrated).toBe(false);

		// Recreated on the same branch, but the forge lookup fails: the header
		// can name the last-known PR (stale) instead of offering Create PR. It is
		// display-only: `prState`, which PR writes read, carries no open PR.
		mocks.getPrState.mockResolvedValueOnce(prState(null, { lookup_failed: true }));
		await git.retryLoad();
		expect(git.current).toMatchObject({ hydrated: true, checkoutState: null, prStateStale: true });
		expect(git.current.prState?.open_pr ?? null).toBeNull();
		expect(get(gitSnapshot)).toMatchObject({ openPr: null, lastKnownPr: { number: 7 } });

		// A lookup that answers replaces it, even with "no PR".
		mocks.getPrState.mockResolvedValueOnce(prState(null));
		await git.refreshPrState(true);
		expect(get(gitSnapshot)).toMatchObject({ openPr: null, lastKnownPr: null, prStateStale: false });
	});

	it('lastKnownPrFor reads only the captured checkout and its branch', async () => {
		const message = "This chat's checkout lives on worker-b. It isn't set up there right now.";
		const absent = { status: 409, detail: message, body: { detail: { error_code: 'checkout_absent', worker_name: 'worker-b', error: message } } };
		git.setRemoteSession('remote-session', true);
		await git.loadRepository('p1', false, 'remote-session');
		const target = git.captureTarget();
		expect(git.lastKnownPrFor(target)).toBeNull(); // a confirmed open PR is not "last known"
		mocks.getGitStatus.mockRejectedValueOnce(absent);
		await git.refreshStatus();
		mocks.getPrState.mockResolvedValueOnce(prState(null, { lookup_failed: true }));
		await git.retryLoad();

		expect(git.lastKnownPrFor(target)).toMatchObject({ number: 7 });
		expect(git.lastKnownPrFor({ ...target, head: 'feat/other-branch' })).toBeNull();
		// Another chat's check never sees this chat's PR, even while it is open.
		expect(git.lastKnownPrFor({ projectId: 'p1', sessionId: 'other-session', head: target.head })).toBeNull();
	});

	it('remembers which forge the PR came from when the lookup fails in transport', async () => {
		const message = "This chat's checkout lives on worker-b. It isn't set up there right now.";
		const absent = { status: 409, detail: message, body: { detail: { error_code: 'checkout_absent', worker_name: 'worker-b', error: message } } };
		git.setRemoteSession('remote-session', true);
		mocks.getPrState.mockResolvedValueOnce(prState(7, { provider: 'gitlab' }));
		await git.loadRepository('p1', false, 'remote-session');
		mocks.getGitStatus.mockRejectedValueOnce(absent);
		await git.refreshStatus();

		// /pr-state fails outright: no prState, so no provider of its own.
		mocks.getPrState.mockRejectedValueOnce(new Error('network down'));
		await git.retryLoad();
		expect(git.current).toMatchObject({ hydrated: true, prState: null, prStateStale: true });
		expect(get(gitSnapshot).lastKnownPr).toMatchObject({ number: 7, provider: 'gitlab' });
	});

	it('drops the remembered PR when the recreated checkout is on another branch', async () => {
		const message = "This chat's checkout lives on worker-b. It isn't set up there right now.";
		const absent = { status: 409, detail: message, body: { detail: { error_code: 'checkout_absent', worker_name: 'worker-b', error: message } } };
		git.setRemoteSession('remote-session', true);
		await git.loadRepository('p1', false, 'remote-session');
		mocks.getGitStatus.mockRejectedValueOnce(absent);
		await git.refreshStatus();

		mocks.getGitStatus.mockResolvedValueOnce(status({ current_branch: 'feat/y' }));
		mocks.getPrState.mockResolvedValueOnce(prState(null, { lookup_failed: true, current_branch: 'feat/y' }));
		await git.retryLoad();
		expect(git.current.hydrated).toBe(true);
		expect(git.current.prState?.open_pr ?? null).toBeNull();
		expect(get(gitSnapshot).lastKnownPr).toBeNull();
	});
});

describe('git store — checkout-keyed cache (G4)', () => {
	it('keeps a remote checkout separate from the same local project and branch', async () => {
		await git.loadRepository('p1', false, 'local-session');
		const localKey = git.current.contextKey;
		git.setRemoteSession('remote-session', true);
		git.restoreCacheImmediate('p1', null, 'project', 'remote-session', 'feat/x');
		expect(git.current.contextKey).not.toBe(localKey);
		expect(git.current.hydrated).toBe(false);

		mocks.getPrState.mockResolvedValue(prState(99));
		mocks.getWorktrees.mockClear();
		await git.loadRepository('p1', false, 'remote-session');
		expect(git.current.prState?.open_pr?.number).toBe(99);
		expect(mocks.getGitStatus).toHaveBeenLastCalledWith('p1', undefined, undefined, 'remote-session');
		expect(mocks.getWorktrees).not.toHaveBeenCalled();

		git.restoreCacheImmediate('p1', null, 'project', 'local-session', 'feat/x');
		expect(git.current.contextKey).toBe(localKey);
		expect(git.current.prState?.open_pr?.number).toBe(7);
	});

	it('two sessions on the same checkout share state — a switch is never empty', async () => {
		await git.loadRepository('p1', false, 'ses-1');
		expect(git.current.status?.current_branch).toBe('feat/x');
		expect(git.current.hydrated).toBe(true);

		// Switch to a DIFFERENT session on the same branch (⇒ same checkout dir).
		// With the branch hint the identity resolves in the same frame.
		git.restoreCacheImmediate('p1', null, 'project', 'ses-2', 'feat/x');

		expect(git.current.sessionId).toBe('ses-2');
		// Real data for this checkout — not an empty flash.
		expect(git.current.status?.current_branch).toBe('feat/x');
		expect(git.current.branches.length).toBe(1);
		expect(git.current.prState?.open_pr?.number).toBe(7);
		expect(git.current.hydrated).toBe(true);
		expect(git.current.stale).toBe(true); // revalidating
	});

	it('learns the checkout identity from the status response (no hint needed)', async () => {
		await git.loadRepository('p1', false, 'ses-1');
		// ses-2 loads and lands on the same identity...
		await git.loadRepository('p1', false, 'ses-2');
		// ...so a later switch back to ses-1 is an instant, hydrated cache hit.
		git.restoreCacheImmediate('p1', null, 'project', 'ses-1');
		expect(git.current.hydrated).toBe(true);
		expect(git.current.status?.current_branch).toBe('feat/x');
	});

	it('an unknown context keeps the last-known values as a stale placeholder', async () => {
		await git.loadRepository('p1', false, 'ses-1');

		// A session we have never loaded, on an unknown branch.
		git.restoreCacheImmediate('p1', null, 'project', 'ses-new');

		// NEVER reset to empty: the previous real values stay on screen…
		expect(git.current.status?.current_branch).toBe('feat/x');
		expect(git.current.branches.length).toBe(1);
		// …but they are flagged as not describing this context yet.
		expect(git.current.hydrated).toBe(false);
		expect(git.current.stale).toBe(true);
	});
});

describe('git store — request versioning (G4)', () => {
	it('keeps a saved commit/push flow on its captured owner after switching sessions', async () => {
		git.setRemoteSession('remote-commit', true);
		await git.loadRepository('p1', false, 'remote-commit');
		const target = git.captureTarget();
		await git.loadRepository('p2', false, 'local-other');
		const currentKey = git.current.contextKey;
		mocks.commitChanges.mockResolvedValue({ success: true, status: status({ current_branch: 'remote-branch' }) });
		mocks.pushCommits.mockResolvedValue({ success: true, status: status({ current_branch: 'remote-branch' }) });

		await git.commitChanges('Saved message', false, target);
		await git.pushCommits(undefined, true, false, target);
		expect(mocks.commitChanges).toHaveBeenCalledWith('p1', { message: 'Saved message', include_unstaged: false }, undefined, 'remote-commit');
		expect(mocks.pushCommits).toHaveBeenCalledWith('p1', { branch: undefined, set_upstream: true, force: false }, undefined, 'remote-commit');
		expect(git.current.contextKey).toBe(currentKey);
		expect(git.current.status?.current_branch).toBe('feat/x');
	});
});

describe('git store — equality suppression (G7)', () => {
	it('detects a same-size file-list change via the fingerprint', async () => {
		await git.loadRepository('p1', false, 'ses-1');
		expect(git.current.status?.modified).toBe(2);

		// Same COUNTS, different files — counts alone would miss this.
		mocks.getGitStatus.mockResolvedValue(status({ modified: ['a.ts', 'zz.ts'] }));
		let notifications = 0;
		const unsubscribe = git.subscribe(() => { notifications += 1; });
		notifications = 0;
		await git.refreshStatus();
		expect(notifications).toBe(1);
		unsubscribe();
	});
});

describe('git store — inline mutation payloads (G6)', () => {
	it('applies the commit response instead of refetching status + diff', async () => {
		await git.loadRepository('p1', false, 'ses-1');
		mocks.getGitStatus.mockClear();
		mocks.getDiffStats.mockClear();
		mocks.getBranches.mockClear();

		mocks.commitChanges.mockResolvedValue({
			success: true,
			message: 'Created commit abc',
			commit_sha: 'abc',
			// The backend's inline status: no repository record on it.
			status: transformGitStatus({
				is_git_repo: true,
				current_branch: 'feat/x',
				ahead: 2,
				differs_from_base: true
			}),
			diff_stats: { additions: 0, deletions: 0, files_changed: 0 }
		});

		await git.commitChanges('msg');

		// No redundant round trips…
		expect(mocks.getGitStatus).not.toHaveBeenCalled();
		expect(mocks.getDiffStats).not.toHaveBeenCalled();
		// …except the ONE field the inline payload can't cover: upstream
		// ahead/behind, which drives the Push badge.
		expect(mocks.getBranches).toHaveBeenCalledTimes(1);

		// State reflects the commit immediately — no stale-display window.
		expect(git.current.status?.ahead).toBe(2);
		expect(git.current.status?.has_changes).toBe(false);
		expect(git.current.diffStats).toEqual({ additions: 0, deletions: 0, files_changed: 0 });
		// Repository-record fields survive an inline payload that lacks them.
		expect(git.current.status?.default_branch).toBe('main');
		expect(git.current.status?.repository_id).toBe('repo-1');
	});

	it('applies the stage response and reconciles only the changed-files list', async () => {
		await git.loadRepository('p1', false, 'ses-1');
		mocks.getGitStatus.mockClear();
		mocks.getDiffStats.mockClear();
		mocks.getChangedFiles.mockClear();

		mocks.stageFiles.mockResolvedValue({
			success: true,
			message: 'Staged 1 file(s)',
			status: transformGitStatus({
				is_git_repo: true,
				current_branch: 'feat/x',
				staged: [{ file: 'a.ts', status: 'M' }]
			}),
			diff_stats: { additions: 1, deletions: 0, files_changed: 1 }
		});

		await git.stageFiles(['a.ts']);

		expect(mocks.getGitStatus).not.toHaveBeenCalled();
		expect(mocks.getDiffStats).not.toHaveBeenCalled();
		expect(mocks.getChangedFiles).toHaveBeenCalledTimes(1);
		expect(git.current.status?.staged).toBe(1);
		expect(git.current.diffStats).toEqual({ additions: 1, deletions: 0, files_changed: 1 });
	});

	it('empties the file list with a commit that leaves nothing, and reads it again after one that leaves some', async () => {
		await git.loadRepository('p1', false, 'ses-1');
		const list = (file: string) => ({ files: [{ file, category: 'modified', status: 'M', additions: 1, deletions: 0, is_binary: false }] });
		mocks.getChangedFiles.mockResolvedValue(list('a.ts'));
		await git.refreshChangedFiles();
		expect(git.current.changedFiles?.map((f) => f.file)).toEqual(['a.ts']);

		const clean = transformGitStatus({ is_git_repo: true, current_branch: 'feat/x', ahead: 1 });
		mocks.commitChanges.mockResolvedValue({ success: true, message: 'ok', commit_sha: 'abc', status: clean, diff_stats: { additions: 0, deletions: 0, files_changed: 0 } });
		await git.commitChanges('all of it');
		expect(git.current.changedFiles).toEqual([]);

		// Part of the work: the next poll reports the very status the commit did.
		const rest = transformGitStatus({ is_git_repo: true, current_branch: 'feat/x', ahead: 2, modified: ['b.ts'] });
		mocks.commitChanges.mockResolvedValue({ success: true, message: 'ok', commit_sha: 'def', status: rest, diff_stats: { additions: 1, deletions: 0, files_changed: 1 } });
		await git.commitChanges('part of it');
		mocks.getGitStatus.mockResolvedValue(rest);
		mocks.getChangedFiles.mockResolvedValue(list('b.ts'));
		await git.refreshStatus();
		await vi.waitFor(() => expect(git.current.changedFiles?.map((f) => f.file)).toEqual(['b.ts']));
	});

	it('reads the file list again when only the changed lines differ', async () => {
		await git.loadRepository('p1', false, 'ses-1');
		mocks.getChangedFiles.mockClear();
		mocks.getDiffStats.mockResolvedValue({ additions: 41, deletions: 7, files_changed: 1 });
		await git.refreshDiffStats();
		expect(mocks.getChangedFiles).toHaveBeenCalledTimes(1);
		await git.refreshDiffStats(); // the same counts: nothing to read
		expect(mocks.getChangedFiles).toHaveBeenCalledTimes(1);
	});

	it('a poll response that raced the commit cannot resurrect the pre-commit tree', async () => {
		await git.loadRepository('p1', false, 'ses-1');

		// A status poll is already in flight when the commit lands.
		const gate = deferred<GitStatus>();
		mocks.getGitStatus.mockImplementationOnce(() => gate.promise);
		const racingPoll = git.refreshStatus();

		mocks.commitChanges.mockResolvedValue({
			success: true,
			message: 'ok',
			commit_sha: 'abc',
			status: transformGitStatus({ is_git_repo: true, current_branch: 'feat/x', ahead: 2 }),
			diff_stats: { additions: 0, deletions: 0, files_changed: 0 }
		});
		await git.commitChanges('msg');
		expect(git.current.status?.has_changes).toBe(false);

		// The pre-commit poll answer arrives late; it must not win.
		gate.resolve(status());
		await racingPoll;
		expect(git.current.status?.has_changes).toBe(false);
		expect(git.current.status?.ahead).toBe(2);
	});
});

describe('git store — a discard that kept something', () => {
	it('applies what changed, then rejects with the reason', async () => {
		await git.loadRepository('p1', false, 'ses-1');
		mocks.getChangedFiles.mockClear();
		const reason = 'experiment is a separate Git checkout, so its files were not touched.';
		mocks.discardChanges.mockResolvedValue({ success: false, message: reason, status: status({ modified: [], untracked: ['experiment/'] }), diff_stats: null });

		await expect(git.discardChanges(['c.ts', 'experiment/'], { 'c.ts': 'untracked', 'experiment/': 'untracked' })).rejects.toThrow(reason);
		expect(git.current.status).toMatchObject({ modified: 0, untracked: 1 }); // counts
		expect(mocks.getChangedFiles).toHaveBeenCalledTimes(1);
		expect(git.current.error).toBeNull();
	});
});

describe('git store — GitHub availability hysteresis (G10c)', () => {
	it('a single failed auth check does not flip GitHub availability', async () => {
		await git.loadRepository('p1', false, 'ses-1');
		git.setGithubAuth(false);
		expect(git.current.githubAvailable).toBe(true);
		// …and local repository state is untouched.
		expect(git.current.status?.is_git_repo).toBe(true);
		expect(git.current.branches.length).toBe(1);
	});

	it('recovers immediately when the next check succeeds', () => {
		git.setGithubAuth(false);
		git.setGithubAuth(true);
		expect(git.current.githubAvailable).toBe(true);
	});
});
