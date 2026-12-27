/**
 * A double tap on a phone sheet's or dialog's button must not reach the page
 * under it: the close takes taps away for a moment, and only taps.
 */
import { cleanup, render, screen } from '@testing-library/svelte';
import { createRawSnippet } from 'svelte';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { platform } from '$lib/stores/platform.svelte';
import ConfirmDialog from './ConfirmDialog.svelte';
import PhoneSheet from './PhoneSheet.svelte';
import { shieldTaps, TAP_SHIELD_MS } from './tap-shield';

const children = createRawSnippet(() => ({ render: () => '<button type="button">Save</button>' }));

/** What the page under a sheet hears. */
let under: HTMLButtonElement;
let heard: string[];

const press = (pointerType: string, x = 100, y = 100) => {
	const event = new MouseEvent('pointerdown', { bubbles: true, cancelable: true, clientX: x, clientY: y });
	Object.defineProperty(event, 'pointerType', { value: pointerType });
	under.dispatchEvent(event);
};
/** The events a tap (or a mouse click) sends once it lifts. */
const lift = (detail = 1) => {
	for (const type of ['mousedown', 'click']) under.dispatchEvent(new MouseEvent(type, { bubbles: true, cancelable: true, detail }));
};
/** Tap the page under the sheet; true when it was pressed or focused. */
function tap(pointerType = 'touch', x = 100, y = 100) {
	heard = [];
	press(pointerType, x, y);
	lift();
	return heard.includes('mousedown') || heard.includes('click');
}

beforeEach(() => {
	platform.set('mobile');
	vi.useFakeTimers();
	under = document.body.appendChild(document.createElement('button'));
	for (const type of ['pointerdown', 'pointermove', 'mousedown', 'click']) under.addEventListener(type, () => heard.push(type));
	heard = [];
});
afterEach(() => {
	cleanup();
	vi.runAllTimers();
	vi.useRealTimers();
	vi.unstubAllGlobals();
	platform.set('desktop');
	document.body.innerHTML = '';
});

describe('tap shield', () => {
	it.each([['', false], [' with reduced motion', true]])('takes the second tap of a double tap that closed a sheet, then lets taps through%s', async (_name, reduced) => {
		vi.stubGlobal('matchMedia', (query: string) => ({ matches: reduced && query.includes('reduced-motion') }));
		const view = render(PhoneSheet, { open: true, title: 'Chat actions', marker: 'shieldSheet', onClose: vi.fn(), children });
		expect(tap()).toBe(true);
		await view.rerender({ open: false });
		expect(tap()).toBe(false);
		// The slowest double tap.
		await vi.advanceTimersByTimeAsync(300);
		expect(tap()).toBe(false);
		await vi.advanceTimersByTimeAsync(TAP_SHIELD_MS - 300);
		expect(tap()).toBe(true);
		expect(document.querySelector('.phone-sheet-layer')).toBeNull();
	});

	it('takes it when a dialog closes too, and never on the web', async () => {
		const props = { open: true, message: 'Delete the chat?', onConfirm: vi.fn(), onCancel: vi.fn() };
		const view = render(ConfirmDialog, { props });
		tap();
		await view.rerender({ ...props, open: false });
		expect(screen.queryByRole('dialog')).toBeNull();
		expect(tap()).toBe(false);
		await vi.advanceTimersByTimeAsync(TAP_SHIELD_MS);
		expect(tap()).toBe(true);

		platform.set('desktop');
		await view.rerender({ ...props, open: true });
		await view.rerender({ ...props, open: false });
		expect(tap()).toBe(true);
	});

	it('takes only a touch\'s tap: a swipe, a mouse and a click from the keyboard or a screen reader work', () => {
		tap();
		shieldTaps();
		heard = [];
		press('touch');
		under.dispatchEvent(new MouseEvent('pointermove', { bubbles: true }));
		expect(heard).toEqual(['pointerdown', 'pointermove']);
		under.click();
		expect(heard).toContain('click');
		expect(tap('mouse')).toBe(true);
	});

	it('takes only a tap where the closing one was: another control works at once', () => {
		tap();
		shieldTaps();
		expect(tap('touch', 100, 180)).toBe(true);
		expect(tap('touch', 120, 90)).toBe(false);
	});

	it('takes nothing after a close no touch made', async () => {
		tap();
		await vi.advanceTimersByTimeAsync(1500);
		shieldTaps();
		expect(tap()).toBe(true);
	});

	it('takes a tap on what an answer put under the finger, however long the answer took', async () => {
		tap();
		await vi.advanceTimersByTimeAsync(2500);
		shieldTaps(true);
		expect(tap('touch', 100, 180)).toBe(true);
		tap();
		await vi.advanceTimersByTimeAsync(2500);
		shieldTaps(true);
		expect(tap()).toBe(false);
	});

	it('takes a tap pressed in time but lifted late, and a second close starts the moment again', async () => {
		tap();
		shieldTaps();
		await vi.advanceTimersByTimeAsync(TAP_SHIELD_MS - 20);
		press('touch');
		await vi.advanceTimersByTimeAsync(60);
		heard = [];
		lift();
		expect(heard).toEqual([]);

		shieldTaps();
		await vi.advanceTimersByTimeAsync(TAP_SHIELD_MS - 50);
		shieldTaps();
		await vi.advanceTimersByTimeAsync(100);
		expect(tap()).toBe(false);
	});
});
