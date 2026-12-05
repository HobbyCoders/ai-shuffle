/**
 * Git store — refresh coalescing, context switches, error handling, branch
 * checkout and the slow background refresh.
 *
 * Complements git.svelte.test.ts (cache identity, versioning, inline payloads)
 * and git-prstate.test.ts (PR verdicts). The API module is mocked, as in those
 * files; the store's own state machine runs for real.
 */

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';

const mocks = vi.hoisted(() => ({
	getGitStatus: vi.fn(),
	getPrState: vi.fn(),
	getBranches: vi.fn(),
	getCommitGraph: vi.fn(),
	getWorktrees: vi.fn(),
	getDiffStats: vi.fn(),
	getChangedFiles: vi.fn(),
	fetchRemote: vi.fn(),
	checkout: vi.fn(),
	deleteWorktree: vi.fn(),
	forgetWorktree: vi.fn()
}));

// Records every property the git store reads off the GitHub store, so the
// background-refresh test can prove which GitHub calls a tick makes.
const githubAccess = vi.hoisted(() => ({ props: [] as string[], ensureRepoInfo: vi.fn() }));

vi.mock('$lib/api/git', async (importOriginal) => {
	const actual = await importOriginal<typeof import('$lib/api/git')>();
	return { ...actual, ...mocks };
});

vi.mock('./github.svelte', () => ({
	github: new Proxy(
		{},
		{
			get(_t, prop: string) {
				githubAccess.props.push(prop);
				if (prop === 'ensureRepoInfo') return githubAccess.ensureRepoInfo;
				return vi.fn().mockResolvedValue(undefined);
			}
		}
	)
}));

import { transformGitStatus, type GitStatus, type PrState } from '$lib/api/git';
import { git, CHECKOUT_RETRY_DELAYS_MS, CHECKOUT_RETRY_WINDOW_MS } from './git.svelte';

function status(overrides: Record<string, unknown> = {}): GitStatus {
	return transformGitStatus({
		is_git_repo: true,
		current_branch: 'feat/x',
		default_branch: 'main',
		repository_id: 'repo-1',
		modified: ['a.ts'],
		untracked: [],
		ahead: 0,
		differs_from_base: true,
		...overrides
	});
}

function prState(number: number | null = 7): PrState {
	return {
		current_branch: 'feat/x',
		has_github: true,
		open_pr:
			number === null
				? null
				: { number, title: 'PR', url: `https://x/pull/${number}`, draft: false, state: 'OPEN', mergeable: null },
		lookup_failed: false,
		served_stale: false
	};
}

function deferred<T>() {
	let resolve!: (v: T) => void;
	let reject!: (e: unknown) => void;
	const promise = new Promise<T>((res, rej) => {
		resolve = res;
		reject = rej;
	});
	return { promise, resolve, reject };
}

beforeEach(() => {
	for (const m of Object.values(mocks)) m.mockReset();
	githubAccess.props.length = 0;
	githubAccess.ensureRepoInfo.mockReset().mockResolvedValue(true);
	git.clear();
	vi.spyOn(console, 'warn').mockImplementation(() => {});
	vi.spyOn(console, 'error').mockImplementation(() => {});
	vi.spyOn(console, 'debug').mockImplementation(() => {});

	mocks.getGitStatus.mockResolvedValue(status());
	mocks.getBranches.mockResolvedValue([{ name: 'feat/x', current: true, remote: false }]);
	mocks.getCommitGraph.mockResolvedValue({ commits: [] });
	mocks.getWorktrees.mockResolvedValue([]);
	mocks.getDiffStats.mockResolvedValue({ additions: 1, deletions: 0, files_changed: 1 });
	mocks.getChangedFiles.mockResolvedValue({ files: [] });
	mocks.getPrState.mockResolvedValue(prState());
	mocks.fetchRemote.mockRejectedValue(new Error('no remote'));
});

afterEach(() => {
	git.stopBackgroundRefresh();
	vi.useRealTimers();
	vi.restoreAllMocks();
});

describe('git store — status refresh', () => {
	it('hydrates an enclosing-repository notice without requesting parent-wide data, and recovers after nested init', async () => {
		mocks.getGitStatus.mockResolvedValue(transformGitStatus({ is_git_repo: true,
			enclosing_repository_root: '/monorepo', mutations_blocked: true }));
		await git.loadRepository('enclosed', false, 'nested-session');
		expect(git.current.hydrated).toBe(true);
		expect(git.current.error).toBeNull();
		expect(git.current.status?.enclosing_repository_root).toBe('/monorepo');
		expect(mocks.getBranches).not.toHaveBeenCalled();
		expect(mocks.getChangedFiles).not.toHaveBeenCalled();
		mocks.getGitStatus.mockResolvedValue(status());
		await git.refreshStatus();
		expect(git.current.status?.enclosing_repository_root).toBeNull();
		expect(mocks.getBranches).toHaveBeenCalled();
	});
	it('coalesces overlapping polls into one request', async () => {
		await git.loadRepository('p', false, 's1');
		const calls = mocks.getGitStatus.mock.calls.length;

		const pending = deferred<GitStatus>();
		mocks.getGitStatus.mockReturnValueOnce(pending.promise);
		const first = git.refreshStatus();
		const second = git.refreshStatus();
		const third = git.refreshStatus();

		expect(mocks.getGitStatus.mock.calls.length).toBe(calls + 1);
		pending.resolve(status({ modified: ['a.ts', 'new.ts'] }));
		await Promise.all([first, second, third]);

		expect(git.current.status?.files_fingerprint).toBe('|a.ts,new.ts||');
		// The guard is released, so the next poll goes out again.
		await git.refreshStatus();
		expect(mocks.getGitStatus.mock.calls.length).toBe(calls + 2);
	});

	it('drops a poll response that lands after switching to another session', async () => {
		// Session s2 sits on branch "other"; s1 on "feat/x". Both are cached.
		mocks.getGitStatus.mockResolvedValue(status({ current_branch: 'other', modified: ['b-only.ts'] }));
		mocks.getBranches.mockResolvedValue([{ name: 'other', current: true, remote: false }]);
		await git.loadRepository('p', false, 's2');
		mocks.getGitStatus.mockResolvedValue(status());
		mocks.getBranches.mockResolvedValue([{ name: 'feat/x', current: true, remote: false }]);
		await git.loadRepository('p', false, 's1');

		const slow = deferred<GitStatus>();
		mocks.getGitStatus.mockReturnValueOnce(slow.promise);
		const poll = git.refreshStatus();

		git.restoreCacheImmediate('p', null, 'project', 's2');
		expect(git.current.status?.current_branch).toBe('other');

		slow.resolve(status({ modified: ['a.ts', 'late.ts'] }));
		await poll;

		expect(git.current.sessionId).toBe('s2');
		expect(git.current.status?.current_branch).toBe('other');
		expect(git.current.status?.files_fingerprint).toBe('|b-only.ts||');
	});

	it('keeps the last good status on errors and backs off after a 5xx', async () => {
		vi.useFakeTimers();
		await git.loadRepository('p', false, 's1');
		const good = git.current.status;

		mocks.getGitStatus.mockRejectedValueOnce({ status: 400, detail: 'bad ref' });
		await git.refreshStatus();
		expect(git.current.error).toBe('bad ref');
		expect(git.current.status).toBe(good);

		mocks.getGitStatus.mockRejectedValueOnce({ status: 503, detail: 'down' });
		await git.refreshStatus();
		expect(git.current.status).toBe(good);
		expect(git.serverBackoff).toBe(true);

		const before = mocks.getGitStatus.mock.calls.length;
		await git.refreshStatus();
		expect(mocks.getGitStatus.mock.calls.length).toBe(before); // skipped while backing off

		vi.advanceTimersByTime(2_100);
		mocks.getGitStatus.mockResolvedValueOnce(status({ modified: ['a.ts', 'recovered.ts'] }));
		await git.refreshStatus();
		expect(git.serverBackoff).toBe(false);
		expect(git.current.status?.files_fingerprint).toBe('|a.ts,recovered.ts||');
	});
});

describe('git store — branch checkout', () => {
	it('refreshes past an in-flight poll and ignores the poll when it lands late', async () => {
		await git.loadRepository('p', false, 's1');

		const stalePoll = deferred<GitStatus>();
		mocks.getGitStatus.mockReturnValueOnce(stalePoll.promise);
		const poll = git.refreshStatus();

		mocks.checkout.mockResolvedValue({ success: true, message: "Switched to 'feat/y'" });
		mocks.getGitStatus.mockResolvedValue(status({ current_branch: 'feat/y', modified: [] }));
		mocks.getBranches.mockResolvedValue([
			{ name: 'feat/x', current: false, remote: false },
			{ name: 'feat/y', current: true, remote: false }
		]);
		mocks.getPrState.mockResolvedValue({ ...prState(null), current_branch: 'feat/y' });
		const prCallsBefore = mocks.getPrState.mock.calls.length;

		const result = await git.checkout('feat/y');
		expect(result.success).toBe(true);
		expect(mocks.checkout).toHaveBeenCalledWith('p', 'feat/y', undefined, false, 's1');
		expect(git.current.status?.current_branch).toBe('feat/y');
		expect(git.current.branches.find((b) => b.current)?.name).toBe('feat/y');
		expect(git.current.loading).toBe(false);
		// The old branch's PR verdict is re-asked, not carried over.
		await vi.waitFor(() => expect(mocks.getPrState.mock.calls.length).toBe(prCallsBefore + 1));
		await vi.waitFor(() => expect(git.current.prState?.open_pr).toBeNull());

		stalePoll.resolve(status({ current_branch: 'feat/x' }));
		await poll;
		expect(git.current.status?.current_branch).toBe('feat/y');
	});

	it('surfaces a 409 (dirty tree) without touching the checked-out state', async () => {
		await git.loadRepository('p', false, 's1');
		const before = git.current.status;
		const branchCalls = mocks.getBranches.mock.calls.length;

		const conflict = { status: 409, detail: 'Your local changes would be overwritten by checkout' };
		mocks.checkout.mockRejectedValue(conflict);

		// The raw ApiError propagates so the caller can offer "Stash & switch".
		await expect(git.checkout('feat/y')).rejects.toBe(conflict);
		expect(git.current.error).toBe(conflict.detail);
		expect(git.current.loading).toBe(false);
		expect(git.current.status).toBe(before);
		expect(mocks.getBranches.mock.calls.length).toBe(branchCalls);

		mocks.checkout.mockResolvedValue({ success: true, message: 'stashed and switched' });
		await git.checkout('feat/y', true);
		expect(mocks.checkout).toHaveBeenLastCalledWith('p', 'feat/y', undefined, true, 's1');
		expect(git.current.error).toBeNull();
	});
});

describe('git store — worktree selection', () => {
	it('forgets canonical and legacy stale rows through the metadata-only API', async () => {
		await git.loadRepository('p', false, 's1');
		mocks.forgetWorktree.mockResolvedValue(undefined);
		mocks.getWorktrees.mockResolvedValue([]);
		await git.forgetWorktree('ck-stale');
		expect(mocks.forgetWorktree).toHaveBeenCalledWith('p', 'ck-stale');
		expect(mocks.deleteWorktree).not.toHaveBeenCalled();
		expect(git.current.worktrees).toEqual([]);
	});

	it('scopes every load call to the selected worktree and refuses to delete a session checkout', async () => {
		mocks.getWorktrees.mockResolvedValue([
			{ id: 'wt-1', branch_name: 'feat/x', resource_kind: 'worktree' },
			{ id: 'chk-1', branch_name: 'feat/z', resource_kind: 'checkout' }
		]);
		await git.loadForWorktree('p', 'wt-1', false, 's1');

		expect(git.current.mode).toBe('worktree');
		expect(git.current.worktreeId).toBe('wt-1');
		expect(mocks.getGitStatus).toHaveBeenCalledWith('p', 'wt-1', undefined, 's1');
		expect(mocks.getBranches).toHaveBeenCalledWith('p', true, 'wt-1', undefined, 's1');
		expect(mocks.getDiffStats).toHaveBeenCalledWith('p', true, 'wt-1', undefined, 's1');
		expect(mocks.getChangedFiles).toHaveBeenCalledWith('p', 'wt-1', 's1');

		await expect(git.deleteWorktree('chk-1')).rejects.toThrow(/session lifecycle/);
		expect(mocks.deleteWorktree).not.toHaveBeenCalled();

		mocks.deleteWorktree.mockResolvedValue(undefined);
		mocks.getWorktrees.mockResolvedValue([{ id: 'chk-1', branch_name: 'feat/z', resource_kind: 'checkout' }]);
		await git.deleteWorktree('wt-1', false);
		expect(mocks.deleteWorktree).toHaveBeenCalledWith('p', 'wt-1', false);
		expect(git.current.worktrees.map((w) => w.id)).toEqual(['chk-1']);
	});
});

describe('git store — slow background refresh', () => {
	it('asks only for PR state and repo info, never GitHub checks, and stops cleanly', async () => {
		vi.useFakeTimers();
		await git.loadRepository('p', false, 's1');
		const statusCalls = mocks.getGitStatus.mock.calls.length;
		const prCalls = mocks.getPrState.mock.calls.length;
		githubAccess.props.length = 0;

		git.startBackgroundRefresh();
		await vi.advanceTimersByTimeAsync(56_000); // one tick (45 s ± 10 s jitter)

		expect(mocks.getPrState.mock.calls.length).toBe(prCalls + 1);
		expect(githubAccess.ensureRepoInfo).toHaveBeenCalledWith('p');
		expect(new Set(githubAccess.props)).toEqual(new Set(['ensureRepoInfo']));
		// Local status is the fast poller's job, not this refresh's.
		expect(mocks.getGitStatus.mock.calls.length).toBe(statusCalls);

		git.stopBackgroundRefresh();
		await vi.advanceTimersByTimeAsync(10 * 60_000);
		expect(mocks.getPrState.mock.calls.length).toBe(prCalls + 1);
	});
});

describe('git store — a new worktree chat whose checkout is still being created (#1342)', () => {
	const preparing = {
		status: 409,
		detail: "This session's checkout is still being set up on this device.",
		body: { detail: { error_code: 'checkout_preparing', error: "This session's checkout is still being set up on this device." } },
	};
	const plain409 = {
		status: 409,
		detail: "This session's checkout is not available on this device.",
		body: { detail: "This session's checkout is not available on this device." },
	};
	/** What the header control shows: GitHeaderActions renders "Git unavailable · Retry"
	 *  for `error`, nothing while unhydrated with no status, else the status. */
	const shown = () => git.current.error ? 'Git unavailable'
		: !git.current.hydrated && !git.current.status ? 'neutral'
		: git.current.status?.current_branch ?? 'neutral';

	it('feeds the issue\'s sequence: worker 200, session 409 while preparing, then 200', async () => {
		vi.useFakeTimers();
		// The draft on the chosen worker reads that worker's main checkout.
		git.setWorkerTarget({ workerId: 'w2', branch: null });
		mocks.getGitStatus.mockResolvedValueOnce(status({ current_branch: 'main', differs_from_base: false, modified: [] }));
		await git.loadRepository('p');
		expect(shown()).toBe('main');

		// POST /sessions/with-worktree returned; the checkout does not exist yet.
		git.setWorkerTarget(null);
		mocks.getGitStatus.mockRejectedValueOnce(preparing);
		await git.loadRepository('p', false, 's-new');
		expect(shown()).toBe('neutral');
		expect(git.current.error).toBeNull();

		// Still preparing on the next look: still neutral, never "Git unavailable".
		mocks.getGitStatus.mockRejectedValueOnce(preparing);
		await vi.advanceTimersByTimeAsync(CHECKOUT_RETRY_DELAYS_MS[0]);
		expect(shown()).toBe('neutral');
		expect(git.current.checkoutState?.code).toBe('checkout_preparing');

		// The checkout exists: its own branch shows.
		mocks.getGitStatus.mockResolvedValue(status({ current_branch: 'feature/x' }));
		await vi.advanceTimersByTimeAsync(CHECKOUT_RETRY_DELAYS_MS[1]);
		await vi.waitFor(() => expect(shown()).toBe('feature/x'));
		expect(git.current.hydrated).toBe(true);
		expect(git.current.checkoutState).toBeNull();
		expect(git.checkoutRetryPending).toBe(false);
	});

	it('a plain 409 (a real failure, or an older worker) still shows Git unavailable', async () => {
		mocks.getGitStatus.mockRejectedValueOnce(plain409);
		await git.loadRepository('p', false, 's-new');
		expect(shown()).toBe('Git unavailable');
	});

	it('a final checkout refusal shows its text and stops polling until a manual retry', async () => {
		const text = "This chat's new branch could not be created on this device. Start a new chat.";
		const refused = { status: 409, detail: text, body: { detail: { error_code: 'checkout_refused', error: text, worker_name: 'worker-b' } } };
		mocks.getGitStatus.mockRejectedValue(refused);
		await git.loadRepository('p', false, 's-refused');
		expect(git.current.error).toBe(text);
		expect(git.current.checkoutState).toBeNull();
		expect(git.current.checkoutRefusal).toEqual({ message: text, workerName: 'worker-b' });
		expect(git.checkoutRefused).toBe(true);
		const calls = mocks.getGitStatus.mock.calls.length;
		await git.refreshStatus();
		await git.refreshStatus();
		expect(mocks.getGitStatus.mock.calls.length).toBe(calls); // The idle poll asks nothing.
		// A manual Retry asks again; another context is not affected.
		await git.retryLoad();
		expect(mocks.getGitStatus.mock.calls.length).toBe(calls + 1);
		mocks.getGitStatus.mockResolvedValue(status());
		await git.loadRepository('p', false, 's1');
		expect(git.checkoutRefused).toBe(false);
		expect(git.current.checkoutRefusal).toBeNull();
		expect(shown()).toBe('feat/x');
	});

	it('switching from a healthy chat to a refused one drops the old repo state and every poll', async () => {
		const text = "This chat's new branch could not be created on this device. Start a new chat.";
		const refused = { status: 409, detail: text, body: { detail: { error_code: 'checkout_refused', error: text } } };
		await git.loadRepository('p', false, 's1');
		expect(shown()).toBe('feat/x');
		mocks.getGitStatus.mockRejectedValue(refused);
		await git.loadRepository('p', false, 's-refused');
		expect(git.current.status).toBeNull();
		expect(git.current.diffStats).toBeNull();
		expect(git.current.error).toBe(text);
		expect(shown()).toBe('Git unavailable');
		const before = {
			status: mocks.getGitStatus.mock.calls.length,
			diff: mocks.getDiffStats.mock.calls.length,
			pr: mocks.getPrState.mock.calls.length,
			branches: mocks.getBranches.mock.calls.length,
			files: mocks.getChangedFiles.mock.calls.length
		};
		await git.refreshStatus();
		await git.refreshDiffStats();
		await git.refreshPrState(true);
		await git.loadBranches();
		await git.refreshChangedFiles();
		expect({
			status: mocks.getGitStatus.mock.calls.length,
			diff: mocks.getDiffStats.mock.calls.length,
			pr: mocks.getPrState.mock.calls.length,
			branches: mocks.getBranches.mock.calls.length,
			files: mocks.getChangedFiles.mock.calls.length
		}).toEqual(before);
	});

	it('a refusal on a status poll drops the repo state already on screen', async () => {
		const text = "This chat's new branch could not be created on this device. Start a new chat.";
		await git.loadRepository('p', false, 's1');
		expect(shown()).toBe('feat/x');
		mocks.getGitStatus.mockRejectedValueOnce({ status: 409, detail: text, body: { detail: { error_code: 'checkout_refused', error: text } } });
		await git.refreshStatus();
		expect(git.current.status).toBeNull();
		expect(git.current.error).toBe(text);
		expect(git.checkoutRefused).toBe(true);
		const diffCalls = mocks.getDiffStats.mock.calls.length;
		await git.refreshDiffStats();
		expect(mocks.getDiffStats.mock.calls.length).toBe(diffCalls);
	});

	it('a poll already in flight cannot replace the refusal when it fails late', async () => {
		const text = "This chat's new branch could not be created on this device. Start a new chat.";
		await git.loadRepository('p', false, 's1');
		const branches = deferred<never>();
		mocks.getBranches.mockReturnValueOnce(branches.promise);
		const branchRead = git.loadBranches();
		mocks.getGitStatus.mockRejectedValueOnce({ status: 409, detail: text, body: { detail: { error_code: 'checkout_refused', error: text } } });
		await git.refreshStatus();
		expect(git.current.error).toBe(text);
		branches.reject({ status: 409, detail: 'still being set up', body: { detail: { error_code: 'checkout_preparing', error: 'still being set up' } } });
		await branchRead;
		expect(git.current.error).toBe(text);
		expect(git.current.checkoutState).toBeNull();
	});

	it('a plain 409 keeps the regular poll running (it may be transient)', async () => {
		mocks.getGitStatus.mockRejectedValue(plain409);
		await git.loadRepository('p', false, 's-new');
		const calls = mocks.getGitStatus.mock.calls.length;
		await git.refreshStatus();
		expect(mocks.getGitStatus.mock.calls.length).toBeGreaterThan(calls);
	});

	it('a real failure after the checkout exists still shows Git unavailable', async () => {
		await git.loadRepository('p', false, 's1');
		expect(shown()).toBe('feat/x');
		mocks.getGitStatus.mockRejectedValueOnce(plain409);
		await git.refreshStatus();
		expect(shown()).toBe('Git unavailable');
	});
});

describe('git store — a chat whose checkout lives on another worker', () => {
	const absent = {
		status: 409,
		detail: "This chat's checkout lives on worker-b. It isn't set up there right now; it will be prepared the next time the chat runs.",
		body: { detail: {
			error_code: 'checkout_absent', worker_name: 'worker-b',
			error: "This chat's checkout lives on worker-b. It isn't set up there right now; it will be prepared the next time the chat runs.",
		} },
	};

	it('shows a neutral checkout state naming the owner, never an error', async () => {
		mocks.getGitStatus.mockRejectedValue(absent);
		await git.loadRepository('p', false, 's-remote');
		expect(git.current.error).toBeNull();
		expect(git.current.checkoutState).toEqual({
			code: 'checkout_absent', workerName: 'worker-b', message: absent.body.detail.error,
		});
	});

	it('backs off 1 s, 2 s, 5 s, then 15 s, and stops after the retry window', async () => {
		vi.useFakeTimers();
		mocks.getGitStatus.mockRejectedValue(absent);
		await git.loadRepository('p', false, 's-remote');
		const calls = () => mocks.getGitStatus.mock.calls.length;
		expect(calls()).toBe(1);

		const seen: number[] = [];
		for (const delay of [1000, 2000, 5000, 15000, 15000]) {
			await vi.advanceTimersByTimeAsync(delay - 1);
			seen.push(calls());
			await vi.advanceTimersByTimeAsync(1);
		}
		// Each look happens exactly at its delay, not before.
		expect(seen).toEqual([1, 2, 3, 4, 5]);
		expect(calls()).toBe(6);

		// The regular poll does not add requests while the backoff owns retries.
		await git.refreshStatus();
		expect(calls()).toBe(6);

		await vi.advanceTimersByTimeAsync(CHECKOUT_RETRY_WINDOW_MS);
		const stopped = calls();
		// Bounded: the 1/2/5 s steps, then 15 s steps inside the window.
		expect(stopped).toBeLessThanOrEqual(3 + 1 + Math.ceil(CHECKOUT_RETRY_WINDOW_MS / 15000));
		expect(git.checkoutRetryPending).toBe(false);
		await vi.advanceTimersByTimeAsync(10 * 60_000);
		expect(calls()).toBe(stopped);
		expect(git.current.checkoutState?.code).toBe('checkout_absent'); // Still neutral after stopping.

		// Opening the control again (or a new turn) starts a fresh round from 1 s.
		await git.recheckCheckout();
		expect(calls()).toBe(stopped + 1);
		await vi.advanceTimersByTimeAsync(1000);
		expect(calls()).toBe(stopped + 2);
	});

	it('a turn ending (forceRefresh) restarts the round, and a prepared checkout loads', async () => {
		vi.useFakeTimers();
		mocks.getGitStatus.mockRejectedValueOnce(absent);
		await git.loadRepository('p', false, 's-remote');
		expect(git.current.checkoutState).not.toBeNull();
		mocks.getGitStatus.mockResolvedValue(status({ current_branch: 'feature/y' }));
		git.forceRefresh();
		await vi.waitFor(() => expect(git.current.status?.current_branch).toBe('feature/y'));
		expect(git.current.checkoutState).toBeNull();
		expect(git.checkoutRetryPending).toBe(false);
	});

	it('switching to another chat drops the checkout state and its retries', async () => {
		vi.useFakeTimers();
		mocks.getGitStatus.mockRejectedValueOnce(absent);
		await git.loadRepository('p', false, 's-remote');
		expect(git.checkoutRetryPending).toBe(true);
		mocks.getGitStatus.mockResolvedValue(status());
		await git.loadRepository('p2', false, 's-other');
		expect(git.current.checkoutState).toBeNull();
		expect(git.checkoutRetryPending).toBe(false);
	});

	it('navigating away never shows the old chat\'s worker while the next chat loads', async () => {
		vi.useFakeTimers();
		mocks.getGitStatus.mockRejectedValueOnce(absent);
		await git.loadRepository('p', false, 's-remote');
		expect(git.current.checkoutState?.workerName).toBe('worker-b');
		// The session switch restores the next scope first; its status is still pending.
		mocks.getGitStatus.mockReturnValue(new Promise(() => {}));
		git.restoreCacheImmediate('p', null, 'project', 's-healthy', 'feature/healthy');
		expect(git.current.checkoutState).toBeNull();
		expect(git.checkoutRetryPending).toBe(false);
		void git.loadRepository('p', false, 's-healthy');
		await vi.advanceTimersByTimeAsync(20_000);
		expect(git.current.checkoutState).toBeNull();
	});
});
