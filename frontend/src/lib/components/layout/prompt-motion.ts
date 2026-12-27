import { play } from '$lib/motion/move';
import { reducedMotion, springs } from '$lib/motion/spring';

/**
 * The transcript making room for an approval or a question on the composer.
 *
 * `promptSpot` reads the screen before the change and `movePrompt` plays it
 * after. The page is final by then: the transcript glides from where its rows
 * were. The card itself is the composer's, which grows to hold it (card-motion.ts).
 */
export interface PromptSpot {
	row: { el: Element; top: number } | null;
}

/** The lowest message on screen: it shows how far the transcript moved. */
export function promptSpot(view: HTMLElement): PromptSpot | null {
	if (reducedMotion() || typeof view.animate !== 'function') return null;
	const scroller = view.querySelector('.msg-scroll')?.getBoundingClientRect();
	if (!scroller) return null;
	const rows = view.querySelectorAll('.msg-virtualized');
	for (let i = rows.length - 1; i >= 0; i--) {
		const box = rows[i].getBoundingClientRect();
		if (box.top < scroller.bottom && box.bottom > scroller.top) return { row: { el: rows[i], top: box.top } };
	}
	return null;
}

export function movePrompt(view: HTMLElement, was: PromptSpot | null): void {
	// The transcript settles its scroll as its pane is measured, before the paint;
	// this observer runs after its own.
	const scroller = view.querySelector('.msg-scroll');
	const row = was?.row;
	if (!row || !scroller) return;
	const settledPane = new ResizeObserver(() => {
		settledPane.disconnect();
		const by = row.el.isConnected ? row.top - row.el.getBoundingClientRect().top : 0;
		if (Math.abs(by) > 1) play(view.querySelector('.chat-column'), [{ transform: `translateY(${by}px)` }, { transform: 'none' }], { spring: springs.move });
	});
	settledPane.observe(scroller);
}
