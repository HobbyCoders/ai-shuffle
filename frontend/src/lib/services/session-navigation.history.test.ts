/**
 * #953: a chat picked from the sidebar is one Back step. A fake shallow-routing
 * history stack stands in for SvelteKit's pushState/replaceState and for the
 * browser's Back; every entry landed on is replayed through the followers, as
 * AppPage does.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { writable, get } from 'svelte/store';
import { page } from '$app/state';

type Entry = Record<string, unknown>;
const h = vi.hoisted(() => ({ stack: [] as Record<string, unknown>[], index: 0 }));
const active = vi.hoisted(() => ({ store: null as unknown as ReturnType<typeof writable<{ sessionId: string | null }>>, switches: [] as unknown[][] }));

vi.mock('$app/navigation', async () => {
	const { page } = await import('$app/state');
	return {
		pushState: (_url: string, state: Entry) => {
			h.stack = [...h.stack.slice(0, h.index + 1), state];
			h.index = h.stack.length - 1;
			page.state = state;
		},
		replaceState: (_url: string, state: Entry) => {
			h.stack[h.index] = state;
			page.state = state;
		}
	};
});
vi.mock('$lib/stores/active-session', async () => {
	const { writable } = await import('svelte/store');
	active.store = writable<{ sessionId: string | null }>({ sessionId: null });
	return {
		activeSession: {
			subscribe: active.store.subscribe,
			switchSession: (id: string, ...rest: unknown[]) => { active.switches.push([id, ...rest]); active.store.set({ sessionId: id }); }
		}
	};
});
vi.mock('$lib/stores/layout.svelte', () => ({
	layout: { current: { sidebarOverlay: false, sidebarCollapsed: true }, openChat: vi.fn(), setSidebarCollapsed: vi.fn() }
}));
vi.mock('$lib/stores/app-data.svelte', () => ({ appData: { current: { sessions: [] } } }));

import { followChatHistory, openSession, openSessionFromList } from './session-navigation';
import { appHistory, followOverlays, overlayEntry, resetAppHistoryForTests } from '$lib/navigation/app-history.svelte';

/** The browser lands on an entry; AppPage replays it through both followers. */
function land(delta: number) {
	h.index = Math.max(0, Math.min(h.stack.length - 1, h.index + delta));
	page.state = h.stack[h.index];
	followOverlays(page.state as Entry);
	followChatHistory(page.state);
}
const openChat = () => get(active.store).sessionId;
const settled = () => appHistory.settled();
const closeDrawer = vi.fn();
const drawer = overlayEntry('mobileDrawer', closeDrawer);

beforeEach(() => {
	resetAppHistoryForTests();
	h.stack = [{}];
	h.index = 0;
	page.state = {};
	active.store.set({ sessionId: null });
	closeDrawer.mockReset();
	vi.spyOn(history, 'back').mockImplementation(() => land(-1));
	vi.spyOn(history, 'go').mockImplementation((delta = 0) => land(delta));
});
afterEach(() => {
	vi.useRealTimers();
	vi.restoreAllMocks();
});

describe('sidebar chat switches and browser history (#953)', () => {
	it('Back after a sidebar switch A → B opens A in place, Forward opens B again', async () => {
		openSession('chat-a'); // boot / deep-link restore: no entry
		expect(h.stack).toHaveLength(1);
		openSessionFromList('chat-b');
		expect(openChat()).toBe('chat-b');
		await settled();
		expect(h.stack).toHaveLength(2);

		land(-1);
		expect(openChat()).toBe('chat-a');
		land(+1);
		expect(openChat()).toBe('chat-b');
	});

	it('picking the open chat or opening one from New chat adds no entry', async () => {
		openSessionFromList('chat-a'); // from New chat
		await settled();
		expect(h.stack).toHaveLength(1);
		openSessionFromList('chat-a'); // already open
		await settled();
		expect(h.stack).toHaveLength(1);
		expect(openChat()).toBe('chat-a');
	});

	it('a pick from the drawer leaves the drawer entry first, so the chat entry takes its place', async () => {
		openSession('chat-a');
		drawer.opened();
		await settled();
		expect(h.stack).toEqual([{}, { mobileDrawer: true }]);

		openSessionFromList('chat-b');
		expect(openChat()).toBe('chat-b');
		await settled();
		expect(h.stack).toEqual([{ chatSession: 'chat-a' }, { chatSession: 'chat-b' }]);
		expect(openChat()).toBe('chat-b');
		expect(closeDrawer).not.toHaveBeenCalled(); // the app closed it; its own pop is not Back
		land(-1);
		expect(openChat()).toBe('chat-a');
	});

	it('two picks while the drawer entry is still popping each get an entry, in order', async () => {
		openSession('chat-a');
		drawer.opened();
		await settled();
		openSessionFromList('chat-b');
		openSessionFromList('chat-c');
		await settled();
		expect(h.stack).toEqual([{ chatSession: 'chat-a' }, { chatSession: 'chat-b' }, { chatSession: 'chat-c' }]);
		expect(openChat()).toBe('chat-c');
	});

	it('Back with the drawer open closes the drawer and keeps the chat', async () => {
		openSession('chat-a');
		openSessionFromList('chat-b');
		drawer.opened();
		await settled();
		expect(h.stack).toEqual([{ chatSession: 'chat-a' }, { chatSession: 'chat-b' }, { chatSession: 'chat-b', mobileDrawer: true }]);

		land(-1);
		expect(closeDrawer).toHaveBeenCalledOnce();
		expect(openChat()).toBe('chat-b');
		land(-1);
		expect(openChat()).toBe('chat-a');
	});

	it('a Back the browser never performs still gives the pick an entry, without the drawer marker', async () => {
		vi.mocked(history.back).mockImplementation(() => {});
		vi.useFakeTimers();
		openSession('chat-a');
		drawer.opened();
		await vi.advanceTimersByTimeAsync(0);
		openSessionFromList('chat-b');
		await vi.advanceTimersByTimeAsync(5000);
		expect(h.stack).toEqual([{}, { chatSession: 'chat-a' }, { chatSession: 'chat-b' }]);
		// A state change after that is ordinary history again.
		land(-1);
		expect(openChat()).toBe('chat-a');
	});
});

describe('reopening the chat already open (#1350)', () => {
	it('tells the store it is a reopen; any other open is navigation', () => {
		active.switches = [];
		openSession('chat-a', undefined, { reopen: true });
		openSession('chat-b');
		expect(active.switches.map(call => [call[0], call[5]])).toEqual([
			['chat-a', { reopen: true }],
			['chat-b', undefined],
		]);
		// An ordinary open calls the store with the five arguments it always had.
		expect(active.switches[1]).toHaveLength(5);
	});
});
