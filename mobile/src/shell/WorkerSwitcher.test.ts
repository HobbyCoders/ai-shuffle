import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/svelte';
import { tick } from 'svelte';
import type { Install } from '$lib/api/installs';

vi.mock('$lib/api/installs', () => ({ listInstalls: vi.fn() }));
vi.mock('$lib/stores/app-data.svelte', async () => {
	const { writable } = await import('svelte/store');
	return { sessions: writable([]) };
});
vi.mock('$lib/stores/active-session', async () => {
	const { writable } = await import('svelte/store');
	return { streamingSessions: writable(new Map()), activeSession: writable({ sessionId: null, project: 'garden', projectV2Id: null }) };
});
const call = vi.hoisted(() => ({ active: false }));
vi.mock('$lib/services/voiceCall', async () => {
	const { writable } = await import('svelte/store');
	return { voiceCallState: writable({ sessionId: 's1' }), isCallActiveFor: () => call.active, hangup: vi.fn(async () => {}) };
});

import { get } from 'svelte/store';
import { listInstalls } from '$lib/api/installs';
import { hangup } from '$lib/services/voiceCall';
import { refreshWorkerPresence, resetWorkerPresence, workerInstalls } from '$lib/stores/worker-presence';
import { createMessageSender, trackSend } from '$lib/stores/session/message-sender';
import WorkerSwitcher from './WorkerSwitcher.svelte';

type TestWindow = Window & { shuffleShell?: unknown };
const realLocation = window.location;
const postMessage = vi.fn();
const posted = () => postMessage.mock.calls.map(([raw]) => JSON.parse(raw));
const installs: Install[] = [
	{ id: 'pc', device_name: 'DesktopWorker', base_url: 'https://pc.test', platform: null, version: null, capabilities: {}, last_seen: null, online: true, is_self: true },
	{ id: 'nas', device_name: 'ServerWorker', base_url: 'https://nas.test', platform: null, version: null, capabilities: {}, last_seen: null, online: true, is_self: false }
];
const reply = (count = 2) => ({ installs: installs.slice(0, count).map((worker) => ({ ...worker })), self_instance_id: 'pc' });

function inApp(capabilities: string[], bridge = true) {
	window.__SHUFFLE_MOBILE__ = { apiOrigin: 'https://pc.test', token: 'shc_test', native: { platform: 'android', bridge: 1, capabilities } };
	if (bridge) (window as TestWindow).shuffleShell = { postMessage };
}
const tell = async (type: string, detail: unknown) => { window.dispatchEvent(new CustomEvent(type, { detail })); await tick(); };
const appList = () => tell('shuffleworkers', { workers: [
	{ id: 'w1', name: 'DesktopWorker', online: true, current: true, authorized: true, origin: null },
	{ id: 'w2', name: 'ServerWorker', online: true, current: false, authorized: true, origin: 'https://nas.test' },
	{ id: 'w3', name: 'Laptop', online: true, current: false, authorized: true, origin: null }
] });

/** Mounted, with what it says to the shell. */
function show(open = false) {
	const said = { open, name: null as string | null, trouble: null as string | null, label: '', notable: null as string | null };
	const props = {};
	for (const key of Object.keys(said) as (keyof typeof said)[]) {
		Object.defineProperty(props, key, { enumerable: true, get: () => said[key], set: (v) => { (said[key] as unknown) = v; } });
	}
	return { said, ...render(WorkerSwitcher, { props }) };
}
const connected = (said: { label: string }) => waitFor(() => expect(said.label).toBe('Connected to DesktopWorker'));
const row = (name: string) => screen.getByRole('radio', { name: new RegExp(name) });

beforeEach(() => {
	postMessage.mockReset();
	vi.mocked(listInstalls).mockReset().mockResolvedValue(reply());
});

afterEach(() => {
	cleanup();
	resetWorkerPresence();
	call.active = false;
	localStorage.clear();
	sessionStorage.clear();
	vi.useRealTimers();
	vi.restoreAllMocks();
	Object.defineProperty(window, 'location', { configurable: true, value: realLocation });
	delete window.__SHUFFLE_MOBILE__;
	delete (window as TestWindow).shuffleShell;
});

describe('the worker line', () => {
	it('is there with two workers, or in the app, and not for one worker in a browser', async () => {
		let { said } = show();
		await connected(said);
		expect(said.name).toBe('DesktopWorker');
		cleanup();
		localStorage.clear();
		vi.mocked(listInstalls).mockResolvedValue(reply(1));
		({ said } = show());
		await connected(said);
		expect(said.name).toBeNull();
		cleanup();
		inApp(['worker-switch']);
		({ said } = show());
		await connected(said);
		expect(said.name).toBe('DesktopWorker');
	});

	it('is named from the first paint once it was known', async () => {
		const { said } = show();
		await connected(said);
		cleanup();
		vi.mocked(listInstalls).mockReturnValue(new Promise(() => {}));
		const next = show();
		await tick();
		expect(next.said.name).toBe('DesktopWorker');
	});

	it('uses the fresh current-worker request instead of an old offline registry heartbeat', async () => {
		const workers = reply();
		workers.installs[0].online = false;
		vi.mocked(listInstalls).mockResolvedValue(workers);
		const { said } = show();
		await connected(said);
		expect(said.trouble).toBeNull();
	});

	it('is worth saying in a chat only when offline or not the usual worker', async () => {
		let { said } = show();
		await connected(said);
		expect(said.notable).toBeNull();
		await fireEvent(window, new Event('offline'));
		expect([said.notable, said.trouble]).toEqual(['DesktopWorker out of reach', 'out of reach']);
		await fireEvent(window, new Event('online'));
		await connected(said);
		expect(listInstalls).toHaveBeenCalledTimes(2);
		cleanup();
		localStorage.setItem('ai-shuffle:usual-worker', 'another');
		({ said } = show());
		await waitFor(() => expect(said.notable).toBe('On DesktopWorker'));
	});

	it('asks for the worker list once together with the composer', async () => {
		const { said } = show();
		void refreshWorkerPresence();
		await connected(said);
		expect(listInstalls).toHaveBeenCalledTimes(1);
		expect(get(workerInstalls)).toHaveLength(2);
	});

	it('cancels a pending status request when it unmounts', async () => {
		const signals: AbortSignal[] = [];
		vi.mocked(listInstalls).mockImplementationOnce((options) => new Promise((_, reject) => {
			const signal = options!.signal!;
			signals.push(signal);
			signal.addEventListener('abort', () => reject(new DOMException('Aborted', 'AbortError')), { once: true });
		}));
		const { unmount } = show();
		await tick();
		expect(signals[0].aborted).toBe(false);
		unmount();
		expect(signals[0].aborted).toBe(true);
	});
});

describe('switching in the app', () => {
	it('names the worker itself for as long as it is there, and asks for the list', async () => {
		inApp(['worker-list']);
		const { said, unmount } = show();
		await connected(said);
		expect(posted()).toContainEqual({ type: 'worker-bar', shown: true });
		expect(posted()).toContainEqual({ type: 'worker-list' });
		expect(posted()).not.toContainEqual({ type: 'worker-bar', shown: false });
		unmount();
		expect(posted().at(-1)).toEqual({ type: 'worker-bar', shown: false });
	});

	it('answers the tap at once, asks the app by its id, and comes back with the reason when refused', async () => {
		inApp(['worker-list']);
		const { said } = show(true);
		await connected(said);
		await appList();
		expect(screen.getAllByRole('radio')).toHaveLength(3);
		await fireEvent.click(row('ServerWorker'));
		expect(posted().at(-1)).toEqual({ type: 'connect', worker: 'w2' });
		expect(row('ServerWorker').textContent).toContain('Connecting');
		expect([said.name, said.trouble]).toEqual(['ServerWorker', 'connecting']);
		// One switch at a time.
		await fireEvent.click(row('ServerWorker'));
		expect(posted().filter((m) => m.type === 'connect')).toHaveLength(1);
		await tell('shuffleconnect', { worker: 'w2', state: 'connecting' });
		await tell('shuffleconnect', { worker: 'w2', state: 'refused', message: '<b>No answer</b>' });
		expect(screen.getByRole('alert').textContent).toBe('<b>No answer</b>');
		// On the row, and part of what it is called.
		expect(row('No answer')).toBe(row('ServerWorker'));
		expect([said.name, said.trouble, said.open]).toEqual(['DesktopWorker', null, true]);
	});

	it('does not wait for ever for an app that says nothing', async () => {
		inApp(['worker-list']);
		const { said } = show(true);
		await connected(said);
		await appList();
		vi.useFakeTimers();
		await fireEvent.click(row('ServerWorker'));
		await vi.advanceTimersByTimeAsync(5000);
		expect(screen.getByRole('alert').textContent).toBe('Could not connect to ServerWorker');
	});

	it('hears only the answer to what it last asked', async () => {
		inApp(['worker-list']);
		// The directory comes after the tap: the row stays the one that was tapped.
		let arrive!: (workers: ReturnType<typeof reply>) => void;
		vi.mocked(listInstalls).mockReturnValue(new Promise((resolve) => { arrive = resolve; }));
		const { said } = show(true);
		await appList();
		vi.useFakeTimers();
		const answer = (worker: string, state: string) => tell('shuffleconnect', { worker, state, message: `about ${worker}` });
		await fireEvent.click(row('ServerWorker'));
		arrive(reply());
		await vi.advanceTimersByTimeAsync(0);
		expect(row('ServerWorker').textContent).toContain('Connecting');
		await vi.advanceTimersByTimeAsync(5000);
		expect(screen.getByRole('alert').textContent).toBe('Could not connect to ServerWorker');
		// Settled, and the sheet is closed: a late answer opens nothing.
		said.open = false;
		for (const state of ['connecting', 'refused']) await answer('w2', state);
		expect([said.open, said.trouble]).toEqual([false, null]);
		// Laptop is asked now: the first worker's answers are not about it.
		await fireEvent.click(row('Laptop'));
		for (const state of ['connecting', 'refused']) await answer('w2', state);
		expect([said.name, said.trouble]).toEqual(['Laptop', 'connecting']);
		await vi.advanceTimersByTimeAsync(4000);
		await answer('w3', 'connecting');
		await vi.advanceTimersByTimeAsync(29_000);
		expect(said.trouble).toBe('connecting');
		await answer('w3', 'refused');
		expect(screen.getByRole('alert').textContent).toBe('about w3');
	});

	describe('the unsent drafts', () => {
		const handed = () => localStorage.getItem('ai-shuffle:parked-drafts');
		const hide = async (state: 'hidden' | 'visible') => {
			vi.spyOn(document, 'visibilityState', 'get').mockReturnValue(state);
			document.dispatchEvent(new Event('visibilitychange'));
			await tick();
		};
		async function ready(capabilities = ['worker-list']) {
			inApp(capabilities);
			sessionStorage.setItem('ai-shuffle-session-owner', '"admin:sam"');
			sessionStorage.setItem('__aihub_draft_new', 'half a thought');
			const { said } = show(true);
			await connected(said);
			if (capabilities.includes('worker-list')) await appList();
			vi.useFakeTimers();
		}

		it.each([['worker-list'], ['worker-switch']])('are left for the way back by a switch with %s, until it fails', async (capability) => {
			await ready([capability]);
			await hide('hidden');
			expect(handed()).toBeNull();
			await hide('visible');
			await fireEvent.click(row('ServerWorker'));
			expect(JSON.parse(handed()!).newChat).toMatchObject({ draft: 'half a thought', project: 'garden' });
			await vi.advanceTimersByTimeAsync(5000);
			expect(handed()).toBeNull();
		});

		it('are taken back on a refusal and when the page is shown again', async () => {
			await ready();
			await fireEvent.click(row('ServerWorker'));
			await tell('shuffleconnect', { worker: 'w2', state: 'refused' });
			expect(handed()).toBeNull();
			await fireEvent.click(row('ServerWorker'));
			expect(handed()).not.toBeNull();
			await hide('visible');
			expect(handed()).toBeNull();
		});

		it('are those still unsent when the page goes', async () => {
			await ready();
			await fireEvent.click(row('ServerWorker'));
			await tell('shuffleconnect', { worker: 'w2', state: 'connecting' });
			sessionStorage.removeItem('__aihub_draft_new');
			sessionStorage.setItem('__aihub_draft_s1', 'typed meanwhile');
			await hide('hidden');
			expect(JSON.parse(handed()!)).toMatchObject({ newChat: null, chats: { __aihub_draft_s1: 'typed meanwhile' } });
		});

		/** Send as the composer does: the draft goes at once, and comes back when the send is refused. */
		function sending() {
			let settle!: (sent: boolean) => void;
			const send = trackSend(() => new Promise<boolean>((resolve) => (settle = resolve)));
			sessionStorage.removeItem('__aihub_draft_new');
			void send.then((sent) => { if (!sent) sessionStorage.setItem('__aihub_draft_new', 'half a thought'); });
			return settle;
		}
		const asked = () => posted().filter((m) => m.type === 'connect').map((m) => m.worker);

		it.each([['sent', true], ['put back', false]])('wait for a message on its way out, until it is %s', async (_, sent) => {
			await ready();
			const settle = sending();
			await fireEvent.click(row('ServerWorker'));
			await vi.advanceTimersByTimeAsync(20_000);
			expect(row('ServerWorker').textContent).toContain('Connecting');
			expect([asked(), handed()]).toEqual([[], null]);
			settle(sent);
			await vi.advanceTimersByTimeAsync(100);
			expect(asked()).toEqual(['w2']);
			if (sent) expect(handed()).toBeNull();
			else expect(JSON.parse(handed()!).newChat).toMatchObject({ draft: 'half a thought', project: 'garden' });
		});

		it('leave a worker that cannot be reached, with the message as a draft', async () => {
			await ready();
			const state = { sessionId: 's1', messages: [], queuedMessages: [], worktreeIntent: 'local', mode: 'code', title: 'Plan', project: 'garden' };
			const sender = createMessageSender({
				update: () => {}, getState: () => state, internal: {}, persistSession: () => {}, appData: {}, sessionEphemeralCache: { remove: () => {} },
				wsConn: { isConnected: () => false, connect: () => {}, send: () => false, resetReconnectAttempts: () => {} },
				stopTimeout: { get: () => null, set: () => {} }, getActiveSession: () => sender
			} as never);
			void sender.sendMessage('an answer').then((sent) => { if (!sent) sessionStorage.setItem('__aihub_draft_s1', 'an answer'); });
			await fireEvent.click(row('ServerWorker'));
			expect(asked()).toEqual([]);
			await vi.advanceTimersByTimeAsync(3200);
			expect(asked()).toEqual(['w2']);
			expect(JSON.parse(handed()!).chats).toEqual({ __aihub_draft_s1: 'an answer' });
		});

		it('go with the last pick, or with none once the sheet is closed', async () => {
			await ready();
			let settle = sending();
			await fireEvent.click(row('ServerWorker'));
			expect(row('Laptop').getAttribute('aria-disabled')).toBe('false');
			await fireEvent.click(row('Laptop'));
			settle(true);
			await vi.advanceTimersByTimeAsync(300);
			expect(asked()).toEqual(['w3']);
			await tell('shuffleconnect', { worker: 'w3', state: 'refused' });
			settle = sending();
			await fireEvent.click(row('ServerWorker'));
			await fireEvent.click(screen.getByRole('button', { name: 'Close' }));
			settle(true);
			await vi.advanceTimersByTimeAsync(300);
			expect(asked()).toEqual(['w3']);
		});

		it('go nowhere when the person taps the worker they are on', async () => {
			await ready();
			const settle = sending();
			await fireEvent.click(row('ServerWorker'));
			await fireEvent.click(row('DesktopWorker'));
			settle(false);
			await vi.advanceTimersByTimeAsync(300);
			expect([asked(), handed()]).toEqual([[], null]);
		});

		it('stay with the page a voice call keeps', async () => {
			await ready();
			vi.spyOn(window, 'confirm').mockReturnValue(true);
			call.active = true; // and the hangup does not end it
			await fireEvent.click(row('ServerWorker'));
			await vi.advanceTimersByTimeAsync(0);
			expect(posted().at(-1)).toEqual({ type: 'connect', worker: 'w2' });
			await hide('hidden');
			expect(handed()).toBeNull();
		});
	});

	it('asks before a switch ends a voice call', async () => {
		inApp(['worker-list']);
		const { said } = show(true);
		await connected(said);
		await appList();
		call.active = true;
		const confirm = vi.spyOn(window, 'confirm').mockReturnValueOnce(false).mockReturnValueOnce(true);
		await fireEvent.click(row('ServerWorker'));
		expect(posted().some((m) => m.type === 'connect')).toBe(false);
		expect(said.trouble).toBeNull();
		await fireEvent.click(row('ServerWorker'));
		await waitFor(() => expect(posted().at(-1)).toEqual({ type: 'connect', worker: 'w2' }));
		expect(confirm).toHaveBeenCalledTimes(2);
	});

	it.each([['closed', []], ['unmounted', []], ['given another pick', ['w3']]])('goes by the last word when the sheet is %s while a call hangs up', async (what, asked) => {
		inApp(['worker-list']);
		const { said, unmount } = show(true);
		await connected(said);
		await appList();
		vi.useFakeTimers();
		vi.spyOn(window, 'confirm').mockReturnValue(true);
		call.active = true;
		let ended!: () => void;
		vi.mocked(hangup).mockReturnValueOnce(new Promise<void>((resolve) => { ended = resolve; }) as never);
		await fireEvent.click(row('ServerWorker'));
		if (what === 'closed') await fireEvent.click(screen.getByRole('button', { name: 'Close' }));
		else if (what === 'unmounted') unmount();
		else await fireEvent.click(row('Laptop'));
		call.active = false;
		ended();
		await vi.advanceTimersByTimeAsync(500);
		expect(posted().filter((m) => m.type === 'connect').map((m) => m.worker)).toEqual(asked);
	});

	it('waits for a message sent while an earlier pick\'s call was still ending', async () => {
		inApp(['worker-list']);
		const { said } = show(true);
		await connected(said);
		await appList();
		vi.useFakeTimers();
		vi.spyOn(window, 'confirm').mockReturnValue(true);
		call.active = true;
		let ended!: () => void;
		vi.mocked(hangup).mockReturnValueOnce(new Promise<void>((resolve) => { ended = resolve; }) as never);
		await fireEvent.click(row('ServerWorker'));
		await fireEvent.click(screen.getByRole('button', { name: 'Close' }));
		let settle!: (sent: boolean) => void;
		void trackSend(() => new Promise<boolean>((resolve) => (settle = resolve)));
		await fireEvent.click(row('Laptop'));
		const asked = () => posted().filter((m) => m.type === 'connect').map((m) => m.worker);
		call.active = false;
		ended();
		await vi.advanceTimersByTimeAsync(1000);
		expect(asked()).toEqual([]);
		settle(true);
		await vi.advanceTimersByTimeAsync(200);
		expect(asked()).toEqual(['w3']);
	});

	it('asks about a call that began while a message was on its way out', async () => {
		inApp(['worker-list']);
		const { said } = show(true);
		await connected(said);
		await appList();
		vi.useFakeTimers();
		const confirm = vi.spyOn(window, 'confirm').mockReturnValue(false);
		let settle!: (sent: boolean) => void;
		void trackSend(() => new Promise<boolean>((resolve) => (settle = resolve)));
		await fireEvent.click(row('ServerWorker'));
		expect(confirm).not.toHaveBeenCalled();
		call.active = true;
		settle(true);
		await vi.advanceTimersByTimeAsync(300);
		expect(confirm).toHaveBeenCalledTimes(1);
		expect(posted().some((m) => m.type === 'connect')).toBe(false);
		expect(said.trouble).toBeNull();
	});

	it('adds a worker from the last row, also when this one is out of reach', async () => {
		inApp(['worker-list']);
		vi.mocked(listInstalls).mockRejectedValue(new TypeError('Failed to fetch'));
		const { said } = show(true);
		await waitFor(() => expect(said.trouble).toBe('out of reach'));
		expect(screen.getAllByRole('button').at(-1)!.textContent).toContain('Add worker');
		await fireEvent.click(screen.getByRole('button', { name: 'Add worker' }));
		expect(posted().at(-1)).toEqual({ type: 'add-worker' });
		expect(said.open).toBe(false);
	});
});

describe('switching without the app\'s list', () => {
	const assign = vi.fn();
	beforeEach(() => {
		assign.mockReset();
		Object.defineProperty(window, 'location', { configurable: true, value: { href: 'https://pc.test/mobile/', origin: 'https://pc.test', assign } });
	});

	it('uses ?connect= in an older app, and its Workers screen to add one', async () => {
		inApp(['worker-switch']);
		const { said } = show(true);
		await connected(said);
		await fireEvent.click(row('ServerWorker'));
		expect(assign).toHaveBeenCalledWith('https://pc.test/mobile/?connect=https%3A%2F%2Fnas.test');
		cleanup();
		await connected(show(true).said);
		await fireEvent.click(screen.getByRole('button', { name: 'Add worker' }));
		expect(posted().at(-1)).toEqual({ type: 'workers' });
		expect(posted().some((m) => ['worker-list', 'connect', 'add-worker'].includes(m.type))).toBe(false);
	});

	it('goes quiet after a short wait when an older app stayed: that app says why itself', async () => {
		inApp(['worker-switch']);
		const { said } = show(true);
		await connected(said);
		vi.useFakeTimers();
		await fireEvent.click(row('ServerWorker'));
		expect(said.trouble).toBe('connecting');
		said.open = false;
		await vi.advanceTimersByTimeAsync(5000);
		expect([said.trouble, said.open]).toEqual([null, false]);
		expect(screen.queryByRole('alert')).toBeNull();
	});

	it('opens the other worker\'s own phone UI in a browser, with nothing to add', async () => {
		const { said } = show(true);
		await connected(said);
		expect(screen.queryByRole('button', { name: 'Add worker' })).toBeNull();
		await fireEvent.click(row('ServerWorker'));
		expect(assign).toHaveBeenCalledWith('https://nas.test/mobile/');
	});
});

describe('the sheet', () => {
	it('says this worker is out of reach, and retries', async () => {
		vi.mocked(listInstalls).mockRejectedValue(new TypeError('Failed to fetch'));
		const { said } = show(true);
		expect((await screen.findByRole('alert')).textContent).toBe('This worker is out of reach.');
		await waitFor(() => expect(screen.getByRole('button', { name: 'Try again' }).hasAttribute('disabled')).toBe(false));
		vi.mocked(listInstalls).mockResolvedValue(reply());
		await fireEvent.click(screen.getByRole('button', { name: 'Try again' }));
		await connected(said);
		expect(screen.queryByRole('alert')).toBeNull();
		expect(row('DesktopWorker').getAttribute('aria-checked')).toBe('true');
	});
});
