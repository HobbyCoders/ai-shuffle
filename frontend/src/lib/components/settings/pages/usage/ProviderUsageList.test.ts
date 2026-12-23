/**
 * Settings > Usage, the provider accounts: one section per account that
 * reports usage (moved here from the Providers detail panes), OpenRouter
 * credits and xAI management access on API keys, nothing for an OpenAI key,
 * a Manage link back to Providers, and search results for each section.
 */
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/svelte';

const mocks = vi.hoisted(() => ({ hydrate: vi.fn(), checkAuth: vi.fn() }));
vi.mock('$lib/constants/models.svelte', async (importOriginal) => ({
	...(await importOriginal<typeof import('$lib/constants/models.svelte')>()),
	hydrateModelRegistry: mocks.hydrate
}));
// Each case reads its own usage; the app reuses an answer for a few seconds.
vi.mock('$lib/api/client', async (importOriginal) => {
	const client = await importOriginal<typeof import('$lib/api/client')>();
	return { ...client, getUsageLimits: () => client.api.get('/usage/limits') };
});
vi.mock('$lib/stores/auth.svelte', async (importOriginal) => ({
	...(await importOriginal<typeof import('$lib/stores/auth.svelte')>()),
	auth: { checkAuth: mocks.checkAuth }
}));

import { providers } from '$lib/stores/providers.svelte';
import { rateLimit } from '$lib/stores/rate-limit';
import { settingsNav } from '$lib/settings/navigation.svelte';
import { searchSource } from '$lib/settings/entries/usage';
import { query } from '$lib/settings/search';
import { FORBIDDEN_TEXT } from '$lib/settings/access.svelte';
import { resourceSync } from '$lib/services/resource-sync';
import ProviderUsageList from './ProviderUsageList.svelte';
import { providerDrafts } from '../../providers/drafts.svelte';
import { chatgptRow, claudeAccounts, claudeSummary, row, subAccount } from '../../providers/fixtures';
import { fakeWorker } from '../../providers/fake-worker';
import { FAL_KEY_ITEM, claudeSubItem } from '../../providers/providers-model';
import { currentViews } from '$lib/settings/entries/providers';
import { claudeUsageCredential } from './provider-usage';
import { usageAnchor } from './usage-target';

const router = row({
	id: 'router',
	name: 'OpenRouter API key',
	provider_type: 'openrouter',
	base_url: 'https://openrouter.ai/api'
});
const credits = (configured: boolean, balance_remaining = 20.75) => ({
	configured,
	credits: { total_credits: 25, total_usage: 4.25, balance_remaining },
	fetched_at: 1000,
	last_error_kind: null,
	source: 'OpenRouter credits API',
	scope: 'Account'
});

const availableCredit = {
	available_count: 1,
	credits: [{ id: 'c1', reset_type: 'codex_rate_limits', status: 'available', granted_at: 1, expires_at: null, title: null, description: null }]
};

let worker: ReturnType<typeof fakeWorker>;

async function flush(times = 8) {
	for (let i = 0; i < times; i++) await new Promise((r) => setTimeout(r, 0));
}

async function page() {
	render(ProviderUsageList);
	await flush();
}

const section = (item: string) =>
	document.querySelector<HTMLElement>(`section[data-setting-anchor="${usageAnchor(item)}"]`);

function start(configured = false, rows = [router, row()]) {
	worker = fakeWorker(
		{ rows },
		{
			'GET /model-providers/:id/openrouter-usage': () => credits(configured),
			'GET /model-providers/:id/balance-access': () => ({ configured: false, credits: null }),
			'GET /model-providers/:id/codex/rate-limit-reset-credits': () => ({ available_count: 0, credits: [] })
		}
	);
	vi.stubGlobal('fetch', worker.fetch);
}

beforeEach(() => {
	vi.clearAllMocks();
	mocks.hydrate.mockResolvedValue(true);
	mocks.checkAuth.mockResolvedValue(undefined);
	providers.clear();
	rateLimit.__resetForTests();
	providerDrafts.list = [];
	providerDrafts.gateways = [];
	settingsNav.reset();
	sessionStorage.clear();
	start();
});
afterEach(() => {
	cleanup();
	vi.unstubAllGlobals();
});

it.each([false, true])(
	'OpenRouter: reads credits with the saved key and keeps a legacy management key (legacy=%s)',
	async (configured) => {
		start(configured);
		await page();
		const panel = section('mp:router')!;
		expect(within(panel).getByRole('heading', { level: 2 }).textContent).toContain('OpenRouter');
		expect(within(panel).getByText('$20.75')).toBeTruthy();
		expect(within(panel).getByText('Read with this key')).toBeTruthy();
		expect(!!within(panel).queryByText('Legacy management key')).toBe(configured);
		expect(within(panel).getByRole('link', { name: 'Open OpenRouter' }).getAttribute('href')).toBe(
			'https://openrouter.ai/settings/credits'
		);
		expect(panel.querySelector('input, form')).toBeNull();
		expect(worker.sent('GET', '/model-providers/router/openrouter-usage')).toHaveLength(1);
		expect(worker.calls.filter((c) => c.path.includes('openrouter-usage') && c.method !== 'GET')).toEqual([]);
	}
);

it('OpenAI: an API key without billing gets no section and no billing requests', async () => {
	await page();
	expect(section('mp:p1')).toBeNull();
	expect(screen.queryByText(/spent this month|Admin key/i)).toBeNull();
	expect(worker.calls.filter((c) => /openai-usage|openai-billing|balance-access/.test(c.path))).toEqual([]);
});

it.each(['https://api.x.ai/v1', 'https://custom.example/v1', 'http://api.x.ai/v1', 'https://api.x.ai.evil.test/v1'])(
	'xAI management access is gated to the official host (%s)',
	async (base_url) => {
		start(false, [row({ id: 'xai', provider_type: 'xai', base_url })]);
		await page();
		const official = base_url === 'https://api.x.ai/v1';
		const panel = section('mp:xai');
		expect(!!panel).toBe(official);
		if (panel) expect(within(panel).getByLabelText('xAI management key')).toBeTruthy();
		expect(worker.sent('GET', '/model-providers/xai/balance-access')).toHaveLength(official ? 1 : 0);
	}
);

it('shows the Claude plan, a subscription with its banked resets and fal.ai, each linking back to Providers', async () => {
	start(false, [chatgptRow()]);
	await page();
	const anchors = [...document.querySelectorAll('section[data-setting-anchor]')].map((s) =>
		s.getAttribute('data-setting-anchor')
	);
	expect(anchors.filter((a) => a?.startsWith('usage.account.claude'))).toHaveLength(1);
	expect(anchors).toContain(usageAnchor(FAL_KEY_ITEM));

	const sub = section(`mp:${chatgptRow().id}`)!;
	expect(within(sub).getByRole('heading', { name: /^Banked resets/, level: 3 })).toBeTruthy();
	expect(worker.calls.some((c) => c.method === 'GET' && c.path.includes('rate-limit-reset-credits'))).toBe(true);
	within(sub).getByRole('button', { name: /^Manage .* in Providers$/ }).click();
	expect(settingsNav.category).toBe('providers');
	expect(settingsNav.selectedItem('providers')).toBe(`mp:${chatgptRow().id}`);

	const claude = document.querySelector<HTMLElement>('section[data-setting-anchor^="usage.account.claude"]')!;
	expect(within(claude).getByRole('heading', { name: /^Plan windows/, level: 3 })).toBeTruthy();
	expect(within(section(FAL_KEY_ITEM)!).getByText('Credit left')).toBeTruthy();
});

it('tells two same-plan subscriptions apart by email: heading, Use and search', async () => {
	const a = chatgptRow({ id: 'gpt-a', account_email: 'a@example.com', account_plan: 'plus' });
	const b = chatgptRow({ id: 'gpt-b', account_email: 'b@example.com', account_plan: 'plus' });
	worker = fakeWorker({ rows: [a, b] }, { 'GET /model-providers/:id/codex/rate-limit-reset-credits': () => availableCredit });
	vi.stubGlobal('fetch', worker.fetch);
	await page();
	const first = section('mp:gpt-a')!;
	const second = section('mp:gpt-b')!;
	expect(within(first).getByText('a@example.com')).toBeTruthy();
	expect(within(second).getByText('b@example.com')).toBeTruthy();
	expect(within(first).getAllByRole('button', { name: /^Use .* on .*a@example\.com$/ }).length).toBeGreaterThan(0);
	expect(within(second).getAllByRole('button', { name: /^Use .* on .*b@example\.com$/ }).length).toBeGreaterThan(0);

	// Search keeps one "Banked resets" per account (it drops same title + where).
	// (The Claude subscription's own "Resets" result matches the words too.)
	const hits = query('banked resets', searchSource()).filter((h) => h.title === 'Banked resets');
	expect(hits.map((h) => h.target.anchor)).toEqual([usageAnchor('mp:gpt-a'), usageAnchor('mp:gpt-b')]);
	expect(hits.map((h) => h.where)).toEqual([
		expect.stringContaining('a@example.com'),
		expect.stringContaining('b@example.com')
	]);
});

it('numbers same-named accounts when nothing else tells them apart', async () => {
	start(false, [chatgptRow({ id: 'gpt-a' }), chatgptRow({ id: 'gpt-b' })]);
	await page();
	const titles = [section('mp:gpt-a')!, section('mp:gpt-b')!].map((s) => within(s).getByRole('heading', { level: 2 }).textContent);
	expect(titles[1]).toBe(`${titles[0]} (2)`);
});

it('a failed provider read offers Retry, never "no provider reports usage"', async () => {
	worker = fakeWorker({ rows: [] }, { 'GET /model-providers': () => { throw { status: 500, detail: 'Worker unavailable' }; } });
	vi.stubGlobal('fetch', worker.fetch);
	await page();
	expect(screen.getByRole('button', { name: 'Retry providers' })).toBeTruthy();
	expect(screen.queryByText(/No connected provider reports usage/)).toBeNull();
});

it('an unapproved device (owner-only registry refused, Claude status readable) sees the approval note, no Retry', async () => {
	worker = fakeWorker({ rows: [] }, { 'GET /model-providers': () => { throw { status: 403, detail: 'Owner access required' }; } });
	vi.stubGlobal('fetch', worker.fetch);
	await page();
	expect(screen.getByText(FORBIDDEN_TEXT)).toBeTruthy();
	expect(screen.queryByRole('button', { name: 'Retry providers' })).toBeNull();
	expect(screen.queryByText(/No connected provider reports usage/)).toBeNull();
});

it('the armed Use confirmation names the account it spends', async () => {
	const a = chatgptRow({ id: 'gpt-a', account_email: 'a@example.com', account_plan: 'plus' });
	worker = fakeWorker({ rows: [a] }, { 'GET /model-providers/:id/codex/rate-limit-reset-credits': () => availableCredit });
	vi.stubGlobal('fetch', worker.fetch);
	await page();
	await fireEvent.click(within(section('mp:gpt-a')!).getByRole('button', { name: /^Use .* on .*a@example\.com$/ }));
	expect(within(section('mp:gpt-a')!).getByRole('status').textContent).toMatch(/^Use on .*a@example\.com\? Can’t be undone$/);
});

it('reads the resets again when a subscription is reconnected elsewhere (same row id)', async () => {
	worker = fakeWorker({ rows: [chatgptRow({ needs_reauth: true })] }, {
		'GET /model-providers/:id/codex/rate-limit-reset-credits': () => availableCredit
	});
	vi.stubGlobal('fetch', worker.fetch);
	await page();
	const inventory = () => worker.calls.filter((c) => c.method === 'GET' && c.path.includes('rate-limit-reset-credits'));
	expect(inventory()).toHaveLength(0);
	worker.state.rows = [chatgptRow()];
	resourceSync.invalidate(['settings']);
	await waitFor(() => expect(inventory()).toHaveLength(1));
	await waitFor(() => expect(within(section(`mp:${chatgptRow().id}`)!).getByRole('button', { name: /^Use/ })).toBeTruthy());
});

it('a reconnect whose reset read fails shows the error, not the previous sign-in’s credits', async () => {
	let failInventory = false;
	worker = fakeWorker({ rows: [chatgptRow()] }, {
		'GET /model-providers/:id/codex/rate-limit-reset-credits': () => {
			if (failInventory) throw { status: 502, detail: 'Upstream unavailable' };
			return availableCredit;
		}
	});
	vi.stubGlobal('fetch', worker.fetch);
	await page();
	const sec = () => section(`mp:${chatgptRow().id}`)!;
	await waitFor(() => expect(within(sec()).getByRole('button', { name: /^Use/ })).toBeTruthy());
	worker.state.rows = [chatgptRow({ needs_reauth: true })];
	resourceSync.invalidate(['settings']);
	await waitFor(() => expect(within(sec()).queryByText('Banked resets')).toBeNull());
	failInventory = true;
	worker.state.rows = [chatgptRow({ account_email: 'b@example.com' })];
	resourceSync.invalidate(['settings']);
	await waitFor(() => expect(within(sec()).getByText('Could not load resets')).toBeTruthy());
	expect(within(sec()).queryByRole('button', { name: /^Use/ })).toBeNull();
});

it.each([
	['account id and email', { codex_account_id: 'acct-a', account_email: 'a@example.com' }, { codex_account_id: 'acct-b', account_email: 'b@example.com' }],
	['only the credential binding (no id or email)', { codex_account_id: null, account_email: null, catalog_binding: 'v2:s:aaa' }, { codex_account_id: null, account_email: null, catalog_binding: 'v2:s:bbb' }]
])('a signed-in account replaced directly by another, told apart by %s, reads the new one’s resets afresh', async (_how, a, b) => {
	let failInventory = false;
	worker = fakeWorker({ rows: [chatgptRow(a)] }, {
		'GET /model-providers/:id/codex/rate-limit-reset-credits': () => {
			if (failInventory) throw { status: 502, detail: 'Upstream unavailable' };
			return availableCredit;
		}
	});
	vi.stubGlobal('fetch', worker.fetch);
	await page();
	const sec = () => section(`mp:${chatgptRow().id}`)!;
	await waitFor(() => expect(within(sec()).getByRole('button', { name: /^Use/ })).toBeTruthy());
	failInventory = true;
	worker.state.rows = [chatgptRow(b)];
	resourceSync.invalidate(['settings']);
	await waitFor(() => expect(within(sec()).getByText('Could not load resets')).toBeTruthy());
	expect(within(sec()).queryByRole('button', { name: /^Use/ })).toBeNull();
});

const claudeResets = {
	account_email: 'owner@example.com',
	weekly: {
		eligible: true,
		ineligible_reason: null,
		at_limit: true,
		exhausted: ['seven_day'],
		grants: [
			{
				id: 'launch',
				label: 'Launch bonus',
				resets_total: 1,
				resets_left: 1,
				starts_at: null,
				ends_at: null,
				clears: ['seven_day'],
				kind: 'weekly',
				gives_back_weekly: false,
				paused: false,
				usable_now: true,
				use_requires_limit: true,
				blocking: []
			}
		],
		next_grant_id: 'launch',
		weekly_resets_at: null,
		cooldown_until: null
	},
	session: null
};
const claudeSection = () => document.querySelector<HTMLElement>('section[data-setting-anchor^="usage.account.claude"]')!;

it('Claude plan windows are the newest reading of the account, as in the usage panel, and follow live updates', async () => {
	const reset = String(Math.floor(Date.now() / 1000) + 2 * 86400);
	const weekly = (utilization: number, observed_at: number) => ({ type: 'seven_day', utilization, resets_at: reset, observed_at });
	const snapshot = (generation: number, peer: ReturnType<typeof weekly>) => ({
		windows: [weekly(79, 1000)],
		available: true,
		generation: 1,
		self_instance_id: 'here',
		snapshots: [
			{ instance_id: 'here', available: true, account_key: 'acct', generation: 1, windows: [weekly(79, 1000)] },
			{ instance_id: 'peer', available: true, account_key: 'acct', generation, windows: [peer] }
		],
		accounts: [{ account_key: 'acct', instance_ids: ['here', 'peer'], available: true, windows: [{ ...peer, instance_id: 'peer' }] }],
		providers: []
	});
	worker = fakeWorker({ rows: [] }, { 'GET /usage/limits': () => snapshot(1, weekly(76, 2000)) });
	vi.stubGlobal('fetch', worker.fetch);
	await page();
	const shown = () => within(claudeSection()).getByRole('meter', { name: 'Weekly (all models)' }).getAttribute('aria-valuenow');
	await waitFor(() => expect(shown()).toBe('24'));
	rateLimit.applySnapshot(snapshot(2, weekly(70, 3000)));
	await waitFor(() => expect(shown()).toBe('30'));
	// Past its reset the window has refilled, as the panel says, with no new report.
	rateLimit.applySnapshot(snapshot(3, { ...weekly(70, 4000), resets_at: String(Math.floor(Date.now() / 1000) - 1) }));
	await waitFor(() => expect(shown()).toBe('0'));
});

it('the Claude subscription lists its resets, and Use names the account it spends', async () => {
	worker = fakeWorker({ rows: [] }, { 'GET /usage/claude/resets': () => claudeResets });
	vi.stubGlobal('fetch', worker.fetch);
	await page();
	await waitFor(() => expect(within(claudeSection()).getByText('Launch bonus')).toBeTruthy());
	expect(within(claudeSection()).getByRole('heading', { name: /^Resets/, level: 3 })).toBeTruthy();
	await fireEvent.click(within(claudeSection()).getByRole('button', { name: /^Use Launch bonus on Claude .*subscription · owner@example\.com$/ }));
	expect(within(claudeSection()).getByRole('status').textContent).toMatch(/^Use on Claude .*subscription · owner@example\.com\? Can’t be undone$/);
	expect(worker.calls.filter((c) => c.method === 'POST' && c.path.includes('/usage/claude/resets'))).toEqual([]);
});

it('a Claude sign-in replaced by another reads the new one’s resets afresh', async () => {
	let failResets = false;
	worker = fakeWorker({ rows: [] }, {
		'GET /usage/claude/resets': () => {
			if (failResets) throw { status: 502, detail: 'Upstream unavailable' };
			return claudeResets;
		}
	});
	vi.stubGlobal('fetch', worker.fetch);
	await page();
	const reads = () => worker.sent('GET', '/usage/claude/resets');
	await waitFor(() => expect(within(claudeSection()).getByRole('button', { name: /^Use/ })).toBeTruthy());
	expect(reads()).toHaveLength(1);
	failResets = true;
	worker.state.claude = claudeSummary({ cli: { ...claudeSummary().cli, email: 'other@example.com' } });
	resourceSync.invalidate(['settings']);
	await waitFor(() => expect(within(claudeSection()).getByText('Could not load resets')).toBeTruthy());
	expect(reads()).toHaveLength(2);
	expect(within(claudeSection()).queryByRole('button', { name: /^Use/ })).toBeNull();
	expect(within(claudeSection()).queryByText('Launch bonus')).toBeNull();
});

it('during Claude sign-in recovery the selected saved sign-in owns the section its pane links to', async () => {
	worker = fakeWorker({
		rows: [],
		claude: claudeSummary({
			accounts: claudeAccounts({
				default_in_use: false,
				recovery_required: true,
				subscription: [subAccount({ id: 'work', kind: 'saved', label: 'Work', active: true, needs_sign_in: true, signed_in: false })]
			})
		})
	});
	vi.stubGlobal('fetch', worker.fetch);
	await page();
	const claude = [...document.querySelectorAll('section[data-setting-anchor^="usage.account.claude"]')];
	expect(claude.map((s) => s.getAttribute('data-setting-anchor'))).toEqual([usageAnchor(claudeSubItem('work'))]);
	const views = currentViews();
	expect(claudeUsageCredential(views.find((v) => v.id === 'claude')!)?.item).toBe(claudeSubItem('work'));
});

it('re-reads accounts when settings change elsewhere', async () => {
	start(false, [chatgptRow()]);
	await page();
	expect(section(`mp:${chatgptRow().id}`)).toBeTruthy();
	worker.state.rows = [];
	resourceSync.invalidate(['settings']);
	await waitFor(() => expect(section(`mp:${chatgptRow().id}`)).toBeNull());
});

it('search finds each account and what it reports on the Usage page', async () => {
	await providers.refreshAll();
	const items = searchSource();
	const routerHits = items.filter((i) => i.target.anchor === usageAnchor('mp:router'));
	expect(routerHits.map((i) => i.title)).toEqual(['OpenRouter API key', 'Credit left']);
	expect(routerHits.every((i) => i.target.category === 'usage')).toBe(true);
	expect(items.some((i) => i.target.anchor === usageAnchor('mp:p1'))).toBe(false);
	expect(items.some((i) => i.title === 'Plan windows' && i.where.startsWith('Usage, '))).toBe(true);
	const resets = query('claude reset', items).filter((i) => i.title === 'Resets');
	expect(resets.map((i) => i.target.anchor)).toEqual([expect.stringMatching(/^usage\.account\.claude/)]);
});
