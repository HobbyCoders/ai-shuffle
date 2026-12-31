/**
 * The Agent setting on the phone composer's panel opens the shared agent menu
 * (ProfileSelector) in a sheet of its own: one row per agent with its
 * description, a check on the current one. A pick saves, and the sheet goes
 * back to the panel, which stayed under it. The sheet has its own Back entry
 * over the panel's (#705).
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, waitFor, within } from '@testing-library/svelte';
import { tick } from 'svelte';
import { writable } from 'svelte/store';
import { page } from '$app/state';
import { appHistory, resetAppHistoryForTests } from '$lib/navigation/app-history.svelte';
import PanelAndSheet from './test-fixtures/PanelAndSheet.svelte';

const { session, setProfile } = vi.hoisted(() => ({ session: { store: null as any }, setProfile: vi.fn() }));
vi.mock('$lib/stores/active-session', async () => {
	const { writable } = await import('svelte/store');
	session.store = writable({});
	return { activeSession: { subscribe: session.store.subscribe, setProfile }, streamingSessions: writable(new Set<string>()) };
});
vi.mock('$lib/stores/app-data.svelte', () => ({
	projects: writable([]),
	clusterProjects: writable([]),
	sessions: writable([]),
	apiUserSessions: writable([]),
	profiles: writable([
		{ id: 'overseer', name: 'Overseer', description: 'Coordinates work and delegates' },
		{ id: 'reviewer', name: 'Reviewer', description: 'Read-only code review' },
		{ id: 'plain', name: 'Plain', description: null }
	]),
	appData: { loadSessions: vi.fn() }
}));
vi.mock('$lib/stores/auth.svelte', () => ({ githubAuthenticated: writable(false), sourceControlAuthenticated: writable(false), isAuthenticated: writable(true), isAdmin: writable(true) }));
vi.mock('$lib/stores/git.svelte', () => ({
	gitStatus: writable(null),
	git: writable({ projectId: null, sessionId: 'chat-1', worktreeId: null, hydrated: true, status: null })
}));
vi.mock('$lib/components/chat/WorkspaceFolderSelector.svelte', () => import('$lib/test-stubs/EmptyRouteDependency.svelte'));
vi.mock('$lib/components/chat/BranchSelector.svelte', () => import('$lib/test-stubs/EmptyRouteDependency.svelte'));
vi.mock('$lib/components/layout/ExecutionModeBar.svelte', () => import('$lib/test-stubs/EmptyRouteDependency.svelte'));
vi.mock('$lib/components/git/CreateBranchModal.svelte', () => import('$lib/test-stubs/EmptyRouteDependency.svelte'));
vi.mock('$lib/components/chat/RunningTasksList.svelte', () => import('$lib/test-stubs/EmptyRouteDependency.svelte'));
vi.mock('$lib/components/chat/ContextUsageBar.svelte', () => import('./test-fixtures/ContextUsageBarStub.svelte'));
vi.mock('$lib/api/installs', () => ({ listInstalls: vi.fn().mockResolvedValue({ installs: [] }), getClusterGitState: vi.fn() }));

beforeEach(() => resetAppHistoryForTests());
afterEach(() => {
	cleanup();
	vi.restoreAllMocks();
	setProfile.mockReset();
	page.state = {};
	document.querySelectorAll('.mcp-portal').forEach((n) => n.remove());
});

const panel = () => document.querySelector<HTMLElement>('.composer-panel')!;
const sheet = () => document.querySelector<HTMLElement>('.mcp')!;
const agentPage = () => sheet().querySelector<HTMLElement>('[data-page="agent"]')!;

/** Tap the panel's Agent setting: the shared menu mounts in the sheet. */
async function openAgent() {
	session.store.set({ sessionId: null, mode: 'chat', profile: 'overseer', messages: [], activeTasks: [] });
	const view = render(PanelAndSheet, { props: { newChat: true } });
	const tile = await within(panel()).findByRole('button', { name: 'Agent: Overseer' });
	await fireEvent.click(tile);
	const menu = await within(agentPage()).findByRole('menu', { name: 'Agent selection' });
	await waitFor(() => expect(sheet().getAttribute('aria-label')).toBe('Agent'));
	return { view, tile, menu };
}
const closed = () => waitFor(() => expect(sheet().getAttribute('aria-hidden')).toBe('true'));

describe('Agent on the panel', () => {
	it('opens the agent list as a sheet, and a pick goes back to the panel', async () => {
		const { menu } = await openAgent();
		expect(panel().querySelector('[role="menu"]')).toBeNull();
		// A description line where the agent has one; the current agent is checked.
		expect(within(menu).getByText('Read-only code review')).toBeTruthy();
		const current = within(menu).getByText('Overseer').closest('button')!;
		expect(current.classList.contains('selected')).toBe(true);
		expect(current.querySelector('.check-icon')).toBeTruthy();

		await fireEvent.click(within(menu).getByText('Reviewer').closest('button')!);
		expect(setProfile).toHaveBeenCalledExactlyOnceWith('reviewer');
		await closed();
		expect(panel().inert).toBe(false);
		// The menu closed; an inert copy keeps the sheet from going blank as it slides out (#705).
		expect(document.querySelector('[role="menu"]:not([data-mcp-ghost])')).toBeNull();
		await waitFor(() => expect(document.querySelector('[role="menu"]')).toBeNull());
	});

	it('Escape closes the sheet, then the panel', async () => {
		const { tile } = await openAgent();
		await fireEvent.keyDown(window, { key: 'Escape' });
		await closed();
		expect(panel()).toBeTruthy();
		await waitFor(() => expect(tile.getAttribute('aria-expanded')).toBe('false'));
		await tick();
		await fireEvent.keyDown(window, { key: 'Escape' });
		await waitFor(() => expect(panel()).toBeNull());
	});

	it('returns focus to the setting that opened it', async () => {
		const { tile } = await openAgent();
		await waitFor(() => expect(sheet().contains(document.activeElement)).toBe(true));
		await fireEvent.click(within(sheet()).getByRole('button', { name: 'Close' }));
		await waitFor(() => expect(document.activeElement).toBe(tile));
	});

	it('pops only the sheet\'s own history entry when it closes (#705)', async () => {
		await openAgent();
		await appHistory.settled();
		// The stubbed router only records the two entries here.
		page.state = { composerPanel: true, mobileControls: true } as App.PageState;
		await tick();
		const back = vi.spyOn(history, 'back').mockImplementation(() => {});
		const go = vi.spyOn(history, 'go').mockImplementation(() => {});
		await fireEvent.click(within(sheet()).getByRole('button', { name: 'Close' }));
		await waitFor(() => expect(back).toHaveBeenCalledOnce());
		expect(go).not.toHaveBeenCalled();
		expect(panel()).toBeTruthy();
	});
});
