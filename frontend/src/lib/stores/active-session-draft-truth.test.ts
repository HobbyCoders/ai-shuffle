/**
 * A new chat's checkout and its Away, on the paths that used to lose or leak
 * them: a reload, a fresh tab, opening another chat during an ordinary first
 * send, a refused send. Drives the real activeSession store; only the network
 * (a server that keeps preferences, a socket the test answers), Git and the
 * catalog are stand-ins.
 */
import { get } from 'svelte/store';
import { beforeEach, describe, expect, it, vi } from 'vitest';

const mocks = vi.hoisted(() => ({
	git: { projectId: null as string | null, hydrated: true, stale: false, status: null as { is_git_repo: boolean } | null },
	gitListeners: new Set<(state: unknown) => void>(),
	catalog: { projects: [{ id: 'a' }], clusterProjects: [], profiles: [], sessions: [] },
	frames: [] as Record<string, unknown>[],
	online: true,
	receive: (_frame: Record<string, unknown>) => {},
	preferences: new Map<string, unknown>(),
}));
vi.mock('./git.svelte', () => ({ git: {
	get current() { return mocks.git; },
	subscribe(listener: (state: unknown) => void) { mocks.gitListeners.add(listener); listener(mocks.git); return () => mocks.gitListeners.delete(listener); },
} }));
vi.mock('./app-data.svelte', () => ({ appData: { get current() { return mocks.catalog; }, projectCatalogLoaded: true,
	loadSessions: vi.fn(), loadApiUserSessions: vi.fn(), mergeSessionPatch: vi.fn(() => true) } }));
vi.mock('./session/ws-connection', () => ({ createWsConnection: (config: { onMessage: typeof mocks.receive }) => {
	mocks.receive = config.onMessage;
	return { activate: vi.fn(), connect: vi.fn(), disconnect: vi.fn(), isConnected: () => true,
		send: (frame: Record<string, unknown>) => { if (mocks.online) mocks.frames.push(frame); return mocks.online; },
		resetLastMessageTime: vi.fn(), resetReconnectAttempts: vi.fn(), destroy: vi.fn() };
} }));

import { workerGitTargetKey } from '$lib/components/layout/worker-git-target';

let active: (typeof import('./active-session'))['activeSession'];

/** A page load; the tab's sessionStorage and the server's preferences are what survive it. */
async function openPage() {
	vi.resetModules();
	mocks.gitListeners.clear();
	mocks.git = { projectId: null, hydrated: false, stale: false, status: null };
	mocks.frames.length = 0;
	mocks.online = true;
	active = (await import('./active-session')).activeSession;
}
async function reload() { await openPage(); await active.init(); }
async function freshTab() { sessionStorage.clear(); await reload(); }

function gitAnswers() {
	mocks.git = { projectId: 'a', hydrated: true, stale: false, status: { is_git_repo: true } };
	for (const listener of mocks.gitListeners) listener(mocks.git);
}
/** The next chat creations over HTTP answer this. */
function creates(status: number, body: unknown, after: Promise<void> = Promise.resolve()) {
	const other = globalThis.fetch;
	vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
		if (init?.method !== 'POST' || !/\/sessions(\/with-worktree)?$/.test(String(url))) return other(url, init);
		await after;
		return new Response(JSON.stringify(body), { status, headers: { 'content-type': 'application/json' } });
	}));
}
/** The worktree receipt answers this (null: the worker cannot be reached). */
function receipt(sessionId: string | null) {
	const other = globalThis.fetch, asked: string[] = [];
	vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
		if (!String(url).endsWith('/with-worktree/receipt')) return other(url, init);
		asked.push(JSON.parse(String(init?.body)).client_message_id);
		return new Response(JSON.stringify(sessionId ? { session_id: sessionId } : {}), { status: sessionId ? 200 : 503, headers: { 'content-type': 'application/json' } });
	}));
	return asked;
}
const banners = async () => { const { liveBanners } = await import('./notifications'); return JSON.stringify(get(liveBanners)); };
/** What signing in as someone else does to this page (live-sync.ts). */
async function changeAccount() {
	const { bindSessionOwner } = await import('./session-owner');
	if (bindSessionOwner('admin:first', 'admin:second')) active.resetForAccountChange();
}
const typed = (text: string) => JSON.stringify({ type: 'doc', content: [{ type: 'paragraph', content: [{ type: 'text', text }] }] });
const query = () => mocks.frames.find(f => f.type === 'query')!;
const savedForDevice = () => [...mocks.preferences].find(([key]) => key.startsWith('active_session'))?.[1] as Record<string, unknown> | undefined;

beforeEach(async () => {
	localStorage.clear(); sessionStorage.clear(); mocks.preferences.clear();
	vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
		const key = decodeURIComponent(String(url).split('/preferences/')[1] ?? '');
		if (init?.method === 'PUT' && key) mocks.preferences.set(key, JSON.parse(String(init.body)).value);
		const value = mocks.preferences.get(key);
		return new Response(JSON.stringify(key ? (value ? { key, value } : null) : {}), { status: 200, headers: { 'content-type': 'application/json' } });
	}));
	await openPage();
	active.newChat();
	active.setProfile('claude-code');
});

describe('the checkout of a new chat', () => {
	beforeEach(() => {
		gitAnswers();
		active.setProject('a');
		active.setCheckout({ kind: 'branch', branch: 'feature' });
		active.setDraft(typed('fix it'));
	});

	it('comes back after a reload, before Git has answered and after', async () => {
		await reload();
		expect(active.current).toMatchObject({ project: 'a', worktreeIntent: 'worktree', worktreeBranch: 'feature' });
		gitAnswers();
		expect(active.current).toMatchObject({ worktreeIntent: 'worktree', worktreeBranch: 'feature' });
	});

	it('stays gone after a reload once Worktree was turned off, for Git, the send and turning it on again', async () => {
		active.setNewChatAway(true);
		active.setWorktreeIntent('local');
		await reload();
		gitAnswers();
		expect(active.current).toMatchObject({ project: 'a', worktreeIntent: 'local', worktreeBranch: '', worktreeId: null, newChatAway: true });
		expect(workerGitTargetKey({ ...active.current, projectV2Id: 'pv2' })).toBe(JSON.stringify(['local', null]));
		active.setWorktreeIntent('worktree');
		expect(active.current.worktreeBranch).toBe('');
	});

	it('is not brought back by a slot saved with Worktree off and a branch left in it', async () => {
		const slot = JSON.parse(sessionStorage.getItem('ai-shuffle-active-session')!);
		sessionStorage.setItem('ai-shuffle-active-session', JSON.stringify({ ...slot, worktreeIntent: 'local' }));
		await reload();
		expect(active.current).toMatchObject({ worktreeIntent: 'local', worktreeBranch: '' });
	});
});

/** What New chat's composer does once it may: takes the words kept for it. */
async function collected(): Promise<string> {
	let words: ReturnType<typeof active.collectKeptWords> = [];
	await vi.waitFor(() => expect(words = active.collectKeptWords()).not.toEqual([]));
	expect(active.collectKeptWords()).toEqual([]);
	return words.map(({ doc }) => JSON.parse(doc).content[0].content[0].text).join('|');
}

describe('Away on a new chat', () => {
	beforeEach(() => {
		active.setNewChatAway(true);
		active.setDraft(typed('work alone'));
	});

	it('comes back with its draft after a reload, and never starts a fresh tab', async () => {
		await vi.waitFor(() => expect(savedForDevice()).toBeTruthy(), { timeout: 2000 });
		expect(savedForDevice()).not.toHaveProperty('newChatAway');
		await reload();
		expect(active.current.newChatAway).toBe(true);
		await freshTab();
		expect(active.current.newChatAway).toBe(false);
	});

	it('goes with the send: words typed before the chat exists are a new draft', async () => {
		await active.sendMessage('work alone');
		expect(query()).toMatchObject({ session_id: null, away_mode: true });
		active.setDraft(typed('something else'));
		await active.switchSession('other-chat', null, null, 'Other chat', null);
		active.newChat();
		expect(active.current).toMatchObject({ draft: typed('something else'), newChatAway: false });

		// The first chat's answer arrives late and changes nothing here.
		mocks.receive({ type: 'session_created', session_id: 'first', request_id: query().request_id, away_mode: true });
		expect(active.current).toMatchObject({ sessionId: null, newChatAway: false });
	});

	it('comes back with the words of a refused send, and a New chat keeps both', async () => {
		await active.sendMessage('work alone');
		mocks.receive({ type: 'error', client_message_id: query().client_message_id, message: 'That agent no longer exists', not_created: true });
		expect(await collected()).toBe('work alone');
		expect(active.current).toMatchObject({ sessionId: null, newChatAway: true });
		active.setDraft(typed('work alone'));
		active.newChat();
		expect(active.current).toMatchObject({ draft: typed('work alone'), newChatAway: true });
	});

	it('comes back when the refusal arrives while another chat is open', async () => {
		await active.sendMessage('work alone');
		const { client_message_id } = query();
		await active.switchSession('other-chat', null, null, 'Other chat', null);
		mocks.receive({ type: 'error', client_message_id, message: 'That agent no longer exists', not_created: true });
		expect(active.current.newChatAway).toBeFalsy();
		active.newChat();
		expect(await collected()).toBe('work alone');
		expect(active.current).toMatchObject({ sessionId: null, newChatAway: true });
	});

	it('is kept with the words through a reload before New chat opens again', async () => {
		await active.sendMessage('work alone');
		const { client_message_id } = query();
		await active.switchSession('other-chat', null, null, 'Other chat', null);
		mocks.receive({ type: 'error', client_message_id, message: 'That agent no longer exists', not_created: true });
		await reload();
		active.newChat();
		expect(await collected()).toBe('work alone');
		expect(active.current.newChatAway).toBe(true);
	});

	it('stays gone after an error that does not say whether the chat was made; the words come back', async () => {
		await active.sendMessage('work alone');
		mocks.receive({ type: 'error', client_message_id: query().client_message_id, session_id: 'maybe', message: 'The worker did not confirm creating it' });
		expect(await collected()).toBe('work alone');
		expect(active.current).toMatchObject({ sessionId: null, newChatAway: false });
	});

	it('of a call comes back only when the worker says no chat was made', async () => {
		creates(409, { detail: 'It may or may not have been created on that device.' });
		expect(await active.startSessionWithoutPrompt()).toBeNull();
		expect(active.current.newChatAway).toBe(false);
		active.setNewChatAway(true);
		creates(409, { detail: 'That device is offline.', not_created: true });
		expect(await active.startSessionWithoutPrompt()).toBeNull();
		expect(active.current.newChatAway).toBe(true);
	});

	it.each([
		['a named branch', { kind: 'branch', branch: 'feature' }, true],
		['a named branch, answer unclear', { kind: 'branch', branch: 'feature' }, false],
		['an auto-named branch', { kind: 'auto' }, true],
	] as const)('and the words of a worktree create refused after the user left: %s', async (_name, pick, said) => {
		gitAnswers();
		active.setProject('a');
		active.setCheckout(pick);
		active.setDraft(typed('work alone'));
		let refuse!: () => void;
		creates(409, { detail: 'Branch taken elsewhere', ...(said ? { not_created: true } : {}) }, new Promise<void>(resolve => { refuse = resolve; }));
		const onAwayRefused = vi.fn();
		const sent = active.sendMessage('work alone', { onAwayRefused });
		active.setDraft('');
		await active.switchSession('other-chat', null, null, 'Other chat', null);
		refuse();
		// False is what makes the composer keep the words, with Away if said here.
		expect(await sent).toBe(false);
		expect(onAwayRefused).toHaveBeenCalledTimes(said ? 1 : 0);
		expect(active.current.newChatAway).toBeFalsy();
	});

	it.each([
		['after the user left', 'after', null],
		['after the user left, the chat is there', 'after', 'made'],
		['while the page still checks it', 'before', null],
		['while the page still checks it, the chat is there', 'before', 'made'],
	] as const)('a worktree create with a lost answer %s', async (_name, failed, made) => {
		gitAnswers();
		active.setProject('a');
		active.setCheckout({ kind: 'auto' });
		let fail!: () => void;
		creates(500, { detail: 'Internal server error' }, new Promise<void>(resolve => { fail = resolve; }));
		receipt(made);
		const sent = active.sendMessage('work alone');
		// What the composer does once the message is on its way.
		active.setDraft('');
		if (failed === 'before') { fail(); await sent; }
		await active.switchSession('other-chat', null, null, 'Other chat', null);
		fail();
		// Never "not sent": that would have the composer say so.
		expect(await sent).toBe(true);
		const { pendingOpening } = await import('./session/worktree-opening');
		await vi.waitFor(() => expect(pendingOpening()).toBeNull());
		await new Promise(resolve => setTimeout(resolve, 0));
		active.newChat();
		if (made) expect(active.collectKeptWords()).toEqual([]);
		else expect(await collected()).toBe('work alone');
		expect(active.current).toMatchObject({ draft: '', newChatAway: false, worktreeBranch: '' });
		expect((await banners()).includes('may already have been sent')).toBe(!made);
	});
});

describe('a worktree picked by its row, sent over the socket', () => {
	beforeEach(async () => {
		gitAnswers();
		active.setProject('a');
		active.setCheckout({ kind: 'row', id: 'wt-legacy', branch: 'legacy/pick' });
		active.setDraft(typed('work there'));
		await active.sendMessage('work there');
		expect(query()).toMatchObject({ session_id: null, run_in_worktree: 'wt-legacy' });
		active.setDraft('');
	});
	const leave = () => active.switchSession('other-chat', null, null, 'Other chat', null);
	const refuse = () => mocks.receive({ type: 'error', client_message_id: query().client_message_id, message: 'That agent no longer exists', not_created: true });

	it.each([false, true])('is that chat\'s alone once the user has left, before the chat is there (queued first: %s)', async (queued) => {
		// The admission can be read before this page adopts the chat.
		if (queued) mocks.receive({ type: 'query_queued', session_id: null, client_message_id: query().client_message_id, turn_id: 't1' });
		await leave();
		if (queued) active.newChat();
		mocks.receive({ type: 'session_created', session_id: 'first', request_id: query().request_id });
		active.newChat();
		expect(active.current).toMatchObject({ sessionId: null, project: '', worktreeIntent: 'local', worktreeId: null, selectedWorktreeBranch: null });
	});

	it.each([
		['another chat is open', async () => { await leave(); refuse(); active.newChat(); }],
		['a New chat is open', async () => { await leave(); active.newChat(); refuse(); }],
	])('does not come back with the words of a refusal once the user has left: %s', async (_name, act) => {
		await act();
		expect(await collected()).toBe('work there');
		expect(active.current).toMatchObject({ sessionId: null, worktreeId: null, worktreeBranch: '', selectedWorktreeBranch: null });
	});

	it('stays on the page of a refusal that the user has not left', async () => {
		refuse();
		expect(await collected()).toBe('work there');
		expect(active.current).toMatchObject({ sessionId: null, mode: 'code', project: 'a',
			worktreeIntent: 'worktree', worktreeId: 'wt-legacy', selectedWorktreeBranch: 'legacy/pick' });
	});

	it('does not replace what the next draft picked before the refusal', async () => {
		await leave();
		active.newChat();
		active.setProject('b');
		refuse();
		expect(await collected()).toBe('work there');
		expect(active.current).toMatchObject({ project: 'b', worktreeId: null });
	});

	it('stays with the draft when the message never went out', async () => {
		active.newChat();
		active.setProject('a');
		active.setCheckout({ kind: 'row', id: 'wt-legacy', branch: 'legacy/pick' });
		active.setDraft(typed('not out'));
		mocks.online = false;
		expect(await active.sendMessage('not out')).toBe(false);
		await leave();
		active.newChat();
		expect(active.current).toMatchObject({ draft: typed('not out'), project: 'a', worktreeId: 'wt-legacy' });
	});
});

describe('words of a message whose chat did not come', () => {
	/** Worktree creates that answer when told to, in the order sent. */
	function heldCreates() {
		const other = globalThis.fetch;
		const held: { body: Record<string, unknown>; answer: (status: number, body: unknown) => void }[] = [];
		vi.stubGlobal('fetch', vi.fn((url: string, init?: RequestInit) => !String(url).endsWith('/sessions/with-worktree') ? other(url, init)
			: new Promise(resolve => held.push({ body: JSON.parse(String(init?.body)), answer: (status, body) =>
				resolve(new Response(JSON.stringify(body), { status, headers: { 'content-type': 'application/json' } })) }))));
		return held;
	}
	function sendInWorktree(words: string, pick: Parameters<typeof active.setCheckout>[0] = { kind: 'auto' }) {
		active.setProject('a');
		active.setCheckout(pick);
		active.setNewChatAway(true);
		const sent = active.sendMessage(words);
		active.setDraft('');
		return sent;
	}
	const leave = () => active.switchSession('other-chat', null, null, 'Other chat', null);

	const taken = { detail: 'Branch taken elsewhere', not_created: true };
	it.each([
		['is lost', { kind: 'auto' }, 500, {}],
		['is a refusal', { kind: 'auto' }, 409, taken],
		['is a refusal of a named branch', { kind: 'branch', branch: 'feature' }, 409, taken],
	] as const)('never reach the next account when the answer %s', async (_name, pick, status, body) => {
		gitAnswers();
		const held = heldCreates(), asked = receipt('made');
		const sent = sendInWorktree('private words', pick);
		await vi.waitFor(() => expect(held).toHaveLength(1));
		await changeAccount();
		active.newChat();
		held[0].answer(status, body);
		await sent;
		expect(asked).toEqual([]);
		expect(JSON.stringify(active.current)).not.toContain('private words');
		expect(active.current.newChatAway).toBe(false);
		expect(await banners()).not.toContain('may already have been sent');
	});

	it('are not handed to the next account by a refusal it never saw', async () => {
		gitAnswers();
		active.setProject('a');
		active.setCheckout({ kind: 'row', id: 'wt-legacy', branch: 'legacy/pick' });
		await active.sendMessage('private words');
		await leave();
		mocks.receive({ type: 'error', client_message_id: query().client_message_id, message: 'That agent no longer exists', not_created: true });
		await changeAccount();
		active.newChat();
		expect(active.collectKeptWords()).toEqual([]);
		expect(sessionStorage.getItem('__aihub_draft_kept-words')).toBeNull();
		expect(active.current).toMatchObject({ project: '', worktreeId: null });
	});

	it.each([
		['its receipt names its chat', 'made'],
		['nobody knows', null],
	])('stay out of a second one sent meanwhile: %s', async (_name, made) => {
		gitAnswers();
		const held = heldCreates(), asked = receipt(made);
		const first = sendInWorktree('first words');
		await vi.waitFor(() => expect(held).toHaveLength(1));
		await leave();
		active.newChat();
		void sendInWorktree('second words');
		await vi.waitFor(() => expect(held).toHaveLength(2));
		held[0].answer(500, {});
		expect(await first).toBe(true);
		expect(asked).toEqual([held[0].body.client_message_id]);
		expect(active.collectKeptWords()).toEqual([]);
		held[1].answer(200, { session_id: 'second-chat', branch_name: 'second', query_started: true });
		await vi.waitFor(() => expect(active.current.sessionId).toBe('second-chat'));
		expect(active.collectKeptWords()).toEqual([]);
		expect(JSON.stringify(active.current)).not.toContain('first words');
		active.newChat();
		if (made) expect(active.collectKeptWords()).toEqual([]);
		else expect(await collected()).toBe('first words');
		expect((await banners()).includes('may already have been sent')).toBe(!made);
	});

	it('come to the New chat that a second one became again when it was refused', async () => {
		gitAnswers();
		const held = heldCreates();
		receipt(null);
		const first = sendInWorktree('first words');
		await vi.waitFor(() => expect(held).toHaveLength(1));
		await leave();
		active.newChat();
		const second = sendInWorktree('second words');
		await vi.waitFor(() => expect(held).toHaveLength(2));
		held[0].answer(500, {});
		await first;
		held[1].answer(409, { detail: 'Branch taken elsewhere', not_created: true });
		expect(await second).toBe(false);
		expect(await collected()).toBe('first words');
	});
});
