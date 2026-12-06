import { cleanup, render, screen, waitFor, within } from '@testing-library/svelte';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const transport = vi.hoisted(() => ({ get: vi.fn(), put: vi.fn(), post: vi.fn(), delete: vi.fn(), patch: vi.fn() }));
vi.mock('$lib/api/client', () => ({
	api: transport,
	getErrorMessage: (e: { detail?: string; message?: string }, fallback: string) => e?.detail ?? e?.message ?? fallback,
	isApiError: (e: unknown) => typeof e === 'object' && e !== null && 'status' in e
}));

import CloudPage from './CloudPage.svelte';
import { settingsNav } from '$lib/settings/navigation.svelte';

/** The shapes `GET /api/v1/license` returns now that the plan follows the signed-in account. */
const notLinked = {
	mode: 'cloud',
	source: 'account',
	state: 'not_linked',
	linked: false,
	allowed: true,
	reason: null,
	banner: null,
	message: 'Not linked to AI Shuffle Cloud. Local use is free.',
	remote_worker_limit: 0,
	plan: null,
	seats: null,
	seats_used: null,
	expires_at: null,
	key_hint: null,
	install_id: null,
	lease_state: 'none',
	server_configured: false
};
const free = { ...notLinked, state: 'free', linked: true, message: 'Free account: 3 remote workers.', remote_worker_limit: 3, plan: 'free' };
const paid = {
	...notLinked,
	state: 'paid',
	linked: true,
	message: 'Paid plan: 10 remote workers.',
	remote_worker_limit: 10,
	plan: 'paid',
	seats: 10,
	seats_used: 1,
	expires_at: '2026-10-25T12:00:00Z'
};

let status: Record<string, unknown>;

beforeEach(() => {
	vi.resetAllMocks();
	vi.stubGlobal('matchMedia', () => ({ matches: false, addEventListener() {}, removeEventListener() {} }));
	vi.stubGlobal('ResizeObserver', class { observe() {} disconnect() {} });
	settingsNav.reset();
	status = { ...notLinked };
	transport.get.mockImplementation(async (path: string) => (path === '/license' ? { ...status } : {}));
});
afterEach(() => {
	cleanup();
	vi.restoreAllMocks();
	vi.unstubAllGlobals();
});

const state = () => screen.getByTestId('cloud-state').textContent ?? '';
const seats = () => screen.getByTestId('cloud-seats').textContent?.replace(/\s+/g, ' ').trim() ?? '';
const tierNamed = (name: string) =>
	within(screen.getByTestId('cloud-tiers')).getByText(name).closest('.st-row') as HTMLElement;
const currentRow = () => screen.getByTestId('cloud-tiers').querySelector('[aria-current]')?.closest('.st-row') as HTMLElement;

/** Nothing on the page talks about keys, leases or blocked agents any more. */
function expectNoKeyWording() {
	const text = document.body.textContent ?? '';
	expect(text).not.toMatch(/unlicensed|not activated|agents? (stopped|paused)|new agent runs pause/i);
	expect(text).not.toMatch(/plan key|license key|ASH-|deactivate|check now|lease/i);
	expect(screen.queryByRole('textbox')).toBeNull();
}

function expectPlanFollowsAccount() {
	expect(screen.getByTestId('cloud-follows').textContent).toBe('Your plan follows your Cloud account across workers. Local use stays free.');
}

describe('not linked', () => {
	it('never calls a key route', async () => {
		render(CloudPage);
		await waitFor(() => expect(state()).toContain('Not linked'));
		expect(transport.get).toHaveBeenCalledWith('/license');
		expect(transport.post).not.toHaveBeenCalled();
	});
});

describe('paid, from a hub that names no plan', () => {
	it('shows seats in use of total and the renewal date, with no upgrade', async () => {
		status = { ...paid };
		render(CloudPage);
		await waitFor(() => expect(state()).toContain('Paid'));
		expect(screen.getByRole('meter', { name: 'Remote workers in use' }).getAttribute('aria-valuetext')).toBe('1 of 10 in use');
		expect(screen.getByText('Renews')).toBeTruthy();
		expect(screen.getByTestId('cloud-renewal').textContent).toContain('Oct 25, 2026');
		expect(tierNamed('Paid plan').querySelector('[aria-current]')?.getAttribute('aria-current')).toBe('true');
		expect(screen.getByRole('link', { name: /See plans/ }).closest('.st-row')?.textContent).toContain('Paid plan');
		expect(screen.queryByRole('button', { name: 'Link account' })).toBeNull();
		expectPlanFollowsAccount();
		expectNoKeyWording();
	});

	it('defaults to 10 remote workers when the account gives no seat count', async () => {
		status = { ...paid, seats: null, seats_used: null, remote_worker_limit: 0 };
		render(CloudPage);
		await waitFor(() => expect(state()).toContain('Paid'));
		expect(seats()).toBe('10 remote workers included');
		expect(tierNamed('Paid plan').textContent).toMatch(/10\s*·\s*remote workers and sync/);
		expect(screen.queryByRole('meter')).toBeNull();
	});

	it.each([
		[{ seats: 100, remote_worker_limit: 4 }, '1 of 4 in use', /4\s*·\s*remote workers and sync/],
		[{ seats: 4, remote_worker_limit: 100 }, '1 in use', /Unlimited/],
	])('shows the hub limit, not the seat count, when they differ (%o)', async (extra, shown, row) => {
		status = { ...paid, seats_used: 1, ...extra };
		render(CloudPage);
		await waitFor(() => expect(state()).toContain('Paid'));
		expect(seats()).toBe(shown);
		expect(tierNamed('Paid plan').textContent).toMatch(row);
	});

	it('shows 100 seats with 2 in use as unlimited, without a meter', async () => {
		status = { ...paid, seats: 100, seats_used: 2, remote_worker_limit: 100 };
		render(CloudPage);
		await waitFor(() => expect(state()).toContain('Paid'));
		expect(seats()).toBe('2 in use');
		expect(screen.getByText('2 in use')).toBeTruthy();
		expect(tierNamed('Paid plan').textContent).toContain('Unlimited');
		expect(screen.queryByRole('meter')).toBeNull();
	});

	it('keeps the meter for 99 seats, just under unlimited', async () => {
		status = { ...paid, seats: 99, seats_used: 2, remote_worker_limit: 99 };
		render(CloudPage);
		await waitFor(() => expect(state()).toContain('Paid'));
		expect(screen.getByRole('meter', { name: 'Remote workers in use' }).getAttribute('aria-valuetext')).toBe('2 of 99 in use');
		expect(tierNamed('Paid plan').textContent).toMatch(/99\s*·\s*remote workers and sync/);
		expect(tierNamed('Paid plan').textContent).not.toContain('Unlimited');
	});

	it('shows a midnight-UTC renewal on its own date west of UTC', async () => {
		const tz = process.env.TZ;
		process.env.TZ = 'America/New_York';
		try {
			// Guard: in this zone the local date of the instant is the day before.
			expect(new Date('2026-11-20T00:00:00Z').getDate()).toBe(19);
			status = { ...paid, expires_at: '2026-11-20T00:00:00+00:00', renews_at: 1795132800000 };
			render(CloudPage);
			await waitFor(() => expect(state()).toContain('Paid'));
			expect(screen.getByTestId('cloud-renewal').textContent).toContain('Nov 20, 2026');
		} finally {
			if (tz === undefined) delete process.env.TZ;
			else process.env.TZ = tz;
		}
	});
});

describe('named plans (tier)', () => {
	it('shows Pro as the current plan with the account count, and no extra Paid plan row', async () => {
		status = { ...paid, tier: 'pro', seats: 10, remote_worker_limit: 10, seats_used: 4 };
		render(CloudPage);
		await waitFor(() => expect(state()).toContain('Pro'));
		expect(currentRow()).toBe(tierNamed('Pro plan'));
		expect(screen.getByRole('meter', { name: 'Remote workers in use' }).getAttribute('aria-valuetext')).toBe('4 of 10 in use');
		expect(tierNamed('Ultimate plan').textContent).toMatch(/30\s*·\s*remote workers and sync/);
		expect(within(screen.getByTestId('cloud-tiers')).queryByText('Paid plan')).toBeNull();
		expect(screen.getByRole('link', { name: /See plans/ }).closest('.st-row')).toBe(tierNamed('Ultimate plan'));
		expect(screen.getByTestId('cloud-renewal').textContent).toContain('Oct 25, 2026');
	});

	it('takes the worker count from the account, never from the tier', async () => {
		status = { ...paid, tier: 'pro', seats: 25, remote_worker_limit: 25, seats_used: null };
		render(CloudPage);
		await waitFor(() => expect(state()).toContain('Pro'));
		expect(tierNamed('Pro plan').textContent).toMatch(/25\s*·\s*remote workers and sync/);
		expect(seats()).toBe('25 remote workers included');
	});

	it('keeps a custom 100-seat licence on the Paid plan row as unlimited', async () => {
		status = { ...paid, tier: 'custom', seats: 100, remote_worker_limit: 100, seats_used: null };
		render(CloudPage);
		await waitFor(() => expect(state()).toContain('Paid'));
		expect(currentRow()).toBe(tierNamed('Paid plan'));
		expect(tierNamed('Paid plan').textContent).toContain('Unlimited');
		expect(seats()).toBe('Unlimited remote workers');
		expect(tierNamed('Ultimate plan').textContent).toMatch(/30\s*·/);
		expect(screen.getByRole('link', { name: /See plans/ }).closest('.st-row')).toBe(tierNamed('Paid plan'));
	});

	it.each(['enterprise', null, undefined])('falls back to the paid wording for tier %s', async (tier) => {
		status = { ...paid, tier, seats: 12, remote_worker_limit: 12, seats_used: 3 };
		render(CloudPage);
		await waitFor(() => expect(state()).toContain('Paid'));
		expect(currentRow()).toBe(tierNamed('Paid plan'));
		expect(tierNamed('Paid plan').textContent).toMatch(/12\s*·\s*remote workers and sync/);
		expect(screen.getByRole('meter', { name: 'Remote workers in use' }).getAttribute('aria-valuetext')).toBe('3 of 12 in use');
	});

	it('ignores a paid tier on a free account', async () => {
		status = { ...free, tier: 'pro' };
		render(CloudPage);
		await waitFor(() => expect(state()).toContain('Free'));
		expect(currentRow()).toBe(tierNamed('Free account'));
		expect(tierNamed('Pro plan').textContent).toMatch(/10\s*·/);
	});
});
