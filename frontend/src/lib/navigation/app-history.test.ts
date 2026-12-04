/**
 * The one history writer: steps land in the order they were asked for, a Back
 * waits for the entry it lands on, and overlay entries (drawer, Settings) close
 * on Back and pop themselves when closed in the app. A fake shallow-routing
 * stack stands in for SvelteKit's pushState/replaceState and the browser.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { page } from '$app/state';

type Entry = Record<string, unknown>;
const h = vi.hoisted(() => ({ stack: [] as Record<string, unknown>[], index: 0, ready: true }));

vi.mock('$app/navigation', async () => {
	const { page } = await import('$app/state');
	return {
		pushState: async (_url: string, state: Entry) => {
			if (!h.ready) throw new Error('router not ready');
			h.stack = [...h.stack.slice(0, h.index + 1), state];
			h.index = h.stack.length - 1;
			page.state = state;
		},
		replaceState: async (_url: string, state: Entry) => {
			if (!h.ready) throw new Error('router not ready');
			h.stack[h.index] = state;
			page.state = state;
		}
	};
});

import {
	appHistory,
	baseHistoryState,
	followOverlays,
	holdEntry,
	leaveOverlays,
	overlayEntry,
	registerOverlayKeys,
	resetAppHistoryForTests
} from './app-history.svelte';

/** The browser lands on an entry a moment later, as a real traversal does. */
function landLater(delta: number) {
	setTimeout(() => {
		h.index = Math.max(0, Math.min(h.stack.length - 1, h.index + delta));
		page.state = h.stack[h.index];
	}, 5);
}
/** The reader pressed Back or Forward: the router lands, then the followers run. */
function readerSteps(delta: number) {
	h.index = Math.max(0, Math.min(h.stack.length - 1, h.index + delta));
	page.state = h.stack[h.index];
	followOverlays(page.state as Entry);
}

beforeEach(() => {
	resetAppHistoryForTests();
	h.stack = [{ chatSession: 'a' }];
	h.index = 0;
	h.ready = true;
	page.state = h.stack[0];
	vi.spyOn(history, 'back').mockImplementation(() => landLater(-1));
	vi.spyOn(history, 'go').mockImplementation((delta = 0) => landLater(delta));
});
afterEach(() => vi.restoreAllMocks());

describe('appHistory', () => {
	it('writes a step asked for during a Back only after that Back has landed', async () => {
		h.stack = [{ chatSession: 'a' }, { chatSession: 'a', drawer: true }];
		h.index = 1;
		page.state = h.stack[1];
		const back = appHistory.back(1);
		const push = appHistory.push(() => ({ chatSession: 'b' }));
		expect(appHistory.busy).toBe(true);
		expect(await back).toEqual({ chatSession: 'a' });
		expect(await push).toBe(true);
		expect(appHistory.busy).toBe(false);
		// The push replaced the drawer's entry instead of landing under the pop.
		expect(h.stack).toEqual([{ chatSession: 'a' }, { chatSession: 'b' }]);
	});

	it('builds each entry from the state the previous step landed on', async () => {
		void appHistory.push((current) => ({ ...current, sheet: true }));
		await appHistory.push((current) => ({ ...current, page: 'usage' }));
		expect(h.stack.at(-1)).toEqual({ chatSession: 'a', sheet: true, page: 'usage' });
	});

	it('takes no step when the entry it would leave is not the one it was asked for', async () => {
		expect(await appHistory.back(1, (current) => !!current.drawer)).toBeNull();
		expect(history.back).not.toHaveBeenCalled();
	});

	it('steps back several entries in one traversal', async () => {
		await appHistory.push(() => ({ one: true }));
		await appHistory.push(() => ({ two: true }));
		expect(await appHistory.back(2)).toEqual({ chatSession: 'a' });
		expect(history.go).toHaveBeenCalledExactlyOnceWith(-2);
	});

	it('does not stay blocked by a Back the browser never performs', async () => {
		vi.useFakeTimers();
		try {
			vi.mocked(history.back).mockImplementation(() => {});
			const back = appHistory.back(1);
			const push = appHistory.push(() => ({ chatSession: 'b' }));
			await vi.advanceTimersByTimeAsync(5000);
			expect(await back).toBeNull();
			expect(await push).toBe(true);
		} finally {
			vi.useRealTimers();
		}
	});

	it('reports no entry when the router is not ready, and the queue moves on', async () => {
		h.ready = false;
		expect(await appHistory.push(() => ({ chatSession: 'b' }))).toBe(false);
		h.ready = true;
		expect(await appHistory.push(() => ({ chatSession: 'c' }))).toBe(true);
	});

	it('leaves overlay keys out of the base state a chat entry copies', () => {
		registerOverlayKeys('sheetPage');
		page.state = { chatSession: 'a', sheetPage: 'usage' } as App.PageState;
		expect(baseHistoryState()).toEqual({ chatSession: 'a' });
	});
});

describe('overlayEntry', () => {
	it('pushes an entry over the page, closes on Back, and Back again leaves the page', async () => {
		const close = vi.fn();
		const drawer = overlayEntry('drawerOpen', close);
		drawer.opened();
		await appHistory.settled();
		expect(h.stack).toEqual([{ chatSession: 'a' }, { chatSession: 'a', drawerOpen: true }]);

		readerSteps(-1);
		expect(close).toHaveBeenCalledOnce();
		expect(drawer.live).toBe(false);
		readerSteps(-1); // nothing left open to close
		expect(close).toHaveBeenCalledOnce();
	});

	it('pops its own entry when closed in the app, without calling close', async () => {
		const close = vi.fn();
		const drawer = overlayEntry('drawerOpen', close);
		drawer.opened();
		await appHistory.settled();
		drawer.dismissed();
		await appHistory.settled();
		expect(h.index).toBe(0);
		expect(page.state).toEqual({ chatSession: 'a' });
		expect(close).not.toHaveBeenCalled();
	});

	it('pops nothing when its entry is no longer on top', async () => {
		const drawer = overlayEntry('drawerOpen', vi.fn());
		drawer.opened();
		await appHistory.settled();
		page.state = { chatSession: 'b' } as App.PageState; // something else stands on top now
		drawer.dismissed();
		await appHistory.settled();
		expect(history.back).not.toHaveBeenCalled();
	});

	it('ignores page state changes the app itself is making', async () => {
		const close = vi.fn();
		const drawer = overlayEntry('drawerOpen', close);
		drawer.opened();
		await appHistory.settled();
		void appHistory.replace(() => ({ chatSession: 'a' }));
		followOverlays({ chatSession: 'a' });
		expect(close).not.toHaveBeenCalled();
		await appHistory.settled();
	});

	it('is not open when the router could not write its entry', async () => {
		h.ready = false;
		const drawer = overlayEntry('drawerOpen', vi.fn());
		drawer.opened();
		await appHistory.settled();
		expect(drawer.live).toBe(false);
	});

	it('a navigation overlay leaves the others first and starts its own page over the chat', async () => {
		const closeDrawer = vi.fn();
		const drawer = overlayEntry('drawerOpen', closeDrawer);
		const settings = overlayEntry('settingsShown', vi.fn(), { navigation: true });
		drawer.opened();
		await appHistory.settled();

		settings.opened();
		await appHistory.settled();
		expect(h.stack).toEqual([{ chatSession: 'a' }, { settingsShown: true }]);
		expect(drawer.live).toBe(false);
		expect(closeDrawer).not.toHaveBeenCalled(); // the app closed it, not Back
	});

	it('a navigation overlay pops an entry its owner follows itself before adding its own', async () => {
		await appHistory.push((current) => ({ ...current, viewPanelDetail: 'automation' }));
		const leave = vi.fn(() => void appHistory.back(1, (current) => current.viewPanelDetail === 'automation'));
		holdEntry(leave);
		const settings = overlayEntry('settingsShown', vi.fn(), { navigation: true });
		settings.opened();
		await appHistory.settled();
		expect(leave).toHaveBeenCalledOnce();
		expect(h.stack).toEqual([{ chatSession: 'a' }, { settingsShown: true }]);
	});

	it('a released held entry is left alone', async () => {
		const leave = vi.fn();
		const release = holdEntry(leave);
		release();
		leaveOverlays();
		expect(leave).not.toHaveBeenCalled();
	});

	it('pops the pages it pushed above its own entry together with it', async () => {
		let depth = 0;
		const settings = overlayEntry('settingsShown', vi.fn(), { depth: () => depth, navigation: true });
		settings.opened();
		await appHistory.settled();
		await appHistory.push((current) => ({ ...current, settingsView: 'page' }));
		depth = 1;
		settings.dismissed();
		await appHistory.settled();
		expect(history.go).toHaveBeenCalledExactlyOnceWith(-2);
		expect(page.state).toEqual({ chatSession: 'a' });
	});

	it('leaveOverlays closes the overlay opened last first', async () => {
		const order: string[] = [];
		const first = overlayEntry('firstOpen', vi.fn());
		const second = overlayEntry('secondOpen', vi.fn());
		first.opened();
		second.opened();
		await appHistory.settled();
		vi.mocked(history.back).mockImplementation(() => {
			order.push(Object.keys(page.state as Entry).filter((key) => key.endsWith('Open')).join('+'));
			landLater(-1);
		});
		leaveOverlays();
		await appHistory.settled();
		expect(order).toEqual(['firstOpen+secondOpen', 'firstOpen']);
		expect(page.state).toEqual({ chatSession: 'a' });
	});
});
