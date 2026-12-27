/** The New chat page names the branch the chat starts on, also on a worker its project is still to be set up on. */
import { afterEach, expect, it, vi } from 'vitest';
import { cleanup, render } from '@testing-library/svelte';
import { tick } from 'svelte';
import type { Writable } from 'svelte/store';
import NewChatStart from '$lib/components/chat/phone/NewChatStart.svelte';
import { activeSession } from '$lib/stores/active-session';

const need = vi.hoisted(() => ({ store: null as unknown as Writable<unknown> }));
/** The Git store's state: whose status it holds, and the branch it says. */
const gitState = vi.hoisted(() => ({ store: null as unknown as Writable<object> }));
const status = (projectId: string, branch: string, hydrated = true) =>
	({ projectId, worktreeId: null, sessionId: null, hydrated, status: { is_git_repo: true, current_branch: branch } });
vi.mock('$lib/stores/project-setup', async (original) => {
	const { writable } = await import('svelte/store');
	need.store = writable(null);
	return { ...await original<object>(), newChatSetupNeed: need.store };
});
vi.mock('$lib/stores/git.svelte', async (original) => {
	const { writable } = await import('svelte/store');
	const real = await original<{ git: object }>();
	gitState.store = writable({ projectId: null });
	return { ...real, git: { ...real.git, subscribe: gitState.store.subscribe } };
});
vi.mock('$lib/components/chat/contextPills', async (original) => ({ ...await original<object>(), draftIsGitRepo: () => true }));
vi.hoisted(() => {
	vi.stubGlobal('ResizeObserver', class { observe() {} unobserve() {} disconnect() {} });
	vi.stubGlobal('fetch', vi.fn(async () => new Response('[]', { status: 200, headers: { 'Content-Type': 'application/json' } })));
});
afterEach(cleanup);

it('says the default branch until the picked worker has the project', async () => {
	activeSession.newChat();
	Object.assign(activeSession.current, { mode: 'code', project: 'repo', projectV2Id: null, worktreeIntent: 'local' });
	gitState.store.set(status('repo', 'main'));
	render(NewChatStart, { sheetOpen: false, onOpenSheet: () => {}, onOpenSetting: () => {} });
	const words = () => document.querySelector('.where .still')?.textContent;
	expect(words()).toBe('On main');
	need.store.set({ projectV2Id: 'pv2', projectName: 'Repo', installId: 'b', workerName: 'Worker B', kind: 'clone' });
	await tick();
	expect(words()).toBe('On the default branch');
});

it("names the picked worker's branch for a project only that worker has, once its status is in", async () => {
	activeSession.newChat();
	need.store.set(null);
	Object.assign(activeSession.current, { mode: 'code', project: '', projectV2Id: 'pv2', deviceIntent: { id: 'b', name: 'Worker B' }, worktreeIntent: 'local' });
	// Still what this worker said of the project shown before.
	gitState.store.set(status('repo', 'main'));
	render(NewChatStart, { sheetOpen: false, onOpenSheet: () => {}, onOpenSetting: () => {} });
	const words = () => document.querySelector('.where .still')?.textContent;
	expect(words()).toBeUndefined();
	gitState.store.set(status('pv2', 'release/9', false));
	await tick();
	expect(words()).toBeUndefined();
	gitState.store.set(status('pv2', 'release/9'));
	await tick();
	expect(words()).toBe('On release/9');
});
