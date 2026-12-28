/** A new chat can always reach the project picker, whatever the project catalog answered.
 *  The composer, its page and the project store are real; the backend is not. */
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { cleanup, render, screen, waitFor } from '@testing-library/svelte';
import '$lib/test-stubs/composer-fetch';
import '$lib/test-stubs/composer-dom';
import '$lib/test-stubs/composer-range';

const m = vi.hoisted(() => ({ cluster: vi.fn() }));
vi.mock('$lib/api/installs', async (original) => ({ ...await original<object>(), listClusterProjects: m.cluster }));

import ChatInput from './ChatInput.svelte';
import { openProjectPicker } from '$lib/services/project-picker';
import { activeSession } from '$lib/stores/active-session';
import { appData } from '$lib/stores/app-data.svelte';
import { auth } from '$lib/stores/auth.svelte';

vi.stubGlobal('matchMedia', (query: string) => ({ matches: query.includes('fine'), addEventListener() {}, removeEventListener() {} }));
const backend = globalThis.fetch;
const more = () => screen.getByRole('button', { name: 'More projects', hidden: true });
const names = () => screen.queryAllByRole('button', { pressed: false }).concat(screen.queryAllByRole('button', { pressed: true })).map((b) => b.getAttribute('data-name')).filter(Boolean);

beforeEach(async () => {
	localStorage.clear();
	vi.spyOn(console, 'error').mockImplementation(() => {});
	vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => new URL(String(input), 'http://x').pathname.endsWith('/projects')
		? new Response(JSON.stringify([{ id: 'p1', name: 'Storefront', path: '/w/shop' }]), { status: 200, headers: { 'Content-Type': 'application/json' } })
		: backend(input, init)));
	activeSession.newChat();
	Object.assign(activeSession.current, { sessionId: null, mode: 'code', profile: 'coding', project: 'p1', error: null, worktreeError: null });
	await auth.checkAuth();
});
afterEach(() => { cleanup(); vi.restoreAllMocks(); });

// One module holds the catalog, so its states follow each other as in the app.
it('offers More and its shortcut while the projects load, after they failed, and once they are in', async () => {
	let fail!: (reason: Error) => void;
	m.cluster.mockReturnValue(new Promise((_, reject) => { fail = reject; }));
	render(ChatInput, { props: { newSession: true } });
	const loads = Promise.all([appData.loadProjects(), appData.loadClusterProjects()]);
	await waitFor(() => expect(appData.current.projects).toHaveLength(1));
	// Half an answer shows no names yet: they could be the wrong ones.
	expect(names()).toEqual([]);
	expect(more()).toBeTruthy();
	expect(openProjectPicker()).toBe(true);

	fail(new Error('down'));
	await loads;
	// What is known is shown, the chat's own project among it.
	await waitFor(() => expect(names()).toEqual(['No project', 'Storefront']));
	expect(screen.getByRole('button', { name: 'Storefront', pressed: true })).toBeTruthy();
	expect(more()).toBeTruthy();

	cleanup();
	render(ChatInput, { props: { newSession: true } });
	expect(names()).toEqual(['No project', 'Storefront']);
	m.cluster.mockResolvedValue({ projects: [] });
	await appData.loadClusterProjects();
	expect(names()).toEqual(['No project', 'Storefront']);
	expect(openProjectPicker()).toBe(true);
});
