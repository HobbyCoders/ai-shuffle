/**
 * Where each sidebar row sits: its lane (Needs you, Active, Snoozed, Settled)
 * and its order inside that lane. Pure, so the rules are tested here and the
 * Sidebar only renders the result.
 *
 * Needs you and Active list chats in the order they were started, oldest on
 * top, so a new chat joins the bottom of its project and nothing above it
 * moves. A row keeps that place: a reply, a finished turn or a tool call never
 * moves it. Snoozed is in wake order, soonest first. Settled is history, in the
 * order the caller hands it over (last activity, newest first).
 *
 * A row changes lane when it starts or stops waiting on the user, fails, or is
 * settled or snoozed. Between Needs you and Active it does NOT change lane
 * while the user is on it (the open chat, or the row under the pointer or the
 * keyboard focus): a failed chat sent again would otherwise jump from Needs you
 * to its project in Active and back on every send. It moves once the user
 * leaves it. Settling, snoozing or bringing a row back always moves it at once,
 * because that is the user moving it.
 */

export type Lane = 'needs' | 'active' | 'snoozed' | 'settled';

export interface LaneRow {
	session: { id: string };
	/** When the chat was started (ms). Its place in Needs you and Active. */
	started: number;
}

/** Started order, oldest first. Ties fall to the id, so the store handing over
 *  the same rows in another order cannot swap two of them. */
export function byStart(a: LaneRow, b: LaneRow): number {
	return a.started - b.started || (a.session.id < b.session.id ? -1 : a.session.id > b.session.id ? 1 : 0);
}

/** The lanes a row may be held in while the user is on it. */
const HOLDABLE: ReadonlySet<Lane> = new Set(['needs', 'active']);

/** Whether a row in a lane is on screen (its lane and project are open). */
export type Visible = (id: string, lane: Lane) => boolean;
const ALWAYS: Visible = () => true;

/**
 * The lane each row is placed in. `computed` is where each row belongs now;
 * `shown` is where each was last on screen; `held` names the rows the user is
 * on. A held row whose last lane and new lane are both Needs you or Active
 * stays where it was shown, if that lane is still on screen: a row in a
 * folded lane holds nothing the user can see, so it goes where it belongs.
 * Every other row goes where it belongs.
 */
export function holdLanes(
	computed: ReadonlyMap<string, Lane>,
	held: ReadonlySet<string>,
	shown: ReadonlyMap<string, Lane>,
	visible: Visible = ALWAYS
): Map<string, Lane> {
	const out = new Map<string, Lane>();
	for (const [id, lane] of computed) {
		const before = shown.get(id);
		const keep = before !== undefined && before !== lane && held.has(id)
			&& HOLDABLE.has(before) && HOLDABLE.has(lane) && visible(id, before);
		out.set(id, keep ? before : lane);
	}
	return out;
}

export interface PlacedLanes<R> {
	needs: R[];
	active: R[];
	snoozed: R[];
	settled: R[];
	/** The lane of each row that is on screen: pass it back as `shown` next
	 *  time. A row in a folded lane is left out, so it is never held there. */
	shown: Map<string, Lane>;
}

/**
 * Split `rows` into their lanes and order each one.
 * `laneOf` says where a row belongs now; `snoozeUntil` gives a snoozed row's
 * wake time. `held`, `shown` and `visible` are as for `holdLanes`.
 */
export function placeRows<R extends LaneRow>(
	rows: readonly R[],
	opts: {
		laneOf: (row: R) => Lane;
		snoozeUntil: (row: R) => number | null;
		held?: ReadonlySet<string>;
		shown?: ReadonlyMap<string, Lane>;
		visible?: Visible;
	}
): PlacedLanes<R> {
	const visible = opts.visible ?? ALWAYS;
	const computed = new Map<string, Lane>();
	for (const row of rows) computed.set(row.session.id, opts.laneOf(row));
	const placed = holdLanes(computed, opts.held ?? new Set(), opts.shown ?? new Map(), visible);
	const shown = new Map<string, Lane>();
	for (const [id, lane] of placed) if (visible(id, lane)) shown.set(id, lane);
	const out: PlacedLanes<R> = { needs: [], active: [], snoozed: [], settled: [], shown };
	for (const row of rows) out[placed.get(row.session.id)!].push(row);
	out.needs.sort(byStart);
	out.active.sort(byStart);
	out.snoozed.sort((a, b) => (opts.snoozeUntil(a) ?? 0) - (opts.snoozeUntil(b) ?? 0));
	return out;
}
