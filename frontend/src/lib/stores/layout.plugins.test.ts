/**
 * #1610: plugin management lives in Settings. Ported from main's
 * SettingsCard.plugins test: a "Manage plugins" link (view type `plugins`)
 * opens Settings on Plugins, passing the item through, and never routes to
 * Build.
 */
import { get } from 'svelte/store';
import { describe, expect, it } from 'vitest';
import { activeView, layout } from './layout.svelte';
import { featurePanelKeyForView } from '$lib/components/deck/lazy/panels';

describe('Manage plugins links', () => {
	it('open the Settings view on Plugins with the item', () => {
		layout.openFeaturePage('plugins', 'connection:gmail');
		const view = get(activeView);
		expect(view?.type).toBe('settings');
		expect(Object.fromEntries(new URLSearchParams(view?.itemId ?? ''))).toEqual({
			category: 'plugins',
			item: 'connection:gmail'
		});
	});

	it('route a restored plugins view to the Settings panel, not Build', () => {
		expect(featurePanelKeyForView('plugins')).toBe('settings');
		expect(featurePanelKeyForView('settings')).toBe('settings');
		expect(featurePanelKeyForView('mcp')).toBe('settings');
		expect(featurePanelKeyForView('hooks')).toBe('settings');
		expect(featurePanelKeyForView('profile')).toBe('build');
	});
});
