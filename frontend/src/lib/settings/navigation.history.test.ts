/**
 * Settings and chat links share one browser history. A fake shallow-routing
 * stack stands in for SvelteKit's pushState/replaceState, and Back or Forward
 * replays an entry through both followers, as SettingsShell and AppPage do.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { writable, get, type Writable } from 'svelte/store';
import { page } from '$app/state';

type Entry = Record<string, unknown>;
const h = vi.hoisted(() => ({ stack: [] as Record<string, unknown>[], urls: [] as string[], index: 0 }));
/**
 * SvelteKit numbers every entry and keeps that number across a reload; the
 * browser keeps each entry's address ('' from the app: the address stays).
 */
const numberEntry = vi.hoisted(() => () =>
	history.replaceState({ 'sveltekit:metadata': { historyIndex: 1000 + h.index } }, '', h.urls[h.index] || undefined));
const active = vi.hoisted(() => ({ store: null as unknown as ReturnType<typeof writable<{ sessionId: string | null }>> }));

vi.mock('$app/navigation', async () => {
	const { page } = await import('$app/state');
	return {
		goto: vi.fn(),
		pushState: (url: string, state: Entry) => {
			const here = `${location.pathname}${location.search}`;
			h.stack = [...h.stack.slice(0, h.index + 1), state];
			h.urls = [...h.urls.slice(0, h.index + 1), url || here];
			h.index = h.stack.length - 1;
			page.state = state;
			numberEntry();
		},
		replaceState: (url: string, state: Entry) => {
			h.stack[h.index] = state;
			if (url) h.urls[h.index] = url;
			page.state = state;
			numberEntry();
		}
	};
});
vi.mock('$lib/stores/active-session', async () => {
	const { writable } = await import('svelte/store');
	active.store = writable<{ sessionId: string | null }>({ sessionId: null });
	return {
		activeSession: {
			subscribe: active.store.subscribe,
			switchSession: (id: string) => active.store.set({ sessionId: id })
		}
	};
});
vi.mock('$lib/stores/layout.svelte', async () => {
	const { writable } = await import('svelte/store');
	return {
		activeView: writable(null),
		layout: {
			current: { sidebarOverlay: false, sidebarCollapsed: true },
			openChat: vi.fn(), setSidebarCollapsed: vi.fn(), openFeaturePage: vi.fn(), clearFeatureItemId: vi.fn()
		}
	};
});
vi.mock('$lib/stores/app-data.svelte', () => ({ appData: { current: { sessions: [] } } }));

import { followChatHistory, openSession, openSessionFromList } from '$lib/services/session-navigation';
import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { settingsNav, SettingsNavigation } from './navigation.svelte';
import { appHistory, overlayEntry, resetAppHistoryForTests, type OverlayEntry } from '$lib/navigation/app-history.svelte';
import { activeView } from '$lib/stores/layout.svelte';

let nav: SettingsNavigation = settingsNav;

/**
 * Land on an entry the way the app does; a stale entry can move again. Like
 * SettingsShell, Settings skips a Settings entry the app's own step lands on
 * (the step that asked for it applies it).
 */
function land(delta: number, settingsOnScreen = true) {
	h.index += delta;
	page.state = h.stack[h.index];
	numberEntry();
	if (!(appHistory.busy && here().settingsOpen)) nav.followHistory(page.state as never, settingsOnScreen);
	followChatHistory(page.state);
}
const openChat = () => get(active.store).sessionId;
const here = () => page.state as Entry;
const settled = () => appHistory.settled();

beforeEach(() => {
	resetAppHistoryForTests();
	h.stack = [{}];
	h.urls = ['/'];
	h.index = 0;
	page.state = {};
	numberEntry();
	nav = settingsNav;
	active.store.set({ sessionId: null });
	settingsNav.reset();
	sessionStorage.clear();
	vi.spyOn(history, 'go').mockImplementation((delta = 0) => land(delta));
	vi.spyOn(history, 'back').mockImplementation(() => land(-1));
});

describe('Settings and chat in one history', () => {
	/** Chat A, a phone-width Settings page, then a sidebar pick of chat B. */
	async function chatBOverSettingsPage() {
		openSession('chat-a');
		settingsNav.stacked = true;
		settingsNav.selectCategory('security');
		openSessionFromList('chat-b');
		await settled();
		settingsNav.followHistory(here() as never, false);
		expect(h.stack.map((entry) => entry.chatSession)).toEqual([undefined, 'chat-a', 'chat-b']);
		expect(here().settingsView).toBeUndefined(); // a chat entry never copies Settings' place
	}
	/** Builds before the shared history service copied Settings' place onto chat entries. */
	const copiedPlace = { settingsView: 'page', settingsDepth: 1, settingsCategory: 'security' };

	it('narrowing on a chat entry leaves it alone, so Back and Forward still reach both chats', async () => {
		await chatBOverSettingsPage();
		const chatEntry = { ...here() };

		settingsNav.stacked = false;
		settingsNav.selectCategory('cloud');
		settingsNav.stacked = true;
		settingsNav.startStack(here() as never);
		await settled();

		expect(h.stack[2]).toEqual(chatEntry);
		expect(h.stack).toHaveLength(4);
		expect(here()).toMatchObject({ settingsView: 'page', settingsCategory: 'cloud', settingsDepth: 1 });
		expect(here().chatSession).toBeUndefined();

		land(-1); // off the new Settings page, onto chat B's entry: the list
		expect(settingsNav.view).toBe('index');
		expect(settingsNav.depth).toBe(0);
		expect(openChat()).toBe('chat-b');

		land(-1);
		expect(openChat()).toBe('chat-a');
		land(+1);
		expect(openChat()).toBe('chat-b');
	});

	it('a chat entry is never read as a Settings position when Settings is on screen', async () => {
		await chatBOverSettingsPage();
		settingsNav.followHistory({ ...here(), ...copiedPlace } as never);
		expect(settingsNav.view).toBe('index');
		expect(settingsNav.depth).toBe(0);
	});

	it('a reload on a chat entry does not adopt the Settings position it copied', async () => {
		await chatBOverSettingsPage();
		settingsNav.selectCategory('security');
		await settled();
		h.stack.length = 3;
		h.index = 2;
		h.stack[2] = { ...h.stack[2], ...copiedPlace };
		page.state = h.stack[2];
		settingsNav.startStack(here() as never);
		await settled();
		expect(h.stack).toHaveLength(4);
		expect(settingsNav.depth).toBe(1);
	});

	it('the phone drawer over a Settings page keeps the reader on that page', async () => {
		settingsNav.stacked = true;
		settingsNav.selectCategory('security');
		await settled();
		settingsNav.followHistory({ ...here(), mobileDrawer: true } as never);
		expect(settingsNav.view).toBe('page');
		expect(settingsNav.depth).toBe(1);
	});

	it('never rewrites an entry Settings left behind: it adds one above and Back skips the old', async () => {
		settingsNav.stacked = true;
		settingsNav.selectCategory('security');
		settingsNav.selectCategory('voice');
		await settled();
		const left = h.stack.map((entry) => ({ ...entry }));

		settingsNav.stacked = false;
		settingsNav.selectCategory('cloud');
		settingsNav.stacked = true;
		settingsNav.startStack(here() as never);
		await settled();

		expect(h.stack.slice(0, left.length)).toEqual(left);
		expect(here()).toMatchObject({ settingsCategory: 'cloud', settingsDepth: 3, settingsStaleBelow: 3 });

		land(-1);
		await settled();
		expect(h.index).toBe(0);
		expect(settingsNav.view).toBe('index');
		expect(settingsNav.category).toBe('cloud');
	});

	it('a second round of widening and narrowing still skips everything left below', async () => {
		settingsNav.stacked = true;
		settingsNav.selectCategory('security');
		await settled();
		for (const category of ['voice', 'cloud'] as const) {
			settingsNav.stacked = false;
			settingsNav.depth = 0;
			settingsNav.selectCategory(category);
			settingsNav.stacked = true;
			settingsNav.startStack(here() as never);
			await settled();
		}
		expect(h.stack.map((entry) => entry.settingsCategory)).toEqual([undefined, 'security', 'voice', 'cloud']);

		land(-1);
		await settled();
		expect(h.index).toBe(0);
		expect(settingsNav.view).toBe('index');
		expect(settingsNav.category).toBe('cloud');
	});

	it('Settings closed on a leftover entry: the next pick still skips it on Back', async () => {
		settingsNav.stacked = true;
		settingsNav.selectCategory('security');
		await settled();
		settingsNav.forgetPlace();
		const reopened = here();
		settingsNav.view = 'index';

		settingsNav.startStack(reopened as never);
		expect(settingsNav.view).toBe('index');
		expect(settingsNav.depth).toBe(1);

		settingsNav.selectCategory('cloud');
		await settled();
		expect(here()).toMatchObject({ settingsCategory: 'cloud', settingsDepth: 2 });
		land(-1);
		await settled();
		expect(h.index).toBe(0);
		expect(settingsNav.view).toBe('index');
	});

	it('the on-screen Back applies the step it lands on, which the shell skips', async () => {
		settingsNav.stacked = true;
		settingsNav.selectCategory('devices');
		settingsNav.selectItem('w-1');
		await settled();
		expect(settingsNav.view).toBe('detail');
		settingsNav.back();
		await settled();
		expect(h.index).toBe(1);
		expect(settingsNav.view).toBe('page');
		expect(settingsNav.depth).toBe(1);
		settingsNav.showIndex();
		await settled();
		expect(h.index).toBe(0);
		expect(settingsNav.view).toBe('index');
		expect(settingsNav.depth).toBe(0);
	});
});

describe('a reload, which SvelteKit answers by emptying the current entry', () => {
	/**
	 * A new document: the entry loses its state, Settings restores from storage.
	 * `marked`: the layout took the entry back for Settings before the shell
	 * started its stack (`openSettingsAddress` on a reload).
	 */
	async function reload({ marked = false } = {}) {
		h.stack[h.index] = marked ? { settingsOpen: true } : {};
		page.state = h.stack[h.index];
		nav = new SettingsNavigation();
		nav.stacked = true;
		nav.startStack(page.state as never);
		await settled();
	}

	async function atClaudeDetail() {
		settingsNav.stacked = true;
		settingsNav.resetStack('index');
		settingsNav.go({ category: 'providers', item: 'claude:subscription' });
		await settled();
		expect(h.stack).toHaveLength(3);
	}

	it('stays on its entry and Back walks out through the list', async () => {
		await atClaudeDetail();
		const detail = { ...here() };

		await reload();

		expect(h.stack).toHaveLength(3);
		expect(here()).toEqual(detail);
		expect(nav.view).toBe('detail');
		expect(nav.depth).toBe(2);
		land(-1);
		expect(nav.view).toBe('page');
		land(-1);
		expect(nav.view).toBe('index');
		expect(h.index).toBe(0); // the next Back leaves Settings
	});

	it('stays on its entry when the layout already marked it as Settings’ own, adding no step', async () => {
		await atClaudeDetail();
		const detail = { ...here() };

		await reload({ marked: true });

		expect(h.stack).toHaveLength(3);
		expect(here()).toEqual(detail);
		expect(nav.view).toBe('detail');
		land(-1);
		land(-1);
		expect(nav.view).toBe('index');
		expect(h.index).toBe(0);
	});

	it('Back into the app onto an earlier page of this tab opens that page, though Settings moved on since', async () => {
		await atClaudeDetail();
		const detail = { ...here() };
		const at = h.index;
		// Settings moved on before a new document took over the tab (a link).
		settingsNav.selectCategory('general');
		await settled();
		expect(h.stack).toHaveLength(4);
		// Back straight to the provider's entry loads it as a new document.
		const traversal = vi.spyOn(performance, 'getEntriesByType').mockReturnValue([{ type: 'back_forward' }] as never);
		try {
			h.index = at;
			numberEntry();
			await reload();
		} finally {
			traversal.mockRestore();
		}
		expect(nav.view).toBe('detail');
		expect(nav.category).toBe('providers');
		expect(nav.selectedItem('providers')).toBe('claude:subscription');
		expect(here()).toEqual(detail);
		expect(h.stack).toHaveLength(4); // nothing pushed
		land(-1);
		expect(nav.view).toBe('page');
	});

	it('Back into the app onto the list a link pushed with its detail opens the list and keeps Forward', async () => {
		// One link pushes the list and its detail together.
		await atClaudeDetail();
		const list = { ...h.stack[1] };
		const detail = { ...h.stack[2] };
		// Another document takes over the tab above the detail (a link to the index).
		h.stack = [...h.stack, {}];
		h.urls = [...h.urls, '/?settings='];
		h.index = 3;
		numberEntry();
		// Back straight to the list's entry loads it as a new document.
		const traversal = vi.spyOn(performance, 'getEntriesByType').mockReturnValue([{ type: 'back_forward' }] as never);
		try {
			h.index = 1;
			numberEntry();
			await reload();
		} finally {
			traversal.mockRestore();
		}
		expect(nav.view).toBe('page');
		expect(nav.category).toBe('providers');
		expect(here()).toEqual(list);
		expect(h.stack).toHaveLength(4); // nothing pushed: Forward is whole
		land(+1);
		expect(here()).toEqual(detail);
		expect(nav.view).toBe('detail');
		expect(nav.selectedItem('providers')).toBe('claude:subscription');
	});

	it('side by side, a page Back brings into the app opens as its address names it, not as the tab left it', () => {
		const traversal = vi.spyOn(performance, 'getEntriesByType').mockReturnValue([{ type: 'back_forward' }] as never);
		try {
			sessionStorage.setItem('settings.nav', JSON.stringify({ category: 'general', selected: { providers: 'anthropic' } }));
			h.urls[h.index] = '/?settings=providers';
			numberEntry();
			sessionStorage.setItem('app-history.addressed', JSON.stringify([1000 + h.index]));
			const back = new SettingsNavigation();
			expect(back.category).toBe('providers');
			// The open item would name itself in the address too.
			expect(back.selectedItem('providers')).toBeNull();
			expect(back.address({})).toEqual({ settings: 'providers' });
		} finally {
			traversal.mockRestore();
			h.urls[h.index] = '/';
			numberEntry();
		}
	});

	it('names the reloaded page in the address from the layout’s first write, not the list for a frame', async () => {
		await atClaudeDetail();
		const detail = settingsNav.address(here() as never);
		expect(detail).toEqual({ settings: 'providers', item: 'claude:subscription' });
		// The layout takes the emptied entry back before the shell writes its page onto it.
		h.stack[h.index] = { settingsOpen: true };
		page.state = h.stack[h.index];
		expect(settingsNav.address(page.state as never)).toEqual(detail);
	});

	it('leaves the reloaded entry whole for Forward', async () => {
		await atClaudeDetail();
		await reload();
		land(-1);
		land(+1);
		expect(nav.view).toBe('detail');
		expect(nav.depth).toBe(2);
	});

	it('survives a second reload further down the stack', async () => {
		await atClaudeDetail();
		await reload();
		land(-1);
		await reload();
		expect(h.index).toBe(1); // no new step: the page's own entry was adopted
		expect(nav.view).toBe('page');
		expect(nav.depth).toBe(1);
		land(-1);
		expect(nav.view).toBe('index');
	});

	it('never claims a chat entry, even one carrying copied markers', async () => {
		openSession('chat-a');
		settingsNav.stacked = true;
		settingsNav.selectCategory('security');
		openSessionFromList('chat-b');
		await settled();
		settingsNav.followHistory(here() as never, false);
		expect(here().chatSession).toBe('chat-b');
		const chatEntryAt = h.index;
		// As builds before the shared history service copied them.
		h.stack[chatEntryAt] = { ...here(), settingsView: 'page', settingsDepth: 1, settingsCategory: 'security' };
		page.state = h.stack[chatEntryAt];

		await reload();

		expect(h.stack[chatEntryAt]).toEqual({});
		expect(h.stack).toHaveLength(chatEntryAt + 2);
	});

	it('does not claim an entry whose number it does not know', async () => {
		await atClaudeDetail();
		history.replaceState({ 'sveltekit:metadata': { historyIndex: 5 } }, '');
		await reload();
		expect(h.stack).toHaveLength(5);
	});

	it('reads the number from where SvelteKit still puts it', () => {
		const client = resolve('node_modules/@sveltejs/kit/src/runtime/client');
		expect(readFileSync(`${client}/constants.js`, 'utf8')).toContain("HISTORY_METADATA_KEY = 'sveltekit:metadata'");
		expect(readFileSync(`${client}/client.js`, 'utf8')).toContain('historyIndex: (current_history_index += replace ? 0 : 1)');
	});
});

describe("closing Settings after a reload pops only a stack its overlay pushed", () => {
	/** Settings' overlay as navigation/overlay-history makes it. */
	const settingsOverlay = () =>
		overlayEntry('settingsOpen', vi.fn(), {
			depth: (current) => Number(current.settingsDepth ?? 0),
			navigation: true,
			carries: { settingsOwned: true },
			reopen: () => true
		});
	let overlay: OverlayEntry;

	beforeEach(() => {
		overlay = settingsOverlay();
		(activeView as unknown as Writable<unknown>).set({ type: 'settings' });
	});
	afterEach(() => {
		overlay.release();
		(activeView as unknown as Writable<unknown>).set(null);
	});

	/** A new document: a new overlay with nothing live, and Settings restores its entry by number. */
	async function reloadOnSettings() {
		overlay.release();
		overlay = settingsOverlay();
		h.stack[h.index] = {};
		page.state = {};
		nav = new SettingsNavigation();
		nav.stacked = true;
		nav.startStack(page.state as never);
		await settled();
	}
	/** Settings closed in the app (a New chat): its overlay pops the entries it owns. */
	async function closeSettings() {
		overlay.dismissed();
		await settled();
	}
	/** Settings shown on the page as loaded, on the first entry (its overlay pushed nothing), then Security. */
	async function securityShownAsLoaded() {
		settingsNav.stacked = true;
		settingsNav.startStack(here() as never);
		settingsNav.selectCategory('security');
		await settled();
		expect(here().settingsOwned).toBeUndefined();
	}

	it('opened in the app: its pages carry the mark, and closing it after a reload returns to the chat', async () => {
		openSessionFromList('chat-a');
		await settled();
		overlay.opened();
		settingsNav.stacked = true;
		settingsNav.startStack(here() as never);
		settingsNav.selectCategory('security');
		await settled();
		expect(here()).toMatchObject({ settingsCategory: 'security', settingsOwned: true });

		await reloadOnSettings();
		expect(nav.view).toBe('page');
		expect(overlay.live).toBe(true);
		await closeSettings();
		expect(h.index).toBe(1);
		expect(openChat()).toBe('chat-a');
	});

	it('shown on the page as loaded: Back and Forward inside it leave its pages unmarked', async () => {
		await securityShownAsLoaded();
		land(-1);
		expect(overlay.reopen()).toBe(true); // Forward onto Security's entry shows the overlay
		land(+1);

		await reloadOnSettings();
		expect(overlay.live).toBe(false);
		await closeSettings();
		expect(h.index).toBe(1); // nothing popped: the app keeps the entry under Settings
	});

	it('shown on the page as loaded: a widen and narrow after Forward keeps its pages unmarked', async () => {
		await securityShownAsLoaded();
		land(-1);
		overlay.reopen();
		land(+1);
		settingsNav.stacked = false;
		settingsNav.stacked = true;
		settingsNav.startStack(here() as never); // the same page: its stack is kept
		await settled();
		expect(h.stack).toHaveLength(2);

		await reloadOnSettings();
		expect(overlay.live).toBe(false);
		await closeSettings();
		expect(h.index).toBe(1);
	});

	it('reopened in the app while its one-pane shell stayed mounted: the new visit is the overlay\'s', async () => {
		settingsNav.stacked = true;
		settingsNav.startStack(here() as never); // shown as loaded, at its index
		openSessionFromList('chat-a'); // a chat over it; the shell stays mounted, so no new stack starts
		await settled();
		settingsNav.followHistory(here() as never, false);
		overlay.opened(); // the gear
		settingsNav.selectCategory('security');
		await settled();
		expect(here()).toMatchObject({ settingsCategory: 'security', settingsOwned: true });

		await reloadOnSettings();
		expect(overlay.live).toBe(true);
		await closeSettings();
		expect(h.index).toBe(1);
		expect(openChat()).toBe('chat-a');
	});
});
