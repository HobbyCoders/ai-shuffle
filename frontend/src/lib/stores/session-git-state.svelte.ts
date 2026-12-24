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
 * - each checkout is read once per 60s, one after another through that minute
 *   instead of all together; those never read, or a whole period old, go first
 *   and a few at a time,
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

/** Reads under way at once, so opening the app does not start one per card.
 *  Counted apart for chats on another worker: a worker that is slow to answer
 *  must not hold up the checkouts here. */
const MAX_READS = 3;

/** Where a chat's checkout is, beyond its project and worktree. */
export interface CheckoutPlace {
	/** Names the folder when other chats work in it too: they share one read. */
	shared?: string | null;
	/** The chat runs on another worker. */
	remote?: boolean;
}

/** One checkout the poll reads, and the cards that show it. */
interface Checkout {
	/** The poll's identity of the folder. */
	key: string;
	/** What the cached entries of its sessions are filed under. */
	scope: string;
	projectId: string;
	worktreeId: string | null;
	remote: boolean;
	/** Mounted cards per session. The first session is the one asked through. */
	refs: Map<string, number>;
	abort: AbortController | null;
	/** Sessions given a newer snapshot while the read was under way. */
	newer: Set<string>;
	/** Date.now() when the last read started, or null when one is due. */
	askedAt: number | null;
	/** Date.now() of the last successful read, or null before one. Wall clock,
	 *  not performance.now(): the monotonic clock stops during device sleep on
	 *  Android, macOS and Linux, so a long sleep would look like a short hide. */
	loadedAt: number | null;
	last: SessionGitEntry | null;
}

const entries = $state<Record<string, SessionGitEntry>>({});
const checkouts = new Map<string, Checkout>();
/** Which checkout each cached entry describes. Kept alongside — an entry
 *  outlives its watch (so a remount paints instantly) and must be thrown away
 *  if the session comes back pointing somewhere else. */
const cachedScopes = new Map<string, string>();
let turn: ReturnType<typeof setTimeout> | null = null;

function scopeKey(projectId: string, worktreeId: string | null): string {
	return worktreeId ? `${projectId}@${worktreeId}` : projectId;
}

const hidden = () => typeof document !== 'undefined' && document.hidden;

function show(checkout: Checkout, sessionId: string, entry: SessionGitEntry) {
	entries[sessionId] = entry;
	cachedScopes.set(sessionId, checkout.scope);
}

async function load(checkout: Checkout) {
	const controller = new AbortController();
	checkout.abort = controller;
	checkout.askedAt = Date.now();
	checkout.newer.clear();
	const [sessionId] = checkout.refs.keys();
	const read = [checkout.projectId, checkout.worktreeId ?? undefined] as const;
	const options = { signal: controller.signal };
	// A read that was given up (released, hidden) must not write.
	const live = () => checkout.abort === controller && !controller.signal.aborted;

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
		checkout.loadedAt = Date.now();
		for (const id of checkout.refs.keys()) if (!checkout.newer.has(id)) show(checkout, id, entry);
	} catch {
		if (!live()) return;
		// Quietly settle on "nothing to show" rather than leaving the card
		// pending forever; a later turn can still succeed.
		for (const id of checkout.refs.keys()) {
			if (!entries[id]) show(checkout, id, { status: null, diffStats: null, loaded: true });
		}
		// The refusal may be about that one session: ask through the next one.
		const refs = checkout.refs.get(sessionId);
		if (refs !== undefined) {
			checkout.refs.delete(sessionId);
			checkout.refs.set(sessionId, refs);
		}
	} finally {
		if (checkout.abort === controller) checkout.abort = null;
		plan();
	}
}

/** Start what is due and set the time of the next turn. */
function plan() {
	if (turn !== null) clearTimeout(turn);
	turn = null;
	if (hidden()) return;
	const all = [...checkouts.values()];
	const idle = all
		.filter((checkout) => !checkout.abort)
		.sort((a, b) => (a.askedAt ?? -Infinity) - (b.askedAt ?? -Infinity));
	const full = (remote: boolean) => all.filter((checkout) => checkout.abort && checkout.remote === remote).length >= MAX_READS;
	const now = Date.now();
	const waiting = idle.filter((checkout) => {
		if (checkout.askedAt !== null && now - checkout.askedAt < REFRESH_MS) return true;
		if (!full(checkout.remote)) void load(checkout);
		return false;
	});
	// The checkout read longest ago goes next, a share of the minute from now
	// and never later than its own minute. None can: the end of a read plans again.
	const next = waiting.find((checkout) => !full(checkout.remote));
	if (!next) return;
	const wait = Math.min(REFRESH_MS / all.length, next.askedAt! + REFRESH_MS - now);
	turn = setTimeout(() => {
		turn = null;
		if (checkouts.get(next.key) === next && !next.abort && !hidden()) void load(next);
		plan();
	}, wait);
}

function onVisibilityChange() {
	for (const checkout of checkouts.values()) {
		if (hidden()) {
			checkout.abort?.abort();
			checkout.abort = null;
		} else checkout.askedAt = checkout.loadedAt;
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
		if (projectId !== undefined && (!projectId || cachedScopes.get(sessionId) !== scopeKey(projectId, worktreeId))) return null;
		return entry;
	},

	/** Retain a hydrated main-panel snapshot when selection moves elsewhere. */
	remember(sessionId: string, projectId: string, worktreeId: string | null, entry: SessionGitEntry) {
		// A slow sidebar request must not replace this newer snapshot.
		for (const checkout of checkouts.values()) if (checkout.refs.has(sessionId)) checkout.newer.add(sessionId);
		entries[sessionId] = entry;
		cachedScopes.set(sessionId, scopeKey(projectId, worktreeId));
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
		{ shared = null, remote = false }: CheckoutPlace = {}
	): () => void {
		if (!sessionId || !projectId) return () => {};

		const scope = scopeKey(projectId, worktreeId);
		const key = JSON.stringify([scope, remote, shared, shared === null ? sessionId : null]);
		// Same session pointed at a different checkout: drop its cached answer
		// rather than showing the old branch's state.
		if (cachedScopes.get(sessionId) !== scope) {
			delete entries[sessionId];
			cachedScopes.delete(sessionId);
		}
		let checkout = checkouts.get(key);
		if (!checkout) {
			checkout = {
				key, scope, projectId, worktreeId, remote, refs: new Map(), abort: null, newer: new Set(),
				askedAt: null, loadedAt: null, last: null
			};
			checkouts.set(key, checkout);
			if (typeof document !== 'undefined') document.addEventListener('visibilitychange', onVisibilityChange);
			// Cards mount together: plan once they all have, not for each.
			queueMicrotask(plan);
		}
		const joined = checkout;
		joined.refs.set(sessionId, (joined.refs.get(sessionId) ?? 0) + 1);
		if (joined.last && !entries[sessionId]) show(joined, sessionId, joined.last);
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
		cachedScopes.clear();
	}
};
