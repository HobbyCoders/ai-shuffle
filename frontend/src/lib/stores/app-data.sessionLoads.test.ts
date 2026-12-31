/**
 * Session-list loading policy (PERFORMANCE_REVIEW_2026-08 W1 / S12).
 *
 * Pins the three properties the sidebar's refresh model depends on:
 *  - the initial load is CAPPED at one cursor page (the rest is behind an
 *    explicit "load more"), instead of paging through the whole history,
 *  - a load commits ONCE and keeps the previous array identity when nothing
 *    changed, instead of committing a fresh array per page,
 *  - optimistic local edits (rename, settle, delete) are re-applied on top of
 *    every committed page, so a load that was already in flight when the user
 *    acted cannot commit pre-mutation rows over them.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const mocks = vi.hoisted(() => ({
	get: vi.fn(),
	delete: vi.fn(),
	renameSession: vi.fn(),
	setSessionActive: vi.fn(),
	setSessionArchived: vi.fn(),
	openId: null as string | null,
}));

vi.mock('$lib/api/client', () => ({
	api: {
		get: mocks.get,
		post: vi.fn(),
		put: vi.fn(),
		delete: mocks.delete,
	},
	isApiError: (e: unknown) => typeof (e as { status?: unknown })?.status === 'number',
	searchSessionsPaginated: vi.fn(),
	renameSession: mocks.renameSession,
	setSessionActive: mocks.setSessionActive,
	setSessionArchived: mocks.setSessionArchived,
}));

vi.mock('./active-session', () => ({
	activeSession: {
		get current() { return { sessionId: mocks.openId }; },
		newChat: vi.fn(),
		reconcileDraftAgent: vi.fn(),
		snapshotPrompts: vi.fn(() => null),
	},
}));

import { appData } from './app-data.svelte';

interface Row { id: string; title: string; is_active: boolean }

/** The snoozed list is fetched beside the Active one; these tests hold none. */
const NO_SNOOZED = { items: [], next_cursor: null, next_cursor_id: null, has_more: false };

/** Two 100-row pages, so an uncapped loader would make two round-trips. */
const page1: Row[] = Array.from({ length: 100 }, (_, i) => ({
	id: `s${i}`,
	title: `Session ${i}`,
	is_active: i === 0,
}));
/** An Active session old enough to sit on the SECOND page. */
const oldActive: Row = { id: 'old-active', title: 'Long-idle active chat', is_active: true };
const page2: Row[] = [
	...Array.from({ length: 39 }, (_, i) => ({
		id: `s${100 + i}`,
		title: `Session ${100 + i}`,
		is_active: false,
	})),
	oldActive,
];

/** Server-side titles, so a test can watch a rename land (or not). */
let serverTitles: Record<string, string> = {};
/** Delay applied to the cursor endpoint, to open the in-flight window. */
let listDelayMs = 0;

function rowsFor(page: Row[]): Row[] {
	return page.map((r) => ({ ...r, title: serverTitles[r.id] ?? r.title }));
}

beforeEach(() => {
	vi.clearAllMocks();
	serverTitles = {};
	listDelayMs = 0;
	mocks.get.mockImplementation(async (url: string) => {
		if (url.startsWith('/sessions/count')) return { total: 138 };
		if (url.includes('membership=snoozed')) return NO_SNOOZED;
		if (url.startsWith('/sessions/cursor')) {
			if (listDelayMs) await new Promise((r) => setTimeout(r, listDelayMs));
			// The Active group is pulled in separately so the page cap can never
			// hide a long-idle active session.
			if (url.includes('membership=active')) {
				return {
					items: rowsFor([...page1, ...page2].filter((r) => r.is_active)),
					next_cursor: null,
					next_cursor_id: null,
					has_more: false,
				};
			}
			const isSecondPage = url.includes('cursor=c1');
			return isSecondPage
				? { items: rowsFor(page2), next_cursor: null, next_cursor_id: null, has_more: false }
				: { items: rowsFor(page1), next_cursor: 'c1', next_cursor_id: 'i1', has_more: true };
		}
		return [];
	});
	mocks.renameSession.mockImplementation(async (id: string, title: string) => {
		await new Promise((r) => setTimeout(r, 0));
		serverTitles[id] = title;
		return { id, title };
	});
	mocks.delete.mockResolvedValue(undefined);
});

describe('capped initial load (W1)', () => {
 it('pages the Active working set separately from bounded Settled history and its total', async () => {
  mocks.get.mockImplementation(async (url: string) => {
   if (url.startsWith('/sessions/count')) return { total: 1000 };
   if (url.includes('membership=snoozed')) return NO_SNOOZED;
   if (url.includes('membership=active')) return url.includes('cursor=active-next')
    ? { items: [{ id: 'active-101', is_active: true }], has_more: false }
    : { items: Array.from({ length: 100 }, (_, i) => ({ id: `active-${i}`, is_active: true })), has_more: true, next_cursor: 'active-next', next_cursor_id: 'a' };
   expect(url).toContain('membership=settled');
   return { items: [{ id: 'settled-recent', is_active: false }], has_more: true, next_cursor: 'history-next', next_cursor_id: 's' };
  });
  await appData.loadSessions(null);
  expect(appData.current.sessions.filter(row => row.is_active)).toHaveLength(101);
  expect(appData.current.settledTotal).toBe(1000);
  expect(appData.current.sessionsHasMore).toBe(true);
  expect(appData.current.sessionsCursor).toBe('history-next');
 });

	it('discards an in-flight response for a superseded tag', async () => {
		let resolve!: (value: unknown) => void;
		mocks.get.mockImplementation((url: string) => {
			if (url.startsWith('/sessions/count')) return Promise.resolve({ total: 0 });
			if (url.includes('membership=active') || url.includes('membership=snoozed')) return Promise.resolve({ items: [] });
			if (url.includes('tag_id=old')) return new Promise(done => { resolve = done; });
			return Promise.resolve({ items: [{id: 'new-tag'}], has_more: false });
		});
		const first = appData.loadSessions('old');
		await Promise.resolve();
		const second = appData.loadSessions('new');
		resolve({ items: [{id: 'old-tag'}], has_more: false });
		await Promise.all([first, second]);
		expect(appData.current.sessions.map(s => s.id)).toEqual(['new-tag']);
		mocks.get.mockClear();
		await appData.loadSessions();
		expect(mocks.get.mock.calls.every(([url]) => url.includes('tag_id=new'))).toBe(true);
		// Explicit null still clears the filter.
		await appData.loadSessions(null);
		expect(appData.current.sessionsTagFilter).toBeNull();
	});

	it('appends the next page without duplicating rows already held', async () => {
		await appData.loadSessions();
		await appData.loadMoreSessions();

		expect(appData.current.sessions).toHaveLength(140);
		expect(appData.current.sessions.filter((s) => s.id === 'old-active')).toHaveLength(1);
		expect(appData.current.sessionsHasMore).toBe(false);
	});
});

describe("API users' chats", () => {
	const rows = (...ids: string[]) => ({ items: ids.map(id => ({ id, next_wake_at: null })), has_more: true });
	const key = { api_user_id: 'key' };
	const isPage = (url: string) => url.startsWith('/sessions/paginated');
	beforeEach(() => appData.loadSessions(null));
	afterEach(() => { mocks.openId = null; });

	/** Opens `key-chat` from the first page, then refreshes to a page without it. */
	async function refreshPastOpenChat(single: () => Promise<unknown>) {
		let page = rows('key-chat');
		mocks.get.mockImplementation((url: string) => url.startsWith('/sessions/paginated') ? Promise.resolve(page) : single());
		await appData.loadApiUserSessions();
		mocks.openId = 'key-chat';
		page = rows('newer');
		mocks.get.mockClear();
		await appData.loadApiUserSessions();
	}

	it('keeps the open chat current once newer chats push it off the page', async () => {
		let wake = '2026-12-31T04:21:39+00:00';
		await refreshPastOpenChat(async () => ({ id: 'key-chat', ...key, next_wake_at: wake, messages: [{}] }));
		expect(mocks.get).toHaveBeenLastCalledWith('/sessions/key-chat?message_limit=1');
		expect(appData.current.apiUserSessions).toEqual([
			{ id: 'newer', next_wake_at: null }, { id: 'key-chat', ...key, next_wake_at: wake },
		]);
		// Still off the page: the next refresh reads it again.
		wake = '2026-12-31T04:26:40+00:00';
		await appData.loadApiUserSessions();
		expect(appData.current.apiUserSessions.at(-1)).toEqual({ id: 'key-chat', ...key, next_wake_at: wake });
	});

	it.each([['drops a deleted chat', 404, ['newer']], ['keeps the chat when its read fails', 503, ['newer', 'key-chat']]])('%s', async (_name, status, ids) => {
		vi.spyOn(console, 'error').mockImplementation(() => {});
		await refreshPastOpenChat(() => Promise.reject({ status }));
		expect(appData.current.apiUserSessions.map(row => row.id)).toEqual(ids);
	});

	it.each([
		["lists an API user's open chat the page leaves out", 'older-key', key, ['newer', 'older-key']],
		["does not list the owner's own chat there", 'older-own', { api_user_id: null }, ['newer']],
		["does not list an API user's subagent chat", 'worker', { ...key, hidden: true, is_worker: true }, ['newer']],
	])('%s', async (_name, id, owner, ids) => {
		mocks.get.mockImplementation(async (url: string) => url.startsWith('/sessions/paginated')
			? rows('newer') : { id, ...owner, next_wake_at: '2026-12-31T04:21:39+00:00' });
		await appData.loadApiUserSessions();
		mocks.openId = id;
		await appData.listOpenApiUserSession();
		expect(appData.current.apiUserSessions.map(row => row.id)).toEqual(ids);
		// A refresh keeps what was listed, and reads it again.
		await appData.loadApiUserSessions();
		expect(appData.current.apiUserSessions.map(row => row.id)).toEqual(ids);
	});

	it('keeps the chat gone back to when the read for the one left answers late', async () => {
		let answer!: (row: unknown) => void;
		mocks.get.mockImplementation(async (url: string) => isPage(url) ? rows('newer')
			: url.includes('chat-b') ? new Promise(done => { answer = done; }) : { id: 'chat-a', ...key });
		mocks.openId = 'chat-a';
		await appData.listOpenApiUserSession();
		mocks.openId = 'chat-b';
		const late = appData.listOpenApiUserSession();
		await vi.waitFor(() => expect(answer).toBeDefined());
		mocks.openId = 'chat-a';
		answer({ id: 'chat-b', ...key });
		await late;
		expect(appData.current.apiUserSessions.map(row => row.id)).toEqual(['newer', 'chat-a']);
	});

	it.each([
		['past the newest 100', 'overlap-old', { items: [{ id: 'newer' }], has_more: true }],
		['newer than a complete page', 'overlap-new', { items: [{ id: 'newer' }], has_more: false }],
	])('keeps an open chat %s when an older refresh finishes after its lookup', async (_name, id, stale) => {
		let page!: (value: unknown) => void;
		mocks.get.mockImplementationOnce(() => new Promise(done => { page = done; }));
		const refresh = appData.loadApiUserSessions();
		const listed = stale.has_more ? stale : { items: [{ id: 'newer' }, { id, ...key }], has_more: false };
		mocks.get.mockImplementation(async (url: string) => isPage(url) ? listed : { id, ...key });
		mocks.openId = id;
		await appData.listOpenApiUserSession();
		expect(appData.current.apiUserSessions.map(row => row.id)).toEqual(['newer', id]);
		mocks.get.mockClear();
		page(stale);
		await refresh;
		expect(mocks.get.mock.calls).toEqual([[`/sessions/${id}?message_limit=1`]]);
		expect(appData.current.apiUserSessions.map(row => row.id)).toEqual(['newer', id]);
	});

	it('finds a new chat in the list alone, without reading its transcript', async () => {
		mocks.get.mockImplementation(async () => ({ ...rows('key-chat'), has_more: false }));
		mocks.openId = 'key-chat';
		await appData.loadApiUserSessions();
		mocks.get.mockImplementation(async () => ({ ...rows('newer', 'key-chat'), has_more: false }));
		mocks.openId = 'newer';
		mocks.get.mockClear();
		await appData.listOpenApiUserSession();
		expect(appData.current.apiUserSessions.map(row => row.id)).toEqual(['newer', 'key-chat']);
		// An owner's chat no list has: every API user's chat is on the page, so nothing more is read.
		mocks.openId = 'older-own';
		await appData.listOpenApiUserSession();
		expect(mocks.get.mock.calls.every(([url]) => url.startsWith('/sessions/paginated'))).toBe(true);
	});

	it('does not read an open chat the page already has', async () => {
		mocks.get.mockImplementation(async () => rows('key-chat'));
		await appData.loadApiUserSessions();
		mocks.openId = 'key-chat';
		mocks.get.mockClear();
		await appData.listOpenApiUserSession();
		expect(mocks.get).not.toHaveBeenCalled();
	});

	it('leaves a chat that is not open to the page', async () => {
		await refreshPastOpenChat(async () => ({ id: 'key-chat' }));
		mocks.openId = null;
		mocks.get.mockClear();
		await appData.loadApiUserSessions();
		expect(mocks.get).toHaveBeenCalledOnce();
		expect(appData.current.apiUserSessions.map(row => row.id)).toEqual(['newer']);
	});
});

describe('optimistic edits vs in-flight loads (S12)', () => {
	it('a rename survives a list load that was already paging', async () => {
		await appData.loadSessions();

		// A load that will resolve with PRE-rename rows.
		listDelayMs = 20;
		const staleLoad = appData.loadSessions();
		await new Promise((r) => setTimeout(r, 0));

		const rename = appData.renameSession('s5', 'Renamed by the user');
		expect(appData.current.sessions.find((s) => s.id === 's5')?.title).toBe('Renamed by the user');

		await staleLoad;
		// The stale page carried "Session 5" — the optimistic title must survive.
		expect(appData.current.sessions.find((s) => s.id === 's5')?.title).toBe('Renamed by the user');

		await rename;
		listDelayMs = 0;
		await appData.loadSessions();
		expect(appData.current.sessions.find((s) => s.id === 's5')?.title).toBe('Renamed by the user');
	});

	it('rolls a failed rename back and lets the server title win again', async () => {
		await appData.loadSessions();
		mocks.renameSession.mockRejectedValueOnce(new Error('nope'));

		await expect(appData.renameSession('s5', 'Doomed')).rejects.toThrow('nope');
		expect(appData.current.sessions.find((s) => s.id === 's5')?.title).toBe('Session 5');

		await appData.loadSessions();
		expect(appData.current.sessions.find((s) => s.id === 's5')?.title).toBe('Session 5');
	});

	it('a delete is not resurrected by a load that was already in flight', async () => {
		await appData.loadSessions();

		listDelayMs = 20;
		const staleLoad = appData.loadSessions();
		await new Promise((r) => setTimeout(r, 0));

		const removal = appData.deleteSession('s7');
		expect(appData.current.sessions.some((s) => s.id === 's7')).toBe(false);

		await staleLoad;
		expect(appData.current.sessions.some((s) => s.id === 's7')).toBe(false);
		await removal;
		expect(appData.current.sessions.some((s) => s.id === 's7')).toBe(false);
	});

	it('a server-pushed row patch is not clobbered by an in-flight page (W7)', async () => {
		await appData.loadSessions();

		listDelayMs = 20;
		const staleLoad = appData.loadSessions();
		await new Promise((r) => setTimeout(r, 0));

		expect(appData.mergeSessionPatch('s3', { is_active: true })).toBe(true);

		await staleLoad;
		expect(appData.current.sessions.find((s) => s.id === 's3')?.is_active).toBe(true);
	});

});

describe('a refused change gives back only what it touched (#1034)', () => {
	const row = (id: string) => appData.current.sessions.find((s) => s.id === id);
	const ids = () => appData.current.sessions.map((s) => s.id);

	/** Held open until the case refuses or accepts it. */
	function hold<T>(api: { mockImplementationOnce: (fn: () => Promise<T>) => unknown }) {
		let refuse!: (reason: Error) => void;
		let accept!: (value: T) => void;
		api.mockImplementationOnce(() => new Promise<T>((resolve, reject) => { refuse = reject; accept = resolve; }));
		return { refuse: () => refuse(new Error('refused')), accept: (value?: T) => accept(value as T) };
	}

	beforeEach(async () => {
		await appData.loadSessions(null);
	});

	// Edits a case leaves confirmed retire on the next load; leave none for the next case.
	afterEach(async () => {
		await appData.loadSessions(null);
	});

	const CHANGES = [
		['settle', () => appData.setSessionActive('s0', false), mocks.setSessionActive],
		['legacy archive alias', () => appData.setSessionArchived('s0', true), mocks.setSessionActive],
		['rename', () => appData.renameSession('s0', 'Refused'), mocks.renameSession],
		['delete', () => appData.deleteSession('s0'), mocks.delete],
	] as const;

	it.each(CHANGES)('%s: a push to another row while the request is out stays', async (_name, change, api) => {
		const held = hold(api);
		const failing = change().catch(() => undefined);
		await vi.waitFor(() => expect(mocks.get).toHaveBeenCalled());

		appData.mergeSessionPatch('s1', { is_active: true, title: 'Pushed' });
		held.refuse();
		await failing;

		expect(row('s1')?.is_active).toBe(true);
		expect(row('s1')?.title).toBe('Pushed');
		expect(row('s0')).toMatchObject({ title: 'Session 0', is_active: true });
	});

	it.each(CHANGES)('%s: rows a list read brought in while the request is out stay', async (_name, change, api) => {
		const held = hold(api);
		const failing = change().catch(() => undefined);
		await appData.loadMoreSessions();
		const loaded = ids().filter((id) => id !== 's0');
		expect(loaded).toContain('s120');

		held.refuse();
		await failing;

		for (const id of loaded) expect(ids()).toContain(id);
	});

	it('gives back a value a push set on the touched field, not the one from before the click', async () => {
		const held = hold(mocks.renameSession);
		const failing = appData.renameSession('s0', 'Refused').catch(() => undefined);

		appData.mergeSessionPatch('s0', { title: 'From the other device' });
		held.refuse();
		await failing;

		expect(row('s0')?.title).toBe('From the other device');
	});

	it('a push during a refused change is still held over a read that started before it', async () => {
		const held = hold(mocks.setSessionActive);
		const failing = appData.setSessionActive('s0', false).catch(() => undefined);
		appData.mergeSessionPatch('s1', { title: 'Pushed' });

		let release!: () => void;
		const lists = mocks.get.getMockImplementation()!;
		mocks.get.mockImplementationOnce(async (url: string) => {
			await new Promise<void>((resolve) => { release = resolve; });
			return lists(url);
		});
		const read = appData.loadSessions(null);
		await vi.waitFor(() => expect(release).toBeTypeOf('function'));
		held.refuse();
		await failing;
		release();
		await read;

		expect(row('s1')?.title).toBe('Pushed');
	});

	describe('two changes out on one row', () => {
		it('both refused, newest first: back to the start', async () => {
			const first = hold(mocks.renameSession);
			const one = appData.renameSession('s0', 'One').catch(() => undefined);
			const second = hold(mocks.renameSession);
			const two = appData.renameSession('s0', 'Two').catch(() => undefined);

			second.refuse();
			await two;
			expect(row('s0')?.title).toBe('One');
			first.refuse();
			await one;

			expect(row('s0')?.title).toBe('Session 0');
		});

		it('the newer accepted, the older refused late: the newer stands', async () => {
			const first = hold(mocks.renameSession);
			const one = appData.renameSession('s0', 'One').catch(() => undefined);
			const second = hold(mocks.renameSession);
			const two = appData.renameSession('s0', 'Two');

			second.accept();
			await two;
			first.refuse();
			await one;

			expect(row('s0')?.title).toBe('Two');
		});

		it('different fields: the refused one goes back and the other stays optimistic', async () => {
			const rename = hold(mocks.renameSession);
			const renaming = appData.renameSession('s0', 'Kept').catch(() => undefined);
			const settle = hold(mocks.setSessionActive);
			const settling = appData.setSessionActive('s0', false).catch(() => undefined);

			settle.refuse();
			await settling;
			expect(row('s0')).toMatchObject({ is_active: true, title: 'Kept' });
			await appData.loadSessions(null);
			expect(row('s0')?.title).toBe('Kept');

			rename.accept();
			await renaming;
		});

		it('a rename refused while the row is being deleted: a refused delete brings the old title back', async () => {
			const rename = hold(mocks.renameSession);
			const renaming = appData.renameSession('s0', 'Refused').catch(() => undefined);
			const remove = hold(mocks.delete);
			const removing = appData.deleteSession('s0').catch(() => undefined);

			rename.refuse();
			await renaming;
			expect(row('s0')).toBeUndefined();
			remove.refuse();
			await removing;

			expect(row('s0')?.title).toBe('Session 0');
		});
	});

	describe('a refused delete', () => {
		it('puts the row back where it was and restores the count', async () => {
			const before = ids();
			const total = appData.current.sessionsTotal;
			const held = hold(mocks.delete);
			const failing = appData.deleteSession('s5').catch(() => undefined);
			expect(ids()).not.toContain('s5');

			let release!: () => void;
			const lists = mocks.get.getMockImplementation()!;
			mocks.get.mockImplementationOnce(async (url: string) => {
				await new Promise<void>((resolve) => { release = resolve; });
				return lists(url);
			});
			held.refuse();
			await vi.waitFor(() => expect(release).toBeTypeOf('function'));
			expect(ids()).toEqual(before);
			expect(appData.current.sessionsTotal).toBe(total);
			release();
			await failing;
		});

		it('carries a push that arrived while the row was gone', async () => {
			const held = hold(mocks.delete);
			const failing = appData.deleteSession('s0').catch(() => undefined);
			expect(appData.mergeSessionPatch('s0', { title: 'Pushed while gone' })).toBe(false);

			let release!: () => void;
			const lists = mocks.get.getMockImplementation()!;
			mocks.get.mockImplementationOnce(async (url: string) => {
				await new Promise<void>((resolve) => { release = resolve; });
				return lists(url);
			});
			held.refuse();
			await vi.waitFor(() => expect(release).toBeTypeOf('function'));
			expect(row('s0')?.title).toBe('Pushed while gone');
			release();
			await failing;
		});

		it('does not bring back a row a complete read has shown is gone', async () => {
			const lists = mocks.get.getMockImplementation()!;
			const held = hold(mocks.delete);
			const failing = appData.deleteSession('s0').catch(() => undefined);
			mocks.get.mockImplementation(async (url: string) => {
				const page = (await lists(url)) as { items: Row[]; has_more: boolean };
				return { ...page, has_more: false, items: page.items.filter((r) => r.id !== 's0') };
			});
			await appData.loadSessions(null);

			held.refuse();
			await failing;

			expect(row('s0')).toBeUndefined();
			mocks.get.mockImplementation(lists);
		});
	});

	it('an accepted settle stays accepted if the reload after it fails', async () => {
		const lists = mocks.get.getMockImplementation()!;
		mocks.get.mockImplementation(async () => { throw new Error('offline'); });
		mocks.setSessionActive.mockResolvedValueOnce(undefined);

		await appData.setSessionActive('s0', false);

		expect(row('s0')?.is_active).toBe(false);
		mocks.get.mockImplementation(lists);
	});
});

describe('"Load older sessions" paging', () => {
	it('a background refresh keeps the older pages the user already loaded', async () => {
		await appData.loadSessions(null);
		await appData.loadMoreSessions();
		expect(appData.current.sessions).toHaveLength(140);
		expect(appData.current.sessionsHasMore).toBe(false);

		mocks.get.mockClear();
		await appData.loadSessions();

		// Re-fetches both pages instead of dropping back to one, which used to
		// bring "Load older sessions" back after the user reached the end.
		expect(mocks.get.mock.calls.some(([url]) => (url as string).includes('cursor=c1'))).toBe(true);
		expect(appData.current.sessions).toHaveLength(140);
		expect(appData.current.sessionsHasMore).toBe(false);
	});

	it('a tag change starts again from one page', async () => {
		await appData.loadSessions(null);
		await appData.loadMoreSessions();

		mocks.get.mockClear();
		await appData.loadSessions('some-tag');

		expect(mocks.get.mock.calls.some(([url]) => (url as string).includes('cursor=c1'))).toBe(false);
		await appData.loadSessions(null);
	});

	it('stops reporting more when the server repeats the same cursor', async () => {
		mocks.get.mockImplementation(async (url: string) => {
			if (url.includes('membership=active') || url.includes('membership=snoozed')) return NO_SNOOZED;
			if (url.includes('cursor=stuck')) {
				return { items: [], next_cursor: 'stuck', next_cursor_id: 'stuck-id', has_more: true };
			}
			return { items: rowsFor(page1), next_cursor: 'stuck', next_cursor_id: 'stuck-id', has_more: true };
		});
		await appData.loadSessions('stuck-tag');
		expect(appData.current.sessionsHasMore).toBe(true);

		await appData.loadMoreSessions();

		expect(appData.current.sessionsHasMore).toBe(false);
		await appData.loadSessions(null);
	});
});

describe('first session-list load status (sidebar empty copy)', () => {
	/** A fresh store, so the first load really is the first. */
	async function freshStore() {
		vi.resetModules();
		return (await import('./app-data.svelte')).appData;
	}

	it('is loading before any request and ready once a list commits, even an empty one', async () => {
		const store = await freshStore();
		expect(store.current.sessionListStatus).toBe('loading');
		mocks.get.mockImplementation(async (url: string) =>
			url.startsWith('/sessions/count') ? { total: 0 } : NO_SNOOZED);
		const load = store.loadSessions(null);
		expect(store.current.sessionListStatus).toBe('loading');
		await load;
		expect(store.current.sessionListStatus).toBe('ready');
		expect(store.current.sessions).toEqual([]);
	});

	it('a failed first load reports failed, and a retry that succeeds reports ready', async () => {
		const store = await freshStore();
		const lists = mocks.get.getMockImplementation()!;
		mocks.get.mockImplementation(async () => { throw new Error('offline'); });
		await store.loadSessions(null);
		expect(store.current.sessionListStatus).toBe('failed');

		mocks.get.mockImplementation(lists);
		const retry = store.loadSessions(null);
		await Promise.resolve();
		await Promise.resolve();
		// Still failed while the retry runs, so its button stays where it is.
		expect(store.current.sessionsLoading).toBe(true);
		expect(store.current.sessionListStatus).toBe('failed');
		await retry;
		expect(store.current.sessionListStatus).toBe('ready');
		expect(store.current.sessions.length).toBeGreaterThan(0);
	});

	it('a superseded load failing late does not undo a newer success', async () => {
		const store = await freshStore();
		const lists = mocks.get.getMockImplementation()!;
		let fail!: (e: Error) => void;
		mocks.get.mockImplementation((url: string) => {
			if (url.includes('tag_id=old') && url.includes('membership=settled')) {
				return new Promise((_, reject) => { fail = reject; });
			}
			return lists(url);
		});
		const first = store.loadSessions('old');
		await Promise.resolve();
		const second = store.loadSessions('new');
		fail(new Error('late'));
		await Promise.all([first, second]);
		expect(store.current.sessionListStatus).toBe('ready');
	});

	it('a failed refresh after a good load keeps ready and the rows', async () => {
		const store = await freshStore();
		const lists = mocks.get.getMockImplementation()!;
		await store.loadSessions(null);
		const held = store.current.sessions.length;
		mocks.get.mockImplementation(async () => { throw new Error('offline'); });
		await store.loadSessions(null);
		expect(store.current.sessionListStatus).toBe('ready');
		expect(store.current.sessions).toHaveLength(held);
		mocks.get.mockImplementation(lists);
	});

	it('an account change forgets the old ready list, so a failed first read there reports failed', async () => {
		const store = await freshStore();
		const lists = mocks.get.getMockImplementation()!;
		await store.loadSessions(null);
		expect(store.current.sessionListStatus).toBe('ready');

		store.resetSessionListForAccountChange();
		expect(store.current.sessionListStatus).toBe('loading');
		expect(store.current.sessions).toEqual([]);

		mocks.get.mockImplementation(async () => { throw new Error('offline'); });
		await store.loadSessions(null);
		expect(store.current.sessionListStatus).toBe('failed');
		mocks.get.mockImplementation(lists);
	});

	it('an account change discards the previous account\'s in-flight and prefetched reads', async () => {
		const store = await freshStore();
		const lists = mocks.get.getMockImplementation()!;
		let release!: () => void;
		const gate = new Promise<void>((r) => { release = r; });
		mocks.get.mockImplementation(async (url: string) => {
			await gate;
			return lists(url);
		});
		store.prefetchSessions();
		await Promise.resolve();
		store.resetSessionListForAccountChange();
		expect(store.current.sessionsLoading).toBe(false);
		release();
		await vi.waitFor(() => expect(mocks.get.mock.calls.length).toBeGreaterThanOrEqual(4));
		await new Promise((r) => setTimeout(r, 0));
		// The old account's response never commits.
		expect(store.current.sessions).toEqual([]);
		expect(store.current.sessionListStatus).toBe('loading');

		// The next boot load reads again instead of reusing that prefetch.
		mocks.get.mockClear();
		mocks.get.mockImplementation(lists);
		await store.loadSessions(null);
		expect(mocks.get.mock.calls.some(([url]) => String(url).startsWith('/sessions/cursor'))).toBe(true);
		expect(store.current.sessionListStatus).toBe('ready');
		expect(store.current.sessions.length).toBeGreaterThan(0);
	});

	it('account A, signed out, A again: the first read is never shown or reused', async () => {
		const store = await freshStore();
		const lists = mocks.get.getMockImplementation()!;
		const release: (() => void)[] = [];
		const signals: AbortSignal[] = [];
		mocks.get.mockImplementation(async (url: string, options?: { signal?: AbortSignal }) => {
			if (options?.signal) signals.push(options.signal);
			await new Promise<void>((done) => release.push(done));
			return { items: [{ id: 'from-first-sign-in', title: 'Old', is_active: true }], next_cursor: null, next_cursor_id: null, has_more: false, total: 1 };
		});
		store.prefetchSessions();
		await vi.waitFor(() => expect(signals.length).toBeGreaterThan(0));
		// live-sync resets the list on each identity change: signed out, then A again.
		store.resetSessionListForAccountChange();
		expect(signals.every((signal) => signal.aborted)).toBe(true);
		store.resetSessionListForAccountChange();
		mocks.get.mockClear();
		mocks.get.mockImplementation(lists);
		const boot = store.loadSessions(null);
		for (const done of release) done();
		await boot;
		expect(mocks.get.mock.calls.some(([url]) => String(url).startsWith('/sessions/cursor'))).toBe(true);
		expect(store.current.sessions.length).toBeGreaterThan(0);
		expect(store.current.sessions.some((row) => row.id === 'from-first-sign-in')).toBe(false);
	});
});

describe('sidebar reads have a deadline; the count never holds up the rows', () => {
	type Options = { signal?: AbortSignal } | undefined;
	type Get = (url: string, options?: Options) => Promise<unknown>;
	/** Never answers; rejects like fetch once its signal aborts, if it got one. */
	function hang(options: Options): Promise<never> {
		return new Promise((_, reject) => {
			options?.signal?.addEventListener('abort', () => reject(new DOMException('aborted', 'AbortError')), { once: true });
		});
	}
	const isHistory = (url: string) => url.startsWith('/sessions/cursor') && url.includes('membership=settled');
	const countCall = () => mocks.get.mock.calls.find(([url]) => String(url).startsWith('/sessions/count'));

	let store: typeof appData;
	let lists: Get;
	let DEADLINE: number;
	let PAGE_DEADLINE: number;
	const ids = () => store.current.sessions.map((s) => s.id);

	beforeEach(async () => {
		vi.useFakeTimers();
		vi.spyOn(console, 'error').mockImplementation(() => {});
		vi.resetModules();
		const mod = await import('./app-data.svelte');
		store = mod.appData;
		DEADLINE = mod.SESSION_LIST_DEADLINE_MS;
		PAGE_DEADLINE = mod.SESSION_LIST_PAGE_DEADLINE_MS;
		lists = mocks.get.getMockImplementation()!;
	});
	afterEach(() => {
		vi.useRealTimers();
		vi.restoreAllMocks();
	});

	it('commits usable rows while the count never answers, and a new tag still loads', async () => {
		// Ignores its signal too: the rows must not depend on the count ending.
		mocks.get.mockImplementation((url: string) =>
			url.startsWith('/sessions/count') ? new Promise(() => {}) : lists(url));
		void store.loadSessions(null);
		await vi.waitFor(() => expect(store.current.sessionListStatus).toBe('ready'));
		expect(store.current.sessions).toHaveLength(101);
		expect(store.current.sessionsLoading).toBe(false);
		expect(store.current.settledTotal).toBeNull();

		void store.loadSessions('tag-b');
		await vi.waitFor(() => expect(store.current.sessionsTagFilter).toBe('tag-b'));
		expect(store.current.sessionsLoading).toBe(false);
	});

	it('bounds the count with the attempt deadline and drops it', async () => {
		mocks.get.mockImplementation((url: string, options?: Options) =>
			url.startsWith('/sessions/count') ? hang(options) : lists(url));
		await store.loadSessions(null);
		const signal = (countCall()![1] as Options)?.signal;
		expect(signal?.aborted).toBe(false);
		await vi.advanceTimersByTimeAsync(DEADLINE);
		expect(signal?.aborted).toBe(true);
		expect(store.current.settledTotal).toBeNull();
		expect(store.current.sessions).toHaveLength(101);
	});

	it('a count that answers after the rows commit fills in the total', async () => {
		let answer!: (value: unknown) => void;
		mocks.get.mockImplementation((url: string) =>
			url.startsWith('/sessions/count') ? new Promise((resolve) => { answer = resolve; }) : lists(url));
		await store.loadSessions(null);
		expect(store.current.settledTotal).toBeNull();
		answer({ total: 138 });
		await vi.advanceTimersByTimeAsync(0);
		expect(store.current.settledTotal).toBe(138);
	});

	it('a late count for the old tag does not overwrite the new total', async () => {
		let answerOld!: (value: unknown) => void;
		let releaseNew!: () => void;
		mocks.get.mockImplementation(async (url: string) => {
			if (url.startsWith('/sessions/count')) {
				if (url.includes('tag_id=old')) return new Promise((resolve) => { answerOld = resolve; });
				return { total: 5 };
			}
			if (isHistory(url) && url.includes('tag_id=new')) await new Promise<void>((resolve) => { releaseNew = resolve; });
			return lists(url);
		});
		void store.loadSessions('old');
		await vi.waitFor(() => expect(store.current.sessionsTagFilter).toBe('old'));

		// The filter changed while the old count was out: it is no longer wanted.
		void store.loadSessions('new');
		await vi.waitFor(() => expect(releaseNew).toBeTypeOf('function'));
		answerOld({ total: 999 });
		await vi.advanceTimersByTimeAsync(0);
		expect(store.current.settledTotal).toBeNull();

		releaseNew();
		await vi.waitFor(() => expect(store.current.sessionsTagFilter).toBe('new'));
		expect(store.current.settledTotal).toBe(5);
	});

	it('a refresh whose page hangs gives up at the deadline and keeps the warm rows', async () => {
		await store.loadSessions(null);
		const warm = ids();
		mocks.get.mockImplementation((url: string, options?: Options) =>
			isHistory(url) ? hang(options) : lists(url));
		void store.loadSessions(null);
		await vi.advanceTimersByTimeAsync(DEADLINE - 1);
		expect(store.current.sessionsLoading).toBe(true);
		await vi.advanceTimersByTimeAsync(1);
		expect(store.current.sessionsLoading).toBe(false);
		expect(store.current.sessionListStatus).toBe('ready');
		expect(ids()).toEqual(warm);
	});

	it('a hung page is aborted at the deadline and unblocks the refresh queued behind it', async () => {
		await store.loadSessions(null);
		const warm = ids();
		let hung: AbortSignal | undefined;
		let hangNext = true;
		mocks.get.mockImplementation(async (url: string, options?: Options) => {
			if (isHistory(url) && hangNext) {
				hangNext = false;
				hung = options?.signal;
				return hang(options);
			}
			const page = await lists(url);
			if (!isHistory(url)) return page;
			const { items } = page as { items: Row[] };
			return { ...(page as object), items: [{ id: 'fresh', title: 'Fresh', is_active: false }, ...items] };
		});
		void store.loadSessions(null);
		await vi.advanceTimersByTimeAsync(0);
		const queued = store.loadSessions(null);
		await vi.advanceTimersByTimeAsync(DEADLINE - 1);
		// Serialized behind the hung read, which has not been given up yet.
		expect(mocks.get.mock.calls.filter(([url]) => isHistory(String(url)))).toHaveLength(2);
		expect(ids()).toEqual(warm);

		await vi.advanceTimersByTimeAsync(1);
		expect(hung?.aborted).toBe(true);
		await queued;
		expect(ids()).toContain('fresh');
		expect(store.current.sessionListStatus).toBe('ready');
	});

	it('a hung Active page fails the first load instead of committing history without it', async () => {
		mocks.get.mockImplementation((url: string, options?: Options) =>
			url.includes('membership=active') ? hang(options) : lists(url));
		void store.loadSessions(null);
		await vi.advanceTimersByTimeAsync(DEADLINE);
		expect(store.current.sessionListStatus).toBe('failed');
		expect(store.current.sessions).toEqual([]);

		mocks.get.mockImplementation(lists);
		await store.loadSessions(null);
		expect(store.current.sessionListStatus).toBe('ready');
		expect(store.current.sessions).toHaveLength(101);
	});

	it('a tag change does not wait out a hung page for the old tag', async () => {
		mocks.get.mockImplementation((url: string, options?: Options) =>
			isHistory(url) && url.includes('tag_id=old') ? hang(options) : lists(url));
		void store.loadSessions('old');
		await vi.advanceTimersByTimeAsync(0);
		void store.loadSessions('new');
		await vi.advanceTimersByTimeAsync(0);
		expect(store.current.sessionsTagFilter).toBe('new');
		expect(store.current.sessionListStatus).toBe('ready');
	});

	it('a healthy but slow multi-page refresh gets a page budget for every page', async () => {
		await store.loadSessions(null);
		await store.loadMoreSessions();
		expect(store.current.sessions).toHaveLength(140);
		// Two sequential pages, each slower than half the base deadline. Each
		// honours its signal like fetch, so a deadline that fires early fails it.
		const slow = DEADLINE / 2 + PAGE_DEADLINE / 4;
		mocks.get.mockImplementation(async (url: string, options?: Options) => {
			if (isHistory(url)) {
				await new Promise<void>((resolve, reject) => {
					const timer = setTimeout(resolve, slow);
					options?.signal?.addEventListener('abort', () => {
						clearTimeout(timer);
						reject(new DOMException('aborted', 'AbortError'));
					}, { once: true });
				});
			}
			return lists(url);
		});
		// A change on the second page that only a committed refresh can show (a
		// refresh that gave up early keeps the warm rows, which look the same).
		serverTitles = { s120: 'Renamed on the server' };
		const refresh = store.loadSessions(null);
		await vi.advanceTimersByTimeAsync(2 * slow);
		await refresh;
		expect(mocks.get.mock.calls.filter(([url]) => isHistory(String(url)) && String(url).includes('cursor=c1')))
			.toHaveLength(2);
		expect(store.current.sessions.find((s) => s.id === 's120')?.title).toBe('Renamed on the server');
		expect(store.current.sessions).toHaveLength(140);
		expect(store.current.sessionsHasMore).toBe(false);
	});

	it('a hung "Load older" page is aborted at the deadline and the shelf works again', async () => {
		await store.loadSessions(null);
		const warm = ids();
		mocks.get.mockImplementation((url: string, options?: Options) =>
			isHistory(url) && url.includes('cursor=c1') ? hang(options) : lists(url));
		const append = store.loadMoreSessions();
		await vi.advanceTimersByTimeAsync(DEADLINE - 1);
		expect(store.current.sessionsLoadingMore).toBe(true);
		await vi.advanceTimersByTimeAsync(1);
		// Reports that pagination did not move, so the sidebar's click loop stops.
		await expect(append).resolves.toBe(false);
		expect(store.current.sessionsLoadingMore).toBe(false);
		expect(store.current.sessionsHasMore).toBe(true);
		expect(ids()).toEqual(warm);

		mocks.get.mockImplementation(lists);
		await expect(store.loadMoreSessions()).resolves.toBe(true);
		expect(store.current.sessions).toHaveLength(140);
		// Nothing left to page: not an advance either.
		await expect(store.loadMoreSessions()).resolves.toBe(false);
	});

	it('a "Load older" page superseded by a reload reports it did not advance', async () => {
		await store.loadSessions(null);
		let answer!: (value: unknown) => void;
		mocks.get.mockImplementation((url: string) =>
			isHistory(url) && url.includes('cursor=c1')
				? new Promise((resolve) => { answer = resolve; })
				: lists(url));
		const append = store.loadMoreSessions();
		await vi.advanceTimersByTimeAsync(0);
		await store.loadSessions('other');
		answer(await lists(`/sessions/cursor?membership=settled&cursor=c1`));
		await expect(append).resolves.toBe(false);
	});

	it('a newer attempt aborts the previous attempt\'s count that is still out', async () => {
		mocks.get.mockImplementation((url: string, options?: Options) =>
			url.startsWith('/sessions/count') ? hang(options) : lists(url));
		await store.loadSessions(null);
		const first = (countCall()![1] as Options)?.signal;
		expect(first?.aborted).toBe(false);

		// A live-sync refresh well inside the deadline: the old count goes now.
		await vi.advanceTimersByTimeAsync(1_000);
		const refresh = store.loadSessions(null);
		await vi.advanceTimersByTimeAsync(0);
		expect(first?.aborted).toBe(true);
		await refresh;
		const counts = mocks.get.mock.calls.filter(([url]) => String(url).startsWith('/sessions/count'));
		expect(counts).toHaveLength(2);
		expect((counts[1][1] as Options)?.signal?.aborted).toBe(false);
	});

	it('an account reset aborts the committed attempt\'s count that is still out', async () => {
		mocks.get.mockImplementation((url: string, options?: Options) =>
			url.startsWith('/sessions/count') ? hang(options) : lists(url));
		await store.loadSessions(null);
		const signal = (countCall()![1] as Options)?.signal;
		expect(signal?.aborted).toBe(false);
		store.resetSessionListForAccountChange();
		expect(signal?.aborted).toBe(true);
		expect(store.current.settledTotal).toBeNull();
	});
});

describe('early sidebar list (VITE_PERF_EARLY_SESSION_LIST)', () => {
	const listCalls = () => mocks.get.mock.calls.filter(([url]) => String(url).startsWith('/sessions/cursor')).length;
	afterEach(() => vi.unstubAllEnvs());

	it('loads again when the boot load asks for a different filter', async () => {
		appData.prefetchSessions();
		await appData.loadSessions('other-tag');
		expect(mocks.get.mock.calls.some(([url]) => String(url).includes('tag_id=other-tag'))).toBe(true);
		await appData.loadSessions(null);
	});
});
