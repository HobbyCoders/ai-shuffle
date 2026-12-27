/** Account sign-in on the page a browser sees at the remote access address (#2264). */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/svelte';

const api = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn() }));
vi.mock('$lib/api/client', () => ({
	api,
	getErrorMessage: (e: { detail?: string }, fallback: string) => e?.detail ?? fallback
}));

import OwnerAccessGate from './OwnerAccessGate.svelte';
import { browserSignIn } from '$lib/stores/browser-sign-in.svelte';

const HUB = 'https://account.example.com';
const REQUEST = 'r'.repeat(43);
const PROOF = 'p'.repeat(43);
const soon = () => new Date(Date.now() + 600_000).toISOString();
const signingIn = { status: 'signing_in', request_id: REQUEST, account_origin: HUB };
const status = {
	password_set: true, setup_allowed: false, required: false, trusted_lan: false,
	login_available: false, account_sign_in: true, desktop_handoff: false, min_length: 12
};
let replies: Record<string, unknown>[];
let tab: { location: { replace: ReturnType<typeof vi.fn> }; close: ReturnType<typeof vi.fn> };

function gate(onDone = vi.fn()) {
	return { onDone, ...render(OwnerAccessGate, { status, authenticated: false, onDone, onRetry: vi.fn() }) };
}
function message(origin: string, data: unknown) {
	window.dispatchEvent(new MessageEvent('message', { origin, data }));
}
const polls = () => api.post.mock.calls.filter(([path]) => path === '/auth/browser/poll').map(([, body]) => body);

beforeEach(() => {
	vi.useFakeTimers({ shouldAdvanceTime: true });
	replies = [{ status: 'none' }];
	tab = { location: { replace: vi.fn() }, close: vi.fn() };
	vi.stubGlobal('open', vi.fn(() => tab));
	api.post.mockImplementation(async (path: string) => {
		if (path.endsWith('/start'))
			return { ...signingIn, authorization_url: `${HUB}/browser/connect?request_id=${REQUEST}`, expires_at: soon() };
		if (path.endsWith('/cancel')) return { status: 'none' };
		return replies.length > 1 ? replies.shift() : replies[0];
	});
});
afterEach(() => {
	cleanup();
	browserSignIn.reset();
	vi.useRealTimers();
	vi.unstubAllGlobals();
	vi.clearAllMocks();
});

async function begin() {
	const view = gate();
	await waitFor(() => expect(polls()).toHaveLength(1));
	replies = [{ ...signingIn, expires_at: soon() }];
	await fireEvent.click(screen.getByRole('button', { name: 'Sign in with HobbyCoders' }));
	await screen.findByRole('heading', { name: 'Sign in on the account page' });
	return view;
}

describe('account sign-in', () => {
	it('goes from the account page to the matching code to signed in', async () => {
		const { onDone } = await begin();
		// Opened by the click itself, then pointed at the account page.
		expect(window.open).toHaveBeenCalledWith('about:blank', '_blank');
		expect(tab.location.replace).toHaveBeenCalledWith(`${HUB}/browser/connect?request_id=${REQUEST}`);

		replies = [{ status: 'waiting', match_code: 'K7M-4PX', browser_name: 'Safari on iPhone', expires_at: soon() }];
		message(HUB, { type: 'shuffle.browser.complete', request_id: REQUEST, completion_secret: PROOF });
		await screen.findByRole('heading', { name: 'Waiting for approval' });
		expect(polls().at(-1)).toEqual({ completion_secret: PROOF });
		expect(screen.getByTestId('match-code').textContent).toBe('K7M-4PX');
		expect(screen.getByText('Safari on iPhone')).toBeTruthy();
		expect(tab.close).toHaveBeenCalled();
		expect(onDone).not.toHaveBeenCalled();

		replies = [{ status: 'signed_in' }];
		await vi.advanceTimersByTimeAsync(3100);
		await waitFor(() => expect(onDone).toHaveBeenCalledOnce());
		expect(polls().at(-1)).toEqual({}); // The proof is sent once.
	});

	it('takes the proof only from the account service and only for its own request', async () => {
		await begin();
		message('https://attacker.example', { type: 'shuffle.browser.complete', request_id: REQUEST, completion_secret: PROOF });
		message(HUB, { type: 'shuffle.browser.complete', request_id: 'x'.repeat(43), completion_secret: PROOF });
		message(HUB, { type: 'shuffle.browser.complete', request_id: REQUEST, completion_secret: 'short' });
		await vi.advanceTimersByTimeAsync(3100);
		expect(polls().every((body) => !('completion_secret' in (body as object)))).toBe(true);
	});

	it('offers a link and a pasted code when the account tab cannot report back', async () => {
		vi.stubGlobal('open', vi.fn(() => null));
		await begin();
		expect(screen.getByRole('link', { name: /Open the account page/ }).getAttribute('href')).toContain(HUB);
		await fireEvent.click(screen.getByRole('button', { name: 'Paste a code instead' }));
		const input = screen.getByLabelText('One-time code from the account page') as HTMLInputElement;
		await fireEvent.input(input, { target: { value: 'nope' } });
		await fireEvent.submit(input.form!);
		expect(screen.getByRole('alert').textContent).toContain('Paste the whole code');
		await fireEvent.input(input, { target: { value: ` ${PROOF} ` } });
		await fireEvent.submit(input.form!);
		await vi.advanceTimersByTimeAsync(10);
		expect(polls().at(-1)).toEqual({ completion_secret: PROOF });
	});

	it('survives the page being unmounted and a reload', async () => {
		const first = await begin();
		first.unmount();
		message(HUB, { type: 'shuffle.browser.complete', request_id: REQUEST, completion_secret: PROOF });
		replies = [{ status: 'waiting', match_code: 'AAA-222', browser_name: 'Browser', expires_at: soon() }];
		await vi.advanceTimersByTimeAsync(10);
		expect(polls().at(-1)).toEqual({ completion_secret: PROOF });
		browserSignIn.reset(); // What a reload forgets; the cookie does not.
		gate();
		await waitFor(() => expect(screen.getByTestId('match-code').textContent).toBe('AAA-222'));
	});

	it.each([
		['denied', 'This browser was not allowed to sign in.'],
		['expired', 'That sign-in ended before it was finished. Start again.']
	])('says when the request was %s and lets the browser start again', async (state, text) => {
		replies = [{ status: 'waiting', match_code: 'AAA-222', browser_name: 'Browser', expires_at: soon() }];
		gate();
		await screen.findByTestId('match-code');
		replies = [{ status: state }];
		await vi.advanceTimersByTimeAsync(3100);
		await waitFor(() => expect(screen.getByRole('alert').textContent).toBe(text));
		const before = polls().length;
		await vi.advanceTimersByTimeAsync(20_000);
		expect(polls()).toHaveLength(before);
		expect((screen.getByRole('button', { name: 'Sign in with HobbyCoders' }) as HTMLButtonElement).disabled).toBe(false);
	});

	it('says why a sign-in ended after the account page and offers a clean start', async () => {
		await begin();
		const detail = 'You signed in, but the account service stopped answering. Start again.';
		replies = [{ status: 'failed', detail }];
		message(HUB, { type: 'shuffle.browser.complete', request_id: REQUEST, completion_secret: PROOF });
		await vi.advanceTimersByTimeAsync(10);
		await waitFor(() => expect(screen.getByRole('alert').textContent).toBe(detail));
		const before = polls().length;
		await vi.advanceTimersByTimeAsync(20_000);
		expect(polls()).toHaveLength(before); // The used proof is never sent again.
		replies = [{ ...signingIn, expires_at: soon() }];
		await fireEvent.click(screen.getByRole('button', { name: 'Sign in with HobbyCoders' }));
		await screen.findByRole('heading', { name: 'Sign in on the account page' });
		expect(screen.queryByRole('alert')).toBeNull();
	});

	it('keeps waiting through an outage and stops on Cancel', async () => {
		replies = [{ status: 'waiting', match_code: 'AAA-222', browser_name: 'Browser', expires_at: soon() }];
		gate();
		await screen.findByTestId('match-code');
		api.post.mockRejectedValueOnce({ status: 503, detail: 'The account service did not answer.' });
		await vi.advanceTimersByTimeAsync(3100);
		await waitFor(() => expect(screen.getByRole('alert').textContent).toContain('did not answer'));
		expect(screen.getByTestId('match-code')).toBeTruthy();
		await vi.advanceTimersByTimeAsync(6100);
		await waitFor(() => expect(screen.queryByRole('alert')).toBeNull());
		await fireEvent.click(screen.getByRole('button', { name: 'Cancel' }));
		expect(api.post).toHaveBeenCalledWith('/auth/browser/cancel', {});
		await screen.findByRole('button', { name: 'Sign in with HobbyCoders' });
	});
});
