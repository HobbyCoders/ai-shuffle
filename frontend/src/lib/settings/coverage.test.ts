import { cleanup, render } from '@testing-library/svelte';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { tick, type Component } from 'svelte';
import type { DesktopLoginItem } from '$lib/services/desktop';

const native = vi.hoisted(() => ({
	bridge: null as null | { platform: string; loginItem?: DesktopLoginItem }
}));
vi.mock('$lib/services/desktop', async (importOriginal) => ({
	...(await importOriginal<typeof import('$lib/services/desktop')>()),
	get desktop() { return native.bridge; }
}));

vi.mock('$lib/stores/theme.svelte', async () => {
	const { writable } = await import('svelte/store');
	return {
		theme: { setTheme: vi.fn(), setPreset: vi.fn(), current: { preference: 'system', resolved: 'dark', presetId: null } },
		themePreference: writable('system'),
		currentPresetId: writable(null),
		themePresets: []
	};
});
vi.mock('$lib/stores/timezonePreference.svelte', async () => {
	const { writable } = await import('svelte/store');
	return { timezonePreference: { ...writable('local'), load: vi.fn(async () => {}), setTimezone: vi.fn() } };
});

import { assertCategoryCoverage } from './testing/coverage';
import { PREFERENCE_PAGES, COLLECTION_LOADERS, isPreferenceCategory, type CollectionCategory } from '$lib/components/settings/pages/index';
import { CATEGORY_IDS, type CategoryId } from './types';
import { settingsNav } from './navigation.svelte';

afterEach(() => {
	cleanup();
	native.bridge = null;
});

/**
 * Rows that only show in some states, which this bare render (no data, web
 * app, defaults) does not reach. Each page's own test renders them.
 */
const CONDITIONAL_ROWS: Partial<Record<CategoryId, Record<string, string>>> = {
	voice: { 'voice.hotkey': 'only while global voice input is on' },
	cloud: {
		'cloud.link': 'only once the status says the account is not linked',
		'cloud.remoteWorkers': 'only once the Cloud status loaded',
		'cloud.renewal': 'only on a paid plan with a renewal date',
		'cloud.upgrade': 'only when not on a paid plan'
	},
	security: { 'security.runsAs': 'desktop app only' }
};

/**
 * Collections whose entries live on items that only exist with worker data
 * assert their coverage in their own test, which loads that data and opens
 * each item and tab.
 */
const COVERED_WITH_DATA: Partial<Record<CategoryId, string>> = {
	providers: 'components/settings/providers/ProvidersCollection.test.ts',
	learning: 'components/settings/learning/LearningCollection.test.ts'
};

describe('every category page matches the registry', () => {
	const startupAnchor = '[data-setting-anchor="general.startAtSignIn"]';
	const loginItem: DesktopLoginItem = {
		get: async () => 'disabled',
		set: async (enabled) => ({ state: enabled ? 'enabled' : 'disabled', failed: false })
	};

	it.each(['win32', 'darwin'] as const)('general (installed %s with startup support)', async (platform) => {
		native.bridge = { platform, loginItem };
		await assertCategoryCoverage('general', () => render(PREFERENCE_PAGES.general));
	});

	it.each([null, { platform: 'linux' }, { platform: 'win32' }, { platform: 'darwin' }])(
		'general (no startup support: %j)', async (bridge) => {
			native.bridge = bridge;
			await assertCategoryCoverage('general', async () => {
				const result = render(PREFERENCE_PAGES.general);
				await tick();
				expect(result.container.querySelector(startupAnchor)).toBeNull();
				return result;
			}, { skip: { 'general.startAtSignIn': 'only when the native startup capability is present' } });
		}
	);

	for (const category of CATEGORY_IDS) {
		if (category === 'general') continue; // Checked above in both capability states.
		if (COVERED_WITH_DATA[category]) {
			it.skip(`${category} (covered in ${COVERED_WITH_DATA[category]})`, () => {});
			continue;
		}
		it(category, async () => {
			const component: Component = isPreferenceCategory(category)
				? PREFERENCE_PAGES[category]
				: (await COLLECTION_LOADERS[category as CollectionCategory]()).default;
			await assertCategoryCoverage(
				category,
				(where) => {
					// Collections render the place being checked (f0-api.md, Conventions).
					if (!isPreferenceCategory(category)) {
						settingsNav.clearSelection(category);
						settingsNav.go({ category, ...where });
					}
					return render(component).container;
				},
				{ skip: CONDITIONAL_ROWS[category] }
			);
		});
	}
});
