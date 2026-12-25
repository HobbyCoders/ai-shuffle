/**
 * #707 review: the desktop service worker served `/_app/` cache-first, so
 * SvelteKit's `updated.check()` read a cached `version.json` and never saw a
 * new build. The probe must always reach the network, and `/api/` is not the
 * worker's business at all.
 */
import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { expect, it, vi } from 'vitest';

type FetchListener = (event: { request: Request; respondWith: (r: Promise<Response>) => void }) => void;

function loadWorker() {
	const listeners: Record<string, FetchListener> = {};
	const cacheMatch = vi.fn(async () => new Response('{"version":"cached"}'));
	const caches = { open: vi.fn(async () => ({ match: cacheMatch, put: vi.fn(), add: vi.fn() })), keys: vi.fn(async () => []) };
	const fetch = vi.fn(async () => new Response('{"version":"server"}'));
	const self = {
		location: { origin: 'https://worker.example' },
		addEventListener: (type: string, fn: FetchListener) => { listeners[type] = fn; },
		skipWaiting: vi.fn(), clients: { claim: vi.fn(), matchAll: vi.fn(async () => []) }
	};
	const source = readFileSync(resolve(__dirname, '../../../static/sw.js'), 'utf8');
	new Function('self', 'caches', 'fetch', source)(self, caches, fetch);
	return { listeners, fetch, cacheMatch };
}

/** Send the worker a GET. `answer` stays undefined when it leaves the request to the browser. */
function send(path: string, headers: Record<string, string> = {}) {
	const sw = loadWorker();
	let answer: Promise<Response> | undefined;
	sw.listeners.fetch({ request: new Request(`https://worker.example${path}`, { headers }), respondWith: (r) => { answer = r; } });
	return { ...sw, answer };
}

async function request(path: string, headers?: Record<string, string>) {
	const sw = send(path, headers);
	const body = await (await sw.answer!).text();
	return { ...sw, body };
}

it.each(['/_app/version.json', '/mobile/_app/version.json'])('answers %s from the network only', async (path) => {
	const { body, fetch, cacheMatch } = await request(path);
	expect(body).toBe('{"version":"server"}');
	expect(fetch).toHaveBeenCalledWith(expect.any(Request), { cache: 'no-store' });
	expect(cacheMatch).not.toHaveBeenCalled();
});

it('still serves hashed assets cache-first', async () => {
	const { body, fetch } = await request('/_app/immutable/chunks/abc.js');
	expect(body).toBe('{"version":"cached"}');
	expect(fetch).not.toHaveBeenCalled();
});

// A request the worker fetches itself goes on when the page cancels it: a chat
// search replaced by the next letter kept running on the server.
it.each(['/api/v1/sessions/search/paginated?q=a', '/api/v1/sessions/s1/events?from_seq=0', '/api/v1/files/raw?path=a.png'])(
	'leaves %s to the browser', (path) => {
		const { answer, fetch, cacheMatch } = send(path, { Accept: 'text/html' });
		expect(answer).toBeUndefined();
		expect(fetch).not.toHaveBeenCalled();
		expect(cacheMatch).not.toHaveBeenCalled();
	});

it('still answers pages from the network, and offline from the cache', async () => {
	const page = await request('/', { Accept: 'text/html' });
	expect(page.body).toBe('{"version":"server"}');
	expect(page.fetch).toHaveBeenCalledOnce();

	page.fetch.mockRejectedValueOnce(new TypeError('Failed to fetch'));
	let answer: Promise<Response> | undefined;
	page.listeners.fetch({ request: new Request('https://worker.example/', { headers: { Accept: 'text/html' } }), respondWith: (r) => { answer = r; } });
	expect(await (await answer!).text()).toBe('{"version":"cached"}');
});
