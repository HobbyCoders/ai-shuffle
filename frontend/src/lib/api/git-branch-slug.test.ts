import { describe, expect, it } from 'vitest';
import { generateBranchNameLocal } from './git';
import cases from './branch-slug-cases.json';

// Inputs that once made a pattern rescan from every position (the same set in
// tests/api/test_git_ai_fake_model.py).
const HUGE_PASTES = [
	'A'.repeat(200_000), `"${'/'.repeat(200_000)}`, ':'.repeat(200_000), `${':'.repeat(200_000)}a`,
	'“'.repeat(100_000), '“ '.repeat(100_000), "' ".repeat(100_000), "'".repeat(200_000),
	'a::'.repeat(70_000), 'ab:'.repeat(70_000), '"x.'.repeat(70_000),
];

// A new chat's branch is named here, at Send, with no model call. The server's
// `slugify_branch` (app/api/git_ai.py) passes the same cases
// (tests/api/test_git_ai_fake_model.py), so both namers agree.
describe('generateBranchNameLocal', () => {
	it.each(cases)('names $message as $branch', ({ message, branch }) => {
		expect(generateBranchNameLocal(message)).toBe(branch);
	});

	it('keeps a caller-forced prefix', () => {
		expect(generateBranchNameLocal('Fix the composer layout shift', 'chore')).toBe('chore/fix-composer-layout-shift');
	});

	it('falls back to a unique auto name when no meaningful word is left', () => {
		expect(generateBranchNameLocal('')).toMatch(/^feat\/auto-[0-9a-z]+$/);
		expect(generateBranchNameLocal('please help me with this')).toMatch(/^feat\/auto-[0-9a-z]+$/);
		expect(generateBranchNameLocal('see user@example.com')).toBe('feat/see');
	});

	it('stays fast on a huge paste, since it runs before the checkout request', () => {
		// A letters-only run once cost 2.5 s for 60 KB (a quadratic lookahead).
		const started = performance.now();
		for (const message of HUGE_PASTES) generateBranchNameLocal(message);
		expect(performance.now() - started).toBeLessThan(1000);
	});

	it('always gives a name Git accepts', () => {
		for (const { message } of cases) {
			expect(generateBranchNameLocal(message)).toMatch(/^[a-z]+\/[a-z0-9_-]+$/);
		}
	});
});
