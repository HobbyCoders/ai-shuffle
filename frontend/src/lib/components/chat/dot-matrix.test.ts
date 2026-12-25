import { describe, expect, it } from 'vitest';
import { CONVERGE_MS, PULSE_MS, matrixLevels } from './dot-matrix';

const CENTRE = 24;
const CORNER = 0;

describe('dot matrix', () => {
	it.each([['pulse', PULSE_MS], ['converge', CONVERGE_MS]] as const)('%s loops without a jump and stays in range', (pattern, period) => {
		const end = matrixLevels(pattern, period - 0.01);
		matrixLevels(pattern, 0).forEach((level, i) => expect(level).toBeCloseTo(end[i], 2));
		for (let t = 0; t < period; t += 50) {
			const levels = matrixLevels(pattern, t);
			expect(levels).toHaveLength(49);
			for (const level of levels) {
				expect(level).toBeGreaterThanOrEqual(0);
				expect(level).toBeLessThanOrEqual(1);
			}
		}
	});

	it('opens the thinking ring from the centre to the corners', () => {
		const start = matrixLevels('pulse', 0);
		const late = matrixLevels('pulse', PULSE_MS * 0.85);
		expect(start[CENTRE]).toBeGreaterThan(0.9);
		expect(late[CORNER]).toBeGreaterThan(0.5);
		expect(late[CENTRE]).toBeLessThan(late[CORNER]);
	});

	it('walks a working spark from the edge in to the centre', () => {
		// The first spark enters at row 1, column 0 and lands 2.2 s later.
		expect(matrixLevels('converge', 100)[7]).toBe(1);
		expect(matrixLevels('converge', 2280)[CENTRE]).toBeGreaterThan(0.9);
	});

	it('is dark when idle', () => {
		expect(matrixLevels('idle', 500).every((level) => level === 0)).toBe(true);
	});
});
