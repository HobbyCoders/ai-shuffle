import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/svelte';

const mocks = vi.hoisted(() => ({ status: vi.fn(), web: vi.fn(), token: vi.fn(), cancel: vi.fn(), logout: vi.fn(), check: vi.fn() }));
vi.mock('$lib/api/auth', () => ({ getGithubAuthStatus: mocks.status, startGithubWebLogin: mocks.web,
    loginGithubWithToken: mocks.token, cancelGithubWebLogin: mocks.cancel, logoutGithub: mocks.logout }));
vi.mock('$lib/api/client', () => ({ getErrorMessage: (e: { detail?: string; message?: string }, fallback: string) => e.detail || e.message || fallback }));
vi.mock('$lib/stores/auth.svelte', () => ({ auth: { checkAuth: mocks.check } }));
import GitHubConnection from './GitHubConnection.svelte';

beforeEach(() => {
    vi.resetAllMocks();
    mocks.status.mockResolvedValue({ authenticated: false, user: null });
    mocks.cancel.mockResolvedValue({ success: true });
    mocks.check.mockResolvedValue(undefined);
});
afterEach(() => { cleanup(); vi.useRealTimers(); });
async function open() {
    const view = render(GitHubConnection);
    await waitFor(() => expect(screen.getByRole('button', { name: 'Sign in with GitHub' }).hasAttribute('disabled')).toBe(false));
    return view;
}
async function enterToken() {
    await open();
    await fireEvent.click(screen.getByRole('button', { name: 'Personal access token' }));
    const field = screen.getByLabelText('GitHub personal access token');
    await fireEvent.input(field, { target: { value: '  public-token  ' } });
    return field;
}

describe('GitHub connection', () => {
    it('offers browser sign-in and a masked personal token form', async () => {
        const field = await enterToken();
        expect(field.getAttribute('type')).toBe('password');
        expect(screen.getByRole('button', { name: 'Web sign-in' })).toBeTruthy();
        expect(screen.getByRole('link', { name: 'Create a token' }).getAttribute('href')).toBe('https://github.com/settings/tokens');
    });

    it('displays success:false errors and retains the token for correction', async () => {
        mocks.token.mockResolvedValue({ success: false, error: 'GitHub rejected this token: expired' });
        const field = await enterToken();
        await fireEvent.click(screen.getByRole('button', { name: 'Connect token' }));
        expect(await screen.findByRole('alert')).toHaveProperty('textContent', 'GitHub rejected this token: expired');
        expect(mocks.token).toHaveBeenCalledWith('public-token');
        expect((field as HTMLInputElement).value).toBe('  public-token  ');
        expect(mocks.check).not.toHaveBeenCalled();
    });

    it('only shows connected after reading authenticated status back', async () => {
        mocks.token.mockResolvedValue({ success: true });
        await enterToken();
        mocks.status.mockResolvedValue({ authenticated: false, user: null });
        await fireEvent.click(screen.getByRole('button', { name: 'Connect token' }));
        expect(await screen.findByRole('alert')).toHaveProperty('textContent', 'GitHub sign-in could not be confirmed. Please retry.');
        expect(screen.queryByRole('button', { name: 'Disconnect GitHub' })).toBeNull();
        mocks.status.mockResolvedValue({ authenticated: true, user: 'octocat' });
        await fireEvent.click(screen.getByRole('button', { name: 'Connect token' }));
        expect(await screen.findByText('GitHub is connected as @octocat.')).toBeTruthy();
        expect(mocks.check).toHaveBeenCalled();
    });
});
