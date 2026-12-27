/**
 * Moving the voice island: drag it by itself, or use the arrow keys on it.
 *
 * Docked (the default) it draws in the notification dock. Moved, it floats
 * anywhere in the window and the spot is saved on this device as a fraction of
 * the free space (voiceCallBarPosition.ts), so CSS keeps it on screen whatever
 * the window size.
 */
import { loadCallBarPosition, saveCallBarPosition, toFraction, type CallBarPosition } from '$lib/services/voiceCallBarPosition';

/** Pointer travel before a press is a drag. A finger wobbles more than a mouse. */
const SLOP = { mouse: 4, touch: 9 };
const STEPS: Record<string, [number, number]> = { ArrowLeft: [-1, 0], ArrowRight: [1, 0], ArrowUp: [0, -1], ArrowDown: [0, 1] };

interface Press { id: number; x: number; y: number; slop: number; dx: number; dy: number; width: number; height: number }

export function createIslandMove({ card, area, refocus }: {
	card: () => HTMLElement | undefined;
	/** The box a moved island may cover. */
	area: () => HTMLElement | undefined;
	/** Moving in or out of the dock draws the island anew: put the keyboard back on it. */
	refocus: () => void;
}) {
	let position = $state<CallBarPosition | null>(loadCallBarPosition());
	let dragging = $state(false);
	let press: Press | null = null;
	let dragged = false;

	function placeAt(left: number, top: number, width: number, height: number): CallBarPosition | null {
		const box = area()?.getBoundingClientRect();
		return box ? { x: toFraction(left, width, box.left, box.width), y: toFraction(top, height, box.top, box.height) } : null;
	}

	function start(event: PointerEvent) {
		dragged = false;
		const box = card()?.getBoundingClientRect();
		if (event.button !== 0 || press || !box) return;
		press = {
			id: event.pointerId, x: event.clientX, y: event.clientY, slop: event.pointerType === 'mouse' ? SLOP.mouse : SLOP.touch,
			dx: event.clientX - box.left, dy: event.clientY - box.top, width: box.width, height: box.height
		};
		window.addEventListener('pointermove', move);
		window.addEventListener('pointerup', end);
		window.addEventListener('pointercancel', end);
	}

	function move(event: PointerEvent) {
		if (!press || event.pointerId !== press.id) return;
		if (!dragging && Math.hypot(event.clientX - press.x, event.clientY - press.y) < press.slop) return;
		dragging = true;
		position = placeAt(event.clientX - press.dx, event.clientY - press.dy, press.width, press.height) ?? position;
	}

	function end(event?: PointerEvent) {
		if (event && press && event.pointerId !== press.id) return;
		window.removeEventListener('pointermove', move);
		window.removeEventListener('pointerup', end);
		window.removeEventListener('pointercancel', end);
		if (dragging) saveCallBarPosition(position);
		dragged = dragging;
		press = null;
		dragging = false;
	}

	function putBack() {
		position = null;
		saveCallBarPosition(null);
		refocus();
	}

	function key(event: KeyboardEvent) {
		if (event.key === 'Home' && position) {
			event.preventDefault();
			putBack();
			return;
		}
		const step = STEPS[event.key];
		const box = step && card()?.getBoundingClientRect();
		if (!box) return;
		event.preventDefault();
		const by = event.shiftKey ? 64 : 16;
		const next = placeAt(box.left + step[0] * by, box.top + step[1] * by, box.width, box.height);
		if (!next) return;
		const wasDocked = !position;
		position = next;
		saveCallBarPosition(next);
		if (wasDocked) refocus();
	}

	return {
		get position() { return position; },
		get dragging() { return dragging; },
		start,
		key,
		putBack,
		/** The click that ends a drag is not a tap. A click from the keyboard always counts. */
		isTap(event: MouseEvent) {
			const tap = !dragged || event.detail === 0;
			dragged = false;
			return tap;
		},
		stop: () => end()
	};
}
