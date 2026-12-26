import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { FLICK_MS, slideToPlace } from './menu-slide';

/** The menu button at the bottom, one place above it, and a finger that holds or flicks. */
let button: HTMLButtonElement, place: HTMLButtonElement;
let clock = 0, step = 0;
let action: ReturnType<typeof slideToPlace>;
const open = vi.fn(), close = vi.fn(), chosen = vi.fn();

/** `finger` does it at x, y; `fingers` are on the glass, unless it lifts. */
function touch(type: string, x: number, y: number, { fingers = 1, finger = 0, cancelable = true, on = button as HTMLElement } = {}) {
	const event = new Event(type, { bubbles: true, cancelable }) as TouchEvent;
	const lifted = type === 'touchend' || type === 'touchcancel';
	const all = Array.from({ length: fingers }, (_, i) => ({ identifier: i, clientX: x, clientY: y }));
	Object.defineProperty(event, 'touches', { value: lifted ? all.filter((t) => t.identifier !== finger) : all });
	Object.defineProperty(event, 'changedTouches', { value: [all[finger]] });
	Object.defineProperty(event, 'timeStamp', { value: (clock += step) });
	on.dispatchEvent(event);
	return event;
}
function slide(points: [number, number][], end = 'touchend') {
	touch('touchstart', 30, 800);
	for (const [x, y] of points) touch('touchmove', x, y);
	return touch(end, ...points[points.length - 1]);
}
const UP: [number, number][] = [[32, 770], [40, 700], [60, 600]];

beforeEach(() => {
	document.body.innerHTML = '<button id="menu"></button><button id="place" data-slide-to="notes"><span></span></button>';
	button = document.querySelector('#menu')!;
	place = document.querySelector('#place')!;
	place.addEventListener('click', chosen);
	// The place is what is under the finger above y=650.
	document.elementFromPoint = (_x, y) => (y < 650 ? place.firstElementChild : document.body);
	clock = 0;
	step = FLICK_MS;
	for (const spy of [open, close, chosen]) spy.mockReset();
	action = slideToPlace(button, { open, close });
});
afterEach(() => action.destroy());

describe('press, slide, let go', () => {
	it('opens under the finger, marks the place, and letting go chooses it without a second click', () => {
		touch('touchstart', 30, 800);
		for (const [x, y] of UP) touch('touchmove', x, y);
		expect(open).toHaveBeenCalledOnce();
		expect(place.hasAttribute('data-under')).toBe(true);
		expect(touch('touchend', 60, 600).defaultPrevented).toBe(true);
		expect(chosen).toHaveBeenCalledOnce();
		expect(place.hasAttribute('data-under')).toBe(false);
		expect(close).not.toHaveBeenCalled();
	});

	it('closes the menu when let go elsewhere, or when Android takes the touch', () => {
		slide([[32, 770], [40, 700]]);
		expect(close).toHaveBeenCalledTimes(1);
		slide(UP, 'touchcancel');
		expect(close).toHaveBeenCalledTimes(2);
		expect(chosen).not.toHaveBeenCalled();
	});

	it('leaves the menu open after a flick: nobody has read it yet', () => {
		step = 10;
		slide(UP);
		expect(open).toHaveBeenCalledOnce();
		expect(chosen).not.toHaveBeenCalled();
		expect(close).not.toHaveBeenCalled();
	});

	it('is not a tap, a sideways or downward move, or a scroll the browser owns', () => {
		expect(slide([[33, 797]]).defaultPrevented).toBe(false);
		slide([[90, 795], [200, 600]]);
		slide([[30, 830], [30, 600]]);
		touch('touchstart', 30, 800);
		touch('touchmove', 30, 700, { cancelable: false });
		touch('touchend', 0, 0);
		expect(open).not.toHaveBeenCalled();
	});

	it('takes the shallow way to the far column', () => {
		touch('touchstart', 352, 805);
		touch('touchmove', 325, 797.5);
		expect(open).toHaveBeenCalledOnce();
	});

	it('shows no focus ring until a key is pressed', () => {
		slide(UP);
		expect(document.documentElement.hasAttribute('data-menu-slide')).toBe(true);
		window.dispatchEvent(new KeyboardEvent('keydown', { key: 'Tab' }));
		expect(document.documentElement.hasAttribute('data-menu-slide')).toBe(false);
	});

	it('goes by where the finger is let go, also when the sheet came up under it while it held still', () => {
		const sheetUp = document.elementFromPoint;
		document.elementFromPoint = () => document.body;
		touch('touchstart', 30, 800);
		for (const [x, y] of UP) touch('touchmove', x, y);
		document.elementFromPoint = sheetUp;
		touch('touchend', 60, 600);
		expect(chosen).toHaveBeenCalledOnce();
		// And off the place again: nothing was chosen, whatever it passed.
		touch('touchstart', 30, 800);
		for (const [x, y] of UP) touch('touchmove', x, y);
		touch('touchend', 60, 780);
		expect(chosen).toHaveBeenCalledOnce();
		expect(close).toHaveBeenCalledOnce();
	});

	it('gives up on a second finger, wherever it lands', () => {
		for (const on of [button, place]) {
			close.mockReset();
			touch('touchstart', 30, 800);
			for (const [x, y] of UP) touch('touchmove', x, y);
			touch('touchstart', 60, 600, { fingers: 2, finger: 1, on });
			expect(close).toHaveBeenCalledOnce();
			touch('touchend', 60, 600, { fingers: 2 });
			touch('touchend', 60, 600);
		}
		expect(chosen).not.toHaveBeenCalled();
	});
});
