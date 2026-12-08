/**
 * Commit + push + PR while the PR is only last known (S7 of #2189). The plan
 * checks it at submit. These cases cover a checkout that comes back during the
 * run with `lastKnownPr` set: commit and push still land, the create request
 * is never sent, and the run ends on the pinned Skipped outcome.
 */
import { describe, it, expect, vi, beforeEach } from 'vitest';

const mocks = vi.hoisted(() => ({
	generateCommitMessage: vi.fn(),
	generatePRDescription: vi.fn(),
	createPullRequest: vi.fn(),
	commitChanges: vi.fn(),
	pushCommits: vi.fn(),
	refreshPrState: vi.fn(),
	lastKnownPrFor: vi.fn(),
	notify: vi.fn()
}));

vi.mock('$lib/api/git', () => ({
	generateCommitMessage: mocks.generateCommitMessage,
	generatePRDescription: mocks.generatePRDescription
}));
vi.mock('$lib/api/github', () => ({ createPullRequest: mocks.createPullRequest }));
vi.mock('$lib/stores/notifications', () => ({ notify: mocks.notify }));
vi.mock('$lib/stores/git.svelte', () => ({
	git: {
		commitChanges: mocks.commitChanges,
		pushCommits: mocks.pushCommits,
		refreshPrState: mocks.refreshPrState,
		lastKnownPrFor: mocks.lastKnownPrFor,
		setOperationInProgress: () => {}
	}
}));

import { runCommitChain, type CommitRun } from './git-commit-flow';
import { gitOperations } from '$lib/stores/gitOperations.svelte';

const target = { projectId: 'p1', sessionId: 's1', head: 'feat/x', base: 'main' };
const pending = { number: 7, title: 'Old', url: 'https://example.com/pr/7', provider: 'github' as const };

function run(over: Partial<CommitRun> = {}): Promise<void> {
	return runCommitChain({
		target,
		plan: { nextStep: 'pr', newBranch: null, prSkipped: null },
		includeUnstaged: false,
		isTargetActive: () => true,
		openPr: () => {},
		...over
	});
}

function step(id: string) {
	return gitOperations.current.steps.find((s) => s.id === id);
}

beforeEach(() => {
	vi.clearAllMocks();
	gitOperations.clear();
	mocks.generateCommitMessage.mockResolvedValue({ message: 'fix: thing' });
	mocks.generatePRDescription.mockResolvedValue({ title: 'T', body: 'B' });
	mocks.createPullRequest.mockResolvedValue({ url: 'https://example.com/pr/8', number: 8 });
	mocks.commitChanges.mockResolvedValue(undefined);
	mocks.pushCommits.mockResolvedValue(undefined);
	mocks.refreshPrState.mockResolvedValue(undefined);
	mocks.lastKnownPrFor.mockReturnValue(null);
});

describe('runCommitChain: the PR step re-checks a last-known PR', () => {
	it('opens the PR when nothing is pending', async () => {
		await run();
		expect(mocks.createPullRequest).toHaveBeenCalledTimes(1);
		expect(step('pr')?.status).toBe('done');
	});

	it('skips the PR when the checkout came back with a last-known PR during the commit', async () => {
		mocks.generateCommitMessage.mockImplementation(async () => {
			mocks.lastKnownPrFor.mockReturnValue(pending); // lands while generation is pending
			return { message: 'fix: thing' };
		});
		await run();
		expect(mocks.commitChanges).toHaveBeenCalledTimes(1);
		expect(mocks.pushCommits).toHaveBeenCalledTimes(1);
		expect(mocks.generatePRDescription).not.toHaveBeenCalled();
		expect(mocks.createPullRequest).not.toHaveBeenCalled();
		expect(step('commit')?.status).toBe('done');
		expect(step('push')?.status).toBe('done');
		expect(step('pr')).toMatchObject({ status: 'skipped', detail: expect.stringContaining('PR #7') });
		expect(gitOperations.current).toMatchObject({ status: 'done', pinned: true });
		expect(mocks.notify).toHaveBeenCalledWith(expect.stringContaining('PR #7'), { severity: 'warning' });
	});

	it('sends no create request when it lands while the PR description is generating', async () => {
		mocks.generatePRDescription.mockImplementation(async () => {
			mocks.lastKnownPrFor.mockReturnValue(pending);
			return { title: 'T', body: 'B' };
		});
		await run();
		expect(mocks.pushCommits).toHaveBeenCalledTimes(1);
		expect(mocks.createPullRequest).not.toHaveBeenCalled();
		expect(step('pr')?.status).toBe('skipped');
		expect(gitOperations.current).toMatchObject({ status: 'done', pinned: true });
	});

	it('checks the checkout the commit pushed, not whichever chat is open', async () => {
		await run();
		expect(mocks.lastKnownPrFor).toHaveBeenCalledWith(target);
	});

	it('never blocks a PR from a newly created branch', async () => {
		mocks.lastKnownPrFor.mockReturnValue(pending);
		await run({ target: { ...target, head: 'main' }, plan: { nextStep: 'pr', newBranch: 'feat/new', prSkipped: null } });
		expect(mocks.createPullRequest).toHaveBeenCalledWith('p1', expect.objectContaining({ head: 'feat/new' }));
		expect(step('pr')?.status).toBe('done');
	});

	it('keeps the submit-time skip: commit and push, then the pinned Skipped step', async () => {
		await run({ plan: { nextStep: 'push', newBranch: null, prSkipped: 'Waiting for GitHub to confirm PR #7, so no new pull request is opened.' } });
		expect(mocks.pushCommits).toHaveBeenCalledTimes(1);
		expect(mocks.createPullRequest).not.toHaveBeenCalled();
		expect(step('pr')?.status).toBe('skipped');
		expect(gitOperations.current.pinned).toBe(true);
	});
});
