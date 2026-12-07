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
			switchSession: (id: string, ...rest: unknown[]) => { active.switches.push([id, ...rest]); active.store.set({ sessionId: id }); },
			newChat: () => active.store.set({ sessionId: null })
		}
	};
});
vi.mock('$lib/stores/layout.svelte', () => ({
	layout: { current: { sidebarOverlay: false, sidebarCollapsed: true }, openChat: vi.fn(), setSidebarCollapsed: vi.fn() }
}));
vi.mock('$lib/stores/app-data.svelte', () => ({ appData: { current: { sessions: [] } } }));

import { backToChats, followChatHistory, openSession, openSessionFromList } from './session-navigation';
import { registerBootNavigationClaim, releaseBootNavigationClaim } from '$lib/stores/pending-deep-link';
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

	it('the first pick from New chat puts New chat under it: Back opens New chat, Forward the chat', async () => {
		openSessionFromList('chat-a'); // the app opened on New chat
		await settled();
		expect(h.stack).toEqual([{ newChat: true }, { chatSession: 'chat-a' }]);

		land(-1);
		expect(openChat()).toBeNull();
		land(+1);
		expect(openChat()).toBe('chat-a');
	});

	it('picking the open chat adds no entry', async () => {
		openSession('chat-a');
		openSessionFromList('chat-a');
		await settled();
		expect(h.stack).toHaveLength(1);
		expect(openChat()).toBe('chat-a');
	});

	it('a pick from New chat pressed over a chat keeps that chat one Back below New chat', async () => {
		openSession('chat-a');
		openSessionFromList('chat-b');
		await settled();
		active.store.set({ sessionId: null }); // New chat: no entry of its own
		openSessionFromList('chat-c');
		await settled();
		expect(h.stack).toEqual([{ chatSession: 'chat-a' }, { chatSession: 'chat-b' }, { newChat: true }, { chatSession: 'chat-c' }]);

		land(-1);
		expect(openChat()).toBeNull();
		land(-1);
		expect(openChat()).toBe('chat-b');
	});

	it('a pick from the New chat Back returned to takes the place of the chat after it', async () => {
		openSessionFromList('chat-a');
		await settled();
		land(-1);
		openSessionFromList('chat-c');
		await settled();
		expect(h.stack).toEqual([{ newChat: true }, { chatSession: 'chat-c' }]);
		land(-1);
		expect(openChat()).toBeNull();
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

describe('Back to chats while the app loads', () => {
	it('claims boot navigation before it opens the chat, and nothing once boot let go', () => {
		const order: string[] = [];
		const claim = () => order.push(`claim:${openChat()}`);
		registerBootNavigationClaim(claim);
		active.store.set({ sessionId: 'chat-a' });
		backToChats();
		releaseBootNavigationClaim(claim);
		backToChats();
		expect(order).toEqual(['claim:chat-a']);
	});

	it('an earlier boot letting go leaves a later boot its claim', () => {
		const order: string[] = [];
		const earlier = () => order.push('earlier');
		const later = () => order.push('later');
		registerBootNavigationClaim(earlier);
		registerBootNavigationClaim(later); // remounted while the first boot still ran
		releaseBootNavigationClaim(earlier);
		backToChats();
		releaseBootNavigationClaim(later);
		expect(order).toEqual(['later']);
	});
});
