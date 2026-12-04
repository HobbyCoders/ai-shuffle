/**
 * The one history writer: steps land in the order they were asked for, a Back
 * waits for the entry it lands on, and overlay entries (drawer, Settings) close
 * on Back and pop themselves when closed in the app. A fake shallow-routing
 * stack stands in for SvelteKit's pushState/replaceState and the browser.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { page } from '$app/state';

type Entry = Record<string, unknown>;
const h = vi.hoisted(() => ({ stack: [] as Record<string, unknown>[], index: 0, ready: true, urls: [] as string[] }));

vi.mock('$app/navigation', async () => {
	const { page } = await import('$app/state');
	return {
		pushState: async (url: string, state: Entry) => {
			if (!h.ready) throw new Error('router not ready');
			h.stack = [...h.stack.slice(0, h.index + 1), state];
			h.index = h.stack.length - 1;
			h.urls.push(url);
			page.state = state;
		},
		replaceState: async (url: string, state: Entry) => {
			if (!h.ready) throw new Error('router not ready');
			h.stack[h.index] = state;
			h.urls.push(url);
			page.state = state;
		}
	};
});

import {
	addressedHere,
	addressFor,
	addressRule,
	appHistory,
	baseHistoryState,
	claimOverlayEntry,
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
	h.urls = [];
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

	it('pops the pages it pushed above its own entry together with it, counted by the entry it leaves', async () => {
		const depth = vi.fn((current: Entry) => Number(current.pagesAbove ?? 0));
		const settings = overlayEntry('settingsShown', vi.fn(), { depth, navigation: true });
		const drawer = overlayEntry('drawerOpen', vi.fn());
		settings.opened();
		await appHistory.settled();
		await appHistory.push((current) => ({ ...current, pagesAbove: 1 }));
		drawer.opened();
		await appHistory.settled();
		settings.dismissed();
		await appHistory.settled();
		// The drawer over it went first; the count came from Settings' own top page.
		expect(history.back).toHaveBeenCalledOnce();
		expect(history.go).toHaveBeenCalledExactlyOnceWith(-2);
		expect(depth).toHaveBeenCalledExactlyOnceWith({ settingsShown: true, pagesAbove: 1 });
		expect(page.state).toEqual({ chatSession: 'a' });
	});

	it('after a reload onto its pages, claimed once its owner writes the entry back, it pops them all when closed in the app', async () => {
		h.stack = [{ chatSession: 'a' }, { settingsShown: true }, { settingsShown: true, pagesAbove: 1 }, { settingsShown: true, pagesAbove: 2 }];
		h.index = 3;
		page.state = {} as App.PageState; // SvelteKit empties the reloaded entry
		const settings = overlayEntry('settingsShown', vi.fn(), { depth: (current) => Number(current.pagesAbove ?? 0), navigation: true });
		await appHistory.replace(() => ({ settingsShown: true, pagesAbove: 2 }));
		claimOverlayEntry('settingsShown');
		expect(settings.live).toBe(true);
		expect(h.stack).toHaveLength(4); // its own entry, not a new one

		settings.dismissed();
		await appHistory.settled();
		expect(history.go).toHaveBeenCalledExactlyOnceWith(-3);
		expect(page.state).toEqual({ chatSession: 'a' });
	});

	it('a cover overlay cannot be claimed: two drawers share its marker', () => {
		const drawer = overlayEntry('drawerOpen', vi.fn());
		claimOverlayEntry('drawerOpen');
		expect(drawer.live).toBe(false);
	});

	it('Forward onto the entry of an overlay Back closed shows it again, adding no entry', async () => {
		let shown = false;
		const close = vi.fn(() => {
			shown = false;
		});
		const settings = overlayEntry('settingsShown', close, {
			navigation: true,
			reopen: () => {
				shown = true;
				settings.opened(); // the open the reopen causes
				return true;
			}
		});
		try {
			settings.opened();
			shown = true;
			await appHistory.settled();
			readerSteps(-1);
			expect(shown).toBe(false);

			readerSteps(1);
			expect(shown).toBe(true);
			expect(settings.live).toBe(true);
			await appHistory.settled();
			expect(h.stack).toEqual([{ chatSession: 'a' }, { settingsShown: true }]);
			// Not a dead stop: Back from it closes Settings again.
			readerSteps(-1);
			expect(close).toHaveBeenCalledTimes(2);
		} finally {
			settings.release();
		}
	});

	it('a shell’s own overlay claims its entry before an older one with the same marker', async () => {
		const older = vi.fn(() => true);
		const newer = vi.fn(() => true);
		const web = overlayEntry('drawerOpen', vi.fn(), { reopen: older });
		const shell = overlayEntry('drawerOpen', vi.fn(), { reopen: newer });
		try {
			h.stack.push({ chatSession: 'a', drawerOpen: true });
			readerSteps(1);
			expect(newer).toHaveBeenCalledOnce();
			expect(older).not.toHaveBeenCalled();
			expect(shell.live).toBe(true);
			expect(web.live).toBe(false);
		} finally {
			web.release();
			shell.release();
		}
	});

	it('an overlay that cannot show again stays closed', async () => {
		const drawer = overlayEntry('drawerOpen', vi.fn(), { reopen: () => false });
		try {
			h.stack.push({ chatSession: 'a', drawerOpen: true });
			readerSteps(1);
			expect(drawer.live).toBe(false);
		} finally {
			drawer.release();
		}
	});

	it('opening on its own entry left by a Forward it could not show on takes that entry, so one Back closes it', async () => {
		const close = vi.fn();
		const drawer = overlayEntry('drawerOpen', close, { reopen: () => false });
		try {
			h.stack.push({ chatSession: 'a', drawerOpen: true });
			readerSteps(1);
			drawer.opened();
			await appHistory.settled();
			expect(h.stack).toEqual([{ chatSession: 'a' }, { chatSession: 'a', drawerOpen: true }]);
			expect(drawer.live).toBe(true);
			readerSteps(-1);
			expect(close).toHaveBeenCalledOnce();
			expect(drawer.live).toBe(false);
		} finally {
			drawer.release();
		}
	});

	it('an entry pushed while an overlay is closed does not carry its marker, so closing it later keeps that entry', async () => {
		const close = vi.fn();
		const drawer = overlayEntry('drawerOpen', close, { reopen: () => false });
		try {
			h.stack.push({ chatSession: 'a', drawerOpen: true });
			readerSteps(1);
			// A stacked detail (ViewShell) adds its entry over the one Forward left.
			await appHistory.push((current) => ({ ...current, viewPanelDetail: 'agent' }));
			expect(h.stack.at(-1)).toEqual({ chatSession: 'a', viewPanelDetail: 'agent' });
			drawer.opened();
			await appHistory.settled();
			drawer.dismissed();
			await appHistory.settled();
			expect(page.state).toEqual({ chatSession: 'a', viewPanelDetail: 'agent' });
			expect(close).not.toHaveBeenCalled();
		} finally {
			drawer.release();
		}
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

	it('adopt takes over the entry the page reloaded on, pushing nothing, and Back from it closes the overlay', async () => {
		// A reload with the overlay showing again: the entry it was on survives,
		// emptied by the router, with the page it was opened over still under it.
		h.stack = [{ chatSession: 'a' }, {}];
		h.index = 1;
		page.state = h.stack[1];
		const close = vi.fn();
		const sheet = overlayEntry('sheetOpen', close);
		sheet.adopt();
		expect(sheet.live).toBe(true);
		await appHistory.settled();
		expect(h.stack).toEqual([{ chatSession: 'a' }, { sheetOpen: true }]);

		sheet.adopt(); // already its own: nothing more
		await appHistory.settled();
		expect(h.stack).toHaveLength(2);

		readerSteps(-1);
		expect(close).toHaveBeenCalledOnce();
		expect(sheet.live).toBe(false);
	});

	it('adopt leaves the overlay closed when the router could not write its entry', async () => {
		h.ready = false;
		const sheet = overlayEntry('sheetOpen', vi.fn());
		sheet.adopt();
		await appHistory.settled();
		expect(sheet.live).toBe(false);
	});
});

describe('addresses', () => {
	addressRule(['place'], (state) => (typeof state.place === 'string' ? { place: state.place } : null));
	afterEach(() => window.history.replaceState(null, '', '/'));

	it('an entry gets the address its state names, and an entry without one loses it', () => {
		window.history.replaceState(null, '', '/?keep=1');
		expect(addressFor({ place: 'usage' })).toBe('/?keep=1&place=usage');
		window.history.replaceState(null, '', '/?keep=1&place=usage');
		expect(addressFor({ place: 'usage' })).toBe('');
		expect(addressFor({ place: 'files' })).toBe('/?keep=1&place=files');
		expect(addressFor({ chatSession: 'a' })).toBe('/?keep=1');
	});

	it('writes each entry with its address', async () => {
		await appHistory.push((current) => ({ ...current, place: 'usage' }));
		await appHistory.replace(() => ({ chatSession: 'a' }));
		expect(h.urls).toEqual(['/?place=usage', '']);
	});

	it('readdress gives the current entry its address and nothing else: same state, no step, nothing held', async () => {
		h.stack = [{ place: 'usage' }];
		const state = h.stack[0];
		page.state = state;
		window.history.replaceState({ router: 'meta' }, '', '/');
		const done = appHistory.readdress();
		expect(appHistory.busy).toBe(false);
		expect(await done).toBe(true);
		expect(window.location.search).toBe('?place=usage');
		expect(window.history.state).toEqual({ router: 'meta' });
		expect(page.state).toEqual(state);
		expect(h.urls).toEqual([]);

		expect(await appHistory.readdress()).toBe(false);
	});

	it('readdress waits for a step in flight, then names the entry that step landed on', async () => {
		// The mocked router leaves the address bar alone, so the entry the push
		// landed on still needs its address when readdress runs.
		const replace = vi.spyOn(window.history, 'replaceState');
		const pushed = appHistory.push((current) => ({ ...current, place: 'files' }));
		const done = [appHistory.readdress(), appHistory.readdress()];
		// Not a step of its own: nothing after it waits for it.
		const after = appHistory.push((current) => ({ ...current, place: 'usage' }));
		expect(window.location.search).toBe('');
		await Promise.all([pushed, after]);
		expect(await Promise.all(done)).toEqual([true, true]);
		expect(replace).toHaveBeenCalledOnce();
		expect(window.location.search).toBe('?place=usage');
	});

	it('readdress asked for in the change that also closes an overlay names the entry the pop lands on, never the one it leaves', async () => {
		// A wide Settings page picked from the web drawer: the page switch asks
		// for its address, then the drawer's close (queued once that change has
		// finished) pops the drawer's entry. Rewriting the drawer's entry first
		// showed the new page, then the old one again under it, then the new one.
		let shown = 'general';
		addressRule(['page'], (state) => (state.pageShown ? { page: shown } : null));
		h.stack = [{ pageShown: true }, { pageShown: true, drawer: true }];
		h.index = 1;
		page.state = h.stack[1];
		window.history.replaceState(null, '', '/?page=general');
		const rewrite = window.history.replaceState.bind(window.history);
		const rewroteAt: number[] = [];
		vi.spyOn(window.history, 'replaceState').mockImplementation((data, unused, url) => {
			rewroteAt.push(h.index);
			rewrite(data, unused, url);
		});
		let picked!: Promise<boolean>;
		let closed!: Promise<Entry | null>;
		// One change, in the order the app makes it: the page switch's effect,
		// then the drawer's close.
		queueMicrotask(() => {
			shown = 'providers';
			picked = appHistory.readdress();
		});
		queueMicrotask(() => {
			closed = appHistory.back(1, (current) => !!current.drawer);
		});
		await Promise.resolve();
		expect(await closed).toEqual({ pageShown: true });
		expect(await picked).toBe(true);
		expect(rewroteAt).toEqual([0]);
		expect(window.location.search).toBe('?page=providers');
	});

	it('knows which entries this tab gave an address, by the router’s number for them', async () => {
		/** The router numbers each entry in `history.state`; a reload keeps it. */
		const standOn = (id: number | null) =>
			window.history.replaceState(id === null ? null : { 'sveltekit:metadata': { historyIndex: id } }, '', window.location.href);
		standOn(1);
		await appHistory.replace(() => ({ chatSession: 'a' }));
		expect(addressedHere()).toBe(false);
		await appHistory.replace(() => ({ place: 'usage' }));
		expect(addressedHere()).toBe(true);
		// A rewrite of the address counts too (a wide Settings page switched).
		standOn(2);
		page.state = { place: 'files' } as Entry;
		expect(addressedHere()).toBe(false);
		expect(await appHistory.readdress()).toBe(true);
		expect(addressedHere()).toBe(true);
		// Another entry, such as a link the app never loaded on, was not.
		standOn(3);
		expect(addressedHere()).toBe(false);
		standOn(1);
		expect(addressedHere()).toBe(true);
		// Not numbered yet: nothing can be said for it.
		standOn(null);
		expect(addressedHere()).toBe(false);
	});
});
