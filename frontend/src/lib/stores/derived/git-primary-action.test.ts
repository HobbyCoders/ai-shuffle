import { describe, it, expect } from 'vitest';
import { computePrimaryAction, mergeBlockedByMergeability, type PrimaryActionInput } from './git-primary-action';

function input(overrides: Partial<PrimaryActionInput> = {}): PrimaryActionInput {
	return {
		hasChanges: false,
		hasOpenPr: false,
		commitsAhead: 0,
		differsFromBase: false,
		isOnDefaultBranch: false,
		needsPull: false,
		...overrides
	};
}

describe('computePrimaryAction', () => {
	it('commit wins over everything when there are uncommitted changes', () => {
		expect(
			computePrimaryAction(input({ hasChanges: true, hasOpenPr: true }))
		).toBe('commit');
	});

	it('does not create a second PR when branch commits are ahead', () => {
		expect(computePrimaryAction(input({ hasOpenPr: true, commitsAhead: 3 }))).toBe('clean');
	});

	it('create-pr when clean, no PR, ahead of default branch', () => {
		expect(computePrimaryAction(input({ commitsAhead: 2 }))).toBe('create-pr');
	});

	it('clean on the default branch', () => {
		expect(computePrimaryAction(input({ commitsAhead: 3, isOnDefaultBranch: true }))).toBe('clean');
	});

	it('clean when behind upstream (pull first)', () => {
		expect(computePrimaryAction(input({ commitsAhead: 2, needsPull: true }))).toBe('clean');
	});
});

describe('mergeBlockedByMergeability', () => {
	it('blocks only on an explicit false', () => {
		expect(mergeBlockedByMergeability(false)).toBe(true);
		expect(mergeBlockedByMergeability(null)).toBe(false);
		expect(mergeBlockedByMergeability(true)).toBe(false);
	});
});
