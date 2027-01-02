import { describe, expect, it } from 'vitest';
import { passSummary, type LearnerPass } from './learner-model.svelte';

const pass = (more: Partial<LearnerPass>) => ({ kind: 'memory-sort', outcome: 'ok', read: 0, rules: [], memories: 0, ...more }) as LearnerPass;

describe('the one-time sort in recent passes', () => {
	it('says how many memories moved', () => {
		expect(passSummary(pass({ moved: 7 }))).toBe("7 memories moved to the project they're about");
		expect(passSummary(pass({ moved: 1 }))).toBe("1 memory moved to the project it's about");
		expect(passSummary(pass({}))).toBe('Checked where memories apply · none moved');
	});

	it('says what moved before it failed', () => {
		const failed = { outcome: 'error' as const, error_kind: 'timeout' };
		expect(passSummary(pass({ ...failed, moved: 1 }))).toBe("Failed (timeout) · 1 memory moved to the project it's about");
		expect(passSummary(pass(failed))).toBe('Failed (timeout)');
	});
});
