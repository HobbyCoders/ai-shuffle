/** A connected app's page around the real account list: what it says about an account follows that account's switch. */
import { afterAll, afterEach, beforeAll, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/svelte';

const account = vi.hoisted(() => ({ active: false, refused: false }));
const row = () => ({ id: 'work', type: 'gmail', name: 'Work', config: {}, events: [], is_active: account.active, status: 'disconnected', failure_count: 0 });
vi.mock('$lib/api/connectors', async (importOriginal) => ({
	...(await importOriginal<typeof import('$lib/api/connectors')>()),
	getConnectors: async () => [row()],
	getConnectorTypes: async () => [{ type: 'gmail', name: 'Gmail', description: 'Email', plugin_id: 'gmail@shuffle-connectors', config_fields: [], triggers: [], actions: [], tools: [] }],
	getConnectorEvents: async () => [],
	activateConnector: async () => {
		account.active = true; // Saved before the account is started.
		if (account.refused) throw { detail: 'Failed to start connector' };
	},
	deactivateConnector: async () => { account.active = false; }
}));
vi.mock('$lib/api/client', async (importOriginal) => ({
	...(await importOriginal<typeof import('$lib/api/client')>()),
	api: { get: async (url: string) => (url.includes('/connections') ? [{ id: 'work', name: 'Work', active: account.active, automations: [] }] : []) }
}));
vi.mock('$lib/api/plugins', () => ({
	getInstalledPlugins: async () => [], getAvailablePlugins: async () => [], getMarketplaces: async () => [],
	getUpdateReport: async () => ({ updates: [], checks: [] }), getAutoUpdateSettings: async () => null
}));
vi.mock('$lib/api/apiUsers', () => ({ getApiUsers: async () => [] }));
vi.mock('$lib/api/installs', () => ({ listInstalls: async () => ({ self_instance_id: 'self', installs: [] }) }));
vi.mock('$lib/stores/notifications', () => ({ notify: vi.fn() }));
vi.mock('$lib/services/watch-resources', () => ({ watchResources: vi.fn() }));

import { settingsNav } from '$lib/settings/navigation.svelte';
import PluginsCollection from './PluginsCollection.svelte';

afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

// jsdom has no Web Animations; the account rows fade. Finish every animation at once.
const proto = Element.prototype as unknown as { animate?: unknown };
const hadAnimate = 'animate' in proto;
beforeAll(() => {
	if (hadAnimate) return;
	proto.animate = () => ({ cancel() {}, currentTime: 0, set onfinish(done: (() => void) | null) { if (done) queueMicrotask(done); } });
});
afterAll(() => { if (!hadAnimate) delete proto.animate; });

it.each([false, true])('"Used by" follows an account switched on and off (start refused: %s)', async (refused) => {
	Object.assign(account, { active: false, refused });
	vi.stubGlobal('matchMedia', () => ({ matches: false, addEventListener() {}, removeEventListener() {} }));
	vi.stubGlobal('ResizeObserver', class { observe() {} disconnect() {} });
	settingsNav.reset();
	settingsNav.go({ category: 'plugins', item: 'connection:gmail' });
	render(PluginsCollection);
	const pane = await screen.findByRole('region', { name: 'Details' });
	await within(pane).findByText('Inactive');
	await fireEvent.click(await within(pane).findByRole('switch', { name: 'Activate Work' }));
	await within(pane).findByText('Active');
	await fireEvent.click(await within(pane).findByRole('switch', { name: 'Deactivate Work' }));
	await waitFor(() => expect(within(pane).getByText('Inactive')).toBeTruthy());
});
