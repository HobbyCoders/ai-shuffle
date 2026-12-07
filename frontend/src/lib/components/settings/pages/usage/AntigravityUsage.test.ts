/**
 * Settings > Usage, Antigravity: a Refresh whose read fails says so inline,
 * and the next successful Refresh clears it. Before, the store swallowed the
 * error and the button just went back to "Refresh".
 */
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen } from '@testing-library/svelte';

const mocks = vi.hoisted(() => ({ getUsageLimits: vi.fn() }));
vi.mock('$lib/api/client', async (importOriginal) => ({
	...(await importOriginal<typeof import('$lib/api/client')>()),
	getUsageLimits: mocks.getUsageLimits
}));
vi.mock('../../providers/antigravity.svelte', () => ({ antigravity: { load: vi.fn(), meta: null } }));

import { providers } from '$lib/stores/providers.svelte';
import AntigravityUsage from './AntigravityUsage.svelte';

const READING = {
	providers: [
		{
			provider_id: 'agy-1',
			status: 'fresh',
			last_success_at: '2026-12-07T12:00:00Z',
			windows: [{ type: 'five_hour', label: '5 hours', utilization: 40 }]
		}
	]
};

async function flush(times = 6) {
	for (let i = 0; i < times; i++) await new Promise((r) => setTimeout(r, 0));
}

beforeEach(() => {
	mocks.getUsageLimits.mockReset();
	providers.clear();
});
afterEach(() => cleanup());

it('says why when Refresh cannot read usage, then clears it on a successful Refresh', async () => {
	render(AntigravityUsage, { rowId: 'agy-1' });
	mocks.getUsageLimits.mockRejectedValueOnce(new TypeError('Failed to fetch'));
	await fireEvent.click(screen.getByRole('button', { name: 'Refresh' }));
	await flush();
	expect(mocks.getUsageLimits).toHaveBeenCalledWith(true);
	expect(screen.getByRole('alert').textContent).toBe('Refresh failed: Failed to fetch');
	expect((screen.getByRole('button', { name: 'Refresh' }) as HTMLButtonElement).disabled).toBe(false);

	mocks.getUsageLimits.mockResolvedValueOnce(READING);
	await fireEvent.click(screen.getByRole('button', { name: 'Refresh' }));
	await flush();
	expect(screen.queryByRole('alert')).toBeNull();
	expect(screen.getByText('60% left')).toBeTruthy();
});

it('keeps the other usage readers quiet: loadUsage still returns null on failure', async () => {
	mocks.getUsageLimits.mockRejectedValueOnce(new TypeError('Failed to fetch'));
	await expect(providers.loadUsage(true)).resolves.toBeNull();
});
