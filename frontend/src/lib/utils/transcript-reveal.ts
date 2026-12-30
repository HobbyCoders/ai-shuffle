/** Bubbles from a row just before a click takes the reader up to it. */
export const READER_JUMP_UP = 'readerjumpup';

/**
 * Bring part of the chat into view because the reader asked for it. The chat
 * keeps to its end while a reply streams and leaves it only for the reader's own
 * input, and a click that jumps up is not a scroll it can see. So a move up is
 * announced first (MessageArea listens).
 */
export function revealInTranscript(el: HTMLElement, block: 'start' | 'center'): void {
	const log = el.closest('[role="log"]');
	if (log) {
		// Where the browser puts the row: inside the part the scroll padding leaves.
		const row = el.getBoundingClientRect(), view = log.getBoundingClientRect(), style = getComputedStyle(log);
		const top = view.top + (Number.parseFloat(style.scrollPaddingTop) || 0);
		const bottom = view.bottom - (Number.parseFloat(style.scrollPaddingBottom) || 0);
		const movesUp = block === 'start' ? row.top < top : row.top + row.height / 2 < (top + bottom) / 2;
		if (movesUp) el.dispatchEvent(new CustomEvent(READER_JUMP_UP, { bubbles: true }));
	}
	// While a reply streams its rows correct the scroll position, and any such
	// write ends an animation short of the row: go there in one step.
	const atOnce = log?.getAttribute('aria-busy') === 'true' ||
		(typeof matchMedia === 'function' && matchMedia('(prefers-reduced-motion: reduce)').matches);
	el.scrollIntoView?.({ block, behavior: atOnce ? 'auto' : 'smooth' });
}
