/**
 * Rows the reader opens and closes in the transcript: tool cards, thinking,
 * work-log folds, plans, long prompts. They are recognised by their markup
 * (`aria-expanded`, or a `<summary>`), so a new kind of row is covered without
 * telling the transcript about it. MessageArea owns the scrolling.
 */

/** Sent to a work log when a row inside it closes: it gives up the height it held. */
export const DISCLOSURE_CLOSED = 'transcript-disclosure-closed';

/** The open/close control that was clicked. Menus float over the rows, so they do not count. */
export function disclosureToggle(target: EventTarget | null, root: HTMLElement): HTMLElement | null {
	const toggle = target instanceof Element
		? target.closest<HTMLElement>('[aria-expanded]:not([aria-haspopup]), summary') : null;
	return toggle && root.contains(toggle) ? toggle : null;
}

export function disclosureOpen(toggle: HTMLElement): boolean {
	return toggle.tagName === 'SUMMARY'
		? toggle.parentElement instanceof HTMLDetailsElement && toggle.parentElement.open
		: toggle.getAttribute('aria-expanded') === 'true';
}

/**
 * What must stay still on screen while the row opens or closes: returns a
 * reader of its position. That is the pressed control, or the button a work log
 * swaps in for it. "Show fewer log entries" is the exception: it ends a finished
 * log, below the reply, so the end of the log stays and the reply with it.
 */
export function disclosureEdge(toggle: HTMLElement): () => number | null {
	const log = toggle.closest<HTMLElement>('.worklog');
	const { runFold, runHeader, runEnd, foldHeader } = toggle.dataset;
	const run = runFold ?? runHeader ?? runEnd;
	if (log && run === undefined && foldHeader === undefined && toggle.matches('.fold') && disclosureOpen(toggle)) {
		return () => log.isConnected ? log.getBoundingClientRect().bottom : null;
	}
	return () => {
		const control = toggle.isConnected ? toggle : log?.querySelector<HTMLElement>(run === undefined
			? '.fold' : `[data-run-fold="${run}"], [data-run-header="${run}"]`);
		return control?.getBoundingClientRect().top ?? null;
	};
}
