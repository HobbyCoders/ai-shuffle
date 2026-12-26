import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/svelte';
import { tick } from 'svelte';
import type { Install } from '$lib/api/installs';

vi.mock('$lib/api/installs', () => ({ listInstalls: vi.fn() }));
vi.mock('$lib/settings/navigation.svelte', () => ({ openSettings: vi.fn() }));
vi.mock('$lib/stores/app-data.svelte', async () => {
	const { writable } = await import('svelte/store');
	return { sessions: writable([]) };
});
vi.mock('$lib/stores/active-session', async () => {
	const { writable } = await import('svelte/store');
	return { streamingSessions: writable(new Map()) };
});
vi.mock('$lib/stores/notifications', () => ({ notify: vi.fn() }));

import { get } from 'svelte/store';
import { listInstalls } from '$lib/api/installs';
import { refreshWorkerPresence, workerInstalls } from '$lib/stores/worker-presence';
import { openSettings } from '$lib/settings/navigation.svelte';
import ConnectedWorkerBar from './ConnectedWorkerBar.svelte';

type TestWindow = Window & { shuffleShell?: unknown };
const realLocation = window.location;
const postMessage = vi.fn();
const posted = () => postMessage.mock.calls.map(([raw]) => JSON.parse(raw));
const installs: Install[] = [
	{ id: 'pc', device_name: 'DesktopWorker', base_url: 'https://pc.test', platform: null, version: null, capabilities: {}, last_seen: null, online: true, is_self: true },
	{ id: 'nas', device_name: 'ServerWorker', base_url: 'https://nas.test', platform: null, version: null, capabilities: {}, last_seen: null, online: true, is_self: false }
];
const reply = () => ({ installs: installs.map((worker) => ({ ...worker })), self_instance_id: 'pc' });
const chip = () => screen.findByRole('button', { name: 'Connected to DesktopWorker. Switch worker' });

function inApp(capabilities: string[], bridge = true) {
	window.__SHUFFLE_MOBILE__ = { apiOrigin: 'https://pc.test', token: 'shc_test', native: { platform: 'android', bridge: 1, capabilities } };
	if (bridge) (window as TestWindow).shuffleShell = { postMessage };
}

beforeEach(() => {
	postMessage.mockReset();
	vi.mocked(openSettings).mockReset();
	vi.mocked(listInstalls).mockReset().mockResolvedValue(reply());
});

afterEach(() => {
	cleanup();
	localStorage.clear();
	vi.useRealTimers();
	vi.restoreAllMocks();
	Object.defineProperty(window, 'location', { configurable: true, value: realLocation });
	delete window.__SHUFFLE_MOBILE__;
	delete (window as TestWindow).shuffleShell;
});

describe('ConnectedWorkerBar in the Android app', () => {
	it('tells the app it shows its own bar, and takes that back when it goes', async () => {
		inApp(['worker-switch']);
		const { unmount } = render(ConnectedWorkerBar);
		await chip();
		expect(posted()).toEqual([{ type: 'worker-bar', shown: true }]);
		unmount();
		expect(posted()).toEqual([{ type: 'worker-bar', shown: true }, { type: 'worker-bar', shown: false }]);
	});

	it('keeps native pairing available when the worker cannot be reached', async () => {
		inApp(['worker-switch']);
		vi.mocked(listInstalls).mockRejectedValue(new TypeError('Failed to fetch'));
		render(ConnectedWorkerBar);
		await fireEvent.click(await screen.findByRole('button', { name: 'Connection to this worker lost. Switch worker' }));
		await fireEvent.click(screen.getByRole('button', { name: 'More' }));
		await fireEvent.click(screen.getByRole('button', { name: 'Open app Workers' }));
		expect(posted().at(-1)).toEqual({ type: 'workers' });
		expect(openSettings).not.toHaveBeenCalled();
	});

	it('reaches the app’s own Settings (account, sign out) while connected', async () => {
		inApp(['worker-switch', 'app-settings']);
		render(ConnectedWorkerBar);
		await fireEvent.click(await chip());
		await fireEvent.click(screen.getByRole('button', { name: 'More' }));
		const appSettings = screen.getByRole('button', { name: 'App settings' });
		expect(appSettings.textContent).toContain('Account, sign out');
		await fireEvent.click(appSettings);
		expect(posted().at(-1)).toEqual({ type: 'app-settings' });
		expect(posted()).not.toContainEqual({ type: 'workers' });
		expect(openSettings).not.toHaveBeenCalled();
		await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
	});

	it('keeps older apps connected to a healthy worker able to reach native Settings', async () => {
		inApp(['worker-switch']);
		render(ConnectedWorkerBar);
		await fireEvent.click(await chip());
		await fireEvent.click(screen.getByRole('button', { name: 'More' }));
		expect(screen.getByText('Via app Workers')).toBeTruthy();
		await fireEvent.click(screen.getByRole('button', { name: 'App settings' }));
		expect(posted().at(-1)).toEqual({ type: 'workers' });
	});
});

describe('ConnectedWorkerBar without the Android bridge', () => {
	it('still offers Settings > Devices to add and manage workers', async () => {
		inApp(['worker-switch'], false);
		render(ConnectedWorkerBar);
		await fireEvent.click(await chip());
		await fireEvent.click(screen.getByRole('button', { name: 'More' }));
		await fireEvent.click(screen.getByRole('button', { name: 'Manage workers' }));
		expect(openSettings).toHaveBeenCalledWith({ category: 'devices' });
		expect(postMessage).not.toHaveBeenCalled();
	});
});

describe('ConnectedWorkerBar status', () => {
	it('uses the fresh current-worker request instead of an old offline registry heartbeat', async () => {
		const workers = reply();
		workers.installs[0].online = false;
		vi.mocked(listInstalls).mockResolvedValue(workers);
		render(ConnectedWorkerBar);
		expect((await chip()).textContent).toBe('Connected to DesktopWorker');
	});

	it('is worth a line of its own only when offline or not the usual worker', async () => {
		const said = { notable: null as string | null };
		const props = { get notable() { return said.notable; }, set notable(v) { said.notable = v; } };
		render(ConnectedWorkerBar, { props });
		await chip();
		expect(said.notable).toBeNull();
		await fireEvent(window, new Event('offline'));
		expect(said.notable).toBe('DesktopWorker out of reach');
		cleanup();
		localStorage.setItem('ai-shuffle:usual-worker', 'another');
		render(ConnectedWorkerBar, { props });
		await chip();
		await waitFor(() => expect(said.notable).toBe('On DesktopWorker'));
	});

	it('marks a browser offline immediately and refreshes when it comes back online', async () => {
		render(ConnectedWorkerBar);
		await chip();
		await fireEvent(window, new Event('offline'));
		expect(screen.getByRole('button', { name: 'Connection to DesktopWorker lost. Switch worker' })).toBeTruthy();
		await fireEvent(window, new Event('online'));
		await chip();
		expect(listInstalls).toHaveBeenCalledTimes(2);
	});

	it('asks for the worker list once together with the composer', async () => {
		render(ConnectedWorkerBar);
		void refreshWorkerPresence();
		await chip();
		expect(listInstalls).toHaveBeenCalledTimes(1);
		expect(get(workerInstalls)).toHaveLength(reply().installs.length);
	});

	it('cancels a pending status request when the chip unmounts', async () => {
		const signals: AbortSignal[] = [];
		vi.mocked(listInstalls).mockImplementationOnce((options) => new Promise((_, reject) => {
			const signal = options!.signal!;
			signals.push(signal);
			signal.addEventListener('abort', () => reject(new DOMException('Aborted', 'AbortError')), { once: true });
		}));
		const { unmount } = render(ConnectedWorkerBar);
		await tick();
		expect(signals[0].aborted).toBe(false);
		unmount();
		expect(signals[0].aborted).toBe(true);
	});
});

describe('ConnectedWorkerBar sheet', () => {
	it('shows an error and a working retry rather than a green connection dot', async () => {
		vi.mocked(listInstalls).mockRejectedValue(new TypeError('Failed to fetch'));
		render(ConnectedWorkerBar);
		await fireEvent.click(await screen.findByRole('button', { name: 'Connection to this worker lost. Switch worker' }));
		expect(screen.getByRole('alert').textContent).toContain('Could not refresh worker status.');
		await waitFor(() => expect(screen.getByRole('button', { name: 'Try again' }).hasAttribute('disabled')).toBe(false));
		vi.mocked(listInstalls).mockResolvedValue(reply());
		await fireEvent.click(screen.getByRole('button', { name: 'Try again' }));
		await chip();
		expect(screen.queryByRole('alert')).toBeNull();
		expect(screen.getByRole('radio', { name: /DesktopWorker Online/ })).toBeTruthy();
	});
});
