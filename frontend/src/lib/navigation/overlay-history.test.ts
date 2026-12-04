/**
 * The layout's overlays (Settings, the web sidebar drawer) as history entries:
 * one layout change can close both, and their entries must then pop top-first.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { page } from '$app/state';

type Entry = Record<string, unknown>;
type LayoutState = { activeView: { type: string } | null; sidebarOverlay: boolean; sidebarCollapsed: boolean };
const h = vi.hoisted(() => ({ stack: [] as Record<string, unknown>[], index: 0 }));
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
		pushState: async (_url: string, state: Entry) => {
			h.stack = [...h.stack.slice(0, h.index + 1), state];
			h.index = h.stack.length - 1;
			page.state = state as App.PageState;
		},
		replaceState: async (_url: string, state: Entry) => {
			h.stack[h.index] = state;
			page.state = state as App.PageState;
		}
	};
});
vi.mock('$lib/stores/layout.svelte', () => ({ layout: store }));
vi.mock('$lib/settings/navigation.svelte', () => ({ settingsNav: { stacked: false, depth: 0 } }));
vi.mock('$lib/services/session-navigation', () => ({ backToChats: vi.fn() }));

import { appHistory, followOverlays, resetAppHistoryForTests } from './app-history.svelte';
import { installOverlayHistory } from './overlay-history.svelte';
import { backToChats } from '$lib/services/session-navigation';

/** The reader's Back, as the page's follower hears it. */
function browserBack() {
	h.index = Math.max(0, h.index - 1);
	page.state = h.stack[h.index] as App.PageState;
	followOverlays(page.state as Entry);
}

let uninstall: () => void;
beforeEach(() => {
	resetAppHistoryForTests();
	vi.mocked(backToChats).mockClear();
	store.openFeaturePage.mockClear();
	h.stack = [{ chatSession: 'a' }];
	h.index = 0;
	page.state = h.stack[0] as App.PageState;
	store.set({ activeView: { type: 'session' }, sidebarOverlay: true, sidebarCollapsed: true });
	vi.spyOn(history, 'back').mockImplementation(() => {
		setTimeout(() => {
			h.index = Math.max(0, h.index - 1);
			page.state = h.stack[h.index] as App.PageState;
		}, 5);
	});
	uninstall = installOverlayHistory();
});
afterEach(() => {
	uninstall();
	vi.restoreAllMocks();
});

describe('installOverlayHistory', () => {
	it('pops the drawer opened over Settings before Settings when one change closes both', async () => {
		store.set({ activeView: { type: 'settings' } });
		await appHistory.settled();
		store.set({ sidebarCollapsed: false });
		await appHistory.settled();
		expect(h.stack).toEqual([{ chatSession: 'a' }, { settingsOpen: true }, { settingsOpen: true, mobileDrawer: true }]);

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
		expect(h.stack).toEqual([{ chatSession: 'a' }, { settingsOpen: true }]);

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
});
