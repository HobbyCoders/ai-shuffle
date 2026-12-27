/**
 * Whose Escape it is. The voice island and the composer's recorder both listen
 * on the window, in no fixed order, and one of them throws words away: while
 * the island is open, Escape only closes it. The press that closed it, held
 * down or doubled, throws nothing away either.
 */
const ESCAPE_GRACE_MS = 800;
let closedAt = -Infinity;

export const islandEscape = {
	/** The island is open and answers Escape itself. */
	open: false,
	/** An Escape has just closed the island. */
	closed(): void {
		closedAt = performance.now();
	},
	/** Still the press that closed something, not a new one that means "discard". */
	trailing(event: KeyboardEvent): boolean {
		return event.repeat || performance.now() - closedAt <= ESCAPE_GRACE_MS;
	}
};
