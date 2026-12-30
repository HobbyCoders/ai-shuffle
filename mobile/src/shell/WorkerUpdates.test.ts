import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/svelte';

const api = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn() }));
vi.mock('$lib/api/client', () => ({ api, getErrorMessage: (error: Error) => error.message }));
const preview = vi.hoisted(() => ({ current: { status: { preview_access: false } } }));
vi.mock('$lib/stores/auth.svelte', () => ({ auth: preview }));
const bell = vi.hoisted(() => ({ info: vi.fn(), success: vi.fn(), warning: vi.fn(), error: vi.fn() }));
vi.mock('$lib/stores/notifications', () => ({ notify: bell }));
vi.mock('$lib/api/installs', () => ({ listInstalls: vi.fn() }));
vi.mock('$lib/stores/app-data.svelte', async () => {
	const { writable } = await import('svelte/store');
	return { sessions: writable([]) };
});
vi.mock('$lib/stores/active-session', async () => {
	const { writable } = await import('svelte/store');
	return { streamingSessions: writable(new Map()), activeSession: writable({ sessionId: null, project: null, projectV2Id: null }) };
});
vi.mock('$lib/services/voiceCall', async () => {
	const { writable } = await import('svelte/store');
	return { voiceCallState: writable({ sessionId: null }), isCallActiveFor: () => false, hangup: vi.fn() };
});

import { listInstalls, type Install } from '$lib/api/installs';
import { resetWorkerPresence } from '$lib/stores/worker-presence';
import type { Snapshot, Worker } from '$lib/components/layout/sidebar/update-control.svelte';
import type { ProviderUpdate } from '$lib/components/settings/pages/update-providers';
import { platform } from '$lib/stores/platform.svelte';
import { TAP_SHIELD_MS } from '$lib/components/ui/tap-shield';
import Harness from './test-fixtures/WorkerUpdatesHarness.svelte';

const install = (id: string, extra: Partial<Install> = {}): Install => ({
	id, device_id: id, device_name: id === 'pc' ? 'DesktopWorker' : 'ServerWorker', base_url: `https://${id}.test`, platform: null,
	version: null, capabilities: {}, last_seen: null, online: true, is_self: id === 'pc', ...extra
});
const OLD = 'a'.repeat(40);
const NEW = 'b'.repeat(40);
const pc = (extra: Partial<Worker> = {}): Worker => ({ device_id: 'pc', device_name: 'Current worker', is_self: true, online: true, supported: true, allow_updates: true, phase: 'idle', version: null, running_version: OLD, checked_at: 100, ...extra });
const nas = (extra: Partial<Worker> = {}): Worker => pc({ device_id: 'nas', device_name: 'ServerWorker', is_self: false, ...extra });
/** Its own word that the check ran. */
const ran = { checked_at: 200 };
const offer = { phase: 'available', version: NEW };
const staged = { phase: 'ready', version: NEW, staged_version: NEW, install_state: 'ready' };
const running = { session_id: 's1', title: 'Fix login', kind: 'turn', live: true };
const busy = { ...staged, install_state: 'blocked', wait_reason: 'running_work', blocked_by: [running] };
const snap = (workers: Worker[], extra: Partial<Snapshot> = {}): Snapshot => ({ allow_updates: true, update_all_workers: true, workers, ...extra });
const accepted = (...workers: Worker[]) => ({ results: workers.map((w) => ({ device_id: w.device_id, device_name: w.device_name, accepted: true, reason: 'Request queued' })) });
const verifying = { id: 'op', phase: 'waiting', workers: [
	{ device_id: 'pc', device_name: 'Current worker', status: 'verified', message: 'Updated and verified' },
	{ device_id: 'nas', device_name: 'ServerWorker', status: 'waiting', message: 'Waiting for startup…' }
] };
const both = [install('pc'), install('nas')];

const URL = '/settings/application-updates';
/** The workers a request is bound to: those whose app it updates, and those whose providers. */
const to = (app: string[], providers: string[] = []) => ({ targets: { app, providers } });
const sent = () => api.post.mock.calls.map(([url, body]) => (url === URL ? body : url));
const sheet = () => screen.getByRole('dialog');
const next = (name: RegExp | string) => within(sheet()).findByRole('button', { name });
const row = (name: string) => within(sheet()).getByRole('radio', { name: new RegExp(name) });

/** Mounted with this snapshot, and the sheet opened from the worker's name. */
async function openSheet(state: Snapshot, { isAdmin = true, installs = both } = {}) {
	api.get.mockResolvedValue(state);
	vi.mocked(listInstalls).mockResolvedValue({ installs, self_instance_id: 'pc' });
	render(Harness, { props: { isAdmin } });
	await fireEvent.click(await screen.findByRole('button', { name: 'DesktopWorker, switch' }));
	// A finger comes later than the guard against the double tap that opened it.
	await vi.advanceTimersByTimeAsync(TAP_SHIELD_MS);
}
/** The next reading of the workers, as the poll would bring it. */
async function becomes(state: Snapshot) {
	api.get.mockResolvedValue(state);
	window.dispatchEvent(new Event('application-update-policy'));
	await vi.advanceTimersByTimeAsync(0);
}

/** Taps the check; the workers then stand like this, once every one has had the time to answer. */
async function check(after: Snapshot) {
	const button = await next(/^Check for updates/);
	api.get.mockResolvedValue(after);
	await fireEvent.click(button);
	await vi.advanceTimersByTimeAsync(50_000);
}
/** What the bell was told last, with its buttons. */
const notice = () => bell.warning.mock.lastCall! as [string, { title: string; action?: { label: string; onClick: () => void }; secondaryAction?: unknown }];

/** The Android app, whose own list holds these workers; "Add worker" then follows the update's row. */
function inApp() {
	window.__SHUFFLE_MOBILE__ = { apiOrigin: 'https://pc.test', token: 'shc_test', native: { platform: 'android', bridge: 1, capabilities: ['worker-list'] } };
	(window as Window & { shuffleShell?: unknown }).shuffleShell = { postMessage: vi.fn() };
}
async function appKnows(...names: ['DesktopWorker', ...string[]]) {
	await appLists(...names.map((name) => ({ name })));
}
async function appLists(...entries: { name: string; online?: boolean }[]) {
	const origins: Record<string, string> = { ServerWorker: 'https://nas.test' };
	window.dispatchEvent(new CustomEvent('shuffleworkers', { detail: { workers: entries.map(({ name, online = true }, i) => ({ id: `w${i}`, name, online, current: i === 0, authorized: true, origin: origins[name] ?? null })) } }));
	await vi.advanceTimersByTimeAsync(0);
}
/** A finger's tap at one place on the screen, on what is there now. */
async function touch(target: Element, at = { clientX: 180, clientY: 740 }) {
	const down = new MouseEvent('pointerdown', { bubbles: true, cancelable: true, ...at });
	Object.defineProperty(down, 'pointerType', { value: 'touch' });
	target.dispatchEvent(down);
	for (const type of ['mousedown', 'click']) target.dispatchEvent(new MouseEvent(type, { bubbles: true, cancelable: true, detail: 1, ...at }));
	await vi.advanceTimersByTimeAsync(0);
}

beforeEach(() => {
	vi.useFakeTimers({ shouldAdvanceTime: true });
	localStorage.clear();
	preview.current.status.preview_access = false;
	vi.resetAllMocks();
	api.post.mockResolvedValue(accepted(pc(), nas()));
});
afterEach(() => {
	cleanup();
	resetWorkerPresence();
	// The tap guard comes down before the clock it runs on goes.
	vi.advanceTimersByTime(TAP_SHIELD_MS);
	vi.useRealTimers();
	platform.set('desktop');
	delete window.__SHUFFLE_MOBILE__;
	delete (window as Window & { shuffleShell?: unknown }).shuffleShell;
});

describe('checking from the phone', () => {
	it('starts a check from an up-to-date phone, once per tap, and answers in the sheet', async () => {
		await openSheet(snap([pc(), nas()]));
		const button = await next(/^Check for updates/);
		expect(button.textContent).toContain('DesktopWorker and ServerWorker');
		// Nothing to say about workers with nothing to update, and no signal on home.
		expect(row('ServerWorker').textContent).not.toMatch(/update|up to date/i);
		expect(within(screen.getByTestId('home')).queryByRole('button', { name: /update/i })).toBeNull();
		await fireEvent.click(button);
		await fireEvent.click(await next(/^Checking…/));
		expect(sent()).toEqual([{ action: 'check' }]);
		api.get.mockResolvedValue(snap([pc(ran), nas(ran)]));
		await vi.advanceTimersByTimeAsync(13_000);
		expect((await next(/^Check for updates/)).textContent).toContain('Every worker is up to date');
		expect(sent()).toHaveLength(1);
		// The sheet said it: the bell does not repeat it.
		expect(bell.info).not.toHaveBeenCalled();
	});

	it('leaves the answer in the bell when the sheet was closed meanwhile, and shows it there too', async () => {
		await openSheet(snap([pc(), nas()]));
		await fireEvent.click(await next(/^Check for updates/));
		await fireEvent.click(within(sheet()).getByRole('button', { name: 'Close' }));
		api.get.mockResolvedValue(snap([pc(ran), nas(ran)]));
		await vi.advanceTimersByTimeAsync(13_000);
		expect(bell.info).toHaveBeenLastCalledWith('This worker and ServerWorker are up to date.', expect.objectContaining({ title: 'No updates found', action: undefined }));
		await fireEvent.click(screen.getByRole('button', { name: 'DesktopWorker, switch' }));
		expect((await next(/^Check for updates/)).textContent).toContain('Every worker is up to date');
	});

	it('names the workers that gave no answer', async () => {
		const away = [nas({ online: false, supported: false, phase: 'unsupported' }), nas({ device_id: 'lap', device_name: 'Laptop', phase: 'unknown', supported: false })];
		await openSheet(snap([pc(), ...away]));
		expect((await next(/^Check for updates/)).textContent).toContain('DesktopWorker. Laptop may be included');
		await check(snap([pc(ran), ...away]));
		expect((await next(/^Check for updates/)).textContent).toContain('No answer from ServerWorker and Laptop. DesktopWorker is up to date');
	});

	it('does not take an accepted check that never ran for an answer', async () => {
		await openSheet(snap([pc(), nas()]));
		await fireEvent.click(await next(/^Check for updates/));
		api.get.mockResolvedValue(snap([pc(ran), nas()]));
		await vi.advanceTimersByTimeAsync(13_000);
		// A cached reading of a peer can be this old: not decided yet.
		expect(await next(/^Checking…/)).toBeTruthy();
		await vi.advanceTimersByTimeAsync(35_000);
		const answer = (await next(/^Check for updates/)).textContent;
		expect(answer).toContain('No answer from ServerWorker');
		expect(answer).not.toMatch(/every/i);
	});

	it('gives a worker that was seen checking time to answer when one reading of it fails', async () => {
		const silent = nas({ phase: 'unknown', supported: false, checked_at: undefined });
		await openSheet(snap([pc(), nas()]));
		await fireEvent.click(await next(/^Check for updates/));
		await becomes(snap([pc(ran), nas({ phase: 'checking' })]));
		await becomes(snap([pc(ran), silent]));
		await vi.advanceTimersByTimeAsync(10_000);
		expect(await next(/^Checking…/)).toBeTruthy();
		await becomes(snap([pc(ran), nas(ran)]));
		await vi.advanceTimersByTimeAsync(5_000);
		expect((await next(/^Check for updates/)).textContent).toContain('Every worker is up to date');
	});

	it.each([
		['could not be read', { phase: 'unknown', supported: false, checked_at: null }],
		['was offline', { phase: 'unsupported', supported: false, online: false, checked_at: null }]
	])('does not take an old time for an answer from a worker that %s before', async (_, before) => {
		await openSheet(snap([pc(), nas(before)]));
		await check(snap([pc(ran), nas()]));
		expect((await next(/^Check for updates/)).textContent).toContain('No answer from ServerWorker. DesktopWorker is up to date');
	});

	it.each([
		['was dropped from the queue', 100, 'No answer from ServerWorker'],
		['ran', 200, 'Every worker is up to date']
	])('tells by its time whether a check that was queued %s, when the worker could not be read before', async (_, checked_at, answer) => {
		await openSheet(snap([pc(), nas({ phase: 'unknown', supported: false, checked_at: null })]));
		await fireEvent.click(await next(/^Check for updates/));
		await becomes(snap([pc(ran), nas({ request_pending: true })]));
		await becomes(snap([pc(ran), nas({ checked_at })]));
		await vi.advanceTimersByTimeAsync(50_000);
		expect((await next(/^Check for updates/)).textContent).toContain(answer);
	});

	it('takes a worker that reports no time of its check at its word when it was seen checking', async () => {
		const old = nas({ checked_at: undefined });
		await openSheet(snap([pc(), old]));
		await fireEvent.click(await next(/^Check for updates/));
		await becomes(snap([pc(ran), { ...old, phase: 'checking' }]));
		await becomes(snap([pc(ran), old]));
		await vi.advanceTimersByTimeAsync(13_000);
		expect((await next(/^Check for updates/)).textContent).toContain('Every worker is up to date');
	});

	it('shows why a check failed', async () => {
		await openSheet(snap([pc(), nas()]));
		api.post.mockRejectedValueOnce(new Error('Worker unavailable'));
		await fireEvent.click(await next(/^Check for updates/));
		expect((await next(/Worker unavailable/)).textContent).toContain('Check for updates');
	});

	it('is there for one worker in a browser too, whose name had no other use', async () => {
		await openSheet(snap([pc()]), { installs: [install('pc')] });
		expect((await next(/^Check for updates/)).textContent).toContain('DesktopWorker');
	});
});

describe('a check that failed', () => {
	// A container that cannot read its feed reports the version it runs, and the server leaves it out as current.
	const failed = { phase: 'error', version: OLD.slice(0, 12), error: 'Feed not reachable', role: 'excluded' as const, label: 'Already up to date' };

	/** A desktop that could not read the update setting is idle again, with the reason. */
	const idle = { phase: 'idle', error: 'Feed not reachable' };

	it.each([['a container', failed], ['a desktop, idle again', idle]])('is never an up-to-date worker: %s is named, with the reason', async (_, state) => {
		await openSheet(snap([pc(), nas()]));
		await check(snap([pc(ran), nas(state)]));
		const answer = (await next(/^Check for updates/)).textContent;
		expect(answer).toContain('Check failed on ServerWorker. DesktopWorker is up to date');
		expect(row('ServerWorker').textContent).toContain('Feed not reachable');
	});

	it('says the reason itself for a worker the phone does not list, or cannot reach', async () => {
		inApp();
		await openSheet(snap([pc(), nas()]));
		await appLists({ name: 'DesktopWorker' }, { name: 'ServerWorker', online: false });
		await check(snap([pc(ran), nas(idle)]));
		const said = 'Check failed on ServerWorker (Feed not reachable)';
		expect((await next(/^Check for updates/)).textContent).toContain(said);
		await appKnows('DesktopWorker');
		expect((await next(/^Check for updates/)).textContent).toContain(said);
	});

	it('says why a worker refused the check', async () => {
		await openSheet(snap([pc(), nas({ allow_updates: false })]));
		api.post.mockResolvedValueOnce({ results: [accepted(pc()).results[0], { device_id: 'nas', device_name: 'ServerWorker', accepted: false, reason: 'Updates disabled' }] });
		await check(snap([pc(ran), nas({ allow_updates: false })]));
		expect((await next(/^Check for updates/)).textContent).toContain('Check failed on ServerWorker (Updates disabled)');
	});

	it.each([['a container', failed], ['a desktop, idle again', idle]])('is what the bell says when the sheet was closed meanwhile: %s', async (_, state) => {
		await openSheet(snap([pc(), nas(state)]));
		await fireEvent.click(await next(/^Check for updates/));
		await fireEvent.click(within(sheet()).getByRole('button', { name: 'Close' }));
		api.get.mockResolvedValue(snap([pc(ran), nas(state)]));
		await vi.advanceTimersByTimeAsync(13_000);
		expect(notice()).toEqual(['Check failed on ServerWorker (Feed not reachable). This worker is up to date.', expect.objectContaining({ title: 'Update check needs attention' })]);
	});

	it('is told with its reason when its own row says something else', async () => {
		await openSheet(snap([pc(), nas()]));
		await check(snap([pc({ ...offer, ...ran }), nas({ ...idle, role: 'available', label: 'Not checked yet; will check and download' })]));
		expect(row('ServerWorker').textContent).toContain('Not checked yet');
		expect((await next(/^Download update/)).textContent).toContain('Check failed on ServerWorker (Feed not reachable)');
	});

	it('still shows beside an update for another worker', async () => {
		inApp();
		await openSheet(snap([pc(), nas()]));
		await appKnows('DesktopWorker');
		await check(snap([pc({ ...offer, ...ran }), nas(idle)]));
		expect((await next(/^Download update/)).textContent).toContain('Check failed on ServerWorker (Feed not reachable)');
	});
});

describe('the steps of an update', () => {
	it('downloads, then restarts: one tap, one request each', async () => {
		await openSheet(snap([pc(offer), nas(offer)]));
		expect(row('DesktopWorker').textContent).toContain('Update available');
		const download = await next(/^Download update/);
		api.get.mockResolvedValue(snap([pc({ phase: 'downloading', version: NEW, percent: 45 }), nas(staged)]));
		await fireEvent.click(download);
		await fireEvent.click(download);
		await waitFor(() => expect(row('DesktopWorker').textContent).toContain('45%'));
		await fireEvent.click(await next(/^Downloading update…/));
		expect(row('ServerWorker').textContent).toContain('Downloaded and ready to restart');
		expect(sent()).toEqual([{ action: 'download', ...to(['pc', 'nas']) }]);
		await becomes(snap([pc(staged), nas(staged)]));
		const restart = await next(/^Update and restart/);
		api.post.mockImplementationOnce(async () => {
			api.get.mockResolvedValue(snap([pc(staged), nas(staged)], { operation: verifying }));
			return accepted(pc(), nas());
		});
		await fireEvent.click(restart);
		await fireEvent.click(await next(/^Restarting…/));
		expect(sent()).toEqual([{ action: 'download', ...to(['pc', 'nas']) }, { action: 'install', ...to(['pc', 'nas']) }]);
	});

	it('shows who restarts while the update is verified', async () => {
		await openSheet(snap([pc(), nas(staged)], { operation: verifying }));
		await waitFor(() => expect(row('ServerWorker').textContent).toContain('Restarting…'));
		expect(row('DesktopWorker').textContent).not.toContain('Restarting…');
		await fireEvent.click(await next(/^Restarting…/));
		expect(api.post).not.toHaveBeenCalled();
	});

	it('still offers a download while another worker waits for its work', async () => {
		await openSheet(snap([pc(busy), nas(offer)]));
		await fireEvent.click(await next(/^Download update/));
		expect(sent()).toEqual([{ action: 'download', ...to(['nas']) }]);
	});

	it('says which worker refused, and that restart waits for it', async () => {
		await openSheet(snap([pc(staged), nas({ role: 'unknown', label: 'Refused: No application update available' })]));
		await waitFor(() => expect(row('ServerWorker').textContent).toContain('Refused: No application update available'));
		expect((await next(/^Check for updates/)).textContent).toContain('Restart waits for ServerWorker');
	});

	it('keeps the state that matters more, and a tap on a worker still switches', async () => {
		await openSheet(snap([pc(offer), nas({ ...offer, online: false })]), { installs: [install('pc'), install('nas', { online: false })] });
		expect(row('ServerWorker').textContent).toMatch(/Offline\s*$/);
		await fireEvent.click(row('ServerWorker'));
		expect((await within(sheet()).findByRole('alert')).textContent).toBe('ServerWorker is offline');
		expect(api.post).not.toHaveBeenCalled();
	});

	it('sends a desktop that cannot update itself to the installer, and can still check', async () => {
		await openSheet(snap([pc(), nas({ phase: 'error', error: 'Install the latest AI Shuffle installer to recover.', remedy: 'installer', data_kept: true })]));
		await waitFor(() => expect(row('ServerWorker').textContent).toContain('Needs the latest installer'));
		await fireEvent.click(await next(/^Update needs the latest installer/));
		expect(within(sheet()).getByRole('link', { name: 'Download the latest installer' }).getAttribute('href')).toBe('https://hobbycoders.com/ai-shuffle/downloads');
		expect(sheet().textContent).toContain('Your data is kept');
		expect(api.post).not.toHaveBeenCalled();
		await fireEvent.click(await next(/^Check for updates/));
		expect(sent()).toEqual([{ action: 'check' }]);
	});
});

describe('the installer comes first', () => {
	const needs = { remedy: 'installer' as const, error: 'No verified database restore point exists. Install the latest AI Shuffle installer.' };
	it.each([
		['a staged update', { ...staged, ...needs }],
		['a failed one that is still offered', { phase: 'error', version: NEW, ...needs }],
		['a desktop without an updater', { phase: 'unsupported', supported: false, ...needs }]
	])('over %s, and can still check', async (_, state) => {
		await openSheet(snap([pc(), nas(state)]));
		await fireEvent.click(await next(/^Update needs the latest installer/));
		expect(within(sheet()).getByRole('link', { name: 'Download the latest installer' })).toBeTruthy();
		expect(within(sheet()).getByRole('heading', { name: 'ServerWorker' })).toBeTruthy();
		expect(within(sheet()).queryByRole('button', { name: /^(Download update|Update and restart)/ })).toBeNull();
		expect(api.post).not.toHaveBeenCalled();
		await fireEvent.click(await next(/^Check for updates/));
		expect(sent()).toEqual([{ action: 'check' }]);
	});

	it('does not hold back the workers that update without it', async () => {
		await openSheet(snap([pc(offer), nas({ phase: 'unsupported', supported: false, ...needs })]));
		await fireEvent.click(await next(/^Update needs the latest installer/));
		const download = await next(/^Download update/);
		expect(download.textContent).toMatch(/DesktopWorker\s*$/);
		await fireEvent.click(download);
		expect(sent()).toEqual([{ action: 'download', ...to(['pc']) }]);
	});

	it('shows how a check ended beside it, also when it failed on a worker the phone does not list', async () => {
		const desktop = pc({ phase: 'unsupported', supported: false, ...needs });
		inApp();
		await openSheet(snap([desktop, nas()]));
		await appKnows('DesktopWorker');
		await fireEvent.click(await next(/^Update needs the latest installer/));
		await check(snap([desktop, nas({ phase: 'idle', error: 'Feed not reachable' })]));
		const step = (await next(/^Update needs the latest installer/)).textContent;
		expect(step).toContain('and ServerWorker (Feed not reachable)');
	});

	it('is not asked for a worker outside "update all workers"', async () => {
		await openSheet(snap([pc(), nas({ phase: 'unsupported', supported: false, ...needs })], { update_all_workers: false }));
		expect(await next(/^Check for updates/)).toBeTruthy();
	});
});

describe('running work', () => {
	const refusal = (...workers: Worker[]) => ({ results: workers.map((w) => ({ device_id: w.device_id, device_name: w.device_name, accepted: false, reason: 'Busy with running work', busy: [{ session_id: `s-${w.device_id}`, title: `Chat on ${w.device_id}`, tasks: [] }] })) });

	it('never stops for the second tap of a double tap', async () => {
		inApp();
		platform.set('mobile');
		await openSheet(snap([pc(busy)]), { installs: [install('pc')] });
		await appKnows('DesktopWorker');
		expect(await next('Add worker')).toBeTruthy();
		await touch(await next(/^Update and restart/));
		// The same place on the screen, where the choices now are.
		await touch(await next('Stop running work and restart'));
		expect(api.post).not.toHaveBeenCalled();
		expect(screen.getByRole('dialog', { name: 'Work is still running' })).toBeTruthy();
		await vi.advanceTimersByTimeAsync(TAP_SHIELD_MS);
		await touch(await next('Stop running work and restart'));
		expect(sent()).toEqual([{ action: 'install', mode: 'stop', ...to(['pc']) }]);
	});

	it.each([50, 2500])('nor for a tap made as a refusal opens the choices, %d ms after the first', async (ms) => {
		inApp();
		platform.set('mobile');
		await openSheet(snap([pc(staged)]), { installs: [install('pc')] });
		await appKnows('DesktopWorker');
		api.post.mockImplementationOnce(() => new Promise((resolve) => setTimeout(() => resolve(refusal(pc())), ms)));
		await touch(await next(/^Update and restart/));
		await vi.advanceTimersByTimeAsync(ms);
		await touch(await next('Stop running work and restart'));
		expect(sent()).toEqual([{ action: 'install', ...to(['pc']) }]);
	});

	it('nor for a tap made as the download it was meant for turns into a restart', async () => {
		inApp();
		platform.set('mobile');
		await openSheet(snap([pc(staged), nas(offer)]));
		await appKnows('DesktopWorker', 'ServerWorker');
		const download = await next(/^Download update/);
		// Downloaded from another device meanwhile: refused, and ready at the next reading.
		api.post.mockResolvedValueOnce({ results: [pc(), nas()].map((w) => ({ device_id: w.device_id, device_name: w.device_name, accepted: false, reason: 'Already staged; ready to restart' })) });
		api.get.mockResolvedValue(snap([pc(staged), nas(staged)]));
		await touch(download);
		await touch(await next(/^Update and restart/));
		expect(sent()).toEqual([{ action: 'download', ...to(['nas']) }]);
		await vi.advanceTimersByTimeAsync(TAP_SHIELD_MS);
		await touch(await next(/^Update and restart/));
		expect(sent()).toEqual([{ action: 'download', ...to(['nas']) }, { action: 'install', ...to(['pc', 'nas']) }]);
	});

	it('lists two refusing workers of the same name, each with its own work', async () => {
		await openSheet(snap([pc(staged), nas({ ...staged, device_name: 'Twin' }), nas({ ...staged, device_id: 'lap', device_name: 'Twin' })]));
		api.post.mockResolvedValueOnce(refusal(nas({ device_name: 'Twin' }), nas({ device_id: 'lap', device_name: 'Twin' })));
		await fireEvent.click(await next(/^Update and restart/));
		const asked = await screen.findByRole('dialog', { name: 'Work is still running' });
		expect(asked.textContent).toContain('Chat on nas');
		expect(asked.textContent).toContain('Chat on lap');
		// The one the list knows has the list's name.
		expect(within(asked).getAllByRole('heading', { level: 3 }).map((h) => h.textContent)).toEqual(['ServerWorker', 'Twin']);
	});

	it('is never stopped or restarted from the bell: a refusal after the sheet was closed leads back to it', async () => {
		await openSheet(snap([pc(staged)]));
		api.post.mockImplementationOnce(() => new Promise((resolve) => setTimeout(() => resolve(refusal(pc())), 50)));
		await fireEvent.click(await next(/^Update and restart/));
		await fireEvent.click(within(sheet()).getByRole('button', { name: 'Close' }));
		api.get.mockResolvedValue(snap([pc(busy)]));
		await vi.advanceTimersByTimeAsync(50);
		const [message, { action, secondaryAction }] = notice();
		expect(message).toContain('Chat on pc');
		expect(action?.label).toBe('Open Workers');
		expect(secondaryAction).toBeUndefined();
		action!.onClick();
		await fireEvent.click(await next(/^Update and restart/));
		expect(screen.getByRole('dialog', { name: 'Work is still running' }).textContent).toContain('Restarts: DesktopWorker');
		expect(sent()).toEqual([{ action: 'install', ...to(['pc']) }]);
	});

	it.each([
		['Restart when work finishes', { action: 'install', mode: 'when_idle' }],
		['Stop running work and restart', { action: 'install', mode: 'stop' }]
	])('asks first, then sends "%s" once', async (choice, request) => {
		await openSheet(snap([pc(busy), nas(staged)]));
		await fireEvent.click(await next(/^Update and restart/));
		expect(screen.getByRole('dialog', { name: 'Work is still running' }).textContent).toContain('Fix login');
		expect(api.post).not.toHaveBeenCalled();
		const button = await next(choice);
		await fireEvent.click(button);
		await fireEvent.click(button);
		expect(sent()).toEqual([{ ...request, ...to(['pc', 'nas']) }]);
	});

	it('goes back to the workers without sending anything', async () => {
		await openSheet(snap([pc(busy)]));
		await fireEvent.click(await next(/^Update and restart/));
		await fireEvent.click(await next('Not now'));
		expect(screen.getByRole('dialog', { name: 'Workers' })).toBeTruthy();
		await fireEvent.click(await next(/^Update and restart/));
		await fireEvent.click(await next('Back'));
		expect(screen.getByRole('dialog', { name: 'Workers' })).toBeTruthy();
		expect(api.post).not.toHaveBeenCalled();
	});

	it('asks when work began after the last reading and the restart is refused for it', async () => {
		await openSheet(snap([pc(staged)]));
		api.post.mockResolvedValueOnce({ results: [{ device_id: 'pc', device_name: 'Current worker', accepted: false, reason: 'Busy with running work: Fix login', busy: [{ session_id: 's1', title: 'Fix login', tasks: ['Run tests'] }] }] });
		await fireEvent.click(await next(/^Update and restart/));
		const asked = await screen.findByRole('dialog', { name: 'Work is still running' });
		expect(asked.textContent).toContain('Run tests');
		expect(sent()).toEqual([{ action: 'install', ...to(['pc']) }]);
		await fireEvent.click(await next('Restart when work finishes'));
		expect(sent()[1]).toEqual({ action: 'install', mode: 'when_idle', ...to(['pc']) });
	});

	it('shows a scheduled restart and cancels it', async () => {
		await openSheet(snap([pc({ ...busy, install_state: 'waiting_for_idle', deferred: true })]));
		await fireEvent.click(await next(/^Restarts when work finishes/));
		expect(within(sheet()).queryByRole('button', { name: 'Restart when work finishes' })).toBeNull();
		await fireEvent.click(await next('Cancel schedule'));
		expect(sent()).toEqual([{ action: 'cancel' }]);
	});
});

describe('who and what it is about', () => {
	it('speaks of the connected worker alone while "update all workers" is off', async () => {
		await openSheet(snap([pc(offer), nas(offer)], { update_all_workers: false }));
		expect((await next(/^Download update/)).textContent).toMatch(/DesktopWorker\s*$/);
		expect(row('ServerWorker').textContent).not.toMatch(/update/i);
		await becomes(snap([pc()], { update_all_workers: false }));
		await check(snap([pc(ran)], { update_all_workers: false }));
		const answer = (await next(/^Check for updates/)).textContent;
		expect(answer).toContain('DesktopWorker is up to date');
		expect(answer).not.toMatch(/every|all/i);
	});

	it.each([
		['a viewer who is not the owner', { isAdmin: false }, {}],
		['updates turned off', {}, { allow_updates: false }]
	])('shows none of it to %s', async (_, who, policy) => {
		await openSheet(snap([pc(offer), nas(offer)], policy), who);
		await vi.advanceTimersByTimeAsync(0);
		expect(within(sheet()).queryByRole('button', { name: /update/i })).toBeNull();
		expect(row('DesktopWorker').textContent).not.toMatch(/update/i);
	});

	it('shows none of it to an agent preview, and asks nothing', async () => {
		preview.current.status.preview_access = true;
		await openSheet(snap([pc(offer)]));
		expect(within(sheet()).queryByRole('button', { name: /update/i })).toBeNull();
		expect(api.get).not.toHaveBeenCalled();
	});
});

describe('which workers a step reaches', () => {
	it('names one the phone does not list before a restart, also beside a refusal', async () => {
		inApp();
		await openSheet(snap([pc(staged), nas(staged)]));
		await appKnows('DesktopWorker');
		const covers = 'DesktopWorker and ServerWorker';
		const restart = await next(/^Update and restart/);
		expect(restart.textContent).toContain(covers);
		api.post.mockResolvedValueOnce({ results: [{ device_id: 'pc', device_name: 'Current worker', accepted: false, reason: 'Updater is not reachable' }] });
		await fireEvent.click(restart);
		await vi.advanceTimersByTimeAsync(0);
		const again = (await next(/^Update and restart/)).textContent;
		expect(again).toContain('Updater is not reachable');
		expect(again).toContain(covers);
	});

	it('names one the phone shows as offline and the account still reaches', async () => {
		inApp();
		await openSheet(snap([pc(busy), nas(staged)]));
		await appLists({ name: 'DesktopWorker' }, { name: 'ServerWorker', online: false });
		expect(row('ServerWorker').textContent).toMatch(/Offline\s*$/);
		const restart = await next(/^Update and restart/);
		expect(restart.textContent).toContain('DesktopWorker and ServerWorker');
		await fireEvent.click(restart);
		expect(sheet().textContent).toContain('Restarts: DesktopWorker and ServerWorker');
	});

	it('names only the workers a download reaches: not one that is up to date, staged or out of it', async () => {
		await openSheet(snap([pc(offer), nas({ checked_at: 50 }), nas({ device_id: 'cur', device_name: 'Current' }), nas({ device_id: 'a', device_name: 'Staged', ...staged }), nas({ device_id: 'b', device_name: 'Off', allow_updates: false }), nas({ device_id: 'c', device_name: 'Image', phase: 'image-required' })]));
		expect((await next(/^Download update/)).textContent).toMatch(/DesktopWorker and ServerWorker\s*$/);
	});

	it('says so beside the installer as well', async () => {
		await openSheet(snap([pc(offer), nas({ checked_at: 50 }), nas({ device_id: 'b', device_name: 'Laptop', phase: 'unsupported', supported: false, remedy: 'installer' })]));
		await fireEvent.click(await next(/^Update needs the latest installer/));
		expect((await next(/^Download update/)).textContent).toMatch(/DesktopWorker and ServerWorker\s*$/);
	});

	it('does not take a worker of the same name for the listed one', async () => {
		inApp();
		await openSheet(snap([pc(), nas({ device_id: 'other', device_name: 'Laptop' })]), { installs: [install('pc')] });
		await appKnows('DesktopWorker', 'Laptop');
		await check(snap([pc(ran), nas({ device_id: 'other', device_name: 'Laptop', ...ran })]));
		const answer = (await next(/^Check for updates/)).textContent;
		expect(answer).toContain('DesktopWorker and Laptop are up to date');
		expect(answer).not.toMatch(/every/i);
	});

	const away = nas({ online: false, supported: false, phase: 'unsupported' });

	it.each([
		['Stop running work and restart', 'stop'],
		['Restart when work finishes', 'when_idle']
	])('does not send "%s" to a worker it had not named, until it is asked again', async (choice, mode) => {
		inApp();
		platform.set('mobile');
		await openSheet(snap([pc(busy), away]));
		await appKnows('DesktopWorker');
		await fireEvent.click(await next(/^Update and restart/));
		expect(sheet().textContent).toMatch(/Restarts: DesktopWorker(?! and)/);
		api.get.mockResolvedValue(snap([pc(busy), nas({ ...busy, blocked_by: [{ ...running, title: 'Nightly run' }] })]));
		await vi.advanceTimersByTimeAsync(TAP_SHIELD_MS);
		await touch(await next(choice));
		expect(sheet().textContent).toContain('The workers changed. Nothing was sent.');
		expect(sheet().textContent).toContain('Restarts: DesktopWorker and ServerWorker');
		expect(sheet().textContent).toContain('Nightly run');
		// The second tap of a double tap does not answer for the new ones.
		await touch(await next(choice));
		expect(api.post).not.toHaveBeenCalled();
		await vi.advanceTimersByTimeAsync(TAP_SHIELD_MS);
		await touch(await next(choice));
		expect(sent()).toEqual([{ action: 'install', mode, ...to(['pc', 'nas']) }]);
	});

	it('does the same for a plain restart, also for a worker that cannot be read', async () => {
		await openSheet(snap([pc(staged), away]));
		const restart = await next(/^Update and restart/);
		api.get.mockResolvedValue(snap([pc(staged), nas({ phase: 'unknown', supported: false })], { plan: { action: 'install', ready: true } }));
		await fireEvent.click(restart);
		const again = await next(/^Update and restart/);
		expect(again.textContent).toContain('The workers changed. Nothing was sent.');
		expect(again.textContent).toContain('DesktopWorker. ServerWorker may be included');
		expect(api.post).not.toHaveBeenCalled();
	});

	it.each([
		['Stop running work and restart', 'stop'],
		['Restart when work finishes', 'when_idle']
	])('does not send "%s" when a worker came back whose last known state is an old one', async (choice, mode) => {
		await openSheet(snap([pc(busy), away]));
		await fireEvent.click(await next(/^Update and restart/));
		api.get.mockResolvedValue(snap([pc(busy), nas({ phase: 'downloading', version: NEW })]));
		await fireEvent.click(await next(choice));
		await vi.advanceTimersByTimeAsync(0);
		expect(api.post).not.toHaveBeenCalled();
		expect(sheet().textContent).toContain('The workers changed. Nothing was sent.');
		// The server restarts nobody until the other one is ready, so neither choice is there.
		expect(sheet().textContent).toContain('Restart controls return once every worker is staged.');
		expect(within(sheet()).queryByRole('button', { name: choice })).toBeNull();
		await becomes(snap([pc(busy), nas(staged)]));
		expect(sheet().textContent).toContain('Restarts: DesktopWorker and ServerWorker');
		await vi.advanceTimersByTimeAsync(TAP_SHIELD_MS);
		await fireEvent.click(await next(choice));
		await vi.advanceTimersByTimeAsync(0);
		expect(sent()).toEqual([{ action: 'install', mode, ...to(['pc', 'nas']) }]);
	});

	it('leaves out one that joins after that last reading, and shows it', async () => {
		await openSheet(snap([pc(busy), away]));
		await fireEvent.click(await next(/^Update and restart/));
		api.post.mockImplementationOnce(async () => {
			api.get.mockResolvedValue(snap([pc(busy), nas({ ...busy, blocked_by: [{ ...running, title: 'Nightly run' }] })]));
			return { changed: true, sent: null, request_state: 'not_sent', reason: 'The workers changed. Nothing was sent.', results: [] };
		});
		await fireEvent.click(await next('Stop running work and restart'));
		await vi.advanceTimersByTimeAsync(0);
		expect(api.post.mock.calls[0][1]).toEqual({ action: 'install', mode: 'stop', targets: { app: ['pc'], providers: [] } });
		expect(sheet().textContent).toContain('The workers changed. Nothing was sent.');
		expect(sheet().textContent).toContain('Restarts: DesktopWorker and ServerWorker');
		expect(sheet().textContent).toContain('Nightly run');
	});

	it('goes ahead when a named worker is only gone', async () => {
		await openSheet(snap([pc(staged), nas(staged)]));
		const restart = await next(/^Update and restart/);
		api.get.mockResolvedValue(snap([pc(staged), away]));
		await fireEvent.click(restart);
		await vi.advanceTimersByTimeAsync(0);
		expect(sent()).toEqual([{ action: 'install', ...to(['pc']) }]);
	});

	it('takes no provider update along that was only found by that last reading', async () => {
		await openSheet(snap([pc(staged), nas()]));
		const restart = await next(/^Update and restart/);
		const claude = { provider: 'claude', name: 'Claude Code', installed_version: '2.1.3', latest_version: '2.1.9', state: 'available', message: null };
		api.get.mockResolvedValue(snap([pc(staged), nas({ providers: [claude] })]));
		await fireEvent.click(restart);
		await vi.advanceTimersByTimeAsync(0);
		expect(sent()).toEqual([{ action: 'install', ...to(['pc']) }]);
	});

	it('sends nothing when the workers cannot be read first', async () => {
		await openSheet(snap([pc(busy)]));
		await fireEvent.click(await next(/^Update and restart/));
		api.get.mockRejectedValue(new Error('Worker unavailable'));
		await fireEvent.click(await next('Stop running work and restart'));
		expect(sheet().textContent).toContain('Could not check the workers. Nothing was sent.');
		expect(api.post).not.toHaveBeenCalled();
	});

	it('names who is checked beside a note, and on the installer and waiting pages', async () => {
		const both = 'DesktopWorker and ServerWorker';
		await openSheet(snap([pc(), nas()]));
		api.post.mockRejectedValueOnce(new Error('Worker unavailable'));
		await fireEvent.click(await next(/^Check for updates/));
		await vi.advanceTimersByTimeAsync(0);
		const again = (await next(/^Check for updates/)).textContent;
		expect(again).toContain('Worker unavailable');
		expect(again).toContain(both);
		await becomes(snap([pc(), nas({ phase: 'error', error: 'Install the latest AI Shuffle installer to recover.', remedy: 'installer' })]));
		await fireEvent.click(await next(/^Update needs the latest installer/));
		expect((await next(/^Check for updates/)).textContent).toContain(both);
		await fireEvent.click(await next('Back'));
		await becomes(snap([pc(busy), nas({ phase: 'idle', version: NEW, staged_version: NEW, install_state: 'unavailable', wait_reason: 'updater_idle', role: 'available', label: 'Check for updates before restarting' })]));
		await fireEvent.click(await next(/^Update and restart/));
		expect((await next(/^Check for updates/)).textContent).toContain(both);
	});

	it('names only the ones that restart when others are already current', async () => {
		await openSheet(snap([pc(), nas(staged)]));
		expect((await next(/^Update and restart/)).textContent).toMatch(/restart\s*ServerWorker\s*$/);
		await becomes(snap([pc(staged), nas()]));
		expect((await next(/^Update and restart/)).textContent).toMatch(/restart\s*DesktopWorker\s*$/);
	});

	it('asks every worker anew before a restart, so one that got ready since is named first', async () => {
		await openSheet(snap([pc(staged), nas()]));
		const restart = await next(/^Update and restart/);
		api.get.mockResolvedValue(snap([pc(staged), nas(staged)]));
		await fireEvent.click(restart);
		expect(api.get).toHaveBeenLastCalledWith(`${URL}/workers?fresh=true`);
		expect((await next(/^Update and restart/)).textContent).toContain('The workers changed. Nothing was sent.');
		expect(api.post).not.toHaveBeenCalled();
	});

	it('says which worker is awaited when this one is no part of the update', async () => {
		const operation = { ...verifying, workers: [verifying.workers[1]] };
		await openSheet(snap([pc(), nas(staged)], { operation }));
		expect((await next(/^Restarting…/)).textContent).toMatch(/ServerWorker\s*$/);
		expect(row('DesktopWorker').textContent).not.toMatch(/restart/i);
	});
});

describe('Claude Code and Antigravity', () => {
	const claude = (extra: Partial<ProviderUpdate> = {}): ProviderUpdate => ({ provider: 'claude', name: 'Claude Code', installed_version: '2.1.3', latest_version: '2.1.9', state: 'available', message: null, ...extra });

	it('are updated by the same step when nothing else is new, on the workers that have them', async () => {
		await openSheet(snap([pc(), nas({ providers: [claude()] })]));
		expect(within(screen.getByTestId('home')).getByRole('button', { name: 'Claude Code update available' })).toBeTruthy();
		expect(row('ServerWorker').textContent).toContain('Claude Code 2.1.3 → 2.1.9');
		expect(row('DesktopWorker').textContent).not.toContain('Claude Code');
		const update = await next(/^Update Claude Code/);
		expect(update.textContent).toMatch(/Claude Code\s*ServerWorker\s*$/);
		api.get.mockResolvedValue(snap([pc(), nas({ providers: [claude({ state: 'updating' })] })]));
		await fireEvent.click(update);
		await fireEvent.click(await next(/^Updating Claude Code…/));
		expect(sent()).toEqual([{ action: 'update-providers', ...to([], ['nas']) }]);
		await becomes(snap([pc(), nas({ providers: [claude({ state: 'updated' })] })]));
		expect(row('ServerWorker').textContent).not.toContain('Claude Code');
		// The sheet shows it.
		expect(bell.success).not.toHaveBeenCalled();
	});

	it('names only the worker that checks before it downloads', async () => {
		await openSheet(snap([pc(), nas({ phase: 'checking', version: null, role: 'preparing', label: 'Checking for updates…' })]));
		expect((await next(/^Checking…/)).textContent).toMatch(/Checking…\s*ServerWorker\s*$/);
	});

	it('say in one line that several are being updated', async () => {
		await openSheet(snap([pc(), nas({ providers: [claude({ state: 'updating' }), claude({ provider: 'antigravity', name: 'Antigravity', state: 'updating' })] })]));
		expect(row('ServerWorker').textContent).toContain('Claude Code Updating… Antigravity Updating…');
	});

	it('go along with a download, whose step names their workers too', async () => {
		await openSheet(snap([pc(offer), nas({ providers: [claude()] })]));
		expect((await next(/^Download update/)).textContent).toMatch(/DesktopWorker and ServerWorker\s*$/);
		expect(within(sheet()).queryByRole('button', { name: /^Update Claude Code/ })).toBeNull();
	});

	it('come before the restart of the same worker, and hold no other', async () => {
		await openSheet(snap([pc({ ...busy, providers: [claude()] }), nas()]));
		expect((await next(/^Update Claude Code/)).textContent).toMatch(/Claude Code\s*DesktopWorker\s*$/);
		await becomes(snap([pc(staged), nas({ providers: [claude()] })]));
		expect((await next(/^Update and restart/)).textContent).toMatch(/restart\s*DesktopWorker\. Also updates Claude Code on ServerWorker, without a restart\s*$/);
	});

	it('are named apart from the restart they go along with, on a worker the phone does not list too', async () => {
		inApp();
		await openSheet(snap([pc(busy), nas({ providers: [claude()] })]));
		await appKnows('DesktopWorker');
		const restart = await next(/^Update and restart/);
		const along = 'Also updates Claude Code on ServerWorker, without a restart';
		expect(restart.textContent).toContain(`DesktopWorker. ${along}`);
		await fireEvent.click(restart);
		expect(sheet().textContent).toMatch(/Restarts: DesktopWorker(?! and)/);
		expect(sheet().textContent).toContain(along);
		await fireEvent.click(await next('Stop running work and restart'));
		await vi.advanceTimersByTimeAsync(0);
		expect(api.post.mock.calls[0][1]).toEqual({ action: 'install', mode: 'stop', targets: { app: ['pc'], providers: ['nas'] } });
	});

	it('are all named when a failed one is tried again with a new one', async () => {
		const items = [claude(), claude({ provider: 'antigravity', name: 'Antigravity', state: 'failed', message: 'Network down' })];
		await openSheet(snap([pc(staged), nas({ providers: items })]));
		expect((await next(/^Update and restart/)).textContent).toContain('Also updates Claude Code and Antigravity on ServerWorker, without a restart');
		await becomes(snap([pc(), nas({ providers: items })]));
		expect(await next(/^Update Claude Code and Antigravity/)).toBeTruthy();
	});

	it('say why one failed and offer it again, also for a worker the phone does not list', async () => {
		inApp();
		const failed = snap([pc(), nas({ providers: [claude({ state: 'failed', message: 'Claude Code could not be updated. No space left.' })] })]);
		await openSheet(failed);
		await appKnows('DesktopWorker', 'ServerWorker');
		expect(row('ServerWorker').textContent).toContain('No space left');
		expect((await next(/^Retry Claude Code update/)).textContent).not.toContain('No space left');
		await appKnows('DesktopWorker');
		expect((await next(/^Retry Claude Code update/)).textContent).toContain('ServerWorker: Claude Code could not be updated. No space left.');
	});

	it('are what a check found', async () => {
		await openSheet(snap([pc(), nas()]));
		await check(snap([pc(ran), nas({ ...ran, providers: [claude()] })]));
		expect(await next(/^Update Claude Code/)).toBeTruthy();
		await fireEvent.click(within(sheet()).getByRole('button', { name: 'Close' }));
		expect(sent()).toEqual([{ action: 'check' }]);
	});

	it('are offered while updates of AI Shuffle are off, and nothing else is', async () => {
		await openSheet(snap([pc({ allow_updates: false, providers: [claude()] })], { allow_updates: false }), { installs: [install('pc')] });
		await fireEvent.click(await next(/^Update Claude Code/));
		expect(sent()).toEqual([{ action: 'update-providers', ...to([], ['pc']) }]);
		await becomes(snap([pc({ allow_updates: false, providers: [claude({ state: 'updated' })] })], { allow_updates: false }));
		await vi.advanceTimersByTimeAsync(5000);
		expect(within(sheet()).queryByRole('button', { name: /check for updates/i })).toBeNull();
	});

	it('are still there beside a worker that needs the installer', async () => {
		await openSheet(snap([pc({ phase: 'error', version: NEW, remedy: 'installer', error: 'Install the latest AI Shuffle installer.', providers: [claude()] })]), { installs: [install('pc')] });
		await fireEvent.click(await next(/^Update needs the latest installer/));
		await fireEvent.click(await next(/^Update Claude Code/));
		expect(sent()).toEqual([{ action: 'update-providers', ...to([], ['pc']) }]);
	});
});

it('says what holds the restart, with a check, while another worker cannot be read', async () => {
	await openSheet(snap([pc(busy), nas({ phase: 'unknown', supported: false })]));
	await fireEvent.click(await next(/^Update and restart/));
	expect(sheet().textContent).toContain('Restart waits for ServerWorker (Status unavailable)');
	expect(within(sheet()).queryByRole('button', { name: 'Stop running work and restart' })).toBeNull();
	await fireEvent.click(await next(/^Check for updates/));
	expect(sent()).toEqual([{ action: 'check' }]);
});

describe('after an earlier update', () => {
	const done = { ...verifying, phase: 'complete', workers: verifying.workers.map((w) => ({ ...w, status: 'verified' })) };
	beforeEach(() => localStorage.setItem('application-update-completed', 'op'));

	it('keeps saying why a new request failed', async () => {
		await openSheet(snap([pc(offer), nas(offer)], { operation: done }));
		api.post.mockRejectedValueOnce(new Error('Worker unavailable'));
		await fireEvent.click(await next(/^Download update/));
		await vi.advanceTimersByTimeAsync(5000);
		expect((await next(/^Download update/)).textContent).toContain('Worker unavailable');
	});

	it('keeps saying who refused', async () => {
		await openSheet(snap([pc(offer), nas(offer)], { operation: done }));
		api.post.mockResolvedValueOnce({ results: [{ device_id: 'nas', device_name: 'ServerWorker', accepted: false, reason: 'Not enough disk space' }] });
		await fireEvent.click(await next(/^Download update/));
		await vi.advanceTimersByTimeAsync(5000);
		expect((await next(/^Download update/)).textContent).toContain('Not enough disk space');
	});
});

describe('home', () => {
	it('signals an update and opens the sheet, without sending anything', async () => {
		api.get.mockResolvedValue(snap([pc(staged)]));
		vi.mocked(listInstalls).mockResolvedValue({ installs: both, self_instance_id: 'pc' });
		render(Harness);
		await fireEvent.click(await screen.findByRole('button', { name: 'Update ready' }));
		expect(screen.queryByRole('tooltip')).toBeNull();
		expect(await next(/^Update and restart/)).toBeTruthy();
		expect(api.post).not.toHaveBeenCalled();
	});

	it('reads the workers once when the sheet opens and stays slow while nothing moves', async () => {
		await openSheet(snap([pc(), nas()]));
		await vi.advanceTimersByTimeAsync(0);
		expect(api.get).toHaveBeenCalledTimes(2);
		await vi.advanceTimersByTimeAsync(50_000);
		expect(api.get).toHaveBeenCalledTimes(2);
	});
});
