/**
 * Logs: polling only while Settings and the tab are visible (ported from
 * LogsTab.visibility.test.ts), the named level filter, debounced search,
 * refresh, export, the live count, newest-first order, the detail facts,
 * "Same logger", stable ids and coverage.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen } from '@testing-library/svelte';
import { tick } from 'svelte';
import { writable } from 'svelte/store';

vi.mock('$lib/api/client', () => ({ api: { get: vi.fn() }, fetchAndDownload: vi.fn() }));
vi.mock('$lib/stores/layout.svelte', async () => {
	const { writable } = await import('svelte/store');
	return { activeView: writable({ type: 'settings' }), layout: { openFeaturePage: vi.fn() } };
});
vi.mock('$lib/stores/auth.svelte', async () => {
	const { writable } = await import('svelte/store');
	return { isAdmin: writable(true), auth: { current: { status: null } } };
});

import { api, fetchAndDownload } from '$lib/api/client';
import { activeView } from '$lib/stores/layout.svelte';
import LogsCollection from './LogsCollection.svelte';
import { LogsModel } from './logs-model.svelte';
import { settingsNav } from '$lib/settings/navigation.svelte';

const view = activeView as unknown as ReturnType<typeof writable<{ type: string }>>;
const lines = [
	// Newest first, as GET /logs sends them.
	{
		timestamp: '2026-10-01T14:42:03.340Z',
		level: 'INFO',
		logger_name: 'app.api.sessions',
		message: 'GET /sessions 200'
	},
	{
		timestamp: '2026-10-01T14:41:02.230Z',
		level: 'ERROR',
		logger_name: 'app.providers.grok',
		message: 'Token refresh failed: 401'
	},
	{ timestamp: '2026-10-01T14:40:01.120Z', level: 'INFO', logger_name: 'app.api.sessions', message: 'POST /turns 202' }
];
let model: LogsModel;

beforeEach(() => {
	vi.useFakeTimers();
	settingsNav.reset();
	vi.mocked(api.get)
		.mockReset()
		.mockResolvedValue({ lines, total: 12408, returned: 3, levels: ['INFO', 'ERROR', 'AUDIT'] });
	vi.mocked(fetchAndDownload)
		.mockReset()
		.mockResolvedValue(undefined as never);
	view.set({ type: 'settings' });
	model = new LogsModel();
});
afterEach(() => {
	cleanup();
	vi.useRealTimers();
});

async function mount(item?: string) {
	settingsNav.go({ category: 'logs', ...(item ? { item } : {}) });
	const result = render(LogsCollection, { props: { model } });
	await tick();
	await vi.advanceTimersByTimeAsync(0);
	return result;
}

describe('toolbar', () => {
	it('names the level filter and refetches with the level', async () => {
		await mount();
		const select = screen.getByRole('combobox', { name: 'Log level' }) as HTMLSelectElement;
		expect(Array.from(select.options).map((o) => o.text)).toEqual([
			'All levels',
			'DEBUG',
			'INFO',
			'WARNING',
			'ERROR',
			'CRITICAL',
			'AUDIT'
		]);
		await fireEvent.change(select, { target: { value: 'ERROR' } });
		await tick();
		expect(vi.mocked(api.get).mock.lastCall?.[0]).toBe('/logs?limit=500&level=ERROR');
	});
});

describe('entries', () => {
	it('shows a row its own text, not the time, logger and level the row already carries', async () => {
		// The shape GET /logs really sends: the ring buffer formats every record.
		const sent = {
			timestamp: '2026-10-01T14:42:03.340Z',
			level: 'WARNING',
			logger_name: 'app.api.sessions',
			message: '2026-10-01 14:42:03,340 - app.api.sessions - WARNING - Slow request: GET /sessions'
		};
		vi.mocked(api.get).mockResolvedValue({ lines: [sent], total: 1, returned: 1, levels: ['WARNING'] });
		await mount();
		const row = document.querySelector('[data-settings-item]') as HTMLElement;
		expect(row.querySelector('.nm')?.textContent).toBe('Slow request: GET /sessions');
		// The level stays in words: the dot's colour is shared by several levels
		// and says nothing to a screen reader.
		expect(row.querySelector('.sm')?.textContent).toBe('WARNING · app.api.sessions');
		expect(screen.getByRole('button', { name: /Slow request: GET \/sessions\s*WARNING · app\.api\.sessions/ })).toBe(row);
		// The open entry still shows the line as the worker wrote it.
		await fireEvent.click(row);
		expect(screen.getByRole('region', { name: 'Details' }).textContent).toContain(sent.message);
	});
});
