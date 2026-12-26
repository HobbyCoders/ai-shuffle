import { afterEach, describe, expect, it, vi } from 'vitest';
const call = vi.hoisted(() => ({ active: false, hangup: vi.fn() }));
vi.mock('$lib/services/voiceCall', async () => {
	const { writable } = await import('svelte/store');
	return {
		voiceCallState: writable({ sessionId: 's1', status: 'live' }),
		isCallActiveFor: () => call.active,
		hangup: call.hangup
	};
});

import { addNativeWorker, announceWorkerBar, connectNativeWorker, hasShellBridge, nativeAppSettingsRoute, openNativeAppSettings, openNativeWorkers, openPhoneSection, parseNativeWorkers, watchNativeConnect, watchNativeWorkers } from './native-shell';

type TestWindow = Window & { shuffleShell?: unknown };

function inApp(bridge?: unknown, capabilities?: string[]) {
	window.__SHUFFLE_MOBILE__ = {
		apiOrigin: 'https://pc.test',
		token: 'shc_test',
		...(capabilities ? { native: { platform: 'android', bridge: 1, capabilities } } : {})
	};
	(window as TestWindow).shuffleShell = bridge;
}

afterEach(() => {
	call.active = false;
	call.hangup.mockReset();
	vi.restoreAllMocks();
	delete window.__SHUFFLE_MOBILE__;
	delete (window as TestWindow).shuffleShell;
});

describe('native shell messages', () => {
	it('posts the bar announcement and the Workers request as JSON strings', () => {
		const postMessage = vi.fn();
		inApp({ postMessage });
		expect(hasShellBridge()).toBe(true);
		expect(announceWorkerBar(true)).toBe(true);
		expect(announceWorkerBar(false)).toBe(true);
		expect(openNativeWorkers()).toBe(true);
		expect(postMessage.mock.calls.map(([raw]) => JSON.parse(raw))).toEqual([
			{ type: 'worker-bar', shown: true },
			{ type: 'worker-bar', shown: false },
			{ type: 'workers' }
		]);
	});

	it('asks for the app’s own Settings when the app offers app-settings', () => {
		const postMessage = vi.fn();
		inApp({ postMessage }, ['app-settings']);
		expect(nativeAppSettingsRoute()).toBe('settings');
		expect(openNativeAppSettings()).toBe(true);
		expect(postMessage.mock.calls.map(([raw]) => JSON.parse(raw))).toEqual([{ type: 'app-settings' }]);
	});

	it('keeps the Workers-to-Settings fallback until a minimum app build is enforced', () => {
		const postMessage = vi.fn();
		inApp({ postMessage }, ['worker-switch']);
		expect(nativeAppSettingsRoute()).toBe('workers');
		expect(openNativeAppSettings()).toBe(true);
		expect(postMessage.mock.calls.map(([raw]) => JSON.parse(raw))).toEqual([{ type: 'workers' }]);
	});

	it('does nothing in a plain browser, even if something named shuffleShell exists', () => {
		const postMessage = vi.fn();
		(window as TestWindow).shuffleShell = { postMessage };
		expect(hasShellBridge()).toBe(false);
		expect(announceWorkerBar(true)).toBe(false);
		expect(openNativeAppSettings()).toBe(false);
		expect(postMessage).not.toHaveBeenCalled();
	});

	it('reports a bridge that throws as not delivered', () => {
		inApp({ postMessage: () => { throw new Error('gone'); } });
		expect(announceWorkerBar(true)).toBe(false);
	});

	it('asks before opening Workers during a voice call, and opens it only after the hangup settles', async () => {
		const postMessage = vi.fn();
		inApp({ postMessage }, ['worker-switch']);
		call.active = true;
		const confirm = vi.spyOn(window, 'confirm').mockReturnValueOnce(false).mockReturnValueOnce(true);

		expect(openNativeWorkers()).toBe(true);
		expect(postMessage).not.toHaveBeenCalled();
		expect(call.hangup).not.toHaveBeenCalled();

		let finish!: () => void;
		call.hangup.mockReturnValueOnce(new Promise<void>((resolve) => { finish = resolve; }));
		expect(openNativeAppSettings()).toBe(true);
		expect(confirm).toHaveBeenCalledTimes(2);
		expect(call.hangup).toHaveBeenCalledWith('user');
		await Promise.resolve();
		expect(postMessage).not.toHaveBeenCalled();
		// Hangup marks the call ended before its request finishes; a second tap
		// must join the pending opening, not post at once or post twice.
		call.active = false;
		expect(openNativeWorkers()).toBe(true);
		expect(postMessage).not.toHaveBeenCalled();
		finish();
		await vi.waitFor(() => expect(postMessage.mock.calls.map(([raw]) => JSON.parse(raw))).toEqual([{ type: 'workers' }]));
	});
});

describe('the app\'s list of workers', () => {
	const posted = (postMessage: ReturnType<typeof vi.fn>) => postMessage.mock.calls.map(([raw]) => JSON.parse(raw as string));
	const tell = (type: string, detail: unknown) => window.dispatchEvent(new CustomEvent(type, { detail }));
	const pc = { id: 'w1', name: 'Desk', online: true, current: true, authorized: true, origin: null };

	it('asks for it, then passes on every list until stopped', () => {
		const postMessage = vi.fn();
		inApp({ postMessage }, ['worker-list']);
		const heard = vi.fn();
		const stop = watchNativeWorkers(heard);
		expect(posted(postMessage)).toEqual([{ type: 'worker-list' }]);
		tell('shuffleworkers', { workers: [pc] });
		tell('shuffleworkers', 'nonsense');
		tell('shuffleworkers', { workers: 'nonsense' });
		expect(heard.mock.calls).toEqual([[[pc]]]);
		stop();
		tell('shuffleworkers', { workers: [] });
		expect(heard).toHaveBeenCalledTimes(1);
	});

	it('keeps only what it can check, each worker once', () => {
		const list = (...workers: unknown[]) => parseNativeWorkers({ workers });
		expect(list(null, 'x', 7, {}, { id: 3 }, { id: '' }, { id: 'x'.repeat(200) })).toEqual([]);
		expect(list({ id: 'a', name: 'Two\nlines \u202e', online: 'yes', current: 1, origin: 'javascript:alert(1)' }))
			.toEqual([{ id: 'a', name: 'Two lines', online: null, current: false, authorized: true, origin: null }]);
		expect(list({ id: 'a', name: 42 })![0].name).toBe('Worker');
		// Listed twice: by id, or by address, where the one that can connect stays.
		expect(list(pc, { ...pc, current: false })).toHaveLength(1);
		expect(list(
			{ id: 'account', name: 'Attic', authorized: false, origin: 'https://nas.test/' },
			{ id: 'local', name: 'Attic', authorized: true, origin: 'https://nas.test' }
		)!.map((w) => w.id)).toEqual(['local']);
		expect(list(pc, { ...pc, id: 'w2' })!.map((w) => w.current)).toEqual([true, false]);
		// An id with two addresses keeps neither, so a tap and a fact are never about two workers.
		expect(list(
			{ id: 'a', authorized: false, origin: 'https://x.test' }, { id: 'b', origin: 'https://y.test' }, { id: 'b', origin: 'https://x.test' }
		)!.map((w) => [w.id, w.origin])).toEqual([['a', 'https://x.test'], ['b', null]]);
		expect(list({ id: 'a', current: true }, { id: 'a', origin: 'https://x.test' })).toMatchObject([{ id: 'a', current: true, origin: 'https://x.test' }]);
		expect(list(pc, { ...pc, id: 'w2', origin: 'https://x.test' }, { id: 'w3', origin: 'https://x.test', current: true })!.map((w) => [w.id, w.current])).toEqual([['w1', true], ['w2', false]]);
		expect(parseNativeWorkers({ workers: Array.from({ length: 500 }, (_, i) => ({ id: `w${i}` })) })).toHaveLength(50);
	});

	it('connects by id and hears how it went', () => {
		const postMessage = vi.fn();
		inApp({ postMessage }, ['worker-list']);
		const heard = vi.fn();
		const stop = watchNativeConnect(heard);
		expect(connectNativeWorker('w2')).toBe(true);
		expect(addNativeWorker()).toBe(true);
		expect(openPhoneSection('tools')).toBe(true);
		expect(posted(postMessage)).toEqual([{ type: 'connect', worker: 'w2' }, { type: 'add-worker' }, { type: 'app-settings', section: 'tools' }]);
		tell('shuffleconnect', { worker: 'w2', state: 'connecting' });
		tell('shuffleconnect', { worker: 'w2', state: 'refused', message: 'No\nanswer' });
		for (const bad of [null, {}, { worker: 2, state: 'refused' }, { worker: 'w2', state: 'exploded' }]) tell('shuffleconnect', bad);
		expect(heard.mock.calls.map(([state]) => state)).toEqual([
			{ worker: 'w2', state: 'connecting', message: '' },
			{ worker: 'w2', state: 'refused', message: 'No answer' }
		]);
		stop();
	});

	it('sends nothing new to an app without the capability', () => {
		const postMessage = vi.fn();
		inApp({ postMessage }, ['worker-switch', 'app-settings']);
		watchNativeWorkers(vi.fn())();
		watchNativeConnect(vi.fn())();
		expect(connectNativeWorker('w2')).toBe(false);
		expect(openPhoneSection('account')).toBe(false);
		expect(postMessage).not.toHaveBeenCalled();
		expect(addNativeWorker()).toBe(true);
		expect(posted(postMessage)).toEqual([{ type: 'workers' }]);
	});

	it('says ui-ready once, after the paint, and never to an older app', async () => {
		const frame = () => new Promise((resolve) => requestAnimationFrame(resolve));
		vi.resetModules();
		const fresh = await import('./native-shell');
		const postMessage = vi.fn();
		inApp({ postMessage }, ['worker-switch']);
		fresh.announceUiReady();
		for (let i = 0; i < 3; i++) await frame();
		expect(postMessage).not.toHaveBeenCalled();
		inApp({ postMessage }, ['worker-list']);
		fresh.announceUiReady();
		fresh.announceUiReady();
		expect(postMessage).not.toHaveBeenCalled();
		for (let i = 0; i < 3; i++) await frame();
		fresh.announceUiReady();
		for (let i = 0; i < 3; i++) await frame();
		expect(posted(postMessage)).toEqual([{ type: 'ui-ready' }]);
	});
});
