/**
 * App Data Store
 *
 * Global application data: profiles, projects, sessions, and selection state.
 * Extracted from tabs.ts — these are not per-session state.
 *
 * Migrated to Svelte 5 runes. Provides subscribe() shim for backward
 * compatibility with $storeName auto-subscription in .svelte files.
 */

import type { Session, Profile, PaginatedSessions, CursorPaginatedSessions, SessionSearchResult } from '$lib/api/client';
import { feedController } from './session/v2/feed-controller';
import { api, isApiError, searchSessionsPaginated, renameSession as apiRenameSession, setSessionActive as apiSetSessionActive } from '$lib/api/client';
import { listClusterProjects, type ClusterProject } from '$lib/api/installs';
import { refreshProjectsOverviewIfUsed } from './projects-overview';
import type { Project } from './types';
import { createSubscribers } from './store-utils';
import { activeSession } from './active-session';
import { seedStreamingFromList } from './streaming-sessions';
import { watchChats } from './watch-chats';

// ─── Types ───────────────────────────────────────────────────────────────────

interface AppDataState {
	profiles: Profile[];
	/** The agent roster has answered at least once. Until then an empty
	 *  `profiles` means "not loaded yet", not "no agents". */
	profilesLoaded: boolean;
	projects: Project[];
	/** Origin-keyed catalog of projects available on approved online installs. */
	clusterProjects: ClusterProject[];
	/** Both catalog halves have loaded successfully at least once, so a project
	 *  missing from them is really gone. Until then an empty catalog means "not
	 *  loaded yet". Unlike `projectCatalogLoaded`, a failed answer doesn't count,
	 *  and a later failed refresh doesn't clear it. */
	projectCatalogReady: boolean;
	/** The latest /cluster/projects answer left out a worker that did not answer
	 *  in time, so a project missing from it may still exist there. */
	clusterCatalogIncomplete: boolean;
	sessions: Session[];
	// Loading state
	sessionsLoading: boolean;
	/** Whether the sidebar may call an empty list empty: `loading` until the
	 *  first session list commits (also before any request starts), `ready`
	 *  from then on, `failed` while no list has ever committed and the latest
	 *  attempt failed. A later failed refresh keeps `ready` and the rows held. */
	sessionListStatus: 'loading' | 'ready' | 'failed';
	// Tag filter state
	sessionsTagFilter: string | null;
	// Pagination state for sessions
	sessionsTotal: number;
	settledTotal: number | null;
	sessionsOffset: number;
	sessionsHasMore: boolean;
	sessionsLoadingMore: boolean;
	// Cursor-based pagination state
	sessionsCursor: string | null;
	sessionsCursorId: string | null;
	// Search state
	searchQuery: string;
	searchResults: SessionSearchResult[];
	searchTotal: number;
	searchOffset: number;
	searchHasMore: boolean;
	searchLoading: boolean;
	searchLoadingMore: boolean;
	// API user sessions (separate from admin sessions)
	apiUserSessions: Session[];
	apiUserSessionsLoading: boolean;
}

// ─── Constants ───────────────────────────────────────────────────────────────

// Per-request page size when paging through sessions. 100 is the max the
// /sessions/cursor endpoint allows per call.
const SESSIONS_PAGE_SIZE = 100;

/**
 * Pages fetched up front by `loadSessions`.
 *
 * The list used to be uncapped: every refresh paged through the ENTIRE session
 * history (⌈N/100⌉ sequential round-trips) and committed a fresh array per
 * page. With a WS-driven refresh on every turn completion that was the sidebar
 * refetch storm (PERFORMANCE_REVIEW_2026-08 W1). The initial load is now capped
 * and the rest is behind the sidebar's explicit "load more" shelf, which calls
 * `loadMoreSessions()` and appends the next cursor page.
 */
const INITIAL_SESSION_PAGES = 1;

/**
 * Upper bound on pages a background refresh re-fetches to keep what the user
 * already loaded with "Load older sessions". A refresh used to drop back to
 * one page, which threw the older rows away and brought the shelf back after
 * the user had reached the end.
 */
const MAX_RELOAD_SESSION_PAGES = 10;

/**
 * Deadline for one sidebar list attempt: the Active, snoozed and first history
 * pages (read in parallel) and the settled count. A refresh that re-fetches
 * older pages reads them one after another, so each extra page adds
 * `SESSION_LIST_PAGE_DEADLINE_MS` (65 s at the 10-page cap). A healthy page
 * answers in well under a second on a LAN and in a few seconds on a slow phone
 * connection; the deadline only ends a read that has stopped answering, so the
 * queued refresh behind it (or a retry) can run. "Load older" reads one page
 * and gets the base budget.
 */
export const SESSION_LIST_DEADLINE_MS = 20_000;
export const SESSION_LIST_PAGE_DEADLINE_MS = 5_000;

/**
 * Bounded settled history is separate from the complete Active working set.
 * Keep the retired archive query flag for older servers; upgraded servers
 * canonicalise legacy archive metadata before applying these visibility rules.
 */
const SESSION_LIST_BASE = `/sessions/cursor?limit=${SESSIONS_PAGE_SIZE}&admin_only=true&exclude_archived=true&membership=settled`;
const SEARCH_PAGE_SIZE = 20;

// ─── Reactive State ──────────────────────────────────────────────────────────

let _state = $state<AppDataState>({
	profiles: [],
	profilesLoaded: false,
	projects: [],
	clusterProjects: [],
	projectCatalogReady: false,
	clusterCatalogIncomplete: false,
	sessions: [],
	sessionsLoading: false,
	sessionListStatus: 'loading',
	sessionsTagFilter: null,
	sessionsTotal: 0,
	settledTotal: null,
	sessionsOffset: 0,
	sessionsHasMore: false,
	sessionsLoadingMore: false,
	sessionsCursor: null,
	sessionsCursorId: null,
	searchQuery: '',
	searchResults: [],
	searchTotal: 0,
	searchOffset: 0,
	searchHasMore: false,
	searchLoading: false,
	searchLoadingMore: false,
	apiUserSessions: [],
	apiUserSessionsLoading: false,
});

// ─── Subscribe Shim (centralized via store-utils) ───────────────────────────

const { subscribe, update: _update, createDerived } =
	createSubscribers<AppDataState>(
		() => _state,
		(v) => { _state = v; }
	);

// ─── Optimistic Local Edits ──────────────────────────────────────────────────

/**
 * Local, not-yet-superseded mutations of session rows.
 *
 * The problem this solves: every optimistic mutation (rename, settle/unsettle,
 * delete, a server-pushed row patch) writes straight into `sessions`, while a
 * paginated load may already be in flight carrying PRE-mutation rows. When that
 * load commits, the row snaps back — the rename reverts, the settled card jumps
 * between groups (PERFORMANCE_REVIEW_2026-08 S12 / W7).
 *
 * The old fix was per-call-site: `setSessionActive` invalidated in-flight loads,
 * `renameSession` forgot to, and every future mutation had to remember. Instead
 * the edit is recorded here and RE-APPLIED on top of every committed page, so
 * no call site can forget and no genuinely fresh data has to be thrown away.
 *
 * An edit retires once the server is known to agree AND a load that started
 * after that moment has committed (`supersedeAtLoadId`) — from then on the
 * server rows carry the change themselves. Rolled-back edits are dropped
 * immediately; anything left behind by a failure path expires on its own.
 */
interface PendingRowEdit {
	/** Field patch to re-apply, or null for a pure removal. */
	patch: Partial<Session> | null;
	/** True when the row must stay out of the list (delete / local hide). */
	removed: boolean;
	/** Load request id from which this edit may be dropped; null = still
	 *  unconfirmed by the server, so it is re-applied indefinitely. */
	supersedeAtLoadId: number | null;
	createdAt: number;
}

/** Backstop so a failure path can never leave an edit pinned forever. */
const PENDING_EDIT_TTL_MS = 5 * 60 * 1000;

const _pendingEdits = new Map<string, PendingRowEdit>();

// Monotonic token so that if a newer load (tag change, manual reload) starts
// while an earlier one is still paging, the stale loop bails out instead of
// clobbering the newer results.
let _loadSessionsRequestId = 0;

function recordLocalEdit(sessionId: string, patch: Partial<Session>): void {
	const prev = _pendingEdits.get(sessionId);
	_pendingEdits.set(sessionId, {
		patch: { ...(prev?.patch ?? {}), ...patch },
		removed: prev?.removed ?? false,
		// A fresh local change is unconfirmed again, even if an earlier edit for
		// the same row had been confirmed.
		supersedeAtLoadId: null,
		createdAt: Date.now(),
	});
}

function recordLocalRemoval(sessionIds: Iterable<string>): void {
	for (const id of sessionIds) {
		_pendingEdits.set(id, { patch: null, removed: true, supersedeAtLoadId: null, createdAt: Date.now() });
		// R3: drop any cached transcript for a row that is going away, so the
		// feed's LRU never holds state for a session that no longer exists.
		feedController.invalidate(id);
	}
}

/** The server now agrees with these edits: the next load STARTED from here on
 *  carries the change itself, so the edit may retire when that load commits. */
function confirmLocalEdits(sessionIds: Iterable<string>): void {
	for (const id of sessionIds) {
		// The row's edit also carries what a request still out has changed. It
		// retires when the last of those is answered, not before.
		if (_rowChanges.some(change => change.sessionId === id)) continue;
		const edit = _pendingEdits.get(id);
		if (edit) edit.supersedeAtLoadId = _loadSessionsRequestId + 1;
	}
}

/**
 * One change to a session row, shown at once, while its request is out. If the
 * server refuses it, what goes back is what THIS change touched and nothing else:
 * other chats and this chat's other fields carry on from wherever they have got
 * to since (#1034). A snapshot of the list cannot do that, because everything that
 * arrived while the request was out would go back with it.
 */
interface RowChange {
	sessionId: string;
	/** Per touched field, the value to give back. Kept current by pushes and list reads. */
	before: Record<string, unknown>;
	/** Touched fields a push has set since, which a read started earlier knows less about. */
	pushed: Set<string>;
	/** A deletion also holds what it takes to put the row back in the list. */
	removal: RemovedRow | null;
}

interface RemovedRow {
	/** Newest known copy, or null when a list read has since shown it is gone anyway. */
	row: Session | null;
	/** The row above it and its position, for putting it back where it was. */
	afterId: string | null;
	index: number;
	/** Fields of the row's edit the removal's tombstone replaced. */
	heldPatch: Partial<Session> | null;
	/** Fields a push has set since, which a read started earlier knows less about. */
	pushed: Set<string>;
}

/** Requests out, oldest first. Rarely more than a few, so a plain list is enough. */
const _rowChanges: RowChange[] = [];

function beginRowChange(sessionId: string, patch: Partial<Session>): RowChange {
	const row = _state.sessions.find(x => x.id === sessionId) as unknown as Record<string, unknown> | undefined;
	const before: Record<string, unknown> = {};
	for (const field of Object.keys(patch)) before[field] = row?.[field];
	const change: RowChange = { sessionId, before, pushed: new Set(), removal: null };
	_rowChanges.push(change);
	recordLocalEdit(sessionId, patch);
	_update(s => ({
		...s,
		sessions: s.sessions.map(x => (x.id === sessionId ? { ...x, ...patch } : x)),
	}));
	return change;
}

function beginRowRemoval(sessionId: string): RowChange {
	const index = _state.sessions.findIndex(x => x.id === sessionId);
	const change: RowChange = {
		sessionId,
		before: {},
		pushed: new Set(),
		removal: {
			row: index >= 0 ? _state.sessions[index] : null,
			afterId: index > 0 ? _state.sessions[index - 1].id : null,
			index,
			heldPatch: _pendingEdits.get(sessionId)?.patch ?? null,
			pushed: new Set(),
		},
	};
	_rowChanges.push(change);
	// Tombstone first: a paginated load already in flight still carries the
	// row, and its commit would put the deleted chat back in the sidebar.
	recordLocalRemoval([sessionId]);
	_update(s => ({
		...s,
		sessions: s.sessions.filter(x => x.id !== sessionId),
		sessionsTotal: Math.max(0, s.sessionsTotal - 1),
	}));
	return change;
}

function takeRowChange(change: RowChange): { earlier: RowChange[]; later: RowChange[] } {
	const at = _rowChanges.indexOf(change);
	const sameRow = (other: RowChange) => other.sessionId === change.sessionId;
	const earlier = _rowChanges.slice(0, at).filter(sameRow);
	const later = _rowChanges.slice(at + 1).filter(sameRow);
	_rowChanges.splice(at, 1);
	return { earlier, later };
}

/** The server took the change. */
function acceptRowChange(change: RowChange): void {
	const { earlier } = takeRowChange(change);
	// An older request on the same field, should it now fail, has nothing to give back.
	for (const older of earlier) {
		for (const field of Object.keys(change.before)) delete older.before[field];
	}
	confirmLocalEdits([change.sessionId]);
}

/** The server refused the change: give back what it touched, and only that. */
function refuseRowChange(change: RowChange): void {
	const { earlier, later } = takeRowChange(change);
	const { sessionId } = change;
	const giveBack: Record<string, unknown> = {};
	for (const [field, value] of Object.entries(change.before)) {
		// A newer change on this field is what the row shows; it inherits the value.
		const newer = later.find(other => field in other.before);
		if (newer) {
			newer.before[field] = value;
			if (change.pushed.has(field)) newer.pushed.add(field);
			continue;
		}
		giveBack[field] = value;
	}

	const edit = _pendingEdits.get(sessionId);
	if (edit?.patch) {
		for (const [field, value] of Object.entries(giveBack)) {
			// A pushed value is the server's, and an older change still out needs its
			// own value held. Otherwise nothing is left to protect on this field.
			const held = change.pushed.has(field) || earlier.some(other => field in other.before);
			if (held) (edit.patch as Record<string, unknown>)[field] = value;
			else delete (edit.patch as Record<string, unknown>)[field];
		}
	}
	if (edit && edit.removed) {
		// A deletion of this row is out, or done: the row is not in the list to edit.
		const removal = _rowChanges.find(other => other.sessionId === sessionId && other.removal)?.removal;
		if (removal?.row) removal.row = { ...removal.row, ...giveBack };
		if (removal?.heldPatch) removal.heldPatch = { ...removal.heldPatch, ...giveBack };
		return;
	}
	if (edit && (!edit.patch || Object.keys(edit.patch).length === 0)) _pendingEdits.delete(sessionId);
	confirmLocalEdits([sessionId]);

	// A row the list has dropped since stays dropped: the list knows better.
	if (Object.keys(giveBack).length > 0) {
		_update(s => ({
			...s,
			sessions: s.sessions.map(x => (x.id === sessionId ? { ...x, ...giveBack } : x)),
		}));
	}
}

/** The server refused a deletion: lift the tombstone and put the row back where it was. */
function refuseRowRemoval(change: RowChange): void {
	takeRowChange(change);
	const { sessionId, removal } = change;
	if (_pendingEdits.get(sessionId)?.removed) _pendingEdits.delete(sessionId);
	if (removal?.heldPatch && Object.keys(removal.heldPatch).length > 0) {
		recordLocalEdit(sessionId, removal.heldPatch);
		confirmLocalEdits([sessionId]);
	}
	_update(s => {
		const sessionsTotal = s.sessionsTotal + 1;
		if (!removal?.row || s.sessions.some(x => x.id === sessionId)) return { ...s, sessionsTotal };
		const sessions = [...s.sessions];
		const above = removal.afterId ? sessions.findIndex(x => x.id === removal.afterId) : -1;
		const at = above >= 0 ? above + 1 : Math.min(removal.index, sessions.length);
		sessions.splice(at, 0, removal.row);
		return { ...s, sessions, sessionsTotal };
	});
}

/** A push reached a row with a request out: that is now the value to give back. */
function notePushedFields(sessionId: string, fields: Partial<Session>): void {
	for (const change of _rowChanges) {
		if (change.sessionId !== sessionId) continue;
		for (const [field, value] of Object.entries(fields)) {
			if (field in change.before) {
				change.before[field] = value;
				change.pushed.add(field);
			}
		}
		if (change.removal?.row) {
			change.removal.row = { ...change.removal.row, ...fields };
			for (const field of Object.keys(fields)) change.removal.pushed.add(field);
		}
	}
}

/**
 * A list read, before local edits go on top: for a field with a request out it says
 * what the server holds, so that is what to give back. Only the oldest change on a
 * field holds the server's value; a newer one holds what the older one showed.
 * `complete` says the read covers the whole list, so a missing row is really gone.
 */
function noteServerRows(rows: Session[], { complete }: { complete: boolean }): void {
	if (_rowChanges.length === 0) return;
	const byId = new Map(rows.map(row => [row.id, row]));
	const claimed = new Set<string>();
	for (const change of _rowChanges) {
		const row = byId.get(change.sessionId) as unknown as Record<string, unknown> | undefined;
		if (change.removal) {
			if (row) {
				const { pushed } = change.removal;
				const known = Object.entries(row).filter(([field]) => !pushed.has(field));
				change.removal.row = { ...change.removal.row, ...Object.fromEntries(known) } as Session;
			} else if (complete) change.removal.row = null;
		}
		if (!row) continue;
		for (const field of Object.keys(change.before)) {
			const key = `${change.sessionId}:${field}`;
			if (claimed.has(key)) continue;
			claimed.add(key);
			if (!change.pushed.has(field)) change.before[field] = row[field];
		}
	}
}

/** Re-apply outstanding local edits on top of a server page. */
function applyPendingEdits(rows: Session[]): Session[] {
	if (_pendingEdits.size === 0) return rows;
	const cutoff = Date.now() - PENDING_EDIT_TTL_MS;
	for (const [id, edit] of _pendingEdits) {
		if (edit.createdAt < cutoff) _pendingEdits.delete(id);
	}
	if (_pendingEdits.size === 0) return rows;
	const out: Session[] = [];
	for (const row of rows) {
		const edit = _pendingEdits.get(row.id);
		if (!edit) { out.push(row); continue; }
		if (edit.removed) continue;
		out.push(edit.patch ? { ...row, ...edit.patch } : row);
	}
	return out;
}

/** Retire the edits a just-committed load is known to already carry. */
function retireSupersededEdits(loadRequestId: number): void {
	for (const [id, edit] of _pendingEdits) {
		if (edit.supersedeAtLoadId !== null && loadRequestId >= edit.supersedeAtLoadId) {
			_pendingEdits.delete(id);
		}
	}
}

// ─── Commit Helpers ──────────────────────────────────────────────────────────

function valueEqual(a: unknown, b: unknown): boolean {
	if (a === b) return true;
	if (Array.isArray(a) && Array.isArray(b)) {
		return a.length === b.length && a.every((item, i) => valueEqual(item, b[i]));
	}
	if (a && b && typeof a === 'object' && typeof b === 'object') {
		const ak = Object.keys(a as Record<string, unknown>);
		const bk = Object.keys(b as Record<string, unknown>);
		if (ak.length !== bk.length) return false;
		return ak.every(k => (a as Record<string, unknown>)[k] === (b as Record<string, unknown>)[k]);
	}
	return false;
}

/** True when two session lists carry the same rows with the same field values.
 *  Committing an equal list would hand every subscriber a NEW array identity
 *  and re-derive the whole sidebar (filter + map + sort) for nothing. */
export function sessionListsEqual(a: Session[], b: Session[]): boolean {
	if (a === b) return true;
	if (a.length !== b.length) return false;
	for (let i = 0; i < a.length; i++) {
		const x = a[i] as unknown as Record<string, unknown>;
		const y = b[i] as unknown as Record<string, unknown>;
		if (x === y) continue;
		if (x.id !== y.id) return false;
		const xk = Object.keys(x);
		if (xk.length !== Object.keys(y).length) return false;
		for (const k of xk) {
			if (!valueEqual(x[k], y[k])) return false;
		}
	}
	return true;
}

interface SessionsPageMeta {
	total: number;
	offset: number;
	hasMore: boolean;
	tagFilter: string | null;
	cursor: string | null;
	cursorId: string | null;
}

/** Commit a freshly loaded list, keeping the previous ARRAY IDENTITY when the
 *  rows are unchanged and skipping the store notification entirely when nothing
 *  at all moved. */
function commitSessions(rows: Session[], meta: SessionsPageMeta): void {
	const prev = _state;
	const rowsChanged = !sessionListsEqual(prev.sessions, rows);
	const metaChanged =
		prev.sessionsTotal !== meta.total ||
		prev.sessionsOffset !== meta.offset ||
		prev.sessionsHasMore !== meta.hasMore ||
		prev.sessionsTagFilter !== meta.tagFilter ||
		prev.sessionsCursor !== meta.cursor ||
		prev.sessionsCursorId !== meta.cursorId;
	if (!rowsChanged && !metaChanged) return;
	_update(s => ({
		...s,
		sessions: rowsChanged ? rows : s.sessions,
		sessionsTotal: meta.total,
		sessionsOffset: meta.offset,
		sessionsHasMore: meta.hasMore,
		sessionsTagFilter: meta.tagFilter,
		sessionsCursor: meta.cursor,
		sessionsCursorId: meta.cursorId,
	}));
}

// ─── Internal Data Loading ───────────────────────────────────────────────────

/**
 * Load the first `pages` cursor pages of the session list.
 *
 * Two deliberate properties (W1):
 * - CAPPED: only `INITIAL_SESSION_PAGES` round-trips, never the whole history.
 *   `loadMoreSessions()` appends the rest on demand.
 * - ONE COMMIT: pages are accumulated and committed once, so subscribers are
 *   notified a single time per load instead of once per page.
 */
/**
 * The Active group is the user's working set and must never be truncated by the
 * page cap: an active session that has not been touched for a while can sit far
 * below the first page of the recency-ordered list. One extra request (in
 * PARALLEL with the first page, and filtered server-side) keeps it complete.
 */
async function fetchActiveSessions(tagId: string | null | undefined, membership: 'active' | 'snoozed', signal: AbortSignal): Promise<Session[]> {
	const rows = new Map<string, Session>();
	let cursor: string | null = null;
	let cursorId: string | null = null;
	const filter = membership === 'active' ? 'membership=active&active_only=true' : 'membership=snoozed';
	for (;;) {
		let url = SESSION_LIST_BASE.replace('membership=settled', filter);
		if (tagId) url += `&tag_id=${encodeURIComponent(tagId)}`;
		if (cursor && cursorId) url += `&cursor=${encodeURIComponent(cursor)}&cursor_id=${encodeURIComponent(cursorId)}`;
		const result = await api.get<CursorPaginatedSessions>(url, { signal });
		for (const row of result.items) rows.set(row.id, row);
		if (!result.has_more) return [...rows.values()];
		if (!result.next_cursor || !result.next_cursor_id ||
			(result.next_cursor === cursor && result.next_cursor_id === cursorId)) {
			throw new Error('Active session cursor did not advance');
		}
		cursor = result.next_cursor;
		cursorId = result.next_cursor_id;
	}
}

// Share a refresh across callers, including different resource subscribers. Calls
// in the same turn share the first request; later invalidations retain one trailing
// refresh. A changed filter fences the old response before it can publish.
let sessionLoad: Promise<void> | null = null;
type SessionLoadRequest = { tagId: string | null; pages: number | undefined };
let pendingSessionLoad: SessionLoadRequest | null = null;
let runningSessionTag: string | null = null;
// The latest attempt's reads, so a filter change or account switch ends them at
// once instead of waiting out the deadline behind them. A committed attempt
// stays here until its optional count settles: the next attempt (or an account
// reset) aborts that count rather than leaving it to hold a connection.
let sessionAttempt: AbortController | null = null;

/**
 * Performance kill switch VITE_PERF_EARLY_SESSION_LIST (default on; see
 * "Performance flags" in docs/internal/DEVELOPMENT.md). `0` restores starting
 * the sidebar list only when the app page mounts.
 */
export function earlySessionListEnabled(): boolean {
	return import.meta.env.VITE_PERF_EARLY_SESSION_LIST !== '0';
}

// The sidebar list started as soon as auth answered (prefetchSessions). The
// next loadSessions() (the app page's boot load) takes it once instead of
// loading again: it joins it in flight, or accepts its committed result while
// that is recent and nothing loaded the list since.
const SESSION_PREFETCH_REUSE_MS = 15_000;
interface SessionPrefetch {
	promise: Promise<void>;
	tagId: string | null;
	request: SessionLoadRequest | null;
	commitsBefore: number;
	settledAt?: number;
}
let sessionPrefetch: SessionPrefetch | null = null;
// Successful list commits, so a settled prefetch can tell it produced the list.
let sessionListCommits = 0;
let sessionListCommitRequest = 0;

/**
 * Cursor pages the committed list currently holds: the capped initial load
 * plus every page "Load older sessions" appended. A refresh for the same tag
 * re-fetches this many (bounded), so it never truncates the list the user
 * paged through.
 */
let _loadedSessionPages = INITIAL_SESSION_PAGES;

function refreshPageCount(tagId: string | null): number {
	if (tagId !== _state.sessionsTagFilter) return INITIAL_SESSION_PAGES;
	return Math.min(MAX_RELOAD_SESSION_PAGES, Math.max(INITIAL_SESSION_PAGES, _loadedSessionPages));
}

function loadSessionsInternal(tagId?: string | null, pages?: number): Promise<void> {
	const tag = tagId ?? null;
	pendingSessionLoad = { tagId: tag, pages };
	if (sessionLoad) {
		if (runningSessionTag !== tag) {
			++_loadSessionsRequestId;
			sessionAttempt?.abort();
		}
		return sessionLoad;
	}
	sessionLoad = Promise.resolve().then(async () => {
		try {
			while (pendingSessionLoad) {
				const next = pendingSessionLoad;
				pendingSessionLoad = null;
				runningSessionTag = next.tagId;
				await fetchSessionList(next.tagId, next.pages);
			}
		} finally { sessionLoad = null; }
	});
	return sessionLoad;
}

async function fetchSessionList(tagId?: string | null, requestedPages?: number) {
	const requestId = ++_loadSessionsRequestId;
	// Resolved when the fetch starts, not when it was queued, so a page the
	// user appended in between is included.
	const pages = requestedPages ?? refreshPageCount(tagId ?? null);
	// One deadline for every read of this attempt. A read that stops answering
	// fails the attempt through the error path below (warm rows stay) instead of
	// holding the queued refresh behind it forever.
	const attempt = new AbortController();
	// A previous attempt's count still out would only be discarded on arrival.
	sessionAttempt?.abort();
	sessionAttempt = attempt;
	const { signal } = attempt;
	const deadline = setTimeout(() => attempt.abort(),
		SESSION_LIST_DEADLINE_MS + SESSION_LIST_PAGE_DEADLINE_MS * (Math.max(1, pages) - 1));
	let committed = false;
	let countPromise: Promise<void> = Promise.resolve();
	// A retry after a failed first read stays 'failed' until it lands, so the
	// sidebar keeps its retry button (and the keyboard focus on it) mounted.
	_update(s => ({ ...s, sessionsLoading: true }));
	try {
		// Snoozed chats are their own small, complete list: the settled history
		// pages leave them out, like the Active set.
		const activeRowsPromise = Promise.all([
			fetchActiveSessions(tagId, 'active', signal),
			fetchActiveSessions(tagId, 'snoozed', signal),
		]).then(([active, snoozed]) => [...active, ...snoozed]);
		// Attach the rejection handler before the sequential history page requests.
		void activeRowsPromise.catch(() => {});
		// The count only labels the Settled header, so it never holds up the rows:
		// they commit with whatever total has arrived (null reads "Settled ·
		// loaded"), and a later answer lands only while this attempt's list is the
		// committed one and nothing newer has started.
		let knownTotal: number | null = null;
		const countUrl = '/sessions/count?admin_only=true&exclude_archived=true&membership=settled' +
			(tagId ? `&tag_id=${encodeURIComponent(tagId)}` : '');
		countPromise = api.get<{ total: number }>(countUrl, { signal }).then(count => {
			knownTotal = count.total;
			if (committed && requestId === _loadSessionsRequestId && sessionListCommitRequest === requestId) {
				_update(s => ({ ...s, settledTotal: count.total }));
			}
		}, () => {});
		const all: Session[] = [];
		let cursor: string | null = null;
		let cursorId: string | null = null;
		let hasMore = true;
		let pagesFetched = 0;

		for (let page = 0; page < Math.max(1, pages) && hasMore; page++) {
			let url = SESSION_LIST_BASE;
			if (tagId) {
				url += `&tag_id=${encodeURIComponent(tagId)}`;
			}
			if (cursor) {
				url += `&cursor=${encodeURIComponent(cursor)}`;
			}
			if (cursorId) {
				url += `&cursor_id=${encodeURIComponent(cursorId)}`;
			}

			const result = await api.get<CursorPaginatedSessions>(url, { signal });

			// A newer load superseded this one while we were fetching — discard.
			if (requestId !== _loadSessionsRequestId) return;

			const seen = new Set(all.map(row => row.id));
			all.push(...result.items.filter(row => !seen.has(row.id) && !!seen.add(row.id)));
			pagesFetched++;
			const advanced = result.next_cursor !== cursor || result.next_cursor_id !== cursorId;
			hasMore = result.has_more && advanced;
			cursor = result.next_cursor;
			cursorId = result.next_cursor_id;

			// Defend against a backend that reports has_more without advancing
			// the cursor, which would otherwise loop forever.
			if (hasMore && !cursor && !cursorId) {
				hasMore = false;
			}
		}

		// Fold in any Active row the capped page missed. They go on the END so the
		// leading rows stay strictly most-recent-first (consumers that take the
		// first few as "latest" keep working); the sidebar sorts for itself.
		const activeRows = await activeRowsPromise;
		if (requestId !== _loadSessionsRequestId) return;
		const seen = new Set(all.map(row => row.id));
		for (const row of activeRows) {
			if (seen.has(row.id)) continue;
			seen.add(row.id);
			all.push(row);
		}

		// Re-apply optimistic local edits the server hasn't caught up with yet,
		// then retire the ones this load is known to already carry.
		noteServerRows(all, { complete: !hasMore });
		const rows = applyPendingEdits(all);
		retireSupersededEdits(requestId);

		_loadedSessionPages = Math.max(INITIAL_SESSION_PAGES, pagesFetched);
		seedStreamingFromList(all);
		sessionListCommits++;
		sessionListCommitRequest = requestId;
		commitSessions(rows, {
			total: rows.length + (hasMore ? 1 : 0),
			offset: rows.length,
			hasMore,
			tagFilter: tagId ?? null,
			cursor,
			cursorId,
		});
		committed = true;
		_update(s => ({ ...s, sessionsLoading: false, sessionListStatus: 'ready', settledTotal: knownTotal }));
	} catch (e) {
		// Don't surface a stale error over a newer in-flight load.
		if (requestId !== _loadSessionsRequestId) return;
		console.error('Failed to load sessions:', e);
		_update(s => ({
			...s,
			sessionsLoading: false,
			sessionListStatus: s.sessionListStatus === 'ready' ? 'ready' : 'failed',
		}));
	} finally {
		if (committed) {
			// The count keeps the rest of the deadline, then is dropped; until it
			// settles a newer attempt or an account reset can still end it.
			void countPromise.finally(() => {
				clearTimeout(deadline);
				if (sessionAttempt === attempt) sessionAttempt = null;
			});
		} else {
			// Failed or superseded: nothing still out can land, so end it.
			if (sessionAttempt === attempt) sessionAttempt = null;
			clearTimeout(deadline);
			attempt.abort();
		}
	}
}

/**
 * Append the next cursor page. Resolves true when the page landed and the
 * cursor moved on (even if it added no row a list shows), false when nothing
 * advanced: another append is running, nothing is left, the read failed or
 * timed out, or a reload or filter change superseded it. A caller paging in a
 * loop stops on false instead of asking for the same cursor again.
 */
async function loadMoreSessionsInternal(): Promise<boolean> {
	if (_state.sessionsLoadingMore || !_state.sessionsHasMore) return false;

	// Capture cursor and tag filter before the async fetch so we can
	// detect if a concurrent reset (e.g. tag change, reload) invalidated
	// this request while it was in flight.
	const capturedCursor = _state.sessionsCursor;
	const capturedCursorId = _state.sessionsCursorId;
	const capturedTagFilter = _state.sessionsTagFilter;

	// Capture the full-load request id too: a reload that starts while this
	// "load more" is in flight (e.g. the settle reconciliation) invalidates the
	// captured cursor, and appending the response would duplicate/stale rows.
	const requestId = _loadSessionsRequestId;
	// One page, one base budget: a page that stops answering frees the shelf.
	const attempt = new AbortController();
	const deadline = setTimeout(() => attempt.abort(), SESSION_LIST_DEADLINE_MS);
	_update(s => ({ ...s, sessionsLoadingMore: true }));
	try {
		let url = SESSION_LIST_BASE;
		if (capturedCursor) {
			url += `&cursor=${encodeURIComponent(capturedCursor)}`;
		}
		if (capturedCursorId) {
			url += `&cursor_id=${encodeURIComponent(capturedCursorId)}`;
		}
		if (capturedTagFilter) {
			url += `&tag_id=${encodeURIComponent(capturedTagFilter)}`;
		}
		const result = await api.get<CursorPaginatedSessions>(url, { signal: attempt.signal });

		// Discard when superseded: a newer full reload bumped the request id,
		// or the cursor/tag filter changed while we were fetching (e.g. user
		// switched tag filter) — appending would duplicate/stale rows.
		if (requestId !== _loadSessionsRequestId ||
			_state.sessionsCursor !== capturedCursor || _state.sessionsCursorId !== capturedCursorId || _state.sessionsTagFilter !== capturedTagFilter) {
			_update(s => ({ ...s, sessionsLoadingMore: false }));
			return false;
		}

		// The appended page goes through the same optimistic-edit re-apply as a
		// full load: a rename/settle/delete made while this page was in flight
		// must not come back undone. Rows already held locally (the Active set is
		// pulled in up front, ahead of its cursor position) are dropped —
		// duplicate ids would break the sidebar's keyed lists.
		const existingIds = new Set(_state.sessions.map(row => row.id));
		noteServerRows(result.items, { complete: false });
		const appended = applyPendingEdits(result.items.filter(row => !existingIds.has(row.id)));
		_loadedSessionPages++;
		// Same guard as the full load: a has_more without a cursor that moves
		// would leave the shelf asking for the same page forever.
		const advanced = !!(result.next_cursor || result.next_cursor_id) &&
			(result.next_cursor !== capturedCursor || result.next_cursor_id !== capturedCursorId);
		const hasMore = result.has_more && advanced;

		_update(s => ({
			...s,
			sessions: [...s.sessions, ...appended],
			sessionsOffset: s.sessionsOffset + appended.length,
			sessionsTotal: s.sessionsOffset + appended.length + (hasMore ? 1 : 0),
			sessionsHasMore: hasMore,
			sessionsLoadingMore: false,
			sessionsCursor: result.next_cursor,
			sessionsCursorId: result.next_cursor_id,
		}));
		return true;
	} catch (e) {
		console.error('Failed to load more sessions:', e);
		_update(s => ({ ...s, sessionsLoadingMore: false }));
		return false;
	} finally {
		clearTimeout(deadline);
	}
}

let _sessionSearch: AbortController | undefined;

async function searchSessionsInternal(query: string) {
	// A newer query, or none, stops the older one here and on the server.
	_sessionSearch?.abort();
	if (!query.trim()) {
		_update(s => ({
			...s,
			searchQuery: '',
			searchResults: [],
			searchTotal: 0,
			searchOffset: 0,
			searchHasMore: false,
			searchLoading: false,
		}));
		return;
	}

	const { signal } = _sessionSearch = new AbortController();
	_update(s => ({ ...s, searchLoading: true, searchQuery: query }));
	try {
		const result = await searchSessionsPaginated(query, {
			adminOnly: true,
			limit: SEARCH_PAGE_SIZE,
			offset: 0,
			signal,
		});
		_update(s => ({
			...s,
			searchResults: result.items,
			searchTotal: result.total,
			searchOffset: 0,
			searchHasMore: result.has_more,
			searchLoading: false,
		}));
	} catch (e) {
		if (signal.aborted) return;
		console.error('Failed to search sessions:', e);
		_update(s => ({ ...s, searchLoading: false }));
	}
}

/**
 * `open`'s row, read by itself when it can be an API user's chat past `page`
 * (the newest 100): its scheduled wake-up is shown from this row. Null when a
 * list has the chat, or when it is gone, the owner's, or hidden from lists.
 */
async function apiUserSessionBeyond(page: PaginatedSessions, open: string | null): Promise<Session | null> {
	if (!open || [...page.items, ..._state.sessions].some(row => row.id === open)) return null;
	const held = _state.apiUserSessions.find(row => row.id === open);
	// A held row is always read: even a complete page can be older than it. While the
	// owner's list still loads, the chat may be on it: the page looks again after boot.
	if (!held && (!page.has_more || _state.sessionListStatus === 'loading')) return null;
	try {
		const { messages: _messages, ...row } = await api.get<Session & { messages?: unknown }>(
			`/sessions/${encodeURIComponent(open)}?message_limit=1`
		);
		return row.api_user_id && !row.hidden && !row.is_worker ? row : null;
	} catch (e) {
		if (isApiError(e) && e.status === 404) return null;
		console.error('Failed to read the open API user session:', e);
		return _state.apiUserSessions.find(row => row.id === open) ?? null;
	}
}

async function loadApiUserSessionsInternal() {
	_update(s => ({ ...s, apiUserSessionsLoading: true }));
	try {
		const page = await api.get<PaginatedSessions>(
			`/sessions/paginated?limit=100&offset=0&api_users_only=true&admin_only=false`
		);
		let open: string | null;
		let beyond: Session | null;
		// Another chat opened during the read: list that one, not the one left.
		do {
			open = activeSession.current.sessionId;
			beyond = await apiUserSessionBeyond(page, open);
		} while (activeSession.current.sessionId !== open);
		_update(s => ({
			...s,
			apiUserSessions: beyond ? [...page.items, beyond] : page.items,
			apiUserSessionsLoading: false,
		}));
	} catch (e) {
		console.error('Failed to load API user sessions:', e);
		_update(s => ({ ...s, apiUserSessionsLoading: false }));
	}
}

/** An open chat that neither list has can be an API user's: newer than the last load, or past its page. */
async function listOpenApiUserSessionInternal() {
	const open = activeSession.current.sessionId;
	if (!open || [..._state.sessions, ..._state.apiUserSessions].some(row => row.id === open)) return;
	await loadApiUserSessionsInternal();
}

/** The catalog as it stands once this worker's clone `projectId` is gone. */
function withoutLocalClone(catalog: ClusterProject[], projectId: string): ClusterProject[] {
	const out: ClusterProject[] = [];
	for (const row of catalog) {
		if (row.local_project_id !== projectId) { out.push(row); continue; }
		const eligible = row.eligible.filter(install => !install.is_self);
		if (eligible.length) out.push({ ...row, local_project_id: null, remote_only: true, eligible });
	}
	return out;
}

// ─── Exported Store ──────────────────────────────────────────────────────────

// ─── Project Catalog Readiness ───────────────────────────────────────────────

/**
 * A new chat's remembered project and branch resolve against BOTH halves of
 * the project catalog (this worker's /projects and the shared /cluster/projects).
 * Before both have answered once, a cluster-linked pick resolves to no local
 * project and no branch, so a send in that window would go out on an
 * auto-named branch (#1636). A failed load still counts as answered, so a
 * held send never waits forever; `projectCatalogFailed` says it fell short.
 */
const _catalogAnswered = { projects: false, cluster: false };
const _catalogFailures = { projects: false, cluster: false };
let _catalogWaiters: (() => void)[] = [];

// The latest request of each catalog half, so a refresh can join one that
// already reflects the server state it is asked for (see loadProjectCatalog).
type CatalogRequest = { startedAt: number; done: Promise<boolean> };
const _catalogLatest: { projects: CatalogRequest | null; cluster: CatalogRequest | null } = {
	projects: null,
	cluster: null
};

function trackCatalogRequest(half: 'projects' | 'cluster', load: () => Promise<boolean>): Promise<boolean> {
	const request: CatalogRequest = { startedAt: performance.now(), done: load() };
	_catalogLatest[half] = request;
	return request.done;
}

function settleCatalogHalf(half: 'projects' | 'cluster', ok: boolean) {
	_catalogAnswered[half] = true;
	_catalogFailures[half] = !ok;
	// Latches: once both halves have loaded, a later failed refresh keeps the
	// last good lists, so chats of a deleted project stay hidden (no jump back).
	const ready = _state.projectCatalogReady || (_catalogAnswered.projects && _catalogAnswered.cluster
		&& !_catalogFailures.projects && !_catalogFailures.cluster);
	if (_state.projectCatalogReady !== ready) _update(s => ({ ...s, projectCatalogReady: ready }));
	if (!_catalogAnswered.projects || !_catalogAnswered.cluster) return;
	const waiters = _catalogWaiters;
	_catalogWaiters = [];
	for (const resolve of waiters) resolve();
}

export const appData = {
	get current() { return _state; },

	/** Both halves of the project catalog have answered at least once. */
	get projectCatalogLoaded() { return _catalogAnswered.projects && _catalogAnswered.cluster; },
	/** The latest load of either catalog half failed. */
	get projectCatalogFailed() { return _catalogFailures.projects || _catalogFailures.cluster; },
	/** The latest cluster catalog omitted a worker that answered too slowly. */
	get clusterCatalogIncomplete() { return _state.clusterCatalogIncomplete; },
	/** Resolves once both catalog halves have answered (immediately if they have). */
	whenProjectCatalogLoaded(): Promise<void> {
		if (appData.projectCatalogLoaded) return Promise.resolve();
		return new Promise(resolve => { _catalogWaiters.push(resolve); });
	},

	subscribe,

	// ── Profile Operations ──────────────────────────────────────────────

	async loadProfiles() {
		try {
			const profiles = await api.get<Profile[]>('/agents');
			_update(s => ({ ...s, profiles, profilesLoaded: true }));
		} catch (e) {
			console.error('Failed to load profiles:', e);
		}
	},

	async createProfile(data: { id: string; name: string; description?: string; config: Record<string, unknown> }) {
		await api.post('/agents', data);
		await appData.loadProfiles();
	},

	async updateProfile(profileId: string, data: { name: string; description?: string; config: Record<string, unknown> }) {
		await api.put(`/agents/${profileId}`, data);
		await appData.loadProfiles();
	},

	async deleteProfile(profileId: string) {
		await api.delete(`/agents/${profileId}`);
		await appData.loadProfiles();
		// If the deleted profile was the new chat's pick, clear it, and choose
		// the remaining agent only when exactly one is left: with several, the
		// user chooses (never a silent swap to another agent). The cycle between app-data
		// and active-session is handled by ESM live bindings — both modules
		// only reference each other inside deferred callbacks, never at
		// module-init time.
		try {
			activeSession.reconcileDraftAgent(_state.profiles);
		} catch (e) {
			console.error('[appData] Failed to validate profile after delete:', e);
		}
	},

	async restoreProfile(profileId: string) {
		await api.post(`/agents/${profileId}/restore`);
		await appData.loadProfiles();
	},

	// ── Project Operations ──────────────────────────────────────────────

	async loadProjects() {
		await trackCatalogRequest('projects', async () => {
			try {
				const projects = await api.get<Project[]>('/projects');
				_update(s => ({ ...s, projects }));
				settleCatalogHalf('projects', true);
				return true;
			} catch (e) {
				console.error('Failed to load projects:', e);
				settleCatalogHalf('projects', false);
				return false;
			}
		});
	},

	async loadClusterProjects() {
		await trackCatalogRequest('cluster', async () => {
			try {
				const result = await listClusterProjects();
				activeSession.linkDiscoveredProjects(result.projects);
				const clusterCatalogIncomplete = result.incomplete === true;
				_update(s => ({ ...s, clusterProjects: result.projects, clusterCatalogIncomplete }));
				settleCatalogHalf('cluster', true);
				return true;
			} catch (e) {
				console.error('Failed to load cluster projects:', e);
				settleCatalogHalf('cluster', false);
				return false;
			}
		});
	},

	/**
	 * Refresh both catalog halves for an invalidation seen at `freshSince`
	 * (a performance.now() time). A half whose latest request started at or
	 * after that moment already reflects the change, so it is joined rather
	 * than repeated, unless it failed. At startup this folds the first
	 * sync_ready refresh into the boot load instead of fetching twice.
	 */
	async loadProjectCatalog(freshSince: number) {
		const reuse = async (half: 'projects' | 'cluster', load: () => Promise<void>) => {
			const latest = _catalogLatest[half];
			if (latest && latest.startedAt >= freshSince && (await latest.done)) return;
			await load();
		};
		await Promise.all([reuse('projects', appData.loadProjects), reuse('cluster', appData.loadClusterProjects)]);
	},

	async createProject(data: { id: string; name: string; description?: string; path?: string }) {
		// Return the server's created Project: the backend can rewrite the `id`
		// (auto-suffix on a cross-install collision), so callers must key off the
		// server-assigned id rather than the requested one, otherwise selecting
		// the new project resolves to nothing.
		const created = await api.post<Project>('/projects', data);
		await appData.loadProjects();
		return created;
	},

	async updateProject(projectId: string, data: { name?: string; description?: string; path?: string; expected_revision?: string }) {
		await api.put(`/projects/${projectId}`, data);
		await appData.loadProjects();
	},

	async deleteProject(projectId: string) {
		await api.delete(`/projects/${projectId}`);

		// The server deletes only this worker's chats of the project; another
		// worker's chat with the same project id stays. So no chat is guessed
		// from its project_id here: each deleted chat arrives as its own
		// user_session_deleted broadcast (which also leaves an open view of it),
		// and the session reload below is the authoritative list.
		_update(s => ({
			...s,
			projects: s.projects.filter(project => project.id !== projectId),
			// The catalog row carried this worker's clone; without it the picker
			// would re-offer the deleted project as one on this device until the
			// catalog reload answers (#434). Another worker's clone still lists it.
			clusterProjects: withoutLocalClone(s.clusterProjects, projectId),
		}));
		activeSession.dropMissingProject();
		await Promise.all([
			appData.loadProjects(), appData.loadClusterProjects(), appData.loadSessions(), refreshProjectsOverviewIfUsed(),
		]);
		activeSession.dropMissingProject();
	},

	/**
	 * Drop chats owned by a just-deleted install so they cannot linger in the
	 * sidebar or its device filter. The rows stay in the DB; the sidebar hides
	 * them because enrichment no longer resolves a device name.
	 */
	dropDeviceSessions(instanceId: string) {
		// The owner decides, as on the row: instance_id can name a former worker.
		const removedSessionIds = new Set(
			_state.sessions.filter(session => (session.owner_device_id || session.instance_id) === instanceId).map(session => session.id)
		);
		if (removedSessionIds.size === 0) return;
		_update(s => ({
			...s,
			sessions: s.sessions.filter(session => !removedSessionIds.has(session.id)),
			sessionsTotal: Math.max(0, s.sessionsTotal - removedSessionIds.size),
		}));
		// Hold the hide across any load already in flight; the next load started
		// from here on is authoritative (enrichment stops resolving the device).
		recordLocalRemoval(removedSessionIds);
		confirmLocalEdits(removedSessionIds);
		if (activeSession.current.sessionId && removedSessionIds.has(activeSession.current.sessionId)) {
			activeSession.newChat();
		}
	},

	// ── Session Operations ──────────────────────────────────────────────

	async loadSessions(tagId: string | null = _state.sessionsTagFilter) {
		const early = sessionPrefetch;
		sessionPrefetch = null;
		if (early && early.tagId === (tagId ?? null)) {
			// In flight, and nothing asked for a newer load since: wait for it.
			if (early.settledAt === undefined && sessionLoad === early.promise
				&& (pendingSessionLoad === null || pendingSessionLoad === early.request)) {
				await early.promise;
				return;
			}
			// Settled: its list is the committed one and still recent.
			if (early.settledAt !== undefined && sessionLoad === null
				&& sessionListCommits === early.commitsBefore + 1
				&& sessionListCommitRequest === _loadSessionsRequestId
				&& _state.sessionsTagFilter === early.tagId
				&& performance.now() - early.settledAt <= SESSION_PREFETCH_REUSE_MS) return;
		}
		await loadSessionsInternal(tagId);
	},

	/**
	 * Start the sidebar's first session-list load as soon as auth allows,
	 * ahead of the rest of the bootstrap. The next loadSessions() for the same
	 * filter (the app page's boot load) awaits it rather than loading again.
	 */
	prefetchSessions(): void {
		if (!earlySessionListEnabled() || sessionLoad || sessionPrefetch) return;
		const tagId = _state.sessionsTagFilter ?? null;
		const commitsBefore = sessionListCommits;
		const promise = loadSessionsInternal(tagId);
		const entry: SessionPrefetch = { promise, tagId, request: pendingSessionLoad, commitsBefore };
		sessionPrefetch = entry;
		void promise.catch(() => {}).finally(() => { entry.settledAt = performance.now(); });
	},

	/**
	 * Sign-out or a different account: the list belongs to the previous one.
	 * Fence its prefetched, queued and in-flight reads, drop its rows, and wait
	 * for this account's first read before the sidebar may call the list empty.
	 */
	resetSessionListForAccountChange(): void {
		++_loadSessionsRequestId;
		sessionAttempt?.abort();
		sessionPrefetch = null;
		pendingSessionLoad = null;
		_loadedSessionPages = INITIAL_SESSION_PAGES;
		// Which chats exist was the previous account's answer.
		watchChats.reset();
		commitSessions([], {
			total: 0, offset: 0, hasMore: false,
			tagFilter: _state.sessionsTagFilter, cursor: null, cursorId: null,
		});
		_update(s => ({ ...s, sessionsLoading: false, sessionsLoadingMore: false, sessionListStatus: 'loading', settledTotal: null }));
	},

	/** True when the page landed and pagination moved on; see loadMoreSessionsInternal. */
	loadMoreSessions(): Promise<boolean> {
		return loadMoreSessionsInternal();
	},

	async loadApiUserSessions() {
		await loadApiUserSessionsInternal();
	},

	async listOpenApiUserSession() {
		await listOpenApiUserSessionInternal();
	},

	async deleteSession(sessionId: string) {
		// Optimistic removal: the row leaves at once, and only it comes back if the
		// server refuses.
		const change = beginRowRemoval(sessionId);
		try {
			await api.delete(`/sessions/${sessionId}`);
		} catch (err) {
			refuseRowRemoval(change);
			await appData.loadSessions();
			throw err;
		}
		acceptRowChange(change);
		// Its watches keep running: list them in every chat at once.
		watchChats.markDeleted(sessionId);
	},

	async renameSession(sessionId: string, title: string) {
		// Optimistic rename. Registering the edit is what keeps a list load that was
		// ALREADY PAGING when the user renamed from committing the pre-rename row and
		// snapping the title back (S12): every commit re-applies it until the server
		// is known to carry it.
		const change = beginRowChange(sessionId, { title });
		try {
			await apiRenameSession(sessionId, title);
		} catch (err) {
			refuseRowChange(change);
			throw err;
		}
		acceptRowChange(change);
	},

	/** Merge a server-pushed field patch (e.g. is_active from a
	 *  user_session_updated WS event) into the matching row without a refetch.
	 *  Returns true when a sidebar row was found and updated. */
	mergeSessionPatch(sessionId: string, patch: Partial<Session>): boolean {
		let found = false;
		_update(s => ({
			...s,
			sessions: s.sessions.map(x => {
				if (x.id !== sessionId) return x;
				found = true;
				return { ...x, ...patch };
			}),
			// A key's chat is not in the sidebar, but its open view reads this row.
			apiUserSessions: s.apiUserSessions.some(x => x.id === sessionId)
				? s.apiUserSessions.map(x => (x.id === sessionId ? { ...x, ...patch } : x))
				: s.apiUserSessions,
		}));
		notePushedFields(sessionId, patch);
		if (found) {
			// The push came FROM the server, so it is confirmed on arrival — but a
			// list load that started before it must not commit the pre-patch row
			// over it (W7). Re-applied until a load started from here on commits.
			recordLocalEdit(sessionId, patch);
			confirmLocalEdits([sessionId]);
		}
		return found;
	},

	/** `snoozedUntil` (an ISO time) settles the chat as snoozed until then; the
	 *  server moves it back to Active at that time. Any other call clears it. */
	async setSessionActive(sessionId: string, isActive: boolean, snoozedUntil?: string | null) {
		// Optimistic Active-membership flip, so the row re-groups between the Active
		// and Recent sections without a full paginated refetch. Registered BEFORE the
		// PATCH resolves: a load already in flight when the user clicked (e.g. the
		// turn-done refresh) carries the PRE-patch row, and re-applying this edit on
		// its commit is what stops the card snapping back into Active for the length
		// of the round-trip. The in-flight load's OTHER rows still land.
		const snooze = isActive ? null : (snoozedUntil ?? null);
		const change = beginRowChange(sessionId, { is_active: isActive, snoozed_until: snooze });

		// Only the waits that exist now are this settle's to dismiss: by the time
		// the PATCH resolves another device may have unsettled the session and
		// started a turn whose new prompt must survive.
		// A snooze keeps them: a needs-you prompt is what wakes a snoozed chat early.
		const promptSnapshot = isActive || snooze ? null : activeSession.snapshotPrompts(sessionId);

		try {
			await apiSetSessionActive(sessionId, isActive, snooze);
		} catch (err) {
			refuseRowChange(change);
			throw err;
		}
		acceptRowChange(change);
		// Settling dismisses the session's pending permission/question on the
		// server (#2324); drop the local copies now rather than waiting for the
		// echoed frame. Unsettle starts fresh, so it clears nothing.
		if (promptSnapshot) activeSession.dismissSettledPrompts(sessionId, promptSnapshot);
		// Reconcile with an authoritative reload.
		await loadSessionsInternal(_state.sessionsTagFilter);
	},

	/** Legacy caller compatibility: normal settlement, never readonly or Stop. */
	async setSessionArchived(sessionId: string, archived: boolean, isActive = false) {
		await this.setSessionActive(sessionId, archived ? false : isActive);
	},

	// ── Search ──────────────────────────────────────────────────────────

	async searchSessions(query: string) {
		await searchSessionsInternal(query);
	},
};

// ─── Derived Convenience Stores (via store-utils createDerived) ─────────────

export const profiles = createDerived(() => _state.profiles);
export const profilesLoaded = createDerived(() => _state.profilesLoaded);
export const projects = createDerived(() => _state.projects);
export const clusterProjects = createDerived(() => _state.clusterProjects);
export const projectCatalogReady = createDerived(() => _state.projectCatalogReady);
export const clusterCatalogIncomplete = createDerived(() => _state.clusterCatalogIncomplete);
export const sessions = createDerived(() => _state.sessions);
export const sessionsTagFilter = createDerived(() => _state.sessionsTagFilter);
/** True when the server has more session pages behind the loaded ones — drives
 *  the sidebar's explicit "load more" shelf now that the initial load is capped. */
export const sessionsHasMore = createDerived(() => _state.sessionsHasMore);
export const settledTotal = createDerived(() => _state.settledTotal);
export const sessionListStatus = createDerived(() => _state.sessionListStatus);
export const sessionsLoadingMore = createDerived(() => _state.sessionsLoadingMore);
export const apiUserSessions = createDerived(() => _state.apiUserSessions);
