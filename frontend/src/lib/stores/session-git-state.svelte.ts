/**
 * Per-session git state for the sidebar cards.
 *
 * The sidebar needs one more fact than the sessions store carries: what the
 * session's own checkout looks like right now — dirty, ahead, clean — plus the
 * diffstat that goes with it. That is a request per checkout, so this store is
 * deliberately stingy about making them:
 *
 * - only ACTIVE (non-compact) cards ever subscribe; settled rows read their
 *   glyph off `pr_state` and never cost a request,
 * - one read per checkout: cards of one session share it, and so do chats that
 *   work in the same project folder (the caller says so, `CheckoutPlace`),
 * - each checkout is read once per 60s, at its own fixed turn in that minute, so
 *   they do not all ask together; the first read, and one a whole period old
 *   when the tab comes back, starts at once,
 * - a few reads per worker run at a time, so a slow worker only holds up its own,
 * - the last card to release a checkout aborts whatever it had in flight,
 * - a hidden tab polls nothing; coming back re-reads only a checkout whose
 *   last answer is older than the poll period (a quick alt-tab costs no
 *   request),
 * - the session open in the main panel doesn't subscribe at all: SessionCard
 *   reads the real git store, which already holds that checkout.
 *
 * Failures are silent by design. A card that cannot read its checkout falls
 * back to the quiet dot; it must never raise a toast or spin.
 */
import {
	getDiffStats,
	getGitStatus,
	type DiffStats,
	type GitStatus
} from '$lib/api/git';

/** What a card gets back. `loaded` separates "asked and got nothing" from
 *  "haven't asked yet", so a fresh row doesn't flash a wrong stage. */
export interface SessionGitEntry {
	status: GitStatus | null;
	diffStats: DiffStats | null;
	loaded: boolean;
}

/** Slow on purpose: this is ambient context, not a live view. */
export const REFRESH_MS = 60_000;

/** Reads under way at once per worker, so opening the app does not start one per card. */
const MAX_READS = 3;

/** Turns this far apart (the golden ratio) stay evenly spread over the minute
 *  however many checkouts come and go. The start differs per tab, so open tabs
 *  do not ask together either. */
const TURN_STEP = 0.618034;
let lastTurn = Math.random();

/** Where a chat's checkout is, beyond its project and worktree. */
export interface CheckoutPlace {
	/** Names the folder when other chats work in it too: they share one read. */
	shared?: string | null;
	/** The worker that runs the chat, or null for this one. */
	worker?: string | null;
}

/** One checkout the poll reads, and the cards that show it. */
interface Checkout {
	/** The poll's identity of the folder. */
	key: string;
	/** What the cached entries of its sessions are filed under. */
	scope: string;
	projectId: string;
	worktreeId: string | null;
	worker: string | null;
	/** Mounted cards per session. The first session is the one asked through. */
	refs: Map<string, number>;
	abort: AbortController | null;
	/** This checkout's turn: milliseconds into every minute. */
	turn: number;
	/** Date.now() from which the next read may start; 0 for at once. */
	due: number;
	/** Date.now() of the last successful read, or null before one. Wall clock,
	 *  not performance.now(): the monotonic clock stops during device sleep on
	 *  Android, macOS and Linux, so a long sleep would look like a short hide. */
	loadedAt: number | null;
	last: SessionGitEntry | null;
	/** Place in `order` of the read behind `last`. */
	lastAsOf: number;
}

const entries = $state<Record<string, SessionGitEntry>>({});
const checkouts = new Map<string, Checkout>();
/** Which checkout each cached entry describes, and its place in `order`. Kept
 *  alongside — an entry outlives its watch (so a remount paints instantly) and
 *  must be thrown away if the session comes back pointing somewhere else. */
const cached = new Map<string, { scope: string; asOf: number }>();
/** Counts up as reads start and snapshots are saved: of two answers about one
 *  checkout, the later one is newer. */
let order = 0;
let timer: ReturnType<typeof setTimeout> | null = null;

function scopeKey(projectId: string, worktreeId: string | null): string {
	return worktreeId ? `${projectId}@${worktreeId}` : projectId;
}

/** The checkout's next turn after `now`, at most a minute away. */
const nextTurn = (checkout: Checkout, now: number) => now + REFRESH_MS - ((now - checkout.turn) % REFRESH_MS);

const hidden = () => typeof document !== 'undefined' && document.hidden;

/** Give a card its checkout's answer, unless it already has a newer one. */
function show(checkout: Checkout, sessionId: string, entry: SessionGitEntry, asOf: number) {
	if ((cached.get(sessionId)?.asOf ?? -1) >= asOf) return;
	entries[sessionId] = entry;
	cached.set(sessionId, { scope: checkout.scope, asOf });
}

async function load(checkout: Checkout) {
	const controller = new AbortController();
	checkout.abort = controller;
	checkout.due = nextTurn(checkout, Date.now());
	const asOf = ++order;
	const [sessionId] = checkout.refs.keys();
	const read = [checkout.projectId, checkout.worktreeId ?? undefined] as const;
	const options = { signal: controller.signal };
	// A read that was given up (released, hidden) must not write.
	const live = () => checkout.abort === controller && !controller.signal.aborted;
	// One that never answers must not keep a place its worker's others wait for.
	const stuck = setTimeout(() => controller.abort(), REFRESH_MS);

	try {
		const status = await getGitStatus(...read, options, sessionId);
		if (!live()) return;
		// The diffstat only ever appears next to uncommitted work, so a clean
		// tree costs one request instead of two.
		let diffStats: DiffStats | null = null;
		if (status.is_git_repo && status.has_changes) {
			diffStats = await getDiffStats(read[0], true, read[1], options, sessionId).catch(() => null);
			if (!live()) return;
		}
		const entry = { status, diffStats, loaded: true };
		checkout.last = entry;
		checkout.lastAsOf = asOf;
		checkout.loadedAt = Date.now();
		for (const id of checkout.refs.keys()) show(checkout, id, entry, asOf);
	} catch {
		if (!live()) return;
		// Quietly settle on "nothing to show" rather than leaving the card
		// pending forever; a later turn can still succeed.
		for (const id of checkout.refs.keys()) {
			if (!entries[id]) show(checkout, id, { status: null, diffStats: null, loaded: true }, 0);
		}
		// The refusal may be about that one session: ask through the next one.
		const refs = checkout.refs.get(sessionId);
		if (refs !== undefined) {
			checkout.refs.delete(sessionId);
			checkout.refs.set(sessionId, refs);
		}
	} finally {
		clearTimeout(stuck);
		if (checkout.abort === controller) {
			checkout.abort = null;
			// The answer took past the next turn: that turn is skipped, not made up.
			const now = Date.now();
			if (checkout.due <= now) checkout.due = nextTurn(checkout, now);
		}
		plan();
	}
}

/** Start what is due and set the timer for the next turn. */
function plan() {
	if (timer !== null) clearTimeout(timer);
	timer = null;
	if (hidden()) return;
	const now = Date.now();
	const reading = new Map<string | null, number>();
	const idle: Checkout[] = [];
	for (const checkout of checkouts.values()) {
		if (checkout.abort) reading.set(checkout.worker, (reading.get(checkout.worker) ?? 0) + 1);
		else idle.push(checkout);
	}
	let next = Infinity;
	for (const checkout of idle.sort((a, b) => a.due - b.due)) {
		// More than a minute away: the device clock was set back.
		if (checkout.due > now && checkout.due <= now + REFRESH_MS) {
			next = Math.min(next, checkout.due);
			continue;
		}
		const busy = reading.get(checkout.worker) ?? 0;
		// Its worker is busy: the end of one of those reads plans again.
		if (busy >= MAX_READS) continue;
		reading.set(checkout.worker, busy + 1);
		void load(checkout);
	}
	if (next < Infinity) timer = setTimeout(plan, next - now);
}

function onVisibilityChange() {
	for (const checkout of checkouts.values()) {
		if (hidden()) {
			checkout.abort?.abort();
			checkout.abort = null;
		} else if (checkout.loadedAt === null || Date.now() - checkout.loadedAt >= REFRESH_MS) checkout.due = 0;
	}
	plan();
}

function release(checkout: Checkout, sessionId: string) {
	const refs = checkout.refs.get(sessionId);
	if (refs === undefined) return;
	if (refs > 1) {
		checkout.refs.set(sessionId, refs - 1);
		return;
	}
	checkout.refs.delete(sessionId);
	if (checkout.refs.size > 0) return;
	checkout.abort?.abort();
	checkout.abort = null;
	if (checkouts.get(checkout.key) === checkout) checkouts.delete(checkout.key);
	if (checkouts.size === 0 && typeof document !== 'undefined') {
		document.removeEventListener('visibilitychange', onVisibilityChange);
	}
	plan();
}

export const sessionGitState = {
	/** Last known state for a session, or null when nobody has fetched it. */
	get(sessionId: string, projectId?: string | null, worktreeId: string | null = null): SessionGitEntry | null {
		// Read the reactive slot even before its first scope has been cached.
		const entry = entries[sessionId] ?? null;
		if (projectId !== undefined && (!projectId || cached.get(sessionId)?.scope !== scopeKey(projectId, worktreeId))) return null;
		return entry;
	},

	/** Retain a hydrated main-panel snapshot when selection moves elsewhere. */
	remember(sessionId: string, projectId: string, worktreeId: string | null, entry: SessionGitEntry) {
		entries[sessionId] = entry;
		// Newer than a sidebar read already under way: that one must not replace it.
		cached.set(sessionId, { scope: scopeKey(projectId, worktreeId), asOf: ++order });
	},

	/**
	 * Register a card's interest in a session's checkout and start (or join) the
	 * poll. Returns the release function — hand it straight back from an
	 * `$effect` so unmounting aborts the in-flight request.
	 *
	 * A session with no project has no checkout to read: that call is a no-op.
	 */
	watch(
		sessionId: string,
		projectId: string | null,
		worktreeId: string | null = null,
		{ shared = null, worker = null }: CheckoutPlace = {}
	): () => void {
		if (!sessionId || !projectId) return () => {};

		const scope = scopeKey(projectId, worktreeId);
		const key = JSON.stringify([scope, worker, shared, shared === null ? sessionId : null]);
		// Same session pointed at a different checkout: drop its cached answer
		// rather than showing the old branch's state.
		if (cached.get(sessionId)?.scope !== scope) {
			delete entries[sessionId];
			cached.delete(sessionId);
		}
		let checkout = checkouts.get(key);
		if (!checkout) {
			checkout = {
				key, scope, projectId, worktreeId, worker, refs: new Map(), abort: null,
				turn: (lastTurn = (lastTurn + TURN_STEP) % 1) * REFRESH_MS, due: 0, loadedAt: null, last: null, lastAsOf: 0
			};
			checkouts.set(key, checkout);
			if (typeof document !== 'undefined') document.addEventListener('visibilitychange', onVisibilityChange);
			// Cards mount together: plan once they all have, not for each.
			queueMicrotask(plan);
		}
		const joined = checkout;
		joined.refs.set(sessionId, (joined.refs.get(sessionId) ?? 0) + 1);
		// A chat can come back long after its own answer: the shared one is newer.
		if (joined.last) show(joined, sessionId, joined.last, joined.lastAsOf);
		let held = true;
		return () => {
			if (held) release(joined, sessionId);
			held = false;
		};
	},

	/** Test hook: drop every poll and every cached answer. */
	reset() {
		for (const checkout of [...checkouts.values()]) {
			for (const id of [...checkout.refs.keys()]) {
				checkout.refs.set(id, 1);
				release(checkout, id);
			}
		}
		for (const key of Object.keys(entries)) delete entries[key];
		cached.clear();
	}
};
