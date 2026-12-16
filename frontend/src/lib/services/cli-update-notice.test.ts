import { get } from 'svelte/store';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const mocks = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn(), put: vi.fn() }));
vi.mock('$lib/api/client', () => ({ api: { get: mocks.get, post: mocks.post, put: mocks.put },
	getErrorMessage: (e: Error, fallback: string) => e?.message ?? fallback }));
vi.mock('$lib/stores/providers.svelte', () => ({ providers: { loadClaude: async () => {} } }));
vi.mock('$lib/stores/auth.svelte', () => ({ auth: { checkAuth: async () => {} },
	isAdmin: { subscribe(fn: (v: boolean) => void) { fn(true); return () => {}; } } }));

import { liveBanners, notify } from '$lib/stores/notifications';
import { antigravity } from '$lib/components/settings/providers/antigravity.svelte';
import { ClaudeCliInstallState } from '$lib/components/settings/providers/claude-cli-install.svelte';
import { MachineSettingsModel } from '$lib/components/settings/devices/machine-settings.svelte';
import { SETTLE_MS, installCliUpdateNotice, recheckCliUpdates } from './cli-update-notice';

const claude = { provider: 'claude', name: 'Claude Code', installed_version: '2.1.323', latest_version: '2.1.330' };
const agy = { provider: 'antigravity', name: 'Antigravity', installed_version: '1.5.7', latest_version: '1.5.13' };
let updates: unknown[];
let teardown: () => void = () => {};

const banners = () => get(liveBanners).filter((b) => b.category === 'cli-update');
const messages = () => banners().map((b) => b.message);
/** What the dock does when a banner's button is pressed. */
function press(message: RegExp) {
	const banner = banners().find((b) => message.test(b.message))!;
	banner.action!.onClick();
	notify.dismissLive(banner.id);
}
/** What the dock does when the owner closes a banner. */
function close(message: RegExp) {
	const banner = banners().find((b) => message.test(b.message))!;
	banner.onDismiss?.();
	notify.dismissLive(banner.id);
}
const settle = () => vi.advanceTimersByTimeAsync(0);

beforeEach(() => {
	vi.useFakeTimers();
	vi.clearAllMocks();
	localStorage.clear();
	updates = [];
	mocks.get.mockImplementation(async (path: string) => {
		if (path === '/settings/cli-updates') return { updates };
		throw new Error(`unexpected GET ${path}`);
	});
});
afterEach(() => {
	teardown();
	teardown = () => {};
	for (const banner of get(liveBanners)) notify.dismissLive(banner.id);
	vi.useRealTimers();
});

describe('cli update notice', () => {
	it('offers all available providers in one banner and stays quiet when there are none', async () => {
		teardown = installCliUpdateNotice();
		await settle();
		expect(banners()).toHaveLength(0);
		expect(mocks.post).not.toHaveBeenCalled();

		updates = [claude, agy];
		recheckCliUpdates();
		await settle();
		expect(messages()).toEqual(['Claude Code 2.1.323 → 2.1.330; Antigravity 1.5.7 → 1.5.13']);
		expect(banners()[0]).toMatchObject({ title: '2 provider updates on this worker', action: { label: 'Update all' }, duration_ms: 0 });
		// Looking is all it does: no install or update request without a press.
		expect(mocks.post).not.toHaveBeenCalled();
	});

	it('replaces a single offer as checks settle and remembers only the versions closed together', async () => {
		updates = [agy];
		teardown = installCliUpdateNotice();
		await settle();
		expect(banners()[0].action?.label).toBe('Update');
		updates = [claude, agy];
		await vi.advanceTimersByTimeAsync(SETTLE_MS);
		expect(banners()).toHaveLength(1);
		const id = banners()[0].id;
		recheckCliUpdates();
		await settle();
		expect(banners()[0].id).toBe(id);
		close(/Claude Code.*Antigravity/);
		recheckCliUpdates();
		await settle();
		expect(banners()).toHaveLength(0);
		updates = [claude, { ...agy, latest_version: '1.5.14' }];
		recheckCliUpdates();
		await settle();
		expect(messages()).toEqual(['Antigravity 1.5.14 is available. This worker has 1.5.7.']);
		expect(banners()[0].action?.label).toBe('Update');
		expect(mocks.post).not.toHaveBeenCalled();
	});

	it('starts each local job once, keeps one progress banner until both finish, and reports together', async () => {
		updates = [claude, agy];
		mocks.post.mockResolvedValueOnce({ job: { state: 'running' } }).mockResolvedValueOnce({ state: 'running' });
		teardown = installCliUpdateNotice();
		await settle();
		const action = banners()[0].action!;
		press(/Claude Code.*Antigravity/);
		action.onClick();
		await settle();
		expect(mocks.post.mock.calls).toEqual([['/settings/claude-cli/update?local=true', {}], ['/antigravity/update']]);
		expect(messages()).toEqual(['Updating Claude Code and Antigravity']);
		mocks.get.mockResolvedValueOnce({ job: { state: 'succeeded', message: 'Claude Code updated.' } })
			.mockResolvedValueOnce({ install: { state: 'running' } })
			.mockResolvedValueOnce({ install: { state: 'succeeded', message: 'Antigravity updated.' } });
		await vi.advanceTimersByTimeAsync(2000);
		recheckCliUpdates();
		await settle();
		expect(messages()).toEqual(['Updating Claude Code and Antigravity']);
		updates = [];
		await vi.advanceTimersByTimeAsync(2000);
		expect(messages()).toEqual(['Claude Code updated. Antigravity updated.']);
		expect(banners()[0].severity).toBe('success');
		expect(localStorage.getItem('ai-shuffle-cli-update-dismissed')).toBeNull();
	});

	it('reports a failed start alongside success and does not route unknown providers to another installer', async () => {
		updates = [claude, { ...agy, provider: 'unknown', name: 'Other' }, agy];
		mocks.post.mockRejectedValueOnce(new Error('Could not connect.')).mockResolvedValueOnce({ state: 'succeeded' });
		teardown = installCliUpdateNotice();
		await settle();
		expect(messages()[0]).not.toContain('Other');
		press(/Claude Code.*Antigravity/);
		await settle();
		updates = [claude];
		await vi.advanceTimersByTimeAsync(SETTLE_MS);
		expect(mocks.post).toHaveBeenCalledTimes(2);
		expect(messages()).toEqual(['Claude Code: Could not connect. Antigravity is up to date.']);
		expect(banners()[0]).toMatchObject({ severity: 'error', duration_ms: 0 });
	});

	it('does not repeat a banner already on screen, and removes one the worker no longer offers', async () => {
		updates = [claude];
		teardown = installCliUpdateNotice();
		await settle();
		recheckCliUpdates();
		await settle();
		expect(banners()).toHaveLength(1);
		updates = [];
		recheckCliUpdates();
		await settle();
		expect(banners()).toHaveLength(0);
		// Taken down by the app, not closed by the owner: the version is not hidden.
		updates = [claude];
		recheckCliUpdates();
		await settle();
		expect(banners()).toHaveLength(1);
	});

	it('hides a version the owner closed, in later loads too, until a newer one exists', async () => {
		updates = [claude];
		teardown = installCliUpdateNotice();
		await settle();
		close(/Claude Code 2\.1\.330/);
		recheckCliUpdates();
		await settle();
		expect(banners()).toHaveLength(0);

		teardown();
		teardown = installCliUpdateNotice();
		await settle();
		expect(banners()).toHaveLength(0);

		updates = [{ ...claude, latest_version: '2.1.331' }];
		recheckCliUpdates();
		await settle();
		expect(messages()).toEqual(['Claude Code 2.1.331 is available. This worker has 2.1.323.']);
	});

	it('does not count a banner pushed off by newer ones as closed', async () => {
		updates = [claude];
		teardown = installCliUpdateNotice();
		await settle();
		for (let i = 0; i < 3; i++) notify.banner(`Download ${i}`, { duration_ms: 0 });
		expect(banners()).toHaveLength(0);
		expect(localStorage.getItem('ai-shuffle-cli-update-dismissed')).toBeNull();
		// It comes back on the next ask, here and after a reload.
		for (const banner of get(liveBanners)) notify.dismissLive(banner.id);
		recheckCliUpdates();
		await settle();
		expect(messages()).toEqual(['Claude Code 2.1.330 is available. This worker has 2.1.323.']);
	});

	it('takes the Claude Code banner down when Devices switches the check off', async () => {
		updates = [claude];
		teardown = installCliUpdateNotice();
		await settle();
		expect(banners()).toHaveLength(1);

		updates = [];
		mocks.get.mockImplementation(async (path: string) => path === '/settings/cli-updates' ? { updates } : { workers: [] });
		mocks.post.mockResolvedValue({ request_id: 'r', workers: [
			{ device_id: 'server-one', device_name: 'Server one', outcome: 'accepted', reason: 'saved', status: null }] });
		const devices = new MachineSettingsModel();
		expect(await devices.act('server-one', { operation: 'claude-update-check', check_updates: false })).toBe(true);
		await settle();
		expect(banners()).toHaveLength(0);
		expect(localStorage.getItem('ai-shuffle-cli-update-dismissed')).toBeNull();
	});

	it('runs the Claude Code update only when Update is pressed and reports the result', async () => {
		updates = [claude];
		const running = { installed: true, job: { kind: 'update', state: 'running', message: null } };
		const done = { installed: true, job: { kind: 'update', state: 'succeeded', message: 'Claude Code updated from 2.1.323 to 2.1.330.' } };
		mocks.post.mockResolvedValue(running);
		teardown = installCliUpdateNotice();
		await settle();

		press(/Claude Code 2\.1\.330/);
		await settle();
		// This worker only, whatever "Update all workers" says: the banner names this worker.
		expect(mocks.post).toHaveBeenCalledExactlyOnceWith('/settings/claude-cli/update?local=true', {});
		expect(messages()).toEqual(['Updating Claude Code']);

		mocks.get.mockImplementation(async (path: string) => path === '/settings/claude-cli' ? done : { updates: [] });
		await vi.advanceTimersByTimeAsync(2000);
		expect(messages()).toEqual(['Claude Code updated from 2.1.323 to 2.1.330.']);
		expect(banners()[0].severity).toBe('success');
		// Pressing Update is not "not now": nothing was remembered as closed.
		expect(localStorage.getItem('ai-shuffle-cli-update-dismissed')).toBeNull();
	});

	it('runs the Antigravity update and shows a failure as an error', async () => {
		updates = [agy];
		mocks.post.mockResolvedValue({ kind: 'update', state: 'running', message: null });
		teardown = installCliUpdateNotice();
		await settle();

		press(/Antigravity 1\.5\.13/);
		await settle();
		expect(mocks.post).toHaveBeenCalledExactlyOnceWith('/antigravity/update');

		mocks.get.mockImplementation(async (path: string) => path === '/antigravity/status'
			? { installed: true, install: { kind: 'update', state: 'failed', message: 'Update check failed: network down' } }
			: { updates: [agy] });
		await vi.advanceTimersByTimeAsync(2000);
		expect(messages()).toEqual(['Update check failed: network down']);
		expect(banners()[0].severity).toBe('error');
	});

	it('says so when the update could not be started', async () => {
		updates = [claude];
		mocks.post.mockRejectedValue(new Error('Could not reach the worker'));
		teardown = installCliUpdateNotice();
		await settle();
		press(/Claude Code 2\.1\.330/);
		await settle();
		expect(messages()).toEqual(['Could not reach the worker']);
	});

	it('takes a banner down when the update was run from Settings', async () => {
		updates = [claude, agy];
		teardown = installCliUpdateNotice();
		await settle();
		expect(messages()).toEqual([expect.stringMatching(/Claude Code.*Antigravity/)]);

		mocks.post.mockResolvedValue({ installed: true, version: '2.1.330', check_updates: true, latest_version: null,
			job: { kind: 'update', state: 'succeeded', started_at: '2026-11-20T00:00:00Z', message: 'Claude Code updated.' } });
		updates = [agy];
		const settings = new ClaudeCliInstallState();
		await settings.start('update');
		await settle();
		settings.dispose();
		expect(messages()).toEqual(['Antigravity 1.5.13 is available. This worker has 1.5.7.']);

		const running = { kind: 'update', state: 'running', version: null, error: null, message: null };
		mocks.post.mockResolvedValue(running);
		mocks.get.mockImplementation(async (path: string) => path === '/settings/cli-updates' ? { updates: [] }
			: { installed: true, version: '1.5.13', install: { ...running, state: 'succeeded' } });
		antigravity.status = null;
		await antigravity.install('update');
		await vi.advanceTimersByTimeAsync(2000);
		expect(banners()).toHaveLength(0);
	});

	it('stays quiet when the worker cannot answer, and takes its banners down with it', async () => {
		mocks.get.mockRejectedValue(new Error('offline'));
		teardown = installCliUpdateNotice();
		await settle();
		expect(banners()).toHaveLength(0);

		mocks.get.mockResolvedValue({ updates: [claude] });
		recheckCliUpdates();
		await settle();
		expect(banners()).toHaveLength(1);
		teardown();
		teardown = () => {};
		expect(banners()).toHaveLength(0);
		expect(localStorage.getItem('ai-shuffle-cli-update-dismissed')).toBeNull();
		const asked = mocks.get.mock.calls.length;
		recheckCliUpdates();
		await vi.advanceTimersByTimeAsync(SETTLE_MS * 2);
		expect(mocks.get.mock.calls.length).toBe(asked);
	});
});
