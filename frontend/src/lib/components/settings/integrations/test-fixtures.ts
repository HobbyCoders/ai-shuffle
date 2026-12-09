/** The API user both Integrations test files build on. */
import type { ApiUser } from '$lib/api/apiUsers';

export const user = (over: Partial<ApiUser> = {}): ApiUser => ({
	id: 'u1',
	name: 'Discord Bot',
	username: null,
	description: 'Server bot',
	project_id: 'p1',
	profile_ids: ['a1'],
	is_active: true,
	model: null,
	effort: null,
	created_at: '2026-01-01T00:00:00Z',
	updated_at: '2026-01-01T00:00:00Z',
	last_used_at: null,
	...over
});
