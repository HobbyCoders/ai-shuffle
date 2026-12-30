import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, waitFor } from '@testing-library/svelte';
import type { OwnerStatus } from '$lib/api/owner';

const owner = vi.hoisted(() => ({ createOwnerPassword: vi.fn(), ownerLogin: vi.fn() }));
vi.mock('$lib/api/owner', () => owner);

import OwnerAccessGate from './OwnerAccessGate.svelte';

const base: OwnerStatus = {
	password_set: true, setup_allowed: false, required: false, trusted_lan: false,
	login_available: true, desktop_handoff: false, min_length: 12,
};

afterEach(() => {
	cleanup();
	owner.createOwnerPassword.mockReset();
	owner.ownerLogin.mockReset();
});

describe('OwnerAccessGate sign-in', () => {
	it('shows a rejected password, keeps the gate closed, and signs in on the next try', async () => {
		const onDone = vi.fn();
		owner.ownerLogin.mockRejectedValueOnce({ status: 401, detail: 'Wrong password' });
		const view = render(OwnerAccessGate, { status: base, authenticated: false, onDone, onRetry: vi.fn() });
		const input = view.getByLabelText('Owner password') as HTMLInputElement;
		const submit = view.getByRole('button', { name: 'Sign in' }) as HTMLButtonElement;
		expect(submit.disabled).toBe(true); // nothing typed yet

		await fireEvent.input(input, { target: { value: 'not-it' } });
		await fireEvent.submit(input.form!);
		await waitFor(() => expect(view.getByRole('alert').textContent).toBe('Wrong password'));
		expect(onDone).not.toHaveBeenCalled();
		expect(submit.disabled).toBe(false);

		owner.ownerLogin.mockResolvedValueOnce({ status: 'ok' });
		await fireEvent.input(input, { target: { value: 'the-real-one' } });
		await fireEvent.submit(input.form!);
		await waitFor(() => expect(onDone).toHaveBeenCalledOnce());
		expect(owner.ownerLogin).toHaveBeenLastCalledWith('the-real-one');
		expect(input.value).toBe('');
		expect(view.queryByRole('alert')).toBeNull();
	});
});

describe('OwnerAccessGate notice', () => {
	it('names every way in when this address has none', () => {
		// Such as an address behind the owner's own proxy: a password exists, but not here.
		const view = render(OwnerAccessGate, {
			status: { ...base, login_available: false }, authenticated: false, onDone: vi.fn(), onRetry: vi.fn(),
		});
		expect(view.getByRole('status').textContent).toContain('cannot sign in to AI Shuffle at this address');
		expect(view.queryByLabelText('Owner password')).toBeNull();
		expect(view.getByRole('link', { name: 'Connect with a code' }).getAttribute('href')).toBe('/pair');
		// "Add device" starts with a worker invite, which /pair refuses: name the kind that works.
		expect(view.getByText(/Settings → Devices → Add device → Phone or browser\./)).toBeTruthy();
		expect(view.getByText(/not open your other chats, the Vault or owner settings/)).toBeTruthy();
		expect(view.getByText(/remote access address and sign in with its HobbyCoders account/)).toBeTruthy();
		expect(view.queryByRole('button', { name: 'Sign in with HobbyCoders' })).toBeNull();
	});
});

describe('OwnerAccessGate at the remote access address', () => {
	it('asks for an owner password first: no account sign-in, but a code still connects', async () => {
		const onRetry = vi.fn();
		const view = render(OwnerAccessGate, {
			status: { ...base, password_set: false, required: true, login_available: false, account_sign_in: false, account_sign_in_needs_password: true },
			authenticated: false, onDone: vi.fn(), onRetry
		});
		expect(view.getByRole('heading', { name: 'Set an owner password first' })).toBeTruthy();
		expect(view.getByRole('status').textContent).toContain('Open AI Shuffle on your home network');
		expect(view.queryByRole('button', { name: 'Sign in with HobbyCoders' })).toBeNull();
		// Limited pairing needs no owner password.
		expect(view.getByRole('link', { name: 'connect with a code' }).getAttribute('href')).toBe('/pair');
		expect(view.getByText(/not open your other chats, the Vault or owner settings/)).toBeTruthy();
		await fireEvent.click(view.getByRole('button', { name: 'Try again' }));
		expect(onRetry).toHaveBeenCalledOnce();
	});
});

describe('OwnerAccessGate password creation', () => {
	it('checks length and confirmation locally before saving, honouring the worker minimum', async () => {
		const onDone = vi.fn();
		owner.createOwnerPassword.mockResolvedValueOnce({ status: 'ok' });
		const status = { ...base, password_set: false, setup_allowed: true, required: true, login_available: false, min_length: 16 };
		const view = render(OwnerAccessGate, { status, authenticated: false, onDone, onRetry: vi.fn() });
		expect(view.getByRole('heading', { name: 'Set an owner password' })).toBeTruthy();
		const pw = view.getByLabelText(/New password \(at least 16 characters\)/) as HTMLInputElement;
		const confirm = view.getByLabelText('Repeat it') as HTMLInputElement;

		await fireEvent.input(pw, { target: { value: 'fifteen-chars!!' } });
		await fireEvent.input(confirm, { target: { value: 'fifteen-chars!!' } });
		await fireEvent.submit(pw.form!);
		expect(view.getByRole('alert').textContent).toBe('Use at least 16 characters.');

		await fireEvent.input(pw, { target: { value: 'sixteen-chars!!!' } });
		await fireEvent.input(confirm, { target: { value: 'sixteen-chars!!?' } });
		await fireEvent.submit(pw.form!);
		expect(view.getByRole('alert').textContent).toBe('The two passwords are different.');
		expect(owner.createOwnerPassword).not.toHaveBeenCalled();

		await fireEvent.input(confirm, { target: { value: 'sixteen-chars!!!' } });
		await fireEvent.submit(pw.form!);
		await waitFor(() => expect(onDone).toHaveBeenCalledOnce());
		expect(owner.createOwnerPassword).toHaveBeenCalledExactlyOnceWith('sixteen-chars!!!');
		expect(owner.ownerLogin).not.toHaveBeenCalled();
	});
});
