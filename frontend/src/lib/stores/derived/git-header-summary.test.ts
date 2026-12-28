import { describe, it, expect } from 'vitest';
import { computeHeaderSummary, computeOperationLabel, computePill, computePipeline, computePrPhase, computeUncommittedChanges, type HeaderSummaryInput } from './git-header-summary';

const base: HeaderSummaryInput = {
	mergeBlocked: false,
	needsPull: false,
	commitsBehind: 0,
	isDiverged: false,
	hasChanges: false,
	additions: 0,
	deletions: 0,
	filesChanged: 0,
	canPush: false,
	commitsAheadUpstream: 0,
	prNumber: null,
	defaultBranch: 'main'
};

describe('computeHeaderSummary priority ladder', () => {
	it('prefers commits to push over an open PR', () => {
		const s = computeHeaderSummary({ ...base, prNumber: 12, canPush: true, commitsAheadUpstream: 2 });
		expect(s.tone).toBe('push');
		expect(s.label).toBe('2 to push');
		expect(s.summary).toBe('2 commits to push');
	});

	it('prefers "behind" over uncommitted changes and names the PR alongside', () => {
		const s = computeHeaderSummary({ ...base, hasChanges: true, additions: 3, filesChanged: 1, needsPull: true, commitsBehind: 1, prNumber: 7 });
		expect(s.tone).toBe('behind');
		expect(s.label).toBe('1 behind');
		expect(s.detail).toBe('PR #7');
		expect(s.summary).toBe('1 commit behind upstream · PR #7 open');
	});

	it('leads with a merge conflict: Vault is not Git state (#1816)', () => {
		const s = computeHeaderSummary({ ...base, mergeBlocked: true, prNumber: 9, hasChanges: true, additions: 1, filesChanged: 1 });
		expect(s.tone).toBe('blocked');
		expect(s.label).toBe('PR #9');
		expect('accessPending' in base).toBe(false);
	});
});

describe('computeUncommittedChanges', () => {
	const zero = { additions: 0, deletions: 0, files_changed: 0 };
	const cleanStatus = { has_changes: false, staged: 0, modified: 0, untracked: 0, conflicts: 0 };

	it('counts an untracked-only tree that diff stats cannot see', () => {
		const r = computeUncommittedChanges({
			diffStats: zero,
			status: { ...cleanStatus, has_changes: true, untracked: 1 },
			changedFiles: [{ file: 'new.png', status: '?', category: 'untracked' }]
		});
		expect(r).toEqual({ hasChanges: true, filesChanged: 1 });
	});

	it('does not let a stale changed-files list keep a committed tree dirty', () => {
		// Commit applies a fresh inline status and diff stats but leaves the list.
		const r = computeUncommittedChanges({
			diffStats: zero,
			status: cleanStatus,
			changedFiles: [{ file: 'new.png', status: '?', category: 'untracked' }]
		});
		expect(r).toEqual({ hasChanges: false, filesChanged: 0 });
	});

	it('still works from diff stats alone when status has not loaded', () => {
		const r = computeUncommittedChanges({
			diffStats: { additions: 5, deletions: 2, files_changed: 1 },
			status: null,
			changedFiles: null
		});
		expect(r).toEqual({ hasChanges: true, filesChanged: 1 });
	});
});

describe('computePipeline', () => {
	const states = (steps: ReturnType<typeof computePipeline>) => steps.map((s) => s.state);

	it('marks Commit done and Push next with commits waiting', () => {
		expect(states(computePipeline({ hasChanges: false, canPush: true, hasOpenPr: false, showShipIt: true, mergeBlocked: false })))
			.toEqual(['done', 'next', 'todo', 'todo']);
	});

	it('lights Merge next for an open PR and stops there on conflicts', () => {
		expect(states(computePipeline({ hasChanges: false, canPush: false, hasOpenPr: true, showShipIt: true, mergeBlocked: false })))
			.toEqual(['done', 'done', 'done', 'next']);
		expect(states(computePipeline({ hasChanges: false, canPush: false, hasOpenPr: true, showShipIt: true, mergeBlocked: true })))
			.toEqual(['done', 'done', 'done', 'stop']);
	});
});

describe('computeOperationLabel', () => {
	const steps = (commit: string, push: string) => [{ id: 'commit', status: commit }, { id: 'push', status: push }];
	const op = (status: string, list: { id: string; status: string }[]) => computeOperationLabel({ active: status !== 'idle', status, title: 'Commit', steps: list });

	it('follows the operation step by step', () => {
		expect(op('running', steps('running', 'pending'))).toEqual({ state: 'active', label: 'Committing' });
		expect(op('running', steps('done', 'pending'))).toEqual({ state: 'active', label: 'Pushing' });
		expect(op('done', steps('done', 'done'))).toEqual({ state: 'done', label: 'Pushed' });
		expect(op('done', steps('done', 'skipped'))).toEqual({ state: 'done', label: 'Committed' });
	});

	it('says what failed, and gives the button back when nothing runs', () => {
		expect(op('error', steps('done', 'error'))).toEqual({ state: 'failed', label: 'Commit failed' });
		expect(op('idle', [])).toBeNull();
	});
});

describe('the desktop pill', () => {
	const input = { prPhase: null, prSign: '#', prNumber: null, canCreatePr: false, merged: false, request: 'Pull request' };
	const say = (summary: Partial<HeaderSummaryInput>, more: Partial<Parameters<typeof computePill>[1]> = {}) => {
		const pill = computePill(computeHeaderSummary({ ...base, ...summary }), { ...input, ...more });
		return pill && [pill.label, pill.detail].filter(Boolean).join(' ');
	};

	it('says the most useful true thing, and nothing when there is nothing to do', () => {
		expect(say({ hasChanges: true, filesChanged: 3 })).toBe('3 files');
		expect(say({ canPush: true, commitsAheadUpstream: 2, prNumber: 7 }, { prPhase: 'open', prNumber: 7 })).toBe('2 to push');
		expect(say({ prNumber: 7 }, { prPhase: 'checks running', prNumber: 7 })).toBe('#7 checks running');
		expect(say({ prNumber: 7 }, { prPhase: 'ready to merge', prNumber: 7, prSign: '!' })).toBe('!7 ready to merge');
		expect(say({}, { canCreatePr: true })).toBe('Open a pull request');
		expect(say({}, { merged: true })).toBe('Merged');
		expect(say({})).toBeNull();
	});

	it('calls a pull request ready only when checks passed, it merges cleanly and no review is missing', () => {
		const row = { state: 'open', checks: 'passing', review: 'approved' };
		expect(computePrPhase({ mergeable: true }, row)).toBe('ready to merge');
		expect(computePrPhase({ mergeable: null }, row)).toBe('open');
		expect(computePrPhase({ mergeable: true }, { ...row, review: 'changes_requested' })).toBe('open');
		expect(computePrPhase({ mergeable: true }, { ...row, checks: 'failing' })).toBe('checks failed');
		expect(computePrPhase({ mergeable: true, draft: true }, row)).toBe('draft');
		expect(computePrPhase({ mergeable: true }, null)).toBe('open');
	});
});
