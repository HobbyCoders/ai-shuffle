import { afterEach, describe, expect, it } from 'vitest';
import { daysInRange, fillDays, shiftDay, spendScale, type SpendDay } from './statsChart';

describe('spendScale', () => {
	it('never sits below the highest bar', () => {
		for (const max of [0.01, 0.9, 1.01, 4.2, 13, 99.9, 1234]) expect(spendScale(max).top).toBeGreaterThanOrEqual(max);
	});
});

const spend = (date: string, cost: number, extra: Partial<SpendDay> = {}): SpendDay => ({ date, input_tokens: 100, output_tokens: 10, cost, estimated: false, ...extra });

describe('daysInRange and shiftDay', () => {
	it('includes both range edges, one bar per calendar day', () => {
		expect(daysInRange('2026-11-01', '2026-11-04')).toEqual(['2026-11-01', '2026-11-02', '2026-11-03', '2026-11-04']);
		expect(daysInRange('2026-11-07', '2026-11-07')).toEqual(['2026-11-07']);
		// The Stats presets: today back 7 / 30 / 90 days, both ends included.
		for (const back of [7, 30, 90]) expect(daysInRange(shiftDay('2026-11-07', -back), '2026-11-07')).toHaveLength(back + 1);
	});
});

describe('fillDays', () => {
	it('gives every day of the range a bar, zero on days without usage, with the range end last', () => {
		const filled = fillDays([spend('2026-11-02', 1.5), spend('2026-11-05', 0.25, { estimated: true })], '2026-11-01', '2026-11-07');
		expect(filled.map((d) => d.date)).toEqual(['2026-11-01', '2026-11-02', '2026-11-03', '2026-11-04', '2026-11-05', '2026-11-06', '2026-11-07']);
		expect(filled.map((d) => d.cost)).toEqual([0, 1.5, 0, 0, 0.25, 0, 0]);
		expect(filled[0]).toEqual({ date: '2026-11-01', input_tokens: 0, output_tokens: 0, cost: 0, estimated: false });
		expect(filled[4].estimated).toBe(true);
		// Today had no usage and is still the last bar.
		expect(filled.at(-1)?.date).toBe('2026-11-07');
	});
	it('keeps the first and last day of the range and drops points outside it', () => {
		const filled = fillDays([spend('2026-10-31', 9), spend('2026-11-01', 1), spend('2026-11-03', 2), spend('2026-11-04', 9)], '2026-11-01', '2026-11-03');
		expect(filled.map((d) => [d.date, d.cost])).toEqual([['2026-11-01', 1], ['2026-11-02', 0], ['2026-11-03', 2]]);
	});
	it('reads timestamp-shaped days and adds two points on one day together', () => {
		const filled = fillDays([spend('2026-11-02T00:00:00', 1), spend('2026-11-02 00:00:00+00', 0.5, { estimated: true }), spend('2026-11-01', 2)], '2026-11-01', '2026-11-02');
		expect(filled).toEqual([
			{ date: '2026-11-01', input_tokens: 100, output_tokens: 10, cost: 2, estimated: false },
			{ date: '2026-11-02', input_tokens: 200, output_tokens: 20, cost: 1.5, estimated: true }
		]);
	});
	it('keeps the points as they came when the range cannot be read', () => {
		const points = [spend('2026-11-02', 1)];
		expect(fillDays(points, '', '')).toEqual(points);
	});
});

describe('day arithmetic in any local time zone', () => {
	const original = process.env.TZ;
	afterEach(() => { process.env.TZ = original; });
	// Each zone crosses a DST change inside the range (US: 8 Mar 2026, NZ: 5 Apr
	// 2026, EU: 25 Oct 2026); a local-midnight loop would repeat or skip a day.
	const cases: [string, string, string, string][] = [
		['America/Los_Angeles', '2026-03-01', '2026-03-15', '2026-03-08'],
		['Pacific/Auckland', '2026-03-30', '2026-04-10', '2026-04-05'],
		['Europe/Berlin', '2026-10-20', '2026-10-30', '2026-10-25'],
		['Asia/Kolkata', '2026-10-20', '2026-10-30', '2026-10-25'],
		['UTC', '2026-03-01', '2026-03-15', '2026-03-08']
	];
	it.each(cases)('%s', (zone, start, end, change) => {
		process.env.TZ = zone;
		const expected = (() => { const out: string[] = []; for (let ms = Date.parse(start); ms <= Date.parse(end); ms += 864e5) out.push(new Date(ms).toISOString().slice(0, 10)); return out; })();
		expect(daysInRange(start, end)).toEqual(expected);
		expect(new Set(daysInRange(start, end)).size).toBe(expected.length);
		const filled = fillDays([spend(change, 3), spend(end, 1)], start, end);
		expect(filled.map((d) => d.date)).toEqual(expected);
		expect(filled.find((d) => d.date === change)?.cost).toBe(3);
		expect(filled.at(-1)).toMatchObject({ date: end, cost: 1 });
		expect(shiftDay(end, -(expected.length - 1))).toBe(start);
	});
});
