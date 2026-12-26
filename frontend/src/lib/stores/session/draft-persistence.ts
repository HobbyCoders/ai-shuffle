/**
 * Composer draft persistence (per-tab).
 *
 * The chat composer draft normally lives only in an in-memory Map
 * (SessionEphemeralCache), so a full page reload — e.g. a silent PWA
 * service-worker update — wipes whatever the user was mid-way through typing.
 * This module mirrors the (already debounced) draft into `sessionStorage` so it
 * survives a reload.
 *
 * `sessionStorage` (NOT `localStorage`) is deliberate: every tab has its own
 * `sessionStorage`, matching the app's per-tab active session, whereas
 * `localStorage` is shared across tabs and would let drafts leak between them.
 *
 * Every access is wrapped in try/catch: storage can throw (quota exceeded, or
 * privacy modes where storage is disabled), and a persistence failure must
 * never break the composer — all helpers degrade to silent no-ops.
 */

/** Every draft and unsent message this page keeps starts with it. */
export const DRAFT_PREFIX = '__aihub_draft_';
/** Slot used before a real session id exists (the "new chat" composer). */
const NEW_KEY = '__aihub_draft_new';

/** sessionStorage key for a session's draft, or the "new chat" slot when null. */
export function draftKey(sessionId: string | null): string {
	return sessionId ? `${DRAFT_PREFIX}${sessionId}` : NEW_KEY;
}

/** Read a persisted draft. Returns null when absent or on any storage error. */
export function readDraft(sessionId: string | null): string | null {
	try {
		if (typeof sessionStorage === 'undefined') return null;
		return sessionStorage.getItem(draftKey(sessionId));
	} catch {
		return null;
	}
}

/**
 * Persist (or clear) a draft.
 *
 * Empty / whitespace-only text clears the entry instead of storing it. When a
 * draft is saved for a real session (non-null id) the stale `__aihub_draft_new`
 * slot is removed too, so a draft that started life in the "new chat" composer
 * migrates cleanly to its session once one exists. An editor that already owns
 * a real session can opt out: the New Chat slot is then an unrelated draft.
 */
export function writeDraft(sessionId: string | null, text: string, options: { preserveNewChat?: boolean } = {}): void {
	try {
		if (typeof sessionStorage === 'undefined') return;
		const key = draftKey(sessionId);
		if (!text || !text.trim()) {
			sessionStorage.removeItem(key);
		} else {
			sessionStorage.setItem(key, text);
		}
		// Migrate away from the new-chat slot once a real session id exists.
		if (sessionId && !options.preserveNewChat) sessionStorage.removeItem(NEW_KEY);
	} catch {
		// Storage unavailable / quota exceeded — silent no-op.
	}
	draftsChanged();
}

let changed: (() => void) | null = null;

/** Hear every change to a stored draft or unsent message (parked-drafts.ts). */
export function onDraftsChanged(heard: () => void): void {
	changed = heard;
}

/** A draft key was written or removed. */
export function draftsChanged(): void {
	changed?.();
}

/**
 * The composer's save still waiting in its draft debounce, if any. A composer
 * mounting in its place runs it before seeding itself: Svelte can mount the
 * replacement before the old composer's onDestroy saves (#811).
 */
let pendingSave: (() => void) | null = null;

export function holdPendingDraft(save: () => void): void {
	pendingSave = save;
}

export function releasePendingDraft(save: () => void): void {
	if (pendingSave === save) pendingSave = null;
}

/** Save a composer's debounced text now (no-op when nothing is waiting). */
export function flushPendingDraft(): void {
	const save = pendingSave;
	pendingSave = null;
	save?.();
}
