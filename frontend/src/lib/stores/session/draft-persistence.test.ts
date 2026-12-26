import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { parkDrafts, readDraft, takeParkedDrafts, writeDraft } from './draft-persistence';

/**
 * Composer draft persistence — per-tab sessionStorage mirror of the debounced
 * chat draft, so a reload (e.g. a silent PWA update) doesn't wipe in-progress
 * text. These tests pin the key scheme, the empty-clears / migrate behaviour,
 * and that every storage failure degrades to a silent no-op.
 */

beforeEach(() => {
	sessionStorage.clear();
	localStorage.clear();
	delete window.__SHUFFLE_MOBILE__;
});

afterEach(() => {
	vi.restoreAllMocks();
});

describe('draft-persistence · write / read', () => {
	it('persists and reads back a draft for a session', () => {
		writeDraft('sess-1', 'hello world');
		expect(sessionStorage.getItem('__aihub_draft_sess-1')).toBe('hello world');
		expect(readDraft('sess-1')).toBe('hello world');
	});

	it('persists a new-chat draft under the _new slot', () => {
		writeDraft(null, 'draft with no session yet');
		expect(sessionStorage.getItem('__aihub_draft_new')).toBe('draft with no session yet');
		expect(readDraft(null)).toBe('draft with no session yet');
	});

	it('clears the entry when written with empty text', () => {
		writeDraft('sess-2', 'something');
		writeDraft('sess-2', '');
		expect(sessionStorage.getItem('__aihub_draft_sess-2')).toBeNull();
		expect(readDraft('sess-2')).toBeNull();
	});

	it('migrates away from the _new slot once a real session id is used', () => {
		writeDraft(null, 'started in new chat');
		expect(readDraft(null)).toBe('started in new chat');

		writeDraft('sess-real', 'now on a real session');
		expect(readDraft('sess-real')).toBe('now on a real session');
		// The stale _new slot is removed so it can't leak back.
		expect(sessionStorage.getItem('__aihub_draft_new')).toBeNull();
	});
});

describe('draft-persistence · storage failures are silent no-ops', () => {
	it('readDraft returns null when getItem throws', () => {
		vi.spyOn(Storage.prototype, 'getItem').mockImplementation(() => {
			throw new DOMException('denied');
		});
		expect(readDraft('sess-5')).toBeNull();
	});

	it('writeDraft swallows a setItem quota error', () => {
		vi.spyOn(Storage.prototype, 'setItem').mockImplementation(() => {
			throw new DOMException('QuotaExceededError');
		});
		expect(() => writeDraft('sess-6', 'x')).not.toThrow();
	});
});

describe('draft-persistence · the phone app opens a new page for each worker', () => {
	const inApp = () => { window.__SHUFFLE_MOBILE__ = { apiOrigin: 'https://pc.test', token: 'shc_test' }; };
	/** The app closes the page, and later opens another on the same worker. */
	const newPage = () => sessionStorage.clear();

	it('gives the drafts back once, and never over one typed since', () => {
		inApp();
		writeDraft('s1', 'in a chat');
		writeDraft(null, 'a new chat');
		parkDrafts();
		newPage();
		writeDraft('s1', 'typed since');
		takeParkedDrafts();
		expect([readDraft(null), readDraft('s1')]).toEqual(['a new chat', 'typed since']);
		newPage();
		takeParkedDrafts();
		expect(readDraft(null)).toBeNull();
	});

	it('forgets an old one, and ignores what is not a draft', () => {
		inApp();
		const key = 'ai-shuffle:parked-drafts';
		for (const raw of [
			JSON.stringify({ at: Date.now() - 8 * 24 * 3600 * 1000, drafts: { __aihub_draft_new: 'old' } }),
			JSON.stringify({ at: Date.now(), drafts: { __aihub_draft_new: 5, other: 'x' } }), '{broken', 'null'
		]) {
			localStorage.setItem(key, raw);
			expect(() => takeParkedDrafts()).not.toThrow();
			expect([readDraft(null), sessionStorage.getItem('other')]).toEqual([null, null]);
		}
	});

	it('leaves a browser alone: its tabs keep their own', () => {
		writeDraft(null, 'in this tab');
		parkDrafts();
		expect(localStorage.length).toBe(0);
	});
});
