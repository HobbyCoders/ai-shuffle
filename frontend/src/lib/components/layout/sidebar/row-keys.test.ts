import { beforeEach, describe, expect, it } from 'vitest';
import { rowKeyTarget } from './row-keys';

/** A list shaped like the sidebar's: frames holding a row and its controls. */
function build(): HTMLElement {
	const list = document.createElement('div');
	list.innerHTML = `
		<div data-session-card="a"><div class="scard" tabindex="0">A</div><button class="row-action">Settle</button><button class="row-action">Snooze</button></div>
		<div data-session-card="b"><div class="scard" tabindex="-1">B<button class="pr-chip">1 PR</button></div><button class="row-action" disabled>Settle</button><button class="row-action">Snooze</button></div>
		<div data-session-card="c"><div class="scard" tabindex="-1">C</div><div class="menu"><button>Inside a menu</button></div></div>`;
	document.body.append(list);
	return list;
}

let list: HTMLElement;
const row = (id: string) => list.querySelector<HTMLElement>(`[data-session-card="${id}"] > .scard`)!;
const actions = (id: string) => [...list.querySelectorAll<HTMLElement>(`[data-session-card="${id}"] .row-action`)];

beforeEach(() => {
	document.body.innerHTML = '';
	list = build();
});

describe('rowKeyTarget', () => {
	it('moves Down and Up between rows, stopping at the ends', () => {
		expect(rowKeyTarget(list, row('a'), 'ArrowDown')).toBe(row('b'));
		expect(rowKeyTarget(list, row('c'), 'ArrowDown')).toBe(row('c'));
		expect(rowKeyTarget(list, row('b'), 'ArrowUp')).toBe(row('a'));
		expect(rowKeyTarget(list, row('a'), 'ArrowUp')).toBe(row('a'));
	});

	it('goes to the first and last row with Home and End', () => {
		expect(rowKeyTarget(list, row('b'), 'Home')).toBe(row('a'));
		expect(rowKeyTarget(list, row('a'), 'End')).toBe(row('c'));
	});

	it('moves between rows from one of a row\'s actions too', () => {
		expect(rowKeyTarget(list, actions('a')[1], 'ArrowDown')).toBe(row('b'));
	});

	it('steps Right through the row\'s controls and Left back to the row', () => {
		expect(rowKeyTarget(list, row('a'), 'ArrowRight')).toBe(actions('a')[0]);
		expect(rowKeyTarget(list, actions('a')[0], 'ArrowRight')).toBe(actions('a')[1]);
		expect(rowKeyTarget(list, actions('a')[1], 'ArrowRight')).toBe(actions('a')[1]);
		expect(rowKeyTarget(list, actions('a')[1], 'ArrowLeft')).toBe(actions('a')[0]);
		expect(rowKeyTarget(list, actions('a')[0], 'ArrowLeft')).toBe(row('a'));
	});

	it('includes the PR chip and skips a disabled action', () => {
		const chip = list.querySelector<HTMLElement>('.pr-chip')!;
		expect(rowKeyTarget(list, row('b'), 'ArrowRight')).toBe(chip);
		expect(rowKeyTarget(list, chip, 'ArrowRight')).toBe(actions('b')[1]);
	});

	it('leaves other keys, and controls that are not the row\'s, alone', () => {
		expect(rowKeyTarget(list, row('a'), 'Enter')).toBeNull();
		expect(rowKeyTarget(list, list.querySelector<HTMLElement>('.menu button')!, 'ArrowDown')).toBeNull();
		expect(rowKeyTarget(list, list, 'ArrowDown')).toBeNull();
	});
});
