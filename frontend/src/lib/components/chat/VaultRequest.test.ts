import { beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/svelte';

const m = vi.hoisted(() => ({ post: vi.fn(), delete: vi.fn() }));
vi.mock('$lib/api/client', () => ({
	api: m,
	getErrorMessage: (e: { detail?: string }, fallback: string) => e?.detail ?? fallback
}));
import VaultRequest from './VaultRequest.svelte';

const saved = [
	{ id: 'lab', label: 'Lab box', target: 'root@10.0.0.9:22', fingerprint: 'SHA256:lab' },
	{ id: 'build', label: 'Build box', target: 'ops@10.0.0.5:22', fingerprint: 'SHA256:build' }
];
const inAnHour = () => Math.floor(Date.now() / 1000) + 3600;
function mount(overrides: Record<string, unknown> = {}) {
	const onComplete = vi.fn();
	const props = {
		sessionId: 's 1',
		request: { id: 'r/1', kind: 'machine', purpose: 'Check disk usage on 10.0.0.5', expires_at: inAnHour(), suggested_host: '10.0.0.5', suggested_port: 22, suggested_username: 'ops' },
		savedConnections: saved,
		vaultAvailable: true,
		onComplete,
		...overrides
	};
	const rendered = render(VaultRequest, props);
	return { onComplete, ...rendered };
}
const endpoint = '/vault/sessions/s%201/requests/r%2F1';
const field = (name: string) => screen.getByLabelText(name) as HTMLInputElement;
// Saved sign-ins are a short list of radios; the last one is a sign-in typed here.
const signIns = () => within(screen.getByRole('radiogroup', { name: 'Sign in with' }));
const chosen = () => (signIns().getAllByRole('radio') as HTMLInputElement[]).find(radio => radio.checked)?.value;
const another = () => signIns().getByRole('radio', { name: 'Another sign-in…' });

beforeEach(() => {
	vi.clearAllMocks();
	Object.defineProperty(window, 'isSecureContext', { configurable: true, value: true });
	m.post.mockResolvedValue({});
	m.delete.mockResolvedValue({});
});

describe('VaultRequest', () => {
	it('preselects an explicit saved ID without knowing its address', async () => {
		mount({ request: { id: 'r/1', kind: 'machine', purpose: 'Inspect saved server', expires_at: inAnHour(), saved_id: 'lab' } });
		expect(chosen()).toBe('lab');
		expect(m.post).not.toHaveBeenCalled();
		await fireEvent.click(screen.getByRole('button', { name: 'Connect' }));
		expect(m.post).toHaveBeenCalledWith(endpoint, expect.objectContaining({ saved_id: 'lab', connection: null }));
	});

	it('offers the saved server matching the structured hints and grants it without sending credentials', async () => {
		const { onComplete } = mount();
		expect(chosen()).toBe('build');
		expect(screen.getByText('ops@10.0.0.5:22')).toBeTruthy();
		// A saved sign-in needs no name and is not saved again.
		expect(screen.queryByLabelText('Name')).toBeNull();
		expect(screen.queryByText('Save to Vault under this name')).toBeNull();
		expect((screen.getByRole('radio', { name: '1 hour' }) as HTMLInputElement).checked).toBe(true);
		await fireEvent.click(screen.getByRole('radio', { name: '8 hours' }));
		await fireEvent.click(screen.getByRole('button', { name: 'Connect' }));
		await waitFor(() => expect(onComplete).toHaveBeenCalledOnce());
		expect(m.post).toHaveBeenCalledWith(endpoint, { connection: null, saved_id: 'build', minutes: 480, save_connection: false });
	});

	it.each([
		{ suggested_host: '10.0.0.50', suggested_port: 22, suggested_username: 'x' },
		{ suggested_host: '10.0.0.5', suggested_port: 2222, suggested_username: 'ops' },
		{ suggested_host: '10.0.0.5', suggested_port: 22, suggested_username: 'root' },
		{ suggested_host: '10.0.0.50' },
		{ suggested_port: 22, suggested_username: 'ops' },
		{}
	])('defaults to new rather than an unrelated saved sign-in for %j', hints => {
		mount({ request: { id: 'r/1', kind: 'machine', purpose: 'Check 10.0.0.5 and 10.0.0.9', expires_at: inAnHour(), ...hints } });
		expect(chosen()).toBe('');
		expect(field('Address').value).toBe(hints.suggested_host ?? '');
		expect(field('Port').value).toBe(String(hints.suggested_port ?? 22));
		expect(field('Username').value).toBe(hints.suggested_username ?? '');
		expect(field('Password').value).toBe('');
	});

	it('asks again when the sign-in it preselected no longer matches the request', async () => {
		const { rerender } = mount();
		expect(chosen()).toBe('build');
		// A rename changes nothing about where the sign-in leads.
		await rerender({ savedConnections: [saved[0], { ...saved[1], label: 'Build box (rack 2)' }] });
		expect(chosen()).toBe('build');
		// Edited in Settings to another machine: the owner did not choose that one.
		const moved = { ...saved[1], target: 'ops@10.0.0.77:22' };
		await rerender({ savedConnections: [saved[0], moved] });
		expect(chosen()).toBe('');
		expect(field('Address').value).toBe('10.0.0.5');
		// Choosing it knowingly is still the owner's call, and it then stays chosen.
		await fireEvent.click(signIns().getByRole('radio', { name: /Build box/ }));
		await rerender({ savedConnections: [saved[0], { ...moved }] });
		expect(chosen()).toBe('build');
		await fireEvent.click(screen.getByRole('button', { name: 'Connect' }));
		expect(m.post).toHaveBeenCalledWith(endpoint, expect.objectContaining({ saved_id: 'build', connection: null }));
	});

	it.each([
		['hinted', {}],
		['named by the request', { request: { id: 'r/1', kind: 'machine', purpose: 'Inspect saved server', expires_at: inAnHour(), saved_id: 'build' } }]
	])('never sends a removed sign-in (%s)', async (_name, overrides) => {
		const { rerender } = mount(overrides);
		expect(chosen()).toBe('build');
		await rerender({ savedConnections: [saved[0]] });
		expect(chosen()).toBe('');
		await fireEvent.input(field('Address'), { target: { value: '10.0.0.5' } });
		await fireEvent.input(field('Username'), { target: { value: 'ops' } });
		await fireEvent.input(field('Password'), { target: { value: 'test-only' } });
		await fireEvent.click(screen.getByRole('button', { name: 'Connect' }));
		expect(m.post).toHaveBeenCalledWith(endpoint, expect.objectContaining({ saved_id: '' }));
	});

	it('drops a typed password when a saved sign-in is chosen instead', async () => {
		mount();
		await fireEvent.click(another());
		await fireEvent.input(field('Password'), { target: { value: 'typed-for-new' } });
		await fireEvent.click(signIns().getByRole('radio', { name: /Build box/ }));
		await fireEvent.click(another());
		expect(field('Password').value).toBe('');
		// The address the agent proposed is not a secret and stays.
		expect(field('Address').value).toBe('10.0.0.5');
	});

	it('sends a new connection with save_connection and wipes the password from the form', async () => {
		let finish!: () => void;
		m.post.mockReturnValue(new Promise<void>(resolve => { finish = resolve; }));
		const { onComplete } = mount();
		await fireEvent.click(another());
		await fireEvent.input(field('Address'), { target: { value: ' 10.0.0.7 ' } });
		await fireEvent.input(field('Username'), { target: { value: ' deploy ' } });
		await fireEvent.input(field('Password'), { target: { value: 'hunter2' } });
		await fireEvent.click(screen.getByRole('checkbox', { name: /Save to Vault under this name/ }));
		await fireEvent.click(screen.getByRole('button', { name: 'Connect' }));
		expect(m.post).toHaveBeenCalledWith(endpoint, {
			connection: {
				kind: 'machine', label: 'SSH server', minutes: 60, path: '', writable: false, host: '10.0.0.7', port: 22,
				username: 'deploy', fingerprint: '', password: 'hunter2', private_key: '', passphrase: ''
			},
			saved_id: '', minutes: 60, save_connection: true
		});
		// The secret leaves the form as soon as it is sent, and the card shows it is busy.
		expect(field('Password').value).toBe('');
		expect((screen.getByRole('button', { name: 'Connecting…' }) as HTMLButtonElement).disabled).toBe(true);
		finish();
		await waitFor(() => expect(onComplete).toHaveBeenCalledOnce());
		// The body the request carried is scrubbed afterwards too.
		expect(m.post.mock.calls[0][1].connection.password).toBe('');
	});

	it('uses a private key instead of the password and pins a typed host key', async () => {
		mount({ savedConnections: [] });
		await fireEvent.input(field('Address'), { target: { value: '10.0.0.7' } });
		await fireEvent.input(field('Username'), { target: { value: 'deploy' } });
		await fireEvent.input(field('Password'), { target: { value: 'typed-first' } });
		// One disclosure holds the less common choices, closed until asked for.
		const more = screen.getByRole('button', { name: 'Use a private key or check the host key' });
		expect(more.getAttribute('aria-expanded')).toBe('false');
		expect(screen.queryByLabelText('Host-key fingerprint')).toBeNull();
		await fireEvent.click(more);
		await fireEvent.click(screen.getByRole('checkbox', { name: /Sign in with a private key/ }));
		expect(screen.queryByLabelText('Password')).toBeNull();
		await fireEvent.input(screen.getByLabelText('Private key'), { target: { value: 'KEY' } });
		await fireEvent.input(field('Host-key fingerprint'), { target: { value: ' SHA256:abc ' } });
		// What will be sent is never hidden: the section stays open while it is in use.
		await fireEvent.click(more);
		expect(more.getAttribute('aria-expanded')).toBe('true');
		expect(field('Host-key fingerprint').value).toBe(' SHA256:abc ');
		await fireEvent.click(screen.getByRole('button', { name: 'Connect' }));
		await waitFor(() => expect(m.post).toHaveBeenCalledOnce());
		const sent = JSON.stringify(m.post.mock.calls);
		// Read before the form scrubs the body: the key went, the password typed first did not.
		expect(sent).not.toContain('typed-first');
		const { connection } = m.post.mock.calls[0][1];
		expect(connection).toMatchObject({ password: '', fingerprint: 'SHA256:abc' });
	});

	it('cannot save a connection while the vault is locked', () => {
		mount({ savedConnections: [], vaultAvailable: false });
		expect((screen.getByRole('checkbox', { name: /Save to Vault under this name/ }) as HTMLInputElement).disabled).toBe(true);
		expect(screen.getByText(/The Vault is locked or unavailable/)).toBeTruthy();
	});

	it('grants a writable folder with the chosen duration', async () => {
		const { onComplete } = mount({ request: { id: 'r/1', kind: 'folder', purpose: 'Read my notes', expires_at: inAnHour() } });
		// A folder is never kept in the Vault, so there is nothing saved to pick.
		expect(screen.queryByRole('radiogroup', { name: 'Sign in with' })).toBeNull();
		expect(screen.queryByText('Save to Vault under this name')).toBeNull();
		// Folders are confined on Linux and macOS workers, so the note names neither.
		expect(screen.getByText(/Kernel file confinement: no shell/)).toBeTruthy();
		expect(screen.queryByText(/Linux file confinement/)).toBeNull();
		await fireEvent.input(field('Folder on this worker'), { target: { value: '/home/me/notes' } });
		await fireEvent.click(screen.getByRole('checkbox', { name: /Allow text writes/ }));
		await fireEvent.click(screen.getByRole('radio', { name: '15 minutes' }));
		await fireEvent.click(screen.getByRole('button', { name: 'Grant access' }));
		await waitFor(() => expect(onComplete).toHaveBeenCalledOnce());
		expect(m.post.mock.calls[0][1]).toMatchObject({ saved_id: '', save_connection: false, minutes: 15, connection: { kind: 'folder', label: 'Folder', path: '/home/me/notes', writable: true } });
	});

	it('names the owning device for a mirrored conversation and posts to this worker', async () => {
		const { onComplete } = mount({ owner: 'Owner PC', savedConnections: [], request: { id: 'r/1', kind: 'folder', purpose: 'Read my notes', expires_at: inAnHour() } });
		expect(screen.getByText(/Sent to Owner PC through this worker/)).toBeTruthy();
		await fireEvent.input(field('Folder on Owner PC'), { target: { value: '/home/me/notes' } });
		await fireEvent.click(screen.getByRole('button', { name: 'Grant access' }));
		await waitFor(() => expect(onComplete).toHaveBeenCalledOnce());
		expect(m.post.mock.calls[0][0]).toBe(endpoint);
		cleanup();
		mount({ owner: 'Owner PC', savedConnections: [] });
		expect(screen.getByText(/Encrypted on Owner PC\. Each new request to use it still needs your approval/)).toBeTruthy();
	});

	it('shows a grant failure and keeps the card open', async () => {
		m.post.mockRejectedValueOnce({ detail: 'Host key mismatch' });
		const { onComplete } = mount();
		await fireEvent.click(screen.getByRole('button', { name: 'Connect' }));
		expect((await screen.findByRole('alert')).textContent).toBe('Host key mismatch');
		expect(onComplete).not.toHaveBeenCalled();
	});

	it('refuses to collect secrets outside a secure context or after the request expired', async () => {
		Object.defineProperty(window, 'isSecureContext', { configurable: true, value: false });
		mount();
		expect((await screen.findByRole('alert')).textContent).toMatch(/the Android app signed in to the worker's HobbyCoders account/);
		expect((screen.getByRole('button', { name: 'Connect' }) as HTMLButtonElement).disabled).toBe(true);
		cleanup();
		Object.defineProperty(window, 'isSecureContext', { configurable: true, value: true });
		mount({ request: { id: 'r/1', kind: 'machine', purpose: 'x', expires_at: Math.floor(Date.now() / 1000) - 5 } });
		expect(screen.getByRole('timer').textContent).toBe('Expired');
		const connect = screen.getByRole('button', { name: 'Connect' }) as HTMLButtonElement;
		expect(connect.disabled).toBe(true);
		await fireEvent.submit(connect.form!);
		expect(m.post).not.toHaveBeenCalled();
	});
});
