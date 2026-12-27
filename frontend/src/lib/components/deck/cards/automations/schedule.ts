/**
 * How an automation stands and when it runs next, from what the worker reports.
 * The worker sends no next run time, so a schedule's is worked out here with the
 * worker's own rules (app/core/automation_manager.py): crontab weekdays, every
 * field must match, times in the trigger's zone, UTC when it has none. An
 * interval counts from when the worker last started, which nobody reports, so
 * it only says how often.
 */
import type { Automation, TriggerItem } from '$lib/api/automations';
import type { LineState } from '$lib/components/ui/StateLine.svelte';
import { timezonePreference } from '$lib/stores/timezonePreference.svelte';

const MONTHS = ['jan', 'feb', 'mar', 'apr', 'may', 'jun', 'jul', 'aug', 'sep', 'oct', 'nov', 'dec'];
const DAYS = ['sun', 'mon', 'tue', 'wed', 'thu', 'fri', 'sat'];
const DAY = 86_400_000;

/** The values a cron field allows, or null for one this does not read. */
function values(field: string, min: number, max: number, names: string[] = []): Set<number> | null {
	const read = (token: string) => {
		if (/^\d+$/.test(token)) return Number(token);
		const at = names.indexOf(token.toLowerCase().slice(0, 3));
		return at < 0 ? NaN : at + min;
	};
	const out = new Set<number>();
	for (const item of field.split(',')) {
		const [base, every] = item.split('/');
		const step = every === undefined ? 1 : Number(every);
		const [first, last] = base.split('-');
		const from = base === '*' ? min : read(first);
		let to = base === '*' ? max : last !== undefined ? read(last) : every !== undefined ? max : from;
		if (names === DAYS && to < from) to += 7;
		if (!(from >= min && to >= from && step > 0 && Number.isInteger(step)) || (names !== DAYS && to > max)) return null;
		for (let n = from; n <= to; n += step) out.add(names === DAYS ? n % 7 : n);
	}
	return out;
}

/** The moment a clock in `zone` shows this wall time; null in the hour a clock change skips. */
function instant(wall: number, zone: string): number | null {
	const shown = (at: number) => {
		const parts = new Intl.DateTimeFormat('en-US', {
			timeZone: zone, hourCycle: 'h23', year: 'numeric', month: 'numeric', day: 'numeric', hour: 'numeric', minute: 'numeric'
		}).formatToParts(at);
		const get = (type: string) => Number(parts.find((p) => p.type === type)?.value);
		return Date.UTC(get('year'), get('month') - 1, get('day'), get('hour'), get('minute'));
	};
	let at = wall - (shown(wall) - wall);
	at -= shown(at) - wall;
	return shown(at) === wall ? at : null;
}

/** The first run of a five-field cron expression after `now`; null when it has none within a year or cannot be read. */
export function nextCronRun(expression: string, zone: string, now: number): number | null {
	const fields = expression.trim().split(/\s+/);
	if (fields.length !== 5) return null;
	const minutes = values(fields[0], 0, 59), hours = values(fields[1], 0, 23), dates = values(fields[2], 1, 31);
	const months = values(fields[3], 1, 12, MONTHS), days = values(fields[4], 0, 7, DAYS);
	if (!minutes || !hours || !dates || !months || !days) return null;
	try {
		const today = Math.floor(now / DAY) * DAY - DAY;
		for (let d = 0; d <= 367; d += 1) {
			const day = new Date(today + d * DAY);
			if (!months.has(day.getUTCMonth() + 1) || !dates.has(day.getUTCDate()) || !days.has(day.getUTCDay())) continue;
			for (const h of [...hours].sort((a, b) => a - b)) {
				for (const m of [...minutes].sort((a, b) => a - b)) {
					const wall = day.getTime() + h * 3_600_000 + m * 60_000;
					// No clock runs more than 14 hours from UTC: skip what is surely past.
					if (wall < now - DAY * 0.75) continue;
					const at = instant(wall, zone);
					if (at !== null && at > now) return at;
				}
			}
		}
	} catch {
		// A zone this browser does not know.
	}
	return null;
}

const triggersOf = (a: Automation): TriggerItem[] => a.triggers?.length ? a.triggers : [{ type: a.trigger_type, config: a.trigger_config ?? {} }];

/** When an automation that is on runs next by its schedule; null when no schedule says. */
export function nextRun(a: Automation, now: number): number | null {
	if (!a.is_enabled || a.status === 'paused') return null;
	const times = triggersOf(a)
		.filter((t) => t.type === 'cron')
		.map((t) => nextCronRun(t.config.expression ?? '', t.config.timezone ?? 'UTC', now))
		.filter((at) => at !== null);
	return times.length ? Math.min(...times) : null;
}

/** "today at 9:00 AM", "tomorrow at …", "Friday at …", "Jan 3 at …", in the time zone the app is set to. */
export function whenText(at: number, now: number, timeZone = timezonePreference.resolveTimezone()): string {
	// 'en-CA' writes a day as 2026-01-05, which reads back as that day in UTC.
	const day = (ms: number) => Date.parse(new Date(ms).toLocaleDateString('en-CA', { timeZone }));
	const time = new Date(at).toLocaleTimeString(undefined, { timeZone, hour: 'numeric', minute: '2-digit' });
	const ahead = Math.round((day(at) - day(now)) / DAY);
	const date = ahead === 0 ? 'today' : ahead === 1 ? 'tomorrow'
		: new Date(at).toLocaleDateString(undefined, ahead < 7 ? { timeZone, weekday: 'long' } : { timeZone, month: 'short', day: 'numeric' });
	return `${date} at ${time}`;
}

function howOften(seconds: number): string {
	for (const [size, one, many] of [[86_400, 'day', 'days'], [3600, 'hour', 'hours'], [60, 'minute', 'minutes']] as const) {
		if (seconds >= size && seconds % size === 0) return seconds === size ? `Every ${one}` : `Every ${seconds / size} ${many}`;
	}
	return `Every ${seconds} seconds`;
}

export interface AutomationStanding {
	mark: LineState;
	note: string;
	/** The note is something to look at. */
	strong: boolean;
	/** What failed comes first, then what runs now, what runs next, the rest, and what is off. */
	order: [rank: number, at: number];
}

export function automationStanding(a: Automation, now: number): AutomationStanding {
	const off = a.status === 'paused' ? 'Paused' : a.is_enabled ? '' : 'Off';
	if (off) return { mark: 'done', note: a.last_error ? `${off}. ${a.last_error}` : off, strong: false, order: [4, 0] };
	if (a.status === 'running') return { mark: 'working', note: 'Running now', strong: false, order: [1, 0] };
	if (a.status === 'error' || a.last_error) {
		return { mark: 'failed', note: a.last_error ? `Failed. ${a.last_error}` : 'Its last run failed', strong: true, order: [0, 0] };
	}
	const next = nextRun(a, now);
	if (next !== null) return { mark: 'done', note: `Next ${whenText(next, now)}`, strong: false, order: [2, next] };
	const first = triggersOf(a)[0];
	const note = first.type === 'interval' ? howOften(Number(first.config.seconds) || 3600)
		: first.type === 'webhook' ? 'When its webhook is called'
		: first.type === 'cron' ? 'On a schedule' : 'When its event happens';
	return { mark: 'done', note, strong: false, order: [3, 0] };
}

export const byStanding = (a: AutomationStanding, b: AutomationStanding) => a.order[0] - b.order[0] || a.order[1] - b.order[1];
