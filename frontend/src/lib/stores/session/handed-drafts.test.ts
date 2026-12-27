import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

vi.mock('$lib/api/auth', () => ({ logout: vi.fn(async () => {}), getAuthStatus: vi.fn(async () => ({ authenticated: false })) }));

import { auth } from '../auth.svelte';
import { sessionEphemeralCache } from '../session-cache';
import { bindSessionOwner } from '../session-owner';
import { holdPendingDraft, readDraft, writeDraft } from './draft-persistence';
import { dropHandedDrafts, handOverDrafts, takeHandedDrafts } from './handed-drafts';
import { pendingQueue } from './pending-queue';

const KEY = 'ai-shuffle:parked-drafts';
const SLOT = 'ai-shuffle-active-session';
const SAM = 'admin:sam';
const place = { project: 'garden', projectV2Id: 'v2', workspaceProjectIds: ['shed'] };
const compose = { sessionId: null, ...place };
const chat = { sessionId: 's1', project: 'other' };
const drafts = () => [readDraft(null), readDraft('s1')];

/** The app closes this page, and later opens another one on this worker. */
function newPage(search = '') {
	pendingQueue.reset(null, true); // What is in memory goes with the page.
	sessionStorage.clear();
	sessionEphemeralCache.clear();
	window.history.replaceState(null, '', `/${search}`);
}
/** What live-sync does with a sign-in answer. */
function signIn(who: string | null) {
	bindSessionOwner(undefined, who, localStorage.getItem('ai-shuffle-preferences-owner'));
	return who && takeHandedDrafts(who);
}

beforeEach(() => {
	localStorage.clear();
	newPage();
	window.__SHUFFLE_MOBILE__ = { apiOrigin: 'https://pc.test', token: 'shc_test' };
	signIn(SAM);
});
afterEach(() => {
	vi.restoreAllMocks();
	delete window.__SHUFFLE_MOBILE__;
});

describe('unsent drafts on the way to another worker and back', () => {
	it('come back once, the new chat with its project', () => {
		writeDraft('s1', 'in a chat');
		writeDraft(null, 'plan the');
		holdPendingDraft(() => writeDraft(null, 'plan the beds')); // The last keystrokes.
		handOverDrafts(compose);
		newPage();
		expect(signIn(SAM)).toEqual({ draft: 'plan the beds', ...place });
		expect(drafts()).toEqual(['plan the beds', 'in a chat']);
		expect(JSON.parse(sessionStorage.getItem(SLOT)!)).toEqual({ sessionId: null, ...place });
		newPage();
		signIn(SAM);
		expect([...drafts(), sessionStorage.getItem(SLOT)]).toEqual([null, null, null]);
	});

	it('include a new chat waiting behind an open one, but not once it was sent', () => {
		sessionEphemeralCache.save('__new_chat__', { ...place, draft: 'plan the beds' } as never);
		writeDraft('s1', 'an answer');
		handOverDrafts(chat);
		expect(JSON.parse(localStorage.getItem(KEY)!).newChat).toEqual({ draft: 'plan the beds', ...place });
		sessionEphemeralCache.remove('__new_chat__');
		handOverDrafts(chat);
		newPage();
		signIn(SAM);
		expect([...drafts(), sessionStorage.getItem(SLOT)]).toEqual([null, 'an answer', null]);
	});

	it('keep Away with the new chat it was picked for, open or waiting behind another', () => {
		writeDraft(null, 'plan the beds');
		handOverDrafts({ ...compose, newChatAway: true });
		newPage();
		expect(signIn(SAM)).toEqual({ draft: 'plan the beds', ...place, newChatAway: true });
		expect(JSON.parse(sessionStorage.getItem(SLOT)!)).toMatchObject({ sessionId: null, newChatAway: true });

		newPage();
		signIn(SAM);
		sessionEphemeralCache.save('__new_chat__', { ...place, draft: 'plan the beds', newChatAway: true } as never);
		handOverDrafts(chat);
		newPage();
		expect(signIn(SAM)).toMatchObject({ newChatAway: true });
	});

	it('include words kept for New chat, in its draft, so the next page opens on it and no other chat takes them', () => {
		const doc = (text: string) => JSON.stringify({ type: 'doc', content: [{ type: 'paragraph', content: [{ type: 'text', text }] }] });
		const texts = (draft: string | null) => (JSON.parse(draft ?? '{}').content ?? []).map((p: { content: { text: string }[] }) => p.content[0].text);
		const keep = () => pendingQueue.keepWords({ doc: doc('refused'), at: 1, away: true });
		// Behind an open chat, with nothing typed in New chat.
		sessionEphemeralCache.save('__new_chat__', { ...place, draft: '' } as never);
		keep();
		handOverDrafts(chat);
		expect(pendingQueue.hasKeptWords()).toBe(true); // The page may stay after all.
		newPage();
		expect(signIn(SAM)).toEqual({ draft: doc('refused'), ...place, newChatAway: true });
		expect(readDraft(null)).toBe(doc('refused'));
		expect(JSON.parse(sessionStorage.getItem(SLOT)!)).toEqual({ sessionId: null, ...place, newChatAway: true });
		expect(pendingQueue.hasKeptWords()).toBe(false); // Once, not twice.

		// In front of what was typed since.
		newPage();
		signIn(SAM);
		sessionEphemeralCache.save('__new_chat__', { ...place, draft: doc('typed') } as never);
		keep();
		handOverDrafts(chat);
		newPage();
		signIn(SAM);
		expect(texts(readDraft(null))).toEqual(['refused', 'typed']);

		newPage();
		signIn(SAM);
		keep();
		handOverDrafts(chat);
		newPage();
		signIn('admin:alex');
		expect([readDraft(null), pendingQueue.hasKeptWords()]).toEqual([null, false]);
	});

	it('hand the new chat to "New chat" when a link opens another one first', () => {
		writeDraft(null, 'plan the beds');
		handOverDrafts(compose);
		newPage('?session=s1');
		expect(signIn(SAM)).toEqual({ draft: 'plan the beds', ...place });
		expect(sessionStorage.getItem(SLOT)).toBeNull();
	});

	it('leave out what is empty or being sent', () => {
		writeDraft(null, '{"type":"doc","content":[{"type":"paragraph"}]}');
		sessionStorage.setItem('__aihub_draft_pending-send:s1:1', '{"doc":"x"}');
		sessionStorage.setItem('__aihub_draft_worktree-opening', '{"id":"x"}');
		handOverDrafts(compose);
		expect(localStorage.getItem(KEY)).toBeNull();
	});

	it('wait through a sign-in check that fails or says expired', () => {
		localStorage.setItem('ai-shuffle-preferences-owner', SAM);
		writeDraft(null, 'plan the beds');
		handOverDrafts(compose);
		newPage();
		signIn(null);
		expect(readDraft(null)).toBeNull();
		signIn(SAM);
		expect(readDraft(null)).toBe('plan the beds');
	});

	it('are gone for another account, and once signed out', async () => {
		const alex = () => {
			newPage();
			signIn('admin:alex');
			expect([readDraft(null), sessionStorage.getItem(SLOT)]).toEqual([null, null]);
		};
		for (const leave of [alex, () => auth.logout()]) {
			newPage();
			signIn(SAM);
			writeDraft(null, 'private');
			handOverDrafts(compose);
			expect(localStorage.getItem(KEY)).toContain('private');
			await leave();
			expect(localStorage.getItem(KEY)).toBeNull();
			newPage();
			signIn(SAM);
			expect(readDraft(null)).toBeNull();
		}
	});

	it('are not mixed into a page that has its own, and stay with one that did not close', () => {
		writeDraft(null, 'plan the beds');
		handOverDrafts(compose);
		newPage();
		sessionStorage.setItem(SLOT, '{"sessionId":null,"project":"q"}');
		signIn(SAM);
		expect([readDraft(null), sessionStorage.getItem(SLOT)]).toEqual([null, '{"sessionId":null,"project":"q"}']);
		writeDraft(null, 'again');
		handOverDrafts(compose);
		dropHandedDrafts();
		expect(localStorage.getItem(KEY)).toBeNull();
		// Another page's copy is not this one's to drop.
		localStorage.setItem(KEY, 'theirs');
		dropHandedDrafts();
		expect(localStorage.getItem(KEY)).toBe('theirs');
	});

	it('never break the page: an old, broken or blocked copy is none', () => {
		for (const raw of ['{broken', 'null', '5', '{"at":1,"drafts":{"__aihub_draft_new":"old"}}', JSON.stringify({ owner: SAM })]) {
			newPage();
			localStorage.setItem(KEY, raw);
			expect(signIn(SAM)).toBeNull();
			expect([readDraft(null), localStorage.getItem(KEY)]).toEqual([null, null]);
		}
		writeDraft(null, 'x');
		vi.spyOn(Storage.prototype, 'setItem').mockImplementation(() => { throw new Error('full'); });
		expect(() => handOverDrafts(compose)).not.toThrow();
	});

	it('do not exist in a browser tab, sign-out included', async () => {
		delete window.__SHUFFLE_MOBILE__;
		writeDraft(null, 'in this tab');
		const theirs = JSON.stringify({ owner: SAM, chats: { __aihub_draft_s1: 'theirs' }, newChat: null });
		localStorage.setItem(KEY, theirs);
		handOverDrafts(compose);
		dropHandedDrafts();
		await auth.logout();
		sessionStorage.clear(); // A page of its own would take it.
		takeHandedDrafts(SAM);
		expect([localStorage.getItem(KEY), ...drafts()]).toEqual([theirs, null, null]);
	});
});
