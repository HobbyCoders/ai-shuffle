/**
 * Bring part of the chat into view because the reader asked for it. The chat
 * keeps to its end while a reply streams and leaves it only for the reader's own
 * input, and a click that jumps up is not a scroll it can see. So a move up is
 * announced first, as the wheel notch it replaces.
 */
export function revealInTranscript(el: HTMLElement, block: 'start' | 'center'): void {
	const log = el.closest('[role="log"]');
	if (log) {
		const row = el.getBoundingClientRect(), view = log.getBoundingClientRect();
		const movesUp = block === 'start'
			? row.top < view.top + (Number.parseFloat(getComputedStyle(log).scrollPaddingTop) || 0)
			: row.top + row.height / 2 < view.top + view.height / 2;
		if (movesUp) el.dispatchEvent(new WheelEvent('wheel', { deltaY: -100, bubbles: true }));
	}
	const reduced = typeof matchMedia === 'function' && matchMedia('(prefers-reduced-motion: reduce)').matches;
	el.scrollIntoView?.({ block, behavior: reduced ? 'auto' : 'smooth' });
}
