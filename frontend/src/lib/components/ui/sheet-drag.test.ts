import { afterEach, describe, expect, it } from 'vitest';
import {
	DISMISS_DISTANCE,
	DRAG_SLOP,
	MORE_DISTANCE,
	canStartSheetDrag,
	canSwipeUp,
	moveMoreSwipe,
	moveSheetDrag,
	sheetDragDismisses,
	startSheetDrag,
	type MoreSwipe
} from './sheet-drag';

const p = (y: number, time: number, x = 0) => ({ x, y, time });

describe('sheet drag gesture', () => {
	it('waits inside the slop, then drags downward with the finger', () => {
		const drag = startSheetDrag(p(100, 0));
		expect(moveSheetDrag(drag, p(100 + DRAG_SLOP, 10))).toBe('pending');
		expect(moveSheetDrag(drag, p(130, 30))).toBe('drag');
		expect(drag.offset).toBe(30);
		moveSheetDrag(drag, p(90, 60));
		expect(drag.offset).toBe(0);
	});

	it('gives an upward or sideways move to the page', () => {
		const up = startSheetDrag(p(100, 0));
		expect(moveSheetDrag(up, p(80, 20))).toBe('scroll');
		expect(moveSheetDrag(up, p(200, 40))).toBe('scroll');
		const side = startSheetDrag(p(100, 0));
		expect(moveSheetDrag(side, p(112, 20, 30))).toBe('scroll');
	});

	it('never drags from an ineligible start', () => {
		const drag = startSheetDrag(p(100, 0), false);
		expect(moveSheetDrag(drag, p(200, 50))).toBe('scroll');
		expect(sheetDragDismisses(drag, 60)).toBe(false);
	});

	it('closes past the distance, springs back short of it', () => {
		const far = startSheetDrag(p(0, 0));
		moveSheetDrag(far, p(40, 400));
		moveSheetDrag(far, p(DISMISS_DISTANCE + 5, 800));
		expect(sheetDragDismisses(far, 810)).toBe(true);

		const short = startSheetDrag(p(0, 0));
		moveSheetDrag(short, p(30, 400));
		moveSheetDrag(short, p(50, 800));
		expect(sheetDragDismisses(short, 810)).toBe(false);
	});

	it('closes on a fast downward flick from a short pull', () => {
		const flick = startSheetDrag(p(0, 0));
		moveSheetDrag(flick, p(12, 8));
		moveSheetDrag(flick, p(30, 16));
		moveSheetDrag(flick, p(45, 24));
		expect(flick.velocity).toBeGreaterThan(0.5);
		expect(sheetDragDismisses(flick, 30)).toBe(true);
	});

	it('does not close when the finger stopped or turned back before letting go', () => {
		const slow = startSheetDrag(p(0, 0));
		moveSheetDrag(slow, p(30, 10));
		moveSheetDrag(slow, p(50, 20));
		moveSheetDrag(slow, p(48, 400));
		moveSheetDrag(slow, p(44, 450));
		expect(sheetDragDismisses(slow, 460)).toBe(false);
	});

	it('a tap is never a dismissal', () => {
		const tap = startSheetDrag(p(0, 0));
		moveSheetDrag(tap, p(3, 5));
		expect(tap.mode).toBe('pending');
		expect(sheetDragDismisses(tap, 10)).toBe(false);
	});
});

describe('the swipe that opens and closes More', () => {
	const swipe = (up: boolean, down: boolean): MoreSwipe => ({ start: p(100, 0), up, down, mode: 'pending', done: false });

	it('opens on the way up, once, and closes on the way down', () => {
		const up = swipe(true, false);
		expect(moveMoreSwipe(up, p(100 - DRAG_SLOP, 10))).toBe(false);
		expect(up.mode).toBe('pending');
		expect(moveMoreSwipe(up, p(100 - DRAG_SLOP - 2, 20))).toBe(false);
		expect(up.mode).toBe('more');
		expect(moveMoreSwipe(up, p(100 - MORE_DISTANCE, 30))).toBe(true);
		expect(moveMoreSwipe(up, p(20, 40))).toBe(false);

		const down = swipe(false, true);
		expect(moveMoreSwipe(down, p(100 + MORE_DISTANCE, 20))).toBe(true);
		expect(down.mode).toBe('less');
	});

	it('leaves a direction with nothing to do, and a sideways move, to the page', () => {
		for (const to of [p(40, 20), p(110, 20, 60)]) {
			const none = swipe(false, true);
			expect(moveMoreSwipe(none, to)).toBe(false);
			expect(none.mode).toBe('none');
			expect(moveMoreSwipe(none, p(300, 40))).toBe(false);
		}
	});
});

describe('canStartSheetDrag', () => {
	afterEach(() => {
		document.body.innerHTML = '';
	});

	function sheet() {
		document.body.innerHTML = `
			<div id="sheet"><header id="head"><h2 id="title">Title</h2></header>
				<div id="list"><button id="row">row</button></div>
				<input id="field" /></div>
			<p id="outside">x</p>`;
		return document.getElementById('sheet')!;
	}

	function scrolled(id: string, top: number) {
		Object.defineProperty(document.getElementById(id)!, 'scrollTop', { configurable: true, value: top });
	}

	it('starts from the header and from a list at its top', () => {
		const s = sheet();
		expect(canStartSheetDrag(document.getElementById('title'), s)).toBe(true);
		expect(canStartSheetDrag(document.getElementById('row'), s)).toBe(true);
	});

	it('leaves a scrolled sheet to scroll, and never starts from a field or outside', () => {
		const s = sheet();
		expect(canStartSheetDrag(document.getElementById('field'), s)).toBe(false);
		expect(canStartSheetDrag(document.getElementById('outside'), s)).toBe(false);
		scrolled('sheet', 12);
		expect(canStartSheetDrag(document.getElementById('title'), s)).toBe(false);
	});

	it('an upward swipe waits for a list under the finger to reach its end', () => {
		const s = sheet();
		const list = document.getElementById('list')!;
		const row = document.getElementById('row');
		expect(canSwipeUp(row, s)).toBe(true);
		expect(canSwipeUp(document.getElementById('field'), s)).toBe(false);
		list.style.overflowY = 'auto';
		Object.defineProperty(list, 'scrollHeight', { configurable: true, value: 500 });
		Object.defineProperty(list, 'clientHeight', { configurable: true, value: 200 });
		expect(canSwipeUp(row, s)).toBe(false);
		scrolled('list', 300);
		expect(canSwipeUp(row, s)).toBe(true);
	});
});
