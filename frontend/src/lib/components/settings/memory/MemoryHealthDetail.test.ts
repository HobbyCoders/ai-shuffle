import { cleanup, render, screen, waitFor } from '@testing-library/svelte';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const transport = vi.hoisted(() => ({ get: vi.fn(), put: vi.fn(), post: vi.fn(), delete: vi.fn(), patch: vi.fn() }));
vi.mock('$lib/api/client', () => ({
	api: transport,
	getErrorMessage: (e: { detail?: string; message?: string }, fallback: string) => e?.detail ?? e?.message ?? fallback,
	isApiError: (e: unknown) => typeof e === 'object' && e !== null && 'status' in e
}));

import MemoryHealthDetail from './MemoryHealthDetail.svelte';
import { memoryHealth as memoryHealthStore } from '$lib/stores/memory-health.svelte';

let memoryHealth: unknown;
const hintOf = (row: HTMLElement) => (row.closest('.st-row') as HTMLElement).querySelector('.st-rh')?.textContent;

beforeEach(() => {
	vi.resetAllMocks();
	memoryHealthStore.reset();
	memoryHealth = { state: 'healthy', checked_at: 1, signals: [], repairs: [] };
	transport.get.mockImplementation(async (path: string) => {
		if (path === '/memory/health') {
			if (memoryHealth instanceof Error) throw memoryHealth;
			return memoryHealth;
		}
		return {};
	});
});
afterEach(() => {
	cleanup();
	memoryHealthStore.reset();
});

describe('Settings > Memory > Memory health', () => {
	it('says when it last checked, with no warning banner (#1042)', async () => {
		memoryHealth = {
			state: 'attention',
			checked_at: Date.now() / 1000 - 12 * 60,
			signals: [
				{ id: 'capacity', label: 'Capacity', state: 'attention', reason: 'Automatic cleanup has recorded 3 permanent deletions of older facts. Recall cannot recover a deleted copy.' }
			],
			repairs: []
		};
		render(MemoryHealthDetail);
		const row = screen.getByTestId('memory-health');
		await waitFor(() => expect(row.textContent).toContain('Needs attention'));
		expect(hintOf(row)).toBe('Checked 12m ago');
		expect(document.querySelector('.st-banner.warn')).toBeNull();
		expect(screen.getByText(/Recall cannot recover a deleted copy\./)).toBeTruthy();
		expect(screen.getByText(/^Last checked /)).toBeTruthy();
	});

	it('is owner only', async () => {
		memoryHealth = Object.assign(new Error('Owner access required'), { status: 403 });
		render(MemoryHealthDetail);
		const row = screen.getByTestId('memory-health');
		await waitFor(() => expect(row.textContent).toContain('Only available to the owner'));
		expect(screen.queryByText('Nothing needs attention')).toBeNull();
		expect(screen.queryByRole('alert')).toBeNull();
	});
});
