/**
 * The swipe home: a right swipe anywhere on a chat or page takes it off to the
 * right, with the chat list under it, following the finger.
 *
 * These helpers are the pure half of that gesture so it can be tested without
 * touch events. MobileAppLayout owns the listeners and the rendering.
 */

/** Movement before the gesture picks an axis. Below it, a touch is a tap. */
export const AXIS_SLOP = 8;
/** Past this share of the screen width, letting go completes the move. */
export const SETTLE_FRACTION = 0.3;
/**
 * ...capped at this many pixels, so a wide inner screen (a foldable unfolded)
 * asks for the same drag a phone does.
 */
export const SETTLE_MAX_PX = 128;
/** A flick this fast (px/ms) completes the move whatever the distance. */
export const FLICK_VELOCITY = 0.5;

/**
 * Decide what the first real movement means: `true` takes the gesture (it is
 * horizontal and heads right), `false` gives it up to the page (vertical
 * scroll, or the wrong way), `null` waits for more movement.
 */
export function lockAxis(dx: number, dy: number): boolean | null {
	if (Math.max(Math.abs(dx), Math.abs(dy)) <= AXIS_SLOP) return null;
	return dx > Math.abs(dy);
}

/** How far the page sits from its place, clamped to the screen. */
export function dragOffset(dx: number, width: number): number {
	return Math.min(Math.max(dx, 0), width);
}

/** On release, does the page leave? It went far enough, or was flicked. A flick back keeps it. */
export function completes(offset: number, velocity: number, width: number): boolean {
	if (velocity < -FLICK_VELOCITY) return false;
	return offset > Math.min(width * SETTLE_FRACTION, SETTLE_MAX_PX) || velocity > FLICK_VELOCITY;
}

/** Elements whose own horizontal gesture outranks this one. */
const OWN_GESTURE = [
	'input',
	'textarea',
	'select',
	'[contenteditable]:not([contenteditable="false"])',
	'[role="slider"]',
	'[role="dialog"]',
	'[role="menu"]',
	'[aria-modal="true"]',
	'[data-no-drawer-swipe]'
].join(', ');

/**
 * May a touch that starts on `target` go home?
 *
 * Not from a field, a slider, an open dialog or menu, or anything marked
 * `data-no-drawer-swipe`, not while text is selected, and not from inside
 * something scrolled sideways (a wide code block, a table), so that content
 * keeps its own scroll.
 */
export function canStartSwipe(target: EventTarget | null): boolean {
	const el = target instanceof Element ? target : target instanceof Node ? target.parentElement : null;
	if (!el || el.closest(OWN_GESTURE)) return false;
	const selection = typeof window !== 'undefined' ? window.getSelection?.() : null;
	if (selection && !selection.isCollapsed) return false;
	for (let node: Element | null = el; node && node !== document.body; node = node.parentElement) {
		if (node.scrollLeft <= 0 || node.scrollWidth <= node.clientWidth) continue;
		if (/auto|scroll/.test(getComputedStyle(node).overflowX)) return false;
	}
	return true;
}
