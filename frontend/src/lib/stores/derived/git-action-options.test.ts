/**
 * Unit tests for the pure git-action-option derivations.
 *
 * computeShipItSteps drives the read-only "what will happen" preview in the
 * Ship It option popover, so its branching (dirty tree → Commit step, missing PR
 * → Create PR step, cleanup preference → Clean up step) must stay honest.
 */
import { describe, it, expect } from 'vitest';
import { computeShipItSteps, computeOperationSideEffects, resolveCommitPlan } from './git-action-options';

const ids = (input: Parameters<typeof computeShipItSteps>[0]) =>
	computeShipItSteps(input).map((s) => s.id);

describe('computeShipItSteps', () => {
	it('omits push when origin already has all commits, naming the existing PR', () => {
		expect(computeShipItSteps({ hasChanges: false, unpushed: 0, hasOpenPR: true, prNumber: 42, cleanup: false }))
			.toEqual([{ id: 'merge', label: 'Merge PR #42' }]);
	});
	it('still pushes a new commit from a dirty but previously up-to-date branch', () => {
		expect(ids({ hasChanges: true, unpushed: 0, hasOpenPR: true, cleanup: false }))
			.toEqual(['commit', 'push', 'merge']);
	});

	it('shows the full pipeline for a dirty branch with no PR and cleanup on', () => {
		expect(ids({ hasChanges: true, hasOpenPR: false, cleanup: true })).toEqual([
			'commit',
			'push',
			'pr',
			'merge',
			'cleanup'
		]);
	});
});

describe('computeOperationSideEffects', () => {
	const origin = { sessionId: 'sess-1', projectId: 'proj-1' };

	it('returns null for a non-done operation (failure is pinned elsewhere)', () => {
		expect(computeOperationSideEffects({ status: 'error' }, origin, origin)).toBeNull();
		expect(computeOperationSideEffects({ status: 'running' }, origin, origin)).toBeNull();
	});

	it('applies worktree-delete + refresh when still on the originating session', () => {
		const fx = computeOperationSideEffects(
			{ status: 'done', worktreeDeleted: true, prUrl: 'https://x/pull/7', prNumber: 7 },
			origin,
			{ sessionId: 'sess-1', projectId: 'proj-1' }
		);
		expect(fx).not.toBeNull();
		expect(fx!.markWorktreeDeleted).toBe(true);
		expect(fx!.refreshGit).toBe(true);
		expect(fx!.toast.label).toBe('Merged pull request #7');
		expect(fx!.toast.prUrl).toBe('https://x/pull/7');
	});

	it('suppresses session-scoped effects after the user switches session', () => {
		const fx = computeOperationSideEffects(
			{ status: 'done', worktreeDeleted: true, prUrl: 'https://x/pull/7', prNumber: 7 },
			origin,
			{ sessionId: 'sess-2', projectId: 'proj-1' } // switched away
		);
		// markWorktreeDeleted must NEVER apply to a non-originating session.
		expect(fx!.markWorktreeDeleted).toBe(false);
		expect(fx!.refreshGit).toBe(false);
		// The toast still fires (safe confirmation of the completed action).
		expect(fx!.toast.label).toBe('Merged pull request #7');
	});
});

describe('resolveCommitPlan (#1659)', () => {
	const base = { isOnDefaultBranch: true, needsPull: false };
	it('refuses a saved PR flow on the default branch instead of pushing to it', () => {
		const plan = resolveCommitPlan({ ...base, requested: 'pr' });
		expect(plan.blocked).toMatch(/default branch/);
	});
	it('refuses an unconfirmed push on the default branch', () => {
		expect(resolveCommitPlan({ ...base, requested: 'push' }).blocked).not.toBeNull();
	});
	it('allows an explicit push to the default branch', () => {
		expect(resolveCommitPlan({ ...base, requested: 'push', pushToDefaultBranch: true })).toEqual({ nextStep: 'push', newBranch: null, blocked: null, prSkipped: null });
	});
	it('commits on a new branch and keeps the PR step', () => {
		expect(resolveCommitPlan({ ...base, requested: 'pr', newBranch: ' feat/x ' })).toEqual({ nextStep: 'pr', newBranch: 'feat/x', blocked: null, prSkipped: null });
	});
	it('a new branch skips the pull-first downgrade (it has no upstream yet)', () => {
		expect(resolveCommitPlan({ ...base, needsPull: true, requested: 'push', newBranch: '' }).nextStep).toBe('push');
	});
	it('feature branches keep the saved flow; behind still means commit only', () => {
		expect(resolveCommitPlan({ isOnDefaultBranch: false, needsPull: false, requested: 'pr' }).nextStep).toBe('pr');
		expect(resolveCommitPlan({ isOnDefaultBranch: false, needsPull: true, requested: 'pr' }).nextStep).toBe('commit');
	});
});

describe('resolveCommitPlan with a PR that is only last known', () => {
	const feature = { isOnDefaultBranch: false, needsPull: false };
	it('commits and pushes but never opens a second PR on the same branch', () => {
		expect(resolveCommitPlan({ ...feature, requested: 'pr', prPending: { number: 7, provider: 'github' } })).toEqual({
			nextStep: 'push',
			newBranch: null,
			blocked: null,
			prSkipped: 'Waiting for GitHub to confirm PR #7, so no new pull request is opened.'
		});
	});
	it('names a GitLab merge request as one', () => {
		expect(resolveCommitPlan({ ...feature, requested: 'pr', prPending: { number: 7, provider: 'gitlab' } }).prSkipped).toBe(
			'Waiting for GitLab to confirm MR !7, so no new merge request is opened.'
		);
	});
	it('leaves commit-only, push and behind-the-remote flows unchanged', () => {
		const prPending = { number: 7 };
		expect(resolveCommitPlan({ ...feature, requested: 'push', prPending })).toMatchObject({ nextStep: 'push', prSkipped: null });
		expect(resolveCommitPlan({ ...feature, requested: 'commit', prPending })).toMatchObject({ nextStep: 'commit', prSkipped: null });
		expect(resolveCommitPlan({ ...feature, needsPull: true, requested: 'pr', prPending })).toMatchObject({ nextStep: 'commit', prSkipped: null });
	});
	it('a new branch has no PR yet, so its PR step still runs', () => {
		expect(resolveCommitPlan({ isOnDefaultBranch: true, needsPull: false, requested: 'pr', newBranch: 'feat/x', prPending: { number: 7 } })).toMatchObject({
			nextStep: 'pr',
			newBranch: 'feat/x',
			prSkipped: null
		});
	});
	it('the default-branch refusal still wins', () => {
		expect(resolveCommitPlan({ isOnDefaultBranch: true, needsPull: false, requested: 'pr', prPending: { number: 7 } }).blocked).toMatch(/default branch/);
	});
});
