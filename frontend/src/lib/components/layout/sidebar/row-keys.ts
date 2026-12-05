/**
 * Arrow keys in the sidebar's chat list. The list is one Tab stop (a roving
 * tab stop, as the turn navigator does): Up and Down move between rows, Home
 * and End go to the first and last, and Right and Left step through a row's
 * own controls (the PR chip, then Settle, Snooze and the rest) and back to
 * the row. Rows a folded header hides are not in the DOM, so they are skipped.
 */

/** A row's main control: what Up, Down, Home and End land on. */
const ROW = '[data-session-card] > .scard';
/** The controls Right and Left step through, after the row itself. */
const ROW_CONTROLS = '.pr-chip, .row-action';

/** The row frame `target` is a row control of, or null for anything else
 *  (the PR list or a menu that happens to sit inside the frame). */
function rowFrameOf(target: HTMLElement): HTMLElement | null {
	const frame = target.closest<HTMLElement>('[data-session-card]');
	if (!frame) return null;
	if (target.matches(ROW) && target.parentElement === frame) return frame;
	if (target.matches(ROW_CONTROLS)) return frame;
	return null;
}

/**
 * Where focus goes for `key` pressed on `target` inside `list`, or null when
 * the key is not the list's (the caller then leaves the event alone).
 */
export function rowKeyTarget(list: HTMLElement, target: HTMLElement, key: string): HTMLElement | null {
	const frame = rowFrameOf(target);
	if (!frame) return null;
	if (key === 'ArrowDown' || key === 'ArrowUp' || key === 'Home' || key === 'End') {
		const rows = [...list.querySelectorAll<HTMLElement>(ROW)];
		if (rows.length === 0) return null;
		const at = rows.findIndex((row) => row.parentElement === frame);
		const next =
			key === 'Home' ? 0
				: key === 'End' ? rows.length - 1
				: key === 'ArrowDown' ? Math.min(rows.length - 1, at + 1)
				: Math.max(0, at - 1);
		return rows[next] ?? null;
	}
	if (key === 'ArrowRight' || key === 'ArrowLeft') {
		const row = frame.querySelector<HTMLElement>(':scope > .scard');
		const controls = [row, ...frame.querySelectorAll<HTMLElement>(ROW_CONTROLS)].filter(
			(el): el is HTMLElement => !!el && !(el as HTMLButtonElement).disabled
		);
		const at = controls.indexOf(target);
		if (at < 0) return null;
		const next = key === 'ArrowRight' ? Math.min(controls.length - 1, at + 1) : Math.max(0, at - 1);
		return controls[next];
	}
	return null;
}
