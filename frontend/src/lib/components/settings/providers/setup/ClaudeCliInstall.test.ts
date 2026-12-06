import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/svelte';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import type { ClaudeCliInstallation, ClaudeCliJob } from '$lib/api/claude-cli';

const mocks = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn(), put: vi.fn(), refresh: vi.fn(), auth: vi.fn() }));
vi.mock('$lib/api/client', () => ({ api: { get: mocks.get, post: mocks.post, put: mocks.put },
	getErrorMessage: (e: Error, fallback: string) => e?.message ?? fallback }));
vi.mock('$lib/stores/providers.svelte', async (original) => ({
	...(await original<typeof import('$lib/stores/providers.svelte')>()),
	providers: { loadClaude: mocks.refresh }
}));
vi.mock('$lib/stores/auth.svelte', async (original) => ({
	...(await original<typeof import('$lib/stores/auth.svelte')>()),
	auth: { checkAuth: mocks.auth }
}));
import ClaudeCliInstall from './ClaudeCliInstall.svelte';

const base: ClaudeCliInstallation = { installed: false, version: null, path: null, check_updates: true, latest_version: null,
	installed_by_app: false, can_install: true, can_remove: false, platform: 'docker', job: null };
const job = (state: ClaudeCliJob['state'], kind: ClaudeCliJob['kind'] = 'install'): ClaudeCliJob => ({
	kind, state, started_at: new Date().toISOString(), finished_at: state === 'running' ? null : new Date().toISOString(),
	message: state === 'failed' ? 'Network connection failed.' : state === 'succeeded' ? 'Claude Code updated from 2.1.280 to 2.1.285.' : null,
	output_tail: 'Downloading installer\nConnecting to Anthropic'
});
let current: ClaudeCliInstallation;
beforeEach(() => {
	vi.clearAllMocks(); current = { ...base };
	mocks.refresh.mockResolvedValue(undefined); mocks.auth.mockResolvedValue(undefined);
	mocks.get.mockImplementation(async (path: string) => {
		if (path === '/settings/claude-cli') return current;
		if (path.startsWith('/auth/claude/cli-login')) return { supported: true, active: false };
		return { installed: current.installed, signed_in: false, cli_version: current.version, binary_path: current.path,
			login: { surface: 'docker', terminal: true, command: 'claude auth login' } };
	});
	mocks.post.mockImplementation(async () => current);
	mocks.put.mockImplementation(async (_: string, body: { check_updates: boolean }) => current = { ...current, ...body });
});
afterEach(() => { cleanup(); vi.useRealTimers(); vi.restoreAllMocks(); });
// Manage mode holds the installed layout while it checks; wait for the real status.
const loaded = () => waitFor(() => expect(document.querySelector('[aria-busy="true"]')).toBeNull());
it('offers only the manual command when the installer is unavailable', async () => {
	current = { ...base, can_install: false }; render(ClaudeCliInstall);
	expect(await screen.findByText(/cannot run the installer/)).toBeTruthy();
	expect(screen.queryByRole('button', { name: 'Install Claude Code' })).toBeNull();
	expect(screen.queryByRole('button', { name: 'Try again' })).toBeNull();
	expect(screen.getByRole('button', { name: 'Copy install command' })).toBeTruthy();
});
it('offers the newer version the worker found, and installs it only on a press', async () => {
	current = { ...base, installed: true, version: '2.1.285', latest_version: '2.1.330' };
	render(ClaudeCliInstall, { manage: true }); await loaded();
	expect(screen.getByText('Version 2.1.330 is available')).toBeTruthy();
	expect(mocks.post).not.toHaveBeenCalled();
	await fireEvent.click(screen.getByRole('button', { name: 'Update' }));
	expect(mocks.post).toHaveBeenCalledWith('/settings/claude-cli/update', {});
});
it('requires confirmation before removing and preserves the sign-in warning', async () => {
	current = { ...base, installed: true, can_remove: true }; render(ClaudeCliInstall, { manage: true });
	await fireEvent.click(await screen.findByRole('button', { name: 'Remove' }));
	expect(mocks.post).not.toHaveBeenCalled();
	const dialog = screen.getByRole('dialog');
	expect(within(dialog).getByText(/sign-in and settings in the Claude folder are kept/)).toBeTruthy();
	await fireEvent.click(within(dialog).getByRole('button', { name: 'Remove' }));
	expect(mocks.post).toHaveBeenCalledWith('/settings/claude-cli/remove', {});
});
it('lists what every other worker answered when the update goes to all workers', async () => {
	current = { ...base, installed: true, update_all_workers: true }; render(ClaudeCliInstall, { manage: true }); await loaded();
	expect(screen.queryByTestId('claude-cli-peers')).toBeNull();
	current = { ...current, job: job('succeeded', 'update') };
	mocks.post.mockResolvedValueOnce({ ...current, workers: [
		{ device_id: 'a', device_name: 'Desktop', outcome: 'accepted', reason: 'done' },
		{ device_id: 'b', device_name: 'Laptop', outcome: 'offline', reason: 'offline' },
		{ device_id: 'c', device_name: 'Old box', outcome: 'refused', reason: 'not-owned' }
	] });
	await fireEvent.click(screen.getByRole('button', { name: 'Check for update' }));
	const rows = within(await screen.findByRole('list', { name: 'Other workers' })).getAllByRole('listitem');
	expect(rows.map((row) => row.textContent)).toEqual([
		'DesktopUpdate started', 'LaptopOffline · not queued', 'Old boxThis CLI is managed outside AI Shuffle']);
	// This worker's own result still shows next to the others.
	expect(screen.getByText('Claude Code updated from 2.1.280 to 2.1.285.')).toBeTruthy();
});
it('replaces an earlier success with a later failure', async () => {
	current = { ...base, installed: true, job: job('succeeded') };
	render(ClaudeCliInstall, { manage: true });
	expect(await screen.findByText('Claude Code updated from 2.1.280 to 2.1.285.')).toBeTruthy();
	mocks.post.mockRejectedValueOnce(new Error('A Claude Code install or update started before the worker restarted is still running.'));
	await fireEvent.click(screen.getByRole('button', { name: 'Check for update' }));
	expect(await screen.findByText(/started before the worker restarted/)).toBeTruthy();
	expect(screen.queryByText('Claude Code updated from 2.1.280 to 2.1.285.')).toBeNull();
	current = { ...current, job: job('failed', 'update') };
	await fireEvent.click(screen.getByRole('button', { name: 'Check again' }));
	expect(await screen.findByText('Network connection failed.')).toBeTruthy();
	expect(screen.queryByText('Claude Code updated from 2.1.280 to 2.1.285.')).toBeNull();
	await waitFor(() => expect(screen.getAllByRole('alert')).toHaveLength(1));
});
it('keeps the removed confirmation after the CLI is gone until it is dismissed', async () => {
	const removed = 'Claude Code removed. Your sign-in and settings were kept.';
	const onDismiss = vi.fn();
	current = { ...base, installed: true, can_remove: true }; render(ClaudeCliInstall, { manage: true, onDismiss });
	await fireEvent.click(await screen.findByRole('button', { name: 'Remove' }));
	current = { ...base, installed: false, job: { ...job('succeeded', 'remove'), message: removed } };
	await fireEvent.click(within(screen.getByRole('dialog')).getByRole('button', { name: 'Remove' }));
	expect(await screen.findByText(removed)).toBeTruthy();
	expect(screen.queryByRole('button', { name: 'Install Claude Code' })).toBeNull();
	await fireEvent.click(screen.getByRole('button', { name: 'Dismiss' }));
	expect(onDismiss).toHaveBeenCalledOnce();
	expect(screen.queryByText(removed)).toBeNull();
	expect(await screen.findByRole('button', { name: 'Install Claude Code' })).toBeTruthy();
});
it('does not replay an earlier removal on a later visit', async () => {
	current = { ...base, installed: false, job: { ...job('succeeded', 'remove'), message: 'Claude Code removed.' } };
	render(ClaudeCliInstall, { manage: true });
	expect(await screen.findByRole('button', { name: 'Install Claude Code' })).toBeTruthy();
	expect(screen.queryByRole('button', { name: 'Dismiss' })).toBeNull();
});
