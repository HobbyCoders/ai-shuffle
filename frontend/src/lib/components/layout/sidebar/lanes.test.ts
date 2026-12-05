import { describe, expect, it } from 'vitest';
import { byStart, holdLanes, placeRows, type Lane } from './lanes';

interface Row { session: { id: string }; started: number; lane: Lane; wake?: number }
const row = (id: string, started: number, lane: Lane, wake?: number): Row => ({ session: { id }, started, lane, wake });
const ids = (rows: Row[]) => rows.map((r) => r.session.id);
const place = (rows: Row[], held: string[] = [], shown?: Map<string, Lane>) =>
	placeRows(rows, { laneOf: (r) => r.lane, snoozeUntil: (r) => r.wake ?? null, held: new Set(held), shown });

describe('byStart', () => {
	it('orders by start time, oldest first, and ties by id', () => {
		const rows = [row('c', 2, 'active'), row('b', 1, 'active'), row('a', 1, 'active')];
		expect(ids([...rows].sort(byStart))).toEqual(['a', 'b', 'c']);
	});
});

describe('placeRows', () => {
	it('splits rows into lanes, in start order for Needs you and Active and wake order for Snoozed', () => {
		const out = place([
			row('late', 3, 'active'),
			row('early', 1, 'active'),
			row('ask2', 4, 'needs'),
			row('ask1', 2, 'needs'),
			row('nap-long', 0, 'snoozed', 500),
			row('nap-short', 9, 'snoozed', 100),
			row('done-new', 8, 'settled'),
			row('done-old', 1, 'settled')
		]);
		expect(ids(out.needs)).toEqual(['ask1', 'ask2']);
		expect(ids(out.active)).toEqual(['early', 'late']);
		expect(ids(out.snoozed)).toEqual(['nap-short', 'nap-long']);
		// Settled keeps the caller's order (history by last activity).
		expect(ids(out.settled)).toEqual(['done-new', 'done-old']);
	});

	it('places a row it has not shown before where it belongs, held or not', () => {
		const out = place([row('a', 1, 'needs')], ['a'], new Map());
		expect(ids(out.needs)).toEqual(['a']);
		expect(out.shown.get('a')).toBe('needs');
	});

	it('keeps a held row in the lane it was shown in between Needs you and Active, both ways', () => {
		const first = place([row('a', 1, 'active'), row('b', 2, 'needs')]);
		const second = place([row('a', 1, 'needs'), row('b', 2, 'active')], ['a', 'b'], first.shown);
		expect(ids(second.active)).toEqual(['a']);
		expect(ids(second.needs)).toEqual(['b']);
		// Still held next time round: the memory carries over.
		const third = place([row('a', 1, 'needs'), row('b', 2, 'active')], ['a', 'b'], second.shown);
		expect(ids(third.active)).toEqual(['a']);
	});

	it('moves the row once it is no longer held', () => {
		const first = place([row('a', 1, 'active')]);
		const held = place([row('a', 1, 'needs')], ['a'], first.shown);
		const left = place([row('a', 1, 'needs')], [], held.shown);
		expect(ids(held.active)).toEqual(['a']);
		expect(ids(left.needs)).toEqual(['a']);
	});

	it('never holds a settle, snooze or wake: those are the user moving the row', () => {
		const first = place([row('a', 1, 'active'), row('b', 2, 'needs'), row('c', 3, 'snoozed', 5), row('d', 4, 'settled')]);
		const next = place(
			[row('a', 1, 'settled'), row('b', 2, 'snoozed', 9), row('c', 3, 'active'), row('d', 4, 'active')],
			['a', 'b', 'c', 'd'],
			first.shown
		);
		expect(ids(next.settled)).toEqual(['a']);
		expect(ids(next.snoozed)).toEqual(['b']);
		expect(ids(next.active)).toEqual(['c', 'd']);
	});

	it('does not hold a row in a lane it was never on screen in', () => {
		// The open chat loads while Active is folded, then its turn fails.
		const folded = (_id: string, lane: Lane) => lane !== 'active';
		const first = placeRows([row('a', 1, 'active')], { laneOf: (r) => r.lane, snoozeUntil: () => null, held: new Set(['a']), visible: folded });
		expect(first.shown.has('a')).toBe(false);
		const failed = placeRows([row('a', 1, 'needs')], { laneOf: (r) => r.lane, snoozeUntil: () => null, held: new Set(['a']), shown: first.shown, visible: folded });
		expect(ids(failed.needs)).toEqual(['a']);
	});

	it('lets a held row go once its lane is folded', () => {
		const first = place([row('a', 1, 'active')]);
		const out = placeRows([row('a', 1, 'needs')], {
			laneOf: (r) => r.lane,
			snoozeUntil: () => null,
			held: new Set(['a']),
			shown: first.shown,
			visible: (_id, lane) => lane !== 'active'
		});
		expect(ids(out.needs)).toEqual(['a']);
	});

	it('forgets rows that are gone', () => {
		const first = place([row('a', 1, 'active'), row('b', 2, 'active')]);
		const next = place([row('b', 2, 'active')], [], first.shown);
		expect([...next.shown.keys()]).toEqual(['b']);
	});
});

describe('holdLanes', () => {
	it('only holds rows it is told are held', () => {
		const out = holdLanes(
			new Map<string, Lane>([['a', 'needs'], ['b', 'needs']]),
			new Set(['a']),
			new Map<string, Lane>([['a', 'active'], ['b', 'active']])
		);
		expect(out.get('a')).toBe('active');
		expect(out.get('b')).toBe('needs');
	});
});
