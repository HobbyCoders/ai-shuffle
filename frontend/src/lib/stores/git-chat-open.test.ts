/**
 * Chat-open request budget — the CI ratchet for the Git fan-out.
 *
 * Opening an existing chat used to fire seven Git requests alongside the
 * transcript load (status, branches, commit graph, worktree list, diff stats,
 * changed files, PR state), then a remote fetch. Only the header's inputs may
 * go out before the transcript is on screen; the PR lookup and the remote
 * fetch wait for it, and the graph and worktree list are not loaded for an
 * existing chat at all. The API module is mocked; the store runs for real.
 */

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { writable } from 'svelte/store';

const mocks = vi.hoisted(() => ({
	getGitStatus: vi.fn(),
	getPrState: vi.fn(),
	getBranches: vi.fn(),
	getCommitGraph: vi.fn(),
	getWorktrees: vi.fn(),
	getDiffStats: vi.fn(),
	getChangedFiles: vi.fn(),
	fetchRemote: vi.fn()
}));

vi.mock('$lib/api/git', async (importOriginal) => {
	const actual = await importOriginal<typeof import('$lib/api/git')>();
	return { ...actual, ...mocks };
});

vi.mock('./github.svelte', () => ({
	github: new Proxy({}, { get: () => vi.fn().mockResolvedValue(undefined) })
}));

import { transformGitStatus, type PrState } from '$lib/api/git';
import { git, whenTranscriptSettled } from './git.svelte';

function prState(number = 7): PrState {
	return {
		current_branch: 'feat/x',
		has_github: true,
		open_pr: { number, title: 'PR', url: `https://x/pull/${number}`, draft: false, state: 'OPEN', mergeable: null },
		lookup_failed: false,
		served_stale: false
	};
}

function deferred<T = void>() {
	let resolve!: (value: T) => void;
	const promise = new Promise<T>((res) => (resolve = res));
	return { promise, resolve };
}

/** Let every already-settled promise in the load chain run. */
async function settle() {
	for (let i = 0; i < 20; i++) await Promise.resolve();
}

beforeEach(() => {
	for (const m of Object.values(mocks)) m.mockReset();
	git.clear();
	vi.spyOn(console, 'warn').mockImplementation(() => {});
	mocks.getGitStatus.mockResolvedValue(
		transformGitStatus({ is_git_repo: true, current_branch: 'feat/x', default_branch: 'main', modified: [], untracked: [], mutations_blocked: false })
	);
	mocks.getBranches.mockResolvedValue([{ name: 'feat/x', current: true, remote: false }]);
	mocks.getCommitGraph.mockResolvedValue({ commits: [] });
	mocks.getWorktrees.mockResolvedValue([]);
	mocks.getDiffStats.mockResolvedValue({ additions: 0, deletions: 0, files_changed: 0 });
	mocks.getChangedFiles.mockResolvedValue({ files: [] });
	mocks.getPrState.mockResolvedValue(prState());
	mocks.fetchRemote.mockResolvedValue(undefined);
});

afterEach(() => {
	vi.unstubAllEnvs();
	vi.useRealTimers();
	vi.restoreAllMocks();
});

describe('opening an existing chat', () => {
	it.each([true, undefined])('does not auto-fetch when owner checkout activity is blocked/unknown (%s)', async (blocked) => {
		mocks.getGitStatus.mockResolvedValue(transformGitStatus({
			is_git_repo: true, current_branch: 'feat/x', mutations_blocked: blocked
		}));
		await git.loadRepository('p', false, 's1');
		await settle();
		expect(mocks.fetchRemote).not.toHaveBeenCalled();
		// Retry/reopen must not keep issuing a mutation the backend will refuse.
		await git.loadRepository('p', true, 's1');
		await settle();
		expect(mocks.fetchRemote).not.toHaveBeenCalled();
	});

	it('does not auto-fetch while a turn may be using the checkout (#803)', async () => {
		// A new chat's first load runs as its first reply starts: its status can
		// still say idle, but the owner refuses the fetch (409) once the turn runs.
		let busy = true;
		await git.loadRepository('p', false, 's1', { fetchBlocked: () => busy });
		await settle();
		expect(mocks.fetchRemote).not.toHaveBeenCalled();
		busy = false;
		await git.loadRepository('p', true, 's1', { fetchBlocked: () => busy });
		await settle();
		expect(mocks.fetchRemote).toHaveBeenCalledTimes(1);
	});

	it('runs the skipped fetch once the turn ends (owner-status refresh)', async () => {
		let busy = true;
		await git.loadRepository('p', false, 's1', { fetchBlocked: () => busy });
		await settle();
		expect(mocks.fetchRemote).not.toHaveBeenCalled();
		busy = false;
		git.forceRefresh();
		await settle();
		expect(mocks.fetchRemote).toHaveBeenCalledTimes(1);
		// Only once: a later stream end does not fetch again.
		git.forceRefresh();
		await settle();
		expect(mocks.fetchRemote).toHaveBeenCalledTimes(1);
	});

	it('keeps the live busy gate even when an unchanged owner status says idle', async () => {
		let busy = true;
		await git.loadRepository('p', false, 's1', { fetchBlocked: () => busy });
		await settle();
		git.forceRefresh();
		await settle();
		expect(mocks.fetchRemote).not.toHaveBeenCalled();

		busy = false;
		// Owner status is unchanged: no-op write suppression must not skip retry.
		await git.refreshStatus();
		await settle();
		expect(mocks.fetchRemote).toHaveBeenCalledTimes(1);
	});

	it('drops the PR lookup of a chat the user already left', async () => {
		const transcript = deferred();
		const first = git.loadRepository('p', false, 's1', { afterCriticalPath: transcript.promise });
		await settle();
		await git.loadRepository('p', false, 's2');
		expect(mocks.getPrState).toHaveBeenCalledTimes(1);

		transcript.resolve();
		await first;
		expect(mocks.getPrState).toHaveBeenCalledTimes(1);
		expect(git.current.sessionId).toBe('s2');
	});

	it('still lists worktrees for the new-chat branch picker', async () => {
		await git.loadRepository('p');
		expect(mocks.getWorktrees).toHaveBeenCalledTimes(1);
		expect(mocks.getCommitGraph).not.toHaveBeenCalled();
	});
});

describe('whenTranscriptSettled', () => {
	function source(sessionId: string | null, isLoadingSession: boolean) {
		return writable({ sessionId, isLoadingSession });
	}

	it('resolves when the transcript finishes loading', async () => {
		const store = source('s1', true);
		let done = false;
		void whenTranscriptSettled(store, 's1', 60_000).then(() => (done = true));
		await settle();
		expect(done).toBe(false);
		store.set({ sessionId: 's1', isLoadingSession: false });
		await settle();
		expect(done).toBe(true);
	});

	it('resolves when the user moves to another chat', async () => {
		const store = source('s1', true);
		let done = false;
		void whenTranscriptSettled(store, 's1', 60_000).then(() => (done = true));
		store.set({ sessionId: 's2', isLoadingSession: true });
		await settle();
		expect(done).toBe(true);
	});
});
