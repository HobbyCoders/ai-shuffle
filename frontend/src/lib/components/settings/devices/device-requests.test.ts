/**
 * Approval requests, ported from WorkerDeviceConfirmations.test.ts. The
 * component-level confirm steps (Allow > "Same on the phone?" > Allow) are
 * covered in DevicesCollection.test.ts.
 */
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import type { Writable } from 'svelte/store';
import type { WorkerDeviceConfirmation } from '$lib/api/worker-device-confirmations';

const api = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn() }));
vi.mock('$lib/api/client', () => ({ api, getErrorMessage: (e: Error) => e.message }));
vi.mock('$lib/stores/auth.svelte', async () => {
	const { writable } = await import('svelte/store');
	return { isAdmin: writable(true) };
});
import { isAdmin } from '$lib/stores/auth.svelte';
import { DeviceRequests, isPendingRequest, requestStatusText } from './device-requests.svelte';

let devices: WorkerDeviceConfirmation[];
const device = (extra: Partial<WorkerDeviceConfirmation> = {}): WorkerDeviceConfirmation => ({
	device_id: 'device/a',
	hub_device_id: 'phone-origin-id',
	paired_client_id: 'paired-a',
	mobile_record_id: 'key-a',
	device_name: 'My phone',
	platform: 'android',
	confirmation: 'pending',
	revoked_at: null,
	api_key_expires_at: '2099-01-01T00:00:00Z',
	browser_sign_in: {
		match_code: 'K7M-4PX', client_ip: '203.0.113.7',
		created_at: '2099-01-01T00:00:00Z', expires_at: '2099-01-01T00:15:00Z'
	},
	...extra
});
let requests: DeviceRequests;

beforeEach(() => {
	vi.resetAllMocks();
	(isAdmin as unknown as Writable<boolean>).set(true);
	devices = [device()];
	api.get.mockImplementation(async () => devices.map((d) => ({ ...d })));
	api.post.mockImplementation(async (_path, body) => {
		devices[0].confirmation = body.approved ? 'approved' : 'denied';
		return { confirmation: devices[0].confirmation };
	});
	requests = new DeviceRequests();
});
afterEach(() => {
	requests.reset();
	vi.useRealTimers();
});

async function loaded() {
	requests.start();
	await vi.waitFor(() => expect(requests.loaded).toBe(true));
}

it('reads without caching and approves only with the observed enrollment ids', async () => {
	await loaded();
	expect(api.get).toHaveBeenCalledWith('/mobile/hub/devices/confirmations', { cache: 'no-store' });
	expect(requestStatusText(requests.devices[0])).toBe('Wants to sign in, code K7M-4PX');
	expect(requests.pendingCount).toBe(1);
	await requests.decide();
	expect(api.post).not.toHaveBeenCalled();
	requests.arm(requests.devices[0], true);
	await requests.decide();
	expect(api.post).toHaveBeenCalledExactlyOnceWith('/mobile/hub/devices/device%2Fa/confirmation', {
		paired_client_id: 'paired-a',
		mobile_record_id: 'key-a',
		match_code: 'K7M-4PX',
		approved: true
	});
	expect(requests.notice).toContain('Open this worker again on the phone');
	expect(requestStatusText(requests.devices[0])).toBe('Approved');
	expect(requests.pendingCount).toBe(0);
});

it('cancelling grants nothing', async () => {
	await loaded();
	requests.arm(requests.devices[0], true);
	requests.disarm();
	await requests.decide();
	expect(api.post).not.toHaveBeenCalled();
});

it('denies, and a denied identity is no longer pending', async () => {
	await loaded();
	requests.arm(requests.devices[0], false);
	await requests.decide();
	expect(api.post).toHaveBeenCalledWith(expect.any(String), expect.objectContaining({ approved: false }));
	expect(requestStatusText(requests.devices[0])).toBe('Denied');
	expect(isPendingRequest(requests.devices[0])).toBe(false);
});

it('never counts revoked or expired credentials as pending', () => {
	expect(isPendingRequest(device({ api_key_expires_at: '2020-01-01T00:00:00Z' }))).toBe(false);
	expect(isPendingRequest(device({ revoked_at: '2026-01-01T00:00:00Z' }))).toBe(false);
	expect(requestStatusText(device({ revoked_at: '2026-01-01T00:00:00Z' }))).toBe('Revoked');
});

it('a phone that stopped asking is no request any more', () => {
	const stopped = device({ browser_sign_in: undefined });
	expect(isPendingRequest(stopped)).toBe(false);
	expect(requestStatusText(stopped)).toBe('Request ended');
});

it('keeps a refusal visible, blocks decisions, and clears on an explicit refresh', async () => {
	api.post.mockRejectedValue(new Error('Device authorization changed'));
	await loaded();
	requests.arm(requests.devices[0], true);
	await requests.decide();
	expect(requests.error).toBe('Device authorization changed');
	expect(requests.devices[0].confirmation).toBe('pending');
	requests.arm(requests.devices[0], true);
	await requests.decide();
	expect(api.post).toHaveBeenCalledOnce();
	await requests.refresh();
	expect(requests.error).toBe('');
});

it('disarms when a refresh shows a replaced credential', async () => {
	await loaded();
	requests.arm(requests.devices[0], true);
	devices = [device({ mobile_record_id: 'replacement-key' })];
	await requests.refresh();
	expect(requests.armed).toBeNull();
	await requests.decide();
	expect(api.post).not.toHaveBeenCalled();
});

it('disarms when the phone asks again with another code', async () => {
	await loaded();
	requests.arm(requests.devices[0], true);
	const sign_in = device().browser_sign_in!;
	// The same request, asked again: still the one on screen.
	devices = [device({ browser_sign_in: { ...sign_in, expires_at: '2099-01-01T00:20:00Z' } })];
	await requests.refresh();
	expect(requests.isArmed(requests.devices[0], true)).toBe(true);
	devices = [device({ browser_sign_in: { ...sign_in, match_code: 'ABC-234' } })];
	await requests.refresh();
	expect(requests.armed).toBeNull();
});

it('shows the current request when the one on screen ended or changed', async () => {
	await loaded();
	requests.arm(requests.devices[0], true);
	devices = [device({ browser_sign_in: { ...device().browser_sign_in!, match_code: 'ABC-234' } })];
	api.post.mockRejectedValue(Object.assign(new Error('This request has ended or changed.'), { status: 409 }));
	await requests.decide();
	expect(requests.notice).toBe('This request has ended or changed.');
	expect(requests.error).toBe('');
	expect(requests.devices[0].browser_sign_in?.match_code).toBe('ABC-234');
	expect(requests.devices[0].confirmation).toBe('pending');
	// Another look and another decision, never a repeat of the old one.
	await requests.decide();
	expect(api.post).toHaveBeenCalledOnce();
});

it('a request whose time is up is not offered for approval', () => {
	const over = device({ browser_sign_in: { ...device().browser_sign_in!, expires_at: '2020-01-01T00:00:00Z' } });
	expect(isPendingRequest(over)).toBe(false);
	expect(isPendingRequest({ ...over, confirmation: 'approved' })).toBe(false);
});

it('does not read decisions for an unapproved viewer', async () => {
	(isAdmin as unknown as Writable<boolean>).set(false);
	requests.start();
	await Promise.resolve();
	expect(api.get).not.toHaveBeenCalled();
});
