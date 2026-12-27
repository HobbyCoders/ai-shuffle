import { describe, expect, it } from 'vitest';
import { coversAction } from './clear-of-actions';

// The phone's own numbers (390 px): Edit and Skip share the last row of a card.
const rect = (left: number, top: number, width: number, height: number) => new DOMRect(left, top, width, height);
const edit = rect(29, 626, 162, 36), skip = rect(199, 626, 162, 36);

describe('a floating control over an approval card', () => {
	it('gives way wherever it floats: in the corner it covers Skip, in the middle both', () => {
		expect(coversAction(rect(330, 634, 44, 44), [edit, skip])).toBe(true);
		expect(coversAction(rect(173, 634, 44, 44), [edit, skip])).toBe(true);
	});

	it('stays once the row is past it, and beside buttons that do not reach it', () => {
		expect(coversAction(rect(330, 662, 44, 44), [edit, skip])).toBe(false);
		expect(coversAction(rect(856, 634, 40, 40), [edit, skip])).toBe(false);
		expect(coversAction(rect(330, 634, 44, 44), [])).toBe(false);
	});
});
