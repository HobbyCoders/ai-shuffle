/**
 * The layout store saves the view the app last showed, shared by every tab.
 * Settings comes back from it only where the address agrees, so a link, a
 * reload or Back never shows (or builds history for) a Settings the address
 * does not name.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const STORAGE_KEY = 'ai-shuffle-layout';

/** The view the app last saved, and how this document was loaded onto which address. */
async function load(view: object, type: NavigationTimingType, url: string) {
	localStorage.setItem(STORAGE_KEY, JSON.stringify({ sidebarCollapsed: false, activeView: view }));
	vi.spyOn(performance, 'getEntriesByType').mockReturnValue([{ type } as PerformanceNavigationTiming]);
	window.history.replaceState(window.history.state, '', url);
	vi.resetModules();
	const { layout } = await import('./layout.svelte');
	return layout.getState().activeView;
}

const settings = { type: 'settings', sessionId: null };

describe('restoring Settings from the saved layout', () => {
	beforeEach(() => {
		localStorage.clear();
		sessionStorage.clear();
	});
	afterEach(() => {
		vi.restoreAllMocks();
		window.history.replaceState(null, '', '/');
	});

	it('a plain load of the app reopens Settings', async () => {
		expect(await load(settings, 'navigate', '/')).toMatchObject({ type: 'settings' });
	});

	it('a link to a Settings page leaves it to the address, so a saved phone stack is not built first', async () => {
		expect(await load(settings, 'navigate', '/?settings=voice')).toBeNull();
	});

	it('a reload onto an entry without a Settings address shows no view, not an empty chat that reads as New Chat', async () => {
		expect(await load(settings, 'reload', '/')).toBeNull();
	});

	it('a reload of a Settings address this tab never wrote leaves it to the address', async () => {
		window.history.replaceState({ 'sveltekit:metadata': { historyIndex: 7 } }, '', '/');
		expect(await load(settings, 'reload', '/?settings=providers')).toBeNull();
	});

	it('a reload of the Settings entry this tab addressed restores Settings', async () => {
		window.history.replaceState({ 'sveltekit:metadata': { historyIndex: 8 } }, '', '/');
		sessionStorage.setItem('app-history.addressed', JSON.stringify([8]));
		expect(await load(settings, 'reload', '/?settings=providers')).toMatchObject({ type: 'settings' });
	});

	it('leaves any other saved view alone', async () => {
		expect(await load({ type: 'session', sessionId: 'a' }, 'reload', '/')).toMatchObject({ type: 'session', sessionId: 'a' });
	});
});
