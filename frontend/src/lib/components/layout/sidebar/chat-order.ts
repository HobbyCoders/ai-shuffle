/**
 * Where a chat the user moved sits. A chat's place in Needs you and Active is
 * the time it was started, so only a moved chat needs a place of its own: a
 * number between those of its two new neighbours. Every other chat keeps its
 * start time, and a new chat still joins the bottom.
 */
import { byPlace, type LaneRow } from './lanes';

/**
 * The places to save so `id` sits right after `after` (or, at the top, right
 * before `before`) among `rows`: its project's chats, including ones a filter
 * or another lane keeps out of sight, so they hold their own order too.
 * Usually one place; when two neighbours leave no number between them, the
 * whole project is numbered afresh. Null when neither neighbour is there.
 */
export function movedPlaces(
	rows: readonly LaneRow[],
	id: string,
	{ after, before }: { after?: string; before?: string }
): Map<string, number> | null {
	const others = rows.filter((r) => r.session.id !== id).sort(byPlace);
	const indexOf = (other: string | undefined) => (other === undefined ? -1 : others.findIndex((r) => r.session.id === other));
	const afterAt = indexOf(after);
	const at = afterAt >= 0 ? afterAt + 1 : indexOf(before);
	if (at < 0) return null;

	const above = others[at - 1]?.place;
	const below = others[at]?.place;
	if (above === undefined) return new Map([[id, below - 1]]);
	if (below === undefined) return new Map([[id, above + 1]]);
	const between = above + (below - above) / 2;
	if (above < between && between < below) return new Map([[id, between]]);

	// Counted back from the lowest row, so none lands below a chat started later.
	const ids = others.map((r) => r.session.id);
	ids.splice(at, 0, id);
	const last = others[others.length - 1].place;
	return new Map(ids.map((other, i) => [other, last - (ids.length - 1 - i)]));
}
