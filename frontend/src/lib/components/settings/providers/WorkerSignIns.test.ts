/**
 * Settings > Providers: the "Other workers" list. Each other worker's own
 * Claude subscription or Antigravity sign-in, and a sign-in run on that worker
 * from here (only the link and the pasted code travel).
 */
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/svelte';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import type { WorkerSignIns as Worker } from '$lib/api/worker-sign-ins';

const mocks = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn(), delete: vi.fn() }));
vi.mock('$lib/api/client', () => ({
	api: { get: mocks.get, post: mocks.post, delete: mocks.delete },
	getErrorMessage: (e: Error, fallback: string) => e?.message || fallback
}));
import WorkerSignIns from './WorkerSignIns.svelte';

const claude = (extra: Record<string, unknown> = {}) => ({
	installed: true, signed_in: true, email: 'me@example.com', plan: 'max', status_available: true,
	terminal: true, login_running: false, ...extra
});
const worker = (id: string, name: string, extra: Partial<Worker> = {}): Worker => ({
	device_id: id, device_name: name, is_self: false, online: true, outcome: 'ok', message: null,
	status: { claude: claude(), antigravity_installed: true, antigravity: [] }, terminal: null, agy: null, ...extra
});
const terminal = (extra: Record<string, unknown> = {}) => ({
	supported: true, active: true, running: true, exit_code: null, succeeded: null,
	output: 'Paste code here if prompted > ', offset: 30, reset: false,
	url: 'https://claude.ai/oauth/authorize?code=true', error: null, ...extra
});
const ok = (fields: Record<string, unknown>) => ({ outcome: 'ok', message: null, status: null, terminal: null, agy: null, ...fields });

let workers: Worker[];

beforeEach(() => {
	vi.clearAllMocks();
	workers = [];
	mocks.get.mockImplementation(async () => ({ workers }));
});
afterEach(() => cleanup());

it('stays hidden when this is the only worker', async () => {
	workers = [worker('me', 'This PC', { is_self: true })];
	render(WorkerSignIns, { kind: 'claude' });
	await waitFor(() => expect(mocks.get).toHaveBeenCalledWith('/settings/worker-sign-ins', { cache: 'no-store' }));
	expect(screen.queryByText('Other workers')).toBeNull();
});

it("shows each other worker's Claude sign-in and why one cannot be asked", async () => {
	workers = [
		worker('me', 'This PC', { is_self: true }),
		worker('srv', 'Home server'),
		worker('pc', 'Studio PC', { status: { claude: claude({ signed_in: false }), antigravity_installed: false, antigravity: [] } }),
		worker('old', 'Old laptop', { outcome: 'unsupported', status: null }),
		worker('away', 'Office', { online: false, outcome: 'offline', status: null })
	];
	render(WorkerSignIns, { kind: 'claude' });
	expect(await screen.findByText('Home server')).toBeTruthy();
	expect(screen.getByText('me@example.com · Max')).toBeTruthy();
	expect(screen.getByText('Not signed in')).toBeTruthy();
	expect(screen.getByText(/Old laptop runs an older AI Shuffle/)).toBeTruthy();
	expect(screen.getByText('Office is offline. Nothing was sent.')).toBeTruthy();
	expect(screen.queryByText('This PC')).toBeNull();
	// Only the signed-out worker offers a sign-in.
	expect(screen.getAllByRole('button', { name: 'Sign in' })).toHaveLength(1);
});

it("runs claude auth login on the other worker and passes the code there", async () => {
	workers = [worker('pc', 'Studio PC', { status: { claude: claude({ signed_in: false }), antigravity_installed: false, antigravity: [] } })];
	mocks.post.mockImplementation(async (_path: string, body: { step: string }) =>
		ok({ terminal: body.step === 'send' ? terminal({ output: '', offset: 30 }) : terminal() }));
	render(WorkerSignIns, { kind: 'claude' });
	await fireEvent.click(await screen.findByRole('button', { name: 'Sign in' }));
	expect(mocks.post).toHaveBeenCalledWith('/settings/worker-sign-ins/pc', { operation: 'claude-login', step: 'start' });
	expect((await screen.findByRole('group', { name: 'Claude Code sign-in terminal' })).textContent).toContain('on Studio PC');
	expect(screen.getByRole('link', { name: /Open Anthropic/ }).getAttribute('href')).toContain('claude.ai');

	await fireEvent.input(screen.getByLabelText("Code from Anthropic's page"), { target: { value: 'abc#state' } });
	await fireEvent.click(screen.getByRole('button', { name: 'Send' }));
	expect(mocks.post).toHaveBeenCalledWith('/settings/worker-sign-ins/pc',
		{ operation: 'claude-login', step: 'send', text: 'abc#state', offset: 30 });

	// The CLI finishes there: the list is read again.
	mocks.post.mockResolvedValue(ok({ terminal: terminal({ running: false, succeeded: true, exit_code: 0, output: '' }) }));
	workers = [worker('pc', 'Studio PC')];
	await waitFor(() => expect(screen.getByText('The CLI reports a successful sign-in.')).toBeTruthy(), { timeout: 3000 });
	await waitFor(() => expect(screen.getByText('Signed in')).toBeTruthy());
	// The other worker's panel stays until dismissed.
	await fireEvent.click(screen.getByRole('button', { name: 'Close' }));
	await waitFor(() => expect(screen.queryByRole('group', { name: 'Claude Code sign-in terminal' })).toBeNull());
});

it('reports a worker that went offline mid sign-in instead of pretending', async () => {
	workers = [worker('pc', 'Studio PC', { status: { claude: claude({ signed_in: false }), antigravity_installed: false, antigravity: [] } })];
	mocks.post.mockResolvedValue(ok({ outcome: 'offline' }));
	render(WorkerSignIns, { kind: 'claude' });
	await fireEvent.click(await screen.findByRole('button', { name: 'Sign in' }));
	expect(await screen.findByText('Studio PC is offline. Nothing was sent.')).toBeTruthy();
});

it('says to run the CLI on a worker that offers no terminal', async () => {
	workers = [worker('pc', 'Studio PC', { status: { claude: claude({ signed_in: false, terminal: false }), antigravity_installed: false, antigravity: [] } })];
	render(WorkerSignIns, { kind: 'claude' });
	expect(await screen.findByText('Run claude auth login on that worker')).toBeTruthy();
	expect(screen.queryByRole('button', { name: 'Sign in' })).toBeNull();
});

it("signs Antigravity in on the other worker through that worker's own flow", async () => {
	const agy = (signed_in: boolean) => ({ claude: null, antigravity_installed: true, antigravity: [{ provider_id: 'p1', signed_in, pending_login: false }] });
	workers = [worker('pc', 'Studio PC', { status: agy(false) }), worker('srv', 'Home server', { status: agy(true) })];
	mocks.post.mockImplementation(async (_path: string, body: { step: string }) =>
		ok({ agy: body.step === 'complete'
			? { login_id: null, provider_id: 'p1', state: 'signed_in', url: null, message: null }
			: { login_id: 'a'.repeat(32), provider_id: 'p1', state: 'awaiting_code', url: 'https://accounts.google.com/o/oauth2/auth?x=1', message: null } }));
	render(WorkerSignIns, { kind: 'antigravity', providerId: 'p1' });
	await fireEvent.click(await screen.findByRole('button', { name: 'Sign in' }));
	await fireEvent.click(await screen.findByRole('button', { name: 'Start sign-in' }));
	expect(mocks.post).toHaveBeenCalledWith('/settings/worker-sign-ins/pc', { operation: 'agy-login', step: 'start', provider_id: 'p1' });
	expect((await screen.findByRole('link', { name: /Open Google/ })).getAttribute('href')).toContain('accounts.google.com');

	await fireEvent.input(screen.getByLabelText('Code from Google'), { target: { value: 'g-code' } });
	workers = [worker('pc', 'Studio PC', { status: agy(true) }), worker('srv', 'Home server', { status: agy(true) })];
	await fireEvent.click(screen.getByRole('button', { name: 'Finish sign-in' }));
	expect(mocks.post).toHaveBeenCalledWith('/settings/worker-sign-ins/pc',
		{ operation: 'agy-login', step: 'complete', provider_id: 'p1', login_id: 'a'.repeat(32), code: 'g-code' });
	await waitFor(() => expect(screen.getAllByText('Signed in')).toHaveLength(2));
	// Nothing was sent to this worker's own Antigravity routes.
	expect(mocks.post.mock.calls.every(([path]) => String(path).startsWith('/settings/worker-sign-ins/'))).toBe(true);
});

it('shows a business sign-in as status only', async () => {
	workers = [worker('pc', 'Studio PC', { status: { claude: null, antigravity_installed: true,
		antigravity: [{ provider_id: 'p1', signed_in: false, pending_login: false }] } })];
	render(WorkerSignIns, { kind: 'antigravity', providerId: 'p1', statusOnly: true });
	expect(await screen.findByText('Not signed in')).toBeTruthy();
	expect(screen.queryByRole('button', { name: 'Sign in' })).toBeNull();
});
