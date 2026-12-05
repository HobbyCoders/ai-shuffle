/**
 * floatingMenu: menus that must escape their trigger's stacking context and
 * clipping (the new-session agent card's agent and "Runs on" menus, #371).
 */
import { afterEach, describe, expect, it } from 'vitest';
import { computeFloatingPosition, floatingMenu, FLOATING_MENU_Z } from './floating-menu';

const view = { width: 1440, height: 900 };
const rect = (top: number, left: number, width = 120, height = 32) => ({ top, left, bottom: top + height, right: left + width });

describe('computeFloatingPosition', () => {
	it('flips above when the space below is short and above is roomier', () => {
		const pos = computeFloatingPosition(rect(700, 200), { width: 280, height: 400 }, view);
		expect(pos.placement).toBe('top');
		expect(pos.top).toBe(700 - 6 - 400);
		expect(pos.maxHeight).toBe(700 - 6 - 8);
	});

	it('keeps a kept side above while the list shrinks to fit below (a filtered picker)', () => {
		const shrunk = { width: 280, height: 120 };
		expect(computeFloatingPosition(rect(700, 200), shrunk, view).placement).toBe('bottom');
		const kept = computeFloatingPosition(rect(700, 200), shrunk, view, { placement: 'top' });
		expect(kept).toMatchObject({ placement: 'top', top: 700 - 6 - 120 });
	});
});

describe('floatingMenu action', () => {
	afterEach(() => { document.body.innerHTML = ''; });

	it('moves the menu to <body>, fixes it above the page, and removes it on destroy', () => {
		const card = document.createElement('section');
		card.style.isolation = 'isolate';
		const trigger = document.createElement('button');
		const menu = document.createElement('div');
		card.append(trigger, menu);
		document.body.append(card);

		const action = floatingMenu(menu, { anchor: trigger });
		expect(menu.parentElement).toBe(document.body);
		expect(menu.style.position).toBe('fixed');
		expect(menu.style.zIndex).toBe(String(FLOATING_MENU_Z));
		expect(menu.dataset.placement).toBe('bottom');

		action.destroy();
		expect(menu.isConnected).toBe(false);
	});
});
