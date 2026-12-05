/**
 * The layout's overlays (Settings, the web sidebar drawer) as history entries:
 * one layout change can close both, and their entries must then pop top-first.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { page } from '$app/state';

type Entry = Record<string, unknown>;
type LayoutState = { activeView: { type: string; itemId?: string | null } | null; sidebarOverlay: boolean; sidebarCollapsed: boolean };
const h = vi.hoisted(() => ({ stack: [] as Record<string, unknown>[], index: 0, urls: [] as string[] }));
const store = vi.hoisted(() => {
	let state = { activeView: { type: 'session' }, sidebarOverlay: true, sidebarCollapsed: true } as LayoutState;
	const listeners = new Set<(value: LayoutState) => void>();
	return {
		get current() { return state; },
		subscribe(listener: (value: LayoutState) => void) {
			listeners.add(listener);
			listener(state);
			return () => listeners.delete(listener);
		},
		set(next: Partial<LayoutState>) {
			state = { ...state, ...next };
			for (const listener of listeners) listener(state);
		},
		setSidebarCollapsed: vi.fn(),
		openFeaturePage: vi.fn()
	};
});

vi.mock('$app/navigation', async () => {
	const { page } = await import('$app/state');
	return {
		pushState: async (url: string, state: Entry) => {
			h.stack = [...h.stack.slice(0, h.index + 1), state];
			h.index = h.stack.length - 1;
			h.urls.push(url);
			page.state = state as App.PageState;
		},
		replaceState: async (url: string, state: Entry) => {
			h.stack[h.index] = state;
			h.urls.push(url);
			page.state = state as App.PageState;
		}
	};
});
vi.mock('$lib/stores/layout.svelte', () => ({ layout: store }));
vi.mock('$lib/services/session-navigation', () => ({ backToChats: vi.fn() }));

import { appHistory, followOverlays, resetAppHistoryForTests } from './app-history.svelte';
import { installOverlayHistory, openSettingsAddress } from './overlay-history.svelte';
import { backToChats } from '$lib/services/session-navigation';
import { settingsNav } from '$lib/settings/navigation.svelte';

/** The reader's Back or Forward, as the page's follower hears it. */
function browserStep(delta: number) {
	h.index = Math.max(0, Math.min(h.stack.length - 1, h.index + delta));
	page.state = h.stack[h.index] as App.PageState;
	followOverlays(page.state as Entry);
}
const browserBack = () => browserStep(-1);

let uninstall: () => void;
beforeEach(() => {
	resetAppHistoryForTests();
	vi.mocked(backToChats).mockClear();
	store.openFeaturePage.mockClear();
	h.stack = [{ chatSession: 'a' }];
	h.index = 0;
	h.urls = [];
	page.state = h.stack[0] as App.PageState;
	store.set({ activeView: { type: 'session' }, sidebarOverlay: true, sidebarCollapsed: true });
	const land = (delta: number) =>
		setTimeout(() => {
			h.index = Math.max(0, h.index + delta);
			page.state = h.stack[h.index] as App.PageState;
		}, 5);
	vi.spyOn(history, 'back').mockImplementation(() => land(-1));
	vi.spyOn(history, 'go').mockImplementation((delta = 0) => land(delta));
	// The layout acts on what the overlays ask of it, as the real store does.
	store.setSidebarCollapsed.mockImplementation((collapsed: boolean) => store.set({ sidebarCollapsed: collapsed }));
	store.openFeaturePage.mockImplementation((type: string) => store.set({ activeView: { type } }));
	vi.mocked(backToChats).mockImplementation(() => store.set({ activeView: { type: 'session' } }));
	uninstall = installOverlayHistory();
});
afterEach(async () => {
	// Leave nothing open for the next case: the overlays outlive one.
	store.set({ activeView: { type: 'session' }, sidebarCollapsed: true });
	await appHistory.settled();
	uninstall();
	vi.restoreAllMocks();
});

describe('installOverlayHistory', () => {
	it('pops the drawer opened over Settings before Settings when one change closes both', async () => {
		store.set({ activeView: { type: 'settings' } });
		await appHistory.settled();
		store.set({ sidebarCollapsed: false });
		await appHistory.settled();
		expect(h.stack).toEqual([{ chatSession: 'a' }, { settingsOpen: true, settingsOwned: true }, { settingsOpen: true, settingsOwned: true, mobileDrawer: true }]);

		// A feature page opened from the drawer: Settings and the drawer close together.
		store.set({ activeView: { type: 'automations' }, sidebarCollapsed: true });
		await appHistory.settled();
		expect(h.index).toBe(0);
		expect(page.state).toEqual({ chatSession: 'a' });
	});

	it('pops the drawer first when Settings closes before the drawer does', async () => {
		store.set({ activeView: { type: 'settings' } });
		await appHistory.settled();
		store.set({ sidebarCollapsed: false });
		await appHistory.settled();

		// The drawer's More menu opens a feature page, and the drawer closes after.
		store.set({ activeView: { type: 'automations' } });
		store.set({ sidebarCollapsed: true });
		await appHistory.settled();
		expect(h.index).toBe(0);
		expect(page.state).toEqual({ chatSession: 'a' });
	});

	it('Back from Settings returns to the feature page it was opened from', async () => {
		store.set({ activeView: { type: 'automations' } });
		store.set({ activeView: { type: 'settings' } });
		await appHistory.settled();
		expect(h.stack).toEqual([{ chatSession: 'a' }, { settingsOpen: true, settingsOwned: true }]);

		browserBack();
		expect(store.openFeaturePage).toHaveBeenCalledWith('automations');
		expect(backToChats).not.toHaveBeenCalled();
	});

	it('Back from Settings opened over a chat returns to the chat', async () => {
		store.set({ activeView: { type: 'settings' } });
		await appHistory.settled();
		browserBack();
		expect(backToChats).toHaveBeenCalledOnce();
		expect(store.openFeaturePage).not.toHaveBeenCalled();
	});

	it('closing Settings pops its phone pages as its own entry counts them, even after a widening', async () => {
		store.set({ activeView: { type: 'settings' } });
		await appHistory.settled();
		// A phone page (Providers). Widening to two panes then forgets the count
		// on screen, but not in history.
		await appHistory.push((current) => ({ ...current, settingsView: 'page', settingsDepth: 1, settingsCategory: 'integrations' }));
		store.set({ activeView: { type: 'session' } });
		await appHistory.settled();
		expect(history.go).toHaveBeenCalledExactlyOnceWith(-2);
		expect(h.index).toBe(0);
		expect(page.state).toEqual({ chatSession: 'a' });
	});

	it('Settings opened at a target (a search hit, a setup link) takes that page before its entry is written', async () => {
		settingsNav.category = 'general';
		store.set({ activeView: { type: 'settings', itemId: 'category=providers&item=anthropic' } });
		// The entry's address is computed when it is written, from this state.
		expect(settingsNav.category).toBe('providers');
		expect(settingsNav.selectedItem('providers')).toBe('anthropic');
		await appHistory.settled();
	});

	it('Forward onto Settings’ entry opens Settings again, and Back from it closes it again', async () => {
		store.set({ activeView: { type: 'settings' } });
		await appHistory.settled();
		browserBack();
		expect(store.current.activeView?.type).toBe('session');

		browserStep(1);
		expect(store.openFeaturePage).toHaveBeenCalledWith('settings');
		expect(store.current.activeView?.type).toBe('settings');
		await appHistory.settled();
		expect(h.stack).toEqual([{ chatSession: 'a' }, { settingsOpen: true, settingsOwned: true }]);
		expect(h.index).toBe(1);

		browserBack();
		expect(backToChats).toHaveBeenCalledTimes(2);
		expect(store.current.activeView?.type).toBe('session');
	});

	it('Forward onto the drawer’s entry opens the drawer again', async () => {
		store.set({ sidebarCollapsed: false });
		await appHistory.settled();
		browserBack();
		expect(store.current.sidebarCollapsed).toBe(true);

		browserStep(1);
		expect(store.current.sidebarCollapsed).toBe(false);
		await appHistory.settled();
		expect(h.stack).toEqual([{ chatSession: 'a' }, { chatSession: 'a', mobileDrawer: true }]);
		expect(h.index).toBe(1);
	});

	it('a drawer left open when Settings closes under it gets its entry again, over the chat', async () => {
		// The narrow rail: Settings opened with the sidebar panel open over it.
		store.set({ activeView: { type: 'settings' } });
		await appHistory.settled();
		store.set({ sidebarCollapsed: false });
		await appHistory.settled();
		expect(h.stack).toEqual([{ chatSession: 'a' }, { settingsOpen: true, settingsOwned: true }, { settingsOpen: true, settingsOwned: true, mobileDrawer: true }]);

		// The panel's Chats button: Settings closes, the panel stays open.
		store.set({ activeView: { type: 'session' } });
		await Promise.resolve();
		await appHistory.settled();
		expect(h.stack).toEqual([{ chatSession: 'a' }, { chatSession: 'a', mobileDrawer: true }]);
		expect(h.index).toBe(1);

		browserBack();
		expect(store.current.sidebarCollapsed).toBe(true);
		expect(page.state).toEqual({ chatSession: 'a' });
	});

	it('the rail’s Chats button over Settings moves the drawer’s entry over the chat and adds nothing on the way', async () => {
		store.set({ activeView: { type: 'settings' } });
		await appHistory.settled();
		store.set({ sidebarCollapsed: false });
		await appHistory.settled();
		const written = h.urls.length;
		vi.mocked(history.back).mockClear();

		// Opening the chat collapses the list, and the rail shows it again in the
		// same click; the chat itself opens a frame later.
		store.set({ sidebarCollapsed: true });
		store.set({ sidebarCollapsed: false });
		await Promise.resolve();
		store.set({ activeView: { type: 'session' } });
		await Promise.resolve();
		await appHistory.settled();
		expect(h.stack).toEqual([{ chatSession: 'a' }, { chatSession: 'a', mobileDrawer: true }]);
		expect(h.index).toBe(1);
		// The drawer's entry and Settings' popped, and one drawer entry over the chat.
		expect(history.back).toHaveBeenCalledTimes(2);
		expect(h.urls.length - written).toBe(1);
	});

	it('a drawer closed on its own pops its entry once the change has finished', async () => {
		store.set({ sidebarCollapsed: false });
		await appHistory.settled();
		store.set({ sidebarCollapsed: true });
		await Promise.resolve();
		await appHistory.settled();
		expect(h.index).toBe(0);
		expect(page.state).toEqual({ chatSession: 'a' });
	});

	it('a drawer open when Settings opens from the rail gets its entry over Settings’', async () => {
		store.set({ sidebarCollapsed: false });
		await appHistory.settled();
		store.set({ activeView: { type: 'settings' } });
		await Promise.resolve();
		await appHistory.settled();
		expect(h.stack).toEqual([{ chatSession: 'a' }, { settingsOpen: true, settingsOwned: true }, { settingsOpen: true, settingsOwned: true, mobileDrawer: true }]);
	});
});

describe('openSettingsAddress', () => {
	/** How the document was loaded, as the browser reports it. */
	const loadedBy = (type: NavigationTimingType) =>
		vi.spyOn(performance, 'getEntriesByType').mockReturnValue([{ type } as PerformanceNavigationTiming]);
	/** The app loads with Settings already showing (the layout restored it): the first layout call takes no step. */
	function loadOnSettings() {
		uninstall();
		store.set({ activeView: { type: 'settings' } });
		uninstall = installOverlayHistory();
	}
	/**
	 * Earlier, in this tab, the app gave entry `id` a Settings address (the
	 * router numbers entries in `history.state`, which a reload keeps).
	 */
	async function addressedEarlier(id: number) {
		window.history.replaceState({ 'sveltekit:metadata': { historyIndex: id } }, '', window.location.href);
		await appHistory.replace(() => ({ settingsOpen: true }));
	}
	afterEach(() => window.history.replaceState(null, '', '/'));

	it('a link to a Settings page opens it over an entry without the address, so Back closes Settings and stays in the app', async () => {
		loadedBy('navigate');
		window.history.replaceState(null, '', '/?settings=providers&item=anthropic');
		h.stack = [{}];
		page.state = {} as App.PageState;
		openSettingsAddress(window.location.search);
		expect(store.openFeaturePage).toHaveBeenCalledExactlyOnceWith('settings', 'category=providers&item=anthropic');
		await appHistory.settled();
		// The overlay pushed it, so its stack is Settings' own (`settingsOwned`).
		expect(h.stack).toEqual([{}, { settingsOpen: true, settingsOwned: true }]);
		expect(h.urls[0]).toBe('/');

		browserBack();
		expect(backToChats).toHaveBeenCalledOnce();
	});

	it('a link to a page without an item opens its list, not the item last open there', async () => {
		loadedBy('navigate');
		settingsNav.selected.providers = 'anthropic';
		window.history.replaceState(null, '', '/?settings=providers');
		openSettingsAddress(window.location.search);
		expect(settingsNav.category).toBe('providers');
		expect(settingsNav.selectedItem('providers')).toBeNull();
		await appHistory.settled();
	});

	it('a link to the index opens the index, not the phone page this tab last had open', async () => {
		loadedBy('navigate');
		settingsNav.go({ category: 'providers', item: 'anthropic' });
		settingsNav.view = 'detail';
		window.history.replaceState(null, '', '/?settings=');
		openSettingsAddress(window.location.search);
		expect(store.openFeaturePage).toHaveBeenCalledExactlyOnceWith('settings');
		await appHistory.settled();
		// The phone shell mounting starts its stack from the place it remembers.
		settingsNav.startStack(null);
		expect(settingsNav.view).toBe('index');
	});

	it('a reload with Settings showing again takes over its entry and pushes nothing, so Back closes it onto the page under it', async () => {
		loadedBy('reload');
		loadOnSettings();
		await addressedEarlier(41);
		// The router empties the reloaded entry's state; the chat's entry is still under it.
		h.stack = [{ chatSession: 'a' }, {}];
		h.index = 1;
		page.state = {} as App.PageState;
		openSettingsAddress('?settings=general');
		await appHistory.settled();
		expect(h.stack).toEqual([{ chatSession: 'a' }, { settingsOpen: true }]);
		expect(store.openFeaturePage).not.toHaveBeenCalled();

		browserBack();
		expect(backToChats).toHaveBeenCalledOnce();
	});

	it('a reload onto this tab’s Settings takes over its entry even when another tab left the shared layout on a chat', async () => {
		loadedBy('reload');
		await addressedEarlier(42);
		// The layout restored the chat another tab opened since; this tab's entry names Settings.
		h.stack = [{ chatSession: 'a' }, {}];
		h.index = 1;
		page.state = {} as App.PageState;
		openSettingsAddress('?settings=providers&item=provider%3Aclaude');
		await appHistory.settled();
		expect(h.stack).toEqual([{ chatSession: 'a' }, { settingsOpen: true }]);
		// Shown again, adding no entry; Settings brings back its own place.
		expect(store.openFeaturePage).toHaveBeenCalledExactlyOnceWith('settings');

		browserBack();
		expect(backToChats).toHaveBeenCalledOnce();
	});

	it('a reload of a link the app never loaded on opens the link’s page, though another tab left the shared layout on a chat', async () => {
		loadedBy('reload');
		// Another entry of this tab has a Settings address; this one only has the link's.
		await addressedEarlier(43);
		window.history.replaceState({ 'sveltekit:metadata': { historyIndex: 44 } }, '', '/?settings=providers&item=provider%3Aclaude');
		h.stack = [{}];
		h.index = 0;
		page.state = {} as App.PageState;
		openSettingsAddress(window.location.search);
		expect(store.openFeaturePage).toHaveBeenCalledExactlyOnceWith('settings', 'category=providers&item=provider%3Aclaude');
		await appHistory.settled();
		expect(h.stack).toEqual([{}, { settingsOpen: true, settingsOwned: true }]);

		browserBack();
		expect(backToChats).toHaveBeenCalledOnce();
	});

	it('a reload onto an entry of this tab outside Settings closes Settings, though another tab left the shared layout on Settings', async () => {
		loadedBy('reload');
		loadOnSettings();
		h.stack = [{ chatSession: 'a' }, {}];
		h.index = 1;
		page.state = {} as App.PageState;
		openSettingsAddress('');
		await appHistory.settled();
		// Every Settings entry carries its address: this one has none, so it is the chat's.
		expect(backToChats).toHaveBeenCalledOnce();
		expect(h.stack).toEqual([{ chatSession: 'a' }, {}]);
	});

	it('Back pressed while a reload starts lands without an address, so Settings stays closed', async () => {
		loadedBy('back_forward');
		loadOnSettings();
		h.stack = [{}];
		page.state = {} as App.PageState;
		openSettingsAddress('');
		await appHistory.settled();
		expect(backToChats).toHaveBeenCalledOnce();
		expect(h.stack).toEqual([{}]);
	});

	it('Settings restored on a fresh visit gets an entry of its own, so Back closes it without leaving the app', async () => {
		loadedBy('navigate');
		loadOnSettings();
		h.stack = [{}];
		page.state = {} as App.PageState;
		openSettingsAddress('');
		await appHistory.settled();
		expect(h.stack).toEqual([{}, { settingsOpen: true, settingsOwned: true }]);
		expect(store.openFeaturePage).not.toHaveBeenCalled();

		browserBack();
		expect(backToChats).toHaveBeenCalledOnce();
	});

	it('the reader’s own choice during boot outranks the address, which only comes off', async () => {
		loadedBy('navigate');
		window.history.replaceState(null, '', '/?settings=providers');
		openSettingsAddress(window.location.search, true);
		await appHistory.settled();
		expect(store.openFeaturePage).not.toHaveBeenCalled();
		expect(h.stack).toEqual([{ chatSession: 'a' }]);
		expect(window.location.search).toBe('');
	});
});
