import { beforeEach, describe, expect, it, vi } from 'vitest';

const mocks = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn() }));
vi.mock('./client', () => ({ api: { get: mocks.get, post: mocks.post } }));

import { listTeamTemplates, normalizeTeamTemplate } from './teamTemplates';

beforeEach(() => vi.clearAllMocks());

describe('team templates client', () => {
	it('answers [] when the worker has no such endpoint', async () => {
		mocks.get.mockRejectedValue({ status: 404, detail: 'Not Found' });
		await expect(listTeamTemplates()).resolves.toEqual([]);
	});

	it('passes other failures on', async () => {
		mocks.get.mockRejectedValue({ status: 403, detail: 'Owner only' });
		await expect(listTeamTemplates()).rejects.toMatchObject({ status: 403 });
	});

	it('drops unusable entries and fills missing fields', () => {
		expect(normalizeTeamTemplate(null)).toBeNull();
		expect(normalizeTeamTemplate({ id: 't', agents: [{ key: 'k' }, { name: 'no key' }] })).toEqual({
			id: 't',
			name: 't',
			description: '',
			agents: [{ key: 'k', name: 'k', existing_agent_id: null }]
		});
	});
});
