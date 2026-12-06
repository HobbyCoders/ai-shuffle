/**
 * The fal.ai balance: written as the chat's usage popover writes it
 * (`-$2.50`, sign first), in the warning colour at zero or below and the
 * neutral value colour otherwise (#1583). Its row is on Settings > Usage;
 * the Media key page under Providers keeps it in the subtitle.
 */
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { cleanup, render, screen, within } from '@testing-library/svelte';

const mocks = vi.hoisted(() => ({ hydrate: vi.fn(), checkAuth: vi.fn() }));
vi.mock('$lib/constants/models.svelte', async (importOriginal) => ({
	...(await importOriginal<typeof import('$lib/constants/models.svelte')>()),
	hydrateModelRegistry: mocks.hydrate
}));
// Each case reads its own balance; the app reuses a usage answer for a few seconds.
vi.mock('$lib/api/client', async (importOriginal) => {
	const client = await importOriginal<typeof import('$lib/api/client')>();
	return { ...client, getUsageLimits: () => client.api.get('/usage/limits') };
});
vi.mock('$lib/stores/auth.svelte', async (importOriginal) => ({
	...(await importOriginal<typeof import('$lib/stores/auth.svelte')>()),
	auth: { checkAuth: mocks.checkAuth }
}));

import { providers } from '$lib/stores/providers.svelte';
import { settingsNav } from '$lib/settings/navigation.svelte';
import ProvidersCollection from '../../providers/ProvidersCollection.svelte';
import ProviderUsageList from './ProviderUsageList.svelte';
import { providerDrafts } from '../../providers/drafts.svelte';
import { fakeWorker } from '../../providers/fake-worker';
import { FAL_KEY_ITEM } from '../../providers/providers-model';
import { usageAnchor } from './usage-target';

async function flush(times = 6) {
	for (let i = 0; i < times; i++) await new Promise((r) => setTimeout(r, 0));
}

async function withBalance(balance_remaining: number) {
	const worker = fakeWorker(
		{},
		{
			'GET /usage/limits': () => ({
				providers: [{ provider_id: 'fal-ai', credits: { balance_remaining }, fetched_at: null }]
			})
		}
	);
	vi.stubGlobal('fetch', worker.fetch);
	await providers.refreshAll();
	await providers.loadUsage(true);
}

beforeEach(() => {
	vi.clearAllMocks();
	mocks.hydrate.mockResolvedValue(true);
	mocks.checkAuth.mockResolvedValue(undefined);
	providers.clear();
	providerDrafts.list = [];
	providerDrafts.gateways = [];
	settingsNav.reset();
	sessionStorage.clear();
});
afterEach(() => {
	cleanup();
	vi.unstubAllGlobals();
});

const CASES: [number, string, boolean][] = [
	[-2.5, '-$2.50', true],
	[0, '$0.00', true],
	[12.4, '$12.40', false]
];

it.each(CASES)('Usage: balance %s reads %s (warning colour: %s) in the Credit left row', async (raw, text, danger) => {
	await withBalance(raw);
	render(ProviderUsageList);
	await flush();
	const section = document.querySelector<HTMLElement>(`[data-setting-anchor="${usageAnchor(FAL_KEY_ITEM)}"]`)!;
	const value = within(within(section).getByRole('region', { name: 'Balance' })).getByText(text);
	expect(value.classList.contains('danger')).toBe(danger);
	expect(document.body.textContent).not.toContain('$-');
});

it.each(CASES)('Providers: balance %s reads %s (warning colour: %s) in the subtitle, with a link to Usage', async (raw, text, danger) => {
	await withBalance(raw);
	settingsNav.go({ category: 'providers', item: FAL_KEY_ITEM });
	render(ProvidersCollection);
	await flush();
	expect(screen.queryByRole('region', { name: 'Balance' })).toBeNull();
	const subtitle = document.querySelector('.st-dhs')!;
	expect(within(subtitle as HTMLElement).getByText(text).classList.contains('danger')).toBe(danger);
	expect(document.body.textContent).not.toContain('$-');
	screen.getByRole('button', { name: 'See the fal.ai balance in Usage' }).click();
	expect(settingsNav.category).toBe('usage');
});
