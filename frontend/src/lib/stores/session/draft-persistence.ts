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

import { hasComposerDraft } from './composer-suggestion';

const PREFIX = '__aihub_draft_';
/** Slot used before a real session id exists (the "new chat" composer). */
const NEW_KEY = '__aihub_draft_new';

/** sessionStorage key for a session's draft, or the "new chat" slot when null. */
export function draftKey(sessionId: string | null): string {
	return sessionId ? `${PREFIX}${sessionId}` : NEW_KEY;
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
	// An emptied New Chat editor (an empty document, not '') discarded its draft.
	if (!sessionId && !hasComposerDraft(text)) markNewChatDraftNeedsPick(false);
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

/** Remove a persisted draft (message sent, or draft intentionally cleared). */
export function clearDraft(sessionId: string | null): void {
	if (!sessionId) markNewChatDraftNeedsPick(false);
	try {
		if (typeof sessionStorage === 'undefined') return;
		sessionStorage.removeItem(draftKey(sessionId));
	} catch {
		// Storage unavailable — silent no-op.
	}
}

/**
 * The New Chat draft's project was found gone before its first send: it waits
 * on the user's pick, across leaving New Chat and reloads, and goes with the
 * draft when that is discarded. Tab-only like the draft itself; held in memory
 * too for when storage is unavailable.
 */
const NEW_NEEDS_PICK_KEY = '__aihub_draft_new_needs_pick';
let newChatNeedsPick = false;
// A write or removal that failed (quota) leaves storage stale while it still
// reads: this tab's own decision answers until a later one is stored.
let needsPickStorageStale = false;

export function newChatDraftNeedsPick(): boolean {
	if (needsPickStorageStale) return newChatNeedsPick;
	try {
		if (typeof sessionStorage !== 'undefined') return sessionStorage.getItem(NEW_NEEDS_PICK_KEY) === '1';
	} catch {
		// Storage unavailable: the in-memory copy answers.
	}
	return newChatNeedsPick;
}

export function markNewChatDraftNeedsPick(needsPick: boolean): void {
	newChatNeedsPick = needsPick;
	try {
		if (typeof sessionStorage === 'undefined') return;
		if (needsPick) sessionStorage.setItem(NEW_NEEDS_PICK_KEY, '1');
		else sessionStorage.removeItem(NEW_NEEDS_PICK_KEY);
		needsPickStorageStale = false;
	} catch {
		needsPickStorageStale = true;
	}
}
