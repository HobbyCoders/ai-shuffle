/**
 * The Agent row in the phone's Setup sheet opens the shared agent menu
 * (ProfileSelector) as the sheet's own "Agent" page: one row per agent with
 * its description, a check on the current one, and a pick that saves and
 * slides back to the list. A name on the composer's context line opens the
 * same page straight away, with no list behind it. The page has its own Back
 * entry over the sheet's (#705).
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, waitFor, within } from '@testing-library/svelte';
import { tick } from 'svelte';
import { writable } from 'svelte/store';
import { page } from '$app/state';
import { appHistory, resetAppHistoryForTests } from '$lib/navigation/app-history.svelte';
import MobileComposerControlsSheet from '$lib/components/chat/phone/MobileComposerControlsSheet.svelte';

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

function props(overrides: Record<string, unknown> = {}) {
	return {
		open: true, sheet: 'setup' as const, onClose: vi.fn(), onOpenChange: vi.fn(),
		modelOptions: [], modelValue: 'opus', modelLabel: 'Opus', onModelSelect: vi.fn(),
		contextChoice: 'standard' as const, onContextChoiceSelect: vi.fn(),
		effortOptions: [], effortValue: null, onEffortSelect: vi.fn(),
		permissionOptions: [{ value: 'default', label: 'Ask', description: '' }], permissionValue: 'default', onPermissionSelect: vi.fn(),
		showSetup: true,
		...overrides
	};
}

const sheetPanel = () => document.querySelector<HTMLElement>('.mcp')!;
const agentPage = () => sheetPanel().querySelector<HTMLElement>('[data-page="agent"]')!;

/** Open Setup and tap its Agent row: the shared menu mounts on the Agent page. */
async function openAgentPage(overrides: Record<string, unknown> = {}) {
	session.store.set({ sessionId: null, mode: 'chat', profile: 'overseer', messages: [], activeTasks: [] });
	const given = props(overrides);
	const view = render(MobileComposerControlsSheet, { props: given });
	await fireEvent.click(within(sheetPanel()).getByRole('button', { name: 'More' }));
	const row = await within(sheetPanel()).findByRole('button', { name: 'Agent: Overseer' });
	await fireEvent.click(row);
	const menu = await within(agentPage()).findByRole('menu', { name: 'Agent selection' });
	await waitFor(() => expect(sheetPanel().getAttribute('aria-label')).toBe('Agent'));
	return { given, view, row, menu };
}

describe('Agent in Setup', () => {
	it('opens the agent list as a page and slides back after a pick', async () => {
		const { row, menu } = await openAgentPage();
		const panel = sheetPanel();
		expect(row.closest('.mcp-setup')).toBeTruthy();
		// The shared menu now sits on the Agent page, not under the row.
		expect(agentPage().classList.contains('active')).toBe(true);
		expect(panel.querySelector('.mcp-setup [role="menu"]')).toBeNull();
		expect(within(panel).getByRole('button', { name: 'Back to Setup' })).toBeTruthy();
		// A description line where the agent has one; the current agent is checked.
		expect(within(menu).getByText('Read-only code review')).toBeTruthy();
		const current = within(menu).getByText('Overseer').closest('button')!;
		expect(current.classList.contains('selected')).toBe(true);
		expect(current.querySelector('.check-icon')).toBeTruthy();

		await fireEvent.click(within(menu).getByText('Reviewer').closest('button')!);
		expect(setProfile).toHaveBeenCalledExactlyOnceWith('reviewer');
		await waitFor(() => expect(panel.getAttribute('aria-label')).toBe('Setup'));
		// The menu closed; an inert copy keeps the page from going blank as it
		// slides out (#705), then goes.
		expect(agentPage().querySelector('[role="menu"]:not([data-mcp-ghost])')).toBeNull();
		expect(agentPage().querySelector<HTMLElement>('[role="menu"][data-mcp-ghost]')?.inert).toBe(true);
		await waitFor(() => expect(agentPage().querySelector('[role="menu"]')).toBeNull());
	});

	it('Escape goes back to the list, then closes More, then the sheet', async () => {
		const { given } = await openAgentPage();
		await fireEvent.keyDown(window, { key: 'Escape' });
		await waitFor(() => expect(sheetPanel().getAttribute('aria-label')).toBe('Setup'));
		await fireEvent.keyDown(window, { key: 'Escape' });
		expect(within(sheetPanel()).getByRole('button', { name: 'More' })).toBeTruthy();
		expect(given.onOpenChange).not.toHaveBeenCalledWith(false);
		await fireEvent.keyDown(window, { key: 'Escape' });
		expect(given.onOpenChange).toHaveBeenLastCalledWith(false);
	});

	it('opens straight on the agent list from its name on the context line, with no way back', async () => {
		session.store.set({ sessionId: null, mode: 'chat', profile: 'overseer', messages: [], activeTasks: [] });
		const given = props({ setupRow: 'agent' });
		render(MobileComposerControlsSheet, { props: given });
		await within(agentPage()).findByRole('menu', { name: 'Agent selection' });
		await waitFor(() => expect(sheetPanel().getAttribute('aria-label')).toBe('Agent'));
		// No list was on screen first, so Back is not offered: Escape closes.
		expect(within(sheetPanel()).queryByRole('button', { name: 'Back to Setup' })).toBeNull();
		expect(sheetPanel().classList.contains('sub')).toBe(false);
		// The list belongs to Setup's own row: it stays, and the sheet with it.
		await new Promise((resolve) => setTimeout(resolve, 50));
		expect(within(agentPage()).getByRole('menu', { name: 'Agent selection' })).toBeTruthy();
		expect(given.onOpenChange).not.toHaveBeenCalled();
		await fireEvent.keyDown(window, { key: 'Escape' });
		expect(given.onOpenChange).toHaveBeenLastCalledWith(false);
	});

	it('returns focus to the name that opened it, not to Setup', async () => {
		session.store.set({ sessionId: null, mode: 'chat', profile: 'overseer', messages: [], activeTasks: [] });
		const line = document.createElement('div');
		line.className = 'composer-context-line';
		line.innerHTML = '<button class="ccl-btn" data-row="agent">Agent</button><button data-controls-trigger>Setup</button>';
		document.body.append(line);
		try {
			const given = props({ setupRow: 'agent' });
			const view = render(MobileComposerControlsSheet, { props: given });
			await within(agentPage()).findByRole('menu', { name: 'Agent selection' });
			await waitFor(() => expect(sheetPanel().contains(document.activeElement)).toBe(true));
			await view.rerender({ ...given, open: false });
			expect(document.activeElement).toBe(line.querySelector('[data-row="agent"]'));
		} finally {
			line.remove();
		}
	});

	it('pops the page\'s own history entry when the on-screen Back leaves it (#705)', async () => {
		page.state = { mobileControls: true };
		await openAgentPage();
		await appHistory.settled();
		// The page pushed its entry (the stubbed router only records it here).
		page.state = { mobileControls: true, mobileControlsPage: 'agent' };
		await tick();
		const back = vi.spyOn(history, 'back').mockImplementation(() => {});
		const go = vi.spyOn(history, 'go').mockImplementation(() => {});
		await fireEvent.click(within(sheetPanel()).getByRole('button', { name: 'Back to Setup' }));
		expect(sheetPanel().getAttribute('aria-label')).toBe('Setup');
		// One pop, for the page: the sheet's own entry stays for Android Back.
		await waitFor(() => expect(back).toHaveBeenCalledOnce());
		expect(go).not.toHaveBeenCalled();
	});

	it('pops both entries when the sheet closes from a page (#705)', async () => {
		page.state = { mobileControls: true };
		const { given, view } = await openAgentPage();
		await appHistory.settled();
		page.state = { mobileControls: true, mobileControlsPage: 'agent' };
		await tick();
		const back = vi.spyOn(history, 'back').mockImplementation(() => {});
		const go = vi.spyOn(history, 'go').mockImplementation(() => {});
		await view.rerender({ ...given, open: false });
		await waitFor(() => expect(go).toHaveBeenCalledExactlyOnceWith(-2));
		expect(back).not.toHaveBeenCalled();
	});
});
