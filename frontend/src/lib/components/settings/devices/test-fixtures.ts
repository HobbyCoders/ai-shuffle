/** Device fixtures shared by the Devices collection and model tests. */
import type { Install } from '$lib/api/installs';
import type { PairedClient } from '$lib/api/pairing';
import type { NetworkMember, NetworkStatus } from '$lib/api/network';

export const fingerprint = 'abcd-'.repeat(7) + 'abcd';
export const member = (device_id: string, extra: Partial<NetworkMember> = {}): NetworkMember => ({
	device_id,
	name: 'Laptop',
	kind: 'worker',
	platform: 'macos',
	status: 'active',
	generation: 1,
	is_self: false,
	fingerprint,
	added_by: 'self',
	created_at: null,
	last_seen: '2026-09-01T10:00:00Z',
	endpoints: [],
	capabilities: {},
	version: '1.0',
	online: true,
	legacy_instance_id: null,
	...extra
});
export const install = (id: string, extra: Partial<Install> = {}): Install => ({
	id,
	device_name: 'Shared worker',
	base_url: null,
	platform: 'linux',
	version: '1.0',
	capabilities: {},
	last_seen: null,
	online: true,
	approved: true,
	...extra
});
export const client = (id: string, extra: Partial<PairedClient> = {}): PairedClient => ({
	id,
	device_id: id,
	device_name: 'My phone',
	platform: 'android',
	client_type: 'mobile',
	scopes: ['controller'],
	session_expires_at: null,
	paired_at: '2026-09-01T10:00:00Z',
	last_seen: null,
	revoked_at: null,
	created_at: '',
	updated_at: '',
	...extra
});
export const enrolled = (extra: Partial<NetworkStatus> = {}): NetworkStatus => ({
	device: { device_id: 'self', fingerprint },
	enrolled: true,
	platform: 'linux',
	version: '1.0',
	instance_id: 'self',
	network: {
		network_id: 'n',
		name: 'Home',
		device_id: 'self',
		fingerprint,
		founder_device_id: 'self',
		generation: 1,
		key_version: 1,
		bootstrap_state: 'ready',
		member_count: 2
	},
	members: [member('self', { name: 'Desk', is_self: true, platform: 'linux' }), member('laptop')],
	pending_joins: [],
	hub: { linked: false },
	...extra
});
