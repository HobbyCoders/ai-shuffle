import { describe, it, expect } from 'vitest';
import { transformGitStatus, transformPrState } from '$lib/api/git';
import { isCurrentHeadMerged } from './merged-pr';
import { computePrimaryAction } from './git-primary-action';
import { computeShowShipIt } from './ship-it-visibility';

const sha = 'a'.repeat(40);
const merged = transformPrState({ current_branch: 'feat/x', merged_head_sha: sha });
const status = transformGitStatus({ is_git_repo: true, current_branch: 'feat/x', head_commit: sha.slice(0, 12) });

function actions(isHeadMerged: boolean, hasChanges = false, hasOpenPr = false) {
	return {
		primary: computePrimaryAction({ hasChanges, hasOpenPr, isHeadMerged,
			commitsAhead: 1, differsFromBase: true, isOnDefaultBranch: false, needsPull: false }),
		ship: computeShowShipIt({ hasChanges, isHeadMerged, isRepoConfirmed: true,
			branchDiffersFromBase: true, isOnDefaultBranch: false, needsPull: false, hasShipItHandler: true })
	};
}

describe('already-merged branch actions', () => {
	it('hides both actions despite squash-merge ancestry and a non-empty three-dot diff', () => {
		expect(actions(isCurrentHeadMerged(status, merged))).toEqual({ primary: 'clean', ship: false });
	});
	it('keeps Commit and Ship It for uncommitted changes after a merge', () => {
		expect(actions(isCurrentHeadMerged(status, merged), true)).toEqual({ primary: 'commit', ship: true });
	});
	it('restores both PR actions for a new commit on the same branch', () => {
		const next = { ...status, head_commit: 'b'.repeat(12) };
		expect(actions(isCurrentHeadMerged(next, merged))).toEqual({ primary: 'create-pr', ship: true });
	});
	it('does not apply a merged head from another checkout branch', () => {
		expect(isCurrentHeadMerged({ ...status, current_branch: 'feat/new' }, merged)).toBe(false);
	});
	it('preserves a known merged head across GitHub outages', () => {
		expect(isCurrentHeadMerged(status, { ...merged, lookup_failed: true, served_stale: true })).toBe(true);
	});
});
