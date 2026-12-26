/**
 * Drafts that outlive their page (the phone app only).
 *
 * The app opens a new page for each worker and for some notifications, and a
 * closed page takes its sessionStorage with it. So every page keeps a copy of
 * its drafts in localStorage, which is per worker. The rules:
 *
 *  - A page writes only its own copy, and again on every change, so a sent
 *    draft leaves it at once.
 *  - The copy names its account. It is given back only once that account's
 *    sign-in is confirmed. A failed or expired sign-in leaves it alone, another
 *    account's sign-in removes it, and so does signing out.
 *  - A page holds a Web Lock while it lives. Another page's copy is taken only
 *    when that lock is gone: a page kept for a voice call still has its drafts
 *    on screen. Without Web Locks nobody can tell, so nothing is taken.
 *  - A draft this page already has wins; the other waits for a later page.
 *
 * The new chat's draft comes with its place (project, branch, worktree) and with
 * the chat the page had open. A page that starts without one takes the draft it
 * finds for the first chat it opens.
 */
import { isBundledMobile } from '$lib/api/runtime';
import { INIT_GEN_KEY, TAB_ACTIVE_SESSION_KEY } from '../device-id';
import { sessionEphemeralCache, type SessionEphemeral } from '../session-cache';
import { getPersistedDeviceIntent } from '../worker-selection';
import { hasComposerDraft } from './composer-suggestion';
import { DRAFT_PREFIX, draftKey, flushPendingDraft, onDraftsChanged } from './draft-persistence';
import { OPENING_KEY } from './worktree-opening';

/** Also the name of the lock the page holds, with its id. */
const PARKED = 'ai-shuffle:parked-drafts:';
/** One copy without an owner, from before there was one per page. */
const UNOWNED = 'ai-shuffle:parked-drafts';
const PAGE_KEY = 'ai-shuffle:draft-page';
const NEW_CHAT = '__new_chat__';

interface Parked {
	at: number;
	owner: string;
	/** The page's navigation count: an opening is only recovered at its own. */
	generation: number;
	drafts: Record<string, string>;
	/** With a new chat's draft: the page's open chat as it saved it, and where that draft runs. */
	open?: Record<string, unknown> | null;
	place?: Partial<SessionEphemeral> | null;
}

let owner: string | null = null;
let ownKey: string | null = null;

/** Kept across a reload of the same page. */
function ownCopy(): string {
	if (ownKey) return ownKey;
	const fresh = `${Date.now()}-${Math.random().toString(36).slice(2)}`;
	let id = fresh;
	try {
		id = sessionStorage.getItem(PAGE_KEY) ?? fresh;
		sessionStorage.setItem(PAGE_KEY, id);
	} catch { /* This page has no drafts to keep either. */ }
	return (ownKey = PARKED + id);
}

function parse(raw: string | null): Record<string, unknown> | null {
	try {
		const value: unknown = JSON.parse(raw ?? 'null');
		return value && typeof value === 'object' ? value as Record<string, unknown> : null;
	} catch {
		return null;
	}
}

function read(key: string): Parked | null {
	const value = parse(localStorage.getItem(key)) as Partial<Parked> | null;
	return value && typeof value.owner === 'string' && value.drafts && typeof value.drafts === 'object' ? value as Parked : null;
}

/** An emptied composer saves an empty document: that is no draft. */
const holdsWords = (text: string | null) => text !== null && hasComposerDraft(text);
const needsPlace = (drafts: Record<string, string>) => draftKey(null) in drafts || OPENING_KEY in drafts;
const generationNow = () => Number(sessionStorage.getItem(INIT_GEN_KEY) ?? 0);

/** Make this page's copy say what the page holds. */
function save(): void {
	if (!owner) return;
	try {
		const drafts: Record<string, string> = {};
		for (const key of Object.keys(sessionStorage)) {
			const text = key.startsWith(DRAFT_PREFIX) ? sessionStorage.getItem(key) : null;
			if (text !== null && holdsWords(text)) drafts[key] = text;
		}
		const open = parse(sessionStorage.getItem(TAB_ACTIVE_SESSION_KEY));
		// Behind an open chat the new chat waits in memory; typing in that chat clears its stored draft.
		const place = open?.sessionId ? sessionEphemeralCache.restore(NEW_CHAT) : open;
		if (open?.sessionId && holdsWords(place?.draft as string ?? null)) drafts[draftKey(null)] ??= place!.draft as string;
		if (!Object.keys(drafts).length) return localStorage.removeItem(ownCopy());
		const copy: Parked = { at: Date.now(), owner, generation: generationNow(), drafts, ...(needsPlace(drafts) ? { open, place } : {}) };
		localStorage.setItem(ownCopy(), JSON.stringify(copy));
	} catch {
		// Blocked or full: the last copy that fitted stays. A sent draft makes it smaller, so that always fits.
	}
}

/** Put a copy's drafts in this page. Returns those it could not take. */
function giveBack(copy: Parked): Record<string, string> {
	const left: Record<string, string> = {};
	for (const [key, text] of Object.entries(copy.drafts)) {
		if (!key.startsWith(DRAFT_PREFIX) || typeof text !== 'string') continue;
		const held = sessionStorage.getItem(key);
		if (held === text) continue;
		if (holdsWords(held)) { left[key] = text; continue; }
		try {
			const note = key === OPENING_KEY ? parse(text) : null;
			sessionStorage.setItem(key, note && note.generation === copy.generation
				? JSON.stringify({ ...note, generation: generationNow() }) : text);
		} catch {
			left[key] = text;
		}
	}
	const { open, place } = copy;
	if (needsPlace(copy.drafts) && !needsPlace(left)) {
		// "New chat" and a page that starts on it each read the place from their own store.
		if (place && typeof place === 'object' && !sessionEphemeralCache.has(NEW_CHAT)) {
			sessionEphemeralCache.save(NEW_CHAT, { deviceIntent: getPersistedDeviceIntent(), ...place, title: 'New Chat',
				draft: copy.drafts[draftKey(null)] ?? '', scrollTop: 0 } as SessionEphemeral);
		}
		if (open && typeof open === 'object' && sessionStorage.getItem(TAB_ACTIVE_SESSION_KEY) === null) {
			try { sessionStorage.setItem(TAB_ACTIVE_SESSION_KEY, JSON.stringify(open)); } catch { /* "New chat" still has it. */ }
		}
	}
	return left;
}

/**
 * Who is signed in, once that is known (live-sync). This page's own copy comes
 * back at once: a failed or expired sign-in clears the page, not the copy.
 * True when it did, so the page's open chat may have come back too.
 */
export function bindParkedDrafts(next: string | null): boolean {
	if (!isBundledMobile()) return false;
	owner = next;
	if (!next) return false;
	try {
		const own = read(ownCopy());
		// What the page holds is newer than its copy. Unreadable storage keeps the copy instead.
		const back = own?.owner === next;
		if (back) giveBack(own!);
		save();
		return back;
	} catch {
		owner = null;
		return false;
	}
}

/** Take back what closed pages of this account left. Await it before a composer mounts. True when there was any. */
export async function takeParkedDrafts(): Promise<boolean> {
	const who = owner;
	let back = false;
	if (!who || !navigator.locks) return back;
	try {
		// Another page doing the same right now takes them; never wait for it.
		await navigator.locks.request(`${UNOWNED}-taking`, { ifAvailable: true }, async (mine) => {
			if (!mine) return;
			const { held = [], pending = [] } = await navigator.locks.query();
			if (owner !== who) return;
			const alive = new Set([...held, ...pending].map((lock) => lock.name));
			const closed = Object.keys(localStorage)
				.filter((key) => key.startsWith(PARKED) && key !== ownCopy() && !alive.has(key))
				.map((key) => ({ key, copy: read(key) }))
				.sort((a, b) => (b.copy?.at ?? 0) - (a.copy?.at ?? 0));
			for (const { key, copy } of closed) {
				if (copy?.owner === who) back = true;
				const left = copy?.owner === who ? giveBack(copy) : {};
				if (copy && Object.keys(left).length) localStorage.setItem(key, JSON.stringify({ ...copy, drafts: left }));
				else localStorage.removeItem(key);
			}
			save();
		});
	} catch { /* Storage or locks refused: the copies wait for the next page. */ }
	return back;
}

/** This page is about to go: what is still being typed counts too. */
export function parkDrafts(): void {
	flushPendingDraft();
	save();
}

/** Signing out: nobody's draft stays on this phone. */
export function discardParkedDrafts(): void {
	owner = null;
	try {
		for (const key of Object.keys(localStorage)) if (key.startsWith(PARKED)) localStorage.removeItem(key);
	} catch { /* Blocked storage holds none. */ }
}

/** Once per page, before anything else reads a draft. */
export function keepDraftsAcrossPages(): void {
	if (!isBundledMobile()) return;
	// Held until the page is gone.
	void navigator.locks?.request(ownCopy(), () => new Promise(() => {})).catch(() => {});
	try { localStorage.removeItem(UNOWNED); } catch { /* See save. */ }
	onDraftsChanged(save);
	document.addEventListener('visibilitychange', () => { if (document.visibilityState === 'hidden') parkDrafts(); });
}
