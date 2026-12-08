/**
 * The picker's empty list says why it is empty: the catalog is still loading
 * (a slow phone link can open it before `/models` answers), it could not be
 * loaded, or it loaded with nothing in it. Its own file: the registry starts
 * unhydrated here, and hydration state is module-level.
 */
import { cleanup, render, screen } from '@testing-library/svelte';
import { afterEach, expect, it, vi } from 'vitest';
import ModelPickerPanel from './ModelPickerPanel.svelte';
import { ensureModelRegistryHydrated } from '$lib/constants/models';

const api = vi.hoisted(() => ({ get: vi.fn(), patch: vi.fn(), post: vi.fn() }));
vi.mock('$lib/api/client', () => ({ api }));

const empty = { models: [], providers: [], default: '', legacy_map: {}, claude: { auth_kind: null, plan_type: null } };

afterEach(() => { cleanup(); vi.useRealTimers(); vi.restoreAllMocks(); });

it('tells a loading or unavailable catalog apart from a loaded empty one, updating in place', async () => {
	vi.spyOn(console, 'error').mockImplementation(() => {});
	vi.spyOn(console, 'warn').mockImplementation(() => {});
	vi.useFakeTimers();
	render(ModelPickerPanel, { props: { groups: [], options: [], value: '', onSelect: vi.fn() } });
	// Not loaded yet: the boot read is still out.
	expect(screen.getByText('Loading models…')).toBeTruthy();
	expect(screen.queryByText('No models available')).toBeNull();

	// The boot read and every retry fail.
	api.get.mockRejectedValue(new Error('backend down'));
	await ensureModelRegistryHydrated();
	expect(screen.getByText('Loading models…')).toBeTruthy();
	await vi.advanceTimersByTimeAsync(2000 + 5000 + 15000 + 30000);
	expect(screen.getByText('Models could not be loaded')).toBeTruthy();
	expect(screen.queryByText('No models available')).toBeNull();

	// A later attempt (the socket reconnecting) loads a catalog with nothing in it.
	api.get.mockResolvedValue(empty);
	await ensureModelRegistryHydrated();
	await vi.advanceTimersByTimeAsync(0);
	expect(screen.getByText('No models available')).toBeTruthy();
	expect(screen.queryByText('Loading models…')).toBeNull();
});
