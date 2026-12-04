/**
 * #1920: the branch dropdown named every remote ref "origin". The worker now
 * sends each ref's remote; `remoteRefParts` splits a ref by it, and falls back
 * to the first segment for a worker too old to send it.
 */

import { describe, it, expect } from 'vitest';
import { remoteRefParts } from './git';

describe('remoteRefParts', () => {
	it('uses the remote the worker names', () => {
		expect(remoteRefParts({ name: 'upstream/feat', remoteName: 'upstream' })).toEqual({ remote: 'upstream', shortName: 'feat' });
		expect(remoteRefParts({ name: 'origin/main', remoteName: 'origin' })).toEqual({ remote: 'origin', shortName: 'main' });
	});

	it('keeps a slash in the remote name and in the branch name', () => {
		expect(remoteRefParts({ name: 'team/fork/feat/x', remoteName: 'team/fork' })).toEqual({ remote: 'team/fork', shortName: 'feat/x' });
	});

	it('falls back to the first segment when the worker does not name the remote', () => {
		expect(remoteRefParts({ name: 'upstream/feat/x' })).toEqual({ remote: 'upstream', shortName: 'feat/x' });
	});
});
