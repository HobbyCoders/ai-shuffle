import { describe, expect, it } from 'vitest';
import { asksQuestion } from './work-log';

describe('linear question predicate', () => {
	it('does not truncate long trailing lists or code spans', () => {
		expect(asksQuestion('Which?\n' + '- item\n'.repeat(2000))).toBe(true);
		expect(asksQuestion('`' + 'code\n'.repeat(2000) + '?`')).toBe(false);
	});
});
