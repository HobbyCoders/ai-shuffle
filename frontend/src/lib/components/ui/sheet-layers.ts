/**
 * What a phone sheet gives the content inside it.
 *
 * Layers: something opened in place ("More") closes before the sheet does, on
 * Android Back and Escape. The sheet asks its top layer first.
 *
 * More: the menu on show says how to open and close what its "More" holds, so
 * the sheet's swipe can do what the button does.
 *
 * Growth: after a tap changes what the sheet shows, it springs from the height
 * it had to the height it needs, instead of jumping.
 */
import { getContext, setContext } from 'svelte';
import { growTo } from '$lib/motion/move';
import { canStartSheetDrag, canSwipeUp, moveMoreSwipe, type MoreSwipe } from './sheet-drag';

const KEY = Symbol('phone-sheet-layers');

export interface SheetMore {
	open(): boolean;
	set(open: boolean): void;
}

export interface SheetLayers {
	/** Put a layer on top; returns how to take it off again. */
	add(close: () => void): () => void;
	/** Close the top layer. False when there is none. */
	closeTop(): boolean;
	/** The menu on show has a More; returns how to take it back. */
	offerMore(more: SheetMore): () => void;
	more(): SheetMore | null;
}

export function provideSheetLayers(): SheetLayers {
	const layers: { close: () => void }[] = [];
	const mores: SheetMore[] = [];
	return setContext<SheetLayers>(KEY, {
		add(close) {
			const layer = { close };
			layers.push(layer);
			return () => {
				const at = layers.indexOf(layer);
				if (at >= 0) layers.splice(at, 1);
			};
		},
		closeTop() {
			const top = layers.at(-1);
			top?.close();
			return !!top;
		},
		offerMore(more) {
			mores.push(more);
			return () => {
				const at = mores.indexOf(more);
				if (at >= 0) mores.splice(at, 1);
			};
		},
		more: () => mores.at(-1) ?? null
	});
}

export function sheetLayers(): SheetLayers | undefined {
	return getContext<SheetLayers | undefined>(KEY);
}

/** Sent on the sheet just before a swipe changes what it shows. */
const SHEET_CHANGE = 'phonesheetchange';

/** Svelte action for the sheet element. */
export function growsWithContent(sheet: HTMLElement) {
	let running: Animation | null = null;
	let frame = 0;
	function follow() {
		if (typeof requestAnimationFrame !== 'function') return;
		// Mid-spring this is the height on screen, so a second tap carries on from there.
		const before = sheet.offsetHeight;
		cancelAnimationFrame(frame);
		frame = requestAnimationFrame(() => {
			running?.cancel();
			running = growTo(sheet, before);
		});
	}
	sheet.addEventListener('click', follow, true);
	sheet.addEventListener('keydown', follow, true);
	sheet.addEventListener(SHEET_CHANGE, follow);
	// Android Back changes the page without touching the sheet.
	window.addEventListener('popstate', follow);
	return {
		destroy() {
			cancelAnimationFrame(frame);
			sheet.removeEventListener('click', follow, true);
			sheet.removeEventListener('keydown', follow, true);
			sheet.removeEventListener(SHEET_CHANGE, follow);
			window.removeEventListener('popstate', follow);
		}
	};
}

/**
 * Svelte action for the sheet element: a swipe up anywhere on it opens the
 * menu's More, and one down over its content closes More again. Down on the
 * handle (`.phone-sheet-head`) is the sheet's own pull to close. Touch
 * listeners by hand: the move must be able to cancel the scroll.
 */
export function swipesForMore(sheet: HTMLElement, layers: Pick<SheetLayers, 'more'>) {
	let swipe: MoreSwipe | null = null;
	const point = (event: TouchEvent) => ({ x: event.touches[0].clientX, y: event.touches[0].clientY, time: event.timeStamp });
	const start = (event: TouchEvent) => {
		const more = layers.more();
		swipe = null;
		if (!more || event.touches.length !== 1) return;
		const byHandle = !!(event.target as Element | null)?.closest?.('.phone-sheet-head');
		swipe = {
			start: point(event),
			up: !more.open() && canSwipeUp(event.target, sheet),
			down: more.open() && !byHandle && canStartSheetDrag(event.target, sheet),
			mode: 'pending',
			done: false
		};
	};
	const move = (event: TouchEvent) => {
		if (!swipe) return;
		const turned = moveMoreSwipe(swipe, point(event));
		if ((swipe.mode === 'more' || swipe.mode === 'less') && event.cancelable) event.preventDefault();
		if (!turned) return;
		sheet.dispatchEvent(new Event(SHEET_CHANGE));
		layers.more()?.set(swipe.mode === 'more');
	};
	const end = () => { swipe = null; };
	sheet.addEventListener('touchstart', start, { passive: true });
	sheet.addEventListener('touchmove', move, { passive: false });
	sheet.addEventListener('touchend', end);
	sheet.addEventListener('touchcancel', end);
	return {
		destroy() {
			sheet.removeEventListener('touchstart', start);
			sheet.removeEventListener('touchmove', move);
			sheet.removeEventListener('touchend', end);
			sheet.removeEventListener('touchcancel', end);
		}
	};
}
