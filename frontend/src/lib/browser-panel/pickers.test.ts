import { describe, expect, it } from 'vitest';
import {
	edgeChoice,
	isBrowserChoices,
	moveChoice,
	opensPicker,
	type BrowserChoice,
} from './pickers';
const opts = (...labels: (string | [string, boolean])[]): BrowserChoice[] =>
	labels.map((l) => (typeof l === 'string' ? { label: l, disabled: false } : { label: l[0], disabled: l[1] }));

describe('picker kinds', () => {
	it('opens a select from Space, Enter, F4 and Alt+arrows, a date only from F4 and Alt+arrows', () => {
		const key = (key: string, altKey = false) => ({ key, altKey, ctrlKey: false, metaKey: false });
		for (const k of [key(' '), key('Enter'), key('F4'), key('ArrowDown', true), key('ArrowUp', true)])
			expect(opensPicker('select', k)).toBe(true);
		expect(opensPicker('select', key('ArrowDown'))).toBe(false); // changes the value in the page itself
		expect(opensPicker('date', key(' '))).toBe(false);
		expect(opensPicker('date', key('F4'))).toBe(true);
		expect(opensPicker('time', key('ArrowDown', true))).toBe(true);
		expect(opensPicker('select', { key: ' ', altKey: false, ctrlKey: true, metaKey: false })).toBe(false);
	});
});

describe('select options', () => {
	it('validates option lists from the wire', () => {
		expect(isBrowserChoices({ selected: 0, groups: ['G'], options: [{ label: 'A', disabled: false, group: 0 }] })).toBe(true);
		expect(isBrowserChoices({ selected: -1, groups: [], options: [] })).toBe(true);
		expect(isBrowserChoices({ selected: 1, groups: [], options: [{ label: 'A', disabled: false }] })).toBe(false);
		expect(isBrowserChoices({ selected: 0, groups: [], options: [{ label: 'A', disabled: false, group: 0 }] })).toBe(false);
		expect(isBrowserChoices({ selected: 0, groups: [], options: [{ label: 3, disabled: false }] })).toBe(false);
		expect(isBrowserChoices(null)).toBe(false);
	});

	it('moves past disabled options and stops at the ends', () => {
		const list = opts(['Off', true], 'A', ['Off', true], 'B', 'C', ['Off', true]);
		expect(moveChoice(list, 1, 1)).toBe(3);
		expect(moveChoice(list, 3, -1)).toBe(1);
		expect(moveChoice(list, 1, -1)).toBe(1);
		expect(moveChoice(list, 4, 1)).toBe(4);
		expect(moveChoice(list, -1, 1)).toBe(1); // nothing active yet: first enabled
		expect(moveChoice(list, 1, 10)).toBe(4); // a page jump lands on the last enabled
		expect(moveChoice(list, 4, -10)).toBe(1);
		expect(edgeChoice(list, 'first')).toBe(1);
		expect(edgeChoice(list, 'last')).toBe(4);
		expect(edgeChoice(opts(['x', true]), 'first')).toBe(-1);
	});
});
