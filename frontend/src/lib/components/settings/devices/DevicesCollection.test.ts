/**
 * Devices collection: the grouped list, the two-step approval of a request,
 * revoke with the rotate-keys toast, Add device, the Network tab, and
 * registry coverage.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, within } from '@testing-library/svelte';
import type { NetworkStatus } from '$lib/api/network';
import type { WorkerDeviceConfirmation } from '$lib/api/worker-device-confirmations';

const api = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn(), put: vi.fn(), patch: vi.fn(), delete: vi.fn() }));
const banner = vi.hoisted(() => vi.fn());
const authStatus = vi.hoisted(() => ({ auth_mode: 'local' }));
vi.mock('$lib/api/client', () => ({ api, getErrorMessage: (e: Error) => e.message }));
vi.mock('$lib/stores/app-data.svelte', () => ({ appData: { dropDeviceSessions: vi.fn() } }));
vi.mock('$lib/stores/notifications', () => ({ notify: { banner } }));
vi.mock('$lib/stores/auth.svelte', async () => {
	const { writable } = await import('svelte/store');
	return { isAdmin: writable(true), auth: { current: { status: authStatus }, logout: vi.fn() } };
});

import DevicesCollection from './DevicesCollection.svelte';
import { DevicesModel } from './devices-model.svelte';
import { settingsNav } from '$lib/settings/navigation.svelte';
import { resourceSync } from '$lib/services/resource-sync';
import { ownerAccess } from '$lib/stores/owner-access.svelte';
import type { OwnerStatus } from '$lib/api/owner';

import { fingerprint, member, install, client, enrolled } from './test-fixtures';
const request: WorkerDeviceConfirmation = {
	device_id: 'dev-a',
	hub_device_id: 'dv_7f3a91c2e4',
	paired_client_id: 'pc-a',
	mobile_record_id: 'k-a',
	device_name: 'Pixel 9 Pro',
	platform: 'android',
	confirmation: 'pending',
	revoked_at: null,
	api_key_expires_at: '2099-01-01T00:00:00Z',
	browser_sign_in: {
		match_code: 'K7M-4PX', client_ip: '203.0.113.7',
		created_at: '2099-01-01T00:00:00Z', expires_at: '2099-01-01T00:15:00Z'
	}
};
const profile = {
	account: { id: 'a', username: 'owner', profile_complete: true },
	servers: [{ id: 's', name: 'Desk', current: true, url: null }],
	devices: []
};
let status: NetworkStatus;
let availability = { worker_id: 'self', desktop: true, always_on: false, always_on_override: null as boolean | null };
let connection: unknown;
let confirmations: WorkerDeviceConfirmation[] | null = null;
function reads(path: string): unknown {
	if (path === '/network/status') return status;
	if (path === '/cluster/installs')
		return {
			installs: [install('self', { device_id: 'self', is_self: true, device_name: 'Desk' })],
			self_instance_id: 'self'
		};
	if (path === '/pairing/clients') return { clients: [client('phone')] };
	if (path === '/pairing/endpoints')
		return {
			endpoints: [
				{
					url: 'http://10.0.0.5:8000',
					kind: 'lan',
					label: 'Home LAN',
					secure: false,
					loopback: false,
					qr_eligible: true,
					source: 'advertised'
				}
			]
		};
	if (path === '/network/advertised-addresses') return { addresses: [], advertised: ['https://desk.example.com'] };
	if (path === '/network/lan') return { enabled: true, addresses: [], advertised: ['https://desk.example.com', 'http://10.0.0.5:8000'] };
	if (path === '/settings/worker-availability') return { ...availability };
	if (path === '/settings/worker-settings') return {
		workers: (status.members ?? [member('self', { name: 'Desk', is_self: true })])
			.filter((m) => m.kind === 'worker' && m.status === 'active')
			.map((m) => ({
				device_id: m.device_id, device_name: m.name, is_self: m.is_self, online: m.online,
				outcome: 'ok', reason: 'done', status: null,
				availability: { editable: true, always_on: availability.always_on, always_on_override: availability.always_on_override }
			}))
	};
	if (path === '/mobile/hub/connection') return connection;
	if (path === '/mobile/hub/account') return structuredClone(profile);
	if (path === '/mobile/hub/devices/confirmations') return confirmations ?? [{ ...request }];
	throw new Error('Unexpected GET ' + path);
}

let model: DevicesModel;
let keepAlive: () => void;

beforeEach(async () => {
	vi.resetAllMocks();
	vi.stubGlobal('matchMedia', () => ({ matches: false, addEventListener() {}, removeEventListener() {} }));
	vi.stubGlobal('ResizeObserver', class { observe() {} disconnect() {} });
	settingsNav.reset();
	confirmations = null;
	authStatus.auth_mode = 'local';
	status = enrolled();
	availability = { worker_id: 'self', desktop: true, always_on: false, always_on_override: null };
	connection = { signed_in: true, status: 'connected', code: null, qr_svg: null, error: null };
	api.get.mockImplementation(async (path: string) => reads(path));
	model = new DevicesModel();
	keepAlive = model.start();
	await vi.waitFor(() => expect(model.complete && model.requests.loaded).toBe(true));
});
afterEach(() => {
	cleanup();
	keepAlive();
	model.reset();
	resourceSync.clear();
	vi.unstubAllGlobals();
});

function show(item?: string, tab?: string) {
	settingsNav.go({ category: 'devices', ...(item ? { item } : {}), ...(tab ? { tab } : {}) });
	return render(DevicesCollection, { props: { model } });
}

describe('Devices list', () => {
	it.each([
		[true, /Turn it off under Settings > Security, sign in with the owner password/],
		[false, /Set an owner password under Settings > Security/]
	])('tells a browser that Trusted LAN let in how to become an approver (password set: %s)', async (password_set, text) => {
		const access = vi.spyOn(ownerAccess, 'status', 'get').mockReturnValue({ trusted_lan: true, password_set } as OwnerStatus);
		api.get.mockImplementation(async (path: string) => {
			if (path === '/mobile/hub/devices/confirmations') throw Object.assign(new Error('worker says no'), { status: 403 });
			return reads(path);
		});
		model.requests.devices = [];
		await model.requests.refresh();
		show();
		expect(screen.getByText(text).closest('[role=alert]')).not.toBeNull();
		access.mockRestore();
	});

	it.each([
		[403, /Use the desktop app, a browser signed in with the owner password, or a phone or browser you already approved/],
		[503, /Approval requests: worker says no/]
	])('says in the list that requests could not load (%s) and retries', async (code, text) => {
		let fail = true;
		api.get.mockImplementation(async (path: string) => {
			if (fail && path === '/mobile/hub/devices/confirmations')
				throw Object.assign(new Error('worker says no'), { status: code });
			return reads(path);
		});
		model.requests.devices = [];
		await model.requests.refresh();
		show();
		expect(screen.getByText(text).closest('[role=alert]')).not.toBeNull();
		fail = false;
		await fireEvent.click(screen.getByRole('button', { name: 'Retry requests' }));
		await screen.findByText('Pixel 9 Pro');
		expect(screen.queryByRole('button', { name: 'Retry requests' })).toBeNull();
	});

	function peerFailure(last_error: string, last_error_code: string | null) {
		status.sync = { records: {}, ops: 0, holes: [], conflicts: 0, peers: [{ device_id: 'laptop', base_url: null,
			endpoints: ['https://alias.example'], last_error, last_error_code, seconds_since_contact: null, online: false }] };
	}

	it('shows the actionable peer refusal in the worker detail', async () => {
		const error = 'Worker laptop refused https://alias.example because it does not advertise that address. Add Advertised addresses or set CLUSTER_ADVERTISE_URL.';
		peerFailure(error, 'endpoint_not_advertised');
		await model.loadStatus();
		show('member:laptop');
		expect(screen.getByText(error).closest('.st-banner')).not.toBeNull();
	});

	it.each([
		['an offline worker', 'PeerConnectFailed: ConnectError: [Errno 113] No route to host'],
		['a stalled sync', 'Sync with this worker is stalled: 3 changes are not arriving.']
	])('shows no banner for %s', async (_case, error) => {
		peerFailure(error, null);
		await model.loadStatus();
		const { container } = show('member:laptop');
		expect(screen.queryByText(error)).toBeNull();
		expect(container.querySelector('.st-banner')).toBeNull();
	});

	it('lists only requests that still need a decision', async () => {
		const decided = (n: string, extra: Partial<WorkerDeviceConfirmation>): WorkerDeviceConfirmation => ({
			...request,
			device_id: `dev-${n}`,
			paired_client_id: `pc-${n}`,
			device_name: `Phone ${n}`,
			...extra
		});
		confirmations = [
			decided('pending', {}),
			decided('approved', { confirmation: 'approved' }),
			decided('denied', { confirmation: 'denied' }),
			decided('revoked', { confirmation: 'approved', revoked_at: '2026-10-01T00:00:00Z' }),
			decided('expired', { api_key_expires_at: '2020-01-01T00:00:00Z' }),
			decided('silent', { browser_sign_in: undefined })
		];
		await model.requests.refresh();
		show();
		expect(screen.getByRole('button', { name: /Phone pending/ }).textContent).toContain('Wants to sign in, code K7M-4PX');
		for (const n of ['approved', 'denied', 'revoked', 'expired', 'silent']) {
			expect(screen.queryByRole('button', { name: new RegExp(`Phone ${n}`) })).toBeNull();
		}
		// A decided item still opens by id (e.g. right after approving it).
		cleanup();
		show('req:dev-approved:pc-approved');
		expect(screen.getAllByText('Approved').length).toBeGreaterThan(0);
	});

	it.each([
		['Safari on iPhone', 'browser', 'Allow', 'Codes match?', true], ['Safari on iPhone', 'browser', 'Deny', 'Deny it?', false],
		['Pixel 9 Pro', 'android', 'Allow', 'Same on the phone?', true], ['Pixel 9 Pro', 'android', 'Deny', 'Deny it?', false]
	] as const)(
		'shows a waiting %s (%s) with its code and %ss it only after a second step (#2264)',
		async (device_name, platform, label, question, approved) => {
			confirmations = [{ ...request, device_name, platform }];
			await model.requests.refresh();
			show('req:dev-a:pc-a');
			expect(screen.getAllByText('Wants to sign in, code K7M-4PX').length).toBeGreaterThan(0);
			expect(screen.getByText('K7M-4PX')).toBeTruthy();
			expect(screen.getAllByText('203.0.113.7').length).toBeGreaterThan(0);
			// A phone app from before the code shows this instead.
			expect(screen.queryAllByText('dv_7f3a91c2e4').length > 0).toBe(platform !== 'browser');
			await fireEvent.click(screen.getByRole('button', { name: label }));
			expect(api.post).not.toHaveBeenCalled();
			expect(screen.getByText(question)).toBeTruthy();
			await fireEvent.click(screen.getByRole('button', { name: label }));
			expect(api.post).toHaveBeenCalledWith('/mobile/hub/devices/dev-a/confirmation', {
				paired_client_id: 'pc-a', mobile_record_id: 'k-a', match_code: 'K7M-4PX', approved
			});
		}
	);

	it.each(['browser', 'android'])('offers no Allow for a %s without a code', async (platform) => {
		confirmations = [{ ...request, platform, browser_sign_in: undefined }];
		await model.requests.refresh();
		show('req:dev-a:pc-a');
		expect(screen.getAllByText('Request ended').length).toBeGreaterThan(0);
		expect(screen.queryByRole('button', { name: 'Allow' })).toBeNull();
		expect(screen.getByRole('button', { name: 'Deny' })).toBeTruthy();
	});

	it('revokes a worker and offers to rotate provider keys', async () => {
		api.delete.mockResolvedValue({
			device_id: 'laptop',
			generation: 2,
			key_version: 2,
			rotate_provider_keys_recommended: true
		});
		show('member:laptop');
		await fireEvent.click(screen.getByRole('button', { name: 'Revoke' }));
		expect(api.delete).not.toHaveBeenCalled();
		await fireEvent.click(screen.getByRole('button', { name: 'Revoke' }));
		await vi.waitFor(() => expect(api.delete).toHaveBeenCalledWith('/network/members/laptop'));
		expect(banner.mock.calls[0][1].action.label).toBe('Open providers');
		await vi.waitFor(() => expect(settingsNav.selectedItem('devices')).toBeNull());
	});

	it('Add device makes a pairing code item and shows the code', async () => {
		api.post.mockResolvedValue({
			grant: {
				id: 'g',
				purpose: 'network:join',
				expires_at: new Date(Date.now() + 600_000).toISOString(),
				endpoint_url: 'http://10.0.0.5:8000'
			},
			code: 'X',
			display_code: 'K3X9-P2MQ',
			pairing_url: null,
			qr_svg: '<svg></svg>',
			join: {
				url: 'shuffle://network/join?x',
				endpoint: 'http://10.0.0.5:8000',
				code: 'K3X9-P2MQ',
				fingerprint,
				device_name: 'Desk'
			}
		});
		show();
		await fireEvent.click(screen.getByRole('button', { name: 'Add device' }));
		expect(await screen.findByText('K3X9-P2MQ')).toBeTruthy();
		expect(screen.getByRole('button', { name: 'Copy invite link' })).toBeTruthy();
		expect(screen.getByLabelText('Worker invite QR code')).toBeTruthy();
		expect(screen.getByText('Pairing codes')).toBeTruthy();
	});

	it.each([false, true])('recovers an unfinished transfer with explicit wake choice %s', async (releaseWakes) => {
		status.handoff_transfers = { pending: [{ token: 'transfer-1', session_id: 'chat-1', title: 'Moved chat',
			source: 'Offline worker', can_abandon: true, reason: 'source_offline' }], history: [] };
		await model.loadStatus();
		api.post.mockImplementation(async () => {
			status.handoff_transfers = { pending: [], history: [{ session_id: 'chat-1', title: 'Moved chat',
				reason: releaseWakes ? 'owner_resumed_wakes' : 'owner_discarded_wakes' }] };
			return { session_id: 'chat-1', released_wakes: Number(releaseWakes) };
		});
		show('self', 'Network');
		expect(screen.getByText('Unfinished chat transfers')).toBeTruthy();
		const checkbox = screen.getByRole('checkbox', { name: 'Resume remaining wake-ups' });
		expect((checkbox as HTMLInputElement).checked).toBe(false);
		if (releaseWakes) await fireEvent.click(checkbox);
		await fireEvent.click(screen.getByRole('button', { name: 'Abandon transfer' }));
		expect(api.post).not.toHaveBeenCalled();
		expect(screen.getByText(releaseWakes ? 'Earlier messages may be missing. Resume remaining wake-ups anyway?' : 'Keep this chat here and discard its paused wake-ups?')).toBeTruthy();
		await fireEvent.click(screen.getByRole('button', { name: 'Abandon transfer' }));
		await vi.waitFor(() => expect(api.post).toHaveBeenCalledWith('/network/handoff-transfers/transfer-1/abandon', { release_wakes: releaseWakes }));
		expect(await screen.findByText('Recovered chat transfers')).toBeTruthy();
	});

	it('shows a waiting transfer without an abandon action before the threshold', async () => {
		status.handoff_transfers = { pending: [{ token: 'early', session_id: 'chat', title: 'Waiting chat',
			source: 'Worker', can_abandon: false, reason: 'source_offline' }], history: [] };
		await model.loadStatus();
		show('self', 'Network');
		expect(screen.getByText('Recovery available after five minutes offline')).toBeTruthy();
		expect(screen.queryByRole('button', { name: 'Abandon transfer' })).toBeNull();
	});

	it('joins another network only after "Leave Home?"', async () => {
		api.post.mockResolvedValue({ join_id: 'j', status: 'approved', inviter: {}, your_fingerprint: 'x' });
		show('self', 'Network');
		expect(screen.getByText('2 workers, direct sync')).toBeTruthy();
		await fireEvent.input(screen.getByRole('textbox', { name: 'Invite link or code' }), {
			target: { value: 'shuffle://network/join?endpoint=http%3A%2F%2F10.0.0.9%3A8000&code=ABCD-EFGH-JKLM' }
		});
		await fireEvent.click(screen.getByRole('button', { name: 'Join' }));
		expect(api.post).not.toHaveBeenCalled();
		expect(screen.getByText('Leave Home?')).toBeTruthy();
		await fireEvent.click(screen.getByRole('button', { name: 'Leave and join' }));
		await vi.waitFor(() =>
			expect(api.post).toHaveBeenCalledWith('/network/enroll', expect.objectContaining({ replace: true }))
		);
	});

	it('keeps separate settings on a worker without a network', async () => {
		status = {
			device: { device_id: 'self', fingerprint },
			enrolled: false,
			platform: 'linux',
			version: '1.0',
			instance_id: 'self',
			enrollment: null
		};
		await model.loadStatus();
		api.post.mockResolvedValue({ network: { name: null } });
		show('self', 'Network');
		await fireEvent.click(screen.getByRole('button', { name: 'Keep separate settings' }));
		expect(api.post).toHaveBeenCalledWith('/network/create', {});
	});

	it('saves additional public URLs without depending on LAN-direct', async () => {
		api.put.mockImplementation(async (_path: string, body: { addresses: string[] }) => ({ ...body, advertised: body.addresses }));
		show('self', 'Network');
		const field = await screen.findByRole('textbox', { name: 'Advertised addresses' });
		await fireEvent.focus(field);
		await fireEvent.input(field, { target: { value: 'https://proxy.example, https://other.example' } });
		await fireEvent.blur(field);
		await vi.waitFor(() => expect(api.put).toHaveBeenCalledWith('/network/advertised-addresses', {
			addresses: ['https://proxy.example', 'https://other.example']
		}));
	});

	it('marks a desktop always on for watches, then goes back to its default', async () => {
		api.put.mockImplementation(async (_path: string, body: { always_on: boolean | null }) => ({
			...availability,
			always_on: body.always_on ?? !availability.desktop,
			always_on_override: body.always_on
		}));
		show('self', 'Overview');
		const toggle = await screen.findByRole('switch', { name: /Always on/ });
		expect(toggle.getAttribute('aria-checked')).toBe('false');
		expect(screen.getByText('Default for a desktop')).toBeTruthy();
		expect(screen.queryByRole('button', { name: 'Use default' })).toBeNull();
		await fireEvent.click(toggle);
		expect(api.put).toHaveBeenCalledWith('/settings/worker-availability', { always_on: true });
		await vi.waitFor(() => expect(screen.getByText('Set by you')).toBeTruthy());
		expect(screen.getByRole('switch', { name: /Always on/ }).getAttribute('aria-checked')).toBe('true');
		await fireEvent.click(screen.getByRole('button', { name: 'Use default' }));
		expect(api.put).toHaveBeenLastCalledWith('/settings/worker-availability', { always_on: null });
		await vi.waitFor(() => expect(screen.getByText('Default for a desktop')).toBeTruthy());
		expect(screen.getByRole('switch', { name: /Always on/ }).getAttribute('aria-checked')).toBe('false');
	});

	it('refreshes the existing local stays-on row after applying availability to all workers', async () => {
		availability = { worker_id: 'self', desktop: false, always_on: true, always_on_override: null };
		api.post.mockImplementation(async (path: string, body: { action: { always_on: boolean } }) => {
			expect(path).toBe('/settings/worker-settings/action');
			availability = { ...availability, always_on: body.action.always_on, always_on_override: body.action.always_on };
			return { request_id: 'request', workers: [{ device_id: 'self', device_name: 'Desk', outcome: 'accepted', reason: 'saved', status: null }] };
		});
		show('self', 'Overview');
		expect((await screen.findByRole('switch', { name: /Always on/ })).getAttribute('aria-checked')).toBe('true');
		await vi.waitFor(() => expect(screen.getByRole('combobox', { name: 'All workers action' }).hasAttribute('disabled')).toBe(false));
		await fireEvent.change(screen.getByRole('combobox', { name: 'All workers action' }), { target: { value: 'off' } });
		await fireEvent.click(screen.getByRole('button', { name: 'Apply…' }));
		await fireEvent.click(screen.getByRole('button', { name: 'Apply to all workers' }));
		await vi.waitFor(() => expect(screen.getByRole('switch', { name: /Always on/ }).getAttribute('aria-checked')).toBe('false'));
		expect(screen.getByText('Set by you')).toBeTruthy();
		expect(api.post).toHaveBeenCalledWith('/settings/worker-settings/action', {
			target: 'all', action: { operation: 'always-on', always_on: false }
		});
	});

	it('flips the always-on switch back when the save is refused', async () => {
		availability = { worker_id: 'self', desktop: false, always_on: true, always_on_override: null };
		api.put.mockRejectedValue(new Error('Admin required'));
		show('self', 'Overview');
		const toggle = await screen.findByRole('switch', { name: /Always on/ });
		expect(screen.getByText('Default for a server')).toBeTruthy();
		await fireEvent.click(toggle);
		expect((await screen.findByRole('alert')).textContent).toBe('Admin required');
		expect(screen.getByRole('switch', { name: /Always on/ }).getAttribute('aria-checked')).toBe('true');
	});

	it('shows the remote access address to open in a paired browser (#2264)', async () => {
		connection = {
			signed_in: true, profile_ready: true, status: 'connected', url: 'https://shuffle-demo.example.com',
			code: null, qr_svg: null, error: null, refusal: null
		};
		await model.account.refresh();
		show('account');
		expect(screen.getByText('https://shuffle-demo.example.com')).toBeTruthy();
		expect(screen.getByText('One approval each')).toBeTruthy();
	});

	it('does not claim an account sign-in for a browser that used the owner password (#2264)', async () => {
		// What /auth/status reports for a LAN password session (test_owner_login.py).
		authStatus.auth_mode = 'account';
		show('account');
		const row = screen.getByText('This browser').closest('.st-row') as HTMLElement;
		expect(row.textContent).toMatch(/Signed in\s*$/);
		expect(screen.queryByText(/through the account/)).toBeNull();
		expect(screen.getByRole('button', { name: 'Sign out browser' })).toBeTruthy();
	});

	it('shows the tunnel limit refusal with a Cloud link', async () => {
		const message = 'Remote access is off: this account already uses its one remote connection.';
		connection = {
			signed_in: true,
			profile_ready: false,
			status: 'limited',
			code: null,
			qr_svg: null,
			error: message,
			refusal: { code: 'tunnel_limit', limit: 1, used: 1, licensed: false, message }
		};
		await model.account.refresh();
		show('account');
		const alert = screen.getAllByRole('alert').find((a) => a.textContent?.includes('1 of 1 remote connection in use'));
		expect(alert).toBeTruthy();
		expect(screen.getAllByText(new RegExp(message.replace(/[.:]/g, '.'))).length).toBe(1);
		const banner = alert!.closest('.st-banner') as HTMLElement;
		await fireEvent.click(within(banner).getByRole('button', { name: 'Open Cloud' }));
		expect(settingsNav.category).toBe('cloud');
	});
});
