import { afterEach, expect, it, vi } from 'vitest';
import { backgroundActivity } from './background-activity';

const answer = (status: number, body: unknown = {}) =>
	vi.stubGlobal('fetch', vi.fn(async () => new Response(JSON.stringify(body), { status })));

afterEach(() => vi.unstubAllGlobals());

it('reads times and who waits, and nothing from a worker without the endpoint', async () => {
	const times = { a: Date.parse('2026-01-01T00:00:00Z') };
	const activity = { a: '2026-01-01T00:00:00Z', b: 'not a time' };
	answer(200, { activity, waiting: ['a'] });
	expect(await backgroundActivity('s')).toEqual({ times, waiting: new Set(['a']) });
	answer(200, { activity });
	expect(await backgroundActivity('s')).toEqual({ times, waiting: new Set() });
	answer(404);
	expect(await backgroundActivity('s')).toEqual({ times: {}, waiting: new Set() });
});

it('fails on a server error, so the caller keeps its last reading', async () => {
	answer(500);
	await expect(backgroundActivity('s')).rejects.toThrow('500');
});
