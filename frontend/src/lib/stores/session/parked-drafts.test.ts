import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

/**
 * Drafts across the phone app's pages. A page here is a fresh set of modules
 * with its own sessionStorage; localStorage and the locks are the worker's, so
 * several pages can be open at once.
 */
type Held = { name: string; page: number };
let locks: Held[] = [];
let opened = 0;
let onScreen = 0;
const tabs = new Map<number, Record<string, string>>();

const fakeLocks = {
	request(name: string, second: unknown, third?: unknown) {
		const run = (third ?? second) as (lock: unknown) => Promise<unknown>;
		if ((second as { ifAvailable?: boolean }).ifAvailable && locks.some((l) => l.name === name)) return run(null);
		const mine = { name, page: onScreen };
		locks.push(mine);
		return Promise.resolve(run(mine)).finally(() => { locks = locks.filter((l) => l !== mine); });
	},
	query: async () => ({ held: locks.map(({ name }) => ({ name })), pending: [] })
};

function show(id: number) {
	if (onScreen) tabs.set(onScreen, { ...sessionStorage });
	sessionStorage.clear();
	for (const [key, value] of Object.entries(tabs.get(id) ?? {})) sessionStorage.setItem(key, value);
	onScreen = id;
}

async function openPage(id = ++opened) {
	show(id);
	vi.resetModules();
	const parked = await import('./parked-drafts');
	const drafts = await import('./draft-persistence');
	const { sessionEphemeralCache: cache } = await import('../session-cache');
	const { bindSessionOwner } = await import('../session-owner');
	parked.keepDraftsAcrossPages();
	return {
		parked, drafts, cache,
		show: () => show(id),
		/** What live-sync does with a sign-in answer, then what the page waits for. */
		async signIn(who: string | null, previous?: string | null) {
			bindSessionOwner(previous, who, localStorage.getItem('ai-shuffle-preferences-owner'));
			parked.bindParkedDrafts(who);
			if (!who) return;
			localStorage.setItem('ai-shuffle-preferences-owner', who);
			await parked.takeParkedDrafts();
		},
		close() {
			show(id);
			parked.parkDrafts();
			tabs.delete(id);
			sessionStorage.clear();
			onScreen = 0;
			locks = locks.filter((l) => l.page !== id);
		},
		/** The same page again: its storage stays, its lock and its memory do not. */
		reload() {
			parked.parkDrafts();
			locks = locks.filter((l) => l.page !== id);
			return openPage(id);
		}
	};
}
const compose = (extra = {}) => JSON.stringify({ sessionId: null, mode: 'code', project: 'garden', projectV2Id: 'v2', worktreeBranch: 'beds', ...extra });
const copies = () => Object.keys(localStorage).filter((key) => key.startsWith('ai-shuffle:parked-drafts:'));

beforeEach(() => {
	sessionStorage.clear();
	localStorage.clear();
	tabs.clear();
	locks = [];
	onScreen = 0;
	window.__SHUFFLE_MOBILE__ = { apiOrigin: 'https://pc.test', token: 'shc_test' };
	Object.defineProperty(navigator, 'locks', { configurable: true, value: fakeLocks });
});
afterEach(() => {
	vi.restoreAllMocks();
	delete window.__SHUFFLE_MOBILE__;
	Reflect.deleteProperty(navigator, 'locks');
});

describe('a draft on the way to another worker and back', () => {
	it('comes back once, and never over one typed since', async () => {
		const a = await openPage();
		await a.signIn('admin:sam');
		a.drafts.writeDraft('s1', 'in a chat');
		a.drafts.writeDraft(null, 'a new chat');
		a.close();
		const b = await openPage();
		expect(b.drafts.readDraft(null)).toBeNull();
		await b.signIn('admin:sam');
		expect([b.drafts.readDraft(null), b.drafts.readDraft('s1')]).toEqual(['a new chat', 'in a chat']);
		// Sent here: it is gone for good, however this page ends.
		b.drafts.writeDraft(null, '');
		locks = [];
		const c = await openPage();
		await c.signIn('admin:sam');
		expect([c.drafts.readDraft(null), c.drafts.readDraft('s1')]).toEqual([null, 'in a chat']);
	});

	it('waits when this page already has another one, and an emptied composer is not one', async () => {
		const a = await openPage();
		await a.signIn('admin:sam');
		a.drafts.writeDraft('s1', 'earlier');
		a.drafts.writeDraft('s2', 'kept');
		a.close();
		const b = await openPage();
		b.drafts.writeDraft('s1', 'typed since');
		b.drafts.writeDraft('s2', '{"type":"doc","content":[{"type":"paragraph"}]}');
		await b.signIn('admin:sam');
		expect([b.drafts.readDraft('s1'), b.drafts.readDraft('s2')]).toEqual(['typed since', 'kept']);
		b.drafts.writeDraft('s1', '');
		b.close();
		const c = await openPage();
		await c.signIn('admin:sam');
		expect(c.drafts.readDraft('s1')).toBe('earlier');
	});

	it('keeps a new chat in the project it was composed for', async () => {
		const a = await openPage();
		await a.signIn('admin:sam');
		sessionStorage.setItem('ai-shuffle-active-session', compose());
		a.drafts.writeDraft(null, 'plan the beds');
		a.close();
		const b = await openPage();
		await b.signIn('admin:sam');
		// The page starts on it, and "New chat" finds it from anywhere else.
		expect(JSON.parse(sessionStorage.getItem('ai-shuffle-active-session')!)).toMatchObject({ project: 'garden', worktreeBranch: 'beds' });
		expect(b.cache.restore('__new_chat__')).toMatchObject({ project: 'garden', projectV2Id: 'v2', draft: 'plan the beds' });
		// Behind an open chat, also after one more reload and one more switch.
		sessionStorage.setItem('ai-shuffle-active-session', JSON.stringify({ sessionId: 's1' }));
		const c = await b.reload();
		await c.signIn('admin:sam');
		c.close();
		const d = await openPage();
		await d.signIn('admin:sam');
		expect(d.cache.restore('__new_chat__')).toMatchObject({ project: 'garden', draft: 'plan the beds' });
		// The chat that was open opens again, so its composer does not take the new chat's draft.
		expect(JSON.parse(sessionStorage.getItem('ai-shuffle-active-session')!)).toEqual({ sessionId: 's1' });
	});

	it('keeps a new chat waiting behind a chat that is typed in', async () => {
		const a = await openPage();
		await a.signIn('admin:sam');
		a.drafts.writeDraft(null, 'plan the beds');
		a.cache.save('__new_chat__', { project: 'garden', draft: 'plan the beds' } as never);
		sessionStorage.setItem('ai-shuffle-active-session', JSON.stringify({ sessionId: 's1' }));
		a.drafts.writeDraft('s1', 'an answer');
		expect(a.drafts.readDraft(null)).toBeNull();
		a.close();
		const b = await openPage();
		await b.signIn('admin:sam');
		expect([b.drafts.readDraft(null), b.drafts.readDraft('s1')]).toEqual(['plan the beds', 'an answer']);
		// Its send empties both, and nothing brings it back.
		b.cache.remove('__new_chat__');
		b.drafts.writeDraft(null, '');
		b.close();
		const c = await openPage();
		await c.signIn('admin:sam');
		expect(c.drafts.readDraft(null)).toBeNull();
	});

	it('recovers a first message still opening its worktree, and only at the same place', async () => {
		const note = (generation: number) => JSON.stringify({ id: 'x', project: 'garden', shared: null, generation, prompt: 'go', dispatched: true });
		for (const [at, expected] of [[4, 0], [2, 2]]) {
			localStorage.clear();
			const a = await openPage();
			await a.signIn('admin:sam');
			sessionStorage.setItem('__aihub_initGeneration', '4');
			sessionStorage.setItem('__aihub_draft_worktree-opening', note(at));
			a.close();
			const b = await openPage();
			await b.signIn('admin:sam');
			expect(JSON.parse(sessionStorage.getItem('__aihub_draft_worktree-opening')!).generation).toBe(expected);
			b.close();
		}
	});

	it('drops a held send from the copy when it goes out off screen', async () => {
		const a = await openPage();
		await a.signIn('admin:sam');
		const { dropPendingSend, notePendingSend } = await import('./pending-send-note');
		const note = notePendingSend('s1', 'on its way');
		a.parked.parkDrafts();
		expect(copies()).toHaveLength(1);
		dropPendingSend(note);
		expect(copies()).toEqual([]);
	});
});

describe('whose draft it is', () => {
	it('outlasts a sign-in check that failed, in a new page and after a reload', async () => {
		const a = await openPage();
		await a.signIn('admin:sam');
		a.drafts.writeDraft(null, 'half a thought');
		a.close();
		const b = await openPage();
		await b.signIn(null);
		b.parked.parkDrafts();
		expect(b.drafts.readDraft(null)).toBeNull();
		await b.signIn('admin:sam', null);
		expect(b.drafts.readDraft(null)).toBe('half a thought');
		const c = await b.reload();
		await c.signIn(null);
		expect(c.drafts.readDraft(null)).toBeNull();
		await c.signIn('admin:sam', null);
		expect(c.drafts.readDraft(null)).toBe('half a thought');
	});

	it('is never shown to another account, which removes it', async () => {
		const a = await openPage();
		await a.signIn('admin:sam');
		a.drafts.writeDraft(null, 'private');
		a.close();
		const b = await openPage();
		await b.signIn('user:kim');
		expect(b.drafts.readDraft(null)).toBeNull();
		b.close();
		const c = await openPage();
		await c.signIn('admin:sam');
		expect(c.drafts.readDraft(null)).toBeNull();
	});

	it('goes when the owner signs out', async () => {
		const a = await openPage();
		await a.signIn('admin:sam');
		a.drafts.writeDraft(null, 'private');
		a.parked.discardParkedDrafts();
		a.parked.parkDrafts();
		expect(copies()).toEqual([]);
	});
});

describe('two pages of one worker at once', () => {
	it('leaves an open page its drafts until it closes', async () => {
		const call = await openPage();
		await call.signIn('admin:sam');
		call.drafts.writeDraft('s1', 'typed in the call');
		call.parked.parkDrafts();
		const tapped = await openPage();
		await tapped.signIn('admin:sam');
		expect(tapped.drafts.readDraft('s1')).toBeNull();
		tapped.drafts.writeDraft('s2', 'elsewhere');
		tapped.close();
		call.show();
		expect(call.drafts.readDraft('s1')).toBe('typed in the call');
		call.close();
		const next = await openPage();
		await next.signIn('admin:sam');
		expect([next.drafts.readDraft('s1'), next.drafts.readDraft('s2')]).toEqual(['typed in the call', 'elsewhere']);
	});

	it('takes nothing where nobody can tell whether a page is open', async () => {
		const a = await openPage();
		await a.signIn('admin:sam');
		a.drafts.writeDraft(null, 'still here');
		a.close();
		Reflect.deleteProperty(navigator, 'locks');
		const b = await openPage();
		await b.signIn('admin:sam');
		expect(b.drafts.readDraft(null)).toBeNull();
		expect(copies()).toHaveLength(1);
	});
});

describe('storage that is old, full or blocked', () => {
	it('drops what has no owner or cannot be read', async () => {
		localStorage.setItem('ai-shuffle:parked-drafts', JSON.stringify({ at: Date.now(), drafts: { __aihub_draft_new: 'whose?' } }));
		localStorage.setItem('ai-shuffle:parked-drafts:1', '{broken');
		localStorage.setItem('ai-shuffle:parked-drafts:2', JSON.stringify({ at: 1, owner: 'admin:sam', drafts: { __aihub_draft_new: 5, other: 'x' }, open: 7, place: 7 }));
		const a = await openPage();
		await a.signIn('admin:sam');
		expect([a.drafts.readDraft(null), sessionStorage.getItem('other')]).toEqual([null, null]);
		expect(Object.keys(localStorage).filter((key) => key.includes('parked-drafts'))).toEqual([]);
	});

	it('keeps the copy when this page has no room for it', async () => {
		const a = await openPage();
		await a.signIn('admin:sam');
		a.drafts.writeDraft(null, 'long words');
		a.close();
		const b = await openPage();
		const real = Storage.prototype.setItem;
		vi.spyOn(Storage.prototype, 'setItem').mockImplementation(function (this: Storage, key, value) {
			if (this === sessionStorage) throw new DOMException('full', 'QuotaExceededError');
			real.call(this, key, value);
		});
		await b.signIn('admin:sam');
		expect(b.drafts.readDraft(null)).toBeNull();
		vi.restoreAllMocks();
		b.close();
		const c = await openPage();
		await c.signIn('admin:sam');
		expect(c.drafts.readDraft(null)).toBe('long words');
	});

	it('never breaks the page, and leaves a browser alone', async () => {
		vi.spyOn(Storage.prototype, 'getItem').mockImplementation(() => { throw new DOMException('denied'); });
		const a = await openPage();
		a.parked.bindParkedDrafts('admin:sam');
		await expect(a.parked.takeParkedDrafts()).resolves.toBe(false);
		expect(() => a.parked.parkDrafts()).not.toThrow();
		vi.restoreAllMocks();
		delete window.__SHUFFLE_MOBILE__;
		const tab = await openPage();
		await tab.signIn('admin:sam');
		tab.drafts.writeDraft(null, 'in this tab');
		tab.parked.parkDrafts();
		expect(copies()).toEqual([]);
	});
});
