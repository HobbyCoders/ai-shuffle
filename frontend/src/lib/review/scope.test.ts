import { describe, expect, it } from 'vitest';
import type { FileChangeInfo } from '$lib/api/git';
import { askAgentUnavailableReason, baseScopeUnavailableReason, filterWorkingFiles } from './scope';

const row = (file: string, category: string, status = 'M'): FileChangeInfo =>
	({ file, category, status, additions: 1, deletions: 0, is_binary: false });
const files = [row('a.ts', 'staged'), row('a.ts', 'modified'), row('b.txt', 'untracked', '?')];

describe('review scope rules', () => {
	it('filters the uncommitted scope', () => {
		expect(filterWorkingFiles(files, 'all')).toHaveLength(3);
		expect(filterWorkingFiles(files, 'staged').map(f => f.category)).toEqual(['staged']);
		expect(filterWorkingFiles(files, 'unstaged').map(f => f.category)).toEqual(['modified', 'untracked']);
	});
	it('needs a chat session for changes vs base', () => {
		expect(baseScopeUnavailableReason('session-1')).toBeNull();
		expect(baseScopeUnavailableReason(null)).toBeTruthy();
		expect(baseScopeUnavailableReason(undefined)).toBeTruthy();
	});
	it('sends line comments only to the live chat that owns the panel', () => {
		expect(askAgentUnavailableReason('s1', 's1')).toBeNull();
		expect(askAgentUnavailableReason(null, null)).toBe('Line comments need an open chat');
		expect(askAgentUnavailableReason(null, 's1')).toBe('Line comments need an open chat');
		expect(askAgentUnavailableReason('s1', 's2')).toBe('Line comments need this chat to be active');
		expect(askAgentUnavailableReason('s1', null)).toBeTruthy();
	});
});
