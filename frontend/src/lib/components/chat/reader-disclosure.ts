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
 * A work log swaps its fold row for another button as it opens and closes.
 * Returns how to find the one that stands for the same rows afterwards.
 */
export function disclosureSuccessor(toggle: HTMLElement): () => HTMLElement | null {
	const log = toggle.closest<HTMLElement>('.worklog');
	const { runFold, runHeader, runEnd } = toggle.dataset;
	const run = runFold ?? runHeader ?? runEnd;
	return () => {
		if (toggle.isConnected) return toggle;
		return log?.querySelector<HTMLElement>(run === undefined
			? '.fold' : `[data-run-fold="${run}"], [data-run-header="${run}"]`) ?? null;
	};
}
