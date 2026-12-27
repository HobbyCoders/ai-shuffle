/**
 * Words of a New chat message that made no chat, while another New chat is on
 * screen. The real composer and store; the socket and the worker are stand-ins.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, waitFor } from '@testing-library/svelte';
import '$lib/test-stubs/composer-dom';
import '$lib/test-stubs/composer-range';

type Frame = Record<string, unknown>;
type Held = { url: string; body: Frame; answer: (status: number, body: unknown) => void };
const worker = vi.hoisted(() => ({ frames: [] as Frame[], receive: (_frame: Frame) => {}, creates: [] as Held[], receipt: null as string | null, connected: true }));
vi.mock('$lib/stores/session/ws-connection', () => ({ createWsConnection: (config: { onMessage: typeof worker.receive }) => {
	worker.receive = config.onMessage;
	return { activate: vi.fn(), connect: vi.fn(), disconnect: vi.fn(), isConnected: () => worker.connected,
		send: (frame: Frame) => { worker.frames.push(frame); return true; },
		resetLastMessageTime: vi.fn(), resetReconnectAttempts: vi.fn(), destroy: vi.fn() };
} }));
vi.hoisted(() => {
	const answer = (status: number, body: unknown) => new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } });
	vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
		const url = String(input);
		if (url.endsWith('/with-worktree/receipt')) return answer(worker.receipt ? 200 : 503, { session_id: worker.receipt });
		if (init?.method === 'POST' && /\/sessions(\/with-worktree)?$/.test(url)) {
			return new Promise<Response>(resolve => worker.creates.push({ url, body: JSON.parse(String(init.body)), answer: (status, body) => resolve(answer(status, body)) }));
		}
		return answer(200, url.includes('/auth/status') ? { authenticated: true, has_any_credential: true, onboarding_complete: true }
			: url.includes('/commands') ? { commands: [] } : []);
	}));
});

import ChatInput from './ChatInput.svelte';
import { activeSession } from '$lib/stores/active-session';
import { auth } from '$lib/stores/auth.svelte';
import { bindSessionOwner } from '$lib/stores/session-owner';
import { liveBanners, notify } from '$lib/stores/notifications';
import { pickOf } from '$lib/stores/session/draft-checkout';
import { get } from 'svelte/store';

const FIRST = 'first words', SECOND = 'second words';
const later = (ms: number) => new Promise(resolve => setTimeout(resolve, ms));
let editor: HTMLElement;
let form: HTMLFormElement;
let view: ReturnType<typeof mount>;
/** What the composer holds, message by message. */
const shown = () => [...editor.querySelectorAll('p')].map(p => {
	const words = p.cloneNode(true) as HTMLElement;
	words.querySelectorAll('[data-path]').forEach(chip => chip.remove());
	return words.textContent?.trim();
}).filter(Boolean);
const queries = () => worker.frames.filter(f => f.type === 'query');
const WORKER = { id: 'worker-2', name: 'Second worker' };
const FILE = '/workspace/uploads/notes.txt';
const files = () => editor.querySelectorAll(`[data-path="${FILE}"]`).length;
/** What a send would use: where it runs, and in which checkout. */
const picks = () => { const s = activeSession.current;
	return { worker: s.deviceIntent?.id ?? null, project: s.project, projectV2Id: s.projectV2Id, mode: s.mode, checkout: pickOf(s) }; };
const ROW = { kind: 'row', id: 'wt-legacy', branch: 'legacy/pick' } as const;

type How = 'auto' | 'named' | 'socket' | 'row';
async function type(words: string, how: How, uploads?: string[]) {
	activeSession.setProject('a');
	activeSession.setCheckout(how === 'socket' ? { kind: 'off' } : how === 'row' ? ROW : how === 'auto' ? { kind: 'auto' } : { kind: 'branch', branch: 'feature' });
	activeSession.setPendingRestorePrompt(words, uploads);
	await waitFor(() => expect(editor.textContent).toContain(words));
}
async function press() {
	const asked = queries().length + worker.creates.length;
	await fireEvent.submit(form);
	await waitFor(() => expect(queries().length + worker.creates.length).toBe(asked + 1));
}
async function send(words: string, how: How) {
	await type(words, how);
	await press();
	return answers(how);
}
function answers(how: How) {
	const frame = how === 'socket' || how === 'row' ? queries().at(-1)! : null;
	const create = frame ? null : worker.creates.at(-1)!;
	return {
		refuse: () => frame ? worker.receive({ type: 'error', client_message_id: frame.client_message_id, message: 'That agent no longer exists', not_created: true })
			: create!.answer(409, { detail: 'Branch taken elsewhere', not_created: true }),
		lose: () => create!.answer(500, {}),
		make: (id: string) => frame ? worker.receive({ type: 'session_created', session_id: id, request_id: frame.request_id })
			: create!.answer(200, { session_id: id, branch_name: 'feature', query_started: how === 'auto' }),
	};
}
async function leave() {
	await activeSession.switchSession('other-chat', null, null, 'Other chat', null);
	await later(0);
	activeSession.newChat();
	await waitFor(() => expect(editor.textContent).toBe(''));
}
function mount() {
	const view = render(ChatInput);
	editor = view.container.querySelector<HTMLElement>('.tiptap')!;
	form = view.container.querySelector('form')!;
	return view;
}

beforeEach(async () => {
	localStorage.clear(); sessionStorage.clear();
	Object.assign(worker, { frames: [], creates: [], receipt: null, connected: true });
	await auth.checkAuth();
	bindSessionOwner(undefined, 'admin:first');
	activeSession.newChat();
	activeSession.setProfile('coding');
	view = mount();
});
afterEach(async () => {
	cleanup();
	// A send still unanswered would hold the next test's.
	bindSessionOwner('admin:first', null);
	activeSession.resetForAccountChange();
	activeSession.newChat();
	for (const create of worker.creates) create.answer(409, { detail: 'Over', not_created: true });
	await later(5);
	for (const banner of get(liveBanners)) notify.dismissLive(banner.id);
});

const failures = ['lost answer', 'receipt found', '409 refusal', '409 refusal of a named branch', 'socket refusal', 'socket refusal of a row'] as const;
const busy = ['auto', 'named', 'socket', 'call'] as const;
const rows = failures.flatMap(failure => [
	[failure, 'idle', '-'] as const,
	...busy.flatMap(second => (['made', 'refused'] as const).map(outcome => [failure, second, outcome] as const)),
]);

describe('words of a New chat message that made no chat', () => {
	describe.each([['Local', null, WORKER], ['another worker', WORKER, null]] as const)('New chat on %s, the message for the other', (_where, here, there) => {
		it.each(rows)('%s, the New chat on screen: %s, its own chat: %s', async (failure, second, outcome) => {
			worker.receipt = failure === 'receipt found' ? 'first-chat' : null;
			const refusal = failure.includes('refusal'), row = failure.endsWith('row');
			activeSession.setNewChatAway(true);
			await type(FIRST, row ? 'row' : failure === 'socket refusal' ? 'socket' : failure.endsWith('named branch') ? 'named' : 'auto', [FILE]);
			if (!row) activeSession.setDeviceIntent(there);
			await press();
			const first = answers(row ? 'row' : failure === 'socket refusal' ? 'socket' : 'auto');
			await leave();
			activeSession.setDeviceIntent(here);
			if (second === 'call') activeSession.startSessionWithoutPrompt(), await waitFor(() => expect(worker.creates.at(-1)?.url).toMatch(/\/sessions$/));
			else if (second !== 'idle') await type(SECOND, second);
			let had = picks();
			if (second !== 'call' && second !== 'idle') await press();
			const call = second === 'call' ? worker.creates.at(-1)! : null;
			const next = call ? { make: (id: string) => call.answer(200, { session_id: id }), refuse: () => call.answer(409, { detail: 'No', not_created: true }) }
				: second === 'idle' ? null : answers(second as How);
			// An unnamed worktree has its branch named by its send, also when that is refused.
			if (second === 'auto') had = { ...had, checkout: picks().checkout };

			if (refusal) first.refuse(); else first.lose();
			await later(30);
			// Said when it is known, not when the words come back.
			const told = JSON.stringify(get(liveBanners));
			expect(told.includes('may already have been sent')).toBe(failure === 'lost answer');
			expect(told.includes('Message not sent. It is kept as a draft in New chat.')).toBe(refusal);
			expect(/heck .*worker and branch/.test(told)).toBe(failure !== 'receipt found');
			const back = failure === 'receipt found' ? [] : [FIRST];
			if (next) {
				expect(shown(), 'in the page that waits for its own chat').toEqual([]);
				expect(activeSession.current.newChatAway).toBe(false);
				if (outcome === 'made') {
					next.make('second-chat');
					await waitFor(() => expect(activeSession.current.sessionId).toBe('second-chat'));
					await later(30);
					expect(shown(), 'in the second chat').toEqual([]);
					expect(activeSession.current.draft + (sessionStorage.getItem('__aihub_draft_second-chat') ?? '')).not.toContain(FIRST);
					activeSession.newChat();
					had = picks();
				} else next.refuse();
			}
			const own = outcome === 'refused' && second !== 'call' ? [SECOND] : [];
			// The order of two that failed is not promised.
			await waitFor(() => expect(shown().sort(), 'in New chat').toEqual([...back, ...own]));
			await later(0);
			expect(files()).toBe(back.length);
			expect(activeSession.current.sessionId).toBeNull();
			expect(activeSession.current.newChatAway).toBe(refusal);
			expect(picks(), 'as New chat had them').toEqual(had);
			// Once only: nothing is left behind for a later page.
			await activeSession.switchSession('other-chat', null, null, 'Other chat', null);
			await later(0);
			expect(shown()).toEqual([]);
			activeSession.newChat();
			await waitFor(() => expect(shown().sort(), 'in New chat, opened again').toEqual([...back, ...own]));
			expect(files()).toBe(back.length);
		});
	});

	const field = document.createElement('input');
	const focusOn = (at: HTMLElement) => { (document.activeElement as HTMLElement).blur(); at.focus(); expect(document.activeElement).toBe(at); };
	it.each([['auto', field], ['socket', field], ['auto', document.body], ['socket', document.body]] as const)('leave the focus where it is once their page was left (%s)', async (how, at) => {
		document.body.append(field);
		const first = await send(FIRST, how);
		await leave();
		await later(20); // New chat's own focus, when it opens.
		focusOn(at);
		first.refuse();
		await waitFor(() => expect(shown()).toEqual([FIRST]));
		await later(20);
		expect(document.activeElement).toBe(at);
		field.remove();
	});

	it.each([[document.body, true], [field, false]] as const)('put the caret in their own page, but not from another field', async (at, caret) => {
		document.body.append(field);
		const first = await send(FIRST, 'socket');
		await later(20);
		focusOn(at);
		first.refuse();
		await waitFor(() => expect(shown()).toEqual([FIRST]));
		await later(20);
		expect(document.activeElement).toBe(caret ? editor : at);
		field.remove();
	});

	/** Sends while the socket is down: nothing is asked of the worker yet. */
	async function sendOffline(words: string) {
		await type(words, 'socket');
		await fireEvent.submit(form);
		await waitFor(() => expect(editor.textContent).toBe(''));
	}

	it('wait for a send that has left the editor and shows no message yet', async () => {
		const first = await send(FIRST, 'auto');
		await leave();
		worker.connected = false;
		await sendOffline(SECOND);
		first.refuse();
		await later(30);
		expect(activeSession.current.messages).toHaveLength(0);
		expect(shown(), 'while the socket connects').toEqual([]);
		worker.connected = true;
		await waitFor(() => expect(queries()).toHaveLength(1), { timeout: 3000 });
		answers('socket').make('second-chat');
		await waitFor(() => expect(activeSession.current.sessionId).toBe('second-chat'));
		await later(30);
		expect(shown(), 'in the second chat').toEqual([]);
		activeSession.newChat();
		await waitFor(() => expect(shown(), 'in New chat').toEqual([FIRST]));
	});

	it('that waited for the socket do not go out from the page of the next one', async () => {
		worker.connected = false;
		activeSession.setNewChatAway(true);
		await sendOffline(FIRST);
		await leave();
		await sendOffline(SECOND);
		worker.connected = true;
		await waitFor(() => expect(queries()).toHaveLength(1), { timeout: 3000 });
		await later(150);
		expect(queries().map(f => [f.prompt, f.away_mode])).toEqual([[SECOND, undefined]]);
		expect(activeSession.current.messages.map(m => m.content)).toEqual([SECOND]);
		expect(shown()).toEqual([]);
		answers('socket').make('second-chat');
		await waitFor(() => expect(activeSession.current.sessionId).toBe('second-chat'));
		activeSession.newChat();
		await waitFor(() => expect(shown()).toEqual([FIRST]));
		expect(activeSession.current.newChatAway).toBe(true);
	});

	it('that waited for the socket do not go out for the next account', async () => {
		worker.connected = false;
		await sendOffline(FIRST);
		bindSessionOwner('admin:first', 'admin:second');
		activeSession.resetForAccountChange();
		worker.connected = true;
		await later(300);
		expect(queries()).toHaveLength(0);
		expect(activeSession.current.messages).toHaveLength(0);
		expect(sessionStorage.getItem('__aihub_draft_kept-words')).toBeNull();
	});

	it('do not bring back a draft that was typed, left, opened again and sent', async () => {
		const first = await send(FIRST, 'auto');
		activeSession.setPendingRestorePrompt(SECOND);
		await waitFor(() => expect(shown()).toEqual([SECOND]));
		await activeSession.switchSession('other-chat', null, null, 'Other chat', null);
		await waitFor(() => expect(shown()).toEqual([]));
		activeSession.newChat();
		await waitFor(() => expect(shown()).toEqual([SECOND]));
		await press();
		first.refuse();
		await later(30);
		answers('auto').make('second-chat');
		await waitFor(() => expect(activeSession.current.sessionId).toBe('second-chat'));
		await later(500);
		activeSession.newChat();
		await waitFor(() => expect(shown()).toEqual([FIRST]));
	});

	it.each(['auto', 'socket'] as const)('are there after both were refused with Settings open (%s)', async (how) => {
		const first = await send(FIRST, how);
		await leave();
		const second = await send(SECOND, 'named');
		view.unmount();
		first.refuse();
		second.refuse();
		await later(30);
		// Settings opens New chat twice before its composer is there.
		activeSession.newChat();
		activeSession.newChat();
		mount();
		await waitFor(() => expect(shown()).toEqual([FIRST, SECOND]));
	});

	it.each([['row', null], ['socket', WORKER]] as const)('come back at once to a page that was never left, with its picks, in front of what was typed since (%s)', async (how, device) => {
		activeSession.setNewChatAway(true);
		await type(FIRST, how);
		activeSession.setDeviceIntent(device);
		const had = picks();
		await press();
		const first = answers(how);
		activeSession.setPendingRestorePrompt('typed since');
		await waitFor(() => expect(shown()).toEqual(['typed since']));
		first.refuse();
		await later(0);
		expect(shown()).toEqual([FIRST, 'typed since']);
		expect(activeSession.current.error).toContain('Message not sent');
		expect(picks()).toEqual(had);
		expect(activeSession.current.newChatAway).toBe(true);
	});

	it('are not sent again for the next account when the generated branch name was taken', async () => {
		const first = await send(FIRST, 'auto');
		bindSessionOwner('admin:first', 'admin:second');
		activeSession.resetForAccountChange();
		void first;
		worker.creates[0].answer(409, { detail: "Branch 'feat/first-words' already exists" });
		await later(30);
		expect(worker.creates).toHaveLength(1);
		expect(worker.frames.filter(f => f.type === 'query')).toHaveLength(0);
	});

	it('do not go out over the next account\'s socket when the chat was made without them', async () => {
		await send(FIRST, 'named');
		bindSessionOwner('admin:first', 'admin:second');
		activeSession.resetForAccountChange();
		worker.creates[0].answer(200, { session_id: 'first-chat', branch_name: 'feature' });
		await later(30);
		expect(worker.frames.filter(f => f.type === 'query')).toHaveLength(0);
	});
});
