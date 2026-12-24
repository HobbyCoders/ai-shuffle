/**
 * Claude resets (Settings > Usage, the Claude subscription's section):
 * loading, the banked grants (weekly, 5-hour, full, Fable) and the 5-hour
 * reset behind an inline confirm that names the account, the idempotency key
 * reused on retry, the worker's sign-in message on 409, and the re-read after
 * a claim. A sign-in switch is covered in pages/usage/ProviderUsageList.test.ts.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, waitFor } from '@testing-library/svelte';
import type { ClaudeResetsResponse, ClaudeWeeklyGrant } from '$lib/api/claude-resets';

const mocks = vi.hoisted(() => ({
	get: vi.fn(),
	weekly: vi.fn(),
	session: vi.fn(),
	loadUsage: vi.fn(),
	randomUUID: vi.fn(),
	cli: { signed_in: true, email: 'owner@example.com', org_name: null, plan: 'max' }
}));

vi.mock('$lib/api/claude-resets', () => ({
	getClaudeResets: mocks.get,
	claimClaudeWeeklyReset: mocks.weekly,
	claimClaudeSessionReset: mocks.session
}));
vi.mock('$lib/stores/providers.svelte', () => ({
	providers: { current: { usage: null, claude: { cli: mocks.cli } }, loadUsage: mocks.loadUsage }
}));
vi.mock('./loop-guard.svelte', () => ({
	LoopGuard: class {
		status = null;
		load = async () => {};
	}
}));

import ClaudeUsage from '../pages/usage/ClaudeUsage.svelte';
import { ClaudeResets } from './claude-resets.svelte';

function grant(partial: Partial<ClaudeWeeklyGrant> = {}): ClaudeWeeklyGrant {
	return {
		id: 'launch',
		label: 'Launch bonus',
		resets_total: 3,
		resets_left: 2,
		starts_at: null,
		ends_at: '2026-10-30T12:00:00Z',
		clears: ['seven_day'],
		kind: 'weekly',
		gives_back_weekly: false,
		paused: false,
		usable_now: true,
		use_requires_limit: true,
		blocking: [],
		...partial
	};
}

function status(partial: Partial<ClaudeResetsResponse> = {}): ClaudeResetsResponse {
	return {
		weekly: {
			eligible: true,
			ineligible_reason: null,
			at_limit: true,
			exhausted: ['seven_day'],
			grants: [grant()],
			next_grant_id: 'launch',
			weekly_resets_at: null,
			cooldown_until: null
		},
		session: {
			eligible: true,
			ineligible_reason: null,
			available: true,
			next_available_at: null,
			weekly_resets_at: null,
			resets_per_week: 1
		},
		...partial
	};
}

/** The account a list was read for: what the worker sends with it. */
function acct(email: string, org?: string) {
	return { account_email: email, account_org: org ?? `${email}'s Organization`, account_key: `key:${email}:${org ?? ''}` };
}

/** The section, which reads its own resets on open. */
function mount(name?: string) {
	return render(ClaudeUsage, { name });
}

/** The store alone, loaded, for what no button reaches directly. */
async function loaded(): Promise<ClaudeResets> {
	const resets = new ClaudeResets();
	await resets.load();
	return resets;
}

beforeEach(() => {
	const { get, weekly, session, loadUsage, randomUUID } = mocks;
	[get, weekly, session, loadUsage, randomUUID].forEach((mock) => mock.mockReset());
	mocks.cli.signed_in = true;
	mocks.loadUsage.mockResolvedValue(undefined);
	mocks.randomUUID.mockReturnValue('uuid-1');
	vi.stubGlobal('crypto', { randomUUID: mocks.randomUUID });
});

afterEach(() => {
	cleanup();
	vi.unstubAllGlobals();
});

describe('status', () => {
	it('loads on open and shows both reset types', async () => {
		mocks.get.mockResolvedValue(status());
		const { getByText, getAllByRole, getByRole } = mount();
		await waitFor(() => expect(getByText('Launch bonus')).toBeTruthy());
		expect(getByText('5-hour reset')).toBeTruthy();
		expect(getByText('Once a week')).toBeTruthy();
		expect(getByText(/Weekly reset, 2 of 3 left, by/)).toBeTruthy();
		expect(getByText('2 to use')).toBeTruthy();
		expect(getAllByRole('button', { name: 'Use' })).toHaveLength(1);
		expect(getByRole('button', { name: 'Reset' })).toBeTruthy();
		expect(mocks.get).toHaveBeenCalledOnce();
	});

	it('explains why nothing can be used', async () => {
		mocks.get.mockResolvedValue(
			status({
				weekly: { ...status().weekly!, at_limit: false, grants: [grant({ usable_now: false })] },
				session: {
					...status().session!,
					eligible: false,
					ineligible_reason: 'not_at_wall',
					available: false
				}
			})
		);
		const { getByText, queryByRole } = mount();
		await waitFor(() => expect(getByText('Opens at the weekly limit')).toBeTruthy());
		expect(getByText('Opens at the 5-hour limit')).toBeTruthy();
		expect(queryByRole('button', { name: 'Use' })).toBeNull();
		expect(queryByRole('button', { name: 'Reset' })).toBeNull();
	});

	it('shows an account without either program', async () => {
		mocks.get.mockResolvedValue({ weekly: null, session: null });
		const { getByText } = mount();
		await waitFor(() => expect(getByText('No resets on this plan')).toBeTruthy());
	});

	it('shows the sign-in message and retries', async () => {
		mocks.get
			.mockRejectedValueOnce({ status: 409, detail: 'Claude Code’s sign-in has expired. Run a Claude turn.' })
			.mockResolvedValueOnce(status());
		const { getByText, getAllByText, getByRole } = mount();
		await waitFor(() => expect(getByText('Could not load resets')).toBeTruthy());
		expect(getAllByText(/Run a Claude turn/).length).toBeGreaterThan(0);
		await fireEvent.click(getByRole('button', { name: 'Try again' }));
		await waitFor(() => expect(getByText('Launch bonus')).toBeTruthy());
	});

	it('a retry that loads takes the failure out of the live region', async () => {
		mocks.get.mockRejectedValueOnce(new Error('Connection lost')).mockResolvedValueOnce(status());
		const { getByText, getByRole, container } = mount();
		const live = () => container.querySelector('[aria-live="polite"]')?.textContent ?? '';
		await waitFor(() => expect(live()).toBe('Claude resets could not be loaded. Connection lost'));
		await fireEvent.click(getByRole('button', { name: 'Try again' }));
		await waitFor(() => expect(getByText('Launch bonus')).toBeTruthy());
		expect(live()).toBe('');
	});

	it('a second failure with the same message is announced again', async () => {
		mocks.get.mockRejectedValue(new Error('Connection lost'));
		const resets = new ClaudeResets();
		await resets.load();
		const retry = resets.load();
		// Cleared while the retry runs, so the region changes when it fails again.
		expect(resets.liveMessage).toBe('');
		await retry;
		expect(resets.liveMessage).toBe('Claude resets could not be loaded. Connection lost');
	});
});

describe('weekly', () => {
	it('asks first, then spends the grant under a key and re-reads', async () => {
		mocks.get.mockResolvedValue(status());
		mocks.weekly.mockResolvedValue({
			result: 'reset',
			reason: null,
			resets_left: 1,
			cleared: ['seven_day'],
			weekly_resets_at: null,
			cooldown_until: null
		});
		const { getByRole, getByText, getAllByText, container } = mount();
		await waitFor(() => expect(getByRole('button', { name: 'Use' })).toBeTruthy());
		await fireEvent.click(getByRole('button', { name: 'Use' }));
		expect(getByText('Can’t be undone')).toBeTruthy();
		expect(mocks.weekly).not.toHaveBeenCalled();
		await fireEvent.click(getByRole('button', { name: 'Use' }));
		await waitFor(() => expect(getAllByText('Weekly limit reset. 1 reset left.').length).toBeGreaterThan(0));
		expect(mocks.weekly).toHaveBeenCalledWith({ grant_id: 'launch', idempotency_key: 'uuid-1' });
		await waitFor(() => expect(mocks.get).toHaveBeenCalledTimes(2));
		expect(mocks.loadUsage).toHaveBeenCalledOnce();
		// The re-read after the claim has finished and left the outcome in the live region.
		await mocks.get.mock.results[1].value;
		await new Promise((resolve) => setTimeout(resolve, 0));
		expect(container.querySelector('[aria-live="polite"]')?.textContent).toBe('Weekly limit reset. 1 reset left.');
	});

	it('the armed confirm names the account the resets were read for', async () => {
		mocks.get.mockResolvedValue(status(acct('owner@example.com')));
		const { getByRole } = mount('Claude');
		await waitFor(() => expect(getByRole('button', { name: 'Use Launch bonus on Claude · owner@example.com' })).toBeTruthy());
		await fireEvent.click(getByRole('button', { name: 'Use Launch bonus on Claude · owner@example.com' }));
		expect(getByRole('status').textContent).toBe('Use on Claude · owner@example.com? Can’t be undone');
		expect(mocks.weekly).not.toHaveBeenCalled();
	});

	it('a refresh after the CLI signed in elsewhere renames the account, and the claim says which one it is for', async () => {
		// Nothing told this page about the switch: only the refreshed read knows.
		mocks.get.mockResolvedValueOnce(status(acct('a@example.com')));
		mocks.get.mockResolvedValue(status(acct('b@example.com')));
		mocks.weekly.mockResolvedValue({ result: 'reset', reason: null, resets_left: 1, cleared: ['seven_day'], weekly_resets_at: null, cooldown_until: null });
		mocks.randomUUID.mockReturnValue('uuid-1');
		const { getByRole, queryByRole } = mount('Claude');
		await waitFor(() => expect(getByRole('button', { name: 'Use Launch bonus on Claude · a@example.com' })).toBeTruthy());
		await fireEvent.click(getByRole('button', { name: 'Refresh resets' }));
		await waitFor(() => expect(getByRole('button', { name: 'Use Launch bonus on Claude · b@example.com' })).toBeTruthy());
		expect(queryByRole('button', { name: /a@example\.com/ })).toBeNull();
		await fireEvent.click(getByRole('button', { name: 'Use Launch bonus on Claude · b@example.com' }));
		expect(getByRole('status').textContent).toBe('Use on Claude · b@example.com? Can’t be undone');
		await fireEvent.click(getByRole('button', { name: 'Use' }));
		await waitFor(() => expect(mocks.weekly).toHaveBeenCalledOnce());
		expect(mocks.weekly).toHaveBeenCalledWith({ grant_id: 'launch', idempotency_key: 'uuid-1', account_key: 'key:b@example.com:' });
	});

	it('a confirm left open closes when a refresh lists another account’s resets', async () => {
		// Same plan, same grant id, and a 5-hour reset on both: only the account differs.
		mocks.get.mockResolvedValueOnce(status(acct('a@example.com')));
		mocks.get.mockResolvedValue(status(acct('b@example.com')));
		const { getByRole, queryByRole, queryByText, queryAllByText } = mount('Claude');
		for (const open of ['Use Launch bonus on Claude · a@example.com', 'Use the 5-hour reset on Claude · a@example.com']) {
			await waitFor(() => expect(getByRole('button', { name: open })).toBeTruthy());
			await fireEvent.click(getByRole('button', { name: open }));
		}
		expect(queryAllByText(/Can’t be undone/)).toHaveLength(2);
		await fireEvent.click(getByRole('button', { name: 'Refresh resets' }));
		await waitFor(() => expect(getByRole('button', { name: 'Use Launch bonus on Claude · b@example.com' })).toBeTruthy());
		// Both rows are back to their plain button: spending from b takes a fresh confirm.
		expect(getByRole('button', { name: 'Use the 5-hour reset on Claude · b@example.com' })).toBeTruthy();
		expect(queryByText(/Can’t be undone/)).toBeNull();
		expect(queryByRole('button', { name: 'Cancel' })).toBeNull();
		expect(mocks.weekly).not.toHaveBeenCalled();
		expect(mocks.session).not.toHaveBeenCalled();
	});

	it('tells two organizations under one email apart, and a switch between them closes the confirm', async () => {
		mocks.get.mockResolvedValueOnce(status(acct('a@example.com')));
		mocks.get.mockResolvedValue(status(acct('a@example.com', 'Acme Team')));
		mocks.weekly.mockResolvedValue({ result: 'reset', reason: null, resets_left: 1, cleared: ['seven_day'], weekly_resets_at: null, cooldown_until: null });
		const { getByRole, queryByText } = mount('Claude');
		// A personal plan's organization is named after the email: it adds nothing.
		await waitFor(() => expect(getByRole('button', { name: 'Use Launch bonus on Claude · a@example.com' })).toBeTruthy());
		await fireEvent.click(getByRole('button', { name: 'Use Launch bonus on Claude · a@example.com' }));
		await fireEvent.click(getByRole('button', { name: 'Refresh resets' }));
		await waitFor(() =>
			expect(getByRole('button', { name: 'Use Launch bonus on Claude · a@example.com · Acme Team' })).toBeTruthy()
		);
		expect(queryByText(/Can’t be undone/)).toBeNull();
		await fireEvent.click(getByRole('button', { name: 'Use Launch bonus on Claude · a@example.com · Acme Team' }));
		expect(getByRole('status').textContent).toBe('Use on Claude · a@example.com · Acme Team? Can’t be undone');
		await fireEvent.click(getByRole('button', { name: 'Use' }));
		await waitFor(() => expect(mocks.weekly).toHaveBeenCalledOnce());
		expect(mocks.weekly.mock.calls[0][0].account_key).toBe('key:a@example.com:Acme Team');
	});

	it('names a Fable reset for what it does, not as a weekly reset', async () => {
		const fable = grant({ id: 'fable', label: 'Fable bonus', kind: 'fable', gives_back_weekly: true, resets_total: 1, resets_left: 1 });
		mocks.get.mockResolvedValue(status({ weekly: { ...status().weekly!, grants: [fable], next_grant_id: 'fable' } }));
		mocks.weekly.mockResolvedValue({
			result: 'reset',
			reason: null,
			resets_left: 0,
			cleared: ['seven_day_overage_included'],
			weekly_resets_at: null,
			cooldown_until: null
		});
		const { getByRole, getByText, getAllByText } = mount();
		await waitFor(() => expect(getByText(/Fable reset, 1 of 1 left/)).toBeTruthy());
		await fireEvent.click(getByRole('button', { name: 'Use' }));
		await fireEvent.click(getByRole('button', { name: 'Use' }));
		await waitFor(() =>
			expect(
				getAllByText('Fable allowance refilled. The rest of your week is unchanged. 0 resets left.').length
			).toBeGreaterThan(0)
		);
	});

	it('reuses the key after a failure', async () => {
		mocks.get.mockResolvedValue(status());
		mocks.weekly.mockRejectedValueOnce(new Error('Connection lost')).mockResolvedValueOnce({
			result: 'already_used',
			reason: 'already_used',
			resets_left: 1,
			cleared: [],
			weekly_resets_at: null,
			cooldown_until: null
		});
		const { getByRole } = mount();
		await waitFor(() => expect(getByRole('button', { name: 'Use' })).toBeTruthy());
		await fireEvent.click(getByRole('button', { name: 'Use' }));
		await fireEvent.click(getByRole('button', { name: 'Use' }));
		await waitFor(() => expect(getByRole('alert').textContent).toContain('Connection lost'));
		await fireEvent.click(getByRole('button', { name: 'Use' }));
		await fireEvent.click(getByRole('button', { name: 'Try again' }));
		await waitFor(() => expect(mocks.weekly).toHaveBeenCalledTimes(2));
		expect(mocks.weekly.mock.calls[1][0].idempotency_key).toBe('uuid-1');
		expect(mocks.randomUUID).toHaveBeenCalledTimes(1);
	});

	it('an unconfirmed claim says so and keeps its key, so Try again cannot spend a second reset', async () => {
		const detail = 'Claude did not confirm the reset, so it may or may not have been used. Refresh the resets to check.';
		mocks.get.mockResolvedValue(status());
		mocks.randomUUID.mockReturnValueOnce('uuid-1').mockReturnValueOnce('uuid-2');
		mocks.weekly.mockRejectedValue({ status: 502, detail });
		const { getByRole, container } = mount();
		await waitFor(() => expect(getByRole('button', { name: 'Use' })).toBeTruthy());
		await fireEvent.click(getByRole('button', { name: 'Use' }));
		await fireEvent.click(getByRole('button', { name: 'Use' }));
		await waitFor(() => expect(getByRole('alert').textContent).toBe(detail));
		// Not "could not be used": it may have been.
		expect(container.querySelector('[aria-live="polite"]')?.textContent).toBe(detail);
		// Checking the list keeps the key as well.
		await fireEvent.click(getByRole('button', { name: 'Refresh resets' }));
		await waitFor(() => expect(mocks.get).toHaveBeenCalledTimes(2));
		await fireEvent.click(getByRole('button', { name: 'Use' }));
		await fireEvent.click(getByRole('button', { name: 'Try again' }));
		await waitFor(() => expect(mocks.weekly).toHaveBeenCalledTimes(2));
		expect(mocks.weekly.mock.calls.map((c) => c[0].idempotency_key)).toEqual(['uuid-1', 'uuid-1']);
	});

	it.each([
		['a lost connection', () => Promise.reject(new TypeError('Failed to fetch'))],
		['an unreadable reply', () => Promise.reject(new SyntaxError('Unexpected token <'))],
		['a gateway error', () => Promise.reject({ status: 504, detail: 'Gateway timeout' })],
		['a timeout', () => Promise.reject({ status: 408, detail: 'Request timed out' })],
		['an empty reply', () => Promise.resolve(undefined)],
		['an answer it does not know', () => Promise.resolve({ result: 'exploded' })]
	])('%s leaves open whether the reset was used, and keeps the key', async (_name, reply) => {
		mocks.get.mockResolvedValue(status());
		mocks.randomUUID.mockReturnValueOnce('uuid-1').mockReturnValueOnce('uuid-2');
		mocks.weekly.mockImplementation(reply);
		mocks.session.mockImplementation(reply);
		const resets = new ClaudeResets();
		await resets.load();
		for (const use of [() => resets.useWeekly('launch'), () => resets.useSession()]) {
			await use();
			expect(resets.claimError).toMatch(/^The reset may or may not have been used\./);
			expect(resets.liveMessage).toBe(resets.claimError);
			expect(resets.outcomeMessage).toBeNull();
		}
		await resets.useWeekly('launch');
		expect(mocks.weekly.mock.calls.map((c) => c[0].idempotency_key)).toEqual(['uuid-1', 'uuid-1']);
	});

	it('an unreadable reply is told in plain words', async () => {
		mocks.get.mockResolvedValue(status());
		mocks.session.mockRejectedValue(new SyntaxError('Unexpected token <'));
		const resets = new ClaudeResets();
		await resets.load();
		await resets.useSession();
		expect(resets.claimError).toBe(
			'The reset may or may not have been used. Refresh the resets to check. The worker’s answer could not be read.'
		);
	});

	it('a refusal by the worker is still told as one', async () => {
		mocks.get.mockResolvedValue(status());
		mocks.weekly.mockRejectedValue({ status: 409, detail: 'Run a Claude turn to refresh it' });
		const resets = new ClaudeResets();
		await resets.load();
		await resets.useWeekly('launch');
		expect(resets.claimError).toBe('Run a Claude turn to refresh it');
		expect(resets.liveMessage).toBe('The reset could not be used. Run a Claude turn to refresh it');
	});

	it('a failed claim’s key is not retried on another account’s resets', async () => {
		mocks.get.mockResolvedValueOnce(status(acct('a@example.com')));
		mocks.get.mockResolvedValue(status(acct('b@example.com')));
		mocks.randomUUID.mockReturnValueOnce('uuid-1').mockReturnValueOnce('uuid-2');
		mocks.weekly.mockRejectedValueOnce(new Error('Connection lost')).mockResolvedValue({
			result: 'reset',
			reason: null,
			resets_left: 1,
			cleared: ['seven_day'],
			weekly_resets_at: null,
			cooldown_until: null
		});
		const { getByRole, queryByRole } = mount('Claude');
		await waitFor(() => expect(getByRole('button', { name: 'Use Launch bonus on Claude · a@example.com' })).toBeTruthy());
		await fireEvent.click(getByRole('button', { name: 'Use Launch bonus on Claude · a@example.com' }));
		await fireEvent.click(getByRole('button', { name: 'Use' }));
		await waitFor(() => expect(getByRole('alert').textContent).toContain('Connection lost'));
		await fireEvent.click(getByRole('button', { name: 'Refresh resets' }));
		// The other account's list: no armed confirm, no error, no retry left over.
		await waitFor(() => expect(getByRole('button', { name: 'Use Launch bonus on Claude · b@example.com' })).toBeTruthy());
		expect(queryByRole('alert')).toBeNull();
		expect(queryByRole('button', { name: 'Try again' })).toBeNull();
		await fireEvent.click(getByRole('button', { name: 'Use Launch bonus on Claude · b@example.com' }));
		await fireEvent.click(getByRole('button', { name: 'Use' }));
		await waitFor(() => expect(mocks.weekly).toHaveBeenCalledTimes(2));
		expect(mocks.weekly.mock.calls[1][0]).toEqual({ grant_id: 'launch', idempotency_key: 'uuid-2', account_key: 'key:b@example.com:' });
	});

	it('Cancel forgets the key', async () => {
		mocks.get.mockResolvedValue(status());
		mocks.randomUUID.mockReturnValueOnce('uuid-1').mockReturnValueOnce('uuid-2');
		mocks.weekly.mockRejectedValueOnce(new Error('Connection lost')).mockResolvedValue({
			result: 'reset',
			reason: null,
			resets_left: 1,
			cleared: [],
			weekly_resets_at: null,
			cooldown_until: null
		});
		const resets = await loaded();
		await resets.useWeekly('launch');
		resets.cancel('launch');
		await resets.useWeekly('launch');
		expect(mocks.weekly.mock.calls.map((c) => c[0].idempotency_key)).toEqual(['uuid-1', 'uuid-2']);
	});

	it('keeps a failed claim’s key while another reset’s confirm is opened', async () => {
		const other = grant({ id: 'other', label: 'Other bonus' });
		mocks.get.mockResolvedValue(status({ weekly: { ...status().weekly!, grants: [grant(), other] } }));
		mocks.randomUUID.mockReturnValueOnce('uuid-1').mockReturnValueOnce('uuid-2');
		mocks.weekly.mockRejectedValueOnce(new Error('Connection lost')).mockResolvedValue({
			result: 'already_used',
			reason: 'already_used',
			resets_left: 1,
			cleared: [],
			weekly_resets_at: null,
			cooldown_until: null
		});
		const resets = await loaded();
		await resets.useWeekly('launch');
		// The first claim may have been spent upstream. Looking at another reset
		// and coming back must retry it under the same key.
		resets.arm('other');
		resets.arm('launch');
		expect(resets.retryPending('launch')).toBe(true);
		await resets.useWeekly('launch');
		expect(mocks.weekly.mock.calls.map((c) => c[0].idempotency_key)).toEqual(['uuid-1', 'uuid-1']);
	});

	it('still sends a key on a plain-HTTP address, where the browser has no crypto.randomUUID', async () => {
		vi.stubGlobal('crypto', {
			getRandomValues: (bytes: Uint8Array) => bytes.fill(7)
		});
		mocks.get.mockResolvedValue(status());
		mocks.weekly.mockResolvedValue({
			result: 'reset',
			reason: null,
			resets_left: 1,
			cleared: [],
			weekly_resets_at: null,
			cooldown_until: null
		});
		const resets = await loaded();
		await resets.useWeekly('launch');
		// The format the API accepts for a request id.
		expect(mocks.weekly.mock.calls[0][0].idempotency_key).toMatch(/^[A-Za-z0-9_-]{1,64}$/);
	});
});

describe('5-hour', () => {
	it('resets after confirming', async () => {
		mocks.get.mockResolvedValue(status());
		mocks.session.mockResolvedValue({ result: 'reset', next_available_at: null });
		const { getByRole, getByText, getAllByText } = mount();
		await waitFor(() => expect(getByRole('button', { name: 'Reset' })).toBeTruthy());
		await fireEvent.click(getByRole('button', { name: 'Reset' }));
		await fireEvent.click(getByRole('button', { name: 'Reset' }));
		await waitFor(() => expect(getAllByText('5-hour limit reset.').length).toBeGreaterThan(0));
		expect(mocks.session).toHaveBeenCalledOnce();
		expect(mocks.loadUsage).toHaveBeenCalledOnce();
	});

	it('says which account the 5-hour reset is for', async () => {
		mocks.get.mockResolvedValue(status(acct('owner@example.com')));
		mocks.session.mockResolvedValue({ result: 'reset', next_available_at: null });
		const { getByRole } = mount('Claude');
		await waitFor(() => expect(getByRole('button', { name: 'Use the 5-hour reset on Claude · owner@example.com' })).toBeTruthy());
		await fireEvent.click(getByRole('button', { name: 'Use the 5-hour reset on Claude · owner@example.com' }));
		await fireEvent.click(getByRole('button', { name: 'Reset' }));
		await waitFor(() => expect(mocks.session).toHaveBeenCalledWith({ account_key: 'key:owner@example.com:' }));
	});

	it('keeps a 409 message visible', async () => {
		mocks.get.mockResolvedValue(status());
		mocks.session.mockRejectedValue({ status: 409, detail: 'Run a Claude turn to refresh it' });
		const { getByRole } = mount();
		await waitFor(() => expect(getByRole('button', { name: 'Reset' })).toBeTruthy());
		await fireEvent.click(getByRole('button', { name: 'Reset' }));
		await fireEvent.click(getByRole('button', { name: 'Reset' }));
		await waitFor(() => expect(getByRole('alert').textContent).toContain('Run a Claude turn'));
		expect(mocks.loadUsage).not.toHaveBeenCalled();
	});

	it('opening the confirm again after a failed claim takes the failure out of the live region', async () => {
		mocks.get.mockResolvedValue(status());
		mocks.session.mockRejectedValue(new Error('Connection lost'));
		const { getByRole, queryByRole, container } = mount();
		const live = () => container.querySelector('[aria-live="polite"]')?.textContent ?? '';
		await waitFor(() => expect(getByRole('button', { name: 'Reset' })).toBeTruthy());
		await fireEvent.click(getByRole('button', { name: 'Reset' }));
		await fireEvent.click(getByRole('button', { name: 'Reset' }));
		// The claim may have reached Claude before the connection went.
		const lost = 'The reset may or may not have been used. Refresh the resets to check. Connection lost';
		await waitFor(() => expect(live()).toBe(lost));
		expect(getByRole('alert').textContent).toBe(lost);
		// The alert goes when the row is armed again; the live text goes with it.
		await fireEvent.click(getByRole('button', { name: 'Reset' }));
		expect(queryByRole('alert')).toBeNull();
		expect(live()).toBe('');
	});
});

it('hides resets when the CLI is signed out', () => {
	mocks.cli.signed_in = false;
	const { queryByText } = mount();
	expect(queryByText('Resets')).toBeNull();
	expect(mocks.get).not.toHaveBeenCalled();
});
