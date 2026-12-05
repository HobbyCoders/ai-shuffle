/**
 * #1920: the branch dropdown named every remote ref "origin". The worker now
 * sends each ref's remote and its branch there; `remoteRefParts` uses them,
 * and falls back to the first segment when the worker cannot name them.
 */

import { describe, it, expect } from 'vitest';
import { remoteRefParts } from './git';

describe('remoteRefParts', () => {
	it('uses the remote and branch the worker names', () => {
		expect(remoteRefParts({ name: 'upstream/feat', remoteName: 'upstream', remoteBranch: 'feat' })).toEqual({ remote: 'upstream', shortName: 'feat' });
		expect(remoteRefParts({ name: 'origin/main', remoteName: 'origin', remoteBranch: 'main' })).toEqual({ remote: 'origin', shortName: 'main' });
	});

	it('keeps a slash in the remote name and in the branch name', () => {
		expect(remoteRefParts({ name: 'team/fork/feat/x', remoteName: 'team/fork', remoteBranch: 'feat/x' })).toEqual({ remote: 'team/fork', shortName: 'feat/x' });
	});

	it('trusts the worker over the abbreviated name git disambiguates', () => {
		expect(remoteRefParts({ name: 'remotes/team/fork/main', remoteName: 'team/fork', remoteBranch: 'main' })).toEqual({ remote: 'team/fork', shortName: 'main' });
	});

	it('falls back to the first segment when the worker does not name the remote', () => {
		expect(remoteRefParts({ name: 'upstream/feat/x' })).toEqual({ remote: 'upstream', shortName: 'feat/x' });
		expect(remoteRefParts({ name: 'remotes/origin/main' })).toEqual({ remote: 'origin', shortName: 'main' });
	});

	it('shows a neutral badge when the worker reports no single owner', () => {
		expect(remoteRefParts({ name: 'team/fork/feature', remoteName: null, remoteBranch: null })).toEqual({ remote: 'remote', shortName: 'fork/feature' });
	});

	it('keeps the named remote when its source is not a branch', () => {
		expect(remoteRefParts({ name: 'origin/pr/7', remoteName: 'origin', remoteBranch: null })).toEqual({ remote: 'origin', shortName: 'pr/7' });
	});
});
