/**
 * Request-shape tests for the worker-network API client.
 *
 * The `api` client is mocked: each function must hit the documented path with
 * the documented verb and body. Admission calls carry an empty body (the
 * one-time code or the account is the authorization; nothing is compared)
 * and the join grant MUST be minted with `purpose: 'network:join'`.
 */

import { describe, it, expect, vi, beforeEach } from 'vitest';

const api = vi.hoisted(() => ({
	get: vi.fn(),
	post: vi.fn(),
	put: vi.fn(),
	patch: vi.fn(),
	delete: vi.fn()
}));
vi.mock('./client', () => ({ api }));

import {
	approveJoin,
	createNetworkJoinGrant,
	createRecoveryKey,
	getNetworkStatus,
	rejectJoin,
	renameNetworkMember,
	revokeNetworkMember,
	startEnrollment
} from './network';

beforeEach(() => {
	vi.resetAllMocks();
});

describe('status / members', () => {
	it('GETs the status without caching', async () => {
		api.get.mockResolvedValue({ enrolled: false });
		await getNetworkStatus();
		expect(api.get).toHaveBeenCalledWith('/network/status', { cache: 'no-store' });
	});

	it('PATCHes a rename with a trimmed name and an encoded id', async () => {
		api.patch.mockResolvedValue({ device_id: 'd/1', name: 'Laptop' });
		await renameNetworkMember('d/1', ' Laptop ');
		expect(api.patch).toHaveBeenCalledWith('/network/members/d%2F1', { name: 'Laptop' });
	});

	it('DELETEs a member and passes the rotation advice through', async () => {
		api.delete.mockResolvedValue({ device_id: 'd2', generation: 3, key_version: 2, rotate_provider_keys_recommended: true });
		const result = await revokeNetworkMember('d2');
		expect(api.delete).toHaveBeenCalledWith('/network/members/d2');
		expect(result.rotate_provider_keys_recommended).toBe(true);
	});
});

describe('recovery key', () => {
	it('POSTs to create and returns the one-time key untouched', async () => {
		api.post.mockResolvedValue({ recovery_key: 'A1-AAAAA-BBBBB-CCCCC-DDDDD-EEEEE-F', created_at: 'x', key_version: 1 });
		const created = await createRecoveryKey();
		expect(api.post).toHaveBeenCalledWith('/network/recovery', {});
		expect(created.recovery_key).toBe('A1-AAAAA-BBBBB-CCCCC-DDDDD-EEEEE-F');
	});

});

describe('inviting (this worker is the inviter)', () => {
	it('mints a network:join pairing grant bound to the chosen endpoint', async () => {
		api.post.mockResolvedValue({ code: 'x', join: null });
		await createNetworkJoinGrant('https://10.0.0.5:8000');
		expect(api.post).toHaveBeenCalledWith('/pairing/grants', { purpose: 'network:join', endpoint_url: 'https://10.0.0.5:8000' });
	});

	it('admits a parked join and rejects, both with an empty body', async () => {
		api.post.mockResolvedValue({ status: 'approved' });
		await approveJoin('j 1');
		expect(api.post).toHaveBeenCalledWith('/network/joins/j%201/approve', {});
		await rejectJoin('j1');
		expect(api.post).toHaveBeenLastCalledWith('/network/joins/j1/reject', {});
	});
});

describe('enrolling (this worker joins)', () => {
	it('POSTs a pasted link as { link }', async () => {
		api.post.mockResolvedValue({ join_id: 'j', status: 'pending' });
		await startEnrollment({ link: ' shuffle://network/join?endpoint=x&code=y&fp=z ' });
		expect(api.post).toHaveBeenCalledWith('/network/enroll', { link: 'shuffle://network/join?endpoint=x&code=y&fp=z' });
	});

	it('POSTs the manual triple plus the optional device name', async () => {
		api.post.mockResolvedValue({ join_id: 'j', status: 'pending' });
		await startEnrollment({ endpoint_url: 'https://a:8000 ', code: 'ABCD-EFGH-JKLM', inviter_fingerprint: '1111-2222', device_name: 'Mini' });
		expect(api.post).toHaveBeenCalledWith('/network/enroll', {
			endpoint_url: 'https://a:8000',
			code: 'ABCD-EFGH-JKLM',
			inviter_fingerprint: '1111-2222',
			device_name: 'Mini'
		});
	});
});
