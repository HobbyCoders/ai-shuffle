/**
 * Tests for API client
 */

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { ApiClient, getErrorMessage, isApiError, isRouteMissing, recheckAuthOn401 } from './client';
import { auth } from '$lib/stores/auth.svelte';

describe('ApiClient', () => {
	let client: ApiClient;
	let fetchMock: ReturnType<typeof vi.fn<(...args: Parameters<typeof fetch>) => Promise<any>>>;

	beforeEach(() => {
		client = new ApiClient();
		fetchMock = vi.fn<(...args: Parameters<typeof fetch>) => Promise<any>>();
		global.fetch = (async (...args: Parameters<typeof fetch>) => {
			const response = await fetchMock(...args);
			// Existing lightweight fixtures expose repeatable methods. Real
			// Responses below exercise actual body-consumption semantics.
			if (response instanceof Response) return response;
			return { clone: () => response, ...response };
		}) as typeof fetch;
	});

	afterEach(() => {
		vi.restoreAllMocks();
	});

	describe('get', () => {
		it('should make GET request with correct path', async () => {
			const mockResponse = { data: 'test' };
			fetchMock.mockResolvedValueOnce({
				ok: true,
				json: () => Promise.resolve(mockResponse)
			});

			const result = await client.get('/test');

			expect(fetchMock).toHaveBeenCalledWith('/api/v1/test', {
				method: 'GET',
				headers: { 'Content-Type': 'application/json' },
				redirect: 'error', credentials: 'include',
				body: undefined
			});
			expect(result).toEqual(mockResponse);
		});
	});

	describe('post', () => {
		it('should make POST request with body', async () => {
			const mockResponse = { id: 1 };
			const requestBody = { name: 'test' };

			fetchMock.mockResolvedValueOnce({
				ok: true,
				json: () => Promise.resolve(mockResponse)
			});

			const result = await client.post('/items', requestBody);

			expect(fetchMock).toHaveBeenCalledWith('/api/v1/items', {
				method: 'POST',
				headers: { 'Content-Type': 'application/json' },
				redirect: 'error', credentials: 'include',
				body: JSON.stringify(requestBody)
			});
			expect(result).toEqual(mockResponse);
		});
	});

	describe('delete', () => {
		it('should handle 204 No Content', async () => {
			fetchMock.mockResolvedValueOnce({
				ok: true,
				status: 204
			});

			const result = await client.delete('/items/1');

			expect(result).toBeUndefined();
		});
	});

	describe('structured HTTP error provenance', () => {
		it.each([
			['canonical missing route', 404, '{"detail":"Not Found"}', { detail: 'Not Found' }, 'Not Found', true],
			['missing session', 404, '{"detail":"Session not found: parent-id"}', { detail: 'Session not found: parent-id' }, 'Session not found: parent-id', false],
			['plain text', 404, 'Not Found', null, 'Not Found', false],
			['message field', 404, '{"message":"Not Found"}', { message: 'Not Found' }, 'Not Found', false],
			['error field', 404, '{"error":"Not Found"}', { error: 'Not Found' }, 'Not Found', false],
			['empty body', 404, '', null, "Not found — the requested resource doesn't exist", false],
			['unsupported method', 405, '{"detail":"Method Not Allowed"}', { detail: 'Method Not Allowed' }, 'Method Not Allowed', true],
			['not implemented', 501, '{"detail":"Not Implemented"}', { detail: 'Not Implemented' }, 'Not Implemented', true],
			['server failure', 500, '{"detail":"Not Found"}', { detail: 'Not Found' }, 'Not Found', false],
			['extra message key', 404, '{"detail":"Not Found","message":"domain failure"}', { detail: 'Not Found', message: 'domain failure' }, 'Not Found', false],
			['extra null key', 404, '{"detail":"Not Found","context":null}', { detail: 'Not Found', context: null }, 'Not Found', false],
			['JSON string', 404, '"Not Found"', 'Not Found', "Not found — the requested resource doesn't exist", false],
			['JSON null', 404, 'null', null, "Not found — the requested resource doesn't exist", false],
			['JSON array', 404, '[{"detail":"Not Found"}]', [{ detail: 'Not Found' }], "Not found — the requested resource doesn't exist", false],
		] as const)('%s', async (_name, status, text, body, detail, routeMissing) => {
			fetchMock.mockResolvedValueOnce(new Response(text, { status }));
			const error = await client.get('/sessions/parent-id/live').catch((error: unknown) => error);

			expect(error).toEqual({ detail, status, body });
			expect(isApiError(error)).toBe(true);
			expect(getErrorMessage(error)).toBe(detail);
			expect(isRouteMissing(error)).toBe(routeMissing);
		});

		it('preserves network error identity without inventing HTTP provenance', async () => {
			const failure = new TypeError('Failed to fetch');
			fetchMock.mockRejectedValueOnce(failure);
			const error = await client.get('/sessions/parent-id/live').catch((error: unknown) => error);

			expect(error).toBe(failure);
			expect(getErrorMessage(error)).toBe('Could not reach this worker.');
			expect(isRouteMissing(error)).toBe(false);
		});

		it.each([
			['Chromium', 'Failed to fetch'],
			['Firefox', 'NetworkError when attempting to fetch resource.'],
			['Safari', 'Load failed'],
		])('says that the worker could not be reached (%s)', (_browser, text) => {
			expect(getErrorMessage(new TypeError(text))).toBe('Could not reach this worker.');
		});

		it.each([
			new TypeError('Failed to fetch dynamically imported module: https://w.example/_app/x.js'),
			new TypeError("Cannot read properties of undefined (reading 'id')"),
			new Error('Failed to fetch'),
		])('keeps any other error as it is: %s', (error) => {
			expect(getErrorMessage(error)).toBe(error.message);
		});

		it('preserves provenance on upload errors', async () => {
			const body = { detail: 'Not Found' };
			fetchMock.mockResolvedValueOnce(Response.json(body, { status: 404 }));
			const error = await client.uploadFile('/upload', new File(['test'], 'test.txt')).catch((error: unknown) => error);

			expect(error).toEqual({ detail: 'Not Found', status: 404, body });
			expect(isRouteMissing(error)).toBe(true);
		});
	});

	describe('error handling', () => {
		it('should use status-based message when both json and text fail', async () => {
			fetchMock.mockResolvedValueOnce({
				ok: false,
				status: 500,
				statusText: 'Internal Server Error',
				json: () => Promise.reject(new Error('Invalid JSON')),
				text: () => Promise.reject(new Error('Read failed'))
			});

			await expect(client.get('/error')).rejects.toEqual({
				detail: 'Internal server error — something went wrong on the server',
				status: 500,
				body: null
			});
		});

		it('should flatten a FastAPI validation list into a string detail', async () => {
			// e.g. POST /projects/{id}/git/init with an option-like default_branch.
			fetchMock.mockResolvedValueOnce({
				ok: false,
				status: 422,
				json: () => Promise.resolve({ detail: [
					{ type: 'string_pattern_mismatch', loc: ['body', 'default_branch'], msg: "String should match pattern '^[a-zA-Z0-9_][a-zA-Z0-9._/-]*$'" },
					{ type: 'missing', loc: ['query', 0], msg: 'Field required' }
				] })
			});

			await expect(client.get('/error')).rejects.toEqual({
				detail: "default_branch: String should match pattern '^[a-zA-Z0-9_][a-zA-Z0-9._/-]*$'; Field required",
				status: 422,
				body: { detail: [
					{ type: 'string_pattern_mismatch', loc: ['body', 'default_branch'], msg: "String should match pattern '^[a-zA-Z0-9_][a-zA-Z0-9._/-]*$'" },
					{ type: 'missing', loc: ['query', 0], msg: 'Field required' }
				] }
			});
		});

		it('should show the message of a structured detail and keep its code in body', async () => {
			// e.g. POST /projects/setup to a worker too old to know the action.
			const detail = { error_code: 'unsupported', error: 'Update Studio to set projects up from here' };
			fetchMock.mockResolvedValueOnce({
				ok: false,
				status: 409,
				json: () => Promise.resolve({ detail })
			});

			await expect(client.get('/error')).rejects.toEqual({
				detail: 'Update Studio to set projects up from here',
				status: 409,
				body: { detail }
			});
		});

		// SDK structured `api_error` bodies name the real upstream status and
		// retry hint; they beat the canned per-status strings.
		it.each([
			['explicit detail wins', 502, { type: 'api_error', status: 529, detail: 'Anthropic is overloaded' }, 'Anthropic is overloaded'],
			['message when no detail', 500, { type: 'api_error', message: 'Upstream reset' }, 'Upstream reset'],
			['429 with a retry hint', 500, { type: 'api_error', status: 429, retry_after_seconds: 42 }, 'Rate limited — retry in 42s'],
			['429 without a hint', 429, { type: 'api_error' }, 'Rate limited — too many requests, try again shortly'],
			['upstream status over the HTTP status', 500, { type: 'api_error', status: 503 }, 'API error: HTTP 503'],
			['a malformed status falls back to HTTP', 502, { type: 'api_error', status: '503', retry_after_seconds: '9' }, 'API error: HTTP 502'],
			['untyped 429 with a retry hint', 429, { retry_after_seconds: 7 }, 'Rate limited — retry in 7s'],
			['a structured error object', 400, { error: { code: 'bad_branch' } }, '{"code":"bad_branch"}'],
		])('api_error body: %s', async (_name, status, body, detail) => {
			fetchMock.mockResolvedValueOnce(Response.json(body, { status }));
			await expect(client.get('/error')).rejects.toEqual({ detail, status, body });
		});
	});

	// ── Phase 3.2: global 401 → fresh worker auth check ─────────────────────
	// There is no login page. A 401 re-checks the worker session so the root
	// layout can react to the refreshed auth store; nothing navigates.
	describe('401 interceptor', () => {
		function set401(): void {
			fetchMock.mockResolvedValueOnce({
				ok: false,
				status: 401,
				json: () => Promise.resolve({ detail: 'Authentication required' })
			});
		}

		function setPathname(path: string): void {
			Object.defineProperty(window, 'location', {
				configurable: true,
				value: { pathname: path, assign: vi.fn() }
			});
		}

		const statusCalls = () => fetchMock.mock.calls.filter(([url]) => url === '/api/v1/auth/status');

		beforeEach(() => {
			setPathname('/'); // default: an app page, not setup/pair
		});

		it('records a confirmed unauthenticated session after a fresh worker check', async () => {
			set401();
			fetchMock.mockResolvedValueOnce(Response.json({ authenticated: false }));
			await expect(client.get('/sessions')).rejects.toMatchObject({ status: 401 });
			await recheckAuthOn401();
			expect(auth.current.status?.authenticated).toBe(false);
			expect(window.location.assign).not.toHaveBeenCalled();
			expect(fetchMock).toHaveBeenLastCalledWith('/api/v1/auth/status', expect.objectContaining({
				redirect: 'error', credentials: 'include', cache: 'no-store'
			}));
		});

		it('preserves worker auth on a provider-specific 401 without replaying the operation', async () => {
			fetchMock.mockResolvedValueOnce(Response.json({ detail: 'GitHub CLI not authenticated' }, { status: 401 }));
			fetchMock.mockResolvedValueOnce(Response.json({ authenticated: true }));
			await expect(client.post('/github/create-pr', { title: 'test' })).rejects.toMatchObject({
				status: 401, detail: 'GitHub CLI not authenticated'
			});
			await recheckAuthOn401();
			expect(auth.current.status?.authenticated).toBe(true);
			expect(fetchMock.mock.calls.map(([url]) => url)).toEqual(['/api/v1/github/create-pr', '/api/v1/auth/status']);
		});

		it('ignores a delayed old-cookie 401 after the current cookie becomes authenticated', async () => {
			let finishOld!: (response: Response) => void;
			fetchMock.mockReturnValueOnce(new Promise<Response>((resolve) => { finishOld = resolve; }));
			const oldRequest = client.get('/sessions');
			fetchMock.mockResolvedValueOnce(Response.json({ authenticated: true }));
			await auth.checkAuth(); // A new cookie has already been accepted.
			fetchMock.mockResolvedValueOnce(Response.json({ authenticated: true }));
			const rejected = expect(oldRequest).rejects.toMatchObject({ status: 401 });
			finishOld(Response.json({ detail: 'Expired old session' }, { status: 401 }));
			await rejected;
			await recheckAuthOn401();
			expect(auth.current.status?.authenticated).toBe(true);
		});

		it.each(['503', 'network'])('keeps the prior status and reports the failed fresh check (%s)', async (failure) => {
			// An older anonymous status must not substitute for the failed check.
			fetchMock.mockResolvedValueOnce(Response.json({ authenticated: false }));
			await auth.checkAuth();
			set401();
			if (failure === '503') fetchMock.mockResolvedValueOnce(Response.json({ detail: 'Hub unavailable' }, { status: 503 }));
			else fetchMock.mockRejectedValueOnce(new TypeError('Failed to fetch'));
			await expect(client.get('/sessions')).rejects.toMatchObject({ status: 401 });
			await recheckAuthOn401();
			expect(auth.current.error).toBe('Failed to check auth status');
			expect(window.location.assign).not.toHaveBeenCalled();
		});

		it('deduplicates concurrent HTTP and socket failures into one current auth check', async () => {
			let finishStatus!: (response: Response) => void;
			fetchMock.mockImplementation((url) => url === '/api/v1/auth/status'
				? new Promise<Response>((resolve) => { finishStatus = resolve; })
				: Promise.resolve(Response.json({ detail: 'Expired' }, { status: 401 })));
			await Promise.all([
				expect(client.get('/sessions')).rejects.toMatchObject({ status: 401 }),
				expect(client.get('/projects')).rejects.toMatchObject({ status: 401 })
			]);
			const socketFailure = recheckAuthOn401();
			await vi.waitFor(() => expect(finishStatus).toBeTypeOf('function'));
			expect(statusCalls()).toHaveLength(1);
			finishStatus(Response.json({ authenticated: false }));
			await socketFailure;
			expect(statusCalls()).toHaveLength(1);
			expect(auth.current.status?.authenticated).toBe(false);
		});

		// Give any (erroneously scheduled) dynamic-import re-check a real chance to
		// run before asserting it did NOT fire — otherwise "not called" is trivial.
		async function flush() {
			await new Promise((r) => setTimeout(r, 0));
			await new Promise((r) => setTimeout(r, 0));
		}

		it('does NOT re-check on a 401 from an auth endpoint (/auth/*)', async () => {
			set401();
			await expect(client.get('/auth/status')).rejects.toMatchObject({ status: 401 });
			await flush();
			expect(fetchMock).toHaveBeenCalledTimes(1);
		});

		it('does NOT re-check when already on /setup (loop guard)', async () => {
			setPathname('/setup');
			set401();
			await expect(client.get('/sessions')).rejects.toMatchObject({ status: 401 });
			await flush();
			expect(fetchMock).toHaveBeenCalledTimes(1);
		});

		it('does NOT re-check on a non-401 error from a non-auth endpoint', async () => {
			fetchMock.mockResolvedValueOnce({
				ok: false,
				status: 403,
				json: () => Promise.resolve({ detail: 'Forbidden' })
			});
			await expect(client.get('/sessions')).rejects.toMatchObject({ status: 403 });
			await flush();
			expect(fetchMock).toHaveBeenCalledTimes(1);
		});
	});
	describe('getShared (VITE_PERF_STARTUP_DEDUPE)', () => {
		const json = (body: unknown, status = 200) =>
			new Response(JSON.stringify(body), { status, headers: { 'content-type': 'application/json' } });
		afterEach(() => vi.unstubAllEnvs());

		it('lets concurrent callers await one request and gives each its own copy', async () => {
			let release!: (r: Response) => void;
			fetchMock.mockImplementationOnce(() => new Promise<Response>(r => { release = r; }));
			const a = client.getShared<{ items: string[] }>('/shared/a');
			const b = client.getShared<{ items: string[] }>('/shared/a');
			release(json({ items: ['x'] }));
			const [ra, rb] = await Promise.all([a, b]);
			expect(fetchMock).toHaveBeenCalledTimes(1);
			ra.items.push('mutated');
			expect(rb.items).toEqual(['x']);
		});

		it('never answers a caller that asks after a write with a read sent before it', async () => {
			fetchMock.mockImplementation(async () => json({ ok: true }));
			await client.getShared('/shared/d', { maxAgeMs: 60_000 });
			await client.post('/elsewhere', {});
			await client.getShared('/shared/d', { maxAgeMs: 60_000 });
			expect(fetchMock.mock.calls.filter(([url]) => String(url).endsWith('/shared/d'))).toHaveLength(2);
		});

		it('does not share a failure with the next caller', async () => {
			fetchMock.mockResolvedValueOnce(json({ detail: 'boom' }, 500)).mockResolvedValueOnce(json({ ok: true }));
			await expect(client.getShared('/shared/e', { maxAgeMs: 60_000 })).rejects.toBeTruthy();
			await expect(client.getShared('/shared/e', { maxAgeMs: 60_000 })).resolves.toEqual({ ok: true });
			expect(fetchMock).toHaveBeenCalledTimes(2);
		});

		it('aborting drops only that caller\'s wait', async () => {
			let release!: (r: Response) => void;
			fetchMock.mockImplementationOnce(() => new Promise<Response>(r => { release = r; }));
			const controller = new AbortController();
			const aborted = client.getShared('/shared/f', { signal: controller.signal });
			const kept = client.getShared('/shared/f');
			controller.abort();
			await expect(aborted).rejects.toMatchObject({ name: 'AbortError' });
			release(json({ v: 2 }));
			await expect(kept).resolves.toEqual({ v: 2 });
			expect(fetchMock).toHaveBeenCalledTimes(1);
		});
	});
});
