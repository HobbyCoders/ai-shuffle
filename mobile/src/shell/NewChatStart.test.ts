/** What the new-chat screen offers above its question, and when it steps aside. */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen } from '@testing-library/svelte';
import { tick } from 'svelte';
import type { Writable } from 'svelte/store';

const calls = vi.hoisted(() => ({ setProject: vi.fn(), open: vi.fn() }));
vi.mock('$lib/services/session-navigation', () => ({ openSessionFromList: calls.open }));
vi.mock('$lib/stores/agent.svelte', () => ({ ownerAgent: { current: null, isConversation: () => false } }));
vi.mock('$lib/stores/active-session', async () => {
	const { writable } = await import('svelte/store');
	return { activeSession: Object.assign(writable({ project: '', projectV2Id: null, draft: '' }), { setProject: calls.setProject }) };
});
vi.mock('$lib/stores/app-data.svelte', async () => {
	const { writable } = await import('svelte/store');
	return {
		sessions: writable([]), sessionListStatus: writable('ready'), projects: writable([]), clusterProjects: writable([]),
		projectCatalogReady: writable(true), clusterCatalogIncomplete: writable(false)
	};
});
import * as appData from '$lib/stores/app-data.svelte';
import { activeSession } from '$lib/stores/active-session';
import { needsYou } from '$lib/stores/needs-you.svelte';
import NewChatStart from './NewChatStart.svelte';

const store = <T>(value: unknown) => value as Writable<T>;
const compose = store<Record<string, unknown>>(activeSession);
const chat = (id: string, project: string, minutesAgo: number, active = true) => ({
	id, title: `Chat ${id}`, project_id: project, status: 'completed', is_active: active, updated_at: new Date(Date.now() - minutesAgo * 60_000).toISOString()
});

/** jsdom has no layout: the hero's spare height, and a 78px block of projects. */
let room = 0;
beforeEach(() => {
	room = 500;
	vi.stubGlobal('ResizeObserver', class { observe() {} unobserve() {} disconnect() {} });
	vi.spyOn(Element.prototype, 'clientHeight', 'get').mockImplementation(() => room);
	vi.spyOn(HTMLElement.prototype, 'offsetHeight', 'get').mockReturnValue(78);
	calls.setProject.mockReset();
	calls.open.mockReset();
	store(appData.projects).set(['a', 'b', 'c', 'd', 'e'].map((id) => ({ id, name: `app-${id}` })));
	store(appData.clusterProjects).set([{ origin: 'far', project_v2_id: 'far', name: 'elsewhere', local_project_id: null, eligible: [{ online: true }] }]);
	store(appData.sessions).set([chat('1', 'e', 5), chat('2', 'c', 1), chat('3', 'c', 9), chat('4', 'a', 20), chat('done', 'a', 0, false)]);
	store(appData.sessionListStatus).set('ready');
	store(appData.projectCatalogReady).set(true);
	compose.set({ project: '', projectV2Id: null, draft: '' });
});
afterEach(() => {
	cleanup();
	needsYou.ids = [];
	needsYou.failed = [];
	vi.restoreAllMocks();
	vi.unstubAllGlobals();
});

const start = async () => {
	const onProjectPicked = vi.fn();
	const view = render(NewChatStart, { props: { onProjectPicked } });
	await tick();
	return { onProjectPicked, ...view };
};
const texts = (selector: string) => [...document.querySelectorAll(selector)].map((node) => node.textContent?.trim());

describe('NewChatStart', () => {
	it('offers the four most recently used projects of this worker, and picks one as the project picker does', async () => {
		const { onProjectPicked } = await start();
		expect(texts('.start-chip')).toEqual(['app-a', 'app-c', 'app-e', 'app-b']);
		await fireEvent.click(screen.getByRole('button', { name: 'app-c' }));
		expect(calls.setProject).toHaveBeenCalledExactlyOnceWith('c', null, { user: true });
		expect(onProjectPicked).toHaveBeenCalledTimes(1);
	});

	it('lists waiting chats first, then recent ones, never a settled one, and opens them from the list', async () => {
		needsYou.ids = ['4'];
		await start();
		expect(texts('.start-title')).toEqual(['Chat 4', 'Chat 2', 'Chat 1']);
		await fireEvent.click(screen.getByText('Chat 1'));
		expect(calls.open).toHaveBeenCalledWith('1');
	});

	it('says a waiting chat failed when that is why it waits', async () => {
		needsYou.ids = ['4', '2'];
		needsYou.failed = ['2'];
		await start();
		expect(texts('.chat-waits')).toEqual(['Needs you', 'Failed']);
	});

	it('drops whole rows when there is little room, chats before projects', async () => {
		room = 78 + 16 + 28 + 56 + 40;
		await start();
		expect(texts('.start-chip')).toHaveLength(4);
		expect(texts('.start-title')).toHaveLength(1);
		cleanup();
		room = 60;
		await start();
		expect(document.querySelector('.start-projects')!.classList.contains('no-room')).toBe(true);
		expect(texts('.start-title')).toHaveLength(0);
	});

	it('shows no projects once one is picked, and nothing while text is typed', async () => {
		await start();
		compose.set({ project: 'c', projectV2Id: null, draft: '' });
		await tick();
		expect(texts('.start-chip')).toHaveLength(0);
		expect(texts('.start-title')).toHaveLength(3);
		compose.set({ project: '', projectV2Id: null, draft: 'hello' });
		await tick();
		expect(document.querySelector('.new-chat-start')!.textContent?.trim()).toBe('');
	});

	it.each(['loading', 'failed'])('shows nothing while the lists are %s', async (status) => {
		store(appData.sessionListStatus).set(status);
		store(appData.projectCatalogReady).set(false);
		await start();
		expect(document.querySelector('.new-chat-start')!.textContent?.trim()).toBe('');
	});
});
