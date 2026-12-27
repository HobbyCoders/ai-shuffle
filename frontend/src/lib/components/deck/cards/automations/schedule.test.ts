import { describe, expect, it } from 'vitest';
import type { Automation } from '$lib/api/automations';
import { automationStanding, byStanding, nextCronRun, whenText } from './schedule';

const at = (iso: string) => Date.parse(iso);
const next = (cron: string, zone: string, from: string) => {
	const ms = nextCronRun(cron, zone, at(from));
	return ms === null ? null : new Date(ms).toISOString();
};

describe('nextCronRun', () => {
	it('reads times in the trigger zone, over a clock change', () => {
		expect(next('0 9 * * *', 'UTC', '2026-01-05T08:59:00Z')).toBe('2026-01-05T09:00:00.000Z');
		expect(next('0 9 * * *', 'UTC', '2026-01-05T09:00:00Z')).toBe('2026-01-06T09:00:00.000Z');
		expect(next('0 9 * * *', 'America/New_York', '2026-01-05T15:00:00Z')).toBe('2026-01-06T14:00:00.000Z');
		expect(next('0 9 * * *', 'America/New_York', '2026-03-08T00:00:00Z')).toBe('2026-03-08T13:00:00.000Z');
		// 2:30 does not exist on the day the clocks go forward.
		expect(next('30 2 * * *', 'America/New_York', '2026-03-08T05:00:00Z')).toBe('2026-03-09T06:30:00.000Z');
		expect(next('0 8 * * *', 'Pacific/Auckland', '2026-01-05T18:59:00Z')).toBe('2026-01-05T19:00:00.000Z');
	});
	it('numbers weekdays as crontab does and needs every field to match', () => {
		// Jan 5 2026 is a Monday.
		expect(next('0 9 * * 1-5', 'UTC', '2026-01-09T10:00:00Z')).toBe('2026-01-12T09:00:00.000Z');
		expect(next('0 9 * * 7', 'UTC', '2026-01-05T10:00:00Z')).toBe('2026-01-11T09:00:00.000Z');
		expect(next('0 9 * * fri-mon', 'UTC', '2026-01-05T10:00:00Z')).toBe('2026-01-09T09:00:00.000Z');
		expect(next('*/15 * * * *', 'UTC', '2026-01-05T10:07:00Z')).toBe('2026-01-05T10:15:00.000Z');
		expect(next('0 0 13 * 5', 'UTC', '2026-01-05T10:00:00Z')).toBe('2026-02-13T00:00:00.000Z');
	});
	it('says nothing about an expression or a zone it cannot read', () => {
		expect(next('nope', 'UTC', '2026-01-05T10:00:00Z')).toBeNull();
		expect(next('0 9 last * *', 'UTC', '2026-01-05T10:00:00Z')).toBeNull();
		expect(next('0 9 * * *', 'Nowhere/Land', '2026-01-05T10:00:00Z')).toBeNull();
	});
});

describe('whenText', () => {
	it('names the day as the chosen time zone has it', () => {
		const run = at('2026-01-06T02:00:00Z'), now = at('2026-01-05T20:00:00Z');
		expect(whenText(run, now, 'UTC')).toMatch(/^tomorrow at 2:00/);
		expect(whenText(run, now, 'America/New_York')).toMatch(/^today at 9:00/);
		expect(whenText(at('2026-01-09T12:00:00Z'), now, 'UTC')).toMatch(/^Friday at 12:00/);
	});
});

describe('automationStanding', () => {
	const make = (over: Partial<Automation>): Automation => ({
		trigger_type: 'cron', trigger_config: { expression: '0 9 * * *' }, triggers: null, is_enabled: true, status: 'idle', last_error: null, ...over
	} as Automation);
	it('leads with what failed, then what runs now and what runs next', () => {
		const now = at('2026-01-05T08:00:00Z');
		const all = {
			off: make({ is_enabled: false, last_error: 'Its agent was removed.' }),
			later: make({ trigger_config: { expression: '0 12 * * *' } }),
			every: make({ trigger_type: 'interval', trigger_config: { seconds: 7200 } }),
			soon: make({}),
			failed: make({ status: 'error', last_error: 'No disk space' }),
			running: make({ status: 'running' })
		};
		const said = Object.entries(all).map(([name, a]) => ({ name, ...automationStanding(a, now) })).sort(byStanding);
		expect(said.map((s) => s.name)).toEqual(['failed', 'running', 'soon', 'later', 'every', 'off']);
		expect(said[0]).toMatchObject({ mark: 'failed', note: 'Failed. No disk space', strong: true });
		expect(said[2].note).toMatch(/^Next today at /);
		expect(said[4].note).toBe('Every 2 hours');
		expect(said[5].note).toBe('Off. Its agent was removed.');
	});
});
