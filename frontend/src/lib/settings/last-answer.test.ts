/**
 * The rules every Settings page relies on when it opens with its last answer:
 * one account on one worker, nothing after sign-out, never an answer asked for
 * before an edit, and "Refreshing" only while the kept answer stands in.
 */
import { beforeEach, describe, expect, it, vi } from 'vitest';

const session = vi.hoisted(() => ({
	status: null as Record<string, unknown> | null,
	listeners: [] as (() => void)[],
	origin: 'https://one.example'
}));
vi.mock('$lib/stores/auth.svelte', async () => ({
	isAdmin: (await import('svelte/store')).writable(true),
	auth: {
		get current() {
			return { status: session.status };
		},
		subscribe: (run: () => void) => {
			session.listeners.push(run);
			run();
			return () => {};
		}
	}
}));
vi.mock('$lib/api/runtime', async (original) => ({
	...(await original<typeof import('$lib/api/runtime')>()),
	apiUrl: (path: string) => session.origin + path
}));

import { isRefreshing, LastAnswer, onAccountLeave } from './last-answer.svelte';

const owner = { authenticated: true, preference_identity: 'owner', is_admin: true };

function signIn(status: Record<string, unknown> | null) {
	session.status = status;
	for (const run of session.listeners) run();
}

function deferred<T>() {
	let resolve!: (value: T) => void;
	let reject!: (error: unknown) => void;
	const promise = new Promise<T>((yes, no) => ([resolve, reject] = [yes, no]));
	return { promise, resolve, reject };
}

/** What a new visit to the page opens with. */
const visit = () => new LastAnswer<string>('mcp').open();

beforeEach(() => {
	session.origin = 'https://one.example';
	signIn(null);
	signIn(owner);
});

describe('LastAnswer', () => {
	it('opens the next visit with the last answer and says it is refreshing until the fresh one lands', async () => {
		const first = new LastAnswer<string>('mcp');
		expect(first.open()).toBeUndefined();
		await first.read(async () => 'one');
		const next = new LastAnswer<string>('mcp');
		expect(next.open()).toBe('one');
		const answer = deferred<string>();
		const read = next.read(() => answer.promise);
		expect(isRefreshing('mcp')).toBe(true);
		answer.resolve('two');
		expect(await read).toBe('two');
		expect(isRefreshing('mcp')).toBe(false);
		expect(visit()).toBe('two');
	});

	it('does not say refreshing for a first load or a later poll of the same visit', async () => {
		const page = new LastAnswer<string>('mcp');
		page.open();
		for (const text of ['one', 'two']) {
			const answer = deferred<string>();
			const read = page.read(() => answer.promise);
			expect(isRefreshing('mcp')).toBe(false);
			answer.resolve(text);
			await read;
		}
	});

	it.each([
		['sign-out', () => signIn(null)],
		['another account', () => signIn({ ...owner, preference_identity: 'guest' })],
		['a change of rights', () => signIn({ ...owner, is_admin: false })],
		['another worker', () => (session.origin = 'https://two.example')]
	])('forgets everything on %s, and drops an answer still on its way', async (_name, leave) => {
		const page = new LastAnswer<string>('mcp');
		await page.read(async () => 'one');
		const answer = deferred<string>();
		const read = page.read(() => answer.promise);
		leave();
		expect(visit()).toBeUndefined();
		answer.resolve('two');
		expect(await read).toBeUndefined();
		expect(visit()).toBeUndefined();
		signIn(null);
		session.origin = 'https://one.example';
		signIn(owner);
		expect(visit()).toBeUndefined();
	});

	it('tells a store that outlives its page when the account leaves', () => {
		const forget = vi.fn();
		onAccountLeave(forget);
		signIn(owner);
		expect(forget).not.toHaveBeenCalled();
		signIn(null);
		expect(forget).toHaveBeenCalledOnce();
	});

	it('asks again when an edit was saved while it was reading, also from another visit', async () => {
		const page = new LastAnswer<string>('mcp');
		const stale = deferred<string>();
		const ask = vi.fn().mockReturnValueOnce(stale.promise).mockResolvedValueOnce('after the edit');
		const read = page.read(ask);
		new LastAnswer<string>('mcp').edited('edited');
		expect(visit()).toBe('edited');
		stale.resolve('before the edit');
		expect(await read).toBe('after the edit');
		expect(ask).toHaveBeenCalledTimes(2);
		expect(visit()).toBe('after the edit');
	});

	it('keeps the newest answer when two visits overlap', async () => {
		const slow = deferred<string>();
		const read = new LastAnswer<string>('mcp').read(() => slow.promise);
		await new LastAnswer<string>('mcp').read(async () => 'newer');
		slow.resolve('older');
		await read;
		expect(visit()).toBe('newer');
	});

	it('keeps the answer through a failed refresh, and forgets it when access is refused', async () => {
		const page = new LastAnswer<string>('mcp');
		await page.read(async () => 'one');
		await expect(page.read(() => Promise.reject({ status: 500 }))).rejects.toEqual({ status: 500 });
		expect(visit()).toBe('one');
		await expect(page.read(() => Promise.reject({ status: 403 }))).rejects.toEqual({ status: 403 });
		expect(visit()).toBeUndefined();
	});
});
