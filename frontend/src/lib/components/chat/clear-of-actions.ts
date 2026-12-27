/**
 * Keep a floating control off an approval card's buttons.
 *
 * On a phone those buttons fill the column, so wherever "Jump to latest" floats
 * it lands on one of them at some scroll position, and a tap meant for Skip
 * jumps instead. The control goes while it lies over one, and comes back once
 * the card has moved on.
 */
import type { Action } from 'svelte/action';

/** Every button of an approval card: the decisions, a long prompt's "Show the
 *  whole" and a decided card's outcome line. Its text is no target. */
const BUTTONS = '[data-agent-action] button';

export function coversAction(control: DOMRect, buttons: Iterable<DOMRect>): boolean {
	for (const b of buttons) {
		if (b.left < control.right && b.right > control.left && b.top < control.bottom && b.bottom > control.top) return true;
	}
	return false;
}

/** For the control's own layer; `scroller` is the transcript it floats over. */
export const clearOfActions: Action<HTMLElement, HTMLElement | null> = (layer, scroller) => {
	if (!scroller) return;
	let frame = 0;
	const check = () => {
		frame = 0;
		const buttons = [...scroller.querySelectorAll(BUTTONS)].map((b) => b.getBoundingClientRect());
		layer.toggleAttribute('data-aside', coversAction(layer.getBoundingClientRect(), buttons));
	};
	const schedule = () => { frame ||= requestAnimationFrame(check); };
	// A card also moves under a still reader: it opens for editing, or one lands.
	const resized = new ResizeObserver(schedule);
	resized.observe(scroller);
	for (const child of scroller.children) resized.observe(child);
	scroller.addEventListener('scroll', schedule, { passive: true });
	check();
	return {
		destroy() {
			cancelAnimationFrame(frame);
			resized.disconnect();
			scroller.removeEventListener('scroll', schedule);
		}
	};
};
