/**
 * Every chat reads out what runs it, for the status line and the tools: the
 * retired assistant home (#371 step 5) was the only chat that dropped access,
 * Away, effort and the context reading.
 */
import { afterAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen, waitFor } from '@testing-library/svelte';
import { activeSession } from '$lib/stores/active-session';
import { appMode } from '$lib/stores/sessionMode.svelte';
import ControlsDock from './ControlsDock.svelte';
import '../../test-stubs/composer-dom';
import { api } from '$lib/api/client';
import { getModels, hydrateModelRegistry } from '$lib/constants/models';

vi.hoisted(() => {
	vi.stubGlobal('fetch', vi.fn().mockResolvedValue({ ok: false, status: 404, json: vi.fn().mockResolvedValue({}) }));
});

vi.mock('$lib/api/client', async (importOriginal) => {
	const actual = await importOriginal<Record<string, unknown>>();
	return { ...actual, getUsageLimits: vi.fn().mockResolvedValue({ available: false, buckets: {}, provider_buckets: {} }) };
});

beforeEach(async () => {
	appMode.set('code');
	activeSession.newChat();
	const registryGet = vi.spyOn(api, 'get').mockResolvedValue({ models: getModels(), providers: [], claude: { auth_kind: 'subscription', plan_type: null } });
	await hydrateModelRegistry();
	registryGet.mockRestore();
});
afterAll(() => vi.unstubAllGlobals());

describe('ControlsDock in every chat', () => {
	it('says the model, the access, the effort, Away and the context', async () => {
		const onSetupChange = vi.fn();
		const onUsageChange = vi.fn();
		render(ControlsDock, { props: { onSetupChange, onUsageChange } });
		await waitFor(() => expect(onSetupChange.mock.lastCall?.[0].model).toBeTruthy());
		const setup = onSetupChange.mock.lastCall![0];
		expect(setup.accessMode).toBeTruthy();
		expect(setup.effortOptions.length).toBeGreaterThan(0);
		expect(setup.away).toBe(false);
		expect(onUsageChange).toHaveBeenCalled();
	});

	it('opens a list next to its opener on a desktop, with no scrim, and Escape closes it', async () => {
		const onSheetOpenChange = vi.fn();
		const { component } = render(ControlsDock, { props: { onSheetOpenChange } });
		component.setMobileSheet('permissions');
		const list = await screen.findByRole('dialog', { name: /permission/i });
		expect(list.classList.contains('floating')).toBe(true);
		expect(list.hasAttribute('aria-modal')).toBe(false);
		expect(document.querySelector('.mcp-scrim')).toBeNull();
		await fireEvent.keyDown(window, { key: 'Escape' });
		await waitFor(() => expect(onSheetOpenChange).toHaveBeenLastCalledWith(null));
	});
});
