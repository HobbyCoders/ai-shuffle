/**
 * Where each sidebar row sits: its lane and its order inside that lane. Pure,
 * so the rules are tested here and the Sidebar only renders the result.
 *
 * The phone has four lanes: Needs you, Active, Snoozed and Settled. The desktop
 * lists what the phone calls Active as three: what works, the replies nobody has
 * read yet, and the rest.
 *
 * All but the last two list chats in the order they were started, oldest on
 * top, so a new chat joins the bottom of its project and nothing above it
 * moves. A row keeps that place: a reply, a finished turn or a tool call never
 * moves it inside its lane. Only the user does, by dragging it (see chat-order.ts).
 * Snoozed is in wake order, soonest first. Settled is history, in the order the
 * caller hands it over (last activity, newest first).
 *
 * A row changes lane when what it says about itself changes. The sidebar holds
 * rows under the pointer or keyboard focus. The open chat (`open`) is held only
 * between the quiet lanes: a reply read there stays where it was found, while a
 * chat that starts to wait on the user, or to work, moves at once. Settling,
 * snoozing or bringing a row back always moves it at once.
 */

export type Lane = 'needs' | 'working' | 'fresh' | 'active' | 'snoozed' | 'settled';

export interface LaneRow {
	session: { id: string };
	/** Its place in Needs you and Active, lowest on top: when the chat was
	 *  started (ms), unless the user moved it. */
	place: number;
}

/** Place order, lowest first. Ties fall to the id, so the store handing over
 *  the same rows in another order cannot swap two of them. */
export function byPlace(a: LaneRow, b: LaneRow): number {
	return a.place - b.place || (a.session.id < b.session.id ? -1 : a.session.id > b.session.id ? 1 : 0);
}

/** The lanes a row may be held in while the user is on it. */
const HOLDABLE: ReadonlySet<Lane> = new Set(['needs', 'working', 'fresh', 'active']);
/** Lanes where nothing runs and nobody waits. */
const QUIET: ReadonlySet<Lane> = new Set(['fresh', 'active']);

/** Whether a row in a lane is on screen (its lane and project are open). */
export type Visible = (id: string, lane: Lane) => boolean;
const ALWAYS: Visible = () => true;

/**
 * The lane each row is placed in. `computed` is where each row belongs now;
 * `shown` is where each was last on screen; `held` names the rows the user is
 * on. A held row stays where it was shown, if that lane is still on screen: a
 * row in a folded lane holds nothing the user can see, so it goes where it
 * belongs. `open` is the open chat, held between the quiet lanes and nowhere
 * else, whatever else holds it. Every other row goes where it belongs, and so
 * does one that was settled or snoozed.
 */
export function holdLanes(
	computed: ReadonlyMap<string, Lane>,
	held: ReadonlySet<string>,
	shown: ReadonlyMap<string, Lane>,
	visible: Visible = ALWAYS,
	open: string | null = null
): Map<string, Lane> {
	const out = new Map<string, Lane>();
	for (const [id, lane] of computed) {
		const before = shown.get(id);
		const keep = before !== undefined && before !== lane && (id === open ? QUIET.has(before) && QUIET.has(lane) : held.has(id))
			&& HOLDABLE.has(before) && HOLDABLE.has(lane) && visible(id, before);
		out.set(id, keep ? before : lane);
	}
	return out;
}

export interface PlacedLanes<R> {
	needs: R[];
	working: R[];
	fresh: R[];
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
 * wake time. `held`, `shown`, `visible` and `open` are as for `holdLanes`.
 */
export function placeRows<R extends LaneRow>(
	rows: readonly R[],
	opts: {
		laneOf: (row: R) => Lane;
		snoozeUntil: (row: R) => number | null;
		held?: ReadonlySet<string>;
		shown?: ReadonlyMap<string, Lane>;
		visible?: Visible;
		open?: string | null;
	}
): PlacedLanes<R> {
	const visible = opts.visible ?? ALWAYS;
	const computed = new Map<string, Lane>();
	for (const row of rows) computed.set(row.session.id, opts.laneOf(row));
	const placed = holdLanes(computed, opts.held ?? new Set(), opts.shown ?? new Map(), visible, opts.open);
	const shown = new Map<string, Lane>();
	for (const [id, lane] of placed) if (visible(id, lane)) shown.set(id, lane);
	const out: PlacedLanes<R> = { needs: [], working: [], fresh: [], active: [], snoozed: [], settled: [], shown };
	for (const row of rows) out[placed.get(row.session.id)!].push(row);
	for (const lane of ['needs', 'working', 'fresh', 'active'] as const) out[lane].sort(byPlace);
	out.snoozed.sort((a, b) => (opts.snoozeUntil(a) ?? 0) - (opts.snoozeUntil(b) ?? 0));
	return out;
}
