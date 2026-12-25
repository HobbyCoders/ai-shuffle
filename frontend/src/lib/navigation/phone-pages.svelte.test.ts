/**
 * The phone's pages (Agents, Projects, Files, Docs) are Back steps like a
 * picked chat: Back returns to what they were opened over and leaves the app
 * only from the first screen. The web UI adds no entry for them.
 *
 * The layout store, the overlays and the chat history are the real ones; a fake
 * shallow-routing stack stands in for SvelteKit's router and the browser.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { flushSync } from 'svelte';
import { get, writable } from 'svelte/store';
import { page } from '$app/state';

type Entry = Record<string, unknown>;
const h = vi.hoisted(() => ({
	stack: [] as Record<string, unknown>[],
	index: 0,
	/** The router numbers entries in `history.state`, which a reload keeps. */
	number() { window.history.replaceState({ 'sveltekit:metadata': { historyIndex: h.index } }, ''); }
}));
const active = vi.hoisted(() => ({ store: null as unknown as ReturnType<typeof writable<{ sessionId: string | null }>> }));

vi.mock('$app/navigation', async () => {
	const { page } = await import('$app/state');
	return {
		pushState: async (_url: string, state: Entry) => {
			h.stack = [...h.stack.slice(0, h.index + 1), state];
			h.index = h.stack.length - 1;
			h.number();
			page.state = state as App.PageState;
		},
		replaceState: async (_url: string, state: Entry) => {
			h.stack[h.index] = state;
			page.state = state as App.PageState;
		}
	};
});
vi.mock('$lib/stores/active-session', async () => {
	const { writable } = await import('svelte/store');
	active.store = writable<{ sessionId: string | null }>({ sessionId: null });
	return {
		activeSession: {
			subscribe: active.store.subscribe,
			switchSession: (id: string) => active.store.set({ sessionId: id }),
			newChat: () => active.store.set({ sessionId: null }),
			clearError: vi.fn()
		}
	};
});
vi.mock('$lib/stores/app-data.svelte', () => ({ appData: { current: { sessions: [] }, loadSessions: vi.fn() } }));
vi.mock('$lib/api/network', () => ({ forkSessionHere: vi.fn(async () => ({ session_id: 'fork' })) }));

import { layout } from '$lib/stores/layout.svelte';
import { platform } from '$lib/stores/platform.svelte';
import { followChatHistory, openSessionFromList } from '$lib/services/session-navigation';
import { forkOfferedSessionHere } from '$lib/components/chat/fork-here';
import { appHistory, followOverlays, overlayEntry, resetAppHistoryForTests } from './app-history.svelte';
import { closeOnPhoneBack } from './close-on-back.svelte';
import { installOverlayHistory, openSettingsAddress } from './overlay-history.svelte';

function land(delta: number) {
	h.index = Math.max(0, Math.min(h.stack.length - 1, h.index + delta));
	h.number();
	page.state = h.stack[h.index] as App.PageState;
}
/** The reader's Back or Forward, as AppPage's followers hear it. */
async function step(delta: number) {
	land(delta);
	followOverlays(page.state as Entry);
	followChatHistory(page.state);
	flushSync();
	await settled();
}
async function settled() {
	await new Promise((r) => setTimeout(r, 0));
	await appHistory.settled();
}
/** What is on screen: the page, or the open chat. */
const shown = () => {
	const type = layout.current.activeView?.type ?? 'session';
	return type === 'session' ? (get(active.store).sessionId ?? 'New chat') : type;
};
async function open(type: 'build' | 'project' | 'file-browser' | 'docs' | 'settings') {
	layout.openFeaturePage(type);
	await settled();
}
async function pick(id: string) {
	openSessionFromList(id);
	await settled();
}
/** Press Back until the first entry, naming each screen it shows. */
async function unwind() {
	const seen: string[] = [];
	while (h.index > 0) {
		await step(-1);
		seen.push(shown());
	}
	return seen;
}
const loadedBy = (type: NavigationTimingType) =>
	vi.spyOn(performance, 'getEntriesByType').mockReturnValue([{ type } as PerformanceNavigationTiming]);

let uninstall: () => void;
/** The app loads: on New chat, or with `chat` open (`/?session=`). */
function load(chat: string | null = null) {
	active.store.set({ sessionId: chat });
	layout.openChat(chat);
	uninstall?.();
	uninstall = installOverlayHistory();
}

beforeEach(() => {
	resetAppHistoryForTests();
	platform.set('mobile');
	h.stack = [{}];
	h.index = 0;
	h.number();
	page.state = {} as App.PageState;
	vi.spyOn(history, 'back').mockImplementation(() => void setTimeout(() => land(-1), 0));
	vi.spyOn(history, 'go').mockImplementation((delta = 0) => void setTimeout(() => land(delta), 0));
	load();
});
afterEach(async () => {
	layout.openChat(null);
	await settled();
	uninstall();
	platform.set('desktop');
	vi.restoreAllMocks();
	window.history.replaceState(null, '', '/');
});

describe("Back from the phone's pages", () => {
	it('returns to New chat, and Forward shows the page again', async () => {
		await open('build');
		expect(h.index).toBe(1);
		await step(-1);
		expect(shown()).toBe('New chat');
		await step(1);
		expect(shown()).toBe('build');
	});

	it('returns to the chat the page was opened over, then to the one before it', async () => {
		await pick('a');
		await pick('b');
		await open('build');
		expect(await unwind()).toEqual(['b', 'a', 'New chat']);
	});

	it('goes through pages opened one from another, Settings among them, one at a time', async () => {
		await pick('a');
		await open('build');
		await open('project');
		await open('settings');
		await open('docs');
		expect(await unwind()).toEqual(['settings', 'project', 'build', 'a', 'New chat']);
	});

	it('returns to the page a chat was picked from', async () => {
		await pick('a');
		await open('project');
		await pick('b');
		expect(await unwind()).toEqual(['project', 'a', 'New chat']);
	});

	it('takes the page off the drawer it was opened from: no Back step is left for the drawer', async () => {
		await pick('a');
		const drawer = overlayEntry('testPhoneDrawer', vi.fn());
		drawer.opened();
		await settled();
		drawer.dismissed();
		layout.openFeaturePage('build');
		await settled();
		expect(await unwind()).toEqual(['a', 'New chat']);
	});

	it('shows the chat a New chat became when its page is left', async () => {
		await open('build');
		await step(-1);
		// The first message of New chat makes it a chat, on the same entry.
		active.store.set({ sessionId: 'made' });
		layout.openChat('made');
		await settled();
		await open('docs');
		await step(-1);
		expect(shown()).toBe('made');
	});

	it('returns to a chat opened by link', async () => {
		load('linked');
		loadedBy('navigate');
		openSettingsAddress('?session=linked');
		await settled();
		await open('build');
		expect(await unwind()).toEqual(['linked']);
	});

	it('keeps working after a reload of the page', async () => {
		await pick('a');
		await open('build');
		loadedBy('reload');
		// The router empties the state of the entry the document loads on.
		h.stack[h.index] = {};
		page.state = {} as App.PageState;
		openSettingsAddress('');
		await settled();
		await step(-1);
		expect(shown()).toBe('a');
		await step(1);
		expect(shown()).toBe('build');
	});

	it('steps off the entry of a drawer the reload closed', async () => {
		await pick('a');
		overlayEntry('testPhoneDrawer', vi.fn()).opened();
		await settled();
		expect(h.index).toBe(2);
		// The app is loaded again on that entry, with the drawer closed.
		vi.mocked(performance.getEntriesByType).mockRestore?.();
		loadedBy('reload');
		h.stack[h.index] = {};
		page.state = {} as App.PageState;
		openSettingsAddress('');
		await settled();
		expect(h.index).toBe(1);
		expect(await unwind()).toEqual(['New chat']);
	});

	it('steps off a cover the reload closed over Settings', async () => {
		await pick('a');
		await open('settings');
		const settingsAt = h.index;
		overlayEntry('testPhoneSheet', vi.fn()).opened();
		await settled();
		expect(h.index).toBe(settingsAt + 1);
		loadedBy('reload');
		h.stack[h.index] = {};
		page.state = {} as App.PageState;
		uninstall();
		uninstall = installOverlayHistory();
		openSettingsAddress('?settings=');
		await settled();
		await settled();
		expect([h.index, shown()]).toEqual([settingsAt, 'settings']);
		await step(-1);
		expect(shown()).toBe('a');
	});

	it('closes a dialog on a page and stays on the page', async () => {
		await pick('a');
		await open('project');
		const dialog = $state({ open: false });
		const stop = $effect.root(() => closeOnPhoneBack('testNewProject', () => dialog.open, () => (dialog.open = false)));
		dialog.open = true;
		flushSync();
		await settled();
		await step(-1);
		expect([dialog.open, shown()]).toEqual([false, 'project']);
		await step(-1);
		expect(shown()).toBe('a');
		stop();
	});

	it('returns to the chat that was forked', async () => {
		await pick('a');
		await pick('b');
		await forkOfferedSessionHere('b');
		await settled();
		expect(shown()).toBe('fork');
		expect(await unwind()).toEqual(['b', 'a', 'New chat']);
	});
});

describe('the web UI', () => {
	beforeEach(() => platform.set('desktop'));

	it('adds no entry for a page, and names none on load', async () => {
		loadedBy('navigate');
		openSettingsAddress('');
		await settled();
		expect(h.stack).toEqual([{}]);
		await open('build');
		await open('docs');
		expect(h.stack).toEqual([{}]);
	});

	it('opens a fork in place', async () => {
		await pick('a');
		await forkOfferedSessionHere('a');
		await settled();
		expect(h.stack).toEqual([{ newChat: true }, { chatSession: 'a' }]);
		expect(shown()).toBe('fork');
	});
});
