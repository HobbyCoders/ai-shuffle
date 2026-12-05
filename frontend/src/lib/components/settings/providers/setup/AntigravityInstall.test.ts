import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/svelte';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import type { AntigravityInstallJob, AntigravityInstallStatus } from '$lib/api/antigravity';

const mocks = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn(), put: vi.fn() }));
vi.mock('$lib/api/client', () => ({ api: { get: mocks.get, post: mocks.post, put: mocks.put },
	getErrorMessage: (e: Error, fallback: string) => e?.message ?? fallback }));
import AntigravityInstall from './AntigravityInstall.svelte';
import { antigravity } from '../antigravity.svelte';

const idle: AntigravityInstallJob = { kind: 'install', state: 'idle', version: null, error: null, message: null };
const installed: AntigravityInstallStatus = { installed: true, version: '1.5.6', source: 'app', can_install: true,
	install: idle, workers_requiring_update: [] };
const meta = { auth_modes: [], dashboard_url: '', guard_default: true, default_models: [] };
let current: AntigravityInstallStatus;

beforeEach(() => {
	vi.clearAllMocks();
	(antigravity as unknown as { cancelPoll(): void }).cancelPoll();
	antigravity.status = null; antigravity.meta = null; antigravity.error = null; antigravity.retry = null;
	antigravity.starting = false; antigravity.loading = false;
	current = { ...installed };
	mocks.get.mockImplementation(async (path: string) => path.endsWith('/status') ? current : meta);
});
afterEach(() => { cleanup(); vi.useRealTimers(); });

it('offers the newer release the worker found, and installs it only on a press', async () => {
	current = { ...installed, check_updates: true, latest_version: '1.5.13' };
	render(AntigravityInstall);
	expect(await screen.findByText('Version 1.5.13 is available')).toBeTruthy();
	expect(mocks.post).not.toHaveBeenCalled();
	mocks.post.mockResolvedValue({ kind: 'update', state: 'running', version: null, error: null, message: null });
	await fireEvent.click(screen.getByRole('button', { name: 'Update' }));
	expect(mocks.post).toHaveBeenCalledWith('/antigravity/update');
});

it('has no update-check switch for an agy the owner chose by environment variable', async () => {
	current = { ...installed, source: 'override', check_updates: true, latest_version: null };
	render(AntigravityInstall);
	expect(await screen.findByText('1.5.6')).toBeTruthy();
	expect(screen.queryByRole('switch')).toBeNull();
});

it('says why up front on a worker Google publishes no build for', async () => {
	const message = 'Google publishes no Antigravity build for this worker (linux riscv64).';
	current = { ...installed, installed: false, version: null, source: null, can_install: false,
		unsupported_message: message, install: { kind: 'install', state: 'idle', version: null, error: null, message: null } };
	render(AntigravityInstall);
	expect(await screen.findByText((text) => text.startsWith(message))).toBeTruthy();
	expect((screen.getByRole('button', { name: 'Install Antigravity' }) as HTMLButtonElement).disabled).toBe(true);
});

it('sends one request for a double click, and Try again repeats a failed check', async () => {
	render(AntigravityInstall);
	const check = await screen.findByRole('button', { name: 'Check for update' });
	let fail = true;
	mocks.post.mockImplementation(async () => {
		await new Promise((r) => setTimeout(r, 20));
		if (fail) throw new Error('Could not reach the worker');
		return { kind: 'update', state: 'running', version: null, error: null, message: null };
	});
	await fireEvent.click(check);
	await fireEvent.click(check);
	expect((await screen.findByRole('alert')).textContent).toBe('Could not reach the worker');
	expect(mocks.post).toHaveBeenCalledTimes(1);
	fail = false;
	await fireEvent.click(screen.getByRole('button', { name: 'Try again' }));
	await waitFor(() => expect(mocks.post).toHaveBeenCalledTimes(2));
	expect(mocks.post).toHaveBeenLastCalledWith('/antigravity/update');
	await waitFor(() => expect(screen.queryByRole('alert')).toBeNull());
});
