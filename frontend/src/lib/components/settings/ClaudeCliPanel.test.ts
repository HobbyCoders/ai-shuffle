import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/svelte';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';

const mocks = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn(), hydrate: vi.fn(), mobile: false }));
vi.mock('$lib/api/client', () => ({
	api: { get: mocks.get, post: mocks.post },
	getErrorMessage: (cause: { detail?: string; message?: string }, fallback: string) => cause?.detail ?? cause?.message ?? fallback
}));
vi.mock('$lib/stores/platform.svelte', () => ({ platform: { get isMobile() { return mocks.mobile; } } }));
vi.mock('$lib/constants/models.svelte', async (importOriginal) => ({
	...(await importOriginal<typeof import('$lib/constants/models.svelte')>()),
	hydrateModelRegistry: mocks.hydrate
}));
import ClaudeCliPanel from './ClaudeCliPanel.svelte';

const login = (overrides = {}) => ({
	surface: 'docker', terminal: true, command: 'claude auth login', logout_command: 'claude auth logout',
	status_command: 'claude auth status', docker_command: 'docker exec -it -u appuser <container> claude auth login',
	...overrides
});
const status = (overrides = {}) => ({
	installed: true, signed_in: false, auth_method: 'none', auth_method_label: 'Not signed in', email: null,
	org_name: null, plan: null, api_provider: 'firstParty', cli_version: '2.1.280',
	binary_path: '/home/appuser/.local/bin/claude', error: null, checked_at: 0, login: login(), ...overrides
});
const idle = { supported: true, active: false, running: false, exit_code: null, succeeded: null, output: '', offset: 0, reset: false, url: null, error: null };

beforeEach(() => { vi.resetAllMocks(); mocks.mobile = false; });
afterEach(cleanup);

it('runs claude auth login in the terminal and passes the code', async () => {
	let started = false;
	mocks.get.mockImplementation(async (path: string) => {
		if (path.startsWith('/auth/claude/cli-login')) {
			if (!started) return idle;
			return { ...idle, active: true, running: true, output: 'more\n', offset: 70, url: 'https://claude.com/cai/oauth/authorize?x=1' };
		}
		return status();
	});
	mocks.post.mockImplementation(async (path: string) => {
		if (path === '/auth/claude/cli-login/start') started = true;
		if (path === '/auth/claude/cli-login/start') return { ...idle, active: true, running: true, output: 'Opening browser to sign in\n', offset: 26 };
		if (path === '/auth/claude/cli-login/input') return { ...idle, active: true, running: true, offset: 70 };
		return idle;
	});
	render(ClaudeCliPanel, { isAdmin: true });
	await fireEvent.click(await screen.findByRole('button', { name: /Sign in/ }));
	await waitFor(() => expect(mocks.get).toHaveBeenCalledWith('/auth/claude/cli-login?offset=0', { cache: 'no-store' }));
	expect(mocks.post).toHaveBeenCalledWith('/auth/claude/cli-login/start', {});
	const link = await screen.findByRole('link', { name: /Open Anthropic's sign-in page/ }, { timeout: 3000 });
	expect(link.getAttribute('href')).toBe('https://claude.com/cai/oauth/authorize?x=1');
	await fireEvent.input(screen.getByLabelText("Code from Anthropic's page"), { target: { value: ' abc#def ' } });
	await fireEvent.click(screen.getByRole('button', { name: 'Send' }));
	expect(mocks.post).toHaveBeenCalledWith('/auth/claude/cli-login/input', expect.objectContaining({ text: 'abc#def' }));
	await fireEvent.click(screen.getByRole('button', { name: 'Stop' }));
	await waitFor(() => expect(mocks.post).toHaveBeenCalledWith('/auth/claude/cli-login/cancel', {}));
});

it('Sign out runs the CLI logout and asks again', async () => {
	mocks.get.mockResolvedValueOnce(status({ signed_in: true, email: 'me@example.com' })).mockResolvedValue(status());
	mocks.post.mockResolvedValue({ success: true });
	render(ClaudeCliPanel, { isAdmin: true });
	await fireEvent.click(await screen.findByRole('button', { name: 'Sign out' }));
	expect(mocks.post).toHaveBeenCalledWith('/auth/claude/logout', {});
	await waitFor(() => expect(screen.getByTestId('claude-cli-state').textContent?.trim()).toBe('Not signed in'));
});

it('re-reads the model registry when Check again finds a new sign-in', async () => {
	// The composer lists Claude models only once the registry reports a Claude
	// sign-in, so a sign-in must refresh it without a page reload.
	mocks.get.mockResolvedValueOnce(status())
		.mockResolvedValue(status({ signed_in: true, auth_method: 'claude.ai', email: 'me@example.com', plan: 'max' }));
	mocks.hydrate.mockResolvedValue(true);
	render(ClaudeCliPanel, { isAdmin: false });
	expect((await screen.findByTestId('claude-cli-state')).textContent?.trim()).toBe('Not signed in');
	expect(mocks.hydrate).not.toHaveBeenCalled();
	await fireEvent.click(screen.getByRole('button', { name: /Check again/ }));
	await waitFor(() => expect(screen.getByTestId('claude-cli-state').textContent?.trim()).toBe('Signed in'));
	expect(mocks.hydrate).toHaveBeenCalledTimes(1);
});
