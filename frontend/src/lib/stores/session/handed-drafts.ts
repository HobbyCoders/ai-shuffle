/**
 * Unsent drafts across a switch to another worker and back (the phone app only).
 *
 * The app closes this page to show another worker, and the page's
 * sessionStorage goes with it. So on the way out the page leaves one copy in
 * localStorage, which is per worker, and the next page here takes it, once.
 * The copy names its account: another one's sign-in removes it, and so does
 * signing out. A sign-in check that fails says nothing and leaves it alone.
 */
import { isBundledMobile } from '$lib/api/runtime';
import { TAB_ACTIVE_SESSION_KEY } from '../device-id';
import { sessionEphemeralCache } from '../session-cache';
import { TAB_SESSION_OWNER_KEY } from '../session-owner';
import { joinDrafts } from '$lib/components/chat/tiptap/serialization';
import { hasComposerDraft } from './composer-suggestion';
import { draftKey, flushPendingDraft, readDraft } from './draft-persistence';
import { pendingQueue } from './pending-queue';

const HANDED_KEY = 'ai-shuffle:parked-drafts';
/** A chat's own draft: not the new chat's or the words kept for it, nor the notes of sends under way. */
const CHAT_DRAFT = /^__aihub_draft_(?!new$|kept-words$|worktree-opening$|pending-send:)/;

/** A new chat's words, the project they are for and its Away: one thing. */
export interface HandedNewChat {
	draft: string;
	project: string;
	projectV2Id: string | null;
	workspaceProjectIds: string[];
	newChatAway?: boolean;
}

/** Whether the copy there is this page's own. */
let mine = false;

/** This page is about to close for another worker: leave its drafts, as they are now. */
export function handOverDrafts(open: Partial<HandedNewChat> & { sessionId: string | null }): void {
	if (!isBundledMobile()) return;
	flushPendingDraft();
	try {
		const owner = JSON.parse(sessionStorage.getItem(TAB_SESSION_OWNER_KEY) ?? 'null');
		const chats = Object.fromEntries(Object.entries(sessionStorage).filter(([key, text]) => CHAT_DRAFT.test(key) && hasComposerDraft(text)));
		// Behind an open chat, the new chat waits in memory, and typing in that chat may have cleared its stored words.
		const waiting = open.sessionId ? sessionEphemeralCache.restore('__new_chat__') : null;
		const { project = '', projectV2Id = null, workspaceProjectIds = [], newChatAway = false } = open.sessionId ? waiting ?? {} : open;
		const typed = hasComposerDraft(waiting?.draft) ? waiting!.draft : readDraft(null) ?? '';
		// Words still kept for the new chat go in its draft, so the next page opens on it.
		const kept = pendingQueue.peekKeptWords();
		const drafts = [...kept.map(({ doc }) => doc), typed].filter(hasComposerDraft);
		const draft = drafts.length ? drafts.reduce((earlier, later) => joinDrafts(earlier, later)) : '';
		const away = newChatAway || kept.some(words => words.away);
		const newChat = draft ? { draft, project, projectV2Id, workspaceProjectIds, ...(away ? { newChatAway: true } : {}) } : null;
		dropHandedDrafts();
		if (!owner || !(newChat || Object.keys(chats).length)) return;
		localStorage.setItem(HANDED_KEY, JSON.stringify({ owner, chats, newChat }));
		mine = true;
	} catch { /* Blocked or full: a switch loses the drafts, as closing the app does. */ }
}

/** This page stays after all: its drafts are its own again. */
export function dropHandedDrafts(): void {
	if (mine) discardHandedDrafts();
}

/** Signing out: nobody's draft stays on this phone. */
export function discardHandedDrafts(): void {
	if (!isBundledMobile()) return;
	mine = false;
	try { localStorage.removeItem(HANDED_KEY); } catch { /* Blocked storage holds none. */ }
}

/**
 * An account is signed in, and no composer has read a draft yet. Returns the
 * new chat, for the store to hold before anything can start another.
 */
export function takeHandedDrafts(owner: string): HandedNewChat | null {
	if (!isBundledMobile()) return null;
	try {
		const raw = localStorage.getItem(HANDED_KEY);
		discardHandedDrafts();
		const copy = JSON.parse(raw ?? 'null');
		// A page that has drafts or a chat of its own is not a new one: it keeps those, unmixed.
		const used = Object.keys(sessionStorage).some((key) => key === draftKey(null) || key === TAB_ACTIVE_SESSION_KEY || CHAT_DRAFT.test(key));
		if (copy?.owner !== owner || used) return null;
		for (const [key, text] of Object.entries(copy.chats)) sessionStorage.setItem(key, text as string);
		if (!copy.newChat) return null;
		const { draft, ...place }: HandedNewChat = copy.newChat;
		sessionStorage.setItem(draftKey(null), draft);
		// What a reload of the page it was typed in finds, unless a link opens another chat.
		if (!new URLSearchParams(window.location.search).has('session')) {
			sessionStorage.setItem(TAB_ACTIVE_SESSION_KEY, JSON.stringify({ sessionId: null, ...place }));
		}
		return copy.newChat;
	} catch { /* Unreadable or blocked: there is nothing to take. */ }
	return null;
}
