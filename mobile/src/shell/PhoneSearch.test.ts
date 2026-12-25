/** The phone's search: chats first, no keyboard hints, and it leaves the screen under it alone. */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, within } from '@testing-library/svelte';
import { tick } from 'svelte';
import type { Writable } from 'svelte/store';

const mocks = vi.hoisted(() => ({ get: vi.fn(), sessions: vi.fn() }));
vi.mock('$lib/api/client', () => ({ api: { get: mocks.get } }));
vi.mock('$lib/api/sessions', () => ({ searchSessionsPaginated: mocks.sessions }));
vi.mock('$lib/stores/terminals.svelte', () => ({ terminals: { capability: { status: 'denied' }, ensureCapability: vi.fn() } }));
vi.mock('$lib/stores/agent.svelte', () => ({ ownerAgent: { current: null, isConversation: () => false } }));
vi.mock('$lib/stores/active-session', async () => {
	const { writable } = await import('svelte/store');
	return { activeSession: writable({ sessionId: 'open' }) };
});
vi.mock('$lib/stores/app-data.svelte', async () => {
	const { writable } = await import('svelte/store');
	return {
		sessions: writable([]), sessionListStatus: writable('ready'), projects: writable([{ id: 'p', name: 'my-app' }]),
		clusterProjects: writable([]), projectCatalogReady: writable(false), clusterCatalogIncomplete: writable(false)
	};
});
import * as appData from '$lib/stores/app-data.svelte';
import { needsYou } from '$lib/stores/needs-you.svelte';
import { platform } from '$lib/stores/platform.svelte';
import SpotlightSearch from '$lib/components/SpotlightSearch.svelte';

const sessions = appData.sessions as unknown as Writable<unknown[]>;
const chat = (id: string, title: string, minutesAgo: number) => ({
	id, title, project_id: 'p', status: 'completed', is_active: true, updated_at: new Date(Date.now() - minutesAgo * 60_000).toISOString()
});
const props = () => ({
	visible: true, sessions: [], onClose: vi.fn(), onPicked: vi.fn(), onSelectSession: vi.fn(), onSelectAgent: vi.fn(),
	onNewChat: vi.fn(), onOpenSettings: vi.fn(), onOpenFeature: vi.fn(), onImportSession: vi.fn(), onManageTags: vi.fn()
});
const titles = (region: string) =>
	[...screen.getByRole('region', { name: region }).querySelectorAll('.search-title')].map((node) => node.textContent);
const field = () => screen.getByRole<HTMLInputElement>('textbox', { name: 'Search everything' });

beforeEach(() => {
	vi.useFakeTimers();
	platform.set('mobile');
	mocks.get.mockReset().mockResolvedValue([]);
	mocks.sessions.mockReset().mockResolvedValue({ items: [], total: 0 });
	sessions.set([chat('open', 'On screen', 0), ...Array.from({ length: 7 }, (_, i) => chat(`c${i}`, `Chat ${i}`, i + 1))]);
	needsYou.ids = ['c6'];
});
afterEach(() => { cleanup(); needsYou.ids = []; vi.useRealTimers(); });

describe('phone search', () => {
	it('starts with waiting chats, the five most recent others, then actions', () => {
		render(SpotlightSearch, { props: props() });
		expect(titles('Needs you')).toEqual(['Chat 6']);
		expect(screen.getByRole('button', { name: /Chat 6 Needs you · my-app · 7m ago/ })).toBeTruthy();
		expect(titles('Recent chats')).toEqual(['Chat 0', 'Chat 1', 'Chat 2', 'Chat 3', 'Chat 4']);
		expect(titles('Quick actions')).toEqual(['New chat', 'Open settings', 'Import chat', 'Manage chat tags']);
		expect(screen.queryByText('esc')).toBeNull();
		expect(screen.queryByText(/navigate/)).toBeNull();
	});

	it('shows title matches at once, and the rest below them only when chats have answered', async () => {
		let answer!: (page: unknown) => void;
		mocks.sessions.mockReturnValue(new Promise((resolve) => { answer = resolve; }));
		render(SpotlightSearch, { props: props() });
		await fireEvent.input(field(), { target: { value: 'chat' } });
		await vi.advanceTimersByTimeAsync(260);
		const first = within(screen.getByRole('region', { name: 'Chats' })).getAllByRole('button')[0];
		expect(screen.getAllByRole('region').map((node) => node.getAttribute('aria-label'))).toEqual(['Chats']);
		answer({ items: [{ ...chat('c0', 'Chat 0', 1) }, { ...chat('old', 'Older', 900), match_type: 'content', match_snippet: 'a chat about tea' }], total: 2 });
		await vi.advanceTimersByTimeAsync(1);
		await tick();
		// One row per chat; the row already under the finger did not move.
		expect(titles('Chats').filter((title) => title === 'Chat 0')).toHaveLength(1);
		expect(titles('Chats').at(-1)).toBe('Older');
		expect(within(screen.getByRole('region', { name: 'Chats' })).getAllByRole('button')[0]).toBe(first);
		expect(screen.getAllByRole('region')[0].getAttribute('aria-label')).toBe('Chats');
		expect(screen.getByRole('region', { name: 'Quick actions' })).toBeTruthy();
	});

	it('keeps a further page of chats when a slower source answers after it', async () => {
		let answerSlow!: (rows: unknown) => void;
		mocks.get.mockReturnValue(new Promise((resolve) => { answerSlow = resolve; }));
		mocks.sessions.mockImplementation(async (_query: string, { offset = 0, limit = 20 }: { offset?: number; limit?: number }) => ({
			items: Array.from({ length: limit }, (_, i) => ({ ...chat(`m${offset + i}`, `Match ${offset + i}`, 900), match_type: 'title' })),
			total: 120, has_more: true, offset, limit
		}));
		render(SpotlightSearch, { props: props() });
		await fireEvent.input(field(), { target: { value: 'tea' } });
		await vi.advanceTimersByTimeAsync(260);
		await tick();
		await fireEvent.click(screen.getByRole('button', { name: 'More chat results' }));
		await vi.advanceTimersByTimeAsync(1);
		await tick();
		expect(titles('Chats')).toHaveLength(40);
		answerSlow([]);
		await vi.advanceTimersByTimeAsync(1);
		await tick();
		expect(titles('Chats')).toHaveLength(40);
		expect(titles('Chats').at(-1)).toBe('Match 39');
	});

	it('still shows the local results when the chat search fails', async () => {
		mocks.sessions.mockRejectedValue(new Error('offline'));
		render(SpotlightSearch, { props: props() });
		await fireEvent.input(field(), { target: { value: 'tags' } });
		await vi.advanceTimersByTimeAsync(260);
		await tick();
		expect(titles('Quick actions')).toEqual(['Manage chat tags']);
		expect(screen.getByText(/Could not search: Chats/)).toBeTruthy();
	});

	it('clears the text and keeps the field; Cancel closes without picking; Enter opens nothing by itself', async () => {
		const p = props();
		render(SpotlightSearch, { props: p });
		await fireEvent.input(field(), { target: { value: 'chat' } });
		await fireEvent.click(screen.getByRole('button', { name: 'Clear search' }));
		expect(field().value).toBe('');
		expect(document.activeElement).toBe(field());
		await fireEvent.keyDown(field(), { key: 'Enter' });
		expect(p.onNewChat).not.toHaveBeenCalled();
		expect(document.activeElement).not.toBe(field());
		await fireEvent.click(screen.getByRole('button', { name: 'Cancel' }));
		expect(p.onClose).toHaveBeenCalledTimes(1);
		expect(p.onPicked).not.toHaveBeenCalled();
	});

	it('says a result was picked before opening it, so the drawer under it closes first', async () => {
		const p = props();
		render(SpotlightSearch, { props: p });
		await fireEvent.click(screen.getByText('Chat 2'));
		expect(p.onSelectSession).toHaveBeenCalledWith(expect.objectContaining({ id: 'c2' }));
		expect(p.onPicked.mock.invocationCallOrder[0]).toBeLessThan(p.onSelectSession.mock.invocationCallOrder[0]);
	});
});
